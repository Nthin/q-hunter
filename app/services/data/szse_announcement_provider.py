"""深交所公告补充 provider。

通过深交所 www.szse.cn 官方 API 补充获取深市公告。仅作为巨潮 CnInfo
全市场公告主链的补充源（同源兜底），不覆盖沪市。

使用场景：巨潮 CnInfo szse 列失败 / 分页截断（DEGRADED / error_columns /
empty_columns / pages_per_column 截断）时才触发，不带入盘中高频热路径。
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import requests

from app.services.data.akshare_provider_base import _ApiCircuitBreaker

logger = logging.getLogger("data.szse")

_API_URL = "https://www.szse.cn/api/disc/announcement/annList"
_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://www.szse.cn/disclosure/listed/notice/index.html",
    "Accept": "application/json,text/plain,*/*",
    "Content-Type": "application/json",
}

_SZ_STOCK_PREFIXES = ("0", "3")
# qh 实测单日 szse ≈ 861 条（≈29 页）；CnInfo max_pages=20 会丢第 21~29 页约 270 条。
# 为真正补回被截断的尾部，翻页上限需覆盖单日全量；按 announceCount 提前终止，
# 仅在 CnInfo szse 截断/失败时盘后触发，带缓存(4h)/熔断/逐页 timeout。
_MAX_PAGES = 32


class SzseAnnouncementProvider:
    """深交所公告查询 provider，自带内存缓存 + 独立熔断 + 显式 timeout。"""

    def __init__(self) -> None:
        self._breaker = _ApiCircuitBreaker(
            failure_threshold=2,
            cooldown_seconds=15 * 60,
        )
        self._cache: dict[tuple[Any, ...], tuple[float, Any]] = {}

    # ------------------------------------------------------------------
    # 缓存
    # ------------------------------------------------------------------

    def _get_cache(self, key: tuple[Any, ...]) -> Any | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if time.time() > expires_at:
            del self._cache[key]
            return None
        return value

    def _set_cache(self, key: tuple[Any, ...], ttl: float, value: Any) -> None:
        self._cache[key] = (time.time() + ttl, value)

    # ------------------------------------------------------------------
    # 核心查询
    # ------------------------------------------------------------------

    def query_announcements(
        self,
        trade_date: str,
        target_symbols: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """查询深交所单日公告，返回 RawEventItem 兼容的 dict 列表。

        每条 dict: event_fingerprint, symbol, event_type, raw_text,
        source_url, publish_time, extra。

        参数
        ----
        trade_date : YYYY-MM-DD 格式
        target_symbols : 限定标的集（6 位代码），None 则不过滤
        """
        # 原始页按 trade_date 缓存（与 target_symbols 解耦）：不同策略组 target 集
        # 不同也能复用同一份网络抓取结果，避免每个调用方都付全额网络成本。
        return self.query_with_coverage(trade_date, target_symbols)[0]

    def query_with_coverage(
        self, trade_date: str, target_symbols: set[str] | None
    ) -> tuple[list[dict[str, Any]], bool]:
        raw_items, complete = self._get_raw_items(trade_date)
        if not raw_items:
            return [], complete

        from app.services.data.event_provider import (
            _classify_event,
            _make_fingerprint,
            _normalize_symbol_text,
        )

        events: list[dict[str, Any]] = []
        for item in raw_items:
            # 完整市场覆盖不能漏掉同一公告关联的第二只目标股票。
            raw_codes = item.get("secCode")
            codes = raw_codes if isinstance(raw_codes, (list, tuple)) else [raw_codes]
            for raw_code in dict.fromkeys(codes):
                event = self._row_to_event(
                    item,
                    raw_code,
                    trade_date,
                    target_symbols,
                    _make_fingerprint,
                    _classify_event,
                    _normalize_symbol_text,
                )
                if event is not None:
                    events.append(event)
        return events, complete

    def _get_raw_items(self, trade_date: str) -> tuple[list[dict[str, Any]], bool]:
        """抓取深交所单日全部页原始行，按 trade_date 缓存 4h；带熔断保护。"""
        cache_key = ("szse_ann_raw", trade_date)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        if self._breaker.is_open:
            logger.debug("SZSE 公告 provider 熔断中，跳过 | trade_date=%s", trade_date)
            return [], False

        try:
            raw_items: list[dict[str, Any]] = []
            page_error = False
            announce_count: int | None = None
            for page_num in range(1, _MAX_PAGES + 1):
                try:
                    page_items, page_total = self._fetch_page(trade_date, page_num)
                except Exception:
                    # 翻页失败保留已获取结果，不把整个链路判死
                    page_error = True
                    logger.debug(
                        "SZSE 公告第 %d 页获取失败 | trade_date=%s",
                        page_num,
                        trade_date,
                        exc_info=True,
                    )
                    break
                if announce_count is None and page_total is not None:
                    announce_count = page_total
                if not page_items:
                    break
                raw_items.extend(page_items)
                # 按 announceCount 提前终止，避免空跑到 _MAX_PAGES
                if announce_count is not None and len(raw_items) >= announce_count:
                    break
                # 逐页节流，避免 30+ 页连发触发 szse 限流
                time.sleep(0.3)

            if announce_count is not None and len(raw_items) < announce_count:
                logger.debug(
                    "SZSE 公告未取满 | trade_date=%s got=%d announceCount=%d max_pages=%d",
                    trade_date,
                    len(raw_items),
                    announce_count,
                    _MAX_PAGES,
                )

            # 仅当首页即网络失败且无任何数据时记一次熔断失败；否则视为成功（含合法空），
            # 否则页内 except + 无条件 record_success 会让熔断永不打开。
            if page_error and not raw_items:
                self._breaker.record_failure()
                return [], False

            self._breaker.record_success()
            complete = (
                not page_error
                and announce_count is not None
                and len(raw_items) >= announce_count
            )
            result = (raw_items, complete)
            self._set_cache(
                cache_key, ttl=4 * 60 * 60 if complete else 60, value=result
            )
            return result
        except Exception:
            self._breaker.record_failure()
            logger.debug(
                "SZSE 公告查询整体失败 | trade_date=%s", trade_date, exc_info=True
            )
            return [], False

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _fetch_page(
        self, trade_date: str, page_num: int
    ) -> tuple[list[dict[str, Any]], int | None]:
        """请求深交所单页公告，返回 (原始行列表, 单日公告总数 announceCount)。"""
        body = {
            "stock": [],
            "seDate": [trade_date, trade_date],
            "channelCode": ["listedNotice_disc"],
            "pageSize": 30,
            "pageNum": page_num,
        }
        resp = requests.post(
            _API_URL,
            json=body,
            headers=_HEADERS,
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            return [], None
        rows = data.get("data") or []
        if not isinstance(rows, list):
            rows = []
        total = data.get("announceCount")
        try:
            total = int(total) if total is not None else None
        except (TypeError, ValueError):
            total = None
        return rows, total

    @staticmethod
    def _row_to_event(
        row: dict[str, Any],
        raw_code: Any,
        trade_date: str,
        target_symbols: set[str] | None,
        _make_fingerprint,
        _classify_event,
        _normalize_symbol_text,
    ) -> dict[str, Any] | None:
        """单行 → RawEventItem 兼容 dict。"""
        sec_code_raw = str(raw_code or "").strip()
        if not sec_code_raw:
            return None

        # 归一化到 6 位代码
        symbol = _normalize_symbol_text(sec_code_raw)
        if not symbol:
            return None

        # 仅保留深市主板/创业板（0/3 开头），丢弃 B 股(2)/基金债券(1xxxxx)
        if not symbol.startswith(_SZ_STOCK_PREFIXES):
            return None

        if target_symbols is not None and symbol not in target_symbols:
            return None

        title = str(row.get("title", "")).strip()
        if not title:
            return None

        # 去除 HTML 标签（如 <em>），保证与 CnInfo isHLtitle 路径指纹一致
        clean_title = re.sub(r"<[^>]+>", "", title).strip()

        # 指纹第三参必须用 trade_date（不是 publishTime），与 CnInfo 保持一致
        event_fingerprint = _make_fingerprint(symbol, clean_title, trade_date)

        event_type, _, _ = _classify_event(clean_title)

        # 构建 source_url
        attach_path = str(row.get("attachPath", "")).strip()
        if attach_path:
            if not attach_path.startswith("/"):
                attach_path = "/" + attach_path
            source_url = f"https://disc.static.szse.cn/download{attach_path}"
        else:
            source_url = None

        publish_time = str(row.get("publishTime", "")).strip() or None

        return {
            "event_fingerprint": event_fingerprint,
            "symbol": symbol,
            "event_type": event_type,
            "raw_text": clean_title,
            "source_url": source_url,
            "publish_time": publish_time,
            "extra": {
                "source": "szse",
                "announcement_id": str(row.get("id") or row.get("annId", "")),
            },
        }
