"""订单流因子：abr / northbound_flow。"""

from __future__ import annotations

from typing import Any, cast

from app.services.data.provider_base import ProviderStatus

from app.domain.factors.base import (
    FactorContext,
    FactorResult,
    missing,
    unavailable,
    ok_result,
)


def compute_abr(ctx: FactorContext) -> FactorResult:
    """
    主动买入比 (Active Buy Ratio)：主动买入量 / 总成交量。
    依赖：逐笔数据（Phase 1 不可用，itick 未接入）
    """
    return unavailable(
        "abr", "abr 依赖逐笔数据，Phase 1 iTick 未接入，T9 阶段视接入情况实现"
    )


def compute_northbound_flow(ctx: FactorContext) -> FactorResult:
    """
    北向资金净买入量（标的级别，单位万元）。

    仅接受已经明确标准化为“净买入万元”的输入；
    若上游只提供未确认单位或语义代理值，应保持 MISSING_DATA。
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
            return missing(
                "northbound_flow", f"northbound dict 中找不到标的 {symbol} 或通用键"
            )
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

        return FactorResult(
            name="northbound_flow", status=FactorStatus.ERROR, reason=str(e)
        )


def compute_money_flow_main(ctx: FactorContext) -> FactorResult:
    """个股主力净流入。

    数据源：StockDB MCP 盘后镜像表 ``money_flow_daily``（东财源 2026-04-29 下线后的唯一源）。
    ``money_flow_loader`` 由 ``strategy_runtime`` 注入，只读镜像；镜像陈旧时返回
    MISSING_DATA，因子随之降级，不用陈旧值冒充新值。
    """
    money_flow = ctx.extra.get("money_flow")
    if money_flow is None:
        loader = ctx.extra.get("money_flow_loader")
        if not callable(loader):
            return unavailable("money_flow_main", "money_flow 未接入当前运行模式")
        try:
            result = cast(Any, loader())
        except Exception as e:
            return unavailable(
                "money_flow_main", f"money_flow 加载失败：{type(e).__name__}: {e}"
            )
        if result.status != ProviderStatus.OK or not result.data:
            reason = (
                result.degrade_reason or result.error_message or "money_flow 数据不可用"
            )
            # 镜像存在但陈旧/无该标的 → MISSING_DATA 语义；provider 未接入 → unavailable
            if result.status == ProviderStatus.MISSING_DATA:
                return missing("money_flow_main", reason)
            return unavailable("money_flow_main", reason)
        money_flow = result.data
        ctx.extra["money_flow"] = money_flow

    latest = money_flow.get("latest") if isinstance(money_flow, dict) else None
    if not isinstance(latest, dict):
        return missing("money_flow_main", "money_flow latest 缺失")
    value = latest.get("main_net_inflow")
    if value is None:
        return missing("money_flow_main", "money_flow latest_main_net_inflow 缺失")
    try:
        return ok_result(
            "money_flow_main",
            float(value),
            meta={
                "ts": latest.get("ts"),
                "symbol": money_flow.get("symbol")
                if isinstance(money_flow, dict)
                else None,
                "source": money_flow.get("source")
                if isinstance(money_flow, dict)
                else None,
            },
        )
    except (TypeError, ValueError):
        return missing("money_flow_main", f"money_flow 数值无法解析：{value!r}")


# 因子名称到计算函数的注册映射
REGISTRY: dict[str, object] = {
    "abr": compute_abr,
    "northbound_flow": compute_northbound_flow,
    "money_flow_main": compute_money_flow_main,
}
