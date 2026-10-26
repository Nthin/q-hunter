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
    cache: IntradayLaneCache[dict[str, int]] = IntradayLaneCache(
        name="t", ttl_seconds=None
    )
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


# 基础数据里程碑：完整预取/合并/日线拼接路径，而非只测 merge 工具。
def test_prefetched_quote_completes_bridge_and_aligns_hfq(monkeypatch):
    from types import SimpleNamespace

    import pandas as pd

    from app.core.config import settings
    from app.domain.factors.base import FactorContext
    from app.domain.factors.price_volume import compute_gap
    from app.services.data.realtime_market import RealtimeMarketDataProvider
    from app.services.paper_trading_intraday import _build_intraday_daily_bars

    monkeypatch.setattr(settings, "pytdx_enabled", False)
    raw = {
        "last_price": 28.65,
        "open_price": 29.01,
        "high_price": 30.2,
        "low_price": 28.58,
        "prev_close": 29.66,
    }
    bridge = SimpleNamespace(
        get_quote_snapshot=lambda _: {
            "last_px": 28.65,
            "open_px": 29.01,
            "high_px": 30.2,
            "low_px": 28.58,
        }
    )
    provider = RealtimeMarketDataProvider(
        bridge=bridge, akshare_provider=None, baostock_factory=lambda: None
    )
    provider._sina = SimpleNamespace(
        batch_get_quote_snapshots=lambda _: {"002792": raw}
    )
    provider._tencent = SimpleNamespace(
        batch_get_quote_snapshots=lambda _: pytest.fail("完整新浪预取不应再请求腾讯")
    )
    provider.prefetch_snapshots(["002792"], bridge_symbols=["002792"])
    history = pd.DataFrame(
        [
            {
                "date": "2026-10-22",
                "open": 101.99,
                "high": 105.02,
                "low": 92.38,
                "close": 92.38,
            },
            {
                "date": "2026-10-23",
                "open": 90.56,
                "high": 92.41,
                "low": 83.32,
                "close": 91.67,
            },
            {"date": "2026-10-26", "open": 999, "high": 999, "low": 999, "close": 999},
        ]
    )
    values = []
    for include_bridge in (True, False):
        snapshot = provider.get_snapshot("002792", include_bridge=include_bridge)
        assert snapshot.prev_close == 29.66
        assert snapshot.field_sources["prev_close"] == "sina"
        assert snapshot.field_sources["last_price"] == (
            "bridge" if include_bridge else "sina"
        )
        stats = {}
        bars = _build_intraday_daily_bars(
            None,
            "002792",
            "2026-10-22",
            "2026-10-26",
            snapshot,
            bars_cache={"002792": history},
            stats=stats,
        )
        assert len(bars) == 3
        assert history.iloc[-1]["close"] == 999  # 不改共享缓存
        assert stats["price_alignment_ok"] == 1
        assert bars.attrs["price_alignment"]["factor"] == pytest.approx(91.67 / 29.66)
        result = compute_gap(
            FactorContext(symbol="002792", trade_date="2026-10-26", daily_bars=bars)
        )
        values.append(result.value)
    assert values == pytest.approx([29.01 / 29.66 - 1] * 2)


def test_prefetch_fallback_uses_required_fields_not_just_last_price(monkeypatch):
    from types import SimpleNamespace

    from app.core.config import settings
    from app.services.data.realtime_market import RealtimeMarketDataProvider

    monkeypatch.setattr(settings, "pytdx_enabled", False)
    provider = RealtimeMarketDataProvider(
        bridge=None, akshare_provider=None, baostock_factory=lambda: None
    )
    provider._sina = SimpleNamespace(
        batch_get_quote_snapshots=lambda _: {"002792": {"last_price": 28.65}}
    )
    calls = []

    def tencent(codes):
        calls.append(codes)
        return {
            "002792": {
                "last_price": 28.7,
                "prev_close": 29.66,
                "open_price": 29.01,
                "high_price": 30.2,
                "low_price": 28.58,
            }
        }

    provider._tencent = SimpleNamespace(batch_get_quote_snapshots=tencent)
    provider.prefetch_snapshots(["002792"])
    snapshot = provider.get_snapshot("002792", include_bridge=False)
    assert calls == [["002792"]]
    assert snapshot.last_price == 28.65  # 不覆盖较高优先级已有值
    assert snapshot.prev_close == 29.66
    assert snapshot.missing_price_fields == []


@pytest.mark.parametrize("prev", [None, 0, float("nan"), float("inf")])
def test_missing_alignment_never_appends_raw_to_hfq(prev):
    import pandas as pd

    from app.services.data.realtime_market import RealtimeMarketSnapshot
    from app.services.paper_trading_intraday import _build_intraday_daily_bars

    stats = {}
    snapshot = RealtimeMarketSnapshot(
        symbol="002792", last_price=28.65, prev_close=prev
    )
    bars = pd.DataFrame([{"date": "2026-10-23", "close": 91.67}])
    result = _build_intraday_daily_bars(
        None,
        "002792",
        "2026-10-23",
        "2026-10-26",
        snapshot,
        bars_cache={"002792": bars},
        stats=stats,
    )
    assert result is None
    assert snapshot.available  # 独立订单/期限退出依然能使用有效最新价
    assert stats["price_alignment_missing"] == 1


