"""StockDB provider：通过 gmtrade_bridge 只读代理补强本地历史行情与基础字段。"""

from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import date, datetime
from itertools import batched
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

# 全市场截面单次约 14s；同一交易日的多个补源消费方共用进程级缓存。
_CROSS_SECTION_LOCK = threading.Lock()
_CROSS_SECTION_CACHE: dict[str, tuple[float, ProviderResult]] = {}
# OHLCV 截面与 share_info 截面字段不同，独立缓存，避免互相污染。
_OHLCV_CROSS_SECTION_LOCK = threading.Lock()
_OHLCV_CROSS_SECTION_CACHE: dict[str, tuple[float, ProviderResult]] = {}
_OHLCV_CROSS_SECTION_FIELDS = (
    "code,date,open,high,low,close,pre_close,volume,amount,turnover,pct_chg,amplitude"
)

# THS “概念”里混有市场准入 / 指数成分类名单（非题材），会拉高每只票的
# 板块归属数并压低 ths_sector_purity；按名称剔除，不用成分数阈值
# （阈值会连带剔除人工智能/芯片概念等真实热点题材）。
_NON_THEMATIC_BOARD_NAMES = frozenset(
    {
        "融资融券",
        "沪股通",
        "深股通",
        "富时罗素概念",
        # 以下当前未出现在上游板块表，保留以防后续新增
        "MSCI概念",
        "MSCI中国",
        "标普道琼斯A股",
        "标普道琼斯指数",
    }
)

# 周期性筛选名单（业绩预告、上市时长），同样不是题材；
# 用正则而非枚举，因为名称带年份（如 2026中报预增）逐年变化。
_NON_THEMATIC_BOARD_PATTERNS = (
    re.compile(r"(预增|预减|预亏|预盈|扭亏|减亏)$"),
    re.compile(r"次新股$"),
)


def _is_non_thematic_board(name: str, blocked: frozenset[str]) -> bool:
    if name in blocked:
        return True
    return any(pattern.search(name) for pattern in _NON_THEMATIC_BOARD_PATTERNS)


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
            _STOCKDB_CIRCUIT_OPEN_UNTIL = now + _stockdb_circuit_cooldown_seconds()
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


