#!/usr/bin/env python3
"""StockDB 在线 MCP Phase 0 探测脚本（plan §5 Phase 0）。

在 qh 容器内运行，逐项探测 12 个候选工具，记录延迟、行数、新鲜度与
**按日最终成功率**（宽窗重试后当晚是否拿到数据），输出 JSON 供 5 日汇总。

用法（容器内）：
    python -m scripts.stockdb_mcp_probe --output /tmp/mcp_probe_20260730.json
    python -m scripts.stockdb_mcp_probe --trade-date 2026-07-30 --tools-list

护栏：单票探测、请求间隔由 provider 统一限速；不做全市场逐票扫描。
``STOCKDB_MCP_ENABLED`` 为 false 时默认直接退出，避免误发在线请求；
Phase 0 需在服务总开关开启**之前**取证，可用 ``--force-enable`` 仅在
本脚本进程内临时开启总开关（预算/限速/熔断护栏不变，不影响服务进程）。
"""

from __future__ import annotations

import argparse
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
from app.services.data.stockdb_mcp_shadow_service import (  # noqa: E402
    StockDBMcpShadowService,
)

_CST = ZoneInfo("Asia/Shanghai")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="StockDB MCP Phase 0 探测")
    parser.add_argument(
        "--trade-date", default=None, help="目标交易日 YYYY-MM-DD（默认最近已收盘）"
    )
    parser.add_argument("--output", default=None, help="JSON 输出路径")
    parser.add_argument(
        "--tools-list",
        action="store_true",
        help="额外调用 tools/list 记录服务端工具数（校验 40 工具口径）",
    )
    parser.add_argument(
        "--history",
        action="store_true",
        help="仅汇总已缓存的 5 日探测历史，不发起新的在线调用",
    )
    parser.add_argument(
        "--force-enable",
        action="store_true",
        help=(
            "仅在本脚本进程内临时开启 STOCKDB_MCP_ENABLED（Phase 0 先取证、"
            "后开服务总开关的正确顺序）；预算/限速/熔断护栏照常生效"
        ),
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    service = StockDBMcpShadowService()

    payload: dict[str, Any] = {
        "generated_at": datetime.now(_CST).isoformat(timespec="seconds"),
        "config": service.enabled_snapshot(),
    }

    if args.history:
        payload["history"] = service.load_probe_history()
        payload["history_summary"] = _summarize(payload["history"])
    else:
        from app.services.stockdb_mcp_mirror_service import in_trading_window

        if in_trading_window():
            # plan §4.6：盘中一律不发起 MCP 在线调用，--force-enable 也不例外
            print(
                "盘中时段（09:15–15:30）禁止发起 StockDB MCP 在线探测，请盘后重试",
                file=sys.stderr,
            )
            return 3
        if args.force_enable and not settings.stockdb_mcp_enabled:
            # 仅本进程生效：Phase 0 在服务总开关开启前取证（plan §5 顺序）
            settings.stockdb_mcp_enabled = True
            payload["config"] = service.enabled_snapshot()
            print(
                "警告：--force-enable 已在本进程临时开启 STOCKDB_MCP_ENABLED"
                "（不影响服务进程；预算/限速/熔断护栏照常生效）",
                file=sys.stderr,
            )
        if not settings.stockdb_mcp_enabled:
            print(
                "STOCKDB_MCP_ENABLED=false：拒绝发起在线探测"
                "（--history 查看历史；Phase 0 取证请加 --force-enable）",
                file=sys.stderr,
            )
            return 2
        if args.tools_list:
            tools = service.provider.probe_tools()
            payload["tools_list"] = {
                "status": tools.status.value,
                "tool_count": tools.query_info.get("tool_count"),
                "elapsed_ms": tools.query_info.get("elapsed_ms"),
                "names": tools.data,
            }
        payload["probe"] = service.probe_candidate_tools(args.trade_date)
        payload["history"] = service.load_probe_history()
        payload["history_summary"] = _summarize(payload["history"])

    text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"已写入 {args.output}")
    else:
        print(text)
    return 0


def _summarize(history: list[dict[str, Any]]) -> dict[str, Any]:
    """按日最终成功率汇总；逐工具统计达标天数。"""
    if not history:
        return {"days": 0}
    rates = [float(entry.get("daily_success_rate") or 0.0) for entry in history]
    per_tool: dict[str, dict[str, int]] = {}
    for entry in history:
        for tool, probe in (entry.get("probes") or {}).items():
            bucket = per_tool.setdefault(tool, {"ok_days": 0, "days": 0})
            bucket["days"] += 1
            if probe.get("ok"):
                bucket["ok_days"] += 1
    return {
        "days": len(history),
        "daily_success_rate_avg": round(sum(rates) / len(rates), 4),
        "daily_success_rate_min": round(min(rates), 4),
        "per_tool": {
            tool: {
                **bucket,
                "ok_rate": round(bucket["ok_days"] / bucket["days"], 4)
                if bucket["days"]
                else 0.0,
            }
            for tool, bucket in sorted(per_tool.items())
        },
        "acceptance_note": (
            "按日最终成功率 ≥0.80 且连续 5 个交易日为 Phase 0 验收线；"
            "对现有源可用率为 0 的维度（资金流/指数权重）按净改善评估，不一票否决"
        ),
    }


if __name__ == "__main__":
    raise SystemExit(main())
