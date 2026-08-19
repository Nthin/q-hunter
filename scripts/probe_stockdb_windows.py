# -*- coding: utf-8 -*-
"""free-stockdb 新能力 Windows 实测脚本 v2（bridge 机器执行）。

v2 修正（基于 2026-08-19 22:02 首轮结果）：
1. realticks 盘后为空（远程已实测：收盘即清表）→ 盘后自动回退查「收盘窗口」
   （14:55:00 起），验证当日收盘前数据是否仍可查到；盘中则按 now-3s 查实时帧。
2. T4 在线 API 首轮全部被「测试期超2000次」/「try again later」横幅挡住 →
   增加 throttle/banner 识别（此类响应计 ok=false, throttled=true），并对
   last_tick 做 3 次间隔重试。
3. T5 表存在性改用 HTTP 单键采样（首轮 keys() 表级枚举是错误用法，
   T6 已证明 日k 数据存在而 keys("日k") 返回 0）。

运行方式（在 stockdb 客户端目录，即 pybao 的父目录）：
    python <本脚本路径>          # 盘后/随时
    python <本脚本路径> --intraday  # 盘中（9:30-11:30 / 13:00-15:00）

输出 JSON lines；结束后写 probe_stockdb_result.json，整体回贴。
"""

import argparse
import json
import sys
import time
from datetime import datetime, timedelta

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

RESULTS = []
_THROTTLE_MARKS = ("测试期超2000次", "try again later", "cache_decoy", "unsafe path")


def emit(tag, **kv):
    row = {"tag": tag, "ts": datetime.now().strftime("%H:%M:%S")}
    row.update(kv)
    RESULTS.append(row)
    print(json.dumps(row, ensure_ascii=False, default=str), flush=True)


def is_throttled(payload) -> bool:
    try:
        text = payload if isinstance(payload, str) else str(payload)
    except Exception:
        return False
    return any(mark in text for mark in _THROTTLE_MARKS)


def close_window_start() -> str:
    """盘后/盘前：取最近一个交易日的 14:55:00（周末回退到周五）。"""
    d = datetime.now()
    if d.weekday() == 0 and d.hour < 9:  # 周一开盘前 → 上周五
        d -= timedelta(days=3)
    elif d.weekday() >= 5:  # 周末
        d -= timedelta(days=d.weekday() - 4)
    return d.strftime("%Y%m%d") + "145500"


