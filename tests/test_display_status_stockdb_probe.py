"""display_status 中 local_stockdb 横幅判据测试（离线，mock bridge adapter）。

回归背景：2026-09-16 StockDB bridge 事故——端口可达（``available=true``）但数据面
全挂，横幅只显示 degraded，语义偏乐观。bridge ``/stockdb/health`` 现返回
``data_probe_ok`` 字段，本文件锁定「端口通但数据面死 ⇒ blocked」的判据，
并确保老版本 bridge（无该字段）不被误判。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app.services import display_status

_CST = ZoneInfo("Asia/Shanghai")
_OBSERVED = datetime(2026, 9, 16, 23, 0, tzinfo=_CST)


class _FakeAdapter:
    def __init__(self, stockdb_health: Any) -> None:
        self._stockdb_health = stockdb_health

    def health_check(self) -> dict[str, Any]:
        return {"provider": "gmtrade_bridge"}

    def get_account_snapshot(self) -> dict[str, Any]:
        return {"total_assets": 1.0, "available_cash": 1.0}

    def terminal_health(self) -> dict[str, Any]:
        return {"status": "ok"}

    def get_stockdb_health(self) -> Any:
        return self._stockdb_health


def _local_stockdb(monkeypatch: pytest.MonkeyPatch, health: Any) -> dict[str, Any]:
    monkeypatch.setattr(display_status, "_bridge_adapter", lambda: _FakeAdapter(health))
    payload = display_status.build_bridge_statuses(observed_at=_OBSERVED)
    return payload["local_stockdb"]


def test_ok_when_available_and_fresh(monkeypatch: pytest.MonkeyPatch):
    item = _local_stockdb(
        monkeypatch,
        {
            "available": True,
            "data_probe_ok": True,
            "freshness_status": "fresh",
            "checked_at": "2026-09-16T23:00:00+08:00",
        },
    )

    assert item["status"] == "ok"
    assert item["reason_code"] == "local_stockdb_fresh"


def test_blocked_when_data_probe_failed_despite_available(
    monkeypatch: pytest.MonkeyPatch,
):
    """2026-09-16 事故形态：端口可达但数据面探针全失败 ⇒ blocked，而非 degraded。"""
    item = _local_stockdb(
        monkeypatch,
        {
            "available": True,
            "data_probe_ok": False,
            "data_probe_error_count": 5,
            "freshness_status": "unknown",
        },
    )

    assert item["status"] == "blocked"
    assert item["reason_code"] == "local_stockdb_data_probe_failed"
    assert "data_probe_ok=false" in (item["error"] or "")


def test_blocked_when_unavailable(monkeypatch: pytest.MonkeyPatch):
    item = _local_stockdb(
        monkeypatch, {"available": False, "freshness_status": "unknown"}
    )

    assert item["status"] == "blocked"
    assert item["reason_code"] == "local_stockdb_unavailable"


def test_degraded_when_stale(monkeypatch: pytest.MonkeyPatch):
    item = _local_stockdb(
        monkeypatch,
        {"available": True, "data_probe_ok": True, "freshness_status": "stale"},
    )

    assert item["status"] == "degraded"
    assert item["reason_code"] == "local_stockdb_stale"


def test_legacy_bridge_without_probe_field_is_not_blocked(
    monkeypatch: pytest.MonkeyPatch,
):
    """老版本 bridge 不返回 data_probe_ok（None）⇒ 按未知处理，保持原判据。"""
    item = _local_stockdb(
        monkeypatch,
        {"available": True, "freshness_status": "fresh"},
    )

    assert item["status"] == "ok"
    assert item["reason_code"] == "local_stockdb_fresh"


def test_unknown_when_stockdb_health_unreadable(monkeypatch: pytest.MonkeyPatch):
    item = _local_stockdb(monkeypatch, None)

    assert item["status"] == "unknown"
    assert item["reason_code"] == "local_stockdb_status_unavailable"
