from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from typing import Sequence

from app.schemas.historical_eval import (
    HistoricalPaperTradeSnapshot,
    HistoricalPaperTradeStatus,
    HistoricalPortfolioSnapshotResponse,
    HistoricalReplayPhase,
    HistoricalReplayPointSnapshot,
    HistoricalStrategyPlan,
)
from app.services.historical_event_detector import HistoricalEventCandidate
from app.services.historical_market_data_service import (
    HistoricalBar,
    HistoricalEvalValidationError,
)
from app.services.strategy_formula_engine import FormulaEngine, OpenPosition


REPLAY_VERSION = "v1_fixed_holding_close_exit"
INITIAL_CASH = 100000.0
TARGET_POSITION_PCT = 1.0
LOT_SIZE = 100
COMMISSION_RATE = 0.0003
MIN_COMMISSION = 5.0
STAMP_TAX_RATE = 0.0005
FIXED_HOLDING_TRADING_DAYS = 5

REPLAY_STATUS_ORDER: tuple[HistoricalPaperTradeStatus, ...] = (
    "insufficient_future_bars",
    "invalid_entry_bar",
    "skipped_risk_control",
    "skipped_insufficient_cash",
    "invalid_hold_bar",
    "invalid_exit_bar",
    "completed",
)


@dataclass(frozen=True, slots=True)
class HistoricalReplayResult:
    event_key: str
    symbol: str
    strategy_plan: HistoricalStrategyPlan
    paper_trade: HistoricalPaperTradeSnapshot | None
    replay_version: str
    entry_date: str | None
    exit_date: str | None
    entry_price: float | None
    exit_price: float | None
    quantity: int | None
    holding_days: int | None
    trade_status: HistoricalPaperTradeStatus
    gross_pnl: float | None
    net_pnl: float | None
    gross_return_bps: float | None
    net_return_bps: float | None
    max_drawdown_bps: float | None
    replay_path: list[HistoricalReplayPointSnapshot]
    portfolio_snapshot: HistoricalPortfolioSnapshotResponse | None


@dataclass(frozen=True, slots=True)
class ResolvedReplayContext:
    trade_date: str
    observed_last_date: str | None
    entry_date: str | None
    hold_dates: tuple[str, str, str, str] | None
    exit_date: str | None
    bar_map: dict[str, HistoricalBar]
    trade_dates: list[str]
    entry_bar: HistoricalBar | None
    exit_bar: HistoricalBar | None
    failed_hold_index: int | None


def _resolve_holding_window(
    *,
    trade_dates: Sequence[str],
    entry_date: str,
) -> tuple[tuple[str, str, str, str], str]:
    entry_index = _trade_date_index(trade_dates, entry_date)
    if entry_index is None:
        raise HistoricalEvalValidationError("entry_date not found in trade_dates")

    hold_date_1 = _trade_date_at_offset(trade_dates, entry_index, 0)
    hold_date_2 = _trade_date_at_offset(trade_dates, entry_index, 1)
    hold_date_3 = _trade_date_at_offset(trade_dates, entry_index, 2)
    hold_date_4 = _trade_date_at_offset(trade_dates, entry_index, 3)
    exit_date = _trade_date_at_offset(trade_dates, entry_index, FIXED_HOLDING_TRADING_DAYS - 1)
    if None in (hold_date_1, hold_date_2, hold_date_3, hold_date_4, exit_date):
        raise HistoricalEvalValidationError("insufficient trade_dates for fixed holding window")

    return (str(hold_date_1), str(hold_date_2), str(hold_date_3), str(hold_date_4)), str(exit_date)


def _build_replay_context(
    *,
    trade_date: str,
    observed_last_date: str | None,
    entry_date: str | None,
    trade_dates: list[str],
    bar_map: dict[str, HistoricalBar],
    strict_window: bool,
) -> ResolvedReplayContext:
    entry_index = _trade_date_index(trade_dates, entry_date) if entry_date is not None else None
    if entry_date is not None and entry_index is None:
        raise HistoricalEvalValidationError("entry_date not found in trade_dates")

    hold_dates: tuple[str, str, str, str] | None = None
    exit_date: str | None = None
    if strict_window and entry_date is not None and entry_index is not None:
        hold_dates, exit_date = _resolve_holding_window(trade_dates=trade_dates, entry_date=entry_date)

    entry_bar = bar_map.get(entry_date) if entry_date is not None else None
    exit_bar = bar_map.get(exit_date) if exit_date is not None else None
    return ResolvedReplayContext(
        trade_date=trade_date,
        observed_last_date=observed_last_date,
        entry_date=entry_date,
        hold_dates=hold_dates,
        exit_date=exit_date,
        trade_dates=trade_dates,
        bar_map=bar_map,
        entry_bar=entry_bar,
        exit_bar=exit_bar,
        failed_hold_index=None,
    )


def _is_positive_finite_number(value: object) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        numeric = float(str(value))
    except (TypeError, ValueError):
        return False
    return numeric > 0.0 and isfinite(numeric)


