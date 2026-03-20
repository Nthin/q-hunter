from fastapi import APIRouter, HTTPException, status

from app.schemas.signals import EventSignalResponse
from app.services.signal_service import SignalService

router = APIRouter(prefix="/signals", tags=["signals"])
_signal_service = SignalService()


@router.get("/from-event/{event_id}", response_model=EventSignalResponse)
def get_signal_from_event(event_id: int) -> EventSignalResponse:
    signal = _signal_service.get_signal_from_event(event_id)
    if signal is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Event not found",
        )
    return signal
