from pydantic import BaseModel, Field


class StrategyPerformanceSummary(BaseModel):
    strategy_key: str
    strategy_name: str
    strategy_family: str | None = None
    category: str | None = None
    total_pnl: float = 0.0
    win_rate: float = 0.0
    max_drawdown_bps: float = 0.0
    sharpe_ratio: float | None = None
    avg_holding_minutes: float | None = None
    trade_count: int = 0
    last_trade_at: str | None = None


class StrategyPerformanceListResponse(BaseModel):
    items: list[StrategyPerformanceSummary] = Field(default_factory=list)


class EquityCurvePoint(BaseModel):
    date: str
    cumulative_pnl: float


class TradeDetail(BaseModel):
    trade_id: int
    event_id: int
    symbol: str
    strategy_name: str
    trade_status: str
    entry_ts: str | None = None
    exit_ts: str | None = None
    entry_price: float | None = None
    exit_price: float | None = None
    quantity: int = 0
    gross_pnl: float | None = None
    net_pnl: float | None = None
    net_return_bps: float | None = None
    holding_minutes: float | None = None


class StrategyPerformanceDetailResponse(BaseModel):
    summary: StrategyPerformanceSummary
    equity_curve: list[EquityCurvePoint] = Field(default_factory=list)
    trades: list[TradeDetail] = Field(default_factory=list)


class StrategyTradeListResponse(BaseModel):
    items: list[TradeDetail] = Field(default_factory=list)
    total: int = 0


class StrategyCompareRequest(BaseModel):
    strategy_keys: list[str]
    start_date: str | None = None
    end_date: str | None = None


class RadarDimension(BaseModel):
    label: str
    value: float


class StrategyCompareItem(BaseModel):
    strategy_key: str
    strategy_name: str
    total_pnl: float = 0.0
    win_rate: float = 0.0
    max_drawdown_bps: float = 0.0
    sharpe_ratio: float | None = None
    trade_count: int = 0
    radar: list[RadarDimension] = Field(default_factory=list)


class StrategyCompareResponse(BaseModel):
    items: list[StrategyCompareItem] = Field(default_factory=list)
