"""事件源适配器

提供 baostock 和 akshare 两个日K行情数据源的适配器，
以及北向资金、公告事件、龙虎榜、社交情绪等接口预留。

这些 adapter 实现了 EventSource 协议，
后续接入真实 SDK 时只需替换内部实现即可。
"""

from __future__ import annotations

import importlib
import logging
import math
import re
from datetime import date, datetime
from typing import Any

from app.services.event_source_protocol import (
    DetectedEvent,
    DetectionParams,
    EventSourceType,
)

logger = logging.getLogger(__name__)


def _get_pandas_module():
    try:
        return importlib.import_module("pandas")
    except ImportError:
        return None


def _safe_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
        if math.isnan(parsed) or math.isinf(parsed):
            return None
        return parsed
    except (TypeError, ValueError):
        return None


def _safe_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "null"}:
        return ""
    return text


def _clamp_01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _normalize_date_key(value: Any) -> str:
    if value is None:
        return ""
    s = str(value).strip()
    if not s:
        return ""
    if " " in s:
        s = s.split(" ", 1)[0]
    if len(s) >= 10 and "-" in s:
        return s[:10].replace("-", "")
    return s.replace("/", "").replace("-", "")[:8]


def _to_iso_date(value: Any) -> str:
    key = _normalize_date_key(value)
    if len(key) == 8 and key.isdigit():
        return f"{key[:4]}-{key[4:6]}-{key[6:8]}"
    return str(value)[:10] if value is not None else ""


def _in_date_range(value: Any, start: date, end: date) -> bool:
    d = _normalize_date_key(value)
    return bool(d) and _normalize_date_key(start.isoformat()) <= d <= _normalize_date_key(end.isoformat())


def _to_records(data: Any) -> list[dict[str, Any]]:
    pd_module = _get_pandas_module()
    if pd_module is not None and isinstance(data, pd_module.DataFrame):
        return data.to_dict(orient="records")
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    return []


def _records_to_result(records: list[dict[str, Any]], columns: list[str]) -> Any:
    pd_module = _get_pandas_module()
    if pd_module is not None:
        if not records:
            return pd_module.DataFrame(columns=columns)
        return pd_module.DataFrame(records, columns=columns)
    return records


def _title_slug(title: str, limit: int = 24) -> str:
    text = (title or "").strip().lower()
    if not text:
        return "untitled"
    text = re.sub(r"\s+", "-", text)
    text = re.sub(r"[^0-9a-z\u4e00-\u9fff\-]+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-")
    return text[:limit] or "untitled"


def _classify_announcement(title: str, notice_type: str | None = None) -> str:
    raw_type = (notice_type or "").strip()
    if raw_type:
        if any(k in raw_type for k in ("业绩", "快报", "年报", "半年报")):
            return "earnings_preannouncement"
        if any(k in raw_type for k in ("增持", "减持", "回购")):
            return "shareholding_change"
        if any(k in raw_type for k in ("合同", "中标", "签署")):
            return "major_contract"
        if any(k in raw_type for k in ("调入", "调出", "样本", "成分股", "指数")):
            return "index_rebalance"

    t = title or ""
    if any(k in t for k in ("业绩预告", "快报", "年报", "半年报")):
        return "earnings_preannouncement"
    if any(k in t for k in ("增持", "减持", "回购")):
        return "shareholding_change"
    if any(k in t for k in ("重大合同", "中标", "签署")):
        return "major_contract"
    if any(k in t for k in ("调入", "调出", "样本", "成分股")):
        return "index_rebalance"
    return "other"


def _announcement_sentiment(title: str) -> str:
    t = title or ""
    pos = ("增长", "预增", "回购", "中标", "签署", "增持", "纳入", "调入")
    neg = ("下降", "预减", "亏损", "减持", "终止", "处罚", "风险", "调出")
    pos_hits = sum(1 for k in pos if k in t)
    neg_hits = sum(1 for k in neg if k in t)
    if pos_hits == 0 and neg_hits == 0:
        return "neutral"
    if pos_hits > neg_hits:
        return "positive"
    if neg_hits > pos_hits:
        return "negative"
    return "neutral"


