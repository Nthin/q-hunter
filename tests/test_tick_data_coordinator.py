"""TickDataCoordinator 数据源级冷却与 outcome 统计（plan §13.3.3）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.services.data.provider_base import ProviderResult, ProviderStatus
from app.services.data.tick_data_coordinator import TickDataCoordinator

_CST = ZoneInfo("Asia/Shanghai")


def _fresh_ts() -> str:
    return datetime.now(_CST).isoformat(timespec="seconds")


def _ok_tick(trade_date: str | None = None) -> ProviderResult:
    ts = _fresh_ts()
    day = trade_date or datetime.now(_CST).date().isoformat()
    return ProviderResult(
        status=ProviderStatus.OK,
        data=[{"time": ts, "price": 10.0}],
        query_info={"latest_tick_ts": ts, "trade_date": day},
    )


class _FakeTickProvider:
    def __init__(self, results: list[ProviderResult] | None = None) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self._results = list(results or [])

    def get_tick_data(self, symbol, trade_date, **kwargs):
        self.calls.append((symbol, trade_date, kwargs))
        if self._results:
            return self._results.pop(0)
        return _ok_tick(str(trade_date))


def _policy_denied() -> ProviderResult:
    return ProviderResult(
        status=ProviderStatus.ERROR,
        query_info={
            "policy_denied": True,
            "domain_blocked": True,
            "failure_domain": "tick",
            "cooldown_reason": "policy_denied",
            "retry_after_seconds": 1800,
            "upstream_error": "Request denied by policy",
        },
        error_message="Request denied by policy",
        degrade_reason="MCP 策略拒绝",
    )


def test_source_cooldown_after_policy_denied_skips_remote_and_budget():
    day = datetime.now(_CST).date().isoformat()
    provider = _FakeTickProvider([_policy_denied()])
    coord = TickDataCoordinator(
        max_fetches_per_cycle=12,
        max_fetches_per_day=100,
        itick_provider=provider,
    )
    coord.begin_cycle("c1")

    first = coord.get("000001", day)
    assert first.source == "policy_denied"
    assert len(provider.calls) == 1
    assert coord._cycle_fetch_count == 1
    assert coord._day_fetch_count == 1

    second = coord.get("000002", day)
    assert second.source == "source_cooldown"
    assert len(provider.calls) == 1  # 不再远程
    assert coord._cycle_fetch_count == 1  # 不增 cycle 预算
    assert coord._day_fetch_count == 1

    stats = coord.end_cycle()
    assert stats["outcome_counts"].get("policy_denied") == 1
    assert stats["outcome_counts"].get("source_cooldown") == 1
    assert stats["source_cooldown_reason"] == "policy_denied"
    assert stats["source_cooldown_remaining_seconds"] > 0
    assert stats["last_upstream_error_type"] == "policy_denied"
    assert stats["remote_fetches"] == 1


def test_source_cooldown_does_not_block_positive_cache():
    day = datetime.now(_CST).date().isoformat()
    provider = _FakeTickProvider([_ok_tick(day), _policy_denied()])
    coord = TickDataCoordinator(
        max_fetches_per_cycle=12,
        max_fetches_per_day=100,
        cache_ttl_seconds=900,
        itick_provider=provider,
    )
    coord.begin_cycle("c1")
    warm = coord.get("600000", day)
    assert warm.source == "fresh"

    denied = coord.get("000001", day)
    assert denied.source == "policy_denied"

    # 正缓存仍可读，不触发远程
    cached = coord.get("600000", day)
    assert cached.source == "cache"
    assert len(provider.calls) == 2


def test_timeout_stays_symbol_negative_cache_not_source_cooldown():
    day = datetime.now(_CST).date().isoformat()
    timeout = ProviderResult(
        status=ProviderStatus.ERROR,
        error_message="Read timed out",
        degrade_reason="timeout",
        query_info={"upstream_error": "Read timed out"},
    )
    provider = _FakeTickProvider([timeout])
    coord = TickDataCoordinator(
        max_fetches_per_cycle=12,
        max_fetches_per_day=100,
        negative_cache_ttl_seconds=180,
        itick_provider=provider,
    )
    coord.begin_cycle("c1")
    first = coord.get("000001", day)
    assert first.source == "timeout"
    assert first.timed_out is True

    # 其它 symbol 仍可远程（非源级停摆）
    provider._results.append(_ok_tick(day))
    other = coord.get("000002", day)
    assert other.source == "fresh"
    assert len(provider.calls) == 2
    snap = coord.runtime_snapshot()
    assert snap["source_cooldown_reason"] is None


def test_stale_rejected_is_symbol_negative_not_source_wide():
    day = datetime.now(_CST).date().isoformat()
    stale = ProviderResult(
        status=ProviderStatus.ERROR,
        degrade_reason="tick 过期 stale",
        query_info={"freshness": "stale"},
    )
    provider = _FakeTickProvider([stale])
    coord = TickDataCoordinator(
        max_fetches_per_cycle=5,
        max_fetches_per_day=50,
        itick_provider=provider,
    )
    coord.begin_cycle("c1")
    out = coord.get("000001", day)
    assert out.source == "stale_rejected"
    assert coord.runtime_snapshot()["source_cooldown_reason"] is None


def test_real_eastmoney_breaker_survives_facade_and_source_cooldown(monkeypatch):
    import app.services.data.eastmoney_quote_client as em
    from app.core.config import settings
    from app.services.data.itick_provider import ITickProvider

    monkeypatch.setattr(settings, "eastmoney_fallback_enabled", True)
    monkeypatch.setattr(settings, "eastmoney_tick_enabled", True)
    client = em.EastmoneyQuoteClient()
    monkeypatch.setattr(
        client._session,
        "get",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("熔断不得发HTTP")),
    )
    for _ in range(8):
        client._breakers["tick"].record_failure()
    monkeypatch.setattr(em, "get_eastmoney_quote_client", lambda: client)
    coord = TickDataCoordinator(itick_provider=ITickProvider())
    coord.begin_cycle("contract")
    day = datetime.now(_CST).date().isoformat()
    first = coord.get("600000", day)
    assert first.query_info["upstream_error_type"] == "breaker_open"
    assert first.query_info["http_requests"] == 0
    assert 0 < first.query_info["retry_after_seconds"] <= 180
    assert coord.get("000001", day).source == "source_cooldown"
    stats = coord.end_cycle()
    assert stats["fetch_attempts"] == 1
    assert stats["http_requests"] == 0
    assert stats["provider_error_counts"] == {"breaker_open": 1}
    assert 0 < stats["source_cooldown_remaining_seconds"] <= 180
    assert stats["source_cooldown_reason"] == "circuit_open"


def test_real_eastmoney_timeouts_count_actual_host_requests(monkeypatch):
    import requests

    import app.services.data.eastmoney_quote_client as em
    from app.core.config import settings
    from app.services.data.itick_provider import ITickProvider

    monkeypatch.setattr(settings, "eastmoney_fallback_enabled", True)
    monkeypatch.setattr(settings, "eastmoney_tick_enabled", True)
    client = em.EastmoneyQuoteClient(qps=1000)
    calls = []

    def fail(*a, **k):
        calls.append(a)
        raise requests.Timeout("test timeout")

    monkeypatch.setattr(client._session, "get", fail)
    monkeypatch.setattr(em, "get_eastmoney_quote_client", lambda: client)
    coord = TickDataCoordinator(itick_provider=ITickProvider())
    coord.begin_cycle("timeout")
    result = coord.get("600000", datetime.now(_CST).date().isoformat())
    stats = coord.end_cycle()
    assert len(calls) > 0
    assert result.query_info["upstream_error_type"] == "timeout"
    assert stats["http_requests"] == len(calls)
    assert stats["fetch_attempts"] == 1
    assert stats["timeouts"] == 1


def test_legacy_provider_http_count_remains_unknown():
    coord = TickDataCoordinator(itick_provider=_FakeTickProvider())
    coord.begin_cycle("legacy")
    coord.get("600000", datetime.now(_CST).date().isoformat())
    stats = coord.end_cycle()
    assert stats["fetch_attempts"] == 1
    assert stats["http_requests"] is None
    assert stats["http_request_unknown_attempts"] == 1
    coord.begin_cycle("next")
    assert coord.runtime_snapshot()["http_request_unknown_attempts"] == 0
