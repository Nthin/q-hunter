"""回测接口（T8-B 完整实现）。

提供以下端点：
POST   /backtests                  — 发起回测（同步执行）
GET    /backtests                  — 列表
GET    /backtests/{id}             — 详情（含运行快照字段）
GET    /backtests/{id}/trades      — 交易明细
GET    /backtests/{id}/snapshots   — 日净值快照
"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.dependencies import get_db
from app.db.models import BacktestDailySnapshot, BacktestRun, BacktestTrade
from app.schemas.backtest import (
    BacktestCreatePayload,
    BacktestDailySnapshotListResponse,
    BacktestRunDetailDTO,
    BacktestRunDTO,
    BacktestRunListResponse,
    BacktestTradeListResponse,
)
from app.services.backtest_service import BacktestEngine

router = APIRouter(prefix="/backtests", tags=["backtests"])


@router.post("", response_model=BacktestRunDetailDTO)
def create_backtest_run(
    payload: BacktestCreatePayload,
    db: Session = Depends(get_db),
) -> BacktestRunDetailDTO:
    """发起回测（同步执行，返回完整结果）。"""
    engine = BacktestEngine(db=db)
    try:
        run = engine.run_backtest(
            group_id=payload.group_id,
            start_date=payload.start_date,
            end_date=payload.end_date,
            initial_cash=payload.initial_cash,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        # run_backtest 内部已将状态置为 failed，直接返回 500
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return BacktestRunDetailDTO.model_validate(run)


@router.get("", response_model=BacktestRunListResponse)
def list_backtest_runs(db: Session = Depends(get_db)) -> BacktestRunListResponse:
    """列出所有回测运行记录（按创建时间倒序）。"""
    rows = db.query(BacktestRun).order_by(BacktestRun.created_at.desc()).all()
    items = [BacktestRunDTO.model_validate(r) for r in rows]
    return BacktestRunListResponse(items=items, total=len(items))


@router.get("/{run_id}", response_model=BacktestRunDetailDTO)
def get_backtest_run(run_id: int, db: Session = Depends(get_db)) -> BacktestRunDetailDTO:
    """获取回测详情（含运行快照字段）。"""
    run = db.get(BacktestRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"回测记录 {run_id} 不存在")
    return BacktestRunDetailDTO.model_validate(run)


@router.get("/{run_id}/trades", response_model=BacktestTradeListResponse)
def list_backtest_trades(
    run_id: int,
    db: Session = Depends(get_db),
) -> BacktestTradeListResponse:
    """获取指定回测的交易明细列表。"""
    run = db.get(BacktestRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"回测记录 {run_id} 不存在")
    trades = (
        db.query(BacktestTrade)
        .filter(BacktestTrade.run_id == run_id)
        .order_by(BacktestTrade.created_at)
        .all()
    )
    from app.schemas.backtest import BacktestTradeDTO
    items = [BacktestTradeDTO.model_validate(t) for t in trades]
    return BacktestTradeListResponse(items=items, total=len(items))


@router.get("/{run_id}/snapshots", response_model=BacktestDailySnapshotListResponse)
def list_backtest_snapshots(
    run_id: int,
    db: Session = Depends(get_db),
) -> BacktestDailySnapshotListResponse:
    """获取指定回测的日净值快照列表（按交易日升序）。"""
    run = db.get(BacktestRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"回测记录 {run_id} 不存在")
    snapshots = (
        db.query(BacktestDailySnapshot)
        .filter(BacktestDailySnapshot.run_id == run_id)
        .order_by(BacktestDailySnapshot.trade_date)
        .all()
    )
    from app.schemas.backtest import BacktestDailySnapshotDTO
    items = [BacktestDailySnapshotDTO.model_validate(s) for s in snapshots]
    return BacktestDailySnapshotListResponse(items=items, total=len(items))
