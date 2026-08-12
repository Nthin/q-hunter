"""市场数据缓存（纯 Redis）。

日线数据使用 Redis Hash 缓存（parquet bytes）。
静态数据使用 Redis String 缓存（JSON）。
"""

from __future__ import annotations

import logging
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
    ) -> None:
        """将日线数据写入缓存。已有缓存则合并。"""
        if df is None or df.empty:
            return
        self._redis.put_daily_bars(symbol, adjust, df)

    # ------------------------------------------------------------------
    # 静态数据缓存
    # ------------------------------------------------------------------

    def get_static(self, key: str, ttl_seconds: int) -> Any | None:
        """读取静态数据缓存，超过 TTL 返回 None。"""
        return self._redis.get_static(key, ttl_seconds)

    def put_static(self, key: str, data: Any, ttl_seconds: int | None = None) -> None:
        """写入静态数据缓存；ttl_seconds 为空时使用全局默认 TTL。"""
        self._redis.put_static(key, data, ttl_seconds)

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
