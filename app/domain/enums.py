"""领域枚举定义（字符串枚举）。

说明：
- 本文件仅提供语义化枚举常量，当前数据库列类型保持 String，不做 Enum 列迁移。
- 各枚举值与现有 service / bridge 返回值对齐，便于后续逐步替换硬编码字符串。
"""

from __future__ import annotations

from enum import StrEnum


class SessionStatus(StrEnum):
    """会话状态。

    对应模型字段：
    - ``app.db.models.PaperTradingSession.status``
    """

    ACTIVE = "active"
    PAUSED = "paused"
    CLOSED = "closed"
    COMPLETED = "completed"
    TERMINATED = "terminated"
    ERROR = "error"


class TradeDirection(StrEnum):
    """交易方向。

    对应模型字段：
    - ``app.db.models.PaperTrade.direction``
    - ``app.db.models.BacktestTrade.direction``
    """

    BUY = "buy"
    SELL = "sell"


class TradeOrderStatus(StrEnum):
    """订单状态。

    对应模型字段：
    - ``app.db.models.PaperTrade.order_status``
    """

    PENDING = "pending"
    SUBMITTED = "submitted"
    PENDING_NEW = "pending_new"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    PENDING_CANCEL = "pending_cancel"
    SUBMISSION_UNKNOWN = "submission_unknown"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    BRIDGE_ERROR = "bridge_error"
    PRICE_REJECTED = "price_rejected"
    SUSPENDED = "suspended"
    EXPIRED = "expired"
    PARTIALLY_CANCELLED = "partially_cancelled"


class BacktestRunStatus(StrEnum):
    """回测运行状态。

    对应模型字段：
    - ``app.db.models.BacktestRun.status``
    """

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
