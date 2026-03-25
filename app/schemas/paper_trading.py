from pydantic import BaseModel, Field

from app.schemas.strategy import StrategyPlan


class PaperTradeSnapshot(BaseModel):
    event_id: int
    symbol: str
    operation_profile: str | None = None
    strategy_family: str | None = None
    strategy_template: str | None = None
    strategy_name: str
    strategy_action: str
    policy_hint: str
    trade_status: str
    target_position_pct: float | None = None
    entry_delay_minutes: int | None = None
    planned_holding_minutes: int | None = None
    expected_edge_bps: float | None = None
    strategy_confidence: float | None = None
    strategy_rationale: str | None = None
    entry_ts: str | None = None
    exit_ts: str | None = None
    entry_price: float | None = None
    exit_price: float | None = None
    quantity: int = 0
    gross_pnl: float | None = None
    net_pnl: float | None = None
    gross_return_bps: float | None = None
    net_return_bps: float | None = None
    max_drawdown_bps: float | None = None
    execution_intent_id: int | None = None
    execution_route_target: str | None = None
    execution_intent_status: str | None = None
    execution_order_count: int | None = None
    execution_fill_count: int | None = None
    note: str | None = None


class PaperTradeReplayPointSnapshot(BaseModel):
    seq_no: int
    phase: str
    ts: str
    reference_price: float
    low_price: float | None = None
    high_price: float | None = None
    liquidity_score: float | None = None
    note: str | None = None


class PaperPortfolioSnapshotResponse(BaseModel):
    event_id: int
    symbol: str
    account_action: str
    asof_ts: str | None = None
    timeline_seq: int | None = None
    executed_quantity: int
    cash_before: float
    cash_after: float
    position_qty_before: int
    position_qty_after: int
    sellable_qty_after: int
    avg_cost_after: float | None = None
    mark_price_after: float | None = None
    position_market_value_after: float
    total_equity_after: float
    realized_pnl_delta: float
    realized_pnl_after: float
    unrealized_pnl_after: float
    position_weight_after: float
    open_position_count_after: int
    execution_account_route: str | None = None
    execution_account_key: str | None = None
    note: str | None = None


class EventDecisionResponse(BaseModel):
    event_id: int
    symbol: str
    strategy_plan: StrategyPlan | None = None
    paper_trade: PaperTradeSnapshot | None = None
    replay_path: list[PaperTradeReplayPointSnapshot] = Field(default_factory=list)
    portfolio_snapshot: PaperPortfolioSnapshotResponse | None = None
