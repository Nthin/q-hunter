from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime

from sqlalchemy import select

from app.db.base import SessionLocal
from app.db.models import BacktestRun, BrokerSimulatorOrder, PaperTrade, StrategySpec
from app.schemas.strategy_performance import (
    EquityCurvePoint,
    RadarDimension,
    StrategyCompareItem,
    StrategyCompareRequest,
    StrategyCompareResponse,
    StrategyPerformanceDetailResponse,
    StrategyPerformanceListResponse,
    StrategyPerformanceSummary,
    StrategyTradeListResponse,
    TradeDetail,
)


def _format_dt(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.isoformat()


def _holding_minutes(trade: PaperTrade) -> float | None:
    if trade.entry_ts and trade.exit_ts:
        return (trade.exit_ts - trade.entry_ts).total_seconds() / 60.0
    if trade.planned_holding_minutes is not None:
        return float(trade.planned_holding_minutes)
    return None


def _to_trade_detail(trade: PaperTrade) -> TradeDetail:
    return TradeDetail(
        trade_id=trade.id,
        event_id=trade.event_id,
        symbol=trade.symbol,
        strategy_name=trade.strategy_name,
        trade_status=trade.trade_status,
        entry_ts=_format_dt(trade.entry_ts),
        exit_ts=_format_dt(trade.exit_ts),
        entry_price=trade.entry_price,
        exit_price=trade.exit_price,
        quantity=trade.quantity,
        gross_pnl=trade.gross_pnl,
        net_pnl=trade.net_pnl,
        net_return_bps=trade.net_return_bps,
        holding_minutes=_holding_minutes(trade),
    )


def _compute_summary(
    strategy_key: str,
    strategy_name: str,
    strategy_family: str | None,
    category: str | None,
    trades: list[PaperTrade],
) -> StrategyPerformanceSummary:
    completed = [t for t in trades if t.trade_status == "completed"]
    trade_count = len(completed)
    if trade_count == 0:
        return StrategyPerformanceSummary(
            strategy_key=strategy_key,
            strategy_name=strategy_name,
            strategy_family=strategy_family,
            category=category,
        )

    pnls = [float(t.net_pnl or 0.0) for t in completed]
    total_pnl = round(sum(pnls), 2)
    winning = sum(1 for p in pnls if p > 0)
    win_rate = round(winning / trade_count, 4)
    max_dd = round(min(float(t.max_drawdown_bps or 0.0) for t in completed), 2)

    # Sharpe ratio (annualized, assuming daily returns)
    sharpe = None
    if trade_count >= 2:
        mean_pnl = sum(pnls) / trade_count
        variance = sum((p - mean_pnl) ** 2 for p in pnls) / (trade_count - 1)
        std = math.sqrt(variance) if variance > 0 else 0.0
        if std > 0:
            sharpe = round((mean_pnl / std) * math.sqrt(252), 4)

    holding_mins = [_holding_minutes(t) for t in completed]
    valid_mins = [m for m in holding_mins if m is not None]
    avg_holding = round(sum(valid_mins) / len(valid_mins), 2) if valid_mins else None

    last_exit = max((t.exit_ts for t in completed if t.exit_ts), default=None)

    return StrategyPerformanceSummary(
        strategy_key=strategy_key,
        strategy_name=strategy_name,
        strategy_family=strategy_family,
        category=category,
        total_pnl=total_pnl,
        win_rate=win_rate,
        max_drawdown_bps=max_dd,
        sharpe_ratio=sharpe,
        avg_holding_minutes=avg_holding,
        trade_count=trade_count,
        last_trade_at=_format_dt(last_exit),
    )


def _build_equity_curve(trades: list[PaperTrade]) -> list[EquityCurvePoint]:
    completed = sorted(
        [t for t in trades if t.trade_status == "completed" and t.exit_ts],
        key=lambda t: t.exit_ts,  # type: ignore[arg-type]
    )
    if not completed:
        return []

    daily_pnl: dict[str, float] = defaultdict(float)
    for t in completed:
        day = t.exit_ts.strftime("%Y-%m-%d")  # type: ignore[union-attr]
        daily_pnl[day] += float(t.net_pnl or 0.0)

    curve: list[EquityCurvePoint] = []
    cumulative = 0.0
    for day in sorted(daily_pnl.keys()):
        cumulative += daily_pnl[day]
        curve.append(EquityCurvePoint(date=day, cumulative_pnl=round(cumulative, 2)))
    return curve


def _merge_simulator_orders(
    trades_by_family: dict[str, list[PaperTrade]],
    sim_orders: list[BrokerSimulatorOrder],
    spec_map: dict[int, StrategySpec],
) -> None:
    """Merge filled BrokerSimulatorOrders into trades_by_family as synthetic PaperTrade-like objects."""
    for order in sim_orders:
        if order.order_status not in ("filled", "FILLED", "completed"):
            continue
        if not order.avg_fill_price or not order.filled_quantity:
            continue
        spec = spec_map.get(order.strategy_id) if order.strategy_id else None
        family_key = spec.strategy_family if spec else (order.strategy_template or order.symbol)
        # Build a lightweight object that _compute_summary can consume
        synthetic = PaperTrade.__new__(PaperTrade)
        synthetic.id = -(order.id)  # Negative IDs to avoid collision
        synthetic.event_id = order.event_id
        synthetic.symbol = order.symbol
        synthetic.strategy_name = spec.name if spec else (order.strategy_template or "simulator")
        synthetic.strategy_family = family_key
        synthetic.trade_status = "completed"
        synthetic.entry_ts = order.submitted_at
        synthetic.exit_ts = order.updated_at or order.submitted_at
        synthetic.entry_price = order.avg_fill_price
        synthetic.exit_price = order.avg_fill_price  # Same price; PnL from fills
        synthetic.quantity = order.filled_quantity
        synthetic.gross_pnl = 0.0
        synthetic.net_pnl = 0.0
        synthetic.net_return_bps = 0.0
        synthetic.max_drawdown_bps = 0.0
        synthetic.planned_holding_minutes = None
        trades_by_family[family_key].append(synthetic)


def _load_spec_id_map(specs: list) -> dict[int, StrategySpec]:
    """Build strategy_spec.id -> StrategySpec mapping."""
    return {s.id: s for s in specs if s.id is not None}


def _merge_backtest_runs(
    trades_by_family: dict[str, list[PaperTrade]],
    backtest_runs: list[BacktestRun],
    spec_by_key: dict[str, StrategySpec],
) -> None:
    """Merge backtest trade records into trades_by_family as synthetic PaperTrade-like objects."""
    synthetic_id = -100_000
    for run in backtest_runs:
        result_json = run.result_json or {}
        raw_trades = result_json.get("trades", [])
        spec = spec_by_key.get(run.strategy_key)
        family_key = spec.strategy_family if spec else run.strategy_key
        for t in raw_trades:
            if t.get("trade_status") != "completed":
                continue
            synthetic_id -= 1
            synthetic = PaperTrade.__new__(PaperTrade)
            synthetic.id = synthetic_id
            synthetic.event_id = None
            synthetic.symbol = t.get("symbol", "")
            synthetic.strategy_name = run.strategy_name or (spec.name if spec else run.strategy_key)
            synthetic.strategy_family = family_key
            synthetic.trade_status = "completed"
            synthetic.entry_ts = run.run_at
            synthetic.exit_ts = run.run_at
            synthetic.entry_price = t.get("entry_price")
            synthetic.exit_price = t.get("exit_price")
            synthetic.quantity = t.get("quantity", 0)
            synthetic.gross_pnl = t.get("net_pnl", 0.0)
            synthetic.net_pnl = t.get("net_pnl", 0.0)
            synthetic.net_return_bps = t.get("net_return_bps", 0.0)
            synthetic.max_drawdown_bps = 0.0
            synthetic.planned_holding_minutes = (t.get("holding_days") or 0) * 1440 if t.get("holding_days") else None
            synthetic.pnl = t.get("net_pnl", 0.0)
            synthetic.note = f"[backtest] {run.strategy_key} {run.start_date}~{run.end_date}"
            trades_by_family[family_key].append(synthetic)


class StrategyPerformanceService:
    def list_performance(self) -> StrategyPerformanceListResponse:
        with SessionLocal() as session:
            specs = session.execute(select(StrategySpec)).scalars().all()
            all_trades = session.execute(select(PaperTrade)).scalars().all()
            sim_orders = (
                session.execute(
                    select(BrokerSimulatorOrder).where(
                        BrokerSimulatorOrder.order_status.in_(["filled", "FILLED", "completed"])
                    )
                )
                .scalars()
                .all()
            )
            backtest_runs = session.execute(select(BacktestRun)).scalars().all()

        spec_by_key: dict[str, StrategySpec] = {s.code: s for s in specs}
        trades_by_family: dict[str, list[PaperTrade]] = defaultdict(list)
        for t in all_trades:
            key = t.strategy_family or t.strategy_name
            trades_by_family[key].append(t)
        _merge_simulator_orders(trades_by_family, list(sim_orders), _load_spec_id_map(specs))
        _merge_backtest_runs(trades_by_family, list(backtest_runs), spec_by_key)

        spec_map: dict[str, StrategySpec] = {}
        for s in specs:
            spec_map[s.strategy_family] = s

        items: list[StrategyPerformanceSummary] = []
        seen_keys: set[str] = set()
        for s in specs:
            key = s.code
            if key in seen_keys:
                continue
            seen_keys.add(key)
            family_trades = trades_by_family.get(s.strategy_family, [])
            items.append(
                _compute_summary(key, s.name, s.strategy_family, s.category, family_trades)
            )

        # Include orphan trade groups not matched to any spec
        for family_key, family_trades in trades_by_family.items():
            if family_key not in {s.strategy_family for s in specs}:
                name = family_trades[0].strategy_name if family_trades else family_key
                items.append(
                    _compute_summary(family_key, name, family_key, None, family_trades)
                )

        items.sort(key=lambda x: x.total_pnl, reverse=True)
        return StrategyPerformanceListResponse(items=items)

    def get_performance_detail(self, strategy_key: str) -> StrategyPerformanceDetailResponse | None:
        with SessionLocal() as session:
            spec = session.execute(
                select(StrategySpec).where(StrategySpec.code == strategy_key)
            ).scalar_one_or_none()
            if spec is None:
                return None

            trades = (
                session.execute(
                    select(PaperTrade).where(PaperTrade.strategy_family == spec.strategy_family)
                )
                .scalars()
                .all()
            )
            sim_orders = (
                session.execute(
                    select(BrokerSimulatorOrder).where(
                        BrokerSimulatorOrder.strategy_id == spec.id,
                        BrokerSimulatorOrder.order_status.in_(["filled", "FILLED", "completed"]),
                    )
                )
                .scalars()
                .all()
            )
            backtest_runs = (
                session.execute(
                    select(BacktestRun).where(BacktestRun.strategy_key == strategy_key)
                )
                .scalars()
                .all()
            )

        # Merge simulator orders and backtest runs into the trade list
        trades_by_family: dict[str, list[PaperTrade]] = defaultdict(list)
        for t in trades:
            trades_by_family[spec.strategy_family].append(t)
        _merge_simulator_orders(trades_by_family, list(sim_orders), {spec.id: spec})
        _merge_backtest_runs(trades_by_family, list(backtest_runs), {spec.code: spec})
        merged_trades = trades_by_family.get(spec.strategy_family, list(trades))

        summary = _compute_summary(spec.code, spec.name, spec.strategy_family, spec.category, merged_trades)
        equity_curve = _build_equity_curve(merged_trades)
        trade_details = [_to_trade_detail(t) for t in merged_trades]
        return StrategyPerformanceDetailResponse(
            summary=summary,
            equity_curve=equity_curve,
            trades=trade_details,
        )

    def list_trades(
        self,
        strategy_key: str,
        limit: int = 50,
        offset: int = 0,
    ) -> StrategyTradeListResponse | None:
        with SessionLocal() as session:
            spec = session.execute(
                select(StrategySpec).where(StrategySpec.code == strategy_key)
            ).scalar_one_or_none()
            if spec is None:
                return None

            trades = (
                session.execute(
                    select(PaperTrade)
                    .where(PaperTrade.strategy_family == spec.strategy_family)
                    .order_by(PaperTrade.id.desc())
                )
                .scalars()
                .all()
            )

        total = len(trades)
        page = trades[offset : offset + limit]
        return StrategyTradeListResponse(
            items=[_to_trade_detail(t) for t in page],
            total=total,
        )

    def compare(self, payload: StrategyCompareRequest) -> StrategyCompareResponse:
        with SessionLocal() as session:
            specs = (
                session.execute(
                    select(StrategySpec).where(StrategySpec.code.in_(payload.strategy_keys))
                )
                .scalars()
                .all()
            )
            all_trades = session.execute(select(PaperTrade)).scalars().all()
            sim_orders = (
                session.execute(
                    select(BrokerSimulatorOrder).where(
                        BrokerSimulatorOrder.order_status.in_(["filled", "FILLED", "completed"])
                    )
                )
                .scalars()
                .all()
            )

        trades_by_family: dict[str, list[PaperTrade]] = defaultdict(list)
        for t in all_trades:
            key = t.strategy_family or t.strategy_name
            trades_by_family[key].append(t)
        _merge_simulator_orders(trades_by_family, list(sim_orders), _load_spec_id_map(specs))

        summaries: list[StrategyPerformanceSummary] = []
        for s in specs:
            family_trades = trades_by_family.get(s.strategy_family, [])
            summaries.append(
                _compute_summary(s.code, s.name, s.strategy_family, s.category, family_trades)
            )

        # Normalize for radar chart
        max_pnl = max((abs(s.total_pnl) for s in summaries), default=1.0) or 1.0
        max_wr = max((s.win_rate for s in summaries), default=1.0) or 1.0
        max_dd = max((abs(s.max_drawdown_bps) for s in summaries), default=1.0) or 1.0
        max_sharpe = max((abs(s.sharpe_ratio or 0) for s in summaries), default=1.0) or 1.0
        max_tc = max((s.trade_count for s in summaries), default=1) or 1

        items: list[StrategyCompareItem] = []
        for s in summaries:
            radar = [
                RadarDimension(label="收益", value=round(s.total_pnl / max_pnl, 4)),
                RadarDimension(label="胜率", value=round(s.win_rate / max_wr, 4)),
                RadarDimension(label="回撤", value=round(abs(s.max_drawdown_bps) / max_dd, 4)),
                RadarDimension(label="夏普", value=round(abs(s.sharpe_ratio or 0) / max_sharpe, 4)),
                RadarDimension(label="交易频率", value=round(s.trade_count / max_tc, 4)),
            ]
            items.append(
                StrategyCompareItem(
                    strategy_key=s.strategy_key,
                    strategy_name=s.strategy_name,
                    total_pnl=s.total_pnl,
                    win_rate=s.win_rate,
                    max_drawdown_bps=s.max_drawdown_bps,
                    sharpe_ratio=s.sharpe_ratio,
                    trade_count=s.trade_count,
                    radar=radar,
                )
            )
        return StrategyCompareResponse(items=items)
