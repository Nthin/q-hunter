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


# 2026-11-13：发布中的榜单不能以第一次非空快照锁定七天。
def _dragon_tiger_provider(monkeypatch):
    import pandas as pd

    import app.services.data.akshare_market_flow_provider as mod
    from app.services.data.akshare_market_flow_provider import MarketFlowProvider
    from app.services.data.akshare_provider_base import _ProviderCache

    class Cache:
        def __init__(self):
            self.values = {}
            self.reads = 0

        def get_static(self, key, **kwargs):
            self.reads += 1
            return self.values.get(key)

        def put_static(self, key, value, **kwargs):
            self.values[key] = value

    disk = Cache()
    provider = MarketFlowProvider(_ProviderCache())
    monkeypatch.setattr(provider, "_get_disk_cache", lambda: disk)
    # 使用独立熔断器，不污染其它测试中的模块级状态。
    from app.services.data.akshare_provider_base import _ApiCircuitBreaker

    monkeypatch.setattr(mod, "dragon_tiger_breaker", _ApiCircuitBreaker())
    monkeypatch.setattr(mod, "dragon_tiger_eastmoney_breaker", _ApiCircuitBreaker())
    calls = []
    rows = [
        {
            "代码": "600408",
            "名称": "样本",
            "龙虎榜净买额": 50000000.0,
            "上榜原因": "日换手率达到20%的前5只证券",
        }
    ]

    def fetch(fn, **kwargs):
        calls.append(kwargs)
        return pd.DataFrame(rows)

    monkeypatch.setattr(provider, "_call_with_retry", fetch)
    return provider, disk, calls, rows


def test_dragon_tiger_legacy_and_early_cache_refresh_then_reuse(monkeypatch):
    import pandas as pd

    from app.services.data.provider_base import ProviderResult, ProviderStatus

    provider, disk, calls, _rows = _dragon_tiger_provider(monkeypatch)
    key = "dragon_tiger_20261110"
    disk.values[key] = [{"代码": "000001", "龙虎榜净买额": 1}]
    provider._set_cache(
        ("dragon_tiger", "20261110"),
        14400,
        ProviderResult(status=ProviderStatus.OK, data=pd.DataFrame(disk.values[key])),
    )
    result = provider.get_dragon_tiger_standardized("2026-11-10")
    assert result.data[0]["symbol"] == "600408"
    assert len(calls) == 1
    assert disk.values[key]["provenance"]["report_name"] == provider.DRAGON_TIGER_REPORT
    # 新facade（生产每tick会重建service）必须从持久缓存消费新结果，不再请求网络。
    provider2, _, calls2, _ = _dragon_tiger_provider(monkeypatch)
    monkeypatch.setattr(provider2, "_get_disk_cache", lambda: disk)
    reread = provider2.get_dragon_tiger_standardized("2026-11-10")
    assert reread.data == result.data
    assert reread.query_info["fetched_at"] == result.query_info["fetched_at"]
    assert reread.query_info["cache_layer"] == "redis"
    assert calls2 == []


def test_dragon_tiger_force_bypasses_both_caches_and_failed_refresh_not_certified(
    monkeypatch,
):
    from app.services.data.provider_base import ProviderStatus

    provider, disk, calls, rows = _dragon_tiger_provider(monkeypatch)
    first = provider.get_dragon_tiger_standardized("2026-11-10")
    reads = disk.reads
    rows.append(
        {
            "代码": "603955",
            "名称": "新增",
            "龙虎榜净买额": 60000000.0,
            "上榜原因": "日振幅值达到15%的前5只证券",
        }
    )
    refreshed = provider.get_dragon_tiger_standardized("2026-11-10", force_refresh=True)
    assert len(refreshed.data) == 2 and len(calls) == 2
    assert disk.reads == reads
    assert refreshed.query_info["force_refresh"] is True
    persisted = disk.values["dragon_tiger_20261110"]
    monkeypatch.setattr(
        provider,
        "_call_with_retry",
        lambda *a, **k: (_ for _ in ()).throw(ConnectionError("offline")),
    )
    monkeypatch.setattr(provider, "_fetch_dragon_tiger_eastmoney", lambda *a: None)
    failed = provider.get_dragon_tiger_standardized("2026-11-10", force_refresh=True)
    assert failed.status == ProviderStatus.ERROR and not failed.available
    assert "fetched_at" not in failed.query_info
    assert disk.values["dragon_tiger_20261110"] == persisted
    assert first.data[0]["symbol"] == "600408"


def test_dragon_tiger_fallback_uses_primary_report_and_preserves_pagination(
    monkeypatch,
):
    from types import SimpleNamespace

    import app.services.data.akshare_market_flow_provider as mod

    provider, disk, _, _ = _dragon_tiger_provider(monkeypatch)
    monkeypatch.setattr(
        provider,
        "_call_with_retry",
        lambda *a, **k: (_ for _ in ()).throw(ConnectionError("primary offline")),
    )
    seen = []

    def fetch(report, **kwargs):
        seen.append(report)
        kwargs["request_info"].update(
            expected_count=1,
            expected_pages=1,
            pages_received=1,
            rows_received=1,
            pagination_verified=True,
        )
        return [
            {
                "SECURITY_CODE": "600408",
                "SECURITY_NAME_ABBR": "样本",
                "BILLBOARD_BUY_AMT": 60000000,
                "BILLBOARD_SELL_AMT": 10000000,
                "BILLBOARD_NET_AMT": 50000000,
                "EXPLANATION": "日振幅值达到15%的前5只证券",
                "TRADE_DATE": "2026-11-10",
            }
        ]

    monkeypatch.setattr(
        mod,
        "get_eastmoney_quote_client",
        lambda: SimpleNamespace(fetch_datacenter_report=fetch),
    )
    result = provider.get_dragon_tiger_standardized("2026-11-10", force_refresh=True)
    assert seen == ["RPT_DAILYBILLBOARD_DETAILSNEW"]
    assert result.data[0]["net_buy"] == 50000000
    assert result.query_info["pagination"]["pagination_verified"] is True
    assert disk.values["dragon_tiger_20261110"]["provenance"] == {
        k: v
        for k, v in result.query_info.items()
        if k not in {"standardized_count", "single_day_audit"}
    }


def test_premarket_refresh_retries_without_blocking_candidate_warmup(
    monkeypatch, in_memory_db
):
    from types import SimpleNamespace

    import app.services.paper_trading_intraday as intraday
    import app.services.paper_trading_scheduler as mod
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.intraday_cache import IntradayLaneCache, IntradayLaneShortCircuit

    cache = IntradayLaneCache(name="dt-test")
    cache.set("2026-11-13", ("2026-11-12", [], {}))
    monkeypatch.setattr(intraday, "_dragon_tiger_lane_cache", cache)
    monkeypatch.setattr(
        intraday,
        "_dragon_tiger_lane_short_circuit",
        IntradayLaneShortCircuit(name="dt-test"),
    )
    monkeypatch.setattr(intraday, "_resolve_prev_trade_date", lambda *a: "2026-11-12")
    results = [
        ProviderResult(status=ProviderStatus.ERROR, error_message="offline"),
        ProviderResult(status=ProviderStatus.OK, data=[{"symbol": "600408"}]),
    ]
    calls, groups = [], []

    def fetch(day, **kwargs):
        calls.append((day, kwargs))
        return results.pop(0)

    service = SimpleNamespace(
        provider=SimpleNamespace(
            market_flow=SimpleNamespace(get_dragon_tiger_standardized=fetch)
        ),
        candidates=SimpleNamespace(
            warmup_enabled_group_candidate_snapshots=lambda day: (
                groups.append(day) or {"errors": []}
            )
        ),
    )
    monkeypatch.setattr(mod, "SessionLocal", lambda: in_memory_db)
    monkeypatch.setattr(mod, "PaperTradingService", lambda db: service)
    scheduler = mod.PaperTradingScheduler()
    assert scheduler._warmup_group_candidate_snapshots("2026-11-13") is False
    assert groups == ["2026-11-13"] and cache.get("2026-11-13") is not None
    assert scheduler._warmup_group_candidate_snapshots("2026-11-13") is True
    assert cache.get("2026-11-13") is None
    assert scheduler._warmup_group_candidate_snapshots("2026-11-13") is True
    assert calls == [("2026-11-12", {"force_refresh": True})] * 2
    assert scheduler._dragon_tiger_premarket_refresh["available"] is True


@pytest.mark.parametrize(
    "status,date,expected",
    [
        ("03", "2026-11-13", "suspended"),
        ("00", "2026-11-13", "trading"),
        ("03", "2026-11-12", "unknown"),
        ("", "2026-11-13", "unknown"),
    ],
)
def test_zero_ohlc_requires_current_explicit_status_to_identify_suspension(
    status, date, expected
):
    import pandas as pd

    from app.services.data.realtime_market import RealtimeMarketSnapshot
    from app.services.data.sina_realtime_provider import SinaRealtimeProvider
    from app.services.paper_trading_intraday import _build_intraday_daily_bars

    parts = (
        ["英力特", "0", "11", "0", "0", "0"] + ["0"] * 24 + [date, "15:00:00", status]
    )
    raw = 'var hq_str_sz000635="' + ",".join(parts) + '";'
    payload = SinaRealtimeProvider()._parse_response(raw)["000635"]
    snapshot = RealtimeMarketSnapshot(symbol="000635")
    snapshot.merge(payload, "sina")
    snapshot.merge({"last_price": 11.0}, "tencent")
    stats = {}
    assert (
        _build_intraday_daily_bars(
            None,
            "000635",
            "2026-11-01",
            "2026-11-13",
            snapshot,
            bars_cache={
                "000635": pd.DataFrame([{"date": "2026-11-12", "close": 22.0}])
            },
            stats=stats,
        )
        is None
    )
    detail = stats["quote_price_fields_missing_details"][0]
    assert detail["trading_status"] == expected
    assert detail["missing_fields"] == ["open_price", "high_price", "low_price"]
    assert stats.get("quote_suspended", 0) == int(expected == "suspended")
    assert detail["field_sources"]["last_price"] == "tencent"
    assert detail["source_statuses"]["sina"]["raw_status"] == status


@pytest.mark.parametrize("previous_close", [float("nan"), float("inf")])
def test_missing_price_alignment_diagnostics_remain_persistable(previous_close):
    import json

    import pandas as pd

    from app.services.data.realtime_market import RealtimeMarketSnapshot
    from app.services.paper_trading_intraday import _build_intraday_daily_bars

    snapshot = RealtimeMarketSnapshot(symbol="600000", last_price=11.0, prev_close=11.0)
    stats = {}
    assert (
        _build_intraday_daily_bars(
            None,
            "600000",
            "2026-11-01",
            "2026-11-13",
            snapshot,
            bars_cache={
                "600000": pd.DataFrame(
                    [{"date": "2026-11-12", "close": previous_close}]
                )
            },
            stats=stats,
        )
        is None
    )
    assert stats["price_alignment_missing_details"][0]["hfq_prev_close"] is None
    json.dumps(stats, allow_nan=False)


