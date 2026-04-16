from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

PHASE_A_EXECUTION_PREFILTER_STATUS = "phase_a_liquidity_prefilter"
PHASE_A_EXECUTION_NOTES = [
    "当前已执行最近10日平均换手率/成交额预筛。",
    "selection_filters 已支持上市天数过滤；min_market_cap 在字段契约 ready 时按亿元口径执行硬过滤，不 ready 时自动降级。",
    "运行池数量 = 执行候选与当前持仓的去重并集；若持仓已在候选池内，运行池数量不会额外增加。",
]
SELECTION_FILTERS_ONLY_STATUS = "selection_filters_only"
SELECTION_FILTERS_ONLY_NOTES = [
    "当前环境缺少稳定的日线换手率/成交额落库表，已自动回退为仅执行主板基础池过滤。",
    "执行候选数当前与主板基础池一致，待 daily_bars 数据链路补齐后再恢复 Phase A 流动性预筛。",
]

logger = logging.getLogger("execution_prefilter")

_GROUP_RULES: dict[int, dict[str, float | int]] = {
    2: {
        "min_avg_turnover_rate_10d": 0.015,
        "min_turnover_pass_days_10d": 0,
    },
    4: {
        "min_avg_turnover_rate_10d": 0.018,
        "min_turnover_pass_days_10d": 0,
    },
    5: {
        "min_avg_turnover_rate_10d": 0.018,
        "min_turnover_pass_days_10d": 8,
    },
}


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def build_phase_a_execution_candidates(
    db: Session,
    base_candidate_symbols: list[str],
    *,
    group_id: int,
    trade_date: str | None = None,
) -> tuple[list[str], str, list[str]]:
    symbols = [
        str(symbol).strip() for symbol in base_candidate_symbols if str(symbol).strip()
    ]
    if not symbols:
        return [], PHASE_A_EXECUTION_PREFILTER_STATUS, list(PHASE_A_EXECUTION_NOTES)

    rule = _GROUP_RULES.get(group_id)
    if rule is None:
        return (
            list(dict.fromkeys(symbols)),
            SELECTION_FILTERS_ONLY_STATUS,
            list(SELECTION_FILTERS_ONLY_NOTES),
        )

    min_avg_turnover_rate = float(rule["min_avg_turnover_rate_10d"])
    min_turnover_pass_days = int(rule["min_turnover_pass_days_10d"])

    trade_date_filter_sql = "AND trade_date <= :trade_date" if trade_date else ""
    stmt = text(
        f"""
        WITH ranked AS (
            SELECT
                symbol,
                trade_date,
                turnover_rate,
                amount,
                ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY trade_date DESC) AS rn
            FROM daily_bars
            WHERE symbol IN :symbols
              {trade_date_filter_sql}
        )
        SELECT
            symbol,
            AVG(turnover_rate) AS avg_turnover_rate_10d,
            AVG(amount) AS avg_amount_10d,
            SUM(CASE WHEN turnover_rate >= :min_avg_turnover_rate THEN 1 ELSE 0 END) AS turnover_pass_days_10d,
            SUM(CASE WHEN amount IS NOT NULL AND amount > 0 THEN 1 ELSE 0 END) AS valid_amount_days_10d,
            COUNT(*) AS bar_count_10d
        FROM ranked
        WHERE rn <= 10
        GROUP BY symbol
        """
    ).bindparams(bindparam("symbols", expanding=True))

    try:
        rows = db.execute(
            stmt,
            {
                "symbols": symbols,
                "min_avg_turnover_rate": min_avg_turnover_rate,
                "trade_date": trade_date,
            },
        ).mappings()
    except SQLAlchemyError as exc:
        message = str(exc).lower()
        if "daily_bars" in message and "does not exist" in message:
            db.rollback()
            logger.warning(
                "daily_bars 不可用，execution_prefilter 回退为 selection_filters_only"
            )
            return (
                list(dict.fromkeys(symbols)),
                SELECTION_FILTERS_ONLY_STATUS,
                list(SELECTION_FILTERS_ONLY_NOTES),
            )
        raise
    metrics_by_symbol = {str(row.get("symbol") or "").strip(): row for row in rows}
    if not metrics_by_symbol:
        logger.warning(
            "daily_bars 为空或无可用覆盖，execution_prefilter 回退为 selection_filters_only"
        )
        return (
            list(dict.fromkeys(symbols)),
            SELECTION_FILTERS_ONLY_STATUS,
            list(SELECTION_FILTERS_ONLY_NOTES),
        )

    execution_candidates: list[str] = []
    for symbol in symbols:
        row = metrics_by_symbol.get(symbol)
        if not row:
            continue

        avg_turnover_rate = _to_float(row.get("avg_turnover_rate_10d"))
        if avg_turnover_rate is None or avg_turnover_rate < min_avg_turnover_rate:
            continue

        turnover_pass_days = _to_int(row.get("turnover_pass_days_10d"))
        if min_turnover_pass_days > 0 and turnover_pass_days < min_turnover_pass_days:
            continue

        avg_amount_10d = _to_float(row.get("avg_amount_10d"))
        valid_amount_days = _to_int(row.get("valid_amount_days_10d"))
        if avg_amount_10d is None or avg_amount_10d <= 0 or valid_amount_days <= 0:
            continue

        execution_candidates.append(symbol)

    return (
        list(dict.fromkeys(execution_candidates)),
        PHASE_A_EXECUTION_PREFILTER_STATUS,
        list(PHASE_A_EXECUTION_NOTES),
    )
