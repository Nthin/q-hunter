"""回测接口（T8-B 完整实现）。

提供以下端点：
POST   /backtests                  — 发起回测（异步后台执行）
GET    /backtests                  — 列表
GET    /backtests/{id}             — 详情（含运行快照字段）
GET    /backtests/{id}/trades      — 交易明细
GET    /backtests/{id}/snapshots   — 日净值快照
"""
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.dependencies import get_db
from app.db.engine import SessionLocal
from app.db.models import BacktestDailySnapshot, BacktestRun, BacktestTrade
from app.schemas.backtest import (
    BacktestCreateAcceptedResponse,
    BacktestCreatePayload,
    BacktestDailySnapshotListResponse,
    BacktestRunDetailDTO,
    BacktestRunDTO,
    BacktestRunListResponse,
    BacktestTradeListResponse,
)
from app.services.backtest_service import BacktestEngine

router = APIRouter(prefix="/backtests", tags=["backtests"])


def _build_backtest_run_dto_payload(run: BacktestRun) -> dict:
    payload = BacktestRunDTO.model_validate(run).model_dump()
    payload["initial_cash"] = (run.input_manifest or {}).get("initial_cash")
    return payload


def _build_backtest_run_detail_payload(run: BacktestRun) -> dict:
    payload = BacktestRunDetailDTO.model_validate(run).model_dump()
    payload["initial_cash"] = (run.input_manifest or {}).get("initial_cash")
    return payload


def _run_backtest_task(
    run_id: int,
    group_id: int,
    start_date: str,
    end_date: str,
    initial_cash: float,
    universe: dict | None,
) -> None:
    import logging
    logger = logging.getLogger("backtest")
    db = SessionLocal()
    try:
        engine = BacktestEngine(db=db)
        engine.run_backtest(
            group_id=group_id,
            start_date=start_date,
            end_date=end_date,
            initial_cash=initial_cash,
            run_id=run_id,
            universe=universe,
        )
    except Exception:
        logger.exception(
            "回测后台任务异常 | run_id=%s group_id=%s",
            run_id,
            group_id,
        )
        raise
    finally:
        db.close()


@router.post("", response_model=BacktestCreateAcceptedResponse, status_code=202)
def create_backtest_run(
    payload: BacktestCreatePayload,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
) -> BacktestCreateAcceptedResponse:
    """发起回测（后台异步执行，立即返回 run_id）。"""
    engine = BacktestEngine(db=db)
    try:
        run = engine.create_pending_run(
            group_id=payload.group_id,
            start_date=payload.start_date,
            end_date=payload.end_date,
            initial_cash=payload.initial_cash,
            universe=payload.universe.model_dump() if payload.universe else None,
        )
        background_tasks.add_task(
            _run_backtest_task,
            run.id,
            payload.group_id,
            payload.start_date,
            payload.end_date,
            payload.initial_cash,
            payload.universe.model_dump() if payload.universe else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return BacktestCreateAcceptedResponse(
        run_id=run.id,
        status=run.status,
        stage=run.stage,
        progress_pct=run.progress_pct,
    )


@router.get("/universe/options")
def get_backtest_universe_options(db: Session = Depends(get_db)) -> dict:
    """获取稳定版回测标的范围目录（code/name/board）。"""
    engine = BacktestEngine(db=db)
    items = engine.get_universe_catalog()
    return {"items": items, "total": len(items)}


@router.get("", response_model=BacktestRunListResponse)
def list_backtest_runs(db: Session = Depends(get_db)) -> BacktestRunListResponse:
    """列出所有回测运行记录（按创建时间倒序）。"""
    rows = db.query(BacktestRun).order_by(BacktestRun.created_at.desc()).all()
    items = [BacktestRunDTO.model_validate(_build_backtest_run_dto_payload(r)) for r in rows]
    return BacktestRunListResponse(items=items, total=len(items))


@router.get("/{run_id}", response_model=BacktestRunDetailDTO)
def get_backtest_run(run_id: int, db: Session = Depends(get_db)) -> BacktestRunDetailDTO:
    """获取回测详情（含运行快照字段）。"""
    run = db.get(BacktestRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"回测记录 {run_id} 不存在")
    return BacktestRunDetailDTO.model_validate(_build_backtest_run_detail_payload(run))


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
