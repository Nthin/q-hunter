#!/usr/bin/env python3
"""只读执行 tail 阈值的时间顺序离线重放。

脚本设计为通过 stdin 注入 q_hunter_app 容器运行。当前真实订单沿用持久化终态；
反事实新增订单及因持仓变化而缩量的历史卖单仅作诊断模拟，不能视为实际成交。
新增持仓逐 tick 核对历史决策覆盖；无法重建持仓依赖输入时明确不可验证。脚本不写数据库。
"""

from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import math
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.db.engine import SessionLocal
from app.db.models import (
    AccountSweepEvent,
    DecisionSnapshot,
    MinuteBar,
    PaperDailySnapshot,
    PaperTrade,
    PaperTradingSession,
    StrategyGroup,
    StrategyGroupMember,
)
from app.domain.strategies.base import StrategyResult, StrategyResultStatus
from app.domain.strategies.registry import get_registry
from app.domain.strategies.signal_aggregator import ActionVerdict, aggregate_signals
from app.services.paper_trading_helpers import _get_price_limit_ratio

CST = ZoneInfo("Asia/Shanghai")
LOT_SIZE = 100
TAIL_CODE = "tail_execution_continuation"
FILLED_STATUSES = {"filled", "partially_filled", "partially_cancelled"}


@dataclass
class Bar:
    at: datetime
    open: float
    high: float
    low: float
    close: float


@dataclass
class Lot:
    qty: int
    price: float
    buy_date: str
    primary_trigger: str | None
    horizon_days: int
    hypothetical: bool = False
    buy_fee: float = 0.0


@dataclass
class PendingOrder:
    key: str
    symbol: str
    direction: str
    qty: int
    limit_price: float
    submitted_at: datetime
    resolve_at: datetime
    final_status: str
    filled_qty: int
    filled_price: float | None
    reserve: float = 0.0
    hypothetical: bool = False
    primary_trigger: str | None = None
    horizon_days: int = 0
    actual_fee: float | None = None
    fee_is_estimated: bool = False


@dataclass
class ReplayState:
    cash: float
    positions: dict[str, list[Lot]]
    pending: dict[str, PendingOrder] = field(default_factory=dict)
    last_filled_buy_date: dict[str, str] = field(default_factory=dict)
    counters: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    realized_gross: float = 0.0
    estimated_fees: float = 0.0
    actual_fees: float = 0.0
    actual_fee_missing_trade_ids: list[int] = field(default_factory=list)
    actual_order_events: list[dict[str, Any]] = field(default_factory=list)
    hypothetical_closed_net: float = 0.0
    displaced_actual_trade_ids: list[int] = field(default_factory=list)
    tail_actionable_audit: list[dict[str, Any]] = field(default_factory=list)
    hypothetical_order_events: list[dict[str, Any]] = field(default_factory=list)
    order_state_adjustments: list[dict[str, Any]] = field(default_factory=list)
    holding_coverage: dict[tuple[str, str], dict[str, Any]] = field(
        default_factory=dict
    )


@dataclass(frozen=True)
class Scenario:
    name: str
    tail_threshold: float


def _dt_bounds(day: str) -> tuple[datetime, datetime]:
    parsed = date.fromisoformat(day)
    start = datetime.combine(parsed, time.min, tzinfo=CST).astimezone(timezone.utc)
    return start, start + timedelta(days=1)


def _status(value: Any) -> StrategyResultStatus:
    try:
        return StrategyResultStatus(str(value))
    except ValueError:
        return StrategyResultStatus.NOT_TRIGGERED


def _signal(row: dict[str, Any], *, symbol: str, trade_date: str) -> StrategyResult:
    return StrategyResult(
        strategy_code=str(row.get("strategy_code") or ""),
        symbol=symbol,
        trade_date=trade_date,
        status=_status(row.get("status")),
        score=float(row["score"]) if row.get("score") is not None else None,
        reason=row.get("reason"),
        detail=dict(row.get("detail") or {}),
    )


def _apply_tail_threshold(result: StrategyResult, threshold: float) -> StrategyResult:
    if result.strategy_code != TAIL_CODE:
        return result
    detail = result.detail or {}
    tail_volume = detail.get("tail_volume_ratio")
    dev_vwap = detail.get("dev_vwap")
    gap = detail.get("gap")
    if tail_volume is None or dev_vwap is None:
        return result
    tail_value = float(tail_volume)
    dev_value = float(dev_vwap)
    gap_value = float(gap) if gap is not None else 0.0
    if gap_value < -0.05 or tail_value < threshold or dev_value < 0.005:
        return StrategyResult(
            strategy_code=result.strategy_code,
            symbol=result.symbol,
            trade_date=result.trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=0.0,
            reason="offline_tail_threshold_not_met",
            detail=detail,
        )
    score = min(1.0, (tail_value / threshold) * 0.5 + (dev_value / 0.025) * 0.5)
    return StrategyResult(
        strategy_code=result.strategy_code,
        symbol=result.symbol,
        trade_date=result.trade_date,
        status=StrategyResultStatus.TRIGGERED,
        score=round(score, 4),
        reason="offline_tail_threshold_triggered",
        detail={**detail, "score_method": "legacy_no_history"},
    )


def _fee(gross: float, *, sell: bool) -> float:
    # 反事实估算：09-03~09-23 的 97 笔实买单均为 5 元、92 笔实卖单
    # 均符合 max(5, gross * 0.00121)。买单超过最低收费区间的费率未验证。
    return max(5.0, gross * (0.00121 if sell else 0.00021))


def _quantity(lots: Iterable[Lot]) -> int:
    return sum(max(0, lot.qty) for lot in lots)


def _consume_lots(
    lots: list[Lot], qty: int, fill_price: float, sell_fee: float
) -> tuple[int, float, float]:
    remaining = max(0, qty)
    sold = 0
    gross_pnl = 0.0
    buy_fees = 0.0
    while remaining > 0 and lots:
        lot = lots[0]
        take = min(remaining, lot.qty)
        ratio = take / lot.qty if lot.qty else 0.0
        gross_pnl += (fill_price - lot.price) * take
        buy_fees += lot.buy_fee * ratio
        lot.buy_fee -= lot.buy_fee * ratio
        lot.qty -= take
        remaining -= take
        sold += take
        if lot.qty <= 0:
            lots.pop(0)
    allocated_sell_fee = sell_fee * sold / qty if qty else 0.0
    return sold, gross_pnl, buy_fees + allocated_sell_fee


