"""假突破陷阱规避策略：false_breakout_trap。"""
from __future__ import annotations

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
            score = 0.0
            if broke_high and closed_below:
                score += 0.5
            if rsi_hot and rsi is not None:
                score += min(0.5, (rsi - rsi_overbought) / 20)
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=round(min(1.0, score), 4),
                reason=f"假突破信号：破前高{today_high:.2f}/前高{hhv:.2f}={broke_high}，收盘回落={closed_below}，RSI={rsi}",
                detail={"hhv_20_prev": hhv, "today_high": today_high, "today_close": today_close, "rsi_14": rsi,
                        "gap": gap_val},
            )
        return StrategyResult(
            strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=0.0,
            reason="无假突破信号",
            detail={"hhv_20_prev": hhv, "today_high": today_high, "today_close": today_close, "rsi_14": rsi,
                    "gap": gap_val},
        )
