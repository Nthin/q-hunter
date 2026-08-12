"""Redis 市场数据缓存客户端。"""
from __future__ import annotations

import io
import importlib
import json
import logging
import time
from typing import Any

import pandas as pd

logger = logging.getLogger("data.redis_cache")

try:
    redis_module = importlib.import_module("redis")
    redis_exceptions = importlib.import_module("redis.exceptions")
    Redis = getattr(redis_module, "Redis")
    RedisError = getattr(redis_exceptions, "RedisError")
except Exception:  # pragma: no cover
    Redis = None  # type: ignore[assignment]

    class RedisError(Exception):
        """redis 不可用时的兜底异常类型。"""


class MarketDataRedisCache:
    """Redis 市场数据缓存。

    - 日线数据：Hash，key=daily:{symbol}:{adjust}
    - 静态数据：String，key=static:{key}
    """

    def __init__(
            self,
            host: str,
            port: int,
            db: int,
            password: str | None,
            ttl_daily_bars: int,
            ttl_static: int,
    ) -> None:
        self._ttl_daily_bars = ttl_daily_bars
        self._ttl_static = ttl_static
        self._client: Any | None = None

        if Redis is None:
            logger.warning("redis-py 未安装，Redis 缓存自动禁用")
            return

        try:
            self._client = Redis(
                host=host,
                port=port,
                db=db,
                password=password,
                decode_responses=False,
                socket_connect_timeout=2,
                socket_timeout=2,
            )
            self._client.ping()
        except Exception:
            self._client = None
            logger.warning(
                "Redis 不可用，自动降级到磁盘缓存 | host=%s port=%s db=%s",
                host,
                port,
                db,
                exc_info=True,
            )

    @property
    def available(self) -> bool:
        return self._client is not None

    def _daily_key(self, symbol: str, adjust: str) -> str:
        return f"daily:{symbol}:{adjust}"

    def _static_key(self, key: str) -> str:
        return f"static:{key}"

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
        if self._client is None:
            return None

        key = self._daily_key(symbol, adjust)
        try:
            raw_data = self._client.hget(key, "data")
            if raw_data is None:
                return None
            df = self._prepare_daily_bars_df(self._df_from_parquet_bytes(raw_data))
            if df.empty or "__bt_date_key" not in df.columns:
                return None
            sd = start_date[:10]
            ed = end_date[:10]
            mask = (df["__bt_date_key"] >= sd) & (df["__bt_date_key"] <= ed)
            result = df[mask].reset_index(drop=True)
            return result if not result.empty else None
        except (RedisError, Exception):
            logger.debug("Redis 日线缓存部分读取失败 | symbol=%s adjust=%s", symbol, adjust, exc_info=True)
            return None

    @staticmethod
    def _df_to_parquet_bytes(df: pd.DataFrame) -> bytes:
        buffer = io.BytesIO()
        df.to_parquet(buffer, index=False)
        return buffer.getvalue()

    @staticmethod
    def _df_from_parquet_bytes(data: bytes) -> pd.DataFrame:
        buffer = io.BytesIO(data)
        return pd.read_parquet(buffer)

    @staticmethod
    def _to_str(value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="ignore")
        return str(value)

    def get_daily_bars(
            self,
            symbol: str,
            start_date: str,
            end_date: str,
            adjust: str = "hfq",
    ) -> pd.DataFrame | None:
        if self._client is None:
            return None

        key = self._daily_key(symbol, adjust)
        try:
            raw_data, raw_min, raw_max = self._client.hmget(key, ["data", "min_date", "max_date"])
            if raw_data is None or raw_min is None or raw_max is None:
                return None

            min_date = self._to_str(raw_min)
            max_date = self._to_str(raw_max)
            sd = start_date[:10]
            ed = end_date[:10]

            if min_date is None or max_date is None or min_date > sd or max_date < ed:
                return None

            df = self._prepare_daily_bars_df(self._df_from_parquet_bytes(raw_data))
            if df.empty or "__bt_date_key" not in df.columns:
                return None

            mask = (df["__bt_date_key"] >= sd) & (df["__bt_date_key"] <= ed)
            return df[mask].reset_index(drop=True)
        except (RedisError, Exception):
            logger.debug("Redis 日线缓存读取失败 | symbol=%s adjust=%s", symbol, adjust, exc_info=True)
            return None

    def get_daily_bars_cached_range(
            self,
            symbol: str,
            adjust: str = "hfq",
    ) -> tuple[str, str] | None:
        if self._client is None:
            return None

        key = self._daily_key(symbol, adjust)
        try:
            raw_min, raw_max = self._client.hmget(key, ["min_date", "max_date"])
            min_date = self._to_str(raw_min)
            max_date = self._to_str(raw_max)
            if not min_date or not max_date:
                return None
            return min_date, max_date
        except (RedisError, Exception):
            logger.debug("Redis 日线缓存范围读取失败 | symbol=%s adjust=%s", symbol, adjust, exc_info=True)
            return None

    def put_daily_bars(
            self,
            symbol: str,
            adjust: str,
            df: pd.DataFrame,
    ) -> None:
        if self._client is None or df is None or df.empty:
            return

        key = self._daily_key(symbol, adjust)
        try:
            new_df = self._prepare_daily_bars_df(df)
            if "__bt_date_key" not in new_df.columns:
                return

            raw_existing = self._client.hget(key, "data")
            if raw_existing:
                existing = self._prepare_daily_bars_df(self._df_from_parquet_bytes(raw_existing))
                if not existing.empty and "__bt_date_key" in existing.columns:
                    combined = pd.concat([existing, new_df], ignore_index=True)
                    new_df = (
                        combined
                        .drop_duplicates(subset=["__bt_date_key"], keep="last")
                        .sort_values("__bt_date_key")
                        .reset_index(drop=True)
                    )

            min_date = str(new_df["__bt_date_key"].min())
            max_date = str(new_df["__bt_date_key"].max())
            payload = self._df_to_parquet_bytes(new_df)

            pipe = self._client.pipeline()
            pipe.hset(key, mapping={"data": payload, "min_date": min_date, "max_date": max_date})
            pipe.expire(key, self._ttl_daily_bars)
            pipe.execute()
        except (RedisError, Exception):
            logger.debug("Redis 日线缓存写入失败 | symbol=%s adjust=%s", symbol, adjust, exc_info=True)

    def get_static(self, key: str, ttl_seconds: int) -> Any | None:
        if self._client is None:
            return None

        redis_key = self._static_key(key)
        try:
            raw = self._client.get(redis_key)
            if raw is None:
                return None

            payload = json.loads(raw)
            cached_at = float(payload.get("cached_at", 0))
            if ttl_seconds > 0 and cached_at > 0 and (time.time() - cached_at > ttl_seconds):
                return None
            return payload.get("data")
        except (RedisError, Exception):
            logger.debug("Redis 静态缓存读取失败 | key=%s", key, exc_info=True)
            return None

    def put_static(self, key: str, data: Any, ttl_seconds: int | None = None) -> None:
        """写入静态数据缓存；ttl_seconds 为空时使用全局默认 TTL。"""
        if self._client is None:
            return

        redis_key = self._static_key(key)
        try:
            payload = json.dumps(
                {"cached_at": time.time(), "data": data},
                ensure_ascii=False,
                default=str,
            )
            ttl = self._ttl_static if ttl_seconds is None else ttl_seconds
            self._client.set(name=redis_key, value=payload, ex=ttl)
        except (RedisError, Exception):
            logger.debug("Redis 静态缓存写入失败 | key=%s", key, exc_info=True)

    def clear_all(self) -> None:
        if self._client is None:
            return
        try:
            keys = list(self._client.scan_iter(match="daily:*")) + list(self._client.scan_iter(match="static:*"))
            if keys:
                self._client.delete(*keys)
        except (RedisError, Exception):
            logger.debug("Redis 缓存清理失败", exc_info=True)

    def get_cache_stats(self) -> dict[str, Any]:
        if self._client is None:
            return {
                "enabled": False,
                "daily_keys": 0,
                "static_keys": 0,
                "total_size_mb": 0.0,
            }

        try:
            daily_keys = list(self._client.scan_iter(match="daily:*"))
            static_keys = list(self._client.scan_iter(match="static:*"))
            total_bytes = 0
            for key in [*daily_keys, *static_keys]:
                size = self._client.memory_usage(key)
                if size:
                    total_bytes += int(size)

            return {
                "enabled": True,
                "daily_keys": len(daily_keys),
                "static_keys": len(static_keys),
                "total_size_mb": round(total_bytes / 1024 / 1024, 2),
            }
        except (RedisError, Exception):
            logger.debug("Redis 缓存统计失败", exc_info=True)
            return {
                "enabled": True,
                "daily_keys": 0,
                "static_keys": 0,
                "total_size_mb": 0.0,
            }
