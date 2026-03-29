"""Strategy Formula Engine — evaluates entry/exit rules from compiler_payload.

Supports two modes:
- **v2 formula mode**: reads entry_rules, exit_rules, position_sizing, risk_control
  from compiler_payload and evaluates them dynamically per bar.
- **legacy mode**: fallback to fixed 5-day holding when compiler_payload lacks
  ``formula_version: "v2"``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass
class OpenPosition:
    symbol: str
    entry_price: float
    entry_bar_index: int
    entry_date: str
    quantity: int
    highest_price: float = 0.0
    lowest_price: float = float("inf")

    def update_extremes(self, high: float, low: float) -> None:
        if high > self.highest_price:
            self.highest_price = high
        if low < self.lowest_price:
            self.lowest_price = low


ExitReason = Literal[
    "take_profit",
    "stop_loss",
    "trailing_stop",
    "max_holding",
    "signal",
    "fixed_holding",
]


@dataclass(frozen=True, slots=True)
class ExitSignal:
    reason: ExitReason
    exit_price: float


@dataclass(frozen=True, slots=True)
class FormulaCondition:
    field: str
    op: str
    value: Any


@dataclass(frozen=True, slots=True)
class EntryRules:
    conditions: list[FormulaCondition] = field(default_factory=list)
    logic: str = "AND"


@dataclass(frozen=True, slots=True)
class ExitRules:
    mode: str = "fixed"
    max_holding_days: int = 5
    trailing_stop_pct: float = 0.0
    take_profit_pct: float = 0.0
    stop_loss_pct: float = 0.0


@dataclass(frozen=True, slots=True)
class PositionSizing:
    mode: str = "fixed_pct"
    target_pct: float = 0.1
    max_pct: float = 0.15


@dataclass(frozen=True, slots=True)
class RiskControl:
    max_daily_trades: int = 5
    max_concurrent_positions: int = 3
    cooldown_bars: int = 2


LOT_SIZE = 100


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _parse_conditions(raw: list[dict[str, Any]]) -> list[FormulaCondition]:
    result: list[FormulaCondition] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        f = item.get("field", "")
        op = item.get("op", ">=")
        v = item.get("value")
        if f:
            result.append(FormulaCondition(field=str(f), op=str(op), value=v))
    return result


def _parse_entry_rules(raw: dict[str, Any] | None) -> EntryRules:
    if not raw or not isinstance(raw, dict):
        return EntryRules()
    conditions = _parse_conditions(raw.get("conditions", []))
    logic = str(raw.get("logic", "AND")).upper()
    return EntryRules(conditions=conditions, logic=logic)


def _parse_exit_rules(raw: dict[str, Any] | None) -> ExitRules:
    if not raw or not isinstance(raw, dict):
        return ExitRules()
    return ExitRules(
        mode=str(raw.get("mode", "fixed")),
        max_holding_days=_safe_int(raw.get("max_holding_days"), 5),
        trailing_stop_pct=_safe_float(raw.get("trailing_stop_pct")),
        take_profit_pct=_safe_float(raw.get("take_profit_pct")),
        stop_loss_pct=_safe_float(raw.get("stop_loss_pct")),
    )


def _parse_position_sizing(raw: dict[str, Any] | None) -> PositionSizing:
    if not raw or not isinstance(raw, dict):
        return PositionSizing()
    return PositionSizing(
        mode=str(raw.get("mode", "fixed_pct")),
        target_pct=_safe_float(raw.get("target_pct"), 0.1),
        max_pct=_safe_float(raw.get("max_pct"), 0.15),
    )


def _parse_risk_control(raw: dict[str, Any] | None) -> RiskControl:
    if not raw or not isinstance(raw, dict):
        return RiskControl()
    return RiskControl(
        max_daily_trades=_safe_int(raw.get("max_daily_trades"), 5),
        max_concurrent_positions=_safe_int(raw.get("max_concurrent_positions"), 3),
        cooldown_bars=_safe_int(raw.get("cooldown_bars"), 2),
    )


class FormulaEngine:
    """Evaluates strategy formulas from compiler_payload."""

    def __init__(
        self,
        compiler_payload: dict[str, Any] | None,
        parameter_set: dict[str, Any] | None = None,
    ) -> None:
        payload = compiler_payload or {}
        self._parameter_set = parameter_set or {}

        formula_version = payload.get("formula_version", "")
        self.legacy_mode: bool = str(formula_version) != "v2"

        self.entry_rules = _parse_entry_rules(payload.get("entry_rules"))
        self.exit_rules = _parse_exit_rules(payload.get("exit_rules"))
        self.position_sizing = _parse_position_sizing(payload.get("position_sizing"))
        self.risk_control = _parse_risk_control(payload.get("risk_control"))

    @property
    def max_holding_days(self) -> int:
        return self.exit_rules.max_holding_days

    def _get_bar_field(self, bar: Any, field_name: str, context: dict[str, Any]) -> float | None:
        if field_name in context:
            val = context[field_name]
            try:
                return float(val)
            except (TypeError, ValueError):
                return None

        val = getattr(bar, field_name, None)
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                return None

        return None

    def _evaluate_condition(
        self,
        condition: FormulaCondition,
        bar: Any,
        context: dict[str, Any],
    ) -> bool:
        actual = self._get_bar_field(bar, condition.field, context)
        if actual is None:
            return False

        expected = condition.value
        op = condition.op

        if op == "between":
            if isinstance(expected, (list, tuple)) and len(expected) == 2:
                lo = _safe_float(expected[0])
                hi = _safe_float(expected[1])
                return lo <= actual <= hi
            return False

        expected_f = _safe_float(expected)
        if op == ">=":
            return actual >= expected_f
        if op == "<=":
            return actual <= expected_f
        if op == ">":
            return actual > expected_f
        if op == "<":
            return actual < expected_f
        if op == "==":
            return math.isclose(actual, expected_f, rel_tol=1e-9)
        if op == "!=":
            return not math.isclose(actual, expected_f, rel_tol=1e-9)

        return False

    def evaluate_entry(
        self,
        bar: Any,
        context: dict[str, Any] | None = None,
        trade_count_today: int = 0,
        active_positions: int = 0,
        bars_since_last_trade: int = 999,
    ) -> bool:
        if self.legacy_mode:
            return True

        if trade_count_today >= self.risk_control.max_daily_trades:
            return False
        if active_positions >= self.risk_control.max_concurrent_positions:
            return False
        if bars_since_last_trade < self.risk_control.cooldown_bars:
            return False

        ctx = context or {}
        conditions = self.entry_rules.conditions
        if not conditions:
            return True

        results = [self._evaluate_condition(c, bar, ctx) for c in conditions]

        if self.entry_rules.logic == "OR":
            return any(results)
        return all(results)

    def evaluate_exit(
        self,
        bar: Any,
        position: OpenPosition,
        bars_held: int,
        context: dict[str, Any] | None = None,
    ) -> ExitSignal | None:
        if self.legacy_mode:
            if bars_held >= 5:
                close = _safe_float(getattr(bar, "close", None))
                return ExitSignal(reason="fixed_holding", exit_price=close)
            return None

        close = _safe_float(getattr(bar, "close", None))
        high = _safe_float(getattr(bar, "high", None))
        low = _safe_float(getattr(bar, "low", None))

        if high > 0 or low > 0:
            position.update_extremes(
                high if high > 0 else close,
                low if low > 0 else close,
            )

        rules = self.exit_rules

        if rules.mode in ("dynamic", "trailing"):
            if rules.take_profit_pct > 0 and position.entry_price > 0:
                gain = (close - position.entry_price) / position.entry_price
                if gain >= rules.take_profit_pct:
                    return ExitSignal(reason="take_profit", exit_price=close)

            if rules.stop_loss_pct > 0 and position.entry_price > 0:
                loss = (position.entry_price - close) / position.entry_price
                if loss >= rules.stop_loss_pct:
                    return ExitSignal(reason="stop_loss", exit_price=close)

        if rules.mode == "trailing" and rules.trailing_stop_pct > 0:
            if position.highest_price > 0:
                drawdown = (position.highest_price - close) / position.highest_price
                if drawdown >= rules.trailing_stop_pct:
                    return ExitSignal(reason="trailing_stop", exit_price=close)

        if rules.mode == "dynamic" and rules.trailing_stop_pct > 0:
            if position.highest_price > 0:
                drawdown = (position.highest_price - close) / position.highest_price
                if drawdown >= rules.trailing_stop_pct:
                    return ExitSignal(reason="trailing_stop", exit_price=close)

        if rules.mode == "signal":
            ctx = context or {}
            entry_results = [self._evaluate_condition(c, bar, ctx) for c in self.entry_rules.conditions]
            if self.entry_rules.logic == "OR":
                reverse_triggered = any(entry_results)
            else:
                reverse_triggered = all(entry_results)
            if reverse_triggered and bars_held > 0:
                return ExitSignal(reason="signal", exit_price=close)

        if bars_held >= rules.max_holding_days:
            return ExitSignal(reason="max_holding", exit_price=close)

        return None

    def compute_position_size(self, available_capital: float, bar: Any) -> int:
        close = _safe_float(getattr(bar, "close", None))
        if close <= 0:
            return 0

        sizing = self.position_sizing
        if sizing.mode == "fixed_pct":
            target_capital = available_capital * sizing.target_pct
            max_capital = available_capital * sizing.max_pct
            capital = min(target_capital, max_capital)
        else:
            capital = available_capital * sizing.target_pct

        raw_shares = capital / close
        lots = int(raw_shares // LOT_SIZE)
        quantity = lots * LOT_SIZE

        return max(quantity, 0)
