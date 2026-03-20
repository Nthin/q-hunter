from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from app.schemas.events import EventDetail, EventListResponse, EventQueryParams
from app.services.event_service import EventService

router = APIRouter(prefix="/events", tags=["events"])
_event_service = EventService()


@router.get("", response_model=EventListResponse)
def list_events(
    params: Annotated[EventQueryParams, Depends()],
) -> EventListResponse:
    try:
        return _event_service.list_events(params)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc


@router.get("/{event_id}", response_model=EventDetail)
def get_event_detail(event_id: int) -> EventDetail:
    event = _event_service.get_event_detail(event_id)
    if event is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Event not found",
        )
    return event