def test_event_coverage_after_dragon_reorder_and_across_ticks(monkeypatch, tmp_path):
    """真实预加载顺序；隔离外部源、验证增量参数以及失败后的再次获取。"""
    from datetime import datetime
    from threading import Barrier, get_ident
    from time import monotonic
    from types import SimpleNamespace as NS
    from zoneinfo import ZoneInfo

    from app.domain.strategies.registry import get_registry
    from app.services import paper_trading_intraday as m
    import json
    import sqlite3
    import pandas as pd
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.core.config import settings
    from app.db.models import EventScoreSnapshot, DecisionSnapshot
    from app.services.data.event_provider import RawEventItem, EventDataProvider
    from app.services.data.realtime_market import RealtimeMarketSnapshot
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.intraday_load_guard import (
        IntradayLoadDecision,
        IntradayLoadGuard,
        IntradayLoadMode,
        IntradayLoadState,
    )

    target, other = "000678", "600000"
    event = RawEventItem("risk", target, "regulatory", "股票交易异常波动暨风险提示公告")
    calls = []

    def fetch(day, *, target_symbols, **kw):
        assert kw["intraday"] is True
        calls.append(set(target_symbols))
        if len(calls) == 2:
            return ProviderResult(ProviderStatus.ERROR)
        return ProviderResult(
            ProviderStatus.OK,
            [event] if target in target_symbols else [],
            {"coverage_complete_symbols": list(target_symbols)},
        )

    path = tmp_path / "event-decisions.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    for model in (EventScoreSnapshot, DecisionSnapshot):
        model.__table__.create(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr("app.db.engine.SessionLocal", sessions)
    monkeypatch.setattr(type(settings), "llm_enabled", property(lambda self: False))
    provider = EventDataProvider()
    monkeypatch.setattr(provider, "fetch_market_events", fetch)
    monkeypatch.setattr(
        provider, "load_index_rebalance_events", lambda *a, **kw: ([], {})
    )
    registry = get_registry()
    service = NS(
        registry=registry,
        _get_event_provider=lambda: provider,
        provider=NS(
            market_flow=NS(
                get_dragon_tiger_standardized=lambda *a: ProviderResult(
                    ProviderStatus.OK, [{"symbol": target, "net_buy": 1e8}]
                )
            )
        ),
    )
    # 必须在龙虎榜重排后与日线并行，日线和交易会话留在主线程。
    main = get_ident()
    overlap = Barrier(2, timeout=3)
    prefetched = []

    def prefetch(symbols, day, *, max_seconds):
        prefetched.append((list(symbols), day))
        overlap.wait()

    def history(service, symbols, **kwargs):
        assert get_ident() == main
        overlap.wait()
        assert prefetched[-1] == (list(symbols), "2026-11-27")
        return {}

    monkeypatch.setattr(m, "_get_intraday_daily_bars_for_tick", history)
    monkeypatch.setattr(m, "_get_prev_trade_date_cached", lambda *a: "2026-11-26")
    for key in ("_dragon_tiger_lane_cache", "_event_lane_cache"):
        monkeypatch.setattr(m, key, m.IntradayLaneCache(key))
    monkeypatch.setattr(m, "_symbol_event_view_cache", {})
    monkeypatch.setattr(
        m, "_event_lane_short_circuit", m.IntradayLaneShortCircuit("events")
    )
    guard = object.__new__(IntradayLoadGuard)

    def run(initial, pool, holdings):
        s = m._IntradayTickState(
            service,
            5,
            datetime(2026, 11, 27, 9, 45, tzinfo=ZoneInfo("Asia/Shanghai")),
            False,
            monotonic(),
            60,
            "2026-11-27",
            "test",
            session=NS(id=5),
            strategies={
                c: registry.get_instance(c)
                for c in ("regulatory_risk_suppression", "dragon_tiger")
            },
            gateway=NS(prefetch_snapshots=lambda *a, **kw: None),
            local_positions=holdings,
            load_guard=guard,
            load_decision=IntradayLoadDecision(
                IntradayLoadState.closed,
                IntradayLoadMode.normal,
                "test",
                1,
                disabled_data_lanes=("xueqiu_hot_stock",),
            ),
            candidates=initial,
            execution_candidates=pool,
            tick_coordinator=NS(prefetch=prefetch),
            requirements=NS(need_minute_bars=False, need_sector_data=False),
        )
        m._step_warmup_intraday_lanes(s)
        assert prefetched[-1][0] == s.candidates
        return s

    rounds = [
        ([other], [other], {}),
        ([other], [other, target], {}),
        ([other], [other, target], {}),
        ([target], [target], {target: NS(quantity=600)}),
    ]

    # 不执行派单：走真实单票事件视图、策略聚合及决策写入，另开连接读回。
    service.candidates = NS(build_strategy_extra_context=lambda *a, **kw: {})
    monkeypatch.setattr(m, "_decision_write_fingerprints", {})
    with sessions() as service.db:
        for minute, inputs in enumerate(rounds, 45):
            state = run(*inputs)
            symbol = state.candidates[0]
            state.cross_section_factors = {}
            state.intraday_daily_bars_cache = {
                symbol: pd.DataFrame([{"date": "2026-11-26", "close": 21.96}])
            }
            state.gateway.get_snapshot = lambda s, **kw: RealtimeMarketSnapshot(
                s,
                last_price=22,
                open_price=23,
                high_price=23.31,
                low_price=21.28,
                prev_close=21.96,
            )
            state.group = NS(
                signal_threshold=0.52,
                avoid_policy="block_only",
                weight_mode="triggered_relative",
                action_policy={},
            )
            state.decision_time = state.now_cst.replace(minute=minute)
            m._step_evaluate_intraday_symbols(state)
            assert state.decision_rows_written == 1
    with sqlite3.connect(path) as db:
        rows = db.execute(
            "select symbol, final_action, extra, avoid_hits from decision_snapshots order by decision_time"
        ).fetchall()
        coverage = [
            json.loads(r[2])["market_data_quality"]["announcement_coverage"]
            for r in rows
        ]
        assert [r[0] for r in rows] == [other, target, target, target]
        assert calls == [{other}, {target}, {target}]
        assert [c["lane_source"] for c in coverage] == [
            "fresh",
            "fetch_empty_stale",
            "fresh",
            "cache",
        ]
        assert [c["confirmed"] for c in coverage] == [True, False, True, True]
        assert [c["scores"] for c in coverage] == [
            {},
            {},
            {"risk": -0.45},
            {"risk": -0.45},
        ]
        assert [r[1] for r in rows[2:]] == ["block_new_entry", "exit"]
        assert all(
            json.loads(r[3])[0]["strategy_code"] == "regulatory_risk_suppression"
            for r in rows[2:]
        )
        assert db.execute(
            "select symbol,score,frozen from event_score_snapshots"
        ).fetchall() == [(target, -0.45, 1)]
    engine.dispose()


def test_single_day_amounts_do_not_sum_listing_reasons():
    import pandas as pd
    from app.services.data.akshare_market_flow_provider import MarketFlowProvider

    frame = pd.DataFrame(
        [
            {"代码": code, "上榜原因": reason, "净买额": net, "净买额占总成交比": 99}
            for code, reason, net in [
                ("000678", "日涨幅偏离值达到7%的前5只证券", 286557511.27),
                ("000678", "日振幅值达到15%的前5只证券", 286557511.27),
                ("000678", "连续三个交易日累计上涨", 115530000),
                ("002197", "连续三个交易日累计上涨", 1),
                ("600000", "日换手率", 286557511.27),
                ("600001", "原因未知", 42),
                ("600002", "日涨幅", 15),
                ("600002", "日振幅", 14),
            ]
        ]
    )
    rows, audit = MarketFlowProvider._standardize_dragon_tiger_df(frame)
    assert [(r["symbol"], r["net_buy"]) for r in rows] == [
        ("000678", 286557511.27),
        ("600000", 286557511.27),
    ]
    assert audit == {
        "raw_rows": 8,
        "multi_day_rows": 2,
        "unknown_period_rows": 1,
        "duplicate_rows": 1,
        "invalid_rows": 0,
        "conflicting_symbols": ["600002"],
    }


@pytest.mark.parametrize(
    ("ts", "pct", "expected"),
    [
        ("20261127102600", "19.64", 0.1964),
        ("20261127102600", "0", 0.0),
        ("20261126150000", "26.3974", None),
        ("", "22", None),
    ],
)
def test_final_prefetch_turnover_replaces_neither_price_nor_missing_with_t1(
    monkeypatch, ts, pct, expected
):
    import pandas as pd
    from types import SimpleNamespace as NS
    from app.core.config import settings
    from app.services.data.realtime_market import RealtimeMarketDataProvider
    from app.services.data.tencent_realtime_provider import TencentRealtimeProvider
    from app.services.paper_trading_intraday import _build_intraday_daily_bars
    from app.domain.factors.base import FactorContext
    from app.domain.factors.momentum import compute_turnover_rate

    monkeypatch.setattr(settings, "pytdx_enabled", False)
    gateway = RealtimeMarketDataProvider(
        bridge=None, akshare_provider=None, baostock_factory=lambda: None
    )
    code = "000678"
    day = "2026-11-27"
    prices = dict(
        last_price=22,
        prev_close=21.96,
        open_price=23,
        high_price=23.31,
        low_price=21.28,
    )
    gateway._sina = NS(batch_get_quote_snapshots=lambda codes: {code: prices})
    cells = [""] * 39
    cells[3] = "21.99"
    cells[30] = ts
    cells[38] = pct
    actual = TencentRealtimeProvider()._parse_response(
        'v_sz000678="' + "~".join(cells) + '";'
    )
    calls = []
    gateway._tencent = NS(
        batch_get_quote_snapshots=lambda codes: calls.append(codes) or actual
    )
    gateway.prefetch_snapshots([code], turnover_trade_date=day)
    snap = gateway.get_snapshot(code, include_bridge=False)
    stats = {}
    bars = _build_intraday_daily_bars(
        None,
        code,
        "2026-11-26",
        day,
        snap,
        {
            code: pd.DataFrame(
                [{"date": "2026-11-26", "close": 100, "turnover_rate": 0.263974}]
            )
        },
        stats=stats,
    )
    factor = compute_turnover_rate(
        FactorContext(symbol=code, trade_date=day, daily_bars=bars)
    )
    assert (
        calls == [[code]]
        and snap.last_price == 22
        and bars.iloc[0]["turnover_rate"] == 0.263974
    )
    if expected is None:
        assert (
            not factor.available
            and pd.isna(bars.iloc[-1]["turnover_rate"])
            and stats["turnover_missing"] == 1
        )
    else:
        assert (
            factor.available
            and factor.value == pytest.approx(expected)
            and snap.field_sources["turnover_rate"] == "tencent"
        )


@pytest.mark.parametrize("total,complete", [(1, True), (2, False)])
def test_partial_cninfo_and_szse_pages_only_confirm_complete_market(
    monkeypatch, total, complete
):
    from types import SimpleNamespace as NS
    from app.services.data.event_provider import EventDataProvider
    from app.services.data import (
        cninfo_provider as cn,
        szse_announcement_provider as sz,
    )

    ep = EventDataProvider()
    monkeypatch.setattr(ep._get_cninfo(), "_throttle", lambda: None)
    monkeypatch.setattr(sz.time, "sleep", lambda _: None)

    def post(url, **kwargs):
        if "data" in kwargs:  # 巨潮沪市已取完，深市被页数上限截断
            is_sz = kwargs["data"]["column"] == "szse"
            payload = {
                "announcements": [
                    {
                        "secCode": "000001",
                        "announcementId": "1",
                        "announcementTime": 1795708800000,
                        "announcementTitle": "无关公告",
                    }
                ]
                if is_sz
                else [],
                "totalRecordNum": 2 if is_sz else 0,
                "hasMore": is_sz,
            }
        else:
            rows = (
                [
                    {
                        "secCode": ["000001", "000678"],
                        "title": "股票交易异常波动暨风险提示公告",
                        "id": "test",
                    }
                ]
                if kwargs["json"]["pageNum"] == 1
                else []
            )
            payload = {"announceCount": total, "data": rows}
        return NS(raise_for_status=lambda: None, json=lambda: payload)

    monkeypatch.setattr(cn.requests, "post", post)
    result = ep.fetch_market_events(
        "2026-11-27", max_pages=1, target_symbols={"000678", "600000"}
    )
    assert result.available and [e.symbol for e in result.data] == ["000678"]
    assert result.query_info["coverage_complete_symbols"] == (
        ["000678", "600000"] if complete else ["600000"]
    )


def test_intraday_szse_resumes_without_blocking_or_certifying_missing_page(monkeypatch):
    from threading import Event
    from types import SimpleNamespace as NS

    from app.services.data import szse_announcement_provider as sz
    from app.services.data.event_provider import EventDataProvider
    from app.services.data.provider_base import ProviderResult, ProviderStatus

    day, target, empty = "2026-12-15", "000678", "000001"
    total = 1420
    now = 0.0
    monkeypatch.setattr(sz, "time", NS(monotonic=lambda: now, sleep=lambda _: None))
    source = sz.SzseAnnouncementProvider()
    monkeypatch.setattr(sz, "intraday_szse", source)
    entered, release, finished = Event(), Event(), Event()
    calls = []
    refresh = source._refresh

    def run(*args):
        try:
            refresh(*args)
        finally:
            finished.set()

    def page(date, n):
        assert date == day
        calls.append(n)
        if n == 33 and calls.count(n) == 1:
            entered.set()
            assert release.wait(3)
            raise TimeoutError("page 33")
        return [
            {
                "id": str(i),
                "secCode": [target if i == total else "000002"],
                "title": "公告",
                "publishTime": day,
            }
            for i in range(30 * (n - 1) + 1, min(30 * n, total) + 1)
        ], total

    monkeypatch.setattr(source, "_refresh", run)
    monkeypatch.setattr(sz.SzseAnnouncementProvider, "_fetch_page", staticmethod(page))

    def read():
        # 服务每轮重建，不能因此丢失交易所后台任务或从头再拉。
        provider = EventDataProvider()
        monkeypatch.setattr(
            provider._get_cninfo(),
            "query_announcements",
            lambda **kw: ProviderResult(ProviderStatus.MISSING_DATA),
        )
        return provider.fetch_market_events(
            day, target_symbols={target, empty}, intraday=True
        )

    try:
        assert read().query_info["coverage_complete_symbols"] == []
        assert entered.wait(3)
        busy = read().query_info
        assert busy["coverage_complete_symbols"] == []
        assert busy["szse_supplement"]["reason"] == "fetching"
        assert busy["szse_supplement"]["unique_rows"] == 960
    finally:
        release.set()
    assert finished.wait(3)
    failed = read().query_info
    assert failed["coverage_complete_symbols"] == []
    assert failed["szse_supplement"]["reason"] == "TimeoutError"
    finished.clear()
    now += 61
    read()
    assert finished.wait(3)
    for _ in range(2):
        result = read()
        assert result.query_info["coverage_complete_symbols"] == [empty, target]
        assert result.query_info["szse_supplement"]["start_page"] == 33
        assert result.query_info["szse_supplement"]["unique_rows"] == total
        assert [event.symbol for event in result.data] == [target]
    assert calls == [*range(1, 34), *range(33, 49)]


@pytest.mark.parametrize("source", ["cninfo", "szse"])
def test_complete_pages_do_not_certify_interrupted_event_conversion(
    monkeypatch, source
):
    from types import SimpleNamespace as NS
    from app.services.data.event_provider import EventDataProvider
    from app.services.data.provider_base import ProviderResult, ProviderStatus

    provider = EventDataProvider()
    target = "000678" if source == "szse" else "600000"
    monkeypatch.setattr(
        provider._get_sse(), "fetch", lambda d: ([], {"complete": False})
    )
    # 终页已经收到，但后一条源记录不能转换；已转换的阳性记录仍然可用。
    good = NS(
        sec_code=target,
        title="风险提示公告",
        pdf_url=None,
        announcement_time="2026-11-27",
        announcement_id="1",
    )
    primary = ProviderResult(
        ProviderStatus.OK,
        [good, NS()] if source == "cninfo" else [],
        {"complete_columns": ["sse"]},
    )
    monkeypatch.setattr(
        provider._get_cninfo(), "query_announcements", lambda **kw: primary
    )
    monkeypatch.setattr(
        provider._get_szse(),
        "query_with_coverage",
        lambda *args: (
            [
                {
                    "event_fingerprint": "ok",
                    "symbol": target,
                    "raw_text": "风险提示公告",
                },
                {"event_fingerprint": "bad"},
            ],
            True,
        ),
    )
    result = provider.fetch_market_events("2026-11-27", target_symbols={target})
    assert [e.symbol for e in result.data] == [target]
    assert result.query_info["coverage_complete_symbols"] == []


@pytest.mark.parametrize(
    "gm_dates,expected_source,expected_close",
    [
        (["2026-11-09", "2026-11-10", "2026-11-11"], "gm_provider", [8.1, 8.2, 8.3]),
        (["2026-11-10"], "disk_cache+akshare_incremental", [11.36, 11.14]),
    ],
)
def test_adjusted_history_never_stitches_fallback_into_sina(
    monkeypatch, gm_dates, expected_source, expected_close
):
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus

    cache = _ProviderCache()
    disk = cache._disk = Mock()
    days = ["2026-11-09", "2026-11-10", "2026-11-11"]
    disk.get_daily_bars_partial.return_value = pd.DataFrame(
        {"date": [days[0], days[2]], "close": [11.36, 11.14]}
    )
    bars = module.BarsProvider(cache)
    monkeypatch.setattr(bars, "_get_expected_trade_dates", lambda *_: days)
    monkeypatch.setattr(
        bars,
        "_fetch_daily_bars_sina",
        lambda *_: ProviderResult(ProviderStatus.MISSING_DATA),
    )
    monkeypatch.setattr(module.settings, "stockdb_enabled", False)
    fallback = Mock()
    fallback.get_daily_bars.return_value = ProviderResult(
        ProviderStatus.OK,
        pd.DataFrame(
            {
                "date": gm_dates,
                "close": [dict(zip(days, [8.1, 8.2, 8.3]))[d] for d in gm_dates],
            }
        ),
        {"source": "gm_provider"},
    )
    monkeypatch.setattr(module, "_get_gm_provider", lambda: fallback)
    persist = Mock()
    monkeypatch.setattr(bars, "_persist_daily_bars_to_db", persist)

    for _ in range(2):  # 请求及后续内存命中须遵守同一写入资格。
        r = bars.get_daily_bars("600248", days[0], days[-1])
        assert (
            r.status == ProviderStatus.DEGRADED
            and r.query_info["source"] == expected_source
        )
        assert list(r.data.close) == expected_close
    fallback.get_daily_bars.assert_called_once_with("600248", days[0], days[-1], "hfq")
    if expected_source == "gm_provider":
        disk.put_daily_bars.assert_not_called()
        persist.assert_not_called()
    else:
        # 增量上游未返回任何新行时不得把已缓存旧历史重新发布到 Redis，但仍触发 PG 幂等同步核对。
        disk.put_daily_bars.assert_not_called()
        assert list(persist.call_args.args[-1].close) == expected_close


def test_cold_and_warm_partial_sina_fallback_consistency_and_suspension(monkeypatch):
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus

    days = ["2026-11-09", "2026-11-10", "2026-11-11"]
    sina_partial = pd.DataFrame(
        {"date": [days[0], days[2]], "close": [11.36, 11.14]}
    )

    # 1) 冷取：新浪缺日 + GM 整段覆盖 -> 返回 GM DEGRADED，内存复用，不写 Redis/PG
    # 2) 冷取：新浪缺日 + GM 仅 1 日 + StockDB 整段覆盖 -> 跨过残缺 GM 走 StockDB DEGRADED，不写 Redis/PG
    # 3) 冷取：三源皆缺（停牌）-> 保留新浪真实不完整序列并标 DEGRADED，仅写规范新浪
    # 4) 热缓存缺口：GM 仅 1 日 + StockDB 整段覆盖 -> 与冷取一致走 StockDB DEGRADED
    cases = [
        (
            "600901",
            None,
            pd.DataFrame(
                {"date": days, "close": [8.1, 8.2, 8.3], "turnover_rate": [0.02] * 3}
            ),
            None,
            "gm_provider",
            [8.1, 8.2, 8.3],
            False,
        ),
        (
            "600902",
            None,
            pd.DataFrame(
                {"date": [days[1]], "close": [8.2], "turnover_rate": [0.02]}
            ),
            pd.DataFrame({"date": days, "close": [6.8, 6.7, 6.6]}),
            "stockdb",
            [6.8, 6.7, 6.6],
            False,
        ),
        (
            "600903",
            None,
            pd.DataFrame(
                {
                    "date": [days[0], days[2]],
                    "close": [8.1, 8.3],
                    "turnover_rate": [0.02] * 2,
                }
            ),
            pd.DataFrame({"date": [days[0], days[2]], "close": [6.8, 6.6]}),
            "sina",
            [11.36, 11.14],
            True,
        ),
        (
            "600902",
            sina_partial,
            pd.DataFrame(
                {"date": [days[1]], "close": [8.2], "turnover_rate": [0.02]}
            ),
            pd.DataFrame({"date": days, "close": [6.8, 6.7, 6.6]}),
            "stockdb",
            [6.8, 6.7, 6.6],
            False,
        ),
    ]
    monkeypatch.setattr(module.settings, "stockdb_enabled", True)
    monkeypatch.setattr(
        module.settings, "stockdb_daily_price_fallback_enabled", True
    )

    for sym, redis_seed, gm_df, sdb_df, exp_src, exp_close, exp_shared in cases:
        cache = _ProviderCache()
        disk = cache._disk = Mock()
        disk.get_daily_bars_partial.return_value = redis_seed
        bars = module.BarsProvider(cache)
        monkeypatch.setattr(bars, "_get_expected_trade_dates", lambda *_: days)
        monkeypatch.setattr(
            bars,
            "_fetch_daily_bars_sina",
            (
                lambda *_, _seed=redis_seed: ProviderResult(ProviderStatus.MISSING_DATA)
                if _seed is not None
                else ProviderResult(
                    ProviderStatus.OK, sina_partial.copy(), {"source": "sina"}
                )
            ),
        )
        gm_mock = Mock()
        gm_mock.get_daily_bars.return_value = ProviderResult(
            ProviderStatus.OK, gm_df, {"source": "gm_provider", "gm_adjust": 2}
        )
        sdb_mock = Mock()
        sdb_mock.get_daily_bars_hfq.return_value = (
            ProviderResult(ProviderStatus.OK, sdb_df, {"actual_adjust": "hfq"})
            if sdb_df is not None
            else ProviderResult(ProviderStatus.MISSING_DATA)
        )
        sdb_mock.get_daily_bars.return_value = ProviderResult(
            ProviderStatus.MISSING_DATA
        )
        monkeypatch.setattr(module, "_get_gm_provider", lambda _gm=gm_mock: _gm)
        monkeypatch.setattr(
            module, "_get_stockdb_provider", lambda _sdb=sdb_mock: _sdb
        )
        persist = Mock(return_value=True)
        monkeypatch.setattr(bars, "_persist_daily_bars_to_db", persist)

        for _ in range(2):
            res = bars.get_daily_bars(sym, days[0], days[-1], "hfq")
            assert res.status == ProviderStatus.DEGRADED
            assert res.query_info["source"] == exp_src
            assert list(res.data.close) == exp_close
        gm_mock.get_daily_bars.assert_called_once_with(
            sym, days[0], days[-1], "hfq"
        )
        if exp_shared:
            assert res.query_info.get("missing_trade_dates") == ["2026-11-10"]
            assert disk.put_daily_bars.call_count == 1
            assert persist.call_count == 1  # 第二次内存命中不得重复上写 PG
        else:
            disk.put_daily_bars.assert_not_called()
            persist.assert_not_called()


def test_daily_bars_holiday_calendar_and_batch_pg_sync_idempotency(monkeypatch):
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.gm_provider import GmProvider
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.data.redis_cache import MarketDataRedisCache

    days = ["2026-11-09", "2026-11-10", "2026-11-11"]

    # 1) 不完整交易日历不伪装成空交易日；休市空区间单票与批量均零价格上游
    cache = _ProviderCache()
    bars = module.BarsProvider(cache)
    monkeypatch.setattr(
        bars,
        "get_trade_calendar",
        lambda *a, **k: ProviderResult(
            ProviderStatus.DEGRADED, [], {"coverage_complete": False}
        ),
    )
    assert bars._get_expected_trade_dates(days[0], days[-1]) is None

    monkeypatch.setattr(
        bars,
        "get_trade_calendar",
        lambda *a, **k: ProviderResult(
            ProviderStatus.OK, [], {"coverage_complete": True}
        ),
    )
    sina_mock = Mock()
    monkeypatch.setattr(bars, "_fetch_daily_bars_sina", sina_mock)
    sdb_holiday_mock = Mock()
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: sdb_holiday_mock)
    holiday = bars.get_daily_bars("600248", "2026-11-28", "2026-11-29", "hfq")
    assert holiday.status == ProviderStatus.MISSING_DATA
    assert holiday.query_info["source"] == "trade_calendar_empty"
    out_hol, st_hol = bars.preload_runtime_daily_bars(
        ["600248", "601906"], "2026-11-28", "2026-11-29", max_workers=1
    )
    assert out_hol == {}
    assert st_hol["calendar_status"] == "verified_holiday"
    assert st_hol["missing"] == 2 and st_hol["ok"] == 0
    sina_mock.assert_not_called()
    sdb_holiday_mock.get_daily_ohlcv_cross_section.assert_not_called()

    # 2) 批量 Redis 全命中：首次补齐 PG 缺日与受影响次日派生列，二次命中/重启零改写
    full_ohlc_df = pd.DataFrame(
        {
            "date": days,
            "open": [11.36, 11.19, 11.14],
            "high": [11.41, 11.24, 11.19],
            "low": [11.31, 11.14, 11.09],
            "close": [11.36, 11.19, 11.14],
            "turnover_rate": [0.02] * 3,
        }
    )
    cache2 = _ProviderCache()
    disk = cache2._disk = Mock()
    disk.get_daily_bars_partial.return_value = full_ohlc_df.copy()
    bars2 = module.BarsProvider(cache2)
    monkeypatch.setattr(bars2, "_get_expected_trade_dates", lambda *_: days)
    sdb_mock = Mock()
    sdb_mock.get_daily_ohlcv_cross_section.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: sdb_mock)
    # 模拟 PG 已有 11-09 与跨缺日误算的 11-11，缺失 11-10
    db_rows: dict[str, dict[str, tuple[float | None, float | None, float | None]]] = {
        "600904": {
            days[0]: (None, None, None),
            days[2]: (-1.9366197183, 0.8802816901, -0.22),
        }
    }
    monkeypatch.setattr(
        module.BarsProvider,
        "_query_existing_db_rows",
        staticmethod(
            lambda syms, lo, hi: {s: dict(db_rows.get(s, {})) for s in syms}
        ),
    )
    persisted_batches: list[list[str]] = []
    persisted_frames: list[pd.DataFrame] = []

    def fake_persist(sym, df):
        dates = list(df["__bt_date_key"])
        persisted_batches.append(dates)
        persisted_frames.append(df.copy())
        for _, row in df.iterrows():
            td = str(row["__bt_date_key"])[:10]
            db_rows.setdefault(sym, {})[td] = (
                None if pd.isna(row.get("pct_change")) else float(row["pct_change"]),
                None if pd.isna(row.get("amplitude")) else float(row["amplitude"]),
                None if pd.isna(row.get("change")) else float(row["change"]),
            )
        return True

    monkeypatch.setattr(bars2, "_persist_daily_bars_to_db", fake_persist)
    _, st1 = bars2.preload_runtime_daily_bars(
        ["600904"], days[0], days[-1], max_workers=1
    )
    _, st2 = bars2.preload_runtime_daily_bars(
        ["600904"], days[0], days[-1], max_workers=1
    )
    res_direct = bars2.get_daily_bars("600904", days[0], days[-1], "HFQ")
    assert st1["disk_hit"] == 1 and st2["disk_hit"] == 1
    assert st1["coverage_verified_complete"] == 1 and st1["degraded"] == 0
    # 补齐 11-10 同时更新次日 11-11 的派生列，但不触碰无关首日 11-09
    assert persisted_batches == [[days[1], days[2]]]
    upserted = persisted_frames[0].set_index("__bt_date_key")
    assert abs(float(upserted.loc[days[2], "pct_change"]) - ((11.14 / 11.19 - 1) * 100)) < 1e-6
    assert abs(float(upserted.loc[days[2], "change"]) - (11.14 - 11.19)) < 1e-6
    assert abs(float(upserted.loc[days[2], "amplitude"]) - (0.10 / 11.19 * 100)) < 1e-6
    assert list(res_direct.data.close) == [11.36, 11.19, 11.14]

    # 新 provider（模拟进程重启）在 PG 已有准确派生值时也不重上写
    cache3 = _ProviderCache()
    disk3 = cache3._disk = Mock()
    disk3.get_daily_bars_partial.return_value = full_ohlc_df.copy()
    bars3 = module.BarsProvider(cache3)
    monkeypatch.setattr(bars3, "_get_expected_trade_dates", lambda *_: days)
    monkeypatch.setattr(bars3, "_persist_daily_bars_to_db", fake_persist)
    bars3.preload_runtime_daily_bars(["600904"], days[0], days[-1], max_workers=1)
    bars3.get_daily_bars("600904", days[0], days[-1], "hfq")
    assert persisted_batches == [[days[1], days[2]]]

    # 缺日或日历未知时不得伪造跨缺日单日涨跌
    gap_df = full_ohlc_df.iloc[[0, 2]].reset_index(drop=True)
    for col in ("pct_change", "amplitude", "change"):
        gap_df[col] = None
    derived_known_gap = module.BarsProvider._derive_derived_daily_fields(
        gap_df, expected_trade_dates=days
    )
    assert pd.isna(derived_known_gap.iloc[1]["pct_change"])
    assert pd.isna(derived_known_gap.iloc[1]["amplitude"])
    assert pd.isna(derived_known_gap.iloc[1]["change"])
    derived_unknown_cov = module.BarsProvider._derive_derived_daily_fields(
        gap_df, expected_trade_dates=None
    )
    assert pd.isna(derived_unknown_cov.iloc[1]["pct_change"])
    assert pd.isna(derived_unknown_cov.iloc[1]["amplitude"])
    assert pd.isna(derived_unknown_cov.iloc[1]["change"])

    # 3) adjust 别名大小写 + 日期 compact/ISO 双格式归一化一致（含严格 ISO 模拟桥）
    rc = object.__new__(MarketDataRedisCache)
    assert rc._daily_key("600248", "HFQ") == "daily:600248:hfq:sina-v2"
    assert rc._daily_key("600248", "QFQ") == "daily:600248:qfq:sina-v2"
    assert rc._daily_key("600248", "RAW") == "daily:600248:"
    assert rc._daily_key("600248", "None") == "daily:600248:"
    gm = GmProvider()
    bridge = Mock()
    bridge.get_market_history.return_value = {"items": []}
    monkeypatch.setattr(gm, "_get_bridge", lambda: bridge)
    monkeypatch.setattr(
        "app.services.data.gm_provider._is_enabled", lambda: True
    )
    for adj, exp_gm in [("HFQ", 2), ("QFQ", 1), ("RAW", 0), ("none", 0), ("", 0)]:
        r_gm = gm.get_daily_bars("600248", days[0], days[-1], adjust=adj)
        assert r_gm.query_info["gm_adjust"] == exp_gm
    bridge.get_market_history.reset_mock()
    gm.get_daily_bars("600248", "2026-11-09", "2026-11-11", adjust="hfq")
    gm.get_daily_bars("600248", "20261109", "20261111", adjust="hfq")
    assert bridge.get_market_history.call_count == 2
    assert (
        bridge.get_market_history.call_args_list[0].kwargs
        == bridge.get_market_history.call_args_list[1].kwargs
    )
    assert (
        bridge.get_market_history.call_args_list[1].kwargs["start_time"]
        == "2026-11-09 00:00:00"
    )
    assert (
        bridge.get_market_history.call_args_list[1].kwargs["end_time"]
        == "2026-11-11 23:59:59"
    )


