"""模拟交易接口（T9 完整实现）。"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.dependencies import get_db
from app.db.models import PaperDailySnapshot, PaperPosition, PaperTrade, PaperTradingSession
from app.schemas.paper_trading import (
    PaperDailySnapshotDTO,
    PaperDailySnapshotListResponse,
    PaperPositionDTO,
    PaperPositionListResponse,
    PaperTradeDTO,
    PaperTradeListResponse,
    PaperTradingCreatePayload,
    PaperTradingExecuteDailyPayload,
    PaperTradingSessionDTO,
    PaperTradingSessionDetailDTO,
    PaperTradingSessionListResponse,
)
from app.services.paper_trading_service import PaperTradingService

router = APIRouter(prefix="/paper-trading", tags=["paper-trading"])


# ---------------------------------------------------------------------------
# 会话 CRUD
# ---------------------------------------------------------------------------


@router.post("/sessions", response_model=PaperTradingSessionDTO, status_code=201)
def create_session(
    payload: PaperTradingCreatePayload,
    db: Session = Depends(get_db),
) -> PaperTradingSessionDTO:
    """创建模拟交易会话。"""
    svc = PaperTradingService(db)
    try:
        session = svc.create_session(
            group_id=payload.group_id,
            initial_cash=payload.initial_cash,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return PaperTradingSessionDTO.model_validate(session)


@router.get("/sessions", response_model=PaperTradingSessionListResponse)
def list_sessions(
    db: Session = Depends(get_db),
) -> PaperTradingSessionListResponse:
    """列出所有模拟交易会话。"""
    rows = (
        db.query(PaperTradingSession)
        .order_by(PaperTradingSession.created_at.desc())
        .all()
    )
    items = [PaperTradingSessionDTO.model_validate(r) for r in rows]
    return PaperTradingSessionListResponse(items=items, total=len(items))


@router.get("/sessions/{session_id}", response_model=PaperTradingSessionDetailDTO)
def get_session(
    session_id: int,
    db: Session = Depends(get_db),
) -> PaperTradingSessionDetailDTO:
    """获取模拟交易会话详情（含运行快照）。"""
    session = db.get(PaperTradingSession, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"会话 {session_id} 不存在")
    return PaperTradingSessionDetailDTO.model_validate(session)


# ---------------------------------------------------------------------------
# 会话状态控制
# ---------------------------------------------------------------------------


@router.post("/sessions/{session_id}/pause", response_model=PaperTradingSessionDTO)
def pause_session(
    session_id: int,
    db: Session = Depends(get_db),
) -> PaperTradingSessionDTO:
    """暂停会话。"""
    svc = PaperTradingService(db)
    try:
        session = svc.pause_session(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return PaperTradingSessionDTO.model_validate(session)


@router.post("/sessions/{session_id}/resume", response_model=PaperTradingSessionDTO)
def resume_session(
    session_id: int,
    db: Session = Depends(get_db),
) -> PaperTradingSessionDTO:
    """恢复会话。"""
    svc = PaperTradingService(db)
    try:
        session = svc.resume_session(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return PaperTradingSessionDTO.model_validate(session)


@router.post("/sessions/{session_id}/close", response_model=PaperTradingSessionDTO)
def close_session(
    session_id: int,
    db: Session = Depends(get_db),
) -> PaperTradingSessionDTO:
    """关闭会话。"""
    svc = PaperTradingService(db)
    try:
        session = svc.close_session(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return PaperTradingSessionDTO.model_validate(session)


# ---------------------------------------------------------------------------
# 每日执行 / 同步 / 对账
# ---------------------------------------------------------------------------


@router.post("/sessions/{session_id}/execute-daily")
def execute_daily(
    session_id: int,
    payload: PaperTradingExecuteDailyPayload,
    db: Session = Depends(get_db),
) -> dict:
    """执行单日模拟交易。"""
    svc = PaperTradingService(db)
    try:
        result = svc.execute_daily(session_id, payload.trade_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return result


@router.post("/sessions/{session_id}/sync")
def sync_positions(
    session_id: int,
    db: Session = Depends(get_db),
) -> dict:
    """从 bridge 同步持仓。"""
    svc = PaperTradingService(db)
    try:
        positions = svc.sync_positions(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"synced": len(positions), "positions": positions}


@router.post("/sessions/{session_id}/reconcile")
def reconcile_orders(
    session_id: int,
    db: Session = Depends(get_db),
) -> dict:
    """对账：更新未终态订单状态。"""
    svc = PaperTradingService(db)
    try:
        updated = svc.reconcile_orders(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"updated_count": len(updated), "items": updated}


# ---------------------------------------------------------------------------
# 子资源查询
# ---------------------------------------------------------------------------


@router.get("/sessions/{session_id}/trades", response_model=PaperTradeListResponse)
def list_trades(
    session_id: int,
    db: Session = Depends(get_db),
) -> PaperTradeListResponse:
    """查询会话交易记录。"""
    rows = (
        db.query(PaperTrade)
        .filter(PaperTrade.session_id == session_id)
        .order_by(PaperTrade.created_at.desc())
        .all()
    )
    items = [PaperTradeDTO.model_validate(r) for r in rows]
    return PaperTradeListResponse(items=items, total=len(items))


@router.get(
    "/sessions/{session_id}/positions", response_model=PaperPositionListResponse
)
def list_positions(
    session_id: int,
    db: Session = Depends(get_db),
) -> PaperPositionListResponse:
    """查询会话持仓。"""
    rows = (
        db.query(PaperPosition)
        .filter(PaperPosition.session_id == session_id)
        .all()
    )
    items = [PaperPositionDTO.model_validate(r) for r in rows]
    return PaperPositionListResponse(items=items, total=len(items))


@router.get(
    "/sessions/{session_id}/snapshots",
    response_model=PaperDailySnapshotListResponse,
)
def list_daily_snapshots(
    session_id: int,
    db: Session = Depends(get_db),
) -> PaperDailySnapshotListResponse:
    """查询会话日快照。"""
    rows = (
        db.query(PaperDailySnapshot)
        .filter(PaperDailySnapshot.session_id == session_id)
        .order_by(PaperDailySnapshot.trade_date)
        .all()
    )
    items = [PaperDailySnapshotDTO.model_validate(r) for r in rows]
    return PaperDailySnapshotListResponse(items=items, total=len(items))
