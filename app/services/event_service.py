from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, or_, select

from app.db.base import SessionLocal
from app.db.models import EventInstance
from app.schemas.events import (
    EventDetail,
    EventListItem,
    EventListResponse,
    EventQueryParams,
    TopFeature,
)

_API_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_UTC_TZ = timezone.utc


class EventService:
    def list_events(self, params: EventQueryParams) -> EventListResponse:
        start_dt = _parse_query_datetime(params.start_ts, "start_ts")
        end_dt = _parse_query_datetime(params.end_ts, "end_ts")

        with SessionLocal() as session:
            stmt = _build_list_events_stmt(
                params=params,
                start_dt=start_dt,
                end_dt=end_dt,
            )
            total = session.execute(
                select(func.count()).select_from(stmt.subquery())
            ).scalar_one()
            stmt = _apply_sort(stmt, params).offset(params.offset).limit(params.limit)
            events = session.execute(stmt).scalars().all()

        return EventListResponse(
            items=[_to_event_list_item(event) for event in events],
            total=total,
        )

    def get_event_detail(self, event_id: int) -> EventDetail | None:
        with SessionLocal() as session:
            event = session.get(EventInstance, event_id)
            if event is None:
                return None
            return _to_event_detail(event)


def _parse_query_datetime(raw_value: str | None, field_name: str) -> datetime | None:
    if raw_value is None:
        return None

    value = raw_value.strip()
    if not value:
        return None

    try:
        local_dt = datetime.strptime(value, _API_DATETIME_FORMAT).replace(
            tzinfo=_SHANGHAI_TZ
        )
    except ValueError as exc:
        raise ValueError(f"{field_name} 格式必须为 yyyy-MM-dd HH:mm:ss") from exc

    return local_dt.astimezone(_UTC_TZ)


def _build_list_events_stmt(
    params: EventQueryParams,
    start_dt: datetime | None,
    end_dt: datetime | None,
):
    stmt = select(EventInstance)

    if params.event_type:
        event_type = params.event_type.strip()
        if event_type:
            stmt = stmt.where(EventInstance.event_type_code == event_type)

    if params.symbol:
        symbol = params.symbol.strip()
        if symbol:
            stmt = stmt.where(EventInstance.symbol == symbol)

    if params.sector:
        sector = params.sector.strip()
        if sector:
            stmt = stmt.where(EventInstance.sector == sector)

    if params.severity_min is not None:
        stmt = stmt.where(EventInstance.severity >= params.severity_min)

    if params.severity_max is not None:
        stmt = stmt.where(EventInstance.severity <= params.severity_max)

    if start_dt is not None:
        stmt = stmt.where(EventInstance.start_ts >= start_dt)

    if end_dt is not None:
        stmt = stmt.where(EventInstance.end_ts <= end_dt)

    if params.search:
        keyword = params.search.strip()
        if keyword:
            like_pattern = f"%{keyword}%"
            stmt = stmt.where(
                or_(
                    EventInstance.symbol.ilike(like_pattern),
                    EventInstance.event_type_code.ilike(like_pattern),
                )
            )

    return stmt


def _apply_sort(stmt, params: EventQueryParams):
    is_asc = params.sort_order == "asc"

    if params.sort_by == "severity":
        severity_null_rank = case((EventInstance.severity.is_(None), 1), else_=0)
        severity_order = (
            EventInstance.severity.asc() if is_asc else EventInstance.severity.desc()
        )
        start_ts_order = (
            EventInstance.start_ts.asc() if is_asc else EventInstance.start_ts.desc()
        )
        return stmt.order_by(severity_null_rank.asc(), severity_order, start_ts_order)

    start_ts_order = (
        EventInstance.start_ts.asc() if is_asc else EventInstance.start_ts.desc()
    )
    return stmt.order_by(start_ts_order)


def _format_api_datetime(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=_UTC_TZ)
    return value.astimezone(_SHANGHAI_TZ).strftime(_API_DATETIME_FORMAT)


def _format_api_datetime_optional(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _format_api_datetime(value)


def _to_top_features(raw_features: list[dict[str, object]] | None) -> list[TopFeature]:
    if not raw_features:
        return []

    features: list[TopFeature] = []
    for item in raw_features:
        name = item.get("name")
        value = item.get("value")
        if name is None or value is None:
            continue
        if not isinstance(value, int | float | str):
            continue
        try:
            features.append(TopFeature(name=str(name), value=float(value)))
        except (TypeError, ValueError):
            continue
    return features


def _to_event_list_item(event: EventInstance) -> EventListItem:
    return EventListItem(
        id=event.id,
        event_type=event.event_type_code,
        symbol=event.symbol,
        sector=event.sector,
        start_ts=_format_api_datetime(event.start_ts),
        end_ts=_format_api_datetime_optional(event.end_ts),
        severity=event.severity,
        baseline_score=event.baseline_score,
        lob_score=event.lob_score,
        baseline_status=event.baseline_status,
        lob_status=event.lob_status,
        top_features=_to_top_features(event.top_features),
        weak_label_hit=event.weak_label_hit,
        data_quality_status=event.data_quality_status,
    )


def _to_event_detail(event: EventInstance) -> EventDetail:
    return EventDetail(**_to_event_list_item(event).model_dump())
