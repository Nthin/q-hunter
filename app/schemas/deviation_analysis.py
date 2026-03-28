from pydantic import BaseModel, Field


class DeviationScatterPoint(BaseModel):
    strategy_key: str
    strategy_name: str
    category: str | None = None
    expected_bps: float | None = None
    actual_bps: float = 0.0
    deviation_bps: float = 0.0
    deviation_pct: float | None = None
    trade_count: int = 0


class DeviationAttributionItem(BaseModel):
    factor_name: str
    contribution_pct: float = 0.0
    description: str = ""


class DeviationSummaryStats(BaseModel):
    avg_deviation_bps: float = 0.0
    max_positive_deviation_key: str | None = None
    max_positive_deviation_bps: float = 0.0
    max_negative_deviation_key: str | None = None
    max_negative_deviation_bps: float = 0.0
    strategies_with_expected: int = 0
    strategies_total: int = 0


class DeviationAnalysisResponse(BaseModel):
    scatter_points: list[DeviationScatterPoint] = Field(default_factory=list)
    summary: DeviationSummaryStats = Field(default_factory=DeviationSummaryStats)


class DeviationDetailResponse(BaseModel):
    strategy_key: str
    strategy_name: str
    expected_bps: float | None = None
    actual_bps: float = 0.0
    deviation_bps: float = 0.0
    attributions: list[DeviationAttributionItem] = Field(default_factory=list)
    recent_trades_pnl: list[float] = Field(default_factory=list)
    trend: str = "stable"


class ExpectedReturnUpdate(BaseModel):
    expected_return_bps: float
