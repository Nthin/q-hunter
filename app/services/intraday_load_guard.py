"""盘中负载守卫。

该模块只在内部封装 circuitbreaker 依赖，业务层只接触本模块定义的
状态、决策、指标和异常类型。
"""

from __future__ import annotations

import importlib
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from math import floor
from typing import Any

from app.core.config import settings


class IntradayLoadState(str, Enum):
    closed = "closed"
    open = "open"
    half_open = "half_open"


class IntradayLoadMode(str, Enum):
    normal = "normal"
    probe = "probe"
    protective_exit_only = "protective_exit_only"


class CycleDeadlineExceeded(TimeoutError):
    """本轮盘中执行超过预留收尾时间。"""


class IntradayCycleOverloadError(RuntimeError):
    """盘中周期负载超限。"""


@dataclass
class IntradayLoadDecision:
    state: IntradayLoadState
    mode: IntradayLoadMode
    reason: str
    candidate_budget: int
    candidate_count_before_budget: int = 0
    candidate_count_after_budget: int = 0
    priority_count_before_budget: int = 0
    priority_count_after_budget: int = 0
    load_shed_applied: bool = False
    disabled_data_lanes: tuple[str, ...] = ()
    protective_exit_only: bool = False
    partial_evaluation: bool = False
    partial_evaluation_reason: str = ""
    cycle_duration_seconds: float = 0.0
    cycle_lag_seconds: float = 0.0
    deadline_ratio: float = 0.0
    ewma_duration_seconds: float = 0.0
    per_symbol_eval_ms: float = 0.0
    ewma_per_symbol_eval_ms: float = 0.0


@dataclass
class IntradayLoadMetrics:
    session_id: int
    interval_seconds: int
    now_cst: datetime
    cycle_duration_seconds: float
    cycle_lag_seconds: float
    deadline_ratio: float
    ewma_duration_seconds: float
    per_symbol_eval_ms: float
    ewma_per_symbol_eval_ms: float
    candidate_budget: int
    candidate_count_before_budget: int
    candidate_count_after_budget: int
    load_shed_applied: bool
    disabled_data_lanes: tuple[str, ...] = ()
    partial_evaluation: bool = False
    partial_evaluation_reason: str = ""
    provider_timeout: bool = False
    cycle_start_at: datetime | None = None
    cycle_completed_at: datetime | None = None


class CircuitBreakerAdapter:
    """对 circuitbreaker 的薄封装。"""

    def __init__(self, *, fail_max: int, reset_timeout_seconds: int, name: str) -> None:
        circuitbreaker_module = importlib.import_module("circuitbreaker")

        self._circuitbreaker = circuitbreaker_module
        self._breaker = circuitbreaker_module.CircuitBreaker(
            failure_threshold=fail_max,
            recovery_timeout=reset_timeout_seconds,
            expected_exception=IntradayCycleOverloadError,
            name=name,
        )

    @property
    def closed(self) -> bool:
        return self._breaker.closed

    @property
    def opened(self) -> bool:
        return self._breaker.opened

    @property
    def state(self) -> str:
        return self._breaker.state

    def record_failure(self, reason: str) -> None:
        """记录一次业务失败，让 breaker 按第三方状态机推进。"""

        def _fail() -> None:
            raise IntradayCycleOverloadError(reason)

        wrapped = self._breaker.decorate(_fail)
        try:
            wrapped()
        except (
            IntradayCycleOverloadError,
            self._circuitbreaker.CircuitBreakerError,
        ):
            return

    def record_success(self) -> None:
        self._breaker.reset()


