#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
仓眼 —— 基于 K1 的边缘视觉监测终端（上层应用）
读取官方检测程序的输出，做禁区判定 / 连续帧防抖 / 事件留痕 / 网页看板

零第三方依赖，只用标准库。
"""
import os
import re
import json
import time
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(BASE, "config.json")
EVENT_PATH = os.path.join(BASE, "events.jsonl")

# ---------- 配置 ----------
DEFAULT_CFG = {
    "demo_bin": "/usr/bin/detection_stream_demo",
    "model": "/usr/share/ai-support/models/yolov6.json",
    "camera": "/dev/video20",
    # ⚠️ 必须带 -f：关掉 demo 自带的预览窗口。
    # 开着预览时，预览窗口和检测线程会各自打开一次摄像头，
    # 第二个 open 会把第一个的视频流顶掉（VIDIOC_REQBUFS: errno=19），
    # 表现为窗口闪一下就退出。实测加 -f 后可连续出流 12 秒零错误。
    "demo_extra_args": ["-f"],
    "frame_w": 640,
    "frame_h": 480,
    # 禁区多边形（归一化 0~1 坐标）。默认整幅画面，现场按需要改
    "zone": [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]],
    "confirm_frames": 8,      # 连续多少帧命中才确认告警（与板上实测配置一致）
    "release_frames": 15,     # 连续多少帧未命中才解除
    "watch_classes": ["person"],  # 空 = 关注所有类别；本项目只看人
    "http_port": 8080,
    "min_score": 0.40,
    # 看门狗：超过这么多秒没有任何 bbox 帧，就按"本帧无目标"处理。
    # 必须项——demo 在画面无目标时不打印任何 bbox 行，
    # 不加这条，人走出禁区后 miss_streak 永不增长，告警永不解除。
    "idle_timeout_s": 0.8,
    # demo 意外退出后多久重连（开机时摄像头枚举慢、USB 抖动都靠它兜底）
    "restart_delay_s": 5,
    # ---- 粮库业务配置 ----
    "site": {"warehouse": "03", "shift": "夜班", "keeper": "—"},
    "night_start_hour": 22,   # 22:00 起算非作业时段（高危）
    "night_end_hour": 6,      # 到 06:00 结束
    "dwell_warn_s": 120       # 单次滞留超过 2 分钟，标记"长时间滞留"
}


def is_night(cfg, ts=None):
    """是否处于非作业时段（夜间无人值守）"""
    h = time.localtime(ts).tm_hour
    s, e = cfg.get("night_start_hour", 22), cfg.get("night_end_hour", 6)
    return (h >= s or h < e) if s > e else (s <= h < e)


LABEL_CN = {"person": "人员", "voice": "语音指令", "helmet": "安全帽", "no_helmet": "未戴安全帽"}


def cn_labels(labels):
    return "、".join(LABEL_CN.get(x, x) for x in labels)


def load_cfg():
    cfg = dict(DEFAULT_CFG)
    if os.path.exists(CFG_PATH):
        try:
            with open(CFG_PATH, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception as e:
            print("[cfg] 读取失败，使用默认配置:", e)
    return cfg


CFG = load_cfg()

BBOX_RE = re.compile(
    r"bbox\[\s*\d+\]\s*x1y1x2y2:\s*\(\s*(-?\d+),\s*(-?\d+),\s*(-?\d+),\s*(-?\d+)\)"
    r"\s*,\s*score:\s*([0-9.]+)\s*,\s*label_text:\s*(.+?)\s*$"
)

# ---------- 全局状态 ----------
LOCK = threading.Lock()
STATE = {
    "running": False,
    "fps": 0.0,
    "frames": 0,
    "objects": [],       # 当前帧检测结果
    "hit": False,        # 当前帧是否有目标落在禁区
    "hit_streak": 0,
    "miss_streak": 0,
    "alert": False,
    "alert_since": None,
    "alert_count": 0,
    "last_labels": [],
    "uptime": 0,
    "last_frame_ago": None,   # 距上一帧检测输出的秒数（看门狗用）
    "voice_until": 0.0,       # 语音触发的告警保持到这个时间点之前不自动解除
    "zone": CFG["zone"],
    "camera": CFG["camera"],
    # ---- 粮库业务字段 ----
    "site": CFG.get("site", {}),
    "night": False,        # 当前是否非作业时段
    "level": "none",       # none / warn / high
    "dwell_s": 0,          # 本次告警已持续秒数
}
START_TS = time.time()
MONO_START = time.monotonic()   # 用单调时钟算运行时长，避免 NTP 校时后跳变
ALERT_EVENT = {"open": False, "start": None, "labels": set()}
LAST_FRAME_TS = 0.0      # 最近一次"完整帧"的时间戳（含看门狗补帧）


def point_in_poly(x, y, poly):
    """射线法判断点是否在多边形内（poly 为归一化坐标）"""
    inside = False
    n = len(poly)
    j = n - 1
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi + 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def write_event(evt):
    try:
        with open(EVENT_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(evt, ensure_ascii=False) + "\n")
    except Exception as e:
        print("[event] 写盘失败:", e)


def process_frame(boxes):
    """一帧结束时的判定逻辑"""
    global LAST_FRAME_TS
    LAST_FRAME_TS = time.time()
    cfg = CFG
    hit = False
    labels = []
    for (x1, y1, x2, y2, score, label) in boxes:
        if score < cfg["min_score"]:
            continue
        if cfg["watch_classes"] and label not in cfg["watch_classes"]:
            continue
        cx = (x1 + x2) / 2.0 / cfg["frame_w"]
        cy = (y1 + y2) / 2.0 / cfg["frame_h"]
        labels.append(label)
        if point_in_poly(cx, cy, cfg["zone"]):
            hit = True

    with LOCK:
        STATE["objects"] = [{"label": l, "score": s} for (*_, s, l) in boxes
                            if s >= cfg["min_score"]
                            and (not cfg["watch_classes"] or l in cfg["watch_classes"])][:8]
        STATE["last_labels"] = labels

        if hit:
            STATE["hit"] = True
            STATE["hit_streak"] = STATE.get("hit_streak", 0) + 1
            STATE["miss_streak"] = 0
        else:
            STATE["hit"] = False
            STATE["miss_streak"] = STATE.get("miss_streak", 0) + 1
            STATE["hit_streak"] = 0

        # 进入告警
        if not STATE["alert"] and STATE.get("hit_streak", 0) >= cfg["confirm_frames"]:
            STATE["alert"] = True
            STATE["alert_since"] = time.time()
            STATE["alert_count"] += 1
            # 夜间非作业时段 = 高危；白天 = 提示
            night = is_night(cfg)
            STATE["night"] = night
            STATE["level"] = "high" if night else "warn"
            ALERT_EVENT["open"] = True
            ALERT_EVENT["start"] = time.time()
            ALERT_EVENT["labels"] = set(labels)
            evt = {
                "type": "alert_start",
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "labels": sorted(set(labels)),
                "labels_cn": cn_labels(sorted(set(labels))),
                "zone": "patrol_area",
                "warehouse": STATE["site"].get("warehouse", "—"),
                "shift": STATE["site"].get("shift", "—"),
                "level": STATE["level"],
                "high_risk": night,
            }
            write_event(evt)
            print("[ALERT] %s进入 %s 号仓作业区：%s" % (
                "【夜间】" if night else "", STATE["site"].get("warehouse", "—"),
                cn_labels(labels)))

        # 解除告警（语音触发期间保持，不被普通帧判据抢掉）
        if (STATE["alert"] and STATE.get("miss_streak", 0) >= cfg["release_frames"]
                and time.time() >= STATE.get("voice_until", 0)):
            dur = round(time.time() - (ALERT_EVENT["start"] or time.time()), 1)
            STATE["alert"] = False
            STATE["alert_since"] = None
            STATE["level"] = "none"
            STATE["dwell_s"] = 0
            ALERT_EVENT["open"] = False
            evt = {
                "type": "alert_end",
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "duration_s": dur,
                "labels": sorted(ALERT_EVENT["labels"]),
                "labels_cn": cn_labels(sorted(ALERT_EVENT["labels"])),
                "warehouse": STATE["site"].get("warehouse", "—"),
                "long_stay": dur >= cfg.get("dwell_warn_s", 120),
            }
            write_event(evt)
            print("[ALERT] 解除，滞留 %.1fs%s" % (dur, "（超时滞留）" if dur >= cfg.get("dwell_warn_s", 120) else ""))

        if STATE["alert"] and ALERT_EVENT["open"]:
            ALERT_EVENT["labels"] |= set(labels)


def _run_demo_once():
    """跑一次 demo，直到它自己退出"""
    cmd = [CFG["demo_bin"]] + list(CFG.get("demo_extra_args") or []) + [CFG["model"], CFG["camera"]]
    print("[demo] 启动:", " ".join(cmd))
    env = dict(os.environ)
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         bufsize=1, universal_newlines=True, env=env)
    boxes = []
    fps_t0 = time.time()
    fps_n = 0
    with LOCK:
        STATE["running"] = True
    for line in p.stdout:
        m = BBOX_RE.search(line)
        if m:
            x1, y1, x2, y2 = (max(0, int(m.group(i))) for i in range(1, 5))
            score = float(m.group(5))
            label = m.group(6)
            if line.lstrip().startswith("bbox[ 0]"):
                if boxes:
                    process_frame(boxes)
                    fps_n += 1
                boxes = [(x1, y1, x2, y2, score, label)]
            else:
                boxes.append((x1, y1, x2, y2, score, label))
            # 每秒更新一次帧率
            now = time.time()
            if now - fps_t0 >= 1.0:
                with LOCK:
                    STATE["fps"] = round(fps_n / (now - fps_t0), 1)
                    STATE["frames"] += fps_n
                fps_t0, fps_n = now, 0
        elif line.strip() and not line.lstrip().startswith("bbox"):
            print("[demo]", line.rstrip()[:160])
    p.wait()
    with LOCK:
        STATE["running"] = False
    print("[demo] 进程退出，返回码", p.returncode)


def reader_thread():
    """demo 意外退出时自动重连。

    两个真实场景靠它兜底：
    1. 开机时服务比摄像头枚举更快 → demo 打不开设备直接退出
    2. USB 抖动导致摄像头掉线 → 传输中断，demo 退出
    没有这个循环，一旦退出就永远显示"已停止"，只能人工重启。
    """
    delay = CFG.get("restart_delay_s", 5)
    while True:
        try:
            _run_demo_once()
        except Exception as e:
            print("[demo] 启动异常:", e)
        with LOCK:
            STATE["running"] = False
        print("[demo] %s 秒后重连……" % delay)
        time.sleep(delay)


def idle_watchdog():
    """看门狗。

    detection_stream_demo 只在有目标时才打印 bbox 行；画面里没人时一行都不输出，
    于是 process_frame 不会被调用，miss_streak 永远不增长 —— 人走出禁区后告警不会解除。
    这里在"超过 idle_timeout_s 没有新的完整帧"时补一个空帧，
    让未命中计数正常累加；若当时正在告警，一次性补满 release_frames 帧，
    保证红条在约 1 秒内消失，而不是拖 7~8 秒。
    """
    while True:
        time.sleep(0.2)
        if not STATE["running"]:
            continue
        ts = LAST_FRAME_TS
        if ts:
            ago = time.time() - ts
            if ago <= CFG["idle_timeout_s"]:
                with LOCK:
                    STATE["last_frame_ago"] = round(ago, 2)
                continue
        else:
            continue
        try:
            if STATE["alert"] and time.time() >= STATE.get("voice_until", 0):
                for _ in range(CFG["release_frames"]):
                    process_frame([])
                print("[watchdog] 长时间无目标，补确认解除")
            else:
                process_frame([])
        except Exception as e:
            print("[watchdog] 补帧失败:", e)


PAGE = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>仓眼 · 粮库值守终端</title>
<style>
 body{margin:0;font-family:-apple-system,"Microsoft YaHei",sans-serif;background:#0f1115;color:#e6e6e6}
 header{padding:14px 20px;display:flex;align-items:center;gap:14px}
 .dot{width:12px;height:12px;border-radius:50%;background:#3ddc84;box-shadow:0 0 10px #3ddc84}
 h1{font-size:18px;margin:0;font-weight:600}
 .alert header .dot{background:#ff4d4f;box-shadow:0 0 16px #ff4d4f}
 .banner{display:none;background:#ff4d4f;color:#fff;padding:10px 20px;font-weight:700;letter-spacing:1px}
 .alert .banner{display:block}
 main{display:grid;grid-template-columns:1fr 1fr;gap:16px;padding:0 20px 20px}
 .card{background:#171a21;border:1px solid #232833;border-radius:10px;padding:14px 16px}
 .k{color:#8b93a7;font-size:12px}
 .v{font-size:26px;font-weight:700;margin-top:4px}
 .row{display:flex;gap:24px;flex-wrap:wrap}
 ul{list-style:none;padding:0;margin:8px 0 0;max-height:300px;overflow:auto}
 li{padding:8px 0;border-bottom:1px solid #232833;font-size:13px;display:flex;gap:10px}
 .tag{background:#252b38;border-radius:4px;padding:1px 6px;color:#9fb0ff}
 .muted{color:#6b7280}
</style>
</head>
<body>
<div class="banner" id="banner">⚠ 检测到人员进入作业区</div>
<header><div class="dot"></div><h1>仓眼 · 粮库值守终端</h1>
  <span class="tag" id="site">—</span>
  <span class="muted" id="cam"></span></header>
<main>
  <div class="card">
    <div class="row">
      <div><div class="k">状态</div><div class="v" id="status">--</div></div>
      <div><div class="k">帧率</div><div class="v" id="fps">--</div></div>
      <div><div class="k">告警次数</div><div class="v" id="cnt">--</div></div>
      <div><div class="k">运行时长</div><div class="v" id="up">--</div></div>
    </div>
  </div>
  <div class="card">
    <div class="k">当前检测目标</div>
    <ul id="objs"></ul>
  </div>
  <div class="card">
    <div class="k">粮情 · RA4M2 传感器板（9600 串口）</div>
    <div class="row">
      <div><div class="k">仓温</div><div class="v" id="stemp">--</div></div>
      <div><div class="k">湿度</div><div class="v" id="shum">--</div></div>
      <div><div class="k">氨气</div><div class="v" id="snh3">--</div></div>
      <div><div class="k">CO₂</div><div class="v" id="sco2">--</div></div>
    </div>
    <div class="row" style="margin-top:10px">
      <div><div class="k">粮温 1</div><div class="v" id="st1">--</div></div>
      <div><div class="k">粮温 2</div><div class="v" id="st2">--</div></div>
      <div><div class="k">粮温 3</div><div class="v" id="st3">--</div></div>
      <div><div class="k">温差 ΔT</div><div class="v" id="sdt">--</div></div>
    </div>
    <div class="k" id="vent" style="margin-top:8px">—</div>
  </div>
  <div class="card" style="grid-column:1/-1">
    <div class="k">事件记录</div>
    <ul id="evts"></ul>
  </div>
</main>
<script>
async function tick(){
  try{
    const s = await (await fetch('/state')).json();
    document.body.classList.toggle('alert', !!s.alert);
    const night = !!s.night;
    const sen = s.sensor || null;
    const fmt = (v, d=1) => (v===undefined || v===null || isNaN(v)) ? '—' : Number(v).toFixed(d);
    const okEnv = !!(sen && sen.valid);
    document.getElementById('stemp').textContent = okEnv ? fmt(sen.Temp)+' ℃' : '—';
    document.getElementById('shum').textContent  = okEnv ? fmt(sen.Hum,0)+' %' : '—';
    document.getElementById('snh3').textContent  = sen ? fmt(sen.NH3,2) : '—';
    document.getElementById('sco2').textContent  = sen ? fmt(sen.CO2,0)+' ppm' : '—';
    const gtmp = (k) => (sen && sen[k] !== undefined && Math.abs(Number(sen[k])) < 60) ? fmt(sen[k])+' ℃' : '—';
    document.getElementById('st1').textContent = gtmp('GrainT1');
    document.getElementById('st2').textContent = gtmp('GrainT2');
    document.getElementById('st3').textContent = gtmp('GrainT3');
    document.getElementById('sdt').textContent = (sen && sen.dT !== null && sen.dT !== undefined) ? fmt(sen.dT)+' ℃' : '—';
    const ventEl = document.getElementById('vent');
    if (!sen) {
      ventEl.textContent = '未收到粮情数据';
      ventEl.style.color = '#6b7280';
    } else if (sen.stale) {
      ventEl.textContent = `⚠ 粮情数据超时（最后更新 ${sen.age_s||'?'} 秒前），请检查串口`;
      ventEl.style.color = '#d48806';
    } else if (sen.points >= 2) {
      ventEl.textContent = sen.vent
        ? `⚠ 温差 ${fmt(sen.dT)}℃ ≥ 3℃，依据 LS/T 1202 建议启动机械通风`
        : `✓ 温差 ${fmt(sen.dT)}℃ < 3℃，暂不需通风（LS/T 1202）`;
      ventEl.style.color = sen.vent ? '#ff9c6e' : '#3ddc84';
    } else {
      ventEl.textContent = `粮温有效测点 ${sen.points} 个（不足 2 个），无法判定温差`;
      ventEl.style.color = '#6b7280';
    }
    const okFresh = !!(sen && !sen.stale);
    const hot = okEnv && okFresh && (Number(sen.Temp) >= 28 || Number(sen.Hum) >= 70);
    const dTbad = !!(okFresh && sen.points >= 2 && sen.vent);
    const hiEnv = hot || dTbad;
    const banner = document.getElementById('banner');
    if (hiEnv) {
      const why = dTbad ? `粮堆温差 ${fmt(sen.dT)}℃ 超限` : `高温高湿 ${fmt(sen.Temp)}℃/${fmt(sen.Hum,0)}%RH`;
      banner.textContent = `⚠ ${why} + 人员作业 · ${s.site?.warehouse||''}号仓（滞留 ${s.dwell_s||0} 秒）`;
      banner.style.background = '#c0392b';
    } else {
      banner.textContent = night
        ? `⚠ 非作业时段 · ${s.site?.warehouse||''}号仓检测到人员进入（滞留 ${s.dwell_s||0} 秒）`
        : `注意 · ${s.site?.warehouse||''}号仓作业区有人员进入（滞留 ${s.dwell_s||0} 秒）`;
      banner.style.background = night ? '#ff4d4f' : '#d48806';
    }
    document.getElementById('site').textContent =
      `${s.site?.warehouse||'—'}号仓 · ${s.site?.shift||'—'} · 保管员 ${s.site?.keeper||'—'}`;
    document.getElementById('status').textContent =
      !s.running ? '已停止'
      : ((s.last_frame_ago !== null && s.last_frame_ago > 1.5) ? '运行中·无目标' : '运行中');
    document.getElementById('fps').textContent =
      (s.last_frame_ago !== null && s.last_frame_ago > 1.5) ? '—' : (s.fps ? s.fps.toFixed(1) : '--');
    document.getElementById('cnt').textContent = s.alert_count;
    document.getElementById('up').textContent = Math.floor(s.uptime/60)+' 分';
    document.getElementById('cam').textContent = s.camera;
    document.getElementById('objs').innerHTML = (s.objects||[]).map(o=>
      `<li><span class="tag">${o.label}</span><span class="muted">${o.score.toFixed(2)}</span></li>`).join('')
      || '<li class="muted">暂无目标</li>';
    const ev = await (await fetch('/events')).json();
    document.getElementById('evts').innerHTML = ev.map(e=>
      `<li><span class="muted">${e.ts}</span>
       <span class="tag" style="${e.level==='high'?'background:#5c1a1a;color:#ff9c9c':''}">${e.type==='alert_start'?(e.level==='high'?'夜间进入':'进入'):'解除'}</span>
       <span>${e.labels_cn || (e.labels||[]).join(', ')}</span>
       <span class="muted">${e.warehouse?('· '+e.warehouse+'号仓'):''} ${e.duration_s?('滞留 '+e.duration_s+'s'):''}</span></li>`).join('')
      || '<li class="muted">暂无事件</li>';
  }catch(e){ document.getElementById('status').textContent='连接断开'; }
}
tick(); setInterval(tick, 1000);
</script>
</body></html>"""


