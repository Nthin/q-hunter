"""机器震荡收割规避策略：machine_oscillation_harvest。"""
from __future__ import annotations

from app.domain.factors.rolling import amp_5_series, rolling_percentile
from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


class MachineOscillationHarvestStrategy:
    """识别高频机器主导的低幅震荡收割模式，规避反复切割散户的标的。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        amp_max = float(params.get("amp_max", 0.025))
        high_turnover_min = float(params.get("high_turnover_min", 0.05))
        trade_date = ctx.factor_ctx.trade_date

        amp_r = ctx.get_factor("amp_5")
        tr_r = ctx.get_factor("turnover_rate")
        dev_r = ctx.get_factor("dev_vwap")

        if not amp_r.available:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"amp_5 不可用：{amp_r.reason}",
            )
        if not tr_r.available:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"turnover_rate 不可用：{tr_r.reason}",
            )

        amp = float(amp_r.value)
        turnover = float(tr_r.value)
        dev_vwap = float(dev_r.value) if dev_r.available and dev_r.value is not None else None

        # 条件：高换手 + 小振幅 + 围绕 VWAP 震荡（dev_vwap 绝对值小）
        low_amp = amp <= amp_max
        high_turnover = turnover >= high_turnover_min
        near_vwap = dev_vwap is not None and abs(dev_vwap) <= 0.01

        triggered = low_amp and high_turnover and (near_vwap or dev_vwap is None)

        if triggered:
            legacy_score = min(
                1.0, (1 - amp / amp_max) * 0.4 + min(1.0, turnover / 0.10) * 0.6
            )

            bars = ctx.factor_ctx.daily_bars
            amp_pct = rolling_percentile(amp_5_series(bars), amp, window=60, min_samples=30)
            turnover_pct = (
                rolling_percentile(bars["turnover_rate"], turnover, window=60, min_samples=30)
                if bars is not None and "turnover_rate" in bars.columns
                else None
            )

            if amp_pct is None or turnover_pct is None:
                score = round(legacy_score, 4)
                score_method = "legacy_fallback"
            else:
                # 振幅越低越好 → (1 - amp_pct)；换手越高越好 → turnover_pct
                score = round(0.5 * (1 - amp_pct) + 0.5 * turnover_pct, 4)
                score_method = "rolling_pct_60d"

            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=score,
                reason=f"震荡收割信号：amp={amp:.4f}<={amp_max}，换手={turnover:.4f}>={high_turnover_min}，dev_vwap={dev_vwap}",
                detail={
                    "amp_5": amp,
                    "turnover_rate": turnover,
                    "dev_vwap": dev_vwap,
                    "score_method": score_method,
                    "amp_pct_60d": amp_pct,
                    "turnover_pct_60d": turnover_pct,
                    "legacy_score": round(legacy_score, 4),
                },
            )
        reason_parts = []
        if not low_amp:
            reason_parts.append(f"振幅偏大 {amp:.4f}>{amp_max}")
        if not high_turnover:
            reason_parts.append(f"换手不足 {turnover:.4f}<{high_turnover_min}")
        if not near_vwap and dev_vwap is not None:
            reason_parts.append(f"偏离VWAP过大 {dev_vwap:.4f}")
        return StrategyResult(
            strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=0.0,
            reason="；".join(reason_parts) if reason_parts else "条件未满足",
            detail={"amp_5": amp, "turnover_rate": turnover, "dev_vwap": dev_vwap},
        )