def _window_contains(value: datetime, text: str) -> bool:
    start_text, end_text = text.split("-", 1)
    local = value.astimezone(CST).time().replace(tzinfo=None)
    return time.fromisoformat(start_text) <= local <= time.fromisoformat(end_text)


def _holding_days(trade_dates: list[str], start: str, end: str) -> int:
    return sum(1 for item in trade_dates if start < item <= end)


def _latest_bar(
    bars: dict[tuple[str, str], list[Bar]], symbol: str, at: datetime
) -> Bar | None:
    day = at.astimezone(CST).date().isoformat()
    candidates = bars.get((symbol, day), [])
    latest = None
    for bar in candidates:
        if bar.at > at:
            break
        latest = bar
    return latest


def _future_bars(
    bars: dict[tuple[str, str], list[Bar]], symbol: str, start: datetime, end: datetime
) -> list[Bar]:
    day = start.astimezone(CST).date().isoformat()
    return [bar for bar in bars.get((symbol, day), []) if start < bar.at <= end]


def _prev_close(
    bars: dict[tuple[str, str], list[Bar]],
    trade_dates: list[str],
    symbol: str,
    day: str,
) -> float | None:
    previous = [item for item in trade_dates if item < day]
    if not previous:
        return None
    rows = bars.get((symbol, previous[-1]), [])
    return rows[-1].close if rows else None


def _hypothetical_order(
    *,
    bars: dict[tuple[str, str], list[Bar]],
    trade_dates: list[str],
    symbol: str,
    direction: str,
    qty: int,
    limit_price: float,
    submitted_at: datetime,
    primary_trigger: str | None,
    horizon_days: int,
) -> PendingOrder:
    local_day = submitted_at.astimezone(CST).date()
    close_at = datetime.combine(local_day, time(15, 0), tzinfo=CST).astimezone(
        timezone.utc
    )
    expiry = (
        close_at
        if direction == "sell"
        else min(submitted_at + timedelta(minutes=20), close_at)
    )
    candidate_bars = _future_bars(bars, symbol, submitted_at, expiry)
    previous_close = _prev_close(bars, trade_dates, symbol, local_day.isoformat())
    limit_up = None
    if previous_close and previous_close > 0:
        limit_up = round(previous_close * (1 + _get_price_limit_ratio(symbol)), 2)
    for bar in candidate_bars:
        if direction == "buy" and bar.low <= limit_price:
            if (
                limit_up is not None
                and math.isclose(limit_price, limit_up, abs_tol=0.011)
                and math.isclose(bar.low, limit_up, abs_tol=0.011)
                and math.isclose(bar.high, limit_up, abs_tol=0.011)
            ):
                continue
            price = (
                min(limit_price, bar.open) if bar.open <= limit_price else limit_price
            )
            return PendingOrder(
                key="",
                symbol=symbol,
                direction=direction,
                qty=qty,
                limit_price=limit_price,
                submitted_at=submitted_at,
                resolve_at=bar.at,
                final_status="filled",
                filled_qty=qty,
                filled_price=price,
                reserve=qty * limit_price,
                hypothetical=True,
                primary_trigger=primary_trigger,
                horizon_days=horizon_days,
            )
        if direction == "sell" and bar.high >= limit_price:
            price = (
                max(limit_price, bar.open) if bar.open >= limit_price else limit_price
            )
            return PendingOrder(
                key="",
                symbol=symbol,
                direction=direction,
                qty=qty,
                limit_price=limit_price,
                submitted_at=submitted_at,
                resolve_at=bar.at,
                final_status="filled",
                filled_qty=qty,
                filled_price=price,
                hypothetical=True,
                primary_trigger=primary_trigger,
                horizon_days=horizon_days,
            )
    return PendingOrder(
        key="",
        symbol=symbol,
        direction=direction,
        qty=qty,
        limit_price=limit_price,
        submitted_at=submitted_at,
        resolve_at=expiry,
        final_status="expired" if direction == "sell" else "cancelled",
        filled_qty=0,
        filled_price=None,
        reserve=qty * limit_price if direction == "buy" else 0.0,
        hypothetical=True,
        primary_trigger=primary_trigger,
        horizon_days=horizon_days,
    )


def _cap_sell_to_available(
    state: ReplayState, order: PendingOrder, at: datetime, *, stage: str
) -> bool:
    """提交与成交均按本场景 T+1 可售量收口，不能继承已消失买单的卖出。"""
    day = at.astimezone(CST).date().isoformat()
    available = sum(
        lot.qty for lot in state.positions.get(order.symbol, []) if lot.buy_date < day
    )
    if stage == "submitted":
        available -= sum(
            p.qty
            for p in state.pending.values()
            if p.symbol == order.symbol and p.direction == "sell"
        )
    available = max(0, available)
    if available >= max(order.qty, order.filled_qty):
        return True
    before = {
        "quantity": order.qty,
        "filled_quantity": order.filled_qty,
        "actual_fee": order.actual_fee,
    }
    order.qty = min(order.qty, available)
    if order.filled_qty > available:
        order.filled_qty = available
        # 最低佣金不是线性费率；缩量后不能按比例伪造实际费。
        order.actual_fee = None
        order.fee_is_estimated = available > 0
    state.order_state_adjustments.append(
        {
            "key": order.key,
            "symbol": order.symbol,
            "stage": stage,
            "at": at.isoformat(),
            "reason": "insufficient_t1_sellable_quantity",
            "recorded": before,
            "modeled_quantity": order.qty,
            "modeled_filled_quantity": order.filled_qty,
            "fee_source": "estimated"
            if order.fee_is_estimated
            else ("not_applicable" if not available else "unchanged"),
        }
    )
    if not available:
        state.counters["sell_blocked_no_sellable_position"] += 1
        return False
    return True


