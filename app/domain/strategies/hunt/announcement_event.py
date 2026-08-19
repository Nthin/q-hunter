"""公告事件驱动策略：announcement_event。"""

from __future__ import annotations

from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


# Phase c（差距报告 §2.1 c）：事件评分链路 score_method 优先级。
# 顺序反映健康度："llm" 最真实 > budget/call failure > keyword_neutral > llm_disabled。
# 聚合多条事件时取"最能代表本次链路健康度"的一个：有 llm 命中时必 llm，
# 其余按列表顺序从前向后取首个出现；全部为空则 fallback 到策略原写死值。
_EVENT_SCORE_METHOD_PRIORITY = (
    "llm",
    "llm_call_failed_keyword",
    "llm_budget_exceeded_keyword",
    "llm_disabled_keyword",
    "keyword_neutral",
)


def _resolve_event_score_method(
    ctx: StrategyContext, symbol: str, fallback: str
) -> str:
    """从 ``ctx.factor_ctx.event_scores`` 归档本次 symbol 的 LLM 链路健康度。

    ``event_scores`` 的 value 是 ``EventScoreResult`` 实例（或兼容字典），
    其 ``llm_response["score_method"]`` 由 ``event_provider.score_events`` 写入；
    旧快照 / 降级路径可能无此字段，这种情况下退回 ``fallback``（策略原写死值）。
    """
    event_scores = getattr(ctx.factor_ctx, "event_scores", None) or {}
    if not event_scores:
        return fallback

    methods: list[str] = []
    for score in event_scores.values():
        # 只统计当前 symbol 的事件（市场级事件 symbol="MARKET" 忽略）
        score_symbol = getattr(score, "symbol", None)
        if score_symbol is not None and score_symbol != symbol:
            continue
        # 调仓镜像事件不参与公告/监管 score_method 健康度统计
        if getattr(score, "event_type", None) == "index_rebalance":
            continue
        llm_response = getattr(score, "llm_response", None)
        if not isinstance(llm_response, dict):
            continue
        method = llm_response.get("score_method")
        if method in {
            "index_constituent_mirror",
            "eastmoney_performance_forecast_v1",
            "eastmoney_report_appointment_v1",
        }:
            continue
        if isinstance(method, str) and method:
            methods.append(method)

    if not methods:
        return fallback

    # 按优先级表取首个命中；未知值作为兜底排最后。
    for candidate in _EVENT_SCORE_METHOD_PRIORITY:
        if candidate in methods:
            return candidate
    return methods[0]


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
        financial_r = ctx.get_factor("financial_event_score")
        rf_r = ctx.get_factor("risk_flag")
        gap_r = ctx.get_factor("gap")

        # 财务事件是可选增强依赖；仅当原公告与财务事件都缺失时才 MISSING。
        if not es_r.available and not financial_r.available:
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"event_score 不可用：{es_r.reason}",
            )

        base_event_score = (
            float(es_r.value) if es_r.available and es_r.value is not None else None
        )
        financial_event_score = (
            float(financial_r.value)
            if financial_r.available and financial_r.value is not None
            else None
        )
        event_score = max(
            base_event_score if base_event_score is not None else -1.0,
            financial_event_score if financial_event_score is not None else -1.0,
        )
        selected_financial = financial_event_score is not None and (
            base_event_score is None or financial_event_score >= base_event_score
        )
        risk_flag = (
            bool(rf_r.value) if rf_r.available and rf_r.value is not None else False
        )
        gap_val = (
            float(gap_r.value) if gap_r.available and gap_r.value is not None else 0.0
        )

        # 风险阻断
        if risk_flag_block and risk_flag:
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.NOT_TRIGGERED,
                score=0.0,
                reason="风险标记触发，策略阻断",
                detail={
                    "event_score": event_score,
                    "base_event_score": base_event_score,
                    "financial_event_score": financial_event_score,
                    "risk_flag": risk_flag,
                    "gap": gap_val,
                    "score_method": "eastmoney_financial_event_v1"
                    if selected_financial
                    else _resolve_event_score_method(
                        ctx, symbol, fallback="event_score_0_1"
                    ),
                },
            )

        if event_score >= event_score_min:
            score = min(1.0, event_score)
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=round(score, 4),
                reason=f"正面事件评分 {event_score:.3f} >= {event_score_min}，无风险标记",
                # Phase B-16（差距报告 3.5）：event_score 直接用作 [0,1] 规则评分，
                # 不涉及 rolling/cross-section percentile，与 meta.score_normalization="rule_based_0_1" 对齐。
                # Phase c（差距报告 §2.1 c）：score_method 从 event_provider 动态透传，
                # 反映真实 LLM 链路健康度；无快照时 fallback 到 "event_score_0_1"。
                detail={
                    "event_score": event_score,
                    "base_event_score": base_event_score,
                    "financial_event_score": financial_event_score,
                    "risk_flag": risk_flag,
                    "gap": gap_val,
                    "score_method": "eastmoney_financial_event_v1"
                    if selected_financial
                    else _resolve_event_score_method(
                        ctx, symbol, fallback="event_score_0_1"
                    ),
                },
            )
        return StrategyResult(
            strategy_code=self.meta.code,
            symbol=symbol,
            trade_date=trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=max(0.0, event_score),
            reason=f"事件评分 {event_score:.3f} 低于阈值 {event_score_min}",
            detail={
                "event_score": event_score,
                "base_event_score": base_event_score,
                "financial_event_score": financial_event_score,
                "risk_flag": risk_flag,
                "gap": gap_val,
                "score_method": "eastmoney_financial_event_v1"
                if selected_financial
                else _resolve_event_score_method(
                    ctx, symbol, fallback="event_score_0_1"
                ),
            },
        )
