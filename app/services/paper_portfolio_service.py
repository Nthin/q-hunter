from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select

from app.db.base import SessionLocal
from app.db.models import EventInstance, PaperPortfolioSnapshot, PaperTrade, PaperTradeReplayPoint
from app.db.models import (
    ExecutionAccount,
    ExecutionFill,
    ExecutionIntent,
    ExecutionOrder,
    ExecutionPosition,
    OrchestrationRun,
)

_INITIAL_CASH = 100_000.0
_COMMISSION_RATE = 0.0003
_STAMP_DUTY_RATE = 0.0005
_MIN_COMMISSION = 5.0
_TRANSFER_FEE_RATE = 0.00001


@dataclass(order=True)
class _TimelineAction:
    ts: datetime
    priority: int
    event_id: int
    kind: str = field(compare=False)


@dataclass
class _PendingEntry:
    event_id: int
    symbol: str
    requested_quantity: int
    executed_quantity: int
    entry_price: float
    exit_price: float
    entry_ts: datetime
    exit_ts: datetime
    replay: list[PaperTradeReplayPoint]
    reserved_cash: float


@dataclass
class _PendingBlocked:
    cash_before: float
    position_qty_before: int
    note: str


@dataclass
class _AccountState:
    cash: float = _INITIAL_CASH
    realized_pnl: float = 0.0
    open_entries: dict[int, _PendingEntry] = field(default_factory=dict)


