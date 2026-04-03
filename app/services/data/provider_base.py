"""统一 data provider contract 基础定义。"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol


# ---------------------------------------------------------------------------
# 状态枚举
# ---------------------------------------------------------------------------


class ProviderStatus(str, Enum):
    OK = "ok"
    DEGRADED = "degraded"  # 返回了数据但存在质量降级
    UNAVAILABLE = "unavailable"  # provider 不可用（未接入/未配置）
    MISSING_DATA = "missing_data"  # 请求范围内无数据
    ERROR = "error"  # 调用失败


# ---------------------------------------------------------------------------
# 统一返回结构
# ---------------------------------------------------------------------------


@dataclass
class ProviderResult:
    """provider 统一返回结构。"""
    status: ProviderStatus
    data: Any = None
    query_info: dict[str, Any] = field(default_factory=dict)
    error_message: str | None = None
    degrade_reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == ProviderStatus.OK

    @property
    def available(self) -> bool:
        return self.status in (ProviderStatus.OK, ProviderStatus.DEGRADED)


# ---------------------------------------------------------------------------
# 查询 manifest（给回测/模拟盘追溯）
# ---------------------------------------------------------------------------


@dataclass
class QueryManifest:
    """一次 provider 查询的元信息，用于运行追溯。"""
    provider: str
    query_key: str
    params: dict[str, Any] = field(default_factory=dict)
    status: ProviderStatus = ProviderStatus.OK
    row_count: int | None = None
    error_message: str | None = None


# ---------------------------------------------------------------------------
# provider protocol（上层按此接口消费）
# ---------------------------------------------------------------------------


class MarketDataProvider(Protocol):
    """市场数据 provider 接口契约。"""

    provider_name: str

    def get_daily_bars(
            self,
            symbol: str,
            start_date: str,
            end_date: str,
            adjust: str = "hfq",
    ) -> ProviderResult:
        """获取历史日线数据。返回 DataFrame in data。"""
        ...

    def get_minute_bars(
            self,
            symbol: str,
            trade_date: str,
            freq: str = "1min",
    ) -> ProviderResult:
        """获取历史分钟线数据。"""
        ...

    def get_northbound_flow(
            self,
            trade_date: str,
    ) -> ProviderResult:
        """获取北向资金净买入数据。"""
        ...

    def get_dragon_tiger(
            self,
            trade_date: str,
    ) -> ProviderResult:
        """获取龙虎榜数据。"""
        ...

    def get_announcements(
            self,
            symbol: str,
            start_date: str,
            end_date: str,
    ) -> ProviderResult:
        """获取公告/新闻列表。"""
        ...

    def get_trade_calendar(
            self,
            start_date: str,
            end_date: str,
            exchange: str = "SSE",
    ) -> ProviderResult:
        """获取交易日历。"""
        ...

    def get_sector_stocks(
            self,
            sector: str,
    ) -> ProviderResult:
        """获取板块/行业股票成分列表。"""
        ...


class EventProvider(Protocol):
    """事件/文本数据 provider 接口契约。"""

    provider_name: str

    def fetch_events(
            self,
            symbol: str,
            trade_date: str,
    ) -> ProviderResult:
        """抓取指定标的当日事件文本列表。"""
        ...

    def score_event(
            self,
            event_fingerprint: str,
            raw_text: str,
            symbol: str,
            event_type: str,
    ) -> ProviderResult:
        """对单条事件进行 LLM 评分，返回 EventScoreResult。"""
        ...

    def get_frozen_score(
            self,
            event_fingerprint: str,
    ) -> ProviderResult:
        """从数据库读取已冻结的评分快照。"""
        ...
