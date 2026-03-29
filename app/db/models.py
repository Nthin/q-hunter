from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


# Platform constants
STRATEGY_CATEGORY_INCOME = "income"
STRATEGY_CATEGORY_AVOID = "avoid"

AVOID_ROLE_HARD_BLOCKER = "hard_blocker"
AVOID_ROLE_SOFT_GUARD = "soft_guard"
AVOID_ROLE_GLOBAL_DEFENSE = "global_defense"

EXECUTION_ROUTE_PAPER = "paper"
EXECUTION_ROUTE_SIMULATOR = "simulator"
EXECUTION_ROUTE_FUTURE_LIVE = "future_live"

TRADING_MODE_MANUAL = "manual"
TRADING_MODE_AUTO = "auto"
TRADING_MODE_PAPER = "paper"
TRADING_MODES = (
    TRADING_MODE_MANUAL,
    TRADING_MODE_AUTO,
    TRADING_MODE_PAPER,
)

CANONICAL_ORDER_STATUS_PENDING_NEW = "pending_new"
CANONICAL_ORDER_STATUS_SUBMITTED = "submitted"
CANONICAL_ORDER_STATUS_PARTIALLY_FILLED = "partially_filled"
CANONICAL_ORDER_STATUS_FILLED = "filled"
CANONICAL_ORDER_STATUS_PENDING_CANCEL = "pending_cancel"
CANONICAL_ORDER_STATUS_CANCELLED = "cancelled"
CANONICAL_ORDER_STATUS_REJECTED = "rejected"
CANONICAL_ORDER_STATUS_EXPIRED = "expired"
CANONICAL_ORDER_STATUS_PENDING_TRIGGER = "pending_trigger"
CANONICAL_ORDER_STATUS_TRIGGERED = "triggered"

STRATEGY_PLATFORM_CATEGORIES = (
    STRATEGY_CATEGORY_INCOME,
    STRATEGY_CATEGORY_AVOID,
)
STRATEGY_PLATFORM_AVOID_ROLES = (
    AVOID_ROLE_HARD_BLOCKER,
    AVOID_ROLE_SOFT_GUARD,
    AVOID_ROLE_GLOBAL_DEFENSE,
)
STRATEGY_PLATFORM_EXECUTION_ROUTES = (
    EXECUTION_ROUTE_PAPER,
    EXECUTION_ROUTE_SIMULATOR,
    EXECUTION_ROUTE_FUTURE_LIVE,
)
STRATEGY_PLATFORM_CANONICAL_ORDER_STATUSES = (
    CANONICAL_ORDER_STATUS_PENDING_NEW,
    CANONICAL_ORDER_STATUS_SUBMITTED,
    CANONICAL_ORDER_STATUS_PARTIALLY_FILLED,
    CANONICAL_ORDER_STATUS_FILLED,
    CANONICAL_ORDER_STATUS_PENDING_CANCEL,
    CANONICAL_ORDER_STATUS_CANCELLED,
    CANONICAL_ORDER_STATUS_REJECTED,
    CANONICAL_ORDER_STATUS_EXPIRED,
    CANONICAL_ORDER_STATUS_PENDING_TRIGGER,
    CANONICAL_ORDER_STATUS_TRIGGERED,
)

STRATEGY_SCOPE_SYMBOL = "symbol"
STRATEGY_SCOPE_STRATEGY_INSTANCE = "strategy_instance"
STRATEGY_SCOPE_STRATEGY_FAMILY = "strategy_family"
STRATEGY_SCOPE_ACCOUNT = "account"
STRATEGY_SCOPE_PORTFOLIO = "portfolio"
STRATEGY_SCOPE_GLOBAL = "global"
STRATEGY_SCOPE_GLOBAL_KEY = "__global__"

STRATEGY_RUNTIME_READINESS_READY = "ready"
STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS = "highest_priority_wins"

STRATEGY_PLATFORM_SCOPE_LEVELS = (
    STRATEGY_SCOPE_SYMBOL,
    STRATEGY_SCOPE_STRATEGY_INSTANCE,
    STRATEGY_SCOPE_STRATEGY_FAMILY,
    STRATEGY_SCOPE_ACCOUNT,
    STRATEGY_SCOPE_PORTFOLIO,
    STRATEGY_SCOPE_GLOBAL,
)