class AkshareKlineSource:
    """akshare 日K/分K行情数据源

    通过 akshare SDK 实时查询 A 股行情、指数、ETF 等数据。
    查询结果可选缓存到本地 SQLite（由 ``akshare_cache_to_local`` 控制）。
    """

    @property
    def source_type(self) -> str:
        return EventSourceType.DAILY_KLINE

    @property
    def source_name(self) -> str:
        return "akshare 日K行情"

    def detect_events(self, params: DetectionParams) -> list[DetectedEvent]:
        logger.info(
            "[akshare] detect_events called: symbol=%s, range=%s~%s",
            params.symbol,
            params.start_date,
            params.end_date,
        )
        return []

    def get_historical_data(
        self, symbol: str, start: date, end: date
    ) -> Any:
        from app.services import akshare_market_data_provider as akp

        bars = akp.fetch_daily_bars(
            symbol, start.isoformat(), end.isoformat()
        )
        pd_module = _get_pandas_module()
        if pd_module is not None and bars:
            return pd_module.DataFrame(
                [
                    {
                        "date": b.trade_date,
                        "open": b.open,
                        "high": b.high,
                        "low": b.low,
                        "close": b.close,
                        "volume": b.volume,
                        "amount": b.amount,
                    }
                    for b in bars
                ]
            )
        if pd_module is not None:
            return pd_module.DataFrame(
                columns=["date", "open", "high", "low", "close", "volume", "amount"]
            )
        return bars

    def supports_realtime(self) -> bool:
        return False


class NorthboundFlowSource:
    """北向资金流向数据源（接口预留）"""

    @property
    def source_type(self) -> str:
        return EventSourceType.NORTHBOUND_FLOW

    @property
    def source_name(self) -> str:
        return "北向资金流向"

    def detect_events(self, params: DetectionParams) -> list[DetectedEvent]:
        data = self.get_historical_data(
            params.symbol,
            params.start_date,
            params.end_date,
        )
        records = _to_records(data)
        if not records:
            return []

        samples: list[dict[str, Any]] = []
        for row in records:
            net = _safe_float(row.get("net_buy_amount"))
            if net is None:
                continue
            samples.append(
                {
                    "date": _to_iso_date(row.get("date")),
                    "net_buy_amount": net,
                    "buy_amount": _safe_float(row.get("buy_amount")),
                    "sell_amount": _safe_float(row.get("sell_amount")),
                }
            )
        if not samples:
            return []

        values = [r["net_buy_amount"] for r in samples]
        mean = sum(values) / len(values)
        variance = sum((v - mean) ** 2 for v in values) / len(values)
        std = math.sqrt(variance)
        mean_abs = sum(abs(v) for v in values) / len(values)

        zscore_threshold = float(params.thresholds.get("zscore_threshold", 2.0))
        net_buy_multiple = float(params.thresholds.get("net_buy_multiple", 2.0))

        events: list[DetectedEvent] = []
        for row in samples:
            net = row["net_buy_amount"]
            zscore = (net - mean) / std if len(samples) >= 5 and std > 0 else 0.0
            zscore_hit = len(samples) >= 5 and abs(zscore) >= zscore_threshold
            multiple_base = mean_abs * net_buy_multiple if mean_abs > 0 else None
            multiple_hit = bool(multiple_base) and abs(net) >= float(multiple_base)
            if not (zscore_hit or multiple_hit):
                continue

            severity = "high" if abs(zscore) > 3 else "medium"
            if zscore_threshold > 0 and len(samples) >= 5:
                confidence = _clamp_01(abs(zscore) / zscore_threshold)
            elif multiple_base and multiple_base > 0:
                confidence = _clamp_01(abs(net) / multiple_base)
            else:
                confidence = 0.5

            dt = row["date"] or params.end_date.isoformat()
            events.append(
                DetectedEvent(
                    event_id=f"northbound::{params.symbol}::{dt}",
                    source_type=self.source_type,
                    symbol=params.symbol,
                    detected_at=datetime.now(),
                    event_type_code="northbound_flow",
                    severity=0.9 if abs(zscore) > 3 else 0.7,
                    confidence=confidence,
                    payload={
                        "date": dt,
                        "market_symbol": "NORTHBOUND_MARKET",
                        "requested_symbol": params.symbol,
                        "net_buy_amount": net,
                        "buy_amount": row.get("buy_amount"),
                        "sell_amount": row.get("sell_amount"),
                        "zscore": zscore,
                    },
                    description=f"北向资金净买额异常：{net:.2f}",
                )
            )
        return events

    def get_historical_data(
        self, symbol: str, start: date, end: date
    ) -> Any:
        from app.services import akshare_market_data_provider as akp

        columns = ["date", "net_buy_amount", "buy_amount", "sell_amount"]
        data = akp.fetch_northbound_flow(start.isoformat(), end.isoformat())
        records = []
        for row in _to_records(data):
            if not _in_date_range(row.get("date"), start, end):
                continue
            records.append(
                {
                    "date": _to_iso_date(row.get("date")),
                    "net_buy_amount": _safe_float(row.get("net_buy_amount")),
                    "buy_amount": _safe_float(row.get("buy_amount")),
                    "sell_amount": _safe_float(row.get("sell_amount")),
                }
            )
        return _records_to_result(records, columns)

    def supports_realtime(self) -> bool:
        return False


