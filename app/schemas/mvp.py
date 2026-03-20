from pydantic import BaseModel


class BootstrapResponse(BaseModel):
    windows: int
    generated_candidates: int
    inserted_events: int
    symbols: int
    message: str
