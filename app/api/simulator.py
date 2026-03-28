from fastapi import APIRouter, HTTPException, status

from app.schemas.simulator import (
    SimulatorActionResponse,
    SimulatorConnectionLogListResponse,
    SimulatorConfigRequest,
    SimulatorEventOrderResponse,
    SimulatorOrderHistoryResponse,
    SimulatorPendingOrderListResponse,
    SimulatorStateResponse,
    TradingModeRequest,
)
from app.services.myquant_status_poller import poll_once
from app.services.simulator_integration_service import SimulatorIntegrationService

router = APIRouter(prefix="/simulator", tags=["simulator"])
_service = SimulatorIntegrationService()


@router.get("/state", response_model=SimulatorStateResponse)
def get_simulator_state() -> SimulatorStateResponse:
    return _service.get_state()


@router.get("/connection-logs", response_model=SimulatorConnectionLogListResponse)
def get_simulator_connection_logs(limit: int = 10) -> SimulatorConnectionLogListResponse:
    return _service.get_connection_logs(limit=limit)


@router.get("/orders", response_model=SimulatorOrderHistoryResponse)
def get_simulator_orders(limit: int = 10) -> SimulatorOrderHistoryResponse:
    return _service.get_order_history(limit=limit)


@router.get("/events/{event_id}", response_model=SimulatorEventOrderResponse)
def get_event_simulator_order(event_id: int) -> SimulatorEventOrderResponse:
    return _service.get_event_order(event_id)


@router.post("/configure", response_model=SimulatorActionResponse)
def configure_simulator(payload: SimulatorConfigRequest) -> SimulatorActionResponse:
    try:
        return _service.configure(payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/test-connection", response_model=SimulatorActionResponse)
def test_simulator_connection() -> SimulatorActionResponse:
    try:
        return _service.test_connection()
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/sync-account", response_model=SimulatorActionResponse)
def sync_simulator_account() -> SimulatorActionResponse:
    try:
        return _service.sync_account()
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/events/{event_id}/submit", response_model=SimulatorActionResponse)
def submit_event_to_simulator(event_id: int) -> SimulatorActionResponse:
    try:
        return _service.submit_event(event_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.put("/trading-mode", response_model=SimulatorActionResponse)
def set_trading_mode(payload: TradingModeRequest) -> SimulatorActionResponse:
    try:
        return _service.set_trading_mode(payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/pending-orders", response_model=SimulatorPendingOrderListResponse)
def get_pending_orders() -> SimulatorPendingOrderListResponse:
    """Return paper trades eligible for manual confirmation."""
    return _service.get_pending_orders()


@router.post("/sync-status")
def sync_order_status() -> dict:
    """Manually trigger one round of order status sync from gmtrade bridge."""
    return poll_once()

