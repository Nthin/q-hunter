"""假突破陷阱规避策略：false_breakout_trap。"""
from __future__ import annotations

from app.domain.factors.rolling import gap_series, rolling_percentile, rsi_14_series
from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


class FalseBreakoutTrapStrategy:
    """识别日内突破 20 日高点后快速回落的假突破结构，阻止追高建仓。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        hhv_break_ratio = float(params.get("hhv_break_ratio", 1.005))
        rsi_overbought = float(params.get("rsi_overbought", 80))
        trade_date = ctx.factor_ctx.trade_date

        hhv_r = ctx.get_factor("hhv_20_prev")
        gap_r = ctx.get_factor("gap")
        rsi_r = ctx.get_factor("rsi_14")

        if not hhv_r.available:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"hhv_20_prev 不可用：{hhv_r.reason}",
            )

        hhv = float(hhv_r.value)
        rsi = float(rsi_r.value) if rsi_r.available and rsi_r.value is not None else None
        gap_val = float(gap_r.value) if gap_r.available and gap_r.value is not None else 0.0

        # 获取当日最高价和收盘价
        if ctx.factor_ctx.daily_bars is not None and len(ctx.factor_ctx.daily_bars) >= 1:
            try:
                today = ctx.factor_ctx.daily_bars.iloc[-1]
                today_high = float(today.get("high", 0))
                today_close = float(today.get("close", 0))
            except Exception:
                today_high = 0.0
                today_close = 0.0
        else:
            today_high = 0.0
            today_close = 0.0

        # 条件1：今日高价突破前高
        broke_high = hhv > 0 and today_high >= hhv * hhv_break_ratio
        # 条件2：收盘价回落（收低于前高，形成假突破）
        closed_below = today_close < hhv if hhv > 0 else False
        # 条件3：RSI 过热
        rsi_hot = rsi is not None and rsi >= rsi_overbought

        # 假突破：突破高点但收盘回落，或 RSI 过热
        triggered = (broke_high and closed_below) or rsi_hot

        if triggered:
            legacy_score = 0.0
            if broke_high and closed_below:
                legacy_score += 0.5
            if rsi_hot and rsi is not None:
                legacy_score += min(0.5, (rsi - rsi_overbought) / 20)
            legacy_score = min(1.0, legacy_score)

            # 滚动分位：rsi_14 越高风险越大；break_ratio 越大越异常
            bars = ctx.factor_ctx.daily_bars
            rsi_pct = rolling_percentile(rsi_14_series(bars), rsi, window=60, min_samples=30)
            break_ratio_today = (today_high / hhv - 1) if hhv > 0 else None
            # gap 在 60 日分位作为辅助（高跳空假突破更危险）
            gap_pct = rolling_percentile(gap_series(bars), gap_val, window=60, min_samples=30)

            if rsi_pct is None and gap_pct is None:
                score = round(legacy_score, 4)
                score_method = "legacy_fallback"
            else:
                # 取两者中较高的（任一极端都触发警觉）
                candidates = [v for v in (rsi_pct, gap_pct) if v is not None]
                score = round(max(candidates), 4) if candidates else round(legacy_score, 4)
                score_method = "rolling_pct_60d"

            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=score,
                reason=f"假突破信号：破前高{today_high:.2f}/前高{hhv:.2f}={broke_high}，收盘回落={closed_below}，RSI={rsi}",
                detail={
                    "hhv_20_prev": hhv,
                    "today_high": today_high,
                    "today_close": today_close,
                    "rsi_14": rsi,
                    "gap": gap_val,
                    "break_ratio_today": break_ratio_today,
                    "score_method": score_method,
                    "rsi_pct_60d": rsi_pct,
                    "gap_pct_60d": gap_pct,
                    "legacy_score": round(legacy_score, 4),
                },
            )
        return StrategyResult(
            strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=0.0,
            reason="无假突破信号",
            detail={"hhv_20_prev": hhv, "today_high": today_high, "today_close": today_close, "rsi_14": rsi,
                    "gap": gap_val},
        )
