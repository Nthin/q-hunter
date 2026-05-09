"""龙虎榜强势跟踪策略：dragon_tiger。

2026-05-09 改造（差距报告 §2.1 b 止血）：
- TRIGGERED 判定由 **同日横向分位** ``min_cross_section_pct`` 主导（默认 0.85，
  即只保留当日候选池龙虎榜净买入前 15% 的标的）；
- 绝对阈值 ``min_net_buy_m``（→ ``min_strength = min(1.0, m/50000)``）仅在冷启动
  （xs 样本 < 30）或当日候选池中无该 symbol 条目时作为兜底门槛；
- ``detail.score_method`` 保持两档：``"cross_section_pct"`` / ``"legacy_no_cross_section"``，
  与 B-16 ``_SCORE_METHOD_CLASS_MAP`` 已登记值对齐；
- ``detail.coverage_insufficient`` 标记冷启动回退路径，便于下游审计与归因。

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
        # 横向分位门槛（改造后主判据）
        min_cross_section_pct = float(params.get("min_cross_section_pct", 0.85))
        # 绝对阈值（冷启动 / 无 xs 覆盖时兜底）
        min_net_buy_m = float(params.get("min_net_buy_m", 3000))  # 万元
        trade_date = ctx.factor_ctx.trade_date

        dt_r = ctx.get_factor("dragon_tiger_strength")
        tr_r = ctx.get_factor("turnover_rate")
        dev_r = ctx.get_factor("dev_vwap")

        if not dt_r.available:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"dragon_tiger_strength 不可用：{dt_r.reason}",
            )

        dt_strength = float(dt_r.value)
        turnover = float(tr_r.value) if tr_r.available and tr_r.value is not None else None
        dev_vwap = float(dev_r.value) if dev_r.available and dev_r.value is not None else None

        # min_net_buy_m 转换为 0~1 阈值（50000万=1.0），冷启动兜底门槛
        min_strength = min(1.0, min_net_buy_m / 50000)

        # bonus：legacy 公式（冷启动分支用）与 xs 分支各有自己的权重
        # - legacy_bonus 沿用历史：turnover >= 0.03 → +0.10；dev_vwap >= 0 → +0.05
        # - xs_bonus 沿用历史：turnover >= 0.03 → +0.05；dev_vwap >= 0 → +0.05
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

        # 同日横向分位（候选池龙虎榜净买入分布）
        xs_factors = ctx.factor_ctx.extra.get("cross_section_factors") or {}
        dt_map = (
            xs_factors.get("dragon_tiger_strength")
            if isinstance(xs_factors, dict)
            else None
        )
        pct = cross_section_percentile(dt_map, symbol, min_samples=30)
        xs_sample_count = _count_xs_samples(dt_map)

        # ------------------------------------------------------------------
        # 分支 A：无横向分位可用（冷启动 / symbol 未在候选池 dt_map 中）
        # ------------------------------------------------------------------
        if pct is None:
            # 冷启动：xs 样本 < 30（覆盖率不足，需显式兜底）
            coverage_insufficient = xs_sample_count < 30

            if dt_strength < min_strength:
                return StrategyResult(
                    strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                    status=StrategyResultStatus.NOT_TRIGGERED,
                    score=min(1.0, dt_strength),
                    reason=(
                        f"冷启动回退：龙虎榜强度 {dt_strength:.3f} 低于绝对阈值 {min_strength:.3f}"
                        if coverage_insufficient
                        else f"龙虎榜强度 {dt_strength:.3f} 低于绝对阈值 {min_strength:.3f}（无横向分位覆盖）"
                    ),
                    detail={
                        "dragon_tiger_strength": dt_strength,
                        "turnover_rate": turnover,
                        "dev_vwap": dev_vwap,
                        "score_method": "legacy_no_cross_section",
                        "coverage_insufficient": coverage_insufficient,
                        "xs_sample_count": xs_sample_count,
                        "min_strength": min_strength,
                    },
                )

            # 兜底触发：绝对阈值达标，按 legacy 公式打分
            legacy_score = round(min(1.0, dt_strength + legacy_bonus), 4)
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=legacy_score,
                reason=(
                    f"冷启动回退：龙虎榜强度 {dt_strength:.3f} >= 绝对阈值 {min_strength:.3f}，量价配合"
                    if coverage_insufficient
                    else f"龙虎榜强度 {dt_strength:.3f} >= 绝对阈值 {min_strength:.3f}，量价配合（无横向分位覆盖）"
                ),
                detail={
                    "dragon_tiger_strength": dt_strength,
                    "turnover_rate": turnover,
                    "dev_vwap": dev_vwap,
                    "score_method": "legacy_no_cross_section",
                    "coverage_insufficient": coverage_insufficient,
                    "xs_sample_count": xs_sample_count,
                    "min_strength": min_strength,
                    "legacy_score": legacy_score,
                },
            )

        # ------------------------------------------------------------------
        # 分支 B：横向分位可用 —— 以 pct 为 TRIGGERED 主判据
        # ------------------------------------------------------------------
        if pct < min_cross_section_pct:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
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
                    "coverage_insufficient": False,
                    "xs_sample_count": xs_sample_count,
                },
            )

        # 触发：pct >= min_cross_section_pct
        score = round(min(1.0, pct + xs_bonus), 4)
        return StrategyResult(
            strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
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
                "coverage_insufficient": False,
                "xs_sample_count": xs_sample_count,
            },
        )
