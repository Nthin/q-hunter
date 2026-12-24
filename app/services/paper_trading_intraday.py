"""盘中模拟交易执行逻辑。

## 模块结构（2026-05-08，差距报告 3.3 拆分）

`execute_intraday` 是对外入口：负责 wall-clock 规范化、调用
`_execute_intraday_impl`、统一的异常记录（`_record_intraday_exception_tick`）
以及 realtime 预取缓存清理。业务流程全部集中在 `_execute_intraday_impl` 中，
参照 `paper_trading_daily._execute_daily_impl` 的 `_step_*` 模式拆为 9 个步骤：

1. `_step_resolve_tick_context` — 时区规范化、会话 / 策略组 / 成员加载、
   盘中策略筛选、market-session 早退、entry/exit 窗口解析、止损预算检查。
2. `_step_initial_reconcile` — reconcile_orders / sync_positions / 拒单重试；
   返回 `local_positions` 与 `load_guard`。
3. `_step_load_intraday_candidates` — `get_execution_candidates` +
   IntradayLoadGuard candidate budget + 6 条 lane 的预热判定 +
   禁用 lane 剖除策略 + 初始 manifest 写盘。
4. `_step_warmup_intraday_lanes` — 4 条市场级 lane（events / northbound /
   dragon_tiger / sector）+ xueqiu_hot_stock + 盘中日线批量缓存。
5. `_step_evaluate_intraday_symbols` — 逐候选 symbol 评估，分类为 open /
   add / exit / reduce 四组，中途依据 deadline / protective_exit_only 做
   partial_evaluation 提前退出。
6. `_step_apply_intraday_time_stop` — 按组级 + 策略级 `time_stop_days`
   派生 exit 补丁。
7. `_step_execute_intraday_exits_and_reduces` — 卖单执行（含 recommended_action
   / uncertain submission 防重、FIFO sellable_qty）。
8. `_step_execute_intraday_opens_and_adds` — 买单执行（ADD 优先于 OPEN，
   受 `initial_size_fraction` 影响）。
9. `_step_finalize_intraday_tick` — 最终 sync_positions + reconcile +
   complete_tick + manifest 收尾 + 构造返回 dict。

整体不改变业务语义：与拆分前相比，所有 `service.db.commit()`、日志、
`input_manifest` 写入的顺序、以及与 `IntradayLoadGuard` /
`IntradayLaneCache` 的交互均逐字节等价，仅把单一 1230 行函数拆为 step 化
编排器。跨步共享的可变状态（`provider_timeout_detected` / 轴对齐后的
`available_cash` / `partial_evaluation` 等）收敛到
`_IntradayTickState` dataclass。
"""

from __future__ import annotations

import json
import logging
import math
import time as _time_mod
from collections.abc import Callable, Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, time as time_type, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import bindparam, text

from app.core.config import settings
from app.db.models import PaperTrade, StrategyGroup
from app.db.models import DecisionSnapshot
from app.domain.factors.rolling import cross_section_percentile
from app.domain.strategies.base import StrategyStatus
from app.domain.strategies.signal_aggregator import ActionVerdict
from app.domain.trading_constants import _LOT_SIZE
from app.services import daily_perf_probe as _perf_probe
from app.services.data.itick_provider import ITickProvider
from app.services.data.provider_base import ProviderStatus
from app.services.intraday_cache import (
    IntradayLaneCache,
    IntradayLaneShortCircuit,
    get_intraday_lane_registry,
    intraday_lane_call,
)
from app.services.intraday_load_guard import (
    IntradayLoadGuard,
    IntradayLoadMetrics,
    IntradayLoadState,
)
from app.services.paper_trading_entry_dispatch import (
    DispatchContext,
    DispatchCounters,
    EntryDecision,
    EntrySlotGate,
    close_add_signals_for_time_stop,
    execute_entry_dispatch,
    finalize_pending_dispatches,
    snapshot_entry_slot_state,
)
from app.services.paper_trading_generation import (
    ensure_session_config_generation,
    generation_patch,
)
from app.services.paper_trading_observability import refresh_session_observability
from app.services.paper_trading_helpers import (
    DISPATCH_OUTCOME_COOLDOWN,
    DISPATCH_OUTCOME_LOAD_GUARD_BLOCKED,
    DISPATCH_OUTCOME_NO_SELLABLE_QTY,
    DISPATCH_OUTCOME_OPEN_ORDER_EXISTS,
    DISPATCH_OUTCOME_ORDER_GATE_BLOCKED,
    DISPATCH_OUTCOME_PENDING_DISPATCH,
    DISPATCH_OUTCOME_POSITION_SYNC_FAILED,
    DISPATCH_OUTCOME_PRICE_INVALID,
    DISPATCH_OUTCOME_TIME_STOP_EXIT,
    DISPATCH_OUTCOME_UNCERTAIN_SELL_BLOCKED,
    DISPATCH_OUTCOME_WINDOW_BLOCKED,
    SIGNAL_AUDIT_COUNTER_KEYS,
    _LIMIT_UP_BUY_HOLD_MAX_AGE,
    _OPEN_SELL_CANCEL_MIN_AGE,
    _OPEN_SELL_CANCEL_RETRY_COOLDOWN,
    _counts_as_effective_order,
    _is_open_sell_order_status,
    _utc_now,
    attach_pending_entry_fields,
    broker_position_sell_inputs,
    build_dispatch_payload,
    build_entry_thesis,
    build_mutex_group_mapping,
    classify_exit_order_outcome,
    close_exit_dispatch,
    persist_time_stop_exit_detail,
    record_signal_audit_counters,
)
from app.services.paper_trading_service import (
    RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY,
    ORDER_STATUS_SUBMISSION_UNKNOWN,
    analyze_sellable_quantity_from_trade_log,
    make_trade_idempotency_prefix,
)
from app.services.strategy_runtime import (
    collect_intraday_strategies_blocked_by_disabled_lanes,
    evaluate_symbol_strategies,
    intraday_strategies_need_lane,
    resolve_symbol_sector_data,
    resolve_strategy_data_requirements,
)

if TYPE_CHECKING:
    from app.db.models import PaperTradingSession, StrategyGroupMember
    from app.services.data.event_provider import EventScoreResult, RawEventItem
    from app.services.data.tick_data_coordinator import TickDataCoordinator
    from app.services.paper_trading_service import PaperTradingService

logger = logging.getLogger(__name__)

_CST = ZoneInfo("Asia/Shanghai")

# Phase B-8 起，"哪些策略允许盘中执行 / 各自需要哪些 data lane" 的判定下沉到
# `StrategyMeta.intraday_executable` 与 `StrategyMeta.intraday_required_lanes`，
# 通过 `strategy_runtime.intraday_strategies_need_lane` /
# `strategy_runtime.collect_intraday_strategies_blocked_by_disabled_lanes` 消费。
# 原 6 个 `_*_INTRADAY_STRATEGIES` 模块级常量已删除，避免“两条路径都通”的隐性分歧。

# Phase B-10：4 个 lane 级缓存统一接入 `app.services.intraday_cache`，
# 业务路径直接调 `intraday_lane_call(...)`，lane 命中 / 失败 / 降级 / 短熔断
# 全部由通用装饰链编排，不再保留 dict-like compat wrapper。
# 仍保留 `_symbol_event_view_cache`（symbol-level secondary cache，事件按 (date, symbol)
# 二次裁剪，与 lane-level cache 不同），它在 lane cache 命中后做更细粒度的视图缓存。
#
# TTL 设计沿袭原代码：
# - events lane：无 TTL（按 trade_date 一天有效，盘前清空）；
# - northbound lane：30 分钟 TTL；
# - dragon_tiger lane：T-1 静态数据，按 trade_date 一天有效；
# - sector lane：15 分钟 TTL。
#
# 短熔断：每 lane 独立短熔断（默认 3 次失败 → open / 60s 冷却），由 `intraday_lane_call`
# 自动维护；exception / 空结果 / timeout 都会触发 record_failure，成功结果触发 record_success。
_NORTHBOUND_INTRADAY_TTL = 30 * 60  # 秒（保留以兼容文档/外部观察）
_SECTOR_INTRADAY_TTL = 15 * 60  # 秒

_intraday_lane_registry = get_intraday_lane_registry()


@dataclass
class _EventCoverage:
    events: dict[str, RawEventItem] = field(default_factory=dict)
    scores: dict[str, EventScoreResult] = field(default_factory=dict)
    complete: set[str] = field(default_factory=set)
    queried: set[str] = field(default_factory=set)
    # service 每 tick 会重建；当日继续使用同一公告源的原始分页缓存和熔断器。
    provider: Any = None
    page_witnesses: dict[str, dict] = field(default_factory=dict)


_event_lane_cache: IntradayLaneCache[_EventCoverage] = _intraday_lane_registry.cache(
    "events", ttl_seconds=None
)
_event_lane_short_circuit: IntradayLaneShortCircuit = (
    _intraday_lane_registry.short_circuit("events")
)
_northbound_lane_cache: IntradayLaneCache[dict[str, float]] = (
    _intraday_lane_registry.cache(
        "northbound", ttl_seconds=float(_NORTHBOUND_INTRADAY_TTL)
    )
)
_northbound_lane_short_circuit: IntradayLaneShortCircuit = (
    _intraday_lane_registry.short_circuit("northbound")
)
_dragon_tiger_lane_cache: IntradayLaneCache[tuple[str, list[Any], dict[str, Any]]] = (
    _intraday_lane_registry.cache("dragon_tiger", ttl_seconds=None)
)
_dragon_tiger_lane_short_circuit: IntradayLaneShortCircuit = (
    _intraday_lane_registry.short_circuit("dragon_tiger")
)
_sector_lane_cache: IntradayLaneCache[
    tuple[
        dict[str, Any],
        dict[str, dict[str, Any]],
        dict[str, Any],
        dict[str, dict[str, Any]],
    ]
] = _intraday_lane_registry.cache("sector", ttl_seconds=float(_SECTOR_INTRADAY_TTL))
_sector_lane_short_circuit: IntradayLaneShortCircuit = (
    _intraday_lane_registry.short_circuit("sector")
)

_symbol_event_view_cache: dict[
    tuple[str, str], tuple[list["RawEventItem"], dict[str, "EventScoreResult"]]
] = {}

# ---------------------------------------------------------------------------
# 盘中日级进程内缓存（性能优化：T-1 之前数据盘中不变，按 trade_date 复用）
# - `_intraday_bars_day_cache`：候选池 T-1 日线 DataFrame，首 tick 批量查库，
#   后续 tick 只查增量 symbol；provider 补拉结果回写并标记 provider_verified。
# - `_crowding_xs_cache`：crowding_score 截面每日构建一次（基于 T-1 日线）。
# - `_decision_write_fingerprints`：DecisionSnapshot 差异去重指纹（session, symbol）。
# - `_prev_trade_date_cache`：前一交易日按 trade_date 缓存，避免每 tick 查日历。
# 统一由 `_reset_intraday_day_caches_if_needed` 在日期翻转时清理。
# ---------------------------------------------------------------------------
_intraday_bars_day_cache: dict[str, Any] = {
    "trade_date": "",
    "window": None,
    "frames": {},
    "raw_frames": {},
    "frame_bar_revs": {},
    "frame_verified_dates": {},
    "fallback_expires": {},
    "cal_rev": None,
    "cal_facts": None,
    "db_missing": set(),
    "provider_verified": set(),
}
_crowding_xs_cache: dict[str, Any] = {"trade_date": "", "value": None}
_decision_write_fingerprints: dict[tuple[int, str], int] = {}
_prev_trade_date_cache: dict[str, str] = {}


def _reset_intraday_day_caches_if_needed(trade_date: str) -> None:
    """日期翻转时统一清理所有盘中进程内缓存（P8）。

    长运行进程中 lane cache / symbol 事件视图 / 日线帧缓存均按 trade_date
    键控，此入口保证跨日不残留；同时重置 lane 短熔断计数。
    """
    if _intraday_bars_day_cache["trade_date"] == trade_date:
        return
    _intraday_bars_day_cache["trade_date"] = trade_date
    _intraday_bars_day_cache["window"] = None
    _intraday_bars_day_cache["frames"] = {}
    _intraday_bars_day_cache["raw_frames"] = {}
    _intraday_bars_day_cache["frame_bar_revs"] = {}
    _intraday_bars_day_cache["frame_verified_dates"] = {}
    _intraday_bars_day_cache["fallback_expires"] = {}
    _intraday_bars_day_cache["cal_rev"] = None
    _intraday_bars_day_cache["cal_facts"] = None
    _intraday_bars_day_cache["db_missing"] = set()
    _intraday_bars_day_cache["provider_verified"] = set()
    _crowding_xs_cache["trade_date"] = ""
    _crowding_xs_cache["value"] = None
    _decision_write_fingerprints.clear()
    _prev_trade_date_cache.clear()
    _symbol_event_view_cache.clear()
    get_intraday_lane_registry().reset_all()


# Phase B-10 后续整改：4 个 lane 的 fetch 路径已直接走 `intraday_lane_call(...)`，
# 不再保留 dict-like compat wrapper（`_event_cache` / `_northbound_cache` /
# `_dragon_tiger_cache` / `_sector_cache` 已删除）。lane 级缓存与短熔断由
# `_event_lane_cache` / `_event_lane_short_circuit` 等模块级单例直接持有，
# 由 `intraday_lane_call` 统一编排 cache → lane_enabled → short_circuit → fetch
# → fallback 这 5 段装饰链；业务侧仅维护 `provider_timeout_detected` 标志与
# 各 lane 的 `_symbol_event_view_cache.clear()` 等少量副作用清理。

_load_guard_by_session: dict[int, IntradayLoadGuard] = {}


def _get_intraday_load_guard(session_id: int) -> IntradayLoadGuard:
    guard = _load_guard_by_session.get(session_id)
    if guard is None:
        guard = IntradayLoadGuard()
        _load_guard_by_session[session_id] = guard
    return guard


_TICK_PREFETCH_RESERVE_SECONDS = 30.0
_HISTORY_WORKERS = 4
# 不能在每轮 with 退出时无限等慢源，也不能超时后再开一池叠加请求。
_history_executor = ThreadPoolExecutor(
    max_workers=_HISTORY_WORKERS, thread_name_prefix="intraday-history"
)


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
        with _perf_probe.activate(
            "intraday_tick",
            session_id=session_id,
            trade_date=now_cst.date().isoformat(),
        ):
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
        session = service.lifecycle.get_session(session_id)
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
        tick_at = _utc_now()
        manifest = dict(session.input_manifest or {})
        manifest["last_intraday_tick_completed_at"] = tick_at.isoformat()
        manifest.pop("completed_intraday_cycle", None)
        manifest["last_intraday_tick_error"] = str(exc)
        manifest["last_intraday_tick_error_type"] = type(exc).__name__
        max_positions = 0
        try:
            group = service.db.get(StrategyGroup, session.group_id)
            max_positions = int(getattr(group, "max_positions", 0) or 0)
        except Exception:
            logger.debug("exception tick 读取 max_positions 失败", exc_info=True)
        for key in SIGNAL_AUDIT_COUNTER_KEYS:
            manifest[key] = 0
        manifest["entry_dispatch"] = DispatchCounters().as_dict()
        manifest["entry_slot"] = {
            "query_ok": False,
            "failed_stage": "exception",
            "failed_at": now_cst.isoformat(),
            "occupied": None,
            "max_positions": max_positions,
            "open_or_uncertain_buy_symbols": None,
            "positions": None,
        }
        manifest.update(guard.to_manifest_patch())
        session.input_manifest = manifest
        session.last_intraday_tick_at = tick_at
        service.db.commit()
    except Exception:
        logger.debug("盘中负载失败状态记录失败", exc_info=True)


# ---------------------------------------------------------------------------
# Intraday tick state（差距报告 3.3 拆分后跨 step 共享的可变状态容器）
# ---------------------------------------------------------------------------


