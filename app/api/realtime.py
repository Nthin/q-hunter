from fastapi import APIRouter, HTTPException, status

from app.schemas.realtime import RealtimeLoopState, RunOnceResponse
from app.services.realtime_loop_service import (
    RealtimeLoopConfigError,
    RealtimeLoopConflictError,
    RealtimeLoopService,
)

router = APIRouter(prefix="/realtime", tags=["realtime"])
_realtime_loop_service = RealtimeLoopService()


@router.get("/state", response_model=RealtimeLoopState)
def get_state() -> RealtimeLoopState:
    return _realtime_loop_service.get_state()


@router.post("/start", response_model=RealtimeLoopState)
def start() -> RealtimeLoopState:
    try:
        return _realtime_loop_service.start()
    except RealtimeLoopConfigError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.post("/stop", response_model=RealtimeLoopState)
def stop() -> RealtimeLoopState:
    return _realtime_loop_service.stop()


@router.post("/run-once", response_model=RunOnceResponse)
def run_once() -> RunOnceResponse:
    try:
        return _realtime_loop_service.run_once()
    except RealtimeLoopConfigError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RealtimeLoopConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
