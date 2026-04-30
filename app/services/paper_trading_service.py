"""模拟交易服务（T9）。

负责模拟交易会话的完整生命周期：
创建 → 每日执行 → 持仓同步 → 订单对账 → 暂停/恢复 → 关闭。

gmtrade_bridge 是执行与账户状态唯一事实源，本服务只做 tracking projection。
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from threading import Lock
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import (
    DecisionSnapshot,
    PaperDailySnapshot,
    PaperPosition,
    PaperTrade,
    PaperTradingSession,
    StrategyGroupCandidateSnapshot,
    StrategyGroup,
    StrategyGroupMember,
)
from app.domain.trading_constants import _LOT_SIZE
from app.domain.strategies.base import StrategyStatus
from app.domain.strategies.registry import get_registry
from app.domain.strategies.signal_aggregator import ActionVerdict
from app.services.bridge_adapter import BridgeAdapter, _TERMINAL_STATUSES
from app.services.decision_snapshot_helper import trade_datetime_cst
from app.services.data.akshare_provider import AkshareProvider
from app.services.data.provider_base import ProviderResult, ProviderStatus
from app.services.execution_prefilter import build_phase_a_execution_candidates
from app.services.field_data_contracts import (
    build_field_contract_runtime_dict,
    summarize_contract_violation_audit,
    summarize_contract_violation_audit_matrix,
    summarize_field_contracts,
)
from app.services.paper_trading_accounting import normalize_bridge_account_snapshot
from app.services.strategy_runtime import (
    build_group_snapshot,
    build_trade_calendar_window_start,
    compute_reserved_cash,
    evaluate_symbol_strategies,
    filter_coarse_candidates,
    is_symbol_in_cooldown,
    resolve_symbol_sector_data,
    resolve_selection_filters_with_contracts,
    resolve_strategy_data_requirements,
)

logger = logging.getLogger(__name__)

_DEFAULT_COARSE_CANDIDATE_LIMIT = 300
_PAPER_TRADING_FULL_UNIVERSE_LIMIT = 10000


_CANDIDATE_FINGERPRINT_VERSION = "phase_a_v1_main_board_non_st_10d_liquidity"


def build_selection_filter_hash(
    selection_filters: dict[str, Any] | None,
    *,
    universe_scope: str | None = None,
) -> str:
    filters = dict(selection_filters or {})
    candidate_source = (
        str(filters.get("candidate_source") or settings.default_candidate_source or "")
        .strip()
        .lower()
    )
    fingerprint_payload = {
        "version": _CANDIDATE_FINGERPRINT_VERSION,
        "selection_filters": filters,
        "resolved_candidate_source": candidate_source,
        "universe_scope": universe_scope or "main_board_a_share",
        "execution_prefilter": {
            "phase": "A",
            "rules": ["main_board", "non_st", "recent_10d_turnover_amount"],
        },
    }
    payload = json.dumps(
        fingerprint_payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _build_execution_contracts(execution_prefilter_status: str) -> list[dict[str, Any]]:
    runtime_status = (
        "ready"
        if execution_prefilter_status == "phase_a_liquidity_prefilter"
        else "degraded"
    )
    runtime_note = (
        "daily_bars 已可用于最近10日换手率/成交额执行预筛。"
        if runtime_status == "ready"
        else "daily_bars 当前不可用或覆盖不足，已降级为 selection_filters_only。"
    )
    items: list[dict[str, Any]] = []
    for field_key in ("daily_bars.turnover_rate", "daily_bars.amount"):
        item = build_field_contract_runtime_dict(
            field_key,
            runtime_status=runtime_status,
            runtime_note=runtime_note,
        )
        if item:
            items.append(item)
    return items


RAW_EXECUTION_EXTRA_KEYS = {
    "client_order_id",
    "submission_status",
    "order_status",
    "error_code",
    "ord_rej_reason",
    "ord_rej_reason_detail",
    "raw_error_message",
}

REJECTION_CATEGORY_NO_ERROR = "no_error"
REJECTION_CATEGORY_POSITION_INSUFFICIENT = "position_insufficient"
REJECTION_CATEGORY_FUNDS_INSUFFICIENT = "funds_insufficient"
REJECTION_CATEGORY_PRICE_INVALID = "price_invalid"
REJECTION_CATEGORY_NETWORK_ERROR = "network_error"
REJECTION_CATEGORY_RATE_LIMITED = "rate_limited"
REJECTION_CATEGORY_UNKNOWN_BROKER_REJECT = "unknown_broker_reject"

RECOMMENDED_ACTION_NO_ACTION = "no_action"
RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY = "block_symbol_today"
RECOMMENDED_ACTION_RETRY_LATER = "retry_later"
RECOMMENDED_ACTION_DISPLAY_ONLY = "display_only"

ORDER_STATUS_SUBMISSION_UNKNOWN = "submission_unknown"

_SUBMISSION_UNCERTAIN_ORDER_STATUSES = {
    "bridge_error",
    ORDER_STATUS_SUBMISSION_UNKNOWN,
}
_SUBMISSION_UNCERTAIN_STATUSES = {"bridge_error", "unknown"}
_OPEN_BUY_ORDER_STATUSES = {
    "submitted",
    "pending",
    "pending_new",
    "partially_filled",
    "pending_cancel",
    ORDER_STATUS_SUBMISSION_UNKNOWN,
}

_OPEN_SELL_ORDER_STATUSES = set(_OPEN_BUY_ORDER_STATUSES)
_RECONCILABLE_ORDER_STATUSES = _OPEN_BUY_ORDER_STATUSES | {
    "bridge_error",
}

_RECONCILE_MISSING_ORDER_COUNT_KEY = "reconcile_missing_order_count"
_RECONCILE_MISSING_ORDER_LAST_AT_KEY = "reconcile_missing_order_last_at"
_RECONCILE_MISSING_ORDER_AUTO_CLOSED_AT_KEY = "reconcile_missing_order_auto_closed_at"
_RECONCILE_MISSING_ORDER_REASON_KEY = "reconcile_missing_order_reason"
_RECONCILE_MISSING_ORDER_THRESHOLD = 3
_RECONCILE_MISSING_ORDER_MIN_AGE = timedelta(hours=4)
_RECONCILE_PENDING_CANCEL_LAST_AT_KEY = "reconcile_pending_cancel_last_at"
_RECONCILE_PENDING_CANCEL_FIRST_SEEN_AT_KEY = "reconcile_pending_cancel_first_seen_at"
_RECONCILE_PENDING_CANCEL_AUTO_CLOSED_AT_KEY = "reconcile_pending_cancel_auto_closed_at"
_RECONCILE_PENDING_CANCEL_REASON_KEY = "reconcile_pending_cancel_reason"
_RECONCILE_PENDING_CANCEL_MIN_AGE = timedelta(hours=4)
_OPEN_BUY_CANCEL_MIN_AGE = timedelta(minutes=20)
_OPEN_BUY_CANCEL_RETRY_COOLDOWN = timedelta(minutes=10)
_OPEN_BUY_CANCEL_LAST_ATTEMPT_AT_KEY = "open_buy_cancel_last_attempt_at"
_OPEN_BUY_CANCEL_REQUESTED_AT_KEY = "open_buy_cancel_requested_at"
_OPEN_BUY_CANCEL_REASON_KEY = "open_buy_cancel_reason"
_OPEN_BUY_CANCEL_ERROR_KEY = "open_buy_cancel_error"
_OPEN_BUY_CANCEL_ERROR_CODE_KEY = "open_buy_cancel_error_code"
_OPEN_BUY_CANCEL_SUBMISSION_STATUS_KEY = "open_buy_cancel_submission_status"


def make_trade_idempotency_prefix(session_id: int, trade_date: str, symbol: str) -> str:
    return f"pt_{session_id}_{trade_date}_{symbol}"


_POSITION_INSUFFICIENT_HINTS = {
    "position_insufficient",
    "insufficient_position",
    "no_position",
    "position_not_enough",
    "position_shortage",
    "持仓不足",
    "仓位不足",
    "可用数量不足",
    "可卖数量不足",
}

_FUNDS_INSUFFICIENT_HINTS = {
    "funds_insufficient",
    "insufficient_funds",
    "insufficient_cash",
    "cash_not_enough",
    "buying_power_insufficient",
    "资金不足",
    "可用资金不足",
    "余额不足",
    "购买力不足",
}

_RATE_LIMIT_HINTS = {
    "rate limit",
    "rate_limited",
    "too many requests",
    "429",
}

_NETWORK_ERROR_HINTS = {
    "timeout",
    "timed out",
    "connection",
    "network",
    "502",
    "503",
    "504",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
}


def _to_normalized_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip().lower()


def _contains_any(text: str, hints: set[str]) -> bool:
    if not text:
        return False
    return any(hint in text for hint in hints)


def classify_trade_submission_result(
    resp: dict | None, *, price_rejected: bool = False
) -> tuple[str, str]:
    if price_rejected:
        return REJECTION_CATEGORY_PRICE_INVALID, RECOMMENDED_ACTION_DISPLAY_ONLY

    payload = resp if isinstance(resp, dict) else {}
    submission_status = _to_normalized_text(payload.get("submission_status"))
    order_status = _to_normalized_text(payload.get("order_status"))
    error_code = _to_normalized_text(payload.get("error_code"))
    ord_rej_reason = _to_normalized_text(payload.get("ord_rej_reason"))
    ord_rej_reason_detail = _to_normalized_text(payload.get("ord_rej_reason_detail"))
    raw_error_message = _to_normalized_text(
        payload.get("error") or payload.get("raw_error_message")
    )

    submission_uncertain = (
        submission_status in _SUBMISSION_UNCERTAIN_STATUSES
        or order_status in _SUBMISSION_UNCERTAIN_ORDER_STATUSES
        or (submission_status == "rejected" and order_status == "bridge_error")
    )
    if submission_uncertain:
        reason_blob = " ".join(
            [
                error_code,
                raw_error_message,
                ord_rej_reason,
                ord_rej_reason_detail,
            ]
        )
        if _contains_any(reason_blob, _RATE_LIMIT_HINTS):
            return REJECTION_CATEGORY_RATE_LIMITED, RECOMMENDED_ACTION_RETRY_LATER
        if _contains_any(reason_blob, _NETWORK_ERROR_HINTS):
            return REJECTION_CATEGORY_NETWORK_ERROR, RECOMMENDED_ACTION_RETRY_LATER

    broker_reject_semantic = submission_status in {"broker_rejected", "rejected"} or (
        not submission_status and order_status == "rejected"
    )
    if broker_reject_semantic:
        ord_reason_blob = " ".join([ord_rej_reason, ord_rej_reason_detail, error_code])
        if _contains_any(ord_reason_blob, _POSITION_INSUFFICIENT_HINTS):
            return (
                REJECTION_CATEGORY_POSITION_INSUFFICIENT,
                RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY,
            )
        if _contains_any(ord_reason_blob, _FUNDS_INSUFFICIENT_HINTS):
            return (
                REJECTION_CATEGORY_FUNDS_INSUFFICIENT,
                RECOMMENDED_ACTION_DISPLAY_ONLY,
            )

    if submission_status == "broker_rejected" or order_status == "rejected":
        return REJECTION_CATEGORY_UNKNOWN_BROKER_REJECT, RECOMMENDED_ACTION_DISPLAY_ONLY

    return REJECTION_CATEGORY_NO_ERROR, RECOMMENDED_ACTION_NO_ACTION


def extract_trade_execution_outcome(trade: PaperTrade) -> dict[str, str | int | None]:
    extra = trade.extra if isinstance(trade.extra, dict) else {}
    price_rejected = trade.order_status == "price_rejected"

    rejection_category_raw = extra.get("rejection_category")
    recommended_action_raw = extra.get("recommended_action")
    if rejection_category_raw and recommended_action_raw:
        rejection_category = str(rejection_category_raw)
        recommended_action = str(recommended_action_raw)
    else:
        order_status = _to_normalized_text(
            extra.get("order_status") or trade.order_status
        )
        submission_status = _to_normalized_text(extra.get("submission_status"))

        if order_status == "rejected" and submission_status not in {
            "broker_rejected",
            "rejected",
        }:
            submission_status = "broker_rejected"
        elif order_status == "bridge_error" and submission_status in {"", "accepted"}:
            submission_status = "bridge_error"
        elif not submission_status:
            if order_status == "rejected":
                submission_status = "broker_rejected"
            elif order_status == "bridge_error":
                submission_status = "bridge_error"
            elif order_status == "price_rejected":
                submission_status = "broker_rejected"
            else:
                submission_status = "accepted"

        inferred_resp = {
            "submission_status": submission_status,
            "order_status": order_status,
            "error_code": extra.get("error_code"),
            "ord_rej_reason": extra.get("ord_rej_reason"),
            "ord_rej_reason_detail": extra.get("ord_rej_reason_detail"),
            "raw_error_message": extra.get("raw_error_message")
            or extra.get("submission_error"),
            "error": extra.get("submission_error") or extra.get("rejection_reason"),
        }
        rejection_category, recommended_action = classify_trade_submission_result(
            inferred_resp,
            price_rejected=price_rejected,
        )

    rejection_reason = extra.get("rejection_reason")
    if rejection_reason is None:
        rejection_reason = extra.get("submission_error") or extra.get(
            "raw_error_message"
        )

    ord_rej_reason = extra.get("ord_rej_reason")
    ord_rej_reason_detail = extra.get("ord_rej_reason_detail")

    return {
        "rejection_category": rejection_category,
        "recommended_action": recommended_action,
        "rejection_reason": str(rejection_reason)
        if rejection_reason is not None
        else None,
        "ord_rej_reason": str(ord_rej_reason) if ord_rej_reason is not None else None,
        "ord_rej_reason_detail": (
            str(ord_rej_reason_detail) if ord_rej_reason_detail is not None else None
        ),
    }


def derive_trade_pnl_from_snapshot(
    trade: PaperTrade,
) -> tuple[float | None, float | None]:
    """基于成交时成本快照推导单笔交易 PnL。

    规则：
    - 仅对 sell + filled 且尚未落库 PnL 的交易尝试计算。
    - 仅使用 trade.extra 中的成本快照，不再查询/依赖当前持仓 avg_cost。
    - 对历史数据（无快照）返回现有 gross_pnl/net_pnl，不做不可靠补算。
    """
    if (
        trade.direction != "sell"
        or trade.order_status != "filled"
        or not trade.filled_price
    ):
        return trade.gross_pnl, trade.net_pnl
    if trade.gross_pnl is not None or trade.net_pnl is not None:
        return trade.gross_pnl, trade.net_pnl

    filled_qty = int(trade.filled_quantity or trade.quantity or 0)
    if filled_qty <= 0:
        return trade.gross_pnl, trade.net_pnl

    extra = trade.extra if isinstance(trade.extra, dict) else {}
    raw_cost_basis = extra.get("cost_basis_at_fill")
    if raw_cost_basis is None:
        return trade.gross_pnl, trade.net_pnl

    try:
        cost_basis = float(raw_cost_basis)
    except (TypeError, ValueError):
        return trade.gross_pnl, trade.net_pnl
    if cost_basis <= 0:
        return trade.gross_pnl, trade.net_pnl

    pnl = round((float(trade.filled_price) - cost_basis) * filled_qty, 2)
    return pnl, pnl


class _ExecutionGuard:
    """防死锁执行守卫：超时后自动视为可用。"""

    def __init__(self, timeout_seconds: int = 600) -> None:
        self._inner = Lock()
        self._holder_ts: float = 0.0
        self._timeout = timeout_seconds

    def try_enter(self) -> bool:
        with self._inner:
            now = time.monotonic()
            if self._holder_ts > 0 and (now - self._holder_ts) < self._timeout:
                return False
            if self._holder_ts > 0:
                logger.warning(
                    "执行锁已超时 (%.0fs > %ds)，强制回收",
                    now - self._holder_ts,
                    self._timeout,
                )
            self._holder_ts = now
            return True

    def leave(self) -> None:
        with self._inner:
            self._holder_ts = 0.0


_EXECUTION_GUARDS_LOCK = Lock()
_EXECUTION_GUARDS: dict[tuple[str, int], _ExecutionGuard] = {}

# 涨跌停比例（按板块分档）
_PRICE_LIMIT_RATIOS: dict[str, float] = {
    "gem": 0.20,  # 创业板 3xx
    "star": 0.20,  # 科创板 688
    "st": 0.05,  # ST 股
    "main": 0.10,  # 主板 0xx / 6xx（默认）
}


def _get_price_limit_ratio(symbol: str, name: str = "") -> float:
    """根据代码前缀和名称返回涨跌停比例。"""
    code = symbol.strip().zfill(6)
    if "ST" in name.upper():
        return _PRICE_LIMIT_RATIOS["st"]
    if code.startswith("3"):
        return _PRICE_LIMIT_RATIOS["gem"]
    if code.startswith("688"):
        return _PRICE_LIMIT_RATIOS["star"]
    return _PRICE_LIMIT_RATIOS["main"]


def _validate_price_limit(
    symbol: str,
    price: float,
    prev_close: float | None,
    name: str = "",
) -> tuple[bool, str]:
    """涨跌停预校验。返回 (is_valid, reason)。

    prev_close 为空时跳过校验。
    """
    if prev_close is None or prev_close <= 0:
        return True, ""
    ratio = _get_price_limit_ratio(symbol, name)
    lower = round(prev_close * (1 - ratio), 2)
    upper = round(prev_close * (1 + ratio), 2)
    if price < lower:
        return False, (
            f"委托价 {price:.2f} 低于跌停价 {lower:.2f}"
            f"（前收 {prev_close:.2f}, 限幅 {ratio:.0%}）"
        )
    if price > upper:
        return False, (
            f"委托价 {price:.2f} 高于涨停价 {upper:.2f}"
            f"（前收 {prev_close:.2f}, 限幅 {ratio:.0%}）"
        )
    return True, ""


def _counts_as_effective_order(trade: "PaperTrade | None") -> bool:
    """是否应计入当日下单/资金占用统计。"""
    if trade is None:
        return False
    return trade.order_status in {
        "submitted",
        "pending",
        "pending_new",
        "partially_filled",
        "pending_cancel",
        ORDER_STATUS_SUBMISSION_UNKNOWN,
        "filled",
    }


def _filled_trade_quantity(trade: Any) -> int:
    filled_quantity = _coerce_positive_int(getattr(trade, "filled_quantity", 0))
    if filled_quantity > 0:
        return filled_quantity
    if _to_normalized_text(getattr(trade, "order_status", None)) == "filled":
        return _coerce_positive_int(getattr(trade, "quantity", 0))
    return 0


def _filled_trade_time(trade: Any) -> datetime | None:
    filled_at = getattr(trade, "filled_at", None)
    submitted_at = getattr(trade, "submitted_at", None)
    return filled_at or submitted_at


def resolve_remaining_position_entry_time(
    trades: list[Any], current_qty: int
) -> datetime | None:
    """基于买卖流水回放当前剩余仓位，对应最早剩余买入时间。"""
    if current_qty <= 0:
        return None

    def _sort_key(trade: Any) -> tuple[datetime, int]:
        trade_time = _filled_trade_time(trade) or datetime.max.replace(
            tzinfo=timezone.utc
        )
        return (trade_time, _coerce_positive_int(getattr(trade, "id", 0)))

    lots: list[list[Any]] = []
    for trade in sorted(trades, key=_sort_key):
        quantity = _filled_trade_quantity(trade)
        if quantity <= 0:
            continue
        trade_time = _filled_trade_time(trade)
        if trade_time is None:
            continue
        direction = _to_normalized_text(getattr(trade, "direction", None))
        if direction == "buy":
            lots.append([quantity, trade_time])
            continue
        if direction != "sell":
            continue

        remaining_to_sell = quantity
        while remaining_to_sell > 0 and lots:
            lot_qty = int(lots[0][0])
            consume_qty = min(lot_qty, remaining_to_sell)
            lot_qty -= consume_qty
            remaining_to_sell -= consume_qty
            if lot_qty <= 0:
                lots.pop(0)
            else:
                lots[0][0] = lot_qty

    if not lots:
        return None

    total_remaining = sum(int(qty) for qty, _ in lots)
    while total_remaining > current_qty and lots:
        overflow = total_remaining - current_qty
        oldest_qty = int(lots[0][0])
        trim_qty = min(overflow, oldest_qty)
        oldest_qty -= trim_qty
        total_remaining -= trim_qty
        if oldest_qty <= 0:
            lots.pop(0)
        else:
            lots[0][0] = oldest_qty

    if not lots:
        return None
    return lots[0][1]


def summarize_sellable_quantity(
    today_trades: list[Any], current_qty: int
) -> dict[str, int | str | None]:
    """汇总当日可卖数量及阻塞原因，用于 T+1/在途卖单保护。"""
    bought_today = sum(
        _filled_trade_quantity(trade)
        for trade in today_trades
        if _to_normalized_text(getattr(trade, "direction", None)) == "buy"
        and _counts_as_effective_order(trade)
    )
    sold_today = sum(
        _filled_trade_quantity(trade)
        for trade in today_trades
        if _to_normalized_text(getattr(trade, "direction", None)) == "sell"
        and _counts_as_effective_order(trade)
    )
    open_sell_frozen = sum(
        max(
            0,
            _coerce_positive_int(getattr(trade, "quantity", 0))
            - _coerce_positive_int(getattr(trade, "filled_quantity", 0)),
        )
        for trade in today_trades
        if _to_normalized_text(getattr(trade, "direction", None)) == "sell"
        and _is_open_sell_order_status(getattr(trade, "order_status", None))
    )
    uncertain_sell_frozen = sum(
        max(
            0,
            _coerce_positive_int(getattr(trade, "quantity", 0))
            - _coerce_positive_int(getattr(trade, "filled_quantity", 0)),
        )
        for trade in today_trades
        if _to_normalized_text(getattr(trade, "direction", None)) == "sell"
        and _is_submission_uncertain_trade(trade)
        and not _is_open_sell_order_status(getattr(trade, "order_status", None))
    )
    total_sell_frozen = open_sell_frozen + uncertain_sell_frozen
    sellable_qty = max(
        0,
        int(current_qty) - max(0, bought_today - sold_today) - total_sell_frozen,
    )

    reason: str | None = None
    if sellable_qty <= 0:
        net_bought_today = max(0, bought_today - sold_today)
        if current_qty <= 0:
            reason = "no_position"
        elif net_bought_today >= int(current_qty):
            reason = "bought_today_t_plus_1"
        elif uncertain_sell_frozen > 0:
            reason = "submission_unknown_sell_frozen"
        elif open_sell_frozen > 0:
            reason = "open_sell_frozen"
        else:
            reason = "insufficient_sellable_qty"

    return {
        "sellable_qty": sellable_qty,
        "bought_today": bought_today,
        "sold_today": sold_today,
        "open_sell_frozen": open_sell_frozen,
        "uncertain_sell_frozen": uncertain_sell_frozen,
        "reason": reason,
    }


def analyze_sellable_quantity_from_trade_log(
    service: "PaperTradingService",
    session_id: int,
    symbol: str,
    current_qty: int,
    trade_date: str,
) -> dict[str, int | str | None]:
    idempotency_prefix = make_trade_idempotency_prefix(session_id, trade_date, symbol)
    today_trades = (
        service.db.query(PaperTrade)
        .filter(
            PaperTrade.session_id == session_id,
            PaperTrade.symbol == symbol,
            PaperTrade.idempotency_key.like(f"{idempotency_prefix}_%"),
        )
        .all()
    )
    return summarize_sellable_quantity(today_trades, current_qty)


def estimate_sellable_quantity_from_trade_log(
    service: "PaperTradingService",
    session_id: int,
    symbol: str,
    current_qty: int,
    trade_date: str,
) -> int:
    """基于当日买卖记录估算可卖数量，避免 T+1 当日买入仓位被误卖出。"""
    summary = analyze_sellable_quantity_from_trade_log(
        service, session_id, symbol, current_qty, trade_date
    )
    return int(summary["sellable_qty"] or 0)


def _is_open_buy_order_status(status: str | None) -> bool:
    return _to_normalized_text(status) in _OPEN_BUY_ORDER_STATUSES


def _is_open_sell_order_status(status: str | None) -> bool:
    return _to_normalized_text(status) in _OPEN_SELL_ORDER_STATUSES


def _is_submission_uncertain_trade(trade: Any) -> bool:
    order_status = _to_normalized_text(getattr(trade, "order_status", None))
    if order_status in _SUBMISSION_UNCERTAIN_ORDER_STATUSES:
        return True
    extra = getattr(trade, "extra", None)
    if not isinstance(extra, dict):
        return False
    submission_status = _to_normalized_text(extra.get("submission_status"))
    return submission_status in _SUBMISSION_UNCERTAIN_STATUSES


def _should_block_same_day_sell_retry(trade: Any) -> bool:
    if _to_normalized_text(getattr(trade, "direction", None)) != "sell":
        return False
    if _is_submission_uncertain_trade(trade):
        return True
    extra = getattr(trade, "extra", None)
    return (
        isinstance(extra, dict)
        and _to_normalized_text(extra.get("recommended_action"))
        == RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY
    )


def _should_auto_close_missing_uncertain_trade(
    trade: Any, miss_count: int, order_age: timedelta
) -> bool:
    if not _is_submission_uncertain_trade(trade):
        return False
    if miss_count < _RECONCILE_MISSING_ORDER_THRESHOLD:
        return False
    if order_age >= _RECONCILE_MISSING_ORDER_MIN_AGE:
        return True
    submitted_at = getattr(trade, "submitted_at", None)
    if submitted_at is None:
        submitted_at = getattr(trade, "created_at", None)
    if submitted_at is None:
        return False
    trade_date = submitted_at.astimezone(ZoneInfo("Asia/Shanghai")).date()
    return _utc_now().astimezone(ZoneInfo("Asia/Shanghai")).date() > trade_date


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _coerce_positive_int(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def _parse_optional_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _get_execution_guard(mode: str, session_id: int) -> _ExecutionGuard:
    key = (mode, session_id)
    with _EXECUTION_GUARDS_LOCK:
        guard = _EXECUTION_GUARDS.get(key)
        if guard is None:
            guard = _ExecutionGuard()
            _EXECUTION_GUARDS[key] = guard
        return guard


class PaperTradingService:
    """模拟交易服务。"""

    def __init__(self, db: Session) -> None:
        self.db = db
        self.provider = AkshareProvider()
        self.registry = get_registry()
        self.bridge = BridgeAdapter(
            base_url=settings.gmtrade_bridge_base_url,
            bearer_token=settings.gmtrade_bridge_bearer_token,
            account_id=settings.gmtrade_bridge_account_id,
        )
        self._event_provider = None
        self._baostock_provider = None
        self._realtime_market_provider = None
        self._xueqiu_provider = None

    def _materialize_frozen_group(
        self,
        group_id: int,
        group_snapshot: dict[str, Any] | None,
        action_policy_snapshot: dict[str, Any] | None,
    ) -> Any:
        snap = group_snapshot or {}
        return SimpleNamespace(
            id=group_id,
            name=snap.get("name", f"group_{group_id}"),
            universe_scope=snap.get("universe_scope", "main_board_a_share"),
            selection_filters=snap.get("selection_filters", {}),
            rebalance_schedule=snap.get("rebalance_schedule", "daily_close"),
            signal_threshold=float(snap.get("signal_threshold", 0.5)),
            weight_mode=snap.get("weight_mode", "triggered_relative"),
            risk_budget=snap.get("risk_budget", {}),
            max_positions=int(snap.get("max_positions", 10)),
            max_position_pct=float(snap.get("max_position_pct", 0.2)),
            cooldown_days=int(snap.get("cooldown_days", 0)),
            avoid_policy=snap.get("avoid_policy", "block_only"),
            execution_constraints=snap.get("execution_constraints", {}),
            action_policy=(action_policy_snapshot or snap.get("action_policy") or {}),
        )

    def _materialize_frozen_members(
        self,
        group_id: int,
        member_snapshots: list[dict[str, Any]] | None,
    ) -> list[Any]:
        result = []
        for idx, member in enumerate(member_snapshots or []):
            result.append(
                SimpleNamespace(
                    id=None,
                    group_id=group_id,
                    strategy_code=member.get("strategy_code", ""),
                    weight=float(member.get("weight", 1.0)),
                    params_override=member.get("params_override") or {},
                    role=member.get("role"),
                    notes=member.get("notes"),
                    display_order=int(member.get("display_order", idx * 10)),
                    enabled=bool(member.get("enabled", True)),
                )
            )
        return result

    def _get_event_provider(self):
        if self._event_provider is None:
            from app.services.data.event_provider import EventDataProvider

            self._event_provider = EventDataProvider()
        return self._event_provider

    def _get_baostock_provider(self):
        if self._baostock_provider is None:
            from app.services.data.baostock_provider import BaostockProvider

            self._baostock_provider = BaostockProvider()
        return self._baostock_provider

    def _get_xueqiu_provider(self):
        if self._xueqiu_provider is None:
            from app.services.data.xueqiu_provider import XueqiuProvider

            self._xueqiu_provider = XueqiuProvider()
        return self._xueqiu_provider

    @staticmethod
    def _resolve_candidate_limit(
        selection_filters: dict[str, Any] | None = None,
    ) -> int:
        filters = dict(selection_filters or {})
        raw_limit = filters.get("candidate_limit", filters.get("limit"))
        if raw_limit is None:
            return _DEFAULT_COARSE_CANDIDATE_LIMIT
        try:
            parsed = int(raw_limit)
        except (TypeError, ValueError):
            return _DEFAULT_COARSE_CANDIDATE_LIMIT
        return parsed if parsed > 0 else _DEFAULT_COARSE_CANDIDATE_LIMIT

    def _load_xueqiu_hot_stock(self) -> ProviderResult:
        try:
            return self._get_xueqiu_provider().get_hot_stock_rank_map(size=100)
        except Exception as exc:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info={"provider": "xueqiu", "endpoint": "hot_stock"},
                error_message=str(exc),
                degrade_reason="雪球 hot_stock 加载失败",
            )

    def _get_xueqiu_candidate_scores(
        self, selection_filters: dict[str, Any] | None = None
    ) -> dict[str, float]:
        fetch_size = min(
            500, max(200, self._resolve_candidate_limit(selection_filters) * 2)
        )
        try:
            result = self._get_xueqiu_provider().get_screener_rank_map(size=fetch_size)
        except Exception:
            logger.debug("雪球 screener 排序加载失败", exc_info=True)
            return {}
        if not result.available or not isinstance(result.data, dict):
            return {}
        score_by_symbol = result.data.get("score_by_symbol")
        return score_by_symbol if isinstance(score_by_symbol, dict) else {}

    def _build_strategy_extra_context(
        self,
        symbol: str,
        *,
        quote_snapshot: dict[str, Any] | None = None,
        xueqiu_hot_stock: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        extra_context: dict[str, Any] = {}
        if xueqiu_hot_stock is not None:
            extra_context["xueqiu_hot_stock"] = xueqiu_hot_stock
        else:
            extra_context["xueqiu_hot_stock_loader"] = self._load_xueqiu_hot_stock
        if quote_snapshot is not None:
            extra_context["quote_snapshot"] = quote_snapshot
        return extra_context

    def _get_realtime_market_provider(self):
        if self._realtime_market_provider is None:
            from app.services.data.realtime_market import RealtimeMarketDataProvider
            from app.services.data.sina_realtime_provider import SinaRealtimeProvider

            self._realtime_market_provider = RealtimeMarketDataProvider(
                bridge=self.bridge,
                akshare_provider=self.provider,
                baostock_factory=self._get_baostock_provider,
                sina_provider=SinaRealtimeProvider(),
            )
        return self._realtime_market_provider

    @staticmethod
    def _strategy_group_model():
        return StrategyGroup

    @staticmethod
    def _strategy_group_member_model():
        return StrategyGroupMember

    @staticmethod
    def _lot_size() -> int:
        return _LOT_SIZE

    @staticmethod
    def _utc_now() -> datetime:
        return _utc_now()

    @staticmethod
    def _counts_as_effective_order(trade: "PaperTrade | None") -> bool:
        return _counts_as_effective_order(trade)

    @staticmethod
    def _is_open_buy_order_status(status: str | None) -> bool:
        return _is_open_buy_order_status(status)

    @staticmethod
    def _is_open_sell_order_status(status: str | None) -> bool:
        return _is_open_sell_order_status(status)

    def get_open_buy_trades(
        self, session_id: int, symbol: str | None = None
    ) -> list[PaperTrade]:
        query = self.db.query(PaperTrade).filter(
            PaperTrade.session_id == session_id,
            PaperTrade.direction == "buy",
            PaperTrade.order_status.in_(sorted(_OPEN_BUY_ORDER_STATUSES)),
        )
        if symbol is not None:
            query = query.filter(PaperTrade.symbol == symbol)
        return query.order_by(PaperTrade.created_at.asc()).all()

    def get_open_buy_trade_map(self, session_id: int) -> dict[str, list[PaperTrade]]:
        trade_map: dict[str, list[PaperTrade]] = {}
        for trade in self.get_open_buy_trades(session_id):
            trade_map.setdefault(trade.symbol, []).append(trade)
        return trade_map

    def get_open_sell_trades(
        self, session_id: int, symbol: str | None = None
    ) -> list[PaperTrade]:
        query = self.db.query(PaperTrade).filter(
            PaperTrade.session_id == session_id,
            PaperTrade.direction == "sell",
            PaperTrade.order_status.in_(sorted(_OPEN_SELL_ORDER_STATUSES)),
        )
        if symbol is not None:
            query = query.filter(PaperTrade.symbol == symbol)
        return query.order_by(PaperTrade.created_at.asc()).all()

    def get_open_sell_trade_map(self, session_id: int) -> dict[str, list[PaperTrade]]:
        trade_map: dict[str, list[PaperTrade]] = {}
        for trade in self.get_open_sell_trades(session_id):
            trade_map.setdefault(trade.symbol, []).append(trade)
        return trade_map

    def find_same_day_blocking_sell_trade(
        self, session_id: int, symbol: str, trade_date: str
    ) -> PaperTrade | None:
        idempotency_prefix = make_trade_idempotency_prefix(
            session_id, trade_date, symbol
        )
        trades = (
            self.db.query(PaperTrade)
            .filter(
                PaperTrade.session_id == session_id,
                PaperTrade.symbol == symbol,
                PaperTrade.direction == "sell",
                PaperTrade.idempotency_key.like(f"{idempotency_prefix}_%"),
            )
            .order_by(PaperTrade.created_at.desc())
            .all()
        )
        for trade in trades:
            if _should_block_same_day_sell_retry(trade):
                return trade
        return None

    def predownload_minute_bars_for_session(
        self, session_id: int, trade_date: str
    ) -> None:
        """为指定会话预下载当日候选池分钟线。"""
        session = self._get_session(session_id)
        group = self._materialize_frozen_group(
            session.group_id,
            session.group_snapshot,
            session.action_policy_snapshot,
        )
        _, execution_candidates, _, _, _, _, _, _, _ = self._get_execution_candidates(
            session.group_id,
            group.selection_filters,
            trade_date=trade_date,
            prefer_snapshot=True,
            snapshot_fallback_trade_days=0,
            universe_scope=group.universe_scope,
        )
        if not execution_candidates:
            return
        self._get_baostock_provider().predownload_minute_bars(
            execution_candidates,
            trade_date,
            freq="5",
        )

    def execute_intraday(
        self,
        session_id: int,
        now_cst: datetime | None = None,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        from app.services.paper_trading_intraday import execute_intraday

        guard = _get_execution_guard("intraday", session_id)
        if not guard.try_enter():
            return {
                "trades_count": 0,
                "open_count": 0,
                "exit_count": 0,
                "skipped": True,
                "reason": "该会话已有盘中执行任务进行中",
            }
        try:
            current_session = self._get_session(session_id)
            another_active = (
                self.db.query(PaperTradingSession)
                .filter(
                    PaperTradingSession.status == "active",
                    PaperTradingSession.group_id == current_session.group_id,
                    PaperTradingSession.id != session_id,
                )
                .first()
            )
            if another_active is not None:
                raise ValueError(
                    f"当前策略组 {current_session.group_id} 已有另一 active 会话 {another_active.id}，盘中执行每个策略组仅允许单 active 会话"
                )
            return execute_intraday(self, session_id, now_cst=now_cst, force=force)
        finally:
            guard.leave()

    # ------------------------------------------------------------------
    # 会话生命周期
    # ------------------------------------------------------------------

    def create_session(
        self,
        group_id: int,
        max_loss_budget: float = 0.0,
    ) -> PaperTradingSession:
        """创建模拟交易会话。

        max_loss_budget: 最大可承受亏损额度，0 表示不限制。
        baseline_equity 和 current_cash 从掘金账户实时获取。
        """
        group = self.db.get(StrategyGroup, group_id)
        if group is None:
            raise ValueError(f"策略组 {group_id} 不存在")

        existing_active = (
            self.db.query(PaperTradingSession)
            .filter(
                PaperTradingSession.status == "active",
                PaperTradingSession.group_id == group_id,
            )
            .first()
        )
        if existing_active is not None:
            raise ValueError(
                f"当前策略组 {group_id} 已有 active 模拟交易会话 {existing_active.id}，请先暂停或关闭后再创建新的会话"
            )

        members = (
            self.db.query(StrategyGroupMember)
            .filter(
                StrategyGroupMember.group_id == group_id,
                StrategyGroupMember.enabled.is_(True),
            )
            .all()
        )
        if not members:
            raise ValueError(f"策略组 {group_id} 没有已启用的成员")
        executable_members = [
            member
            for member in members
            if (
                (meta := self.registry.get_meta(member.strategy_code)) is not None
                and meta.status == StrategyStatus.ENABLED
                and self.registry.get_instance(member.strategy_code) is not None
            )
        ]
        if not executable_members:
            raise ValueError(f"策略组 {group_id} 当前没有可执行的正式模拟盘策略")

        # 从掘金账户获取基准快照
        bridge_snap = self.bridge.get_account_snapshot()
        if bridge_snap is None:
            raise ValueError("无法连接掘金 bridge，不能创建模拟交易会话")
        baseline_equity = float(bridge_snap.get("total_equity", 0))
        current_cash = float(bridge_snap.get("available_cash", 0))
        if baseline_equity <= 0:
            raise ValueError(
                f"掘金账户总资产为 {baseline_equity}，无法创建模拟交易会话"
            )

        snapshots = self._build_run_snapshots(group, members, max_loss_budget)

        session = PaperTradingSession(
            group_id=group_id,
            status="active",
            group_snapshot=snapshots["group_snapshot"],
            strategy_fingerprints=snapshots["strategy_fingerprints"],
            provider_manifest=snapshots["provider_manifest"],
            action_policy_snapshot=snapshots["action_policy_snapshot"],
            input_manifest=snapshots["input_manifest"],
            initial_cash=baseline_equity,
            max_loss_budget=max_loss_budget,
            baseline_equity=baseline_equity,
            current_cash=current_cash,
            started_at=_utc_now(),
        )
        self.db.add(session)
        self.db.commit()
        self.db.refresh(session)
        return session

    def pause_session(self, session_id: int) -> PaperTradingSession:
        """暂停会话。只有 active 可暂停。"""
        session = self._get_session(session_id)
        if session.status != "active":
            raise ValueError(f"会话 {session_id} 当前状态为 {session.status}，无法暂停")
        session.status = "paused"
        self.db.commit()
        self.db.refresh(session)
        return session

    def resume_session(self, session_id: int) -> PaperTradingSession:
        """恢复会话。只有 paused 可恢复。"""
        session = self._get_session(session_id)
        if session.status != "paused":
            raise ValueError(f"会话 {session_id} 当前状态为 {session.status}，无法恢复")

        existing_active = (
            self.db.query(PaperTradingSession)
            .filter(
                PaperTradingSession.status == "active",
                PaperTradingSession.group_id == session.group_id,
                PaperTradingSession.id != session_id,
            )
            .first()
        )
        if existing_active is not None:
            raise ValueError(
                f"当前策略组 {session.group_id} 已有 active 模拟交易会话 {existing_active.id}，请先暂停或关闭后再恢复该会话"
            )

        session.status = "active"
        self.db.commit()
        self.db.refresh(session)
        return session

    def close_session(self, session_id: int) -> PaperTradingSession:
        """关闭会话。active/paused 可关闭。计算 total_return 和 max_drawdown。"""
        session = self._get_session(session_id)
        if session.status not in ("active", "paused"):
            raise ValueError(f"会话 {session_id} 当前状态为 {session.status}，无法关闭")

        session.status = "closed"
        session.closed_at = _utc_now()

        # 计算 total_return（基于 baseline_equity）
        baseline = session.baseline_equity
        if baseline > 0:
            # 尝试从最新快照获取总资产
            latest_snap = (
                self.db.query(PaperDailySnapshot)
                .filter(PaperDailySnapshot.session_id == session_id)
                .order_by(PaperDailySnapshot.trade_date.desc())
                .first()
            )
            if latest_snap is not None:
                session.total_return = (
                    latest_snap.portfolio_value - baseline
                ) / baseline

        # 计算 max_drawdown
        snapshots = (
            self.db.query(PaperDailySnapshot)
            .filter(PaperDailySnapshot.session_id == session_id)
            .order_by(PaperDailySnapshot.trade_date)
            .all()
        )
        if snapshots:
            peak = baseline if baseline > 0 else snapshots[0].portfolio_value
            max_dd = 0.0
            for s in snapshots:
                if s.portfolio_value > peak:
                    peak = s.portfolio_value
                dd = (peak - s.portfolio_value) / peak if peak > 0 else 0.0
                if dd > max_dd:
                    max_dd = dd
            session.max_drawdown = max_dd

        self.db.commit()
        self.db.refresh(session)
        return session

    # ------------------------------------------------------------------
    # 每日执行
    # ------------------------------------------------------------------

    def execute_daily(self, session_id: int, trade_date: str) -> dict[str, Any]:
        guard = _get_execution_guard("daily", session_id)
        if not guard.try_enter():
            return {
                "trades_count": 0,
                "skipped": True,
                "reason": "该会话已有每日执行任务进行中",
            }
        try:
            return self._execute_daily_impl(session_id, trade_date)
        finally:
            guard.leave()

    def _execute_daily_impl(self, session_id: int, trade_date: str) -> dict[str, Any]:
        """执行单日模拟交易。

        流程：
        1. 粗筛候选池
        2. 构建 FactorContext → 策略 evaluate → 聚合信号
        3. 保存 DecisionSnapshot
        4. EXIT 信号 → bridge 卖出
        5. OPEN 信号 → bridge 买入
        6. 同步 bridge 账户状态
        7. 保存 PaperDailySnapshot
        """
        existing_snapshot = (
            self.db.query(PaperDailySnapshot)
            .filter(
                PaperDailySnapshot.session_id == session_id,
                PaperDailySnapshot.trade_date == trade_date,
            )
            .first()
        )
        if existing_snapshot is not None:
            return {
                "trades_count": 0,
                "open_count": 0,
                "exit_count": 0,
                "already_executed": True,
                "snapshot": {
                    "trade_date": existing_snapshot.trade_date,
                    "portfolio_value": existing_snapshot.portfolio_value,
                    "cash": existing_snapshot.cash,
                    "daily_return": existing_snapshot.daily_return,
                },
            }

        session = self._get_session(session_id)
        if session.status != "active":
            raise ValueError(f"会话 {session_id} 当前状态为 {session.status}，无法执行")

        # 止损检查：从 bridge 获取当前总资产，判断是否超过最大亏损额度
        if session.max_loss_budget > 0 and session.baseline_equity > 0:
            bridge_equity_snap = self.bridge.get_account_snapshot()
            if bridge_equity_snap is not None:
                current_equity = float(
                    bridge_equity_snap.get("total_equity", session.baseline_equity)
                )
                loss = session.baseline_equity - current_equity
                if loss >= session.max_loss_budget:
                    session.status = "paused"
                    manifest = dict(session.input_manifest or {})
                    manifest["auto_paused_reason"] = (
                        f"止损触发: 亏损 {loss:.2f} >= 阈值 {session.max_loss_budget:.2f}"
                        f"（基准 {session.baseline_equity:.2f}, 当前 {current_equity:.2f}）"
                    )
                    session.input_manifest = manifest
                    self.db.commit()
                    self.db.refresh(session)
                    logger.warning(
                        "paper session %d auto-paused: loss=%.2f >= budget=%.2f",
                        session_id,
                        loss,
                        session.max_loss_budget,
                    )
                    return {
                        "trades_count": 0,
                        "open_count": 0,
                        "exit_count": 0,
                        "auto_paused": True,
                        "reason": manifest["auto_paused_reason"],
                    }

        group = self._materialize_frozen_group(
            session.group_id,
            session.group_snapshot,
            session.action_policy_snapshot,
        )
        members = self._materialize_frozen_members(
            session.group_id,
            (session.group_snapshot or {}).get("members", []),
        )

        # 加载策略实例
        strategies: dict[str, Any] = {}
        for member in members:
            instance = self.registry.get_instance(member.strategy_code)
            meta = self.registry.get_meta(member.strategy_code)
            if (
                instance is not None
                and meta is not None
                and meta.status == StrategyStatus.ENABLED
            ):
                strategies[member.strategy_code] = instance
        if not strategies:
            raise RuntimeError(
                f"策略组 {session.group_id} 当前没有可执行的正式模拟盘策略"
            )

        weights = {m.strategy_code: m.weight for m in members}
        params_overrides = {m.strategy_code: (m.params_override or {}) for m in members}

        # 先同步 bridge 真相源，再加载本地投影用于后续计算
        self.sync_positions(session_id)

        # 1. 候选池（粗筛 + Phase A 执行预筛）
        (
            base_candidates,
            execution_candidates,
            execution_prefilter_status,
            selection_filter_status,
            market_cap_coverage_summary,
            selection_filter_notes,
            field_contracts,
            used_snapshot_trade_date,
            stale_snapshot,
        ) = self._get_execution_candidates(
            session.group_id,
            group.selection_filters,
            trade_date=trade_date,
            prefer_snapshot=True,
            snapshot_fallback_trade_days=0,
            universe_scope=group.universe_scope,
        )

        # 2. 加载已同步的本地持仓投影
        local_positions = self._load_local_positions(session_id)
        self._update_runtime_candidate_manifest(
            session,
            base_candidate_symbols=base_candidates,
            execution_candidate_symbols=execution_candidates,
            position_symbols=list(local_positions.keys()),
            execution_prefilter_status=execution_prefilter_status,
            selection_filter_status=selection_filter_status,
            market_cap_coverage_summary=market_cap_coverage_summary,
            selection_filter_notes=selection_filter_notes,
            field_contracts=field_contracts,
            candidate_trade_date=trade_date,
            used_snapshot_trade_date=used_snapshot_trade_date,
            stale_snapshot=stale_snapshot,
        )
        if not used_snapshot_trade_date:
            snapshot_written = self._upsert_group_candidate_snapshot(
                group_id=session.group_id,
                trade_date=trade_date,
                selection_filter_hash=build_selection_filter_hash(
                    group.selection_filters, universe_scope=group.universe_scope
                ),
                base_candidate_symbols=base_candidates,
                execution_candidate_symbols=execution_candidates,
                position_symbols=list(local_positions.keys()),
                execution_prefilter_status=execution_prefilter_status,
                selection_filter_status=selection_filter_status,
                market_cap_coverage_summary=market_cap_coverage_summary,
                selection_filter_notes=selection_filter_notes,
                field_contracts=field_contracts,
            )
            if not snapshot_written:
                manifest = dict(session.input_manifest or {})
                notes = list(manifest.get("selection_filter_notes") or [])
                notes.append(
                    "snapshot_fingerprint_conflict：同日已存在不同候选配置指纹快照，本次实时候选未覆盖快照。"
                )
                manifest["selection_filter_notes"] = notes
                manifest["snapshot_fingerprint_conflict"] = True
                session.input_manifest = manifest

        # 准备数据
        from datetime import date as date_type

        td = date_type.fromisoformat(trade_date)
        lookback_start = (td - timedelta(days=60)).isoformat()

        # ------------------------------------------------------------------
        # 预加载当日市场级数据（与回测服务对齐）
        # ------------------------------------------------------------------
        day_events: list[Any] = []
        day_event_scores: dict[str, Any] = {}
        day_northbound: dict[str, float] = {}
        day_dragon_tiger: list[dict[str, Any]] = []

        # 事件数据 + LLM 评分
        ep = self._get_event_provider()
        try:
            market_events_result = ep.fetch_market_events(trade_date, page_size=50)
            if market_events_result.available and market_events_result.data:
                day_events = market_events_result.data
                day_event_scores = ep.score_events(
                    day_events,
                    context_type="paper_trading",
                    context_id=session.id,
                    use_business_context=False,
                )
        except Exception:
            logger.debug(
                "模拟盘事件数据加载失败 | trade_date=%s", trade_date, exc_info=True
            )

        # 预构建 symbol → events / event_scores 索引
        events_by_symbol: dict[str, list[Any]] = {}
        for e in day_events:
            sym = getattr(e, "symbol", "")
            events_by_symbol.setdefault(sym, []).append(e)
        scores_by_symbol: dict[str, dict[str, Any]] = {}
        for fp, score in day_event_scores.items():
            sym = getattr(score, "symbol", "")
            scores_by_symbol.setdefault(sym, {})[fp] = score

        # 北向资金标的级
        try:
            nb_result = self.provider.get_northbound_stock_statistics(trade_date)
            if nb_result.available and nb_result.data:
                day_northbound = nb_result.data
        except Exception:
            logger.debug(
                "模拟盘北向资金加载失败 | trade_date=%s", trade_date, exc_info=True
            )

        # 龙虎榜
        try:
            dt_result = self.provider.get_dragon_tiger_standardized(trade_date)
            if dt_result.available and dt_result.data:
                day_dragon_tiger = dt_result.data
        except Exception:
            logger.debug(
                "模拟盘龙虎榜加载失败 | trade_date=%s", trade_date, exc_info=True
            )

        # 行业板块映射 + 板块统计
        requirements = resolve_strategy_data_requirements(
            self.registry, strategies.keys()
        )
        need_sector = requirements.need_sector_data
        industry_map: dict[str, Any] | None = None
        ths_sector_map: dict[str, Any] | None = None
        day_sector_stats: dict[str, dict[str, Any]] | None = None
        day_ths_sector_stats: dict[str, dict[str, Any]] | None = None
        if need_sector:
            try:
                board_result = self.provider.get_industry_board_map()
                if board_result.available and board_result.data:
                    industry_map = board_result.data
            except Exception:
                logger.debug("模拟盘行业板块映射加载失败", exc_info=True)
            try:
                ths_result = self.provider.get_ths_sector_map()
                if ths_result.available and ths_result.data:
                    ths_sector_map = ths_result.data
            except Exception:
                logger.debug(
                    "模拟盘 THS 板块映射加载失败，自动回退 BaoStock 行业", exc_info=True
                )

        # 板块统计预计算（需要候选股当日涨跌幅）
        if need_sector and industry_map is not None:
            day_sector_stats = self._compute_sector_stats_simple(
                industry_map=industry_map,
                day_northbound=day_northbound,
                day_dragon_tiger=day_dragon_tiger,
            )
        if need_sector and ths_sector_map is not None:
            day_ths_sector_stats = self._compute_sector_stats_simple(
                industry_map={
                    "industry_to_symbols": ths_sector_map.get("sector_to_symbols", {}),
                },
                day_northbound=day_northbound,
                day_dragon_tiger=day_dragon_tiger,
            )

        need_minute = requirements.need_minute_bars
        daily_bars_cache: dict[str, Any] = {}
        day_xueqiu_hot_stock: dict[str, Any] | None = None
        xueqiu_hot_result = self._load_xueqiu_hot_stock()
        if xueqiu_hot_result.available and isinstance(xueqiu_hot_result.data, dict):
            day_xueqiu_hot_stock = xueqiu_hot_result.data
        runtime_candidates = list(
            dict.fromkeys([*local_positions.keys(), *execution_candidates])
        )
        for symbol in runtime_candidates:
            daily_result = self.provider.get_daily_bars(
                symbol, lookback_start, trade_date
            )
            if not daily_result.available or daily_result.data is None:
                continue
            daily_bars = daily_result.data
            if daily_bars.empty:
                continue
            daily_bars_cache[symbol] = daily_bars

        open_signals: list[tuple[str, float, str]] = []
        add_signals: list[tuple[str, float, str]] = []
        reduce_signals: set[str] = set()
        exit_signals: set[str] = set()

        # 3. 逐候选股评估
        for symbol in runtime_candidates:
            daily_bars = daily_bars_cache.get(symbol)
            if daily_bars is None:
                continue

            # 按标的过滤事件和评分
            symbol_events = events_by_symbol.get(symbol, [])
            symbol_event_scores = scores_by_symbol.get(symbol, {})
            symbol_events, symbol_event_scores = ep.build_symbol_event_view(
                symbol=symbol,
                trade_date=trade_date,
                base_events=symbol_events,
                base_scores=symbol_event_scores,
                context_type="paper_trading",
                context_id=session.id,
            )
            northbound_data = day_northbound.get(symbol)

            # 分钟线按需加载
            minute_bars = None
            if need_minute:
                try:
                    bp = self._get_baostock_provider()
                    mb_result = bp.get_minute_bars(symbol, trade_date, freq="5")
                    if mb_result.available and mb_result.data is not None:
                        minute_bars = mb_result.data
                except Exception:
                    pass

            # 板块数据
            sector_data = resolve_symbol_sector_data(
                symbol=symbol,
                baostock_map=industry_map,
                baostock_stats=day_sector_stats,
                ths_sector_map=ths_sector_map,
                ths_sector_stats=day_ths_sector_stats,
            )

            try:
                evaluation = evaluate_symbol_strategies(
                    symbol=symbol,
                    trade_date=trade_date,
                    daily_bars=daily_bars,
                    minute_bars=minute_bars,
                    northbound=northbound_data,
                    dragon_tiger=day_dragon_tiger,
                    events=symbol_events,
                    event_scores=symbol_event_scores,
                    sector_data=sector_data,
                    extra_context=self._build_strategy_extra_context(
                        symbol,
                        xueqiu_hot_stock=day_xueqiu_hot_stock,
                    ),
                    strategies=strategies,
                    registry=self.registry,
                    params_overrides=params_overrides,
                    weights=weights,
                    signal_threshold=group.signal_threshold,
                    avoid_policy=group.avoid_policy,
                    weight_mode=group.weight_mode,
                    action_policy=group.action_policy or {},
                    has_position=(
                        symbol in local_positions
                        and local_positions[symbol].quantity > 0
                    ),
                    logger=logger,
                )
            except Exception:
                logger.error(
                    "evaluate_symbol_strategies failed: symbol=%s trade_date=%s",
                    symbol,
                    trade_date,
                    exc_info=True,
                )
                continue
            factor_cache = evaluation.factor_cache
            hunt_results = evaluation.hunt_results
            aggregated = evaluation.aggregated

            # DecisionSnapshot
            decision_time = trade_datetime_cst(trade_date, 15, 0, 0)
            snap = (
                self.db.query(DecisionSnapshot)
                .filter(
                    DecisionSnapshot.context_type == "paper_trading",
                    DecisionSnapshot.context_id == session.id,
                    DecisionSnapshot.symbol == symbol,
                    DecisionSnapshot.decision_time == decision_time,
                )
                .first()
            )
            if snap is None:
                snap = DecisionSnapshot(
                    context_type="paper_trading",
                    context_id=session.id,
                    symbol=symbol,
                    decision_time=decision_time,
                )
                self.db.add(snap)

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

            # 持久化因子快照：将本次评估中缓存的因子值写入 extra.factor_snapshot
            _factor_snapshot: dict[str, Any] = {}
            for _fn, _fr in factor_cache.items():
                if _fr.status.value == "ok" and _fr.value is not None:
                    try:
                        # 确保值可 JSON 序列化
                        if isinstance(_fr.value, (int, float, bool, str)):
                            _factor_snapshot[_fn] = _fr.value
                        else:
                            _factor_snapshot[_fn] = str(_fr.value)
                    except Exception:
                        pass
            if _factor_snapshot:
                snap.extra = {**aggregated.detail, "factor_snapshot": _factor_snapshot}

            trigger_code = str(aggregated.detail.get("top_hunt_code", ""))

            if aggregated.verdict == ActionVerdict.OPEN:
                open_signals.append(
                    (symbol, aggregated.hunt_score or 0.0, trigger_code)
                )

            if aggregated.verdict == ActionVerdict.ADD:
                add_signals.append((symbol, aggregated.hunt_score or 0.0, trigger_code))

            if symbol in local_positions and aggregated.verdict == ActionVerdict.EXIT:
                exit_signals.add(symbol)

            if symbol in local_positions and aggregated.verdict == ActionVerdict.REDUCE:
                reduce_signals.add(symbol)

        self.db.commit()

        # 3.5 time_stop_days 超时止损
        time_stop_holding_days: dict[str, int] = {}
        time_stop_days = int((group.action_policy or {}).get("time_stop_days", 0))
        if time_stop_days > 0:
            time_stop_exits = self._detect_time_stop_exits(
                session.id, local_positions, trade_date, time_stop_days
            )
            for sym, holding_days in time_stop_exits.items():
                if sym not in exit_signals:
                    exit_signals.add(sym)
                time_stop_holding_days[sym] = holding_days

        # 4. 执行卖出
        exit_count = 0
        for symbol in list(exit_signals):
            pos = local_positions.get(symbol)
            if pos is None or pos.quantity <= 0:
                continue
            sellable_summary = analyze_sellable_quantity_from_trade_log(
                self, session.id, symbol, pos.quantity, trade_date
            )
            sellable_qty = int(sellable_summary["sellable_qty"] or 0)
            if sellable_qty <= 0:
                if symbol in time_stop_holding_days:
                    logger.info(
                        "time_stop detected but no sellable quantity: session=%s symbol=%s trade_date=%s holding_days=%s threshold=%s position_qty=%s sellable_qty=%s reason=%s bought_today=%s sold_today=%s open_sell_frozen=%s uncertain_sell_frozen=%s",
                        session.id,
                        symbol,
                        trade_date,
                        time_stop_holding_days[symbol],
                        time_stop_days,
                        pos.quantity,
                        sellable_qty,
                        sellable_summary.get("reason"),
                        sellable_summary.get("bought_today"),
                        sellable_summary.get("sold_today"),
                        sellable_summary.get("open_sell_frozen"),
                        sellable_summary.get("uncertain_sell_frozen"),
                    )
                continue
            prev_close = self._get_prev_close(symbol, trade_date)
            trigger = "time_stop" if symbol in time_stop_holding_days else "exit_signal"
            if symbol in time_stop_holding_days:
                logger.info(
                    "time_stop: session=%s symbol=%s trade_date=%s holding_days=%s >= %s sellable_qty=%s, 准备退出",
                    session.id,
                    symbol,
                    trade_date,
                    time_stop_holding_days[symbol],
                    time_stop_days,
                    sellable_qty,
                )
            trade = self._place_sell_order(
                session=session,
                symbol=symbol,
                quantity=sellable_qty,
                trade_date=trade_date,
                trigger_code=trigger,
                prev_close=prev_close,
                slot_label=trigger,
            )
            if trade is not None and _counts_as_effective_order(trade):
                exit_count += 1
                self._link_decision_snapshot_to_trade(session.id, trade, trade_date)

        reduce_fraction = float((group.action_policy or {}).get("reduce_fraction", 0.5))
        for symbol in list(reduce_signals):
            pos = local_positions.get(symbol)
            if pos is None or pos.quantity <= 0:
                continue
            reduce_qty = int(pos.quantity * reduce_fraction / _LOT_SIZE) * _LOT_SIZE
            if reduce_qty <= 0:
                continue
            sellable_qty = estimate_sellable_quantity_from_trade_log(
                self, session.id, symbol, pos.quantity, trade_date
            )
            sellable_qty = min(sellable_qty, reduce_qty)
            if sellable_qty <= 0:
                continue
            prev_close = self._get_prev_close(symbol, trade_date)
            trade = self._place_sell_order(
                session=session,
                symbol=symbol,
                quantity=sellable_qty,
                trade_date=trade_date,
                trigger_code="reduce_signal",
                prev_close=prev_close,
                slot_label="reduce_signal",
            )
            if trade is not None and _counts_as_effective_order(trade):
                exit_count += 1
                self._link_decision_snapshot_to_trade(session.id, trade, trade_date)

        # 5. 执行买入/加仓（按分数排序）
        add_signals.sort(key=lambda x: x[1], reverse=True)
        open_signals.sort(key=lambda x: x[1], reverse=True)
        open_count = 0

        # 获取可用资金（从 bridge 或本地）
        bridge_snap = self.bridge.get_account_snapshot()
        available_cash = session.current_cash
        if bridge_snap is not None:
            available_cash = float(bridge_snap.get("available_cash", available_cash))
        active_positions = sum(1 for p in local_positions.values() if p.quantity > 0)
        open_buy_trade_map = self.get_open_buy_trade_map(session.id)

        def _calc_buy_qty(symbol: str, price: float) -> int:
            portfolio_value = available_cash + sum(
                (p.market_value or p.quantity * (p.avg_cost or 0))
                for p in local_positions.values()
                if p.quantity > 0
            )
            max_invest = group.max_position_pct * portfolio_value
            reserved_cash = compute_reserved_cash(group.risk_budget, portfolio_value)
            current_position_value = 0.0
            if symbol in local_positions and local_positions[symbol].quantity > 0:
                current_position_value = local_positions[symbol].quantity * price
            remaining_invest = max(0.0, max_invest - current_position_value)
            max_by_pct = int(remaining_invest / price / _LOT_SIZE) * _LOT_SIZE
            spendable_cash = max(0.0, available_cash - reserved_cash)
            max_by_cash = int(spendable_cash / price / _LOT_SIZE) * _LOT_SIZE
            return min(max_by_pct, max_by_cash)

        for symbol, _hunt_score, trigger_code in add_signals:
            if symbol not in local_positions or local_positions[symbol].quantity <= 0:
                continue
            if open_buy_trade_map.get(symbol):
                continue
            if self._is_symbol_in_entry_cooldown(session.id, symbol, trade_date, group):
                continue
            price = self._get_close_price(symbol, trade_date)
            if price is None or price <= 0:
                continue
            prev_close = self._get_prev_close(symbol, trade_date)
            qty = _calc_buy_qty(symbol, price)
            if qty <= 0:
                continue

            trade = self._place_buy_order(
                session=session,
                symbol=symbol,
                quantity=qty,
                price=price,
                trade_date=trade_date,
                trigger_code=trigger_code,
                prev_close=prev_close,
                slot_label=trigger_code,
            )
            if trade is not None and _counts_as_effective_order(trade):
                open_count += 1
                available_cash -= qty * price
                if self._is_open_buy_order_status(trade.order_status):
                    open_buy_trade_map.setdefault(symbol, []).append(trade)
                self._link_decision_snapshot_to_trade(session.id, trade, trade_date)

        for symbol, _hunt_score, trigger_code in open_signals:
            if symbol in local_positions and local_positions[symbol].quantity > 0:
                continue

            if open_buy_trade_map.get(symbol):
                continue

            if self._is_symbol_in_entry_cooldown(session.id, symbol, trade_date, group):
                continue

            if active_positions >= group.max_positions:
                break

            price = self._get_close_price(symbol, trade_date)
            if price is None or price <= 0:
                continue

            prev_close = self._get_prev_close(symbol, trade_date)
            qty = _calc_buy_qty(symbol, price)
            if qty <= 0:
                continue

            trade = self._place_buy_order(
                session=session,
                symbol=symbol,
                quantity=qty,
                price=price,
                trade_date=trade_date,
                trigger_code=trigger_code,
                prev_close=prev_close,
                slot_label=trigger_code,
            )
            if trade is not None and _counts_as_effective_order(trade):
                open_count += 1
                available_cash -= qty * price  # 粗估扣减
                active_positions += 1
                if self._is_open_buy_order_status(trade.order_status):
                    open_buy_trade_map.setdefault(symbol, []).append(trade)
                self._link_decision_snapshot_to_trade(session.id, trade, trade_date)

        # 6. 同步 bridge 账户状态
        self.sync_positions(session_id)
        self.reconcile_orders(session_id)

        # 7. 保存 PaperDailySnapshot
        snapshot_data = self._create_daily_snapshot(session, trade_date)

        # 写入 trade_date 对应的收盘时间（15:00 CST → UTC），而非当前墙钟时间
        # 这确保 last_daily_executed_at 语义上代表"已执行到的最新交易日"
        _trade_dt = datetime.strptime(trade_date, "%Y-%m-%d").replace(
            hour=15, minute=0, tzinfo=ZoneInfo("Asia/Shanghai")
        )
        session.last_daily_executed_at = _trade_dt.astimezone(timezone.utc)
        self.db.commit()

        return {
            "trades_count": exit_count + open_count,
            "open_count": open_count,
            "exit_count": exit_count,
            "snapshot": snapshot_data,
        }

    # ------------------------------------------------------------------
    # 持仓同步
    # ------------------------------------------------------------------

    def sync_positions(self, session_id: int) -> list[dict[str, Any]]:
        """从 bridge 同步持仓状态到本地 PaperPosition。"""
        session = self._get_session(session_id)
        bridge_snap = self.bridge.get_account_snapshot()

        result = []

        if bridge_snap is not None:
            normalized_account = normalize_bridge_account_snapshot(bridge_snap)
            session.current_cash = float(
                normalized_account.get("available_cash", session.current_cash)
            )
            session.metrics_json = {
                **(session.metrics_json or {}),
                "terminal_account": {
                    "total_assets": normalized_account.get("total_assets"),
                    "available_cash": normalized_account.get("available_cash"),
                    "holding_market_value": normalized_account.get(
                        "holding_market_value"
                    ),
                    "floating_pnl": normalized_account.get("floating_pnl"),
                    "position_count": normalized_account.get("position_count"),
                    "synced_at": _utc_now().isoformat(),
                },
            }

            bridge_positions = normalized_account.get("positions", [])
            seen_symbols: set[str] = set()

            for bp in bridge_positions:
                symbol = str(bp.get("symbol", "")).strip()
                if not symbol:
                    continue
                seen_symbols.add(symbol)

                qty = int(float(bp.get("quantity") or 0))
                avg_cost = float(bp.get("avg_cost") or 0.0)
                market_value = float(bp.get("market_value") or 0.0)
                unrealized_pnl = float(bp.get("unrealized_pnl") or 0.0)

                pos = (
                    self.db.query(PaperPosition)
                    .filter(
                        PaperPosition.session_id == session_id,
                        PaperPosition.symbol == symbol,
                    )
                    .first()
                )
                if pos is None:
                    pos = PaperPosition(
                        session_id=session_id,
                        symbol=symbol,
                        quantity=qty,
                        avg_cost=avg_cost,
                        market_value=market_value,
                        unrealized_pnl=unrealized_pnl,
                    )
                    self.db.add(pos)
                else:
                    pos.quantity = qty
                    pos.avg_cost = avg_cost
                    pos.market_value = market_value
                    pos.unrealized_pnl = unrealized_pnl

                result.append(
                    {
                        "symbol": symbol,
                        "quantity": qty,
                        "avg_cost": avg_cost,
                        "market_value": market_value,
                    }
                )

            # 清零 bridge 不再持有的本地持仓
            local_all = (
                self.db.query(PaperPosition)
                .filter(PaperPosition.session_id == session_id)
                .all()
            )
            for lp in local_all:
                if lp.symbol not in seen_symbols and lp.quantity > 0:
                    lp.quantity = 0
                    lp.market_value = 0.0
                    lp.unrealized_pnl = 0.0

        self.db.commit()
        self.db.refresh(session)
        return result

    # ------------------------------------------------------------------
    # 订单对账
    # ------------------------------------------------------------------

    def reconcile_orders(self, session_id: int) -> list[dict[str, Any]]:
        """检查未终态订单，从 bridge 查询最新状态并更新。"""
        self._get_session(session_id)  # 校验存在

        pending_trades = (
            self.db.query(PaperTrade)
            .filter(
                PaperTrade.session_id == session_id,
                PaperTrade.order_status.in_(sorted(_RECONCILABLE_ORDER_STATUSES)),
            )
            .all()
        )

        updated = []
        recovered_trade_ids: set[int] = set()
        for trade in pending_trades:
            order_info = None
            if trade.bridge_order_id:
                order_info = self.bridge.get_order(trade.bridge_order_id)
            else:
                extra = trade.extra.copy() if isinstance(trade.extra, dict) else {}
                client_order_id = str(
                    extra.get("client_order_id") or trade.idempotency_key or ""
                ).strip()
                if client_order_id:
                    order_info = self.bridge.get_order_by_client_order_id(
                        client_order_id
                    )
                    if order_info is not None:
                        provider_order_id = str(
                            order_info.get("provider_order_id") or ""
                        ).strip()
                        if provider_order_id:
                            trade.bridge_order_id = provider_order_id
                            recovered_trade_ids.add(trade.id)
                            updated.append(
                                {
                                    "trade_id": trade.id,
                                    "bridge_order_id": provider_order_id,
                                    "old_status": trade.order_status,
                                    "new_status": trade.order_status,
                                    "filled_quantity": int(trade.filled_quantity or 0),
                                }
                            )
            if order_info is None:
                extra = trade.extra.copy() if isinstance(trade.extra, dict) else {}
                miss_count = (
                    _coerce_positive_int(extra.get(_RECONCILE_MISSING_ORDER_COUNT_KEY))
                    + 1
                )
                now = _utc_now()
                extra[_RECONCILE_MISSING_ORDER_COUNT_KEY] = miss_count
                extra[_RECONCILE_MISSING_ORDER_LAST_AT_KEY] = now.isoformat()

                submitted_at = trade.submitted_at or trade.created_at or now
                order_age = now - submitted_at
                filled_qty = int(trade.filled_quantity or 0)
                can_auto_close = (
                    miss_count >= _RECONCILE_MISSING_ORDER_THRESHOLD
                    and order_age >= _RECONCILE_MISSING_ORDER_MIN_AGE
                ) or _should_auto_close_missing_uncertain_trade(
                    trade, miss_count, order_age
                )
                if can_auto_close:
                    old_status = trade.order_status
                    if filled_qty > 0:
                        trade.order_status = "partially_cancelled"
                    else:
                        trade.order_status = "cancelled"
                    if filled_qty > 0 and trade.filled_at is None:
                        trade.filled_at = now
                    extra[_RECONCILE_MISSING_ORDER_AUTO_CLOSED_AT_KEY] = now.isoformat()
                    extra[_RECONCILE_MISSING_ORDER_REASON_KEY] = (
                        f"bridge order missing after {miss_count} reconciles"
                    )
                    logger.warning(
                        "auto-closing stale missing bridge order: trade_id=%s bridge_order_id=%s status=%s miss_count=%s age_seconds=%s",
                        trade.id,
                        trade.bridge_order_id,
                        trade.order_status,
                        miss_count,
                        round(order_age.total_seconds(), 1),
                    )
                    updated.append(
                        {
                            "trade_id": trade.id,
                            "bridge_order_id": trade.bridge_order_id,
                            "old_status": old_status,
                            "new_status": trade.order_status,
                            "filled_quantity": filled_qty,
                        }
                    )
                elif _is_submission_uncertain_trade(trade):
                    extra["reconcile_submission_unknown_last_at"] = now.isoformat()
                trade.extra = extra
                continue

            extra = trade.extra.copy() if isinstance(trade.extra, dict) else {}
            if any(
                key in extra
                for key in (
                    _RECONCILE_MISSING_ORDER_COUNT_KEY,
                    _RECONCILE_MISSING_ORDER_LAST_AT_KEY,
                )
            ):
                extra.pop(_RECONCILE_MISSING_ORDER_COUNT_KEY, None)
                extra.pop(_RECONCILE_MISSING_ORDER_LAST_AT_KEY, None)
                trade.extra = extra

            new_status = str(order_info.get("order_status", trade.order_status))
            filled_qty = int(order_info.get("filled_quantity", trade.filled_quantity))
            avg_price = order_info.get("avg_fill_price")
            now = _utc_now()
            submitted_at = trade.submitted_at or trade.created_at or now
            order_age = now - submitted_at

            old_status = trade.order_status
            changed = False
            if new_status == "pending_cancel":
                pending_cancel_first_seen_at = _parse_optional_datetime(
                    extra.get(_RECONCILE_PENDING_CANCEL_FIRST_SEEN_AT_KEY)
                )
                if (
                    pending_cancel_first_seen_at is not None
                    and now.tzinfo is None
                    and pending_cancel_first_seen_at.tzinfo is not None
                ):
                    pending_cancel_first_seen_at = pending_cancel_first_seen_at.replace(
                        tzinfo=None
                    )
                if (
                    old_status != "pending_cancel"
                    or pending_cancel_first_seen_at is None
                ):
                    pending_cancel_first_seen_at = now
                extra[_RECONCILE_PENDING_CANCEL_FIRST_SEEN_AT_KEY] = (
                    pending_cancel_first_seen_at.isoformat()
                )
                extra[_RECONCILE_PENDING_CANCEL_LAST_AT_KEY] = now.isoformat()
                pending_cancel_age = now - pending_cancel_first_seen_at
                if pending_cancel_age >= _RECONCILE_PENDING_CANCEL_MIN_AGE:
                    if filled_qty > 0:
                        trade.order_status = "partially_cancelled"
                    else:
                        trade.order_status = "cancelled"
                    extra[_RECONCILE_PENDING_CANCEL_AUTO_CLOSED_AT_KEY] = (
                        now.isoformat()
                    )
                    extra[_RECONCILE_PENDING_CANCEL_REASON_KEY] = (
                        f"bridge pending_cancel stale for {round(pending_cancel_age.total_seconds(), 1)}s"
                    )
                    new_status = trade.order_status
                    changed = True
            if new_status != trade.order_status:
                trade.order_status = new_status
                changed = True
            if filled_qty != trade.filled_quantity:
                trade.filled_quantity = filled_qty
                changed = True
            if avg_price is not None and avg_price != trade.filled_price:
                trade.filled_price = float(avg_price)
                changed = True
            reconciled_extra = {
                **extra,
                "error_code": order_info.get("error_code"),
                "ord_rej_reason": order_info.get("ord_rej_reason"),
                "ord_rej_reason_detail": order_info.get("ord_rej_reason_detail"),
                "order_status": new_status,
                "raw_error_message": order_info.get("error") or order_info.get("note"),
            }
            if new_status == "rejected":
                reconciled_extra["submission_status"] = "broker_rejected"
                reconciled_extra["rejection_reason"] = (
                    order_info.get("error")
                    or order_info.get("ord_rej_reason_detail")
                    or order_info.get("ord_rej_reason")
                    or order_info.get("note")
                )
            rejection_category, recommended_action = classify_trade_submission_result(
                reconciled_extra,
                price_rejected=False,
            )
            reconciled_extra["rejection_category"] = rejection_category
            reconciled_extra["recommended_action"] = recommended_action
            if reconciled_extra != extra:
                trade.extra = reconciled_extra
                changed = True
            if self._maybe_cancel_stale_open_buy(trade):
                new_status = trade.order_status
                changed = True
            if new_status in _TERMINAL_STATUSES and trade.filled_at is None:
                trade.filled_at = _utc_now()
                changed = True

            prev_gross_pnl = trade.gross_pnl
            prev_net_pnl = trade.net_pnl
            self._apply_trade_pnl_if_possible(trade)
            if trade.gross_pnl != prev_gross_pnl or trade.net_pnl != prev_net_pnl:
                changed = True

            if changed:
                if trade.id in recovered_trade_ids:
                    updated = [
                        item for item in updated if item.get("trade_id") != trade.id
                    ]
                updated.append(
                    {
                        "trade_id": trade.id,
                        "bridge_order_id": trade.bridge_order_id,
                        "old_status": old_status,
                        "new_status": new_status,
                        "filled_quantity": filled_qty,
                    }
                )

        self.db.commit()
        return updated

    def _apply_trade_pnl_if_possible(self, trade: PaperTrade) -> None:
        gross_pnl, net_pnl = derive_trade_pnl_from_snapshot(trade)
        trade.gross_pnl = gross_pnl
        trade.net_pnl = net_pnl

    def _maybe_cancel_stale_open_buy(self, trade: PaperTrade) -> bool:
        if (
            trade.direction != "buy"
            or not trade.bridge_order_id
            or not self._is_open_buy_order_status(trade.order_status)
        ):
            return False

        remaining_qty = max(
            0, int(trade.quantity or 0) - int(trade.filled_quantity or 0)
        )
        if remaining_qty <= 0:
            return False

        now = _utc_now()
        submitted_at = trade.submitted_at or trade.created_at or now
        order_age = now - submitted_at
        if order_age < _OPEN_BUY_CANCEL_MIN_AGE:
            return False

        old_status = trade.order_status
        old_extra = trade.extra if isinstance(trade.extra, dict) else {}
        extra = old_extra.copy()
        last_attempt_at = _parse_optional_datetime(
            extra.get(_OPEN_BUY_CANCEL_LAST_ATTEMPT_AT_KEY)
        )
        if (
            last_attempt_at is not None
            and now - last_attempt_at < _OPEN_BUY_CANCEL_RETRY_COOLDOWN
        ):
            return False

        cancel_resp = self.bridge.cancel_order(trade.bridge_order_id)
        cancel_submission_status = _to_normalized_text(
            cancel_resp.get("submission_status")
        )
        extra[_OPEN_BUY_CANCEL_LAST_ATTEMPT_AT_KEY] = now.isoformat()
        extra[_OPEN_BUY_CANCEL_REASON_KEY] = "stale_open_buy_order"
        extra[_OPEN_BUY_CANCEL_SUBMISSION_STATUS_KEY] = (
            cancel_submission_status or "unknown"
        )
        extra[_OPEN_BUY_CANCEL_ERROR_KEY] = cancel_resp.get("error") or cancel_resp.get(
            "message"
        )
        extra[_OPEN_BUY_CANCEL_ERROR_CODE_KEY] = cancel_resp.get("error_code")

        if cancel_submission_status == "accepted":
            trade.order_status = str(
                cancel_resp.get("order_status") or "pending_cancel"
            )
            extra[_OPEN_BUY_CANCEL_REQUESTED_AT_KEY] = now.isoformat()
            logger.warning(
                "requested cancel for stale open buy order: trade_id=%s bridge_order_id=%s symbol=%s age_seconds=%s remaining_qty=%s status=%s",
                trade.id,
                trade.bridge_order_id,
                trade.symbol,
                round(order_age.total_seconds(), 1),
                remaining_qty,
                trade.order_status,
            )
        elif cancel_submission_status == "unsupported":
            logger.warning(
                "bridge cancel unsupported for stale open buy order: trade_id=%s bridge_order_id=%s symbol=%s age_seconds=%s",
                trade.id,
                trade.bridge_order_id,
                trade.symbol,
                round(order_age.total_seconds(), 1),
            )
        else:
            logger.warning(
                "bridge cancel failed for stale open buy order: trade_id=%s bridge_order_id=%s symbol=%s age_seconds=%s submission_status=%s error=%s",
                trade.id,
                trade.bridge_order_id,
                trade.symbol,
                round(order_age.total_seconds(), 1),
                cancel_submission_status or "unknown",
                cancel_resp.get("error") or cancel_resp.get("message"),
            )

        if extra.get("order_status") != trade.order_status:
            extra["order_status"] = trade.order_status
        if extra != old_extra:
            trade.extra = extra
        return trade.order_status != old_status or extra != old_extra

    # ------------------------------------------------------------------
    # 内部方法
    # ------------------------------------------------------------------

    def _get_session(self, session_id: int) -> PaperTradingSession:
        session = self.db.get(PaperTradingSession, session_id)
        if session is None:
            raise ValueError(f"模拟交易会话 {session_id} 不存在")
        return session

    def _build_run_snapshots(
        self,
        group: StrategyGroup,
        members: list[StrategyGroupMember],
        max_loss_budget: float,
    ) -> dict[str, Any]:
        """构建五类运行快照。"""
        group_snapshot, strategy_fingerprints = build_group_snapshot(
            group=group,
            members=members,
            registry=self.registry,
        )

        provider_manifest = {
            "akshare": "active",
            "baostock": "active",
            "cninfo": "active",
            "event_provider": "active",
            "itick": "unavailable",
            "pytdx": "active" if settings.pytdx_enabled else "disabled",
        }
        action_policy_snapshot = group.action_policy or {}
        input_manifest = {
            "max_loss_budget": max_loss_budget,
            "group_id": group.id,
            "mode": "paper_trading",
            "intraday_enabled": settings.paper_trading_intraday_enabled,
            "contract_violation_audit_matrix": summarize_contract_violation_audit_matrix(
                []
            ),
        }

        return {
            "group_snapshot": group_snapshot,
            "strategy_fingerprints": strategy_fingerprints,
            "provider_manifest": provider_manifest,
            "action_policy_snapshot": action_policy_snapshot,
            "input_manifest": input_manifest,
        }

    def _get_coarse_candidates(
        self,
        selection_filters: dict[str, Any] | None = None,
        *,
        trade_date: str | None = None,
    ) -> tuple[list[str], str, dict[str, Any], list[str], list[dict[str, Any]]]:
        """粗筛候选池（与 BacktestEngine 相同逻辑）。"""
        result = self.provider.get_stock_list()
        if not result.available or result.data is None:
            detail = (
                result.error_message
                or result.degrade_reason
                or "A 股列表 provider 不可用"
            )
            raise RuntimeError(
                f"模拟盘候选池加载失败 | provider_status={result.status.value} | detail={detail}"
            )

        selection_trade_dates = self._load_selection_trade_dates(
            selection_filters,
            trade_date=trade_date,
        )
        selection_resolution = resolve_selection_filters_with_contracts(
            result.data,
            selection_filters,
            db=self.db,
            trade_dates=selection_trade_dates,
            trade_date=trade_date,
        )
        candidates = filter_coarse_candidates(
            result.data,
            selection_filters=selection_resolution.effective_filters,
            trade_date=trade_date,
            default_limit=_PAPER_TRADING_FULL_UNIVERSE_LIMIT,
            candidate_scores=self._get_xueqiu_candidate_scores(selection_filters),
        )
        return (
            candidates,
            selection_resolution.status,
            dict(selection_resolution.market_cap_coverage_summary),
            list(selection_resolution.notes),
            list(selection_resolution.field_contracts),
        )

    def _load_selection_trade_dates(
        self,
        selection_filters: dict[str, Any] | None,
        *,
        trade_date: str | None,
    ) -> list[str] | None:
        threshold_raw = (selection_filters or {}).get("exclude_new_listing_days_lt")
        if threshold_raw in (None, "", False):
            return None
        try:
            threshold = int(threshold_raw)
        except (TypeError, ValueError):
            return None
        if threshold <= 0:
            return None

        end_date = (trade_date or "")[:10] or datetime.now(
            ZoneInfo("Asia/Shanghai")
        ).date().isoformat()
        start_date = build_trade_calendar_window_start(end_date, threshold)
        result = self.provider.get_trade_calendar(start_date, end_date)
        if not result.available or not result.data:
            return None
        return [str(item)[:10] for item in result.data if str(item).strip()]

    def _get_execution_candidates(
        self,
        group_id: int,
        selection_filters: dict[str, Any] | None = None,
        *,
        trade_date: str | None = None,
        prefer_snapshot: bool = False,
        snapshot_fallback_trade_days: int = 3,
        snapshot_only: bool = False,
        universe_scope: str | None = None,
    ) -> tuple[
        list[str],
        list[str],
        str,
        str,
        dict[str, Any],
        list[str],
        list[dict[str, Any]],
        str | None,
        bool,
    ]:
        selection_filter_hash = build_selection_filter_hash(
            selection_filters, universe_scope=universe_scope
        )
        if prefer_snapshot:
            snapshot = self._get_recent_group_candidate_snapshot(
                group_id,
                trade_date=trade_date,
                fallback_trade_days=snapshot_fallback_trade_days,
                selection_filter_hash=selection_filter_hash,
            )
            if snapshot is not None:
                return self._build_execution_candidates_from_snapshot(
                    snapshot, requested_trade_date=trade_date
                )
            if snapshot_only:
                requested_trade_date = (trade_date or "")[:10] or datetime.now(
                    ZoneInfo("Asia/Shanghai")
                ).date().isoformat()
                return (
                    [],
                    [],
                    "snapshot_missing",
                    "snapshot_missing_readonly",
                    {},
                    [
                        f"盘中只读：{requested_trade_date} 及近 3 个交易日无匹配候选快照，仅保留持仓用于退出/风控。"
                    ],
                    [],
                    None,
                    False,
                )

        (
            base_candidates,
            selection_filter_status,
            market_cap_coverage_summary,
            selection_filter_notes,
            field_contracts,
        ) = self._get_coarse_candidates(selection_filters, trade_date=trade_date)
        execution_candidates, execution_prefilter_status, _ = (
            build_phase_a_execution_candidates(
                self.db,
                base_candidates,
                group_id=group_id,
                trade_date=trade_date,
            )
        )
        return (
            base_candidates,
            execution_candidates,
            execution_prefilter_status,
            selection_filter_status,
            market_cap_coverage_summary,
            selection_filter_notes,
            [*field_contracts, *_build_execution_contracts(execution_prefilter_status)],
            None,
            False,
        )

    def _get_recent_group_candidate_snapshot(
        self,
        group_id: int,
        *,
        trade_date: str | None,
        fallback_trade_days: int = 3,
        selection_filter_hash: str | None = None,
    ) -> StrategyGroupCandidateSnapshot | None:
        requested_trade_date = (trade_date or "")[:10] or datetime.now(
            ZoneInfo("Asia/Shanghai")
        ).date().isoformat()
        query = self.db.query(StrategyGroupCandidateSnapshot).filter(
            StrategyGroupCandidateSnapshot.group_id == group_id,
            StrategyGroupCandidateSnapshot.trade_date <= requested_trade_date,
        )
        if selection_filter_hash:
            query = query.filter(
                StrategyGroupCandidateSnapshot.selection_filter_hash
                == selection_filter_hash
            )
        window_start = self._resolve_snapshot_window_start(
            requested_trade_date, fallback_trade_days=fallback_trade_days
        )
        if window_start:
            query = query.filter(
                StrategyGroupCandidateSnapshot.trade_date >= window_start
            )
        return query.order_by(StrategyGroupCandidateSnapshot.trade_date.desc()).first()

    def _resolve_snapshot_window_start(
        self, trade_date: str, *, fallback_trade_days: int
    ) -> str | None:
        if fallback_trade_days <= 0:
            return trade_date
        try:
            end_dt = datetime.fromisoformat(trade_date[:10]).date()
        except ValueError:
            return None
        calendar_start = (
            end_dt - timedelta(days=max(7, fallback_trade_days * 4))
        ).isoformat()
        try:
            result = self.provider.get_trade_calendar(calendar_start, trade_date[:10])
        except Exception:
            result = None
        if result is not None and result.available and result.data:
            dates = [
                str(item)[:10]
                for item in result.data
                if str(item)[:10] <= trade_date[:10]
            ]
            if dates:
                return dates[-min(fallback_trade_days, len(dates))]
        return (end_dt - timedelta(days=max(1, fallback_trade_days * 2))).isoformat()

    def _build_execution_candidates_from_snapshot(
        self,
        snapshot: StrategyGroupCandidateSnapshot,
        *,
        requested_trade_date: str | None,
    ) -> tuple[
        list[str],
        list[str],
        str,
        str,
        dict[str, Any],
        list[str],
        list[dict[str, Any]],
        str | None,
        bool,
    ]:
        candidate_symbols = [
            str(symbol).strip()
            for symbol in (snapshot.candidate_symbols or [])
            if str(symbol).strip()
        ]
        base_count = int(snapshot.base_coarse_count or 0)
        base_candidates = [
            f"__snapshot_base_count_only__{idx}" for idx in range(base_count)
        ]
        requested = (requested_trade_date or "")[:10]
        stale_snapshot = bool(requested and snapshot.trade_date != requested)
        notes = list(snapshot.selection_filter_notes or [])
        if stale_snapshot:
            notes.append(
                f"盘中只读回退：使用 {snapshot.trade_date} 候选快照，目标交易日 {requested} 暂无当日快照。"
            )
        return (
            base_candidates,
            candidate_symbols,
            snapshot.execution_prefilter_status or "selection_filters_only",
            "snapshot_readonly_stale" if stale_snapshot else "snapshot_readonly",
            dict(snapshot.market_cap_coverage_summary or {}),
            notes,
            list(snapshot.field_contracts or []),
            snapshot.trade_date,
            stale_snapshot,
        )

    def warmup_enabled_group_candidate_snapshots(
        self, trade_date: str | None = None
    ) -> dict[str, Any]:
        """为所有启用策略组刷新日级 execution candidates 快照。"""
        target_trade_date = (trade_date or "")[:10] or datetime.now(
            ZoneInfo("Asia/Shanghai")
        ).date().isoformat()
        groups = (
            self.db.query(StrategyGroup)
            .filter(StrategyGroup.enabled.is_(True))
            .order_by(StrategyGroup.id.asc())
            .all()
        )
        summary: dict[str, Any] = {
            "trade_date": target_trade_date,
            "group_count": len(groups),
            "refreshed": 0,
            "errors": [],
        }
        for group in groups:
            try:
                selection_filter_hash = build_selection_filter_hash(
                    group.selection_filters, universe_scope=group.universe_scope
                )
                (
                    base_candidates,
                    execution_candidates,
                    execution_prefilter_status,
                    selection_filter_status,
                    market_cap_coverage_summary,
                    selection_filter_notes,
                    field_contracts,
                    _,
                    _,
                ) = self._get_execution_candidates(
                    group.id,
                    group.selection_filters,
                    trade_date=target_trade_date,
                    prefer_snapshot=False,
                    universe_scope=group.universe_scope,
                )
                self._upsert_group_candidate_snapshot(
                    group_id=group.id,
                    trade_date=target_trade_date,
                    selection_filter_hash=selection_filter_hash,
                    base_candidate_symbols=base_candidates,
                    execution_candidate_symbols=execution_candidates,
                    position_symbols=[],
                    execution_prefilter_status=execution_prefilter_status,
                    selection_filter_status=selection_filter_status,
                    market_cap_coverage_summary=market_cap_coverage_summary,
                    selection_filter_notes=selection_filter_notes,
                    field_contracts=field_contracts,
                    allow_fingerprint_overwrite=True,
                )
                self.db.commit()
                summary["refreshed"] = int(summary["refreshed"]) + 1
            except Exception as exc:
                self.db.rollback()
                summary["errors"].append(
                    f"group {group.id}: {type(exc).__name__}: {exc}"
                )
                logger.exception("策略组 %d 候选快照预热失败", group.id)
        return summary

    def _update_runtime_candidate_manifest(
        self,
        session: PaperTradingSession,
        *,
        base_candidate_symbols: list[str],
        execution_candidate_symbols: list[str],
        position_symbols: list[str],
        execution_prefilter_status: str,
        selection_filter_status: str,
        market_cap_coverage_summary: dict[str, Any],
        selection_filter_notes: list[str],
        field_contracts: list[dict[str, Any]],
        candidate_trade_date: str | None = None,
        used_snapshot_trade_date: str | None = None,
        stale_snapshot: bool = False,
    ) -> None:
        manifest = dict(session.input_manifest or {})
        runtime_symbols = list(
            dict.fromkeys([*position_symbols, *execution_candidate_symbols])
        )
        field_contract_summary = summarize_field_contracts(field_contracts)
        contract_violation_audit_summary = summarize_contract_violation_audit(
            field_contracts
        )
        contract_violation_audit_matrix = summarize_contract_violation_audit_matrix(
            field_contracts
        )
        manifest.update(
            {
                "base_coarse_count": len(base_candidate_symbols),
                "execution_candidate_count": len(execution_candidate_symbols),
                "runtime_candidate_count": len(runtime_symbols),
                "runtime_position_count": len(
                    {symbol for symbol in position_symbols if symbol}
                ),
                "candidate_runtime_mode": "positions_plus_selection_filters",
                "selection_filter_status": selection_filter_status,
                "market_cap_coverage_summary": dict(market_cap_coverage_summary),
                "selection_filter_notes": list(selection_filter_notes),
                "execution_prefilter_status": execution_prefilter_status,
                "contract_violation_count": int(
                    field_contract_summary["degraded_count"]
                ),
                "field_contract_summary": field_contract_summary,
                "contract_violation_audit_summary": contract_violation_audit_summary,
                "contract_violation_audit_matrix": contract_violation_audit_matrix,
                "field_contracts": list(field_contracts),
                "candidate_trade_date": candidate_trade_date
                or used_snapshot_trade_date,
                "used_snapshot_trade_date": used_snapshot_trade_date,
                "stale_snapshot": stale_snapshot,
            }
        )
        session.input_manifest = manifest

    def _upsert_group_candidate_snapshot(
        self,
        *,
        group_id: int,
        trade_date: str,
        selection_filter_hash: str | None,
        base_candidate_symbols: list[str],
        execution_candidate_symbols: list[str],
        position_symbols: list[str],
        execution_prefilter_status: str,
        selection_filter_status: str,
        market_cap_coverage_summary: dict[str, Any],
        selection_filter_notes: list[str],
        field_contracts: list[dict[str, Any]],
        allow_fingerprint_overwrite: bool = False,
    ) -> bool:
        if selection_filter_status.startswith("snapshot_readonly"):
            return False
        runtime_symbols = list(
            dict.fromkeys([*position_symbols, *execution_candidate_symbols])
        )
        held_symbols = [symbol for symbol in dict.fromkeys(position_symbols) if symbol]
        candidate_symbols = [
            symbol for symbol in dict.fromkeys(execution_candidate_symbols) if symbol
        ]
        field_contract_summary = summarize_field_contracts(field_contracts)
        contract_violation_audit_summary = summarize_contract_violation_audit(
            field_contracts
        )
        contract_violation_audit_matrix = summarize_contract_violation_audit_matrix(
            field_contracts
        )
        snapshot = (
            self.db.query(StrategyGroupCandidateSnapshot)
            .filter(
                StrategyGroupCandidateSnapshot.group_id == group_id,
                StrategyGroupCandidateSnapshot.trade_date == trade_date,
            )
            .first()
        )
        if snapshot is None:
            snapshot = StrategyGroupCandidateSnapshot(
                group_id=group_id,
                trade_date=trade_date,
            )
            self.db.add(snapshot)
        elif (
            snapshot.selection_filter_hash
            and selection_filter_hash
            and snapshot.selection_filter_hash != selection_filter_hash
            and not allow_fingerprint_overwrite
        ):
            selection_filter_notes = [
                *selection_filter_notes,
                "snapshot_fingerprint_conflict：同日已存在不同候选配置指纹快照，未覆盖旧 session 快照。",
            ]
            logger.warning(
                "策略组候选快照指纹冲突，跳过覆盖 | group_id=%s trade_date=%s existing=%s new=%s",
                group_id,
                trade_date,
                snapshot.selection_filter_hash,
                selection_filter_hash,
            )
            return False
        snapshot.selection_filter_hash = selection_filter_hash
        snapshot.base_coarse_count = len(base_candidate_symbols)
        snapshot.execution_candidate_count = len(candidate_symbols)
        snapshot.runtime_candidate_count = len(runtime_symbols)
        snapshot.held_symbol_count = len(held_symbols)
        snapshot.execution_prefilter_status = execution_prefilter_status
        snapshot.selection_filter_status = selection_filter_status
        snapshot.market_cap_coverage_summary = dict(market_cap_coverage_summary)
        snapshot.selection_filter_notes = list(selection_filter_notes)
        snapshot.field_contract_summary = field_contract_summary
        snapshot.contract_violation_count = int(
            field_contract_summary["degraded_count"]
        )
        snapshot.contract_violation_audit_summary = contract_violation_audit_summary
        snapshot.contract_violation_audit_matrix = contract_violation_audit_matrix
        snapshot.field_contracts = list(field_contracts)
        snapshot.candidate_symbols = candidate_symbols
        snapshot.held_symbols = held_symbols
        self.db.flush()
        return True

    def _is_symbol_in_entry_cooldown(
        self,
        session_id: int,
        symbol: str,
        trade_date: str,
        group: StrategyGroup,
    ) -> bool:
        cooldown_days = int(getattr(group, "cooldown_days", 0) or 0)
        if cooldown_days <= 0:
            return False

        row = (
            self.db.query(PaperTrade)
            .filter(
                PaperTrade.session_id == session_id,
                PaperTrade.symbol == symbol,
                PaperTrade.direction == "buy",
                PaperTrade.order_status.in_(
                    ["filled", "submitted", "partially_filled"]
                ),
            )
            .order_by(PaperTrade.submitted_at.desc(), PaperTrade.created_at.desc())
            .first()
        )
        if row is None:
            return False

        last_trade_dt = row.submitted_at or row.created_at
        if last_trade_dt is None:
            return False

        last_trade_date = (
            last_trade_dt.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
        )
        return is_symbol_in_cooldown(trade_date, last_trade_date, cooldown_days)

    def _compute_sector_stats_simple(
        self,
        industry_map: dict[str, Any],
        day_northbound: dict[str, float],
        day_dragon_tiger: list[dict[str, Any]],
        realtime_returns: dict[str, float] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """简化版板块统计：通过 pytdx 或传入的涨跌幅计算。"""
        sym_ret: dict[str, float] = {}
        if realtime_returns is not None:
            sym_ret = dict(realtime_returns)
        else:
            # 收集所有行业成分股，通过 pytdx 批量获取涨跌幅
            all_symbols: list[str] = []
            for symbols in industry_map.get("industry_to_symbols", {}).values():
                all_symbols.extend(symbols)
            all_symbols = list(set(all_symbols))
            if not all_symbols:
                return {}

            try:
                rmp = self._get_realtime_market_provider()
                if rmp.pytdx_enabled:
                    from app.services.data.pytdx_provider import PytdxProvider

                    pytdx = PytdxProvider()
                    snapshots = pytdx.batch_get_quote_snapshots(all_symbols)
                    for code, data in snapshots.items():
                        lp = data.get("last_price")
                        pc = data.get("prev_close")
                        if lp and pc and pc > 0:
                            sym_ret[str(code).strip().zfill(6)] = (lp - pc) / pc
                else:
                    logger.debug("板块统计: pytdx 未启用，跳过")
                    return {}
            except Exception:
                logger.debug("板块统计获取 pytdx 涨跌幅失败", exc_info=True)
                return {}

        if not sym_ret:
            return {}

        # 龙虎榜查找表
        dt_lookup: dict[str, float] = {}
        for entry in day_dragon_tiger:
            sym = entry.get("symbol", entry.get("code", ""))
            dt_lookup[sym] = dt_lookup.get(sym, 0.0) + float(
                entry.get("net_buy", entry.get("net_buy_amount", 0))
            )

        industry_to_symbols = industry_map.get("industry_to_symbols", {})
        stats: dict[str, dict[str, Any]] = {}

        for industry, symbols in industry_to_symbols.items():
            if len(symbols) < 3:
                continue
            rets = [(s, sym_ret[s]) for s in symbols if s in sym_ret]
            if not rets:
                continue

            rising = sum(1 for _, r in rets if r > 0.005)
            breadth = rising / len(rets)
            rets_sorted = sorted(rets, key=lambda x: x[1], reverse=True)

            leader = None
            best_score = -1.0
            for sym, ret in rets_sorted[:10]:
                score = max(0.0, ret) * 5.0
                if sym in dt_lookup and dt_lookup[sym] > 0:
                    score += min(1.0, dt_lookup[sym] / 50000000) * 3.0
                if sym in day_northbound and day_northbound[sym] > 0:
                    score += 0.5
                if score > best_score:
                    best_score = score
                    leader = {
                        "symbol": sym,
                        "ret": ret,
                        "strength": min(1.0, score / 5.0),
                        "has_dragon_tiger": sym in dt_lookup,
                        "has_northbound": sym in day_northbound
                        and day_northbound[sym] > 0,
                    }

            stats[industry] = {
                "breadth": breadth,
                "leader": leader,
                "size": len(rets),
                "returns_sorted": rets_sorted,
            }
        return stats

    def _load_local_positions(self, session_id: int) -> dict[str, PaperPosition]:
        """加载本地持仓。"""
        rows = (
            self.db.query(PaperPosition)
            .filter(
                PaperPosition.session_id == session_id,
                PaperPosition.quantity > 0,
            )
            .all()
        )
        return {r.symbol: r for r in rows}

    def _get_close_price(self, symbol: str, trade_date: str) -> float | None:
        result = self.provider.get_daily_bars(symbol, trade_date, trade_date)
        if not result.available or result.data is None:
            return None
        df = result.data
        if df.empty or "close" not in df.columns:
            return None
        try:
            return float(df["close"].iloc[-1])
        except (IndexError, ValueError):
            return None

    def _get_prev_close(self, symbol: str, trade_date: str) -> float | None:
        """获取前一交易日收盘价，用于涨跌停预校验。"""
        from datetime import date as date_type

        td = date_type.fromisoformat(trade_date)
        lookback = (td - timedelta(days=10)).isoformat()
        result = self.provider.get_daily_bars(symbol, lookback, trade_date)
        if not result.available or result.data is None:
            return None
        df = result.data
        if df.empty or "close" not in df.columns or len(df) < 2:
            return None
        try:
            return float(df["close"].iloc[-2])
        except (IndexError, ValueError):
            return None

    def _detect_time_stop_exits(
        self,
        session_id: int,
        local_positions: dict[str, PaperPosition],
        trade_date: str,
        time_stop_days: int,
    ) -> dict[str, int]:
        """检测持仓超过 time_stop_days 天的标的，返回 symbol -> holding_days。"""
        from datetime import date as date_type

        if not local_positions or time_stop_days <= 0:
            return {}

        td = date_type.fromisoformat(trade_date)
        symbols = [s for s, p in local_positions.items() if p.quantity > 0]
        if not symbols:
            return {}

        rows = (
            self.db.query(PaperTrade)
            .filter(
                PaperTrade.session_id == session_id,
                PaperTrade.symbol.in_(symbols),
                PaperTrade.order_status.in_(["filled", "partially_filled"]),
            )
            .order_by(
                PaperTrade.symbol.asc(),
                PaperTrade.submitted_at.asc(),
                PaperTrade.id.asc(),
            )
            .all()
        )

        trades_by_symbol: dict[str, list[PaperTrade]] = {}
        for trade in rows:
            trades_by_symbol.setdefault(trade.symbol, []).append(trade)

        result: dict[str, int] = {}
        cst = ZoneInfo("Asia/Shanghai")
        for symbol in symbols:
            position = local_positions.get(symbol)
            if position is None or position.quantity <= 0:
                continue
            entry_time = resolve_remaining_position_entry_time(
                trades_by_symbol.get(symbol, []), int(position.quantity or 0)
            )
            if entry_time is None:
                continue
            buy_date = entry_time.astimezone(cst).date()
            holding_days = max(0, (td - buy_date).days)
            if holding_days >= time_stop_days:
                result[symbol] = holding_days
        return result

    def _get_sell_fallback_price(
        self,
        session_id: int,
        symbol: str,
        prev_close: float | None,
        trade_date: str | None = None,
    ) -> float | None:
        """卖出价格兜底链：本地持仓 avg_cost → prev_close → bridge 持仓市价 → 最近一日收盘价。"""
        # 1. 本地持仓 avg_cost
        pos = (
            self.db.query(PaperPosition)
            .filter(
                PaperPosition.session_id == session_id,
                PaperPosition.symbol == symbol,
            )
            .first()
        )
        if pos is not None and pos.avg_cost is not None and pos.avg_cost > 0:
            return float(pos.avg_cost)
        # 2. 前收盘价
        if prev_close is not None and prev_close > 0:
            return float(prev_close)
        # 3. bridge 持仓推导市价
        if pos is not None and pos.market_value and pos.quantity and pos.quantity > 0:
            derived = pos.market_value / pos.quantity
            if derived > 0:
                return float(derived)

        # 4. 最近一日收盘价
        try:
            from datetime import date as date_type

            end_date = trade_date
            if end_date is None:
                end_date = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
            parsed_end_date = date_type.fromisoformat(end_date)
            lookback_start = (parsed_end_date - timedelta(days=30)).isoformat()
            daily_result = self.provider.get_daily_bars(
                symbol, lookback_start, end_date
            )
            if daily_result.available and daily_result.data is not None:
                daily_bars = daily_result.data
                if not daily_bars.empty and "close" in daily_bars.columns:
                    close_price = float(daily_bars["close"].iloc[-1])
                    if close_price > 0:
                        return close_price
        except Exception:
            logger.debug(
                "sell fallback failed when reading daily close: session_id=%s symbol=%s",
                session_id,
                symbol,
                exc_info=True,
            )

        logger.warning(
            "sell order skipped NEEDS_MANUAL_REVIEW: session_id=%s symbol=%s 无法获取任何可用卖出价格",
            session_id,
            symbol,
        )
        return None

    @staticmethod
    def _extract_bridge_raw_extra(resp: dict[str, Any]) -> dict[str, Any]:
        source_key_map = {"raw_error_message": "error"}
        return {
            key: resp.get(source_key_map.get(key, key))
            for key in sorted(RAW_EXECUTION_EXTRA_KEYS)
        }

    def _place_buy_order(
        self,
        session: PaperTradingSession,
        symbol: str,
        quantity: int,
        price: float,
        trade_date: str,
        trigger_code: str,
        prev_close: float | None = None,
        slot_label: str | None = None,
    ) -> PaperTrade | None:
        """通过 bridge 下买单并记录本地 PaperTrade。"""
        slot_label = slot_label or trigger_code
        idempotency_key = (
            f"{make_trade_idempotency_prefix(session.id, trade_date, symbol)}_buy"
        )
        if slot_label:
            idempotency_key += f"_{slot_label}"
        existing_trade = (
            self.db.query(PaperTrade)
            .filter(PaperTrade.idempotency_key == idempotency_key)
            .first()
        )
        if existing_trade is not None:
            return existing_trade

        # 涨跌停预校验
        valid, reason = _validate_price_limit(symbol, price, prev_close)
        if not valid:
            logger.warning(
                "buy order price_rejected: symbol=%s price=%.2f reason=%s",
                symbol,
                price,
                reason,
            )
            rejection_category, recommended_action = classify_trade_submission_result(
                None,
                price_rejected=True,
            )
            trade = PaperTrade(
                session_id=session.id,
                symbol=symbol,
                direction="buy",
                idempotency_key=idempotency_key,
                quantity=quantity,
                submitted_price=price,
                trigger_strategy_code=trigger_code,
                submitted_at=_utc_now(),
                order_status="price_rejected",
                extra={
                    "rejection_reason": reason,
                    "prev_close": prev_close,
                    "rejection_category": rejection_category,
                    "recommended_action": recommended_action,
                },
            )
            self.db.add(trade)
            self.db.commit()
            return trade

        resp = self.bridge.place_order(
            idempotency_key=idempotency_key,
            symbol=symbol,
            side="BUY",
            quantity=quantity,
            price_mode="LIMIT",
            limit_price=price,
        )

        bridge_raw_extra = self._extract_bridge_raw_extra(resp)
        rejection_category, recommended_action = classify_trade_submission_result(
            resp,
            price_rejected=False,
        )

        trade = PaperTrade(
            session_id=session.id,
            symbol=symbol,
            direction="buy",
            idempotency_key=idempotency_key,
            quantity=quantity,
            submitted_price=price,
            trigger_strategy_code=trigger_code,
            submitted_at=_utc_now(),
            extra={
                **bridge_raw_extra,
                "rejection_category": rejection_category,
                "recommended_action": recommended_action,
            },
        )

        submission = resp.get("submission_status")
        if submission == "accepted":
            trade.order_status = str(resp.get("order_status") or "submitted")
            trade.bridge_order_id = str(resp.get("provider_order_id", ""))
            trade.filled_quantity = int(resp.get("filled_quantity", 0))
            if resp.get("avg_fill_price"):
                trade.filled_price = float(resp["avg_fill_price"])
        elif submission == "broker_rejected":
            trade.order_status = "rejected"
            trade.bridge_order_id = str(resp.get("provider_order_id", ""))
            trade.extra = {
                **bridge_raw_extra,
                "submission_status": "broker_rejected",
                "rejection_category": rejection_category,
                "recommended_action": recommended_action,
                "rejection_reason": (
                    resp.get("error")
                    or resp.get("ord_rej_reason_detail")
                    or resp.get("ord_rej_reason")
                ),
            }
        elif submission == "unknown":
            trade.order_status = ORDER_STATUS_SUBMISSION_UNKNOWN
            trade.bridge_order_id = str(resp.get("provider_order_id", ""))
            trade.extra = {
                **bridge_raw_extra,
                "client_order_id": idempotency_key,
                "submission_error": resp.get("error"),
                "submission_status": "unknown",
                "rejection_category": rejection_category,
                "recommended_action": recommended_action,
            }
        else:
            trade.order_status = "bridge_error"
            trade.extra = {
                **bridge_raw_extra,
                "client_order_id": idempotency_key,
                "submission_error": resp.get("error"),
                "submission_status": resp.get("submission_status", "rejected"),
                "rejection_category": rejection_category,
                "recommended_action": recommended_action,
            }

        self.db.add(trade)
        self.db.commit()
        return trade

    def _place_sell_order(
        self,
        session: PaperTradingSession,
        symbol: str,
        quantity: int,
        trade_date: str,
        trigger_code: str,
        prev_close: float | None = None,
        price: float | None = None,
        slot_label: str | None = None,
    ) -> PaperTrade | None:
        """通过 bridge 下卖单并记录本地 PaperTrade。"""
        if price is None or price <= 0:
            price = self._get_close_price(symbol, trade_date)
        if price is None or price <= 0:
            price = self._get_sell_fallback_price(
                session.id,
                symbol,
                prev_close,
                trade_date=trade_date,
            )
        if price is None or price <= 0:
            return None

        cost_basis_at_fill: float | None = None
        position = (
            self.db.query(PaperPosition)
            .filter(
                PaperPosition.session_id == session.id,
                PaperPosition.symbol == symbol,
            )
            .first()
        )
        if (
            position is not None
            and position.avg_cost is not None
            and position.avg_cost > 0
        ):
            cost_basis_at_fill = float(position.avg_cost)

        trade_extra: dict[str, Any] = {}
        if cost_basis_at_fill is not None:
            trade_extra["cost_basis_at_fill"] = cost_basis_at_fill

        slot_label = slot_label or trigger_code
        idempotency_key = (
            f"{make_trade_idempotency_prefix(session.id, trade_date, symbol)}_sell"
        )
        if slot_label:
            idempotency_key += f"_{slot_label}"
        existing_trade = (
            self.db.query(PaperTrade)
            .filter(PaperTrade.idempotency_key == idempotency_key)
            .first()
        )
        if existing_trade is not None:
            return existing_trade
        blocking_trade = self.find_same_day_blocking_sell_trade(
            session.id, symbol, trade_date
        )
        if blocking_trade is not None:
            logger.warning(
                "sell order blocked by same-day uncertain/rejected trade: session=%s symbol=%s blocking_trade_id=%s blocking_status=%s",
                session.id,
                symbol,
                blocking_trade.id,
                blocking_trade.order_status,
            )
            return blocking_trade

        # 涨跌停预校验
        valid, reason = _validate_price_limit(symbol, price, prev_close)
        if not valid:
            logger.warning(
                "sell order price_rejected: symbol=%s price=%.2f reason=%s",
                symbol,
                price,
                reason,
            )
            rejection_category, recommended_action = classify_trade_submission_result(
                None,
                price_rejected=True,
            )
            trade = PaperTrade(
                session_id=session.id,
                symbol=symbol,
                direction="sell",
                idempotency_key=idempotency_key,
                quantity=quantity,
                submitted_price=price,
                trigger_strategy_code=trigger_code,
                submitted_at=_utc_now(),
                order_status="price_rejected",
                extra={
                    **trade_extra,
                    "rejection_reason": reason,
                    "prev_close": prev_close,
                    "rejection_category": rejection_category,
                    "recommended_action": recommended_action,
                },
            )
            self.db.add(trade)
            self.db.commit()
            return trade

        resp = self.bridge.place_order(
            idempotency_key=idempotency_key,
            symbol=symbol,
            side="SELL",
            quantity=quantity,
            price_mode="LIMIT",
            limit_price=price,
        )

        bridge_raw_extra = self._extract_bridge_raw_extra(resp)
        rejection_category, recommended_action = classify_trade_submission_result(
            resp,
            price_rejected=False,
        )
        trade_extra = {**trade_extra, **bridge_raw_extra}
        trade_extra["rejection_category"] = rejection_category
        trade_extra["recommended_action"] = recommended_action

        trade = PaperTrade(
            session_id=session.id,
            symbol=symbol,
            direction="sell",
            idempotency_key=idempotency_key,
            quantity=quantity,
            submitted_price=price,
            trigger_strategy_code=trigger_code,
            submitted_at=_utc_now(),
            extra=trade_extra,
        )

        submission = resp.get("submission_status")
        if submission == "accepted":
            trade.order_status = str(resp.get("order_status") or "submitted")
            trade.bridge_order_id = str(resp.get("provider_order_id", ""))
            trade.filled_quantity = int(resp.get("filled_quantity", 0))
            if resp.get("avg_fill_price"):
                trade.filled_price = float(resp["avg_fill_price"])
        elif submission == "broker_rejected":
            trade.order_status = "rejected"
            trade.bridge_order_id = str(resp.get("provider_order_id", ""))
            trade.extra = {
                **trade_extra,
                "submission_status": "broker_rejected",
                "rejection_category": rejection_category,
                "recommended_action": recommended_action,
                "rejection_reason": (
                    resp.get("error")
                    or resp.get("ord_rej_reason_detail")
                    or resp.get("ord_rej_reason")
                ),
            }
        elif submission == "unknown":
            trade.order_status = ORDER_STATUS_SUBMISSION_UNKNOWN
            trade.bridge_order_id = str(resp.get("provider_order_id", ""))
            trade.extra = {
                **trade_extra,
                "client_order_id": idempotency_key,
                "submission_error": resp.get("error"),
                "submission_status": "unknown",
                "rejection_category": rejection_category,
                "recommended_action": recommended_action,
            }
        else:
            trade.order_status = "bridge_error"
            trade.extra = {
                **trade_extra,
                "client_order_id": idempotency_key,
                "submission_error": resp.get("error"),
                "submission_status": resp.get("submission_status", "rejected"),
                "rejection_category": rejection_category,
                "recommended_action": recommended_action,
            }

        self._apply_trade_pnl_if_possible(trade)

        self.db.add(trade)
        self.db.commit()
        return trade

    def _create_daily_snapshot(
        self,
        session: PaperTradingSession,
        trade_date: str,
    ) -> dict[str, Any]:
        """创建日快照。"""
        # 从 bridge 获取最新状态
        bridge_snap = self.bridge.get_account_snapshot()

        cash = session.current_cash
        positions_value = 0.0
        portfolio_value = 0.0
        pos_snapshot: dict[str, Any] = {}

        if bridge_snap is not None:
            normalized_account = normalize_bridge_account_snapshot(bridge_snap)
            cash = float(normalized_account.get("available_cash", cash))
            positions_value = float(
                normalized_account.get("holding_market_value", positions_value)
            )
            portfolio_value = float(
                normalized_account.get("total_assets", cash + positions_value)
            )
            for bp in normalized_account.get("positions", []):
                sym = str(bp.get("symbol", "")).strip()
                if sym:
                    pos_snapshot[sym] = {
                        "qty": int(bp.get("quantity") or 0),
                        "avg_cost": bp.get("avg_cost"),
                    }
        else:
            # bridge 不可用，从本地持仓估算
            local_pos = self._load_local_positions(session.id)
            for sym, p in local_pos.items():
                close_px = self._get_close_price(sym, trade_date)
                mv = p.quantity * (close_px or p.avg_cost or 0)
                positions_value += mv
                pos_snapshot[sym] = {
                    "qty": p.quantity,
                    "avg_cost": p.avg_cost,
                }
            portfolio_value = cash + positions_value

        # 计算日收益率
        prev_snap = (
            self.db.query(PaperDailySnapshot)
            .filter(PaperDailySnapshot.session_id == session.id)
            .order_by(PaperDailySnapshot.trade_date.desc())
            .first()
        )
        prev_value = prev_snap.portfolio_value if prev_snap else session.baseline_equity
        daily_return = (
            (portfolio_value - prev_value) / prev_value if prev_value > 0 else 0.0
        )

        history_values = [
            float(v)
            for (v,) in self.db.query(PaperDailySnapshot.portfolio_value)
            .filter(PaperDailySnapshot.session_id == session.id)
            .all()
        ]
        if session.baseline_equity is not None:
            history_values.append(float(session.baseline_equity))
        history_values.append(float(portfolio_value))
        peak = max(history_values) if history_values else 0.0
        drawdown = (peak - portfolio_value) / peak if peak > 0 else 0.0

        snap = PaperDailySnapshot(
            session_id=session.id,
            time=trade_datetime_cst(trade_date, 0, 0, 0),
            trade_date=trade_date,
            portfolio_value=portfolio_value,
            cash=cash,
            daily_return=daily_return,
            drawdown=drawdown,
            position_snapshot=pos_snapshot,
        )
        self.db.add(snap)
        self.db.commit()

        return {
            "trade_date": trade_date,
            "portfolio_value": portfolio_value,
            "cash": cash,
            "daily_return": daily_return,
        }

    def _link_decision_snapshot_to_trade(
        self,
        session_id: int,
        trade: PaperTrade,
        trade_date: str,
    ) -> None:
        """将新生成交易记录回填到同标的当日决策快照 linked_trade_id。"""
        day_start = trade_datetime_cst(trade_date, 0, 0, 0)
        day_end = day_start + timedelta(days=1)
        decision = (
            self.db.query(DecisionSnapshot)
            .filter(
                DecisionSnapshot.context_type == "paper_trading",
                DecisionSnapshot.context_id == session_id,
                DecisionSnapshot.symbol == trade.symbol,
                DecisionSnapshot.decision_time >= day_start,
                DecisionSnapshot.decision_time < day_end,
                DecisionSnapshot.linked_trade_id.is_(None),
            )
            .order_by(DecisionSnapshot.decision_time.desc())
            .first()
        )
        if decision is not None:
            decision.linked_trade_id = trade.id
            self.db.commit()

    @staticmethod
    def _from_gm_symbol(gm_symbol: str) -> str:
        """GM 格式 (SHSE.600000) → 6 位数字。"""
        if gm_symbol.startswith("SHSE."):
            return gm_symbol[5:]
        if gm_symbol.startswith("SZSE."):
            return gm_symbol[5:]
        # 尝试提取数字部分
        digits = "".join(c for c in gm_symbol if c.isdigit())
        return digits.zfill(6) if len(digits) >= 6 else ""