@dataclass
class _IntradayTickState:
    """跨 `_step_*` 共享的 mutable tick state。

    拆分前这些字段都是 `_execute_intraday_impl` 内部的局部变量 / nonlocal
    闭包变量；拆分后由各 step 显式读写，避免闭包陷阱。所有字段的语义、
    默认值、更新时机与拆分前完全一致。
    """

    # --- 请求 / 配置 ---
    service: "PaperTradingService"
    session_id: int
    now_cst: datetime
    force: bool
    cycle_monotonic_start: float
    interval_seconds: int
    trade_date: str
    slot_label: str

    # --- _step_resolve_tick_context 产出 ---
    session: "PaperTradingSession | None" = None
    group: Any = None
    strategies: dict[str, Any] = field(default_factory=dict)
    weights: dict[str, float] = field(default_factory=dict)
    params_overrides: dict[str, dict[str, Any]] = field(default_factory=dict)
    # 方案 §3.7：降载剖除前的策略全集，供聚合器区分「未评估」与「已评估但未触发」。
    expected_strategy_codes: frozenset[str] = frozenset()
    mutex_groups: dict[str, str] = field(default_factory=dict)
    entry_start: time_type | None = None
    entry_end: time_type | None = None
    exit_start: time_type | None = None
    exit_end: time_type | None = None
    in_entry_window: bool = False
    in_exit_window: bool = False

    # --- _step_initial_reconcile 产出 ---
    gateway: Any = None
    local_positions: dict[str, Any] = field(default_factory=dict)
    bridge_positions_by_symbol: dict[str, dict[str, Any]] = field(default_factory=dict)
    broker_positions_query_ok: bool = False
    load_guard: IntradayLoadGuard | None = None

    # --- _step_load_intraday_candidates 产出 ---
    tick_coordinator: TickDataCoordinator | None = None
    load_decision: Any = None
    disabled_lanes_at_start: tuple[str, ...] = ()
    candidates: list[str] = field(default_factory=list)
    execution_candidates: list[str] = field(default_factory=list)
    original_runtime_candidate_count: int = 0
    used_snapshot_trade_date: str | None = None
    stale_snapshot: bool = False
    selection_filter_status: Any = None

    # --- _step_warmup_intraday_lanes 产出 ---
    requirements: Any = None
    day_events: list[Any] = field(default_factory=list)
    day_event_scores: dict[str, Any] = field(default_factory=dict)
    # 事件源（市场级公告）本次是否真的拉取成功。与 day_events 非空不同：
    # index_rebalance 镜像注入也会让 day_events 非空，但公告源可能同时是失败的。
    # 该旗标用于把"无消息"与"数据未知"区分开（见 FactorContext.event_source_loaded）。
    events_source_loaded: bool = False
    # 本次市场级公告拉取实际覆盖的标的集合（``target_symbols``）。
    # 不在集合内的标的是"从未查询"，不得当作"已确认无事件"（否则会静默丢信号）。
    events_lane_target_symbols: set[str] = field(default_factory=set)
    events_queried_symbols: set[str] = field(default_factory=set)
    events_lane_source: str = "not_requested"
    event_page_witnesses: dict[str, dict] = field(default_factory=dict)
    events_by_symbol: dict[str, list[Any]] = field(default_factory=dict)
    scores_by_symbol: dict[str, dict[str, Any]] = field(default_factory=dict)
    day_northbound: dict[str, float] = field(default_factory=dict)
    day_dragon_tiger: list[Any] = field(default_factory=list)
    dragon_tiger_runtime: dict[str, Any] = field(default_factory=dict)
    industry_map: dict[str, Any] | None = None
    day_sector_stats: dict[str, dict[str, Any]] | None = None
    ths_sector_map: dict[str, Any] | None = None
    day_ths_sector_stats: dict[str, dict[str, Any]] | None = None
    day_xueqiu_hot_stock: dict[str, Any] | None = None
    cross_section_factors: dict[str, dict[str, float]] | None = None
    intraday_daily_bars_cache: dict[str, pd.DataFrame] = field(default_factory=dict)
    prev_trade_date: str | None = None
    lookback_start: str = ""
    decision_time: datetime | None = None
    need_events: bool = False
    need_northbound: bool = False
    need_dragon_tiger: bool = False
    need_sector: bool = False
    need_minute: bool = False

    # --- _step_evaluate_intraday_symbols 产出 ---
    open_signals: list[Any] = field(default_factory=list)
    add_signals: list[Any] = field(default_factory=list)
    reduce_signals: list[tuple[str, Any]] = field(default_factory=list)
    exit_signals: list[tuple[str, Any]] = field(default_factory=list)
    evaluated_count: int = 0
    held_symbols_at_eval_start: list[str] | None = None
    loop_entered_seconds: float | None = None
    first_evaluated_seconds: float | None = None
    first_candidate_seconds: float | None = None
    partial_evaluation: bool = False
    partial_evaluation_reason: str = ""
    # 盘中日线构建统计（当日换手缺失 / 尾行校验 provider 重拉）
    intraday_bars_stats: dict[str, Any] = field(default_factory=dict)
    # P2：待批量落库的决策快照行（已过差异去重）
    pending_decision_rows: list[dict[str, Any]] = field(default_factory=list)
    decision_rows_written: int = 0
    deduped_tick_available: dict[str, bool | None] = field(default_factory=dict)
    decision_snapshot_flush_failed: bool = False
    audit_counters: dict[str, int] = field(default_factory=dict)
    time_stop_add_blocked: int = 0
    entry_dispatch_counters: dict[str, Any] = field(default_factory=dict)
    entry_slot_snapshot: dict[str, Any] = field(default_factory=dict)

    # --- 跨 step 通用 flag ---
    provider_timeout_detected: bool = False

    # --- execute phase 共享状态 ---
    exit_count: int = 0
    open_count: int = 0
    # 本 tick 被撤的 stale 卖单笔数（§8.5），写入 manifest 供巡检回溯
    stale_sell_cancelled: int = 0
    available_cash: float = 0.0
    open_buy_trade_map: dict[str, list[Any]] = field(default_factory=dict)


def _mark_provider_timeout(state: _IntradayTickState, *flags: bool) -> None:
    """聚合多个 bool flag 到 state.provider_timeout_detected（单调 or 逻辑）。"""
    if state.provider_timeout_detected:
        return
    state.provider_timeout_detected = any(bool(f) for f in flags)


# ---------------------------------------------------------------------------
# 主执行流：orchestrator + 9 个 _step_* 助手（差距报告 3.3）
#
# 拆分前：`_execute_intraday_impl` 单函数 1230+ 行，把 4 个 lane fetch、候选评估、
# 订单执行、manifest 写盘等全部塞在一起，用 nonlocal 闭包互相耦合。
#
# 拆分后：仍保持单 session 作用域内严格的串行执行顺序（commit / manifest
# 写入时机、日志输出、短熔断副作用、异常传播行为全部字节等价），仅把逻辑
# 切到 9 个 step 级别的 module-level helper，共享状态通过
# `_IntradayTickState` dataclass 显式传递。
# ---------------------------------------------------------------------------


def _execute_intraday_impl(
    service: "PaperTradingService",
    session_id: int,
    now_cst: datetime,
    *,
    force: bool = False,
    cycle_monotonic_start: float | None = None,
) -> dict[str, Any]:
    """盘中单 tick 主编排器。串行调用 9 个 `_step_*` 助手。

    任一 step 通过返回 dict（早退信号）跳过后续步骤，或抛异常交给
    `execute_intraday` 统一处理（`_record_intraday_exception_tick`）。
    """
    if now_cst.tzinfo is None:
        now_cst = now_cst.replace(tzinfo=_CST)
    else:
        now_cst = now_cst.astimezone(_CST)

    state = _IntradayTickState(
        service=service,
        session_id=session_id,
        now_cst=now_cst,
        force=force,
        cycle_monotonic_start=cycle_monotonic_start or _time_mod.monotonic(),
        interval_seconds=settings.paper_trading_intraday_interval_seconds,
        trade_date=now_cst.date().isoformat(),
        slot_label=now_cst.strftime("%H%M"),
    )

    # P8：日期翻转时统一清理所有盘中进程内缓存（日线帧 / 截面 / 指纹 /
    # 前一交易日 / symbol 事件视图 / lane cache + 短熔断）。
    _reset_intraday_day_caches_if_needed(state.trade_date)

    # Step 1: 会话 / 策略组 / 成员解析 + market-session 早退 + 止损预算
    with _perf_probe.step("step1.resolve"):
        early_return = _step_resolve_tick_context(state)
    if early_return is not None:
        return early_return

    # Step 2: 首轮 reconcile / sync_positions / 拒单重试
    with _perf_probe.step("step2.initial_reconcile"):
        _step_initial_reconcile(state)

    try:
        return _run_intraday_cycle(state)
    finally:
        # 正常轮在 finalize 收回统计；异常轮也要释放本轮占用，避免下一轮沿用旧预算。
        if state.tick_coordinator is not None:
            _end_tick_data_cycle(state)


def _end_tick_data_cycle(state: _IntradayTickState) -> dict[str, Any]:
    coordinator, state.tick_coordinator = state.tick_coordinator, None
    if coordinator is None:
        return {}
    try:
        return coordinator.end_cycle()
    except Exception:
        logger.warning("tick_data_coordinator.end_cycle 失败", exc_info=True)
        return {}


def _run_intraday_cycle(state: _IntradayTickState) -> dict[str, Any]:
    session_id = state.session_id
    # Step 3: 候选池加载 + load guard budget + 禁用 lane 剖除策略 + 初始 manifest
    with _perf_probe.step("step3.candidates"):
        _step_load_intraday_candidates(state)

    # Step 4: 4 条 lane 预热（events / northbound / dragon_tiger / sector）+
    #        xueqiu_hot_stock + 盘中日线批量缓存
    try:
        with _perf_probe.step("step4.warmup_lanes"):
            _step_warmup_intraday_lanes(state)

        # Step 5: 逐 symbol 评估，分类为 open / add / exit / reduce 四组
        with _perf_probe.step("step5.evaluate"):
            _step_evaluate_intraday_symbols(state)
    finally:
        if state.need_minute:
            state.gateway.finish_minute_prefetch()

    # Step 6: time_stop_days 超时止损补丁
    with _perf_probe.step("step6.time_stop"):
        time_stop_holding_days = _step_apply_intraday_time_stop(state)

    # Step 7-8: 卖出 + 买入必须持有同一账户下单门（与 daily / Profit Sweep 同序）
    from app.services.paper_trading_order_gate import get_order_execution_gate
    from app.services.paper_trading_sweep import resolve_account_id

    order_gate = get_order_execution_gate(resolve_account_id())
    with order_gate.try_hold_for_orders(
        f"intraday:session={session_id}"
    ) as order_gate_acquired:
        if order_gate_acquired:
            with _perf_probe.step("step7.retry_rejected"):
                _step_retry_rejected_orders(state)
            with _perf_probe.step("step7.exits_and_reduces"):
                _step_execute_intraday_exits_and_reduces(state, time_stop_holding_days)
        else:
            logger.error(
                "exit dispatch blocked: order gate not acquired | session=%s",
                session_id,
            )
            _close_intraday_exit_dispatches(
                state,
                outcome=DISPATCH_OUTCOME_ORDER_GATE_BLOCKED,
                reason_detail="下单门未获得，本批退出未执行",
            )
        state.time_stop_add_blocked = 0
        if time_stop_holding_days:
            state.add_signals, state.time_stop_add_blocked = (
                close_add_signals_for_time_stop(
                    state.service,
                    state.session,
                    state.trade_date,
                    state.add_signals,
                    set(time_stop_holding_days),
                )
            )
        with _perf_probe.step("step8.opens_and_adds"):
            _step_execute_intraday_opens_and_adds(state)

    # Step 9: finalize（sync / reconcile / complete_tick / manifest / 返回 dict）
    with _perf_probe.step("step9.finalize"):
        return _step_finalize_intraday_tick(state)


# ---------------------------------------------------------------------------
# Step 1: 解析 tick 上下文 —— 会话 / 策略组 / 成员 / 窗口 / 止损预算
# ---------------------------------------------------------------------------


def _step_resolve_tick_context(state: _IntradayTickState) -> dict[str, Any] | None:
    """加载会话、物化策略组与成员、筛选可盘中执行策略、解析时间窗口。

    返回 dict 表示早退（不在盘中执行窗口 / 无盘中策略）；返回 None 表示继续。
    直接调用 `_apply_loss_budget`，在触发止损时通过抛 ValueError 中断 tick。
    """
    service = state.service
    session_id = state.session_id
    now_cst = state.now_cst
    trade_date = state.trade_date

    session = service.lifecycle.get_session(session_id)
    if session.status != "active":
        raise ValueError(f"会话 {session_id} 当前状态为 {session.status}，无法执行")

    ensure_session_config_generation(session)
    live_group = service.db.get(StrategyGroup, session.group_id)
    if live_group is None:
        raise ValueError(f"策略组 {session.group_id} 不存在")
    group = service.candidates.materialize_frozen_group(
        session.group_id,
        session.group_snapshot,
        session.action_policy_snapshot,
    )

    if not state.force and not _is_now_in_market_session(now_cst):
        return {
            "trade_date": trade_date,
            "tick_time": now_cst.isoformat(),
            "trades_count": 0,
            "open_count": 0,
            "exit_count": 0,
            "skipped": True,
            "reason": "当前不在盘中执行窗口",
        }

    members = service.candidates.materialize_frozen_members(
        session.group_id,
        (session.group_snapshot or {}).get("members", []),
    )
    strategies, weights, params_overrides = _load_intraday_strategies(service, members)
    mutex_groups = build_mutex_group_mapping(members)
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

    _apply_loss_budget(service, session, session_id)

    state.session = session
    state.group = group
    state.strategies = strategies
    state.weights = weights
    state.params_overrides = params_overrides
    state.mutex_groups = mutex_groups
    state.entry_start = entry_start
    state.entry_end = entry_end
    state.exit_start = exit_start
    state.exit_end = exit_end
    state.in_entry_window = _is_now_in_custom_window(now_cst, entry_start, entry_end)
    state.in_exit_window = _is_now_in_custom_window(now_cst, exit_start, exit_end)
    return None


# ---------------------------------------------------------------------------
# Step 2: 首轮 reconcile + sync_positions + 拒单重试
# ---------------------------------------------------------------------------


def _step_initial_reconcile(state: _IntradayTickState) -> None:
    """同步 bridge 订单 / 持仓。拒单重试改在账户下单门内执行。"""
    service = state.service
    session_id = state.session_id

    state.gateway = service._get_realtime_market_provider()
    service.reconciler.reconcile_orders(session_id)
    query_ok, synced_positions = service.reconciler.sync_positions_strict(session_id)
    state.broker_positions_query_ok = bool(query_ok)
    state.bridge_positions_by_symbol = (
        {
            str(item.get("symbol") or ""): item
            for item in synced_positions
            if item.get("symbol")
        }
        if query_ok
        else {}
    )
    # 拒单自动重试改到账户下单门内（T3-9）；此处只同步持仓投影。
    state.local_positions = service.reconciler.load_local_positions(session_id)
    state.load_guard = _get_intraday_load_guard(state.session.id)


def _step_retry_rejected_orders(state: _IntradayTickState) -> None:
    """在账户下单门内重试拒单；买单走 EntrySlotGate 行锁、批次预留与稳定权益/逐笔现金守卫。"""
    service = state.service
    session_id = state.session_id
    slot_gate = EntrySlotGate(
        service,
        session_id,
        max_positions=int(getattr(state.group, "max_positions", 0) or 0),
        holder=f"intraday-retry:session={session_id}",
        trade_date=state.trade_date,
    )
    slot_gate.acquired = True
    refreshed = slot_gate.strict_refresh(
        reconcile_first=False, require_account_capital=True
    )
    sizing_ctx = (
        slot_gate.init_batch_sizing(
            state.group,
            session=state.session,
            trade_date=state.trade_date,
        )
        if refreshed
        else None
    )
    skip_buys = not (refreshed and sizing_ctx is not None)
    if skip_buys:
        logger.error(
            "retry buy fail-closed: strict 持仓/订单/账户资金快照不可用 | session=%s reason=%s detail=%s",
            session_id,
            slot_gate.sync_failure_reason,
            slot_gate.sync_failure_detail,
        )
    try:
        retry_results = service.reconciler.retry_rejected_orders(
            session_id,
            trade_date=state.trade_date,
            bridge_positions_by_symbol=state.bridge_positions_by_symbol,
            broker_query_ok=state.broker_positions_query_ok,
            max_positions=int(getattr(state.group, "max_positions", 0) or 0),
            slot_gate=None if skip_buys else slot_gate,
            sizing_context=None if skip_buys else sizing_ctx,
            skip_buys=skip_buys,
        )
        if retry_results:
            logger.info(
                "paper intraday rejected-order retry: session=%s placed=%s details=%s",
                session_id,
                len(retry_results),
                retry_results,
            )
            ok, positions = service.reconciler.sync_positions_strict(session_id)
            if ok:
                state.bridge_positions_by_symbol = {
                    str(item.get("symbol") or ""): item
                    for item in positions
                    if item.get("symbol")
                }
            state.local_positions = service.reconciler.load_local_positions(session_id)
    except Exception:
        logger.warning(
            "paper intraday rejected-order retry failed: session=%s",
            session_id,
            exc_info=True,
        )


# ---------------------------------------------------------------------------
# Step 3: 候选池加载 + IntradayLoadGuard budget + 禁用 lane 剖除策略
# ---------------------------------------------------------------------------


