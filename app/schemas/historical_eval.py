from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from app.schemas.events import TopFeature


HistoricalLegacyEventType = Literal[
    "daily_breakout",
    "daily_reversal",
    "daily_volume_surge",
]
HistoricalEventType = Literal[
    "daily_kline",
    "northbound_flow",
    "announcement_event",
    "dragon_tiger",
]
HistoricalEventSubtype = Literal[
    # daily_kline subtypes
    "breakout",
    "reversal",
    "volume_surge",
    "panic_oversold",
    "stat_arb_lag",
    # northbound_flow subtypes
    "northbound_surge",
    "northbound_reversal",
    # announcement_event subtypes
    "announcement_positive",
    "index_rebalance",
    # dragon_tiger subtypes
    "institution_net_buy",
]
HistoricalEventTypeInput = HistoricalEventType | HistoricalLegacyEventType
HistoricalBoard = Literal[0, 1, 2]
HistoricalDataSource = Literal["historical_eval"]
HistoricalEvaluationMode = Literal["historical"]
HistoricalDataQualityStatus = Literal["ok"]
HistoricalPaperTradeStatus = Literal[
    "completed",
    "insufficient_future_bars",
    "skipped_risk_control",
    "skipped_insufficient_cash",
    "invalid_entry_bar",
    "invalid_exit_bar",
    "invalid_hold_bar",
]
HistoricalReplayPhase = Literal["observe", "entry", "hold", "exit"]


_LEGACY_EVENT_TYPE_TO_SUBTYPE: dict[str, HistoricalEventSubtype] = {
    "daily_breakout": "breakout",
    "daily_reversal": "reversal",
    "daily_volume_surge": "volume_surge",
}


def _normalize_event_semantics_payload(raw: Any) -> Any:
    if not isinstance(raw, dict):
        return raw

    event_type = raw.get("event_type")
    event_subtype = raw.get("event_subtype")
    mapped_subtype = _LEGACY_EVENT_TYPE_TO_SUBTYPE.get(event_type)
    if mapped_subtype is None:
        return raw

    if event_subtype is not None and event_subtype != mapped_subtype:
        raise ValueError("event_subtype does not match legacy event_type")

    normalized = dict(raw)
    normalized["event_type"] = "daily_kline"
    normalized["event_subtype"] = mapped_subtype
    return normalized


class HistoricalEventQueryParams(BaseModel):
    start_date: str
    end_date: str
    as_of_date: str | None = None
    symbols: str | None = None
    event_type: HistoricalEventTypeInput | None = None
    event_subtype: HistoricalEventSubtype | None = None
    board: HistoricalBoard | None = None
    limit: int = Field(default=100, ge=1)
    offset: int = Field(default=0, ge=0)

    @model_validator(mode="before")
    @classmethod
    def _normalize_event_semantics(cls, data: Any) -> Any:
        return _normalize_event_semantics_payload(data)


class HistoricalSummaryQueryParams(BaseModel):
    start_date: str
    end_date: str
    as_of_date: str | None = None
    symbols: str | None = None
    event_type: HistoricalEventTypeInput | None = None
    event_subtype: HistoricalEventSubtype | None = None
    board: HistoricalBoard | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize_event_semantics(cls, data: Any) -> Any:
        return _normalize_event_semantics_payload(data)


class HistoricalEventListItem(BaseModel):
    event_key: str
    symbol: str
    event_type: HistoricalEventType
    event_subtype: HistoricalEventSubtype
    sector: str | None = None
    start_ts: str
    end_ts: str
    severity: float
    baseline_score: float | None = None
    lob_score: float | None = None
    baseline_status: str | None = None
    lob_status: str | None = None
    top_features: list[TopFeature] = Field(default_factory=list)
    weak_label_hit: bool | None = None
    data_quality_status: HistoricalDataQualityStatus = "ok"
    data_source: HistoricalDataSource = "historical_eval"
    evaluation_mode: HistoricalEvaluationMode = "historical"
    as_of_date: str
    detector_version: str
    parameter_hash: str

    @model_validator(mode="before")
    @classmethod
    def _normalize_event_semantics(cls, data: Any) -> Any:
        return _normalize_event_semantics_payload(data)


