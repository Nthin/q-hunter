"""板块龙头扩散策略：sector_leader_diffusion。

龙头先动后，同板块后排股存在滞后补涨窗口。
识别龙头（龙虎榜/涨幅领先）→ 板块扩散度 → 筛选补涨标的。

降级方案：
- 无 ABR（逐笔数据）→ 用换手率 + 量比替代
- 无分钟线 → 用日线级涨幅替代
- 北向已按方案 B（2026-08-03）移除：双源退役，nb_flow 恒 0 的 +0.1 死分支已删
"""

from __future__ import annotations

from app.domain.factors.rolling import cross_section_percentile
from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


class SectorLeaderDiffusionStrategy:
    """板块龙头带动扩散策略：龙头异动 → 板块扩散 → 补涨跟随。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        trade_date = ctx.factor_ctx.trade_date

        # 核心参数
        min_breadth = float(params.get("min_breadth", 0.20))
        min_leader_strength = float(params.get("min_leader_strength", 0.15))
        max_follower_ret = float(params.get("max_follower_ret", 0.06))

        # 获取因子
        breadth_r = ctx.get_factor("sector_breadth")
        leader_r = ctx.get_factor("leader_strength")
        ret_r = ctx.get_factor("ret_20")
        dt_r = ctx.get_factor("dragon_tiger_strength")

        sector_data = ctx.factor_ctx.sector_data

        # 无板块数据则跳过
        if sector_data is None or not sector_data.get("symbol_sector"):
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason="无板块归属数据",
            )

        if not leader_r.available:
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"leader_strength 不可用：{leader_r.reason}",
            )

        leader_strength = float(leader_r.value)
        sector_breadth = (
            float(breadth_r.value)
            if breadth_r.available and breadth_r.value is not None
            else 0.0
        )
        ret_20 = (
            float(ret_r.value) if ret_r.available and ret_r.value is not None else None
        )
        dt_strength = (
            float(dt_r.value) if dt_r.available and dt_r.value is not None else 0.0
        )

        leader_info = sector_data.get("sector_leader", {})
        leader_symbol = leader_info.get("symbol")

        detail = {
            "sector": sector_data.get("symbol_sector"),
            "sector_breadth": sector_breadth,
            "leader_strength": leader_strength,
            "leader_symbol": leader_symbol,
            "leader_ret": leader_info.get("ret"),
            "symbol_ret_20": ret_20,
            "symbol_rank": sector_data.get("symbol_sector_rank"),
            "sector_size": sector_data.get("sector_size"),
        }

        # ---- 条件检查 ----

        # 1. 板块内须有龙头（leader_strength 达标）
        if leader_strength < min_leader_strength:
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.NOT_TRIGGERED,
                score=0.0,
                reason=f"龙头强度 {leader_strength:.3f} < {min_leader_strength}",
                detail=detail,
            )

        # 2. 当前标的不能是龙头本身（追补涨，不追龙头最高点）
        if leader_symbol and symbol == leader_symbol:
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.NOT_TRIGGERED,
                score=0.0,
                reason="当前标的即为板块龙头，不追最高点",
                detail=detail,
            )

        # 3. 板块扩散度达标（说明资金在扩散而非只炒龙头）
        if sector_breadth < min_breadth:
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.NOT_TRIGGERED,
                score=0.0,
                reason=f"板块扩散度 {sector_breadth:.2%} < {min_breadth:.0%}",
                detail=detail,
            )

        # 4. 当前标的涨幅不能过大（已透支则不追）
        if ret_20 is not None and ret_20 > max_follower_ret:
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.NOT_TRIGGERED,
                score=0.0,
                reason=f"涨幅 {ret_20:.2%} 已超过补涨上限 {max_follower_ret:.0%}",
                detail=detail,
            )

        # ---- 计算综合评分 ----
        # 2026-08-03 方案 B：移除北向 boost（北向源退役，day_northbound 恒空，
        # nb_flow 恒 0 的死分支）；保留龙虎榜/动量增强
        legacy_score = leader_strength * 0.4 + min(1.0, sector_breadth / 0.5) * 0.3
        if dt_strength > 0:
            legacy_score += 0.1
        if ret_20 is not None and 0.0 < ret_20 <= max_follower_ret * 0.5:
            legacy_score += 0.1
        legacy_score = round(min(1.0, max(0.0, legacy_score)), 4)

        # 横向分位：板块龙头强度在同日候选池横截面分布中的位置
        xs_factors = ctx.factor_ctx.extra.get("cross_section_factors") or {}
        leader_map = (
            xs_factors.get("leader_strength") if isinstance(xs_factors, dict) else None
        )
        # 注意：leader_strength 仅龙头 symbol 有值，当前 symbol 已被排除为非龙头，
        # 所以横向分位用「板块龙头 leader_symbol」的分位作为板块强度代理
        leader_pct = (
            cross_section_percentile(leader_map, leader_symbol, min_samples=30)
            if leader_symbol
            else None
        )

        if leader_pct is None:
            score = legacy_score
            score_method = "legacy_no_cross_section"
        else:
            # 基础：板块龙头横向强度 × 0.4 + 扩散度 × 0.3
            base = leader_pct * 0.4 + min(1.0, sector_breadth / 0.5) * 0.3
            if dt_strength > 0:
                base += 0.1
            if ret_20 is not None and 0.0 < ret_20 <= max_follower_ret * 0.5:
                base += 0.1
            score = round(min(1.0, max(0.0, base)), 4)
            score_method = "cross_section_pct"

        detail.update(
            {
                "score_method": score_method,
                "leader_pct_xs": leader_pct,
                "legacy_score": legacy_score,
            }
        )

        reason_parts = [
            f"板块[{sector_data.get('symbol_sector')}]",
            f"龙头强度{leader_strength:.3f}",
            f"扩散度{sector_breadth:.1%}",
        ]
        if leader_symbol:
            reason_parts.append(f"龙头{leader_symbol}")

        return StrategyResult(
            strategy_code=self.meta.code,
            symbol=symbol,
            trade_date=trade_date,
            status=StrategyResultStatus.TRIGGERED,
            score=score,
            reason="；".join(reason_parts),
            detail=detail,
        )
