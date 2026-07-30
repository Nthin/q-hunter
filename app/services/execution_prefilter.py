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

# ---------------------------------------------------------------------------
# Phase B-9：execution_prefilter 规则脱离 group_id 硬编码
# ---------------------------------------------------------------------------
# 规则源：策略组 `selection_filters.execution_prefilter`（dict），通过
# `resolve_execution_prefilter_rules` 解析 + 校验后落到 `build_phase_a_execution_candidates`。
# 历史 group_id → 阈值表现已下线；老调用方传 `selection_filters=None`
# 时退化为默认规则（保持与之前 group_id=2 的口径一致）。
#
# 当前默认值（旧 group_id=2 的口径）：
DEFAULT_EXECUTION_PREFILTER_RULES: dict[str, float | int] = {
    "min_avg_turnover_rate_10d": 0.015,
    "min_turnover_pass_days_10d": 0,
}

# selection_filters 中承载 execution_prefilter 规则的子键
EXECUTION_PREFILTER_RULES_KEY = "execution_prefilter"


def resolve_execution_prefilter_rules(
    selection_filters: dict[str, Any] | None,
) -> dict[str, float | int]:
    """从 selection_filters 中解析出 execution_prefilter 规则。

    支持两种写法：
    - `selection_filters["execution_prefilter"] = {...}`（推荐）
    - `selection_filters` 顶层直接放阈值键（兼容紧凑写法）

    解析过程：
    - 不识别的键直接忽略；
    - 类型不匹配（不能 cast 为 float / int）回退默认值；
    - 越界值（负数 / 超过 100% 的 turnover_rate / 超过 10 的 pass_days）回退默认值；
    - 始终返回完整 dict，便于直接喂入 SQL bind。
    """
    rules = dict(DEFAULT_EXECUTION_PREFILTER_RULES)
    if not selection_filters:
        return rules

    # 优先取子键 `execution_prefilter`，子键不存在或非 dict 时尝试顶层兼容
    raw = selection_filters.get(EXECUTION_PREFILTER_RULES_KEY)
    candidates: list[dict[str, Any]] = []
    if isinstance(raw, dict):
        candidates.append(raw)
    candidates.append(selection_filters)  # 顶层兼容

    for source in candidates:
        for key in rules:
            if key not in source:
                continue
            value = source[key]
            try:
                if "rate" in key:
                    parsed: float | int = float(value)
                else:
                    parsed = int(value)
            except (TypeError, ValueError):
                continue
            if parsed < 0:
                continue
            if "rate" in key and parsed > 1.0:
                # 超过 100% 的 turnover_rate 视为不合法配置
                continue
            if "pass_days" in key and parsed > 10:
                continue
            rules[key] = parsed
    return rules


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
    group_id: int | None = None,
    selection_filters: dict[str, Any] | None = None,
    rules: dict[str, float | int] | None = None,
    trade_date: str | None = None,
) -> tuple[list[str], str, list[str]]:
    """Phase A execution prefilter（最近 10 日换手率 / 成交额联合筛选）。

    Phase B-9 起，规则不再走 group_id 硬编码 dict：
    - 优先使用显式传入的 `rules`（已被 `resolve_execution_prefilter_rules` 标准化）；
    - 否则从 `selection_filters` 中解析；
    - 都没有则用 `DEFAULT_EXECUTION_PREFILTER_RULES`（≈ 旧 group_id=2 口径）。

    `group_id` 仅作日志 tagging 用，不参与阈值决策；保留参数为了
    避免老调用方一次性大改且便于诊断。
    """
    symbols = [
        str(symbol).strip() for symbol in base_candidate_symbols if str(symbol).strip()
    ]
    if not symbols:
        return [], PHASE_A_EXECUTION_PREFILTER_STATUS, list(PHASE_A_EXECUTION_NOTES)

    if rules is None:
        rules = resolve_execution_prefilter_rules(selection_filters)
    else:
        # 即使外部直接传 rules，也走一次 normalize 防止漏键
        normalized = dict(DEFAULT_EXECUTION_PREFILTER_RULES)
        normalized.update(
            {k: v for k, v in rules.items() if k in DEFAULT_EXECUTION_PREFILTER_RULES}
        )
        rules = normalized

    min_avg_turnover_rate = float(rules["min_avg_turnover_rate_10d"])
    min_turnover_pass_days = int(rules["min_turnover_pass_days_10d"])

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
            COUNT(*) AS bar_count_10d,
            MAX(trade_date) AS latest_bar_date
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
        # 兼容多种后端的"表缺失"提示：
        # - PostgreSQL: 'relation "daily_bars" does not exist'
        # - SQLite: 'no such table: daily_bars'
        # - MySQL: "table '...' doesn't exist"
        missing_table = "daily_bars" in message and (
            "does not exist" in message
            or "no such table" in message
            or "doesn't exist" in message
        )
        if missing_table:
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

    # ------------------------------------------------------------------
    # 最新交易日覆盖审计：daily_bars 整体滞后或最新日覆盖塔崩时显式告警。
    # 2026-07-24 事故：当日仅 15/3191 只有日线，既有契约审计只看"近10日有
    # 覆盖"完全无感。此处不改变筛选行为，只追加 note + warning 日志供巡检。
    # ------------------------------------------------------------------
    notes = list(PHASE_A_EXECUTION_NOTES)
    latest_dates = [
        str(row.get("latest_bar_date"))[:10]
        for row in metrics_by_symbol.values()
        if row.get("latest_bar_date") is not None
    ]
    if latest_dates:
        overall_latest = max(latest_dates)
        fresh_count = sum(1 for d in latest_dates if d == overall_latest)
        base_total = len(symbols)
        coverage_note: str | None = None
        if trade_date and overall_latest < str(trade_date)[:10]:
            coverage_note = (
                f"daily_bars 最新覆盖告警：目标交易日 {str(trade_date)[:10]} 无数据，"
                f"最新可用日 {overall_latest}（该日覆盖 {fresh_count}/{base_total} 只），"
                "近10日窗口已整体后移，请检查日线预热/落库链路。"
            )
        elif fresh_count < 0.8 * base_total:
            coverage_note = (
                f"daily_bars 最新覆盖告警：最新日 {overall_latest} 仅覆盖 "
                f"{fresh_count}/{base_total} 只候选（<80%），全市场日线覆盖可能正在衰减。"
            )
        if coverage_note:
            notes.append(coverage_note)
            logger.warning("execution_prefilter %s", coverage_note)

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
        notes,
    )
