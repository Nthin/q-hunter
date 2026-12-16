"""拒单自动重试单元测试

覆盖三层语义：
1. helpers 层：retry 资格 / 退避 / counts_as_effective_order / blocking sell 接管检测。
2. orders 层：``place_buy_order`` / ``place_sell_order`` retry 模式下 idempotency_key 形态、
   extra 元数据写入、卖单 retry bypass blocking。
3. reconciler 层：``retry_rejected_orders`` 全链路：触发条件、退避未到跳过、
   达到上限 final_failed、buy / sell 双方向、submission_unknown 必须经 reconcile 标记后才重试。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.db.models import PaperTrade
from app.services.paper_trading_helpers import (
    ORDER_STATUS_SUBMISSION_UNKNOWN,
    RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY,
    RECOMMENDED_ACTION_RETRY_LATER,
    RETRY_ATTEMPT_KEY,
    RETRY_BACKOFF_SECONDS,
    RETRY_FINAL_FAILED_KEY,
    RETRY_LAST_ATTEMPT_AT_KEY,
    RETRY_MAX_ATTEMPTS,
    RETRY_PARENT_TRADE_ID_KEY,
    RETRY_ROOT_TRADE_ID_KEY,
    RETRY_TERMINATED_AT_KEY,
    RETRY_TERMINATED_BY_CHILD_KEY,
    RETRY_TRIGGER_REASON_KEY,
    _counts_as_effective_order,
    _is_retry_backoff_satisfied,
    _is_retry_eligible_trade,
    _is_trade_retry_terminated,
    _resolve_retry_attempt_count,
    _resolve_retry_root_trade_id,
    _resolve_retry_trigger_reason,
    _should_block_same_day_sell_retry,
    make_retry_idempotency_key,
)
from app.services.paper_trading_orders import OrderPlacementService
from app.services.paper_trading_reconciler import OrderReconcilerService

# ---------------------------------------------------------------------------
# Stub facade：避开 AkshareProvider / BridgeAdapter 等真实初始化。
# ---------------------------------------------------------------------------


class _StubLifecycle:
    def __init__(self, db):
        self._db = db

    def get_session(self, session_id):
        from app.db.models import PaperTradingSession

        return self._db.get(PaperTradingSession, session_id)


class _StubFacade:
    """轻量 facade：仅持有 sub-service 间需要的属性。"""

    def __init__(self, db):
        self.db = db
        self.bridge = MagicMock()
        self.lifecycle = _StubLifecycle(db)
        # provider 占位，orders.get_prev_close 在测试中通过 mock orders 旁路掉
        self.provider = MagicMock()
        # 任务 6 接入的 attribution，retry 不直接调用，但 orders 内部会调
        self.attribution = MagicMock()
        # orders / reconciler 由测试函数按需创建，避免循环依赖


def _attach_orders_and_reconciler(facade):
    facade.orders = OrderPlacementService(facade)
    facade.reconciler = OrderReconcilerService(facade)
    return facade


class _StubSlotGate:
    """买方向重试所需的 EntrySlotGate 最小替身。

    生产路径（``paper_trading_intraday._step_retry_rejected_orders``）会构造真实
    ``EntrySlotGate`` 并先 ``strict_refresh()``；刷新失败时传 ``slot_gate=None`` +
    ``skip_buys=True`` 实现 fail-closed。reconciler 侧 ``slot_gate is None`` 且为
    买方向时直接跳过并记 ERROR（``retry buy skipped: missing slot gate``），
    因此测试要覆盖「买方向重试成功」就必须显式传入该门。
    """

    def __init__(
        self,
        occupied=None,
        max_positions=10,
        *,
        positions=None,
        sizing_context=...,
        today_buy_trades=None,
    ):
        from app.services.paper_trading_entry_dispatch import EntryBatchSizingContext

        pos_set = set(positions if positions is not None else (occupied or ()))
        self.state = SimpleNamespace(
            occupied=set(occupied or pos_set),
            position_symbols=set(pos_set),
            batch_reserved=set(),
            strict_broker_buy_symbols=set(),
            max_positions=max_positions,
        )
        self.sync_ok = True
        self.notices: list = []
        self.reserved: list[str] = []
        self.local_positions_by_symbol = {}
        self.local_open_buy_trades = []
        self.broker_open_buy_orders = []
        self.today_buy_trades = list(today_buy_trades or [])
        if sizing_context is ...:
            self.sizing_context = EntryBatchSizingContext(
                batch_equity=100_000.0,
                broker_available_cash=100_000.0,
                max_position_pct=0.2,
                initial_size_fraction=1.0,
            )
        else:
            self.sizing_context = sizing_context

    def row_lock(self):
        gate = self

        class _Lock:
            def __enter__(self_inner):
                return True

            def __exit__(self_inner, *exc):
                return False

        _ = gate
        return _Lock()

    def queue_order_notice(self, child):
        self.notices.append(child)

    def reserve(self, symbol):
        self.reserved.append(symbol)
        self.state.occupied.add(symbol)


# ---------------------------------------------------------------------------
# 1. helpers 层
# ---------------------------------------------------------------------------


def test_make_retry_idempotency_key_appends_suffix():
    parent = "pt_42_2026-05-07_000001_buy_open"
    assert make_retry_idempotency_key(parent, 1) == parent + "_retry1"
    assert make_retry_idempotency_key(parent, 3) == parent + "_retry3"


def test_resolve_retry_trigger_reason_recommended_later(make_session, make_trade):
    s = make_session()
    trade = make_trade(
        session=s,
        direction="buy",
        order_status="rejected",
    )
    trade.extra = {"recommended_action": RECOMMENDED_ACTION_RETRY_LATER}
    assert _resolve_retry_trigger_reason(trade) == RECOMMENDED_ACTION_RETRY_LATER
    assert _is_retry_eligible_trade(trade) is True


def test_resolve_retry_trigger_reason_block_symbol_not_eligible(
    make_session, make_trade
):
    s = make_session()
    trade = make_trade(
        session=s,
        direction="sell",
        order_status="rejected",
    )
    trade.extra = {"recommended_action": RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY}
    # 持仓不足类拒单不应被自动重试
    assert _resolve_retry_trigger_reason(trade) is None
    assert _is_retry_eligible_trade(trade) is False


def test_submission_unknown_eligible_only_after_reconcile_mark(
    make_session, make_trade
):
    s = make_session()
    trade = make_trade(
        session=s,
        direction="buy",
        order_status=ORDER_STATUS_SUBMISSION_UNKNOWN,
    )
    # 未经 reconcile 标记 → 不可重试（避免重复下单竞态）
    trade.extra = {"submission_status": "unknown"}
    assert _is_retry_eligible_trade(trade) is False
    # reconcile_orders 写入标记后 → 可重试
    trade.extra = {
        "submission_status": "unknown",
        "reconcile_submission_unknown_last_at": "2026-05-07T01:30:00+00:00",
    }
    assert _resolve_retry_trigger_reason(trade) == ORDER_STATUS_SUBMISSION_UNKNOWN


def test_retry_terminated_or_final_failed_skipped(make_session, make_trade):
    s = make_session()
    trade = make_trade(
        session=s,
        direction="buy",
        order_status="rejected",
    )
    trade.extra = {
        "recommended_action": RECOMMENDED_ACTION_RETRY_LATER,
        RETRY_TERMINATED_BY_CHILD_KEY: 999,
    }
    assert _is_retry_eligible_trade(trade) is False
    assert _is_trade_retry_terminated(trade) is True

    trade.extra = {
        "recommended_action": RECOMMENDED_ACTION_RETRY_LATER,
        RETRY_FINAL_FAILED_KEY: True,
    }
    assert _is_retry_eligible_trade(trade) is False


def test_is_retry_backoff_satisfied_respects_exponential_window(
    make_session, make_trade
):
    s = make_session()
    trade = make_trade(session=s, direction="buy", order_status="rejected")
    base = datetime(2026, 5, 7, 9, 30, tzinfo=timezone.utc)
    trade.extra = {RETRY_LAST_ATTEMPT_AT_KEY: base.isoformat()}

    # 第 1 次重试需 60s 退避
    assert _is_retry_backoff_satisfied(trade, base + timedelta(seconds=59), 1) is False
    assert _is_retry_backoff_satisfied(trade, base + timedelta(seconds=60), 1) is True
    # 第 2 次需 180s
    assert _is_retry_backoff_satisfied(trade, base + timedelta(seconds=179), 2) is False
    assert _is_retry_backoff_satisfied(trade, base + timedelta(seconds=180), 2) is True
    # 第 3 次需 540s
    assert _is_retry_backoff_satisfied(trade, base + timedelta(seconds=539), 3) is False
    assert _is_retry_backoff_satisfied(trade, base + timedelta(seconds=540), 3) is True
    # 第 4 次越界 → False（已被上限拦截，但 helper 自己也兜底）
    assert _is_retry_backoff_satisfied(trade, base + timedelta(hours=10), 4) is False


def test_counts_as_effective_order_excludes_retry_terminated_parent(
    make_session, make_trade
):
    s = make_session()
    trade = make_trade(
        session=s,
        order_status=ORDER_STATUS_SUBMISSION_UNKNOWN,
        direction="buy",
    )
    trade.extra = {}
    assert _counts_as_effective_order(trade) is True

    trade.extra = {RETRY_TERMINATED_BY_CHILD_KEY: 123}
    assert _counts_as_effective_order(trade) is False


def test_should_block_same_day_sell_retry_skips_terminated_parent(
    make_session, make_trade
):
    s = make_session()
    trade = make_trade(
        session=s,
        direction="sell",
        order_status=ORDER_STATUS_SUBMISSION_UNKNOWN,
    )
    trade.extra = {}
    # 普通 unknown 卖单仍 block
    assert _should_block_same_day_sell_retry(trade) is True
    # 接管后不再 block
    trade.extra = {RETRY_TERMINATED_BY_CHILD_KEY: 456}
    assert _should_block_same_day_sell_retry(trade) is False


def test_resolve_retry_root_trade_id_for_first_and_child(make_session, make_trade):
    s = make_session()
    parent = make_trade(session=s, direction="buy", order_status="rejected")
    parent.extra = {"recommended_action": RECOMMENDED_ACTION_RETRY_LATER}
    # 首单：root 即自己
    assert _resolve_retry_root_trade_id(parent) == parent.id

    child = make_trade(session=s, direction="buy", order_status="rejected")
    child.extra = {
        RETRY_ATTEMPT_KEY: 1,
        RETRY_PARENT_TRADE_ID_KEY: parent.id,
        RETRY_ROOT_TRADE_ID_KEY: parent.id,
    }
    assert _resolve_retry_root_trade_id(child) == parent.id
    assert _resolve_retry_attempt_count(child) == 1


# ---------------------------------------------------------------------------
# 2. orders 层
# ---------------------------------------------------------------------------


def _accepted_bridge_resp(provider_order_id="P-1"):
    return {
        "submission_status": "accepted",
        "order_status": "submitted",
        "provider_order_id": provider_order_id,
        "filled_quantity": 0,
    }


def test_place_buy_order_retry_uses_retry_idempotency_key(
    in_memory_db, make_session, make_trade
):
    facade = _attach_orders_and_reconciler(_StubFacade(in_memory_db))
    facade.bridge.place_order.return_value = _accepted_bridge_resp("P-RETRY-1")

    s = make_session()
    parent = make_trade(
        session=s,
        symbol="SHSE.600000",
        direction="buy",
        order_status="rejected",
        quantity=100,
    )
    parent.idempotency_key = "pt_999_2026-05-07_SHSE.600000_buy_strategy_a"
    parent.extra = {"recommended_action": RECOMMENDED_ACTION_RETRY_LATER}
    in_memory_db.commit()

    child = facade.orders.place_buy_order(
        session=s,
        symbol="SHSE.600000",
        quantity=100,
        price=10.50,
        trade_date="2026-05-07",
        trigger_code="strategy_a",
        prev_close=10.0,
        retry_attempt=1,
        parent_trade=parent,
    )
    assert child is not None
    assert child.idempotency_key == parent.idempotency_key + "_retry1"
    assert child.extra[RETRY_ATTEMPT_KEY] == 1
    assert child.extra[RETRY_PARENT_TRADE_ID_KEY] == parent.id
    assert child.extra[RETRY_ROOT_TRADE_ID_KEY] == parent.id
    assert child.extra[RETRY_TRIGGER_REASON_KEY] == RECOMMENDED_ACTION_RETRY_LATER
    assert RETRY_LAST_ATTEMPT_AT_KEY in child.extra


def test_place_sell_order_retry_bypasses_same_day_blocking(
    in_memory_db, make_session, make_trade, monkeypatch
):
    facade = _attach_orders_and_reconciler(_StubFacade(in_memory_db))
    facade.bridge.place_order.return_value = _accepted_bridge_resp("P-RETRY-S1")
    # 拦截 get_close_price，避免触发 provider.bars
    monkeypatch.setattr(
        OrderPlacementService, "get_close_price", lambda self, symbol, td: 9.5
    )

    s = make_session()
    parent = make_trade(
        session=s,
        symbol="SHSE.600001",
        direction="sell",
        order_status=ORDER_STATUS_SUBMISSION_UNKNOWN,
        quantity=200,
    )
    parent.idempotency_key = "pt_888_2026-05-07_SHSE.600001_sell_exit"
    parent.extra = {
        "submission_status": "unknown",
        "recommended_action": "no_action",
        "reconcile_submission_unknown_last_at": "2026-05-07T01:30:00+00:00",
    }
    in_memory_db.commit()

    blocking_called = []
    real_finder = OrderReconcilerService.find_same_day_blocking_sell_trade

    def _spy_finder(self, *args, **kwargs):
        blocking_called.append((args, kwargs))
        return real_finder(self, *args, **kwargs)

    monkeypatch.setattr(
        OrderReconcilerService, "find_same_day_blocking_sell_trade", _spy_finder
    )

    child = facade.orders.place_sell_order(
        session=s,
        symbol="SHSE.600001",
        quantity=200,
        trade_date="2026-05-07",
        trigger_code="exit",
        prev_close=10.0,
        retry_attempt=1,
        parent_trade=parent,
    )
    assert child is not None
    # retry 模式不应触发 blocking finder
    assert blocking_called == []
    assert child.idempotency_key == parent.idempotency_key + "_retry1"
    assert child.extra[RETRY_ATTEMPT_KEY] == 1
    assert child.extra[RETRY_PARENT_TRADE_ID_KEY] == parent.id


def test_place_buy_order_first_call_does_not_inject_retry_metadata(
    in_memory_db, make_session
):
    facade = _attach_orders_and_reconciler(_StubFacade(in_memory_db))
    facade.bridge.place_order.return_value = _accepted_bridge_resp("P-1")
    s = make_session()

    trade = facade.orders.place_buy_order(
        session=s,
        symbol="SHSE.600002",
        quantity=100,
        price=12.0,
        trade_date="2026-05-07",
        trigger_code="strategy_b",
        prev_close=11.5,
    )
    assert trade is not None
    assert "_retry" not in (trade.idempotency_key or "")
    assert RETRY_ATTEMPT_KEY not in (trade.extra or {})
    assert RETRY_PARENT_TRADE_ID_KEY not in (trade.extra or {})


# ---------------------------------------------------------------------------
# 3. reconciler 层
# ---------------------------------------------------------------------------


def _make_retry_later_buy_trade(
    db, make_trade, session, *, attempt=0, last_at_iso=None, idempotency_key=None
):
    trade = make_trade(
        session=session,
        symbol="SHSE.600003",
        direction="buy",
        order_status="rejected",
        quantity=100,
        filled_quantity=0,
        filled_price=None,
        trigger_strategy_code="strategy_x",
    )
    trade.submitted_price = 10.0
    trade.idempotency_key = (
        idempotency_key or f"pt_{session.id}_2026-05-07_SHSE.600003_buy_open_{trade.id}"
    )
    extra = {
        "recommended_action": RECOMMENDED_ACTION_RETRY_LATER,
        "rejection_category": "rate_limited",
    }
    if attempt > 0:
        extra[RETRY_ATTEMPT_KEY] = attempt
    if last_at_iso:
        extra[RETRY_LAST_ATTEMPT_AT_KEY] = last_at_iso
    trade.extra = extra
    db.commit()
    db.refresh(trade)
    return trade


def test_retry_rejected_orders_triggers_buy_retry_for_retry_later(
    in_memory_db, make_session, make_trade
):
    facade = _attach_orders_and_reconciler(_StubFacade(in_memory_db))
    facade.bridge.place_order.return_value = _accepted_bridge_resp("P-RETRY-1")

    s = make_session()
    parent = _make_retry_later_buy_trade(in_memory_db, make_trade, s)

    # now 远超 60s 退避（first attempt → next_attempt_n=1，需 60s）
    now = datetime.now(timezone.utc) + timedelta(hours=1)
    gate = _StubSlotGate()
    results = facade.reconciler.retry_rejected_orders(
        s.id, "2026-05-07", now=now, slot_gate=gate
    )

    assert len(results) == 1
    assert results[0]["parent_trade_id"] == parent.id
    assert results[0]["attempt"] == 1
    assert results[0]["direction"] == "buy"
    assert results[0]["trigger_reason"] == RECOMMENDED_ACTION_RETRY_LATER

    in_memory_db.refresh(parent)
    assert (
        parent.extra.get(RETRY_TERMINATED_BY_CHILD_KEY) == results[0]["child_trade_id"]
    )
    assert RETRY_TERMINATED_AT_KEY in parent.extra
    # 父 trade 不再算入 effective order
    assert _counts_as_effective_order(parent) is False

    child = in_memory_db.get(PaperTrade, results[0]["child_trade_id"])
    assert child is not None
    assert child.idempotency_key == parent.idempotency_key + "_retry1"
    assert child.extra[RETRY_ATTEMPT_KEY] == 1
    assert child.extra[RETRY_ROOT_TRADE_ID_KEY] == parent.id


def test_retry_rejected_orders_skips_when_backoff_not_satisfied(
    in_memory_db, make_session, make_trade
):
    facade = _attach_orders_and_reconciler(_StubFacade(in_memory_db))
    facade.bridge.place_order.return_value = _accepted_bridge_resp("P-NEVER")

    s = make_session()
    last_at = datetime.now(timezone.utc) - timedelta(seconds=30)  # 30s < 60s 退避
    parent = _make_retry_later_buy_trade(
        in_memory_db, make_trade, s, last_at_iso=last_at.isoformat()
    )

    now = datetime.now(timezone.utc)
    results = facade.reconciler.retry_rejected_orders(s.id, "2026-05-07", now=now)

    assert results == []
    facade.bridge.place_order.assert_not_called()
    in_memory_db.refresh(parent)
    # 没被接管
    assert RETRY_TERMINATED_BY_CHILD_KEY not in (parent.extra or {})


def test_retry_rejected_orders_marks_final_failed_when_max_reached(
    in_memory_db, make_session, make_trade
):
    facade = _attach_orders_and_reconciler(_StubFacade(in_memory_db))
    facade.bridge.place_order.return_value = _accepted_bridge_resp("P-NEVER")

    s = make_session()
    # 模拟一个已经是第 RETRY_MAX_ATTEMPTS 次重试且仍失败的 child
    child = make_trade(
        session=s,
        symbol="SHSE.600004",
        direction="buy",
        order_status="rejected",
        quantity=100,
        filled_quantity=0,
        filled_price=None,
        trigger_strategy_code="strategy_max",
    )
    child.submitted_price = 10.0
    child.idempotency_key = f"pt_{s.id}_2026-05-07_SHSE.600004_buy_max_retry3"
    child.extra = {
        "recommended_action": RECOMMENDED_ACTION_RETRY_LATER,
        RETRY_ATTEMPT_KEY: RETRY_MAX_ATTEMPTS,
        RETRY_PARENT_TRADE_ID_KEY: 1,
        RETRY_ROOT_TRADE_ID_KEY: 1,
    }
    in_memory_db.commit()

    now = datetime.now(timezone.utc) + timedelta(hours=1)
    results = facade.reconciler.retry_rejected_orders(s.id, "2026-05-07", now=now)

    assert results == []  # 不再重试
    facade.bridge.place_order.assert_not_called()
    in_memory_db.refresh(child)
    assert child.extra.get(RETRY_FINAL_FAILED_KEY) is True
    # 下一轮再扫，仍不重试且不重复写 final_failed
    results_again = facade.reconciler.retry_rejected_orders(
        s.id, "2026-05-07", now=now + timedelta(minutes=10)
    )
    assert results_again == []


def test_retry_rejected_orders_skips_submission_unknown_without_reconcile_mark(
    in_memory_db, make_session, make_trade
):
    facade = _attach_orders_and_reconciler(_StubFacade(in_memory_db))
    facade.bridge.place_order.return_value = _accepted_bridge_resp("P-NEVER")

    s = make_session()
    trade = make_trade(
        session=s,
        symbol="SHSE.600005",
        direction="buy",
        order_status=ORDER_STATUS_SUBMISSION_UNKNOWN,
        quantity=100,
        filled_quantity=0,
        filled_price=None,
        trigger_strategy_code="strategy_u",
    )
    trade.submitted_price = 10.0
    trade.idempotency_key = f"pt_{s.id}_2026-05-07_SHSE.600005_buy_unknown"
    trade.extra = {"submission_status": "unknown"}  # 没有 reconcile mark
    in_memory_db.commit()

    now = datetime.now(timezone.utc) + timedelta(hours=1)
    results = facade.reconciler.retry_rejected_orders(s.id, "2026-05-07", now=now)
    assert results == []
    facade.bridge.place_order.assert_not_called()


def test_retry_rejected_orders_triggers_after_reconcile_mark_for_unknown(
    in_memory_db, make_session, make_trade
):
    facade = _attach_orders_and_reconciler(_StubFacade(in_memory_db))
    facade.bridge.place_order.return_value = _accepted_bridge_resp("P-OK")

    s = make_session()
    trade = make_trade(
        session=s,
        symbol="SHSE.600006",
        direction="buy",
        order_status=ORDER_STATUS_SUBMISSION_UNKNOWN,
        quantity=100,
        filled_quantity=0,
        filled_price=None,
        trigger_strategy_code="strategy_u2",
    )
    trade.submitted_price = 10.0
    trade.idempotency_key = f"pt_{s.id}_2026-05-07_SHSE.600006_buy_u2"
    trade.extra = {
        "submission_status": "unknown",
        "reconcile_submission_unknown_last_at": "2026-05-07T01:00:00+00:00",
    }
    in_memory_db.commit()

    now = datetime.now(timezone.utc) + timedelta(hours=1)
    results = facade.reconciler.retry_rejected_orders(
        s.id, "2026-05-07", now=now, slot_gate=_StubSlotGate()
    )
    assert len(results) == 1
    assert results[0]["trigger_reason"] == ORDER_STATUS_SUBMISSION_UNKNOWN
    assert results[0]["direction"] == "buy"


def test_backoff_seconds_constant_layout():
    """退避表必须与上限对齐，避免 _is_retry_backoff_satisfied 越界。"""
    assert len(RETRY_BACKOFF_SECONDS) == RETRY_MAX_ATTEMPTS
    assert all(s > 0 for s in RETRY_BACKOFF_SECONDS)
    # 等比递增（每次 ≥ 上一次的 2 倍）：1m → 3m → 9m
    for i in range(1, len(RETRY_BACKOFF_SECONDS)):
        assert RETRY_BACKOFF_SECONDS[i] >= 2 * RETRY_BACKOFF_SECONDS[i - 1]


def test_buy_retry_fail_closed_without_sizing_context(
    in_memory_db, make_session, make_trade
):
    """买单重试缺少可信批次资金上下文时必须 fail-closed，不得绕过现金/额度守卫。"""
    facade = _attach_orders_and_reconciler(_StubFacade(in_memory_db))
    facade.bridge.place_order.return_value = _accepted_bridge_resp("P-NOPE")
    s = make_session()
    _make_retry_later_buy_trade(in_memory_db, make_trade, s)
    now = datetime.now(timezone.utc) + timedelta(hours=1)
    gate = _StubSlotGate(sizing_context=None)
    results = facade.reconciler.retry_rejected_orders(
        s.id, "2026-05-07", now=now, slot_gate=gate
    )
    assert results == []
    facade.bridge.place_order.assert_not_called()


def test_buy_retry_blocked_when_over_capacity_legacy_holdings(
    in_memory_db, make_session, make_trade
):
    """存量 10 只持仓 > 新上限 5 时，即使父买单为 submission_unknown 也不得重试开出第 N+1 只。"""
    facade = _attach_orders_and_reconciler(_StubFacade(in_memory_db))
    facade.bridge.place_order.return_value = _accepted_bridge_resp("P-OVER")
    s = make_session()
    trade = make_trade(
        session=s,
        symbol="600999",
        direction="buy",
        order_status=ORDER_STATUS_SUBMISSION_UNKNOWN,
        quantity=100,
        filled_quantity=0,
        filled_price=None,
        trigger_strategy_code="strategy_u2",
    )
    trade.submitted_price = 10.0
    trade.idempotency_key = f"pt_{s.id}_2026-05-07_600999_buy_u2"
    trade.extra = {
        "submission_status": "unknown",
        "reconcile_submission_unknown_last_at": "2026-05-07T01:00:00+00:00",
    }
    in_memory_db.commit()

    legacy_10 = {f"6000{i:02d}" for i in range(10)}
    gate = _StubSlotGate(
        occupied=legacy_10 | {"600999"},
        positions=legacy_10,
        max_positions=5,
    )
    now = datetime.now(timezone.utc) + timedelta(hours=1)
    results = facade.reconciler.retry_rejected_orders(
        s.id, "2026-05-07", now=now, slot_gate=gate
    )
    assert results == []
    facade.bridge.place_order.assert_not_called()


def test_0959_buy_retry_at_1001_never_expands_open_window_budget(
    in_memory_db, make_session, make_trade
):
    """09:59 触发的买单在 10:01 重试时，仍受 1/5 早段预算约束，不得扩额占用全部余款。"""
    from app.services.paper_trading_entry_dispatch import EntryBatchSizingContext

    facade = _attach_orders_and_reconciler(_StubFacade(in_memory_db))
    facade.bridge.place_order.return_value = _accepted_bridge_resp("P-RETRY-OW")
    s = make_session()
    parent = make_trade(
        session=s,
        symbol="600111",
        direction="buy",
        order_status="rejected",
        quantity=5_000,  # 若无早段约束将试图重报 5000 股（5 万）
        filled_quantity=0,
        filled_price=None,
        trigger_strategy_code="impact",
    )
    parent.submitted_price = 10.0
    parent.idempotency_key = f"paper_s{s.id}_20261120_600111_buy_0959"
    parent.extra = {
        "recommended_action": RECOMMENDED_ACTION_RETRY_LATER,
        "sizing_basis": {
            "trade_date": "2026-11-20",
            "open_window_budget_applied": True,
            "open_window_decision_time_cst": "2026-11-20T09:59:00+08:00",
            "open_window_cash_base": 100_000.0,
            "open_window_symbol_budget": 20_000.0,
        },
    }
    in_memory_db.commit()

    sizing_ctx = EntryBatchSizingContext(
        batch_equity=150_000.0,
        broker_available_cash=150_000.0,
        max_position_pct=None,
        initial_size_fraction=1.0,
        trade_date="2026-11-20",
        open_window_policy={
            "enabled": True,
            "end_time": "10:00",
            "end_hour": 10,
            "end_minute": 0,
            "divisor": 5,
        },
        open_window_cash_base=100_000.0,
        open_window_cash_base_persisted=True,
        open_window_cash_base_source="persisted_manifest",
    )
    gate = _StubSlotGate(
        occupied=set(),
        positions=set(),
        max_positions=5,
        sizing_context=sizing_ctx,
        today_buy_trades=[parent],
    )
    now = datetime.now(timezone.utc) + timedelta(hours=1)
    results = facade.reconciler.retry_rejected_orders(
        s.id, "2026-11-20", now=now, slot_gate=gate
    )
    assert len(results) == 1
    placed_qty = facade.bridge.place_order.call_args.kwargs["quantity"]
    # 20,000 含买费最多 1,900 股（19,005.89 <= 20,000；2,000 股需 20,006.20）
    assert placed_qty == 1_900


def test_extract_trusted_account_capital_rejects_bare_cash_and_missing_positions():
    """P0：不得把孤立 cash 总额当可用现金、不得假定冻结为 0、不得把缺 positions 当空仓。"""
    from app.services.paper_trading_accounting import extract_trusted_account_capital

    pos = [{"symbol": "002343", "volume": 100, "market_value": 1000.0}]

    # 1) 移除 available_cash 与 available、仅留 cash 总额 → 拒绝（绝不假定 frozen=0）
    bare_cash = extract_trusted_account_capital(
        {"total_equity": 68_666.57, "cash": 56_988.57, "positions": pos}
    )
    assert bare_cash["ok"] is False
    assert bare_cash["reason"] == "broker_available_cash_missing"

    # 2) 无显式 available，但同时有可信 cash 总额 + 显式 frozen_cash → 验证净额放行
    net_from_frozen = extract_trusted_account_capital(
        {
            "total_equity": 68_666.57,
            "cash": 56_988.57,
            "frozen_cash": 10_000.0,
            "positions": pos,
        }
    )
    assert net_from_frozen["ok"] is True
    assert net_from_frozen["available_cash"] == pytest.approx(46_988.57)
    assert net_from_frozen["frozen_cash"] == pytest.approx(10_000.0)
    assert net_from_frozen["frozen_cash_known"] is True

    # 2b) frozen_cash=0.0 显式为零时可推导完整净额
    net_zero_frozen = extract_trusted_account_capital(
        {
            "total_equity": 68_666.57,
            "cash": 56_988.57,
            "frozen_cash": 0.0,
            "positions": pos,
        }
    )
    assert net_zero_frozen["ok"] is True
    assert net_zero_frozen["available_cash"] == pytest.approx(56_988.57)
    assert net_zero_frozen["frozen_cash"] == pytest.approx(0.0)

    # 2c) frozen_cash > cash 矛盾 → 拒绝
    bad_frozen = extract_trusted_account_capital(
        {
            "total_equity": 68_666.57,
            "cash": 56_988.57,
            "frozen_cash": 60_000.0,
            "positions": pos,
        }
    )
    assert bad_frozen["ok"] is False
    assert bad_frozen["reason"] == "broker_cash_frozen_inconsistent"

    # 3) 显式 available_cash=0.0（无 cash/frozen）→ ok=True 且 frozen_cash=None（不伪造 0）
    explicit_zero = extract_trusted_account_capital(
        {"total_equity": 68_666.57, "available_cash": 0.0, "positions": pos}
    )
    assert explicit_zero["ok"] is True
    assert explicit_zero["available_cash"] == 0.0
    assert explicit_zero["frozen_cash"] is None
    assert explicit_zero["frozen_cash_known"] is False

    # 4) 缺失 positions（含 position_count=10）→ 拒绝
    missing_pos = extract_trusted_account_capital(
        {
            "total_equity": 173_007.59,
            "available_cash": 128_032.59,
            "cash": 128_032.59,
            "position_count": 10,
        }
    )
    assert missing_pos["ok"] is False
    assert missing_pos["reason"] == "broker_positions_missing"

    # 5) positions=[] 但 position_count=10 → 拒绝
    cnt_mismatch = extract_trusted_account_capital(
        {
            "total_equity": 173_007.59,
            "available_cash": 128_032.59,
            "positions": [],
            "position_count": 10,
        }
    )
    assert cnt_mismatch["ok"] is False
    assert cnt_mismatch["reason"] == "broker_position_count_mismatch"

    # 6) positions=[] 但 market_value > 0 → 拒绝
    mv_mismatch = extract_trusted_account_capital(
        {
            "total_equity": 173_007.59,
            "available_cash": 128_032.59,
            "positions": [],
            "market_value": 44_975.0,
        }
    )
    assert mv_mismatch["ok"] is False
    assert mv_mismatch["reason"] == "broker_positions_market_value_mismatch"

    # 7) 持仓条目缺少 volume/quantity 字段 → 拒绝（不可按零丢弃）
    missing_qty = extract_trusted_account_capital(
        {
            "total_equity": 173_007.59,
            "available_cash": 128_032.59,
            "positions": [{"symbol": "SHSE.600576", "market_value": 3840.0}],
        }
    )
    assert missing_qty["ok"] is False
    assert missing_qty["reason"] == "broker_position_quantity_missing"

    # 8) 真实空仓 positions=[] 且 position_count=0、market_value=0 → 合法通过
    real_empty = extract_trusted_account_capital(
        {
            "total_equity": 173_007.59,
            "available_cash": 173_007.59,
            "cash": 173_007.59,
            "market_value": 0.0,
            "position_count": 0,
            "positions": [],
        }
    )
    assert real_empty["ok"] is True
    assert real_empty["positions"] == []
    assert real_empty["position_count"] == 0


def test_sync_positions_validates_before_write_and_allows_real_empty(
    in_memory_db, make_session
):
    """P0：strict 与非 strict sync_positions 在任何写回前校验；异常不改现金不清旧仓，真实空仓可清零。"""
    from app.db.models import PaperPosition

    s = make_session()
    s.current_cash = 128_032.59
    s.metrics_json = {"terminal_account": {"available_cash": 128_032.59, "position_count": 2}}
    in_memory_db.add_all(
        [
            PaperPosition(session_id=s.id, symbol="002343", quantity=300, avg_cost=10.0, market_value=3000.0),
            PaperPosition(session_id=s.id, symbol="002843", quantity=500, avg_cost=12.0, market_value=6000.0),
        ]
    )
    in_memory_db.commit()

    facade = _attach_orders_and_reconciler(_StubFacade(in_memory_db))

    # A) 仅留 cash（无 available_cash/available/frozen_cash）→ strict 与非 strict 均拒写
    bare_cash_snap = {
        "total_equity": 68_666.57,
        "cash": 56_988.57,
        "positions": [
            {"symbol": "002343", "volume": 300, "market_value": 3000.0},
            {"symbol": "002843", "volume": 500, "market_value": 6000.0},
        ],
    }
    facade.bridge.get_account_snapshot = MagicMock(return_value=bare_cash_snap)
    ok_strict, pos_strict, raw_strict = facade.reconciler.sync_positions_strict_with_snapshot(s.id)
    assert ok_strict is False and pos_strict == [] and raw_strict is None
    assert facade.reconciler.last_sync_error[0] == "broker_available_cash_missing"

    res_non_strict = facade.reconciler.sync_positions(s.id, account_snapshot=bare_cash_snap)
    assert res_non_strict == []
    in_memory_db.refresh(s)
    assert s.current_cash == pytest.approx(128_032.59)
    assert (
        in_memory_db.query(PaperPosition)
        .filter(PaperPosition.session_id == s.id, PaperPosition.quantity > 0)
        .count()
        == 2
    )

    # B) 移除 positions（保留 position_count=2）→ strict 与非 strict 均拒写，旧仓绝不被清零
    no_pos_snap = {
        "total_equity": 137_032.59,
        "available_cash": 128_032.59,
        "cash": 128_032.59,
        "market_value": 9_000.0,
        "position_count": 2,
    }
    facade.bridge.get_account_snapshot = MagicMock(return_value=no_pos_snap)
    ok_strict2, pos_strict2, _ = facade.reconciler.sync_positions_strict_with_snapshot(s.id)
    assert ok_strict2 is False and pos_strict2 == []
    assert facade.reconciler.last_sync_error[0] == "broker_positions_missing"

    res_non_strict2 = facade.reconciler.sync_positions(s.id, account_snapshot=no_pos_snap)
    assert res_non_strict2 == []
    active_after = (
        in_memory_db.query(PaperPosition)
        .filter(PaperPosition.session_id == s.id, PaperPosition.quantity > 0)
        .all()
    )
    assert sorted((p.symbol, p.quantity) for p in active_after) == [
        ("002343", 300),
        ("002843", 500),
    ]

    # C) 真实空仓 positions=[] 且 position_count=0、market_value=0 → 正常清零并更新现金
    real_empty_snap = {
        "total_equity": 137_032.59,
        "available_cash": 137_032.59,
        "cash": 137_032.59,
        "market_value": 0.0,
        "position_count": 0,
        "positions": [],
    }
    facade.bridge.get_account_snapshot = MagicMock(return_value=real_empty_snap)
    ok_empty, pos_empty, _ = facade.reconciler.sync_positions_strict_with_snapshot(s.id)
    assert ok_empty is True and pos_empty == []
    in_memory_db.refresh(s)
    assert s.current_cash == pytest.approx(137_032.59)
    assert (
        in_memory_db.query(PaperPosition)
        .filter(PaperPosition.session_id == s.id, PaperPosition.quantity > 0)
        .count()
        == 0
    )


@pytest.mark.parametrize(
    "symbol,prev,lower,upper",
    [
        ("002086", 3.75, 3.38, 4.13),
        ("002242", 35.04999923706055, 31.55, 38.56),
        ("300001", 10.0, 8.0, 12.0),
        ("600001", 0.02, 0.01, 0.03),
        ("600001", 0.01, 0.01, 0.02),
    ],
)
def test_exchange_price_ticks_control_both_acceptance_and_queue(
    symbol, prev, lower, upper
):
    from app.services.paper_trading_helpers import (
        _is_limit_up_buy_price,
        _validate_price_limit,
    )

    for price, valid, queues in [
        (lower, True, False),
        (upper, True, True),
        (round(upper + 0.01, 2), False, False),
        (round(lower - 0.01, 2), False, False),
    ]:
        assert _validate_price_limit(symbol, price, prev)[0] is valid
        assert _is_limit_up_buy_price(symbol, price, prev) is queues
    assert _validate_price_limit(symbol, upper + 1, None)[0]
    assert not _is_limit_up_buy_price(symbol, upper, None)


def test_price_limit_handles_broker_float32_price_and_invalid_values(
    in_memory_db, make_session
):
    import struct

    from app.services.paper_trading_helpers import (
        _is_limit_up_buy_price,
        _normalize_order_price,
        _validate_price_limit,
    )

    f32_413 = struct.unpack("f", struct.pack("f", 4.13))[0]
    f32_338 = struct.unpack("f", struct.pack("f", 3.38))[0]
    f32_3856 = struct.unpack("f", struct.pack("f", 38.56))[0]
    f32_3505 = struct.unpack("f", struct.pack("f", 35.05))[0]
    assert _normalize_order_price(f32_413) == 4.13
    assert _normalize_order_price(f32_338) == 3.38
    assert _normalize_order_price(f32_3856) == 38.56
    assert _normalize_order_price(10.1 * 1.1) == 11.11
    assert _normalize_order_price(4.13005) == 4.13005
    assert _normalize_order_price(4.134) == 4.134

    assert _validate_price_limit("002086", f32_413, 3.75)[0] is True
    assert _is_limit_up_buy_price("002086", f32_413, 3.75) is True
    assert _validate_price_limit("002086", f32_338, 3.75)[0] is True
    assert _is_limit_up_buy_price("002086", f32_338, 3.75) is False
    assert _validate_price_limit("002242", f32_3856, f32_3505)[0] is True
    assert _is_limit_up_buy_price("002242", f32_3856, f32_3505) is True
    # 真实亚分越界（含 4.13005 / 4.134，非 IEEE binary32 往返）两侧口径一致拒绝并保留真实拒因
    for bad_px, bad_text in [(4.13005, "4.13005"), (4.134, "4.134"), (3.37995, "3.37995")]:
        ok, reason = _validate_price_limit("002086", bad_px, 3.75)
        assert ok is False and bad_text in reason
        assert _is_limit_up_buy_price("002086", bad_px, 3.75) is False
    assert _validate_price_limit("002086", float("nan"), 3.75)[0] is False
    assert _is_limit_up_buy_price("002086", float("nan"), 3.75) is False

    # 买卖两侧下单与桥 HTTP / 持久 submitted_price 共用唯一可申报价
    from unittest.mock import MagicMock

    sess = make_session()
    facade = _StubFacade(in_memory_db)
    facade.reconciler = MagicMock()
    facade.reconciler.find_same_day_blocking_sell_trade.return_value = None
    facade.attribution = MagicMock()
    sent_orders: list[tuple[str, str, float]] = []

    def _capture_order(**kwargs):
        sent_orders.append((kwargs["side"], kwargs["symbol"], kwargs["limit_price"]))
        return {
            "submission_status": "accepted",
            "order_status": "submitted",
            "provider_order_id": f"MOCK-{len(sent_orders)}",
            "filled_quantity": 0,
        }

    facade.bridge.place_order.side_effect = _capture_order
    orders = OrderPlacementService(facade)
    t_buy1 = orders.place_buy_order(
        sess, "002086", 100, f32_413, "2026-11-23", "t", prev_close=3.75, slot_label="b1"
    )
    t_buy2 = orders.place_buy_order(
        sess, "002242", 100, f32_3856, "2026-11-23", "t", prev_close=f32_3505, slot_label="b2"
    )
    t_sell = orders.place_sell_order(
        sess, "002086", 100, "2026-11-23", "t", prev_close=3.75, price=f32_338, slot_label="s1"
    )
    t_bad = orders.place_buy_order(
        sess, "002086", 100, 4.13005, "2026-11-23", "t", prev_close=3.75, slot_label="b3"
    )
    assert sent_orders == [("BUY", "002086", 4.13), ("BUY", "002242", 38.56), ("SELL", "002086", 3.38)]
    assert t_buy1.submitted_price == 4.13 and t_buy1.extra.get("limit_up_buy_hold") is True
    assert t_buy2.submitted_price == 38.56 and t_buy2.extra.get("limit_up_buy_hold") is True
    assert t_sell.submitted_price == 3.38 and t_sell.order_status == "submitted"
    assert t_bad.order_status == "price_rejected"
    assert t_bad.submitted_price == 4.13005
    assert "4.13005" in t_bad.extra["rejection_reason"]


def test_order_and_sell_last_resort_use_raw_not_adjusted(in_memory_db, make_session):
    import pandas as pd

    from app.services.data.provider_base import ProviderResult, ProviderStatus

    s = make_session()
    facade = _StubFacade(in_memory_db)
    orders = OrderPlacementService(facade)

    def daily(symbol, start, end, adjust="hfq", persist_to_db=True):
        assert symbol == "600248" and not persist_to_db
        return ProviderResult(
            ProviderStatus.OK,
            pd.DataFrame([{"date": end, "close": {"": 2.56, "hfq": 11.19}[adjust]}]),
        )

    facade.provider.bars.get_daily_bars.side_effect = daily
    assert orders.get_close_price("600248", "2026-11-10") == 2.56
    assert orders.get_sell_fallback_price(s.id, "600248", None, "2026-11-10") == 2.56


def test_order_prev_close_and_sell_fallback_with_warm_raw_stockdb_and_error(
    in_memory_db, make_session, monkeypatch
):
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus

    days = ["2026-11-09", "2026-11-10", "2026-11-11"]
    raw_df = pd.DataFrame(
        {"date": days, "close": [2.60, 2.56, 2.55], "turnover_rate": [0.02] * 3}
    )
    sess = make_session()

    def _make_orders(sdb_result, sina_result):
        cache = _ProviderCache()
        disk = cache._disk = Mock()
        disk.get_daily_bars_partial.return_value = raw_df.iloc[[0]].copy()
        disk.get_daily_bars_cached_range.return_value = (days[0], days[0])
        bars = module.BarsProvider(cache)
        monkeypatch.setattr(bars, "_get_expected_trade_dates", lambda *_: days)
        monkeypatch.setattr(bars, "_fetch_daily_bars_sina", lambda *a, **k: sina_result)
        gm_mock = Mock()
        gm_mock.get_daily_bars.return_value = ProviderResult(
            ProviderStatus.ERROR, error_message="gm timeout"
        )
        monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)
        sdb_mock = Mock()
        sdb_mock.get_daily_bars.return_value = sdb_result
        monkeypatch.setattr(module, "_get_stockdb_provider", lambda: sdb_mock)
        facade = _StubFacade(in_memory_db)
        facade.provider.bars = bars
        return OrderPlacementService(facade), disk

    # 1) 部分缓存 + Sina/GM 超时 -> 走整段 StockDB raw，真实消费者拿到 2.56 / 2.55，不污染共享缓存
    orders_sdb, disk_sdb = _make_orders(
        ProviderResult(ProviderStatus.OK, raw_df.copy(), {"actual_adjust": "none"}),
        ProviderResult(ProviderStatus.ERROR, error_message="sina timeout"),
    )
    assert orders_sdb.get_prev_close("601902", "2026-11-11") == 2.56
    assert orders_sdb.get_sell_fallback_price(sess.id, "601902", None, "2026-11-11") == 2.55
    disk_sdb.put_daily_bars.assert_not_called()

    # 2) StockDB 也不可用 -> 绝不拿陈旧 11-09 (2.60) 冒充最新价
    orders_err, _ = _make_orders(
        ProviderResult(ProviderStatus.MISSING_DATA),
        ProviderResult(ProviderStatus.ERROR, error_message="sina timeout"),
    )
    assert orders_err.get_prev_close("601902", "2026-11-11") is None
    assert orders_err.get_sell_fallback_price(sess.id, "601902", None, "2026-11-11") is None

    # 3) Sina 恢复 -> 增量补齐并恢复 2.56 / 2.55，写入 raw 共享缓存
    orders_ok, disk_ok = _make_orders(
        ProviderResult(ProviderStatus.MISSING_DATA),
        ProviderResult(
            ProviderStatus.OK, raw_df.iloc[1:].reset_index(drop=True), {"source": "sina"}
        ),
    )
    assert orders_ok.get_prev_close("601902", "2026-11-11") == 2.56
    assert orders_ok.get_sell_fallback_price(sess.id, "601902", None, "2026-11-11") == 2.55
    assert disk_ok.put_daily_bars.called


def test_daily_preload_surfaces_daily_bars_coverage_to_manifest_and_perf(
    in_memory_db, make_session
):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import pandas as pd

    from app.services import daily_perf_probe as perf
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.paper_trading_daily import DailyRunService

    sess = make_session()
    facade = _StubFacade(in_memory_db)
    ep = MagicMock()
    ep.fetch_market_events.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    ep.merge_eastmoney_financial_events.side_effect = lambda ev, sc, *a, **k: (ev, sc)
    ep.merge_index_rebalance_events.side_effect = lambda ev, sc, *a, **k: (ev, sc)
    facade._get_event_provider = MagicMock(return_value=ep)
    facade.registry = MagicMock()
    facade.registry.get_metadata.return_value = None
    facade.candidates = MagicMock()
    facade.candidates.load_xueqiu_hot_stock.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    facade.candidates.build_cross_section_factors.return_value = {}
    facade.provider.market_flow.get_dragon_tiger_standardized.return_value = (
        ProviderResult(ProviderStatus.MISSING_DATA)
    )
    facade.provider.bars.get_trade_calendar.return_value = ProviderResult(
        ProviderStatus.OK,
        ["2026-11-09", "2026-11-10", "2026-11-11"],
        {"coverage_complete": True},
    )
    sample_df = pd.DataFrame(
        {"date": ["2026-11-09", "2026-11-11"], "close": [11.36, 11.14]}
    )
    facade.provider.bars.preload_runtime_daily_bars.return_value = (
        {"601901": sample_df},
        {
            "requested": 1,
            "stockdb_today_rows": 0,
            "stockdb_append_hit": 0,
            "disk_hit": 0,
            "sina_fallback": 1,
            "gm_fallback": 0,
            "stockdb_price_fallback": 0,
            "ok": 1,
            "missing": 0,
            "error": 0,
            "calendar_status": "verified_complete",
            "calendar_unverified_reason": None,
            "coverage_verified_complete": 0,
            "coverage_known_missing_dates": 1,
            "coverage_calendar_unverified": 0,
            "degraded": 1,
            "degraded_reason_counts": {"拉取后仍存在缺失交易日数据": 1},
            "known_missing_dates_symbols": [
                {
                    "symbol": "601901",
                    "source": "sina",
                    "missing_trade_dates": ["2026-11-10"],
                    "reason": "拉取后仍存在缺失交易日数据",
                }
            ],
            "calendar_unverified_symbols": [],
            "degraded_fallback_symbols": [],
        },
    )
    daily_svc = DailyRunService(facade)
    with perf.activate("daily", session_id=sess.id, trade_date="2026-11-11") as probe:
        ctx = daily_svc._step_preload_market_data(
            session=sess,
            group=SimpleNamespace(id=1),
            strategies={},
            trade_date="2026-11-11",
            execution_candidates=["601901"],
            local_positions={},
        )
        perf_data = probe.to_dict()

    assert "601901" in ctx["daily_bars_cache"]
    rt = sess.input_manifest["daily_bars_runtime"]
    assert rt["ok"] == 1
    assert rt["calendar_status"] == "verified_complete"
    assert rt["coverage_known_missing_dates"] == 1
    assert rt["degraded"] == 1
    assert rt["known_missing_dates_symbols"][0]["symbol"] == "601901"
    assert rt["known_missing_dates_symbols"][0]["missing_trade_dates"] == ["2026-11-10"]
    counters = perf_data["counters"]
    assert counters["daily_bars_coverage_known_missing_dates"] == 1
    assert counters["daily_bars_degraded"] == 1


def test_order_pricing_target_date_alignment_and_early_gap_control(
    in_memory_db, make_session, monkeypatch
):
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.paper_trading_orders import OrderPlacementService

    sess = make_session()
    cal_days = ["2026-11-06", "2026-11-09", "2026-11-10", "2026-11-11"]
    price_map = {
        "2026-11-06": 2.64,
        "2026-11-09": 2.60,
        "2026-11-10": 2.56,
        "2026-11-11": 2.55,
    }

    def _df_for(ds):
        return pd.DataFrame(
            [
                {
                    "date": d,
                    "__bt_date_key": d,
                    "open": price_map[d],
                    "high": price_map[d],
                    "low": price_map[d],
                    "close": price_map[d],
                    "volume": 10000.0,
                    "amount": 25000.0,
                    "turnover_rate": 0.01,
                }
                for d in ds
            ]
        )

    def _build_orders(disk_days, sina_fn, gm_fn):
        cache = _ProviderCache()
        disk = cache._disk = Mock()

        def _partial(sym, sd, ed, adj):
            matched = [d for d in disk_days if sd <= d <= ed]
            return _df_for(matched) if matched else pd.DataFrame()

        disk.get_daily_bars_partial.side_effect = _partial
        disk.get_daily_bars_cached_range.return_value = (
            (disk_days[0], disk_days[-1]) if disk_days else None
        )
        bars = module.BarsProvider(cache)
        monkeypatch.setattr(
            bars,
            "get_trade_calendar",
            lambda a, b, *args: ProviderResult(
                ProviderStatus.OK,
                [d for d in cal_days if a <= d <= b],
                {"coverage_complete": True},
            ),
        )
        monkeypatch.setattr(bars, "_fetch_daily_bars_sina", sina_fn)
        gm_mock = Mock()
        gm_mock.get_daily_bars.side_effect = gm_fn
        monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)
        sdb_mock = Mock()
        sdb_mock.get_daily_bars.return_value = ProviderResult(
            ProviderStatus.MISSING_DATA
        )
        monkeypatch.setattr(module, "_get_stockdb_provider", lambda: sdb_mock)
        facade = _StubFacade(in_memory_db)
        facade.provider.bars = bars
        return OrderPlacementService(facade)

    # 1) 600922: 仅缓存 09 日 (2.60)，三源对 10/11 返回空 -> 不得拿 2.60 冒充昨收或卖出兜底价
    orders_922 = _build_orders(
        ["2026-11-09"],
        lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
        lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
    )
    assert orders_922.get_prev_close("600922", "2026-11-11") is None
    assert (
        orders_922.get_sell_fallback_price(sess.id, "600922", None, "2026-11-11")
        is None
    )

    # 2) 600923: 缓存实有 10 日 (2.56)，11 日两上游超时 -> 昨收和卖出兜底均可用 2.56，买单 2.84 按 2.82 涨停本地拒绝
    orders_923 = _build_orders(
        ["2026-11-09", "2026-11-10"],
        lambda *a, **k: ProviderResult(ProviderStatus.ERROR, error_message="timeout"),
        lambda *a, **k: ProviderResult(ProviderStatus.ERROR, error_message="timeout"),
    )
    prev_923 = orders_923.get_prev_close("600923", "2026-11-11")
    assert prev_923 == 2.56
    assert (
        orders_923.get_sell_fallback_price(sess.id, "600923", None, "2026-11-11")
        == 2.56
    )
    trade_923 = orders_923.place_buy_order(
        session=sess,
        symbol="600923",
        quantity=100,
        price=2.84,
        prev_close=prev_923,
        trade_date="2026-11-11",
        trigger_code="test_limit_check",
    )
    assert trade_923.order_status == "price_rejected"

    # 3) 600924: 冷取有 09 (2.60) 与 11 (2.55) 缺 10 -> 11 当日价 2.55 可用，但昨收必须为 None（绝非 2.60）
    def _sina_924(sym, sd, ed, adj, q):
        sd_iso = f"{sd[:4]}-{sd[4:6]}-{sd[6:]}" if "-" not in sd else sd
        ed_iso = f"{ed[:4]}-{ed[4:6]}-{ed[6:]}" if "-" not in ed else ed
        matched = [d for d in ("2026-11-09", "2026-11-11") if sd_iso <= d <= ed_iso]
        if not matched:
            return ProviderResult(ProviderStatus.MISSING_DATA)
        return ProviderResult(ProviderStatus.OK, _df_for(matched), {"source": "sina"})

    orders_924 = _build_orders(
        [],
        _sina_924,
        lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
    )
    assert orders_924.get_close_price("600924", "2026-11-11") == 2.55
    assert orders_924.get_prev_close("600924", "2026-11-11") is None
    assert (
        orders_924.get_sell_fallback_price(sess.id, "600924", None, "2026-11-11")
        == 2.55
    )

    # 4) 正对照：仅早期 06 日缺失、10/11 完整，不要求 10/30 天全覆盖；周一按日历取周五 06 日
    orders_ctrl = _build_orders(
        ["2026-11-10", "2026-11-11"],
        lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
        lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
    )
    assert orders_ctrl.get_prev_close("600925", "2026-11-11") == 2.56
    assert orders_ctrl.get_close_price("600925", "2026-11-11") == 2.55

    orders_mon = _build_orders(
        ["2026-11-06"],
        lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
        lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
    )
    assert orders_mon.get_prev_close("600925", "2026-11-09") == 2.64


def test_daily_exit_quantizes_accounting_prices_and_preserves_external_limit_checks(
    in_memory_db, make_session
):
    from decimal import Decimal
    from types import SimpleNamespace

    from app.db.models import PaperPosition, PaperTrade
    from app.services.paper_trading_daily import DailyRunService
    from app.services.paper_trading_orders import OrderPlacementService

    sess = make_session()
    p1 = PaperPosition(
        session_id=sess.id,
        symbol="600931",
        quantity=100,
        avg_cost=51.0871,
        market_value=5108.71,
    )
    p2 = PaperPosition(
        session_id=sess.id,
        symbol="600932",
        quantity=100,
        avg_cost=50.7734,
        market_value=5077.34,
    )
    p3 = PaperPosition(
        session_id=sess.id,
        symbol="600933",
        quantity=100,
        avg_cost=0.0,
        market_value=5077.34,
    )
    in_memory_db.add_all([p1, p2, p3])
    in_memory_db.commit()

    sent_orders = []

    class _StrictCentBridge:
        def place_order(self, **kw):
            price = kw["limit_price"]
            dec = Decimal(str(price))
            if dec != dec.quantize(Decimal("0.01")):
                return {
                    "submission_status": "rejected",
                    "error": f"non-cent tick rejected: {price}",
                }
            sent_orders.append((kw["symbol"], price))
            return {
                "submission_status": "accepted",
                "order_status": "submitted",
                "provider_order_id": f"STRICT-{len(sent_orders)}",
                "filled_quantity": 0,
            }

    facade = _StubFacade(in_memory_db)
    facade.bridge = _StrictCentBridge()
    orders_svc = OrderPlacementService(facade)
    orders_svc.get_close_price = lambda sym, td: None
    orders_svc.get_prev_close = lambda sym, td: None if sym == "600933" else 51.00
    facade.orders = orders_svc
    facade.reconciler = SimpleNamespace(
        cancel_stale_open_sells=lambda sid: 0,
        find_same_day_blocking_sell_trade=lambda *a, **k: None,
        apply_trade_pnl_if_possible=lambda trade: None,
        has_blocking_sell_order=lambda sid, sym: False,
        ensure_position_sellable_on_bridge=lambda sess, sym, qty: (True, None),
        check_cash_before_buy=lambda *a, **k: (True, None),
    )
    facade.attribution = SimpleNamespace(
        record_order_submitted=lambda *a, **k: None,
        record_exit_order_submitted=lambda *a, **k: None,
        create_exit_attribution=lambda *a, **k: None,
        upsert_trade_attribution=lambda *a, **k: None,
    )
    facade.snapshot = SimpleNamespace(
        merge_decision_snapshot_extra=lambda *a, **k: None,
    )
    daily_svc = DailyRunService(facade)

    local_positions = {p.symbol: p for p in (p1, p2, p3)}
    bridge_positions = {
        sym: {"sellable_quantity": 100, "volume_today": 0}
        for sym in ("600931", "600932", "600933")
    }
    exit_count = daily_svc._step_execute_exits_and_reduces(
        session=sess,
        group=SimpleNamespace(action_policy={"time_stop_days": 5}),
        trade_date="2026-11-11",
        local_positions=local_positions,
        bridge_positions_by_symbol=bridge_positions,
        exit_signals={"600931", "600932", "600933"},
        reduce_signals=set(),
        time_stop_holding_days={"600931": 6, "600932": 6, "600933": 6},
        broker_query_ok=True,
    )

    assert exit_count == 3
    sent_map = dict(sent_orders)
    assert sent_map == {
        "600931": 51.09,
        "600932": 50.77,
        "600933": 50.77,
    }
    trades = (
        in_memory_db.query(PaperTrade)
        .filter(PaperTrade.session_id == sess.id, PaperTrade.direction == "sell")
        .all()
    )
    trade_map = {
        t.symbol: (
            t.order_status,
            t.submitted_price,
            (t.extra or {}).get("cost_basis_at_fill"),
        )
        for t in trades
    }
    assert trade_map == {
        "600931": ("submitted", 51.09, 51.0871),
        "600932": ("submitted", 50.77, 50.7734),
        "600933": ("submitted", 50.77, None),
    }
    # 持仓原始记账均价绝不被四舍五入篡改
    in_memory_db.refresh(p1)
    in_memory_db.refresh(p2)
    assert p1.avg_cost == 51.0871
    assert p2.avg_cost == 50.7734

    # 外部显式亚分越涨停价仍按原值拒绝，不得通过取整绕过涨跌停
    for idx, over_price in enumerate((4.13005, 4.134)):
        rej = orders_svc.place_buy_order(
            session=sess,
            symbol="600934",
            quantity=100,
            price=over_price,
            prev_close=3.75,
            trade_date="2026-11-11",
            trigger_code="test_external_over_limit",
            slot_label=f"over_{idx}",
        )
        assert rej.order_status == "price_rejected"
        assert rej.submitted_price == over_price


def test_order_pricing_local_calendar_proof_handles_short_calendar_holiday_and_unprovable_gap(
    in_memory_db, make_session, monkeypatch
):
    from datetime import date, timedelta
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.paper_trading_orders import OrderPlacementService

    sess = make_session()

    def _make_orders(cal_dates, raw_prices):
        cache = _ProviderCache()
        disk = cache._disk = Mock()

        def _partial(sym, sd, ed, adj):
            rows = [
                {
                    "date": d,
                    "__bt_date_key": d,
                    "open": p,
                    "high": p,
                    "low": p,
                    "close": p,
                    "volume": 10000.0,
                    "amount": 26000.0,
                    "turnover_rate": 0.01,
                }
                for d, p in sorted(raw_prices.items())
                if sd <= d <= ed
            ]
            return pd.DataFrame(rows) if rows else pd.DataFrame()

        disk.get_daily_bars_partial.side_effect = _partial
        disk.get_daily_bars_cached_range.return_value = (
            (min(raw_prices), max(raw_prices)) if raw_prices else None
        )
        disk.get_static.return_value = None
        bars = module.BarsProvider(cache)

        def _cal(sd, ed, exchange="SSE"):
            sd_iso = sd[:10]
            ed_iso = ed[:10]
            filtered = [d for d in cal_dates if sd_iso <= d <= ed_iso]
            cov = bool(cal_dates and cal_dates[0] <= sd_iso and cal_dates[-1] >= ed_iso)
            return ProviderResult(
                ProviderStatus.OK if cov else ProviderStatus.DEGRADED,
                filtered,
                {
                    "source": "akshare_sina",
                    "actual_min_date": cal_dates[0] if cal_dates else None,
                    "actual_max_date": cal_dates[-1] if cal_dates else None,
                    "coverage_complete": cov,
                },
            )

        monkeypatch.setattr(bars, "get_trade_calendar", _cal)
        monkeypatch.setattr(
            bars,
            "_fetch_daily_bars_sina",
            lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
        )
        gm_mock = Mock()
        gm_mock.get_daily_bars.return_value = ProviderResult(
            ProviderStatus.MISSING_DATA
        )
        monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)
        sdb_mock = Mock()
        sdb_mock.get_daily_bars.return_value = ProviderResult(
            ProviderStatus.MISSING_DATA
        )
        monkeypatch.setattr(module, "_get_stockdb_provider", lambda: sdb_mock)
        facade = _StubFacade(in_memory_db)
        facade.provider.bars = bars
        return OrderPlacementService(facade)

    # 1) 短日历 11-04..11-12（30 天长窗不可验证，但局部 [11-06, 11-09] 完整）：周一 11-09 必须证实周五 2.60 并拒掉 2.90 买单
    short_cal = [
        (date(2026, 11, 4) + timedelta(days=i)).isoformat()
        for i in range(9)
        if (date(2026, 11, 4) + timedelta(days=i)).weekday() < 5
    ]
    orders_short = _make_orders(short_cal, {"2026-11-06": 2.60})
    pc_short = orders_short.get_prev_close("600983", "2026-11-09")
    assert pc_short == 2.60
    assert (
        orders_short.get_sell_fallback_price(sess.id, "600983", None, "2026-11-09")
        == 2.60
    )
    rej = orders_short.place_buy_order(
        session=sess,
        symbol="600983",
        quantity=100,
        price=2.90,
        prev_close=pc_short,
        trade_date="2026-11-09",
        trigger_code="short_cal_limit",
    )
    assert rej.order_status == "price_rejected"

    # 2) 长假对照（国庆 10-01..10-08 休市，日历仅覆盖 09-30..10-12）：10-09 局部证实前收 09-30 (2.70)
    holiday_cal = ["2026-09-30", "2026-10-09", "2026-10-12"]
    orders_hol = _make_orders(holiday_cal, {"2026-09-30": 2.70})
    assert orders_hol.get_prev_close("600987", "2026-10-09") == 2.70
    assert (
        orders_hol.get_sell_fallback_price(sess.id, "600987", None, "2026-10-09")
        == 2.70
    )

    # 3) 尾部截断日历（仅到 11-06，无法证实 11-06 到 11-09 相邻）：绝不猜“周一总取周五”
    trunc_cal = ["2026-11-04", "2026-11-05", "2026-11-06"]
    orders_trunc = _make_orders(trunc_cal, {"2026-11-06": 2.60})
    assert orders_trunc.get_prev_close("600988", "2026-11-09") is None
    assert (
        orders_trunc.get_sell_fallback_price(sess.id, "600988", None, "2026-11-09")
        is None
    )

    # 4) 真正缺少周五 11-06 价格，仅缓存周四 11-05 (2.65)：绝不拿陈旧周四冒充
    orders_miss = _make_orders(short_cal, {"2026-11-05": 2.65})
    assert orders_miss.get_prev_close("600989", "2026-11-09") is None
    assert (
        orders_miss.get_sell_fallback_price(sess.id, "600989", None, "2026-11-09")
        is None
    )


def test_r5_hot_calendar_revision_and_gm_partial_window_prev_close(
    in_memory_db, make_session, monkeypatch
):
    """R5 A1/A2：热进程感知同伴修订日历切换昨收 2.65->2.60 拒 2.90；GM 仅覆盖窄窗 [11-06, 11-09] 且宽窗失败/新浪超时仍能证实周五 2.60。"""
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.paper_trading_orders import OrderPlacementService

    sess = make_session()

    def _raw_df(prices: dict[str, float], sd: str, ed: str) -> pd.DataFrame:
        rows = [
            {
                "date": d,
                "__bt_date_key": d,
                "open": p,
                "high": p,
                "low": p,
                "close": p,
                "volume": 15000.0,
                "amount": 15000.0 * p,
                "turnover_rate": 0.012,
            }
            for d, p in sorted(prices.items())
            if sd <= d <= ed
        ]
        return pd.DataFrame(rows) if rows else pd.DataFrame()

    # A1: 热订单进程先命中缺周五的静态日历拿到 2.65，同伴进程补回 11-06 后热进程立刻改用 2.60 并拒 2.90
    shared_static = {"trade_calendar_SSE": ["2026-11-02", "2026-11-05", "2026-11-09", "2026-11-10"]}
    rev_state = {"n": 1}
    raw_937 = {"2026-11-05": 2.65, "2026-11-06": 2.60}

    class _PeerDisk:
        def get_static(self, key, ttl_seconds):
            val = shared_static.get(key)
            return list(val) if val is not None else None

        def get_static_token(self, key):
            val = shared_static.get(key)
            return f"{rev_state['n']}:{int(val is not None)}:{len(val or [])}"

        def put_static(self, key, data, ttl_seconds=None):
            shared_static[key] = list(data)
            rev_state["n"] += 1

        def merge_static(self, key, ttl_seconds, merge_fn, write_ttl_seconds=None):
            cur = shared_static.get(key)
            merged, should_write = merge_fn(list(cur) if cur is not None else None)
            if should_write:
                shared_static[key] = list(merged)
                rev_state["n"] += 1
            return merged, should_write

        def get_daily_bars_partial(self, sym, sd, ed, adj=""):
            return _raw_df(raw_937, sd, ed) if adj == "" else pd.DataFrame()

        def get_daily_bars_cached_range(self, sym, adj=""):
            return ("2026-11-05", "2026-11-06") if adj == "" else None

        def put_daily_bars(self, sym, adj, df):
            pass

    gm_down = Mock()
    gm_down.get_trade_calendar.return_value = ProviderResult(
        ProviderStatus.ERROR, error_message="gm_503"
    )
    gm_down.get_daily_bars.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    sdb_down = Mock()
    sdb_down.get_daily_bars.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_down)
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: sdb_down)

    cache_hot = _ProviderCache()
    cache_hot._disk = _PeerDisk()
    bars_hot = module.BarsProvider(cache_hot)
    monkeypatch.setattr(
        bars_hot,
        "_fetch_daily_bars_sina",
        lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
    )
    facade_hot = _StubFacade(in_memory_db)
    facade_hot.provider.bars = bars_hot
    orders_hot = OrderPlacementService(facade_hot)

    assert orders_hot.get_prev_close("600937", "2026-11-09") == 2.65
    # 同伴进程修订静态日历补回 2026-11-06
    cache_hot._disk.put_static(
        "trade_calendar_SSE",
        ["2026-11-02", "2026-11-05", "2026-11-06", "2026-11-09", "2026-11-10"],
    )
    pc_after = orders_hot.get_prev_close("600937", "2026-11-09")
    assert pc_after == 2.60
    assert (
        orders_hot.get_sell_fallback_price(sess.id, "600937", None, "2026-11-09")
        == 2.60
    )
    rej_a1 = orders_hot.place_buy_order(
        session=sess,
        symbol="600937",
        quantity=100,
        price=2.90,
        prev_close=pc_after,
        trade_date="2026-11-09",
        trigger_code="r5_a1_limit",
    )
    assert rej_a1.order_status == "price_rejected"

    # A2: GM 仅返回 [11-06, 11-09]（窄窗完整、4d/15d/31d 宽窗覆盖不足），静态缓存为空且新浪日历超时
    gm_narrow = Mock()
    gm_narrow.get_trade_calendar.return_value = ProviderResult(
        ProviderStatus.OK,
        ["2026-11-06", "2026-11-09"],
        {"source": "gm_provider"},
    )
    gm_narrow.get_daily_bars.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_narrow)

    raw_939 = {"2026-11-06": 2.60}
    disk_empty = Mock()
    disk_empty.get_static.return_value = None
    disk_empty.get_static_token.return_value = "0:0:0"
    disk_empty.get_daily_bars_partial.side_effect = (
        lambda sym, sd, ed, adj="": _raw_df(raw_939, sd, ed)
        if adj == ""
        else pd.DataFrame()
    )
    disk_empty.get_daily_bars_cached_range.side_effect = (
        lambda sym, adj="": ("2026-11-06", "2026-11-06") if adj == "" else None
    )

    cache_a2 = _ProviderCache()
    cache_a2._disk = disk_empty
    bars_a2 = module.BarsProvider(cache_a2)
    monkeypatch.setattr(
        bars_a2,
        "_call_with_retry",
        lambda fn, **kw: (_ for _ in ()).throw(TimeoutError("sina timeout")),
    )
    monkeypatch.setattr(
        bars_a2,
        "_fetch_daily_bars_sina",
        lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
    )
    facade_a2 = _StubFacade(in_memory_db)
    facade_a2.provider.bars = bars_a2
    orders_a2 = OrderPlacementService(facade_a2)

    pc_a2 = orders_a2.get_prev_close("600939", "2026-11-09")
    assert pc_a2 == 2.60
    assert (
        orders_a2.get_sell_fallback_price(sess.id, "600939", None, "2026-11-09")
        == 2.60
    )
    rej_a2 = orders_a2.place_buy_order(
        session=sess,
        symbol="600939",
        quantity=100,
        price=2.90,
        prev_close=pc_a2,
        trade_date="2026-11-09",
        trigger_code="r5_a2_limit",
    )
    assert rej_a2.order_status == "price_rejected"
    # 宽窗自身仍如实标 DEGRADED/coverage_complete=False 且不得写入静态日历键
    wider = bars_a2.get_trade_calendar("2026-11-05", "2026-11-09")
    assert wider.status == ProviderStatus.DEGRADED
    assert wider.query_info["coverage_complete"] is False
    assert disk_empty.put_static.call_count == 0
    assert disk_empty.merge_static.call_count == 0

    # A2 负例：GM 仅返回 [11-09]（缺周五），不得猜测周五
    gm_only_mon = Mock()
    gm_only_mon.get_trade_calendar.return_value = ProviderResult(
        ProviderStatus.OK, ["2026-11-09"], {"source": "gm_provider"}
    )
    gm_only_mon.get_daily_bars.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_only_mon)
    cache_a2_neg = _ProviderCache()
    cache_a2_neg._disk = disk_empty
    bars_a2_neg = module.BarsProvider(cache_a2_neg)
    monkeypatch.setattr(
        bars_a2_neg,
        "_call_with_retry",
        lambda fn, **kw: (_ for _ in ()).throw(TimeoutError("sina timeout")),
    )
    monkeypatch.setattr(
        bars_a2_neg,
        "_fetch_daily_bars_sina",
        lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
    )
    facade_neg = _StubFacade(in_memory_db)
    facade_neg.provider.bars = bars_a2_neg
    orders_neg = OrderPlacementService(facade_neg)
    assert orders_neg.get_prev_close("600939", "2026-11-09") is None


def test_r6_raw_price_rev_inflight_cal_birth_token_and_gm_overrides_stale_static(
    in_memory_db, make_session, monkeypatch
):
    """R6 A1/A2/A3：仅未复权价更新即失效热订单缓存；日历合并使用提交时真实版本令牌；GM 正面证据不被缺日静态日历压掉。"""
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.paper_trading_orders import OrderPlacementService

    sess = make_session()

    def _raw_df(d: str, p: float) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "date": d,
                    "__bt_date_key": d,
                    "open": p,
                    "high": p,
                    "low": p,
                    "close": p,
                    "volume": 15000.0,
                    "amount": 15000.0 * p,
                    "turnover_rate": 0.012,
                }
            ]
        )

    # A1: 日历完全不变，仅同伴把 600959 周五未复权价由 2.65 修订为 2.60；热进程下次业务调用立即改用 2.60 并拒 2.90
    raw_store: dict[str, pd.DataFrame] = {}
    raw_rev = {"n": 0}
    static_cal = {
        "trade_calendar_SSE": [
            "2026-11-05",
            "2026-11-06",
            "2026-11-09",
            "2026-11-10",
        ]
    }
    static_rev = {"n": 1}
    last_static_tok: dict[str, str] = {}

    class _FullVersionedDisk:
        def get_static_token(self, key):
            v = static_cal.get(key)
            return f"{static_rev['n']}:{int(v is not None)}:{len(v or [])}"

        def get_static_with_token(self, key, ttl_seconds):
            v = static_cal.get(key)
            return (list(v) if v is not None else None), self.get_static_token(key)

        def get_static(self, key, ttl_seconds):
            v, _ = self.get_static_with_token(key, ttl_seconds)
            return v

        def put_static(self, key, data, ttl_seconds=None):
            static_cal[key] = list(data)
            static_rev["n"] += 1

        def merge_static(self, key, ttl_seconds, merge_fn, write_ttl_seconds=None):
            cur = static_cal.get(key)
            merged, should_write = merge_fn(list(cur) if cur is not None else None)
            if should_write:
                static_cal[key] = list(merged)
                static_rev["n"] += 1
            last_static_tok[key] = self.get_static_token(key)
            return merged, should_write

        def consume_last_static_merge_token(self, key):
            return last_static_tok.pop(key, None)

        def get_daily_bars_token(self, sym, adj=""):
            df = raw_store.get(f"{sym}:{adj}")
            return f"{raw_rev['n']}:{int(df is not None)}:{len(df) if df is not None else 0}"

        def get_daily_bars_partial_with_token(self, sym, sd, ed, adj=""):
            tok = self.get_daily_bars_token(sym, adj)
            df = raw_store.get(f"{sym}:{adj}")
            if df is None or df.empty:
                return None, tok
            sub = df[(df["date"] >= sd) & (df["date"] <= ed)].reset_index(drop=True)
            return (sub if not sub.empty else None), tok

        def get_daily_bars_partial(self, sym, sd, ed, adj=""):
            df, _ = self.get_daily_bars_partial_with_token(sym, sd, ed, adj)
            return df

        def get_daily_bars_cached_range(self, sym, adj=""):
            df = raw_store.get(f"{sym}:{adj}")
            if df is None or df.empty:
                return None
            return str(df["date"].min()), str(df["date"].max())

        def put_daily_bars(self, sym, adj, df):
            k = f"{sym}:{adj}"
            cur = raw_store.get(k)
            if cur is not None and not cur.empty:
                raw_store[k] = (
                    pd.concat([cur, df], ignore_index=True)
                    .drop_duplicates(subset=["date"], keep="last")
                    .sort_values("date")
                    .reset_index(drop=True)
                )
            else:
                raw_store[k] = df.copy()
            raw_rev["n"] += 1

    disk = _FullVersionedDisk()
    disk.put_daily_bars("600959", "", _raw_df("2026-11-06", 2.65))
    gm_down = Mock()
    gm_down.get_trade_calendar.return_value = ProviderResult(
        ProviderStatus.ERROR, error_message="gm_down"
    )
    gm_down.get_daily_bars.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    sdb_down = Mock()
    sdb_down.get_daily_bars.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_down)
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: sdb_down)

    cache1 = _ProviderCache()
    cache1._disk = disk
    bars1 = module.BarsProvider(cache1)
    monkeypatch.setattr(
        bars1,
        "_fetch_daily_bars_sina",
        lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
    )
    f1 = _StubFacade(in_memory_db)
    f1.provider.bars = bars1
    orders1 = OrderPlacementService(f1)

    assert orders1.get_prev_close("600959", "2026-11-09") == 2.65
    assert orders1.get_close_price("600959", "2026-11-06") == 2.65
    # 同伴更新周五未复权价为 2.60，日历 token 全程不变
    cal_tok_before = disk.get_static_token("trade_calendar_SSE")
    disk.put_daily_bars("600959", "", _raw_df("2026-11-06", 2.60))
    assert disk.get_static_token("trade_calendar_SSE") == cal_tok_before
    pc_new = orders1.get_prev_close("600959", "2026-11-09")
    assert pc_new == 2.60
    assert orders1.get_close_price("600959", "2026-11-06") == 2.60
    assert orders1.get_sell_fallback_price(sess.id, "600959", None, "2026-11-09") == 2.60
    rej1 = orders1.place_buy_order(
        session=sess,
        symbol="600959",
        quantity=100,
        price=2.90,
        prev_close=pc_new,
        trade_date="2026-11-09",
        trigger_code="r6_a1_raw_rev",
    )
    assert rej1.order_status == "price_rejected"

    # A2: merge_static 刚提交旧日历 [05,09] 后、返回给内存前同伴提交了含 06 的新日历；
    # 旧结果必须贴上它自己的提交版本，紧接的新查询立刻失效并取到 2.60
    static_cal.clear()
    static_rev["n"] = 0
    disk.put_daily_bars(
        "600951",
        "",
        pd.concat([_raw_df("2026-11-05", 2.65), _raw_df("2026-11-06", 2.60)]),
    )
    cache2 = _ProviderCache()
    cache2._disk = disk
    bars2 = module.BarsProvider(cache2)
    monkeypatch.setattr(
        bars2,
        "_fetch_daily_bars_sina",
        lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
    )
    orig_merge = disk.merge_static

    def _merge_then_peer_revises(*args, **kw):
        data, wrote = orig_merge(*args, **kw)
        if wrote:
            # 模拟同伴在 A 返回内存前发布含 11-06 的更正
            disk.put_static(
                "trade_calendar_SSE",
                ["2026-11-05", "2026-11-06", "2026-11-09", "2026-11-10"],
            )
        return data, wrote

    monkeypatch.setattr(disk, "merge_static", _merge_then_peer_revises)
    monkeypatch.setattr(
        bars2,
        "_call_with_retry",
        lambda fn, **kw: pd.DataFrame({"trade_date": ["2026-11-05", "2026-11-09"]}),
    )
    r_init = bars2.get_trade_calendar("2026-11-05", "2026-11-09")
    assert r_init.data == ["2026-11-05", "2026-11-09"]
    f2 = _StubFacade(in_memory_db)
    f2.provider.bars = bars2
    orders2 = OrderPlacementService(f2)
    pc2 = orders2.get_prev_close("600951", "2026-11-09")
    assert pc2 == 2.60
    rej2 = orders2.place_buy_order(
        session=sess,
        symbol="600951",
        quantity=100,
        price=2.90,
        prev_close=pc2,
        trade_date="2026-11-09",
        trigger_code="r6_a2_birth_tok",
    )
    assert rej2.order_status == "price_rejected"

    # A3: 静态日历覆盖 [02..10] 但漏 11-06，主源 GM 返回 [11-06, 11-09] 证实 06 是交易日；
    # 宽窗静态日历被证伪不得压过 GM 正面证据，600958 必须取周五 2.60 并拒 2.90
    static_cal["trade_calendar_SSE"] = [
        "2026-11-02",
        "2026-11-05",
        "2026-11-09",
        "2026-11-10",
    ]
    static_rev["n"] += 1
    disk.put_daily_bars(
        "600958",
        "",
        pd.concat([_raw_df("2026-11-05", 2.65), _raw_df("2026-11-06", 2.60)]),
    )
    gm_narrow = Mock()
    gm_narrow.get_trade_calendar.return_value = ProviderResult(
        ProviderStatus.OK,
        ["2026-11-06", "2026-11-09"],
        {"source": "gm_provider"},
    )
    gm_narrow.get_daily_bars.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_narrow)
    cache3 = _ProviderCache()
    cache3._disk = disk
    bars3 = module.BarsProvider(cache3)
    monkeypatch.setattr(
        bars3,
        "_call_with_retry",
        lambda fn, **kw: (_ for _ in ()).throw(TimeoutError("sina down")),
    )
    monkeypatch.setattr(
        bars3,
        "_fetch_daily_bars_sina",
        lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
    )
    f3 = _StubFacade(in_memory_db)
    f3.provider.bars = bars3
    orders3 = OrderPlacementService(f3)
    pc3 = orders3.get_prev_close("600958", "2026-11-09")
    assert pc3 == 2.60
    assert orders3.get_sell_fallback_price(sess.id, "600958", None, "2026-11-09") == 2.60
    rej3 = orders3.place_buy_order(
        session=sess,
        symbol="600958",
        quantity=100,
        price=2.90,
        prev_close=pc3,
        trade_date="2026-11-09",
        trigger_code="r6_a3_mixed",
    )
    assert rej3.order_status == "price_rejected"


def test_r7_primary_gm_positive_dates_constrain_fresh_sina_and_hot_wide_cache(
    monkeypatch, in_memory_db, make_session
):
    """R7 A1/A2：主源 GM 正面交易日证据必须同时约束新刷新次源（新浪）与本进程已缓存宽窗/相邻对。"""
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.paper_trading_orders import OrderPlacementService

    sess = make_session()

    def _raw_df(d: str, close: float) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "date": d,
                    "open": close,
                    "high": round(close + 0.08, 2),
                    "low": round(close - 0.10, 2),
                    "close": close,
                    "volume": 15000,
                    "amount": 15000.0 * close,
                    "turnover_rate": 0.012,
                }
            ]
        )

    store: dict[tuple[str, str], pd.DataFrame] = {}
    revs: dict[tuple[str, str], int] = {}
    static_cal: dict[str, list[str]] = {
        "trade_calendar_SSE": [
            "2026-11-02",
            "2026-11-03",
            "2026-11-04",
            "2026-11-05",
            "2026-11-09",
            "2026-11-10",
        ]
    }
    static_rev = {"n": 3}

    class _FakeDisk:
        def get_static(self, key, ttl_seconds=604800):
            return list(static_cal[key]) if key in static_cal else None

        def get_static_token(self, key):
            return f"{static_rev['n']}:1:126"

        def get_static_with_token(self, key, ttl_seconds=604800):
            return self.get_static(key, ttl_seconds), self.get_static_token(key)

        def merge_static(self, key, ttl_seconds, merge_fn):
            merged, write = merge_fn(self.get_static(key, ttl_seconds))
            if write:
                static_cal[key] = list(merged)
                static_rev["n"] += 1
            self._last_tok = (key, self.get_static_token(key))
            return merged, write

        def consume_last_static_merge_token(self, key):
            last = getattr(self, "_last_tok", None)
            self._last_tok = None
            return last[1] if last and last[0] == key else None

        def get_daily_bars_partial(self, s, sd, ed, adj):
            df = store.get((s, adj))
            if df is None or df.empty:
                return pd.DataFrame()
            return df[(df["date"] >= sd) & (df["date"] <= ed)].copy()

        def get_daily_bars_partial_with_token(self, s, sd, ed, adj):
            return self.get_daily_bars_partial(s, sd, ed, adj), str(
                revs.get((s, adj), 0)
            )

        def get_daily_bars_token(self, s, adj):
            return str(revs.get((s, adj), 0))

        def put_daily_bars(self, s, adj, df):
            prev = store.get((s, adj), pd.DataFrame())
            merged = (
                pd.concat([prev, df], ignore_index=True)
                .drop_duplicates(subset=["date"], keep="last")
                .sort_values("date")
                .reset_index(drop=True)
            )
            store[(s, adj)] = merged
            revs[(s, adj)] = revs.get((s, adj), 0) + 1

    disk = _FakeDisk()
    disk.put_daily_bars(
        "600960",
        "",
        pd.concat([_raw_df("2026-11-05", 2.65), _raw_df("2026-11-06", 2.60)]),
    )
    disk.put_daily_bars(
        "600961",
        "",
        pd.concat([_raw_df("2026-11-05", 2.65), _raw_df("2026-11-06", 2.60)]),
    )

    # A1: 新浪刷新成功但依然漏 06 时，不得覆盖/采信新浪“完整”压掉 GM 正面证据 [06, 09]
    gm_narrow = Mock()
    gm_narrow.get_trade_calendar.return_value = ProviderResult(
        ProviderStatus.OK,
        ["2026-11-06", "2026-11-09"],
        {"source": "gm_provider"},
    )
    gm_narrow.get_daily_bars.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_narrow)
    monkeypatch.setattr(
        module,
        "_get_stockdb_provider",
        lambda: Mock(
            get_daily_bars=Mock(return_value=ProviderResult(ProviderStatus.MISSING_DATA)),
            get_daily_bars_hfq=Mock(
                return_value=ProviderResult(ProviderStatus.MISSING_DATA)
            ),
        ),
    )

    cache1 = _ProviderCache()
    cache1._disk = disk
    bars1 = module.BarsProvider(cache1)
    monkeypatch.setattr(
        bars1,
        "_fetch_daily_bars_sina",
        lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
    )
    sina_dates = {"v": ["2026-11-02", "2026-11-05", "2026-11-09", "2026-11-10"]}
    monkeypatch.setattr(
        bars1,
        "_call_with_retry",
        lambda fn, **kw: pd.DataFrame({"trade_date": sina_dates["v"]}),
    )

    narrow_1 = bars1.get_trade_calendar("2026-11-06", "2026-11-09")
    assert narrow_1.ok and narrow_1.data == ["2026-11-06", "2026-11-09"]
    wide_1 = bars1.get_trade_calendar("2026-11-05", "2026-11-09")
    assert wide_1.status == ProviderStatus.DEGRADED
    assert wide_1.query_info["coverage_complete"] is False
    assert wide_1.data == ["2026-11-06", "2026-11-09"]
    assert not bars1._has_verified_adjacent_pair("2026-11-05", "2026-11-09")
    assert bars1._has_verified_adjacent_pair("2026-11-06", "2026-11-09")

    f1 = _StubFacade(in_memory_db)
    f1.provider.bars = bars1
    orders1 = OrderPlacementService(f1)
    pc1 = orders1.get_prev_close("600960", "2026-11-09")
    assert pc1 == 2.60
    assert orders1.get_sell_fallback_price(sess.id, "600960", None, "2026-11-09") == 2.60
    rej1 = orders1.place_buy_order(
        session=sess,
        symbol="600960",
        quantity=100,
        price=2.90,
        prev_close=pc1,
        trade_date="2026-11-09",
        trigger_code="r7_a1_disagree",
    )
    assert rej1.order_status == "price_rejected"

    # 新浪恢复含 06 后宽窗恢复完整，仍得 2.60 并拒 2.90
    sina_dates["v"] = [
        "2026-11-05",
        "2026-11-06",
        "2026-11-09",
        "2026-11-10",
        "2026-11-11",
    ]
    bars1._cache.clear()
    wide_ok = bars1.get_trade_calendar("2026-11-05", "2026-11-09")
    assert wide_ok.ok and wide_ok.query_info["coverage_complete"] is True
    assert wide_ok.data == ["2026-11-05", "2026-11-06", "2026-11-09"]

    # A2: GM 暂无时热进程缓存宽窗 [05,09]；GM 恢复后热进程读到 [06,09]，静态版本不变，
    # 旧宽窗与伪邻接 (05,09) 必须即时失效，600961 取 2.60 并拒 2.90
    static_cal["trade_calendar_SSE"] = [
        "2026-11-02",
        "2026-11-03",
        "2026-11-04",
        "2026-11-05",
        "2026-11-09",
        "2026-11-10",
    ]
    static_rev["n"] = 3
    gm_state = {"dates": []}
    gm_dyn = Mock()
    gm_dyn.get_trade_calendar.side_effect = lambda sd, ed, ex="SSE": ProviderResult(
        ProviderStatus.OK if gm_state["dates"] else ProviderStatus.MISSING_DATA,
        [d for d in gm_state["dates"] if sd <= d <= ed] if gm_state["dates"] else None,
        {"source": "gm_provider"},
    )
    gm_dyn.get_daily_bars.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_dyn)

    cache2 = _ProviderCache()
    cache2._disk = disk
    bars2 = module.BarsProvider(cache2)
    monkeypatch.setattr(
        bars2,
        "_fetch_daily_bars_sina",
        lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
    )
    monkeypatch.setattr(
        bars2,
        "_call_with_retry",
        lambda fn, **kw: (_ for _ in ()).throw(TimeoutError("sina down")),
    )

    tok_before = disk.get_static_token("trade_calendar_SSE")
    init_wide = bars2.get_trade_calendar("2026-11-05", "2026-11-09")
    assert init_wide.ok and init_wide.data == ["2026-11-05", "2026-11-09"]
    assert bars2._has_verified_adjacent_pair("2026-11-05", "2026-11-09")

    # GM 恢复窄窗 [06, 09]，Redis 静态 token 全程不变
    gm_state["dates"] = ["2026-11-06", "2026-11-09"]
    narrow_2 = bars2.get_trade_calendar("2026-11-06", "2026-11-09")
    assert narrow_2.ok and narrow_2.data == ["2026-11-06", "2026-11-09"]
    assert disk.get_static_token("trade_calendar_SSE") == tok_before
    assert not bars2._has_verified_adjacent_pair("2026-11-05", "2026-11-09")
    assert bars2._has_verified_adjacent_pair("2026-11-06", "2026-11-09")

    wide_2 = bars2.get_trade_calendar("2026-11-05", "2026-11-09")
    assert wide_2.status == ProviderStatus.DEGRADED
    assert wide_2.query_info["coverage_complete"] is False
    assert wide_2.data == ["2026-11-06", "2026-11-09"]

    f2 = _StubFacade(in_memory_db)
    f2.provider.bars = bars2
    orders2 = OrderPlacementService(f2)
    pc2 = orders2.get_prev_close("600961", "2026-11-09")
    assert pc2 == 2.60
    assert orders2.get_sell_fallback_price(sess.id, "600961", None, "2026-11-09") == 2.60
    rej2 = orders2.place_buy_order(
        session=sess,
        symbol="600961",
        quantity=100,
        price=2.90,
        prev_close=pc2,
        trade_date="2026-11-09",
        trigger_code="r7_a2_hot_wide",
    )
    assert rej2.order_status == "price_rejected"


def test_r8_hot_order_closer_raw_candidate_scoped_gap_and_large_calendar_cost(
    monkeypatch, in_memory_db, make_session
):
    """R8 ①/②/③：热委托核对更近未复权候选；区间外缺日不破坏有效昨收；全量静态日历 O(log N) 线性性能。"""
    import time
    from datetime import date, timedelta
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.paper_trading_orders import OrderPlacementService

    sess = make_session()

    def _raw_df(d: str, close: float) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "date": d,
                    "open": close,
                    "high": round(close + 0.08, 2),
                    "low": round(close - 0.10, 2),
                    "close": close,
                    "volume": 15000,
                    "amount": 15000.0 * close,
                    "turnover_rate": 0.012,
                }
            ]
        )

    store: dict[tuple[str, str], pd.DataFrame] = {}
    revs: dict[tuple[str, str], int] = {}
    static_cal: dict[str, list[str]] = {
        "trade_calendar_SSE": [
            "2026-11-02",
            "2026-11-03",
            "2026-11-04",
            "2026-11-05",
            "2026-11-09",
            "2026-11-10",
        ]
    }
    static_rev = {"n": 1}

    class _FakeDisk:
        def get_static(self, key, ttl_seconds=604800):
            return list(static_cal[key]) if key in static_cal else None

        def get_static_token(self, key):
            return f"{static_rev['n']}:1:{len(static_cal.get(key, []))}"

        def get_static_with_token(self, key, ttl_seconds=604800):
            return self.get_static(key, ttl_seconds), self.get_static_token(key)

        def get_daily_bars_partial(self, s, sd, ed, adj):
            df = store.get((s, adj))
            if df is None or df.empty:
                return pd.DataFrame()
            return df[(df["date"] >= sd) & (df["date"] <= ed)].copy()

        def get_daily_bars_partial_with_token(self, s, sd, ed, adj):
            return self.get_daily_bars_partial(s, sd, ed, adj), str(
                revs.get((s, adj), 0)
            )

        def get_daily_bars_token(self, s, adj):
            return str(revs.get((s, adj), 0))

        def put_daily_bars(self, s, adj, df):
            prev = store.get((s, adj), pd.DataFrame())
            merged = (
                pd.concat([prev, df], ignore_index=True)
                .drop_duplicates(subset=["date"], keep="last")
                .sort_values("date")
                .reset_index(drop=True)
            )
            store[(s, adj)] = merged
            revs[(s, adj)] = revs.get((s, adj), 0) + 1

    disk = _FakeDisk()
    disk.put_daily_bars("600971", "", _raw_df("2026-11-05", 2.65))

    gm_state = {"dates": []}
    gm = Mock()
    gm.get_trade_calendar.side_effect = lambda sd, ed, ex="SSE": ProviderResult(
        ProviderStatus.OK if gm_state["dates"] else ProviderStatus.MISSING_DATA,
        [d for d in gm_state["dates"] if sd <= d <= ed] if gm_state["dates"] else None,
        {"source": "gm_provider"},
    )
    gm.get_daily_bars.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm)
    monkeypatch.setattr(
        module,
        "_get_stockdb_provider",
        lambda: Mock(
            get_daily_bars=Mock(return_value=ProviderResult(ProviderStatus.MISSING_DATA)),
            get_daily_bars_hfq=Mock(
                return_value=ProviderResult(ProviderStatus.MISSING_DATA)
            ),
        ),
    )

    # ① 热委托进程 A 先读到周四 2.65；同伴发布周五 2.60 且 GM 可证 [06, 09]，A 直接取昨收即改用 2.60
    cache1 = _ProviderCache()
    cache1._disk = disk
    bars1 = module.BarsProvider(cache1)
    monkeypatch.setattr(
        bars1,
        "_fetch_daily_bars_sina",
        lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
    )
    monkeypatch.setattr(
        bars1,
        "_call_with_retry",
        lambda fn, **kw: (_ for _ in ()).throw(TimeoutError("sina down")),
    )
    f1 = _StubFacade(in_memory_db)
    f1.provider.bars = bars1
    orders1 = OrderPlacementService(f1)
    assert orders1.get_prev_close("600971", "2026-11-09") == 2.65

    gm_state["dates"] = ["2026-11-06", "2026-11-09"]
    disk.put_daily_bars("600971", "", _raw_df("2026-11-06", 2.60))
    pc1 = orders1.get_prev_close("600971", "2026-11-09")
    assert pc1 == 2.60
    assert orders1.get_sell_fallback_price(sess.id, "600971", None, "2026-11-09") == 2.60
    rej1 = orders1.place_buy_order(
        session=sess,
        symbol="600971",
        quantity=100,
        price=2.90,
        prev_close=pc1,
        trade_date="2026-11-09",
        trigger_code="r8_1_hot_peer",
    )
    assert rej1.order_status == "price_rejected"

    # ② 区间外历史缺日 11-03 不得破坏 [06, 09] 有效昨收；但包含 11-03 的区间仍不可声明完整
    static_cal["trade_calendar_SSE"] = [
        "2026-11-02",
        "2026-11-04",
        "2026-11-05",
        "2026-11-06",
        "2026-11-09",
        "2026-11-10",
    ]
    static_rev["n"] += 1
    disk.put_daily_bars("600972", "", _raw_df("2026-11-06", 2.60))
    cache2 = _ProviderCache()
    cache2._disk = disk
    bars2 = module.BarsProvider(cache2)
    monkeypatch.setattr(
        bars2,
        "_fetch_daily_bars_sina",
        lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
    )
    monkeypatch.setattr(
        bars2,
        "_call_with_retry",
        lambda fn, **kw: (_ for _ in ()).throw(TimeoutError("sina down")),
    )
    gm_state["dates"] = ["2026-11-03"]
    assert bars2.get_trade_calendar("2026-11-03", "2026-11-03").ok
    gm_state["dates"] = []
    # 包含缺日 03 的区间必须标降级
    bad_span = bars2.get_trade_calendar("2026-11-02", "2026-11-04")
    assert bad_span.status == ProviderStatus.DEGRADED
    assert bad_span.query_info["coverage_complete"] is False
    # 区间外 [06, 09] 仍完整有效
    good_pair = bars2.get_trade_calendar("2026-11-06", "2026-11-09")
    assert good_pair.ok and good_pair.query_info["coverage_complete"] is True
    assert good_pair.data == ["2026-11-06", "2026-11-09"]
    f2 = _StubFacade(in_memory_db)
    f2.provider.bars = bars2
    orders2 = OrderPlacementService(f2)
    assert orders2.get_prev_close("600972", "2026-11-09") == 2.60
    assert orders2.get_sell_fallback_price(sess.id, "600972", None, "2026-11-09") == 2.60

    # ③ 8797 日全量静态日历三个不同窗口单次 CPU 均远低于 0.5 秒
    d0 = date(1990, 12, 19)
    large_dates: list[str] = []
    cur_d = d0
    while len(large_dates) < 8797:
        if cur_d.weekday() < 5:
            large_dates.append(cur_d.isoformat())
        cur_d += timedelta(days=1)
    static_cal["trade_calendar_SSE"] = large_dates
    static_rev["n"] += 1
    cache3 = _ProviderCache()
    cache3._disk = disk
    bars3 = module.BarsProvider(cache3)
    monkeypatch.setattr(
        bars3,
        "_call_with_retry",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must use disk_cache")),
    )
    gm_state["dates"] = []
    for sd, ed in [
        (large_dates[-10], large_dates[-5]),
        (large_dates[-8], large_dates[-5]),
        (large_dates[-5], large_dates[-5]),
    ]:
        t0 = time.process_time()
        r = bars3.get_trade_calendar(sd, ed)
        cpu = time.process_time() - t0
        assert r.ok and r.query_info["source"] == "disk_cache"
        assert r.data == [d for d in large_dates if sd <= d <= ed]
        assert cpu < 0.5, f"calendar cpu too high: {cpu:.4f}s"


def test_r9_shared_exchange_gm_prev_trade_date_cross_process_and_symbol_isolation(
    monkeypatch, in_memory_db, make_session
):
    """R9 P0：按交易所跨进程共享已证实的前一交易日；买/卖共用日期判定并按本股取未复权原价。"""
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.paper_trading_orders import OrderPlacementService

    sess = make_session()

    def _raw_df(d: str, close: float) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "date": d,
                    "open": close,
                    "high": round(close + 0.08, 2),
                    "low": round(close - 0.10, 2),
                    "close": close,
                    "volume": 15000,
                    "amount": close * 15000,
                    "turnover_rate": 0.012,
                }
            ]
        )

    store: dict[tuple[str, str], pd.DataFrame] = {
        ("600974", ""): _raw_df("2026-11-06", 2.60),
    }
    raw_revs: dict[tuple[str, str], int] = {("600974", ""): 1}
    static_cal: dict[str, list[str]] = {}
    static_rev = {"n": 0}
    gm_prev_store: dict[str, dict[str, str]] = {}
    gm_prev_rev: dict[str, int] = {}

    class _SharedRedisFake:
        def get_static(self, key, ttl_seconds=604800):
            return list(static_cal[key]) if key in static_cal else None

        def get_static_token(self, key):
            v = static_cal.get(key)
            return f"{static_rev['n']}:{int(v is not None)}:{len(v or [])}"

        def get_static_with_token(self, key, ttl_seconds=604800):
            return self.get_static(key, ttl_seconds), self.get_static_token(key)

        def get_verified_prev_trade_dates_token(self, exchange="SSE"):
            ex = str(exchange or "SSE").strip().upper() or "SSE"
            m = gm_prev_store.get(ex)
            rev = gm_prev_rev.get(ex, 0)
            return f"{rev}:{int(bool(m))}:{len(m or {})}"

        def get_verified_prev_trade_dates_with_token(
            self, exchange="SSE", ttl_seconds=604800
        ):
            ex = str(exchange or "SSE").strip().upper() or "SSE"
            return dict(gm_prev_store.get(ex) or {}), self.get_verified_prev_trade_dates_token(ex)

        def merge_verified_prev_trade_dates(
            self,
            exchange,
            prev_by_target,
            *,
            covered_dates=None,
            ttl_seconds=604800,
            max_entries=512,
        ):
            ex = str(exchange or "SSE").strip().upper() or "SSE"
            old = dict(gm_prev_store.get(ex) or {})
            merged = dict(old)
            if covered_dates and len(covered_dates) >= 2:
                cmin, cmax = min(covered_dates), max(covered_dates)
                cset = set(covered_dates)
                for t, p in list(merged.items()):
                    if (cmin <= t <= cmax and t not in cset) or (
                        t not in prev_by_target and any(p < d < t for d in cset)
                    ):
                        merged.pop(t, None)
            merged.update(prev_by_target)
            if len(merged) > max_entries:
                keep = set(sorted(merged)[-max_entries:])
                merged = {k: v for k, v in merged.items() if k in keep}
            if merged == old and ex in gm_prev_store:
                return merged, False
            gm_prev_store[ex] = merged
            gm_prev_rev[ex] = gm_prev_rev.get(ex, 0) + 1
            return merged, True

        def get_daily_bars_partial(self, s, sd, ed, adj):
            df = store.get((s, adj))
            if df is None or df.empty:
                return pd.DataFrame()
            return df[(df["date"] >= sd) & (df["date"] <= ed)].copy()

        def get_daily_bars_partial_with_token(self, s, sd, ed, adj):
            return self.get_daily_bars_partial(s, sd, ed, adj), str(
                raw_revs.get((s, adj), 0)
            )

        def get_daily_bars_token(self, s, adj):
            return str(raw_revs.get((s, adj), 0))

        def get_daily_bars_cached_range(self, s, adj):
            df = store.get((s, adj))
            if df is None or df.empty:
                return None
            return str(df["date"].min()), str(df["date"].max())

        def put_daily_bars(self, s, adj, df):
            cur = store.get((s, adj))
            merged = (
                pd.concat([cur, df], ignore_index=True)
                .drop_duplicates(subset=["date"], keep="last")
                .sort_values("date")
                .reset_index(drop=True)
                if cur is not None and not cur.empty
                else df.copy()
            )
            store[(s, adj)] = merged
            raw_revs[(s, adj)] = raw_revs.get((s, adj), 0) + 1

    disk = _SharedRedisFake()
    gm_state = {"dates": []}
    gm_mock = Mock()
    gm_mock.get_trade_calendar.side_effect = lambda sd, ed, ex="SSE": (
        ProviderResult(
            ProviderStatus.OK,
            [d for d in gm_state["dates"] if sd <= d <= ed],
            {"source": "gm_provider"},
        )
        if [d for d in gm_state["dates"] if sd <= d <= ed]
        else ProviderResult(ProviderStatus.MISSING_DATA)
    )
    gm_mock.get_daily_bars.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)
    stockdb_mock = Mock()
    stockdb_mock.get_daily_bars.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    stockdb_mock.get_daily_bars_hfq.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    stockdb_mock.get_daily_ohlcv_cross_section.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: stockdb_mock)

    def _sina_feed(fn, **kw):
        if fn is module.ak.tool_trade_date_hist_sina:
            raise TimeoutError("sina cal unavailable")
        sym6 = kw["symbol"][-6:]
        sd, ed = kw["start_date"], kw["end_date"]
        rows = [{"date": "2026-11-05", "close": 2.65}]
        if sym6 == "600971":
            rows.append({"date": "2026-11-06", "close": 2.60})
        elif sym6 == "600973":
            rows.append({"date": "2026-11-06", "close": 2.58})
        out = [
            _raw_df(r["date"], r["close"])
            for r in rows
            if sd <= r["date"].replace("-", "") <= ed
        ]
        return pd.concat(out, ignore_index=True) if out else pd.DataFrame()

    def _make_worker():
        c = _ProviderCache()
        c._disk = disk
        b = module.BarsProvider(c)
        monkeypatch.setattr(b, "_call_with_retry", _sina_feed)
        f = _StubFacade(in_memory_db)
        f.provider.bars = b
        return b, OrderPlacementService(f)

    # 0. 无任何日历证明前，单根 600974 裸行情不能拼凑昨收
    _, orders_unk = _make_worker()
    assert orders_unk.get_prev_close("600974", "2026-11-09") is None
    assert orders_unk.get_sell_fallback_price(sess.id, "600974", None, "2026-11-09") is None

    # 放入缺 11-06 的旧静态日历，预热两个独立热进程
    static_cal["trade_calendar_SSE"] = [
        "2026-11-02",
        "2026-11-03",
        "2026-11-04",
        "2026-11-05",
        "2026-11-09",
        "2026-11-10",
    ]
    static_rev["n"] = 1
    store[("600971", "")] = _raw_df("2026-11-05", 2.65)
    store[("600973", "")] = _raw_df("2026-11-05", 2.65)
    _, hot_drop = _make_worker()
    _, hot_no_bar = _make_worker()
    assert hot_drop.get_prev_close("600971", "2026-11-09") == 2.65
    assert hot_no_bar.get_prev_close("600973", "2026-11-09") == 2.65

    # 单日 GM 响应只记录该日开市事实，不得伪造或写入相邻映射
    bars_pub, orders_pub = _make_worker()
    gm_state["dates"] = ["2026-11-09"]
    assert bars_pub.get_trade_calendar("2026-11-09", "2026-11-09").ok
    assert not gm_prev_store.get("SSE")

    # 同伴从 GM 完整证实 [11-06, 11-09] 并发布 600971 周五 2.60（不改写 static:trade_calendar_SSE）
    static_before = list(static_cal["trade_calendar_SSE"])
    static_rev_before = static_rev["n"]
    gm_state["dates"] = ["2026-11-06", "2026-11-09"]
    proof = bars_pub.get_trade_calendar("2026-11-06", "2026-11-09")
    assert proof.ok and proof.query_info["coverage_complete"] is True
    assert gm_prev_store["SSE"] == {"2026-11-09": "2026-11-06"}
    rev_after_pair = gm_prev_rev["SSE"]
    assert rev_after_pair >= 1
    assert static_cal["trade_calendar_SSE"] == static_before
    assert static_rev["n"] == static_rev_before
    # 内容不变的重复发布不得递增版本
    bars_pub2, _ = _make_worker()
    assert bars_pub2.get_trade_calendar("2026-11-06", "2026-11-09").ok
    assert gm_prev_rev["SSE"] == rev_after_pair
    bars_pub.get_daily_bars("600971", "2026-11-06", "2026-11-06", adjust="", persist_to_db=False)

    # ① GM 随后变空：发布者、热读者、冷读者都直接消费共享相邻日 -> 600971=2.60，2.90 拒单
    gm_state["dates"] = []
    _, cold_drop = _make_worker()
    for tag, worker in [
        ("pub", orders_pub),
        ("hot_drop", hot_drop),
        ("cold_drop", cold_drop),
    ]:
        pc = worker.get_prev_close("600971", "2026-11-09")
        assert pc == 2.60, tag
        assert worker.get_sell_fallback_price(sess.id, "600971", None, "2026-11-09") == 2.60
        rej = worker.place_buy_order(
            session=sess,
            symbol="600971",
            quantity=100,
            price=2.90,
            prev_close=pc,
            trade_date="2026-11-09",
            trigger_code=f"r9_{tag}",
        )
        assert rej.order_status == "price_rejected"
        assert "涨停价 2.86（前收 2.60" in (rej.extra.get("rejection_reason") or "")

    # ② 另一只股票 600973 未预热周五价（Redis 仅有周四 2.65）：热/冷进程均用共享相邻日拉本股周五 2.58
    assert list(store[("600973", "")]["date"]) == ["2026-11-05"]
    pc_hot_73 = hot_no_bar.get_prev_close("600973", "2026-11-09")
    assert pc_hot_73 == 2.58
    rej_73 = hot_no_bar.place_buy_order(
        session=sess,
        symbol="600973",
        quantity=100,
        price=2.90,
        prev_close=pc_hot_73,
        trade_date="2026-11-09",
        trigger_code="r9_hot_no_bar",
    )
    assert rej_73.order_status == "price_rejected"
    assert "涨停价 2.84（前收 2.58" in (rej_73.extra.get("rejection_reason") or "")
    assert hot_no_bar.get_sell_fallback_price(sess.id, "600973", None, "2026-11-09") == 2.58

    # ③ 有日期证明但 600975 确实没有 11-06 收盘价：不得回落周四 2.65 或借用 600971 的 2.60
    _, cold_missing = _make_worker()
    assert cold_missing.get_prev_close("600975", "2026-11-09") is None
    assert cold_missing.get_sell_fallback_price(sess.id, "600975", None, "2026-11-09") is None


def test_r10_obs_seq_stale_guard_primary_removal_and_connected_chain_coverage(
    monkeypatch, in_memory_db, make_session
):
    """R10 A/B/C：观察序号阻断旧主源回包倒写（含同内容再确认）；真后发主源修订胜过旧次源+旧价；相连多段主源证明驱动缺日与覆盖。"""
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.data.redis_cache import MarketDataRedisCache
    from app.services.paper_trading_orders import OrderPlacementService

    sess = make_session()

    class _MiniRedisClient:
        def __init__(self):
            self.kv: dict[str, str] = {}

        def get(self, k):
            return self.kv.get(k)

        def set(self, name, value, ex=None):
            self.kv[name] = value
            return True

        def incr(self, k):
            v = int(self.kv.get(k, "0")) + 1
            self.kv[k] = str(v)
            return v

        def expire(self, k, ttl):
            return True

        def exists(self, k):
            return int(k in self.kv)

        def strlen(self, k):
            v = self.kv.get(k)
            return len(v.encode("utf-8")) if v is not None else 0

    redis_cache = MarketDataRedisCache.__new__(MarketDataRedisCache)
    redis_cache._client = _MiniRedisClient()
    redis_cache._ttl_static = 604800
    redis_cache._ttl_daily_bars = 86400
    redis_cache._op_local = module.threading.local()

    def _raw_df(d: str, close: float) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "date": d,
                    "open": close,
                    "high": round(close + 0.08, 2),
                    "low": round(close - 0.10, 2),
                    "close": close,
                    "volume": 15000,
                    "amount": close * 15000,
                    "turnover_rate": 0.012,
                }
            ]
        )

    store: dict[tuple[str, str], pd.DataFrame] = {
        ("600977", ""): pd.concat(
            [_raw_df("2026-11-05", 2.65), _raw_df("2026-11-06", 2.60)],
            ignore_index=True,
        ),
        ("600979", ""): pd.concat(
            [_raw_df("2026-11-05", 2.65), _raw_df("2026-11-06", 2.75)],
            ignore_index=True,
        ),
        ("600954", "hfq"): pd.concat(
            [_raw_df("2026-11-05", 11.10), _raw_df("2026-11-09", 11.40)],
            ignore_index=True,
        ),
    }
    raw_revs: dict[tuple[str, str], int] = {k: 1 for k in store}
    static_cal: dict[str, list[str]] = {
        "trade_calendar_SSE": [
            "2026-11-02",
            "2026-11-03",
            "2026-11-04",
            "2026-11-05",
            "2026-11-09",
            "2026-11-10",
        ]
    }
    static_rev = {"n": 1}

    class _DiskBridge:
        def get_static(self, key, ttl_seconds=604800):
            return list(static_cal[key]) if key in static_cal else None

        def get_static_token(self, key):
            v = static_cal.get(key)
            return f"{static_rev['n']}:{int(v is not None)}:{len(v or [])}"

        def get_static_with_token(self, key, ttl_seconds=604800):
            return self.get_static(key, ttl_seconds), self.get_static_token(key)

        def allocate_verified_prev_obs_seq(self, exchange="SSE"):
            return redis_cache.allocate_verified_prev_obs_seq(exchange)

        def consume_last_verified_prev_stale_rejected(self, exchange="SSE"):
            return redis_cache.consume_last_verified_prev_stale_rejected(exchange)

        def get_verified_prev_trade_dates_token(self, exchange="SSE"):
            return redis_cache.get_verified_prev_trade_dates_token(exchange)

        def get_verified_prev_trade_dates_with_token(
            self, exchange="SSE", ttl_seconds=604800
        ):
            return redis_cache.get_verified_prev_trade_dates_with_token(
                exchange, ttl_seconds=ttl_seconds
            )

        def merge_verified_prev_trade_dates(
            self,
            exchange,
            prev_by_target,
            *,
            covered_dates=None,
            obs_seq=None,
            ttl_seconds=604800,
            max_entries=512,
        ):
            return redis_cache.merge_verified_prev_trade_dates(
                exchange,
                prev_by_target,
                covered_dates=covered_dates,
                obs_seq=obs_seq,
                ttl_seconds=ttl_seconds,
                max_entries=max_entries,
            )

        def get_daily_bars_partial(self, s, sd, ed, adj):
            df = store.get((s, adj))
            if df is None or df.empty:
                return pd.DataFrame()
            return df[(df["date"] >= sd) & (df["date"] <= ed)].copy()

        def get_daily_bars_partial_with_token(self, s, sd, ed, adj):
            return self.get_daily_bars_partial(s, sd, ed, adj), str(
                raw_revs.get((s, adj), 0)
            )

        def get_daily_bars_token(self, s, adj):
            return str(raw_revs.get((s, adj), 0))

        def get_daily_bars_cached_range(self, s, adj):
            df = store.get((s, adj))
            if df is None or df.empty:
                return None
            return str(df["date"].min()), str(df["date"].max())

        def put_daily_bars(self, s, adj, df):
            cur = store.get((s, adj))
            merged = (
                pd.concat([cur, df], ignore_index=True)
                .drop_duplicates(subset=["date"], keep="last")
                .sort_values("date")
                .reset_index(drop=True)
                if cur is not None and not cur.empty
                else df.copy()
            )
            store[(s, adj)] = merged
            raw_revs[(s, adj)] = raw_revs.get((s, adj), 0) + 1

    disk = _DiskBridge()
    gm_state = {"dates": []}
    gm_mock = Mock()
    gm_mock.get_trade_calendar.side_effect = lambda sd, ed, ex="SSE": (
        ProviderResult(
            ProviderStatus.OK,
            [d for d in gm_state["dates"] if sd <= d <= ed],
            {"source": "gm_provider"},
        )
        if [d for d in gm_state["dates"] if sd <= d <= ed]
        else ProviderResult(ProviderStatus.MISSING_DATA)
    )
    gm_mock.get_daily_bars.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)
    stockdb_mock = Mock()
    stockdb_mock.get_daily_bars.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    stockdb_mock.get_daily_bars_hfq.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    stockdb_mock.get_daily_ohlcv_cross_section.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: stockdb_mock)

    def _make_worker():
        c = _ProviderCache()
        c._disk = disk
        b = module.BarsProvider(c)
        monkeypatch.setattr(
            b,
            "_call_with_retry",
            lambda fn, **kw: (_ for _ in ()).throw(TimeoutError("sina down"))
            if fn is module.ak.tool_trade_date_hist_sina
            else pd.DataFrame(),
        )
        f = _StubFacade(in_memory_db)
        f.provider.bars = b
        return b, OrderPlacementService(f)

    # A1: 旧回包（obs_seq=1, [05,09]）晚于新确认（obs_seq=2, [05,06,09]）到达时，不得倒写且不得返回旧完整日历
    bars_a, orders_a = _make_worker()
    bars_b, _ = _make_worker()
    interleaved = {"done": False}
    orig_gm_cal = gm_mock.get_trade_calendar.side_effect

    def _interleave_old_then_new(sd, ed, ex="SSE"):
        res = orig_gm_cal(sd, ed, ex)
        if not interleaved["done"]:
            interleaved["done"] = True
            gm_state["dates"] = ["2026-11-05", "2026-11-06", "2026-11-09"]
            r_new = bars_b.get_trade_calendar("2026-11-05", "2026-11-09")
            assert r_new.ok and r_new.data == ["2026-11-05", "2026-11-06", "2026-11-09"]
            gm_state["dates"] = []
        return res

    gm_state["dates"] = ["2026-11-05", "2026-11-09"]
    gm_mock.get_trade_calendar.side_effect = _interleave_old_then_new
    res_old = bars_a.get_trade_calendar("2026-11-05", "2026-11-09")
    gm_mock.get_trade_calendar.side_effect = orig_gm_cal
    assert res_old.data == ["2026-11-05", "2026-11-06", "2026-11-09"]
    pairs_now, tok_before = disk.get_verified_prev_trade_dates_with_token("SSE")
    assert pairs_now["2026-11-09"] == "2026-11-06"
    assert orders_a.get_prev_close("600977", "2026-11-09") == 2.60
    assert orders_a.get_sell_fallback_price(sess.id, "600977", None, "2026-11-09") == 2.60

    # A2: 同内容再确认不改业务 token，但仍推进确认序号，阻断更早发出的冲突回包倒写
    seq_old2 = disk.allocate_verified_prev_obs_seq("SSE")
    seq_confirm = disk.allocate_verified_prev_obs_seq("SSE")
    _, wrote_idemp = disk.merge_verified_prev_trade_dates(
        "SSE",
        {"2026-11-06": "2026-11-05", "2026-11-09": "2026-11-06"},
        covered_dates=["2026-11-05", "2026-11-06", "2026-11-09"],
        obs_seq=seq_confirm,
    )
    assert wrote_idemp is False
    _, tok_after_idemp = disk.get_verified_prev_trade_dates_with_token("SSE")
    assert tok_after_idemp == tok_before
    after_late, wrote_late = disk.merge_verified_prev_trade_dates(
        "SSE",
        {"2026-11-09": "2026-11-05"},
        covered_dates=["2026-11-05", "2026-11-09"],
        obs_seq=seq_old2,
    )
    assert wrote_late is False
    assert disk.consume_last_verified_prev_stale_rejected("SSE") is True
    assert after_late["2026-11-09"] == "2026-11-06"

    # C: 相连三日主源链在 GM 暂空且旧次源缺周五时，正确还原三日并点名缺周五；不相连区间不猜全
    gm_state["dates"] = []
    bars_c, _ = _make_worker()
    cal_c = bars_c.get_trade_calendar("2026-11-05", "2026-11-09")
    assert cal_c.ok and cal_c.query_info["coverage_complete"] is True
    assert cal_c.data == ["2026-11-05", "2026-11-06", "2026-11-09"]
    bars_res = bars_c.get_daily_bars(
        "600954", "2026-11-05", "2026-11-09", adjust="hfq", persist_to_db=False
    )
    assert bars_res.query_info["coverage_status"] == "known_missing_dates"
    assert bars_res.query_info["missing_trade_dates"] == ["2026-11-06"]
    # 超出证明端点不能由远端猜全
    assert (
        bars_c._resolve_exact_shared_gm_range(
            "2026-11-02", "2026-11-09", exchange="SSE", allow_chain=True
        )
        is None
    )

    # B: 真正后发的同源反向修订（删除周五，直连周四→周一）胜过旧次源静态日历与本股旧周五原价 2.75
    static_cal["trade_calendar_SSE"] = [
        "2026-11-05",
        "2026-11-06",
        "2026-11-09",
    ]
    static_rev["n"] += 1
    bars_rev, _ = _make_worker()
    gm_state["dates"] = ["2026-11-05", "2026-11-09"]
    r_rev = bars_rev.get_trade_calendar("2026-11-05", "2026-11-09")
    assert r_rev.ok and r_rev.data == ["2026-11-05", "2026-11-09"]
    pairs_rev, tok_rev1 = disk.get_verified_prev_trade_dates_with_token("SSE")
    assert pairs_rev == {"2026-11-09": "2026-11-05"}
    # 同内容再确认保持 token 不变
    bars_rev2, _ = _make_worker()
    assert bars_rev2.get_trade_calendar("2026-11-05", "2026-11-09").ok
    _, tok_rev2 = disk.get_verified_prev_trade_dates_with_token("SSE")
    assert tok_rev2 == tok_rev1
    gm_state["dates"] = []
    _, orders_rev = _make_worker()
    assert orders_rev.get_prev_close("600979", "2026-11-09") == 2.65
    assert (
        orders_rev.get_sell_fallback_price(sess.id, "600979", None, "2026-11-09")
        == 2.65
    )
    rej_rev = orders_rev.place_buy_order(
        session=sess,
        symbol="600979",
        quantity=100,
        price=2.95,
        prev_close=2.65,
        trade_date="2026-11-09",
        trigger_code="r10_reverse",
    )
    assert rej_rev.order_status == "price_rejected"
    assert "涨停价 2.92（前收 2.65" in (rej_rev.extra.get("rejection_reason") or "")


def test_r11_partial_overlap_post_commit_token_and_full_chain_precedence(
    monkeypatch, in_memory_db, make_session
):
    """R11 A/B/C：旧重叠包单边区间裁决防分叉且保无冲突扩展；提交后暂停不把旧值贴新版本；完整主源链胜过不矛盾残段。"""
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.data.redis_cache import MarketDataRedisCache
    from app.services.paper_trading_orders import OrderPlacementService

    sess = make_session()

    class _MiniRedisClient:
        def __init__(self):
            self.kv: dict[str, str] = {}

        def get(self, k):
            return self.kv.get(k)

        def set(self, name, value, ex=None):
            self.kv[name] = value
            return True

        def incr(self, k):
            v = int(self.kv.get(k, "0")) + 1
            self.kv[k] = str(v)
            return v

        def expire(self, k, ttl):
            return True

        def exists(self, k):
            return int(k in self.kv)

        def strlen(self, k):
            v = self.kv.get(k)
            return len(v.encode("utf-8")) if v is not None else 0

    def _make_redis_cache():
        rc = MarketDataRedisCache.__new__(MarketDataRedisCache)
        rc._client = _MiniRedisClient()
        rc._ttl_static = 604800
        rc._ttl_daily_bars = 86400
        rc._op_local = module.threading.local()
        return rc

    def _raw_df(d: str, close: float) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "date": d,
                    "open": close,
                    "high": round(close + 0.08, 2),
                    "low": round(close - 0.10, 2),
                    "close": close,
                    "volume": 15000,
                    "amount": close * 15000,
                    "turnover_rate": 0.012,
                }
            ]
        )

    def _build_env(redis_cache, store, static_cal):
        raw_revs = {k: 1 for k in store}
        static_rev = {"n": 1 if static_cal else 0}
        post_merge_hook = {"fn": None}
        sina_state = {"dates": None}

        class _DiskBridge:
            def get_static(self, key, ttl_seconds=604800):
                return list(static_cal[key]) if key in static_cal else None

            def get_static_token(self, key):
                v = static_cal.get(key)
                return f"{static_rev['n']}:{int(v is not None)}:{len(v or [])}"

            def get_static_with_token(self, key, ttl_seconds=604800):
                return self.get_static(key, ttl_seconds), self.get_static_token(key)

            def merge_static(
                self, key, ttl_seconds, merge_fn, write_ttl_seconds=None
            ):
                cur = list(static_cal[key]) if key in static_cal else None
                res, should_write = merge_fn(cur)
                if should_write:
                    static_cal[key] = list(res)
                    static_rev["n"] += 1
                return res, should_write

            def consume_last_static_merge_token(self, key):
                return self.get_static_token(key)

            def allocate_verified_prev_obs_seq(self, exchange="SSE"):
                return redis_cache.allocate_verified_prev_obs_seq(exchange)

            def consume_last_verified_prev_stale_rejected(self, exchange="SSE"):
                return redis_cache.consume_last_verified_prev_stale_rejected(exchange)

            def consume_last_verified_prev_merge_token(self, exchange="SSE"):
                return redis_cache.consume_last_verified_prev_merge_token(exchange)

            def get_verified_prev_trade_dates_token(self, exchange="SSE"):
                return redis_cache.get_verified_prev_trade_dates_token(exchange)

            def get_verified_prev_trade_dates_with_token(
                self, exchange="SSE", ttl_seconds=604800
            ):
                return redis_cache.get_verified_prev_trade_dates_with_token(
                    exchange, ttl_seconds=ttl_seconds
                )

            def merge_verified_prev_trade_dates(
                self,
                exchange,
                prev_by_target,
                *,
                covered_dates=None,
                obs_seq=None,
                ttl_seconds=604800,
                max_entries=512,
            ):
                out = redis_cache.merge_verified_prev_trade_dates(
                    exchange,
                    prev_by_target,
                    covered_dates=covered_dates,
                    obs_seq=obs_seq,
                    ttl_seconds=ttl_seconds,
                    max_entries=max_entries,
                )
                hook = post_merge_hook["fn"]
                if hook is not None:
                    post_merge_hook["fn"] = None
                    hook()
                return out

            def get_daily_bars_partial(self, s, sd, ed, adj):
                df = store.get((s, adj))
                if df is None or df.empty:
                    return pd.DataFrame()
                return df[(df["date"] >= sd) & (df["date"] <= ed)].copy()

            def get_daily_bars_partial_with_token(self, s, sd, ed, adj):
                return self.get_daily_bars_partial(s, sd, ed, adj), str(
                    raw_revs.get((s, adj), 0)
                )

            def get_daily_bars_token(self, s, adj):
                return str(raw_revs.get((s, adj), 0))

            def get_daily_bars_cached_range(self, s, adj):
                df = store.get((s, adj))
                if df is None or df.empty:
                    return None
                return str(df["date"].min()), str(df["date"].max())

            def put_daily_bars(self, s, adj, df):
                cur = store.get((s, adj))
                merged = (
                    pd.concat([cur, df], ignore_index=True)
                    .drop_duplicates(subset=["date"], keep="last")
                    .sort_values("date")
                    .reset_index(drop=True)
                    if cur is not None and not cur.empty
                    else df.copy()
                )
                store[(s, adj)] = merged
                raw_revs[(s, adj)] = raw_revs.get((s, adj), 0) + 1

        disk = _DiskBridge()
        gm_state = {"dates": []}
        gm_mock = Mock()
        gm_mock.get_trade_calendar.side_effect = lambda sd, ed, ex="SSE": (
            ProviderResult(
                ProviderStatus.OK,
                [d for d in gm_state["dates"] if sd <= d <= ed],
                {"source": "gm_provider"},
            )
            if [d for d in gm_state["dates"] if sd <= d <= ed]
            else ProviderResult(ProviderStatus.MISSING_DATA)
        )
        gm_mock.get_daily_bars.return_value = ProviderResult(
            ProviderStatus.MISSING_DATA
        )
        monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)
        stockdb_mock = Mock()
        stockdb_mock.get_daily_bars.return_value = ProviderResult(
            ProviderStatus.MISSING_DATA
        )
        stockdb_mock.get_daily_bars_hfq.return_value = ProviderResult(
            ProviderStatus.MISSING_DATA
        )
        stockdb_mock.get_daily_ohlcv_cross_section.return_value = ProviderResult(
            ProviderStatus.MISSING_DATA
        )
        monkeypatch.setattr(module, "_get_stockdb_provider", lambda: stockdb_mock)

        def _make_worker():
            c = _ProviderCache()
            c._disk = disk
            b = module.BarsProvider(c)

            def _call_retry(fn, **kw):
                if fn is module.ak.tool_trade_date_hist_sina:
                    if sina_state["dates"] is None:
                        raise TimeoutError("sina down")
                    return pd.DataFrame({"trade_date": list(sina_state["dates"])})
                return pd.DataFrame()

            monkeypatch.setattr(b, "_call_with_retry", _call_retry)
            f = _StubFacade(in_memory_db)
            f.provider.bars = b
            return b, OrderPlacementService(f)

        return disk, gm_state, gm_mock, post_merge_hook, sina_state, _make_worker

    # A: 已有周五→周一(seq=1)；B 后发确认周四→周五(seq=3)；先发 A 收到[周三,周四,周一](seq=2)恢复后，
    # 必须保留无冲突的周三→周四、拒绝跨周五的周四→周一，不产生分叉，热/冷读者与 A 均按 2.60 拒 2.90。
    rc_a = _make_redis_cache()
    store_a = {
        ("600977", ""): pd.concat(
            [_raw_df("2026-11-05", 2.65), _raw_df("2026-11-06", 2.60)],
            ignore_index=True,
        ),
    }
    disk_a, gm_a, gm_mock_a, _, _, mk_a = _build_env(rc_a, store_a, {})
    seed_seq = disk_a.allocate_verified_prev_obs_seq("SSE")
    disk_a.merge_verified_prev_trade_dates(
        "SSE",
        {"2026-11-09": "2026-11-06"},
        covered_dates=["2026-11-06", "2026-11-09"],
        obs_seq=seed_seq,
    )
    bars_a1, orders_a1 = mk_a()
    bars_a2, orders_a2 = mk_a()
    paused_a = {"done": False}
    orig_gm_a = gm_mock_a.get_trade_calendar.side_effect

    def _interleave_a(sd, ed, ex="SSE"):
        res = orig_gm_a(sd, ed, ex)
        if not paused_a["done"]:
            paused_a["done"] = True
            gm_a["dates"] = ["2026-11-05", "2026-11-06"]
            r_b = bars_a2.get_trade_calendar("2026-11-05", "2026-11-06")
            assert r_b.ok and r_b.data == ["2026-11-05", "2026-11-06"]
            gm_a["dates"] = []
        return res

    gm_a["dates"] = ["2026-11-04", "2026-11-05", "2026-11-09"]
    gm_mock_a.get_trade_calendar.side_effect = _interleave_a
    res_a = bars_a1.get_trade_calendar("2026-11-04", "2026-11-09")
    gm_mock_a.get_trade_calendar.side_effect = orig_gm_a
    assert res_a.ok and res_a.data == [
        "2026-11-04",
        "2026-11-05",
        "2026-11-06",
        "2026-11-09",
    ]
    pairs_a, _ = disk_a.get_verified_prev_trade_dates_with_token("SSE")
    assert pairs_a == {
        "2026-11-05": "2026-11-04",
        "2026-11-06": "2026-11-05",
        "2026-11-09": "2026-11-06",
    }
    for ord_svc in (orders_a1, orders_a2):
        assert ord_svc.get_prev_close("600977", "2026-11-09") == 2.60
        assert (
            ord_svc.get_sell_fallback_price(sess.id, "600977", None, "2026-11-09")
            == 2.60
        )
        rej = ord_svc.place_buy_order(
            session=sess,
            symbol="600977",
            quantity=100,
            price=2.90,
            prev_close=2.60,
            trade_date="2026-11-09",
            trigger_code="r11_overlap",
        )
        assert rej.order_status == "price_rejected"
        assert "涨停价 2.86（前收 2.60" in (rej.extra.get("rejection_reason") or "")

    # B: A 已将周四→周一提交到 Redis，仅在返回本地前暂停；B 随后提交周四→周五→周一。
    # A 恢复后不得把旧值贴上 B 的新版本，下一次正常查询与 600981 日线立即采用 B 的三日并点名缺周五。
    rc_b = _make_redis_cache()
    store_b = {
        ("600981", "hfq"): pd.concat(
            [_raw_df("2026-11-05", 11.10), _raw_df("2026-11-09", 11.40)],
            ignore_index=True,
        ),
    }
    _, gm_b, _, hook_b, _, mk_b = _build_env(rc_b, store_b, {})
    bars_b1, _ = mk_b()
    bars_b2, _ = mk_b()

    def _peer_commit_while_a_paused():
        peer_out: list[list[str] | None] = []

        def _run_peer():
            gm_b["dates"] = ["2026-11-05", "2026-11-06", "2026-11-09"]
            r_peer = bars_b2.get_trade_calendar("2026-11-05", "2026-11-09")
            peer_out.append(list(r_peer.data) if r_peer.ok and r_peer.data else None)
            gm_b["dates"] = []

        peer_thread = module.threading.Thread(target=_run_peer)
        peer_thread.start()
        peer_thread.join()
        assert peer_out == [["2026-11-05", "2026-11-06", "2026-11-09"]]

    hook_b["fn"] = _peer_commit_while_a_paused
    gm_b["dates"] = ["2026-11-05", "2026-11-09"]
    first_b = bars_b1.get_trade_calendar("2026-11-05", "2026-11-09")
    assert first_b.ok and first_b.data == ["2026-11-05", "2026-11-09"]
    gm_b["dates"] = []
    second_b = bars_b1.get_trade_calendar("2026-11-05", "2026-11-09")
    assert second_b.ok and second_b.query_info["coverage_complete"] is True
    assert second_b.data == ["2026-11-05", "2026-11-06", "2026-11-09"]
    bars_600981 = bars_b1.get_daily_bars(
        "600981", "2026-11-05", "2026-11-09", adjust="hfq", persist_to_db=False
    )
    assert bars_600981.query_info["coverage_status"] == "known_missing_dates"
    assert bars_600981.query_info["missing_trade_dates"] == ["2026-11-06"]

    # C: Redis 已有完整主源三日链（05→06→09），非矛盾残缺实时 GM、静态前缀或新鲜次源前缀均不得压过完整主源链；
    # 但若实时 GM 返回与共享链矛盾的新交易日，则不得沿用被推翻的共享链。
    rc_c = _make_redis_cache()
    store_c = {
        (sym, "hfq"): pd.concat(
            [_raw_df("2026-11-05", 11.10), _raw_df("2026-11-09", 11.40)],
            ignore_index=True,
        )
        for sym in ("600982", "600983", "600984")
    }
    static_c: dict[str, list[str]] = {}
    disk_c, gm_c, _, _, sina_c, mk_c = _build_env(rc_c, store_c, static_c)
    seq_c = disk_c.allocate_verified_prev_obs_seq("SSE")
    disk_c.merge_verified_prev_trade_dates(
        "SSE",
        {"2026-11-06": "2026-11-05", "2026-11-09": "2026-11-06"},
        covered_dates=["2026-11-05", "2026-11-06", "2026-11-09"],
        obs_seq=seq_c,
    )

    # C1: 仅残缺实时 GM 后缀 [06, 09]
    gm_c["dates"] = ["2026-11-06", "2026-11-09"]
    sina_c["dates"] = None
    bars_c1, _ = mk_c()
    res_c1 = bars_c1.get_daily_bars(
        "600983", "2026-11-05", "2026-11-09", adjust="hfq", persist_to_db=False
    )
    assert res_c1.query_info["coverage_status"] == "known_missing_dates"
    assert res_c1.query_info["missing_trade_dates"] == ["2026-11-06"]

    # C2: 仅静态次源前缀 [02..06]
    gm_c["dates"] = []
    static_c["trade_calendar_SSE"] = [
        "2026-11-02",
        "2026-11-03",
        "2026-11-04",
        "2026-11-05",
        "2026-11-06",
    ]
    bars_c2, _ = mk_c()
    res_c2 = bars_c2.get_daily_bars(
        "600982", "2026-11-05", "2026-11-09", adjust="hfq", persist_to_db=False
    )
    assert res_c2.query_info["coverage_status"] == "known_missing_dates"
    assert res_c2.query_info["missing_trade_dates"] == ["2026-11-06"]

    # C3: 仅新鲜次源前缀 [02..06]
    static_c.clear()
    gm_c["dates"] = []
    sina_c["dates"] = [
        "2026-11-02",
        "2026-11-03",
        "2026-11-04",
        "2026-11-05",
        "2026-11-06",
    ]
    bars_c3, _ = mk_c()
    res_c3 = bars_c3.get_daily_bars(
        "600984", "2026-11-05", "2026-11-09", adjust="hfq", persist_to_db=False
    )
    assert res_c3.query_info["coverage_status"] == "known_missing_dates"
    assert res_c3.query_info["missing_trade_dates"] == ["2026-11-06"]
    assert static_c["trade_calendar_SSE"] == [
        "2026-11-02",
        "2026-11-03",
        "2026-11-04",
        "2026-11-05",
        "2026-11-06",
    ]

    # C4: 实时 GM 返回与共享链矛盾的区间内多余交易日 [07] 时，不得把旧链标为完整
    static_c.clear()
    sina_c["dates"] = None
    gm_c["dates"] = ["2026-11-07"]
    bars_c4, _ = mk_c()
    cal_c4 = bars_c4.get_trade_calendar("2026-11-05", "2026-11-09")
    assert cal_c4.query_info["coverage_complete"] is False


def test_r12_unified_primary_singleton_and_partial_slice_arbitration(
    monkeypatch, in_memory_db, make_session
):
    """R12 A/B：单日、宽窗残段与完整区间走同一观察序号发布与裁决，防越界买单、防休市误写、保新开市跨进程可见。"""
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.data.redis_cache import MarketDataRedisCache
    from app.services.paper_trading_orders import OrderPlacementService

    sess = make_session()

    class _MiniRedisClient:
        def __init__(self):
            self.kv: dict[str, str] = {}

        def get(self, k):
            return self.kv.get(k)

        def set(self, name, value, ex=None):
            self.kv[name] = value
            return True

        def incr(self, k):
            v = int(self.kv.get(k, "0")) + 1
            self.kv[k] = str(v)
            return v

        def expire(self, k, ttl):
            return True

        def exists(self, k):
            return int(k in self.kv)

        def strlen(self, k):
            v = self.kv.get(k)
            return len(v.encode("utf-8")) if v is not None else 0

    def _make_redis_cache():
        rc = MarketDataRedisCache.__new__(MarketDataRedisCache)
        rc._client = _MiniRedisClient()
        rc._ttl_static = 604800
        rc._ttl_daily_bars = 86400
        rc._op_local = module.threading.local()
        return rc

    def _raw_df(d: str, close: float, volume: int = 15000) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "date": d,
                    "open": close,
                    "high": round(close + 0.08, 2),
                    "low": round(close - 0.10, 2),
                    "close": close,
                    "volume": volume,
                    "amount": close * volume,
                    "turnover_rate": 0.012,
                }
            ]
        )

    def _build_env(redis_cache, store):
        raw_revs = {k: 1 for k in store}

        class _DiskBridge:
            def get_static(self, key, ttl_seconds=604800):
                return None

            def get_static_token(self, key):
                return "0:0:0"

            def get_static_with_token(self, key, ttl_seconds=604800):
                return None, "0:0:0"

            def allocate_verified_prev_obs_seq(self, exchange="SSE"):
                return redis_cache.allocate_verified_prev_obs_seq(exchange)

            def consume_last_verified_prev_stale_rejected(self, exchange="SSE"):
                return redis_cache.consume_last_verified_prev_stale_rejected(exchange)

            def consume_last_verified_prev_merge_token(self, exchange="SSE"):
                return redis_cache.consume_last_verified_prev_merge_token(exchange)

            def get_verified_prev_trade_dates_token(self, exchange="SSE"):
                return redis_cache.get_verified_prev_trade_dates_token(exchange)

            def get_verified_gm_calendar_state_with_token(
                self, exchange="SSE", ttl_seconds=604800
            ):
                return redis_cache.get_verified_gm_calendar_state_with_token(
                    exchange, ttl_seconds=ttl_seconds
                )

            def get_verified_prev_trade_dates_with_token(
                self, exchange="SSE", ttl_seconds=604800
            ):
                return redis_cache.get_verified_prev_trade_dates_with_token(
                    exchange, ttl_seconds=ttl_seconds
                )

            def merge_verified_prev_trade_dates(
                self,
                exchange,
                prev_by_target,
                *,
                covered_dates=None,
                obs_seq=None,
                ttl_seconds=604800,
                max_entries=512,
            ):
                return redis_cache.merge_verified_prev_trade_dates(
                    exchange,
                    prev_by_target,
                    covered_dates=covered_dates,
                    obs_seq=obs_seq,
                    ttl_seconds=ttl_seconds,
                    max_entries=max_entries,
                )

            def get_daily_bars_partial(self, s, sd, ed, adj):
                df = store.get((s, adj))
                if df is None or df.empty:
                    return pd.DataFrame()
                return df[(df["date"] >= sd) & (df["date"] <= ed)].copy()

            def get_daily_bars_partial_with_token(self, s, sd, ed, adj):
                return self.get_daily_bars_partial(s, sd, ed, adj), str(
                    raw_revs.get((s, adj), 0)
                )

            def get_daily_bars_token(self, s, adj):
                return str(raw_revs.get((s, adj), 0))

            def get_daily_bars_cached_range(self, s, adj):
                df = store.get((s, adj))
                if df is None or df.empty:
                    return None
                return str(df["date"].min()), str(df["date"].max())

            def put_daily_bars(self, s, adj, df):
                cur = store.get((s, adj))
                merged = (
                    pd.concat([cur, df], ignore_index=True)
                    .drop_duplicates(subset=["date"], keep="last")
                    .sort_values("date")
                    .reset_index(drop=True)
                    if cur is not None and not cur.empty
                    else df.copy()
                )
                store[(s, adj)] = merged
                raw_revs[(s, adj)] = raw_revs.get((s, adj), 0) + 1

        disk = _DiskBridge()
        gm_state = {"dates": []}
        gm_mock = Mock()
        gm_mock.get_trade_calendar.side_effect = lambda sd, ed, ex="SSE": (
            ProviderResult(
                ProviderStatus.OK,
                [d for d in gm_state["dates"] if sd <= d <= ed],
                {"source": "gm_provider"},
            )
            if [d for d in gm_state["dates"] if sd <= d <= ed]
            else ProviderResult(ProviderStatus.MISSING_DATA)
        )
        gm_mock.get_daily_bars.return_value = ProviderResult(
            ProviderStatus.MISSING_DATA
        )
        monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)
        stockdb_mock = Mock()
        stockdb_mock.get_daily_bars.return_value = ProviderResult(
            ProviderStatus.MISSING_DATA
        )
        stockdb_mock.get_daily_bars_hfq.return_value = ProviderResult(
            ProviderStatus.MISSING_DATA
        )
        stockdb_mock.get_daily_ohlcv_cross_section.return_value = ProviderResult(
            ProviderStatus.MISSING_DATA
        )
        monkeypatch.setattr(module, "_get_stockdb_provider", lambda: stockdb_mock)

        price_calls: list[str] = []

        def _make_worker():
            c = _ProviderCache()
            c._disk = disk
            b = module.BarsProvider(c)

            def _call_retry(fn, **kw):
                if fn is module.ak.tool_trade_date_hist_sina:
                    raise TimeoutError("sina down")
                price_calls.append(str(kw.get("symbol") or ""))
                return _raw_df("2026-11-06", 7.25, 12300)

            monkeypatch.setattr(b, "_call_with_retry", _call_retry)
            f = _StubFacade(in_memory_db)
            f.provider.bars = b
            return b, OrderPlacementService(f)

        return disk, gm_state, gm_mock, price_calls, _make_worker

    # A: 旧主源给 [05, 09] 后，后发主源在宽窗请求只返回后缀 [06, 09]（不覆盖宽窗左端）：
    # 宽窗仍如实报不完整，但 09→06 必须共享生效，发布者与离线同伴对 600977 均按 2.60 拒 2.90、卖兜底 2.60；
    # 随后真正后发完整修订 [05, 09] 切回 2.65。
    rc_a = _make_redis_cache()
    store_a = {
        ("600977", ""): pd.concat(
            [_raw_df("2026-11-05", 2.65), _raw_df("2026-11-06", 2.60)],
            ignore_index=True,
        ),
    }
    disk_a, gm_a, _, _, mk_a = _build_env(rc_a, store_a)
    bars_a0, _ = mk_a()
    gm_a["dates"] = ["2026-11-05", "2026-11-09"]
    assert bars_a0.get_trade_calendar("2026-11-05", "2026-11-09").ok

    bars_a1, orders_a1 = mk_a()
    gm_a["dates"] = ["2026-11-06", "2026-11-09"]
    wide_res = bars_a1.get_trade_calendar("2026-11-05", "2026-11-09")
    assert wide_res.query_info["coverage_complete"] is False
    assert wide_res.data == ["2026-11-06", "2026-11-09"]
    pairs_a, _ = disk_a.get_verified_prev_trade_dates_with_token("SSE")
    assert pairs_a["2026-11-09"] == "2026-11-06"

    gm_a["dates"] = []
    _, orders_a2 = mk_a()
    for ord_svc in (orders_a1, orders_a2):
        assert ord_svc.get_prev_close("600977", "2026-11-09") == 2.60
        assert (
            ord_svc.get_sell_fallback_price(sess.id, "600977", None, "2026-11-09")
            == 2.60
        )
        rej = ord_svc.place_buy_order(
            session=sess,
            symbol="600977",
            quantity=100,
            price=2.90,
            prev_close=2.60,
            trade_date="2026-11-09",
            trigger_code="r12_suffix",
        )
        assert rej.order_status == "price_rejected"
        assert "涨停价 2.86（前收 2.60" in (rej.extra.get("rejection_reason") or "")

    # 真正后发完整修订 [05, 09] 切回 2.65
    bars_a3, orders_a3 = mk_a()
    gm_a["dates"] = ["2026-11-05", "2026-11-09"]
    assert bars_a3.get_trade_calendar("2026-11-05", "2026-11-09").ok
    gm_a["dates"] = []
    assert orders_a3.get_prev_close("600977", "2026-11-09") == 2.65

    # B1: 旧单日 [06] 与旧二日后缀 [06, 09] 暂停后，后发完整修订 [05, 09] 确认周五休市；
    # 放行旧单日不得写休市行情且后续单日判休市，放行旧残段不得污染本地宽窗缓存。
    rc_b1 = _make_redis_cache()
    _, gm_b1, gm_mock_b1, price_calls_b1, mk_b1 = _build_env(rc_b1, {})
    bars_single_old, _ = mk_b1()
    bars_closer, _ = mk_b1()
    orig_gm_b1 = gm_mock_b1.get_trade_calendar.side_effect
    done_b1 = {"single": False, "suffix": False}

    def _interleave_single_old(sd, ed, ex="SSE"):
        res = orig_gm_b1(sd, ed, ex)
        if not done_b1["single"]:
            done_b1["single"] = True
            gm_b1["dates"] = ["2026-11-05", "2026-11-09"]
            assert bars_closer.get_trade_calendar("2026-11-05", "2026-11-09").ok
            gm_b1["dates"] = []
        return res

    gm_b1["dates"] = ["2026-11-06"]
    gm_mock_b1.get_trade_calendar.side_effect = _interleave_single_old
    r_single_old = bars_single_old.get_trade_calendar("2026-11-06", "2026-11-06")
    gm_mock_b1.get_trade_calendar.side_effect = orig_gm_b1
    assert r_single_old.ok and r_single_old.data == []
    bars_600988 = bars_single_old.get_daily_bars(
        "600988", "2026-11-06", "2026-11-06", adjust="hfq", persist_to_db=False
    )
    assert bars_600988.query_info["coverage_status"] == "verified_holiday"
    assert price_calls_b1 == []

    # 旧残段 [06, 09] 在后发休市之后释放
    rc_b1s = _make_redis_cache()
    _, gm_b1s, gm_mock_b1s, _, mk_b1s = _build_env(rc_b1s, {})
    bars_suf, _ = mk_b1s()
    bars_cls2, _ = mk_b1s()
    orig_gm_b1s = gm_mock_b1s.get_trade_calendar.side_effect

    def _interleave_suffix_old(sd, ed, ex="SSE"):
        res = orig_gm_b1s(sd, ed, ex)
        if not done_b1["suffix"]:
            done_b1["suffix"] = True
            gm_b1s["dates"] = ["2026-11-05", "2026-11-09"]
            assert bars_cls2.get_trade_calendar("2026-11-05", "2026-11-09").ok
            gm_b1s["dates"] = []
        return res

    gm_b1s["dates"] = ["2026-11-06", "2026-11-09"]
    gm_mock_b1s.get_trade_calendar.side_effect = _interleave_suffix_old
    r_suf = bars_suf.get_trade_calendar("2026-11-05", "2026-11-09")
    gm_mock_b1s.get_trade_calendar.side_effect = orig_gm_b1s
    assert r_suf.ok and r_suf.query_info["coverage_complete"] is True
    assert r_suf.data == ["2026-11-05", "2026-11-09"]
    r_suf_next = bars_suf.get_trade_calendar("2026-11-05", "2026-11-09")
    assert r_suf_next.ok and r_suf_next.data == ["2026-11-05", "2026-11-09"]

    # B2: 真正后发单日 [06] 打破旧休市 [05, 09] 并跨进程共享开市（不猜前日/后日），
    # 且更早发出的 [05, 09] 晚到时不得推翻 [06]。
    rc_b2 = _make_redis_cache()
    store_b2 = {("600988", "hfq"): _raw_df("2026-11-06", 7.25, 12300)}
    disk_b2, gm_b2, gm_mock_b2, _, mk_b2 = _build_env(rc_b2, store_b2)
    bars_init_b2, _ = mk_b2()
    gm_b2["dates"] = ["2026-11-05", "2026-11-09"]
    assert bars_init_b2.get_trade_calendar("2026-11-05", "2026-11-09").ok

    bars_old_span, _ = mk_b2()
    bars_new_point, _ = mk_b2()
    bars_cold_peer, _ = mk_b2()
    orig_gm_b2 = gm_mock_b2.get_trade_calendar.side_effect
    interleaved_b2 = {"done": False}

    def _interleave_old_span_vs_new_point(sd, ed, ex="SSE"):
        res = orig_gm_b2(sd, ed, ex)
        if not interleaved_b2["done"]:
            interleaved_b2["done"] = True
            gm_b2["dates"] = ["2026-11-06"]
            r_pt = bars_new_point.get_trade_calendar("2026-11-06", "2026-11-06")
            assert r_pt.ok and r_pt.data == ["2026-11-06"]
            gm_b2["dates"] = []
            # 离线冷同伴无需 GM 即可读到周五开市，且不猜整段 [05, 09]
            r_cold_1 = bars_cold_peer.get_trade_calendar("2026-11-06", "2026-11-06")
            assert r_cold_1.ok and r_cold_1.data == ["2026-11-06"]
            assert (
                bars_cold_peer._resolve_exact_shared_gm_range(
                    "2026-11-05", "2026-11-09", exchange="SSE", allow_chain=True
                )
                is None
            )
        return res

    gm_b2["dates"] = ["2026-11-05", "2026-11-09"]
    gm_mock_b2.get_trade_calendar.side_effect = _interleave_old_span_vs_new_point
    r_late_span = bars_old_span.get_trade_calendar("2026-11-05", "2026-11-09")
    gm_mock_b2.get_trade_calendar.side_effect = orig_gm_b2
    assert r_late_span.query_info["coverage_complete"] is False

    # 旧整段晚到后，旧整段进程与冷同伴再读 2026-11-06 仍为开市，不回退休市
    gm_b2["dates"] = []
    r_after_old = bars_old_span.get_trade_calendar("2026-11-06", "2026-11-06")
    assert r_after_old.ok and r_after_old.data == ["2026-11-06"]
    bars_cold_after, _ = mk_b2()
    r_cold_2 = bars_cold_after.get_trade_calendar("2026-11-06", "2026-11-06")
    assert r_cold_2.ok and r_cold_2.data == ["2026-11-06"]
    pairs_b2, dates_b2, _ = disk_b2.get_verified_gm_calendar_state_with_token("SSE")
    assert pairs_b2 == {} and "2026-11-06" in dates_b2


def test_r13_inflight_closure_and_verified_trade_date_filtering(
    monkeypatch, in_memory_db
):
    """R13 ①/②：价格在途期间休市生效不交付不新写；已证区间内冷取、缓存补库与整段备源统一排除休市行并保未知日历。"""
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.data.redis_cache import MarketDataRedisCache

    class _MiniRedisClient:
        def __init__(self):
            self.kv: dict[str, str] = {}

        def get(self, k):
            return self.kv.get(k)

        def set(self, name, value, ex=None):
            self.kv[name] = value
            return True

        def incr(self, k):
            v = int(self.kv.get(k, "0")) + 1
            self.kv[k] = str(v)
            return v

        def expire(self, k, ttl):
            return True

        def exists(self, k):
            return int(k in self.kv)

        def strlen(self, k):
            v = self.kv.get(k)
            return len(v.encode("utf-8")) if v is not None else 0

    rc = MarketDataRedisCache.__new__(MarketDataRedisCache)
    rc._client = _MiniRedisClient()
    rc._ttl_static = 604800
    rc._ttl_daily_bars = 86400
    rc._op_local = module.threading.local()

    def _bar_row(d: str, close: float, volume: int = 15000) -> dict[str, object]:
        return {
            "date": d,
            "open": close,
            "high": round(close + 0.08, 2),
            "low": round(close - 0.10, 2),
            "close": close,
            "volume": volume,
            "amount": close * volume,
            "turnover_rate": 0.012,
        }

    def _bars_df(rows: list[tuple[str, float, int]]) -> pd.DataFrame:
        return pd.DataFrame([_bar_row(d, c, v) for d, c, v in rows])

    store: dict[tuple[str, str], pd.DataFrame] = {}
    raw_revs: dict[tuple[str, str], int] = {}
    persisted_pg: dict[str, pd.DataFrame] = {}

    class _DiskBridge:
        def get_static(self, key, ttl_seconds=604800):
            return None

        def get_static_token(self, key):
            return "0:0:0"

        def get_static_with_token(self, key, ttl_seconds=604800):
            return None, "0:0:0"

        def allocate_verified_prev_obs_seq(self, exchange="SSE"):
            return rc.allocate_verified_prev_obs_seq(exchange)

        def consume_last_verified_prev_stale_rejected(self, exchange="SSE"):
            return rc.consume_last_verified_prev_stale_rejected(exchange)

        def consume_last_verified_prev_merge_token(self, exchange="SSE"):
            return rc.consume_last_verified_prev_merge_token(exchange)

        def get_verified_prev_trade_dates_token(self, exchange="SSE"):
            return rc.get_verified_prev_trade_dates_token(exchange)

        def get_verified_gm_calendar_state_with_token(
            self, exchange="SSE", ttl_seconds=604800
        ):
            return rc.get_verified_gm_calendar_state_with_token(
                exchange, ttl_seconds=ttl_seconds
            )

        def get_verified_prev_trade_dates_with_token(
            self, exchange="SSE", ttl_seconds=604800
        ):
            return rc.get_verified_prev_trade_dates_with_token(
                exchange, ttl_seconds=ttl_seconds
            )

        def merge_verified_prev_trade_dates(
            self,
            exchange,
            prev_by_target,
            *,
            covered_dates=None,
            obs_seq=None,
            ttl_seconds=604800,
            max_entries=512,
        ):
            return rc.merge_verified_prev_trade_dates(
                exchange,
                prev_by_target,
                covered_dates=covered_dates,
                obs_seq=obs_seq,
                ttl_seconds=ttl_seconds,
                max_entries=max_entries,
            )

        def get_daily_bars_partial(self, s, sd, ed, adj):
            df = store.get((s, adj))
            if df is None or df.empty:
                return pd.DataFrame()
            return df[(df["date"] >= sd) & (df["date"] <= ed)].copy()

        def get_daily_bars_partial_with_token(self, s, sd, ed, adj):
            return self.get_daily_bars_partial(s, sd, ed, adj), str(
                raw_revs.get((s, adj), 0)
            )

        def get_daily_bars_token(self, s, adj):
            return str(raw_revs.get((s, adj), 0))

        def get_daily_bars_tokens_batch(self, syms, adj):
            return {s: str(raw_revs.get((s, adj), 0)) for s in syms}

        def get_daily_bars_cached_range(self, s, adj):
            df = store.get((s, adj))
            if df is None or df.empty:
                return None
            return str(df["date"].min()), str(df["date"].max())

        def put_daily_bars(self, s, adj, df):
            cur = store.get((s, adj))
            merged = (
                pd.concat([cur, df], ignore_index=True)
                .drop_duplicates(subset=["date"], keep="last")
                .sort_values("date")
                .reset_index(drop=True)
                if cur is not None and not cur.empty
                else df.copy()
            )
            store[(s, adj)] = merged
            raw_revs[(s, adj)] = raw_revs.get((s, adj), 0) + 1

    disk = _DiskBridge()
    gm_cal_state = {"dates": []}
    gm_bars_map: dict[str, pd.DataFrame] = {}
    stockdb_bars_map: dict[str, pd.DataFrame] = {}
    gm_mock = Mock()
    gm_mock.get_trade_calendar.side_effect = lambda sd, ed, exchange="SSE": (
        ProviderResult(
            ProviderStatus.OK,
            [d for d in gm_cal_state["dates"] if sd <= d <= ed],
            {"source": "gm_provider"},
        )
        if [d for d in gm_cal_state["dates"] if sd <= d <= ed]
        else ProviderResult(ProviderStatus.MISSING_DATA)
    )
    gm_mock.get_daily_bars.side_effect = lambda sym, sd, ed, adjust="hfq": (
        ProviderResult(
            ProviderStatus.OK,
            gm_bars_map[sym[-6:]].copy(),
            {"source": "gm_provider"},
        )
        if sym[-6:] in gm_bars_map
        else ProviderResult(ProviderStatus.MISSING_DATA)
    )
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)
    stockdb_mock = Mock()
    stockdb_mock.get_daily_bars.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    stockdb_mock.get_daily_bars_hfq.side_effect = lambda sym, sd, ed: (
        ProviderResult(
            ProviderStatus.OK,
            stockdb_bars_map[sym[-6:]].copy(),
            {"source": "stockdb"},
        )
        if sym[-6:] in stockdb_bars_map
        else ProviderResult(ProviderStatus.MISSING_DATA)
    )
    stockdb_mock.get_daily_ohlcv_cross_section.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: stockdb_mock)

    sina_price_hook = {"fn": None}
    sina_bars_map: dict[str, pd.DataFrame] = {
        "600985": _bars_df([("2026-11-06", 7.25, 12300)]),
        "600986": _bars_df([("2026-11-06", 7.25, 12300)]),
        "600989": _bars_df(
            [
                ("2026-11-05", 11.10, 15000),
                ("2026-11-06", 11.25, 12300),
                ("2026-11-09", 11.40, 16000),
            ]
        ),
        "600990": _bars_df(
            [
                ("2026-11-05", 11.10, 15000),
                ("2026-11-06", 11.25, 12300),
                ("2026-11-09", 11.40, 16000),
            ]
        ),
    }
    gm_bars_map["600964"] = _bars_df(
        [
            ("2026-11-05", 8.00, 10000),
            ("2026-11-06", 8.10, 10000),
            ("2026-11-09", 8.20, 10000),
        ]
    )
    stockdb_bars_map["600965"] = _bars_df(
        [
            ("2026-11-05", 6.00, 15000),
            ("2026-11-06", 6.10, 15000),
            ("2026-11-09", 6.20, 15000),
        ]
    )

    def _make_bars():
        c = _ProviderCache()
        c._disk = disk
        b = module.BarsProvider(c)

        def _call_retry(fn, **kw):
            if fn is module.ak.tool_trade_date_hist_sina:
                raise TimeoutError("sina cal down")
            sym6 = str(kw.get("symbol") or "")[-6:]
            hook = sina_price_hook["fn"]
            if hook is not None:
                sina_price_hook["fn"] = None
                hook()
            df = sina_bars_map.get(sym6)
            if df is None:
                return pd.DataFrame()
            sd = str(kw.get("start_date") or "")
            ed = str(kw.get("end_date") or "")
            sd_iso = f"{sd[:4]}-{sd[4:6]}-{sd[6:8]}" if len(sd) == 8 else sd[:10]
            ed_iso = f"{ed[:4]}-{ed[4:6]}-{ed[6:8]}" if len(ed) == 8 else ed[:10]
            return df[(df["date"] >= sd_iso) & (df["date"] <= ed_iso)].copy()

        def _fake_persist(symbol_6, df, retract_derived_dates=None):
            cur = persisted_pg.get(symbol_6)
            merged = (
                pd.concat([cur, df], ignore_index=True)
                .drop_duplicates(subset=["date"], keep="last")
                .sort_values("date")
                .reset_index(drop=True)
                if cur is not None and not cur.empty
                else df.copy()
            )
            persisted_pg[symbol_6] = merged
            return True

        def _fake_sync(frames, expected_trade_dates=None, bar_revs=None):
            for sym_6, df in frames:
                prep = b._prepare_persist_daily_bars_df(
                    df, expected_trade_dates=expected_trade_dates
                )
                _fake_persist(sym_6, prep)

        monkeypatch.setattr(b, "_call_with_retry", _call_retry)
        monkeypatch.setattr(b, "_persist_daily_bars_to_db", _fake_persist)
        monkeypatch.setattr(b, "_sync_cached_daily_bars_to_db", _fake_sync)
        return b

    # 1. 价格在途期间，同伴将主源修订为 [05, 09]（周五休市）：单票与批量均不得交付或写入 7.25/12300
    bars_peer = _make_bars()
    gm_cal_state["dates"] = ["2026-11-05", "2026-11-06", "2026-11-09"]
    assert bars_peer.get_trade_calendar("2026-11-05", "2026-11-09").ok

    def _close_friday_on_peer():
        gm_cal_state["dates"] = ["2026-11-05", "2026-11-09"]
        assert _make_bars().get_trade_calendar("2026-11-05", "2026-11-09").ok
        gm_cal_state["dates"] = []

    bars_single_inflight = _make_bars()
    sina_price_hook["fn"] = _close_friday_on_peer
    res_985 = bars_single_inflight.get_daily_bars("600985", "2026-11-06", "2026-11-06")
    assert res_985.status == ProviderStatus.MISSING_DATA
    assert res_985.query_info["coverage_status"] == "verified_holiday"
    assert ("600985", "hfq") not in store and "600985" not in persisted_pg

    # 恢复周五开市后再测试批量在途期间休市
    gm_cal_state["dates"] = ["2026-11-05", "2026-11-06", "2026-11-09"]
    assert _make_bars().get_trade_calendar("2026-11-05", "2026-11-09").ok
    bars_batch_inflight = _make_bars()
    sina_price_hook["fn"] = _close_friday_on_peer
    out_986, stats_986 = bars_batch_inflight.preload_runtime_daily_bars(
        ["600986"], "2026-11-06", "2026-11-06"
    )
    assert out_986 == {}
    assert stats_986["calendar_status"] == "verified_holiday"
    assert stats_986["ok"] == 0
    assert ("600986", "hfq") not in store and "600986" not in persisted_pg

    # 2. 已证 [05, 09]（周五休市）：冷取（单票 600989 / 批量 600990）、已有缓存补库（600993 / 600994）、
    #    整段备源（GM 600964 / StockDB 600965）均仅交付与写入 [05, 09]
    bars_cold = _make_bars()
    res_989 = bars_cold.get_daily_bars("600989", "2026-11-05", "2026-11-09")
    assert res_989.ok and list(res_989.data["date"]) == ["2026-11-05", "2026-11-09"]
    assert list(store[("600989", "hfq")]["date"]) == ["2026-11-05", "2026-11-09"]
    assert list(persisted_pg["600989"]["date"]) == ["2026-11-05", "2026-11-09"]
    mon_989 = persisted_pg["600989"].iloc[-1]
    assert abs(float(mon_989["pct_change"]) - 2.7027027) < 1e-4
    assert abs(float(mon_989["change"]) - 0.30) < 1e-6

    out_990, stats_990 = bars_cold.preload_runtime_daily_bars(
        ["600990"], "2026-11-05", "2026-11-09"
    )
    assert stats_990["ok"] == 1
    assert list(out_990["600990"]["date"]) == ["2026-11-05", "2026-11-09"]
    assert list(persisted_pg["600990"]["date"]) == ["2026-11-05", "2026-11-09"]

    # 已有缓存 [05, 06, 09] 在周五休市下不得把周五补写进空 PG（且不删原缓存）
    for sym in ("600993", "600994"):
        store[(sym, "hfq")] = _bars_df(
            [
                ("2026-11-05", 11.10, 15000),
                ("2026-11-06", 11.25, 12300),
                ("2026-11-09", 11.40, 16000),
            ]
        )
        raw_revs[(sym, "hfq")] = 1
    res_993 = bars_cold.get_daily_bars("600993", "2026-11-05", "2026-11-09")
    assert res_993.ok and list(res_993.data["date"]) == ["2026-11-05", "2026-11-09"]
    assert list(persisted_pg["600993"]["date"]) == ["2026-11-05", "2026-11-09"]
    assert len(store[("600993", "hfq")]) == 3

    out_994, _ = bars_cold.preload_runtime_daily_bars(
        ["600994"], "2026-11-05", "2026-11-09"
    )
    assert list(out_994["600994"]["date"]) == ["2026-11-05", "2026-11-09"]
    assert list(persisted_pg["600994"]["date"]) == ["2026-11-05", "2026-11-09"]

    # 整段 GM (600964) 与 StockDB (600965) 备源同样排除休市行且只读不入库
    res_964 = bars_cold.get_daily_bars("600964", "2026-11-05", "2026-11-09")
    assert res_964.query_info["source"] == "gm_provider"
    assert list(res_964.data["date"]) == ["2026-11-05", "2026-11-09"]
    assert ("600964", "hfq") not in store and "600964" not in persisted_pg

    res_965 = bars_cold.get_daily_bars("600965", "2026-11-05", "2026-11-09")
    assert res_965.query_info["source"] == "stockdb"
    assert list(res_965.data["date"]) == ["2026-11-05", "2026-11-09"]
    assert ("600965", "hfq") not in store and "600965" not in persisted_pg

    # 真正重新开市后恢复 3 行，600993 周一派生按 11.25 重算为 +1.333333% / +0.15
    gm_cal_state["dates"] = ["2026-11-05", "2026-11-06", "2026-11-09"]
    assert _make_bars().get_trade_calendar("2026-11-05", "2026-11-09").ok
    gm_cal_state["dates"] = []
    res_993_reopen = bars_cold.get_daily_bars("600993", "2026-11-05", "2026-11-09")
    assert list(res_993_reopen.data["date"]) == [
        "2026-11-05",
        "2026-11-06",
        "2026-11-09",
    ]
    assert list(persisted_pg["600993"]["date"]) == [
        "2026-11-05",
        "2026-11-06",
        "2026-11-09",
    ]
    mon_993_reopen = persisted_pg["600993"].iloc[-1]
    assert abs(float(mon_993_reopen["pct_change"]) - 1.3333333) < 1e-4
    assert abs(float(mon_993_reopen["change"]) - 0.15) < 1e-6

    # 日历未知对照：保留全部可用行并标 calendar_unverified
    rc._client.kv.clear()
    bars_unk = _make_bars()
    sina_bars_map["600999"] = _bars_df(
        [
            ("2026-11-05", 11.10, 15000),
            ("2026-11-06", 11.25, 12300),
            ("2026-11-09", 11.40, 16000),
        ]
    )
    res_unk = bars_unk.get_daily_bars(
        "600999", "2026-11-05", "2026-11-09", persist_to_db=False
    )
    assert res_unk.query_info["coverage_status"] == "calendar_unverified"
    assert list(res_unk.data["date"]) == ["2026-11-05", "2026-11-06", "2026-11-09"]


def test_r14_conditional_commit_wide_interior_and_fallback_reopen(
    monkeypatch, in_memory_db
):
    """R14 A/B/C：Redis 条件提交与 PG 等锁后日历复核、宽窗内部已证休市过滤与局部派生、运行中整段备源重开重裁。"""
    from typing import Any
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data import redis_cache as rc_module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.data.redis_cache import MarketDataRedisCache

    class _WatchMiniRedis:
        def __init__(self):
            self.kv: dict[str, Any] = {}
            self.hashes: dict[str, dict[str, Any]] = {}
            self.versions: dict[str, int] = {}
            self.hset_calls: list[str] = []
            self.before_exec_hook: dict[str, Any] = {"fn": None}

        def _bump(self, k: str) -> None:
            self.versions[k] = self.versions.get(k, 0) + 1

        def get(self, k):
            return self.kv.get(k)

        def set(self, name, value, ex=None):
            self.kv[name] = value
            self._bump(name)
            return True

        def setex(self, name, ttl, value):
            self.kv[name] = value
            self._bump(name)
            return True

        def incr(self, k):
            v = int(self.kv.get(k, "0")) + 1
            self.kv[k] = str(v)
            self._bump(k)
            return v

        def expire(self, k, ttl):
            return True

        def exists(self, k):
            return int(k in self.kv or k in self.hashes)

        def strlen(self, k):
            v = self.kv.get(k)
            if isinstance(v, bytes):
                return len(v)
            return len(v.encode("utf-8")) if isinstance(v, str) else 0

        def hget(self, k, field):
            return self.hashes.get(k, {}).get(field)

        def hmget(self, k, fields):
            h = self.hashes.get(k, {})
            return [h.get(f) for f in fields]

        def hstrlen(self, k, field):
            v = self.hashes.get(k, {}).get(field)
            if isinstance(v, bytes):
                return len(v)
            return len(v.encode("utf-8")) if isinstance(v, str) else 0

        def hset(self, k, mapping=None, **kwargs):
            self.hset_calls.append(k)
            h = self.hashes.setdefault(k, {})
            if mapping:
                h.update(mapping)
            h.update(kwargs)
            self._bump(k)
            return 1

        def pipeline(self, transaction=True):
            client = self

            class _Pipe:
                def __init__(self):
                    self._watched: dict[str, int] = {}
                    self._in_multi = False
                    self._cmds: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

                def watch(self, *keys):
                    for k in keys:
                        self._watched[k] = client.versions.get(k, 0)

                def unwatch(self):
                    self._watched.clear()

                def multi(self):
                    self._in_multi = True

                def reset(self):
                    self._watched.clear()
                    self._in_multi = False
                    self._cmds.clear()

                def _call_or_queue(self, _cmd_name, *args, **kwargs):
                    if self._in_multi or not self._watched:
                        self._cmds.append((_cmd_name, args, kwargs))
                        return self
                    return getattr(client, _cmd_name)(*args, **kwargs)

                def get(self, k):
                    return self._call_or_queue("get", k)

                def set(self, *a, **kw):
                    return self._call_or_queue("set", *a, **kw)

                def setex(self, *a, **kw):
                    return self._call_or_queue("setex", *a, **kw)

                def incr(self, k):
                    return self._call_or_queue("incr", k)

                def exists(self, k):
                    return self._call_or_queue("exists", k)

                def strlen(self, k):
                    return self._call_or_queue("strlen", k)

                def hget(self, k, f):
                    return self._call_or_queue("hget", k, f)

                def hmget(self, k, fs):
                    return self._call_or_queue("hmget", k, fs)

                def hstrlen(self, k, f):
                    return self._call_or_queue("hstrlen", k, f)

                def hset(self, k, mapping=None, **kw):
                    return self._call_or_queue("hset", k, mapping=mapping, **kw)

                def expire(self, k, ttl):
                    return self._call_or_queue("expire", k, ttl)

                def execute(self):
                    if self._in_multi and any(c[0] == "hset" for c in self._cmds):
                        hook = client.before_exec_hook["fn"]
                        if hook is not None:
                            client.before_exec_hook["fn"] = None
                            hook()
                    if self._watched:
                        for wk, snap_v in self._watched.items():
                            if client.versions.get(wk, 0) != snap_v:
                                raise rc_module.redis_exceptions.WatchError(
                                    f"watched key changed: {wk}"
                                )
                    results = [
                        getattr(client, name)(*args, **kwargs)
                        for name, args, kwargs in self._cmds
                    ]
                    self.reset()
                    return results

            return _Pipe()

    mini = _WatchMiniRedis()
    rc = MarketDataRedisCache.__new__(MarketDataRedisCache)
    rc._client = mini
    rc._ttl_static = 604800
    rc._ttl_daily_bars = 86400
    rc._op_local = module.threading.local()

    def _bar_row(d: str, close: float, volume: int = 15000) -> dict[str, object]:
        return {
            "date": d,
            "open": close,
            "high": round(close + 0.08, 2),
            "low": round(close - 0.10, 2),
            "close": close,
            "volume": volume,
            "amount": close * volume,
            "turnover_rate": 0.012,
        }

    def _bars_df(rows: list[tuple[str, float, int]]) -> pd.DataFrame:
        return pd.DataFrame([_bar_row(d, c, v) for d, c, v in rows])

    gm_cal_state: dict[str, list[str]] = {"dates": []}
    gm_bars_map: dict[str, pd.DataFrame] = {}
    stockdb_bars_map: dict[str, pd.DataFrame] = {}
    fallback_hook: dict[str, Any] = {"fn": None}

    gm_mock = Mock()

    def _gm_cal(sd, ed, exchange="SSE"):
        dates = [d for d in gm_cal_state["dates"] if sd <= d <= ed]
        if not dates:
            return ProviderResult(ProviderStatus.MISSING_DATA)
        return ProviderResult(ProviderStatus.OK, dates, {"source": "gm_provider"})

    def _gm_bars(sym, sd, ed, adjust="hfq"):
        df = gm_bars_map.get(sym[-6:])
        if df is None:
            return ProviderResult(ProviderStatus.MISSING_DATA)
        hook = fallback_hook["fn"]
        if hook is not None:
            fallback_hook["fn"] = None
            hook()
        return ProviderResult(ProviderStatus.OK, df.copy(), {"source": "gm_provider"})

    gm_mock.get_trade_calendar.side_effect = _gm_cal
    gm_mock.get_daily_bars.side_effect = _gm_bars
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)

    stockdb_mock = Mock()

    def _sdb_hfq(sym, sd, ed):
        df = stockdb_bars_map.get(sym[-6:])
        if df is None:
            return ProviderResult(ProviderStatus.MISSING_DATA)
        hook = fallback_hook["fn"]
        if hook is not None:
            fallback_hook["fn"] = None
            hook()
        return ProviderResult(
            ProviderStatus.OK,
            df.copy(),
            {"source": "stockdb", "actual_adjust": "hfq"},
        )

    stockdb_mock.get_daily_bars.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    stockdb_mock.get_daily_bars_hfq.side_effect = _sdb_hfq
    stockdb_mock.get_daily_ohlcv_cross_section.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: stockdb_mock)

    # 轻量模拟 PG 会话：覆盖真实 _persist_daily_bars_to_db_impl 等锁后复核与 SQL 零写入，
    # 同时持久化每日行以验证 B 项关闭与重开后的周一派生三列。
    persisted_pg: dict[str, dict[str, dict[str, Any]]] = {}
    pg_lock_hook: dict[str, Any] = {"fn": None}
    pg_write_sqls: list[str] = []

    class _FakePgResult:
        def __init__(self, rows: list[Any] | None = None, rowcount: int = 0):
            self._rows = rows or []
            self.rowcount = rowcount

        def first(self):
            return self._rows[0] if self._rows else None

        def all(self):
            return list(self._rows)

    class _FakePgSession:
        bind = type("_Bind", (), {"dialect": type("_D", (), {"name": "postgresql"})()})()

        def execute(self, stmt, params=None):
            sql = str(stmt)
            upper = sql.upper()
            if "PG_ADVISORY_XACT_LOCK" in upper:
                hook = pg_lock_hook["fn"]
                if hook is not None:
                    pg_lock_hook["fn"] = None
                    hook()
                return _FakePgResult()
            if upper.strip().startswith("SELECT SYMBOL, TRADE_DATE"):
                syms = list((params or {}).get("symbols") or [])
                sd = str((params or {}).get("start_date") or "")
                ed = str((params or {}).get("end_date") or "")
                rows = []
                for sym in syms:
                    for td, rec in sorted(persisted_pg.get(sym, {}).items()):
                        if sd <= td <= ed:
                            rows.append(
                                (
                                    sym,
                                    td,
                                    rec["pct_change"],
                                    rec["amplitude"],
                                    rec["change"],
                                    rec["open"],
                                    rec["high"],
                                    rec["low"],
                                    rec["close"],
                                    rec["volume"],
                                    rec["amount"],
                                    rec["turnover_rate"],
                                )
                            )
                return _FakePgResult(rows)
            if "SELECT CLOSE" in upper:
                sym = str((params or {}).get("symbol") or "")
                td = str((params or {}).get("trade_date") or "")
                rec = persisted_pg.get(sym, {}).get(td)
                return _FakePgResult([(rec["close"],)] if rec else [])
            if "SELECT HIGH, LOW, CLOSE" in upper:
                sym = str((params or {}).get("symbol") or "")
                td = str((params or {}).get("trade_date") or "")
                rec = persisted_pg.get(sym, {}).get(td)
                return _FakePgResult(
                    [
                        (
                            rec["high"],
                            rec["low"],
                            rec["close"],
                            rec["amplitude"],
                            rec["pct_change"],
                            rec["change"],
                        )
                    ]
                    if rec
                    else []
                )
            if "INSERT INTO DAILY_BARS" in upper:
                pg_write_sqls.append("INSERT")
                items = params if isinstance(params, list) else [params]
                for item in items:
                    sym = str(item["symbol"])
                    td = str(item["trade_date"])
                    persisted_pg.setdefault(sym, {})[td] = dict(item)
                return _FakePgResult(rowcount=len(items))
            if "UPDATE DAILY_BARS" in upper:
                pg_write_sqls.append("UPDATE")
                sym = str((params or {}).get("symbol") or "")
                td = str((params or {}).get("trade_date") or "")
                rec = persisted_pg.get(sym, {}).get(td)
                if rec is None:
                    return _FakePgResult(rowcount=0)
                if "PCT_CHANGE = NULL" in upper:
                    rec["pct_change"] = None
                    rec["amplitude"] = None
                    rec["change"] = None
                else:
                    rec["pct_change"] = params.get("pct_change")
                    rec["change"] = params.get("change")
                    if params.get("amplitude") is not None:
                        rec["amplitude"] = params.get("amplitude")
                return _FakePgResult(rowcount=1)
            return _FakePgResult()

        def commit(self):
            return None

        def rollback(self):
            return None

        def close(self):
            return None

    monkeypatch.setattr(module, "SessionLocal", _FakePgSession)

    def _read_pg(sym: str) -> list[dict[str, Any]]:
        return [
            dict(rec) for _, rec in sorted(persisted_pg.get(sym, {}).items())
        ]

    sina_bars_map: dict[str, pd.DataFrame] = {
        "600985": _bars_df([("2026-11-06", 7.25, 12300)]),
        "600986": _bars_df([("2026-11-06", 7.25, 12300)]),
        "600993": _bars_df(
            [
                ("2026-11-05", 11.10, 15000),
                ("2026-11-06", 11.25, 12300),
                ("2026-11-09", 11.40, 16000),
            ]
        ),
        "600994": _bars_df(
            [
                ("2026-11-05", 11.10, 15000),
                ("2026-11-06", 11.25, 12300),
                ("2026-11-09", 11.40, 16000),
            ]
        ),
        "600997": _bars_df(
            [
                ("2026-11-04", 11.00, 14000),
                ("2026-11-05", 11.10, 15000),
                ("2026-11-06", 11.25, 12300),
                ("2026-11-09", 11.40, 16000),
                ("2026-11-10", 11.60, 18000),
            ]
        ),
        "600998": _bars_df(
            [
                ("2026-11-04", 11.00, 14000),
                ("2026-11-05", 11.10, 15000),
                ("2026-11-06", 11.25, 12300),
                ("2026-11-09", 11.40, 16000),
                ("2026-11-10", 11.60, 18000),
            ]
        ),
        "600999": _bars_df(
            [
                ("2026-11-04", 11.00, 14000),
                ("2026-11-05", 11.10, 15000),
                ("2026-11-06", 11.25, 12300),
                ("2026-11-09", 11.40, 16000),
                ("2026-11-10", 11.60, 18000),
            ]
        ),
    }
    gm_bars_map["600964"] = _bars_df(
        [
            ("2026-11-05", 8.00, 10000),
            ("2026-11-06", 8.10, 10000),
            ("2026-11-09", 8.20, 10000),
        ]
    )
    stockdb_bars_map["600965"] = _bars_df(
        [
            ("2026-11-05", 6.00, 15000),
            ("2026-11-06", 6.10, 15000),
            ("2026-11-09", 6.20, 15000),
        ]
    )

    def _make_bars():
        c = _ProviderCache()
        c._disk = rc
        b = module.BarsProvider(c)

        def _call_retry(fn, **kw):
            if fn is module.ak.tool_trade_date_hist_sina:
                raise TimeoutError("sina cal down")
            sym6 = str(kw.get("symbol") or "")[-6:]
            df = sina_bars_map.get(sym6)
            if df is None:
                return pd.DataFrame()
            sd = str(kw.get("start_date") or "")
            ed = str(kw.get("end_date") or "")
            sd_iso = f"{sd[:4]}-{sd[4:6]}-{sd[6:8]}" if len(sd) == 8 else sd[:10]
            ed_iso = f"{ed[:4]}-{ed[4:6]}-{ed[6:8]}" if len(ed) == 8 else ed[:10]
            return df[(df["date"] >= sd_iso) & (df["date"] <= ed_iso)].copy()

        monkeypatch.setattr(b, "_call_with_retry", _call_retry)
        return b

    def _commit_cal(dates: list[str]) -> None:
        gm_cal_state["dates"] = list(dates)
        assert _make_bars().get_trade_calendar("2026-11-05", "2026-11-09").ok
        gm_cal_state["dates"] = []

    # 0. 无任何日历事实时，600999 保留全部 5 行并标 calendar_unverified
    res_999 = _make_bars().get_daily_bars(
        "600999", "2026-11-04", "2026-11-10", persist_to_db=False
    )
    assert res_999.query_info["coverage_status"] == "calendar_unverified"
    assert len(res_999.data) == 5

    # A1. Redis 真实提交前另一进程确认周五休市：WATCH 触发中止，零 HSET、零 PG 写入
    _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])
    mini.hset_calls.clear()
    mini.before_exec_hook["fn"] = lambda: _commit_cal(["2026-11-05", "2026-11-09"])
    res_985 = _make_bars().get_daily_bars("600985", "2026-11-06", "2026-11-06")
    assert res_985.query_info["coverage_status"] == "verified_holiday"
    assert mini.hset_calls == []
    assert rc.get_daily_bars_partial("600985", "2026-11-01", "2026-11-15", "hfq") is None
    assert _read_pg("600985") == []

    _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])
    mini.hset_calls.clear()
    mini.before_exec_hook["fn"] = lambda: _commit_cal(["2026-11-05", "2026-11-09"])
    out_986, stats_986 = _make_bars().preload_runtime_daily_bars(
        ["600986"], "2026-11-06", "2026-11-06", max_workers=1
    )
    assert out_986 == {} and stats_986["calendar_status"] == "verified_holiday"
    assert stats_986["ok"] == 0
    assert mini.hset_calls == []
    assert rc.get_daily_bars_partial("600986", "2026-11-01", "2026-11-15", "hfq") is None
    assert _read_pg("600986") == []

    # A2. 已有合法缓存补库，在 PG 落库取锁阶段休市生效：零 SQL 写入，单票与批量均报 verified_holiday 且保留原缓存
    _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])
    for sym in ("600993", "600994"):
        seed_res = _make_bars().get_daily_bars(
            sym, "2026-11-05", "2026-11-09", persist_to_db=False
        )
        assert len(seed_res.data) == 3 and _read_pg(sym) == []

    for sym, is_batch in (("600993", False), ("600994", True)):
        _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])
        pg_write_sqls.clear()
        pg_lock_hook["fn"] = lambda: _commit_cal(["2026-11-05", "2026-11-09"])
        b_lock = _make_bars()
        if not is_batch:
            r_lock = b_lock.get_daily_bars(sym, "2026-11-06", "2026-11-06")
            assert r_lock.query_info["coverage_status"] == "verified_holiday"
        else:
            out_l, st_l = b_lock.preload_runtime_daily_bars(
                [sym], "2026-11-06", "2026-11-06", max_workers=1
            )
            assert out_l == {} and st_l["calendar_status"] == "verified_holiday"
            assert st_l["ok"] == 0
        assert pg_write_sqls == []
        assert _read_pg(sym) == []
        assert len(rc.get_daily_bars_partial(sym, "2026-11-05", "2026-11-09", "hfq")) == 3

    # B. 宽窗 [04, 10] 外沿未知但内部已证 05→09（周五休市）：仅剔除 06、标 calendar_unverified，周一按 11.10 派生；
    #    真正重开 05→06→09 后补回 06 并按 11.25 重算周一，外沿仍标 calendar_unverified
    _commit_cal(["2026-11-05", "2026-11-09"])
    res_997 = _make_bars().get_daily_bars("600997", "2026-11-04", "2026-11-10")
    assert res_997.query_info["coverage_status"] == "calendar_unverified"
    assert list(res_997.data["date"]) == [
        "2026-11-04",
        "2026-11-05",
        "2026-11-09",
        "2026-11-10",
    ]
    out_998, st_998 = _make_bars().preload_runtime_daily_bars(
        ["600998"], "2026-11-04", "2026-11-10", max_workers=1
    )
    assert st_998["calendar_status"] == "unverified"
    assert st_998["coverage_calendar_unverified"] == 1
    assert list(out_998["600998"]["date"]) == [
        "2026-11-04",
        "2026-11-05",
        "2026-11-09",
        "2026-11-10",
    ]
    for sym in ("600997", "600998"):
        rows_pg = _read_pg(sym)
        assert [r["trade_date"] for r in rows_pg] == [
            "2026-11-04",
            "2026-11-05",
            "2026-11-09",
            "2026-11-10",
        ]
        mon = next(r for r in rows_pg if r["trade_date"] == "2026-11-09")
        assert abs(mon["pct_change"] - (11.4 / 11.1 - 1.0) * 100.0) < 1e-6
        assert abs(mon["change"] - 0.30) < 1e-6

    # C. 运行中整段 GM (600964) / StockDB (600965) 备源在返回前遇重开：首回/复查/批量均得 3 行且不写两库
    for sym, exp_src in (("600964", "gm_provider"), ("600965", "stockdb")):
        _commit_cal(["2026-11-05", "2026-11-09"])
        b_fb = _make_bars()
        fallback_hook["fn"] = lambda: _commit_cal(
            ["2026-11-05", "2026-11-06", "2026-11-09"]
        )
        r1 = b_fb.get_daily_bars(sym, "2026-11-05", "2026-11-09")
        r2 = b_fb.get_daily_bars(sym, "2026-11-05", "2026-11-09")
        ob, sb = b_fb.preload_runtime_daily_bars(
            [sym], "2026-11-05", "2026-11-09", max_workers=1
        )
        for rr in (r1, r2):
            assert rr.status == ProviderStatus.DEGRADED
            assert rr.query_info["source"] == exp_src
            assert rr.query_info["coverage_status"] == "verified_complete"
            assert list(rr.data["date"]) == ["2026-11-05", "2026-11-06", "2026-11-09"]
        assert sb["coverage_verified_complete"] == 1
        assert list(ob[sym]["date"]) == ["2026-11-05", "2026-11-06", "2026-11-09"]
        assert rc.get_daily_bars_partial(sym, "2026-11-05", "2026-11-09", "hfq") is None
        assert _read_pg(sym) == []

    # B 重开对照：600997/600998 在 05→06→09 重开后补回 06 并按 11.25 重算周一
    for sym in ("600997", "600998"):
        r_open = _make_bars().get_daily_bars(sym, "2026-11-04", "2026-11-10")
        assert r_open.query_info["coverage_status"] == "calendar_unverified"
        assert list(r_open.data["date"]) == [
            "2026-11-04",
            "2026-11-05",
            "2026-11-06",
            "2026-11-09",
            "2026-11-10",
        ]
        rows_pg = _read_pg(sym)
        assert [r["trade_date"] for r in rows_pg] == [
            "2026-11-04",
            "2026-11-05",
            "2026-11-06",
            "2026-11-09",
            "2026-11-10",
        ]
        mon = next(r for r in rows_pg if r["trade_date"] == "2026-11-09")
        assert abs(mon["pct_change"] - (11.4 / 11.25 - 1.0) * 100.0) < 1e-6
        assert abs(mon["change"] - 0.15) < 1e-6


def test_r15_precommit_pg_intraday_strategy_view_and_batch_reproject(monkeypatch):
    """R15 A/B/C：PG 提交前按已发布日历回滚迟到写、盘中策略历史视图按整池日历投影且不删存量、批末按同一最终日历重裁交付。"""
    import threading
    from types import SimpleNamespace
    from typing import Any
    from unittest.mock import Mock

    import pandas as pd

    from app.services import paper_trading_intraday as intraday_mod
    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.data.redis_cache import MarketDataRedisCache

    class _MiniRedis:
        def __init__(self):
            self.kv: dict[str, str] = {}
            self.hashes: dict[str, dict[str, str]] = {}
            self._lock = threading.Lock()

        def get(self, k):
            with self._lock:
                return self.kv.get(k)

        def mget(self, keys):
            with self._lock:
                return [self.kv.get(k) for k in keys]

        def set(self, name, value, ex=None):
            with self._lock:
                self.kv[name] = value
                return True

        def setex(self, name, ttl, value):
            with self._lock:
                self.kv[name] = value
                return True

        def incr(self, k):
            with self._lock:
                v = int(self.kv.get(k, "0")) + 1
                self.kv[k] = str(v)
                return v

        def expire(self, k, ttl):
            return True

        def exists(self, k):
            with self._lock:
                return int(k in self.kv or k in self.hashes)

        def strlen(self, k):
            with self._lock:
                v = self.kv.get(k)
                if isinstance(v, bytes):
                    return len(v)
                return len(v.encode("utf-8")) if isinstance(v, str) else 0

        def hget(self, name, key):
            with self._lock:
                return self.hashes.get(name, {}).get(key)

        def hmget(self, name, keys):
            with self._lock:
                h = self.hashes.get(name, {})
                return [h.get(k) for k in keys]

        def hstrlen(self, name, key):
            with self._lock:
                v = self.hashes.get(name, {}).get(key)
                if isinstance(v, bytes):
                    return len(v)
                return len(v.encode("utf-8")) if isinstance(v, str) else 0

        def hgetall(self, name):
            with self._lock:
                return dict(self.hashes.get(name, {}))

        def hset(self, name, mapping=None, **kw):
            with self._lock:
                h = self.hashes.setdefault(name, {})
                data = dict(mapping or {})
                data.update(kw)
                for fk, fv in data.items():
                    h[fk] = fv
                return len(data)

        def pipeline(self, transaction=True):
            client = self

            class _Pipe:
                def __init__(self):
                    self._watched: dict[str, Any] = {}
                    self._queued: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
                    self._in_multi = False

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return False

                def _snap(self, k):
                    return (client.kv.get(k), dict(client.hashes.get(k, {})))

                def watch(self, *keys):
                    with client._lock:
                        self._watched = {k: self._snap(k) for k in keys}

                def unwatch(self):
                    self._watched = {}

                def reset(self):
                    self._watched = {}
                    self._queued = []
                    self._in_multi = False

                def _call_or_queue(self, name, *args, **kwargs):
                    if self._in_multi or not self._watched:
                        self._queued.append((name, args, kwargs))
                        return self
                    return getattr(client, name)(*args, **kwargs)

                def get(self, k):
                    return self._call_or_queue("get", k)

                def mget(self, keys):
                    return self._call_or_queue("mget", keys)

                def set(self, name, value, ex=None):
                    return self._call_or_queue("set", name, value, ex=ex)

                def setex(self, name, ttl, value):
                    return self._call_or_queue("setex", name, ttl, value)

                def incr(self, name):
                    return self._call_or_queue("incr", name)

                def exists(self, name):
                    return self._call_or_queue("exists", name)

                def strlen(self, name):
                    return self._call_or_queue("strlen", name)

                def expire(self, name, ttl):
                    return self._call_or_queue("expire", name, ttl)

                def hget(self, name, key):
                    return self._call_or_queue("hget", name, key)

                def hmget(self, name, keys):
                    return self._call_or_queue("hmget", name, keys)

                def hstrlen(self, name, key):
                    return self._call_or_queue("hstrlen", name, key)

                def hgetall(self, name):
                    return self._call_or_queue("hgetall", name)

                def hset(self, name, mapping=None, **kw):
                    return self._call_or_queue("hset", name, mapping=mapping, **kw)

                def multi(self):
                    self._in_multi = True
                    self._queued = []

                def execute(self):
                    import redis as redis_pkg

                    with client._lock:
                        for k, old in self._watched.items():
                            if self._snap(k) != old:
                                self.reset()
                                raise redis_pkg.WatchError("watched key changed")
                    results = [
                        getattr(client, op)(*args, **kw)
                        for op, args, kw in self._queued
                    ]
                    self.reset()
                    return results

            return _Pipe()

    mini = _MiniRedis()
    rc = MarketDataRedisCache.__new__(MarketDataRedisCache)
    rc._client = mini
    rc._ttl_static = 604800
    rc._ttl_daily_bars = 86400
    rc._op_local = module.threading.local()

    def _bars_df(rows: list[tuple[str, float, int]]) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "date": d,
                    "open": close,
                    "high": round(close + 0.08, 2),
                    "low": round(close - 0.10, 2),
                    "close": close,
                    "volume": vol,
                    "amount": close * vol,
                    "turnover_rate": 0.012,
                }
                for d, close, vol in rows
            ]
        )

    gm_cal_state: dict[str, list[str]] = {"dates": []}
    gm_bars_map: dict[str, pd.DataFrame] = {
        "600964": _bars_df(
            [
                ("2026-11-05", 8.00, 10000),
                ("2026-11-06", 8.10, 10000),
                ("2026-11-09", 8.20, 10000),
            ]
        )
    }
    stockdb_bars_map: dict[str, pd.DataFrame] = {
        "600965": _bars_df(
            [
                ("2026-11-05", 6.00, 15000),
                ("2026-11-06", 6.10, 15000),
                ("2026-11-09", 6.20, 15000),
            ]
        )
    }
    gm_mock = Mock()
    gm_mock.get_trade_calendar.side_effect = lambda sd, ed, exchange="SSE": (
        ProviderResult(
            ProviderStatus.OK,
            [d for d in gm_cal_state["dates"] if sd <= d <= ed],
            {"source": "gm_provider"},
        )
        if [d for d in gm_cal_state["dates"] if sd <= d <= ed]
        else ProviderResult(ProviderStatus.MISSING_DATA)
    )
    gm_mock.get_daily_bars.side_effect = lambda sym, sd, ed, adj="hfq": (
        ProviderResult(
            ProviderStatus.OK,
            gm_bars_map[sym][
                (gm_bars_map[sym]["date"] >= sd) & (gm_bars_map[sym]["date"] <= ed)
            ].copy(),
            {"source": "gm_provider"},
        )
        if sym in gm_bars_map
        else ProviderResult(ProviderStatus.MISSING_DATA)
    )
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)

    stockdb_mock = Mock()
    stockdb_mock.get_daily_bars.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    stockdb_mock.get_daily_bars_hfq.side_effect = lambda sym, sd, ed: (
        ProviderResult(
            ProviderStatus.OK,
            stockdb_bars_map[sym][
                (stockdb_bars_map[sym]["date"] >= sd)
                & (stockdb_bars_map[sym]["date"] <= ed)
            ].copy(),
            {"source": "stockdb"},
        )
        if sym in stockdb_bars_map
        else ProviderResult(ProviderStatus.MISSING_DATA)
    )
    stockdb_mock.get_daily_ohlcv_cross_section.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: stockdb_mock)

    # 事务型伪 PG：未 commit 的 INSERT/UPDATE 在 rollback 时整体丢弃，精确复现 DML 阻塞后回滚语义。
    pg_lock = threading.Lock()
    committed_pg: dict[str, dict[str, dict[str, Any]]] = {}
    pg_insert_hook: dict[str, Any] = {"fn": None}
    pg_commit_events: list[tuple[str, str]] = []

    class _FakePgResult:
        def __init__(self, rows=None, rowcount=0):
            self._rows = list(rows or [])
            self.rowcount = rowcount

        def first(self):
            return self._rows[0] if self._rows else None

        def all(self):
            return list(self._rows)

        def fetchall(self):
            return list(self._rows)

        def mappings(self):
            rows = self._rows

            class _MapRes:
                def all(self_inner):
                    return list(rows)

            return _MapRes()

    class _FakePgSession:
        bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def __init__(self):
            self._staged: dict[str, dict[str, dict[str, Any]]] = {}
            self._staged_events: list[tuple[str, str]] = []

        def _merged_view(self, sym: str) -> dict[str, dict[str, Any]]:
            with pg_lock:
                view = {k: dict(v) for k, v in committed_pg.get(sym, {}).items()}
            for td, rec in self._staged.get(sym, {}).items():
                view[td] = dict(rec)
            return view

        def execute(self, stmt, params=None):
            sql = str(stmt)
            upper = " ".join(sql.split()).upper()
            if "PG_ADVISORY_XACT_LOCK" in upper:
                return _FakePgResult()
            if "FROM DAILY_BARS WHERE SYMBOL IN" in upper:
                syms = list((params or {}).get("symbols") or [])
                sd = str((params or {}).get("start_date") or "")
                ed = str((params or {}).get("end_date") or "")
                rows: list[Any] = []
                is_intraday = "SELECT SYMBOL, TRADE_DATE, OPEN," in upper
                for sym in syms:
                    for td, rec in sorted(self._merged_view(sym).items()):
                        if sd <= td <= ed:
                            if is_intraday:
                                rows.append(dict(rec))
                            else:
                                rows.append(
                                    (
                                        sym,
                                        td,
                                        rec["pct_change"],
                                        rec["amplitude"],
                                        rec["change"],
                                        rec["open"],
                                        rec["high"],
                                        rec["low"],
                                        rec["close"],
                                        rec["volume"],
                                        rec["amount"],
                                        rec["turnover_rate"],
                                    )
                                )
                return _FakePgResult(rows)
            if "FROM DAILY_BARS WHERE SYMBOL = :SYMBOL AND TRADE_DATE = :TRADE_DATE" in upper:
                sym = str((params or {}).get("symbol") or "")
                td = str((params or {}).get("trade_date") or "")
                rec = self._merged_view(sym).get(td)
                return _FakePgResult(
                    [
                        (
                            rec["high"],
                            rec["low"],
                            rec["close"],
                            rec["amplitude"],
                            rec["pct_change"],
                            rec["change"],
                        )
                    ]
                    if rec
                    else []
                )
            if "INSERT INTO DAILY_BARS" in upper:
                items = params if isinstance(params, list) else [params]
                for item in items:
                    sym = str(item["symbol"])
                    td = str(item["trade_date"])
                    self._staged.setdefault(sym, {})[td] = dict(item)
                    self._staged_events.append((sym, td))
                hook = pg_insert_hook["fn"]
                if hook is not None:
                    pg_insert_hook["fn"] = None
                    hook()
                return _FakePgResult(rowcount=len(items))
            if "UPDATE DAILY_BARS" in upper:
                sym = str((params or {}).get("symbol") or "")
                td = str((params or {}).get("trade_date") or "")
                rec = self._merged_view(sym).get(td)
                if rec is None:
                    return _FakePgResult(rowcount=0)
                if "PCT_CHANGE = NULL" in upper:
                    rec["pct_change"] = None
                    rec["amplitude"] = None
                    rec["change"] = None
                else:
                    rec["pct_change"] = params.get("pct_change")
                    rec["change"] = params.get("change")
                    if params.get("amplitude") is not None:
                        rec["amplitude"] = params.get("amplitude")
                self._staged.setdefault(sym, {})[td] = rec
                return _FakePgResult(rowcount=1)
            return _FakePgResult()

        def commit(self):
            with pg_lock:
                for sym, rows in self._staged.items():
                    dst = committed_pg.setdefault(sym, {})
                    for td, rec in rows.items():
                        dst[td] = dict(rec)
                pg_commit_events.extend(self._staged_events)
            self._staged.clear()
            self._staged_events.clear()

        def rollback(self):
            self._staged.clear()
            self._staged_events.clear()

        def close(self):
            self._staged.clear()
            self._staged_events.clear()

    monkeypatch.setattr(module, "SessionLocal", _FakePgSession)

    sina_bars_map: dict[str, pd.DataFrame] = {
        "600993": _bars_df(
            [
                ("2026-11-05", 11.10, 15000),
                ("2026-11-06", 11.25, 12300),
                ("2026-11-09", 11.40, 16000),
            ]
        ),
        "600994": _bars_df(
            [
                ("2026-11-05", 11.10, 15000),
                ("2026-11-06", 11.25, 12300),
                ("2026-11-09", 11.40, 16000),
            ]
        ),
        "600997": _bars_df(
            [
                ("2026-11-04", 11.00, 14000),
                ("2026-11-05", 11.10, 15000),
                ("2026-11-06", 11.25, 12300),
                ("2026-11-09", 11.40, 16000),
                ("2026-11-10", 11.60, 18000),
            ]
        ),
        "600989": _bars_df(
            [
                ("2026-11-05", 11.10, 15000),
                ("2026-11-06", 11.25, 12300),
                ("2026-11-09", 11.40, 16000),
            ]
        ),
        "600992": _bars_df(
            [
                ("2026-11-05", 11.10, 15000),
                ("2026-11-06", 11.25, 12300),
                ("2026-11-09", 11.40, 16000),
            ]
        ),
        "600999": _bars_df(
            [
                ("2026-11-05", 11.10, 15000),
                ("2026-11-06", 11.25, 12300),
                ("2026-11-09", 11.40, 16000),
            ]
        ),
    }
    slow_hook: dict[str, Any] = {"fn": None}

    def _make_bars():
        c = _ProviderCache()
        c._disk = rc
        b = module.BarsProvider(c)

        def _call_retry(fn, **kw):
            if fn is module.ak.tool_trade_date_hist_sina:
                raise TimeoutError("sina cal down")
            sym6 = str(kw.get("symbol") or "")[-6:]
            if sym6 == "600999" and slow_hook["fn"] is not None:
                hook = slow_hook["fn"]
                slow_hook["fn"] = None
                hook()
            df = sina_bars_map.get(sym6)
            if df is None:
                return pd.DataFrame()
            sd = str(kw.get("start_date") or "")
            ed = str(kw.get("end_date") or "")
            sd_iso = f"{sd[:4]}-{sd[4:6]}-{sd[6:8]}" if len(sd) == 8 else sd[:10]
            ed_iso = f"{ed[:4]}-{ed[4:6]}-{ed[6:8]}" if len(ed) == 8 else ed[:10]
            return df[(df["date"] >= sd_iso) & (df["date"] <= ed_iso)].copy()

        monkeypatch.setattr(b, "_call_with_retry", _call_retry)
        return b

    def _commit_cal(dates: list[str]) -> None:
        gm_cal_state["dates"] = list(dates)
        assert _make_bars().get_trade_calendar("2026-11-05", "2026-11-09").ok
        gm_cal_state["dates"] = []

    # A. 真实 PG INSERT 阻塞期间日历变为休市：事务提交前整笔回滚，零已提交行且保留合法 Redis 三行；
    #    真正重开后照常落库。
    _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])
    for sym in ("600993", "600994"):
        seed = _make_bars().get_daily_bars(
            sym, "2026-11-05", "2026-11-09", persist_to_db=False
        )
        assert len(seed.data) == 3 and committed_pg.get(sym, {}) == {}

    for sym, is_batch in (("600993", False), ("600994", True)):
        _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])
        pg_commit_events.clear()
        pg_insert_hook["fn"] = lambda: _commit_cal(["2026-11-05", "2026-11-09"])
        b_a = _make_bars()
        if not is_batch:
            r_a = b_a.get_daily_bars(sym, "2026-11-06", "2026-11-06")
            assert r_a.query_info["coverage_status"] == "verified_holiday"
        else:
            out_a, st_a = b_a.preload_runtime_daily_bars(
                [sym], "2026-11-06", "2026-11-06", max_workers=1
            )
            assert out_a == {} and st_a["calendar_status"] == "verified_holiday"
            assert st_a["ok"] == 0
        assert pg_commit_events == []
        assert committed_pg.get(sym, {}) == {}
        assert len(rc.get_daily_bars_partial(sym, "2026-11-05", "2026-11-09", "hfq")) == 3

    _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])
    for sym in ("600993", "600994"):
        r_reopen = _make_bars().get_daily_bars(sym, "2026-11-06", "2026-11-06")
        assert r_reopen.query_info["coverage_status"] == "verified_complete"
        assert "2026-11-06" in committed_pg.get(sym, {})

    # B. 保留合法五行存量，盘中策略历史视图在热/冷进程均按整池日历事实投影与同基准重算派生；
    #    来源不明的存量价剔除休市日后清空失效派生而不盲目重算。
    _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])
    seed_997 = _make_bars().get_daily_bars("600997", "2026-11-04", "2026-11-10")
    assert len(seed_997.data) == 5 and len(committed_pg["600997"]) == 5

    # 来源不明的旧存量对照（无 sina-v2 验证记录）
    committed_pg["600901"] = {
        td: dict(rec, symbol="600901")
        for td, rec in committed_pg["600997"].items()
    }

    def _run_strategy(bars_inst, sym: str):
        svc = SimpleNamespace(
            db=_FakePgSession(),
            provider=SimpleNamespace(bars=bars_inst),
        )
        frames = intraday_mod._get_intraday_daily_bars_for_tick(
            svc, [sym], start_date="2026-11-04", end_date="2026-11-10"
        )
        quote = SimpleNamespace(
            prev_close=11.60,
            open_price=11.62,
            high_price=11.72,
            low_price=11.50,
            last_price=11.65,
            volume=20000,
            amount=233000.0,
            turnover_rate=0.012,
            missing_price_fields=[],
        )
        return intraday_mod._build_intraday_daily_bars(
            svc, sym, "2026-11-04", "2026-11-11", quote, frames, prev_trade_date="2026-11-10"
        )

    intraday_mod._reset_intraday_day_caches_if_needed("2026-11-11")
    warm_bars = _make_bars()
    init_df = _run_strategy(warm_bars, "600997")
    assert list(init_df["date"]) == [
        "2026-11-04",
        "2026-11-05",
        "2026-11-06",
        "2026-11-09",
        "2026-11-10",
        "2026-11-11",
    ]
    mon_init = init_df[init_df["date"] == "2026-11-09"].iloc[0]
    assert abs(mon_init["pct_change"] - (11.4 / 11.25 - 1.0) * 100.0) < 1e-6

    # 另一进程确认 05→09（周五休市），热进程不先调 get_daily_bars 直接跑 tick 即刻剔除 06 并按 11.10 重算周一
    _commit_cal(["2026-11-05", "2026-11-09"])
    hot_closed = _run_strategy(warm_bars, "600997")
    assert list(hot_closed["date"]) == [
        "2026-11-04",
        "2026-11-05",
        "2026-11-09",
        "2026-11-10",
        "2026-11-11",
    ]
    mon_hc = hot_closed[hot_closed["date"] == "2026-11-09"].iloc[0]
    assert abs(mon_hc["pct_change"] - (11.4 / 11.1 - 1.0) * 100.0) < 1e-6
    assert abs(mon_hc["amplitude"] - (11.48 - 11.30) / 11.1 * 100.0) < 1e-6
    assert abs(mon_hc["change"] - 0.30) < 1e-6
    assert len(committed_pg["600997"]) == 5
    assert len(rc.get_daily_bars_partial("600997", "2026-11-04", "2026-11-10", "hfq")) == 5

    # 来源不明存量 600901：剔除 06 后清空 09 失效派生，不盲目当同基准算涨幅
    unverified_closed = _run_strategy(warm_bars, "600901")
    assert list(unverified_closed["date"]) == [
        "2026-11-04",
        "2026-11-05",
        "2026-11-09",
        "2026-11-10",
        "2026-11-11",
    ]
    mon_unv = unverified_closed[unverified_closed["date"] == "2026-11-09"].iloc[0]
    assert pd.isna(mon_unv["pct_change"]) and pd.isna(mon_unv["change"])

    # 模拟闭市期间 PG 周一派生更新为 +2.702703%，随后真正重开 05→06→09：
    # 热进程与全新冷进程首个策略帧均恢复 06 并按 11.25 得到 +1.333333%
    _make_bars().get_daily_bars("600997", "2026-11-04", "2026-11-10")
    assert abs(committed_pg["600997"]["2026-11-09"]["pct_change"] - (11.4 / 11.1 - 1.0) * 100.0) < 1e-6
    _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])
    hot_reopen = _run_strategy(warm_bars, "600997")
    assert list(hot_reopen["date"]) == [
        "2026-11-04",
        "2026-11-05",
        "2026-11-06",
        "2026-11-09",
        "2026-11-10",
        "2026-11-11",
    ]
    mon_hr = hot_reopen[hot_reopen["date"] == "2026-11-09"].iloc[0]
    assert abs(mon_hr["pct_change"] - (11.4 / 11.25 - 1.0) * 100.0) < 1e-6
    assert abs(mon_hr["change"] - 0.15) < 1e-6

    intraday_mod._reset_intraday_day_caches_if_needed("2026-11-12")
    intraday_mod._reset_intraday_day_caches_if_needed("2026-11-11")
    cold_reopen = _run_strategy(_make_bars(), "600997")
    assert list(cold_reopen["date"]) == [
        "2026-11-04",
        "2026-11-05",
        "2026-11-06",
        "2026-11-09",
        "2026-11-10",
        "2026-11-11",
    ]
    mon_cr = cold_reopen[cold_reopen["date"] == "2026-11-09"].iloc[0]
    assert abs(mon_cr["pct_change"] - (11.4 / 11.25 - 1.0) * 100.0) < 1e-6
    assert abs(mon_cr["change"] - 0.15) < 1e-6

    # C. 五票默认并发批量：前四票（GM/StockDB/新浪/合法缓存）在闭市 [05,09] 完成，
    #    第五票 600999 等待期间另一进程重开 [05,06,09]，首批即交付 5/5 三行完整且两备源不写库。
    _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])
    seed_992 = _make_bars().get_daily_bars(
        "600992", "2026-11-05", "2026-11-09", persist_to_db=False
    )
    assert len(seed_992.data) == 3

    _commit_cal(["2026-11-05", "2026-11-09"])
    batch_bars = _make_bars()
    reopen_done = threading.Event()

    def _slow_reopen():
        # 等待其余四个并发 worker 大概率完成后重开日历（串行/并发均触发批末重裁）
        reopen_done.wait(timeout=0.05)
        _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])

    slow_hook["fn"] = _slow_reopen
    syms = ["600964", "600965", "600989", "600992", "600999"]
    out_b1, st_b1 = batch_bars.preload_runtime_daily_bars(
        syms, "2026-11-05", "2026-11-09", max_workers=1
    )
    assert set(out_b1) == set(syms)
    for sym in syms:
        assert list(out_b1[sym]["date"]) == ["2026-11-05", "2026-11-06", "2026-11-09"]
    assert st_b1["ok"] == st_b1["coverage_verified_complete"] == 5
    assert st_b1["coverage_known_missing_dates"] == 0
    assert st_b1["degraded"] == 2
    assert st_b1["gm_fallback"] == 1 and st_b1["stockdb_price_fallback"] == 1
    assert {v["symbol"]: v["source"] for v in st_b1["degraded_fallback_symbols"]} == {
        "600964": "gm_provider",
        "600965": "stockdb",
    }
    for fb_sym in ("600964", "600965"):
        assert rc.get_daily_bars_partial(fb_sym, "2026-11-05", "2026-11-09", "hfq") is None
        assert committed_pg.get(fb_sym, {}) == {}
    for can_sym in ("600989", "600992", "600999"):
        assert sorted(committed_pg.get(can_sym, {}).keys()) == [
            "2026-11-05",
            "2026-11-06",
            "2026-11-09",
        ]
    out_b2, st_b2 = batch_bars.preload_runtime_daily_bars(
        syms, "2026-11-05", "2026-11-09", max_workers=1
    )
    assert st_b2["coverage_verified_complete"] == 5
    for sym in syms:
        assert list(out_b2[sym]["date"]) == ["2026-11-05", "2026-11-06", "2026-11-09"]


def test_r16_batch_non_clobber_sparse_recovery_and_intraday_pool_snapshot(monkeypatch):
    """R16 A/B/C/D：批末只补新增有效日不覆回已更正旧价、恢复原裁空有效源、热池感知同日价量更正与冻结单轮视图恒定往返。"""
    import threading
    from types import SimpleNamespace
    from typing import Any
    from unittest.mock import Mock

    import pandas as pd

    from app.services import paper_trading_intraday as intraday_mod
    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.data.redis_cache import MarketDataRedisCache

    class _CountingMiniRedis:
        def __init__(self):
            self.kv: dict[str, str] = {}
            self.hashes: dict[str, dict[str, str]] = {}
            self._lock = threading.Lock()
            self.pipe_exec_count = 0

        def get(self, k):
            with self._lock:
                return self.kv.get(k)

        def mget(self, keys):
            with self._lock:
                return [self.kv.get(k) for k in keys]

        def set(self, name, value, ex=None):
            with self._lock:
                self.kv[name] = value
                return True

        def setex(self, name, ttl, value):
            with self._lock:
                self.kv[name] = value
                return True

        def incr(self, k):
            with self._lock:
                v = int(self.kv.get(k, "0")) + 1
                self.kv[k] = str(v)
                return v

        def expire(self, k, ttl):
            return True

        def exists(self, k):
            with self._lock:
                return int(k in self.kv or k in self.hashes)

        def strlen(self, k):
            with self._lock:
                v = self.kv.get(k)
                if isinstance(v, bytes):
                    return len(v)
                return len(v.encode("utf-8")) if isinstance(v, str) else 0

        def hget(self, name, key):
            with self._lock:
                return self.hashes.get(name, {}).get(key)

        def hmget(self, name, keys):
            with self._lock:
                h = self.hashes.get(name, {})
                return [h.get(k) for k in keys]

        def hstrlen(self, name, key):
            with self._lock:
                v = self.hashes.get(name, {}).get(key)
                if isinstance(v, bytes):
                    return len(v)
                return len(v.encode("utf-8")) if isinstance(v, str) else 0

        def hgetall(self, name):
            with self._lock:
                return dict(self.hashes.get(name, {}))

        def hset(self, name, mapping=None, **kw):
            with self._lock:
                h = self.hashes.setdefault(name, {})
                data = dict(mapping or {})
                data.update(kw)
                for fk, fv in data.items():
                    h[fk] = fv
                return len(data)

        def pipeline(self, transaction=True):
            client = self

            class _Pipe:
                def __init__(self):
                    self._watched: dict[str, Any] = {}
                    self._queued: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
                    self._in_multi = False

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return False

                def _snap(self, k):
                    return (client.kv.get(k), dict(client.hashes.get(k, {})))

                def watch(self, *keys):
                    with client._lock:
                        self._watched = {k: self._snap(k) for k in keys}

                def unwatch(self):
                    self._watched = {}

                def reset(self):
                    self._watched = {}
                    self._queued = []
                    self._in_multi = False

                def _call_or_queue(self, name, *args, **kwargs):
                    if self._in_multi or not self._watched:
                        self._queued.append((name, args, kwargs))
                        return self
                    return getattr(client, name)(*args, **kwargs)

                def get(self, k):
                    return self._call_or_queue("get", k)

                def mget(self, keys):
                    return self._call_or_queue("mget", keys)

                def set(self, name, value, ex=None):
                    return self._call_or_queue("set", name, value, ex=ex)

                def setex(self, name, ttl, value):
                    return self._call_or_queue("setex", name, ttl, value)

                def incr(self, name):
                    return self._call_or_queue("incr", name)

                def exists(self, name):
                    return self._call_or_queue("exists", name)

                def strlen(self, name):
                    return self._call_or_queue("strlen", name)

                def expire(self, name, ttl):
                    return self._call_or_queue("expire", name, ttl)

                def hget(self, name, key):
                    return self._call_or_queue("hget", name, key)

                def hmget(self, name, keys):
                    return self._call_or_queue("hmget", name, keys)

                def hstrlen(self, name, key):
                    return self._call_or_queue("hstrlen", name, key)

                def hgetall(self, name):
                    return self._call_or_queue("hgetall", name)

                def hset(self, name, mapping=None, **kw):
                    return self._call_or_queue("hset", name, mapping=mapping, **kw)

                def multi(self):
                    self._in_multi = True
                    self._queued = []

                def execute(self):
                    import redis as redis_pkg

                    client.pipe_exec_count += 1
                    with client._lock:
                        for k, old in self._watched.items():
                            if self._snap(k) != old:
                                self.reset()
                                raise redis_pkg.WatchError("watched key changed")
                    results = [
                        getattr(client, op)(*args, **kw)
                        for op, args, kw in self._queued
                    ]
                    self.reset()
                    return results

            return _Pipe()

    mini = _CountingMiniRedis()
    rc = MarketDataRedisCache.__new__(MarketDataRedisCache)
    rc._client = mini
    rc._ttl_static = 604800
    rc._ttl_daily_bars = 86400
    rc._op_local = module.threading.local()

    def _bars_df(rows: list[tuple[str, float, int]]) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "date": d,
                    "open": close,
                    "high": round(close + 0.08, 2),
                    "low": round(close - 0.10, 2),
                    "close": close,
                    "volume": vol,
                    "amount": close * vol,
                    "turnover_rate": 0.012,
                }
                for d, close, vol in rows
            ]
        )

    gm_cal_state: dict[str, list[str]] = {"dates": []}
    gm_bars_map: dict[str, pd.DataFrame] = {
        "600964": _bars_df(
            [
                ("2026-11-05", 8.00, 10000),
                ("2026-11-06", 8.10, 10000),
                ("2026-11-09", 8.20, 10000),
            ]
        )
    }
    stockdb_bars_map: dict[str, pd.DataFrame] = {
        "600965": _bars_df(
            [
                ("2026-11-05", 6.00, 15000),
                ("2026-11-06", 6.10, 15000),
                ("2026-11-09", 6.20, 15000),
            ]
        )
    }
    gm_mock = Mock()
    gm_mock.get_trade_calendar.side_effect = lambda sd, ed, exchange="SSE": (
        ProviderResult(
            ProviderStatus.OK,
            [d for d in gm_cal_state["dates"] if sd <= d <= ed],
            {"source": "gm_provider"},
        )
        if [d for d in gm_cal_state["dates"] if sd <= d <= ed]
        else ProviderResult(ProviderStatus.MISSING_DATA)
    )
    gm_mock.get_daily_bars.side_effect = lambda sym, sd, ed, adj="hfq": (
        ProviderResult(
            ProviderStatus.OK,
            gm_bars_map[sym][
                (gm_bars_map[sym]["date"] >= sd) & (gm_bars_map[sym]["date"] <= ed)
            ].copy(),
            {"source": "gm_provider"},
        )
        if sym in gm_bars_map
        else ProviderResult(ProviderStatus.MISSING_DATA)
    )
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)

    stockdb_mock = Mock()
    stockdb_mock.get_daily_bars.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    stockdb_mock.get_daily_bars_hfq.side_effect = lambda sym, sd, ed: (
        ProviderResult(
            ProviderStatus.OK,
            stockdb_bars_map[sym][
                (stockdb_bars_map[sym]["date"] >= sd)
                & (stockdb_bars_map[sym]["date"] <= ed)
            ].copy(),
            {"source": "stockdb"},
        )
        if sym in stockdb_bars_map
        else ProviderResult(ProviderStatus.MISSING_DATA)
    )
    stockdb_mock.get_daily_ohlcv_cross_section.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: stockdb_mock)

    pg_lock = threading.Lock()
    committed_pg: dict[str, dict[str, dict[str, Any]]] = {}

    class _FakePgResult:
        def __init__(self, rows=None, rowcount=0):
            self._rows = list(rows or [])
            self.rowcount = rowcount

        def first(self):
            return self._rows[0] if self._rows else None

        def all(self):
            return list(self._rows)

        def fetchall(self):
            return list(self._rows)

        def mappings(self):
            rows = self._rows

            class _MapRes:
                def all(self_inner):
                    return list(rows)

            return _MapRes()

    class _FakePgSession:
        bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def __init__(self):
            self._staged: dict[str, dict[str, dict[str, Any]]] = {}

        def _merged_view(self, sym: str) -> dict[str, dict[str, Any]]:
            with pg_lock:
                view = {k: dict(v) for k, v in committed_pg.get(sym, {}).items()}
            for td, rec in self._staged.get(sym, {}).items():
                view[td] = dict(rec)
            return view

        def execute(self, stmt, params=None):
            sql = str(stmt)
            upper = " ".join(sql.split()).upper()
            if "PG_ADVISORY_XACT_LOCK" in upper:
                return _FakePgResult()
            if "FROM DAILY_BARS WHERE SYMBOL IN" in upper:
                syms = list((params or {}).get("symbols") or [])
                sd = str((params or {}).get("start_date") or "")
                ed = str((params or {}).get("end_date") or "")
                rows: list[Any] = []
                is_intraday = "SELECT SYMBOL, TRADE_DATE, OPEN," in upper
                for sym in syms:
                    for td, rec in sorted(self._merged_view(sym).items()):
                        if sd <= td <= ed:
                            if is_intraday:
                                rows.append(dict(rec))
                            else:
                                rows.append(
                                    (
                                        sym,
                                        td,
                                        rec["pct_change"],
                                        rec["amplitude"],
                                        rec["change"],
                                        rec["open"],
                                        rec["high"],
                                        rec["low"],
                                        rec["close"],
                                        rec["volume"],
                                        rec["amount"],
                                        rec["turnover_rate"],
                                    )
                                )
                return _FakePgResult(rows)
            if "FROM DAILY_BARS WHERE SYMBOL = :SYMBOL AND TRADE_DATE = :TRADE_DATE" in upper:
                sym = str((params or {}).get("symbol") or "")
                td = str((params or {}).get("trade_date") or "")
                rec = self._merged_view(sym).get(td)
                return _FakePgResult(
                    [
                        (
                            rec["high"],
                            rec["low"],
                            rec["close"],
                            rec["amplitude"],
                            rec["pct_change"],
                            rec["change"],
                        )
                    ]
                    if rec
                    else []
                )
            if "INSERT INTO DAILY_BARS" in upper:
                items = params if isinstance(params, list) else [params]
                for item in items:
                    sym = str(item["symbol"])
                    td = str(item["trade_date"])
                    self._staged.setdefault(sym, {})[td] = dict(item)
                return _FakePgResult(rowcount=len(items))
            if "UPDATE DAILY_BARS" in upper:
                sym = str((params or {}).get("symbol") or "")
                td = str((params or {}).get("trade_date") or "")
                rec = self._merged_view(sym).get(td)
                if rec is None:
                    return _FakePgResult(rowcount=0)
                if "PCT_CHANGE = NULL" in upper:
                    rec["pct_change"] = None
                    rec["amplitude"] = None
                    rec["change"] = None
                else:
                    rec["pct_change"] = params.get("pct_change")
                    rec["change"] = params.get("change")
                    if params.get("amplitude") is not None:
                        rec["amplitude"] = params.get("amplitude")
                self._staged.setdefault(sym, {})[td] = rec
                return _FakePgResult(rowcount=1)
            return _FakePgResult()

        def commit(self):
            with pg_lock:
                for sym, rows in self._staged.items():
                    dst = committed_pg.setdefault(sym, {})
                    for td, rec in rows.items():
                        dst[td] = dict(rec)
            self._staged.clear()

        def rollback(self):
            self._staged.clear()

        def close(self):
            self._staged.clear()

    monkeypatch.setattr(module, "SessionLocal", _FakePgSession)

    base_5_rows = [
        ("2026-11-04", 11.00, 14000),
        ("2026-11-05", 11.10, 15000),
        ("2026-11-06", 11.25, 12300),
        ("2026-11-09", 11.40, 16000),
        ("2026-11-10", 11.60, 18000),
    ]
    sina_bars_map: dict[str, pd.DataFrame] = {
        "600985": _bars_df([("2026-11-06", 7.25, 12300)]),
        "600989": _bars_df(
            [
                ("2026-11-05", 11.10, 15000),
                ("2026-11-06", 11.25, 12300),
                ("2026-11-09", 11.40, 16000),
            ]
        ),
        "600992": _bars_df(
            [
                ("2026-11-05", 11.10, 15000),
                ("2026-11-06", 11.25, 12300),
                ("2026-11-09", 11.40, 16000),
            ]
        ),
        "600999": _bars_df(
            [
                ("2026-11-05", 11.10, 15000),
                ("2026-11-06", 11.25, 12300),
                ("2026-11-09", 11.40, 16000),
            ]
        ),
        "600997": _bars_df(base_5_rows),
        **{str(601301 + i): _bars_df(base_5_rows) for i in range(8)},
    }
    slow_hook: dict[str, Any] = {"fn": None}

    def _make_bars():
        c = _ProviderCache()
        c._disk = rc
        b = module.BarsProvider(c)

        def _call_retry(fn, **kw):
            if fn is module.ak.tool_trade_date_hist_sina:
                raise TimeoutError("sina cal down")
            sym6 = str(kw.get("symbol") or "")[-6:]
            if sym6 == "600999" and slow_hook["fn"] is not None:
                hook = slow_hook["fn"]
                slow_hook["fn"] = None
                hook()
            df = sina_bars_map.get(sym6)
            if df is None:
                return pd.DataFrame()
            sd = str(kw.get("start_date") or "")
            ed = str(kw.get("end_date") or "")
            sd_iso = f"{sd[:4]}-{sd[4:6]}-{sd[6:8]}" if len(sd) == 8 else sd[:10]
            ed_iso = f"{ed[:4]}-{ed[4:6]}-{ed[6:8]}" if len(ed) == 8 else ed[:10]
            return df[(df["date"] >= sd_iso) & (df["date"] <= ed_iso)].copy()

        monkeypatch.setattr(b, "_call_with_retry", _call_retry)
        return b

    def _commit_cal(dates: list[str]) -> None:
        gm_cal_state["dates"] = list(dates)
        assert _make_bars().get_trade_calendar("2026-11-05", "2026-11-09").ok
        gm_cal_state["dates"] = []

    # A & B: 6 票批量启动于闭市 [05,09]；前五票完成后，另一进程更正 600989 周一为 11.72/28765，
    # 随后重开 [05,06,09]。首批必须：(A) 600989 补周五且保留周一 11.72/28765（PG 派生 +4.177778%）；
    # (B) 600985 从原裁空恢复交 06=7.25/12300 并报缺 05/09，两备源保持降级且零落库。
    _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])
    assert len(_make_bars().get_daily_bars("600992", "2026-11-05", "2026-11-09", persist_to_db=False).data) == 3

    _commit_cal(["2026-11-05", "2026-11-09"])
    batch_bars = _make_bars()

    def _amend_and_reopen():
        rc.put_daily_bars(
            "600989", "hfq", _bars_df([("2026-11-09", 11.72, 28765)])
        )
        amend_res = _make_bars().get_daily_bars("600989", "2026-11-09", "2026-11-09")
        assert amend_res.ok and float(amend_res.data["close"].iloc[0]) == 11.72
        assert committed_pg["600989"]["2026-11-09"]["close"] == 11.72
        _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])

    slow_hook["fn"] = _amend_and_reopen
    syms6 = ["600964", "600965", "600985", "600989", "600992", "600999"]
    out1, st1 = batch_bars.preload_runtime_daily_bars(
        syms6, "2026-11-05", "2026-11-09", max_workers=1
    )
    assert set(out1) == set(syms6)
    assert st1["ok"] == 6 and st1["missing"] == 0 and st1["error"] == 0
    assert st1["coverage_verified_complete"] == 5 and st1["coverage_known_missing_dates"] == 1
    assert {
        item["symbol"]: item["missing_trade_dates"]
        for item in st1["known_missing_dates_symbols"]
    } == {"600985": ["2026-11-05", "2026-11-09"]}
    # A: 600989 周一保留 11.72/28765，PG 派生以 11.25 为前收
    df_989 = out1["600989"]
    assert list(df_989["date"]) == ["2026-11-05", "2026-11-06", "2026-11-09"]
    assert float(df_989[df_989["date"] == "2026-11-09"]["close"].iloc[0]) == 11.72
    assert int(df_989[df_989["date"] == "2026-11-09"]["volume"].iloc[0]) == 28765
    pg_989_mon = committed_pg["600989"]["2026-11-09"]
    assert pg_989_mon["close"] == 11.72 and pg_989_mon["volume"] == 28765
    assert abs(pg_989_mon["pct_change"] - (11.72 / 11.25 - 1.0) * 100.0) < 1e-6
    assert abs(pg_989_mon["amplitude"] - 0.18 / 11.25 * 100.0) < 1e-6
    assert abs(pg_989_mon["change"] - 0.47) < 1e-6
    rd_989 = rc.get_daily_bars_partial("600989", "2026-11-05", "2026-11-09", "hfq")
    assert float(rd_989[rd_989["date"] == "2026-11-09"]["close"].iloc[0]) == 11.72
    # B: 600985 仅含周五 7.25/12300，PG/Redis 同值；两备源零落库
    assert list(out1["600985"]["date"]) == ["2026-11-06"]
    assert float(out1["600985"]["close"].iloc[0]) == 7.25
    assert list(committed_pg["600985"].keys()) == ["2026-11-06"]
    assert committed_pg["600985"]["2026-11-06"]["close"] == 7.25
    for fb_sym in ("600964", "600965"):
        assert committed_pg.get(fb_sym, {}) == {}
        assert rc.get_daily_bars_partial(fb_sym, "2026-11-05", "2026-11-09", "hfq") is None

    # C: 热策略在日历未变下感知 600997 周一由 11.40/16000 更正为 11.55/21500，
    # 并在闭市/重开以及 PG 暂时滞后恢复下保持准确。
    _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])
    assert len(_make_bars().get_daily_bars("600997", "2026-11-04", "2026-11-10").data) == 5

    qt = SimpleNamespace(
        prev_close=11.60,
        open_price=11.62,
        high_price=11.72,
        low_price=11.50,
        last_price=11.65,
        volume=20000,
        amount=233000.0,
        turnover_rate=0.012,
        missing_price_fields=[],
    )

    def _run_pool(bars_inst, mems: list[str]):
        svc = SimpleNamespace(db=_FakePgSession(), provider=SimpleNamespace(bars=bars_inst))
        pool_view = intraday_mod._get_intraday_daily_bars_for_tick(
            svc, mems, start_date="2026-09-12", end_date="2026-11-10"
        )
        return svc, pool_view

    intraday_mod._reset_intraday_day_caches_if_needed("2026-11-11")
    warm_bars = _make_bars()
    svc_w, f0 = _run_pool(warm_bars, ["600997"])
    d0 = intraday_mod._build_intraday_daily_bars(
        svc_w, "600997", "2026-09-12", "2026-11-11", qt, f0, prev_trade_date="2026-11-10"
    )
    assert float(d0[d0["date"] == "2026-11-09"]["close"].iloc[0]) == 11.40

    # 另一进程改 600997 周一为 11.55/21500（日历未变）
    rc.put_daily_bars("600997", "hfq", _bars_df([("2026-11-09", 11.55, 21500)]))
    assert _make_bars().get_daily_bars("600997", "2026-11-09", "2026-11-09").ok
    svc_w, f1 = _run_pool(warm_bars, ["600997"])
    d1 = intraday_mod._build_intraday_daily_bars(
        svc_w, "600997", "2026-09-12", "2026-11-11", qt, f1, prev_trade_date="2026-11-10"
    )
    m1 = d1[d1["date"] == "2026-11-09"].iloc[0]
    assert float(m1["close"]) == 11.55 and int(m1["volume"]) == 21500
    assert abs(float(m1["pct_change"]) - (11.55 / 11.25 - 1.0) * 100.0) < 1e-6

    # 随后闭市 05→09：热策略以 11.10→11.55 算 +4.054054%
    _commit_cal(["2026-11-05", "2026-11-09"])
    svc_w, f2 = _run_pool(warm_bars, ["600997"])
    d2 = intraday_mod._build_intraday_daily_bars(
        svc_w, "600997", "2026-09-12", "2026-11-11", qt, f2, prev_trade_date="2026-11-10"
    )
    assert "2026-11-06" not in list(d2["date"])
    m2 = d2[d2["date"] == "2026-11-09"].iloc[0]
    assert abs(float(m2["pct_change"]) - (11.55 / 11.10 - 1.0) * 100.0) < 1e-6

    # 再重开 05→06→09：恢复 06 且周一回到 +2.666667%
    _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])
    svc_w, f3 = _run_pool(warm_bars, ["600997"])
    d3 = intraday_mod._build_intraday_daily_bars(
        svc_w, "600997", "2026-09-12", "2026-11-11", qt, f3, prev_trade_date="2026-11-10"
    )
    m3 = d3[d3["date"] == "2026-11-09"].iloc[0]
    assert abs(float(m3["pct_change"]) - (11.55 / 11.25 - 1.0) * 100.0) < 1e-6

    # PG 暂时写失败滞后对照：Redis 已有 11.58 但 PG 仍是 11.55 时不把新令牌贴到旧 PG 帧，PG 追平后下轮自动生效
    rc.put_daily_bars("600997", "hfq", _bars_df([("2026-11-09", 11.58, 22000)]))
    assert _make_bars().get_daily_bars(
        "600997", "2026-11-09", "2026-11-09", persist_to_db=False
    ).ok
    _run_pool(warm_bars, ["600997"])
    assert intraday_mod._intraday_bars_day_cache["frame_bar_revs"].get("600997") is None
    assert _make_bars().get_daily_bars("600997", "2026-11-09", "2026-11-09").ok
    svc_w, f4 = _run_pool(warm_bars, ["600997"])
    d4 = intraday_mod._build_intraday_daily_bars(
        svc_w, "600997", "2026-09-12", "2026-11-11", qt, f4, prev_trade_date="2026-11-10"
    )
    assert float(d4[d4["date"] == "2026-11-09"]["close"].iloc[0]) == 11.58

    # D: 同一轮两只股票冻结同一视图，半途休市第二只仍一致，下一轮两只均切休市；
    # 稳定热池 1/4/8 只股票的 Redis 管道往返恒定为 1 次。
    pool_syms = [str(601301 + i) for i in range(8)]
    for ps in pool_syms:
        assert len(_make_bars().get_daily_bars(ps, "2026-11-04", "2026-11-10").data) == 5

    intraday_mod._reset_intraday_day_caches_if_needed("2026-11-12")
    intraday_mod._reset_intraday_day_caches_if_needed("2026-11-11")
    pool_bars = _make_bars()
    # 先预热 8 只，再测 1/4/8 稳定热池的管道发送次数恒定
    svc_p, _ = _run_pool(pool_bars, pool_syms)
    exec_counts: list[int] = []
    for n_sz in (1, 4, 8):
        mini.pipe_exec_count = 0
        svc_p, pv = _run_pool(pool_bars, pool_syms[:n_sz])
        for ps in pool_syms[:n_sz]:
            df_p = intraday_mod._build_intraday_daily_bars(
                svc_p, ps, "2026-09-12", "2026-11-11", qt, pv, prev_trade_date="2026-11-10"
            )
            assert df_p is not None and len(df_p) == 6
        exec_counts.append(mini.pipe_exec_count)
    assert exec_counts == [1, 1, 1]

    # 同轮半途切休市：第一只与第二只同用冻结视图，下一轮两只一起切休市
    svc_p, frozen_two = _run_pool(pool_bars, pool_syms[:2])
    first_df = intraday_mod._build_intraday_daily_bars(
        svc_p, pool_syms[0], "2026-09-12", "2026-11-11", qt, frozen_two, prev_trade_date="2026-11-10"
    )
    _commit_cal(["2026-11-05", "2026-11-09"])
    second_df = intraday_mod._build_intraday_daily_bars(
        svc_p, pool_syms[1], "2026-09-12", "2026-11-11", qt, frozen_two, prev_trade_date="2026-11-10"
    )
    assert "2026-11-06" in list(first_df["date"])
    assert "2026-11-06" in list(second_df["date"])
    assert abs(float(first_df[first_df["date"] == "2026-11-09"]["pct_change"].iloc[0]) - (11.4 / 11.25 - 1.0) * 100.0) < 1e-6
    assert abs(float(second_df[second_df["date"] == "2026-11-09"]["pct_change"].iloc[0]) - (11.4 / 11.25 - 1.0) * 100.0) < 1e-6

    svc_p, next_two = _run_pool(pool_bars, pool_syms[:2])
    for ps in pool_syms[:2]:
        nxt = intraday_mod._build_intraday_daily_bars(
            svc_p, ps, "2026-09-12", "2026-11-11", qt, next_two, prev_trade_date="2026-11-10"
        )
        assert "2026-11-06" not in list(nxt["date"])
        assert abs(float(nxt[nxt["date"] == "2026-11-09"]["pct_change"].iloc[0]) - (11.4 / 11.10 - 1.0) * 100.0) < 1e-6


def test_r17_intraday_all_seven_fields_and_prepared_pool_freeze(monkeypatch):
    """R17 A/B：全部 7 个持久源字段未追平前不认领新版本；备池统一补齐空库/缺尾/重开缺日/只读备源并冻结消费，稳定备源热池近似恒定往返且短 TTL 可过期。"""
    import threading
    from types import SimpleNamespace
    from typing import Any
    from unittest.mock import Mock

    import pandas as pd

    from app.services import paper_trading_intraday as intraday_mod
    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.data.redis_cache import MarketDataRedisCache

    class _CountingMiniRedis:
        def __init__(self):
            self._lock = threading.RLock()
            self.kv: dict[str, Any] = {}
            self.hashes: dict[str, dict[str, Any]] = {}
            self.pipe_exec_count = 0
            self.direct_op_count = 0

        def get(self, k):
            with self._lock:
                self.direct_op_count += 1
                return self.kv.get(k)

        def mget(self, keys):
            with self._lock:
                self.direct_op_count += 1
                return [self.kv.get(k) for k in keys]

        def set(self, name, value, ex=None):
            with self._lock:
                self.direct_op_count += 1
                self.kv[name] = value
                return True

        def setex(self, name, ttl, value):
            with self._lock:
                self.direct_op_count += 1
                self.kv[name] = value
                return True

        def incr(self, k):
            with self._lock:
                self.direct_op_count += 1
                v = int(self.kv.get(k, "0")) + 1
                self.kv[k] = str(v)
                return v

        def exists(self, k):
            with self._lock:
                self.direct_op_count += 1
                return int(k in self.kv or k in self.hashes)

        def strlen(self, k):
            with self._lock:
                self.direct_op_count += 1
                v = self.kv.get(k)
                if v is None:
                    return 0
                return len(v if isinstance(v, (bytes, bytearray)) else str(v).encode())

        def expire(self, k, ttl):
            return True

        def hget(self, name, key):
            with self._lock:
                self.direct_op_count += 1
                return self.hashes.get(name, {}).get(key)

        def hmget(self, name, keys):
            with self._lock:
                self.direct_op_count += 1
                h = self.hashes.get(name, {})
                return [h.get(k) for k in keys]

        def hstrlen(self, name, key):
            with self._lock:
                self.direct_op_count += 1
                v = self.hashes.get(name, {}).get(key)
                if v is None:
                    return 0
                return len(v if isinstance(v, (bytes, bytearray)) else str(v).encode())

        def hgetall(self, name):
            with self._lock:
                self.direct_op_count += 1
                return dict(self.hashes.get(name, {}))

        def hset(self, name, mapping=None, **kw):
            with self._lock:
                self.direct_op_count += 1
                h = self.hashes.setdefault(name, {})
                data = dict(mapping or {})
                data.update(kw)
                for fk, fv in data.items():
                    h[fk] = fv
                return len(data)

        def pipeline(self, transaction=True):
            client = self

            class _Pipe:
                def __init__(self):
                    self._watched: dict[str, Any] = {}
                    self._queued: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
                    self._in_multi = False

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return False

                def _snap(self, k):
                    return (client.kv.get(k), dict(client.hashes.get(k, {})))

                def watch(self, *keys):
                    with client._lock:
                        self._watched = {k: self._snap(k) for k in keys}

                def unwatch(self):
                    self._watched = {}

                def reset(self):
                    self._watched = {}
                    self._queued = []
                    self._in_multi = False

                def _call_or_queue(self, name, *args, **kwargs):
                    if self._in_multi or not self._watched:
                        self._queued.append((name, args, kwargs))
                        return self
                    return getattr(client, name)(*args, **kwargs)

                def get(self, k):
                    return self._call_or_queue("get", k)

                def mget(self, keys):
                    return self._call_or_queue("mget", keys)

                def set(self, name, value, ex=None):
                    return self._call_or_queue("set", name, value, ex=ex)

                def setex(self, name, ttl, value):
                    return self._call_or_queue("setex", name, ttl, value)

                def incr(self, name):
                    return self._call_or_queue("incr", name)

                def exists(self, name):
                    return self._call_or_queue("exists", name)

                def strlen(self, name):
                    return self._call_or_queue("strlen", name)

                def expire(self, name, ttl):
                    return self._call_or_queue("expire", name, ttl)

                def hget(self, name, key):
                    return self._call_or_queue("hget", name, key)

                def hmget(self, name, keys):
                    return self._call_or_queue("hmget", name, keys)

                def hstrlen(self, name, key):
                    return self._call_or_queue("hstrlen", name, key)

                def hgetall(self, name):
                    return self._call_or_queue("hgetall", name)

                def hset(self, name, mapping=None, **kw):
                    return self._call_or_queue("hset", name, mapping=mapping, **kw)

                def multi(self):
                    self._in_multi = True
                    self._queued = []

                def execute(self):
                    import redis as redis_pkg

                    client.pipe_exec_count += 1
                    with client._lock:
                        for k, old in self._watched.items():
                            if self._snap(k) != old:
                                self.reset()
                                raise redis_pkg.WatchError("watched key changed")
                    before_direct = client.direct_op_count
                    results = [
                        getattr(client, op)(*args, **kw)
                        for op, args, kw in self._queued
                    ]
                    client.direct_op_count = before_direct
                    self.reset()
                    return results

            return _Pipe()

    mini = _CountingMiniRedis()
    rc = MarketDataRedisCache.__new__(MarketDataRedisCache)
    rc._client = mini
    rc._ttl_static = 604800
    rc._ttl_daily_bars = 86400
    rc._op_local = module.threading.local()

    def _bars_df(rows: list[tuple[str, float, int]]) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "date": d,
                    "open": close,
                    "high": round(close + 0.08, 2),
                    "low": round(close - 0.10, 2),
                    "close": close,
                    "volume": vol,
                    "amount": float(close * vol),
                    "turnover_rate": 0.012,
                }
                for d, close, vol in rows
            ]
        )

    base_5 = [
        ("2026-11-04", 11.00, 14000),
        ("2026-11-05", 11.10, 15000),
        ("2026-11-06", 11.25, 12300),
        ("2026-11-09", 11.40, 16000),
        ("2026-11-10", 11.60, 18000),
    ]
    gm_5 = [
        ("2026-11-04", 7.90, 10000),
        ("2026-11-05", 8.00, 10000),
        ("2026-11-06", 8.10, 10000),
        ("2026-11-09", 8.20, 10000),
        ("2026-11-10", 8.30, 10000),
    ]
    sdb_5 = [
        ("2026-11-04", 5.90, 15000),
        ("2026-11-05", 6.00, 15000),
        ("2026-11-06", 6.10, 15000),
        ("2026-11-09", 6.20, 15000),
        ("2026-11-10", 6.30, 15000),
    ]

    gm_cal_state: dict[str, list[str]] = {"dates": []}
    source_call_count = {"n": 0}
    mid_prep_hook: dict[str, Any] = {"fn": None}

    gm_mock = Mock()
    gm_mock.get_trade_calendar.side_effect = lambda sd, ed, exchange="SSE": (
        ProviderResult(
            ProviderStatus.OK,
            [d for d in gm_cal_state["dates"] if sd <= d <= ed],
            {"source": "gm_provider"},
        )
        if [d for d in gm_cal_state["dates"] if sd <= d <= ed]
        else ProviderResult(ProviderStatus.MISSING_DATA)
    )

    def _gm_bars(sym, sd, ed, adj="hfq"):
        if sym != "600964":
            return ProviderResult(ProviderStatus.MISSING_DATA)
        source_call_count["n"] += 1
        df = _bars_df(gm_5)
        sub = df[(df["date"] >= sd) & (df["date"] <= ed)].copy()
        return ProviderResult(ProviderStatus.OK, sub, {"source": "gm_provider"})

    gm_mock.get_daily_bars.side_effect = _gm_bars
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)

    stockdb_mock = Mock()
    stockdb_mock.get_daily_bars.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )

    def _sdb_hfq(sym, sd, ed):
        if sym != "600965":
            return ProviderResult(ProviderStatus.MISSING_DATA)
        source_call_count["n"] += 1
        if mid_prep_hook["fn"] is not None:
            hook = mid_prep_hook["fn"]
            mid_prep_hook["fn"] = None
            hook()
        df = _bars_df(sdb_5)
        sub = df[(df["date"] >= sd) & (df["date"] <= ed)].copy()
        return ProviderResult(ProviderStatus.OK, sub, {"source": "stockdb"})

    stockdb_mock.get_daily_bars_hfq.side_effect = _sdb_hfq
    stockdb_mock.get_daily_ohlcv_cross_section.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: stockdb_mock)

    pg_lock = threading.Lock()
    committed_pg: dict[str, dict[str, dict[str, Any]]] = {}
    pg_select_count = {"n": 0}

    class _FakePgResult:
        def __init__(self, rows=None, rowcount=0):
            self._rows = list(rows or [])
            self.rowcount = rowcount

        def first(self):
            return self._rows[0] if self._rows else None

        def all(self):
            return list(self._rows)

        def fetchall(self):
            return list(self._rows)

        def mappings(self):
            rows = self._rows

            class _MapRes:
                def all(self_inner):
                    return list(rows)

            return _MapRes()

    class _FakePgSession:
        bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def __init__(self):
            self._staged: dict[str, dict[str, dict[str, Any]]] = {}

        def _merged_view(self, sym: str) -> dict[str, dict[str, Any]]:
            with pg_lock:
                view = {k: dict(v) for k, v in committed_pg.get(sym, {}).items()}
            for td, rec in self._staged.get(sym, {}).items():
                view[td] = dict(rec)
            return view

        def execute(self, stmt, params=None):
            upper = " ".join(str(stmt).split()).upper()
            if "PG_ADVISORY_XACT_LOCK" in upper:
                return _FakePgResult()
            if "FROM DAILY_BARS WHERE SYMBOL IN" in upper:
                pg_select_count["n"] += 1
                syms = list((params or {}).get("symbols") or [])
                sd = str((params or {}).get("start_date") or "")
                ed = str((params or {}).get("end_date") or "")
                rows: list[Any] = []
                is_intraday = "SELECT SYMBOL, TRADE_DATE, OPEN," in upper
                for sym in syms:
                    for td, rec in sorted(self._merged_view(sym).items()):
                        if sd <= td <= ed:
                            if is_intraday:
                                rows.append(dict(rec))
                            else:
                                rows.append(
                                    (
                                        sym,
                                        td,
                                        rec["pct_change"],
                                        rec["amplitude"],
                                        rec["change"],
                                        rec["open"],
                                        rec["high"],
                                        rec["low"],
                                        rec["close"],
                                        rec["volume"],
                                        rec["amount"],
                                        rec["turnover_rate"],
                                    )
                                )
                return _FakePgResult(rows)
            if "FROM DAILY_BARS WHERE SYMBOL = :SYMBOL AND TRADE_DATE = :TRADE_DATE" in upper:
                sym = str((params or {}).get("symbol") or "")
                td = str((params or {}).get("trade_date") or "")
                rec = self._merged_view(sym).get(td)
                return _FakePgResult(
                    [
                        (
                            rec["high"],
                            rec["low"],
                            rec["close"],
                            rec["amplitude"],
                            rec["pct_change"],
                            rec["change"],
                        )
                    ]
                    if rec
                    else []
                )
            if "INSERT INTO DAILY_BARS" in upper:
                items = params if isinstance(params, list) else [params]
                for item in items:
                    sym = str(item["symbol"])
                    td = str(item["trade_date"])
                    self._staged.setdefault(sym, {})[td] = dict(item)
                return _FakePgResult(rowcount=len(items))
            if "UPDATE DAILY_BARS" in upper:
                sym = str((params or {}).get("symbol") or "")
                td = str((params or {}).get("trade_date") or "")
                rec = self._merged_view(sym).get(td)
                if rec is None:
                    return _FakePgResult(rowcount=0)
                if "PCT_CHANGE = NULL" in upper:
                    rec["pct_change"] = None
                    rec["amplitude"] = None
                    rec["change"] = None
                else:
                    rec["pct_change"] = params.get("pct_change")
                    rec["change"] = params.get("change")
                    if params.get("amplitude") is not None:
                        rec["amplitude"] = params.get("amplitude")
                self._staged.setdefault(sym, {})[td] = rec
                return _FakePgResult(rowcount=1)
            return _FakePgResult()

        def commit(self):
            with pg_lock:
                for sym, rows in self._staged.items():
                    dst = committed_pg.setdefault(sym, {})
                    for td, rec in rows.items():
                        dst[td] = dict(rec)
            self._staged.clear()

        def rollback(self):
            self._staged.clear()

        def close(self):
            self._staged.clear()

    monkeypatch.setattr(module, "SessionLocal", _FakePgSession)

    fields_amended = {"v": False}
    sina_map: dict[str, pd.DataFrame] = {
        "601340": _bars_df(base_5),
        "601351": _bars_df(base_5),
        "601352": _bars_df(base_5),
        "601353": _bars_df(base_5),
        "601356": _bars_df(base_5),
    }

    def _make_bars():
        c = _ProviderCache()
        c._disk = rc
        b = module.BarsProvider(c)

        def _call_retry(fn, **kw):
            if fn is module.ak.tool_trade_date_hist_sina:
                raise TimeoutError("sina cal down")
            sym6 = str(kw.get("symbol") or "")[-6:]
            source_call_count["n"] += 1
            df = sina_map.get(sym6)
            if df is None:
                return pd.DataFrame()
            df = df.copy()
            if sym6 == "601340" and fields_amended["v"]:
                mask = df["date"] == "2026-11-09"
                df.loc[mask, "open"] = 11.34
                df.loc[mask, "amount"] = 181440.0
                df.loc[mask, "turnover_rate"] = 0.018
            sd = str(kw.get("start_date") or "")
            ed = str(kw.get("end_date") or "")
            sd_iso = f"{sd[:4]}-{sd[4:6]}-{sd[6:8]}" if len(sd) == 8 else sd[:10]
            ed_iso = f"{ed[:4]}-{ed[4:6]}-{ed[6:8]}" if len(ed) == 8 else ed[:10]
            return df[(df["date"] >= sd_iso) & (df["date"] <= ed_iso)].copy()

        monkeypatch.setattr(b, "_call_with_retry", _call_retry)
        return b

    def _commit_cal(dates: list[str]) -> None:
        gm_cal_state["dates"] = list(dates)
        assert _make_bars().get_trade_calendar("2026-11-05", "2026-11-09").ok
        gm_cal_state["dates"] = []

    qt = SimpleNamespace(
        prev_close=11.60,
        open_price=11.62,
        high_price=11.72,
        low_price=11.50,
        last_price=11.65,
        volume=20000,
        amount=233000.0,
        turnover_rate=0.012,
        missing_price_fields=[],
    )

    def _reset_intraday():
        intraday_mod._reset_intraday_day_caches_if_needed("2026-11-12")
        intraday_mod._reset_intraday_day_caches_if_needed("2026-11-11")

    def _prepare(bars_inst, mems: list[str]):
        svc = SimpleNamespace(db=_FakePgSession(), provider=SimpleNamespace(bars=bars_inst))
        return svc, intraday_mod._get_intraday_daily_bars_for_tick(
            svc, mems, start_date="2026-09-12", end_date="2026-11-10"
        )

    def _consume(svc, sym: str, pool):
        return intraday_mod._build_intraday_daily_bars(
            svc, sym, "2026-09-12", "2026-11-11", qt, pool, prev_trade_date="2026-11-10"
        )

    # A: 601340 仅更正 open/amount/turnover_rate（high/low/close/volume 不变），
    # 先只写 Redis、再补齐 PG（无第二个 Redis 版本）；热策略在 PG 追平前不认领新版本，追平后两轮与冷进程一致。
    _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])
    assert len(_make_bars().get_daily_bars("601340", "2026-11-04", "2026-11-10").data) == 5
    _reset_intraday()
    warm_a = _make_bars()
    svc_a, pa0 = _prepare(warm_a, ["601340"])
    da0 = _consume(svc_a, "601340", pa0)
    m0 = da0[da0["date"] == "2026-11-09"].iloc[0]
    assert (float(m0["open"]), float(m0["amount"]), float(m0["turnover_rate"])) == (
        11.40,
        182400.0,
        0.012,
    )

    fields_amended["v"] = True
    amended_mo = _bars_df([("2026-11-09", 11.40, 16000)])
    amended_mo["open"] = 11.34
    amended_mo["amount"] = 181440.0
    amended_mo["turnover_rate"] = 0.018
    rc.put_daily_bars("601340", "hfq", amended_mo)
    tok_after_pub = rc.get_daily_bars_token("601340", "hfq")
    svc_a, pa_split = _prepare(warm_a, ["601340"])
    da_split = _consume(svc_a, "601340", pa_split)
    ms = da_split[da_split["date"] == "2026-11-09"].iloc[0]
    assert (float(ms["open"]), float(ms["amount"]), float(ms["turnover_rate"])) == (
        11.40,
        182400.0,
        0.012,
    )
    assert intraday_mod._intraday_bars_day_cache["frame_bar_revs"].get("601340") is None

    # PG 追平且 Redis 版本不变
    assert _make_bars().get_daily_bars("601340", "2026-11-09", "2026-11-09").ok
    assert rc.get_daily_bars_token("601340", "hfq") == tok_after_pub
    for _ in range(2):
        svc_a, pa_new = _prepare(warm_a, ["601340"])
        da_new = _consume(svc_a, "601340", pa_new)
        mn = da_new[da_new["date"] == "2026-11-09"].iloc[0]
        assert (float(mn["open"]), float(mn["amount"]), float(mn["turnover_rate"])) == (
            11.34,
            181440.0,
            0.018,
        )
    assert intraday_mod._intraday_bars_day_cache["frame_bar_revs"].get("601340") is not None

    # B1: 5 票混合池（601351 全量 PG、601352 空 PG、601353 缺尾 09<10、600964 GM、600965 StockDB）
    # 备池阶段一次补齐并冻结；首票消费后切周五休市，其余 4 票仍用冻结视图且消费期零 Redis/PG/外源调用；下一轮齐切休市。
    assert len(_make_bars().get_daily_bars("601351", "2026-11-04", "2026-11-10").data) == 5
    assert len(_make_bars().get_daily_bars("601353", "2026-11-04", "2026-11-09").data) == 4
    members = ["601351", "601352", "601353", "600964", "600965"]
    _reset_intraday()
    b1_bars = _make_bars()
    svc_b1, frozen_b1 = _prepare(b1_bars, members)
    assert list(frozen_b1) == members
    first_frame = _consume(svc_b1, "601351", frozen_b1)
    assert "2026-11-06" in list(first_frame["date"])

    # 首票消费后另一服务提交周五休市
    _commit_cal(["2026-11-05", "2026-11-09"])
    mini.pipe_exec_count = 0
    mini.direct_op_count = 0
    pg_select_count["n"] = 0
    source_call_count["n"] = 0
    for sym in members[1:]:
        df_sym = _consume(svc_b1, sym, frozen_b1)
        assert df_sym is not None
        assert list(df_sym["date"]) == [
            "2026-11-04",
            "2026-11-05",
            "2026-11-06",
            "2026-11-09",
            "2026-11-10",
            "2026-11-11",
        ]
    assert mini.pipe_exec_count == 0
    assert mini.direct_op_count == 0
    assert pg_select_count["n"] == 0
    assert source_call_count["n"] == 0

    # 下一轮备池统一看到休市（全部去掉周五），两只备源始终零写 PG/Redis
    svc_b1, next_b1 = _prepare(b1_bars, members)
    for sym in members:
        df_nxt = _consume(svc_b1, sym, next_b1)
        assert "2026-11-06" not in list(df_nxt["date"])
    for fb_sym in ("600964", "600965"):
        assert committed_pg.get(fb_sym, {}) == {}
        assert rc.get_daily_bars_partial(fb_sym, "2026-11-04", "2026-11-10", "hfq") is None

    # B2: 独立闭市入库的 601356（PG/Redis 止于周二 10 但缺中间周五 06）；
    # 真正重开后冷进程首轮备池即补齐周五 11.25/12300，不以“尾日正确”跳过。
    assert len(_make_bars().get_daily_bars("601356", "2026-11-04", "2026-11-10").data) == 4
    assert "2026-11-06" not in committed_pg["601356"]
    assert "2026-11-10" in committed_pg["601356"]
    _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])
    _reset_intraday()
    cold_b2 = _make_bars()
    svc_b2, pool_b2 = _prepare(cold_b2, ["601356"])
    df_b2 = _consume(svc_b2, "601356", pool_b2)
    assert "2026-11-06" in list(df_b2["date"])
    fri_b2 = df_b2[df_b2["date"] == "2026-11-06"].iloc[0]
    assert float(fri_b2["close"]) == 11.25 and int(fri_b2["volume"]) == 12300

    # B3: 稳定只读备源热池 1/2 票每轮恒定 1 次管道、0 次 PG、消费期零调用；短 TTL 过期后仅重刷备源；真无行情 601359 不造数。
    _reset_intraday()
    fake_now = [1000.0]
    monkeypatch.setattr(intraday_mod._time_mod, "monotonic", lambda: fake_now[0])
    fb_bars = _make_bars()
    svc_fb, _ = _prepare(fb_bars, ["600964", "600965"])
    for n_sz in (1, 2, 1, 2):
        sub_syms = ["600964", "600965"][:n_sz]
        mini.pipe_exec_count = 0
        mini.direct_op_count = 0
        pg_select_count["n"] = 0
        source_call_count["n"] = 0
        svc_fb, pv_fb = _prepare(fb_bars, sub_syms)
        prep_pipes = mini.pipe_exec_count
        prep_direct = mini.direct_op_count
        prep_pg = pg_select_count["n"]
        prep_src = source_call_count["n"]
        for s in sub_syms:
            df_fb = _consume(svc_fb, s, pv_fb)
            assert df_fb is not None and len(df_fb) == 6
        assert (prep_pipes, prep_direct, prep_pg, prep_src) == (1, 0, 0, 0)
        assert (
            mini.pipe_exec_count,
            mini.direct_op_count,
            pg_select_count["n"],
            source_call_count["n"],
        ) == (1, 0, 0, 0)

    # 短 TTL 过期后不冻结全天，重新检查备源
    fake_now[0] += 400.0
    source_call_count["n"] = 0
    svc_fb, pv_exp = _prepare(fb_bars, ["600964"])
    assert "600964" in pv_exp and pg_select_count["n"] >= 1
    assert committed_pg.get("600964", {}) == {}
    assert committed_pg.get("600965", {}) == {}

    # 真实无行情标的 601359：无池与备池均返回 None 且不制造记录；无池独立调用仍正常
    svc_empty, pool_empty = _prepare(fb_bars, ["601359"])
    assert "601359" not in pool_empty
    mini.pipe_exec_count = 0
    source_call_count["n"] = 0
    assert _consume(svc_empty, "601359", pool_empty) is None
    assert mini.pipe_exec_count == 0 and source_call_count["n"] == 0
    assert _consume(svc_empty, "601359", None) is None
    assert committed_pg.get("601359", {}) == {}
    assert _consume(svc_empty, "601351", None) is not None

    # 准备期间日历中途切休市：备池返回前自动收敛到统一最终日历（整池 5 票一致去掉周五）
    _reset_intraday()
    mid_bars = _make_bars()
    mid_prep_hook["fn"] = lambda: _commit_cal(["2026-11-05", "2026-11-09"])
    svc_mid, pool_mid = _prepare(mid_bars, ["601351", "600964", "600965"])
    for s in ("601351", "600964", "600965"):
        df_m = _consume(svc_mid, s, pool_mid)
        assert "2026-11-06" not in list(df_m["date"])


def test_r18_reopened_row_reverification_and_pool_order_reserve_guard(monkeypatch):
    """R18 A/B：休市期跳过核验的原始行在重开首次使用时须按 7 字段重新核验；备池慢补取逐项遵守既有 10 秒委托预留守卫且延后不写空缓存。"""
    import threading
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from typing import Any
    from unittest.mock import Mock

    import pandas as pd

    from app.services import paper_trading_intraday as intraday_mod
    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.data.redis_cache import MarketDataRedisCache
    from app.services.intraday_load_guard import IntradayLoadGuard

    class _MiniRedis:
        def __init__(self):
            self._lock = threading.RLock()
            self.kv: dict[str, Any] = {}
            self.hashes: dict[str, dict[str, Any]] = {}

        def get(self, k):
            with self._lock:
                return self.kv.get(k)

        def mget(self, keys):
            with self._lock:
                return [self.kv.get(k) for k in keys]

        def set(self, name, value, ex=None):
            with self._lock:
                self.kv[name] = value
                return True

        def setex(self, name, ttl, value):
            with self._lock:
                self.kv[name] = value
                return True

        def incr(self, k):
            with self._lock:
                v = int(self.kv.get(k, "0")) + 1
                self.kv[k] = str(v)
                return v

        def exists(self, k):
            with self._lock:
                return int(k in self.kv or k in self.hashes)

        def strlen(self, k):
            with self._lock:
                v = self.kv.get(k)
                if v is None:
                    return 0
                return len(v if isinstance(v, (bytes, bytearray)) else str(v).encode())

        def expire(self, k, ttl):
            return True

        def hget(self, name, key):
            with self._lock:
                return self.hashes.get(name, {}).get(key)

        def hmget(self, name, keys):
            with self._lock:
                h = self.hashes.get(name, {})
                return [h.get(k) for k in keys]

        def hstrlen(self, name, key):
            with self._lock:
                v = self.hashes.get(name, {}).get(key)
                if v is None:
                    return 0
                return len(v if isinstance(v, (bytes, bytearray)) else str(v).encode())

        def hgetall(self, name):
            with self._lock:
                return dict(self.hashes.get(name, {}))

        def hset(self, name, mapping=None, **kw):
            with self._lock:
                h = self.hashes.setdefault(name, {})
                data = dict(mapping or {})
                data.update(kw)
                for fk, fv in data.items():
                    h[fk] = fv
                return len(data)

        def pipeline(self, transaction=True):
            client = self

            class _Pipe:
                def __init__(self):
                    self._watched: dict[str, Any] = {}
                    self._queued: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
                    self._in_multi = False

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return False

                def _snap(self, k):
                    return (client.kv.get(k), dict(client.hashes.get(k, {})))

                def watch(self, *keys):
                    with client._lock:
                        self._watched = {k: self._snap(k) for k in keys}

                def unwatch(self):
                    self._watched = {}

                def reset(self):
                    self._watched = {}
                    self._queued = []
                    self._in_multi = False

                def _call_or_queue(self, name, *args, **kwargs):
                    if self._in_multi or not self._watched:
                        self._queued.append((name, args, kwargs))
                        return self
                    return getattr(client, name)(*args, **kwargs)

                def get(self, k):
                    return self._call_or_queue("get", k)

                def mget(self, keys):
                    return self._call_or_queue("mget", keys)

                def set(self, name, value, ex=None):
                    return self._call_or_queue("set", name, value, ex=ex)

                def setex(self, name, ttl, value):
                    return self._call_or_queue("setex", name, ttl, value)

                def incr(self, name):
                    return self._call_or_queue("incr", name)

                def exists(self, name):
                    return self._call_or_queue("exists", name)

                def strlen(self, name):
                    return self._call_or_queue("strlen", name)

                def expire(self, name, ttl):
                    return self._call_or_queue("expire", name, ttl)

                def hget(self, name, key):
                    return self._call_or_queue("hget", name, key)

                def hmget(self, name, keys):
                    return self._call_or_queue("hmget", name, keys)

                def hstrlen(self, name, key):
                    return self._call_or_queue("hstrlen", name, key)

                def hgetall(self, name):
                    return self._call_or_queue("hgetall", name)

                def hset(self, name, mapping=None, **kw):
                    return self._call_or_queue("hset", name, mapping=mapping, **kw)

                def multi(self):
                    self._in_multi = True
                    self._queued = []

                def execute(self):
                    import redis as redis_pkg

                    with client._lock:
                        for k, old in self._watched.items():
                            if self._snap(k) != old:
                                self.reset()
                                raise redis_pkg.WatchError("watched key changed")
                    results = [
                        getattr(client, op)(*args, **kw)
                        for op, args, kw in self._queued
                    ]
                    self.reset()
                    return results

            return _Pipe()

    mini = _MiniRedis()
    rc = MarketDataRedisCache.__new__(MarketDataRedisCache)
    rc._client = mini
    rc._ttl_static = 604800
    rc._ttl_daily_bars = 86400
    rc._op_local = module.threading.local()

    def _bars_df(rows: list[tuple[str, float, int]]) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "date": d,
                    "open": close,
                    "high": round(close + 0.08, 2),
                    "low": round(close - 0.10, 2),
                    "close": close,
                    "volume": vol,
                    "amount": float(close * vol),
                    "turnover_rate": 0.012,
                }
                for d, close, vol in rows
            ]
        )

    base_5 = [
        ("2026-11-04", 11.00, 14000),
        ("2026-11-05", 11.10, 15000),
        ("2026-11-06", 11.25, 12300),
        ("2026-11-09", 11.40, 16000),
        ("2026-11-10", 11.60, 18000),
    ]
    gm_cal_state: dict[str, list[str]] = {"dates": []}
    gm_mock = Mock()
    gm_mock.get_trade_calendar.side_effect = lambda sd, ed, exchange="SSE": (
        ProviderResult(
            ProviderStatus.OK,
            [d for d in gm_cal_state["dates"] if sd <= d <= ed],
            {"source": "gm_provider"},
        )
        if [d for d in gm_cal_state["dates"] if sd <= d <= ed]
        else ProviderResult(ProviderStatus.MISSING_DATA)
    )
    gm_mock.get_daily_bars.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)

    stockdb_mock = Mock()
    stockdb_mock.get_daily_bars.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    stockdb_mock.get_daily_bars_hfq.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    stockdb_mock.get_daily_ohlcv_cross_section.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: stockdb_mock)

    pg_lock = threading.Lock()
    committed_pg: dict[str, dict[str, dict[str, Any]]] = {}
    pg_intraday_selects = {"n": 0}

    class _FakePgResult:
        def __init__(self, rows=None, rowcount=0):
            self._rows = list(rows or [])
            self.rowcount = rowcount

        def first(self):
            return self._rows[0] if self._rows else None

        def all(self):
            return list(self._rows)

        def fetchall(self):
            return list(self._rows)

        def mappings(self):
            rows = self._rows

            class _MapRes:
                def all(self_inner):
                    return list(rows)

            return _MapRes()

    class _FakePgSession:
        bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def __init__(self):
            self._staged: dict[str, dict[str, dict[str, Any]]] = {}

        def _merged_view(self, sym: str) -> dict[str, dict[str, Any]]:
            with pg_lock:
                view = {k: dict(v) for k, v in committed_pg.get(sym, {}).items()}
            for td, rec in self._staged.get(sym, {}).items():
                view[td] = dict(rec)
            return view

        def execute(self, stmt, params=None):
            upper = " ".join(str(stmt).split()).upper()
            if "PG_ADVISORY_XACT_LOCK" in upper:
                return _FakePgResult()
            if "FROM DAILY_BARS WHERE SYMBOL IN" in upper:
                syms = list((params or {}).get("symbols") or [])
                sd = str((params or {}).get("start_date") or "")
                ed = str((params or {}).get("end_date") or "")
                rows: list[Any] = []
                is_intraday = "SELECT SYMBOL, TRADE_DATE, OPEN," in upper
                if is_intraday:
                    pg_intraday_selects["n"] += 1
                for sym in syms:
                    for td, rec in sorted(self._merged_view(sym).items()):
                        if sd <= td <= ed:
                            if is_intraday:
                                rows.append(dict(rec))
                            else:
                                rows.append(
                                    (
                                        sym,
                                        td,
                                        rec["pct_change"],
                                        rec["amplitude"],
                                        rec["change"],
                                        rec["open"],
                                        rec["high"],
                                        rec["low"],
                                        rec["close"],
                                        rec["volume"],
                                        rec["amount"],
                                        rec["turnover_rate"],
                                    )
                                )
                return _FakePgResult(rows)
            if "FROM DAILY_BARS WHERE SYMBOL = :SYMBOL AND TRADE_DATE = :TRADE_DATE" in upper:
                sym = str((params or {}).get("symbol") or "")
                td = str((params or {}).get("trade_date") or "")
                rec = self._merged_view(sym).get(td)
                return _FakePgResult(
                    [
                        (
                            rec["high"],
                            rec["low"],
                            rec["close"],
                            rec["amplitude"],
                            rec["pct_change"],
                            rec["change"],
                        )
                    ]
                    if rec
                    else []
                )
            if "INSERT INTO DAILY_BARS" in upper:
                items = params if isinstance(params, list) else [params]
                for item in items:
                    sym = str(item["symbol"])
                    td = str(item["trade_date"])
                    self._staged.setdefault(sym, {})[td] = dict(item)
                return _FakePgResult(rowcount=len(items))
            if "UPDATE DAILY_BARS" in upper:
                sym = str((params or {}).get("symbol") or "")
                td = str((params or {}).get("trade_date") or "")
                rec = self._merged_view(sym).get(td)
                if rec is None:
                    return _FakePgResult(rowcount=0)
                if "PCT_CHANGE = NULL" in upper:
                    rec["pct_change"] = None
                    rec["amplitude"] = None
                    rec["change"] = None
                else:
                    rec["pct_change"] = params.get("pct_change")
                    rec["change"] = params.get("change")
                    if params.get("amplitude") is not None:
                        rec["amplitude"] = params.get("amplitude")
                self._staged.setdefault(sym, {})[td] = rec
                return _FakePgResult(rowcount=1)
            return _FakePgResult()

        def commit(self):
            with pg_lock:
                for sym, rows in self._staged.items():
                    dst = committed_pg.setdefault(sym, {})
                    for td, rec in rows.items():
                        dst[td] = dict(rec)
            self._staged.clear()

        def rollback(self):
            self._staged.clear()

        def close(self):
            self._staged.clear()

    monkeypatch.setattr(module, "SessionLocal", _FakePgSession)

    fake_clock = [1000.0]
    monkeypatch.setattr(intraday_mod._time_mod, "monotonic", lambda: fake_clock[0])

    fetch_starts: list[str] = []
    fetch_lag = {"sec": 0.0}

    def _make_bars():
        c = _ProviderCache()
        c._disk = rc
        b = module.BarsProvider(c)

        def _call_retry(fn, **kw):
            if fn is module.ak.tool_trade_date_hist_sina:
                raise TimeoutError("sina cal down")
            sym6 = str(kw.get("symbol") or "")[-6:]
            fetch_starts.append(sym6)
            fake_clock[0] += fetch_lag["sec"]
            df = _bars_df(base_5)
            sd = str(kw.get("start_date") or "")
            ed = str(kw.get("end_date") or "")
            sd_iso = f"{sd[:4]}-{sd[4:6]}-{sd[6:8]}" if len(sd) == 8 else sd[:10]
            ed_iso = f"{ed[:4]}-{ed[4:6]}-{ed[6:8]}" if len(ed) == 8 else ed[:10]
            return df[(df["date"] >= sd_iso) & (df["date"] <= ed_iso)].copy()

        monkeypatch.setattr(b, "_call_with_retry", _call_retry)
        return b

    def _commit_cal(dates: list[str]) -> None:
        gm_cal_state["dates"] = list(dates)
        assert _make_bars().get_trade_calendar("2026-11-05", "2026-11-09").ok
        gm_cal_state["dates"] = []

    qt = SimpleNamespace(
        prev_close=11.60,
        open_price=11.62,
        high_price=11.72,
        low_price=11.50,
        last_price=11.65,
        volume=20000,
        amount=233000.0,
        turnover_rate=0.012,
        missing_price_fields=[],
    )

    def _reset_intraday():
        intraday_mod._reset_intraday_day_caches_if_needed("2026-11-12")
        intraday_mod._reset_intraday_day_caches_if_needed("2026-11-11")

    # A1 & A2: 601340 周五仅改 open/amount/turnover_rate（11.25/138375/0.012 → 11.19/137637/0.018）；
    # 在休市投影下盖新版本时不得为未核验周五作证；重开时若 PG 未追平不认领新版本，PG 追平后两轮立取新值且无第二 Redis 版本。
    _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])
    assert len(_make_bars().get_daily_bars("601340", "2026-11-04", "2026-11-10").data) == 5
    _reset_intraday()
    hot_a = _make_bars()
    svc_a = SimpleNamespace(db=_FakePgSession(), provider=SimpleNamespace(bars=hot_a))

    def _hot_read(sym: str):
        pool = intraday_mod._get_intraday_daily_bars_for_tick(
            svc_a, [sym], start_date="2026-09-12", end_date="2026-11-10"
        )
        return intraday_mod._build_intraday_daily_bars(
            svc_a, sym, "2026-09-12", "2026-11-11", qt, pool, prev_trade_date="2026-11-10"
        )

    df_open = _hot_read("601340")
    f0 = df_open[df_open["date"] == "2026-11-06"].iloc[0]
    assert (float(f0["open"]), float(f0["amount"]), float(f0["turnover_rate"])) == (
        11.25,
        138375.0,
        0.012,
    )

    # 仅改 Redis 周五三列（PG 仍旧），随后切周五休市
    amended_fri = _bars_df([("2026-11-06", 11.25, 12300)])
    amended_fri["open"] = 11.19
    amended_fri["amount"] = 137637.0
    amended_fri["turnover_rate"] = 0.018
    rc.put_daily_bars("601340", "hfq", amended_fri)
    tok_v2 = rc.get_daily_bars_token("601340", "hfq")

    _commit_cal(["2026-11-05", "2026-11-09"])
    for _ in range(2):
        df_shut = _hot_read("601340")
        assert "2026-11-06" not in list(df_shut["date"])
    assert "2026-11-06" not in intraday_mod._intraday_bars_day_cache[
        "frame_verified_dates"
    ]["601340"]

    # 先测 A2：重开时 PG 尚未追平 -> 不认领新版本，PG 追平后（无新 Redis 版本）下轮立即生效
    _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])
    df_reopen_split = _hot_read("601340")
    fs = df_reopen_split[df_reopen_split["date"] == "2026-11-06"].iloc[0]
    assert (float(fs["open"]), float(fs["amount"]), float(fs["turnover_rate"])) == (
        11.25,
        138375.0,
        0.012,
    )
    assert intraday_mod._intraday_bars_day_cache["frame_bar_revs"].get("601340") is None

    # 另一进程补齐 PG（Redis 仍保持 tok_v2）
    assert _make_bars().get_daily_bars("601340", "2026-11-06", "2026-11-06").ok
    assert rc.get_daily_bars_token("601340", "hfq") == tok_v2
    for _ in range(2):
        df_reopen_new = _hot_read("601340")
        fn = df_reopen_new[df_reopen_new["date"] == "2026-11-06"].iloc[0]
        assert (float(fn["open"]), float(fn["amount"]), float(fn["turnover_rate"])) == (
            11.19,
            137637.0,
            0.018,
        )

    # 对照：版本未变下 OPEN→CLOSED→OPEN 走内存快路，不重查 PG
    pg_intraday_selects["n"] = 0
    _commit_cal(["2026-11-05", "2026-11-09"])
    assert "2026-11-06" not in list(_hot_read("601340")["date"])
    _commit_cal(["2026-11-05", "2026-11-06", "2026-11-09"])
    assert "2026-11-06" in list(_hot_read("601340")["date"])
    assert pg_intraday_selects["n"] == 0

    # B: 备池逐项遵守既有 10 秒委托预留守卫（B-start 余 2s、B-cross 跨过 10s、下一充足轮 5/5 恢复）
    now_cst = datetime(2026, 11, 11, 10, 30, tzinfo=timezone(timedelta(hours=8)))

    def _run_warmup(bars_inst, syms: list[str], remaining_sec: float, lag_sec: float):
        fetch_starts.clear()
        fetch_lag["sec"] = lag_sec
        guard = IntradayLoadGuard()
        svc_b = SimpleNamespace(
            db=_FakePgSession(),
            provider=SimpleNamespace(bars=bars_inst),
            registry=SimpleNamespace(get_meta=lambda _c: None),
            candidates=SimpleNamespace(
                load_xueqiu_hot_stock=lambda: ProviderResult(ProviderStatus.MISSING_DATA)
            ),
        )
        state = intraday_mod._IntradayTickState(
            service=svc_b,
            session_id=1,
            now_cst=now_cst,
            force=False,
            cycle_monotonic_start=fake_clock[0] - 60.0 + remaining_sec,
            interval_seconds=60,
            trade_date="2026-11-11",
            slot_label="r18-budget",
            session=SimpleNamespace(id=1),
            strategies={},
            gateway=SimpleNamespace(prefetch_snapshots=lambda *a, **kw: None),
            local_positions={syms[0]: SimpleNamespace(quantity=100)},
            load_guard=guard,
            load_decision=guard.begin_tick(1, 60, now_cst, {}),
            candidates=list(syms),
            execution_candidates=list(syms),
            requirements=SimpleNamespace(need_minute_bars=False, need_sector_data=False),
        )
        intraday_mod._step_warmup_intraday_lanes(state)
        return svc_b, state, list(fetch_starts)

    # B-start: 余 2.0s 进入备池 -> 只为持仓发请求，4 只非持仓延后且不落空缓存、消费不补拉
    _reset_intraday()
    b_start_syms = ["601361", "601362", "601363", "601364", "601365"]
    b_bars_1 = _make_bars()
    svc_s, st_s, starts_s = _run_warmup(b_bars_1, b_start_syms, remaining_sec=2.0, lag_sec=0.60)
    assert starts_s == ["601361"]
    assert st_s.partial_evaluation is True
    assert st_s.partial_evaluation_reason == "deadline_reserved_for_orders"
    assert st_s.intraday_daily_bars_cache.deferred_symbols == frozenset(b_start_syms[1:])
    assert "601361" in committed_pg and all(s not in committed_pg for s in b_start_syms[1:])
    fetch_starts.clear()
    assert intraday_mod._build_intraday_daily_bars(
        svc_s, "601362", "2026-09-12", "2026-11-11", qt, st_s.intraday_daily_bars_cache, prev_trade_date="2026-11-10"
    ) is None
    assert fetch_starts == []

    # 下一充足轮 5/5 全部补齐（非持仓未被缓存为空）
    _, st_s2, starts_s2 = _run_warmup(
        b_bars_1, b_start_syms, remaining_sec=59.5, lag_sec=0.0
    )
    # 非持仓请求并行，逐只只启动一次；最终交付顺序仍按优先级列表。
    assert sorted(starts_s2) == b_start_syms[1:]
    assert st_s2.partial_evaluation is False
    assert list(st_s2.intraday_daily_bars_cache) == b_start_syms

    # B-cross: 余 10.6s 进入备池，持仓耗时 0.95s 跨过 10s 预留 -> 其余 4 只非持仓不再新发请求
    _reset_intraday()
    b_cross_syms = ["601371", "601372", "601373", "601374", "601375"]
    b_bars_2 = _make_bars()
    _, st_c, starts_c = _run_warmup(b_bars_2, b_cross_syms, remaining_sec=10.6, lag_sec=0.95)
    assert starts_c == ["601371"]
    assert st_c.partial_evaluation is True
    assert st_c.partial_evaluation_reason == "deadline_reserved_for_orders"
    assert st_c.intraday_daily_bars_cache.deferred_symbols == frozenset(
        b_cross_syms[1:]
    )
    _, st_c2, starts_c2 = _run_warmup(
        b_bars_2, b_cross_syms, remaining_sec=59.5, lag_sec=0.0
    )
    assert sorted(starts_c2) == b_cross_syms[1:]
    assert list(st_c2.intraday_daily_bars_cache) == b_cross_syms


def test_daily_strategy_frame_does_not_relabel_history_or_bridge_a_missing_day():
    import pandas as pd

    from app.domain.factors.base import FactorContext, FactorStatus
    from app.domain.factors.momentum import compute_turnover_rate
    from app.domain.factors.price_volume import compute_gap
    from app.services.paper_trading_daily import _daily_strategy_frame

    thu, fri, mon = "2026-11-26", "2026-11-27", "2026-11-30"
    bars = pd.DataFrame(
        {
            "date": [thu, fri, mon],
            "open": [19.59, 23.0, 20.61],
            "high": [22.0, 23.1, 21.5],
            "low": [19.5, 20.5, 20.2],
            "close": [21.96, 20.63, 21.3],
            "turnover_rate": [0.12, 0.37, 0.031],
        }
    )
    previous = {mon: fri, fri: thu}

    def read_factors(frame):
        used, audit = _daily_strategy_frame(frame, mon, previous)
        ctx = FactorContext(symbol="000678", trade_date=mon, daily_bars=used)
        return audit, compute_gap(ctx), compute_turnover_rate(ctx)

    a, gap, turn = read_factors(bars.iloc[:-1])
    assert a["source_last_date"] == fri and a["used_date"] is None
    assert gap.status == turn.status == FactorStatus.MISSING_DATA
    a, gap, turn = read_factors(bars.iloc[[0, 2]])
    assert a["used_date"] == mon and a["used_prev_date"] is None
    assert gap.status == FactorStatus.MISSING_DATA and turn.value == 0.031
    a, gap, turn = read_factors(bars.assign(turnover_rate=[0.12, 0.37, None]))
    assert a["used_prev_date"] == fri and gap.value == pytest.approx(
        (20.61 - 20.63) / 20.63
    )
    assert turn.status == FactorStatus.MISSING_DATA


def test_daily_stockdb_append_requires_the_row_date_not_the_request_date():
    import pandas as pd

    from app.services.data.akshare_bars_provider import BarsProvider

    fri, mon = "2026-11-27", "2026-11-30"
    hist = pd.DataFrame({"date": [fri], "close": [20.63]})
    quote = dict(open=20.61, high=21.5, low=20.2, close=21.3, pre_close=20.63)
    append = BarsProvider._extend_hfq_with_stockdb_today
    for dates in ({}, {"date": fri}, {"date": mon, "__bt_date_key": fri}):
        assert append(hist, mon, {**quote, **dates}) is None
    same_day = append(hist, mon, {**quote, "date": mon, "__bt_date_key": mon})
    assert same_day is not None and list(same_day["date"]) == [fri, mon]
    assert same_day.iloc[-1]["open"] == pytest.approx(20.61)
