"""订单流因子：abr / northbound_flow。"""
from __future__ import annotations

from app.domain.factors.base import FactorContext, FactorResult, missing, unavailable, ok_result


def compute_abr(ctx: FactorContext) -> FactorResult:
    """
    主动买入比 (Active Buy Ratio)：主动买入量 / 总成交量。
    依赖：逐笔数据（Phase 1 不可用，itick 未接入）
    """
    return unavailable("abr", "abr 依赖逐笔数据，Phase 1 iTick 未接入，T9 阶段视接入情况实现")


def compute_northbound_flow(ctx: FactorContext) -> FactorResult:
    """
    北向资金净买入量（标的级别，单位万元）。
    兼容 ctx.northbound 为数值 / dict / DataFrame-like 的最后值。
    """
    if ctx.northbound is None:
        return missing("northbound_flow", "northbound 数据未加载")
    try:
        nb = ctx.northbound
        # 数值直接用
        if isinstance(nb, (int, float)):
            return ok_result("northbound_flow", float(nb))
        # dict 兼容：{'net_buy': ..., 'value': ..., ctx.symbol: ...}
        if isinstance(nb, dict):
            symbol = ctx.symbol
            if symbol in nb:
                return ok_result("northbound_flow", float(nb[symbol]))
            for key in ("net_buy", "net_buy_amount", "value", "amount"):
                if key in nb:
                    return ok_result("northbound_flow", float(nb[key]))
            return missing("northbound_flow", f"northbound dict 中找不到标的 {symbol} 或通用键")
        # DataFrame-like：取最后一行对应列
        try:
            import pandas as pd
            if isinstance(nb, pd.DataFrame):
                if len(nb) == 0:
                    return missing("northbound_flow", "northbound DataFrame 为空")
                last = nb.iloc[-1]
                for key in ("net_buy", "net_buy_amount", "value", "amount"):
                    if key in last.index:
                        return ok_result("northbound_flow", float(last[key]))
                return missing("northbound_flow", "northbound DataFrame 无已知净买入列")
        except ImportError:
            pass
        return missing("northbound_flow", f"northbound 类型不识别：{type(nb)}")
    except Exception as e:
        from app.domain.factors.base import FactorStatus
        return FactorResult(name="northbound_flow", status=FactorStatus.ERROR, reason=str(e))


# 因子名称到计算函数的注册映射
REGISTRY: dict[str, object] = {
    "abr": compute_abr,
    "northbound_flow": compute_northbound_flow,
}