def _in_trading_window() -> bool:
    """交易时段（含集合竞价），与 bridge 侧重查询护栏保持一致。"""
    now = datetime.now(_CST)
    if now.weekday() >= 5:
        return False
    minutes = now.hour * 60 + now.minute
    return (9 * 60 + 15) <= minutes <= (15 * 60 + 2)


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
        symbol_list = list(
            dict.fromkeys(_normalize_symbol(symbol) for symbol in symbols)
        )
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

        # P3-A：大批量请求优先走全市场截面（单次请求覆盖全市场）。
        cross_results = self._share_info_from_cross_section(symbol_list, trade_date)
        if cross_results is not None:
            missing_symbols = [
                symbol for symbol in symbol_list if symbol not in cross_results
            ]
            cross_metrics = dict(self.last_batch_metrics)
            if not missing_symbols:
                return cross_results
            # 截面未命中的标的回退到逐票批量（bridge 侧有 31 天回看）。
            residual = self.batch_get_share_info(missing_symbols, trade_date)
            merged = {**cross_results, **residual}
            residual_metrics = dict(self.last_batch_metrics)
            self.last_batch_metrics = {
                "requested": len(symbol_list),
                "hit": len(merged),
                "missing": len(symbol_list) - len(merged),
                "error": _metric_int(residual_metrics.get("error"), 0),
                "seconds": round(
                    _metric_float(cross_metrics.get("seconds"), 0.0)
                    + _metric_float(residual_metrics.get("seconds"), 0.0),
                    3,
                ),
                "mode": "cross_section+" + str(residual_metrics.get("mode") or "batch"),
                "cross_section_hit": len(cross_results),
                "cross_section_cache_hit": cross_metrics.get("cross_section_cache_hit"),
                "residual_requested": len(missing_symbols),
            }
            return merged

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
            requested_count = _metric_int(payload.get("requested"), len(symbol_list))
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
        return self._batch_get_share_info_legacy(
            symbol_list, compact_trade_date, started
        )

    def _share_info_from_cross_section(
        self, symbol_list: list[str], trade_date: str
    ) -> dict[str, dict[str, Any]] | None:
        """用全市场截面满足批量股本/估值请求；不适用时返回 None。"""
        if not settings.stockdb_cross_section_enabled:
            return None
        if len(symbol_list) < max(1, settings.stockdb_cross_section_min_symbols):
            return None
        if _in_trading_window():
            # bridge 侧同样有交易时段护栏；本地直接跳过，不发无效重请求。
            return None
        started = time.monotonic()
        result = self.get_cached_daily_cross_section(trade_date)
        if result.status != ProviderStatus.OK or not isinstance(result.data, dict):
            return None
        picked = {
            symbol: result.data[symbol]
            for symbol in symbol_list
            if symbol in result.data
        }
        if not picked:
            return None
        self.last_batch_metrics = {
            "requested": len(symbol_list),
            "hit": len(picked),
            "missing": len(symbol_list) - len(picked),
            "error": 0,
            "seconds": round(time.monotonic() - started, 3),
            "mode": "cross_section",
            "cross_section_symbols": len(result.data),
            "cross_section_cache_hit": bool(
                (result.query_info or {}).get("cross_section_cache_hit")
            ),
        }
        return picked

    def get_cached_daily_cross_section(self, trade_date: str) -> ProviderResult:
        """进程级截面缓存：同一日的多个补源消费方共用一次全市场请求。

        失败结果也短时缓存，避免非交易日反复发起 14s 量级的全市场扫描。
        """
        compact = _compact_date(trade_date)
        now = time.monotonic()
        ok_ttl = max(0.0, float(settings.stockdb_cross_section_cache_ttl))
        fail_ttl = min(ok_ttl, 300.0)
        with _CROSS_SECTION_LOCK:
            cached = _CROSS_SECTION_CACHE.get(compact)
            if cached is not None:
                cached_at, result = cached
                ttl = ok_ttl if result.status == ProviderStatus.OK else fail_ttl
                if now - float(cached_at) <= ttl:
                    return ProviderResult(
                        status=result.status,
                        data=result.data,
                        query_info={
                            **(result.query_info or {}),
                            "cross_section_cache_hit": True,
                        },
                        degrade_reason=result.degrade_reason,
                        error_message=result.error_message,
                    )

        result = self.get_daily_cross_section(compact)
        with _CROSS_SECTION_LOCK:
            _CROSS_SECTION_CACHE.clear()
            _CROSS_SECTION_CACHE[compact] = (now, result)
        return result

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

    # ------------------------------------------------------------------
    # P3-B 复权因子与 hfq 日线
    # ------------------------------------------------------------------

    def get_adjust_factors(self, symbol: str) -> ProviderResult:
        """复权因子事件列表（按 date 升序）。"""
        query = {
            "provider": self.provider_name,
            "operation": "get_adjust_factors",
            "symbol": symbol,
        }
        if not _is_enabled() or not settings.stockdb_adjust_factor_enabled:
            return self._unavailable("get_adjust_factors")
        allowed, half_open_probe, retry_after = _begin_stockdb_request()
        if not allowed:
            return _circuit_unavailable_result(query, retry_after)

        symbol_6 = _normalize_symbol(symbol)
        try:
            bridge = self._get_bridge()
            payload = bridge.get_stockdb_adjust_factors(
                symbol=symbol_6,
                timeout=settings.stockdb_bridge_timeout,
            )
            status = bridge.last_error_status_code
            _finish_stockdb_request(half_open_probe=half_open_probe, status_code=status)
            if payload is None:
                return ProviderResult(
                    status=ProviderStatus.UNAVAILABLE
                    if status == 503
                    else ProviderStatus.ERROR,
                    query_info=query,
                    error_message="stockdb get_adjust_factors: bridge 返回 None",
                )
            factors: list[dict[str, Any]] = []
            for row in _extract_rows(payload):
                raw_date = str(row.get("date") or "")
                digits = "".join(ch for ch in raw_date if ch.isdigit())[:8]
                cum = _to_float(row.get("cum"))
                if len(digits) != 8 or cum is None or cum <= 0:
                    continue
                factors.append({"date": digits, "cum": cum})
            factors.sort(key=lambda item: str(item["date"]))
            if not factors:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="stockdb get_adjust_factors: 无有效复权因子",
                )
            return ProviderResult(
                status=ProviderStatus.OK,
                data=factors,
                query_info={
                    **query,
                    "source": self.provider_name,
                    "rows": len(factors),
                    "latest_cum": factors[-1]["cum"],
                },
            )
        except Exception as exc:
            _finish_stockdb_request(half_open_probe=half_open_probe, status_code=None)
            logger.debug("stockdb get_adjust_factors 失败: %s", exc)
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query,
                error_message=f"stockdb get_adjust_factors 异常: {exc}",
            )

    def get_daily_bars_hfq(
        self, symbol: str, start_date: str, end_date: str
    ) -> ProviderResult:
        """整段同源 hfq 日线（raw \xd7 cum）。

        与 Sina hfq 仅差一个每标的常数基准（qh 实测 2026-07-26），因此：
        只能整段替代，绝不能与 Sina/GM 序列逐日混拼，也不得写入持久化缓存。
        """
        query = {
            "provider": self.provider_name,
            "operation": "get_daily_bars_hfq",
            "symbol": symbol,
            "start_date": start_date,
            "end_date": end_date,
        }
        if not _is_enabled() or not settings.stockdb_daily_price_fallback_enabled:
            return self._unavailable("get_daily_bars_hfq")

        raw_result = self.get_daily_bars(symbol, start_date, end_date, adjust="none")
        if raw_result.status != ProviderStatus.OK or not isinstance(
            raw_result.data, pd.DataFrame
        ):
            return ProviderResult(
                status=raw_result.status,
                query_info={**query, "raw_stage": raw_result.query_info},
                degrade_reason=raw_result.degrade_reason
                or "stockdb get_daily_bars_hfq: 原始日线不可用",
                error_message=raw_result.error_message,
            )

        factor_result = self.get_adjust_factors(symbol)
        if factor_result.status != ProviderStatus.OK or not isinstance(
            factor_result.data, list
        ):
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info={**query, "factor_stage": factor_result.query_info},
                degrade_reason=(
                    "stockdb get_daily_bars_hfq: 复权因子不可用，不伪造 hfq 价格"
                ),
            )

        df = self._apply_hfq(
            raw_result.data, factor_result.data, _normalize_symbol(symbol)
        )
        if df.empty:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="stockdb get_daily_bars_hfq: 复权后为空",
            )
        return ProviderResult(
            status=ProviderStatus.OK,
            data=df,
            query_info={
                **query,
                "source": self.provider_name,
                "rows": len(df),
                "actual_adjust": "hfq",
                "adjust_semantics": "hfq=raw*cum_current",
                "factor_rows": len(factor_result.data),
                "persist_blocked": True,
            },
        )

    @staticmethod
    def _apply_hfq(
        raw_df: pd.DataFrame, factors: list[dict[str, Any]], symbol_6: str
    ) -> pd.DataFrame:
        """按上游 SDK 口径内存复权：hfq = raw \xd7 cum_current。"""
        import bisect

        if raw_df.empty or not factors:
            return pd.DataFrame()
        factor_dates = [str(item["date"]) for item in factors]
        factor_cums = [float(item["cum"]) for item in factors]
        # 上游 SDK 对 1/5 开头的基金取 3 位小数，其余取 2 位。
        decimals = 3 if symbol_6.startswith(("1", "5")) else 2

        df = raw_df.copy()
        date_keys = (
            df["date"].astype(str).str.replace("-", "", regex=False).str.slice(0, 8)
        )
        cum_series = [
            factor_cums[bisect.bisect_right(factor_dates, key) - 1]
            if bisect.bisect_right(factor_dates, key) > 0
            else 1.0
            for key in date_keys.tolist()
        ]
        cum_values = pd.Series(cum_series, index=df.index, dtype="float64")
        for column in ("open", "high", "low", "close", "pre_close"):
            if column not in df.columns:
                continue
            values = pd.to_numeric(df[column], errors="coerce")
            df[column] = (values * cum_values).round(decimals)
        if "close" in df.columns and "pre_close" in df.columns:
            df["change"] = pd.to_numeric(df["close"], errors="coerce") - pd.to_numeric(
                df["pre_close"], errors="coerce"
            )
        df["adjust_cum"] = cum_values
        return df

    # ------------------------------------------------------------------
    # P3-A 全市场截面
    # ------------------------------------------------------------------

    def get_daily_cross_section(
        self, trade_date: str, *, allow_trading_hours: bool = False
    ) -> ProviderResult:
        """全市场单日截面；返回 {symbol: share_info 风格 dict}。"""
        query = {
            "provider": self.provider_name,
            "operation": "get_daily_cross_section",
            "trade_date": trade_date,
        }
        if not _is_enabled() or not settings.stockdb_cross_section_enabled:
            return self._unavailable("get_daily_cross_section")
        allowed, half_open_probe, retry_after = _begin_stockdb_request()
        if not allowed:
            return _circuit_unavailable_result(query, retry_after)

        compact = _compact_date(trade_date)
        started = time.monotonic()
        try:
            bridge = self._get_bridge()
            payload = bridge.get_stockdb_daily_cross_section(
                trade_date=compact,
                allow_trading_hours=allow_trading_hours,
                timeout=settings.stockdb_cross_section_timeout,
            )
            status = bridge.last_error_status_code
            _finish_stockdb_request(half_open_probe=half_open_probe, status_code=status)
            if payload is None:
                degrade = (
                    "stockdb 截面：交易时段被 bridge 拒绝"
                    if status == 409
                    else "stockdb 截面：bridge 返回 None"
                )
                return ProviderResult(
                    status=ProviderStatus.UNAVAILABLE
                    if status in (503, 409, 429)
                    else ProviderStatus.ERROR,
                    query_info={**query, "http_status": status},
                    degrade_reason=degrade,
                )
            meta = _payload_meta(payload)
            if isinstance(payload, dict):
                meta = {
                    **meta,
                    "bridge_seconds": payload.get("seconds"),
                    "raw_rows": payload.get("raw_rows"),
                    "mismatched_date_rows": payload.get("mismatched_date_rows"),
                    "bridge_fields": payload.get("fields"),
                }
            rows = _extract_rows(payload)
            if not rows:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info={**query, **meta},
                    degrade_reason="stockdb 截面：无数据",
                )
            items: dict[str, dict[str, Any]] = {}
            for row in rows:
                symbol_6 = _normalize_symbol(row.get("code") or row.get("symbol"))
                if len(symbol_6) != 6 or not symbol_6.isdigit():
                    continue
                items[symbol_6] = self._row_to_share_info(row, symbol_6)
            if not items:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info={**query, **meta},
                    degrade_reason="stockdb 截面：未提取到有效标的",
                )
            return ProviderResult(
                status=ProviderStatus.OK,
                data=items,
                query_info={
                    **query,
                    **meta,
                    "source": self.provider_name,
                    "symbols": len(items),
                    "client_seconds": round(time.monotonic() - started, 3),
                },
            )
        except Exception as exc:
            _finish_stockdb_request(half_open_probe=half_open_probe, status_code=None)
            logger.debug("stockdb get_daily_cross_section 失败: %s", exc)
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query,
                error_message=f"stockdb get_daily_cross_section 异常: {exc}",
            )

    def _check_closing_dates(
        self, target: date, symbols: list[str], check: dict[str, Any]
    ) -> str:
        """只核对本批日 K 最新日期。不能走会自动改用全市场截面的 batch_get_share_info。"""
        if not symbols or any(not re.fullmatch(r"[0-9]{6}", s) for s in symbols):
            return "invalid_symbols"
        bridge = self._get_bridge()
        compact = target.strftime("%Y%m%d")
        # bridge 每批上限 200，只在目标日无行时回看 31 天。任一批不确定即停止预查。
        for group in batched(symbols, 200):
            allowed, half_open, _ = _begin_stockdb_request()
            if not allowed:
                return "circuit_open"
            status = None
            try:
                check["batches"] += 1
                payload = bridge.batch_get_stockdb_share_info(
                    symbols=list(group),
                    trade_date=compact,
                    timeout=max(
                        settings.stockdb_batch_timeout, settings.stockdb_bridge_timeout
                    ),
                )
                status = bridge.last_error_status_code
            finally:
                _finish_stockdb_request(half_open_probe=half_open, status_code=status)
            if status or not isinstance(payload, dict):
                return "unavailable"
            if payload.get("timed_out") is True:
                return "timed_out"
            items = payload.get("items")
            counts = {
                "requested": len(group),
                "hit": len(group),
                "missing": 0,
                "error": 0,
            }
            if (
                payload.get("source") != "stockdb"
                or payload.get("trade_date") != compact
                or payload.get("timed_out") is not False
                or any(
                    type(payload.get(k)) is not int or payload[k] != v
                    for k, v in counts.items()
                )
                or not isinstance(items, dict)
                or items.keys() != set(group)
            ):
                return "incomplete"
            for symbol in group:
                row = items[symbol]
                if (
                    not isinstance(row, dict)
                    or row.get("symbol") != symbol
                    or row.get("status") != "ok"
                ):
                    return "incomplete"
                stamp = row.get("trade_date")
                try:
                    day = date.fromisoformat(stamp)
                except (TypeError, ValueError):
                    return "invalid_date"
                if (
                    stamp not in (day.isoformat(), day.strftime("%Y%m%d"))
                    or not 0 <= (target - day).days <= 31
                ):
                    return "invalid_date"
                check["checked"] += 1
                check["latest_date"] = max(check["latest_date"] or "", day.isoformat())
                if day == target:
                    return "current_found"
        return "all_older"

    def get_daily_ohlcv_cross_section(
        self,
        trade_date: str,
        *,
        allow_trading_hours: bool = False,
        closing_symbols: list[str] | None = None,
    ) -> ProviderResult:
        """全市场单日 OHLCV 截面；返回 {symbol: daily bar dict}。

        与 get_daily_cross_section（股本/估值）分离：本接口显式请求 open/high/low
        等行情字段，供日级 daily_bars_loop 批量补当日。actual_adjust=none（raw）。
        plan: docs/harness/daily-bars-loop-stockdb-batch-plan-20260812.md
        """
        query: dict[str, Any] = {
            "provider": self.provider_name,
            "operation": "get_daily_ohlcv_cross_section",
            "trade_date": trade_date,
            "actual_adjust": "none",
        }
        if not _is_enabled() or not settings.stockdb_cross_section_enabled:
            return self._unavailable("get_daily_ohlcv_cross_section")

        compact = _compact_date(trade_date)
        cache_key = compact
        ttl = max(1, int(settings.stockdb_cross_section_cache_ttl or 1800))
        symbols = list(dict.fromkeys(closing_symbols or []))
        check: dict[str, Any] = {
            "state": "not_applicable",
            "requested": len(symbols),
            "batches": 0,
            "checked": 0,
            "latest_date": None,
            "seconds": 0.0,
            "full_requested": False,
            "full_seconds": None,
        }
        query["section_check"] = check
        now = time.monotonic()
        with _OHLCV_CROSS_SECTION_LOCK:
            cached = _OHLCV_CROSS_SECTION_CACHE.get(cache_key)
            if cached is not None and now - cached[0] <= ttl:
                # 复用行情，不复用第一次调用的候选范围、耗时或请求次数。
                check["state"] = "cache_hit"
                return replace(
                    cached[1],
                    query_info={**cached[1].query_info, "section_check": check},
                )

        current = datetime.now(_CST)
        if (
            symbols
            and settings.stockdb_share_info_enabled
            and trade_date in (current.date().isoformat(), current.strftime("%Y%m%d"))
            and current.hour >= 15
        ):
            started = time.monotonic()
            try:
                check["state"] = self._check_closing_dates(
                    current.date(), symbols, check
                )
            except Exception:
                check["state"] = "error"
                logger.warning(
                    "StockDB 本批日 K 日期核对失败，保留原截面查询", exc_info=True
                )
            check["seconds"] = round(time.monotonic() - started, 3)
            if check["state"] == "all_older":
                # 仅适用于当前名单，不写全市场缓存，也不影响后续整段补源。
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="stockdb 本批日 K 均未更新至目标日，未请求全市场截面",
                )

        allowed, half_open_probe, retry_after = _begin_stockdb_request()
        if not allowed:
            return _circuit_unavailable_result(query, retry_after)

        started = time.monotonic()
        try:
            bridge = self._get_bridge()
            check["full_requested"] = True
            try:
                payload = bridge.get_stockdb_daily_cross_section(
                    trade_date=compact,
                    fields=_OHLCV_CROSS_SECTION_FIELDS,
                    allow_trading_hours=allow_trading_hours,
                    timeout=settings.stockdb_cross_section_timeout,
                )
            finally:
                check["full_seconds"] = round(time.monotonic() - started, 3)
            status = bridge.last_error_status_code
            _finish_stockdb_request(half_open_probe=half_open_probe, status_code=status)
            if payload is None:
                degrade = (
                    "stockdb OHLCV 截面：交易时段被 bridge 拒绝"
                    if status == 409
                    else "stockdb OHLCV 截面：bridge 返回 None"
                )
                return ProviderResult(
                    status=ProviderStatus.UNAVAILABLE
                    if status in (503, 409, 429)
                    else ProviderStatus.ERROR,
                    query_info={**query, "http_status": status},
                    degrade_reason=degrade,
                )
            meta = _payload_meta(payload)
            if isinstance(payload, dict):
                meta = {
                    **meta,
                    "bridge_seconds": payload.get("seconds"),
                    "raw_rows": payload.get("raw_rows"),
                    "mismatched_date_rows": payload.get("mismatched_date_rows"),
                    "bridge_fields": payload.get("fields"),
                }
            rows = _extract_rows(payload)
            if not rows:
                # 只有明确的空列表才是零行。错误体、解析失败不能污染后续请求的截面缓存。
                empty = payload == [] or (
                    isinstance(payload, dict)
                    and not payload.get("error")
                    and not payload.get("timed_out")
                    and not payload.get("mismatched_date_rows")
                    and not payload.get("raw_rows")
                    and payload.get("rows", 0) in (0, [])
                    and any(
                        payload.get(k) == []
                        for k in ("items", "data", "rows", "values", "vals")
                    )
                )
                if not empty:
                    return ProviderResult(
                        status=ProviderStatus.ERROR,
                        query_info={**query, **meta},
                        error_message="stockdb OHLCV 截面：响应未包含有效行列表",
                    )
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info={**query, **meta},
                    degrade_reason="stockdb OHLCV 截面：无数据",
                )
                with _OHLCV_CROSS_SECTION_LOCK:
                    _OHLCV_CROSS_SECTION_CACHE[cache_key] = (time.monotonic(), result)
                return result

            items: dict[str, dict[str, Any]] = {}
            for row in rows:
                symbol_6 = _normalize_symbol(row.get("code") or row.get("symbol"))
                if len(symbol_6) != 6 or not symbol_6.isdigit():
                    continue
                bar_df = self._rows_to_daily_df([row], symbol_6)
                if bar_df.empty:
                    continue
                items[symbol_6] = bar_df.iloc[0].to_dict()

            if not items:
                return ProviderResult(
                    status=ProviderStatus.ERROR,
                    query_info={**query, **meta},
                    error_message="stockdb OHLCV 截面：未提取到有效标的",
                )
            result = ProviderResult(
                status=ProviderStatus.OK,
                data=items,
                query_info={
                    **query,
                    **meta,
                    "source": self.provider_name,
                    "symbols": len(items),
                    "client_seconds": round(time.monotonic() - started, 3),
                },
            )
            with _OHLCV_CROSS_SECTION_LOCK:
                _OHLCV_CROSS_SECTION_CACHE[cache_key] = (time.monotonic(), result)
            return result
        except Exception as exc:
            _finish_stockdb_request(half_open_probe=half_open_probe, status_code=None)
            logger.debug("stockdb get_daily_ohlcv_cross_section 失败: %s", exc)
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query,
                error_message=f"stockdb get_daily_ohlcv_cross_section 异常: {exc}",
            )

    # ------------------------------------------------------------------
    # P3-C 板块镜像
    # ------------------------------------------------------------------

    def get_boards(
        self,
        *,
        sources: tuple[str, ...] | None = None,
        types: tuple[str, ...] | None = None,
        exclude_names: frozenset[str] | None = None,
    ) -> ProviderResult:
        """板块镜像；返回 {sector_to_symbols, symbol_to_sectors}。

        `sources` / `types` 给定时只保留对应上游口径的板块（如 THS 概念）。
        `exclude_names` 默认剔除市场准入 / 指数成分类非题材名单。
        """
        blocked = _NON_THEMATIC_BOARD_NAMES if exclude_names is None else exclude_names
        query = {
            "provider": self.provider_name,
            "operation": "get_boards",
            "sources": list(sources) if sources else None,
            "types": list(types) if types else None,
            "excluded_names": sorted(blocked),
            "excluded_patterns": [p.pattern for p in _NON_THEMATIC_BOARD_PATTERNS],
        }
        if not _is_enabled() or not settings.stockdb_boards_enabled:
            return self._unavailable("get_boards")
        allowed, half_open_probe, retry_after = _begin_stockdb_request()
        if not allowed:
            return _circuit_unavailable_result(query, retry_after)

        started = time.monotonic()
        try:
            bridge = self._get_bridge()
            payload = bridge.get_stockdb_boards(
                timeout=settings.stockdb_bridge_timeout,
            )
            status = bridge.last_error_status_code
            _finish_stockdb_request(half_open_probe=half_open_probe, status_code=status)
            if payload is None:
                return ProviderResult(
                    status=ProviderStatus.UNAVAILABLE
                    if status in (503, 409, 429)
                    else ProviderStatus.ERROR,
                    query_info={**query, "http_status": status},
                    degrade_reason="stockdb 板块：bridge 返回 None",
                )
            rows = _extract_rows(payload)
            sector_to_symbols: dict[str, list[str]] = {}
            symbol_to_sectors: dict[str, list[str]] = {}
            source_counts: dict[str, int] = {}
            type_counts: dict[str, int] = {}
            allowed_sources = (
                {item.strip().lower() for item in sources} if sources else None
            )
            allowed_types = {item.strip().lower() for item in types} if types else None
            excluded_hit: list[str] = []
            for row in rows:
                name = str(row.get("name") or "").strip()
                if not name:
                    continue
                source = str(row.get("source") or "").strip().lower()
                board_type = str(row.get("type") or "").strip().lower()
                source_counts[source] = source_counts.get(source, 0) + 1
                type_counts[board_type] = type_counts.get(board_type, 0) + 1
                if allowed_sources is not None and source not in allowed_sources:
                    continue
                if allowed_types is not None and board_type not in allowed_types:
                    continue
                if _is_non_thematic_board(name, blocked):
                    excluded_hit.append(name)
                    continue
                symbols: list[str] = []
                for raw_symbol in row.get("symbols") or []:
                    symbol_6 = _normalize_symbol(raw_symbol)
                    if len(symbol_6) != 6 or not symbol_6.isdigit():
                        continue
                    symbols.append(symbol_6)
                    bucket = symbol_to_sectors.setdefault(symbol_6, [])
                    if name not in bucket:
                        bucket.append(name)
                if symbols:
                    sector_to_symbols[name] = list(dict.fromkeys(symbols))
            if not sector_to_symbols:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info={
                        **query,
                        "source_counts": source_counts,
                        "type_counts": type_counts,
                    },
                    degrade_reason="stockdb 板块：未构建出有效映射",
                )
            return ProviderResult(
                status=ProviderStatus.OK,
                data={
                    "sector_to_symbols": sector_to_symbols,
                    "symbol_to_sectors": symbol_to_sectors,
                },
                query_info={
                    **query,
                    "source": self.provider_name,
                    "sector_count": len(sector_to_symbols),
                    "symbol_count": len(symbol_to_sectors),
                    "source_counts": source_counts,
                    "type_counts": type_counts,
                    "excluded_board_hits": sorted(set(excluded_hit)),
                    "client_seconds": round(time.monotonic() - started, 3),
                },
            )
        except Exception as exc:
            _finish_stockdb_request(half_open_probe=half_open_probe, status_code=None)
            logger.debug("stockdb get_boards 失败: %s", exc)
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query,
                error_message=f"stockdb get_boards 异常: {exc}",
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
