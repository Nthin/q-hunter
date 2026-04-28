"""P1-2: 新闻事件覆盖采集 provider。

第一阶段只作软信号，不进硬过滤链路（hard_filter_ready=False）。
所有新闻条目转换为 RawEventItem，event_type 由 _classify_event 初步分类。

来源路由：
  fetch_stock_news:  AkShare stock_news_em → 新浪财经 → MISSING_DATA
  fetch_market_news: 东财快讯 → 新浪滚动新闻 → MISSING_DATA

缓存 TTL：盘中 ≤ 15 分钟；盘后当日有效。
"""

from __future__ import annotations

import hashlib
import logging
import time
from typing import Any

import requests

from app.services.data.provider_base import ProviderResult, ProviderStatus

logger = logging.getLogger("data.news_provider")

_SINA_ROLL_URL = "https://feed.mix.sina.com.cn/api/roll/get"
_EASTMONEY_NEWS_URL = (
    "https://np-cmsout.eastmoney.com/api/emarticle/getarticlelist"
)

_DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json,text/plain,*/*",
}

# 盘中缓存 TTL（秒）
_INTRADAY_TTL = 15 * 60
# 当日缓存 TTL（秒）
_DAILY_TTL = 24 * 60 * 60


def _make_news_fingerprint(symbol: str, title: str, ctime: str) -> str:
    raw = f"{symbol}|{title}|{ctime}"
    return hashlib.md5(raw.encode()).hexdigest()


def _classify_news(title: str) -> str:
    """基于关键词对新闻标题做初步分类，返回 event_type 字符串。"""
    # 延迟导入避免循环依赖
    from app.services.data.event_provider import _classify_event

    event_type, _, _ = _classify_event(title)
    return event_type


class NewsProvider:
    """新闻事件覆盖采集 provider（P1-2）。

    第一阶段仅作软信号，不进硬过滤链路。
    """

    provider_name = "news_provider"

    def __init__(
        self,
        *,
        timeout: float = 6.0,
        failure_threshold: int = 2,
        recovery_interval_seconds: float = 15 * 60,
    ) -> None:
        self._timeout = timeout
        self._failure_count = 0
        self._failure_threshold = failure_threshold
        self._recovery_interval_seconds = recovery_interval_seconds
        self._last_failure_at = 0.0
        self._unhealthy = False
        self._cache: dict[tuple[Any, ...], tuple[float, ProviderResult]] = {}

    def _can_attempt(self) -> bool:
        if not self._unhealthy:
            return True
        return (time.monotonic() - self._last_failure_at) >= self._recovery_interval_seconds

    def _record_failure(self) -> None:
        self._failure_count += 1
        if self._failure_count >= self._failure_threshold:
            self._unhealthy = True
            self._last_failure_at = time.monotonic()

    def _record_success(self) -> None:
        self._failure_count = 0
        self._unhealthy = False
        self._last_failure_at = 0.0

    def _get_cache(self, key: tuple[Any, ...]) -> ProviderResult | None:
        cached = self._cache.get(key)
        if cached is None:
            return None
        expire_ts, result = cached
        if time.time() >= expire_ts:
            self._cache.pop(key, None)
            return None
        return result

    def _set_cache(
        self, key: tuple[Any, ...], result: ProviderResult, ttl: float
    ) -> None:
        self._cache[key] = (time.time() + ttl, result)

    def _get_json(self, url: str, *, params: dict[str, Any], headers: dict[str, str] | None = None) -> dict[str, Any]:
        resp = requests.get(
            url,
            params=params,
            headers=headers or _DEFAULT_HEADERS,
            timeout=self._timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict):
            raise RuntimeError("响应不是 JSON object")
        return payload

    # ------------------------------------------------------------------
    # 个股新闻
    # ------------------------------------------------------------------

    def fetch_stock_news(
        self,
        symbol: str,
        *,
        max_items: int = 20,
        use_cache: bool = True,
    ) -> ProviderResult:
        """获取个股新闻列表，返回 list[RawEventItem]。

        路由：AkShare stock_news_em → 新浪财经个股新闻 → MISSING_DATA
        """
        from app.services.data.event_provider import RawEventItem

        query: dict[str, Any] = {
            "provider": self.provider_name,
            "operation": "fetch_stock_news",
            "symbol": symbol,
            "max_items": max_items,
        }
        cache_key = ("stock_news", symbol, max_items)
        if use_cache:
            cached = self._get_cache(cache_key)
            if cached is not None:
                return cached

        items: list[RawEventItem] = []

        # 主链路：AkShare stock_news_em
        if self._can_attempt():
            try:
                import akshare as ak

                df = ak.stock_news_em(symbol=symbol)
                if df is not None and not df.empty:
                    self._record_success()
                    for _, row in df.head(max_items).iterrows():
                        title = str(row.get("新闻标题") or row.get("title") or "").strip()
                        if not title:
                            continue
                        ctime = str(row.get("发布时间") or row.get("ctime") or "").strip()
                        fp = _make_news_fingerprint(symbol, title, ctime)
                        event_type = _classify_news(title)
                        items.append(
                            RawEventItem(
                                event_fingerprint=fp,
                                symbol=str(symbol).zfill(6),
                                event_type=event_type,
                                raw_text=title,
                                publish_time=ctime or None,
                                extra={"source": "akshare_stock_news_em", "news_type": "stock"},
                            )
                        )
                else:
                    self._record_failure()
            except Exception:
                logger.debug("fetch_stock_news AkShare 失败，降级新浪 | symbol=%s", symbol, exc_info=True)
                self._record_failure()

        # fallback：新浪财经个股新闻（若 AkShare 未返回数据）
        if not items and self._can_attempt():
            try:
                payload = self._get_json(
                    _SINA_ROLL_URL,
                    params={
                        "pagetype": "6",
                        "lid": "2515",
                        "num": str(max_items),
                        "format": "json",
                        "q": symbol,
                    },
                )
                result_data = (payload.get("result") or {}).get("data") or []
                if isinstance(result_data, list) and result_data:
                    self._record_success()
                    for item in result_data[:max_items]:
                        title = str(item.get("title") or "").strip()
                        if not title:
                            continue
                        ctime = str(item.get("ctime") or "").strip()
                        fp = _make_news_fingerprint(symbol, title, ctime)
                        event_type = _classify_news(title)
                        items.append(
                            RawEventItem(
                                event_fingerprint=fp,
                                symbol=str(symbol).zfill(6),
                                event_type=event_type,
                                raw_text=title,
                                publish_time=ctime or None,
                                extra={"source": "sina_stock_news", "news_type": "stock"},
                            )
                        )
                else:
                    self._record_failure()
            except Exception:
                logger.debug("fetch_stock_news 新浪也失败 | symbol=%s", symbol, exc_info=True)
                self._record_failure()

        if not items:
            result = ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data=[],
                query_info=query,
                degrade_reason=f"个股 {symbol} 新闻数据不可用（AkShare + 新浪均失败）",
            )
            if use_cache:
                self._set_cache(cache_key, result, ttl=60.0)
            return result

        result = ProviderResult(
            status=ProviderStatus.OK,
            data=items,
            query_info={**query, "count": len(items)},
        )
        if use_cache:
            self._set_cache(cache_key, result, ttl=float(_INTRADAY_TTL))
        return result

    # ------------------------------------------------------------------
    # 市场级财经快讯
    # ------------------------------------------------------------------

    def fetch_market_news(
        self,
        *,
        max_items: int = 50,
        use_cache: bool = True,
    ) -> ProviderResult:
        """获取市场级财经快讯，返回 list[RawEventItem]。

        路由：东财快讯 → 新浪滚动新闻 → MISSING_DATA
        """
        from app.services.data.event_provider import RawEventItem

        query: dict[str, Any] = {
            "provider": self.provider_name,
            "operation": "fetch_market_news",
            "max_items": max_items,
        }
        cache_key = ("market_news", max_items)
        if use_cache:
            cached = self._get_cache(cache_key)
            if cached is not None:
                return cached

        items: list[RawEventItem] = []

        # 主链路：东财快讯
        if self._can_attempt():
            try:
                payload = self._get_json(
                    _EASTMONEY_NEWS_URL,
                    params={
                        "client": "wap",
                        "type": "news",
                        "topicType": "",
                        "page": "1",
                        "pageSize": str(max_items),
                    },
                    headers={**_DEFAULT_HEADERS, "Referer": "https://www.eastmoney.com/"},
                )
                news_list = payload.get("data") or payload.get("result") or []
                if isinstance(news_list, list) and news_list:
                    self._record_success()
                    for item in news_list[:max_items]:
                        title = str(item.get("title") or item.get("Title") or "").strip()
                        if not title:
                            continue
                        ctime = str(item.get("publishDate") or item.get("PublishDate") or "").strip()
                        fp = _make_news_fingerprint("MARKET", title, ctime)
                        event_type = _classify_news(title)
                        items.append(
                            RawEventItem(
                                event_fingerprint=fp,
                                symbol="MARKET",
                                event_type=event_type,
                                raw_text=title,
                                publish_time=ctime or None,
                                extra={"source": "eastmoney_flash_news", "news_type": "market"},
                            )
                        )
                else:
                    self._record_failure()
            except Exception:
                logger.debug("fetch_market_news 东财快讯失败，降级新浪", exc_info=True)
                self._record_failure()

        # fallback：新浪财经滚动新闻
        if not items and self._can_attempt():
            try:
                payload = self._get_json(
                    _SINA_ROLL_URL,
                    params={
                        "pagetype": "6",
                        "lid": "2515",
                        "num": str(max_items),
                        "format": "json",
                    },
                )
                result_data = (payload.get("result") or {}).get("data") or []
                if isinstance(result_data, list) and result_data:
                    self._record_success()
                    for item in result_data[:max_items]:
                        title = str(item.get("title") or "").strip()
                        if not title:
                            continue
                        ctime = str(item.get("ctime") or "").strip()
                        fp = _make_news_fingerprint("MARKET", title, ctime)
                        event_type = _classify_news(title)
                        items.append(
                            RawEventItem(
                                event_fingerprint=fp,
                                symbol="MARKET",
                                event_type=event_type,
                                raw_text=title,
                                publish_time=ctime or None,
                                extra={"source": "sina_roll_news", "news_type": "market"},
                            )
                        )
                else:
                    self._record_failure()
            except Exception:
                logger.debug("fetch_market_news 新浪滚动新闻也失败", exc_info=True)
                self._record_failure()

        if not items:
            result = ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data=[],
                query_info=query,
                degrade_reason="市场级财经快讯不可用（东财 + 新浪均失败）",
            )
            if use_cache:
                self._set_cache(cache_key, result, ttl=60.0)
            return result

        result = ProviderResult(
            status=ProviderStatus.OK,
            data=items,
            query_info={**query, "count": len(items)},
        )
        if use_cache:
            self._set_cache(cache_key, result, ttl=float(_INTRADAY_TTL))
        return result
