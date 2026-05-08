"""尾盘量价延续策略：tail_execution_continuation。"""
from __future__ import annotations

from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


class TailExecutionContinuationStrategy:
    """识别尾盘大额主动买入后次日延续机会。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        tail_vol_threshold = float(params.get("tail_vol_threshold", 0.35))
        dev_vwap_min = float(params.get("dev_vwap_min", 0.005))
        trade_date = ctx.factor_ctx.trade_date

        tail_r = ctx.get_factor("tail_volume_ratio")
        dev_r = ctx.get_factor("dev_vwap")
        gap_r = ctx.get_factor("gap")

        # 关键因子缺失则返回 MISSING_DATA
        if not tail_r.available:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"tail_volume_ratio 不可用：{tail_r.reason}",
            )
        if not dev_r.available:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"dev_vwap 不可用：{dev_r.reason}",
            )

        tail_vol = float(tail_r.value)
        dev_vwap = float(dev_r.value)
        gap_val = float(gap_r.value) if gap_r.available and gap_r.value is not None else 0.0

        # 严重跳空低开过滤（gap < -5%）
        if gap_val < -0.05:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.NOT_TRIGGERED,
                score=0.0,
                reason=f"跳空低开过大 gap={gap_val:.3f}，不触发",
                detail={"tail_volume_ratio": tail_vol, "dev_vwap": dev_vwap, "gap": gap_val},
            )

        triggered = tail_vol >= tail_vol_threshold and dev_vwap >= dev_vwap_min
        if triggered:
            score = min(1.0, (tail_vol / tail_vol_threshold) * 0.5 + (dev_vwap / (dev_vwap_min * 5)) * 0.5)
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=round(min(1.0, score), 4),
                reason=f"尾盘量比 {tail_vol:.3f} >= {tail_vol_threshold}，偏离 VWAP {dev_vwap:.4f} >= {dev_vwap_min}",
                detail={
                    "tail_volume_ratio": tail_vol,
                    "dev_vwap": dev_vwap,
                    "gap": gap_val,
                    "score_method": "legacy_no_history",
                },
            )
        return StrategyResult(
            strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=0.0,
            reason=f"条件未满足：tail_vol={tail_vol:.3f}/{tail_vol_threshold}，dev_vwap={dev_vwap:.4f}/{dev_vwap_min}",
            detail={"tail_volume_ratio": tail_vol, "dev_vwap": dev_vwap, "gap": gap_val},
        )
