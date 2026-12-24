"""模拟交易每日 / 盘中执行 sub-service。

负责：
- `execute_daily`：T9 单日执行入口（带 `_get_execution_guard` 防重入），分步执行
  `_step_*` helper：止损检查 / 候选 / 市场级数据预加载 / 信号评估 /
  时间止损 / 卖出 / 买入 / 收尾。
- `execute_intraday`：盘中入口（带 intraday guard + 单 active 会话保护，
  内部 delegate 到 `paper_trading_intraday.execute_intraday(service, ...)`）。
- `predownload_minute_bars_for_session`：为指定会话预下载当日候选池分钟线。
- `detect_time_stop_exits`：基于 FIFO 仓位回放的 time_stop 检测（intraday 也用）。
- `_from_gm_symbol`：GM 代码 → 6 位代码工具。

跨域调用：
- 几乎全域：lifecycle / candidates / reconciler / orders / snapshot 都在 daily
  循环里被串起来，daily service 仅作为 orchestrator。
"""

from __future__ import annotations

import logging
import math
from datetime import date as date_type, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from app.db.models import (
    DecisionSnapshot,
    PaperDailySnapshot,
    PaperPosition,
    PaperTrade,
    PaperTradingSession,
)
from app.domain.strategies.base import StrategyStatus
from app.domain.strategies.signal_aggregator import ActionVerdict
from app.domain.trading_constants import _LOT_SIZE
from app.services import daily_perf_probe as perf
from app.services.decision_snapshot_helper import trade_datetime_cst
from app.services.paper_trading_base import (
    SERVICE_LAYER_L2_WORKFLOW,
    BasePaperSubService,
)
from app.services.paper_trading_candidates import build_selection_filter_hash
from app.services.paper_trading_entry_dispatch import (
    DispatchContext,
    DispatchCounters,
    EntryDecision,
    EntrySlotGate,
    close_add_signals_for_time_stop,
    execute_entry_dispatch,
    finalize_pending_dispatches,
    record_entry_slot_counters,
    snapshot_entry_slot_state,
)
from app.services.paper_trading_generation import (
    ensure_session_config_generation,
    generation_patch,
)
from app.services.paper_trading_observability import refresh_session_observability
from app.services.paper_trading_helpers import (
    DISPATCH_OUTCOME_COOLDOWN,
    DISPATCH_OUTCOME_NO_SELLABLE_QTY,
    DISPATCH_OUTCOME_PENDING_DISPATCH,
    DISPATCH_OUTCOME_POSITION_SYNC_FAILED,
    DISPATCH_OUTCOME_TIME_STOP_EXIT,
    DISPATCH_OUTCOME_WINDOW_BLOCKED,
    _counts_as_effective_order,
    _get_execution_guard,
    analyze_sellable_quantity_from_trade_log,
    attach_pending_entry_fields,
    broker_position_sell_inputs,
    build_dispatch_payload,
    build_entry_thesis,
    build_mutex_group_mapping,
    classify_exit_order_outcome,
    close_exit_dispatch,
    count_holding_trading_days,
    inspect_trade_calendar_result,
    persist_time_stop_exit_detail,
    record_signal_audit_counters,
)
from app.services.paper_trading_order_gate import get_order_execution_gate
from app.services.strategy_runtime import (
    evaluate_symbol_strategies,
    resolve_strategy_data_requirements,
    resolve_symbol_sector_data,
)

logger = logging.getLogger(__name__)


def _daily_strategy_frame(
    bars: pd.DataFrame | None, target: str, previous_dates: dict[str, str]
) -> tuple[pd.DataFrame | None, dict[str, Any]]:
    """只交付截至目标日且日期可证连续的价柱；缺价不影响事件等独立输入。"""
    audit = {
        "target_date": target,
        "source_last_date": None,
        "used_date": None,
        "expected_prev_date": previous_dates.get(target),
        "used_prev_date": None,
        "open": None,
        "close": None,
        "prev_close": None,
        "turnover_rate": None,
        "status": "no_bars",
    }
    if bars is None or bars.empty:
        return None, audit
    # 预载的日期已统一为 ISO；无日期的 RangeIndex、内部日期键与原日期矛盾，均不能证明行情属于当天。
    date_columns = [bars[k].tolist() for k in ("date", "__bt_date_key") if k in bars]

    def day_at(i: int) -> str | None:
        if not date_columns:
            return None
        day = str(date_columns[0][i])[:10]
        if len(day) != 10 or any(str(col[i])[:10] != day for col in date_columns[1:]):
            return None
        try:
            return date_type.fromisoformat(day).isoformat()
        except ValueError:
            return None

    last_day = day_at(-1)
    audit["source_last_date"] = last_day
    if last_day != target:
        audit["status"] = (
            "target_absent" if last_day and last_day < target else "date_unverified"
        )
        return None, audit

    def number(value: Any) -> float | None:
        try:
            n = float(value)
        except (TypeError, ValueError):
            return None
        return n if math.isfinite(n) else None

    last = bars.iloc[-1]
    prices = {k: number(last.get(k)) for k in ("open", "high", "low", "close")}
    if any(x is None or x <= 0 for x in prices.values()):
        audit["status"] = "incomplete_ohlc"
        return None, audit
    start = len(bars) - 1
    day = target
    while start > 0:
        prev = day_at(start - 1)
        if prev is None or prev >= day or previous_dates.get(day) != prev:
            break
        start -= 1
        day = prev
    used = bars.iloc[start:] if start else bars
    prev_close = number(used.iloc[-2].get("close")) if len(used) >= 2 else None
    if len(used) >= 2 and (prev_close is None or prev_close <= 0):
        used, prev_close = used.iloc[-1:], None
    turn = number(last.get("turnover_rate"))
    audit.update(
        status="current",
        used_date=last_day,
        used_prev_date=day_at(-2) if len(used) >= 2 else None,
        open=prices["open"],
        close=prices["close"],
        prev_close=prev_close,
        turnover_rate=turn if turn is not None and turn >= 0 else None,
    )
    return used, audit


