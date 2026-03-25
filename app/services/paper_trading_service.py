from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select

from app.db.base import SessionLocal, ensure_runtime_schema
from app.db.models import EventInstance, PaperPortfolioSnapshot, PaperTrade, PaperTradeReplayPoint
from app.schemas.strategy import StrategyPlan
from app.schemas.paper_trading import (
    EventDecisionResponse,
    PaperPortfolioSnapshotResponse,
    PaperTradeReplayPointSnapshot,
    PaperTradeSnapshot,
)
from app.services.paper_portfolio_service import PaperPortfolioService
from app.services.execution_sync_service import ExecutionSyncService
from app.services.signal_service import build_signal_from_event_instance
from app.services.strategy_service import StrategyService

_A_SHARE_BASE_CAPITAL = 100_000.0
_COMMISSION_RATE = 0.0003
_STAMP_DUTY_RATE = 0.0005
_MIN_COMMISSION = 5.0
_TRANSFER_FEE_RATE = 0.00001


class PaperTradingService:
    def __init__(self) -> None:
        self._strategy_service = StrategyService()
        self._portfolio_service = PaperPortfolioService()
        self._execution_sync_service = ExecutionSyncService()

    def rebuild_from_events(self, session) -> int:
        ensure_runtime_schema()
        events = (
            session.execute(
                select(EventInstance).order_by(
                    EventInstance.start_ts.asc(), EventInstance.id.asc()
                )
            )
            .scalars()
            .all()
        )
        session.execute(delete(PaperTradeReplayPoint))
        session.execute(delete(PaperPortfolioSnapshot))
        session.execute(delete(PaperTrade))

        created = 0
        trades_by_event_id: dict[int, PaperTrade] = {}
        replay_by_event_id: dict[int, list[PaperTradeReplayPoint]] = {}
        for event in events:
            signal = build_signal_from_event_instance(event)
            plan = self._strategy_service.build_plan(event, signal)
            replay, trade = _build_trade_bundle(event=event, plan=plan)
            trades_by_event_id[event.id] = trade
            replay_by_event_id[event.id] = replay
            session.add(trade)
            session.flush()
            for point in replay:
                session.add(point)
            created += 1

        snapshots = self._portfolio_service.build_snapshots(
            events=events,
            trades_by_event_id=trades_by_event_id,
            replay_by_event_id=replay_by_event_id,
        )
        for snapshot in snapshots:
            session.add(snapshot)

        return created

    def get_event_decision(self, event_id: int) -> EventDecisionResponse | None:
        ensure_runtime_schema()
        with SessionLocal() as session:
            event = session.get(EventInstance, event_id)
            if event is None:
                return None

        execution_bundle = self._execution_sync_service.get_event_execution_bundle(
            event_id=event_id
        )
        if execution_bundle is not None:
            execution_intent = execution_bundle.get("intent")
            final_decision = execution_bundle.get("final_decision")
            orchestration_run = execution_bundle.get("orchestration_run")
            execution_portfolio_projection = (
                self._portfolio_service.get_event_snapshot_from_execution(event_id=event_id)
            )
            if execution_intent is not None:
                return _build_event_decision_from_execution(
                    event=event,
                    intent=execution_intent,
                    orders=list(execution_bundle.get("orders") or []),
                    portfolio_projection=execution_portfolio_projection,
                )
            if _should_use_execution_blocked_view(
                run=orchestration_run,
                final_decision=final_decision,
            ):
                return _build_event_decision_blocked_by_gate(
                    event=event,
                    logs=list(execution_bundle.get("logs") or []),
                    run=orchestration_run,
                    final_decision=final_decision,
                )

        with SessionLocal() as session:
            trade = session.execute(
                select(PaperTrade).where(PaperTrade.event_id == event_id)
            ).scalar_one_or_none()
            replay_points = (
                session.execute(
                    select(PaperTradeReplayPoint)
                    .where(PaperTradeReplayPoint.event_id == event_id)
                    .order_by(PaperTradeReplayPoint.seq_no.asc())
                )
                .scalars()
                .all()
            )
            portfolio_snapshot = session.execute(
                select(PaperPortfolioSnapshot).where(
                    PaperPortfolioSnapshot.event_id == event_id
                )
            ).scalar_one_or_none()

        return EventDecisionResponse(
            event_id=event.id,
            symbol=event.symbol,
            strategy_plan=build_strategy_plan_from_trade(trade),
            paper_trade=_to_snapshot(trade),
            replay_path=[_to_replay_snapshot(point) for point in replay_points],
            portfolio_snapshot=_to_portfolio_snapshot(portfolio_snapshot),
        )

    def backfill_strategy_metadata(self) -> int:
        ensure_runtime_schema()
        with SessionLocal() as session:
            return _backfill_trade_strategy_metadata(session)


