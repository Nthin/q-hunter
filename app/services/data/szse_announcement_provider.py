"""深交所公告补充 provider。

通过深交所 www.szse.cn 官方 API 补充获取深市公告。仅作为巨潮 CnInfo
全市场公告主链的补充源（同源兜底），不覆盖沪市。

使用场景：巨潮 CnInfo szse 列失败 / 分页截断（DEGRADED / error_columns /
empty_columns / pages_per_column 截断）时才触发，不带入盘中高频热路径。
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field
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
_PAGE_SIZE = 30


@dataclass
class _DayPages:
    # 只把连续核实的整页纳入断点；异常页的阳性可用，但不得计入查全。
    rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    partial: list[dict[str, Any]] = field(default_factory=list)
    total: int | None = None
    pages: int = 0
    reason: str = "pending"
    running: bool = False
    expires: float = 0.0
    elapsed: float = 0.0
    start_page: int = 1

    def snapshot(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return [*self.rows.values(), *self.partial], {
            "complete": self.reason == "complete",
            "reason": self.reason,
            "pages": self.pages,
            "total": self.total,
            "unique_rows": len(self.rows),
            "start_page": self.start_page,
            "elapsed_seconds": round(self.elapsed, 3),
        }


class SzseAnnouncementProvider:
    """深交所公告查询 provider，自带内存缓存 + 独立熔断 + 显式 timeout。"""

    def __init__(self) -> None:
        self._breaker = _ApiCircuitBreaker(
            failure_threshold=2,
            cooldown_seconds=15 * 60,
        )
        self._cache: dict[str, _DayPages] = {}
        # 锁只保护领取及快照发布；请求、节流、事件转换均不持锁。
        self._lock = threading.Lock()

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
        events, witness = self._query(trade_date, target_symbols, background=False)
        return events, witness["complete"]

    def query_intraday(
        self, trade_date: str, target_symbols: set[str] | None
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """盘中不等待网络；返回本次读取时已发布的原页及同一截面的见证。"""
        return self._query(trade_date, target_symbols, background=True)

    def _query(
        self, trade_date: str, target_symbols: set[str] | None, *, background: bool
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        from app.services.data.event_provider import (
            _classify_event,
            _make_fingerprint,
            _normalize_symbol_text,
        )

        raw_items, witness = self._get_raw_items(trade_date, background=background)
        events: list[dict[str, Any]] = []
        for item in raw_items:
            # 完整市场覆盖不能漏掉同一公告关联的第二只目标股票。
            raw_codes = item.get("secCode")
            codes = raw_codes if isinstance(raw_codes, (list, tuple)) else [raw_codes]
            for raw_code in dict.fromkeys(str(c) for c in codes if c is not None):
                # 异常页也可能包含可用公告，但不能把残缺代码补零映射到另一只股票。
                if not re.fullmatch(r"[0-9]{6}", raw_code):
                    continue
                try:
                    event = self._row_to_event(
                        item,
                        raw_code,
                        trade_date,
                        target_symbols,
                        _make_fingerprint,
                        _classify_event,
                        _normalize_symbol_text,
                    )
                except Exception:
                    logger.warning(
                        "深交所公告转换失败 | date=%s symbol=%s",
                        trade_date,
                        raw_code,
                        exc_info=True,
                    )
                    witness.update(complete=False, reason="conversion_error")
                    continue
                if event is not None:
                    events.append(event)
        return events, witness

    def _get_raw_items(
        self, trade_date: str, *, background: bool
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        with self._lock:
            now = time.monotonic()
            day = self._cache.get(trade_date)
            if day and (day.running or now < day.expires):
                return day.snapshot()
            if self._breaker.is_open:
                rows, witness = (day or _DayPages()).snapshot()
                return rows, {**witness, "reason": "circuit_open", "complete": False}
            # 完整快照过期或上游换了截面才能从头建。普通断页延续已核实的前缀。
            if not day or day.reason in {"complete", "total_changed"}:
                day = _DayPages()
                self._cache[trade_date] = day
            for key, old in list(self._cache.items()):
                if key != trade_date and not old.running and now >= old.expires:
                    del self._cache[key]
            day.running = True
            day.reason = "fetching"
            day.start_page = day.pages + 1
            day.elapsed = 0.0
            if background:
                try:
                    threading.Thread(
                        target=self._refresh,
                        args=(trade_date, day),
                        name="szse-announcements",
                        daemon=True,
                    ).start()
                except RuntimeError:
                    day.running = False
                    day.reason = "start_failed"
                    logger.exception("深交所公告补页线程未启动 | date=%s", trade_date)
                return day.snapshot()
        self._refresh(trade_date, day)
        with self._lock:
            return day.snapshot()

    def _refresh(self, trade_date: str, day: _DayPages) -> None:
        started = time.monotonic()
        reason = "interrupted"
        try:
            while True:
                n = day.pages + 1
                rows, total = self._fetch_page(trade_date, n)
                if total is None or total < 0:
                    reason = "missing_total"
                elif day.total not in (None, total):
                    reason = "total_changed"
                elif len(rows) != min(_PAGE_SIZE, total - len(day.rows)):
                    reason = "page_size_mismatch"
                else:
                    reason = "valid"
                page = {}
                positives = []
                for row in rows:
                    if not isinstance(row, dict):
                        if reason == "valid":
                            reason = "invalid_row"
                        continue
                    key = row.get("id") or row.get("annId")
                    identity = str(key).strip() if type(key) in (str, int) else ""
                    published = str(row.get("publishTime") or "")[:10]
                    codes = row.get("secCode")
                    codes = codes if isinstance(codes, list) else [codes]
                    title = row.get("title")
                    title = (
                        re.sub(r"<[^>]+>", "", title).strip()
                        if isinstance(title, str)
                        else ""
                    )
                    duplicate = identity in day.rows or identity in page
                    if not duplicate and title and published in ("", trade_date):
                        positives.append(row)
                    if (
                        not identity
                        or duplicate
                        or not title
                        or published not in ("", trade_date)
                        or not codes
                        or not all(re.fullmatch(r"[0-9]{6}", str(c)) for c in codes)
                    ):
                        if reason == "valid":
                            reason = "invalid_or_duplicate_row"
                        continue
                    page[identity] = row
                with self._lock:
                    if reason != "valid":
                        day.partial = positives
                        break
                    day.total = total
                    day.rows.update(page)
                    day.partial.clear()
                    day.pages = n
                    day.elapsed = time.monotonic() - started
                    if len(day.rows) == total:
                        reason = "complete"
                        break
                time.sleep(0.3)
        except Exception as exc:
            reason = type(exc).__name__
            logger.warning(
                "深交所公告请求中断 | date=%s page=%s",
                trade_date,
                day.pages + 1,
                exc_info=True,
            )
        finally:
            with self._lock:
                day.running = False
                day.elapsed = time.monotonic() - started
                day.reason = reason
                day.expires = time.monotonic() + (
                    4 * 3600 if reason == "complete" else 60
                )
                if reason == "complete" or day.pages >= day.start_page:
                    self._breaker.record_success()
                else:
                    self._breaker.record_failure()
                witness = day.snapshot()[1]
            logger.info("深交所公告补页结束 | date=%s progress=%s", trade_date, witness)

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
            "pageSize": _PAGE_SIZE,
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
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            raise ValueError("invalid SZSE announcement page")
        total = data.get("announceCount")
        if isinstance(total, str) and total.isdecimal():
            total = int(total)
        return data["data"], total if type(total) is int else None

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


# 服务对象按轮新建，不能让补页任务的生命周期依赖某一轮是否拿到可评分公告。
# 只共享按日期隔离的交易所原件；盘后仍通过独立实例同步取数。
intraday_szse = SzseAnnouncementProvider()
