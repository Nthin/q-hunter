"""统一 IntradayCache + 短熔断 / 降级装饰链（Phase B-10）。

设计目标：
1. 替代 `paper_trading_intraday.py` 中 4 个 module-level dict cache 的重复模板代码
   （events / northbound / dragon_tiger / sector），提供单一抽象。
2. 把 `IntradayLoadGuard.should_enable_lane` 决策、provider 调用、TTL 命中、
   stale-while-revalidate 回退、异常捕获，编排为一条「装饰链」。
3. 在 lane 级别叠一层短熔断（每 lane 独立计数 / 重置），避免单一外部源故障在
   一个 tick 里被反复重试拖累整个盘中节奏。

非目标：
- 不替代 `IntradayLoadGuard`（更上层的盘中负载守卫，跨 lane 协调全局）；
- 不替代 `app/services/data/akshare_provider_base.py:_ApiCircuitBreaker`
  （provider 内的长熔断，模块级 + 跨进程语义）。
"""

from __future__ import annotations

import logging
import time as _time_mod
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")

# 短熔断默认参数：3 次失败即触发；冷却 60s 后允许下一次探测调用。
DEFAULT_SHORT_CIRCUIT_FAIL_MAX = 3
DEFAULT_SHORT_CIRCUIT_RESET_SECONDS = 60.0

# Sentinel for "use cache value as default when lane disabled by short-circuit"
_MISSING = object()


# ---------------------------------------------------------------------------
# IntradayLaneCache：单 lane 单 trade_date 的轻量 TTL cache
# ---------------------------------------------------------------------------


@dataclass
class IntradayLaneCache(Generic[T]):
    """单 lane 缓存（per trade_date）。

    属性：
    - `name`：lane 名（仅用于日志）。
    - `ttl_seconds`：TTL；`None` = 无 TTL（按 trade_date 维度自然过期，盘前清空）。
    - `_store`：trade_date → (value, fetched_monotonic) 单 key dict。
    """

    name: str
    ttl_seconds: float | None = None
    _store: dict[str, tuple[T, float]] = field(default_factory=dict)

    def get(self, trade_date: str) -> T | None:
        cached = self._store.get(trade_date)
        if cached is None:
            return None
        value, fetched_at = cached
        if self.ttl_seconds is None:
            return value
        if (_time_mod.monotonic() - fetched_at) < self.ttl_seconds:
            return value
        return None

    def get_stale(self, trade_date: str) -> T | None:
        """返回缓存值，忽略 TTL（用于刷新失败后的降级回退）。"""
        cached = self._store.get(trade_date)
        return cached[0] if cached is not None else None

    def has_key(self, trade_date: str) -> bool:
        return trade_date in self._store

    def set(self, trade_date: str, value: T) -> None:
        # 仅保留当天 key，避免长跑进程中累积历史 trade_date 残留。
        self._store.clear()
        self._store[trade_date] = (value, _time_mod.monotonic())

    def clear(self) -> None:
        self._store.clear()


# ---------------------------------------------------------------------------
# IntradayLaneShortCircuit：lane 级短熔断
# ---------------------------------------------------------------------------


@dataclass
class IntradayLaneShortCircuit:
    """lane 级短熔断状态机。

    简化版三态：
    - closed：正常允许调用；
    - open：连续 `fail_max` 次失败后切到 open，禁止调用直到 `_reset_at_monotonic`；
    - half_open（隐式）：到达 `_reset_at_monotonic` 后允许下一次调用，
      调用结果决定是否回到 closed 或重置为 open。

    `record_success` / `record_failure` 由 `intraday_lane_call` 自动维护，
    业务层不直接接触状态字段。
    """

    name: str
    fail_max: int = DEFAULT_SHORT_CIRCUIT_FAIL_MAX
    reset_seconds: float = DEFAULT_SHORT_CIRCUIT_RESET_SECONDS
    _failure_count: int = 0
    _opened_at_monotonic: float | None = None

    @property
    def is_open(self) -> bool:
        if self._opened_at_monotonic is None:
            return False
        if (_time_mod.monotonic() - self._opened_at_monotonic) >= self.reset_seconds:
            # 进入 half-open（隐式）：下一次 call 允许尝试；不在这里复位计数，
            # 由 record_success / record_failure 决定。
            return False
        return True

    def record_success(self) -> None:
        self._failure_count = 0
        self._opened_at_monotonic = None

    def record_failure(self) -> None:
        self._failure_count += 1
        if self._failure_count >= self.fail_max:
            self._opened_at_monotonic = _time_mod.monotonic()

    def reset(self) -> None:
        self._failure_count = 0
        self._opened_at_monotonic = None


# ---------------------------------------------------------------------------
# intraday_lane_call：装饰链 entry point
# ---------------------------------------------------------------------------


@dataclass
class IntradayLaneResult(Generic[T]):
    """统一返回结构。

    `value`：当前 tick 用于业务的值（可能是新拉取 / TTL 命中 / stale 回退 / 默认）。
    `source`：本次 value 的来源标记，便于 manifest / 日志诊断。
    `provider_timed_out`：是否由 provider timeout 异常或超时型 result 触发。
    """

    value: T | None
    source: str
    provider_timed_out: bool = False