ORCHESTRATION_RUN_STATUS_PENDING = "pending"
ORCHESTRATION_RUN_STATUS_DECIDED = "decided"
ORCHESTRATION_RUN_STATUS_AWAITING_MANUAL_REVIEW = "awaiting_manual_review"
ORCHESTRATION_RUN_STATUS_FAILED = "failed"
ORCHESTRATION_RUN_STATUS_LEGACY_FALLBACK = "legacy_fallback"

STRATEGY_RUN_STATE_DRAFT = "draft"

GUARD_STATE_MONITORING = "monitoring"
GUARD_STATE_TRIGGERED = "triggered"
GUARD_STATE_ENFORCING = "enforcing"
GUARD_STATE_COOLING_DOWN = "cooling_down"
GUARD_STATE_RELEASED = "released"
GUARD_STATE_ARCHIVED = "archived"

INCOME_STATE_ARMED = "armed"
INCOME_STATE_CONFIRMED = "confirmed"
INCOME_STATE_PENDING_ENTRY = "pending_entry"
INCOME_STATE_ENTERED = "entered"
INCOME_STATE_SCALING = "scaling"
INCOME_STATE_REDUCING = "reducing"
INCOME_STATE_EXITING = "exiting"
INCOME_STATE_EXITED = "exited"
INCOME_STATE_INVALIDATED = "invalidated"
INCOME_STATE_BLOCKED = "blocked"

FINAL_DECISION_STATUS_APPROVED = "approved"
FINAL_DECISION_STATUS_BLOCKED = "blocked"
FINAL_DECISION_STATUS_AWAITING_MANUAL_REVIEW = "awaiting_manual_review"
FINAL_DECISION_STATUS_REJECTED = "rejected"

MANUAL_REVIEW_TASK_STATUS_PENDING = "pending"
MANUAL_REVIEW_TASK_STATUS_APPROVED = "approved"
MANUAL_REVIEW_TASK_STATUS_REJECTED = "rejected"
MANUAL_REVIEW_TASK_STATUS_EXPIRED = "expired"
MANUAL_REVIEW_TASK_STATUS_CANCELLED = "cancelled"

MANUAL_REVIEW_ACTION_APPROVE = "approve"
MANUAL_REVIEW_ACTION_REJECT = "reject"
MANUAL_REVIEW_ACTION_CANCEL = "cancel"
MANUAL_REVIEW_ACTION_EXPIRE = "expire"
MANUAL_REVIEW_ACTION_COMMENT = "comment"

EXECUTION_INTENT_STATUS_PENDING = "pending"
EXECUTION_INTENT_STATUS_BLOCKED = "blocked"
EXECUTION_INTENT_STATUS_PLANNED = "planned"
EXECUTION_INTENT_STATUS_EXECUTED = "executed"
EXECUTION_INTENT_STATUS_ROUTE_PENDING = "route_pending"

EXECUTION_CONTROL_RULE_STATUS_ACTIVE = "active"
EXECUTION_CONTROL_RULE_STATUS_INACTIVE = "inactive"

EXECUTION_CONTROL_RULE_TYPE_FREEZE_SCOPE = "freeze_scope"
EXECUTION_CONTROL_RULE_TYPE_OBSERVE_ONLY = "observe_only"
EXECUTION_CONTROL_RULE_TYPE_MODE_OVERRIDE = "mode_override"
EXECUTION_CONTROL_RULE_TYPE_MANUAL_ONLY = "manual_only"

STRATEGY_RUNTIME_RUN_STATUSES = (
    ORCHESTRATION_RUN_STATUS_PENDING,
    ORCHESTRATION_RUN_STATUS_DECIDED,
    ORCHESTRATION_RUN_STATUS_AWAITING_MANUAL_REVIEW,
    ORCHESTRATION_RUN_STATUS_FAILED,
    ORCHESTRATION_RUN_STATUS_LEGACY_FALLBACK,
)

STRATEGY_RUNTIME_GUARD_STATES = (
    STRATEGY_RUN_STATE_DRAFT,
    GUARD_STATE_MONITORING,
    GUARD_STATE_TRIGGERED,
    GUARD_STATE_ENFORCING,
    GUARD_STATE_COOLING_DOWN,
    GUARD_STATE_RELEASED,
    GUARD_STATE_ARCHIVED,
)

