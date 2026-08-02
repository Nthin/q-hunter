"""冲击清扫恢复策略：impact_sweep_recovery。

依赖 abr（tick）+ 分钟 VWAP 偏离；tick 缺失时 MISSING_DATA，不抛异常。
"""

from __future__ import annotations

from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


class ImpactSweepRecoveryStrategy:
    """识别大单冲击清扫后的流动性恢复反弹机会。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        abr_min = float(params.get("abr_min", 0.58))
        dev_vwap_min = float(params.get("dev_vwap_min", -0.01))
        trade_date = ctx.factor_ctx.trade_date

        abr_r = ctx.get_factor("abr")
        dev_r = ctx.get_factor("dev_vwap")
        vwap_r = ctx.get_factor("vwap")

        if not abr_r.available:
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"abr 不可用：{abr_r.reason}",
            )
        # dev_vwap 为结构硬条件：缺失不得按“条件通过”放行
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
        vwap = (
            float(vwap_r.value)
            if vwap_r.available and vwap_r.value is not None
            else None
        )

        # 主动买占优 + 价格未严重偏离 VWAP 下方（清扫后仍贴着成本区）
        flow_ok = abr >= abr_min
        structure_ok = dev_vwap >= dev_vwap_min

        if flow_ok and structure_ok:
            score = min(1.0, 0.45 + 0.55 * ((abr - 0.5) / 0.5))
            if dev_vwap is not None and dev_vwap > 0:
                score = min(1.0, score + 0.1)
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=round(score, 4),
                reason=f"abr={abr:.3f}>={abr_min} 主动买占优，结构可承接",
                detail={
                    "abr": abr,
                    "dev_vwap": dev_vwap,
                    "vwap": vwap,
                    "score_method": "abr_rule_0_1",
                    "abr_meta": abr_r.meta,
                },
            )

        parts: list[str] = []
        if not flow_ok:
            parts.append(f"abr={abr:.3f}<{abr_min}")
        if not structure_ok:
            parts.append(f"dev_vwap={dev_vwap}<{dev_vwap_min}")
        return StrategyResult(
            strategy_code=self.meta.code,
            symbol=symbol,
            trade_date=trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=0.0,
            reason="；".join(parts) or "条件未满足",
            detail={"abr": abr, "dev_vwap": dev_vwap, "vwap": vwap},
        )