def trigger_alert(seconds=4.0, source="voice"):
    """外部触发一次告警（语音指令用）。

    在 seconds 秒内不会被普通帧判据解除，保证看板红条能稳定显示：
    否则画面里没人时 miss_streak 早已满足解除条件，红条刚亮就被清掉。
    """
    now = time.time()
    with LOCK:
        STATE["voice_until"] = now + seconds
        ALERT_EVENT["open"] = True
        ALERT_EVENT["start"] = now
        ALERT_EVENT["labels"] = {source}
        if not STATE["alert"]:
            STATE["alert"] = True
            STATE["alert_since"] = now
            STATE["alert_count"] += 1
    write_event({
        "type": "alert_start",
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "labels": [source],
        "labels_cn": cn_labels([source]),
        "zone": "voice_command",
        "warehouse": STATE["site"].get("warehouse", "—"),
        "shift": STATE["site"].get("shift", "—"),
        "level": "voice",
    })
    print("[VOICE] 语音触发告警，保持 %.0f 秒" % seconds)

    def _release():
        time.sleep(seconds)
        with LOCK:
            if not (STATE["alert"] and time.time() >= STATE["voice_until"] - 0.05):
                return
            dur = round(time.time() - (ALERT_EVENT["start"] or time.time()), 1)
            STATE["alert"] = False
            STATE["alert_since"] = None
            ALERT_EVENT["open"] = False
        write_event({
            "type": "alert_end",
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "duration_s": dur,
            "labels": [source],
        })
        print("[VOICE] 语音告警解除，持续 %.1fs" % dur)

    threading.Thread(target=_release, daemon=True).start()
    return seconds


