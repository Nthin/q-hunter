"""偏差分析服务（Phase 3A）

对比每个策略的预期边际收益与实际收益，计算偏差并进行归因分析。
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import select

from app.db.base import SessionLocal
from app.db.models import BacktestRun, BrokerSimulatorOrder, PaperTrade, StrategySpec
from app.schemas.deviation_analysis import (
    DeviationAnalysisResponse,
    DeviationAttributionItem,
    DeviationDetailResponse,
    DeviationScatterPoint,
    DeviationSummaryStats,
)


def _actual_return_bps(trades: list[PaperTrade]) -> float:
    """计算已完成交易的平均净收益（bp）"""
    completed = [t for t in trades if t.trade_status == "completed"]
    if not completed:
        return 0.0
    bps_values = [float(t.net_return_bps or 0.0) for t in completed]
    return round(sum(bps_values) / len(bps_values), 2)


def _recent_pnls(trades: list[PaperTrade], n: int = 20) -> list[float]:
    """最近 N 笔已完成交易的 net_pnl"""
    completed = sorted(
        [t for t in trades if t.trade_status == "completed" and t.exit_ts],
        key=lambda t: t.exit_ts,
    )
    return [float(t.net_pnl or 0.0) for t in completed[-n:]]


def _compute_trend(pnls: list[float]) -> str:
    """基于最近交易的 PnL 判断趋势"""
    if len(pnls) < 4:
        return "stable"
    mid = len(pnls) // 2
    first_half_avg = sum(pnls[:mid]) / mid
    second_half_avg = sum(pnls[mid:]) / (len(pnls) - mid)
    diff = second_half_avg - first_half_avg
    if diff > abs(first_half_avg) * 0.1:
        return "improving"
    if diff < -abs(first_half_avg) * 0.1:
        return "deteriorating"
    return "stable"


def _build_attributions(
    trades: list[PaperTrade],
    expected_bps: float | None,
    actual_bps: float,
) -> list[DeviationAttributionItem]:
    """简单偏差归因分析"""
    attributions: list[DeviationAttributionItem] = []
    completed = [t for t in trades if t.trade_status == "completed"]
    if not completed:
        return attributions

    # 1. 交易量维度
    winning = [t for t in completed if (t.net_pnl or 0) > 0]
    losing = [t for t in completed if (t.net_pnl or 0) < 0]
    win_rate = len(winning) / len(completed) if completed else 0
    attributions.append(DeviationAttributionItem(
        factor_name="胜率贡献",
        contribution_pct=round(win_rate * 100, 1),
        description=f"胜率 {win_rate:.1%}，{len(winning)} 胜 / {len(losing)} 负",
    ))

    # 2. 平均盈亏比
    avg_win = sum(float(t.net_pnl or 0) for t in winning) / len(winning) if winning else 0
    avg_loss = abs(sum(float(t.net_pnl or 0) for t in losing) / len(losing)) if losing else 0
    ratio = round(avg_win / avg_loss, 2) if avg_loss > 0 else float("inf")
    attributions.append(DeviationAttributionItem(
        factor_name="盈亏比",
        contribution_pct=round(min(ratio / 3.0, 1.0) * 100, 1),
        description=f"平均盈利 {avg_win:.2f} / 平均亏损 {avg_loss:.2f}，盈亏比 {ratio}",
    ))

    # 3. 持仓时间维度
    holding_mins = [
        (t.exit_ts - t.entry_ts).total_seconds() / 60.0
        for t in completed
        if t.entry_ts and t.exit_ts
    ]
    if holding_mins:
        avg_hold = sum(holding_mins) / len(holding_mins)
        attributions.append(DeviationAttributionItem(
            factor_name="持仓时间",
            contribution_pct=0.0,
            description=f"平均持仓 {avg_hold:.0f} 分钟",
        ))

    # 4. 时间段分布
    recent_30d = [
        t for t in completed
        if t.exit_ts and t.exit_ts > datetime.utcnow() - timedelta(days=30)
    ]
    older = [t for t in completed if t not in recent_30d]
    if recent_30d and older:
        recent_avg = sum(float(t.net_pnl or 0) for t in recent_30d) / len(recent_30d)
        older_avg = sum(float(t.net_pnl or 0) for t in older) / len(older)
        diff_pct = ((recent_avg - older_avg) / abs(older_avg) * 100) if older_avg != 0 else 0
        attributions.append(DeviationAttributionItem(
            factor_name="近期表现变化",
            contribution_pct=round(diff_pct, 1),
            description=f"近30天均PnL {recent_avg:.2f} vs 更早 {older_avg:.2f}",
        ))

    # Slippage attribution (S6-B2)
    slippage_bps_list: list[float] = []
    for t in completed:
        if t.entry_price is not None and t.entry_price > 0:
            ctx = {}
            if hasattr(t, "note") and t.note:
                try:
                    import json
                    ctx = json.loads(t.note) if t.note.startswith("{") else {}
                except Exception:
                    ctx = {}
            expected_entry = ctx.get("expected_entry_price")
            if expected_entry is not None and float(expected_entry) > 0:
                slip = (float(t.entry_price) - float(expected_entry)) / float(expected_entry) * 10_000
                slippage_bps_list.append(slip)
    if slippage_bps_list:
        avg_slip = sum(slippage_bps_list) / len(slippage_bps_list)
        attributions.append(DeviationAttributionItem(
            factor_name="滑点归因",
            contribution_pct=round(avg_slip, 2),
            description=f"平均入场滑点 {avg_slip:.2f} bp（基于 {len(slippage_bps_list)} 笔有预期入场价的交易）",
        ))

    # Turnover attribution (S6-B3)
    turnover_pnls: dict[str, list[float]] = {"high": [], "low": []}
    for t in completed:
        ctx = {}
        if hasattr(t, "note") and t.note:
            try:
                import json
                ctx = json.loads(t.note) if t.note.startswith("{") else {}
            except Exception:
                ctx = {}
        tr = ctx.get("turnover_rate")
        if tr is not None:
            bucket = "high" if float(tr) > 0.05 else "low"
            turnover_pnls[bucket].append(float(t.net_pnl or 0))
    if turnover_pnls["high"] and turnover_pnls["low"]:
        avg_high = sum(turnover_pnls["high"]) / len(turnover_pnls["high"])
        avg_low = sum(turnover_pnls["low"]) / len(turnover_pnls["low"])
        diff = avg_high - avg_low
        attributions.append(DeviationAttributionItem(
            factor_name="换手率归因",
            contribution_pct=round(diff, 2),
            description=f"高换手率组均PnL {avg_high:.2f} vs 低换手率组 {avg_low:.2f}（差异 {diff:.2f}）",
        ))

    return attributions


class DeviationAnalysisService:
    def get_scatter(self) -> DeviationAnalysisResponse:
        with SessionLocal() as session:
            specs = session.execute(select(StrategySpec)).scalars().all()
            all_trades = session.execute(select(PaperTrade)).scalars().all()

        trades_by_family: dict[str, list[PaperTrade]] = defaultdict(list)
        for t in all_trades:
            key = t.strategy_family or t.strategy_name
            trades_by_family[key].append(t)

        points: list[DeviationScatterPoint] = []
        for spec in specs:
            family_trades = trades_by_family.get(spec.strategy_family, [])
            actual = _actual_return_bps(family_trades)
            expected = spec.expected_return_bps
            deviation = round(actual - (expected or 0), 2)
            deviation_pct = (
                round(deviation / expected * 100, 2)
                if expected and expected != 0
                else None
            )
            completed_count = sum(
                1 for t in family_trades if t.trade_status == "completed"
            )
            points.append(DeviationScatterPoint(
                strategy_key=spec.code,
                strategy_name=spec.name,
                category=spec.category,
                expected_bps=expected,
                actual_bps=actual,
                deviation_bps=deviation,
                deviation_pct=deviation_pct,
                trade_count=completed_count,
            ))

        # Summary
        with_expected = [p for p in points if p.expected_bps is not None]
        avg_dev = (
            round(sum(p.deviation_bps for p in with_expected) / len(with_expected), 2)
            if with_expected
            else 0.0
        )
        max_pos = max(with_expected, key=lambda p: p.deviation_bps, default=None)
        max_neg = min(with_expected, key=lambda p: p.deviation_bps, default=None)

        summary = DeviationSummaryStats(
            avg_deviation_bps=avg_dev,
            max_positive_deviation_key=max_pos.strategy_key if max_pos else None,
            max_positive_deviation_bps=max_pos.deviation_bps if max_pos else 0.0,
            max_negative_deviation_key=max_neg.strategy_key if max_neg else None,
            max_negative_deviation_bps=max_neg.deviation_bps if max_neg else 0.0,
            strategies_with_expected=len(with_expected),
            strategies_total=len(points),
        )

        return DeviationAnalysisResponse(scatter_points=points, summary=summary)

    def get_detail(self, strategy_key: str) -> DeviationDetailResponse | None:
        with SessionLocal() as session:
            spec = session.execute(
                select(StrategySpec).where(StrategySpec.code == strategy_key)
            ).scalar_one_or_none()
            if spec is None:
                return None

            trades = (
                session.execute(
                    select(PaperTrade).where(
                        PaperTrade.strategy_family == spec.strategy_family
                    )
                )
                .scalars()
                .all()
            )

        actual = _actual_return_bps(list(trades))
        expected = spec.expected_return_bps
        deviation = round(actual - (expected or 0), 2)
        pnls = _recent_pnls(list(trades))
        trend = _compute_trend(pnls)
        attributions = _build_attributions(list(trades), expected, actual)

        return DeviationDetailResponse(
            strategy_key=spec.code,
            strategy_name=spec.name,
            expected_bps=expected,
            actual_bps=actual,
            deviation_bps=deviation,
            attributions=attributions,
            recent_trades_pnl=pnls,
            trend=trend,
        )

    def update_expected_return(self, strategy_key: str, expected_bps: float) -> bool:
        with SessionLocal() as session:
            spec = session.execute(
                select(StrategySpec).where(StrategySpec.code == strategy_key)
            ).scalar_one_or_none()
            if spec is None:
                return False
            spec.expected_return_bps = expected_bps
            session.commit()
            return True
