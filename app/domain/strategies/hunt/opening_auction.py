"""竞价延续策略：opening_auction_continuation。"""
from __future__ import annotations

from app.domain.factors.rolling import gap_series, rolling_percentile
from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


class OpeningAuctionContinuationStrategy:
    """利用竞价集合撮合期量价结构判断开盘后延续方向。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        gap_min = float(params.get("gap_min", 0.02))
        gap_max = float(params.get("gap_max", 0.09))
        trade_date = ctx.factor_ctx.trade_date

        gap_r = ctx.get_factor("gap")
        ma5_r = ctx.get_factor("ma_5")
        ma20_r = ctx.get_factor("ma_20")

        if not gap_r.available:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"gap 不可用：{gap_r.reason}",
            )

        gap_val = float(gap_r.value)
        ma5 = float(ma5_r.value) if ma5_r.available and ma5_r.value is not None else None
        ma20 = float(ma20_r.value) if ma20_r.available and ma20_r.value is not None else None

        # gap 不在合理区间
        if not (gap_min <= gap_val <= gap_max):
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.NOT_TRIGGERED,
                score=0.0,
                reason=f"gap={gap_val:.3f} 不在 [{gap_min},{gap_max}] 区间",
                detail={"gap": gap_val, "ma_5": ma5, "ma_20": ma20},
            )

        # 趋势检查：ma5 不弱于 ma20
        if ma5 is not None and ma20 is not None:
            trend_ok = ma5 >= ma20 * 0.98  # 允许 2% 容差
        else:
            trend_ok = True  # 数据缺失时不过滤

        if trend_ok:
            # legacy 公式（fallback 用）
            base_legacy = 0.4 + 0.5 * min(
                1.0, (gap_val - gap_min) / (gap_max - gap_min + 1e-9)
            )
            trend_bonus = (
                0.1 if (ma5 is not None and ma20 is not None and ma5 >= ma20) else 0.0
            )
            legacy_score = min(1.0, base_legacy + trend_bonus)

            # 滚动分位
            bars = ctx.factor_ctx.daily_bars
            gap_pct = rolling_percentile(gap_series(bars), gap_val, window=60, min_samples=30)

            if gap_pct is None:
                score = round(legacy_score, 4)
                score_method = "legacy_fallback"
            else:
                # gap 越大越好（多头跳空），用 gap_pct 直接，再保留 trend_bonus 0.1
                score = round(min(1.0, gap_pct * 0.9 + trend_bonus), 4)
                score_method = "rolling_pct_60d"

            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=score,
                reason=f"竞价跳空 {gap_val:.3f} 在合理区间，趋势配合",
                detail={
                    "gap": gap_val,
                    "ma_5": ma5,
                    "ma_20": ma20,
                    "score_method": score_method,
                    "gap_pct_60d": gap_pct,
                    "legacy_score": round(legacy_score, 4),
                },
            )
        return StrategyResult(
            strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=0.0,
            reason=f"gap 合格但趋势偏弱：ma5={ma5:.2f} < ma20={ma20:.2f}",
            detail={"gap": gap_val, "ma_5": ma5, "ma_20": ma20},
        )