class PaperPortfolioService:
    def build_snapshots(
        self,
        events: list[EventInstance],
        trades_by_event_id: dict[int, PaperTrade],
        replay_by_event_id: dict[int, list[PaperTradeReplayPoint]],
    ) -> list[PaperPortfolioSnapshot]:
        state = _AccountState()
        event_by_id = {event.id: event for event in events}
        pending_blocked: dict[int, _PendingBlocked] = {}
        snapshots_by_event_id: dict[int, PaperPortfolioSnapshot] = {}
        timeline_seq = 0

        actions = _build_timeline_actions(
            events=events,
            trades_by_event_id=trades_by_event_id,
            replay_by_event_id=replay_by_event_id,
        )

        for action in actions:
            event = event_by_id[action.event_id]
            trade = trades_by_event_id[action.event_id]
            replay = replay_by_event_id.get(action.event_id, [])

            if action.kind == "entry":
                _apply_entry(
                    state=state,
                    event=event,
                    trade=trade,
                    replay=replay,
                    pending_blocked=pending_blocked,
                )
                continue

            if action.kind == "exit":
                timeline_seq += 1
                snapshots_by_event_id[action.event_id] = _apply_exit(
                    state=state,
                    event=event,
                    trade=trade,
                    replay=replay,
                    pending_blocked=pending_blocked,
                    timeline_seq=timeline_seq,
                )
                continue

            timeline_seq += 1
            snapshots_by_event_id[action.event_id] = _build_marker_snapshot(
                state=state,
                event=event,
                trade=trade,
                replay=replay,
                asof=action.ts,
                timeline_seq=timeline_seq,
            )

        return [snapshots_by_event_id[event.id] for event in events if event.id in snapshots_by_event_id]

    def get_event_snapshot_from_execution(self, *, event_id: int) -> PaperPortfolioSnapshot | None:
        with SessionLocal() as session:
            run = session.execute(
                select(OrchestrationRun)
                .where(OrchestrationRun.event_id == event_id)
                .order_by(OrchestrationRun.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            if run is None:
                return None

            intent = session.execute(
                select(ExecutionIntent)
                .where(ExecutionIntent.orchestration_run_id == run.id)
                .order_by(ExecutionIntent.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            if intent is None:
                return None

            account_key = "paper-default"
            payload = dict(intent.risk_limits_json or {})
            if isinstance(payload.get("account_key"), str) and payload["account_key"]:
                account_key = payload["account_key"]

            account = session.execute(
                select(ExecutionAccount)
                .where(
                    ExecutionAccount.route_target == intent.route_target,
                    ExecutionAccount.account_key == account_key,
                )
                .limit(1)
            ).scalar_one_or_none()
            position = session.execute(
                select(ExecutionPosition)
                .where(
                    ExecutionPosition.route_target == intent.route_target,
                    ExecutionPosition.account_key == account_key,
                    ExecutionPosition.symbol == intent.symbol,
                )
                .limit(1)
            ).scalar_one_or_none()
            orders = session.execute(
                select(ExecutionOrder)
                .where(ExecutionOrder.execution_intent_id == intent.id)
                .order_by(ExecutionOrder.id.desc())
            ).scalars().all()
            fills = session.execute(
                select(ExecutionFill)
                .where(ExecutionFill.execution_intent_id == intent.id)
                .order_by(ExecutionFill.fill_ts.asc(), ExecutionFill.id.asc())
            ).scalars().all()

            if str(intent.route_target or "") != "paper":
                return None

            if account is None:
                return None

            executed_quantity = (
                sum(int(item.fill_quantity or 0) for item in fills)
                if fills
                else sum(int(item.filled_quantity or 0) for item in orders)
            )

            net_position_delta = 0
            cash_flow = 0.0
            if fills:
                for fill in fills:
                    qty = int(fill.fill_quantity or 0)
                    price = float(fill.fill_price or 0.0)
                    if qty <= 0 or price <= 0:
                        continue
                    side = str(fill.fill_side).upper()
                    if side == "BUY":
                        net_position_delta += qty
                        cash_flow -= price * qty
                    elif side == "SELL":
                        net_position_delta -= qty
                        cash_flow += price * qty
            else:
                for order in orders:
                    qty = int(order.filled_quantity or 0)
                    price = float(order.limit_price or 0.0)
                    if qty <= 0 or price <= 0:
                        continue
                    side = str(order.order_side).upper()
                    if side == "BUY":
                        net_position_delta += qty
                        cash_flow -= price * qty
                    elif side == "SELL":
                        net_position_delta -= qty
                        cash_flow += price * qty

            symbol = intent.symbol
            position_qty_after = int(position.quantity if position is not None else max(net_position_delta, 0))
            position_qty_before = max(position_qty_after - net_position_delta, 0)
            asof_ts = intent.submitted_at
            if fills:
                asof_ts = fills[-1].fill_ts
            elif asof_ts is None:
                asof_ts = intent.updated_at

            cash_before = round(account.cash - cash_flow, 2)
            total_equity = float(account.total_equity)
            position_market_value = float(position.market_value if position is not None else 0.0)
            position_weight = round(position_market_value / total_equity, 4) if total_equity > 0 else 0.0
            return PaperPortfolioSnapshot(
                event_id=event_id,
                symbol=symbol,
                account_action=intent.intent_status,
                asof_ts=asof_ts,
                timeline_seq=None,
                executed_quantity=executed_quantity,
                cash_before=cash_before,
                cash_after=account.cash,
                position_qty_before=position_qty_before,
                position_qty_after=position_qty_after,
                sellable_qty_after=int(
                    position.sellable_quantity if position is not None else 0
                ),
                avg_cost_after=position.avg_cost if position is not None else None,
                mark_price_after=position.mark_price if position is not None else None,
                position_market_value_after=position_market_value,
                total_equity_after=account.total_equity,
                realized_pnl_delta=0.0,
                realized_pnl_after=account.realized_pnl,
                unrealized_pnl_after=account.unrealized_pnl,
                position_weight_after=position_weight,
                open_position_count_after=1
                if position_qty_after > 0
                else 0,
                note="兼容投影：基于 execution account/order/fill/position。",
            )


def _build_timeline_actions(
    events: list[EventInstance],
    trades_by_event_id: dict[int, PaperTrade],
    replay_by_event_id: dict[int, list[PaperTradeReplayPoint]],
) -> list[_TimelineAction]:
    actions: list[_TimelineAction] = []
    for event in events:
        trade = trades_by_event_id[event.id]
        replay = replay_by_event_id.get(event.id, [])
        if (
            trade.trade_status == "closed"
            and trade.entry_ts is not None
            and trade.exit_ts is not None
            and trade.quantity > 0
        ):
            actions.append(
                _TimelineAction(
                    ts=trade.entry_ts,
                    priority=1,
                    event_id=event.id,
                    kind="entry",
                )
            )
            actions.append(
                _TimelineAction(
                    ts=trade.exit_ts,
                    priority=0,
                    event_id=event.id,
                    kind="exit",
                )
            )
            continue

        marker_ts = _resolve_marker_ts(event=event, trade=trade, replay=replay)
        actions.append(
            _TimelineAction(
                ts=marker_ts,
                priority=2,
                event_id=event.id,
                kind="marker",
            )
        )

    return sorted(actions)


def _apply_entry(
    state: _AccountState,
    event: EventInstance,
    trade: PaperTrade,
    replay: list[PaperTradeReplayPoint],
    pending_blocked: dict[int, _PendingBlocked],
) -> None:
    if trade.entry_price is None or trade.exit_price is None or trade.entry_ts is None or trade.exit_ts is None:
        pending_blocked[event.id] = _PendingBlocked(
            cash_before=round(state.cash, 2),
            position_qty_before=_symbol_quantity(state, event.symbol),
            note="纸面交易缺少开平仓价格，资金池未能进入时间线。",
        )
        return

    fill_qty = _resolve_affordable_buy_quantity(
        cash=state.cash,
        execution_price=trade.entry_price,
        requested_qty=trade.quantity,
    )
    if fill_qty <= 0:
        pending_blocked[event.id] = _PendingBlocked(
            cash_before=round(state.cash, 2),
            position_qty_before=_symbol_quantity(state, event.symbol),
            note="资金池现金不足，事件进入时间线但未能完成开仓。",
        )
        return

    buy_cost = _estimate_buy_cost(execution_price=trade.entry_price, quantity=fill_qty)
    reserved_cash = round(trade.entry_price * fill_qty + buy_cost, 2)
    state.cash = round(state.cash - reserved_cash, 2)
    state.open_entries[event.id] = _PendingEntry(
        event_id=event.id,
        symbol=event.symbol,
        requested_quantity=trade.quantity,
        executed_quantity=fill_qty,
        entry_price=trade.entry_price,
        exit_price=trade.exit_price,
        entry_ts=trade.entry_ts,
        exit_ts=trade.exit_ts,
        replay=replay,
        reserved_cash=reserved_cash,
    )


def _apply_exit(
    state: _AccountState,
    event: EventInstance,
    trade: PaperTrade,
    replay: list[PaperTradeReplayPoint],
    pending_blocked: dict[int, _PendingBlocked],
    timeline_seq: int,
) -> PaperPortfolioSnapshot:
    exit_cash_before = round(state.cash, 2)
    exit_position_qty_before = _symbol_quantity(state, event.symbol)
    pending_entry = state.open_entries.pop(event.id, None)
    if pending_entry is None:
        blocked = pending_blocked.pop(event.id, None)
        return _build_snapshot(
            state=state,
            event=event,
            asof=trade.exit_ts or _resolve_marker_ts(event=event, trade=trade, replay=replay),
            account_action="cash_blocked",
            executed_quantity=0,
            cash_before=blocked.cash_before if blocked else round(state.cash, 2),
            position_qty_before=blocked.position_qty_before if blocked else _symbol_quantity(state, event.symbol),
            realized_pnl_delta=0.0,
            note=blocked.note if blocked else "资金池未能跟随该事件完成开仓。",
            timeline_seq=timeline_seq,
        )

    realized_pnl_delta = _resolve_realized_pnl_delta(
        trade=trade,
        pending_entry=pending_entry,
    )
    state.cash = round(
        state.cash + pending_entry.reserved_cash + realized_pnl_delta,
        2,
    )
    state.realized_pnl = round(state.realized_pnl + realized_pnl_delta, 2)

    return _build_snapshot(
        state=state,
        event=event,
        asof=pending_entry.exit_ts,
        account_action=(
            "round_trip"
            if pending_entry.executed_quantity == pending_entry.requested_quantity
            else "round_trip_partial"
        ),
        executed_quantity=pending_entry.executed_quantity,
        cash_before=exit_cash_before,
        position_qty_before=exit_position_qty_before,
        realized_pnl_delta=realized_pnl_delta,
        note=(
            "资金池按 entry/exit 时间线完成一轮纸面开平仓结算。"
            if pending_entry.executed_quantity == pending_entry.requested_quantity
            else "资金池现金不足，仅按可承受仓位完成部分时间线结算。"
        ),
        timeline_seq=timeline_seq,
    )


def _build_marker_snapshot(
    state: _AccountState,
    event: EventInstance,
    trade: PaperTrade,
    replay: list[PaperTradeReplayPoint],
    asof: datetime,
    timeline_seq: int,
) -> PaperPortfolioSnapshot:
    current_symbol_qty = _symbol_quantity(state, event.symbol)
    return _build_snapshot(
        state=state,
        event=event,
        asof=asof,
        account_action=trade.trade_status,
        executed_quantity=0,
        cash_before=round(state.cash, 2),
        position_qty_before=current_symbol_qty,
        realized_pnl_delta=0.0,
        note=_resolve_default_note(trade, replay),
        timeline_seq=timeline_seq,
    )


def _build_snapshot(
    state: _AccountState,
    event: EventInstance,
    asof: datetime,
    account_action: str,
    executed_quantity: int,
    cash_before: float,
    position_qty_before: int,
    realized_pnl_delta: float,
    note: str,
    timeline_seq: int,
) -> PaperPortfolioSnapshot:
    symbol_entries = [entry for entry in state.open_entries.values() if entry.symbol == event.symbol]
    position_qty_after = sum(entry.executed_quantity for entry in symbol_entries)
    symbol_market_value = round(
        sum(_resolve_mark_price(entry, asof) * entry.executed_quantity for entry in symbol_entries),
        2,
    )
    avg_cost_after = (
        round(
            sum(entry.entry_price * entry.executed_quantity for entry in symbol_entries)
            / position_qty_after,
            4,
        )
        if position_qty_after > 0
        else None
    )
    mark_price_after = (
        round(symbol_market_value / position_qty_after, 4)
        if position_qty_after > 0
        else None
    )

    total_market_value = round(
        sum(
            _resolve_mark_price(entry, asof) * entry.executed_quantity
            for entry in state.open_entries.values()
        ),
        2,
    )
    unrealized_pnl_after = round(
        sum(
            (_resolve_mark_price(entry, asof) - entry.entry_price) * entry.executed_quantity
            for entry in state.open_entries.values()
        ),
        2,
    )
    total_equity_after = round(state.cash + total_market_value, 2)
    open_position_count_after = len(
        [entry for entry in state.open_entries.values() if entry.executed_quantity > 0]
    )
    position_weight_after = round(
        symbol_market_value / total_equity_after,
        4,
    ) if total_equity_after > 0 else 0.0

    return PaperPortfolioSnapshot(
        event_id=event.id,
        symbol=event.symbol,
        account_action=account_action,
        asof_ts=asof,
        timeline_seq=timeline_seq,
        executed_quantity=executed_quantity,
        cash_before=round(cash_before, 2),
        cash_after=round(state.cash, 2),
        position_qty_before=position_qty_before,
        position_qty_after=position_qty_after,
        sellable_qty_after=position_qty_after,
        avg_cost_after=avg_cost_after,
        mark_price_after=mark_price_after,
        position_market_value_after=symbol_market_value,
        total_equity_after=total_equity_after,
        realized_pnl_delta=round(realized_pnl_delta, 2),
        realized_pnl_after=round(state.realized_pnl, 2),
        unrealized_pnl_after=unrealized_pnl_after,
        position_weight_after=position_weight_after,
        open_position_count_after=open_position_count_after,
        note=note,
    )


def _resolve_marker_ts(
    event: EventInstance,
    trade: PaperTrade,
    replay: list[PaperTradeReplayPoint],
) -> datetime:
    if replay:
        return replay[-1].ts
    if trade.exit_ts is not None:
        return trade.exit_ts
    if event.end_ts is not None:
        return event.end_ts
    return event.start_ts


def _symbol_quantity(state: _AccountState, symbol: str) -> int:
    return sum(
        entry.executed_quantity
        for entry in state.open_entries.values()
        if entry.symbol == symbol
    )


def _resolve_mark_price(entry: _PendingEntry, asof: datetime) -> float:
    latest_price = entry.entry_price
    for point in entry.replay:
        if point.ts > asof:
            break
        latest_price = point.reference_price
    return latest_price


def _resolve_affordable_buy_quantity(
    cash: float,
    execution_price: float,
    requested_qty: int,
) -> int:
    if requested_qty <= 0:
        return 0

    max_lots = requested_qty // 100
    while max_lots > 0:
        quantity = max_lots * 100
        total_cost = execution_price * quantity + _estimate_buy_cost(
            execution_price=execution_price,
            quantity=quantity,
        )
        if total_cost <= cash:
            return quantity
        max_lots -= 1
    return 0


def _estimate_buy_cost(execution_price: float, quantity: int) -> float:
    notional = execution_price * quantity
    commission = max(notional * _COMMISSION_RATE, _MIN_COMMISSION)
    transfer_fee = notional * _TRANSFER_FEE_RATE
    return round(commission + transfer_fee, 2)


def _estimate_sell_cost(exit_price: float, quantity: int) -> float:
    notional = exit_price * quantity
    commission = max(notional * _COMMISSION_RATE, _MIN_COMMISSION)
    stamp_duty = notional * _STAMP_DUTY_RATE
    transfer_fee = notional * _TRANSFER_FEE_RATE
    return round(commission + stamp_duty + transfer_fee, 2)


def _resolve_realized_pnl_delta(
    trade: PaperTrade,
    pending_entry: _PendingEntry,
) -> float:
    if (
        trade.net_pnl is not None
        and pending_entry.executed_quantity == pending_entry.requested_quantity
    ):
        return round(float(trade.net_pnl), 2)

    sell_cost = _estimate_sell_cost(
        exit_price=pending_entry.exit_price,
        quantity=pending_entry.executed_quantity,
    )
    return round(
        (pending_entry.exit_price - pending_entry.entry_price) * pending_entry.executed_quantity
        - _estimate_buy_cost(
            execution_price=pending_entry.entry_price,
            quantity=pending_entry.executed_quantity,
        )
        - sell_cost,
        2,
    )


def _resolve_default_note(
    trade: PaperTrade,
    replay: list[PaperTradeReplayPoint],
) -> str:
    if trade.trade_status == "blocked":
        return "事件被阻断，资金池保持原有时间线状态。"
    if trade.trade_status == "skipped":
        return "事件未形成可执行仓位，资金池未进入开仓阶段。"
    if replay:
        phases = " -> ".join(point.phase for point in replay)
        return f"资金池沿时间线观察该事件，但未形成现金变动；回放阶段：{phases}。"
    return "资金池保持原有时间线状态。"
