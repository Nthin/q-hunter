"""测试共享 fixture（in-memory SQLite + 工厂助手）。

- in_memory_db：每个测试函数级的隔离 SQLite session。
- session_factory / snapshot_factory / trade_factory / decision_snapshot_factory：
  最小化构造测试用 ORM 对象的便捷工厂，避开掘金 bridge 等外部依赖。

注意：`PaperDailySnapshot` 在生产使用 TimescaleDB hypertable，主键
`(id, time)` + `id autoincrement=True`。SQLite 不支持复合主键
autoincrement，因此 conftest 内全局把 `id.autoincrement` 关闭并要求
fixture 显式分配 id。生产 schema 不受影响。
"""

from __future__ import annotations

import itertools
from datetime import datetime, timezone
from typing import Any, Callable

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.models import (
    Base,
    DecisionSnapshot,
    PaperDailySnapshot,
    PaperTrade,
    PaperTradingSession,
    StrategyGroup,
)

# 一次性 patch：关闭 PaperDailySnapshot.id 的 autoincrement，使 SQLite
# 能落库；fixture 内显式赋 id。生产 postgres/timescaledb 不受影响。
PaperDailySnapshot.__table__.c.id.autoincrement = False


@pytest.fixture()
def in_memory_db() -> Session:
    """每个测试一个独立 in-memory SQLite session。"""
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    db = Session(engine, future=True)
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


@pytest.fixture()
def make_group(in_memory_db: Session) -> Callable[..., StrategyGroup]:
    """创建 StrategyGroup 工厂。"""
    counter = itertools.count(1)

    def _make(name: str | None = None) -> StrategyGroup:
        actual_name = name or f"group-{next(counter)}"
        group = StrategyGroup(name=actual_name)
        in_memory_db.add(group)
        in_memory_db.commit()
        in_memory_db.refresh(group)
        return group

    return _make


@pytest.fixture()
def make_session(
    in_memory_db: Session,
    make_group: Callable[..., StrategyGroup],
) -> Callable[..., PaperTradingSession]:
    """创建 PaperTradingSession 工厂。

    默认 baseline=initial_cash=100_000，started_at=2026-01-05 00:00 UTC，
    status='active'。
    """

    default_started_at = datetime(2026, 1, 5, tzinfo=timezone.utc)

    def _make(
        *,
        group: StrategyGroup | None = None,
        status: str = "active",
        initial_cash: float = 100_000.0,
        baseline_equity: float | None = None,
        started_at: datetime | None = None,
    ) -> PaperTradingSession:
        if group is None:
            group = make_group()
        session = PaperTradingSession(
            group_id=group.id,
            status=status,
            initial_cash=initial_cash,
            baseline_equity=initial_cash if baseline_equity is None else baseline_equity,
            started_at=started_at or default_started_at,
        )
        in_memory_db.add(session)
        in_memory_db.commit()
        in_memory_db.refresh(session)
        return session

    return _make


@pytest.fixture()
def make_daily_snapshots(
    in_memory_db: Session,
) -> Callable[..., list[PaperDailySnapshot]]:
    """根据 [(trade_date, portfolio_value, cash?), ...] 批量构造日级快照。

    `trade_date` 必须是 ISO 字符串 'YYYY-MM-DD'。`time` 自动设为该日期 09:30 UTC。
    `id` 在 fixture 内统一递增。
    """
    counter = itertools.count(1)

    def _make(
        session: PaperTradingSession,
        rows: list[tuple[str, float] | tuple[str, float, float]],
    ) -> list[PaperDailySnapshot]:
        out: list[PaperDailySnapshot] = []
        for row in rows:
            trade_date = row[0]
            portfolio_value = float(row[1])
            cash = float(row[2]) if len(row) >= 3 else portfolio_value
            ts = datetime.fromisoformat(trade_date).replace(
                hour=9, minute=30, tzinfo=timezone.utc
            )
            snap = PaperDailySnapshot(
                id=next(counter),
                session_id=session.id,
                trade_date=trade_date,
                time=ts,
                portfolio_value=portfolio_value,
                cash=cash,
            )
            in_memory_db.add(snap)
            out.append(snap)
        in_memory_db.commit()
        for s in out:
            in_memory_db.refresh(s)
        return out

    return _make


@pytest.fixture()
def make_trade(
    in_memory_db: Session,
) -> Callable[..., PaperTrade]:
    """创建 PaperTrade 工厂。"""
    counter = itertools.count(1)

    def _make(
        *,
        session: PaperTradingSession,
        symbol: str = "SHSE.600000",
        direction: str = "buy",
        order_status: str = "filled",
        quantity: int = 100,
        filled_price: float | None = 10.0,
        filled_quantity: int = 100,
        gross_pnl: float | None = None,
        net_pnl: float | None = None,
        trigger_strategy_code: str | None = None,
        filled_at: datetime | None = None,
    ) -> PaperTrade:
        idx = next(counter)
        trade = PaperTrade(
            session_id=session.id,
            symbol=symbol,
            direction=direction,
            order_status=order_status,
            idempotency_key=f"test-{session.id}-{idx}",
            quantity=quantity,
            filled_price=filled_price,
            filled_quantity=filled_quantity,
            gross_pnl=gross_pnl,
            net_pnl=net_pnl,
            trigger_strategy_code=trigger_strategy_code,
            filled_at=filled_at or datetime(2026, 1, 5, 14, tzinfo=timezone.utc),
        )
        in_memory_db.add(trade)
        in_memory_db.commit()
        in_memory_db.refresh(trade)
        return trade

    return _make


@pytest.fixture()
def make_decision_snapshot(
    in_memory_db: Session,
) -> Callable[..., DecisionSnapshot]:
    """创建 DecisionSnapshot 工厂。"""

    def _make(
        *,
        session: PaperTradingSession,
        symbol: str,
        decision_time: datetime | None = None,
        hunt_signals: list[dict[str, Any]] | None = None,
        avoid_hits: list[dict[str, Any]] | None = None,
        final_action: str = "OPEN",
        final_score: float | None = 0.5,
        linked_trade_id: int | None = None,
    ) -> DecisionSnapshot:
        decision = DecisionSnapshot(
            context_type="paper_trading",
            context_id=session.id,
            symbol=symbol,
            decision_time=decision_time
            or datetime(2026, 1, 5, 9, 30, tzinfo=timezone.utc),
            hunt_signals=hunt_signals or [],
            avoid_hits=avoid_hits or [],
            final_action=final_action,
            final_score=final_score,
            linked_trade_id=linked_trade_id,
        )
        in_memory_db.add(decision)
        in_memory_db.commit()
        in_memory_db.refresh(decision)
        return decision

    return _make


__all__ = [
    "in_memory_db",
    "make_group",
    "make_session",
    "make_daily_snapshots",
    "make_trade",
    "make_decision_snapshot",
]
