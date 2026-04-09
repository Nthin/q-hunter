"""模拟交易接口（T9 完整实现）。"""
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.dependencies import get_db
from app.db.models import PaperDailySnapshot, PaperPosition, PaperTrade, PaperTradingSession, StrategyGroup
from app.schemas.paper_trading import (
    PaperDecisionSignalSnapshotDTO,
    PaperDailySnapshotDTO,
    PaperDailySnapshotListResponse,
    PaperPositionDTO,
    PaperPositionListResponse,
    PaperTradeDTO,
    PaperTradeDecisionSnapshotDTO,
    PaperTradeListResponse,
    PaperTradingCreatePayload,
    PaperTradingExecuteDailyPayload,
    PaperTradingExecuteIntradayPayload,
    PaperTradingIntradayRuntimeDTO,
    PaperTradingIntradayRuntimePayload,
    PaperTradingSessionDTO,
    PaperTradingSessionDetailDTO,
    PaperTradingSessionListResponse,
)
from app.services.decision_snapshot_helper import (
    build_decision_snapshot_payload,
    find_trade_decision_snapshot,
)
from app.domain.strategies.registry import get_registry
from app.services.paper_trading_scheduler import (
    get_paper_trading_scheduler,
    set_paper_trading_intraday_enabled,
)
from app.services.paper_trading_service import (
    PaperTradingService,
    derive_trade_pnl_from_snapshot,
    extract_trade_execution_outcome,
)

router = APIRouter(prefix="/paper-trading", tags=["paper-trading"])
logger = logging.getLogger(__name__)
_CST = ZoneInfo("Asia/Shanghai")


def _derive_trade_pnl(trade: PaperTrade) -> tuple[float | None, float | None]:
    return derive_trade_pnl_from_snapshot(trade)


def _extract_trade_rejection_reason(trade: PaperTrade) -> str | None:
    extra = trade.extra if isinstance(trade.extra, dict) else {}
    return (
        extra.get("rejection_reason")
        or extra.get("submission_error")
    )


def _is_market_session(now_cst: datetime) -> bool:
    current = now_cst.timetz().replace(tzinfo=None)
    return (
        (current.hour > 9 or (current.hour == 9 and current.minute >= 30))
        and (current.hour < 11 or (current.hour == 11 and current.minute <= 30))
    ) or (
        (current.hour > 13 or (current.hour == 13 and current.minute >= 0))
        and (current.hour < 15 or (current.hour == 15 and current.minute == 0))
    )


def _session_dto_with_group_name(session: PaperTradingSession, db) -> PaperTradingSessionDTO:
    dto = PaperTradingSessionDTO.model_validate(session)
    updates = _build_session_equity_metrics(session, db)
    group = db.get(StrategyGroup, session.group_id)
    if group:
        return dto.model_copy(update={**updates, "group_name": group.name})
    return dto.model_copy(update=updates)


def _build_session_equity_metrics(
        session: PaperTradingSession,
        db: Session,
) -> dict[str, float | int]:
    """统一会话权益聚合口径。"""
    positions = (
        db.query(PaperPosition)
        .filter(
            PaperPosition.session_id == session.id,
            PaperPosition.quantity > 0,
        )
        .all()
    )
    total_market_value = sum(p.market_value or 0 for p in positions)
    return {
        "market_value": total_market_value,
        "available_cash": session.current_cash,
        "current_equity": session.current_cash + total_market_value,
        "position_count": len(positions),
    }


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
            max_loss_budget=payload.max_loss_budget,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # 创建后立即执行一次日任务；失败不影响 session 创建
    trade_date = datetime.now(_CST).date().isoformat()
    now_cst = datetime.now(_CST)
    if _is_market_session(now_cst):
        input_manifest = dict(session.input_manifest or {})
        input_manifest["initial_execute_skipped_reason"] = "盘中创建会话，跳过自动 execute_daily"
        input_manifest["initial_execute_trade_date"] = trade_date
        session.input_manifest = input_manifest
        db.commit()
        db.refresh(session)
    else:
        try:
            svc.execute_daily(session.id, trade_date)
            db.refresh(session)
        except Exception as exc:
            logger.exception(
                "paper session initial execute_daily failed: session_id=%s trade_date=%s err=%s",
                session.id,
                trade_date,
                exc,
            )
            input_manifest = dict(session.input_manifest or {})
            input_manifest["initial_execute_error"] = str(exc)
            input_manifest["initial_execute_trade_date"] = trade_date
            session.input_manifest = input_manifest
            db.commit()
            db.refresh(session)

    return _session_dto_with_group_name(session, db)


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
    items = [_session_dto_with_group_name(r, db) for r in rows]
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
    dto = PaperTradingSessionDetailDTO.model_validate(session)
    updates = _build_session_equity_metrics(session, db)
    group = db.get(StrategyGroup, session.group_id)
    if group:
        return dto.model_copy(update={**updates, "group_name": group.name})
    return dto.model_copy(update=updates)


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
    return _session_dto_with_group_name(session, db)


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
    return _session_dto_with_group_name(session, db)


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
    return _session_dto_with_group_name(session, db)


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


