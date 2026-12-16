"""盘中行情聚合。

优先级：gmtrade quote → PyTDX → 新浪 HTTP → 腾讯 HTTP。
"""

from __future__ import annotations

import logging
import math
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, cast

from app.services import daily_perf_probe as _perf_probe
from app.services.bridge_adapter import BridgeAdapter
from app.services.data.akshare_provider import AkshareProvider
from app.services.data.provider_base import ProviderResult, ProviderStatus
from app.services.data.pytdx_provider import PytdxProvider
from app.services.data.sina_realtime_provider import SinaRealtimeProvider
from app.services.data.tencent_realtime_provider import TencentRealtimeProvider

logger = logging.getLogger("data.realtime_market")
_gm_provider_instance = None
_PREFETCH_TIME_BUDGET_SECONDS = 8.0
# 分钟线按 5 分钟 bar bucket 复用：同一 bucket 内 bar 序列不会新增，只有进行中
# bar 的 volume 在变（close/high/low 由 _patch_minute_bars 用实时快照重写）。
_MINUTE_BARS_CACHE_BUCKET_SECONDS = 300
_MINUTE_PREFETCH_WORKERS = 4
_minute_executor = ThreadPoolExecutor(
    max_workers=_MINUTE_PREFETCH_WORKERS, thread_name_prefix="intraday-minute"
)