class HistoricalEventListResponse(BaseModel):
    items: list[HistoricalEventListItem] = Field(default_factory=list)
    total: int = 0


class HistoricalEventDetail(HistoricalEventListItem):
    trade_date: str
    replay_version: str
    source_fingerprint: str
    strategy_name: str
    strategy_action: str
    paper_trade_status: HistoricalPaperTradeStatus
    entry_date: str | None = None
    exit_date: str | None = None
    entry_price: float | None = None
    exit_price: float | None = None
    quantity: int | None = None
    holding_days: int | None = None
    gross_pnl: float | None = None
    net_pnl: float | None = None
    gross_return_bps: float | None = None
    net_return_bps: float | None = None
    max_drawdown_bps: float | None = None


class HistoricalStrategyPlan(BaseModel):
    event_key: str
    symbol: str
    operation_profile: str
    strategy_family: str
    strategy_template: str
    strategy_name: str
    action: str
    policy_hint: str
    target_position_pct: float
    entry_delay_minutes: int
    planned_holding_minutes: int
    planned_holding_trading_days: int
    expected_edge_bps: float
    confidence: float
    rationale: str


class HistoricalReplayPointSnapshot(BaseModel):
    seq_no: int
    phase: HistoricalReplayPhase
    ts: str
    reference_price: float | None = None
    low_price: float | None = None
    high_price: float | None = None
    note: str = ""


class HistoricalPaperTradeSnapshot(BaseModel):
    event_key: str
    symbol: str
    paper_trade_status: HistoricalPaperTradeStatus
    entry_date: str
    exit_date: str
    entry_price: float
    exit_price: float
    quantity: int
    holding_days: int
    gross_pnl: float
    net_pnl: float
    gross_return_bps: float
    net_return_bps: float
    max_drawdown_bps: float


class HistoricalPortfolioSnapshotResponse(BaseModel):
    event_key: str
    paper_trade_status: HistoricalPaperTradeStatus
    initial_cash: float
    allocated_cash: float
    remaining_cash: float
    position_market_value: float
    ending_equity: float
    net_pnl: float
    net_return_bps: float


class HistoricalEventDecisionResponse(BaseModel):
    event_key: str
    symbol: str
    data_source: HistoricalDataSource = "historical_eval"
    evaluation_mode: HistoricalEvaluationMode = "historical"
    as_of_date: str
    detector_version: str
    replay_version: str
    source_fingerprint: str
    paper_trade_status: HistoricalPaperTradeStatus
    strategy_plan: HistoricalStrategyPlan
    replay_path: list[HistoricalReplayPointSnapshot] = Field(default_factory=list)
    paper_trade: HistoricalPaperTradeSnapshot | None = None
    portfolio_snapshot: HistoricalPortfolioSnapshotResponse | None = None


class HistoricalSummaryScope(BaseModel):
    start_date: str
    end_date: str
    as_of_date: str
    symbols: list[str] = Field(default_factory=list)
    event_type: HistoricalEventType | None = None
    event_subtype: HistoricalEventSubtype | None = None
    board: HistoricalBoard | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize_event_semantics(cls, data: Any) -> Any:
        return _normalize_event_semantics_payload(data)


class HistoricalDashboardSummaryResponse(BaseModel):
    data_source: HistoricalDataSource = "historical_eval"
    evaluation_mode: HistoricalEvaluationMode = "historical"
    query_start_date: str
    query_end_date: str
    summary_scope: HistoricalSummaryScope
    total_events: int = 0
    covered_symbols: int = 0
    paper_trade_count: int = 0
    winning_trade_count: int = 0
    win_rate: float = 0.0
    total_net_pnl: float = 0.0
    avg_net_return_bps: float = 0.0
    max_drawdown_bps: float = 0.0
