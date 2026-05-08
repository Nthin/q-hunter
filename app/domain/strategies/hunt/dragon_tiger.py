"""龙虎榜强势跟踪策略：dragon_tiger。"""
from __future__ import annotations

from app.domain.factors.rolling import cross_section_percentile
from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


class DragonTigerStrategy:
    """上榜龙虎榜后识别机构净买入强度，结合量价共振判断后续持续性。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        min_net_buy_m = float(params.get("min_net_buy_m", 3000))  # 万元
        trade_date = ctx.factor_ctx.trade_date

        dt_r = ctx.get_factor("dragon_tiger_strength")
        tr_r = ctx.get_factor("turnover_rate")
        dev_r = ctx.get_factor("dev_vwap")

        if not dt_r.available:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"dragon_tiger_strength 不可用：{dt_r.reason}",
            )

        dt_strength = float(dt_r.value)
        turnover = float(tr_r.value) if tr_r.available and tr_r.value is not None else None
        dev_vwap = float(dev_r.value) if dev_r.available and dev_r.value is not None else None

        # min_net_buy_m 转换为 0~1 阈值（50000万=1.0）
        min_strength = min(1.0, min_net_buy_m / 50000)

        if dt_strength < min_strength:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.NOT_TRIGGERED,
                score=min(1.0, dt_strength),
                reason=f"龙虎榜强度 {dt_strength:.3f} 低于阈值 {min_strength:.3f}",
                detail={"dragon_tiger_strength": dt_strength, "turnover_rate": turnover, "dev_vwap": dev_vwap},
            )

        # legacy 公式
        legacy_score = min(1.0, dt_strength)
        if turnover is not None and turnover >= 0.03:
            legacy_score = min(1.0, legacy_score + 0.1)
        if dev_vwap is not None and dev_vwap >= 0:
            legacy_score = min(1.0, legacy_score + 0.05)

        # 横向分位（同日候选池龙虎榜净买入分布）
        xs_factors = ctx.factor_ctx.extra.get("cross_section_factors") or {}
        dt_map = (
            xs_factors.get("dragon_tiger_strength")
            if isinstance(xs_factors, dict)
            else None
        )
        pct = cross_section_percentile(dt_map, symbol, min_samples=30)

        if pct is None:
            score = round(legacy_score, 4)
            score_method = "legacy_no_cross_section"
        else:
            bonus = 0.0
            if turnover is not None and turnover >= 0.03:
                bonus += 0.05
            if dev_vwap is not None and dev_vwap >= 0:
                bonus += 0.05
            score = round(min(1.0, pct + bonus), 4)
            score_method = "cross_section_pct"

        return StrategyResult(
            strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
            status=StrategyResultStatus.TRIGGERED,
            score=score,
            reason=f"龙虎榜强度 {dt_strength:.3f} >= {min_strength:.3f}，量价配合",
            detail={
                "dragon_tiger_strength": dt_strength,
                "turnover_rate": turnover,
                "dev_vwap": dev_vwap,
                "score_method": score_method,
                "dt_pct_xs": pct,
                "legacy_score": round(legacy_score, 4),
            },
        )
