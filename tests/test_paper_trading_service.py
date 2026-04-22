from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.engine import Base
from app.db.models import PaperTrade, PaperTradingSession, StrategyGroup
from app.services import paper_trading_service as pts
from app.services.paper_trading_service import PaperTradingService


class _DummyProvider:
    pass


class _DummyBridge:
    def get_account_snapshot(self):
        return {"cash": 0}

    def get_order(self, provider_order_id: str):
        return None


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(
        bind=engine,
        tables=[
            StrategyGroup.__table__,
            PaperTradingSession.__table__,
            PaperTrade.__table__,
        ],
    )
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def test_reconcile_orders_missing_pending_cancel_with_fills_becomes_terminal(
    db_session,
    monkeypatch,
):
    fixed_now = datetime(2026, 4, 22, 15, 0)
    monkeypatch.setattr(pts, "_utc_now", lambda: fixed_now)
    monkeypatch.setattr(pts, "AkshareProvider", _DummyProvider)

    group = StrategyGroup(name="g1")
    db_session.add(group)
    db_session.flush()

    session = PaperTradingSession(group_id=group.id)
    db_session.add(session)
    db_session.flush()

    trade = PaperTrade(
        session_id=session.id,
        symbol="000001.SZ",
        direction="buy",
        order_status="pending_cancel",
        bridge_order_id="bridge-1",
        quantity=100,
        filled_quantity=20,
        submitted_at=fixed_now - timedelta(hours=5),
        extra={"reconcile_missing_order_count": 2},
    )
    db_session.add(trade)
    db_session.commit()

    svc = PaperTradingService(db_session)
    svc.bridge = _DummyBridge()

    updated = svc.reconcile_orders(session.id)

    assert len(updated) == 1
    assert updated[0]["new_status"] == "partially_cancelled"

    db_session.refresh(trade)
    assert trade.order_status == "partially_cancelled"
    assert trade.filled_at == fixed_now


def test_reconcile_orders_missing_pending_cancel_without_fills_stays_unfilled(
    db_session,
    monkeypatch,
):
    fixed_now = datetime(2026, 4, 22, 15, 0)
    monkeypatch.setattr(pts, "_utc_now", lambda: fixed_now)
    monkeypatch.setattr(pts, "AkshareProvider", _DummyProvider)

    group = StrategyGroup(name="g1")
    db_session.add(group)
    db_session.flush()

    session = PaperTradingSession(group_id=group.id)
    db_session.add(session)
    db_session.flush()

    trade = PaperTrade(
        session_id=session.id,
        symbol="000001.SZ",
        direction="buy",
        order_status="pending_cancel",
        bridge_order_id="bridge-1",
        quantity=100,
        filled_quantity=0,
        submitted_at=fixed_now - timedelta(hours=5),
        extra={"reconcile_missing_order_count": 2},
    )
    db_session.add(trade)
    db_session.commit()

    svc = PaperTradingService(db_session)
    svc.bridge = _DummyBridge()

    updated = svc.reconcile_orders(session.id)

    assert len(updated) == 1
    assert updated[0]["new_status"] == "cancelled"

    db_session.refresh(trade)
    assert trade.order_status == "cancelled"
    assert trade.filled_at is None


def test_reconcile_orders_stale_pending_cancel_sell_auto_closes_partially_cancelled(
    db_session,
    monkeypatch,
):
    fixed_now = datetime(2026, 4, 22, 15, 0)
    monkeypatch.setattr(pts, "_utc_now", lambda: fixed_now)
    monkeypatch.setattr(pts, "AkshareProvider", _DummyProvider)

    class _BridgeWithPendingCancelOrder:
        def get_account_snapshot(self):
            return {"cash": 0}

        def get_order(self, provider_order_id: str):
            return {
                "order_status": "pending_cancel",
                "filled_quantity": 20,
            }

    group = StrategyGroup(name="g1")
    db_session.add(group)
    db_session.flush()

    session = PaperTradingSession(group_id=group.id)
    db_session.add(session)
    db_session.flush()

    trade = PaperTrade(
        session_id=session.id,
        symbol="000001.SZ",
        direction="sell",
        order_status="pending_cancel",
        bridge_order_id="bridge-1",
        quantity=100,
        filled_quantity=20,
        submitted_at=fixed_now - timedelta(hours=5),
        extra={
            "reconcile_missing_order_count": 2,
            "reconcile_pending_cancel_first_seen_at": (
                fixed_now - timedelta(hours=4, minutes=5)
            ).isoformat(),
        },
    )
    db_session.add(trade)
    db_session.commit()

    svc = PaperTradingService(db_session)
    svc.bridge = _BridgeWithPendingCancelOrder()

    updated = svc.reconcile_orders(session.id)

    assert len(updated) == 1
    assert updated[0]["new_status"] == "partially_cancelled"

    db_session.refresh(trade)
    assert trade.order_status == "partially_cancelled"
    assert trade.filled_at == fixed_now
    assert (
        trade.extra["reconcile_pending_cancel_first_seen_at"]
        == (fixed_now - timedelta(hours=4, minutes=5)).isoformat()
    )
    assert trade.extra["reconcile_pending_cancel_last_at"] == fixed_now.isoformat()
    assert (
        trade.extra["reconcile_pending_cancel_auto_closed_at"] == fixed_now.isoformat()
    )
    assert trade.extra["reconcile_pending_cancel_reason"] == (
        "bridge pending_cancel stale for 14700.0s"
    )


