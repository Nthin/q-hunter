from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Sequence
from zoneinfo import ZoneInfo

from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.db.models import DecisionSnapshot
from app.domain.strategies.registry import get_registry

_CST = ZoneInfo("Asia/Shanghai")


def trade_datetime_cst(
    trade_date: str,
    hour: int,
    minute: int = 0,
    second: int = 0,
) -> datetime:
    """按 Asia/Shanghai 业务时间构造交易时点。"""
    return datetime.fromisoformat(
        f"{trade_date}T{hour:02d}:{minute:02d}:{second:02d}"
    ).replace(tzinfo=_CST)


def find_trade_decision_snapshot(
    db: Session,
    *,
    context_type: str,
    context_id: int,
    trade_id: int,
    symbol: str,
    trade_time_candidates: Sequence[datetime | None],
) -> DecisionSnapshot | None:
    """按 trade_id 查询决策快照：优先 linked_trade_id，回退 symbol+交易日窗口。"""
    decision = (
        db.query(DecisionSnapshot)
        .filter(
            DecisionSnapshot.context_type == context_type,
            DecisionSnapshot.context_id == context_id,
            DecisionSnapshot.linked_trade_id == trade_id,
        )
        .order_by(DecisionSnapshot.decision_time.desc())
        .first()
    )
    if decision is not None:
        return decision

    trade_time = next((item for item in trade_time_candidates if item is not None), None)
    if trade_time is None:
        return None

    if trade_time.tzinfo is None:
        trade_time = trade_time.replace(tzinfo=timezone.utc)
    trade_time = trade_time.astimezone(_CST)
    trade_day_start = datetime.combine(
        trade_time.date(),
        datetime.min.time(),
        tzinfo=_CST,
    )
    trade_day_end = trade_day_start + timedelta(days=1)

    return (
        db.query(DecisionSnapshot)
        .filter(
            DecisionSnapshot.context_type == context_type,
            DecisionSnapshot.context_id == context_id,
            DecisionSnapshot.symbol == symbol,
            DecisionSnapshot.decision_time >= trade_day_start,
            DecisionSnapshot.decision_time < trade_day_end,
        )
        .order_by(DecisionSnapshot.decision_time.desc())
        .first()
    )


def _enrich_signal(item: dict) -> dict:
    """为信号 dict 注入 strategy_name（来自 registry）。"""
    code = item.get("strategy_code")
    if code:
        meta = get_registry().get_meta(code)
        if meta:
            item = {**item, "strategy_name": meta.name}
    return item


def build_decision_snapshot_payload(
    decision: DecisionSnapshot,
    *,
    signal_dto_cls: type[BaseModel],
    include_detail: bool = False,
) -> dict[str, Any]:
    """组装决策快照 DTO 的公共字段。"""
    payload: dict[str, Any] = {
        "symbol": decision.symbol,
        "decision_time": decision.decision_time,
        "final_action": decision.final_action,
        "final_score": decision.final_score,
        "reason_summary": decision.reason_summary,
        "hunt_signals": [
            signal_dto_cls.model_validate(_enrich_signal(item))
            for item in (decision.hunt_signals or [])
        ],
        "avoid_hits": [
            signal_dto_cls.model_validate(_enrich_signal(item))
            for item in (decision.avoid_hits or [])
        ],
    }
    if include_detail:
        payload["detail"] = decision.extra or {}
    return payload
