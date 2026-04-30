"""盘中模拟交易执行逻辑。"""

from __future__ import annotations

import logging
import time as _time_mod
from datetime import datetime, time as time_type, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import bindparam, text

from app.core.config import settings
from app.db.models import PaperTrade
from app.db.models import DecisionSnapshot
from app.domain.strategies.base import StrategyStatus
from app.domain.strategies.signal_aggregator import ActionVerdict
from app.services.data.provider_base import ProviderStatus
from app.services.intraday_load_guard import (
    IntradayLoadGuard,
    IntradayLoadMetrics,
    IntradayLoadState,
)
from app.services.paper_trading_service import (
    RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY,
    ORDER_STATUS_SUBMISSION_UNKNOWN,
    analyze_sellable_quantity_from_trade_log,
    estimate_sellable_quantity_from_trade_log,
    make_trade_idempotency_prefix,
)
from app.services.strategy_runtime import (
    compute_reserved_cash,
    evaluate_symbol_strategies,
    resolve_symbol_sector_data,
    resolve_strategy_data_requirements,
)

if TYPE_CHECKING:
    from app.db.models import PaperTradingSession, StrategyGroupMember
    from app.services.data.event_provider import EventScoreResult, RawEventItem
    from app.services.paper_trading_service import PaperTradingService

logger = logging.getLogger(__name__)

_CST = ZoneInfo("Asia/Shanghai")
_BASE_INTRADAY_STRATEGIES = {
    "opening_auction_continuation",
    "false_breakout_trap",
}
_EXTENDED_INTRADAY_STRATEGIES = {
    "hidden_accumulation",
    "high_distribution_divergence",
    "machine_oscillation_harvest",
}
_EVENT_INTRADAY_STRATEGIES = {
    "announcement_event",
    "regulatory_risk_suppression",
}
_NORTHBOUND_INTRADAY_STRATEGIES = {
    "index_rebalance",
    "northbound_flow",
}
_DRAGON_TIGER_INTRADAY_STRATEGIES = {
    "dragon_tiger",
}
_SECTOR_INTRADAY_STRATEGIES = {
    "sector_leader_diffusion",
}

# 模块级按 trade_date 缓存，依赖盘中执行 guard 的串行保证，避免每分钟重复 IO/评分
_event_cache: dict[str, tuple[list["RawEventItem"], dict[str, "EventScoreResult"]]] = {}
_symbol_event_view_cache: dict[
    tuple[str, str], tuple[list["RawEventItem"], dict[str, "EventScoreResult"]]
] = {}

# 北向标的级缓存：trade_date → (data_dict, fetched_monotonic)
# TTL 30 分钟，由 intraday 自行管理，绕过 provider 的长 TTL 内存/磁盘缓存。
# 语义：TTL 过期后会触发刷新；若刷新失败，则回退到最近一次成功结果（stale-while-revalidate）。
_NORTHBOUND_INTRADAY_TTL = 30 * 60  # 秒
_northbound_cache: dict[str, tuple[dict[str, float], float]] = {}

# 龙虎榜 T-1 缓存：trade_date → (prev_trade_date, standardized_list)
# 龙虎榜是盘后数据，盘中取前一交易日数据；静态数据，按 trade_date 维度缓存一天即可
_dragon_tiger_cache: dict[str, tuple[str, list[Any]]] = {}

# 板块统计缓存：trade_date → (industry_map, day_sector_stats, ths_sector_map, day_ths_sector_stats, fetched_monotonic)
# TTL 15 分钟；仅保留当天 key。
# 语义：TTL 过期后优先刷新；刷新异常时回退到最近一次成功缓存（stale-while-revalidate）。
_SECTOR_INTRADAY_TTL = 15 * 60  # 秒
_sector_cache: dict[
    str,
    tuple[
        dict[str, Any],
        dict[str, dict[str, Any]],
        dict[str, Any],
        dict[str, dict[str, Any]],
        float,
    ],
] = {}

_load_guard_by_session: dict[int, IntradayLoadGuard] = {}


def _get_intraday_load_guard(session_id: int) -> IntradayLoadGuard:
    guard = _load_guard_by_session.get(session_id)
    if guard is None:
        guard = IntradayLoadGuard()
        _load_guard_by_session[session_id] = guard
    return guard


def _remaining_cycle_seconds(
    cycle_started_monotonic: float, interval_seconds: int
) -> float:
    return max(
        0.0, float(interval_seconds) - (_time_mod.monotonic() - cycle_started_monotonic)
    )


def _is_provider_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    text = str(exc).lower()
    return any(
        hint in text
        for hint in (
            "timeout",
            "timed out",
            "超时",
            "gateway timeout",
            "read timed out",
        )
    )


def _provider_result_timed_out(result: Any) -> bool:
    return any(
        _provider_text_timed_out(getattr(result, attr, None))
        for attr in ("error_message", "degrade_reason")
    )


def _provider_text_timed_out(value: Any) -> bool:
    text = str(value or "").lower()
    return any(
        hint in text
        for hint in (
            "timeout",
            "timed out",
            "超时",
            "gateway timeout",
            "read timed out",
        )
    )


def _refresh_manifest_candidate_counts_from_group_snapshot(
    *,
    session: "PaperTradingSession",
    group: Any,
    trade_date: str,
    tick_at: datetime,
) -> dict[str, Any]:
    _ = group, trade_date, tick_at
    return dict(session.input_manifest or {})


