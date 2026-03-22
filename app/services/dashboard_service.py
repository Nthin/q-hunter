from sqlalchemy import desc, func, select
from sqlalchemy.sql import case

from app.db.base import SessionLocal, ensure_runtime_schema
from app.db.models import EventInstance, PaperPortfolioSnapshot, PaperTrade, PaperTradeReplayPoint
from app.schemas.dashboard import DashboardSummary
from app.services.paper_portfolio_service import _INITIAL_CASH


class DashboardService:
    def get_summary(self) -> DashboardSummary:
        ensure_runtime_schema()
        with SessionLocal() as session:
            total_events = session.execute(
                select(func.count()).select_from(EventInstance)
            ).scalar_one()
            high_severity_events = session.execute(
                select(func.count())
                .select_from(EventInstance)
                .where(
                    EventInstance.severity.is_not(None), EventInstance.severity >= 0.75
                )
            ).scalar_one()
            covered_symbols = session.execute(
                select(func.count(func.distinct(EventInstance.symbol)))
            ).scalar_one()
            top_event_type_row = session.execute(
                select(
                    EventInstance.event_type_code,
                    func.count().label("event_count"),
                )
                .group_by(EventInstance.event_type_code)
                .order_by(desc("event_count"), EventInstance.event_type_code.asc())
                .limit(1)
            ).first()
            operation_profile_rows = session.execute(
                select(PaperTrade.event_id, PaperTrade.operation_profile).where(
                    PaperTrade.operation_profile.is_not(None)
                )
            ).all()
            operation_profile_pairs = _build_operation_profile_pairs(
                operation_profile_rows
            )
            dominant_operation_profile = _resolve_dominant_operation_profile(
                operation_profile_pairs
            )
            template_trade_rows = session.execute(
                select(
                    PaperTrade.event_id,
                    PaperTrade.operation_profile,
                    PaperTrade.strategy_name,
                    PaperTrade.trade_status,
                    PaperTrade.net_pnl,
                )
                .where(PaperTrade.strategy_name.is_not(None))
            ).all()
            dominant_template_row = _resolve_dominant_strategy_template(
                template_trade_rows,
                operation_profile_pairs,
                dominant_operation_profile,
            )
            executed_trade_filter = PaperTrade.trade_status == "closed"
            paper_trade_count = session.execute(
                select(func.count())
                .select_from(PaperTrade)
                .where(executed_trade_filter)
            ).scalar_one()
            winning_trade_count = session.execute(
                select(func.count())
                .select_from(PaperTrade)
                .where(
                    executed_trade_filter,
                    PaperTrade.net_pnl.is_not(None),
                    PaperTrade.net_pnl > 0,
                )
            ).scalar_one()
            total_net_pnl = session.execute(
                select(func.coalesce(func.sum(PaperTrade.net_pnl), 0.0)).where(
                    executed_trade_filter
                )
            ).scalar_one()
            avg_net_return_bps = session.execute(
                select(func.avg(PaperTrade.net_return_bps)).where(
                    executed_trade_filter,
                    PaperTrade.net_return_bps.is_not(None),
                )
            ).scalar_one()
            max_drawdown_bps = session.execute(
                select(func.max(PaperTrade.max_drawdown_bps)).where(
                    executed_trade_filter, PaperTrade.max_drawdown_bps.is_not(None)
                )
            ).scalar_one()
            replay_counts = session.execute(
                select(
                    PaperTradeReplayPoint.event_id,
                    func.count().label("phase_count"),
                )
                .select_from(PaperTradeReplayPoint)
                .join(PaperTrade, PaperTrade.event_id == PaperTradeReplayPoint.event_id)
                .where(executed_trade_filter)
                .group_by(PaperTradeReplayPoint.event_id)
            ).all()
            avg_holding_minutes = session.execute(
                select(func.avg(PaperTrade.planned_holding_minutes)).where(
                    executed_trade_filter,
                    PaperTrade.planned_holding_minutes.is_not(None),
                )
            ).scalar_one()
            latest_portfolio_snapshot = session.execute(
                select(PaperPortfolioSnapshot)
                .join(PaperTrade, PaperTrade.event_id == PaperPortfolioSnapshot.event_id)
                .order_by(PaperPortfolioSnapshot.asof_ts.desc().nullslast())
                .order_by(PaperPortfolioSnapshot.timeline_seq.desc().nullslast())
                .order_by(
                    case((PaperTrade.trade_status == "closed", 0), else_=2).desc()
                )
                .order_by(PaperPortfolioSnapshot.event_id.desc())
                .limit(1)
            ).scalar_one_or_none()
            portfolio_snapshots = session.execute(
                select(
                    PaperPortfolioSnapshot.total_equity_after,
                )
                .order_by(PaperPortfolioSnapshot.asof_ts.asc().nullslast())
                .order_by(PaperPortfolioSnapshot.timeline_seq.asc().nullslast())
                .order_by(PaperPortfolioSnapshot.event_id.asc())
            ).all()
            executed_portfolio_rows = session.execute(
                select(
                    PaperTrade.entry_ts,
                    PaperTrade.exit_ts,
                    PaperPortfolioSnapshot.executed_quantity,
                    PaperPortfolioSnapshot.account_action,
                )
                .join(
                    PaperPortfolioSnapshot,
                    PaperPortfolioSnapshot.event_id == PaperTrade.event_id,
                )
                .where(
                    PaperPortfolioSnapshot.executed_quantity > 0,
                    PaperTrade.entry_ts.is_not(None),
                    PaperTrade.exit_ts.is_not(None),
                    PaperPortfolioSnapshot.account_action.in_(
                        ["round_trip", "round_trip_partial"]
                    ),
                )
            ).all()

        win_rate = (
            round(winning_trade_count / paper_trade_count, 4)
            if paper_trade_count
            else 0.0
        )
        avg_replay_phase_count = (
            round(
                sum(row.phase_count for row in replay_counts) / len(replay_counts),
                2,
            )
            if replay_counts
            else 0.0
        )
        ending_total_equity = (
            round(float(latest_portfolio_snapshot.total_equity_after), 2)
            if latest_portfolio_snapshot
            else 0.0
        )
        cash_balance = (
            round(float(latest_portfolio_snapshot.cash_after), 2)
            if latest_portfolio_snapshot
            else 0.0
        )
        portfolio_realized_pnl = (
            round(float(latest_portfolio_snapshot.realized_pnl_after), 2)
            if latest_portfolio_snapshot and latest_portfolio_snapshot.realized_pnl_after is not None
            else 0.0
        )
        portfolio_return_rate = (
            round((ending_total_equity - _INITIAL_CASH) / _INITIAL_CASH, 4)
            if latest_portfolio_snapshot
            else 0.0
        )
        portfolio_max_drawdown_bps = _compute_portfolio_max_drawdown_bps(
            portfolio_snapshots
        )

        return DashboardSummary(
            total_events=total_events,
            high_severity_events=high_severity_events,
            covered_symbols=covered_symbols,
            top_event_type=top_event_type_row[0] if top_event_type_row else None,
            dominant_operation_profile=dominant_operation_profile,
            dominant_strategy_template=dominant_template_row[0],
            dominant_template_match_count=dominant_template_row[1],
            dominant_template_executed_count=dominant_template_row[2],
            dominant_template_net_pnl=dominant_template_row[3],
            paper_trade_count=paper_trade_count,
            winning_trade_count=winning_trade_count,
            win_rate=win_rate,
            total_net_pnl=round(float(total_net_pnl or 0.0), 2),
            avg_net_return_bps=round(float(avg_net_return_bps or 0.0), 2),
            max_drawdown_bps=round(float(max_drawdown_bps or 0.0), 2),
            avg_replay_phase_count=avg_replay_phase_count,
            avg_holding_minutes=round(float(avg_holding_minutes or 0.0), 2),
            ending_total_equity=ending_total_equity,
            cash_balance=cash_balance,
            portfolio_realized_pnl=portfolio_realized_pnl,
            portfolio_return_rate=portfolio_return_rate,
            portfolio_max_drawdown_bps=portfolio_max_drawdown_bps,
            ending_snapshot_asof_ts=_format_snapshot_dt(latest_portfolio_snapshot.asof_ts)
            if latest_portfolio_snapshot
            else None,
            ending_snapshot_timeline_seq=latest_portfolio_snapshot.timeline_seq
            if latest_portfolio_snapshot
            else None,
            open_position_count=latest_portfolio_snapshot.open_position_count_after
            if latest_portfolio_snapshot
            else 0,
            peak_open_position_count=_compute_peak_open_position_count(
                executed_portfolio_rows
            ),
            strategy_hint=_build_strategy_hint(
                total_events=total_events,
                high_severity_events=high_severity_events,
                paper_trade_count=paper_trade_count,
                total_net_pnl=float(total_net_pnl or 0.0),
            ),
        )


