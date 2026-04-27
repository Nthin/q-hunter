"""巨潮资讯网公告数据 provider。

通过巨潮公开 HTTP API 获取 A 股上市公司公告列表。
首选数据源，AkShare stock_notice_report 作为降级备选。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import requests

from app.services.data.provider_base import ProviderResult, ProviderStatus

logger = logging.getLogger("data.cninfo")

_API_URL = "http://www.cninfo.com.cn/new/hisAnnouncement/query"
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Content-Type": "application/x-www-form-urlencoded",
    "Accept": "application/json",
}


@dataclass
class CninfoAnnouncement:
    """巨潮公告结构化条目。"""

    sec_code: str
    sec_name: str
    title: str
    announcement_time: str  # ISO date (YYYY-MM-DD)
    announcement_id: str
    pdf_url: str | None = None
    column: str | None = None  # szse | sse
    extra: dict[str, Any] = field(default_factory=dict)


class CninfoProvider:
    """巨潮资讯网公告 API provider。"""

    provider_name = "cninfo"

    def __init__(self) -> None:
        self._cache: dict[tuple[Any, ...], tuple[float, ProviderResult]] = {}
        self._last_request_time: float = 0.0
        self._throttle_lock = threading.Lock()

    def _throttle(self) -> None:
        min_interval = 0.5
        with self._throttle_lock:
            now = time.monotonic()
            elapsed = now - self._last_request_time
            if elapsed < min_interval:
                time.sleep(min_interval - elapsed)
            self._last_request_time = time.monotonic()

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
        self, key: tuple[Any, ...], ttl: int, result: ProviderResult
    ) -> None:
        self._cache[key] = (time.time() + ttl, result)

    def query_announcements(
        self,
        symbol: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        page_size: int = 30,
    ) -> ProviderResult:
        """查询巨潮公告列表。

        Parameters
        ----------
        symbol : 6 位股票代码，None 则查全市场
        start_date / end_date : YYYY-MM-DD 格式
        page_size : 单页返回数量
        """
        se_date = ""
        if start_date and end_date:
            se_date = f"{start_date}~{end_date}"
        elif start_date:
            se_date = f"{start_date}~"
        elif end_date:
            se_date = f"~{end_date}"

        def _resolve_market_columns(code6: str | None) -> list[str]:
            if code6 is None:
                return ["szse", "sse"]
            if code6.startswith(("6", "9")) or code6.startswith(("688", "689", "900")):
                return ["sse", "szse"]
            if code6.startswith(("0", "2", "3")):
                return ["szse", "sse"]
            return ["szse", "sse"]

        stock = ""
        code6 = None
        if symbol:
            code6 = str(symbol).strip().zfill(6)
            stock = code6

        column_candidates = _resolve_market_columns(code6)
        cache_key = (
            "cninfo_ann_v2",
            stock or "*",
            se_date,
            page_size,
            tuple(column_candidates),
        )
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        query_info = {
            "provider": self.provider_name,
            "symbol": symbol,
            "start_date": start_date,
            "end_date": end_date,
            "column": column_candidates[0] if stock else "szse+sse",
            "column_candidates": column_candidates,
            "cache_key_version": "v2",
        }

        base_payload = {
            "pageNum": 1,
            "pageSize": page_size,
            "tabName": "fulltext",
            "plate": "",
            "stock": stock,
            "searchkey": "",
            "secid": "",
            "category": "",
            "trade": "",
            "seDate": se_date,
            "sortName": "",
            "sortType": "",
            "isHLtitle": "true",
        }

        def _build_announcements(
            raw_items: list[dict[str, Any]], column: str
        ) -> list[CninfoAnnouncement]:
            items: list[CninfoAnnouncement] = []
            for ann in raw_items:
                ts = ann.get("announcementTime")
                if isinstance(ts, (int, float)):
                    from datetime import datetime, timezone

                    dt = datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
                    ann_date = dt.strftime("%Y-%m-%d")
                else:
                    ann_date = str(ts) if ts else ""

                adj_url = ann.get("adjunctUrl", "")
                pdf_url = f"http://static.cninfo.com.cn/{adj_url}" if adj_url else None

                items.append(
                    CninfoAnnouncement(
                        sec_code=str(ann.get("secCode", "")).strip(),
                        sec_name=str(ann.get("secName", "")).strip(),
                        title=str(ann.get("announcementTitle", "")).strip(),
                        announcement_time=ann_date,
                        announcement_id=str(ann.get("announcementId", "")),
                        pdf_url=pdf_url,
                        column=str(ann.get("columnCode", column)),
                        extra={
                            "announcementTypeName": ann.get("announcementTypeName"),
                            "orgId": ann.get("orgId"),
                        },
                    )
                )
            return items

        def _query_column(column: str) -> dict[str, Any]:
            payload = {**base_payload, "column": column}
            try:
                self._throttle()
                resp = requests.post(
                    _API_URL, data=payload, headers=_HEADERS, timeout=15
                )
                resp.raise_for_status()
                data = resp.json()
                ann_items = _build_announcements(
                    data.get("announcements") or [], column
                )
                return {
                    "column": column,
                    "status": "ok" if ann_items else "empty",
                    "announcements": ann_items,
                    "count": len(ann_items),
                }
            except Exception as exc:
                return {
                    "column": column,
                    "status": "error",
                    "error": exc,
                    "error_type": type(exc).__name__,
                }

        query_order = column_candidates if stock else ["szse", "sse"]
        outcomes = [_query_column(column) for column in query_order]
        announcements: list[CninfoAnnouncement] = []
        failed_columns: list[str] = []
        empty_columns: list[str] = []
        error_columns: list[str] = []
        error_messages: list[str] = []

        for outcome in outcomes:
            column = str(outcome["column"])
            status = outcome["status"]
            if status == "ok":
                announcements.extend(outcome["announcements"])
            elif status == "empty":
                empty_columns.append(column)
                failed_columns.append(column)
            else:
                error_columns.append(column)
                failed_columns.append(column)
                exc = outcome["error"]
                error_messages.append(f"{column}:{type(exc).__name__}: {exc}")

        if not announcements:
            if error_columns and empty_columns:
                return ProviderResult(
                    status=ProviderStatus.ERROR,
                    query_info={
                        **query_info,
                        "failed_columns": failed_columns,
                        "error_columns": error_columns,
                        "empty_columns": empty_columns,
                    },
                    error_message="; ".join(error_messages)
                    if error_messages
                    else "巨潮公告查询失败",
                )
            if error_columns:
                return ProviderResult(
                    status=ProviderStatus.ERROR,
                    query_info={
                        **query_info,
                        "failed_columns": failed_columns,
                        "error_columns": error_columns,
                    },
                    error_message="; ".join(error_messages)
                    if error_messages
                    else "巨潮公告查询失败",
                )
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data=[],
                query_info={
                    **query_info,
                    "failed_columns": failed_columns,
                    "empty_columns": empty_columns,
                },
                degrade_reason="巨潮 API 返回空公告列表",
            )

        if failed_columns:
            status = ProviderStatus.DEGRADED
            degrade_reason = "巨潮公告查询部分列失败"
        else:
            status = ProviderStatus.OK
            degrade_reason = None

        result = ProviderResult(
            status=status,
            data=announcements,
            query_info={
                **query_info,
                "count": len(announcements),
                "failed_columns": failed_columns,
                "empty_columns": empty_columns,
                "error_columns": error_columns,
                "query_order": query_order,
            },
            degrade_reason=degrade_reason,
        )
        self._set_cache(
            cache_key, ttl=3600 if status == ProviderStatus.OK else 1800, result=result
        )
        return result
