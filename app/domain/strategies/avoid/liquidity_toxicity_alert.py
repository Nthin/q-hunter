"""流动性毒性警报策略：liquidity_toxicity_alert（AVOID）。"""

from __future__ import annotations

from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


class LiquidityToxicityAlertStrategy:
    """主动卖压主导 + 高振幅时触发规避（阻断新开仓）。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        abr_max = float(params.get("abr_max", 0.42))
        amp_min = float(params.get("amp_min", 0.04))
        trade_date = ctx.factor_ctx.trade_date

        abr_r = ctx.get_factor("abr")
        amp_r = ctx.get_factor("amp_5")
        vwap_r = ctx.get_factor("vwap")

        if not abr_r.available:
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"abr 不可用：{abr_r.reason}",
            )
        # amp_5 为毒性确认硬条件：缺失不得按“高振幅”放行触发
        if not amp_r.available or amp_r.value is None:
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"amp_5 不可用：{amp_r.reason}",
            )

        abr = float(abr_r.value)
        amp = float(amp_r.value)
        vwap = (
            float(vwap_r.value)
            if vwap_r.available and vwap_r.value is not None
            else None
        )

        toxic_flow = abr <= abr_max
        volatile = amp >= amp_min

        if toxic_flow and volatile:
            # 毒性越强（abr 越低）score 越高，供聚合器排序参考
            score = min(1.0, 0.5 + 0.5 * max(0.0, (0.5 - abr) / 0.5))
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=round(score, 4),
                reason=f"abr={abr:.3f}<={abr_max} 主动卖压，规避开仓",
                detail={
                    "abr": abr,
                    "amp_5": amp,
                    "vwap": vwap,
                    "score_method": "abr_toxicity_rule_0_1",
                },
            )

        parts: list[str] = []
        if not toxic_flow:
            parts.append(f"abr={abr:.3f}>{abr_max}")
        if not volatile:
            parts.append(f"amp_5={amp:.4f}<{amp_min}")
        return StrategyResult(
            strategy_code=self.meta.code,
            symbol=symbol,
            trade_date=trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=0.0,
            reason="；".join(parts) or "未达毒性阈值",
            detail={"abr": abr, "amp_5": amp, "vwap": vwap},
        )
