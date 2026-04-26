"""盘中行情聚合。

优先级：gmtrade quote → PyTDX → 新浪 HTTP。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from app.core.config import settings
from app.services.bridge_adapter import BridgeAdapter
from app.services.data.akshare_provider import AkshareProvider
from app.services.data.provider_base import ProviderResult
from app.services.data.pytdx_provider import PytdxProvider
from app.services.data.sina_realtime_provider import SinaRealtimeProvider

logger = logging.getLogger("data.realtime_market")
_gm_provider_instance = None
_PREFETCH_TIME_BUDGET_SECONDS = 8.0


def _get_gm_provider():
    global _gm_provider_instance
    if _gm_provider_instance is None:
        from app.services.data.gm_provider import GmProvider

        _gm_provider_instance = GmProvider()
    return _gm_provider_instance


class _SimpleCircuitBreaker:
    """通用熔断器。连续失败超阈值后进入冷却期，避免重复失败。"""

    def __init__(self, failure_threshold: int = 3, cooldown_seconds: float = 300):
        self._failures = 0
        self._threshold = failure_threshold
        self._cooldown = cooldown_seconds
        self._last_failure_at = 0.0
        self._lock = threading.Lock()

    @property
    def is_open(self) -> bool:
        """True 表示熔断中，应跳过调用。"""
        with self._lock:
            if self._failures < self._threshold:
                return False
            if time.monotonic() - self._last_failure_at > self._cooldown:
                # 冷却结束，半开状态允许一次探测
                return False
            return True

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            self._last_failure_at = time.monotonic()

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0


bridge_quote_breaker = _SimpleCircuitBreaker(failure_threshold=3, cooldown_seconds=60)


def _coerce_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        value = text.replace(",", "")
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass
class RealtimeMarketSnapshot:
    symbol: str
    sources: list[str] = field(default_factory=list)
    last_price: float | None = None
    open_price: float | None = None
    high_price: float | None = None
    low_price: float | None = None
    prev_close: float | None = None
    volume: float | None = None
    amount: float | None = None
    turnover_rate: float | None = None
    best_bid_price: float | None = None
    best_ask_price: float | None = None
    best_bid_volume: float | None = None
    best_ask_volume: float | None = None
    upper_limit_price: float | None = None
    lower_limit_price: float | None = None
    quote_ts: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def available(self) -> bool:
        return self.last_price is not None

    def merge(self, payload: dict[str, Any] | None, source: str) -> None:
        if not payload:
            return
        if source not in self.sources:
            self.sources.append(source)
        field_map = {
            "last_price": ("last_price", "last_px"),
            "open_price": ("open_price", "open_px"),
            "high_price": ("high_price", "high_px"),
            "low_price": ("low_price", "low_px"),
            "prev_close": ("prev_close", "prev_close_px"),
            "volume": ("volume", "total_volume"),
            "amount": ("amount", "total_amount"),
            "turnover_rate": ("turnover_rate",),
            "best_bid_price": ("best_bid_price", "bid_px_1"),
            "best_ask_price": ("best_ask_price", "ask_px_1"),
            "best_bid_volume": ("best_bid_volume", "bid_vol_1"),
            "best_ask_volume": ("best_ask_volume", "ask_vol_1"),
            "upper_limit_price": ("upper_limit_price", "upper_limit_px"),
            "lower_limit_price": ("lower_limit_price", "lower_limit_px"),
            "quote_ts": ("quote_ts", "ts"),
        }
        for attr, keys in field_map.items():
            if getattr(self, attr) is not None:
                continue
            for key in keys:
                if key not in payload:
                    continue
                value = payload.get(key)
                if attr == "quote_ts":
                    if value is not None:
                        setattr(self, attr, str(value))
                        break
                    continue
                float_value = _coerce_float(value)
                if float_value is None:
                    continue
                if attr == "turnover_rate" and float_value > 1:
                    float_value /= 100.0
                setattr(self, attr, float_value)
                break
        self.extra.update({f"{source}.{k}": v for k, v in payload.items()})


class RealtimeMarketDataProvider:
    def __init__(
        self,
        *,
        bridge: BridgeAdapter,
        akshare_provider: AkshareProvider,
        baostock_factory: Callable[[], Any],
        sina_provider: SinaRealtimeProvider | None = None,
    ) -> None:
        self._bridge = bridge
        self._akshare_provider = akshare_provider
        self._baostock_factory = baostock_factory
        self._pytdx = PytdxProvider()
        self._sina = sina_provider or SinaRealtimeProvider()
        self._pytdx_cache: dict[str, dict[str, Any]] = {}
        self._sina_cache: dict[str, dict[str, Any]] = {}
        self._prefetched_codes: set[str] = set()
        self._pytdx_failure_count = 0
        self._pytdx_unhealthy = False
        self._pytdx_last_health_check_at = 0.0

    def _can_attempt_pytdx(self) -> bool:
        if not self._pytdx.is_enabled():
            return False
        if not self._pytdx_unhealthy:
            return True
        return (time.monotonic() - self._pytdx_last_health_check_at) >= 60

    def _record_pytdx_failure(self) -> None:
        self._pytdx_failure_count += 1
        if self._pytdx_failure_count >= 3:
            self._pytdx_unhealthy = True
            self._pytdx_last_health_check_at = time.monotonic()

    def _record_pytdx_success(self) -> None:
        self._pytdx_failure_count = 0
        self._pytdx_unhealthy = False
        self._pytdx_last_health_check_at = 0.0

    @property
    def pytdx_enabled(self) -> bool:
        return self._can_attempt_pytdx()

    def prefetch_snapshots(self, symbols: list[str]) -> None:
        """批量预加载行情到缓存；PyTDX 异常时降级到 Sina，不阻断盘中执行。"""
        self._pytdx_cache.clear()
        self._sina_cache.clear()
        codes = [str(s).strip().zfill(6) for s in symbols]
        self._prefetched_codes = set(codes)
        deadline = time.monotonic() + _PREFETCH_TIME_BUDGET_SECONDS

        if self._can_attempt_pytdx():
            pytdx_failed = False
            try:
                self._pytdx_cache = self._pytdx.batch_get_quote_snapshots(
                    codes, deadline_monotonic=deadline
                )
            except Exception as exc:
                self._pytdx_cache = {}
                self._record_pytdx_failure()
                pytdx_failed = True
                logger.warning("prefetch_snapshots: PyTDX 批量 quote 失败: %s", exc)
            if self._pytdx_cache:
                self._record_pytdx_success()
            elif not pytdx_failed and self._can_attempt_pytdx():
                self._record_pytdx_failure()
            logger.info(
                "prefetch_snapshots: %d symbols requested, %d pytdx cached",
                len(codes),
                len(self._pytdx_cache),
            )
            # 仅对成功拿到 PyTDX 行情的代码预取流通股本；空缓存直接跳过。
            successful_codes = [
                code for code, data in self._pytdx_cache.items() if data
            ]
            if successful_codes and time.monotonic() < deadline:
                try:
                    self._pytdx.batch_prefetch_float_shares(
                        successful_codes, deadline_monotonic=deadline
                    )
                except Exception as exc:
                    logger.warning(
                        "prefetch_snapshots: PyTDX 流通股本预取失败: %s", exc
                    )
            # 为已有行情的股票计算 turnover_rate
            cached_float_shares = getattr(self._pytdx, "get_cached_float_shares", None)
            for code, data in self._pytdx_cache.items():
                if data.get("turnover_rate") is None and data.get("volume"):
                    float_shares = (
                        cached_float_shares(code)
                        if callable(cached_float_shares)
                        else None
                    )
                    if float_shares and float_shares > 0:
                        tr = data["volume"] / float_shares * 100.0
                        data["turnover_rate"] = round(tr, 4)
        missing_codes = [code for code in codes if code not in self._pytdx_cache]
        if missing_codes:
            self._sina_cache = self._sina.batch_get_quote_snapshots(missing_codes)

    def clear_prefetch_cache(self) -> None:
        """清除批量预取缓存。"""
        self._pytdx_cache.clear()
        self._sina_cache.clear()
        self._prefetched_codes.clear()
        self._sina.clear_prefetch_cache()

    def get_snapshot(
        self, symbol: str, *, include_bridge: bool = True
    ) -> RealtimeMarketSnapshot | None:
        code = str(symbol).strip().zfill(6)
        snapshot = RealtimeMarketSnapshot(symbol=code)

        if include_bridge:
            if not bridge_quote_breaker.is_open:
                bridge_payload = self._bridge.get_quote_snapshot(code)
                if bridge_payload:
                    bridge_quote_breaker.record_success()
                    snapshot.merge(bridge_payload, "bridge")
                else:
                    bridge_quote_breaker.record_failure()

        if self._can_attempt_pytdx():
            if code in self._pytdx_cache:
                snapshot.merge(self._pytdx_cache[code], "pytdx")
                self._record_pytdx_success()
            elif code not in self._prefetched_codes:
                pytdx_result = self._pytdx.get_quote_snapshot(code)
                if pytdx_result.available and isinstance(pytdx_result.data, dict):
                    snapshot.merge(pytdx_result.data, "pytdx")
                    self._record_pytdx_success()
                else:
                    self._record_pytdx_failure()

            # 盘中快照读取不能触发逐只流通股本网络请求；只使用预取缓存。
            if snapshot.turnover_rate is None and snapshot.volume is not None:
                cached_float_shares = getattr(
                    self._pytdx, "get_cached_float_shares", None
                )
                float_shares = (
                    cached_float_shares(code) if callable(cached_float_shares) else None
                )
                if float_shares and float_shares > 0:
                    tr = snapshot.volume / float_shares * 100.0
                    snapshot.turnover_rate = round(tr, 4)

        if snapshot.last_price is None:
            sina_payload = self._sina_cache.get(code)
            if sina_payload is None and code not in self._prefetched_codes:
                sina_result = self._sina.get_quote_snapshot(code)
                if sina_result.available and isinstance(sina_result.data, dict):
                    sina_payload = sina_result.data
            if sina_payload:
                snapshot.merge(sina_payload, "sina")

        return snapshot if snapshot.available else None

    def get_minute_bars(
        self, symbol: str, trade_date: str, freq: str = "5"
    ) -> ProviderResult:
        code = str(symbol).strip().zfill(6)
        # GM 前置：优先通过掘金 bridge 获取分钟线
        try:
            gm = _get_gm_provider()
            gm_result = gm.get_minute_bars(code, trade_date, freq=freq)
            if gm_result.available:
                return gm_result
        except Exception:
            pass
        if self._can_attempt_pytdx():
            pytdx_result = self._pytdx.get_minute_bars(code, trade_date, freq=freq)
            if pytdx_result.available:
                self._record_pytdx_success()
                return pytdx_result
            self._record_pytdx_failure()
        return self._baostock_factory().get_minute_bars(code, trade_date, freq=freq)
