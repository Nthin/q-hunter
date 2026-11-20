"""策略与策略组相关 DTO（新系统）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# 策略组成员
# ---------------------------------------------------------------------------


class StrategyGroupMemberDTO(BaseModel):
    id: int
    group_id: int
    strategy_code: str
    strategy_name: str | None = None
    strategy_category: str | None = None
    weight: float
    params_override: dict = Field(default_factory=dict)
    role: str | None = None
    notes: str | None = None
    display_order: int
    # 独立信号族：同一 mutex_group 内只允许一个策略计入共振
    mutex_group: str | None = None
    enabled: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# 策略组
# ---------------------------------------------------------------------------


class SelectionFilters(BaseModel):
    boards: list[str] = Field(default_factory=list)
    exclude_st: bool | None = None
    limit: int | None = None

    model_config = {"extra": "allow"}


class RiskBudget(BaseModel):
    reserve_cash_pct: float | None = None

    model_config = {"extra": "allow"}


class ExecutionConstraints(BaseModel):
    entry_time_window: str | None = None
    exit_time_window: str | None = None

    model_config = {"extra": "allow"}


class StrategyGroupDTO(BaseModel):
    id: int
    name: str
    description: str | None
    enabled: bool
    universe_scope: str
    selection_filters: SelectionFilters = Field(default_factory=SelectionFilters)
    rebalance_schedule: str
    signal_threshold: float
    weight_mode: str
    risk_budget: RiskBudget = Field(default_factory=RiskBudget)
    max_positions: int
    max_position_pct: float | None = None
    cooldown_days: int
    avoid_policy: str
    execution_constraints: ExecutionConstraints = Field(
        default_factory=ExecutionConstraints
    )
    action_policy: dict = Field(default_factory=dict)
    member_codes: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class StrategyGroupListResponse(BaseModel):
    items: list[StrategyGroupDTO]
    total: int


class MarketUniverseBaseSnapshotDTO(BaseModel):
    trade_date: str | None = None
    main_board_total: int
    non_st_total: int
    allowed_boards: list[str] = Field(default_factory=list)
    execution_prefilter_status: str
    notes: list[str] = Field(default_factory=list)


class FieldContractSummaryDTO(BaseModel):
    total_count: int = 0
    ready_count: int = 0
    degraded_count: int = 0
    unknown_count: int = 0
    coverage_ratio: float | None = None
    overall_status: str = "ready"


class ContractViolationAuditSummaryDTO(BaseModel):
    overall_status: str = "ready"
    violation_count: int = 0
    degraded_fields: list[str] = Field(default_factory=list)
    degraded_sources: list[str] = Field(default_factory=list)
    top_reasons: list[dict[str, int | str]] = Field(default_factory=list)
    top_reason_codes: list[dict[str, int | str]] = Field(default_factory=list)
    reason_code_counts: dict[str, int] = Field(default_factory=dict)
    degraded_reason_codes_by_field: dict[str, list[str]] = Field(default_factory=dict)
    ready_fields: list[str] = Field(default_factory=list)
    unknown_fields: list[str] = Field(default_factory=list)


class ContractViolationAuditMatrixDTO(BaseModel):
    violation_count: int = 0
    source_matrix: list[dict] = Field(default_factory=list)
    field_matrix: list[dict] = Field(default_factory=list)
    reason_code_matrix: list[dict] = Field(default_factory=list)


class MarketCapCoverageSummaryDTO(BaseModel):
    candidate_total: int = 0
    derived_count: int = 0
    missing_count: int = 0
    coverage_ratio: float | None = None
    asof_trade_date: str | None = None
    status: str = "not_configured"


class StrategyGroupCandidateSummaryDTO(BaseModel):
    group_id: int
    group_name: str
    trade_date: str | None = None
    candidate_trade_date: str | None = None
    used_snapshot_trade_date: str | None = None
    stale_snapshot: bool = False
    base_coarse_count: int
    execution_candidate_count: int
    runtime_candidate_count: int
    active_session_id: int | None = None
    held_symbol_count: int = 0
    execution_prefilter_status: str
    selection_filter_status: str | None = None
    market_cap_coverage_summary: MarketCapCoverageSummaryDTO = Field(
        default_factory=MarketCapCoverageSummaryDTO
    )
    contract_violation_count: int = 0
    field_contract_summary: FieldContractSummaryDTO = Field(
        default_factory=FieldContractSummaryDTO
    )
    contract_violation_audit_summary: ContractViolationAuditSummaryDTO = Field(
        default_factory=ContractViolationAuditSummaryDTO
    )
    contract_violation_audit_matrix: ContractViolationAuditMatrixDTO = Field(
        default_factory=ContractViolationAuditMatrixDTO
    )
    notes: list[str] = Field(default_factory=list)
    field_contracts: list[dict] = Field(default_factory=list)


class StrategyGroupCandidateSummaryResponse(BaseModel):
    items: list[StrategyGroupCandidateSummaryDTO]
    total: int


class StrategyGroupCandidatePreviewDTO(StrategyGroupCandidateSummaryDTO):
    candidate_symbols: list[str] = Field(default_factory=list)
    held_symbols: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 策略组 coverage-audit（差距报告 3.11 P2 止血）
# ---------------------------------------------------------------------------


class SelectionFilterCoverageItemDTO(BaseModel):
    """单条 selection_filter 的运行态与覆盖率审计项。

    - ``filter_key``：selection_filters 中的原始字段名（exclude_new_listing_days_lt /
      min_market_cap / min_turnover_rate / boards / exclude_st 等）。
    - ``configured_value``：策略组配置中的原值（None 表示未配置）。
    - ``status``：ready / degraded / not_configured / unsupported。
    - ``reason``：degraded 时的人类可读说明；ready / not_configured 可为 None。
    - ``coverage_ratio``：对于依赖动态派生的过滤（如 min_market_cap），报告"可派生
      / 候选总数"的比例；其他过滤不适用时为 None。
    - ``scope_total``：当前过滤的候选总数（主板 ∩ exclude_st ∩ 其他已 ready 的硬过滤后规模）。
    - ``covered_count``：在 scope_total 中有有效派生数据的标的数。
    - ``strict_mode``：仅 min_market_cap 有效；True 表示本次查询采用严格模式（即派生
      链路 ready 但单标的缺数据会被剔除而非放宽）。
    """

    filter_key: str
    configured_value: Any | None = None
    status: str
    reason: str | None = None
    coverage_ratio: float | None = None
    scope_total: int | None = None
    covered_count: int | None = None
    strict_mode: bool | None = None


class StrategyGroupCoverageAuditDTO(BaseModel):
    """``GET /strategy-groups/{id}/coverage-audit`` 返回体。"""

    group_id: int
    group_name: str
    trade_date: str | None = None
    asof_trade_date: str | None = None
    selection_filter_status: str
    filters: list[SelectionFilterCoverageItemDTO] = Field(default_factory=list)
    market_cap_coverage_summary: MarketCapCoverageSummaryDTO = Field(
        default_factory=MarketCapCoverageSummaryDTO
    )
    notes: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 内置策略（来自注册表，不存数据库）
# ---------------------------------------------------------------------------


class BuiltinStrategyDTO(BaseModel):
    code: str
    name: str
    category: str  # hunt | avoid
    status: str  # enabled | experimental
    description: str | None = None
    factor_dependencies: list[str] = Field(default_factory=list)
    data_dependencies: list[str] = Field(default_factory=list)
    holding_period: str | None = None
    default_params: dict = Field(default_factory=dict)


class BuiltinStrategyListResponse(BaseModel):
    items: list[BuiltinStrategyDTO]
    total: int


# ---------------------------------------------------------------------------
# 策略组 CRUD payload（T7 新增）
# ---------------------------------------------------------------------------


class MemberInput(BaseModel):
    """创建策略组时的初始成员输入。"""

    strategy_code: str
    weight: float = 1.0
    params_override: dict = Field(default_factory=dict)
    role: str | None = None
    notes: str | None = None
    display_order: int = 0
    mutex_group: str | None = None
    enabled: bool = True


class StrategyGroupCreatePayload(BaseModel):
    """创建策略组的请求体（含初始成员列表）。"""

    name: str
    description: str | None = None
    enabled: bool = True
    universe_scope: str = "main_board_a_share"
    selection_filters: SelectionFilters = Field(default_factory=SelectionFilters)
    rebalance_schedule: str = "daily_close"
    signal_threshold: float = 0.5
    weight_mode: str = "triggered_relative"
    risk_budget: RiskBudget = Field(default_factory=RiskBudget)
    max_positions: int = 10
    max_position_pct: float | None = 0.2
    cooldown_days: int = 0
    avoid_policy: str = "block_only"
    execution_constraints: ExecutionConstraints = Field(
        default_factory=ExecutionConstraints
    )
    action_policy: dict = Field(default_factory=dict)
    members: list[MemberInput] = Field(default_factory=list)


class StrategyGroupUpdatePayload(BaseModel):
    """更新策略组组级参数的请求体（所有字段可选）。不包含 members。"""

    name: str | None = None
    description: str | None = None
    enabled: bool | None = None
    universe_scope: str | None = None
    selection_filters: SelectionFilters | None = None
    rebalance_schedule: str | None = None
    signal_threshold: float | None = None
    weight_mode: str | None = None
    risk_budget: RiskBudget | None = None
    max_positions: int | None = None
    max_position_pct: float | None = None
    cooldown_days: int | None = None
    avoid_policy: str | None = None
    execution_constraints: ExecutionConstraints | None = None
    action_policy: dict | None = None


class MemberAddPayload(BaseModel):
    """添加策略组成员的请求体。"""

    strategy_code: str
    weight: float = 1.0
    params_override: dict = Field(default_factory=dict)
    role: str | None = None
    notes: str | None = None
    display_order: int = 0
    mutex_group: str | None = None
    enabled: bool = True


class MemberUpdatePayload(BaseModel):
    """更新策略组成员属性的请求体（仅允许更新以下字段）。"""

    weight: float | None = None
    params_override: dict | None = None
    enabled: bool | None = None
    role: str | None = None
    notes: str | None = None
    display_order: int | None = None
    mutex_group: str | None = None


class StrategyGroupDetailDTO(StrategyGroupDTO):
    """策略组详情（含成员列表）。"""

    members: list[StrategyGroupMemberDTO] = Field(default_factory=list)
