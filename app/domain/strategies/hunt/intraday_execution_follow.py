"""日内执行跟随策略：intraday_execution_follow。"""

from __future__ import annotations

from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


class IntradayExecutionFollowStrategy:
    """跟随日内主动买优势（abr）与 VWAP 上方结构。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        abr_min = float(params.get("abr_min", 0.56))
        dev_vwap_min = float(params.get("dev_vwap_min", 0.0))
        trade_date = ctx.factor_ctx.trade_date

        abr_r = ctx.get_factor("abr")
        dev_r = ctx.get_factor("dev_vwap")
        # northbound 为软依赖：缺失不阻断
        nb_r = ctx.get_factor("northbound_flow")

        if not abr_r.available:
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"abr 不可用：{abr_r.reason}",
            )
        # VWAP 结构为硬条件：缺失 fail-closed，不按通过处理
        if not dev_r.available or dev_r.value is None:
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"dev_vwap 不可用：{dev_r.reason}",
            )

        abr = float(abr_r.value)
        dev_vwap = float(dev_r.value)
        nb = float(nb_r.value) if nb_r.available and nb_r.value is not None else None

        flow_ok = abr >= abr_min
        above_vwap = dev_vwap >= dev_vwap_min

        if flow_ok and above_vwap:
            score = min(1.0, 0.5 + 0.4 * ((abr - 0.5) / 0.5))
            if nb is not None and nb > 0:
                score = min(1.0, score + 0.1)
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=round(score, 4),
                reason=f"abr={abr:.3f} 主动买跟随，结构偏多",
                detail={
                    "abr": abr,
                    "dev_vwap": dev_vwap,
                    "northbound_flow": nb,
                    "score_method": "abr_follow_rule_0_1",
                },
            )

        parts: list[str] = []
        if not flow_ok:
            parts.append(f"abr={abr:.3f}<{abr_min}")
        if not above_vwap:
            parts.append(f"dev_vwap={dev_vwap}<{dev_vwap_min}")
        return StrategyResult(
            strategy_code=self.meta.code,
            symbol=symbol,
            trade_date=trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=0.0,
            reason="；".join(parts),
            detail={"abr": abr, "dev_vwap": dev_vwap, "northbound_flow": nb},
        )
