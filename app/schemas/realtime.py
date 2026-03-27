from typing import Literal

from pydantic import BaseModel, Field


RealtimeCycleStatus = Literal[
    "success",
    "partial_success",
    "no_closed_window",
    "failed",
]


class RealtimeCycleSkippedSymbol(BaseModel):
    symbol: str
    reason: str


class RealtimeLoopState(BaseModel):
    enabled: bool
    source_type: str
    symbols: list[str] = Field(default_factory=list)
    is_running: bool
    is_cycle_running: bool
    last_cycle_started_at: str | None = None
    last_cycle_finished_at: str | None = None
    last_success_at: str | None = None
    last_error: str | None = None
    last_processed_window_end_ts: int | None = None
    last_cycle_stats: dict[str, int | str | list[str] | None] | None = None


class RealtimeCycleResult(BaseModel):
    source_type: str
    polled_symbols: list[str] = Field(default_factory=list)
    accepted_symbols: list[str] = Field(default_factory=list)
    skipped_symbols: list[RealtimeCycleSkippedSymbol] = Field(default_factory=list)
    ticks: int = 0
    windows: int = 0
    candidates: int = 0
    inserted_events: int = 0
    orchestration_runs: int = 0
    execution_runs: int = 0
    downstream_failed_events: int = 0
    cycle_status: RealtimeCycleStatus
    error: str | None = None


class RunOnceResponse(BaseModel):
    state: RealtimeLoopState
    cycle_result: RealtimeCycleResult
