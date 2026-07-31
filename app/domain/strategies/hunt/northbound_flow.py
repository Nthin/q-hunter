"""北向资金跟踪策略：northbound_flow。"""

from __future__ import annotations

from app.domain.factors.rolling import cross_section_percentile
from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


class NorthboundFlowStrategy:
    """跟踪北向资金净买入流向，对持续净流入且动量配合的标的发出信号。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        flow_threshold_m = float(params.get("flow_threshold_m", 500))  # 万元
        # 口径变更（2026-07-31）：money_flow_main 现由 StockDB MCP 镜像提供，
        # 单位为万元（聚宽口径）；东财旧源为元，差 1e4 倍。
        # 恢复本策略（转正）前 money_flow_confirm_min 必须按万元口径重新调参。
        money_flow_confirm_min = params.get("money_flow_confirm_min")
        trade_date = ctx.factor_ctx.trade_date

        nb_r = ctx.get_factor("northbound_flow")
        ret_r = ctx.get_factor("ret_20")
        ma20_r = ctx.get_factor("ma_20")
        mf_r = None
        if money_flow_confirm_min is not None:
            mf_r = ctx.get_factor("money_flow_main")

        if not nb_r.available:
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"northbound_flow 不可用：{nb_r.reason}",
            )

        nb_flow = float(nb_r.value)
        ret20 = (
            float(ret_r.value) if ret_r.available and ret_r.value is not None else None
        )
        ma20 = (
            float(ma20_r.value)
            if ma20_r.available and ma20_r.value is not None
            else None
        )
        money_flow_main = (
            float(mf_r.value)
            if mf_r is not None and mf_r.available and mf_r.value is not None
            else None
        )

        # 趋势检查
        trend_ok = True
        if ma20 is not None and ctx.factor_ctx.daily_bars is not None:
            try:
                last_close = float(ctx.factor_ctx.daily_bars.iloc[-1]["close"])
                trend_ok = last_close >= ma20 * 0.97
            except Exception:
                pass

        money_flow_ok = True
        if money_flow_confirm_min is not None:
            if money_flow_main is None:
                money_flow_ok = False
            else:
                money_flow_ok = money_flow_main >= float(money_flow_confirm_min)

        # 北向净流入且趋势不弱
        if nb_flow >= flow_threshold_m and trend_ok and money_flow_ok:
            # legacy 公式
            legacy_score = min(1.0, nb_flow / (flow_threshold_m * 10))
            if ret20 is not None and ret20 > 0:
                legacy_score = min(1.0, legacy_score + 0.1)
            if money_flow_confirm_min is not None and money_flow_main is not None:
                legacy_score = min(1.0, legacy_score + 0.05)

            # 横向分位（同日候选池北向净流入分布）
            xs_factors = ctx.factor_ctx.extra.get("cross_section_factors") or {}
            nb_map = xs_factors.get("northbound_flow") if isinstance(xs_factors, dict) else None
            pct = cross_section_percentile(nb_map, symbol, min_samples=30)

            if pct is None:
                score = round(legacy_score, 4)
                score_method = "legacy_no_cross_section"
            else:
                # 净流入越高越好 → 直接用横向分位作为基础
                bonus = 0.0
                if ret20 is not None and ret20 > 0:
                    bonus += 0.05
                if money_flow_confirm_min is not None and money_flow_main is not None:
                    bonus += 0.05
                score = round(min(1.0, pct + bonus), 4)
                score_method = "cross_section_pct"

            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=score,
                reason=f"北向净流入 {nb_flow:.0f}万 >= {flow_threshold_m}万，趋势配合",
                detail={
                    "northbound_flow": nb_flow,
                    "ret_20": ret20,
                    "ma_20": ma20,
                    "money_flow_main": money_flow_main,
                    "score_method": score_method,
                    "northbound_pct_xs": pct,
                    "legacy_score": round(legacy_score, 4),
                },
            )

        reason_parts = []
        if nb_flow < flow_threshold_m:
            reason_parts.append(f"北向流入不足 {nb_flow:.0f}万/{flow_threshold_m}万")
        if not trend_ok:
            reason_parts.append("趋势偏弱")
        if money_flow_confirm_min is not None and not money_flow_ok:
            if money_flow_main is None:
                reason_parts.append("主力资金流向不可用")
            else:
                reason_parts.append(
                    f"主力净流入不足 {money_flow_main:.0f}/{float(money_flow_confirm_min):.0f}"
                )
        return StrategyResult(
            strategy_code=self.meta.code,
            symbol=symbol,
            trade_date=trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=0.0,
            reason="；".join(reason_parts),
            detail={
                "northbound_flow": nb_flow,
                "ret_20": ret20,
                "ma_20": ma20,
                "money_flow_main": money_flow_main,
            },
        )
