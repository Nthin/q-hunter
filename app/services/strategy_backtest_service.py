from __future__ import annotations

import math
from collections import defaultdict

import json
import logging
from typing import Any

from sqlalchemy import select

from app.core.config import settings
from app.db.base import SessionLocal, ensure_runtime_schema
from app.db.models import BacktestRun, StrategySpec, StrategyVersion
from app.schemas.backtest import (
    BacktestCompareDiff,
    BacktestCompareResponse,
    BacktestCompareSnapshot,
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
from app.services.event_backtest_bridge import convert_detected_event_to_candidate
from app.services.event_source_adapters import get_event_source_by_type
from app.services.event_source_protocol import DetectionParams

logger = logging.getLogger(__name__)

_LEGACY_EVENT_TYPE_TO_SUBTYPE = {
    "daily_breakout": "breakout",
    "daily_reversal": "reversal",
    "daily_volume_surge": "volume_surge",
}
_ALLOWED_EVENT_SUBTYPES = {
    "breakout",
    "reversal",
    "volume_surge",
    "panic_oversold",
    "stat_arb_lag",
}

_BACKTESTABLE_EVENT_TYPES = {
    "daily_kline",
    "northbound_flow",
    "announcement_event",
    "dragon_tiger",
}

_NON_BACKTESTABLE_TYPES = {
    "book_flicker",
    "imbalance_spike",
    "trade_intensity_spike",
}


def _resolve_bound_event_subtype(
    *,
    event_type_code: str | None,
    compiler_payload: dict | None,
) -> str | None:
    if event_type_code != "daily_kline":
        return None

    if not isinstance(compiler_payload, dict):
        raise ValueError("daily_kline 策略缺少 compiler_payload，无法确定 event_subtype 绑定")

    event_binding = compiler_payload.get("event_binding")
    if not isinstance(event_binding, dict):
        raise ValueError("daily_kline 策略缺少合法 event_binding，无法确定 event_subtype 绑定")

    binding_event_type = event_binding.get("event_type")
    event_subtype = event_binding.get("event_subtype")

    if isinstance(binding_event_type, str) and binding_event_type in _LEGACY_EVENT_TYPE_TO_SUBTYPE:
        mapped_subtype = _LEGACY_EVENT_TYPE_TO_SUBTYPE[binding_event_type]
        if event_subtype is not None and event_subtype != mapped_subtype:
            raise ValueError("event_binding.event_subtype 与 legacy event_type 不匹配")
        return mapped_subtype

    if binding_event_type is not None and binding_event_type != "daily_kline":
        raise ValueError(f"不支持的 event_binding.event_type: {binding_event_type!r}")

    if event_subtype is None:
        raise ValueError("daily_kline 策略缺少合法 event_subtype 绑定")

    if not isinstance(event_subtype, str) or event_subtype not in _ALLOWED_EVENT_SUBTYPES:
        raise ValueError("daily_kline 策略缺少合法 event_subtype 绑定")

    return event_subtype


def _build_formula_entry_context(candidate, entry_context: dict[str, int]) -> dict[str, object]:
    signal_context = candidate.signal_context if isinstance(candidate.signal_context, dict) else {}
    top_features_context = signal_context.get("top_features_context")

    merged: dict[str, object] = {}
    if isinstance(top_features_context, dict):
        for key, value in top_features_context.items():
            merged[str(key)] = value
    for key, value in signal_context.items():
        merged[str(key)] = value
    for key, value in entry_context.items():
        merged[str(key)] = value
    return merged


class StrategyBacktestService:
    def run(self, payload: BacktestRunRequest) -> BacktestRunResult:
        ensure_runtime_schema()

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
                            StrategyVersion.spec_id == spec.id,
                        )
                    ).scalar_one_or_none()
                else:
                    version = session.execute(
                        select(StrategyVersion)
                        .where(
                            StrategyVersion.spec_id == spec.id,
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

        if spec.event_type_code in _NON_BACKTESTABLE_TYPES:
            raise ValueError(
                f"策略 {payload.strategy_key} 绑定的事件类型 {spec.event_type_code!r} "
                "属于盘口微观结构事件，不支持历史回测。"
            )
        if spec.event_type_code not in _BACKTESTABLE_EVENT_TYPES:
            raise ValueError(
                f"策略 {payload.strategy_key} 绑定的事件类型 {spec.event_type_code!r} 暂不支持历史回测。"
            )

        formula_engine: FormulaEngine | None = None
        if compiler_payload is not None:
            formula_engine = FormulaEngine(compiler_payload)
            if formula_engine.legacy_mode:
                logger.info("策略 %s 使用 legacy 回测模式（无 formula_version v2）", payload.strategy_key)
            else:
                logger.info("策略 %s 使用 v2 公式引擎回测", payload.strategy_key)

        if spec.event_type_code == "daily_kline":
            event_subtype = _resolve_bound_event_subtype(
                event_type_code=spec.event_type_code,
                compiler_payload=compiler_payload,
            )

            scope = build_query_scope(
                start_date=payload.start_date,
                end_date=payload.end_date,
                as_of_date=None,
                symbols=",".join(payload.symbols) if payload.symbols else None,
                event_type=spec.event_type_code,
                event_subtype=event_subtype,
                board=None,
                limit=settings.historical_eval_max_limit,
                offset=0,
            )

            bars_by_symbol = load_bars_by_symbol_for_scope(scope)
            candidates = detect_events(scope, bars_by_symbol)
        else:
            # --- non-daily_kline event source path ---
            event_source = get_event_source_by_type(spec.event_type_code)
            if event_source is None:
                raise ValueError(
                    f"策略 {payload.strategy_key} 对应的事件源 {spec.event_type_code!r} 未注册。"
                )

            from datetime import date as _date_type

            thresholds: dict[str, Any] = {}
            if compiler_payload is not None:
                thresholds = compiler_payload.get("thresholds", {})
                # Also extract threshold-like values from entry conditions
                for cond in (compiler_payload.get("entry_rules") or {}).get("conditions", []):
                    if isinstance(cond, dict) and "field" in cond and "value" in cond:
                        thresholds.setdefault(cond["field"], cond["value"])

            detection_params = DetectionParams(
                symbol=",".join(payload.symbols) if payload.symbols else "",
                start_date=_date_type.fromisoformat(payload.start_date),
                end_date=_date_type.fromisoformat(payload.end_date),
                strategy_code=payload.strategy_key,
                thresholds=thresholds,
            )
            detected_events = event_source.detect_events(detection_params)

            # Still need daily bars for trade date / bar lookup
            scope = build_query_scope(
                start_date=payload.start_date,
                end_date=payload.end_date,
                as_of_date=None,
                symbols=",".join(payload.symbols) if payload.symbols else None,
                event_type="daily_kline",
                event_subtype=None,
                board=None,
                limit=settings.historical_eval_max_limit,
                offset=0,
            )
            bars_by_symbol = load_bars_by_symbol_for_scope(scope)

            candidates = []
            for ev in detected_events:
                symbol_bars = bars_by_symbol.get(ev.symbol, [])
                symbol_bar_map = {b.trade_date: b for b in symbol_bars}
                candidates.append(convert_detected_event_to_candidate(ev, symbol_bar_map))
        candidates.sort(
            key=lambda candidate: (
                str(candidate.signal_context.get("entry_date") or candidate.trade_date),
                candidate.symbol,
                candidate.event_key,
            )
        )

        trades: list[BacktestTradeRecord] = []
        completed_pnls: list[float] = []

        global_trade_dates = sorted(
            {
                bar.trade_date
                for symbol_bars in bars_by_symbol.values()
                for bar in symbol_bars
            }
        )
        global_trade_date_index = {
            trade_date: index for index, trade_date in enumerate(global_trade_dates)
        }
        executed_entry_count_by_date: dict[str, int] = defaultdict(int)
        executed_trade_windows: list[tuple[str, str]] = []
        last_entry_index: int | None = None

        for candidate in candidates:
            strategy_plan = build_strategy_plan(candidate, formula_engine=formula_engine)
            symbol_bars = bars_by_symbol.get(candidate.symbol, [])
            signal_context = candidate.signal_context
            candidate_entry_date = signal_context.get("entry_date") if isinstance(signal_context, dict) else None

            trade_count_today = 0
            active_positions = 0
            bars_since_last_trade = 999

            if isinstance(candidate_entry_date, str):
                trade_count_today = int(executed_entry_count_by_date.get(candidate_entry_date, 0))
                active_positions = sum(
                    1
                    for entry_date, exit_date in executed_trade_windows
                    if entry_date <= candidate_entry_date <= exit_date
                )

                current_index = global_trade_date_index.get(candidate_entry_date)
                last_index = last_entry_index
                if current_index is not None and last_index is not None:
                    bars_since_last_trade = max(0, current_index - last_index)

            entry_context = {
                "trade_count_today": trade_count_today,
                "active_positions": active_positions,
                "bars_since_last_trade": bars_since_last_trade,
            }

            entry_consumed = False
            if (
                formula_engine is not None
                and not formula_engine.legacy_mode
                and isinstance(candidate_entry_date, str)
            ):
                entry_bar = next(
                    (bar for bar in symbol_bars if bar.trade_date == candidate_entry_date),
                    None,
                )
                if entry_bar is not None and entry_bar.open is not None:
                    entry_consumed = formula_engine.evaluate_entry(
                        entry_bar,
                        context=_build_formula_entry_context(candidate, entry_context),
                        trade_count_today=trade_count_today,
                        active_positions=active_positions,
                        bars_since_last_trade=bars_since_last_trade,
                    )

            replay_result = replay_event(
                candidate,
                symbol_bars,
                strategy_plan,
                formula_engine=formula_engine,
                entry_context=entry_context,
                slippage_bps=payload.slippage_bps,
            )

            if formula_engine is None or formula_engine.legacy_mode:
                entry_consumed = replay_result.trade_status in {
                    "completed",
                    "insufficient_future_bars",
                    "invalid_hold_bar",
                    "invalid_exit_bar",
                }
            else:
                entry_consumed = entry_consumed and replay_result.trade_status not in {
                    "skipped_risk_control",
                    "skipped_insufficient_cash",
                    "invalid_entry_bar",
                }

            if entry_consumed and replay_result.entry_date is not None:
                executed_entry_count_by_date[replay_result.entry_date] += 1
                entry_index = global_trade_date_index.get(replay_result.entry_date)
                if entry_index is not None:
                    last_entry_index = entry_index
                executed_trade_windows.append(
                    (replay_result.entry_date, replay_result.exit_date or payload.end_date)
                )

            if replay_result.trade_status == "completed":
                pnl = float(replay_result.net_pnl or 0.0)
                completed_pnls.append(pnl)
                trades.append(
                    BacktestTradeRecord(
                        symbol=candidate.symbol,
                        event_type=candidate.event_type,
                        event_subtype=candidate.event_subtype,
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
            slippage_bps=payload.slippage_bps,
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
                slippage_bps=payload.slippage_bps,
                symbols_evaluated=symbols_evaluated,
                version_id=version_id,
                result_json={
                    "slippage_bps": payload.slippage_bps,
                    "trades": [t.model_dump() for t in trades],
                    "equity_curve": [e.model_dump() for e in equity_curve],
                },
            )
            session.add(run_record)
            session.commit()

        return result

    def get_history(self, limit: int = 20) -> BacktestHistoryResponse:
        ensure_runtime_schema()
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
                slippage_bps=r.slippage_bps,
                run_at=r.run_at.isoformat() if r.run_at else None,
            )
            for r in rows
        ]
        return BacktestHistoryResponse(items=items)

    def compare(self, run_id_a: int, run_id_b: int) -> BacktestCompareResponse:
        ensure_runtime_schema()
        with SessionLocal() as session:
            run_a = session.execute(select(BacktestRun).where(BacktestRun.id == run_id_a)).scalar_one_or_none()
            run_b = session.execute(select(BacktestRun).where(BacktestRun.id == run_id_b)).scalar_one_or_none()

        if run_a is None or run_b is None:
            raise ValueError("回测记录不存在")

        snapshot_a = BacktestCompareSnapshot(
            run_id=run_a.id,
            strategy_key=run_a.strategy_key,
            strategy_name=run_a.strategy_name,
            start_date=run_a.start_date,
            end_date=run_a.end_date,
            total_events=run_a.total_events,
            completed_trades=run_a.completed_trades,
            win_rate=run_a.win_rate,
            total_net_pnl=run_a.total_net_pnl,
            avg_net_return_bps=run_a.avg_net_return_bps,
            max_drawdown_bps=run_a.max_drawdown_bps,
            sharpe_ratio=run_a.sharpe_ratio,
            slippage_bps=run_a.slippage_bps,
            run_at=run_a.run_at.isoformat() if run_a.run_at else None,
        )
        snapshot_b = BacktestCompareSnapshot(
            run_id=run_b.id,
            strategy_key=run_b.strategy_key,
            strategy_name=run_b.strategy_name,
            start_date=run_b.start_date,
            end_date=run_b.end_date,
            total_events=run_b.total_events,
            completed_trades=run_b.completed_trades,
            win_rate=run_b.win_rate,
            total_net_pnl=run_b.total_net_pnl,
            avg_net_return_bps=run_b.avg_net_return_bps,
            max_drawdown_bps=run_b.max_drawdown_bps,
            sharpe_ratio=run_b.sharpe_ratio,
            slippage_bps=run_b.slippage_bps,
            run_at=run_b.run_at.isoformat() if run_b.run_at else None,
        )

        sharpe_diff: float | None = None
        if run_a.sharpe_ratio is not None and run_b.sharpe_ratio is not None:
            sharpe_diff = run_b.sharpe_ratio - run_a.sharpe_ratio

        slippage_diff: float | None = None
        if run_a.slippage_bps is not None and run_b.slippage_bps is not None:
            slippage_diff = run_b.slippage_bps - run_a.slippage_bps

        diff = BacktestCompareDiff(
            completed_trades=(run_b.completed_trades or 0) - (run_a.completed_trades or 0),
            win_rate=(run_b.win_rate or 0.0) - (run_a.win_rate or 0.0),
            total_net_pnl=(run_b.total_net_pnl or 0.0) - (run_a.total_net_pnl or 0.0),
            avg_net_return_bps=(run_b.avg_net_return_bps or 0.0) - (run_a.avg_net_return_bps or 0.0),
            max_drawdown_bps=(run_b.max_drawdown_bps or 0.0) - (run_a.max_drawdown_bps or 0.0),
            sharpe_ratio=sharpe_diff,
            slippage_bps=slippage_diff,
        )

        return BacktestCompareResponse(run_a=snapshot_a, run_b=snapshot_b, diff=diff)
