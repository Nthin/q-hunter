#!/usr/bin/env python3
"""StockDB MCP P2 研究通道：历史 tick / 竞价 / 两融样本拉取（plan §3 P2、§5 Phase 3）。

用途：为 ``abr`` 因子与 4 个 tick 冻结策略（impact_sweep_recovery /
liquidity_crash_recovery / intraday_execution_follow / liquidity_toxicity_alert）
做离线可行性验证。

严格边界：
- 样本只落研究目录 ``data/research/stockdb_mcp/``，**不写任何生产表**；
- 单票限速拉取，不做全市场扫描；
- MCP tick 为盘后 15:00 更新的历史数据，**不满足盘中实时需求**，
  策略解冻仍需实时源，本脚本只产出"字段是否够算 abr"的结论。

用法（容器内）：
    python -m scripts.stockdb_mcp_tick_research --symbols 000001,600519 \
        --trade-date 2026-07-30 --count 200
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from app.core.config import settings  # noqa: E402
from app.services.data.provider_base import ProviderStatus  # noqa: E402
from app.services.data.stockdb_mcp_provider import (  # noqa: E402
    get_stockdb_mcp_provider,
)

_CST = ZoneInfo("Asia/Shanghai")
RESEARCH_DIR = _REPO_ROOT / "data" / "research" / "stockdb_mcp"

# abr = 主动买入量 / 总成交量；判定 tick 字段是否足以推断买卖方向
_ABR_REQUIRED_ANY = (
    ("a1_p", "b1_p"),  # 五档买卖一价 → 可按成交价靠档推断方向
    ("current", "volume"),  # 逐笔价量 → 可用价格变动近似推断
)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="StockDB MCP tick/竞价研究样本拉取")
    parser.add_argument(
        "--symbols", default="000001,600519", help="逗号分隔标的（单票串行拉取）"
    )
    parser.add_argument("--trade-date", required=True, help="目标交易日 YYYY-MM-DD")
    parser.add_argument("--count", type=int, default=100, help="每票 tick 条数")
    parser.add_argument(
        "--include-mtss", action="store_true", help="附带拉取两融明细（无生产消费方）"
    )
    parser.add_argument(
        "--output-dir", default=None, help="覆盖默认研究目录（不得指向生产表路径）"
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    if not settings.stockdb_mcp_enabled:
        print("STOCKDB_MCP_ENABLED=false：拒绝发起在线调用", file=sys.stderr)
        return 2

    out_dir = Path(args.output_dir) if args.output_dir else RESEARCH_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    provider = get_stockdb_mcp_provider()
    symbols = [s.strip() for s in str(args.symbols).split(",") if s.strip()]
    trade_date = str(args.trade_date)

    report: dict[str, Any] = {
        "generated_at": datetime.now(_CST).isoformat(timespec="seconds"),
        "trade_date": trade_date,
        "symbols": symbols,
        "note": "历史盘后数据；不满足盘中实时需求，不写生产表",
        "samples": {},
    }

    for symbol in symbols:
        entry: dict[str, Any] = {}

        ticks = provider.get_ticks(symbol, f"{trade_date} 15:00:00", args.count)
        entry["ticks"] = _summarize_rows(ticks)
        if ticks.status == ProviderStatus.OK:
            _dump(out_dir, f"ticks_{symbol}_{trade_date}", ticks.data)
            entry["abr_feasibility"] = _assess_abr(ticks.data)

        auction = provider.get_call_auction(symbol, trade_date, trade_date)
        entry["call_auction"] = _summarize_rows(auction)
        if auction.status == ProviderStatus.OK:
            _dump(out_dir, f"call_auction_{symbol}_{trade_date}", auction.data)

        if args.include_mtss:
            mtss = provider.get_mtss(symbol, trade_date, trade_date)
            entry["mtss"] = _summarize_rows(mtss)
            if mtss.status == ProviderStatus.OK:
                _dump(out_dir, f"mtss_{symbol}_{trade_date}", mtss.data)

        report["samples"][symbol] = entry

    report["conclusion"] = _conclude(report)
    report_path = out_dir / f"research_report_{trade_date}.json"
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    print(f"研究样本已写入 {out_dir}")
    print(json.dumps(report["conclusion"], ensure_ascii=False, indent=2))
    return 0


def _summarize_rows(result: Any) -> dict[str, Any]:
    rows = result.data if isinstance(result.data, list) else None
    return {
        "status": result.status.value,
        "row_count": len(rows) if rows is not None else None,
        "elapsed_ms": result.query_info.get("elapsed_ms"),
        "fields": sorted(rows[0].keys()) if rows and isinstance(rows[0], dict) else None,
        "reason": result.degrade_reason or result.error_message,
    }


def _assess_abr(data: Any) -> dict[str, Any]:
    """判定 tick 字段是否支持离线计算 abr（主动买入比）。"""
    rows = data if isinstance(data, list) else []
    fields = set(rows[0].keys()) if rows and isinstance(rows[0], dict) else set()
    satisfied = [
        combo for combo in _ABR_REQUIRED_ANY if all(f in fields for f in combo)
    ]
    return {
        "available_fields": sorted(fields),
        "satisfied_field_combos": [list(combo) for combo in satisfied],
        "offline_computable": bool(satisfied),
        "blocker": (
            None
            if satisfied
            else "缺少五档盘口或逐笔价量字段，无法推断主动买卖方向"
        ),
        "realtime_blocker": "MCP tick 为盘后历史数据，策略解冻仍需实时 tick/L2 源",
    }


def _conclude(report: dict[str, Any]) -> dict[str, Any]:
    offline_ok = [
        symbol
        for symbol, entry in report["samples"].items()
        if (entry.get("abr_feasibility") or {}).get("offline_computable")
    ]
    return {
        "abr_offline_feasible_symbols": offline_ok,
        "abr_offline_feasible": bool(offline_ok),
        "tick_strategy_unfreeze_conditions": [
            "abr 因子实现（离线可行性由本报告给出）",
            "稳定的**实时** tick/L2 源（MCP 历史 tick 不满足）",
            "策略逻辑落地并产出非零分布",
        ],
    }


def _dump(out_dir: Path, name: str, data: Any) -> None:
    (out_dir / f"{name}.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    rows = data if isinstance(data, list) else None
    if not rows or not isinstance(rows[0], dict):
        return
    columns = sorted({key for row in rows if isinstance(row, dict) for key in row})
    with (out_dir / f"{name}.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            if isinstance(row, dict):
                writer.writerow(row)


if __name__ == "__main__":
    raise SystemExit(main())
