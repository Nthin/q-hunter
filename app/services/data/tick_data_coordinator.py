"""Tick 数据协调器：周期/日预算 + generation 轮转 + 请求级超时。

设计约束（2026-08-02 评审 P1/P2；2026-08-03 覆盖校准）：
- 同步请求级 timeout + tick 专属 client/失败域；无 ThreadPool 假硬超时；
- 日预算按约 240 分钟周期（12×240=2880）；稳态覆盖约等于
  ``max_fetches_per_cycle × (cache_ttl_seconds / interval_seconds)``，
  默认 12×15≈180 只运行池标的/15 分钟，覆盖现网 150–250 量级运行池；
- **generation 轮转（按已尝试推进）**：
  - 每个 pass 内每个标的最多远程尝试 1 次（成功/失败都算尝试）；
  - 失败由负缓存控重试频率，不得因持续失败卡住 pass；
  - 注册集按本周期实际见过的候选维护，离开运行池的标的不再阻塞 pass；
- 协调器持有长期 ``ITickProvider``；
- 正缓存命中重检 15 分钟滞后；失败写负缓存。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

logger = logging.getLogger("data.tick_coordinator")

_CST = ZoneInfo("Asia/Shanghai")

_A_SHARE_MINUTE_CYCLES = 240
# 运行池 150–250、正缓存 900s、周期 60s 时，12 次/周期可在约 15 分钟内轮转约 180 只。
DEFAULT_MAX_FETCHES_PER_CYCLE = 12
DEFAULT_MAX_FETCHES_PER_DAY = DEFAULT_MAX_FETCHES_PER_CYCLE * _A_SHARE_MINUTE_CYCLES
DEFAULT_CACHE_TTL_SECONDS = 900.0
DEFAULT_NEGATIVE_CACHE_TTL_SECONDS = 180.0
DEFAULT_FETCH_TIMEOUT_SECONDS = 4.0
DEFAULT_TICK_COUNT = 40
_MAX_INTRADAY_TICK_LAG_SECONDS = 15 * 60


@dataclass
class _CacheEntry:
    data: Any
    fetched_at: float
    query_info: dict[str, Any] = field(default_factory=dict)
    is_negative: bool = False


@dataclass
class TickFetchOutcome:
    data: Any = None
    source: str = "miss"
    timed_out: bool = False
    reason: str | None = None
    query_info: dict[str, Any] = field(default_factory=dict)


class TickDataCoordinator:
    """进程级 tick 拉取协调（线程安全）。"""

    def __init__(
        self,
        *,
        max_fetches_per_cycle: int = DEFAULT_MAX_FETCHES_PER_CYCLE,
        max_fetches_per_day: int = DEFAULT_MAX_FETCHES_PER_DAY,
        cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        negative_cache_ttl_seconds: float = DEFAULT_NEGATIVE_CACHE_TTL_SECONDS,
        fetch_timeout_seconds: float = DEFAULT_FETCH_TIMEOUT_SECONDS,
        tick_count: int = DEFAULT_TICK_COUNT,
        itick_provider: Any | None = None,
    ) -> None:
        self.max_fetches_per_cycle = max(0, int(max_fetches_per_cycle))
        self.max_fetches_per_day = max(0, int(max_fetches_per_day))
        self.cache_ttl_seconds = float(cache_ttl_seconds)
        self.negative_cache_ttl_seconds = float(negative_cache_ttl_seconds)
        self.fetch_timeout_seconds = float(fetch_timeout_seconds)
        self.fetch_hard_timeout_seconds = self.fetch_timeout_seconds
        self.tick_count = max(1, int(tick_count))
        self._lock = threading.RLock()
        self._cache: dict[tuple[str, str], _CacheEntry] = {}
        self._cycle_id: str | None = None
        self._cycle_seq: int = 0
        self._cycle_fetch_count: int = 0
        self._cycle_timeouts: int = 0
        self._cycle_rr_deferred: int = 0
        self._day_key: str | None = None
        self._day_fetch_count: int = 0
        self._on_timeout: Callable[[], None] | None = None
        # generation：按「已尝试」而非「已成功」推进
        self._registered: set[str] = set()
        self._seen_this_cycle: set[str] = set()
        self._attempt_gen: dict[str, int] = {}
        self._pass_id: int = 0
        # P2：长期复用 ITickProvider
        self._itick_provider: Any | None = itick_provider

    def begin_cycle(
        self,
        cycle_id: str,
        *,
        on_timeout: Callable[[], None] | None = None,
    ) -> None:
        with self._lock:
            self._cycle_id = str(cycle_id)
            self._cycle_seq += 1
            self._cycle_fetch_count = 0
            self._cycle_timeouts = 0
            self._cycle_rr_deferred = 0
            self._seen_this_cycle.clear()
            self._on_timeout = on_timeout
            self._roll_day_if_needed_unlocked()
            self._evict_expired_unlocked()

    def end_cycle(self) -> dict[str, Any]:
        with self._lock:
            # 先按本周期实际候选裁剪注册集，再判定是否推进 pass
            self._prune_unseen_registered_unlocked()
            self._maybe_advance_pass_unlocked()
            stats = {
                "cycle_id": self._cycle_id,
                "remote_fetches": self._cycle_fetch_count,
                "timeouts": self._cycle_timeouts,
                "rr_deferred": self._cycle_rr_deferred,
                "rr_pass_id": self._pass_id,
                "rr_registered": len(self._registered),
                "rr_seen_this_cycle": len(self._seen_this_cycle),
                "rr_attempted_this_pass": sum(
                    1
                    for s in self._registered
                    if int(self._attempt_gen.get(s, -1)) >= self._pass_id
                ),
                "cache_size": len(self._cache),
                "max_fetches_per_cycle": self.max_fetches_per_cycle,
                "day_key": self._day_key,
                "day_remote_fetches": self._day_fetch_count,
                "max_fetches_per_day": self.max_fetches_per_day,
                "cache_ttl_seconds": self.cache_ttl_seconds,
                "fetch_timeout_seconds": self.fetch_timeout_seconds,
                "fetch_hard_timeout_seconds": self.fetch_timeout_seconds,
            }
            self._on_timeout = None
            return stats

    def get(
        self,
        symbol: str,
        trade_date: str,
        *,
        allow_fetch: bool = True,
    ) -> TickFetchOutcome:
        key = (str(trade_date), str(symbol))
        now = time.monotonic()
        with self._lock:
            self._roll_day_if_needed_unlocked()
            self._touch_unlocked(str(symbol))
            cached = self._cache.get(key)
            if cached is not None:
                ttl = (
                    self.negative_cache_ttl_seconds
                    if cached.is_negative
                    else self.cache_ttl_seconds
                )
                if (now - cached.fetched_at) < ttl:
                    if cached.is_negative:
                        # 负缓存：本 pass 视为已尝试，避免坏标的卡住推进
                        self._mark_attempted_unlocked(str(symbol))
                        return TickFetchOutcome(
                            data=None,
                            source="negative_cache",
                            reason="负缓存命中（近期失败/超时/不可用）",
                            query_info={
                                **cached.query_info,
                                "cache_age_s": now - cached.fetched_at,
                            },
                        )
                    lag_reason = self._intraday_lag_reject_reason(
                        cached.query_info, trade_date
                    )
                    if lag_reason is not None:
                        self._cache.pop(key, None)
                    else:
                        # 正缓存命中：本 pass 不需要远程，记为已尝试（满足推进条件）
                        self._mark_attempted_unlocked(str(symbol))
                        return TickFetchOutcome(
                            data=cached.data,
                            source="cache",
                            query_info={
                                **cached.query_info,
                                "cache_age_s": now - cached.fetched_at,
                            },
                        )

            if not allow_fetch:
                return TickFetchOutcome(
                    data=None,
                    source="disabled",
                    reason="allow_fetch=False",
                )

            if self._cycle_fetch_count >= self.max_fetches_per_cycle:
                return TickFetchOutcome(
                    data=None,
                    source="budget_exhausted",
                    reason=(
                        f"tick 周期预算耗尽 fetches={self._cycle_fetch_count}"
                        f"/{self.max_fetches_per_cycle}"
                    ),
                    query_info={"cycle_id": self._cycle_id},
                )
            if self._day_fetch_count >= self.max_fetches_per_day:
                return TickFetchOutcome(
                    data=None,
                    source="day_budget_exhausted",
                    reason=(
                        f"tick 日预算耗尽 fetches={self._day_fetch_count}"
                        f"/{self.max_fetches_per_day}"
                    ),
                    query_info={"day_key": self._day_key},
                )

            # 本 pass 已尝试过 → 让路（成功或失败都算）
            if not self._rr_admit_unlocked(str(symbol)):
                self._cycle_rr_deferred += 1
                return TickFetchOutcome(
                    data=None,
                    source="rr_deferred",
                    reason=(
                        "tick generation 轮转：本 pass 已尝试过该标的，"
                        f"pass_id={self._pass_id}"
                    ),
                    query_info={
                        "cycle_id": self._cycle_id,
                        "rr_pass_id": self._pass_id,
                        "rr_attempt_gen": int(self._attempt_gen.get(str(symbol), -1)),
                    },
                )

            self._cycle_fetch_count += 1
            self._day_fetch_count += 1
            # 占用远程额度即记尝试（成功/失败路径都会落到此之后的结果处理）
            self._mark_attempted_unlocked(str(symbol))

        try:
            result = self._do_fetch(symbol, trade_date)
        except Exception as exc:  # noqa: BLE001
            timed_out = self._is_timeout_text(str(exc)) or self._is_timeout_exc(exc)
            if timed_out:
                self._mark_timeout()
            logger.warning(
                "tick_coordinator fetch 异常 | symbol=%s trade_date=%s err=%s",
                symbol,
                trade_date,
                exc,
            )
            info = {"exception": type(exc).__name__}
            self._store_negative(key, info, reason=str(exc)[:200])
            return TickFetchOutcome(
                data=None,
                source="error",
                timed_out=timed_out,
                reason=f"{type(exc).__name__}: {exc}"[:300],
                query_info=info,
            )

        info = dict(result.query_info or {})
        reason = result.degrade_reason or result.error_message or ""
        timed_out = self._result_indicates_timeout(result)
        if timed_out:
            self._mark_timeout()

        if not result.available or result.data is None:
            self._store_negative(key, info, reason=reason or "tick 不可用")
            return TickFetchOutcome(
                data=None,
                source="stale_rejected"
                if info.get("freshness") in {"stale", "date_mismatch", "intraday_lag"}
                or "过期" in reason
                or "stale" in reason.lower()
                or "滞后" in reason
                else "error",
                timed_out=timed_out,
                reason=reason or "tick 不可用",
                query_info=info,
            )

        lag_reason = self._intraday_lag_reject_reason(info, trade_date)
        if lag_reason is None:
            lag_reason = self._intraday_lag_from_data(result.data, trade_date, info)
        if lag_reason is not None:
            self._store_negative(
                key, {**info, "freshness": "intraday_lag"}, reason=lag_reason
            )
            return TickFetchOutcome(
                data=None,
                source="stale_rejected",
                reason=lag_reason,
                query_info={**info, "freshness": "intraday_lag"},
            )

        with self._lock:
            self._cache[key] = _CacheEntry(
                data=result.data,
                fetched_at=time.monotonic(),
                query_info=info,
                is_negative=False,
            )
            if len(self._cache) > 512:
                self._evict_expired_unlocked(force_oldest=64)

        return TickFetchOutcome(
            data=result.data,
            source="fresh",
            timed_out=False,
            query_info=info,
        )

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
            self._cycle_fetch_count = 0
            self._cycle_timeouts = 0
            self._day_fetch_count = 0
            self._registered.clear()
            self._seen_this_cycle.clear()
            self._attempt_gen.clear()
            self._pass_id = 0
            self._cycle_seq = 0

    # ------------------------------------------------------------------

    def _touch_unlocked(self, symbol: str) -> None:
        self._registered.add(symbol)
        self._seen_this_cycle.add(symbol)

    def _mark_attempted_unlocked(self, symbol: str) -> None:
        self._attempt_gen[symbol] = self._pass_id

    def _rr_admit_unlocked(self, symbol: str) -> bool:
        """本 pass 未尝试过 → 可占远程额度。"""
        return int(self._attempt_gen.get(symbol, -1)) < self._pass_id

    def _prune_unseen_registered_unlocked(self) -> None:
        """剔除本周期未再出现的标的（已离开运行池/候选裁剪）。"""
        if not self._registered:
            return
        # 本周期完全没有 get 调用时不裁剪，避免空 tick 误清
        if not self._seen_this_cycle:
            return
        stale = self._registered - self._seen_this_cycle
        if not stale:
            return
        self._registered -= stale
        for s in stale:
            self._attempt_gen.pop(s, None)

    def _unattempted_count_unlocked(self) -> int:
        n = 0
        for s in self._registered:
            if int(self._attempt_gen.get(s, -1)) < self._pass_id:
                n += 1
        return n

    def _maybe_advance_pass_unlocked(self) -> None:
        """仅 end_cycle：本周期活跃注册集在本 pass 均已尝试后进入下一 pass。"""
        if not self._registered:
            return
        if self._unattempted_count_unlocked() == 0:
            self._pass_id += 1

    def _get_itick_provider(self) -> Any:
        if self._itick_provider is None:
            from app.services.data.itick_provider import ITickProvider

            self._itick_provider = ITickProvider()
        return self._itick_provider

    def _do_fetch(self, symbol: str, trade_date: str) -> Any:
        provider = self._get_itick_provider()
        return provider.get_tick_data(
            symbol,
            trade_date,
            count=int(self.tick_count),
            max_retries=0,
            request_timeout_seconds=float(self.fetch_timeout_seconds),
        )

    def _store_negative(
        self, key: tuple[str, str], info: dict[str, Any], *, reason: str
    ) -> None:
        with self._lock:
            self._cache[key] = _CacheEntry(
                data=None,
                fetched_at=time.monotonic(),
                query_info={**info, "negative_reason": reason[:300]},
                is_negative=True,
            )

    def _mark_timeout(self) -> None:
        with self._lock:
            self._cycle_timeouts += 1
            cb = self._on_timeout
        if cb is not None:
            try:
                cb()
            except Exception:  # noqa: BLE001
                logger.debug("tick timeout callback 失败", exc_info=True)

    def _roll_day_if_needed_unlocked(self) -> None:
        today = datetime.now(_CST).date().isoformat()
        if self._day_key != today:
            self._day_key = today
            self._day_fetch_count = 0
            self._registered.clear()
            self._seen_this_cycle.clear()
            self._attempt_gen.clear()
            self._pass_id = 0
            self._cycle_seq = 0

    @classmethod
    def _result_indicates_timeout(cls, result: Any) -> bool:
        texts = [
            str(getattr(result, "degrade_reason", None) or ""),
            str(getattr(result, "error_message", None) or ""),
        ]
        info = getattr(result, "query_info", None) or {}
        if isinstance(info, dict):
            texts.append(str(info.get("upstream_error") or ""))
            texts.append(str(info.get("last_upstream_error") or ""))
        return cls._is_timeout_text(" ".join(texts))

    @staticmethod
    def _is_timeout_text(text: str) -> bool:
        t = (text or "").lower()
        return (
            "timeout" in t
            or "timed out" in t
            or "超时" in (text or "")
            or "read timed out" in t
        )

    @staticmethod
    def _is_timeout_exc(exc: BaseException) -> bool:
        if isinstance(exc, TimeoutError):
            return True
        return "timeout" in type(exc).__name__.lower()

    @classmethod
    def _intraday_lag_reject_reason(
        cls, query_info: dict[str, Any], trade_date: str
    ) -> str | None:
        expected = cls._parse_day(trade_date)
        now = datetime.now(_CST)
        if expected is None or expected != now.date():
            return None
        ts_raw = query_info.get("latest_tick_ts")
        if not ts_raw:
            return None
        try:
            if isinstance(ts_raw, datetime):
                latest = ts_raw
            else:
                latest = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
            if latest.tzinfo is None:
                latest = latest.replace(tzinfo=_CST)
            else:
                latest = latest.astimezone(_CST)
        except (TypeError, ValueError):
            return "缓存 tick 缺少可解析 latest_tick_ts"
        lag = (now - latest).total_seconds()
        if lag > float(_MAX_INTRADAY_TICK_LAG_SECONDS):
            return (
                f"缓存 tick 盘中滞后超限 lag_s={lag:.0f} "
                f"max={_MAX_INTRADAY_TICK_LAG_SECONDS} asof={latest.isoformat()}"
            )
        return None

    @classmethod
    def _intraday_lag_from_data(
        cls, data: Any, trade_date: str, info: dict[str, Any]
    ) -> str | None:
        expected = cls._parse_day(trade_date)
        now = datetime.now(_CST)
        if expected is None or expected != now.date():
            return None
        latest = cls._latest_ts_from_data(data)
        if latest is None:
            return None
        if latest.tzinfo is None:
            latest = latest.replace(tzinfo=_CST)
        else:
            latest = latest.astimezone(_CST)
        info["latest_tick_ts"] = latest.isoformat()
        lag = (now - latest).total_seconds()
        info["intraday_lag_seconds"] = lag
        if lag > float(_MAX_INTRADAY_TICK_LAG_SECONDS):
            return (
                f"tick 盘中滞后超限 lag_s={lag:.0f} "
                f"max={_MAX_INTRADAY_TICK_LAG_SECONDS} asof={latest.isoformat()}"
            )
        return None

    @staticmethod
    def _latest_ts_from_data(data: Any) -> datetime | None:
        try:
            import pandas as pd

            if isinstance(data, pd.DataFrame):
                if data.empty:
                    return None
                rows = [dict(r) for r in data.to_dict(orient="records")]
            elif isinstance(data, list):
                rows = [r for r in data if isinstance(r, dict)]
            else:
                return None
        except Exception:  # noqa: BLE001
            return None
        latest: datetime | None = None
        for row in rows:
            for key in ("time", "datetime", "ts", "date"):
                if key not in row or row[key] is None:
                    continue
                try:
                    from app.services.data.itick_provider import ITickProvider

                    dt = ITickProvider._parse_tick_datetime(row[key])
                except Exception:  # noqa: BLE001
                    dt = None
                if dt is None:
                    continue
                if latest is None or dt > latest:
                    latest = dt
        return latest

    @staticmethod
    def _parse_day(trade_date: str) -> date | None:
        raw = str(trade_date or "").strip().replace("-", "")[:8]
        if len(raw) != 8 or not raw.isdigit():
            return None
        try:
            return date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
        except ValueError:
            return None

    def _evict_expired_unlocked(self, *, force_oldest: int = 0) -> None:
        now = time.monotonic()
        expired = []
        for k, v in self._cache.items():
            ttl = (
                self.negative_cache_ttl_seconds
                if v.is_negative
                else self.cache_ttl_seconds
            )
            if (now - v.fetched_at) >= ttl:
                expired.append(k)
        for k in expired:
            self._cache.pop(k, None)
        if force_oldest > 0 and self._cache:
            ordered = sorted(self._cache.items(), key=lambda kv: kv[1].fetched_at)
            for k, _ in ordered[:force_oldest]:
                self._cache.pop(k, None)


_coordinator: TickDataCoordinator | None = None
_coord_lock = threading.Lock()


def get_tick_data_coordinator() -> TickDataCoordinator:
    global _coordinator
    if _coordinator is None:
        with _coord_lock:
            if _coordinator is None:
                _coordinator = TickDataCoordinator()
    return _coordinator
