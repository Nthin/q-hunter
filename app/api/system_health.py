"""运行期健康度审计 API（差距报告 §2.1 a/b/c 运维自动化）。

对应 §2.1 三条治理路径的**可自动化的剩余运维动作**：

- ``GET /api/system/northbound-chain-health``
  北向 provider chain 进程内滚动观测；ready_for_switchback=true 即符合
  "连续 3 个独立交易日 lag ≤ 2" 验收条件，可单次 PR 切回 registry ENABLED。
- ``GET /api/system/runtime-health``
  汇总 dragon_tiger 触发分布（从 ``decision_snapshots``）+ event
  score_method 分布（从 ``event_score_snapshots``），取代人工"每周自助核查"。

两个接口都**只读**，不入库，不阻塞主链。
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, time as time_type, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.dependencies import get_db
from app.db.models import DecisionSnapshot, EventScoreSnapshot, PaperTradingSession
from app.services.data.northbound_chain_health import (
    get_northbound_chain_health_tracker,
)
from app.services.data.stockdb_mcp_shadow_service import StockDBMcpShadowService
from app.services.data.stockdb_shadow_service import StockDBShadowService
from app.services.display_status import build_dashboard_status


router = APIRouter(prefix="/system", tags=["system-health"])
_STOCKDB_OBSERVE_LOCK = threading.Lock()
_STOCKDB_MCP_OBSERVE_LOCK = threading.Lock()


@router.get("/dashboard-status")
def get_dashboard_status(db: Session = Depends(get_db)) -> dict[str, Any]:
    """控制台权威主链状态；应用存活不等于交易与数据链路正常。"""
    return build_dashboard_status(db)


# ---------------------------------------------------------------------------
# §2.1 a：北向 chain 健康度
# ---------------------------------------------------------------------------


@router.get("/northbound-chain-health")
def get_northbound_chain_health(
    min_ok_days: int = Query(3, ge=1, le=30, description="连续独立交易日 OK 数下限"),
    max_lag_days: int = Query(2, ge=0, le=30, description="snapshot_date lag 上限"),
) -> dict[str, Any]:
    """北向 provider chain 进程内滚动健康度与"可切回 ENABLED"评估。

    差距报告 §2.1 a 末尾验收条件：qh 连续 ``min_ok_days`` 个独立交易日
    northbound chain 返回 OK 且 ``lag_days ≤ max_lag_days``。

    ready_for_switchback=true 时，运维执行单次 PR 完成 registry status
    回切（runbook 字段已在响应中给出）。
    """
    tracker = get_northbound_chain_health_tracker()
    return tracker.evaluate_for_status_switchback(
        min_ok_days=min_ok_days,
        max_lag_days=max_lag_days,
    )


# ---------------------------------------------------------------------------
# §2.1 b/c：runtime health 聚合（dragon_tiger / event score_method）
# ---------------------------------------------------------------------------


def _profit_sweep_settlement_health() -> dict[str, Any]:
    """15:45 后仍被变现未终态阻塞的结算升级为 warning。"""
    from app.services.paper_trading_scheduler import get_paper_trading_scheduler

    scheduler = get_paper_trading_scheduler()
    now_cst = datetime.now(ZoneInfo("Asia/Shanghai"))
    if scheduler is None:
        return {"status": "unknown", "reason": "scheduler_unavailable"}

    sweep = scheduler.get_runtime_status().get("sweep_settle") or {}
    result = sweep.get("last_result") or {}
    same_day = sweep.get("last_attempt_date") == now_cst.date().isoformat()
    blocked = (
        now_cst.hour * 60 + now_cst.minute >= 15 * 60 + 45
        and same_day
        and result.get("skipped") is True
        and result.get("reason") == "realization_open_orders"
    )
    if blocked:
        return {
            "status": "warning",
            "reason": "realization_open_orders",
            "message": "15:45 后结算仍被变现未终态订单阻塞；请先 strict 对账，必要时使用 force-close。",
            "last_attempt_date": sweep.get("last_attempt_date"),
            "last_reconcile": result.get("realization_reconcile"),
        }
    return {
        "status": "ok",
        "last_attempt_date": sweep.get("last_attempt_date"),
        "last_result": result,
    }


def _aggregate_dragon_tiger_triggers(
    db: Session,
    *,
    since_utc: datetime,
) -> dict[str, Any]:
    """按已完成交易日的唯一标的口径统计龙虎榜策略健康度。

    ``decision_snapshots`` 同时保存日级和分钟级盘中快照。直接累计所有记录会将
    同一标的重复数百次，且无排序 ``LIMIT`` 会使结论随执行计划漂移。
    """
    cst = ZoneInfo("Asia/Shanghai")
    now_cst = datetime.now(cst)
    active_session = (
        db.query(PaperTradingSession)
        .filter(PaperTradingSession.status == "active")
        .order_by(PaperTradingSession.updated_at.desc())
        .first()
    )
    first_day = since_utc.astimezone(cst).date()
    last_completed_day = now_cst.date() - timedelta(days=1)
    if active_session is not None and active_session.last_daily_executed_at is not None:
        completed_today = active_session.last_daily_executed_at.astimezone(cst).date()
        if completed_today == now_cst.date():
            last_completed_day = now_cst.date()

    def summarize_rows(
        rows: list[tuple[str, list[dict[str, Any]] | None, dict[str, Any] | None]],
        *,
        trade_date: str,
        snapshot_time: datetime,
    ) -> dict[str, Any]:
        signals_by_symbol: dict[str, dict[str, Any]] = {}
        runtime_context: dict[str, Any] | None = None
        for symbol, hunt_signals, extra in rows:
            signal = next(
                (
                    item
                    for item in (hunt_signals or [])
                    if isinstance(item, dict)
                    and item.get("strategy_code") == "dragon_tiger"
                ),
                None,
            )
            if signal is not None:
                signals_by_symbol[str(symbol)] = signal
            if runtime_context is None and isinstance(extra, dict):
                candidate_context = extra.get("dragon_tiger_runtime")
                if isinstance(candidate_context, dict):
                    runtime_context = candidate_context

        score_method_counts: dict[str, int] = {}
        triggered = 0
        source_sample_insufficient = 0
        cross_section_applied = 0
        max_cross_section_sample_count = 0
        for signal in signals_by_symbol.values():
            detail = signal.get("detail") or {}
            method = detail.get("score_method")
            method_name = method if isinstance(method, str) else "unknown"
            score_method_counts[method_name] = (
                score_method_counts.get(method_name, 0) + 1
            )
            if signal.get("status") == "triggered":
                triggered += 1
            if method_name == "cross_section_pct":
                cross_section_applied += 1
            if detail.get(
                "source_sample_insufficient", detail.get("coverage_insufficient", False)
            ):
                source_sample_insufficient += 1
            try:
                max_cross_section_sample_count = max(
                    max_cross_section_sample_count,
                    int(detail.get("xs_sample_count") or 0),
                )
            except (TypeError, ValueError):
                pass

        evaluated = len(signals_by_symbol)
        return {
            "trade_date": trade_date,
            "snapshot_time": snapshot_time.astimezone(cst).isoformat(
                timespec="seconds"
            ),
            "unique_evaluated": evaluated,
            "unique_triggered": triggered,
            "triggered_ratio": round(triggered / evaluated, 4) if evaluated else 0.0,
            "cross_section_applied_count": cross_section_applied,
            "score_method_counts": score_method_counts,
            "source_sample_insufficient_count": source_sample_insufficient,
            "max_cross_section_sample_count": max_cross_section_sample_count,
            "runtime_context": runtime_context,
        }

    daily: list[dict[str, Any]] = []
    intraday: list[dict[str, Any]] = []
    day = first_day
    while day <= last_completed_day:
        day_start = datetime.combine(day, time_type.min, tzinfo=cst).astimezone(
            timezone.utc
        )
        daily_start = datetime.combine(day, time_type(15), tzinfo=cst).astimezone(
            timezone.utc
        )
        daily_end = daily_start + timedelta(minutes=1)
        trade_date = day.isoformat()
        daily_rows = (
            db.query(
                DecisionSnapshot.symbol,
                DecisionSnapshot.hunt_signals,
                DecisionSnapshot.extra,
            )
            .filter(
                DecisionSnapshot.decision_time >= daily_start,
                DecisionSnapshot.decision_time < daily_end,
            )
            .all()
        )
        if daily_rows:
            daily.append(
                summarize_rows(
                    daily_rows,
                    trade_date=trade_date,
                    snapshot_time=daily_start,
                )
            )

        latest_intraday_time = (
            db.query(func.max(DecisionSnapshot.decision_time))
            .filter(
                DecisionSnapshot.decision_time >= day_start,
                DecisionSnapshot.decision_time < daily_start,
            )
            .scalar()
        )
        if latest_intraday_time is not None:
            intraday_rows = (
                db.query(
                    DecisionSnapshot.symbol,
                    DecisionSnapshot.hunt_signals,
                    DecisionSnapshot.extra,
                )
                .filter(DecisionSnapshot.decision_time == latest_intraday_time)
                .all()
            )
            intraday.append(
                summarize_rows(
                    intraday_rows,
                    trade_date=trade_date,
                    snapshot_time=latest_intraday_time,
                )
            )
        day += timedelta(days=1)

    total_evaluations = sum(item["unique_evaluated"] for item in daily)
    triggered = sum(item["unique_triggered"] for item in daily)
    score_method_counts: dict[str, int] = {}
    source_sample_insufficient = 0
    for item in daily:
        source_sample_insufficient += item["source_sample_insufficient_count"]
        for method, count in item["score_method_counts"].items():
            score_method_counts[method] = score_method_counts.get(method, 0) + count

    manifest = active_session.input_manifest if active_session is not None else {}
    current_runtime = (
        manifest.get("dragon_tiger_runtime") if isinstance(manifest, dict) else None
    )
    triggered_ratio = triggered / total_evaluations if total_evaluations else 0.0
    return {
        "since_utc": since_utc.isoformat(timespec="seconds"),
        # 兼容旧字段：现在固定为已完成交易日日级唯一标的口径。
        "total_evaluations": total_evaluations,
        "triggered": triggered,
        "triggered_ratio": round(triggered_ratio, 4),
        "score_method_counts": score_method_counts,
        "coverage_insufficient_count": source_sample_insufficient,
        "daily": daily,
        "latest_intraday_by_day": intraday,
        "current_runtime": current_runtime
        if isinstance(current_runtime, dict)
        else None,
        "runbook": (
            "先核查 source_sample_insufficient、runtime_priority_recall 与 top_signal_recall；"
            "仅当这些指标健康且 daily_unique_triggered 连续低于 5 时，才评估"
            " min_cross_section_pct。"
        ),
    }


def _aggregate_event_score_method(
    db: Session,
    *,
    since_utc: datetime,
) -> dict[str, Any]:
    """统计最近 N 天 event_score_snapshots 的 score_method 分布。

    score_method 存放在 ``llm_response["score_method"]``；用 Python 聚合
    而非 DB JSON 算子，跨 backend 兼容。
    """
    rows = (
        db.query(EventScoreSnapshot.llm_response, EventScoreSnapshot.event_type)
        .filter(EventScoreSnapshot.scored_at >= since_utc)
        .limit(5000)
        .all()
    )

    method_counts: dict[str, int] = {}
    event_type_counts: dict[str, int] = {}
    total = 0
    for llm_response, event_type in rows:
        total += 1
        payload = llm_response
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (TypeError, ValueError):
                payload = None
        method = None
        if isinstance(payload, dict):
            method = payload.get("score_method")
        method_str = method if isinstance(method, str) else "unknown"
        method_counts[method_str] = method_counts.get(method_str, 0) + 1
        if event_type:
            event_type_counts[event_type] = event_type_counts.get(event_type, 0) + 1

    llm_count = method_counts.get("llm", 0)
    llm_ratio = llm_count / total if total else 0.0

    # 将 score_method 5 枚举按 §2.1 c 语义分类
    fallback_keys = {
        "llm_disabled_keyword",
        "llm_budget_exceeded_keyword",
        "llm_call_failed_keyword",
    }
    fallback_count = sum(method_counts.get(k, 0) for k in fallback_keys)
    fallback_ratio = fallback_count / total if total else 0.0

    return {
        "since_utc": since_utc.isoformat(timespec="seconds"),
        "total_events": total,
        "score_method_counts": method_counts,
        "event_type_counts": event_type_counts,
        "llm_ratio": round(llm_ratio, 4),
        "legacy_fallback_ratio": round(fallback_ratio, 4),
        "runbook": (
            "差距报告 §2.1 c 验收：llm_ratio > 0.60（预期从 ~0.12 回升）。"
            "若 legacy_fallback_ratio 中 'llm_disabled_keyword' 占主导，请先确认 "
            ".env 的 LLM_PROVIDER_TYPE / LLM_API_KEY；若 'llm_budget_exceeded_keyword' "
            "占主导，考虑把 llm_call_budget_per_run 从 500 上调。"
        ),
    }


@router.get("/runtime-health")
def get_runtime_health(
    days: int = Query(7, ge=1, le=30, description="聚合窗口天数（UTC）"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """运行期健康度聚合：dragon_tiger 触发分布 + event score_method 分布。

    代替差距报告 §2.1 b/c 末尾"运维每周自助核查"的手工动作，由代码层
    直接提供 REST 查询。纯只读，不入库，无副作用。
    """
    since_utc = datetime.now(timezone.utc) - timedelta(days=days)
    return {
        "window_days": days,
        "window_since_utc": since_utc.isoformat(timespec="seconds"),
        "dragon_tiger": _aggregate_dragon_tiger_triggers(db, since_utc=since_utc),
        "event_score_method": _aggregate_event_score_method(db, since_utc=since_utc),
        "profit_sweep_settlement": _profit_sweep_settlement_health(),
    }


@router.get("/stockdb-upgrade-observe")
def get_stockdb_upgrade_observe(
    include_minute_shadow: bool = Query(
        False, description="是否跑分钟线 shadow 采样；默认关闭，须显式开启"
    ),
    include_batch_benchmark: bool = Query(
        False, description="是否跑批量 vs 逐票对照；默认关闭，须显式开启"
    ),
    max_symbols: int | None = Query(
        default=None, ge=1, le=50, description="分钟 shadow 标的数；默认读配置"
    ),
    max_days: int | None = Query(
        default=None, ge=1, le=20, description="分钟 shadow 交易日数；默认读配置"
    ),
    include_p3_probes: bool = Query(
        True, description="是否跑 P3-B/C 轻量探针（复权因子 / 板块镜像，<1s）"
    ),
    include_cross_section: bool = Query(
        False,
        description=(
            "是否跑 P3-A 全市场截面（重查询，31–37s 占住 StockDB 串行锁）；"
            "默认关闭，不得连续重复调用"
        ),
    ),
) -> dict[str, Any]:
    """free-stockdb 升级观察端点：配置、契约、批量性能、分钟 shadow 结论。

    只读，不写 minute_bars；供 ``free-stockdb-upgrade-observe`` skill 与盘中观察使用。
    """
    if not _STOCKDB_OBSERVE_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="StockDB 观察任务正在运行")
    try:
        service = StockDBShadowService()
        return service.run_observe(
            include_minute_shadow=include_minute_shadow,
            include_batch_benchmark=include_batch_benchmark,
            include_p3_probes=include_p3_probes,
            include_cross_section=include_cross_section,
            max_symbols=max_symbols or settings.stockdb_shadow_max_symbols,
            max_days=max_days or settings.stockdb_shadow_max_days,
        )
    finally:
        _STOCKDB_OBSERVE_LOCK.release()


@router.get("/stockdb-mcp-observe")
def get_stockdb_mcp_observe(
    include_probe: bool = Query(
        False,
        description=(
            "是否跑 Phase 0 候选工具探测（12 次在线 MCP 调用，占用当日预算）；"
            "默认关闭，须显式开启"
        ),
    ),
    include_billboard_diff: bool = Query(
        True, description="是否与 AkShare 龙虎榜比对（读本地镜像 + AkShare 缓存）"
    ),
    include_valuation_diff: bool = Query(
        True, description="是否统计 daily_basic_snapshots 按 source 的估值覆盖"
    ),
    trade_date: str | None = Query(
        default=None, description="目标交易日（YYYY-MM-DD）；默认最近已收盘交易日"
    ),
    include_st_check: bool = Query(
        False,
        description="是否抽查 ST 状态（单票串行在线调用，与名称过滤结论并列返回）",
    ),
    include_industry_diag: bool = Query(
        False, description="是否做行业三套分类单票诊断（在线调用）"
    ),
) -> dict[str, Any]:
    """StockDB 在线 MCP 接入观察端点：配置、镜像覆盖/新鲜度、旧源 diff、验收 verdict。

    默认只读本地镜像；``include_probe`` / ``include_st_check`` / ``include_industry_diag``
    才会真正调用在线 MCP，且盘中时段一律拒绝（plan §4.6）。
    """
    from app.services.stockdb_mcp_mirror_service import in_trading_window

    wants_online = include_probe or include_st_check or include_industry_diag
    if wants_online and in_trading_window():
        raise HTTPException(
            status_code=409, detail="盘中时段禁止发起 StockDB MCP 在线调用"
        )
    if not _STOCKDB_MCP_OBSERVE_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="StockDB MCP 观察任务正在运行")
    try:
        service = StockDBMcpShadowService()
        return service.run_observe(
            include_probe=include_probe,
            include_billboard_diff=include_billboard_diff,
            include_valuation_diff=include_valuation_diff,
            include_st_check=include_st_check,
            include_industry_diag=include_industry_diag,
            trade_date=trade_date,
        )
    finally:
        _STOCKDB_MCP_OBSERVE_LOCK.release()


@router.post("/stockdb-mcp-mirror-run")
def post_stockdb_mcp_mirror_run(
    trade_date: str | None = Query(
        default=None, description="目标交易日（YYYY-MM-DD）；默认最近已收盘交易日"
    ),
) -> Any:
    """手动触发盘后 MCP 镜像批任务（宽窗调度之外的补跑入口）。

    ``stockdb_mcp_enabled=false`` 时直接返回 skipped，不产生任何在线调用；
    盘中时段拒绝执行；与夜间调度共享运行锁，不会并发跑两份镜像。
    批任务逐票串行（800 标的 × ≥0.5s 起）远超 HTTP 客户端超时，
    故在后台线程执行并返回 202，进度经 ``GET /system/stockdb-mcp-observe`` 查询。
    """
    from app.services.stockdb_mcp_mirror_service import (
        MIRROR_RUN_LOCK,
        StockDBMcpMirrorService,
        _update_mirror_state,
        in_trading_window,
    )

    if settings.stockdb_mcp_enabled and in_trading_window():
        raise HTTPException(
            status_code=409, detail="盘中时段禁止触发 StockDB MCP 镜像批任务"
        )
    if not settings.stockdb_mcp_enabled:
        # 关开关时 run_daily_mirror 立即返回 skipped，无在线调用，保持同步
        return StockDBMcpMirrorService().run_daily_mirror(trade_date)
    if not MIRROR_RUN_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="StockDB MCP 镜像任务正在运行")

    def _run_in_background() -> None:
        try:
            summary = StockDBMcpMirrorService().run_daily_mirror(trade_date)
            _update_mirror_state(status="idle", trigger="manual", last_summary=summary)
        except Exception as exc:
            _update_mirror_state(
                status="idle",
                trigger="manual",
                last_error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            MIRROR_RUN_LOCK.release()

    _update_mirror_state(status="running", trigger="manual")
    threading.Thread(
        target=_run_in_background, name="stockdb-mcp-mirror-manual", daemon=True
    ).start()
    return JSONResponse(
        status_code=202,
        content={
            "status": "accepted",
            "trade_date": trade_date,
            "detail": "镜像批任务已在后台启动；进度见 GET /api/system/stockdb-mcp-observe（scheduler_state.mirror）",
        },
    )