def test_daily_bars_warm_raw_fallback_and_unverified_calendar_recovery(monkeypatch):
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus

    days = ["2026-11-09", "2026-11-10", "2026-11-11"]
    raw_df = pd.DataFrame(
        {"date": days, "close": [2.60, 2.56, 2.55], "turnover_rate": [0.02] * 3}
    )
    hfq_df = pd.DataFrame(
        {"date": days, "close": [11.36, 11.19, 11.14], "turnover_rate": [0.02] * 3}
    )

    # 1) 未复权部分缓存命中（已有首日）：Sina+GM 报错时退整段 StockDB，全失败不返回陈旧首日
    cache = _ProviderCache()
    disk = cache._disk = Mock()
    disk.get_daily_bars_partial.return_value = raw_df.iloc[[0]].copy()
    disk.get_daily_bars_cached_range.return_value = (days[0], days[0])
    bars = module.BarsProvider(cache)
    monkeypatch.setattr(bars, "_get_expected_trade_dates", lambda *_: days)
    monkeypatch.setattr(
        bars,
        "_fetch_daily_bars_sina",
        lambda *a, **k: ProviderResult(
            ProviderStatus.ERROR, error_message="sina timeout"
        ),
    )
    gm_mock = Mock()
    gm_mock.get_daily_bars.return_value = ProviderResult(
        ProviderStatus.ERROR, error_message="gm timeout"
    )
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)
    sdb_mock = Mock()
    sdb_mock.get_daily_bars.return_value = ProviderResult(
        ProviderStatus.OK, raw_df.copy(), {"actual_adjust": "none"}
    )
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: sdb_mock)

    res_sdb = bars.get_daily_bars("601902", days[0], days[-1], "", persist_to_db=False)
    assert res_sdb.status == ProviderStatus.DEGRADED
    assert res_sdb.query_info["source"] == "stockdb"
    assert res_sdb.query_info["coverage_status"] == "verified_complete"
    assert list(res_sdb.data.close) == [2.60, 2.56, 2.55]
    disk.put_daily_bars.assert_not_called()

    # 若 StockDB 也失败，绝不返回陈旧的 11-09 缓存价
    cache_err = _ProviderCache()
    disk_err = cache_err._disk = Mock()
    disk_err.get_daily_bars_partial.return_value = raw_df.iloc[[0]].copy()
    disk_err.get_daily_bars_cached_range.return_value = (days[0], days[0])
    bars_err = module.BarsProvider(cache_err)
    monkeypatch.setattr(bars_err, "_get_expected_trade_dates", lambda *_: days)
    monkeypatch.setattr(
        bars_err,
        "_fetch_daily_bars_sina",
        lambda *a, **k: ProviderResult(
            ProviderStatus.ERROR, error_message="sina timeout"
        ),
    )
    sdb_empty = Mock()
    sdb_empty.get_daily_bars.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: sdb_empty)
    res_err = bars_err.get_daily_bars(
        "601902", days[0], days[-1], "", persist_to_db=False
    )
    assert res_err.status == ProviderStatus.ERROR and not res_err.available

    # 2) 日历不可验证不出 OK、不用 4h 锁死；同进程日历恢复后立即重验并补齐缺日
    cache_cal = _ProviderCache()
    store: dict[tuple[str, str], pd.DataFrame] = {}

    class _MemDisk:
        def get_daily_bars_partial(self, sym, sd, ed, adj="hfq"):
            df = store.get((sym, adj))
            if df is None:
                return None
            return df[(df["date"] >= sd) & (df["date"] <= ed)].reset_index(drop=True)

        def get_daily_bars_cached_range(self, sym, adj="hfq"):
            df = store.get((sym, adj))
            if df is None or df.empty:
                return None
            return str(df["date"].min())[:10], str(df["date"].max())[:10]

        def put_daily_bars(self, sym, adj, df):
            prev = store.get((sym, adj))
            merged = pd.concat([prev, df], ignore_index=True) if prev is not None else df.copy()
            store[(sym, adj)] = (
                merged.drop_duplicates(subset=["date"], keep="last")
                .sort_values("date")
                .reset_index(drop=True)
            )

    cache_cal._disk = _MemDisk()
    bars_cal = module.BarsProvider(cache_cal)
    cal_mode = {"full": False}
    sina_calls: list[tuple[str, str, str]] = []

    def _cal(sd, ed, *a, **k):
        if not cal_mode["full"]:
            return ProviderResult(
                ProviderStatus.DEGRADED, days[:2], {"coverage_complete": False}
            )
        return ProviderResult(ProviderStatus.OK, days, {"coverage_complete": True})

    def _sina(sym6, sd, ed, adj, query):
        sina_calls.append((sym6, sd, ed))
        src = hfq_df.iloc[[0, 2]] if not cal_mode["full"] else hfq_df
        sub = src[
            (src["date"].str.replace("-", "") >= sd)
            & (src["date"].str.replace("-", "") <= ed)
        ].reset_index(drop=True)
        return ProviderResult(ProviderStatus.OK, sub, {**query, "source": "sina"})

    monkeypatch.setattr(bars_cal, "get_trade_calendar", _cal)
    monkeypatch.setattr(bars_cal, "_fetch_daily_bars_sina", _sina)
    monkeypatch.setattr(bars_cal, "_persist_daily_bars_to_db", lambda *a, **k: True)
    monkeypatch.setattr(
        module.BarsProvider,
        "_query_existing_db_rows",
        staticmethod(lambda syms, lo, hi: {s: {} for s in syms}),
    )

    r_unverified = bars_cal.get_daily_bars("601904", days[0], days[-1], "hfq")
    assert r_unverified.status == ProviderStatus.DEGRADED
    assert r_unverified.query_info["coverage_status"] == "calendar_unverified"
    assert r_unverified.query_info["coverage_complete"] is False
    # 日历仍未恢复时再查命中短缓存，不重复冲击新浪
    calls_before = len(sina_calls)
    r_still = bars_cal.get_daily_bars("601904", days[0], days[-1], "hfq")
    assert r_still.status == ProviderStatus.DEGRADED
    assert len(sina_calls) == calls_before

    # 日历与主源恢复后立即重验并补齐 11-10
    cal_mode["full"] = True
    r_recovered = bars_cal.get_daily_bars("601904", days[0], days[-1], "hfq")
    assert r_recovered.status == ProviderStatus.OK
    assert r_recovered.query_info["coverage_status"] == "verified_complete"
    assert list(r_recovered.data.close) == [11.36, 11.19, 11.14]
    assert sina_calls[-1] == ("601904", "20261110", "20261110")

    # 3) 批量入口保留可用帧与 ok 语义，同时准确区分有效/已知缺日/完整备源降级/日历不可验证
    cache_mix = _ProviderCache()
    cache_mix._disk = _MemDisk()
    bars_mix = module.BarsProvider(cache_mix)
    monkeypatch.setattr(bars_mix, "_persist_daily_bars_to_db", lambda *a, **k: True)
    monkeypatch.setattr(
        module.BarsProvider,
        "_query_existing_db_rows",
        staticmethod(lambda syms, lo, hi: {s: {} for s in syms}),
    )
    mix_cal = {"full": True}
    monkeypatch.setattr(
        bars_mix,
        "get_trade_calendar",
        lambda sd, ed, *a, **k: (
            ProviderResult(ProviderStatus.OK, days, {"coverage_complete": True})
            if mix_cal["full"]
            else ProviderResult(
                ProviderStatus.DEGRADED, days[:2], {"coverage_complete": False}
            )
        ),
    )

    def _mix_sina(sym6, sd, ed, adj, query):
        if sym6 == "601911":  # 完整新浪
            return ProviderResult(ProviderStatus.OK, hfq_df.copy(), {**query, "source": "sina"})
        if sym6 == "601912":  # 已知缺 11-10
            return ProviderResult(
                ProviderStatus.OK,
                hfq_df.iloc[[0, 2]].reset_index(drop=True),
                {**query, "source": "sina"},
            )
        if sym6 == "601913":  # 新浪缺失，GM 完整复权兜底
            return ProviderResult(ProviderStatus.MISSING_DATA, query_info=query)
        return ProviderResult(
            ProviderStatus.OK,
            hfq_df.iloc[[0, 2]].reset_index(drop=True),
            {**query, "source": "sina"},
        )

    gm_mix = Mock()
    gm_mix.get_daily_bars.side_effect = lambda sym, sd, ed, adj: (
        ProviderResult(
            ProviderStatus.OK,
            pd.DataFrame({"date": days, "close": [8.1, 8.2, 8.3], "turnover_rate": [0.02] * 3}),
            {"source": "gm_provider", "gm_adjust": 2},
        )
        if sym == "601913"
        else ProviderResult(ProviderStatus.MISSING_DATA)
    )
    sdb_mix = Mock()
    sdb_mix.get_daily_ohlcv_cross_section.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    sdb_mix.get_daily_bars_hfq.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    sdb_mix.get_daily_bars.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    monkeypatch.setattr(bars_mix, "_fetch_daily_bars_sina", _mix_sina)
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mix)
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: sdb_mix)

    out_mix, st_mix = bars_mix.preload_runtime_daily_bars(
        ["601911", "601912", "601913"], days[0], days[-1], max_workers=1
    )
    assert set(out_mix.keys()) == {"601911", "601912", "601913"}
    assert st_mix["ok"] == 3
    assert st_mix["calendar_status"] == "verified_complete"
    assert st_mix["coverage_verified_complete"] == 2  # 601911 + 完整 GM 备源 601913
    assert st_mix["coverage_known_missing_dates"] == 1  # 仅 601912
    assert st_mix["degraded"] == 2  # 601912 缺日 + 601913 GM 复权基准降级
    assert [x["symbol"] for x in st_mix["known_missing_dates_symbols"]] == ["601912"]
    assert st_mix["known_missing_dates_symbols"][0]["missing_trade_dates"] == ["2026-11-10"]
    assert [x["symbol"] for x in st_mix["degraded_fallback_symbols"]] == ["601913"]

    mix_cal["full"] = False
    out_unk, st_unk = bars_mix.preload_runtime_daily_bars(
        ["601914"], days[0], days[-1], max_workers=1
    )
    assert set(out_unk.keys()) == {"601914"}
    assert st_unk["ok"] == 1
    assert st_unk["calendar_status"] == "unverified"
    assert st_unk["calendar_unverified_reason"] == "trade_calendar_coverage_incomplete"
    assert st_unk["coverage_calendar_unverified"] == 1
    assert st_unk["calendar_unverified_symbols"] == ["601914"]


