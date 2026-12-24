"""AkShare 行情数据 sub-provider：日线 / 分钟线 / 交易日历 / 指数成分变更。

由原 ``AkshareProvider`` 拆出（Phase B-4）；共享复权日线缓存仅接收新浪价格基准。
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from typing import Any

import akshare as ak
import pandas as pd
from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.db.engine import SessionLocal
from app.services import daily_perf_probe as perf
from app.services.data.akshare_provider_base import (
    BaseAkshareProvider,
    _CST,
    _get_gm_provider,
    logger,
)
from app.services.data.provider_base import ProviderResult, ProviderStatus

_stockdb_provider_instance = None
_PERSIST_TRACKER_INIT_LOCK = threading.Lock()
_CALENDAR_STATE_LOCAL = threading.local()
_PERSIST_STATE_LOCAL = threading.local()
_DAILY_DELIVERY = ContextVar("daily_delivery", default=None)


def _record_price_attempt(
    source: str, result: ProviderResult | None, end_date: str
) -> None:
    """只在实际盘后 worker 内留证；不将单次调用痕迹放入共享缓存。"""
    witness = _DAILY_DELIVERY.get()
    if witness is None:
        return
    df = result.data if result is not None else None
    dates = (
        BarsProvider._extract_df_dates(df) if isinstance(df, pd.DataFrame) else set()
    )
    witness[source] = {
        "status": result.status.value if result is not None else "unavailable",
        "requested_end": end_date,
        "last_date": max(dates, default=None),
    }


@dataclass(frozen=True)
class _IntervalCalendarFacts:
    """同一请求区间的已生效交易日历快照：区分整窗覆盖是否已证与窗内交易所级已证事实。"""

    expected_trade_dates: list[str] | None
    unverified_reason: str | None
    cal_rev: str
    proven_prev_map: dict[str, str]
    proven_open_dates: frozenset[str]


def _disk_supports(disk_cache: Any, method_name: str) -> bool:
    """仅当底层缓存类型真实实现该方法时返回 True，避免触发单测 Mock 自动属性。"""
    return disk_cache is not None and callable(
        getattr(type(disk_cache), method_name, None)
    )


def _result_source(result: ProviderResult | None) -> str:
    """把 ProviderResult 归一成日级埋点的 outcome 标签。"""
    if result is None:
        return "exception"
    source = str((result.query_info or {}).get("source") or "").strip()
    status = str(getattr(result.status, "value", result.status))
    if result.available:
        return source or status
    return f"{status}:{source}" if source else status


def _get_stockdb_provider():
    """延迟初始化 StockDBProvider，避免默认未启用时产生额外依赖。"""
    global _stockdb_provider_instance
    if _stockdb_provider_instance is None:
        from app.services.data.stockdb_provider import StockDBProvider

        _stockdb_provider_instance = StockDBProvider()
    return _stockdb_provider_instance


class BarsProvider(BaseAkshareProvider):
    """日线 / 分钟线 / 交易日历 / 指数成分股变更。"""

    _OK_DAILY_BARS_MEM_TTL_SECONDS = 4 * 60 * 60
    _DEGRADED_DAILY_BARS_MEM_TTL_SECONDS = 5 * 60
    _UNVERIFIED_DAILY_BARS_MEM_TTL_SECONDS = 60
    _UNVERIFIED_CALENDAR_MEM_TTL_SECONDS = 60
    _PRELOAD_AFFECTED_SYMBOL_SAMPLE_LIMIT = 50

    # ------------------------------------------------------------------
    # 日线落库 / DataFrame 预处理 / 交易日缺失计算
    # ------------------------------------------------------------------

    def _persist_daily_bars_to_db(
        self,
        symbol: str,
        df: pd.DataFrame | None,
        *,
        retract_derived_dates: set[str] | dict[str, str] | None = None,
        expected_cal_rev: str | None = None,
        proven_prev_map: dict[str, str] | None = None,
    ) -> bool:
        with perf.timed_call("daily_bars_persist") as timing:
            persisted = self._persist_daily_bars_to_db_impl(
                symbol,
                df,
                retract_derived_dates=retract_derived_dates,
                expected_cal_rev=expected_cal_rev,
                proven_prev_map=proven_prev_map,
            )
            timing["outcome"] = "ok" if persisted else "not_persisted"
            return persisted

    @staticmethod
    def _put_daily_bars_timed(disk_cache, *args, **kwargs):
        with perf.timed_call("daily_bars_cache_write") as timing:
            result = disk_cache.put_daily_bars(*args, **kwargs)
            timing["outcome"] = "returned"
            return result

    def _invoke_persist_daily_bars(
        self,
        symbol_6: str,
        df: pd.DataFrame,
        retract_dates: set[str] | dict[str, str] | None = None,
        *,
        expected_cal_rev: str | None = None,
        proven_prev_map: dict[str, str] | None = None,
    ) -> bool:
        if (
            getattr(self._persist_daily_bars_to_db, "__func__", None)
            is BarsProvider._persist_daily_bars_to_db
        ):
            return self._persist_daily_bars_to_db(
                symbol_6,
                df,
                retract_derived_dates=retract_dates,
                expected_cal_rev=expected_cal_rev,
                proven_prev_map=proven_prev_map,
            )
        return self._persist_daily_bars_to_db(symbol_6, df)

    def _invoke_sync_cached_daily_bars(
        self,
        symbol_frames: list[tuple[str, pd.DataFrame]],
        *,
        expected_trade_dates: list[str] | None = None,
        bar_revs: dict[str, str | None] | None = None,
        expected_cal_rev: str | None = None,
        proven_prev_map: dict[str, str] | None = None,
    ) -> None:
        if (
            getattr(self._sync_cached_daily_bars_to_db, "__func__", None)
            is BarsProvider._sync_cached_daily_bars_to_db
        ):
            self._sync_cached_daily_bars_to_db(
                symbol_frames,
                expected_trade_dates=expected_trade_dates,
                bar_revs=bar_revs,
                expected_cal_rev=expected_cal_rev,
                proven_prev_map=proven_prev_map,
            )
            return
        self._sync_cached_daily_bars_to_db(
            symbol_frames, expected_trade_dates=expected_trade_dates
        )

    def _get_calendar_lock(self) -> threading.RLock:
        lock = getattr(self._provider_cache, "_trade_calendar_lock", None)
        if lock is None:
            with _PERSIST_TRACKER_INIT_LOCK:
                lock = getattr(self._provider_cache, "_trade_calendar_lock", None)
                if lock is None:
                    lock = threading.RLock()
                    self._provider_cache._trade_calendar_lock = lock
        return lock

    def _get_calendar_state_store(
        self,
    ) -> tuple[
        threading.Lock,
        dict[str, int],
        dict[tuple[Any, ...], str],
        dict[str, tuple[str, dict[str, str], dict[str, str]]],
        dict[tuple[str, str], int],
    ]:
        lock = getattr(self._provider_cache, "_cal_state_lock", None)
        local_revs = getattr(self._provider_cache, "_cal_local_revs", None)
        entry_revs = getattr(self._provider_cache, "_cal_entry_revs", None)
        adj_pairs = getattr(self._provider_cache, "_cal_verified_adj_pairs", None)
        daily_local_revs = getattr(self._provider_cache, "_daily_local_revs", None)
        if (
            lock is None
            or local_revs is None
            or entry_revs is None
            or adj_pairs is None
            or daily_local_revs is None
        ):
            with _PERSIST_TRACKER_INIT_LOCK:
                lock = getattr(self._provider_cache, "_cal_state_lock", None)
                local_revs = getattr(self._provider_cache, "_cal_local_revs", None)
                entry_revs = getattr(self._provider_cache, "_cal_entry_revs", None)
                adj_pairs = getattr(
                    self._provider_cache, "_cal_verified_adj_pairs", None
                )
                daily_local_revs = getattr(
                    self._provider_cache, "_daily_local_revs", None
                )
                if (
                    lock is None
                    or local_revs is None
                    or entry_revs is None
                    or adj_pairs is None
                    or daily_local_revs is None
                ):
                    lock = threading.Lock()
                    local_revs = {}
                    entry_revs = {}
                    adj_pairs = {}
                    daily_local_revs = {}
                    self._provider_cache._cal_state_lock = lock
                    self._provider_cache._cal_local_revs = local_revs
                    self._provider_cache._cal_entry_revs = entry_revs
                    self._provider_cache._cal_verified_adj_pairs = adj_pairs
                    self._provider_cache._daily_local_revs = daily_local_revs
        return lock, local_revs, entry_revs, adj_pairs, daily_local_revs

    def _get_shared_gm_prev_cache_map(
        self,
    ) -> dict[str, tuple[str | None, dict[str, str], dict[str, str], frozenset[str]]]:
        lock, _, _, _, _ = self._get_calendar_state_store()
        store = getattr(self._provider_cache, "_cal_shared_gm_prev_cache", None)
        if store is None:
            with lock:
                store = getattr(self._provider_cache, "_cal_shared_gm_prev_cache", None)
                if store is None:
                    store = {}
                    self._provider_cache._cal_shared_gm_prev_cache = store
        return store

    def _get_shared_gm_prev_token(self, exchange: str = "SSE") -> str | None:
        disk_cache = self._get_disk_cache()
        if not _disk_supports(disk_cache, "get_verified_prev_trade_dates_token"):
            return None
        try:
            raw_tok = disk_cache.get_verified_prev_trade_dates_token(exchange)
            return raw_tok if isinstance(raw_tok, str) else None
        except (
            AttributeError,
            KeyError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
        ):
            return None

    def _get_shared_gm_adjacent_state_with_token(
        self, exchange: str = "SSE"
    ) -> tuple[dict[str, str], dict[str, str], frozenset[str], str | None]:
        """按交易所原子读取跨进程共享的 GM 已证相邻映射、已证开市日及其同一观察的版本令牌。"""
        disk_cache = self._get_disk_cache()
        has_state_api = _disk_supports(
            disk_cache, "get_verified_gm_calendar_state_with_token"
        )
        if not has_state_api and not _disk_supports(
            disk_cache, "get_verified_prev_trade_dates_with_token"
        ):
            return {}, {}, frozenset(), None
        lock, _, _, _, _ = self._get_calendar_state_store()
        cache_map = self._get_shared_gm_prev_cache_map()
        ex_key = str(exchange or "SSE").strip().upper() or "SSE"
        tok = self._get_shared_gm_prev_token(ex_key)
        if tok is not None:
            with lock:
                cached = cache_map.get(ex_key)
                if cached is not None and cached[0] == tok:
                    return cached[1], cached[2], cached[3], tok
            if tok == "0:0:0":
                empty_state: tuple[dict[str, str], dict[str, str], frozenset[str]] = (
                    {},
                    {},
                    frozenset(),
                )
                with lock:
                    cache_map[ex_key] = (tok, *empty_state)
                return empty_state[0], empty_state[1], empty_state[2], tok
        try:
            raw_dates: list[str] = []
            if has_state_api:
                raw_prev, raw_dates, real_tok = (
                    disk_cache.get_verified_gm_calendar_state_with_token(
                        ex_key, ttl_seconds=7 * 24 * 60 * 60
                    )
                )
            else:
                raw_prev, real_tok = (
                    disk_cache.get_verified_prev_trade_dates_with_token(
                        ex_key, ttl_seconds=7 * 24 * 60 * 60
                    )
                )
        except (
            AttributeError,
            KeyError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
        ):
            return {}, {}, frozenset(), None
        prev_map = (
            {
                str(t).strip()[:10]: str(p).strip()[:10]
                for t, p in raw_prev.items()
                if isinstance(t, str)
                and isinstance(p, str)
                and len(t.strip()) >= 10
                and len(p.strip()) >= 10
                and str(p).strip()[:10] < str(t).strip()[:10]
            }
            if isinstance(raw_prev, dict)
            else {}
        )
        next_map: dict[str, str] = {}
        for target_d, prev_d in sorted(prev_map.items()):
            next_map.setdefault(prev_d, target_d)
        extra_dates = (
            {
                str(d).strip()[:10]
                for d in raw_dates
                if isinstance(d, str) and len(d.strip()) >= 10
            }
            if isinstance(raw_dates, (list, tuple, set, frozenset))
            else set()
        )
        date_set = (
            frozenset(prev_map.keys())
            | frozenset(prev_map.values())
            | frozenset(extra_dates)
        )
        norm_tok = real_tok if isinstance(real_tok, str) else None
        with lock:
            cache_map[ex_key] = (norm_tok, prev_map, next_map, date_set)
        return prev_map, next_map, date_set, norm_tok

    def _get_shared_gm_adjacent_state(
        self, exchange: str = "SSE"
    ) -> tuple[dict[str, str], dict[str, str], frozenset[str]]:
        """按交易所读取跨进程共享的 GM 已证前一交易日映射（按版本令牌 O(1) 复用）。"""
        prev_map, next_map, date_set, _ = self._get_shared_gm_adjacent_state_with_token(
            exchange
        )
        return prev_map, next_map, date_set

    def _get_shared_gm_prev_trade_date(
        self,
        anchor_date: str,
        *,
        direction: int = -1,
        exchange: str = "SSE",
    ) -> str | None:
        anchor = self._normalize_date_str(anchor_date)
        prev_map, next_map, _ = self._get_shared_gm_adjacent_state(exchange)
        if direction < 0:
            cand = prev_map.get(anchor)
            return cand if cand and cand < anchor else None
        if direction > 0:
            cand = next_map.get(anchor)
            return cand if cand and cand > anchor else None
        return None

    def _allocate_shared_gm_obs_seq(self, exchange: str = "SSE") -> int | None:
        """在发 GM 日历慢请求前分配跨进程单调观察序号。"""
        disk_cache = self._get_disk_cache()
        if not _disk_supports(disk_cache, "allocate_verified_prev_obs_seq"):
            return None
        try:
            seq = disk_cache.allocate_verified_prev_obs_seq(exchange)
            return int(seq) if seq is not None and int(seq) > 0 else None
        except (
            AttributeError,
            KeyError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
        ):
            return None

    def _resolve_shared_primary_prev_trade_date(
        self,
        anchor_date: str,
        *,
        direction: int = -1,
        exchange: str = "SSE",
    ) -> str | None:
        """返回目标交易日的交易所级完整主源相邻证明；若单测覆盖了日历桩则返回 None。"""
        custom_expected = (
            getattr(self._get_expected_trade_dates, "__func__", None)
            is not BarsProvider._get_expected_trade_dates
        )
        if custom_expected:
            return None
        return self._get_shared_gm_prev_trade_date(
            anchor_date, direction=direction, exchange=exchange
        )

    @staticmethod
    def _find_shared_gm_extra_dates_in_gaps(
        candidate_dates: list[str],
        prev_map: dict[str, str],
        *,
        window_start: str | None = None,
        window_end: str | None = None,
    ) -> list[str]:
        """检查已排序候选次源日历在检验窗口内是否包含落入主源已证无交易间隔 (prev, target) 的多余日期。"""
        if not candidate_dates or not prev_map:
            return []
        cand_lo = candidate_dates[0]
        cand_hi = candidate_dates[-1]
        win_lo = max(cand_lo, window_start) if window_start is not None else cand_lo
        win_hi = min(cand_hi, window_end) if window_end is not None else cand_hi
        if win_lo > win_hi:
            return []
        extras: set[str] = set()
        for target_d, prev_d in prev_map.items():
            if prev_d >= win_hi or target_d <= win_lo:
                continue
            idx = bisect_right(candidate_dates, prev_d)
            while idx < len(candidate_dates) and candidate_dates[idx] < target_d:
                day = candidate_dates[idx]
                if win_lo <= day <= win_hi:
                    extras.add(day)
                idx += 1
        return sorted(extras)

    @staticmethod
    def _resolve_exact_shared_gm_range_from_state(
        req_sd: str,
        req_ed: str,
        prev_map: dict[str, str],
        date_set: frozenset[str],
        *,
        allow_chain: bool = False,
    ) -> list[str] | None:
        """从单次原子读取的共享 GM 相邻映射中还原严格可证区间 [req_sd, req_ed]。"""
        if not date_set:
            return None
        if req_sd == req_ed:
            if req_sd in date_set:
                return [req_sd]
            if any(p < req_sd < t for t, p in prev_map.items()):
                return []
            return None
        if not allow_chain or req_sd > req_ed:
            return None

        right_anchor: str | None = None
        if req_ed in date_set:
            right_anchor = req_ed
        else:
            for target_d, prev_d in prev_map.items():
                if prev_d < req_ed < target_d:
                    right_anchor = target_d
                    break
        if right_anchor is None:
            return None

        collected: list[str] = []
        seen: set[str] = set()
        cur = right_anchor
        while True:
            if cur in seen:
                return None
            seen.add(cur)
            if req_sd <= cur <= req_ed:
                collected.append(cur)
            if cur <= req_sd:
                break
            nxt = prev_map.get(cur)
            if not nxt or nxt >= cur:
                return None
            cur = nxt
        collected.reverse()
        return collected

    def _resolve_exact_shared_gm_range(
        self,
        req_sd: str,
        req_ed: str,
        *,
        exchange: str = "SSE",
        allow_chain: bool = False,
    ) -> list[str] | None:
        """仅当跨进程 GM 已证相邻映射能够严格证明请求区间 [req_sd, req_ed] 时返回确切序列。

        - 单日（req_sd == req_ed）：若该日为已证交易日返回 [req_sd]；若落入某对已证相邻间隔
          (prev, target) 内返回 []（已证休市）；否则返回 None。
        - 多日（allow_chain=True 且 req_sd < req_ed）：仅当右端落在已证交易日或已证间隔内、
          且沿 prev_map 逐段相连直至覆盖 req_sd（或跨过 req_sd 的已证相邻对）时还原确切序列；
          不相连或超出证明端点一律返回 None，绝不由远端端点猜全。
        """
        prev_map, _, date_set = self._get_shared_gm_adjacent_state(exchange)
        return self._resolve_exact_shared_gm_range_from_state(
            req_sd, req_ed, prev_map, date_set, allow_chain=allow_chain
        )

    def _publish_shared_gm_adjacent_pairs(
        self,
        dates: list[str],
        *,
        exchange: str = "SSE",
        obs_seq: int | None = None,
    ) -> tuple[dict[str, str], bool, bool, str | None]:
        """对任意非空主源 GM 回包（单日、局部残段或完整覆盖）按观察序号统一原子发布并裁决冲突。

        单日仅提交该日开市事实（``pairs={}``），不猜前日/后日；多日片段提交其实际首尾内的相邻关系。
        返回 ``(committed_map, business_written, stale_rejected, committed_gm_token)``。
        """
        if not dates:
            return {}, False, False, None
        disk_cache = self._get_disk_cache()
        if not _disk_supports(disk_cache, "merge_verified_prev_trade_dates"):
            return {}, False, False, None
        pairs = {
            dates[idx]: dates[idx - 1]
            for idx in range(1, len(dates))
            if dates[idx - 1] and dates[idx] and dates[idx - 1] < dates[idx]
        }
        ex_key = str(exchange or "SSE").strip().upper() or "SSE"
        merged: dict[str, str] = {}
        wrote = False
        stale_rejected = False
        committed_gm_tok: str | None = None
        try:
            try:
                merged, wrote = disk_cache.merge_verified_prev_trade_dates(
                    ex_key,
                    pairs,
                    covered_dates=dates,
                    obs_seq=obs_seq,
                    ttl_seconds=7 * 24 * 60 * 60,
                    max_entries=512,
                )
            except TypeError:
                merged, wrote = disk_cache.merge_verified_prev_trade_dates(
                    ex_key,
                    pairs,
                    covered_dates=dates,
                    ttl_seconds=7 * 24 * 60 * 60,
                    max_entries=512,
                )
            if _disk_supports(disk_cache, "consume_last_verified_prev_stale_rejected"):
                stale_rejected = bool(
                    disk_cache.consume_last_verified_prev_stale_rejected(ex_key)
                )
            if _disk_supports(disk_cache, "consume_last_verified_prev_merge_token"):
                raw_tok = disk_cache.consume_last_verified_prev_merge_token(ex_key)
                if isinstance(raw_tok, str):
                    committed_gm_tok = raw_tok
        except (
            AttributeError,
            KeyError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
        ):
            logger.debug(
                "发布跨进程 GM 相邻交易日映射失败 | exchange=%s",
                ex_key,
                exc_info=True,
            )
            return {}, False, False, None
        lock, _, _, _, _ = self._get_calendar_state_store()
        cache_map = self._get_shared_gm_prev_cache_map()
        with lock:
            cache_map.pop(ex_key, None)
        return merged, wrote, stale_rejected, committed_gm_tok

    def _get_static_cal_token(self, exchange: str = "SSE") -> str | None:
        disk_cache = self._get_disk_cache()
        if not _disk_supports(disk_cache, "get_static_token"):
            return None
        try:
            raw_tok = disk_cache.get_static_token(f"trade_calendar_{exchange}")
            return raw_tok if isinstance(raw_tok, str) else None
        except (
            AttributeError,
            KeyError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
        ):
            return None

    def _compose_calendar_rev(
        self,
        exchange: str,
        disk_token: str | None,
        *,
        gm_prev_token: str | None = None,
        resolve_gm_prev: bool = True,
    ) -> str:
        lock, local_revs, _, _, _ = self._get_calendar_state_store()
        with lock:
            local_rev = local_revs.get(exchange, 0)
        parts = [f"local:{local_rev}"]
        if isinstance(disk_token, str):
            parts.append(f"redis:{disk_token}")
        eff_gm_tok = (
            self._get_shared_gm_prev_token(exchange)
            if (gm_prev_token is None and resolve_gm_prev)
            else gm_prev_token
        )
        if isinstance(eff_gm_tok, str) and eff_gm_tok != "0:0:0":
            parts.append(f"gmprev:{eff_gm_tok}")
        return "|".join(parts)

    def _get_calendar_revision(self, exchange: str = "SSE") -> str:
        disk_token = self._get_static_cal_token(exchange)
        gm_prev_token = self._get_shared_gm_prev_token(exchange)
        return self._compose_calendar_rev(
            exchange,
            disk_token,
            gm_prev_token=gm_prev_token,
            resolve_gm_prev=False,
        )

    def _bump_local_calendar_rev(self, exchange: str = "SSE") -> None:
        lock, local_revs, _, _, _ = self._get_calendar_state_store()
        with lock:
            local_revs[exchange] = local_revs.get(exchange, 0) + 1

    def _compose_daily_bars_rev(
        self, symbol_6: str, adjust: str, disk_token: str | None
    ) -> str:
        lock, _, _, _, daily_local_revs = self._get_calendar_state_store()
        with lock:
            local_rev = daily_local_revs.get((symbol_6, adjust), 0)
        if isinstance(disk_token, str):
            return f"local:{local_rev}|redis:{disk_token}"
        return f"local:{local_rev}"

    def _get_daily_bars_revision(
        self,
        symbol_6: str,
        adjust: str,
        *,
        precomputed_disk_token: str | None = None,
    ) -> str:
        disk_token = precomputed_disk_token
        if disk_token is None:
            disk_cache = self._get_disk_cache()
            if _disk_supports(disk_cache, "get_daily_bars_token"):
                try:
                    raw_tok = disk_cache.get_daily_bars_token(symbol_6, adjust)
                    if isinstance(raw_tok, str):
                        disk_token = raw_tok
                except (
                    AttributeError,
                    KeyError,
                    OSError,
                    RuntimeError,
                    TypeError,
                    ValueError,
                ):
                    disk_token = None
        return self._compose_daily_bars_rev(symbol_6, adjust, disk_token)

    def _bump_local_daily_bars_rev(self, symbol_6: str, adjust: str) -> None:
        lock, _, _, _, daily_local_revs = self._get_calendar_state_store()
        with lock:
            key = (symbol_6, adjust)
            daily_local_revs[key] = daily_local_revs.get(key, 0) + 1

    @staticmethod
    def _parse_calendar_rev_tokens(
        cal_rev: str | None,
    ) -> tuple[str | None, str | None]:
        """从复合日历版本串解析共享静态日历与 GM 相邻映射的版本令牌。"""
        if not isinstance(cal_rev, str) or not cal_rev:
            return None, None
        static_tok: str | None = None
        gm_tok: str | None = None
        has_redis = False
        for part in cal_rev.split("|"):
            if part.startswith("redis:"):
                static_tok = part[len("redis:") :]
                has_redis = True
            elif part.startswith("gmprev:"):
                gm_tok = part[len("gmprev:") :]
        if has_redis and gm_tok is None:
            gm_tok = "0:0:0"
        return static_tok, gm_tok

    @staticmethod
    def _compose_daily_cache_tag(cal_rev: str, bar_rev: str) -> str:
        return f"{cal_rev}||bar:{bar_rev}"

    def _get_daily_bars_partial_raw_with_bar_rev(
        self,
        symbol_6: str,
        req_sd: str,
        req_ed: str,
        adjust: str,
    ) -> tuple[pd.DataFrame, str]:
        """原子读取区间共享日线缓存（仅按起止日期裁剪、未按日历过滤）及其发布版本凭据。"""
        disk_cache = self._get_disk_cache()
        if _disk_supports(disk_cache, "get_daily_bars_partial_with_token"):
            try:
                with perf.timed_call("daily_bars_cache_read") as timing:
                    raw_df, raw_tok = disk_cache.get_daily_bars_partial_with_token(
                        symbol_6, req_sd, req_ed, adjust
                    )
                    timing["outcome"] = (
                        "rows"
                        if isinstance(raw_df, pd.DataFrame) and not raw_df.empty
                        else "empty"
                    )
                if (raw_df is None or isinstance(raw_df, pd.DataFrame)) and isinstance(
                    raw_tok, str
                ):
                    return (
                        self._finalize_daily_bars_df(raw_df, req_sd, req_ed),
                        self._compose_daily_bars_rev(symbol_6, adjust, raw_tok),
                    )
            except (
                AttributeError,
                KeyError,
                OSError,
                RuntimeError,
                TypeError,
                ValueError,
            ):
                pass
        with perf.timed_call("daily_bars_cache_read") as timing:
            raw_df = disk_cache.get_daily_bars_partial(symbol_6, req_sd, req_ed, adjust)
            timing["outcome"] = (
                "rows"
                if isinstance(raw_df, pd.DataFrame) and not raw_df.empty
                else "empty"
            )
        return (
            self._finalize_daily_bars_df(raw_df, req_sd, req_ed),
            self._get_daily_bars_revision(symbol_6, adjust),
        )

    def _get_daily_bars_partial_with_bar_rev(
        self,
        symbol_6: str,
        req_sd: str,
        req_ed: str,
        adjust: str,
        *,
        expected_trade_dates: list[str] | None = None,
        proven_prev_map: dict[str, str] | None = None,
    ) -> tuple[pd.DataFrame, str]:
        """原子读取区间共享日线缓存及其同一时刻的发布版本凭据，并按已生效日历事实过滤。"""
        raw_df, bar_rev = self._get_daily_bars_partial_raw_with_bar_rev(
            symbol_6, req_sd, req_ed, adjust
        )
        return (
            self._finalize_daily_bars_df(
                raw_df,
                req_sd,
                req_ed,
                expected_trade_dates=expected_trade_dates,
                proven_prev_map=proven_prev_map,
            ),
            bar_rev,
        )

    def _get_rev_tagged_cache(
        self, cache_key: tuple[Any, ...], cur_rev: str
    ) -> ProviderResult | None:
        lock, _, entry_revs, _, _ = self._get_calendar_state_store()
        with lock:
            cached = self._get_cache(cache_key)
            if cached is None:
                entry_revs.pop(cache_key, None)
                return None
            stored_rev = entry_revs.get(cache_key)
            if stored_rev is not None and stored_rev != cur_rev:
                entry_revs.pop(cache_key, None)
                self._cache.pop(cache_key, None)
                return None
            return cached

    def _set_rev_tagged_cache(
        self,
        cache_key: tuple[Any, ...],
        *,
        ttl_seconds: int,
        result: ProviderResult,
        cal_rev: str,
    ) -> None:
        lock, _, entry_revs, _, _ = self._get_calendar_state_store()
        with lock:
            self._set_cache(cache_key, ttl_seconds=ttl_seconds, result=result)
            entry_revs[cache_key] = cal_rev

    def _get_gm_positive_dates_map(self) -> dict[str, set[str]]:
        gm_pos = getattr(self._provider_cache, "_cal_gm_positive_dates", None)
        if gm_pos is None:
            with _PERSIST_TRACKER_INIT_LOCK:
                gm_pos = getattr(self._provider_cache, "_cal_gm_positive_dates", None)
                if gm_pos is None:
                    gm_pos = {}
                    self._provider_cache._cal_gm_positive_dates = gm_pos
        return gm_pos

    def _get_gm_positive_trade_dates(self, exchange: str = "SSE") -> set[str]:
        lock, _, _, _, _ = self._get_calendar_state_store()
        gm_pos = self._get_gm_positive_dates_map()
        with lock:
            return set(gm_pos.get(exchange) or ())

    def _prune_local_gm_positive_dates_against_gaps(
        self,
        shared_prev_map: dict[str, str],
        *,
        exchange: str = "SSE",
    ) -> None:
        """清除本进程旧 _cal_gm_pos 中已被最新共享主源休市空隙 (prev, target) 证伪的日期。"""
        if not shared_prev_map:
            return
        lock, _, _, _, _ = self._get_calendar_state_store()
        gm_pos = self._get_gm_positive_dates_map()
        with lock:
            pos_set = gm_pos.get(exchange)
            if not pos_set:
                return
            refuted = {
                d
                for d in pos_set
                if any(ep < d < et for et, ep in shared_prev_map.items())
            }
            if refuted:
                pos_set.difference_update(refuted)

    @staticmethod
    def _date_in_sorted(sorted_dates: list[str], target: str) -> bool:
        idx = bisect_left(sorted_dates, target)
        return idx < len(sorted_dates) and sorted_dates[idx] == target

    @staticmethod
    def _slice_dates_with_neighbors(
        sorted_dates: list[str], req_sd: str, req_ed: str
    ) -> list[str]:
        """仅截取与请求区间 [req_sd, req_ed] 及其左右各 1 个紧邻边界日相关的日期切片（O(log N)）。"""
        if not sorted_dates:
            return []
        lo = max(0, bisect_left(sorted_dates, req_sd) - 1)
        hi = min(len(sorted_dates), bisect_right(sorted_dates, req_ed) + 1)
        return sorted_dates[lo:hi]

    @staticmethod
    def _find_gm_contradicted_missing_dates(
        candidate_dates: list[str],
        gm_positive: set[str] | list[str],
        *,
        window_start: str | None = None,
        window_end: str | None = None,
    ) -> list[str]:
        """检查候选次源日历在目标检验窗口内是否遗漏主源已证实的正向交易日（O(|gm| log N)）。

        指定 ``window_start`` / ``window_end`` 时仅检验落入该窗口且位于候选覆盖首尾内的矛盾日期，
        避免区间外历史缺日误伤当前已覆盖且无矛盾的近期窗口。
        """
        if not candidate_dates or not gm_positive:
            return []
        lo = candidate_dates[0]
        hi = candidate_dates[-1]
        if window_start is not None and window_start > lo:
            lo = window_start
        if window_end is not None and window_end < hi:
            hi = window_end
        if lo > hi:
            return []
        return sorted(
            d
            for d in gm_positive
            if lo <= d <= hi and not BarsProvider._date_in_sorted(candidate_dates, d)
        )

    def _record_gm_positive_trade_dates(
        self, gm_dates: list[str], *, exchange: str = "SSE"
    ) -> bool:
        """登记主源 GM 返回的正面交易日证据，并即时清除本进程内被其证伪的次源缓存与相邻对。

        返回是否检测到矛盾并递增了本进程局部日历版本（不改写 Redis 静态键）。
        """
        if not gm_dates:
            return False
        lock, local_revs, entry_revs, adj_pairs, _ = self._get_calendar_state_store()
        gm_pos = self._get_gm_positive_dates_map()
        with lock:
            pos_set = gm_pos.setdefault(exchange, set())
            pos_set.update(gm_dates)
            pos_sorted = sorted(pos_set)
            contradicted = False

            existing_adj = adj_pairs.get(exchange)
            if existing_adj is not None:
                _, prev_to_next, next_to_prev = existing_adj
                stale_pairs: list[tuple[str, str]] = []
                for a, b in prev_to_next.items():
                    idx = bisect_right(pos_sorted, a)
                    if idx < len(pos_sorted) and pos_sorted[idx] < b:
                        stale_pairs.append((a, b))
                if stale_pairs:
                    for a, b in stale_pairs:
                        prev_to_next.pop(a, None)
                        if next_to_prev.get(b) == a:
                            next_to_prev.pop(b, None)
                    contradicted = True

            stale_keys: list[tuple[Any, ...]] = []
            for ckey, entry in list(self._cache.items()):
                if not (
                    isinstance(ckey, tuple)
                    and len(ckey) == 4
                    and ckey[0] == "trade_calendar"
                    and ckey[3] == exchange
                ):
                    continue
                res = (
                    entry[1]
                    if isinstance(entry, tuple) and len(entry) >= 2
                    else None
                )
                if not isinstance(res, ProviderResult) or not isinstance(
                    res.data, list
                ):
                    continue
                if (res.query_info or {}).get("source") == "gm_provider":
                    continue
                c_sd, c_ed = str(ckey[1]), str(ckey[2])
                c_dates = {str(d).strip()[:10] for d in res.data if d}
                lo_i = bisect_left(pos_sorted, c_sd)
                hi_i = bisect_right(pos_sorted, c_ed)
                if any(d not in c_dates for d in pos_sorted[lo_i:hi_i]):
                    stale_keys.append(ckey)
            if stale_keys:
                for ckey in stale_keys:
                    self._cache.pop(ckey, None)
                    entry_revs.pop(ckey, None)
                contradicted = True

            if contradicted:
                local_revs[exchange] = local_revs.get(exchange, 0) + 1
            return contradicted

    def _record_verified_adjacent_trade_pairs(
        self,
        dates: list[str],
        cal_rev: str,
        *,
        exchange: str = "SSE",
        primary: bool = False,
    ) -> None:
        """按日期哈希索引 O(1) 登记已证实相邻交易日对，禁止同一版本同时承认矛盾前/后邻。"""
        if len(dates) < 2:
            return
        lock, _, _, adj_pairs, _ = self._get_calendar_state_store()
        gm_pos = self._get_gm_positive_dates_map()
        with lock:
            pos_set = gm_pos.get(exchange)
            pos_sorted = sorted(pos_set) if pos_set else []
            existing = adj_pairs.get(exchange)
            if existing is None or existing[0] != cal_rev:
                prev_to_next: dict[str, str] = {}
                next_to_prev: dict[str, str] = {}
            else:
                prev_to_next = existing[1]
                next_to_prev = existing[2]

            for idx in range(1, len(dates)):
                prev_d = dates[idx - 1]
                next_d = dates[idx]
                if not prev_d or not next_d or prev_d >= next_d:
                    continue
                if not primary:
                    if pos_sorted:
                        p_idx = bisect_right(pos_sorted, prev_d)
                        if p_idx < len(pos_sorted) and pos_sorted[p_idx] < next_d:
                            continue
                    ex_prev = next_to_prev.get(next_d)
                    if ex_prev is not None and ex_prev > prev_d:
                        continue
                    ex_next = prev_to_next.get(prev_d)
                    if ex_next is not None and ex_next < next_d:
                        continue
                    if ex_prev == prev_d and ex_next == next_d:
                        continue
                    if (
                        ex_prev is not None
                        and ex_prev != prev_d
                        and prev_to_next.get(ex_prev) == next_d
                    ):
                        prev_to_next.pop(ex_prev, None)
                    if (
                        ex_next is not None
                        and ex_next != next_d
                        and next_to_prev.get(ex_next) == prev_d
                    ):
                        next_to_prev.pop(ex_next, None)
                    prev_to_next[prev_d] = next_d
                    next_to_prev[next_d] = prev_d
                else:
                    ex_prev = next_to_prev.get(next_d)
                    if (
                        ex_prev is not None
                        and ex_prev != prev_d
                        and prev_to_next.get(ex_prev) == next_d
                    ):
                        prev_to_next.pop(ex_prev, None)
                    ex_next = prev_to_next.get(prev_d)
                    if (
                        ex_next is not None
                        and ex_next != next_d
                        and next_to_prev.get(ex_next) == prev_d
                    ):
                        next_to_prev.pop(ex_next, None)
                    spanning = [
                        (x, y)
                        for x, y in prev_to_next.items()
                        if (x < prev_d < y) or (x < next_d < y)
                    ]
                    for x, y in spanning:
                        prev_to_next.pop(x, None)
                        if next_to_prev.get(y) == x:
                            next_to_prev.pop(y, None)
                    prev_to_next[prev_d] = next_d
                    next_to_prev[next_d] = prev_d
            adj_pairs[exchange] = (cal_rev, prev_to_next, next_to_prev)

    def _has_verified_adjacent_pair(
        self,
        prev_td: str,
        next_td: str,
        *,
        exchange: str = "SSE",
    ) -> bool:
        cur_rev = self._get_calendar_revision(exchange)
        lock, _, _, adj_pairs, _ = self._get_calendar_state_store()
        with lock:
            existing = adj_pairs.get(exchange)
            if existing is not None:
                if existing[0] != cur_rev:
                    adj_pairs.pop(exchange, None)
                elif existing[1].get(prev_td) == next_td:
                    return True
        return (
            self._get_shared_gm_prev_trade_date(
                next_td, direction=-1, exchange=exchange
            )
            == prev_td
        )

    def _get_persisted_daily_tracker(
        self,
    ) -> tuple[
        threading.Lock,
        dict[str, set[str]],
        dict[str, set[str]],
        dict[str, set[str]],
    ]:
        lock = getattr(self._provider_cache, "_daily_persisted_lock", None)
        dates_map = getattr(self._provider_cache, "_daily_persisted_dates", None)
        derived_map = getattr(self._provider_cache, "_daily_derived_dates", None)
        null_map = getattr(self._provider_cache, "_daily_retracted_null_dates", None)
        if (
            lock is None
            or dates_map is None
            or derived_map is None
            or null_map is None
        ):
            with _PERSIST_TRACKER_INIT_LOCK:
                lock = getattr(self._provider_cache, "_daily_persisted_lock", None)
                dates_map = getattr(
                    self._provider_cache, "_daily_persisted_dates", None
                )
                derived_map = getattr(
                    self._provider_cache, "_daily_derived_dates", None
                )
                null_map = getattr(
                    self._provider_cache, "_daily_retracted_null_dates", None
                )
                if (
                    lock is None
                    or dates_map is None
                    or derived_map is None
                    or null_map is None
                ):
                    lock = threading.Lock()
                    dates_map = {}
                    derived_map = {}
                    null_map = {}
                    self._provider_cache._daily_persisted_lock = lock
                    self._provider_cache._daily_persisted_dates = dates_map
                    self._provider_cache._daily_derived_dates = derived_map
                    self._provider_cache._daily_retracted_null_dates = null_map
        return lock, dates_map, derived_map, null_map

    def _get_persisted_daily_revs_map(self) -> dict[str, dict[str, str]]:
        revs_map = getattr(self._provider_cache, "_daily_persisted_revs", None)
        if revs_map is None:
            with _PERSIST_TRACKER_INIT_LOCK:
                revs_map = getattr(self._provider_cache, "_daily_persisted_revs", None)
                if revs_map is None:
                    revs_map = {}
                    self._provider_cache._daily_persisted_revs = revs_map
        return revs_map

    @staticmethod
    def _unsupported_derived_prev_map(
        df: pd.DataFrame | None,
        expected_trade_dates: list[str] | None,
        *,
        proven_prev_map: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """返回 {trade_date: missing_prev_expected_trade_date}，供原子校验前日确缺时撤销旧派生。"""
        if (
            not settings.daily_bars_derive_derived_fields_enabled
            or (expected_trade_dates is None and not proven_prev_map)
            or df is None
            or df.empty
        ):
            return {}
        col = "__bt_date_key" if "__bt_date_key" in df.columns else "date"
        if col not in df.columns:
            return {}
        actual_dates = BarsProvider._extract_df_dates(df)
        if not actual_dates:
            return {}
        trade_pos = (
            {d: idx for idx, d in enumerate(expected_trade_dates)}
            if expected_trade_dates is not None
            else {}
        )
        pmap = proven_prev_map or {}
        unsupported: dict[str, str] = {}
        for _, row in df.iterrows():
            td = str(row.get(col) or "").strip()[:10]
            if not td:
                continue
            prev_expected: str | None = None
            if expected_trade_dates is not None:
                pos = trade_pos.get(td)
                if pos is not None and pos > 0:
                    prev_expected = expected_trade_dates[pos - 1]
            elif td in pmap:
                prev_expected = pmap[td]
            if not prev_expected or prev_expected in actual_dates:
                continue
            has_auth_derived = any(
                c in df.columns and pd.notna(row.get(c))
                for c in ("pct_change", "amplitude", "change")
            )
            if not has_auth_derived:
                unsupported[td] = prev_expected
        return unsupported

    @staticmethod
    def _unsupported_derived_dates(
        df: pd.DataFrame | None,
        expected_trade_dates: list[str] | None,
        *,
        proven_prev_map: dict[str, str] | None = None,
    ) -> set[str]:
        """返回本次请求内因已证实交易日历缺前一日且无权威自带派生值、须撤销旧单日派生的日期。"""
        return set(
            BarsProvider._unsupported_derived_prev_map(
                df, expected_trade_dates, proven_prev_map=proven_prev_map
            ).keys()
        )

    @staticmethod
    def _extract_df_dates(df: pd.DataFrame | None) -> set[str]:
        if df is None or df.empty:
            return set()
        col = "__bt_date_key" if "__bt_date_key" in df.columns else "date"
        if col not in df.columns:
            return set()
        return {
            str(v).strip()[:10]
            for v in df[col].tolist()
            if v is not None and str(v).strip()
        }

    @staticmethod
    def _extract_derived_dates(df: pd.DataFrame | None) -> set[str]:
        if df is None or df.empty:
            return set()
        col = "__bt_date_key" if "__bt_date_key" in df.columns else "date"
        if col not in df.columns or "pct_change" not in df.columns:
            return set()
        has_change = "change" in df.columns
        derived: set[str] = set()
        for _, row in df.iterrows():
            td = str(row.get(col) or "").strip()[:10]
            if not td:
                continue
            if pd.notna(row.get("pct_change")) and (
                not has_change or pd.notna(row.get("change"))
            ):
                derived.add(td)
        return derived

    @staticmethod
    def _required_derived_dates(
        df: pd.DataFrame | None,
        expected_trade_dates: list[str] | None,
        *,
        proven_prev_map: dict[str, str] | None = None,
    ) -> set[str]:
        if not settings.daily_bars_derive_derived_fields_enabled:
            return set()
        ordered_dates = sorted(BarsProvider._extract_df_dates(df))
        if len(ordered_dates) < 2:
            return set()
        required: set[str] = set()
        if expected_trade_dates is not None:
            trade_pos = {d: idx for idx, d in enumerate(expected_trade_dates)}
            for idx in range(1, len(ordered_dates)):
                prev_pos = trade_pos.get(ordered_dates[idx - 1])
                curr_pos = trade_pos.get(ordered_dates[idx])
                if (
                    prev_pos is not None
                    and curr_pos is not None
                    and curr_pos == prev_pos + 1
                ):
                    required.add(ordered_dates[idx])
        else:
            pmap = proven_prev_map or {}
            for idx in range(1, len(ordered_dates)):
                prev_d = ordered_dates[idx - 1]
                curr_d = ordered_dates[idx]
                if curr_d in pmap:
                    if pmap[curr_d] == prev_d:
                        required.add(curr_d)
                    continue
                try:
                    if (
                        date.fromisoformat(curr_d) - date.fromisoformat(prev_d)
                    ).days == 1:
                        required.add(curr_d)
                except ValueError:
                    pass
        return required

    def _frame_already_persisted(
        self,
        symbol_6: str,
        df: pd.DataFrame | None,
        expected_trade_dates: list[str] | None = None,
        *,
        bar_rev: str | None = None,
        proven_prev_map: dict[str, str] | None = None,
    ) -> bool:
        df_dates = self._extract_df_dates(df)
        if not df_dates:
            return True
        req_derived = self._required_derived_dates(
            df, expected_trade_dates, proven_prev_map=proven_prev_map
        )
        unsupported = self._unsupported_derived_dates(
            df, expected_trade_dates, proven_prev_map=proven_prev_map
        )
        lock, dates_map, derived_map, null_map = self._get_persisted_daily_tracker()
        revs_map = self._get_persisted_daily_revs_map()
        with lock:
            known_dates = dates_map.get(symbol_6)
            if known_dates is None or not df_dates.issubset(known_dates):
                return False
            if bar_rev is not None:
                known_revs = revs_map.get(symbol_6)
                if known_revs is None or any(
                    known_revs.get(d) != bar_rev for d in df_dates
                ):
                    return False
            if req_derived:
                known_derived = derived_map.get(symbol_6)
                if known_derived is None or not req_derived.issubset(known_derived):
                    return False
            if unsupported:
                known_null = null_map.get(symbol_6)
                if known_null is None or not unsupported.issubset(known_null):
                    return False
            return True

    def _mark_dates_persisted(
        self,
        symbol_6: str,
        dates: set[str],
        derived_dates: set[str] | None = None,
        retracted_dates: set[str] | None = None,
        *,
        bar_rev: str | None = None,
    ) -> None:
        if not dates and not derived_dates and not retracted_dates:
            return
        lock, dates_map, derived_map, null_map = self._get_persisted_daily_tracker()
        revs_map = self._get_persisted_daily_revs_map()
        with lock:
            if dates:
                dates_map.setdefault(symbol_6, set()).update(dates)
                if bar_rev is not None:
                    sym_revs = revs_map.setdefault(symbol_6, {})
                    for d in dates:
                        sym_revs[d] = bar_rev
            if derived_dates:
                derived_map.setdefault(symbol_6, set()).update(derived_dates)
                known_null = null_map.get(symbol_6)
                if known_null:
                    known_null.difference_update(derived_dates)
            if retracted_dates:
                null_map.setdefault(symbol_6, set()).update(retracted_dates)
                known_derived = derived_map.get(symbol_6)
                if known_derived:
                    known_derived.difference_update(retracted_dates)

    @staticmethod
    def _query_existing_db_rows(
        symbols: list[str], start_date: str, end_date: str
    ) -> dict[str, dict[str, tuple[Any, ...]]] | None:
        unique_symbols = sorted({str(s).strip() for s in symbols if str(s).strip()})
        if not unique_symbols:
            return {}
        stmt = text(
            """
            SELECT symbol, trade_date, pct_change, amplitude, change,
                   open, high, low, close, volume, amount, turnover_rate
            FROM daily_bars
            WHERE symbol IN :symbols
              AND trade_date >= :start_date
              AND trade_date <= :end_date
            """
        ).bindparams(bindparam("symbols", expanding=True))
        existing: dict[str, dict[str, tuple[Any, ...]]] = {
            s: {} for s in unique_symbols
        }
        db = SessionLocal()
        try:
            chunk_size = 500
            for offset in range(0, len(unique_symbols), chunk_size):
                chunk = unique_symbols[offset : offset + chunk_size]
                rows = db.execute(
                    stmt,
                    {
                        "symbols": chunk,
                        "start_date": start_date,
                        "end_date": end_date,
                    },
                ).all()
                for (
                    sym,
                    td,
                    pct_change,
                    amplitude,
                    change,
                    open_val,
                    high_val,
                    low_val,
                    close_val,
                    volume_val,
                    amount_val,
                    turnover_val,
                ) in rows:
                    sym_str = str(sym).strip()
                    td_str = str(td)[:10]
                    if sym_str and td_str:
                        existing.setdefault(sym_str, {})[td_str] = (
                            None if pct_change is None else float(pct_change),
                            None if amplitude is None else float(amplitude),
                            None if change is None else float(change),
                            None if open_val is None else float(open_val),
                            None if high_val is None else float(high_val),
                            None if low_val is None else float(low_val),
                            None if close_val is None else float(close_val),
                            None if volume_val is None else int(float(volume_val)),
                            None if amount_val is None else float(amount_val),
                            None if turnover_val is None else float(turnover_val),
                        )
            return existing
        except Exception:
            db.rollback()
            logger.debug("daily_bars 已有记录查询失败", exc_info=True)
            return None
        finally:
            db.close()

    def _prepare_persist_daily_bars_df(
        self,
        df: pd.DataFrame | None,
        *,
        expected_trade_dates: list[str] | None = None,
        proven_prev_map: dict[str, str] | None = None,
    ) -> pd.DataFrame:
        prepared = self._prepare_daily_bars_df(df)
        if prepared.empty:
            return prepared
        if settings.daily_bars_derive_derived_fields_enabled:
            prepared = self._derive_derived_daily_fields(
                prepared,
                expected_trade_dates=expected_trade_dates,
                proven_prev_map=proven_prev_map,
            )
        return prepared

    def _select_sync_persist_df(
        self,
        df: pd.DataFrame,
        existing_rows: dict[str, tuple[Any, ...]],
        *,
        expected_trade_dates: list[str] | None = None,
        proven_prev_map: dict[str, str] | None = None,
    ) -> pd.DataFrame:
        prepared = self._prepare_persist_daily_bars_df(
            df,
            expected_trade_dates=expected_trade_dates,
            proven_prev_map=proven_prev_map,
        )
        if prepared.empty or "__bt_date_key" not in prepared.columns:
            return pd.DataFrame()
        ordered = (
            prepared.drop_duplicates(subset=["__bt_date_key"], keep="last")
            .sort_values("__bt_date_key")
            .reset_index(drop=True)
        )
        ordered_dates = ordered["__bt_date_key"].astype(str).str.slice(0, 10).tolist()
        existing_dates = set(existing_rows.keys())
        missing_dates = set(ordered_dates) - existing_dates
        target_dates: set[str] = set(missing_dates)
        close_changed_dates: set[str] = set()

        # 先检查已存在行是否与规范 sina-v2 发生价量漂移（兼容单测 3 元组与实库 10 元组）。
        for _, row in ordered.iterrows():
            td = str(row.get("__bt_date_key") or "").strip()[:10]
            if not td or td in target_dates or td not in existing_rows:
                continue
            db_row = existing_rows[td]
            if len(db_row) >= 10:
                (
                    _db_pct,
                    _db_amp,
                    _db_chg,
                    db_open,
                    db_high,
                    db_low,
                    db_close,
                    db_vol,
                    db_amt,
                    db_turn,
                ) = db_row[:10]
                for col, db_val in (
                    ("open", db_open),
                    ("high", db_high),
                    ("low", db_low),
                    ("close", db_close),
                    ("amount", db_amt),
                    ("turnover_rate", db_turn),
                ):
                    if col not in ordered.columns:
                        continue
                    raw_val = row.get(col)
                    if raw_val is None or pd.isna(raw_val):
                        continue
                    calc_val = float(raw_val)
                    if db_val is None or not self._close_matches(
                        float(db_val), calc_val
                    ):
                        target_dates.add(td)
                        if col == "close":
                            close_changed_dates.add(td)
                        break
                if td not in target_dates and "volume" in ordered.columns:
                    raw_vol = row.get("volume")
                    if raw_vol is not None and not pd.isna(raw_vol):
                        calc_vol = int(float(raw_vol))
                        if db_vol is None or int(float(db_vol)) != calc_vol:
                            target_dates.add(td)

        # 补入新日期或修正前收时，紧随其后的有效邻日（已按规范前收派生出新值）需一并更新，
        # 不能按“日期已存在”跳过而把跨缺日旧派生值永久留在 daily_bars。
        if settings.daily_bars_derive_derived_fields_enabled:
            trigger_prev_dates = missing_dates | close_changed_dates
            for idx in range(1, len(ordered_dates)):
                td = ordered_dates[idx]
                if ordered_dates[idx - 1] in trigger_prev_dates and any(
                    col in ordered.columns and pd.notna(ordered.iloc[idx].get(col))
                    for col in ("pct_change", "amplitude", "change")
                ):
                    target_dates.add(td)

            for _, row in ordered.iterrows():
                td = str(row.get("__bt_date_key") or "").strip()[:10]
                if not td or td in target_dates or td not in existing_rows:
                    continue
                db_pct, db_amp, db_chg = existing_rows[td][:3]
                for col, db_val in (
                    ("pct_change", db_pct),
                    ("amplitude", db_amp),
                    ("change", db_chg),
                ):
                    if col not in ordered.columns:
                        continue
                    raw_val = row.get(col)
                    if raw_val is None or pd.isna(raw_val):
                        continue
                    calc_val = float(raw_val)
                    if db_val is None or abs(float(db_val) - calc_val) > 1e-4:
                        target_dates.add(td)
                        break

            # 若已证实交易日历推翻旧“前一交易日”且该前日确未落库，而 PG 仍留存旧非空单日派生值，
            # 须纳入本次持久化范围针对性撤销为 NULL，防止盘中继续消费跨缺日假涨跌；
            # 若同伴已补齐该前交易日，则绝不触碰其有效派生值。
            unsupported_prev = self._unsupported_derived_prev_map(
                ordered, expected_trade_dates, proven_prev_map=proven_prev_map
            )
            for td, prev_td in unsupported_prev.items():
                if td in target_dates or td not in existing_rows:
                    continue
                if prev_td in existing_rows:
                    continue
                db_pct, db_amp, db_chg = existing_rows[td][:3]
                if db_pct is not None or db_amp is not None or db_chg is not None:
                    target_dates.add(td)

        if not target_dates:
            return pd.DataFrame()
        return ordered[ordered["__bt_date_key"].isin(target_dates)].reset_index(
            drop=True
        )

    def _retract_unsupported_canonical_derived_in_db(
        self,
        symbol_6: str,
        expected_trade_dates: list[str] | None,
        *,
        req_sd: str,
        req_ed: str,
        expected_cal_rev: str | None = None,
        proven_prev_map: dict[str, str] | None = None,
    ) -> None:
        """与整段备源返回解耦：当已证实交易日历确认规范前交易日缺失时，
        在逐证券咨询锁内复核 PG 确无该前交易日后，仅撤销本次请求内规范行失效的单日派生列为 NULL。
        绝不写入任何备源价量、不改写基础 OHLCV、不触碰请求外无关行。
        """
        if not settings.daily_bars_derive_derived_fields_enabled:
            return
        has_expected_pairs = bool(expected_trade_dates and len(expected_trade_dates) >= 2)
        if not has_expected_pairs and not proven_prev_map:
            return
        symbol_str = self._to_symbol_6(symbol_6)
        canonical_df: pd.DataFrame | None = None
        try:
            canonical_df = self._get_disk_cache().get_daily_bars_partial(
                symbol_str, req_sd, req_ed, "hfq"
            )
        except (
            AttributeError,
            KeyError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
        ):
            canonical_df = None

        canonical_dates: set[str] = set()
        auth_derived_dates: set[str] = set()
        if isinstance(canonical_df, pd.DataFrame) and not canonical_df.empty:
            prepared_can = self._prepare_daily_bars_df(canonical_df)
            canonical_dates = self._extract_df_dates(prepared_can)
            col = (
                "__bt_date_key"
                if "__bt_date_key" in prepared_can.columns
                else "date"
            )
            if col in prepared_can.columns:
                for _, row in prepared_can.iterrows():
                    td = str(row.get(col) or "").strip()[:10]
                    if td and any(
                        c in prepared_can.columns and pd.notna(row.get(c))
                        for c in ("pct_change", "amplitude", "change")
                    ):
                        auth_derived_dates.add(td)

        candidate_prev_map: dict[str, str] = {}
        if has_expected_pairs and expected_trade_dates is not None:
            for pos in range(1, len(expected_trade_dates)):
                td = expected_trade_dates[pos]
                prev_td = expected_trade_dates[pos - 1]
                if prev_td in canonical_dates or td in auth_derived_dates:
                    continue
                candidate_prev_map[td] = prev_td
        elif proven_prev_map:
            for td, prev_td in proven_prev_map.items():
                if not (req_sd <= td <= req_ed):
                    continue
                if prev_td in canonical_dates or td in auth_derived_dates:
                    continue
                candidate_prev_map[td] = prev_td
        if not candidate_prev_map:
            return

        existing_map = self._query_existing_db_rows([symbol_str], req_sd, req_ed)
        if existing_map is not None:
            existing_rows = existing_map.get(symbol_str, {})
            targets = {
                td: prev_td
                for td, prev_td in candidate_prev_map.items()
                if td in existing_rows
                and prev_td not in existing_rows
                and any(v is not None for v in existing_rows[td][:3])
            }
            if not targets:
                return
        else:
            targets = candidate_prev_map

        db = SessionLocal()
        try:
            if db.bind is not None and db.bind.dialect.name == "postgresql":
                db.execute(
                    text("SELECT pg_advisory_xact_lock(:lock_key)"),
                    {"lock_key": self._daily_bars_advisory_lock_key(symbol_str)},
                )
            if (
                expected_cal_rev is not None
                and self._get_calendar_revision("SSE") != expected_cal_rev
            ):
                _PERSIST_STATE_LOCAL.calendar_stale = True
                db.rollback()
                return
            retracted_done: set[str] = set()
            for target_td, prev_td in targets.items():
                upd = db.execute(
                    text(
                        """
                        UPDATE daily_bars
                        SET amplitude = NULL,
                            pct_change = NULL,
                            change = NULL,
                            cached_at = NOW()
                        WHERE symbol = :symbol
                          AND trade_date = :trade_date
                          AND (
                              amplitude IS NOT NULL
                              OR pct_change IS NOT NULL
                              OR change IS NOT NULL
                          )
                          AND NOT EXISTS (
                              SELECT 1
                              FROM daily_bars prev_bar
                              WHERE prev_bar.symbol = :symbol
                                AND prev_bar.trade_date = :prev_trade_date
                          )
                        """
                    ),
                    {
                        "symbol": symbol_str,
                        "trade_date": target_td,
                        "prev_trade_date": prev_td,
                    },
                )
                if (upd.rowcount or 0) > 0:
                    retracted_done.add(target_td)
            if (
                expected_cal_rev is not None
                and self._get_calendar_revision("SSE") != expected_cal_rev
            ):
                _PERSIST_STATE_LOCAL.calendar_stale = True
                db.rollback()
                return
            db.commit()
            if retracted_done:
                self._mark_dates_persisted(
                    symbol_str, set(), retracted_dates=retracted_done
                )
        except Exception:
            db.rollback()
            logger.warning(
                "daily_bars 撤销失效单日派生失败 | symbol=%s", symbol_str, exc_info=True
            )
        finally:
            db.close()

    def _sync_cached_daily_bars_to_db(
        self,
        symbol_frames: list[tuple[str, pd.DataFrame]],
        *,
        expected_trade_dates: list[str] | None = None,
        bar_revs: dict[str, str | None] | None = None,
        expected_cal_rev: str | None = None,
        proven_prev_map: dict[str, str] | None = None,
    ) -> None:
        """将规范新浪后复权缓存中 PG 缺失日、受影响邻日与已证伪缺日派生幂等同步，无关已有行不改写。"""
        _PERSIST_STATE_LOCAL.calendar_stale = False
        pending: list[tuple[str, pd.DataFrame, set[str], str | None]] = []
        all_dates: list[str] = []
        for symbol_6, df in symbol_frames:
            df_dates = self._extract_df_dates(df)
            sym_bar_rev = bar_revs.get(symbol_6) if bar_revs else None
            if not df_dates or self._frame_already_persisted(
                symbol_6,
                df,
                expected_trade_dates,
                bar_rev=sym_bar_rev,
                proven_prev_map=proven_prev_map,
            ):
                continue
            pending.append((symbol_6, df, df_dates, sym_bar_rev))
            all_dates.extend(df_dates)
        if not pending:
            return

        query_dates = list(all_dates)
        if expected_trade_dates:
            query_dates.extend(expected_trade_dates)
        existing_map = self._query_existing_db_rows(
            [sym for sym, _, _, _ in pending],
            min(query_dates),
            max(query_dates),
        )
        for symbol_6, df, df_dates, sym_bar_rev in pending:
            req_derived = self._required_derived_dates(
                df, expected_trade_dates, proven_prev_map=proven_prev_map
            )
            retract_map = self._unsupported_derived_prev_map(
                df, expected_trade_dates, proven_prev_map=proven_prev_map
            )
            if existing_map is None:
                persist_df = self._prepare_persist_daily_bars_df(
                    df,
                    expected_trade_dates=expected_trade_dates,
                    proven_prev_map=proven_prev_map,
                )
                ok = self._invoke_persist_daily_bars(
                    symbol_6,
                    persist_df,
                    retract_map,
                    expected_cal_rev=expected_cal_rev,
                    proven_prev_map=proven_prev_map,
                )
                if getattr(_PERSIST_STATE_LOCAL, "calendar_stale", False):
                    return
                if ok is not False and expected_trade_dates is not None:
                    self._mark_dates_persisted(
                        symbol_6,
                        df_dates,
                        self._extract_derived_dates(persist_df),
                        retracted_dates=set(retract_map.keys()),
                        bar_rev=sym_bar_rev,
                    )
                continue
            existing_rows = existing_map.get(symbol_6, {})
            effective_retract_map = {
                td: prev_td
                for td, prev_td in retract_map.items()
                if prev_td not in existing_rows
            }
            upsert_df = self._select_sync_persist_df(
                df,
                existing_rows,
                expected_trade_dates=expected_trade_dates,
                proven_prev_map=proven_prev_map,
            )
            if upsert_df.empty:
                if expected_trade_dates is not None:
                    self._mark_dates_persisted(
                        symbol_6,
                        df_dates,
                        req_derived,
                        retracted_dates=set(effective_retract_map.keys()),
                        bar_rev=sym_bar_rev,
                    )
                continue
            ok = self._invoke_persist_daily_bars(
                symbol_6,
                upsert_df,
                effective_retract_map,
                expected_cal_rev=expected_cal_rev,
                proven_prev_map=proven_prev_map,
            )
            if getattr(_PERSIST_STATE_LOCAL, "calendar_stale", False):
                return
            if ok is not False and expected_trade_dates is not None:
                self._mark_dates_persisted(
                    symbol_6,
                    df_dates,
                    req_derived,
                    retracted_dates=set(effective_retract_map.keys()),
                    bar_rev=sym_bar_rev,
                )

    @staticmethod
    def _derive_derived_daily_fields(
        df: pd.DataFrame | None,
        *,
        expected_trade_dates: list[str] | None = None,
        proven_prev_map: dict[str, str] | None = None,
    ) -> pd.DataFrame:
        """按规范序列的有效相邻前收 close 派生三列（pct_change/amplitude/change），仅填缺失位置。

        邻日约束：
        - 提供完整交易日历 ``expected_trade_dates`` 时，仅当前一行确为日历中的前一交易日才派生；
          若中间存在缺日，则保持 NULL，不伪造跨缺日单日涨跌。
        - 交易日历全窗覆盖未知时，优先按交易所级已证局部相邻映射 ``proven_prev_map`` 判定
          （对已证目标日仅接受其唯一有效前收，不跨越缺日）；其余未知外沿仅当两行相差 1 个自然日才派生。
        只填 NULL/NaN，不覆盖已存在值（StockDB/GM enrich 语义不变）。
        """
        prepared = BarsProvider._prepare_daily_bars_df(df)
        if prepared.empty or "__bt_date_key" not in prepared.columns:
            return prepared

        numeric_cols = [c for c in ("close", "high", "low") if c in prepared.columns]
        if not numeric_cols or "close" not in numeric_cols:
            return prepared
        for col in numeric_cols:
            prepared[col] = pd.to_numeric(prepared[col], errors="coerce")

        ordered = (
            prepared.drop_duplicates(subset=["__bt_date_key"], keep="last")
            .sort_values("__bt_date_key")
            .reset_index(drop=True)
        )
        requires: dict[str, tuple[str, str]] = {
            "pct_change": ("close", "close"),
            "change": ("close", "close"),
            "amplitude": ("high", "low"),
        }
        ordered_dates = ordered["__bt_date_key"].astype(str).str.slice(0, 10).tolist()
        valid_adj = [False] * len(ordered_dates)
        if expected_trade_dates is not None:
            trade_pos = {d: idx for idx, d in enumerate(expected_trade_dates)}
            for idx in range(1, len(ordered_dates)):
                prev_pos = trade_pos.get(ordered_dates[idx - 1])
                curr_pos = trade_pos.get(ordered_dates[idx])
                if (
                    prev_pos is not None
                    and curr_pos is not None
                    and curr_pos == prev_pos + 1
                ):
                    valid_adj[idx] = True
        else:
            pmap = proven_prev_map or {}
            for idx in range(1, len(ordered_dates)):
                prev_d = ordered_dates[idx - 1]
                curr_d = ordered_dates[idx]
                if curr_d in pmap:
                    if pmap[curr_d] == prev_d:
                        valid_adj[idx] = True
                    continue
                try:
                    d_prev = date.fromisoformat(prev_d)
                    d_curr = date.fromisoformat(curr_d)
                    if (d_curr - d_prev).days == 1:
                        valid_adj[idx] = True
                except ValueError:
                    pass

        prev_close = ordered["close"].shift(1)
        base = prev_close.where(pd.Series(valid_adj, index=ordered.index))
        base = base.where(base > 0)

        for col, (num_a, num_b) in requires.items():
            if num_a not in ordered.columns or num_b not in ordered.columns:
                continue
            has_col = col in ordered.columns
            current = (
                pd.to_numeric(ordered[col], errors="coerce")
                if has_col
                else pd.Series(pd.NA, index=ordered.index)
            )
            if col == "pct_change":
                vals = (ordered["close"] / base - 1.0) * 100.0
            elif col == "amplitude":
                vals = (ordered[num_a] - ordered[num_b]) / base * 100.0
            else:
                vals = ordered[num_a] - base
            mask = current.isna() & base.notna()
            if mask.any():
                if not has_col:
                    ordered[col] = pd.NA
                ordered.loc[mask, col] = vals[mask]

        return ordered

    @staticmethod
    def _daily_bars_advisory_lock_key(symbol: str) -> int:
        digest = hashlib.blake2b(
            f"qh:daily_bars:{symbol}".encode(), digest_size=8
        ).digest()
        return int.from_bytes(digest, byteorder="big", signed=True)

    @staticmethod
    def _close_matches(left: float | None, right: float | None) -> bool:
        return (
            left is not None
            and right is not None
            and math.isfinite(left)
            and math.isfinite(right)
            and math.isclose(left, right, rel_tol=1e-6, abs_tol=1e-6)
        )

    def _load_verified_sina_hfq_rows(
        self, symbol_6: str, start_date: str, end_date: str
    ) -> dict[str, dict[str, Any]]:
        """从规范新浪后复权共享缓存读取指定区间行，用于跨进程同价基证明与提交前对账。"""
        try:
            df = self._get_disk_cache().get_daily_bars_partial(
                symbol_6, start_date, end_date, "hfq"
            )
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            return {}
        if not isinstance(df, pd.DataFrame) or df.empty or "close" not in df.columns:
            return {}
        prepared = self._prepare_daily_bars_df(df)
        if prepared.empty:
            return {}
        col = "__bt_date_key" if "__bt_date_key" in prepared.columns else "date"
        if col not in prepared.columns:
            return {}
        sd = start_date[:10]
        ed = end_date[:10]
        matched = prepared[
            (prepared[col].astype(str).str[:10] >= sd)
            & (prepared[col].astype(str).str[:10] <= ed)
        ]
        if matched.empty:
            return {}

        rows_by_date: dict[str, dict[str, Any]] = {}
        for _, row in matched.iterrows():
            td = str(row.get(col) or "").strip()[:10]
            if not td:
                continue

            def _f(name: str, cur_row: pd.Series = row) -> float | None:
                raw_val = cur_row.get(name)
                if raw_val is None or pd.isna(raw_val):
                    return None
                try:
                    num = float(raw_val)
                except (TypeError, ValueError):
                    return None
                return num if math.isfinite(num) else None

            close_val = _f("close")
            if close_val is None or close_val <= 0:
                continue
            vol_f = _f("volume")
            rows_by_date[td] = {
                "open": _f("open"),
                "high": _f("high"),
                "low": _f("low"),
                "close": close_val,
                "volume": None if vol_f is None else int(vol_f),
                "amount": _f("amount"),
                "turnover_rate": _f("turnover_rate"),
            }
        return rows_by_date

    def _load_verified_sina_hfq_row(
        self, symbol_6: str, trade_date: str
    ) -> dict[str, Any] | None:
        """从规范新浪后复权共享缓存读取指定交易日行，用作跨进程同价基证明。"""
        td = trade_date[:10]
        return self._load_verified_sina_hfq_rows(symbol_6, td, td).get(td)

    def _reconcile_payload_with_verified_sina_hfq(
        self, symbol_6: str, payload: list[dict[str, Any]]
    ) -> bool:
        """在证券级 PG 写锁内对照规范 sina-v2 最新已发布行对账，防止晚到旧快照把 PG 回滚到 Redis 之后。"""
        if not payload:
            return False
        canonical_map = self._load_verified_sina_hfq_rows(
            symbol_6, payload[0]["trade_date"], payload[-1]["trade_date"]
        )
        if not canonical_map:
            return False
        any_changed = False
        price_changed_indices: set[int] = set()
        for idx, item in enumerate(payload):
            canon = canonical_map.get(item["trade_date"])
            if canon is None:
                continue
            row_changed = False
            close_changed = False
            hl_changed = False
            for col in ("open", "high", "low", "close", "amount", "turnover_rate"):
                canon_val = canon.get(col)
                if canon_val is None:
                    continue
                cur_val = item.get(col)
                if cur_val is None or not self._close_matches(cur_val, canon_val):
                    row_changed = True
                    if col == "close":
                        close_changed = True
                    elif col in ("high", "low"):
                        hl_changed = True
            canon_vol = canon.get("volume")
            if canon_vol is not None and (
                item.get("volume") is None or int(item["volume"]) != int(canon_vol)
            ):
                row_changed = True
            if not row_changed:
                continue
            any_changed = True
            for col in (
                "open",
                "high",
                "low",
                "close",
                "volume",
                "amount",
                "turnover_rate",
            ):
                if canon.get(col) is not None:
                    item[col] = canon[col]
            if close_changed or hl_changed:
                item["amplitude"] = None
            if close_changed:
                item["pct_change"] = None
                item["change"] = None
                price_changed_indices.add(idx)

        if price_changed_indices and settings.daily_bars_derive_derived_fields_enabled:
            for idx in price_changed_indices:
                if idx + 1 < len(payload):
                    payload[idx + 1]["pct_change"] = None
                    payload[idx + 1]["change"] = None
                    payload[idx + 1]["amplitude"] = None
            for idx in range(1, len(payload)):
                prev_item = payload[idx - 1]
                curr_item = payload[idx]
                prev_close = prev_item.get("close")
                curr_close = curr_item.get("close")
                if prev_close is None or prev_close <= 0 or curr_close is None:
                    continue
                prev_td = prev_item["trade_date"]
                curr_td = curr_item["trade_date"]
                try:
                    is_adj = (
                        date.fromisoformat(curr_td) - date.fromisoformat(prev_td)
                    ).days == 1 or self._is_locally_cached_adjacent_trade_dates(
                        prev_td, curr_td
                    )
                except ValueError:
                    is_adj = False
                if not is_adj:
                    continue
                if curr_item["pct_change"] is None:
                    curr_item["pct_change"] = (curr_close / prev_close - 1.0) * 100.0
                if curr_item["change"] is None:
                    curr_item["change"] = curr_close - prev_close
                if (
                    curr_item["amplitude"] is None
                    and curr_item.get("high") is not None
                    and curr_item.get("low") is not None
                ):
                    curr_item["amplitude"] = (
                        (curr_item["high"] - curr_item["low"]) / prev_close * 100.0
                    )
        return any_changed

    def _is_locally_cached_adjacent_trade_dates(
        self, prev_td: str, next_td: str
    ) -> bool:
        """不触发外部网络请求，利用跨进程共享主源相邻证明、进程内已证实邻日对或本地静态日历缓存判断两日是否为相邻交易日。"""
        shared_prev_map, _, shared_date_set = self._get_shared_gm_adjacent_state("SSE")
        self._prune_local_gm_positive_dates_against_gaps(
            shared_prev_map, exchange="SSE"
        )
        if next_td in shared_prev_map:
            return shared_prev_map[next_td] == prev_td
        if self._has_verified_adjacent_pair(prev_td, next_td):
            return True
        all_gm_pos = self._get_gm_positive_trade_dates("SSE") | set(shared_date_set)
        if self._find_gm_contradicted_missing_dates([prev_td, next_td], all_gm_pos):
            return False
        if self._find_shared_gm_extra_dates_in_gaps(
            [prev_td, next_td], shared_prev_map
        ):
            return False
        try:
            all_dates = self._get_disk_cache().get_static(
                "trade_calendar_SSE", ttl_seconds=7 * 24 * 60 * 60
            )
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            return False
        if not all_dates:
            return False
        prev = ""
        already_clean = True
        for item in all_dates:
            if (
                not isinstance(item, str)
                or len(item) != 10
                or item[4] != "-"
                or item[7] != "-"
                or item <= prev
            ):
                already_clean = False
                break
            prev = item
        norm = (
            all_dates
            if already_clean
            else sorted({str(d).strip()[:10] for d in all_dates if d})
        )
        if not norm or norm[0] > prev_td or norm[-1] < next_td:
            return False
        idx = bisect_left(norm, prev_td)
        return (
            idx + 1 < len(norm)
            and norm[idx] == prev_td
            and norm[idx + 1] == next_td
        )

    def _find_sina_hfq_neighbor_candidate(
        self,
        symbol_6: str,
        anchor_date: str,
        *,
        direction: int,
        allow_calendar_fetch: bool,
    ) -> tuple[str | None, str | None]:
        """在规范新浪后复权共享缓存（sina-v2）内查找紧邻前/后交易日。

        返回 ``(verified_date, deferred_candidate)``：
        - 只有规范缓存中确实存在邻日候选时才核验交易日历；自然日间隔 1 天无需外部日历；
        - 持有数据库写锁期间（allow_calendar_fetch=False）仅查本地缓存、零外部请求，
          若发现跨长假候选未在本地证实时通过 ``deferred_candidate`` 交由锁外二次核验。
        """
        anchor = anchor_date[:10]
        try:
            anchor_dt = date.fromisoformat(anchor)
        except ValueError:
            return None, None
        disk_cache = self._get_disk_cache()
        range_fn = getattr(disk_cache, "get_daily_bars_cached_range", None)
        if callable(range_fn):
            try:
                cached_range = range_fn(symbol_6, "hfq")
            except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
                cached_range = None
            if (
                isinstance(cached_range, tuple)
                and len(cached_range) == 2
                and all(isinstance(x, str) for x in cached_range)
            ):
                if direction < 0 and cached_range[0][:10] >= anchor:
                    return None, None
                if direction > 0 and cached_range[1][:10] <= anchor:
                    return None, None
            elif cached_range is None:
                return None, None

        if direction < 0:
            lo = (anchor_dt - timedelta(days=31)).isoformat()
            hi = (anchor_dt - timedelta(days=1)).isoformat()
        else:
            lo = (anchor_dt + timedelta(days=1)).isoformat()
            hi = (anchor_dt + timedelta(days=31)).isoformat()
        try:
            df = disk_cache.get_daily_bars_partial(symbol_6, lo, hi, "hfq")
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            return None, None
        if not isinstance(df, pd.DataFrame) or df.empty:
            return None, None
        dates = sorted(self._extract_df_dates(self._prepare_daily_bars_df(df)))
        cands = (
            [d for d in dates if d < anchor]
            if direction < 0
            else [d for d in dates if d > anchor]
        )
        if not cands:
            return None, None
        shared_neighbor = self._get_shared_gm_prev_trade_date(
            anchor, direction=direction, exchange="SSE"
        )
        if shared_neighbor is not None and shared_neighbor in cands:
            return shared_neighbor, None
        cand = cands[-1] if direction < 0 else cands[0]
        sub_lo, sub_hi = (cand, anchor) if direction < 0 else (anchor, cand)
        try:
            if (date.fromisoformat(sub_hi) - date.fromisoformat(sub_lo)).days == 1:
                return cand, None
        except ValueError:
            return None, None
        if allow_calendar_fetch:
            sub_expected, _ = self._inspect_expected_trade_dates(sub_lo, sub_hi)
            if sub_expected is not None and cand in sub_expected:
                in_between = [d for d in sub_expected if sub_lo < d < sub_hi]
                if not in_between:
                    return cand, None
            return None, None
        if self._is_locally_cached_adjacent_trade_dates(sub_lo, sub_hi):
            return cand, None
        return None, cand

    def _find_verified_sina_hfq_neighbor_date(
        self,
        symbol_6: str,
        anchor_date: str,
        *,
        direction: int,
        allow_calendar_fetch: bool,
    ) -> str | None:
        verified, _ = self._find_sina_hfq_neighbor_candidate(
            symbol_6,
            anchor_date,
            direction=direction,
            allow_calendar_fetch=allow_calendar_fetch,
        )
        return verified

    def _backfill_adjacent_derived_after_commit(
        self, symbol_str: str, prev_td: str, next_td: str
    ) -> None:
        """锁外核验并发期间新发现的跨长假邻日，证实相邻后再执行短锁派生列专用 UPDATE。"""
        if not settings.daily_bars_derive_derived_fields_enabled:
            return
        sub_expected, _, sub_cal_rev = self._inspect_expected_trade_dates_with_rev(
            prev_td, next_td
        )
        if (
            sub_expected is None
            or prev_td not in sub_expected
            or next_td not in sub_expected
        ):
            return
        if any(prev_td < d < next_td for d in sub_expected):
            return

        db = SessionLocal()
        try:
            if db.bind is not None and db.bind.dialect.name == "postgresql":
                db.execute(
                    text("SELECT pg_advisory_xact_lock(:lock_key)"),
                    {"lock_key": self._daily_bars_advisory_lock_key(symbol_str)},
                )
            if self._get_calendar_revision("SSE") != sub_cal_rev:
                db.rollback()
                return
            rows = db.execute(
                text(
                    """
                    SELECT trade_date, high, low, close, amplitude, pct_change, change
                    FROM daily_bars
                    WHERE symbol = :symbol AND trade_date IN (:prev_td, :next_td)
                    """
                ),
                {"symbol": symbol_str, "prev_td": prev_td, "next_td": next_td},
            ).all()
            by_date = {str(r[0])[:10]: r for r in rows}
            prev_row = by_date.get(prev_td)
            next_row = by_date.get(next_td)
            if (
                prev_row is None
                or next_row is None
                or prev_row[3] is None
                or next_row[3] is None
            ):
                db.rollback()
                return
            prev_close = float(prev_row[3])
            next_high = None if next_row[1] is None else float(next_row[1])
            next_low = None if next_row[2] is None else float(next_row[2])
            next_close = float(next_row[3])
            if prev_close <= 0:
                db.rollback()
                return
            verified_map = self._load_verified_sina_hfq_rows(
                symbol_str, prev_td, next_td
            )
            verified_prev = verified_map.get(prev_td)
            verified_next = verified_map.get(next_td)
            basis_verified = (
                verified_prev is not None
                and verified_next is not None
                and self._close_matches(prev_close, verified_prev["close"])
                and self._close_matches(next_close, verified_next["close"])
                and (
                    verified_next["high"] is None
                    or self._close_matches(next_high, verified_next["high"])
                )
                and (
                    verified_next["low"] is None
                    or self._close_matches(next_low, verified_next["low"])
                )
            )
            if not basis_verified:
                db.rollback()
                return
            calc_pct = (next_close / prev_close - 1.0) * 100.0
            calc_chg = next_close - prev_close
            calc_amp = (
                (next_high - next_low) / prev_close * 100.0
                if next_high is not None and next_low is not None
                else None
            )
            stored_amp = None if next_row[4] is None else float(next_row[4])
            stored_pct = None if next_row[5] is None else float(next_row[5])
            stored_chg = None if next_row[6] is None else float(next_row[6])
            needs_update = (
                stored_pct is None
                or abs(stored_pct - calc_pct) > 1e-4
                or stored_chg is None
                or abs(stored_chg - calc_chg) > 1e-4
                or (
                    calc_amp is not None
                    and (stored_amp is None or abs(stored_amp - calc_amp) > 1e-4)
                )
            )
            updated = False
            if needs_update:
                upd = db.execute(
                    text(
                        """
                        UPDATE daily_bars
                        SET amplitude = COALESCE(:amplitude, daily_bars.amplitude),
                            pct_change = :pct_change,
                            change = :change,
                            cached_at = NOW()
                        WHERE symbol = :symbol
                          AND trade_date = :trade_date
                          AND close IS NOT DISTINCT FROM :expected_close
                          AND high IS NOT DISTINCT FROM :expected_high
                          AND low IS NOT DISTINCT FROM :expected_low
                          AND (
                              (:amplitude IS NOT NULL AND amplitude IS DISTINCT FROM :amplitude)
                              OR pct_change IS DISTINCT FROM :pct_change
                              OR change IS DISTINCT FROM :change
                          )
                        """
                    ),
                    {
                        "symbol": symbol_str,
                        "trade_date": next_td,
                        "amplitude": calc_amp,
                        "pct_change": calc_pct,
                        "change": calc_chg,
                        "expected_close": next_close,
                        "expected_high": next_high,
                        "expected_low": next_low,
                    },
                )
                updated = (upd.rowcount or 0) > 0
            if self._get_calendar_revision("SSE") != sub_cal_rev:
                db.rollback()
                return
            db.commit()
            if updated:
                self._mark_dates_persisted(symbol_str, set(), {next_td})
        except (
            AttributeError,
            KeyError,
            OSError,
            RuntimeError,
            SQLAlchemyError,
            TypeError,
            ValueError,
        ):
            db.rollback()
            logger.debug(
                "daily_bars 跨长假邻日延迟补派生失败 | symbol=%s %s->%s",
                symbol_str,
                prev_td,
                next_td,
                exc_info=True,
            )
        finally:
            db.close()

    def _persist_daily_bars_to_db_impl(
        self,
        symbol: str,
        df: pd.DataFrame | None,
        *,
        retract_derived_dates: set[str] | dict[str, str] | None = None,
        expected_cal_rev: str | None = None,
        proven_prev_map: dict[str, str] | None = None,
    ) -> bool:
        _PERSIST_STATE_LOCAL.reconciled = False
        _PERSIST_STATE_LOCAL.calendar_stale = False
        prepared = self._prepare_daily_bars_df(df)
        if prepared.empty:
            return True
        if "__bt_date_key" in prepared.columns:
            prepared = (
                prepared.drop_duplicates(subset=["__bt_date_key"], keep="last")
                .sort_values("__bt_date_key")
                .reset_index(drop=True)
            )
        if settings.daily_bars_derive_derived_fields_enabled:
            prepared = self._derive_derived_daily_fields(
                prepared, proven_prev_map=proven_prev_map
            )

        symbol_str = str(symbol).strip()
        payload: list[dict[str, Any]] = []
        for _, row in prepared.iterrows():
            trade_date = str(row.get("__bt_date_key") or row.get("date") or "").strip()[
                :10
            ]
            if not trade_date:
                continue
            payload.append(
                {
                    "symbol": symbol_str,
                    "trade_date": trade_date,
                    "open": None
                    if pd.isna(row.get("open"))
                    else float(row.get("open")),
                    "high": None
                    if pd.isna(row.get("high"))
                    else float(row.get("high")),
                    "low": None if pd.isna(row.get("low")) else float(row.get("low")),
                    "close": None
                    if pd.isna(row.get("close"))
                    else float(row.get("close")),
                    "volume": None
                    if pd.isna(row.get("volume"))
                    else int(float(row.get("volume"))),
                    "amount": None
                    if pd.isna(row.get("amount"))
                    else float(row.get("amount")),
                    "turnover_rate": None
                    if pd.isna(row.get("turnover_rate"))
                    else float(row.get("turnover_rate")),
                    "amplitude": None
                    if pd.isna(row.get("amplitude"))
                    else float(row.get("amplitude")),
                    "pct_change": None
                    if pd.isna(row.get("pct_change"))
                    else float(row.get("pct_change")),
                    "change": None
                    if pd.isna(row.get("change"))
                    else float(row.get("change")),
                }
            )

        if not payload:
            return True

        payload.sort(key=lambda item: item["trade_date"])

        # 事务外先在规范 sina-v2 缓存内解析紧邻前后交易日：无已证实邻日时零日历请求，
        # 不在持有数据库写锁期间发起任何外部日历/行情调用。
        prev_td: str | None = None
        next_td: str | None = None
        first = payload[0]
        last = payload[-1]
        needs_prev = (
            settings.daily_bars_derive_derived_fields_enabled
            and first["close"] is not None
            and (
                first["pct_change"] is None
                or first["change"] is None
                or (
                    first["amplitude"] is None
                    and first["high"] is not None
                    and first["low"] is not None
                )
            )
        )
        needs_next = (
            settings.daily_bars_derive_derived_fields_enabled
            and last["close"] is not None
            and last["close"] > 0
        )
        if needs_prev:
            prev_td = self._find_verified_sina_hfq_neighbor_date(
                symbol_str, first["trade_date"], direction=-1, allow_calendar_fetch=True
            )
        if needs_next:
            next_td = self._find_verified_sina_hfq_neighbor_date(
                symbol_str, last["trade_date"], direction=+1, allow_calendar_fetch=True
            )

        updated_next_derived: set[str] = set()
        deferred_pairs: list[tuple[str, str]] = []
        db = SessionLocal()
        try:
            # 逐证券事务级咨询锁：串行化同一标的相邻落库，消除空库并发漏派生与旧快照回写；
            # 事务提交/回滚自动释放，不引入全局锁或表锁。
            if db.bind is not None and db.bind.dialect.name == "postgresql":
                db.execute(
                    text("SELECT pg_advisory_xact_lock(:lock_key)"),
                    {"lock_key": self._daily_bars_advisory_lock_key(symbol_str)},
                )

            # 等锁结束后先以已发布的共享日历版本判定（零外部慢源请求）：
            # 若等锁期间共享日历已变更，立即放弃旧待写帧并零 SQL 写入，交由外层锁外重算。
            if (
                expected_cal_rev is not None
                and self._get_calendar_revision("SSE") != expected_cal_rev
            ):
                _PERSIST_STATE_LOCAL.calendar_stale = True
                db.rollback()
                return False

            # 取锁后对照规范 sina-v2 对账，防止慢写者的旧价量回滚已提交的最新同日行。
            if self._reconcile_payload_with_verified_sina_hfq(symbol_str, payload):
                _PERSIST_STATE_LOCAL.reconciled = True
                first = payload[0]
                last = payload[-1]
                needs_prev = (
                    settings.daily_bars_derive_derived_fields_enabled
                    and first["close"] is not None
                    and (
                        first["pct_change"] is None
                        or first["change"] is None
                        or (
                            first["amplitude"] is None
                            and first["high"] is not None
                            and first["low"] is not None
                        )
                    )
                )
                needs_next = (
                    settings.daily_bars_derive_derived_fields_enabled
                    and last["close"] is not None
                    and last["close"] > 0
                )

            # 取锁后仅查本地缓存复检并发刚提交的同源邻日（零外部网络/日历慢请求）。
            if needs_prev and prev_td is None:
                prev_td, deferred_prev = self._find_sina_hfq_neighbor_candidate(
                    symbol_str,
                    first["trade_date"],
                    direction=-1,
                    allow_calendar_fetch=False,
                )
                if prev_td is None and deferred_prev is not None:
                    deferred_pairs.append((deferred_prev, first["trade_date"]))
            if needs_next and next_td is None:
                next_td, deferred_next = self._find_sina_hfq_neighbor_candidate(
                    symbol_str,
                    last["trade_date"],
                    direction=+1,
                    allow_calendar_fetch=False,
                )
                if next_td is None and deferred_next is not None:
                    deferred_pairs.append((last["trade_date"], deferred_next))

            # 1) 前邻核对：仅当 PG 前邻行可归属规范新浪后复权缓存（sina-v2）且收盘一致时才派生，
            # 绝不凭日期相邻或正值信任无来源证明的旧 PG 行。
            if needs_prev and prev_td is not None:
                prev_row = db.execute(
                    text(
                        """
                        SELECT close
                        FROM daily_bars
                        WHERE symbol = :symbol AND trade_date = :trade_date
                        """
                    ),
                    {"symbol": symbol_str, "trade_date": prev_td},
                ).first()
                if prev_row is not None and prev_row[0] is not None:
                    prev_close = float(prev_row[0])
                    verified_prev = self._load_verified_sina_hfq_row(
                        symbol_str, prev_td
                    )
                    if (
                        prev_close > 0
                        and verified_prev is not None
                        and self._close_matches(prev_close, verified_prev["close"])
                    ):
                        if first["pct_change"] is None:
                            first["pct_change"] = (
                                first["close"] / prev_close - 1.0
                            ) * 100.0
                        if first["change"] is None:
                            first["change"] = first["close"] - prev_close
                        if (
                            first["amplitude"] is None
                            and first["high"] is not None
                            and first["low"] is not None
                        ):
                            first["amplitude"] = (
                                (first["high"] - first["low"]) / prev_close * 100.0
                            )

            # 2) 仅写入本次请求的 payload，绝不把请求外的邻行复制进 OHLCV upsert；
            # 若依赖价列变更且本次无同源验证的新派生值，清空旧派生列而非沿用异价基残留。
            db.execute(
                text(
                    """
                    INSERT INTO daily_bars (
                        symbol,
                        trade_date,
                        open,
                        high,
                        low,
                        close,
                        volume,
                        amount,
                        turnover_rate,
                        amplitude,
                        pct_change,
                        change
                    ) VALUES (
                        :symbol,
                        :trade_date,
                        :open,
                        :high,
                        :low,
                        :close,
                        :volume,
                        :amount,
                        :turnover_rate,
                        :amplitude,
                        :pct_change,
                        :change
                    )
                    ON CONFLICT (symbol, trade_date) DO UPDATE SET
                        open = EXCLUDED.open,
                        high = EXCLUDED.high,
                        low = EXCLUDED.low,
                        close = EXCLUDED.close,
                        volume = EXCLUDED.volume,
                        amount = EXCLUDED.amount,
                        turnover_rate = EXCLUDED.turnover_rate,
                        amplitude = CASE
                            WHEN EXCLUDED.amplitude IS NOT NULL THEN EXCLUDED.amplitude
                            WHEN daily_bars.high IS NOT DISTINCT FROM EXCLUDED.high
                             AND daily_bars.low IS NOT DISTINCT FROM EXCLUDED.low
                             AND daily_bars.close IS NOT DISTINCT FROM EXCLUDED.close
                            THEN daily_bars.amplitude
                            ELSE NULL
                        END,
                        pct_change = CASE
                            WHEN EXCLUDED.pct_change IS NOT NULL THEN EXCLUDED.pct_change
                            WHEN daily_bars.close IS NOT DISTINCT FROM EXCLUDED.close
                            THEN daily_bars.pct_change
                            ELSE NULL
                        END,
                        change = CASE
                            WHEN EXCLUDED.change IS NOT NULL THEN EXCLUDED.change
                            WHEN daily_bars.close IS NOT DISTINCT FROM EXCLUDED.close
                            THEN daily_bars.change
                            ELSE NULL
                        END,
                        cached_at = NOW()
                    WHERE
                        daily_bars.open IS DISTINCT FROM EXCLUDED.open
                        OR daily_bars.high IS DISTINCT FROM EXCLUDED.high
                        OR daily_bars.low IS DISTINCT FROM EXCLUDED.low
                        OR daily_bars.close IS DISTINCT FROM EXCLUDED.close
                        OR daily_bars.volume IS DISTINCT FROM EXCLUDED.volume
                        OR daily_bars.amount IS DISTINCT FROM EXCLUDED.amount
                        OR daily_bars.turnover_rate IS DISTINCT FROM EXCLUDED.turnover_rate
                        OR (EXCLUDED.amplitude IS NOT NULL AND daily_bars.amplitude IS DISTINCT FROM EXCLUDED.amplitude)
                        OR (EXCLUDED.pct_change IS NOT NULL AND daily_bars.pct_change IS DISTINCT FROM EXCLUDED.pct_change)
                        OR (EXCLUDED.change IS NOT NULL AND daily_bars.change IS DISTINCT FROM EXCLUDED.change)
                    """
                ),
                payload,
            )

            # 2b) 对本次请求内已由有效交易日历证伪旧前收且确缺规范前价的行，
            # 在逐证券咨询锁内复核 PG 确无该前交易日后针对性撤销无效旧派生列为 NULL，
            # 绝不改写基础价量，也绝不抹掉同伴刚补齐的有效单日派生。
            retracted_done: set[str] = set()
            if retract_derived_dates:
                retract_map = (
                    dict(retract_derived_dates)
                    if isinstance(retract_derived_dates, dict)
                    else {td: None for td in retract_derived_dates}
                )
                retract_targets = [
                    (item["trade_date"], retract_map.get(item["trade_date"]))
                    for item in payload
                    if item["trade_date"] in retract_map
                    and item["pct_change"] is None
                    and item["change"] is None
                    and item["amplitude"] is None
                ]
                for target_td, prev_td in retract_targets:
                    if prev_td:
                        upd = db.execute(
                            text(
                                """
                                UPDATE daily_bars
                                SET amplitude = NULL,
                                    pct_change = NULL,
                                    change = NULL,
                                    cached_at = NOW()
                                WHERE symbol = :symbol
                                  AND trade_date = :trade_date
                                  AND (
                                      amplitude IS NOT NULL
                                      OR pct_change IS NOT NULL
                                      OR change IS NOT NULL
                                  )
                                  AND NOT EXISTS (
                                      SELECT 1
                                      FROM daily_bars prev_bar
                                      WHERE prev_bar.symbol = :symbol
                                        AND prev_bar.trade_date = :prev_trade_date
                                  )
                                """
                            ),
                            {
                                "symbol": symbol_str,
                                "trade_date": target_td,
                                "prev_trade_date": prev_td,
                            },
                        )
                        if (upd.rowcount or 0) > 0:
                            retracted_done.add(target_td)
                        else:
                            has_prev = db.execute(
                                text(
                                    """
                                    SELECT 1 FROM daily_bars
                                    WHERE symbol = :symbol AND trade_date = :prev_trade_date
                                    LIMIT 1
                                    """
                                ),
                                {
                                    "symbol": symbol_str,
                                    "prev_trade_date": prev_td,
                                },
                            ).first()
                            if has_prev is None:
                                retracted_done.add(target_td)
                    else:
                        db.execute(
                            text(
                                """
                                UPDATE daily_bars
                                SET amplitude = NULL,
                                    pct_change = NULL,
                                    change = NULL,
                                    cached_at = NOW()
                                WHERE symbol = :symbol
                                  AND trade_date = :trade_date
                                  AND (
                                      amplitude IS NOT NULL
                                      OR pct_change IS NOT NULL
                                      OR change IS NOT NULL
                                  )
                                """
                            ),
                            {"symbol": symbol_str, "trade_date": target_td},
                        )
                        retracted_done.add(target_td)

            # 3) 后邻补派生：仅当后继行已证实属于规范新浪后复权基准且价列匹配时，
            # 执行派生列专用 UPDATE（附价核对条件），绝不回写未请求的 OHLC/量额列。
            if needs_next and next_td is not None:
                next_row = db.execute(
                    text(
                        """
                        SELECT high, low, close, amplitude, pct_change, change
                        FROM daily_bars
                        WHERE symbol = :symbol AND trade_date = :trade_date
                        """
                    ),
                    {"symbol": symbol_str, "trade_date": next_td},
                ).first()
                if next_row is not None and next_row[2] is not None:
                    next_high = None if next_row[0] is None else float(next_row[0])
                    next_low = None if next_row[1] is None else float(next_row[1])
                    next_close = float(next_row[2])
                    verified_next = self._load_verified_sina_hfq_row(
                        symbol_str, next_td
                    )
                    basis_verified = (
                        verified_next is not None
                        and self._close_matches(next_close, verified_next["close"])
                        and (
                            verified_next["high"] is None
                            or self._close_matches(next_high, verified_next["high"])
                        )
                        and (
                            verified_next["low"] is None
                            or self._close_matches(next_low, verified_next["low"])
                        )
                    )
                    if basis_verified:
                        last_close = float(last["close"])
                        calc_pct = (next_close / last_close - 1.0) * 100.0
                        calc_chg = next_close - last_close
                        calc_amp = (
                            (next_high - next_low) / last_close * 100.0
                            if next_high is not None and next_low is not None
                            else None
                        )
                        stored_amp = None if next_row[3] is None else float(next_row[3])
                        stored_pct = None if next_row[4] is None else float(next_row[4])
                        stored_chg = None if next_row[5] is None else float(next_row[5])
                        needs_update = (
                            stored_pct is None
                            or abs(stored_pct - calc_pct) > 1e-4
                            or stored_chg is None
                            or abs(stored_chg - calc_chg) > 1e-4
                            or (
                                calc_amp is not None
                                and (
                                    stored_amp is None
                                    or abs(stored_amp - calc_amp) > 1e-4
                                )
                            )
                        )
                        if needs_update:
                            upd = db.execute(
                                text(
                                    """
                                    UPDATE daily_bars
                                    SET amplitude = COALESCE(:amplitude, daily_bars.amplitude),
                                        pct_change = :pct_change,
                                        change = :change,
                                        cached_at = NOW()
                                    WHERE symbol = :symbol
                                      AND trade_date = :trade_date
                                      AND close IS NOT DISTINCT FROM :expected_close
                                      AND high IS NOT DISTINCT FROM :expected_high
                                      AND low IS NOT DISTINCT FROM :expected_low
                                      AND (
                                          (:amplitude IS NOT NULL AND amplitude IS DISTINCT FROM :amplitude)
                                          OR pct_change IS DISTINCT FROM :pct_change
                                          OR change IS DISTINCT FROM :change
                                      )
                                    """
                                ),
                                {
                                    "symbol": symbol_str,
                                    "trade_date": next_td,
                                    "amplitude": calc_amp,
                                    "pct_change": calc_pct,
                                    "change": calc_chg,
                                    "expected_close": next_close,
                                    "expected_high": next_high,
                                    "expected_low": next_low,
                                },
                            )
                            if (upd.rowcount or 0) > 0:
                                updated_next_derived.add(next_td)

            # 真实可阻塞 DML（INSERT/UPDATE）执行完成后、仍可整体回滚且提交前，
            # 再以产生本次决定的已发布日历版本结算：若等待期间共享日历已变更，
            # 直接回滚放弃整笔旧写、不登记已落库，交由锁外重算。
            if (
                expected_cal_rev is not None
                and self._get_calendar_revision("SSE") != expected_cal_rev
            ):
                _PERSIST_STATE_LOCAL.calendar_stale = True
                db.rollback()
                return False

            db.commit()
            derived_done = {
                item["trade_date"]
                for item in payload
                if item["pct_change"] is not None and item["change"] is not None
            } | updated_next_derived
            self._mark_dates_persisted(
                symbol_str,
                {item["trade_date"] for item in payload},
                derived_done,
                retracted_dates=retracted_done,
            )
            ok = True
        except Exception:
            db.rollback()
            logger.warning("daily_bars 落库失败 | symbol=%s", symbol, exc_info=True)
            return False
        finally:
            db.close()

        for def_prev, def_next in deferred_pairs:
            self._backfill_adjacent_derived_after_commit(symbol_str, def_prev, def_next)
        return ok

    @staticmethod
    def _prepare_daily_bars_df(df: pd.DataFrame | None) -> pd.DataFrame:
        if df is None or df.empty:
            return pd.DataFrame()
        prepared = df.copy()
        if "date" in prepared.columns:
            prepared["date"] = prepared["date"].astype(str).str.slice(0, 10)
            if "__bt_date_key" in prepared.columns:
                bt_keys = prepared["__bt_date_key"].astype("string").fillna("")
                missing_mask = bt_keys.str.strip().eq("")
                prepared["__bt_date_key"] = bt_keys
                if missing_mask.any():
                    prepared.loc[missing_mask, "__bt_date_key"] = prepared.loc[
                        missing_mask, "date"
                    ]
            else:
                prepared["__bt_date_key"] = prepared["date"]
        if "__bt_date_key" in prepared.columns:
            prepared["__bt_date_key"] = (
                prepared["__bt_date_key"].astype(str).str.slice(0, 10)
            )
            prepared = prepared[prepared["__bt_date_key"] != ""].reset_index(drop=True)
        return prepared

    @staticmethod
    def _has_non_empty_column(df: pd.DataFrame | None, column: str) -> bool:
        if df is None or df.empty or column not in df.columns:
            return False
        return pd.to_numeric(df[column], errors="coerce").notna().any()

    def _enrich_daily_fields_with_stockdb(
        self,
        df: pd.DataFrame | None,
        symbol_6: str,
        start_date: str,
        end_date: str,
    ) -> pd.DataFrame | None:
        prepared = self._prepare_daily_bars_df(df)
        if prepared.empty or not settings.stockdb_enabled:
            return df
        missing_columns = [
            column
            for column in ("turnover_rate", "amplitude", "pct_change")
            if not self._has_non_empty_column(prepared, column)
        ]
        if not missing_columns:
            return df

        stockdb_result = _get_stockdb_provider().get_daily_bars(
            symbol_6,
            start_date,
            end_date,
            adjust="none",
        )
        if stockdb_result.status != ProviderStatus.OK or not isinstance(
            stockdb_result.data, pd.DataFrame
        ):
            return df
        stockdb_df = self._prepare_daily_bars_df(stockdb_result.data)
        if stockdb_df.empty:
            return df

        enriched = prepared.copy()
        stockdb_by_date = stockdb_df.set_index("__bt_date_key")
        for column in ("turnover_rate", "amplitude", "pct_change"):
            if column not in stockdb_by_date.columns:
                continue
            if column not in enriched.columns:
                enriched[column] = pd.NA
            mapped = enriched["__bt_date_key"].map(stockdb_by_date[column])
            current = pd.to_numeric(enriched[column], errors="coerce")
            enriched.loc[current.isna() & mapped.notna(), column] = mapped[
                current.isna() & mapped.notna()
            ]
        return enriched

    @staticmethod
    def _normalize_daily_adjust(adjust: str | None) -> str:
        normalized = str(adjust or "").strip().lower()
        if normalized in ("", "raw", "none"):
            return ""
        return normalized

    @staticmethod
    def _normalize_date_str(value: str) -> str:
        if not isinstance(value, str):
            raise TypeError(f"日期参数须为字符串，收到 {type(value).__name__}")
        text_val = value.strip()
        if len(text_val) == 8 and text_val.isdigit():
            return f"{text_val[:4]}-{text_val[4:6]}-{text_val[6:]}"
        return text_val[:10]

    @staticmethod
    def _finalize_daily_bars_df(
        df: pd.DataFrame | None,
        req_sd: str,
        req_ed: str,
        *,
        expected_trade_dates: list[str] | None = None,
        proven_prev_map: dict[str, str] | None = None,
    ) -> pd.DataFrame:
        prepared = BarsProvider._prepare_daily_bars_df(df)
        if prepared.empty:
            return prepared
        closed_gaps = (
            [
                (prev_d, target_d)
                for target_d, prev_d in proven_prev_map.items()
                if prev_d
                and target_d
                and prev_d < target_d
                and prev_d < req_ed
                and target_d > req_sd
            ]
            if expected_trade_dates is None and proven_prev_map
            else []
        )

        def _not_ruled_out(date_series: pd.Series) -> pd.Series:
            keep = pd.Series(True, index=date_series.index)
            for gap_prev, gap_target in closed_gaps:
                keep &= ~((date_series > gap_prev) & (date_series < gap_target))
            return keep

        if "__bt_date_key" in prepared.columns:
            prepared = (
                prepared.drop_duplicates(subset=["__bt_date_key"], keep="last")
                .sort_values("__bt_date_key")
                .reset_index(drop=True)
            )
            prepared = prepared[
                (prepared["__bt_date_key"] >= req_sd)
                & (prepared["__bt_date_key"] <= req_ed)
            ].reset_index(drop=True)
            if not prepared.empty:
                if expected_trade_dates is not None:
                    valid_set = set(expected_trade_dates)
                    prepared = prepared[
                        prepared["__bt_date_key"].isin(valid_set)
                    ].reset_index(drop=True)
                elif closed_gaps:
                    prepared = prepared[
                        _not_ruled_out(prepared["__bt_date_key"])
                    ].reset_index(drop=True)
        elif "date" in prepared.columns:
            prepared = prepared[
                (prepared["date"] >= req_sd) & (prepared["date"] <= req_ed)
            ].reset_index(drop=True)
            if not prepared.empty:
                date_str = prepared["date"].astype(str).str.slice(0, 10)
                if expected_trade_dates is not None:
                    valid_set = set(expected_trade_dates)
                    prepared = prepared[date_str.isin(valid_set)].reset_index(
                        drop=True
                    )
                elif closed_gaps:
                    prepared = prepared[_not_ruled_out(date_str)].reset_index(
                        drop=True
                    )
        return prepared

    def _get_expected_trade_dates(
        self, start_date: str, end_date: str
    ) -> list[str] | None:
        req_sd = self._normalize_date_str(start_date)
        req_ed = self._normalize_date_str(end_date)
        calendar_result = self.get_trade_calendar(req_sd, req_ed)
        if not calendar_result.available or calendar_result.data is None:
            _CALENDAR_STATE_LOCAL.unverified_reason = (
                f"trade_calendar_{calendar_result.status.value}"
            )
            return None
        query_info = calendar_result.query_info or {}
        if query_info.get("coverage_complete") is False:
            _CALENDAR_STATE_LOCAL.unverified_reason = (
                "trade_calendar_coverage_incomplete"
            )
            return None
        if (
            calendar_result.status == ProviderStatus.DEGRADED
            and "coverage_complete" not in query_info
        ):
            _CALENDAR_STATE_LOCAL.unverified_reason = "trade_calendar_degraded"
            return None
        _CALENDAR_STATE_LOCAL.unverified_reason = None
        return [str(d)[:10] for d in calendar_result.data]

    def _inspect_expected_trade_dates(
        self, req_sd: str, req_ed: str
    ) -> tuple[list[str] | None, str | None]:
        expected, reason, _ = self._inspect_expected_trade_dates_with_rev(
            req_sd, req_ed
        )
        return expected, reason

    def _inspect_expected_trade_dates_with_rev(
        self, req_sd: str, req_ed: str
    ) -> tuple[list[str] | None, str | None, str]:
        """解析期望交易日列表并返回真实生成该结果时的日历版本凭据（绝不事后另读）。"""
        _CALENDAR_STATE_LOCAL.unverified_reason = None
        _CALENDAR_STATE_LOCAL.last_cal_rev = None
        pre_rev = self._get_calendar_revision("SSE")
        expected = self._get_expected_trade_dates(req_sd, req_ed)
        birth_rev = getattr(_CALENDAR_STATE_LOCAL, "last_cal_rev", None) or pre_rev
        if expected is not None:
            return expected, None, birth_rev
        reason = (
            getattr(_CALENDAR_STATE_LOCAL, "unverified_reason", None)
            or "trade_calendar_unverified"
        )
        return None, reason, birth_rev

    def _inspect_interval_calendar_facts(
        self, req_sd: str, req_ed: str, *, exchange: str = "SSE"
    ) -> _IntervalCalendarFacts:
        """统一解析请求区间的整窗交易日历与窗内交易所级已证实休市/开市/相邻事实（不额外放大远端请求）。"""
        expected, reason, birth_rev = self._inspect_expected_trade_dates_with_rev(
            req_sd, req_ed
        )
        if expected is not None:
            proven_prev = {
                expected[idx]: expected[idx - 1]
                for idx in range(1, len(expected))
                if expected[idx - 1] < expected[idx]
            }
            return _IntervalCalendarFacts(
                expected_trade_dates=expected,
                unverified_reason=None,
                cal_rev=birth_rev,
                proven_prev_map=proven_prev,
                proven_open_dates=frozenset(expected),
            )

        custom_expected = (
            getattr(self._get_expected_trade_dates, "__func__", None)
            is not BarsProvider._get_expected_trade_dates
        )
        if custom_expected:
            return _IntervalCalendarFacts(
                expected_trade_dates=None,
                unverified_reason=reason,
                cal_rev=birth_rev,
                proven_prev_map={},
                proven_open_dates=frozenset(),
            )

        shared_prev_map, _, shared_date_set, shared_gm_tok = (
            self._get_shared_gm_adjacent_state_with_token(exchange)
        )
        _, birth_gm_tok = self._parse_calendar_rev_tokens(birth_rev)
        if (
            isinstance(shared_gm_tok, str)
            and isinstance(birth_gm_tok, str)
            and shared_gm_tok != birth_gm_tok
        ):
            expected, reason, birth_rev = self._inspect_expected_trade_dates_with_rev(
                req_sd, req_ed
            )
            if expected is not None:
                proven_prev = {
                    expected[idx]: expected[idx - 1]
                    for idx in range(1, len(expected))
                    if expected[idx - 1] < expected[idx]
                }
                return _IntervalCalendarFacts(
                    expected_trade_dates=expected,
                    unverified_reason=None,
                    cal_rev=birth_rev,
                    proven_prev_map=proven_prev,
                    proven_open_dates=frozenset(expected),
                )
            shared_prev_map, _, shared_date_set, shared_gm_tok = (
                self._get_shared_gm_adjacent_state_with_token(exchange)
            )

        all_prev: dict[str, str] = dict(shared_prev_map)
        all_open: set[str] = set(shared_date_set)
        lock, _, _, adj_pairs, _ = self._get_calendar_state_store()
        with lock:
            existing_adj = adj_pairs.get(exchange)
            if existing_adj is not None and existing_adj[0] == birth_rev:
                for next_d, prev_d in existing_adj[2].items():
                    if next_d not in all_prev and prev_d < next_d:
                        all_prev[next_d] = prev_d
                        all_open.add(prev_d)
                        all_open.add(next_d)

        scoped_prev = {
            target_d: prev_d
            for target_d, prev_d in all_prev.items()
            if prev_d and target_d and prev_d < target_d and prev_d <= req_ed and target_d >= req_sd
        }
        scoped_open = frozenset(d for d in all_open if req_sd <= d <= req_ed)
        return _IntervalCalendarFacts(
            expected_trade_dates=None,
            unverified_reason=reason,
            cal_rev=birth_rev,
            proven_prev_map=scoped_prev,
            proven_open_dates=scoped_open,
        )

    def get_published_intraday_calendar_state(
        self,
        start_date: str,
        end_date: str,
        *,
        exchange: str = "SSE",
    ) -> tuple[str, list[str] | None, dict[str, str], frozenset[str]]:
        """只读获取已发布的交易所级日历事实供盘中策略整池历史视图使用（零远端行情/日历请求）。"""
        req_sd = self._normalize_date_str(start_date)
        req_ed = self._normalize_date_str(end_date)
        for _attempt in range(2):
            cal_rev = self._get_calendar_revision(exchange)
            shared_prev_map, _, shared_date_set, _ = (
                self._get_shared_gm_adjacent_state_with_token(exchange)
            )
            self._prune_local_gm_positive_dates_against_gaps(
                shared_prev_map, exchange=exchange
            )
            expected_trade_dates = self._resolve_exact_shared_gm_range_from_state(
                req_sd,
                req_ed,
                shared_prev_map,
                shared_date_set,
                allow_chain=True,
            )
            static_prev_edge: tuple[str, str] | None = None
            if expected_trade_dates is None:
                try:
                    raw_static = self._get_disk_cache().get_static(
                        f"trade_calendar_{exchange}", ttl_seconds=7 * 24 * 60 * 60
                    )
                except (
                    AttributeError,
                    KeyError,
                    OSError,
                    RuntimeError,
                    TypeError,
                    ValueError,
                ):
                    raw_static = None
                if isinstance(raw_static, list) and raw_static:
                    prev_s = ""
                    clean = True
                    for item in raw_static:
                        if (
                            not isinstance(item, str)
                            or len(item) != 10
                            or item[4] != "-"
                            or item[7] != "-"
                            or item <= prev_s
                        ):
                            clean = False
                            break
                        prev_s = item
                    norm_static = (
                        raw_static
                        if clean
                        else sorted(
                            {self._normalize_date_str(str(d)) for d in raw_static if d}
                        )
                    )
                    if (
                        norm_static
                        and norm_static[0] <= req_sd
                        and norm_static[-1] >= req_ed
                    ):
                        lo_i = bisect_left(norm_static, req_sd)
                        hi_i = bisect_right(norm_static, req_ed)
                        cand_slice = norm_static[lo_i:hi_i]
                        all_gm_pos = self._get_gm_positive_trade_dates(exchange) | set(
                            shared_date_set
                        )
                        if not self._find_gm_contradicted_missing_dates(
                            cand_slice,
                            all_gm_pos,
                            window_start=req_sd,
                            window_end=req_ed,
                        ) and not self._find_shared_gm_extra_dates_in_gaps(
                            cand_slice,
                            shared_prev_map,
                            window_start=req_sd,
                            window_end=req_ed,
                        ):
                            expected_trade_dates = cand_slice
                            if lo_i > 0 and cand_slice:
                                static_prev_edge = (
                                    cand_slice[0],
                                    norm_static[lo_i - 1],
                                )

            if expected_trade_dates is not None:
                proven_prev_map = {
                    expected_trade_dates[idx]: expected_trade_dates[idx - 1]
                    for idx in range(1, len(expected_trade_dates))
                    if expected_trade_dates[idx - 1] < expected_trade_dates[idx]
                }
                if (
                    static_prev_edge is not None
                    and static_prev_edge[0] not in proven_prev_map
                    and static_prev_edge[1] < static_prev_edge[0]
                ):
                    proven_prev_map[static_prev_edge[0]] = static_prev_edge[1]
                proven_open_dates = frozenset(expected_trade_dates)
            else:
                all_prev: dict[str, str] = dict(shared_prev_map)
                all_open: set[str] = set(shared_date_set)
                lock, _, _, adj_pairs, _ = self._get_calendar_state_store()
                with lock:
                    existing_adj = adj_pairs.get(exchange)
                    if existing_adj is not None and existing_adj[0] == cal_rev:
                        for next_d, prev_d in existing_adj[2].items():
                            if next_d not in all_prev and prev_d < next_d:
                                all_prev[next_d] = prev_d
                                all_open.add(prev_d)
                                all_open.add(next_d)
                proven_prev_map = {
                    target_d: prev_d
                    for target_d, prev_d in all_prev.items()
                    if prev_d
                    and target_d
                    and prev_d < target_d
                    and prev_d <= req_ed
                    and target_d >= req_sd
                }
                proven_open_dates = frozenset(
                    d for d in all_open if req_sd <= d <= req_ed
                )

            if self._get_calendar_revision(exchange) == cal_rev or _attempt == 1:
                return cal_rev, expected_trade_dates, proven_prev_map, proven_open_dates
        return cal_rev, expected_trade_dates, proven_prev_map, proven_open_dates

    def get_intraday_pool_revisions(
        self,
        symbols: list[str],
        *,
        adjust: str = "hfq",
        exchange: str = "SSE",
    ) -> tuple[str, dict[str, str]]:
        """盘中备池入口单次批量管道获取当前已发布日历版本与整池各标的规范后复权行情版本。"""
        sym_6s = [self._to_symbol_6(s) for s in symbols]
        unique_6s = list(dict.fromkeys(s for s in sym_6s if s))
        disk_cache = self._get_disk_cache()
        if _disk_supports(disk_cache, "get_intraday_pool_tokens"):
            try:
                static_tok, gm_tok, raw_bar_toks = disk_cache.get_intraday_pool_tokens(
                    unique_6s, adjust, exchange
                )
                if isinstance(raw_bar_toks, dict):
                    cal_rev = self._compose_calendar_rev(
                        exchange,
                        static_tok if isinstance(static_tok, str) else None,
                        gm_prev_token=gm_tok if isinstance(gm_tok, str) else None,
                        resolve_gm_prev=False,
                    )
                    bar_revs = {
                        s6: self._compose_daily_bars_rev(
                            s6,
                            adjust,
                            raw_bar_toks.get(s6)
                            if isinstance(raw_bar_toks.get(s6), str)
                            else None,
                        )
                        for s6 in unique_6s
                    }
                    return cal_rev, bar_revs
            except (
                AttributeError,
                KeyError,
                OSError,
                RuntimeError,
                TypeError,
                ValueError,
            ):
                pass
        cal_rev = self._get_calendar_revision(exchange)
        raw_toks: dict[str, str | None] = {}
        if unique_6s and _disk_supports(disk_cache, "get_daily_bars_tokens_batch"):
            try:
                fetched = disk_cache.get_daily_bars_tokens_batch(unique_6s, adjust)
                if isinstance(fetched, dict):
                    raw_toks = fetched
            except (
                AttributeError,
                KeyError,
                OSError,
                RuntimeError,
                TypeError,
                ValueError,
            ):
                raw_toks = {}
        bar_revs = {
            s6: self._get_daily_bars_revision(
                s6,
                adjust,
                precomputed_disk_token=(
                    raw_toks.get(s6) if isinstance(raw_toks.get(s6), str) else None
                ),
            )
            for s6 in unique_6s
        }
        return cal_rev, bar_revs

    @classmethod
    def _extract_verified_sina_hfq_map(
        cls,
        df: pd.DataFrame | None,
        start_date: str,
        end_date: str,
    ) -> dict[str, dict[str, Any]]:
        if not isinstance(df, pd.DataFrame) or df.empty or "close" not in df.columns:
            return {}
        prepared = cls._prepare_daily_bars_df(df)
        if prepared.empty:
            return {}
        col = "__bt_date_key" if "__bt_date_key" in prepared.columns else "date"
        if col not in prepared.columns:
            return {}
        sd = start_date[:10]
        ed = end_date[:10]
        matched = prepared[
            (prepared[col].astype(str).str[:10] >= sd)
            & (prepared[col].astype(str).str[:10] <= ed)
        ]
        if matched.empty:
            return {}
        rows_by_date: dict[str, dict[str, Any]] = {}
        for _, row in matched.iterrows():
            td = str(row.get(col) or "").strip()[:10]
            if not td:
                continue

            def _f(name: str, cur_row: pd.Series = row) -> float | None:
                raw_val = cur_row.get(name)
                if raw_val is None or pd.isna(raw_val):
                    return None
                try:
                    num = float(raw_val)
                except (TypeError, ValueError):
                    return None
                return num if math.isfinite(num) else None

            close_val = _f("close")
            if close_val is None or close_val <= 0:
                continue
            vol_f = _f("volume")
            rows_by_date[td] = {
                "open": _f("open"),
                "high": _f("high"),
                "low": _f("low"),
                "close": close_val,
                "volume": None if vol_f is None else int(vol_f),
                "amount": _f("amount"),
                "turnover_rate": _f("turnover_rate"),
            }
        return rows_by_date

    def intraday_frame_matches_canonical_sina(
        self,
        raw_df: pd.DataFrame | None,
        canon_df: pd.DataFrame | None,
        start_date: str,
        end_date: str,
        *,
        expected_trade_dates: list[str] | None = None,
        proven_prev_map: dict[str, str] | None = None,
    ) -> bool:
        """核对盘中从 PG 读取的历史帧是否与当前生效日历下的规范 sina-v2 快照全部源字段一致。

        逐一比对 PG 持久化且策略消费的 7 个源字段（open/high/low/close/volume/amount/turnover_rate），
        不以 PG 派生三列或 DataFrame 辅助列判定；任一字段未追平前返回 False，
        保证 PG 滞后于 Redis 时不会误将新版本令牌贴在旧 PG 帧上。
        """
        if not isinstance(canon_df, pd.DataFrame) or canon_df.empty:
            return True
        req_sd = self._normalize_date_str(start_date)
        req_ed = self._normalize_date_str(end_date)
        eff_canon = self._finalize_daily_bars_df(
            canon_df,
            req_sd,
            req_ed,
            expected_trade_dates=expected_trade_dates,
            proven_prev_map=proven_prev_map,
        )
        if eff_canon.empty:
            return True
        canon_map = self._extract_verified_sina_hfq_map(eff_canon, req_sd, req_ed)
        if not canon_map:
            return True
        raw_map = self._extract_verified_sina_hfq_map(raw_df, req_sd, req_ed)
        for td, c_row in canon_map.items():
            r_row = raw_map.get(td)
            if r_row is None:
                return False
            if not self._close_matches(r_row["close"], c_row["close"]):
                return False
            for col in ("open", "high", "low", "amount", "turnover_rate"):
                c_val = c_row[col]
                if c_val is not None and not self._close_matches(r_row[col], c_val):
                    return False
            if c_row["volume"] is not None and r_row["volume"] != c_row["volume"]:
                return False
        return True

    def project_intraday_history_frame(
        self,
        symbol: str,
        raw_df: pd.DataFrame | None,
        start_date: str,
        end_date: str,
        *,
        expected_trade_dates: list[str] | None = None,
        proven_prev_map: dict[str, str] | None = None,
        preloaded_verified_df: pd.DataFrame | None = None,
    ) -> pd.DataFrame:
        """按已发布交易所日历事实将未修改的盘中历史帧投影为策略可见视图（不删改存量 PG/Redis）。

        - 保留原始输入 DataFrame 不变；
        - 仅剔除已被完整日历或窗内已证休市空隙否定的休市日，外沿未知日完整保留；
        - 仅当目标日与已证前一交易日均能归属同一新浪后复权基准且价格吻合时重算
          `pct_change`/`amplitude`/`change`；若无法证明同基准但中间休市日已被剔除或
          窗内已证前交易日缺失，则清空失效旧派生列，绝不把来源不明的存量价盲目当同一基准。
        """
        if raw_df is None or raw_df.empty or "date" not in raw_df.columns:
            return pd.DataFrame() if raw_df is None else raw_df.copy()

        req_sd = self._normalize_date_str(start_date)
        req_ed = self._normalize_date_str(end_date)
        symbol_6 = self._to_symbol_6(symbol)

        df = raw_df.copy()
        date_series = df["date"].astype(str).str.slice(0, 10)
        df = df.assign(_proj_date=date_series)
        df = (
            df[(df["_proj_date"] >= req_sd) & (df["_proj_date"] <= req_ed)]
            .drop_duplicates(subset=["_proj_date"], keep="last")
            .sort_values("_proj_date")
            .reset_index(drop=True)
        )
        if df.empty:
            return df.drop(columns=["_proj_date"])

        original_dates = df["_proj_date"].tolist()
        pmap = proven_prev_map or {}
        if expected_trade_dates is not None:
            valid_set = set(expected_trade_dates)
            df = df[df["_proj_date"].isin(valid_set)].reset_index(drop=True)
        elif pmap:
            closed_gaps = [
                (prev_d, target_d)
                for target_d, prev_d in pmap.items()
                if prev_d and target_d and prev_d < target_d
            ]
            if closed_gaps:
                keep = pd.Series(True, index=df.index)
                for gap_prev, gap_target in closed_gaps:
                    keep &= ~(
                        (df["_proj_date"] > gap_prev)
                        & (df["_proj_date"] < gap_target)
                    )
                df = df[keep].reset_index(drop=True)

        if df.empty:
            return df.drop(columns=["_proj_date"])

        ordered_dates = df["_proj_date"].tolist()
        dropped_dates = set(original_dates) - set(ordered_dates)

        effective_prev_map: dict[str, str] = {}
        if expected_trade_dates is not None:
            for pos in range(1, len(expected_trade_dates)):
                if expected_trade_dates[pos - 1] < expected_trade_dates[pos]:
                    effective_prev_map[expected_trade_dates[pos]] = (
                        expected_trade_dates[pos - 1]
                    )
        for target_d, prev_d in pmap.items():
            if prev_d and target_d and prev_d < target_d:
                effective_prev_map.setdefault(target_d, prev_d)

        check_indices = [
            idx
            for idx, curr_d in enumerate(ordered_dates)
            if curr_d in effective_prev_map
        ]
        if check_indices and "close" in df.columns:
            pair_dates: list[str] = []
            for idx in check_indices:
                curr_d = ordered_dates[idx]
                prev_d = effective_prev_map[curr_d]
                if idx > 0 and ordered_dates[idx - 1] == prev_d:
                    pair_dates.append(prev_d)
                    pair_dates.append(curr_d)
            verified_map = (
                (
                    self._extract_verified_sina_hfq_map(
                        preloaded_verified_df, min(pair_dates), max(pair_dates)
                    )
                    if preloaded_verified_df is not None
                    else self._load_verified_sina_hfq_rows(
                        symbol_6, min(pair_dates), max(pair_dates)
                    )
                )
                if pair_dates
                else {}
            )

            for col in ("pct_change", "amplitude", "change"):
                if col not in df.columns:
                    df[col] = None
                elif pd.api.types.is_integer_dtype(df[col]):
                    df[col] = df[col].astype(float)

            def _to_finite(val: Any) -> float | None:
                if val is None or pd.isna(val):
                    return None
                try:
                    num = float(val)
                except (TypeError, ValueError):
                    return None
                return num if math.isfinite(num) else None

            for idx in check_indices:
                curr_d = ordered_dates[idx]
                prev_d = effective_prev_map[curr_d]
                if idx > 0 and ordered_dates[idx - 1] == prev_d:
                    prev_close = _to_finite(df.at[idx - 1, "close"])
                    curr_close = _to_finite(df.at[idx, "close"])
                    curr_high = (
                        _to_finite(df.at[idx, "high"]) if "high" in df.columns else None
                    )
                    curr_low = (
                        _to_finite(df.at[idx, "low"]) if "low" in df.columns else None
                    )
                    v_prev = verified_map.get(prev_d)
                    v_curr = verified_map.get(curr_d)
                    basis_verified = (
                        v_prev is not None
                        and v_curr is not None
                        and prev_close is not None
                        and prev_close > 0
                        and curr_close is not None
                        and self._close_matches(prev_close, v_prev["close"])
                        and self._close_matches(curr_close, v_curr["close"])
                        and (
                            v_curr["high"] is None
                            or self._close_matches(curr_high, v_curr["high"])
                        )
                        and (
                            v_curr["low"] is None
                            or self._close_matches(curr_low, v_curr["low"])
                        )
                    )
                    if basis_verified:
                        assert prev_close is not None and curr_close is not None
                        df.at[idx, "pct_change"] = (
                            curr_close / prev_close - 1.0
                        ) * 100.0
                        df.at[idx, "change"] = curr_close - prev_close
                        df.at[idx, "amplitude"] = (
                            (curr_high - curr_low) / prev_close * 100.0
                            if curr_high is not None and curr_low is not None
                            else None
                        )
                    elif any(prev_d < d < curr_d for d in dropped_dates):
                        df.at[idx, "pct_change"] = None
                        df.at[idx, "amplitude"] = None
                        df.at[idx, "change"] = None
                elif prev_d >= req_sd:
                    df.at[idx, "pct_change"] = None
                    df.at[idx, "amplitude"] = None
                    df.at[idx, "change"] = None

        return df.drop(columns=["_proj_date"])

    def _resolve_verified_adjacent_trade_date(
        self, anchor_date: str, *, direction: int, exchange: str = "SSE"
    ) -> str | None:
        """基于交易所级共享已证相邻映射与局部交易日历证明解析紧邻前（direction=-1）或后（direction=+1）交易日。

        优先消费跨进程共享的 GM 已证相邻交易日（先于旧宽窗缓存与按标的缓存捷径），
        无共享证明时沿用短窗（4/15/31 天）查询并验证 [cand, anchor]（或 [anchor, cand]）
        完整覆盖且中间不含其他交易日。
        """
        anchor = self._normalize_date_str(anchor_date)
        try:
            anchor_dt = date.fromisoformat(anchor)
        except ValueError:
            return None

        custom_expected = (
            getattr(self._get_expected_trade_dates, "__func__", None)
            is not BarsProvider._get_expected_trade_dates
        )
        if not custom_expected:
            shared_adj = self._get_shared_gm_prev_trade_date(
                anchor, direction=direction, exchange=exchange
            )
            if shared_adj is not None:
                return shared_adj
        for span in (4, 15, 31):
            if direction < 0:
                lo = (anchor_dt - timedelta(days=span)).isoformat()
                hi = anchor
            else:
                lo = anchor
                hi = (anchor_dt + timedelta(days=span)).isoformat()

            if custom_expected:
                expected, _ = self._inspect_expected_trade_dates(lo, hi)
                if expected is None:
                    continue
                cands = (
                    [d for d in expected if d < anchor]
                    if direction < 0
                    else [d for d in expected if d > anchor]
                )
                if cands:
                    return cands[-1] if direction < 0 else cands[0]
                continue

            cal_res = self.get_trade_calendar(lo, hi)
            if not cal_res.available or cal_res.data is None:
                continue
            info = cal_res.query_info or {}
            dates = sorted({str(d).strip()[:10] for d in cal_res.data if d})
            cands = (
                [d for d in dates if d < anchor]
                if direction < 0
                else [d for d in dates if d > anchor]
            )
            if not cands:
                if info.get("coverage_complete") is True:
                    continue
                actual_min = info.get("actual_min_date")
                actual_max = info.get("actual_max_date")
                if direction < 0 and (
                    not actual_max
                    or actual_max < anchor
                    or not actual_min
                    or actual_min > lo
                ):
                    return None
                if direction > 0 and (
                    not actual_min
                    or actual_min > anchor
                    or not actual_max
                    or actual_max < hi
                ):
                    return None
                continue

            cand = cands[-1] if direction < 0 else cands[0]
            if info.get("coverage_complete") is True:
                return cand
            sub_lo, sub_hi = (cand, anchor) if direction < 0 else (anchor, cand)
            sub_expected, _ = self._inspect_expected_trade_dates(sub_lo, sub_hi)
            if sub_expected is not None and cand in sub_expected:
                in_between = [d for d in sub_expected if sub_lo < d < sub_hi]
                if not in_between:
                    return cand
            return None
        return None

    def _resolve_verified_prev_from_cached_raw(
        self,
        symbol: str,
        anchor_date: str,
        *,
        after_date: str | None = None,
    ) -> str | None:
        """从共享未复权缓存中检查最近 < anchor_date（且严格晚于 ``after_date``）的候选日，
        仅当与当前主源/次源一致的局部日历证实 [cand, anchor_date] 之间无其他交易日时采信。
        绝不以“存在报价”替代交易日证明。
        """
        anchor = self._normalize_date_str(anchor_date)
        after_norm = self._normalize_date_str(after_date) if after_date else None
        try:
            anchor_dt = date.fromisoformat(anchor)
        except ValueError:
            return None
        symbol_6 = self._to_symbol_6(symbol)
        lo = (anchor_dt - timedelta(days=31)).isoformat()
        if after_norm is not None:
            try:
                after_next = (date.fromisoformat(after_norm) + timedelta(days=1)).isoformat()
            except ValueError:
                after_next = after_norm
            lo = max(lo, after_next)
        hi = (anchor_dt - timedelta(days=1)).isoformat()
        if lo > hi:
            return None
        try:
            df = self._get_disk_cache().get_daily_bars_partial(
                symbol_6, lo, hi, ""
            )
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            return None
        if not isinstance(df, pd.DataFrame) or df.empty:
            return None
        dates = sorted(
            d
            for d in self._extract_df_dates(self._prepare_daily_bars_df(df))
            if d < anchor and (after_norm is None or d > after_norm)
        )
        if not dates:
            return None
        candidates = list(reversed(dates))[:3] if after_norm is not None else [dates[-1]]
        for cand in candidates:
            # 若本进程此前从非主源缓存了不含 cand 的窄窗条目，清掉该单条再由局部日历重验一次，
            # 防止旧次源缓存阻止主源证实同伴新发布的更近交易日。
            pair_key = ("trade_calendar", cand, anchor, "SSE")
            lock, _, entry_revs, _, _ = self._get_calendar_state_store()
            with lock:
                cached_entry = self._cache.get(pair_key)
                if (
                    isinstance(cached_entry, tuple)
                    and len(cached_entry) >= 2
                    and isinstance(cached_entry[1], ProviderResult)
                    and isinstance(cached_entry[1].data, list)
                    and (cached_entry[1].query_info or {}).get("source") != "gm_provider"
                    and cand not in {str(x).strip()[:10] for x in cached_entry[1].data}
                ):
                    self._cache.pop(pair_key, None)
                    entry_revs.pop(pair_key, None)
            sub_expected, _ = self._inspect_expected_trade_dates(cand, anchor)
            if sub_expected is not None and cand in sub_expected:
                in_between = [d for d in sub_expected if cand < d < anchor]
                if not in_between:
                    return cand
        return None

    def _resolve_verified_sell_fallback_dates(
        self, end_date: str, *, exchange: str = "SSE"
    ) -> list[str] | None:
        """卖出兜底最近日线的局部日历证明：优先消费交易所级共享 GM 已证前一交易日，
        确保与买单昨收使用同一交易日判定；无共享证明时当日为交易日则依次尝试
        [当日, 已验证前一交易日]，当日确认休市仅尝试最近已验证交易日，不可验证返 None。
        """
        target = self._normalize_date_str(end_date)
        custom_expected = (
            getattr(self._get_expected_trade_dates, "__func__", None)
            is not BarsProvider._get_expected_trade_dates
        )
        if not custom_expected:
            shared_prev = self._get_shared_gm_prev_trade_date(
                target, direction=-1, exchange=exchange
            )
            if shared_prev is not None:
                return [target, shared_prev]
        end_expected, _ = self._inspect_expected_trade_dates(target, target)
        if end_expected is None:
            return None
        prev_td = self._resolve_verified_adjacent_trade_date(
            target, direction=-1, exchange=exchange
        )
        if target in end_expected:
            return [target, prev_td] if prev_td is not None else [target]
        return [prev_td] if prev_td is not None else []

    def _resolve_daily_mem_ttl(self, result: ProviderResult) -> int:
        info = result.query_info or {}
        if info.get("coverage_status") == "calendar_unverified":
            return self._UNVERIFIED_DAILY_BARS_MEM_TTL_SECONDS
        if result.status == ProviderStatus.DEGRADED:
            return self._DEGRADED_DAILY_BARS_MEM_TTL_SECONDS
        return self._OK_DAILY_BARS_MEM_TTL_SECONDS

    _COVERAGE_ONLY_DEGRADE_REASONS: tuple[str, ...] = (
        "交易日历覆盖不可验证，无法确认日线区间是否缺日",
        "缓存中仍存在缺失交易日数据",
        "增量拉取后仍存在缺失交易日数据",
        "拉取后仍存在缺失交易日数据",
        "备源拉取后仍存在缺失交易日数据",
    )

    @staticmethod
    def _attach_coverage_metadata(
        result: ProviderResult,
        dates: set[str],
        expected_trade_dates: list[str] | None,
        calendar_unverified_reason: str | None,
        missing_reason_text: str,
    ) -> ProviderResult:
        """按最终交付帧日期集合与已验证交易日历统一计算覆盖元数据。

        幂等且可重复调用：若合并或对账后最终帧已补齐缺日，则清除旧缺日列表与仅因缺日
        产生的降级理由并在无其他降级原因时恢复 OK；真实备源或其他降级理由一律保留。
        """
        info = dict(result.query_info or {})
        coverage_reason_set = set(BarsProvider._COVERAGE_ONLY_DEGRADE_REASONS)
        if missing_reason_text:
            coverage_reason_set.add(missing_reason_text)
        raw_parts = [
            part.strip()
            for part in str(result.degrade_reason or "").split("；")
            if part and part.strip()
        ]
        non_coverage_parts = list(
            dict.fromkeys(p for p in raw_parts if p not in coverage_reason_set)
        )
        had_coverage_only_reason = any(p in coverage_reason_set for p in raw_parts)

        if expected_trade_dates is None:
            info.pop("missing_trade_dates", None)
            info["coverage_status"] = "calendar_unverified"
            info["coverage_complete"] = False
            if calendar_unverified_reason:
                info["calendar_unverified_reason"] = calendar_unverified_reason
            unverified_text = "交易日历覆盖不可验证，无法确认日线区间是否缺日"
            parts = [*non_coverage_parts, unverified_text]
            return ProviderResult(
                status=ProviderStatus.DEGRADED,
                data=result.data,
                query_info=info,
                degrade_reason="；".join(parts),
                error_message=result.error_message,
            )

        info.pop("calendar_unverified_reason", None)
        missing = sorted(set(expected_trade_dates) - dates)
        if missing:
            info["coverage_status"] = "known_missing_dates"
            info["coverage_complete"] = False
            info["missing_trade_dates"] = missing
            parts = [*non_coverage_parts, missing_reason_text]
            return ProviderResult(
                status=ProviderStatus.DEGRADED,
                data=result.data,
                query_info=info,
                degrade_reason="；".join(parts),
                error_message=result.error_message,
            )

        info.pop("missing_trade_dates", None)
        info["coverage_status"] = "verified_complete"
        info["coverage_complete"] = True
        if non_coverage_parts:
            final_status = ProviderStatus.DEGRADED
            final_reason: str | None = "；".join(non_coverage_parts)
        elif had_coverage_only_reason and result.status == ProviderStatus.DEGRADED:
            final_status = ProviderStatus.OK
            final_reason = None
        else:
            final_status = result.status
            final_reason = None if had_coverage_only_reason else result.degrade_reason
        return ProviderResult(
            status=final_status,
            data=result.data,
            query_info=info,
            degrade_reason=final_reason,
            error_message=result.error_message,
        )

    @staticmethod
    def _build_missing_trade_ranges(
        expected_dates: list[str],
        actual_dates: set[str],
    ) -> list[tuple[str, str]]:
        missing_ranges: list[tuple[str, str]] = []
        start: str | None = None
        previous: str | None = None
        for trade_date in expected_dates:
            if trade_date in actual_dates:
                if start is not None and previous is not None:
                    missing_ranges.append((start, previous))
                    start = None
                    previous = None
                continue
            if start is None:
                start = trade_date
            previous = trade_date
        if start is not None and previous is not None:
            missing_ranges.append((start, previous))
        return missing_ranges

    # ------------------------------------------------------------------
    # 日线 fetch helpers
    # ------------------------------------------------------------------

    def _fetch_daily_bars_sina(
        self,
        symbol_6: str,
        _sd: str,
        _ed: str,
        adjust: str,
        query: dict,
    ) -> ProviderResult:
        """通过新浪源获取日线数据（外层只负责日级 worker 耗时埋点）。"""
        started = time.perf_counter()
        result: ProviderResult | None = None
        try:
            result = self._fetch_daily_bars_sina_impl(symbol_6, _sd, _ed, adjust, query)
            return result
        finally:
            _record_price_attempt("sina", result, self._normalize_date_str(_ed))
            perf.observe_call(
                "daily_bars_sina_http",
                time.perf_counter() - started,
                _result_source(result),
            )

    def _fetch_daily_bars_sina_impl(
        self,
        symbol_6: str,
        _sd: str,
        _ed: str,
        adjust: str,
        query: dict,
    ) -> ProviderResult:
        """通过新浪源获取日线数据。"""
        try:
            sina_symbol = self._to_sina_symbol(symbol_6)
            df_sina = self._call_with_retry(
                ak.stock_zh_a_daily,
                symbol=sina_symbol,
                start_date=_sd,
                end_date=_ed,
                adjust=adjust,
            )
            if df_sina is None or df_sina.empty:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="新浪源未返回日线数据",
                )
            # stock_zh_a_daily 返回列已是英文，但需补齐回测所需列
            if "turnover" in df_sina.columns and "turnover_rate" not in df_sina.columns:
                df_sina = df_sina.rename(columns={"turnover": "turnover_rate"})
            # 新浪源 turnover_rate 为小数比例（0.0013=0.13%），保持该契约不再转百分比数值
            # 新浪源 date 列为 datetime.date，统一转为字符串 YYYY-MM-DD
            if "date" in df_sina.columns:
                df_sina["date"] = df_sina["date"].astype(str)
            # 补充缺失列为 NaN 以保持接口一致
            for col in ("amplitude", "pct_change", "change"):
                if col not in df_sina.columns:
                    df_sina[col] = None
            return ProviderResult(
                status=ProviderStatus.OK,
                data=df_sina,
                query_info={**query, "source": "sina"},
            )
        except Exception as exc:
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query,
                error_message=self._build_error_message(
                    "get_daily_bars(stock_zh_a_daily)", query, exc
                ),
            )

    @staticmethod
    def _shareable_daily_prices(result: ProviderResult, adjust: str) -> bool:
        """可进入按日合并的共享缓存；复权序列只接受新浪及其专用缓存。"""
        source = (result.query_info or {}).get("source")
        return source in ("sina", "disk_cache", "disk_cache+akshare_incremental") or (
            source in ("gm_provider", "disk_cache+gm_incremental") and adjust == ""
        )

    def _fetch_daily_bars_stockdb_price(
        self,
        symbol_6: str,
        start_date: str,
        end_date: str,
        adjust: str,
        query: dict[str, Any],
    ) -> ProviderResult | None:
        """Sina + GM 双失败时的整段同源价格兜底。

        只支持 hfq 与 none/raw；StockDB hfq 与 Sina hfq 基准不同（每标的常数比例），
        所以结果只能整段使用，不得与已有序列逐日混拼，也不得落磁盘缓存或 daily_bars。
        """
        if (
            not settings.stockdb_enabled
            or not settings.stockdb_daily_price_fallback_enabled
        ):
            return None
        normalized = str(adjust or "").strip().lower()
        req_sd = self._normalize_date_str(start_date)
        req_ed = self._normalize_date_str(end_date)
        provider = _get_stockdb_provider()
        if normalized == "hfq":
            result = provider.get_daily_bars_hfq(symbol_6, req_sd, req_ed)
        elif normalized in ("", "none", "raw"):
            result = provider.get_daily_bars(
                symbol_6, req_sd, req_ed, adjust="none"
            )
        else:
            # qfq 基准随最新因子滑动，未做跨源验证，不兜底。
            return None
        _record_price_attempt("stockdb_range", result, req_ed)
        if not result.available or not isinstance(result.data, pd.DataFrame):
            return None
        prepared = self._prepare_daily_bars_df(result.data)
        if prepared.empty:
            return None
        return ProviderResult(
            status=ProviderStatus.DEGRADED,
            data=prepared,
            query_info={
                **query,
                **{
                    key: value
                    for key, value in (result.query_info or {}).items()
                    if key in ("actual_adjust", "adjust_semantics", "factor_rows")
                },
                "source": "stockdb",
                "stockdb_price_fallback": True,
            },
            degrade_reason=(
                "Sina 与 GM 日线均不可完整交付，已用 StockDB 整段同源价格兜底；"
                "只留本次区间的内存缓存，不写 Redis 或日线表"
            ),
        )

    def _fetch_daily_bars_with_fallbacks(
        self,
        symbol_6: str,
        start_date: str,
        end_date: str,
        adjust: str,
        query: dict[str, Any],
        *,
        allow_price_fallback: bool = False,
        expected_trade_dates: list[str] | None = None,
        calendar_unverified_reason: str | None = None,
        proven_prev_map: dict[str, str] | None = None,
    ) -> ProviderResult:
        """新浪 → GM → 可选 StockDB；复权价只在整段请求上走跨源回退。"""
        req_sd = self._normalize_date_str(start_date)
        req_ed = self._normalize_date_str(end_date)
        sina_result = self._fetch_daily_bars_sina(
            symbol_6,
            req_sd.replace("-", ""),
            req_ed.replace("-", ""),
            adjust,
            query,
        )
        if sina_result.available:
            return sina_result
        return self._fetch_daily_bars_after_sina(
            symbol_6,
            req_sd,
            req_ed,
            adjust,
            query,
            sina_result,
            allow_price_fallback=allow_price_fallback,
            expected_trade_dates=expected_trade_dates,
            calendar_unverified_reason=calendar_unverified_reason,
            proven_prev_map=proven_prev_map,
        )

    def _fetch_daily_bars_gm(
        self,
        symbol_6: str,
        start_date: str,
        end_date: str,
        adjust: str,
        query: dict[str, Any],
    ) -> ProviderResult:
        req_sd = self._normalize_date_str(start_date)
        req_ed = self._normalize_date_str(end_date)
        gm_result = _get_gm_provider().get_daily_bars(
            symbol_6, req_sd, req_ed, adjust
        )
        if not gm_result.available:
            return gm_result
        gm_data = gm_result.data
        if isinstance(gm_data, pd.DataFrame) and not gm_data.empty:
            gm_data = self._enrich_daily_fields_with_stockdb(
                gm_data, symbol_6, req_sd, req_ed
            )
        turnover_rate_missing = not self._has_non_empty_column(
            gm_data if isinstance(gm_data, pd.DataFrame) else None,
            "turnover_rate",
        )
        info = dict(gm_result.query_info or {})
        info.setdefault("source", "gm_provider")
        if gm_data is not gm_result.data:
            info["stockdb_enrichment"] = True
        reasons = []
        if adjust in ("hfq", "qfq"):
            reasons.append("GM 整段复权价格基准不同于新浪，仅进程内使用")
        if turnover_rate_missing:
            reasons.append("GM fallback 的 turnover_rate 缺失或全空")
        if reasons:
            degrade_reason = "；".join(reasons)
            return ProviderResult(
                status=ProviderStatus.DEGRADED,
                data=gm_data,
                query_info=info,
                degrade_reason=degrade_reason,
            )
        if gm_data is not gm_result.data:
            return ProviderResult(
                status=ProviderStatus.OK,
                data=gm_data,
                query_info=info,
            )
        return gm_result

    @staticmethod
    def _fallback_improves_coverage(
        dates: set[str],
        canonical_dates: set[str],
        expected_trade_dates: list[str] | None,
        missing_ranges: list[tuple[str, str]],
    ) -> bool:
        if not dates:
            return False
        if not canonical_dates:
            return True
        if not canonical_dates <= dates:
            return False
        new_dates = dates - canonical_dates
        if expected_trade_dates is not None:
            missing_expected = set(expected_trade_dates) - canonical_dates
            return bool(new_dates & missing_expected)
        return any(lo <= day <= hi for day in new_dates for lo, hi in missing_ranges)

    def _fetch_daily_bars_after_sina(
        self,
        symbol_6: str,
        start_date: str,
        end_date: str,
        adjust: str,
        query: dict[str, Any],
        sina_result: ProviderResult,
        *,
        allow_price_fallback: bool,
        canonical_dates: set[str] | None = None,
        expected_trade_dates: list[str] | None = None,
        missing_ranges: list[tuple[str, str]] | None = None,
        calendar_unverified_reason: str | None = None,
        skip_gm: bool = False,
        proven_prev_map: dict[str, str] | None = None,
        refresh_calendar_facts: Callable[[], _IntervalCalendarFacts] | None = None,
        raw_sink: dict[str, pd.DataFrame] | None = None,
    ) -> ProviderResult:
        """新浪已失败/缺日；调用者指定可由同一备源独立交付的区间。"""
        req_sd = self._normalize_date_str(start_date)
        req_ed = self._normalize_date_str(end_date)
        canon = canonical_dates or set()
        gaps = missing_ranges or []
        expected_set = (
            set(expected_trade_dates) if expected_trade_dates is not None else None
        )

        def _sync_facts() -> bool:
            nonlocal expected_trade_dates, expected_set, calendar_unverified_reason, proven_prev_map
            if refresh_calendar_facts is None:
                return expected_trade_dates == []
            facts = refresh_calendar_facts()
            expected_trade_dates = facts.expected_trade_dates
            expected_set = (
                set(expected_trade_dates) if expected_trade_dates is not None else None
            )
            calendar_unverified_reason = facts.unverified_reason
            proven_prev_map = facts.proven_prev_map
            return expected_trade_dates == []

        def _holiday_fallback_result() -> ProviderResult:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info={
                    **query,
                    "source": "trade_calendar_empty",
                    "coverage_status": "verified_holiday",
                    "coverage_complete": True,
                },
                degrade_reason="请求区间无交易日",
            )

        def _finalize_accepted_fallback(
            result: ProviderResult, dates: set[str], raw_df: pd.DataFrame
        ) -> ProviderResult:
            if raw_sink is not None:
                raw_sink["data"] = raw_df
            finalized = self._attach_coverage_metadata(
                result,
                dates,
                expected_trade_dates,
                calendar_unverified_reason,
                "备源拉取后仍存在缺失交易日数据",
            )
            src = (finalized.query_info or {}).get("source")
            if (finalized.query_info or {}).get("stockdb_price_fallback"):
                logger.warning(
                    "日线已用 StockDB 整段同源兜底 | query=%s | adjust=%s | rows=%s",
                    self._format_query(query),
                    adjust or "none",
                    len(finalized.data) if isinstance(finalized.data, pd.DataFrame) else 0,
                )
            elif finalized.status == ProviderStatus.DEGRADED and finalized.degrade_reason:
                logger.warning(
                    "%s | query=%s | source=%s",
                    finalized.degrade_reason,
                    self._format_query(query),
                    self._safe_repr(src),
                )
            return finalized

        def _build_filtered_candidate(
            raw_res: ProviderResult, raw_df: pd.DataFrame
        ) -> tuple[ProviderResult, pd.DataFrame, set[str]]:
            filtered_df = self._finalize_daily_bars_df(
                raw_df,
                req_sd,
                req_ed,
                expected_trade_dates=expected_trade_dates,
                proven_prev_map=proven_prev_map,
            )
            filtered_dates = self._extract_df_dates(filtered_df)
            prepared = ProviderResult(
                status=raw_res.status,
                data=filtered_df,
                query_info=dict(raw_res.query_info or {}),
                degrade_reason=raw_res.degrade_reason,
                error_message=raw_res.error_message,
            )
            return prepared, filtered_df, filtered_dates

        gm_result: ProviderResult | None = None
        gm_candidate: tuple[ProviderResult, pd.DataFrame] | None = None
        if not skip_gm:
            with perf.timed_call("daily_bars_gm") as timing:
                gm_result = self._fetch_daily_bars_gm(
                    symbol_6, req_sd, req_ed, adjust, query
                )
                timing["outcome"] = _result_source(gm_result)
            _record_price_attempt("gm", gm_result, req_ed)
            if _sync_facts():
                return _holiday_fallback_result()
            if gm_result.available and isinstance(gm_result.data, pd.DataFrame):
                gm_raw = self._finalize_daily_bars_df(gm_result.data, req_sd, req_ed)
                gm_prepared, _, gm_dates = _build_filtered_candidate(gm_result, gm_raw)
                if (audit := _DAILY_DELIVERY.get()) is not None:
                    audit["gm"].update(
                        target_returned=req_ed in gm_dates,
                        missing_canonical=len(canon - gm_dates),
                        newly_covered=len(gm_dates - canon),
                    )
                if self._fallback_improves_coverage(
                    gm_dates, canon, expected_trade_dates, gaps
                ):
                    gm_missing = (
                        (expected_set - gm_dates)
                        if expected_set is not None
                        else set()
                    )
                    if not gm_missing or not allow_price_fallback:
                        return _finalize_accepted_fallback(
                            gm_prepared, gm_dates, gm_raw
                        )
                    gm_candidate = (gm_result, gm_raw)

        if allow_price_fallback:  # StockDB 价格兜底不做增量补洞。
            with perf.timed_call("daily_bars_stockdb_range") as timing:
                stockdb_result = self._fetch_daily_bars_stockdb_price(
                    symbol_6, req_sd, req_ed, adjust, query
                )
                timing["outcome"] = (
                    _result_source(stockdb_result)
                    if stockdb_result is not None
                    else "no_usable_result"
                )
            audit = _DAILY_DELIVERY.get()
            if audit is not None and "stockdb_range" not in audit:
                _record_price_attempt("stockdb_range", stockdb_result, req_ed)
                if stockdb_result is None:
                    audit["stockdb_range"]["status"] = "not_requested"
            if _sync_facts():
                return _holiday_fallback_result()
            if (
                stockdb_result is not None
                and stockdb_result.available
                and isinstance(stockdb_result.data, pd.DataFrame)
            ):
                sdb_raw = self._finalize_daily_bars_df(
                    stockdb_result.data, req_sd, req_ed
                )
                sdb_prepared, _, sdb_dates = _build_filtered_candidate(
                    stockdb_result, sdb_raw
                )
                if (audit := _DAILY_DELIVERY.get()) is not None:
                    audit["stockdb_range"].update(
                        target_returned=req_ed in sdb_dates,
                        missing_canonical=len(canon - sdb_dates),
                        newly_covered=len(sdb_dates - canon),
                    )
                if gm_candidate is not None:
                    gm_raw_res, gm_raw_df = gm_candidate
                    _, _, gm_dates = _build_filtered_candidate(gm_raw_res, gm_raw_df)
                    gm_missing = (
                        (expected_set - gm_dates) if expected_set is not None else set()
                    )
                    if gm_dates <= sdb_dates and bool(
                        (sdb_dates - gm_dates) & gm_missing
                    ):
                        return _finalize_accepted_fallback(
                            sdb_prepared, sdb_dates, sdb_raw
                        )
                elif self._fallback_improves_coverage(
                    sdb_dates, canon, expected_trade_dates, gaps
                ):
                    return _finalize_accepted_fallback(
                        sdb_prepared, sdb_dates, sdb_raw
                    )

        if gm_candidate is not None:
            gm_raw_res, gm_raw_df = gm_candidate
            gm_prepared, _, gm_dates = _build_filtered_candidate(gm_raw_res, gm_raw_df)
            return _finalize_accepted_fallback(gm_prepared, gm_dates, gm_raw_df)

        if sina_result.status == ProviderStatus.MISSING_DATA:
            return sina_result
        if gm_result is None:
            return sina_result
        if gm_result.status == ProviderStatus.MISSING_DATA:
            return gm_result
        return ProviderResult(
            status=ProviderStatus.ERROR,
            query_info=query,
            error_message=(
                f"{sina_result.error_message or sina_result.degrade_reason or 'sina_failed'}"
                " | fallback_gm="
                f"{gm_result.error_message or gm_result.degrade_reason or 'gm_failed'}"
            ),
        )

    # ------------------------------------------------------------------
    # 日线公共入口
    # ------------------------------------------------------------------

    # 日级 preload 并发度：与 cache_warmup 同级；底层仍受 @rate_limited 约束。
    _DAILY_BARS_PRELOAD_MAX_WORKERS = 8

    @staticmethod
    def _positive_daily_close(value: Any) -> bool:
        try:
            return math.isfinite(float(value)) and float(value) > 0
        except (ValueError, TypeError):
            return False

    @classmethod
    def _has_adjacent_daily_close(
        cls, frame: pd.DataFrame, previous: str | None
    ) -> bool:
        if not previous or frame.empty:
            return False
        last = frame.iloc[-1]
        return (
            str(last.get("date"))[:10] == previous
            and str(last.get("__bt_date_key"))[:10] == previous
            and cls._positive_daily_close(last.get("close"))
        )

    @staticmethod
    def _extend_hfq_with_stockdb_today(
        history_df: pd.DataFrame,
        trade_date: str,
        today_bar: dict[str, Any],
    ) -> pd.DataFrame | None:
        """用 StockDB 当日 raw 相对涨跌，把 hfq 历史序列延伸一根当日 bar。

        不写磁盘/DB（避免 raw/hfq 混拼污染）；仅供本轮内存 cache。
        plan: docs/harness/daily-bars-loop-stockdb-batch-plan-20260812.md
        """
        # 请求的是目标日，不代表截面每一行都是该日；切勿把旧价重标日期后写进本轮缓存。
        source_day = str(today_bar.get("date"))[:10]
        if source_day != str(trade_date)[:10] or (
            str(today_bar.get("__bt_date_key", source_day))[:10] != source_day
        ):
            return None
        hist = BarsProvider._prepare_daily_bars_df(history_df)
        if hist.empty or "close" not in hist.columns:
            return None
        if "__bt_date_key" in hist.columns:
            hist = hist.sort_values("__bt_date_key").reset_index(drop=True)
        if "__bt_date_key" in hist.columns:
            last_date = str(hist.iloc[-1]["__bt_date_key"])[:10]
        else:
            last_date = str(hist.iloc[-1].get("date") or "")[:10]
        if not last_date or last_date >= source_day:
            return None

        prev_close_hfq = pd.to_numeric(hist.iloc[-1]["close"], errors="coerce")
        if pd.isna(prev_close_hfq) or float(prev_close_hfq) == 0.0:
            return None
        prev_close_hfq = float(prev_close_hfq)

        pct = today_bar.get("pct_change")
        if pct is None:
            raw_close = today_bar.get("close")
            raw_pre = today_bar.get("pre_close")
            try:
                if (
                    raw_close is not None
                    and raw_pre is not None
                    and float(raw_pre) != 0
                ):
                    pct = (float(raw_close) / float(raw_pre) - 1.0) * 100.0
            except (TypeError, ValueError):
                pct = None
        try:
            pct_f = float(pct) if pct is not None else None
        except (TypeError, ValueError):
            pct_f = None
        if pct_f is None:
            return None

        new_close = prev_close_hfq * (1.0 + pct_f / 100.0)
        raw_close_f: float | None
        try:
            raw_close_f = (
                float(today_bar["close"])
                if today_bar.get("close") is not None
                else None
            )
        except (TypeError, ValueError):
            raw_close_f = None
        if raw_close_f is not None and raw_close_f != 0.0:
            scale = new_close / raw_close_f
        else:
            try:
                raw_pre_f = float(today_bar["pre_close"])
            except (TypeError, ValueError, KeyError):
                return None
            if raw_pre_f == 0.0:
                return None
            scale = prev_close_hfq / raw_pre_f

        def _scale(value: Any) -> float | None:
            if value is None or (isinstance(value, float) and pd.isna(value)):
                return None
            try:
                return float(value) * scale
            except (TypeError, ValueError):
                return None

        def _as_float(value: Any) -> float | None:
            if value is None or (isinstance(value, float) and pd.isna(value)):
                return None
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        row = {
            "date": source_day,
            "__bt_date_key": source_day,
            "open": _scale(today_bar.get("open")),
            "high": _scale(today_bar.get("high")),
            "low": _scale(today_bar.get("low")),
            "close": new_close,
            "volume": _as_float(today_bar.get("volume")),
            "amount": _as_float(today_bar.get("amount")),
            "turnover_rate": _as_float(today_bar.get("turnover_rate")),
            "amplitude": _as_float(today_bar.get("amplitude")),
            "pct_change": pct_f,
            "change": new_close - prev_close_hfq,
        }
        if "symbol" in hist.columns:
            row["symbol"] = hist.iloc[-1].get("symbol")
        extended = pd.concat([hist, pd.DataFrame([row])], ignore_index=True)
        return BarsProvider._prepare_daily_bars_df(extended)

    def preload_runtime_daily_bars(
        self,
        symbols: list[str],
        start_date: str,
        end_date: str,
        *,
        adjust: str = "hfq",
        max_workers: int | None = None,
        use_closing_quotes: bool = False,
    ) -> tuple[dict[str, pd.DataFrame], dict[str, Any]]:
        """日级 runtime 日线批量预加载。

        先校验交易日历（确认纯休市时零价格上游直接返回，区分确认休市与未知日历），
        再决定是否拉取 StockDB 当日截面并分发加载；保留可用帧与 ``ok`` 语义，
        同时向日级调用方返回覆盖状态与降级摘要。
        """
        adjust = self._normalize_daily_adjust(adjust)
        req_sd = self._normalize_date_str(start_date)
        req_ed = self._normalize_date_str(end_date)
        stats: dict[str, Any] = {
            "requested": len(symbols),
            "stockdb_today_rows": None,  # 未查询或请求失败，不是已知空截面。
            "stockdb_section_status": "not_requested",
            "stockdb_append_hit": 0,
            "closing_prefix": 0,
            "closing_prefix_after_sina": 0,
            "disk_hit": 0,
            "sina_fallback": 0,
            "gm_fallback": 0,
            "stockdb_price_fallback": 0,
            "ok": 0,
            "missing": 0,
            "error": 0,
            "calendar_status": "unknown",
            "calendar_unverified_reason": None,
            "coverage_verified_complete": 0,
            "coverage_known_missing_dates": 0,
            "coverage_calendar_unverified": 0,
            "degraded": 0,
            "degraded_reason_counts": {},
            "known_missing_dates_symbols": [],
            "calendar_unverified_symbols": [],
            "degraded_fallback_symbols": [],
        }
        if not symbols:
            return {}, stats

        batch_facts = self._inspect_interval_calendar_facts(req_sd, req_ed)
        expected_trade_dates = batch_facts.expected_trade_dates
        calendar_unverified_reason = batch_facts.unverified_reason
        batch_cal_rev = batch_facts.cal_rev
        proven_prev_map = batch_facts.proven_prev_map
        if expected_trade_dates == []:
            stats["calendar_status"] = "verified_holiday"
            stats["missing"] = len(symbols)
            return {}, stats
        if expected_trade_dates is None:
            stats["calendar_status"] = "unverified"
            stats["calendar_unverified_reason"] = calendar_unverified_reason
            expected_set = None
        else:
            stats["calendar_status"] = "verified_complete"
            expected_set = set(expected_trade_dates)

        trade_date = req_ed
        today_map: dict[str, dict[str, Any]] = {}
        close_bars, close_evidence = {}, {}
        delivery = {s: {} for s in symbols} if use_closing_quotes else {}
        if adjust == "hfq" and expected_set is not None and trade_date in expected_set:
            closing_symbols = (
                list(dict.fromkeys(self._to_symbol_6(s) for s in symbols))
                if use_closing_quotes
                else []
            )
            with perf.step("preload.daily_bars_stockdb_today"):
                try:
                    stockdb_result = (
                        _get_stockdb_provider().get_daily_ohlcv_cross_section(
                            trade_date,
                            allow_trading_hours=True,
                            closing_symbols=closing_symbols,
                        )
                    )
                    check = stockdb_result.query_info.get("section_check")
                    stats["stockdb_section_check"] = check
                    stats["stockdb_section_status"] = stockdb_result.status.value
                    if check and check.get("state") == "all_older":
                        stats["stockdb_section_status"] = "batch_not_updated"
                    elif stockdb_result.status == ProviderStatus.MISSING_DATA:
                        stats["stockdb_today_rows"] = 0
                    elif (
                        stockdb_result.available
                        and isinstance(stockdb_result.data, dict)
                        and stockdb_result.data
                    ):
                        today_map = stockdb_result.data
                        stats["stockdb_today_rows"] = len(today_map)
                except Exception:
                    stats["stockdb_section_status"] = "error"
                    logger.debug(
                        "StockDB OHLCV 截面预加载失败，回退新浪并发 | trade_date=%s",
                        trade_date,
                        exc_info=True,
                    )

            if use_closing_quotes:
                from app.services.data.tencent_realtime_provider import (
                    TencentRealtimeProvider,
                )

                with perf.step("preload.closing_quotes"):
                    try:
                        close_bars, close_evidence = (
                            TencentRealtimeProvider().closing_bars(
                                closing_symbols, trade_date
                            )
                        )
                    except Exception:
                        logger.warning(
                            "腾讯收盘截面异常，继续正常日线取数 | date=%s",
                            trade_date,
                            exc_info=True,
                        )
                        close_evidence = {
                            self._to_symbol_6(s): {"status": "error"} for s in symbols
                        }

        # 慢 I/O（如 StockDB 截面）期间若有同伴进程修订日历，按批 O(1) 复核一次，
        # 绝不用事后读到的新版本去背书旧日期列表。
        if self._get_calendar_revision("SSE") != batch_cal_rev:
            batch_facts = self._inspect_interval_calendar_facts(req_sd, req_ed)
            expected_trade_dates = batch_facts.expected_trade_dates
            calendar_unverified_reason = batch_facts.unverified_reason
            batch_cal_rev = batch_facts.cal_rev
            proven_prev_map = batch_facts.proven_prev_map
            if expected_trade_dates == []:
                stats["calendar_status"] = "verified_holiday"
                stats["calendar_unverified_reason"] = None
                stats["missing"] = len(symbols)
                return {}, stats
            if expected_trade_dates is None:
                stats["calendar_status"] = "unverified"
                stats["calendar_unverified_reason"] = calendar_unverified_reason
                expected_set = None
            else:
                stats["calendar_status"] = "verified_complete"
                stats["calendar_unverified_reason"] = None
                expected_set = set(expected_trade_dates)

        disk_cache = self._get_disk_cache()
        workers = max(1, int(max_workers or self._DAILY_BARS_PRELOAD_MAX_WORKERS))
        batch_calendar = (expected_trade_dates, calendar_unverified_reason)
        batch_bar_tokens: dict[str, str | None] = {}
        if _disk_supports(disk_cache, "get_daily_bars_tokens_batch"):
            try:
                raw_tokens = disk_cache.get_daily_bars_tokens_batch(
                    [self._to_symbol_6(sym) for sym in symbols], adjust
                )
                if isinstance(raw_tokens, dict):
                    batch_bar_tokens = raw_tokens
            except (
                AttributeError,
                KeyError,
                OSError,
                RuntimeError,
                TypeError,
                ValueError,
            ):
                batch_bar_tokens = {}
        use_internal_get_daily_bars = (
            getattr(self.get_daily_bars, "__func__", None)
            is BarsProvider.get_daily_bars
        )
        out: dict[str, pd.DataFrame] = {}
        raw_out_frames: dict[str, pd.DataFrame] = {}
        disk_hit_frames: list[tuple[str, pd.DataFrame]] = []
        disk_hit_raw_by_sym: dict[str, pd.DataFrame] = {}
        disk_hit_bar_revs: dict[str, str | None] = {}
        known_missing_records: list[dict[str, Any]] = []
        unverified_symbols: list[str] = []
        degraded_fallback_records: list[dict[str, Any]] = []

        def _load_one(
            symbol: str,
        ) -> tuple[str, pd.DataFrame | None, str, dict[str, Any]]:
            symbol_6 = self._to_symbol_6(symbol)
            today_bar = today_map.get(symbol_6)
            raw_partial = pd.DataFrame()
            partial = pd.DataFrame()
            partial_bar_rev: str | None = None
            if expected_set is not None:
                try:
                    raw_partial, partial_bar_rev = (
                        self._get_daily_bars_partial_raw_with_bar_rev(
                            symbol_6, req_sd, req_ed, adjust
                        )
                    )
                    with perf.timed_call("daily_bars_cache_prepare", "filter"):
                        partial = self._finalize_daily_bars_df(
                            raw_partial,
                            req_sd,
                            req_ed,
                            expected_trade_dates=expected_trade_dates,
                            proven_prev_map=proven_prev_map,
                        )
                except Exception:
                    raw_partial = pd.DataFrame()
                    partial = pd.DataFrame()
                    partial_bar_rev = None
                if not partial.empty and "__bt_date_key" in partial.columns:
                    actual = self._extract_df_dates(partial)
                    missing = expected_set - actual
                    if not missing:
                        cache_key = (
                            "daily_bars",
                            symbol_6,
                            req_sd,
                            req_ed,
                            adjust,
                        )
                        mem_result = ProviderResult(
                            status=ProviderStatus.OK,
                            data=partial,
                            query_info={
                                "provider": self.provider_name,
                                "symbol": symbol,
                                "symbol_6": symbol_6,
                                "start_date": req_sd,
                                "end_date": req_ed,
                                "adjust": adjust,
                                "source": "disk_cache",
                                "coverage_status": "verified_complete",
                                "coverage_complete": True,
                            },
                        )
                        bar_rev = (
                            partial_bar_rev
                            if partial_bar_rev is not None
                            else self._get_daily_bars_revision(symbol_6, adjust)
                        )
                        self._set_rev_tagged_cache(
                            cache_key,
                            ttl_seconds=self._OK_DAILY_BARS_MEM_TTL_SECONDS,
                            result=mem_result,
                            cal_rev=self._compose_daily_cache_tag(
                                batch_cal_rev, bar_rev
                            ),
                        )
                        return (
                            symbol,
                            partial,
                            "disk_hit",
                            {
                                "coverage_status": "verified_complete",
                                "degraded": False,
                                "source": "disk_cache",
                                "missing_trade_dates": None,
                                "degrade_reason": None,
                                "needs_batch_pg_sync": True,
                                "bar_rev": bar_rev,
                                "raw_df": raw_partial,
                                "base_result": mem_result,
                                "shareable": True,
                                "update_disk": False,
                                "written_disk_dates": self._extract_df_dates(
                                    raw_partial
                                ),
                                "worker_cal_rev": batch_cal_rev,
                                "coverage_missing_reason": "缓存中仍存在缺失交易日数据",
                                "had_unfiltered_raw": True,
                            },
                        )
                    if (
                        adjust == "hfq"
                        and missing == {trade_date}
                        and today_bar is not None
                    ):
                        extended = self._extend_hfq_with_stockdb_today(
                            partial, trade_date, today_bar
                        )
                        if extended is not None and not extended.empty:
                            # 仅进程内缓存，禁止 put_daily_bars / persist
                            cache_key = (
                                "daily_bars",
                                symbol_6,
                                req_sd,
                                req_ed,
                                adjust,
                            )
                            mem_result = ProviderResult(
                                status=ProviderStatus.OK,
                                data=extended,
                                query_info={
                                    "provider": self.provider_name,
                                    "symbol": symbol,
                                    "symbol_6": symbol_6,
                                    "start_date": req_sd,
                                    "end_date": req_ed,
                                    "adjust": adjust,
                                    "source": "disk_cache+stockdb_today_append",
                                    "coverage_status": "verified_complete",
                                    "coverage_complete": True,
                                },
                            )
                            bar_rev = (
                                partial_bar_rev
                                if partial_bar_rev is not None
                                else self._get_daily_bars_revision(symbol_6, adjust)
                            )
                            self._set_rev_tagged_cache(
                                cache_key,
                                ttl_seconds=self._OK_DAILY_BARS_MEM_TTL_SECONDS,
                                result=mem_result,
                                cal_rev=self._compose_daily_cache_tag(
                                    batch_cal_rev, bar_rev
                                ),
                            )
                            return (
                                symbol,
                                extended,
                                "stockdb_append",
                                {
                                    "coverage_status": "verified_complete",
                                    "degraded": False,
                                    "source": "disk_cache+stockdb_today_append",
                                    "missing_trade_dates": None,
                                    "degrade_reason": None,
                                    "needs_batch_pg_sync": False,
                                    "bar_rev": bar_rev,
                                    "raw_df": extended,
                                    "base_result": mem_result,
                                    "shareable": False,
                                    "update_disk": False,
                                    "worker_cal_rev": batch_cal_rev,
                                    "had_unfiltered_raw": False,
                                },
                            )

                    # 完整前缀 + 已验证收盘截面：把原历史交给批末处理，不等待逐票慢源。
                    # 此处不生成/缓存当日行；最终日历与昨收仍须在交付时重新核对。
                    if (
                        missing == {trade_date}
                        and symbol_6 in close_bars
                        and self._has_adjacent_daily_close(
                            partial, proven_prev_map.get(trade_date)
                        )
                    ):
                        return (
                            symbol,
                            partial,
                            "closing_prefix",
                            {
                                "source": "disk_cache",
                                "coverage_status": "known_missing_dates",
                                "missing_trade_dates": [trade_date],
                                "raw_df": raw_partial,
                                "worker_cal_rev": batch_cal_rev,
                                "bar_rev": partial_bar_rev,
                                "had_unfiltered_raw": True,
                            },
                        )

            worker_raw_sink: dict[str, Any] = {}
            if use_internal_get_daily_bars:
                result = self._get_daily_bars_timed(
                    symbol,
                    req_sd,
                    req_ed,
                    adjust=adjust,
                    persist_to_db=True,
                    _precomputed_calendar=batch_calendar,
                    _precomputed_cal_rev=batch_cal_rev,
                    _precomputed_bar_token=batch_bar_tokens.get(symbol_6),
                    _precomputed_facts=batch_facts,
                    _has_closing_quote=symbol_6 in close_bars,
                    _raw_out_sink=worker_raw_sink,
                )
            else:
                result = self.get_daily_bars(
                    symbol, req_sd, req_ed, adjust=adjust, persist_to_db=True
                )
            if (
                result.available
                and isinstance(result.data, pd.DataFrame)
                and not result.data.empty
            ):
                info = result.query_info or {}
                source = info.get("source")
                cov_status = info.get("coverage_status") or (
                    "known_missing_dates"
                    if info.get("missing_trade_dates")
                    else (
                        "calendar_unverified"
                        if expected_trade_dates is None
                        else "verified_complete"
                    )
                )
                meta = {
                    "coverage_status": cov_status,
                    "degraded": result.status == ProviderStatus.DEGRADED,
                    "source": source,
                    "missing_trade_dates": info.get("missing_trade_dates"),
                    "degrade_reason": result.degrade_reason,
                    "needs_batch_pg_sync": False,
                    "raw_df": worker_raw_sink.get("raw_df"),
                    "raw_disk_df": worker_raw_sink.get("raw_disk_df"),
                    "base_result": worker_raw_sink.get("base_result") or result,
                    "shareable": bool(
                        worker_raw_sink.get(
                            "shareable",
                            self._shareable_daily_prices(result, adjust),
                        )
                    ),
                    "update_disk": bool(worker_raw_sink.get("update_disk", False)),
                    "written_disk_dates": set(
                        worker_raw_sink.get("written_disk_dates") or ()
                    ),
                    "worker_cal_rev": worker_raw_sink.get("cal_rev"),
                    "bar_rev": worker_raw_sink.get("bar_rev"),
                    "coverage_missing_reason": worker_raw_sink.get(
                        "coverage_missing_reason"
                    )
                    or "拉取后仍存在缺失交易日数据",
                    "had_unfiltered_raw": bool(
                        worker_raw_sink.get("had_unfiltered_raw", False)
                    ),
                }
                if worker_raw_sink.get("closing_prefix_after_sina"):
                    return symbol, result.data, "closing_prefix_after_sina", meta
                if source in ("gm_provider", "disk_cache+gm_incremental"):
                    return symbol, result.data, "gm_fallback", meta
                if info.get("stockdb_price_fallback"):
                    return symbol, result.data, "stockdb_price_fallback", meta
                if source == "disk_cache+stockdb_today_append":
                    return symbol, result.data, "stockdb_append", meta
                if source == "disk_cache":
                    return symbol, result.data, "disk_hit", meta
                return symbol, result.data, "sina_fallback", meta
            if result.status == ProviderStatus.ERROR:
                return symbol, None, "error", {"is_error": True}
            sink_base = worker_raw_sink.get("base_result")
            empty_meta = {
                "coverage_status": (result.query_info or {}).get("coverage_status"),
                "degraded": False,
                "source": (
                    (sink_base.query_info or {}).get("source")
                    if isinstance(sink_base, ProviderResult)
                    else (result.query_info or {}).get("source")
                ),
                "missing_trade_dates": (result.query_info or {}).get(
                    "missing_trade_dates"
                ),
                "degrade_reason": result.degrade_reason,
                "needs_batch_pg_sync": False,
                "raw_df": worker_raw_sink.get("raw_df"),
                "raw_disk_df": worker_raw_sink.get("raw_disk_df"),
                "base_result": sink_base,
                "shareable": bool(worker_raw_sink.get("shareable", False)),
                "update_disk": bool(worker_raw_sink.get("update_disk", False)),
                "written_disk_dates": set(
                    worker_raw_sink.get("written_disk_dates") or ()
                ),
                "worker_cal_rev": worker_raw_sink.get("cal_rev"),
                "bar_rev": worker_raw_sink.get("bar_rev"),
                "coverage_missing_reason": worker_raw_sink.get(
                    "coverage_missing_reason"
                )
                or "拉取后仍存在缺失交易日数据",
                "had_unfiltered_raw": bool(
                    worker_raw_sink.get("had_unfiltered_raw", False)
                ),
                "truly_empty_source": bool(
                    worker_raw_sink.get("truly_empty_source", False)
                ),
            }
            return symbol, None, "missing", empty_meta

        batch_probe = perf.current()
        stats["fetch_workers"] = workers

        def load_with_evidence(symbol, queued_at):
            with perf.bind_calls(batch_probe, "daily_bars_batch."):
                if queued_at is not None:
                    perf.observe_call(
                        "queue_wait", time.perf_counter() - queued_at, "started"
                    )
                with perf.timed_call("symbol") as timing:
                    token = (
                        _DAILY_DELIVERY.set(delivery[symbol])
                        if use_closing_quotes
                        else None
                    )
                    try:
                        result = _load_one(symbol)
                        timing["outcome"] = result[2]
                        return result
                    except Exception:
                        timing["outcome"] = "exception"
                        raise
                    finally:
                        if token is not None:
                            _DAILY_DELIVERY.reset(token)

        sym_meta_map: dict[str, dict[str, Any]] = {}
        worker_path_map: dict[str, str] = {}
        with perf.step("preload.daily_bars_fetch"):
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = {
                    executor.submit(
                        load_with_evidence,
                        symbol,
                        time.perf_counter() if batch_probe else None,
                    ): symbol
                    for symbol in symbols
                }
                for future in as_completed(futures):
                    symbol = futures[future]
                    try:
                        sym, df, path, meta = future.result()
                    except Exception:
                        logger.debug(
                            "日线预加载异常 | symbol=%s", symbol, exc_info=True
                        )
                        stats["error"] += 1
                        sym_meta_map[symbol] = {"is_error": True}
                        worker_path_map[symbol] = "error"
                        continue
                    worker_path_map[sym] = path
                    sym_meta_map[sym] = meta
                    if (
                        isinstance(meta.get("raw_df"), pd.DataFrame)
                        and not meta["raw_df"].empty
                    ):
                        raw_out_frames[sym] = meta["raw_df"]
                    if path == "stockdb_append":
                        stats["stockdb_append_hit"] += 1
                    elif path == "disk_hit":
                        stats["disk_hit"] += 1
                        if (
                            adjust == "hfq"
                            and meta.get("needs_batch_pg_sync")
                            and df is not None
                            and not df.empty
                        ):
                            sym_6 = self._to_symbol_6(sym)
                            disk_hit_frames.append((sym_6, df))
                            raw_df = meta.get("raw_df")
                            disk_hit_raw_by_sym[sym_6] = (
                                raw_df if isinstance(raw_df, pd.DataFrame) else df
                            )
                            if isinstance(meta.get("bar_rev"), str):
                                disk_hit_bar_revs[sym_6] = meta["bar_rev"]
                    elif path in (
                        "sina_fallback",
                        "gm_fallback",
                        "stockdb_price_fallback",
                    ):
                        stats[path] += 1
                    elif path in ("closing_prefix", "closing_prefix_after_sina"):
                        stats[path] += 1  # 尚待向本轮策略交付，不是最终来源
                    elif path == "error":
                        stats["error"] += 1
                    else:
                        stats["missing"] += 1
                    if df is not None and not df.empty:
                        out[sym] = df
                        stats["ok"] += 1
                        cov_status = meta.get("coverage_status") or "verified_complete"
                        if cov_status == "known_missing_dates":
                            stats["coverage_known_missing_dates"] += 1
                            known_missing_records.append(
                                {
                                    "symbol": sym,
                                    "source": meta.get("source"),
                                    "missing_trade_dates": list(
                                        meta.get("missing_trade_dates") or []
                                    ),
                                    "reason": meta.get("degrade_reason"),
                                }
                            )
                        elif cov_status == "calendar_unverified":
                            stats["coverage_calendar_unverified"] += 1
                            unverified_symbols.append(sym)
                        else:
                            stats["coverage_verified_complete"] += 1
                        if meta.get("degraded"):
                            stats["degraded"] += 1
                            reason_key = str(meta.get("degrade_reason") or "degraded")
                            stats["degraded_reason_counts"][reason_key] = (
                                stats["degraded_reason_counts"].get(reason_key, 0) + 1
                            )
                            if cov_status == "verified_complete":
                                degraded_fallback_records.append(
                                    {
                                        "symbol": sym,
                                        "source": meta.get("source"),
                                        "coverage_status": cov_status,
                                        "reason": meta.get("degrade_reason"),
                                    }
                                )

        limit = self._PRELOAD_AFFECTED_SYMBOL_SAMPLE_LIMIT

        def _apply_batch_summary_lists() -> None:
            stats["known_missing_dates_symbols"] = sorted(
                known_missing_records, key=lambda item: item["symbol"]
            )[:limit]
            stats["calendar_unverified_symbols"] = sorted(unverified_symbols)[:limit]
            stats["degraded_fallback_symbols"] = sorted(
                degraded_fallback_records, key=lambda item: item["symbol"]
            )[:limit]

        def _converge_batch_to_facts(new_facts: _IntervalCalendarFacts) -> str:
            nonlocal batch_facts, batch_cal_rev, expected_trade_dates, calendar_unverified_reason
            nonlocal proven_prev_map, out, disk_hit_frames
            nonlocal known_missing_records, unverified_symbols, degraded_fallback_records
            batch_facts = new_facts
            batch_cal_rev = new_facts.cal_rev
            expected_trade_dates = new_facts.expected_trade_dates
            calendar_unverified_reason = new_facts.unverified_reason
            proven_prev_map = new_facts.proven_prev_map
            if expected_trade_dates == []:
                out = {}
                disk_hit_frames = []
                stats["calendar_status"] = "verified_holiday"
                stats["calendar_unverified_reason"] = None
                stats["ok"] = 0
                stats["missing"] = len(symbols)
                stats["error"] = 0
                stats["coverage_verified_complete"] = 0
                stats["coverage_known_missing_dates"] = 0
                stats["coverage_calendar_unverified"] = 0
                stats["degraded"] = 0
                stats["degraded_reason_counts"] = {}
                stats["known_missing_dates_symbols"] = []
                stats["calendar_unverified_symbols"] = []
                stats["degraded_fallback_symbols"] = []
                return "holiday"

            filtered_out: dict[str, pd.DataFrame] = {}
            known_missing_records = []
            unverified_symbols = []
            degraded_fallback_records = []
            stats["coverage_verified_complete"] = 0
            stats["coverage_known_missing_dates"] = 0
            stats["coverage_calendar_unverified"] = 0
            stats["degraded"] = 0
            stats["degraded_reason_counts"] = {}
            if expected_trade_dates is not None:
                stats["calendar_status"] = "verified_complete"
                stats["calendar_unverified_reason"] = None
                final_exp_set = set(expected_trade_dates)
            else:
                stats["calendar_status"] = "unverified"
                stats["calendar_unverified_reason"] = calendar_unverified_reason
                final_exp_set = None

            disk_cache = self._get_disk_cache()
            cal_tokens = self._parse_calendar_rev_tokens(batch_cal_rev)

            for sym in symbols:
                sym_6 = self._to_symbol_6(sym)
                meta = sym_meta_map.setdefault(sym, {})
                if meta.get("is_error"):
                    continue
                src_df = raw_out_frames.get(sym, out.get(sym))
                clean_sym_df = (
                    self._finalize_daily_bars_df(
                        src_df,
                        req_sd,
                        req_ed,
                        expected_trade_dates=expected_trade_dates,
                        proven_prev_map=proven_prev_map,
                    )
                    if isinstance(src_df, pd.DataFrame) and not src_df.empty
                    else pd.DataFrame()
                )
                # 若某票此前仅拿到已按旧日历裁过的帧（如旧内存命中）或未抓过上游（非确无数据），
                # 且新日历重开缺日，仅重取这一只受影响标的，避免整批再次打远端。
                if (
                    final_exp_set is not None
                    and use_internal_get_daily_bars
                    and not meta.get("had_unfiltered_raw")
                    and not meta.get("truly_empty_source")
                    and (final_exp_set - self._extract_df_dates(clean_sym_df))
                ):
                    refetch_sink: dict[str, Any] = {}
                    refetched = self._get_daily_bars_timed(
                        sym,
                        req_sd,
                        req_ed,
                        adjust=adjust,
                        persist_to_db=True,
                        _precomputed_facts=new_facts,
                        _raw_out_sink=refetch_sink,
                    )
                    if (
                        refetched.available
                        and isinstance(refetched.data, pd.DataFrame)
                        and not refetched.data.empty
                    ):
                        raw_refetched = refetch_sink.get("raw_df", refetched.data)
                        clean_sym_df = self._finalize_daily_bars_df(
                            raw_refetched,
                            req_sd,
                            req_ed,
                            expected_trade_dates=expected_trade_dates,
                            proven_prev_map=proven_prev_map,
                        )
                        if isinstance(raw_refetched, pd.DataFrame):
                            raw_out_frames[sym] = raw_refetched
                            src_df = raw_refetched
                        meta["base_result"] = refetch_sink.get("base_result") or refetched
                        meta["source"] = (refetched.query_info or {}).get("source")
                        meta["shareable"] = bool(
                            refetch_sink.get(
                                "shareable",
                                self._shareable_daily_prices(refetched, adjust),
                            )
                        )
                        meta["update_disk"] = bool(refetch_sink.get("update_disk", False))
                        meta["written_disk_dates"] = set(
                            refetch_sink.get("written_disk_dates") or ()
                        )
                        meta["worker_cal_rev"] = refetch_sink.get("cal_rev")
                        meta["bar_rev"] = refetch_sink.get("bar_rev")
                        meta["had_unfiltered_raw"] = bool(
                            refetch_sink.get("had_unfiltered_raw", True)
                        )
                        meta["truly_empty_source"] = False
                    elif refetch_sink.get("truly_empty_source"):
                        meta["truly_empty_source"] = True
                if clean_sym_df.empty:
                    continue

                if worker_path_map.get(sym) == "missing":
                    rec_source = meta.get("source")
                    base_info = (
                        (meta["base_result"].query_info or {})
                        if isinstance(meta.get("base_result"), ProviderResult)
                        else {}
                    )
                    if rec_source in ("gm_provider", "disk_cache+gm_incremental"):
                        worker_path_map[sym] = "gm_fallback"
                        stats["gm_fallback"] += 1
                    elif base_info.get("stockdb_price_fallback"):
                        worker_path_map[sym] = "stockdb_price_fallback"
                        stats["stockdb_price_fallback"] += 1
                    elif rec_source == "disk_cache":
                        worker_path_map[sym] = "disk_hit"
                        stats["disk_hit"] += 1
                    else:
                        worker_path_map[sym] = "sina_fallback"
                        stats["sina_fallback"] += 1

                committed_bar_rev = meta.get("bar_rev")
                did_canonical_merge = False
                if meta.get("shareable") and meta.get("update_disk"):
                    raw_disk_src = meta.get("raw_disk_df")
                    write_src = (
                        raw_disk_src
                        if isinstance(raw_disk_src, pd.DataFrame)
                        else src_df
                    )
                    write_df = (
                        self._finalize_daily_bars_df(
                            write_src,
                            req_sd,
                            req_ed,
                            expected_trade_dates=expected_trade_dates,
                            proven_prev_map=proven_prev_map,
                        )
                        if isinstance(write_src, pd.DataFrame)
                        else pd.DataFrame()
                    )
                    write_dates = self._extract_df_dates(write_df)
                    written_so_far: set[str] = meta.setdefault(
                        "written_disk_dates", set()
                    )
                    newly_allowed_dates = write_dates - written_so_far
                    if newly_allowed_dates and not write_df.empty:
                        date_col = (
                            "__bt_date_key"
                            if "__bt_date_key" in write_df.columns
                            else "date"
                        )
                        add_df = write_df[
                            write_df[date_col]
                            .astype(str)
                            .str.slice(0, 10)
                            .isin(newly_allowed_dates)
                        ].reset_index(drop=True)
                    else:
                        add_df = pd.DataFrame()
                    if not add_df.empty:
                        cal_conflict = False
                        try:
                            if cal_tokens != (None, None) and _disk_supports(
                                disk_cache,
                                "consume_last_daily_put_calendar_conflict",
                            ):
                                self._put_daily_bars_timed(
                                    disk_cache,
                                    sym_6,
                                    adjust,
                                    add_df,
                                    expected_cal_tokens=cal_tokens,
                                    calendar_exchange="SSE",
                                    preserve_existing_dates=True,
                                )
                                cal_conflict = bool(
                                    disk_cache.consume_last_daily_put_calendar_conflict(
                                        sym_6, adjust
                                    )
                                )
                            else:
                                self._put_daily_bars_timed(
                                    disk_cache, sym_6, adjust, add_df
                                )
                            if not cal_conflict:
                                written_so_far.update(newly_allowed_dates)
                                self._bump_local_daily_bars_rev(sym_6, adjust)
                        except (
                            AttributeError,
                            KeyError,
                            OSError,
                            RuntimeError,
                            TypeError,
                            ValueError,
                        ):
                            logger.debug(
                                "批末日线缓存补写失败 | symbol=%s", sym_6, exc_info=True
                            )
                        if cal_conflict:
                            return "conflict"
                        put_outcome = None
                        if _disk_supports(disk_cache, "consume_last_daily_put"):
                            try:
                                raw_outcome = disk_cache.consume_last_daily_put(
                                    sym_6, adjust
                                )
                                if (
                                    isinstance(raw_outcome, tuple)
                                    and len(raw_outcome) == 2
                                    and isinstance(raw_outcome[0], pd.DataFrame)
                                    and isinstance(raw_outcome[1], str)
                                ):
                                    put_outcome = raw_outcome
                            except (
                                AttributeError,
                                KeyError,
                                OSError,
                                RuntimeError,
                                TypeError,
                                ValueError,
                            ):
                                put_outcome = None
                        if put_outcome is not None:
                            merged_full, committed_tok = put_outcome
                            committed_bar_rev = self._compose_daily_bars_rev(
                                sym_6, adjust, committed_tok
                            )
                            if not merged_full.empty:
                                merged_slice = self._finalize_daily_bars_df(
                                    merged_full,
                                    req_sd,
                                    req_ed,
                                    expected_trade_dates=expected_trade_dates,
                                    proven_prev_map=proven_prev_map,
                                )
                                if not merged_slice.empty:
                                    clean_sym_df = merged_slice
                                raw_out_frames[sym] = (
                                    self._finalize_daily_bars_df(
                                        pd.concat(
                                            [src_df, merged_full], ignore_index=True
                                        ),
                                        req_sd,
                                        req_ed,
                                    )
                                    if isinstance(src_df, pd.DataFrame)
                                    and not src_df.empty
                                    else merged_full
                                )
                                src_df = raw_out_frames[sym]
                                if adjust == "hfq":
                                    disk_hit_raw_by_sym[sym_6] = merged_full
                                    disk_hit_bar_revs[sym_6] = committed_bar_rev
                        else:
                            latest_raw, latest_bar_rev = (
                                self._get_daily_bars_partial_raw_with_bar_rev(
                                    sym_6, req_sd, req_ed, adjust
                                )
                            )
                            committed_bar_rev = latest_bar_rev
                            if not latest_raw.empty:
                                latest_slice = self._finalize_daily_bars_df(
                                    latest_raw,
                                    req_sd,
                                    req_ed,
                                    expected_trade_dates=expected_trade_dates,
                                    proven_prev_map=proven_prev_map,
                                )
                                if not latest_slice.empty:
                                    clean_sym_df = latest_slice
                                raw_out_frames[sym] = latest_raw
                                src_df = latest_raw
                                if adjust == "hfq":
                                    disk_hit_raw_by_sym[sym_6] = latest_raw
                                    disk_hit_bar_revs[sym_6] = committed_bar_rev
                            elif adjust == "hfq":
                                disk_hit_raw_by_sym[sym_6] = src_df
                                if isinstance(committed_bar_rev, str):
                                    disk_hit_bar_revs[sym_6] = committed_bar_rev
                        meta["bar_rev"] = committed_bar_rev
                        did_canonical_merge = True

                # 若本票无需补写新日期、但批内在途期间他进程已发布更新的规范价量，
                # 以最新规范快照对齐交付帧与缓存凭据，绝不把新令牌贴到旧帧上。
                if (
                    not did_canonical_merge
                    and meta.get("shareable")
                    and meta.get("worker_cal_rev") != batch_cal_rev
                ):
                    live_bar_rev = self._get_daily_bars_revision(sym_6, adjust)
                    if live_bar_rev != committed_bar_rev:
                        latest_raw, latest_bar_rev = (
                            self._get_daily_bars_partial_raw_with_bar_rev(
                                sym_6, req_sd, req_ed, adjust
                            )
                        )
                        if not latest_raw.empty:
                            latest_slice = self._finalize_daily_bars_df(
                                latest_raw,
                                req_sd,
                                req_ed,
                                expected_trade_dates=expected_trade_dates,
                                proven_prev_map=proven_prev_map,
                            )
                            if not latest_slice.empty:
                                clean_sym_df = latest_slice
                            raw_out_frames[sym] = latest_raw
                            src_df = latest_raw
                            committed_bar_rev = latest_bar_rev
                            meta["bar_rev"] = committed_bar_rev
                            if adjust == "hfq" and sym_6 in disk_hit_raw_by_sym:
                                disk_hit_raw_by_sym[sym_6] = latest_raw
                                disk_hit_bar_revs[sym_6] = committed_bar_rev

                clean_dates = self._extract_df_dates(clean_sym_df)
                base_res = meta.get("base_result")
                if isinstance(base_res, ProviderResult):
                    cur_res = ProviderResult(
                        status=base_res.status,
                        data=clean_sym_df,
                        query_info=dict(base_res.query_info or {}),
                        degrade_reason=base_res.degrade_reason,
                        error_message=base_res.error_message,
                    )
                else:
                    cur_res = ProviderResult(
                        status=(
                            ProviderStatus.DEGRADED
                            if meta.get("degraded")
                            else ProviderStatus.OK
                        ),
                        data=clean_sym_df,
                        query_info={
                            "provider": self.provider_name,
                            "symbol": sym,
                            "symbol_6": sym_6,
                            "start_date": req_sd,
                            "end_date": req_ed,
                            "adjust": adjust,
                            "source": meta.get("source"),
                        },
                        degrade_reason=meta.get("degrade_reason"),
                    )
                updated_res = self._attach_coverage_metadata(
                    cur_res,
                    clean_dates,
                    expected_trade_dates,
                    calendar_unverified_reason,
                    str(
                        meta.get("coverage_missing_reason")
                        or "拉取后仍存在缺失交易日数据"
                    ),
                )

                if (
                    meta.get("worker_cal_rev") != batch_cal_rev or did_canonical_merge
                ) and worker_path_map.get(sym) not in (
                    "closing_prefix",
                    "closing_prefix_after_sina",
                ):
                    eff_bar_rev = (
                        committed_bar_rev
                        if isinstance(committed_bar_rev, str)
                        else self._get_daily_bars_revision(sym_6, adjust)
                    )
                    cache_key = ("daily_bars", sym_6, req_sd, req_ed, adjust)
                    self._set_rev_tagged_cache(
                        cache_key,
                        ttl_seconds=self._resolve_daily_mem_ttl(updated_res),
                        result=updated_res,
                        cal_rev=self._compose_daily_cache_tag(
                            batch_cal_rev, eff_bar_rev
                        ),
                    )
                    meta["worker_cal_rev"] = batch_cal_rev

                meta["base_result"] = updated_res
                upd_info = updated_res.query_info or {}
                cov_status = upd_info.get("coverage_status") or "verified_complete"
                is_degraded = updated_res.status == ProviderStatus.DEGRADED
                meta["coverage_status"] = cov_status
                meta["degraded"] = is_degraded
                meta["degrade_reason"] = updated_res.degrade_reason
                meta["missing_trade_dates"] = upd_info.get("missing_trade_dates")

                filtered_out[sym] = clean_sym_df
                if cov_status == "calendar_unverified":
                    stats["coverage_calendar_unverified"] += 1
                    unverified_symbols.append(sym)
                elif cov_status == "known_missing_dates":
                    stats["coverage_known_missing_dates"] += 1
                    known_missing_records.append(
                        {
                            "symbol": sym,
                            "source": meta.get("source"),
                            "missing_trade_dates": list(
                                upd_info.get("missing_trade_dates") or []
                            ),
                            "reason": updated_res.degrade_reason,
                        }
                    )
                else:
                    stats["coverage_verified_complete"] += 1

                if is_degraded:
                    stats["degraded"] += 1
                    reason_key = str(updated_res.degrade_reason or "degraded")
                    stats["degraded_reason_counts"][reason_key] = (
                        stats["degraded_reason_counts"].get(reason_key, 0) + 1
                    )
                    if cov_status == "verified_complete":
                        degraded_fallback_records.append(
                            {
                                "symbol": sym,
                                "source": meta.get("source"),
                                "coverage_status": "verified_complete",
                                "reason": updated_res.degrade_reason,
                            }
                        )

            out = filtered_out
            stats["ok"] = len(out)
            stats["missing"] = max(0, len(symbols) - len(out) - stats["error"])
            if disk_hit_raw_by_sym:
                clean_disk_frames: list[tuple[str, pd.DataFrame]] = []
                for sym_6, raw_ddf in disk_hit_raw_by_sym.items():
                    clean_ddf = self._finalize_daily_bars_df(
                        raw_ddf,
                        req_sd,
                        req_ed,
                        expected_trade_dates=expected_trade_dates,
                        proven_prev_map=proven_prev_map,
                    )
                    if not clean_ddf.empty:
                        clean_disk_frames.append((sym_6, clean_ddf))
                disk_hit_frames = clean_disk_frames
            _apply_batch_summary_lists()
            return "ok"

        def _converge_batch_until_stable() -> bool:
            for _conv_attempt in range(3):
                outcome = _converge_batch_to_facts(
                    self._inspect_interval_calendar_facts(req_sd, req_ed)
                )
                if outcome == "holiday":
                    return True
                if (
                    outcome == "ok"
                    and self._get_calendar_revision("SSE") == batch_cal_rev
                ):
                    return False
            return False

        # worker 价格慢 I/O 结束后、汇总交付及批量 PG 同步前，按批 O(1) 复核最终日历版本；
        # 若在途期间日历已修订为休市或变更有效日期（或任一 worker 观察到不同日历版本），
        # 立即按同一最终生效日历收敛整批交付与待写帧。
        if self._get_calendar_revision("SSE") != batch_cal_rev or any(
            m.get("worker_cal_rev") not in (None, batch_cal_rev)
            for m in sym_meta_map.values()
        ):
            if _converge_batch_until_stable():
                return {}, stats
        else:
            _apply_batch_summary_lists()

        if adjust == "hfq" and disk_hit_frames:
            for _sync_attempt in range(3):
                if not disk_hit_frames:
                    break
                _PERSIST_STATE_LOCAL.calendar_stale = False
                self._invoke_sync_cached_daily_bars(
                    disk_hit_frames,
                    expected_trade_dates=expected_trade_dates,
                    bar_revs=disk_hit_bar_revs,
                    expected_cal_rev=batch_cal_rev,
                    proven_prev_map=proven_prev_map,
                )
                if (
                    not getattr(_PERSIST_STATE_LOCAL, "calendar_stale", False)
                    and self._get_calendar_revision("SSE") == batch_cal_rev
                ):
                    break
                if _converge_batch_until_stable():
                    return {}, stats

        # 仅供日级策略解释本批交付帧；复用最终收敛的日历，不为逐票因子另查日历。
        stats["proven_prev_dates"] = dict(proven_prev_map)
        stats["target_closed"] = (
            expected_trade_dates is not None and req_ed not in expected_trade_dates
        ) or any(prev < req_ed < cur for cur, prev in proven_prev_map.items())
        if use_closing_quotes:
            # 与共享价格缓存完全隔离：只在最终日历收敛、批量 PG 同步结束后生成任务帧。
            appended = set()
            for sym in symbols:
                code, audit = self._to_symbol_6(sym), delivery[sym]
                quote, frame = close_bars.get(code), out.get(sym)
                meta = sym_meta_map.get(sym, {})
                audit["primary_source"] = meta.get("source")
                audit["path"] = worker_path_map.get(sym)
                section = today_map.get(code) or {}
                audit["stockdb_section"] = {
                    "status": stats.get("stockdb_section_status", "not_requested"),
                    "row_date": str(section.get("date"))[:10]
                    if section.get("date")
                    else None,
                }
                audit["tencent"] = close_evidence.get(code, {"status": "not_requested"})
                end = (
                    None
                    if frame is None or frame.empty
                    else str(frame.iloc[-1].get("date"))[:10]
                )
                audit["primary_last_date"] = end
                audit["price_source"] = meta.get("source") if end == req_ed else None
                if quote is None or stats["target_closed"]:
                    continue
                if frame is None or frame.empty:
                    audit["append_skipped"] = "no_history"
                    continue
                if end == req_ed:
                    raw_turn = pd.to_numeric(
                        frame.iloc[-1].get("turnover_rate"), errors="coerce"
                    )
                    if quote["turnover_rate"] is not None and (
                        pd.isna(raw_turn) or not math.isfinite(raw_turn) or raw_turn < 0
                    ):
                        copy = frame.copy()
                        copy.loc[copy.index[-1], "turnover_rate"] = quote[
                            "turnover_rate"
                        ]
                        out[sym] = copy
                        audit["turnover_source"] = "tencent_close"
                elif self._has_adjacent_daily_close(frame, proven_prev_map.get(req_ed)):
                    extended = self._extend_hfq_with_stockdb_today(frame, req_ed, quote)
                    if extended is not None:
                        out[sym] = extended
                        audit["price_source"] = "tencent_close"
                        audit["turnover_source"] = (
                            "tencent_close"
                            if quote["turnover_rate"] is not None
                            else None
                        )
                        appended.add(sym)
                    else:
                        audit["append_skipped"] = "invalid_history_or_price"
                else:
                    audit["append_skipped"] = "no_adjacent_history"
            if appended:
                # 若历史中另有缺日，保留该缺口，不把已经交付的目标日也报作缺失。
                for rec in known_missing_records:
                    if rec["symbol"] in appended:
                        rec["missing_trade_dates"] = [
                            d for d in rec["missing_trade_dates"] if d != req_ed
                        ]
                complete = sum(
                    not r["missing_trade_dates"] and r["symbol"] in appended
                    for r in known_missing_records
                )
                stats["coverage_verified_complete"] += complete
                stats["coverage_known_missing_dates"] -= complete
                known_missing_records = [
                    r
                    for r in known_missing_records
                    if r["symbol"] not in appended or r["missing_trade_dates"]
                ]
                _apply_batch_summary_lists()
            stats["delivery_by_symbol"] = delivery
        return out, stats

    def get_daily_bars(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        adjust: str = "hfq",
        persist_to_db: bool = True,
    ) -> ProviderResult:
        """获取历史日线 OHLCV + 换手率（外层只负责日级 worker 耗时埋点）。"""
        return self._get_daily_bars_timed(
            symbol, start_date, end_date, adjust=adjust, persist_to_db=persist_to_db
        )

    def _get_daily_bars_timed(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        *,
        adjust: str = "hfq",
        persist_to_db: bool = True,
        _precomputed_calendar: tuple[list[str] | None, str | None] | None = None,
        _precomputed_cal_rev: str | None = None,
        _precomputed_bar_token: str | None = None,
        _precomputed_facts: _IntervalCalendarFacts | None = None,
        _has_closing_quote: bool = False,
        _raw_out_sink: dict[str, Any] | None = None,
    ) -> ProviderResult:
        started = time.perf_counter()
        result: ProviderResult | None = None
        try:
            result = self._get_daily_bars_impl(
                symbol,
                start_date,
                end_date,
                adjust,
                persist_to_db,
                _precomputed_calendar=_precomputed_calendar,
                _precomputed_cal_rev=_precomputed_cal_rev,
                _precomputed_bar_token=_precomputed_bar_token,
                _precomputed_facts=_precomputed_facts,
                _has_closing_quote=_has_closing_quote,
                _raw_out_sink=_raw_out_sink,
            )
            return result
        finally:
            perf.observe_call(
                "daily_bars",
                time.perf_counter() - started,
                _result_source(result),
            )

    def _get_daily_bars_impl(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        adjust: str = "hfq",
        persist_to_db: bool = True,
        *,
        _precomputed_calendar: tuple[list[str] | None, str | None] | None = None,
        _precomputed_cal_rev: str | None = None,
        _precomputed_bar_token: str | None = None,
        _precomputed_facts: _IntervalCalendarFacts | None = None,
        _has_closing_quote: bool = False,
        _raw_out_sink: dict[str, Any] | None = None,
    ) -> ProviderResult:
        """获取历史日线 OHLCV + 换手率。

        查询顺序：内存 → Redis → 新浪 → GM → 整段 StockDB。复权兜底不参与跨源拼接。
        无复权维度的 daily_bars 只存新浪基准的后复权序列。
        """
        adjust = self._normalize_daily_adjust(adjust)
        req_sd = self._normalize_date_str(start_date)
        req_ed = self._normalize_date_str(end_date)
        symbol_6 = self._to_symbol_6(symbol)
        query = {
            "provider": self.provider_name,
            "symbol": symbol,
            "symbol_6": symbol_6,
            "start_date": req_sd,
            "end_date": req_ed,
            "adjust": adjust,
        }
        cache_key = ("daily_bars", symbol_6, req_sd, req_ed, adjust)
        cur_cal_rev = (
            _precomputed_facts.cal_rev
            if _precomputed_facts is not None
            else (
                _precomputed_cal_rev
                if _precomputed_cal_rev is not None
                else self._get_calendar_revision("SSE")
            )
        )
        cur_bar_rev = self._get_daily_bars_revision(
            symbol_6, adjust, precomputed_disk_token=_precomputed_bar_token
        )
        cur_cache_tag = self._compose_daily_cache_tag(cur_cal_rev, cur_bar_rev)

        def maybe_persist(
            result: ProviderResult,
            *,
            is_cache_hit: bool = False,
            persist_expected_dates: list[str] | None = None,
            persist_write_df: pd.DataFrame | None = None,
            persist_bar_rev: str | None = None,
            persist_cal_rev: str | None = None,
            persist_proven_prev_map: dict[str, str] | None = None,
        ) -> bool:
            """按规范后复权规则落库或幂等同步；返回本次是否在 PG 锁内触发过 sina-v2 对账修正。"""
            _PERSIST_STATE_LOCAL.calendar_stale = False
            if not (
                persist_to_db
                and adjust == "hfq"
                and result.available
                and isinstance(result.data, pd.DataFrame)
                and not result.data.empty
            ):
                return False
            if not self._shareable_daily_prices(result, adjust):
                # 返回 GM/StockDB 等不可共享整段备源时：绝不写备源价量进 PG/Redis，
                # 但仍须把“返回哪套整段价”与“撤销规范库中已证伪单日派生”解耦。
                if persist_expected_dates is not None or persist_proven_prev_map:
                    self._retract_unsupported_canonical_derived_in_db(
                        symbol_6,
                        persist_expected_dates,
                        req_sd=req_sd,
                        req_ed=req_ed,
                        expected_cal_rev=persist_cal_rev,
                        proven_prev_map=persist_proven_prev_map,
                    )
                return False
            reconciled = False
            retract_map = self._unsupported_derived_prev_map(
                result.data,
                persist_expected_dates,
                proven_prev_map=persist_proven_prev_map,
            )
            using_real_sync = (
                getattr(self._sync_cached_daily_bars_to_db, "__func__", None)
                is BarsProvider._sync_cached_daily_bars_to_db
            )
            eff_bar_rev = persist_bar_rev if using_real_sync else None
            if is_cache_hit:
                if not self._frame_already_persisted(
                    symbol_6,
                    result.data,
                    expected_trade_dates=persist_expected_dates,
                    bar_rev=eff_bar_rev,
                    proven_prev_map=persist_proven_prev_map,
                ):
                    self._invoke_sync_cached_daily_bars(
                        [(symbol_6, result.data)],
                        expected_trade_dates=persist_expected_dates,
                        bar_revs={symbol_6: persist_bar_rev},
                        expected_cal_rev=persist_cal_rev,
                        proven_prev_map=persist_proven_prev_map,
                    )
                return False

            if persist_write_df is not None and not persist_write_df.empty:
                # 增量拉取仅把本轮真正从规范上游抓取的行直接写入 PG，
                # 绝不把先读出的旧缓存历史冒充新行倒写；其余已缓存日期走幂等对账同步。
                inc_df = self._prepare_persist_daily_bars_df(
                    persist_write_df,
                    expected_trade_dates=persist_expected_dates,
                    proven_prev_map=persist_proven_prev_map,
                )
                inc_dates = self._extract_df_dates(inc_df)
                inc_retract = {
                    td: prev_td
                    for td, prev_td in retract_map.items()
                    if td in inc_dates
                }
                _PERSIST_STATE_LOCAL.reconciled = False
                _PERSIST_STATE_LOCAL.calendar_stale = False
                ok = self._invoke_persist_daily_bars(
                    symbol_6,
                    inc_df,
                    inc_retract,
                    expected_cal_rev=persist_cal_rev,
                    proven_prev_map=persist_proven_prev_map,
                )
                reconciled = bool(getattr(_PERSIST_STATE_LOCAL, "reconciled", False))
                if getattr(_PERSIST_STATE_LOCAL, "calendar_stale", False) or ok is False:
                    return reconciled
                if not reconciled and persist_expected_dates is not None:
                    self._mark_dates_persisted(
                        symbol_6,
                        inc_dates,
                        self._extract_derived_dates(inc_df),
                        retracted_dates=set(inc_retract.keys()),
                        bar_rev=persist_bar_rev,
                    )
                if not self._frame_already_persisted(
                    symbol_6,
                    result.data,
                    expected_trade_dates=persist_expected_dates,
                    bar_rev=eff_bar_rev,
                    proven_prev_map=persist_proven_prev_map,
                ):
                    self._invoke_sync_cached_daily_bars(
                        [(symbol_6, result.data)],
                        expected_trade_dates=persist_expected_dates,
                        bar_revs={symbol_6: persist_bar_rev},
                        expected_cal_rev=persist_cal_rev,
                        proven_prev_map=persist_proven_prev_map,
                    )
                return reconciled

            df_dates = self._extract_df_dates(result.data)
            persist_df = self._prepare_persist_daily_bars_df(
                result.data,
                expected_trade_dates=persist_expected_dates,
                proven_prev_map=persist_proven_prev_map,
            )
            _PERSIST_STATE_LOCAL.reconciled = False
            _PERSIST_STATE_LOCAL.calendar_stale = False
            ok = self._invoke_persist_daily_bars(
                symbol_6,
                persist_df,
                retract_map,
                expected_cal_rev=persist_cal_rev,
                proven_prev_map=persist_proven_prev_map,
            )
            reconciled = bool(getattr(_PERSIST_STATE_LOCAL, "reconciled", False))
            if getattr(_PERSIST_STATE_LOCAL, "calendar_stale", False):
                return reconciled
            if ok is not False and not reconciled and persist_expected_dates is not None:
                self._mark_dates_persisted(
                    symbol_6,
                    df_dates,
                    self._extract_derived_dates(persist_df),
                    retracted_dates=set(retract_map.keys()),
                    bar_rev=persist_bar_rev,
                )
            return reconciled

        probed_facts: _IntervalCalendarFacts | None = _precomputed_facts
        probed_calendar: tuple[list[str] | None, str | None] | None = (
            (probed_facts.expected_trade_dates, probed_facts.unverified_reason)
            if probed_facts is not None
            else _precomputed_calendar
        )
        probed_cal_rev: str | None = (
            probed_facts.cal_rev
            if probed_facts is not None
            else (cur_cal_rev if _precomputed_calendar is not None else None)
        )
        cached = self._get_rev_tagged_cache(cache_key, cur_cache_tag)
        if cached is not None:
            cached_cov = (cached.query_info or {}).get("coverage_status")
            if cached_cov == "calendar_unverified":
                if probed_facts is None and probed_calendar is None:
                    probed_facts = self._inspect_interval_calendar_facts(req_sd, req_ed)
                    probed_calendar = (
                        probed_facts.expected_trade_dates,
                        probed_facts.unverified_reason,
                    )
                    probed_cal_rev = probed_facts.cal_rev
                if probed_calendar is not None and probed_calendar[0] is not None:
                    # 日历覆盖恢复完整：跳过未验证短缓存，重走完整核对与补齐
                    cached = None
        if cached is not None:
            perf.incr("daily_bars_mem_cache_hit")
            mem_cal_stale = False
            if (
                persist_to_db
                and adjust == "hfq"
                and cached.available
                and isinstance(cached.data, pd.DataFrame)
                and not cached.data.empty
            ):
                mem_expected = (
                    probed_calendar[0] if probed_calendar is not None else None
                )
                mem_proven_prev = (
                    probed_facts.proven_prev_map if probed_facts is not None else None
                )
                if mem_expected is None:
                    cal_cached = self._get_rev_tagged_cache(
                        ("trade_calendar", req_sd, req_ed, "SSE"), cur_cal_rev
                    )
                    if (
                        cal_cached is not None
                        and cal_cached.ok
                        and isinstance(cal_cached.data, list)
                        and (cal_cached.query_info or {}).get("coverage_complete")
                    ):
                        mem_expected = [
                            str(d).strip()[:10] for d in cal_cached.data if d
                        ]
                if not self._shareable_daily_prices(cached, adjust):
                    if probed_facts is None and probed_calendar is None and mem_expected is None:
                        probed_facts = self._inspect_interval_calendar_facts(
                            req_sd, req_ed
                        )
                        probed_calendar = (
                            probed_facts.expected_trade_dates,
                            probed_facts.unverified_reason,
                        )
                        probed_cal_rev = probed_facts.cal_rev
                        mem_expected = probed_facts.expected_trade_dates
                        mem_proven_prev = probed_facts.proven_prev_map
                    maybe_persist(
                        cached,
                        is_cache_hit=True,
                        persist_expected_dates=mem_expected,
                        persist_bar_rev=cur_bar_rev,
                        persist_cal_rev=probed_cal_rev or cur_cal_rev,
                        persist_proven_prev_map=mem_proven_prev,
                    )
                    mem_cal_stale = bool(
                        getattr(_PERSIST_STATE_LOCAL, "calendar_stale", False)
                    )
                else:
                    using_real_sync = (
                        getattr(self._sync_cached_daily_bars_to_db, "__func__", None)
                        is BarsProvider._sync_cached_daily_bars_to_db
                    )
                    mem_bar_rev = cur_bar_rev if using_real_sync else None
                    needs_sync = not self._frame_already_persisted(
                        symbol_6,
                        cached.data,
                        expected_trade_dates=mem_expected,
                        bar_rev=mem_bar_rev,
                        proven_prev_map=mem_proven_prev,
                    )
                    if (
                        not needs_sync
                        and mem_expected is None
                        and settings.daily_bars_derive_derived_fields_enabled
                    ):
                        ordered_cached = sorted(self._extract_df_dates(cached.data))
                        if len(ordered_cached) >= 2:
                            lock, _, derived_map, _ = (
                                self._get_persisted_daily_tracker()
                            )
                            with lock:
                                known_derived = derived_map.get(symbol_6) or set()
                                missing_tail = set(ordered_cached[1:]) - known_derived
                            if missing_tail:
                                if probed_facts is None and probed_calendar is None:
                                    probed_facts = (
                                        self._inspect_interval_calendar_facts(
                                            req_sd, req_ed
                                        )
                                    )
                                    probed_calendar = (
                                        probed_facts.expected_trade_dates,
                                        probed_facts.unverified_reason,
                                    )
                                    probed_cal_rev = probed_facts.cal_rev
                                mem_expected = (
                                    probed_calendar[0]
                                    if probed_calendar is not None
                                    else None
                                )
                                mem_proven_prev = (
                                    probed_facts.proven_prev_map
                                    if probed_facts is not None
                                    else None
                                )
                                needs_sync = not self._frame_already_persisted(
                                    symbol_6,
                                    cached.data,
                                    expected_trade_dates=mem_expected,
                                    bar_rev=mem_bar_rev,
                                    proven_prev_map=mem_proven_prev,
                                )
                    if needs_sync:
                        if (
                            probed_facts is None
                            and probed_calendar is None
                            and mem_expected is None
                        ):
                            probed_facts = self._inspect_interval_calendar_facts(
                                req_sd, req_ed
                            )
                            probed_calendar = (
                                probed_facts.expected_trade_dates,
                                probed_facts.unverified_reason,
                            )
                            probed_cal_rev = probed_facts.cal_rev
                            mem_expected = probed_facts.expected_trade_dates
                            mem_proven_prev = probed_facts.proven_prev_map
                        maybe_persist(
                            cached,
                            is_cache_hit=True,
                            persist_expected_dates=mem_expected,
                            persist_bar_rev=cur_bar_rev,
                            persist_cal_rev=probed_cal_rev or cur_cal_rev,
                            persist_proven_prev_map=mem_proven_prev,
                        )
                        mem_cal_stale = bool(
                            getattr(_PERSIST_STATE_LOCAL, "calendar_stale", False)
                        )
            if not mem_cal_stale:
                if _raw_out_sink is not None:
                    _raw_out_sink["raw_df"] = (
                        cached.data if isinstance(cached.data, pd.DataFrame) else None
                    )
                    _raw_out_sink["base_result"] = cached
                    _raw_out_sink["shareable"] = self._shareable_daily_prices(
                        cached, adjust
                    )
                    _raw_out_sink["update_disk"] = False
                    _raw_out_sink["written_disk_dates"] = set()
                    _raw_out_sink["cal_rev"] = cur_cal_rev
                    _raw_out_sink["bar_rev"] = cur_bar_rev
                    _raw_out_sink["had_unfiltered_raw"] = False
                return cached
            probed_facts = None
            probed_calendar = None
            probed_cal_rev = None

        disk_cache = self._get_disk_cache()

        if probed_facts is not None:
            current_facts = probed_facts
        elif probed_calendar is not None:
            exp_d, _ = probed_calendar
            cal_r = probed_cal_rev if probed_cal_rev is not None else cur_cal_rev
            if exp_d is not None:
                current_facts = _IntervalCalendarFacts(
                    expected_trade_dates=exp_d,
                    unverified_reason=None,
                    cal_rev=cal_r,
                    proven_prev_map={
                        exp_d[i]: exp_d[i - 1]
                        for i in range(1, len(exp_d))
                        if exp_d[i - 1] < exp_d[i]
                    },
                    proven_open_dates=frozenset(exp_d),
                )
            else:
                current_facts = self._inspect_interval_calendar_facts(req_sd, req_ed)
        else:
            current_facts = self._inspect_interval_calendar_facts(req_sd, req_ed)

        expected_trade_dates = current_facts.expected_trade_dates
        calendar_unverified_reason = current_facts.unverified_reason
        store_cal_rev = current_facts.cal_rev
        proven_prev_map = current_facts.proven_prev_map
        proven_open_dates = current_facts.proven_open_dates

        def _holiday_result() -> ProviderResult:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info={
                    **query,
                    "source": "trade_calendar_empty",
                    "coverage_status": "verified_holiday",
                    "coverage_complete": True,
                },
                degrade_reason="请求区间无交易日",
            )

        def _refresh_effective_calendar(*, force: bool = False) -> bool:
            nonlocal current_facts, expected_trade_dates, calendar_unverified_reason
            nonlocal store_cal_rev, proven_prev_map, proven_open_dates
            if force or self._get_calendar_revision("SSE") != store_cal_rev:
                current_facts = self._inspect_interval_calendar_facts(req_sd, req_ed)
                expected_trade_dates = current_facts.expected_trade_dates
                calendar_unverified_reason = current_facts.unverified_reason
                store_cal_rev = current_facts.cal_rev
                proven_prev_map = current_facts.proven_prev_map
                proven_open_dates = current_facts.proven_open_dates
                return True
            return False

        def _get_current_facts() -> _IntervalCalendarFacts:
            _refresh_effective_calendar()
            return current_facts

        if expected_trade_dates == []:
            return _holiday_result()

        closing_prefix_after_sina = False

        def can_finish_with_closing_quote(
            gaps: list[tuple[str, str]], frames: list[pd.DataFrame]
        ) -> bool:
            # 只对已拿到有效收盘报价的盘后批次跳过整段备源；仍按原流程提交新浪新行。
            if (
                not _has_closing_quote
                or adjust != "hfq"
                or expected_trade_dates is None
                or gaps != [(req_ed, req_ed)]
            ):
                return False
            previous = proven_prev_map.get(req_ed)
            # 各帧已按同一日历过滤排序，仅缺目标日。重叠日期与下方合并一样以后者为准。
            for frame in reversed(frames):
                if not frame.empty and frame["__bt_date_key"].iat[-1] == previous:
                    return self._has_adjacent_daily_close(frame, previous)
            return False

        def publish(
            result: ProviderResult,
            *,
            update_disk: bool = False,
            is_cache_hit: bool = False,
            disk_write_df: pd.DataFrame | None = None,
            persist_write_df: pd.DataFrame | None = None,
            raw_data: pd.DataFrame | None = None,
            raw_disk_write_df: pd.DataFrame | None = None,
            raw_persist_write_df: pd.DataFrame | None = None,
            birth_bar_rev: str | None = None,
            coverage_missing_reason: str = "拉取后仍存在缺失交易日数据",
        ) -> ProviderResult:
            base_result = result
            base_raw_data = (
                raw_data
                if raw_data is not None
                else (result.data if isinstance(result.data, pd.DataFrame) else None)
            )
            base_raw_disk_df = (
                raw_disk_write_df if raw_disk_write_df is not None else disk_write_df
            )
            base_raw_persist_df = (
                raw_persist_write_df
                if raw_persist_write_df is not None
                else persist_write_df
            )
            written_disk_dates: set[str] = set()
            final_result = base_result

            def _record_raw_sink(
                res: ProviderResult, *, bar_rev_val: str | None
            ) -> None:
                if _raw_out_sink is None:
                    return
                _raw_out_sink["closing_prefix_after_sina"] = closing_prefix_after_sina
                _raw_out_sink["raw_df"] = base_raw_data
                _raw_out_sink["raw_disk_df"] = base_raw_disk_df
                _raw_out_sink["base_result"] = res
                _raw_out_sink["shareable"] = self._shareable_daily_prices(res, adjust)
                _raw_out_sink["update_disk"] = update_disk
                _raw_out_sink["written_disk_dates"] = set(written_disk_dates)
                _raw_out_sink["cal_rev"] = store_cal_rev
                _raw_out_sink["bar_rev"] = bar_rev_val
                _raw_out_sink["coverage_missing_reason"] = coverage_missing_reason
                _raw_out_sink["had_unfiltered_raw"] = (
                    isinstance(base_raw_data, pd.DataFrame)
                    and not base_raw_data.empty
                )

            for _pub_attempt in range(3):
                cal_changed = _refresh_effective_calendar(force=(_pub_attempt > 0))
                if expected_trade_dates == []:
                    _record_raw_sink(
                        base_result,
                        bar_rev_val=(
                            birth_bar_rev if birth_bar_rev is not None else cur_bar_rev
                        ),
                    )
                    return _holiday_result()

                cur_result = base_result
                if isinstance(base_raw_data, pd.DataFrame):
                    clean_data = self._finalize_daily_bars_df(
                        base_raw_data,
                        req_sd,
                        req_ed,
                        expected_trade_dates=expected_trade_dates,
                        proven_prev_map=proven_prev_map,
                    )
                    if clean_data.empty:
                        _record_raw_sink(
                            base_result,
                            bar_rev_val=(
                                birth_bar_rev
                                if birth_bar_rev is not None
                                else cur_bar_rev
                            ),
                        )
                        if expected_trade_dates is not None:
                            return ProviderResult(
                                status=ProviderStatus.MISSING_DATA,
                                query_info={
                                    **query,
                                    "source": (base_result.query_info or {}).get(
                                        "source", "sina"
                                    ),
                                    "coverage_status": "known_missing_dates",
                                    "coverage_complete": False,
                                    "missing_trade_dates": sorted(
                                        set(expected_trade_dates)
                                    ),
                                },
                                degrade_reason="拉取后无有效交易日行情数据",
                            )
                        return ProviderResult(
                            status=ProviderStatus.MISSING_DATA,
                            query_info={
                                **query,
                                "source": (base_result.query_info or {}).get(
                                    "source", "sina"
                                ),
                                "coverage_status": "calendar_unverified",
                                "coverage_complete": False,
                            },
                            degrade_reason="拉取后无有效交易日行情数据",
                        )
                    cur_result = ProviderResult(
                        status=base_result.status,
                        data=clean_data,
                        query_info=dict(base_result.query_info or {}),
                        degrade_reason=base_result.degrade_reason,
                        error_message=base_result.error_message,
                    )
                    if (
                        cal_changed
                        or _pub_attempt > 0
                        or not isinstance(base_result.data, pd.DataFrame)
                        or len(clean_data) != len(base_result.data)
                        or (base_result.query_info or {}).get("coverage_status") is None
                    ):
                        cur_result = self._attach_coverage_metadata(
                            cur_result,
                            self._extract_df_dates(clean_data),
                            expected_trade_dates,
                            calendar_unverified_reason,
                            coverage_missing_reason,
                        )

                eff_persist_write_df = base_raw_persist_df
                if eff_persist_write_df is not None:
                    eff_persist_write_df = self._finalize_daily_bars_df(
                        eff_persist_write_df,
                        req_sd,
                        req_ed,
                        expected_trade_dates=expected_trade_dates,
                        proven_prev_map=proven_prev_map,
                    )

                committed_bar_rev = (
                    birth_bar_rev if birth_bar_rev is not None else cur_bar_rev
                )
                cal_conflict = False
                if update_disk and self._shareable_daily_prices(cur_result, adjust):
                    write_src = (
                        base_raw_disk_df
                        if base_raw_disk_df is not None
                        else base_raw_data
                    )
                    write_df = (
                        self._finalize_daily_bars_df(
                            write_src,
                            req_sd,
                            req_ed,
                            expected_trade_dates=expected_trade_dates,
                            proven_prev_map=proven_prev_map,
                        )
                        if isinstance(write_src, pd.DataFrame)
                        else None
                    )
                    write_dates = (
                        self._extract_df_dates(write_df)
                        if isinstance(write_df, pd.DataFrame) and not write_df.empty
                        else set()
                    )
                    if write_dates and (
                        not written_disk_dates
                        or not write_dates.issubset(written_disk_dates)
                    ):
                        cal_tokens = self._parse_calendar_rev_tokens(store_cal_rev)
                        try:
                            if cal_tokens != (None, None) and _disk_supports(
                                disk_cache,
                                "consume_last_daily_put_calendar_conflict",
                            ):
                                self._put_daily_bars_timed(
                                    disk_cache,
                                    symbol_6,
                                    adjust,
                                    write_df,
                                    expected_cal_tokens=cal_tokens,
                                    calendar_exchange="SSE",
                                )
                                cal_conflict = bool(
                                    disk_cache.consume_last_daily_put_calendar_conflict(
                                        symbol_6, adjust
                                    )
                                )
                            else:
                                self._put_daily_bars_timed(
                                    disk_cache, symbol_6, adjust, write_df
                                )
                            if not cal_conflict:
                                written_disk_dates.update(write_dates)
                                self._bump_local_daily_bars_rev(symbol_6, adjust)
                        except Exception:
                            logger.debug(
                                "日线缓存写入失败 | symbol=%s", symbol_6, exc_info=True
                            )
                        if cal_conflict:
                            final_result = cur_result
                            continue
                        put_outcome = None
                        if _disk_supports(disk_cache, "consume_last_daily_put"):
                            try:
                                raw_outcome = disk_cache.consume_last_daily_put(
                                    symbol_6, adjust
                                )
                                if (
                                    isinstance(raw_outcome, tuple)
                                    and len(raw_outcome) == 2
                                    and isinstance(raw_outcome[0], pd.DataFrame)
                                    and isinstance(raw_outcome[1], str)
                                ):
                                    put_outcome = raw_outcome
                            except (
                                AttributeError,
                                KeyError,
                                OSError,
                                RuntimeError,
                                TypeError,
                                ValueError,
                            ):
                                put_outcome = None
                        if put_outcome is not None:
                            merged_full, committed_tok = put_outcome
                            if not merged_full.empty:
                                if (
                                    isinstance(base_raw_data, pd.DataFrame)
                                    and not base_raw_data.empty
                                ):
                                    base_raw_data = self._finalize_daily_bars_df(
                                        pd.concat(
                                            [base_raw_data, merged_full],
                                            ignore_index=True,
                                        ),
                                        req_sd,
                                        req_ed,
                                    )
                                else:
                                    base_raw_data = merged_full
                            committed_bar_rev = self._compose_daily_bars_rev(
                                symbol_6, adjust, committed_tok
                            )
                            post_slice = self._finalize_daily_bars_df(
                                merged_full,
                                req_sd,
                                req_ed,
                                expected_trade_dates=expected_trade_dates,
                                proven_prev_map=proven_prev_map,
                            )
                            if not post_slice.empty:
                                # 合并提交后须基于最终实际交付帧与绑定日历统一重算覆盖元数据，
                                # 避免同伴已补齐缺日时仍返回满帧却自相矛盾地报告缺日降级。
                                cur_result = ProviderResult(
                                    status=cur_result.status,
                                    data=post_slice,
                                    query_info=dict(cur_result.query_info or {}),
                                    degrade_reason=cur_result.degrade_reason,
                                    error_message=cur_result.error_message,
                                )
                                cur_result = self._attach_coverage_metadata(
                                    cur_result,
                                    self._extract_df_dates(post_slice),
                                    expected_trade_dates,
                                    calendar_unverified_reason,
                                    coverage_missing_reason,
                                )
                        else:
                            committed_bar_rev = self._get_daily_bars_revision(
                                symbol_6, adjust
                            )

                reconciled = maybe_persist(
                    cur_result,
                    is_cache_hit=is_cache_hit,
                    persist_expected_dates=expected_trade_dates,
                    persist_write_df=eff_persist_write_df,
                    persist_bar_rev=committed_bar_rev,
                    persist_cal_rev=store_cal_rev,
                    persist_proven_prev_map=proven_prev_map,
                )
                if getattr(_PERSIST_STATE_LOCAL, "calendar_stale", False):
                    final_result = cur_result
                    continue

                if reconciled and adjust == "hfq":
                    canonical_df, canonical_bar_rev = (
                        self._get_daily_bars_partial_with_bar_rev(
                            symbol_6,
                            req_sd,
                            req_ed,
                            adjust,
                            expected_trade_dates=expected_trade_dates,
                            proven_prev_map=proven_prev_map,
                        )
                    )
                    if not canonical_df.empty:
                        cur_result = ProviderResult(
                            status=cur_result.status,
                            data=canonical_df,
                            query_info=dict(cur_result.query_info or {}),
                            degrade_reason=cur_result.degrade_reason,
                            error_message=cur_result.error_message,
                        )
                        cur_result = self._attach_coverage_metadata(
                            cur_result,
                            self._extract_df_dates(canonical_df),
                            expected_trade_dates,
                            calendar_unverified_reason,
                            coverage_missing_reason,
                        )
                        committed_bar_rev = canonical_bar_rev

                final_result = cur_result
                if self._get_calendar_revision("SSE") != store_cal_rev:
                    if _pub_attempt < 2:
                        continue
                    _record_raw_sink(final_result, bar_rev_val=committed_bar_rev)
                    return final_result

                # 仅为本轮跳过了整段备源；普通单票查询不能命中这个未尝试补全的前缀。
                if not closing_prefix_after_sina:
                    self._set_rev_tagged_cache(
                        cache_key,
                        ttl_seconds=self._resolve_daily_mem_ttl(final_result),
                        result=final_result,
                        cal_rev=self._compose_daily_cache_tag(
                            store_cal_rev, committed_bar_rev
                        ),
                    )
                _record_raw_sink(final_result, bar_rev_val=committed_bar_rev)
                return final_result

            _record_raw_sink(final_result, bar_rev_val=cur_bar_rev)
            return final_result

        raw_partial_disk_df, partial_bar_rev = (
            self._get_daily_bars_partial_raw_with_bar_rev(
                symbol_6, req_sd, req_ed, adjust
            )
        )
        partial_disk_df = self._finalize_daily_bars_df(
            raw_partial_disk_df,
            req_sd,
            req_ed,
            expected_trade_dates=expected_trade_dates,
            proven_prev_map=proven_prev_map,
        )
        actual_cached_dates = self._extract_df_dates(partial_disk_df)

        if (
            not partial_disk_df.empty
            and expected_trade_dates is not None
            and set(expected_trade_dates).issubset(actual_cached_dates)
        ):
            return publish(
                ProviderResult(
                    status=ProviderStatus.OK,
                    data=partial_disk_df,
                    query_info={
                        **query,
                        "source": "disk_cache",
                        "coverage_status": "verified_complete",
                        "coverage_complete": True,
                    },
                ),
                is_cache_hit=True,
                raw_data=raw_partial_disk_df,
                birth_bar_rev=partial_bar_rev,
            )

        if not partial_disk_df.empty:
            cached_range = disk_cache.get_daily_bars_cached_range(symbol_6, adjust)
            fetched_frames: list[pd.DataFrame] = []
            raw_fetched_frames: list[pd.DataFrame] = []

            missing_ranges: list[tuple[str, str]] = []
            if expected_trade_dates is not None:
                missing_ranges = self._build_missing_trade_ranges(
                    expected_trade_dates, actual_cached_dates
                )
            else:
                if cached_range is not None:
                    cached_min, cached_max = cached_range
                    try:
                        req_sd_date = date.fromisoformat(req_sd)
                        req_ed_date = date.fromisoformat(req_ed)
                        cached_min_date = date.fromisoformat(cached_min)
                        cached_max_date = date.fromisoformat(cached_max)
                    except Exception:
                        req_sd_date = None
                        req_ed_date = None
                        cached_min_date = None
                        cached_max_date = None

                    if (
                        req_sd_date is not None
                        and req_ed_date is not None
                        and cached_min_date is not None
                        and cached_max_date is not None
                    ):
                        if req_sd_date < cached_min_date:
                            left_ed_date = min(
                                req_ed_date, cached_min_date - timedelta(days=1)
                            )
                            if req_sd_date <= left_ed_date:
                                missing_ranges.append(
                                    (req_sd_date.isoformat(), left_ed_date.isoformat())
                                )
                        if req_ed_date > cached_max_date:
                            right_sd_date = max(
                                req_sd_date, cached_max_date + timedelta(days=1)
                            )
                            if right_sd_date <= req_ed_date:
                                missing_ranges.append(
                                    (right_sd_date.isoformat(), req_ed_date.isoformat())
                                )
                if proven_open_dates:
                    interior_ranges = self._build_missing_trade_ranges(
                        sorted(proven_open_dates), actual_cached_dates
                    )
                    for ir_lo, ir_hi in interior_ranges:
                        if not any(
                            lo <= ir_lo and ir_hi <= hi for lo, hi in missing_ranges
                        ):
                            missing_ranges.append((ir_lo, ir_hi))
                    missing_ranges.sort()

            if not missing_ranges:
                disk_res = self._attach_coverage_metadata(
                    ProviderResult(
                        status=ProviderStatus.OK,
                        data=partial_disk_df,
                        query_info={**query, "source": "disk_cache"},
                    ),
                    actual_cached_dates,
                    expected_trade_dates,
                    calendar_unverified_reason,
                    "缓存中仍存在缺失交易日数据",
                )
                return publish(
                    disk_res,
                    is_cache_hit=True,
                    raw_data=raw_partial_disk_df,
                    birth_bar_rev=partial_bar_rev,
                )

            adjusted = adjust in ("hfq", "qfq")
            sina_gaps: list[tuple[str, str]] = []
            fetched_sources: set[str] = set()
            fetched_degrade_reasons: list[str] = []
            raw_upstream_errors: list[ProviderResult] = []
            failed_gm_ranges: set[tuple[str, str]] = set()
            for range_start, range_end in missing_ranges:
                if adjusted:
                    fetch_result = self._fetch_daily_bars_sina(
                        symbol_6,
                        range_start.replace("-", ""),
                        range_end.replace("-", ""),
                        adjust,
                        query,
                    )
                    if not fetch_result.available:
                        sina_gaps.append((range_start, range_end))
                        continue
                else:
                    sub_expected = (
                        [
                            d
                            for d in expected_trade_dates
                            if range_start <= d <= range_end
                        ]
                        if expected_trade_dates is not None
                        else None
                    )
                    fetch_result = self._fetch_daily_bars_with_fallbacks(
                        symbol_6,
                        range_start,
                        range_end,
                        adjust,
                        query,
                        expected_trade_dates=sub_expected,
                        calendar_unverified_reason=calendar_unverified_reason,
                        proven_prev_map=proven_prev_map,
                    )
                    if not fetch_result.available:
                        if fetch_result.status == ProviderStatus.ERROR:
                            raw_upstream_errors.append(fetch_result)
                            failed_gm_ranges.add((range_start, range_end))
                        sina_gaps.append((range_start, range_end))
                        continue
                raw_fetched_df = self._finalize_daily_bars_df(
                    fetch_result.data, req_sd, req_ed
                )
                if not raw_fetched_df.empty:
                    raw_fetched_frames.append(raw_fetched_df)
                fetched_df = self._finalize_daily_bars_df(
                    raw_fetched_df,
                    req_sd,
                    req_ed,
                    expected_trade_dates=expected_trade_dates,
                    proven_prev_map=proven_prev_map,
                )
                if not fetched_df.empty:
                    fetched_frames.append(fetched_df)
                    src = (fetch_result.query_info or {}).get("source")
                    if src:
                        fetched_sources.add(str(src))
                    if (
                        fetch_result.status == ProviderStatus.DEGRADED
                        and fetch_result.degrade_reason
                    ):
                        fetched_degrade_reasons.append(fetch_result.degrade_reason)

            if _refresh_effective_calendar():
                if expected_trade_dates == []:
                    return _holiday_result()
                partial_disk_df = self._finalize_daily_bars_df(
                    raw_partial_disk_df,
                    req_sd,
                    req_ed,
                    expected_trade_dates=expected_trade_dates,
                    proven_prev_map=proven_prev_map,
                )
                actual_cached_dates = self._extract_df_dates(partial_disk_df)
                fetched_frames = [
                    clean_f
                    for frame in raw_fetched_frames
                    if not (
                        clean_f := self._finalize_daily_bars_df(
                            frame,
                            req_sd,
                            req_ed,
                            expected_trade_dates=expected_trade_dates,
                            proven_prev_map=proven_prev_map,
                        )
                    ).empty
                ]

            canonical_dates = actual_cached_dates | {
                day
                for frame in fetched_frames
                for day in self._extract_df_dates(frame)
            }
            if expected_trade_dates is not None:
                # 新浪也可能只返回缺口的一部分；HTTP 成功不等于该区间完整。
                sina_gaps = self._build_missing_trade_ranges(
                    expected_trade_dates, canonical_dates
                )
            closing_prefix_after_sina = can_finish_with_closing_quote(
                sina_gaps, [partial_disk_df, *fetched_frames]
            )
            if sina_gaps and not closing_prefix_after_sina:
                # 只拉一次整段备源，不用其单根补洞，也不因停牌丢弃已有历史。
                fallback_seed = (
                    raw_upstream_errors[-1]
                    if raw_upstream_errors
                    else ProviderResult(
                        status=ProviderStatus.MISSING_DATA, query_info=query
                    )
                )
                inc_whole_raw_sink: dict[str, pd.DataFrame] = {}
                whole = self._fetch_daily_bars_after_sina(
                    symbol_6,
                    req_sd,
                    req_ed,
                    adjust,
                    query,
                    fallback_seed,
                    allow_price_fallback=True,
                    canonical_dates=canonical_dates,
                    expected_trade_dates=expected_trade_dates,
                    missing_ranges=sina_gaps,
                    calendar_unverified_reason=calendar_unverified_reason,
                    skip_gm=(not adjusted and (req_sd, req_ed) in failed_gm_ranges),
                    proven_prev_map=proven_prev_map,
                    refresh_calendar_facts=_get_current_facts,
                    raw_sink=inc_whole_raw_sink,
                )
                if expected_trade_dates == []:
                    return _holiday_result()
                if (
                    whole.available
                    and isinstance(whole.data, pd.DataFrame)
                    and not whole.data.empty
                ):
                    return publish(
                        whole,
                        update_disk=not adjusted,
                        raw_data=inc_whole_raw_sink.get("data"),
                    )
                if not adjusted and raw_upstream_errors:
                    # 未复权增量上游报错且整段备源无法补齐缺口：不得返回陈旧部分缓存。
                    return (
                        whole
                        if whole.status == ProviderStatus.ERROR
                        else raw_upstream_errors[-1]
                    )

            all_frames = [partial_disk_df, *fetched_frames]
            all_raw_frames = [raw_partial_disk_df, *raw_fetched_frames]
            if all_frames:
                raw_newly_fetched_df = (
                    self._finalize_daily_bars_df(
                        pd.concat(raw_fetched_frames, ignore_index=True),
                        req_sd,
                        req_ed,
                    )
                    if raw_fetched_frames
                    else pd.DataFrame()
                )
                newly_fetched_df = self._finalize_daily_bars_df(
                    raw_newly_fetched_df,
                    req_sd,
                    req_ed,
                    expected_trade_dates=expected_trade_dates,
                    proven_prev_map=proven_prev_map,
                )
                raw_merged_df = self._finalize_daily_bars_df(
                    pd.concat(all_raw_frames, ignore_index=True),
                    req_sd,
                    req_ed,
                )
                merged_df = self._finalize_daily_bars_df(
                    raw_merged_df,
                    req_sd,
                    req_ed,
                    expected_trade_dates=expected_trade_dates,
                    proven_prev_map=proven_prev_map,
                )
                if not merged_df.empty:
                    final_dates = self._extract_df_dates(merged_df)
                    source_name = (
                        "disk_cache+gm_incremental"
                        if (not adjusted and fetched_sources == {"gm_provider"})
                        else "disk_cache+akshare_incremental"
                    )
                    reasons = list(dict.fromkeys(fetched_degrade_reasons))
                    if sina_gaps and expected_trade_dates is None:
                        reasons.append("增量拉取后仍存在缺失交易日数据")
                    status = (
                        ProviderStatus.DEGRADED if reasons else ProviderStatus.OK
                    )
                    info = {**query, "source": source_name}
                    result = ProviderResult(
                        status=status,
                        data=merged_df,
                        query_info=info,
                        degrade_reason="；".join(reasons) if reasons else None,
                    )
                    result = self._attach_coverage_metadata(
                        result,
                        final_dates,
                        expected_trade_dates,
                        calendar_unverified_reason,
                        "增量拉取后仍存在缺失交易日数据",
                    )
                    if not newly_fetched_df.empty:
                        return publish(
                            result,
                            update_disk=True,
                            disk_write_df=newly_fetched_df,
                            persist_write_df=newly_fetched_df,
                            raw_data=raw_merged_df,
                            raw_disk_write_df=raw_newly_fetched_df,
                            raw_persist_write_df=raw_newly_fetched_df,
                            birth_bar_rev=partial_bar_rev,
                            coverage_missing_reason="增量拉取后仍存在缺失交易日数据",
                        )
                    return publish(
                        result,
                        update_disk=False,
                        is_cache_hit=True,
                        raw_data=raw_merged_df,
                        birth_bar_rev=partial_bar_rev,
                        coverage_missing_reason="增量拉取后仍存在缺失交易日数据",
                    )

        sina_result = self._fetch_daily_bars_sina(
            symbol_6,
            req_sd.replace("-", ""),
            req_ed.replace("-", ""),
            adjust,
            query,
        )
        if _refresh_effective_calendar() and expected_trade_dates == []:
            return _holiday_result()
        sina_raw_saved: pd.DataFrame | None = None
        if sina_result.available and isinstance(sina_result.data, pd.DataFrame):
            sina_raw = self._finalize_daily_bars_df(sina_result.data, req_sd, req_ed)
            if not sina_raw.empty:
                sina_raw_saved = sina_raw
            sina_df = self._finalize_daily_bars_df(
                sina_raw,
                req_sd,
                req_ed,
                expected_trade_dates=expected_trade_dates,
                proven_prev_map=proven_prev_map,
            )
            if not sina_df.empty:
                sina_dates = self._extract_df_dates(sina_df)
                cold_gaps = (
                    self._build_missing_trade_ranges(expected_trade_dates, sina_dates)
                    if expected_trade_dates is not None
                    else []
                )
                closing_prefix_after_sina = can_finish_with_closing_quote(
                    cold_gaps, [sina_df]
                )
                if cold_gaps and not closing_prefix_after_sina:
                    cold_whole_raw_sink: dict[str, pd.DataFrame] = {}
                    whole = self._fetch_daily_bars_after_sina(
                        symbol_6,
                        req_sd,
                        req_ed,
                        adjust,
                        query,
                        ProviderResult(
                            status=ProviderStatus.MISSING_DATA, query_info=query
                        ),
                        allow_price_fallback=True,
                        canonical_dates=sina_dates,
                        expected_trade_dates=expected_trade_dates,
                        missing_ranges=cold_gaps,
                        calendar_unverified_reason=calendar_unverified_reason,
                        proven_prev_map=proven_prev_map,
                        refresh_calendar_facts=_get_current_facts,
                        raw_sink=cold_whole_raw_sink,
                    )
                    if expected_trade_dates == []:
                        return _holiday_result()
                    if (
                        whole.available
                        and isinstance(whole.data, pd.DataFrame)
                        and not whole.data.empty
                    ):
                        return publish(
                            whole,
                            update_disk=True,
                            raw_data=cold_whole_raw_sink.get("data"),
                        )
                    sina_degraded = ProviderResult(
                        status=ProviderStatus.OK,
                        data=sina_df,
                        query_info=dict(
                            sina_result.query_info or {**query, "source": "sina"}
                        ),
                        degrade_reason=sina_result.degrade_reason,
                    )
                    sina_degraded = self._attach_coverage_metadata(
                        sina_degraded,
                        sina_dates,
                        expected_trade_dates,
                        calendar_unverified_reason,
                        "拉取后仍存在缺失交易日数据",
                    )
                    return publish(sina_degraded, update_disk=True, raw_data=sina_raw)
                sina_final = ProviderResult(
                    status=sina_result.status,
                    data=sina_df,
                    query_info=dict(
                        sina_result.query_info or {**query, "source": "sina"}
                    ),
                    degrade_reason=sina_result.degrade_reason,
                )
                sina_final = self._attach_coverage_metadata(
                    sina_final,
                    sina_dates,
                    expected_trade_dates,
                    calendar_unverified_reason,
                    "拉取后仍存在缺失交易日数据",
                )
                return publish(sina_final, update_disk=True, raw_data=sina_raw)

        fallback_raw_sink: dict[str, pd.DataFrame] = {}
        result = self._fetch_daily_bars_after_sina(
            symbol_6,
            req_sd,
            req_ed,
            adjust,
            query,
            sina_result,
            allow_price_fallback=True,
            expected_trade_dates=expected_trade_dates,
            calendar_unverified_reason=calendar_unverified_reason,
            proven_prev_map=proven_prev_map,
            refresh_calendar_facts=_get_current_facts,
            raw_sink=fallback_raw_sink,
        )
        if _refresh_effective_calendar() and expected_trade_dates == []:
            return _holiday_result()
        if expected_trade_dates == []:
            return _holiday_result()
        raw_fb = fallback_raw_sink.get("data")
        if result.available and isinstance(result.data, pd.DataFrame) and (
            not result.data.empty
            or (isinstance(raw_fb, pd.DataFrame) and not raw_fb.empty)
        ):
            return publish(result, update_disk=True, raw_data=raw_fb)
        if _raw_out_sink is not None:
            if sina_raw_saved is not None and not sina_raw_saved.empty:
                _raw_out_sink["raw_df"] = sina_raw_saved
                _raw_out_sink["base_result"] = sina_result
                _raw_out_sink["shareable"] = self._shareable_daily_prices(
                    sina_result, adjust
                )
                _raw_out_sink["update_disk"] = True
                _raw_out_sink["written_disk_dates"] = set()
                _raw_out_sink["cal_rev"] = store_cal_rev
                _raw_out_sink["bar_rev"] = cur_bar_rev
                _raw_out_sink["had_unfiltered_raw"] = True
            elif isinstance(raw_fb, pd.DataFrame) and not raw_fb.empty:
                _raw_out_sink["raw_df"] = raw_fb
                _raw_out_sink["base_result"] = result
                _raw_out_sink["shareable"] = self._shareable_daily_prices(
                    result, adjust
                )
                _raw_out_sink["update_disk"] = True
                _raw_out_sink["written_disk_dates"] = set()
                _raw_out_sink["cal_rev"] = store_cal_rev
                _raw_out_sink["bar_rev"] = cur_bar_rev
                _raw_out_sink["had_unfiltered_raw"] = True
            else:
                _raw_out_sink["truly_empty_source"] = True
                _raw_out_sink["cal_rev"] = store_cal_rev
        return result

    # ------------------------------------------------------------------
    # 分钟线
    # ------------------------------------------------------------------

    def get_minute_bars(
        self,
        symbol: str,
        trade_date: str,
        freq: str = "1min",
    ) -> ProviderResult:
        """获取分钟线数据。

        akshare 分钟线接口仅返回最近交易日数据，不支持历史分钟线查询。
        当 trade_date 为今天时尝试调用；否则返回 MISSING_DATA 并附加说明。
        """
        symbol_6 = self._to_symbol_6(symbol)
        query = {
            "provider": self.provider_name,
            "symbol": symbol,
            "symbol_6": symbol_6,
            "trade_date": trade_date,
            "freq": freq,
        }

        # 判断请求日期是否为今天
        today_str = datetime.now(_CST).date().isoformat()
        # 统一 trade_date 格式为 YYYY-MM-DD（兼容 YYYYMMDD）
        td = trade_date.replace("-", "")
        today_td = today_str.replace("-", "")
        if td != today_td:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason=(
                    "akshare 分钟线接口仅支持最近交易日数据，"
                    f"请求日期 {trade_date} 非今日，无法查询历史分钟线"
                ),
            )

        # 将 freq 映射到 akshare period 参数（"1min" → "1"）
        freq_map = {
            "1min": "1",
            "5min": "5",
            "15min": "15",
            "30min": "30",
            "60min": "60",
        }
        period = freq_map.get(freq, "1")

        try:
            df = self._call_with_retry(
                ak.stock_zh_a_hist_min_em,
                symbol=symbol_6,
                period=period,
                adjust="",
            )
            if df is None or df.empty:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="akshare 分钟线返回空数据",
                )
            # 重命名列
            col_map = {
                "时间": "time",
                "开盘": "open",
                "收盘": "close",
                "最高": "high",
                "最低": "low",
                "成交量": "volume",
                "成交额": "amount",
            }
            df = df.rename(columns=col_map)
            # 过滤指定交易日数据（time 列格式 "2024-01-02 09:31:00"）
            if "time" in df.columns:
                date_prefix = trade_date[:10]  # 取 YYYY-MM-DD 前缀
                df = df[df["time"].astype(str).str.startswith(date_prefix)]
            if df.empty:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason=f"过滤后 {trade_date} 当天无分钟线数据",
                )
            return ProviderResult(
                status=ProviderStatus.OK,
                data=df,
                query_info=query,
            )
        except Exception as e:
            return ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_minute_bars(stock_zh_a_hist_min_em)",
                    query,
                    e,
                ),
                query_info=query,
            )

    # ------------------------------------------------------------------
    # 交易日历
    # ------------------------------------------------------------------

    @staticmethod
    def _merge_contiguous_calendar_dates(
        existing: list[str], incoming: list[str]
    ) -> tuple[list[str] | None, bool]:
        """合并同源交易日历：仅当两段重叠或无缝相邻（间隔 ≤1 自然日）时合并，
        在重叠区保留新源有效更正、区外保留既有历史；若两段不相连存在未知中间缺口，
        返回 (None, False)，绝不强拼而把未知中间误判成完整或休市。
        """
        if not existing:
            return list(incoming), True
        if not incoming:
            return list(existing), True
        try:
            old_lo = date.fromisoformat(existing[0])
            old_hi = date.fromisoformat(existing[-1])
            new_lo = date.fromisoformat(incoming[0])
            new_hi = date.fromisoformat(incoming[-1])
        except ValueError:
            return None, False
        if (new_lo - old_hi).days > 1 or (old_lo - new_hi).days > 1:
            return None, False
        new_min_str = incoming[0]
        new_max_str = incoming[-1]
        merged = sorted(
            {d for d in existing if d < new_min_str or d > new_max_str} | set(incoming)
        )
        return merged, True

    def get_trade_calendar(
        self,
        start_date: str,
        end_date: str,
        exchange: str = "SSE",
    ) -> ProviderResult:
        """获取 A 股交易日历列表（list[str]，格式 YYYY-MM-DD）。

        查询顺序：内存缓存 → GM → Redis 静态缓存（覆盖不足时有限刷新 AkShare Sina）。
        """

        def _norm(d: str) -> str:
            d = str(d).strip()
            if len(d) == 8 and "-" not in d:
                return f"{d[:4]}-{d[4:6]}-{d[6:]}"
            return d[:10]

        req_sd = _norm(start_date)
        req_ed = _norm(end_date)
        query = {
            "provider": self.provider_name,
            "start_date": start_date,
            "end_date": end_date,
            "exchange": exchange,
        }
        cache_key = ("trade_calendar", req_sd, req_ed, exchange)
        cur_rev = self._get_calendar_revision(exchange)
        cached = self._get_rev_tagged_cache(cache_key, cur_rev)
        if cached is not None:
            _CALENDAR_STATE_LOCAL.last_cal_rev = cur_rev
            return cached

        def _normalize_sorted_dates(raw_dates: list[Any]) -> list[str]:
            if not raw_dates:
                return []
            prev = ""
            already_clean = True
            for item in raw_dates:
                if (
                    not isinstance(item, str)
                    or len(item) != 10
                    or item[4] != "-"
                    or item[7] != "-"
                    or item <= prev
                ):
                    already_clean = False
                    break
                prev = item
            if already_clean:
                return list(raw_dates)
            return sorted({_norm(d) for d in raw_dates if d})

        def _calendar_result(
            data: list[str],
            source: str,
            *,
            full_dates: list[str] | None = None,
            coverage_complete: bool | None = None,
            pre_normalized: bool = False,
        ) -> ProviderResult:
            raw_seq = full_dates if full_dates is not None else data
            normalized = (
                raw_seq if pre_normalized else _normalize_sorted_dates(raw_seq)
            )
            if normalized:
                lo_i = bisect_left(normalized, req_sd)
                hi_i = bisect_right(normalized, req_ed)
                filtered = normalized[lo_i:hi_i]
            else:
                filtered = []
            actual_min = normalized[0] if normalized else None
            actual_max = normalized[-1] if normalized else None
            if coverage_complete is None:
                coverage_complete = bool(
                    normalized and actual_min <= req_sd and actual_max >= req_ed
                )
            return ProviderResult(
                status=ProviderStatus.OK
                if coverage_complete
                else ProviderStatus.DEGRADED,
                data=filtered,
                query_info={
                    **query,
                    "source": source,
                    "actual_min_date": actual_min,
                    "actual_max_date": actual_max,
                    "coverage_complete": coverage_complete,
                },
                degrade_reason=None if coverage_complete else "交易日历实际覆盖不足",
            )

        with self._get_calendar_lock():
            cur_rev = self._get_calendar_revision(exchange)
            cached = self._get_rev_tagged_cache(cache_key, cur_rev)
            if cached is not None:
                _CALENDAR_STATE_LOCAL.last_cal_rev = cur_rev
                return cached

            # GM 只返回交易日；前后增加缓冲，避免请求起止日落在周末/节假日时
            # 用首尾交易日直接比较造成误判。缓冲区内同时出现请求区间两侧的交易日，
            # 才把 GM 响应标为可证明覆盖；部分覆盖结果保留作局部降级兜底，不写静态键。
            gm_status = "not_attempted"
            gm_error = ""
            gm_query = None
            gm_attempts: list[dict[str, object]] = []
            best_gm_dates: list[str] = []
            best_gm_committed_tok: str | None = None
            for buffer_days in (7, 14, 31):
                try:
                    gm = _get_gm_provider()
                    sd = date.fromisoformat(req_sd)
                    ed = date.fromisoformat(req_ed)
                    gm_start = (sd - timedelta(days=buffer_days)).isoformat()
                    gm_end = (ed + timedelta(days=buffer_days)).isoformat()
                    gm_query = {
                        "start_date": gm_start,
                        "end_date": gm_end,
                        "buffer_days": buffer_days,
                    }
                    obs_seq = self._allocate_shared_gm_obs_seq(exchange)
                    gm_result = gm.get_trade_calendar(gm_start, gm_end, exchange)
                    gm_status = str(gm_result.status)
                    if gm_result.available and gm_result.data:
                        gm_dates = sorted({_norm(d) for d in gm_result.data if d})
                        gm_coverage = bool(
                            gm_dates
                            and any(d <= req_sd for d in gm_dates)
                            and any(d >= req_ed for d in gm_dates)
                        )
                        result = _calendar_result(
                            gm_dates,
                            "gm_provider",
                            full_dates=gm_dates,
                            coverage_complete=gm_coverage,
                        )
                        gm_attempts.append(
                            {
                                "status": gm_status,
                                "error": "" if gm_coverage else "GM 日历覆盖不足",
                                "query": gm_query,
                                "coverage_complete": gm_coverage,
                            }
                        )
                        _, _, stale_gm_rejected, committed_gm_tok = (
                            self._publish_shared_gm_adjacent_pairs(
                                gm_dates,
                                exchange=exchange,
                                obs_seq=obs_seq,
                            )
                        )
                        if gm_coverage:
                            gm_error = ""
                            if stale_gm_rejected:
                                # 旧主源回包（含单日与整段）已被更晚同源确认覆盖：严禁登记旧日期正证/邻接，
                                # 严禁将旧回包标为完整并缓存，改用同一原子观察的最新已证范围或如实降级返回。
                                (
                                    latest_prev_map,
                                    _,
                                    latest_date_set,
                                    latest_gm_tok,
                                ) = self._get_shared_gm_adjacent_state_with_token(
                                    exchange
                                )
                                self._prune_local_gm_positive_dates_against_gaps(
                                    latest_prev_map, exchange=exchange
                                )
                                latest_rev = self._compose_calendar_rev(
                                    exchange,
                                    self._get_static_cal_token(exchange),
                                    gm_prev_token=latest_gm_tok,
                                    resolve_gm_prev=False,
                                )
                                latest_chain = (
                                    self._resolve_exact_shared_gm_range_from_state(
                                        req_sd,
                                        req_ed,
                                        latest_prev_map,
                                        latest_date_set,
                                        allow_chain=True,
                                    )
                                )
                                if latest_chain is not None:
                                    superseded = _calendar_result(
                                        latest_chain,
                                        "gm_provider",
                                        full_dates=latest_chain,
                                        coverage_complete=True,
                                        pre_normalized=True,
                                    )
                                    superseded.query_info.update(
                                        {
                                            "gm_status": gm_status,
                                            "gm_error": "",
                                            "gm_query": gm_query,
                                            "gm_attempts": gm_attempts,
                                            "fallback_from": None,
                                            "shared_gm_adjacent_proof": True,
                                            "stale_gm_reply_superseded": True,
                                        }
                                    )
                                    if len(latest_chain) >= 2:
                                        self._record_verified_adjacent_trade_pairs(
                                            latest_chain,
                                            latest_rev,
                                            exchange=exchange,
                                            primary=True,
                                        )
                                    self._set_rev_tagged_cache(
                                        cache_key,
                                        ttl_seconds=self._UNVERIFIED_CALENDAR_MEM_TTL_SECONDS,
                                        result=superseded,
                                        cal_rev=latest_rev,
                                    )
                                    _CALENDAR_STATE_LOCAL.last_cal_rev = latest_rev
                                    return superseded
                                degraded_stale = _calendar_result(
                                    gm_dates,
                                    "gm_provider",
                                    full_dates=gm_dates,
                                    coverage_complete=False,
                                    pre_normalized=True,
                                )
                                degraded_stale.query_info.update(
                                    {
                                        "gm_status": gm_status,
                                        "gm_error": "主源旧日历回包已被更新已证修订覆盖",
                                        "gm_query": gm_query,
                                        "gm_attempts": gm_attempts,
                                        "fallback_from": None,
                                        "stale_gm_reply_superseded": True,
                                    }
                                )
                                degraded_stale.degrade_reason = (
                                    "主源旧日历回包已被更新已证修订覆盖"
                                )
                                _CALENDAR_STATE_LOCAL.last_cal_rev = latest_rev
                                return degraded_stale

                            if len(gm_dates) >= 2:
                                # 新鲜有效的同源 GM 完整修订：同步清除本进程旧 _cal_gm_pos 中
                                # 在本次完整覆盖区间内被移除的旧日期，防止旧进程记忆反证新修订。
                                gm_pos_map = self._get_gm_positive_dates_map()
                                lock_pos, _, _, _, _ = self._get_calendar_state_store()
                                gm_set_cur = set(gm_dates)
                                with lock_pos:
                                    pos_set = gm_pos_map.get(exchange)
                                    if pos_set:
                                        removed_local = {
                                            d
                                            for d in pos_set
                                            if gm_dates[0] <= d <= gm_dates[-1]
                                            and d not in gm_set_cur
                                        }
                                        if removed_local:
                                            pos_set.difference_update(removed_local)
                            self._record_gm_positive_trade_dates(
                                gm_dates, exchange=exchange
                            )
                            cur_rev = (
                                self._compose_calendar_rev(
                                    exchange,
                                    self._get_static_cal_token(exchange),
                                    gm_prev_token=committed_gm_tok,
                                    resolve_gm_prev=False,
                                )
                                if committed_gm_tok is not None
                                else self._get_calendar_revision(exchange)
                            )
                            result.query_info.update(
                                {
                                    "gm_status": gm_status,
                                    "gm_error": gm_error,
                                    "gm_query": gm_query,
                                    "gm_attempts": gm_attempts,
                                    "fallback_from": None,
                                }
                            )
                            self._record_verified_adjacent_trade_pairs(
                                gm_dates, cur_rev, exchange=exchange, primary=True
                            )
                            self._set_rev_tagged_cache(
                                cache_key,
                                ttl_seconds=24 * 60 * 60,
                                result=result,
                                cal_rev=cur_rev,
                            )
                        else:
                            if stale_gm_rejected:
                                # 宽窗局部残段已被更晚同源修订驳回：禁止写入本地正证或留存降级候选，
                                # 立即退出重试循环转用最新共享已证状态。
                                best_gm_dates = []
                                best_gm_committed_tok = None
                                gm_error = "主源旧日历回包已被更新已证修订覆盖"
                                break
                            if len(gm_dates) >= 2:
                                gm_pos_map = self._get_gm_positive_dates_map()
                                lock_pos, _, _, _, _ = self._get_calendar_state_store()
                                gm_set_cur = set(gm_dates)
                                with lock_pos:
                                    pos_set = gm_pos_map.get(exchange)
                                    if pos_set:
                                        removed_local = {
                                            d
                                            for d in pos_set
                                            if gm_dates[0] <= d <= gm_dates[-1]
                                            and d not in gm_set_cur
                                        }
                                        if removed_local:
                                            pos_set.difference_update(removed_local)
                            if self._record_gm_positive_trade_dates(
                                gm_dates, exchange=exchange
                            ):
                                cur_rev = self._get_calendar_revision(exchange)
                            if len(gm_dates) > len(best_gm_dates) or (
                                len(gm_dates) == len(best_gm_dates)
                                and committed_gm_tok is not None
                            ):
                                best_gm_dates = gm_dates
                                best_gm_committed_tok = committed_gm_tok
                            gm_error = "GM 日历覆盖不足"
                        logger.info(
                            "get_trade_calendar GM 命中 | count=%d coverage_complete=%s",
                            len(gm_dates),
                            gm_coverage,
                        )
                        if gm_coverage:
                            _CALENDAR_STATE_LOCAL.last_cal_rev = cur_rev
                            return result
                        gm_error = "GM 日历覆盖不足"
                    else:
                        gm_error = (
                            gm_result.error_message
                            or gm_result.degrade_reason
                            or "GM 日历无可用数据"
                        )
                        gm_attempts.append(
                            {
                                "status": gm_status,
                                "error": gm_error,
                                "query": gm_query,
                                "coverage_complete": False,
                            }
                        )
                        if gm_result.status == ProviderStatus.ERROR:
                            break
                except Exception as exc:
                    gm_status = "exception"
                    gm_error = str(exc)
                    gm_attempts.append(
                        {
                            "status": gm_status,
                            "error": gm_error,
                            "query": gm_query,
                            "coverage_complete": False,
                        }
                    )
                    break

            gm_meta = {
                "gm_status": gm_status,
                "gm_error": gm_error,
                "gm_query": gm_query,
                "gm_attempts": gm_attempts,
                "fallback_from": "gm_provider"
                if gm_status != "not_attempted"
                else None,
            }
            shared_prev_map, _, shared_date_set, shared_gm_tok = (
                self._get_shared_gm_adjacent_state_with_token(exchange)
            )
            self._prune_local_gm_positive_dates_against_gaps(
                shared_prev_map, exchange=exchange
            )
            if best_gm_dates and any(
                ep < d < et
                for d in best_gm_dates
                for et, ep in shared_prev_map.items()
            ):
                best_gm_dates = []
                best_gm_committed_tok = None
            shared_chain_rev = self._compose_calendar_rev(
                exchange,
                self._get_static_cal_token(exchange),
                gm_prev_token=shared_gm_tok,
                resolve_gm_prev=False,
            )
            shared_gm_exact = self._resolve_exact_shared_gm_range_from_state(
                req_sd,
                req_ed,
                shared_prev_map,
                shared_date_set,
                allow_chain=False,
            )
            if shared_gm_exact is not None:
                shared_res = _calendar_result(
                    shared_gm_exact,
                    "gm_provider",
                    full_dates=shared_gm_exact,
                    coverage_complete=True,
                    pre_normalized=True,
                )
                shared_res.query_info.update(gm_meta)
                shared_res.query_info["shared_gm_adjacent_proof"] = True
                self._set_rev_tagged_cache(
                    cache_key,
                    ttl_seconds=self._UNVERIFIED_CALENDAR_MEM_TTL_SECONDS,
                    result=shared_res,
                    cal_rev=shared_chain_rev,
                )
                _CALENDAR_STATE_LOCAL.last_cal_rev = shared_chain_rev
                return shared_res
            shared_gm_chain = self._resolve_exact_shared_gm_range_from_state(
                req_sd,
                req_ed,
                shared_prev_map,
                shared_date_set,
                allow_chain=True,
            )
            best_gm_contradicts_shared_chain = False
            if shared_gm_chain is not None and best_gm_dates:
                chain_set = set(shared_gm_chain)
                best_gm_set = set(best_gm_dates)
                contradicts_chain = any(
                    req_sd <= d <= req_ed and d not in chain_set
                    for d in best_gm_dates
                ) or (
                    len(best_gm_dates) >= 2
                    and any(
                        best_gm_dates[0] <= d <= best_gm_dates[-1]
                        and d not in best_gm_set
                        for d in shared_gm_chain
                    )
                )
                if contradicts_chain:
                    if (
                        best_gm_committed_tok is not None
                        and shared_gm_tok is not None
                        and best_gm_committed_tok != shared_gm_tok
                    ):
                        best_gm_dates = []
                        best_gm_committed_tok = None
                    else:
                        best_gm_contradicts_shared_chain = True
            usable_shared_gm_chain: ProviderResult | None = None
            if shared_gm_chain is not None and not best_gm_contradicts_shared_chain:
                usable_shared_gm_chain = _calendar_result(
                    shared_gm_chain,
                    "gm_provider",
                    full_dates=shared_gm_chain,
                    coverage_complete=True,
                    pre_normalized=True,
                )
                usable_shared_gm_chain.query_info.update(gm_meta)
                usable_shared_gm_chain.query_info["shared_gm_adjacent_proof"] = True
                if len(shared_gm_chain) >= 2:
                    self._record_verified_adjacent_trade_pairs(
                        shared_gm_chain,
                        shared_chain_rev,
                        exchange=exchange,
                        primary=True,
                    )
            known_gm_positive = self._get_gm_positive_trade_dates(exchange) | set(
                best_gm_dates
            )
            all_gm_positive = (
                known_gm_positive | set(shared_date_set)
                if shared_date_set
                else known_gm_positive
            )
            best_gm_result: ProviderResult | None = None
            if best_gm_dates:
                best_gm_result = _calendar_result(
                    best_gm_dates,
                    "gm_provider",
                    full_dates=best_gm_dates,
                    coverage_complete=False,
                )
                best_gm_result.query_info.update(gm_meta)
            known_gm_in_range = (
                sorted(d for d in known_gm_positive if req_sd <= d <= req_ed)
                if known_gm_positive
                else []
            )
            known_gm_fallback: ProviderResult | None = None
            if best_gm_result is not None:
                known_gm_fallback = best_gm_result
            elif known_gm_in_range:
                known_gm_fallback = _calendar_result(
                    known_gm_in_range,
                    "gm_provider",
                    full_dates=sorted(known_gm_positive),
                    coverage_complete=False,
                )
                known_gm_fallback.query_info.update(gm_meta)

            # 尝试磁盘缓存（全量交易日历，TTL 7 天）：原子读取内容与对应版本凭据；
            # 若主源 GM 已返回正面交易日证据而静态缓存区间内缺该日，视为静态缓存被证伪，
            # 绝不得按“完整”压过主源正面证据，须继续尝试刷新或退回主源部分证明。
            disk_cache = self._get_disk_cache()
            disk_key = f"trade_calendar_{exchange}"
            disk_read_rev = shared_chain_rev
            if _disk_supports(disk_cache, "get_static_with_token"):
                all_dates_cached, disk_read_tok = disk_cache.get_static_with_token(
                    disk_key, ttl_seconds=7 * 24 * 60 * 60
                )
                if isinstance(disk_read_tok, str):
                    disk_read_rev = self._compose_calendar_rev(
                        exchange,
                        disk_read_tok,
                        gm_prev_token=shared_gm_tok,
                        resolve_gm_prev=False,
                    )
            else:
                all_dates_cached = disk_cache.get_static(
                    disk_key, ttl_seconds=7 * 24 * 60 * 60
                )
            disk_result: ProviderResult | None = None
            disk_dates_norm: list[str] = []
            disk_contradicted_by_gm = False
            if all_dates_cached is not None:
                disk_dates_norm = _normalize_sorted_dates(all_dates_cached)
                gm_missing_in_disk = self._find_gm_contradicted_missing_dates(
                    disk_dates_norm,
                    all_gm_positive,
                    window_start=req_sd,
                    window_end=req_ed,
                )
                gm_extra_in_disk = self._find_shared_gm_extra_dates_in_gaps(
                    disk_dates_norm,
                    shared_prev_map,
                    window_start=req_sd,
                    window_end=req_ed,
                )
                disk_contradicted_by_gm = bool(gm_missing_in_disk or gm_extra_in_disk)
                disk_result = _calendar_result(
                    disk_dates_norm,
                    "disk_cache",
                    full_dates=disk_dates_norm,
                    coverage_complete=False if disk_contradicted_by_gm else None,
                    pre_normalized=True,
                )
                disk_result.query_info.update(gm_meta)
                if disk_contradicted_by_gm:
                    if gm_missing_in_disk:
                        disk_result.query_info["gm_contradicted_missing_dates"] = (
                            gm_missing_in_disk
                        )
                    if gm_extra_in_disk:
                        disk_result.query_info["gm_contradicted_extra_dates"] = (
                            gm_extra_in_disk
                        )
                    disk_result.degrade_reason = (
                        "静态交易日历与主源已证实交易日矛盾"
                        if gm_extra_in_disk
                        else "静态交易日历缺失主源已证实交易日"
                    )
                if (
                    not disk_contradicted_by_gm
                    and disk_result.ok
                    and disk_result.query_info.get("coverage_complete")
                ):
                    self._record_verified_adjacent_trade_pairs(
                        self._slice_dates_with_neighbors(
                            disk_dates_norm, req_sd, req_ed
                        ),
                        disk_read_rev,
                        exchange=exchange,
                    )
                    self._set_rev_tagged_cache(
                        cache_key,
                        ttl_seconds=24 * 60 * 60,
                        result=disk_result,
                        cal_rev=disk_read_rev,
                    )
                    _CALENDAR_STATE_LOCAL.last_cal_rev = disk_read_rev
                    return disk_result

            def _select_partial_fallback(
                *, prefer_gm: bool = False
            ) -> ProviderResult | None:
                if usable_shared_gm_chain is not None:
                    return usable_shared_gm_chain
                if (disk_contradicted_by_gm or prefer_gm) and best_gm_result is not None:
                    return best_gm_result
                if (
                    disk_contradicted_by_gm or prefer_gm
                ) and known_gm_fallback is not None:
                    disk_data = (
                        (disk_result.data or []) if disk_result is not None else []
                    )
                    gm_data = known_gm_fallback.data or []
                    if (
                        disk_result is not None
                        and disk_data
                        and gm_data
                        and disk_data[-1] > gm_data[-1]
                    ):
                        return disk_result
                    return known_gm_fallback
                if disk_result is not None and best_gm_result is not None:
                    if len(best_gm_result.data or []) > len(disk_result.data or []):
                        return best_gm_result
                    return disk_result
                return disk_result if disk_result is not None else best_gm_result

            try:
                df = self._call_with_retry(ak.tool_trade_date_hist_sina)
                if df is not None and not df.empty:
                    col = df.columns[0]
                    dates = sorted(
                        {_norm(d) for d in df[col].astype(str).tolist() if d}
                    )
                else:
                    dates = []
            except Exception as e:
                partial_fb = _select_partial_fallback()
                if partial_fb is not None:
                    partial_fb.query_info["calendar_refresh_error"] = str(e)
                    fb_rev = (
                        shared_chain_rev
                        if partial_fb is usable_shared_gm_chain
                        else disk_read_rev
                    )
                    self._set_rev_tagged_cache(
                        cache_key,
                        ttl_seconds=self._UNVERIFIED_CALENDAR_MEM_TTL_SECONDS,
                        result=partial_fb,
                        cal_rev=fb_rev,
                    )
                    _CALENDAR_STATE_LOCAL.last_cal_rev = fb_rev
                    return partial_fb
                err_result = ProviderResult(
                    status=ProviderStatus.ERROR,
                    error_message=self._build_error_message(
                        "get_trade_calendar(tool_trade_date_hist_sina)",
                        query,
                        e,
                    ),
                    query_info={**query, **gm_meta},
                )
                self._set_rev_tagged_cache(
                    cache_key,
                    ttl_seconds=self._UNVERIFIED_CALENDAR_MEM_TTL_SECONDS,
                    result=err_result,
                    cal_rev=disk_read_rev,
                )
                _CALENDAR_STATE_LOCAL.last_cal_rev = disk_read_rev
                return err_result

            if not dates:
                partial_fb = _select_partial_fallback()
                if partial_fb is not None:
                    partial_fb.query_info["calendar_refresh_empty"] = True
                    fb_rev = (
                        shared_chain_rev
                        if partial_fb is usable_shared_gm_chain
                        else disk_read_rev
                    )
                    self._set_rev_tagged_cache(
                        cache_key,
                        ttl_seconds=self._UNVERIFIED_CALENDAR_MEM_TTL_SECONDS,
                        result=partial_fb,
                        cal_rev=fb_rev,
                    )
                    _CALENDAR_STATE_LOCAL.last_cal_rev = fb_rev
                    return partial_fb
                missing_result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info={**query, **gm_meta},
                    degrade_reason="akshare 交易日历返回空数据",
                )
                self._set_rev_tagged_cache(
                    cache_key,
                    ttl_seconds=self._UNVERIFIED_CALENDAR_MEM_TTL_SECONDS,
                    result=missing_result,
                    cal_rev=disk_read_rev,
                )
                _CALENDAR_STATE_LOCAL.last_cal_rev = disk_read_rev
                return missing_result

            gm_missing_in_sina_full = self._find_gm_contradicted_missing_dates(
                dates, all_gm_positive
            )
            gm_extra_in_sina_full = self._find_shared_gm_extra_dates_in_gaps(
                dates, shared_prev_map
            )
            gm_missing_in_sina_window = self._find_gm_contradicted_missing_dates(
                dates,
                all_gm_positive,
                window_start=req_sd,
                window_end=req_ed,
            )
            gm_extra_in_sina_window = self._find_shared_gm_extra_dates_in_gaps(
                dates,
                shared_prev_map,
                window_start=req_sd,
                window_end=req_ed,
            )
            if gm_missing_in_sina_window or gm_extra_in_sina_window:
                # 新刷新的次源日历在当前请求区间内与主源已证实交易日矛盾（缺日或含已证间隔内多余日）：
                # 严禁覆写静态缓存、严禁标为完整或登记被证伪邻接，回退至主源已证范围。
                partial_fb = _select_partial_fallback(prefer_gm=True)
                if partial_fb is not None:
                    if gm_missing_in_sina_window:
                        partial_fb.query_info["sina_contradicted_missing_dates"] = (
                            gm_missing_in_sina_window
                        )
                    if gm_extra_in_sina_window:
                        partial_fb.query_info["sina_contradicted_extra_dates"] = (
                            gm_extra_in_sina_window
                        )
                    fb_rev = (
                        shared_chain_rev
                        if partial_fb is usable_shared_gm_chain
                        else disk_read_rev
                    )
                    self._set_rev_tagged_cache(
                        cache_key,
                        ttl_seconds=self._UNVERIFIED_CALENDAR_MEM_TTL_SECONDS,
                        result=partial_fb,
                        cal_rev=fb_rev,
                    )
                    _CALENDAR_STATE_LOCAL.last_cal_rev = fb_rev
                    return partial_fb
                contradicted_sina = _calendar_result(
                    dates,
                    "akshare_sina",
                    full_dates=dates,
                    coverage_complete=False,
                    pre_normalized=True,
                )
                contradicted_sina.query_info.update(gm_meta)
                if gm_missing_in_sina_window:
                    contradicted_sina.query_info["gm_contradicted_missing_dates"] = (
                        gm_missing_in_sina_window
                    )
                if gm_extra_in_sina_window:
                    contradicted_sina.query_info["gm_contradicted_extra_dates"] = (
                        gm_extra_in_sina_window
                    )
                contradicted_sina.degrade_reason = (
                    "新浪交易日历与主源已证实交易日矛盾"
                    if gm_extra_in_sina_window
                    else "新浪交易日历缺失主源已证实交易日"
                )
                self._set_rev_tagged_cache(
                    cache_key,
                    ttl_seconds=self._UNVERIFIED_CALENDAR_MEM_TTL_SECONDS,
                    result=contradicted_sina,
                    cal_rev=disk_read_rev,
                )
                _CALENDAR_STATE_LOCAL.last_cal_rev = disk_read_rev
                return contradicted_sina

            # 写入提交点基于 Redis 最新值做 WATCH/MULTI 原子合并，避免慢写者拿过期快照丢同伴扩展；
            # 若全量快照在区间外存在与主源矛盾的历史缺日，仅服务本次无矛盾窗口而不覆写全局静态缓存。
            latest_disk_ref: list[list[str]] = [disk_dates_norm]

            def _merge_calendar_payload(
                latest_cached: Any | None,
            ) -> tuple[list[str], bool]:
                latest_norm = (
                    _normalize_sorted_dates(latest_cached)
                    if latest_cached is not None
                    else []
                )
                latest_disk_ref[0] = latest_norm
                merged, is_contiguous = self._merge_contiguous_calendar_dates(
                    latest_norm, dates
                )
                if is_contiguous and merged is not None:
                    should_write = latest_cached is None or merged != latest_norm
                    return merged, should_write
                # 不相连片段：仅用新返回服务本次请求，不覆写全局既有静态日历，也不强拼伪造中间覆盖。
                return dates, False

            wrote_static = False
            committed_disk_token: str | None = None
            if gm_missing_in_sina_full or gm_extra_in_sina_full:
                effective_dates = dates
                post_rev = disk_read_rev
            else:
                if _disk_supports(disk_cache, "merge_static"):
                    effective_dates, wrote_static = disk_cache.merge_static(
                        disk_key,
                        7 * 24 * 60 * 60,
                        _merge_calendar_payload,
                    )
                    if _disk_supports(disk_cache, "consume_last_static_merge_token"):
                        raw_tok = disk_cache.consume_last_static_merge_token(disk_key)
                        if isinstance(raw_tok, str):
                            committed_disk_token = raw_tok
                else:
                    effective_dates, should_write = _merge_calendar_payload(
                        all_dates_cached
                    )
                    if should_write:
                        try:
                            disk_cache.put_static(disk_key, effective_dates)
                            wrote_static = True
                        except (
                            AttributeError,
                            KeyError,
                            OSError,
                            RuntimeError,
                            TypeError,
                            ValueError,
                        ):
                            logger.debug("交易日历磁盘缓存写入失败", exc_info=True)

                if wrote_static:
                    self._bump_local_calendar_rev(exchange)
                post_rev = self._compose_calendar_rev(
                    exchange,
                    committed_disk_token
                    if committed_disk_token is not None
                    else self._get_static_cal_token(exchange),
                    gm_prev_token=shared_gm_tok,
                    resolve_gm_prev=False,
                )
            latest_disk_norm = latest_disk_ref[0]
            effective_dates = _normalize_sorted_dates(effective_dates)

            gm_missing_in_effective = self._find_gm_contradicted_missing_dates(
                effective_dates,
                all_gm_positive,
                window_start=req_sd,
                window_end=req_ed,
            )
            gm_extra_in_effective = self._find_shared_gm_extra_dates_in_gaps(
                effective_dates,
                shared_prev_map,
                window_start=req_sd,
                window_end=req_ed,
            )
            effective_contradicted = bool(
                gm_missing_in_effective or gm_extra_in_effective
            )
            sina_result = _calendar_result(
                effective_dates,
                "akshare_sina",
                full_dates=effective_dates,
                coverage_complete=False if effective_contradicted else None,
                pre_normalized=True,
            )
            sina_result.query_info.update(gm_meta)
            if effective_contradicted:
                if gm_missing_in_effective:
                    sina_result.query_info["gm_contradicted_missing_dates"] = (
                        gm_missing_in_effective
                    )
                if gm_extra_in_effective:
                    sina_result.query_info["gm_contradicted_extra_dates"] = (
                        gm_extra_in_effective
                    )
                sina_result.degrade_reason = (
                    "新浪交易日历与主源已证实交易日矛盾"
                    if gm_extra_in_effective
                    else "新浪交易日历缺失主源已证实交易日"
                )
            sina_complete = bool(
                not effective_contradicted
                and sina_result.ok
                and sina_result.query_info.get("coverage_complete")
            )
            if sina_complete:
                self._record_verified_adjacent_trade_pairs(
                    self._slice_dates_with_neighbors(effective_dates, req_sd, req_ed),
                    post_rev,
                    exchange=exchange,
                )
                self._set_rev_tagged_cache(
                    cache_key,
                    ttl_seconds=24 * 60 * 60,
                    result=sina_result,
                    cal_rev=post_rev,
                )
                _CALENDAR_STATE_LOCAL.last_cal_rev = post_rev
                return sina_result

            if usable_shared_gm_chain is not None:
                chosen = usable_shared_gm_chain
                if shared_gm_chain and len(shared_gm_chain) >= 2:
                    self._record_verified_adjacent_trade_pairs(
                        shared_gm_chain,
                        post_rev,
                        exchange=exchange,
                        primary=True,
                    )
            else:
                chosen = (
                    known_gm_fallback
                    if (effective_contradicted and known_gm_fallback is not None)
                    else sina_result
                )
                if (
                    not effective_contradicted
                    and not disk_contradicted_by_gm
                    and latest_disk_norm
                    and len(latest_disk_norm) > len(effective_dates)
                    and latest_disk_norm[-1] >= effective_dates[-1]
                    and latest_disk_norm[0] <= effective_dates[0]
                ):
                    chosen = _calendar_result(
                        latest_disk_norm,
                        "disk_cache",
                        full_dates=latest_disk_norm,
                        pre_normalized=True,
                    )
                    chosen.query_info.update(gm_meta)
            self._set_rev_tagged_cache(
                cache_key,
                ttl_seconds=self._UNVERIFIED_CALENDAR_MEM_TTL_SECONDS,
                result=chosen,
                cal_rev=post_rev,
            )
            _CALENDAR_STATE_LOCAL.last_cal_rev = post_rev
            return chosen

    # ------------------------------------------------------------------
    # 指数成分股变更
    # ------------------------------------------------------------------

    def get_index_constituents_change(
        self,
        index_code: str = "000300",
    ) -> ProviderResult:
        """获取指数历史成分股变更（调入/调出）。

        调用 ak.index_stock_cons_csindex。
        """
        query = {"provider": self.provider_name, "index_code": index_code}
        cache_key = ("index_cons_change", index_code)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        # GM 前置：优先通过掘金 bridge 获取指数成分股
        try:
            gm = _get_gm_provider()
            gm_result = gm.get_index_constituents(index_code)
            if (
                gm_result.available
                and gm_result.data is not None
                and not gm_result.data.empty
            ):
                result = ProviderResult(
                    status=ProviderStatus.OK,
                    data=gm_result.data,
                    query_info={**query, "source": "gm_provider"},
                )
                self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
                logger.info(
                    "get_index_constituents_change GM 命中 | index=%s rows=%d",
                    index_code,
                    len(gm_result.data),
                )
                return result
        except Exception as exc:
            logger.debug(
                "get_index_constituents_change GM 前置失败，降级 AkShare | err=%s", exc
            )

        try:
            df = self._call_with_retry(ak.index_stock_cons_csindex, symbol=index_code)
            if df is None or df.empty:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason=f"指数 {index_code} 无成分股变更数据",
                )
                self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
                return result
            result = ProviderResult(
                status=ProviderStatus.OK,
                data=df,
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
            return result
        except Exception as e:
            return ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_index_constituents_change(index_stock_cons_csindex)",
                    query,
                    e,
                ),
                query_info=query,
            )
