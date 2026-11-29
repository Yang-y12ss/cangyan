#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""仓眼 · 粮情桥接（跑在 K1 上）

从 USB-TTL 串口读 RS4M2 粮仓板输出的 [DATA]{...} JSON，
解析后写入 sensor.json，供看板 monitor.py 读取。

零第三方依赖。
"""
import os
import re
import json
import time
import subprocess
import statistics
from collections import deque

BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, "sensor.json")
DEV = os.environ.get("SENSOR_DEV", "/dev/ttyUSB0")
BAUD = os.environ.get("SENSOR_BAUD", "9600")

DATA_RE = re.compile(r"\[DATA\]\s*(\{.*\})")

# ---- 1-Wire 采样滤波 ----
# 实测现象：DS18B20 偶发 CRC 失败时，固件会把寄存器原始值当温度输出，
# 表现为同一路在 23.0℃ 与 -3.6℃ 之间来回跳。这里用滑动中值做一致性校验：
# 与近 9 次中位数相差超过 3℃ 的采样判为无效，用中位数顶替，并累计剔除次数。
TEMP_KEYS = ("GrainT1", "GrainT2", "GrainT3")
HIST = {k: deque(maxlen=9) for k in TEMP_KEYS}
REJECTS = {k: 0 for k in TEMP_KEYS}


def filter_temp(k, v):
    try:
        v = float(v)
    except Exception:
        return None
    h = HIST[k]
    if not h:
        h.append(v)
        return v
    med = statistics.median(h)
    if abs(v - med) <= 3.0:
        h.append(v)
        return v
    REJECTS[k] += 1
    return round(med, 1)

# 字段中文名，看板直接显示
FIELD_CN = {
    "Temp": "仓温(℃)",
    "Hum": "湿度(%)",
    "NH3": "氨气(ppm)",
    "CO2": "CO₂(ppm)",
    "GrainT1": "粮温1(℃)",
    "GrainT2": "粮温2(℃)",
    "GrainT3": "粮温3(℃)",
}


def write_state(d):
    d["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
    d["dev"] = DEV
    # 1-Wire 三路做中值滤波，抑制偶发 CRC 失败带来的假值
    raw = {}
    for k in TEMP_KEYS:
        if k in d:
            raw[k] = d[k]
            fv = filter_temp(k, d[k])
            if fv is not None:
                d[k] = fv
    d["raw"] = raw
    d["rejects"] = dict(REJECTS)
    # 判断数据是否"有效"：温湿度全 0 视为传感器未就绪
    try:
        d["valid"] = not (float(d.get("Temp", 0)) == 0 and float(d.get("Hum", 0)) == 0)
    except Exception:
        d["valid"] = False
    tmp = OUT + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, OUT)
    except Exception as e:
        print("[sensor] 写盘失败:", e)


def main():
    print("[sensor] 打开 %s @ %s" % (DEV, BAUD), flush=True)
    while True:
        try:
            subprocess.run(["stty", "-F", DEV, BAUD, "raw", "-echo"],
                           check=False, capture_output=True)
            f = open(DEV, "rb", buffering=0)
        except Exception as e:
            print("[sensor] 打不开串口:", e, "5 秒后重试", flush=True)
            time.sleep(5)
            continue

        buf = b""
        last_ok = time.time()
        try:
            while True:
                chunk = f.read(256)
                if not chunk:
                    time.sleep(0.1)
                    continue
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    s = line.decode("utf-8", "replace").strip()
                    m = DATA_RE.search(s)
                    if m:
                        try:
                            d = json.loads(m.group(1))
                        except Exception:
                            continue
                        write_state(d)
                        last_ok = time.time()
                        print("[sensor]", s[:110], flush=True)
                if time.time() - last_ok > 30:
                    print("[sensor] 超过 30 秒无数据，重开串口", flush=True)
                    break
        except Exception as e:
            print("[sensor] 读取异常:", e, flush=True)
        finally:
            try:
                f.close()
            except Exception:
                pass
        time.sleep(2)


if __name__ == "__main__":
    main()
