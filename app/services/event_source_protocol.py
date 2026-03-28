"""事件源接入标准（EventSource Protocol）

定义所有事件源必须实现的接口契约，支持多源异构数据接入。
每个事件源对应一种数据渠道，可用于策略的信号检测与历史回测。

事件源分类：
- 盘口微观结构（Level-2 逐笔/订单簿）
- 日K/分K行情（baostock / akshare SDK）
- 北向资金流向
- 公告/新闻事件
- 龙虎榜数据
- 社交情绪
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Any, Protocol, runtime_checkable


class EventSourceType(str, Enum):
    """事件源类型枚举"""

    TICK_DATA = "tick_data"
    DAILY_KLINE = "daily_kline"
    MINUTE_KLINE = "minute_kline"
    NORTHBOUND_FLOW = "northbound_flow"
    ANNOUNCEMENT = "announcement"
    DRAGON_TIGER = "dragon_tiger"
    SOCIAL_SENTIMENT = "social_sentiment"


@dataclass
class DetectionParams:
    """事件检测参数"""

    symbol: str
    start_date: date
    end_date: date
    strategy_code: str | None = None
    thresholds: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class DetectedEvent:
    """检测到的事件"""

    event_id: str
    source_type: str
    symbol: str
    detected_at: datetime
    event_type_code: str
    severity: str = "medium"
    confidence: float = 0.0
    payload: dict[str, Any] = field(default_factory=dict)
    description: str = ""


@runtime_checkable
class EventSource(Protocol):
    """事件源接入标准协议

    每个事件源必须实现此接口，以便系统统一调度和管理。
    """

    @property
    def source_type(self) -> str:
        """事件源类型标识，如 "tick_data", "daily_kline", "northbound_flow" 等"""
        ...

    @property
    def source_name(self) -> str:
        """人可读的事件源名称"""
        ...

    def detect_events(self, params: DetectionParams) -> list[DetectedEvent]:
        """基于给定参数检测事件

        Args:
            params: 检测参数，包含标的、时间范围、阈值等

        Returns:
            检测到的事件列表
        """
        ...

    def get_historical_data(
        self, symbol: str, start: date, end: date
    ) -> Any:
        """获取历史数据（实时查询，不做本地存储）

        Args:
            symbol: 标的代码
            start: 开始日期
            end: 结束日期

        Returns:
            历史数据，通常为 pandas DataFrame（当 pandas 可用时）
        """
        ...

    def supports_realtime(self) -> bool:
        """是否支持实时数据接入"""
        ...
