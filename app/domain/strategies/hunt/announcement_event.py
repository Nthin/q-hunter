"""公告事件驱动策略：announcement_event。"""
from __future__ import annotations

from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


class AnnouncementEventStrategy:
    """通过 LLM 对公告/新闻情感评分，识别重大正面催化剂。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        event_score_min = float(params.get("event_score_min", 0.6))
        risk_flag_block = bool(params.get("risk_flag_block", True))
        trade_date = ctx.factor_ctx.trade_date

        es_r = ctx.get_factor("event_score")
        rf_r = ctx.get_factor("risk_flag")
        gap_r = ctx.get_factor("gap")

        # 无事件分数时视为 MISSING_DATA
        if not es_r.available:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"event_score 不可用：{es_r.reason}",
            )

        event_score = float(es_r.value)
        risk_flag = bool(rf_r.value) if rf_r.available and rf_r.value is not None else False
        gap_val = float(gap_r.value) if gap_r.available and gap_r.value is not None else 0.0

        # 风险阻断
        if risk_flag_block and risk_flag:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.NOT_TRIGGERED,
                score=0.0,
                reason="风险标记触发，策略阻断",
                detail={"event_score": event_score, "risk_flag": risk_flag, "gap": gap_val},
            )

        if event_score >= event_score_min:
            score = min(1.0, event_score)
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=round(score, 4),
                reason=f"正面事件评分 {event_score:.3f} >= {event_score_min}，无风险标记",
                detail={"event_score": event_score, "risk_flag": risk_flag, "gap": gap_val},
            )
        return StrategyResult(
            strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=max(0.0, event_score),
            reason=f"事件评分 {event_score:.3f} 低于阈值 {event_score_min}",
            detail={"event_score": event_score, "risk_flag": risk_flag, "gap": gap_val},
        )