def _build_strategy_hint(
    total_events: int,
    high_severity_events: int,
    paper_trade_count: int,
    total_net_pnl: float,
) -> str:
    if total_events == 0:
        return "先初始化演示数据，验证事件生成、检索和策略提示链路。"
    if paper_trade_count == 0:
        return "已识别事件，但尚未形成纸面交易结果，建议检查策略与模拟执行链路。"
    if total_net_pnl > 0:
        return "事件级纸面策略当前录得正收益，可继续对比时间线资金池状态变化。"
    if high_severity_events >= 4:
        return "高风险事件偏多，建议优先验证降频、延后执行和风险拦截策略。"
    if high_severity_events >= 1:
        return "存在重点风险窗口，建议先查看事件详情与对应策略提示。"
    return "当前风险温和，可先验证事件检索、详情联动和信号展示。"


def _compute_peak_open_position_count(executed_portfolio_rows) -> int:
    timeline: list[tuple] = []
    for row in executed_portfolio_rows:
        timeline.append((row.entry_ts, 1, 1))
        timeline.append((row.exit_ts, 0, -1))

    open_count = 0
    peak_count = 0
    for _, _, delta in sorted(timeline):
        open_count += delta
        if open_count > peak_count:
            peak_count = open_count

    return peak_count


def _compute_portfolio_max_drawdown_bps(portfolio_snapshots) -> float:
    peak_equity = _INITIAL_CASH
    max_drawdown_bps = 0.0

    for row in portfolio_snapshots:
        equity = float(row.total_equity_after or 0.0)
        if equity <= 0:
            continue
        if equity > peak_equity:
            peak_equity = equity
        drawdown_bps = (peak_equity - equity) / peak_equity * 10000
        if drawdown_bps > max_drawdown_bps:
            max_drawdown_bps = drawdown_bps

    return round(max_drawdown_bps, 2)