def test_minute_cache_reused_by_real_separate_provider_instances(monkeypatch):
    import pandas as pd

    import app.services.data.realtime_market as realtime
    from app.services.data.provider_base import ProviderResult, ProviderStatus

    store = realtime._MinuteBarsBucketCache()
    monkeypatch.setattr(realtime, "get_shared_minute_bars_cache", lambda: store)
    monkeypatch.setattr(realtime, "_minute_bars_bucket", lambda: 100)
    first = realtime.RealtimeMarketDataProvider(
        bridge=None, akshare_provider=None, baostock_factory=lambda: None
    )
    second = realtime.RealtimeMarketDataProvider(
        bridge=None, akshare_provider=None, baostock_factory=lambda: None
    )
    monkeypatch.setattr(
        first,
        "_fetch_minute_bars",
        lambda *a: ProviderResult(
            status=ProviderStatus.OK, data=pd.DataFrame([{"close": 10.0}])
        ),
    )
    monkeypatch.setattr(
        second,
        "_fetch_minute_bars",
        lambda *a: pytest.fail("第二个 provider 不得再拉取相同桶/标的"),
    )
    first.get_minute_bars("600000", "2026-10-26")
    result = second.get_minute_bars("600000", "2026-10-26")
    assert result.data.iloc[0]["close"] == 10.0
    assert second.minute_bars_cache_stats()["cross_instance_hits"] == 1
    result.data.iloc[0, 0] = 99.0
    assert second.get_minute_bars("600000", "2026-10-26").data.iloc[0]["close"] == 10.0


def test_quote_rate_contract_does_not_guess_units():
    from app.services.data.realtime_market import RealtimeMarketSnapshot

    s = RealtimeMarketSnapshot(symbol="600000")
    s.merge(
        {"last_price": 0, "prev_close": float("nan"), "turnover_rate": 1.2},
        "normalized_provider",
    )
    assert s.last_price is None and s.prev_close is None
    assert s.turnover_rate == 1.2  # 120% 不是自动猜成 1.2%


@pytest.mark.parametrize("missing", ["open_price", "high_price", "low_price"])
def test_required_daily_price_field_is_not_fabricated_from_previous_close(missing):
    import pandas as pd

    from app.services.data.realtime_market import RealtimeMarketSnapshot
    from app.services.paper_trading_intraday import _build_intraday_daily_bars

    values = {
        "last_price": 28.65,
        "prev_close": 29.66,
        "open_price": 29.01,
        "high_price": 30.2,
        "low_price": 28.58,
    }
    values[missing] = None
    snapshot = RealtimeMarketSnapshot(symbol="002792", **values)
    stats = {}
    bars = pd.DataFrame([{"date": "2026-10-23", "close": 91.67}])
    assert (
        _build_intraday_daily_bars(
            None,
            "002792",
            "2026-10-23",
            "2026-10-26",
            snapshot,
            bars_cache={"002792": bars},
            stats=stats,
        )
        is None
    )
    assert stats["quote_price_fields_missing"] == 1
    assert snapshot.available


def test_missing_alignment_does_not_suppress_independent_time_stop():
    from types import SimpleNamespace

    import pandas as pd

    from app.services.data.realtime_market import RealtimeMarketSnapshot
    from app.services.paper_trading_intraday import (
        _build_intraday_daily_bars,
        _step_apply_intraday_time_stop,
    )

    snapshot = RealtimeMarketSnapshot(
        symbol="002792", last_price=28.65, prev_close=None
    )
    bars = pd.DataFrame([{"date": "2026-10-23", "close": 91.67}])
    assert (
        _build_intraday_daily_bars(
            None,
            "002792",
            "2026-10-23",
            "2026-10-26",
            snapshot,
            bars_cache={"002792": bars},
        )
        is None
    )
    daily = SimpleNamespace(
        detect_time_stop_exits=lambda *args: {"002792": 1},
        _last_time_stop_report={"calendar": {"status": "ok"}},
        _persist_time_stop_calendar=lambda *args, **kwargs: None,
    )
    state = SimpleNamespace(
        service=SimpleNamespace(daily=daily, registry=SimpleNamespace(list_all=list)),
        group=SimpleNamespace(action_policy={"time_stop_days": 1}),
        session_id=5,
        session=SimpleNamespace(),
        trade_date="2026-10-26",
        local_positions={"002792": object()},
        in_exit_window=True,
        exit_signals=[],
        gateway=SimpleNamespace(get_snapshot=lambda *args, **kwargs: snapshot),
    )
    assert _step_apply_intraday_time_stop(state) == {"002792": 1}
    assert state.exit_signals == [("002792", snapshot)]
