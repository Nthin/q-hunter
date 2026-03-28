from __future__ import annotations

import math
from collections import defaultdict

import json
import logging

from sqlalchemy import select

from app.db.base import SessionLocal
from app.db.models import BacktestRun, StrategySpec, StrategyVersion
from app.schemas.backtest import (
    BacktestEquityCurvePoint,
    BacktestHistoryItem,
    BacktestHistoryResponse,
    BacktestRunRequest,
    BacktestRunResult,
    BacktestTradeRecord,
)
from app.services.historical_event_detector import detect_events
from app.services.historical_market_data_service import (
    build_query_scope,
    load_bars_by_symbol_for_scope,
)
from app.services.historical_replay_service import replay_event
from app.services.historical_strategy_adapter import build_strategy_plan
from app.services.strategy_formula_engine import FormulaEngine

logger = logging.getLogger(__name__)


class StrategyBacktestService:
    def run(self, payload: BacktestRunRequest) -> BacktestRunResult:

        with SessionLocal() as session:
            spec = session.execute(
                select(StrategySpec).where(StrategySpec.code == payload.strategy_key)
            ).scalar_one_or_none()

            # Load strategy version for formula engine
            version_id: int | None = None
            compiler_payload: dict | None = None
            if spec is not None:
                if payload.version_id is not None:
                    version = session.execute(
                        select(StrategyVersion).where(
                            StrategyVersion.id == payload.version_id,
                            StrategyVersion.strategy_spec_id == spec.id,
                        )
                    ).scalar_one_or_none()
                else:
                    version = session.execute(
                        select(StrategyVersion)
                        .where(
                            StrategyVersion.strategy_spec_id == spec.id,
                            StrategyVersion.is_active == True,  # noqa: E712
                        )
                        .order_by(StrategyVersion.version_no.desc())
                        .limit(1)
                    ).scalar_one_or_none()
                if version is not None:
                    version_id = version.id
                    raw = version.compiler_payload
                    if isinstance(raw, dict):
                        compiler_payload = raw
                    elif isinstance(raw, str):
                        try:
                            compiler_payload = json.loads(raw)
                        except (json.JSONDecodeError, TypeError):
                            compiler_payload = None

        if spec is None:
            raise ValueError(f"策略 {payload.strategy_key} 不存在。")

        formula_engine: FormulaEngine | None = None
        if compiler_payload is not None:
            formula_engine = FormulaEngine(compiler_payload)
            if formula_engine.legacy_mode:
                logger.info("策略 %s 使用 legacy 回测模式（无 formula_version v2）", payload.strategy_key)
            else:
                logger.info("策略 %s 使用 v2 公式引擎回测", payload.strategy_key)

        scope = build_query_scope(
            start_date=payload.start_date,
            end_date=payload.end_date,
            as_of_date=None,
            symbols=",".join(payload.symbols) if payload.symbols else None,
            event_type=spec.event_type_code,
            board=None,
            limit=9999,
            offset=0,
        )

        bars_by_symbol = load_bars_by_symbol_for_scope(scope)
        candidates = detect_events(scope, bars_by_symbol)

        trades: list[BacktestTradeRecord] = []
        completed_pnls: list[float] = []

        for candidate in candidates:
            strategy_plan = build_strategy_plan(candidate, formula_engine=formula_engine)
            symbol_bars = bars_by_symbol.get(candidate.symbol, [])
            replay_result = replay_event(candidate, symbol_bars, strategy_plan, formula_engine=formula_engine)

            if replay_result.trade_status == "completed":
                pnl = float(replay_result.net_pnl or 0.0)
                completed_pnls.append(pnl)
                trades.append(
                    BacktestTradeRecord(
                        symbol=candidate.symbol,
                        event_type=candidate.event_type,
                        trade_date=candidate.trade_date,
                        entry_price=replay_result.entry_price,
                        exit_price=replay_result.exit_price,
                        quantity=replay_result.quantity or 0,
                        net_pnl=replay_result.net_pnl,
                        net_return_bps=replay_result.net_return_bps,
                        holding_days=replay_result.holding_days,
                        trade_status="completed",
                        source="backtest",
                    )
                )

        completed_count = len(completed_pnls)
        winning_count = sum(1 for p in completed_pnls if p > 0)
        total_pnl = round(sum(completed_pnls), 2)
        win_rate = round(winning_count / completed_count, 4) if completed_count else 0.0
        avg_return = 0.0
        max_dd = 0.0
        sharpe = None

        if completed_count:
            return_bps_list = [float(t.net_return_bps or 0.0) for t in trades]
            avg_return = round(sum(return_bps_list) / completed_count, 2)
            max_dd = round(
                min(
                    (float(r.net_return_bps or 0.0) for r in trades),
                    default=0.0,
                ),
                2,
            )
            if completed_count >= 2:
                mean_p = sum(completed_pnls) / completed_count
                var = sum((p - mean_p) ** 2 for p in completed_pnls) / (completed_count - 1)
                std = math.sqrt(var) if var > 0 else 0.0
                if std > 0:
                    sharpe = round((mean_p / std) * math.sqrt(252), 4)

        # Build equity curve
        daily_pnl: dict[str, float] = defaultdict(float)
        for t in trades:
            daily_pnl[t.trade_date] += float(t.net_pnl or 0.0)
        equity_curve: list[BacktestEquityCurvePoint] = []
        cumulative = 0.0
        for day in sorted(daily_pnl.keys()):
            cumulative += daily_pnl[day]
            equity_curve.append(BacktestEquityCurvePoint(date=day, cumulative_pnl=round(cumulative, 2)))

        symbols_evaluated = sorted({c.symbol for c in candidates})

        result = BacktestRunResult(
            strategy_key=payload.strategy_key,
            strategy_name=spec.name,
            start_date=payload.start_date,
            end_date=payload.end_date,
            symbols_evaluated=symbols_evaluated,
            total_events=len(candidates),
            completed_trades=completed_count,
            winning_trades=winning_count,
            win_rate=win_rate,
            total_net_pnl=total_pnl,
            avg_net_return_bps=avg_return,
            max_drawdown_bps=max_dd,
            sharpe_ratio=sharpe,
            trades=trades,
            equity_curve=equity_curve,
        )

        # Persist to database
        with SessionLocal() as session:
            run_record = BacktestRun(
                strategy_key=payload.strategy_key,
                strategy_name=spec.name,
                start_date=payload.start_date,
                end_date=payload.end_date,
                total_events=len(candidates),
                completed_trades=completed_count,
                win_rate=win_rate,
                total_net_pnl=total_pnl,
                sharpe_ratio=sharpe,
                max_drawdown_bps=max_dd,
                avg_net_return_bps=avg_return,
                symbols_evaluated=symbols_evaluated,
                version_id=version_id,
                result_json={
                    "trades": [t.model_dump() for t in trades],
                    "equity_curve": [e.model_dump() for e in equity_curve],
                },
            )
            session.add(run_record)
            session.commit()

        return result

    def get_history(self, limit: int = 20) -> BacktestHistoryResponse:
        with SessionLocal() as session:
            rows = (
                session.execute(
                    select(BacktestRun)
                    .order_by(BacktestRun.run_at.desc())
                    .limit(limit)
                )
                .scalars()
                .all()
            )
        items = [
            BacktestHistoryItem(
                id=r.id,
                strategy_key=r.strategy_key,
                strategy_name=r.strategy_name,
                start_date=r.start_date,
                end_date=r.end_date,
                total_events=r.total_events,
                completed_trades=r.completed_trades,
                win_rate=r.win_rate,
                total_net_pnl=r.total_net_pnl,
                run_at=r.run_at.isoformat() if r.run_at else None,
            )
            for r in rows
        ]
        return BacktestHistoryResponse(items=items)
