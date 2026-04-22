from __future__ import annotations

from types import SimpleNamespace

from app.api import router as api_router_module


def test_get_system_config_exposes_paper_trading_tick_fields(monkeypatch):
    scheduler = SimpleNamespace(
        is_running=True,
        intraday_enabled=True,
        get_runtime_status=lambda: {
            "timezone": "GMT+8",
            "current_phase": "intraday_active",
            "intraday_polling_active": True,
            "next_wake_in_seconds": 30,
            "now": "2026-04-22T09:31:00+08:00",
            "last_tick_started_at": "2026-04-22T09:30:00+08:00",
            "last_tick_completed_at": "2026-04-22T09:30:30+08:00",
            "tick_in_progress": True,
            "tick_stuck": False,
            "intraday_worker_running": True,
            "intraday_worker_stuck": True,
            "last_intraday_worker_started_at": "2026-04-22T09:30:00+08:00",
            "last_intraday_worker_completed_at": None,
            "last_intraday_worker_error": None,
        },
    )
    monkeypatch.setattr(
        api_router_module, "get_paper_trading_scheduler", lambda: scheduler
    )

    config = api_router_module.get_system_config()

    assert config["paper_trading_runtime_phase"] == "intraday_active"
    assert config["paper_trading_last_tick_started_at"] == "2026-04-22T09:30:00+08:00"
    assert config["paper_trading_last_tick_completed_at"] == "2026-04-22T09:30:30+08:00"
    assert config["paper_trading_tick_in_progress"] is True
    assert config["paper_trading_tick_stuck"] is False
    assert config["paper_trading_intraday_worker_running"] is True
    assert config["paper_trading_intraday_worker_stuck"] is True
    assert (
        config["paper_trading_last_intraday_worker_started_at"]
        == "2026-04-22T09:30:00+08:00"
    )
    assert config["paper_trading_last_intraday_worker_completed_at"] is None