def _minute_bars_bucket(now: float | None = None) -> int:
    """当前 5 分钟 bar bucket 序号（epoch 对齐；CST=UTC+8 整小时，边界一致）。"""
    stamp = time.time() if now is None else now
    return int(stamp // _MINUTE_BARS_CACHE_BUCKET_SECONDS)


def _get_gm_provider():
    global _gm_provider_instance
    if _gm_provider_instance is None:
        from app.services.data.gm_provider import GmProvider

        _gm_provider_instance = GmProvider()
    return _gm_provider_instance


class _MinuteBarsBucketCache:
    """进程级分钟线 bucket 缓存（跨 `RealtimeMarketDataProvider` 实例共享）。

    缓存键 `(symbol, trade_date, freq)` 只描述市场数据，与调用方实例无关；
    盘中每 tick 都会新建 `PaperTradingService`（进而新建 provider），缓存若挂在
    provider 实例上则每 tick 归零，命中率恒为 0（2026-10-21 现场：同一 bucket 内
    相邻两个 tick 的 `calls` 都不累加、`hits` 恒为 0）。这里把状态提升到进程级，
    让 bucket 内跨 tick 真正复用。

    命中返回的是 bucket 内首次拉取的快照。bucket 内已完成的 bar 不变，但**进行中
    的最后一根 bar 的 volume/amount 仍在增长**（实测同一根 5 分钟 bar 内 65 秒
    再增加 94000 股），所以命中结果必须由调用方用实时快照重写进行中 bar 的量，
    否则 `vwap` / `tail_volume_ratio` 会拿到最多 5 分钟前的累计量（见
    `paper_trading_intraday._patch_in_progress_bar_volume`）。

    `provider_instances` 回显绕过缓存的 provider 实例创建次数：它不为 1 但仍能
    `hits > 0`，才证明缓存的生命周期确实长于实例，避免再次出现「只在单实例
    复用路径上验证命中率」的假通过。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._frames: dict[tuple[str, str, str], Any] = {}
        self._frame_owners: dict[tuple[str, str, str], int | None] = {}
        self._bucket: int | None = None
        self._stats: dict[str, int] = {
            "calls": 0,
            "hits": 0,
            "misses": 0,
            "stores": 0,
            "cross_instance_hits": 0,
        }
        self._provider_instances = 0
        self._stats_since: str | None = None

    def note_provider_instance(self) -> int:
        with self._lock:
            self._provider_instances += 1
            return self._provider_instances

    def _expire_minute_bars_cache_unlocked(self, bucket: int) -> bool:
        """bucket 翻转即整体失效；返回 True 表示当前 bucket 的缓存可用。"""
        if self._bucket is not None and bucket < self._bucket:
            return False
        if self._bucket != bucket:
            self._frames.clear()
            self._frame_owners.clear()
            self._bucket = bucket
            return False
        return True

    def contains(self, key: tuple[str, str, str], bucket: int) -> bool:
        # 仅放行缺失项；排队检查不是策略消费，不能虚增命中次数。
        with self._lock:
            return self._bucket == bucket and key in self._frames

    def take(
        self, key: tuple[str, str, str], bucket: int, provider_id: int | None = None
    ) -> Any | None:
        """命中则返回帧副本（避免调用方改写缓存帧）；未命中返回 None。"""
        with self._lock:
            self._stats["calls"] += 1
            if self._stats_since is None:
                from datetime import datetime

                self._stats_since = datetime.now().isoformat(timespec="seconds")
            if not self._expire_minute_bars_cache_unlocked(bucket):
                self._stats["misses"] += 1
                return None
            frame = self._frames.get(key)
            if frame is None:
                self._stats["misses"] += 1
                return None
            self._stats["hits"] += 1
            owner = self._frame_owners.get(key)
            if owner is not None and provider_id is not None and owner != provider_id:
                self._stats["cross_instance_hits"] += 1
        try:
            return frame.copy()
        except Exception:
            return frame

    def put(
        self,
        key: tuple[str, str, str],
        bucket: int,
        data: Any,
        provider_id: int | None = None,
    ) -> None:
        try:
            frame = data.copy()
        except Exception:
            return
        with self._lock:
            if self._bucket is not None and self._bucket > bucket:
                return
            self._expire_minute_bars_cache_unlocked(bucket)
            self._frames[key] = frame
            self._frame_owners[key] = provider_id
            self._stats["stores"] += 1

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "scope": "process",
                "bucket_seconds": _MINUTE_BARS_CACHE_BUCKET_SECONDS,
                "bucket": self._bucket,
                "cache_size": len(self._frames),
                "provider_instances": self._provider_instances,
                "stats_since": self._stats_since,
                **self._stats,
            }

    def reset(self) -> None:
        """测试用：清空帧与计数。"""
        with self._lock:
            self._frames.clear()
            self._bucket = None
            self._frame_owners.clear()
            self._stats = {
                "calls": 0,
                "hits": 0,
                "misses": 0,
                "stores": 0,
                "cross_instance_hits": 0,
            }
            self._stats_since = None


_shared_minute_bars_cache: _MinuteBarsBucketCache | None = None
_shared_minute_bars_cache_lock = threading.Lock()


def get_shared_minute_bars_cache() -> _MinuteBarsBucketCache:
    """进程级分钟线缓存单例（首次调用时创建）。"""
    global _shared_minute_bars_cache
    if _shared_minute_bars_cache is None:
        with _shared_minute_bars_cache_lock:
            if _shared_minute_bars_cache is None:
                _shared_minute_bars_cache = _MinuteBarsBucketCache()
    return _shared_minute_bars_cache


class _SimpleCircuitBreaker:
    """通用熔断器。连续失败超阈值后进入冷却期，避免重复失败。"""

    def __init__(
        self,
        failure_threshold: int = 3,
        cooldown_seconds: float = 300,
        cooldown_map: dict[str, float] | None = None,
    ):
        self._failures = 0
        self._threshold = failure_threshold
        self._default_cooldown = cooldown_seconds
        self._cooldown_map = dict(cooldown_map or {})
        self._last_failure_at = 0.0
        self._last_failure_category = "default"
        self._half_open_probe_in_progress = False
        self._lock = threading.Lock()

    @property
    def is_open(self) -> bool:
        """True 表示熔断中，应跳过调用。"""
        with self._lock:
            if self._failures < self._threshold:
                return False
            cooldown = self._cooldown_map.get(
                self._last_failure_category, self._default_cooldown
            )
            if time.monotonic() - self._last_failure_at > cooldown:
                # 冷却结束，半开状态只允许一次探测。
                if self._half_open_probe_in_progress:
                    return True
                self._half_open_probe_in_progress = True
                return False
            return True

    def record_failure(self, error_category: str | None = None) -> None:
        with self._lock:
            self._failures += 1
            self._last_failure_at = time.monotonic()
            if error_category:
                self._last_failure_category = error_category
            else:
                self._last_failure_category = "default"
            self._half_open_probe_in_progress = False

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._last_failure_category = "default"
            self._half_open_probe_in_progress = False


bridge_quote_breaker = _SimpleCircuitBreaker(
    failure_threshold=3,
    cooldown_seconds=60,
    cooldown_map={"rate_limit": 120, "forbidden": 300, "default": 60},
)


def _coerce_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        value = text.replace(",", "")
    try:
        number = float(value)
        return number if math.isfinite(number) else None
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
    field_sources: dict[str, str] = field(default_factory=dict)

    @property
    def available(self) -> bool:
        return self.last_price is not None and self.last_price > 0

    @property
    def missing_price_fields(self) -> list[str]:
        """原始报价拼接到复权日线需要这些字段；不影响仅需最新价的订单路径。"""
        return [
            name
            for name in (
                "last_price",
                "prev_close",
                "open_price",
                "high_price",
                "low_price",
            )
            if (value := _coerce_float(getattr(self, name))) is None or value <= 0
        ]

    def price_diagnostics(self, trade_date: str) -> dict[str, Any]:
        """只用当日源端明确状态分类；缺失/陈旧/矛盾状态保留unknown。"""
        statuses = {
            source: {
                "raw_status": self.extra.get(f"{source}.quote_status"),
                "trading_status": self.extra.get(f"{source}.trading_status", "unknown"),
                "quote_ts": self.extra.get(f"{source}.quote_ts"),
            }
            for source in self.sources
        }
        current = {
            item["trading_status"]
            for item in statuses.values()
            if str(item["quote_ts"] or "").startswith(trade_date)
            and item["trading_status"] in {"suspended", "trading"}
        }
        status = next(iter(current)) if len(current) == 1 else "unknown"
        return {
            "symbol": self.symbol,
            "trade_date": trade_date,
            "trading_status": status,
            "source_statuses": statuses,
            "missing_fields": self.missing_price_fields,
            "field_sources": dict(self.field_sources),
            "quote_ts": self.quote_ts,
        }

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
                        self.field_sources[attr] = source
                        break
                    continue
                float_value = _coerce_float(value)
                if float_value is None or float_value < 0:
                    continue
                if (
                    attr.endswith("price") or attr == "prev_close"
                ) and float_value == 0:
                    continue
                # Provider 输出换手率统一为小数比例；不得按 >1 猜测上游单位。
                setattr(self, attr, float_value)
                self.field_sources[attr] = source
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
        tencent_provider: TencentRealtimeProvider | None = None,
    ) -> None:
        self._bridge = bridge
        self._akshare_provider = akshare_provider
        self._baostock_factory = baostock_factory
        self._pytdx = PytdxProvider()
        self._sina = sina_provider or SinaRealtimeProvider()
        self._tencent = tencent_provider or TencentRealtimeProvider()
        self._pytdx_cache: dict[str, dict[str, Any]] = {}
        self._sina_cache: dict[str, dict[str, Any]] = {}
        self._tencent_cache: dict[str, dict[str, Any]] = {}
        self._bridge_cache: dict[str, dict[str, Any]] = {}
        self._bridge_prefetched_codes: set[str] = set()
        self._prefetched_codes: set[str] = set()
        self._pytdx_failure_count = 0
        self._pytdx_unhealthy = False
        self._pytdx_last_health_check_at = 0.0
        # 分钟线 bucket 缓存：进程级共享（跨 tick / 跨 provider 实例复用）。
        # 计数器暴露到盘中 manifest，用于区分「缓存未生效」与「已生效且全命中」。
        self._minute_bars_store = get_shared_minute_bars_cache()
        self._minute_bars_provider_id = self._minute_bars_store.note_provider_instance()
        self._minute_jobs: dict[tuple[str, str, str], Future] = {}
        self._prefetch_bucket: int | None = None
        self._minute_deadline = 0.0
        self._minute_cycle: dict[str, int] = {}

    @staticmethod
    def _payload_has_daily_prices(payload: dict[str, Any] | None) -> bool:
        snapshot = RealtimeMarketSnapshot(symbol="")
        snapshot.merge(payload, "probe")
        return not snapshot.missing_price_fields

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

    def prefetch_snapshots(
        self,
        symbols: list[str],
        *,
        bridge_symbols: list[str] | None = None,
        turnover_trade_date: str | None = None,
    ) -> None:
        """批量预加载行情到缓存；优先走 HTTP 批量源，不阻断盘中执行。

        `bridge_symbols`：需要 bridge 口径快照的标的（通常为持仓），走
        bridge 批量端点一次拉回；旧 bridge 无批量端点时自然回退单标的。
        """
        self._pytdx_cache.clear()
        self._sina_cache.clear()
        self._tencent_cache.clear()
        # 用赋值而非 .clear()：对缺失属性（旧实例/半初始化）也能自愈。
        self._bridge_cache = {}
        self._bridge_prefetched_codes = set()
        codes = [str(s).strip().zfill(6) for s in symbols]
        self._prefetched_codes = set(codes)
        self._turnover_trade_date = turnover_trade_date

        # 持仓标的 bridge 批量预取（P3）：失败 / 旧 bridge 无端点时保持空缓存，
        # get_snapshot 仍会逐只回退，行为不变。
        bridge_codes = [
            str(s).strip().zfill(6) for s in (bridge_symbols or []) if str(s).strip()
        ]
        if bridge_codes and not bridge_quote_breaker.is_open:
            try:
                self._bridge_cache = self._bridge.batch_get_quote_snapshots(
                    bridge_codes
                )
                if self._bridge_cache:
                    bridge_quote_breaker.record_success()
                    self._bridge_prefetched_codes = set(self._bridge_cache.keys())
            except Exception:
                logger.debug("bridge 批量快照预取失败", exc_info=True)

        if not codes:
            return

        # qh 现网中 PyTDX 批量 quote 在 50-symbol chunk 下可能长时间阻塞，
        # 即使设置了 prefetch deadline 也会在单次 RPC 内卡满整轮 tick。
        # 盘中主路径改为 HTTP 批量预取：新浪优先、腾讯补齐；PyTDX 仅保留
        # 单标的兑底读取与分钟线回退，不再参与候选池批量预取。
        self._sina_cache = self._sina.batch_get_quote_snapshots(codes)
        missing_codes = [
            code
            for code in codes
            if not self._payload_has_daily_prices(self._sina_cache.get(code))
            or (
                turnover_trade_date
                and not any(
                    self._current_turnover(payload, turnover_trade_date) is not None
                    for payload in (
                        self._bridge_cache.get(code),
                        self._sina_cache.get(code),
                    )
                )
            )
        ]
        if missing_codes:
            self._tencent_cache = self._tencent.batch_get_quote_snapshots(missing_codes)

    @staticmethod
    def _current_turnover(payload, trade_date):
        if not payload or not str(
            payload.get("quote_ts") or payload.get("ts") or ""
        ).startswith(trade_date):
            return None
        rate = _coerce_float(payload.get("turnover_rate"))
        return rate if rate is not None and rate >= 0 else None

    def clear_prefetch_cache(self) -> None:
        """清除批量预取缓存。"""
        self.finish_minute_prefetch()
        self._minute_cycle = {}
        self._turnover_trade_date = None
        self._pytdx_cache.clear()
        self._sina_cache.clear()
        self._tencent_cache.clear()
        self._bridge_cache = {}
        self._bridge_prefetched_codes = set()
        self._prefetched_codes.clear()
        self._sina.clear_prefetch_cache()
        self._tencent.clear_prefetch_cache()

    def get_snapshot(
        self, symbol: str, *, include_bridge: bool = True
    ) -> RealtimeMarketSnapshot | None:
        code = str(symbol).strip().zfill(6)
        snapshot = RealtimeMarketSnapshot(symbol=code)

        if include_bridge:
            cached_bridge = getattr(self, "_bridge_cache", {}).get(code)
            if cached_bridge:
                snapshot.merge(cached_bridge, "bridge")
            elif (
                code not in getattr(self, "_bridge_prefetched_codes", set())
                and not bridge_quote_breaker.is_open
            ):
                bridge_payload = self._bridge.get_quote_snapshot(code)
                if bridge_payload:
                    bridge_quote_breaker.record_success()
                    snapshot.merge(bridge_payload, "bridge")
                else:
                    status_code = getattr(self._bridge, "last_error_status_code", None)
                    error_category = None
                    if status_code == 429:
                        error_category = "rate_limit"
                    elif status_code == 403:
                        error_category = "forbidden"
                    bridge_quote_breaker.record_failure(error_category)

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
                raw_float_shares = cast(
                    float | None,
                    cached_float_shares(code)
                    if callable(cached_float_shares)
                    else None,
                )
                if raw_float_shares is not None and raw_float_shares > 0:
                    snapshot.turnover_rate = snapshot.volume / raw_float_shares
                    snapshot.field_sources["turnover_rate"] = (
                        "volume/pytdx_cached_float_shares"
                    )

        # 先消费本周期已有缓存，只补缺项，不覆盖 bridge/PyTDX 的有效值。
        # bridge 有 last_price 但无 prev_close 是常见路径，不能因此跳过备用源。
        snapshot.merge(self._sina_cache.get(code), "sina")
        if snapshot.missing_price_fields and code not in self._prefetched_codes:
            sina_result = self._sina.get_quote_snapshot(code)
            if sina_result.available and isinstance(sina_result.data, dict):
                snapshot.merge(sina_result.data, "sina")
        snapshot.merge(self._tencent_cache.get(code), "tencent")
        if snapshot.missing_price_fields and code not in self._prefetched_codes:
            tencent_result = self._tencent.get_quote_snapshot(code)
            if tencent_result.available and isinstance(tencent_result.data, dict):
                snapshot.merge(tencent_result.data, "tencent")

        # 按字段自身来源的报价时间判断，不能借用另一个源的当天时间。
        day = getattr(self, "_turnover_trade_date", None)
        if day:
            original_source = snapshot.field_sources.pop("turnover_rate", None)
            original_rate = snapshot.turnover_rate
            snapshot.turnover_rate = None
            for source in snapshot.sources:
                value = self._current_turnover(
                    {
                        "quote_ts": snapshot.extra.get(f"{source}.quote_ts")
                        or snapshot.extra.get(f"{source}.ts"),
                        "turnover_rate": snapshot.extra.get(f"{source}.turnover_rate"),
                    },
                    day,
                )
                if value is not None:
                    snapshot.turnover_rate = value
                    snapshot.field_sources["turnover_rate"] = source
                    break
            if (
                snapshot.turnover_rate is None
                and original_source == "volume/pytdx_cached_float_shares"
            ):
                volume_source = snapshot.field_sources.get("volume")
                if str(
                    snapshot.extra.get(f"{volume_source}.quote_ts")
                    or snapshot.extra.get(f"{volume_source}.ts")
                    or ""
                ).startswith(day):
                    snapshot.turnover_rate = original_rate
                    snapshot.field_sources["turnover_rate"] = original_source

        snapshot.extra["price_contract"] = {
            "price_basis": "raw",
            "turnover_rate_unit": "decimal_ratio",
            "missing_fields": snapshot.missing_price_fields,
            "field_sources": dict(snapshot.field_sources),
        }
        return snapshot if snapshot.available else None

    def prefetch_minute_bars(
        self, symbols: list[str], trade_date: str, *, deadline: float
    ) -> None:
        """只在后台请求 GM；PyTDX 连接、缓存发布和快照修正仍属于消费线程。"""
        self.finish_minute_prefetch()
        bucket = self._prefetch_bucket = _minute_bars_bucket()
        self._minute_deadline = deadline
        self._minute_cycle = {
            "workers": _MINUTE_PREFETCH_WORKERS,
            "scheduled": 0,
            "cached": 0,
            "consumed": 0,
            "gm_unavailable": 0,
            "expired": 0,
            "deferred": 0,
        }

        probe = _perf_probe.current()

        def request(code: str):
            if time.monotonic() >= deadline or _minute_bars_bucket() != bucket:
                return None
            with _perf_probe.bind_calls(probe, ""):
                _perf_probe.incr("minute_prefetch_started")
                with _perf_probe.timed_call("warmup.minute_gm") as slot:
                    result = _get_gm_provider().get_minute_bars(
                        code, trade_date, freq="5"
                    )
                    slot["outcome"] = result.status.value
                    return result

        for code in dict.fromkeys(str(s).strip().zfill(6) for s in symbols):
            key = (code, trade_date, "5")
            if self._minute_bars_store.contains(key, bucket):
                self._minute_cycle["cached"] += 1
                continue
            if time.monotonic() >= deadline:
                self._minute_cycle["deferred"] += 1
                continue
            self._minute_jobs[key] = _minute_executor.submit(request, code)
            self._minute_cycle["scheduled"] += 1

    def finish_minute_prefetch(self) -> None:
        if self._minute_jobs:
            self._minute_cycle["unused"] = len(self._minute_jobs)
            for job in self._minute_jobs.values():
                job.cancel()
            self._minute_jobs.clear()
        self._prefetch_bucket = None

    def get_minute_bars(
        self, symbol: str, trade_date: str, freq: str = "5"
    ) -> ProviderResult:
        """盘中分钟线：同一 5 分钟 bar bucket 内复用，不再每 tick 全量重拉。

        缓存只存成功结果，失败（MISSING_DATA/ERROR）不缓存，下一 tick 仍会重试；
        bucket 翻转时整体失效，每 5 分钟首个调用向 bridge 重拉一次。
        """
        code = str(symbol).strip().zfill(6)
        key = (code, trade_date, freq)
        bucket = _minute_bars_bucket()
        cached = self._take_minute_bars_cache(key, bucket)
        if cached is not None:
            return ProviderResult(
                status=ProviderStatus.OK,
                data=cached,
                query_info={
                    "provider": "realtime_market",
                    "symbol": code,
                    "trade_date": trade_date,
                    "freq": freq,
                    "source": "minute_bars_cache",
                    "rows": len(cached),
                },
            )
        job = self._minute_jobs.pop(key, None)
        if job is not None and self._prefetch_bucket == bucket:
            try:
                result = job.result(
                    timeout=max(0.0, self._minute_deadline - time.monotonic())
                )
            except TimeoutError:
                job.cancel()
                self._minute_cycle["deferred"] += 1
                return ProviderResult(
                    status=ProviderStatus.ERROR, error_message="minute prefetch timeout"
                )
            except Exception:
                result = None
                logger.warning("分钟线 GM 预取失败 | symbol=%s", code, exc_info=True)
            if time.monotonic() >= self._minute_deadline:
                self._minute_cycle["deferred"] += 1
                return ProviderResult(
                    status=ProviderStatus.UNAVAILABLE,
                    degrade_reason="minute prefetch deadline",
                )
            if _minute_bars_bucket() != bucket:
                self._minute_cycle["expired"] += 1
                return self.get_minute_bars(code, trade_date, freq)
            if (
                result is None
                or not result.available
                or result.data is None
                or getattr(result.data, "empty", False)
            ):
                self._minute_cycle["gm_unavailable"] += 1
                result = self._fetch_pytdx_minute_bars(code, trade_date, freq)
            else:
                self._minute_cycle["consumed"] += 1
        else:
            if job is not None:
                job.cancel()
                self._minute_cycle["expired"] += 1
            result = self._fetch_minute_bars(code, trade_date, freq)
        if (
            result.available
            and result.data is not None
            and not getattr(result.data, "empty", False)
            and _minute_bars_bucket() == bucket
        ):
            self._put_minute_bars_cache(key, bucket, result.data)
        return result

    def _fetch_minute_bars(
        self, code: str, trade_date: str, freq: str
    ) -> ProviderResult:
        # GM 前置：优先通过掘金 bridge 获取分钟线
        try:
            gm = _get_gm_provider()
            gm_result = gm.get_minute_bars(code, trade_date, freq=freq)
            if gm_result.available:
                return gm_result
        except Exception:
            pass
        return self._fetch_pytdx_minute_bars(code, trade_date, freq)

    def _fetch_pytdx_minute_bars(
        self, code: str, trade_date: str, freq: str
    ) -> ProviderResult:
        if self._can_attempt_pytdx():
            pytdx_result = self._pytdx.get_minute_bars(code, trade_date, freq=freq)
            if pytdx_result.available:
                self._record_pytdx_success()
                return pytdx_result
            self._record_pytdx_failure()
        # 盘中分钟线为可选 lane；BaoStock 的 socket 无超时，断连时可阻塞整轮 tick。
        # daily/warmup 路径直接调用 BaostockProvider.get_minute_bars，不受影响。
        return ProviderResult(
            status=ProviderStatus.MISSING_DATA,
            query_info={
                "provider": "realtime_market",
                "symbol": code,
                "trade_date": trade_date,
                "freq": freq,
            },
            degrade_reason="intraday skip baostock minute bars fallback",
        )

    def _take_minute_bars_cache(
        self, key: tuple[str, str, str], bucket: int
    ) -> Any | None:
        """命中则返回帧副本（避免调用方改写缓存帧）；未命中返回 None。"""
        return self._minute_bars_store.take(key, bucket, self._minute_bars_provider_id)

    def _put_minute_bars_cache(
        self, key: tuple[str, str, str], bucket: int, data: Any
    ) -> None:
        self._minute_bars_store.put(key, bucket, data, self._minute_bars_provider_id)

    def minute_bars_cache_stats(self) -> dict[str, Any]:
        """缓存运行态回显：供盘中 manifest / 巡检判断缓存是否真的生效。"""
        return {**self._minute_bars_store.stats(), "prefetch": dict(self._minute_cycle)}
