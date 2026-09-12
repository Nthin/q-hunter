"""OPEN/ADD 入场派单的槽位硬约束与 outcome 收口（2026-08-31 委托行为修正）。

背景（详见 ``docs/harness/paper-trading-order-behavior-correction-plan-20260831.md``）：

- T3：``max_positions`` 此前只统计本地已持仓标的，其它 symbol 的未终结 / 状态
  不确定买单不占槽，跨 tick 反复发出不同 symbol 的 OPEN，导致 12/21 个日快照
  突破上限 10。
- T4：OPEN/ADD 决策落库后，派单阶段多个 ``continue`` / ``break`` 分支只打日志，
  不更新决策快照结果；tail 已真实触发 20 次、13 次 OPEN，但 0 次关联订单，
  外部无法判断失败点。

本模块提供 **daily / intraday 共用**的一处实现，禁止两侧各写一份族计数或
槽位判定：

- :class:`EntrySlotGate`：订单执行门 + strict 持仓刷新 + 行锁 + batch 占槽集合；
- :func:`execute_entry_dispatch`：遍历候选决策，逐笔收口 outcome 并写回快照。

不变量（plan §3.1 / §3.4）：

.. code-block:: text

    occupied_symbols = 已持仓 symbol ∪ 未终结买单 symbol ∪ 提交不确定买单 symbol
    len(occupied_symbols) <= max_positions
    actionable = ordered + submission_unknown + Σ blocked.<reason>
    finalize 后 pending_dispatch == 0
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text as sa_text

from app.db.models import PaperPosition, PaperTradingSession
from app.services.paper_trading_helpers import (
    DISPATCH_FIELD_KEYS,
    DISPATCH_OUTCOME_ALREADY_POSITION,
    DISPATCH_OUTCOME_CAPACITY_BLOCKED,
    DISPATCH_OUTCOME_OPEN_ORDER_EXISTS,
    DISPATCH_OUTCOME_ORDERED,
    DISPATCH_OUTCOME_ORDER_GATE_BLOCKED,
    DISPATCH_OUTCOME_ORDER_REJECTED,
    DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT,
    DISPATCH_OUTCOME_PENDING_DISPATCH,
    DISPATCH_OUTCOME_POSITION_SYNC_FAILED,
    DISPATCH_OUTCOME_SUBMISSION_UNKNOWN,
    DISPATCH_OUTCOME_TIME_STOP_EXIT,
    DISPATCH_OUTCOME_IDEMPOTENT_REPLAY,
    LOCAL_POSITION_PROJECTED_QTY_KEY,
    build_dispatch_payload,
    is_slot_occupying_buy_status,
    should_reserve_batch_slot,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 入口决策描述
# ---------------------------------------------------------------------------


@dataclass
class EntryDecision:
    """一条待派发的 OPEN/ADD 决策。

    只承载派单所需的最小信息，便于 daily（15:00 决策）与 intraday（分钟级
    决策）用同一结构进入派单层。
    """

    symbol: str
    action: str  # open | add
    score: float
    trigger_code: str
    entry_thesis: dict[str, Any]
    decision_time: datetime | None = None
    price_getter: Callable[[str], float | None] | None = None
    prev_close: float | None = None
    raw: Any = None


@dataclass
class DispatchCounters:
    """派单运行计数（守恒：actionable = ordered + unknown + Σ blocked）。"""

    actionable: int = 0
    ordered: int = 0
    submission_unknown: int = 0
    blocked: dict[str, int] = field(default_factory=dict)
    pending_after_finalize: int = 0
    ordered_unlinked: int = 0

    def incr_blocked(self, reason: str) -> None:
        self.blocked[reason] = self.blocked.get(reason, 0) + 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "actionable": self.actionable,
            "ordered": self.ordered,
            "submission_unknown": self.submission_unknown,
            "blocked": dict(sorted(self.blocked.items())),
            "pending_after_finalize": self.pending_after_finalize,
            "ordered_unlinked": self.ordered_unlinked,
        }


@dataclass
class SlotState:
    """一次 entry batch 的占槽状态。"""

    max_positions: int
    position_symbols: set[str] = field(default_factory=set)
    open_or_uncertain_buy_symbols: set[str] = field(default_factory=set)
    batch_reserved: set[str] = field(default_factory=set)
    strict_broker_buy_symbols: set[str] = field(default_factory=set)

    @property
    def occupied(self) -> set[str]:
        return (
            self.position_symbols
            | self.open_or_uncertain_buy_symbols
            | self.batch_reserved
            | self.strict_broker_buy_symbols
        )


# ---------------------------------------------------------------------------
# 槽位门
# ---------------------------------------------------------------------------


class EntrySlotGate:
    """入场批次的槽位硬约束门（进程级顺序 + 数据库行锁 + batch 预留）。

    使用顺序（daily / intraday 必须一致）：

    1. ``hold()`` 获取账户下单门（失败 → 全部收口 ``order_gate_blocked``）；
    2. ``strict_refresh()`` 做一次 strict broker 持仓刷新（失败 → 全部收口
       ``position_sync_failed``，禁止把失败解释为空仓）；
    3. 每笔 OPEN/ADD 前进入 ``row_lock()``，在锁内只重载数据库持仓与占槽买单，
        与 ``batch_reserved`` 取并集后裁决；
    4. 落单成功且状态占槽 → 立即加入 ``batch_reserved``。
    """

    def __init__(
        self,
        service: Any,
        session_id: int,
        *,
        max_positions: int,
        holder: str,
    ) -> None:
        self._service = service
        self._session_id = session_id
        self._holder = holder
        self.state = SlotState(max_positions=max_positions)
        self.acquired = False
        self.sync_ok = False
        self.last_commit_ok = False
        self.pending_order_notices: list[Any] = []

    # ---- 生命周期 --------------------------------------------------------

    @contextmanager
    def hold(self) -> Iterator[bool]:
        """持有账户下单门；yield 是否真正 acquired。

        intraday 的周期很短、漏一轮无代价，因此也使用可重试语义：拿不到门
        不放行（plan §4-T3-3 明确禁止沿用 fail-open 继续买入）。
        """
        from app.services.paper_trading_order_gate import get_order_execution_gate
        from app.services.paper_trading_sweep import resolve_account_id

        gate = get_order_execution_gate(resolve_account_id())
        with gate.try_hold_for_orders(self._holder) as acquired:
            self.acquired = bool(acquired)
            yield self.acquired

    def strict_refresh(self) -> bool:
        """一次 strict broker 持仓刷新 + 本地投影提交，返回是否成功。

        注意：刷新函数内部会 commit，因此**必须**在任何行锁之前调用。
        """
        ok_positions, positions = self._service.reconciler.sync_positions_strict(
            self._session_id
        )
        ok_slots, local_slots, broker_slots = (
            self._service.reconciler.load_slot_occupying_buy_symbols_strict(
                self._session_id
            )
        )
        self.sync_ok = bool(ok_positions and ok_slots)
        if not self.sync_ok:
            logger.error(
                "entry slot strict refresh failed: session=%s holder=%s "
                "positions_ok=%s slots_ok=%s（本批全部 fail-closed）",
                self._session_id,
                self._holder,
                ok_positions,
                ok_slots,
            )
            return False
        self.state.position_symbols = {
            str(item.get("symbol"))
            for item in positions
            if item.get("symbol") and int(item.get("quantity") or 0) > 0
        }
        self.state.strict_broker_buy_symbols = set(broker_slots)
        self.state.open_or_uncertain_buy_symbols = set(local_slots) | set(broker_slots)
        return True

    @contextmanager
    def row_lock(self) -> Iterator[bool]:
        """在数据库事务内锁定 ``PaperTradingSession`` 行，并重载占槽状态。

        yield 是否成功拿到锁；无论成功失败都在退出时释放（commit / rollback），
        避免行锁泄漏阻塞并发访问。
        """
        db = self._service.db
        acquired = False
        self.last_commit_ok = False
        try:
            row = db.execute(
                sa_text(
                    "SELECT id FROM paper_trading_sessions WHERE id = :sid FOR UPDATE"
                ),
                {"sid": self._session_id},
            ).first()
            acquired = row is not None
            if acquired:
                self._reload_from_db()
            else:
                db.rollback()
            yield acquired
        except Exception:
            self.pending_order_notices.clear()
            try:
                db.rollback()
            except Exception:  # noqa: BLE001 — 释放行锁优先
                logger.debug("entry slot row_lock rollback failed", exc_info=True)
            raise
        else:
            try:
                db.commit()
                self.last_commit_ok = True
            except Exception:  # noqa: BLE001 — 释放行锁优先
                db.rollback()
                self.pending_order_notices.clear()
                logger.warning("entry slot row_lock commit failed", exc_info=True)
            else:
                self.flush_order_notices()

    def _reload_from_db(self) -> None:
        """在行锁内只重载数据库持仓与占槽买单，不请求 broker。"""
        try:
            local_positions = self._service.reconciler.load_local_positions(
                self._session_id
            )
            slot_symbols = self._service.reconciler.get_slot_occupying_buy_symbols(
                self._session_id
            )
        except Exception:  # noqa: BLE001
            logger.error(
                "行锁内本地占槽重载失败 | session=%s",
                self._session_id,
                exc_info=True,
            )
            self.sync_ok = False
            return
        self.state.position_symbols = {
            symbol
            for symbol, pos in local_positions.items()
            if int(getattr(pos, "quantity", 0) or 0) > 0
        }
        self.state.open_or_uncertain_buy_symbols = set(slot_symbols) | set(
            self.state.strict_broker_buy_symbols
        )

    def queue_order_notice(self, trade: Any) -> None:
        if trade is None or getattr(trade, "_idempotent_replay", False):
            return
        from app.services.order_notifier import OrderNotice

        self.pending_order_notices.append(OrderNotice.from_trade(trade))

    def flush_order_notices(self) -> None:
        from app.services.order_notifier import notify_order_placed

        notices = list(self.pending_order_notices)
        self.pending_order_notices.clear()
        if not self.last_commit_ok:
            return
        for notice in notices:
            notify_order_placed(notice)

    # ---- 裁决 ------------------------------------------------------------

    def reserve(self, symbol: str) -> None:
        """把 symbol 加入本批预留槽位（成交 / 在途 / 不确定均占槽）。"""
        self.state.batch_reserved.add(symbol)


# ---------------------------------------------------------------------------
# 派单执行器
# ---------------------------------------------------------------------------


@dataclass
class DispatchContext:
    """派单执行所需的回调与环境。"""

    service: Any
    session: PaperTradingSession
    trade_date: str
    gate: EntrySlotGate
    counters: DispatchCounters
    slot_label: str
    # (symbol, price) -> int；返回 <=0 视为 cash_blocked
    quantity_resolver: Callable[[str, float], int]
    # 可选前置门禁；返回 None 表示放行，否则返回 blocked reason
    pre_check: Callable[[EntryDecision], str | None] | None = None
    # 现金扣减回调（下单成功后按 qty × price 扣减）
    on_ordered: Callable[[str, int, float], None] | None = None
    # 价格获取：intraday 用 gateway 快照价，daily 用收盘价
    price_resolver: Callable[[EntryDecision], float | None] | None = None
    prev_close_resolver: Callable[[EntryDecision], float | None] | None = None


def _write_dispatch(
    ctx: DispatchContext,
    decision: EntryDecision,
    payload: dict[str, Any],
    *,
    fallback_trade_date: str,
    commit: bool = True,
    linked_trade_id: int | None = None,
) -> bool:
    """把 dispatch 载荷 merge 进 ``DecisionSnapshot.extra.dispatch``。"""
    try:
        from app.services.paper_trading_generation import generation_patch

        ok = ctx.service.snapshot.merge_decision_snapshot_extra(
            ctx.session.id,
            decision.symbol,
            decision.decision_time,
            {"dispatch": payload, **generation_patch(ctx.session)},
            trade_date=fallback_trade_date,
            create_if_missing=True,
            final_action=decision.action,
            commit=commit,
            linked_trade_id=linked_trade_id
            if linked_trade_id is not None
            else payload.get("trade_id"),
        )
        if not ok:
            logger.error(
                "dispatch 写入未命中且无法创建决策快照 | session=%s symbol=%s "
                "decision_time=%s outcome=%s",
                ctx.session.id,
                decision.symbol,
                decision.decision_time,
                payload.get("outcome"),
            )
        return bool(ok)
    except Exception:  # noqa: BLE001 — 仍必须留下 error，不能当健康
        logger.error(
            "dispatch 写入失败 | session=%s symbol=%s outcome=%s",
            ctx.session.id,
            decision.symbol,
            payload.get("outcome"),
            exc_info=True,
        )
        return False


def _resolve_dispatch_trade_id(trade: Any) -> int | None:
    if trade is None:
        return None
    trade_id = getattr(trade, "id", None)
    return int(trade_id) if trade_id is not None else None


def _classify_order_outcome(trade: Any) -> str | None:
    """按落库的 PaperTrade 状态判定 outcome。

    返回 None 表示"订单服务无返回"（调用方收口为 order_service_no_result）。
    """
    status = str(getattr(trade, "order_status", "") or "").strip().lower()
    if not status:
        return None
    if status in {"rejected", "price_rejected"}:
        return DISPATCH_OUTCOME_ORDER_REJECTED
    if is_slot_occupying_buy_status(status):
        # 在途 / 成交 / 提交不确定：对"是否最终买到"仍未定，但订单已真实进入
        # broker，因此统一记为 submission_unknown 之外的 ordered？——plan §3.4
        # 要求 outcome 反映结果：accepted 类记为 ordered，不确定类记为
        # submission_unknown。
        if status in {"bridge_error", "submission_unknown"}:
            return DISPATCH_OUTCOME_SUBMISSION_UNKNOWN
        return DISPATCH_OUTCOME_ORDER_REJECTED if False else "ordered"
    return "ordered"


def execute_entry_dispatch(
    ctx: DispatchContext,
    decisions: Sequence[EntryDecision],
    *,
    pre_blocked: dict[str, int] | None = None,
) -> DispatchCounters:
    """逐笔派发 OPEN/ADD 并收口 outcome。

    每个决策必须以 plan §3.4 枚举的 outcome 之一收口；任何分支（含异常）都
    不允许留下 ``pending_dispatch``。
    """
    counters = ctx.counters
    gate = ctx.gate
    if pre_blocked:
        for reason, count in pre_blocked.items():
            for _ in range(max(0, int(count or 0))):
                counters.actionable += 1
                counters.incr_blocked(reason)

    if not decisions:
        return counters

    with gate.hold() as acquired:
        if not acquired:
            for decision in decisions:
                counters.actionable += 1
                counters.incr_blocked(DISPATCH_OUTCOME_ORDER_GATE_BLOCKED)
                _write_dispatch(
                    ctx,
                    decision,
                    build_dispatch_payload(
                        outcome=DISPATCH_OUTCOME_ORDER_GATE_BLOCKED,
                        action=decision.action,
                        decision_time=(
                            decision.decision_time.isoformat()
                            if decision.decision_time is not None
                            else None
                        ),
                        max_positions=gate.state.max_positions,
                        reason_detail="未获取账户下单门（与结算/其它下单段互斥）",
                    ),
                    fallback_trade_date=ctx.trade_date,
                )
            return counters

        if not gate.strict_refresh():
            for decision in decisions:
                counters.actionable += 1
                counters.incr_blocked(DISPATCH_OUTCOME_POSITION_SYNC_FAILED)
                _write_dispatch(
                    ctx,
                    decision,
                    build_dispatch_payload(
                        outcome=DISPATCH_OUTCOME_POSITION_SYNC_FAILED,
                        action=decision.action,
                        decision_time=(
                            decision.decision_time.isoformat()
                            if decision.decision_time is not None
                            else None
                        ),
                        max_positions=gate.state.max_positions,
                        reason_detail="broker 持仓/占槽订单 strict 刷新失败，禁止以空仓解释",
                    ),
                    fallback_trade_date=ctx.trade_date,
                )
            return counters

        for decision in decisions:
            _dispatch_single(ctx, decision)

    return counters


def _dispatch_single(ctx: DispatchContext, decision: EntryDecision) -> None:
    counters = ctx.counters
    gate = ctx.gate
    counters.actionable += 1

    decision_time_iso = (
        decision.decision_time.isoformat()
        if decision.decision_time is not None
        else None
    )

    in_lock = False

    def _block(
        reason: str,
        detail: str,
        *,
        occupied_before_count: int | None = None,
        occupied_after_count: int | None = None,
        occupied_symbols: list[str] | None = None,
        price: float | None = None,
        quantity: int | None = None,
        trade_id: int | None = None,
        order_status: str | None = None,
    ) -> None:
        before = (
            occupied_before_count
            if occupied_before_count is not None
            else len(gate.state.occupied)
        )
        after = (
            occupied_after_count
            if occupied_after_count is not None
            else len(gate.state.occupied)
        )
        symbols = (
            occupied_symbols
            if occupied_symbols is not None
            else sorted(gate.state.occupied)
        )
        counters.incr_blocked(reason)
        _write_dispatch(
            ctx,
            decision,
            build_dispatch_payload(
                outcome=reason,
                action=decision.action,
                decision_time=decision_time_iso,
                occupied_before=before,
                occupied_after=after,
                occupied_symbols=symbols,
                max_positions=gate.state.max_positions,
                open_or_uncertain_buy_symbols=sorted(
                    gate.state.open_or_uncertain_buy_symbols
                ),
                reason_detail=detail,
                price=price,
                quantity=quantity,
                trade_id=trade_id,
                order_status=order_status,
            ),
            fallback_trade_date=ctx.trade_date,
            commit=not in_lock,
        )

    if ctx.pre_check is not None:
        pre_reason = ctx.pre_check(decision)
        if pre_reason:
            _block(pre_reason, f"派单前置门禁阻断: {pre_reason}")
            return

    with gate.row_lock() as locked:
        in_lock = True
        if not locked or not gate.sync_ok:
            _block(
                DISPATCH_OUTCOME_POSITION_SYNC_FAILED,
                "行锁内占槽重载失败，禁止以空仓解释",
            )
            return

        occupied_before = set(gate.state.occupied)
        occupied_before_count = len(occupied_before)

        if decision.action == "add":
            if decision.symbol not in gate.state.position_symbols:
                _block(
                    DISPATCH_OUTCOME_ALREADY_POSITION,
                    f"{decision.symbol} ADD 时本地已无持仓",
                    occupied_before_count=occupied_before_count,
                    occupied_after_count=occupied_before_count,
                    occupied_symbols=sorted(occupied_before),
                )
                return
            if decision.symbol in gate.state.open_or_uncertain_buy_symbols:
                _block(
                    DISPATCH_OUTCOME_OPEN_ORDER_EXISTS,
                    f"{decision.symbol} 已有在途/不确定买单，ADD 不重复提交",
                    occupied_before_count=occupied_before_count,
                    occupied_after_count=occupied_before_count,
                    occupied_symbols=sorted(occupied_before),
                )
                return
        else:
            if decision.symbol in occupied_before:
                if (
                    decision.symbol in gate.state.batch_reserved
                    or decision.symbol in gate.state.open_or_uncertain_buy_symbols
                ):
                    reason = DISPATCH_OUTCOME_OPEN_ORDER_EXISTS
                    detail = f"{decision.symbol} 已有在途/不确定买单或本批已占槽"
                else:
                    reason = DISPATCH_OUTCOME_ALREADY_POSITION
                    detail = f"{decision.symbol} 已持仓，OPEN 不重复消耗槽位"
                _block(
                    reason,
                    detail,
                    occupied_before_count=occupied_before_count,
                    occupied_after_count=occupied_before_count,
                    occupied_symbols=sorted(occupied_before),
                )
                return
            if occupied_before_count >= gate.state.max_positions:
                _block(
                    DISPATCH_OUTCOME_CAPACITY_BLOCKED,
                    f"占槽 {occupied_before_count} >= max_positions "
                    f"{gate.state.max_positions}",
                    occupied_before_count=occupied_before_count,
                    occupied_after_count=occupied_before_count,
                    occupied_symbols=sorted(occupied_before),
                )
                return

        price = (
            ctx.price_resolver(decision)
            if ctx.price_resolver is not None
            else (
                decision.price_getter(decision.symbol)
                if decision.price_getter
                else None
            )
        )
        if price is None or price <= 0:
            _block(
                "price_invalid",
                "无法获取有效下单价格",
                occupied_before_count=occupied_before_count,
                occupied_after_count=occupied_before_count,
                occupied_symbols=sorted(occupied_before),
            )
            return

        qty = int(ctx.quantity_resolver(decision.symbol, price) or 0)
        if qty <= 0:
            _block(
                "cash_blocked",
                f"按现金/仓位上限计算的可买数量为 0（price={price}）",
                occupied_before_count=occupied_before_count,
                occupied_after_count=occupied_before_count,
                occupied_symbols=sorted(occupied_before),
                price=price,
            )
            return

        prev_close = (
            ctx.prev_close_resolver(decision)
            if ctx.prev_close_resolver is not None
            else decision.prev_close
        )

        try:
            trade = ctx.service.orders.place_buy_order(
                session=ctx.session,
                symbol=decision.symbol,
                quantity=qty,
                price=price,
                trade_date=ctx.trade_date,
                trigger_code=decision.trigger_code,
                prev_close=prev_close,
                slot_label=ctx.slot_label,
                entry_thesis=decision.entry_thesis,
                commit=False,
            )
        except Exception as exc:  # noqa: BLE001 — 异常也必须收口
            _block(
                DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT,
                f"下单服务异常: {type(exc).__name__}: {exc}",
                occupied_before_count=occupied_before_count,
                occupied_after_count=occupied_before_count,
                occupied_symbols=sorted(occupied_before),
                price=price,
                quantity=qty,
            )
            return

        if trade is None:
            _block(
                DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT,
                "下单服务返回 None（未落库 PaperTrade）",
                occupied_before_count=occupied_before_count,
                occupied_after_count=occupied_before_count,
                occupied_symbols=sorted(occupied_before),
                price=price,
                quantity=qty,
            )
            return
        if getattr(trade, "_idempotent_replay", False):
            status = str(getattr(trade, "order_status", "") or "").strip().lower()
            _block(
                DISPATCH_OUTCOME_IDEMPOTENT_REPLAY,
                "幂等键命中已有买单，不视为新下单",
                occupied_before_count=occupied_before_count,
                occupied_after_count=occupied_before_count,
                occupied_symbols=sorted(occupied_before),
                price=price,
                quantity=qty,
                trade_id=_resolve_dispatch_trade_id(trade),
                order_status=status or None,
            )
            return

        status = str(getattr(trade, "order_status", "") or "").strip().lower()
        outcome = (
            _classify_order_outcome(trade) or DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT
        )
        # 立即成交 filled 不在未终结买单集合中，但必须占本批槽位（T3-8）。
        if should_reserve_batch_slot(status) or outcome in {
            DISPATCH_OUTCOME_ORDERED,
            DISPATCH_OUTCOME_SUBMISSION_UNKNOWN,
        }:
            if outcome != DISPATCH_OUTCOME_ORDER_REJECTED:
                gate.reserve(decision.symbol)
                _project_filled_buy_into_local_position(
                    ctx.service, ctx.session.id, trade
                )
        occupied_after = set(gate.state.occupied)
        if outcome == DISPATCH_OUTCOME_ORDERED:
            counters.ordered += 1
        elif outcome == DISPATCH_OUTCOME_SUBMISSION_UNKNOWN:
            counters.submission_unknown += 1
        else:
            counters.incr_blocked(outcome)

        if ctx.on_ordered is not None and outcome in {
            DISPATCH_OUTCOME_ORDERED,
            DISPATCH_OUTCOME_SUBMISSION_UNKNOWN,
        }:
            ctx.on_ordered(decision.symbol, qty, price)

        trade_id = _resolve_dispatch_trade_id(trade)
        written = _write_dispatch(
            ctx,
            decision,
            build_dispatch_payload(
                outcome=outcome,
                action=decision.action,
                decision_time=decision_time_iso,
                occupied_before=occupied_before_count,
                occupied_after=len(occupied_after),
                occupied_symbols=sorted(occupied_after),
                max_positions=gate.state.max_positions,
                open_or_uncertain_buy_symbols=sorted(
                    gate.state.open_or_uncertain_buy_symbols
                ),
                trade_id=trade_id,
                order_status=status or None,
                price=price,
                quantity=qty,
                reason_detail=None,
            ),
            fallback_trade_date=ctx.trade_date,
            commit=False,
            linked_trade_id=trade_id,
        )
        linked = bool(written and trade_id is not None)
        if not linked:
            linked = bool(
                ctx.service.snapshot.link_decision_snapshot_to_trade(
                    ctx.session.id,
                    trade,
                    ctx.trade_date,
                    decision.decision_time,
                    commit=False,
                )
            )
        if not linked and outcome in {
            DISPATCH_OUTCOME_ORDERED,
            DISPATCH_OUTCOME_SUBMISSION_UNKNOWN,
        }:
            if outcome == DISPATCH_OUTCOME_ORDERED:
                counters.ordered = max(0, counters.ordered - 1)
            else:
                counters.submission_unknown = max(0, counters.submission_unknown - 1)
            counters.incr_blocked(DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT)
            counters.ordered_unlinked += 1
            logger.error(
                "ordered-but-unlinked | session=%s symbol=%s trade_id=%s decision_time=%s",
                ctx.session.id,
                decision.symbol,
                trade_id,
                decision.decision_time,
            )
            _write_dispatch(
                ctx,
                decision,
                build_dispatch_payload(
                    outcome=DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT,
                    action=decision.action,
                    decision_time=decision_time_iso,
                    occupied_before=occupied_before_count,
                    occupied_after=len(occupied_after),
                    occupied_symbols=sorted(occupied_after),
                    max_positions=gate.state.max_positions,
                    trade_id=trade_id,
                    order_status=status or None,
                    reason_detail="下单已落库但决策快照精确链接失败",
                ),
                fallback_trade_date=ctx.trade_date,
                commit=False,
                linked_trade_id=trade_id,
            )
        gate.queue_order_notice(trade)
        try:
            ctx.service.attribution.upsert_trade_attribution(trade.id, commit=False)
        except Exception:  # noqa: BLE001 — 归因不得阻断派单收口
            logger.debug("dispatch attribution upsert failed", exc_info=True)


def finalize_pending_dispatches(
    ctx: DispatchContext,
    decisions: Iterable[EntryDecision],
) -> int:
    """finalize 前断言本轮 actionable 快照不存在 pending_dispatch。

    命中 ``outcome == pending_dispatch`` 的快照会被改写为
    ``order_service_no_result`` 并计入 ``pending_after_finalize``。返回处理条数。
    """
    from app.db.models import DecisionSnapshot, PaperTrade

    patched = 0
    for decision in decisions:
        snap = None
        try:
            query = ctx.service.db.query(DecisionSnapshot).filter(
                DecisionSnapshot.context_type == "paper_trading",
                DecisionSnapshot.context_id == ctx.session.id,
                DecisionSnapshot.symbol == decision.symbol,
            )
            if decision.decision_time is not None:
                query = query.filter(
                    DecisionSnapshot.decision_time == decision.decision_time
                )
            snap = query.order_by(DecisionSnapshot.id.desc()).first()
        except Exception:  # noqa: BLE001
            logger.error(
                "finalize 查询决策快照失败 | session=%s symbol=%s",
                ctx.session.id,
                decision.symbol,
                exc_info=True,
            )
        if snap is None:
            patched += 1
            ctx.counters.pending_after_finalize += 1
            ctx.counters.incr_blocked(DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT)
            logger.error(
                "finalize 找不到 actionable 决策快照 | session=%s symbol=%s decision_time=%s",
                ctx.session.id,
                decision.symbol,
                decision.decision_time,
            )
            payload = build_dispatch_payload(
                outcome=DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT,
                action=decision.action,
                decision_time=(
                    decision.decision_time.isoformat()
                    if decision.decision_time is not None
                    else None
                ),
                reason_detail="finalize 时决策快照不存在，判定为订单服务无结果",
            )
            try:
                ctx.service.snapshot.merge_decision_snapshot_extra(
                    ctx.session.id,
                    decision.symbol,
                    decision.decision_time,
                    {"dispatch": payload},
                    trade_date=ctx.trade_date,
                    create_if_missing=True,
                    final_action=decision.action,
                )
            except Exception:  # noqa: BLE001
                logger.error("finalize 补写缺失快照失败", exc_info=True)
            continue
        extra = snap.extra if isinstance(snap.extra, dict) else {}
        dispatch = extra.get("dispatch") if isinstance(extra, dict) else None
        outcome = dispatch.get("outcome") if isinstance(dispatch, dict) else None
        if outcome in {DISPATCH_OUTCOME_ORDERED, DISPATCH_OUTCOME_SUBMISSION_UNKNOWN}:
            if snap.linked_trade_id is None:
                trade_id = (
                    dispatch.get("trade_id") if isinstance(dispatch, dict) else None
                )
                trade = ctx.service.db.get(PaperTrade, trade_id) if trade_id else None
                linked = False
                if trade is not None:
                    linked = bool(
                        ctx.service.snapshot.link_decision_snapshot_to_trade(
                            ctx.session.id,
                            trade,
                            ctx.trade_date,
                            decision.decision_time,
                        )
                    )
                if not linked:
                    patched += 1
                    if outcome == DISPATCH_OUTCOME_ORDERED:
                        ctx.counters.ordered = max(0, ctx.counters.ordered - 1)
                    else:
                        ctx.counters.submission_unknown = max(
                            0, ctx.counters.submission_unknown - 1
                        )
                    ctx.counters.incr_blocked(DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT)
                    ctx.counters.ordered_unlinked += 1
                    ctx.counters.pending_after_finalize += 1
                    logger.error(
                        "finalize ordered-but-unlinked | session=%s symbol=%s trade_id=%s",
                        ctx.session.id,
                        decision.symbol,
                        trade_id,
                    )
                    payload = build_dispatch_payload(
                        outcome=DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT,
                        action=decision.action,
                        decision_time=(
                            decision.decision_time.isoformat()
                            if decision.decision_time is not None
                            else None
                        ),
                        trade_id=trade_id,
                        reason_detail="finalize 时 ordered 快照仍无 linked_trade_id",
                    )
                    try:
                        ctx.service.snapshot.merge_decision_snapshot_extra(
                            ctx.session.id,
                            decision.symbol,
                            decision.decision_time,
                            {"dispatch": payload},
                            trade_date=ctx.trade_date,
                            linked_trade_id=trade_id,
                        )
                    except Exception:  # noqa: BLE001
                        ctx.service.db.rollback()
                        logger.error("ordered-unlinked 收口写入失败", exc_info=True)
            continue
        if isinstance(dispatch, dict) and outcome not in {
            None,
            "",
            DISPATCH_OUTCOME_PENDING_DISPATCH,
        }:
            continue
        patched += 1
        ctx.counters.pending_after_finalize += 1
        ctx.counters.incr_blocked(DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT)
        logger.error(
            "finalize 后仍为 pending_dispatch | session=%s symbol=%s decision_time=%s dispatch=%s",
            ctx.session.id,
            decision.symbol,
            decision.decision_time,
            type(dispatch).__name__,
        )
        current = dispatch if isinstance(dispatch, dict) else {}
        payload = build_dispatch_payload(
            outcome=DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT,
            action=current.get("action") or decision.action,
            decision_time=(
                decision.decision_time.isoformat()
                if decision.decision_time is not None
                else None
            ),
            occupied_before=current.get("occupied_before"),
            occupied_after=current.get("occupied_after"),
            occupied_symbols=current.get("occupied_symbols"),
            max_positions=current.get("max_positions"),
            open_or_uncertain_buy_symbols=current.get("open_or_uncertain_buy_symbols"),
            reason_detail="finalize 时仍未收口，判定为订单服务无结果",
        )
        payload = {key: payload.get(key) for key in DISPATCH_FIELD_KEYS}
        try:
            snap.extra = {**extra, "dispatch": {**current, **payload}}
            ctx.service.db.commit()
        except Exception:  # noqa: BLE001
            ctx.service.db.rollback()
            logger.warning("pending_dispatch 收口写入失败", exc_info=True)
    return patched


def _project_filled_buy_into_local_position(
    service: Any, session_id: int, trade: Any
) -> None:
    """filled/部分成交买单在同一事务写入本地持仓，供下一进程行锁 reload 可见。"""
    if getattr(trade, "_idempotent_replay", False):
        return
    filled = int(getattr(trade, "filled_quantity", 0) or 0)
    status = str(getattr(trade, "order_status", "") or "").strip().lower()
    qty = filled
    if qty <= 0 and status == "filled":
        qty = int(getattr(trade, "quantity", 0) or 0)
    if qty <= 0:
        return
    symbol = str(getattr(trade, "symbol", "") or "")
    if not symbol:
        return
    extra = dict(trade.extra) if isinstance(getattr(trade, "extra", None), dict) else {}
    already = 0
    try:
        already = int(extra.get(LOCAL_POSITION_PROJECTED_QTY_KEY) or 0)
    except (TypeError, ValueError):
        already = 0
    delta = qty - already
    if delta <= 0:
        return
    pos = (
        service.db.query(PaperPosition)
        .filter(
            PaperPosition.session_id == session_id,
            PaperPosition.symbol == symbol,
        )
        .first()
    )
    if pos is None:
        service.db.add(
            PaperPosition(
                session_id=session_id,
                symbol=symbol,
                quantity=delta,
                avg_cost=float(
                    getattr(trade, "filled_price", None)
                    or getattr(trade, "submitted_price", 0.0)
                    or 0.0
                ),
            )
        )
    else:
        pos.quantity = int(pos.quantity or 0) + delta
    extra[LOCAL_POSITION_PROJECTED_QTY_KEY] = qty
    trade.extra = extra


def snapshot_entry_slot_state(
    service: Any, session_id: int, max_positions: int
) -> dict[str, Any]:
    """strict 读取持仓与占槽买单。失败覆盖写 query_ok=false，不返回健康空集合。"""
    now = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
    limit = int(max_positions or 0)

    def _failed(stage: str) -> dict[str, Any]:
        return {
            "query_ok": False,
            "failed_stage": stage,
            "failed_at": now,
            "occupied": None,
            "max_positions": limit,
            "open_or_uncertain_buy_symbols": None,
            "positions": None,
        }

    try:
        ok_positions, positions = service.reconciler.sync_positions_strict(session_id)
    except Exception:  # noqa: BLE001
        logger.error(
            "entry_slot 持仓 strict 读取失败 | session=%s", session_id, exc_info=True
        )
        return _failed("positions")
    if not ok_positions:
        return _failed("positions")
    try:
        ok_slots, local_slots, broker_slots = (
            service.reconciler.load_slot_occupying_buy_symbols_strict(session_id)
        )
    except Exception:  # noqa: BLE001
        logger.error(
            "entry_slot 订单 strict 读取失败 | session=%s", session_id, exc_info=True
        )
        return _failed("orders")
    if not ok_slots:
        return _failed("orders")
    position_symbols = {
        str(item.get("symbol"))
        for item in positions
        if item.get("symbol") and int(item.get("quantity") or 0) > 0
    }
    buy_symbols = set(local_slots) | set(broker_slots)
    occupied = position_symbols | buy_symbols
    return {
        "query_ok": True,
        "failed_stage": None,
        "failed_at": None,
        "occupied": len(occupied),
        "max_positions": limit,
        "open_or_uncertain_buy_symbols": sorted(buy_symbols),
        "positions": sorted(position_symbols),
    }


def record_entry_slot_counters(incr: Any, slot: dict[str, Any] | None) -> None:
    payload = slot or {}
    if not payload.get("query_ok"):
        incr("entry_slot.query_failed")
        return
    incr("entry_slot.positions", len(payload.get("positions") or []))
    incr(
        "entry_slot.open_or_uncertain_buy_symbols",
        len(payload.get("open_or_uncertain_buy_symbols") or []),
    )
    incr("entry_slot.occupied", int(payload.get("occupied") or 0))
    incr("entry_slot.max_positions", int(payload.get("max_positions") or 0))


def close_add_signals_for_time_stop(
    service: Any,
    session: PaperTradingSession,
    trade_date: str,
    add_signals: list[EntryDecision],
    time_stop_symbols: set[str],
) -> tuple[list[EntryDecision], int]:
    """同周期 time-stop 退出压制 ADD，并收口 dispatch.outcome=time_stop_exit。"""
    remaining: list[EntryDecision] = []
    closed = 0
    for decision in add_signals:
        if decision.symbol not in time_stop_symbols:
            remaining.append(decision)
            continue
        closed += 1
        payload = build_dispatch_payload(
            outcome=DISPATCH_OUTCOME_TIME_STOP_EXIT,
            action=decision.action,
            decision_time=(
                decision.decision_time.isoformat()
                if decision.decision_time is not None
                else None
            ),
            reason_detail="同周期 time_stop 退出，压制 ADD",
        )
        try:
            service.snapshot.merge_decision_snapshot_extra(
                session.id,
                decision.symbol,
                decision.decision_time,
                {"dispatch": payload},
                trade_date=trade_date,
                create_if_missing=True,
                final_action=decision.action,
            )
        except Exception:  # noqa: BLE001
            logger.error(
                "time_stop 压制 ADD 写入失败 | session=%s symbol=%s",
                session.id,
                decision.symbol,
                exc_info=True,
            )
    return remaining, closed
