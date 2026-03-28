from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


StrategyCategory = Literal["income", "avoid"]
StrategyScopeLevel = Literal[
    "symbol",
    "strategy_instance",
    "strategy_family",
    "account",
    "portfolio",
    "global",
]


class StrategyDefinitionCapabilities(BaseModel):
    trading_constraints: dict[str, Any] = Field(default_factory=dict)
    allowed_order_types: list[str] = Field(default_factory=list)
    entry_style_constraints: dict[str, Any] = Field(default_factory=dict)
    symbol_trading_restrictions: dict[str, Any] = Field(default_factory=dict)
    execution_mode_override: dict[str, Any] = Field(default_factory=dict)


class StrategyExecutionGovernance(BaseModel):
    strategy_priority: int = 100
    guard_priority: int = 100
    conflict_resolution_policy: str = "highest_priority_wins"


class StrategyEnvironmentProfile(BaseModel):
    runtime_readiness: str = "ready"
    market_regime_tags: list[str] = Field(default_factory=list)
    preferred_environment: list[str] = Field(default_factory=list)
    forbidden_environment: list[str] = Field(default_factory=list)


class StrategyParameterSetPayload(BaseModel):
    scope_level: StrategyScopeLevel
    scope_key: str | None = None
    param_key: str
    param_value: dict[str, Any] = Field(default_factory=dict)
    environment: StrategyEnvironmentProfile = Field(
        default_factory=StrategyEnvironmentProfile
    )
    priority: int = 100
    enabled: bool = True


class StrategyDataRequirementPayload(BaseModel):
    requirement_key: str
    scope_level: StrategyScopeLevel
    scope_key: str | None = None
    requirement_spec: dict[str, Any] = Field(default_factory=dict)
    environment: StrategyEnvironmentProfile = Field(
        default_factory=StrategyEnvironmentProfile
    )
    enabled: bool = True


class StrategyExtensionBindingPayload(BaseModel):
    extension_point: str
    extension_ref: str
    scope_level: StrategyScopeLevel
    scope_key: str | None = None
    binding_config: dict[str, Any] = Field(default_factory=dict)
    environment: StrategyEnvironmentProfile = Field(
        default_factory=StrategyEnvironmentProfile
    )
    governance: StrategyExecutionGovernance = Field(
        default_factory=StrategyExecutionGovernance
    )
    enabled: bool = True


class StrategySpecWrite(BaseModel):
    code: str
    name: str
    category: StrategyCategory
    avoid_role: str | None = None
    event_type_code: str
    policy_hint: str
    strategy_family: str
    strategy_template: str
    description: str | None = None
    core_factor: str | None = None
    enabled: bool = True
    is_builtin: bool = False
    capabilities: StrategyDefinitionCapabilities = Field(
        default_factory=StrategyDefinitionCapabilities
    )
    governance: StrategyExecutionGovernance = Field(
        default_factory=StrategyExecutionGovernance
    )
    environment: StrategyEnvironmentProfile = Field(
        default_factory=StrategyEnvironmentProfile
    )


class StrategySpecUpdate(BaseModel):
    """Partial update payload for a strategy spec.

    For builtin strategies, only ``enabled`` and ``expected_return_bps`` are
    honoured; all other fields are silently ignored.
    """

    name: str | None = None
    description: str | None = None
    category: StrategyCategory | None = None
    event_type_code: str | None = None
    policy_hint: str | None = None
    strategy_family: str | None = None
    strategy_template: str | None = None
    enabled: bool | None = None
    core_factor: str | None = None
    trading_constraints: dict[str, Any] | None = None
    expected_return_bps: float | None = None


class StrategyVersionWrite(BaseModel):
    version_no: int | None = None
    version_code: str
    enabled: bool = True
    compiler_payload: dict[str, Any] = Field(default_factory=dict)
    capabilities: StrategyDefinitionCapabilities = Field(
        default_factory=StrategyDefinitionCapabilities
    )
    governance: StrategyExecutionGovernance = Field(
        default_factory=StrategyExecutionGovernance
    )
    environment: StrategyEnvironmentProfile = Field(
        default_factory=StrategyEnvironmentProfile
    )
    parameter_sets: list[StrategyParameterSetPayload] = Field(default_factory=list)
    data_requirements: list[StrategyDataRequirementPayload] = Field(default_factory=list)
    extension_bindings: list[StrategyExtensionBindingPayload] = Field(default_factory=list)


