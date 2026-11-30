#!/usr/bin/env python3
"""从 q_hunter_app 容器内只读导出指定交易日的完整决策快照。"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.db.engine import SessionLocal
from app.db.models import DecisionSnapshot

CST = ZoneInfo("Asia/Shanghai")


def main() -> int:
    parser = argparse.ArgumentParser(description="只读导出模拟盘决策快照")
    parser.add_argument("--date", required=True, help="目标交易日 YYYY-MM-DD（CST）")
    parser.add_argument("--session-id", type=int, required=True)
    args = parser.parse_args()

    trade_date = datetime.strptime(args.date, "%Y-%m-%d").date()
    day_start = datetime.combine(trade_date, time.min, tzinfo=CST).astimezone(
        timezone.utc
    )
    day_end = day_start + timedelta(days=1)

    db = SessionLocal()
    try:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        rows = (
            db.query(DecisionSnapshot)
            .filter(
                DecisionSnapshot.context_type == "paper_trading",
                DecisionSnapshot.context_id == args.session_id,
                DecisionSnapshot.decision_time >= day_start,
                DecisionSnapshot.decision_time < day_end,
            )
            .order_by(DecisionSnapshot.decision_time, DecisionSnapshot.id)
            .all()
        )
        items = [
            {
                "id": row.id,
                "session_id": row.context_id,
                "symbol": row.symbol,
                "decision_time": row.decision_time.isoformat(),
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "final_action": row.final_action,
                "final_score": row.final_score,
                "reason_summary": row.reason_summary,
                "linked_trade_id": row.linked_trade_id,
                "detail": row.extra or {},
                "hunt_signals": row.hunt_signals or [],
                "avoid_hits": row.avoid_hits or [],
            }
            for row in rows
        ]
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "source": "decision_snapshots",
                    "date": args.date,
                    "session_id": args.session_id,
                    "exported_at": datetime.now(timezone.utc).isoformat(),
                    "items": items,
                    "total": len(items),
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
    finally:
        db.rollback()
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
