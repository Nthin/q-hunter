"""模拟交易接口（T9 完整实现）。"""

import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.dependencies import get_db
from app.db.models import (
    PaperDailySnapshot,
    PaperPosition,
    DecisionSnapshot,
    PaperTrade,
    PaperTradeAttribution,
    PaperTradingSession,
    StrategyGroup,
)
from app.schemas.paper_trading import (
    ComparisonResponseDTO,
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
    StrategyAttributionCoverageDTO,
    StrategyAttributionDailyResponseDTO,
    StrategyAttributionDailyRowDTO,
    StrategyAttributionKpiDTO,
    StrategyAttributionResponseDTO,
    SweepConfigPayload,
    SweepDepositAdjustPayload,
    SweepDisablePayload,
    SweepEnablePayload,
    SweepEpochResetPayload,
    SweepRealizationForceClosePayload,
    SweepReconcileCapitalPayload,
    SweepSettlePayload,
    SweepWithdrawCancelPayload,
    SweepWithdrawConfirmPayload,
    SweepWithdrawRequestPayload,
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
from app.services.paper_trading_accounting import (
    get_trade_execution_fees,
    normalize_bridge_account_snapshot,
)
from app.services.display_status import (
    age_seconds,
    build_bridge_statuses,
    build_scheduler_status,
    combine_status,
    now_cst,
    parse_datetime,
    status_item,
)
from app.services.paper_trading_service import (
    PaperTradingService,
    estimate_sellable_quantity_from_trade_log,
    derive_trade_pnl_from_snapshot,
    extract_trade_execution_outcome,
)

router = APIRouter(prefix="/paper-trading", tags=["paper-trading"])
logger = logging.getLogger(__name__)
_CST = ZoneInfo("Asia/Shanghai")


def _derive_trade_pnl(trade: PaperTrade) -> tuple[float | None, float | None]:
    return derive_trade_pnl_from_snapshot(trade)


def _is_market_session(now_cst: datetime) -> bool:
    current = now_cst.timetz().replace(tzinfo=None)
    return (
        (current.hour > 9 or (current.hour == 9 and current.minute >= 30))
        and (current.hour < 11 or (current.hour == 11 and current.minute <= 30))
    ) or (
        (current.hour > 13 or (current.hour == 13 and current.minute >= 0))
        and (current.hour < 15 or (current.hour == 15 and current.minute == 0))
    )


def _build_paper_trade_decision_snapshot_dto(
    trade: PaperTrade,
    decision: DecisionSnapshot,
) -> PaperTradeDecisionSnapshotDTO:
    payload = build_decision_snapshot_payload(
        decision,
        signal_dto_cls=PaperDecisionSignalSnapshotDTO,
        include_detail=True,
    )
    # 入场行可被同一 lot 的后续退出更新；卖单必须展示自己的逐笔审计。
    time_stop = trade.extra.get("time_stop") if isinstance(trade.extra, dict) else None
    if trade.direction == "sell" and isinstance(time_stop, dict):
        payload["detail"] = {
            **payload["detail"],
            "time_stop": {**time_stop, "entry_decision_id": decision.id},
        }
    return PaperTradeDecisionSnapshotDTO(
        trade_id=trade.id,
        **payload,
    )


def _session_dto_with_group_name(
    session: PaperTradingSession, db
) -> PaperTradingSessionDTO:
    dto = PaperTradingSessionDTO.model_validate(session)
    updates = _build_session_equity_metrics(session, db)
    group = db.get(StrategyGroup, session.group_id)
    if group:
        return dto.model_copy(update={**updates, "group_name": group.name})
    return dto.model_copy(update=updates)


def _build_session_equity_metrics(
    session: PaperTradingSession,
    db: Session,
) -> dict[str, Any]:
    """统一会话权益聚合口径，并显式区分未调整权益变化、资金流调整累计损益与可裁决收益。"""
    positions = (
        db.query(PaperPosition)
        .filter(
            PaperPosition.session_id == session.id,
            PaperPosition.quantity > 0,
        )
        .all()
    )
    total_market_value = sum(p.market_value or 0 for p in positions)
    floating_pnl = sum(p.unrealized_pnl or 0 for p in positions)
    terminal_account = {}
    if isinstance(session.metrics_json, dict):
        terminal_account = session.metrics_json.get("terminal_account") or {}
    available_cash = float(terminal_account.get("available_cash", session.current_cash))
    total_assets = float(
        terminal_account.get("total_assets", available_cash + total_market_value)
    )
    daily_values = [
        float(snapshot.portfolio_value)
        for snapshot in (
            db.query(PaperDailySnapshot)
            .filter(PaperDailySnapshot.session_id == session.id)
            .order_by(PaperDailySnapshot.trade_date.asc())
            .all()
        )
        if snapshot.portfolio_value is not None and snapshot.portfolio_value > 0
    ]
    if total_assets > 0 and (not daily_values or daily_values[-1] != total_assets):
        daily_values.append(total_assets)
    baseline = float(session.baseline_equity or 0)
    manifest = session.input_manifest if isinstance(session.input_manifest, dict) else {}
    capital_events = [
        ev for ev in (manifest.get("capital_events") or []) if isinstance(ev, dict)
    ]

    ledger = None
    if session.status in {"active", "paused"} or capital_events:
        try:
            from app.services.paper_trading_sweep import (
                ProfitSweepService,
                net_withdrawn_total,
                reinvested_withdrawn_total_of,
            )

            ledger = ProfitSweepService(db).get_ledger()
        except Exception:  # noqa: BLE001 — 精简测试环境可能未建 sweep 表
            ledger = None

    principal = float(ledger.principal) if ledger is not None else baseline
    gross_withdrawn = float(ledger.withdrawn_total) if ledger is not None else 0.0
    reinvested_withdrawn = (
        float(reinvested_withdrawn_total_of(ledger)) if ledger is not None else 0.0
    )
    net_withdrawn = float(net_withdrawn_total(ledger)) if ledger is not None else 0.0
    adjusted_equity = (
        round(total_assets + net_withdrawn, 2) if ledger is not None else None
    )
    cash_flow_adjusted_pnl = (
        round(total_assets + net_withdrawn - principal, 2)
        if (ledger is not None and principal > 0)
        else None
    )
    has_external_cash_flows = bool(
        capital_events or gross_withdrawn > 0.0 or reinvested_withdrawn > 0.0
    )

    if has_external_cash_flows:
        unadjusted_return = None
        unadjusted_max_drawdown = None
        cash_flow_adjustment = "pnl_exact_return_unadjusted"
        return_comparable = False
        drawdown_comparable = False
        caution = (
            "会话含已登记外部入金/返投或场外提现：请以 cash_flow_adjusted_pnl"
            "（当前权益+净外提-本金）衡量累计经济损益，切勿以当日账面浮亏替代累计损益；"
            "跨外部现金流的百分比收益率与回撤不可直接对比，已置空。"
        )
    else:
        unadjusted_return = (
            (total_assets - baseline) / baseline
            if baseline > 0 and total_assets > 0
            else None
        )
        peak = daily_values[0] if daily_values else None
        calc_max_dd = 0.0
        if peak is not None:
            for value in daily_values:
                peak = max(peak, value)
                if peak > 0:
                    calc_max_dd = max(calc_max_dd, (peak - value) / peak)
        unadjusted_max_drawdown = calc_max_dd if daily_values else None
        cash_flow_adjustment = (
            "net_withdrawn_adjusted" if ledger is not None else "not_available"
        )
        return_comparable = True
        drawdown_comparable = True
        caution = (
            "未纳入 Sweep/其他入出金时，不得把 unadjusted 指标作为经济净收益或真实回撤裁决。"
        )

    equity_metrics = {
        "schema_version": 2,
        "basis": "daily_snapshots_plus_current_terminal_equity",
        "cash_flow_adjustment": cash_flow_adjustment,
        "withdrawals_included": ledger is not None,
        "has_external_cash_flows": has_external_cash_flows,
        "return_comparable": return_comparable,
        "drawdown_comparable": drawdown_comparable,
        "principal": principal if principal > 0 else None,
        "gross_withdrawn_total": gross_withdrawn if ledger is not None else None,
        "reinvested_withdrawn_total": (
            reinvested_withdrawn if ledger is not None else None
        ),
        "net_withdrawn_total": net_withdrawn if ledger is not None else None,
        "adjusted_equity": adjusted_equity,
        "cash_flow_adjusted_pnl": cash_flow_adjusted_pnl,
        "capital_event_count": len(capital_events),
        "fee_coverage": "see_trade_execution_fees",
        "unadjusted_total_return": unadjusted_return,
        "unadjusted_max_drawdown": unadjusted_max_drawdown,
        "equity_points": len(daily_values),
        "caution": caution,
    }
    return {
        "market_value": total_market_value,
        "available_cash": available_cash,
        "current_equity": total_assets,
        "floating_pnl": floating_pnl,
        "position_count": len(positions),
        "equity_metrics": equity_metrics,
    }


# ---------------------------------------------------------------------------
# 多策略组对比（任务 #6 - B 部分）
# ---------------------------------------------------------------------------


def _parse_int_csv(raw: str | None, *, field_name: str) -> list[int]:
    """逗号分隔字符串 → list[int]，过滤空白；非法值抛 ValueError。"""
    if raw is None:
        return []
    parts = [p.strip() for p in raw.split(",") if p and p.strip()]
    if not parts:
        return []
    out: list[int] = []
    for p in parts:
        try:
            out.append(int(p))
        except ValueError as exc:
            raise ValueError(f"{field_name} 包含非法整数 {p!r}") from exc
    return out


@router.get("/comparison/sessions", response_model=ComparisonResponseDTO)
def compare_sessions(
    session_ids: str = Query(
        ..., description="逗号分隔的 session_id 列表，例如 '1,2,3'"
    ),
    include_closed: bool = Query(
        False, description="是否包含 closed session（默认 false）"
    ),
    normalize: str = Query(
        "relative",
        description="归一化模式：relative（默认，按 baseline_equity 归一化）/ absolute（保持绝对净值）",
    ),
    db: Session = Depends(get_db),
) -> ComparisonResponseDTO:
    """跨 session 净值对比 + KPI 排名。"""
    try:
        ids = _parse_int_csv(session_ids, field_name="session_ids")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not ids:
        raise HTTPException(status_code=422, detail="session_ids 不能为空")
    svc = PaperTradingService(db)
    try:
        return svc.comparison.compare_sessions(
            ids,
            normalize=normalize,
            include_closed=include_closed,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/comparison/groups", response_model=ComparisonResponseDTO)
def compare_groups(
    group_ids: str = Query(..., description="逗号分隔的 group_id 列表，例如 '1,2,3'"),
    include_closed: bool = Query(
        False, description="是否包含 closed session（默认 false）"
    ),
    normalize: str = Query(
        "relative",
        description="归一化模式：relative（默认）/ absolute",
    ),
    db: Session = Depends(get_db),
) -> ComparisonResponseDTO:
    """按 group_id 解析为 session 后跨 group 对比。"""
    try:
        ids = _parse_int_csv(group_ids, field_name="group_ids")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not ids:
        raise HTTPException(status_code=422, detail="group_ids 不能为空")
    svc = PaperTradingService(db)
    try:
        return svc.comparison.compare_groups(
            ids,
            normalize=normalize,
            include_closed=include_closed,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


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
        session = svc.lifecycle.create_session(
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
        input_manifest["initial_execute_skipped_reason"] = (
            "盘中创建会话，跳过自动 execute_daily"
        )
        input_manifest["initial_execute_trade_date"] = trade_date
        session.input_manifest = input_manifest
        db.commit()
        db.refresh(session)
    else:
        try:
            svc.daily.execute_daily(session.id, trade_date)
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


@router.get("/runtime-overview")
def get_paper_trading_runtime_overview(
    db: Session = Depends(get_db),
) -> dict:
    """模拟盘权威运行概览，区分账户快照、会话 tick 与调度证据时间。"""
    observed = now_cst()
    scheduler = build_scheduler_status(observed)
    bridge_statuses = build_bridge_statuses(observed)
    try:
        rows = (
            db.query(PaperTradingSession)
            .order_by(PaperTradingSession.created_at.desc())
            .all()
        )
        session_items = [
            _session_dto_with_group_name(row, db).model_dump(mode="json")
            for row in rows
        ]
        active_items = [
            item for item in session_items if item.get("status") == "active"
        ]
        latest_source = max(
            (
                item.get("last_intraday_tick_at")
                or item.get("updated_at")
                or item.get("created_at")
                for item in session_items
            ),
            default=observed.isoformat(),
        )
        stale_active = []
        scheduler_phase = (scheduler.get("data") or {}).get("current_phase")
        if scheduler_phase == "intraday_active":
            stale_after = max(
                180,
                int(settings.paper_trading_intraday_interval_seconds) * 3,
            )
            stale_active = [
                item
                for item in active_items
                if item.get("last_intraday_tick_at") is None
                or (
                    age_seconds(item.get("last_intraday_tick_at"), observed_at=observed)
                    or 0
                )
                > stale_after
            ]
        sessions_status = "degraded" if stale_active else "ok"
        sessions_reason = (
            "active_session_tick_stale" if stale_active else "session_snapshot_query_ok"
        )
        sessions = status_item(
            sessions_status,
            observed_at=observed,
            source_at=latest_source,
            reason_code=sessions_reason,
            data={
                "items": session_items,
                "total": len(session_items),
                "active_count": len(active_items),
                "stale_active_session_ids": [item.get("id") for item in stale_active],
                "equity_semantics": "latest_session_tick_estimate",
            },
        )
    except Exception as exc:
        sessions = status_item(
            "unknown",
            observed_at=observed,
            reason_code="session_snapshot_query_failed",
            error=str(exc),
            data={"items": None, "total": None, "active_count": None},
        )

    components = {
        "trading_account": bridge_statuses["trading_account"],
        "terminal_quote": bridge_statuses["terminal_quote"],
        "scheduler": scheduler,
        "sessions": sessions,
    }
    overall, worst = combine_status(components.values())
    return {
        **status_item(
            overall,
            observed_at=observed,
            source_at=observed,
            reason_code=(worst or {}).get("reason_code"),
            error=(worst or {}).get("error"),
        ),
        "components": components,
    }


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
        session = svc.lifecycle.pause_session(session_id)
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
        session = svc.lifecycle.resume_session(session_id)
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
        session = svc.lifecycle.close_session(session_id)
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
        result = svc.daily.execute_daily(session_id, payload.trade_date)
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
        result = svc.daily.execute_intraday(
            session_id, force=payload.force, now_cst=payload.now_cst
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return result


@router.get("/intraday/runtime", response_model=PaperTradingIntradayRuntimeDTO)
def get_intraday_runtime() -> PaperTradingIntradayRuntimeDTO:
    scheduler = get_paper_trading_scheduler()
    runtime_enabled = (
        scheduler.intraday_enabled
        if scheduler
        else settings.paper_trading_intraday_enabled
    )

    return PaperTradingIntradayRuntimeDTO(
        runtime_enabled=runtime_enabled,
        config_enabled=settings.paper_trading_intraday_enabled,
        interval_seconds=settings.paper_trading_intraday_interval_seconds,
    )


@router.post("/intraday/runtime", response_model=PaperTradingIntradayRuntimeDTO)
def set_intraday_runtime(
    _payload: PaperTradingIntradayRuntimePayload,
) -> PaperTradingIntradayRuntimeDTO:
    runtime_enabled = set_paper_trading_intraday_enabled(True)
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
        raise HTTPException(
            status_code=400,
            detail="存在多个 active 模拟交易会话，请先收敛为单 active 会话",
        )
    svc = PaperTradingService(db)
    try:
        return svc.daily.execute_intraday(
            active_sessions[0].id, force=payload.force, now_cst=payload.now_cst
        )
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
        positions = svc.reconciler.sync_positions(session_id)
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
        updated = svc.reconciler.reconcile_orders(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"updated_count": len(updated), "items": updated}


# ---------------------------------------------------------------------------
# 策略归因（任务 #6 - A）
# ---------------------------------------------------------------------------


@router.get(
    "/sessions/{session_id}/strategy-attribution",
    response_model=StrategyAttributionResponseDTO,
)
def get_session_strategy_attribution(
    session_id: int,
    dimension: str = Query(
        "strategy_contribution",
        description="strategy_contribution | signal_family | entry_route",
    ),
    db: Session = Depends(get_db),
) -> StrategyAttributionResponseDTO:
    """返回该 session 下每个 strategy_code 的归因 KPI 排名。"""
    if db.get(PaperTradingSession, session_id) is None:
        raise HTTPException(status_code=404, detail=f"会话 {session_id} 不存在")
    if dimension not in {
        "strategy_contribution",
        "signal_family",
        "entry_route",
    }:
        raise HTTPException(status_code=400, detail=f"不支持的 dimension: {dimension}")
    svc = PaperTradingService(db)
    rows = svc.attribution.compute_session_attribution(session_id, dimension=dimension)
    coverage = svc.attribution.summarize_attribution_coverage(session_id)
    return StrategyAttributionResponseDTO(
        session_id=session_id,
        attribution_method="score_weighted",
        dimension=dimension,
        rows=[StrategyAttributionKpiDTO(**row) for row in rows],
        coverage=StrategyAttributionCoverageDTO(**coverage),
    )


@router.post(
    "/sessions/{session_id}/strategy-attribution/rebuild",
)
def rebuild_session_strategy_attribution(
    session_id: int,
    dry_run: bool = Query(True),
    db: Session = Depends(get_db),
) -> dict:
    """幂等重建该 session 的策略归因。先 dry-run 守恒，通过后 apply。"""
    if db.get(PaperTradingSession, session_id) is None:
        raise HTTPException(status_code=404, detail=f"会话 {session_id} 不存在")
    svc = PaperTradingService(db)
    result = svc.attribution.rebuild_session_attribution(session_id, dry_run=dry_run)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result)
    return result


@router.get(
    "/sessions/{session_id}/strategy-attribution/daily",
    response_model=StrategyAttributionDailyResponseDTO,
)
def get_session_strategy_attribution_daily(
    session_id: int,
    db: Session = Depends(get_db),
) -> StrategyAttributionDailyResponseDTO:
    """返回该 session 的 [trade_date × strategy_code] 矩阵（堆叠柱图数据）。"""
    if db.get(PaperTradingSession, session_id) is None:
        raise HTTPException(status_code=404, detail=f"会话 {session_id} 不存在")
    svc = PaperTradingService(db)
    rows = svc.attribution.compute_session_daily_attribution(session_id)
    return StrategyAttributionDailyResponseDTO(
        session_id=session_id,
        rows=[StrategyAttributionDailyRowDTO(**row) for row in rows],
    )


# ---------------------------------------------------------------------------
# 子资源查询
# ---------------------------------------------------------------------------


@router.get("/sessions/{session_id}/trades", response_model=PaperTradeListResponse)
def list_trades(
    session_id: int,
    strategy_code: str | None = Query(
        None,
        description="按策略 code 过滤（关联 paper_trade_attribution）。",
    ),
    db: Session = Depends(get_db),
) -> PaperTradeListResponse:
    """查询会话交易记录。

    可选 `strategy_code` 通过 `paper_trade_attribution` JOIN 过滤；同一 trade
    可能在多个策略下命中，使用 DISTINCT 避免重复。
    """
    query = db.query(PaperTrade).filter(PaperTrade.session_id == session_id)
    if strategy_code:
        query = (
            query.join(
                PaperTradeAttribution,
                PaperTradeAttribution.trade_id == PaperTrade.id,
            )
            .filter(PaperTradeAttribution.strategy_code == strategy_code)
            .distinct()
        )
    rows = query.order_by(PaperTrade.created_at.desc()).all()

    trade_ids = [trade.id for trade in rows]
    exit_entries: dict[int, int | None] = {}
    for trade in rows:
        extra = trade.extra if isinstance(trade.extra, dict) else {}
        time_stop = extra.get("time_stop")
        if trade.direction != "sell" or not (
            trade.trigger_strategy_code == "intraday_time_stop"
            or isinstance(time_stop, dict)
        ):
            continue
        entry_id = (
            time_stop.get("entry_buy_trade_id") if isinstance(time_stop, dict) else None
        )
        try:
            exit_entries[trade.id] = int(entry_id) if entry_id is not None else None
        except (TypeError, ValueError):
            exit_entries[trade.id] = None
    # 策略过滤时入场买单未必在 rows 中，仍需批量读取其决策，不能 N+1 查库。
    trade_ids.extend(
        entry_id for entry_id in exit_entries.values() if entry_id is not None
    )
    decision_map: dict[int, DecisionSnapshot] = {}
    if trade_ids:
        decisions = (
            db.query(DecisionSnapshot)
            .filter(
                DecisionSnapshot.context_type == "paper_trading",
                DecisionSnapshot.context_id == session_id,
                DecisionSnapshot.linked_trade_id.in_(trade_ids),
            )
            .order_by(
                DecisionSnapshot.linked_trade_id.asc(),
                DecisionSnapshot.decision_time.desc(),
            )
            .all()
        )
        for decision in decisions:
            if decision.linked_trade_id is None:
                continue
            decision_map.setdefault(decision.linked_trade_id, decision)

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
        decision_snapshot = None
        if trade.id in exit_entries:
            # time-stop 只读真实入场行，既不读历史卖单错链，也不猜同日最新行。
            decision = decision_map.get(exit_entries[trade.id])
            if decision is not None and (
                decision.symbol != trade.symbol
                or decision.final_action not in {"open", "add"}
            ):
                decision = None
        else:
            decision = decision_map.get(trade.id)
        if decision is None and trade.id not in exit_entries:
            decision = find_trade_decision_snapshot(
                db,
                context_type="paper_trading",
                context_id=session_id,
                trade_id=trade.id,
                symbol=trade.symbol,
                trade_time_candidates=[
                    trade.submitted_at,
                    trade.filled_at,
                    trade.created_at,
                ],
            )
        if decision is not None:
            decision_snapshot = _build_paper_trade_decision_snapshot_dto(
                trade,
                decision,
            )

        dto = PaperTradeDTO.model_validate(trade)
        items.append(
            dto.model_copy(
                update={
                    "execution_fees": get_trade_execution_fees(trade),
                    "realized_fee_coverage": (
                        trade.extra.get("realized_fee_coverage")
                        if isinstance(trade.extra, dict)
                        else None
                    ),
                    "realized_pnl_fee_total": (
                        trade.extra.get("realized_pnl_fee_total")
                        if isinstance(trade.extra, dict)
                        else None
                    ),
                    "config_generation": (
                        trade.extra.get("config_generation")
                        if isinstance(trade.extra, dict)
                        and isinstance(trade.extra.get("config_generation"), dict)
                        else {}
                    ),
                    "gross_pnl": gross_pnl,
                    "net_pnl": net_pnl,
                    "rejection_reason": outcome.get("rejection_reason"),
                    "rejection_category": outcome.get("rejection_category"),
                    "recommended_action": outcome.get("recommended_action"),
                    "ord_rej_reason": normalized_ord_rej_reason,
                    "ord_rej_reason_detail": outcome.get("ord_rej_reason_detail"),
                    "trigger_strategy_name": trigger_strategy_name,
                    "decision_snapshot": decision_snapshot,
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

    return _build_paper_trade_decision_snapshot_dto(trade, decision)


@router.get(
    "/sessions/{session_id}/positions", response_model=PaperPositionListResponse
)
def list_positions(
    session_id: int,
    db: Session = Depends(get_db),
) -> PaperPositionListResponse:
    """查询会话持仓。"""
    session = db.get(PaperTradingSession, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"会话 {session_id} 不存在")
    rows = (
        db.query(PaperPosition)
        .filter(
            PaperPosition.session_id == session_id,
            PaperPosition.quantity > 0,
        )
        .all()
    )
    svc = PaperTradingService(db)
    trade_date = datetime.now(_CST).date().isoformat()
    live_positions_by_symbol: dict[str, dict] = {}
    try:
        live_snapshot = svc.bridge.get_account_snapshot()
        if live_snapshot is not None:
            live_positions_by_symbol = {
                item["symbol"]: item
                for item in normalize_bridge_account_snapshot(live_snapshot).get(
                    "positions", []
                )
                if item.get("symbol")
            }
    except Exception:
        live_positions_by_symbol = {}
    items = []
    for row in rows:
        dto_data = PaperPositionDTO.model_validate(row).model_dump()
        quantity = int(row.quantity or 0)
        live_position = live_positions_by_symbol.get(row.symbol) or {}
        market_value_source = live_position.get("market_value", row.market_value)
        market_value = (
            float(market_value_source) if market_value_source is not None else None
        )
        latest_price_source = live_position.get("latest_price")
        latest_price = (
            float(latest_price_source)
            if latest_price_source is not None
            else (
                market_value / quantity
                if market_value is not None and quantity > 0
                else None
            )
        )
        live_cost_amount = live_position.get("cost_amount")
        cost_amount = (
            float(live_cost_amount)
            if live_cost_amount is not None
            else (
                float(row.avg_cost) * quantity
                if row.avg_cost is not None and quantity > 0
                else None
            )
        )
        live_unrealized_pnl = live_position.get("unrealized_pnl")
        unrealized_pnl = (
            float(live_unrealized_pnl)
            if live_unrealized_pnl is not None
            else (float(row.unrealized_pnl) if row.unrealized_pnl is not None else None)
        )
        pnl_ratio = (
            round(unrealized_pnl / cost_amount, 6)
            if cost_amount not in (None, 0.0) and unrealized_pnl is not None
            else None
        )
        dto_data.update(
            {
                "sellable_quantity": estimate_sellable_quantity_from_trade_log(
                    svc,
                    session_id,
                    row.symbol,
                    quantity,
                    trade_date,
                    broker_sellable_qty=(
                        int(live_position.get("sellable_quantity"))
                        if live_position
                        else None
                    ),
                    broker_volume_today=(
                        int(live_position.get("volume_today") or 0)
                        if live_position
                        else None
                    ),
                ),
                "latest_price": latest_price,
                "cost_amount": cost_amount,
                "market_value": market_value,
                "unrealized_pnl": unrealized_pnl,
                "pnl_ratio": pnl_ratio,
            }
        )
        items.append(PaperPositionDTO.model_validate(dto_data))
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


# ---------------------------------------------------------------------------
# 账户级浮盈落袋（Profit Sweep）— 账户级指标不可跨会话加总
# ---------------------------------------------------------------------------


def _sweep_service(db: Session):
    from app.services.paper_trading_sweep import ProfitSweepService

    return ProfitSweepService(db)


def _raise_sweep(exc: Exception) -> None:
    from app.services.paper_trading_sweep import SweepError

    if isinstance(exc, SweepError):
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    raise exc


@router.get("/sweep/ledger")
def get_sweep_ledger(db: Session = Depends(get_db)) -> dict:
    """查询账户级利润锁定台账（账户级，非加总）。"""
    svc = _sweep_service(db)
    ledger = svc.get_ledger()
    if ledger is None:
        return {
            "exists": False,
            "account_id": svc.bridge.account_id,
            "metrics_aggregation": "account_level_not_summable",
        }
    return {
        "exists": True,
        "metrics_aggregation": "account_level_not_summable",
        **svc.ledger_to_dict(ledger),
    }


@router.get("/sweep/status")
def get_sweep_status(db: Session = Depends(get_db)) -> dict:
    """浮盈落袋权威展示状态；提现按钮只消费 request_gate 裁决。"""
    from app.services.paper_trading_realization import RealizationExecutor

    observed = now_cst()
    service = _sweep_service(db)
    ledger_model = service.get_ledger()
    ledger_data = (
        {
            "exists": True,
            **service.ledger_to_dict(ledger_model),
        }
        if ledger_model is not None
        else {
            "exists": False,
            "account_id": service.bridge.account_id,
            "metrics_aggregation": "account_level_not_summable",
        }
    )
    ledger_source = ledger_data.get("updated_at")
    if ledger_model is None:
        ledger_status = status_item(
            "unknown",
            observed_at=observed,
            reason_code="sweep_ledger_not_found",
            data=ledger_data,
        )
    else:
        ledger_state = str(ledger_model.status or "unknown")
        ledger_status = status_item(
            "ok" if ledger_state == "enabled" else "blocked",
            observed_at=observed,
            source_at=ledger_source,
            reason_code=f"sweep_ledger_{ledger_state}",
            data=ledger_data,
        )

    gate, _ = service.evaluate_withdrawal_request_gate(
        ledger=ledger_model,
        now_cst=observed,
    )
    account_check = next(
        (
            item
            for item in gate.get("checks", [])
            if item.get("key") == "bridge_account_snapshot"
        ),
        {},
    )
    account_data = dict(gate.get("account") or {})
    if ledger_model is not None and account_data.get("total_assets") is not None:
        try:
            from app.services.paper_trading_sweep import (
                net_withdrawn_total,
                reinvested_withdrawn_total_of,
            )

            net_wd = float(net_withdrawn_total(ledger_model))
            reinv_wd = float(reinvested_withdrawn_total_of(ledger_model))
            principal_val = float(ledger_model.principal)
            total_assets_val = float(account_data["total_assets"])
            account_data["reinvested_withdrawn_total"] = reinv_wd
            account_data["net_withdrawn_total"] = net_wd
            account_data["adjusted_equity"] = round(total_assets_val + net_wd, 2)
            account_data["economic_pnl"] = round(
                total_assets_val + net_wd - principal_val, 2
            )
        except Exception:  # noqa: BLE001
            pass
    account_status = status_item(
        str(account_check.get("status") or "unknown"),
        observed_at=observed,
        source_at=account_check.get("source_at"),
        reason_code=account_check.get("reason_code"),
        error=account_check.get("error"),
        data=account_data,
    )

    try:
        withdrawal_items = service.list_withdrawals(limit=50)
        withdrawals = status_item(
            "ok",
            observed_at=observed,
            source_at=max(
                (
                    item.get("updated_at")
                    for item in withdrawal_items
                    if item.get("updated_at")
                ),
                default=observed.isoformat(),
            ),
            reason_code="withdrawal_query_ok",
            data={"items": withdrawal_items, "total": service.count_withdrawals()},
        )
    except Exception as exc:
        withdrawal_items = []
        withdrawals = status_item(
            "unknown",
            observed_at=observed,
            reason_code="withdrawal_query_failed",
            error=str(exc),
            data={"items": None, "total": None},
        )

    try:
        event_items = service.list_events(limit=200)
        events = status_item(
            "ok",
            observed_at=observed,
            source_at=max(
                (
                    item.get("created_at")
                    for item in event_items
                    if item.get("created_at")
                ),
                default=observed.isoformat(),
            ),
            reason_code="sweep_event_query_ok",
            data={"items": event_items[:50], "total": service.count_events()},
        )
    except Exception as exc:
        event_items = []
        events = status_item(
            "unknown",
            observed_at=observed,
            reason_code="sweep_event_query_failed",
            error=str(exc),
            data={"items": None, "total": None},
        )

    try:
        realization_items = RealizationExecutor(db).list_orders(limit=50)
        realization = status_item(
            "ok",
            observed_at=observed,
            source_at=max(
                (
                    item.get("submitted_at")
                    for item in realization_items
                    if item.get("submitted_at")
                ),
                default=ledger_source or observed.isoformat(),
            ),
            reason_code="realization_query_ok",
            data={
                "items": realization_items,
                "total": len(realization_items),
                "enabled": bool(settings.paper_trading_sweep_realization_enabled),
            },
        )
    except Exception as exc:
        realization = status_item(
            "unknown",
            observed_at=observed,
            reason_code="realization_query_failed",
            error=str(exc),
            data={"items": None, "total": None, "enabled": None},
        )

    settled_today = bool(
        ledger_model and ledger_model.last_settled_trade_date == observed.date()
    )
    observed_minutes = observed.hour * 60 + observed.minute
    if settled_today:
        settlement_state = "ok"
        settlement_reason = "settlement_completed_today"
    elif observed_minutes >= 15 * 60 + 45:
        settlement_state = "blocked"
        settlement_reason = "settlement_missing_after_1545"
    else:
        settlement_state = "unknown"
        settlement_reason = "settlement_pending_today"
    settlement = status_item(
        settlement_state,
        observed_at=observed,
        source_at=ledger_source,
        reason_code=settlement_reason,
        data={
            "today": observed.date().isoformat(),
            "last_settled_trade_date": ledger_data.get("last_settled_trade_date"),
            "scheduler": next(
                (
                    item
                    for item in gate.get("checks", [])
                    if item.get("key") == "daily_worker"
                ),
                None,
            ),
        },
    )

    locked_amount = float(ledger_data.get("locked_in_account") or 0)
    backing_required = float(ledger_data.get("backing_required") or 0)
    available_cash = (gate.get("account") or {}).get("available_cash")
    terminal_withdrawal = any(
        item.get("status") in {"confirmed", "cancelled", "expired"}
        for item in withdrawal_items
    )
    settlement_evidence = any(
        item.get("event_type") == "settlement" for item in event_items
    )
    enable_event = next(
        (
            item
            for item in event_items
            if item.get("event_type") == "config_change"
            and (item.get("payload") or {}).get("action") == "enable"
        ),
        None,
    )
    enable_at = parse_datetime((enable_event or {}).get("created_at"))
    not_enable_day = bool(enable_at and enable_at.date() != observed.date())
    backing_ok = (
        available_cash is not None and float(available_cash) >= backing_required
    )
    phase2_checks = [
        {
            "key": "ledger_enabled",
            "status": "ok"
            if ledger_model and ledger_model.status == "enabled"
            else "blocked",
            "label": "台账 status=enabled",
            "reason_code": "ledger_enabled"
            if ledger_model and ledger_model.status == "enabled"
            else "ledger_not_enabled",
        },
        {
            "key": "settlement_evidence",
            "status": "ok" if settlement_evidence else "blocked",
            "label": "至少一次日终 settle 证据",
            "reason_code": "settlement_evidence_found"
            if settlement_evidence
            else "settlement_evidence_missing",
        },
        {
            "key": "withdrawal_state_machine",
            "status": "ok" if terminal_withdrawal or locked_amount <= 0 else "blocked",
            "label": "提现状态机已闭环或尚无锁定额",
            "reason_code": "withdrawal_terminal_evidence"
            if terminal_withdrawal
            else "withdrawal_deferred_no_locked_profit"
            if locked_amount <= 0
            else "withdrawal_terminal_evidence_missing",
        },
        {
            "key": "backing_path",
            "status": "ok"
            if backing_ok
            else "unknown"
            if available_cash is None
            else "blocked",
            "label": "现金背书路径可证",
            "reason_code": "backing_sufficient"
            if backing_ok
            else "backing_unknown"
            if available_cash is None
            else "backing_insufficient",
        },
        {
            "key": "realization_executor",
            "status": (
                "ok"
                if not settings.paper_trading_sweep_realization_enabled
                else realization["status"]
            ),
            "label": (
                "Phase 2 变现仍关闭"
                if not settings.paper_trading_sweep_realization_enabled
                else "Phase 2 变现执行器已启用"
            ),
            "reason_code": (
                "realization_disabled_expected"
                if not settings.paper_trading_sweep_realization_enabled
                else "realization_executor_ok"
                if realization["status"] == "ok"
                else "realization_executor_stalled"
            ),
        },
        {
            "key": "not_enable_day",
            "status": "ok"
            if not_enable_day
            else "unknown"
            if enable_at is None
            else "blocked",
            "label": "与 Phase 1 启用非同日",
            "reason_code": "phase1_enabled_prior_day"
            if not_enable_day
            else "phase1_enable_evidence_missing"
            if enable_at is None
            else "phase1_enabled_today",
        },
    ]
    if any(item["status"] == "blocked" for item in phase2_checks):
        phase2_state = "blocked"
    elif any(item["status"] == "unknown" for item in phase2_checks):
        phase2_state = "unknown"
    else:
        phase2_state = "ok"
    phase2_stability = status_item(
        phase2_state,
        observed_at=observed,
        source_at=ledger_source,
        reason_code="phase2_ready_for_review"
        if phase2_state == "ok"
        else "phase2_stability_incomplete",
        data={
            "ready_for_review": phase2_state == "ok",
            "checks": phase2_checks,
        },
    )

    components = {
        "ledger": ledger_status,
        "account": account_status,
        "withdrawals": withdrawals,
        "events": events,
        "realization": realization,
    }
    overall, worst = combine_status(components.values())
    return {
        **status_item(
            overall,
            observed_at=observed,
            source_at=observed,
            reason_code=(worst or {}).get("reason_code"),
            error=(worst or {}).get("error"),
        ),
        "components": components,
        "request_gate": gate,
        "settlement": settlement,
        "phase2_stability": phase2_stability,
        "metrics_aggregation": "account_level_not_summable",
    }


@router.post("/sweep/enable")
def enable_sweep(
    payload: SweepEnablePayload,
    db: Session = Depends(get_db),
) -> dict:
    try:
        return _sweep_service(db).enable(principal=payload.principal, note=payload.note)
    except Exception as exc:
        _raise_sweep(exc)
        raise


@router.post("/sweep/disable")
def disable_sweep(
    payload: SweepDisablePayload,
    db: Session = Depends(get_db),
) -> dict:
    try:
        return _sweep_service(db).disable(note=payload.note)
    except Exception as exc:
        _raise_sweep(exc)
        raise


@router.post("/sweep/config")
def update_sweep_config(
    payload: SweepConfigPayload,
    db: Session = Depends(get_db),
) -> dict:
    try:
        return _sweep_service(db).update_config(
            sweep_ratio=payload.sweep_ratio,
            sweep_trigger=payload.sweep_trigger,
            sweep_step=payload.sweep_step,
            note=payload.note,
        )
    except Exception as exc:
        _raise_sweep(exc)
        raise


@router.post("/sweep/epoch-reset")
def epoch_reset_sweep(
    payload: SweepEpochResetPayload,
    db: Session = Depends(get_db),
) -> dict:
    try:
        return _sweep_service(db).epoch_reset(
            note=payload.note,
            principal=payload.principal,
        )
    except Exception as exc:
        _raise_sweep(exc)
        raise


@router.post("/sweep/deposit-adjust")
def deposit_adjust_sweep(
    payload: SweepDepositAdjustPayload,
    db: Session = Depends(get_db),
) -> dict:
    try:
        return _sweep_service(db).deposit_adjust(
            amount=payload.amount,
            note=payload.note,
        )
    except Exception as exc:
        _raise_sweep(exc)
        raise


@router.post("/sweep/reconcile-capital")
def reconcile_capital_and_params(
    payload: SweepReconcileCapitalPayload,
    db: Session = Depends(get_db),
) -> dict:
    """受控外部资金到位对账与可选参数迁移（默认 dry_run=True；不触碰券商入出金或下单）。"""
    from app.services.paper_trading_capital_reconcile import (
        CapitalReconcileRequest,
        GroupParamUpdates,
        _UNSET,
        reconcile_external_capital_and_params,
    )

    param_updates: GroupParamUpdates | None = None
    if payload.group_param_updates is not None:
        raw_u = payload.group_param_updates
        fields = raw_u.model_fields_set
        param_updates = GroupParamUpdates(
            max_positions=(
                raw_u.max_positions if "max_positions" in fields else _UNSET
            ),
            max_position_pct=(
                raw_u.max_position_pct if "max_position_pct" in fields else _UNSET
            ),
            cooldown_days=(
                raw_u.cooldown_days if "cooldown_days" in fields else _UNSET
            ),
            reserve_cash_pct=(
                raw_u.reserve_cash_pct if "reserve_cash_pct" in fields else _UNSET
            ),
            initial_size_fraction=(
                raw_u.initial_size_fraction
                if "initial_size_fraction" in fields
                else _UNSET
            ),
            open_window_buy_budget=(
                raw_u.open_window_buy_budget
                if "open_window_buy_budget" in fields
                else _UNSET
            ),
        )
        if param_updates.is_empty():
            param_updates = None

    req = CapitalReconcileRequest(
        event_id=payload.event_id,
        new_principal_amount=payload.new_principal_amount,
        reinvested_withdrawn_amount=payload.reinvested_withdrawn_amount,
        note=payload.note,
        account_id=payload.account_id,
        session_id=payload.session_id,
        group_id=payload.group_id,
        expected_total_cash_delta=payload.expected_total_cash_delta,
        effective_date=payload.effective_date,
        group_param_updates=param_updates,
        dry_run=bool(payload.dry_run),
        allow_during_market_hours=bool(payload.allow_during_market_hours),
    )
    try:
        return reconcile_external_capital_and_params(db, req)
    except Exception as exc:
        _raise_sweep(exc)
        raise


@router.post("/sweep/settle")
def settle_sweep(
    payload: SweepSettlePayload,
    db: Session = Depends(get_db),
) -> dict:
    """手工结算；受时窗/静默/幂等护栏约束。"""
    try:
        return _sweep_service(db).settle(
            trade_date=payload.trade_date,
            force=payload.force,
            allow_non_today=False,
        )
    except Exception as exc:
        _raise_sweep(exc)
        raise


@router.get("/sweep/order-silence")
def get_sweep_order_silence(db: Session = Depends(get_db)) -> dict:
    result = _sweep_service(db).check_order_silence()
    return {
        "silent": result.silent,
        "reason": result.reason,
        "local_open_count": result.local_open_count,
        "bridge_open_count": result.bridge_open_count,
        "query_error": result.query_error,
    }


@router.post("/sweep/withdraw/request")
def request_sweep_withdrawal(
    payload: SweepWithdrawRequestPayload,
    db: Session = Depends(get_db),
) -> dict:
    try:
        return _sweep_service(db).request_withdrawal(
            amount=payload.amount,
            note=payload.note,
        )
    except Exception as exc:
        _raise_sweep(exc)
        raise


@router.post("/sweep/withdraw/confirm")
def confirm_sweep_withdrawal(
    payload: SweepWithdrawConfirmPayload,
    db: Session = Depends(get_db),
) -> dict:
    try:
        return _sweep_service(db).confirm_withdrawal(
            request_id=payload.request_id,
            note=payload.note,
        )
    except Exception as exc:
        _raise_sweep(exc)
        raise


@router.post("/sweep/withdraw/cancel")
def cancel_sweep_withdrawal(
    payload: SweepWithdrawCancelPayload,
    db: Session = Depends(get_db),
) -> dict:
    try:
        return _sweep_service(db).cancel_withdrawal(
            request_id=payload.request_id,
            note=payload.note,
        )
    except Exception as exc:
        _raise_sweep(exc)
        raise


@router.get("/sweep/withdrawals")
def list_sweep_withdrawals(
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
) -> dict:
    service = _sweep_service(db)
    items = service.list_withdrawals(limit=limit)
    return {
        "items": items,
        "total": service.count_withdrawals(),
        "metrics_aggregation": "account_level_not_summable",
    }


@router.get("/sweep/events")
def list_sweep_events(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    service = _sweep_service(db)
    items = service.list_events(limit=limit, offset=offset)
    return {
        "items": items,
        "total": service.count_events(),
        "metrics_aggregation": "account_level_not_summable",
    }


@router.get("/sweep/realization/orders")
def list_realization_orders(
    trade_date: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
) -> dict:
    """查询变现订单；Phase 2 默认执行器关闭，仅只读观测。"""
    from app.services.paper_trading_realization import RealizationExecutor

    items = RealizationExecutor(db).list_orders(trade_date=trade_date, limit=limit)
    return {
        "items": items,
        "total": len(items),
        "enabled": bool(settings.paper_trading_sweep_realization_enabled),
        "metrics_aggregation": "account_level_not_summable",
    }


@router.post("/sweep/realization/reconcile")
def reconcile_realization_orders(db: Session = Depends(get_db)) -> dict:
    """只做 strict 对账，不受变现开关或卖出窗口限制；与下单段互斥，忙则 409。"""
    from app.services.paper_trading_realization import RealizationExecutor

    try:
        return RealizationExecutor(db).reconcile_open_orders()
    except Exception as exc:
        _raise_sweep(exc)
        raise


@router.post("/sweep/realization/force-close")
def force_close_realization_order(
    payload: SweepRealizationForceClosePayload,
    db: Session = Depends(get_db),
) -> dict:
    """人工关闭不可恢复订单；必须写入操作备注和 force_close 事件。"""
    from app.services.paper_trading_realization import RealizationExecutor

    try:
        return RealizationExecutor(db).force_close(
            client_order_id=payload.client_order_id,
            note=payload.note,
        )
    except Exception as exc:
        _raise_sweep(exc)
        raise


@router.post("/sweep/realization/run-once")
def run_realization_once(
    db: Session = Depends(get_db),
) -> dict:
    """手工触发一轮变现；受启用开关与卖出窗口双重门禁。"""
    from app.services.paper_trading_realization import RealizationExecutor

    if not settings.paper_trading_sweep_realization_enabled:
        raise HTTPException(
            status_code=409,
            detail="变现执行器未启用（paper_trading_sweep_realization_enabled=false）",
        )
    if not RealizationExecutor.is_in_sell_window():
        raise HTTPException(status_code=409, detail="当前不在变现卖出窗口")
    try:
        return RealizationExecutor(db).run_once()
    except Exception as exc:
        _raise_sweep(exc)
        raise
