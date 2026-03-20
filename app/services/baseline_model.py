from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, TypedDict

BASELINE_ARTIFACT_ENV = "BASELINE_ARTIFACT_PATH"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASELINE_ARTIFACT_PATH = PROJECT_ROOT / "artifacts" / "baseline_artifact.json"


class EventTypeRule(TypedDict):
    event_type: str
    min_score: float


class TopFeature(TypedDict):
    name: str
    value: float


@dataclass(frozen=True)
class BaselineArtifact:
    feature_weights: dict[str, float]
    score_bias: float
    event_type_rules: list[EventTypeRule]


@dataclass(slots=True)
class BaselineScoreResult:
    score: float
    suggested_event_type: str | None
    top_features: list[TopFeature]


_DEFAULT_FEATURE_WEIGHTS: dict[str, float] = {
    "spread_jump": 8.0,
    "book_imbalance": 1.2,
    "trade_intensity": 0.01,
}
_DEFAULT_SCORE_BIAS = -1.0
_DEFAULT_EVENT_TYPE_RULES: list[EventTypeRule] = [
    {"event_type": "trade_intensity_spike", "min_score": 0.8},
    {"event_type": "imbalance_spike", "min_score": 0.65},
    {"event_type": "book_flicker", "min_score": 0.5},
]


def load_artifact(artifact_path: str | Path | None = None) -> BaselineArtifact:
    resolved_path = _resolve_artifact_path(artifact_path)
    return _load_artifact_from_path(resolved_path)


class BaselineModelService:
    def __init__(self, artifact_path: str | Path | None = None) -> None:
        self._artifact_path = _resolve_artifact_path(artifact_path)
        self._artifact = _load_artifact_from_path(self._artifact_path)

    def reload(self) -> BaselineArtifact:
        self._artifact = _load_artifact_from_path(self._artifact_path)
        return self._artifact

    def score(self, features: Mapping[str, float]) -> BaselineScoreResult | None:
        linear_score = self._artifact.score_bias
        contributions: list[tuple[str, float]] = []

        for feature_name, raw_value in features.items():
            feature_value = _to_float(raw_value)
            if feature_value is None:
                continue

            weight = self._artifact.feature_weights.get(feature_name, 0.0)
            contribution = feature_value * weight
            if not math.isfinite(contribution):
                continue

            linear_score += contribution
            contributions.append((feature_name, contribution))

        if not math.isfinite(linear_score):
            return None

        score = _sigmoid(linear_score)
        if not math.isfinite(score):
            return None

        top_features: list[TopFeature] = [
            {"name": name, "value": value}
            for name, value in sorted(
                contributions, key=lambda item: abs(item[1]), reverse=True
            )[:3]
        ]

        return BaselineScoreResult(
            score=score,
            suggested_event_type=self._match_event_type(score),
            top_features=top_features,
        )

    def _match_event_type(self, score: float) -> str | None:
        for rule in self._artifact.event_type_rules:
            if score >= rule["min_score"]:
                return rule["event_type"]
        return None


def _load_artifact_from_path(artifact_path: Path) -> BaselineArtifact:
    if artifact_path.is_file():
        try:
            with artifact_path.open("r", encoding="utf-8") as f:
                payload = json.load(f)
            return _parse_artifact(payload)
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            return _default_artifact()
    return _default_artifact()


def _resolve_artifact_path(artifact_path: str | Path | None) -> Path:
    if artifact_path is not None:
        return Path(artifact_path).expanduser()

    env_path = os.getenv(BASELINE_ARTIFACT_ENV)
    if env_path:
        return Path(env_path).expanduser()

    return DEFAULT_BASELINE_ARTIFACT_PATH


def _default_artifact() -> BaselineArtifact:
    return BaselineArtifact(
        feature_weights=dict(_DEFAULT_FEATURE_WEIGHTS),
        score_bias=_DEFAULT_SCORE_BIAS,
        event_type_rules=_clone_default_event_type_rules(),
    )


def _parse_artifact(payload: Any) -> BaselineArtifact:
    if not isinstance(payload, dict):
        return _default_artifact()

    feature_weights = _parse_feature_weights(payload.get("feature_weights"))
    score_bias = _to_float(payload.get("score_bias"))
    event_type_rules = _parse_event_type_rules(payload.get("event_type_rules"))

    return BaselineArtifact(
        feature_weights=feature_weights,
        score_bias=score_bias if score_bias is not None else _DEFAULT_SCORE_BIAS,
        event_type_rules=event_type_rules,
    )


def _parse_feature_weights(raw_weights: Any) -> dict[str, float]:
    if not isinstance(raw_weights, dict):
        return dict(_DEFAULT_FEATURE_WEIGHTS)

    parsed: dict[str, float] = {}
    for name, value in raw_weights.items():
        if not isinstance(name, str) or not name.strip():
            continue
        numeric_value = _to_float(value)
        if numeric_value is None:
            continue
        parsed[name.strip()] = numeric_value

    if not parsed:
        return dict(_DEFAULT_FEATURE_WEIGHTS)
    return parsed


def _parse_event_type_rules(raw_rules: Any) -> list[EventTypeRule]:
    if not isinstance(raw_rules, list):
        return _clone_default_event_type_rules()

    parsed: list[EventTypeRule] = []
    for raw_rule in raw_rules:
        if not isinstance(raw_rule, dict):
            continue

        event_type = raw_rule.get("event_type")
        min_score = _to_float(raw_rule.get("min_score"))
        if (
            not isinstance(event_type, str)
            or not event_type.strip()
            or min_score is None
        ):
            continue

        parsed.append(
            {
                "event_type": event_type.strip(),
                "min_score": min_score,
            }
        )

    if not parsed:
        return _clone_default_event_type_rules()
    return parsed


def _clone_default_event_type_rules() -> list[EventTypeRule]:
    return [
        {
            "event_type": rule["event_type"],
            "min_score": rule["min_score"],
        }
        for rule in _DEFAULT_EVENT_TYPE_RULES
    ]


def _to_float(raw_value: Any) -> float | None:
    try:
        value = float(raw_value)
    except (TypeError, ValueError):
        return None

    if not math.isfinite(value):
        return None
    return value


def _sigmoid(value: float) -> float:
    if value >= 0:
        exp_value = math.exp(-value)
        return 1.0 / (1.0 + exp_value)

    exp_value = math.exp(value)
    return exp_value / (1.0 + exp_value)
