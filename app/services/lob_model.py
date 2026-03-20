from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from app.services.data_ingest import NormalizedWindow


class LobScoreResult(BaseModel):
    score: float | None
    status: Literal["ready", "degraded", "failed"]
    message: str | None

    def __init__(self, **data):
        super().__init__(**data)
        if self.status == "ready" and self.score is None:
            raise ValueError("score must not be None when status is ready")
        if self.status in {"degraded", "failed"} and self.score is not None:
            raise ValueError("score must be None when status is degraded or failed")


class LobModelService:
    def score(self, window: NormalizedWindow) -> LobScoreResult:
        try:
            return self._score_impl(window)
        except Exception:
            return LobScoreResult(
                score=None,
                status="failed",
                message="lob scoring failed",
            )

    def _score_impl(self, window: NormalizedWindow) -> LobScoreResult:
        _ = window
        return LobScoreResult(
            score=None,
            status="degraded",
            message="not configured",
        )
