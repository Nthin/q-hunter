"""策略运行期共享 helper。"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import date as date_type
from typing import Any, Iterable, Mapping

from app.domain.factors.base import FactorCache, FactorContext
from app.domain.strategies.base import StrategyCategory, StrategyContext, StrategyResult
from app.domain.strategies.registry import StrategyRegistry
from app.domain.strategies.signal_aggregator import AggregatedSignal, aggregate_signals

DEFAULT_COARSE_CANDIDATE_LIMIT = 300
_DEFAULT_ALLOWED_BOARDS = {"sh_main", "sz_main"}
_SELECTION_FILTER_BOARD_KEYS = {
    "sh_main",
    "sz_main",
    "chinext",
    "star",
    "bse",
}


@dataclass(frozen=True)
class StrategyDataRequirements:
    need_minute_bars: bool = False
    need_sector_data: bool = False


@dataclass
class StrategyEvaluationOutcome:
    factor_cache: FactorCache
    hunt_results: list[StrategyResult]
    avoid_results: list[StrategyResult]
    aggregated: AggregatedSignal


def stable_candidate_order_key(symbol: str) -> tuple[str, str]:
    digest = hashlib.sha256(symbol.encode("utf-8")).hexdigest()
    return digest, symbol


def classify_board(code: str) -> str | None:
    if code.startswith("688"):
        return "star"
    if code.startswith("300") or code.startswith("301"):
        return "chinext"
    if code.startswith("8") or code.startswith("4") or code.startswith("92"):
        return "bse"
    if code.startswith("60"):
        return "sh_main"
    if code.startswith("00") or code.startswith("001") or code.startswith("002"):
        return "sz_main"
    return None


def extract_stock_entries(stock_df: Any) -> list[tuple[str, str]]:
    code_col = None
    name_col = None
    for col in stock_df.columns:
        col_lower = str(col).lower()
        if col_lower in ("code", "股票代码", "代码"):
            code_col = col
        if col_lower in ("name", "股票名称", "名称"):
            name_col = col

    if code_col is None and len(stock_df.columns) >= 1:
        code_col = stock_df.columns[0]
    if name_col is None and len(stock_df.columns) >= 2:
        name_col = stock_df.columns[1]

    entries: list[tuple[str, str]] = []
    for _, row in stock_df.iterrows():
        raw_code = str(row[code_col]).strip() if code_col else ""
        if not raw_code:
            continue
        code = raw_code.zfill(6)
        name = str(row[name_col]).strip() if name_col else ""
        if not code or len(code) != 6 or not code.isdigit():
            continue
        entries.append((code, name))
    return entries


def filter_coarse_candidates(
    stock_df: Any,
    selection_filters: Mapping[str, Any] | None = None,
    *,
    default_limit: int = DEFAULT_COARSE_CANDIDATE_LIMIT,
) -> list[str]:
    filters = dict(selection_filters or {})
    selected_boards = {
        str(board).strip().lower()
        for board in (filters.get("boards") or [])
        if str(board).strip().lower() in _SELECTION_FILTER_BOARD_KEYS
    }
    allowed_boards = selected_boards or _DEFAULT_ALLOWED_BOARDS

    exclude_st_raw = filters.get("exclude_st")
    exclude_st = True if exclude_st_raw is None else bool(exclude_st_raw)

    limit = default_limit
    raw_limit = filters.get("candidate_limit", filters.get("limit"))
    if raw_limit is not None:
        try:
            parsed_limit = int(raw_limit)
        except (TypeError, ValueError):
            parsed_limit = default_limit
        if parsed_limit > 0:
            limit = parsed_limit

    candidates: list[str] = []
    for code, name in extract_stock_entries(stock_df):
        board = classify_board(code)
        if board is None or board not in allowed_boards:
            continue
        if exclude_st and "ST" in name.upper():
            continue
        candidates.append(code)

    return sorted(set(candidates), key=stable_candidate_order_key)[:limit]


def resolve_strategy_data_requirements(
    registry: StrategyRegistry,
    strategy_codes: Iterable[str],
) -> StrategyDataRequirements:
    dependencies: set[str] = set()
    for code in strategy_codes:
        meta = registry.get_meta(code)
        if meta is None:
            continue
        dependencies.update(meta.data_dependencies)

    return StrategyDataRequirements(
        need_minute_bars="minute_bars" in dependencies,
        need_sector_data="sector_data" in dependencies,
    )


def evaluate_symbol_strategies(
    *,
    symbol: str,
    trade_date: str,
    daily_bars: Any,
    minute_bars: Any,
    northbound: Any,
    dragon_tiger: Any,
    events: list[Any],
    event_scores: dict[str, Any],
    sector_data: dict[str, Any] | None,
    extra_context: dict[str, Any] | None,
    strategies: Mapping[str, Any],
    registry: StrategyRegistry,
    params_overrides: Mapping[str, Mapping[str, Any]],
    weights: Mapping[str, float],
    signal_threshold: float,
    avoid_policy: str,
    weight_mode: str,
    action_policy: Mapping[str, Any] | None,
    has_position: bool,
    logger: logging.Logger,
) -> StrategyEvaluationOutcome:
    factor_ctx = FactorContext(
        symbol=symbol,
        trade_date=trade_date,
        daily_bars=daily_bars,
        minute_bars=minute_bars,
        northbound=northbound,
        dragon_tiger=dragon_tiger,
        events=events,
        event_scores=event_scores,
        sector_data=sector_data,
        extra=dict(extra_context or {}),
    )
    factor_cache = FactorCache()
    hunt_results: list[StrategyResult] = []
    avoid_results: list[StrategyResult] = []

    for code, strategy_instance in strategies.items():
        meta = registry.get_meta(code)
        if meta is None:
            continue

        effective_params = {
            **meta.default_params,
            **(params_overrides.get(code, {}) or {}),
        }
        ctx = StrategyContext(
            factor_ctx=factor_ctx,
            factor_cache=factor_cache,
            params=effective_params,
        )
        try:
            result = strategy_instance.evaluate(ctx, symbol)
        except Exception:
            logger.warning(
                "策略评估异常 | strategy=%s | symbol=%s | trade_date=%s",
                code,
                symbol,
                trade_date,
                exc_info=True,
            )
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
        weights=dict(weights),
        threshold=signal_threshold,
        avoid_policy=avoid_policy,
        weight_mode=weight_mode,
        action_policy=dict(action_policy or {}),
        has_position=has_position,
    )
    return StrategyEvaluationOutcome(
        factor_cache=factor_cache,
        hunt_results=hunt_results,
        avoid_results=avoid_results,
        aggregated=aggregated,
    )


def build_group_snapshot(
    group: Any,
    members: list[Any],
    registry: StrategyRegistry,
) -> tuple[dict[str, Any], dict[str, str]]:
    """构建策略组快照与策略指纹（共享逻辑）。"""
    group_snapshot = {
        "id": group.id,
        "name": group.name,
        "universe_scope": group.universe_scope,
        "selection_filters": group.selection_filters,
        "signal_threshold": group.signal_threshold,
        "weight_mode": getattr(group, "weight_mode", "triggered_relative"),
        "risk_budget": group.risk_budget,
        "max_positions": group.max_positions,
        "max_position_pct": group.max_position_pct,
        "cooldown_days": group.cooldown_days,
        "avoid_policy": group.avoid_policy,
        "rebalance_schedule": group.rebalance_schedule,
        "execution_constraints": group.execution_constraints,
        "action_policy": group.action_policy or {},
        "members": [
            {
                "strategy_code": member.strategy_code,
                "weight": member.weight,
                "params_override": getattr(member, "params_override", {}) or {},
                "role": member.role,
                "notes": member.notes,
                "display_order": member.display_order,
                "enabled": member.enabled,
            }
            for member in members
        ],
    }

    strategy_fingerprints: dict[str, str] = {}
    for member in members:
        meta = registry.get_meta(member.strategy_code)
        if meta is None:
            continue
        raw = json.dumps(
            {
                "code": meta.code,
                "name": meta.name,
                "status": meta.status,
                "default_params": meta.default_params,
                "params_override": getattr(member, "params_override", {}) or {},
                "factor_dependencies": meta.factor_dependencies,
            },
            sort_keys=True,
        )
        strategy_fingerprints[member.strategy_code] = hashlib.md5(
            raw.encode()
        ).hexdigest()

    return group_snapshot, strategy_fingerprints


def compute_sector_stats(
    trade_date: str,
    date_index: dict[str, Any],
    industry_map: dict[str, Any],
    northbound: dict[str, float],
    dragon_tiger: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """预计算当日各行业板块统计：breadth、leader、returns。"""
    industry_to_symbols = industry_map.get("industry_to_symbols", {})

    dt_lookup: dict[str, float] = {}
    for entry in dragon_tiger:
        sym = entry.get("symbol", entry.get("code", ""))
        dt_lookup[sym] = dt_lookup.get(sym, 0.0) + float(
            entry.get("net_buy", entry.get("net_buy_amount", 0))
        )

    stats: dict[str, dict[str, Any]] = {}
    for industry, symbols in industry_to_symbols.items():
        if len(symbols) < 3:
            continue

        rets: list[tuple[str, float]] = []
        for sym in symbols:
            info = date_index.get(sym)
            if info is None:
                continue
            date_keys = info["date_keys"]
            close_arr = info["close"]
            if len(close_arr) < 2:
                continue
            end_idx = int(date_keys.searchsorted(trade_date, side="right"))
            if end_idx < 2:
                continue
            try:
                close_today = float(close_arr[end_idx - 1])
                close_prev = float(close_arr[end_idx - 2])
                if close_prev > 0:
                    rets.append((sym, (close_today - close_prev) / close_prev))
            except (IndexError, ValueError, TypeError):
                continue

        if not rets:
            continue

        rising = sum(1 for _, ret in rets if ret > 0.005)
        breadth = rising / len(rets)
        rets_sorted = sorted(rets, key=lambda item: item[1], reverse=True)

        leader = None
        best_score = -1.0
        for sym, ret in rets_sorted[:10]:
            score = max(0.0, ret) * 5.0
            if sym in dt_lookup and dt_lookup[sym] > 0:
                score += min(1.0, dt_lookup[sym] / 50000000) * 3.0
            if sym in northbound and northbound[sym] > 0:
                score += 0.5
            if score > best_score:
                best_score = score
                leader = {
                    "symbol": sym,
                    "ret": ret,
                    "strength": min(1.0, score / 5.0),
                    "has_dragon_tiger": sym in dt_lookup,
                    "has_northbound": sym in northbound and northbound[sym] > 0,
                }

        stats[industry] = {
            "breadth": breadth,
            "leader": leader,
            "size": len(rets),
            "returns_sorted": rets_sorted,
        }

    return stats


def compute_reserved_cash(
    risk_budget: Mapping[str, Any] | None,
    portfolio_value: float,
) -> float:
    raw_pct = (risk_budget or {}).get("reserve_cash_pct")
    if raw_pct is None:
        return 0.0
    try:
        reserve_pct = float(raw_pct)
    except (TypeError, ValueError):
        return 0.0
    reserve_pct = min(max(reserve_pct, 0.0), 1.0)
    return max(0.0, portfolio_value * reserve_pct)


def is_symbol_in_cooldown(
    trade_date: str,
    last_trade_date: str | None,
    cooldown_days: int,
) -> bool:
    if cooldown_days <= 0 or not last_trade_date:
        return False
    try:
        current_date = date_type.fromisoformat(trade_date)
        previous_date = date_type.fromisoformat(last_trade_date)
    except ValueError:
        return False
    delta_days = (current_date - previous_date).days
    return 0 <= delta_days <= cooldown_days
