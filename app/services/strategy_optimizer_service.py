"""策略优化建议引擎（Phase 3B）

基于历史表现数据，为每个策略生成参数调优建议，
并对低表现策略提供报废/禁用提示。
"""

from __future__ import annotations

import math
from collections import defaultdict

from sqlalchemy import select

from app.db.base import SessionLocal
from app.db.models import PaperTrade, StrategySpec
from app.schemas.strategy_optimizer import (
    OptimizerDashboardResponse,
    OptimizationSuggestion,
    StrategyHealthReport,
)

# ── 阈值常量 ──

SHARPE_CRITICAL_THRESHOLD = -0.5
SHARPE_WARNING_THRESHOLD = 0.0
WIN_RATE_CRITICAL_THRESHOLD = 0.25
WIN_RATE_WARNING_THRESHOLD = 0.40
CONSECUTIVE_LOSS_THRESHOLD = 5
MIN_TRADES_FOR_ANALYSIS = 3


def _compute_health_score(
    win_rate: float,
    sharpe: float | None,
    trade_count: int,
    consecutive_losses: int,
    trend: str,
) -> float:
    """计算策略健康评分（0-100）"""
    if trade_count < MIN_TRADES_FOR_ANALYSIS:
        return 50.0  # 数据不足，中性评分

    score = 50.0

    # 胜率贡献 (0-30)
    score += min(win_rate * 60, 30.0)

    # 夏普比率贡献 (0-20)
    if sharpe is not None:
        score += max(min(sharpe * 10, 20.0), -20.0)

    # 连续亏损惩罚
    if consecutive_losses >= CONSECUTIVE_LOSS_THRESHOLD:
        score -= min(consecutive_losses * 3, 20.0)

    # 趋势调整
    if trend == "improving":
        score += 5
    elif trend == "deteriorating":
        score -= 5

    return round(max(0.0, min(100.0, score)), 1)


def _compute_trend(pnls: list[float]) -> str:
    if len(pnls) < 4:
        return "stable"
    mid = len(pnls) // 2
    first_avg = sum(pnls[:mid]) / mid
    second_avg = sum(pnls[mid:]) / (len(pnls) - mid)
    diff = second_avg - first_avg
    if diff > abs(first_avg) * 0.1:
        return "improving"
    if diff < -abs(first_avg) * 0.1:
        return "deteriorating"
    return "stable"


def _consecutive_losses(pnls: list[float]) -> int:
    """从最近一笔往前数连续亏损次数"""
    count = 0
    for p in reversed(pnls):
        if p < 0:
            count += 1
        else:
            break
    return count


def _generate_suggestions(
    spec: StrategySpec,
    trades: list[PaperTrade],
    win_rate: float,
    sharpe: float | None,
    trend: str,
    consecutive_losses: int,
) -> list[OptimizationSuggestion]:
    suggestions: list[OptimizationSuggestion] = []
    trade_count = len([t for t in trades if t.trade_status == "completed"])

    if trade_count < MIN_TRADES_FOR_ANALYSIS:
        suggestions.append(OptimizationSuggestion(
            type="info",
            severity="info",
            title="数据不足",
            description=f"仅有 {trade_count} 笔已完成交易，建议积累更多数据后再分析。",
        ))
        return suggestions

    # 低表现禁用提示
    if sharpe is not None and sharpe < SHARPE_CRITICAL_THRESHOLD:
        suggestions.append(OptimizationSuggestion(
            type="disable_hint",
            severity="critical",
            title="夏普比率严重偏低",
            description=f"夏普比率 {sharpe:.2f}，远低于安全阈值 {SHARPE_CRITICAL_THRESHOLD}，建议暂停该策略。",
            current_value=f"{sharpe:.2f}",
            suggested_value=f"> {SHARPE_WARNING_THRESHOLD}",
        ))

    if win_rate < WIN_RATE_CRITICAL_THRESHOLD:
        suggestions.append(OptimizationSuggestion(
            type="disable_hint",
            severity="critical",
            title="胜率过低",
            description=f"胜率仅 {win_rate:.1%}，低于 {WIN_RATE_CRITICAL_THRESHOLD:.0%} 临界值，建议检查策略逻辑或暂停使用。",
            current_value=f"{win_rate:.1%}",
            suggested_value=f"> {WIN_RATE_WARNING_THRESHOLD:.0%}",
        ))
    elif win_rate < WIN_RATE_WARNING_THRESHOLD:
        suggestions.append(OptimizationSuggestion(
            type="param_tune",
            severity="warning",
            title="胜率偏低",
            description=f"胜率 {win_rate:.1%}，建议调整触发阈值或持仓参数以提升胜率。",
            current_value=f"{win_rate:.1%}",
        ))

    # 连续亏损
    if consecutive_losses >= CONSECUTIVE_LOSS_THRESHOLD:
        suggestions.append(OptimizationSuggestion(
            type="disable_hint",
            severity="warning",
            title="连续亏损",
            description=f"最近连续 {consecutive_losses} 笔交易亏损，建议暂停并复盘。",
        ))

    # 持仓时间建议
    completed = [t for t in trades if t.trade_status == "completed" and t.entry_ts and t.exit_ts]
    if completed:
        holding_mins = [(t.exit_ts - t.entry_ts).total_seconds() / 60.0 for t in completed]
        avg_hold = sum(holding_mins) / len(holding_mins)
        # 盈利交易 vs 亏损交易的持仓时间对比
        win_holds = [
            (t.exit_ts - t.entry_ts).total_seconds() / 60.0
            for t in completed if (t.net_pnl or 0) > 0
        ]
        loss_holds = [
            (t.exit_ts - t.entry_ts).total_seconds() / 60.0
            for t in completed if (t.net_pnl or 0) < 0
        ]
        if win_holds and loss_holds:
            avg_win_hold = sum(win_holds) / len(win_holds)
            avg_loss_hold = sum(loss_holds) / len(loss_holds)
            if avg_loss_hold > avg_win_hold * 1.5:
                suggestions.append(OptimizationSuggestion(
                    type="param_tune",
                    severity="info",
                    title="亏损交易持仓过长",
                    description=f"亏损交易平均持仓 {avg_loss_hold:.0f} 分钟，盈利交易仅 {avg_win_hold:.0f} 分钟。建议缩短止损时间。",
                    current_value=f"{avg_loss_hold:.0f} 分钟",
                    suggested_value=f"≤ {avg_win_hold:.0f} 分钟",
                ))

    # 趋势恶化
    if trend == "deteriorating":
        suggestions.append(OptimizationSuggestion(
            type="regime_mismatch",
            severity="warning",
            title="近期表现恶化",
            description="策略近期表现呈下降趋势，可能与当前市场环境不匹配。",
        ))

    return suggestions


