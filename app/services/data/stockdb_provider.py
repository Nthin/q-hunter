"""StockDB provider：通过 gmtrade_bridge 只读代理补强本地历史行情与基础字段。"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from typing import Any

import pandas as pd

from app.core.config import settings
from app.services.bridge_adapter import BridgeAdapter
from app.services.data.provider_base import ProviderResult, ProviderStatus

logger = logging.getLogger("data.stockdb_provider")

_SUPPORTED_DAILY_ADJUSTS = {"", "qfq", "fwd", "front"}


def _make_bridge() -> BridgeAdapter:
    return BridgeAdapter(
        base_url=settings.gmtrade_bridge_base_url,
        bearer_token=settings.gmtrade_bridge_bearer_token,
        account_id=settings.gmtrade_bridge_account_id,
    )


def _is_enabled() -> bool:
    return settings.stockdb_enabled and bool(settings.gmtrade_bridge_base_url)


def _normalize_symbol(symbol: Any) -> str:
    text = str(symbol or "").strip()
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) >= 6:
        return digits[-6:]
    return text[-6:].zfill(6)


def _normalize_date(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if not text or text.lower() in {"none", "nan", "nat"}:
        return None
    text = text.replace("/", "-")
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    return text[:10]


def _compact_date(value: Any) -> str:
    normalized = _normalize_date(value)
    return str(normalized or value or "").replace("-", "")[:8]


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if not text or text.lower() in {"none", "nan", "null", "--", "-"}:
            return None
        if text.endswith("%"):
            text = text[:-1]
        value = text
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalize_turnover_rate(value: Any) -> float | None:
    """StockDB 换手率始终是百分数，需转为 q-hunter 的小数比例契约。"""
    turnover_rate = _to_float(value)
    if turnover_rate is None:
        return None
    return turnover_rate / 100


def _extract_rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        for key in ("items", "data", "rows", "values", "vals"):
            value = payload.get(key)
            if isinstance(value, list):
                return [row for row in value if isinstance(row, dict)]
            if isinstance(value, dict):
                nested = _extract_rows(value)
                if nested:
                    return nested
    return []


class StockDBProvider:
    """StockDB HTTP 代理 provider。"""

    provider_name = "stockdb"

    def __init__(self) -> None:
        self._bridge: BridgeAdapter | None = None

    def _get_bridge(self) -> BridgeAdapter:
        if self._bridge is None:
            self._bridge = _make_bridge()
        return self._bridge

    def _unavailable(self, operation: str, reason: str | None = None) -> ProviderResult:
        return ProviderResult(
            status=ProviderStatus.UNAVAILABLE,
            query_info={"provider": self.provider_name, "operation": operation},
            degrade_reason=reason or "StockDB 未启用或 bridge 未配置",
        )

    def get_daily_bars(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        adjust: str = "qfq",
    ) -> ProviderResult:
        query = {
            "provider": self.provider_name,
            "operation": "get_daily_bars",
            "symbol": symbol,
            "start_date": start_date,
            "end_date": end_date,
            "adjust": adjust,
        }
        if not _is_enabled() or not settings.stockdb_daily_fallback_enabled:
            return self._unavailable("get_daily_bars")
        if str(adjust or "").strip().lower() not in _SUPPORTED_DAILY_ADJUSTS:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                degrade_reason="StockDB 日线仅按前复权口径接入，非前复权请求不作为价格 fallback",
            )

        symbol_6 = _normalize_symbol(symbol)
        try:
            payload = self._get_bridge().get_stockdb_daily_bars(
                symbol=symbol_6,
                start_date=_compact_date(start_date),
                end_date=_compact_date(end_date),
                timeout=settings.stockdb_bridge_timeout,
            )
            if payload is None:
                status = self._get_bridge().last_error_status_code
                return ProviderResult(
                    status=ProviderStatus.UNAVAILABLE
                    if status == 503
                    else ProviderStatus.ERROR,
                    query_info=query,
                    error_message="stockdb get_daily_bars: bridge 返回 None",
                )
            rows = _extract_rows(payload)
            if not rows:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="stockdb get_daily_bars: 无数据",
                )
            df = self._rows_to_daily_df(rows, symbol_6)
            if df.empty:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="stockdb get_daily_bars: 转换后为空",
                )
            return ProviderResult(
                status=ProviderStatus.OK,
                data=df,
                query_info={
                    **query,
                    "source": self.provider_name,
                    "rows": len(df),
                    "actual_adjust": "qfq",
                },
            )
        except Exception as exc:
            logger.debug("stockdb get_daily_bars 失败: %s", exc)
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query,
                error_message=f"stockdb get_daily_bars 异常: {exc}",
            )

    def get_share_info(self, symbol: str, trade_date: str) -> ProviderResult:
        query = {
            "provider": self.provider_name,
            "operation": "get_share_info",
            "symbol": symbol,
            "trade_date": trade_date,
        }
        if not _is_enabled() or not settings.stockdb_share_info_enabled:
            return self._unavailable("get_share_info")

        symbol_6 = _normalize_symbol(symbol)
        try:
            payload = self._get_bridge().get_stockdb_share_info(
                symbol=symbol_6,
                trade_date=_compact_date(trade_date),
                timeout=settings.stockdb_bridge_timeout,
            )
            if payload is None:
                status = self._get_bridge().last_error_status_code
                return ProviderResult(
                    status=ProviderStatus.UNAVAILABLE
                    if status == 503
                    else ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="stockdb get_share_info: 无数据或不可用",
                )
            row = payload if isinstance(payload, dict) else None
            if not row:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="stockdb get_share_info: 返回结构为空",
                )
            data = self._row_to_share_info(row, symbol_6)
            if not any(
                data.get(key) is not None
                for key in ("total_shares", "float_shares", "pe_ttm", "pb")
            ):
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="stockdb get_share_info: 未提取到有效字段",
                )
            return ProviderResult(
                status=ProviderStatus.OK,
                data=data,
                query_info={**query, "source": self.provider_name},
            )
        except Exception as exc:
            logger.debug("stockdb get_share_info 失败: %s", exc)
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query,
                error_message=f"stockdb get_share_info 异常: {exc}",
            )

    def batch_get_share_info(
        self, symbols: list[str], trade_date: str
    ) -> dict[str, dict[str, Any]]:
        symbol_list = list(dict.fromkeys(_normalize_symbol(symbol) for symbol in symbols))
        if not symbol_list:
            return {}

        def fetch_one(symbol: str) -> tuple[str, dict[str, Any] | None]:
            provider = StockDBProvider()
            result = provider.get_share_info(symbol, trade_date)
            if result.status == ProviderStatus.OK and isinstance(result.data, dict):
                return symbol, result.data
            return symbol, None

        results: dict[str, dict[str, Any]] = {}
        max_workers = max(1, min(4, len(symbol_list)))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_map = {
                executor.submit(fetch_one, symbol): symbol for symbol in symbol_list
            }
            for future in as_completed(future_map):
                try:
                    symbol, data = future.result()
                except Exception:
                    logger.debug("stockdb batch_get_share_info 单票失败", exc_info=True)
                    continue
                if data is not None:
                    results[symbol] = data
        return results

    @staticmethod
    def _rows_to_daily_df(rows: list[dict[str, Any]], symbol: str) -> pd.DataFrame:
        items: list[dict[str, Any]] = []
        for row in rows:
            trade_date = _normalize_date(row.get("date") or row.get("trade_date"))
            if not trade_date:
                continue
            close = _to_float(row.get("close"))
            pre_close = _to_float(row.get("pre_close"))
            change = _to_float(row.get("change"))
            if change is None and close is not None and pre_close is not None:
                change = close - pre_close
            items.append(
                {
                    "date": trade_date,
                    "symbol": _normalize_symbol(row.get("code") or symbol),
                    "open": _to_float(row.get("open")),
                    "high": _to_float(row.get("high")),
                    "low": _to_float(row.get("low")),
                    "close": close,
                    "pre_close": pre_close,
                    "volume": _to_float(row.get("volume")),
                    "amount": _to_float(row.get("amount")),
                    "turnover_rate": _normalize_turnover_rate(
                        row.get("turnover_rate", row.get("turnover"))
                    ),
                    "amplitude": _to_float(row.get("amplitude")),
                    "pct_change": _to_float(row.get("pct_change", row.get("pct_chg"))),
                    "change": change,
                    "__bt_date_key": trade_date,
                }
            )
        if not items:
            return pd.DataFrame()
        return pd.DataFrame(items).sort_values("date").reset_index(drop=True)

    @staticmethod
    def _row_to_share_info(row: dict[str, Any], symbol: str) -> dict[str, Any]:
        return {
            "symbol": _normalize_symbol(row.get("symbol") or row.get("code") or symbol),
            "code": _normalize_symbol(row.get("symbol") or row.get("code") or symbol),
            "trade_date": _normalize_date(row.get("trade_date") or row.get("date")),
            "total_shares": _to_float(row.get("total_shares", row.get("total_share"))),
            "float_shares": _to_float(row.get("float_shares", row.get("float_share"))),
            "pe_ttm": _to_float(row.get("pe_ttm")),
            "pb": _to_float(row.get("pb")),
            "total_mv": _to_float(row.get("total_mv")),
            "float_mv": _to_float(row.get("float_mv")),
            "is_st": row.get("is_st"),
            "pre_close": _to_float(row.get("pre_close")),
            "source": "stockdb",
        }
