"""TickDataCoordinator 数据源级冷却与 outcome 统计（plan §13.3.3）。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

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


@pytest.mark.parametrize(
    ("fallback_enabled", "tick_enabled", "expected"),
    [
        (True, True, "active"),
        (True, False, "unavailable"),
        (False, True, "unavailable"),
        (False, False, "unavailable"),
    ],
)
def test_itick_backend_status_is_capability_not_quality(
    monkeypatch,
    fallback_enabled,
    tick_enabled,
    expected,
):
    from app.core.config import settings
    from app.services.data.itick_provider import ITickProvider

    monkeypatch.setattr(settings, "eastmoney_fallback_enabled", fallback_enabled)
    monkeypatch.setattr(settings, "eastmoney_tick_enabled", tick_enabled)
    assert ITickProvider().backend_status() == expected


@pytest.mark.parametrize("lag_seconds", [0, 16 * 60])
def test_active_itick_capability_preserves_request_quality(monkeypatch, lag_seconds):
    import app.services.data.eastmoney_quote_client as em
    from app.core.config import settings
    from app.services.data.itick_provider import ITickProvider

    monkeypatch.setattr(settings, "eastmoney_fallback_enabled", True)
    monkeypatch.setattr(settings, "eastmoney_tick_enabled", True)
    now = datetime.now(_CST)
    # 固定在日内，避免临近午夜的过期样本误测为日期不符。
    now = now.replace(hour=10, minute=0, second=0, microsecond=0)
    import app.services.data.itick_provider as itick_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is not None else now.replace(tzinfo=None)

    monkeypatch.setattr(itick_module, "datetime", FixedDatetime)
    ts = (now - timedelta(seconds=lag_seconds)).isoformat()
    monkeypatch.setattr(
        em,
        "get_eastmoney_quote_client",
        lambda: SimpleNamespace(
            fetch_tick_details=lambda *a, **k: [
                {"time": ts, "price": 10.0, "trade_volume": 100},
            ]
        ),
    )
    provider = ITickProvider()
    assert provider.backend_status() == "active"
    result = provider.get_tick_data("600000", now.date().isoformat())
    if lag_seconds == 0:
        assert result.status is ProviderStatus.DEGRADED
        assert result.available is True
        assert result.query_info["freshness"] == "ok"
        assert result.data is not None
    else:
        assert result.status is ProviderStatus.MISSING_DATA
        assert result.available is False
        assert result.data is None


@pytest.mark.parametrize(
    ("enabled", "old_status", "expected"),
    [(True, "degraded", "active"), (False, "active", "unavailable")],
)
def test_completed_tick_persists_itick_capability_for_existing_session(
    monkeypatch,
    in_memory_db,
    make_session,
    enabled,
    old_status,
    expected,
):
    import time
    from sqlalchemy.orm import Session

    from app.core.config import settings
    from app.db.models import PaperTradingSession
    import app.services.data.tick_data_coordinator as coordinator_module
    import app.services.paper_trading_intraday as intraday

    monkeypatch.setattr(settings, "eastmoney_fallback_enabled", True)
    monkeypatch.setattr(settings, "eastmoney_tick_enabled", enabled)
    session = make_session()
    session.provider_manifest = {"itick": old_status, "akshare": "active"}
    session.group_snapshot = {"frozen": "unchanged"}
    in_memory_db.commit()
    session_id = session.id
    from app.services.intraday_load_guard import IntradayLoadDecision, IntradayLoadMode

    decision = IntradayLoadDecision(
        state=intraday.IntradayLoadState.closed,
        mode=IntradayLoadMode.normal,
        reason="tick completed successfully",
        candidate_budget=200,
        load_shed_applied=False,
        disabled_data_lanes=(),
        ewma_duration_seconds=0.0,
        ewma_per_symbol_eval_ms=0.0,
    )
    service = SimpleNamespace(
        db=in_memory_db,
        reconciler=SimpleNamespace(reconcile_orders=lambda sid: None),
    )
    coordinator = TickDataCoordinator(itick_provider=_FakeTickProvider())
    monkeypatch.setattr(
        coordinator_module, "get_tick_data_coordinator", lambda: coordinator
    )
    monkeypatch.setattr(
        intraday,
        "snapshot_entry_slot_state",
        lambda *a: {
            "query_ok": True,
            "positions": [],
        },
    )
    monkeypatch.setattr(intraday, "refresh_session_observability", lambda *a: None)
    state = intraday._IntradayTickState(
        service=service,
        session_id=session_id,
        now_cst=datetime.now(_CST),
        force=False,
        cycle_monotonic_start=time.monotonic(),
        interval_seconds=60,
        trade_date=datetime.now(_CST).date().isoformat(),
        slot_label="test",
        session=session,
        group=SimpleNamespace(max_positions=10),
        load_guard=SimpleNamespace(
            complete_tick=lambda metrics: decision,
            to_manifest_patch=lambda: {},
        ),
        load_decision=decision,
    )
    intraday._step_finalize_intraday_tick(state)

    # 必须从另一 ORM Session 读回，不能只断言内存赋值或 commit 调用次数。
    with Session(in_memory_db.get_bind()) as reader:
        persisted = reader.get(PaperTradingSession, session_id)
        assert persisted.provider_manifest == {"itick": expected, "akshare": "active"}
        assert persisted.group_snapshot == {"frozen": "unchanged"}
        assert persisted.input_manifest["last_intraday_tick_completed_at"]


@pytest.mark.parametrize(
    "source", ["fresh", "negative_cache", "rr_deferred", "disabled", "cache"]
)
def test_real_strategy_evaluation_keeps_tick_outcome_and_original_failure(
    monkeypatch, source
):
    import logging

    import pandas as pd

    import app.services.data.itick_provider as backend
    import app.services.data.tick_data_coordinator as mod
    from app.domain.strategies.registry import get_registry
    from app.services.strategy_runtime import evaluate_symbol_strategies

    day = datetime.now(_CST).date().isoformat()
    stale = ProviderResult(
        status=ProviderStatus.ERROR,
        degrade_reason="tick 滞后1800秒",
        query_info={
            "freshness": "intraday_lag",
            "latest_tick_ts": "2026-11-13T10:00:00+08:00",
            "http_requests": 1,
        },
    )
    provider = _FakeTickProvider(
        [stale] if source == "negative_cache" else [_ok_tick(day)]
    )
    coord = TickDataCoordinator(
        itick_provider=provider,
        max_fetches_per_cycle=300,
        cache_ttl_seconds=0 if source == "rr_deferred" else 90,
    )
    if source == "cache":
        # 上轮远程额度仅够首票，缓存已过期；旧名单最后一只恰好被降载裁掉。
        coord.begin_cycle("large-cycle")
        coord.max_fetches_per_cycle = 1
        coord.cache_ttl_seconds = 0
        assert coord.get("600000", day).source == "fresh"
        assert coord.get("600001", day).source == "budget_exhausted"
        assert coord.end_cycle()["rr_pass_id"] == 0
    coord.begin_cycle("audit-cycle")
    if source == "cache":
        coord.cache_ttl_seconds = 90
        assert coord.prefetch(["600000"], day)["hits"] == 1
    if source in {"negative_cache", "rr_deferred"}:
        coord.get("600000", day)
    monkeypatch.setattr(mod, "get_tick_data_coordinator", lambda: coord)
    monkeypatch.setattr(backend, "tick_backend_enabled", lambda: True)
    registry = get_registry()
    code = "impact_sweep_recovery"
    bars = pd.DataFrame(
        [
            {
                "date": day,
                "open": 10,
                "high": 10.1,
                "low": 9.9,
                "close": 10,
                "volume": 10000,
                "amount": 100000,
            }
        ]
        * 25
    )
    result = evaluate_symbol_strategies(
        symbol="600000",
        trade_date=day,
        daily_bars=bars,
        minute_bars=None,
        northbound=None,
        dragon_tiger=[],
        events=[],
        event_scores={},
        sector_data=None,
        extra_context={},
        strategies={code: registry.get_instance(code)},
        registry=registry,
        params_overrides={},
        weights={code: 1},
        signal_threshold=0.52,
        avoid_policy="block_entry",
        weight_mode="triggered_relative",
        action_policy={},
        has_position=False,
        logger=logging.getLogger("test"),
        allow_tick_fetch=source != "disabled",
    )
    audit = result.aggregated.detail["tick_data_quality"]
    assert audit["outcome"] == source
    assert audit["available"] is (source in {"fresh", "cache"})
    if source == "cache":
        stats = coord.end_cycle()
        assert stats["rr_advanced_on_shrink"] and stats["rr_deferred"] == 0
        assert stats["remote_fetches"] == 1 and len(provider.calls) == 2
        assert audit["query_info"]["cycle_id"] == "audit-cycle"
        assert audit["query_info"]["rr_pass_id"] == 1
    if source == "negative_cache":
        assert audit["query_info"]["negative_outcome"] == "stale_rejected"
        assert audit["query_info"]["negative_reason"] == "tick 滞后1800秒"
        assert audit["query_info"]["cache_age_s"] >= 0
        assert audit["query_info"]["cycle_id"] == "audit-cycle"
        assert audit["query_info"]["latest_tick_ts"] == "2026-11-13T10:00:00+08:00"
        assert len(provider.calls) == 1
    if source == "rr_deferred":
        assert audit["query_info"]["rr_pass_id"] >= 0
        assert len(provider.calls) == 1
    if source == "disabled":
        assert audit["requested_at"] is None and provider.calls == []
    else:
        assert audit["requested_at"] is not None
    # 真正的聚合结果可由生产JSON字段持久化，不仅检查loader的局部变量。
    import json

    assert (
        json.loads(json.dumps(result.aggregated.detail))["tick_data_quality"] == audit
    )


def test_tick_loader_records_exception_without_fabricating_http_count(monkeypatch):
    import app.services.data.itick_provider as backend
    import app.services.data.tick_data_coordinator as mod
    from app.services.strategy_runtime import _with_tick_data_loader

    monkeypatch.setattr(backend, "tick_backend_enabled", lambda: True)
    monkeypatch.setattr(
        mod,
        "get_tick_data_coordinator",
        lambda: (_ for _ in ()).throw(RuntimeError("probe failure")),
    )
    extra = _with_tick_data_loader({}, "600000", "2026-11-13")
    assert extra["tick_data_loader"]() is None
    audit = extra["tick_data_audit"]
    assert audit["outcome"] == "error" and audit["available"] is False
    assert audit["reason"] == "RuntimeError: probe failure"
    assert "http_requests" not in audit["query_info"]


@pytest.mark.parametrize("mode", ["still_pending", "shared", "day_limit", "no_window"])
def test_tick_shrink_does_not_skip_pending_or_override_budgets(mode):
    day = datetime.now(_CST).date().isoformat()
    provider = _FakeTickProvider()
    coord = TickDataCoordinator(
        max_fetches_per_cycle=1,
        max_fetches_per_day=1 if mode == "day_limit" else 10,
        cache_ttl_seconds=0,
        itick_provider=provider,
    )
    coord.begin_cycle("large")
    coord.get("600000", day)
    for code in ["600001", "600002"]:
        assert coord.get(code, day).source == "budget_exhausted"
    assert coord.end_cycle()["rr_registered"] == 3
    coord.begin_cycle("small")
    if mode == "shared":
        coord.begin_cycle("other")
    pool = ["600000", "600001"] if mode == "still_pending" else ["600000"]
    coord.prefetch(pool, day, workers=1, max_seconds=0 if mode == "no_window" else 10)
    if mode == "shared":
        assert not coord.end_cycle()["rr_advanced_on_shrink"]
        assert coord.get("600002", day).source == "fresh"
    stats = coord.end_cycle()
    if mode == "day_limit":
        assert stats["outcome_counts"] == {"day_budget_exhausted": 1}
    else:
        assert not stats["rr_advanced_on_shrink"]
    if mode in {"shared", "still_pending"}:
        assert stats["rr_deferred"] == 1 and stats["remote_fetches"] == 1
        assert provider.calls[-1][0] == ("600002" if mode == "shared" else "600001")
    else:
        assert len(provider.calls) == 1 and stats["remote_fetches"] == 0