class StrategyOptimizerService:
    def get_dashboard(self) -> OptimizerDashboardResponse:
        with SessionLocal() as session:
            specs = session.execute(select(StrategySpec)).scalars().all()
            all_trades = session.execute(select(PaperTrade)).scalars().all()

        trades_by_family: dict[str, list[PaperTrade]] = defaultdict(list)
        for t in all_trades:
            key = t.strategy_family or t.strategy_name
            trades_by_family[key].append(t)

        reports: list[StrategyHealthReport] = []
        total_alerts = 0
        top_issues: list[str] = []

        for spec in specs:
            family_trades = trades_by_family.get(spec.strategy_family, [])
            completed = [t for t in family_trades if t.trade_status == "completed"]
            trade_count = len(completed)

            pnls = [float(t.net_pnl or 0) for t in completed]
            win_rate = sum(1 for p in pnls if p > 0) / trade_count if trade_count else 0.0

            sharpe = None
            if trade_count >= 2:
                mean_pnl = sum(pnls) / trade_count
                variance = sum((p - mean_pnl) ** 2 for p in pnls) / (trade_count - 1)
                std = math.sqrt(variance) if variance > 0 else 0.0
                if std > 0:
                    sharpe = round((mean_pnl / std) * math.sqrt(252), 4)

            trend = _compute_trend(pnls)
            consec_loss = _consecutive_losses(pnls)
            health = _compute_health_score(win_rate, sharpe, trade_count, consec_loss, trend)
            suggestions = _generate_suggestions(spec, family_trades, win_rate, sharpe, trend, consec_loss)

            dismissed = set(spec.dismissed_suggestions) if hasattr(spec, "dismissed_suggestions") and spec.dismissed_suggestions else set()
            if dismissed:
                suggestions = [s for s in suggestions if s.title not in dismissed]

            alerts = sum(1 for s in suggestions if s.severity in ("warning", "critical"))
            total_alerts += alerts

            if alerts > 0:
                top_issues.append(f"{spec.name}: {suggestions[0].title}")

            reports.append(StrategyHealthReport(
                strategy_key=spec.code,
                strategy_name=spec.name,
                category=spec.category,
                health_score=health,
                trend=trend,
                suggestions=suggestions,
                alerts_count=alerts,
                trade_count=trade_count,
                win_rate=round(win_rate, 4),
                sharpe_ratio=sharpe,
            ))

        reports.sort(key=lambda r: r.health_score)

        return OptimizerDashboardResponse(
            reports=reports,
            alerts_count=total_alerts,
            top_issues=top_issues[:5],
        )

    def get_report(self, strategy_key: str) -> StrategyHealthReport | None:
        dashboard = self.get_dashboard()
        for r in dashboard.reports:
            if r.strategy_key == strategy_key:
                return r
        return None

    def apply_suggestion(self, strategy_key: str, suggestion_index: int) -> bool:
        report = self.get_report(strategy_key)
        if report is None or suggestion_index >= len(report.suggestions):
            return False
        suggestion = report.suggestions[suggestion_index]
        if suggestion.type == "disable_hint":
            with SessionLocal() as session:
                spec = session.execute(
                    select(StrategySpec).where(StrategySpec.code == strategy_key)
                ).scalar_one_or_none()
                if spec:
                    spec.enabled = False
                    session.commit()
                    return True
        return True

    def dismiss_suggestion(self, strategy_key: str, suggestion_index: int) -> bool:
        report = self.get_report(strategy_key)
        if report is None or suggestion_index >= len(report.suggestions):
            return False
        title = report.suggestions[suggestion_index].title
        with SessionLocal() as session:
            spec = session.execute(
                select(StrategySpec).where(StrategySpec.code == strategy_key)
            ).scalar_one_or_none()
            if spec is None:
                return False
            dismissed = list(spec.dismissed_suggestions) if spec.dismissed_suggestions else []
            if title not in dismissed:
                dismissed.append(title)
                spec.dismissed_suggestions = dismissed
                session.commit()
        return True