@router.post("/sessions/{session_id}/execute-intraday")
def execute_intraday(
        session_id: int,
        payload: PaperTradingExecuteIntradayPayload,
        db: Session = Depends(get_db),
) -> dict:
    """执行一次盘中模拟交易评估。"""
    svc = PaperTradingService(db)
    try:
        result = svc.execute_intraday(session_id, force=payload.force, now_cst=payload.now_cst)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return result


@router.get("/intraday/runtime", response_model=PaperTradingIntradayRuntimeDTO)
def get_intraday_runtime() -> PaperTradingIntradayRuntimeDTO:
    scheduler = get_paper_trading_scheduler()
    runtime_enabled = scheduler.intraday_enabled if scheduler else False
    from app.core.config import settings

    return PaperTradingIntradayRuntimeDTO(
        runtime_enabled=runtime_enabled,
        config_enabled=settings.paper_trading_intraday_enabled,
        interval_seconds=settings.paper_trading_intraday_interval_seconds,
    )


@router.post("/intraday/runtime", response_model=PaperTradingIntradayRuntimeDTO)
def set_intraday_runtime(
        payload: PaperTradingIntradayRuntimePayload,
) -> PaperTradingIntradayRuntimeDTO:
    from app.core.config import settings

    runtime_enabled = set_paper_trading_intraday_enabled(payload.enabled)
    return PaperTradingIntradayRuntimeDTO(
        runtime_enabled=runtime_enabled,
        config_enabled=settings.paper_trading_intraday_enabled,
        interval_seconds=settings.paper_trading_intraday_interval_seconds,
    )


@router.post("/intraday/execute")
def execute_intraday_active_session(
        payload: PaperTradingExecuteIntradayPayload,
        db: Session = Depends(get_db),
) -> dict:
    active_sessions = (
        db.query(PaperTradingSession)
        .filter(PaperTradingSession.status == "active")
        .order_by(PaperTradingSession.created_at.asc())
        .all()
    )
    if not active_sessions:
        raise HTTPException(status_code=400, detail="当前无 active 模拟交易会话")
    if len(active_sessions) > 1:
        raise HTTPException(status_code=400, detail="存在多个 active 模拟交易会话，请先收敛为单 active 会话")
    svc = PaperTradingService(db)
    try:
        return svc.execute_intraday(active_sessions[0].id, force=payload.force, now_cst=payload.now_cst)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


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
    items = []
    registry = get_registry()
    for trade in rows:
        gross_pnl, net_pnl = _derive_trade_pnl(trade)
        outcome = extract_trade_execution_outcome(trade)
        ord_rej_reason = outcome.get("ord_rej_reason")
        normalized_ord_rej_reason = None
        if ord_rej_reason is not None:
            try:
                normalized_ord_rej_reason = int(ord_rej_reason)
            except (TypeError, ValueError):
                normalized_ord_rej_reason = None
        code = getattr(trade, "trigger_strategy_code", None)
        trigger_strategy_name = None
        if code:
            meta = registry.get_meta(code)
            if meta:
                trigger_strategy_name = meta.name
        dto = PaperTradeDTO.model_validate(trade)
        items.append(
            dto.model_copy(
                update={
                    "gross_pnl": gross_pnl,
                    "net_pnl": net_pnl,
                    "rejection_reason": outcome.get("rejection_reason") or _extract_trade_rejection_reason(trade),
                    "rejection_category": outcome.get("rejection_category"),
                    "recommended_action": outcome.get("recommended_action"),
                    "ord_rej_reason": normalized_ord_rej_reason,
                    "ord_rej_reason_detail": outcome.get("ord_rej_reason_detail"),
                    "trigger_strategy_name": trigger_strategy_name,
                }
            )
        )
    return PaperTradeListResponse(items=items, total=len(items))


@router.get(
    "/sessions/{session_id}/trades/{trade_id}/decision-snapshot",
    response_model=PaperTradeDecisionSnapshotDTO,
)
def get_trade_decision_snapshot(
        session_id: int,
        trade_id: int,
        db: Session = Depends(get_db),
) -> PaperTradeDecisionSnapshotDTO:
    """获取单笔模拟交易决策快照。优先 linked_trade_id，历史数据回退按 symbol+交易日匹配。"""
    session = db.get(PaperTradingSession, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"会话 {session_id} 不存在")

    trade = (
        db.query(PaperTrade)
        .filter(
            PaperTrade.id == trade_id,
            PaperTrade.session_id == session_id,
        )
        .first()
    )
    if trade is None:
        raise HTTPException(status_code=404, detail=f"交易记录 {trade_id} 不存在")

    decision = find_trade_decision_snapshot(
        db,
        context_type="paper_trading",
        context_id=session_id,
        trade_id=trade_id,
        symbol=trade.symbol,
        trade_time_candidates=[trade.submitted_at, trade.filled_at, trade.created_at],
    )

    if decision is None:
        raise HTTPException(status_code=404, detail="未找到该交易对应的决策快照")

    payload = build_decision_snapshot_payload(
        decision,
        signal_dto_cls=PaperDecisionSignalSnapshotDTO,
        include_detail=True,
    )
    return PaperTradeDecisionSnapshotDTO(
        trade_id=trade.id,
        **payload,
    )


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
        .filter(
            PaperPosition.session_id == session_id,
            PaperPosition.quantity > 0,
        )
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
