from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from app.db.models import PaperTradingSession
from app.services import paper_trading_scheduler as scheduler_module
from app.services.paper_trading_scheduler import PaperTradingScheduler


def test_get_runtime_status_exposes_tick_stuck_metadata():
    scheduler = PaperTradingScheduler()
    now_cst = datetime.now(ZoneInfo("Asia/Shanghai"))
    scheduler._tick_in_progress = True
    scheduler._tick_started_at = now_cst - timedelta(minutes=5)
    scheduler._tick_completed_at = now_cst - timedelta(minutes=10)
    scheduler._current_runtime_phase = lambda now: "intraday_active"

    status = scheduler.get_runtime_status()

    assert status["tick_in_progress"] is True
    assert status["tick_stuck"] is True
    assert status["last_tick_started_at"] == scheduler._tick_started_at.isoformat()
    assert status["last_tick_completed_at"] == scheduler._tick_completed_at.isoformat()


def test_get_runtime_status_uses_intraday_future_snapshot_once():
    class _ProbeFuture:
        def done(self):
            return False

    class _ProbeScheduler(PaperTradingScheduler):
        def __init__(self):
            super().__init__()
            object.__setattr__(self, "_future_access_count", 0)
            object.__setattr__(self, "_future_probe", _ProbeFuture())

        def __getattribute__(self, name):
            if name == "_intraday_future":
                count = object.__getattribute__(self, "_future_access_count")
                object.__setattr__(self, "_future_access_count", count + 1)
                if count == 0:
                    return object.__getattribute__(self, "_future_probe")
                return None
            return object.__getattribute__(self, name)

        def _refresh_intraday_worker_state(self, now_cst):
            return None

        def _current_runtime_phase(self, now_cst):
            return "intraday_active"

    scheduler = _ProbeScheduler()

    status = scheduler.get_runtime_status()

    assert status["intraday_worker_running"] is True
    assert object.__getattribute__(scheduler, "_future_access_count") == 1


def _make_blocking_intraday_scheduler(monkeypatch):
    scheduler = PaperTradingScheduler()
    started = threading.Event()
    release = threading.Event()
    call_count = {"value": 0}
    fixed_now = datetime.now(ZoneInfo("Asia/Shanghai")).replace(second=0, microsecond=0)
    session = SimpleNamespace(
        id=1,
        status="active",
        created_at=fixed_now,
    )

    class _FakeQuery:
        def filter(self, *args, **kwargs):
            return self

        def order_by(self, *args, **kwargs):
            return self

        def all(self):
            return [session]

    class _FakeDB:
        def query(self, model):
            if model is PaperTradingSession:
                return _FakeQuery()
            return _FakeQuery()

        def rollback(self):
            pass

        def close(self):
            pass

    class _BlockingService:
        def __init__(self, db):
            self.db = db

        def execute_intraday(self, session_id, now_cst=None):
            call_count["value"] += 1
            started.set()
            release.wait(timeout=2)

        def predownload_minute_bars_for_session(self, session_id, trade_date):
            pass

    monkeypatch.setattr(scheduler_module, "SessionLocal", lambda: _FakeDB())
    monkeypatch.setattr(scheduler_module, "PaperTradingService", _BlockingService)
    monkeypatch.setattr(scheduler, "_recover_missed", lambda: None)
    monkeypatch.setattr(
        scheduler, "_current_runtime_phase", lambda now: "intraday_active"
    )

    return scheduler, fixed_now, started, release, call_count


def test_intraday_execution_returns_while_worker_is_blocked(monkeypatch):
    scheduler, fixed_now, started, release, call_count = (
        _make_blocking_intraday_scheduler(monkeypatch)
    )

    worker = threading.Thread(
        target=scheduler._execute_active_sessions_intraday, args=(fixed_now,)
    )
    worker.start()

    assert started.wait(timeout=1) is True
    worker.join(timeout=0.2)
    assert worker.is_alive() is False

    status = scheduler.get_runtime_status()
    assert status["intraday_worker_running"] is True
    assert status["intraday_worker_stuck"] is False
    assert status["last_intraday_worker_started_at"] is not None
    assert status["last_intraday_worker_completed_at"] is None
    assert call_count["value"] == 1

    release.set()
    deadline = time.time() + 2
    while (
        scheduler.get_runtime_status()["intraday_worker_running"]
        and time.time() < deadline
    ):
        time.sleep(0.01)

    assert scheduler.get_runtime_status()["intraday_worker_running"] is False


def test_intraday_execution_does_not_resubmit_while_worker_running(monkeypatch):
    scheduler, fixed_now, started, release, call_count = (
        _make_blocking_intraday_scheduler(monkeypatch)
    )

    worker = threading.Thread(
        target=scheduler._execute_active_sessions_intraday, args=(fixed_now,)
    )
    worker.start()

    assert started.wait(timeout=1) is True
    worker.join(timeout=0.2)
    assert worker.is_alive() is False

    scheduler._execute_active_sessions_intraday(fixed_now)

    assert call_count["value"] == 1
    assert scheduler.get_runtime_status()["intraday_worker_running"] is True

    release.set()
    deadline = time.time() + 2
    while (
        scheduler.get_runtime_status()["intraday_worker_running"]
        and time.time() < deadline
    ):
        time.sleep(0.01)


def test_intraday_execution_can_resubmit_after_worker_completes(monkeypatch):
    scheduler, fixed_now, started, release, call_count = (
        _make_blocking_intraday_scheduler(monkeypatch)
    )

    worker = threading.Thread(
        target=scheduler._execute_active_sessions_intraday, args=(fixed_now,)
    )
    worker.start()

    assert started.wait(timeout=1) is True
    worker.join(timeout=0.2)
    assert worker.is_alive() is False

    release.set()
    deadline = time.time() + 2
    while (
        scheduler.get_runtime_status()["intraday_worker_running"]
        and time.time() < deadline
    ):
        time.sleep(0.01)

    assert scheduler.get_runtime_status()["intraday_worker_running"] is False

    later_now = fixed_now + timedelta(minutes=1)
    scheduler._execute_active_sessions_intraday(later_now)

    assert call_count["value"] == 2
