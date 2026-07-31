"""StockDB 能力实测脚本（Windows 侧只读探测）。

用途：在接入任何新能力之前，实测部署中的 stockdb.exe 是否支持
1. 引擎版本 / 可读表清单（复权、板块、股票代码、退市 等）；
2. 全市场通配查询（`日k` 单日截面）与字段投影的真实 URL 形态、耗时与体量；
3. `复权` 因子表结构，并导出 raw/cum/hfq/qfq 样本供 qh 侧跨源比对；
4. 重查询期间对 gmtrade bridge `/health` 延迟的影响（判断是否会拖慢交易进程）。

硬约束：
- 全程只读，只发 HTTP GET 到本机 stockdb（默认 127.0.0.1:7899），不 import stockdb.pyd；
- 不调用任何交易 / 账户 / 下单路由，bridge 侧只探 `/health`（无鉴权）与可选 `/stockdb/health`；
- 默认拒绝在交易时段执行重查询，需 `--force` 显式覆盖。

用法（Windows，bridge 所在机器）：
    python stockdb_capability_probe.py --output C:\\tmp\\stockdb_probe.json
    python stockdb_capability_probe.py --trade-date 20260724 --bridge-url http://127.0.0.1:4400
    python stockdb_capability_probe.py --skip-wildcard          # 只做轻量探测
    python stockdb_capability_probe.py --force                  # 交易时段强制执行
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

CST = timezone(timedelta(hours=8))

DEFAULT_HOST = os.getenv("STOCKDB_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.getenv("STOCKDB_PORT", "7899") or "7899")
DEFAULT_SAMPLE_SYMBOLS = ["600633", "600000", "000001"]

# 已知/候选表名；不存在的表只会记录 miss，不影响其它探测。
# 2026-07-30 扩展：v0.2.1 宣称"全量数据（行情,财务,期货,指数,因子,ticks,实时）"，
# 但 sdk_test.py 将 tick/财务标注为"在线"api；以下候选用于实测这些数据是否真的落在本地库。
CANDIDATE_TABLES = [
    "日k", "分钟k", "复权", "板块", "股票代码", "退市", "tick", "分时",
    "资金流", "资金流向", "龙虎榜", "竞价", "集合竞价", "估值", "财务",
    "指数权重", "指数成分", "融资融券", "限售解禁", "因子", "ticks", "实时",
]

# 引擎版本/信息命令候选（上游未公开文档，按候选逐个试探）。
VERSION_COMMANDS = ["ver", "version", "info", "stat", "status", "ping", "help"]


# ----------------------------------------------------------------------
# 基础 HTTP
# ----------------------------------------------------------------------
class StockDBHttp:
    def __init__(self, host: str, port: int, timeout: float) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout

    def build_url(self, params: dict[str, str]) -> str:
        # `:` `*` `,` 保持原样，贴近上游 SDK 自身生成的 URL 形态；
        # 中文表名仍需百分号编码。
        query = "&".join(
            f"{urllib.parse.quote(str(key), safe=':*,')}="
            f"{urllib.parse.quote(str(value), safe=':*,')}"
            for key, value in params.items()
        )
        return f"http://{self.host}:{self.port}/?{query}"

    def request(
        self, params: dict[str, str], *, timeout: float | None = None
    ) -> dict[str, Any]:
        url = self.build_url(params)
        started = time.monotonic()
        record: dict[str, Any] = {"url": url, "params": dict(params)}
        try:
            with urllib.request.urlopen(url, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
                record["http_status"] = resp.status
        except urllib.error.HTTPError as exc:
            record["http_status"] = exc.code
            record["error"] = f"HTTPError {exc.code}"
            record["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
            return record
        except Exception as exc:  # noqa: BLE001 - 探测脚本需吞掉全部异常
            record["error"] = f"{type(exc).__name__}: {exc}"
            record["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
            return record

        record["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
        record["bytes"] = len(raw)
        text = raw.decode("utf-8-sig", errors="replace")
        try:
            payload = json.loads(text)
            record["json"] = True
        except json.JSONDecodeError:
            record["json"] = False
            record["text_head"] = text[:300]
            return record

        record.update(summarize_payload(payload))
        record["_payload"] = payload
        return record


def summarize_payload(payload: Any) -> dict[str, Any]:
    """统计返回体形态：记录数、样本、字段名。"""
    info: dict[str, Any] = {"payload_type": type(payload).__name__}
    rows = extract_rows(payload)
    info["row_count"] = len(rows)
    if rows:
        sample = rows[0]
        info["sample_row"] = sample
        if isinstance(sample, dict):
            info["row_fields"] = sorted(sample.keys())
    elif isinstance(payload, dict):
        info["dict_keys"] = list(payload.keys())[:20]
        info["dict_size"] = len(payload)
    elif isinstance(payload, list):
        info["list_size"] = len(payload)
        info["sample_row"] = payload[0] if payload else None
    return info


def extract_rows(payload: Any) -> list[Any]:
    """尽量把返回体归一成记录列表（兼容 list / dict / 嵌套容器）。"""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("items", "data", "rows", "values", "vals", "result"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, dict):
                nested = extract_rows(value)
                if nested:
                    return nested
        # 形如 {code: [记录...]} 的批量返回
        flattened: list[Any] = []
        for value in payload.values():
            if isinstance(value, list):
                flattened.extend(value)
        if flattened:
            return flattened
    return []


def strip_payload(record: dict[str, Any]) -> dict[str, Any]:
    """输出报告时剔除原始大 payload。"""
    return {k: v for k, v in record.items() if k != "_payload"}


def is_hit(record: dict[str, Any]) -> bool:
    return (
        not record.get("error")
        and record.get("http_status") == 200
        and (record.get("row_count") or 0) > 0
    )


# ----------------------------------------------------------------------
# 各探测分区
# ----------------------------------------------------------------------
def probe_version(client: StockDBHttp) -> dict[str, Any]:
    attempts = []
    for cmd in VERSION_COMMANDS:
        record = client.request({"cmd": cmd})
        attempts.append(strip_payload(record))
    return {"attempts": attempts}


def probe_install_dir(path: str | None) -> dict[str, Any]:
    """记录 stockdb 安装目录文件名/大小/mtime，用于判断引擎版本是否已升级。"""
    if not path:
        return {"skipped": True, "reason": "no_stockdb_dir"}
    if not os.path.isdir(path):
        return {"skipped": True, "reason": f"not_a_dir: {path}"}
    entries = []
    for name in sorted(os.listdir(path))[:60]:
        full = os.path.join(path, name)
        try:
            stat = os.stat(full)
        except OSError as exc:  # noqa: PERF203
            entries.append({"name": name, "error": str(exc)})
            continue
        entries.append(
            {
                "name": name,
                "is_dir": os.path.isdir(full),
                "size": stat.st_size,
                "mtime": datetime.fromtimestamp(stat.st_mtime, CST).isoformat(),
            }
        )
    return {"path": path, "entries": entries}


def probe_tables(client: StockDBHttp, trade_date: str, symbol: str) -> dict[str, Any]:
    """逐表试探可读性，每张表用多种 key 形态尝试。"""
    result: dict[str, Any] = {}
    for table in CANDIDATE_TABLES:
        variants: list[dict[str, str]] = [
            {"cmd": "keys", "t": table},
            {"cmd": "get", "t": table},
            {"cmd": "vals", "t": table, "k1": f"key:{symbol}", "k2": "fwd:19900101,29991231"},
            {"cmd": "vals", "t": table, "k1": f"key:{symbol}", "k2": f"fwd:{trade_date},{trade_date}"},
            {"cmd": "get", "t": f"{table}:{symbol}:{trade_date}"},
            {"cmd": "keys", "t": table, "k1": "key:*"},
        ]
        attempts = []
        hit_variant = None
        for params in variants:
            record = client.request(params)
            attempts.append(strip_payload(record))
            if hit_variant is None and is_hit(record):
                hit_variant = strip_payload(record)
        result[table] = {
            "readable": hit_variant is not None,
            "first_hit": hit_variant,
            "attempts": attempts,
        }
    return result


def probe_wildcard(
    client: StockDBHttp, trade_date: str, timeout: float
) -> dict[str, Any]:
    """探测全市场单日截面查询的可用 URL 形态 + 字段投影。"""
    # 2026-07-26 第一轮实测：key:* / 平铺中间通配均 0 行；mat:* 全扫 42.9s 返回 0，
    # 推断 mat 为正则语义（`*` 单独不是合法正则）；本轮改用 `.*` 与 k1 代码区间 fwd。
    key_variants: list[tuple[str, dict[str, str]]] = [
        (
            "vals_k1fwd_code_range",
            {
                "cmd": "vals",
                "t": "日k",
                "k1": "fwd:000001,999999",
                "k2": f"fwd:{trade_date},{trade_date}",
            },
        ),
        (
            "vals_k1fwd_60_range",
            {
                "cmd": "vals",
                "t": "日k",
                "k1": "fwd:600000,609999",
                "k2": f"fwd:{trade_date},{trade_date}",
            },
        ),
        (
            "vals_mat_dotstar_fwd",
            {
                "cmd": "vals",
                "t": "日k",
                "k1": "mat:.*",
                "k2": f"fwd:{trade_date},{trade_date}",
            },
        ),
        (
            "vals_mat_dotstar_mat",
            {"cmd": "vals", "t": "日k", "k1": "mat:.*", "k2": f"mat:{trade_date}"},
        ),
        (
            "vals_mat_digits_mat",
            {"cmd": "vals", "t": "日k", "k1": "mat:\\d{6}", "k2": f"mat:{trade_date}"},
        ),
        (
            "get_mat_dotstar_fwd",
            {
                "cmd": "get",
                "t": "日k",
                "k1": "mat:.*",
                "k2": f"fwd:{trade_date},{trade_date}",
            },
        ),
        (
            "vals_k1key_single_date_exact",
            {"cmd": "vals", "t": "日k", "k1": "key:600633", "k2": f"key:{trade_date}"},
        ),
    ]

    attempts: list[dict[str, Any]] = []
    best: dict[str, Any] | None = None
    for name, params in key_variants:
        record = client.request(params, timeout=timeout)
        record["variant"] = name
        attempts.append(strip_payload(record))
        if best is None and is_hit(record) and (record.get("row_count") or 0) > 50:
            best = {"variant": name, **strip_payload(record)}

    projection: dict[str, Any] = {"tested": False}
    if best is not None:
        base_params = dict(best["params"])
        fields = "code,date,close,amount,turnover,total_mv,float_mv,total_share,float_share,pe_ttm,pb,is_st"
        proj_attempts = []
        proj_hit = None
        for key in ("f", "fields", "get", "sel", "cols"):
            params = dict(base_params)
            params[key] = fields
            record = client.request(params, timeout=timeout)
            record["projection_param"] = key
            proj_attempts.append(strip_payload(record))
            if proj_hit is None and is_hit(record):
                base_bytes = best.get("bytes") or 0
                proj_bytes = record.get("bytes") or 0
                proj_hit = {
                    "param": key,
                    "bytes": proj_bytes,
                    "base_bytes": base_bytes,
                    "bytes_ratio": round(proj_bytes / base_bytes, 4) if base_bytes else None,
                    "elapsed_ms": record.get("elapsed_ms"),
                    "row_count": record.get("row_count"),
                    "sample_row": record.get("sample_row"),
                }
        projection = {"tested": True, "hit": proj_hit, "attempts": proj_attempts}

    return {
        "trade_date": trade_date,
        "best": best,
        "attempts": attempts,
        "field_projection": projection,
    }


def probe_adjust_factors(
    client: StockDBHttp, symbols: list[str], trade_date: str, days: int
) -> dict[str, Any]:
    """探测 `复权` 表结构，并按 SDK 口径导出 raw/cum/hfq/qfq 样本。

    上游 SDK 口径（pybao/stock_sdk.py::_apply_fq_in_memory）：
        qfq: price / (cum_latest / cum_current)
        hfq: price / (1 / cum_current) = price * cum_current
    """
    end_dt = datetime.strptime(trade_date, "%Y%m%d")
    start_dt = end_dt - timedelta(days=days)
    start_date = start_dt.strftime("%Y%m%d")

    per_symbol: dict[str, Any] = {}
    for symbol in symbols:
        fq_variants = [
            {"cmd": "get", "t": "复权", "k1": f"key:{symbol}", "k2": "fwd:19900101,29991231"},
            {"cmd": "vals", "t": "复权", "k1": f"key:{symbol}", "k2": "fwd:19900101,29991231"},
            {"cmd": "get", "t": "复权", "k1": f"key:{symbol}", "k2": "mat:*"},
            {"cmd": "vals", "t": "复权", "k1": f"key:{symbol}", "k2": "mat:*"},
            {"cmd": "get", "t": f"复权:{symbol}:*"},
        ]
        fq_attempts = []
        fq_hit = None
        fq_payload = None
        for params in fq_variants:
            record = client.request(params)
            fq_attempts.append(strip_payload(record))
            if fq_hit is None and is_hit(record):
                fq_hit = strip_payload(record)
                fq_payload = record.get("_payload")

        daily = client.request(
            {
                "cmd": "vals",
                "t": "日k",
                "k1": f"key:{symbol}",
                "k2": f"fwd:{start_date},{trade_date}",
            }
        )
        raw_rows = [r for r in extract_rows(daily.get("_payload")) if isinstance(r, dict)]

        entry: dict[str, Any] = {
            "adjust_table": {"hit": fq_hit, "attempts": fq_attempts},
            "daily_rows": len(raw_rows),
            "daily_error": daily.get("error"),
        }

        factors = normalize_factors(fq_payload) if fq_payload is not None else []
        entry["factor_count"] = len(factors)
        entry["factor_sample"] = factors[:5]
        if factors and raw_rows:
            entry["derived_sample"] = build_derived_sample(symbol, raw_rows, factors)
        per_symbol[symbol] = entry

    return {
        "start_date": start_date,
        "end_date": trade_date,
        "symbols": per_symbol,
        "note": (
            "derived_sample 用于在 qh 侧与 Sina/GM hfq 序列比对："
            "同一标的 hfq_stockdb / hfq_sina 若为常数比例，说明复权口径可解释。"
        ),
    }


def normalize_factors(payload: Any) -> list[dict[str, Any]]:
    """把 `复权` 返回体归一成 [{date, cum}]，兼容多种返回形态。"""
    factors: list[dict[str, Any]] = []
    rows = extract_rows(payload)
    for row in rows:
        date_value: Any = None
        cum_value: Any = None
        if isinstance(row, dict):
            for key in ("date", "trade_date", "day", "d"):
                if row.get(key) is not None:
                    date_value = row.get(key)
                    break
            for key in ("cum", "factor", "adj", "cumfactor", "cum_factor"):
                if row.get(key) is not None:
                    cum_value = row.get(key)
                    break
            if date_value is None and cum_value is None:
                factors.append({"raw": row})
                continue
        elif isinstance(row, (list, tuple)) and len(row) >= 2:
            # 实测形态：["复权:600633:20260612", {div,give,trans,mult,cum}]
            key_text = str(row[0])
            parts = key_text.split(":")
            date_value = parts[-1] if parts else key_text
            second = row[1]
            if isinstance(second, dict):
                for key in ("cum", "factor", "adj", "cumfactor", "cum_factor"):
                    if second.get(key) is not None:
                        cum_value = second.get(key)
                        break
            else:
                cum_value = second
        else:
            factors.append({"raw": row})
            continue
        try:
            cum_float = float(cum_value)
        except (TypeError, ValueError):
            cum_float = None
        factors.append({"date": str(date_value)[:8], "cum": cum_float})
    factors = [f for f in factors if f.get("cum") is not None]
    factors.sort(key=lambda item: str(item.get("date")))
    return factors


def build_derived_sample(
    symbol: str, raw_rows: list[dict[str, Any]], factors: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    dates = [str(f["date"]) for f in factors]
    cums = [float(f["cum"]) for f in factors]
    cum_latest = cums[-1] if cums else 1.0
    decimals = 3 if symbol.startswith(("1", "5")) else 2

    import bisect

    derived: list[dict[str, Any]] = []
    for row in raw_rows[-20:]:
        row_date = str(row.get("date") or row.get("trade_date") or "")[:8]
        close = row.get("close")
        if not row_date or close is None:
            continue
        idx = bisect.bisect_right(dates, row_date) - 1
        cum_current = cums[idx] if idx >= 0 else 1.0
        try:
            close_float = float(close)
        except (TypeError, ValueError):
            continue
        qfq_ratio = cum_latest / cum_current if cum_current else 1.0
        derived.append(
            {
                "date": row_date,
                "raw_close": close_float,
                "cum_current": cum_current,
                "cum_latest": cum_latest,
                "hfq_close": round(close_float * cum_current, decimals),
                "qfq_close": round(close_float / qfq_ratio, decimals) if qfq_ratio else None,
            }
        )
    return derived


def probe_board_table(client: StockDBHttp, symbol: str) -> dict[str, Any]:
    """探测 `板块` 表（申万一/二/三级 + 概念）是否可通过 HTTP 读取。"""
    variants = [
        {"cmd": "get", "t": "板块"},
        {"cmd": "keys", "t": "板块"},
        {"cmd": "get", "t": "板块", "k1": "key:*"},
        {"cmd": "vals", "t": "板块", "k1": "key:*"},
        {"cmd": "get", "t": "板块*"},
        {"cmd": "vals", "t": "板块", "k1": f"key:{symbol}"},
    ]
    attempts = []
    hit = None
    for params in variants:
        record = client.request(params)
        attempts.append(strip_payload(record))
        if hit is None and is_hit(record):
            hit = strip_payload(record)
    return {"readable": hit is not None, "first_hit": hit, "attempts": attempts}


def probe_bridge_impact(
    client: StockDBHttp,
    bridge_url: str,
    trade_date: str,
    duration_seconds: float,
    timeout: float,
    token: str | None,
    heavy_params: dict[str, str] | None = None,
) -> dict[str, Any]:
    """重查询期间并发探测 bridge /health 延迟，判断是否拖慢交易进程。"""
    latencies: list[float] = []
    errors: list[str] = []
    stop_flag = threading.Event()

    def poll() -> None:
        health_url = bridge_url.rstrip("/") + "/health"
        while not stop_flag.is_set():
            started = time.monotonic()
            try:
                req = urllib.request.Request(health_url)
                if token:
                    req.add_header("Authorization", f"Bearer {token}")
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    resp.read()
                latencies.append((time.monotonic() - started) * 1000)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")
            time.sleep(0.2)

    baseline_thread = threading.Thread(target=poll, daemon=True)
    baseline_thread.start()
    time.sleep(min(3.0, duration_seconds))
    baseline = summarize_latency(latencies)
    latencies.clear()

    heavy = client.request(
        dict(
            heavy_params
            or {
                # 未找到可用截面形态时，用 mat 全扫作为负载发生器（实测约 43s）。
                "cmd": "vals",
                "t": "日k",
                "k1": "mat:.*",
                "k2": f"fwd:{trade_date},{trade_date}",
            }
        ),
        timeout=max(timeout, duration_seconds),
    )
    time.sleep(1.0)
    stop_flag.set()
    baseline_thread.join(timeout=3.0)

    return {
        "bridge_url": bridge_url,
        "baseline_health_latency_ms": baseline,
        "under_load_health_latency_ms": summarize_latency(latencies),
        "heavy_query": strip_payload(heavy),
        "health_errors": errors[:10],
        "health_error_count": len(errors),
    }


def summarize_latency(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0}
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "p50": round(statistics.median(ordered), 1),
        "p95": round(ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))], 1),
        "max": round(ordered[-1], 1),
    }


# ----------------------------------------------------------------------
# 交易时段保护
# ----------------------------------------------------------------------
def in_trading_window(now: datetime | None = None) -> bool:
    current = now or datetime.now(CST)
    if current.weekday() >= 5:
        return False
    minutes = current.hour * 60 + current.minute
    return (9 * 60 + 10) <= minutes <= (15 * 60 + 10)


def default_trade_date() -> str:
    cursor = datetime.now(CST).date()
    if datetime.now(CST).hour < 17:
        cursor -= timedelta(days=1)
    while cursor.weekday() >= 5:
        cursor -= timedelta(days=1)
    return cursor.strftime("%Y%m%d")


# ----------------------------------------------------------------------
# main
# ----------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="StockDB 能力实测（只读）")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--timeout", type=float, default=8.0, help="单次轻量请求超时（秒）")
    parser.add_argument(
        "--wildcard-timeout", type=float, default=60.0, help="全市场通配查询超时（秒）"
    )
    parser.add_argument("--trade-date", default=None, help="YYYYMMDD，默认取最近工作日")
    parser.add_argument(
        "--symbols",
        default=",".join(DEFAULT_SAMPLE_SYMBOLS),
        help="样本股票，逗号分隔",
    )
    parser.add_argument("--factor-days", type=int, default=400, help="复权样本回看自然日")
    parser.add_argument(
        "--stockdb-dir",
        default=os.getenv("STOCKDB_DIR", r"C:\Users\Xuefe\Downloads\stockdb"),
        help="stockdb 安装目录，用于记录引擎文件版本信息",
    )
    parser.add_argument("--bridge-url", default="http://127.0.0.1:4400")
    parser.add_argument("--bridge-token", default=os.getenv("GMTRADE_BRIDGE_BEARER_TOKEN", ""))
    parser.add_argument("--skip-wildcard", action="store_true", help="跳过全市场通配查询")
    parser.add_argument("--skip-bridge-impact", action="store_true", help="跳过 bridge 延迟对照")
    parser.add_argument("--force", action="store_true", help="交易时段强制执行重查询")
    parser.add_argument("--output", default=None, help="报告 JSON 输出路径")
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - 老版本控制台忽略
        pass

    args = build_parser().parse_args(argv)
    trade_date = (args.trade_date or default_trade_date()).replace("-", "")
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    client = StockDBHttp(args.host, args.port, args.timeout)

    heavy_allowed = args.force or not in_trading_window()
    report: dict[str, Any] = {
        "generated_at": datetime.now(CST).isoformat(),
        "stockdb": {"host": args.host, "port": args.port},
        "trade_date": trade_date,
        "sample_symbols": symbols,
        "trading_window": in_trading_window(),
        "heavy_probe_allowed": heavy_allowed,
    }

    print("[1/6] 引擎版本/信息探测 ...")
    report["version_probe"] = probe_version(client)
    report["install_dir"] = probe_install_dir(args.stockdb_dir)

    print(f"[2/6] 可读表探测（{len(CANDIDATE_TABLES)} 张候选表）...")
    report["tables"] = probe_tables(client, trade_date, symbols[0] if symbols else "600633")

    print("[3/6] 复权因子表 + hfq/qfq 推导样本 ...")
    report["adjust_factors"] = probe_adjust_factors(
        client, symbols, trade_date, args.factor_days
    )

    print("[4/6] 板块表探测 ...")
    report["board_table"] = probe_board_table(client, symbols[0] if symbols else "600633")

    if args.skip_wildcard or not heavy_allowed:
        report["wildcard"] = {
            "skipped": True,
            "reason": "skip_wildcard" if args.skip_wildcard else "trading_window_guard",
        }
        print("[5/6] 全市场通配查询：已跳过")
    else:
        print("[5/6] 全市场通配查询 + 字段投影（可能耗时较长）...")
        report["wildcard"] = probe_wildcard(client, trade_date, args.wildcard_timeout)

    if args.skip_bridge_impact or not heavy_allowed:
        report["bridge_impact"] = {
            "skipped": True,
            "reason": "skip_bridge_impact" if args.skip_bridge_impact else "trading_window_guard",
        }
        print("[6/6] bridge 延迟对照：已跳过")
    else:
        print("[6/6] bridge /health 延迟对照（重查询期间）...")
        wildcard_best = (report.get("wildcard") or {}).get("best")
        report["bridge_impact"] = probe_bridge_impact(
            client,
            args.bridge_url,
            trade_date,
            duration_seconds=args.wildcard_timeout,
            timeout=args.timeout,
            token=args.bridge_token or None,
            heavy_params=(wildcard_best or {}).get("params"),
        )

    report["verdict"] = build_verdict(report)
    print_summary(report)

    output_path = args.output or os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "..",
        "logs",
        f"stockdb_capability_probe_{datetime.now(CST).strftime('%Y%m%d_%H%M%S')}.json",
    )
    output_path = os.path.abspath(output_path)
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    print(f"\n报告已写入: {output_path}")
    return 0


def build_verdict(report: dict[str, Any]) -> dict[str, Any]:
    tables = report.get("tables") or {}
    adjust = report.get("adjust_factors") or {}
    wildcard = report.get("wildcard") or {}
    board = report.get("board_table") or {}

    factor_ok = any(
        (entry.get("factor_count") or 0) > 0 for entry in (adjust.get("symbols") or {}).values()
    )
    wildcard_best = wildcard.get("best") if not wildcard.get("skipped") else None
    projection = (wildcard.get("field_projection") or {}).get("hit") if wildcard_best else None

    impact = report.get("bridge_impact") or {}
    base = (impact.get("baseline_health_latency_ms") or {}).get("p95")
    under = (impact.get("under_load_health_latency_ms") or {}).get("p95")
    latency_delta = round(under - base, 1) if isinstance(base, (int, float)) and isinstance(under, (int, float)) else None

    return {
        "adjust_table_readable": bool(tables.get("复权", {}).get("readable")) or factor_ok,
        "adjust_factor_sample_ok": factor_ok,
        "board_table_readable": bool(board.get("readable")),
        "wildcard_supported": wildcard_best is not None,
        "wildcard_variant": (wildcard_best or {}).get("variant"),
        "wildcard_rows": (wildcard_best or {}).get("row_count"),
        "wildcard_elapsed_ms": (wildcard_best or {}).get("elapsed_ms"),
        "wildcard_bytes": (wildcard_best or {}).get("bytes"),
        "field_projection_param": (projection or {}).get("param"),
        "field_projection_bytes_ratio": (projection or {}).get("bytes_ratio"),
        "bridge_health_p95_delta_ms": latency_delta,
        "bridge_health_error_count": impact.get("health_error_count"),
    }


def print_summary(report: dict[str, Any]) -> None:
    verdict = report["verdict"]
    print("\n================ 实测结论 ================")
    print(f"trade_date              : {report['trade_date']}")
    readable = [name for name, item in (report.get("tables") or {}).items() if item.get("readable")]
    print(f"可读表                  : {', '.join(readable) if readable else '(无)'}")
    print(f"复权表可读              : {verdict['adjust_table_readable']}")
    print(f"复权因子样本可用        : {verdict['adjust_factor_sample_ok']}")
    print(f"板块表可读              : {verdict['board_table_readable']}")
    print(f"全市场通配支持          : {verdict['wildcard_supported']} (variant={verdict['wildcard_variant']})")
    print(
        f"通配返回                : rows={verdict['wildcard_rows']} "
        f"bytes={verdict['wildcard_bytes']} elapsed_ms={verdict['wildcard_elapsed_ms']}"
    )
    print(
        f"字段投影                : param={verdict['field_projection_param']} "
        f"bytes_ratio={verdict['field_projection_bytes_ratio']}"
    )
    print(
        f"bridge /health p95 增量  : {verdict['bridge_health_p95_delta_ms']} ms "
        f"(errors={verdict['bridge_health_error_count']})"
    )
    print("==========================================")


if __name__ == "__main__":
    raise SystemExit(main())
