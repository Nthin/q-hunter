"""策略运行期共享 helper。"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import date as date_type, datetime
from datetime import timedelta
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.domain.factors.base import FactorCache, FactorContext
from app.domain.strategies.base import StrategyCategory, StrategyContext, StrategyResult
from app.domain.strategies.registry import StrategyRegistry
from app.domain.strategies.signal_aggregator import AggregatedSignal, aggregate_signals
from app.services.field_data_contracts import build_field_contract_runtime_dict

logger = logging.getLogger("strategy_runtime")

# 粗筛默认上限。历史默认值 300 已被主链放宽到 10000
# （`paper_trading_candidates._get_coarse_candidates` 调用时显式传入
# `_PAPER_TRADING_FULL_UNIVERSE_LIMIT`），这里保留为函数签名的 fallback，
# 仅在未显式传 `default_limit` 的非主链调用（测试 / 外部工具）中生效。
# 主板 ~3000 只标的的实际粗筛**不会触发截断**。
DEFAULT_COARSE_CANDIDATE_LIMIT = 10000
# 回测与模拟盘当前统一收口到沪深主板；显式传入的非主板 board/stock 也会被过滤。
MAIN_BOARD_ALLOWLIST: set[str] = {"sh_main", "sz_main"}
SELECTION_FILTERS_READY_STATUS = "selection_filters_ready"
SELECTION_FILTERS_DEGRADED_STATUS = "selection_filters_contract_degraded"
_NEW_LISTING_CUTOFF_FILTER_KEY = "__new_listing_cutoff_trade_date"
# 市值覆盖面文案的首词，用于在同一调用内重算 summary 后重建该组文案。
_MARKET_CAP_NOTE_PREFIXES = (
    "min_market_cap 已恢复为真实硬过滤",
    "当前市值派生覆盖",
    "min_market_cap 当前仅对已派生出市值的标的生效",
    "min_market_cap 严格模式：未派生出市值的标的",
)
_MARKET_CAP_BY_SYMBOL_FILTER_KEY = "__derived_market_cap_by_symbol"
_FLOAT_MARKET_CAP_BY_SYMBOL_FILTER_KEY = "__derived_float_market_cap_by_symbol"
_MARKET_CAP_ASOF_FILTER_KEY = "__derived_market_cap_asof_trade_date"
_MARKET_CAP_UNIT_FACTOR = 100000000.0
# Phase B-18（差距报告 3.11 止血）：min_market_cap 硬过滤严格性开关。
# True  → 派生链路 ready 时，缺少 close/total_shares 的标的直接剔除（不再放宽筛选口径）
# False → 维持历史 best-effort 行为：仅跳过该标的市值比较
MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY = "min_market_cap_hard_filter_strict"


@dataclass(frozen=True)
class StrategyDataRequirements:
    need_minute_bars: bool = False
    need_sector_data: bool = False
    need_tick_data: bool = False


@dataclass
class StrategyEvaluationOutcome:
    factor_cache: FactorCache
    hunt_results: list[StrategyResult]
    avoid_results: list[StrategyResult]
    aggregated: AggregatedSignal


@dataclass(frozen=True)
class SelectionFilterResolution:
    effective_filters: dict[str, Any]
    status: str
    notes: list[str]
    field_contracts: list[dict[str, Any]]
    market_cap_coverage_summary: dict[str, Any]


def _build_market_cap_coverage_scope_symbols(
    stock_df: Any,
    selection_filters: Mapping[str, Any] | None,
) -> list[str]:
    filters = dict(selection_filters or {})
    selected_boards = {
        str(board).strip().lower()
        for board in (filters.get("boards") or [])
        if str(board).strip().lower() in MAIN_BOARD_ALLOWLIST
    }
    allowed_boards = selected_boards or MAIN_BOARD_ALLOWLIST
    exclude_st_raw = filters.get("exclude_st")
    exclude_st = True if exclude_st_raw is None else bool(exclude_st_raw)
    exclude_new_listing_days = _extract_new_listing_days_threshold(filters)
    cutoff_trade_date = str(filters.get(_NEW_LISTING_CUTOFF_FILTER_KEY) or "").strip()

    symbols: list[str] = []
    for row in extract_stock_rows(stock_df):
        code = row.get("code") or ""
        if not code:
            continue
        name = row.get("name") or ""
        board = str(row.get("board") or "").strip().lower() or classify_board(code)
        if board is None or board not in allowed_boards:
            continue
        if exclude_st and "ST" in name.upper():
            continue
        if exclude_new_listing_days > 0:
            listed_date_raw = row.get("listed_date")
            if not listed_date_raw or not cutoff_trade_date:
                continue
            try:
                listed_date = date_type.fromisoformat(listed_date_raw)
            except ValueError:
                continue
            if listed_date.isoformat() > cutoff_trade_date:
                continue
        symbols.append(code)
    return sorted(set(symbols))


def build_market_cap_coverage_summary(
    stock_df: Any,
    selection_filters: Mapping[str, Any] | None,
    *,
    market_cap_by_symbol: Mapping[str, float] | None = None,
    asof_trade_date: str | None = None,
    status: str = "not_configured",
) -> dict[str, Any]:
    scope_symbols = _build_market_cap_coverage_scope_symbols(
        stock_df, selection_filters
    )
    candidate_total = len(scope_symbols)
    derived_map = {
        str(symbol).strip(): value
        for symbol, value in dict(market_cap_by_symbol or {}).items()
        if str(symbol).strip()
    }
    derived_count = sum(1 for symbol in scope_symbols if symbol in derived_map)
    missing_count = max(0, candidate_total - derived_count)
    coverage_ratio = (
        round(derived_count / candidate_total, 6) if candidate_total > 0 else None
    )
    return {
        "candidate_total": candidate_total,
        "derived_count": derived_count,
        "missing_count": missing_count,
        "coverage_ratio": coverage_ratio,
        "asof_trade_date": asof_trade_date,
        "status": status,
    }


def stable_candidate_order_key(symbol: str) -> tuple[str, str]:
    digest = hashlib.sha256(symbol.encode("utf-8")).hexdigest()
    return digest, symbol


def rank_coarse_candidates(
    candidates: Iterable[str],
    candidate_scores: Mapping[str, float] | None = None,
) -> list[str]:
    unique_candidates = sorted(set(candidates), key=stable_candidate_order_key)
    if not candidate_scores:
        return unique_candidates

    def _sort_key(symbol: str) -> tuple[int, float, str, str]:
        raw_score = candidate_scores.get(symbol)
        digest, normalized = stable_candidate_order_key(symbol)
        if raw_score is None:
            return (1, 0.0, digest, normalized)
        try:
            parsed = float(raw_score)
        except (TypeError, ValueError):
            return (1, 0.0, digest, normalized)
        return (0, -parsed, digest, normalized)

    return sorted(unique_candidates, key=_sort_key)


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


def _find_stock_df_column(stock_df: Any, aliases: set[str]) -> Any | None:
    for col in stock_df.columns:
        if str(col).strip().lower() in aliases:
            return col
    return None


def _normalize_optional_date(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date_type):
        return value.isoformat()
    text_value = str(value).strip()
    if not text_value or text_value.lower() in {"none", "nan", "nat"}:
        return None
    text_value = text_value.replace("/", "-")
    if len(text_value) >= 10:
        candidate = text_value[:10]
        try:
            return date_type.fromisoformat(candidate).isoformat()
        except ValueError:
            pass
    digits = "".join(ch for ch in text_value if ch.isdigit())
    if len(digits) == 8:
        try:
            return date_type(
                int(digits[:4]), int(digits[4:6]), int(digits[6:8])
            ).isoformat()
        except ValueError:
            return None
    return None


def _resolve_reference_date(trade_date: str | None) -> date_type:
    if trade_date:
        return date_type.fromisoformat(str(trade_date)[:10])
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def _extract_new_listing_days_threshold(filters: Mapping[str, Any]) -> int:
    raw_value = filters.get("exclude_new_listing_days_lt")
    if raw_value in (None, "", False):
        return 0
    try:
        parsed = int(raw_value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def _extract_min_market_cap_threshold(filters: Mapping[str, Any]) -> float:
    raw_value = filters.get("min_market_cap")
    if raw_value in (None, "", False):
        return 0.0
    try:
        parsed = float(raw_value)
    except (TypeError, ValueError):
        return 0.0
    return parsed if parsed > 0 else 0.0


def _extract_min_market_cap_strict_flag(filters: Mapping[str, Any]) -> bool:
    """解析 selection_filters.min_market_cap_hard_filter_strict（默认 False）。

    True → `filter_coarse_candidates` 会把已启用派生但**单标的市值未派生**的样本直接剔除，
            避免 "硬过滤" 语义在覆盖率不足时被动放宽；
    False → 维持既有 best-effort 行为（未派生样本跳过市值比较）。
    支持 bool / int(0|1) / 字符串（"true|1|yes|on" 与 "false|0|no|off"）；其余非法输入 fallback 到 False。
    """
    raw_value = filters.get(MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY)
    if raw_value is None:
        return False
    if isinstance(raw_value, bool):
        return raw_value
    if isinstance(raw_value, (int, float)):
        return bool(raw_value)
    if isinstance(raw_value, str):
        normalized = raw_value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off", ""}:
            return False
    return False


def _to_positive_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed <= 0:
        return None
    return parsed


def _derive_market_caps_by_symbol(
    db: Session,
    symbols: Sequence[str],
    *,
    trade_date: str,
) -> tuple[dict[str, float], dict[str, float], str, str | None]:
    normalized_symbols = [
        str(symbol).strip().zfill(6) for symbol in symbols if str(symbol).strip()
    ]
    normalized_symbols = [
        symbol
        for symbol in sorted(set(normalized_symbols))
        if len(symbol) == 6 and symbol.isdigit()
    ]
    if not normalized_symbols:
        return {}, {}, "degraded", "候选股票列表为空，已跳过 min_market_cap 过滤。"

    stmt = text(
        """
        WITH latest_close AS (
            SELECT
                symbol,
                close,
                ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY trade_date DESC) AS rn
            FROM daily_bars
            WHERE symbol IN :symbols
              AND trade_date <= :trade_date
        )
        SELECT
            s.symbol,
            s.total_shares,
            s.float_shares,
            lc.close
        FROM security_instruments s
        LEFT JOIN latest_close lc
          ON lc.symbol = s.symbol
         AND lc.rn = 1
        WHERE s.symbol IN :symbols
        """
    ).bindparams(bindparam("symbols", expanding=True))

    try:
        rows = db.execute(
            stmt,
            {
                "symbols": normalized_symbols,
                "trade_date": trade_date,
            },
        ).mappings()
    except SQLAlchemyError as exc:
        message = str(exc).lower()
        if "does not exist" in message and (
            "daily_bars" in message or "security_instruments" in message
        ):
            db.rollback()
            return (
                {},
                {},
                "degraded",
                "daily_bars 或 security_instruments 不可用，已降级跳过 min_market_cap 过滤。",
            )
        db.rollback()
        logger.warning(
            "动态市值派生查询失败，已降级跳过 min_market_cap 过滤", exc_info=True
        )
        return (
            {},
            {},
            "degraded",
            f"市值派生查询异常，已降级跳过 min_market_cap 过滤：{exc}",
        )

    market_cap_by_symbol: dict[str, float] = {}
    float_market_cap_by_symbol: dict[str, float] = {}
    for row in rows:
        symbol = str(row.get("symbol") or "").strip()
        if not symbol:
            continue
        close = _to_positive_float(row.get("close"))
        if close is None:
            continue

        total_shares = _to_positive_float(row.get("total_shares"))
        float_shares = _to_positive_float(row.get("float_shares"))
        if total_shares is not None:
            market_cap_by_symbol[symbol] = (
                close * total_shares / _MARKET_CAP_UNIT_FACTOR
            )
        if float_shares is not None:
            float_market_cap_by_symbol[symbol] = (
                close * float_shares / _MARKET_CAP_UNIT_FACTOR
            )

    if not market_cap_by_symbol:
        return (
            {},
            float_market_cap_by_symbol,
            "degraded",
            "daily_bars.close 或 security_instruments.total_shares 缺失，已降级跳过 min_market_cap 过滤。",
        )

    return market_cap_by_symbol, float_market_cap_by_symbol, "ready", None


def build_new_listing_cutoff_trade_date(
    *,
    trade_dates: Sequence[str] | None,
    threshold: int,
    reference_date: str | None = None,
) -> str | None:
    if threshold <= 0 or not trade_dates:
        return None
    ref_date = _resolve_reference_date(reference_date).isoformat()
    normalized = sorted({str(item)[:10] for item in trade_dates if str(item).strip()})
    eligible = [item for item in normalized if item <= ref_date]
    if len(eligible) < threshold:
        return None
    return eligible[-threshold]


def build_trade_calendar_window_start(
    reference_date: str | None, threshold: int
) -> str:
    ref = _resolve_reference_date(reference_date)
    lookback_days = max(threshold * 2 + 30, 120)
    return (ref - timedelta(days=lookback_days)).isoformat()


def extract_stock_rows(stock_df: Any) -> list[dict[str, str | None]]:
    code_col = _find_stock_df_column(
        stock_df, {"code", "股票代码", "代码", "symbol", "证券代码"}
    )
    name_col = _find_stock_df_column(
        stock_df, {"name", "股票名称", "名称", "sec_name", "symbol_name", "证券简称"}
    )
    listed_date_col = _find_stock_df_column(
        stock_df, {"listed_date", "listeddate", "list_date", "上市日期"}
    )
    board_col = _find_stock_df_column(stock_df, {"board", "板块"})
    exchange_col = _find_stock_df_column(stock_df, {"exchange", "交易所"})

    if code_col is None and len(stock_df.columns) >= 1:
        code_col = stock_df.columns[0]
    if name_col is None and len(stock_df.columns) >= 2:
        name_col = stock_df.columns[1]

    rows: list[dict[str, str | None]] = []
    for _, row in stock_df.iterrows():
        raw_code = str(row[code_col]).strip() if code_col else ""
        if not raw_code:
            continue
        code = raw_code.zfill(6)
        if not code or len(code) != 6 or not code.isdigit():
            continue
        name = str(row[name_col]).strip() if name_col else ""
        board = str(row[board_col]).strip().lower() if board_col else ""
        exchange = str(row[exchange_col]).strip() if exchange_col else ""
        listed_date = _normalize_optional_date(
            row[listed_date_col] if listed_date_col else None
        )
        rows.append(
            {
                "code": code,
                "name": name,
                "board": board or classify_board(code),
                "exchange": exchange or None,
                "listed_date": listed_date,
            }
        )
    return rows


def extract_stock_entries(stock_df: Any) -> list[tuple[str, str]]:
    return [
        (row["code"] or "", row["name"] or "") for row in extract_stock_rows(stock_df)
    ]


def resolve_selection_filters_with_contracts(
    stock_df: Any,
    selection_filters: Mapping[str, Any] | None = None,
    *,
    db: Session | None = None,
    trade_dates: Sequence[str] | None = None,
    trade_date: str | None = None,
) -> SelectionFilterResolution:
    filters = dict(selection_filters or {})
    notes: list[str] = []
    status = SELECTION_FILTERS_READY_STATUS
    market_cap_contracts: list[dict[str, Any]] = []
    asof_trade_date = (trade_date or "")[:10] or _resolve_reference_date(
        None
    ).isoformat()
    market_cap_coverage_status = "not_configured"
    # 市值派生 ready 时，覆盖面文案延后到 coverage summary 算完再生成，
    # 确保 notes 与 market_cap_coverage_summary 使用完全相同的计数口径。
    market_cap_coverage_ready = False
    market_cap_strict_flag = False

    def _rebuild_market_cap_coverage_summary() -> dict[str, Any]:
        return build_market_cap_coverage_summary(
            stock_df,
            filters,
            market_cap_by_symbol=filters.get(_MARKET_CAP_BY_SYMBOL_FILTER_KEY) or {},
            asof_trade_date=asof_trade_date,
            status=market_cap_coverage_status,
        )

    def _finalize_market_cap_coverage_notes(summary: Mapping[str, Any]) -> None:
        if not market_cap_coverage_ready:
            return
        # 同一次调用可能多次重算 summary（新股 cutoff 生效前后），先清掉上一轮
        # 生成的市值文案再重建，避免同一调用内出现重复条目。
        for prefix in _MARKET_CAP_NOTE_PREFIXES:
            notes[:] = [n for n in notes if not n.startswith(prefix)]
        # notes 与 market_cap_coverage_summary 同源：分子/分母直接取 summary 的
        # derived_count / candidate_total，避免出现两套覆盖计数（分母不得用
        # 未过滤板块的 stock_df 全量）。
        notes.append(
            "min_market_cap 已恢复为真实硬过滤；"
            "严格模式下单标的缺少 close/股本将被剔除，口径不会被动放宽。"
            if market_cap_strict_flag
            else "min_market_cap 已恢复为真实硬过滤；"
            "当单标的缺少 close/股本时仅该标的跳过市值比较，不抛异常。"
        )
        notes.append(
            f"当前市值派生覆盖 {int(summary.get('derived_count') or 0)}"
            f"/{int(summary.get('candidate_total') or 0)} 只候选标的；"
            "未覆盖标的跳过市值比较。"
        )
        if int(summary.get("missing_count") or 0) > 0:
            notes.append(
                "min_market_cap 严格模式：未派生出市值的标的已在 filter_coarse_candidates 中剔除，"
                "实际筛选口径不会放宽。"
                if market_cap_strict_flag
                else "min_market_cap 当前仅对已派生出市值的标的生效；"
                "未覆盖标的跳过市值比较，可能放宽实际筛选口径。"
            )

    min_turnover_rate = _to_positive_float(filters.get("min_turnover_rate"))
    if min_turnover_rate is not None:
        filters.pop("min_turnover_rate", None)
        status = SELECTION_FILTERS_DEGRADED_STATUS
        notes.append(
            "selection_filters.min_turnover_rate 当前未实现硬过滤，已降级跳过；"
            "换手率筛选目前仅由 execution_prefilter 按其内置阈值独立生效，与此处配置值无关。"
        )

    min_market_cap = _extract_min_market_cap_threshold(filters)
    if min_market_cap > 0:
        market_cap_coverage_status = "degraded"
        market_cap_runtime_status = "degraded"
        market_cap_runtime_note = (
            "当前市值派生链路不可用，已降级跳过 min_market_cap 过滤。"
        )
        float_market_cap_runtime_status = "degraded"
        float_market_cap_runtime_note = "当前流通市值派生链路不可用，仅保留契约提示。"

        symbol_candidates = [
            row.get("code") or "" for row in extract_stock_rows(stock_df)
        ]
        if db is None:
            filters.pop("min_market_cap", None)
            status = SELECTION_FILTERS_DEGRADED_STATUS
            notes.append("当前缺少数据库会话，已按字段契约降级跳过市值过滤。")
            market_cap_runtime_note = "缺少数据库会话，无法查询 daily_bars.close 与 security_instruments.total_shares。"
            float_market_cap_runtime_note = "缺少数据库会话，无法查询 daily_bars.close 与 security_instruments.float_shares。"
        else:
            (
                market_cap_by_symbol,
                float_market_cap_by_symbol,
                derive_status,
                derive_note,
            ) = _derive_market_caps_by_symbol(
                db,
                symbol_candidates,
                trade_date=asof_trade_date,
            )

            if derive_status == "ready":
                filters[_MARKET_CAP_BY_SYMBOL_FILTER_KEY] = market_cap_by_symbol
                filters[_FLOAT_MARKET_CAP_BY_SYMBOL_FILTER_KEY] = (
                    float_market_cap_by_symbol
                )
                filters[_MARKET_CAP_ASOF_FILTER_KEY] = asof_trade_date
                market_cap_runtime_status = "ready"
                market_cap_coverage_status = "ready"
                strict_flag = _extract_min_market_cap_strict_flag(filters)
                if strict_flag:
                    market_cap_runtime_note = (
                        f"已基于 security_instruments.total_shares + daily_bars.close 动态派生市值（截至 {asof_trade_date}），"
                        "按亿元口径执行 min_market_cap 硬过滤；严格模式（min_market_cap_hard_filter_strict=true）下，"
                        "未派生出市值的标的将被直接剔除。"
                    )
                else:
                    market_cap_runtime_note = (
                        f"已基于 security_instruments.total_shares + daily_bars.close 动态派生市值（截至 {asof_trade_date}），"
                        "按亿元口径执行 min_market_cap 硬过滤。"
                    )
                float_market_cap_runtime_status = "ready"
                float_market_cap_runtime_note = (
                    f"已基于 security_instruments.float_shares + daily_bars.close 动态派生流通市值（截至 {asof_trade_date}），"
                    "当前作为运行时可读派生字段。"
                )
                market_cap_coverage_ready = True
                market_cap_strict_flag = strict_flag
            else:
                filters.pop("min_market_cap", None)
                status = SELECTION_FILTERS_DEGRADED_STATUS
                if derive_note:
                    notes.append(derive_note)
                    market_cap_runtime_note = derive_note
                    float_market_cap_runtime_note = derive_note

        market_cap_contract = build_field_contract_runtime_dict(
            "security_instruments.market_cap",
            runtime_status=market_cap_runtime_status,
            runtime_note=market_cap_runtime_note,
        )
        if market_cap_contract:
            market_cap_contracts.append(market_cap_contract)
        float_market_cap_contract = build_field_contract_runtime_dict(
            "security_instruments.float_market_cap",
            runtime_status=float_market_cap_runtime_status,
            runtime_note=float_market_cap_runtime_note,
        )
        if float_market_cap_contract:
            market_cap_contracts.append(float_market_cap_contract)

    market_cap_coverage_summary = _rebuild_market_cap_coverage_summary()
    _finalize_market_cap_coverage_notes(market_cap_coverage_summary)

    listed_date_contract = build_field_contract_runtime_dict(
        "security_instruments.listed_date",
        runtime_status="ready",
        runtime_note="股票列表链路已提供 listed_date，可参与上市天数过滤。",
    )
    field_contracts = [
        *market_cap_contracts,
        *([listed_date_contract] if listed_date_contract else []),
    ]

    exclude_new_listing_days = _extract_new_listing_days_threshold(filters)
    if exclude_new_listing_days <= 0:
        return SelectionFilterResolution(
            filters,
            status,
            notes,
            field_contracts,
            market_cap_coverage_summary,
        )

    has_listed_date = any(
        row.get("listed_date") for row in extract_stock_rows(stock_df)
    )
    if not has_listed_date:
        filters.pop("exclude_new_listing_days_lt", None)
        status = SELECTION_FILTERS_DEGRADED_STATUS
        notes.append("股票列表链路缺少上市日期字段，已按字段契约降级跳过上市天数过滤。")
        listed_date_contract = build_field_contract_runtime_dict(
            "security_instruments.listed_date",
            runtime_status="degraded",
            runtime_note="股票列表链路缺少 listed_date，已跳过上市天数过滤。",
        )
        field_contracts = [
            *market_cap_contracts,
            *([listed_date_contract] if listed_date_contract else []),
        ]
        # 上市天数过滤未生效 → coverage scope 会因缺 cutoff 变化，重算 summary，
        # 并把覆盖文案重建到最新一次计算之后（保持 notes 与 summary 同源）。
        market_cap_coverage_summary = _rebuild_market_cap_coverage_summary()
        _finalize_market_cap_coverage_notes(market_cap_coverage_summary)
        return SelectionFilterResolution(
            filters,
            status,
            notes,
            field_contracts,
            market_cap_coverage_summary,
        )

    cutoff_trade_date = build_new_listing_cutoff_trade_date(
        trade_dates=trade_dates,
        threshold=exclude_new_listing_days,
        reference_date=trade_date,
    )
    if not cutoff_trade_date:
        filters.pop("exclude_new_listing_days_lt", None)
        status = SELECTION_FILTERS_DEGRADED_STATUS
        notes.append("交易日历不可用或覆盖不足，已按字段契约降级跳过上市天数过滤。")
        listed_date_contract = build_field_contract_runtime_dict(
            "security_instruments.listed_date",
            runtime_status="degraded",
            runtime_note="交易日历不可用或覆盖不足，当前无法按交易日口径执行上市天数过滤。",
        )
        field_contracts = [
            *market_cap_contracts,
            *([listed_date_contract] if listed_date_contract else []),
        ]
        # 上市天数过滤未生效 → coverage scope 因缺 cutoff 变化，重算 summary 并把
        # 覆盖文案重建到最新一次计算之后（保持 notes 与 summary 同源）。
        market_cap_coverage_summary = _rebuild_market_cap_coverage_summary()
        _finalize_market_cap_coverage_notes(market_cap_coverage_summary)
        return SelectionFilterResolution(
            filters,
            status,
            notes,
            field_contracts,
            market_cap_coverage_summary,
        )

    filters[_NEW_LISTING_CUTOFF_FILTER_KEY] = cutoff_trade_date

    listed_date_contract = build_field_contract_runtime_dict(
        "security_instruments.listed_date",
        runtime_status="ready",
        runtime_note=f"已按交易日口径执行上市天数过滤，当前 cutoff_trade_date={cutoff_trade_date}。",
    )
    field_contracts = [
        *market_cap_contracts,
        *([listed_date_contract] if listed_date_contract else []),
    ]
    notes.append(
        f"当前已按交易日口径执行新股天数过滤：上市未满 {exclude_new_listing_days} 个交易日的标的不进入主板基础池。"
    )
    market_cap_coverage_summary = _rebuild_market_cap_coverage_summary()
    # 覆盖文案必须放在最后一次 summary 计算之后：早期代码在 cutoff 生效前
    # 生成文案，导致 notes 数字与最终 summary 不一致（2026-10-16 生产实况：
    # notes 3197/5572 vs summary 3044/3044）。
    _finalize_market_cap_coverage_notes(market_cap_coverage_summary)
    return SelectionFilterResolution(
        filters,
        status,
        notes,
        field_contracts,
        market_cap_coverage_summary,
    )


def filter_coarse_candidates(
    stock_df: Any,
    selection_filters: Mapping[str, Any] | None = None,
    *,
    trade_date: str | None = None,
    default_limit: int = DEFAULT_COARSE_CANDIDATE_LIMIT,
    candidate_scores: Mapping[str, float] | None = None,
) -> list[str]:
    _ = trade_date
    filters = dict(selection_filters or {})
    selected_boards = {
        str(board).strip().lower()
        for board in (filters.get("boards") or [])
        if str(board).strip().lower() in MAIN_BOARD_ALLOWLIST
    }
    allowed_boards = selected_boards or MAIN_BOARD_ALLOWLIST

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

    exclude_new_listing_days = _extract_new_listing_days_threshold(filters)
    min_market_cap = _extract_min_market_cap_threshold(filters)
    min_market_cap_strict = _extract_min_market_cap_strict_flag(filters)
    cutoff_trade_date = str(filters.get(_NEW_LISTING_CUTOFF_FILTER_KEY) or "").strip()
    market_cap_by_symbol = {
        str(symbol).strip(): _to_positive_float(value)
        for symbol, value in dict(
            filters.get(_MARKET_CAP_BY_SYMBOL_FILTER_KEY) or {}
        ).items()
        if str(symbol).strip()
    }

    candidates: list[str] = []
    for row in extract_stock_rows(stock_df):
        code = row.get("code") or ""
        name = row.get("name") or ""
        board = str(row.get("board") or "").strip().lower() or classify_board(code)
        if board is None or board not in allowed_boards:
            continue
        if exclude_st and "ST" in name.upper():
            continue
        if exclude_new_listing_days > 0:
            listed_date_raw = row.get("listed_date")
            if not listed_date_raw or not cutoff_trade_date:
                continue
            try:
                listed_date = date_type.fromisoformat(listed_date_raw)
            except ValueError:
                continue
            if listed_date.isoformat() > cutoff_trade_date:
                continue
        if min_market_cap > 0 and market_cap_by_symbol:
            market_cap = market_cap_by_symbol.get(code)
            if market_cap is None:
                # 派生链路整体 ready 但当前标的缺 close/股本。
                # strict=True → 视为"未达标"剔除，避免硬过滤口径被动放宽；
                # strict=False → 维持历史 best-effort：跳过市值比较。
                if min_market_cap_strict:
                    continue
            elif market_cap < min_market_cap:
                continue
        candidates.append(code)

    ranked = rank_coarse_candidates(candidates, candidate_scores=candidate_scores)
    return ranked[:limit]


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
        need_tick_data="tick_data" in dependencies,
    )


def intraday_strategies_need_lane(
    registry: StrategyRegistry,
    strategy_codes: Iterable[str],
    lane: str,
) -> bool:
    """是否存在已加载的盘中策略，其 `intraday_required_lanes` 包含给定 lane。

    用于盘中数据加载（events / northbound / dragon_tiger / sector_data 等 lane）的
    “是否需要拉取本 lane” 判定，替换掉 `paper_trading_intraday.py` 中针对每个 lane
    硬编码的 `_*_INTRADAY_STRATEGIES` 子集 & 求交判定。

    Args:
        registry: 策略注册表。
        strategy_codes: 当前会话已加载的策略 code 集合（一般是 `strategies.keys()`）。
        lane: 数据 lane 名称，与 `IntradayLoadGuard.disabled_data_lanes` 对齐：
            "minute_bars" | "events" | "northbound" | "dragon_tiger" |
            "sector_data" | "tick_data".
    """
    for code in strategy_codes:
        meta = registry.get_meta(code)
        if meta is None:
            continue
        if lane in meta.intraday_required_lanes:
            return True
    return False


def filter_intraday_executable_strategy_codes(
    registry: StrategyRegistry,
    strategy_codes: Iterable[str],
    *,
    available_lanes: Iterable[str] | None = None,
) -> list[str]:
    """过滤出在盘中可执行（且其 required_lanes 已满足 `available_lanes`）的策略 code。

    Args:
        registry: 策略注册表。
        strategy_codes: 候选策略 code 集合。
        available_lanes: 当前盘中“硬可用”的 lane 集合；若为 None 则不施加 lane
            可用性约束（仅根据 `meta.intraday_executable` 过滤）。

    Returns:
        通过过滤的 code 列表，保持入参顺序。
    """
    available = None if available_lanes is None else set(available_lanes)
    result: list[str] = []
    for code in strategy_codes:
        meta = registry.get_meta(code)
        if meta is None or not meta.intraday_executable:
            continue
        if available is not None and not set(meta.intraday_required_lanes).issubset(
            available
        ):
            continue
        result.append(code)
    return result


def collect_intraday_strategies_blocked_by_disabled_lanes(
    registry: StrategyRegistry,
    strategy_codes: Iterable[str],
    disabled_data_lanes: Iterable[str],
) -> set[str]:
    """根据 `disabled_data_lanes` 计算应被剖除的盘中策略 code 集合。

    任一 `intraday_required_lanes` 与 `disabled_data_lanes` 有交集的策略都会被剖除。
    用于替换 `paper_trading_intraday._drop_strategies_for_disabled_lanes` 内的
    多个硬编码 if 分支。
    """
    disabled = set(disabled_data_lanes)
    if not disabled:
        return set()
    blocked: set[str] = set()
    for code in strategy_codes:
        meta = registry.get_meta(code)
        if meta is None:
            continue
        if disabled & set(meta.intraday_required_lanes):
            blocked.add(code)
    return blocked


def _collect_hard_exit_avoid_codes(
    registry: StrategyRegistry,
    avoid_results: Iterable[StrategyResult],
) -> frozenset[str]:
    """Phase B-14（差距报告 2.4）：从注册表派生给定 avoid 结果对应的 hard_exit 策略 code 集合。

    - 仅当 ``meta.avoid_severity == "hard_exit"`` 时才加入。
    - 未在注册表中或缺字段的 code 静默跳过，避免未来删策略时 `evaluate_symbol_strategies` 崩溃。
    - 返回 frozenset 以便下游做 `in` 判定。

    返回的集合用作 `aggregate_signals(hard_exit_avoid_codes=...)` 入参。
    """
    codes: set[str] = set()
    for result in avoid_results:
        meta = registry.get_meta(result.strategy_code)
        if meta is None:
            continue
        # 默认 "block_only"；仅 "hard_exit" 才进入升级集合。
        if getattr(meta, "avoid_severity", "block_only") == "hard_exit":
            codes.add(result.strategy_code)
    return frozenset(codes)


def _collect_non_escalatable_missing_avoid_codes(
    registry: StrategyRegistry,
    avoid_results: Iterable[StrategyResult],
) -> frozenset[str]:
    """收集 missing_data_escalatable=False 的 avoid code（tick 等不稳源隔离）。"""
    codes: set[str] = set()
    for result in avoid_results:
        meta = registry.get_meta(result.strategy_code)
        if meta is None:
            continue
        if not getattr(meta, "missing_data_escalatable", True):
            codes.add(result.strategy_code)
    return frozenset(codes)


def _with_money_flow_loader(
    extra: dict[str, Any], symbol: str, trade_date: str | None = None
) -> dict[str, Any]:
    """为 money_flow_main 注入只读 loader（影子服务退役后直接读 money_flow_daily 表）。

    主链消费方通过东财/AkShare 写入 money_flow_daily，此 loader 按 trade_date
    取最新单条，按 ``data_asof_date`` 新鲜度降级（陈旧 → MISSING_DATA）。
    """
    if "money_flow" in extra or "money_flow_loader" in extra:
        return extra

    def _loader() -> Any:
        from app.services.data.stockdb_mcp_mirror_store import (
            load_money_flow_latest,
            to_date,
        )

        return load_money_flow_latest(symbol, ref_date=to_date(trade_date))

    extra["money_flow_loader"] = _loader
    return extra


def _with_tick_data_loader(
    extra: dict[str, Any],
    symbol: str,
    trade_date: str,
    *,
    tick_data: Any = None,
    allow_fetch: bool = True,
) -> dict[str, Any]:
    """为 abr 等因子注入 tick 懒加载器（经 TickDataCoordinator，失败返回 None）。

    - 已有 ``tick_data`` / ``tick_data_loader`` 时不覆盖；
    - ``allow_fetch=False``（lane 被降载 / daily 路径）时 loader 恒返回 None，不发网；
    - 走协调器：周期预算 + TTL 缓存，禁止逐票无界打 MCP；
    - 异常 / 不可用 / 陈旧 / 预算耗尽一律 None，由因子转 MISSING，不抛到主链。
    """
    audit: dict[str, Any] = {
        "symbol": symbol,
        "trade_date": trade_date,
        "outcome": "not_requested",
        "available": None,
        "requested_at": None,
        "query_info": {},
    }
    extra["tick_data_audit"] = audit
    if tick_data is not None or "tick_data_loader" in extra:
        audit["outcome"] = "provided" if tick_data is not None else "external_loader"
        return extra
    from app.services.data.itick_provider import tick_backend_enabled

    if not allow_fetch or not tick_backend_enabled():
        audit.update(
            {
                "outcome": "disabled",
                "available": False,
                "reason": "lane_disabled" if not allow_fetch else "backend_disabled",
            }
        )

        def _disabled() -> Any:
            return None

        extra["tick_data_loader"] = _disabled
        return extra

    def _loader() -> Any:
        audit["requested_at"] = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()
        try:
            from app.services.data.tick_data_coordinator import (
                get_tick_data_coordinator,
            )

            outcome = get_tick_data_coordinator().get(
                symbol, trade_date, allow_fetch=True
            )
            audit.update(
                {
                    "outcome": outcome.source,
                    "available": outcome.data is not None,
                    "reason": outcome.reason,
                    "timed_out": outcome.timed_out,
                    "query_info": dict(outcome.query_info or {}),
                }
            )
            if outcome.data is not None:
                return outcome.data
            if outcome.source == "budget_exhausted":
                logger.info(
                    "tick_data_loader 周期预算耗尽 | symbol=%s trade_date=%s reason=%s",
                    symbol,
                    trade_date,
                    outcome.reason,
                )
            return None
        except Exception as exc:  # noqa: BLE001
            audit.update(
                {
                    "outcome": "error",
                    "available": False,
                    "reason": f"{type(exc).__name__}: {exc}"[:500],
                }
            )
            logger.warning(
                "tick_data_loader 降级 | symbol=%s trade_date=%s err=%s",
                symbol,
                trade_date,
                exc,
            )
            return None

    extra["tick_data_loader"] = _loader
    return extra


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
    now: datetime | None = None,
    tick_data: Any = None,
    # 默认 False：仅盘中路径在确认 tick_data lane 可用时显式打开；
    # daily / 其它调用方禁止无护栏逐票 MCP。
    allow_tick_fetch: bool = False,
    # 独立信号族映射 {strategy_code: mutex_group}。同一族只保留加权贡献最高的
    # 一个 triggered 策略，避免同一信息源重复满足最小触发数门槛。
    mutex_groups: Mapping[str, str] | None = None,
    # 方案 §3.7：本应参与本次评估的策略全集（未经过降载剖除）。调用方不传时
    # 视为「无未评估策略」，保持历史行为。
    expected_strategy_codes: Iterable[str] | None = None,
    # 本次评估所用事件源是否已成功加载（见 ``FactorContext.event_source_loaded``）。
    # 调用方不传时默认 False（无法区分「无事件」与「事件未知」），保持历史行为。
    event_source_loaded: bool = False,
) -> StrategyEvaluationOutcome:
    extra = _with_money_flow_loader(dict(extra_context or {}), symbol, trade_date)
    # 仅当本批策略声明 tick_data 依赖时注入 loader，避免无消费方时误触发 MCP。
    need_tick = any(
        (meta := registry.get_meta(code)) is not None
        and "tick_data" in (meta.data_dependencies or [])
        for code in strategies.keys()
    )
    if need_tick:
        extra = _with_tick_data_loader(
            extra,
            symbol,
            trade_date,
            tick_data=tick_data,
            allow_fetch=allow_tick_fetch,
        )
    factor_ctx = FactorContext(
        symbol=symbol,
        trade_date=trade_date,
        daily_bars=daily_bars,
        minute_bars=minute_bars,
        tick_data=tick_data,
        northbound=northbound,
        dragon_tiger=dragon_tiger,
        events=events,
        event_scores=event_scores,
        sector_data=sector_data,
        extra=extra,
        now=now,
        event_source_loaded=event_source_loaded,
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

    # Phase B-14（差距报告 2.4）：从注册表派生命中 avoid 策略的 hard_exit 严重度标注集合。
    # 聚合器只对 "status=TRIGGERED 且 code 在此集合中" 的命中升级为 EXIT（且需 has_position=True）；
    # 非命中策略即使含 hard_exit 也不影响（集合仅列"当前有命中潜力的策略"）。
    hard_exit_avoid_codes = _collect_hard_exit_avoid_codes(registry, avoid_results)
    non_escalatable_missing = _collect_non_escalatable_missing_avoid_codes(
        registry, avoid_results
    )

    # 方案 §3.7：本应参与评估、但因降载剖除或评估异常（上方 ``except: continue``）
    # 而未产出任何结果的 hunt 策略。这些策略不在 ``hunt_results`` 里，聚合器无法
    # 自行感知，必须由调用方传入全集后做差集。
    evaluated_hunt_codes = {r.strategy_code for r in hunt_results}
    expected_hunt_codes = {
        code
        for code in (expected_strategy_codes or ())
        if (meta := registry.get_meta(code)) is not None
        and meta.category == StrategyCategory.HUNT
    }
    unevaluated_hunt_codes = sorted(expected_hunt_codes - evaluated_hunt_codes)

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
        hard_exit_avoid_codes=hard_exit_avoid_codes,
        non_escalatable_missing_avoid_codes=non_escalatable_missing,
        mutex_groups=dict(mutex_groups) if mutex_groups else None,
        unevaluated_hunt_codes=unevaluated_hunt_codes,
    )
    if "tick_data_audit" in extra:
        aggregated.detail["tick_data_quality"] = dict(extra["tick_data_audit"])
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
                "mutex_group": getattr(member, "mutex_group", None),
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
                "mutex_group": getattr(member, "mutex_group", None),
                "factor_dependencies": meta.factor_dependencies,
            },
            sort_keys=True,
        )
        strategy_fingerprints[member.strategy_code] = hashlib.md5(
            raw.encode()
        ).hexdigest()

    return group_snapshot, strategy_fingerprints


def _resolve_sector_rank(
    symbol: str, returns_sorted: Sequence[tuple[str, float]]
) -> int | None:
    for rank_idx, (candidate_symbol, _) in enumerate(returns_sorted, 1):
        if candidate_symbol == symbol:
            return rank_idx
    return None


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def resolve_symbol_sector_data(
    *,
    symbol: str,
    industry_map: Mapping[str, Any] | None,
    industry_stats: Mapping[str, dict[str, Any]] | None,
    ths_sector_map: Mapping[str, Any] | None = None,
    ths_sector_stats: Mapping[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """按 THS 优先、行业分类兜底规则解析 symbol 的板块语义。"""
    candidates: list[dict[str, Any]] = []
    selected_sector: str | None = None
    selected_source: str | None = None
    selected_stats: dict[str, Any] | None = None

    ths_stats_map = dict(ths_sector_stats or {})
    symbol_to_ths = dict((ths_sector_map or {}).get("symbol_to_sectors") or {})
    ths_sectors = [str(item).strip() for item in (symbol_to_ths.get(symbol) or [])]
    ths_sectors = [item for item in ths_sectors if item]

    ths_stat_candidates: list[
        tuple[tuple[float, float, float, str], str, dict[str, Any]]
    ] = []
    for sector in ths_sectors:
        stats = ths_stats_map.get(sector)
        stats_map = dict(stats) if isinstance(stats, Mapping) else None
        has_stats = stats_map is not None
        candidate: dict[str, Any] = {
            "sector": sector,
            "source": "ths_concept",
            "has_stats": bool(has_stats),
        }
        if has_stats:
            assert stats_map is not None
            leader = dict(stats_map.get("leader") or {})
            leader_strength = _safe_float(leader.get("strength"), 0.0)
            breadth = _safe_float(stats_map.get("breadth"), 0.0)
            size = _safe_float(stats_map.get("size"), 0.0)
            candidate.update(
                {
                    "leader_strength": leader_strength,
                    "breadth": breadth,
                    "size": int(size),
                }
            )
            ths_stat_candidates.append(
                ((-leader_strength, -breadth, -size, sector), sector, stats_map)
            )
        candidates.append(candidate)

    if ths_stat_candidates:
        ths_stat_candidates.sort(key=lambda item: item[0])
        _, selected_sector, selected_stats = ths_stat_candidates[0]
        selected_source = "ths_concept"

    industry_stats_map = dict(industry_stats or {})
    industry_map_data = dict(industry_map or {})
    industry_source = str(industry_map_data.get("source") or "industry_map")
    symbol_to_industry = dict(industry_map_data.get("symbol_to_industry") or {})
    industry_sector_raw = symbol_to_industry.get(symbol)
    industry_sector = str(industry_sector_raw).strip() if industry_sector_raw else ""
    if industry_sector:
        industry_sector_stats = industry_stats_map.get(industry_sector)
        candidates.append(
            {
                "sector": industry_sector,
                "source": industry_source,
                "has_stats": isinstance(industry_sector_stats, Mapping),
            }
        )
        if selected_stats is None and isinstance(industry_sector_stats, Mapping):
            selected_sector = industry_sector
            selected_source = industry_source
            selected_stats = dict(industry_sector_stats)

    if not selected_sector or selected_stats is None or not selected_source:
        return None

    returns_sorted = selected_stats.get("returns_sorted", [])
    return {
        "symbol_sector": selected_sector,
        "sector_leader": selected_stats.get("leader"),
        "sector_breadth": selected_stats.get("breadth", 0.0),
        "symbol_sector_rank": _resolve_sector_rank(symbol, returns_sorted),
        "sector_size": selected_stats.get("size", 0),
        "symbol_sector_source": selected_source,
        "symbol_sector_candidates": candidates,
    }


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
