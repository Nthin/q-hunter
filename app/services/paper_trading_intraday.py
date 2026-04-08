"""盘中模拟交易执行逻辑。"""

from __future__ import annotations

from datetime import datetime, time as time_type, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.config import settings
from app.db.models import PaperTrade
from app.db.models import DecisionSnapshot
from app.domain.factors.base import FactorCache, FactorContext
from app.domain.strategies.base import StrategyCategory, StrategyContext, StrategyStatus
from app.domain.strategies.signal_aggregator import ActionVerdict, aggregate_signals

if TYPE_CHECKING:
    from app.db.models import PaperTradingSession, StrategyGroupMember
    from app.services.paper_trading_service import PaperTradingService

_CST = ZoneInfo("Asia/Shanghai")
_BASE_INTRADAY_STRATEGIES = {
    "opening_auction_continuation",
    "false_breakout_trap",
}
_EXTENDED_INTRADAY_STRATEGIES = {
    "hidden_accumulation",
    "high_distribution_divergence",
    "machine_oscillation_harvest",
}


def execute_intraday(
    service: "PaperTradingService",
    session_id: int,
    now_cst: datetime | None = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    now_cst = now_cst or datetime.now(_CST)
    if now_cst.tzinfo is None:
        now_cst = now_cst.replace(tzinfo=_CST)
    else:
        now_cst = now_cst.astimezone(_CST)

    trade_date = now_cst.date().isoformat()
    slot_label = now_cst.strftime("%H%M")
    session = service._get_session(session_id)
    if session.status != "active":
        raise ValueError(f"会话 {session_id} 当前状态为 {session.status}，无法执行")

    group = service.db.get(service._strategy_group_model(), session.group_id)
    if group is None:
        raise ValueError(f"策略组 {session.group_id} 不存在")

    if not force and not _is_now_in_market_session(now_cst):
        return {
            "trade_date": trade_date,
            "tick_time": now_cst.isoformat(),
            "trades_count": 0,
            "open_count": 0,
            "exit_count": 0,
            "skipped": True,
            "reason": "当前不在盘中执行窗口",
        }

    members = (
        service.db.query(service._strategy_group_member_model())
        .filter(
            service._strategy_group_member_model().group_id == session.group_id,
            service._strategy_group_member_model().enabled.is_(True),
        )
        .all()
    )
    strategies, weights, params_overrides = _load_intraday_strategies(service, members)
    if not strategies:
        return {
            "trade_date": trade_date,
            "tick_time": now_cst.isoformat(),
            "trades_count": 0,
            "open_count": 0,
            "exit_count": 0,
            "skipped": True,
            "reason": "当前策略组无可盘中执行策略",
        }

    entry_start, entry_end = _resolve_window(
        group.execution_constraints.get("entry_time_window")
        if isinstance(group.execution_constraints, dict)
        else None,
        settings.paper_trading_intraday_entry_start,
        settings.paper_trading_intraday_entry_end,
    )
    exit_start, exit_end = _resolve_window(
        group.execution_constraints.get("exit_time_window")
        if isinstance(group.execution_constraints, dict)
        else None,
        settings.paper_trading_intraday_exit_start,
        settings.paper_trading_intraday_exit_end,
    )
    in_entry_window = _is_now_in_custom_window(now_cst, entry_start, entry_end)
    in_exit_window = _is_now_in_custom_window(now_cst, exit_start, exit_end)

    _apply_loss_budget(service, session, session_id)

    gateway = service._get_realtime_market_provider()
    local_positions = service._load_local_positions(session_id)
    candidates = list(
        dict.fromkeys([*local_positions.keys(), *service._get_coarse_candidates()])
    )

    gateway.prefetch_snapshots(candidates)
    td = now_cst.date()
    lookback_start = (td - timedelta(days=60)).isoformat()
    decision_time = now_cst.replace(second=0, microsecond=0)
    need_minute = bool(set(strategies.keys()) & service._intraday_minute_strategies())

    open_signals: list[tuple[str, float, str, Any]] = []
    add_signals: list[tuple[str, float, str, Any]] = []
    reduce_signals: list[tuple[str, Any]] = []
    exit_signals: list[tuple[str, Any]] = []
    evaluated_count = 0

    for symbol in candidates:
        snapshot = gateway.get_snapshot(
            symbol, include_bridge=symbol in local_positions
        )
        if snapshot is None or snapshot.last_price is None:
            continue
        daily_bars = _build_intraday_daily_bars(
            service, symbol, lookback_start, trade_date, snapshot
        )
        if daily_bars is None or daily_bars.empty:
            continue

        minute_bars = None
        if need_minute:
            minute_result = gateway.get_minute_bars(symbol, trade_date, freq="5")
            if minute_result.available and minute_result.data is not None:
                minute_bars = _patch_minute_bars(minute_result.data, snapshot)

        factor_ctx = FactorContext(
            symbol=symbol,
            trade_date=trade_date,
            daily_bars=daily_bars,
            minute_bars=minute_bars,
            northbound=None,
            dragon_tiger=[],
            events=[],
            event_scores={},
            sector_data=None,
            extra={
                "quote_snapshot": {
                    "last_price": snapshot.last_price,
                    "open_price": snapshot.open_price,
                    "high_price": snapshot.high_price,
                    "low_price": snapshot.low_price,
                    "prev_close": snapshot.prev_close,
                    "sources": snapshot.sources,
                }
            },
        )
        factor_cache = FactorCache()
        hunt_results = []
        avoid_results = []
        for code, strategy_instance in strategies.items():
            meta = service.registry.get_meta(code)
            if meta is None:
                continue
            effective_params = {
                **meta.default_params,
                **params_overrides.get(code, {}),
            }
            ctx = StrategyContext(
                factor_ctx=factor_ctx,
                factor_cache=factor_cache,
                params=effective_params,
            )
            try:
                result = strategy_instance.evaluate(ctx, symbol)
            except Exception:
                continue
            if meta.category == StrategyCategory.HUNT:
                hunt_results.append(result)
            else:
                avoid_results.append(result)

        aggregated = aggregate_signals(
            symbol=symbol,
            trade_date=trade_date,
            hunt_results=hunt_results,
            avoid_results=avoid_results,
            weights={code: weights.get(code, 1.0) for code in weights},
            threshold=group.signal_threshold,
            avoid_policy=group.avoid_policy,
            weight_mode=group.weight_mode,
            action_policy=group.action_policy or {},
            has_position=(
                symbol in local_positions and local_positions[symbol].quantity > 0
            ),
        )
        _upsert_intraday_decision_snapshot(
            service=service,
            session_id=session.id,
            symbol=symbol,
            decision_time=decision_time,
            hunt_results=hunt_results,
            aggregated=aggregated,
        )
        evaluated_count += 1

        trigger_code = str(aggregated.detail.get("top_hunt_code", ""))
        if in_entry_window and aggregated.verdict == ActionVerdict.OPEN:
            open_signals.append(
                (symbol, aggregated.hunt_score or 0.0, trigger_code, snapshot)
            )
        if in_entry_window and aggregated.verdict == ActionVerdict.ADD:
            add_signals.append(
                (symbol, aggregated.hunt_score or 0.0, trigger_code, snapshot)
            )
        if (
            in_exit_window
            and symbol in local_positions
            and (
                aggregated.verdict == ActionVerdict.EXIT
                or (
                    aggregated.verdict == ActionVerdict.BLOCK_NEW_ENTRY
                    and aggregated.avoid_hits
                )
            )
        ):
            exit_signals.append((symbol, snapshot))
        if (
            in_exit_window
            and symbol in local_positions
            and aggregated.verdict == ActionVerdict.REDUCE
        ):
            reduce_signals.append((symbol, snapshot))

    service.db.commit()

    exit_count = 0
    if in_exit_window and _is_now_in_market_session(datetime.now(_CST)):
        for symbol, snapshot in exit_signals:
            pos = local_positions.get(symbol)
            if pos is None or pos.quantity <= 0:
                continue
            priced_snapshot = (
                gateway.get_snapshot(symbol, include_bridge=True) or snapshot
            )
            sellable_qty = _estimate_sellable_quantity(
                service, session.id, symbol, pos.quantity, trade_date
            )
            if sellable_qty <= 0:
                continue
            price = priced_snapshot.best_bid_price or priced_snapshot.last_price
            if price is None or price <= 0:
                continue
            prev_close = priced_snapshot.prev_close or service._get_prev_close(
                symbol, trade_date
            )
            trade = service._place_sell_order(
                session=session,
                symbol=symbol,
                quantity=sellable_qty,
                trade_date=trade_date,
                trigger_code="intraday_exit_signal",
                prev_close=prev_close,
                price=price,
                slot_label=slot_label,
            )
            if trade is not None and service._counts_as_effective_order(trade):
                exit_count += 1
                service._link_decision_snapshot_to_trade(session.id, trade, trade_date)

        reduce_fraction = float((group.action_policy or {}).get("reduce_fraction", 0.5))
        for symbol, snapshot in reduce_signals:
            pos = local_positions.get(symbol)
            if pos is None or pos.quantity <= 0:
                continue
            reduce_qty = (
                int(pos.quantity * reduce_fraction / service._lot_size())
                * service._lot_size()
            )
            if reduce_qty <= 0:
                continue
            priced_snapshot = (
                gateway.get_snapshot(symbol, include_bridge=True) or snapshot
            )
            sellable_qty = _estimate_sellable_quantity(
                service, session.id, symbol, pos.quantity, trade_date
            )
            sellable_qty = min(sellable_qty, reduce_qty)
            if sellable_qty <= 0:
                continue
            price = priced_snapshot.best_bid_price or priced_snapshot.last_price
            if price is None or price <= 0:
                continue
            prev_close = priced_snapshot.prev_close or service._get_prev_close(
                symbol, trade_date
            )
            trade = service._place_sell_order(
                session=session,
                symbol=symbol,
                quantity=sellable_qty,
                trade_date=trade_date,
                trigger_code="intraday_reduce_signal",
                prev_close=prev_close,
                price=price,
                slot_label=slot_label,
            )
            if trade is not None and service._counts_as_effective_order(trade):
                exit_count += 1
                service._link_decision_snapshot_to_trade(session.id, trade, trade_date)

    open_count = 0
    bridge_snap = service.bridge.get_account_snapshot()
    available_cash = session.current_cash
    if bridge_snap is not None:
        available_cash = float(bridge_snap.get("available_cash", available_cash))
    active_positions = sum(1 for p in local_positions.values() if p.quantity > 0)

    if in_entry_window and _is_now_in_market_session(datetime.now(_CST)):
        add_signals.sort(key=lambda item: item[1], reverse=True)
        open_signals.sort(key=lambda item: item[1], reverse=True)
        for symbol, _score, trigger_code, snapshot in add_signals:
            if symbol not in local_positions or local_positions[symbol].quantity <= 0:
                continue
            priced_snapshot = (
                gateway.get_snapshot(symbol, include_bridge=True) or snapshot
            )
            price = priced_snapshot.best_ask_price or priced_snapshot.last_price
            if price is None or price <= 0:
                continue
            prev_close = priced_snapshot.prev_close or service._get_prev_close(
                symbol, trade_date
            )
            max_invest = group.max_position_pct * (
                available_cash
                + sum(
                    (p.market_value or p.quantity * (p.avg_cost or 0))
                    for p in local_positions.values()
                    if p.quantity > 0
                )
            )
            current_position_value = local_positions[symbol].quantity * price
            remaining_invest = max(0.0, max_invest - current_position_value)
            max_by_pct = (
                int(remaining_invest / price / service._lot_size())
                * service._lot_size()
            )
            max_by_cash = (
                int(available_cash / price / service._lot_size()) * service._lot_size()
            )
            qty = min(max_by_pct, max_by_cash)
            if qty <= 0:
                continue
            trade = service._place_buy_order(
                session=session,
                symbol=symbol,
                quantity=qty,
                price=price,
                trade_date=trade_date,
                trigger_code=trigger_code,
                prev_close=prev_close,
                slot_label=slot_label,
            )
            if trade is not None and service._counts_as_effective_order(trade):
                open_count += 1
                available_cash -= qty * price
                service._link_decision_snapshot_to_trade(session.id, trade, trade_date)

        for symbol, _score, trigger_code, snapshot in open_signals:
            if symbol in local_positions and local_positions[symbol].quantity > 0:
                continue
            if active_positions >= group.max_positions:
                break
            priced_snapshot = (
                gateway.get_snapshot(symbol, include_bridge=True) or snapshot
            )
            price = priced_snapshot.best_ask_price or priced_snapshot.last_price
            if price is None or price <= 0:
                continue
            prev_close = priced_snapshot.prev_close or service._get_prev_close(
                symbol, trade_date
            )
            max_invest = group.max_position_pct * (
                available_cash
                + sum(
                    (p.market_value or p.quantity * (p.avg_cost or 0))
                    for p in local_positions.values()
                    if p.quantity > 0
                )
            )
            max_by_pct = (
                int(max_invest / price / service._lot_size()) * service._lot_size()
            )
            max_by_cash = (
                int(available_cash / price / service._lot_size()) * service._lot_size()
            )
            qty = min(max_by_pct, max_by_cash)
            if qty <= 0:
                continue
            trade = service._place_buy_order(
                session=session,
                symbol=symbol,
                quantity=qty,
                price=price,
                trade_date=trade_date,
                trigger_code=trigger_code,
                prev_close=prev_close,
                slot_label=slot_label,
            )
            if trade is not None and service._counts_as_effective_order(trade):
                open_count += 1
                available_cash -= qty * price
                active_positions += 1
                service._link_decision_snapshot_to_trade(session.id, trade, trade_date)

    synced_positions = service.sync_positions(session_id)
    service.reconcile_orders(session_id)
    input_manifest = dict(session.input_manifest or {})
    input_manifest["last_intraday_tick_at"] = service._utc_now().isoformat()
    session.input_manifest = input_manifest
    service.db.commit()

    try:
        return {
            "trade_date": trade_date,
            "tick_time": now_cst.isoformat(),
            "evaluated_count": evaluated_count,
            "trades_count": exit_count + open_count,
            "open_count": open_count,
            "exit_count": exit_count,
            "entry_window_open": in_entry_window,
            "exit_window_open": in_exit_window,
            "intraday_strategy_codes": sorted(strategies.keys()),
            "positions_synced": len(synced_positions),
        }
    finally:
        gateway.clear_prefetch_cache()


def _load_intraday_strategies(
    service: "PaperTradingService",
    members: list["StrategyGroupMember"],
) -> tuple[dict[str, Any], dict[str, float], dict[str, dict[str, Any]]]:
    allowed_codes = set(_BASE_INTRADAY_STRATEGIES)
    if service._get_realtime_market_provider().pytdx_enabled:
        allowed_codes |= _EXTENDED_INTRADAY_STRATEGIES

    strategies: dict[str, Any] = {}
    weights: dict[str, float] = {}
    params_overrides: dict[str, dict[str, Any]] = {}
    for member in members:
        if member.strategy_code not in allowed_codes:
            continue
        meta = service.registry.get_meta(member.strategy_code)
        instance = service.registry.get_instance(member.strategy_code)
        if meta is None or instance is None or meta.status != StrategyStatus.ENABLED:
            continue
        strategies[member.strategy_code] = instance
        weights[member.strategy_code] = member.weight
        params_overrides[member.strategy_code] = member.params_override or {}
    return strategies, weights, params_overrides


def _build_intraday_daily_bars(
    service: "PaperTradingService",
    symbol: str,
    start_date: str,
    trade_date: str,
    snapshot: Any,
) -> pd.DataFrame | None:
    # 盘中阶段当天日线尚未收盘，仅请求至前一天；今天的 bar 由快照数据构造并追加
    from datetime import date as _date

    yesterday = (_date.fromisoformat(trade_date) - timedelta(days=1)).isoformat()
    daily_result = service.provider.get_daily_bars(symbol, start_date, yesterday)
    if not daily_result.available or daily_result.data is None:
        return None
    df = daily_result.data.copy()
    if df.empty:
        return None
    if "date" not in df.columns:
        return None
    df["date"] = df["date"].astype(str).str[:10]
    hfq_prev_close = df.iloc[-1]["close"] if "close" in df.columns else None
    raw_prev_close = snapshot.prev_close
    adj_factor = 1.0
    if (
        hfq_prev_close is not None
        and raw_prev_close is not None
        and hfq_prev_close > 0
        and raw_prev_close > 0
    ):
        adj_factor = hfq_prev_close / raw_prev_close
    quote_row = {
        "date": trade_date,
        "open": snapshot.open_price * adj_factor if snapshot.open_price else None,
        "high": (snapshot.high_price or snapshot.last_price) * adj_factor
        if (snapshot.high_price or snapshot.last_price)
        else None,
        "low": (snapshot.low_price or snapshot.last_price) * adj_factor
        if (snapshot.low_price or snapshot.last_price)
        else None,
        "close": snapshot.last_price * adj_factor if snapshot.last_price else None,
        "volume": snapshot.volume,
        "amount": snapshot.amount,
        "turnover_rate": snapshot.turnover_rate if snapshot.turnover_rate is not None else (
            float(df.iloc[-1]["turnover_rate"])
            if not df.empty and "turnover_rate" in df.columns and pd.notna(df.iloc[-1].get("turnover_rate"))
            else None
        ),
    }
    if df["date"].iloc[-1] == trade_date:
        for key, value in quote_row.items():
            if value is None or key not in df.columns:
                continue
            df.at[df.index[-1], key] = value
    elif quote_row["close"] is not None:
        if snapshot.prev_close is not None and snapshot.last_price is not None:
            quote_row.setdefault(
                "pct_change",
                (snapshot.last_price - snapshot.prev_close) / snapshot.prev_close,
            )
        df = pd.concat([df, pd.DataFrame([quote_row])], ignore_index=True)
    return df


def _patch_minute_bars(minute_bars: Any, snapshot: Any) -> Any:
    if minute_bars is None:
        return None
    try:
        df = minute_bars.copy()
    except Exception:
        return minute_bars
    if df.empty or snapshot.last_price is None:
        return df
    if "close" in df.columns:
        df.at[df.index[-1], "close"] = snapshot.last_price
    if snapshot.high_price is not None and "high" in df.columns:
        last_high = df.at[df.index[-1], "high"]
        if pd.isna(last_high) or float(last_high) < snapshot.high_price:
            df.at[df.index[-1], "high"] = snapshot.high_price
    if snapshot.low_price is not None and "low" in df.columns:
        last_low = df.at[df.index[-1], "low"]
        if pd.isna(last_low) or float(last_low) > snapshot.low_price:
            df.at[df.index[-1], "low"] = snapshot.low_price
    return df


def _upsert_intraday_decision_snapshot(
    *,
    service: "PaperTradingService",
    session_id: int,
    symbol: str,
    decision_time: datetime,
    hunt_results: list[Any],
    aggregated: Any,
) -> None:
    snap = (
        service.db.query(DecisionSnapshot)
        .filter(
            DecisionSnapshot.context_type == "paper_trading",
            DecisionSnapshot.context_id == session_id,
            DecisionSnapshot.symbol == symbol,
            DecisionSnapshot.decision_time == decision_time,
        )
        .first()
    )
    if snap is None:
        snap = DecisionSnapshot(
            context_type="paper_trading",
            context_id=session_id,
            symbol=symbol,
            decision_time=decision_time,
        )
        service.db.add(snap)
    snap.hunt_signals = [
        {
            "strategy_code": r.strategy_code,
            "status": r.status.value,
            "score": r.score,
            "reason": r.reason,
            "detail": r.detail or {},
        }
        for r in hunt_results
    ]
    snap.avoid_hits = [
        {
            "strategy_code": r.strategy_code,
            "status": r.status.value,
            "score": r.score,
            "reason": r.reason,
            "detail": r.detail or {},
        }
        for r in aggregated.avoid_hits
    ]
    snap.final_action = aggregated.verdict.value
    snap.final_score = aggregated.hunt_score
    snap.reason_summary = aggregated.reason_summary
    snap.extra = aggregated.detail


def _resolve_window(
    raw: str | None, fallback_start: str, fallback_end: str
) -> tuple[time_type, time_type]:
    text = raw or f"{fallback_start}-{fallback_end}"
    parts = [p.strip() for p in text.split("-", 1)]
    if len(parts) != 2:
        return _parse_hhmm(fallback_start), _parse_hhmm(fallback_end)
    try:
        return _parse_hhmm(parts[0]), _parse_hhmm(parts[1])
    except Exception:
        return _parse_hhmm(fallback_start), _parse_hhmm(fallback_end)


def _parse_hhmm(text: str) -> time_type:
    hour_str, minute_str = text.strip().split(":", 1)
    return time_type(hour=int(hour_str), minute=int(minute_str))


def _is_now_in_custom_window(
    now_cst: datetime, start: time_type, end: time_type
) -> bool:
    current = now_cst.timetz().replace(tzinfo=None)
    return start <= current <= end


def _is_now_in_market_session(now_cst: datetime) -> bool:
    current = now_cst.timetz().replace(tzinfo=None)
    in_morning = time_type(9, 30) <= current <= time_type(11, 30)
    in_afternoon = time_type(13, 0) <= current <= time_type(15, 0)
    return in_morning or in_afternoon


def _apply_loss_budget(
    service: "PaperTradingService", session: "PaperTradingSession", session_id: int
) -> None:
    if session.max_loss_budget <= 0 or session.baseline_equity <= 0:
        return
    bridge_equity_snap = service.bridge.get_account_snapshot()
    if bridge_equity_snap is None:
        return
    current_equity = float(
        bridge_equity_snap.get("total_equity", session.baseline_equity)
    )
    loss = session.baseline_equity - current_equity
    if loss < session.max_loss_budget:
        return
    session.status = "paused"
    manifest = dict(session.input_manifest or {})
    manifest["auto_paused_reason"] = (
        f"止损触发: 亏损 {loss:.2f} >= 阈值 {session.max_loss_budget:.2f}"
        f"（基准 {session.baseline_equity:.2f}, 当前 {current_equity:.2f}）"
    )
    session.input_manifest = manifest
    service.db.commit()
    service.db.refresh(session)
    raise ValueError(
        f"会话 {session_id} 盘中自动暂停：{manifest['auto_paused_reason']}"
    )


def _estimate_sellable_quantity(
    service: "PaperTradingService",
    session_id: int,
    symbol: str,
    current_qty: int,
    trade_date: str,
) -> int:
    today_trades = (
        service.db.query(PaperTrade)
        .filter(
            PaperTrade.session_id == session_id,
            PaperTrade.symbol == symbol,
            PaperTrade.idempotency_key.like(f"pt_{session_id}_{trade_date}_{symbol}_%"),
        )
        .all()
    )
    bought_today = sum(
        int(t.filled_quantity or t.quantity or 0)
        for t in today_trades
        if t.direction == "buy" and service._counts_as_effective_order(t)
    )
    sold_today = sum(
        int(t.filled_quantity or t.quantity or 0)
        for t in today_trades
        if t.direction == "sell" and service._counts_as_effective_order(t)
    )
    sellable = max(0, int(current_qty) - max(0, bought_today - sold_today))
    return sellable
