"""回测接口（T8-B 完整实现）。

提供以下端点：
POST   /backtests                  — 发起回测（异步后台执行）
GET    /backtests                  — 列表
GET    /backtests/{id}             — 详情（含运行快照字段）
GET    /backtests/{id}/trades      — 交易明细
GET    /backtests/{id}/trades/{trade_id}/decision-snapshot — 单笔交易决策快照
GET    /backtests/{id}/snapshots   — 日净值快照
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.dependencies import get_db
from app.db.models import (
    BacktestDailySnapshot,
    BacktestRun,
    BacktestTrade,
    DecisionSnapshot,
    EventScoreSnapshot,
    RunQueryRecord,
    StrategyGroup,
)
from app.schemas.backtest import (
    BacktestCreateAcceptedResponse,
    BacktestCreatePayload,
    BacktestDailySnapshotListResponse,
    BacktestDecisionSnapshotDTO,
    BacktestRunDetailDTO,
    BacktestRunDTO,
    BacktestRunListResponse,
    BacktestTradeListResponse,
    DecisionSignalSnapshotDTO,
)
from app.services.backtest_runtime import enqueue_backtest_run
from app.services.backtest_service import BacktestEngine
from app.services.decision_snapshot_helper import (
    build_decision_snapshot_payload,
    find_trade_decision_snapshot,
)
from app.domain.strategies.registry import get_registry

router = APIRouter(prefix="/backtests", tags=["backtests"])


def format_backtest_validation_error(errors: list[dict[str, object]]) -> str:
    first_error = errors[0] if errors else {}
    loc = tuple(first_error.get("loc") or ())
    msg = str(first_error.get("msg") or "").strip()

    if loc == ("universe",) and first_error.get("type") == "missing":
        return "回测仅支持自选股票列表"
    if loc == ("universe", "scope"):
        return "回测仅支持自选股票列表"
    if loc in {("start_date",), ("end_date",)}:
        return "回测日期格式必须为 YYYY-MM-DD"
    return msg or "回测请求参数不合法"


def _build_backtest_run_dto_payload(run: BacktestRun, db=None) -> dict:
    payload = BacktestRunDTO.model_validate(run).model_dump()
    payload["initial_cash"] = (run.input_manifest or {}).get("initial_cash")
    if db is not None:
        group = db.get(StrategyGroup, run.group_id)
        if group:
            payload["group_name"] = group.name
    return payload


def _build_backtest_run_detail_payload(run: BacktestRun, db=None) -> dict:
    payload = BacktestRunDetailDTO.model_validate(run).model_dump()
    payload["initial_cash"] = (run.input_manifest or {}).get("initial_cash")
    if db is not None:
        group = db.get(StrategyGroup, run.group_id)
        if group:
            payload["group_name"] = group.name
    return payload


@router.post("", response_model=BacktestCreateAcceptedResponse, status_code=202)
def create_backtest_run(
    payload: BacktestCreatePayload,
    db: Session = Depends(get_db),
) -> BacktestCreateAcceptedResponse:
    """发起回测（后台异步执行，立即返回 run_id）。"""
    engine = BacktestEngine(db=db)
    universe = payload.universe.model_dump()
    try:
        run = engine.create_pending_run(
            group_id=payload.group_id,
            start_date=payload.start_date,
            end_date=payload.end_date,
            initial_cash=payload.initial_cash,
            universe=universe,
        )
        enqueue_backtest_run(
            run_id=run.id,
            group_id=payload.group_id,
            start_date=payload.start_date,
            end_date=payload.end_date,
            initial_cash=payload.initial_cash,
            universe=universe,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"回测任务启动失败: {exc}") from exc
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
    items = [
        BacktestRunDTO.model_validate(_build_backtest_run_dto_payload(r, db))
        for r in rows
    ]
    return BacktestRunListResponse(items=items, total=len(items))


@router.get("/{run_id}", response_model=BacktestRunDetailDTO)
def get_backtest_run(
    run_id: int, db: Session = Depends(get_db)
) -> BacktestRunDetailDTO:
    """获取回测详情（含运行快照字段）。"""
    run = db.get(BacktestRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"回测记录 {run_id} 不存在")
    return BacktestRunDetailDTO.model_validate(
        _build_backtest_run_detail_payload(run, db)
    )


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

    registry = get_registry()
    items = []
    for t in trades:
        data = BacktestTradeDTO.model_validate(t).model_dump()
        code = data.get("trigger_strategy_code")
        if code:
            meta = registry.get_meta(code)
            if meta:
                data["trigger_strategy_name"] = meta.name
        items.append(BacktestTradeDTO.model_validate(data))
    return BacktestTradeListResponse(items=items, total=len(items))


@router.get(
    "/{run_id}/trades/{trade_id}/decision-snapshot",
    response_model=BacktestDecisionSnapshotDTO,
)
def get_backtest_trade_decision_snapshot(
    run_id: int,
    trade_id: int,
    db: Session = Depends(get_db),
) -> BacktestDecisionSnapshotDTO:
    """获取单笔回测交易对应的决策快照。优先 linked_trade_id，历史数据回退按 symbol+交易日匹配。"""
    run = db.get(BacktestRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"回测记录 {run_id} 不存在")

    trade = (
        db.query(BacktestTrade)
        .filter(
            BacktestTrade.id == trade_id,
            BacktestTrade.run_id == run_id,
        )
        .first()
    )
    if trade is None:
        raise HTTPException(status_code=404, detail=f"交易记录 {trade_id} 不存在")

    if trade.direction == "sell":
        trade_time_candidates = [trade.exit_time, trade.entry_time, trade.created_at]
    else:
        trade_time_candidates = [trade.entry_time, trade.exit_time, trade.created_at]

    decision = find_trade_decision_snapshot(
        db,
        context_type="backtest",
        context_id=run_id,
        trade_id=trade_id,
        symbol=trade.symbol,
        trade_time_candidates=trade_time_candidates,
    )

    if decision is None:
        raise HTTPException(status_code=404, detail="未找到该交易对应的决策快照")

    payload = build_decision_snapshot_payload(
        decision,
        signal_dto_cls=DecisionSignalSnapshotDTO,
    )
    return BacktestDecisionSnapshotDTO(
        trade_id=trade.id,
        **payload,
    )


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


@router.delete("/{run_id}", status_code=204)
def delete_backtest_run(run_id: int, db: Session = Depends(get_db)) -> None:
    """删除单条回测记录及其所有子表数据。"""
    run = db.get(BacktestRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"回测记录 {run_id} 不存在")

    db.query(BacktestTrade).filter(BacktestTrade.run_id == run_id).delete(
        synchronize_session=False
    )
    db.query(BacktestDailySnapshot).filter(
        BacktestDailySnapshot.run_id == run_id
    ).delete(synchronize_session=False)
    db.query(DecisionSnapshot).filter(
        DecisionSnapshot.context_type == "backtest",
        DecisionSnapshot.context_id == run_id,
    ).delete(synchronize_session=False)
    db.query(RunQueryRecord).filter(
        RunQueryRecord.context_type == "backtest",
        RunQueryRecord.context_id == run_id,
    ).delete(synchronize_session=False)
    db.query(EventScoreSnapshot).filter(
        EventScoreSnapshot.context_type == "backtest",
        EventScoreSnapshot.context_id == run_id,
    ).delete(synchronize_session=False)

    db.delete(run)
    db.commit()
