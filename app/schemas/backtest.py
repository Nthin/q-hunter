"""回测相关 DTO（新系统）。"""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class BacktestRunDTO(BaseModel):
    id: int
    group_id: int
    group_name: str | None = None
    initial_cash: float | None = None
    status: str
    stage: str | None = None
    progress_pct: float | None = None
    start_date: str | None = None
    end_date: str | None = None
    total_return: float | None = None
    annualized_return: float | None = None
    max_drawdown: float | None = None
    sharpe_ratio: float | None = None
    win_rate: float | None = None
    trade_count: int | None = None
    error_message: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class BacktestRunListResponse(BaseModel):
    items: list[BacktestRunDTO]
    total: int


class BacktestTradeDTO(BaseModel):
    id: int
    run_id: int
    symbol: str
    direction: str
    entry_time: datetime | None = None
    exit_time: datetime | None = None
    entry_price: float | None = None
    exit_price: float | None = None
    quantity: int = 0
    gross_pnl: float | None = None
    net_pnl: float | None = None
    commission: float | None = None
    slippage_bps: float | None = None
    trigger_strategy_code: str | None = None
    trigger_strategy_name: str | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class BacktestDailySnapshotDTO(BaseModel):
    id: int
    run_id: int
    trade_date: str
    portfolio_value: float
    cash: float
    daily_return: float | None = None
    drawdown: float | None = None
    position_snapshot: dict = Field(default_factory=dict)
    created_at: datetime

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# T8-B 新增 DTO
# ---------------------------------------------------------------------------


class BacktestUniversePayload(BaseModel):
    """回测标的范围选择。"""

    scope: Literal["all", "custom"] = "all"
    boards: list[str] = Field(default_factory=list)
    stocks: list[str] = Field(default_factory=list)


class BacktestCreatePayload(BaseModel):
    """发起回测的请求体。"""
    group_id: int
    start_date: str  # "2024-01-01"
    end_date: str  # "2024-12-31"
    initial_cash: float = 1_000_000.0
    universe: BacktestUniversePayload | None = None


class BacktestCreateAcceptedResponse(BaseModel):
    run_id: int
    status: str
    stage: str | None = None
    progress_pct: float | None = None


class BacktestRunDetailDTO(BacktestRunDTO):
    """回测详情（含运行快照字段）。"""
    group_snapshot: dict = Field(default_factory=dict)
    strategy_fingerprints: dict = Field(default_factory=dict)
    provider_manifest: dict = Field(default_factory=dict)
    action_policy_snapshot: dict = Field(default_factory=dict)
    input_manifest: dict = Field(default_factory=dict)


class BacktestTradeListResponse(BaseModel):
    items: list[BacktestTradeDTO]
    total: int


class BacktestDailySnapshotListResponse(BaseModel):
    items: list[BacktestDailySnapshotDTO]
    total: int


class DecisionSignalSnapshotDTO(BaseModel):
    strategy_code: str
    strategy_name: str | None = None
    status: str | None = None
    score: float | None = None
    reason: str | None = None
    detail: dict = Field(default_factory=dict)


class BacktestDecisionSnapshotDTO(BaseModel):
    trade_id: int
    symbol: str
    decision_time: datetime
    final_action: str
    final_score: float | None = None
    reason_summary: str | None = None
    hunt_signals: list[DecisionSignalSnapshotDTO] = Field(default_factory=list)
    avoid_hits: list[DecisionSignalSnapshotDTO] = Field(default_factory=list)
