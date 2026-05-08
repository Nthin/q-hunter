"""Phase B-10：统一 IntradayCache + 短熔断 / 降级装饰链 —— 单元测试。

覆盖：
1. `IntradayLaneCache`：set/get/clear/TTL 命中/TTL 过期/get_stale。
2. `IntradayLaneShortCircuit`：fail_max 触发 open / reset_seconds 后允许探测 /
   record_success 复位。
3. `intraday_lane_call`：cache 命中 / lane_disabled / short_circuit_open /
   fetch 异常+stale fallback / fetch 空+stale fallback / 成功写缓存 / timeout 检测。
4. `IntradayLaneRegistry`：cache + short_circuit 单例、reset_all。
"""

from __future__ import annotations

from typing import Any

import pytest

from app.services.intraday_cache import (
    IntradayLaneCache,
    IntradayLaneRegistry,
    IntradayLaneResult,
    IntradayLaneShortCircuit,
    get_intraday_lane_registry,
    intraday_lane_call,
)


# ---------------------------------------------------------------------------
# 1. IntradayLaneCache
# ---------------------------------------------------------------------------


def test_cache_set_get_basic() -> None:
    cache: IntradayLaneCache[dict[str, int]] = IntradayLaneCache(name="t", ttl_seconds=None)
    cache.set("2026-05-07", {"a": 1})
    assert cache.get("2026-05-07") == {"a": 1}
    assert cache.has_key("2026-05-07") is True


def test_cache_get_returns_none_when_missing() -> None:
    cache = IntradayLaneCache[Any](name="t", ttl_seconds=None)
    assert cache.get("2026-05-07") is None


def test_cache_set_keeps_only_latest_trade_date() -> None:
    cache = IntradayLaneCache[Any](name="t", ttl_seconds=None)
    cache.set("2026-05-06", "v1")
    cache.set("2026-05-07", "v2")
    assert cache.get("2026-05-06") is None
    assert cache.get("2026-05-07") == "v2"


