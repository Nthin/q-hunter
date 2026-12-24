"""Redis 市场数据缓存客户端。"""
from __future__ import annotations

import io
import importlib
import json
import logging
import threading
import time
from collections.abc import Callable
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

    - 日线数据：Hash；复权系列键带新浪基准版本，不读取历史跨源混合键。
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
            reconnect_cooldown_seconds: float = 30.0,
    ) -> None:
        self._ttl_daily_bars = ttl_daily_bars
        self._ttl_static = ttl_static
        self._client: Any | None = None
        self._op_local = threading.local()
        self._connect_params: dict[str, Any] = {
            "host": host,
            "port": port,
            "db": db,
            "password": password,
        }
        self._reconnect_lock = threading.Lock()
        self._reconnect_cooldown_seconds = max(1.0, float(reconnect_cooldown_seconds))
        self._last_connect_attempt: float = 0.0

        if Redis is None:
            logger.warning("redis-py 未安装，Redis 缓存自动禁用")
            return

        self._connect_client(is_retry=False)

    def _connect_client(self, *, is_retry: bool) -> Any | None:
        params = getattr(self, "_connect_params", None)
        if Redis is None or not isinstance(params, dict):
            return None
        self._last_connect_attempt = time.monotonic()
        try:
            client = Redis(
                host=params["host"],
                port=params["port"],
                db=params["db"],
                password=params["password"],
                decode_responses=False,
                socket_connect_timeout=2,
                socket_timeout=2,
            )
            client.ping()
            self._client = client
            if is_retry:
                logger.info(
                    "Redis 连接已恢复 | host=%s port=%s db=%s",
                    params["host"],
                    params["port"],
                    params["db"],
                )
            return client
        except Exception:
            self._client = None
            if not is_retry:
                logger.warning(
                    "Redis 不可用，自动降级到磁盘缓存 | host=%s port=%s db=%s",
                    params["host"],
                    params["port"],
                    params["db"],
                    exc_info=True,
                )
            else:
                logger.debug(
                    "Redis 重连失败，继续降级 | host=%s port=%s db=%s",
                    params["host"],
                    params["port"],
                    params["db"],
                )
            return None

    def _ensure_client(self) -> Any | None:
        if self._client is not None:
            return self._client
        params = getattr(self, "_connect_params", None)
        if Redis is None or not isinstance(params, dict):
            return None
        cooldown = float(getattr(self, "_reconnect_cooldown_seconds", 30.0))
        last_attempt = float(getattr(self, "_last_connect_attempt", 0.0))
        if last_attempt > 0.0 and (time.monotonic() - last_attempt) < cooldown:
            return None
        lock = getattr(self, "_reconnect_lock", None)
        if lock is None:
            return self._connect_client(is_retry=True)
        with lock:
            if self._client is not None:
                return self._client
            last_attempt = float(getattr(self, "_last_connect_attempt", 0.0))
            if last_attempt > 0.0 and (time.monotonic() - last_attempt) < cooldown:
                return None
            return self._connect_client(is_retry=True)

    @property
    def available(self) -> bool:
        return self._ensure_client() is not None

    def _daily_key(self, symbol: str, adjust: str) -> str:
        norm = str(adjust or "").strip().lower()
        if norm in ("hfq", "qfq"):
            return f"daily:{symbol}:{norm}:sina-v2"
        if norm in ("", "none", "raw"):
            return f"daily:{symbol}:"  # 复用确定为未复权的历史键，不读旧 raw 别名的 GM 错价。
        return f"daily:{symbol}:{norm}"

    def _static_key(self, key: str) -> str:
        return f"static:{key}"

    def _static_rev_key(self, key: str) -> str:
        return f"static:{key}:rev"

    def _verified_prev_key(self, exchange: str) -> str:
        ex = str(exchange or "SSE").strip().upper() or "SSE"
        return f"trade_cal:gm_prev:{ex}"

    def _verified_prev_rev_key(self, exchange: str) -> str:
        return f"{self._verified_prev_key(exchange)}:rev"

    def _verified_prev_obs_seq_key(self, exchange: str) -> str:
        return f"{self._verified_prev_key(exchange)}:obs_seq"

    def _verified_prev_seq_meta_key(self, exchange: str) -> str:
        return f"{self._verified_prev_key(exchange)}:pair_seq"

    def _set_last_verified_prev_stale_rejected(
        self, exchange: str, rejected: bool
    ) -> None:
        store = getattr(self._op_local, "last_verified_prev_stale_rejected", None)
        if store is None:
            store = {}
            self._op_local.last_verified_prev_stale_rejected = store
        store[self._verified_prev_key(exchange)] = bool(rejected)

    def consume_last_verified_prev_stale_rejected(
        self, exchange: str = "SSE"
    ) -> bool:
        """取回并清空当前线程最近一次 merge_verified_prev_trade_dates 是否因旧回包冲突被驳回。"""
        store = getattr(self._op_local, "last_verified_prev_stale_rejected", None)
        if not store:
            return False
        return bool(store.pop(self._verified_prev_key(exchange), False))

    def _set_last_verified_prev_merge_token(
        self, exchange: str, token: str | None
    ) -> None:
        store = getattr(self._op_local, "last_verified_prev_merge_token", None)
        if store is None:
            store = {}
            self._op_local.last_verified_prev_merge_token = store
        key = self._verified_prev_key(exchange)
        if token is None:
            store.pop(key, None)
        else:
            store[key] = token

    def consume_last_verified_prev_merge_token(
        self, exchange: str = "SSE"
    ) -> str | None:
        """取回并清空当前线程最近一次 merge_verified_prev_trade_dates 原子提交对应的真实业务版本令牌。"""
        store = getattr(self._op_local, "last_verified_prev_merge_token", None)
        if not store:
            return None
        return store.pop(self._verified_prev_key(exchange), None)

    @classmethod
    def _sanitize_seq_map(cls, raw_map: Any) -> dict[str, int]:
        if not isinstance(raw_map, dict):
            return {}
        clean: dict[str, int] = {}
        for day_key, raw_val in raw_map.items():
            if not cls._is_iso_date_str(day_key):
                continue
            try:
                seq_val = int(raw_val)
            except (TypeError, ValueError):
                continue
            if seq_val > 0:
                clean[day_key] = seq_val
        return clean

    @staticmethod
    def _is_iso_date_str(value: Any) -> bool:
        return (
            isinstance(value, str)
            and len(value) == 10
            and value[4] == "-"
            and value[7] == "-"
        )

    @classmethod
    def _sanitize_verified_dates(cls, raw_dates: Any) -> set[str]:
        if not isinstance(raw_dates, (list, tuple, set, frozenset)):
            return set()
        return {d for d in raw_dates if cls._is_iso_date_str(d)}

    @classmethod
    def _sanitize_verified_prev_map(cls, raw_map: Any) -> dict[str, str]:
        if not isinstance(raw_map, dict):
            return {}
        clean: dict[str, str] = {}
        for target_d, prev_d in raw_map.items():
            if (
                cls._is_iso_date_str(target_d)
                and cls._is_iso_date_str(prev_d)
                and prev_d < target_d
            ):
                clean[target_d] = prev_d
        return clean

    def _set_last_daily_put(
        self, redis_key: str, df: pd.DataFrame, token: str
    ) -> None:
        store = getattr(self._op_local, "last_daily_put", None)
        if store is None:
            store = {}
            self._op_local.last_daily_put = store
        store[redis_key] = (df, token)

    def consume_last_daily_put(
        self, symbol: str, adjust: str = "hfq"
    ) -> tuple[pd.DataFrame, str] | None:
        """取回并清空当前线程最近一次 put_daily_bars 原子提交的合并结果与发布版本令牌。"""
        store = getattr(self._op_local, "last_daily_put", None)
        if not store:
            return None
        return store.pop(self._daily_key(symbol, adjust), None)

    def _clear_last_daily_put(self, redis_key: str) -> None:
        store = getattr(self._op_local, "last_daily_put", None)
        if store:
            store.pop(redis_key, None)

    def _set_last_daily_put_calendar_conflict(
        self, redis_key: str, conflict: bool
    ) -> None:
        store = getattr(self._op_local, "last_daily_put_calendar_conflict", None)
        if store is None:
            store = {}
            self._op_local.last_daily_put_calendar_conflict = store
        store[redis_key] = bool(conflict)

    def consume_last_daily_put_calendar_conflict(
        self,
        symbol: str,
        adjust: str = "hfq",
    ) -> bool:
        """取回并清空当前线程最近一次 put_daily_bars 是否因共享日历版本变更而中止提交。"""
        store = getattr(self._op_local, "last_daily_put_calendar_conflict", None)
        if not store:
            return False
        return bool(store.pop(self._daily_key(symbol, adjust), False))

    def _set_last_static_merge_token(self, redis_key: str, token: str) -> None:
        store = getattr(self._op_local, "last_static_merge_token", None)
        if store is None:
            store = {}
            self._op_local.last_static_merge_token = store
        store[redis_key] = token

    def consume_last_static_merge_token(self, key: str) -> str | None:
        """取回并清空当前线程最近一次 merge_static 原子提交对应的真实版本令牌。"""
        store = getattr(self._op_local, "last_static_merge_token", None)
        if not store:
            return None
        return store.pop(self._static_key(key), None)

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

    @staticmethod
    def _normalize_date_str(value: str) -> str:
        text_val = value.strip()
        if len(text_val) == 8 and text_val.isdigit():
            return f"{text_val[:4]}-{text_val[4:6]}-{text_val[6:]}"
        return text_val[:10]

    def get_daily_bars_token(
        self,
        symbol: str,
        adjust: str = "hfq",
    ) -> str | None:
        """返回指定标的与复权模式日线共享缓存的轻量版本令牌（rev:exists:data_len）。"""
        if self._ensure_client() is None:
            return None

        key = self._daily_key(symbol, adjust)
        try:
            if callable(getattr(self._client, "pipeline", None)):
                pipe = self._client.pipeline(transaction=False)
                pipe.hget(key, "rev")
                pipe.exists(key)
                pipe.hstrlen(key, "data")
                raw_rev, key_exists, data_len = pipe.execute()
            else:
                raw_rev = self._client.hget(key, "rev")
                key_exists = self._client.exists(key)
                data_len = (
                    self._client.hstrlen(key, "data")
                    if callable(getattr(self._client, "hstrlen", None))
                    else 0
                )
            rev_str = self._to_str(raw_rev) or "0"
            return f"{rev_str}:{int(bool(key_exists))}:{int(data_len or 0)}"
        except (RedisError, OSError, TypeError, ValueError):
            logger.debug(
                "Redis 日线缓存版本读取失败 | symbol=%s adjust=%s",
                symbol,
                adjust,
                exc_info=True,
            )
            return None

    def get_daily_bars_tokens_batch(
        self,
        symbols: list[str],
        adjust: str = "hfq",
    ) -> dict[str, str | None]:
        """单次流水线批量获取多个标的的日线共享缓存版本令牌。"""
        unique = list(dict.fromkeys(symbols))
        if self._ensure_client() is None or not unique:
            return dict.fromkeys(unique, None)
        if not callable(getattr(self._client, "pipeline", None)):
            return {sym: self.get_daily_bars_token(sym, adjust) for sym in unique}
        try:
            pipe = self._client.pipeline(transaction=False)
            for sym in unique:
                key = self._daily_key(sym, adjust)
                pipe.hget(key, "rev")
                pipe.exists(key)
                pipe.hstrlen(key, "data")
            raw = pipe.execute()
            out: dict[str, str | None] = {}
            for idx, sym in enumerate(unique):
                raw_rev, key_exists, data_len = raw[idx * 3 : idx * 3 + 3]
                rev_str = self._to_str(raw_rev) or "0"
                out[sym] = f"{rev_str}:{int(bool(key_exists))}:{int(data_len or 0)}"
            return out
        except (RedisError, OSError, TypeError, ValueError):
            logger.debug(
                "Redis 日线缓存批量版本读取失败 | count=%d adjust=%s",
                len(unique),
                adjust,
                exc_info=True,
            )
            return dict.fromkeys(unique, None)

    def get_intraday_pool_tokens(
        self,
        symbols: list[str],
        adjust: str = "hfq",
        exchange: str = "SSE",
    ) -> tuple[str | None, str | None, dict[str, str | None]]:
        """单次非事务管道同时读取共享交易日历版本令牌与整池标的规范日线版本令牌。"""
        unique = list(dict.fromkeys(symbols))
        if self._ensure_client() is None:
            return None, None, dict.fromkeys(unique, None)
        ex = str(exchange or "SSE").strip().upper() or "SSE"
        static_key = self._static_key(f"trade_calendar_{ex}")
        static_rev_key = self._static_rev_key(f"trade_calendar_{ex}")
        gm_key = self._verified_prev_key(ex)
        gm_rev_key = self._verified_prev_rev_key(ex)
        if not callable(getattr(self._client, "pipeline", None)):
            return (
                self.get_static_token(f"trade_calendar_{ex}"),
                self.get_verified_prev_trade_dates_token(ex),
                {sym: self.get_daily_bars_token(sym, adjust) for sym in unique},
            )
        try:
            pipe = self._client.pipeline(transaction=False)
            pipe.get(static_rev_key)
            pipe.exists(static_key)
            pipe.strlen(static_key)
            pipe.get(gm_rev_key)
            pipe.exists(gm_key)
            pipe.strlen(gm_key)
            for sym in unique:
                key = self._daily_key(sym, adjust)
                pipe.hget(key, "rev")
                pipe.exists(key)
                pipe.hstrlen(key, "data")
            raw = pipe.execute()
            s_rev = self._to_str(raw[0]) or "0"
            static_tok = f"{s_rev}:{int(bool(raw[1]))}:{int(raw[2] or 0)}"
            g_rev = self._to_str(raw[3]) or "0"
            gm_tok = f"{g_rev}:{int(bool(raw[4]))}:{int(raw[5] or 0)}"
            bar_toks: dict[str, str | None] = {}
            offset = 6
            for idx, sym in enumerate(unique):
                raw_rev, key_exists, data_len = raw[
                    offset + idx * 3 : offset + idx * 3 + 3
                ]
                rev_str = self._to_str(raw_rev) or "0"
                bar_toks[sym] = (
                    f"{rev_str}:{int(bool(key_exists))}:{int(data_len or 0)}"
                )
            return static_tok, gm_tok, bar_toks
        except (RedisError, OSError, TypeError, ValueError, IndexError):
            logger.debug(
                "Redis 盘中池批量版本读取失败 | count=%d adjust=%s exchange=%s",
                len(unique),
                adjust,
                ex,
                exc_info=True,
            )
            return None, None, dict.fromkeys(unique, None)

    def get_daily_bars_partial_with_token(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        adjust: str = "hfq",
    ) -> tuple[pd.DataFrame | None, str | None]:
        """原子读取请求区间内的共享日线缓存及其同一时刻的版本令牌。"""
        if self._ensure_client() is None:
            return None, None

        key = self._daily_key(symbol, adjust)
        try:
            if callable(getattr(self._client, "pipeline", None)):
                pipe = self._client.pipeline(transaction=True)
                pipe.hget(key, "data")
                pipe.hget(key, "rev")
                pipe.exists(key)
                pipe.hstrlen(key, "data")
                raw_data, raw_rev, key_exists, data_len = pipe.execute()
            else:
                raw_data = self._client.hget(key, "data")
                raw_rev = self._client.hget(key, "rev")
                key_exists = self._client.exists(key)
                data_len = len(raw_data) if raw_data is not None else 0
            rev_str = self._to_str(raw_rev) or "0"
            token = f"{rev_str}:{int(bool(key_exists))}:{int(data_len or 0)}"
            if raw_data is None:
                return None, token
            df = self._prepare_daily_bars_df(self._df_from_parquet_bytes(raw_data))
            if df.empty or "__bt_date_key" not in df.columns:
                return None, token
            sd = self._normalize_date_str(start_date)
            ed = self._normalize_date_str(end_date)
            mask = (df["__bt_date_key"] >= sd) & (df["__bt_date_key"] <= ed)
            result = df[mask].reset_index(drop=True)
            return (result if not result.empty else None), token
        except (RedisError, OSError, TypeError, ValueError):
            logger.debug(
                "Redis 日线缓存原子读取失败 | symbol=%s adjust=%s",
                symbol,
                adjust,
                exc_info=True,
            )
            return None, None

    def get_daily_bars_partial(
            self,
            symbol: str,
            start_date: str,
            end_date: str,
            adjust: str = "hfq",
    ) -> pd.DataFrame | None:
        df, _ = self.get_daily_bars_partial_with_token(
            symbol, start_date, end_date, adjust
        )
        return df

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
        if self._ensure_client() is None:
            return None

        key = self._daily_key(symbol, adjust)
        try:
            raw_data, raw_min, raw_max = self._client.hmget(key, ["data", "min_date", "max_date"])
            if raw_data is None or raw_min is None or raw_max is None:
                return None

            min_date = self._to_str(raw_min)
            max_date = self._to_str(raw_max)
            sd = self._normalize_date_str(start_date)
            ed = self._normalize_date_str(end_date)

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
        if self._ensure_client() is None:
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
            *,
            expected_cal_tokens: tuple[str | None, str | None] | None = None,
            calendar_exchange: str = "SSE",
            preserve_existing_dates: bool = False,
    ) -> None:
        if self._ensure_client() is None or df is None or df.empty:
            return

        key = self._daily_key(symbol, adjust)
        self._clear_last_daily_put(key)
        self._set_last_daily_put_calendar_conflict(key, False)
        exp_static_tok: str | None = None
        exp_gm_tok: str | None = None
        if expected_cal_tokens is not None:
            exp_static_tok, exp_gm_tok = expected_cal_tokens
        ex = str(calendar_exchange or "SSE").strip().upper() or "SSE"
        static_key = self._static_key(f"trade_calendar_{ex}")
        static_rev_key = self._static_rev_key(f"trade_calendar_{ex}")
        gm_key = self._verified_prev_key(ex)
        gm_rev_key = self._verified_prev_rev_key(ex)
        watch_keys: list[str] = [key]
        if exp_static_tok is not None:
            watch_keys.extend((static_key, static_rev_key))
        if exp_gm_tok is not None:
            watch_keys.extend((gm_key, gm_rev_key))

        def _calendar_tokens_match(reader: Any) -> bool:
            if exp_static_tok is not None:
                s_rev = self._to_str(reader.get(static_rev_key)) or "0"
                s_exists = int(bool(reader.exists(static_key)))
                s_len = (
                    int(reader.strlen(static_key) or 0)
                    if callable(getattr(reader, "strlen", None))
                    else 0
                )
                if f"{s_rev}:{s_exists}:{s_len}" != exp_static_tok:
                    return False
            if exp_gm_tok is not None:
                g_rev = self._to_str(reader.get(gm_rev_key)) or "0"
                g_exists = int(bool(reader.exists(gm_key)))
                g_len = (
                    int(reader.strlen(gm_key) or 0)
                    if callable(getattr(reader, "strlen", None))
                    else 0
                )
                if f"{g_rev}:{g_exists}:{g_len}" != exp_gm_tok:
                    return False
            return True

        try:
            incoming = self._prepare_daily_bars_df(df)
            if "__bt_date_key" not in incoming.columns:
                return

            watch_err_cls = getattr(redis_exceptions, "WatchError", None)
            use_watch = watch_err_cls is not None and callable(
                getattr(self._client, "pipeline", None)
            )
            max_attempts = 5 if use_watch else 1

            for attempt in range(max_attempts):
                pipe = self._client.pipeline()
                can_watch = use_watch and callable(getattr(pipe, "watch", None))
                try:
                    if can_watch:
                        pipe.watch(*watch_keys)
                        if not _calendar_tokens_match(pipe):
                            self._set_last_daily_put_calendar_conflict(key, True)
                            return
                        raw_existing, raw_rev = pipe.hmget(key, ["data", "rev"])
                    else:
                        if not _calendar_tokens_match(self._client):
                            self._set_last_daily_put_calendar_conflict(key, True)
                            return
                        raw_existing, raw_rev = self._client.hmget(
                            key, ["data", "rev"]
                        )

                    new_df = incoming
                    if raw_existing:
                        existing = self._prepare_daily_bars_df(
                            self._df_from_parquet_bytes(raw_existing)
                        )
                        if not existing.empty and "__bt_date_key" in existing.columns:
                            # 批末延迟补写新获准日期时 preserve_existing_dates=True：
                            # 重叠日期保留 Redis 内已提交的最新规范价量，仅补缺日，绝不以旧帧倒写。
                            combined = (
                                pd.concat([incoming, existing], ignore_index=True)
                                if preserve_existing_dates
                                else pd.concat([existing, incoming], ignore_index=True)
                            )
                            new_df = (
                                combined
                                .drop_duplicates(subset=["__bt_date_key"], keep="last")
                                .sort_values("__bt_date_key")
                                .reset_index(drop=True)
                            )

                    min_date = str(new_df["__bt_date_key"].min())
                    max_date = str(new_df["__bt_date_key"].max())
                    payload = self._df_to_parquet_bytes(new_df)
                    try:
                        next_rev = int(self._to_str(raw_rev) or 0) + 1
                    except ValueError:
                        next_rev = 1

                    if can_watch:
                        pipe.multi()
                    pipe.hset(
                        key,
                        mapping={
                            "data": payload,
                            "min_date": min_date,
                            "max_date": max_date,
                            "rev": str(next_rev),
                        },
                    )
                    pipe.expire(key, self._ttl_daily_bars)
                    pipe.execute()
                    self._set_last_daily_put(
                        key, new_df.copy(), f"{next_rev}:1:{len(payload)}"
                    )
                    return
                except Exception as exc:
                    if (
                        can_watch
                        and watch_err_cls is not None
                        and isinstance(exc, watch_err_cls)
                    ):
                        if attempt + 1 < max_attempts:
                            continue
                        if not _calendar_tokens_match(self._client):
                            self._set_last_daily_put_calendar_conflict(key, True)
                            return
                    raise
                finally:
                    if can_watch and callable(getattr(pipe, "reset", None)):
                        pipe.reset()
        except (RedisError, Exception):
            logger.debug("Redis 日线缓存写入失败 | symbol=%s adjust=%s", symbol, adjust, exc_info=True)

    def get_static_with_token(
        self, key: str, ttl_seconds: int
    ) -> tuple[Any | None, str | None]:
        """原子读取静态缓存及其同一时刻的发布版本令牌。"""
        if self._ensure_client() is None:
            return None, None

        redis_key = self._static_key(key)
        rev_key = self._static_rev_key(key)
        try:
            if callable(getattr(self._client, "pipeline", None)):
                pipe = self._client.pipeline(transaction=True)
                pipe.get(redis_key)
                pipe.get(rev_key)
                pipe.exists(redis_key)
                pipe.strlen(redis_key)
                raw, raw_rev, key_exists, key_len = pipe.execute()
            else:
                raw = self._client.get(redis_key)
                raw_rev = self._client.get(rev_key)
                key_exists = self._client.exists(redis_key)
                key_len = (
                    len(raw.encode("utf-8"))
                    if isinstance(raw, str)
                    else (len(raw) if raw is not None else 0)
                )
            rev_str = self._to_str(raw_rev) or "0"
            token = f"{rev_str}:{int(bool(key_exists))}:{int(key_len or 0)}"
            if raw is None:
                return None, token
            payload = json.loads(raw)
            cached_at = float(payload.get("cached_at", 0))
            if (
                ttl_seconds > 0
                and cached_at > 0
                and (time.time() - cached_at > ttl_seconds)
            ):
                return None, token
            return payload.get("data"), token
        except (RedisError, OSError, TypeError, ValueError):
            logger.debug("Redis 静态缓存原子读取失败 | key=%s", key, exc_info=True)
            return None, None

    def get_static(self, key: str, ttl_seconds: int) -> Any | None:
        data, _ = self.get_static_with_token(key, ttl_seconds)
        return data

    def get_static_token(self, key: str) -> str | None:
        """返回静态缓存的轻量发布版本令牌（rev:exists:strlen），供跨进程检测修订。"""
        if self._ensure_client() is None:
            return None

        redis_key = self._static_key(key)
        rev_key = self._static_rev_key(key)
        try:
            if callable(getattr(self._client, "pipeline", None)):
                pipe = self._client.pipeline(transaction=False)
                pipe.get(rev_key)
                pipe.exists(redis_key)
                pipe.strlen(redis_key)
                raw_rev, key_exists, key_len = pipe.execute()
            else:
                raw_rev = self._client.get(rev_key)
                key_exists = self._client.exists(redis_key)
                key_len = (
                    self._client.strlen(redis_key)
                    if callable(getattr(self._client, "strlen", None))
                    else 0
                )
            rev_str = self._to_str(raw_rev) or "0"
            return f"{rev_str}:{int(bool(key_exists))}:{int(key_len or 0)}"
        except (RedisError, OSError, TypeError, ValueError):
            logger.debug("Redis 静态缓存版本读取失败 | key=%s", key, exc_info=True)
            return None

    def put_static(self, key: str, data: Any, ttl_seconds: int | None = None) -> None:
        """写入静态数据缓存并递增发布版本号；ttl_seconds 为空时使用全局默认 TTL。"""
        if self._ensure_client() is None:
            return

        redis_key = self._static_key(key)
        rev_key = self._static_rev_key(key)
        try:
            payload = json.dumps(
                {"cached_at": time.time(), "data": data},
                ensure_ascii=False,
                default=str,
            )
            ttl = self._ttl_static if ttl_seconds is None else ttl_seconds
            rev_ttl = max(int(ttl), 30 * 24 * 60 * 60) if ttl and ttl > 0 else None
            if callable(getattr(self._client, "pipeline", None)):
                pipe = self._client.pipeline(transaction=True)
                pipe.set(name=redis_key, value=payload, ex=ttl)
                pipe.incr(rev_key)
                if rev_ttl is not None:
                    pipe.expire(rev_key, rev_ttl)
                pipe.execute()
            else:
                self._client.set(name=redis_key, value=payload, ex=ttl)
                if callable(getattr(self._client, "incr", None)):
                    self._client.incr(rev_key)
        except (RedisError, OSError, TypeError, ValueError):
            logger.debug("Redis 静态缓存写入失败 | key=%s", key, exc_info=True)

    def merge_static(
        self,
        key: str,
        ttl_seconds: int,
        merge_fn: Callable[[Any | None], tuple[Any, bool]],
        write_ttl_seconds: int | None = None,
    ) -> tuple[Any, bool]:
        """基于 Redis WATCH/MULTI/EXEC 原子合并静态缓存并递增发布版本号。

        ``merge_fn`` 接收当前已提交的最新未过期静态值（不存在或过期为 None），
        返回 ``(result_data, should_write)``；并发冲突时重读最新值重试。
        """
        if self._ensure_client() is None:
            return merge_fn(None)

        redis_key = self._static_key(key)
        rev_key = self._static_rev_key(key)
        ttl = self._ttl_static if write_ttl_seconds is None else write_ttl_seconds
        rev_ttl = max(int(ttl), 30 * 24 * 60 * 60) if ttl and ttl > 0 else None
        watch_err_cls = getattr(redis_exceptions, "WatchError", None)
        has_pipeline = callable(getattr(self._client, "pipeline", None))
        use_watch = watch_err_cls is not None and has_pipeline
        max_attempts = 8 if use_watch else 1

        try:
            for attempt in range(max_attempts):
                pipe = self._client.pipeline() if has_pipeline else None
                can_watch = (
                    use_watch
                    and pipe is not None
                    and callable(getattr(pipe, "watch", None))
                )
                try:
                    if can_watch:
                        pipe.watch(redis_key)
                        raw = pipe.get(redis_key)
                        raw_rev = pipe.get(rev_key)
                    else:
                        raw = self._client.get(redis_key)
                        raw_rev = self._client.get(rev_key)

                    current_data: Any | None = None
                    if raw is not None:
                        try:
                            parsed = json.loads(raw)
                            cached_at = float(parsed.get("cached_at", 0))
                            if not (
                                ttl_seconds > 0
                                and cached_at > 0
                                and (time.time() - cached_at > ttl_seconds)
                            ):
                                current_data = parsed.get("data")
                        except (AttributeError, TypeError, ValueError):
                            current_data = None

                    result_data, should_write = merge_fn(current_data)
                    if not should_write:
                        rev_str = self._to_str(raw_rev) or "0"
                        raw_len = (
                            len(raw.encode("utf-8"))
                            if isinstance(raw, str)
                            else (len(raw) if raw is not None else 0)
                        )
                        self._set_last_static_merge_token(
                            redis_key,
                            f"{rev_str}:{int(raw is not None)}:{raw_len}",
                        )
                        if can_watch and callable(getattr(pipe, "unwatch", None)):
                            pipe.unwatch()
                        return result_data, False

                    encoded = json.dumps(
                        {"cached_at": time.time(), "data": result_data},
                        ensure_ascii=False,
                        default=str,
                    )
                    encoded_len = len(encoded.encode("utf-8"))
                    if can_watch:
                        pipe.multi()
                        pipe.set(name=redis_key, value=encoded, ex=ttl)
                        pipe.incr(rev_key)
                        if rev_ttl is not None:
                            pipe.expire(rev_key, rev_ttl)
                        exec_res = pipe.execute()
                        new_rev = exec_res[1] if len(exec_res) > 1 else None
                    elif pipe is not None:
                        pipe.set(name=redis_key, value=encoded, ex=ttl)
                        pipe.incr(rev_key)
                        if rev_ttl is not None:
                            pipe.expire(rev_key, rev_ttl)
                        exec_res = pipe.execute()
                        new_rev = exec_res[1] if len(exec_res) > 1 else None
                    else:
                        self._client.set(name=redis_key, value=encoded, ex=ttl)
                        new_rev = (
                            self._client.incr(rev_key)
                            if callable(getattr(self._client, "incr", None))
                            else None
                        )
                    if new_rev is not None:
                        self._set_last_static_merge_token(
                            redis_key, f"{int(new_rev)}:1:{encoded_len}"
                        )
                    return result_data, True
                except (RedisError, OSError, TypeError, ValueError) as exc:
                    if (
                        can_watch
                        and watch_err_cls is not None
                        and isinstance(exc, watch_err_cls)
                        and attempt + 1 < max_attempts
                    ):
                        continue
                    raise
                finally:
                    if (
                        can_watch
                        and pipe is not None
                        and callable(getattr(pipe, "reset", None))
                    ):
                        pipe.reset()
        except (RedisError, OSError, TypeError, ValueError):
            logger.debug("Redis 静态缓存原子合并失败 | key=%s", key, exc_info=True)
        return merge_fn(None)

    def get_verified_prev_trade_dates_token(self, exchange: str = "SSE") -> str | None:
        """返回按交易所共享的 GM 已证前一交易日映射轻量版本令牌（rev:exists:strlen）。"""
        if self._ensure_client() is None:
            return None

        redis_key = self._verified_prev_key(exchange)
        rev_key = self._verified_prev_rev_key(exchange)
        try:
            if callable(getattr(self._client, "pipeline", None)):
                pipe = self._client.pipeline(transaction=True)
                pipe.get(rev_key)
                pipe.exists(redis_key)
                pipe.strlen(redis_key)
                raw_rev, key_exists, key_len = pipe.execute()
            else:
                raw_rev = self._client.get(rev_key)
                key_exists = self._client.exists(redis_key)
                key_len = (
                    self._client.strlen(redis_key)
                    if callable(getattr(self._client, "strlen", None))
                    else 0
                )
            rev_str = self._to_str(raw_rev) or "0"
            return f"{rev_str}:{int(bool(key_exists))}:{int(key_len or 0)}"
        except (RedisError, OSError, TypeError, ValueError):
            logger.debug(
                "Redis GM 相邻交易日版本读取失败 | exchange=%s",
                exchange,
                exc_info=True,
            )
            return None

    def get_verified_gm_calendar_state_with_token(
        self,
        exchange: str = "SSE",
        ttl_seconds: int = 7 * 24 * 60 * 60,
    ) -> tuple[dict[str, str], list[str], str | None]:
        """原子读取按交易所共享的 GM 已证相邻映射、已证开市日期及对应版本令牌。"""
        if self._ensure_client() is None:
            return {}, [], None

        redis_key = self._verified_prev_key(exchange)
        rev_key = self._verified_prev_rev_key(exchange)
        try:
            if callable(getattr(self._client, "pipeline", None)):
                pipe = self._client.pipeline(transaction=True)
                pipe.get(redis_key)
                pipe.get(rev_key)
                raw, raw_rev = pipe.execute()
            else:
                raw = self._client.get(redis_key)
                raw_rev = self._client.get(rev_key)
            rev_str = self._to_str(raw_rev) or "0"
            raw_len = (
                len(raw.encode("utf-8"))
                if isinstance(raw, str)
                else (len(raw) if raw is not None else 0)
            )
            token = f"{rev_str}:{int(raw is not None)}:{raw_len}"
            if raw is None:
                return {}, [], token
            payload = json.loads(raw)
            if not isinstance(payload, dict) or payload.get("source") != "gm_provider":
                return {}, [], token
            cached_at = float(payload.get("cached_at", 0))
            if (
                ttl_seconds > 0
                and cached_at > 0
                and (time.time() - cached_at > ttl_seconds)
            ):
                return {}, [], token
            prev_map = self._sanitize_verified_prev_map(payload.get("prev_by_target"))
            verified_dates = sorted(
                self._sanitize_verified_dates(payload.get("verified_dates"))
                | set(prev_map.keys())
                | set(prev_map.values())
            )
            return prev_map, verified_dates, token
        except (RedisError, OSError, TypeError, ValueError):
            logger.debug(
                "Redis GM 共享日历状态原子读取失败 | exchange=%s",
                exchange,
                exc_info=True,
            )
            return {}, [], None

    def get_verified_prev_trade_dates_with_token(
        self,
        exchange: str = "SSE",
        ttl_seconds: int = 7 * 24 * 60 * 60,
    ) -> tuple[dict[str, str], str | None]:
        """原子读取按交易所共享的 GM 已证前一交易日映射与对应版本令牌。"""
        prev_map, _, token = self.get_verified_gm_calendar_state_with_token(
            exchange, ttl_seconds=ttl_seconds
        )
        return prev_map, token

    def allocate_verified_prev_obs_seq(self, exchange: str = "SSE") -> int | None:
        """在发起 GM 日历慢请求前分配跨进程单调递增的观察序号，用于提交时判定冲突回包新旧。"""
        if self._ensure_client() is None:
            return None
        obs_key = self._verified_prev_obs_seq_key(exchange)
        ttl = 30 * 24 * 60 * 60
        try:
            if callable(getattr(self._client, "pipeline", None)):
                pipe = self._client.pipeline(transaction=True)
                pipe.incr(obs_key)
                pipe.expire(obs_key, ttl)
                res = pipe.execute()
                return int(res[0]) if res else None
            if callable(getattr(self._client, "incr", None)):
                seq = int(self._client.incr(obs_key))
                if callable(getattr(self._client, "expire", None)):
                    self._client.expire(obs_key, ttl)
                return seq
        except (RedisError, OSError, TypeError, ValueError):
            logger.debug(
                "Redis GM 相邻交易日观察序号分配失败 | exchange=%s",
                exchange,
                exc_info=True,
            )
        return None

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
        """基于 WATCH/MULTI 原子合并交易所级 GM 已证前一交易日映射。

        业务内容键（``trade_cal:gm_prev:{exchange}``）与确认顺序元数据键（``:pair_seq``）
        分离存储：
        - 较早观察序号（``obs_seq``）的冲突回包绝不覆写较晚确认的内容，并返回驳回标记；
        - 较晚观察序号确认与当前业务内容完全相同时，不改写业务键也不递增业务版本 ``:rev``，
          但仍推进 ``:pair_seq`` 以阻断更早发出的冲突回包倒写；
        - 无冲突区间扩展与真正后发的同源有效修订均可正常原子合入。
        """
        self._set_last_verified_prev_stale_rejected(exchange, False)
        self._set_last_verified_prev_merge_token(exchange, None)
        incoming_clean = self._sanitize_verified_prev_map(prev_by_target)
        covered_clean = sorted(
            {d for d in (covered_dates or ()) if self._is_iso_date_str(d)}
        )
        incoming_dates = (
            set(covered_clean)
            | set(incoming_clean.keys())
            | set(incoming_clean.values())
        )
        if not incoming_dates:
            return {}, False
        if self._ensure_client() is None:
            return incoming_clean, False

        covered_set = set(covered_clean)
        covered_min = covered_clean[0] if len(covered_clean) >= 2 else None
        covered_max = covered_clean[-1] if len(covered_clean) >= 2 else None
        eff_seq = int(obs_seq) if obs_seq is not None and int(obs_seq) > 0 else None

        redis_key = self._verified_prev_key(exchange)
        rev_key = self._verified_prev_rev_key(exchange)
        seq_meta_key = self._verified_prev_seq_meta_key(exchange)
        ttl = int(ttl_seconds) if ttl_seconds and ttl_seconds > 0 else self._ttl_static
        rev_ttl = max(int(ttl), 30 * 24 * 60 * 60) if ttl and ttl > 0 else None
        watch_err_cls = getattr(redis_exceptions, "WatchError", None)
        has_pipeline = callable(getattr(self._client, "pipeline", None))
        use_watch = watch_err_cls is not None and has_pipeline
        max_attempts = 8 if use_watch else 1

        try:
            for attempt in range(max_attempts):
                pipe = self._client.pipeline() if has_pipeline else None
                can_watch = (
                    use_watch
                    and pipe is not None
                    and callable(getattr(pipe, "watch", None))
                )
                try:
                    if can_watch:
                        pipe.watch(redis_key, seq_meta_key)
                        raw = pipe.get(redis_key)
                        raw_rev = pipe.get(rev_key)
                        raw_seq_meta = pipe.get(seq_meta_key)
                    else:
                        raw = self._client.get(redis_key)
                        raw_rev = self._client.get(rev_key)
                        raw_seq_meta = self._client.get(seq_meta_key)

                    rev_str = self._to_str(raw_rev) or "0"
                    raw_len = (
                        len(raw.encode("utf-8"))
                        if isinstance(raw, str)
                        else (len(raw) if raw is not None else 0)
                    )
                    observed_token = f"{rev_str}:{int(raw is not None)}:{raw_len}"

                    old_map: dict[str, str] = {}
                    old_verified_dates: set[str] = set()
                    had_valid_gm = False
                    if raw is not None:
                        try:
                            parsed = json.loads(raw)
                            cached_at = float(parsed.get("cached_at", 0))
                            if (
                                isinstance(parsed, dict)
                                and parsed.get("source") == "gm_provider"
                                and not (
                                    ttl_seconds > 0
                                    and cached_at > 0
                                    and (time.time() - cached_at > ttl_seconds)
                                )
                            ):
                                old_map = self._sanitize_verified_prev_map(
                                    parsed.get("prev_by_target")
                                )
                                old_verified_dates = (
                                    self._sanitize_verified_dates(
                                        parsed.get("verified_dates")
                                    )
                                    | set(old_map.keys())
                                    | set(old_map.values())
                                )
                                had_valid_gm = True
                        except (AttributeError, TypeError, ValueError):
                            old_map = {}
                            old_verified_dates = set()

                    old_pair_seq: dict[str, int] = {}
                    old_date_seq: dict[str, int] = {}
                    old_removed_seq: dict[str, int] = {}
                    if had_valid_gm and raw_seq_meta is not None:
                        try:
                            parsed_meta = json.loads(raw_seq_meta)
                            if isinstance(parsed_meta, dict):
                                old_pair_seq = self._sanitize_seq_map(
                                    parsed_meta.get("pair_seq")
                                )
                                old_date_seq = self._sanitize_seq_map(
                                    parsed_meta.get("date_seq")
                                )
                                old_removed_seq = self._sanitize_seq_map(
                                    parsed_meta.get("removed_seq")
                                )
                        except (AttributeError, TypeError, ValueError):
                            old_pair_seq = {}
                            old_date_seq = {}
                            old_removed_seq = {}
                    for et, ep in old_map.items():
                        pseq = old_pair_seq.get(et, 0)
                        if pseq > 0:
                            old_date_seq[et] = max(old_date_seq.get(et, 0), pseq)
                            old_date_seq[ep] = max(old_date_seq.get(ep, 0), pseq)

                    merged = dict(old_map)
                    merged_dates = set(old_verified_dates)
                    new_pair_seq = dict(old_pair_seq)
                    new_date_seq = dict(old_date_seq)
                    new_removed_seq = dict(old_removed_seq)
                    stale_rejected = False
                    rejected_dates: set[str] = set()

                    newer_existing_pairs = [
                        (et, ep, old_pair_seq.get(et, 0))
                        for et, ep in old_map.items()
                        if eff_seq is not None and old_pair_seq.get(et, 0) > eff_seq
                    ]
                    protected_dates = {
                        d for et, ep, _ in newer_existing_pairs for d in (et, ep)
                    } | {
                        d
                        for d in old_verified_dates
                        if eff_seq is not None and old_date_seq.get(d, 0) > eff_seq
                    }

                    # Step A1: 仅当本次主源回包至少含两个端点（形成实际可证闭区间 [covered_min, covered_max]）
                    # 时，区间内缺失的旧开市日与旧相邻边才可视为休市修订（按 obs_seq 仲裁）。
                    if covered_min is not None and covered_max is not None:
                        for existing_t, existing_p in list(old_map.items()):
                            existing_seq = old_pair_seq.get(existing_t, 0)
                            if (
                                covered_min <= existing_t <= covered_max
                                and existing_t not in covered_set
                            ):
                                if eff_seq is not None and (
                                    eff_seq < existing_seq
                                    or existing_t in protected_dates
                                ):
                                    stale_rejected = True
                                    continue
                                merged.pop(existing_t, None)
                                new_pair_seq.pop(existing_t, None)
                                merged_dates.discard(existing_t)
                                new_date_seq.pop(existing_t, None)
                                if eff_seq is not None:
                                    new_removed_seq[existing_t] = max(
                                        new_removed_seq.get(existing_t, 0), eff_seq
                                    )
                                continue
                            if existing_t not in incoming_clean and any(
                                existing_p < d < existing_t for d in covered_set
                            ):
                                if eff_seq is not None and eff_seq < existing_seq:
                                    stale_rejected = True
                                    continue
                                merged.pop(existing_t, None)
                                new_pair_seq.pop(existing_t, None)

                        for old_d in list(old_verified_dates):
                            if (
                                covered_min <= old_d <= covered_max
                                and old_d not in covered_set
                            ):
                                if eff_seq is not None and (
                                    eff_seq < old_date_seq.get(old_d, 0)
                                    or old_d in protected_dates
                                ):
                                    stale_rejected = True
                                    continue
                                merged_dates.discard(old_d)
                                new_date_seq.pop(old_d, None)
                                if eff_seq is not None:
                                    new_removed_seq[old_d] = max(
                                        new_removed_seq.get(old_d, 0), eff_seq
                                    )
                                for et, ep in list(merged.items()):
                                    if ep == old_d and (
                                        eff_seq is None
                                        or eff_seq >= old_pair_seq.get(et, 0)
                                    ):
                                        merged.pop(et, None)
                                        new_pair_seq.pop(et, None)

                    # Step A2: 任意非空主源回包（含单日开市与局部残段）中未被更新删除序驳回的开市日，
                    # 若落入较早的旧休市空隙 (ep, et) 内，必须打破并移除该已被证伪的旧空隙边（不猜邻日）。
                    for d in sorted(incoming_dates):
                        if eff_seq is not None and eff_seq < old_removed_seq.get(d, 0):
                            continue
                        for existing_t, existing_p in list(merged.items()):
                            if (
                                existing_t not in incoming_clean
                                and existing_p < d < existing_t
                                and (
                                    eff_seq is None
                                    or eff_seq >= old_pair_seq.get(existing_t, 0)
                                )
                            ):
                                merged.pop(existing_t, None)
                                new_pair_seq.pop(existing_t, None)

                    kept_protected_pairs = [
                        (et, ep)
                        for et, ep in merged.items()
                        if eff_seq is not None and old_pair_seq.get(et, 0) > eff_seq
                    ]

                    # Step B1: 统一裁决每个 incoming 开市日（单日与多日端点共用同一规则）。
                    for d in sorted(incoming_dates):
                        removed_newer = eff_seq is not None and (
                            eff_seq < old_removed_seq.get(d, 0)
                        )
                        in_protected_gap = any(
                            ep < d < et for et, ep in kept_protected_pairs
                        )
                        if removed_newer or in_protected_gap:
                            stale_rejected = True
                            rejected_dates.add(d)
                            continue
                        merged_dates.add(d)
                        if eff_seq is not None:
                            new_date_seq[d] = max(new_date_seq.get(d, 0), eff_seq)
                        new_removed_seq.pop(d, None)

                    # Step B2: 统一裁决每条 incoming 相邻边（仅当多日片段提供相邻关系时存在）。
                    for target_d, prev_d in incoming_clean.items():
                        old_prev = old_map.get(target_d)
                        existing_seq = old_pair_seq.get(target_d, 0)
                        if old_prev == prev_d and target_d in merged:
                            if eff_seq is not None and eff_seq > existing_seq:
                                new_pair_seq[target_d] = eff_seq
                            continue

                        older_target_seq = (
                            old_prev is not None
                            and eff_seq is not None
                            and eff_seq < existing_seq
                        )
                        endpoint_rejected = (
                            target_d in rejected_dates or prev_d in rejected_dates
                        )
                        conflicts_protected = any(
                            prev_d < et and ep < target_d
                            for et, ep in kept_protected_pairs
                        ) or any(prev_d < pd < target_d for pd in protected_dates)
                        if older_target_seq or endpoint_rejected or conflicts_protected:
                            stale_rejected = True
                            continue

                        for et, ep in list(merged.items()):
                            if (
                                et != target_d
                                and et not in incoming_clean
                                and prev_d < et
                                and ep < target_d
                            ):
                                merged.pop(et, None)
                                new_pair_seq.pop(et, None)
                        for stale_d in list(merged_dates):
                            if prev_d < stale_d < target_d:
                                merged_dates.discard(stale_d)
                                new_date_seq.pop(stale_d, None)
                                if eff_seq is not None:
                                    new_removed_seq[stale_d] = max(
                                        new_removed_seq.get(stale_d, 0), eff_seq
                                    )

                        merged[target_d] = prev_d
                        if eff_seq is not None:
                            new_pair_seq[target_d] = (
                                max(existing_seq, eff_seq)
                                if old_prev is not None
                                else eff_seq
                            )
                        merged_dates.add(target_d)
                        merged_dates.add(prev_d)
                        new_removed_seq.pop(target_d, None)
                        new_removed_seq.pop(prev_d, None)

                    if (
                        covered_min is not None
                        and covered_max is not None
                        and eff_seq is not None
                    ):
                        for rem_d in list(new_removed_seq):
                            if (
                                covered_min <= rem_d <= covered_max
                                and rem_d not in covered_set
                                and rem_d not in merged_dates
                                and eff_seq > new_removed_seq[rem_d]
                            ):
                                new_removed_seq[rem_d] = eff_seq

                    if max_entries > 0 and len(merged) > max_entries:
                        keep_keys = set(sorted(merged)[-max_entries:])
                        merged = {k: v for k, v in merged.items() if k in keep_keys}
                    merged_dates |= set(merged.keys()) | set(merged.values())
                    max_dates = max(max_entries * 2, len(merged) * 2) if max_entries > 0 else 0
                    if max_dates > 0 and len(merged_dates) > max_dates:
                        required = set(merged.keys()) | set(merged.values())
                        extras_sorted = sorted(merged_dates - required)
                        keep_extra = max(0, max_dates - len(required))
                        merged_dates = required | set(extras_sorted[-keep_extra:] if keep_extra > 0 else ())
                    new_pair_seq = {
                        k: v for k, v in new_pair_seq.items() if k in merged
                    }
                    new_date_seq = {
                        k: v for k, v in new_date_seq.items() if k in merged_dates
                    }
                    if max_entries > 0 and len(new_removed_seq) > max_entries:
                        keep_rem = set(sorted(new_removed_seq)[-max_entries:])
                        new_removed_seq = {
                            k: v for k, v in new_removed_seq.items() if k in keep_rem
                        }

                    merged_dates_sorted = sorted(merged_dates)
                    business_changed = not (
                        had_valid_gm
                        and merged == old_map
                        and merged_dates_sorted == sorted(old_verified_dates)
                    )
                    seq_changed = (
                        new_pair_seq != old_pair_seq
                        or new_date_seq != old_date_seq
                        or new_removed_seq != old_removed_seq
                    )

                    if not business_changed and not seq_changed:
                        if can_watch and callable(getattr(pipe, "unwatch", None)):
                            pipe.unwatch()
                        self._set_last_verified_prev_stale_rejected(
                            exchange, stale_rejected
                        )
                        self._set_last_verified_prev_merge_token(
                            exchange, observed_token
                        )
                        return merged, False

                    encoded = (
                        json.dumps(
                            {
                                "cached_at": time.time(),
                                "source": "gm_provider",
                                "prev_by_target": merged,
                                "verified_dates": merged_dates_sorted,
                            },
                            ensure_ascii=False,
                        )
                        if business_changed
                        else None
                    )
                    encoded_seq = (
                        json.dumps(
                            {
                                "pair_seq": new_pair_seq,
                                "date_seq": new_date_seq,
                                "removed_seq": new_removed_seq,
                            },
                            ensure_ascii=False,
                        )
                        if seq_changed
                        else None
                    )
                    committed_token = observed_token
                    if can_watch:
                        pipe.multi()
                        if encoded is not None:
                            pipe.set(name=redis_key, value=encoded, ex=ttl)
                            pipe.incr(rev_key)
                            if rev_ttl is not None:
                                pipe.expire(rev_key, rev_ttl)
                        if encoded_seq is not None:
                            pipe.set(name=seq_meta_key, value=encoded_seq, ex=ttl)
                        exec_res = pipe.execute()
                        if encoded is not None and len(exec_res) > 1:
                            committed_token = (
                                f"{int(exec_res[1])}:1:{len(encoded.encode('utf-8'))}"
                            )
                    elif pipe is not None:
                        if encoded is not None:
                            pipe.set(name=redis_key, value=encoded, ex=ttl)
                            pipe.incr(rev_key)
                            if rev_ttl is not None:
                                pipe.expire(rev_key, rev_ttl)
                        if encoded_seq is not None:
                            pipe.set(name=seq_meta_key, value=encoded_seq, ex=ttl)
                        exec_res = pipe.execute()
                        if encoded is not None and len(exec_res) > 1:
                            committed_token = (
                                f"{int(exec_res[1])}:1:{len(encoded.encode('utf-8'))}"
                            )
                    else:
                        if encoded is not None:
                            self._client.set(name=redis_key, value=encoded, ex=ttl)
                            new_rev = (
                                self._client.incr(rev_key)
                                if callable(getattr(self._client, "incr", None))
                                else None
                            )
                            rev_out = (
                                str(int(new_rev)) if new_rev is not None else rev_str
                            )
                            committed_token = (
                                f"{rev_out}:1:{len(encoded.encode('utf-8'))}"
                            )
                        if encoded_seq is not None:
                            self._client.set(
                                name=seq_meta_key, value=encoded_seq, ex=ttl
                            )
                    self._set_last_verified_prev_stale_rejected(
                        exchange, stale_rejected
                    )
                    self._set_last_verified_prev_merge_token(exchange, committed_token)
                    return merged, business_changed
                except (RedisError, OSError, TypeError, ValueError) as exc:
                    if (
                        can_watch
                        and watch_err_cls is not None
                        and isinstance(exc, watch_err_cls)
                        and attempt + 1 < max_attempts
                    ):
                        continue
                    raise
                finally:
                    if (
                        can_watch
                        and pipe is not None
                        and callable(getattr(pipe, "reset", None))
                    ):
                        pipe.reset()
        except (RedisError, OSError, TypeError, ValueError):
            logger.debug(
                "Redis GM 相邻交易日原子合并失败 | exchange=%s",
                exchange,
                exc_info=True,
            )
        return incoming_clean, False

    def clear_all(self) -> None:
        if self._ensure_client() is None:
            return
        try:
            keys = (
                list(self._client.scan_iter(match="daily:*"))
                + list(self._client.scan_iter(match="static:*"))
                + list(self._client.scan_iter(match="trade_cal:*"))
            )
            if keys:
                self._client.delete(*keys)
        except (RedisError, Exception):
            logger.debug("Redis 缓存清理失败", exc_info=True)

    def get_cache_stats(self) -> dict[str, Any]:
        if self._ensure_client() is None:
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