def _audit_holding_tick(
    state: ReplayState,
    at: datetime,
    decisions: dict[tuple[str, datetime], DecisionSnapshot],
    bars: dict[tuple[str, str], list[Bar]],
) -> None:
    day = at.astimezone(CST).date().isoformat()
    for symbol, lots in state.positions.items():
        if not any(lot.hypothetical and lot.buy_date < day for lot in lots):
            continue
        audit = state.holding_coverage.setdefault(
            (symbol, day),
            {
                "symbol": symbol,
                "trade_date": day,
                "required_ticks": 0,
                "snapshot_ticks": 0,
                "holding_context_ticks": 0,
                "gap_counts": {},
                "first_gap_at": None,
                "last_gap_at": None,
            },
        )
        audit["required_ticks"] += 1
        row = decisions.get((symbol, at))
        gaps = []
        if row is None:
            gaps.append("missing_decision_snapshot")
        else:
            audit["snapshot_ticks"] += 1
            # 数据库模型是 extra；API 导出才把同一载荷命名为 detail。
            detail = row.extra if isinstance(row.extra, dict) else {}
            if detail.get("has_position") is True:
                audit["holding_context_ticks"] += 1
            else:
                gaps.append("holding_context_not_reconstructed")
        if _latest_bar(bars, symbol, at) is None:
            gaps.append("missing_price")
        for reason in gaps:
            audit["gap_counts"][reason] = audit["gap_counts"].get(reason, 0) + 1
        if gaps:
            audit["first_gap_at"] = audit["first_gap_at"] or at.isoformat()
            audit["last_gap_at"] = at.isoformat()


def _resolve_pending(state: ReplayState, until: datetime) -> None:
    ready = sorted(
        (order for order in state.pending.values() if order.resolve_at <= until),
        key=lambda item: (item.resolve_at, item.key),
    )
    for order in ready:
        state.pending.pop(order.key, None)
        if order.direction == "buy":
            state.cash += order.reserve
        elif not _cap_sell_to_available(
            state, order, order.resolve_at, stage="resolved"
        ):
            continue
        if order.filled_qty <= 0 or order.filled_price is None:
            state.counters[f"{order.direction}_{order.final_status}"] += 1
            if order.hypothetical:
                state.hypothetical_order_events.append(
                    {
                        "event": "resolved",
                        "key": order.key,
                        "symbol": order.symbol,
                        "direction": order.direction,
                        "resolved_at": order.resolve_at.isoformat(),
                        "status": order.final_status,
                        "filled_quantity": 0,
                    }
                )
            continue
        gross = order.filled_qty * order.filled_price
        estimated_fee = (
            _fee(gross, sell=order.direction == "sell")
            if order.hypothetical or order.fee_is_estimated
            else 0.0
        )
        actual_fee = order.actual_fee if order.actual_fee is not None else 0.0
        if (
            not order.hypothetical
            and not order.fee_is_estimated
            and order.actual_fee is None
        ):
            state.actual_fee_missing_trade_ids.append(
                int(order.key.removeprefix("actual-"))
            )
        fee = estimated_fee + actual_fee
        if order.direction == "buy":
            state.cash -= gross + fee
            state.positions.setdefault(order.symbol, []).append(
                Lot(
                    qty=order.filled_qty,
                    price=order.filled_price,
                    buy_date=order.resolve_at.astimezone(CST).date().isoformat(),
                    primary_trigger=order.primary_trigger,
                    horizon_days=order.horizon_days,
                    hypothetical=order.hypothetical,
                    buy_fee=fee,
                )
            )
            state.last_filled_buy_date[order.symbol] = (
                order.submitted_at.astimezone(CST).date().isoformat()
            )
        else:
            lots = state.positions.get(order.symbol, [])
            sold, gross_pnl, total_fees = _consume_lots(
                lots, order.filled_qty, order.filled_price, fee
            )
            state.cash += sold * order.filled_price - fee
            state.realized_gross += gross_pnl
            state.estimated_fees += estimated_fee
            if order.hypothetical:
                state.hypothetical_closed_net += gross_pnl - total_fees
            if not lots:
                state.positions.pop(order.symbol, None)
        state.estimated_fees += estimated_fee if order.direction == "buy" else 0.0
        state.actual_fees += actual_fee
        if not order.hypothetical:
            state.actual_order_events.append(
                {
                    "trade_id": int(order.key.removeprefix("actual-")),
                    "resolved_at": order.resolve_at.isoformat(),
                    "direction": order.direction,
                    "filled_quantity": order.filled_qty,
                    "filled_price": order.filled_price,
                    "actual_fee": order.actual_fee,
                    "estimated_fee": estimated_fee,
                    "fee_source": "estimated"
                    if order.fee_is_estimated
                    else ("actual" if order.actual_fee is not None else "missing"),
                    "cash_after": round(state.cash, 6),
                }
            )
        state.counters[f"{order.direction}_filled"] += 1
        if order.hypothetical:
            state.hypothetical_order_events.append(
                {
                    "event": "resolved",
                    "key": order.key,
                    "symbol": order.symbol,
                    "direction": order.direction,
                    "resolved_at": order.resolve_at.isoformat(),
                    "status": order.final_status,
                    "filled_quantity": order.filled_qty,
                    "filled_price": order.filled_price,
                    "gross_pnl": round(gross_pnl, 6)
                    if order.direction == "sell"
                    else None,
                    "net_pnl": (
                        round(gross_pnl - total_fees, 6)
                        if order.direction == "sell"
                        else None
                    ),
                }
            )


def _occupied(state: ReplayState) -> set[str]:
    positions = {
        symbol for symbol, lots in state.positions.items() if _quantity(lots) > 0
    }
    pending_buys = {
        order.symbol for order in state.pending.values() if order.direction == "buy"
    }
    return positions | pending_buys


def _has_pending(state: ReplayState, symbol: str, direction: str) -> bool:
    return any(
        order.symbol == symbol and order.direction == direction
        for order in state.pending.values()
    )


def _portfolio_value(
    state: ReplayState, bars: dict[tuple[str, str], list[Bar]], at: datetime
) -> float:
    value = state.cash + sum(
        order.reserve for order in state.pending.values() if order.direction == "buy"
    )
    for symbol, lots in state.positions.items():
        bar = _latest_bar(bars, symbol, at)
        price = bar.close if bar else (lots[-1].price if lots else 0.0)
        value += _quantity(lots) * price
    return value


def _buy_qty(
    state: ReplayState,
    bars: dict[tuple[str, str], list[Bar]],
    at: datetime,
    symbol: str,
    price: float,
    max_position_pct: float,
) -> int:
    portfolio = _portfolio_value(state, bars, at)
    current_value = _quantity(state.positions.get(symbol, [])) * price
    max_invest = max(0.0, portfolio * max_position_pct - current_value)
    return max(
        0,
        min(int(max_invest / price / LOT_SIZE), int(state.cash / price / LOT_SIZE))
        * LOT_SIZE,
    )


