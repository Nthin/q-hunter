from pydantic import BaseModel


class DashboardSummary(BaseModel):
    total_events: int = 0
    high_severity_events: int = 0
    covered_symbols: int = 0
    top_event_type: str | None = None
    dominant_operation_profile: str | None = None
    dominant_strategy_template: str | None = None
    dominant_template_match_count: int = 0
    dominant_template_executed_count: int = 0
    dominant_template_net_pnl: float = 0.0
    paper_trade_count: int = 0
    winning_trade_count: int = 0
    win_rate: float = 0.0
    total_net_pnl: float = 0.0
    avg_net_return_bps: float = 0.0
    max_drawdown_bps: float = 0.0
    avg_replay_phase_count: float = 0.0
    avg_holding_minutes: float = 0.0
    ending_total_equity: float = 0.0
    cash_balance: float = 0.0
    portfolio_realized_pnl: float = 0.0
    portfolio_return_rate: float = 0.0
    portfolio_max_drawdown_bps: float = 0.0
    ending_snapshot_asof_ts: str | None = None
    ending_snapshot_timeline_seq: int | None = None
    open_position_count: int = 0
    peak_open_position_count: int = 0
    strategy_hint: str