def _validate_price(value: object, *, field_name: str) -> float:
    if not _is_positive_finite_number(value):
        raise HistoricalEvalValidationError(f"invalid {field_name}: {value!r}")
    return float(str(value))


def _index_bars_by_trade_date(symbol_bars: Sequence[HistoricalBar], *, symbol: str) -> dict[str, HistoricalBar]:
    normalized = sorted((bar for bar in symbol_bars if bar.symbol == symbol), key=lambda item: item.trade_date)
    return {bar.trade_date: bar for bar in normalized}


def _build_trade_dates(symbol_bars: Sequence[HistoricalBar], *, symbol: str) -> list[str]:
    return [bar.trade_date for bar in sorted((bar for bar in symbol_bars if bar.symbol == symbol), key=lambda item: item.trade_date)]


def _trade_date_index(trade_dates: Sequence[str], trade_date: str) -> int | None:
    for index, item in enumerate(trade_dates):
        if item == trade_date:
            return index
    return None


def _trade_date_at_offset(trade_dates: Sequence[str], base_index: int, offset: int) -> str | None:
    target_index = base_index + offset
    if target_index < 0 or target_index >= len(trade_dates):
        return None
    return trade_dates[target_index]


def _require_iso_trade_date(value: str | None, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HistoricalEvalValidationError(f"invalid {field_name}: {value!r}")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise HistoricalEvalValidationError(f"invalid {field_name}: {value!r}") from exc
    return value


def _read_bar(bar_map: dict[str, HistoricalBar], trade_date: str | None) -> HistoricalBar | None:
    if trade_date is None:
        return None
    return bar_map.get(trade_date)


def _bar_has_prices_for_phase(bar: HistoricalBar, phase: HistoricalReplayPhase) -> bool:
    if phase == "entry":
        return all(
            _is_positive_finite_number(value)
            for value in (bar.open, bar.low, bar.high)
        )
    return all(
        _is_positive_finite_number(value)
        for value in (bar.close, bar.low, bar.high)
    )


def _calculate_buy_fee(entry_price: float, quantity: int) -> float:
    return max(entry_price * quantity * COMMISSION_RATE, MIN_COMMISSION)


def _calculate_sell_fee(exit_price: float, quantity: int) -> float:
    return max(exit_price * quantity * COMMISSION_RATE, MIN_COMMISSION)


def _calculate_stamp_tax(exit_price: float, quantity: int) -> float:
    return exit_price * quantity * STAMP_TAX_RATE


def _calculate_max_lot_quantity(entry_price: float, budget_cash: float) -> int:
    if entry_price <= 0:
        return 0

    max_quantity = int(budget_cash // entry_price)
    max_quantity = (max_quantity // LOT_SIZE) * LOT_SIZE
    if max_quantity < LOT_SIZE:
        return 0

    low = LOT_SIZE
    high = max_quantity
    best = 0
    while low <= high:
        mid = ((low + high) // (2 * LOT_SIZE)) * LOT_SIZE
        if mid < LOT_SIZE:
            mid = LOT_SIZE
        buy_cost = entry_price * mid + _calculate_buy_fee(entry_price, mid)
        if buy_cost <= budget_cash:
            best = mid
            low = mid + LOT_SIZE
        else:
            high = mid - LOT_SIZE
    return best


def _format_ts(trade_date: str, clock: str) -> str:
    return f"{trade_date} {clock}"


def _build_replay_point(
    *,
    seq_no: int,
    phase: HistoricalReplayPhase,
    trade_date: str,
    bar: HistoricalBar | None,
    note: str = "",
    force_none: bool = False,
) -> HistoricalReplayPointSnapshot:
    ts_clock = "09:30:00" if phase == "entry" else "15:00:00"
    ts = _format_ts(trade_date, ts_clock)
    if force_none or bar is None or not _bar_has_prices_for_phase(bar, phase):
        return HistoricalReplayPointSnapshot(
            seq_no=seq_no,
            phase=phase,
            ts=ts,
            reference_price=None,
            low_price=None,
            high_price=None,
            note=note,
        )

    if phase == "entry":
        reference_price = bar.open
        low_price = bar.low
        high_price = bar.high
    else:
        reference_price = bar.close
        low_price = bar.low
        high_price = bar.high

    return HistoricalReplayPointSnapshot(
        seq_no=seq_no,
        phase=phase,
        ts=ts,
        reference_price=float(reference_price) if reference_price is not None else None,
        low_price=float(low_price) if low_price is not None else None,
        high_price=float(high_price) if high_price is not None else None,
        note=note,
    )


def _build_paper_trade_snapshot(
    *,
    event: HistoricalEventCandidate,
    strategy_plan: HistoricalStrategyPlan,
    entry_date: str,
    exit_date: str,
    entry_price: float,
    exit_price: float,
    quantity: int,
    gross_pnl: float,
    net_pnl: float,
    gross_return_bps: float,
    net_return_bps: float,
    max_drawdown_bps: float,
) -> HistoricalPaperTradeSnapshot:
    return HistoricalPaperTradeSnapshot(
        event_key=event.event_key,
        symbol=event.symbol,
        paper_trade_status="completed",
        entry_date=entry_date,
        exit_date=exit_date,
        entry_price=entry_price,
        exit_price=exit_price,
        quantity=quantity,
        holding_days=FIXED_HOLDING_TRADING_DAYS,
        gross_pnl=gross_pnl,
        net_pnl=net_pnl,
        gross_return_bps=gross_return_bps,
        net_return_bps=net_return_bps,
        max_drawdown_bps=max_drawdown_bps,
    )


def _build_portfolio_snapshot(
    *,
    event: HistoricalEventCandidate,
    allocated_cash: float,
    sell_net: float,
    net_pnl: float,
) -> HistoricalPortfolioSnapshotResponse:
    remaining_cash = INITIAL_CASH - allocated_cash + sell_net
    return HistoricalPortfolioSnapshotResponse(
        event_key=event.event_key,
        paper_trade_status="completed",
        initial_cash=INITIAL_CASH,
        allocated_cash=allocated_cash,
        remaining_cash=remaining_cash,
        position_market_value=0.0,
        ending_equity=remaining_cash,
        net_pnl=net_pnl,
        net_return_bps=round(net_pnl / allocated_cash * 10_000, 2),
    )


def _build_replay_path(
    *,
    bar_map: dict[str, HistoricalBar],
    trade_status: HistoricalPaperTradeStatus,
    trade_date: str,
    entry_date: str | None,
    hold_dates: tuple[str, str, str, str] | None = None,
    exit_date: str | None = None,
    observed_last_date: str | None,
    failed_hold_index: int | None = None,
) -> list[HistoricalReplayPointSnapshot]:
    observe_bar = _read_bar(bar_map, trade_date)

    if trade_status == "skipped_risk_control":
        if entry_date is None:
            raise HistoricalEvalValidationError("missing entry_date for skipped_risk_control replay path")
        entry_bar = _read_bar(bar_map, entry_date)
        return [
            _build_replay_point(seq_no=1, phase="observe", trade_date=trade_date, bar=observe_bar),
            _build_replay_point(
                seq_no=2,
                phase="entry",
                trade_date=entry_date,
                bar=entry_bar,
                note="回放跳过：risk_control",
            ),
        ]

    if trade_status == "skipped_insufficient_cash":
        if entry_date is None:
            raise HistoricalEvalValidationError("missing entry_date for skipped_insufficient_cash replay path")
        entry_bar = _read_bar(bar_map, entry_date)
        return [
            _build_replay_point(seq_no=1, phase="observe", trade_date=trade_date, bar=observe_bar),
            _build_replay_point(
                seq_no=2,
                phase="entry",
                trade_date=entry_date,
                bar=entry_bar,
                note="回放失败：insufficient_cash",
            ),
        ]

    if trade_status == "invalid_entry_bar":
        if entry_date is None:
            raise HistoricalEvalValidationError("missing entry_date for invalid_entry_bar replay path")
        return [
            _build_replay_point(seq_no=1, phase="observe", trade_date=trade_date, bar=observe_bar),
            _build_replay_point(
                seq_no=2,
                phase="entry",
                trade_date=entry_date,
                bar=None,
                note="回放失败：invalid_entry_bar",
                force_none=True,
            ),
        ]

    if trade_status == "insufficient_future_bars":
        exit_trade_date = _require_iso_trade_date(observed_last_date, field_name="observed_last_date")
        exit_bar = _read_bar(bar_map, exit_trade_date) if exit_trade_date > trade_date else None
        points = [
            _build_replay_point(seq_no=1, phase="observe", trade_date=trade_date, bar=observe_bar),
            _build_replay_point(
                seq_no=2,
                phase="exit",
                trade_date=exit_trade_date,
                bar=exit_bar,
                note="回放失败：future_bars_insufficient",
            ),
        ]
        return points

    if entry_date is None or hold_dates is None or exit_date is None:
        raise HistoricalEvalValidationError("missing replay window for replay path")

    points: list[HistoricalReplayPointSnapshot] = [
        _build_replay_point(seq_no=1, phase="observe", trade_date=trade_date, bar=observe_bar),
        _build_replay_point(seq_no=2, phase="entry", trade_date=entry_date, bar=_read_bar(bar_map, entry_date)),
    ]

    hold_phases: list[tuple[int, str]] = [
        (3, hold_dates[0]),
        (4, hold_dates[1]),
        (5, hold_dates[2]),
        (6, hold_dates[3]),
    ]
    failed_from_seq_no: int | None = None
    if trade_status == "invalid_hold_bar" and failed_hold_index is not None:
        failed_from_seq_no = 2 + failed_hold_index

    for seq_no, hold_trade_date in hold_phases:
        bar = _read_bar(bar_map, hold_trade_date)
        force_none = failed_from_seq_no is not None and seq_no >= failed_from_seq_no
        points.append(
            _build_replay_point(
                seq_no=seq_no,
                phase="hold",
                trade_date=hold_trade_date,
                bar=bar,
                force_none=force_none,
            )
        )

    exit_bar = _read_bar(bar_map, exit_date)
    exit_force_none = trade_status in {"invalid_hold_bar", "invalid_exit_bar"}
    exit_note = "回放失败：invalid_hold_bar" if trade_status == "invalid_hold_bar" else "回放失败：invalid_exit_bar" if trade_status == "invalid_exit_bar" else ""
    points.append(
        _build_replay_point(
            seq_no=7,
            phase="exit",
            trade_date=exit_date,
            bar=exit_bar,
            note=exit_note,
            force_none=exit_force_none,
        )
    )
    return points


def _find_first_invalid_hold_index(bar_map: dict[str, HistoricalBar], hold_dates: Sequence[str]) -> int | None:
    for index, trade_date in enumerate(hold_dates, start=1):
        bar = bar_map.get(trade_date)
        if bar is None:
            return index
        if not _bar_has_prices_for_phase(bar, "hold"):
            return index
    return None


def _build_completed_result(
    *,
    event: HistoricalEventCandidate,
    strategy_plan: HistoricalStrategyPlan,
    paper_trade: HistoricalPaperTradeSnapshot,
    portfolio_snapshot: HistoricalPortfolioSnapshotResponse,
    replay_path: list[HistoricalReplayPointSnapshot],
) -> HistoricalReplayResult:
    if paper_trade.paper_trade_status != "completed":
        raise HistoricalEvalValidationError("paper_trade_status must be completed")

    return HistoricalReplayResult(
        event_key=event.event_key,
        symbol=event.symbol,
        strategy_plan=strategy_plan,
        paper_trade=paper_trade,
        replay_version=REPLAY_VERSION,
        entry_date=paper_trade.entry_date,
        exit_date=paper_trade.exit_date,
        entry_price=paper_trade.entry_price,
        exit_price=paper_trade.exit_price,
        quantity=paper_trade.quantity,
        holding_days=paper_trade.holding_days,
        trade_status="completed",
        gross_pnl=paper_trade.gross_pnl,
        net_pnl=paper_trade.net_pnl,
        gross_return_bps=paper_trade.gross_return_bps,
        net_return_bps=paper_trade.net_return_bps,
        max_drawdown_bps=paper_trade.max_drawdown_bps,
        replay_path=replay_path,
        portfolio_snapshot=portfolio_snapshot,
    )


def _build_insufficient_future_bars_result(
    *,
    event: HistoricalEventCandidate,
    strategy_plan: HistoricalStrategyPlan,
    context: ResolvedReplayContext,
) -> HistoricalReplayResult:
    replay_path = _build_replay_path(
        bar_map=context.bar_map,
        trade_status="insufficient_future_bars",
        trade_date=context.trade_date,
        entry_date=context.entry_date,
        hold_dates=None,
        exit_date=None,
        observed_last_date=context.observed_last_date,
    )
    return HistoricalReplayResult(
        event_key=event.event_key,
        symbol=event.symbol,
        strategy_plan=strategy_plan,
        paper_trade=None,
        replay_version=REPLAY_VERSION,
        entry_date=context.entry_date,
        exit_date=None,
        entry_price=None,
        exit_price=None,
        quantity=None,
        holding_days=None,
        trade_status="insufficient_future_bars",
        gross_pnl=None,
        net_pnl=None,
        gross_return_bps=None,
        net_return_bps=None,
        max_drawdown_bps=None,
        replay_path=replay_path,
        portfolio_snapshot=None,
    )


def _build_invalid_entry_bar_result(
    *,
    event: HistoricalEventCandidate,
    strategy_plan: HistoricalStrategyPlan,
    context: ResolvedReplayContext,
) -> HistoricalReplayResult:
    replay_path = _build_replay_path(
        bar_map=context.bar_map,
        trade_status="invalid_entry_bar",
        trade_date=context.trade_date,
        entry_date=context.entry_date,
        hold_dates=None,
        exit_date=None,
        observed_last_date=context.observed_last_date,
    )
    return HistoricalReplayResult(
        event_key=event.event_key,
        symbol=event.symbol,
        strategy_plan=strategy_plan,
        paper_trade=None,
        replay_version=REPLAY_VERSION,
        entry_date=context.entry_date,
        exit_date=None,
        entry_price=None,
        exit_price=None,
        quantity=None,
        holding_days=None,
        trade_status="invalid_entry_bar",
        gross_pnl=None,
        net_pnl=None,
        gross_return_bps=None,
        net_return_bps=None,
        max_drawdown_bps=None,
        replay_path=replay_path,
        portfolio_snapshot=None,
    )


def _build_skipped_insufficient_cash_result(
    *,
    event: HistoricalEventCandidate,
    strategy_plan: HistoricalStrategyPlan,
    context: ResolvedReplayContext,
) -> HistoricalReplayResult:
    replay_path = _build_replay_path(
        bar_map=context.bar_map,
        trade_status="skipped_insufficient_cash",
        trade_date=context.trade_date,
        entry_date=context.entry_date,
        hold_dates=None,
        exit_date=None,
        observed_last_date=context.observed_last_date,
    )
    return HistoricalReplayResult(
        event_key=event.event_key,
        symbol=event.symbol,
        strategy_plan=strategy_plan,
        paper_trade=None,
        replay_version=REPLAY_VERSION,
        entry_date=context.entry_date,
        exit_date=None,
        entry_price=None,
        exit_price=None,
        quantity=None,
        holding_days=None,
        trade_status="skipped_insufficient_cash",
        gross_pnl=None,
        net_pnl=None,
        gross_return_bps=None,
        net_return_bps=None,
        max_drawdown_bps=None,
        replay_path=replay_path,
        portfolio_snapshot=None,
    )


def _build_skipped_risk_control_result(
    *,
    event: HistoricalEventCandidate,
    strategy_plan: HistoricalStrategyPlan,
    context: ResolvedReplayContext,
) -> HistoricalReplayResult:
    replay_path = _build_replay_path(
        bar_map=context.bar_map,
        trade_status="skipped_risk_control",
        trade_date=context.trade_date,
        entry_date=context.entry_date,
        hold_dates=None,
        exit_date=None,
        observed_last_date=context.observed_last_date,
    )
    return HistoricalReplayResult(
        event_key=event.event_key,
        symbol=event.symbol,
        strategy_plan=strategy_plan,
        paper_trade=None,
        replay_version=REPLAY_VERSION,
        entry_date=context.entry_date,
        exit_date=None,
        entry_price=None,
        exit_price=None,
        quantity=None,
        holding_days=None,
        trade_status="skipped_risk_control",
        gross_pnl=None,
        net_pnl=None,
        gross_return_bps=None,
        net_return_bps=None,
        max_drawdown_bps=None,
        replay_path=replay_path,
        portfolio_snapshot=None,
    )


def _build_invalid_hold_result(
    *,
    event: HistoricalEventCandidate,
    strategy_plan: HistoricalStrategyPlan,
    context: ResolvedReplayContext,
    failed_hold_index: int,
) -> HistoricalReplayResult:
    replay_path = _build_replay_path(
        bar_map=context.bar_map,
        trade_status="invalid_hold_bar",
        trade_date=context.trade_date,
        entry_date=context.entry_date,
        hold_dates=context.hold_dates,
        exit_date=context.exit_date,
        observed_last_date=context.observed_last_date,
        failed_hold_index=failed_hold_index,
    )
    return HistoricalReplayResult(
        event_key=event.event_key,
        symbol=event.symbol,
        strategy_plan=strategy_plan,
        paper_trade=None,
        replay_version=REPLAY_VERSION,
        entry_date=context.entry_date,
        exit_date=context.exit_date,
        entry_price=None,
        exit_price=None,
        quantity=None,
        holding_days=None,
        trade_status="invalid_hold_bar",
        gross_pnl=None,
        net_pnl=None,
        gross_return_bps=None,
        net_return_bps=None,
        max_drawdown_bps=None,
        replay_path=replay_path,
        portfolio_snapshot=None,
    )


def _build_invalid_exit_bar_result(
    *,
    event: HistoricalEventCandidate,
    strategy_plan: HistoricalStrategyPlan,
    context: ResolvedReplayContext,
) -> HistoricalReplayResult:
    replay_path = _build_replay_path(
        bar_map=context.bar_map,
        trade_status="invalid_exit_bar",
        trade_date=context.trade_date,
        entry_date=context.entry_date,
        hold_dates=context.hold_dates,
        exit_date=context.exit_date,
        observed_last_date=context.observed_last_date,
    )
    return HistoricalReplayResult(
        event_key=event.event_key,
        symbol=event.symbol,
        strategy_plan=strategy_plan,
        paper_trade=None,
        replay_version=REPLAY_VERSION,
        entry_date=context.entry_date,
        exit_date=context.exit_date,
        entry_price=None,
        exit_price=None,
        quantity=None,
        holding_days=None,
        trade_status="invalid_exit_bar",
        gross_pnl=None,
        net_pnl=None,
        gross_return_bps=None,
        net_return_bps=None,
        max_drawdown_bps=None,
        replay_path=replay_path,
        portfolio_snapshot=None,
    )


def _has_complete_future_bars(
    *,
    trade_dates: Sequence[str],
    entry_date: str | None,
    planned_exit_date: str | None,
) -> bool:
    if entry_date is None or planned_exit_date is None:
        return False

    entry_index = _trade_date_index(trade_dates, entry_date)
    exit_index = _trade_date_index(trade_dates, planned_exit_date)
    if entry_index is None or exit_index is None:
        return False
    return exit_index - entry_index == FIXED_HOLDING_TRADING_DAYS - 1


def _build_formula_entry_context(
    event: HistoricalEventCandidate,
    entry_context: dict[str, int] | None,
) -> dict[str, object]:
    signal_context = event.signal_context if isinstance(event.signal_context, dict) else {}
    top_features_context = signal_context.get("top_features_context")

    merged: dict[str, object] = {}
    if isinstance(top_features_context, dict):
        for key, value in top_features_context.items():
            merged[str(key)] = value
    for key, value in signal_context.items():
        merged[str(key)] = value
    if isinstance(entry_context, dict):
        for key, value in entry_context.items():
            merged[str(key)] = value
    return merged


def replay_event(
    event: HistoricalEventCandidate,
    symbol_bars: Sequence[HistoricalBar],
    strategy_plan: HistoricalStrategyPlan,
    formula_engine: FormulaEngine | None = None,
    entry_context: dict[str, int] | None = None,
    slippage_bps: float = 2.0,
) -> HistoricalReplayResult:
    signal_context = event.signal_context
    observed_last_date = signal_context.get("observed_last_date")
    entry_date = signal_context.get("entry_date")
    planned_exit_date = signal_context.get("planned_exit_date")
    _failed_hold_index = signal_context.get("failed_hold_index")

    if not isinstance(observed_last_date, str) and observed_last_date is not None:
        raise HistoricalEvalValidationError("invalid signal_context.observed_last_date")
    if not isinstance(entry_date, str) and entry_date is not None:
        raise HistoricalEvalValidationError("invalid signal_context.entry_date")
    if not isinstance(planned_exit_date, str) and planned_exit_date is not None:
        raise HistoricalEvalValidationError("invalid signal_context.planned_exit_date")
    if _failed_hold_index is not None and not isinstance(_failed_hold_index, int):
        raise HistoricalEvalValidationError("invalid signal_context.failed_hold_index")

    bar_map = _index_bars_by_trade_date(symbol_bars, symbol=event.symbol)
    trade_dates = _build_trade_dates(symbol_bars, symbol=event.symbol)
    trade_date = event.trade_date
    base_context = _build_replay_context(
        trade_date=trade_date,
        observed_last_date=observed_last_date if isinstance(observed_last_date, str) else None,
        entry_date=entry_date if isinstance(entry_date, str) else None,
        trade_dates=trade_dates,
        bar_map=bar_map,
        strict_window=False,
    )

    observed_last_date_str = observed_last_date if isinstance(observed_last_date, str) else None
    if not isinstance(entry_date, str):
        return _build_insufficient_future_bars_result(
            event=event,
            strategy_plan=strategy_plan,
            context=base_context,
        )

    entry_bar = base_context.entry_bar
    if entry_bar is None or not _bar_has_prices_for_phase(entry_bar, "entry"):
        return _build_invalid_entry_bar_result(
            event=event,
            strategy_plan=strategy_plan,
            context=base_context,
        )

    budget_cash = INITIAL_CASH * TARGET_POSITION_PCT
    entry_open = _validate_price(entry_bar.open, field_name="entry_bar.open")
    slippage_factor = max(0.0, 1 + (float(slippage_bps) / 10_000))
    entry_price_for_sizing = entry_open * slippage_factor
    quantity = _calculate_max_lot_quantity(entry_price_for_sizing, budget_cash)
    if quantity < LOT_SIZE:
        return _build_skipped_insufficient_cash_result(
            event=event,
            strategy_plan=strategy_plan,
            context=base_context,
        )

    # --- v2 formula engine path: dynamic entry/exit ---
    if formula_engine is not None and not formula_engine.legacy_mode:
        formula_quantity = formula_engine.compute_position_size(budget_cash, entry_bar)
        if formula_quantity <= 0:
            return _build_skipped_risk_control_result(
                event=event,
                strategy_plan=strategy_plan,
                context=base_context,
            )
        quantity = min(quantity, formula_quantity)

        return _replay_with_formula_engine(
            event=event,
            strategy_plan=strategy_plan,
            formula_engine=formula_engine,
            entry_bar=entry_bar,
            entry_date=entry_date,
            quantity=quantity,
            trade_dates=trade_dates,
            bar_map=bar_map,
            trade_date=trade_date,
            observed_last_date=observed_last_date_str,
            entry_context=entry_context,
            slippage_bps=slippage_bps,
        )

    # --- legacy fixed-holding path ---
    if not isinstance(planned_exit_date, str):
        return _build_insufficient_future_bars_result(
            event=event,
            strategy_plan=strategy_plan,
            context=base_context,
        )

    if not _has_complete_future_bars(
        trade_dates=trade_dates,
        entry_date=entry_date,
        planned_exit_date=planned_exit_date,
    ):
        return _build_insufficient_future_bars_result(
            event=event,
            strategy_plan=strategy_plan,
            context=base_context,
        )

    resolved_context = _build_replay_context(
        trade_date=trade_date,
        observed_last_date=observed_last_date_str,
        entry_date=entry_date,
        trade_dates=trade_dates,
        bar_map=bar_map,
        strict_window=True,
    )

    if resolved_context.hold_dates is None or resolved_context.exit_date is None:
        raise HistoricalEvalValidationError("missing resolved replay window for completed-state evaluation")

    hold_dates = resolved_context.hold_dates
    exit_date = resolved_context.exit_date

    failed_hold_index = _find_first_invalid_hold_index(bar_map, hold_dates)
    if failed_hold_index is not None:
        return _build_invalid_hold_result(
            event=event,
            strategy_plan=strategy_plan,
            context=resolved_context,
            failed_hold_index=failed_hold_index,
        )

    exit_bar = resolved_context.exit_bar
    if exit_bar is None or not _bar_has_prices_for_phase(exit_bar, "exit"):
        return _build_invalid_exit_bar_result(
            event=event,
            strategy_plan=strategy_plan,
            context=resolved_context,
        )

    entry_price = _validate_price(entry_bar.open, field_name="entry_bar.open") * slippage_factor
    raw_exit_price = _validate_price(exit_bar.close, field_name="exit_bar.close")
    exit_slippage_factor = max(0.0, 1 - (float(slippage_bps) / 10_000))
    exit_price = raw_exit_price * exit_slippage_factor

    buy_fee = _calculate_buy_fee(entry_price, quantity)
    buy_cost = entry_price * quantity + buy_fee
    sell_fee = _calculate_sell_fee(exit_price, quantity)
    stamp_tax = _calculate_stamp_tax(exit_price, quantity)
    sell_net = exit_price * quantity - sell_fee - stamp_tax
    gross_pnl = (exit_price - entry_price) * quantity
    net_pnl = sell_net - buy_cost
    gross_return_bps = gross_pnl / (entry_price * quantity) * 10_000
    net_return_bps = net_pnl / buy_cost * 10_000

    hold_lows: list[float] = []
    for hold_trade_date in (*hold_dates, exit_date):
        hold_bar = _read_bar(bar_map, hold_trade_date)
        if hold_bar is not None and hold_bar.low is not None:
            hold_lows.append(float(hold_bar.low))
    lowest_low = min(hold_lows)
    max_drawdown_bps = min(0.0, round(((lowest_low / entry_price) - 1) * 10_000, 2))

    paper_trade = _build_paper_trade_snapshot(
        event=event,
        strategy_plan=strategy_plan,
        entry_date=entry_date,
        exit_date=exit_date,
        entry_price=round(entry_price, 2),
        exit_price=round(exit_price, 2),
        quantity=quantity,
        gross_pnl=round(gross_pnl, 2),
        net_pnl=round(net_pnl, 2),
        gross_return_bps=round(gross_return_bps, 2),
        net_return_bps=round(net_return_bps, 2),
        max_drawdown_bps=max_drawdown_bps,
    )
    portfolio_snapshot = _build_portfolio_snapshot(
        event=event,
        allocated_cash=round(buy_cost, 2),
        sell_net=round(sell_net, 2),
        net_pnl=round(net_pnl, 2),
    )
    replay_path = _build_replay_path(
        bar_map=bar_map,
        trade_status="completed",
        trade_date=trade_date,
        entry_date=entry_date,
        hold_dates=hold_dates,
        exit_date=exit_date,
        observed_last_date=observed_last_date_str,
    )

    return _build_completed_result(
        event=event,
        strategy_plan=strategy_plan,
        paper_trade=paper_trade,
        portfolio_snapshot=portfolio_snapshot,
        replay_path=replay_path,
    )


def _replay_with_formula_engine(
    *,
    event: HistoricalEventCandidate,
    strategy_plan: HistoricalStrategyPlan,
    formula_engine: FormulaEngine,
    entry_bar: HistoricalBar,
    entry_date: str,
    quantity: int,
    trade_dates: list[str],
    bar_map: dict[str, HistoricalBar],
    trade_date: str,
    observed_last_date: str | None,
    entry_context: dict[str, int] | None = None,
    slippage_bps: float = 2.0,
) -> HistoricalReplayResult:
    """Formula-engine driven replay with dynamic exit evaluation."""
    base_context = ResolvedReplayContext(
        trade_date=trade_date,
        observed_last_date=observed_last_date,
        entry_date=entry_date,
        hold_dates=None,
        exit_date=None,
        bar_map=bar_map,
        trade_dates=trade_dates,
        entry_bar=entry_bar,
        exit_bar=None,
        failed_hold_index=None,
    )

    entry_ctx = entry_context or {}
    formula_entry_context = _build_formula_entry_context(event, entry_ctx)
    allow_entry = formula_engine.evaluate_entry(
        entry_bar,
        context=formula_entry_context,
        trade_count_today=int(entry_ctx.get("trade_count_today", 0)),
        active_positions=int(entry_ctx.get("active_positions", 0)),
        bars_since_last_trade=int(entry_ctx.get("bars_since_last_trade", 999)),
    )
    if not allow_entry:
        return _build_skipped_risk_control_result(
            event=event,
            strategy_plan=strategy_plan,
            context=base_context,
        )

    entry_price = _validate_price(entry_bar.open, field_name="entry_bar.open") * max(0.0, 1 + (float(slippage_bps) / 10_000))

    entry_index = _trade_date_index(trade_dates, entry_date)
    if entry_index is None:
        raise HistoricalEvalValidationError("entry_date not found in trade_dates for formula replay")

    position = OpenPosition(
        symbol=event.symbol,
        entry_price=entry_price,
        entry_bar_index=entry_index,
        entry_date=entry_date,
        quantity=quantity,
        highest_price=entry_price,
        lowest_price=entry_price,
    )

    max_bars = formula_engine.max_holding_days + 5
    exit_price: float | None = None
    exit_date: str | None = None
    actual_holding_days = 0
    hold_dates_list: list[str] = []

    for offset in range(1, max_bars + 1):
        bar_idx = entry_index + offset
        if bar_idx >= len(trade_dates):
            break
        hold_date = trade_dates[bar_idx]
        bar = bar_map.get(hold_date)
        if bar is None or bar.close is None:
            break

        actual_holding_days = offset
        hold_dates_list.append(hold_date)

        exit_signal = formula_engine.evaluate_exit(
            bar=bar,
            position=position,
            bars_held=offset,
        )
        if exit_signal is not None:
            exit_price = exit_signal.exit_price * max(0.0, 1 - (float(slippage_bps) / 10_000))
            exit_date = hold_date
            break

    if exit_price is None or exit_date is None:
        return _build_insufficient_future_bars_result(
            event=event,
            strategy_plan=strategy_plan,
            context=base_context,
        )

    buy_fee = _calculate_buy_fee(entry_price, quantity)
    buy_cost = entry_price * quantity + buy_fee
    sell_fee = _calculate_sell_fee(exit_price, quantity)
    stamp_tax = _calculate_stamp_tax(exit_price, quantity)
    sell_net = exit_price * quantity - sell_fee - stamp_tax
    gross_pnl = (exit_price - entry_price) * quantity
    net_pnl = sell_net - buy_cost
    gross_return_bps = gross_pnl / (entry_price * quantity) * 10_000
    net_return_bps = net_pnl / buy_cost * 10_000

    hold_lows: list[float] = [entry_price]
    for hd in hold_dates_list:
        hbar = bar_map.get(hd)
        if hbar is not None and hbar.low is not None:
            hold_lows.append(float(hbar.low))
    lowest_low = min(hold_lows)
    max_drawdown_bps = min(0.0, round(((lowest_low / entry_price) - 1) * 10_000, 2))

    paper_trade = _build_paper_trade_snapshot(
        event=event,
        strategy_plan=strategy_plan,
        entry_date=entry_date,
        exit_date=exit_date,
        entry_price=round(entry_price, 2),
        exit_price=round(exit_price, 2),
        quantity=quantity,
        gross_pnl=round(gross_pnl, 2),
        net_pnl=round(net_pnl, 2),
        gross_return_bps=round(gross_return_bps, 2),
        net_return_bps=round(net_return_bps, 2),
        max_drawdown_bps=max_drawdown_bps,
    )
    portfolio_snapshot = _build_portfolio_snapshot(
        event=event,
        allocated_cash=round(buy_cost, 2),
        sell_net=round(sell_net, 2),
        net_pnl=round(net_pnl, 2),
    )

    holding_days = actual_holding_days
    replay_path: list[HistoricalReplayPointSnapshot] = []
    seq = 0
    if observed_last_date is not None:
        obs_bar = bar_map.get(observed_last_date)
        replay_path.append(HistoricalReplayPointSnapshot(
            seq_no=seq,
            phase="observe",
            ts=observed_last_date,
            reference_price=float(obs_bar.close) if obs_bar and obs_bar.close else None,
        ))
        seq += 1
    replay_path.append(HistoricalReplayPointSnapshot(
        seq_no=seq,
        phase="entry",
        ts=entry_date,
        reference_price=round(entry_price, 2),
    ))
    seq += 1
    for hd in hold_dates_list[:-1] if len(hold_dates_list) > 1 else []:
        hbar = bar_map.get(hd)
        replay_path.append(HistoricalReplayPointSnapshot(
            seq_no=seq,
            phase="hold",
            ts=hd,
            reference_price=float(hbar.close) if hbar and hbar.close else None,
            low_price=float(hbar.low) if hbar and hbar.low else None,
            high_price=float(hbar.high) if hbar and hbar.high else None,
        ))
        seq += 1
    replay_path.append(HistoricalReplayPointSnapshot(
        seq_no=seq,
        phase="exit",
        ts=exit_date,
        reference_price=round(exit_price, 2),
    ))

    return HistoricalReplayResult(
        event_key=event.event_key,
        symbol=event.symbol,
        strategy_plan=strategy_plan,
        paper_trade=paper_trade,
        replay_version="v2_formula_engine",
        entry_date=entry_date,
        exit_date=exit_date,
        entry_price=round(entry_price, 2),
        exit_price=round(exit_price, 2),
        quantity=quantity,
        holding_days=holding_days,
        trade_status="completed",
        gross_pnl=round(gross_pnl, 2),
        net_pnl=round(net_pnl, 2),
        gross_return_bps=round(gross_return_bps, 2),
        net_return_bps=round(net_return_bps, 2),
        max_drawdown_bps=max_drawdown_bps,
        replay_path=replay_path,
        portfolio_snapshot=portfolio_snapshot,
    )