class DailyRunService(BasePaperSubService):
    """每日 / 盘中执行 sub-service。

    Phase B-16 layering（差距报告 3.4）：L2 workflow orchestrator。可调所有
    L0 + L1 sub-service（``lifecycle`` / ``candidates`` / ``reconciler`` /
    ``orders`` / ``snapshot``）；不调 L3 只读层（``comparison`` 是用户查询入口）
    也不调 ``attribution``（归因由 ``orders`` 在落库时触发，daily 流程无需直接感知）。
    """

    SERVICE_LAYER = SERVICE_LAYER_L2_WORKFLOW
    ALLOWED_CROSS_CALLS = frozenset(
        {"lifecycle", "candidates", "reconciler", "orders", "snapshot"}
    )

    # ---- 公共入口 -----------------------------------------------------------

    def execute_daily(self, session_id: int, trade_date: str) -> dict[str, Any]:
        guard = _get_execution_guard("daily", session_id)
        if not guard.try_enter():
            return {
                "trades_count": 0,
                "skipped": True,
                "reason": "该会话已有每日执行任务进行中",
            }
        try:
            return self._execute_daily_impl(session_id, trade_date)
        finally:
            guard.leave()

    def execute_intraday(
        self,
        session_id: int,
        now_cst: datetime | None = None,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        from app.services.paper_trading_intraday import execute_intraday

        guard = _get_execution_guard("intraday", session_id)
        if not guard.try_enter():
            return {
                "trades_count": 0,
                "open_count": 0,
                "exit_count": 0,
                "skipped": True,
                "reason": "该会话已有盘中执行任务进行中",
            }
        try:
            current_session = self._service.lifecycle.get_session(session_id)
            another_active = (
                self.db.query(PaperTradingSession)
                .filter(
                    PaperTradingSession.status == "active",
                    PaperTradingSession.group_id == current_session.group_id,
                    PaperTradingSession.id != session_id,
                )
                .first()
            )
            if another_active is not None:
                raise ValueError(
                    f"当前策略组 {current_session.group_id} 已有另一 active 会话 {another_active.id}，盘中执行每个策略组仅允许单 active 会话"
                )
            return execute_intraday(
                self._service, session_id, now_cst=now_cst, force=force
            )
        finally:
            guard.leave()

    def predownload_minute_bars_for_session(
        self, session_id: int, trade_date: str
    ) -> None:
        """为指定会话预下载当日候选池分钟线。"""
        with perf.activate(
            "daily_predownload", session_id=session_id, trade_date=trade_date
        ) as probe:
            with perf.step("predownload_resolve_candidates"):
                session = self._service.lifecycle.get_session(session_id)
                group = self._service.candidates.materialize_frozen_group(
                    session.group_id,
                    session.group_snapshot,
                    session.action_policy_snapshot,
                )
                _, execution_candidates, _, _, _, _, _, _, _ = (
                    self._service.candidates.get_execution_candidates(
                        session.group_id,
                        group.selection_filters,
                        trade_date=trade_date,
                        prefer_snapshot=True,
                        snapshot_fallback_trade_days=0,
                        universe_scope=group.universe_scope,
                    )
                )
            if not execution_candidates:
                return
            perf.incr("predownload_symbols", len(execution_candidates))
            with perf.step("predownload_minute_bars"):
                self._service._get_baostock_provider().predownload_minute_bars(
                    execution_candidates,
                    trade_date,
                    freq="5",
                )
            # StockDB 分钟 shadow 不在会话预下载链路自动采样；仅手动 skill/API 触发。
            if probe is not None:
                self._record_daily_perf(session_id, "daily_perf_predownload", probe)

    def _persist_time_stop_calendar(
        self,
        session: PaperTradingSession,
        calendar: dict[str, Any],
        *,
        source: str,
    ) -> None:
        """把 time-stop 交易日历可用性写入 session.input_manifest（fail-closed 审计）。"""
        try:
            manifest = dict(session.input_manifest or {})
            skip_reason = str(calendar.get("skip_reason") or "")
            payload = {
                "time_stop_calendar_status": calendar.get("status"),
                "time_stop_calendar_source": calendar.get("source") or source,
                "time_stop_calendar_coverage_complete": bool(
                    calendar.get("coverage_complete")
                ),
                "time_stop_skipped_calendar_unavailable": skip_reason
                in {"calendar_unavailable", "coverage_incomplete"}
                or bool(calendar.get("skipped")),
            }
            manifest.update(payload)
            session.input_manifest = manifest
            self.db.commit()
        except Exception:
            self.db.rollback()
            logger.debug("time_stop calendar 审计写入失败", exc_info=True)

    def _record_daily_perf(
        self, session_id: int, manifest_key: str, probe: Any
    ) -> None:
        """把耗时埋点写入 ``session.input_manifest``，并输出一行汇总日志。

        观测设施：任何异常都只降级为 debug 日志，不影响日级执行结果。
        """
        try:
            payload = probe.to_dict()
            logger.info("%s", probe.summary_line())
            session = (
                self.db.query(PaperTradingSession)
                .filter(PaperTradingSession.id == session_id)
                .first()
            )
            if session is None:
                return
            manifest = dict(session.input_manifest or {})
            manifest[manifest_key] = payload
            session.input_manifest = manifest
            self.db.commit()
        except Exception:
            self.db.rollback()
            logger.debug(
                "daily_perf 埋点写入失败 | session_id=%s key=%s",
                session_id,
                manifest_key,
                exc_info=True,
            )

    # ---- 主执行循环 ---------------------------------------------------------

    def _execute_daily_impl(self, session_id: int, trade_date: str) -> dict[str, Any]:
        """执行单日模拟交易（外层只负责激活耗时埋点）。"""
        with perf.activate(
            "daily", session_id=session_id, trade_date=trade_date
        ) as probe:
            result = self._execute_daily_steps(session_id, trade_date)
            if probe is not None and probe.has_data():
                self._record_daily_perf(session_id, "daily_perf", probe)
            return result

    def _execute_daily_steps(self, session_id: int, trade_date: str) -> dict[str, Any]:
        """执行单日模拟交易。

        流程：
        1. 粗筛候选池
        2. 构建 FactorContext → 策略 evaluate → 聚合信号
        3. 保存 DecisionSnapshot
        4. EXIT 信号 → bridge 卖出
        5. OPEN 信号 → bridge 买入
        6. 同步 bridge 账户状态
        7. 保存 PaperDailySnapshot
        """
        existing_result = self._step_check_existing_daily_snapshot(
            session_id, trade_date
        )
        if existing_result is not None:
            return existing_result

        session = self._service.lifecycle.get_session(session_id)
        if session.status != "active":
            raise ValueError(f"会话 {session_id} 当前状态为 {session.status}，无法执行")
        ensure_session_config_generation(session)

        max_loss_result = self._step_check_max_loss_budget(session)
        if max_loss_result is not None:
            return max_loss_result

        with perf.step("materialize_group_and_strategies"):
            group = self._service.candidates.materialize_frozen_group(
                session.group_id,
                session.group_snapshot,
                session.action_policy_snapshot,
            )
            members = self._service.candidates.materialize_frozen_members(
                session.group_id,
                (session.group_snapshot or {}).get("members", []),
            )

            strategies, weights, params_overrides = self._step_load_strategies(
                members, group_id=session.group_id
            )
            mutex_groups = build_mutex_group_mapping(members)

        # 先同步 bridge 真相源，再加载本地投影用于后续计算。
        # 查询失败不得当成空仓；这里只刷新投影，卖出以评估后的 strict 结果为准。
        with perf.step("sync_positions_pre"):
            self._service.reconciler.sync_positions_strict(session_id)

        # 1. 候选池（粗筛 + Phase A 执行预筛）
        with perf.step("load_runtime_candidates"):
            runtime_ctx = self._step_load_runtime_candidates(
                session=session,
                group=group,
                trade_date=trade_date,
            )
            local_positions = runtime_ctx["local_positions"]
            execution_candidates = runtime_ctx["execution_candidates"]

            # 提前 commit 候选清单的变更，避免 _step_preload_market_data 耗时较长
            # （1688 个标的）期间持有 paper_trading_sessions 行锁阻塞并发访问
            self.db.commit()
        perf.incr("execution_candidates", len(execution_candidates))
        perf.incr("local_positions", len(local_positions))

        # 2-3. 预加载市场级 + 个股级数据，并评估全部 symbol
        with perf.step("preload_market_data"):
            market_ctx = self._step_preload_market_data(
                session=session,
                group=group,
                strategies=strategies,
                trade_date=trade_date,
                execution_candidates=execution_candidates,
                local_positions=local_positions,
            )

        with perf.step("evaluate_symbols"):
            signals = self._step_evaluate_symbols(
                session=session,
                group=group,
                trade_date=trade_date,
                strategies=strategies,
                params_overrides=params_overrides,
                weights=weights,
                mutex_groups=mutex_groups,
                local_positions=local_positions,
                market_ctx=market_ctx,
            )

            self.db.commit()

        # 卖出前再次读取 broker 当前可用量；日级评估耗时较长，不能复用开始时的快照。
        with perf.step("sync_positions_post_evaluate"):
            broker_query_ok, synced_positions = (
                self._service.reconciler.sync_positions_strict(session_id)
            )
            bridge_positions_by_symbol = (
                {
                    str(item.get("symbol") or ""): item
                    for item in synced_positions
                    if item.get("symbol")
                }
                if broker_query_ok
                else {}
            )
            local_positions = self._service.reconciler.load_local_positions(session_id)

        # 3.5 time_stop_days 超时止损
        with perf.step("apply_time_stop"):
            time_stop_holding_days = self._step_apply_time_stop(
                session=session,
                group=group,
                trade_date=trade_date,
                local_positions=local_positions,
                exit_signals=signals["exit_signals"],
            )
            time_stop_add_blocked = 0
            if time_stop_holding_days:
                signals["add_signals"], time_stop_add_blocked = (
                    close_add_signals_for_time_stop(
                        self._service,
                        session,
                        trade_date,
                        signals["add_signals"],
                        set(time_stop_holding_days),
                    )
                )
            signals["time_stop_add_blocked"] = time_stop_add_blocked

        # 4-5. 下单段：与账户级 profit sweep 结算互斥（见 paper_trading_order_gate）。
        # 卖出与买入必须同处一个临界区：买入循环开始时只读一次 capital_hold，且不能
        # 让结算卡在"卖单已成交、买单未下"的瞬间把待花现金当成自由现金锁走。
        from app.services.paper_trading_sweep import resolve_account_id

        gate = get_order_execution_gate(resolve_account_id())
        with gate.hold_for_orders(f"daily:session={session.id}") as gate_waited:
            perf.incr("order_gate_wait_ms", int(gate_waited * 1000))

            # 4. 执行卖出（exit + reduce）
            with perf.step("execute_exits_and_reduces"):
                exit_count = self._step_execute_exits_and_reduces(
                    session=session,
                    group=group,
                    trade_date=trade_date,
                    local_positions=local_positions,
                    bridge_positions_by_symbol=bridge_positions_by_symbol,
                    broker_query_ok=bool(broker_query_ok),
                    exit_signals=signals["exit_signals"],
                    reduce_signals=signals["reduce_signals"],
                    time_stop_holding_days=time_stop_holding_days,
                )

            # 5. 执行买入/加仓
            with perf.step("execute_opens_and_adds"):
                open_count = self._step_execute_opens_and_adds(
                    session=session,
                    group=group,
                    trade_date=trade_date,
                    local_positions=local_positions,
                    open_signals=signals["open_signals"],
                    add_signals=signals["add_signals"],
                    time_stop_add_blocked=int(
                        signals.get("time_stop_add_blocked") or 0
                    ),
                )

        # 6-7. 收尾：同步 bridge / 对账 / 写日快照 / 更新 last_daily_executed_at
        with perf.step("finalize"):
            snapshot_data = self._step_finalize(
                session,
                session_id,
                trade_date,
                max_positions=int(getattr(group, "max_positions", 0) or 0),
            )

        return {
            "trades_count": exit_count + open_count,
            "open_count": open_count,
            "exit_count": exit_count,
            "snapshot": snapshot_data,
        }

    # ---- 子步骤 -------------------------------------------------------------

    def _step_check_existing_daily_snapshot(
        self, session_id: int, trade_date: str
    ) -> dict[str, Any] | None:
        existing_snapshot = (
            self.db.query(PaperDailySnapshot)
            .filter(
                PaperDailySnapshot.session_id == session_id,
                PaperDailySnapshot.trade_date == trade_date,
            )
            .first()
        )
        if existing_snapshot is None:
            return None
        return {
            "trades_count": 0,
            "open_count": 0,
            "exit_count": 0,
            "already_executed": True,
            "snapshot": {
                "trade_date": existing_snapshot.trade_date,
                "portfolio_value": existing_snapshot.portfolio_value,
                "cash": existing_snapshot.cash,
                "daily_return": existing_snapshot.daily_return,
            },
        }

    def _step_check_max_loss_budget(
        self, session: PaperTradingSession
    ) -> dict[str, Any] | None:
        if session.max_loss_budget <= 0 or session.baseline_equity <= 0:
            return None
        bridge_equity_snap = self._service.bridge.get_account_snapshot()
        if bridge_equity_snap is None:
            return None
        from app.services.paper_trading_sweep import read_account_net_withdrawn

        current_equity = float(
            bridge_equity_snap.get(
                "total_equity",
                bridge_equity_snap.get("total_assets", session.baseline_equity),
            )
        )
        net_withdrawn = read_account_net_withdrawn(self.db)
        adjusted_equity = current_equity + net_withdrawn
        loss = session.baseline_equity - adjusted_equity
        if loss < session.max_loss_budget:
            return None
        session.status = "paused"
        manifest = dict(session.input_manifest or {})
        manifest["auto_paused_reason"] = (
            f"止损触发: 亏损 {loss:.2f} >= 阈值 {session.max_loss_budget:.2f}"
            f"（基准 {session.baseline_equity:.2f}, 当前 {current_equity:.2f}, 净外提 {net_withdrawn:.2f}）"
        )
        session.input_manifest = manifest
        self.db.commit()
        self.db.refresh(session)
        logger.warning(
            "paper session %d auto-paused: loss=%.2f >= budget=%.2f",
            session.id,
            loss,
            session.max_loss_budget,
        )
        return {
            "trades_count": 0,
            "open_count": 0,
            "exit_count": 0,
            "auto_paused": True,
            "reason": manifest["auto_paused_reason"],
        }

    def _step_load_strategies(
        self, members: list[Any], *, group_id: int
    ) -> tuple[dict[str, Any], dict[str, float], dict[str, dict[str, Any]]]:
        strategies: dict[str, Any] = {}
        registry = self._service.registry
        # Phase B-12：execute_in_daily_flow=False 的策略（当前仅 tail_execution_continuation）
        # 被排除在 daily 流程之外，避免 intraday 已触发后 daily 再触发同一策略导致重复下单。
        # 这些策略只在 intraday tick 的专属时间窗内评估。
        skipped_intraday_only: list[str] = []
        for member in members:
            instance = registry.get_instance(member.strategy_code)
            meta = registry.get_meta(member.strategy_code)
            if (
                instance is not None
                and meta is not None
                and meta.status == StrategyStatus.ENABLED
            ):
                if not getattr(meta, "execute_in_daily_flow", True):
                    skipped_intraday_only.append(member.strategy_code)
                    continue
                strategies[member.strategy_code] = instance
        if skipped_intraday_only:
            logger.info(
                "paper daily skip intraday-only strategies: group=%s codes=%s",
                group_id,
                skipped_intraday_only,
            )
        if not strategies:
            raise RuntimeError(f"策略组 {group_id} 当前没有可执行的正式模拟盘策略")

        weights = {m.strategy_code: m.weight for m in members}
        params_overrides = {m.strategy_code: (m.params_override or {}) for m in members}
        return strategies, weights, params_overrides

    def _step_load_runtime_candidates(
        self,
        *,
        session: PaperTradingSession,
        group: Any,
        trade_date: str,
    ) -> dict[str, Any]:
        candidates_svc = self._service.candidates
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
        ) = candidates_svc.get_execution_candidates(
            session.group_id,
            group.selection_filters,
            trade_date=trade_date,
            prefer_snapshot=True,
            snapshot_fallback_trade_days=0,
            universe_scope=group.universe_scope,
        )

        # 2. 加载已同步的本地持仓投影
        local_positions = self._service.reconciler.load_local_positions(session.id)
        candidates_svc.update_runtime_candidate_manifest(
            session,
            base_candidate_symbols=base_candidates,
            execution_candidate_symbols=execution_candidates,
            position_symbols=list(local_positions.keys()),
            execution_prefilter_status=execution_prefilter_status,
            selection_filter_status=selection_filter_status,
            market_cap_coverage_summary=market_cap_coverage_summary,
            selection_filter_notes=selection_filter_notes,
            field_contracts=field_contracts,
            candidate_trade_date=trade_date,
            used_snapshot_trade_date=used_snapshot_trade_date,
            stale_snapshot=stale_snapshot,
        )
        if not used_snapshot_trade_date:
            snapshot_written = candidates_svc.upsert_group_candidate_snapshot(
                group_id=session.group_id,
                trade_date=trade_date,
                selection_filter_hash=build_selection_filter_hash(
                    group.selection_filters, universe_scope=group.universe_scope
                ),
                base_candidate_symbols=base_candidates,
                execution_candidate_symbols=execution_candidates,
                position_symbols=list(local_positions.keys()),
                execution_prefilter_status=execution_prefilter_status,
                selection_filter_status=selection_filter_status,
                market_cap_coverage_summary=market_cap_coverage_summary,
                selection_filter_notes=selection_filter_notes,
                field_contracts=field_contracts,
            )
            if not snapshot_written:
                manifest = dict(session.input_manifest or {})
                notes = list(manifest.get("selection_filter_notes") or [])
                notes.append(
                    "snapshot_fingerprint_conflict：同日已存在不同候选配置指纹快照，本次实时候选未覆盖快照。"
                )
                manifest["selection_filter_notes"] = notes
                manifest["snapshot_fingerprint_conflict"] = True
                session.input_manifest = manifest

        return {
            "base_candidates": base_candidates,
            "execution_candidates": execution_candidates,
            "local_positions": local_positions,
        }

    def _step_preload_market_data(
        self,
        *,
        session: PaperTradingSession,
        group: Any,
        strategies: dict[str, Any],
        trade_date: str,
        execution_candidates: list[str],
        local_positions: dict[str, PaperPosition],
    ) -> dict[str, Any]:
        td = date_type.fromisoformat(trade_date)
        lookback_start = (td - timedelta(days=60)).isoformat()

        # ------------------------------------------------------------------
        # 预加载当日市场级数据
        # ------------------------------------------------------------------
        day_events: list[Any] = []
        day_event_scores: dict[str, Any] = {}
        day_northbound: dict[str, float] = {}
        day_dragon_tiger: list[dict[str, Any]] = []
        dragon_tiger_runtime: dict[str, Any] = {"provider_status": "not_loaded"}

        # 事件数据 + LLM 评分 + 指数调仓镜像事件注入
        ep = self._service._get_event_provider()
        target_symbols = set(execution_candidates) | set(local_positions.keys())
        # 批量评分成功决定是否还需逐票冷查；只有该票所属市场查全且每条原公告已评分，
        # 才能把空公告解释成零。两者都在注入财务/指数事件之前确定。
        market_events_ok = False
        confirmed_announcements: set[str] = set()
        try:
            with perf.step("preload.fetch_market_events"):
                market_events_result = ep.fetch_market_events(
                    trade_date,
                    page_size=30,
                    target_symbols=target_symbols,
                )
            confirmed_announcements = target_symbols.intersection(
                (market_events_result.query_info or {}).get(
                    "coverage_complete_symbols", ()
                )
            )
            if market_events_result.available and market_events_result.data:
                day_events = market_events_result.data
                perf.incr("market_events", len(day_events))
                with perf.step("preload.score_events"):
                    day_event_scores = ep.score_events(
                        day_events,
                        context_type="paper_trading",
                        context_id=session.id,
                        use_business_context=False,
                    )
                # 评分成功（产生评分结果）才判健康；评分异常或结果为空则保持
                # False，让 evaluate 降级到逐标的 cold fetch（评审 P0-1）
                market_events_ok = bool(day_event_scores)
            else:
                # 批量无事件；有终页见证的标的不必重复冷查。
                perf.incr("market_events_empty", 1)
        except Exception:
            logger.debug(
                "模拟盘事件数据加载/评分失败 | trade_date=%s",
                trade_date,
                exc_info=True,
            )
            perf.incr("market_events_score_failed", 1)
        confirmed_announcements.difference_update(
            e.symbol
            for e in day_events
            if getattr(day_event_scores.get(e.event_fingerprint), "score", None) is None
        )
        # Eastmoney PF/RA：仅日级全市场预加载；不改变原公告覆盖结论。
        try:
            with perf.step("preload.merge_eastmoney_financial_events"):
                day_events, day_event_scores = ep.merge_eastmoney_financial_events(
                    day_events,
                    day_event_scores,
                    trade_date,
                    symbols=target_symbols,
                    session=session,
                )
        except Exception:
            logger.warning(
                "模拟盘 Eastmoney PF/RA 注入异常 | trade_date=%s",
                trade_date,
                exc_info=True,
            )

        # index_constituent_events → event_type=index_rebalance（确定性评分，不走 LLM）
        try:
            with perf.step("preload.merge_index_rebalance"):
                day_events, day_event_scores = ep.merge_index_rebalance_events(
                    day_events,
                    day_event_scores,
                    trade_date,
                    symbols=target_symbols or None,
                )
        except Exception:
            logger.debug(
                "模拟盘指数调仓事件注入失败 | trade_date=%s",
                trade_date,
                exc_info=True,
            )

        # 预构建 symbol → events / event_scores 索引
        events_by_symbol: dict[str, list[Any]] = {}
        for e in day_events:
            sym = getattr(e, "symbol", "")
            events_by_symbol.setdefault(sym, []).append(e)
        scores_by_symbol: dict[str, dict[str, Any]] = {}
        for fp, score in day_event_scores.items():
            sym = getattr(score, "symbol", "")
            scores_by_symbol.setdefault(sym, {})[fp] = score

        # 北向资金标的级：2026-08-03 裁决（northbound 方案 B，6.2b）——双源已退役，
        # 每次日级调用恒失败，移除无条件调用。当前 ENABLED 策略已无任何 northbound
        # 因子/lane 声明（sector_leader_diffusion/intraday_execution_follow 的 +0.1、
        # compute_sector_stats_simple 的 +0.5 均已按方案 B 清理）；day_northbound 保留
        # 空 dict 仅兼容 _simple 形参与跨截面 map 构建的调用面（不传任何北向数据）。
        day_northbound = {}

        # 龙虎榜（T-1）：龙虎榜当日盘后约 17:30 才发布，日级窗口（现 15:35）拉当日
        # 榜单必然为空（历史上导致横向分位 100% 冷启动回退）。与盘中 dragon_tiger
        # lane 口径对齐，固定使用前一交易日榜单；策略语义即"上榜后次日跟踪"。
        try:
            from app.services.paper_trading_intraday import _resolve_prev_trade_date

            dt_trade_date = _resolve_prev_trade_date(self._service, trade_date)
            if dt_trade_date:
                market_flow = self._service.provider.market_flow
                with perf.step("preload.dragon_tiger"):
                    dt_result = market_flow.get_dragon_tiger_standardized(dt_trade_date)
                dragon_tiger_runtime = {
                    "trade_date": dt_trade_date,
                    "provider_status": dt_result.status.value,
                    "provider_source": (dt_result.query_info or {}).get("source"),
                    "provider_error": dt_result.error_message or None,
                    "provenance": dict(dt_result.query_info or {}),
                }
                if dt_result.available and dt_result.data:
                    day_dragon_tiger = dt_result.data
                elif dt_result.available and not dt_result.data:
                    # 上游明确返回空榜单（如节假日无榜单）：正常路径，仅记一次 info
                    logger.info(
                        "龙虎榜 T-1 榜单为空 | trade_date=%s dt_trade_date=%s source=%s",
                        trade_date,
                        dt_trade_date,
                        (dt_result.query_info or {}).get("source"),
                    )
                else:
                    # 拉取失败/不可用：静默空结果会让截面分位 100% 回退到
                    # legacy_source_sample_insufficient（2026-08-10 事故），必须告警
                    logger.warning(
                        "龙虎榜 T-1 拉取失败/不可用 | trade_date=%s dt_trade_date=%s "
                        "status=%s source=%s degrade=%s error=%s",
                        trade_date,
                        dt_trade_date,
                        getattr(dt_result.status, "value", dt_result.status),
                        (dt_result.query_info or {}).get("source"),
                        dt_result.degrade_reason,
                        (dt_result.error_message or "")[:200],
                    )
        except Exception as exc:
            dragon_tiger_runtime.update(
                {"provider_status": "error", "provider_error": str(exc)[:500]}
            )
            logger.warning(
                "模拟盘龙虎榜加载异常 | trade_date=%s", trade_date, exc_info=True
            )

        # 行业板块映射 + 板块统计
        requirements = resolve_strategy_data_requirements(
            self._service.registry, strategies.keys()
        )
        need_sector = requirements.need_sector_data
        industry_map: dict[str, Any] | None = None
        ths_sector_map: dict[str, Any] | None = None
        day_sector_stats: dict[str, dict[str, Any]] | None = None
        day_ths_sector_stats: dict[str, dict[str, Any]] | None = None
        if need_sector:
            try:
                with perf.step("preload.industry_board_map"):
                    board_result = (
                        self._service.provider.market_flow.get_industry_board_map()
                    )
                if board_result.available and board_result.data:
                    industry_map = board_result.data
            except Exception:
                logger.debug("模拟盘行业板块映射加载失败", exc_info=True)
            try:
                with perf.step("preload.ths_sector_map"):
                    ths_result = self._service.provider.sector.get_ths_sector_map()
                if ths_result.available and ths_result.data:
                    ths_sector_map = ths_result.data
            except Exception:
                logger.debug(
                    "模拟盘 THS 板块映射加载失败，自动回退申万一级行业",
                    exc_info=True,
                )

        # 板块统计预计算（需要候选股当日涨跌幅）
        # 两张板块图覆盖的标的基本重合，涨跌幅只拉一次并复用。
        sector_sym_ret: dict[str, float] = {}
        with perf.step("preload.sector_stats"):
            if need_sector and industry_map is not None:
                day_sector_stats = self._service.candidates.compute_sector_stats_simple(
                    industry_map=industry_map,
                    day_northbound=day_northbound,
                    day_dragon_tiger=day_dragon_tiger,
                    sym_ret_out=sector_sym_ret,
                )
            if need_sector and ths_sector_map is not None:
                day_ths_sector_stats = (
                    self._service.candidates.compute_sector_stats_simple(
                        industry_map={
                            "industry_to_symbols": ths_sector_map.get(
                                "sector_to_symbols", {}
                            ),
                        },
                        day_northbound=day_northbound,
                        day_dragon_tiger=day_dragon_tiger,
                        realtime_returns=sector_sym_ret or None,
                    )
                )

        need_minute = requirements.need_minute_bars
        day_xueqiu_hot_stock: dict[str, Any] | None = None
        with perf.step("preload.xueqiu_hot_stock"):
            xueqiu_hot_result = self._service.candidates.load_xueqiu_hot_stock()
        if xueqiu_hot_result.available and isinstance(xueqiu_hot_result.data, dict):
            day_xueqiu_hot_stock = xueqiu_hot_result.data
        runtime_candidates = list(
            dict.fromkeys([*local_positions.keys(), *execution_candidates])
        )
        perf.incr("runtime_candidates", len(runtime_candidates))
        # StockDB 全市场当日 OHLCV 截面主源 + 新浪并发兜底。
        # plan: docs/harness/daily-bars-loop-stockdb-batch-plan-20260812.md
        with perf.step("preload.daily_bars_loop"):
            (
                preloaded_bars,
                daily_bars_preload_stats,
            ) = self._service.provider.bars.preload_runtime_daily_bars(
                runtime_candidates,
                lookback_start,
                trade_date,
                use_closing_quotes=True,
            )
        preload_stats = dict(daily_bars_preload_stats or {})
        for key, value in preload_stats.items():
            if not isinstance(value, int) or isinstance(value, bool):
                continue
            if key == "requested":
                perf.incr("daily_bars_preload_requested", value)
            elif key == "stockdb_today_rows":
                perf.incr("daily_bars_stockdb_today_rows", value)
            elif key == "stockdb_append_hit":
                perf.incr("daily_bars_stockdb_append_hit", value)
            elif key in (
                "disk_hit",
                "fetch_workers",
                "closing_prefix",
                "closing_prefix_after_sina",
                "sina_fallback",
                "gm_fallback",
                "stockdb_price_fallback",
                "coverage_verified_complete",
                "coverage_known_missing_dates",
                "coverage_calendar_unverified",
                "degraded",
            ):
                perf.incr(f"daily_bars_{key}", value)
            elif key == "missing":
                perf.incr("daily_bars_preload_missing", value)
            elif key == "error":
                perf.incr("daily_bars_preload_error", value)
        perf.incr("daily_bars_cached", len(preloaded_bars))

        daily_bars_runtime: dict[str, Any] = {
            "trade_date": trade_date,
            "start_date": lookback_start,
            "end_date": trade_date,
            "calendar_status": preload_stats.get("calendar_status", "unknown"),
            "calendar_unverified_reason": preload_stats.get(
                "calendar_unverified_reason"
            ),
            "requested": int(preload_stats.get("requested") or 0),
            "ok": int(preload_stats.get("ok") or 0),
            "missing": int(preload_stats.get("missing") or 0),
            "error": int(preload_stats.get("error") or 0),
            "disk_hit": int(preload_stats.get("disk_hit") or 0),
            "fetch_workers": preload_stats.get("fetch_workers"),
            "closing_prefix": preload_stats.get("closing_prefix"),
            "closing_prefix_after_sina": preload_stats.get("closing_prefix_after_sina"),
            "stockdb_section_status": preload_stats.get("stockdb_section_status"),
            "stockdb_section_check": preload_stats.get("stockdb_section_check"),
            "stockdb_today_rows": preload_stats.get("stockdb_today_rows"),
            "stockdb_append_hit": int(preload_stats.get("stockdb_append_hit") or 0),
            "sina_fallback": int(preload_stats.get("sina_fallback") or 0),
            "gm_fallback": int(preload_stats.get("gm_fallback") or 0),
            "stockdb_price_fallback": int(
                preload_stats.get("stockdb_price_fallback") or 0
            ),
            "coverage_verified_complete": int(
                preload_stats.get("coverage_verified_complete") or 0
            ),
            "coverage_known_missing_dates": int(
                preload_stats.get("coverage_known_missing_dates") or 0
            ),
            "coverage_calendar_unverified": int(
                preload_stats.get("coverage_calendar_unverified") or 0
            ),
            "degraded": int(preload_stats.get("degraded") or 0),
            "degraded_reason_counts": dict(
                preload_stats.get("degraded_reason_counts") or {}
            ),
            "known_missing_dates_symbols": list(
                preload_stats.get("known_missing_dates_symbols") or []
            ),
            "calendar_unverified_symbols": list(
                preload_stats.get("calendar_unverified_symbols") or []
            ),
            "degraded_fallback_symbols": list(
                preload_stats.get("degraded_fallback_symbols") or []
            ),
        }
        if (
            daily_bars_runtime["coverage_known_missing_dates"] > 0
            or daily_bars_runtime["coverage_calendar_unverified"] > 0
            or daily_bars_runtime["degraded"] > 0
        ):
            logger.warning(
                "日级日线预加载存在降级/覆盖缺口 | trade_date=%s calendar=%s "
                "ok=%d verified=%d known_missing=%d unverified=%d degraded=%d "
                "gm_fallback=%d stockdb_price_fallback=%d reasons=%s",
                trade_date,
                daily_bars_runtime["calendar_status"],
                daily_bars_runtime["ok"],
                daily_bars_runtime["coverage_verified_complete"],
                daily_bars_runtime["coverage_known_missing_dates"],
                daily_bars_runtime["coverage_calendar_unverified"],
                daily_bars_runtime["degraded"],
                daily_bars_runtime["gm_fallback"],
                daily_bars_runtime["stockdb_price_fallback"],
                daily_bars_runtime["degraded_reason_counts"],
            )

        # 横截面与单票共享同一批实际可消费帧；预载返回历史不代表目标日有价。
        previous_dates = preload_stats.get("proven_prev_dates") or {}
        daily_bars_cache: dict[str, pd.DataFrame | None] = {}
        daily_bar_inputs = {}
        target_closed = preload_stats.get("target_closed") is True or (
            daily_bars_runtime["calendar_status"] == "verified_holiday"
        )
        probe = perf.current()
        run_started_at = probe.started_at.isoformat() if probe is not None else None
        daily_bars_runtime.update(
            target_closed=target_closed,
            expected_prev_date=previous_dates.get(trade_date),
            run_started_at=run_started_at,
        )
        deliveries = preload_stats.get("delivery_by_symbol") or {}
        used_sources: dict[str, int] = {}
        current_count = 0
        for symbol in runtime_candidates:
            daily_bars_cache[symbol], daily_bar_inputs[symbol] = _daily_strategy_frame(
                preloaded_bars.get(symbol), trade_date, previous_dates
            )
            bar = daily_bar_inputs[symbol]
            bar["run_started_at"] = run_started_at
            if symbol in deliveries:
                bar["delivery"] = deliveries[symbol]
            if bar["status"] == "current":
                current_count += 1
                source = deliveries.get(symbol, {}).get("price_source") or "unknown"
                used_sources[source] = used_sources.get(source, 0) + 1
        daily_bars_runtime.update(
            current_prices=current_count, current_price_sources=used_sources
        )
        if runtime_candidates and not target_closed and not current_count:
            logger.warning(
                "盘后全池无当日有效价格 | date=%s candidates=%s",
                trade_date,
                len(runtime_candidates),
            )

        # 横向分位预聚合：同日候选池 4 个截面因子的 {symbol: value} 映射
        # money_flow 镜像退役后由东财/AkShare 主链写入 money_flow_daily，
        # 截面因子直接读主链表，无需批量加载。
        day_money_flow_batch = None
        with perf.step("preload.cross_section_factors"):
            cross_section_factors = (
                self._service.candidates.build_cross_section_factors(
                    symbols=runtime_candidates,
                    day_northbound=day_northbound,
                    day_dragon_tiger=day_dragon_tiger,
                    day_sector_stats=day_sector_stats,
                    industry_map=industry_map,
                    daily_bars_cache=daily_bars_cache,
                    day_xueqiu_hot_stock=day_xueqiu_hot_stock,
                    day_money_flow_batch=day_money_flow_batch,
                )
            )

        session.input_manifest = {
            **(session.input_manifest or {}),
            "daily_dragon_tiger_runtime": dict(dragon_tiger_runtime),
            "daily_bars_runtime": dict(daily_bars_runtime),
        }
        return {
            "ep": ep,
            "dragon_tiger_runtime": dragon_tiger_runtime,
            "daily_bars_runtime": daily_bars_runtime,
            "events_by_symbol": events_by_symbol,
            "scores_by_symbol": scores_by_symbol,
            "day_northbound": day_northbound,
            "day_dragon_tiger": day_dragon_tiger,
            "industry_map": industry_map,
            "ths_sector_map": ths_sector_map,
            "day_sector_stats": day_sector_stats,
            "day_ths_sector_stats": day_ths_sector_stats,
            "daily_bars_cache": daily_bars_cache,
            "daily_bar_inputs": daily_bar_inputs,
            "day_xueqiu_hot_stock": day_xueqiu_hot_stock,
            "cross_section_factors": cross_section_factors,
            # 评审修订 P2：stats.usable 不达标（coverage<90% 或沪深差>5pct）时整张
            # map 弃用，逐票 payload 与横截面 map 同门禁，防止未来只读
            # extra["money_flow"] 的第二个消费方绕过门禁
            "money_flow_by_symbol": (
                (day_money_flow_batch or {}).get("by_symbol") or {}
            )
            if (day_money_flow_batch or {}).get("stats", {}).get("usable")
            else {},
            "runtime_candidates": runtime_candidates,
            "need_minute": need_minute,
            "market_events_ok": market_events_ok,
            "confirmed_announcements": confirmed_announcements,
        }

    def _step_evaluate_symbols(
        self,
        *,
        session: PaperTradingSession,
        group: Any,
        trade_date: str,
        strategies: dict[str, Any],
        params_overrides: dict[str, dict[str, Any]],
        weights: dict[str, float],
        mutex_groups: dict[str, str],
        local_positions: dict[str, PaperPosition],
        market_ctx: dict[str, Any],
    ) -> dict[str, Any]:
        ep = market_ctx["ep"]
        events_by_symbol = market_ctx["events_by_symbol"]
        scores_by_symbol = market_ctx["scores_by_symbol"]
        day_northbound = market_ctx["day_northbound"]
        day_dragon_tiger = market_ctx["day_dragon_tiger"]
        industry_map = market_ctx["industry_map"]
        ths_sector_map = market_ctx["ths_sector_map"]
        day_sector_stats = market_ctx["day_sector_stats"]
        day_ths_sector_stats = market_ctx["day_ths_sector_stats"]
        daily_bars_cache = market_ctx["daily_bars_cache"]
        day_xueqiu_hot_stock = market_ctx["day_xueqiu_hot_stock"]
        cross_section_factors = market_ctx["cross_section_factors"]
        money_flow_by_symbol = market_ctx.get("money_flow_by_symbol") or {}
        runtime_candidates = market_ctx["runtime_candidates"]
        need_minute = market_ctx["need_minute"]
        market_events_ok = market_ctx.get("market_events_ok", False)
        confirmed_announcements = market_ctx.get("confirmed_announcements", set())

        open_signals: list[EntryDecision] = []
        add_signals: list[EntryDecision] = []
        reduce_signals: set[str] = set()
        exit_signals: set[str] = set()

        # 3. 逐候选股评估
        eval_count = 0
        for symbol in runtime_candidates:
            if market_ctx["daily_bars_runtime"]["target_closed"]:
                break
            # None 表示不提供日线，而非整只证券不评；价格依赖按原缺数政策参与聚合。
            daily_bars = daily_bars_cache[symbol]

            # 按标的过滤事件和评分
            symbol_events = events_by_symbol.get(symbol, [])
            symbol_event_scores = scores_by_symbol.get(symbol, {})
            symbol_confirmed = symbol in confirmed_announcements
            cold_fetch = not (market_events_ok or symbol_confirmed)
            # 整批抓取/评分失败保留原有冷查；阳性仍可消费，不能反证全市场无公告。
            # plan: docs/harness/event-view-cold-fetch-elimination-plan-20260811.md
            with perf.timed_call("evaluate.event_view"):
                symbol_events, symbol_event_scores = ep.build_symbol_event_view(
                    symbol=symbol,
                    trade_date=trade_date,
                    base_events=symbol_events,
                    base_scores=symbol_event_scores,
                    context_type="paper_trading",
                    context_id=session.id,
                    allow_cold_fetch=cold_fetch,
                    allow_llm_score=cold_fetch,
                )
            northbound_data = day_northbound.get(symbol)

            # 分钟线按需加载
            minute_bars = None
            if need_minute:
                try:
                    bp = self._service._get_baostock_provider()
                    mb_result = bp.get_minute_bars(symbol, trade_date, freq="5")
                    if mb_result.available and mb_result.data is not None:
                        minute_bars = mb_result.data
                except Exception:
                    pass

            # 板块数据
            sector_data = resolve_symbol_sector_data(
                symbol=symbol,
                industry_map=industry_map,
                industry_stats=day_sector_stats,
                ths_sector_map=ths_sector_map,
                ths_sector_stats=day_ths_sector_stats,
            )

            try:
                with perf.timed_call("evaluate.strategies"):
                    evaluation = evaluate_symbol_strategies(
                        symbol=symbol,
                        trade_date=trade_date,
                        daily_bars=daily_bars,
                        minute_bars=minute_bars,
                        northbound=northbound_data,
                        dragon_tiger=day_dragon_tiger,
                        events=symbol_events,
                        event_scores=symbol_event_scores,
                        sector_data=sector_data,
                        extra_context=(
                            self._service.candidates.build_strategy_extra_context(
                                symbol,
                                xueqiu_hot_stock=day_xueqiu_hot_stock,
                                cross_section_factors=cross_section_factors,
                                money_flow_payload=money_flow_by_symbol.get(symbol),
                            )
                        ),
                        strategies=strategies,
                        registry=self._service.registry,
                        params_overrides=params_overrides,
                        weights=weights,
                        signal_threshold=group.signal_threshold,
                        avoid_policy=group.avoid_policy,
                        weight_mode=group.weight_mode,
                        action_policy=group.action_policy or {},
                        has_position=(
                            symbol in local_positions
                            and local_positions[symbol].quantity > 0
                        ),
                        logger=logger,
                        mutex_groups=mutex_groups,
                        # 方案 §3.7：daily 链路的 strategies 即全集（唯一排除项
                        # execute_in_daily_flow=False 属设计性排除），传入后聚合器
                        # 可识别评估抛异常而缺位的 hunt 策略。
                        expected_strategy_codes=strategies.keys(),
                        event_source_loaded=symbol_confirmed,
                    )
            except Exception:
                logger.error(
                    "evaluate_symbol_strategies failed: symbol=%s trade_date=%s",
                    symbol,
                    trade_date,
                    exc_info=True,
                )
                continue
            factor_cache = evaluation.factor_cache
            hunt_results = evaluation.hunt_results
            aggregated = evaluation.aggregated
            aggregated.detail["dragon_tiger_runtime"] = dict(
                market_ctx.get("dragon_tiger_runtime") or {}
            )

            # DecisionSnapshot
            decision_time = trade_datetime_cst(trade_date, 15, 0, 0)
            with perf.timed_call("evaluate.snapshot_lookup"):
                snap = (
                    self.db.query(DecisionSnapshot)
                    .filter(
                        DecisionSnapshot.context_type == "paper_trading",
                        DecisionSnapshot.context_id == session.id,
                        DecisionSnapshot.symbol == symbol,
                        DecisionSnapshot.decision_time == decision_time,
                    )
                    .first()
                )
            if snap is None:
                snap = DecisionSnapshot(
                    context_type="paper_trading",
                    context_id=session.id,
                    symbol=symbol,
                    decision_time=decision_time,
                )
                self.db.add(snap)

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
            extra = {
                **dict(aggregated.detail or {}),
                **generation_patch(session),
                "daily_bar_input": market_ctx["daily_bar_inputs"][symbol],
                "announcement_coverage": {
                    "confirmed": symbol_confirmed,
                    "cold_fetch_allowed": cold_fetch,
                },
            }

            # 持久化因子快照：将本次评估中缓存的因子值写入 extra.factor_snapshot
            _factor_snapshot: dict[str, Any] = {}
            checked_factors = {}
            for _fn, _fr in factor_cache.items():
                if _fr.name in ("gap", "turnover_rate"):
                    checked_factors[_fr.name] = _fr.status.value
                if _fr.status.value == "ok" and _fr.value is not None:
                    try:
                        # 确保值可 JSON 序列化
                        if isinstance(_fr.value, (int, float, bool, str)):
                            _factor_snapshot[_fn] = _fr.value
                        else:
                            _factor_snapshot[_fn] = str(_fr.value)
                    except Exception:
                        pass
            extra["daily_bar_input"]["factor_status"] = checked_factors
            if _factor_snapshot:
                extra["factor_snapshot"] = _factor_snapshot

            trigger_code = str(aggregated.detail.get("top_hunt_code", ""))
            entry_thesis: dict[str, Any] = {}
            if aggregated.verdict in (ActionVerdict.OPEN, ActionVerdict.ADD):
                entry_thesis = build_entry_thesis(
                    aggregated_detail=aggregated.detail or {},
                    hunt_results=hunt_results,
                    frozen_mutex_groups=mutex_groups,
                    strategy_horizon_provider=self._service.registry.get_meta,
                    fallback_time_stop_days=int(
                        (group.action_policy or {}).get("time_stop_days", 0) or 0
                    ),
                )
                extra = attach_pending_entry_fields(
                    extra,
                    action=aggregated.verdict.value,
                    decision_time=decision_time,
                    entry_thesis=entry_thesis,
                )
                decision = EntryDecision(
                    symbol=symbol,
                    action=aggregated.verdict.value,
                    score=aggregated.hunt_score or 0.0,
                    trigger_code=trigger_code,
                    entry_thesis=entry_thesis,
                    decision_time=decision_time,
                )
                if aggregated.verdict == ActionVerdict.OPEN:
                    open_signals.append(decision)
                else:
                    add_signals.append(decision)
            if aggregated.verdict in (ActionVerdict.EXIT, ActionVerdict.REDUCE):
                has_position = (
                    symbol in local_positions and local_positions[symbol].quantity > 0
                )
                extra["dispatch"] = build_dispatch_payload(
                    outcome=(
                        DISPATCH_OUTCOME_PENDING_DISPATCH
                        if has_position
                        else DISPATCH_OUTCOME_NO_SELLABLE_QTY
                    ),
                    action=aggregated.verdict.value,
                    decision_time=decision_time.isoformat(),
                    reason_detail=(
                        "评估完成，等待退出派单收口" if has_position else "no_position"
                    ),
                )
                if has_position and aggregated.verdict == ActionVerdict.EXIT:
                    exit_signals.add(symbol)
                if has_position and aggregated.verdict == ActionVerdict.REDUCE:
                    reduce_signals.add(symbol)
            snap.extra = extra
            record_signal_audit_counters(perf.incr, extra)

            # 每 20 标的提交一次，避免单次事务过大阻塞决策快照表
            eval_count += 1
            if eval_count % 20 == 0:
                with perf.timed_call("evaluate.commit"):
                    self.db.commit()

        perf.incr("evaluated_symbols", eval_count)
        with perf.timed_call("evaluate.commit"):
            self.db.commit()

        return {
            "open_signals": open_signals,
            "add_signals": add_signals,
            "exit_signals": exit_signals,
            "reduce_signals": reduce_signals,
        }

    def _step_apply_time_stop(
        self,
        *,
        session: PaperTradingSession,
        group: Any,
        trade_date: str,
        local_positions: dict[str, PaperPosition],
        exit_signals: set[str],
    ) -> dict[str, int]:
        time_stop_holding_days: dict[str, int] = {}
        time_stop_days = int((group.action_policy or {}).get("time_stop_days", 0))
        # Phase B-15（差距报告 2.6）：即使组级 time_stop_days=0，若有任一策略 meta
        # 声明了 time_stop_days>0，也需要 detect_time_stop_exits 来按策略级阈值检查。
        has_any_strategy_override = any(
            (getattr(m, "time_stop_days", 0) or 0) > 0
            for m in self._service.registry.list_all()
        )
        if time_stop_days > 0 or has_any_strategy_override:
            time_stop_exits = self.detect_time_stop_exits(
                session.id, local_positions, trade_date, time_stop_days
            )
            for sym, holding_days in time_stop_exits.items():
                if sym not in exit_signals:
                    exit_signals.add(sym)
                time_stop_holding_days[sym] = holding_days
            report = getattr(self, "_last_time_stop_report", None) or {}
            calendar = report.get("calendar") or {}
            self._persist_time_stop_calendar(session, calendar, source="daily")
            if calendar.get("skipped"):
                reason = str(calendar.get("skip_reason") or "")
                if reason == "calendar_unavailable":
                    perf.incr("time_stop.calendar_unavailable")
                elif reason == "coverage_incomplete":
                    perf.incr("time_stop.coverage_incomplete")
        return time_stop_holding_days

    def _step_execute_exits_and_reduces(
        self,
        *,
        session: PaperTradingSession,
        group: Any,
        trade_date: str,
        local_positions: dict[str, PaperPosition],
        bridge_positions_by_symbol: dict[str, dict[str, Any]],
        exit_signals: set[str],
        reduce_signals: set[str],
        time_stop_holding_days: dict[str, int],
        broker_query_ok: bool = True,
    ) -> int:
        time_stop_days = int((group.action_policy or {}).get("time_stop_days", 0))
        exit_count = 0
        decision_time = trade_datetime_cst(trade_date, 15, 0, 0)
        if not broker_query_ok:
            logger.error(
                "daily exit sellable unavailable: broker position query failed, fail-closed | session=%s trade_date=%s",
                session.id,
                trade_date,
            )

        # 卖单 stale 撤单（§8.5）：限价被盘口抛开的挂单会永久堵住退出，
        # 也让当日 Profit Sweep 静默检查失败。先撤单再评估。
        cancelled_stale_sells = self._service.reconciler.cancel_stale_open_sells(
            session.id
        )
        if cancelled_stale_sells:
            perf.incr("stale_sell_cancelled", cancelled_stale_sells)
            logger.warning(
                "daily cancelled stale open sell orders: session=%s trade_date=%s count=%s",
                session.id,
                trade_date,
                cancelled_stale_sells,
            )

        def _close(
            symbol: str,
            action: str,
            outcome: str,
            reason: str | None,
            trade: Any = None,
            price: float | None = None,
            quantity: int | None = None,
        ) -> None:
            close_exit_dispatch(
                self._service,
                session.id,
                symbol,
                decision_time,
                action=action,
                outcome=outcome,
                reason_detail=reason,
                trade=trade,
                price=price,
                quantity=quantity,
            )

        for symbol in list(exit_signals):
            pos = local_positions.get(symbol)
            if pos is None or pos.quantity <= 0:
                _close(symbol, "exit", DISPATCH_OUTCOME_NO_SELLABLE_QTY, "no_position")
                continue
            broker_position = bridge_positions_by_symbol.get(symbol) or {}
            sellable_summary = analyze_sellable_quantity_from_trade_log(
                self._service,
                session.id,
                symbol,
                pos.quantity,
                trade_date,
                **broker_position_sell_inputs(
                    bridge_positions_by_symbol.get(symbol),
                    query_ok=broker_query_ok,
                ),
            )
            sellable_qty = int(sellable_summary["sellable_qty"] or 0)
            if sellable_qty <= 0:
                sell_reason = str(
                    sellable_summary.get("reason") or "insufficient_sellable_qty"
                )
                if (
                    symbol in time_stop_holding_days
                    or sell_reason == "broker_query_failed"
                ):
                    logger.info(
                        "time_stop detected but no sellable quantity: session=%s symbol=%s trade_date=%s holding_days=%s threshold=%s position_qty=%s sellable_qty=%s reason=%s broker_sellable_qty=%s broker_volume_today=%s bought_today=%s sold_today=%s open_sell_frozen=%s uncertain_sell_frozen=%s",
                        session.id,
                        symbol,
                        trade_date,
                        time_stop_holding_days.get(symbol),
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
                _close(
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
            prev_close = self._service.orders.get_prev_close(symbol, trade_date)
            trigger = "time_stop" if symbol in time_stop_holding_days else "exit_signal"
            if symbol in time_stop_holding_days:
                logger.info(
                    "time_stop: session=%s symbol=%s trade_date=%s holding_days=%s >= %s sellable_qty=%s, 准备退出",
                    session.id,
                    symbol,
                    trade_date,
                    time_stop_holding_days[symbol],
                    time_stop_days,
                    sellable_qty,
                )
            trade = self._service.orders.place_sell_order(
                session=session,
                symbol=symbol,
                quantity=sellable_qty,
                trade_date=trade_date,
                trigger_code=trigger,
                prev_close=prev_close,
                slot_label=trigger,
            )
            if trade is not None and symbol in time_stop_holding_days:
                report = getattr(self, "_last_time_stop_report", None) or {}
                detail = (report.get("details") or {}).get(symbol) or {
                    "holding_trading_days": time_stop_holding_days[symbol],
                }
                persist_time_stop_exit_detail(
                    self._service,
                    session.id,
                    trade,
                    symbol,
                    detail,
                )
            if trade is not None and _counts_as_effective_order(trade):
                if symbol in bridge_positions_by_symbol:
                    broker_position["sellable_quantity"] = max(
                        0,
                        int(broker_position.get("sellable_quantity"))
                        - int(trade.quantity or 0),
                    )
                exit_count += 1
            _close(
                symbol,
                "exit",
                classify_exit_order_outcome(trade),
                None,
                trade=trade,
                quantity=sellable_qty,
            )

        reduce_fraction = float((group.action_policy or {}).get("reduce_fraction", 0.5))
        for symbol in list(reduce_signals):
            pos = local_positions.get(symbol)
            if pos is None or pos.quantity <= 0:
                _close(
                    symbol, "reduce", DISPATCH_OUTCOME_NO_SELLABLE_QTY, "no_position"
                )
                continue
            reduce_qty = int(pos.quantity * reduce_fraction / _LOT_SIZE) * _LOT_SIZE
            if reduce_qty <= 0:
                _close(
                    symbol,
                    "reduce",
                    DISPATCH_OUTCOME_NO_SELLABLE_QTY,
                    "reduce_qty_below_lot",
                )
                continue
            broker_position = bridge_positions_by_symbol.get(symbol) or {}
            sellable_summary = analyze_sellable_quantity_from_trade_log(
                self._service,
                session.id,
                symbol,
                pos.quantity,
                trade_date,
                **broker_position_sell_inputs(
                    bridge_positions_by_symbol.get(symbol),
                    query_ok=broker_query_ok,
                ),
            )
            sellable_qty = min(int(sellable_summary["sellable_qty"] or 0), reduce_qty)
            if sellable_qty <= 0:
                sell_reason = str(
                    sellable_summary.get("reason") or "insufficient_sellable_qty"
                )
                _close(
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
            prev_close = self._service.orders.get_prev_close(symbol, trade_date)
            trade = self._service.orders.place_sell_order(
                session=session,
                symbol=symbol,
                quantity=sellable_qty,
                trade_date=trade_date,
                trigger_code="reduce_signal",
                prev_close=prev_close,
                slot_label="reduce_signal",
            )
            if trade is not None and _counts_as_effective_order(trade):
                if symbol in bridge_positions_by_symbol:
                    broker_position["sellable_quantity"] = max(
                        0,
                        int(broker_position.get("sellable_quantity"))
                        - int(trade.quantity or 0),
                    )
                exit_count += 1
            _close(
                symbol,
                "reduce",
                classify_exit_order_outcome(trade),
                None,
                trade=trade,
                quantity=sellable_qty,
            )
        return exit_count

    def _step_execute_opens_and_adds(
        self,
        *,
        session: PaperTradingSession,
        group: Any,
        trade_date: str,
        local_positions: dict[str, PaperPosition],
        open_signals: list[EntryDecision],
        add_signals: list[EntryDecision],
        time_stop_add_blocked: int = 0,
        now_cst: datetime | None = None,
    ) -> int:
        _ = local_positions
        add_signals.sort(key=lambda item: item.score, reverse=True)
        open_signals.sort(key=lambda item: item.score, reverse=True)
        decisions = list(add_signals) + list(open_signals)
        pre_blocked = (
            {DISPATCH_OUTCOME_TIME_STOP_EXIT: int(time_stop_add_blocked)}
            if time_stop_add_blocked
            else None
        )
        if not decisions and not pre_blocked:
            return 0

        cst = ZoneInfo("Asia/Shanghai")
        current_cst = now_cst or datetime.now(cst)
        if current_cst.tzinfo is None:
            current_cst = current_cst.replace(tzinfo=cst)
        else:
            current_cst = current_cst.astimezone(cst)
        is_historical_backfill = str(trade_date)[:10] < current_cst.date().isoformat()
        if is_historical_backfill:
            # 日级历史补跑不冒充新买点（§8.6 #2）：不触碰实时券商，直接将所有 OPEN/ADD
            # 决策快照收口为 window_blocked 并计入派单守恒计数。
            counters = DispatchCounters()
            if pre_blocked:
                for reason, count in pre_blocked.items():
                    for _ in range(max(0, int(count or 0))):
                        counters.actionable += 1
                        counters.incr_blocked(reason)
            for decision in decisions:
                counters.actionable += 1
                counters.incr_blocked(DISPATCH_OUTCOME_WINDOW_BLOCKED)
                self._service.snapshot.merge_decision_snapshot_extra(
                    session.id,
                    decision.symbol,
                    decision.decision_time,
                    {
                        "dispatch": build_dispatch_payload(
                            outcome=DISPATCH_OUTCOME_WINDOW_BLOCKED,
                            action=decision.action,
                            decision_time=(
                                decision.decision_time.isoformat()
                                if decision.decision_time is not None
                                else None
                            ),
                            max_positions=int(group.max_positions),
                            reason_detail=(
                                f"日级历史补跑（trade_date={trade_date} < today="
                                f"{current_cst.date().isoformat()}）不冒充实时买点，不发买单"
                            ),
                        ),
                        **generation_patch(session),
                    },
                    create_if_missing=True,
                    final_action=decision.action,
                    commit=True,
                )
            perf.incr("entry_dispatch.actionable", counters.actionable)
            for reason, count in counters.blocked.items():
                perf.incr(f"entry_dispatch.blocked.{reason}", count)
            return 0

        def _pre_check(decision: EntryDecision) -> str | None:
            if self._service.candidates.is_symbol_in_entry_cooldown(
                session.id, decision.symbol, trade_date, group
            ):
                return DISPATCH_OUTCOME_COOLDOWN
            return None

        gate = EntrySlotGate(
            self._service,
            session.id,
            max_positions=int(group.max_positions),
            holder=f"daily-entry:session={session.id}",
            trade_date=trade_date,
        )
        counters = DispatchCounters()
        ctx = DispatchContext(
            service=self._service,
            session=session,
            trade_date=trade_date,
            gate=gate,
            counters=counters,
            slot_label="daily_close",
            group=group,
            reconcile_before_refresh=True,
            require_account_capital=True,
            pre_check=_pre_check,
            price_resolver=lambda d: self._service.orders.get_close_price(
                d.symbol, trade_date
            ),
            prev_close_resolver=lambda d: self._service.orders.get_prev_close(
                d.symbol, trade_date
            ),
        )
        execute_entry_dispatch(ctx, decisions, pre_blocked=pre_blocked)
        finalize_pending_dispatches(ctx, decisions)
        perf.incr("entry_dispatch.actionable", counters.actionable)
        perf.incr("entry_dispatch.ordered", counters.ordered)
        perf.incr("entry_dispatch.submission_unknown", counters.submission_unknown)
        perf.incr(
            "entry_dispatch.pending_after_finalize",
            counters.pending_after_finalize,
        )
        perf.incr("entry_dispatch.ordered_unlinked", counters.ordered_unlinked)
        for reason, count in counters.blocked.items():
            perf.incr(f"entry_dispatch.blocked.{reason}", count)
        return counters.ordered + counters.submission_unknown

    def _step_finalize(
        self,
        session: PaperTradingSession,
        session_id: int,
        trade_date: str,
        max_positions: int = 0,
    ) -> dict[str, Any]:
        # 6. 同步 bridge 账户状态：持仓与占槽买单都走 strict，HOLD 日也写 slot gauge。
        slot = snapshot_entry_slot_state(
            self._service, session_id, int(max_positions or 0)
        )
        self._service.reconciler.reconcile_orders(session_id)
        manifest = dict(session.input_manifest or {})
        manifest["entry_slot"] = slot
        session.input_manifest = manifest
        record_entry_slot_counters(perf.incr, slot)

        # 7. 保存 PaperDailySnapshot
        snapshot_data = self._service.snapshot.create_daily_snapshot(
            session, trade_date
        )

        # 写入 trade_date 对应的收盘时间（15:00 CST → UTC），而非当前墙钟时间
        # 这确保 last_daily_executed_at 语义上代表"已执行到的最新交易日"
        _trade_dt = datetime.strptime(trade_date, "%Y-%m-%d").replace(
            hour=15, minute=0, tzinfo=ZoneInfo("Asia/Shanghai")
        )
        session.last_daily_executed_at = _trade_dt.astimezone(timezone.utc)
        self.db.flush()
        refresh_session_observability(self.db, session, trade_date)
        self.db.commit()
        return snapshot_data

    # ---- time_stop 检测（intraday 也用） ------------------------------------

    def detect_time_stop_exits(
        self,
        session_id: int,
        local_positions: dict[str, PaperPosition],
        trade_date: str,
        time_stop_days: int,
    ) -> dict[str, int]:
        """检测持仓超过 time_stop_days 天的标的，返回 symbol -> holding_days。

        Phase B-15（差距报告 2.6）：支持策略级 time_stop_days 覆盖：
        - 对每个持仓，回放 FIFO 得到最早剩余 buy lot 的 ``trigger_strategy_code``；
        - 若该策略 meta 的 ``time_stop_days > 0`` 则以其为阈值，否则沿用入参 ``time_stop_days``；
        - ``trigger_strategy_code`` 缺失或未注册时也沿用入参 ``time_stop_days``（向后兼容）。

        ``time_stop_days <= 0`` 时沿用旧行为：仅当任一策略 meta 的 ``time_stop_days > 0`` 才评估
        对应持仓，其它持仓直接跳过（不会被误判为超时）。
        """
        if not local_positions:
            return {}
        # 是否有任何 enabled 策略声明了 time_stop_days > 0；若组级 & 策略级都为 0，直接跳过。
        registry = self._service.registry
        has_any_strategy_override = any(
            (getattr(m, "time_stop_days", 0) or 0) > 0 for m in registry.list_all()
        )
        if time_stop_days <= 0 and not has_any_strategy_override:
            return {}

        td = date_type.fromisoformat(trade_date)
        symbols = [s for s, p in local_positions.items() if p.quantity > 0]
        if not symbols:
            return {}

        rows = (
            self.db.query(PaperTrade)
            .filter(
                PaperTrade.session_id == session_id,
                PaperTrade.symbol.in_(symbols),
                PaperTrade.order_status.in_(["filled", "partially_filled"]),
            )
            .order_by(
                PaperTrade.symbol.asc(),
                PaperTrade.submitted_at.asc(),
                PaperTrade.id.asc(),
            )
            .all()
        )

        trades_by_symbol: dict[str, list[PaperTrade]] = {}
        for trade in rows:
            trades_by_symbol.setdefault(trade.symbol, []).append(trade)

        result: dict[str, int] = {}
        details: dict[str, dict[str, Any]] = {}
        cst = ZoneInfo("Asia/Shanghai")
        from app.services.paper_trading_helpers import (
            resolve_remaining_position_entry_lot,
        )

        lots_by_symbol: dict[str, tuple[Any, ...]] = {}
        earliest_buy: date_type | None = None
        for symbol in symbols:
            position = local_positions.get(symbol)
            if position is None or position.quantity <= 0:
                continue
            lot = resolve_remaining_position_entry_lot(
                trades_by_symbol.get(symbol, []), int(position.quantity or 0)
            )
            if lot is None:
                continue
            lots_by_symbol[symbol] = lot
            buy_date = lot[0].astimezone(cst).date()
            if earliest_buy is None or buy_date < earliest_buy:
                earliest_buy = buy_date

        calendar_info: dict[str, Any] = {
            "available": False,
            "coverage_complete": False,
            "source": "",
            "status": "unavailable",
            "skipped": False,
            "skip_reason": None,
        }
        calendar_dates: set[str] = set()
        if earliest_buy is not None:
            try:
                cal_result = self._service.provider.bars.get_trade_calendar(
                    earliest_buy.isoformat(), trade_date
                )
            except Exception as exc:  # noqa: BLE001 — fail-closed 不退出
                cal_result = None
                calendar_info["skip_reason"] = f"{type(exc).__name__}: {exc}"
            if cal_result is not None:
                calendar_info.update(inspect_trade_calendar_result(cal_result))
                calendar_dates = set(calendar_info.pop("dates", set()) or set())
        usable = bool(
            calendar_info.get("available") and calendar_info.get("coverage_complete")
        )
        if not usable:
            calendar_info["skipped"] = True
            if not calendar_info.get("skip_reason"):
                if not calendar_info.get("available"):
                    calendar_info["skip_reason"] = "calendar_unavailable"
                else:
                    calendar_info["skip_reason"] = "coverage_incomplete"
            self._last_time_stop_report = {
                "calendar": calendar_info,
                "details": details,
            }
            return result

        for symbol, lot in lots_by_symbol.items():
            entry_time, trigger_code, buy_trade = lot
            extra = (
                buy_trade.extra
                if isinstance(getattr(buy_trade, "extra", None), dict)
                else {}
            )
            thesis = extra.get("entry_thesis") if isinstance(extra, dict) else None
            effective_stop_days = 0
            horizon_source = "group_policy"
            if isinstance(thesis, dict):
                try:
                    thesis_days = int(thesis.get("effective_horizon_days") or 0)
                except (TypeError, ValueError):
                    thesis_days = 0
                if thesis_days > 0:
                    effective_stop_days = thesis_days
                    horizon_source = str(
                        thesis.get("effective_horizon_source") or "primary_trigger"
                    )
                    trigger_code = thesis.get("primary_trigger") or trigger_code
            if effective_stop_days <= 0 and trigger_code:
                meta = registry.get_meta(str(trigger_code))
                if meta is not None:
                    strategy_stop_days = int(getattr(meta, "time_stop_days", 0) or 0)
                    if strategy_stop_days > 0:
                        effective_stop_days = strategy_stop_days
                        horizon_source = "primary_trigger"
            if effective_stop_days <= 0:
                effective_stop_days = int(time_stop_days or 0)
                horizon_source = "group_policy"
            if effective_stop_days <= 0:
                continue
            buy_date = entry_time.astimezone(cst).date()
            holding_days = count_holding_trading_days(
                calendar_dates, buy_date.isoformat(), trade_date
            )
            details[symbol] = {
                "entry_buy_trade_id": getattr(buy_trade, "id", None),
                "primary_trigger": trigger_code,
                "effective_horizon_days": effective_stop_days,
                "effective_horizon_source": horizon_source,
                "holding_trading_days": holding_days,
                "calendar_source": calendar_info.get("source"),
                "buy_date": buy_date.isoformat(),
            }
            if holding_days >= effective_stop_days:
                result[symbol] = holding_days
        self._last_time_stop_report = {
            "calendar": calendar_info,
            "details": details,
        }
        return result

    # ---- GM symbol 转换 -----------------------------------------------------

    @staticmethod
    def from_gm_symbol(gm_symbol: str) -> str:
        """GM 格式 (SHSE.600000) → 6 位数字。"""
        if gm_symbol.startswith("SHSE."):
            return gm_symbol[5:]
        if gm_symbol.startswith("SZSE."):
            return gm_symbol[5:]
        # 尝试提取数字部分
        digits = "".join(c for c in gm_symbol if c.isdigit())
        return digits.zfill(6) if len(digits) >= 6 else ""
