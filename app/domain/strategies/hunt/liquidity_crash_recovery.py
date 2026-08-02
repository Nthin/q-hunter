"""流动性崩溃恢复策略：liquidity_crash_recovery。"""

from __future__ import annotations

from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


class LiquidityCrashRecoveryStrategy:
    """识别短期流动性异常后的快速恢复（abr 回升 + 低振幅）。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        abr_min = float(params.get("abr_min", 0.55))
        amp_max = float(params.get("amp_max", 0.05))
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
        if not amp_r.available:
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

        if abr >= abr_min and amp <= amp_max:
            score = min(
                1.0,
                0.4
                + 0.4 * min(1.0, (abr - 0.5) / 0.5)
                + 0.2 * max(0.0, 1.0 - amp / max(amp_max, 1e-9)),
            )
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=round(score, 4),
                reason=f"abr={abr:.3f} 且 amp_5={amp:.4f}<={amp_max}，流动性恢复",
                detail={
                    "abr": abr,
                    "amp_5": amp,
                    "vwap": vwap,
                    "score_method": "abr_amp_rule_0_1",
                },
            )

        parts: list[str] = []
        if abr < abr_min:
            parts.append(f"abr={abr:.3f}<{abr_min}")
        if amp > amp_max:
            parts.append(f"amp_5={amp:.4f}>{amp_max}")
        return StrategyResult(
            strategy_code=self.meta.code,
            symbol=symbol,
            trade_date=trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=0.0,
            reason="；".join(parts),
            detail={"abr": abr, "amp_5": amp, "vwap": vwap},
        )
