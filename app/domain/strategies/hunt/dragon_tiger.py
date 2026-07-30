"""龙虎榜强势跟踪策略：dragon_tiger。

2026-05-09 改造（差距报告 §2.1 b 止血）：
- TRIGGERED 判定由 **同日横向分位** ``min_cross_section_pct`` 主导（默认 0.85，
  即只保留当日候选池龙虎榜净买入前 15% 的标的）；
- 绝对阈值 ``min_net_buy_m``（→ ``min_strength = min(1.0, m/5000)``）仅在冷启动
  （xs 样本 < 30）或横向分位不可用时作为兜底门槛；
- ``detail.score_method`` 区分正常未上榜、源样本不足与横向分位异常，避免将
  正常无信号误报为数据降级；
- ``detail.source_sample_insufficient`` 标记真正的源样本不足路径。

MISSING_DATA 分支（``dt_r.available=False``）完全保留，不会被 coverage 误分类。
"""
from __future__ import annotations

import pandas as pd

from app.domain.factors.rolling import cross_section_percentile
from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


def _count_xs_samples(dt_map: object) -> int:
    """统计 xs_factors[\"dragon_tiger_strength\"] 中有效样本数。

    与 ``cross_section_percentile`` 的清洗口径保持一致：剔除 None / 非数值 / NaN。
    """
    if not isinstance(dt_map, dict) or not dt_map:
        return 0
    count = 0
    for v in dt_map.values():
        if v is None:
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if pd.isna(f):
            continue
        count += 1
    return count


class DragonTigerStrategy:
    """上榜龙虎榜后识别机构净买入强度，结合量价共振判断后续持续性。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        min_cross_section_pct = float(params.get("min_cross_section_pct", 0.85))
        min_net_buy_m = float(params.get("min_net_buy_m", 3000))  # 万元
        trade_date = ctx.factor_ctx.trade_date

        dt_r = ctx.get_factor("dragon_tiger_strength")
        tr_r = ctx.get_factor("turnover_rate")
        dev_r = ctx.get_factor("dev_vwap")

        if not dt_r.available:
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"dragon_tiger_strength 不可用：{dt_r.reason}",
            )

        dt_strength = float(dt_r.value)
        dt_meta = dt_r.meta if isinstance(dt_r.meta, dict) else {}
        source_size = int(dt_meta.get("source_size") or 0)
        not_listed = dt_meta.get("note") == "未上榜"
        turnover = float(tr_r.value) if tr_r.available and tr_r.value is not None else None
        dev_vwap = float(dev_r.value) if dev_r.available and dev_r.value is not None else None

        # min_net_buy_m 的单位为万元；因子满分口径为 5000 万元。
        min_strength = min(1.0, min_net_buy_m / 5000)
        min_net_buy_amount = min_net_buy_m * 10000

        legacy_bonus = 0.0
        if turnover is not None and turnover >= 0.03:
            legacy_bonus += 0.10
        if dev_vwap is not None and dev_vwap >= 0:
            legacy_bonus += 0.05

        xs_bonus = 0.0
        if turnover is not None and turnover >= 0.03:
            xs_bonus += 0.05
        if dev_vwap is not None and dev_vwap >= 0:
            xs_bonus += 0.05

        xs_factors = ctx.factor_ctx.extra.get("cross_section_factors") or {}
        dt_map = (
            xs_factors.get("dragon_tiger_strength")
            if isinstance(xs_factors, dict)
            else None
        )
        pct = cross_section_percentile(dt_map, symbol, min_samples=30)
        xs_sample_count = _count_xs_samples(dt_map)

        if pct is None:
            source_sample_insufficient = xs_sample_count < 30
            if source_sample_insufficient:
                score_method = "legacy_source_sample_insufficient"
                fallback_reason = "龙虎榜源样本不足"
            elif not_listed:
                score_method = "not_listed"
                fallback_reason = "标的未上榜"
            else:
                score_method = "legacy_cross_section_unavailable"
                fallback_reason = "横向分位不可用"

            detail = {
                "dragon_tiger_strength": dt_strength,
                "turnover_rate": turnover,
                "dev_vwap": dev_vwap,
                "score_method": score_method,
                "source_sample_insufficient": source_sample_insufficient,
                # 保留字段兼容既有快照和健康统计消费者。
                "coverage_insufficient": source_sample_insufficient,
                "xs_sample_count": xs_sample_count,
                "source_size": source_size,
                "min_net_buy_m": min_net_buy_m,
                "min_net_buy_amount": min_net_buy_amount,
                "min_strength": min_strength,
            }
            if dt_strength < min_strength:
                return StrategyResult(
                    strategy_code=self.meta.code,
                    symbol=symbol,
                    trade_date=trade_date,
                    status=StrategyResultStatus.NOT_TRIGGERED,
                    score=min(1.0, dt_strength),
                    reason=(
                        f"{fallback_reason}：龙虎榜强度 {dt_strength:.3f} "
                        f"低于绝对阈值 {min_strength:.3f}"
                    ),
                    detail=detail,
                )

            legacy_score = round(min(1.0, dt_strength + legacy_bonus), 4)
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=legacy_score,
                reason=(
                    f"{fallback_reason}：龙虎榜强度 {dt_strength:.3f} "
                    f">= 绝对阈值 {min_strength:.3f}，量价配合"
                ),
                detail={**detail, "legacy_score": legacy_score},
            )

        if pct < min_cross_section_pct:
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.NOT_TRIGGERED,
                score=round(pct, 4),
                reason=(
                    f"龙虎榜净买入横向分位 {pct:.3f} 低于门槛 {min_cross_section_pct:.3f}"
                ),
                detail={
                    "dragon_tiger_strength": dt_strength,
                    "turnover_rate": turnover,
                    "dev_vwap": dev_vwap,
                    "score_method": "cross_section_pct",
                    "dt_pct_xs": pct,
                    "min_cross_section_pct": min_cross_section_pct,
                    "source_sample_insufficient": False,
                    "coverage_insufficient": False,
                    "xs_sample_count": xs_sample_count,
                    "source_size": source_size,
                },
            )

        score = round(min(1.0, pct + xs_bonus), 4)
        return StrategyResult(
            strategy_code=self.meta.code,
            symbol=symbol,
            trade_date=trade_date,
            status=StrategyResultStatus.TRIGGERED,
            score=score,
            reason=(
                f"龙虎榜净买入横向分位 {pct:.3f} >= {min_cross_section_pct:.3f}，量价配合"
            ),
            detail={
                "dragon_tiger_strength": dt_strength,
                "turnover_rate": turnover,
                "dev_vwap": dev_vwap,
                "score_method": "cross_section_pct",
                "dt_pct_xs": pct,
                "min_cross_section_pct": min_cross_section_pct,
                "source_sample_insufficient": False,
                "coverage_insufficient": False,
                "xs_sample_count": xs_sample_count,
                "source_size": source_size,
            },
        )
