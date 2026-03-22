from pydantic import BaseModel


class BootstrapResponse(BaseModel):
    windows: int
    generated_candidates: int
    inserted_events: int
    simulated_trades: int
    symbols: int
    message: str


class StrategyMetadataBackfillResponse(BaseModel):
    updated_trades: int
    message: str
