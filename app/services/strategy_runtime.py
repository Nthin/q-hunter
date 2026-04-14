"""策略运行期共享 helper。"""

from __future__ import annotations

import hashlib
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
        code = str(row[code_col]).strip().zfill(6) if code_col else ""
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
    raw_limit = filters.get("limit")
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
