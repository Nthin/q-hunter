from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, cast

from app.core.config import settings
from app.schemas.realtime import (
    RealtimeCycleResult,
    RealtimeCycleSkippedSymbol,
    RealtimeCycleStatus,
    RealtimeLoopState,
    RunOnceResponse,
)
from app.services.data_ingest import (
    NormalizedTick,
    NormalizedWindow,
    build_tumbling_windows_from_ticks,
)
from app.services.orchestration_service import OrchestrationService
from app.services.pipeline_runner import run_realtime_pipeline
from app.services.realtime_market_data_service import (
    RealtimeMarketDataService,
    RealtimeProviderConfigError,
    RealtimeProviderPayloadError,
    RealtimeProviderRecordError,
)


class RealtimeLoopConflictError(RuntimeError):
    pass


class RealtimeLoopConfigError(RuntimeError):
    pass


@dataclass(slots=True)
class _CycleOutcome:
    polled_symbols: list[str]
    accepted_symbols: list[str]
    skipped_symbols: list[RealtimeCycleSkippedSymbol]
    accepted_tick_count: int
    closed_windows: list[NormalizedWindow]
    pipeline_result: dict[str, Any] | None
    downstream_failed_events: int
    orchestration_runs: int
    execution_runs: int
    processed_window_max_end_ts: int | None
    error: str | None
    cycle_status: RealtimeCycleStatus


