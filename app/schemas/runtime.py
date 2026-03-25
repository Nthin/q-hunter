from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from app.schemas.signals import EventSignalResponse
from app.schemas.strategy_definition import CompiledStrategy


class RuntimeContext(BaseModel):
    orchestration_run_id: int
    event_id: int | None = None
    trigger_source_type: str
    trigger_source_id: str
    symbol: str
    event_type_code: str | None = None
    scope_level: str
    scope_key: str
    portfolio_scope_id: str | None = None
    account_scope_id: str | None = None
    runtime_readiness: str = "ready"
    market_regime_tags: list[str] = Field(default_factory=list)
    strategy_priority: int = 100
    guard_priority: int = 100
    conflict_resolution_policy: str = "highest_priority_wins"
    risk_score: float = 0.0
    algo_intensity_score: float = 0.0
    toxicity_score: float = 0.0
    policy_hint: str
    signal: EventSignalResponse
    event_snapshot: dict[str, Any] = Field(default_factory=dict)
    compiled_strategies: list[CompiledStrategy] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class GuardDecisionSchema(BaseModel):
    id: int | None = None
    orchestration_run_id: int
    strategy_run_instance_id: int | None = None
    strategy_key: str | None = None
    category: str
    role: str | None = None
    effect_mode: str | None = None
    scope_level: str
    scope_key: str
    state: str
    decision_status: str
    verdict: str
    decision_action: str
    runtime_readiness: str = "ready"
    market_regime_tags: list[str] = Field(default_factory=list)
    strategy_priority: int = 100
    guard_priority: int = 100
    conflict_resolution_policy: str = "highest_priority_wins"
    reason: str | None = None
    summary: str | None = None
    raw_actions_json: dict[str, Any] = Field(default_factory=dict)
    raw_constraints_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None


class GuardEnvelopeSchema(BaseModel):
    id: int | None = None
    orchestration_run_id: int
    effective_guard_decision_id: int | None = None
    effective_status: str
    effective_verdict: str
    effective_role: str | None = None
    effective_effect: str | None = None
    scope_level: str
    scope_key: str
    runtime_readiness: str = "ready"
    market_regime_tags: list[str] = Field(default_factory=list)
    strategy_priority: int = 100
    guard_priority: int = 100
    conflict_resolution_policy: str = "highest_priority_wins"
    reason: str | None = None
    summary: str | None = None
    winning_rules_json: list[dict[str, Any]] = Field(default_factory=list)
    aggregated_actions_json: list[dict[str, Any]] = Field(default_factory=list)
    aggregated_constraints_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None


class IncomeDecisionSchema(BaseModel):
    id: int | None = None
    orchestration_run_id: int
    strategy_run_instance_id: int | None = None
    strategy_key: str | None = None
    category: str
    role: str | None = None
    effect_mode: str | None = None
    scope_level: str
    scope_key: str
    state: str
    decision_status: str
    direction: str | None = None
    suggested_action: str
    score: float | None = None
    confidence: float | None = None
    desired_position_pct: float | None = None
    adjusted_position_pct: float | None = None
    entry_delay_minutes: int | None = None
    manual_confirm_required: bool = False
    review_before_submit: bool = False
    runtime_readiness: str = "ready"
    market_regime_tags: list[str] = Field(default_factory=list)
    strategy_priority: int = 100
    guard_priority: int = 100
    conflict_resolution_policy: str = "highest_priority_wins"
    reason: str | None = None
    summary: str | None = None
    timing_plan_json: dict[str, Any] = Field(default_factory=dict)
    invalidation_plan_json: dict[str, Any] = Field(default_factory=dict)
    applied_constraints_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None


class FinalDecisionSchema(BaseModel):
    id: int | None = None
    orchestration_run_id: int
    guard_envelope_id: int | None = None
    primary_income_decision_id: int | None = None
    scope_level: str
    scope_key: str
    runtime_readiness: str = "ready"
    market_regime_tags: list[str] = Field(default_factory=list)
    strategy_priority: int = 100
    guard_priority: int = 100
    conflict_resolution_policy: str = "highest_priority_wins"
    decision_action: str
    decision_status: str
    required_manual_review: bool = False
    review_before_submit: bool = False
    execution_mode: str = "paper"
    route_candidate: str = "paper"
    reason: str | None = None
    summary: str | None = None
    rationale: str | None = None
    approved_actions_json: list[dict[str, Any]] = Field(default_factory=list)
    rejected_actions_json: list[dict[str, Any]] = Field(default_factory=list)
    applied_constraints_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None


class OrchestrationRunRead(BaseModel):
    id: int
    event_id: int | None = None
    trigger_source_type: str
    trigger_source_id: str
    portfolio_scope_id: str | None = None
    account_scope_id: str | None = None
    symbol: str
    event_type_code: str | None = None
    scope_level: str
    scope_key: str
    run_mode: str
    run_status: str
    runtime_context_hash: str | None = None
    runtime_readiness: str = "ready"
    market_regime_tags: list[str] = Field(default_factory=list)
    strategy_priority: int = 100
    guard_priority: int = 100
    conflict_resolution_policy: str = "highest_priority_wins"
    reason: str | None = None
    summary: str | None = None
    started_at: datetime
    ended_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class OrchestrationRunListResponse(BaseModel):
    items: list[OrchestrationRunRead] = Field(default_factory=list)
    total: int = 0


class OrchestrationRunDetailResponse(BaseModel):
    run: OrchestrationRunRead
    runtime_context: RuntimeContext
    guard_decisions: list[GuardDecisionSchema] = Field(default_factory=list)
    guard_envelope: GuardEnvelopeSchema | None = None
    income_decisions: list[IncomeDecisionSchema] = Field(default_factory=list)
    final_decision: FinalDecisionSchema | None = None
    manual_review_task_id: int | None = None
