from fastapi import APIRouter, HTTPException, status

from app.schemas.backtest import (
    BacktestHistoryResponse,
    BacktestRunRequest,
    BacktestRunResult,
)
from app.services.strategy_backtest_service import StrategyBacktestService

router = APIRouter(prefix="/backtest", tags=["backtest"])
_service = StrategyBacktestService()


@router.post("/run", response_model=BacktestRunResult)
def run_backtest(payload: BacktestRunRequest) -> BacktestRunResult:
    try:
        return _service.run(payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/history", response_model=BacktestHistoryResponse)
def get_backtest_history(limit: int = 20) -> BacktestHistoryResponse:
    return _service.get_history(limit=limit)
