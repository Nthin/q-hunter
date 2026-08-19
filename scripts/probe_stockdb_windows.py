# -*- coding: utf-8 -*-
"""free-stockdb 新能力 Windows 实测脚本（bridge 机器执行）。

用途：在 Windows bridge 机器（已解压 stockdb 客户端且 pybao 可 import）上运行，
验证 q-hunter 接入方案依赖的 6 个关键事实，输出 JSON lines 便于回贴分析。

运行方式（在 stockdb 客户端目录，即 pybao 的父目录）：
    python <本脚本路径>
盘中复测（9:30-11:30 / 13:00-15:00 之间再跑一次，验证实时性）：
    python <本脚本路径> --intraday

前置：stockdb.exe 已启动（本地 127.0.0.1:7899）；版本需 >= v0.3.1-online-more-power。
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


def emit(tag, **kv):
    row = {"tag": tag, "ts": datetime.now().strftime("%H:%M:%S")}
    row.update(kv)
    RESULTS.append(row)
    print(json.dumps(row, ensure_ascii=False, default=str), flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--intraday", action="store_true", help="盘中模式：额外校验 tick 新鲜度"
    )
    args = ap.parse_args()

    emit("env", python=sys.version, platform=sys.platform)

    try:
        from stock_sdk import init, set_init  # noqa: F401
        import stock_sdk
    except Exception as exc:
        emit("env_error", error=f"import stock_sdk 失败: {type(exc).__name__}: {exc}")
        return

    now = datetime.now()

    # ---------------------------------------------------------------
    # T1 远程公共服务器 realticks：全市场帧（3 次重复测延迟/行数/新鲜度）
    # ---------------------------------------------------------------
    try:
        rd_online = init("8.138.149.215", 7899, warm=False)
        for i in range(3):
            t0 = time.time()
            start = datetime.fromtimestamp(time.time() - 3).strftime("%Y%m%d%H%M%S")
            rows = rd_online.vals("realticks", "*", f"{start}<N").do()
            dt = time.time() - t0
            n = len(rows) if rows else 0
            max_ts = max((r[0] for r in rows), default=None) if rows else None
            lag = None
            if max_ts:
                try:
                    tick_dt = datetime.strptime(str(max_ts)[:14], "%Y%m%d%H%M%S")
                    lag = (datetime.now() - tick_dt).total_seconds()
                except ValueError:
                    pass
            emit(
                "T1_remote_realticks_full",
                round=i,
                rows=n,
                latency_s=round(dt, 3),
                latest_tick=max_ts,
                lag_s=round(lag, 1) if lag is not None else None,
                sample=rows[:2] if rows else [],
            )
            time.sleep(1)
    except Exception as exc:
        emit("T1_error", error=f"{type(exc).__name__}: {exc}")

    # ---------------------------------------------------------------
    # T2 本地引擎 realticks：同一表达式连 127.0.0.1:7899
    # ---------------------------------------------------------------
    try:
        rd_local = init("127.0.0.1", 7899, warm=False)
        t0 = time.time()
        start = datetime.fromtimestamp(time.time() - 3).strftime("%Y%m%d%H%M%S")
        rows = rd_local.vals("realticks", "*", f"{start}<N").do()
        emit(
            "T2_local_realticks_full",
            rows=len(rows) if rows else 0,
            latency_s=round(time.time() - t0, 3),
            sample=rows[:2] if rows else [],
        )
    except Exception as exc:
        emit("T2_error", error=f"{type(exc).__name__}: {exc}")

    # ---------------------------------------------------------------
    # T3 单标的 8 小时历史 ticks（评估体量与耗时）
    # ---------------------------------------------------------------
    try:
        t0 = time.time()
        start = datetime.fromtimestamp(time.time() - 8 * 3600).strftime("%Y%m%d%H%M%S")
        rows = rd_online.vals("realticks", "688825", f"{start}<N").do()
        emit(
            "T3_symbol_8h_ticks",
            rows=len(rows) if rows else 0,
            latency_s=round(time.time() - t0, 3),
            first=rows[0] if rows else None,
            last=rows[-1] if rows else None,
        )
    except Exception as exc:
        emit("T3_error", error=f"{type(exc).__name__}: {exc}")

    # ---------------------------------------------------------------
    # T4 在线 API 通道（12328）：五个关键接口
    # ---------------------------------------------------------------
    try:
        set_init("8.138.149.215:12328")
        from stock_sdk import (
            get_last_tick,
            get_billboard_list,
            get_money_flow,
            get_index_weights,
            get_fundamentals,
            query,
            valuation,
        )

        def timed(name, fn):
            t0 = time.time()
            try:
                r = fn()
                ok = True
                if hasattr(r, "empty"):
                    preview, n = r.to_dict(orient="records")[:2], len(r)
                elif isinstance(r, list):
                    preview, n = r[:2], len(r)
                else:
                    preview, n = str(r)[:300], None
                emit(
                    name,
                    ok=ok,
                    latency_s=round(time.time() - t0, 3),
                    rows=n,
                    preview=preview,
                )
            except Exception as exc:
                emit(
                    name,
                    ok=False,
                    latency_s=round(time.time() - t0, 3),
                    error=f"{type(exc).__name__}: {exc}",
                )

        timed("T4a_last_tick", lambda: get_last_tick("000001", count=3))
        recent_trade_day = "2026-08-18"
        timed(
            "T4b_billboard",
            lambda: get_billboard_list(
                start_date=recent_trade_day, end_date=recent_trade_day
            ),
        )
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
                date="2026-08-18",
            ),
        )
    except Exception as exc:
        emit("T4_error", error=f"{type(exc).__name__}: {exc}")

    # ---------------------------------------------------------------
    # T5 本地引擎表存在性 + HTTP cmd 接口
    # ---------------------------------------------------------------
    try:
        rd_local = init("127.0.0.1", 7899, warm=False)
        for table in ("日k", "分钟k", "复权", "股票代码", "退市*", "realticks"):
            t0 = time.time()
            try:
                v = (
                    rd_local.keys(table).do()
                    if table != "退市*"
                    else rd_local.vals(table).do()
                )
                n = len(v) if v is not None else 0
                emit(
                    "T5_table",
                    table=table,
                    exists=bool(n),
                    count=n,
                    latency_s=round(time.time() - t0, 3),
                )
            except Exception as exc:
                emit(
                    "T5_table",
                    table=table,
                    exists=False,
                    error=f"{type(exc).__name__}: {exc}",
                )
    except Exception as exc:
        emit("T5_error", error=f"{type(exc).__name__}: {exc}")

    try:
        import requests

        r = requests.get(
            "http://127.0.0.1:7899/",
            params={"cmd": "get", "t": "日k:600702:20260818"},
            timeout=5,
        )
        emit("T6_http_cmd", status=r.status_code, body=r.text[:200])
        # realticks 的 HTTP URL 形式（rd.url() 自动生成）
        try:
            rd_online2 = init("8.138.149.215", 7899, warm=False)
            start = datetime.fromtimestamp(time.time() - 3).strftime("%Y%m%d%H%M%S")
            u = rd_online2.vals("realticks", "*", f"{start}<N").url()
            emit("T6_realticks_http_url", url=u)
        except Exception as exc:
            emit("T6_realticks_http_url_error", error=f"{type(exc).__name__}: {exc}")
    except Exception as exc:
        emit("T6_error", error=f"{type(exc).__name__}: {exc}")

    if args.intraday:
        emit("note", text="盘中模式：T1 的 lag_s 应 < 10s；若 > 60s 则实时性不达标")

    with open("probe_stockdb_result.json", "w", encoding="utf-8") as f:
        json.dump(RESULTS, f, ensure_ascii=False, indent=1, default=str)
    print("\n结果已写入 probe_stockdb_result.json，请整体回贴。", flush=True)


if __name__ == "__main__":
    main()
