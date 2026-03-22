from fastapi import APIRouter, HTTPException, status

from app.schemas.paper_trading import EventDecisionResponse
from app.services.paper_trading_service import PaperTradingService

router = APIRouter(prefix="/paper-trading", tags=["paper-trading"])
_paper_trading_service = PaperTradingService()


@router.get("/events/{event_id}", response_model=EventDecisionResponse)
def get_event_decision(event_id: int) -> EventDecisionResponse:
    decision = _paper_trading_service.get_event_decision(event_id)
    if decision is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Event not found",
        )
    return decision
