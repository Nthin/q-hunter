from typing import Literal

from pydantic import BaseModel, Field


class SignalExplainFeature(BaseModel):
    feature: str
    contribution: float


class EventSignalResponse(BaseModel):
    event_id: int
    symbol: str
    event_type: str
    risk_score: float
    algo_intensity_score: float
    toxicity_score: float
    policy_hint: Literal["ALLOW", "THROTTLE", "DEFER", "BLOCK"]
    reasoning: str
    explain_topk: list[SignalExplainFeature] = Field(default_factory=list)