def _build_operation_profile_pairs(events) -> list[tuple[int, str]]:
    return [
        (int(row.event_id), str(row.operation_profile))
        for row in events
        if row.operation_profile
    ]


def _resolve_dominant_operation_profile(operation_profile_pairs) -> str | None:
    if not operation_profile_pairs:
        return None

    counts: dict[str, int] = {}
    for _, profile in operation_profile_pairs:
        counts[profile] = counts.get(profile, 0) + 1

    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]


def _resolve_dominant_strategy_template(
    template_trade_rows,
    operation_profile_pairs,
    dominant_operation_profile: str | None,
) -> tuple[str | None, int, int, float]:
    if not dominant_operation_profile:
        return None, 0, 0, 0.0

    dominant_event_ids = {
        event_id
        for event_id, profile in operation_profile_pairs
        if profile == dominant_operation_profile
    }
    if not dominant_event_ids:
        return None, 0, 0, 0.0

    counts: dict[str, dict[str, float | int]] = {}
    for row in template_trade_rows:
        if (
            row.event_id not in dominant_event_ids
            or not row.strategy_name
            or row.operation_profile != dominant_operation_profile
        ):
            continue

        stats = counts.setdefault(
            row.strategy_name,
            {"match_count": 0, "executed_count": 0, "net_pnl": 0.0},
        )
        stats["match_count"] += 1
        if row.trade_status == "closed":
            stats["executed_count"] += 1
            stats["net_pnl"] += float(row.net_pnl or 0.0)

    if not counts:
        return None, 0, 0, 0.0

    strategy_name, stats = sorted(
        counts.items(),
        key=lambda item: (
            -int(item[1]["match_count"]),
            -int(item[1]["executed_count"]),
            -float(item[1]["net_pnl"]),
            item[0],
        ),
    )[0]
    return (
        strategy_name,
        int(stats["match_count"]),
        int(stats["executed_count"]),
        round(float(stats["net_pnl"]), 2),
    )


def _format_snapshot_dt(value) -> str | None:
    if value is None:
        return None
    return value.astimezone().isoformat()
