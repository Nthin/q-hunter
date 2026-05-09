"""指数调仓流入策略：index_rebalance。"""
from __future__ import annotations

from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


class IndexRebalanceStrategy:
    """在指数成分股调整窗口期捕获被动资金流入预期。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        rebalance_score_min = float(params.get("rebalance_score_min", 0.5))
        trade_date = ctx.factor_ctx.trade_date

        rb_r = ctx.get_factor("index_rebalance_score")
        nb_r = ctx.get_factor("northbound_flow")
        ret_r = ctx.get_factor("ret_20")

        if not rb_r.available:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"index_rebalance_score 不可用：{rb_r.reason}",
            )

        rb_score = float(rb_r.value)
        nb_flow = float(nb_r.value) if nb_r.available and nb_r.value is not None else None
        ret20 = float(ret_r.value) if ret_r.available and ret_r.value is not None else None

        if rb_score < rebalance_score_min:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.NOT_TRIGGERED,
                score=rb_score,
                reason=f"调仓评分 {rb_score:.3f} 低于阈值 {rebalance_score_min}",
                detail={"index_rebalance_score": rb_score, "northbound_flow": nb_flow, "ret_20": ret20},
            )

        # 增强因子：北向正流入 & 动量不弱时提升评分
        boost = 0.0
        if nb_flow is not None and nb_flow > 0:
            boost += 0.1
        if ret20 is not None and ret20 > 0:
            boost += 0.1

        score = min(1.0, rb_score + boost)
        return StrategyResult(
            strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
            status=StrategyResultStatus.TRIGGERED,
            score=round(score, 4),
            reason=f"调仓评分 {rb_score:.3f} >= {rebalance_score_min}，北向/动量增强 +{boost:.1f}",
            # Phase B-16（差距报告 3.5）：index_rebalance_score 来自事件 provider，本身是 [0,1]
            # 规则评分；与 meta.score_normalization="rule_based_0_1" 对齐。
            detail={
                "index_rebalance_score": rb_score,
                "northbound_flow": nb_flow,
                "ret_20": ret20,
                "score_method": "rebalance_score_0_1",
                "rebalance_boost": round(boost, 4),
            },
        )
