"""AkShare 数据 provider（Phase 1 主数据链路）。

T8-A：接入真实 AkShare API，替代 T3 占位实现。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

import akshare as ak
import pandas as pd
import requests
from sqlalchemy import bindparam, text

from app.db.engine import SessionLocal
from app.services.data.provider_base import ProviderResult, ProviderStatus
from app.services.data.rate_limiter import rate_limited
from app.services.data.xueqiu_provider import XueqiuProvider

logger = logging.getLogger("data.akshare")
_gm_provider_instance = None


def _get_gm_provider():
    global _gm_provider_instance
    if _gm_provider_instance is None:
        from app.services.data.gm_provider import GmProvider

        _gm_provider_instance = GmProvider()
    return _gm_provider_instance


_CST = ZoneInfo("Asia/Shanghai")


class _ApiCircuitBreaker:
    """通用短熔断器，避免对不稳定上游重复失败。"""

    def __init__(self, failure_threshold: int = 2, cooldown_seconds: float = 1800):
        self._failures = 0
        self._threshold = failure_threshold
        self._cooldown = cooldown_seconds
        self._last_failure_at = 0.0
        self._lock = threading.Lock()

    @property
    def is_open(self) -> bool:
        with self._lock:
            if self._failures < self._threshold:
                return False
            if time.monotonic() - self._last_failure_at > self._cooldown:
                return False
            return True

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            self._last_failure_at = time.monotonic()

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0


northbound_stock_stats_breaker = _ApiCircuitBreaker()
dragon_tiger_breaker = _ApiCircuitBreaker()
stock_money_flow_breaker = _ApiCircuitBreaker(
    failure_threshold=2,
    cooldown_seconds=15 * 60,
)
p0_stock_money_flow_daily_breaker = _ApiCircuitBreaker(
    failure_threshold=2,
    cooldown_seconds=15 * 60,
)
p0_concept_money_flow_breaker = _ApiCircuitBreaker(
    failure_threshold=2,
    cooldown_seconds=15 * 60,
)
p0_market_breadth_breaker = _ApiCircuitBreaker(
    failure_threshold=2,
    cooldown_seconds=5 * 60,
)
p0_datacenter_breaker = _ApiCircuitBreaker(
    failure_threshold=2,
    cooldown_seconds=15 * 60,
)
p1_daily_basic_breaker = _ApiCircuitBreaker(
    failure_threshold=2,
    cooldown_seconds=15 * 60,
)


class AkshareProvider:
    """Phase 1 主 market data provider，调用 AkShare 真实接口。"""

    provider_name = "akshare"
    THS_SECTOR_MAP_TTL_SECONDS = 12 * 60 * 60
    THS_SECTOR_MAP_EMPTY_TTL_SECONDS = 2 * 60 * 60
    THS_SECTOR_MAP_CONSECUTIVE_FAILURE_THRESHOLD = 3
    THS_SECTOR_MAP_BUILD_TIME_BUDGET_SECONDS = 8.0
    _baostock_lock = threading.Lock()

    def __init__(self) -> None:
        # 简单内存缓存：cache_key -> (expire_ts, ProviderResult)
        self._cache: dict[tuple[Any, ...], tuple[float, ProviderResult]] = {}
        # 磁盘缓存（延迟初始化，避免子进程 import 时创建目录）
        self._disk_cache: Any = None
        self._xueqiu_provider: XueqiuProvider | None = None

    def _get_cache(self, cache_key: tuple[Any, ...]) -> ProviderResult | None:
        cached = self._cache.get(cache_key)
        if cached is None:
            return None
        expire_ts, result = cached
        if time.time() >= expire_ts:
            self._cache.pop(cache_key, None)
            return None
        return result

    def _set_cache(
        self,
        cache_key: tuple[Any, ...],
        ttl_seconds: int,
        result: ProviderResult,
    ) -> None:
        self._cache[cache_key] = (time.time() + ttl_seconds, result)

    @staticmethod
    def _to_baostock_code(symbol_6: str) -> str:
        normalized = str(symbol_6).strip().zfill(6)
        if normalized.startswith("6"):
            return f"sh.{normalized}"
        return f"sz.{normalized}"

    def _get_disk_cache(self) -> Any:
        """延迟获取磁盘缓存单例。"""
        if self._disk_cache is None:
            from app.services.data.cache import get_market_cache

            self._disk_cache = get_market_cache()
        return self._disk_cache

    def _persist_daily_bars_to_db(self, symbol: str, df: pd.DataFrame | None) -> None:
        prepared = self._prepare_daily_bars_df(df)
        if prepared.empty:
            return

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
                        amplitude = EXCLUDED.amplitude,
                        pct_change = EXCLUDED.pct_change,
                        change = EXCLUDED.change,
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

    def _persist_stock_list_to_security_instruments(
        self,
        df: pd.DataFrame | None,
        *,
        source: str | None = None,
    ) -> None:
        prepared = self._prepare_stock_list_df(df)
        if prepared.empty:
            return

        payload: list[dict[str, Any]] = []
        for _, row in prepared.iterrows():
            symbol = str(row.get("code") or "").strip().zfill(6)
            if len(symbol) != 6 or not symbol.isdigit():
                continue
            payload.append(
                {
                    "symbol": symbol,
                    "name": str(row.get("name") or "").strip() or None,
                    "exchange": str(row.get("exchange") or "").strip() or None,
                    "board": str(row.get("board") or "").strip() or None,
                    "listed_date": self._normalize_stock_list_date(
                        row.get("listed_date")
                    ),
                    "source": str(source or self.provider_name).strip()
                    or self.provider_name,
                }
            )

        if not payload:
            return

        db = SessionLocal()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO security_instruments (
                        symbol,
                        name,
                        exchange,
                        board,
                        listed_date,
                        source
                    ) VALUES (
                        :symbol,
                        :name,
                        :exchange,
                        :board,
                        :listed_date,
                        :source
                    )
                    ON CONFLICT (symbol) DO UPDATE SET
                        name = COALESCE(EXCLUDED.name, security_instruments.name),
                        exchange = COALESCE(EXCLUDED.exchange, security_instruments.exchange),
                        board = COALESCE(EXCLUDED.board, security_instruments.board),
                        listed_date = COALESCE(EXCLUDED.listed_date, security_instruments.listed_date),
                        source = COALESCE(EXCLUDED.source, security_instruments.source),
                        cached_at = NOW(),
                        updated_at = NOW()
                    """
                ),
                payload,
            )
            db.commit()
        except Exception:
            db.rollback()
            logger.warning("security_instruments 基础信息落库失败", exc_info=True)
        finally:
            db.close()

    @staticmethod
    def _normalize_stock_list_date(value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.date().isoformat()
        if isinstance(value, date):
            return value.isoformat()
        text_value = str(value).strip()
        if not text_value or text_value.lower() in {"none", "nan", "nat"}:
            return None
        text_value = text_value.replace("/", "-")
        if len(text_value) >= 10:
            candidate = text_value[:10]
            try:
                return date.fromisoformat(candidate).isoformat()
            except ValueError:
                pass
        digits = "".join(ch for ch in text_value if ch.isdigit())
        if len(digits) == 8:
            try:
                return date(
                    int(digits[:4]), int(digits[4:6]), int(digits[6:8])
                ).isoformat()
            except ValueError:
                return None
        return None

    @staticmethod
    def _safe_float(value: Any) -> float | None:
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @classmethod
    def _parse_share_value(cls, value: Any) -> float | None:
        if value is None:
            return None
        if isinstance(value, (int, float)):
            return float(value)
        text_value = str(value).strip()
        if not text_value:
            return None
        lowered = text_value.lower()
        if lowered in {"none", "nan", "nat", "-", "--", ""}:
            return None

        normalized = (
            text_value.replace(",", "")
            .replace("，", "")
            .replace(" ", "")
            .replace("股", "")
        )
        unit_multiplier = 1.0
        if normalized.endswith("万亿"):
            unit_multiplier = 1e12
            normalized = normalized[:-2]
        elif normalized.endswith("亿"):
            unit_multiplier = 1e8
            normalized = normalized[:-1]
        elif normalized.endswith("万"):
            unit_multiplier = 1e4
            normalized = normalized[:-1]

        number = cls._safe_float(normalized)
        if number is None:
            return None
        return number * unit_multiplier

    @staticmethod
    def _extract_share_info_rows(df: pd.DataFrame | None) -> dict[str, Any]:
        if df is None or df.empty:
            return {}

        key_col = None
        value_col = None
        for col in df.columns:
            lowered = str(col).strip().lower()
            if lowered in {"item", "name", "指标", "项目"}:
                key_col = col
            elif lowered in {"value", "val", "值", "最新值"}:
                value_col = col

        if key_col is None and len(df.columns) >= 1:
            key_col = df.columns[0]
        if value_col is None and len(df.columns) >= 2:
            value_col = df.columns[1]
        if key_col is None or value_col is None:
            return {}

        result: dict[str, Any] = {}
        for _, row in df.iterrows():
            key = str(row.get(key_col) if key_col else "").strip()
            if not key:
                continue
            result[key] = row.get(value_col)
        return result

    @staticmethod
    def _pick_first_value(item: dict[str, Any], keys: tuple[str, ...]) -> Any:
        for key in keys:
            if key in item:
                value = item.get(key)
                if value is None:
                    continue
                text_value = str(value).strip()
                if text_value and text_value.lower() not in {
                    "none",
                    "nan",
                    "nat",
                    "-",
                    "--",
                }:
                    return value
        return None

    @staticmethod
    def _pick_df_column(df: pd.DataFrame, candidates: tuple[str, ...]) -> str | None:
        if df is None or df.empty:
            return None
        lowered_map = {str(col).strip().lower(): col for col in df.columns}
        for candidate in candidates:
            col = lowered_map.get(candidate.lower())
            if col is not None:
                return col
        return None

    @staticmethod
    def _classify_stock_board(symbol_6: str) -> str | None:
        if symbol_6.startswith("688"):
            return "star"
        if symbol_6.startswith(("300", "301")):
            return "chinext"
        if symbol_6.startswith(("8", "4", "92")):
            return "bse"
        if symbol_6.startswith("60"):
            return "sh_main"
        if symbol_6.startswith(("00", "001", "002")):
            return "sz_main"
        return None

    @classmethod
    def _prepare_stock_list_df(cls, df: pd.DataFrame | None) -> pd.DataFrame:
        if df is None or df.empty:
            return pd.DataFrame(
                columns=["code", "name", "exchange", "board", "listed_date"]
            )

        code_col = None
        name_col = None
        exchange_col = None
        board_col = None
        listed_date_col = None
        for col in df.columns:
            lower = str(col).strip().lower()
            if lower in {"code", "代码", "股票代码", "symbol", "证券代码"}:
                code_col = col
            elif lower in {
                "name",
                "名称",
                "股票名称",
                "sec_name",
                "symbol_name",
                "证券简称",
            }:
                name_col = col
            elif lower in {"exchange", "交易所"}:
                exchange_col = col
            elif lower in {"board", "板块"}:
                board_col = col
            elif lower in {"listed_date", "listeddate", "list_date", "上市日期"}:
                listed_date_col = col

        rows: list[dict[str, Any]] = []
        for _, row in df.iterrows():
            raw_code = str(row.get(code_col) if code_col else "").strip()
            if not raw_code:
                continue
            code = cls._to_symbol_6(raw_code).zfill(6)
            if len(code) != 6 or not code.isdigit():
                continue
            rows.append(
                {
                    "code": code,
                    "name": str(row.get(name_col) if name_col else "").strip(),
                    "exchange": str(
                        row.get(exchange_col) if exchange_col else ""
                    ).strip()
                    or None,
                    "board": str(row.get(board_col) if board_col else "")
                    .strip()
                    .lower()
                    or cls._classify_stock_board(code),
                    "listed_date": cls._normalize_stock_list_date(
                        row.get(listed_date_col) if listed_date_col else None
                    ),
                }
            )
        prepared = pd.DataFrame(rows)
        if prepared.empty:
            return pd.DataFrame(
                columns=["code", "name", "exchange", "board", "listed_date"]
            )
        prepared = prepared.drop_duplicates(subset=["code"], keep="last")
        return prepared.reset_index(drop=True)

    def _enrich_stock_list_from_db(self, df: pd.DataFrame | None) -> pd.DataFrame:
        prepared = self._prepare_stock_list_df(df)
        if prepared.empty:
            return prepared

        symbols = prepared["code"].astype(str).str.strip().tolist()
        if not symbols:
            return prepared

        db = SessionLocal()
        try:
            rows = db.execute(
                text(
                    """
                    SELECT
                        symbol AS code,
                        name,
                        exchange,
                        board,
                        listed_date
                    FROM security_instruments
                    WHERE symbol IN :symbols
                    """
                ).bindparams(bindparam("symbols", expanding=True)),
                {"symbols": symbols},
            ).mappings()
            snapshot = pd.DataFrame(list(rows))
        except Exception:
            db.rollback()
            logger.debug(
                "security_instruments 查询失败，股票列表按原始结果返回", exc_info=True
            )
            return prepared
        finally:
            db.close()

        if snapshot.empty:
            return prepared

        merged = prepared.merge(snapshot, on="code", how="left", suffixes=("", "_db"))
        for field in ("name", "exchange", "board", "listed_date"):
            db_field = f"{field}_db"
            if db_field not in merged.columns:
                continue
            merged[field] = merged[field].where(
                merged[field].notna() & (merged[field].astype(str).str.strip() != ""),
                merged[db_field],
            )
            merged = merged.drop(columns=[db_field])
        return self._prepare_stock_list_df(merged)

    @staticmethod
    def _safe_repr(value: Any, limit: int = 180) -> str:
        text = repr(value)
        if len(text) <= limit:
            return text
        return f"{text[: limit - 3]}..."

    def _format_query(self, query: dict[str, Any]) -> str:
        return ", ".join(
            f"{key}={self._safe_repr(value)}" for key, value in query.items()
        )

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

    def _build_error_message(
        self,
        operation: str,
        query: dict[str, Any],
        exc: Exception,
    ) -> str:
        return (
            f"{operation} 失败 | "
            f"query: {self._format_query(query)} | "
            f"error: {type(exc).__name__}: {exc}"
        )

    @rate_limited()
    def _call_with_retry(
        self, func: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        """调用 AkShare 接口，失败重试 2 次（总尝试 3 次），单次超时 30s。"""
        total_attempts = 3
        per_call_timeout = 30
        last_error: Exception | None = None
        func_name = getattr(func, "__name__", repr(func))
        for attempt in range(total_attempts):
            try:
                return self._invoke_with_timeout(
                    func, per_call_timeout, *args, **kwargs
                )
            except Exception as exc:  # noqa: PERF203
                last_error = exc
                if attempt < total_attempts - 1:
                    time.sleep(1)
        if last_error is None:
            raise RuntimeError(
                f"AkShare 接口调用失败 | func={func_name} | attempts={total_attempts}"
            )
        raise RuntimeError(
            "AkShare 接口调用失败 | "
            f"func={func_name} | attempts={total_attempts} | "
            f"args={self._safe_repr(args)} | kwargs={self._safe_repr(kwargs)} | "
            f"last_error={type(last_error).__name__}: {last_error}"
        ) from last_error

    @staticmethod
    def _invoke_with_timeout(
        func: Callable[..., Any], timeout: int, *args: Any, **kwargs: Any
    ) -> Any:
        """在独立线程中执行函数并限时，防止网络请求无限阻塞。"""
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(func, *args, **kwargs)
            try:
                return future.result(timeout=timeout)
            except concurrent.futures.TimeoutError:
                future.cancel()
                raise TimeoutError(
                    f"{getattr(func, '__name__', repr(func))} 超时 ({timeout}s)"
                )

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------

    @staticmethod
    def _to_symbol_6(symbol: str) -> str:
        """将带交易所前缀的代码（如 SH600000）转为 6 位纯数字代码。"""
        # 支持 "SH000001"、"000001.SH"、"000001" 三种格式
        s = symbol.strip().upper()
        for prefix in ("SH", "SZ", "BJ"):
            s = s.replace(prefix, "")
        s = s.replace(".", "")
        return s[-6:] if len(s) >= 6 else s

    @staticmethod
    def _to_sina_symbol(symbol_6: str) -> str:
        """将 6 位纯数字代码转为新浪格式（sh600519 / sz000858）。"""
        if symbol_6.startswith("6") or symbol_6.startswith("9"):
            return f"sh{symbol_6}"
        return f"sz{symbol_6}"

    @staticmethod
    def _to_eastmoney_secid(symbol_6: str) -> str:
        """将 6 位纯数字代码转为 Eastmoney secid（1.600519 / 0.000001）。"""
        market = "1" if symbol_6.startswith(("5", "6", "9")) else "0"
        return f"{market}.{symbol_6}"

    @staticmethod
    def _default_http_headers(referer: str) -> dict[str, str]:
        return {
            "User-Agent": "Mozilla/5.0",
            "Referer": referer,
            "Accept": "*/*",
        }

    @rate_limited()
    def _eastmoney_get_json(
        self,
        url: str,
        *,
        params: dict[str, Any],
        referer: str,
        timeout: int = 15,
    ) -> dict[str, Any]:
        response = requests.get(
            url,
            params=params,
            headers=self._default_http_headers(referer),
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("Eastmoney 响应不是 JSON object")
        return payload

    def _get_individual_share_info_eastmoney(self, symbol_6: str) -> ProviderResult:
        query = {
            "provider": "eastmoney",
            "operation": "get_individual_share_info_eastmoney",
            "symbol_6": symbol_6,
        }
        try:
            payload = self._eastmoney_get_json(
                "https://datacenter.eastmoney.com/securities/api/data/v1/get",
                params={
                    "reportName": "RPT_HSF9_BASIC_ORGINFO",
                    "columns": "SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,LISTING_DATE",
                    "quoteColumns": "",
                    "filter": f'(SECURITY_CODE="{symbol_6}")',
                    "pageNumber": 1,
                    "pageSize": 1,
                    "sortTypes": "-1",
                    "sortColumns": "",
                    "source": "WEB",
                    "client": "WEB",
                    "v": "1",
                },
                referer="https://data.eastmoney.com/",
            )
        except Exception as exc:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message=self._build_error_message(
                    "get_individual_share_info(eastmoney)", query, exc
                ),
            )

        data = payload.get("result") if isinstance(payload, dict) else None
        rows = data.get("data") if isinstance(data, dict) else None
        if not isinstance(rows, list) or not rows:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="Eastmoney 公司信息未返回上市日期",
            )

        row = rows[0] if isinstance(rows[0], dict) else {}
        listed_date = self._normalize_stock_list_date(
            self._pick_first_value(
                row,
                (
                    "LISTING_DATE",
                    "listing_date",
                    "上市日期",
                ),
            )
        )
        if listed_date is None:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="Eastmoney 公司信息缺少上市日期",
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data={
                "code": symbol_6,
                "listed_date": listed_date,
                "source": "eastmoney",
            },
            query_info=query,
        )

    def _get_individual_share_info_xueqiu(self, symbol_6: str) -> ProviderResult:
        if self._xueqiu_provider is None:
            self._xueqiu_provider = XueqiuProvider()
        result = self._xueqiu_provider.get_company_profile(symbol=symbol_6)
        if result.status != ProviderStatus.OK or not isinstance(result.data, dict):
            return result
        listed_date = self._normalize_stock_list_date(result.data.get("listed_date"))
        if listed_date is None:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=result.query_info,
                degrade_reason="雪球 company_profile 缺少上市日期",
            )
        return ProviderResult(
            status=ProviderStatus.OK,
            data={
                "code": symbol_6,
                "listed_date": listed_date,
                "source": "xueqiu",
            },
            query_info=result.query_info,
        )

    # ------------------------------------------------------------------
    # 日线数据
    # ------------------------------------------------------------------

    def _fetch_daily_bars_sina(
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

    def _fetch_daily_bars_with_fallbacks(
        self,
        symbol_6: str,
        start_date: str,
        end_date: str,
        adjust: str,
        query: dict[str, Any],
    ) -> ProviderResult:
        """历史日线优先走新浪源，GM 作为 fallback。"""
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
            turnover_rate_missing = True
            if isinstance(gm_data, pd.DataFrame) and not gm_data.empty:
                turnover_col = gm_data.get("turnover_rate")
                if turnover_col is not None:
                    turnover_rate_missing = (
                        not pd.to_numeric(turnover_col, errors="coerce").notna().any()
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
            return gm_result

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

    def _get_individual_share_info_baostock(self, symbol_6: str) -> ProviderResult:
        query = {
            "provider": "baostock",
            "operation": "query_stock_basic",
            "symbol_6": symbol_6,
        }
        try:
            import baostock as bs

            with self._baostock_lock:
                login_result = bs.login()
                if login_result.error_code != "0":
                    return ProviderResult(
                        status=ProviderStatus.ERROR,
                        query_info=query,
                        error_message=(
                            "get_individual_share_info(query_stock_basic) 登录失败 | "
                            f"error: {login_result.error_code}: {login_result.error_msg}"
                        ),
                    )
                try:
                    rs = bs.query_stock_basic(code=self._to_baostock_code(symbol_6))
                    if rs.error_code != "0":
                        return ProviderResult(
                            status=ProviderStatus.ERROR,
                            query_info=query,
                            error_message=(
                                "get_individual_share_info(query_stock_basic) 查询失败 | "
                                f"error: {rs.error_code}: {rs.error_msg}"
                            ),
                        )
                    rows: list[list[Any]] = []
                    while rs.next():
                        rows.append(rs.get_row_data())
                    if not rows:
                        return ProviderResult(
                            status=ProviderStatus.MISSING_DATA,
                            query_info=query,
                            degrade_reason="BaoStock 未返回个股基础信息",
                        )

                    df = pd.DataFrame(rows, columns=rs.fields)
                    row = df.iloc[0].to_dict()
                    listed_date = self._normalize_stock_list_date(
                        self._pick_first_value(
                            row,
                            (
                                "ipoDate",
                                "上市时间",
                                "上市日期",
                            ),
                        )
                    )
                    if listed_date is None:
                        return ProviderResult(
                            status=ProviderStatus.MISSING_DATA,
                            query_info=query,
                            degrade_reason="BaoStock 个股基础信息缺少上市日期",
                        )
                    return ProviderResult(
                        status=ProviderStatus.OK,
                        data={
                            "code": symbol_6,
                            "total_shares": None,
                            "float_shares": None,
                            "listed_date": listed_date,
                            "source": "baostock",
                        },
                        query_info=query,
                    )
                finally:
                    try:
                        bs.logout()
                    except Exception:
                        logger.debug(
                            "BaoStock 登出失败 | symbol=%s", symbol_6, exc_info=True
                        )
        except Exception as exc:
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query,
                error_message=self._build_error_message(
                    "get_individual_share_info(query_stock_basic)", query, exc
                ),
            )

    def get_daily_bars(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        adjust: str = "hfq",
    ) -> ProviderResult:
        """获取历史日线 OHLCV + 换手率。

        查询顺序：内存缓存 → 磁盘缓存 → 新浪源 → GM fallback。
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
            if cached.available and cached.data is not None and not cached.data.empty:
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
        )
        # 写入磁盘缓存（仅成功或降级时）
        if result.available and result.data is not None and not result.data.empty:
            prepared = self._prepare_daily_bars_df(result.data)
            if not prepared.empty:
                self._persist_daily_bars_to_db(symbol_6, prepared)
                final_result = ProviderResult(
                    status=result.status,
                    data=prepared,
                    query_info=result.query_info,
                    degrade_reason=result.degrade_reason,
                    error_message=result.error_message,
                )
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=final_result)
                try:
                    disk_cache.put_daily_bars(symbol_6, adjust, prepared)
                except Exception:
                    logger.debug(
                        "日线磁盘缓存写入失败 | symbol=%s", symbol_6, exc_info=True
                    )
                return final_result
        return result

    # ------------------------------------------------------------------
    # 分钟线数据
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
    # 北向资金
    # ------------------------------------------------------------------

    def get_northbound_flow(
        self,
        trade_date: str,
    ) -> ProviderResult:
        """获取北向资金净买入历史数据，过滤指定交易日。

        调用 ak.stock_hsgt_hist_em(symbol='北向资金')。
        """
        query = {"provider": self.provider_name, "trade_date": trade_date}
        td_norm = trade_date.replace("/", "-")
        if len(td_norm) == 8 and "-" not in td_norm:
            td_norm = f"{td_norm[:4]}-{td_norm[4:6]}-{td_norm[6:]}"
        cache_key = ("northbound_flow", td_norm)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        try:
            df = self._call_with_retry(ak.stock_hsgt_hist_em, symbol="北向资金")
            if df is None or df.empty:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="akshare 北向资金返回空数据",
                )
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                return result
            # 统一日期格式后过滤
            date_col = df.columns[0]  # 第一列通常为日期
            df[date_col] = df[date_col].astype(str).str.replace("/", "-")
            row = df[df[date_col] == td_norm]
            if row.empty:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason=f"北向资金数据中未找到 {trade_date} 对应行",
                )
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                return result
            result = ProviderResult(
                status=ProviderStatus.OK,
                data=row.reset_index(drop=True),
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
            return result
        except Exception as e:
            return ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_northbound_flow(stock_hsgt_hist_em)",
                    query,
                    e,
                ),
                query_info=query,
            )

    # ------------------------------------------------------------------
    # 龙虎榜
    # ------------------------------------------------------------------

    def get_dragon_tiger(
        self,
        trade_date: str,
    ) -> ProviderResult:
        """获取龙虎榜明细。

        调用 ak.stock_lhb_detail_em(start_date, end_date)。
        日期格式需为 YYYYMMDD。
        查询顺序：内存缓存 → 磁盘缓存 → AkShare API。
        """
        query = {"provider": self.provider_name, "trade_date": trade_date}
        # 将 YYYY-MM-DD 转为 YYYYMMDD
        td_plain = trade_date.replace("-", "")
        cache_key = ("dragon_tiger", td_plain)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        # 磁盘缓存（历史数据不变，TTL 7 天）
        disk_cache = self._get_disk_cache()
        disk_key = f"dragon_tiger_{td_plain}"
        disk_data = disk_cache.get_static(disk_key, ttl_seconds=7 * 24 * 60 * 60)
        if disk_data is not None and isinstance(disk_data, list):
            try:
                df = pd.DataFrame(disk_data)
                if not df.empty:
                    result = ProviderResult(
                        status=ProviderStatus.OK,
                        data=df,
                        query_info={**query, "source": "disk_cache"},
                    )
                    self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                    return result
            except Exception:
                logger.debug(
                    "龙虎榜磁盘缓存反序列化失败 | trade_date=%s",
                    trade_date,
                    exc_info=True,
                )

        if dragon_tiger_breaker.is_open:
            result = ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="龙虎榜接口短时熔断中，跳过 AkShare 请求",
            )
            self._set_cache(cache_key, ttl_seconds=15 * 60, result=result)
            return result

        try:
            df = self._call_with_retry(
                ak.stock_lhb_detail_em,
                start_date=td_plain,
                end_date=td_plain,
            )
            dragon_tiger_breaker.record_success()
            if df is None or df.empty:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason=f"{trade_date} 无龙虎榜数据",
                )
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                return result
            # 写入磁盘缓存
            try:
                disk_cache.put_static(disk_key, df.to_dict(orient="records"))
            except Exception:
                logger.debug(
                    "龙虎榜磁盘缓存写入失败 | trade_date=%s", trade_date, exc_info=True
                )
            result = ProviderResult(
                status=ProviderStatus.OK,
                data=df,
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
            return result
        except Exception as e:
            dragon_tiger_breaker.record_failure()
            return ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_dragon_tiger(stock_lhb_detail_em)",
                    query,
                    e,
                ),
                query_info=query,
            )

    # ------------------------------------------------------------------
    # 公告/新闻
    # ------------------------------------------------------------------

    def get_announcements(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
    ) -> ProviderResult:
        """获取个股公告列表。

        akshare 公告接口功能有限，此处使用 ak.stock_notice_report 尝试获取。
        若接口不稳定，返回 MISSING_DATA 并说明降级原因；
        后续详细公告解析由 event_provider.py 负责。
        """
        symbol_6 = self._to_symbol_6(symbol)
        query = {
            "provider": self.provider_name,
            "symbol": symbol,
            "symbol_6": symbol_6,
            "start_date": start_date,
            "end_date": end_date,
        }
        try:
            df = self._call_with_retry(ak.stock_notice_report, symbol=symbol_6)
            if df is None or df.empty:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="akshare 公告接口返回空数据",
                )
            # 尝试按日期过滤（列名因版本而异，容错处理）
            date_cols = [
                c for c in df.columns if "日期" in str(c) or "date" in str(c).lower()
            ]
            if date_cols:
                dc = date_cols[0]
                df[dc] = df[dc].astype(str)
                df = df[
                    (df[dc] >= start_date.replace("-", ""))
                    & (df[dc] <= end_date.replace("-", ""))
                ]
            return ProviderResult(
                status=ProviderStatus.OK,
                data=df.reset_index(drop=True),
                query_info=query,
            )
        except Exception as e:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason=(
                    f"{self._build_error_message('get_announcements(stock_notice_report)', query, e)} "
                    "| 建议由 event_provider 补充"
                ),
            )

    def get_stock_business_info(self, symbol: str) -> ProviderResult:
        """获取同花顺主营介绍（最小字段规范）。"""
        symbol_6 = self._to_symbol_6(symbol).zfill(6)
        query = {
            "provider": self.provider_name,
            "operation": "stock_zyjs_ths",
            "symbol": symbol,
            "symbol_6": symbol_6,
        }
        cache_key = ("stock_business_info", symbol_6)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        api_func = getattr(ak, "stock_zyjs_ths", None)
        if not callable(api_func):
            result = ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message="ak.stock_zyjs_ths 不可用",
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

        try:
            df = self._call_with_retry(api_func, symbol=symbol_6)
            if df is None or df.empty:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="stock_zyjs_ths 返回空数据",
                )
                self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
                return result

            row = df.iloc[0].to_dict()
            code = self._pick_first_value(
                row,
                ("股票代码", "代码", "证券代码", "symbol", "code"),
            )
            main_business = self._pick_first_value(
                row,
                ("主营业务", "主营", "主营范围"),
            )
            product_type = self._pick_first_value(row, ("产品类型", "业务类型"))
            product_name = self._pick_first_value(row, ("产品名称", "主要产品"))
            business_scope = self._pick_first_value(row, ("经营范围", "经营范围描述"))

            result = ProviderResult(
                status=ProviderStatus.OK,
                data={
                    "股票代码": str(code).strip() if code is not None else symbol_6,
                    "主营业务": None
                    if main_business is None
                    else str(main_business).strip(),
                    "产品类型": None
                    if product_type is None
                    else str(product_type).strip(),
                    "产品名称": None
                    if product_name is None
                    else str(product_name).strip(),
                    "经营范围": None
                    if business_scope is None
                    else str(business_scope).strip(),
                },
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
            return result
        except Exception as e:
            result = ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_stock_business_info(stock_zyjs_ths)", query, e
                ),
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

    def get_ths_sector_map(self) -> ProviderResult:
        """最小 THS 板块映射：symbol→[sectors] / sector→[symbols]。"""
        query = {"provider": self.provider_name, "operation": "ths_sector_map"}
        cache_key = ("ths_sector_map",)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        disk_cache = self._get_disk_cache()
        disk_key = "ths_sector_map_v1"
        disk_data = disk_cache.get_static(disk_key, ttl_seconds=12 * 60 * 60)
        if isinstance(disk_data, dict):
            s2s = disk_data.get("symbol_to_sectors")
            s2m = disk_data.get("sector_to_symbols")
            if isinstance(s2s, dict) and isinstance(s2m, dict) and s2m:
                result = ProviderResult(
                    status=ProviderStatus.OK,
                    data=disk_data,
                    query_info={
                        **query,
                        "source": "disk_cache",
                        "sector_count": len(s2m),
                        "symbol_count": len(s2s),
                    },
                )
                self._set_cache(
                    cache_key,
                    ttl_seconds=self.THS_SECTOR_MAP_TTL_SECONDS,
                    result=result,
                )
                return result

        name_api_func = getattr(ak, "stock_board_concept_name_ths", None)
        if not callable(name_api_func):
            result = ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message="ak.stock_board_concept_name_ths 不可用",
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

        cons_api_func = getattr(ak, "stock_board_concept_cons_ths", None)
        if not callable(cons_api_func):
            result = ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message="ak.stock_board_concept_cons_ths 不可用",
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

        try:
            sector_df = self._call_with_retry(name_api_func)
            if sector_df is None or sector_df.empty:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="stock_board_concept_name_ths 返回空数据",
                )
                self._set_cache(
                    cache_key,
                    ttl_seconds=self.THS_SECTOR_MAP_EMPTY_TTL_SECONDS,
                    result=result,
                )
                return result

            sector_col = self._pick_df_column(
                sector_df,
                ("概念名称", "板块名称", "name", "概念", "symbol"),
            )
            if sector_col is None:
                sector_col = sector_df.columns[0]

            sector_to_symbols: dict[str, list[str]] = {}
            symbol_to_sectors: dict[str, list[str]] = {}
            failed_sectors: list[str] = []
            consecutive_failures = 0
            build_started = time.monotonic()
            terminated_reason: str | None = None

            for raw_sector in sector_df[sector_col].tolist():
                if (
                    time.monotonic() - build_started
                    >= self.THS_SECTOR_MAP_BUILD_TIME_BUDGET_SECONDS
                ):
                    terminated_reason = "THS 板块映射构建达到时间预算，提前终止"
                    break

                sector = str(raw_sector).strip()
                if not sector:
                    continue
                try:
                    cons_df = self._call_with_retry(
                        cons_api_func,
                        symbol=sector,
                    )
                except Exception:
                    failed_sectors.append(sector)
                    consecutive_failures += 1
                    if (
                        consecutive_failures
                        >= self.THS_SECTOR_MAP_CONSECUTIVE_FAILURE_THRESHOLD
                    ):
                        terminated_reason = "THS 板块映射构建连续失败达到阈值，提前终止"
                        break
                    continue

                consecutive_failures = 0

                if cons_df is None or cons_df.empty:
                    continue

                code_col = self._pick_df_column(
                    cons_df,
                    ("代码", "股票代码", "证券代码", "code", "symbol"),
                )
                if code_col is None:
                    code_col = cons_df.columns[0]

                symbols: list[str] = []
                for raw_code in cons_df[code_col].tolist():
                    symbol_6 = self._to_symbol_6(str(raw_code)).zfill(6)
                    if len(symbol_6) != 6 or not symbol_6.isdigit():
                        continue
                    symbols.append(symbol_6)
                    symbol_to_sectors.setdefault(symbol_6, [])
                    if sector not in symbol_to_sectors[symbol_6]:
                        symbol_to_sectors[symbol_6].append(sector)
                if symbols:
                    sector_to_symbols[sector] = list(dict.fromkeys(symbols))

            if not sector_to_symbols:
                reasons = ["未构建出有效 THS 板块映射"]
                if terminated_reason:
                    reasons.append(terminated_reason)
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason=" | ".join(reasons),
                )
                self._set_cache(
                    cache_key,
                    ttl_seconds=self.THS_SECTOR_MAP_EMPTY_TTL_SECONDS,
                    result=result,
                )
                return result

            payload = {
                "symbol_to_sectors": symbol_to_sectors,
                "sector_to_symbols": sector_to_symbols,
            }
            try:
                disk_cache.put_static(disk_key, payload)
            except Exception:
                logger.debug("THS 板块映射磁盘缓存写入失败", exc_info=True)

            status = (
                ProviderStatus.OK
                if (not failed_sectors and terminated_reason is None)
                else ProviderStatus.DEGRADED
            )
            degrade_reasons: list[str] = []
            if failed_sectors:
                degrade_reasons.append(
                    f"部分 THS 板块请求失败，failed_count={len(failed_sectors)}"
                )
            if terminated_reason:
                degrade_reasons.append(terminated_reason)
            result = ProviderResult(
                status=status,
                data=payload,
                query_info={
                    **query,
                    "source": "akshare_ths",
                    "sector_count": len(sector_to_symbols),
                    "symbol_count": len(symbol_to_sectors),
                },
                degrade_reason=(
                    None if not degrade_reasons else " | ".join(degrade_reasons)
                ),
            )
            self._set_cache(
                cache_key,
                ttl_seconds=self.THS_SECTOR_MAP_TTL_SECONDS,
                result=result,
            )
            return result
        except Exception as e:
            result = ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_ths_sector_map(stock_board_concept_name_ths/cons_ths)",
                    query,
                    e,
                ),
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

    def get_ths_sectors_by_symbol(self, symbol: str) -> ProviderResult:
        """symbol -> THS sectors。"""
        symbol_6 = self._to_symbol_6(symbol).zfill(6)
        query = {
            "provider": self.provider_name,
            "operation": "ths_sectors_by_symbol",
            "symbol": symbol,
            "symbol_6": symbol_6,
        }
        map_result = self.get_ths_sector_map()
        if not map_result.available:
            return ProviderResult(
                status=map_result.status,
                query_info=query,
                error_message=map_result.error_message,
                degrade_reason=map_result.degrade_reason,
            )

        symbol_to_sectors = (map_result.data or {}).get("symbol_to_sectors") or {}
        sectors = symbol_to_sectors.get(symbol_6) or []
        if not sectors:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason=f"symbol={symbol_6} 无 THS 板块映射",
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data=sectors,
            query_info=query,
        )

    def get_ths_sector_symbols(self, sector: str) -> ProviderResult:
        """THS sector -> symbols。"""
        query = {
            "provider": self.provider_name,
            "operation": "ths_sector_symbols",
            "sector": sector,
        }
        map_result = self.get_ths_sector_map()
        if not map_result.available:
            return ProviderResult(
                status=map_result.status,
                query_info=query,
                error_message=map_result.error_message,
                degrade_reason=map_result.degrade_reason,
            )

        sector_to_symbols = (map_result.data or {}).get("sector_to_symbols") or {}
        symbols = sector_to_symbols.get(sector) or []
        if not symbols:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason=f"THS 板块 '{sector}' 无成分股",
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data=symbols,
            query_info=query,
        )

    def get_ths_sector_summary(self, sector: str) -> ProviderResult:
        """THS 板块最小摘要信息。"""
        result = self.get_ths_sector_symbols(sector)
        if not result.available:
            return result
        symbols = result.data or []
        return ProviderResult(
            status=ProviderStatus.OK,
            data={
                "sector": sector,
                "symbol_count": len(symbols),
            },
            query_info={**result.query_info, "operation": "ths_sector_summary"},
        )

    def get_management_change(self, symbol: str) -> ProviderResult:
        """获取高管持股变动。"""
        symbol_6 = self._to_symbol_6(symbol).zfill(6)
        query = {
            "provider": self.provider_name,
            "operation": "management_change",
            "symbol": symbol,
            "symbol_6": symbol_6,
        }
        cache_key = ("management_change", symbol_6)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        api_func = getattr(ak, "stock_ggcg_em", None)
        if not callable(api_func):
            result = ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message="ak.stock_ggcg_em 不可用",
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

        try:
            df = self._call_with_retry(api_func, symbol=symbol_6)
            if df is None or df.empty:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="stock_ggcg_em 返回空数据",
                )
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                return result

            result = ProviderResult(
                status=ProviderStatus.OK,
                data=df.reset_index(drop=True),
                query_info={**query, "source": "stock_ggcg_em"},
            )
            self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
            return result
        except Exception as e:
            result = ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_management_change(stock_ggcg_em)", query, e
                ),
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

    def get_shareholder_change(self, symbol: str) -> ProviderResult:
        """获取股东持股变动。"""
        symbol_6 = self._to_symbol_6(symbol).zfill(6)
        query = {
            "provider": self.provider_name,
            "operation": "shareholder_change",
            "symbol": symbol,
            "symbol_6": symbol_6,
        }
        cache_key = ("shareholder_change", symbol_6)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        api_func = getattr(ak, "stock_gdfx_holding_change_em", None)
        if not callable(api_func):
            result = ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message="ak.stock_gdfx_holding_change_em 不可用",
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

        try:
            df = self._call_with_retry(api_func, symbol=symbol_6)
            if df is None or df.empty:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="stock_gdfx_holding_change_em 返回空数据",
                )
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                return result

            result = ProviderResult(
                status=ProviderStatus.OK,
                data=df.reset_index(drop=True),
                query_info={**query, "source": "stock_gdfx_holding_change_em"},
            )
            self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
            return result
        except Exception as e:
            result = ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_shareholder_change(stock_gdfx_holding_change_em)", query, e
                ),
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

    def get_profit_forecast(self, symbol: str, indicator: str) -> ProviderResult:
        """获取盈利预测数据。"""
        symbol_6 = self._to_symbol_6(symbol).zfill(6)
        query = {
            "provider": self.provider_name,
            "operation": "profit_forecast",
            "symbol": symbol,
            "symbol_6": symbol_6,
            "indicator": indicator,
        }
        cache_key = ("profit_forecast", symbol_6, indicator)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        api_func = getattr(ak, "stock_profit_forecast_em", None)
        if not callable(api_func):
            result = ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message="ak.stock_profit_forecast_em 不可用",
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

        try:
            try:
                df = self._call_with_retry(
                    api_func, symbol=symbol_6, indicator=indicator
                )
            except TypeError:
                logger.debug(
                    "get_profit_forecast indicator 参数不兼容，降级为 symbol-only 调用 | symbol=%s indicator=%s",
                    symbol_6,
                    indicator,
                )
                df = self._call_with_retry(api_func, symbol=symbol_6)

            if df is None or df.empty:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="stock_profit_forecast_em 返回空数据",
                )
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                return result

            result = ProviderResult(
                status=ProviderStatus.OK,
                data=df.reset_index(drop=True),
                query_info={**query, "source": "stock_profit_forecast_em"},
            )
            self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
            return result
        except Exception as e:
            result = ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_profit_forecast(stock_profit_forecast_em)", query, e
                ),
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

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

        # GM 前置：优先通过掘金 bridge 获取交易日历
        try:
            gm = _get_gm_provider()
            gm_result = gm.get_trade_calendar(start_date, end_date, exchange)
            if gm_result.available and gm_result.data:
                result = ProviderResult(
                    status=ProviderStatus.OK,
                    data=gm_result.data,
                    query_info={**query, "source": "gm_provider"},
                )
                self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
                logger.info(
                    "get_trade_calendar GM 命中 | count=%d", len(gm_result.data)
                )
                return result
        except Exception as exc:
            logger.debug("get_trade_calendar GM 前置失败，降级 AkShare | err=%s", exc)

        # 尝试磁盘缓存（全量交易日历，TTL 7 天）
        disk_cache = self._get_disk_cache()
        disk_key = f"trade_calendar_{exchange}"
        all_dates_cached = disk_cache.get_static(disk_key, ttl_seconds=7 * 24 * 60 * 60)

        def _norm(d: str) -> str:
            d = d.strip()
            if len(d) == 8 and "-" not in d:
                return f"{d[:4]}-{d[4:6]}-{d[6:]}"
            return d[:10]

        if all_dates_cached is not None:
            sd = _norm(start_date)
            ed = _norm(end_date)
            filtered = [d for d in all_dates_cached if sd <= d <= ed]
            result = ProviderResult(
                status=ProviderStatus.OK,
                data=filtered,
                query_info={**query, "source": "disk_cache"},
            )
            self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
            return result

        try:
            df = self._call_with_retry(ak.tool_trade_date_hist_sina)
            if df is None or df.empty:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="akshare 交易日历返回空数据",
                )
                self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
                return result
            col = df.columns[0]
            dates = df[col].astype(str).tolist()
            dates = [_norm(d) for d in dates]

            # 写入磁盘缓存（全量日历）
            try:
                disk_cache.put_static(disk_key, dates)
            except Exception:
                logger.debug("交易日历磁盘缓存写入失败", exc_info=True)

            sd = _norm(start_date)
            ed = _norm(end_date)
            filtered = [d for d in dates if sd <= d <= ed]
            result = ProviderResult(
                status=ProviderStatus.OK,
                data=filtered,
                query_info=query,
            )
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
                query_info=query,
            )

    # ------------------------------------------------------------------
    # 板块/行业
    # ------------------------------------------------------------------

    def get_sector_stocks(
        self,
        sector: str,
    ) -> ProviderResult:
        """获取板块/行业成分股列表。

        优先使用行业映射缓存/BaoStock 行业分类，失败后降级到概念板块接口。
        """
        query = {"provider": self.provider_name, "sector": sector}
        try:
            industry_result = self.get_industry_board_map()
            if industry_result.available and isinstance(industry_result.data, dict):
                codes = (industry_result.data.get("industry_to_symbols") or {}).get(
                    sector
                ) or []
                if codes:
                    df = pd.DataFrame({"code": list(dict.fromkeys(codes))})
                    return ProviderResult(
                        status=ProviderStatus.OK,
                        data=df,
                        query_info={**query, "source": "industry_board_map"},
                    )
        except Exception as e:
            industry_error = e
        else:
            industry_error = None

        try:
            df = self._call_with_retry(ak.stock_board_concept_cons_em, symbol=sector)
            if df is None or df.empty:
                reason = f"行业/概念板块 '{sector}' 无成分股数据"
                if industry_error is not None:
                    reason = f"{reason} | industry_map_error: {type(industry_error).__name__}: {industry_error}"
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason=reason,
                )
            return ProviderResult(
                status=ProviderStatus.DEGRADED,
                data=df,
                query_info={**query, "source": "stock_board_concept_cons_em"},
                degrade_reason=(
                    "get_sector_stocks 降级成功 | "
                    f"query: {self._format_query(query)} | "
                    + (
                        f"industry_map_error: {type(industry_error).__name__}: {industry_error} | "
                        if industry_error is not None
                        else ""
                    )
                    + "fallback=stock_board_concept_cons_em"
                ),
            )
        except Exception as e2:
            if industry_error is None:
                return ProviderResult(
                    status=ProviderStatus.ERROR,
                    error_message=self._build_error_message(
                        "get_sector_stocks(stock_board_concept_cons_em)", query, e2
                    ),
                    query_info=query,
                )
            return ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=(
                    f"{self._build_error_message('get_sector_stocks(industry_board_map)', query, industry_error)} | "
                    f"fallback_error: {type(e2).__name__}: {e2}"
                ),
                query_info=query,
            )

    # ------------------------------------------------------------------
    # 北向资金标的级持股变动
    # ------------------------------------------------------------------

    def get_stock_money_flow(
        self,
        symbol: str,
        *,
        klt: int = 15,
        lmt: int = 5,
    ) -> ProviderResult:
        """获取个股资金流向 K 线，返回最新一根主力净流入等信息。"""
        symbol_6 = self._to_symbol_6(symbol)
        secid = self._to_eastmoney_secid(symbol_6)
        query = {
            "provider": self.provider_name,
            "symbol": symbol_6,
            "secid": secid,
            "klt": klt,
            "lmt": lmt,
        }
        cache_key = ("stock_money_flow", symbol_6, klt, lmt)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        if stock_money_flow_breaker.is_open:
            result = ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="个股资金流向接口短时熔断中，跳过 Eastmoney 请求",
            )
            self._set_cache(cache_key, ttl_seconds=15 * 60, result=result)
            return result

        try:
            payload = self._eastmoney_get_json(
                "https://push2.eastmoney.com/api/qt/stock/fflow/kline/get",
                params={
                    "secid": secid,
                    "klt": str(klt),
                    "lmt": str(lmt),
                    "fields1": "f1,f2,f3,f7",
                    "fields2": "f51,f52,f53,f54,f55,f56",
                    "ut": "b2884a393a59ad64002292a3e90d46a5",
                },
                referer="https://quote.eastmoney.com/",
            )
            stock_money_flow_breaker.record_success()
            if int(payload.get("rc", 0)) != 0:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info={**query, "rc": payload.get("rc")},
                    degrade_reason=f"Eastmoney 个股资金流向返回 rc={payload.get('rc')}",
                )
                self._set_cache(cache_key, ttl_seconds=15 * 60, result=result)
                return result

            data = payload.get("data") or {}
            klines = data.get("klines") or []
            if not isinstance(klines, list) or not klines:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason=f"{symbol_6} 个股资金流向无可用 kline",
                )
                self._set_cache(cache_key, ttl_seconds=15 * 60, result=result)
                return result

            bars: list[dict[str, Any]] = []
            for item in klines:
                parts = [part.strip() for part in str(item).split(",")]
                if len(parts) < 6:
                    continue
                try:
                    bars.append(
                        {
                            "ts": parts[0],
                            "main_net_inflow": float(parts[1]),
                            "small_net_inflow": float(parts[2]),
                            "medium_net_inflow": float(parts[3]),
                            "large_net_inflow": float(parts[4]),
                            "super_large_net_inflow": float(parts[5]),
                        }
                    )
                except (TypeError, ValueError):
                    continue

            if not bars:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason=f"{symbol_6} 个股资金流向 kline 解析失败",
                )
                self._set_cache(cache_key, ttl_seconds=15 * 60, result=result)
                return result

            latest = bars[-1]
            result = ProviderResult(
                status=ProviderStatus.OK,
                data={
                    "symbol": symbol_6,
                    "name": data.get("name"),
                    "secid": secid,
                    "bars": bars,
                    "latest": latest,
                    "latest_main_net_inflow": latest["main_net_inflow"],
                },
                query_info={
                    **query,
                    "bar_count": len(bars),
                    "source": "eastmoney_fflow",
                },
            )
            self._set_cache(cache_key, ttl_seconds=15 * 60, result=result)
            return result
        except Exception as e:
            stock_money_flow_breaker.record_failure()
            return ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_stock_money_flow(qt/stock/fflow/kline/get)",
                    query,
                    e,
                ),
                query_info=query,
            )

    def get_stock_money_flow_daily(
        self,
        symbol: str,
        *,
        limit: int = 60,
        use_cache: bool = True,
    ) -> ProviderResult:
        """获取个股日频资金流向明细。"""
        symbol_6 = self._to_symbol_6(symbol)
        secid = self._to_eastmoney_secid(symbol_6)
        query = {
            "provider": self.provider_name,
            "operation": "stock_money_flow_daily",
            "symbol": symbol_6,
            "secid": secid,
            "limit": limit,
        }
        cache_key = ("stock_money_flow_daily", symbol_6, limit)
        if use_cache:
            cached = self._get_cache(cache_key)
            if cached is not None:
                return cached

        if p0_stock_money_flow_daily_breaker.is_open:
            result = ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="个股资金流向日频接口短时熔断中，跳过 Eastmoney 请求",
            )
            if use_cache:
                self._set_cache(cache_key, ttl_seconds=60, result=result)
            return result

        try:
            payload = self._eastmoney_get_json(
                "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get",
                params={
                    "secid": secid,
                    "fields1": "f1,f2,f3,f7",
                    "fields2": (
                        "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65"
                    ),
                    "klt": "101",
                    "lmt": str(limit),
                    "ut": "b2884a393a59ad64002292a3e90d46a5",
                },
                referer="https://quote.eastmoney.com/",
            )
            p0_stock_money_flow_daily_breaker.record_success()
            if int(payload.get("rc", 0)) != 0:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info={**query, "rc": payload.get("rc")},
                    degrade_reason=(
                        f"Eastmoney 个股资金流向日频返回 rc={payload.get('rc')}"
                    ),
                )
                if use_cache:
                    self._set_cache(cache_key, ttl_seconds=60, result=result)
                return result

            data = payload.get("data") or {}
            klines = data.get("klines") or []
            if not isinstance(klines, list) or not klines:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason=f"{symbol_6} 个股资金流向日频无可用 kline",
                )
                if use_cache:
                    self._set_cache(cache_key, ttl_seconds=60, result=result)
                return result

            parsed_klines: list[dict[str, Any]] = []
            for item in klines:
                parts = [part.strip() for part in str(item).split(",")]
                if len(parts) < 13:
                    continue
                try:
                    parsed_klines.append(
                        {
                            "trade_date": parts[0],
                            "main_net_inflow": float(parts[1]),
                            "small_net_inflow": float(parts[2]),
                            "mid_net_inflow": float(parts[3]),
                            "large_net_inflow": float(parts[4]),
                            "super_large_net_inflow": float(parts[5]),
                            "main_net_ratio": float(parts[6]),
                            "small_net_ratio": float(parts[7]),
                            "mid_net_ratio": float(parts[8]),
                            "large_net_ratio": float(parts[9]),
                            "super_large_net_ratio": float(parts[10]),
                            "close": float(parts[11]),
                            "pct_change": float(parts[12]),
                            "raw": parts[13:] if len(parts) > 13 else [],
                        }
                    )
                except (TypeError, ValueError):
                    continue

            if not parsed_klines:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason=f"{symbol_6} 个股资金流向日频 kline 解析失败",
                )
                if use_cache:
                    self._set_cache(cache_key, ttl_seconds=60, result=result)
                return result

            result = ProviderResult(
                status=ProviderStatus.OK,
                data={
                    "symbol": symbol_6,
                    "secid": secid,
                    "klines": parsed_klines,
                },
                query_info={
                    **query,
                    "bar_count": len(parsed_klines),
                    "source": "eastmoney_daykline",
                },
            )
            if use_cache:
                self._set_cache(cache_key, ttl_seconds=60, result=result)
            return result
        except Exception as exc:
            p0_stock_money_flow_daily_breaker.record_failure()
            return ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_stock_money_flow_daily(qt/stock/fflow/daykline/get)",
                    query,
                    exc,
                ),
                query_info=query,
            )

    def get_concept_money_flow(
        self,
        *,
        page_size: int = 200,
        use_cache: bool = True,
    ) -> ProviderResult:
        """获取概念板块资金流向概览。"""
        query = {
            "provider": self.provider_name,
            "operation": "concept_money_flow",
            "page_size": page_size,
        }
        cache_key = ("concept_money_flow", page_size)
        if use_cache:
            cached = self._get_cache(cache_key)
            if cached is not None:
                return cached

        if p0_concept_money_flow_breaker.is_open:
            result = ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="概念资金流向接口短时熔断中，跳过 Eastmoney 请求",
            )
            if use_cache:
                self._set_cache(cache_key, ttl_seconds=60, result=result)
            return result

        try:
            payload = self._eastmoney_get_json(
                "https://82.push2.eastmoney.com/api/qt/clist/get",
                params={
                    "fs": "m:90+t:3+f:!50",
                    "fields": (
                        "f12,f13,f14,f62,f184,f66,f69,f72,f75,f78,f81,f84,f87,f124,f1"
                    ),
                    "fid": "f62",
                    "pn": "1",
                    "pz": str(page_size),
                    "po": "1",
                    "np": "1",
                    "fltt": "2",
                    "ut": "bd1d9ddb04089700cf9c27f6f7426281",
                },
                referer="https://quote.eastmoney.com/",
            )
            p0_concept_money_flow_breaker.record_success()
            if int(payload.get("rc", 0)) != 0:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info={**query, "rc": payload.get("rc")},
                    degrade_reason=f"Eastmoney 概念资金流向返回 rc={payload.get('rc')}",
                )
                if use_cache:
                    self._set_cache(cache_key, ttl_seconds=60, result=result)
                return result

            data = payload.get("data") or {}
            rows = data.get("diff") or []
            if not isinstance(rows, list) or not rows:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="概念资金流向无可用数据",
                )
                if use_cache:
                    self._set_cache(cache_key, ttl_seconds=60, result=result)
                return result

            snapshot_ts = datetime.now(_CST).isoformat(timespec="seconds")
            items: list[dict[str, Any]] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                snapshot_value = row.get("f124")
                if snapshot_value is not None and str(snapshot_value).strip():
                    snapshot_ts_value = str(snapshot_value).strip()
                else:
                    snapshot_ts_value = snapshot_ts
                items.append(
                    {
                        "concept_code": row.get("f12"),
                        "concept_name": row.get("f14"),
                        "main_net_inflow": self._safe_float(row.get("f62")),
                        "main_net_ratio": self._safe_float(row.get("f184")),
                        "super_large_net_inflow": self._safe_float(row.get("f66")),
                        "super_large_net_ratio": self._safe_float(row.get("f69")),
                        "large_net_inflow": self._safe_float(row.get("f72")),
                        "large_net_ratio": self._safe_float(row.get("f75")),
                        "mid_net_inflow": self._safe_float(row.get("f78")),
                        "mid_net_ratio": self._safe_float(row.get("f81")),
                        "small_net_inflow": self._safe_float(row.get("f84")),
                        "small_net_ratio": self._safe_float(row.get("f87")),
                        "snapshot_ts": snapshot_ts_value,
                    }
                )

            result = ProviderResult(
                status=ProviderStatus.OK,
                data=items,
                query_info={
                    **query,
                    "source": "eastmoney_clist_get",
                    "row_count": len(items),
                },
            )
            if use_cache:
                self._set_cache(cache_key, ttl_seconds=60, result=result)
            return result
        except Exception as exc:
            p0_concept_money_flow_breaker.record_failure()
            return ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_concept_money_flow(82.push2.eastmoney.com/api/qt/clist/get)",
                    query,
                    exc,
                ),
                query_info=query,
            )

    def get_market_breadth(self, *, use_cache: bool = True) -> ProviderResult:
        """获取市场宽度统计。"""
        query = {
            "provider": self.provider_name,
            "operation": "market_breadth",
        }
        cache_key = ("market_breadth",)
        if use_cache:
            cached = self._get_cache(cache_key)
            if cached is not None:
                return cached

        if p0_market_breadth_breaker.is_open:
            result = ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="市场宽度接口短时熔断中，跳过 Eastmoney 请求",
            )
            if use_cache:
                self._set_cache(cache_key, ttl_seconds=60, result=result)
            return result

        try:
            page_size = 1000
            page_no = 1
            max_pages = 20
            rows: list[dict[str, Any]] = []
            total_count: int | None = None
            while True:
                payload = self._eastmoney_get_json(
                    "https://82.push2.eastmoney.com/api/qt/clist/get",
                    params={
                        "fs": "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048",
                        "fields": "f3,f12",
                        "pn": str(page_no),
                        "pz": str(page_size),
                        "po": "1",
                        "np": "1",
                        "fltt": "2",
                        "fid": "f3",
                        "ut": "bd1d9ddb04089700cf9c27f6f7426281",
                    },
                    referer="https://quote.eastmoney.com/",
                )
                p0_market_breadth_breaker.record_success()
                if int(payload.get("rc", 0)) != 0:
                    result = ProviderResult(
                        status=ProviderStatus.MISSING_DATA,
                        query_info={**query, "rc": payload.get("rc")},
                        degrade_reason=f"Eastmoney 市场宽度返回 rc={payload.get('rc')}",
                    )
                    if use_cache:
                        self._set_cache(cache_key, ttl_seconds=60, result=result)
                    return result

                data = payload.get("data") or {}
                diff = data.get("diff") or []
                if not isinstance(diff, list):
                    diff = []
                if total_count is None:
                    total_value = data.get("total")
                    if isinstance(total_value, int):
                        total_count = total_value
                    else:
                        try:
                            total_count = int(total_value)
                        except (TypeError, ValueError):
                            total_count = None

                for row in diff:
                    if isinstance(row, dict):
                        rows.append(row)

                if total_count is None or len(rows) >= total_count or not diff:
                    break
                if page_no >= max_pages:
                    logger.warning(
                        "get_market_breadth 分页达到上限 | page_no=%s total_count=%s rows=%s",
                        page_no,
                        total_count,
                        len(rows),
                    )
                    break
                page_no += 1

            if not rows:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="市场宽度无可用数据",
                )
                if use_cache:
                    self._set_cache(cache_key, ttl_seconds=60, result=result)
                return result

            advance_count = 0
            decline_count = 0
            flat_count = 0
            limit_up_count = 0
            limit_down_count = 0

            for row in rows:
                pct_change = self._safe_float(row.get("f3"))
                code = str(row.get("f12") or "").strip()
                if pct_change is None:
                    continue
                if pct_change > 0:
                    advance_count += 1
                elif pct_change < 0:
                    decline_count += 1
                else:
                    flat_count += 1

                if code.startswith(("300", "301", "688", "689")):
                    up_threshold = 19.9
                    down_threshold = -19.9
                elif (
                    code.startswith("8")
                    or code.startswith("4")
                    or code.startswith("92")
                ):
                    up_threshold = 29.9
                    down_threshold = -29.9
                else:
                    up_threshold = 9.9
                    down_threshold = -9.9

                if pct_change >= up_threshold:
                    limit_up_count += 1
                if pct_change <= down_threshold:
                    limit_down_count += 1

            result = ProviderResult(
                status=ProviderStatus.OK,
                data={
                    "trade_date": datetime.now(_CST).date().isoformat(),
                    "advance_count": advance_count,
                    "decline_count": decline_count,
                    "flat_count": flat_count,
                    "limit_up_count": limit_up_count,
                    "limit_down_count": limit_down_count,
                    "total_count": len(rows),
                    "snapshot_time": datetime.now(_CST).isoformat(timespec="seconds"),
                },
                query_info={
                    **query,
                    "source": "eastmoney_clist_get",
                    "page_count": page_no,
                    "total_count": len(rows),
                },
            )
            if use_cache:
                self._set_cache(cache_key, ttl_seconds=60, result=result)
            return result
        except Exception as exc:
            p0_market_breadth_breaker.record_failure()
            return ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_market_breadth(82.push2.eastmoney.com/api/qt/clist/get)",
                    query,
                    exc,
                ),
                query_info=query,
            )

    def get_performance_forecast(
        self,
        symbol: str,
        *,
        page_size: int = 20,
        use_cache: bool = True,
    ) -> ProviderResult:
        """获取业绩预告数据。"""
        symbol_6 = self._to_symbol_6(symbol)
        query = {
            "provider": self.provider_name,
            "operation": "performance_forecast",
            "symbol": symbol_6,
            "page_size": page_size,
        }
        cache_key = ("performance_forecast", symbol_6, page_size)
        if use_cache:
            cached = self._get_cache(cache_key)
            if cached is not None:
                return cached

        if p0_datacenter_breaker.is_open:
            result = ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="业绩预告接口短时熔断中，跳过 Eastmoney 请求",
            )
            if use_cache:
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
            return result

        try:
            rows: list[dict[str, Any]] = []
            page_no = 1
            total_count: int | None = None
            while True:
                payload = self._eastmoney_get_json(
                    "https://datacenter-web.eastmoney.com/api/data/v1/get",
                    params={
                        "reportName": "RPT_PUBLIC_OP_NEWPREDICT",
                        "columns": (
                            "SECURITY_CODE,SECURITY_NAME_ABBR,NOTICE_DATE,"
                            "REPORT_DATE,PREDICT_TYPE,PREDICT_FINANCE_CODE,"
                            "PREDICT_FINANCE,PREDICT_AMT_LOWER,PREDICT_AMT_UPPER,"
                            "CHANGE_REASON_EXPLAIN"
                        ),
                        "quoteColumns": "",
                        "filter": f'(SECURITY_CODE="{symbol_6}")',
                        "pageNumber": str(page_no),
                        "pageSize": str(page_size),
                        "sortTypes": "-1",
                        "sortColumns": "NOTICE_DATE",
                        "source": "WEB",
                        "client": "WEB",
                        "v": "1",
                    },
                    referer="https://data.eastmoney.com/",
                )
                p0_datacenter_breaker.record_success()
                if int(payload.get("rc", 0)) != 0:
                    result = ProviderResult(
                        status=ProviderStatus.MISSING_DATA,
                        query_info={**query, "rc": payload.get("rc")},
                        degrade_reason=f"Eastmoney 业绩预告返回 rc={payload.get('rc')}",
                    )
                    if use_cache:
                        self._set_cache(
                            cache_key, ttl_seconds=4 * 60 * 60, result=result
                        )
                    return result

                data = payload.get("result") or {}
                if total_count is None:
                    total_value = data.get("count") or data.get("total")
                    try:
                        total_count = (
                            int(total_value) if total_value is not None else None
                        )
                    except (TypeError, ValueError):
                        total_count = None
                data_rows = data.get("data") or []
                if not isinstance(data_rows, list):
                    data_rows = []
                for row in data_rows:
                    if isinstance(row, dict):
                        rows.append(row)
                if total_count is None or len(rows) >= total_count or not data_rows:
                    break
                page_no += 1

            if not rows:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="业绩预告无可用数据",
                )
                if use_cache:
                    self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                return result

            items: list[dict[str, Any]] = []
            for row in rows:
                items.append(
                    {
                        "symbol": row.get("SECURITY_CODE"),
                        "security_name_abbr": row.get("SECURITY_NAME_ABBR"),
                        "notice_date": row.get("NOTICE_DATE"),
                        "report_date": row.get("REPORT_DATE"),
                        "predict_type": row.get("PREDICT_TYPE"),
                        "predict_finance_code": row.get("PREDICT_FINANCE_CODE"),
                        "predict_finance": row.get("PREDICT_FINANCE"),
                        "predict_amt_lower": row.get("PREDICT_AMT_LOWER"),
                        "predict_amt_upper": row.get("PREDICT_AMT_UPPER"),
                        "change_reason_explain": row.get("CHANGE_REASON_EXPLAIN"),
                    }
                )

            result = ProviderResult(
                status=ProviderStatus.OK,
                data=items,
                query_info={
                    **query,
                    "source": "eastmoney_datacenter_web",
                    "row_count": len(items),
                },
            )
            if use_cache:
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
            return result
        except Exception as exc:
            p0_datacenter_breaker.record_failure()
            return ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_performance_forecast(RPT_PUBLIC_OP_NEWPREDICT)",
                    query,
                    exc,
                ),
                query_info=query,
            )

    def get_report_appointment(
        self,
        *,
        symbol: str | None = None,
        first_appoint_date_from: str | None = None,
        first_appoint_date_to: str | None = None,
        use_cache: bool = True,
    ) -> ProviderResult:
        """获取财报预约数据。"""
        symbol_6 = self._to_symbol_6(symbol) if symbol else None
        if not symbol_6 and not first_appoint_date_from and not first_appoint_date_to:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info={
                    "provider": self.provider_name,
                    "operation": "report_appointment",
                    "symbol": symbol,
                    "first_appoint_date_from": first_appoint_date_from,
                    "first_appoint_date_to": first_appoint_date_to,
                },
                degrade_reason="report_appointment 需要 symbol 或 FIRST_APPOINT_DATE 范围至少一个条件",
            )

        query = {
            "provider": self.provider_name,
            "operation": "report_appointment",
            "symbol": symbol_6,
            "first_appoint_date_from": first_appoint_date_from,
            "first_appoint_date_to": first_appoint_date_to,
        }
        cache_key = (
            "report_appointment",
            symbol_6,
            first_appoint_date_from,
            first_appoint_date_to,
        )
        if use_cache:
            cached = self._get_cache(cache_key)
            if cached is not None:
                return cached

        if p0_datacenter_breaker.is_open:
            result = ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="财报预约接口短时熔断中，跳过 Eastmoney 请求",
            )
            if use_cache:
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
            return result

        try:
            filters: list[str] = []
            if symbol_6:
                filters.append(f'(SECURITY_CODE="{symbol_6}")')
            if first_appoint_date_from:
                filters.append(f"(FIRST_APPOINT_DATE>='{first_appoint_date_from}')")
            if first_appoint_date_to:
                filters.append(f"(FIRST_APPOINT_DATE<='{first_appoint_date_to}')")
            filter_expr = "".join(filters)

            rows: list[dict[str, Any]] = []
            page_no = 1
            page_size = 200
            total_count: int | None = None
            while True:
                payload = self._eastmoney_get_json(
                    "https://datacenter-web.eastmoney.com/api/data/v1/get",
                    params={
                        "reportName": "RPT_PUBLIC_BS_APPOIN",
                        "columns": (
                            "SECURITY_CODE,SECURITY_NAME_ABBR,FIRST_APPOINT_DATE,"
                            "FIRST_CHANGE_DATE,SECOND_CHANGE_DATE,THIRD_CHANGE_DATE,"
                            "ACTUAL_PUBLISH_DATE,IS_PUBLISH,REPORT_DATE"
                        ),
                        "quoteColumns": "",
                        "filter": filter_expr,
                        "pageNumber": str(page_no),
                        "pageSize": str(page_size),
                        "sortTypes": "-1",
                        "sortColumns": "FIRST_APPOINT_DATE",
                        "source": "WEB",
                        "client": "WEB",
                        "v": "1",
                    },
                    referer="https://data.eastmoney.com/",
                )
                p0_datacenter_breaker.record_success()
                if int(payload.get("rc", 0)) != 0:
                    result = ProviderResult(
                        status=ProviderStatus.MISSING_DATA,
                        query_info={**query, "rc": payload.get("rc")},
                        degrade_reason=f"Eastmoney 财报预约返回 rc={payload.get('rc')}",
                    )
                    if use_cache:
                        self._set_cache(
                            cache_key, ttl_seconds=4 * 60 * 60, result=result
                        )
                    return result

                data = payload.get("result") or {}
                if total_count is None:
                    total_value = data.get("count") or data.get("total")
                    try:
                        total_count = (
                            int(total_value) if total_value is not None else None
                        )
                    except (TypeError, ValueError):
                        total_count = None
                data_rows = data.get("data") or []
                if not isinstance(data_rows, list):
                    data_rows = []
                for row in data_rows:
                    if isinstance(row, dict):
                        rows.append(row)
                if total_count is None or len(rows) >= total_count or not data_rows:
                    break
                page_no += 1

            if not rows:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="财报预约无可用数据",
                )
                if use_cache:
                    self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                return result

            items: list[dict[str, Any]] = []
            for row in rows:
                items.append(
                    {
                        "symbol": row.get("SECURITY_CODE"),
                        "security_name_abbr": row.get("SECURITY_NAME_ABBR"),
                        "report_date": row.get("REPORT_DATE"),
                        "first_appoint_date": row.get("FIRST_APPOINT_DATE"),
                        "first_change_date": row.get("FIRST_CHANGE_DATE"),
                        "second_change_date": row.get("SECOND_CHANGE_DATE"),
                        "third_change_date": row.get("THIRD_CHANGE_DATE"),
                        "actual_publish_date": row.get("ACTUAL_PUBLISH_DATE"),
                        "is_publish": row.get("IS_PUBLISH"),
                    }
                )

            result = ProviderResult(
                status=ProviderStatus.OK,
                data=items,
                query_info={
                    **query,
                    "source": "eastmoney_datacenter_web",
                    "row_count": len(items),
                },
            )
            if use_cache:
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
            return result
        except Exception as exc:
            p0_datacenter_breaker.record_failure()
            return ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_report_appointment(RPT_PUBLIC_BS_APPOIN)",
                    query,
                    exc,
                ),
                query_info=query,
            )

    def get_northbound_stock_statistics(
        self,
        trade_date: str,
        indicator: str = "今日排行",
        *,
        skip_cache: bool = False,
    ) -> ProviderResult:
        """获取沪/深股通标的级持股变动数据。

        调用 ak.stock_hsgt_stock_statistics_em(symbol="北向持股")，返回标的级持股市值变化代理值 dict。
        查询顺序：内存缓存 → 磁盘缓存 → AkShare API。

        当 skip_cache=True 时跳过内存缓存和磁盘缓存，直接请求 API，
        用于盘中高频刷新场景（由 intraday 模块自行管理短 TTL 缓存）。
        """
        query = {
            "provider": self.provider_name,
            "trade_date": trade_date,
            "indicator": indicator,
            "akshare_symbol": "北向持股",
            "value_semantics": "northbound_holdings_marketcap_change_proxy",
            "source_unit": "未确认",
            "normalized_unit": "未标准化",
            "normalized_to": None,
        }
        date_compact = trade_date.replace("-", "")
        cache_key = ("northbound_stock_stats_v3", trade_date, indicator)

        def _short_ttl_missing_result(
            *,
            degrade_reason: str,
            stage: str,
            extra_query_info: dict[str, Any] | None = None,
        ) -> ProviderResult:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info={
                    **query,
                    "degrade_stage": stage,
                    **(extra_query_info or {}),
                },
                degrade_reason=degrade_reason,
            )

        if not skip_cache:
            cached = self._get_cache(cache_key)
            if cached is not None:
                return cached

            # 磁盘缓存（历史数据不变，TTL 7 天）
            disk_cache = self._get_disk_cache()
            disk_key = f"northbound_stock_stats_v3_{date_compact}"
            disk_data = disk_cache.get_static(disk_key, ttl_seconds=7 * 24 * 60 * 60)
            if disk_data is not None and isinstance(disk_data, dict):
                result = ProviderResult(
                    status=ProviderStatus.OK,
                    data=disk_data,
                    query_info={
                        **query,
                        "source": "disk_cache",
                        "stock_count": len(disk_data),
                        "degrade_stage": "disk_cache_hit",
                    },
                )
                self._set_cache(cache_key, ttl_seconds=8 * 60 * 60, result=result)
                return result

        if northbound_stock_stats_breaker.is_open:
            result = _short_ttl_missing_result(
                degrade_reason="北向标的级接口短时熔断中，跳过 AkShare 请求",
                stage="circuit_breaker_open",
            )
            if not skip_cache:
                self._set_cache(cache_key, ttl_seconds=15 * 60, result=result)
            return result

        result_data: dict[str, float] = {}
        df: pd.DataFrame | None = None
        try:
            df = self._call_with_retry(
                ak.stock_hsgt_stock_statistics_em,
                symbol="北向持股",
                start_date=date_compact,
                end_date=date_compact,
            )
        except Exception as exc:
            northbound_stock_stats_breaker.record_failure()
            result = _short_ttl_missing_result(
                degrade_reason=(
                    f"AkShare 北向标的级接口异常 | trade_date={trade_date} | "
                    f"{type(exc).__name__}: {exc}"
                ),
                stage="api_exception",
                extra_query_info={
                    "exception_type": type(exc).__name__,
                    "exception_message": str(exc),
                },
            )
            if not skip_cache:
                self._set_cache(cache_key, ttl_seconds=15 * 60, result=result)
            logger.debug(
                "北向标的级数据获取失败 | trade_date=%s", trade_date, exc_info=True
            )
            return result

        if df is None:
            result = _short_ttl_missing_result(
                degrade_reason=f"AkShare 北向标的级接口返回 None | trade_date={trade_date}",
                stage="empty_response",
            )
            if not skip_cache:
                self._set_cache(cache_key, ttl_seconds=15 * 60, result=result)
            return result

        if df.empty:
            result = _short_ttl_missing_result(
                degrade_reason=f"AkShare 北向标的级接口返回空 DataFrame | trade_date={trade_date}",
                stage="empty_dataframe",
                extra_query_info={"rows": 0, "columns": [str(c) for c in df.columns]},
            )
            if not skip_cache:
                self._set_cache(cache_key, ttl_seconds=15 * 60, result=result)
            return result

        code_col = self._pick_df_column(
            df,
            ("股票代码", "SECURITY_CODE", "代码", "code"),
        )
        change_col = self._pick_df_column(
            df,
            (
                "持股市值变化-1日",
                "HOLD_MCAP_CHANGE",
                "HOLD_MARKETCAP_CHG1",
                "ADD_MARKET_CAP",
            ),
        )
        if code_col is None or change_col is None:
            result = _short_ttl_missing_result(
                degrade_reason=(
                    f"AkShare 北向标的级接口列缺失 | trade_date={trade_date} | "
                    f"code_col={code_col} change_col={change_col}"
                ),
                stage="schema_drift",
                extra_query_info={
                    "rows": len(df),
                    "columns": [str(c) for c in df.columns],
                    "required_columns": {
                        "code": ["股票代码", "SECURITY_CODE", "代码", "code"],
                        "change": [
                            "持股市值变化-1日",
                            "HOLD_MCAP_CHANGE",
                            "HOLD_MARKETCAP_CHG1",
                            "ADD_MARKET_CAP",
                        ],
                    },
                },
            )
            if not skip_cache:
                self._set_cache(cache_key, ttl_seconds=15 * 60, result=result)
            return result

        parsed_rows = 0
        for _, row in df.iterrows():
            raw_code = str(row[code_col]).strip()
            digits = "".join(ch for ch in raw_code if ch.isdigit())
            if len(digits) < 6:
                continue
            code = digits[:6].zfill(6)
            val = self._parse_share_value(row[change_col])
            if val is None:
                continue
            parsed_rows += 1
            result_data[code] = val

        northbound_stock_stats_breaker.record_success()

        if not result_data:
            result = _short_ttl_missing_result(
                degrade_reason=(
                    f"AkShare 北向标的级接口解析 0 行有效记录 | trade_date={trade_date}"
                ),
                stage="parsed_zero_rows",
                extra_query_info={
                    "rows": len(df),
                    "columns": [str(c) for c in df.columns],
                    "code_column": str(code_col),
                    "change_column": str(change_col),
                    "parsed_rows": parsed_rows,
                },
            )
            if not skip_cache:
                self._set_cache(cache_key, ttl_seconds=15 * 60, result=result)
            return result

        result = ProviderResult(
            status=ProviderStatus.MISSING_DATA,
            data=result_data,
            query_info={
                **query,
                "stock_count": len(result_data),
                "rows": len(df),
                "code_column": str(code_col),
                "change_column": str(change_col),
                "parsed_rows": parsed_rows,
                "degrade_stage": "semantic_proxy_only",
                "unit_note": "AkShare 北向持股返回的是持股市值变化代理值，未确认原始单位，当前不喂给策略",
            },
            degrade_reason=(
                f"AkShare 北向标的级持股变动仅得到语义代理值，未确认单位/净买入语义 | trade_date={trade_date}"
            ),
        )
        # skip_cache 模式不写 provider 内存缓存，由调用方自行管理短 TTL
        if not skip_cache:
            self._set_cache(cache_key, ttl_seconds=15 * 60, result=result)
        return result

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

    # ------------------------------------------------------------------
    # 龙虎榜标准化输出
    # ------------------------------------------------------------------

    def get_dragon_tiger_standardized(
        self,
        trade_date: str,
    ) -> ProviderResult:
        """获取龙虎榜数据并标准化为 list[dict] 格式。

        每个 dict 包含: symbol, code, name, net_buy, net_buy_amount 等字段。
        """
        raw_result = self.get_dragon_tiger(trade_date)
        if not raw_result.available or raw_result.data is None:
            return raw_result

        df = raw_result.data
        if df.empty:
            return raw_result

        standardized: list[dict[str, Any]] = []
        # 寻找关键列
        code_col = name_col = buy_col = sell_col = net_col = None
        for col in df.columns:
            col_str = str(col)
            if "代码" in col_str or col_str == "code":
                code_col = col
            elif "名称" in col_str or col_str == "name":
                name_col = col
            elif "买入" in col_str and "净" not in col_str:
                buy_col = col
            elif "卖出" in col_str and "净" not in col_str:
                sell_col = col
            elif "净" in col_str and ("买" in col_str or "额" in col_str):
                net_col = col

        if code_col is None:
            return raw_result

        for _, row in df.iterrows():
            code = str(row[code_col]).strip().zfill(6)
            name = str(row[name_col]).strip() if name_col else ""
            buy_amt = (
                float(row[buy_col]) if buy_col and row[buy_col] is not None else 0.0
            )
            sell_amt = (
                float(row[sell_col]) if sell_col and row[sell_col] is not None else 0.0
            )
            if net_col and row[net_col] is not None:
                try:
                    net_buy = float(row[net_col])
                except (ValueError, TypeError):
                    net_buy = buy_amt - sell_amt
            else:
                net_buy = buy_amt - sell_amt
            standardized.append(
                {
                    "symbol": code,
                    "code": code,
                    "name": name,
                    "net_buy": net_buy,
                    "net_buy_amount": net_buy,
                    "buy_amount": buy_amt,
                    "sell_amount": sell_amt,
                }
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data=standardized,
            query_info={
                **raw_result.query_info,
                "standardized_count": len(standardized),
            },
        )

    # ------------------------------------------------------------------
    # 行业板块成分映射（板块龙头扩散策略依赖）
    # ------------------------------------------------------------------

    def get_industry_board_map(self) -> ProviderResult:
        """构建行业板块双向映射：symbol→industry / industry→[symbols]。

        优先使用 BaoStock 证监会行业分类。结果缓存 24 小时。
        返回 data = {"symbol_to_industry": dict, "industry_to_symbols": dict}
        """
        query = {"provider": self.provider_name, "operation": "industry_board_map"}
        cache_key = ("industry_board_map",)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        # 磁盘缓存（TTL 24 小时）
        disk_cache = self._get_disk_cache()
        disk_key = "industry_board_map"
        disk_data = disk_cache.get_static(disk_key, ttl_seconds=24 * 60 * 60)
        if disk_data is not None and isinstance(disk_data, dict):
            s2i = disk_data.get("symbol_to_industry")
            i2s = disk_data.get("industry_to_symbols")
            if s2i and i2s:
                result = ProviderResult(
                    status=ProviderStatus.OK,
                    data=disk_data,
                    query_info={
                        **query,
                        "source": "disk_cache",
                        "board_count": len(i2s),
                        "symbol_count": len(s2i),
                    },
                )
                self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
                return result

        try:
            baostock_data = self._get_industry_board_map_baostock()
            if baostock_data is None:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="BaoStock 行业分类无数据",
                )
            try:
                disk_cache.put_static(disk_key, baostock_data)
            except Exception:
                logger.debug("行业板块映射磁盘缓存写入失败", exc_info=True)
            result = ProviderResult(
                status=ProviderStatus.OK,
                data=baostock_data,
                query_info={
                    **query,
                    "source": "baostock",
                    "board_count": len(baostock_data.get("industry_to_symbols", {})),
                    "symbol_count": len(baostock_data.get("symbol_to_industry", {})),
                },
            )
            self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
            return result
        except Exception as e:
            return ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_industry_board_map(baostock)", query, e
                ),
                query_info=query,
            )

    # ------------------------------------------------------------------
    # 单股静态基础信息（股本缺失回填）
    # ------------------------------------------------------------------

    def get_individual_share_info(self, symbol: str) -> ProviderResult:
        symbol_6 = self._to_symbol_6(symbol).zfill(6)
        query = {
            "provider": self.provider_name,
            "operation": "stock_individual_info_em",
            "symbol": symbol,
            "symbol_6": symbol_6,
        }
        ak_error_message: str | None = None
        total_shares: float | None = None
        float_shares: float | None = None
        listed_date: str | None = None
        listed_date_source: str | None = None
        eastmoney_result: ProviderResult | None = None
        xueqiu_result: ProviderResult | None = None

        eastmoney_result = self._get_individual_share_info_eastmoney(symbol_6)
        if eastmoney_result.status == ProviderStatus.OK and isinstance(
            eastmoney_result.data, dict
        ):
            listed_date = self._normalize_stock_list_date(
                eastmoney_result.data.get("listed_date")
            )
            if listed_date is not None:
                listed_date_source = str(
                    eastmoney_result.data.get("source") or "eastmoney"
                )

        if listed_date is None:
            xueqiu_result = self._get_individual_share_info_xueqiu(symbol_6)
            if xueqiu_result.status == ProviderStatus.OK and isinstance(
                xueqiu_result.data, dict
            ):
                listed_date = self._normalize_stock_list_date(
                    xueqiu_result.data.get("listed_date")
                )
                if listed_date is not None:
                    listed_date_source = str(
                        xueqiu_result.data.get("source") or "xueqiu"
                    )

        try:
            df = self._call_with_retry(ak.stock_individual_info_em, symbol=symbol_6)
            item_map = self._extract_share_info_rows(df)
            if item_map:
                total_raw = self._pick_first_value(
                    item_map,
                    (
                        "总股本",
                        "总股本(股)",
                        "A股总股本",
                        "总股本（股）",
                    ),
                )
                float_raw = self._pick_first_value(
                    item_map,
                    (
                        "流通股",
                        "流通股本",
                        "流通A股",
                        "A股流通股",
                        "流通股（股）",
                    ),
                )
                listed_date_raw = self._pick_first_value(
                    item_map,
                    (
                        "上市时间",
                        "上市日期",
                    ),
                )

                total_shares = self._parse_share_value(total_raw)
                float_shares = self._parse_share_value(float_raw)
                if listed_date is None:
                    listed_date = self._normalize_stock_list_date(listed_date_raw)
                    if listed_date is not None:
                        listed_date_source = self.provider_name
        except Exception as e:
            ak_error_message = self._build_error_message(
                "get_individual_share_info(stock_individual_info_em)", query, e
            )

        baostock_result: ProviderResult | None = None
        if listed_date is None:
            baostock_result = self._get_individual_share_info_baostock(symbol_6)
            if baostock_result.status == ProviderStatus.OK and isinstance(
                baostock_result.data, dict
            ):
                listed_date = self._normalize_stock_list_date(
                    baostock_result.data.get("listed_date")
                )
                if listed_date is not None:
                    listed_date_source = str(
                        baostock_result.data.get("source") or "baostock"
                    )

        if total_shares is None and float_shares is None and listed_date is None:
            if (
                ak_error_message
                and baostock_result is not None
                and baostock_result.status == ProviderStatus.ERROR
            ):
                return ProviderResult(
                    status=ProviderStatus.ERROR,
                    error_message=(
                        f"{ak_error_message} | fallback_baostock="
                        f"{baostock_result.error_message or baostock_result.degrade_reason or 'unknown_error'}"
                    ),
                    query_info=query,
                )
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="未提取到 total_shares/float_shares/listed_date",
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data={
                "code": symbol_6,
                "total_shares": total_shares,
                "float_shares": float_shares,
                "listed_date": listed_date,
                "source": listed_date_source or self.provider_name,
            },
            query_info=query,
        )

    def upsert_security_instrument_shares(self, rows: list[dict[str, Any]]) -> int:
        payload: list[dict[str, Any]] = []
        for row in rows:
            symbol = self._to_symbol_6(
                str(row.get("code") or row.get("symbol") or "")
            ).zfill(6)
            if len(symbol) != 6 or not symbol.isdigit():
                continue

            total_shares = self._parse_share_value(row.get("total_shares"))
            float_shares = self._parse_share_value(row.get("float_shares"))
            listed_date = self._normalize_stock_list_date(row.get("listed_date"))
            if total_shares is None and float_shares is None and listed_date is None:
                continue

            payload.append(
                {
                    "symbol": symbol,
                    "total_shares": total_shares,
                    "float_shares": float_shares,
                    "listed_date": listed_date,
                    "source": str(row.get("source") or self.provider_name),
                }
            )

        if not payload:
            return 0

        db = SessionLocal()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO security_instruments (
                        symbol,
                        total_shares,
                        float_shares,
                        listed_date,
                        source
                    ) VALUES (
                        :symbol,
                        :total_shares,
                        :float_shares,
                        :listed_date,
                        :source
                    )
                    ON CONFLICT (symbol) DO UPDATE SET
                        total_shares = COALESCE(EXCLUDED.total_shares, security_instruments.total_shares),
                        float_shares = COALESCE(EXCLUDED.float_shares, security_instruments.float_shares),
                        listed_date = COALESCE(EXCLUDED.listed_date, security_instruments.listed_date),
                        source = COALESCE(EXCLUDED.source, security_instruments.source),
                        cached_at = NOW(),
                        updated_at = NOW()
                    """
                ),
                payload,
            )
            db.commit()
            return len(payload)
        except Exception:
            db.rollback()
            logger.warning("security_instruments 股本回填落库失败", exc_info=True)
            return 0
        finally:
            db.close()

    def backfill_missing_share_fields(self, limit: int = 30) -> dict[str, Any]:
        hard_limit = max(1, min(int(limit), 200))
        summary: dict[str, Any] = {
            "requested_limit": int(limit),
            "hard_limit": hard_limit,
            "candidates": 0,
            "processed": 0,
            "updated": 0,
            "missing_data": 0,
            "failed": 0,
            "errors": [],
        }

        db = SessionLocal()
        try:
            rows = db.execute(
                text(
                    """
                    SELECT symbol
                    FROM security_instruments
                    WHERE total_shares IS NULL
                       OR float_shares IS NULL
                       OR listed_date IS NULL
                    ORDER BY updated_at ASC
                    LIMIT :limit
                    """
                ),
                {"limit": hard_limit},
            ).mappings()
            symbols = [str(row.get("symbol") or "").strip() for row in rows]
        except Exception:
            db.rollback()
            summary["errors"].append("query_missing_symbols_failed")
            return summary
        finally:
            db.close()

        symbols = [s for s in symbols if s]
        summary["candidates"] = len(symbols)
        if not symbols:
            return summary

        upsert_rows: list[dict[str, Any]] = []
        for symbol in symbols:
            result = self.get_individual_share_info(symbol)
            summary["processed"] += 1
            if result.status == ProviderStatus.OK and isinstance(result.data, dict):
                upsert_rows.append(result.data)
            elif result.status == ProviderStatus.MISSING_DATA:
                summary["missing_data"] += 1
            else:
                summary["failed"] += 1
                message = (
                    result.error_message or result.degrade_reason or "unknown_error"
                )
                summary["errors"].append(f"{symbol}: {message}")
            time.sleep(0.25)

        summary["updated"] = self.upsert_security_instrument_shares(upsert_rows)
        if len(summary["errors"]) > 10:
            summary["errors"] = summary["errors"][:10]
            summary["errors_truncated"] = True
        return summary

    @staticmethod
    def _get_industry_board_map_baostock() -> dict[str, Any] | None:
        """通过 BaoStock query_stock_industry 构建行业板块映射（降级路径）。"""
        import baostock as bs

        lg = bs.login()
        if lg.error_code != "0":
            return None
        try:
            rs = bs.query_stock_industry()
            symbol_to_industry: dict[str, str] = {}
            industry_to_symbols: dict[str, list[str]] = {}
            while rs.error_code == "0" and rs.next():
                row = rs.get_row_data()
                # row: [updateDate, code(sh.600000), code_name, industry, classification]
                raw_code = row[1]  # sh.600000
                industry = row[3]  # J66货币金融服务
                # 转为 6 位代码
                code = (
                    raw_code.split(".")[-1].strip().zfill(6)
                    if "." in raw_code
                    else raw_code.strip().zfill(6)
                )
                if not code or len(code) < 6:
                    continue
                symbol_to_industry[code] = industry
                industry_to_symbols.setdefault(industry, []).append(code)

            if not symbol_to_industry:
                return None
            return {
                "symbol_to_industry": symbol_to_industry,
                "industry_to_symbols": industry_to_symbols,
            }
        finally:
            bs.logout()

    # ------------------------------------------------------------------
    # 全量 A 股列表（回测粗筛辅助）
    # ------------------------------------------------------------------

    def get_stock_list(self) -> ProviderResult:
        """获取全部 A 股列表（含代码、名称等基础信息）。

        查询顺序：内存缓存 → 磁盘缓存 → AkShare API。
        """
        query = {"provider": self.provider_name}
        cache_key = ("stock_list",)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        # GM 前置：优先通过掘金 bridge 获取 A 股列表
        try:
            gm = _get_gm_provider()
            gm_result = gm.get_stock_list()
            if (
                gm_result.available
                and gm_result.data is not None
                and not gm_result.data.empty
            ):
                prepared_df = self._enrich_stock_list_from_db(gm_result.data)
                self._persist_stock_list_to_security_instruments(
                    prepared_df,
                    source=str(gm_result.query_info.get("source") or "gm_provider"),
                )
                result = ProviderResult(
                    status=ProviderStatus.OK,
                    data=prepared_df,
                    query_info={**query, "source": "gm_provider"},
                )
                self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
                try:
                    self._get_disk_cache().put_static(
                        "stock_list", prepared_df.to_dict(orient="records")
                    )
                except Exception:
                    logger.debug("股票列表磁盘缓存写入失败", exc_info=True)
                logger.info("get_stock_list GM 命中 | rows=%d", len(prepared_df))
                return result
        except Exception as exc:
            logger.debug("get_stock_list GM 前置失败，降级 AkShare | err=%s", exc)

        # 尝试磁盘缓存（TTL 24 小时）
        disk_cache = self._get_disk_cache()
        disk_data = disk_cache.get_static("stock_list", ttl_seconds=24 * 60 * 60)
        if disk_data is not None:
            try:
                df = self._enrich_stock_list_from_db(pd.DataFrame(disk_data))
                if not df.empty:
                    self._persist_stock_list_to_security_instruments(
                        df,
                        source="stock_list_disk_cache",
                    )
                    result = ProviderResult(
                        status=ProviderStatus.OK,
                        data=df,
                        query_info={**query, "source": "disk_cache"},
                    )
                    self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
                    try:
                        disk_cache.put_static(
                            "stock_list", df.to_dict(orient="records")
                        )
                    except Exception:
                        logger.debug("股票列表磁盘缓存写入失败", exc_info=True)
                    return result
            except Exception:
                logger.debug("股票列表磁盘缓存反序列化失败", exc_info=True)

        try:
            df = self._call_with_retry(ak.stock_info_a_code_name)
            if df is None or df.empty:
                raise ValueError("stock_info_a_code_name 返回空")
            df = self._enrich_stock_list_from_db(df)
            self._persist_stock_list_to_security_instruments(df, source="akshare")
            result = ProviderResult(
                status=ProviderStatus.OK,
                data=df,
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
            # 写入磁盘缓存
            try:
                disk_cache.put_static("stock_list", df.to_dict(orient="records"))
            except Exception:
                logger.debug("股票列表磁盘缓存写入失败", exc_info=True)
            return result
        except Exception as e:
            result = ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_stock_list(stock_info_a_code_name)", query, e
                ),
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
            return result

    # ------------------------------------------------------------------
    # P1-1: daily_basic 估值补源
    # ------------------------------------------------------------------

    def get_daily_basic_batch(
        self,
        symbols: list[str],
        *,
        trade_date: date | None = None,
        use_cache: bool = True,
    ) -> ProviderResult:
        """批量获取 daily_basic 估值快照（PE/PB/PS/股本）。

        路由顺序：
        1. DB 缓存（daily_basic_snapshots，当日已有则命中返回）
        2. 主链路：东财 ulist（f9=PE动态, f23=PB），写 DB 缓存
        3. 补充链路（低频）：雪球 Screener（pe_ttm/pb/ps_ttm/股本），写 DB 缓存
        任一来源成功即返回 OK；全失败返回 MISSING_DATA。

        所有字段 hard_filter_ready=False，仅作辅助信号。
        """
        query: dict[str, Any] = {
            "provider": self.provider_name,
            "operation": "get_daily_basic_batch",
            "symbols": symbols,
            "trade_date": str(trade_date) if trade_date else "latest",
        }
        if not symbols:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data={},
                query_info=query,
                degrade_reason="symbols 为空",
            )

        today = trade_date or datetime.now(_CST).date()
        result_map: dict[str, dict[str, Any]] = {}

        # 1. 查 DB 缓存
        if use_cache:
            try:
                with SessionLocal() as db:
                    from app.db.models import DailyBasicSnapshot

                    rows = (
                        db.query(DailyBasicSnapshot)
                        .filter(
                            DailyBasicSnapshot.trade_date == today,
                            DailyBasicSnapshot.symbol.in_(symbols),
                        )
                        .all()
                    )
                    for row in rows:
                        result_map[row.symbol] = {
                            "pe_ttm": row.pe_ttm,
                            "pb": row.pb,
                            "ps_ttm": row.ps_ttm,
                            "total_shares": row.total_shares,
                            "float_shares": row.float_shares,
                            "source": row.source,
                        }
            except Exception:
                logger.debug("get_daily_basic_batch DB 缓存查询失败", exc_info=True)

        missing = [s for s in symbols if s not in result_map]
        if not missing:
            return ProviderResult(
                status=ProviderStatus.OK,
                data=result_map,
                query_info={**query, "source": "db_cache"},
            )

        # 2. 主链路：东财 ulist（f9/f23）
        if not p1_daily_basic_breaker.is_open:
            try:
                from app.services.data.eastmoney_realtime_provider import (
                    EastmoneyRealtimeProvider,
                )

                em_provider = EastmoneyRealtimeProvider()
                snapshots = em_provider.batch_get_quote_snapshots(missing)
                if snapshots:
                    p1_daily_basic_breaker.record_success()
                    rows_to_write: list[dict[str, Any]] = []
                    for sym, snap in snapshots.items():
                        pe_val = snap.get("pe")
                        pb_val = snap.get("pb")
                        entry: dict[str, Any] = {
                            "pe_ttm": pe_val,
                            "pb": pb_val,
                            "ps_ttm": None,
                            "total_shares": None,
                            "float_shares": None,
                            "source": "eastmoney_ulist",
                        }
                        if sym not in result_map:
                            result_map[sym] = entry
                        rows_to_write.append({**entry, "symbol": sym, "trade_date": today})
                    # 写 DB 缓存
                    try:
                        with SessionLocal() as db:
                            from app.db.models import DailyBasicSnapshot

                            for row in rows_to_write:
                                existing = (
                                    db.query(DailyBasicSnapshot)
                                    .filter(
                                        DailyBasicSnapshot.symbol == row["symbol"],
                                        DailyBasicSnapshot.trade_date == row["trade_date"],
                                    )
                                    .first()
                                )
                                if existing is None:
                                    db.add(
                                        DailyBasicSnapshot(
                                            symbol=row["symbol"],
                                            trade_date=row["trade_date"],
                                            pe_ttm=row.get("pe_ttm"),
                                            pb=row.get("pb"),
                                            ps_ttm=row.get("ps_ttm"),
                                            total_shares=row.get("total_shares"),
                                            float_shares=row.get("float_shares"),
                                            source=row.get("source", "eastmoney_ulist"),
                                        )
                                    )
                                else:
                                    if existing.pe_ttm is None and row.get("pe_ttm") is not None:
                                        existing.pe_ttm = row["pe_ttm"]
                                    if existing.pb is None and row.get("pb") is not None:
                                        existing.pb = row["pb"]
                            db.commit()
                    except Exception:
                        logger.debug("get_daily_basic_batch 东财写 DB 失败", exc_info=True)
                else:
                    p1_daily_basic_breaker.record_failure()
            except Exception:
                logger.debug("get_daily_basic_batch 东财 ulist 失败", exc_info=True)
                p1_daily_basic_breaker.record_failure()

        # 3. 补充链路（低频）：雪球 Screener
        still_missing = [s for s in missing if s not in result_map]
        xueqiu_provider = self._get_xueqiu_provider()
        if still_missing and xueqiu_provider is not None:
            try:
                xq_result = xueqiu_provider.get_screener_share_records(
                    page_size=50,
                    max_pages=2,
                    sleep_seconds=2.0,
                )
                if xq_result.status == ProviderStatus.OK and isinstance(
                    xq_result.data, dict
                ):
                    xq_records: list[dict[str, Any]] = xq_result.data.get("records", [])
                    xq_by_symbol = {r["symbol"]: r for r in xq_records if r.get("symbol")}
                    rows_to_write_xq: list[dict[str, Any]] = []
                    for sym in still_missing:
                        xq_rec = xq_by_symbol.get(sym)
                        if not xq_rec:
                            continue
                        entry = {
                            "pe_ttm": xq_rec.get("pe_ttm"),
                            "pb": xq_rec.get("pb"),
                            "ps_ttm": xq_rec.get("ps_ttm"),
                            "total_shares": xq_rec.get("total_shares"),
                            "float_shares": xq_rec.get("float_shares"),
                            "source": "xueqiu_screener",
                        }
                        result_map[sym] = entry
                        rows_to_write_xq.append({**entry, "symbol": sym, "trade_date": today})
                    # 写 DB 缓存
                    try:
                        with SessionLocal() as db:
                            from app.db.models import DailyBasicSnapshot

                            for row in rows_to_write_xq:
                                existing = (
                                    db.query(DailyBasicSnapshot)
                                    .filter(
                                        DailyBasicSnapshot.symbol == row["symbol"],
                                        DailyBasicSnapshot.trade_date == row["trade_date"],
                                    )
                                    .first()
                                )
                                if existing is None:
                                    db.add(
                                        DailyBasicSnapshot(
                                            symbol=row["symbol"],
                                            trade_date=row["trade_date"],
                                            pe_ttm=row.get("pe_ttm"),
                                            pb=row.get("pb"),
                                            ps_ttm=row.get("ps_ttm"),
                                            total_shares=row.get("total_shares"),
                                            float_shares=row.get("float_shares"),
                                            source=row.get("source", "xueqiu_screener"),
                                        )
                                    )
                                else:
                                    for fld in ("pe_ttm", "pb", "ps_ttm", "total_shares", "float_shares"):
                                        if getattr(existing, fld) is None and row.get(fld) is not None:
                                            setattr(existing, fld, row[fld])
                            db.commit()
                    except Exception:
                        logger.debug("get_daily_basic_batch 雪球写 DB 失败", exc_info=True)
            except Exception:
                logger.debug("get_daily_basic_batch 雪球 Screener 失败", exc_info=True)

        if not result_map:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data={},
                query_info=query,
                degrade_reason="东财 ulist 和雪球 Screener 均未返回有效 daily_basic 数据",
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data=result_map,
            query_info=query,
        )

    def _get_xueqiu_provider(self) -> XueqiuProvider | None:
        if self._xueqiu_provider is None:
            try:
                self._xueqiu_provider = XueqiuProvider()
            except Exception:
                logger.debug("XueqiuProvider 初始化失败", exc_info=True)
                return None
        return self._xueqiu_provider