def test_raw_incremental_gm_error_retries_whole_range_and_preserves_calendar_metadata(
    monkeypatch,
):
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus

    days = ["2026-11-09", "2026-11-10", "2026-11-11"]
    prices = [2.60, 2.56, 2.55]

    def _raw_frame(target_days, *, with_turnover=True):
        rows = []
        for d, p in zip(days, prices):
            if d in target_days:
                row = {
                    "date": d,
                    "__bt_date_key": d,
                    "open": p,
                    "high": p,
                    "low": p,
                    "close": p,
                    "volume": 10000.0,
                    "amount": 25000.0,
                }
                if with_turnover:
                    row["turnover_rate"] = 0.02
                rows.append(row)
        return pd.DataFrame(rows)

    def _make_bars(gm_side_effect):
        cache = _ProviderCache()
        disk = cache._disk = Mock()
        disk.get_daily_bars_partial.return_value = _raw_frame([days[0]])
        disk.get_daily_bars_cached_range.return_value = (days[0], days[0])
        bars = module.BarsProvider(cache)
        monkeypatch.setattr(
            bars,
            "get_trade_calendar",
            lambda a, b, *args: ProviderResult(
                ProviderStatus.OK,
                [d for d in days if a <= d <= b],
                {"coverage_complete": True},
            ),
        )
        monkeypatch.setattr(
            bars,
            "_fetch_daily_bars_sina",
            lambda *a, **k: ProviderResult(
                ProviderStatus.ERROR, error_message="sina timeout"
            ),
        )
        gm_mock = Mock()
        gm_mock.get_daily_bars.side_effect = gm_side_effect
        monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)
        sdb_mock = Mock()
        sdb_mock.get_daily_bars.return_value = ProviderResult(
            ProviderStatus.MISSING_DATA
        )
        monkeypatch.setattr(module, "_get_stockdb_provider", lambda: sdb_mock)
        return bars, gm_mock, disk

    # 1) 600951: 增量 GM 10-11 报 503，但整段 GM 09-11 返回完整 3 天 -> 必须尝试整段 GM 并成功恢复
    gm_calls_951 = []

    def _gm_951(sym, sd, ed, adj):
        gm_calls_951.append((sd, ed))
        if (sd, ed) == ("2026-11-10", "2026-11-11"):
            return ProviderResult(ProviderStatus.ERROR, error_message="HTTP 503")
        return ProviderResult(
            ProviderStatus.OK, _raw_frame(days), {"source": "gm_provider"}
        )

    bars_951, _, disk_951 = _make_bars(_gm_951)
    res_951 = bars_951.get_daily_bars(
        "600951", days[0], days[-1], adjust="", persist_to_db=False
    )
    assert res_951.status == ProviderStatus.OK
    assert res_951.data["close"].tolist() == prices
    assert gm_calls_951 == [
        ("2026-11-10", "2026-11-11"),
        ("2026-11-09", "2026-11-11"),
    ]
    assert res_951.query_info["coverage_complete"] is True
    assert disk_951.put_daily_bars.called

    # 2) 600952: 增量 GM 10-11 成功且日历完整 -> 不得误报“交易日历覆盖不可验证”
    def _gm_952(sym, sd, ed, adj):
        return ProviderResult(
            ProviderStatus.OK,
            _raw_frame([d for d in days if sd <= d <= ed], with_turnover=False),
            {"source": "gm_provider"},
        )

    bars_952, _, _ = _make_bars(_gm_952)
    res_952 = bars_952.get_daily_bars(
        "600952", days[0], days[-1], adjust="", persist_to_db=False
    )
    assert res_952.available
    assert res_952.data["close"].tolist() == prices
    assert res_952.query_info["coverage_complete"] is True
    assert res_952.query_info["coverage_status"] == "verified_complete"
    assert "交易日历覆盖不可验证" not in (res_952.degrade_reason or "")
    assert "turnover_rate" in (res_952.degrade_reason or "")


def test_segmented_daily_bars_tracker_requires_verified_derived_dates(monkeypatch):
    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus

    days = ["2026-11-09", "2026-11-10", "2026-11-11"]
    full_df = pd.DataFrame(
        {
            "date": days,
            "__bt_date_key": days,
            "open": [11.36, 11.19, 11.14],
            "high": [11.41, 11.24, 11.19],
            "low": [11.31, 11.14, 11.09],
            "close": [11.36, 11.19, 11.14],
            "volume": [100000.0, 100000.0, 100000.0],
            "amount": [200000.0, 200000.0, 200000.0],
            "turnover_rate": [0.012, 0.012, 0.012],
        }
    )

    cache = _ProviderCache()
    bars = module.BarsProvider(cache)
    # 模拟分段先落 09-10（仅 10 有派生列），再单日落 11（无前收故 11 尚无派生列）
    bars._mark_dates_persisted("600921", {"2026-11-09", "2026-11-10"}, {"2026-11-10"})
    bars._mark_dates_persisted("600921", {"2026-11-11"}, set())

    # 单纯日期集合已覆盖 3 天，但 11 日派生列未验证，tracker 绝不可跳过同步
    assert bars._frame_already_persisted("600921", full_df, days) is False

    # 补齐 11 日派生状态后，重复命中无需再扫写
    bars._mark_dates_persisted("600921", {"2026-11-11"}, {"2026-11-11"})
    assert bars._frame_already_persisted("600921", full_df, days) is True

    # 跨周末（周五 11-06 → 周一 11-09）在完整交易日历下同样校验周一派生状态
    wk_days = ["2026-11-06", "2026-11-09"]
    wk_df = full_df.iloc[:2].copy()
    wk_df["date"] = wk_days
    wk_df["__bt_date_key"] = wk_days
    bars._mark_dates_persisted("600929", {"2026-11-06", "2026-11-09"}, set())
    assert bars._frame_already_persisted("600929", wk_df, wk_days) is False
    # 若 11-07 为停牌缺失（非相邻交易日），在未核验撤销 11-09 跨缺日旧派生前不得跳过同步；
    # 确认撤销为 NULL 后，重复命中方可跳过同步且不要求强行跨缺日派生。
    assert (
        bars._frame_already_persisted(
            "600929", wk_df, ["2026-11-06", "2026-11-07", "2026-11-09"]
        )
        is False
    )
    bars._mark_dates_persisted("600929", set(), retracted_dates={"2026-11-09"})
    assert (
        bars._frame_already_persisted(
            "600929", wk_df, ["2026-11-06", "2026-11-07", "2026-11-09"]
        )
        is True
    )
    # _get_daily_bars_impl 内存命中也会按派生状态触发一次同步而非跳过
    sync_calls = []
    monkeypatch.setattr(
        bars,
        "get_trade_calendar",
        lambda a, b, *args: ProviderResult(
            ProviderStatus.OK,
            [d for d in days if a <= d <= b],
            {"coverage_complete": True},
        ),
    )

    def _fake_sync(frames, *, expected_trade_dates=None):
        sync_calls.append((len(frames), expected_trade_dates))
        bars._mark_dates_persisted("600930", set(days), {"2026-11-10", "2026-11-11"})

    monkeypatch.setattr(bars, "_sync_cached_daily_bars_to_db", _fake_sync)
    bars._mark_dates_persisted("600930", set(days), {"2026-11-10"})
    bars._set_cache(
        ("daily_bars", "600930", days[0], days[-1], "hfq"),
        ttl_seconds=3600,
        result=ProviderResult(
            ProviderStatus.OK,
            full_df.copy(),
            {
                "source": "disk_cache",
                "coverage_status": "verified_complete",
                "coverage_complete": True,
            },
        ),
    )
    bars.get_daily_bars("600930", days[0], days[-1], adjust="hfq", persist_to_db=True)
    bars.get_daily_bars("600930", days[0], days[-1], adjust="hfq", persist_to_db=True)
    assert len(sync_calls) == 1


def test_trade_calendar_batch_sharing_short_ttl_and_stale_disk_refresh(monkeypatch):
    import time as _time
    from unittest.mock import Mock, patch

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus

    days = ["2026-11-09", "2026-11-10", "2026-11-11"]
    syms = [f"6009{i}" for i in range(41, 49)]
    static_store: dict[str, list[str]] = {}
    daily_store: dict[tuple[str, str], pd.DataFrame] = {}

    class _FakeDisk:
        def get_static(self, key, ttl_seconds=0):
            val = static_store.get(key)
            return list(val) if val is not None else None

        def put_static(self, key, value):
            static_store[key] = list(value)

        def get_daily_bars_partial(self, sym, sd, ed, adj):
            df = daily_store.get((sym, adj))
            if df is None:
                return pd.DataFrame()
            return df[(df["date"] >= sd) & (df["date"] <= ed)].copy()

        def get_daily_bars_cached_range(self, sym, adj):
            df = daily_store.get((sym, adj))
            if df is None or df.empty:
                return None
            return str(df["date"].min()), str(df["date"].max())

        def put_daily_bars(self, sym, adj, df):
            daily_store[(sym, adj)] = df.copy()

    gm_calls = []
    gm_mock = Mock()

    def _gm_cal(sd, ed, ex="SSE"):
        gm_calls.append((sd, ed))
        return ProviderResult(ProviderStatus.MISSING_DATA, degrade_reason="empty")

    gm_mock.get_trade_calendar.side_effect = _gm_cal
    gm_mock.get_daily_bars.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)
    sdb_mock = Mock()
    sdb_mock.get_daily_ohlcv_cross_section.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    sdb_mock.get_daily_bars_hfq.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: sdb_mock)

    cal_mode = {"state": "partial"}
    sina_cal_calls = []
    sina_px_calls = []

    def _fake_retry(fn, **kw):
        if fn is module.ak.tool_trade_date_hist_sina:
            sina_cal_calls.append(cal_mode["state"])
            if cal_mode["state"] == "error":
                raise TimeoutError("sina calendar timeout")
            if cal_mode["state"] == "empty":
                return pd.DataFrame()
            if cal_mode["state"] == "partial":
                return pd.DataFrame({"trade_date": ["2026-10-30", days[0], days[1]]})
            return pd.DataFrame({"trade_date": ["2026-10-30", *days, "2026-11-12"]})
        sina_px_calls.append(kw["symbol"])
        return pd.DataFrame(
            [
                {
                    "date": d,
                    "open": v,
                    "high": v,
                    "low": v,
                    "close": v,
                    "volume": 1000.0,
                    "amount": 10000.0,
                    "turnover_rate": 0.01,
                }
                for d, v in zip(days, [11.36, 11.19, 11.14])
            ]
        )

    cache = _ProviderCache()
    cache._disk = _FakeDisk()
    bars = module.BarsProvider(cache)
    monkeypatch.setattr(bars, "_call_with_retry", _fake_retry)
    monkeypatch.setattr(bars, "_persist_daily_bars_to_db", lambda *a, **k: True)
    monkeypatch.setattr(bars, "_sync_cached_daily_bars_to_db", lambda *a, **k: None)

    # 1) 冷批量（无预热）：8 只票只查 1 次日历（3 次 GM 缓冲尝试，非 27 次），Sina 日历 1 次
    from app.services import daily_perf_probe as perf

    with perf.activate("daily_batch_test") as probe:
        _, st_cold = bars.preload_runtime_daily_bars(
            syms, days[0], days[-1], max_workers=4
        )
        calls = probe.to_dict()["calls"]
    assert st_cold["fetch_workers"] == 4
    assert calls["daily_bars_batch.symbol"]["count"] == len(syms)
    assert calls["daily_bars_batch.queue_wait"]["count"] == len(syms)
    assert calls["daily_bars_batch.daily_bars_sina_http"]["count"] == len(sina_px_calls)
    assert "daily_bars_sina_http" not in calls
    assert len(gm_calls) == 3
    assert len(sina_cal_calls) == 1
    assert len(sina_px_calls) == 8
    assert st_cold["calendar_status"] == "unverified"
    assert st_cold["coverage_calendar_unverified"] == 8
    assert static_store["trade_calendar_SSE"][-1] == "2026-11-10"

    # 2) 紧随热批量：60s 短缓存 + 批级共享，GM / Sina 日历 / 价格均 0 次请求
    gm_calls.clear()
    sina_cal_calls.clear()
    sina_px_calls.clear()
    _, st_warm = bars.preload_runtime_daily_bars(syms, days[0], days[-1], max_workers=4)
    assert len(gm_calls) == 0
    assert len(sina_cal_calls) == 0
    assert len(sina_px_calls) == 0
    assert st_warm["calendar_status"] == "unverified"

    # 3) +70s 后新浪日历恢复：旧不完整 Redis 静态日历触发有限刷新并更新至 11-12，8 票升级为 verified_complete
    cal_mode["state"] = "full"
    now = _time.time()
    with patch("time.time", return_value=now + 70):
        _, st_rec = bars.preload_runtime_daily_bars(
            syms, days[0], days[-1], max_workers=4
        )
    assert len(gm_calls) == 3
    assert len(sina_cal_calls) == 1
    assert len(sina_px_calls) == 0
    assert st_rec["calendar_status"] == "verified_complete"
    assert st_rec["coverage_calendar_unverified"] == 0
    assert static_store["trade_calendar_SSE"][-1] == "2026-11-12"

    # 4) 独立新进程遇到旧不完整静态缓存且新浪失败：保留可信部分日历，不覆盖 Redis，不误判休市
    static_store["trade_calendar_SSE"] = ["2026-10-30", days[0], days[1]]
    cal_mode["state"] = "error"
    fresh_cache = _ProviderCache()
    fresh_cache._disk = _FakeDisk()
    fresh_bars = module.BarsProvider(fresh_cache)
    monkeypatch.setattr(fresh_bars, "_call_with_retry", _fake_retry)
    r_err = fresh_bars.get_trade_calendar(days[0], days[-1])
    assert r_err.status == ProviderStatus.DEGRADED
    assert r_err.query_info["coverage_complete"] is False
    assert r_err.data == [days[0], days[1]]
    assert static_store["trade_calendar_SSE"][-1] == "2026-11-10"
    exp_err, reason_err = fresh_bars._inspect_expected_trade_dates(days[0], days[-1])
    assert exp_err is None and reason_err == "trade_calendar_coverage_incomplete"

    # 5) 三源皆空时不可误判为已验证休市
    static_store.clear()
    cal_mode["state"] = "empty"
    empty_cache = _ProviderCache()
    empty_cache._disk = _FakeDisk()
    empty_bars = module.BarsProvider(empty_cache)
    monkeypatch.setattr(empty_bars, "_call_with_retry", _fake_retry)
    exp_empty, reason_empty = empty_bars._inspect_expected_trade_dates(
        days[0], days[-1]
    )
    assert exp_empty is None and reason_empty is not None