def _submit_hypothetical_buy(
    state: ReplayState,
    *,
    bars: dict[tuple[str, str], list[Bar]],
    trade_dates: list[str],
    symbol: str,
    at: datetime,
    decision_id: int,
    score: float,
    primary_trigger: str,
    horizon_days: int,
    max_positions: int,
    max_position_pct: float,
    cooldown_days: int,
) -> None:
    state.counters["tail_actionable"] += 1

    def audit(outcome: str, **extra: Any) -> None:
        state.tail_actionable_audit.append(
            {
                "decision_id": decision_id,
                "symbol": symbol,
                "decision_time": at.isoformat(),
                "score": round(score, 6),
                "outcome": outcome,
                **extra,
            }
        )

    if _has_pending(state, symbol, "buy"):
        state.counters["open_order_exists"] += 1
        audit("open_order_exists")
        return
    current_day = at.astimezone(CST).date()
    last_buy = state.last_filled_buy_date.get(symbol)
    if (
        last_buy
        and 0 <= (current_day - date.fromisoformat(last_buy)).days <= cooldown_days
    ):
        state.counters["cooldown"] += 1
        audit("cooldown")
        return
    if symbol not in _occupied(state) and len(_occupied(state)) >= max_positions:
        state.counters["capacity_blocked"] += 1
        audit(
            "capacity_blocked",
            occupied=len(_occupied(state)),
            max_positions=max_positions,
        )
        return
    bar = _latest_bar(bars, symbol, at)
    if bar is None or bar.close <= 0:
        state.counters["price_invalid"] += 1
        audit("price_invalid")
        return
    qty = _buy_qty(state, bars, at, symbol, bar.close, max_position_pct)
    if qty <= 0:
        state.counters["cash_or_position_blocked"] += 1
        audit("cash_or_position_blocked", available_cash=round(state.cash, 6))
        return
    order = _hypothetical_order(
        bars=bars,
        trade_dates=trade_dates,
        symbol=symbol,
        direction="buy",
        qty=qty,
        limit_price=bar.close,
        submitted_at=at,
        primary_trigger=primary_trigger,
        horizon_days=horizon_days,
    )
    order.key = f"hyp-buy-{symbol}-{at.isoformat()}-{score:.6f}"
    state.cash -= order.reserve
    state.pending[order.key] = order
    state.counters["tail_ordered"] += 1
    audit(
        "ordered",
        order_key=order.key,
        price=order.limit_price,
        quantity=order.qty,
        modeled_terminal_status=order.final_status,
    )
    state.hypothetical_order_events.append(
        {
            "event": "submitted",
            "key": order.key,
            "symbol": order.symbol,
            "direction": order.direction,
            "submitted_at": order.submitted_at.isoformat(),
            "limit_price": order.limit_price,
            "quantity": order.qty,
            "modeled_resolve_at": order.resolve_at.isoformat(),
            "modeled_terminal_status": order.final_status,
        }
    )


def _submit_hypothetical_sell(
    state: ReplayState,
    *,
    bars: dict[tuple[str, str], list[Bar]],
    trade_dates: list[str],
    symbol: str,
    at: datetime,
    reason: str,
) -> None:
    if _has_pending(state, symbol, "sell"):
        return
    day = at.astimezone(CST).date().isoformat()
    sellable = sum(
        lot.qty for lot in state.positions.get(symbol, []) if lot.buy_date < day
    )
    if sellable <= 0:
        state.counters["t1_blocked_sell"] += 1
        return
    bar = _latest_bar(bars, symbol, at)
    if bar is None or bar.close <= 0:
        state.counters["sell_price_invalid"] += 1
        return
    order = _hypothetical_order(
        bars=bars,
        trade_dates=trade_dates,
        symbol=symbol,
        direction="sell",
        qty=sellable,
        limit_price=bar.close,
        submitted_at=at,
        primary_trigger=reason,
        horizon_days=0,
    )
    order.key = f"hyp-sell-{symbol}-{at.isoformat()}-{reason}"
    state.pending[order.key] = order
    state.counters["hypothetical_sell_ordered"] += 1
    state.hypothetical_order_events.append(
        {
            "event": "submitted",
            "key": order.key,
            "symbol": order.symbol,
            "direction": order.direction,
            "submitted_at": order.submitted_at.isoformat(),
            "limit_price": order.limit_price,
            "quantity": order.qty,
            "reason": reason,
            "modeled_resolve_at": order.resolve_at.isoformat(),
            "modeled_terminal_status": order.final_status,
        }
    )


def _actual_order(
    trade: PaperTrade, end_at: datetime, actual_fees: dict[int, float]
) -> PendingOrder:
    submitted = trade.submitted_at or trade.created_at
    resolved = trade.filled_at or trade.updated_at or end_at
    if resolved < submitted:
        resolved = submitted
    filled_qty = int(trade.filled_quantity or 0)
    filled_price = (
        float(trade.filled_price or trade.submitted_price or 0.0)
        if filled_qty
        else None
    )
    qty = int(trade.quantity or filled_qty or 0)
    limit_price = float(trade.submitted_price or filled_price or 0.0)
    extra = trade.extra if isinstance(trade.extra, dict) else {}
    thesis = (
        extra.get("entry_thesis") if isinstance(extra.get("entry_thesis"), dict) else {}
    )
    return PendingOrder(
        key=f"actual-{trade.id}",
        symbol=trade.symbol,
        direction=trade.direction,
        qty=qty,
        limit_price=limit_price,
        submitted_at=submitted,
        resolve_at=min(resolved, end_at),
        final_status=str(trade.order_status or "unknown"),
        filled_qty=filled_qty,
        filled_price=filled_price,
        reserve=qty * limit_price if trade.direction == "buy" else 0.0,
        hypothetical=False,
        primary_trigger=thesis.get("primary_trigger") or trade.trigger_strategy_code,
        horizon_days=int(thesis.get("effective_horizon_days") or 0),
        actual_fee=actual_fees.get(int(trade.id)),
    )


