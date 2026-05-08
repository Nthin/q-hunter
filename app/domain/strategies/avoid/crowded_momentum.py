"""拥挤动量末端规避策略：crowded_momentum_terminal。"""
from __future__ import annotations

from app.domain.factors.rolling import cross_section_percentile
from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


class CrowdedMomentumTerminalStrategy:
    """检测赛道拥挤度过高时的动量衰竭信号，阻止在板块末端追涨。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        crowding_score_max = float(params.get("crowding_score_max", 0.8))
        rsi_overbought = float(params.get("rsi_overbought", 75))
        trade_date = ctx.factor_ctx.trade_date

        cr_r = ctx.get_factor("crowding_score")
        ret_r = ctx.get_factor("ret_20")
        rsi_r = ctx.get_factor("rsi_14")

        if not cr_r.available:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"crowding_score 不可用：{cr_r.reason}",
            )

        crowding = float(cr_r.value)
        ret20 = float(ret_r.value) if ret_r.available and ret_r.value is not None else None
        rsi = float(rsi_r.value) if rsi_r.available and rsi_r.value is not None else None

        # 拥挤度过高
        too_crowded = crowding >= crowding_score_max
        # RSI 过热
        rsi_hot = rsi is not None and rsi >= rsi_overbought
        # 动量过热（20日涨幅超过 40%）
        momentum_hot = ret20 is not None and ret20 >= 0.4

        triggered = too_crowded and (rsi_hot or momentum_hot)

        if triggered:
            legacy_score = min(1.0, crowding)

            # 横向分位：同日候选池 crowding_score 分布
            xs_factors = ctx.factor_ctx.extra.get("cross_section_factors") or {}
            cr_map = (
                xs_factors.get("crowding_score")
                if isinstance(xs_factors, dict)
                else None
            )
            pct = cross_section_percentile(cr_map, symbol, min_samples=30)

            if pct is None:
                score = round(legacy_score, 4)
                score_method = "legacy_no_cross_section"
            else:
                # 拥挤度越高风险越大 → 直接用横向分位
                score = round(pct, 4)
                score_method = "cross_section_pct"

            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=score,
                reason=f"拥挤度 {crowding:.3f} >= {crowding_score_max}，RSI={rsi}，ret20={f'{ret20:.3f}' if ret20 is not None else 'N/A'}",
                detail={
                    "crowding_score": crowding,
                    "ret_20": ret20,
                    "rsi_14": rsi,
                    "score_method": score_method,
                    "crowding_pct_xs": pct,
                    "legacy_score": round(legacy_score, 4),
                },
            )
        reason_parts = []
        if not too_crowded:
            reason_parts.append(f"拥挤度不足 {crowding:.3f}<{crowding_score_max}")
        if not rsi_hot and not momentum_hot:
            reason_parts.append("动量未过热")
        return StrategyResult(
            strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=0.0,
            reason="；".join(reason_parts),
            detail={"crowding_score": crowding, "ret_20": ret20, "rsi_14": rsi},
        )
