"""桥接层：将事件源适配器输出转换为回测管道可消费的 HistoricalEventCandidate"""

from __future__ import annotations

from hashlib import sha1
from json import dumps
from typing import Any, cast

from app.schemas.events import TopFeature
from app.schemas.historical_eval import HistoricalEventSubtype, HistoricalEventType
from app.services.event_source_protocol import DetectedEvent
from app.services.historical_event_detector import (
    DETECTOR_VERSION,
    REPLAY_VERSION,
    HistoricalEventCandidate,
)


_DEFAULT_SUBTYPES: dict[str, str] = {
    "northbound_flow": "northbound_surge",
    "announcement_event": "announcement_positive",
    "dragon_tiger": "institution_net_buy",
}


def convert_detected_event_to_candidate(
    event: DetectedEvent,
    daily_bars_map: dict[str, Any] | None = None,
) -> HistoricalEventCandidate:
    """将 DetectedEvent 转换为 HistoricalEventCandidate

    关键映射:
    - event.event_type_code -> candidate.event_type
    - event.payload -> candidate.signal_context
    - event.severity -> candidate.severity
    - event.symbol -> candidate.symbol
    """
    trade_date = event.detected_at.strftime("%Y-%m-%d")
    start_ts = event.detected_at.isoformat()

    event_subtype = event.payload.get("event_subtype", _infer_subtype(event))

    signal_context: dict[str, object] = dict(event.payload)
    if "entry_date" not in signal_context:
        signal_context["entry_date"] = _next_trading_date(trade_date, daily_bars_map)

    top_features = _extract_top_features(event)

    fingerprint_data = dumps(
        {
            "event_id": event.event_id,
            "symbol": event.symbol,
            "event_type_code": event.event_type_code,
            "trade_date": trade_date,
        },
        sort_keys=True,
    )
    source_fingerprint = sha1(fingerprint_data.encode()).hexdigest()

    parameter_hash = sha1(
        dumps(event.payload, sort_keys=True, default=str).encode()
    ).hexdigest()[:16]

    return HistoricalEventCandidate(
        event_key=event.event_id,
        symbol=event.symbol,
        event_type=cast(HistoricalEventType, event.event_type_code),
        event_subtype=cast(HistoricalEventSubtype, event_subtype),
        trade_date=trade_date,
        start_ts=start_ts,
        end_ts=start_ts,
        as_of_date=trade_date,
        detector_version=DETECTOR_VERSION,
        parameter_hash=parameter_hash,
        replay_version=REPLAY_VERSION,
        source_fingerprint=source_fingerprint,
        severity=event.severity,
        top_features=top_features,
        data_quality_status="ok",
        signal_context=signal_context,
    )


def _infer_subtype(event: DetectedEvent) -> str:
    """根据 event_type_code 推断默认子类型"""
    return _DEFAULT_SUBTYPES.get(event.event_type_code, event.event_type_code)


def _extract_top_features(event: DetectedEvent) -> list[TopFeature]:
    """从 DetectedEvent.payload 中提取 top features"""
    features: list[TopFeature] = []
    feature_keys = event.payload.get("feature_keys", [])
    if not isinstance(feature_keys, list):
        return features
    for key in feature_keys:
        value = event.payload.get(key)
        if value is not None:
            try:
                features.append(TopFeature(name=key, value=float(value)))
            except (TypeError, ValueError):
                continue
    return features


def _next_trading_date(
    trade_date: str,
    daily_bars_map: dict[str, Any] | None,
) -> str | None:
    """获取下一个交易日作为 entry_date"""
    if daily_bars_map is None:
        return trade_date
    sorted_dates = sorted(daily_bars_map.keys())
    for d in sorted_dates:
        if d > trade_date:
            return d
    return None
