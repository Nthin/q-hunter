#!/usr/bin/env python3
"""从 q_hunter_app 容器内只读导出指定交易日的「按日期冻结」证据。

背景（R6，2026-10-20 裁决「改为按日期冻结」）：
- API 导出的 `trades.json` 是**会话级累计快照**（覆盖 session 创建日至今），
  补做往日验证时重导的是同一份累计文件，无法按目录日期分层归因；
- `session.json` 的 `input_manifest` 是「最近一次运行」口径，次日盘中被滚动
  覆盖，无法冻结目标日当时的 manifest。

导出单个 `daily-freeze.json`：目标日创建的订单（含原始撤单和成本字段）、
完整决策的动作计数、当日持久现金/权益/持仓快照、截至目标日的累计卖单成本小表，以及标有读取时间的 manifest。
补做往日时，滚动 manifest 不冒充当日，未记录的盘口或委托时现金不得事后补造。

与既有导出的关系：不替代 decisions.json（本就按日导出）；session.json /
trades.json 等会话级文件仍照旧保存，本导出只是追加按日口径，便于重建索引时
区分「文件存在」与「按日冻结」。
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.db.engine import SessionLocal

CST = ZoneInfo("Asia/Shanghai")

# 重建索引 / 分层归因需要的 manifest 键（时间戳与计数类，历史取值不可回溯的
# 键不在此列——那些键只能以「最近一次运行」口径保存，导出中会显式区分）。
_MANIFEST_KEYS = [
    "entry_funnel",
    "daily_perf",
    "daily_bars_runtime",
    "signal_ensemble",
    "score_audit",
    "config_generation",
    "runtime_versions",
    "intraday_bars_stats",
    "minute_bars_cache",
    "tick_data_coordinator",
    "risk_state",
    "time_stop_calendar_source",
    "time_stop_calendar_status",
    "time_stop_calendar_coverage_complete",
    "time_stop_skipped_calendar_unavailable",
    "entry_dispatch",
    "entry_slot",
    "limit_up_hold_cancel",
    "last_intraday_tick_completed_at",
    "partial_evaluation",
    "partial_evaluation_reason",
    "dragon_tiger_runtime",
    "config_generation_last_diff",
    "open_window_buy_budget_state",
    "time_stop_calendar_coverage",
]


def _day_bounds(date_str: str) -> tuple[datetime, datetime]:
    trade_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    day_start = datetime.combine(trade_date, time.min, tzinfo=CST).astimezone(
        timezone.utc
    )
    return day_start, day_start + timedelta(days=1)


def main() -> int:
    parser = argparse.ArgumentParser(description="只读导出按日期冻结的模拟盘证据")
    parser.add_argument("--date", required=True, help="目标交易日 YYYY-MM-DD（CST）")
    parser.add_argument("--session-id", type=int, required=True)
    args = parser.parse_args()

    day_start, day_end = _day_bounds(args.date)
    db = SessionLocal()
    try:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        # ---- 1) 当日 trades 切片（按 created_at CST 窗口过滤）----
        trades = (
            db.execute(
                text(
                    """
                select id, session_id, symbol, direction, order_status, quantity,
                       submitted_price, filled_price, filled_quantity,
                       commission, gross_pnl, net_pnl, trigger_strategy_code,
                       submitted_at, filled_at, created_at, extra
                from paper_trades_v2
                where session_id = :sid
                  and created_at >= :start and created_at < :end
                order by created_at, id
                """
                ),
                {"sid": args.session_id, "start": day_start, "end": day_end},
            )
            .mappings()
            .all()
        )
        trade_items = []
        for row in trades:
            item = dict(row)
            for key in ("submitted_at", "filled_at", "created_at"):
                if item.get(key) is not None:
                    item[key] = item[key].isoformat()
            trade_items.append(item)

        # ---- 2) 当日 decisions 聚合 + manifest 冻结 ----
        decision_stats = db.execute(
            text(
                """
                select final_action, count(*) as n
                from decision_snapshots
                where context_type = 'paper_trading' and context_id = :sid
                  and decision_time >= :start and decision_time < :end
                group by 1
                """
            ),
            {"sid": args.session_id, "start": day_start, "end": day_end},
        ).all()
        decisions_by_action = {action: n for action, n in decision_stats}
        decisions_total = sum(decisions_by_action.values())

        session = (
            db.execute(
                text(
                    "select id, input_manifest from paper_trading_sessions where id = :sid"
                ),
                {"sid": args.session_id},
            )
            .mappings()
            .first()
        )
        manifest = dict(session["input_manifest"] or {}) if session else {}
        manifest_slice = {
            key: manifest.get(key)
            for key in _MANIFEST_KEYS
            if manifest.get(key) is not None
        }
        manifest_slice.update(
            {
                k: v
                for k, v in manifest.items()
                if k.startswith(("score_audit.", "signal_ensemble."))
            }
        )

        # 累计 API 不含成本快照；即使中间几天未采集，后续盘后也能核历史卖单，不伪造缺失日的 manifest。
        sell_costs = (
            db.execute(
                text("""
            SELECT id, session_id, symbol, filled_price, filled_quantity, gross_pnl, net_pnl,
                   extra->'cost_basis_at_fill' AS cost_basis_at_fill,
                   extra->'realized_pnl_fee_total' AS realized_pnl_fee_total
            FROM paper_trades_v2 WHERE session_id=:sid AND direction='sell'
              AND extra->>'realized_fee_coverage'='full_lifecycle'
              AND created_at < :end AND COALESCE(filled_at,submitted_at,created_at) < :end
            ORDER BY id
        """),
                {"sid": args.session_id, "end": day_end},
            )
            .mappings()
            .all()
        )
        capital = (
            db.execute(
                text(
                    "SELECT session_id, trade_date, time, portfolio_value, cash, position_snapshot FROM paper_daily_snapshots WHERE session_id=:sid AND trade_date=:day ORDER BY time DESC LIMIT 1"
                ),
                {"sid": args.session_id, "day": args.date},
            )
            .mappings()
            .first()
        )
        if not session:
            raise ValueError(f"会话不存在: {args.session_id}")
        payload = {
            "schema_version": 2,
            "daily_capital": dict(capital) if capital is not None else None,
            "cumulative_sell_costs": {
                "total": len(sell_costs),
                "items": [dict(r) for r in sell_costs],
            },
            "source": "daily_freeze_export",
            "date": args.date,
            "session_id": args.session_id,
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "day_bounds_utc": [day_start.isoformat(), day_end.isoformat()],
            "trades_daily": {
                "total": len(trade_items),
                "by_direction": {
                    d: sum(1 for t in trade_items if t["direction"] == d)
                    for d in ("buy", "sell")
                },
                "items": trade_items,
            },
            "decisions_daily": {
                "total": decisions_total,
                "by_action": decisions_by_action,
            },
            # manifest 是「读取时刻」的当前值（最近一次运行口径）；当日窗口
            # 内的滚动历史无法回溯。显式标注读取时刻，禁止冒充当日时点值。
            "manifest_asof_run": {
                "read_at": datetime.now(timezone.utc).isoformat(),
                "note": "最近一次运行口径；补做往日验证时与当日不一致属预期",
                "keys": manifest_slice,
            },
        }
        print(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
        )
    finally:
        db.rollback()
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