def test_cache_ttl_expiration(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.services.intraday_cache as ic

    cache = IntradayLaneCache[Any](name="t", ttl_seconds=10.0)
    fake_time = [1000.0]
    monkeypatch.setattr(ic._time_mod, "monotonic", lambda: fake_time[0])

    cache.set("2026-05-07", "v")
    assert cache.get("2026-05-07") == "v"

    fake_time[0] += 5  # 仍在 TTL 内
    assert cache.get("2026-05-07") == "v"

    fake_time[0] += 10  # 已超 TTL
    assert cache.get("2026-05-07") is None
    # 但 get_stale 仍能拿到
    assert cache.get_stale("2026-05-07") == "v"


def test_cache_clear() -> None:
    cache = IntradayLaneCache[Any](name="t", ttl_seconds=None)
    cache.set("2026-05-07", "v")
    cache.clear()
    assert cache.get("2026-05-07") is None
    assert cache.get_stale("2026-05-07") is None


# ---------------------------------------------------------------------------
# 2. IntradayLaneShortCircuit
# ---------------------------------------------------------------------------


def test_short_circuit_initial_closed() -> None:
    sc = IntradayLaneShortCircuit(name="t", fail_max=3, reset_seconds=60.0)
    assert sc.is_open is False


def test_short_circuit_fail_max_triggers_open(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.services.intraday_cache as ic

    sc = IntradayLaneShortCircuit(name="t", fail_max=3, reset_seconds=60.0)
    fake_time = [1000.0]
    monkeypatch.setattr(ic._time_mod, "monotonic", lambda: fake_time[0])

    sc.record_failure()
    sc.record_failure()
    assert sc.is_open is False
    sc.record_failure()
    assert sc.is_open is True


def test_short_circuit_reset_after_window(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.services.intraday_cache as ic

    sc = IntradayLaneShortCircuit(name="t", fail_max=2, reset_seconds=60.0)
    fake_time = [1000.0]
    monkeypatch.setattr(ic._time_mod, "monotonic", lambda: fake_time[0])

    sc.record_failure()
    sc.record_failure()
    assert sc.is_open is True

    fake_time[0] += 30  # 还在窗口内
    assert sc.is_open is True

    fake_time[0] += 31  # 已过窗口（30 + 31 > 60）
    assert sc.is_open is False  # 隐式 half-open，允许下一次调用


def test_short_circuit_record_success_resets() -> None:
    sc = IntradayLaneShortCircuit(name="t", fail_max=3, reset_seconds=60.0)
    sc.record_failure()
    sc.record_failure()
    sc.record_success()
    sc.record_failure()  # 计数被 reset 后再次记一次
    assert sc.is_open is False  # 还差一次


# ---------------------------------------------------------------------------
# 3. intraday_lane_call 装饰链
# ---------------------------------------------------------------------------


def test_lane_call_cache_hit_short_circuits() -> None:
    cache = IntradayLaneCache[str](name="events", ttl_seconds=None)
    cache.set("2026-05-07", "cached_value")

    sc = IntradayLaneShortCircuit(name="events")
    fetch_called = [False]

    def _fetch() -> str:
        fetch_called[0] = True
        return "fresh_value"

    result = intraday_lane_call(
        lane="events",
        cache=cache,
        short_circuit=sc,
        trade_date="2026-05-07",
        lane_enabled=True,
        fetch=_fetch,
    )
    assert result.value == "cached_value"
    assert result.source == "cache"
    assert fetch_called[0] is False


def test_lane_call_disabled_returns_default() -> None:
    cache = IntradayLaneCache[str](name="events", ttl_seconds=None)
    fetch_called = [False]

    def _fetch() -> str:
        fetch_called[0] = True
        return "fresh"

    result = intraday_lane_call(
        lane="events",
        cache=cache,
        short_circuit=None,
        trade_date="2026-05-07",
        lane_enabled=False,
        fetch=_fetch,
        default="default_value",
    )
    assert result.value == "default_value"
    assert result.source == "lane_disabled_default"
    assert fetch_called[0] is False


def test_lane_call_disabled_returns_stale() -> None:
    cache = IntradayLaneCache[str](name="events", ttl_seconds=1.0)
    cache.set("2026-05-07", "stale_v")
    # 让 get() 视为 TTL 过期（手动篡改 _store 时间戳到很远的过去）
    import time as _t

    cache._store["2026-05-07"] = ("stale_v", _t.monotonic() - 9999.0)

    result = intraday_lane_call(
        lane="events",
        cache=cache,
        short_circuit=None,
        trade_date="2026-05-07",
        lane_enabled=False,
        fetch=lambda: "fresh",
    )
    assert result.value == "stale_v"
    assert result.source == "lane_disabled_stale"


def test_lane_call_short_circuit_open_returns_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.intraday_cache as ic

    fake_time = [1000.0]
    monkeypatch.setattr(ic._time_mod, "monotonic", lambda: fake_time[0])

    cache = IntradayLaneCache[str](name="events", ttl_seconds=10.0)
    cache.set("2026-05-07", "stale_v")
    fake_time[0] += 100  # cache TTL 过期

    sc = IntradayLaneShortCircuit(name="events", fail_max=1, reset_seconds=60.0)
    sc.record_failure()  # → open
    assert sc.is_open is True

    result = intraday_lane_call(
        lane="events",
        cache=cache,
        short_circuit=sc,
        trade_date="2026-05-07",
        lane_enabled=True,
        fetch=lambda: "fresh",
    )
    assert result.value == "stale_v"
    assert result.source == "short_circuit_open_stale"


def test_lane_call_fetch_exception_records_failure_and_returns_default() -> None:
    cache = IntradayLaneCache[str](name="events", ttl_seconds=None)
    sc = IntradayLaneShortCircuit(name="events", fail_max=2, reset_seconds=60.0)

    def _bad_fetch() -> str:
        raise RuntimeError("boom")

    result = intraday_lane_call(
        lane="events",
        cache=cache,
        short_circuit=sc,
        trade_date="2026-05-07",
        lane_enabled=True,
        fetch=_bad_fetch,
        default="dflt",
    )
    assert result.value == "dflt"
    assert result.source == "fetch_error_default"
    # 失败计数 +1（未到 fail_max 仍 closed）
    assert sc.is_open is False
    assert sc._failure_count == 1


def test_lane_call_fetch_exception_returns_stale() -> None:
    cache = IntradayLaneCache[str](name="events", ttl_seconds=None)
    cache.set("2026-05-07", "stale_v")
    sc = IntradayLaneShortCircuit(name="events", fail_max=2)

    # 把 cache 置换为 TTL 过期：既然 set() 后立刻 get 会命中 cache 直接返回，
    # 这里改为带 TTL 但人为推进时间。改用单独 cache 实例配 TTL 的版本。
    cache2 = IntradayLaneCache[str](name="events", ttl_seconds=1.0)
    import time as _t

    cache2._store["2026-05-07"] = ("stale_v", _t.monotonic() - 9999.0)

    def _bad_fetch() -> str:
        raise RuntimeError("boom")

    result = intraday_lane_call(
        lane="events",
        cache=cache2,
        short_circuit=sc,
        trade_date="2026-05-07",
        lane_enabled=True,
        fetch=_bad_fetch,
    )
    assert result.value == "stale_v"
    assert result.source == "fetch_error_stale"


def test_lane_call_fetch_empty_treated_as_failure() -> None:
    cache = IntradayLaneCache[str](name="events", ttl_seconds=None)
    sc = IntradayLaneShortCircuit(name="events", fail_max=2)

    result = intraday_lane_call(
        lane="events",
        cache=cache,
        short_circuit=sc,
        trade_date="2026-05-07",
        lane_enabled=True,
        fetch=lambda: None,
        default="dflt",
    )
    assert result.value == "dflt"
    assert result.source == "fetch_empty_default"
    assert sc._failure_count == 1


def test_lane_call_fresh_writes_cache_and_clears_failures() -> None:
    cache = IntradayLaneCache[str](name="events", ttl_seconds=None)
    sc = IntradayLaneShortCircuit(name="events", fail_max=3)
    sc.record_failure()
    sc.record_failure()

    result = intraday_lane_call(
        lane="events",
        cache=cache,
        short_circuit=sc,
        trade_date="2026-05-07",
        lane_enabled=True,
        fetch=lambda: "fresh_v",
    )
    assert result.value == "fresh_v"
    assert result.source == "fresh"
    assert cache.get("2026-05-07") == "fresh_v"
    # success 复位计数
    assert sc._failure_count == 0


def test_lane_call_provider_timeout_detection() -> None:
    cache = IntradayLaneCache[Any](name="northbound", ttl_seconds=None)
    sc = IntradayLaneShortCircuit(name="northbound", fail_max=3)

    class _TimeoutResult:
        def __init__(self) -> None:
            self.degrade_reason = "timeout"

    def _is_timeout_result(r: Any) -> bool:
        return getattr(r, "degrade_reason", "") == "timeout"

    result = intraday_lane_call(
        lane="northbound",
        cache=cache,
        short_circuit=sc,
        trade_date="2026-05-07",
        lane_enabled=True,
        fetch=lambda: _TimeoutResult(),
        is_timeout_result=_is_timeout_result,
    )
    assert result.provider_timed_out is True


def test_lane_call_short_circuit_open_no_stale_returns_default() -> None:
    cache = IntradayLaneCache[str](name="events", ttl_seconds=None)
    sc = IntradayLaneShortCircuit(name="events", fail_max=1)
    sc.record_failure()

    result = intraday_lane_call(
        lane="events",
        cache=cache,
        short_circuit=sc,
        trade_date="2026-05-07",
        lane_enabled=True,
        fetch=lambda: "fresh",
        default="dflt",
    )
    assert result.value == "dflt"
    assert result.source == "short_circuit_open_default"


# ---------------------------------------------------------------------------
# 4. IntradayLaneRegistry 单例 + reset_all
# ---------------------------------------------------------------------------


def test_registry_returns_same_cache_for_same_lane() -> None:
    reg = IntradayLaneRegistry()
    c1 = reg.cache("events", ttl_seconds=None)
    c2 = reg.cache("events", ttl_seconds=None)
    assert c1 is c2


def test_registry_returns_same_short_circuit_for_same_lane() -> None:
    reg = IntradayLaneRegistry()
    sc1 = reg.short_circuit("events")
    sc2 = reg.short_circuit("events")
    assert sc1 is sc2


def test_registry_reset_all_clears_state() -> None:
    reg = IntradayLaneRegistry()
    cache = reg.cache("events", ttl_seconds=None)
    cache.set("2026-05-07", "v")
    sc = reg.short_circuit("events")
    sc.record_failure()
    sc.record_failure()
    sc.record_failure()
    assert sc.is_open is True

    reg.reset_all()
    assert cache.get("2026-05-07") is None
    assert sc.is_open is False


def test_registry_global_singleton() -> None:
    g1 = get_intraday_lane_registry()
    g2 = get_intraday_lane_registry()
    assert g1 is g2


def test_lane_call_returns_typed_result() -> None:
    """sanity: IntradayLaneResult 字段命名与类型符合调用方期望。"""
    cache = IntradayLaneCache[str](name="t", ttl_seconds=None)
    result = intraday_lane_call(
        lane="t",
        cache=cache,
        short_circuit=None,
        trade_date="2026-05-07",
        lane_enabled=True,
        fetch=lambda: "ok",
    )
    assert isinstance(result, IntradayLaneResult)
    assert result.value == "ok"
    assert result.source in {"fresh", "cache"}
    assert result.provider_timed_out is False