def _step_load_intraday_candidates(state: _IntradayTickState) -> None:
    """加载候选池、按 candidate_budget 裁剪、预热 lane 决策、剖除禁用 lane 对应策略，
    最后将初始 manifest 写盘并 commit。"""
    service = state.service
    session = state.session
    group = state.group
    strategies = state.strategies
    weights = state.weights
    params_overrides = state.params_overrides
    now_cst = state.now_cst
    trade_date = state.trade_date
    interval_seconds = state.interval_seconds
    local_positions = state.local_positions
    load_guard = state.load_guard

    load_decision = load_guard.begin_tick(
        session.id,
        interval_seconds,
        now_cst,
        session.input_manifest,
    )
    # tick 周期预算：重置远程计数，超时回调写入 provider_timeout_detected
    try:
        from app.services.data.tick_data_coordinator import get_tick_data_coordinator

        coordinator = get_tick_data_coordinator()
        coordinator.begin_cycle(
            cycle_id=f"{session.id}:{trade_date}:{state.slot_label}",
            on_timeout=lambda: _mark_provider_timeout(state, True),
        )
        state.tick_coordinator = coordinator
    except Exception:
        logger.warning("tick_data_coordinator.begin_cycle 失败", exc_info=True)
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
    ) = service.candidates.get_execution_candidates(
        session.group_id,
        group.selection_filters,
        trade_date=trade_date,
        prefer_snapshot=True,
        snapshot_only=True,
        snapshot_fallback_trade_days=3,
        universe_scope=group.universe_scope,
    )
    state.execution_candidates = list(dict.fromkeys(execution_candidates))
    candidates = list(
        dict.fromkeys(
            [
                *local_positions.keys(),
                *state.execution_candidates,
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
        "tick_data",
        "new_entries",
    ):
        load_guard.should_enable_lane(
            lane_name,
            load_decision,
            _remaining_cycle_seconds(state.cycle_monotonic_start, interval_seconds),
        )
    # 方案 §3.7：在降载剖除前捕获应参与评估的策略全集；剖除后这些策略不会进入
    # hunt_results，聚合器无法自行感知，必须由调用方传入全集做差集。
    state.expected_strategy_codes = frozenset(strategies.keys())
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
    service.candidates.update_runtime_candidate_manifest(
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
    tick_started_at = _utc_now()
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

    state.load_decision = load_decision
    state.disabled_lanes_at_start = load_decision.disabled_data_lanes
    state.candidates = candidates
    state.original_runtime_candidate_count = original_runtime_candidate_count
    state.used_snapshot_trade_date = used_snapshot_trade_date
    state.stale_snapshot = stale_snapshot
    state.selection_filter_status = selection_filter_status
    state.requirements = requirements


# ---------------------------------------------------------------------------
# Step 4: 4 条 lane 预热 + xueqiu_hot_stock + 盘中日线批量缓存
# ---------------------------------------------------------------------------


def _step_warmup_intraday_lanes(state: _IntradayTickState) -> None:
    """4 条市场级 lane 统一经 `intraday_lane_call` 编排。"""
    service = state.service
    load_guard = state.load_guard
    load_decision = state.load_decision
    requirements = state.requirements
    strategies = state.strategies
    trade_date = state.trade_date
    interval_seconds = state.interval_seconds

    td = state.now_cst.date()
    state.lookback_start = (td - timedelta(days=60)).isoformat()
    # P5：前一交易日按 trade_date 缓存，供日线缓存尾行校验与 dragon_tiger 复用。
    state.prev_trade_date = _get_prev_trade_date_cached(service, trade_date)
    state.decision_time = state.now_cst.replace(second=0, microsecond=0)
    state.need_minute = requirements.need_minute_bars

    # ------------------------------------------------------------------
    # 加载当日北向资金标的级数据（30 分钟 TTL 缓存，按 trade_date 维护）
    # 走统一 intraday_lane_call；MISSING_DATA 由 fetch 内部转换为空 dict 视为成功，
    # 避免短熔断把"上游明确说没数据"的非故障响应计入失败计数。
    # ------------------------------------------------------------------
    state.need_northbound = intraday_strategies_need_lane(
        service.registry, strategies.keys(), "northbound"
    )
    if state.need_northbound:
        nb_lane_enabled = load_guard.should_enable_lane(
            "northbound",
            load_decision,
            _remaining_cycle_seconds(state.cycle_monotonic_start, interval_seconds),
        )

        def _fetch_northbound() -> dict[str, float] | None:
            nb_result = (
                service.provider.market_flow.get_northbound_holdings_today_rank()
            )
            if _provider_result_timed_out(nb_result):
                state.provider_timeout_detected = True
                return None  # timeout → fetch failure，回退 stale
            if nb_result.status == ProviderStatus.MISSING_DATA:
                # 上游显式 "无数据"：写入空 dict，视为成功（与历史 record_success 行为一致）
                return {}
            if nb_result.available and nb_result.data:
                return nb_result.data
            # API 返回空/缺失（非 MISSING_DATA） → fetch failure
            return None

        nb_lane_result = intraday_lane_call(
            lane="northbound",
            cache=_northbound_lane_cache,
            short_circuit=_northbound_lane_short_circuit,
            trade_date=trade_date,
            lane_enabled=nb_lane_enabled,
            fetch=_fetch_northbound,
            is_timeout_exception=_is_provider_timeout_error,
            default={},
        )
        if nb_lane_result.provider_timed_out:
            state.provider_timeout_detected = True
        if nb_lane_result.value is not None:
            state.day_northbound = nb_lane_result.value

    # ------------------------------------------------------------------
    # 加载 T-1 龙虎榜数据（静态盘后数据，按 trade_date 缓存一天）
    # 走统一 intraday_lane_call；缓存值仍为 (prev_td, list)，便于诊断与潜在二级用途。
    # ProviderResult 不可用时返回 None 触发短熔断与后续重试；仅可用结果（包括
    # 上游明确返回的空榜单）才写入当天缓存。
    # ------------------------------------------------------------------
    state.need_dragon_tiger = intraday_strategies_need_lane(
        service.registry, strategies.keys(), "dragon_tiger"
    )
    if state.need_dragon_tiger:
        dt_lane_enabled = load_guard.should_enable_lane(
            "dragon_tiger",
            load_decision,
            _remaining_cycle_seconds(state.cycle_monotonic_start, interval_seconds),
        )

        def _fetch_dragon_tiger() -> tuple[str, list[Any], dict[str, Any]] | None:
            prev_td = _get_prev_trade_date_cached(service, trade_date)
            if not prev_td:
                state.dragon_tiger_runtime = {
                    "trade_date": None,
                    "provider_status": "trade_date_unavailable",
                }
                return ("", [], dict(state.dragon_tiger_runtime))
            dt_result = service.provider.market_flow.get_dragon_tiger_standardized(
                prev_td
            )
            provider_status = getattr(dt_result.status, "value", dt_result.status)
            state.dragon_tiger_runtime = {
                "trade_date": prev_td,
                "provider_status": str(provider_status),
                "provider_source": (dt_result.query_info or {}).get("source"),
                "provider_error": dt_result.error_message or None,
                "provenance": dict(dt_result.query_info or {}),
            }
            if _provider_result_timed_out(dt_result):
                state.provider_timeout_detected = True
                return None
            if not dt_result.available:
                # 不可用结果不可被缓存为当天空榜单；让 lane 记录失败并按短熔断策略重试。
                return None
            data = dt_result.data if isinstance(dt_result.data, list) else []
            return (prev_td, data, dict(state.dragon_tiger_runtime))

        dt_lane_result = intraday_lane_call(
            lane="dragon_tiger",
            cache=_dragon_tiger_lane_cache,
            short_circuit=_dragon_tiger_lane_short_circuit,
            trade_date=trade_date,
            lane_enabled=dt_lane_enabled,
            fetch=_fetch_dragon_tiger,
            is_timeout_exception=_is_provider_timeout_error,
            default=None,
        )
        if dt_lane_result.provider_timed_out:
            state.provider_timeout_detected = True
        if dt_lane_result.value is not None:
            state.day_dragon_tiger = dt_lane_result.value[1]
            state.dragon_tiger_runtime.update(dt_lane_result.value[2])
        state.dragon_tiger_runtime["lane_source"] = dt_lane_result.source
        _apply_dragon_tiger_priority(state)

    # 最终名单已确定。只有独立行情请求移出主线程，持仓优先；不传递交易会话。
    if state.need_minute and load_guard.should_enable_lane(
        "minute_bars",
        load_decision,
        _remaining_cycle_seconds(state.cycle_monotonic_start, interval_seconds),
    ):
        state.gateway.prefetch_minute_bars(
            state.candidates,
            trade_date,
            deadline=state.cycle_monotonic_start
            + interval_seconds
            - settings.paper_trading_intraday_load_reserved_seconds,
        )
    coordinator = state.tick_coordinator
    if coordinator is None or "tick_data" in load_decision.disabled_data_lanes:
        _warm_final_candidate_lanes(state)
        return
    remaining = _remaining_cycle_seconds(state.cycle_monotonic_start, interval_seconds)
    budget = float(getattr(settings, "tick_cycle_fetch_budget_seconds", 25.0) or 0.0)
    window = max(0.0, remaining - _TICK_PREFETCH_RESERVE_SECONDS)
    with ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="intraday-prefetch"
    ) as pool:
        try:
            future = pool.submit(
                coordinator.prefetch,
                tuple(state.candidates),
                trade_date,
                max_seconds=min(budget, window) if budget > 0 else window,
            )
        except Exception:
            _perf_probe.incr("tick_prefetch_failed")
            logger.warning("逐笔预取未启动 | date=%s", trade_date, exc_info=True)
            future = None
        try:
            _warm_final_candidate_lanes(state)
        finally:
            if future is not None:
                with _perf_probe.step("warmup.tick_wait"):
                    try:
                        future.result()
                    except Exception:
                        _perf_probe.incr("tick_prefetch_failed")
                        logger.warning(
                            "逐笔预取失败 | date=%s", trade_date, exc_info=True
                        )


def _warm_final_candidate_lanes(state: _IntradayTickState) -> None:
    service = state.service
    load_guard = state.load_guard
    load_decision = state.load_decision
    requirements = state.requirements
    strategies = state.strategies
    candidates = state.candidates
    local_positions = state.local_positions
    trade_date = state.trade_date
    interval_seconds = state.interval_seconds
    td = state.now_cst.date()
    # 批量接口会替换上一批缓存，必须在重排后按完整名单预取一次。
    prep_started = _time_mod.perf_counter()
    state.gateway.prefetch_snapshots(
        candidates, bridge_symbols=list(local_positions), turnover_trade_date=trade_date
    )
    _perf_probe.observe_call("warmup.quotes", _time_mod.perf_counter() - prep_started)
    held_symbols = frozenset(
        str(s).strip().zfill(6) for s in local_positions if str(s).strip()
    )

    def _allow_intraday_bar_backfill(_sym: str, is_held: bool) -> bool:
        remaining = _remaining_cycle_seconds(
            state.cycle_monotonic_start, interval_seconds
        )
        return load_guard.should_continue_candidate_loop(
            state.evaluated_count,
            remaining,
            has_position=is_held,
        )

    prep_started = _time_mod.perf_counter()
    state.intraday_daily_bars_cache = _get_intraday_daily_bars_for_tick(
        service,
        candidates,
        start_date=state.lookback_start,
        end_date=(td - timedelta(days=1)).isoformat(),
        prev_trade_date=state.prev_trade_date,
        stats=state.intraday_bars_stats,
        held_symbols=held_symbols,
        can_start_provider_fetch=_allow_intraday_bar_backfill,
        # 与逐笔准备时间重叠，给事件、实评与委托留出后半轮。
        history_deadline=state.cycle_monotonic_start
        + interval_seconds
        - max(
            settings.paper_trading_intraday_load_reserved_seconds,
            min(_TICK_PREFETCH_RESERVE_SECONDS, interval_seconds / 2),
        ),
    )
    _perf_probe.observe_call("warmup.history", _time_mod.perf_counter() - prep_started)
    if (
        isinstance(state.intraday_daily_bars_cache, _FrozenIntradayPool)
        and state.intraday_daily_bars_cache.deferred_symbols
    ):
        state.partial_evaluation = True
        state.partial_evaluation_reason = (
            "history_preparation_budget"
            if state.intraday_bars_stats.get("history_window_exhausted")
            else "deadline_reserved_for_orders"
        )
        load_decision.partial_evaluation = True
        load_decision.partial_evaluation_reason = state.partial_evaluation_reason
    state.need_events = intraday_strategies_need_lane(
        service.registry, strategies.keys(), "events"
    )
    if state.need_events:
        with _perf_probe.step("warmup.events"):
            _warm_final_candidate_events(state)

    # ------------------------------------------------------------------
    # 加载板块统计数据（15 分钟 TTL 缓存，依赖 dragon_tiger；北向已按方案 B
    # 移除，sector lane 不再依赖 northbound）
    # 走统一 intraday_lane_call；缓存值为 4-tuple `(industry_map, sector_stats,
    # ths_sector_map, ths_sector_stats)`，TTL / fetched_at 由 IntradayLaneCache 自管。
    # 全空（两套 stats 都没拉到）→ fetch 返回 None，触发 short-circuit failure 并 stale 回退。
    # ------------------------------------------------------------------
    state.need_sector = requirements.need_sector_data
    if state.need_sector:
        sector_lane_enabled = load_guard.should_enable_lane(
            "sector_data",
            load_decision,
            _remaining_cycle_seconds(state.cycle_monotonic_start, interval_seconds),
        )

        def _fetch_sector() -> (
            tuple[
                dict[str, Any],
                dict[str, dict[str, Any]],
                dict[str, Any],
                dict[str, dict[str, Any]],
            ]
            | None
        ):
            board_result = service.provider.market_flow.get_industry_board_map()
            ths_result = service.provider.sector.get_ths_sector_map()
            if _provider_result_timed_out(board_result) or _provider_result_timed_out(
                ths_result
            ):
                state.provider_timeout_detected = True
            new_industry_map: dict[str, Any] | None = None
            if board_result.available and board_result.data:
                new_industry_map = board_result.data
            new_ths_sector_map: dict[str, Any] | None = None
            if ths_result.available and ths_result.data:
                new_ths_sector_map = ths_result.data
            realtime_returns = _build_realtime_returns_from_gateway(
                state.gateway, candidates
            )
            new_day_sector_stats: dict[str, dict[str, Any]] | None = None
            if (
                board_result.available
                and board_result.data
                and new_industry_map is not None
            ):
                new_day_sector_stats = service.candidates.compute_sector_stats_simple(
                    industry_map=new_industry_map,
                    day_northbound=state.day_northbound,
                    day_dragon_tiger=state.day_dragon_tiger,
                    realtime_returns=realtime_returns,
                )
            new_day_ths_sector_stats: dict[str, dict[str, Any]] | None = None
            if new_ths_sector_map is not None:
                new_day_ths_sector_stats = (
                    service.candidates.compute_sector_stats_simple(
                        industry_map={
                            "industry_to_symbols": new_ths_sector_map.get(
                                "sector_to_symbols", {}
                            ),
                        },
                        day_northbound=state.day_northbound,
                        day_dragon_tiger=state.day_dragon_tiger,
                        realtime_returns=realtime_returns,
                    )
                )
            if not new_day_sector_stats and not new_day_ths_sector_stats:
                # 两套 stats 都没拉到 → fetch 失败
                return None
            return (
                new_industry_map or {},
                new_day_sector_stats or {},
                new_ths_sector_map or {},
                new_day_ths_sector_stats or {},
            )

        sector_lane_result = intraday_lane_call(
            lane="sector",
            cache=_sector_lane_cache,
            short_circuit=_sector_lane_short_circuit,
            trade_date=trade_date,
            lane_enabled=sector_lane_enabled,
            fetch=_fetch_sector,
            is_timeout_exception=_is_provider_timeout_error,
            default=None,
        )
        if sector_lane_result.provider_timed_out:
            state.provider_timeout_detected = True
        if sector_lane_result.value is not None:
            (
                state.industry_map,
                state.day_sector_stats,
                state.ths_sector_map,
                state.day_ths_sector_stats,
            ) = sector_lane_result.value

    # ------------------------------------------------------------------
    # 雪球热股 lane（非核心 lane，失败仅 debug 日志；拆分前为内联 try/except）
    # ------------------------------------------------------------------
    if load_guard.should_enable_lane(
        "xueqiu_hot_stock",
        load_decision,
        _remaining_cycle_seconds(state.cycle_monotonic_start, interval_seconds),
    ):
        try:
            xueqiu_hot_result = service.candidates.load_xueqiu_hot_stock()
            _mark_provider_timeout(state, _provider_result_timed_out(xueqiu_hot_result))
            if xueqiu_hot_result.available and isinstance(xueqiu_hot_result.data, dict):
                state.day_xueqiu_hot_stock = xueqiu_hot_result.data
        except Exception as exc:
            _mark_provider_timeout(state, _is_provider_timeout_error(exc))
            logger.debug("盘中雪球热股加载失败", exc_info=True)


def _warm_final_candidate_events(state: _IntradayTickState) -> None:
    """只补最终名单与持仓的覆盖缺口；失败/降载时保留旧评分与原覆盖范围。"""
    targets = set(state.candidates) | set(state.local_positions)
    if not targets:
        return
    day = state.trade_date
    cache_key = f"{day}:{state.session.id}"
    previous = _event_lane_cache.get(cache_key) or _EventCoverage()
    attempted: set[str] = set()
    page_witnesses = dict(previous.page_witnesses)
    missing_targets = targets - previous.complete

    def fetch() -> _EventCoverage | None:
        provider = previous.provider or state.service._get_event_provider()
        attempted.update(missing_targets)
        with _perf_probe.step("events.fetch"):
            result = provider.fetch_market_events(
                day, page_size=30, target_symbols=missing_targets, intraday=True
            )
        _mark_provider_timeout(state, _provider_result_timed_out(result))
        events = (result.data or []) if result.available else []
        # 可消费已取得的阳性事件，但只有对应市场完整翻页才可证明无公告。
        complete = missing_targets.intersection(
            result.query_info.get("coverage_complete_symbols", ())
        )
        info = result.query_info
        for market, prefixes in (("sse", ("6",)), ("szse", ("0", "3"))):
            page = {
                "market": market,
                "cninfo_pages": (info.get("pages_per_column") or {}).get(market),
                "cninfo_complete": market in (info.get("complete_columns") or ()),
                "market_complete": market in (info.get("covered_markets") or ()),
            }
            if info.get(f"{market}_supplement") is not None:
                page["exchange"] = info[f"{market}_supplement"]
            for symbol in missing_targets:
                if symbol.startswith(prefixes):
                    page_witnesses[symbol] = page
        # 若上轮拿到原文但未得到评分，本轮响应缺页也应能用已知原文重试。
        to_score = {
            fp: e
            for fp, e in previous.events.items()
            if e.symbol in missing_targets
            and getattr(previous.scores.get(fp), "score", None) is None
        }
        to_score.update(
            {
                e.event_fingerprint: e
                for e in events
                if getattr(previous.scores.get(e.event_fingerprint), "score", None)
                is None
            }
        )
        unscored = list(to_score.values())
        scores = {}
        if unscored:
            with _perf_probe.step("events.score"):
                scores = provider.score_events(
                    unscored,
                    context_type="paper_trading",
                    context_id=state.session.id,
                    use_business_context=False,
                )
        try:
            events, scores = provider.merge_index_rebalance_events(
                events, scores, day, symbols=missing_targets
            )
        except Exception:
            logger.debug("盘中指数调仓事件注入失败 | trade_date=%s", day, exc_info=True)
        # 在途不算上游失败；保留本轮巨潮原页缓存，下一轮仍只查未覆盖标的。
        pending = (info.get("szse_supplement") or {}).get("reason") == "fetching"
        if not events and not complete and not scores and not pending:
            return None
        merged_events = {**previous.events, **{e.event_fingerprint: e for e in events}}
        merged_scores = {**previous.scores, **scores}
        incomplete_scores = {
            e.symbol
            for fp, e in merged_events.items()
            if getattr(merged_scores.get(fp), "score", None) is None
        }
        return _EventCoverage(
            merged_events,
            merged_scores,
            (previous.complete | complete) - incomplete_scores,
            previous.queried | missing_targets,
            provider,
            page_witnesses,
        )

    result = intraday_lane_call(
        lane="events",
        cache=_event_lane_cache,
        short_circuit=_event_lane_short_circuit,
        trade_date=cache_key,
        cache_covers=lambda cached: targets <= cached.complete,
        lane_enabled=state.load_guard.should_enable_lane(
            "events",
            state.load_decision,
            _remaining_cycle_seconds(
                state.cycle_monotonic_start, state.interval_seconds
            ),
        ),
        fetch=fetch,
        is_timeout_exception=_is_provider_timeout_error,
    )
    state.events_lane_source = result.source
    if result.provider_timed_out:
        state.provider_timeout_detected = True
    coverage = result.value or previous
    if result.source == "fresh":
        for symbol in missing_targets:
            _symbol_event_view_cache.pop((cache_key, symbol), None)
    state.events_lane_target_symbols = coverage.complete
    state.events_queried_symbols = coverage.queried | attempted
    state.event_page_witnesses = (
        page_witnesses if attempted else coverage.page_witnesses
    )
    state.events_source_loaded = bool(coverage.complete)
    state.day_events = list(coverage.events.values())
    state.day_event_scores = coverage.scores
    for event in state.day_events:
        state.events_by_symbol.setdefault(event.symbol, []).append(event)
    for fp, score in coverage.scores.items():
        state.scores_by_symbol.setdefault(score.symbol, {})[fp] = score


def _apply_dragon_tiger_priority(state: _IntradayTickState) -> None:
    """在龙虎榜 lane 可用后，优先保留已进入执行候选池的上榜标的。

    首轮候选切片无法依赖尚未加载的 T-1 榜单；本函数在榜单到位后只重排既有
    execution candidates，不扩大候选池，也不为排序额外请求外部数据。
    """
    source_net_buy: dict[str, float] = {}
    for item in state.day_dragon_tiger:
        if not isinstance(item, dict):
            continue
        raw_symbol = str(item.get("symbol", item.get("code", ""))).strip()
        if not raw_symbol:
            continue
        symbol = raw_symbol.zfill(6) if raw_symbol.isdigit() else raw_symbol
        try:
            source_net_buy[symbol] = source_net_buy.get(symbol, 0.0) + float(
                item.get("net_buy", item.get("net_buy_amount", 0))
            )
        except (TypeError, ValueError):
            continue

    source_symbols = set(source_net_buy)
    execution_symbols = list(dict.fromkeys(state.execution_candidates))
    execution_set = set(execution_symbols)
    priority_symbols = [
        symbol for symbol in execution_symbols if symbol in source_symbols
    ]
    if priority_symbols:
        state.candidates = state.load_guard.slice_candidates(
            state.execution_candidates,
            state.local_positions,
            state.load_decision,
            priority_symbols=priority_symbols,
        )

    min_cross_section_pct = float(
        (state.params_overrides.get("dragon_tiger") or {}).get(
            "min_cross_section_pct", 0.85
        )
    )
    top_signal_symbols: set[str] = set()
    if len(source_net_buy) >= 30:
        top_signal_symbols = {
            symbol
            for symbol in source_net_buy
            if (pct := cross_section_percentile(source_net_buy, symbol, min_samples=30))
            is not None
            and pct >= min_cross_section_pct
            and symbol in execution_set
        }

    runtime_symbols = set(state.candidates)
    runtime_priority_count = len(runtime_symbols & set(priority_symbols))
    runtime_top_signal_count = len(runtime_symbols & top_signal_symbols)
    state.dragon_tiger_runtime.update(
        {
            "source_row_count": len(state.day_dragon_tiger),
            "source_unique_symbol_count": len(source_symbols),
            "execution_overlap_count": len(priority_symbols),
            "runtime_overlap_count": runtime_priority_count,
            "runtime_priority_recall": round(
                runtime_priority_count / len(priority_symbols), 4
            )
            if priority_symbols
            else None,
            "top_signal_threshold": min_cross_section_pct,
            "top_signal_count": len(top_signal_symbols),
            "top_signal_runtime_count": runtime_top_signal_count,
            "top_signal_recall": round(
                runtime_top_signal_count / len(top_signal_symbols), 4
            )
            if top_signal_symbols
            else None,
            "candidate_budget": state.load_decision.candidate_budget,
            "priority_reordered": bool(priority_symbols),
        }
    )


# ---------------------------------------------------------------------------
# Step 5: 逐 symbol 评估（分钟线加载 + factor/signal 评估 + 分类派发）
# ---------------------------------------------------------------------------


def _step_evaluate_intraday_symbols(state: _IntradayTickState) -> None:
    """遍历候选股，构造 StrategyContext → 聚合 → 分类为 open / add / exit / reduce。"""
    service = state.service
    session = state.session
    gateway = state.gateway
    load_guard = state.load_guard
    load_decision = state.load_decision
    strategies = state.strategies
    weights = state.weights
    params_overrides = state.params_overrides
    group = state.group
    candidates = state.candidates
    local_positions = state.local_positions
    trade_date = state.trade_date
    interval_seconds = state.interval_seconds
    need_minute = state.need_minute
    need_events = state.need_events
    now_cst = state.now_cst

    # 横向截面因子：每 tick 构建一次（T-1 龙虎榜 / 北向 / 板块龙头），供
    # dragon_tiger 等策略做 min_cross_section_pct 同日横向分位。
    # P7：crowding_score 截面基于 T-1 日线（盘中不变），复用 P1 日线帧缓存
    # 每日构建一次后进程内缓存，不再恒跳过（消除盘中 100% 冷启动回退）。
    if state.cross_section_factors is None:
        try:
            crowding_symbols: list[str] = []
            if _crowding_xs_cache["trade_date"] != trade_date:
                crowding_symbols = [
                    s for s in candidates if s in state.intraday_daily_bars_cache
                ]
            state.cross_section_factors = (
                service.candidates.build_cross_section_factors(
                    symbols=crowding_symbols,
                    day_northbound=state.day_northbound,
                    day_dragon_tiger=state.day_dragon_tiger,
                    day_sector_stats=state.day_sector_stats,
                    industry_map=state.industry_map,
                    daily_bars_cache=state.intraday_daily_bars_cache,
                    day_xueqiu_hot_stock=state.day_xueqiu_hot_stock,
                )
            )
            if (
                crowding_symbols
                and load_decision.state is IntradayLoadState.closed
                and not state.partial_evaluation
            ):
                # 小批探测、仅评持仓或日线未备齐的局部截面不得被后续正常轮整日复用。
                _crowding_xs_cache["trade_date"] = trade_date
                _crowding_xs_cache["value"] = dict(
                    state.cross_section_factors.get("crowding_score", {})
                )
            elif (
                _crowding_xs_cache["trade_date"] == trade_date
                and _crowding_xs_cache["value"]
            ):
                # 后续 tick：直接复用当日 crowding 截面
                state.cross_section_factors["crowding_score"] = dict(
                    _crowding_xs_cache["value"]
                )
        except Exception:
            state.cross_section_factors = None
            logger.debug("盘中截面因子构建失败", exc_info=True)

    state.held_symbols_at_eval_start = sorted(local_positions)
    state.loop_entered_seconds = round(
        _time_mod.monotonic() - state.cycle_monotonic_start, 3
    )
    for symbol in candidates:
        remaining_seconds = _remaining_cycle_seconds(
            state.cycle_monotonic_start,
            interval_seconds,
        )
        if not load_guard.should_continue_candidate_loop(
            state.evaluated_count,
            remaining_seconds,
            has_position=symbol in local_positions,
        ):
            state.partial_evaluation = True
            state.partial_evaluation_reason = "deadline_reserved_for_orders"
            load_decision.partial_evaluation = True
            load_decision.partial_evaluation_reason = state.partial_evaluation_reason
            break
        _phase_t0 = _time_mod.perf_counter()
        snapshot = gateway.get_snapshot(
            symbol, include_bridge=symbol in local_positions
        )
        _perf_probe.observe_call("loop.snapshot", _time_mod.perf_counter() - _phase_t0)
        if snapshot is None or snapshot.last_price is None:
            continue
        _phase_t0 = _time_mod.perf_counter()
        daily_bars = _build_intraday_daily_bars(
            service,
            symbol,
            state.lookback_start,
            trade_date,
            snapshot,
            state.intraday_daily_bars_cache,
            prev_trade_date=state.prev_trade_date,
            stats=state.intraday_bars_stats,
        )
        _perf_probe.observe_call(
            "loop.daily_bars", _time_mod.perf_counter() - _phase_t0
        )
        if daily_bars is None or daily_bars.empty:
            continue

        _phase_t0 = _time_mod.perf_counter()
        minute_bars = None
        if need_minute and load_guard.should_enable_lane(
            "minute_bars",
            load_decision,
            _remaining_cycle_seconds(state.cycle_monotonic_start, interval_seconds),
        ):
            try:
                minute_result = gateway.get_minute_bars(symbol, trade_date, freq="5")
                _mark_provider_timeout(state, _provider_result_timed_out(minute_result))
                if minute_result.available and minute_result.data is not None:
                    minute_bars = _patch_minute_bars(minute_result.data, snapshot)
                elif minute_result.status == ProviderStatus.ERROR:
                    _mark_provider_timeout(
                        state,
                        _is_provider_timeout_error(
                            RuntimeError(minute_result.error_message or "")
                        ),
                    )
            except Exception as exc:
                _mark_provider_timeout(state, _is_provider_timeout_error(exc))
                logger.debug(
                    "盘中分钟线加载失败 | trade_date=%s symbol=%s",
                    trade_date,
                    symbol,
                    exc_info=True,
                )
        _perf_probe.observe_call(
            "loop.minute_bars", _time_mod.perf_counter() - _phase_t0
        )

        # 标的级事件视图（symbol-level 二级缓存）
        _phase_t0 = _time_mod.perf_counter()
        symbol_event_cache_key = (f"{trade_date}:{session.id}", symbol)
        symbol_event_view_ok = False
        if not need_events:
            symbol_events = []
            symbol_event_scores = {}
        elif (
            symbol in state.events_lane_target_symbols
            and symbol_event_cache_key in _symbol_event_view_cache
        ):
            symbol_events, symbol_event_scores = _symbol_event_view_cache[
                symbol_event_cache_key
            ]
            # 仅构建成功才会入缓存；缓存命中 ⇒ 上一 tick 已成功确定
            symbol_event_view_ok = True
        elif symbol in state.events_queried_symbols or load_guard.should_enable_lane(
            "events",
            load_decision,
            _remaining_cycle_seconds(state.cycle_monotonic_start, interval_seconds),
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
                        base_events=state.events_by_symbol.get(symbol, []),
                        base_scores=state.scores_by_symbol.get(symbol, {}),
                        context_type="paper_trading",
                        context_id=session.id,
                        allow_cold_fetch=False,
                        allow_llm_score=False,
                    )
                )
                symbol_event_view_ok = True
                if symbol in state.events_lane_target_symbols:
                    _symbol_event_view_cache[symbol_event_cache_key] = (
                        symbol_events,
                        symbol_event_scores,
                    )
            except Exception as exc:
                _mark_provider_timeout(state, _is_provider_timeout_error(exc))
                logger.debug(
                    "盘中标的事件视图构建失败 | trade_date=%s symbol=%s",
                    trade_date,
                    symbol,
                    exc_info=True,
                )
        else:
            symbol_events = []
            symbol_event_scores = {}
        _perf_probe.observe_call("loop.events", _time_mod.perf_counter() - _phase_t0)

        # 该标的的事件评估是否**已确认完整**：
        #   1) 市场级公告源加载成功（否则整条 lane 是未知）；
        #   2) 该标的确实在本次公告拉取的覆盖集合内（否则是从未查询）；
        #   3) 标的级视图构建成功（未命中 lane 开关或抛异常时为未知）；
        #   4) 不存在"有事件但无评分"的缺口（评分异常会留下未评分事件）。
        # 四项全满足时，空的 symbol_event_scores 才能读作"当日确实无事件"（已确认零值），
        # 否则必须保持 MISSING_DATA，避免把未知静默压成零（review 规则第九条）。
        unscored_event_fps = {e.event_fingerprint for e in symbol_events} - set(
            symbol_event_scores
        )
        symbol_event_confirmed = (
            state.events_source_loaded
            and symbol in state.events_lane_target_symbols
            and symbol_event_view_ok
            and not unscored_event_fps
        )

        # 板块数据：从预计算的 day_sector_stats 中提取该标的的板块信息
        sector_data = resolve_symbol_sector_data(
            symbol=symbol,
            industry_map=state.industry_map,
            industry_stats=state.day_sector_stats,
            ths_sector_map=state.ths_sector_map,
            ths_sector_stats=state.day_ths_sector_stats,
        )

        # tick_data 为 heavy lane：降载/熔断时 allow_tick_fetch=False，不发 MCP。
        allow_tick_fetch = load_guard.should_enable_lane(
            "tick_data",
            load_decision,
            _remaining_cycle_seconds(state.cycle_monotonic_start, interval_seconds),
        )
        _phase_t0 = _time_mod.perf_counter()
        evaluation = evaluate_symbol_strategies(
            symbol=symbol,
            trade_date=trade_date,
            daily_bars=daily_bars,
            minute_bars=minute_bars,
            northbound=state.day_northbound.get(symbol)
            if state.day_northbound
            else None,
            dragon_tiger=state.day_dragon_tiger,
            events=symbol_events,
            event_scores=symbol_event_scores,
            sector_data=sector_data,
            extra_context=service.candidates.build_strategy_extra_context(
                symbol,
                quote_snapshot={
                    "last_price": snapshot.last_price,
                    "open_price": snapshot.open_price,
                    "high_price": snapshot.high_price,
                    "low_price": snapshot.low_price,
                    "prev_close": snapshot.prev_close,
                    "sources": snapshot.sources,
                },
                xueqiu_hot_stock=state.day_xueqiu_hot_stock,
                cross_section_factors=state.cross_section_factors,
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
            # Phase B-12：盘中 wall-clock 透传给因子上下文，供策略专属窗口 gate 消费
            # （如 tail_execution_continuation 仅在 14:50~14:55 触发）。
            now=now_cst,
            allow_tick_fetch=allow_tick_fetch,
            mutex_groups=state.mutex_groups,
            expected_strategy_codes=state.expected_strategy_codes,
            # 事件源已加载时，"该标的当日无事件"是已确认的零值而非未知，
            # 避免 announcement_event 对无消息标的恒报 MISSING_DATA。
            event_source_loaded=symbol_event_confirmed,
        )
        _perf_probe.observe_call("loop.evaluate", _time_mod.perf_counter() - _phase_t0)
        hunt_results = evaluation.hunt_results
        aggregated = evaluation.aggregated
        aggregated.detail["market_data_quality"] = {
            "quote_price_contract": (snapshot.extra or {}).get("price_contract"),
            "daily_price_alignment": daily_bars.attrs.get("price_alignment"),
            "announcement_coverage": {
                "lane_source": state.events_lane_source,
                "queried": symbol in state.events_queried_symbols,
                "pages": state.event_page_witnesses.get(symbol),
                "covered_and_scored": symbol in state.events_lane_target_symbols,
                "view_built": symbol_event_view_ok,
                "confirmed": symbol_event_confirmed,
                "event_count": len(symbol_events),
                "scores": {
                    fp: score.score for fp, score in symbol_event_scores.items()
                },
            },
        }
        trigger_code = str(aggregated.detail.get("top_hunt_code", ""))
        open_dispatch_allowed = _is_strategy_open_dispatch_allowed(
            service=service,
            trigger_code=trigger_code,
            now_cst=now_cst,
            in_group_entry_window=state.in_entry_window,
        )
        extra_patch: dict[str, Any] = {}
        entry_thesis: dict[str, Any] = {}
        if aggregated.verdict in (ActionVerdict.OPEN, ActionVerdict.ADD):
            entry_thesis = build_entry_thesis(
                aggregated_detail=aggregated.detail or {},
                hunt_results=hunt_results,
                frozen_mutex_groups=state.mutex_groups,
                strategy_horizon_provider=service.registry.get_meta,
                fallback_time_stop_days=int(
                    (group.action_policy or {}).get("time_stop_days", 0) or 0
                ),
            )
            new_entries_ok = load_guard.should_enable_lane(
                "new_entries",
                load_decision,
                _remaining_cycle_seconds(state.cycle_monotonic_start, interval_seconds),
            )
            if not open_dispatch_allowed:
                extra_patch = attach_pending_entry_fields(
                    {},
                    action=aggregated.verdict.value,
                    decision_time=state.decision_time,
                    entry_thesis=entry_thesis,
                )
                extra_patch["dispatch"] = build_dispatch_payload(
                    outcome=DISPATCH_OUTCOME_WINDOW_BLOCKED,
                    action=aggregated.verdict.value,
                    decision_time=(
                        state.decision_time.isoformat()
                        if state.decision_time is not None
                        else None
                    ),
                    reason_detail="不在策略/组入场窗口",
                )
            elif aggregated.verdict == ActionVerdict.OPEN and not new_entries_ok:
                extra_patch = attach_pending_entry_fields(
                    {},
                    action=aggregated.verdict.value,
                    decision_time=state.decision_time,
                    entry_thesis=entry_thesis,
                )
                extra_patch["dispatch"] = build_dispatch_payload(
                    outcome=DISPATCH_OUTCOME_LOAD_GUARD_BLOCKED,
                    action=aggregated.verdict.value,
                    decision_time=(
                        state.decision_time.isoformat()
                        if state.decision_time is not None
                        else None
                    ),
                    reason_detail="load guard 禁止新开仓",
                )
            elif (
                aggregated.verdict == ActionVerdict.ADD
                and load_decision.protective_exit_only
            ):
                extra_patch = attach_pending_entry_fields(
                    {},
                    action=aggregated.verdict.value,
                    decision_time=state.decision_time,
                    entry_thesis=entry_thesis,
                )
                extra_patch["dispatch"] = build_dispatch_payload(
                    outcome=DISPATCH_OUTCOME_LOAD_GUARD_BLOCKED,
                    action=aggregated.verdict.value,
                    decision_time=(
                        state.decision_time.isoformat()
                        if state.decision_time is not None
                        else None
                    ),
                    reason_detail="load guard protective_exit_only，禁止加仓",
                )
            else:
                extra_patch = attach_pending_entry_fields(
                    {},
                    action=aggregated.verdict.value,
                    decision_time=state.decision_time,
                    entry_thesis=entry_thesis,
                )
                decision = EntryDecision(
                    symbol=symbol,
                    action=aggregated.verdict.value,
                    score=aggregated.hunt_score or 0.0,
                    trigger_code=trigger_code,
                    entry_thesis=entry_thesis,
                    decision_time=state.decision_time,
                    raw=snapshot,
                )
                if aggregated.verdict == ActionVerdict.OPEN:
                    state.open_signals.append(decision)
                else:
                    state.add_signals.append(decision)
        elif aggregated.verdict in (ActionVerdict.EXIT, ActionVerdict.REDUCE):
            has_position = (
                symbol in local_positions and local_positions[symbol].quantity > 0
            )
            if not state.in_exit_window:
                exit_outcome = DISPATCH_OUTCOME_WINDOW_BLOCKED
                exit_reason = "不在退出窗口"
            elif not has_position:
                exit_outcome = DISPATCH_OUTCOME_NO_SELLABLE_QTY
                exit_reason = "no_position"
            else:
                exit_outcome = DISPATCH_OUTCOME_PENDING_DISPATCH
                exit_reason = "评估完成，等待退出派单收口"
            extra_patch["dispatch"] = build_dispatch_payload(
                outcome=exit_outcome,
                action=aggregated.verdict.value,
                decision_time=(
                    state.decision_time.isoformat()
                    if state.decision_time is not None
                    else None
                ),
                reason_detail=exit_reason,
            )
        record_signal_audit_counters(
            lambda key, n=1: state.audit_counters.__setitem__(
                key, state.audit_counters.get(key, 0) + n
            ),
            aggregated.detail or {},
        )
        _queue_intraday_decision_snapshot(
            state=state,
            session_id=session.id,
            symbol=symbol,
            decision_time=state.decision_time,
            hunt_results=hunt_results,
            aggregated=aggregated,
            extra_patch=extra_patch,
        )
        state.evaluated_count += 1
        if state.first_evaluated_seconds is None or (
            state.first_candidate_seconds is None and symbol not in local_positions
        ):
            elapsed = round(_time_mod.monotonic() - state.cycle_monotonic_start, 3)
            if state.first_evaluated_seconds is None:
                state.first_evaluated_seconds = elapsed
            if symbol not in local_positions:
                state.first_candidate_seconds = elapsed
        if (
            state.in_exit_window
            and symbol in local_positions
            and (
                aggregated.verdict == ActionVerdict.EXIT
                or (
                    aggregated.verdict == ActionVerdict.BLOCK_NEW_ENTRY
                    and aggregated.avoid_hits
                )
            )
        ):
            state.exit_signals.append((symbol, snapshot))
        if (
            state.in_exit_window
            and symbol in local_positions
            and aggregated.verdict == ActionVerdict.REDUCE
        ):
            state.reduce_signals.append((symbol, snapshot))

    # P2：本 tick 全部评估完成后一次性批量落库决策快照
    _flush_intraday_decision_snapshots(state)
    service.db.commit()


# ---------------------------------------------------------------------------
# Step 6: time_stop_days 超时止损（组级 + 策略级）
# ---------------------------------------------------------------------------


def _step_apply_intraday_time_stop(state: _IntradayTickState) -> dict[str, int]:
    """组级 + 策略级 time_stop_days 派生 exit 补丁，返回 ``{symbol: holding_days}``。"""
    service = state.service
    group = state.group
    session_id = state.session_id
    local_positions = state.local_positions
    trade_date = state.trade_date
    gateway = state.gateway

    time_stop_holding_days: dict[str, int] = {}
    time_stop_days = int((group.action_policy or {}).get("time_stop_days", 0))
    # Phase B-15（差距报告 2.6）：策略级 time_stop_days 覆盖。
    # 即使组级 time_stop_days=0，若任一策略 meta.time_stop_days > 0 也需要评估。
    has_any_strategy_override = any(
        (getattr(m, "time_stop_days", 0) or 0) > 0 for m in service.registry.list_all()
    )
    if (time_stop_days > 0 or has_any_strategy_override) and state.in_exit_window:
        time_stop_exits = service.daily.detect_time_stop_exits(
            session_id, local_positions, trade_date, time_stop_days
        )
        report = getattr(service.daily, "_last_time_stop_report", None) or {}
        calendar = report.get("calendar") or {}
        service.daily._persist_time_stop_calendar(
            state.session, calendar, source="intraday"
        )
        existing_exit_symbols = {s for s, _ in state.exit_signals}
        for sym, holding_days in time_stop_exits.items():
            time_stop_holding_days[sym] = holding_days
            if sym not in existing_exit_symbols and sym in local_positions:
                snapshot = gateway.get_snapshot(sym, include_bridge=True)
                if snapshot is not None:
                    state.exit_signals.append((sym, snapshot))
    return time_stop_holding_days


# ---------------------------------------------------------------------------
# Step 7: 卖出执行（exit + reduce）
# ---------------------------------------------------------------------------


def _close_intraday_sell_dispatch(
    state: _IntradayTickState,
    symbol: str,
    action: str,
    outcome: str,
    reason_detail: str | None = None,
    trade: Any = None,
    price: float | None = None,
    quantity: int | None = None,
) -> None:
    close_exit_dispatch(
        state.service,
        state.session_id,
        symbol,
        state.decision_time,
        action=action,
        outcome=outcome,
        reason_detail=reason_detail,
        trade=trade,
        price=price,
        quantity=quantity,
    )


def _close_intraday_exit_dispatches(
    state: _IntradayTickState,
    *,
    outcome: str,
    reason_detail: str,
) -> None:
    for symbol, _snapshot in list(state.exit_signals):
        _close_intraday_sell_dispatch(state, symbol, "exit", outcome, reason_detail)
    for symbol, _snapshot in list(state.reduce_signals):
        _close_intraday_sell_dispatch(state, symbol, "reduce", outcome, reason_detail)


def _step_execute_intraday_exits_and_reduces(
    state: _IntradayTickState,
    time_stop_holding_days: dict[str, int],
) -> None:
    """派发 EXIT / REDUCE 卖单。仅在 in_exit_window + market_session 下运行。"""
    service = state.service
    session = state.session
    session_id = state.session_id
    group = state.group
    trade_date = state.trade_date
    slot_label = state.slot_label
    gateway = state.gateway
    local_positions = state.local_positions
    now_cst = state.now_cst

    if not (state.in_exit_window and _is_now_in_market_session(datetime.now(_CST))):
        _close_intraday_exit_dispatches(
            state,
            outcome=DISPATCH_OUTCOME_WINDOW_BLOCKED,
            reason_detail="不在退出窗口或非交易时段",
        )
        return

    if not state.broker_positions_query_ok:
        logger.error(
            "exit sellable unavailable: broker position query failed, fail-closed | session=%s",
            session.id,
        )

    time_stop_days = int((group.action_policy or {}).get("time_stop_days", 0))
    sell_reject_cooldown_cache: dict[tuple[str, str], bool] = {}
    uncertain_sell_cache: dict[str, bool] = {}
    # 卖单 stale 撤单（§8.5）：限价被盘口抛开的挂单会永久堵住退出；
    # 放在本步可让同一 tick 的 step7 重新派单。
    cancelled_stale_sells = service.reconciler.cancel_stale_open_sells(session_id)
    state.stale_sell_cancelled += cancelled_stale_sells
    if cancelled_stale_sells:
        logger.warning(
            "intraday cancelled stale open sell orders: session=%s count=%s",
            session_id,
            cancelled_stale_sells,
        )
    open_sell_trade_map = service.reconciler.get_open_sell_trade_map(session_id)

    for symbol, snapshot in state.exit_signals:
        time_stop_detail = (
            (getattr(service.daily, "_last_time_stop_report", None) or {}).get(
                "details"
            )
            or {}
        ).get(symbol) or {}
        effective_horizon_days = time_stop_detail.get("effective_horizon_days")
        pos = local_positions.get(symbol)
        if pos is None or pos.quantity <= 0:
            _close_intraday_sell_dispatch(
                state,
                symbol,
                "exit",
                DISPATCH_OUTCOME_NO_SELLABLE_QTY,
                "no_position",
            )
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
            _close_intraday_sell_dispatch(
                state,
                symbol,
                "exit",
                DISPATCH_OUTCOME_OPEN_ORDER_EXISTS,
                "open_sell_exists",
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
            _close_intraday_sell_dispatch(
                state,
                symbol,
                "exit",
                DISPATCH_OUTCOME_COOLDOWN,
                "recommended_action_block_symbol_today",
            )
            continue
        if _should_skip_symbol_for_uncertain_submission(
            service,
            session.id,
            trade_date,
            symbol,
            uncertain_sell_cache,
        ):
            _close_intraday_sell_dispatch(
                state,
                symbol,
                "exit",
                DISPATCH_OUTCOME_UNCERTAIN_SELL_BLOCKED,
                "submission_unknown_sell_frozen",
            )
            continue
        priced_snapshot = gateway.get_snapshot(symbol, include_bridge=True) or snapshot
        broker_position = state.bridge_positions_by_symbol.get(symbol) or {}
        sellable_summary = analyze_sellable_quantity_from_trade_log(
            service,
            session.id,
            symbol,
            pos.quantity,
            trade_date,
            **broker_position_sell_inputs(
                state.bridge_positions_by_symbol.get(symbol),
                query_ok=state.broker_positions_query_ok,
            ),
        )
        sellable_qty = int(sellable_summary["sellable_qty"] or 0)
        if sellable_qty <= 0:
            sell_reason = str(
                sellable_summary.get("reason") or "insufficient_sellable_qty"
            )
            if symbol in time_stop_holding_days or sell_reason == "broker_query_failed":
                logger.info(
                    "paper intraday time_stop skipped: session=%s tick=%s symbol=%s reason=%s holding_days=%s effective_horizon_days=%s group_time_stop_days=%s position_qty=%s sellable_qty=%s detail_reason=%s broker_sellable_qty=%s broker_volume_today=%s bought_today=%s sold_today=%s open_sell_frozen=%s uncertain_sell_frozen=%s",
                    session.id,
                    now_cst.isoformat(),
                    symbol,
                    sell_reason,
                    time_stop_holding_days.get(symbol),
                    effective_horizon_days,
                    time_stop_days,
                    pos.quantity,
                    sellable_qty,
                    sellable_summary.get("reason"),
                    sellable_summary.get("broker_sellable_qty"),
                    sellable_summary.get("broker_volume_today"),
                    sellable_summary.get("bought_today"),
                    sellable_summary.get("sold_today"),
                    sellable_summary.get("open_sell_frozen"),
                    sellable_summary.get("uncertain_sell_frozen"),
                )
            _close_intraday_sell_dispatch(
                state,
                symbol,
                "exit",
                (
                    DISPATCH_OUTCOME_POSITION_SYNC_FAILED
                    if sell_reason == "broker_query_failed"
                    else DISPATCH_OUTCOME_NO_SELLABLE_QTY
                ),
                sell_reason,
            )
            continue
        price = priced_snapshot.best_bid_price or priced_snapshot.last_price
        if price is None or price <= 0:
            _close_intraday_sell_dispatch(
                state,
                symbol,
                "exit",
                DISPATCH_OUTCOME_PRICE_INVALID,
                "price_invalid",
            )
            continue
        prev_close = priced_snapshot.prev_close or service.orders.get_prev_close(
            symbol, trade_date
        )
        trigger = (
            "intraday_time_stop"
            if symbol in time_stop_holding_days
            else "intraday_exit_signal"
        )
        if symbol in time_stop_holding_days:
            logger.info(
                "time_stop: session=%s tick=%s symbol=%s holding_days=%s effective_horizon_days=%s group_time_stop_days=%s sellable_qty=%s, 准备退出",
                session.id,
                now_cst.isoformat(),
                symbol,
                time_stop_holding_days[symbol],
                effective_horizon_days,
                time_stop_days,
                sellable_qty,
            )
        trade = service.orders.place_sell_order(
            session=session,
            symbol=symbol,
            quantity=sellable_qty,
            trade_date=trade_date,
            trigger_code=trigger,
            prev_close=prev_close,
            price=price,
            slot_label=slot_label,
        )
        if trade is not None and symbol in time_stop_holding_days:
            report = getattr(service.daily, "_last_time_stop_report", None) or {}
            detail = (report.get("details") or {}).get(symbol) or {
                "holding_trading_days": time_stop_holding_days[symbol],
            }
            persist_time_stop_exit_detail(
                service,
                session.id,
                trade,
                symbol,
                detail,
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
        if trade is not None and _counts_as_effective_order(trade):
            if symbol in state.bridge_positions_by_symbol:
                broker_position["sellable_quantity"] = max(
                    0,
                    int(broker_position.get("sellable_quantity"))
                    - int(trade.quantity or 0),
                )
            state.exit_count += 1
            if _is_open_sell_order_status(trade.order_status):
                open_sell_trade_map.setdefault(symbol, []).append(trade)
        _close_intraday_sell_dispatch(
            state,
            symbol,
            "exit",
            classify_exit_order_outcome(trade),
            None,
            trade=trade,
            price=float(price) if price is not None else None,
            quantity=sellable_qty,
        )

    reduce_fraction = float((group.action_policy or {}).get("reduce_fraction", 0.5))
    for symbol, snapshot in state.reduce_signals:
        pos = local_positions.get(symbol)
        if pos is None or pos.quantity <= 0:
            _close_intraday_sell_dispatch(
                state,
                symbol,
                "reduce",
                DISPATCH_OUTCOME_NO_SELLABLE_QTY,
                "no_position",
            )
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
            _close_intraday_sell_dispatch(
                state,
                symbol,
                "reduce",
                DISPATCH_OUTCOME_OPEN_ORDER_EXISTS,
                "open_sell_exists",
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
            _close_intraday_sell_dispatch(
                state,
                symbol,
                "reduce",
                DISPATCH_OUTCOME_COOLDOWN,
                "recommended_action_block_symbol_today",
            )
            continue
        if _should_skip_symbol_for_uncertain_submission(
            service,
            session.id,
            trade_date,
            symbol,
            uncertain_sell_cache,
        ):
            _close_intraday_sell_dispatch(
                state,
                symbol,
                "reduce",
                DISPATCH_OUTCOME_UNCERTAIN_SELL_BLOCKED,
                "submission_unknown_sell_frozen",
            )
            continue
        reduce_qty = int(pos.quantity * reduce_fraction / _LOT_SIZE) * _LOT_SIZE
        if reduce_qty <= 0:
            _close_intraday_sell_dispatch(
                state,
                symbol,
                "reduce",
                DISPATCH_OUTCOME_NO_SELLABLE_QTY,
                "reduce_qty_below_lot",
            )
            continue
        priced_snapshot = gateway.get_snapshot(symbol, include_bridge=True) or snapshot
        broker_position = state.bridge_positions_by_symbol.get(symbol) or {}
        sellable_summary = analyze_sellable_quantity_from_trade_log(
            service,
            session.id,
            symbol,
            pos.quantity,
            trade_date,
            **broker_position_sell_inputs(
                state.bridge_positions_by_symbol.get(symbol),
                query_ok=state.broker_positions_query_ok,
            ),
        )
        sellable_qty = min(int(sellable_summary["sellable_qty"] or 0), reduce_qty)
        if sellable_qty <= 0:
            sell_reason = str(
                sellable_summary.get("reason") or "insufficient_sellable_qty"
            )
            _close_intraday_sell_dispatch(
                state,
                symbol,
                "reduce",
                (
                    DISPATCH_OUTCOME_POSITION_SYNC_FAILED
                    if sell_reason == "broker_query_failed"
                    else DISPATCH_OUTCOME_NO_SELLABLE_QTY
                ),
                sell_reason,
            )
            continue
        price = priced_snapshot.best_bid_price or priced_snapshot.last_price
        if price is None or price <= 0:
            _close_intraday_sell_dispatch(
                state,
                symbol,
                "reduce",
                DISPATCH_OUTCOME_PRICE_INVALID,
                "price_invalid",
            )
            continue
        prev_close = priced_snapshot.prev_close or service.orders.get_prev_close(
            symbol, trade_date
        )
        trade = service.orders.place_sell_order(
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
        if trade is not None and _counts_as_effective_order(trade):
            if symbol in state.bridge_positions_by_symbol:
                broker_position["sellable_quantity"] = max(
                    0,
                    int(broker_position.get("sellable_quantity"))
                    - int(trade.quantity or 0),
                )
            state.exit_count += 1
            if _is_open_sell_order_status(trade.order_status):
                open_sell_trade_map.setdefault(symbol, []).append(trade)
        _close_intraday_sell_dispatch(
            state,
            symbol,
            "reduce",
            classify_exit_order_outcome(trade),
            None,
            trade=trade,
            price=float(price) if price is not None else None,
            quantity=sellable_qty,
        )


# ---------------------------------------------------------------------------
# Step 8: 买入执行（ADD 优先于 OPEN）
# ---------------------------------------------------------------------------


def _step_execute_intraday_opens_and_adds(state: _IntradayTickState) -> None:
    """派发 ADD / OPEN 买单，经 EntrySlotGate 在账户门内取得稳定权益与逐笔现金上下文并收口。"""
    service = state.service
    session = state.session
    session_id = state.session_id
    group = state.group
    trade_date = state.trade_date
    slot_label = state.slot_label
    gateway = state.gateway
    now_cst = state.now_cst

    state.add_signals.sort(key=lambda item: item.score, reverse=True)
    state.open_signals.sort(key=lambda item: item.score, reverse=True)
    decisions = list(state.add_signals) + list(state.open_signals)
    pre_blocked = (
        {DISPATCH_OUTCOME_TIME_STOP_EXIT: int(state.time_stop_add_blocked or 0)}
        if state.time_stop_add_blocked
        else None
    )
    if not decisions and not pre_blocked:
        state.entry_dispatch_counters = DispatchCounters().as_dict()
        return

    def _on_batch_sizing_ready(sizing_ctx: Any) -> None:
        state.available_cash = float(sizing_ctx.remaining_spendable_cash)
        state.open_buy_trade_map = service.reconciler.get_open_buy_trade_map(session_id)
        logger.info(
            "paper intraday tick: session=%s tick=%s open_buy_orders=%s "
            "batch_equity=%.2f effective_equity=%.2f broker_available_cash=%.2f "
            "capital_hold=%.2f unfrozen_open_buy_reserve=%.2f spendable_cash=%.2f",
            session_id,
            now_cst.isoformat(),
            sum(len(trades) for trades in state.open_buy_trade_map.values()),
            float(sizing_ctx.batch_equity),
            float(sizing_ctx.effective_equity),
            float(sizing_ctx.broker_available_cash),
            float(sizing_ctx.capital_hold),
            float(sizing_ctx.unfrozen_open_buy_reserve),
            float(sizing_ctx.remaining_spendable_cash),
        )

    def _pre_check(decision: EntryDecision) -> str | None:
        if not _is_now_in_market_session(datetime.now(_CST)):
            return DISPATCH_OUTCOME_WINDOW_BLOCKED
        if service.candidates.is_symbol_in_entry_cooldown(
            session.id, decision.symbol, trade_date, group
        ):
            return DISPATCH_OUTCOME_COOLDOWN
        return None

    def _price_resolver(decision: EntryDecision) -> float | None:
        snapshot = decision.raw
        priced = gateway.get_snapshot(decision.symbol, include_bridge=True) or snapshot
        if priced is None:
            return None
        return priced.best_ask_price or priced.last_price

    def _prev_close_resolver(decision: EntryDecision) -> float | None:
        snapshot = decision.raw
        priced = snapshot
        if priced is not None and getattr(priced, "prev_close", None):
            return priced.prev_close
        return service.orders.get_prev_close(decision.symbol, trade_date)

    gate = EntrySlotGate(
        service,
        session.id,
        max_positions=int(group.max_positions),
        holder=f"intraday-entry:session={session.id}",
        trade_date=trade_date,
    )

    def _on_ordered(_symbol: str, qty: int, price: float) -> None:
        if gate.sizing_context is not None:
            state.available_cash = float(gate.sizing_context.remaining_spendable_cash)
        state.open_count += 1

    counters = DispatchCounters()
    ctx = DispatchContext(
        service=service,
        session=session,
        trade_date=trade_date,
        gate=gate,
        counters=counters,
        slot_label=slot_label,
        group=group,
        reconcile_before_refresh=True,
        require_account_capital=True,
        on_batch_sizing_ready=_on_batch_sizing_ready,
        pre_check=_pre_check,
        on_ordered=_on_ordered,
        price_resolver=_price_resolver,
        prev_close_resolver=_prev_close_resolver,
    )
    execute_entry_dispatch(ctx, decisions, pre_blocked=pre_blocked)
    finalize_pending_dispatches(ctx, decisions)
    state.local_positions = service.reconciler.load_local_positions(session_id)
    state.open_count = counters.ordered + counters.submission_unknown
    state.entry_dispatch_counters = counters.as_dict()
    state.entry_slot_snapshot = {
        "occupied": len(gate.state.occupied),
        "max_positions": int(group.max_positions),
        "open_or_uncertain_buy_symbols": sorted(
            gate.state.open_or_uncertain_buy_symbols
        ),
        "positions": sorted(gate.state.position_symbols),
    }
    manifest = dict(session.input_manifest or {})
    manifest["entry_dispatch"] = state.entry_dispatch_counters
    manifest["entry_slot"] = {
        "occupied": len(gate.state.occupied),
        "max_positions": int(group.max_positions),
        "open_or_uncertain_buy_symbols": sorted(
            gate.state.open_or_uncertain_buy_symbols
        ),
        "positions": sorted(gate.state.position_symbols),
    }
    session.input_manifest = manifest
    service.db.commit()


# ---------------------------------------------------------------------------
# Step 9: finalize —— sync_positions + reconcile + complete_tick + manifest 收尾
# ---------------------------------------------------------------------------


def _step_finalize_intraday_tick(state: _IntradayTickState) -> dict[str, Any]:
    """最终 sync + reconcile + IntradayLoadGuard.complete_tick + 构造返回 dict。"""
    service = state.service
    session = state.session
    session_id = state.session_id
    group = state.group
    load_guard = state.load_guard
    load_decision = state.load_decision
    now_cst = state.now_cst
    trade_date = state.trade_date
    interval_seconds = state.interval_seconds

    tick_coord_stats = _end_tick_data_cycle(state)
    if int(tick_coord_stats.get("timeouts") or 0) > 0:
        _mark_provider_timeout(state, True)

    live_slot = snapshot_entry_slot_state(
        service,
        session_id,
        int(getattr(group, "max_positions", 0) or 0),
    )
    service.reconciler.reconcile_orders(session_id)
    synced_positions = (
        live_slot.get("positions") or [] if live_slot.get("query_ok") else []
    )
    # 先刷入本轮决策和成交，再从同一事务刷新漏斗和风险；不能在慢查询前
    # 就向负载守卫报完成。最终提交和退出另由调度器记录，保持单次提交。
    with _perf_probe.step("finalize.observability"):
        session.provider_manifest = {
            **(session.provider_manifest or {}),
            "itick": ITickProvider().backend_status(),
        }
        service.db.flush()
        refresh_session_observability(service.db, session, trade_date)
    tick_at = _utc_now()
    session.last_intraday_tick_at = tick_at
    cycle_duration_seconds = _time_mod.monotonic() - state.cycle_monotonic_start
    cycle_lag_seconds = max(0.0, cycle_duration_seconds - float(interval_seconds))
    deadline_ratio = cycle_duration_seconds / max(float(interval_seconds), 1.0)
    per_symbol_eval_ms = (
        (cycle_duration_seconds * 1000.0) / state.evaluated_count
        if state.evaluated_count > 0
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
            candidate_count_before_budget=state.original_runtime_candidate_count,
            candidate_count_after_budget=len(state.candidates),
            load_shed_applied=load_decision.load_shed_applied,
            disabled_data_lanes=load_decision.disabled_data_lanes,
            partial_evaluation=state.partial_evaluation,
            partial_evaluation_reason=state.partial_evaluation_reason,
            provider_timeout=state.provider_timeout_detected,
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
    manifest.pop("last_intraday_tick_error", None)
    manifest.pop("last_intraday_tick_error_type", None)
    # P6：盘中日线构建降级计数（turnover T-1 回退 / 尾行校验重拉）与
    # P2 快照写入统计，暴露到 manifest 供健康面板 / 巡检消费。
    manifest["intraday_bars_stats"] = {
        "quote_price_fields_missing": 0,
        "quote_suspended": 0,
        "quote_price_fields_unknown": 0,
        **state.intraday_bars_stats,
    }
    # §8.5 卖单 stale 撤单回显：0 表示本 tick 无挂空卖单，与大干 0 严格区分。
    manifest["stale_sell_cancel"] = {
        "cancelled_count": int(state.stale_sell_cancelled),
        "min_age_seconds": int(_OPEN_SELL_CANCEL_MIN_AGE.total_seconds()),
        "retry_cooldown_seconds": int(_OPEN_SELL_CANCEL_RETRY_COOLDOWN.total_seconds()),
    }
    # T8a 回显：涨停排队买单最长保留时间（秒），巡检按回显判读而非文档声明。
    manifest["limit_up_hold_cancel"] = {
        "max_age_seconds": int(_LIMIT_UP_BUY_HOLD_MAX_AGE.total_seconds()),
    }
    manifest["candidate_progress"] = {
        "mode_at_start": load_decision.mode.value,
        "budget_at_start": load_decision.candidate_budget,
        "held_at_start": len(state.held_symbols_at_eval_start)
        if state.held_symbols_at_eval_start is not None
        else None,
        "held_symbols_at_start": state.held_symbols_at_eval_start,
        "evaluated": state.evaluated_count,
        "deduped_tick_available": state.deduped_tick_available,
        "flush_failed": state.decision_snapshot_flush_failed,
        "loop_entered_seconds": state.loop_entered_seconds,
        "first_evaluated_seconds": state.first_evaluated_seconds,
        "first_nonheld_seconds": state.first_candidate_seconds,
    }
    if (
        load_decision.state is not IntradayLoadState.closed
        or state.evaluated_count == 0
    ):
        logger.info(
            "盘中恢复进度 | session=%s slot=%s progress=%s",
            session_id,
            state.slot_label,
            manifest["candidate_progress"],
        )
    manifest["decision_rows_written"] = state.decision_rows_written
    manifest["decision_rows_deduped"] = len(state.deduped_tick_available)
    manifest["dragon_tiger_runtime"] = dict(state.dragon_tiger_runtime)
    # 周期诊断缺失时不能沿用上一轮的成功结果。
    manifest["tick_data_coordinator"] = dict(tick_coord_stats)
    manifest.pop("eastmoney_quote_client", None)
    if tick_coord_stats:
        try:
            from app.services.data.eastmoney_quote_client import (
                get_eastmoney_quote_client,
            )

            manifest["eastmoney_quote_client"] = get_eastmoney_quote_client().snapshot()
        except Exception:
            logger.debug("eastmoney_quote_client.snapshot 失败", exc_info=True)
    # 分钟线 bucket 缓存回显（R1）：区分「缓存未生效」与「已生效且全命中」。
    if state.gateway is not None:
        manifest["minute_bars_cache"] = state.gateway.minute_bars_cache_stats()
    # 盘中分阶段耗时回显（R1）：tick 耗时按阶段分解，供巡检按回显判读而非外推。
    _tick_probe = _perf_probe.current()
    manifest["intraday_perf"] = (
        _tick_probe.to_dict()
        if _tick_probe is not None and _tick_probe.has_data()
        else {}
    )
    manifest["runtime_candidate_count"] = len(state.candidates)
    manifest["runtime_candidate_count_before_overload"] = (
        state.original_runtime_candidate_count
    )
    manifest["candidate_count_before_budget"] = state.original_runtime_candidate_count
    manifest["candidate_count_after_budget"] = len(state.candidates)
    manifest["runtime_overload_pruned"] = False
    load_patch = load_guard.to_manifest_patch()
    manifest.update(load_patch)
    # 下一轮开始会先提交新负载，评估、写入和逐笔统计则只在正常完成时更新。
    # 同次提交保留这轮的时点及负载；评估中途或收尾才关停不能倒算为预取未启动。
    manifest["completed_intraday_cycle"] = {
        "cycle_id": f"{session_id}:{trade_date}:{state.slot_label}",
        "started_at": manifest.get("last_intraday_tick_started_at"),
        "completed_at": tick_at.isoformat(),
        "config_generation_id": (manifest.get("config_generation") or {}).get(
            "generation_id"
        ),
        "load": load_patch,
        "disabled_lanes_at_start": list(state.disabled_lanes_at_start),
    }
    for key in SIGNAL_AUDIT_COUNTER_KEYS:
        manifest[key] = 0
    for key, value in (state.audit_counters or {}).items():
        manifest[key] = int(value)
    manifest["entry_dispatch"] = dict(
        state.entry_dispatch_counters or DispatchCounters().as_dict()
    )
    manifest["entry_slot"] = live_slot
    session.input_manifest = manifest
    commit_started = _time_mod.monotonic()
    service.db.commit()

    return {
        "worker_receipt": {
            "cycle_id": manifest["completed_intraday_cycle"]["cycle_id"],
            "completed_at": tick_at.isoformat(),
            "commit_seconds": round(_time_mod.monotonic() - commit_started, 4),
            "interval_seconds": interval_seconds,
            "mode": load_decision.mode.value,
            "candidate_budget": load_decision.candidate_budget,
            "planned_next_candidate_budget": load_patch.get("next_candidate_budget"),
        },
        "trade_date": trade_date,
        "tick_time": now_cst.isoformat(),
        "evaluated_count": state.evaluated_count,
        "trades_count": state.exit_count + state.open_count,
        "open_count": state.open_count,
        "exit_count": state.exit_count,
        "entry_window_open": state.in_entry_window,
        "exit_window_open": state.in_exit_window,
        "intraday_strategy_codes": sorted(state.strategies.keys()),
        "positions_synced": len(synced_positions),
        "intraday_load_state": completed_decision.state.value,
        "candidate_budget": completed_decision.candidate_budget,
        "load_shed_applied": completed_decision.load_shed_applied,
        "disabled_data_lanes": list(completed_decision.disabled_data_lanes),
        "candidate_trade_date": state.used_snapshot_trade_date,
        "used_snapshot_trade_date": state.used_snapshot_trade_date,
        "stale_snapshot": state.stale_snapshot,
        "selection_filter_status": state.selection_filter_status,
    }


def _load_intraday_strategies(
    service: "PaperTradingService",
    members: list["StrategyGroupMember"],
) -> tuple[dict[str, Any], dict[str, float], dict[str, dict[str, Any]]]:
    """Phase B-8: 载入盘中可执行策略，由 `StrategyMeta.intraday_executable`
    与 `StrategyMeta.intraday_required_lanes` 控制：

    载入条件（与拆分前等价）：
      1. member.enabled 且 meta.status == ENABLED 且 instance 已注册；
      2. meta.intraday_executable 为 True；
      3. 如果 meta.intraday_required_lanes 包含 "minute_bars"，则需 pytdx_enabled
         （minute_bars lane 在载入期的硬物理可用性检查）。
    载入后是否按 disabled_data_lanes 剖除，由
    `_drop_strategies_for_disabled_lanes` 独立完成。
    """
    pytdx_enabled = service._get_realtime_market_provider().pytdx_enabled

    strategies: dict[str, Any] = {}
    weights: dict[str, float] = {}
    params_overrides: dict[str, dict[str, Any]] = {}
    for member in members:
        if not getattr(member, "enabled", True):
            continue
        meta = service.registry.get_meta(member.strategy_code)
        instance = service.registry.get_instance(member.strategy_code)
        if meta is None or instance is None or meta.status != StrategyStatus.ENABLED:
            continue
        if not meta.intraday_executable:
            continue
        # minute_bars 是唯一需要在载入期检查硬可用性的 lane（pytdx_enabled 全局开关）；
        # 其他 lane 的运行期可用性由 IntradayLoadGuard 动态决定，由
        # `_drop_strategies_for_disabled_lanes` 处理。
        if "minute_bars" in meta.intraday_required_lanes and not pytdx_enabled:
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
    """Phase B-8：在 IntradayLoadGuard 熔断某条 lane 后，按
    `meta.intraday_required_lanes` 剖除已加载的策略。

    原则：一个策略的任一 required lane 出现在 disabled 集合中，即被剖除。

    与拆分前一致，返回被剖除的 code 集合供调用方记录 manifest。
    另外兼容历史行为：如果某个策略的 `meta.intraday_required_lanes`
    未显式包含 minute_bars（例如未来某 strategy 仅在 data_dependencies 中声明
    minute_bars 依赖却未同步加到 required_lanes），仍以 data_dependencies 兜底，
    避免迁移期遗漏。
    """
    disabled = set(disabled_data_lanes)
    if not disabled:
        return set()

    strategy_codes = collect_intraday_strategies_blocked_by_disabled_lanes(
        service.registry, list(strategies.keys()), disabled
    )
    # minute_bars 兑底：以 data_dependencies 为补丁（与拆分前一致）。
    if "minute_bars" in disabled:
        for code in list(strategies.keys()):
            meta = service.registry.get_meta(code)
            if meta is not None and "minute_bars" in meta.data_dependencies:
                strategy_codes.add(code)

    removed: set[str] = set()
    for code in strategy_codes:
        if code in strategies:
            removed.add(code)
        strategies.pop(code, None)
        weights.pop(code, None)
        params_overrides.pop(code, None)
    return removed


class _FrozenIntradayPool(dict):
    """单轮备池冻结视图：区分“本轮已备齐（含已证无数据）”“因委托预留延后”与“未备池”。"""

    def __init__(
        self,
        mapping: dict[str, pd.DataFrame] | None = None,
        *,
        prepared_symbols: frozenset[str] = frozenset(),
        deferred_symbols: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__(mapping or {})
        self.prepared_symbols = prepared_symbols
        self.deferred_symbols = deferred_symbols


def _build_intraday_daily_bars(
    service: "PaperTradingService",
    symbol: str,
    start_date: str,
    trade_date: str,
    snapshot: Any,
    bars_cache: dict[str, pd.DataFrame] | None = None,
    *,
    prev_trade_date: str | None = None,
    stats: dict[str, Any] | None = None,
) -> pd.DataFrame | None:
    # 盘中阶段当天日线尚未收盘，仅请求至前一天；今天的 bar 由快照数据构造并追加
    from datetime import date as _date

    yesterday = (_date.fromisoformat(trade_date) - timedelta(days=1)).isoformat()
    if isinstance(bars_cache, _FrozenIntradayPool):
        sym_key = str(symbol).strip().zfill(6)
        if (
            symbol in bars_cache.deferred_symbols
            or sym_key in bars_cache.deferred_symbols
        ):
            return None
        if (
            symbol in bars_cache.prepared_symbols
            or sym_key in bars_cache.prepared_symbols
        ):
            cached = bars_cache.get(symbol)
            if cached is None and sym_key != symbol:
                cached = bars_cache.get(sym_key)
            if cached is None:
                return None
            df = cached.copy()
        else:
            daily_result = service.provider.bars.get_daily_bars(
                symbol, start_date, yesterday
            )
            if not daily_result.available or daily_result.data is None:
                return None
            df = daily_result.data.copy()
    else:
        cached = bars_cache.get(symbol) if bars_cache is not None else None
        if cached is not None:
            df = cached.copy()
            # P5：缓存尾行必须落在前一交易日，否则 adj_factor（尾 close ÷ 快照
            # prev_close）会错位（停牌 / 缓存缺尾）。校验失败则弃用缓存回退
            # provider 重拉，并回写到当日帧缓存（标记 provider_verified 避免重复重拉）。
            if (
                prev_trade_date
                and not df.empty
                and "date" in df.columns
                and str(df["date"].iloc[-1])[:10] != prev_trade_date
                and symbol not in _intraday_bars_day_cache["provider_verified"]
            ):
                if stats is not None:
                    stats["stale_tail_refetch"] = stats.get("stale_tail_refetch", 0) + 1
                daily_result = service.provider.bars.get_daily_bars(
                    symbol, start_date, yesterday
                )
                _intraday_bars_day_cache["provider_verified"].add(symbol)
                if daily_result.available and daily_result.data is not None:
                    df = daily_result.data.copy()
                    _intraday_bars_day_cache["frames"][symbol] = daily_result.data
                    _intraday_bars_day_cache.setdefault("raw_frames", {}).pop(
                        symbol, None
                    )
                    _intraday_bars_day_cache.setdefault("frame_bar_revs", {}).pop(
                        symbol, None
                    )
                # provider 也拉不到更新数据时保留缓存序列（可能确实停牌）
        else:
            daily_result = service.provider.bars.get_daily_bars(
                symbol, start_date, yesterday
            )
            if not daily_result.available or daily_result.data is None:
                return None
            df = daily_result.data.copy()
            # 回写当日帧缓存，后续 tick 不再重复走 provider（P1 增量路径）。
            if bars_cache is not None:
                _intraday_bars_day_cache["frames"][symbol] = daily_result.data
                _intraday_bars_day_cache.setdefault("raw_frames", {}).pop(symbol, None)
                _intraday_bars_day_cache.setdefault("frame_bar_revs", {}).pop(
                    symbol, None
                )
                _intraday_bars_day_cache["db_missing"].discard(symbol)
                _intraday_bars_day_cache["provider_verified"].add(symbol)
    if df.empty:
        return None
    if "date" not in df.columns:
        return None
    df["date"] = df["date"].astype(str).str[:10]
    # 缓存若意外包含今日行，也只能用上一日收盘建立 raw→hfq 的比例。
    # 不用今日旧 close 反复缩放，更不能在缺昨收时默认为 1 混拼两种量纲。
    df = df.loc[df["date"] < trade_date].sort_values("date").copy()
    hfq_prev_close = df.iloc[-1].get("close") if not df.empty else None
    raw_prev_close = snapshot.prev_close
    try:
        hfq_prev_close = float(hfq_prev_close)
        raw_prev_close = float(raw_prev_close)
        aligned = (
            math.isfinite(hfq_prev_close)
            and hfq_prev_close > 0
            and math.isfinite(raw_prev_close)
            and raw_prev_close > 0
        )
    except (TypeError, ValueError):
        aligned = False
    if not aligned:
        if stats is not None:
            stats["price_alignment_missing"] = (
                stats.get("price_alignment_missing", 0) + 1
            )
            stats.setdefault("price_alignment_missing_details", []).append(
                {
                    **snapshot.price_diagnostics(trade_date),
                    "reason": "missing_price_alignment",
                    "raw_prev_close": raw_prev_close
                    if isinstance(raw_prev_close, (int, float))
                    and math.isfinite(raw_prev_close)
                    else None,
                    "hfq_prev_close": hfq_prev_close
                    if isinstance(hfq_prev_close, (int, float))
                    and math.isfinite(hfq_prev_close)
                    else None,
                }
            )
        logger.warning(
            "intraday daily bars unavailable: symbol=%s date=%s reason=missing_price_alignment raw_prev_close=%s hfq_prev_close=%s",
            symbol,
            trade_date,
            raw_prev_close,
            hfq_prev_close,
        )
        return None
    missing_fields = snapshot.missing_price_fields
    if missing_fields:
        diagnostic = snapshot.price_diagnostics(trade_date)
        suspended = diagnostic["trading_status"] == "suspended"
        if stats is not None:
            stats["quote_price_fields_missing"] = (
                stats.get("quote_price_fields_missing", 0) + 1
            )
            key = "quote_suspended" if suspended else "quote_price_fields_unknown"
            stats[key] = stats.get(key, 0) + 1
            stats.setdefault("quote_price_fields_missing_details", []).append(
                {
                    **diagnostic,
                    "reason": "suspended" if suspended else "missing_quote_fields",
                }
            )
        log = logger.info if suspended else logger.warning
        log(
            "intraday daily bars unavailable: symbol=%s date=%s reason=missing_quote_fields fields=%s",
            symbol,
            trade_date,
            missing_fields,
        )
        return None  # 不用昨收伪造开/高/低；最新价仍可供独立退出和订单路径使用
    adj_factor = hfq_prev_close / raw_prev_close
    if stats is not None:
        stats["price_alignment_ok"] = stats.get("price_alignment_ok", 0) + 1
    if stats is not None and snapshot.turnover_rate is None:
        stats["turnover_missing"] = stats.get("turnover_missing", 0) + 1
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
        "turnover_rate": snapshot.turnover_rate,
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
    df.attrs["price_alignment"] = {
        "status": "ok",
        "history_basis": "hfq",
        "quote_basis": "raw",
        "factor": adj_factor,
        "raw_prev_close": raw_prev_close,
        "hfq_prev_close": hfq_prev_close,
        "quote_field_sources": dict(getattr(snapshot, "field_sources", {}) or {}),
    }
    return df


def _get_prev_trade_date_cached(
    service: "PaperTradingService", trade_date: str
) -> str | None:
    """P5：前一交易日按 trade_date 进程内缓存，避免每 tick 重查交易日历。"""
    cached = _prev_trade_date_cache.get(trade_date)
    if cached is not None:
        return cached or None
    prev_td = _resolve_prev_trade_date(service, trade_date)
    _prev_trade_date_cache[trade_date] = prev_td or ""
    return prev_td


def _get_intraday_pool_revisions(
    service: PaperTradingService,
    symbols: list[str],
) -> tuple[Any, str, dict[str, str]] | None:
    """备池入口单次批量管道核对已发布日历版本与整池各标的规范后复权行情版本。"""
    bars = getattr(getattr(service, "provider", None), "bars", None)
    if bars is None:
        return None
    pool_rev_fn = getattr(bars, "get_intraday_pool_revisions", None)
    state_fn = getattr(bars, "get_published_intraday_calendar_state", None)
    proj_fn = getattr(bars, "project_intraday_history_frame", None)
    if not (callable(pool_rev_fn) and callable(state_fn) and callable(proj_fn)):
        return None
    try:
        raw_revs = pool_rev_fn(symbols, adjust="hfq", exchange="SSE")
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None
    if not (isinstance(raw_revs, tuple) and len(raw_revs) == 2):
        return None
    cur_cal_rev, bar_revs = raw_revs
    if not (isinstance(cur_cal_rev, str) and isinstance(bar_revs, dict)):
        return None
    clean_bar_revs = {str(k): v for k, v in bar_revs.items() if isinstance(v, str)}
    return bars, cur_cal_rev, clean_bar_revs


def _resolve_intraday_calendar_facts(
    bars: Any,
    cur_cal_rev: str,
    start_date: str,
    end_date: str,
) -> tuple[str, list[str] | None, dict[str, str], frozenset[str]] | None:
    """在日历版本变更或有缺票需要投影时读取已发布日历事实，同版本/同区间直接复用缓存。"""
    cached_facts = _intraday_bars_day_cache.get("cal_facts")
    if (
        isinstance(cached_facts, tuple)
        and len(cached_facts) == 6
        and cached_facts[0] == cur_cal_rev
        and cached_facts[1] == start_date
        and cached_facts[2] == end_date
    ):
        return (
            cached_facts[0],
            cached_facts[3],
            cached_facts[4],
            cached_facts[5],
        )
    try:
        state = bars.get_published_intraday_calendar_state(start_date, end_date)
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None
    if not (isinstance(state, tuple) and len(state) == 4):
        return None
    state_rev, expected_dates, proven_prev_map, proven_open_dates = state
    if not (
        isinstance(state_rev, str)
        and (expected_dates is None or isinstance(expected_dates, list))
        and isinstance(proven_prev_map, dict)
        and isinstance(proven_open_dates, (set, frozenset))
    ):
        return None
    frozen_open = frozenset(proven_open_dates)
    _intraday_bars_day_cache["cal_facts"] = (
        state_rev,
        start_date,
        end_date,
        expected_dates,
        proven_prev_map,
        frozen_open,
    )
    return (state_rev, expected_dates, proven_prev_map, frozen_open)


def _resolve_intraday_pool_expected_tail(
    *,
    end_date: str,
    prev_trade_date: str | None,
    expected_dates: list[str] | None,
    proven_prev_map: dict[str, str],
) -> str | None:
    """推导本轮备池用于识别缺尾行的目标尾日（优先采用已证完整日历，不猜节假日）。"""
    if expected_dates is not None:
        return expected_dates[-1] if expected_dates else None
    end_key = str(end_date or "").strip()[:10]
    cand = str(prev_trade_date or "").strip()[:10]
    if cand and (not end_key or cand <= end_key):
        in_closed_gap = any(
            prev_d and target_d and prev_d < cand < target_d
            for target_d, prev_d in proven_prev_map.items()
        )
        if not in_closed_gap:
            return cand
    if not end_key:
        return None
    for target_d, prev_d in proven_prev_map.items():
        if prev_d and target_d and prev_d < end_key < target_d:
            return prev_d
    try:
        if datetime.strptime(end_key, "%Y-%m-%d").weekday() >= 5:
            return None
    except ValueError:
        return None
    return end_key


def _is_canonical_sina_daily_result(bars_provider: Any, daily_res: Any) -> bool:
    """判断 provider 返回的日线结果是否属于可共享落库的规范新浪后复权序列。"""
    shareable_fn = getattr(bars_provider, "_shareable_daily_prices", None)
    if callable(shareable_fn):
        try:
            return bool(shareable_fn(daily_res, "hfq"))
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
    source = (getattr(daily_res, "query_info", None) or {}).get("source")
    return source in ("sina", "disk_cache", "disk_cache+akshare_incremental")


def _resolve_fallback_mem_ttl(bars_provider: Any, daily_res: Any) -> float:
    """为只读备源与无数据结果计算有界短内存 TTL（绝不冻结全天）。"""
    ttl_fn = getattr(bars_provider, "_resolve_daily_mem_ttl", None)
    ttl_sec = 60.0
    if callable(ttl_fn):
        try:
            raw_ttl = float(ttl_fn(daily_res))
            if math.isfinite(raw_ttl) and raw_ttl > 0:
                ttl_sec = raw_ttl
        except (AttributeError, KeyError, TypeError, ValueError):
            ttl_sec = 60.0
    return min(ttl_sec, 300.0)


def _intraday_history_requests(
    symbols: list[str],
    held: frozenset[str],
    fetch: Callable[..., Any],
    start_date: str,
    end_date: str,
    allowed: Callable[[str, bool], bool] | None,
    deadline: float | None,
    stats: dict[str, Any] | None,
) -> Iterator[tuple[str, Any]]:
    """持仓同步优先；其余仅并发源请求。版本校验、缓存更新仍由调用线程串行完成。"""
    for symbol in symbols:
        if symbol in held:
            if allowed and not allowed(symbol, True):
                yield symbol, None
            else:
                yield symbol, fetch(symbol, start_date, end_date)
    queue = iter(s for s in symbols if s not in held)
    if deadline is None:
        for symbol in queue:
            if allowed and not allowed(symbol, False):
                yield symbol, None
            else:
                yield symbol, fetch(symbol, start_date, end_date)
        return

    probe = _perf_probe.current()

    def request(code: str):
        # 线程池可能仍在处理上轮迟到的请求，排队时不能消耗本轮的交易预留。
        if _time_mod.monotonic() >= deadline:
            return None
        with _perf_probe.bind_calls(probe, ""):
            _perf_probe.incr("history_backfill_started")
            result = fetch(code, start_date, end_date)
            return result if _time_mod.monotonic() <= deadline else None

    pending = {}
    if stats is not None:
        stats["history_workers"] = _HISTORY_WORKERS
    try:
        while True:
            while len(pending) < _HISTORY_WORKERS:
                code = next(queue, None)
                if code is None:
                    break
                if allowed and not allowed(code, False):
                    yield code, None
                elif _time_mod.monotonic() >= deadline:
                    if stats is not None:
                        stats["history_window_exhausted"] = True
                    yield code, None
                else:
                    pending[_history_executor.submit(request, code)] = code
            if not pending:
                break
            done, _ = wait(
                pending,
                timeout=max(0.0, deadline - _time_mod.monotonic()),
                return_when=FIRST_COMPLETED,
            )
            if not done:
                if stats is not None:
                    stats["history_window_exhausted"] = True
                for code in [*pending.values(), *queue]:
                    yield code, None
                break
            for future in done:
                code = pending.pop(future)
                result = future.result()
                if result is None and stats is not None:
                    stats["history_window_exhausted"] = True
                yield code, result
    finally:
        for future in pending:
            future.cancel()


def _get_intraday_daily_bars_for_tick(
    service: "PaperTradingService",
    symbols: list[str],
    *,
    start_date: str,
    end_date: str,
    prev_trade_date: str | None = None,
    stats: dict[str, Any] | None = None,
    held_symbols: set[str] | frozenset[str] | None = None,
    can_start_provider_fetch: Callable[[str, bool], bool] | None = None,
    history_deadline: float | None = None,
) -> dict[str, pd.DataFrame]:
    """P1：在每轮备池入口统一采样已发布日历与各股规范行情版本，补齐缺票/缺尾/重开缺日与只读备源后返回本轮冻结视图。

    - 备池入口单次批量管道获取日历版本与整池后复权行情版本（稳定全 PG 热池与稳定只读备源热池下 Redis 往返数近似恒定）；
    - 行情版本变化的标的仅重读对应 PG 行，并核对其全部 7 个持久源字段与规范 `sina-v2` 一致后才登记新版本与已核验可见日期集合；
      旧日历下被休市隐藏而未核验的原始行在重开扩大可见范围时自动重读 PG 并补齐 7 字段核验；
    - 备池阶段优先持仓，并在每次发起可跳过的慢补取（含准备期二次收敛）前按既有负载守卫检查委托预留，
      非持仓预算不足时延后至下一充足轮（不缓存为空数据、不把慢 I/O 移回消费期）；
    - 返回 `_FrozenIntradayPool` 冻结视图，本轮逐票消费仅复制历史并追加当日快照，消费期零 Redis/PG/上游请求。
    """
    frames: dict[str, pd.DataFrame] = _intraday_bars_day_cache["frames"]
    raw_frames: dict[str, pd.DataFrame] = _intraday_bars_day_cache.setdefault(
        "raw_frames", {}
    )
    frame_bar_revs: dict[str, str | None] = _intraday_bars_day_cache.setdefault(
        "frame_bar_revs", {}
    )
    frame_verified_dates: dict[str, frozenset[str]] = (
        _intraday_bars_day_cache.setdefault("frame_verified_dates", {})
    )
    fallback_expires: dict[str, float] = _intraday_bars_day_cache.setdefault(
        "fallback_expires", {}
    )
    db_missing: set[str] = _intraday_bars_day_cache["db_missing"]
    provider_verified: set[str] = _intraday_bars_day_cache["provider_verified"]

    normalized = [str(s).strip().zfill(6) for s in symbols if str(s).strip()]
    normalized = [s for s in dict.fromkeys(normalized) if len(s) == 6 and s.isdigit()]
    if not normalized:
        return _FrozenIntradayPool({}, prepared_symbols=frozenset())

    held_set = frozenset(
        str(s).strip().zfill(6) for s in (held_symbols or ()) if str(s).strip()
    )

    window = (start_date, end_date)
    prev_window = _intraday_bars_day_cache.get("window")
    if prev_window is not None and prev_window != window:
        frames.clear()
        raw_frames.clear()
        frame_bar_revs.clear()
        frame_verified_dates.clear()
        fallback_expires.clear()
        db_missing.clear()
        provider_verified.clear()
        _intraday_bars_day_cache["cal_facts"] = None
    _intraday_bars_day_cache["window"] = window

    now_mono = _time_mod.monotonic()
    for sym in normalized:
        exp = fallback_expires.get(sym)
        if exp is not None and now_mono >= exp:
            frames.pop(sym, None)
            raw_frames.pop(sym, None)
            frame_bar_revs.pop(sym, None)
            frame_verified_dates.pop(sym, None)
            fallback_expires.pop(sym, None)
            db_missing.discard(sym)
            provider_verified.discard(sym)

    budget_deferred: set[str] = set()

    for _prep_pass in range(2):
        budget_deferred.clear()
        pool_rev_ctx = _get_intraday_pool_revisions(service, normalized)
        cal_facts: (
            tuple[str, list[str] | None, dict[str, str], frozenset[str]] | None
        ) = None
        bars_provider: Any = getattr(getattr(service, "provider", None), "bars", None)
        pool_bar_revs: dict[str, str] = {}

        if pool_rev_ctx is not None:
            bars_provider, cur_cal_rev, pool_bar_revs = pool_rev_ctx
            # 1. 先按单次批量管道返回的行情版本淘汰价量已变更（或此前 PG 滞后未盖章）的标的。
            for sym in normalized:
                live_bar_rev = pool_bar_revs.get(sym)
                if live_bar_rev is None:
                    continue
                if (sym in frames or sym in db_missing) and frame_bar_revs.get(
                    sym
                ) != live_bar_rev:
                    frames.pop(sym, None)
                    raw_frames.pop(sym, None)
                    frame_bar_revs.pop(sym, None)
                    frame_verified_dates.pop(sym, None)
                    fallback_expires.pop(sym, None)
                    db_missing.discard(sym)
                    provider_verified.discard(sym)

            cal_changed = _intraday_bars_day_cache.get("cal_rev") != cur_cal_rev
            need_cal_facts = cal_changed or any(
                s not in frames and s not in db_missing for s in normalized
            )
            if need_cal_facts:
                cal_facts = _resolve_intraday_calendar_facts(
                    bars_provider, cur_cal_rev, start_date, end_date
                )
                if cal_facts is not None:
                    eff_cal_rev, expected_dates, proven_prev_map, proven_open_dates = (
                        cal_facts
                    )
                    if _intraday_bars_day_cache.get("cal_rev") != eff_cal_rev:
                        _intraday_bars_day_cache["cal_rev"] = eff_cal_rev
                        db_missing.clear()
                        provider_verified.clear()
                        _prev_trade_date_cache.clear()
                        req_open = (
                            set(expected_dates)
                            if expected_dates is not None
                            else set(proven_open_dates)
                        )
                        for sym in list(frames.keys()):
                            raw_df = raw_frames.get(sym)
                            if (
                                raw_df is None
                                or raw_df.empty
                                or "date" not in raw_df.columns
                            ):
                                frames.pop(sym, None)
                                frame_bar_revs.pop(sym, None)
                                frame_verified_dates.pop(sym, None)
                                fallback_expires.pop(sym, None)
                                continue
                            raw_dates = set(raw_df["date"].astype(str).str.slice(0, 10))
                            if req_open and not req_open.issubset(raw_dates):
                                raw_frames.pop(sym, None)
                                frames.pop(sym, None)
                                frame_bar_revs.pop(sym, None)
                                frame_verified_dates.pop(sym, None)
                                fallback_expires.pop(sym, None)
                                continue
                            projected = bars_provider.project_intraday_history_frame(
                                sym,
                                raw_df,
                                start_date,
                                end_date,
                                expected_trade_dates=expected_dates,
                                proven_prev_map=proven_prev_map,
                            )
                            if projected.empty:
                                frames.pop(sym, None)
                                frame_verified_dates.pop(sym, None)
                                fallback_expires.pop(sym, None)
                            else:
                                proj_dates = (
                                    frozenset(
                                        projected["date"].astype(str).str.slice(0, 10)
                                    )
                                    if "date" in projected.columns
                                    else frozenset()
                                )
                                verified_dates = frame_verified_dates.get(sym)
                                if verified_dates is None or not proj_dates.issubset(
                                    verified_dates
                                ):
                                    # 交易日重开纳入了旧日历下未核验的原始行：淘汰并重读 PG 做全 7 字段核验。
                                    raw_frames.pop(sym, None)
                                    frames.pop(sym, None)
                                    frame_bar_revs.pop(sym, None)
                                    frame_verified_dates.pop(sym, None)
                                    fallback_expires.pop(sym, None)
                                else:
                                    frames[sym] = projected
                        for sym in list(fallback_expires.keys()):
                            if sym not in frames:
                                fallback_expires.pop(sym, None)

        missing = [s for s in normalized if s not in frames and s not in db_missing]
        if not missing:
            break

        expected_dates = cal_facts[1] if cal_facts is not None else None
        proven_prev_map = cal_facts[2] if cal_facts is not None else {}
        proven_open_dates = cal_facts[3] if cal_facts is not None else frozenset()
        req_open = (
            set(expected_dates)
            if expected_dates is not None
            else set(proven_open_dates)
        )
        expected_tail = _resolve_intraday_pool_expected_tail(
            end_date=end_date,
            prev_trade_date=prev_trade_date,
            expected_dates=expected_dates,
            proven_prev_map=proven_prev_map,
        )
        confirmed_holiday_window = expected_dates is not None and not expected_dates
        get_daily_bars_fn = getattr(bars_provider, "get_daily_bars", None)
        can_use_provider = callable(get_daily_bars_fn) and not confirmed_holiday_window
        raw_loader = getattr(
            bars_provider, "_get_daily_bars_partial_raw_with_bar_rev", None
        )
        matcher = getattr(bars_provider, "intraday_frame_matches_canonical_sina", None)

        fetched = _load_intraday_daily_bars_cache(
            service, missing, start_date=start_date, end_date=end_date
        )
        need_provider: list[str] = []
        stale_tail_symbols: set[str] = set()

        for s in missing:
            raw_df = fetched.get(s)
            if raw_df is None or raw_df.empty:
                if can_use_provider and s not in provider_verified:
                    need_provider.append(s)
                else:
                    db_missing.add(s)
                    if s in pool_bar_revs:
                        frame_bar_revs[s] = pool_bar_revs[s]
                continue

            raw_dates = (
                set(raw_df["date"].astype(str).str.slice(0, 10))
                if "date" in raw_df.columns
                else set()
            )
            raw_tail = max(raw_dates) if raw_dates else ""

            if bars_provider is not None and cal_facts is not None:
                raw_frames[s] = raw_df
                live_bar_rev = pool_bar_revs.get(s)
                has_canonical_redis = (
                    isinstance(live_bar_rev, str) and ":1:" in live_bar_rev
                )
                canon_df: pd.DataFrame | None = None
                canon_bar_rev: str | None = live_bar_rev
                if has_canonical_redis and callable(raw_loader):
                    try:
                        loaded_canon, loaded_rev = raw_loader(
                            s, start_date, end_date, "hfq"
                        )
                        if isinstance(loaded_canon, pd.DataFrame) and isinstance(
                            loaded_rev, str
                        ):
                            canon_df = loaded_canon
                            canon_bar_rev = loaded_rev
                    except (
                        AttributeError,
                        KeyError,
                        OSError,
                        RuntimeError,
                        TypeError,
                        ValueError,
                    ):
                        canon_df = None
                projected = bars_provider.project_intraday_history_frame(
                    s,
                    raw_df,
                    start_date,
                    end_date,
                    expected_trade_dates=expected_dates,
                    proven_prev_map=proven_prev_map,
                    preloaded_verified_df=canon_df,
                )
                if not projected.empty:
                    frames[s] = projected
                    proj_dates = (
                        frozenset(projected["date"].astype(str).str.slice(0, 10))
                        if "date" in projected.columns
                        else frozenset()
                    )
                    if has_canonical_redis and callable(matcher):
                        if canon_df is not None and matcher(
                            raw_df,
                            canon_df,
                            start_date,
                            end_date,
                            expected_trade_dates=expected_dates,
                            proven_prev_map=proven_prev_map,
                        ):
                            frame_bar_revs[s] = canon_bar_rev
                            frame_verified_dates[s] = proj_dates
                        else:
                            # PG 滞后于规范 sina-v2 时不盖新版本章，留待下轮恢复。
                            frame_bar_revs[s] = None
                            frame_verified_dates.pop(s, None)
                    else:
                        frame_bar_revs[s] = live_bar_rev
                        frame_verified_dates[s] = proj_dates
                else:
                    frame_verified_dates.pop(s, None)
            else:
                raw_frames[s] = raw_df
                frames[s] = raw_df
                frame_verified_dates[s] = frozenset(raw_dates)

            missing_proven_open = bool(req_open and not req_open.issubset(raw_dates))
            stale_tail = bool(expected_tail and raw_tail < expected_tail)
            if (
                can_use_provider
                and s not in provider_verified
                and (missing_proven_open or stale_tail or s not in frames)
            ):
                if stale_tail:
                    stale_tail_symbols.add(s)
                need_provider.append(s)
            elif s not in frames:
                db_missing.add(s)
                if s in pool_bar_revs:
                    frame_bar_revs[s] = pool_bar_revs[s]

        if not need_provider:
            break

        fetched_any = False
        for s, daily_res in _intraday_history_requests(
            need_provider,
            held_set,
            get_daily_bars_fn,
            start_date,
            end_date,
            can_start_provider_fetch,
            history_deadline,
            stats,
        ):
            if daily_res is None:
                # 未启动或超过准备窗口：不缓存为空、不用半截帧。迟到结果不能改本轮冻结视图。
                frames.pop(s, None)
                raw_frames.pop(s, None)
                frame_bar_revs.pop(s, None)
                frame_verified_dates.pop(s, None)
                fallback_expires.pop(s, None)
                db_missing.discard(s)
                provider_verified.discard(s)
                budget_deferred.add(s)
                continue
            if s in stale_tail_symbols and stats is not None:
                stats["stale_tail_refetch"] = stats.get("stale_tail_refetch", 0) + 1
            fetched_any = True
            provider_verified.add(s)
            live_bar_rev = pool_bar_revs.get(s)
            usable = (
                daily_res.available
                and isinstance(daily_res.data, pd.DataFrame)
                and not daily_res.data.empty
            )
            if stats is not None:
                key = (
                    "history_backfill_used"
                    if usable
                    else "history_backfill_unavailable"
                )
                stats[key] = stats.get(key, 0) + 1
            if usable:
                if _is_canonical_sina_daily_result(bars_provider, daily_res):
                    canon_raw = daily_res.data.copy()
                    canon_dates = (
                        set(canon_raw["date"].astype(str).str.slice(0, 10))
                        if "date" in canon_raw.columns
                        else set()
                    )
                    canon_tail = max(canon_dates) if canon_dates else ""
                    if bars_provider is not None and cal_facts is not None:
                        projected = bars_provider.project_intraday_history_frame(
                            s,
                            canon_raw,
                            start_date,
                            end_date,
                            expected_trade_dates=expected_dates,
                            proven_prev_map=proven_prev_map,
                            preloaded_verified_df=canon_raw,
                        )
                    else:
                        projected = canon_raw
                    raw_frames[s] = canon_raw
                    db_missing.discard(s)
                    if not projected.empty:
                        frames[s] = projected
                    else:
                        frames.pop(s, None)
                    # 仅通过原子读回 (canon, rev) 且全 7 字段核对一致才认领新版本，绝不事后贴标签。
                    stamped_rev: str | None = None
                    if callable(raw_loader) and callable(matcher):
                        try:
                            loaded_canon, loaded_rev = raw_loader(
                                s, start_date, end_date, "hfq"
                            )
                            if (
                                isinstance(loaded_canon, pd.DataFrame)
                                and isinstance(loaded_rev, str)
                                and matcher(
                                    canon_raw,
                                    loaded_canon,
                                    start_date,
                                    end_date,
                                    expected_trade_dates=expected_dates,
                                    proven_prev_map=proven_prev_map,
                                )
                            ):
                                stamped_rev = loaded_rev
                        except (
                            AttributeError,
                            KeyError,
                            OSError,
                            RuntimeError,
                            TypeError,
                            ValueError,
                        ):
                            stamped_rev = None
                    frame_bar_revs[s] = stamped_rev
                    if stamped_rev is not None and not projected.empty:
                        frame_verified_dates[s] = (
                            frozenset(projected["date"].astype(str).str.slice(0, 10))
                            if "date" in projected.columns
                            else frozenset()
                        )
                    else:
                        frame_verified_dates.pop(s, None)
                    still_incomplete = bool(
                        req_open and not req_open.issubset(canon_dates)
                    ) or bool(expected_tail and canon_tail < expected_tail)
                    if still_incomplete:
                        fallback_expires[s] = (
                            _time_mod.monotonic()
                            + _resolve_fallback_mem_ttl(bars_provider, daily_res)
                        )
                    else:
                        fallback_expires.pop(s, None)
                else:
                    # 只读备源（GM / StockDB 等）：保留在进程内短 TTL 内存，绝不写 PG/Redis。
                    raw_frames.pop(s, None)
                    frame_verified_dates.pop(s, None)
                    frames[s] = daily_res.data.copy()
                    db_missing.discard(s)
                    if live_bar_rev is not None:
                        frame_bar_revs[s] = live_bar_rev
                    else:
                        frame_bar_revs.pop(s, None)
                    fallback_expires[s] = (
                        _time_mod.monotonic()
                        + _resolve_fallback_mem_ttl(bars_provider, daily_res)
                    )
            else:
                if s in frames:
                    fallback_expires[s] = _time_mod.monotonic() + 60.0
                else:
                    frames.pop(s, None)
                    raw_frames.pop(s, None)
                    frame_verified_dates.pop(s, None)
                    db_missing.add(s)
                    if live_bar_rev is not None:
                        frame_bar_revs[s] = live_bar_rev
                    else:
                        frame_bar_revs.pop(s, None)
                    fallback_expires[s] = _time_mod.monotonic() + 60.0

        # 备池准备期间若共享日历版本发生真实变更，在交付本轮消费前统一按最终日历收敛一次。
        if (
            _prep_pass == 0
            and fetched_any
            and cal_facts is not None
            and bars_provider is not None
        ):
            post_rev_ctx = _get_intraday_pool_revisions(service, [])
            if post_rev_ctx is not None and post_rev_ctx[1] != cal_facts[0]:
                continue
        break

    if stats is not None:
        stats["history_deferred"] = len(budget_deferred)
    return _FrozenIntradayPool(
        {s: frames[s] for s in normalized if s in frames and s not in budget_deferred},
        prepared_symbols=frozenset(s for s in normalized if s not in budget_deferred),
        deferred_symbols=frozenset(budget_deferred),
    )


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
    _patch_in_progress_bar_volume(df, snapshot)
    return df


def _patch_in_progress_bar_volume(df: Any, snapshot: Any) -> None:
    """用实时快照的当日累计量回填进行中最后一根 bar 的 volume/amount。

    分钟线按 bar 起始时间打标（14:35 那根覆盖 14:35~14:40），最后一根始终是进行中
    bar，它的量在整个 bucket 内持续增长（实测同一根 bar 内 65 秒再增 94000 股）。
    分钟线 bucket 缓存命中时拿到的是 bucket 首次拉取的帧，量最多落后 5 分钟，会让
    `vwap` / `tail_volume_ratio` 用到过期累计量（review 规则第十一条：静默语义漂移）。

    回填口径：进行中 bar 量 = 快照当日累计量 − 已完成 bar 量之和。GM 分钟线与新浪
    快照实测同为「股 / 元」，且两者累计量已实测同量级（600227：快照 53364710 股 /
    184980801 元，分钟线 53306910 股 / 184780763 元）。快照累计量小于已完成 bar 之和
    （口径不同或快照不完整）时不动，保持缓存原值。
    """
    if snapshot.volume is None or "volume" not in df.columns:
        return
    try:
        completed_volume = float(df["volume"].iloc[:-1].fillna(0.0).sum())
        total_volume = float(snapshot.volume)
        if total_volume < completed_volume:
            return
        df.at[df.index[-1], "volume"] = total_volume - completed_volume
        if snapshot.amount is not None and "amount" in df.columns:
            completed_amount = float(df["amount"].iloc[:-1].fillna(0.0).sum())
            total_amount = float(snapshot.amount)
            if total_amount >= completed_amount:
                df.at[df.index[-1], "amount"] = total_amount - completed_amount
    except Exception:
        logger.debug("进行中 bar 量回填失败", exc_info=True)


def _queue_intraday_decision_snapshot(
    *,
    state: _IntradayTickState,
    session_id: int,
    symbol: str,
    decision_time: datetime,
    hunt_results: list[Any],
    aggregated: Any,
    extra_patch: dict[str, Any] | None = None,
) -> None:
    """P2：决策快照先入队，差异去重后由 `_flush_intraday_decision_snapshots`
    批量落库，替代逐标的 SELECT+upsert。

    去重口径：仅对非 actionable 结论（hold / block_new_entry）做内容指纹去重；
    actionable 结论（open / add / reduce / exit）每分钟都落库，保证按
    ``decision_time`` 精确链接到对应决策行（同日多笔交易场景）。
    """
    hunt_signals = [
        {
            "strategy_code": r.strategy_code,
            "status": r.status.value,
            "score": r.score,
            "reason": r.reason,
            "detail": r.detail or {},
        }
        for r in hunt_results
    ]
    avoid_hits = [
        {
            "strategy_code": r.strategy_code,
            "status": r.status.value,
            "score": r.score,
            "reason": r.reason,
            "detail": r.detail or {},
        }
        for r in aggregated.avoid_hits
    ]
    payload = {
        "context_type": "paper_trading",
        "context_id": session_id,
        "symbol": symbol,
        "decision_time": decision_time,
        "hunt_signals": hunt_signals,
        "avoid_hits": avoid_hits,
        "final_action": aggregated.verdict.value,
        "final_score": aggregated.hunt_score,
        "reason_summary": aggregated.reason_summary,
        "extra": {
            **(aggregated.detail or {}),
            "dragon_tiger_runtime": dict(state.dragon_tiger_runtime),
            **generation_patch(state.session),
            **(extra_patch or {}),
        },
    }
    actionable = aggregated.verdict in (
        ActionVerdict.OPEN,
        ActionVerdict.ADD,
        ActionVerdict.REDUCE,
        ActionVerdict.EXIT,
    )
    fp_key = (session_id, symbol)
    if actionable:
        # actionable 行不去重；清指纹保证其后首个非 actionable 行也能落库
        _decision_write_fingerprints.pop(fp_key, None)
        state.pending_decision_rows.append(payload)
        return
    try:
        fingerprint = hash(
            json.dumps(
                {k: v for k, v in payload.items() if k != "decision_time"},
                sort_keys=True,
                default=str,
            )
        )
    except (TypeError, ValueError):
        fingerprint = None
    if (
        fingerprint is not None
        and _decision_write_fingerprints.get(fp_key) == fingerprint
    ):
        # 本分钟没有新行，保留同轮实际输入，不能用预取命中或上轮行情代替。
        tick = payload["extra"].get("tick_data_quality") or {}
        state.deduped_tick_available[symbol] = tick.get("available")
        return
    if fingerprint is not None:
        _decision_write_fingerprints[fp_key] = fingerprint
    state.pending_decision_rows.append(payload)


def _flush_intraday_decision_snapshots(state: _IntradayTickState) -> None:
    """P2：批量落库本 tick 入队的决策快照。

    Postgres/TimescaleDB 走单条 `INSERT ... ON CONFLICT DO UPDATE`；其他方言
    （如测试环境 SQLite）回退逐行 ORM upsert，语义与旧实现一致。
    批量失败时逐条回退写入；仍失败记 error 并标记 flush_failed，禁止把
    pending 队列清空伪装成健康。
    """
    rows = state.pending_decision_rows
    if not rows:
        return
    service = state.service

    def _upsert_one(row: dict[str, Any]) -> None:
        snap = (
            service.db.query(DecisionSnapshot)
            .filter(
                DecisionSnapshot.context_type == row["context_type"],
                DecisionSnapshot.context_id == row["context_id"],
                DecisionSnapshot.symbol == row["symbol"],
                DecisionSnapshot.decision_time == row["decision_time"],
            )
            .first()
        )
        if snap is None:
            snap = DecisionSnapshot(
                context_type=row["context_type"],
                context_id=row["context_id"],
                symbol=row["symbol"],
                decision_time=row["decision_time"],
            )
            service.db.add(snap)
        snap.hunt_signals = row["hunt_signals"]
        snap.avoid_hits = row["avoid_hits"]
        snap.final_action = row["final_action"]
        snap.final_score = row["final_score"]
        snap.reason_summary = row["reason_summary"]
        snap.extra = row["extra"]

    try:
        if service.db.get_bind().dialect.name == "postgresql":
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            stmt = pg_insert(DecisionSnapshot).values(rows)
            stmt = stmt.on_conflict_do_update(
                index_elements=[
                    "context_type",
                    "context_id",
                    "symbol",
                    "decision_time",
                ],
                set_={
                    "hunt_signals": stmt.excluded.hunt_signals,
                    "avoid_hits": stmt.excluded.avoid_hits,
                    "final_action": stmt.excluded.final_action,
                    "final_score": stmt.excluded.final_score,
                    "reason_summary": stmt.excluded.reason_summary,
                    "extra": stmt.excluded.extra,
                },
            )
            service.db.execute(stmt)
        else:
            for row in rows:
                _upsert_one(row)
        service.db.commit()
        state.decision_rows_written = len(rows)
    except Exception:
        service.db.rollback()
        logger.error(
            "盘中决策快照批量落库失败，改为逐条回退 | rows=%d", len(rows), exc_info=True
        )
        written = 0
        failed = 0
        for row in rows:
            try:
                _upsert_one(row)
                service.db.commit()
                written += 1
            except Exception:
                service.db.rollback()
                failed += 1
                _decision_write_fingerprints.pop(
                    (row["context_id"], row["symbol"]), None
                )
                logger.error(
                    "盘中决策快照单条写入失败 | symbol=%s decision_time=%s",
                    row.get("symbol"),
                    row.get("decision_time"),
                    exc_info=True,
                )
        state.decision_rows_written = written
        if failed:
            state.decision_snapshot_flush_failed = True
    finally:
        state.pending_decision_rows = []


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


def _is_strategy_open_dispatch_allowed(
    *,
    service: "PaperTradingService",
    trigger_code: str,
    now_cst: datetime,
    in_group_entry_window: bool,
) -> bool:
    """判定某条 OPEN/ADD 信号是否可以在当前 tick 下单。

    规则（Phase B-12）：
    - trigger_code 为空（aggregator 未产出 top_hunt_code） → 回退到 group 级 entry_time_window；
    - trigger 策略 meta.intraday_windows 为空 → 遵循 group 级 entry_time_window（与旧行为完全一致）；
    - trigger 策略 meta.intraday_windows 非空 → 仅当 now_cst 落在任一窗口内才允许，
      group 级 entry_time_window 在此路径下不再约束本策略（策略窗口是"专属覆盖"）。

    这样既不破坏其它 10+ 条盘中策略的行为，又能让 tail_execution_continuation 在
    group.entry_time_window=09:35-14:50（激进组默认）这类早于 14:50 结束的配置下仍能触发。
    """
    meta = service.registry.get_meta(trigger_code) if trigger_code else None
    if meta is None or not meta.intraday_windows:
        return in_group_entry_window
    current = now_cst.timetz().replace(tzinfo=None)
    for raw_start, raw_end in meta.intraday_windows:
        try:
            start = _parse_hhmm(raw_start)
            end = _parse_hhmm(raw_end)
        except Exception:
            continue
        if start <= current <= end:
            return True
    return False


def _apply_loss_budget(
    service: "PaperTradingService", session: "PaperTradingSession", session_id: int
) -> None:
    if session.max_loss_budget <= 0 or session.baseline_equity <= 0:
        return
    bridge_equity_snap = service.bridge.get_account_snapshot()
    if bridge_equity_snap is None:
        return
    from app.services.paper_trading_sweep import read_account_net_withdrawn

    current_equity = float(
        bridge_equity_snap.get(
            "total_equity",
            bridge_equity_snap.get("total_assets", session.baseline_equity),
        )
    )
    net_withdrawn = read_account_net_withdrawn(service.db)
    adjusted_equity = current_equity + net_withdrawn
    loss = session.baseline_equity - adjusted_equity
    if loss < session.max_loss_budget:
        return
    session.status = "paused"
    manifest = dict(session.input_manifest or {})
    manifest["auto_paused_reason"] = (
        f"止损触发: 亏损 {loss:.2f} >= 阈值 {session.max_loss_budget:.2f}"
        f"（基准 {session.baseline_equity:.2f}, 当前 {current_equity:.2f}, 净外提 {net_withdrawn:.2f}）"
    )
    session.input_manifest = manifest
    service.db.commit()
    service.db.refresh(session)
    raise ValueError(
        f"会话 {session_id} 盘中自动暂停：{manifest['auto_paused_reason']}"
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

    blocking_trade = service.reconciler.find_same_day_blocking_sell_trade(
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
        cal_result = service.provider.bars.get_trade_calendar(cal_start, cal_end)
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
