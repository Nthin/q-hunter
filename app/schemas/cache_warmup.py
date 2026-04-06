"""预缓存相关 DTO。"""
from __future__ import annotations

from pydantic import BaseModel, Field


class CacheWarmupRequest(BaseModel):
    """触发预缓存的请求体。"""
    start_date: str  # "2026-03-01"
    end_date: str  # "2026-03-31"


class CacheWarmupResponse(BaseModel):
    """预缓存进度查询响应。"""
    status: str = "idle"  # idle | running | completed | failed
    stage: str | None = None
    progress_pct: float = 0.0
    detail: dict = Field(default_factory=dict)