class AnnouncementEventSource:
    """公告/新闻事件数据源（接口预留）"""

    @property
    def source_type(self) -> str:
        return EventSourceType.ANNOUNCEMENT

    @property
    def source_name(self) -> str:
        return "公告/新闻事件"

    def detect_events(self, params: DetectionParams) -> list[DetectedEvent]:
        data = self.get_historical_data(
            params.symbol,
            params.start_date,
            params.end_date,
        )
        records = _to_records(data)
        if not records:
            return []

        risk_words = ("风险", "处罚", "亏损", "终止")
        events: list[DetectedEvent] = []
        for row in records:
            title = str(row.get("title") or "").strip()
            title = _safe_text(title)
            if not title:
                continue
            dt = _to_iso_date(row.get("date")) or params.end_date.isoformat()
            notice_type = _safe_text(row.get("notice_type")) or None
            notice_code = _safe_text(row.get("notice_code")) or None
            category = _classify_announcement(title, notice_type)
            sentiment = _announcement_sentiment(title)
            severity = "high" if any(w in title for w in risk_words) else "medium"
            if severity == "high":
                confidence = 0.9
                severity_score = 0.9
            elif sentiment == "neutral":
                confidence = 0.5
                severity_score = 0.5
            else:
                confidence = 0.7
                severity_score = 0.7

            events.append(
                DetectedEvent(
                    event_id=(
                        f"announcement::{notice_code or params.symbol or 'market'}::{dt}::{_title_slug(title)}"
                    ),
                    source_type=self.source_type,
                    symbol=params.symbol,
                    detected_at=datetime.now(),
                    event_type_code="announcement_event",
                    severity=severity_score,
                    confidence=confidence,
                    payload={
                        "date": dt,
                        "title": title,
                        "source": row.get("source") or "东方财富公告",
                        "notice_type": notice_type,
                        "notice_code": notice_code,
                        "category": category,
                        "sentiment": sentiment,
                    },
                    description=f"公告事件：{title}",
                )
            )
        return events

    def get_historical_data(
        self, symbol: str, start: date, end: date
    ) -> Any:
        from app.services import akshare_market_data_provider as akp

        columns = [
            "date",
            "title",
            "content",
            "source",
            "sentiment_score",
            "notice_code",
            "short_name",
            "notice_type",
        ]
        data = akp.fetch_announcement_items(symbol, start.isoformat(), end.isoformat())

        records: list[dict[str, Any]] = []
        for row in _to_records(data):
            records.append(
                {
                    "date": _to_iso_date(row.get("date")),
                    "title": str(row.get("title") or ""),
                    "content": str(row.get("content") or ""),
                    "source": str(row.get("source") or "东方财富公告"),
                    "sentiment_score": _safe_float(row.get("sentiment_score")),
                    "notice_code": row.get("notice_code"),
                    "short_name": row.get("short_name"),
                    "notice_type": row.get("notice_type"),
                }
            )
        return _records_to_result(records, columns)

    def supports_realtime(self) -> bool:
        return False