def _backfill_trade_strategy_metadata(session) -> int:
    trades = (
        session.execute(
            select(PaperTrade).where(
                PaperTrade.operation_profile.is_(None)
                | PaperTrade.strategy_family.is_(None)
                | PaperTrade.strategy_template.is_(None)
                | PaperTrade.expected_edge_bps.is_(None)
                | PaperTrade.strategy_confidence.is_(None)
                | PaperTrade.strategy_rationale.is_(None)
            )
        )
        .scalars()
        .all()
    )
    if not trades:
        return 0

    event_ids = [trade.event_id for trade in trades]
    events = {
        event.id: event
        for event in session.execute(
            select(EventInstance).where(EventInstance.id.in_(event_ids))
        )
        .scalars()
        .all()
    }

    updated = 0
    strategy_service = StrategyService()
    for trade in trades:
        event = events.get(trade.event_id)
        if event is None:
            continue
        signal = build_signal_from_event_instance(event)
        plan = strategy_service.build_plan(event, signal)
        if trade.operation_profile is None:
            trade.operation_profile = plan.operation_profile
            updated += 1
        if trade.strategy_family is None:
            trade.strategy_family = plan.strategy_family
            updated += 1
        if trade.strategy_template is None:
            trade.strategy_template = plan.strategy_template
            updated += 1
        if trade.expected_edge_bps is None:
            trade.expected_edge_bps = plan.expected_edge_bps
            updated += 1
        if trade.strategy_confidence is None:
            trade.strategy_confidence = plan.confidence
            updated += 1
        if trade.strategy_rationale is None:
            trade.strategy_rationale = plan.rationale
            updated += 1

    if updated:
        session.commit()

    return updated