def _submit_actual(
    state: ReplayState, order: PendingOrder, trade_id: int, max_positions: int
) -> None:
    if order.qty <= 0 or order.limit_price <= 0:
        state.counters["actual_invalid"] += 1
        return
    if order.direction == "buy":
        if (
            order.symbol not in _occupied(state)
            and len(_occupied(state)) >= max_positions
        ):
            state.displaced_actual_trade_ids.append(trade_id)
            state.counters["actual_displaced_capacity"] += 1
            return
        if state.cash + 1e-6 < order.reserve:
            state.displaced_actual_trade_ids.append(trade_id)
            state.counters["actual_displaced_cash"] += 1
            return
        state.cash -= order.reserve
    elif not _cap_sell_to_available(
        state, order, order.submitted_at, stage="submitted"
    ):
        return
    state.pending[order.key] = order


def _initial_lots(db: Any, session_id: int, before: datetime) -> dict[str, list[Lot]]:
    lots: dict[str, list[Lot]] = defaultdict(list)
    trades = (
        db.query(PaperTrade)
        .filter(
            PaperTrade.session_id == session_id,
            PaperTrade.filled_quantity > 0,
            PaperTrade.submitted_at < before,
        )
        .order_by(PaperTrade.submitted_at, PaperTrade.id)
        .all()
    )
    for trade in trades:
        qty = int(trade.filled_quantity or 0)
        price = float(trade.filled_price or trade.submitted_price or 0.0)
        filled_at = trade.filled_at or trade.submitted_at or trade.created_at
        if trade.direction == "buy":
            extra = trade.extra if isinstance(trade.extra, dict) else {}
            thesis = (
                extra.get("entry_thesis")
                if isinstance(extra.get("entry_thesis"), dict)
                else {}
            )
            lots[trade.symbol].append(
                Lot(
                    qty=qty,
                    price=price,
                    buy_date=filled_at.astimezone(CST).date().isoformat(),
                    primary_trigger=thesis.get("primary_trigger")
                    or trade.trigger_strategy_code,
                    horizon_days=int(thesis.get("effective_horizon_days") or 0),
                )
            )
        else:
            _consume_lots(lots[trade.symbol], qty, price, 0.0)
    return {symbol: rows for symbol, rows in lots.items() if _quantity(rows) > 0}


def _candidate_symbols(
    db: Any, session_id: int, start: datetime, end: datetime, min_threshold: float
) -> set[str]:
    symbols: set[str] = set()
    rows = (
        db.query(DecisionSnapshot.symbol, DecisionSnapshot.hunt_signals)
        .filter(
            DecisionSnapshot.context_type == "paper_trading",
            DecisionSnapshot.context_id == session_id,
            DecisionSnapshot.decision_time >= start,
            DecisionSnapshot.decision_time < end,
        )
        .yield_per(1000)
    )
    for symbol, signals in rows:
        for signal in signals or []:
            if signal.get("strategy_code") != TAIL_CODE:
                continue
            detail = signal.get("detail") or {}
            tail_volume = detail.get("tail_volume_ratio")
            dev_vwap = detail.get("dev_vwap")
            gap = detail.get("gap")
            if (
                tail_volume is not None
                and dev_vwap is not None
                and float(tail_volume) >= min_threshold
                and float(dev_vwap) >= 0.005
                and (gap is None or float(gap) >= -0.05)
            ):
                symbols.add(symbol)
            break
    return symbols


def _load_bars(
    db: Any, symbols: set[str], start_date: str, end_date: str
) -> tuple[dict[tuple[str, str], list[Bar]], list[str]]:
    bars: dict[tuple[str, str], list[Bar]] = defaultdict(list)
    if not symbols:
        return {}, []
    earliest = (date.fromisoformat(start_date) - timedelta(days=14)).isoformat()
    query = (
        db.query(MinuteBar)
        .filter(
            MinuteBar.symbol.in_(sorted(symbols)),
            MinuteBar.trade_date >= earliest,
            MinuteBar.trade_date <= end_date,
            MinuteBar.freq == "5",
        )
        .order_by(MinuteBar.symbol, MinuteBar.bar_time)
        .yield_per(5000)
    )
    dates: set[str] = set()
    for row in query:
        if None in (row.open, row.high, row.low, row.close):
            continue
        dates.add(row.trade_date)
        bars[(row.symbol, row.trade_date)].append(
            Bar(
                at=row.bar_time,
                open=float(row.open),
                high=float(row.high),
                low=float(row.low),
                close=float(row.close),
            )
        )
    return dict(bars), sorted(dates)


def _reconcile_initial_snapshot(
    initial: dict[str, list[Lot]], snapshot: PaperDailySnapshot
) -> dict[str, Any]:
    persisted = (
        snapshot.position_snapshot
        if isinstance(snapshot.position_snapshot, dict)
        else {}
    )
    replay_qty = {symbol: _quantity(lots) for symbol, lots in initial.items()}
    persisted_qty = {
        symbol: int((payload or {}).get("qty") or 0)
        for symbol, payload in persisted.items()
    }
    mismatches = {
        symbol: {
            "trade_fifo": replay_qty.get(symbol, 0),
            "snapshot": persisted_qty.get(symbol, 0),
        }
        for symbol in sorted(set(replay_qty) | set(persisted_qty))
        if replay_qty.get(symbol, 0) != persisted_qty.get(symbol, 0)
    }
    return {"ok": not mismatches, "mismatches": mismatches}