class DragonTigerSource:
    """龙虎榜数据源（接口预留）"""

    @property
    def source_type(self) -> str:
        return EventSourceType.DRAGON_TIGER

    @property
    def source_name(self) -> str:
        return "龙虎榜数据"

    def detect_events(self, params: DetectionParams) -> list[DetectedEvent]:
        data = self.get_historical_data(
            params.symbol,
            params.start_date,
            params.end_date,
        )
        records = _to_records(data)
        if not records:
            return []

        threshold = float(params.thresholds.get("net_amount_threshold", 50_000_000))
        by_date: dict[str, list[dict[str, Any]]] = {}
        for row in records:
            dt = _to_iso_date(row.get("date"))
            if not dt:
                continue
            by_date.setdefault(dt, []).append(row)

        events: list[DetectedEvent] = []
        for dt, rows in by_date.items():
            institution_nets: list[dict[str, Any]] = []
            total_net = 0.0
            qualifying_institutions: list[dict[str, Any]] = []
            for row in rows:
                net = _safe_float(row.get("net_amount")) or 0.0
                total_net += net
                institution_name = _safe_text(row.get("institution_name"))
                institution_type = _safe_text(row.get("institution_type"))
                if "机构" not in institution_type and "机构" not in institution_name:
                    continue
                item = {
                    "institution_name": institution_name,
                    "institution_type": institution_type,
                    "net_amount": net,
                }
                institution_nets.append(item)
                if net >= threshold:
                    qualifying_institutions.append(item)

            if not qualifying_institutions:
                continue

            max_net_buy = max(item["net_amount"] for item in qualifying_institutions)

            top_institutions = sorted(
                qualifying_institutions,
                key=lambda x: _safe_float(x.get("net_amount")) or 0.0,
                reverse=True,
            )[:5]

            events.append(
                DetectedEvent(
                    event_id=f"dragon_tiger::{params.symbol}::{dt}",
                    source_type=self.source_type,
                    symbol=params.symbol,
                    detected_at=datetime.now(),
                    event_type_code="dragon_tiger",
                    severity=0.9 if max_net_buy >= threshold * 2 else 0.7,
                    confidence=_clamp_01(max_net_buy / threshold) if threshold > 0 else 1.0,
                    payload={
                        "date": dt,
                        "net_amount": total_net,
                        "institution_count": len(rows),
                        "max_net_buy_amount": max_net_buy,
                        "qualifying_institutions": qualifying_institutions,
                        "top_institutions": top_institutions,
                    },
                    description=f"龙虎榜机构净买入异常：{max_net_buy:.2f}",
                )
            )
        return events

    def get_historical_data(
        self, symbol: str, start: date, end: date
    ) -> Any:
        from app.services import akshare_market_data_provider as akp

        columns = [
            "date",
            "symbol",
            "institution_name",
            "institution_type",
            "buy_amount",
            "sell_amount",
            "net_amount",
        ]
        data = akp.fetch_dragon_tiger_details(symbol, start.isoformat(), end.isoformat())

        records: list[dict[str, Any]] = []
        for row in _to_records(data):
            records.append(
                {
                    "date": _to_iso_date(row.get("date")),
                    "symbol": str(row.get("symbol") or symbol),
                    "institution_name": _safe_text(row.get("institution_name")),
                    "institution_type": _safe_text(row.get("institution_type")),
                    "buy_amount": _safe_float(row.get("buy_amount")),
                    "sell_amount": _safe_float(row.get("sell_amount")),
                    "net_amount": _safe_float(row.get("net_amount")),
                }
            )
        return _records_to_result(records, columns)

    def supports_realtime(self) -> bool:
        return False


class SocialSentimentSource:
    """社交情绪数据源（接口预留）"""

    @property
    def source_type(self) -> str:
        return EventSourceType.SOCIAL_SENTIMENT

    @property
    def source_name(self) -> str:
        return "社交情绪"

    def detect_events(self, params: DetectionParams) -> list[DetectedEvent]:
        logger.info("[social_sentiment stub] detect_events: not implemented")
        return []

    def get_historical_data(
        self, symbol: str, start: date, end: date
    ) -> Any:
        logger.info("[social_sentiment stub] get_historical_data: not implemented")
        pd_module = _get_pandas_module()
        if pd_module is not None:
            return pd_module.DataFrame(columns=["date", "symbol", "platform", "sentiment_score", "post_count"])
        return []

    def supports_realtime(self) -> bool:
        return False


# ── 事件源注册表 ──────────────────────────────────────────────

_REGISTRY: dict[str, Any] = {}


def register_event_source(source: Any) -> None:
    """注册一个事件源实例到全局注册表"""
    _REGISTRY[source.source_type] = source


def get_event_source(source_type: str) -> Any | None:
    """根据类型获取已注册的事件源"""
    return _REGISTRY.get(source_type)


# Mapping from strategy event_type_code to EventSourceType registry keys
_EVENT_TYPE_TO_SOURCE_KEY: dict[str, str] = {
    "daily_kline": EventSourceType.DAILY_KLINE,
    "northbound_flow": EventSourceType.NORTHBOUND_FLOW,
    "announcement_event": EventSourceType.ANNOUNCEMENT,
    "dragon_tiger": EventSourceType.DRAGON_TIGER,
}


def get_event_source_by_type(event_type_code: str) -> Any | None:
    """根据策略的 event_type_code 查找对应的事件源适配器。

    处理 event_type_code 与 EventSourceType 之间的映射差异，
    例如策略使用 'announcement_event' 但适配器注册为 'announcement'。
    """
    source_key = _EVENT_TYPE_TO_SOURCE_KEY.get(event_type_code, event_type_code)
    return _REGISTRY.get(source_key)


def list_event_sources() -> list[dict[str, str]]:
    """列出所有已注册的事件源"""
    return [
        {
            "source_type": s.source_type,
            "source_name": s.source_name,
            "supports_realtime": s.supports_realtime(),
        }
        for s in _REGISTRY.values()
    ]


def init_default_event_sources() -> None:
    """初始化默认事件源（所有 stub adapter）"""
    register_event_source(AkshareKlineSource())
    register_event_source(NorthboundFlowSource())
    register_event_source(AnnouncementEventSource())
    register_event_source(DragonTigerSource())
    # SocialSentimentSource 尚未实现，暂不注册以避免误用
    # register_event_source(SocialSentimentSource())
    logger.info("Default event sources initialized: %s", list(_REGISTRY.keys()))