def market_open() -> bool:
    now = datetime.now()
    if now.weekday() >= 5:
        return False
    hm = now.hour * 100 + now.minute
    return (930 <= hm <= 1130) or (1300 <= hm <= 1500)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--intraday", action="store_true")
    args = ap.parse_args()

    emit(
        "env", python=sys.version, platform=sys.platform, v=2, market_open=market_open()
    )

    try:
        import requests
    except Exception as exc:
        emit("env_error", error=f"import requests 失败: {exc}")
        return

    # ---------------------------------------------------------------
    # T0 纯 HTTP 探测（不依赖 SDK，模拟 bridge 最终实现路径）
    # ---------------------------------------------------------------
    for host, label in (("127.0.0.1", "local"), ("8.138.149.215", "remote")):
        base = f"http://{host}:7899"
        # a) realticks：盘中=now-3s 实时帧；盘后=当日收盘窗口
        try:
            if market_open():
                start = datetime.fromtimestamp(time.time() - 3).strftime("%Y%m%d%H%M%S")
                mode = "live_3s"
            else:
                start = close_window_start()
                mode = "close_window"
            t0 = time.time()
            r = requests.get(
                base + "/",
                params={
                    "cmd": "vals",
                    "t": "realticks",
                    "k1": "all:",
                    "k2": f"fwd:{start},N",
                },
                timeout=10,
            )
            body = r.json() if r.status_code == 200 else None
            rows = body if isinstance(body, list) else []
            max_ts = (
                max((x[0] for x in rows if isinstance(x, list) and x), default=None)
                if rows
                else None
            )
            emit(
                f"T0_{label}_realticks",
                mode=mode,
                start=start,
                status=r.status_code,
                rows=len(rows),
                latency_s=round(time.time() - t0, 3),
                latest_tick=max_ts,
                sample=rows[:2] if rows else [],
            )
        except Exception as exc:
            emit(f"T0_{label}_realticks", error=f"{type(exc).__name__}: {exc}")
        # b) 引擎基础健康：单键日K
        try:
            t0 = time.time()
            r = requests.get(
                base + "/",
                params={"cmd": "get", "t": "日k:600702:20260818"},
                timeout=10,
            )
            emit(
                f"T0_{label}_dailybar",
                status=r.status_code,
                latency_s=round(time.time() - t0, 3),
                has_data=bool(r.json()) if r.status_code == 200 else False,
                body_head=r.text[:150],
            )
        except Exception as exc:
            emit(f"T0_{label}_dailybar", error=f"{type(exc).__name__}: {exc}")

    # ---------------------------------------------------------------
    # T1 SDK 通道：远程 realticks（盘中有效性 + 延迟）
    # ---------------------------------------------------------------
    try:
        from stock_sdk import init

        rd_online = init("8.138.149.215", 7899, warm=False)
        n_rounds = 3 if market_open() else 1
        for i in range(n_rounds):
            if market_open():
                start = datetime.fromtimestamp(time.time() - 3).strftime("%Y%m%d%H%M%S")
                mode = "live_3s"
            else:
                start = close_window_start()
                mode = "close_window"
            t0 = time.time()
            rows = rd_online.vals("realticks", "*", f"{start}<N").do()
            rows = rows or []
            max_ts = max(
                (x[0] for x in rows if isinstance(x, (list, tuple)) and x), default=None
            )
            lag = None
            if max_ts and mode == "live_3s":
                try:
                    lag = (
                        datetime.now()
                        - datetime.strptime(str(max_ts)[:14], "%Y%m%d%H%M%S")
                    ).total_seconds()
                except ValueError:
                    pass
            emit(
                "T1_sdk_remote_realticks",
                mode=mode,
                round=i,
                rows=len(rows),
                latency_s=round(time.time() - t0, 3),
                latest_tick=max_ts,
                lag_s=round(lag, 1) if lag is not None else None,
            )
            time.sleep(1)
    except Exception as exc:
        emit("T1_error", error=f"{type(exc).__name__}: {exc}")

    # ---------------------------------------------------------------
    # T4 在线 API（12328）：带 throttle 识别 + last_tick 重试
    # ---------------------------------------------------------------
    try:
        from stock_sdk import set_init

        set_init("8.138.149.215:12328")
        from stock_sdk import (
            get_billboard_list,
            get_fundamentals,
            get_index_weights,
            get_last_tick,
            get_money_flow,
            query,
            valuation,
        )

        def timed(name, fn, retries=0):
            for attempt in range(retries + 1):
                t0 = time.time()
                try:
                    r = fn()
                    throttled = is_throttled(r)
                    if throttled:
                        emit(
                            name,
                            ok=False,
                            throttled=True,
                            attempt=attempt,
                            latency_s=round(time.time() - t0, 3),
                            banner=str(r)[:120],
                        )
                    else:
                        if hasattr(r, "empty"):
                            preview, n = r.to_dict(orient="records")[:2], len(r)
                        elif isinstance(r, list):
                            preview, n = r[:2], len(r)
                        else:
                            preview, n = str(r)[:300], None
                        emit(
                            name,
                            ok=True,
                            throttled=False,
                            attempt=attempt,
                            latency_s=round(time.time() - t0, 3),
                            rows=n,
                            preview=preview,
                        )
                        return
                except Exception as exc:
                    emit(
                        name,
                        ok=False,
                        throttled=False,
                        attempt=attempt,
                        latency_s=round(time.time() - t0, 3),
                        error=f"{type(exc).__name__}: {exc}",
                    )
                if attempt < retries:
                    time.sleep(3)

        timed("T4a_last_tick", lambda: get_last_tick("000001", count=3), retries=2)
        day = "2026-08-18"
        timed("T4b_billboard", lambda: get_billboard_list(start_date=day, end_date=day))
        timed(
            "T4c_money_flow", lambda: get_money_flow(security_list=["600633"], count=2)
        )
        timed(
            "T4d_index_weights", lambda: get_index_weights("000300", date="2026-06-30")
        )
        timed(
            "T4e_valuation",
            lambda: get_fundamentals(
                query(valuation).filter(valuation.code == "600633.XSHG"),
                date=day,
            ),
        )
    except Exception as exc:
        emit("T4_error", error=f"{type(exc).__name__}: {exc}")

    with open("probe_stockdb_result.json", "w", encoding="utf-8") as f:
        json.dump(RESULTS, f, ensure_ascii=False, indent=1, default=str)
    print("\n结果已写入 probe_stockdb_result.json，请整体回贴。", flush=True)


if __name__ == "__main__":
    main()
