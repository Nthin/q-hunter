"""上交所披露补充源：仅完整的同一日、同一市场分页可证明没有公告。"""

from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import urljoin

import requests

from app.services.data.cninfo_provider import CninfoAnnouncement

logger = logging.getLogger("data.sse_announcements")
_URL = "https://query.sse.com.cn/security/stock/queryCompanyBulletin.do"
_HEADERS = {"Referer": "https://www.sse.com.cn/", "User-Agent": "Mozilla/5.0"}


class SseAnnouncementProvider:
    def __init__(self) -> None:
        # 缓存的是本日市场原件，不把上一批的目标名单当全市场。
        self._day = ""
        self._expires = 0.0
        self._snapshot: tuple[list[CninfoAnnouncement], dict[str, Any]] | None = None

    def fetch(self, day: str) -> tuple[list[CninfoAnnouncement], dict[str, Any]]:
        if (
            self._snapshot is not None
            and self._day == day
            and time.monotonic() < self._expires
        ):
            return self._snapshot
        size = 100
        records = {}
        total = None
        pages = 0
        reason = "page_limit"
        for n in range(1, 101):
            params = {
                "isPagination": "true",
                "productId": "",
                "keyWord": "",
                "securityType": "0101,120100,020100,020200,120200",
                "beginDate": day,
                "endDate": day,
                "pageHelp.pageSize": size,
                "pageHelp.pageNo": n,
                "pageHelp.beginPage": n,
                "pageHelp.endPage": n,
                "pageHelp.cacheSize": 1,
            }
            try:
                response = requests.get(
                    _URL, params=params, headers=_HEADERS, timeout=5
                )
                response.raise_for_status()
                page = response.json()["pageHelp"]
                count, last, rows = page["total"], page["pageCount"], page["data"]
                if (
                    type(count) is not int
                    or count < 0
                    or type(last) is not int
                    or page["pageNo"] != n
                    or page["pageSize"] != size
                    or last
                    not in ({0, 1} if count == 0 else {(count + size - 1) // size})
                    or not isinstance(rows, list)
                    or total not in (None, count)
                ):
                    reason = "page_mismatch"
                    break
                total = count
                pages += 1
                valid = len(rows) == min(size, max(0, total - (n - 1) * size))
                for row in rows:
                    if not isinstance(row, dict):
                        valid = False
                        continue
                    code, title, path = (
                        str(row.get(k) or "").strip()
                        for k in ("SECURITY_CODE", "TITLE", "URL")
                    )
                    identity = (code, path)
                    if (
                        row.get("SSEDATE") != day
                        or len(code) != 6
                        or not code.isdigit()
                        or not code.startswith(("6", "9"))
                        or not title
                        or not path
                        or identity in records
                    ):
                        valid = False
                        continue
                    records[identity] = CninfoAnnouncement(
                        sec_code=code,
                        sec_name=str(row.get("SECURITY_NAME") or ""),
                        title=title,
                        announcement_time=day,
                        announcement_id=path,
                        pdf_url=urljoin("https://www.sse.com.cn/", path),
                        column="sse",
                    )
                if not valid:
                    reason = "incomplete_or_duplicate_rows"
                    break
                if n >= last:
                    reason = "complete" if len(records) == count else "count_mismatch"
                    break
            except (
                requests.RequestException,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
            ) as exc:
                reason = type(exc).__name__
                logger.warning(
                    "上交所公告分页未完成 | date=%s page=%s reason=%s", day, n, reason
                )
                break
        witness = {
            "complete": reason == "complete",
            "reason": reason,
            "pages": pages,
            "total": total,
            "unique_rows": len(records),
        }
        self._snapshot = (list(records.values()), witness)
        self._day = day
        self._expires = time.monotonic() + (900 if witness["complete"] else 60)
        return self._snapshot
