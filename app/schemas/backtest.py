from pydantic import BaseModel, Field


class BacktestRunRequest(BaseModel):
    strategy_key: str
    start_date: str
    end_date: str
    symbols: list[str] | None = None
    version_id: int | None = None


class BacktestTradeRecord(BaseModel):
    symbol: str
    event_type: str
    trade_date: str
    entry_price: float | None = None
    exit_price: float | None = None
    quantity: int = 0
    net_pnl: float | None = None
    net_return_bps: float | None = None
    holding_days: int | None = None
    trade_status: str = "completed"
    source: str = "backtest"


class BacktestEquityCurvePoint(BaseModel):
    date: str
    cumulative_pnl: float


class BacktestRunResult(BaseModel):
    strategy_key: str
    strategy_name: str
    start_date: str
    end_date: str
    symbols_evaluated: list[str] = Field(default_factory=list)
    total_events: int = 0
    completed_trades: int = 0
    winning_trades: int = 0
    win_rate: float = 0.0
    total_net_pnl: float = 0.0
    avg_net_return_bps: float = 0.0
    max_drawdown_bps: float = 0.0
    sharpe_ratio: float | None = None
    trades: list[BacktestTradeRecord] = Field(default_factory=list)
    equity_curve: list[BacktestEquityCurvePoint] = Field(default_factory=list)


class BacktestHistoryItem(BaseModel):
    id: int
    strategy_key: str
    strategy_name: str
    start_date: str
    end_date: str
    total_events: int = 0
    completed_trades: int = 0
    win_rate: float = 0.0
    total_net_pnl: float = 0.0
    run_at: str


class BacktestHistoryResponse(BaseModel):
    items: list[BacktestHistoryItem] = Field(default_factory=list)
