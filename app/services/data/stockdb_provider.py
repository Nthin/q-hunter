"""StockDB provider：通过 gmtrade_bridge 只读代理补强本地历史行情与基础字段。"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.config import settings
from app.services.bridge_adapter import BridgeAdapter
from app.services.data.provider_base import ProviderResult, ProviderStatus

logger = logging.getLogger("data.stockdb_provider")
_CST = ZoneInfo("Asia/Shanghai")

# 底层日k 自 2026-07-01 起为原始未复权；仅接受 none/raw 口径请求。
_SUPPORTED_DAILY_ADJUSTS = {"", "none", "raw", "n", "no", "unadjusted"}

# StockDB 原生服务可能出现“端口可达但查询超时”；一次明确 503 后立即冷却，
# 防止日级任务和缓存任务继续排队放大故障。冷却结束仅允许一个半开探针。
_STOCKDB_CIRCUIT_LOCK = threading.Lock()
_STOCKDB_CIRCUIT_OPEN_UNTIL = 0.0
_STOCKDB_CIRCUIT_HALF_OPEN_IN_FLIGHT = False


def _stockdb_circuit_cooldown_seconds() -> float:
    return max(1.0, float(settings.stockdb_circuit_breaker_cooldown_seconds))


def _begin_stockdb_request() -> tuple[bool, bool, float]:
    """返回 (允许请求, 是否半开探针, 剩余冷却秒数)。"""
    global _STOCKDB_CIRCUIT_HALF_OPEN_IN_FLIGHT

    now = time.monotonic()
    with _STOCKDB_CIRCUIT_LOCK:
        if _STOCKDB_CIRCUIT_OPEN_UNTIL > now:
            return False, False, _STOCKDB_CIRCUIT_OPEN_UNTIL - now
        if _STOCKDB_CIRCUIT_OPEN_UNTIL > 0:
            if _STOCKDB_CIRCUIT_HALF_OPEN_IN_FLIGHT:
                return False, False, 1.0
            _STOCKDB_CIRCUIT_HALF_OPEN_IN_FLIGHT = True
            return True, True, 0.0
        return True, False, 0.0


def _finish_stockdb_request(
    *,
    half_open_probe: bool,
    status_code: int | None,
) -> None:
    """503 打开熔断；半开探针只要不再返回 503 即恢复关闭态。"""
    global _STOCKDB_CIRCUIT_HALF_OPEN_IN_FLIGHT
    global _STOCKDB_CIRCUIT_OPEN_UNTIL

    now = time.monotonic()
    with _STOCKDB_CIRCUIT_LOCK:
        if status_code == 503:
            was_open = _STOCKDB_CIRCUIT_OPEN_UNTIL > now
            _STOCKDB_CIRCUIT_OPEN_UNTIL = (
                now + _stockdb_circuit_cooldown_seconds()
            )
            _STOCKDB_CIRCUIT_HALF_OPEN_IN_FLIGHT = False
            if not was_open:
                logger.warning(
                    "StockDB 503 熔断已打开 | cooldown_seconds=%s",
                    settings.stockdb_circuit_breaker_cooldown_seconds,
                )
            return
        if half_open_probe:
            _STOCKDB_CIRCUIT_OPEN_UNTIL = 0.0
            _STOCKDB_CIRCUIT_HALF_OPEN_IN_FLIGHT = False
            logger.info("StockDB 半开探针恢复，熔断已关闭")


def _circuit_unavailable_result(
    query: dict[str, Any], retry_after_seconds: float
) -> ProviderResult:
    return ProviderResult(
        status=ProviderStatus.UNAVAILABLE,
        query_info={
            **query,
            "circuit_open": True,
            "retry_after_seconds": round(max(0.0, retry_after_seconds), 3),
        },
        degrade_reason="StockDB 503 冷却熔断中，本次跳过 bridge 请求",
    )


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
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) >= 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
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


def _metric_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _metric_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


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


def _payload_meta(payload: Any) -> dict[str, Any]:
    """从 bridge 响应提取元数据；旧 bridge 仅返回列表时默认 actual_adjust=none。"""
    if isinstance(payload, dict):
        return {
            "source": payload.get("source") or "stockdb",
            "actual_adjust": payload.get("actual_adjust") or "none",
            "start_date": payload.get("start_date"),
            "end_date": payload.get("end_date"),
            "rows": payload.get("rows"),
            "data_asof_date": payload.get("data_asof_date"),
            "frequency": payload.get("frequency"),
            "lane": payload.get("lane"),
            "bar_time_semantics": payload.get("bar_time_semantics"),
        }
    return {
        "source": "stockdb",
        "actual_adjust": "none",
    }


class StockDBProvider:
    """StockDB HTTP 代理 provider。"""

    provider_name = "stockdb"

    def __init__(self) -> None:
        self._bridge: BridgeAdapter | None = None
        self.last_batch_metrics: dict[str, Any] | None = None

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
        adjust: str = "none",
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
                degrade_reason=(
                    "StockDB 日线仅暴露原始未复权 OHLCV；非 none/raw 价格请求不伪造 qfq/hfq"
                ),
            )

        allowed, half_open_probe, retry_after = _begin_stockdb_request()
        if not allowed:
            return _circuit_unavailable_result(query, retry_after)

        symbol_6 = _normalize_symbol(symbol)
        try:
            bridge = self._get_bridge()
            payload = bridge.get_stockdb_daily_bars(
                symbol=symbol_6,
                start_date=_compact_date(start_date),
                end_date=_compact_date(end_date),
                timeout=settings.stockdb_bridge_timeout,
            )
            status = bridge.last_error_status_code
            _finish_stockdb_request(
                half_open_probe=half_open_probe,
                status_code=status,
            )
            if payload is None:
                return ProviderResult(
                    status=ProviderStatus.UNAVAILABLE
                    if status == 503
                    else ProviderStatus.ERROR,
                    query_info=query,
                    error_message="stockdb get_daily_bars: bridge 返回 None",
                )
            meta = _payload_meta(payload)
            rows = _extract_rows(payload)
            if not rows:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info={**query, **meta},
                    degrade_reason="stockdb get_daily_bars: 无数据",
                )
            df = self._rows_to_daily_df(rows, symbol_6)
            if df.empty:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info={**query, **meta},
                    degrade_reason="stockdb get_daily_bars: 转换后为空",
                )
            actual_adjust = str(meta.get("actual_adjust") or "none").lower()
            if actual_adjust not in _SUPPORTED_DAILY_ADJUSTS:
                actual_adjust = "none"
            return ProviderResult(
                status=ProviderStatus.OK,
                data=df,
                query_info={
                    **query,
                    **meta,
                    "source": self.provider_name,
                    "rows": len(df),
                    "actual_adjust": actual_adjust,
                },
            )
        except Exception as exc:
            _finish_stockdb_request(
                half_open_probe=half_open_probe,
                status_code=None,
            )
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
        allowed, half_open_probe, retry_after = _begin_stockdb_request()
        if not allowed:
            return _circuit_unavailable_result(query, retry_after)

        symbol_6 = _normalize_symbol(symbol)
        try:
            bridge = self._get_bridge()
            payload = bridge.get_stockdb_share_info(
                symbol=symbol_6,
                trade_date=_compact_date(trade_date),
                timeout=settings.stockdb_bridge_timeout,
            )
            status = bridge.last_error_status_code
            _finish_stockdb_request(
                half_open_probe=half_open_probe,
                status_code=status,
            )
            if payload is None:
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
            _finish_stockdb_request(
                half_open_probe=half_open_probe,
                status_code=None,
            )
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
        self.last_batch_metrics = {
            "requested": len(symbol_list),
            "hit": 0,
            "missing": 0,
            "error": 0,
            "seconds": 0.0,
            "mode": "none",
        }
        if not symbol_list:
            return {}
        if not _is_enabled() or not settings.stockdb_share_info_enabled:
            self.last_batch_metrics["mode"] = "disabled"
            return {}

        allowed, half_open_probe, retry_after = _begin_stockdb_request()
        if not allowed:
            self.last_batch_metrics = {
                "requested": len(symbol_list),
                "hit": 0,
                "missing": 0,
                "error": len(symbol_list),
                "seconds": 0.0,
                "mode": "circuit_open",
                "retry_after_seconds": round(retry_after, 3),
            }
            return {}

        compact_trade_date = _compact_date(trade_date)
        started = datetime.now(_CST)
        bridge = self._get_bridge()
        try:
            payload = bridge.batch_get_stockdb_share_info(
                symbols=symbol_list,
                trade_date=compact_trade_date,
                timeout=max(
                    settings.stockdb_batch_timeout,
                    settings.stockdb_bridge_timeout,
                ),
            )
        except Exception:
            logger.debug("stockdb batch share-info 请求异常", exc_info=True)
            payload = None
        status_code = bridge.last_error_status_code

        if isinstance(payload, dict) and isinstance(payload.get("items"), dict):
            results: dict[str, dict[str, Any]] = {}
            items = payload["items"]
            hit = 0
            missing = 0
            error = 0
            for symbol_6, item in items.items():
                if not isinstance(item, dict):
                    error += 1
                    continue
                status = str(item.get("status") or "").lower()
                if status == "ok":
                    data = self._row_to_share_info(item, str(symbol_6))
                    if any(
                        data.get(key) is not None
                        for key in ("total_shares", "float_shares", "pe_ttm", "pb")
                    ):
                        results[_normalize_symbol(symbol_6)] = data
                        hit += 1
                    else:
                        missing += 1
                elif status == "missing":
                    missing += 1
                else:
                    error += 1
            requested_count = _metric_int(
                payload.get("requested"), len(symbol_list)
            )
            hit_count = _metric_int(payload.get("hit"), hit)
            missing_count = _metric_int(payload.get("missing"), missing)
            error_count = _metric_int(payload.get("error"), error)
            timed_out = bool(payload.get("timed_out"))
            batch_failed = timed_out or (
                requested_count > 0
                and error_count >= requested_count
                and hit_count == 0
                and missing_count == 0
            )
            _finish_stockdb_request(
                half_open_probe=half_open_probe,
                status_code=503 if batch_failed else status_code,
            )
            self.last_batch_metrics = {
                "requested": requested_count,
                "hit": hit_count,
                "missing": missing_count,
                "error": error_count,
                "seconds": _metric_float(
                    payload.get("seconds"),
                    (datetime.now(_CST) - started).total_seconds(),
                ),
                "mode": "batch",
                "timed_out": timed_out,
                "batch_failed": batch_failed,
            }
            return results

        _finish_stockdb_request(
            half_open_probe=half_open_probe,
            status_code=status_code,
        )
        if status_code not in {404, 405}:
            self.last_batch_metrics = {
                "requested": len(symbol_list),
                "hit": 0,
                "missing": 0,
                "error": len(symbol_list),
                "seconds": (datetime.now(_CST) - started).total_seconds(),
                "mode": "batch_unavailable",
                "status_code": status_code,
            }
            return {}

        # 仅旧 bridge 明确没有批量路由时回退逐票并发。
        return self._batch_get_share_info_legacy(symbol_list, compact_trade_date, started)

    def _batch_get_share_info_legacy(
        self,
        symbol_list: list[str],
        trade_date: str,
        started: datetime,
    ) -> dict[str, dict[str, Any]]:
        def fetch_one(symbol: str) -> tuple[str, dict[str, Any] | None, str]:
            provider = StockDBProvider()
            result = provider.get_share_info(symbol, trade_date)
            if result.status == ProviderStatus.OK and isinstance(result.data, dict):
                return symbol, result.data, "ok"
            if result.status in {
                ProviderStatus.MISSING_DATA,
                ProviderStatus.UNAVAILABLE,
            }:
                return symbol, None, "missing"
            return symbol, None, "error"

        results: dict[str, dict[str, Any]] = {}
        hit = 0
        missing = 0
        error = 0
        # 旧 bridge 兼容路径也必须串行，避免原生 stockdb.exe 被并发查询拖死。
        max_workers = 1
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_map = {
                executor.submit(fetch_one, symbol): symbol for symbol in symbol_list
            }
            for future in as_completed(future_map):
                try:
                    symbol, data, status = future.result()
                except Exception:
                    logger.debug("stockdb batch_get_share_info 单票失败", exc_info=True)
                    error += 1
                    continue
                if status == "ok" and data is not None:
                    results[symbol] = data
                    hit += 1
                elif status == "missing":
                    missing += 1
                else:
                    error += 1
        self.last_batch_metrics = {
            "requested": len(symbol_list),
            "hit": hit,
            "missing": missing,
            "error": error,
            "seconds": round((datetime.now(_CST) - started).total_seconds(), 3),
            "mode": "legacy_serial",
        }
        return results

    def get_minute_bars(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        *,
        frequency: str = "1m",
    ) -> ProviderResult:
        """读取 StockDB 原始 1m；仅 experimental/shadow，默认关闭。"""
        query = {
            "provider": self.provider_name,
            "operation": "get_minute_bars",
            "symbol": symbol,
            "start_date": start_date,
            "end_date": end_date,
            "frequency": frequency,
            "lane": "experimental/shadow",
        }
        if not _is_enabled() or not settings.stockdb_minute_fallback_enabled:
            return self._unavailable(
                "get_minute_bars",
                "StockDB 分钟线 fallback 未启用（STOCKDB_MINUTE_FALLBACK_ENABLED）",
            )
        if str(frequency or "1m").strip().lower() not in {"1", "1m", "min1", "minute"}:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                degrade_reason="StockDB 首期仅暴露原始 1m；更高周期由 q-hunter 聚合",
            )

        # 仅对已结束交易日读取；当日未收盘则跳过，避免未完成更新写入观察结论。
        today = datetime.now(_CST).date()
        end_normalized = _normalize_date(end_date)
        if end_normalized:
            try:
                end_day = date.fromisoformat(end_normalized)
            except ValueError:
                end_day = None
            if end_day is not None and end_day >= today:
                now = datetime.now(_CST)
                if end_day > today or (end_day == today and now.hour < 16):
                    return ProviderResult(
                        status=ProviderStatus.UNAVAILABLE,
                        query_info=query,
                        degrade_reason="StockDB 分钟线仅允许已结束交易日读取",
                    )

        allowed, half_open_probe, retry_after = _begin_stockdb_request()
        if not allowed:
            return _circuit_unavailable_result(query, retry_after)

        symbol_6 = _normalize_symbol(symbol)
        try:
            bridge = self._get_bridge()
            payload = bridge.get_stockdb_minute_bars(
                symbol=symbol_6,
                start_date=_compact_date(start_date),
                end_date=_compact_date(end_date),
                timeout=settings.stockdb_bridge_timeout,
            )
            status = bridge.last_error_status_code
            _finish_stockdb_request(
                half_open_probe=half_open_probe,
                status_code=status,
            )
            if payload is None:
                return ProviderResult(
                    status=ProviderStatus.UNAVAILABLE
                    if status == 503
                    else ProviderStatus.ERROR,
                    query_info=query,
                    error_message="stockdb get_minute_bars: bridge 返回 None",
                )
            meta = _payload_meta(payload)
            rows = _extract_rows(payload)
            if not rows:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info={**query, **meta},
                    degrade_reason="stockdb get_minute_bars: 无数据",
                )
            df = self._rows_to_minute_df(rows, symbol_6)
            if df.empty:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info={**query, **meta},
                    degrade_reason="stockdb get_minute_bars: 转换后为空",
                )
            return ProviderResult(
                status=ProviderStatus.OK,
                data=df,
                query_info={
                    **query,
                    **meta,
                    "source": self.provider_name,
                    "rows": len(df),
                    "actual_adjust": str(meta.get("actual_adjust") or "none"),
                    "lane": meta.get("lane") or "experimental/shadow",
                },
            )
        except Exception as exc:
            _finish_stockdb_request(
                half_open_probe=half_open_probe,
                status_code=None,
            )
            logger.debug("stockdb get_minute_bars 失败: %s", exc)
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query,
                error_message=f"stockdb get_minute_bars 异常: {exc}",
            )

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
    def _rows_to_minute_df(rows: list[dict[str, Any]], symbol: str) -> pd.DataFrame:
        items: list[dict[str, Any]] = []
        for row in rows:
            raw_ts = (
                row.get("date")
                or row.get("time")
                or row.get("datetime")
                or row.get("bar_time")
            )
            if raw_ts is None:
                continue
            digits = "".join(ch for ch in str(raw_ts) if ch.isdigit())
            bar_time: datetime | None = None
            trade_date: str | None = None
            if len(digits) >= 14:
                try:
                    bar_time = datetime.strptime(digits[:14], "%Y%m%d%H%M%S").replace(
                        tzinfo=_CST
                    )
                    trade_date = bar_time.date().isoformat()
                except ValueError:
                    bar_time = None
            elif len(digits) == 8:
                trade_date = f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
            if trade_date is None:
                continue
            items.append(
                {
                    "date": trade_date,
                    "symbol": _normalize_symbol(row.get("code") or symbol),
                    "bar_time": bar_time,
                    "time": bar_time.replace(tzinfo=None) if bar_time else None,
                    "open": _to_float(row.get("open")),
                    "high": _to_float(row.get("high")),
                    "low": _to_float(row.get("low")),
                    "close": _to_float(row.get("close")),
                    "volume": _to_float(row.get("volume")),
                    "amount": _to_float(row.get("amount")),
                    "source": "stockdb",
                }
            )
        if not items:
            return pd.DataFrame()
        df = pd.DataFrame(items)
        if "bar_time" in df.columns:
            df = df.sort_values("bar_time")
        return df.reset_index(drop=True)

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
