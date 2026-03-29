from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha1
from json import dumps
from math import isfinite, sqrt
from re import Pattern, compile as re_compile
from app.schemas.events import TopFeature
from app.schemas.historical_eval import HistoricalDataQualityStatus, HistoricalEventSubtype, HistoricalEventType
from app.services.historical_market_data_service import (
    HistoricalBar,
    HistoricalEvalValidationError,
    HistoricalQueryScope,
    get_lookback_start_date,
    resolve_entry_date,
    resolve_fingerprint_end_date,
    resolve_observed_last_date,
    resolve_planned_exit_date,
)


DETECTOR_VERSION = "v1_daily_bar_core"
REPLAY_VERSION = "v1_fixed_holding_close_exit"

MIN_LOOKBACK_TRADING_DAYS = 20
FIXED_HOLDING_TRADING_DAYS = 5

BREAKOUT_LOOKBACK_DAYS = 20
VOLUME_AVG_LOOKBACK_DAYS = 20
REVERSAL_DRAWDOWN_LOOKBACK_DAYS = 5

BREAKOUT_MIN_CLOSE_RATIO = 0.02
BREAKOUT_MIN_VOLUME_RATIO = 1.8
BREAKOUT_MIN_CHANGE_PCT = 3.0

REVERSAL_MIN_DRAWDOWN_RATIO = 0.08
REVERSAL_MIN_CHANGE_PCT = 2.5
REVERSAL_MIN_AMPLITUDE_PCT = 6.0
REVERSAL_MIN_VOLUME_RATIO = 1.5

VOLUME_SURGE_MIN_VOLUME_RATIO = 2.5
VOLUME_SURGE_MIN_AMPLITUDE_PCT = 4.0
VOLUME_SURGE_MIN_ABS_CHANGE_PCT = 1.5

PANIC_OVERSOLD_RSI_PERIOD = 14
PANIC_OVERSOLD_MAX_RSI = 30.0

STAT_ARB_LAG_ZSCORE_WINDOW = 20
STAT_ARB_LAG_MIN_ABS_ZSCORE = 2.0

BREAKOUT_SEVERITY_DRAWDOWN_CAP = 0.08
BREAKOUT_SEVERITY_VOLUME_DIVISOR = 2.0
BREAKOUT_SEVERITY_CHANGE_DIVISOR = 8.0

REVERSAL_SEVERITY_DRAWDOWN_DIVISOR = 0.12
REVERSAL_SEVERITY_CHANGE_DIVISOR = 6.0
REVERSAL_SEVERITY_VOLUME_DIVISOR = 3.0

VOLUME_SURGE_SEVERITY_VOLUME_DIVISOR = 4.0
VOLUME_SURGE_SEVERITY_AMPLITUDE_DIVISOR = 10.0
VOLUME_SURGE_SEVERITY_CHANGE_DIVISOR = 6.0

EVENT_KEY_REGEX: Pattern[str] = re_compile(
    r"^hist::(?P<symbol>[0-9]{6})::(?P<event_type>daily_kline|daily_breakout|daily_reversal|daily_volume_surge)::(?:(?P<event_subtype>breakout|reversal|volume_surge|panic_oversold|stat_arb_lag)::)?(?P<trade_date>\d{4}-\d{2}-\d{2})::(?P<detector_version>[a-z0-9_]+)::(?P<parameter_hash>[0-9a-f]{12})::(?P<replay_version>[a-z0-9_]+)::(?P<as_of_date>\d{4}-\d{2}-\d{2})::(?P<source_fingerprint>[0-9a-f]{16})$"
)

@dataclass(frozen=True, slots=True)
class ParsedEventKey:
    symbol: str
    event_type: HistoricalEventType
    event_subtype: HistoricalEventSubtype
    trade_date: str
    detector_version: str
    parameter_hash: str
    replay_version: str
    as_of_date: str
    source_fingerprint: str


@dataclass(frozen=True, slots=True)
class HistoricalEventCandidate:
    event_key: str
    symbol: str
    event_type: HistoricalEventType
    event_subtype: HistoricalEventSubtype
    trade_date: str
    start_ts: str
    end_ts: str
    as_of_date: str
    detector_version: str
    parameter_hash: str
    replay_version: str
    source_fingerprint: str
    severity: float
    top_features: list[TopFeature]
    data_quality_status: HistoricalDataQualityStatus
    signal_context: dict[str, object]