def test_trade_calendar_merge_preserves_history_and_rejects_disjoint_merge(
    monkeypatch,
):
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus

    old_dates = [
        "2026-11-02",
        "2026-11-03",
        "2026-11-04",
        "2026-11-05",
        "2026-11-06",
        "2026-11-09",
        "2026-11-10",
    ]
    new_overlap = ["2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12"]
    static_store: dict[str, list[str]] = {}

    class _FakeDisk:
        def get_static(self, key, ttl_seconds=0):
            val = static_store.get(key)
            return list(val) if val is not None else None

        def put_static(self, key, value):
            static_store[key] = list(value)

    gm_mock = Mock()
    gm_mock.get_trade_calendar.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA, degrade_reason="empty"
    )
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)

    feed = {"dates": old_dates, "fail": False}

    def _sina(fn, **kw):
        assert fn is module.ak.tool_trade_date_hist_sina
        if feed["fail"]:
            raise TimeoutError("calendar outage")
        return pd.DataFrame({"trade_date": list(feed["dates"])})

    def _make_bars():
        cache = _ProviderCache()
        cache._disk = _FakeDisk()
        b = module.BarsProvider(cache)
        monkeypatch.setattr(b, "_call_with_retry", _sina)
        return b

    # 1) 重叠右扩：新源仅返 11-09..12 时，与既有 11-02..10 合并保留 11-02..06
    b1 = _make_bars()
    r_old = b1.get_trade_calendar("2026-11-05", "2026-11-06")
    assert r_old.ok and r_old.query_info["coverage_complete"] is True
    assert static_store["trade_calendar_SSE"] == old_dates

    feed["dates"] = new_overlap
    r_ref = b1.get_trade_calendar("2026-11-10", "2026-11-11")
    assert r_ref.ok and r_ref.query_info["coverage_complete"] is True
    expected_merged = sorted(set(old_dates) | set(new_overlap))
    assert static_store["trade_calendar_SSE"] == expected_merged

    # 新进程遇上游断网，近期段与既有旧段均应完整命中
    feed["fail"] = True
    b2 = _make_bars()
    r_cur = b2.get_trade_calendar("2026-11-10", "2026-11-11")
    r_ear = b2.get_trade_calendar("2026-11-05", "2026-11-06")
    assert r_cur.ok and r_cur.data == ["2026-11-10", "2026-11-11"]
    assert r_ear.ok and r_ear.data == ["2026-11-05", "2026-11-06"]
    assert b2._inspect_expected_trade_dates("2026-11-05", "2026-11-06") == (
        ["2026-11-05", "2026-11-06"],
        None,
    )

    # 2) 重叠左扩、1 天无缝续接、重叠区纠偏
    merged_left, ok_left = module.BarsProvider._merge_contiguous_calendar_dates(
        new_overlap, old_dates
    )
    assert ok_left and merged_left == expected_merged

    merged_touch, ok_touch = module.BarsProvider._merge_contiguous_calendar_dates(
        old_dates, ["2026-11-11", "2026-11-12"]
    )
    assert ok_touch and merged_touch == expected_merged

    merged_fix, ok_fix = module.BarsProvider._merge_contiguous_calendar_dates(
        expected_merged, ["2026-11-05", "2026-11-09"]
    )
    assert ok_fix and "2026-11-06" not in merged_fix
    assert merged_fix[0] == "2026-11-02" and merged_fix[-1] == "2026-11-12"

    # 3) 不相连片段：绝不强拼而把未知中间 11-09 判成休市，也不擦除既有旧段
    static_store["trade_calendar_SSE"] = ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06"]
    feed["fail"] = False
    feed["dates"] = ["2026-11-10", "2026-11-11", "2026-11-12"]
    b3 = _make_bars()
    r_disj = b3.get_trade_calendar("2026-11-10", "2026-11-11")
    assert r_disj.ok and r_disj.data == ["2026-11-10", "2026-11-11"]
    assert static_store["trade_calendar_SSE"][-1] == "2026-11-06"
    r_gap = b3.get_trade_calendar("2026-11-09", "2026-11-09")
    assert r_gap.status == ProviderStatus.DEGRADED
    assert r_gap.query_info["coverage_complete"] is False
    exp_gap, _ = b3._inspect_expected_trade_dates("2026-11-09", "2026-11-09")
    assert exp_gap is None


def test_persist_daily_bars_rejects_unverified_legacy_neighbor_and_updates_derived_only(
    monkeypatch,
):
    import math

    import pandas as pd
    from sqlalchemy import create_engine, event, text
    from sqlalchemy.orm import sessionmaker

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus

    eng = create_engine("sqlite:///:memory:")

    @event.listens_for(eng, "connect")
    def _register_now(dbapi_conn, _conn_record):
        dbapi_conn.create_function("NOW", 0, lambda: "2026-11-29 00:00:00")

    Session = sessionmaker(bind=eng)
    with eng.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE daily_bars ("
                "symbol TEXT NOT NULL, trade_date TEXT NOT NULL, "
                "open REAL, high REAL, low REAL, close REAL, "
                "volume INTEGER, amount REAL, turnover_rate REAL, "
                "amplitude REAL, pct_change REAL, change REAL, "
                "cached_at TEXT DEFAULT CURRENT_TIMESTAMP, "
                "PRIMARY KEY (symbol, trade_date))"
            )
        )
        # 复刻 600248 存量旧行（无来源证明，10 日为 2.56 / -1.54%）与 600980 孤立旧行
        conn.execute(
            text(
                "INSERT INTO daily_bars(symbol,trade_date,open,high,low,close,volume,amount,turnover_rate,amplitude,pct_change,change) VALUES "
                "('600248','2026-11-09',11.41,11.49,11.32,11.36,13418762,34978991.0,0.0036,1.49647887,0.0,0.0),"
                "('600248','2026-11-10',2.62,2.62,2.56,2.56,15057670,38982060.9,0.0041,2.31,-1.54,-8.8),"
                "('600248','2026-11-11',11.19,11.19,11.01,11.14,17866245,45459410.0,0.0048,7.03125,335.15625,8.58),"
                "('600980','2026-11-10',2.62,2.62,2.56,2.56,15057670,38982060.9,0.0041,2.31,-1.54,-8.8)"
            )
        )

    sina_v2_store: dict[str, pd.DataFrame] = {}

    class _FakeDisk:
        def get_daily_bars_partial(self, sym, sd, ed, adj="hfq"):
            if adj != "hfq" or sym not in sina_v2_store:
                return pd.DataFrame()
            df = sina_v2_store[sym]
            return df[(df["date"] >= sd) & (df["date"] <= ed)].copy()

        def put_daily_bars(self, sym, adj, df):
            if adj != "hfq":
                return
            if sym in sina_v2_store:
                merged = (
                    pd.concat([sina_v2_store[sym], df], ignore_index=True)
                    .drop_duplicates(subset=["date"], keep="last")
                    .sort_values("date")
                    .reset_index(drop=True)
                )
                sina_v2_store[sym] = merged
            else:
                sina_v2_store[sym] = df.copy()

    monkeypatch.setattr(module, "SessionLocal", Session)
    cache = _ProviderCache()
    cache._disk = _FakeDisk()
    bars = module.BarsProvider(cache)
    days = ["2026-11-09", "2026-11-10", "2026-11-11"]
    monkeypatch.setattr(
        bars,
        "get_trade_calendar",
        lambda a, b, *args: ProviderResult(
            ProviderStatus.OK,
            [d for d in days if a <= d <= b],
            {"coverage_complete": True},
        ),
    )

    def _row_df(d, o, h, lo, c, vol=100000):
        return pd.DataFrame(
            [
                {
                    "date": d,
                    "__bt_date_key": d,
                    "open": o,
                    "high": h,
                    "low": lo,
                    "close": c,
                    "volume": vol,
                    "amount": 1000000.0,
                    "turnover_rate": 0.025,
                }
            ]
        )

    # 1) 600248 仅请求 09 日（11.36）：10 日未在 sina-v2 证明同源，绝不可将其 -1.54% 改写成 -77.46%
    df_248_09 = _row_df("2026-11-09", 11.41, 11.49, 11.32, 11.36, 13418762)
    cache._disk.put_daily_bars("600248", "hfq", df_248_09)
    assert bars._persist_daily_bars_to_db_impl("600248", df_248_09) is True
    with eng.connect() as conn:
        row10 = conn.execute(
            text(
                "SELECT close, pct_change, amplitude FROM daily_bars WHERE symbol='600248' AND trade_date='2026-11-10'"
            )
        ).first()
    assert row10 == (2.56, -1.54, 2.31)

    # 2) 600980 旧 10 日 (2.56) 无来源证明，新写 11 日 (11.14) 不得派生 +335.15625%
    df_980_11 = _row_df("2026-11-11", 11.19, 11.19, 11.01, 11.14, 17866245)
    cache._disk.put_daily_bars("600980", "hfq", df_980_11)
    assert bars._persist_daily_bars_to_db_impl("600980", df_980_11) is True
    with eng.connect() as conn:
        row_980_11 = conn.execute(
            text(
                "SELECT close, pct_change, amplitude, change FROM daily_bars WHERE symbol='600980' AND trade_date='2026-11-11'"
            )
        ).first()
    assert row_980_11 == (11.14, None, None, None)

    # 3) 干净对照 600981（顺向）与 600982（逆向）：经 sina-v2 证实同源，精确派生且不回写价量
    df_10 = _row_df("2026-11-10", 11.19, 11.23, 11.17, 11.19, 100000)
    df_11 = _row_df("2026-11-11", 11.19, 11.19, 11.01, 11.14, 17866245)
    cache._disk.put_daily_bars("600981", "hfq", df_10)
    assert bars._persist_daily_bars_to_db_impl("600981", df_10) is True
    cache._disk.put_daily_bars("600981", "hfq", df_11)
    assert bars._persist_daily_bars_to_db_impl("600981", df_11) is True

    cache._disk.put_daily_bars("600982", "hfq", df_11)
    assert bars._persist_daily_bars_to_db_impl("600982", df_11) is True
    cache._disk.put_daily_bars("600982", "hfq", df_10)
    assert bars._persist_daily_bars_to_db_impl("600982", df_10) is True

    with eng.connect() as conn:
        for sym in ("600981", "600982"):
            r = conn.execute(
                text(
                    "SELECT close, volume, pct_change, amplitude, change FROM daily_bars WHERE symbol=:s AND trade_date='2026-11-11'"
                ),
                {"s": sym},
            ).first()
            assert r[0] == 11.14 and r[1] == 17866245
            assert math.isclose(r[2], -0.44682752457549935, rel_tol=1e-6)
            assert math.isclose(r[3], (11.19 - 11.01) / 11.19 * 100.0, rel_tol=1e-6)
            assert math.isclose(r[4], -0.05, abs_tol=1e-6)


def test_r5_reprice_clears_stale_derived_reconciles_sina_v2_and_gm_weekend_derive(
    monkeypatch,
):
    """R5 B1/B2/B3：单日换价清空异价基旧派生；锁内对账 sina-v2 防晚写回滚；健康 GM 无静态键也能并发派生周末邻日。"""
    import math
    from unittest.mock import Mock

    import pandas as pd
    from sqlalchemy import create_engine, event, text
    from sqlalchemy.orm import sessionmaker

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus

    eng = create_engine("sqlite:///:memory:")

    @event.listens_for(eng, "connect")
    def _reg_now(dbapi_conn, _conn_rec):
        dbapi_conn.create_function("NOW", 0, lambda: "2026-11-29 00:00:00")

    Session = sessionmaker(bind=eng)
    with eng.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE daily_bars ("
                "symbol TEXT NOT NULL, trade_date TEXT NOT NULL, "
                "open REAL, high REAL, low REAL, close REAL, "
                "volume INTEGER, amount REAL, turnover_rate REAL, "
                "amplitude REAL, pct_change REAL, change REAL, "
                "cached_at TEXT DEFAULT CURRENT_TIMESTAMP, "
                "PRIMARY KEY (symbol, trade_date))"
            )
        )
        conn.execute(
            text(
                "INSERT INTO daily_bars(symbol,trade_date,open,high,low,close,volume,amount,turnover_rate,amplitude,pct_change,change) VALUES "
                "('600248','2026-11-09',2.60,2.63,2.58,2.60,13418762,34978991.0,0.0036,1.92,0.39,0.01),"
                "('600248','2026-11-10',2.55,2.60,2.54,2.56,15057670,38982060.9,0.0041,2.31,-1.54,-8.8)"
            )
        )

    sina_v2: dict[str, pd.DataFrame] = {}

    class _FakeDisk:
        def get_daily_bars_partial(self, sym, sd, ed, adj="hfq"):
            if adj != "hfq" or sym not in sina_v2:
                return pd.DataFrame()
            df = sina_v2[sym]
            return df[(df["date"] >= sd) & (df["date"] <= ed)].copy()

        def get_daily_bars_cached_range(self, sym, adj="hfq"):
            if adj != "hfq" or sym not in sina_v2 or sina_v2[sym].empty:
                return None
            return str(sina_v2[sym]["date"].min()), str(sina_v2[sym]["date"].max())

        def put_daily_bars(self, sym, adj, df):
            if adj != "hfq":
                return
            if sym in sina_v2:
                sina_v2[sym] = (
                    pd.concat([sina_v2[sym], df], ignore_index=True)
                    .drop_duplicates(subset=["date"], keep="last")
                    .sort_values("date")
                    .reset_index(drop=True)
                )
            else:
                sina_v2[sym] = df.copy()

        def get_static(self, key, ttl_seconds):
            return None

    monkeypatch.setattr(module, "SessionLocal", Session)
    cache = _ProviderCache()
    cache._disk = _FakeDisk()
    bars = module.BarsProvider(cache)

    gm_dates = [
        "2026-11-02",
        "2026-11-03",
        "2026-11-04",
        "2026-11-05",
        "2026-11-06",
        "2026-11-09",
        "2026-11-10",
        "2026-11-11",
        "2026-11-12",
        "2026-11-13",
    ]
    gm_mock = Mock()
    gm_mock.get_trade_calendar.side_effect = lambda sd, ed, ex="SSE": ProviderResult(
        ProviderStatus.OK,
        [d for d in gm_dates if sd <= d <= ed],
        {"source": "gm_provider"},
    )
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)

    def _row_df(d, o, h, lo, c, vol=15000):
        return pd.DataFrame(
            [
                {
                    "date": d,
                    "__bt_date_key": d,
                    "open": o,
                    "high": h,
                    "low": lo,
                    "close": c,
                    "volume": vol,
                    "amount": float(vol) * c,
                    "turnover_rate": 0.012,
                }
            ]
        )

    # B1: 600248 单日换价 11-10（2.56 -> 11.19），无已验证 11-09 邻行，必须清空旧 -1.54%/2.31%/-8.8，且不碰 11-09
    df_248_10 = _row_df("2026-11-10", 11.19, 11.27, 11.09, 11.19, 15057670)
    cache._disk.put_daily_bars("600248", "hfq", df_248_10)
    assert bars._persist_daily_bars_to_db_impl("600248", df_248_10) is True
    with eng.connect() as conn:
        r09 = conn.execute(
            text(
                "SELECT close, pct_change, amplitude, change FROM daily_bars WHERE symbol='600248' AND trade_date='2026-11-09'"
            )
        ).first()
        r10 = conn.execute(
            text(
                "SELECT close, pct_change, amplitude, change FROM daily_bars WHERE symbol='600248' AND trade_date='2026-11-10'"
            )
        ).first()
    assert r09 == (2.60, 0.39, 1.92, 0.01)
    assert r10 == (11.19, None, None, None)

    # B1 正例：显式 09..10 两日刷新后，10 日精确派生，09 日无前收则清空旧派生
    df_248_09_10 = pd.concat(
        [
            _row_df("2026-11-09", 11.36, 11.44, 11.26, 11.36, 13418762),
            df_248_10,
        ],
        ignore_index=True,
    )
    cache._disk.put_daily_bars("600248", "hfq", df_248_09_10)
    assert bars._persist_daily_bars_to_db_impl("600248", df_248_09_10) is True
    with eng.connect() as conn:
        r09_ctrl = conn.execute(
            text(
                "SELECT close, pct_change, amplitude, change FROM daily_bars WHERE symbol='600248' AND trade_date='2026-11-09'"
            )
        ).first()
        r10_ctrl = conn.execute(
            text(
                "SELECT close, pct_change, amplitude, change FROM daily_bars WHERE symbol='600248' AND trade_date='2026-11-10'"
            )
        ).first()
    assert r09_ctrl == (11.36, None, None, None)
    assert math.isclose(r10_ctrl[1], (11.19 / 11.36 - 1.0) * 100.0, rel_tol=1e-6)
    assert math.isclose(r10_ctrl[2], (11.27 - 11.09) / 11.36 * 100.0, rel_tol=1e-6)
    assert math.isclose(r10_ctrl[3], 11.19 - 11.36, abs_tol=1e-6)

    # B2: 同日后提交价量 (11.14/17866245) 已发布到 sina-v2 与 PG，延迟落库的旧快照 (11.00/32) 不得回滚 PG
    df_934_old = _row_df("2026-11-11", 11.00, 11.08, 10.90, 11.00, 32)
    df_934_new = _row_df("2026-11-11", 11.14, 11.22, 11.04, 11.14, 17866245)
    cache._disk.put_daily_bars("600934", "hfq", df_934_new)
    assert bars._persist_daily_bars_to_db_impl("600934", df_934_new) is True
    assert bars._persist_daily_bars_to_db_impl("600934", df_934_old) is True
    with eng.connect() as conn:
        r934 = conn.execute(
            text(
                "SELECT close, volume FROM daily_bars WHERE symbol='600934' AND trade_date='2026-11-11'"
            )
        ).first()
    assert r934 == (11.14, 17866245)

    # B2 辅助：_select_sync_persist_df 能检出 PG 与 sina-v2 的价量漂移，且一致时返回空帧
    drift_df = bars._select_sync_persist_df(
        df_934_new,
        {
            "2026-11-11": (
                None,
                None,
                None,
                11.00,
                11.08,
                10.90,
                11.00,
                32,
                352.0,
                0.012,
            )
        },
        expected_trade_dates=["2026-11-11"],
    )
    assert list(drift_df["__bt_date_key"]) == ["2026-11-11"]
    clean_df = bars._select_sync_persist_df(
        df_934_new,
        {
            "2026-11-11": (
                None,
                None,
                None,
                11.14,
                11.22,
                11.04,
                11.14,
                17866245,
                17866245 * 11.14,
                0.012,
            )
        },
        expected_trade_dates=["2026-11-11"],
    )
    assert clean_df.empty

    # B3: 健康 GM 日历（无 static:trade_calendar_SSE）下，周一 11-09 先落库、周五 11-06 后落库，
    # 利用进程内已证实 GM 邻日对，无需写入静态日历键即刻补全周一派生列
    assert bars.get_trade_calendar("2026-11-06", "2026-11-06").ok
    assert bars._is_locally_cached_adjacent_trade_dates("2026-11-06", "2026-11-09")
    df_fri = _row_df("2026-11-06", 11.19, 11.27, 11.09, 11.19, 15000)
    df_mon = _row_df("2026-11-09", 11.14, 11.22, 11.04, 11.14, 15000)
    cache._disk.put_daily_bars("600935", "hfq", df_mon)
    assert bars._persist_daily_bars_to_db_impl("600935", df_mon) is True
    cache._disk.put_daily_bars("600935", "hfq", df_fri)
    assert bars._persist_daily_bars_to_db_impl("600935", df_fri) is True
    with eng.connect() as conn:
        rmon = conn.execute(
            text(
                "SELECT close, pct_change, amplitude, change FROM daily_bars WHERE symbol='600935' AND trade_date='2026-11-09'"
            )
        ).first()
    assert rmon[0] == 11.14
    assert math.isclose(rmon[1], (11.14 / 11.19 - 1.0) * 100.0, rel_tol=1e-6)
    assert math.isclose(rmon[2], (11.22 - 11.04) / 11.19 * 100.0, rel_tol=1e-6)
    assert math.isclose(rmon[3], 11.14 - 11.19, abs_tol=1e-6)