@dataclass
class IntradayLoadGuard:
    """盘中负载预算、降载与 breaker 状态管理。"""

    breaker: CircuitBreakerAdapter = field(init=False)
    _ewma_duration_seconds: float | None = field(default=None, init=False)
    _ewma_per_symbol_eval_seconds: float | None = field(default=None, init=False)
    _slow_tick_streak: int = field(default=0, init=False)
    _last_decision: IntradayLoadDecision | None = field(default=None, init=False)
    _last_metrics: IntradayLoadMetrics | None = field(default=None, init=False)
    _half_open_success_streak: int = field(default=0, init=False)
    _next_candidate_budget: int | None = field(default=None, init=False)
    _session_id: int | None = field(default=None, init=False)
    _interval_seconds: int = field(default=0, init=False)
    _tick_started_at: datetime | None = field(default=None, init=False)
    _manifest: dict[str, Any] = field(default_factory=dict, init=False)
    _worker_feedback: dict[str, Any] | None = field(default=None, init=False)
    _budget_feedback: dict[str, Any] | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self.breaker = CircuitBreakerAdapter(
            fail_max=settings.paper_trading_intraday_load_fail_max,
            reset_timeout_seconds=settings.paper_trading_intraday_load_reset_timeout_seconds,
            name="intraday-load-guard",
        )

    def record_worker_completion(
        self, receipt: dict[str, Any], duration: float, busy_slots: list[str]
    ) -> dict[str, Any]:
        """提交后才知道的调度占用：只校正扩容，不对同一轮再推进一次熔断器。"""
        planned = receipt["planned_next_candidate_budget"]
        actual = planned
        if (duration > receipt["interval_seconds"] or busy_slots) and receipt[
            "mode"
        ] == "normal":
            actual = min(planned, receipt["candidate_budget"])
        profile = {
            **receipt,
            "duration_seconds": round(duration, 4),
            "busy_slots": busy_slots,
            "next_candidate_budget": actual,
        }
        self._worker_feedback = profile if actual < planned else None
        return profile

    def begin_tick(
        self,
        session_id: int,
        interval_seconds: int,
        now_cst: datetime,
        manifest: dict[str, Any] | None,
    ) -> IntradayLoadDecision:
        self._session_id = session_id
        self._interval_seconds = max(int(interval_seconds), 1)
        self._tick_started_at = now_cst
        self._manifest = dict(manifest or {})

        self._restore_ewma_from_manifest(self._manifest)

        state = self._resolve_state()
        budget = self._compute_candidate_budget(state)
        feedback, self._worker_feedback = self._worker_feedback, None
        self._budget_feedback = None
        previous = self._manifest.get("completed_intraday_cycle") or {}
        if (
            feedback
            and state is IntradayLoadState.closed
            and feedback["cycle_id"] == previous.get("cycle_id")
            and feedback["completed_at"] == previous.get("completed_at")
            and feedback["completed_at"]
            == self._manifest.get("last_intraday_tick_completed_at")
            and not self._manifest.get("last_intraday_tick_error_type")
        ):
            budget = min(budget, self._clamp_budget(feedback["next_candidate_budget"]))
            self._next_candidate_budget = budget
            self._budget_feedback = feedback
        disabled_data_lanes = self._disabled_lanes_for_state(state)
        mode = self._mode_for_state(state)
        reason = self._reason_for_state(state, budget)

        decision = IntradayLoadDecision(
            state=state,
            mode=mode,
            reason=reason,
            candidate_budget=budget,
            load_shed_applied=state is not IntradayLoadState.closed,
            disabled_data_lanes=disabled_data_lanes,
            protective_exit_only=mode is IntradayLoadMode.protective_exit_only,
            ewma_duration_seconds=self._ewma_duration_seconds or 0.0,
            ewma_per_symbol_eval_ms=(self._ewma_per_symbol_eval_seconds or 0.0)
            * 1000.0,
        )
        self._last_decision = decision
        return decision

    def slice_candidates(
        self,
        candidates: Iterable[str],
        local_positions: dict[str, Any],
        decision: IntradayLoadDecision,
        *,
        priority_symbols: Iterable[str] = (),
    ) -> list[str]:
        """按持仓、策略优先标的、其余候选的顺序应用运行预算。

        priority 只能重排已有候选，不会扩大执行候选池；持仓始终优先于新开仓标的。
        """
        candidate_order = list(dict.fromkeys(candidates))
        candidate_set = set(candidate_order)
        positions = list(dict.fromkeys(local_positions.keys()))
        position_set = set(positions)
        priority_set = {
            symbol for symbol in priority_symbols if symbol in candidate_set
        }
        priority = [
            symbol
            for symbol in candidate_order
            if symbol in priority_set and symbol not in position_set
        ]
        remainder = [
            symbol
            for symbol in candidate_order
            if symbol not in position_set and symbol not in priority_set
        ]
        ordered = positions + priority + remainder
        before_budget = len(ordered)

        if decision.mode is IntradayLoadMode.protective_exit_only:
            sliced = positions
        else:
            budget = max(int(decision.candidate_budget), len(positions))
            sliced = (
                positions + (priority + remainder)[: max(budget - len(positions), 0)]
            )

        decision.candidate_count_before_budget = before_budget
        decision.candidate_count_after_budget = len(sliced)
        decision.priority_count_before_budget = len(priority_set)
        decision.priority_count_after_budget = len(priority_set & set(sliced))
        decision.load_shed_applied = (
            decision.load_shed_applied or decision.state is not IntradayLoadState.closed
        )
        self._last_decision = decision
        return sliced

    def should_enable_lane(
        self,
        lane_name: str,
        decision: IntradayLoadDecision,
        remaining_seconds: float,
    ) -> bool:
        if lane_name in decision.disabled_data_lanes:
            return False
        if decision.protective_exit_only and lane_name == "new_entries":
            self._disable_lane(decision, lane_name)
            return False
        if remaining_seconds <= settings.paper_trading_intraday_load_reserved_seconds:
            heavy_lanes = {
                "minute_bars",
                "sector_data",
                "dragon_tiger",
                "northbound",
                "events",
                "xueqiu_hot_stock",
                "tick_data",
                "new_entries",
            }
            if lane_name in heavy_lanes:
                self._disable_lane(decision, lane_name)
                return False
        return True

    def should_continue_candidate_loop(
        self,
        evaluated_count: int,
        remaining_seconds: float,
        *,
        has_position: bool = False,
    ) -> bool:
        _ = evaluated_count
        if has_position or (
            self._last_decision and self._last_decision.protective_exit_only
        ):
            return True
        reserve = float(settings.paper_trading_intraday_load_reserved_seconds)
        expected_symbol_seconds = self._ewma_per_symbol_eval_seconds or 0.05
        return remaining_seconds > (reserve + expected_symbol_seconds)

    def complete_tick(self, metrics: IntradayLoadMetrics) -> IntradayLoadDecision:
        self._last_metrics = metrics
        self._interval_seconds = max(int(metrics.interval_seconds), 1)
        self._tick_started_at = metrics.cycle_start_at or self._tick_started_at

        self._update_ewma(metrics)
        slow_threshold = self._interval_seconds * 0.85
        should_fail = (
            metrics.deadline_ratio > settings.paper_trading_intraday_load_overrun_ratio
            or metrics.cycle_lag_seconds > self._interval_seconds
            or metrics.partial_evaluation
            or metrics.provider_timeout
        )

        if (self._ewma_duration_seconds or 0.0) > slow_threshold:
            self._slow_tick_streak += 1
            should_fail = (
                should_fail
                or self._slow_tick_streak
                >= settings.paper_trading_intraday_load_fail_max
            )
        else:
            self._slow_tick_streak = 0

        previous_state = (
            self._last_decision.state if self._last_decision else self._resolve_state()
        )
        reason = self._reason_from_metrics(metrics, failed=should_fail)
        if should_fail:
            self._half_open_success_streak = 0
            self.breaker.record_failure(reason)
        else:
            if previous_state is IntradayLoadState.half_open:
                self._half_open_success_streak += 1
                if self._half_open_success_streak >= 2:
                    self.breaker.record_success()
            elif previous_state is IntradayLoadState.closed:
                self._half_open_success_streak = 0
                self.breaker.record_success()

        state = self._resolve_state()
        candidate_budget = self._candidate_budget_after_completion(
            state,
            metrics,
            failed=should_fail,
        )
        self._next_candidate_budget = candidate_budget
        disabled_data_lanes = tuple(
            dict.fromkeys(
                [*metrics.disabled_data_lanes, *self._disabled_lanes_for_state(state)]
            )
        )
        decision = IntradayLoadDecision(
            state=state,
            mode=self._mode_for_state(state),
            reason=reason,
            candidate_budget=metrics.candidate_budget,
            candidate_count_before_budget=metrics.candidate_count_before_budget,
            candidate_count_after_budget=metrics.candidate_count_after_budget,
            load_shed_applied=metrics.load_shed_applied
            or state is not IntradayLoadState.closed,
            disabled_data_lanes=disabled_data_lanes,
            protective_exit_only=state is IntradayLoadState.open,
            partial_evaluation=metrics.partial_evaluation,
            partial_evaluation_reason=metrics.partial_evaluation_reason,
            cycle_duration_seconds=metrics.cycle_duration_seconds,
            cycle_lag_seconds=metrics.cycle_lag_seconds,
            deadline_ratio=metrics.deadline_ratio,
            ewma_duration_seconds=self._ewma_duration_seconds
            or metrics.ewma_duration_seconds,
            per_symbol_eval_ms=metrics.per_symbol_eval_ms,
            ewma_per_symbol_eval_ms=(self._ewma_per_symbol_eval_seconds or 0.0)
            * 1000.0,
        )
        self._last_decision = decision
        return decision

    def to_manifest_patch(self) -> dict[str, Any]:
        decision = self._last_decision or IntradayLoadDecision(
            state=self._resolve_state(),
            mode=self._mode_for_state(self._resolve_state()),
            reason=self._reason_for_state(
                self._resolve_state(),
                self._compute_candidate_budget(self._resolve_state()),
            ),
            candidate_budget=self._compute_candidate_budget(self._resolve_state()),
        )
        metrics = self._last_metrics
        return {
            "intraday_load_state": decision.state.value,
            "intraday_load_mode": decision.mode.value,
            "intraday_load_reason": decision.reason,
            "cycle_duration_seconds": decision.cycle_duration_seconds
            if metrics
            else 0.0,
            "cycle_lag_seconds": decision.cycle_lag_seconds if metrics else 0.0,
            "deadline_ratio": decision.deadline_ratio if metrics else 0.0,
            "ewma_duration_seconds": decision.ewma_duration_seconds,
            "per_symbol_eval_ms": decision.per_symbol_eval_ms,
            "ewma_per_symbol_eval_ms": decision.ewma_per_symbol_eval_ms,
            "candidate_budget": decision.candidate_budget,
            "next_candidate_budget": self._next_candidate_budget,
            "previous_worker_feedback": self._budget_feedback,
            "candidate_count_before_budget": decision.candidate_count_before_budget,
            "candidate_count_after_budget": decision.candidate_count_after_budget,
            "priority_count_before_budget": decision.priority_count_before_budget,
            "priority_count_after_budget": decision.priority_count_after_budget,
            "load_shed_applied": decision.load_shed_applied,
            "disabled_data_lanes": list(decision.disabled_data_lanes),
            "partial_evaluation": decision.partial_evaluation,
            "partial_evaluation_reason": decision.partial_evaluation_reason,
        }

    def _resolve_state(self) -> IntradayLoadState:
        breaker_state = self.breaker.state
        if breaker_state == "half_open":
            return IntradayLoadState.half_open
        if breaker_state == "open":
            return IntradayLoadState.open
        return IntradayLoadState.closed

    def _mode_for_state(self, state: IntradayLoadState) -> IntradayLoadMode:
        if state is IntradayLoadState.open:
            return IntradayLoadMode.protective_exit_only
        if state is IntradayLoadState.half_open:
            return IntradayLoadMode.probe
        return IntradayLoadMode.normal

    def _disabled_lanes_for_state(self, state: IntradayLoadState) -> tuple[str, ...]:
        if state is IntradayLoadState.open:
            return (
                "minute_bars",
                "sector_data",
                "dragon_tiger",
                "northbound",
                "events",
                "xueqiu_hot_stock",
                "tick_data",
                "new_entries",
            )
        if state is IntradayLoadState.half_open:
            return (
                "minute_bars",
                "sector_data",
                "dragon_tiger",
                "northbound",
                "events",
                "xueqiu_hot_stock",
                "tick_data",
            )
        return ()

    def _disable_lane(self, decision: IntradayLoadDecision, lane_name: str) -> None:
        decision.disabled_data_lanes = tuple(
            dict.fromkeys([*decision.disabled_data_lanes, lane_name])
        )
        decision.load_shed_applied = True
        self._last_decision = decision

    def _compute_candidate_budget(self, state: IntradayLoadState) -> int:
        min_budget = max(1, settings.paper_trading_intraday_load_min_candidate_budget)
        if state is IntradayLoadState.open:
            return 0
        if state is IntradayLoadState.half_open:
            return max(
                1, settings.paper_trading_intraday_load_half_open_candidate_budget
            )

        if self._next_candidate_budget is not None and self._next_candidate_budget > 0:
            return self._clamp_budget(self._next_candidate_budget)
        estimated = self._estimated_candidate_budget()
        if estimated > 0:
            return self._clamp_budget(estimated)
        return min_budget

    def _estimated_candidate_budget(self) -> int:
        per_symbol_seconds = self._ewma_per_symbol_eval_seconds
        if not per_symbol_seconds or per_symbol_seconds <= 0:
            return 0
        usable_seconds = max(
            self._interval_seconds
            - settings.paper_trading_intraday_load_reserved_seconds,
            1,
        )
        target_seconds = self._interval_seconds * (
            settings.paper_trading_intraday_load_target_ratio
        )
        target_seconds = max(1.0, min(float(target_seconds), float(usable_seconds)))
        return floor(target_seconds / per_symbol_seconds)

    def _clamp_budget(self, budget: int) -> int:
        upper = max(
            settings.paper_trading_intraday_load_min_candidate_budget,
            settings.paper_trading_intraday_runtime_candidate_limit,
        )
        return max(
            settings.paper_trading_intraday_load_min_candidate_budget,
            min(int(budget), upper),
        )

    def _reason_for_state(self, state: IntradayLoadState, budget: int) -> str:
        if state is IntradayLoadState.open:
            return "breaker open: protective exit only"
        if state is IntradayLoadState.half_open:
            return f"breaker half-open: probe budget={budget}"
        return f"normal budget={budget}"

    def _reason_from_metrics(
        self, metrics: IntradayLoadMetrics, *, failed: bool
    ) -> str:
        if failed:
            if metrics.provider_timeout:
                return "provider timeout"
            if metrics.partial_evaluation:
                return metrics.partial_evaluation_reason or "partial evaluation"
            if metrics.cycle_lag_seconds > self._interval_seconds:
                return "cycle lag exceeded interval"
            if (
                metrics.deadline_ratio
                > settings.paper_trading_intraday_load_overrun_ratio
            ):
                return "deadline ratio exceeded overrun threshold"
            return "ewma duration over threshold"
        return "tick completed successfully"

    def _restore_ewma_from_manifest(self, manifest: dict[str, Any]) -> None:
        ewma_duration = manifest.get("ewma_duration_seconds")
        if isinstance(ewma_duration, (int, float)) and ewma_duration > 0:
            self._ewma_duration_seconds = float(ewma_duration)

        runtime_candidate_count = manifest.get("runtime_candidate_count")
        candidate_count_after_budget = manifest.get("candidate_count_after_budget")
        partial_evaluation = manifest.get("partial_evaluation")
        restore_per_symbol_ewma = not bool(partial_evaluation)
        if (
            isinstance(runtime_candidate_count, (int, float))
            and runtime_candidate_count <= 0
        ):
            restore_per_symbol_ewma = False
        if (
            isinstance(candidate_count_after_budget, (int, float))
            and candidate_count_after_budget <= 0
        ):
            restore_per_symbol_ewma = False

        ewma_per_symbol_ms = manifest.get("ewma_per_symbol_eval_ms")
        if (
            restore_per_symbol_ewma
            and isinstance(ewma_per_symbol_ms, (int, float))
            and ewma_per_symbol_ms > 0
        ):
            self._ewma_per_symbol_eval_seconds = float(ewma_per_symbol_ms) / 1000.0
        else:
            self._ewma_per_symbol_eval_seconds = None

        # 部分评估会高估单票耗时，但 complete_tick 已按失败策略折半。
        # 不再因丢弃均值一并丢弃明确的下一预算，也不把旧起始预算当成下一预算。
        restored_budget = manifest.get("next_candidate_budget")
        if restored_budget is None and restore_per_symbol_ewma:
            restored_budget = manifest.get("candidate_budget")
        if isinstance(restored_budget, (int, float)) and restored_budget > 0:
            self._next_candidate_budget = self._clamp_budget(int(restored_budget))
        else:
            self._next_candidate_budget = None

    def _update_ewma(self, metrics: IntradayLoadMetrics) -> None:
        alpha = settings.paper_trading_intraday_load_ewma_alpha
        self._ewma_duration_seconds = self._ewma_value(
            self._ewma_duration_seconds, metrics.cycle_duration_seconds, alpha
        )
        self._ewma_per_symbol_eval_seconds = self._ewma_value(
            self._ewma_per_symbol_eval_seconds,
            metrics.per_symbol_eval_ms / 1000.0,
            alpha,
        )

    def _update_candidate_budget(
        self, metrics: IntradayLoadMetrics, *, failed: bool
    ) -> int:
        if failed:
            budget = max(
                settings.paper_trading_intraday_load_min_candidate_budget,
                metrics.candidate_budget // 2,
            )
        else:
            budget = metrics.candidate_budget + 50
        return self._clamp_budget(budget)

    def _candidate_budget_after_completion(
        self,
        state: IntradayLoadState,
        metrics: IntradayLoadMetrics,
        *,
        failed: bool,
    ) -> int:
        if state is IntradayLoadState.open:
            return 0
        if state is IntradayLoadState.half_open:
            return max(
                1, settings.paper_trading_intraday_load_half_open_candidate_budget
            )
        return self._update_candidate_budget(metrics, failed=failed)

    @staticmethod
    def _ewma_value(previous: float | None, current: float, alpha: float) -> float:
        if current <= 0:
            return previous or 0.0
        if previous is None:
            return float(current)
        return (alpha * float(current)) + ((1.0 - alpha) * previous)
