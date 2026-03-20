from typing import Literal

from pydantic import BaseModel, Field


class TopFeature(BaseModel):
    name: str
    value: float


class EventListItem(BaseModel):
    id: int
    event_type: str
    symbol: str
    sector: str | None = None
    start_ts: str
    end_ts: str | None = None
    severity: float | None = None
    baseline_score: float | None = None
    lob_score: float | None = None
    baseline_status: str | None = None
    lob_status: str | None = None
    top_features: list[TopFeature] = Field(default_factory=list)
    weak_label_hit: bool | None = None
    data_quality_status: str | None = None


class EventDetail(EventListItem):
    pass


class EventListResponse(BaseModel):
    items: list[EventListItem] = Field(default_factory=list)
    total: int = 0


class EventQueryParams(BaseModel):
    symbol: str | None = None
    sector: str | None = None
    event_type: str | None = None
    search: str | None = Field(
        default=None,
        description="只在 symbol 与 event_type 上搜索",
    )
    severity_min: float | None = Field(
        default=None,
        description="严重度下限；仅在传入时生效",
    )
    severity_max: float | None = Field(
        default=None,
        description="严重度上限；仅在传入时生效",
    )
    start_ts: str | None = Field(
        default=None,
        description="开始时间，格式 yyyy-MM-dd HH:mm:ss（Asia/Shanghai）",
    )
    end_ts: str | None = Field(
        default=None,
        description="结束时间，格式 yyyy-MM-dd HH:mm:ss（Asia/Shanghai）",
    )
    sort_by: Literal["start_ts", "severity"] = Field(
        default="start_ts",
        description="默认按 start_ts desc",
    )
    sort_order: Literal["asc", "desc"] = Field(
        default="desc",
        description="排序方向，默认 desc",
    )
    limit: int = Field(default=100, ge=1, description="分页大小，默认 100")
    offset: int = Field(default=0, ge=0, description="分页偏移，默认 0")