def execute_intraday(
    service: "PaperTradingService",
    session_id: int,
    now_cst: datetime | None = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    cycle_monotonic_start = _time_mod.monotonic()
    now_cst = now_cst or datetime.now(_CST)
    if now_cst.tzinfo is None:
        now_cst = now_cst.replace(tzinfo=_CST)
    else:
        now_cst = now_cst.astimezone(_CST)
    try:
        return _execute_intraday_impl(
            service,
            session_id,
            now_cst,
            force=force,
            cycle_monotonic_start=cycle_monotonic_start,
        )
    except Exception as exc:
        _record_intraday_exception_tick(
            service,
            session_id,
            now_cst,
            cycle_monotonic_start,
            exc,
        )
        raise
    finally:
        try:
            service._get_realtime_market_provider().clear_prefetch_cache()
        except Exception:
            logger.debug("盘中行情预取缓存清理失败", exc_info=True)


def _record_intraday_exception_tick(
    service: "PaperTradingService",
    session_id: int,
    now_cst: datetime,
    cycle_monotonic_start: float,
    exc: BaseException,
) -> None:
    try:
        try:
            service.db.rollback()
        except Exception:
            logger.debug("盘中异常记录前回滚数据库事务失败", exc_info=True)
        session = service._get_session(session_id)
        interval_seconds = settings.paper_trading_intraday_interval_seconds
        guard = _get_intraday_load_guard(session.id)
        manifest = dict(session.input_manifest or {})
        decision = guard.begin_tick(session.id, interval_seconds, now_cst, manifest)
        cycle_duration_seconds = _time_mod.monotonic() - cycle_monotonic_start
        cycle_lag_seconds = max(0.0, cycle_duration_seconds - float(interval_seconds))
        deadline_ratio = cycle_duration_seconds / max(float(interval_seconds), 1.0)
        before_budget = int(
            manifest.get("candidate_count_before_budget")
            or manifest.get("runtime_candidate_count")
            or 0
        )
        after_budget = int(
            manifest.get("candidate_count_after_budget")
            or manifest.get("runtime_candidate_count")
            or 0
        )
        disabled_lanes = tuple(manifest.get("disabled_data_lanes") or ())
        guard.complete_tick(
            IntradayLoadMetrics(
                session_id=session.id,
                interval_seconds=interval_seconds,
                now_cst=now_cst,
                cycle_duration_seconds=cycle_duration_seconds,
                cycle_lag_seconds=cycle_lag_seconds,
                deadline_ratio=deadline_ratio,
                ewma_duration_seconds=float(manifest.get("ewma_duration_seconds") or 0),
                per_symbol_eval_ms=float(manifest.get("per_symbol_eval_ms") or 0),
                ewma_per_symbol_eval_ms=float(
                    manifest.get("ewma_per_symbol_eval_ms") or 0
                ),
                candidate_budget=int(
                    manifest.get("candidate_budget") or decision.candidate_budget
                ),
                candidate_count_before_budget=before_budget,
                candidate_count_after_budget=after_budget,
                load_shed_applied=bool(manifest.get("load_shed_applied")),
                disabled_data_lanes=disabled_lanes,
                partial_evaluation=True,
                partial_evaluation_reason=f"exception:{type(exc).__name__}",
                provider_timeout=_is_provider_timeout_error(exc),
                cycle_start_at=now_cst,
                cycle_completed_at=now_cst + timedelta(seconds=cycle_duration_seconds),
            )
        )
        tick_at = service._utc_now()
        manifest = dict(session.input_manifest or {})
        manifest["last_intraday_tick_completed_at"] = tick_at.isoformat()
        manifest["last_intraday_tick_error"] = str(exc)
        manifest["last_intraday_tick_error_type"] = type(exc).__name__
        manifest.update(guard.to_manifest_patch())
        session.input_manifest = manifest
        session.last_intraday_tick_at = tick_at
        service.db.commit()
    except Exception:
        logger.debug("盘中负载失败状态记录失败", exc_info=True)


def _execute_intraday_impl(
    service: "PaperTradingService",
    session_id: int,
    now_cst: datetime,
    *,
    force: bool = False,
    cycle_monotonic_start: float | None = None,
) -> dict[str, Any]:
    if now_cst.tzinfo is None:
        now_cst = now_cst.replace(tzinfo=_CST)
    else:
        now_cst = now_cst.astimezone(_CST)

    trade_date = now_cst.date().isoformat()
    slot_label = now_cst.strftime("%H%M")
    cycle_monotonic_start = cycle_monotonic_start or _time_mod.monotonic()
    interval_seconds = settings.paper_trading_intraday_interval_seconds
    session = service._get_session(session_id)
    if session.status != "active":
        raise ValueError(f"会话 {session_id} 当前状态为 {session.status}，无法执行")

    live_group = service.db.get(service._strategy_group_model(), session.group_id)
    if live_group is None:
        raise ValueError(f"策略组 {session.group_id} 不存在")
    group = service._materialize_frozen_group(
        session.group_id,
        session.group_snapshot,
        session.action_policy_snapshot,
    )

    if not force and not _is_now_in_market_session(now_cst):
        return {
            "trade_date": trade_date,
            "tick_time": now_cst.isoformat(),
            "trades_count": 0,
            "open_count": 0,
            "exit_count": 0,
            "skipped": True,
            "reason": "当前不在盘中执行窗口",
        }

    members = service._materialize_frozen_members(
        session.group_id,
        (session.group_snapshot or {}).get("members", []),
    )
    strategies, weights, params_overrides = _load_intraday_strategies(service, members)
    if not strategies:
        return {
            "trade_date": trade_date,
            "tick_time": now_cst.isoformat(),
            "trades_count": 0,
            "open_count": 0,
            "exit_count": 0,
            "skipped": True,
            "reason": "当前策略组无可盘中执行策略",
        }
    entry_start, entry_end = _resolve_window(
        group.execution_constraints.get("entry_time_window")
        if isinstance(group.execution_constraints, dict)
        else None,
        settings.paper_trading_intraday_entry_start,
        settings.paper_trading_intraday_entry_end,
    )
    exit_start, exit_end = _resolve_window(
        group.execution_constraints.get("exit_time_window")
        if isinstance(group.execution_constraints, dict)
        else None,
        settings.paper_trading_intraday_exit_start,
        settings.paper_trading_intraday_exit_end,
    )
    in_entry_window = _is_now_in_custom_window(now_cst, entry_start, entry_end)
    in_exit_window = _is_now_in_custom_window(now_cst, exit_start, exit_end)

    _apply_loss_budget(service, session, session_id)

    gateway = service._get_realtime_market_provider()
    service.reconcile_orders(session_id)
    service.sync_positions(session_id)
    local_positions = service._load_local_positions(session_id)
    load_guard = _get_intraday_load_guard(session.id)
    load_decision = load_guard.begin_tick(
        session.id,
        interval_seconds,
        now_cst,
        session.input_manifest,
    )
    (
        base_candidates,
        execution_candidates,
        execution_prefilter_status,
        selection_filter_status,
        market_cap_coverage_summary,
        selection_filter_notes,
        field_contracts,
        used_snapshot_trade_date,
        stale_snapshot,
    ) = service._get_execution_candidates(
        session.group_id,
        group.selection_filters,
        trade_date=trade_date,
        prefer_snapshot=True,
        snapshot_only=True,
        snapshot_fallback_trade_days=0,
        universe_scope=group.universe_scope,
    )
    candidates = list(
        dict.fromkeys(
            [
                *local_positions.keys(),
                *execution_candidates,
            ]
        )
    )
    original_runtime_candidate_count = len(candidates)
    candidates = load_guard.slice_candidates(candidates, local_positions, load_decision)
    candidate_budget_applied = len(candidates) < original_runtime_candidate_count
    if candidate_budget_applied:
        logger.info(
            "paper intraday candidate budget applied: session=%s candidates=%s budget=%s sliced_to=%s",
            session.id,
            original_runtime_candidate_count,
            load_decision.candidate_budget,
            len(candidates),
        )
    for lane_name in (
        "minute_bars",
        "sector_data",
        "dragon_tiger",
        "northbound",
        "events",
        "xueqiu_hot_stock",
        "new_entries",
    ):
        load_guard.should_enable_lane(
            lane_name,
            load_decision,
            _remaining_cycle_seconds(cycle_monotonic_start, interval_seconds),
        )
    load_shed_removed_strategies = _drop_strategies_for_disabled_lanes(
        service,
        strategies,
        weights,
        params_overrides,
        load_decision.disabled_data_lanes,
    )
    minute_strategies_disabled = "minute_bars" in load_decision.disabled_data_lanes
    if load_decision.state is IntradayLoadState.open:
        logger.warning(
            "paper intraday load breaker open: session=%s reason=%s disabled_lanes=%s candidates=%s",
            session.id,
            load_decision.reason,
            list(load_decision.disabled_data_lanes),
            len(candidates),
        )
    elif load_decision.state is not IntradayLoadState.closed:
        logger.warning(
            "paper intraday load shedding active: session=%s state=%s reason=%s disabled_lanes=%s removed_strategies=%s",
            session.id,
            load_decision.state.value,
            load_decision.reason,
            list(load_decision.disabled_data_lanes),
            sorted(load_shed_removed_strategies),
        )
    requirements = resolve_strategy_data_requirements(
        service.registry, strategies.keys()
    )
    service._update_runtime_candidate_manifest(
        session,
        base_candidate_symbols=base_candidates,
        execution_candidate_symbols=execution_candidates,
        position_symbols=list(local_positions.keys()),
        execution_prefilter_status=execution_prefilter_status,
        selection_filter_status=selection_filter_status,
        market_cap_coverage_summary=market_cap_coverage_summary,
        selection_filter_notes=selection_filter_notes,
        field_contracts=field_contracts,
        candidate_trade_date=used_snapshot_trade_date,
        used_snapshot_trade_date=used_snapshot_trade_date,
        stale_snapshot=stale_snapshot,
    )
    tick_started_at = service._utc_now()
    started_manifest = _refresh_manifest_candidate_counts_from_group_snapshot(
        session=session,
        group=group,
        trade_date=trade_date,
        tick_at=tick_started_at,
    )
    started_manifest["last_intraday_tick_started_at"] = tick_started_at.isoformat()
    started_manifest["candidate_trade_date"] = used_snapshot_trade_date
    started_manifest["used_snapshot_trade_date"] = used_snapshot_trade_date
    started_manifest["stale_snapshot"] = stale_snapshot
    started_manifest["runtime_candidate_count"] = len(candidates)
    started_manifest["runtime_candidate_count_before_overload"] = (
        original_runtime_candidate_count
    )
    started_manifest["candidate_count_before_budget"] = original_runtime_candidate_count
    started_manifest["candidate_count_after_budget"] = len(candidates)
    started_manifest["candidate_budget"] = load_decision.candidate_budget
    started_manifest["runtime_overload_pruned"] = False
    started_manifest["runtime_candidate_limit"] = (
        settings.paper_trading_intraday_runtime_candidate_limit
    )
    started_manifest["intraday_minute_strategies_disabled"] = minute_strategies_disabled
    started_manifest.update(load_guard.to_manifest_patch())
    session.input_manifest = started_manifest
    service.db.commit()

    gateway.prefetch_snapshots(candidates)
    td = now_cst.date()
    lookback_start = (td - timedelta(days=60)).isoformat()
    intraday_daily_bars_cache = _load_intraday_daily_bars_cache(
        service,
        candidates,
        start_date=lookback_start,
        end_date=(td - timedelta(days=1)).isoformat(),
    )
    decision_time = now_cst.replace(second=0, microsecond=0)
    need_minute = requirements.need_minute_bars
    provider_timeout_detected = False

    # ------------------------------------------------------------------
    # 加载当日事件数据（按 trade_date 缓存，盘中首次 tick 拉取，后续复用）
    # ------------------------------------------------------------------
    events_by_symbol: dict[str, list[Any]] = {}
    scores_by_symbol: dict[str, dict[str, Any]] = {}
    events_cold_fetch_enabled = load_guard.should_enable_lane(
        "events",
        load_decision,
        _remaining_cycle_seconds(cycle_monotonic_start, interval_seconds),
    )
    need_events = bool(
        set(strategies.keys())
        & (_EVENT_INTRADAY_STRATEGIES | _NORTHBOUND_INTRADAY_STRATEGIES)
    )
    if not need_events:
        day_events: list["RawEventItem"] = []
        day_event_scores: dict[str, "EventScoreResult"] = {}
    elif _event_cache.get(trade_date) is not None:
        day_events, day_event_scores = _event_cache[trade_date]
    elif not events_cold_fetch_enabled:
        day_events = []
        day_event_scores = {}
    else:
        day_events: list["RawEventItem"] = []
        day_event_scores: dict[str, "EventScoreResult"] = {}
        event_cacheable = False
        try:
            ep = service._get_event_provider()
            market_events_result = ep.fetch_market_events(trade_date, page_size=50)
            provider_timeout_detected = (
                provider_timeout_detected
                or _provider_result_timed_out(market_events_result)
            )
            if market_events_result.available:
                day_events = market_events_result.data or []
                if day_events:
                    day_event_scores = ep.score_events(
                        day_events,
                        context_type="paper_trading",
                        context_id=session.id,
                        use_business_context=False,
                    )
                event_cacheable = True
        except Exception as exc:
            provider_timeout_detected = (
                provider_timeout_detected or _is_provider_timeout_error(exc)
            )
            logger.debug(
                "盘中事件数据加载失败 | trade_date=%s", trade_date, exc_info=True
            )
        if event_cacheable:
            # 清除过期日期缓存，仅保留当天；失败场景不写缓存，允许后续 tick 重试
            _event_cache.clear()
            _symbol_event_view_cache.clear()
            _event_cache[trade_date] = (day_events, day_event_scores)

    for e in day_events:
        sym = getattr(e, "symbol", "")
        events_by_symbol.setdefault(sym, []).append(e)
    for fp, score in day_event_scores.items():
        sym = getattr(score, "symbol", "")
        scores_by_symbol.setdefault(sym, {})[fp] = score

    # ------------------------------------------------------------------
    # 加载当日北向资金标的级数据（30 分钟 TTL 缓存，按 trade_date 维护）
    # ------------------------------------------------------------------
    day_northbound: dict[str, float] = {}
    need_northbound = bool(set(strategies.keys()) & _NORTHBOUND_INTRADAY_STRATEGIES)
    if need_northbound:
        northbound_trade_date = (
            _resolve_prev_trade_date(service, trade_date) or trade_date
        )
        nb_cached = _northbound_cache.get(trade_date)
        if nb_cached is not None:
            nb_data, nb_fetched_at = nb_cached
            if (_time_mod.monotonic() - nb_fetched_at) < _NORTHBOUND_INTRADAY_TTL:
                day_northbound = nb_data
            else:
                nb_cached = None  # 过期，重新拉取
                if not load_guard.should_enable_lane(
                    "northbound",
                    load_decision,
                    _remaining_cycle_seconds(cycle_monotonic_start, interval_seconds),
                ):
                    day_northbound = nb_data

        if nb_cached is None and load_guard.should_enable_lane(
            "northbound",
            load_decision,
            _remaining_cycle_seconds(cycle_monotonic_start, interval_seconds),
        ):
            try:
                nb_result = service.provider.get_northbound_stock_statistics(
                    northbound_trade_date,
                    skip_cache=True,
                )
                provider_timeout_detected = (
                    provider_timeout_detected or _provider_result_timed_out(nb_result)
                )
                if nb_result.available and nb_result.data:
                    day_northbound = nb_result.data
                    _northbound_cache.clear()
                    _northbound_cache[trade_date] = (
                        day_northbound,
                        _time_mod.monotonic(),
                    )
                elif _provider_result_timed_out(nb_result):
                    old = _northbound_cache.get(trade_date)
                    if old is not None:
                        day_northbound = old[0]
                elif nb_result.status == ProviderStatus.MISSING_DATA:
                    _northbound_cache.clear()
                    _northbound_cache[trade_date] = ({}, _time_mod.monotonic())
                else:
                    # API 返回空/缺失：尝试回退上一次成功缓存
                    old = _northbound_cache.get(trade_date)
                    if old is not None:
                        day_northbound = old[0]
            except Exception as exc:
                provider_timeout_detected = (
                    provider_timeout_detected or _is_provider_timeout_error(exc)
                )
                logger.debug(
                    "盘中北向资金数据加载失败 | trade_date=%s",
                    trade_date,
                    exc_info=True,
                )
                # 拉取异常：回退上一次成功缓存（若有）
                old = _northbound_cache.get(trade_date)
                if old is not None:
                    day_northbound = old[0]

    # ------------------------------------------------------------------
    # 加载 T-1 龙虎榜数据（静态盘后数据，按 trade_date 缓存一天）
    # ------------------------------------------------------------------
    day_dragon_tiger: list[Any] = []
    need_dragon_tiger = bool(set(strategies.keys()) & _DRAGON_TIGER_INTRADAY_STRATEGIES)
    if need_dragon_tiger:
        dt_cached = _dragon_tiger_cache.get(trade_date)
        if dt_cached is not None:
            day_dragon_tiger = dt_cached[1]
        elif load_guard.should_enable_lane(
            "dragon_tiger",
            load_decision,
            _remaining_cycle_seconds(cycle_monotonic_start, interval_seconds),
        ):
            try:
                prev_td = _resolve_prev_trade_date(service, trade_date)
                if prev_td:
                    dt_result = service.provider.get_dragon_tiger_standardized(
                        prev_td,
                    )
                    provider_timeout_detected = (
                        provider_timeout_detected
                        or _provider_result_timed_out(dt_result)
                    )
                    if dt_result.available and dt_result.data:
                        day_dragon_tiger = dt_result.data
                    # 无论数据是否为空，只要请求成功即缓存，避免每 tick 重试
                    _dragon_tiger_cache.clear()
                    _dragon_tiger_cache[trade_date] = (prev_td, day_dragon_tiger)
            except Exception as exc:
                provider_timeout_detected = (
                    provider_timeout_detected or _is_provider_timeout_error(exc)
                )
                logger.debug(
                    "盘中龙虎榜 T-1 数据加载失败 | trade_date=%s",
                    trade_date,
                    exc_info=True,
                )

    # ------------------------------------------------------------------
    # 加载板块统计数据（15 分钟 TTL 缓存，依赖 northbound + dragon_tiger）
    # ------------------------------------------------------------------
    industry_map: dict[str, Any] | None = None
    day_sector_stats: dict[str, dict[str, Any]] | None = None
    ths_sector_map: dict[str, Any] | None = None
    day_ths_sector_stats: dict[str, dict[str, Any]] | None = None
    need_sector = requirements.need_sector_data
    if need_sector:
        sc_cached = _sector_cache.get(trade_date)
        if sc_cached is not None:
            sc_imap, sc_stats, sc_ths_map, sc_ths_stats, sc_fetched_at = sc_cached
            if (_time_mod.monotonic() - sc_fetched_at) < _SECTOR_INTRADAY_TTL:
                industry_map = sc_imap
                day_sector_stats = sc_stats
                ths_sector_map = sc_ths_map
                day_ths_sector_stats = sc_ths_stats
            else:
                sc_cached = None  # 过期，重新拉取
                if not load_guard.should_enable_lane(
                    "sector_data",
                    load_decision,
                    _remaining_cycle_seconds(cycle_monotonic_start, interval_seconds),
                ):
                    industry_map = sc_imap
                    day_sector_stats = sc_stats
                    ths_sector_map = sc_ths_map
                    day_ths_sector_stats = sc_ths_stats

        if sc_cached is None and load_guard.should_enable_lane(
            "sector_data",
            load_decision,
            _remaining_cycle_seconds(cycle_monotonic_start, interval_seconds),
        ):
            try:
                board_result = service.provider.get_industry_board_map()
                ths_result = service.provider.get_ths_sector_map()
                provider_timeout_detected = (
                    provider_timeout_detected
                    or _provider_result_timed_out(board_result)
                    or _provider_result_timed_out(ths_result)
                )
                if ths_result.available and ths_result.data:
                    ths_sector_map = ths_result.data
                if board_result.available and board_result.data:
                    industry_map = board_result.data
                realtime_returns = _build_realtime_returns_from_gateway(
                    gateway, candidates
                )
                if (
                    board_result.available
                    and board_result.data
                    and industry_map is not None
                ):
                    day_sector_stats = service._compute_sector_stats_simple(
                        industry_map=industry_map,
                        day_northbound=day_northbound,
                        day_dragon_tiger=day_dragon_tiger,
                        realtime_returns=realtime_returns,
                    )
                if ths_sector_map is not None:
                    day_ths_sector_stats = service._compute_sector_stats_simple(
                        industry_map={
                            "industry_to_symbols": ths_sector_map.get(
                                "sector_to_symbols", {}
                            ),
                        },
                        day_northbound=day_northbound,
                        day_dragon_tiger=day_dragon_tiger,
                        realtime_returns=realtime_returns,
                    )
                if day_sector_stats or day_ths_sector_stats:
                    _sector_cache.clear()
                    _sector_cache[trade_date] = (
                        industry_map or {},
                        day_sector_stats or {},
                        ths_sector_map or {},
                        day_ths_sector_stats or {},
                        _time_mod.monotonic(),
                    )
                else:
                    old = _sector_cache.get(trade_date)
                    if old is not None:
                        industry_map = old[0]
                        day_sector_stats = old[1]
                        ths_sector_map = old[2]
                        day_ths_sector_stats = old[3]
            except Exception as exc:
                provider_timeout_detected = (
                    provider_timeout_detected or _is_provider_timeout_error(exc)
                )
                logger.debug(
                    "盘中板块统计加载失败 | trade_date=%s",
                    trade_date,
                    exc_info=True,
                )
                # 拉取异常：回退上一次成功缓存（若有）
                old = _sector_cache.get(trade_date)
                if old is not None:
                    industry_map = old[0]
                    day_sector_stats = old[1]
                    ths_sector_map = old[2]
                    day_ths_sector_stats = old[3]

    open_signals: list[tuple[str, float, str, Any]] = []
    add_signals: list[tuple[str, float, str, Any]] = []
    reduce_signals: list[tuple[str, Any]] = []
    exit_signals: list[tuple[str, Any]] = []
    evaluated_count = 0
    partial_evaluation = False
    partial_evaluation_reason = ""
    day_xueqiu_hot_stock: dict[str, Any] | None = None
    if load_guard.should_enable_lane(
        "xueqiu_hot_stock",
        load_decision,
        _remaining_cycle_seconds(cycle_monotonic_start, interval_seconds),
    ):
        try:
            xueqiu_hot_result = service._load_xueqiu_hot_stock()
            provider_timeout_detected = (
                provider_timeout_detected
                or _provider_result_timed_out(xueqiu_hot_result)
            )
            if xueqiu_hot_result.available and isinstance(xueqiu_hot_result.data, dict):
                day_xueqiu_hot_stock = xueqiu_hot_result.data
        except Exception as exc:
            provider_timeout_detected = (
                provider_timeout_detected or _is_provider_timeout_error(exc)
            )
            logger.debug("盘中雪球热股加载失败", exc_info=True)

    for symbol in candidates:
        remaining_seconds = _remaining_cycle_seconds(
            cycle_monotonic_start,
            interval_seconds,
        )
        if not load_guard.should_continue_candidate_loop(
            evaluated_count,
            remaining_seconds,
            has_position=symbol in local_positions,
        ):
            partial_evaluation = True
            partial_evaluation_reason = "deadline_reserved_for_orders"
            load_decision.partial_evaluation = True
            load_decision.partial_evaluation_reason = partial_evaluation_reason
            break
        snapshot = gateway.get_snapshot(
            symbol, include_bridge=symbol in local_positions
        )
        if snapshot is None or snapshot.last_price is None:
            continue
        daily_bars = _build_intraday_daily_bars(
            service,
            symbol,
            lookback_start,
            trade_date,
            snapshot,
            intraday_daily_bars_cache,
        )
        if daily_bars is None or daily_bars.empty:
            continue

        minute_bars = None
        if need_minute and load_guard.should_enable_lane(
            "minute_bars",
            load_decision,
            _remaining_cycle_seconds(cycle_monotonic_start, interval_seconds),
        ):
            try:
                minute_result = gateway.get_minute_bars(symbol, trade_date, freq="5")
                provider_timeout_detected = (
                    provider_timeout_detected
                    or _provider_result_timed_out(minute_result)
                )
                if minute_result.available and minute_result.data is not None:
                    minute_bars = _patch_minute_bars(minute_result.data, snapshot)
                elif minute_result.status == ProviderStatus.ERROR:
                    provider_timeout_detected = (
                        provider_timeout_detected
                        or _is_provider_timeout_error(
                            RuntimeError(minute_result.error_message or "")
                        )
                    )
            except Exception as exc:
                provider_timeout_detected = (
                    provider_timeout_detected or _is_provider_timeout_error(exc)
                )
                logger.debug(
                    "盘中分钟线加载失败 | trade_date=%s symbol=%s",
                    trade_date,
                    symbol,
                    exc_info=True,
                )

        # 板块数据：从预计算的 day_sector_stats 中提取该标的的板块信息
        symbol_event_cache_key = (trade_date, symbol)
        if not need_events:
            symbol_events = []
            symbol_event_scores = {}
        elif symbol_event_cache_key in _symbol_event_view_cache:
            symbol_events, symbol_event_scores = _symbol_event_view_cache[
                symbol_event_cache_key
            ]
        elif load_guard.should_enable_lane(
            "events",
            load_decision,
            _remaining_cycle_seconds(cycle_monotonic_start, interval_seconds),
        ):
            symbol_events, symbol_event_scores = (
                [],
                {},
            )
            try:
                symbol_events, symbol_event_scores = (
                    service._get_event_provider().build_symbol_event_view(
                        symbol=symbol,
                        trade_date=trade_date,
                        base_events=events_by_symbol.get(symbol, []),
                        base_scores=scores_by_symbol.get(symbol, {}),
                        context_type="paper_trading",
                        context_id=session.id,
                        allow_cold_fetch=False,
                        allow_llm_score=False,
                    )
                )
                _symbol_event_view_cache[symbol_event_cache_key] = (
                    symbol_events,
                    symbol_event_scores,
                )
            except Exception as exc:
                provider_timeout_detected = (
                    provider_timeout_detected or _is_provider_timeout_error(exc)
                )
                logger.debug(
                    "盘中标的事件视图构建失败 | trade_date=%s symbol=%s",
                    trade_date,
                    symbol,
                    exc_info=True,
                )
        else:
            symbol_events = []
            symbol_event_scores = {}

        # 板块数据：从预计算的 day_sector_stats 中提取该标的的板块信息
        sector_data = resolve_symbol_sector_data(
            symbol=symbol,
            baostock_map=industry_map,
            baostock_stats=day_sector_stats,
            ths_sector_map=ths_sector_map,
            ths_sector_stats=day_ths_sector_stats,
        )

        evaluation = evaluate_symbol_strategies(
            symbol=symbol,
            trade_date=trade_date,
            daily_bars=daily_bars,
            minute_bars=minute_bars,
            northbound=day_northbound.get(symbol) if day_northbound else None,
            dragon_tiger=day_dragon_tiger,
            events=symbol_events,
            event_scores=symbol_event_scores,
            sector_data=sector_data,
            extra_context=service._build_strategy_extra_context(
                symbol,
                quote_snapshot={
                    "last_price": snapshot.last_price,
                    "open_price": snapshot.open_price,
                    "high_price": snapshot.high_price,
                    "low_price": snapshot.low_price,
                    "prev_close": snapshot.prev_close,
                    "sources": snapshot.sources,
                },
                xueqiu_hot_stock=day_xueqiu_hot_stock,
            ),
            strategies=strategies,
            registry=service.registry,
            params_overrides=params_overrides,
            weights=weights,
            signal_threshold=group.signal_threshold,
            avoid_policy=group.avoid_policy,
            weight_mode=group.weight_mode,
            action_policy=group.action_policy or {},
            has_position=(
                symbol in local_positions and local_positions[symbol].quantity > 0
            ),
            logger=logger,
        )
        factor_cache = evaluation.factor_cache
        hunt_results = evaluation.hunt_results
        aggregated = evaluation.aggregated
        _upsert_intraday_decision_snapshot(
            service=service,
            session_id=session.id,
            symbol=symbol,
            decision_time=decision_time,
            hunt_results=hunt_results,
            aggregated=aggregated,
        )
        evaluated_count += 1

        trigger_code = str(aggregated.detail.get("top_hunt_code", ""))
        if in_entry_window and aggregated.verdict == ActionVerdict.OPEN:
            if load_guard.should_enable_lane(
                "new_entries",
                load_decision,
                _remaining_cycle_seconds(cycle_monotonic_start, interval_seconds),
            ):
                open_signals.append(
                    (symbol, aggregated.hunt_score or 0.0, trigger_code, snapshot)
                )
        if in_entry_window and aggregated.verdict == ActionVerdict.ADD:
            if not load_decision.protective_exit_only:
                add_signals.append(
                    (symbol, aggregated.hunt_score or 0.0, trigger_code, snapshot)
                )
        if (
            in_exit_window
            and symbol in local_positions
            and (
                aggregated.verdict == ActionVerdict.EXIT
                or (
                    aggregated.verdict == ActionVerdict.BLOCK_NEW_ENTRY
                    and aggregated.avoid_hits
                )
            )
        ):
            exit_signals.append((symbol, snapshot))
        if (
            in_exit_window
            and symbol in local_positions
            and aggregated.verdict == ActionVerdict.REDUCE
        ):
            reduce_signals.append((symbol, snapshot))

    service.db.commit()

    # time_stop_days 超时止损
    time_stop_holding_days: dict[str, int] = {}
    time_stop_days = int((group.action_policy or {}).get("time_stop_days", 0))
    if time_stop_days > 0 and in_exit_window:
        time_stop_exits = service._detect_time_stop_exits(
            session_id, local_positions, trade_date, time_stop_days
        )
        existing_exit_symbols = {s for s, _ in exit_signals}
        for sym, holding_days in time_stop_exits.items():
            time_stop_holding_days[sym] = holding_days
            if sym not in existing_exit_symbols and sym in local_positions:
                snapshot = gateway.get_snapshot(sym, include_bridge=True)
                if snapshot is not None:
                    exit_signals.append((sym, snapshot))

    exit_count = 0
    sell_reject_cooldown_cache: dict[tuple[str, str], bool] = {}
    if in_exit_window and _is_now_in_market_session(datetime.now(_CST)):
        open_sell_trade_map = service.get_open_sell_trade_map(session_id)
        uncertain_sell_cache: dict[str, bool] = {}
        for symbol, snapshot in exit_signals:
            pos = local_positions.get(symbol)
            if pos is None or pos.quantity <= 0:
                continue
            existing_open_sells = open_sell_trade_map.get(symbol, [])
            if existing_open_sells:
                logger.info(
                    "paper intraday skip exit: session=%s tick=%s symbol=%s reason=open_sell_exists open_sell_count=%s",
                    session.id,
                    now_cst.isoformat(),
                    symbol,
                    len(existing_open_sells),
                )
                continue
            if _should_skip_symbol_for_recommended_action(
                service,
                session.id,
                trade_date,
                symbol,
                RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY,
                sell_reject_cooldown_cache,
            ):
                continue
            if _should_skip_symbol_for_uncertain_submission(
                service,
                session.id,
                trade_date,
                symbol,
                uncertain_sell_cache,
            ):
                continue
            priced_snapshot = (
                gateway.get_snapshot(symbol, include_bridge=True) or snapshot
            )
            sellable_summary = analyze_sellable_quantity_from_trade_log(
                service, session.id, symbol, pos.quantity, trade_date
            )
            sellable_qty = int(sellable_summary["sellable_qty"] or 0)
            if sellable_qty <= 0:
                if symbol in time_stop_holding_days:
                    logger.info(
                        "paper intraday time_stop skipped: session=%s tick=%s symbol=%s reason=no_sellable_qty holding_days=%s threshold=%s position_qty=%s sellable_qty=%s detail_reason=%s bought_today=%s sold_today=%s open_sell_frozen=%s uncertain_sell_frozen=%s",
                        session.id,
                        now_cst.isoformat(),
                        symbol,
                        time_stop_holding_days[symbol],
                        time_stop_days,
                        pos.quantity,
                        sellable_qty,
                        sellable_summary.get("reason"),
                        sellable_summary.get("bought_today"),
                        sellable_summary.get("sold_today"),
                        sellable_summary.get("open_sell_frozen"),
                        sellable_summary.get("uncertain_sell_frozen"),
                    )
                continue
            price = priced_snapshot.best_bid_price or priced_snapshot.last_price
            if price is None or price <= 0:
                continue
            prev_close = priced_snapshot.prev_close or service._get_prev_close(
                symbol, trade_date
            )
            trigger = (
                "intraday_time_stop"
                if symbol in time_stop_holding_days
                else "intraday_exit_signal"
            )
            if symbol in time_stop_holding_days:
                logger.info(
                    "time_stop: session=%s tick=%s symbol=%s holding_days=%s >= %s sellable_qty=%s, 准备退出",
                    session.id,
                    now_cst.isoformat(),
                    symbol,
                    time_stop_holding_days[symbol],
                    time_stop_days,
                    sellable_qty,
                )
            trade = service._place_sell_order(
                session=session,
                symbol=symbol,
                quantity=sellable_qty,
                trade_date=trade_date,
                trigger_code=trigger,
                prev_close=prev_close,
                price=price,
                slot_label=slot_label,
            )
            if (
                trade is not None
                and isinstance(trade.extra, dict)
                and str(trade.extra.get("recommended_action") or "").strip().lower()
                == RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY
            ):
                sell_reject_cooldown_cache[
                    (symbol, RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY)
                ] = True
            if trade is not None and service._counts_as_effective_order(trade):
                exit_count += 1
                if service._is_open_sell_order_status(trade.order_status):
                    open_sell_trade_map.setdefault(symbol, []).append(trade)
                service._link_decision_snapshot_to_trade(session.id, trade, trade_date)

        reduce_fraction = float((group.action_policy or {}).get("reduce_fraction", 0.5))
        for symbol, snapshot in reduce_signals:
            pos = local_positions.get(symbol)
            if pos is None or pos.quantity <= 0:
                continue
            existing_open_sells = open_sell_trade_map.get(symbol, [])
            if existing_open_sells:
                logger.info(
                    "paper intraday skip reduce: session=%s tick=%s symbol=%s reason=open_sell_exists open_sell_count=%s",
                    session.id,
                    now_cst.isoformat(),
                    symbol,
                    len(existing_open_sells),
                )
                continue
            if _should_skip_symbol_for_recommended_action(
                service,
                session.id,
                trade_date,
                symbol,
                RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY,
                sell_reject_cooldown_cache,
            ):
                continue
            if _should_skip_symbol_for_uncertain_submission(
                service,
                session.id,
                trade_date,
                symbol,
                uncertain_sell_cache,
            ):
                continue
            reduce_qty = (
                int(pos.quantity * reduce_fraction / service._lot_size())
                * service._lot_size()
            )
            if reduce_qty <= 0:
                continue
            priced_snapshot = (
                gateway.get_snapshot(symbol, include_bridge=True) or snapshot
            )
            sellable_qty = _estimate_sellable_quantity(
                service, session.id, symbol, pos.quantity, trade_date
            )
            sellable_qty = min(sellable_qty, reduce_qty)
            if sellable_qty <= 0:
                continue
            price = priced_snapshot.best_bid_price or priced_snapshot.last_price
            if price is None or price <= 0:
                continue
            prev_close = priced_snapshot.prev_close or service._get_prev_close(
                symbol, trade_date
            )
            trade = service._place_sell_order(
                session=session,
                symbol=symbol,
                quantity=sellable_qty,
                trade_date=trade_date,
                trigger_code="intraday_reduce_signal",
                prev_close=prev_close,
                price=price,
                slot_label=slot_label,
            )
            if (
                trade is not None
                and isinstance(trade.extra, dict)
                and str(trade.extra.get("recommended_action") or "").strip().lower()
                == RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY
            ):
                sell_reject_cooldown_cache[
                    (symbol, RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY)
                ] = True
            if trade is not None and service._counts_as_effective_order(trade):
                exit_count += 1
                if service._is_open_sell_order_status(trade.order_status):
                    open_sell_trade_map.setdefault(symbol, []).append(trade)
                service._link_decision_snapshot_to_trade(session.id, trade, trade_date)

    open_count = 0
    reconciled_orders = service.reconcile_orders(session_id)
    bridge_snap = service.bridge.get_account_snapshot()
    available_cash = session.current_cash
    if bridge_snap is not None:
        available_cash = float(bridge_snap.get("available_cash", available_cash))
    open_buy_trade_map = service.get_open_buy_trade_map(session_id)
    logger.info(
        "paper intraday tick: session=%s tick=%s reconciled_orders=%s open_buy_orders=%s available_cash=%.2f",
        session_id,
        now_cst.isoformat(),
        len(reconciled_orders),
        sum(len(trades) for trades in open_buy_trade_map.values()),
        available_cash,
    )
    active_positions = sum(1 for p in local_positions.values() if p.quantity > 0)

    new_entries_enabled = load_guard.should_enable_lane(
        "new_entries",
        load_decision,
        _remaining_cycle_seconds(cycle_monotonic_start, interval_seconds),
    )
    if (
        in_entry_window
        and new_entries_enabled
        and _is_now_in_market_session(datetime.now(_CST))
    ):
        add_signals.sort(key=lambda item: item[1], reverse=True)
        open_signals.sort(key=lambda item: item[1], reverse=True)
        for symbol, _score, trigger_code, snapshot in add_signals:
            if symbol not in local_positions or local_positions[symbol].quantity <= 0:
                continue
            if service._is_symbol_in_entry_cooldown(
                session.id, symbol, trade_date, group
            ):
                continue
            existing_open_buys = open_buy_trade_map.get(symbol, [])
            if existing_open_buys:
                logger.info(
                    "paper intraday skip add: session=%s tick=%s symbol=%s reason=open_buy_exists open_buy_count=%s",
                    session.id,
                    now_cst.isoformat(),
                    symbol,
                    len(existing_open_buys),
                )
                continue
            priced_snapshot = (
                gateway.get_snapshot(symbol, include_bridge=True) or snapshot
            )
            price = priced_snapshot.best_ask_price or priced_snapshot.last_price
            if price is None or price <= 0:
                continue
            prev_close = priced_snapshot.prev_close or service._get_prev_close(
                symbol, trade_date
            )
            max_invest = group.max_position_pct * (
                available_cash
                + sum(
                    (p.market_value or p.quantity * (p.avg_cost or 0))
                    for p in local_positions.values()
                    if p.quantity > 0
                )
            )
            reserved_cash = compute_reserved_cash(
                group.risk_budget,
                available_cash
                + sum(
                    (p.market_value or p.quantity * (p.avg_cost or 0))
                    for p in local_positions.values()
                    if p.quantity > 0
                ),
            )
            current_position_value = local_positions[symbol].quantity * price
            remaining_invest = max(0.0, max_invest - current_position_value)
            max_by_pct = (
                int(remaining_invest / price / service._lot_size())
                * service._lot_size()
            )
            max_by_cash = (
                int(
                    max(0.0, available_cash - reserved_cash)
                    / price
                    / service._lot_size()
                )
                * service._lot_size()
            )
            qty = min(max_by_pct, max_by_cash)
            if qty <= 0:
                logger.info(
                    "paper intraday skip add: session=%s tick=%s symbol=%s reason=qty_non_positive price=%.4f available_cash=%.2f max_by_pct=%s max_by_cash=%s qty=%s",
                    session.id,
                    now_cst.isoformat(),
                    symbol,
                    price,
                    available_cash,
                    max_by_pct,
                    max_by_cash,
                    qty,
                )
                continue
            trade = service._place_buy_order(
                session=session,
                symbol=symbol,
                quantity=qty,
                price=price,
                trade_date=trade_date,
                trigger_code=trigger_code,
                prev_close=prev_close,
                slot_label=slot_label,
            )
            if trade is not None and service._counts_as_effective_order(trade):
                open_count += 1
                available_cash -= qty * price
                if service._is_open_buy_order_status(trade.order_status):
                    open_buy_trade_map.setdefault(symbol, []).append(trade)
                service._link_decision_snapshot_to_trade(session.id, trade, trade_date)

        for symbol, _score, trigger_code, snapshot in open_signals:
            if symbol in local_positions and local_positions[symbol].quantity > 0:
                continue
            if service._is_symbol_in_entry_cooldown(
                session.id, symbol, trade_date, group
            ):
                continue
            if active_positions >= group.max_positions:
                break
            existing_open_buys = open_buy_trade_map.get(symbol, [])
            if existing_open_buys:
                logger.info(
                    "paper intraday skip open: session=%s tick=%s symbol=%s reason=open_buy_exists open_buy_count=%s",
                    session.id,
                    now_cst.isoformat(),
                    symbol,
                    len(existing_open_buys),
                )
                continue
            priced_snapshot = (
                gateway.get_snapshot(symbol, include_bridge=True) or snapshot
            )
            price = priced_snapshot.best_ask_price or priced_snapshot.last_price
            if price is None or price <= 0:
                continue
            prev_close = priced_snapshot.prev_close or service._get_prev_close(
                symbol, trade_date
            )
            max_invest = group.max_position_pct * (
                available_cash
                + sum(
                    (p.market_value or p.quantity * (p.avg_cost or 0))
                    for p in local_positions.values()
                    if p.quantity > 0
                )
            )
            reserved_cash = compute_reserved_cash(
                group.risk_budget,
                available_cash
                + sum(
                    (p.market_value or p.quantity * (p.avg_cost or 0))
                    for p in local_positions.values()
                    if p.quantity > 0
                ),
            )
            max_by_pct = (
                int(max_invest / price / service._lot_size()) * service._lot_size()
            )
            max_by_cash = (
                int(
                    max(0.0, available_cash - reserved_cash)
                    / price
                    / service._lot_size()
                )
                * service._lot_size()
            )
            qty = min(max_by_pct, max_by_cash)
            if qty <= 0:
                logger.info(
                    "paper intraday skip open: session=%s tick=%s symbol=%s reason=qty_non_positive price=%.4f available_cash=%.2f max_by_pct=%s max_by_cash=%s qty=%s",
                    session.id,
                    now_cst.isoformat(),
                    symbol,
                    price,
                    available_cash,
                    max_by_pct,
                    max_by_cash,
                    qty,
                )
                continue
            trade = service._place_buy_order(
                session=session,
                symbol=symbol,
                quantity=qty,
                price=price,
                trade_date=trade_date,
                trigger_code=trigger_code,
                prev_close=prev_close,
                slot_label=slot_label,
            )
            if trade is not None and service._counts_as_effective_order(trade):
                open_count += 1
                available_cash -= qty * price
                active_positions += 1
                if service._is_open_buy_order_status(trade.order_status):
                    open_buy_trade_map.setdefault(symbol, []).append(trade)
                service._link_decision_snapshot_to_trade(session.id, trade, trade_date)

    synced_positions = service.sync_positions(session_id)
    service.reconcile_orders(session_id)
    tick_at = service._utc_now()
    session.last_intraday_tick_at = tick_at
    cycle_duration_seconds = _time_mod.monotonic() - cycle_monotonic_start
    cycle_lag_seconds = max(0.0, cycle_duration_seconds - float(interval_seconds))
    deadline_ratio = cycle_duration_seconds / max(float(interval_seconds), 1.0)
    per_symbol_eval_ms = (
        (cycle_duration_seconds * 1000.0) / evaluated_count
        if evaluated_count > 0
        else 0.0
    )
    completed_decision = load_guard.complete_tick(
        IntradayLoadMetrics(
            session_id=session.id,
            interval_seconds=interval_seconds,
            now_cst=now_cst,
            cycle_duration_seconds=cycle_duration_seconds,
            cycle_lag_seconds=cycle_lag_seconds,
            deadline_ratio=deadline_ratio,
            ewma_duration_seconds=load_decision.ewma_duration_seconds,
            per_symbol_eval_ms=per_symbol_eval_ms,
            ewma_per_symbol_eval_ms=load_decision.ewma_per_symbol_eval_ms,
            candidate_budget=load_decision.candidate_budget,
            candidate_count_before_budget=original_runtime_candidate_count,
            candidate_count_after_budget=len(candidates),
            load_shed_applied=load_decision.load_shed_applied,
            disabled_data_lanes=load_decision.disabled_data_lanes,
            partial_evaluation=partial_evaluation,
            partial_evaluation_reason=partial_evaluation_reason,
            provider_timeout=provider_timeout_detected,
            cycle_start_at=now_cst,
            cycle_completed_at=now_cst + timedelta(seconds=cycle_duration_seconds),
        )
    )
    if completed_decision.state is IntradayLoadState.open:
        logger.warning(
            "paper intraday load breaker open: session=%s reason=%s duration=%.3f deadline_ratio=%.3f lag=%.3f",
            session.id,
            completed_decision.reason,
            cycle_duration_seconds,
            deadline_ratio,
            cycle_lag_seconds,
        )
    elif completed_decision.load_shed_applied:
        logger.warning(
            "paper intraday load shedding active: session=%s state=%s reason=%s duration=%.3f deadline_ratio=%.3f disabled_lanes=%s",
            session.id,
            completed_decision.state.value,
            completed_decision.reason,
            cycle_duration_seconds,
            deadline_ratio,
            list(completed_decision.disabled_data_lanes),
        )

    # 刷新 input_manifest 中的盘中心跳和候选数
    manifest = _refresh_manifest_candidate_counts_from_group_snapshot(
        session=session,
        group=group,
        trade_date=trade_date,
        tick_at=tick_at,
    )
    manifest["last_intraday_tick_at"] = tick_at.isoformat()
    manifest["last_intraday_tick_completed_at"] = tick_at.isoformat()
    manifest["runtime_candidate_count"] = len(candidates)
    manifest["runtime_candidate_count_before_overload"] = (
        original_runtime_candidate_count
    )
    manifest["candidate_count_before_budget"] = original_runtime_candidate_count
    manifest["candidate_count_after_budget"] = len(candidates)
    manifest["runtime_overload_pruned"] = False
    manifest.update(load_guard.to_manifest_patch())
    session.input_manifest = manifest
    service.db.commit()

    return {
        "trade_date": trade_date,
        "tick_time": now_cst.isoformat(),
        "evaluated_count": evaluated_count,
        "trades_count": exit_count + open_count,
        "open_count": open_count,
        "exit_count": exit_count,
        "entry_window_open": in_entry_window,
        "exit_window_open": in_exit_window,
        "intraday_strategy_codes": sorted(strategies.keys()),
        "positions_synced": len(synced_positions),
        "intraday_load_state": completed_decision.state.value,
        "candidate_budget": completed_decision.candidate_budget,
        "load_shed_applied": completed_decision.load_shed_applied,
        "disabled_data_lanes": list(completed_decision.disabled_data_lanes),
        "candidate_trade_date": used_snapshot_trade_date,
        "used_snapshot_trade_date": used_snapshot_trade_date,
        "stale_snapshot": stale_snapshot,
        "selection_filter_status": selection_filter_status,
    }


def _load_intraday_strategies(
    service: "PaperTradingService",
    members: list["StrategyGroupMember"],
) -> tuple[dict[str, Any], dict[str, float], dict[str, dict[str, Any]]]:
    allowed_codes = (
        set(_BASE_INTRADAY_STRATEGIES)
        | _EVENT_INTRADAY_STRATEGIES
        | _NORTHBOUND_INTRADAY_STRATEGIES
        | _DRAGON_TIGER_INTRADAY_STRATEGIES
        | _SECTOR_INTRADAY_STRATEGIES
    )
    if service._get_realtime_market_provider().pytdx_enabled:
        allowed_codes |= _EXTENDED_INTRADAY_STRATEGIES

    strategies: dict[str, Any] = {}
    weights: dict[str, float] = {}
    params_overrides: dict[str, dict[str, Any]] = {}
    for member in members:
        if not getattr(member, "enabled", True):
            continue
        if member.strategy_code not in allowed_codes:
            continue
        meta = service.registry.get_meta(member.strategy_code)
        instance = service.registry.get_instance(member.strategy_code)
        if meta is None or instance is None or meta.status != StrategyStatus.ENABLED:
            continue
        strategies[member.strategy_code] = instance
        weights[member.strategy_code] = member.weight
        params_overrides[member.strategy_code] = member.params_override or {}
    return strategies, weights, params_overrides


def _drop_strategies_for_disabled_lanes(
    service: "PaperTradingService",
    strategies: dict[str, Any],
    weights: dict[str, float],
    params_overrides: dict[str, dict[str, Any]],
    disabled_data_lanes: tuple[str, ...],
) -> set[str]:
    removed: set[str] = set()
    disabled = set(disabled_data_lanes)
    strategy_codes: set[str] = set()
    if "events" in disabled:
        strategy_codes |= _EVENT_INTRADAY_STRATEGIES
    if "northbound" in disabled:
        strategy_codes |= _NORTHBOUND_INTRADAY_STRATEGIES
    if "dragon_tiger" in disabled:
        strategy_codes |= _DRAGON_TIGER_INTRADAY_STRATEGIES
    if "sector_data" in disabled:
        strategy_codes |= _SECTOR_INTRADAY_STRATEGIES
    if "minute_bars" in disabled:
        strategy_codes |= _EXTENDED_INTRADAY_STRATEGIES
        for code in list(strategies.keys()):
            meta = service.registry.get_meta(code)
            if meta is not None and "minute_bars" in meta.data_dependencies:
                strategy_codes.add(code)

    for code in strategy_codes:
        if code in strategies:
            removed.add(code)
        strategies.pop(code, None)
        weights.pop(code, None)
        params_overrides.pop(code, None)
    return removed


def _build_intraday_daily_bars(
    service: "PaperTradingService",
    symbol: str,
    start_date: str,
    trade_date: str,
    snapshot: Any,
    bars_cache: dict[str, pd.DataFrame] | None = None,
) -> pd.DataFrame | None:
    # 盘中阶段当天日线尚未收盘，仅请求至前一天；今天的 bar 由快照数据构造并追加
    from datetime import date as _date

    yesterday = (_date.fromisoformat(trade_date) - timedelta(days=1)).isoformat()
    cached = bars_cache.get(symbol) if bars_cache is not None else None
    if cached is not None:
        df = cached.copy()
    else:
        daily_result = service.provider.get_daily_bars(symbol, start_date, yesterday)
        if not daily_result.available or daily_result.data is None:
            return None
        df = daily_result.data.copy()
    if df.empty:
        return None
    if "date" not in df.columns:
        return None
    df["date"] = df["date"].astype(str).str[:10]
    hfq_prev_close = df.iloc[-1]["close"] if "close" in df.columns else None
    raw_prev_close = snapshot.prev_close
    adj_factor = 1.0
    if (
        hfq_prev_close is not None
        and raw_prev_close is not None
        and hfq_prev_close > 0
        and raw_prev_close > 0
    ):
        adj_factor = hfq_prev_close / raw_prev_close
    quote_row = {
        "date": trade_date,
        "open": snapshot.open_price * adj_factor if snapshot.open_price else None,
        "high": (snapshot.high_price or snapshot.last_price) * adj_factor
        if (snapshot.high_price or snapshot.last_price)
        else None,
        "low": (snapshot.low_price or snapshot.last_price) * adj_factor
        if (snapshot.low_price or snapshot.last_price)
        else None,
        "close": snapshot.last_price * adj_factor if snapshot.last_price else None,
        "volume": snapshot.volume,
        "amount": snapshot.amount,
        "turnover_rate": snapshot.turnover_rate
        if snapshot.turnover_rate is not None
        else (
            float(df.iloc[-1]["turnover_rate"])
            if not df.empty
            and "turnover_rate" in df.columns
            and pd.notna(df.iloc[-1].get("turnover_rate"))
            else None
        ),
    }
    if df["date"].iloc[-1] == trade_date:
        for key, value in quote_row.items():
            if value is None or key not in df.columns:
                continue
            df.at[df.index[-1], key] = value
    elif quote_row["close"] is not None:
        if snapshot.prev_close is not None and snapshot.last_price is not None:
            quote_row.setdefault(
                "pct_change",
                (snapshot.last_price - snapshot.prev_close) / snapshot.prev_close,
            )
        df = pd.concat([df, pd.DataFrame([quote_row])], ignore_index=True)
    return df


def _load_intraday_daily_bars_cache(
    service: "PaperTradingService",
    symbols: list[str],
    *,
    start_date: str,
    end_date: str,
) -> dict[str, pd.DataFrame]:
    normalized_symbols = [
        str(symbol).strip().zfill(6) for symbol in symbols if str(symbol).strip()
    ]
    normalized_symbols = [
        symbol
        for symbol in dict.fromkeys(normalized_symbols)
        if len(symbol) == 6 and symbol.isdigit()
    ]
    if not normalized_symbols:
        return {}

    stmt = text(
        """
        SELECT symbol, trade_date, open, high, low, close, volume, amount,
               turnover_rate, amplitude, pct_change, change
        FROM daily_bars
        WHERE symbol IN :symbols
          AND trade_date >= :start_date
          AND trade_date <= :end_date
        ORDER BY symbol, trade_date
        """
    ).bindparams(bindparam("symbols", expanding=True))
    try:
        rows = (
            service.db.execute(
                stmt,
                {
                    "symbols": normalized_symbols,
                    "start_date": start_date,
                    "end_date": end_date,
                },
            )
            .mappings()
            .all()
        )
    except Exception:
        logger.debug("盘中日线缓存批量查询失败，降级逐标的 provider", exc_info=True)
        service.db.rollback()
        return {}

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        symbol = str(row.get("symbol") or "").strip().zfill(6)
        if not symbol:
            continue
        grouped.setdefault(symbol, []).append(
            {
                "date": str(row.get("trade_date"))[:10],
                "open": row.get("open"),
                "high": row.get("high"),
                "low": row.get("low"),
                "close": row.get("close"),
                "volume": row.get("volume"),
                "amount": row.get("amount"),
                "turnover_rate": row.get("turnover_rate"),
                "amplitude": row.get("amplitude"),
                "pct_change": row.get("pct_change"),
                "change": row.get("change"),
            }
        )
    return {symbol: pd.DataFrame(items) for symbol, items in grouped.items()}


def _patch_minute_bars(minute_bars: Any, snapshot: Any) -> Any:
    if minute_bars is None:
        return None
    try:
        df = minute_bars.copy()
    except Exception:
        return minute_bars
    if df.empty or snapshot.last_price is None:
        return df
    if "close" in df.columns:
        df.at[df.index[-1], "close"] = snapshot.last_price
    if snapshot.high_price is not None and "high" in df.columns:
        last_high = df.at[df.index[-1], "high"]
        if pd.isna(last_high) or float(last_high) < snapshot.high_price:
            df.at[df.index[-1], "high"] = snapshot.high_price
    if snapshot.low_price is not None and "low" in df.columns:
        last_low = df.at[df.index[-1], "low"]
        if pd.isna(last_low) or float(last_low) > snapshot.low_price:
            df.at[df.index[-1], "low"] = snapshot.low_price
    return df


def _upsert_intraday_decision_snapshot(
    *,
    service: "PaperTradingService",
    session_id: int,
    symbol: str,
    decision_time: datetime,
    hunt_results: list[Any],
    aggregated: Any,
) -> None:
    snap = (
        service.db.query(DecisionSnapshot)
        .filter(
            DecisionSnapshot.context_type == "paper_trading",
            DecisionSnapshot.context_id == session_id,
            DecisionSnapshot.symbol == symbol,
            DecisionSnapshot.decision_time == decision_time,
        )
        .first()
    )
    if snap is None:
        snap = DecisionSnapshot(
            context_type="paper_trading",
            context_id=session_id,
            symbol=symbol,
            decision_time=decision_time,
        )
        service.db.add(snap)
    snap.hunt_signals = [
        {
            "strategy_code": r.strategy_code,
            "status": r.status.value,
            "score": r.score,
            "reason": r.reason,
            "detail": r.detail or {},
        }
        for r in hunt_results
    ]
    snap.avoid_hits = [
        {
            "strategy_code": r.strategy_code,
            "status": r.status.value,
            "score": r.score,
            "reason": r.reason,
            "detail": r.detail or {},
        }
        for r in aggregated.avoid_hits
    ]
    snap.final_action = aggregated.verdict.value
    snap.final_score = aggregated.hunt_score
    snap.reason_summary = aggregated.reason_summary
    snap.extra = aggregated.detail


def _resolve_window(
    raw: str | None, fallback_start: str, fallback_end: str
) -> tuple[time_type, time_type]:
    text = raw or f"{fallback_start}-{fallback_end}"
    parts = [p.strip() for p in text.split("-", 1)]
    if len(parts) != 2:
        return _parse_hhmm(fallback_start), _parse_hhmm(fallback_end)
    try:
        return _parse_hhmm(parts[0]), _parse_hhmm(parts[1])
    except Exception:
        return _parse_hhmm(fallback_start), _parse_hhmm(fallback_end)


def _parse_hhmm(text: str) -> time_type:
    hour_str, minute_str = text.strip().split(":", 1)
    return time_type(hour=int(hour_str), minute=int(minute_str))


def _is_now_in_custom_window(
    now_cst: datetime, start: time_type, end: time_type
) -> bool:
    current = now_cst.timetz().replace(tzinfo=None)
    return start <= current <= end


def _is_now_in_market_session(now_cst: datetime) -> bool:
    current = now_cst.timetz().replace(tzinfo=None)
    in_morning = time_type(9, 30) <= current <= time_type(11, 30)
    in_afternoon = time_type(13, 0) <= current <= time_type(15, 0)
    return in_morning or in_afternoon


def _apply_loss_budget(
    service: "PaperTradingService", session: "PaperTradingSession", session_id: int
) -> None:
    if session.max_loss_budget <= 0 or session.baseline_equity <= 0:
        return
    bridge_equity_snap = service.bridge.get_account_snapshot()
    if bridge_equity_snap is None:
        return
    current_equity = float(
        bridge_equity_snap.get("total_equity", session.baseline_equity)
    )
    loss = session.baseline_equity - current_equity
    if loss < session.max_loss_budget:
        return
    session.status = "paused"
    manifest = dict(session.input_manifest or {})
    manifest["auto_paused_reason"] = (
        f"止损触发: 亏损 {loss:.2f} >= 阈值 {session.max_loss_budget:.2f}"
        f"（基准 {session.baseline_equity:.2f}, 当前 {current_equity:.2f}）"
    )
    session.input_manifest = manifest
    service.db.commit()
    service.db.refresh(session)
    raise ValueError(
        f"会话 {session_id} 盘中自动暂停：{manifest['auto_paused_reason']}"
    )


def _estimate_sellable_quantity(
    service: "PaperTradingService",
    session_id: int,
    symbol: str,
    current_qty: int,
    trade_date: str,
) -> int:
    return estimate_sellable_quantity_from_trade_log(
        service, session_id, symbol, current_qty, trade_date
    )


def _should_skip_symbol_for_recommended_action(
    service: "PaperTradingService",
    session_id: int,
    trade_date: str,
    symbol: str,
    action: str,
    cache: dict[tuple[str, str], bool],
) -> bool:
    cache_key = (symbol, action)
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    if action != RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY:
        cache[cache_key] = False
        return False

    idempotency_prefix = make_trade_idempotency_prefix(session_id, trade_date, symbol)
    trades = (
        service.db.query(PaperTrade)
        .filter(
            PaperTrade.session_id == session_id,
            PaperTrade.symbol == symbol,
            PaperTrade.direction == "sell",
            PaperTrade.idempotency_key.like(f"{idempotency_prefix}_%"),
        )
        .all()
    )
    should_skip = any(
        str((trade.extra or {}).get("recommended_action") or "").strip().lower()
        == RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY
        for trade in trades
        if isinstance(trade.extra, dict)
    )
    cache[cache_key] = should_skip
    return should_skip


def _should_skip_symbol_for_uncertain_submission(
    service: "PaperTradingService",
    session_id: int,
    trade_date: str,
    symbol: str,
    cache: dict[str, bool],
) -> bool:
    cached = cache.get(symbol)
    if cached is not None:
        return cached

    blocking_trade = service.find_same_day_blocking_sell_trade(
        session_id, symbol, trade_date
    )
    should_skip = blocking_trade is not None and blocking_trade.order_status in {
        "bridge_error",
        ORDER_STATUS_SUBMISSION_UNKNOWN,
    }
    cache[symbol] = should_skip
    return should_skip


def _resolve_prev_trade_date(
    service: "PaperTradingService", trade_date: str
) -> str | None:
    """通过交易日历求 trade_date 的前一交易日。

    向前查最近 30 天交易日历，取 trade_date 之前最近的一天。
    若交易日历获取失败，降级为 "trade_date 前最近工作日"（仅跳过周末，不判断法定节假日），
    由上层 dragon_tiger 加载逻辑容忍空结果。
    """
    from datetime import date as _date

    td = _date.fromisoformat(trade_date)
    cal_start = (td - timedelta(days=30)).isoformat()
    cal_end = (td - timedelta(days=1)).isoformat()  # 排除 trade_date 当天

    try:
        cal_result = service.provider.get_trade_calendar(cal_start, cal_end)
        if cal_result.available and cal_result.data:
            # 日历已排序，取最后一个即为前一交易日
            return cal_result.data[-1]
    except Exception:
        logger.debug("查询交易日历失败，降级使用工作日", exc_info=True)

    # 降级：前最近工作日（仅跳过周末，不处理法定节假日）
    fallback = td - timedelta(days=1)
    while fallback.weekday() >= 5:
        fallback -= timedelta(days=1)
    return fallback.isoformat()


def _build_realtime_returns_from_gateway(
    gateway: Any, symbols: list[str]
) -> dict[str, float]:
    """复用已预取的盘中快照构建 symbol → 涨跌幅映射。"""
    sym_ret: dict[str, float] = {}
    for symbol in symbols:
        snapshot = gateway.get_snapshot(symbol, include_bridge=False)
        if snapshot is None or snapshot.last_price is None:
            continue
        prev_close = snapshot.prev_close
        if prev_close is None:
            continue
        try:
            prev_close_f = float(prev_close)
            if prev_close_f <= 0:
                continue
            sym_ret[str(symbol).strip().zfill(6)] = (
                float(snapshot.last_price) - prev_close_f
            ) / prev_close_f
        except (TypeError, ValueError):
            continue
    return sym_ret