def test_r5_calendar_atomic_merge_and_hot_cache_invalidation(monkeypatch):
    """R5 A1/C：静态日历提交点按最新值原子合并保留双向扩展；版本修订立即失效热进程日历与日线完整性缓存。"""
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus

    shared_static: dict[str, list[str]] = {}
    rev_counter = {"n": 0}

    class _VersionedDisk:
        def get_static(self, key, ttl_seconds):
            val = shared_static.get(key)
            return list(val) if val is not None else None

        def get_static_token(self, key):
            val = shared_static.get(key)
            return f"{rev_counter['n']}:{int(val is not None)}:{len(val or [])}"

        def put_static(self, key, data, ttl_seconds=None):
            shared_static[key] = list(data)
            rev_counter["n"] += 1

        def merge_static(self, key, ttl_seconds, merge_fn, write_ttl_seconds=None):
            current = shared_static.get(key)
            merged, should_write = merge_fn(list(current) if current is not None else None)
            if should_write:
                shared_static[key] = list(merged)
                rev_counter["n"] += 1
            return merged, should_write

        def get_daily_bars_partial(self, sym, sd, ed, adj="hfq"):
            return pd.DataFrame()

        def get_daily_bars_cached_range(self, sym, adj="hfq"):
            return None

        def put_daily_bars(self, sym, adj, df):
            pass

    gm_mock = Mock()
    gm_mock.get_trade_calendar.return_value = ProviderResult(
        ProviderStatus.ERROR, error_message="gm_down"
    )
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)

    # C: cal-left 读取旧静态 [05,06,09,10] 后在拉源期间同伴已提交右扩 [05..12]，最终提交须保留两端 [02..12]
    shared_static["trade_calendar_SSE"] = [
        "2026-11-05",
        "2026-11-06",
        "2026-11-09",
        "2026-11-10",
    ]
    rev_counter["n"] = 1

    cache_left = _ProviderCache()
    cache_left._disk = _VersionedDisk()
    bars_left = module.BarsProvider(cache_left)

    def _left_sina(fn, **kw):
        assert fn is module.ak.tool_trade_date_hist_sina
        # 模拟拉取期间同伴已写入 11-11、11-12
        cache_left._disk.put_static(
            "trade_calendar_SSE",
            [
                "2026-11-05",
                "2026-11-06",
                "2026-11-09",
                "2026-11-10",
                "2026-11-11",
                "2026-11-12",
            ],
        )
        return pd.DataFrame(
            {
                "trade_date": [
                    "2026-11-02",
                    "2026-11-03",
                    "2026-11-04",
                    "2026-11-05",
                    "2026-11-06",
                    "2026-11-09",
                    "2026-11-10",
                ]
            }
        )

    monkeypatch.setattr(bars_left, "_call_with_retry", _left_sina)
    res_left = bars_left.get_trade_calendar("2026-11-02", "2026-11-04")
    assert res_left.ok and res_left.data == ["2026-11-02", "2026-11-03", "2026-11-04"]
    assert shared_static["trade_calendar_SSE"] == [
        "2026-11-02",
        "2026-11-03",
        "2026-11-04",
        "2026-11-05",
        "2026-11-06",
        "2026-11-09",
        "2026-11-10",
        "2026-11-11",
        "2026-11-12",
    ]

    # A1: 热进程在旧日历 [05, 09] 缓存了区间日历与日线完整性；同伴修订补入 06 后，
    # 热进程再次读取必须立即放弃旧内存缓存并感知 06 日
    shared_static["trade_calendar_SSE"] = ["2026-11-05", "2026-11-09"]
    rev_counter["n"] = 10
    cache_hot = _ProviderCache()
    cache_hot._disk = _VersionedDisk()
    bars_hot = module.BarsProvider(cache_hot)
    monkeypatch.setattr(bars_hot, "_persist_daily_bars_to_db", lambda *a, **k: True)
    sina_bars_calls: list[tuple[str, str]] = []

    def _sina_bars(sym6, sd, ed, adj, query):
        sina_bars_calls.append((sd, ed))
        rows = [
            {
                "date": "2026-11-05",
                "__bt_date_key": "2026-11-05",
                "open": 10.0,
                "high": 10.1,
                "low": 9.9,
                "close": 10.0,
                "volume": 1000,
                "amount": 10000.0,
                "turnover_rate": 0.01,
            },
            {
                "date": "2026-11-09",
                "__bt_date_key": "2026-11-09",
                "open": 10.2,
                "high": 10.3,
                "low": 10.1,
                "close": 10.2,
                "volume": 1000,
                "amount": 10200.0,
                "turnover_rate": 0.01,
            },
        ]
        return ProviderResult(
            ProviderStatus.OK, pd.DataFrame(rows), {**query, "source": "sina"}
        )

    monkeypatch.setattr(bars_hot, "_fetch_daily_bars_sina", _sina_bars)
    monkeypatch.setattr(
        bars_hot,
        "_fetch_daily_bars_gm",
        lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
    )
    sdb_mock = Mock()
    sdb_mock.get_daily_bars_hfq.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: sdb_mock)

    cal_before = bars_hot.get_trade_calendar("2026-11-05", "2026-11-09")
    assert cal_before.ok and cal_before.data == ["2026-11-05", "2026-11-09"]
    bars_before = bars_hot.get_daily_bars(
        "600937", "2026-11-05", "2026-11-09", adjust="hfq"
    )
    assert bars_before.ok and bars_before.query_info["coverage_status"] == "verified_complete"

    # 同伴修订静态日历补回 2026-11-06
    cache_hot._disk.put_static(
        "trade_calendar_SSE", ["2026-11-05", "2026-11-06", "2026-11-09"]
    )
    cal_after = bars_hot.get_trade_calendar("2026-11-05", "2026-11-09")
    assert cal_after.ok and cal_after.data == ["2026-11-05", "2026-11-06", "2026-11-09"]
    bars_after = bars_hot.get_daily_bars(
        "600937", "2026-11-05", "2026-11-09", adjust="hfq"
    )
    assert bars_after.status == ProviderStatus.DEGRADED
    assert bars_after.query_info["coverage_status"] == "known_missing_dates"
    assert bars_after.query_info["missing_trade_dates"] == ["2026-11-06"]
    assert len(sina_bars_calls) == 2


def test_r6_incremental_only_writes_fetched_and_gap_retracts_invalid_derived(
    monkeypatch,
):
    """R6 B1/B2/A1：增量拉取只发布本轮新抓行不倒写已更正历史；已证缺日撤销失效单日涨跌，补齐后重算。"""
    import math
    from unittest.mock import Mock

    import pandas as pd
    from sqlalchemy import create_engine, event, text
    from sqlalchemy.orm import sessionmaker

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus

    eng = create_engine("sqlite:///:memory:")

    @event.listens_for(eng, "connect")
    def _reg_now(dbapi_conn, _conn_rec):
        dbapi_conn.create_function("NOW", 0, lambda: "2026-11-29 00:00:00")

    Session = sessionmaker(bind=eng)
    with eng.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE daily_bars ("
                "symbol TEXT NOT NULL, trade_date TEXT NOT NULL, "
                "open REAL, high REAL, low REAL, close REAL, "
                "volume INTEGER, amount REAL, turnover_rate REAL, "
                "amplitude REAL, pct_change REAL, change REAL, "
                "cached_at TEXT DEFAULT CURRENT_TIMESTAMP, "
                "PRIMARY KEY (symbol, trade_date))"
            )
        )

    store: dict[tuple[str, str], pd.DataFrame] = {}
    revs: dict[tuple[str, str], int] = {}
    last_put: dict[tuple[str, str], tuple[pd.DataFrame, str]] = {}

    class _VersionedBarsDisk:
        def get_daily_bars_token(self, sym, adj="hfq"):
            k = (sym, adj)
            df = store.get(k)
            return f"{revs.get(k, 0)}:{int(df is not None)}:{len(df) if df is not None else 0}"

        def get_daily_bars_tokens_batch(self, syms, adj="hfq"):
            return {s: self.get_daily_bars_token(s, adj) for s in syms}

        def get_daily_bars_partial_with_token(self, sym, sd, ed, adj="hfq"):
            tok = self.get_daily_bars_token(sym, adj)
            df = store.get((sym, adj))
            if df is None or df.empty:
                return None, tok
            sub = df[(df["date"] >= sd) & (df["date"] <= ed)].reset_index(drop=True)
            return (sub if not sub.empty else None), tok

        def get_daily_bars_partial(self, sym, sd, ed, adj="hfq"):
            df, _ = self.get_daily_bars_partial_with_token(sym, sd, ed, adj)
            return df

        def get_daily_bars_cached_range(self, sym, adj="hfq"):
            df = store.get((sym, adj))
            if df is None or df.empty:
                return None
            return str(df["date"].min()), str(df["date"].max())

        def put_daily_bars(self, sym, adj, df):
            k = (sym, adj)
            cur = store.get(k)
            if cur is not None and not cur.empty:
                merged = (
                    pd.concat([cur, df], ignore_index=True)
                    .drop_duplicates(subset=["date"], keep="last")
                    .sort_values("date")
                    .reset_index(drop=True)
                )
            else:
                merged = df.copy().sort_values("date").reset_index(drop=True)
            store[k] = merged
            revs[k] = revs.get(k, 0) + 1
            last_put[k] = (merged.copy(), self.get_daily_bars_token(sym, adj))

        def consume_last_daily_put(self, sym, adj="hfq"):
            return last_put.pop((sym, adj), None)

        def get_static(self, key, ttl_seconds):
            return None

        def get_static_token(self, key):
            return "1:1:10"

    def _bar_df(d, price, vol=15000):
        return pd.DataFrame(
            [
                {
                    "date": d,
                    "__bt_date_key": d,
                    "open": price,
                    "high": round(price + 0.08, 2),
                    "low": round(price - 0.10, 2),
                    "close": price,
                    "volume": vol,
                    "amount": float(vol) * price,
                    "turnover_rate": 0.012,
                }
            ]
        )

    monkeypatch.setattr(module, "SessionLocal", Session)
    gm_mock = Mock()
    gm_mock.get_daily_bars.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    sdb_mock = Mock()
    sdb_mock.get_daily_bars_hfq.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    sdb_mock.get_daily_bars.return_value = ProviderResult(ProviderStatus.MISSING_DATA)
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_mock)
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: sdb_mock)

    # B1: 600952 缓存旧周二 11.00/32，增量拉取周三期间同伴 B 修订周二为 11.14/17866245；
    # A 只写周三，最终双库与返回值周二均保留 11.14/17866245，周三按 11.14 精确派生。
    disk = _VersionedBarsDisk()
    cache_a = _ProviderCache()
    cache_a._disk = disk
    bars_a = module.BarsProvider(cache_a)
    disk.put_daily_bars("600952", "hfq", _bar_df("2026-11-10", 11.00, 32))
    assert bars_a._persist_daily_bars_to_db("600952", _bar_df("2026-11-10", 11.00, 32))
    monkeypatch.setattr(
        bars_a,
        "get_trade_calendar",
        lambda a, b, ex="SSE": ProviderResult(
            ProviderStatus.OK,
            [d for d in ("2026-11-10", "2026-11-11") if a <= d <= b],
            {"coverage_complete": True},
        ),
    )

    def _sina_inc(sym6, sd, ed, adj, query):
        assert sd == ed == "20261111"
        # 模拟拉取周三期间同伴提交周二更正 11.14/17866245
        tue_new = _bar_df("2026-11-10", 11.14, 17866245)
        disk.put_daily_bars("600952", "hfq", tue_new)
        bars_a._persist_daily_bars_to_db("600952", tue_new)
        return ProviderResult(
            ProviderStatus.OK,
            _bar_df("2026-11-11", 11.09, 15111),
            {**query, "source": "sina"},
        )

    monkeypatch.setattr(bars_a, "_fetch_daily_bars_sina", _sina_inc)
    res_inc = bars_a.get_daily_bars("600952", "2026-11-10", "2026-11-11", "hfq")
    assert res_inc.ok
    assert list(res_inc.data["close"]) == [11.14, 11.09]
    assert list(res_inc.data["volume"]) == [17866245, 15111]
    with eng.connect() as conn:
        rows_952 = conn.execute(
            text(
                "SELECT trade_date, close, volume, pct_change, change FROM daily_bars WHERE symbol='600952' ORDER BY trade_date"
            )
        ).all()
    assert rows_952[0][:3] == ("2026-11-10", 11.14, 17866245)
    assert rows_952[1][:3] == ("2026-11-11", 11.09, 15111)
    assert math.isclose(rows_952[1][3], (11.09 / 11.14 - 1.0) * 100.0, rel_tol=1e-6)
    assert math.isclose(rows_952[1][4], 11.09 - 11.14, abs_tol=1e-6)

    # A1: 同伴修订 600952 周三价格后，日历版本未变，热进程下次单票读立即感知新价格
    disk.put_daily_bars("600952", "hfq", _bar_df("2026-11-11", 11.20, 22222))
    res_after_price = bars_a.get_daily_bars("600952", "2026-11-10", "2026-11-11", "hfq")
    assert list(res_after_price.data["close"]) == [11.14, 11.20]

    # B2: 600954 旧日历 [05,09] 落库算出 +2.70270%；新日历 [05,06,09] 证实缺 06 后撤销 PG 09 派生为 NULL，
    # 等补回 06=11.25 后重算为 +1.33333% / 1.60% / +0.15。
    cal_dates = ["2026-11-05", "2026-11-09"]
    cache_b = _ProviderCache()
    cache_b._disk = disk
    bars_b = module.BarsProvider(cache_b)
    monkeypatch.setattr(
        bars_b,
        "get_trade_calendar",
        lambda a, b, ex="SSE": ProviderResult(
            ProviderStatus.OK,
            [d for d in cal_dates if a <= d <= b],
            {"coverage_complete": True},
        ),
    )
    has_fri = {"v": False}

    def _sina_954(sym6, sd, ed, adj, query):
        rows = [_bar_df("2026-11-05", 11.10), _bar_df("2026-11-09", 11.40)]
        if has_fri["v"]:
            rows.append(_bar_df("2026-11-06", 11.25))
        df_all = pd.concat(rows, ignore_index=True)
        sub = df_all[
            (df_all["date"].str.replace("-", "") >= sd)
            & (df_all["date"].str.replace("-", "") <= ed)
        ].reset_index(drop=True)
        if sub.empty:
            return ProviderResult(ProviderStatus.MISSING_DATA, query_info=query)
        return ProviderResult(ProviderStatus.OK, sub, {**query, "source": "sina"})

    monkeypatch.setattr(bars_b, "_fetch_daily_bars_sina", _sina_954)
    r_seed = bars_b.get_daily_bars("600954", "2026-11-05", "2026-11-09", "hfq")
    assert r_seed.ok
    with eng.connect() as conn:
        p0 = conn.execute(
            text(
                "SELECT pct_change, amplitude, change FROM daily_bars WHERE symbol='600954' AND trade_date='2026-11-09'"
            )
        ).first()
    assert math.isclose(p0[0], (11.40 / 11.10 - 1.0) * 100.0, rel_tol=1e-6)

    # 修订日历补入 11-06，但 600954 仍缺 11-06：撤销 PG 11-09 旧派生为 NULL
    cal_dates[:] = ["2026-11-05", "2026-11-06", "2026-11-09"]
    bars_b._bump_local_calendar_rev("SSE")
    r_gap = bars_b.get_daily_bars("600954", "2026-11-05", "2026-11-09", "hfq")
    assert r_gap.status == ProviderStatus.DEGRADED
    assert r_gap.query_info["missing_trade_dates"] == ["2026-11-06"]
    with eng.connect() as conn:
        p_gap = conn.execute(
            text(
                "SELECT pct_change, amplitude, change FROM daily_bars WHERE symbol='600954' AND trade_date='2026-11-09'"
            )
        ).first()
    assert p_gap == (None, None, None)

    # 补入周五 11.25 后精确重算
    has_fri["v"] = True
    bars_b._cache.clear()
    r_heal = bars_b.get_daily_bars("600954", "2026-11-05", "2026-11-09", "hfq")
    assert r_heal.ok
    with eng.connect() as conn:
        p_heal = conn.execute(
            text(
                "SELECT pct_change, amplitude, change FROM daily_bars WHERE symbol='600954' AND trade_date='2026-11-09'"
            )
        ).first()
    assert math.isclose(p_heal[0], (11.40 / 11.25 - 1.0) * 100.0, rel_tol=1e-6)
    assert math.isclose(p_heal[1], (11.48 - 11.30) / 11.25 * 100.0, rel_tol=1e-6)
    assert math.isclose(p_heal[2], 0.15, abs_tol=1e-6)


