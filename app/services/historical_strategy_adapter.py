from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

from app.schemas.historical_eval import HistoricalStrategyPlan
from app.services.historical_event_detector import HistoricalEventCandidate
from app.services.historical_market_data_service import HistoricalEvalValidationError
from app.services.strategy_formula_engine import FormulaEngine

_DEFAULT_HOLDING_DAYS = 5


_STRATEGY_TEMPLATE_BY_EVENT_SUBTYPE = {
    "breakout": "breakout_follow",
    "reversal": "reversal_rebound",
    "volume_surge": "abnormal_activity_follow",
    "panic_oversold": "panic_reversal",
    "stat_arb_lag": "zscore_reversion",
}

_STRATEGY_NAME_BY_EVENT_SUBTYPE = {
    "breakout": "daily_kline_breakout_v1",
    "reversal": "daily_kline_reversal_v1",
    "volume_surge": "daily_kline_volume_surge_v1",
    "panic_oversold": "daily_kline_panic_oversold_v1",
    "stat_arb_lag": "daily_kline_stat_arb_lag_v1",
}


def _format_rationale_value(value: float) -> str:
    decimal_value = Decimal(str(value)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    text = format(decimal_value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if text == "-0":
        return "0"
    return text


def _feature_value_by_name(event: HistoricalEventCandidate, name: str) -> str:
    for feature in event.top_features:
        if feature.name == name:
            return _format_rationale_value(feature.value)
    raise HistoricalEvalValidationError(f"missing top feature: {name!r}")


def _optional_feature_value_by_name(event: HistoricalEventCandidate, name: str) -> str | None:
    for feature in event.top_features:
        if feature.name == name:
            return _format_rationale_value(feature.value)
    return None


def build_strategy_plan(
    event: HistoricalEventCandidate,
    formula_engine: FormulaEngine | None = None,
) -> HistoricalStrategyPlan:
    strategy_template = _STRATEGY_TEMPLATE_BY_EVENT_SUBTYPE.get(event.event_subtype)
    if strategy_template is None:
        raise HistoricalEvalValidationError(f"unsupported event_subtype: {event.event_subtype!r}")

    strategy_name = _STRATEGY_NAME_BY_EVENT_SUBTYPE.get(event.event_subtype)
    if strategy_name is None:
        raise HistoricalEvalValidationError(f"unsupported event_subtype: {event.event_subtype!r}")

    if event.event_subtype == "breakout":
        rationale = (
            "检测到突破事件：breakout_pct="
            + _feature_value_by_name(event, "breakout_pct")
            + ", volume_ratio="
            + _feature_value_by_name(event, "volume_ratio")
            + ", change_pct="
            + _feature_value_by_name(event, "change_pct")
        )
    elif event.event_subtype == "reversal":
        rationale = (
            "检测到反转事件：drawdown_pct="
            + _feature_value_by_name(event, "drawdown_pct")
            + ", reversal_body_pct="
            + _feature_value_by_name(event, "reversal_body_pct")
            + ", volume_ratio="
            + _feature_value_by_name(event, "volume_ratio")
        )
    elif event.event_subtype == "volume_surge":
        rationale = (
            "检测到异动事件：volume_ratio="
            + _feature_value_by_name(event, "volume_ratio")
            + ", amplitude="
            + _feature_value_by_name(event, "amplitude")
            + ", abs_change_pct="
            + _feature_value_by_name(event, "abs_change_pct")
        )
    elif event.event_subtype == "panic_oversold":
        change_pct_text = _optional_feature_value_by_name(event, "change_pct")
        rationale = (
            "检测到恐慌超跌事件：rsi="
            + _feature_value_by_name(event, "rsi")
        )
        if change_pct_text is not None:
            rationale += ", change_pct=" + change_pct_text
    else:
        rationale = (
            "检测到统计滞后偏离事件：zscore="
            + _feature_value_by_name(event, "zscore")
            + ", abs_zscore="
            + _feature_value_by_name(event, "abs_zscore")
        )

    holding_days = _DEFAULT_HOLDING_DAYS
    if formula_engine is not None:
        holding_days = formula_engine.max_holding_days

    confidence = round(min(max(event.severity, 0.05), 0.95), 4)
    return HistoricalStrategyPlan(
        event_key=event.event_key,
        symbol=event.symbol,
        operation_profile="historical_swing",
        strategy_family="historical_bar_followup",
        strategy_template=strategy_template,
        strategy_name=strategy_name,
        action="buy",
        policy_hint="historical_fixed_holding_v1",
        target_position_pct=1.0,
        entry_delay_minutes=0,
        planned_holding_minutes=holding_days * 24 * 60,
        planned_holding_trading_days=holding_days,
        expected_edge_bps=round(event.severity * 1000, 2),
        confidence=confidence,
        rationale=rationale,
    )
