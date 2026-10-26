"""卖单 stale 撤单单元测试（2026-10-26，计划 §8.5）。

覆盖四层语义：
1. helpers 层：``_is_stale_open_sell_price`` 的价格判定与缺失/非法输入保守返回。
2. reconciler 层：方向、状态、时长、频控、行情缺失四类守卫，以及撤单成功/失败分支。
3. 会话级入口：``cancel_stale_open_sells`` 的行情缓存、提交与计数。
4. 边界：dry-run 与既有买单路径不互相污染。

真实故障背景：002912 的 time-stop 卖单 15640 限价 26.38 在价格回落后永久挂空，
132 个 tick 被 ``open_sell_exists`` 挡住退出，并让 Profit Sweep 静默检查失败。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from app.db.models import PaperTrade, PaperTradingSession as _PaperTradingSession
from app.services.paper_trading_helpers import (
    _OPEN_SELL_CANCEL_LAST_ATTEMPT_AT_KEY,
    _OPEN_SELL_CANCEL_MIN_AGE,
    _OPEN_SELL_CANCEL_REASON_KEY,
    _OPEN_SELL_CANCEL_REASON_STALE,
    _OPEN_SELL_CANCEL_RETRY_COOLDOWN,
    _OPEN_SELL_CANCEL_SUBMISSION_STATUS_KEY,
    _is_stale_open_sell_price,
)
from app.services.paper_trading_reconciler import OrderReconcilerService


# ---------------------------------------------------------------------------
# 1. helpers 层：价格判定
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("limit_price", "best_ask", "expected"),
    [
        (26.38, 25.43, True),  # 002912 真实案例：限价高于卖一
        (25.27, 25.27, False),  # 新单贴盘口，不撤
        (25.20, 25.27, False),  # 限价已在卖一之下，会成交
        (26.38, None, False),  # 行情缺失不撤
        (None, 25.43, False),
        (0, 25.43, False),
        ("26.38", "25.43", True),  # bridge 可能给字符串
        ("x", 25.43, False),
        (26.38, "x", False),
        (26.385, 26.38, True),  # 四舍五入后 26.39 > 26.38，属于挂空
        (True, 25.43, False),  # bool 不被当成价格
    ],
)
def test_is_stale_open_sell_price(limit_price, best_ask, expected):
    assert _is_stale_open_sell_price(limit_price, best_ask) is expected


# ---------------------------------------------------------------------------
# 2. reconciler 层
# ---------------------------------------------------------------------------


class _StubFacade:
    def __init__(self, db):
        self.db = db
        self.bridge = MagicMock()
        self.provider = MagicMock()
        self.attribution = MagicMock()
        self.lifecycle = MagicMock()
        self.lifecycle.get_session.side_effect = lambda sid: db.get(
            _PaperTradingSession, sid
        )


def _make_sell(
    db,
    session,
    *,
    symbol: str = "002912",
    order_status: str = "submitted",
    submitted_price: float | None = 26.38,
    quantity: int = 300,
    filled_quantity: int = 0,
    bridge_order_id: str = "bridge-1",
    age: timedelta = timedelta(minutes=30),
    extra: dict | None = None,
) -> PaperTrade:
    now = datetime.now(timezone.utc)
    trade = PaperTrade(
        session_id=session.id,
        symbol=symbol,
        direction="sell",
        order_status=order_status,
        idempotency_key=f"stale-sell-{now.timestamp()}-{symbol}-{order_status}",
        quantity=quantity,
        filled_quantity=filled_quantity,
        submitted_price=submitted_price,
        bridge_order_id=bridge_order_id,
        submitted_at=now - age,
        extra=extra or {},
    )
    db.add(trade)
    db.commit()
    db.refresh(trade)
    return trade


@pytest.fixture()
def reconciler(in_memory_db):
    return OrderReconcilerService(_StubFacade(in_memory_db))


def _quote(best_ask: float | None):
    return {"symbol": "SZSE.002912", "best_ask_price": best_ask}


def test_cancels_sell_whose_limit_is_above_best_ask(
    reconciler, in_memory_db, make_session
):
    session = make_session()
    trade = _make_sell(in_memory_db, session)
    reconciler._service.bridge.get_quote_snapshot.return_value = _quote(25.43)
    reconciler._service.bridge.cancel_order.return_value = {
        "submission_status": "accepted",
        "order_status": "pending_cancel",
    }

    assert reconciler._maybe_cancel_stale_open_sell(trade) is True
    assert trade.order_status == "pending_cancel"
    assert trade.extra[_OPEN_SELL_CANCEL_REASON_KEY] == _OPEN_SELL_CANCEL_REASON_STALE
    assert trade.extra[_OPEN_SELL_CANCEL_SUBMISSION_STATUS_KEY] == "accepted"
    assert trade.extra["stale_sell_best_ask_at_cancel"] == 25.43
    reconciler._service.bridge.cancel_order.assert_called_once_with("bridge-1")


def test_does_not_cancel_when_limit_is_at_or_below_best_ask(
    reconciler, in_memory_db, make_session
):
    session = make_session()
    trade = _make_sell(in_memory_db, session, submitted_price=25.27)
    reconciler._service.bridge.get_quote_snapshot.return_value = _quote(25.27)

    assert reconciler._maybe_cancel_stale_open_sell(trade) is False
    assert trade.order_status == "submitted"
    reconciler._service.bridge.cancel_order.assert_not_called()


def test_does_not_cancel_without_quote(reconciler, in_memory_db, make_session):
    """行情取不到时不得撤单：缺失数据不能促成不可逆动作。"""
    session = make_session()
    trade = _make_sell(in_memory_db, session)
    reconciler._service.bridge.get_quote_snapshot.return_value = None

    assert reconciler._maybe_cancel_stale_open_sell(trade) is False
    assert trade.order_status == "submitted"
    reconciler._service.bridge.cancel_order.assert_not_called()


def test_does_not_cancel_quote_without_price_field(
    reconciler, in_memory_db, make_session
):
    session = make_session()
    trade = _make_sell(in_memory_db, session)
    reconciler._service.bridge.get_quote_snapshot.return_value = {
        "symbol": "SZSE.002912"
    }

    assert reconciler._maybe_cancel_stale_open_sell(trade) is False
    reconciler._service.bridge.cancel_order.assert_not_called()


def test_does_not_cancel_young_order(reconciler, in_memory_db, make_session):
    session = make_session()
    trade = _make_sell(
        in_memory_db, session, age=_OPEN_SELL_CANCEL_MIN_AGE - timedelta(seconds=1)
    )
    reconciler._service.bridge.get_quote_snapshot.return_value = _quote(25.43)

    assert reconciler._maybe_cancel_stale_open_sell(trade) is False
    reconciler._service.bridge.cancel_order.assert_not_called()


def test_respects_retry_cooldown(reconciler, in_memory_db, make_session):
    session = make_session()
    recent_attempt = (
        datetime.now(timezone.utc)
        - _OPEN_SELL_CANCEL_RETRY_COOLDOWN
        + timedelta(minutes=1)
    ).isoformat()
    trade = _make_sell(
        in_memory_db,
        session,
        extra={_OPEN_SELL_CANCEL_LAST_ATTEMPT_AT_KEY: recent_attempt},
    )
    reconciler._service.bridge.get_quote_snapshot.return_value = _quote(25.43)

    assert reconciler._maybe_cancel_stale_open_sell(trade) is False
    reconciler._service.bridge.cancel_order.assert_not_called()


def test_retries_after_cooldown_elapsed(reconciler, in_memory_db, make_session):
    session = make_session()
    old_attempt = (
        datetime.now(timezone.utc)
        - _OPEN_SELL_CANCEL_RETRY_COOLDOWN
        - timedelta(minutes=1)
    ).isoformat()
    trade = _make_sell(
        in_memory_db,
        session,
        extra={_OPEN_SELL_CANCEL_LAST_ATTEMPT_AT_KEY: old_attempt},
    )
    reconciler._service.bridge.get_quote_snapshot.return_value = _quote(25.43)
    reconciler._service.bridge.cancel_order.return_value = {
        "submission_status": "accepted",
        "order_status": "pending_cancel",
    }

    assert reconciler._maybe_cancel_stale_open_sell(trade) is True


@pytest.mark.parametrize(
    "order_status",
    [
        "filled",
        "cancelled",
        "rejected",
        "expired",
        "partially_cancelled",
        "price_rejected",
    ],
)
def test_ignores_non_open_statuses(
    reconciler, in_memory_db, make_session, order_status
):
    session = make_session()
    trade = _make_sell(in_memory_db, session, order_status=order_status)
    reconciler._service.bridge.get_quote_snapshot.return_value = _quote(25.43)

    assert reconciler._maybe_cancel_stale_open_sell(trade) is False
    reconciler._service.bridge.cancel_order.assert_not_called()


def test_ignores_buy_direction(reconciler, in_memory_db, make_session):
    session = make_session()
    trade = _make_sell(in_memory_db, session)
    trade.direction = "buy"
    in_memory_db.commit()
    reconciler._service.bridge.get_quote_snapshot.return_value = _quote(25.43)

    assert reconciler._maybe_cancel_stale_open_sell(trade) is False
    reconciler._service.bridge.cancel_order.assert_not_called()


def test_ignores_pending_cancel_already_in_flight(
    reconciler, in_memory_db, make_session
):
    session = make_session()
    trade = _make_sell(in_memory_db, session, order_status="pending_cancel")
    reconciler._service.bridge.get_quote_snapshot.return_value = _quote(25.43)

    assert reconciler._maybe_cancel_stale_open_sell(trade) is False
    reconciler._service.bridge.cancel_order.assert_not_called()


@pytest.mark.parametrize("status", ["submission_unknown", "bridge_error"])
def test_keeps_uncertain_submission_frozen(
    reconciler, in_memory_db, make_session, status
):
    """提交结果不确定的订单必须交给 reconcile 反查，不得撤单。"""
    session = make_session()
    trade = _make_sell(in_memory_db, session, order_status=status)
    reconciler._service.bridge.get_quote_snapshot.return_value = _quote(25.43)

    assert reconciler._maybe_cancel_stale_open_sell(trade) is False
    reconciler._service.bridge.cancel_order.assert_not_called()


def test_ignores_fully_filled_remaining(reconciler, in_memory_db, make_session):
    session = make_session()
    trade = _make_sell(in_memory_db, session, quantity=300, filled_quantity=300)
    reconciler._service.bridge.get_quote_snapshot.return_value = _quote(25.43)

    assert reconciler._maybe_cancel_stale_open_sell(trade) is False
    reconciler._service.bridge.cancel_order.assert_not_called()


def test_cancel_failure_keeps_status_and_records_audit(
    reconciler, in_memory_db, make_session
):
    session = make_session()
    trade = _make_sell(in_memory_db, session)
    reconciler._service.bridge.get_quote_snapshot.return_value = _quote(25.43)
    reconciler._service.bridge.cancel_order.return_value = {
        "submission_status": "bridge_error",
        "error": "HTTP 500: boom",
        "error_code": 500,
    }

    assert reconciler._maybe_cancel_stale_open_sell(trade) is True
    assert trade.order_status == "submitted"
    assert trade.extra[_OPEN_SELL_CANCEL_SUBMISSION_STATUS_KEY] == "bridge_error"
    assert "boom" in trade.extra["open_sell_cancel_error"]
    # 失败也写尝试时间，避免同一周期反复打 bridge
    assert _OPEN_SELL_CANCEL_LAST_ATTEMPT_AT_KEY in trade.extra


def test_cancel_unsupported_keeps_status(reconciler, in_memory_db, make_session):
    session = make_session()
    trade = _make_sell(in_memory_db, session)
    reconciler._service.bridge.get_quote_snapshot.return_value = _quote(25.43)
    reconciler._service.bridge.cancel_order.return_value = {
        "submission_status": "unsupported",
        "error": "HTTP 404",
    }

    assert reconciler._maybe_cancel_stale_open_sell(trade) is True
    assert trade.order_status == "submitted"
    assert trade.extra[_OPEN_SELL_CANCEL_SUBMISSION_STATUS_KEY] == "unsupported"


# ---------------------------------------------------------------------------
# 3. 会话级入口
# ---------------------------------------------------------------------------


def test_cancel_stale_open_sells_caches_quote_and_counts(
    reconciler, in_memory_db, make_session
):
    session = make_session()
    _make_sell(in_memory_db, session, symbol="002912", bridge_order_id="bridge-1")
    _make_sell(in_memory_db, session, symbol="002912", bridge_order_id="bridge-2")
    reconciler._service.bridge.get_quote_snapshot.return_value = _quote(25.43)
    reconciler._service.bridge.cancel_order.return_value = {
        "submission_status": "accepted",
        "order_status": "pending_cancel",
    }

    assert reconciler.cancel_stale_open_sells(session.id) == 2
    # 同一标的只拉一次行情
    assert reconciler._service.bridge.get_quote_snapshot.call_count == 1
    assert reconciler._service.bridge.cancel_order.call_count == 2
    # pending_cancel 仍是未终态，应该继续阻塞退出直到 bridge 站定
    open_map = reconciler.get_open_sell_trade_map(session.id)
    assert len(open_map["002912"]) == 2
    assert {t.order_status for t in open_map["002912"]} == {"pending_cancel"}


def test_cancel_stale_open_sells_noop_without_open_sells(
    reconciler, in_memory_db, make_session
):
    session = make_session()
    assert reconciler.cancel_stale_open_sells(session.id) == 0
    reconciler._service.bridge.get_quote_snapshot.assert_not_called()
    reconciler._service.bridge.cancel_order.assert_not_called()


def test_cancel_stale_open_sells_keeps_live_orders(
    reconciler, in_memory_db, make_session
):
    """贴盘口的卖单不该被撤，仍留在 open map 里继续阻塞退出。"""
    session = make_session()
    _make_sell(in_memory_db, session, submitted_price=25.27, bridge_order_id="bridge-1")
    reconciler._service.bridge.get_quote_snapshot.return_value = _quote(25.27)

    assert reconciler.cancel_stale_open_sells(session.id) == 0
    assert "002912" in reconciler.get_open_sell_trade_map(session.id)


def test_cancel_stale_open_sells_tolerates_query_failure(reconciler, monkeypatch):
    def _boom(_session_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(reconciler, "get_open_sell_trades", _boom)
    assert reconciler.cancel_stale_open_sells(1) == 0


# ---------------------------------------------------------------------------
# 4. 真实故障场景端到端：撤单 → pending_cancel → reconcile 收敛 → 解除阻塞
# ---------------------------------------------------------------------------


def test_cancel_then_reconcile_unblocks_exit(
    reconciler, in_memory_db, make_session, monkeypatch
):
    """复现 002912：限价 26.38 挂空 → 撤单 → bridge 终态 → open map 清空。

    这是本次改动真正的目标：不只是发出撤单，而是让 `open_sell_exists`
    在下个 tick 不再挡住退出。若 pending_cancel 无法收敛成终态，
    退出会被永久堵住，改动就算白做。

    注：SQLite 会丢掉 `DateTime(timezone=True)` 的时区，读回为 naive datetime，
    而既有 `reconcile_orders` 用 tz-aware 的 `_utc_now` 直接相减。本轮只为了能
    在本地跑通收敛链路，把该模块的 `_utc_now` 换成 naive 版本；生产 PG 全为
    tz-aware，不受影响。
    """
    from app.services.bridge_adapter import OrderQueryResult

    monkeypatch.setattr(
        "app.services.paper_trading_reconciler._utc_now",
        lambda: datetime.now(),
    )
    session = make_session()
    trade = _make_sell(
        in_memory_db,
        session,
        submitted_price=26.38,
        bridge_order_id="64f94219-d0de-11f1-a57d-fc5ceed42150",
    )
    reconciler._service.bridge.get_quote_snapshot.return_value = _quote(25.43)
    reconciler._service.bridge.cancel_order.return_value = {
        "submission_status": "accepted",
        "order_status": "pending_cancel",
    }
    # bridge 侧撤单终态：status=5（未成交 → cancelled）
    reconciler._service.bridge.query_orders_strict.return_value = OrderQueryResult(
        success=True,
        found=True,
        items=[
            {
                "provider_order_id": trade.bridge_order_id,
                "client_order_id": trade.idempotency_key,
                "order_status": "cancelled",
                "filled_quantity": 0,
                "avg_fill_price": None,
                "ord_rej_reason": 0,
                "raw_order": {"status": 5},
            }
        ],
        error=None,
    )

    assert reconciler.cancel_stale_open_sells(session.id) == 1
    in_memory_db.refresh(trade)
    # 撤单当期仍是未终态：同一 tick 不重挂，避免双重卖出
    assert trade.order_status == "pending_cancel"
    assert "002912" in reconciler.get_open_sell_trade_map(session.id)

    # 下一 tick 的 reconcile 把 bridge 终态读回
    reconciler.reconcile_orders(session.id)
    in_memory_db.refresh(trade)
    assert trade.order_status == "cancelled"
    assert reconciler.get_open_sell_trade_map(session.id) == {}

    # 已无未终态卖单，后续 tick 不会再打 bridge 撤单/行情
    quote_calls = reconciler._service.bridge.get_quote_snapshot.call_count
    cancel_calls = reconciler._service.bridge.cancel_order.call_count
    assert reconciler.cancel_stale_open_sells(session.id) == 0
    assert reconciler._service.bridge.get_quote_snapshot.call_count == quote_calls
    assert reconciler._service.bridge.cancel_order.call_count == cancel_calls
