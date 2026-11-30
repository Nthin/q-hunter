"""市场数据缓存（纯 Redis）。

日线数据使用 Redis Hash 缓存（parquet bytes）。
静态数据使用 Redis String 缓存（JSON）。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import pandas as pd

from app.core.config import settings
from app.services.data.redis_cache import MarketDataRedisCache

logger = logging.getLogger("data.cache")


class MarketDataCache:
    """市场数据缓存（纯 Redis）。

    对外保持历史接口不变，所有 IO 均走 Redis。
    """

    def __init__(self) -> None:
        self._redis = MarketDataRedisCache(
            host=settings.redis_host,
            port=settings.redis_port,
            db=settings.redis_db,
            password=settings.redis_password,
            ttl_daily_bars=settings.redis_ttl_daily_bars,
            ttl_static=settings.redis_ttl_static,
        )

    # ------------------------------------------------------------------
    # 日线数据缓存
    # ------------------------------------------------------------------

    def get_daily_bars_partial(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        adjust: str = "hfq",
    ) -> pd.DataFrame | None:
        """读取请求区间内已缓存的日线数据，允许不完整命中。"""
        return self._redis.get_daily_bars_partial(symbol, start_date, end_date, adjust)

    def get_daily_bars_partial_with_token(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        adjust: str = "hfq",
    ) -> tuple[pd.DataFrame | None, str | None]:
        """原子读取请求区间内的共享日线数据及其同一时刻版本令牌。"""
        return self._redis.get_daily_bars_partial_with_token(
            symbol, start_date, end_date, adjust
        )

    def get_daily_bars_token(
        self,
        symbol: str,
        adjust: str = "hfq",
    ) -> str | None:
        """返回指定标的与复权模式日线共享缓存版本令牌。"""
        return self._redis.get_daily_bars_token(symbol, adjust)

    def get_daily_bars_tokens_batch(
        self,
        symbols: list[str],
        adjust: str = "hfq",
    ) -> dict[str, str | None]:
        """批量获取多个标的日线共享缓存版本令牌。"""
        return self._redis.get_daily_bars_tokens_batch(symbols, adjust)

    def get_intraday_pool_tokens(
        self,
        symbols: list[str],
        adjust: str = "hfq",
        exchange: str = "SSE",
    ) -> tuple[str | None, str | None, dict[str, str | None]]:
        """单次批量管道获取交易日历与整池标的日线共享缓存版本令牌。"""
        return self._redis.get_intraday_pool_tokens(symbols, adjust, exchange)

    def consume_last_daily_put(
        self,
        symbol: str,
        adjust: str = "hfq",
    ) -> tuple[pd.DataFrame, str] | None:
        """取回当前线程最近一次 put_daily_bars 原子提交的合并帧与版本令牌。"""
        return self._redis.consume_last_daily_put(symbol, adjust)

    def consume_last_daily_put_calendar_conflict(
        self,
        symbol: str,
        adjust: str = "hfq",
    ) -> bool:
        """取回当前线程最近一次 put_daily_bars 是否因共享日历版本变更中止提交。"""
        return self._redis.consume_last_daily_put_calendar_conflict(symbol, adjust)

    def get_daily_bars(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        adjust: str = "hfq",
    ) -> pd.DataFrame | None:
        """读取日线数据，仅当缓存完整覆盖请求区间时返回。"""
        return self._redis.get_daily_bars(symbol, start_date, end_date, adjust)

    def get_daily_bars_cached_range(
        self,
        symbol: str,
        adjust: str = "hfq",
    ) -> tuple[str, str] | None:
        """返回已缓存的日期范围 (min_date, max_date)，无缓存返回 None。"""
        return self._redis.get_daily_bars_cached_range(symbol, adjust)

    def put_daily_bars(
        self,
        symbol: str,
        adjust: str,
        df: pd.DataFrame,
        *,
        expected_cal_tokens: tuple[str | None, str | None] | None = None,
        calendar_exchange: str = "SSE",
        preserve_existing_dates: bool = False,
    ) -> None:
        """将日线数据写入缓存。已有缓存则合并；传入日历版本令牌时条件提交。"""
        if df is None or df.empty:
            return
        self._redis.put_daily_bars(
            symbol,
            adjust,
            df,
            expected_cal_tokens=expected_cal_tokens,
            calendar_exchange=calendar_exchange,
            preserve_existing_dates=preserve_existing_dates,
        )

    # ------------------------------------------------------------------
    # 静态数据缓存
    # ------------------------------------------------------------------

    def get_static(self, key: str, ttl_seconds: int) -> Any | None:
        """读取静态数据缓存，超过 TTL 返回 None。"""
        return self._redis.get_static(key, ttl_seconds)

    def get_static_with_token(
        self, key: str, ttl_seconds: int
    ) -> tuple[Any | None, str | None]:
        """原子读取静态数据缓存及其同一时刻发布版本令牌。"""
        return self._redis.get_static_with_token(key, ttl_seconds)

    def get_static_token(self, key: str) -> str | None:
        """返回静态缓存轻量发布版本令牌。"""
        return self._redis.get_static_token(key)

    def consume_last_static_merge_token(self, key: str) -> str | None:
        """取回当前线程最近一次 merge_static 原子提交对应的真实版本令牌。"""
        return self._redis.consume_last_static_merge_token(key)

    def put_static(self, key: str, data: Any, ttl_seconds: int | None = None) -> None:
        """写入静态数据缓存；ttl_seconds 为空时使用全局默认 TTL。"""
        self._redis.put_static(key, data, ttl_seconds)

    def merge_static(
        self,
        key: str,
        ttl_seconds: int,
        merge_fn: Callable[[Any | None], tuple[Any, bool]],
        write_ttl_seconds: int | None = None,
    ) -> tuple[Any, bool]:
        """原子合并静态数据缓存并更新发布版本号。"""
        return self._redis.merge_static(
            key, ttl_seconds, merge_fn, write_ttl_seconds=write_ttl_seconds
        )

    def get_verified_prev_trade_dates_token(self, exchange: str = "SSE") -> str | None:
        """返回按交易所共享的 GM 已证前一交易日映射轻量版本令牌。"""
        return self._redis.get_verified_prev_trade_dates_token(exchange)

    def get_verified_gm_calendar_state_with_token(
        self,
        exchange: str = "SSE",
        ttl_seconds: int = 7 * 24 * 60 * 60,
    ) -> tuple[dict[str, str], list[str], str | None]:
        """原子读取按交易所共享的 GM 已证相邻映射、已证开市日期及对应版本令牌。"""
        return self._redis.get_verified_gm_calendar_state_with_token(
            exchange, ttl_seconds=ttl_seconds
        )

    def get_verified_prev_trade_dates_with_token(
        self,
        exchange: str = "SSE",
        ttl_seconds: int = 7 * 24 * 60 * 60,
    ) -> tuple[dict[str, str], str | None]:
        """原子读取按交易所共享的 GM 已证前一交易日映射及对应版本令牌。"""
        return self._redis.get_verified_prev_trade_dates_with_token(
            exchange, ttl_seconds=ttl_seconds
        )

    def allocate_verified_prev_obs_seq(self, exchange: str = "SSE") -> int | None:
        """在发起 GM 日历慢请求前分配跨进程单调递增的观察序号。"""
        return self._redis.allocate_verified_prev_obs_seq(exchange)

    def consume_last_verified_prev_stale_rejected(
        self, exchange: str = "SSE"
    ) -> bool:
        """取回当前线程最近一次 merge_verified_prev_trade_dates 是否因旧回包冲突被驳回。"""
        return self._redis.consume_last_verified_prev_stale_rejected(exchange)

    def consume_last_verified_prev_merge_token(
        self, exchange: str = "SSE"
    ) -> str | None:
        """取回当前线程最近一次 merge_verified_prev_trade_dates 原子提交对应的真实业务版本令牌。"""
        return self._redis.consume_last_verified_prev_merge_token(exchange)

    def merge_verified_prev_trade_dates(
        self,
        exchange: str,
        prev_by_target: dict[str, str],
        *,
        covered_dates: list[str] | None = None,
        obs_seq: int | None = None,
        ttl_seconds: int = 7 * 24 * 60 * 60,
        max_entries: int = 512,
    ) -> tuple[dict[str, str], bool]:
        """原子合并按交易所共享的 GM 已证前一交易日映射（按观察序号防旧回包倒写，内容不变不递增业务版本）。"""
        return self._redis.merge_verified_prev_trade_dates(
            exchange,
            prev_by_target,
            covered_dates=covered_dates,
            obs_seq=obs_seq,
            ttl_seconds=ttl_seconds,
            max_entries=max_entries,
        )

    # ------------------------------------------------------------------
    # 缓存管理
    # ------------------------------------------------------------------

    def clear_all(self) -> None:
        """清除所有缓存。"""
        self._redis.clear_all()

    def get_cache_stats(self) -> dict[str, Any]:
        """返回缓存统计信息。"""
        return self._redis.get_cache_stats()


# ---------------------------------------------------------------------------
# 全局单例（get_disk_cache 保留为向后兼容别名）
# ---------------------------------------------------------------------------

_cache: MarketDataCache | None = None


def get_market_cache() -> MarketDataCache:
    """获取全局市场缓存单例。"""
    global _cache
    if _cache is None:
        _cache = MarketDataCache()
    return _cache


# deprecated alias
get_disk_cache = get_market_cache
