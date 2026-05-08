"""高位出货背离规避策略：high_distribution_divergence。"""
from __future__ import annotations

from app.domain.factors.rolling import ret_20_series, rolling_percentile
from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


class HighDistributionDivergenceStrategy:
    """在价格创新高但量价背离时，识别高位出货信号，规避被套风险。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        ret_20_min = float(params.get("ret_20_min", 0.3))
        vol_diverge_ratio = float(params.get("vol_diverge_ratio", 0.6))
        trade_date = ctx.factor_ctx.trade_date

        ret_r = ctx.get_factor("ret_20")
        tr_r = ctx.get_factor("turnover_rate")
        dev_r = ctx.get_factor("dev_vwap")

        if not ret_r.available:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"ret_20 不可用：{ret_r.reason}",
            )
        if not tr_r.available:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"turnover_rate 不可用：{tr_r.reason}",
            )

        ret20 = float(ret_r.value)
        turnover = float(tr_r.value)
        dev_vwap = float(dev_r.value) if dev_r.available and dev_r.value is not None else None

        # 高位：累计涨幅 >= ret_20_min
        high_position = ret20 >= ret_20_min
        # 高换手：超过 5%
        high_turnover = turnover >= 0.05
        # 价格走弱：偏离 VWAP 为负或轻微负值
        price_weak = dev_vwap is not None and dev_vwap <= -0.005

        # 严格模式：需满足全部三项
        triggered = high_position and high_turnover and price_weak

        weak_dev = 0.0
        if dev_vwap is not None:
            weak_dev = abs(dev_vwap)

        if triggered:
            legacy_score = min(
                1.0,
                (ret20 / ret_20_min) * 0.4
                + min(1.0, turnover / 0.10) * 0.3
                + weak_dev / 0.05 * 0.3,
            )

            # 滚动分位：ret_20 + turnover_rate（dev_vwap 无 60d 序列，走 legacy 影响 1/3 权重）
            bars = ctx.factor_ctx.daily_bars
            ret_pct = rolling_percentile(ret_20_series(bars), ret20, window=60, min_samples=30)
            turnover_pct = (
                rolling_percentile(bars["turnover_rate"], turnover, window=60, min_samples=30)
                if bars is not None and "turnover_rate" in bars.columns
                else None
            )

            if ret_pct is None or turnover_pct is None:
                score = round(legacy_score, 4)
                score_method = "legacy_fallback"
            else:
                # ret_20 越高越危险（高位）→ ret_pct 直接；换手越高越危险 → turnover_pct 直接
                score = round(0.5 * ret_pct + 0.5 * turnover_pct, 4)
                score_method = "rolling_pct_60d"

            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=score,
                reason=f"高位出货信号：ret20={ret20:.3f}，换手={turnover:.4f}，dev_vwap={dev_vwap:.4f}",
                detail={
                    "ret_20": ret20,
                    "turnover_rate": turnover,
                    "dev_vwap": dev_vwap,
                    "score_method": score_method,
                    "ret_20_pct_60d": ret_pct,
                    "turnover_pct_60d": turnover_pct,
                    "legacy_score": round(legacy_score, 4),
                },
            )
        reason_parts = []
        if not high_position:
            reason_parts.append(f"涨幅不足 {ret20:.3f}<{ret_20_min}")
        if not high_turnover:
            reason_parts.append(f"换手不高 {turnover:.4f}")
        if not price_weak:
            reason_parts.append(f"价格未走弱 dev_vwap={dev_vwap}")
        return StrategyResult(
            strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=0.0,
            reason="；".join(reason_parts) if reason_parts else "条件未满足",
            detail={"ret_20": ret20, "turnover_rate": turnover, "dev_vwap": dev_vwap},
        )