STRATEGY_RUNTIME_INCOME_STATES = (
    STRATEGY_RUN_STATE_DRAFT,
    INCOME_STATE_ARMED,
    INCOME_STATE_CONFIRMED,
    INCOME_STATE_PENDING_ENTRY,
    INCOME_STATE_ENTERED,
    INCOME_STATE_SCALING,
    INCOME_STATE_REDUCING,
    INCOME_STATE_EXITING,
    INCOME_STATE_EXITED,
    INCOME_STATE_INVALIDATED,
    INCOME_STATE_BLOCKED,
)

STRATEGY_RUNTIME_FINAL_DECISION_STATUSES = (
    FINAL_DECISION_STATUS_APPROVED,
    FINAL_DECISION_STATUS_BLOCKED,
    FINAL_DECISION_STATUS_AWAITING_MANUAL_REVIEW,
    FINAL_DECISION_STATUS_REJECTED,
)

STRATEGY_RUNTIME_MANUAL_REVIEW_TASK_STATUSES = (
    MANUAL_REVIEW_TASK_STATUS_PENDING,
    MANUAL_REVIEW_TASK_STATUS_APPROVED,
    MANUAL_REVIEW_TASK_STATUS_REJECTED,
    MANUAL_REVIEW_TASK_STATUS_EXPIRED,
    MANUAL_REVIEW_TASK_STATUS_CANCELLED,
)


# Source layer


class EventType(Base):
    __tablename__ = "event_types"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    label: Mapped[str] = mapped_column(String(128), nullable=False)


class EventInstance(Base):
    __tablename__ = "event_instances"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("event_types.code"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    sector: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    start_ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    end_ts: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    severity: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    baseline_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    lob_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    baseline_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lob_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    top_features: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON, nullable=True
    )
    weak_label_hit: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    data_quality_status: Mapped[str | None] = mapped_column(String(64), nullable=True)


# Strategy definition layer


