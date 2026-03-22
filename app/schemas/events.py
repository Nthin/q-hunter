from typing import Literal

from pydantic import BaseModel, Field


class TopFeature(BaseModel):
    name: str
    value: float


class EventListItem(BaseModel):
    id: int
    event_type: str
    symbol: str
    sector: str | None = None
    start_ts: str
    end_ts: str | None = None
    severity: float | None = None
    baseline_score: float | None = None
    lob_score: float | None = None
    baseline_status: str | None = None
    lob_status: str | None = None
    top_features: list[TopFeature] = Field(default_factory=list)
    weak_label_hit: bool | None = None
    data_quality_status: str | None = None


class EventDetail(EventListItem):
    operation_profile: str | None = None
    strategy_family: str | None = None
    strategy_template: str | None = None
    strategy_name: str | None = None
    strategy_action: str | None = None
    policy_hint: str | None = None
    target_position_pct: float | None = None
    entry_delay_minutes: int | None = None
    planned_holding_minutes: int | None = None
    expected_edge_bps: float | None = None
    strategy_confidence: float | None = None
    strategy_rationale: str | None = None
    paper_trade_status: str | None = None
    paper_trade_net_pnl: float | None = None
    paper_trade_return_bps: float | None = None
    paper_trade_drawdown_bps: float | None = None
    replay_phase_count: int | None = None
    replay_path_preview: list[str] = Field(default_factory=list)
    account_action: str | None = None
    account_asof_ts: str | None = None
    account_timeline_seq: int | None = None
    executed_quantity: int | None = None
    cash_after: float | None = None
    total_equity_after: float | None = None
    position_qty_after: int | None = None
    open_position_count_after: int | None = None


class EventListResponse(BaseModel):
    items: list[EventListItem] = Field(default_factory=list)
    total: int = 0


class EventQueryParams(BaseModel):
    symbol: str | None = None
    sector: str | None = None
    event_type: str | None = None
    search: str | None = Field(
        default=None,
        description="只在 symbol 与 event_type 上搜索",
    )
    severity_min: float | None = Field(
        default=None,
        description="严重度下限；仅在传入时生效",
    )
    severity_max: float | None = Field(
        default=None,
        description="严重度上限；仅在传入时生效",
    )
    start_ts: str | None = Field(
        default=None,
        description="开始时间，格式 yyyy-MM-dd HH:mm:ss（Asia/Shanghai）",
    )
    end_ts: str | None = Field(
        default=None,
        description="结束时间，格式 yyyy-MM-dd HH:mm:ss（Asia/Shanghai）",
    )
    sort_by: Literal["start_ts", "severity"] = Field(
        default="start_ts",
        description="默认按 start_ts desc",
    )
    sort_order: Literal["asc", "desc"] = Field(
        default="desc",
        description="排序方向，默认 desc",
    )
    limit: int = Field(default=100, ge=1, description="分页大小，默认 100")
    offset: int = Field(default=0, ge=0, description="分页偏移，默认 0")
