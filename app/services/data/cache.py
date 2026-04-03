"""磁盘级市场数据缓存。

使用 Parquet 格式按 symbol 存储日线数据，支持增量更新。
缓存目录默认为 {PROJECT_ROOT}/data/cache/daily_bars/。
静态数据（股票列表、交易日历）使用 JSON 格式存储。
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import pandas as pd

from app.core.config import PROJECT_ROOT

logger = logging.getLogger("data.cache")

_DEFAULT_CACHE_DIR = PROJECT_ROOT / "data" / "cache"


class MarketDataDiskCache:
    """磁盘级市场数据缓存。

    日线数据按 symbol 存储为 Parquet 文件，支持增量更新。
    静态数据（股票列表、交易日历）存储为带 TTL 的 JSON 文件。
    """

    def __init__(self, cache_dir: Path | None = None) -> None:
        self._cache_dir = cache_dir or _DEFAULT_CACHE_DIR
        self._daily_bars_dir = self._cache_dir / "daily_bars"
        self._static_dir = self._cache_dir / "static"
        self._daily_bars_dir.mkdir(parents=True, exist_ok=True)
        self._static_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # 日线数据缓存（Parquet）
    # ------------------------------------------------------------------

    def _daily_bars_path(self, symbol: str, adjust: str) -> Path:
        """日线缓存文件路径：data/cache/daily_bars/{symbol}_{adjust}.parquet"""
        safe_symbol = symbol.replace("/", "_").replace(".", "_")
        return self._daily_bars_dir / f"{safe_symbol}_{adjust}.parquet"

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
        path = self._daily_bars_path(symbol, adjust)
        if not path.exists():
            return None
        try:
            df = pd.read_parquet(path)
            if df.empty or "__bt_date_key" not in df.columns:
                return None
            # 检查缓存是否覆盖请求范围
            cached_min = df["__bt_date_key"].min()
            cached_max = df["__bt_date_key"].max()
            sd = start_date[:10]
            ed = end_date[:10]
            if cached_min <= sd and cached_max >= ed:
                mask = (df["__bt_date_key"] >= sd) & (df["__bt_date_key"] <= ed)
                return df[mask].reset_index(drop=True)
            return None
        except Exception:
            logger.debug("日线缓存读取失败 | symbol=%s adjust=%s", symbol, adjust, exc_info=True)
            return None

    def get_daily_bars_cached_range(
            self,
            symbol: str,
            adjust: str = "hfq",
    ) -> tuple[str, str] | None:
        """返回已缓存的日期范围 (min_date, max_date)，无缓存返回 None。"""
        path = self._daily_bars_path(symbol, adjust)
        if not path.exists():
            return None
        try:
            df = pd.read_parquet(path, columns=["__bt_date_key"])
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
        path = self._daily_bars_path(symbol, adjust)
        try:
            # 确保有 __bt_date_key 列
            new_df = df.copy()
            if "__bt_date_key" not in new_df.columns and "date" in new_df.columns:
                new_df["__bt_date_key"] = new_df["date"].astype(str).str.slice(0, 10)

            if "__bt_date_key" not in new_df.columns:
                return

            if path.exists():
                existing = pd.read_parquet(path)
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
        path = self._static_path(key)
        if not path.exists():
            return None
        try:
            mtime = os.path.getmtime(path)
            if time.time() - mtime > ttl_seconds:
                return None
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            logger.debug("静态缓存读取失败 | key=%s", key, exc_info=True)
            return None

    def put_static(self, key: str, data: Any) -> None:
        """写入静态数据缓存。"""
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
        return {
            "daily_bars_files": daily_count,
            "static_files": static_count,
            "total_size_mb": round(total_size / 1024 / 1024, 2),
            "cache_dir": str(self._cache_dir),
        }


# 全局单例
_disk_cache: MarketDataDiskCache | None = None


def get_disk_cache() -> MarketDataDiskCache:
    """获取全局磁盘缓存单例。"""
    global _disk_cache
    if _disk_cache is None:
        _disk_cache = MarketDataDiskCache()
    return _disk_cache