class StrategySpec(Base):
    __tablename__ = "strategy_specs"
    __table_args__ = (
        Index(
            "ix_strategy_specs_event_policy_enabled",
            "event_type_code",
            "policy_hint",
            "enabled",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        unique=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    avoid_role: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    event_type_code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    policy_hint: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    strategy_family: Mapped[str] = mapped_column(String(128), nullable=False)
    strategy_template: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(String(512), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    is_builtin: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        index=True,
    )
    runtime_readiness: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=STRATEGY_RUNTIME_READINESS_READY,
        index=True,
    )
    market_regime_tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    preferred_environment: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    forbidden_environment: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    trading_constraints: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    allowed_order_types: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    entry_style_constraints: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    symbol_trading_restrictions: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    execution_mode_override: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    strategy_priority: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=100,
        index=True,
    )
    guard_priority: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=100,
        index=True,
    )
    conflict_resolution_policy: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default=STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS,
    )
    core_factor: Mapped[str | None] = mapped_column(
        String(256), nullable=True, doc="核心因子名称，如 CancelRate, OrderFlowToxicity"
    )
    expected_return_bps: Mapped[float | None] = mapped_column(
        Float, nullable=True, default=None, doc="预期边际收益（bp）"
    )
    dismissed_suggestions: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class StrategyVersion(Base):
    __tablename__ = "strategy_versions"
    __table_args__ = (
        UniqueConstraint("spec_id", "version_no"),
        UniqueConstraint("spec_id", "version_code"),
        Index(
            "ix_strategy_versions_spec_enabled_active",
            "spec_id",
            "enabled",
            "is_active",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    spec_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("strategy_specs.id"),
        nullable=False,
        index=True,
    )
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    version_code: Mapped[str] = mapped_column(String(64), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        index=True,
    )
    runtime_readiness: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=STRATEGY_RUNTIME_READINESS_READY,
        index=True,
    )
    compiler_payload: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    market_regime_tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    preferred_environment: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    forbidden_environment: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    trading_constraints: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    allowed_order_types: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    entry_style_constraints: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    symbol_trading_restrictions: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    execution_mode_override: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    strategy_priority: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=100,
    )
    guard_priority: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=100,
    )
    conflict_resolution_policy: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default=STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class StrategyParameterSet(Base):
    __tablename__ = "strategy_parameter_sets"
    __table_args__ = (
        UniqueConstraint(
            "strategy_version_id",
            "scope_level",
            "scope_key",
            "param_key",
        ),
        Index(
            "ix_strategy_parameter_sets_version_scope_priority",
            "strategy_version_id",
            "scope_level",
            "scope_key",
            "priority",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_version_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("strategy_versions.id"),
        nullable=False,
        index=True,
    )
    scope_level: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    param_key: Mapped[str] = mapped_column(String(128), nullable=False)
    param_value: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    runtime_readiness: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=STRATEGY_RUNTIME_READINESS_READY,
        index=True,
    )
    market_regime_tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    preferred_environment: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    forbidden_environment: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100, index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class StrategyDataRequirement(Base):
    __tablename__ = "strategy_data_requirements"
    __table_args__ = (
        UniqueConstraint(
            "strategy_version_id",
            "requirement_key",
            "scope_level",
            "scope_key",
        ),
        Index(
            "ix_strategy_data_requirements_version_scope",
            "strategy_version_id",
            "scope_level",
            "scope_key",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_version_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("strategy_versions.id"),
        nullable=False,
        index=True,
    )
    requirement_key: Mapped[str] = mapped_column(String(128), nullable=False)
    scope_level: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    requirement_spec: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    runtime_readiness: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=STRATEGY_RUNTIME_READINESS_READY,
        index=True,
    )
    market_regime_tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    preferred_environment: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    forbidden_environment: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class StrategyExtensionBinding(Base):
    __tablename__ = "strategy_extension_bindings"
    __table_args__ = (
        UniqueConstraint(
            "strategy_version_id",
            "extension_point",
            "scope_level",
            "scope_key",
        ),
        Index(
            "ix_strategy_extension_bindings_version_scope",
            "strategy_version_id",
            "scope_level",
            "scope_key",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_version_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("strategy_versions.id"),
        nullable=False,
        index=True,
    )
    extension_point: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    extension_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    scope_level: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    binding_config: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    runtime_readiness: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=STRATEGY_RUNTIME_READINESS_READY,
        index=True,
    )
    market_regime_tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    preferred_environment: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    forbidden_environment: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    strategy_priority: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=100,
        index=True,
    )
    guard_priority: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=100,
        index=True,
    )
    conflict_resolution_policy: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default=STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS,
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


# Runtime layer


