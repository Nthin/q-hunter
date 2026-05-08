"""隐蔽吸筹策略：hidden_accumulation。"""
from __future__ import annotations

from app.domain.factors.rolling import amp_5_series, rolling_percentile
from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


class HiddenAccumulationStrategy:
    """检测低振幅高换手异常量价结构，识别主力隐蔽建仓行为。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        amp_max = float(params.get("amp_max", 0.03))
        turnover_min = float(params.get("turnover_min", 0.02))
        trade_date = ctx.factor_ctx.trade_date

        amp_r = ctx.get_factor("amp_5")
        tr_r = ctx.get_factor("turnover_rate")
        ma20_r = ctx.get_factor("ma_20")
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
        ma20 = float(ma20_r.value) if ma20_r.available and ma20_r.value is not None else None
        dev_vwap = float(dev_r.value) if dev_r.available and dev_r.value is not None else None

        # 趋势检查：dev_vwap > -0.03 或 ma20 可用时当前价不低于 ma20 * 0.97
        trend_ok = True
        if dev_vwap is not None:
            trend_ok = dev_vwap > -0.03
        elif ma20 is not None and ctx.factor_ctx.daily_bars is not None:
            try:
                last_close = float(ctx.factor_ctx.daily_bars.iloc[-1]["close"])
                trend_ok = last_close >= ma20 * 0.97
            except Exception:
                pass

        low_amp = amp <= amp_max
        high_turnover = turnover >= turnover_min

        if low_amp and high_turnover and trend_ok:
            # legacy 公式（fallback 用）
            amp_score_legacy = 1 - amp / amp_max
            vol_score_legacy = min(1.0, turnover / (turnover_min * 2))
            base_legacy = 0.4 + 0.4 * (amp_score_legacy * 0.5 + vol_score_legacy * 0.5)
            legacy_score = min(1.0, base_legacy + (0.2 if trend_ok else 0.0))

            # 滚动分位（amp_5 自派生序列；turnover_rate daily_bars 已含列）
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
                reason=f"低振幅 amp={amp:.4f}<={amp_max}，高换手 {turnover:.4f}>={turnover_min}，趋势健康",
                detail={
                    "amp_5": amp,
                    "turnover_rate": turnover,
                    "ma_20": ma20,
                    "dev_vwap": dev_vwap,
                    "score_method": score_method,
                    "amp_pct_60d": amp_pct,
                    "turnover_pct_60d": turnover_pct,
                    "legacy_score": round(legacy_score, 4),
                },
            )
        reason_parts = []
        if not low_amp:
            reason_parts.append(f"振幅偏大 amp={amp:.4f}>{amp_max}")
        if not high_turnover:
            reason_parts.append(f"换手不足 {turnover:.4f}<{turnover_min}")
        if not trend_ok:
            reason_parts.append("趋势偏弱")
        return StrategyResult(
            strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=0.0,
            reason="；".join(reason_parts),
            detail={"amp_5": amp, "turnover_rate": turnover, "ma_20": ma20, "dev_vwap": dev_vwap},
        )
