from __future__ import annotations

from collections import defaultdict

from pydantic import BaseModel, Field

from app.services.data_ingest import NormalizedWindow
from app.services.baseline_model import BaselineModelService, TopFeature
from app.services.lob_model import LobModelService, LobScoreResult

EVENT_TYPE_LABELS: dict[str, str] = {
    "book_flicker": "Book Flicker",
    "imbalance_spike": "Imbalance Spike",
    "trade_intensity_spike": "Trade Intensity Spike",
    "northbound_flow": "Northbound Flow",
    "announcement_event": "Announcement Event",
    "dragon_tiger": "Dragon Tiger",
}

SUPPORTED_EVENT_TYPES: frozenset[str] = frozenset(EVENT_TYPE_LABELS)


class EventCandidate(BaseModel):
    symbol: str
    start_ts: int
    end_ts: int
    event_type_code: str
    score: float
    baseline_score: float | None = None
    lob_score: float | None = None
    severity: float | None = None
    baseline_status: str | None = None
    lob_status: str | None = None
    top_features: list[TopFeature] = Field(default_factory=list)
    weak_label_hit: bool | None = None
    data_quality_status: str = "ok"


def generate_event_candidates(
    windows: list[NormalizedWindow],
    baseline_model: BaselineModelService | None = None,
    lob_model: LobModelService | None = None,
) -> list[EventCandidate]:
    history_by_symbol: dict[str, list[float]] = defaultdict(list)
    raw_candidates: list[EventCandidate] = []
    model = baseline_model or BaselineModelService()
    lob_experiment_model = lob_model or LobModelService()

    for window in windows:
        feature = _compute_window_features(window)
        if feature is None:
            continue

        spread_jump = feature["spread_jump"]
        book_imbalance = feature["book_imbalance"]
        trade_intensity = feature["trade_intensity"]

        candidates_for_window: list[EventCandidate] = []

        if abs(spread_jump) >= 0.02:
            score = _normalize_score(abs(spread_jump), 0.02)
            candidates_for_window.append(
                _build_candidate(
                    window=window,
                    event_type_code="book_flicker",
                    score=score,
                    feature_name="spread_jump",
                    feature_value=spread_jump,
                )
            )

        if abs(book_imbalance) >= 0.6:
            score = _normalize_score(abs(book_imbalance), 0.6)
            candidates_for_window.append(
                _build_candidate(
                    window=window,
                    event_type_code="imbalance_spike",
                    score=score,
                    feature_name="book_imbalance",
                    feature_value=book_imbalance,
                )
            )

        history = history_by_symbol[window.symbol]
        if history:
            recent = history[-5:]
            moving_avg = sum(recent) / len(recent)
            if moving_avg > 0 and trade_intensity >= moving_avg * 2:
                score = _normalize_score(trade_intensity, moving_avg * 2)
                candidates_for_window.append(
                    _build_candidate(
                        window=window,
                        event_type_code="trade_intensity_spike",
                        score=score,
                        feature_name="trade_intensity",
                        feature_value=trade_intensity,
                    )
                )

        if not candidates_for_window:
            history.append(trade_intensity)
            continue

        lob_result = _score_lob_window(window=window, lob_model=lob_experiment_model)
        for candidate in candidates_for_window:
            _attach_baseline_result(
                candidate=candidate,
                features=feature,
                baseline_model=model,
            )
            _attach_lob_result(
                candidate=candidate,
                lob_result=lob_result,
            )

        raw_candidates.extend(candidates_for_window)
        history.append(trade_intensity)

    return _merge_candidates(raw_candidates)