class OrchestrationRun(Base):
    __tablename__ = "orchestration_runs"
    __table_args__ = (
        Index("ix_orchestration_runs_run_status_started", "run_status", "started_at"),
        Index(
            "ix_orchestration_runs_trigger_scope",
            "trigger_source_type",
            "trigger_source_id",
            "account_scope_id",
            "symbol",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("event_instances.id"),
        nullable=True,
        index=True,
    )
    trigger_source_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    trigger_source_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    portfolio_scope_id: Mapped[str | None] = mapped_column(
        String(128),
        nullable=True,
        index=True,
    )
    account_scope_id: Mapped[str | None] = mapped_column(
        String(128),
        nullable=True,
        index=True,
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    event_type_code: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    scope_level: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    run_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="runtime")
    run_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=ORCHESTRATION_RUN_STATUS_PENDING,
        index=True,
    )
    runtime_context_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    runtime_readiness: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=STRATEGY_RUNTIME_READINESS_READY,
        index=True,
    )
    market_regime_tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    strategy_priority: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=100,
        index=True,
    )
    guard_priority: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=100,
        index=True,
    )
    conflict_resolution_policy: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default=STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS,
    )
    reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    summary: Mapped[str | None] = mapped_column(String(512), nullable=True)
    runtime_context_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    raw_payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        index=True,
    )
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class StrategyRunInstance(Base):
    __tablename__ = "strategy_run_instances"
    __table_args__ = (
        Index(
            "ix_strategy_run_instances_run_category_state",
            "orchestration_run_id",
            "category",
            "state",
        ),
        Index("ix_strategy_run_instances_scope", "scope_level", "scope_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    orchestration_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("orchestration_runs.id"),
        nullable=False,
        index=True,
    )
    strategy_spec_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("strategy_specs.id"),
        nullable=True,
        index=True,
    )
    strategy_version_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("strategy_versions.id"),
        nullable=True,
        index=True,
    )
    event_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("event_instances.id"),
        nullable=True,
        index=True,
    )
    category: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    role: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    effect_mode: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    scope_level: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    runtime_readiness: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=STRATEGY_RUNTIME_READINESS_READY,
        index=True,
    )
    market_regime_tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    strategy_priority: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=100,
        index=True,
    )
    guard_priority: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=100,
        index=True,
    )
    conflict_resolution_policy: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default=STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS,
    )
    state: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=STRATEGY_RUN_STATE_DRAFT,
        index=True,
    )
    decision_status: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    summary: Mapped[str | None] = mapped_column(String(512), nullable=True)
    raw_payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class GuardDecision(Base):
    __tablename__ = "guard_decisions"
    __table_args__ = (
        Index("ix_guard_decisions_run_state", "orchestration_run_id", "state"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    orchestration_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("orchestration_runs.id"),
        nullable=False,
        index=True,
    )
    strategy_run_instance_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("strategy_run_instances.id"),
        nullable=True,
        index=True,
    )
    category: Mapped[str] = mapped_column(String(32), nullable=False, default=STRATEGY_CATEGORY_AVOID)
    role: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    effect_mode: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    scope_level: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    state: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    decision_status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    verdict: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    decision_action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    runtime_readiness: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=STRATEGY_RUNTIME_READINESS_READY,
        index=True,
    )
    market_regime_tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    strategy_priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    guard_priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    conflict_resolution_policy: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default=STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS,
    )
    reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    summary: Mapped[str | None] = mapped_column(String(512), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    raw_actions_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    raw_constraints_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    raw_payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class GuardEnvelope(Base):
    __tablename__ = "guard_envelopes"
    __table_args__ = (
        Index("ix_guard_envelopes_run_created", "orchestration_run_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    orchestration_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("orchestration_runs.id"),
        nullable=False,
        index=True,
    )
    effective_guard_decision_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("guard_decisions.id"),
        nullable=True,
        index=True,
    )
    effective_status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    effective_verdict: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    effective_role: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    effective_effect: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    scope_level: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    runtime_readiness: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=STRATEGY_RUNTIME_READINESS_READY,
        index=True,
    )
    market_regime_tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    strategy_priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    guard_priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    conflict_resolution_policy: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default=STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS,
    )
    reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    summary: Mapped[str | None] = mapped_column(String(512), nullable=True)
    winning_rules_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    aggregated_actions_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    aggregated_constraints_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    raw_payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class IncomeDecision(Base):
    __tablename__ = "income_decisions"
    __table_args__ = (
        Index("ix_income_decisions_run_state", "orchestration_run_id", "state"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    orchestration_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("orchestration_runs.id"),
        nullable=False,
        index=True,
    )
    strategy_run_instance_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("strategy_run_instances.id"),
        nullable=True,
        index=True,
    )
    category: Mapped[str] = mapped_column(String(32), nullable=False, default=STRATEGY_CATEGORY_INCOME)
    role: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    effect_mode: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    scope_level: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    state: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    decision_status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    direction: Mapped[str | None] = mapped_column(String(32), nullable=True)
    suggested_action: Mapped[str] = mapped_column(String(128), nullable=False)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    desired_position_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    adjusted_position_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    entry_delay_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    manual_confirm_required: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
    )
    review_before_submit: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
    )
    runtime_readiness: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=STRATEGY_RUNTIME_READINESS_READY,
        index=True,
    )
    market_regime_tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    strategy_priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    guard_priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    conflict_resolution_policy: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default=STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS,
    )
    reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    summary: Mapped[str | None] = mapped_column(String(512), nullable=True)
    timing_plan_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    invalidation_plan_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    applied_constraints_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    raw_payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class FinalDecision(Base):
    __tablename__ = "final_decisions"
    __table_args__ = (
        Index("ix_final_decisions_run_status", "orchestration_run_id", "decision_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    orchestration_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("orchestration_runs.id"),
        nullable=False,
        index=True,
    )
    guard_envelope_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("guard_envelopes.id"),
        nullable=True,
        index=True,
    )
    primary_income_decision_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("income_decisions.id"),
        nullable=True,
        index=True,
    )
    scope_level: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    runtime_readiness: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=STRATEGY_RUNTIME_READINESS_READY,
        index=True,
    )
    market_regime_tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    strategy_priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    guard_priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    conflict_resolution_policy: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default=STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS,
    )
    decision_action: Mapped[str] = mapped_column(String(128), nullable=False)
    decision_status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    required_manual_review: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
    )
    review_before_submit: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
    )
    execution_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="paper")
    route_candidate: Mapped[str] = mapped_column(String(32), nullable=False, default="paper")
    reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    summary: Mapped[str | None] = mapped_column(String(512), nullable=True)
    rationale: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    approved_actions_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    rejected_actions_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    applied_constraints_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    raw_payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class StrategyStateTransition(Base):
    __tablename__ = "strategy_state_transitions"
    __table_args__ = (
        Index(
            "ix_strategy_state_transitions_run_instance_created",
            "orchestration_run_id",
            "strategy_run_instance_id",
            "created_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    orchestration_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("orchestration_runs.id"),
        nullable=False,
        index=True,
    )
    strategy_run_instance_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("strategy_run_instances.id"),
        nullable=False,
        index=True,
    )
    category: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    from_state: Mapped[str] = mapped_column(String(32), nullable=False)
    to_state: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    transition_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class ManualReviewTask(Base):
    __tablename__ = "manual_review_tasks"
    __table_args__ = (
        UniqueConstraint("final_decision_id"),
        Index("ix_manual_review_tasks_status_created", "task_status", "created_at"),
        Index(
            "ix_manual_review_tasks_run_final_decision",
            "orchestration_run_id",
            "final_decision_id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    orchestration_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("orchestration_runs.id"),
        nullable=False,
        index=True,
    )
    final_decision_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("final_decisions.id"),
        nullable=False,
        index=True,
    )
    task_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=MANUAL_REVIEW_TASK_STATUS_PENDING,
        index=True,
    )
    required_manual_review: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
    )
    review_before_submit: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
    )
    review_scope_level: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    review_scope_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    summary: Mapped[str | None] = mapped_column(String(512), nullable=True)
    approval_comment: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    audit_timeline_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    raw_payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class ManualReviewTaskAction(Base):
    __tablename__ = "manual_review_task_actions"
    __table_args__ = (
        Index(
            "ix_manual_review_task_actions_task_created",
            "manual_review_task_id",
            "created_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    orchestration_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("orchestration_runs.id"),
        nullable=False,
        index=True,
    )
    manual_review_task_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("manual_review_tasks.id"),
        nullable=False,
        index=True,
    )
    final_decision_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("final_decisions.id"),
        nullable=False,
        index=True,
    )
    action: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    action_status: Mapped[str] = mapped_column(String(32), nullable=False, default="applied")
    comment: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    actor_type: Mapped[str] = mapped_column(String(32), nullable=False, default="user")
    actor_ref: Mapped[str] = mapped_column(String(128), nullable=False, default="unknown")
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    raw_payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


