from pydantic import BaseModel, Field


class OptimizationSuggestion(BaseModel):
    type: str  # param_tune | disable_hint | regime_mismatch
    severity: str = "info"  # info | warning | critical
    title: str = ""
    description: str = ""
    suggested_value: str | None = None
    current_value: str | None = None
    dismissed: bool = False


class StrategyHealthReport(BaseModel):
    strategy_key: str
    strategy_name: str
    category: str | None = None
    health_score: float = 100.0  # 0-100
    trend: str = "stable"  # improving | stable | deteriorating
    suggestions: list[OptimizationSuggestion] = Field(default_factory=list)
    alerts_count: int = 0
    trade_count: int = 0
    win_rate: float = 0.0
    sharpe_ratio: float | None = None


class OptimizerDashboardResponse(BaseModel):
    reports: list[StrategyHealthReport] = Field(default_factory=list)
    alerts_count: int = 0
    top_issues: list[str] = Field(default_factory=list)


class ApplySuggestionRequest(BaseModel):
    suggestion_index: int = 0


class DismissSuggestionRequest(BaseModel):
    suggestion_index: int = 0
