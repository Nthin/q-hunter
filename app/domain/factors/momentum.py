"""动量因子：ret_20 / turnover_rate / crowding_score。"""

from __future__ import annotations

import math
from typing import Any

from app.domain.factors.base import FactorContext, FactorResult, missing, ok_result


def _resolve_xueqiu_hot_stock_score(ctx: FactorContext) -> float | None:
    hot_stock = ctx.extra.get("xueqiu_hot_stock")
    if hot_stock is None:
        loader = ctx.extra.get("xueqiu_hot_stock_loader")
        if not callable(loader):
            return None
        try:
            result: Any = loader()
        except Exception:
            return None
        if not bool(getattr(result, "available", False)) or not getattr(
            result, "data", None
        ):
            return None
        hot_stock = result.data
        ctx.extra["xueqiu_hot_stock"] = hot_stock

    score_by_symbol = hot_stock
    if isinstance(hot_stock, dict) and isinstance(
        hot_stock.get("score_by_symbol"), dict
    ):
        score_by_symbol = hot_stock.get("score_by_symbol")
    if not isinstance(score_by_symbol, dict):
        return None

    raw_value = score_by_symbol.get(ctx.symbol)
    if raw_value is None:
        return None
    try:
        return min(1.0, max(0.0, float(raw_value)))
    except (TypeError, ValueError):
        return None


def compute_ret_20(ctx: FactorContext) -> FactorResult:
    """
    20 日收益率（price momentum）。
    依赖：daily_bars（至少 21 根日线）
    """
    if ctx.daily_bars is None:
        return missing("ret_20", "daily_bars 为 None")
    try:
        df = ctx.daily_bars
        if len(df) < 21:
            return missing("ret_20", f"日线数据仅 {len(df)} 根，不足 21 根")
        close_0 = df.iloc[-1]["close"]
        close_20 = df.iloc[-21]["close"]
        if close_20 == 0:
            return missing("ret_20", "20 日前收盘价为 0")
        value = (close_0 - close_20) / close_20
        return ok_result("ret_20", value)
    except Exception as e:
        from app.domain.factors.base import FactorStatus

        return FactorResult(name="ret_20", status=FactorStatus.ERROR, reason=str(e))


def compute_turnover_rate(ctx: FactorContext) -> FactorResult:
    """
    当日换手率（比例值，0.02=2%）。
    依赖：daily_bars（含 turnover_rate 字段）
    """
    if ctx.daily_bars is None:
        return missing("turnover_rate", "daily_bars 为 None")
    try:
        df = ctx.daily_bars
        if len(df) < 1:
            return missing("turnover_rate", "日线数据为空")
        last = df.iloc[-1]
        if "turnover_rate" not in last.index:
            return missing(
                "turnover_rate", "daily_bars 中无 turnover_rate 字段，T6 确认字段名"
            )
        raw = last["turnover_rate"]
        if raw is None or not math.isfinite(value := float(raw)) or value < 0:
            return missing("turnover_rate", "无有效当日换手率")
        return ok_result("turnover_rate", value)
    except Exception as e:
        from app.domain.factors.base import FactorStatus

        return FactorResult(
            name="turnover_rate", status=FactorStatus.ERROR, reason=str(e)
        )


def compute_crowding_score(ctx: FactorContext) -> FactorResult:
    """
    拥挤度得分（0~1）：基于 turnover_rate、ret_20、rsi_14 的规则映射。
    最小可运行版本：三项归一化后加权平均。
    """
    if ctx.daily_bars is None:
        return missing("crowding_score", "daily_bars 为 None")
    try:
        # 获取子因子（内部直接计算，不走 StrategyContext）
        turnover_result = compute_turnover_rate(ctx)
        ret_result = compute_ret_20(ctx)
        # rsi_14
        from app.domain.factors.technical import compute_rsi_14

        rsi_result = compute_rsi_14(ctx)

        scores = []
        # turnover_rate：归一化到 0~1，以 10%（0.10）为满分
        if turnover_result.ok and turnover_result.value is not None:
            tv = float(turnover_result.value)
            scores.append(min(1.0, tv / 0.10))
        # ret_20：归一化，50% 涨幅为满分
        if ret_result.ok and ret_result.value is not None:
            rv = float(ret_result.value)
            scores.append(min(1.0, max(0.0, rv / 0.50)))
        # rsi_14：归一化，80 以上视为极度拥挤
        if rsi_result.ok and rsi_result.value is not None:
            rsiv = float(rsi_result.value)
            scores.append(min(1.0, max(0.0, (rsiv - 50) / 40)))
        # 雪球热榜：低频热度补充，按榜单相对排名映射到 0~1
        xueqiu_hot_score = _resolve_xueqiu_hot_stock_score(ctx)
        if xueqiu_hot_score is not None:
            scores.append(xueqiu_hot_score)

        if not scores:
            return missing("crowding_score", "子因子均不可用")
        value = sum(scores) / len(scores)
        return ok_result(
            "crowding_score",
            value,
            {
                "components": len(scores),
                "has_xueqiu_hot_stock": xueqiu_hot_score is not None,
            },
        )
    except Exception as e:
        from app.domain.factors.base import FactorStatus

        return FactorResult(
            name="crowding_score", status=FactorStatus.ERROR, reason=str(e)
        )


# 因子名称到计算函数的注册映射
REGISTRY: dict[str, object] = {
    "ret_20": compute_ret_20,
    "turnover_rate": compute_turnover_rate,
    "crowding_score": compute_crowding_score,
}
