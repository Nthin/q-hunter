"""市场数据缓存（Redis 优先，磁盘降级）。

日线数据优先使用 Redis Hash 缓存，磁盘 Parquet 作为降级方案。
静态数据优先使用 Redis String 缓存，磁盘 JSON 作为降级方案。
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import pandas as pd

from app.core.config import PROJECT_ROOT, settings
from app.services.data.redis_cache import MarketDataRedisCache

logger = logging.getLogger("data.cache")

_DEFAULT_CACHE_DIR = PROJECT_ROOT / "data" / "cache"


class MarketDataDiskCache:
    """市场数据缓存。

    对外保持历史接口不变：
    - Redis 可用时优先读写 Redis
    - Redis 不可用时自动降级磁盘缓存
    """

    def __init__(self, cache_dir: Path | None = None) -> None:
        self._cache_dir = cache_dir or _DEFAULT_CACHE_DIR
        self._daily_bars_dir = self._cache_dir / "daily_bars"
        self._static_dir = self._cache_dir / "static"
        self._daily_bars_dir.mkdir(parents=True, exist_ok=True)
        self._static_dir.mkdir(parents=True, exist_ok=True)
        self._redis_cache = MarketDataRedisCache(
            host=settings.redis_host,
            port=settings.redis_port,
            db=settings.redis_db,
            password=settings.redis_password,
            ttl_daily_bars=settings.redis_ttl_daily_bars,
            ttl_static=settings.redis_ttl_static,
        )

    # ------------------------------------------------------------------
    # 日线数据缓存（Parquet）
    # ------------------------------------------------------------------

    def _daily_bars_path(self, symbol: str, adjust: str) -> Path:
        """日线缓存文件路径：data/cache/daily_bars/{symbol}_{adjust}.parquet"""
        safe_symbol = symbol.replace("/", "_").replace(".", "_")
        return self._daily_bars_dir / f"{safe_symbol}_{adjust}.parquet"

    @staticmethod
    def _prepare_daily_bars_df(df: pd.DataFrame) -> pd.DataFrame:
        prepared = df.copy()
        if prepared.empty:
            return prepared
        if "date" in prepared.columns:
            date_keys = prepared["date"].astype(str).str.slice(0, 10)
            if "__bt_date_key" in prepared.columns:
                bt_keys = prepared["__bt_date_key"].astype("string").fillna("")
                missing_mask = bt_keys.str.strip().eq("")
                prepared["__bt_date_key"] = bt_keys
                if missing_mask.any():
                    prepared.loc[missing_mask, "__bt_date_key"] = date_keys.loc[missing_mask]
            else:
                prepared["__bt_date_key"] = date_keys
        if "__bt_date_key" in prepared.columns:
            prepared["__bt_date_key"] = prepared["__bt_date_key"].astype(str).str.slice(0, 10)
            prepared = prepared[prepared["__bt_date_key"] != ""].reset_index(drop=True)
        return prepared

    def get_daily_bars_partial(
            self,
            symbol: str,
            start_date: str,
            end_date: str,
            adjust: str = "hfq",
    ) -> pd.DataFrame | None:
        """读取请求区间内已缓存的日线数据，允许不完整命中。"""
        path = self._daily_bars_path(symbol, adjust)
        redis_df = self._redis_cache.get_daily_bars_partial(symbol, start_date, end_date, adjust)
        disk_df: pd.DataFrame | None = None
        if path.exists():
            try:
                df = self._prepare_daily_bars_df(pd.read_parquet(path))
                if not df.empty and "__bt_date_key" in df.columns:
                    sd = start_date[:10]
                    ed = end_date[:10]
                    mask = (df["__bt_date_key"] >= sd) & (df["__bt_date_key"] <= ed)
                    disk_df = df[mask].reset_index(drop=True)
                    if disk_df.empty:
                        disk_df = None
            except Exception:
                logger.debug("日线缓存部分读取失败 | symbol=%s adjust=%s", symbol, adjust, exc_info=True)

        if redis_df is not None and not redis_df.empty:
            if disk_df is None or len(redis_df.index) >= len(disk_df.index):
                return redis_df
        if disk_df is None:
            return None
        try:
            self._redis_cache.put_daily_bars(symbol, adjust, disk_df)
        except Exception:
            logger.debug("日线缓存部分回填 Redis 失败 | symbol=%s adjust=%s", symbol, adjust, exc_info=True)
        return disk_df

    def get_daily_bars(
            self,
            symbol: str,
            start_date: str,
            end_date: str,
            adjust: str = "hfq",
    ) -> pd.DataFrame | None:
        """从磁盘缓存读取日线数据。

        返回覆盖 [start_date, end_date] 范围的 DataFrame，
        如果缓存不存在或范围不足则返回 None。
        """
        result = self.get_daily_bars_partial(symbol, start_date, end_date, adjust)
        if result is None or result.empty:
            return None
        sd = start_date[:10]
        ed = end_date[:10]
        cached_min = result["__bt_date_key"].min()
        cached_max = result["__bt_date_key"].max()
        if cached_min <= sd and cached_max >= ed:
            return result
        return None

    def get_daily_bars_cached_range(
            self,
            symbol: str,
            adjust: str = "hfq",
    ) -> tuple[str, str] | None:
        """返回已缓存的日期范围 (min_date, max_date)，无缓存返回 None。"""
        redis_range = self._redis_cache.get_daily_bars_cached_range(symbol, adjust)
        if redis_range is not None:
            return redis_range

        path = self._daily_bars_path(symbol, adjust)
        if not path.exists():
            return None
        try:
            df = self._prepare_daily_bars_df(pd.read_parquet(path, columns=["__bt_date_key"]))
            if df.empty:
                return None
            return (str(df["__bt_date_key"].min()), str(df["__bt_date_key"].max()))
        except Exception:
            return None

    def put_daily_bars(
            self,
            symbol: str,
            adjust: str,
            df: pd.DataFrame,
    ) -> None:
        """将日线数据写入磁盘缓存。

        如果已有缓存则合并（按日期去重，保留最新数据）。
        """
        if df is None or df.empty:
            return

        self._redis_cache.put_daily_bars(symbol, adjust, df)

        path = self._daily_bars_path(symbol, adjust)
        try:
            # 确保有 __bt_date_key 列
            new_df = self._prepare_daily_bars_df(df)
            if "__bt_date_key" not in new_df.columns:
                return

            if path.exists():
                existing = self._prepare_daily_bars_df(pd.read_parquet(path))
                if not existing.empty and "__bt_date_key" in existing.columns:
                    # 合并：新数据覆盖旧数据（按日期去重）
                    combined = pd.concat([existing, new_df], ignore_index=True)
                    combined = combined.drop_duplicates(
                        subset=["__bt_date_key"], keep="last"
                    )
                    combined = combined.sort_values("__bt_date_key").reset_index(drop=True)
                    new_df = combined

            new_df.to_parquet(path, index=False)
        except Exception:
            logger.debug("日线缓存写入失败 | symbol=%s adjust=%s", symbol, adjust, exc_info=True)

    # ------------------------------------------------------------------
    # 静态数据缓存（JSON + TTL）
    # ------------------------------------------------------------------

    def _static_path(self, key: str) -> Path:
        safe_key = key.replace("/", "_").replace(".", "_")
        return self._static_dir / f"{safe_key}.json"

    def get_static(self, key: str, ttl_seconds: int) -> Any | None:
        """读取静态数据缓存，超过 TTL 返回 None。"""
        redis_data = self._redis_cache.get_static(key, ttl_seconds)
        if redis_data is not None:
            return redis_data

        path = self._static_path(key)
        if not path.exists():
            return None
        try:
            mtime = os.path.getmtime(path)
            if time.time() - mtime > ttl_seconds:
                return None
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
                self._redis_cache.put_static(key, data)
                return data
        except Exception:
            logger.debug("静态缓存读取失败 | key=%s", key, exc_info=True)
            return None

    def put_static(self, key: str, data: Any) -> None:
        """写入静态数据缓存。"""
        self._redis_cache.put_static(key, data)

        path = self._static_path(key)
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, default=str)
        except Exception:
            logger.debug("静态缓存写入失败 | key=%s", key, exc_info=True)

    # ------------------------------------------------------------------
    # 缓存管理
    # ------------------------------------------------------------------

    def clear_all(self) -> None:
        """清除所有缓存。"""
        import shutil

        self._redis_cache.clear_all()
        for d in (self._daily_bars_dir, self._static_dir):
            if d.exists():
                shutil.rmtree(d)
                d.mkdir(parents=True, exist_ok=True)

    def get_cache_stats(self) -> dict[str, Any]:
        """返回缓存统计信息。"""
        daily_count = sum(1 for _ in self._daily_bars_dir.glob("*.parquet"))
        static_count = sum(1 for _ in self._static_dir.glob("*.json"))
        total_size = sum(
            f.stat().st_size
            for f in self._cache_dir.rglob("*")
            if f.is_file()
        )
        redis_stats = self._redis_cache.get_cache_stats()
        return {
            "daily_bars_files": daily_count,
            "static_files": static_count,
            "total_size_mb": round(total_size / 1024 / 1024, 2),
            "cache_dir": str(self._cache_dir),
            "redis": redis_stats,
        }


# 全局单例
_disk_cache: MarketDataDiskCache | None = None


def get_disk_cache() -> MarketDataDiskCache:
    """获取全局磁盘缓存单例。"""
    global _disk_cache
    if _disk_cache is None:
        _disk_cache = MarketDataDiskCache()
    return _disk_cache
