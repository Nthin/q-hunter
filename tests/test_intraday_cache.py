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
    monkeypatch.setattr(m, "_get_intraday_daily_bars_for_tick", lambda *a, **k: {})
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
            requirements=NS(need_minute_bars=False, need_sector_data=False),
        )
        m._step_warmup_intraday_lanes(s)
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
                    {"secCode": "000001", "announcementTitle": "无关公告"}
                ]
                if is_sz
                else [],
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


@pytest.mark.parametrize("source", ["cninfo", "szse"])
def test_complete_pages_do_not_certify_interrupted_event_conversion(
    monkeypatch, source
):
    from types import SimpleNamespace as NS
    from app.services.data.event_provider import EventDataProvider
    from app.services.data.provider_base import ProviderResult, ProviderStatus

    provider = EventDataProvider()
    target = "000678" if source == "szse" else "600000"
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
