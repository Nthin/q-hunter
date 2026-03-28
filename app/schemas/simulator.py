from pydantic import BaseModel, Field


class TradingModeRequest(BaseModel):
    trading_mode: str = "manual"
    auto_max_amount: float | None = None
    auto_max_daily_trades: int | None = None
    auto_max_position_pct: float | None = None


class SimulatorConfigRequest(BaseModel):
    provider: str = "gmtrade_simulator"
    base_url: str = ""
    account_id: str = ""
    api_token: str | None = None
    enabled: bool = False


class SimulatorConfigResponse(BaseModel):
    provider: str
    base_url: str
    account_id: str
    enabled: bool
    trading_mode: str = "manual"
    auto_max_amount: float | None = None
    auto_max_daily_trades: int | None = None
    auto_max_position_pct: float | None = None
    api_token_masked: str | None = None
    connection_status: str | None = None
    connection_error: str | None = None
    last_checked_at: str | None = None
    bridge_session_state: str | None = None
    bridge_session_error: str | None = None
    bridge_session_last_synced_at: str | None = None
    bridge_session_has_snapshot: bool | None = None


class SimulatorAccountSnapshotResponse(BaseModel):
    provider: str
    account_id: str
    synced_at: str
    cash: float
    available_cash: float
    market_value: float
    total_equity: float
    position_count: int
    positions: list[dict] = Field(default_factory=list)
    note: str | None = None


class SimulatorOrderSnapshotResponse(BaseModel):
    event_id: int
    symbol: str
    strategy_template: str | None = None
    operation_profile: str | None = None
    strategy_id: int | None = None
    trigger_event_type: str | None = None
    order_side: str
    order_type: str
    requested_quantity: int
    limit_price: float | None = None
    order_status: str
    provider_order_id: str | None = None
    filled_quantity: int = 0
    avg_fill_price: float | None = None
    submitted_at: str
    updated_at: str | None = None
    note: str | None = None
    quote_validation_status: str | None = None
    quote_warning: str | None = None


class SimulatorConnectionLogResponse(BaseModel):
    provider: str
    account_id: str | None = None
    action: str
    status: str
    message: str
    created_at: str


class SimulatorStateResponse(BaseModel):
    config: SimulatorConfigResponse | None = None
    account: SimulatorAccountSnapshotResponse | None = None
    trading_mode: str = "manual"


class SimulatorActionResponse(BaseModel):
    message: str
    state: SimulatorStateResponse
    order: SimulatorOrderSnapshotResponse | None = None


class SimulatorEventOrderResponse(BaseModel):
    event_id: int
    order: SimulatorOrderSnapshotResponse | None = None


class SimulatorConnectionLogListResponse(BaseModel):
    items: list[SimulatorConnectionLogResponse] = Field(default_factory=list)


class SimulatorPendingOrderResponse(BaseModel):
    event_id: int
    symbol: str
    strategy_name: str | None = None
    strategy_id: int | None = None
    order_side: str
    requested_quantity: int
    limit_price: float | None = None
    trigger_event_type: str | None = None
    created_at: str | None = None


class SimulatorPendingOrderListResponse(BaseModel):
    items: list[SimulatorPendingOrderResponse] = Field(default_factory=list)


class SimulatorOrderHistoryResponse(BaseModel):
    items: list[SimulatorOrderSnapshotResponse] = Field(default_factory=list)
