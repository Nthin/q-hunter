from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from app.schemas.historical_eval import (
    HistoricalDashboardSummaryResponse,
    HistoricalEventDecisionResponse,
    HistoricalEventDetail,
    HistoricalEventListResponse,
    HistoricalEventQueryParams,
    HistoricalSummaryQueryParams,
)
from app.services.historical_eval_view_service import (
    HistoricalEvalConfigError,
    HistoricalEvalNotFoundError,
    HistoricalEvalSourceDriftError,
    HistoricalEvalViewService,
)
from app.services.historical_market_data_service import HistoricalEvalValidationError

router = APIRouter(prefix="/historical-eval", tags=["historical-eval"])
_historical_eval_service = HistoricalEvalViewService()


@router.get("/events", response_model=HistoricalEventListResponse)
def list_events(
    params: Annotated[HistoricalEventQueryParams, Depends()],
) -> HistoricalEventListResponse:
    try:
        return _historical_eval_service.list_events(params)
    except HistoricalEvalValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except HistoricalEvalConfigError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.get("/events/{event_key}", response_model=HistoricalEventDetail)
def get_event_detail(event_key: str) -> HistoricalEventDetail:
    try:
        return _historical_eval_service.get_event_detail(event_key)
    except HistoricalEvalValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except HistoricalEvalConfigError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except HistoricalEvalNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Historical event not found") from exc
    except HistoricalEvalSourceDriftError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="historical_source_drifted") from exc


@router.get("/events/{event_key}/decision", response_model=HistoricalEventDecisionResponse)
def get_event_decision(event_key: str) -> HistoricalEventDecisionResponse:
    try:
        return _historical_eval_service.get_event_decision(event_key)
    except HistoricalEvalValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except HistoricalEvalConfigError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except HistoricalEvalNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Historical event not found") from exc
    except HistoricalEvalSourceDriftError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="historical_source_drifted") from exc


@router.get("/dashboard/summary", response_model=HistoricalDashboardSummaryResponse)
def get_summary(
    params: Annotated[HistoricalSummaryQueryParams, Depends()],
) -> HistoricalDashboardSummaryResponse:
    try:
        return _historical_eval_service.get_summary(params)
    except HistoricalEvalValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except HistoricalEvalConfigError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
