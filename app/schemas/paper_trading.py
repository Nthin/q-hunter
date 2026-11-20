"""模拟交易相关 DTO（新系统）。"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class PaperDecisionSignalSnapshotDTO(BaseModel):
    strategy_code: str
    strategy_name: str | None = None
    status: str | None = None
    score: float | None = None
    reason: str | None = None
    detail: dict = Field(default_factory=dict)


class PaperTradeDecisionSnapshotDTO(BaseModel):
    trade_id: int
    symbol: str
    decision_time: datetime
    final_action: str
    final_score: float | None = None
    reason_summary: str | None = None
    detail: dict = Field(default_factory=dict)
    hunt_signals: list[PaperDecisionSignalSnapshotDTO] = Field(default_factory=list)
    avoid_hits: list[PaperDecisionSignalSnapshotDTO] = Field(default_factory=list)


class PaperTradingSessionDTO(BaseModel):
    id: int
    group_id: int
    group_name: str | None = None
    status: str
    max_loss_budget: float = 0.0
    baseline_equity: float = 0.0
    current_cash: float
    current_equity: float | None = None
    available_cash: float | None = None
    market_value: float | None = None
    floating_pnl: float | None = None
    position_count: int = 0
    total_return: float | None = None
    max_drawdown: float | None = None
    equity_metrics: dict = Field(default_factory=dict)
    started_at: datetime | None = None
    last_daily_executed_at: datetime | None = None
    last_intraday_tick_at: datetime | None = None
    closed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    input_manifest: dict = Field(default_factory=dict)

    model_config = {"from_attributes": True}


class PaperTradingSessionListResponse(BaseModel):
    items: list[PaperTradingSessionDTO]
    total: int


class PaperTradingSessionDetailDTO(PaperTradingSessionDTO):
    group_snapshot: dict = Field(default_factory=dict)
    strategy_fingerprints: dict = Field(default_factory=dict)
    provider_manifest: dict = Field(default_factory=dict)
    action_policy_snapshot: dict = Field(default_factory=dict)


class PaperTradeDTO(BaseModel):
    id: int
    session_id: int
    symbol: str
    direction: str
    order_status: str
    idempotency_key: str | None = None
    bridge_order_id: str | None = None
    quantity: int = 0
    submitted_price: float | None = None
    filled_price: float | None = None
    filled_quantity: int = 0
    commission: float | None = None
    execution_fees: dict = Field(default_factory=dict)
    realized_fee_coverage: str | None = None
    realized_pnl_fee_total: float | None = None
    config_generation: dict = Field(default_factory=dict)
    gross_pnl: float | None = None
    net_pnl: float | None = None
    trigger_strategy_code: str | None = None
    trigger_strategy_name: str | None = None
    rejection_reason: str | None = None
    rejection_category: str | None = None
    recommended_action: str | None = None
    ord_rej_reason: int | None = None
    ord_rej_reason_detail: str | None = None
    submitted_at: datetime | None = None
    filled_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    decision_snapshot: PaperTradeDecisionSnapshotDTO | None = None

    model_config = {"from_attributes": True}


class PaperTradeListResponse(BaseModel):
    items: list[PaperTradeDTO]
    total: int


class PaperPositionDTO(BaseModel):
    id: int
    session_id: int
    symbol: str
    quantity: int
    sellable_quantity: int | None = None
    latest_price: float | None = None
    avg_cost: float | None = None
    cost_amount: float | None = None
    market_value: float | None = None
    unrealized_pnl: float | None = None
    pnl_ratio: float | None = None
    updated_at: datetime

    model_config = {"from_attributes": True}


class PaperPositionListResponse(BaseModel):
    items: list[PaperPositionDTO]
    total: int


class PaperDailySnapshotDTO(BaseModel):
    id: int
    session_id: int
    trade_date: str
    portfolio_value: float
    cash: float
    daily_return: float | None = None
    drawdown: float | None = None
    position_snapshot: dict = Field(default_factory=dict)
    # 账户级冗余投影，API/前端不可跨会话加总
    swept_profit: float | None = None
    sweep_increment: float | None = None
    trading_equity: float | None = None
    sweep_backing_gap: float | None = None
    sweep_realization_gap: float | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class PaperDailySnapshotListResponse(BaseModel):
    items: list[PaperDailySnapshotDTO]
    total: int


# ---------------------------------------------------------------------------
# 请求 Payload
# ---------------------------------------------------------------------------


class PaperTradingCreatePayload(BaseModel):
    group_id: int
    max_loss_budget: float = 0.0  # 0 表示不限制


class PaperTradingExecuteDailyPayload(BaseModel):
    trade_date: str  # YYYY-MM-DD


class PaperTradingExecuteIntradayPayload(BaseModel):
    force: bool = False
    now_cst: datetime | None = None


class PaperTradingIntradayRuntimePayload(BaseModel):
    enabled: bool


class PaperTradingIntradayRuntimeDTO(BaseModel):
    runtime_enabled: bool
    config_enabled: bool
    interval_seconds: int


# ---------------------------------------------------------------------------
# 多策略组对比（B：跨 session 对比）
# ---------------------------------------------------------------------------


class ComparisonSessionPointDTO(BaseModel):
    """单个 session 在某个 trade_date 上的等权数据点。"""

    trade_date: str
    portfolio_value: float
    normalized_value: float


class ComparisonSessionSeriesDTO(BaseModel):
    """单个 session 在共同期内的完整序列 + 元信息。"""

    session_id: int
    group_id: int
    group_name: str | None = None
    status: str
    baseline_equity: float
    initial_cash: float
    started_at: datetime | None = None
    cash_flow_status: str = "no_external_cash_flow"
    comparable: bool = True
    points: list[ComparisonSessionPointDTO] = Field(default_factory=list)


class ComparisonKPIRowDTO(BaseModel):
    """单个 session 的 KPI 排名条目。"""

    session_id: int
    group_id: int
    group_name: str | None = None
    cumulative_return: float | None = None
    annualized_return: float | None = None
    max_drawdown: float | None = None
    current_drawdown: float | None = None
    sharpe: float | None = None
    win_day_rate: float | None = None
    calmar: float | None = None
    point_count: int = 0
    cash_flow_status: str = "no_external_cash_flow"
    comparable: bool = True


class AccountSweepProjectionPointDTO(BaseModel):
    """账户级利润锁定投影点；禁止跨 session 聚合。"""

    trade_date: str
    swept_profit: float | None = None
    trading_equity: float | None = None
    sweep_increment: float | None = None
    sweep_backing_gap: float | None = None
    sweep_realization_gap: float | None = None


class AccountSweepProjectionDTO(BaseModel):
    """comparison 页面使用的账户级双线投影。"""

    metrics_aggregation: str = "account_level_not_summable"
    points: list[AccountSweepProjectionPointDTO] = Field(default_factory=list)


class ComparisonResponseDTO(BaseModel):
    """多策略组对比响应。"""

    align_start: str | None = None
    align_end: str | None = None
    normalize: str = "relative"
    series: list[ComparisonSessionSeriesDTO] = Field(default_factory=list)
    kpis: list[ComparisonKPIRowDTO] = Field(default_factory=list)
    sweep_projection: AccountSweepProjectionDTO = Field(
        default_factory=AccountSweepProjectionDTO
    )
    excluded_session_ids: list[int] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 策略归因（A：score-weighted）
# ---------------------------------------------------------------------------


class StrategyAttributionKpiDTO(BaseModel):
    """单策略在 session 内的归因 KPI 排名行。"""

    strategy_code: str
    strategy_name: str | None = None
    cumulative_gross_pnl: float = 0.0
    cumulative_net_pnl: float = 0.0
    trade_count: int = 0
    win_rate: float = 0.0
    avg_profit: float | None = None
    avg_loss: float | None = None
    max_single_gain: float | None = None
    max_single_loss: float | None = None
    sharpe: float | None = None


class StrategyAttributionDailyRowDTO(BaseModel):
    """session × 日 × 策略矩阵的单元格。"""

    trade_date: str
    strategy_code: str
    gross_pnl: float = 0.0
    net_pnl: float = 0.0
    trade_count: int = 0


class StrategyAttributionCoverageDTO(BaseModel):
    attributed_trade_count: int = 0
    unattributed_trade_count: int = 0
    unattributed_reasons: dict[str, int] = Field(default_factory=dict)
    gross_pnl_source_total: float = 0.0
    gross_pnl_attributed_total: float = 0.0
    gross_pnl_delta: float = 0.0
    net_pnl_source_total: float = 0.0
    net_pnl_attributed_total: float = 0.0
    net_pnl_delta: float = 0.0


class StrategyAttributionResponseDTO(BaseModel):
    """`/sessions/{id}/strategy-attribution` 响应。"""

    session_id: int
    attribution_method: str = "score_weighted"
    dimension: str = "strategy_contribution"
    rows: list[StrategyAttributionKpiDTO] = Field(default_factory=list)
    coverage: StrategyAttributionCoverageDTO = Field(
        default_factory=StrategyAttributionCoverageDTO
    )


class StrategyAttributionDailyResponseDTO(BaseModel):
    """`/sessions/{id}/strategy-attribution/daily` 响应。"""

    session_id: int
    rows: list[StrategyAttributionDailyRowDTO] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 账户级浮盈落袋（Profit Sweep）
# ---------------------------------------------------------------------------


class SweepEnablePayload(BaseModel):
    principal: float | None = None
    note: str | None = None


class SweepDisablePayload(BaseModel):
    note: str | None = None


class SweepConfigPayload(BaseModel):
    sweep_ratio: float | None = None
    sweep_trigger: float | None = None
    sweep_step: float | None = None
    note: str | None = None


class SweepEpochResetPayload(BaseModel):
    note: str
    principal: float | None = None


class SweepDepositAdjustPayload(BaseModel):
    amount: float
    note: str | None = None


class SweepSettlePayload(BaseModel):
    trade_date: str | None = None
    force: bool = False


class SweepWithdrawRequestPayload(BaseModel):
    amount: float
    note: str | None = None


class SweepWithdrawConfirmPayload(BaseModel):
    request_id: str
    note: str | None = None


class SweepWithdrawCancelPayload(BaseModel):
    request_id: str
    note: str | None = None


class SweepRealizationForceClosePayload(BaseModel):
    client_order_id: str
    note: str


class SweepReconcileGroupParamUpdatesPayload(BaseModel):
    max_positions: int | None = None
    max_position_pct: float | None = None
    cooldown_days: int | None = None
    reserve_cash_pct: float | None = None
    initial_size_fraction: float | None = None
    open_window_buy_budget: dict | None = None


class SweepReconcileCapitalPayload(BaseModel):
    """受控外部资金到位对账与可选参数迁移请求（默认 dry_run=True 只读预演）。"""

    event_id: str
    new_principal_amount: float
    reinvested_withdrawn_amount: float = 0.0
    note: str
    account_id: str | None = None
    session_id: int | None = None
    group_id: int | None = None
    expected_total_cash_delta: float | None = None
    effective_date: str | None = None
    group_param_updates: SweepReconcileGroupParamUpdatesPayload | None = None
    dry_run: bool = True
    allow_during_market_hours: bool = False
