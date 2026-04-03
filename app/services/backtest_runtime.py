"""回测后台运行时。

使用独立进程池承接回测任务，避免 API 请求线程被长任务占满。
"""
from __future__ import annotations

import logging
import multiprocessing
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime, timezone
from threading import Lock
from typing import Any

from app.db.engine import SessionLocal
from app.db.models import BacktestRun

logger = logging.getLogger("backtest.runtime")

_DEFAULT_MAX_WORKERS = 1
_RUNTIME: BacktestRuntime | None = None
_RUNTIME_LOCK = Lock()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _run_backtest_job(payload: dict[str, Any]) -> None:
    from app.services.backtest_service import BacktestEngine

    db = SessionLocal()
    try:
        engine = BacktestEngine(db=db)
        engine.run_backtest(
            group_id=int(payload["group_id"]),
            start_date=str(payload["start_date"]),
            end_date=str(payload["end_date"]),
            initial_cash=float(payload["initial_cash"]),
            run_id=int(payload["run_id"]),
            universe=payload.get("universe"),
        )
    finally:
        db.close()


def _mark_run_failed_if_needed(run_id: int, error_message: str) -> None:
    db = SessionLocal()
    try:
        run = db.get(BacktestRun, run_id)
        if run is None or run.status in ("completed", "failed"):
            return
        run.status = "failed"
        run.stage = "failed"
        run.error_message = error_message
        run.finished_at = _utc_now()
        db.commit()
    finally:
        db.close()


def _reconcile_stale_runs() -> None:
    db = SessionLocal()
    try:
        stale_runs = (
            db.query(BacktestRun)
            .filter(BacktestRun.status.in_(("pending", "running")))
            .filter(BacktestRun.finished_at.is_(None))
            .all()
        )
        if not stale_runs:
            return

        finished_at = _utc_now()
        for run in stale_runs:
            run.status = "failed"
            run.stage = "failed"
            run.error_message = "回测任务已中断：服务重启后运行时上下文丢失"
            run.finished_at = finished_at
        db.commit()
    finally:
        db.close()


class BacktestRuntime:
    """进程级回测任务运行时。"""

    def __init__(self, max_workers: int = _DEFAULT_MAX_WORKERS) -> None:
        self._max_workers = max(1, int(max_workers))
        self._executor = self._create_executor()
        self._futures: dict[int, Future[None]] = {}
        self._lock = Lock()

    def enqueue(
            self,
            *,
            run_id: int,
            group_id: int,
            start_date: str,
            end_date: str,
            initial_cash: float,
            universe: dict[str, Any] | None,
    ) -> None:
        payload = {
            "run_id": run_id,
            "group_id": group_id,
            "start_date": start_date,
            "end_date": end_date,
            "initial_cash": initial_cash,
            "universe": universe,
        }
        try:
            future = self._submit_with_recovery(payload)
        except Exception as exc:
            _mark_run_failed_if_needed(run_id,
                                       f"回测任务入队失败 | run_id={run_id} | error={type(exc).__name__}: {exc}")
            raise

        with self._lock:
            self._futures[run_id] = future
        future.add_done_callback(lambda completed, rid=run_id: self._handle_done(rid, completed))

    def shutdown(self, wait: bool = False) -> None:
        self._executor.shutdown(wait=wait, cancel_futures=False)

    def _create_executor(self) -> ProcessPoolExecutor:
        return ProcessPoolExecutor(
            max_workers=self._max_workers,
            mp_context=multiprocessing.get_context("spawn"),
        )

    def _submit_with_recovery(self, payload: dict[str, Any]) -> Future[None]:
        try:
            return self._executor.submit(_run_backtest_job, payload)
        except BrokenProcessPool:
            logger.exception("回测进程池已损坏，准备重建后重试")
            with self._lock:
                self._executor.shutdown(wait=False, cancel_futures=False)
                self._executor = self._create_executor()
            return self._executor.submit(_run_backtest_job, payload)

    def _handle_done(self, run_id: int, future: Future[None]) -> None:
        with self._lock:
            self._futures.pop(run_id, None)

        exc = future.exception()
        if exc is None:
            return

        logger.exception("回测后台任务异常 | run_id=%s", run_id, exc_info=exc)
        _mark_run_failed_if_needed(
            run_id,
            f"回测后台任务异常 | run_id={run_id} | error={type(exc).__name__}: {exc}",
        )


def start_backtest_runtime(max_workers: int = _DEFAULT_MAX_WORKERS) -> BacktestRuntime:
    global _RUNTIME
    with _RUNTIME_LOCK:
        _reconcile_stale_runs()
        if _RUNTIME is None:
            _RUNTIME = BacktestRuntime(max_workers=max_workers)
        return _RUNTIME


def get_backtest_runtime() -> BacktestRuntime:
    global _RUNTIME
    with _RUNTIME_LOCK:
        if _RUNTIME is None:
            _RUNTIME = BacktestRuntime()
        return _RUNTIME


def enqueue_backtest_run(
        *,
        run_id: int,
        group_id: int,
        start_date: str,
        end_date: str,
        initial_cash: float,
        universe: dict[str, Any] | None,
) -> None:
    runtime = get_backtest_runtime()
    runtime.enqueue(
        run_id=run_id,
        group_id=group_id,
        start_date=start_date,
        end_date=end_date,
        initial_cash=initial_cash,
        universe=universe,
    )


def shutdown_backtest_runtime(wait: bool = False) -> None:
    global _RUNTIME
    with _RUNTIME_LOCK:
        runtime = _RUNTIME
        _RUNTIME = None
    if runtime is not None:
        runtime.shutdown(wait=wait)