def _compute_window_features(window: NormalizedWindow) -> dict[str, float] | None:
    if not window.ticks:
        return None

    valid_ticks = [tick for tick in window.ticks if not tick.is_bad_tick()]
    if not valid_ticks:
        return None

    first_tick = valid_ticks[0]
    last_tick = valid_ticks[-1]
    start_spread = first_tick.ask_px_1 - first_tick.bid_px_1
    end_spread = last_tick.ask_px_1 - last_tick.bid_px_1
    spread_jump = end_spread - start_spread

    imbalance_values: list[float] = []
    trade_vol_sum = 0.0

    for tick in valid_ticks:
        denom = tick.bid_vol_1 + tick.ask_vol_1 + 1e-6
        imbalance_values.append((tick.bid_vol_1 - tick.ask_vol_1) / denom)
        trade_vol_sum += tick.last_vol

    book_imbalance = sum(imbalance_values) / len(imbalance_values)
    window_seconds = max((window.end_ts - window.start_ts) / 1000.0, 1e-6)
    trade_intensity = trade_vol_sum / window_seconds

    return {
        "spread_jump": spread_jump,
        "book_imbalance": book_imbalance,
        "trade_intensity": trade_intensity,
    }


def _build_candidate(
    window: NormalizedWindow,
    event_type_code: str,
    score: float,
    feature_name: str,
    feature_value: float,
) -> EventCandidate:
    return EventCandidate(
        symbol=window.symbol,
        start_ts=window.start_ts,
        end_ts=window.end_ts,
        event_type_code=event_type_code,
        score=round(score, 6),
        baseline_score=None,
        severity=None,
        baseline_status=None,
        top_features=[{"name": feature_name, "value": feature_value}],
        weak_label_hit=None,
        data_quality_status=window.data_quality_status,
    )


def _attach_baseline_result(
    candidate: EventCandidate,
    features: dict[str, float],
    baseline_model: BaselineModelService,
) -> None:
    baseline_result = baseline_model.score(features)
    if baseline_result is None:
        candidate.baseline_status = "unavailable"
        candidate.baseline_score = None
        candidate.severity = None
        return

    baseline_score = round(baseline_result.score, 6)
    candidate.baseline_score = baseline_score
    candidate.severity = baseline_score
    candidate.baseline_status = "available"
    candidate.event_type_code = _resolve_event_type(
        suggested_event_type=baseline_result.suggested_event_type,
        fallback_event_type=candidate.event_type_code,
    )
    candidate.top_features = [
        {"name": item["name"], "value": float(item["value"])}
        for item in baseline_result.top_features
    ]


def _score_lob_window(
    window: NormalizedWindow,
    lob_model: LobModelService,
) -> LobScoreResult:
    try:
        raw_result = lob_model.score(window)
    except Exception:
        return LobScoreResult(
            score=None,
            status="failed",
            message="lob scoring failed",
        )

    if isinstance(raw_result, LobScoreResult):
        return raw_result

    if isinstance(raw_result, dict):
        try:
            return LobScoreResult(**raw_result)
        except Exception:
            return LobScoreResult(
                score=None,
                status="failed",
                message="lob scoring failed",
            )

    return LobScoreResult(
        score=None,
        status="failed",
        message="lob scoring failed",
    )


def _attach_lob_result(candidate: EventCandidate, lob_result: LobScoreResult) -> None:
    candidate.lob_score = (
        round(lob_result.score, 6) if lob_result.score is not None else None
    )
    candidate.lob_status = lob_result.status


def _resolve_event_type(
    suggested_event_type: str | None,
    fallback_event_type: str,
) -> str:
    if not suggested_event_type:
        return fallback_event_type

    normalized = suggested_event_type.strip()
    if normalized not in SUPPORTED_EVENT_TYPES:
        return fallback_event_type
    return normalized


def _merge_candidates(candidates: list[EventCandidate]) -> list[EventCandidate]:
    merged: dict[tuple[str, int, int, str], EventCandidate] = {}
    for candidate in candidates:
        key = (
            candidate.symbol,
            candidate.start_ts,
            candidate.end_ts,
            candidate.event_type_code,
        )
        existing = merged.get(key)
        if existing is None or _final_order_score(candidate) > _final_order_score(
            existing
        ):
            merged[key] = candidate

    return sorted(
        merged.values(),
        key=lambda item: (item.start_ts, item.symbol, item.event_type_code),
    )


def _final_order_score(candidate: EventCandidate) -> float:
    if candidate.baseline_score is not None:
        return candidate.baseline_score
    return candidate.score


def _normalize_score(value: float, threshold: float) -> float:
    if threshold <= 0:
        return 0.0
    ratio = value / threshold
    return ratio / (1.0 + ratio)