def _build_trade_bundle(
    event: EventInstance,
    plan,
) -> tuple[list[PaperTradeReplayPoint], PaperTrade]:
    if plan.target_position_pct <= 0:
        replay = [
            _make_replay_point(
                event=event,
                seq_no=1,
                phase="blocked",
                minutes_after_start=0,
                reference_price=_resolve_entry_reference_price(event),
                liquidity_score=_resolve_liquidity_score(event),
                note="风险档位阻断交易，停止进入回放执行阶段。",
            )
        ]
        return replay, PaperTrade(
            event_id=event.id,
            symbol=event.symbol,
            operation_profile=plan.operation_profile,
            strategy_family=plan.strategy_family,
            strategy_template=plan.strategy_template,
            strategy_name=plan.strategy_name,
            strategy_action=plan.action,
            policy_hint=plan.policy_hint,
            trade_status="blocked",
            target_position_pct=plan.target_position_pct,
            entry_delay_minutes=plan.entry_delay_minutes,
            planned_holding_minutes=plan.planned_holding_minutes,
            expected_edge_bps=plan.expected_edge_bps,
            strategy_confidence=plan.confidence,
            strategy_rationale=plan.rationale,
            quantity=0,
            note="风险过高，纸面账户未开仓。",
        )

    entry_reference = _resolve_entry_reference_price(event)
    quantity = _resolve_quantity(
        entry_price=entry_reference,
        target_position_pct=plan.target_position_pct,
    )
    if quantity <= 0:
        replay = [
            _make_replay_point(
                event=event,
                seq_no=1,
                phase="observe",
                minutes_after_start=0,
                reference_price=entry_reference,
                low_price=round(entry_reference * 0.998, 4),
                high_price=round(entry_reference * 1.002, 4),
                liquidity_score=_resolve_liquidity_score(event),
                note="事件触发后进入观察阶段，但仓位不足以形成一手委托。",
            ),
            _make_replay_point(
                event=event,
                seq_no=2,
                phase="skipped",
                minutes_after_start=plan.entry_delay_minutes,
                reference_price=entry_reference,
                low_price=round(entry_reference * 0.999, 4),
                high_price=round(entry_reference * 1.001, 4),
                liquidity_score=_resolve_liquidity_score(event),
                note="仓位折算后不足 100 股，按 A 股最小交易单位跳过。",
            ),
        ]
        return replay, PaperTrade(
            event_id=event.id,
            symbol=event.symbol,
            operation_profile=plan.operation_profile,
            strategy_family=plan.strategy_family,
            strategy_template=plan.strategy_template,
            strategy_name=plan.strategy_name,
            strategy_action=plan.action,
            policy_hint=plan.policy_hint,
            trade_status="skipped",
            target_position_pct=plan.target_position_pct,
            entry_delay_minutes=plan.entry_delay_minutes,
            planned_holding_minutes=plan.planned_holding_minutes,
            expected_edge_bps=plan.expected_edge_bps,
            strategy_confidence=plan.confidence,
            strategy_rationale=plan.rationale,
            quantity=0,
            note="仓位折算后不足 100 股，按 A 股最小交易单位跳过。",
        )

    replay = _build_closed_replay(event=event, plan=plan, entry_price=entry_reference)
    entry_ts = event.start_ts + timedelta(minutes=plan.entry_delay_minutes)
    entry_point = _find_phase(replay, "entry")
    exit_point = _find_phase(replay, "exit")
    drawdown_point = _find_phase(replay, "drawdown")
    entry_price = entry_point.reference_price if entry_point else entry_reference
    exit_price = exit_point.reference_price if exit_point else entry_price
    exit_ts = entry_ts + timedelta(minutes=plan.planned_holding_minutes)
    gross_pnl = round((exit_price - entry_price) * quantity, 2)
    fees = _estimate_cost(
        entry_price=entry_price,
        exit_price=exit_price,
        quantity=quantity,
    )
    net_pnl = round(gross_pnl - fees, 2)
    gross_return_bps = round((exit_price / max(entry_price, 1e-6) - 1) * 10_000, 2)
    net_return_bps = round(net_pnl / max(entry_price * quantity, 1e-6) * 10_000, 2)
    drawdown_bps = _resolve_drawdown_bps(
        entry_price=entry_price,
        drawdown_price=drawdown_point.reference_price
        if drawdown_point
        else entry_price,
    )

    return replay, PaperTrade(
        event_id=event.id,
        symbol=event.symbol,
        operation_profile=plan.operation_profile,
        strategy_family=plan.strategy_family,
        strategy_template=plan.strategy_template,
        strategy_name=plan.strategy_name,
        strategy_action=plan.action,
        policy_hint=plan.policy_hint,
        trade_status="closed",
        target_position_pct=plan.target_position_pct,
        entry_delay_minutes=plan.entry_delay_minutes,
        planned_holding_minutes=plan.planned_holding_minutes,
        expected_edge_bps=plan.expected_edge_bps,
        strategy_confidence=plan.confidence,
        strategy_rationale=plan.rationale,
        entry_ts=entry_ts,
        exit_ts=exit_ts,
        entry_price=entry_price,
        exit_price=exit_price,
        quantity=quantity,
        gross_pnl=gross_pnl,
        net_pnl=net_pnl,
        gross_return_bps=gross_return_bps,
        net_return_bps=net_return_bps,
        max_drawdown_bps=drawdown_bps,
        note=_build_trade_note(plan.policy_hint, replay),
    )