class PublishAction(BaseModel):
    make_active: bool = True


class StrategySpecRead(BaseModel):
    id: int
    code: str
    name: str
    category: str
    avoid_role: str | None = None
    event_type_code: str
    policy_hint: str
    strategy_family: str
    strategy_template: str
    description: str | None = None
    enabled: bool
    is_builtin: bool
    core_factor: str | None = None
    capabilities: StrategyDefinitionCapabilities
    governance: StrategyExecutionGovernance
    environment: StrategyEnvironmentProfile
    created_at: datetime
    updated_at: datetime


class StrategyVersionRead(BaseModel):
    id: int
    spec_id: int
    version_no: int
    version_code: str
    enabled: bool
    is_active: bool
    compiler_payload: dict[str, Any] = Field(default_factory=dict)
    capabilities: StrategyDefinitionCapabilities
    governance: StrategyExecutionGovernance
    environment: StrategyEnvironmentProfile
    created_at: datetime
    updated_at: datetime


class StrategyParameterSetRead(BaseModel):
    id: int
    strategy_version_id: int
    scope_level: StrategyScopeLevel
    scope_key: str | None = None
    param_key: str
    param_value: dict[str, Any] = Field(default_factory=dict)
    environment: StrategyEnvironmentProfile
    priority: int = 100
    enabled: bool = True
    created_at: datetime
    updated_at: datetime


class StrategyDataRequirementRead(BaseModel):
    id: int
    strategy_version_id: int
    requirement_key: str
    scope_level: StrategyScopeLevel
    scope_key: str | None = None
    requirement_spec: dict[str, Any] = Field(default_factory=dict)
    environment: StrategyEnvironmentProfile
    enabled: bool = True
    created_at: datetime
    updated_at: datetime


class StrategyExtensionBindingRead(BaseModel):
    id: int
    strategy_version_id: int
    extension_point: str
    extension_ref: str
    scope_level: StrategyScopeLevel
    scope_key: str | None = None
    binding_config: dict[str, Any] = Field(default_factory=dict)
    environment: StrategyEnvironmentProfile
    governance: StrategyExecutionGovernance
    enabled: bool = True
    created_at: datetime
    updated_at: datetime


class StrategyRegistryItem(BaseModel):
    spec: StrategySpecRead
    version: StrategyVersionRead


class StrategyRegistryListResponse(BaseModel):
    items: list[StrategyRegistryItem] = Field(default_factory=list)


class StrategySpecListResponse(BaseModel):
    items: list[StrategySpecRead] = Field(default_factory=list)


class StrategySpecDetailResponse(BaseModel):
    spec: StrategySpecRead
    versions: list[StrategyVersionRead] = Field(default_factory=list)


class StrategyDefinitionResolutionRequest(BaseModel):
    event_type_code: str
    policy_hint: str


class StrategyDefinitionResolutionResponse(BaseModel):
    matched: bool
    code: str | None = None
    version_code: str | None = None
    strategy_family: str | None = None
    strategy_template: str | None = None


class StrategyBuiltinSeedResponse(BaseModel):
    specs_created: int = 0
    versions_created: int = 0
    parameter_sets_created: int = 0
    data_requirements_created: int = 0
    extension_bindings_created: int = 0
    message: str


class CompiledStrategy(BaseModel):
    spec_id: int
    strategy_key: str
    version_id: int
    version_code: str
    category: StrategyCategory
    role: str
    effect_mode: str
    runtime_readiness: str
    event_type_code: str
    policy_hint: str
    strategy_family: str
    strategy_template: str
    capabilities: StrategyDefinitionCapabilities
    governance: StrategyExecutionGovernance
    environment: StrategyEnvironmentProfile
    compiler_payload: dict[str, Any] = Field(default_factory=dict)
    parameter_set: dict[str, Any] = Field(default_factory=dict)
    data_requirements: list[StrategyDataRequirementPayload] = Field(default_factory=list)
    extension_bindings: list[StrategyExtensionBindingPayload] = Field(default_factory=list)