class RealtimeLoopService:
    def __init__(self) -> None:
        self._state_lock = threading.Lock()
        self._cycle_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._loop_thread: threading.Thread | None = None
        self._orchestration_service = OrchestrationService()
        self._tick_buffers: dict[str, dict[int, NormalizedTick]] = {}
        self._processed_window_keys: set[tuple[str, int, int]] = set()
        self._state = RealtimeLoopState(
            enabled=settings.realtime_loop_enabled,
            source_type=settings.realtime_source_type,
            symbols=_parse_symbols_csv(settings.realtime_symbols),
            is_running=False,
            is_cycle_running=False,
        )

    def get_state(self) -> RealtimeLoopState:
        with self._state_lock:
            self._state.enabled = settings.realtime_loop_enabled
            self._state.source_type = settings.realtime_source_type
            self._state.symbols = _parse_symbols_csv(settings.realtime_symbols)
            self._state.is_running = self._loop_thread is not None and self._loop_thread.is_alive()
            self._state.is_cycle_running = self._cycle_lock.locked()
            return self._state.model_copy(deep=True)

    def start(self) -> RealtimeLoopState:
        self._ensure_enabled()
        try:
            RealtimeMarketDataService()
        except RealtimeProviderConfigError as exc:
            raise RealtimeLoopConfigError(str(exc)) from exc
        with self._state_lock:
            if self._loop_thread is not None and self._loop_thread.is_alive():
                return self._snapshot_state_locked(is_cycle_running=self._cycle_lock.locked())
            self._stop_event.clear()
            thread = threading.Thread(target=self._background_loop, daemon=True)
            self._loop_thread = thread
            self._state.is_running = True
            thread.start()
        return self.get_state()

    def stop(self) -> RealtimeLoopState:
        self._stop_event.set()
        thread = self._loop_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=0.1)
        return self.get_state()

    def run_once(self) -> RunOnceResponse:
        self._ensure_enabled()
        if not self._cycle_lock.acquire(blocking=False):
            raise RealtimeLoopConflictError("realtime cycle is already running")

        started_at = _utcnow_text()
        self._set_cycle_state(is_running=True, started_at=started_at, error=None)
        outcome: _CycleOutcome | None = None
        cycle_result: RealtimeCycleResult | None = None
        final_state: RealtimeLoopState | None = None
        try:
            outcome = self._run_once_core()
            self._apply_outcome(outcome)
            cycle_result = RealtimeCycleResult(
                source_type=settings.realtime_source_type,
                polled_symbols=outcome.polled_symbols,
                accepted_symbols=outcome.accepted_symbols,
                skipped_symbols=outcome.skipped_symbols,
                ticks=outcome.accepted_tick_count,
                windows=len(outcome.closed_windows),
                candidates=(outcome.pipeline_result or {}).get("candidates", 0)
                if outcome.pipeline_result is not None
                else 0,
                inserted_events=(outcome.pipeline_result or {}).get("inserted_events", 0)
                if outcome.pipeline_result is not None
                else 0,
                orchestration_runs=outcome.orchestration_runs,
                execution_runs=outcome.execution_runs,
                downstream_failed_events=outcome.downstream_failed_events,
                cycle_status=outcome.cycle_status,
                error=outcome.error,
            )
            with self._state_lock:
                final_state = self._snapshot_state_locked(is_cycle_running=False)
        finally:
            finished_at = _utcnow_text()
            self._set_cycle_state(is_running=False, finished_at=finished_at)
            if final_state is None:
                with self._state_lock:
                    final_state = self._snapshot_state_locked(is_cycle_running=False)
            self._cycle_lock.release()
            if self._stop_event.is_set() and self._loop_thread is not None and not self._loop_thread.is_alive():
                self._loop_thread = None
        if outcome is None or cycle_result is None or final_state is None:
            raise RuntimeError("realtime cycle did not produce a result")
        return RunOnceResponse(state=final_state, cycle_result=cycle_result)

    def _background_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    self.run_once()
                except RealtimeLoopConfigError:
                    break
                except RealtimeLoopConflictError:
                    pass
                wait_seconds = max(int(settings.realtime_poll_interval_seconds), 1)
                if self._stop_event.wait(wait_seconds):
                    break
        finally:
            with self._state_lock:
                self._state.is_running = False
                self._state.is_cycle_running = False
            self._loop_thread = None

    def _run_once_core(self) -> _CycleOutcome:
        try:
            provider = RealtimeMarketDataService()
        except RealtimeProviderConfigError as exc:
            raise RealtimeLoopConfigError(str(exc)) from exc

        polled_symbols = provider.symbols
        accepted_symbols: list[str] = []
        skipped_symbols: list[RealtimeCycleSkippedSymbol] = []
        accepted_tick_count = 0
        staged_ticks: dict[str, dict[int, NormalizedTick]] = {}

        for symbol in polled_symbols:
            try:
                snapshot = provider.fetch_quote_snapshot(symbol)
                tick = provider.to_normalized_tick(snapshot)
            except RealtimeProviderPayloadError as exc:
                return _CycleOutcome(
                    polled_symbols=polled_symbols,
                    accepted_symbols=accepted_symbols,
                    skipped_symbols=skipped_symbols,
                    accepted_tick_count=accepted_tick_count,
                    closed_windows=[],
                    pipeline_result=None,
                    downstream_failed_events=0,
                    orchestration_runs=0,
                    execution_runs=0,
                    processed_window_max_end_ts=None,
                    error=str(exc),
                    cycle_status="failed",
                )
            except RealtimeProviderRecordError as exc:
                skipped_symbols.append(RealtimeCycleSkippedSymbol(symbol=symbol, reason=str(exc)))
                continue

            accepted_symbols.append(symbol)
            accepted_tick_count += 1
            staged_ticks.setdefault(symbol, {})[tick.ts] = tick

        for symbol, tick_map in staged_ticks.items():
            buffer = self._tick_buffers.setdefault(symbol, {})
            buffer.update(tick_map)

        closed_windows = self._collect_closed_windows()
        if not closed_windows:
            cycle_status = _resolve_cycle_status(
                polled_symbols=polled_symbols,
                accepted_symbols=accepted_symbols,
                skipped_symbols=skipped_symbols,
                downstream_failed_events=0,
                has_closed_windows=False,
                pipeline_ran=False,
                pipeline_failed=False,
            )
            return _CycleOutcome(
                polled_symbols=polled_symbols,
                accepted_symbols=accepted_symbols,
                skipped_symbols=skipped_symbols,
                accepted_tick_count=accepted_tick_count,
                closed_windows=[],
                pipeline_result=None,
                downstream_failed_events=0,
                orchestration_runs=0,
                execution_runs=0,
                processed_window_max_end_ts=None,
                error=None,
                cycle_status=cycle_status,
            )

        try:
            pipeline_result = run_realtime_pipeline(closed_windows)
        except Exception as exc:
            return _CycleOutcome(
                polled_symbols=polled_symbols,
                accepted_symbols=accepted_symbols,
                skipped_symbols=skipped_symbols,
                accepted_tick_count=accepted_tick_count,
                closed_windows=closed_windows,
                pipeline_result=None,
                downstream_failed_events=0,
                orchestration_runs=0,
                execution_runs=0,
                processed_window_max_end_ts=None,
                error=str(exc),
                cycle_status="failed",
            )

        max_end_by_symbol: dict[str, int] = {}
        for window in closed_windows:
            key = (window.symbol, window.start_ts, window.end_ts)
            self._processed_window_keys.add(key)
            max_end_by_symbol[window.symbol] = max(
                max_end_by_symbol.get(window.symbol, 0), window.end_ts
            )
        self._cleanup_buffers(max_end_by_symbol)
        processed_window_max_end_ts = max(max_end_by_symbol.values()) if max_end_by_symbol else None

        orchestration_runs = 0
        execution_runs = 0
        downstream_failed_events = 0
        if settings.realtime_auto_orchestration_enabled:
            inserted_event_ids = pipeline_result.get("inserted_event_ids")
            if not isinstance(inserted_event_ids, list):
                inserted_event_ids = []
            for event_id in cast(list[int], inserted_event_ids):
                try:
                    result = self._orchestration_service.run_from_event_realtime_auto(
                        event_id=event_id
                    )
                except Exception:
                    downstream_failed_events += 1
                    continue

                if result is None:
                    downstream_failed_events += 1
                    continue
                if result.downstream_failed:
                    downstream_failed_events += 1
                orchestration_runs += 1 if result.orchestration_created else 0
                execution_runs += 1 if result.execution_created else 0

        cycle_status = _resolve_cycle_status(
            polled_symbols=polled_symbols,
            accepted_symbols=accepted_symbols,
            skipped_symbols=skipped_symbols,
            downstream_failed_events=downstream_failed_events,
            has_closed_windows=True,
            pipeline_ran=True,
            pipeline_failed=False,
        )

        return _CycleOutcome(
            polled_symbols=polled_symbols,
            accepted_symbols=accepted_symbols,
            skipped_symbols=skipped_symbols,
            accepted_tick_count=accepted_tick_count,
            closed_windows=closed_windows,
            pipeline_result=pipeline_result,
            downstream_failed_events=downstream_failed_events,
            orchestration_runs=orchestration_runs,
            execution_runs=execution_runs,
            processed_window_max_end_ts=processed_window_max_end_ts,
            error=None,
            cycle_status=cycle_status,
        )

    def _collect_closed_windows(self) -> list[NormalizedWindow]:
        all_ticks: list[NormalizedTick] = []
        for symbol in sorted(self._tick_buffers):
            all_ticks.extend(sorted(self._tick_buffers[symbol].values(), key=lambda item: item.ts))

        windows = build_tumbling_windows_from_ticks(all_ticks=all_ticks, window_size=120)
        return [window for window in windows if not self._is_window_processed(window)]

    def _is_window_processed(self, window: NormalizedWindow) -> bool:
        return (window.symbol, window.start_ts, window.end_ts) in self._processed_window_keys

    def _cleanup_buffers(self, max_end_by_symbol: dict[str, int]) -> None:
        for symbol, max_end in max_end_by_symbol.items():
            buffer = self._tick_buffers.get(symbol)
            if not buffer:
                continue
            stale_keys = [ts for ts in buffer if ts < max_end]
            for ts in stale_keys:
                buffer.pop(ts, None)
            if not buffer:
                self._tick_buffers.pop(symbol, None)

    def _apply_outcome(self, outcome: _CycleOutcome) -> None:
        stats = {
            "polled_symbols": len(outcome.polled_symbols),
            "accepted_symbols": len(outcome.accepted_symbols),
            "skipped_symbols": [item.symbol for item in outcome.skipped_symbols],
            "ticks": outcome.accepted_tick_count,
            "windows": len(outcome.closed_windows),
            "candidates": (outcome.pipeline_result or {}).get("candidates", 0)
            if outcome.pipeline_result is not None
            else 0,
            "inserted_events": (outcome.pipeline_result or {}).get("inserted_events", 0)
            if outcome.pipeline_result is not None
            else 0,
            "orchestration_runs": outcome.orchestration_runs,
            "execution_runs": outcome.execution_runs,
            "downstream_failed_events": outcome.downstream_failed_events,
            "cycle_status": outcome.cycle_status,
        }
        with self._state_lock:
            self._state.last_cycle_stats = stats
            self._state.last_error = outcome.error
            if outcome.error is None:
                self._state.last_success_at = _utcnow_text()
            if outcome.processed_window_max_end_ts is not None:
                self._state.last_processed_window_end_ts = outcome.processed_window_max_end_ts

    def _set_cycle_state(
        self,
        *,
        is_running: bool,
        started_at: str | None = None,
        finished_at: str | None = None,
        error: str | None = None,
    ) -> None:
        with self._state_lock:
            self._state.is_cycle_running = is_running
            if started_at is not None:
                self._state.last_cycle_started_at = started_at
            if finished_at is not None:
                self._state.last_cycle_finished_at = finished_at
            if error is not None:
                self._state.last_error = error

    def _snapshot_state_locked(self, *, is_cycle_running: bool) -> RealtimeLoopState:
        self._state.enabled = settings.realtime_loop_enabled
        self._state.source_type = settings.realtime_source_type
        self._state.symbols = _parse_symbols_csv(settings.realtime_symbols)
        self._state.is_running = self._loop_thread is not None and self._loop_thread.is_alive()
        self._state.is_cycle_running = is_cycle_running
        return self._state.model_copy(deep=True)

    def _is_running(self) -> bool:
        return self._loop_thread is not None and self._loop_thread.is_alive()

    def _ensure_enabled(self) -> None:
        if not settings.realtime_loop_enabled:
            raise RealtimeLoopConfigError("realtime loop is disabled")


def _parse_symbols_csv(raw: str | None) -> list[str]:
    if raw is None:
        return []
    symbols: list[str] = []
    seen: set[str] = set()
    for item in raw.split(","):
        symbol = item.strip()
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        symbols.append(symbol)
    return symbols


def _resolve_cycle_status(
    *,
    polled_symbols: list[str],
    accepted_symbols: list[str],
    skipped_symbols: list[RealtimeCycleSkippedSymbol],
    downstream_failed_events: int,
    has_closed_windows: bool,
    pipeline_ran: bool,
    pipeline_failed: bool,
) -> RealtimeCycleStatus:
    if pipeline_failed:
        return "failed"
    if not has_closed_windows:
        if accepted_symbols and not skipped_symbols and polled_symbols:
            return "no_closed_window"
        return "partial_success" if skipped_symbols or not accepted_symbols else "no_closed_window"
    if downstream_failed_events > 0 or skipped_symbols:
        return "partial_success"
    if pipeline_ran and accepted_symbols:
        return "success"
    return "partial_success"


def _utcnow_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


realtime_loop_service = RealtimeLoopService()
