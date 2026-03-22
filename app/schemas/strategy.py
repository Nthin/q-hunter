from pydantic import BaseModel


class StrategyPlan(BaseModel):
    event_id: int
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
    expected_edge_bps: float
    confidence: float
    rationale: str