def read_sensor():
    """读粮情桥接写入的 sensor.json，并计算粮堆温差与通风建议

    依据 LS/T 1202《储粮机械通风技术规程》：粮堆温差 ΔT ≥ 3℃ 应通风。

    两道有效性校验（都是实机上踩出来的）：
      1. 探头掉线时 DS18B20 会返回 -0.5 / -3.6 这类接近 0 的假值，
         单看数值范围过滤不掉，必须用 SHT30 的仓温做参照比对；
      2. 串口断了以后 sensor.json 会停在最后一帧，必须按时间戳判超时，
         否则看板会一直展示过期的"正常"数据。
    """
    p = os.path.join(BASE, "sensor.json")
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return None
    if not isinstance(d, dict):
        return None

    # —— 超时判定 ——
    stale = True
    ts = d.get("ts")
    if ts:
        try:
            age = time.time() - time.mktime(time.strptime(ts, "%Y-%m-%d %H:%M:%S"))
            stale = age > 30
            d["age_s"] = int(age)
        except Exception:
            pass
    d["stale"] = stale

    # —— 仓温作为参照 ——
    ambient = None
    try:
        t = float(d.get("Temp"))
        if -20 <= t <= 60 and float(d.get("Hum")) > 1:
            ambient = t
    except Exception:
        pass

    ts_pts = []
    for k in ("GrainT1", "GrainT2", "GrainT3"):
        try:
            v = float(d.get(k))
        except Exception:
            continue
        if not (-30 <= v <= 70):
            continue
        # 与仓温相差超过 15℃ 视为异常值（粮堆内外温差不会这么大）
        if ambient is not None and abs(v - ambient) > 15:
            continue
        ts_pts.append(v)

    if len(ts_pts) >= 2:
        d["dT"] = round(max(ts_pts) - min(ts_pts), 1)
        d["t_avg"] = round(sum(ts_pts) / len(ts_pts), 1)
        d["vent"] = d["dT"] >= 3.0
    else:
        d["dT"] = None
        d["vent"] = False
    d["points"] = len(ts_pts)
    return d


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/state"):
            with LOCK:
                s = dict(STATE)
                s["uptime"] = int(time.monotonic() - MONO_START)
                s["dwell_s"] = int(time.time() - STATE["alert_since"]) if STATE["alert_since"] else 0
                s["night"] = is_night(CFG)
                s["sensor"] = read_sensor()
            body = json.dumps(s, ensure_ascii=False).encode()
            ctype = "application/json; charset=utf-8"
        elif self.path.startswith("/events"):
            items = []
            try:
                with open(EVENT_PATH, "r", encoding="utf-8") as f:
                    lines = f.readlines()[-60:]
                for x in lines:
                    x = x.strip()
                    if not x:
                        continue
                    try:
                        items.append(json.loads(x))
                    except Exception:
                        continue
                items.reverse()
            except FileNotFoundError:
                pass
            body = json.dumps(items, ensure_ascii=False).encode()
            ctype = "application/json; charset=utf-8"
        elif self.path.startswith("/trigger"):
            m = re.search(r"sec=([0-9.]+)", self.path)
            secs = float(m.group(1)) if m else 4.0
            trigger_alert(secs)
            body = json.dumps({"ok": True, "hold_s": secs}).encode()
            ctype = "application/json; charset=utf-8"
        else:
            body = PAGE.encode()
            ctype = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    if not os.path.exists(CFG_PATH):
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(CFG, f, ensure_ascii=False, indent=2)
        print("[cfg] 已生成默认配置:", CFG_PATH)

    t = threading.Thread(target=reader_thread, daemon=True)
    t.start()

    w = threading.Thread(target=idle_watchdog, daemon=True)
    w.start()

    srv = ThreadingHTTPServer(("0.0.0.0", CFG["http_port"]), Handler)
    print("[web] http://0.0.0.0:%d" % CFG["http_port"])
    srv.serve_forever()


if __name__ == "__main__":
    main()
