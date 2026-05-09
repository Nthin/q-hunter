"""监管风险压制规避策略：regulatory_risk_suppression。"""
from __future__ import annotations

from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)
from app.domain.strategies.hunt.announcement_event import (
    _resolve_event_score_method,
)


class RegulatoryRiskSuppressionStrategy:
    """通过 LLM 评分识别公告中的监管/行政处罚/立案调查等负面事件，强制触发规避。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        risk_flag_block = bool(params.get("risk_flag_block", True))
        event_score_max = float(params.get("event_score_max", -0.4))
        trade_date = ctx.factor_ctx.trade_date

        rf_r = ctx.get_factor("risk_flag")
        es_r = ctx.get_factor("event_score")

        # 两者均不可用则 MISSING_DATA
        if not rf_r.available and not es_r.available:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason="risk_flag 和 event_score 均不可用",
            )

        risk_flag = bool(rf_r.value) if rf_r.available and rf_r.value is not None else False
        event_score = float(es_r.value) if es_r.available and es_r.value is not None else 0.0

        # 任一条件满足则触发规避
        flag_triggered = risk_flag_block and risk_flag
        score_triggered = event_score <= event_score_max

        if flag_triggered or score_triggered:
            reasons = []
            if flag_triggered:
                reasons.append("风险标记触发")
            if score_triggered:
                reasons.append(f"事件分数 {event_score:.3f} <= {event_score_max}")
            risk_score = min(1.0, abs(event_score) if score_triggered else 0.5)
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=round(risk_score, 4),
                reason="；".join(reasons),
                # Phase B-16（差距报告 3.5）：risk_flag + event_score 为 [0,1] 规则评分，
                # 不涉及 rolling/cross-section percentile；与 meta.score_normalization="rule_based_0_1" 对齐。
                # Phase c（差距报告 §2.1 c）：score_method 从 event_provider 动态透传，
                # 便于审计 LLM 链路健康度；无快照时 fallback 到 "rule_based_0_1"。
                detail={
                    "risk_flag": risk_flag,
                    "event_score": event_score,
                    "score_method": _resolve_event_score_method(
                        ctx, symbol, fallback="rule_based_0_1"
                    ),
                },
            )
        return StrategyResult(
            strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=0.0,
            reason=f"无监管风险：risk_flag={risk_flag}，event_score={event_score:.3f}",
            detail={
                "risk_flag": risk_flag,
                "event_score": event_score,
                "score_method": _resolve_event_score_method(
                    ctx, symbol, fallback="rule_based_0_1"
                ),
            },
        )
