"""事件/文本 provider：文本抓取、LLM 评分、评分冻结。

本轮（T3 骨架）：结构固化，LLM 调用为占位，T6 阶段接入真实模型。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.services.data.provider_base import ProviderResult, ProviderStatus


# ---------------------------------------------------------------------------
# 事件文本条目
# ---------------------------------------------------------------------------


@dataclass
class RawEventItem:
    """单条原始事件文本。"""
    event_fingerprint: str
    symbol: str
    event_type: str      # announcement | news | regulatory | index_rebalance
    raw_text: str
    source_url: str | None = None
    publish_time: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# LLM 评分结果
# ---------------------------------------------------------------------------


@dataclass
class EventScoreResult:
    """LLM 对单条事件的评分结果。"""
    event_fingerprint: str
    symbol: str
    event_type: str
    score: float | None            # -1.0 ~ 1.0，None 表示未评分
    risk_flag: bool = False        # 是否触发风险标记
    llm_model: str | None = None
    llm_response: dict[str, Any] = field(default_factory=dict)
    frozen: bool = False           # 是否已持久化冻结
    scored_at: str | None = None   # ISO datetime string


# ---------------------------------------------------------------------------
# 评分冻结元信息
# ---------------------------------------------------------------------------


@dataclass
class ScoreFreezeManifest:
    """一次查询涉及的评分冻结信息。"""
    requested: int = 0        # 请求评分的事件数
    from_cache: int = 0       # 从冻结缓存命中的数量
    newly_scored: int = 0     # 本次新调用 LLM 评分的数量
    skipped: int = 0          # 跳过的数量（无文本/不支持类型）


# ---------------------------------------------------------------------------
# EventProvider 实现
# ---------------------------------------------------------------------------


class EventDataProvider:
    """事件数据 provider 实现。Phase 1 骨架，LLM 调用为占位。"""

    provider_name = "event_provider"

    def fetch_events(
        self,
        symbol: str,
        trade_date: str,
    ) -> ProviderResult:
        """抓取指定标的当日事件文本列表。T3 占位，返回空列表。"""
        return ProviderResult(
            status=ProviderStatus.MISSING_DATA,
            data=[],
            query_info={
                "provider": self.provider_name,
                "symbol": symbol,
                "trade_date": trade_date,
            },
            degrade_reason="T3 骨架占位：事件抓取未实现，T6 补全",
        )

    def score_event(
        self,
        event_fingerprint: str,
        raw_text: str,
        symbol: str,
        event_type: str,
    ) -> ProviderResult:
        """对单条事件进行 LLM 评分。T3 占位，返回 score=None。"""
        result = EventScoreResult(
            event_fingerprint=event_fingerprint,
            symbol=symbol,
            event_type=event_type,
            score=None,
            risk_flag=False,
            llm_model=None,
            llm_response={},
            frozen=False,
        )
        return ProviderResult(
            status=ProviderStatus.UNAVAILABLE,
            data=result,
            query_info={
                "provider": self.provider_name,
                "event_fingerprint": event_fingerprint,
                "symbol": symbol,
            },
            degrade_reason="T3 骨架占位：LLM 评分未实现，T6 接入",
        )

    def get_frozen_score(
        self,
        event_fingerprint: str,
    ) -> ProviderResult:
        """从数据库读取已冻结的评分快照。T3 占位。"""
        return ProviderResult(
            status=ProviderStatus.MISSING_DATA,
            query_info={
                "provider": self.provider_name,
                "event_fingerprint": event_fingerprint,
            },
            degrade_reason="T3 骨架占位：冻结评分查询未实现，T6 补全",
        )

    def get_score_freeze_manifest(
        self,
        symbol: str,
        trade_date: str,
    ) -> ScoreFreezeManifest:
        """获取本次查询的评分冻结摘要信息。T3 返回空摘要。"""
        return ScoreFreezeManifest()
