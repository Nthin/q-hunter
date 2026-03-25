from typing import Literal

from app.db.base import SessionLocal
from app.db.models import EventInstance
from app.schemas.runtime import RuntimeContext
from app.schemas.signals import EventSignalResponse, SignalExplainFeature

PolicyHint = Literal["ALLOW", "THROTTLE", "DEFER", "BLOCK"]


class SignalService:
    def get_signal_from_event(self, event_id: int) -> EventSignalResponse | None:
        with SessionLocal() as session:
            event = session.get(EventInstance, event_id)
            if event is None:
                return None
            return build_signal_from_event_instance(event)


def build_signal_from_event_instance(event: EventInstance) -> EventSignalResponse:
    return _build_signal_response(event)


def build_signal_from_runtime_context(runtime_context: RuntimeContext) -> EventSignalResponse:
    signal = runtime_context.signal
    return EventSignalResponse(
        event_id=signal.event_id,
        symbol=runtime_context.symbol,
        event_type=runtime_context.event_type_code or signal.event_type,
        risk_score=signal.risk_score,
        algo_intensity_score=signal.algo_intensity_score,
        toxicity_score=signal.toxicity_score,
        policy_hint=signal.policy_hint,
        reasoning=signal.reasoning,
        explain_topk=list(signal.explain_topk),
    )


def _build_signal_response(event: EventInstance) -> EventSignalResponse:
    baseline_score = _clamp01(event.baseline_score)
    severity = _clamp01(
        event.severity if event.severity is not None else baseline_score
    )
    toxicity_score = _derive_toxicity_score(event=event, severity=severity)
    algo_intensity_score = baseline_score if baseline_score > 0 else severity
    risk_score = _clamp01(
        max(
            severity,
            algo_intensity_score * 0.92,
            toxicity_score * 0.88,
            0.72 if event.weak_label_hit else 0.0,
        )
    )
    policy_hint = _resolve_policy_hint(
        risk_score=risk_score,
        toxicity_score=toxicity_score,
    )

    return EventSignalResponse(
        event_id=event.id,
        symbol=event.symbol,
        event_type=event.event_type_code,
        risk_score=risk_score,
        algo_intensity_score=algo_intensity_score,
        toxicity_score=toxicity_score,
        policy_hint=policy_hint,
        reasoning=_build_reasoning(
            event_type=event.event_type_code,
            policy_hint=policy_hint,
            weak_label_hit=event.weak_label_hit,
        ),
        explain_topk=_to_explain_features(event.top_features),
    )


def _clamp01(value: float | None) -> float:
    if value is None:
        return 0.0
    return max(0.0, min(1.0, float(value)))


def _derive_toxicity_score(event: EventInstance, severity: float) -> float:
    if event.lob_score is not None:
        return _clamp01(event.lob_score)

    if event.event_type_code == "book_flicker":
        return _clamp01(severity * 0.95 + 0.08)
    if event.event_type_code == "imbalance_spike":
        return _clamp01(severity * 0.82 + 0.06)
    if event.event_type_code == "trade_intensity_spike":
        return _clamp01(severity * 0.76 + 0.04)
    return _clamp01(severity * 0.7)


def _resolve_policy_hint(
    risk_score: float,
    toxicity_score: float,
) -> PolicyHint:
    gating_score = max(risk_score, toxicity_score)
    if gating_score >= 0.85:
        return "BLOCK"
    if gating_score >= 0.65:
        return "THROTTLE"
    if gating_score >= 0.45:
        return "DEFER"
    return "ALLOW"


def _build_reasoning(
    event_type: str, policy_hint: str, weak_label_hit: bool | None
) -> str:
    suffix = "已命中弱标签规则。" if weak_label_hit else "当前主要依据实时特征强度。"
    if policy_hint == "BLOCK":
        return f"{event_type} 风险得分过高，建议先阻断并人工复核。{suffix}"
    if policy_hint == "THROTTLE":
        return f"{event_type} 显示出明显程序化足迹，建议先降频并降低参与率。{suffix}"
    if policy_hint == "DEFER":
        return f"{event_type} 处于中等风险区间，建议延后执行并持续观察。{suffix}"
    return f"{event_type} 当前处于可观察状态，可继续验证信号展示链路。{suffix}"


def _to_explain_features(
    raw_features: list[dict[str, object]] | None,
) -> list[SignalExplainFeature]:
    if not raw_features:
        return []

    explain_features: list[SignalExplainFeature] = []
    for item in raw_features[:3]:
        feature = item.get("name")
        contribution = item.get("value")
        if feature is None or contribution is None:
            continue
        if not isinstance(contribution, (int, float, str)):
            continue
        try:
            explain_features.append(
                SignalExplainFeature(
                    feature=str(feature),
                    contribution=float(contribution),
                )
            )
        except (TypeError, ValueError):
            continue
    return explain_features