def _run_scenario(
    *,
    db: Any,
    scenario: Scenario,
    session_id: int,
    start: datetime,
    end: datetime,
    initial_cash: float,
    initial_positions: dict[str, list[Lot]],
    bars: dict[tuple[str, str], list[Bar]],
    trade_dates: list[str],
    candidate_symbols: set[str],
    weights: dict[str, float],
    mutex_groups: dict[str, str],
    action_policy: dict[str, Any],
    avoid_policy: str,
    weight_mode: str,
    signal_threshold: float,
    hard_exit_codes: set[str],
    non_escalatable_codes: set[str],
    max_positions: int,
    max_position_pct: float,
    cooldown_days: int,
    entry_window: str,
    exit_window: str,
    actual_fees: dict[int, float],
) -> dict[str, Any]:
    state = ReplayState(cash=initial_cash, positions=copy.deepcopy(initial_positions))
    actual_trades = (
        db.query(PaperTrade)
        .filter(
            PaperTrade.session_id == session_id,
            PaperTrade.submitted_at >= start,
            PaperTrade.submitted_at < end,
        )
        .order_by(PaperTrade.submitted_at, PaperTrade.id)
        .all()
    )
    actual_events = [
        (trade.submitted_at or trade.created_at, "actual", trade)
        for trade in actual_trades
    ]
    decisions = (
        (
            db.query(DecisionSnapshot)
            .filter(
                DecisionSnapshot.context_type == "paper_trading",
                DecisionSnapshot.context_id == session_id,
                DecisionSnapshot.symbol.in_(sorted(candidate_symbols)),
                DecisionSnapshot.decision_time >= start,
                DecisionSnapshot.decision_time < end,
            )
            .order_by(DecisionSnapshot.decision_time, DecisionSnapshot.id)
            .all()
        )
        if candidate_symbols
        else []
    )
    decision_events = [(row.decision_time, "decision", row) for row in decisions]
    decisions_by_tick = {(row.symbol, row.decision_time): row for row in decisions}
    # 全 session 的实际 tick 时钟，而非只看仍在原候选池内的股票。
    evaluation_times = [
        at
        for (at,) in db.query(DecisionSnapshot.decision_time)
        .filter(
            DecisionSnapshot.context_type == "paper_trading",
            DecisionSnapshot.context_id == session_id,
            DecisionSnapshot.decision_time >= start,
            DecisionSnapshot.decision_time < end,
        )
        .distinct()
        if _window_contains(at, exit_window)
    ]
    events = sorted(
        actual_events
        + decision_events
        + [(at, "coverage", None) for at in evaluation_times],
        key=lambda item: (
            item[0],
            {"coverage": 0, "decision": 1, "actual": 2}[item[1]],
        ),
    )
    registry = get_registry()

    def time_stop(day: str, at: datetime) -> None:
        if not _window_contains(at, exit_window):
            return
        for symbol, lots in list(state.positions.items()):
            if not any(lot.hypothetical for lot in lots) or _has_pending(
                state, symbol, "sell"
            ):
                continue
            earliest = lots[0]
            horizon = earliest.horizon_days or int(
                action_policy.get("time_stop_days") or 0
            )
            if (
                horizon > 0
                and _holding_days(trade_dates, earliest.buy_date, day) >= horizon
            ):
                _submit_hypothetical_sell(
                    state,
                    bars=bars,
                    trade_dates=trade_dates,
                    symbol=symbol,
                    at=at,
                    reason="time_stop",
                )

    for at, kind, payload in events:
        _resolve_pending(state, at)
        day = at.astimezone(CST).date().isoformat()
        if kind == "coverage":
            _audit_holding_tick(state, at, decisions_by_tick, bars)
            continue
        time_stop(day, at)
        if kind == "actual":
            order = _actual_order(payload, end, actual_fees)
            _submit_actual(state, order, int(payload.id), max_positions)
            continue

        row: DecisionSnapshot = payload
        hunt_results = [
            _apply_tail_threshold(
                _signal(item, symbol=row.symbol, trade_date=day),
                scenario.tail_threshold,
            )
            for item in (row.hunt_signals or [])
        ]
        avoid_results = [
            _signal(item, symbol=row.symbol, trade_date=day)
            for item in (row.avoid_hits or [])
        ]
        aggregate = aggregate_signals(
            row.symbol,
            day,
            hunt_results,
            avoid_results,
            weights=weights,
            threshold=signal_threshold,
            avoid_policy=avoid_policy,
            weight_mode=weight_mode,
            action_policy=action_policy,
            has_position=_quantity(state.positions.get(row.symbol, [])) > 0,
            mutex_groups=mutex_groups,
            hard_exit_avoid_codes=hard_exit_codes,
            non_escalatable_missing_avoid_codes=non_escalatable_codes,
            # 方案 §3.7：生产链路会把因降载剖除/评估异常而未产出结果的 hunt 策略
            # 计入 unevaluated_hunt_codes，用于在无触发分支区分「已评估未触发」与
            # 「未评估」，弱信号退出只在「已评估完整」时才会触发（X3 修复）。
            # 回放若不传，会把「未评估」当成「无信号」，在无触发分支上错误地放行
            # 弱信号退出，与生产行为分叉。此处从快照 extra 的 hunt_missing_data
            # 提取同等口径的未评估集合，使回放与生产一致（保持 OBSERVATIONAL_ONLY）。
            unevaluated_hunt_codes=set(
                (row.extra or {}).get("hunt_missing_data") or []
            ),
        )
        primary = str((aggregate.detail or {}).get("top_hunt_code") or "")
        if aggregate.verdict in (ActionVerdict.EXIT, ActionVerdict.REDUCE):
            if any(
                lot.hypothetical for lot in state.positions.get(row.symbol, [])
            ) and _window_contains(at, exit_window):
                _submit_hypothetical_sell(
                    state,
                    bars=bars,
                    trade_dates=trade_dates,
                    symbol=row.symbol,
                    at=at,
                    reason=aggregate.verdict.value,
                )
            continue
        if (
            primary == TAIL_CODE
            and aggregate.verdict in (ActionVerdict.OPEN, ActionVerdict.ADD)
            and _window_contains(at, entry_window)
        ):
            meta = registry.get_meta(TAIL_CODE)
            _submit_hypothetical_buy(
                state,
                bars=bars,
                trade_dates=trade_dates,
                symbol=row.symbol,
                at=at,
                decision_id=int(row.id),
                score=float(aggregate.hunt_score or 0.0),
                primary_trigger=TAIL_CODE,
                horizon_days=int(
                    getattr(meta, "time_stop_days", 0)
                    or action_policy.get("time_stop_days")
                    or 0
                ),
                max_positions=max_positions,
                max_position_pct=max_position_pct,
                cooldown_days=cooldown_days,
            )

    _resolve_pending(state, end)
    end_mark = end - timedelta(seconds=1)
    open_hypothetical = {
        symbol: _quantity([lot for lot in lots if lot.hypothetical])
        for symbol, lots in state.positions.items()
        if any(lot.hypothetical for lot in lots)
    }
    return {
        "scenario": asdict(scenario),
        "counters": dict(sorted(state.counters.items())),
        "cash": round(state.cash, 6),
        "end_equity": round(_portfolio_value(state, bars, end_mark), 6),
        "positions": {
            symbol: _quantity(lots) for symbol, lots in sorted(state.positions.items())
        },
        "open_hypothetical_positions": open_hypothetical,
        "hypothetical_realized_net_pnl": round(state.hypothetical_closed_net, 6),
        "estimated_fees": round(state.estimated_fees, 6),
        "actual_fees": round(state.actual_fees, 6),
        "actual_fee_missing_trade_ids": state.actual_fee_missing_trade_ids,
        "actual_order_events": state.actual_order_events,
        "displaced_actual_trade_ids": state.displaced_actual_trade_ids,
        "tail_actionable_audit": state.tail_actionable_audit,
        "hypothetical_order_events": state.hypothetical_order_events,
        "order_state_adjustments": state.order_state_adjustments,
        "counterfactual_validation": {
            "status": "COUNTERFACTUAL_UNAVAILABLE"
            if any(row["gap_counts"] for row in state.holding_coverage.values())
            else "OBSERVATIONAL_ONLY",
            "eligible_for_tuning": False,
            "validated_equity_delta": None,
            "holding_coverage": list(state.holding_coverage.values()),
            "coverage_scope": "sellable_hypothetical_positions_at_observed_session_exit_ticks",
            "limitations": [
                "historical_holding_dependent_signals_not_recomputed",
                "five_minute_intrabar_fill_order_not_verified",
                "non_tail_decisions_not_regenerated_after_state_changes",
                "current_registry_metadata_used_not_historical_engine_reconstruction",
            ],
            "metrics_scope": "diagnostic_only_not_validated_candidate_returns",
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="只读执行 tail 阈值时间顺序离线重放")
    parser.add_argument("--session-id", type=int, required=True)
    parser.add_argument("--start-date", required=True)
    parser.add_argument("--end-date", required=True)
    parser.add_argument("--tail-thresholds", default="0.33,0.30,0.25,0.20")
    parser.add_argument(
        "--actual-fees-base64",
        help="本地逐笔核验的 {trade_id: actual_total_fee} JSON 的 base64；缺项不可推断为零费用",
    )
    args = parser.parse_args()
    fee_bytes = (
        base64.b64decode(args.actual_fees_base64, validate=True)
        if args.actual_fees_base64
        else b"{}"
    )
    fee_data = json.loads(fee_bytes)
    if not isinstance(fee_data, dict):
        parser.error("actual fees 必须是 trade_id→实际总费用的对象")
    actual_fees: dict[int, float] = {}
    for key, value in fee_data.items():
        fee = float(value)
        if not math.isfinite(fee) or fee < 0:
            parser.error(f"实际费用无效: trade_id={key}")
        actual_fees[int(key)] = fee

    start, _ = _dt_bounds(args.start_date)
    _, end = _dt_bounds(args.end_date)
    thresholds = [
        float(item.strip()) for item in args.tail_thresholds.split(",") if item.strip()
    ]
    if not thresholds:
        raise SystemExit("tail-thresholds 不能为空")

    db = SessionLocal()
    try:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        db.execute(text("SET LOCAL statement_timeout = '30s'"))
        db.execute(text("SET LOCAL lock_timeout = '1s'"))
        session = db.get(PaperTradingSession, args.session_id)
        if session is None:
            raise SystemExit(f"session {args.session_id} 不存在")
        group = db.get(StrategyGroup, session.group_id)
        if group is None:
            raise SystemExit(f"group {session.group_id} 不存在")
        previous_snapshot = (
            db.query(PaperDailySnapshot)
            .filter(
                PaperDailySnapshot.session_id == args.session_id,
                PaperDailySnapshot.trade_date < args.start_date,
            )
            .order_by(PaperDailySnapshot.trade_date.desc())
            .first()
        )
        end_snapshot = (
            db.query(PaperDailySnapshot)
            .filter(
                PaperDailySnapshot.session_id == args.session_id,
                PaperDailySnapshot.trade_date == args.end_date,
            )
            .first()
        )
        if previous_snapshot is None:
            raise SystemExit("缺少窗口前一日 PaperDailySnapshot，无法冻结初始现金/持仓")

        initial_positions = _initial_lots(db, args.session_id, start)
        initial_audit = _reconcile_initial_snapshot(
            initial_positions, previous_snapshot
        )
        if not initial_audit["ok"]:
            raise SystemExit(
                json.dumps(
                    {"error": "initial_position_mismatch", **initial_audit},
                    ensure_ascii=False,
                )
            )

        candidate_symbols = _candidate_symbols(
            db, args.session_id, start, end, min(thresholds)
        )
        actual_symbols = {
            symbol
            for (symbol,) in db.query(PaperTrade.symbol)
            .filter(
                PaperTrade.session_id == args.session_id,
                PaperTrade.submitted_at >= start,
                PaperTrade.submitted_at < end,
            )
            .distinct()
        }
        symbols = candidate_symbols | actual_symbols | set(initial_positions)
        bars, all_trade_dates = _load_bars(db, symbols, args.start_date, args.end_date)
        trade_dates = [
            item for item in all_trade_dates if args.start_date <= item <= args.end_date
        ]

        members = (
            db.query(StrategyGroupMember)
            .filter(
                StrategyGroupMember.group_id == group.id,
                StrategyGroupMember.enabled.is_(True),
            )
            .all()
        )
        weights = {row.strategy_code: float(row.weight or 1.0) for row in members}
        mutex_groups = {
            row.strategy_code: str(row.mutex_group)
            for row in members
            if str(row.mutex_group or "").strip()
        }
        registry = get_registry()
        hard_exit_codes = {
            row.strategy_code
            for row in members
            if getattr(registry.get_meta(row.strategy_code), "avoid_severity", None)
            == "hard_exit"
        }
        non_escalatable_codes = {
            row.strategy_code
            for row in members
            if getattr(
                registry.get_meta(row.strategy_code), "missing_data_escalatable", True
            )
            is False
        }
        constraints = dict(group.execution_constraints or {})
        entry_window = str(constraints.get("entry_time_window") or "09:35-14:55")
        exit_window = str(constraints.get("exit_time_window") or "09:30-14:55")

        scenarios = [
            Scenario(name=f"tail_{value:.2f}", tail_threshold=value)
            for value in thresholds
        ]
        results = [
            _run_scenario(
                db=db,
                scenario=scenario,
                session_id=args.session_id,
                start=start,
                end=end,
                initial_cash=float(previous_snapshot.cash),
                initial_positions=initial_positions,
                bars=bars,
                trade_dates=trade_dates,
                candidate_symbols=candidate_symbols,
                weights=weights,
                mutex_groups=mutex_groups,
                action_policy=dict(group.action_policy or {}),
                avoid_policy=str(group.avoid_policy or "block_only"),
                weight_mode=str(group.weight_mode or "triggered_relative"),
                signal_threshold=float(group.signal_threshold),
                hard_exit_codes=hard_exit_codes,
                non_escalatable_codes=non_escalatable_codes,
                max_positions=int(group.max_positions),
                max_position_pct=float(group.max_position_pct),
                cooldown_days=int(group.cooldown_days or 0),
                entry_window=entry_window,
                exit_window=exit_window,
                actual_fees=actual_fees,
            )
            for scenario in scenarios
        ]
        baseline = results[0]
        for result in results:
            result["equity_delta_vs_baseline"] = round(
                result["end_equity"] - baseline["end_equity"], 6
            )
        persisted_end = None
        cash_difference_analysis = None
        end_position_reconciliation = None
        if end_snapshot is not None:
            baseline_cash_delta = float(baseline["cash"]) - float(end_snapshot.cash)
            end_qty = {
                symbol: int((payload or {}).get("qty") or 0)
                for symbol, payload in (end_snapshot.position_snapshot or {}).items()
            }
            end_mismatches = {
                symbol: {
                    "replay": baseline["positions"].get(symbol, 0),
                    "snapshot": end_qty.get(symbol, 0),
                }
                for symbol in sorted(set(baseline["positions"]) | set(end_qty))
                if baseline["positions"].get(symbol, 0) != end_qty.get(symbol, 0)
            }
            end_position_reconciliation = {
                "ok": not end_mismatches,
                "mismatches": end_mismatches,
            }
            persisted_end = {
                "cash": float(end_snapshot.cash),
                "portfolio_value": float(end_snapshot.portfolio_value),
                "baseline_cash_delta": round(baseline_cash_delta, 6),
                "baseline_equity_delta": round(
                    float(baseline["end_equity"]) - float(end_snapshot.portfolio_value),
                    6,
                ),
            }
            filled_trades = (
                db.query(PaperTrade)
                .filter(
                    PaperTrade.session_id == args.session_id,
                    PaperTrade.filled_quantity > 0,
                    PaperTrade.submitted_at >= start,
                    PaperTrade.submitted_at < end,
                )
                .all()
            )
            missing_ids = set(baseline["actual_fee_missing_trade_ids"])
            missing_fee_model_sensitivity = sum(
                _fee(
                    float(trade.filled_price or trade.submitted_price or 0.0)
                    * int(trade.filled_quantity or 0),
                    sell=trade.direction == "sell",
                )
                for trade in filled_trades
                if int(trade.id) in missing_ids
            )
            sweep_effective_delta = 0.0
            sweep_events = (
                db.query(AccountSweepEvent)
                .filter(
                    AccountSweepEvent.created_at >= start,
                    AccountSweepEvent.created_at < end,
                )
                .all()
            )
            for event in sweep_events:
                payload = event.payload if isinstance(event.payload, dict) else {}
                try:
                    sweep_effective_delta += float(
                        payload.get("effective_delta") or 0.0
                    )
                except (TypeError, ValueError):
                    continue
            cash_difference_analysis = {
                "verified_actual_fee_applied": baseline["actual_fees"],
                "remaining_cash_delta": round(baseline_cash_delta, 6),
                "missing_fee_model_sensitivity_not_actual": round(
                    missing_fee_model_sensitivity, 6
                ),
                "residual_after_sensitivity_not_verified": round(
                    baseline_cash_delta - missing_fee_model_sensitivity, 6
                ),
                "filled_trade_count": len(filled_trades),
                "fee_missing_trade_ids": sorted(missing_ids),
                "sweep_effective_delta": round(sweep_effective_delta, 6),
                "baseline_cash_reconciled": (
                    not missing_ids
                    and abs(baseline_cash_delta) < 0.01
                    and abs(
                        float(baseline["end_equity"])
                        - float(end_snapshot.portfolio_value)
                    )
                    < 0.01
                    and abs(sweep_effective_delta) < 0.01
                    and not end_mismatches
                    and len(baseline["actual_order_events"]) == len(filled_trades)
                ),
            }

        output = {
            "schema_version": 2,
            "analysis_version": "tail_replay_v4_state_and_holding_coverage",
            "source": "read_only_db_replay",
            "transaction_read_only": db.execute(
                text("SHOW transaction_read_only")
            ).scalar(),
            "session_id": args.session_id,
            "window": {"start_date": args.start_date, "end_date": args.end_date},
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "decision": "OBSERVATIONAL_ONLY",
            "actual_fee_ledger": {
                "provided_count": len(actual_fees),
                "sha256": hashlib.sha256(fee_bytes).hexdigest(),
                "baseline_applied_count": len(baseline["actual_order_events"]),
                "baseline_missing_trade_ids": baseline["actual_fee_missing_trade_ids"],
            },
            "assumptions": {
                "actual_orders": "persisted fill capped by scenario T+1 holdings at submission/resolution; zero sellable skips; reduced fills use estimated fees, never relabelled actual",
                "hypothetical_orders": "diagnostic 5m OHLC limit-cross; intrabar order is unverified; not validated candidate returns",
                "buy_stale_minutes": 20,
                "sell_expiry": "15:00 CST",
                "fees": "actual orders: per-trade verified ledger; hypothetical ESTIMATE in observed ticket range: buy minimum 5, sell max(5,gross*0.00121); buy above minimum not verified",
                "constraints": [
                    "production aggregate_signals",
                    "mutex",
                    "min independent families",
                    "exit before entry",
                    "T+1",
                    "time-stop",
                    "slot",
                    "cash",
                    "cooldown",
                    "open-order dedupe",
                    "explicit terminal outcome",
                ],
            },
            "data_quality": {
                "initial_position_reconciliation": initial_audit,
                "end_position_reconciliation": end_position_reconciliation,
                "candidate_symbols": len(candidate_symbols),
                "bar_symbols": len({key[0] for key in bars}),
                "trade_dates": trade_dates,
                "persisted_end": persisted_end,
                "cash_difference_analysis": cash_difference_analysis,
            },
            "scenarios": results,
        }
        print(json.dumps(output, ensure_ascii=False, separators=(",", ":")))
    finally:
        db.rollback()
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