def _build_closed_replay(
    event: EventInstance,
    plan,
    entry_price: float,
) -> list[PaperTradeReplayPoint]:
    intraday_path = _resolve_intraday_price_path(
        event=event, plan=plan, entry_price=entry_price
    )
    liquidity_score = _resolve_liquidity_score(event)

    return [
        _make_replay_point(
            event=event,
            seq_no=1,
            phase="observe",
            minutes_after_start=0,
            reference_price=entry_price,
            low_price=round(entry_price * 0.998, 4),
            high_price=round(entry_price * 1.002, 4),
            liquidity_score=liquidity_score,
            note="事件触发后进入观察阶段，等待策略确认。",
        ),
        _make_replay_point(
            event=event,
            seq_no=2,
            phase="entry",
            minutes_after_start=plan.entry_delay_minutes,
            reference_price=intraday_path["entry_price"],
            low_price=round(intraday_path["entry_price"] * 0.997, 4),
            high_price=round(intraday_path["entry_price"] * 1.003, 4),
            liquidity_score=round(max(liquidity_score - 0.05, 0.1), 4),
            note="按策略延迟后以买卖一近似价纸面入场。",
        ),
        _make_replay_point(
            event=event,
            seq_no=3,
            phase="drawdown",
            minutes_after_start=plan.entry_delay_minutes
            + max(plan.planned_holding_minutes // 3, 1),
            reference_price=intraday_path["drawdown_price"],
            low_price=round(intraday_path["drawdown_price"] * 0.998, 4),
            high_price=round(intraday_path["drawdown_price"] * 1.002, 4),
            liquidity_score=round(max(liquidity_score - 0.12, 0.08), 4),
            note="持有期间经历的最大回撤片段。",
        ),
        _make_replay_point(
            event=event,
            seq_no=4,
            phase="exit",
            minutes_after_start=plan.entry_delay_minutes + plan.planned_holding_minutes,
            reference_price=intraday_path["exit_price"],
            low_price=round(intraday_path["exit_price"] * 0.997, 4),
            high_price=round(intraday_path["exit_price"] * 1.003, 4),
            liquidity_score=round(max(liquidity_score - 0.08, 0.1), 4),
            note="持有周期结束，按简化事件驱动回放口径平仓。",
        ),
    ]


def _resolve_intraday_price_path(
    event: EventInstance, plan, entry_price: float
) -> dict[str, float]:
    gross_return_bps = _resolve_return_bps(event=event, plan=plan)
    drawdown_bps = _resolve_drawdown_bps_hint(event=event, plan=plan)
    entry_slip_bps = _resolve_entry_slippage_bps(event=event, plan=plan)

    realized_entry_price = round(entry_price * (1 + entry_slip_bps / 10_000), 4)
    drawdown_price = round(realized_entry_price * (1 - drawdown_bps / 10_000), 4)
    exit_price = round(realized_entry_price * (1 + gross_return_bps / 10_000), 4)

    return {
        "entry_price": realized_entry_price,
        "drawdown_price": drawdown_price,
        "exit_price": exit_price,
    }


def _make_replay_point(
    event: EventInstance,
    seq_no: int,
    phase: str,
    minutes_after_start: int,
    reference_price: float,
    low_price: float | None = None,
    high_price: float | None = None,
    liquidity_score: float | None = None,
    note: str | None = None,
) -> PaperTradeReplayPoint:
    return PaperTradeReplayPoint(
        event_id=event.id,
        seq_no=seq_no,
        phase=phase,
        ts=event.start_ts + timedelta(minutes=minutes_after_start),
        reference_price=reference_price,
        low_price=low_price,
        high_price=high_price,
        liquidity_score=liquidity_score,
        note=note,
    )


def _find_phase(
    replay: list[PaperTradeReplayPoint],
    phase: str,
) -> PaperTradeReplayPoint | None:
    for point in replay:
        if point.phase == phase:
            return point
    return None


def _resolve_entry_reference_price(event: EventInstance) -> float:
    severity = event.severity or 0.5
    symbol_seed = (sum(ord(char) for char in event.symbol) % 700) / 10
    return round(12 + symbol_seed + severity * 18, 2)


def _resolve_quantity(entry_price: float, target_position_pct: float) -> int:
    notional = _A_SHARE_BASE_CAPITAL * target_position_pct
    lots = int(notional / max(entry_price * 100, 1e-6))
    return max(lots, 0) * 100


def _resolve_return_bps(event: EventInstance, plan) -> float:
    severity = event.severity or 0.0
    type_alpha = {
        "book_flicker": -6.0,
        "imbalance_spike": 10.0,
        "trade_intensity_spike": 16.0,
    }.get(event.event_type_code, 0.0)
    policy_adjustment = {
        "ALLOW": 5.0,
        "DEFER": 1.5,
        "THROTTLE": -3.0,
        "BLOCK": -18.0,
    }.get(plan.policy_hint, 0.0)
    weak_label_bonus = 3.0 if event.weak_label_hit else -1.0
    return round(type_alpha + policy_adjustment + weak_label_bonus + severity * 14.0, 2)


def _resolve_drawdown_bps_hint(event: EventInstance, plan) -> float:
    severity = event.severity or 0.0
    policy_risk = {
        "ALLOW": 16.0,
        "DEFER": 24.0,
        "THROTTLE": 32.0,
        "BLOCK": 8.0,
    }.get(plan.policy_hint, 20.0)
    return round(policy_risk + severity * 18.0, 2)


def _resolve_entry_slippage_bps(event: EventInstance, plan) -> float:
    severity = event.severity or 0.0
    base_slippage = {
        "book_flicker": 2.5,
        "imbalance_spike": 3.5,
        "trade_intensity_spike": 4.5,
    }.get(event.event_type_code, 2.0)
    policy_slippage = {
        "ALLOW": 0.5,
        "DEFER": 0.8,
        "THROTTLE": 1.2,
        "BLOCK": 0.0,
    }.get(plan.policy_hint, 0.0)
    return round(base_slippage + policy_slippage + severity * 2.2, 2)


def _resolve_liquidity_score(event: EventInstance) -> float:
    severity = event.severity or 0.0
    base_score = {
        "book_flicker": 0.46,
        "imbalance_spike": 0.58,
        "trade_intensity_spike": 0.52,
    }.get(event.event_type_code, 0.5)
    return round(max(0.08, min(0.95, base_score - severity * 0.18)), 4)


def _resolve_drawdown_bps(entry_price: float, drawdown_price: float) -> float:
    if drawdown_price >= entry_price:
        return 0.0
    return round((1 - drawdown_price / max(entry_price, 1e-6)) * 10_000, 2)


def _estimate_cost(entry_price: float, exit_price: float, quantity: int) -> float:
    entry_notional = entry_price * quantity
    exit_notional = exit_price * quantity
    commission = max(entry_notional * _COMMISSION_RATE, _MIN_COMMISSION) + max(
        exit_notional * _COMMISSION_RATE,
        _MIN_COMMISSION,
    )
    transfer_fee = (entry_notional + exit_notional) * _TRANSFER_FEE_RATE
    stamp_duty = exit_notional * _STAMP_DUTY_RATE
    return round(commission + transfer_fee + stamp_duty, 2)


def _build_trade_note(policy_hint: str, replay: list[PaperTradeReplayPoint]) -> str:
    if policy_hint == "THROTTLE":
        prefix = "按降频策略执行，纸面仓位已收缩。"
    elif policy_hint == "DEFER":
        prefix = "按延后确认策略执行，等待窗口后再入场。"
    elif policy_hint == "ALLOW":
        prefix = "信号允许试探性执行，记录短线纸面表现。"
    else:
        prefix = "策略未执行。"

    phases = " → ".join(point.phase for point in replay)
    return f"{prefix} 回放阶段：{phases}。"


def _to_snapshot(trade: PaperTrade | None) -> PaperTradeSnapshot | None:
    if trade is None:
        return None

    return PaperTradeSnapshot(
        event_id=trade.event_id,
        symbol=trade.symbol,
        operation_profile=trade.operation_profile,
        strategy_family=trade.strategy_family,
        strategy_template=trade.strategy_template,
        strategy_name=trade.strategy_name,
        strategy_action=trade.strategy_action,
        policy_hint=trade.policy_hint,
        trade_status=trade.trade_status,
        target_position_pct=trade.target_position_pct,
        entry_delay_minutes=trade.entry_delay_minutes,
        planned_holding_minutes=trade.planned_holding_minutes,
        expected_edge_bps=trade.expected_edge_bps,
        strategy_confidence=trade.strategy_confidence,
        strategy_rationale=trade.strategy_rationale,
        entry_ts=_format_dt(trade.entry_ts),
        exit_ts=_format_dt(trade.exit_ts),
        entry_price=trade.entry_price,
        exit_price=trade.exit_price,
        quantity=trade.quantity,
        gross_pnl=trade.gross_pnl,
        net_pnl=trade.net_pnl,
        gross_return_bps=trade.gross_return_bps,
        net_return_bps=trade.net_return_bps,
        max_drawdown_bps=trade.max_drawdown_bps,
        note=trade.note,
    )


def _to_replay_snapshot(
    point: PaperTradeReplayPoint,
) -> PaperTradeReplayPointSnapshot:
    return PaperTradeReplayPointSnapshot(
        seq_no=point.seq_no,
        phase=point.phase,
        ts=_format_dt(point.ts) or "",
        reference_price=point.reference_price,
        low_price=point.low_price,
        high_price=point.high_price,
        liquidity_score=point.liquidity_score,
        note=point.note,
    )


def _to_portfolio_snapshot(
    snapshot: PaperPortfolioSnapshot | None,
) -> PaperPortfolioSnapshotResponse | None:
    if snapshot is None:
        return None

    return PaperPortfolioSnapshotResponse(
        event_id=snapshot.event_id,
        symbol=snapshot.symbol,
        account_action=snapshot.account_action,
        asof_ts=_format_dt(snapshot.asof_ts),
        timeline_seq=snapshot.timeline_seq,
        executed_quantity=snapshot.executed_quantity,
        cash_before=snapshot.cash_before,
        cash_after=snapshot.cash_after,
        position_qty_before=snapshot.position_qty_before,
        position_qty_after=snapshot.position_qty_after,
        sellable_qty_after=snapshot.sellable_qty_after,
        avg_cost_after=snapshot.avg_cost_after,
        mark_price_after=snapshot.mark_price_after,
        position_market_value_after=snapshot.position_market_value_after,
        total_equity_after=snapshot.total_equity_after,
        realized_pnl_delta=snapshot.realized_pnl_delta,
        realized_pnl_after=snapshot.realized_pnl_after,
        unrealized_pnl_after=snapshot.unrealized_pnl_after,
        position_weight_after=snapshot.position_weight_after,
        open_position_count_after=snapshot.open_position_count_after,
        note=snapshot.note,
    )


def _merge_historical_strategy_metadata(plan, trade: PaperTrade):
    return plan.model_copy(
        update={
            "operation_profile": trade.operation_profile or plan.operation_profile,
            "strategy_family": trade.strategy_family or plan.strategy_family,
            "strategy_template": trade.strategy_template or trade.strategy_name or plan.strategy_template,
            "strategy_name": trade.strategy_name or plan.strategy_name,
            "action": trade.strategy_action or plan.action,
            "policy_hint": trade.policy_hint or plan.policy_hint,
            "target_position_pct": trade.target_position_pct
            if trade.target_position_pct is not None
            else plan.target_position_pct,
            "entry_delay_minutes": trade.entry_delay_minutes
            if trade.entry_delay_minutes is not None
            else plan.entry_delay_minutes,
            "planned_holding_minutes": trade.planned_holding_minutes
            if trade.planned_holding_minutes is not None
            else plan.planned_holding_minutes,
            "expected_edge_bps": trade.expected_edge_bps
            if trade.expected_edge_bps is not None
            else plan.expected_edge_bps,
            "confidence": trade.strategy_confidence
            if trade.strategy_confidence is not None
            else plan.confidence,
            "rationale": trade.strategy_rationale or plan.rationale,
        }
    )


def _require_non_empty_str(value: str | None) -> str | None:
    if not isinstance(value, str) or value == "":
        return None
    return value


def build_strategy_plan_from_trade(trade: PaperTrade | None) -> StrategyPlan | None:
    if trade is None:
        return None

    symbol = _require_non_empty_str(trade.symbol)
    if symbol is None:
        return None

    operation_profile = _require_non_empty_str(trade.operation_profile)
    if operation_profile is None:
        return None

    strategy_family = _require_non_empty_str(trade.strategy_family)
    if strategy_family is None:
        return None

    strategy_template = _require_non_empty_str(trade.strategy_template)
    if strategy_template is None:
        strategy_template = _require_non_empty_str(trade.strategy_name)
    if strategy_template is None:
        return None

    strategy_name = _require_non_empty_str(trade.strategy_name)
    if strategy_name is None:
        return None

    action = _require_non_empty_str(trade.strategy_action)
    if action is None:
        return None

    policy_hint = _require_non_empty_str(trade.policy_hint)
    if policy_hint is None:
        return None

    rationale = _require_non_empty_str(trade.strategy_rationale)
    if rationale is None:
        return None

    target_position_pct = trade.target_position_pct
    if target_position_pct is None:
        return None

    entry_delay_minutes = trade.entry_delay_minutes
    if entry_delay_minutes is None:
        return None

    planned_holding_minutes = trade.planned_holding_minutes
    if planned_holding_minutes is None:
        return None

    expected_edge_bps = trade.expected_edge_bps
    if expected_edge_bps is None:
        return None

    confidence = trade.strategy_confidence
    if confidence is None:
        return None

    return StrategyService().build_plan_from_snapshot(
        event_id=trade.event_id,
        symbol=symbol,
        operation_profile=operation_profile,
        strategy_family=strategy_family,
        strategy_template=strategy_template,
        strategy_name=strategy_name,
        action=action,
        policy_hint=policy_hint,
        target_position_pct=float(target_position_pct),
        entry_delay_minutes=int(entry_delay_minutes),
        planned_holding_minutes=int(planned_holding_minutes),
        expected_edge_bps=float(expected_edge_bps),
        confidence=float(confidence),
        rationale=rationale,
    )


def _build_event_decision_from_execution(
    *,
    event: EventInstance,
    intent,
    orders: list,
    portfolio_projection: PaperPortfolioSnapshot | None,
) -> EventDecisionResponse:
    strategy_plan = _build_strategy_plan_from_execution(intent=intent)
    paper_trade = _build_paper_trade_snapshot_from_execution(
        event=event,
        intent=intent,
        orders=orders,
    )
    portfolio = _to_portfolio_snapshot(portfolio_projection) or _build_portfolio_snapshot_from_execution(
        event=event,
        intent=intent,
        orders=orders,
    )
    return EventDecisionResponse(
        event_id=event.id,
        symbol=event.symbol,
        strategy_plan=strategy_plan,
        paper_trade=paper_trade,
        replay_path=[],
        portfolio_snapshot=portfolio,
    )


def _build_event_decision_blocked_by_gate(
    *,
    event: EventInstance,
    logs: list,
    run,
    final_decision,
) -> EventDecisionResponse:
    note = "当前 execution 链路尚未生成 ExecutionIntent。"
    route_target = "paper"
    run_status = getattr(run, "run_status", None)
    if final_decision is not None and bool(getattr(final_decision, "required_manual_review", False)):
        decision_status = getattr(final_decision, "decision_status", None)
        if decision_status == "rejected":
            note = "人工审核未通过，当前不会生成 ExecutionIntent。"
        elif run_status == "awaiting_manual_review":
            note = "等待人工审核通过后才可生成 ExecutionIntent。"
    if logs:
        reason = getattr(logs[-1], "reason", None)
        if isinstance(reason, str) and reason:
            note = reason
    if final_decision is not None:
        route_candidate = getattr(final_decision, "route_candidate", None)
        if isinstance(route_candidate, str) and route_candidate:
            route_target = route_candidate
    return EventDecisionResponse(
        event_id=event.id,
        symbol=event.symbol,
        strategy_plan=_build_blocked_strategy_plan(event=event, note=note),
        paper_trade=PaperTradeSnapshot(
            event_id=event.id,
            symbol=event.symbol,
            strategy_name="execution-gate",
            strategy_action="blocked",
            policy_hint="BLOCK",
            trade_status="blocked",
            quantity=0,
            execution_intent_id=None,
            execution_route_target=route_target,
            execution_intent_status="blocked",
            execution_order_count=0,
            execution_fill_count=0,
            note=note,
        ),
        replay_path=[],
        portfolio_snapshot=None,
    )


def _should_use_execution_blocked_view(*, run, final_decision) -> bool:
    if final_decision is not None:
        return True
    if run is None:
        return False
    run_status = getattr(run, "run_status", None)
    return run_status == "awaiting_manual_review"


def _build_strategy_plan_from_execution(*, intent):
    action = str(getattr(intent, "decision_action", "hold") or "hold")
    policy_hint = _resolve_execution_policy_hint(intent)
    orchestration_run_id = int(getattr(intent, "orchestration_run_id", 0) or 0)
    raw_payload = dict(getattr(intent, "risk_limits_json", {}) or {})
    event_id = int(raw_payload.get("event_id") or orchestration_run_id)

    return StrategyPlan(
        event_id=event_id,
        symbol=getattr(intent, "symbol", "unknown"),
        operation_profile="execution-compat",
        strategy_family="execution-intent",
        strategy_template="execution-order-plan",
        strategy_name="execution-intent",
        action=action,
        policy_hint=policy_hint,
        target_position_pct=0.0,
        entry_delay_minutes=0,
        planned_holding_minutes=0,
        expected_edge_bps=0.0,
        confidence=1.0,
        rationale=str(getattr(intent, "rationale", "execution compatibility view")),
    )


def _resolve_execution_policy_hint(intent) -> str:
    action = str(getattr(intent, "decision_action", "") or "").lower()
    if action in {"force_exit", "block"}:
        return "BLOCK"
    if action in {"reduce_position", "throttle_size"}:
        return "THROTTLE"
    if action == "defer_entry":
        return "DEFER"
    return "ALLOW"


def _build_blocked_strategy_plan(*, event: EventInstance, note: str):
    return StrategyPlan(
        event_id=event.id,
        symbol=event.symbol,
        operation_profile="manual-review-gate",
        strategy_family="execution-gate",
        strategy_template="manual-review-before-execution",
        strategy_name="execution-gate",
        action="blocked",
        policy_hint="BLOCK",
        target_position_pct=0.0,
        entry_delay_minutes=0,
        planned_holding_minutes=0,
        expected_edge_bps=0.0,
        confidence=1.0,
        rationale=note,
    )


def _build_paper_trade_snapshot_from_execution(*, event: EventInstance, intent, orders: list):
    filled_orders = [item for item in orders if getattr(item, "order_status", "") == "filled"]
    total_qty = sum(int(getattr(item, "filled_quantity", 0) or 0) for item in filled_orders)
    first_limit = None
    for item in filled_orders:
        price = getattr(item, "limit_price", None)
        if isinstance(price, (int, float)):
            first_limit = float(price)
            break
    return PaperTradeSnapshot(
        event_id=event.id,
        symbol=event.symbol,
        strategy_name="execution-intent",
        strategy_action=getattr(intent, "decision_action", "hold"),
        policy_hint=_resolve_execution_policy_hint(intent),
        trade_status=getattr(intent, "intent_status", "unknown"),
        target_position_pct=None,
        entry_delay_minutes=None,
        planned_holding_minutes=None,
        quantity=total_qty,
        entry_price=first_limit,
        exit_price=None,
        execution_intent_id=getattr(intent, "id", None),
        execution_route_target=getattr(intent, "route_target", None),
        execution_intent_status=getattr(intent, "intent_status", None),
        execution_order_count=len(orders),
        execution_fill_count=len(filled_orders),
        note="兼容视图：优先来自 execution_intent/execution_orders。",
    )


def _build_portfolio_snapshot_from_execution(*, event: EventInstance, intent, orders: list):
    position_after = 0
    for item in orders:
        qty = int(getattr(item, "filled_quantity", 0) or 0)
        side = str(getattr(item, "order_side", "")).upper()
        if side == "BUY":
            position_after += qty
        elif side == "SELL":
            position_after -= qty
    position_after = max(position_after, 0)
    cash_before = 100_000.0
    trade_notional = 0.0
    for item in orders:
        qty = int(getattr(item, "filled_quantity", 0) or 0)
        price = getattr(item, "limit_price", None)
        if not isinstance(price, (int, float)):
            continue
        side = str(getattr(item, "order_side", "")).upper()
        if side == "BUY":
            trade_notional -= float(price) * qty
        elif side == "SELL":
            trade_notional += float(price) * qty
    cash_after = round(cash_before + trade_notional, 2)
    return PaperPortfolioSnapshotResponse(
        event_id=event.id,
        symbol=event.symbol,
        account_action=getattr(intent, "intent_status", "unknown"),
        asof_ts=_format_dt(getattr(intent, "submitted_at", None)),
        timeline_seq=None,
        executed_quantity=position_after,
        cash_before=cash_before,
        cash_after=cash_after,
        position_qty_before=0,
        position_qty_after=position_after,
        sellable_qty_after=position_after,
        avg_cost_after=None,
        mark_price_after=None,
        position_market_value_after=0.0,
        total_equity_after=cash_after,
        realized_pnl_delta=0.0,
        realized_pnl_after=0.0,
        unrealized_pnl_after=0.0,
        position_weight_after=0.0,
        open_position_count_after=1 if position_after > 0 else 0,
        execution_account_route=getattr(intent, "route_target", None),
        execution_account_key="paper-default",
        note="兼容视图：基于 execution orders 估算。",
    )


def _format_dt(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()