def intraday_lane_call(
    *,
    lane: str,
    cache: IntradayLaneCache[T],
    short_circuit: IntradayLaneShortCircuit | None,
    trade_date: str,
    lane_enabled: bool,
    fetch: Callable[[], T | None],
    cache_covers: Callable[[T], bool] | None = None,
    is_timeout_result: Callable[[Any], bool] | None = None,
    is_timeout_exception: Callable[[BaseException], bool] | None = None,
    default: T | None = None,
) -> IntradayLaneResult[T]:
    """通用 lane 装饰链。

    流程：
    1. 命中 `cache.get(trade_date)` → 直接返回 (`source="cache"`)；
    2. `lane_enabled=False`（被 IntradayLoadGuard 决策禁用） → 返回 stale or default
       （`source="lane_disabled_stale"` / `"lane_disabled_default"`）；
    3. `short_circuit.is_open` → 返回 stale or default
       （`source="short_circuit_open_stale"` / `"short_circuit_open_default"`）；
    4. 调 `fetch()`：成功 → 写入 cache，返回 (`source="fresh"`)；
       异常 / timeout / 空结果 → record_failure，返回 stale or default
       （`source="fetch_error_stale"` / `"fetch_error_default"`）。

    `fetch` 必须返回 `None` 表示 "拉取失败但不抛异常"（短路降级），
    返回非空值则被视为成功并写入缓存。
    """
    cached = cache.get(trade_date)
    if cached is not None and (cache_covers is None or cache_covers(cached)):
        return IntradayLaneResult(value=cached, source="cache")

    if not lane_enabled:
        stale = cache.get_stale(trade_date)
        if stale is not None:
            return IntradayLaneResult(value=stale, source="lane_disabled_stale")
        return IntradayLaneResult(value=default, source="lane_disabled_default")

    if short_circuit is not None and short_circuit.is_open:
        stale = cache.get_stale(trade_date)
        if stale is not None:
            return IntradayLaneResult(value=stale, source="short_circuit_open_stale")
        return IntradayLaneResult(value=default, source="short_circuit_open_default")

    provider_timed_out = False
    try:
        value = fetch()
    except BaseException as exc:
        if is_timeout_exception is not None:
            try:
                provider_timed_out = bool(is_timeout_exception(exc))
            except Exception:
                provider_timed_out = False
        if short_circuit is not None:
            short_circuit.record_failure()
        logger.debug(
            "lane=%s fetch 异常 | trade_date=%s | provider_timed_out=%s",
            lane,
            trade_date,
            provider_timed_out,
            exc_info=True,
        )
        stale = cache.get_stale(trade_date)
        if stale is not None:
            return IntradayLaneResult(
                value=stale,
                source="fetch_error_stale",
                provider_timed_out=provider_timed_out,
            )
        return IntradayLaneResult(
            value=default,
            source="fetch_error_default",
            provider_timed_out=provider_timed_out,
        )

    if is_timeout_result is not None:
        try:
            provider_timed_out = bool(is_timeout_result(value))
        except Exception:
            provider_timed_out = False

    if value is None:
        if short_circuit is not None:
            short_circuit.record_failure()
        stale = cache.get_stale(trade_date)
        if stale is not None:
            return IntradayLaneResult(
                value=stale,
                source="fetch_empty_stale",
                provider_timed_out=provider_timed_out,
            )
        return IntradayLaneResult(
            value=default,
            source="fetch_empty_default",
            provider_timed_out=provider_timed_out,
        )

    if short_circuit is not None:
        short_circuit.record_success()
    cache.set(trade_date, value)
    return IntradayLaneResult(
        value=value,
        source="fresh",
        provider_timed_out=provider_timed_out,
    )


# ---------------------------------------------------------------------------
# Registry：保留各 lane 的全局 cache + short-circuit 单例
# ---------------------------------------------------------------------------


class IntradayLaneRegistry:
    """每个 lane 单一持有 cache + short_circuit；单进程内共用。

    使用方式：
    ```
    registry = get_intraday_lane_registry()
    cache = registry.cache("events", ttl_seconds=None)
    breaker = registry.short_circuit("events")
    ```
    """

    def __init__(self) -> None:
        self._caches: dict[str, IntradayLaneCache[Any]] = {}
        self._short_circuits: dict[str, IntradayLaneShortCircuit] = {}

    def cache(self, lane: str, *, ttl_seconds: float | None) -> IntradayLaneCache[Any]:
        existing = self._caches.get(lane)
        if existing is None:
            existing = IntradayLaneCache(name=lane, ttl_seconds=ttl_seconds)
            self._caches[lane] = existing
        else:
            # 允许 lane 配置在线变更：把最新 ttl 应用到既有 cache。
            existing.ttl_seconds = ttl_seconds
        return existing

    def short_circuit(
        self,
        lane: str,
        *,
        fail_max: int = DEFAULT_SHORT_CIRCUIT_FAIL_MAX,
        reset_seconds: float = DEFAULT_SHORT_CIRCUIT_RESET_SECONDS,
    ) -> IntradayLaneShortCircuit:
        existing = self._short_circuits.get(lane)
        if existing is None:
            existing = IntradayLaneShortCircuit(
                name=lane,
                fail_max=fail_max,
                reset_seconds=reset_seconds,
            )
            self._short_circuits[lane] = existing
        return existing

    def reset_all(self) -> None:
        """测试 / 重启场景下清空所有 lane 状态。"""
        for c in self._caches.values():
            c.clear()
        for sc in self._short_circuits.values():
            sc.reset()

    def lane_names(self) -> Iterable[str]:
        return list(self._caches.keys())


_REGISTRY: IntradayLaneRegistry | None = None


def get_intraday_lane_registry() -> IntradayLaneRegistry:
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = IntradayLaneRegistry()
    return _REGISTRY


__all__ = [
    "DEFAULT_SHORT_CIRCUIT_FAIL_MAX",
    "DEFAULT_SHORT_CIRCUIT_RESET_SECONDS",
    "IntradayLaneCache",
    "IntradayLaneRegistry",
    "IntradayLaneResult",
    "IntradayLaneShortCircuit",
    "get_intraday_lane_registry",
    "intraday_lane_call",
]
