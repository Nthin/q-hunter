from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class ManualReviewActionRead(BaseModel):
    id: int
    orchestration_run_id: int
    manual_review_task_id: int
    final_decision_id: int
    action: str
    action_status: str
    comment: str | None = None
    actor_type: str
    actor_ref: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class ManualReviewTaskRead(BaseModel):
    id: int
    orchestration_run_id: int
    final_decision_id: int
    task_status: str
    required_manual_review: bool
    review_before_submit: bool
    review_scope_level: str
    review_scope_key: str
    reason: str | None = None
    summary: str | None = None
    approval_comment: str | None = None
    reviewed_by: str | None = None
    reviewed_at: datetime | None = None
    deadline_at: datetime | None = None
    audit_timeline: list[dict[str, Any]] = Field(default_factory=list)
    actions: list[ManualReviewActionRead] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class ManualReviewActionWrite(BaseModel):
    action: Literal["approve", "reject", "cancel", "comment"]
    comment: str | None = None
    actor_type: str = "user"
    actor_ref: str = "api"
    metadata: dict[str, Any] = Field(default_factory=dict)


class ExecutionControlRuleRead(BaseModel):
    id: int | None = None
    rule_type: str
    apply_scope: str
    scope_level: str
    scope_key: str
    status: str
    reason: str | None = None
    runtime_readiness: str = "ready"
    market_regime_tags: list[str] = Field(default_factory=list)
    strategy_priority: int = 100
    guard_priority: int = 100
    conflict_resolution_policy: str = "highest_priority_wins"
    created_at: datetime | None = None
    updated_at: datetime | None = None


class ManualReviewTaskListResponse(BaseModel):
    items: list[ManualReviewTaskRead] = Field(default_factory=list)
    total: int = 0
