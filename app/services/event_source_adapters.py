"""事件源适配器 Stub 实现

提供 baostock 和 akshare 两个日K行情数据源的 stub 适配器，
以及北向资金、公告事件、龙虎榜、社交情绪等接口预留。

这些 adapter 实现了 EventSource 协议，当前为 stub 状态，
后续接入真实 SDK 时只需替换内部实现即可。
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

from app.services.event_source_protocol import (
    DetectedEvent,
    DetectionParams,
    EventSourceType,
)

try:
    import pandas as pd
except ImportError:  # pragma: no cover
    pd = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


class BaostockKlineSource:
    """baostock 日K/分K行情数据源（Stub）

    后续接入 baostock SDK 后，可实时查询 A 股日K、周K、分K数据。
    数据不做本地存储，策略需要时实时查询。
    """

    @property
    def source_type(self) -> str:
        return EventSourceType.DAILY_KLINE

    @property
    def source_name(self) -> str:
        return "baostock 日K行情"

    def detect_events(self, params: DetectionParams) -> list[DetectedEvent]:
        logger.info(
            "[baostock stub] detect_events called: symbol=%s, range=%s~%s",
            params.symbol,
            params.start_date,
            params.end_date,
        )
        return []

    def get_historical_data(
        self, symbol: str, start: date, end: date
    ) -> Any:
        logger.info(
            "[baostock stub] get_historical_data: symbol=%s, range=%s~%s",
            symbol,
            start,
            end,
        )
        if pd is not None:
            return pd.DataFrame(
                columns=["date", "open", "high", "low", "close", "volume", "amount", "turn"]
            )
        return []

    def supports_realtime(self) -> bool:
        return False


class AkshareKlineSource:
    """akshare 日K/分K行情数据源（Stub）

    后续接入 akshare SDK 后，可实时查询 A 股行情、指数、ETF 等数据。
    数据不做本地存储，策略需要时实时查询。
    """

    @property
    def source_type(self) -> str:
        return EventSourceType.DAILY_KLINE

    @property
    def source_name(self) -> str:
        return "akshare 日K行情"

    def detect_events(self, params: DetectionParams) -> list[DetectedEvent]:
        logger.info(
            "[akshare stub] detect_events called: symbol=%s, range=%s~%s",
            params.symbol,
            params.start_date,
            params.end_date,
        )
        return []

    def get_historical_data(
        self, symbol: str, start: date, end: date
    ) -> Any:
        logger.info(
            "[akshare stub] get_historical_data: symbol=%s, range=%s~%s",
            symbol,
            start,
            end,
        )
        if pd is not None:
            return pd.DataFrame(
                columns=["date", "open", "high", "low", "close", "volume", "amount"]
            )
        return []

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
        logger.info("[northbound stub] detect_events: not implemented")
        return []

    def get_historical_data(
        self, symbol: str, start: date, end: date
    ) -> Any:
        logger.info("[northbound stub] get_historical_data: not implemented")
        if pd is not None:
            return pd.DataFrame(columns=["date", "net_buy_amount", "buy_amount", "sell_amount"])
        return []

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
        logger.info("[announcement stub] detect_events: not implemented")
        return []

    def get_historical_data(
        self, symbol: str, start: date, end: date
    ) -> Any:
        logger.info("[announcement stub] get_historical_data: not implemented")
        if pd is not None:
            return pd.DataFrame(columns=["date", "title", "content", "source", "sentiment_score"])
        return []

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
        logger.info("[dragon_tiger stub] detect_events: not implemented")
        return []

    def get_historical_data(
        self, symbol: str, start: date, end: date
    ) -> Any:
        logger.info("[dragon_tiger stub] get_historical_data: not implemented")
        if pd is not None:
            return pd.DataFrame(
                columns=["date", "symbol", "institution_name", "buy_amount", "sell_amount", "net_amount"]
            )
        return []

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
        if pd is not None:
            return pd.DataFrame(columns=["date", "symbol", "platform", "sentiment_score", "post_count"])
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
    register_event_source(BaostockKlineSource())
    register_event_source(AkshareKlineSource())
    register_event_source(NorthboundFlowSource())
    register_event_source(AnnouncementEventSource())
    register_event_source(DragonTigerSource())
    register_event_source(SocialSentimentSource())
    logger.info("Default event sources initialized: %s", list(_REGISTRY.keys()))
