"""雪球低频增强数据 provider。"""

from __future__ import annotations

import threading
import time
from typing import Any, Mapping

import requests

from app.services.data.provider_base import ProviderResult, ProviderStatus

_XUEQIU_REFERER = "https://xueqiu.com/hq"
_XUEQIU_WARMUP_URL = "https://xueqiu.com/hq"
_XUEQIU_HOT_STOCK_URL = "https://stock.xueqiu.com/v5/stock/hot_stock/list.json"
_XUEQIU_SCREENER_URL = "https://stock.xueqiu.com/v5/stock/screener/quote/list.json"


class XueqiuProvider:
    provider_name = "xueqiu"

    def __init__(
        self,
        *,
        timeout: float = 8.0,
        warm_ttl_seconds: int = 15 * 60,
        cache_ttl_seconds: int = 15 * 60,
        failure_threshold: int = 2,
        recovery_interval_seconds: int = 15 * 60,
    ) -> None:
        self._timeout = timeout
        self._warm_ttl_seconds = max(60, int(warm_ttl_seconds))
        self._cache_ttl_seconds = max(60, int(cache_ttl_seconds))
        self._failure_threshold = max(1, int(failure_threshold))
        self._recovery_interval_seconds = max(60, int(recovery_interval_seconds))
        self._session = requests.Session()
        self._lock = threading.Lock()
        self._cache: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
        self._failure_count = 0
        self._unhealthy = False
        self._last_health_check_at = 0.0
        self._warmed_until = 0.0

    @staticmethod
    def _default_headers() -> dict[str, str]:
        return {
            "User-Agent": "Mozilla/5.0",
            "Referer": _XUEQIU_REFERER,
            "Accept": "application/json,text/plain,*/*",
        }

    @staticmethod
    def _normalize_symbol(symbol: Any) -> str:
        raw = str(symbol or "").strip().upper()
        for prefix in ("SH", "SZ", "BJ"):
            raw = raw.replace(prefix, "")
        raw = raw.replace(".", "")
        digits = "".join(ch for ch in raw if ch.isdigit())
        if not digits:
            return ""
        return digits[-6:].zfill(6)

    @staticmethod
    def _build_rank_score_map(items: list[Mapping[str, Any]]) -> dict[str, float]:
        ranked_symbols: list[str] = []
        seen: set[str] = set()
        for item in items:
            symbol = XueqiuProvider._normalize_symbol(item.get("symbol"))
            if len(symbol) != 6 or not symbol.isdigit() or symbol in seen:
                continue
            seen.add(symbol)
            ranked_symbols.append(symbol)

        total = len(ranked_symbols)
        if total <= 0:
            return {}
        return {
            symbol: round((total - idx) / total, 4)
            for idx, symbol in enumerate(ranked_symbols)
        }

    def _can_attempt_request(self) -> bool:
        if not self._unhealthy:
            return True
        return (
            time.monotonic() - self._last_health_check_at
        ) >= self._recovery_interval_seconds

    def _record_failure(self) -> None:
        self._failure_count += 1
        if self._failure_count >= self._failure_threshold:
            self._unhealthy = True
            self._last_health_check_at = time.monotonic()

    def _record_success(self) -> None:
        self._failure_count = 0
        self._unhealthy = False
        self._last_health_check_at = 0.0

    def _get_cached(self, cache_key: tuple[Any, ...]) -> dict[str, Any] | None:
        cached = self._cache.get(cache_key)
        if cached is None:
            return None
        expire_ts, payload = cached
        if time.time() >= expire_ts:
            self._cache.pop(cache_key, None)
            return None
        return payload

    def _set_cached(self, cache_key: tuple[Any, ...], payload: dict[str, Any]) -> None:
        self._cache[cache_key] = (time.time() + self._cache_ttl_seconds, payload)

    def _ensure_ready_session(self, *, force: bool = False) -> None:
        if not force and time.monotonic() < self._warmed_until:
            return
        response = self._session.get(
            _XUEQIU_WARMUP_URL,
            headers=self._default_headers(),
            timeout=self._timeout,
        )
        response.raise_for_status()
        if not self._session.cookies:
            raise RuntimeError("雪球 /hq 预热后未获得 cookie")
        self._warmed_until = time.monotonic() + self._warm_ttl_seconds

    def _request_json(
        self,
        url: str,
        *,
        params: Mapping[str, Any],
        force_rewarm: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            self._ensure_ready_session(force=force_rewarm)
            response = self._session.get(
                url,
                params=dict(params),
                headers=self._default_headers(),
                timeout=self._timeout,
            )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("雪球响应不是 JSON object")
        return payload

    def _get_json(self, url: str, *, params: Mapping[str, Any]) -> dict[str, Any]:
        cache_key = (url, tuple(sorted((str(k), str(v)) for k, v in params.items())))
        cached = self._get_cached(cache_key)
        if cached is not None:
            return cached
        if not self._can_attempt_request():
            raise RuntimeError("雪球 provider 短熔断中")
        try:
            payload = self._request_json(url, params=params)
            if payload.get("error_code") == 400016:
                payload = self._request_json(url, params=params, force_rewarm=True)
            if payload.get("error_code") not in (0, None):
                raise RuntimeError(
                    f"雪球接口返回 error_code={payload.get('error_code')}"
                )
            self._record_success()
            self._set_cached(cache_key, payload)
            return payload
        except Exception:
            self._record_failure()
            raise

    def get_hot_stock_rank_map(
        self,
        *,
        size: int = 100,
        rank_type: int = 10,
    ) -> ProviderResult:
        query = {
            "provider": self.provider_name,
            "endpoint": "hot_stock",
            "size": size,
            "rank_type": rank_type,
        }
        try:
            payload = self._get_json(
                _XUEQIU_HOT_STOCK_URL,
                params={"size": size, "_type": rank_type, "type": rank_type},
            )
        except Exception as exc:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message=str(exc),
                degrade_reason="雪球 hot_stock 不可用",
            )

        data = payload.get("data") if isinstance(payload, dict) else None
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list) or not items:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="雪球 hot_stock 未返回榜单",
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data={"items": items, "score_by_symbol": self._build_rank_score_map(items)},
            query_info=query,
        )

    def get_screener_rank_map(
        self,
        *,
        page: int = 1,
        size: int = 300,
        order: str = "desc",
        order_by: str = "percent",
        market: str = "CN",
        market_type: str = "sh_sz",
    ) -> ProviderResult:
        query = {
            "provider": self.provider_name,
            "endpoint": "screener",
            "page": page,
            "size": size,
            "order": order,
            "order_by": order_by,
            "market": market,
            "type": market_type,
        }
        try:
            payload = self._get_json(
                _XUEQIU_SCREENER_URL,
                params={
                    "page": page,
                    "size": size,
                    "order": order,
                    "order_by": order_by,
                    "market": market,
                    "type": market_type,
                },
            )
        except Exception as exc:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message=str(exc),
                degrade_reason="雪球 screener 不可用",
            )

        data = payload.get("data") if isinstance(payload, dict) else None
        items = data.get("list") if isinstance(data, dict) else None
        if not isinstance(items, list) or not items:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="雪球 screener 未返回候选列表",
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data={"items": items, "score_by_symbol": self._build_rank_score_map(items)},
            query_info=query,
        )

    def get_company_profile(self, *, symbol: str) -> ProviderResult:
        symbol_6 = self._normalize_symbol(symbol)
        if symbol_6.startswith(("6", "9")):
            prefixed_symbol = f"SH{symbol_6}"
        elif symbol_6.startswith(("0", "2", "3")):
            prefixed_symbol = f"SZ{symbol_6}"
        else:
            prefixed_symbol = symbol_6
        query = {
            "provider": self.provider_name,
            "endpoint": "company_profile",
            "symbol": symbol,
            "symbol_6": symbol_6,
        }
        if not symbol_6:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="雪球 company_profile 未提供有效代码",
            )

        try:
            payload = self._get_json(
                "https://stock.xueqiu.com/v5/stock/f10/cn/company.json",
                params={"symbol": prefixed_symbol},
            )
        except Exception as exc:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message=str(exc),
                degrade_reason="雪球 company_profile 不可用",
            )

        data = payload.get("data") if isinstance(payload, dict) else None
        company = data.get("company") if isinstance(data, dict) else None
        if not isinstance(company, dict):
            company = data if isinstance(data, dict) else None

        if not isinstance(company, dict):
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="雪球 company_profile 未返回公司信息",
            )

        listed_date = company.get("listed_date") or company.get("list_date")
        established_date = company.get("established_date") or company.get("found_date")
        if listed_date is None:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="雪球 company_profile 缺少上市日期",
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data={
                "code": symbol_6,
                "listed_date": listed_date,
                "established_date": established_date,
                "source": self.provider_name,
            },
            query_info=query,
        )
