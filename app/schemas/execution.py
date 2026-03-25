from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class OrderPlanStepPayload(BaseModel):
    step_kind: Literal[
        "submit_order",
        "cancel_order",
        "replace_order",
        "wait_until",
        "force_exit_position",
        "control_action",
    ]
    step_index: int
    route_target: str
    symbol: str
    order_side: str = "NONE"
    order_type: str = "NONE"
    quantity: int = 0
    limit_price: float | None = None
    wait_until_ts: datetime | None = None
    control_action: str | None = None
    note: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class ExecutionIntentRead(BaseModel):
    id: int
    orchestration_run_id: int
    final_decision_id: int
    manual_review_task_id: int | None = None
    route_target: str
    intent_status: str
    decision_action: str
    symbol: str
    scope_level: str
    scope_key: str
    required_manual_review: bool
    risk_limits_json: dict[str, Any] = Field(default_factory=dict)
    control_flags_json: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str
    rationale: str | None = None
    submitted_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class ExecutionOrderRead(BaseModel):
    id: int
    execution_intent_id: int
    orchestration_run_id: int
    route_target: str
    order_status: str
    order_side: str
    order_type: str
    symbol: str
    requested_quantity: int
    filled_quantity: int
    limit_price: float | None = None
    step_kind: str
    step_index: int
    note: str | None = None
    raw_payload_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class ExecutionFillRead(BaseModel):
    id: int
    execution_order_id: int
    execution_intent_id: int
    orchestration_run_id: int
    symbol: str
    fill_quantity: int
    fill_price: float
    fill_side: str
    fill_ts: datetime
    raw_payload_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class ExecutionControlActionLogRead(BaseModel):
    id: int
    orchestration_run_id: int | None = None
    rule_id: int | None = None
    action: str
    action_status: str
    reason: str | None = None
    raw_payload_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class OrchestrationRunSummaryRead(BaseModel):
    id: int
    event_id: int | None = None
    trigger_source_type: str
    symbol: str
    scope_level: str
    scope_key: str
    run_mode: str
    run_status: str
    reason: str | None = None
    summary: str | None = None
    started_at: datetime
    updated_at: datetime


class FinalDecisionSummaryRead(BaseModel):
    id: int
    orchestration_run_id: int
    scope_level: str
    scope_key: str
    decision_action: str
    decision_status: str
    required_manual_review: bool
    review_before_submit: bool
    execution_mode: str
    route_candidate: str
    reason: str | None = None
    summary: str | None = None
    rationale: str | None = None
    created_at: datetime


class EventExecutionBundleResponse(BaseModel):
    orchestration_run: OrchestrationRunSummaryRead
    final_decision: FinalDecisionSummaryRead | None = None
    intent: ExecutionIntentRead | None = None
    orders: list[ExecutionOrderRead] = Field(default_factory=list)
    fills: list[ExecutionFillRead] = Field(default_factory=list)
    logs: list[ExecutionControlActionLogRead] = Field(default_factory=list)


class ExecutionAccountRead(BaseModel):
    id: int
    route_target: str
    account_key: str
    cash: float
    available_cash: float
    market_value: float
    total_equity: float
    realized_pnl: float
    unrealized_pnl: float
    raw_payload_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class ExecutionPositionRead(BaseModel):
    id: int
    route_target: str
    account_key: str
    symbol: str
    quantity: int
    sellable_quantity: int
    avg_cost: float | None = None
    mark_price: float | None = None
    market_value: float
    raw_payload_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class ExecutionControlRuleWrite(BaseModel):
    rule_type: Literal["freeze_scope", "observe_only", "mode_override", "manual_only"]
    apply_scope: str = "execution"
    scope_level: str = "symbol"
    scope_key: str
    status: str = "active"
    mode_override: Literal["paper", "simulator", "future_live"] | None = None
    reason: str | None = None
    orchestration_run_id: int | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class ExecutionControlRuleRead(BaseModel):
    id: int
    orchestration_run_id: int | None = None
    rule_type: str
    apply_scope: str
    scope_level: str
    scope_key: str
    status: str
    mode_override: str | None = None
    reason: str | None = None
    raw_payload_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class ExecutionIntentListResponse(BaseModel):
    items: list[ExecutionIntentRead] = Field(default_factory=list)
    total: int = 0


class ExecutionOrderListResponse(BaseModel):
    items: list[ExecutionOrderRead] = Field(default_factory=list)
    total: int = 0


class ExecutionControlRuleListResponse(BaseModel):
    items: list[ExecutionControlRuleRead] = Field(default_factory=list)
    total: int = 0
