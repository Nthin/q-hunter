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