def _parse_iso_date(value: str, *, field_name: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError) as exc:
        raise HistoricalEvalValidationError(f"invalid {field_name}: {value!r}") from exc


def _decimal_to_plain_string(value: object, *, max_places: int | None = None) -> str:
    decimal_value = Decimal(str(value))
    if not decimal_value.is_finite():
        raise HistoricalEvalValidationError(f"invalid numeric value: {value!r}")
    if max_places is not None:
        quant = Decimal("1") if max_places == 0 else Decimal("0." + ("0" * (max_places - 1)) + "1")
        decimal_value = decimal_value.quantize(quant, rounding=ROUND_HALF_UP)
    text = format(decimal_value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if text == "-0":
        return "0"
    return text


def _build_legacy_parameter_hash_input() -> dict[str, str]:
    return {
        "breakout_lookback_days": _decimal_to_plain_string(BREAKOUT_LOOKBACK_DAYS),
        "breakout_min_change_pct": _decimal_to_plain_string(BREAKOUT_MIN_CHANGE_PCT),
        "breakout_min_close_pct": _decimal_to_plain_string(BREAKOUT_MIN_CLOSE_RATIO),
        "breakout_min_volume_ratio": _decimal_to_plain_string(BREAKOUT_MIN_VOLUME_RATIO),
        "detector_version": DETECTOR_VERSION,
        "reversal_drawdown_lookback_days": _decimal_to_plain_string(REVERSAL_DRAWDOWN_LOOKBACK_DAYS),
        "reversal_min_amplitude_pct": _decimal_to_plain_string(REVERSAL_MIN_AMPLITUDE_PCT),
        "reversal_min_change_pct": _decimal_to_plain_string(REVERSAL_MIN_CHANGE_PCT),
        "reversal_min_drawdown_pct": _decimal_to_plain_string(REVERSAL_MIN_DRAWDOWN_RATIO),
        "reversal_min_volume_ratio": _decimal_to_plain_string(REVERSAL_MIN_VOLUME_RATIO),
        "volume_avg_lookback_days": _decimal_to_plain_string(VOLUME_AVG_LOOKBACK_DAYS),
        "volume_surge_min_abs_change_pct": _decimal_to_plain_string(VOLUME_SURGE_MIN_ABS_CHANGE_PCT),
        "volume_surge_min_amplitude_pct": _decimal_to_plain_string(VOLUME_SURGE_MIN_AMPLITUDE_PCT),
        "volume_surge_min_volume_ratio": _decimal_to_plain_string(VOLUME_SURGE_MIN_VOLUME_RATIO),
    }


def _canonical_number_or_null(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    return _decimal_to_plain_string(value)


def _clip01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _require_positive_float(value: object) -> float | None:
    numeric = _to_finite_float(value)
    if numeric is None or numeric <= 0:
        return None
    return numeric


def _require_series_positive_floats(values: Sequence[object]) -> list[float] | None:
    result: list[float] = []
    for value in values:
        numeric = _require_positive_float(value)
        if numeric is None:
            return None
        result.append(numeric)
    return result


def _sorted_bars(bars: Sequence[HistoricalBar]) -> list[HistoricalBar]:
    return sorted(bars, key=lambda item: item.trade_date)


def _bar_to_fingerprint_row(bar: HistoricalBar) -> dict[str, object]:
    return {
        "trade_date": bar.trade_date,
        "open": _canonical_number_or_null(bar.open),
        "high": _canonical_number_or_null(bar.high),
        "low": _canonical_number_or_null(bar.low),
        "close": _canonical_number_or_null(bar.close),
        "volume": _canonical_number_or_null(bar.volume),
        "amount": _canonical_number_or_null(bar.amount),
        "amplitude": _canonical_number_or_null(bar.amplitude),
        "change_pct": _canonical_number_or_null(bar.change_pct),
        "change_amt": _canonical_number_or_null(bar.change_amt),
        "turnover_rate": _canonical_number_or_null(bar.turnover_rate),
        "market_cap": _canonical_number_or_null(bar.market_cap),
        "board": _canonical_number_or_null(bar.board),
    }


def _to_finite_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(Decimal(str(value)))
    except (TypeError, ValueError):
        return None
    if not isfinite(numeric):
        return None
    return numeric


def _require_finite_float(value: object) -> float | None:
    return _to_finite_float(value)


def _window_average(values: Sequence[float]) -> float | None:
    if not values:
        return None
    average = sum(values) / len(values)
    if average <= 0 or not isfinite(average):
        return None
    return average


def _calculate_rsi_from_closes(closes: Sequence[float], *, period: int) -> float | None:
    if period <= 0 or len(closes) < period + 1:
        return None
    deltas = [closes[idx] - closes[idx - 1] for idx in range(1, len(closes))]
    gains = [max(delta, 0.0) for delta in deltas]
    losses = [max(-delta, 0.0) for delta in deltas]
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0 and avg_gain == 0:
        return 50.0
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def _calculate_window_zscore(values: Sequence[float]) -> tuple[float, float, float] | None:
    if not values:
        return None
    mean_value = sum(values) / len(values)
    variance = sum((item - mean_value) ** 2 for item in values) / len(values)
    if variance <= 0:
        return None
    std_dev = sqrt(variance)
    if not isfinite(std_dev) or std_dev <= 0:
        return None
    current_value = values[-1]
    zscore = (current_value - mean_value) / std_dev
    if not isfinite(zscore):
        return None
    return zscore, mean_value, std_dev


def _build_event_key(
    *,
    symbol: str,
    event_subtype: HistoricalEventSubtype,
    trade_date: str,
    parameter_hash: str,
    as_of_date: str,
    source_fingerprint: str,
) -> str:
    return (
        f"hist::{symbol}::daily_kline::{event_subtype}::{trade_date}::{DETECTOR_VERSION}::"
        f"{parameter_hash}::{REPLAY_VERSION}::{as_of_date}::{source_fingerprint}"
    )


def _feature_value_map(top_features: Sequence[TopFeature]) -> dict[str, float]:
    return {feature.name: feature.value for feature in top_features}


def _feature_value(feature_context: Mapping[str, object], key: str) -> object:
    return feature_context[key]


def parse_event_key(event_key: str) -> ParsedEventKey:
    match = EVENT_KEY_REGEX.fullmatch(event_key)
    if match is None:
        raise HistoricalEvalValidationError(f"invalid event_key: {event_key!r}")
    event_type = match.group("event_type")
    event_subtype = match.group("event_subtype")
    if event_type == "daily_kline":
        if event_subtype is None:
            raise HistoricalEvalValidationError(f"invalid event_key: {event_key!r}")
        if event_subtype == "breakout":
            parsed_event_subtype: HistoricalEventSubtype = "breakout"
        elif event_subtype == "reversal":
            parsed_event_subtype = "reversal"
        elif event_subtype == "volume_surge":
            parsed_event_subtype = "volume_surge"
        elif event_subtype == "panic_oversold":
            parsed_event_subtype = "panic_oversold"
        elif event_subtype == "stat_arb_lag":
            parsed_event_subtype = "stat_arb_lag"
        else:
            raise HistoricalEvalValidationError(f"invalid event_key: {event_key!r}")
    else:
        if event_subtype is not None:
            raise HistoricalEvalValidationError(f"invalid event_key: {event_key!r}")
        if event_type == "daily_breakout":
            parsed_event_subtype = "breakout"
        elif event_type == "daily_reversal":
            parsed_event_subtype = "reversal"
        elif event_type == "daily_volume_surge":
            parsed_event_subtype = "volume_surge"
        else:
            raise HistoricalEvalValidationError(f"invalid event_key: {event_key!r}")
    return ParsedEventKey(
        symbol=match.group("symbol"),
        event_type="daily_kline",
        event_subtype=parsed_event_subtype,
        trade_date=match.group("trade_date"),
        detector_version=match.group("detector_version"),
        parameter_hash=match.group("parameter_hash"),
        replay_version=match.group("replay_version"),
        as_of_date=match.group("as_of_date"),
        source_fingerprint=match.group("source_fingerprint"),
    )


def _build_parameter_hash_input(event_subtype: HistoricalEventSubtype) -> dict[str, str]:
    payload = _build_legacy_parameter_hash_input()
    if event_subtype == "panic_oversold":
        payload.update(
            {
                "panic_oversold_rsi_period": _decimal_to_plain_string(PANIC_OVERSOLD_RSI_PERIOD),
                "panic_oversold_max_rsi": _decimal_to_plain_string(PANIC_OVERSOLD_MAX_RSI),
            }
        )
    elif event_subtype == "stat_arb_lag":
        payload.update(
            {
                "stat_arb_lag_zscore_window": _decimal_to_plain_string(STAT_ARB_LAG_ZSCORE_WINDOW),
                "stat_arb_lag_min_abs_zscore": _decimal_to_plain_string(STAT_ARB_LAG_MIN_ABS_ZSCORE),
            }
        )
    return payload


def build_parameter_hash(event_subtype: HistoricalEventSubtype) -> str:
    canonical_json = dumps(
        _build_parameter_hash_input(event_subtype),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return sha1(canonical_json.encode("utf-8")).hexdigest()[:12]


def build_source_fingerprint(bars: Sequence[HistoricalBar]) -> str:
    canonical_rows = [_bar_to_fingerprint_row(bar) for bar in _sorted_bars(bars)]
    canonical_json = dumps(canonical_rows, ensure_ascii=False, separators=(",", ":"))
    return sha1(canonical_json.encode("utf-8")).hexdigest()[:16]


def _build_signal_context(
    *,
    lookback_start_date: str,
    observed_last_date: str,
    entry_date: str | None,
    planned_exit_date: str | None,
    fingerprint_end_date: str,
    feature_context: dict[str, object],
) -> dict[str, object]:
    return {
        "lookback_start_date": lookback_start_date,
        "observed_last_date": observed_last_date,
        "entry_date": entry_date,
        "planned_exit_date": planned_exit_date,
        "fingerprint_end_date": fingerprint_end_date,
        "failed_hold_index": None,
        "start_ts_source": "trade_date 09:30:00 Asia/Shanghai",
        "end_ts_source": "trade_date 15:00:00 Asia/Shanghai",
        "top_features_context": feature_context,
    }


def _build_candidate(
    *,
    symbol: str,
    event_subtype: HistoricalEventSubtype,
    bar: HistoricalBar,
    visible_bars: Sequence[HistoricalBar],
    visible_trading_dates: Sequence[str],
    index: int,
    as_of_date: str,
    top_features: list[TopFeature],
    severity: float,
    feature_context: dict[str, object],
) -> HistoricalEventCandidate | None:
    try:
        trade_date = bar.trade_date
        lookback_start_date = get_lookback_start_date(
            visible_trading_dates,
            anchor_date=trade_date,
            lookback_days=MIN_LOOKBACK_TRADING_DAYS,
        )
        if lookback_start_date is None:
            return None
        observed_last_date = resolve_observed_last_date(visible_trading_dates, trade_date=trade_date, as_of_date=as_of_date)
        if observed_last_date is None:
            return None
        entry_date = resolve_entry_date(visible_trading_dates, trade_date=trade_date, as_of_date=as_of_date)
        planned_exit_date = resolve_planned_exit_date(
            visible_trading_dates,
            entry_date=entry_date,
            holding_trading_days=FIXED_HOLDING_TRADING_DAYS,
        )
        fingerprint_end_date = resolve_fingerprint_end_date(
            observed_last_date=observed_last_date,
            planned_exit_date=planned_exit_date,
        )
        if fingerprint_end_date is None:
            return None

        fingerprint_bars = [
            item
            for item in visible_bars
            if lookback_start_date <= item.trade_date <= fingerprint_end_date
        ]
        source_fingerprint = build_source_fingerprint(fingerprint_bars)
        parameter_hash = build_parameter_hash(event_subtype)
        event_key = _build_event_key(
            symbol=symbol,
            event_subtype=event_subtype,
            trade_date=trade_date,
            parameter_hash=parameter_hash,
            as_of_date=as_of_date,
            source_fingerprint=source_fingerprint,
        )
        return HistoricalEventCandidate(
            event_key=event_key,
            symbol=symbol,
            event_type="daily_kline",
            event_subtype=event_subtype,
            trade_date=trade_date,
            start_ts=f"{trade_date} 09:30:00",
            end_ts=f"{trade_date} 15:00:00",
            as_of_date=as_of_date,
            detector_version=DETECTOR_VERSION,
            parameter_hash=parameter_hash,
            replay_version=REPLAY_VERSION,
            source_fingerprint=source_fingerprint,
            severity=severity,
            top_features=top_features,
            data_quality_status="ok",
            signal_context=_build_signal_context(
                lookback_start_date=lookback_start_date,
                observed_last_date=observed_last_date,
                entry_date=entry_date,
                planned_exit_date=planned_exit_date,
                fingerprint_end_date=fingerprint_end_date,
                feature_context=feature_context,
            ),
        )
    except HistoricalEvalValidationError:
        return None


def _detect_breakout_candidate(
    *,
        symbol: str,
        bar: HistoricalBar,
        visible_bars: Sequence[HistoricalBar],
        visible_trading_dates: Sequence[str],
        index: int,
        as_of_date: str,
) -> HistoricalEventCandidate | None:
    prev_20 = visible_bars[index - BREAKOUT_LOOKBACK_DAYS : index]
    prev_high_values = _require_series_positive_floats([item.high for item in prev_20])
    prev_volume_values = _require_series_positive_floats([item.volume for item in prev_20])
    current_open = _require_positive_float(bar.open)
    current_high = _require_positive_float(bar.high)
    current_low = _require_positive_float(bar.low)
    current_close = _require_positive_float(bar.close)
    current_volume = _require_positive_float(bar.volume)
    change_pct = _require_finite_float(bar.change_pct)
    if (
        current_open is None
        or current_high is None
        or current_low is None
        or current_close is None
        or current_volume is None
        or change_pct is None
    ):
        return None
    if prev_high_values is None or len(prev_high_values) != BREAKOUT_LOOKBACK_DAYS:
        return None
    prev_20d_high = max(prev_high_values)
    avg_volume = _window_average(prev_volume_values) if prev_volume_values is not None else None
    if prev_20d_high is None or prev_20d_high <= 0 or avg_volume is None:
        return None

    breakout_pct = (current_close / prev_20d_high) - 1
    volume_ratio = current_volume / avg_volume
    if current_close < prev_20d_high * (1.0 + BREAKOUT_MIN_CLOSE_RATIO):
        return None
    if volume_ratio < BREAKOUT_MIN_VOLUME_RATIO or change_pct < BREAKOUT_MIN_CHANGE_PCT:
        return None

    severity = _clip01(
        0.5 * min(breakout_pct / BREAKOUT_SEVERITY_DRAWDOWN_CAP, 1.0)
        + 0.3 * min((volume_ratio - 1.0) / BREAKOUT_SEVERITY_VOLUME_DIVISOR, 1.0)
        + 0.2 * min(change_pct / BREAKOUT_SEVERITY_CHANGE_DIVISOR, 1.0)
    )
    top_features = [
        TopFeature(name="breakout_pct", value=breakout_pct),
        TopFeature(name="volume_ratio", value=volume_ratio),
        TopFeature(name="change_pct", value=change_pct),
    ]
    return _build_candidate(
        symbol=symbol,
        event_subtype="breakout",
        bar=bar,
        visible_bars=visible_bars,
        visible_trading_dates=visible_trading_dates,
        index=index,
        as_of_date=as_of_date,
        top_features=top_features,
        severity=severity,
        feature_context={
            "prev_20d_high": prev_20d_high,
            "avg_prev_20d_volume": avg_volume,
            "breakout_pct": breakout_pct,
            "volume_ratio": volume_ratio,
            "change_pct": change_pct,
            "current_open": current_open,
            "current_high": current_high,
            "current_low": current_low,
            "current_close": current_close,
            "current_volume": current_volume,
        },
    )


def _detect_reversal_candidate(
    *,
        symbol: str,
        bar: HistoricalBar,
        visible_bars: Sequence[HistoricalBar],
        visible_trading_dates: Sequence[str],
        index: int,
        as_of_date: str,
) -> HistoricalEventCandidate | None:
    prev_5 = visible_bars[index - REVERSAL_DRAWDOWN_LOOKBACK_DAYS : index]
    prev_close_values = _require_series_positive_floats([item.close for item in prev_5])
    prev_volume_values = _require_series_positive_floats(
        [item.volume for item in visible_bars[index - VOLUME_AVG_LOOKBACK_DAYS : index]]
    )
    current_open = _require_positive_float(bar.open)
    current_high = _require_positive_float(bar.high)
    current_low = _require_positive_float(bar.low)
    current_close = _require_positive_float(bar.close)
    current_volume = _require_positive_float(bar.volume)
    current_change_pct = _require_finite_float(bar.change_pct)
    current_amplitude = _require_positive_float(bar.amplitude)
    if (
        current_open is None
        or current_high is None
        or current_low is None
        or current_close is None
        or current_volume is None
        or current_change_pct is None
        or current_amplitude is None
        or current_open <= 0
    ):
        return None

    if prev_close_values is None or len(prev_close_values) != REVERSAL_DRAWDOWN_LOOKBACK_DAYS:
        return None
    prev_5_peak_close = max(prev_close_values)
    if prev_5_peak_close <= 0:
        return None
    prev_1_close = prev_close_values[-1]
    drawdown_pct = (prev_1_close / prev_5_peak_close) - 1
    avg_volume = _window_average(prev_volume_values) if prev_volume_values is not None else None
    if avg_volume is None:
        return None

    volume_ratio = current_volume / avg_volume
    reversal_body_pct = (current_close - current_open) / current_open
    if drawdown_pct > -REVERSAL_MIN_DRAWDOWN_RATIO:
        return None
    if (
        current_close <= current_open
        or current_change_pct < REVERSAL_MIN_CHANGE_PCT
        or current_amplitude < REVERSAL_MIN_AMPLITUDE_PCT
        or volume_ratio < REVERSAL_MIN_VOLUME_RATIO
    ):
        return None

    severity = _clip01(
        0.4 * min(abs(drawdown_pct) / REVERSAL_SEVERITY_DRAWDOWN_DIVISOR, 1.0)
        + 0.3 * min(current_change_pct / REVERSAL_SEVERITY_CHANGE_DIVISOR, 1.0)
        + 0.3 * min(volume_ratio / REVERSAL_SEVERITY_VOLUME_DIVISOR, 1.0)
    )
    top_features = [
        TopFeature(name="drawdown_pct", value=drawdown_pct),
        TopFeature(name="reversal_body_pct", value=reversal_body_pct),
        TopFeature(name="volume_ratio", value=volume_ratio),
    ]
    return _build_candidate(
        symbol=symbol,
        event_subtype="reversal",
        bar=bar,
        visible_bars=visible_bars,
        visible_trading_dates=visible_trading_dates,
        index=index,
        as_of_date=as_of_date,
        top_features=top_features,
        severity=severity,
        feature_context={
            "prev_5_peak_close": prev_5_peak_close,
            "prev_1_close": prev_1_close,
            "drawdown_pct": drawdown_pct,
            "reversal_body_pct": reversal_body_pct,
            "volume_ratio": volume_ratio,
            "change_pct": current_change_pct,
            "amplitude": current_amplitude,
            "avg_prev_20d_volume": avg_volume,
            "current_open": current_open,
            "current_high": current_high,
            "current_low": current_low,
            "current_close": current_close,
            "current_volume": current_volume,
        },
    )


def _detect_volume_surge_candidate(
    *,
        symbol: str,
        bar: HistoricalBar,
        visible_bars: Sequence[HistoricalBar],
        visible_trading_dates: Sequence[str],
        index: int,
        as_of_date: str,
) -> HistoricalEventCandidate | None:
    prev_20 = visible_bars[index - VOLUME_AVG_LOOKBACK_DAYS : index]
    prev_volume_values = _require_series_positive_floats([item.volume for item in prev_20])
    current_open = _require_positive_float(bar.open)
    current_high = _require_positive_float(bar.high)
    current_low = _require_positive_float(bar.low)
    current_close = _require_positive_float(bar.close)
    current_volume = _require_positive_float(bar.volume)
    current_amplitude = _require_positive_float(bar.amplitude)
    current_change_pct = _require_finite_float(bar.change_pct)
    if (
        current_open is None
        or current_high is None
        or current_low is None
        or current_close is None
        or current_volume is None
        or current_amplitude is None
        or current_change_pct is None
    ):
        return None
    avg_volume = _window_average(prev_volume_values) if prev_volume_values is not None else None
    if avg_volume is None:
        return None

    volume_ratio = current_volume / avg_volume
    abs_change_pct = abs(current_change_pct)
    if volume_ratio < VOLUME_SURGE_MIN_VOLUME_RATIO or current_amplitude < VOLUME_SURGE_MIN_AMPLITUDE_PCT or abs_change_pct < VOLUME_SURGE_MIN_ABS_CHANGE_PCT:
        return None

    severity = _clip01(
        0.5 * min(volume_ratio / VOLUME_SURGE_SEVERITY_VOLUME_DIVISOR, 1.0)
        + 0.3 * min(current_amplitude / VOLUME_SURGE_SEVERITY_AMPLITUDE_DIVISOR, 1.0)
        + 0.2 * min(abs(current_change_pct) / VOLUME_SURGE_SEVERITY_CHANGE_DIVISOR, 1.0)
    )
    top_features = [
        TopFeature(name="volume_ratio", value=volume_ratio),
        TopFeature(name="amplitude", value=current_amplitude),
        TopFeature(name="abs_change_pct", value=abs_change_pct),
    ]
    return _build_candidate(
        symbol=symbol,
        event_subtype="volume_surge",
        bar=bar,
        visible_bars=visible_bars,
        visible_trading_dates=visible_trading_dates,
        index=index,
        as_of_date=as_of_date,
        top_features=top_features,
        severity=severity,
        feature_context={
            "avg_prev_20d_volume": avg_volume,
            "volume_ratio": volume_ratio,
            "amplitude": current_amplitude,
            "abs_change_pct": abs_change_pct,
            "change_pct": current_change_pct,
            "current_open": current_open,
            "current_high": current_high,
            "current_low": current_low,
            "current_close": current_close,
            "current_volume": current_volume,
        },
    )


def _detect_panic_oversold_candidate(
    *,
        symbol: str,
        bar: HistoricalBar,
        visible_bars: Sequence[HistoricalBar],
        visible_trading_dates: Sequence[str],
        index: int,
        as_of_date: str,
) -> HistoricalEventCandidate | None:
    rsi_window = visible_bars[index - PANIC_OVERSOLD_RSI_PERIOD : index + 1]
    close_values = _require_series_positive_floats([item.close for item in rsi_window])
    if close_values is None or len(close_values) != PANIC_OVERSOLD_RSI_PERIOD + 1:
        return None

    rsi = _calculate_rsi_from_closes(close_values, period=PANIC_OVERSOLD_RSI_PERIOD)
    if rsi is None or rsi > PANIC_OVERSOLD_MAX_RSI:
        return None

    change_pct = _require_finite_float(bar.change_pct)
    severity_base = min((PANIC_OVERSOLD_MAX_RSI - rsi) / PANIC_OVERSOLD_MAX_RSI, 1.0)
    change_boost = min(abs(change_pct) / 10.0, 1.0) if change_pct is not None else 0.0
    severity = _clip01(0.8 * severity_base + 0.2 * change_boost)

    top_features = [TopFeature(name="rsi", value=rsi)]
    if change_pct is not None:
        top_features.append(TopFeature(name="change_pct", value=change_pct))

    feature_context: dict[str, object] = {
        "rsi": rsi,
        "rsi_period": PANIC_OVERSOLD_RSI_PERIOD,
    }
    if change_pct is not None:
        feature_context["change_pct"] = change_pct

    return _build_candidate(
        symbol=symbol,
        event_subtype="panic_oversold",
        bar=bar,
        visible_bars=visible_bars,
        visible_trading_dates=visible_trading_dates,
        index=index,
        as_of_date=as_of_date,
        top_features=top_features,
        severity=severity,
        feature_context=feature_context,
    )


def _detect_stat_arb_lag_candidate(
    *,
        symbol: str,
        bar: HistoricalBar,
        visible_bars: Sequence[HistoricalBar],
        visible_trading_dates: Sequence[str],
        index: int,
        as_of_date: str,
) -> HistoricalEventCandidate | None:
    zscore_window = visible_bars[index - STAT_ARB_LAG_ZSCORE_WINDOW + 1 : index + 1]
    close_values = _require_series_positive_floats([item.close for item in zscore_window])
    if close_values is None or len(close_values) != STAT_ARB_LAG_ZSCORE_WINDOW:
        return None

    zscore_result = _calculate_window_zscore(close_values)
    if zscore_result is None:
        return None
    zscore, mean_close, std_close = zscore_result
    abs_zscore = abs(zscore)
    if abs_zscore < STAT_ARB_LAG_MIN_ABS_ZSCORE:
        return None

    severity = _clip01(min(abs_zscore / 3.0, 1.0))
    top_features = [
        TopFeature(name="zscore", value=zscore),
        TopFeature(name="abs_zscore", value=abs_zscore),
    ]
    return _build_candidate(
        symbol=symbol,
        event_subtype="stat_arb_lag",
        bar=bar,
        visible_bars=visible_bars,
        visible_trading_dates=visible_trading_dates,
        index=index,
        as_of_date=as_of_date,
        top_features=top_features,
        severity=severity,
        feature_context={
            "zscore": zscore,
            "abs_zscore": abs_zscore,
            "zscore_window": STAT_ARB_LAG_ZSCORE_WINDOW,
            "mean_close": mean_close,
            "std_close": std_close,
        },
    )


def detect_events(
    scope: HistoricalQueryScope,
    bars_by_symbol: Mapping[str, Sequence[HistoricalBar]],
) -> list[HistoricalEventCandidate]:
    candidates: list[HistoricalEventCandidate] = []
    for symbol in sorted(bars_by_symbol):
        bars = _sorted_bars(bars_by_symbol[symbol])
        visible_bars = [bar for bar in bars if bar.trade_date <= scope.as_of_date]
        if not visible_bars:
            continue
        visible_trading_dates = [bar.trade_date for bar in visible_bars]

        if scope.event_subtype is None:
            detector_types: Sequence[HistoricalEventSubtype] = (
                "breakout",
                "reversal",
                "volume_surge",
                "panic_oversold",
                "stat_arb_lag",
            )
        else:
            if scope.event_subtype == "breakout":
                detector_types = ("breakout",)
            elif scope.event_subtype == "reversal":
                detector_types = ("reversal",)
            elif scope.event_subtype == "volume_surge":
                detector_types = ("volume_surge",)
            elif scope.event_subtype == "panic_oversold":
                detector_types = ("panic_oversold",)
            elif scope.event_subtype == "stat_arb_lag":
                detector_types = ("stat_arb_lag",)
            else:
                raise HistoricalEvalValidationError(f"invalid event_subtype: {scope.event_subtype!r}")

        for index, bar in enumerate(visible_bars):
            if bar.trade_date < scope.start_date or bar.trade_date > scope.end_date:
                continue
            if bar.trade_date > scope.as_of_date:
                continue
            if index < MIN_LOOKBACK_TRADING_DAYS:
                continue

            for detector_type in detector_types:
                if detector_type == "breakout":
                    breakout_candidate = _detect_breakout_candidate(
                        symbol=symbol,
                        bar=bar,
                        visible_bars=visible_bars,
                        visible_trading_dates=visible_trading_dates,
                        index=index,
                        as_of_date=scope.as_of_date,
                    )
                    if breakout_candidate is not None:
                        candidates.append(breakout_candidate)
                elif detector_type == "reversal":
                    reversal_candidate = _detect_reversal_candidate(
                        symbol=symbol,
                        bar=bar,
                        visible_bars=visible_bars,
                        visible_trading_dates=visible_trading_dates,
                        index=index,
                        as_of_date=scope.as_of_date,
                    )
                    if reversal_candidate is not None:
                        candidates.append(reversal_candidate)
                elif detector_type == "volume_surge":
                    volume_surge_candidate = _detect_volume_surge_candidate(
                        symbol=symbol,
                        bar=bar,
                        visible_bars=visible_bars,
                        visible_trading_dates=visible_trading_dates,
                        index=index,
                        as_of_date=scope.as_of_date,
                    )
                    if volume_surge_candidate is not None:
                        candidates.append(volume_surge_candidate)
                elif detector_type == "panic_oversold":
                    panic_oversold_candidate = _detect_panic_oversold_candidate(
                        symbol=symbol,
                        bar=bar,
                        visible_bars=visible_bars,
                        visible_trading_dates=visible_trading_dates,
                        index=index,
                        as_of_date=scope.as_of_date,
                    )
                    if panic_oversold_candidate is not None:
                        candidates.append(panic_oversold_candidate)
                else:
                    stat_arb_lag_candidate = _detect_stat_arb_lag_candidate(
                        symbol=symbol,
                        bar=bar,
                        visible_bars=visible_bars,
                        visible_trading_dates=visible_trading_dates,
                        index=index,
                        as_of_date=scope.as_of_date,
                    )
                    if stat_arb_lag_candidate is not None:
                        candidates.append(stat_arb_lag_candidate)

    return candidates