def test_reconcile_orders_stale_pending_cancel_without_fills_auto_closes_cancelled(
    db_session,
    monkeypatch,
):
    fixed_now = datetime(2026, 4, 22, 15, 0)
    monkeypatch.setattr(pts, "_utc_now", lambda: fixed_now)
    monkeypatch.setattr(pts, "AkshareProvider", _DummyProvider)

    class _BridgeWithPendingCancelOrder:
        def get_account_snapshot(self):
            return {"cash": 0}

        def get_order(self, provider_order_id: str):
            return {
                "order_status": "pending_cancel",
                "filled_quantity": 0,
            }

    group = StrategyGroup(name="g1")
    db_session.add(group)
    db_session.flush()

    session = PaperTradingSession(group_id=group.id)
    db_session.add(session)
    db_session.flush()

    trade = PaperTrade(
        session_id=session.id,
        symbol="000001.SZ",
        direction="sell",
        order_status="pending_cancel",
        bridge_order_id="bridge-1",
        quantity=100,
        filled_quantity=0,
        submitted_at=fixed_now - timedelta(hours=5),
        extra={
            "reconcile_missing_order_count": 2,
            "reconcile_pending_cancel_first_seen_at": (
                fixed_now - timedelta(hours=4, minutes=5)
            ).isoformat(),
        },
    )
    db_session.add(trade)
    db_session.commit()

    svc = PaperTradingService(db_session)
    svc.bridge = _BridgeWithPendingCancelOrder()

    updated = svc.reconcile_orders(session.id)

    assert len(updated) == 1
    assert updated[0]["new_status"] == "cancelled"

    db_session.refresh(trade)
    assert trade.order_status == "cancelled"
    assert trade.filled_at == fixed_now
    assert (
        trade.extra["reconcile_pending_cancel_first_seen_at"]
        == (fixed_now - timedelta(hours=4, minutes=5)).isoformat()
    )
    assert trade.extra["reconcile_pending_cancel_last_at"] == fixed_now.isoformat()
    assert (
        trade.extra["reconcile_pending_cancel_auto_closed_at"] == fixed_now.isoformat()
    )
    assert trade.extra["reconcile_pending_cancel_reason"] == (
        "bridge pending_cancel stale for 14700.0s"
    )


def test_reconcile_orders_pending_cancel_under_timeout_does_not_auto_close(
    db_session,
    monkeypatch,
):
    fixed_now = datetime(2026, 4, 22, 15, 0)
    monkeypatch.setattr(pts, "_utc_now", lambda: fixed_now)
    monkeypatch.setattr(pts, "AkshareProvider", _DummyProvider)

    class _BridgeWithPendingCancelOrder:
        def get_account_snapshot(self):
            return {"cash": 0}

        def get_order(self, provider_order_id: str):
            return {
                "order_status": "pending_cancel",
                "filled_quantity": 20,
            }

    group = StrategyGroup(name="g1")
    db_session.add(group)
    db_session.flush()

    session = PaperTradingSession(group_id=group.id)
    db_session.add(session)
    db_session.flush()

    pending_cancel_seen_at = fixed_now - timedelta(hours=1)
    trade = PaperTrade(
        session_id=session.id,
        symbol="000001.SZ",
        direction="sell",
        order_status="pending_cancel",
        bridge_order_id="bridge-1",
        quantity=100,
        filled_quantity=20,
        submitted_at=fixed_now - timedelta(hours=5),
        extra={
            "reconcile_pending_cancel_first_seen_at": pending_cancel_seen_at.isoformat(),
        },
    )
    db_session.add(trade)
    db_session.commit()

    svc = PaperTradingService(db_session)
    svc.bridge = _BridgeWithPendingCancelOrder()

    updated = svc.reconcile_orders(session.id)

    assert len(updated) == 1
    db_session.refresh(trade)
    assert trade.order_status == "pending_cancel"
    assert trade.filled_at is None
    assert (
        trade.extra["reconcile_pending_cancel_first_seen_at"]
        == pending_cancel_seen_at.isoformat()
    )
    assert trade.extra["reconcile_pending_cancel_last_at"] == fixed_now.isoformat()
    assert "reconcile_pending_cancel_auto_closed_at" not in trade.extra
