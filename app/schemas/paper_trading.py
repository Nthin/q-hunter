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