def test_r7_alt_fallback_retraction_warm_pg_recovery_and_post_merge_metadata(
    monkeypatch,
):
    """R7 B/D/C：整段备源不绕过规范库失效派生撤销；新版本不继承旧落库凭据；合并后按交付帧重算元数据。"""
    import math
    from types import SimpleNamespace

    import pandas as pd
    from sqlalchemy import create_engine, event, text
    from sqlalchemy.orm import sessionmaker

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus

    eng = create_engine("sqlite:///:memory:")
    event.listen(
        eng,
        "connect",
        lambda conn, _: conn.create_function("NOW", 0, lambda: "2026-11-29 00:00:00"),
    )
    with eng.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE daily_bars (
                    symbol TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    open REAL, high REAL, low REAL, close REAL,
                    volume INTEGER, amount REAL, turnover_rate REAL,
                    amplitude REAL, pct_change REAL, change REAL,
                    cached_at TEXT,
                    PRIMARY KEY (symbol, trade_date)
                )
                """
            )
        )
    TestSession = sessionmaker(bind=eng)
    monkeypatch.setattr(module, "SessionLocal", TestSession)
    monkeypatch.setattr(
        module.settings, "daily_bars_derive_derived_fields_enabled", True
    )

    store: dict[tuple[str, str], pd.DataFrame] = {}
    revs: dict[tuple[str, str], int] = {}

    class _MemRedisDisk:
        def get_daily_bars_partial(self, s, sd, ed, adj):
            df = store.get((s, adj))
            if df is None or df.empty:
                return pd.DataFrame()
            return df[(df["date"] >= sd) & (df["date"] <= ed)].copy()

        def get_daily_bars_partial_with_token(self, s, sd, ed, adj):
            return self.get_daily_bars_partial(s, sd, ed, adj), str(
                revs.get((s, adj), 0)
            )

        def get_daily_bars_token(self, s, adj):
            return str(revs.get((s, adj), 0))

        def get_daily_bars_tokens_batch(self, syms, adj):
            return {s: str(revs.get((s, adj), 0)) for s in syms}

        def get_daily_bars_cached_range(self, s, adj):
            df = store.get((s, adj))
            if df is None or df.empty:
                return None
            return str(df["date"].min()), str(df["date"].max())

        def put_daily_bars(self, s, adj, df):
            prev = store.get((s, adj), pd.DataFrame())
            merged = (
                pd.concat([prev, df], ignore_index=True)
                .drop_duplicates(subset=["date"], keep="last")
                .sort_values("date")
                .reset_index(drop=True)
            )
            store[(s, adj)] = merged
            revs[(s, adj)] = revs.get((s, adj), 0) + 1
            self._last_put = (s, adj, merged.copy(), str(revs[(s, adj)]))

        def consume_last_daily_put(self, s, adj):
            last = getattr(self, "_last_put", None)
            self._last_put = None
            if last and last[0] == s and last[1] == adj:
                return last[2], last[3]
            return None

        def get_static(self, *a, **k):
            return None

    def _bar(d: str, close: float, vol: int = 15000) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "date": d,
                    "open": close,
                    "high": round(close + 0.08, 2),
                    "low": round(close - 0.10, 2),
                    "close": close,
                    "volume": vol,
                    "amount": float(vol) * close,
                    "turnover_rate": 0.012,
                }
            ]
        )

    disk = _MemRedisDisk()

    # B: 600964 在有 GM 整段备源时仍须撤销规范 PG 周一失效派生，且不写 GM 价格到 PG/Redis
    cal_dates = ["2026-11-05", "2026-11-09"]
    cache_b = _ProviderCache()
    cache_b._disk = disk
    bars_b = module.BarsProvider(cache_b)
    monkeypatch.setattr(
        bars_b,
        "get_trade_calendar",
        lambda a, b, ex="SSE": ProviderResult(
            ProviderStatus.OK,
            [d for d in cal_dates if a <= d <= b],
            {"coverage_complete": True},
        ),
    )
    gm_alt = SimpleNamespace(
        get_daily_bars=lambda s, sd, ed, adjust="hfq": (
            ProviderResult(
                ProviderStatus.OK,
                pd.concat(
                    [
                        _bar("2026-11-05", 8.0),
                        _bar("2026-11-06", 8.1),
                        _bar("2026-11-09", 8.2),
                    ],
                    ignore_index=True,
                ),
                {"source": "gm_provider"},
            )
            if s.endswith("600964")
            else ProviderResult(ProviderStatus.MISSING_DATA)
        )
    )
    monkeypatch.setattr(module, "_get_gm_provider", lambda: gm_alt)
    monkeypatch.setattr(
        module,
        "_get_stockdb_provider",
        lambda: SimpleNamespace(
            get_daily_bars=lambda *a, **k: ProviderResult(ProviderStatus.MISSING_DATA),
            get_daily_bars_hfq=lambda *a, **k: ProviderResult(
                ProviderStatus.MISSING_DATA
            ),
            get_daily_ohlcv_cross_section=lambda *a, **k: ProviderResult(
                ProviderStatus.MISSING_DATA
            ),
        ),
    )

    def _sina_600964(sym6, sd, ed, adj, query):
        df_all = pd.concat(
            [_bar("2026-11-05", 11.10), _bar("2026-11-09", 11.40)], ignore_index=True
        )
        sub = df_all[
            (df_all["date"].str.replace("-", "") >= sd)
            & (df_all["date"].str.replace("-", "") <= ed)
        ].reset_index(drop=True)
        if sub.empty:
            return ProviderResult(ProviderStatus.MISSING_DATA, query_info=query)
        return ProviderResult(ProviderStatus.OK, sub, {**query, "source": "sina"})

    monkeypatch.setattr(bars_b, "_fetch_daily_bars_sina", _sina_600964)
    assert bars_b.get_daily_bars("600964", "2026-11-05", "2026-11-09", "hfq").ok

    # 日历补回 11-06：返回 GM 整段 [8.0, 8.1, 8.2]，但 PG 周一旧 +2.70270% 必须置空且价量保持 11.10/11.40
    cal_dates[:] = ["2026-11-05", "2026-11-06", "2026-11-09"]
    bars_b._bump_local_calendar_rev("SSE")
    r_alt = bars_b.get_daily_bars("600964", "2026-11-05", "2026-11-09", "hfq")
    assert r_alt.status == ProviderStatus.DEGRADED
    assert r_alt.query_info["source"] == "gm_provider"
    assert list(r_alt.data["close"]) == [8.0, 8.1, 8.2]
    with eng.connect() as conn:
        rows_64 = conn.execute(
            text(
                "SELECT trade_date, close, pct_change, amplitude, change FROM daily_bars WHERE symbol='600964' ORDER BY trade_date"
            )
        ).all()
    assert rows_64 == [
        ("2026-11-05", 11.10, None, None, None),
        ("2026-11-09", 11.40, None, None, None),
    ]

    # D: 热进程已落库 600968 旧价 11.00/32 后，同伴更新 Redis 为 11.14/17866245（PG 写失败未入库）；
    # 热进程下一次单票读取或预加载必须检测到新版本并补齐 PG，同版本重复读不再触发写库。
    cache_d = _ProviderCache()
    cache_d._disk = disk
    bars_d = module.BarsProvider(cache_d)
    monkeypatch.setattr(
        bars_d,
        "get_trade_calendar",
        lambda a, b, ex="SSE": ProviderResult(
            ProviderStatus.OK,
            ["2026-11-11"] if a <= "2026-11-11" <= b else [],
            {"coverage_complete": True},
        ),
    )
    monkeypatch.setattr(
        bars_d,
        "_fetch_daily_bars_sina",
        lambda sym6, sd, ed, adj, q: ProviderResult(
            ProviderStatus.OK, _bar("2026-11-11", 11.00, 32), {**q, "source": "sina"}
        ),
    )
    assert bars_d.get_daily_bars("600968", "2026-11-11", "2026-11-11", "hfq").ok
    # 模拟同伴发布新价到 Redis 但 PG 只读失败
    disk.put_daily_bars("600968", "hfq", _bar("2026-11-11", 11.14, 17866245))
    r_recover = bars_d.get_daily_bars("600968", "2026-11-11", "2026-11-11", "hfq")
    assert r_recover.ok and list(r_recover.data["close"]) == [11.14]
    with eng.connect() as conn:
        row_68 = conn.execute(
            text(
                "SELECT close, volume FROM daily_bars WHERE symbol='600968' AND trade_date='2026-11-11'"
            )
        ).first()
    assert row_68 == (11.14, 17866245)

    # 批量 preload 路径同样在版本变化后可独立补齐 PG
    disk.put_daily_bars("600968", "hfq", _bar("2026-11-11", 11.28, 99999))
    frames_d, stats_d = bars_d.preload_runtime_daily_bars(
        ["600968"], "2026-11-11", "2026-11-11", max_workers=1
    )
    assert list(frames_d["600968"]["close"]) == [11.28]
    assert stats_d["coverage_verified_complete"] == 1
    with eng.connect() as conn:
        row_68_batch = conn.execute(
            text(
                "SELECT close, volume FROM daily_bars WHERE symbol='600968' AND trade_date='2026-11-11'"
            )
        ).first()
    assert row_68_batch == (11.28, 99999)

    # C: 增量抓取期间同伴补齐缺失的周五，合并后交付帧已含 [05,06,09]；
    # 本次返回与紧接内存热读必须报 OK / verified_complete 且无 missing_trade_dates。
    disk.put_daily_bars("600963", "hfq", _bar("2026-11-05", 11.10))
    cache_c = _ProviderCache()
    cache_c._disk = disk
    bars_c = module.BarsProvider(cache_c)
    monkeypatch.setattr(
        bars_c,
        "get_trade_calendar",
        lambda a, b, ex="SSE": ProviderResult(
            ProviderStatus.OK,
            [d for d in ("2026-11-05", "2026-11-06", "2026-11-09") if a <= d <= b],
            {"coverage_complete": True},
        ),
    )

    def _sina_merge_race(sym6, sd, ed, adj, query):
        # 抓取 06..09 只得周一，但期间同伴已提交周五 11.25 到 Redis
        disk.put_daily_bars("600963", "hfq", _bar("2026-11-06", 11.25))
        return ProviderResult(
            ProviderStatus.OK, _bar("2026-11-09", 11.40), {**query, "source": "sina"}
        )

    monkeypatch.setattr(bars_c, "_fetch_daily_bars_sina", _sina_merge_race)
    r_m1 = bars_c.get_daily_bars("600963", "2026-11-05", "2026-11-09", "hfq")
    assert r_m1.ok
    assert r_m1.query_info["coverage_status"] == "verified_complete"
    assert r_m1.query_info.get("missing_trade_dates") is None
    assert r_m1.degrade_reason is None
    assert list(r_m1.data["date"]) == ["2026-11-05", "2026-11-06", "2026-11-09"]
    # 同热进程紧接二次单票读也完全一致
    r_m2 = bars_c.get_daily_bars("600963", "2026-11-05", "2026-11-09", "hfq")
    assert r_m2.ok
    assert r_m2.query_info["coverage_status"] == "verified_complete"
    assert r_m2.query_info.get("missing_trade_dates") is None
    assert r_m2.degrade_reason is None
    assert math.isclose(float(r_m2.data["close"].iloc[1]), 11.25)


def test_intraday_history_deadline_freezes_ready_rows_and_retries_delayed(monkeypatch):
    from threading import Event, get_ident
    from time import monotonic
    from types import SimpleNamespace as NS

    import pandas as pd

    from app.services import paper_trading_intraday as intraday
    from app.services.data.provider_base import ProviderResult, ProviderStatus

    main = get_ident()
    release, returned = Event(), Event()
    calls = []
    held, delayed, ready = "600001", "600002", "600003"
    frame = pd.DataFrame([{"date": "2026-12-15", "close": 12.0}])

    def fetch(symbol, *_):
        assert (symbol == held) == (get_ident() == main)
        calls.append(symbol)
        if symbol == delayed and not release.is_set():
            release.wait(3)
            returned.set()
        return ProviderResult(ProviderStatus.OK, frame.copy(), {"source": "gm"})

    monkeypatch.setattr(intraday, "_intraday_bars_day_cache", {"trade_date": None})
    monkeypatch.setattr(intraday, "_get_intraday_pool_revisions", lambda *a: None)
    monkeypatch.setattr(
        intraday, "_load_intraday_daily_bars_cache", lambda *a, **kw: {}
    )
    intraday._reset_intraday_day_caches_if_needed("2026-12-16")
    service = NS(provider=NS(bars=NS(get_daily_bars=fetch)))
    stats = {}

    def load():
        return intraday._get_intraday_daily_bars_for_tick(
            service,
            [delayed, held, ready],
            start_date="2026-10-17",
            end_date="2026-12-15",
            held_symbols={held},
            history_deadline=monotonic() + 0.3,
            stats=stats,
        )

    try:
        pool = load()
        assert calls[0] == held and not returned.is_set()
        assert list(pool) == [held, ready] and pool.deferred_symbols == {delayed}
        assert stats["history_window_exhausted"] and stats["history_deferred"] == 1
        assert (
            intraday._build_intraday_daily_bars(
                service, delayed, "2026-10-17", "2026-12-16", None, pool
            )
            is None
        )
    finally:
        release.set()
    assert returned.wait(2)
    assert delayed not in intraday._intraday_bars_day_cache["frames"]
    assert delayed not in intraday._intraday_bars_day_cache["db_missing"]
    assert list(load()) == [delayed, held, ready]
    assert sorted(calls) == [held, delayed, delayed, ready] and delayed not in pool


def test_minute_prefetch_consumption_fallback_and_bucket_rollover(monkeypatch):
    from threading import Barrier, get_ident
    from time import monotonic
    from types import SimpleNamespace as NS

    import pandas as pd

    from app.services.data import realtime_market as rt
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.paper_trading_intraday import _patch_minute_bars

    day = "2026-12-16"
    store = rt._MinuteBarsBucketCache()
    bucket = [100]
    main = get_ident()
    overlap = Barrier(2, timeout=3)
    calls = []
    monkeypatch.setattr(rt, "get_shared_minute_bars_cache", lambda: store)
    monkeypatch.setattr(rt, "_minute_bars_bucket", lambda: bucket[0])

    def fetch(code, date, freq):
        current = bucket[0]
        calls.append((code, current))
        if current == 100:
            assert get_ident() != main
            overlap.wait()
        if code == "600002":
            return ProviderResult(ProviderStatus.MISSING_DATA)
        return ProviderResult(
            ProviderStatus.OK, pd.DataFrame([{"close": float(current)}])
        )

    def fallback(*args):
        assert get_ident() == main
        return ProviderResult(ProviderStatus.ERROR)

    monkeypatch.setattr(rt, "_get_gm_provider", lambda: NS(get_minute_bars=fetch))
    one, two = [
        rt.RealtimeMarketDataProvider(
            bridge=None, akshare_provider=None, baostock_factory=lambda: None
        )
        for _ in range(2)
    ]
    monkeypatch.setattr(one, "_fetch_pytdx_minute_bars", fallback)
    one.prefetch_minute_bars(["600001", "600002"], day, deadline=monotonic() + 5)
    bars = one.get_minute_bars("600001", day).data
    snap = rt.RealtimeMarketSnapshot(symbol="600001", last_price=99.5)
    assert _patch_minute_bars(bars, snap).iloc[-1].close == 99.5
    assert not one.get_minute_bars("600002", day).available
    one.finish_minute_prefetch()
    assert one.minute_bars_cache_stats()["prefetch"]["gm_unavailable"] == 1
    assert store.stats()["stores"] == 1
    two.prefetch_minute_bars(["600001"], day, deadline=monotonic() + 5)
    assert two.get_minute_bars("600001", day).data.iloc[0].close == 100
    assert store.stats()["cross_instance_hits"] == 1 and len(calls) == 2
    bucket[0] = 101
    two.prefetch_minute_bars(["600001"], day, deadline=monotonic() + 5)
    two._minute_jobs[("600001", day, "5")].result(timeout=3)
    bucket[0] = 102
    assert two.get_minute_bars("600001", day).data.iloc[0].close == 102
    store.put(("600001", day, "5"), 101, bars)
    assert one.get_minute_bars("600001", day).data.iloc[0].close == 102
    assert two.minute_bars_cache_stats()["prefetch"]["expired"] == 1


def test_worker_overrun_caps_one_expansion_without_losing_partial_budget(monkeypatch):
    from datetime import datetime

    from app.services.intraday_load_guard import IntradayLoadGuard, settings

    monkeypatch.setattr(
        settings, "paper_trading_intraday_load_min_candidate_budget", 100
    )
    monkeypatch.setattr(settings, "paper_trading_intraday_runtime_candidate_limit", 600)
    now = datetime.fromisoformat("2026-12-16T13:39:00+08:00")
    previous = {"cycle_id": "5:2026-12-16:1337", "completed_at": now.isoformat()}
    manifest = {
        "completed_intraday_cycle": previous,
        "last_intraday_tick_completed_at": previous["completed_at"],
        "next_candidate_budget": 300,
    }
    receipt = {
        **previous,
        "mode": "normal",
        "candidate_budget": 250,
        "planned_next_candidate_budget": 300,
        "interval_seconds": 60,
    }
    guard = IntradayLoadGuard()
    for seconds, busy in [(64.6, []), (58, ["2026-12-16T13:38"])]:
        worker = guard.record_worker_completion(receipt, seconds, busy)
        assert guard.begin_tick(5, 60, now, manifest).candidate_budget == 250
        assert guard.to_manifest_patch()["previous_worker_feedback"] == worker
        assert guard.begin_tick(5, 60, now, manifest).candidate_budget == 300
    guard.record_worker_completion({**receipt, "completed_at": "old"}, 70, [])
    assert guard.begin_tick(5, 60, now, manifest).candidate_budget == 300
    truncated = {
        "partial_evaluation": True,
        "ewma_per_symbol_eval_ms": 10923.0,
        "candidate_budget": 350,
        "next_candidate_budget": 175,
    }
    decision = guard.begin_tick(5, 60, now, truncated)
    assert decision.candidate_budget == 175 and decision.ewma_per_symbol_eval_ms == 0


@pytest.mark.parametrize(
    "case",
    [
        "cold",
        "incremental",
        "current",
        "gap",
        "invalid_prev",
        "wrong_date",
        "no_quote",
        "quote_error",
        "closed",
    ],
)
def test_daily_closing_prefix_after_sina(monkeypatch, case):
    """新浪补齐历史后仅当日可用收盘截面替代；保留非盘后查询的完整补源能力。"""
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as module
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.provider_base import ProviderResult, ProviderStatus
    from app.services.data.tencent_realtime_provider import TencentRealtimeProvider

    sym = "000002"
    start, prev, end = days = ["2026-12-14", "2026-12-15", "2026-12-16"]
    cache = _ProviderCache()
    disk = cache._disk = Mock()
    seed = pd.DataFrame({"date": [start], "close": [18.0]})
    disk.get_daily_bars_partial.return_value = None if case in ("cold", "gap") else seed
    bars = module.BarsProvider(cache)
    calendar = days
    monkeypatch.setattr(bars, "_get_expected_trade_dates", lambda *_: calendar)
    monkeypatch.setattr(bars, "_get_calendar_revision", lambda *_: calendar[-1])
    stockdb = Mock()
    stockdb.get_daily_ohlcv_cross_section.return_value = ProviderResult(
        ProviderStatus.MISSING_DATA
    )
    monkeypatch.setattr(module, "_get_stockdb_provider", lambda: stockdb)
    quote = dict(
        date=end,
        open=11.0,
        high=12.0,
        low=10.0,
        close=11.5,
        pre_close=10.0,
        turnover_rate=0.03,
    )

    def closing_bars(*_):
        if case == "quote_error":
            raise TimeoutError
        return ({} if case == "no_quote" else {sym: quote}, {})

    monkeypatch.setattr(TencentRealtimeProvider, "closing_bars", closing_bars)
    monkeypatch.setattr(bars, "_query_existing_db_rows", lambda *_: {})
    persist = Mock(return_value=True)
    monkeypatch.setattr(bars, "_persist_daily_bars_to_db", persist)
    gm = Mock(
        return_value=ProviderResult(
            ProviderStatus.DEGRADED,
            pd.DataFrame({"date": days, "close": [7, 8, 9]}),
            {"source": "gm_provider"},
        )
    )
    monkeypatch.setattr(bars, "_fetch_daily_bars_gm", gm)

    def sina(*_):
        nonlocal calendar
        if case == "closed":
            calendar = days[:-1]  # 慢请求期间目标日改为休市
        frame = pd.DataFrame(
            {"date": [prev], "close": [0 if case == "invalid_prev" else 20.0]}
        )
        if case == "cold":
            frame = pd.concat([seed, frame], ignore_index=True)
        if case == "current":
            frame.loc[1] = [end, 21.0]
        if case == "wrong_date":
            frame = frame.assign(date=start, __bt_date_key=prev)
        return ProviderResult(ProviderStatus.OK, frame, {"source": "sina"})

    monkeypatch.setattr(bars, "_fetch_daily_bars_sina_impl", sina)
    out, stats = bars.preload_runtime_daily_bars(
        [sym], start, end, use_closing_quotes=True
    )
    assert stats["ok"] == 1 and stats["error"] == stats["closing_prefix"] == 0
    audit = stats["delivery_by_symbol"][sym]
    assert stats["closing_prefix_after_sina"] == int(case in ("cold", "incremental"))
    if case in ("gap", "invalid_prev", "wrong_date", "no_quote", "quote_error"):
        gm.assert_called_once()
        if case == "quote_error":
            assert audit["tencent"]["status"] == "error"
        assert audit["price_source"] == "gm_provider"
        assert list(out[sym].close) == [7, 8, 9]
        persist.assert_not_called()
        return
    gm.assert_not_called()
    if case == "closed":
        assert stats["target_closed"] and audit["price_source"] is None
        assert list(out[sym].date) == days[:-1]
        return
    if case == "current":
        assert audit["price_source"] == "disk_cache+akshare_incremental"
        assert list(out[sym].close) == [18, 20, 21]
        return
    assert (
        audit["path"] == "closing_prefix_after_sina"
        and audit["price_source"] == "tencent_close"
    )
    assert (
        stats["coverage_verified_complete"] == 1
        and not stats["known_missing_dates_symbols"]
    )
    assert list(out[sym].close) == pytest.approx([18, 20, 23])
    assert out[sym].iloc[-1].open == pytest.approx(22)
    # 首次直写仅限新浪新增行，空库随后还会同步已有历史；均不得写入腾讯派生行。
    new_dates = [prev] if case == "incremental" else [start, prev]
    assert list(persist.call_args_list[0].args[-1].date) == new_dates
    assert all(end not in set(call.args[-1].date) for call in persist.call_args_list)
    assert list(disk.put_daily_bars.call_args.args[-1].date) == new_dates
    # 普通单票请求不能把前次仅为盘后临时跳过整段备源的结果当成已补完。
    plain = bars.get_daily_bars(sym, start, end)
    gm.assert_called_once()
    assert plain.query_info["source"] == "gm_provider" and list(plain.data.close) == [
        7,
        8,
        9,
    ]


@pytest.fixture()
def closing_stockdb(monkeypatch):
    from datetime import datetime
    from unittest.mock import Mock

    from app.services.data import stockdb_provider as stock

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 17, 15, 36, tzinfo=tz)

    monkeypatch.setattr(stock, "datetime", Clock)
    monkeypatch.setattr(stock, "_OHLCV_CROSS_SECTION_CACHE", {})
    monkeypatch.setattr(stock, "_STOCKDB_CIRCUIT_OPEN_UNTIL", 0.0)
    monkeypatch.setattr(stock, "_STOCKDB_CIRCUIT_HALF_OPEN_IN_FLIGHT", False)
    for key in (
        "stockdb_enabled",
        "stockdb_cross_section_enabled",
        "stockdb_share_info_enabled",
    ):
        monkeypatch.setattr(stock.settings, key, True)
    provider = stock.StockDBProvider()
    bridge = provider._bridge = Mock(last_error_status_code=None)
    bridge.get_stockdb_daily_cross_section.return_value = {
        "items": [
            {
                "code": "000002",
                "date": "20261217",
                "open": 11,
                "high": 13,
                "low": 10,
                "close": 12,
                "pre_close": 10,
                "turnover": 3,
            }
        ]
    }
    return provider, bridge


def _stockdb_dates(symbols, day="20261216"):
    return {
        "source": "stockdb",
        "trade_date": "20261217",
        "timed_out": False,
        "requested": len(symbols),
        "hit": len(symbols),
        "missing": 0,
        "error": 0,
        "items": {s: {"symbol": s, "status": "ok", "trade_date": day} for s in symbols},
    }


def test_stockdb_closing_check_requires_whole_batch_and_never_caches_local_miss(
    closing_stockdb,
):
    from app.services.data.provider_base import ProviderStatus

    provider, bridge = closing_stockdb
    fetch = provider.get_daily_ohlcv_cross_section
    symbols = [f"{n:06}" for n in range(1, 202)]
    probe = bridge.batch_get_stockdb_share_info
    probe.side_effect = [
        _stockdb_dates(symbols[:200]),
        _stockdb_dates(symbols[200:], "20261203"),
    ]
    result = fetch("2026-12-17", closing_symbols=symbols + [symbols[0]])
    check = result.query_info["section_check"]
    assert (
        result.status == ProviderStatus.MISSING_DATA and check["state"] == "all_older"
    )
    assert check["checked"] == check["requested"] == 201 and check["batches"] == 2
    assert check["latest_date"] == "2026-12-16" and not check["full_requested"]
    assert check["seconds"] >= 0 and check["full_seconds"] is None
    assert [c.kwargs["symbols"] for c in probe.call_args_list] == [
        symbols[:200],
        symbols[200:],
    ]
    bridge.get_stockdb_daily_cross_section.assert_not_called()
    # 同日第二次核对：最后一只已更新，不能被上次过期判断挡掉。
    probe.side_effect = [
        _stockdb_dates(symbols[:200]),
        _stockdb_dates(symbols[200:], "20261217"),
    ]
    result = fetch("2026-12-17", closing_symbols=symbols)
    assert result.query_info["section_check"]["state"] == "current_found"
    assert result.query_info["section_check"]["full_requested"]
    assert result.query_info["section_check"]["full_seconds"] >= 0
    assert result.data["000002"]["close"] == 12
    cached = fetch("2026-12-17", closing_symbols=["000002"])
    check = cached.query_info["section_check"]
    assert check["state"] == "cache_hit" and not check["full_requested"]
    assert check["full_seconds"] is None
    assert check["checked"] == check["batches"] == 0 and check["requested"] == 1
    assert (
        cached.data == result.data
        and result.query_info["section_check"]["batches"] == 2
    )
    assert probe.call_count == 4
    bridge.get_stockdb_daily_cross_section.assert_called_once()


@pytest.mark.parametrize(
    "case",
    [
        "wrong_day",
        "missing",
        "extra",
        "wrong_symbol",
        "count",
        "bad_date",
        "future",
        "too_old",
        "row_error",
        "timeout",
        "exception",
        "unsupported",
        "503",
        "historical",
        "ordinary",
        "disabled",
    ],
)
def test_stockdb_inconclusive_probe_keeps_original_section_and_circuit(
    closing_stockdb, monkeypatch, case
):
    from app.services.data import stockdb_provider as stock

    provider, bridge = closing_stockdb
    symbols = [f"{n:06}" for n in range(1, 202)]
    payload = _stockdb_dates(symbols[:200])
    probe = bridge.batch_get_stockdb_share_info
    probe.return_value = payload
    row = payload["items"][symbols[0]]
    if case == "wrong_day":
        payload["trade_date"] = "20261216"
    elif case == "missing":
        del payload["items"][symbols[0]]
    elif case == "extra":
        payload["items"][symbols[-1]] = row
    elif case == "wrong_symbol":
        row["symbol"] = symbols[-1]
    elif case == "count":
        payload["hit"] -= 1
    elif case in ("bad_date", "future", "too_old"):
        row["trade_date"] = {
            "bad_date": "20261131",
            "future": "20261218",
            "too_old": "20261115",
        }[case]
    elif case == "row_error":
        row["status"] = "error"
    elif case == "timeout":
        payload["timed_out"] = True
    elif case == "exception":
        probe.side_effect = TimeoutError
    elif case in ("unsupported", "503"):
        probe.return_value = None
        bridge.last_error_status_code = 503 if case == "503" else None
    elif case == "disabled":
        monkeypatch.setattr(stock.settings, "stockdb_share_info_enabled", False)
    day = "2026-12-16" if case == "historical" else "2026-12-17"
    result = provider.get_daily_ohlcv_cross_section(
        day, closing_symbols=None if case == "ordinary" else symbols
    )
    check = result.query_info["section_check"]
    assert check["state"] != "all_older"
    assert probe.call_count == (
        0 if case in ("historical", "ordinary", "disabled") else 1
    )
    if case == "503":
        assert (
            result.status == stock.ProviderStatus.UNAVAILABLE
            and result.query_info["circuit_open"]
        )
        assert not check["full_requested"]
        bridge.get_stockdb_daily_cross_section.assert_not_called()
    else:
        assert (
            check["full_requested"] and result.data["000002"]["turnover_rate"] == 0.03
        )
        bridge.get_stockdb_daily_cross_section.assert_called_once()


@pytest.mark.parametrize(
    "case",
    [
        "all_older",
        "partial",
        "empty",
        "failed",
        "malformed",
        "timeout_empty",
        "filtered_empty",
        "invalid_rows",
    ],
)
def test_daily_preload_consumes_closing_date_check(closing_stockdb, monkeypatch, case):
    from unittest.mock import Mock

    import pandas as pd

    from app.services.data import akshare_bars_provider as bars
    from app.services.data.akshare_provider_base import _ProviderCache
    from app.services.data.tencent_realtime_provider import TencentRealtimeProvider
    from app.services.paper_trading_daily import _daily_strategy_frame

    stockdb, bridge = closing_stockdb
    monkeypatch.setattr(bars, "_get_stockdb_provider", lambda: stockdb)
    cache = _ProviderCache()
    disk = cache._disk = Mock()
    provider = bars.BarsProvider(cache)
    days = ["2026-12-15", "2026-12-16", "2026-12-17"]
    disk.get_daily_bars_partial.return_value = pd.DataFrame(
        {"date": days[:2], "close": [18.0, 20.0]}
    )
    monkeypatch.setattr(provider, "_get_expected_trade_dates", lambda *_: days)
    monkeypatch.setattr(provider, "_get_calendar_revision", lambda *_: days[-1])
    monkeypatch.setattr(provider, "_query_existing_db_rows", lambda *_: {})
    monkeypatch.setattr(provider, "_persist_daily_bars_to_db", Mock(return_value=True))
    symbols = ["000001", "000002"]
    payload = _stockdb_dates(symbols)
    if case != "all_older":
        payload["items"]["000002"]["trade_date"] = "20261217"
    bridge.batch_get_stockdb_share_info.return_value = payload
    if case not in ("all_older", "partial"):
        bridge.get_stockdb_daily_cross_section.return_value = {
            "empty": {"items": [], "rows": 0},
            "failed": None,
            "malformed": {"error": "upstream failure"},
            "timeout_empty": {"timed_out": True, "items": []},
            "filtered_empty": {
                "items": [],
                "rows": 0,
                "raw_rows": 1,
                "mismatched_date_rows": 1,
            },
            "invalid_rows": {"items": [{"code": ""}]},
        }[case]
    quote = {
        "date": days[-1],
        "open": 10,
        "high": 12,
        "low": 9,
        "close": 11,
        "pre_close": 10,
        "turnover_rate": 0.02,
    }
    monkeypatch.setattr(
        TencentRealtimeProvider,
        "closing_bars",
        lambda *_: ({s: quote for s in symbols}, {}),
    )
    out, stats = provider.preload_runtime_daily_bars(
        symbols, days[0], days[-1], use_closing_quotes=True
    )
    check = stats["stockdb_section_check"]
    assert check["checked"] == 2 and check["full_requested"] == (case != "all_older")
    assert (check["full_seconds"] is not None) == check["full_requested"]
    assert stats["stockdb_section_status"] == {
        "all_older": "batch_not_updated",
        "partial": "ok",
        "empty": "missing_data",
    }.get(case, "error")
    assert stats["stockdb_today_rows"] == {"empty": 0, "partial": 1}.get(case)
    assert stats["stockdb_append_hit"] == int(case == "partial")
    assert list(out["000001"].close) == pytest.approx([18, 20, 22])
    assert list(out["000002"].close) == pytest.approx(
        [18, 20, 24 if case == "partial" else 22]
    )
    assert stats["delivery_by_symbol"]["000002"]["price_source"] == (
        "disk_cache+stockdb_today_append" if case == "partial" else "tencent_close"
    )
    for symbol in symbols:
        _, bar = _daily_strategy_frame(
            out[symbol], days[-1], stats["proven_prev_dates"]
        )
        from_section = case == "partial" and symbol == "000002"
        assert bar["status"] == "current" and bar["used_date"] == days[-1]
        assert bar["prev_close"] == 20
        assert bar["close"] == pytest.approx(24 if from_section else 22)
        assert bar["turnover_rate"] == (0.03 if from_section else 0.02)
    disk.put_daily_bars.assert_not_called()
    # 真实的完整空响应能复用，批次判定和错误均不能挡住新的全市场查询。
    again = stockdb.get_daily_ohlcv_cross_section(days[-1])
    assert (again.query_info["section_check"]["state"] == "cache_hit") == (
        case in ("partial", "empty")
    )
