"""回测相关 DTO（新系统）。"""

from __future__ import annotations

from datetime import date as date_type
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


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

    scope: Literal["custom"] = "custom"
    boards: list[str] = Field(default_factory=list)
    stocks: list[str] = Field(default_factory=list)

    @field_validator("stocks")
    @classmethod
    def _normalize_stocks(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in values:
            code = str(raw or "").strip()
            if not code:
                continue
            if len(code) != 6 or not code.isdigit():
                raise ValueError("回测股票代码必须是 6 位数字")
            if code not in seen:
                seen.add(code)
                normalized.append(code)

        if not normalized:
            raise ValueError("回测至少选择 1 只股票")
        if len(normalized) > 5:
            raise ValueError("回测最多只能选择 5 只股票")
        return normalized

    @model_validator(mode="after")
    def _validate_mode(self) -> "BacktestUniversePayload":
        if self.boards:
            raise ValueError("回测不支持按板块选择标的")
        return self


class BacktestCreatePayload(BaseModel):
    """发起回测的请求体。"""

    group_id: int
    start_date: str  # "2024-01-01"
    end_date: str  # "2024-12-31"
    initial_cash: float = 1_000_000.0
    universe: BacktestUniversePayload

    @model_validator(mode="after")
    def _validate_dates(self) -> "BacktestCreatePayload":
        start = date_type.fromisoformat(self.start_date)
        end = date_type.fromisoformat(self.end_date)
        if start > end:
            raise ValueError("回测开始日期不能晚于结束日期")
        return self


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