# Projection layer
# 当前先保留 paper trading 兼容投影模型，后续任务再补 strategy/execution projection 模型。
class PaperTrade(Base):
    __tablename__ = "paper_trades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("event_instances.id"),
        nullable=False,
        unique=True,
        index=True,
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    operation_profile: Mapped[str | None] = mapped_column(
        String(128), nullable=True, index=True
    )
    strategy_family: Mapped[str | None] = mapped_column(String(128), nullable=True)
    strategy_template: Mapped[str | None] = mapped_column(String(128), nullable=True)
    strategy_name: Mapped[str] = mapped_column(String(128), nullable=False)
    strategy_action: Mapped[str] = mapped_column(String(128), nullable=False)
    policy_hint: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    trade_status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    target_position_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    entry_delay_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    planned_holding_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    expected_edge_bps: Mapped[float | None] = mapped_column(Float, nullable=True)
    strategy_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    strategy_rationale: Mapped[str | None] = mapped_column(String(512), nullable=True)
    entry_ts: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    exit_ts: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    entry_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    gross_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    gross_return_bps: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_return_bps: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_drawdown_bps: Mapped[float | None] = mapped_column(Float, nullable=True)
    data_source: Mapped[str] = mapped_column(String(32), nullable=False, default="paper")
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)


class PaperTradeReplayPoint(Base):
    __tablename__ = "paper_trade_replay_points"
    __table_args__ = (UniqueConstraint("event_id", "seq_no"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("event_instances.id"),
        nullable=False,
        index=True,
    )
    seq_no: Mapped[int] = mapped_column(Integer, nullable=False)
    phase: Mapped[str] = mapped_column(String(32), nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reference_price: Mapped[float] = mapped_column(Float, nullable=False)
    low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    liquidity_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)


class PaperPortfolioSnapshot(Base):
    __tablename__ = "paper_portfolio_snapshots"
    __table_args__ = (
        UniqueConstraint("timeline_seq"),
        Index(
            "ix_paper_portfolio_snapshots_asof_timeline_seq",
            "asof_ts",
            "timeline_seq",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("event_instances.id"),
        nullable=False,
        unique=True,
        index=True,
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    account_action: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    asof_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    timeline_seq: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    executed_quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cash_before: Mapped[float] = mapped_column(Float, nullable=False)
    cash_after: Mapped[float] = mapped_column(Float, nullable=False)
    position_qty_before: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    position_qty_after: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sellable_qty_after: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    avg_cost_after: Mapped[float | None] = mapped_column(Float, nullable=True)
    mark_price_after: Mapped[float | None] = mapped_column(Float, nullable=True)
    position_market_value_after: Mapped[float] = mapped_column(Float, nullable=False)
    total_equity_after: Mapped[float] = mapped_column(Float, nullable=False)
    realized_pnl_delta: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    realized_pnl_after: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    unrealized_pnl_after: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    position_weight_after: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    open_position_count_after: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)


# Execution layer


class ExecutionIntent(Base):
    __tablename__ = "execution_intents"
    __table_args__ = (
        UniqueConstraint("idempotency_key"),
        Index(
            "ix_execution_intents_orchestration_status",
            "orchestration_run_id",
            "intent_status",
        ),
        Index(
            "ix_execution_intents_route_submitted",
            "route_target",
            "submitted_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    orchestration_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("orchestration_runs.id"),
        nullable=False,
        index=True,
    )
    final_decision_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("final_decisions.id"),
        nullable=False,
        index=True,
    )
    manual_review_task_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("manual_review_tasks.id"),
        nullable=True,
        index=True,
    )
    route_target: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    intent_status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    decision_action: Mapped[str] = mapped_column(String(128), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    scope_level: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    required_manual_review: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
    )
    risk_limits_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    control_flags_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    rationale: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class ExecutionOrder(Base):
    __tablename__ = "execution_orders"
    __table_args__ = (
        Index(
            "ix_execution_orders_intent_status",
            "execution_intent_id",
            "order_status",
        ),
        Index("ix_execution_orders_orchestration_symbol", "orchestration_run_id", "symbol"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    execution_intent_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("execution_intents.id"),
        nullable=False,
        index=True,
    )
    orchestration_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("orchestration_runs.id"),
        nullable=False,
        index=True,
    )
    route_target: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    order_status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    order_side: Mapped[str] = mapped_column(String(16), nullable=False)
    order_type: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    requested_quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    filled_quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    limit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    step_kind: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    step_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    note: Mapped[str | None] = mapped_column(String(512), nullable=True)
    raw_payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class ExecutionFill(Base):
    __tablename__ = "execution_fills"
    __table_args__ = (
        Index("ix_execution_fills_order_fill_ts", "execution_order_id", "fill_ts"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    execution_order_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("execution_orders.id"),
        nullable=False,
        index=True,
    )
    execution_intent_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("execution_intents.id"),
        nullable=False,
        index=True,
    )
    orchestration_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("orchestration_runs.id"),
        nullable=False,
        index=True,
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    fill_quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    fill_price: Mapped[float] = mapped_column(Float, nullable=False)
    fill_side: Mapped[str] = mapped_column(String(16), nullable=False)
    fill_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    raw_payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class ExecutionAccount(Base):
    __tablename__ = "execution_accounts"
    __table_args__ = (
        UniqueConstraint("route_target", "account_key"),
        Index("ix_execution_accounts_route_updated", "route_target", "updated_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    route_target: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    account_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    cash: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    available_cash: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    market_value: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    total_equity: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    realized_pnl: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    unrealized_pnl: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    raw_payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class ExecutionPosition(Base):
    __tablename__ = "execution_positions"
    __table_args__ = (
        UniqueConstraint("route_target", "account_key", "symbol"),
        Index("ix_execution_positions_symbol_updated", "symbol", "updated_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    route_target: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    account_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sellable_quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    avg_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    mark_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    market_value: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    raw_payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class ExecutionControlRule(Base):
    __tablename__ = "execution_control_rules"
    __table_args__ = (
        Index(
            "ix_execution_control_rules_scope_type_status",
            "scope_level",
            "scope_key",
            "rule_type",
            "status",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    orchestration_run_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("orchestration_runs.id"),
        nullable=True,
        index=True,
    )
    rule_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    apply_scope: Mapped[str] = mapped_column(String(32), nullable=False, default="execution")
    scope_level: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=EXECUTION_CONTROL_RULE_STATUS_ACTIVE,
        index=True,
    )
    mode_override: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    raw_payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class ExecutionControlActionLog(Base):
    __tablename__ = "execution_control_action_logs"
    __table_args__ = (
        Index("ix_execution_control_action_logs_rule_created", "rule_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    orchestration_run_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("orchestration_runs.id"),
        nullable=True,
        index=True,
    )
    rule_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("execution_control_rules.id"),
        nullable=True,
        index=True,
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    action_status: Mapped[str] = mapped_column(String(32), nullable=False, default="applied")
    reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    raw_payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


# 当前先保留 simulator 兼容模型；Task 4 起执行主路径已转向 execution_* 正式模型。
class BrokerSimulatorConfig(Base):
    __tablename__ = "broker_simulator_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    base_url: Mapped[str] = mapped_column(String(255), nullable=False)
    account_id: Mapped[str] = mapped_column(String(128), nullable=False)
    api_token: Mapped[str | None] = mapped_column(String(255), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    trading_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default=TRADING_MODE_MANUAL
    )
    auto_max_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    auto_max_daily_trades: Mapped[int | None] = mapped_column(Integer, nullable=True)
    auto_max_position_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    connection_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    connection_error: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class BrokerSimulatorConnectionLog(Base):
    __tablename__ = "broker_simulator_connection_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    account_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    message: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )


class BrokerSimulatorAccountSnapshot(Base):
    __tablename__ = "broker_simulator_account_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    account_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    cash: Mapped[float] = mapped_column(Float, nullable=False)
    available_cash: Mapped[float] = mapped_column(Float, nullable=False)
    market_value: Mapped[float] = mapped_column(Float, nullable=False)
    total_equity: Mapped[float] = mapped_column(Float, nullable=False)
    position_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    positions: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)


class BrokerSimulatorOrder(Base):
    __tablename__ = "broker_simulator_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("event_instances.id"),
        nullable=False,
        index=True,
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    account_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    provider_order_id: Mapped[str | None] = mapped_column(
        String(128), nullable=True, index=True
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    strategy_template: Mapped[str | None] = mapped_column(String(128), nullable=True)
    operation_profile: Mapped[str | None] = mapped_column(String(128), nullable=True)
    order_side: Mapped[str] = mapped_column(String(16), nullable=False)
    order_type: Mapped[str] = mapped_column(String(16), nullable=False)
    requested_quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    limit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    order_status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    filled_quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    avg_fill_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    submitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    strategy_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    trigger_event_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    data_source: Mapped[str] = mapped_column(String(32), nullable=False, default="simulator")
    raw_request: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    raw_response: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class BacktestRun(Base):
    """Persisted backtest execution history."""

    __tablename__ = "backtest_runs"
    __table_args__ = (
        Index("ix_backtest_runs_strategy_key_run_at", "strategy_key", "run_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    strategy_name: Mapped[str] = mapped_column(String(128), nullable=False)
    start_date: Mapped[str] = mapped_column(String(16), nullable=False)
    end_date: Mapped[str] = mapped_column(String(16), nullable=False)
    total_events: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completed_trades: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    win_rate: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    total_net_pnl: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    sharpe_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_drawdown_bps: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    avg_net_return_bps: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    slippage_bps: Mapped[float | None] = mapped_column(Float, nullable=True)
    symbols_evaluated: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    version_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    run_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=datetime.utcnow,
        index=True,
    )
