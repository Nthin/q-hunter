"""AkShare 行情数据 sub-provider：日线 / 分钟线 / 交易日历 / 指数成分变更。

由原 ``AkshareProvider`` 拆出（Phase B-4），所有方法签名 / 返回结构 / 缓存 key 与拆分前完全一致。
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from typing import Any

import akshare as ak
import pandas as pd
from sqlalchemy import text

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

    # ------------------------------------------------------------------
    # 日线落库 / DataFrame 预处理 / 交易日缺失计算
    # ------------------------------------------------------------------

    def _persist_daily_bars_to_db(self, symbol: str, df: pd.DataFrame | None) -> None:
        with perf.timed_call("daily_bars_persist"):
            self._persist_daily_bars_to_db_impl(symbol, df)

    @staticmethod
    def _derive_derived_daily_fields(
        df: pd.DataFrame | None,
    ) -> pd.DataFrame:
        """按序列自前收 close 派生三列（pct_change/amplitude/change），仅填缺失位置。

        背景（2026-09-28 实测）：
        - 新浪源不返回三列，GM 亦返回 None，历史全量 daily_bars 三列长期为 NULL；
        - 东财 hist 实测波动（5/5→10/10 RemoteDisconnected，push2his 域名被 ban），
          腾讯无三列，都不能作为新外部依赖；
        - 三列可由 hfq 序列自身派生：pct_change=(close/prev-1)*100、
          amplitude=(high-low)/prev*100、change=close-prev，已与东财当日值逐位对齐。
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

        ordered = prepared.sort_values("__bt_date_key").reset_index(drop=True)
        requires: dict[str, tuple[str, str]] = {
            "pct_change": ("close", "close"),
            "change": ("close", "close"),
            "amplitude": ("high", "low"),
        }
        prev_close = ordered["close"].shift(1)
        # prev_close 为空（首行或缺口）时维持 NULL，不做跨源推断
        base = prev_close

        for col, (num_a, num_b) in requires.items():
            has_col = col in prepared.columns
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
            # 只填缺失位置，StockDB/GM enrich 语义不変。
            mask = current.isna()
            ordered.loc[mask, col] = vals[mask]

        return ordered

    def _persist_daily_bars_to_db_impl(
        self, symbol: str, df: pd.DataFrame | None
    ) -> None:
        prepared = self._prepare_daily_bars_df(df)
        if prepared.empty:
            return
        if settings.daily_bars_derive_derived_fields_enabled and any(
            col in prepared.columns
            and not BarsProvider._has_non_empty_column(prepared, col)
            for col in ("pct_change", "amplitude", "change")
        ):
            prepared = self._derive_derived_daily_fields(prepared)

        payload: list[dict[str, Any]] = []
        for _, row in prepared.iterrows():
            trade_date = str(row.get("__bt_date_key") or row.get("date") or "").strip()[
                :10
            ]
            if not trade_date:
                continue
            payload.append(
                {
                    "symbol": str(symbol).strip(),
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
            return

        db = SessionLocal()
        try:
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
                        amplitude = COALESCE(EXCLUDED.amplitude, daily_bars.amplitude),
                        pct_change = COALESCE(EXCLUDED.pct_change, daily_bars.pct_change),
                        change = COALESCE(EXCLUDED.change, daily_bars.change),
                        cached_at = NOW()
                    """
                ),
                payload,
            )
            db.commit()
        except Exception:
            db.rollback()
            logger.warning("daily_bars 落库失败 | symbol=%s", symbol, exc_info=True)
        finally:
            db.close()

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

    def _get_expected_trade_dates(
        self, start_date: str, end_date: str
    ) -> list[str] | None:
        calendar_result = self.get_trade_calendar(start_date, end_date)
        if calendar_result.available and calendar_result.data is not None:
            return [str(d)[:10] for d in calendar_result.data]
        return None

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
    def _is_stockdb_price_fallback(result: ProviderResult | None) -> bool:
        """StockDB 整段同源价格兜底结果：禁止写磁盘缓存与 daily_bars。"""
        if result is None:
            return False
        return bool((result.query_info or {}).get("stockdb_price_fallback"))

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
        provider = _get_stockdb_provider()
        if normalized == "hfq":
            result = provider.get_daily_bars_hfq(symbol_6, start_date, end_date)
        elif normalized in ("", "none", "raw"):
            result = provider.get_daily_bars(
                symbol_6, start_date, end_date, adjust="none"
            )
        else:
            # qfq 基准随最新因子滑动，未做跨源验证，不兜底。
            return None
        if not result.available or not isinstance(result.data, pd.DataFrame):
            return None
        prepared = self._prepare_daily_bars_df(result.data)
        if prepared.empty:
            return None
        logger.warning(
            "日线 Sina/GM 双失败，已用 StockDB 整段同源兜底 | query=%s | adjust=%s | rows=%s",
            self._format_query(query),
            normalized or "none",
            len(prepared),
        )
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
                "Sina 与 GM 日线均失败，已用 StockDB 整段同源价格兜底；"
                "基准与主链不同，本次结果不写缓存也不落库"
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
    ) -> ProviderResult:
        """历史日线优先走新浪源、GM fallback，StockDB 仅补非价格字段。"""
        sina_result = self._fetch_daily_bars_sina(
            symbol_6,
            start_date.replace("-", ""),
            end_date.replace("-", ""),
            adjust,
            query,
        )
        if sina_result.available:
            return sina_result

        gm_result = _get_gm_provider().get_daily_bars(
            symbol_6,
            start_date,
            end_date,
            adjust,
        )
        if gm_result.available:
            gm_data = gm_result.data
            if isinstance(gm_data, pd.DataFrame) and not gm_data.empty:
                gm_data = self._enrich_daily_fields_with_stockdb(
                    gm_data,
                    symbol_6,
                    start_date,
                    end_date,
                )
            turnover_rate_missing = not self._has_non_empty_column(
                gm_data if isinstance(gm_data, pd.DataFrame) else None,
                "turnover_rate",
            )
            if turnover_rate_missing:
                degrade_reason = (
                    "GM fallback 命中，但 turnover_rate 缺失或全空，已按降级返回"
                )
                logger.warning(
                    "%s | query=%s | source=%s",
                    degrade_reason,
                    self._format_query(query),
                    self._safe_repr(gm_result.query_info.get("source")),
                )
                return ProviderResult(
                    status=ProviderStatus.DEGRADED,
                    data=gm_data,
                    query_info=gm_result.query_info,
                    degrade_reason=degrade_reason,
                )
            if gm_data is not gm_result.data:
                return ProviderResult(
                    status=ProviderStatus.OK,
                    data=gm_data,
                    query_info={
                        **gm_result.query_info,
                        "stockdb_enrichment": True,
                    },
                )
            return gm_result

        if allow_price_fallback:
            stockdb_result = self._fetch_daily_bars_stockdb_price(
                symbol_6, start_date, end_date, adjust, query
            )
            if stockdb_result is not None:
                return stockdb_result

        if sina_result.status == ProviderStatus.MISSING_DATA:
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
    def _extend_hfq_with_stockdb_today(
        history_df: pd.DataFrame,
        trade_date: str,
        today_bar: dict[str, Any],
    ) -> pd.DataFrame | None:
        """用 StockDB 当日 raw 相对涨跌，把 hfq 历史序列延伸一根当日 bar。

        不写磁盘/DB（避免 raw/hfq 混拼污染）；仅供本轮内存 cache。
        plan: docs/harness/daily-bars-loop-stockdb-batch-plan-20260812.md
        """
        hist = BarsProvider._prepare_daily_bars_df(history_df)
        if hist.empty or "close" not in hist.columns:
            return None
        td = str(trade_date)[:10]
        if "__bt_date_key" in hist.columns:
            last_date = str(hist.iloc[-1]["__bt_date_key"])[:10]
        else:
            last_date = str(hist.iloc[-1].get("date") or "")[:10]
        if not last_date or last_date >= td:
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
            "date": td,
            "__bt_date_key": td,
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
    ) -> tuple[dict[str, pd.DataFrame], dict[str, int]]:
        """日级 runtime 日线批量预加载。

        主源：StockDB 全市场当日 OHLCV 截面 + 历史磁盘缓存仅缺当日时等比拼接。
        兜底：ThreadPool 并发 get_daily_bars（新浪/GM 既有链路）。
        拼接结果只进返回 dict / 进程内存，不写 Redis/DB。
        """
        stats = {
            "requested": len(symbols),
            "stockdb_today_rows": 0,
            "stockdb_append_hit": 0,
            "disk_hit": 0,
            "sina_fallback": 0,
            "ok": 0,
            "missing": 0,
            "error": 0,
        }
        if not symbols:
            return {}, stats

        trade_date = str(end_date)[:10]
        today_map: dict[str, dict[str, Any]] = {}
        with perf.step("preload.daily_bars_stockdb_today"):
            try:
                stockdb_result = _get_stockdb_provider().get_daily_ohlcv_cross_section(
                    trade_date,
                    allow_trading_hours=True,
                )
                if (
                    stockdb_result.available
                    and isinstance(stockdb_result.data, dict)
                    and stockdb_result.data
                ):
                    today_map = stockdb_result.data
                    stats["stockdb_today_rows"] = len(today_map)
            except Exception:
                logger.debug(
                    "StockDB OHLCV 截面预加载失败，回退新浪并发 | trade_date=%s",
                    trade_date,
                    exc_info=True,
                )

        expected_trade_dates = self._get_expected_trade_dates(start_date, end_date)
        expected_set = set(expected_trade_dates) if expected_trade_dates else None
        disk_cache = self._get_disk_cache()
        workers = max(1, int(max_workers or self._DAILY_BARS_PRELOAD_MAX_WORKERS))
        out: dict[str, pd.DataFrame] = {}

        def _load_one(symbol: str) -> tuple[str, pd.DataFrame | None, str]:
            symbol_6 = self._to_symbol_6(symbol)
            today_bar = today_map.get(symbol_6)
            partial = pd.DataFrame()
            if expected_set is not None:
                try:
                    partial = self._prepare_daily_bars_df(
                        disk_cache.get_daily_bars_partial(
                            symbol_6, start_date, end_date, adjust
                        )
                    )
                except Exception:
                    partial = pd.DataFrame()
                if not partial.empty and "__bt_date_key" in partial.columns:
                    actual = {
                        str(v)[:10]
                        for v in partial["__bt_date_key"].astype(str).tolist()
                    }
                    missing = expected_set - actual
                    if not missing:
                        return symbol, partial, "disk_hit"
                    if missing == {trade_date} and today_bar is not None:
                        extended = self._extend_hfq_with_stockdb_today(
                            partial, trade_date, today_bar
                        )
                        if extended is not None and not extended.empty:
                            # 仅进程内缓存，禁止 put_daily_bars / persist
                            cache_key = (
                                "daily_bars",
                                symbol_6,
                                start_date,
                                end_date,
                                adjust,
                            )
                            mem_result = ProviderResult(
                                status=ProviderStatus.OK,
                                data=extended,
                                query_info={
                                    "provider": self.provider_name,
                                    "symbol": symbol,
                                    "symbol_6": symbol_6,
                                    "start_date": start_date,
                                    "end_date": end_date,
                                    "adjust": adjust,
                                    "source": "disk_cache+stockdb_today_append",
                                },
                            )
                            self._set_cache(
                                cache_key, ttl_seconds=4 * 60 * 60, result=mem_result
                            )
                            return symbol, extended, "stockdb_append"

            result = self.get_daily_bars(
                symbol, start_date, end_date, adjust=adjust, persist_to_db=True
            )
            if (
                result.available
                and isinstance(result.data, pd.DataFrame)
                and not result.data.empty
            ):
                return symbol, result.data, "sina_fallback"
            if result.status == ProviderStatus.ERROR:
                return symbol, None, "error"
            return symbol, None, "missing"

        with perf.step("preload.daily_bars_fetch"):
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = {
                    executor.submit(_load_one, symbol): symbol for symbol in symbols
                }
                for future in as_completed(futures):
                    symbol = futures[future]
                    try:
                        sym, df, path = future.result()
                    except Exception:
                        logger.debug(
                            "日线预加载异常 | symbol=%s", symbol, exc_info=True
                        )
                        stats["error"] += 1
                        continue
                    if path == "stockdb_append":
                        stats["stockdb_append_hit"] += 1
                    elif path == "disk_hit":
                        stats["disk_hit"] += 1
                    elif path == "sina_fallback":
                        stats["sina_fallback"] += 1
                    elif path == "error":
                        stats["error"] += 1
                    else:
                        stats["missing"] += 1
                    if df is not None and not df.empty:
                        out[sym] = df
                        stats["ok"] += 1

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
        started = time.perf_counter()
        result: ProviderResult | None = None
        try:
            result = self._get_daily_bars_impl(
                symbol, start_date, end_date, adjust, persist_to_db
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
    ) -> ProviderResult:
        """获取历史日线 OHLCV + 换手率。

        查询顺序：内存缓存 → 磁盘缓存 → 新浪源 → GM fallback；StockDB 仅做非价格字段补全。
        API 返回后同时写入磁盘缓存和内存缓存。
        """
        symbol_6 = self._to_symbol_6(symbol)
        query = {
            "provider": self.provider_name,
            "symbol": symbol,
            "symbol_6": symbol_6,
            "start_date": start_date,
            "end_date": end_date,
            "adjust": adjust,
        }
        cache_key = ("daily_bars", symbol_6, start_date, end_date, adjust)
        cached = self._get_cache(cache_key)
        if cached is not None:
            perf.incr("daily_bars_mem_cache_hit")
            if (
                persist_to_db
                and cached.available
                and cached.data is not None
                and not cached.data.empty
                and not self._is_stockdb_price_fallback(cached)
            ):
                self._persist_daily_bars_to_db(symbol_6, cached.data)
            return cached

        disk_cache = self._get_disk_cache()
        req_sd = start_date[:10]
        req_ed = end_date[:10]
        expected_trade_dates = self._get_expected_trade_dates(start_date, end_date)
        partial_disk_df = self._prepare_daily_bars_df(
            disk_cache.get_daily_bars_partial(symbol_6, start_date, end_date, adjust)
        )
        actual_cached_dates = set()
        if not partial_disk_df.empty and "__bt_date_key" in partial_disk_df.columns:
            actual_cached_dates = set(
                partial_disk_df["__bt_date_key"].astype(str).tolist()
            )

        if (
            not partial_disk_df.empty
            and expected_trade_dates is not None
            and set(expected_trade_dates).issubset(actual_cached_dates)
        ):
            if persist_to_db:
                self._persist_daily_bars_to_db(symbol_6, partial_disk_df)
            result = ProviderResult(
                status=ProviderStatus.OK,
                data=partial_disk_df,
                query_info={**query, "source": "disk_cache"},
            )
            self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
            return result

        cached_range = disk_cache.get_daily_bars_cached_range(symbol_6, adjust)
        if cached_range is not None or not partial_disk_df.empty:
            frames: list[pd.DataFrame] = []
            if not partial_disk_df.empty:
                frames.append(partial_disk_df)

            missing_ranges: list[tuple[str, str]] = []
            if expected_trade_dates is not None:
                missing_ranges = self._build_missing_trade_ranges(
                    expected_trade_dates, actual_cached_dates
                )
            elif cached_range is not None:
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

            for range_start, range_end in missing_ranges:
                fetch_result = self._fetch_daily_bars_with_fallbacks(
                    symbol_6,
                    range_start,
                    range_end,
                    adjust,
                    query,
                )
                if fetch_result.status == ProviderStatus.ERROR:
                    return fetch_result
                fetched_df = self._prepare_daily_bars_df(fetch_result.data)
                if not fetched_df.empty:
                    frames.append(fetched_df)

            if frames:
                merged_df = self._prepare_daily_bars_df(
                    pd.concat(frames, ignore_index=True)
                )
                if "__bt_date_key" in merged_df.columns:
                    merged_df = (
                        merged_df.drop_duplicates(subset=["__bt_date_key"], keep="last")
                        .sort_values("__bt_date_key")
                        .reset_index(drop=True)
                    )
                if "date" in merged_df.columns:
                    merged_df = merged_df[
                        (merged_df["date"] >= req_sd) & (merged_df["date"] <= req_ed)
                    ].reset_index(drop=True)

                if not merged_df.empty:
                    final_dates = set(
                        merged_df.get("__bt_date_key", pd.Series(dtype=str))
                        .astype(str)
                        .tolist()
                    )
                    status = ProviderStatus.OK
                    degrade_reason = None
                    if expected_trade_dates is not None and not set(
                        expected_trade_dates
                    ).issubset(final_dates):
                        status = ProviderStatus.DEGRADED
                        degrade_reason = "增量拉取后仍存在缺失交易日数据"
                    result = ProviderResult(
                        status=status,
                        data=merged_df,
                        query_info={
                            **query,
                            "source": "disk_cache+akshare_incremental",
                        },
                        degrade_reason=degrade_reason,
                    )
                    if persist_to_db:
                        self._persist_daily_bars_to_db(symbol_6, merged_df)
                    self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                    try:
                        disk_cache.put_daily_bars(symbol_6, adjust, merged_df)
                    except Exception:
                        logger.debug(
                            "日线磁盘缓存写入失败 | symbol=%s", symbol_6, exc_info=True
                        )
                    return result

        result = self._fetch_daily_bars_with_fallbacks(
            symbol_6,
            start_date,
            end_date,
            adjust,
            query,
            # 全区间拉取才允许 StockDB 整段同源兜底；增量补洞路径不开，避免逐日混拼。
            allow_price_fallback=True,
        )
        # 写入磁盘缓存（仅成功或降级时）
        if result.available and result.data is not None and not result.data.empty:
            prepared = self._prepare_daily_bars_df(result.data)
            if not prepared.empty:
                stockdb_price_fallback = self._is_stockdb_price_fallback(result)
                if persist_to_db and not stockdb_price_fallback:
                    self._persist_daily_bars_to_db(symbol_6, prepared)
                final_result = ProviderResult(
                    status=result.status,
                    data=prepared,
                    query_info=result.query_info,
                    degrade_reason=result.degrade_reason,
                    error_message=result.error_message,
                )
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=final_result)
                if stockdb_price_fallback:
                    # 基准与 Sina/GM 不同，写磁盘缓存会在后续增量合并时造成混拼。
                    return final_result
                try:
                    disk_cache.put_daily_bars(symbol_6, adjust, prepared)
                except Exception:
                    logger.debug(
                        "日线磁盘缓存写入失败 | symbol=%s", symbol_6, exc_info=True
                    )
                return final_result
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

    def get_trade_calendar(
        self,
        start_date: str,
        end_date: str,
        exchange: str = "SSE",
    ) -> ProviderResult:
        """获取 A 股交易日历列表（list[str]，格式 YYYY-MM-DD）。

        查询顺序：内存缓存 → 磁盘缓存 → AkShare API。
        """
        query = {
            "provider": self.provider_name,
            "start_date": start_date,
            "end_date": end_date,
            "exchange": exchange,
        }
        cache_key = ("trade_calendar", start_date, end_date, exchange)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        def _norm(d: str) -> str:
            d = str(d).strip()
            if len(d) == 8 and "-" not in d:
                return f"{d[:4]}-{d[4:6]}-{d[6:]}"
            return d[:10]

        def _calendar_result(
            data: list[str],
            source: str,
            *,
            full_dates: list[str] | None = None,
            coverage_complete: bool | None = None,
        ) -> ProviderResult:
            normalized = sorted({_norm(d) for d in (full_dates or data) if d})
            sd, ed = _norm(start_date), _norm(end_date)
            filtered = [d for d in normalized if sd <= d <= ed]
            actual_min = normalized[0] if normalized else None
            actual_max = normalized[-1] if normalized else None
            if coverage_complete is None:
                coverage_complete = bool(
                    normalized and actual_min <= sd and actual_max >= ed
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

        # GM 只返回交易日；前后增加缓冲，避免请求起止日落在周末/节假日时
        # 用首尾交易日直接比较造成误判。缓冲区内同时出现请求区间两侧的交易日，
        # 才把 GM 响应标为可证明覆盖。
        gm_status = "not_attempted"
        gm_error = ""
        gm_query = None
        gm_attempts: list[dict[str, object]] = []
        for buffer_days in (7, 14, 31):
            try:
                gm = _get_gm_provider()
                sd = date.fromisoformat(_norm(start_date))
                ed = date.fromisoformat(_norm(end_date))
                gm_start = (sd - timedelta(days=buffer_days)).isoformat()
                gm_end = (ed + timedelta(days=buffer_days)).isoformat()
                gm_query = {
                    "start_date": gm_start,
                    "end_date": gm_end,
                    "buffer_days": buffer_days,
                }
                gm_result = gm.get_trade_calendar(gm_start, gm_end, exchange)
                gm_status = str(gm_result.status)
                if gm_result.available and gm_result.data:
                    gm_dates = sorted({_norm(d) for d in gm_result.data if d})
                    requested_start = _norm(start_date)
                    requested_end = _norm(end_date)
                    gm_coverage = bool(
                        gm_dates
                        and any(d <= requested_start for d in gm_dates)
                        and any(d >= requested_end for d in gm_dates)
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
                    if gm_coverage:
                        gm_error = ""
                        result.query_info.update(
                            {
                                "gm_status": gm_status,
                                "gm_error": gm_error,
                                "gm_query": gm_query,
                                "gm_attempts": gm_attempts,
                                "fallback_from": None,
                            }
                        )
                        self._set_cache(
                            cache_key, ttl_seconds=24 * 60 * 60, result=result
                        )
                    else:
                        gm_error = "GM 日历覆盖不足"
                    logger.info(
                        "get_trade_calendar GM 命中 | count=%d coverage_complete=%s",
                        len(gm_dates),
                        gm_coverage,
                    )
                    if gm_coverage:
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
                )  # 尝试磁盘缓存（全量交易日历，TTL 7 天）
        disk_cache = self._get_disk_cache()
        disk_key = f"trade_calendar_{exchange}"
        all_dates_cached = disk_cache.get_static(disk_key, ttl_seconds=7 * 24 * 60 * 60)

        if all_dates_cached is not None:
            result = _calendar_result(
                list(all_dates_cached), "disk_cache", full_dates=list(all_dates_cached)
            )
            result.query_info.update(
                {
                    "gm_status": gm_status,
                    "gm_error": gm_error,
                    "gm_query": gm_query,
                    "gm_attempts": gm_attempts,
                    "fallback_from": "gm_provider"
                    if gm_status != "not_attempted"
                    else None,
                }
            )
            if result.ok and result.query_info.get("coverage_complete"):
                self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
            return result

        try:
            df = self._call_with_retry(ak.tool_trade_date_hist_sina)
            if df is None or df.empty:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info={
                        **query,
                        "gm_status": gm_status,
                        "gm_error": gm_error,
                        "gm_query": gm_query,
                        "gm_attempts": gm_attempts,
                        "fallback_from": "gm_provider"
                        if gm_status != "not_attempted"
                        else None,
                    },
                    degrade_reason="akshare 交易日历返回空数据",
                )
                return result
            col = df.columns[0]
            dates = [_norm(d) for d in df[col].astype(str).tolist()]

            try:
                disk_cache.put_static(disk_key, dates)
            except Exception:
                logger.debug("交易日历磁盘缓存写入失败", exc_info=True)

            result = _calendar_result(dates, "akshare_sina", full_dates=dates)
            result.query_info.update(
                {
                    "gm_status": gm_status,
                    "gm_error": gm_error,
                    "gm_query": gm_query,
                    "gm_attempts": gm_attempts,
                    "fallback_from": "gm_provider"
                    if gm_status != "not_attempted"
                    else None,
                }
            )
            if result.ok and result.query_info.get("coverage_complete"):
                self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
            return result
        except Exception as e:
            return ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_trade_calendar(tool_trade_date_hist_sina)",
                    query,
                    e,
                ),
                query_info={
                    **query,
                    "gm_status": gm_status,
                    "gm_error": gm_error,
                    "gm_query": gm_query,
                    "gm_attempts": gm_attempts,
                    "fallback_from": "gm_provider"
                    if gm_status != "not_attempted"
                    else None,
                },
            )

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
