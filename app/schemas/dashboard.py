from pydantic import BaseModel


class DashboardSummary(BaseModel):
    total_events: int = 0
    high_severity_events: int = 0
    covered_symbols: int = 0
    top_event_type: str | None = None
    strategy_hint: str
