"""模拟交易共享 helper / 常量 / 分类函数。

本模块对应原 `paper_trading_service.py` 模块级部分（拆分前 ~1-766 行），
聚集与具体 sub-service 解耦的纯函数与常量，供 facade、各 sub-service
（candidates / orders / reconciler / snapshot / lifecycle / daily）以及外部
调用方（`api/paper_trading.py` / `paper_trading_intraday.py`）共享。

设计要点：
- 这里只放无状态 helper、模块级常量、`_ExecutionGuard` 及其全局注册表。
- 与 sub-service 强相关、需要 service 上下文的 helper（如
  `analyze_sellable_quantity_from_trade_log`）也放这里以避免循环依赖，
  但通过 forward reference 持有 `service` 参数。
- candidate 指纹相关（`build_selection_filter_hash` /
  `_build_execution_contracts`）属于候选池语义，搬到
  `paper_trading_candidates.py`，不在本模块。
"""

from __future__ import annotations

import json
import logging
import math
import struct
import time
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from threading import Lock
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.db.models import DecisionSnapshot, PaperTrade
from app.services.paper_trading_accounting import actual_realized_pnl_fee_total

if TYPE_CHECKING:
    from app.services.paper_trading_service import PaperTradingService

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 候选池规模阈值（candidates / daily 共享）
# ---------------------------------------------------------------------------

# 主链粗筛默认上限：默认放宽到 10000（即全主板 ~3000 只不截断）。
# 仅当 selection_filters 显式传入 `candidate_limit` / `limit` 时才会覆盖该默认值。
# 历史上曾经叫 `_DEFAULT_COARSE_CANDIDATE_LIMIT=300`，
# 现已统一使用 `_PAPER_TRADING_FULL_UNIVERSE_LIMIT`。
_PAPER_TRADING_FULL_UNIVERSE_LIMIT = 10000

# 雪球 screener 拉取默认 size（仅用于派生 xueqiu candidate_scores 的抓取规模，
# 不参与真实候选池截断）。历史命名 `_DEFAULT_COARSE_CANDIDATE_LIMIT=300` 只有
# 这一处消费者，重命名以消除“候选池硬截断 300”的语义误导。
_XUEQIU_SCORE_FETCH_DEFAULT = 300


# ---------------------------------------------------------------------------
# 下单结果分类与建议动作
# ---------------------------------------------------------------------------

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
    "pending_trigger",
    "triggered",
    "partially_filled",
    "pending_cancel",
    ORDER_STATUS_SUBMISSION_UNKNOWN,
}

_OPEN_SELL_ORDER_STATUSES = set(_OPEN_BUY_ORDER_STATUSES)
_RECONCILABLE_ORDER_STATUSES = _OPEN_BUY_ORDER_STATUSES | {
    "bridge_error",
}


# ---------------------------------------------------------------------------
# 对账 / 自动平单相关常量（reconciler 域使用，但散落在多个 helper 中故放这里）
# ---------------------------------------------------------------------------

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
_LIMIT_UP_BUY_HOLD_KEY = "limit_up_buy_hold"
_OPEN_BUY_CANCEL_LIMIT_UP_HOLD_AT_KEY = "open_buy_cancel_limit_up_hold_at"
_OPEN_BUY_CANCEL_LIMIT_UP_HOLD_REASON = "limit_up_buy_hold"
# T8a（2026-11-20 用户裁决）：涨停排队买单最多保留 30 分钟，到点真实撤单。
_LIMIT_UP_BUY_HOLD_MAX_AGE = timedelta(minutes=30)
_OPEN_BUY_CANCEL_LIMIT_UP_HOLD_TIMEOUT_REASON = "limit_up_hold_timeout"

# ---- 卖单 stale 撤单（2026-10-26，§8.5）-------------------------------------
# 卖单挂出去后价格反向走高会让限价永远落在盘口之外：订单既不成也不报错，
# 每个 tick 都被 ``open_sell_exists`` 挡住退出，收盘又挡住 Profit Sweep 结算。
# 买单已有 stale 撤单，卖单此前没有，2026-10-22（000823）与 10-26（002912）
# 两次因此丢了整段退出窗口。
_OPEN_SELL_CANCEL_MIN_AGE = timedelta(minutes=15)
_OPEN_SELL_CANCEL_RETRY_COOLDOWN = timedelta(minutes=10)
_OPEN_SELL_CANCEL_LAST_ATTEMPT_AT_KEY = "open_sell_cancel_last_attempt_at"
_OPEN_SELL_CANCEL_REQUESTED_AT_KEY = "open_sell_cancel_requested_at"
_OPEN_SELL_CANCEL_REASON_KEY = "open_sell_cancel_reason"
_OPEN_SELL_CANCEL_ERROR_KEY = "open_sell_cancel_error"
_OPEN_SELL_CANCEL_ERROR_CODE_KEY = "open_sell_cancel_error_code"
_OPEN_SELL_CANCEL_SUBMISSION_STATUS_KEY = "open_sell_cancel_submission_status"
_OPEN_SELL_CANCEL_REASON_STALE = "stale_open_sell_order"


# ---------------------------------------------------------------------------
# 拒单自动重试常量
# ---------------------------------------------------------------------------
# 同一根 trade 链路允许的最大重试次数（首单 + 至多 3 次 retry = 至多 4 笔 trade）。
RETRY_MAX_ATTEMPTS = 3
# 指数退避秒数：第 1/2/3 次重试相对上一笔失败时间分别延迟 1m / 3m / 9m。
# 选用 60/180/540 是 1× / 3× / 9× 等比节奏，与 broker 速率限制 / 网络抖动恢复时长匹配。
RETRY_BACKOFF_SECONDS: tuple[int, ...] = (60, 180, 540)
# 子 retry trade 的 idempotency_key 后缀格式：parent_key + _retry{N}。
RETRY_IDEMPOTENCY_KEY_SUFFIX_FORMAT = "_retry{n}"
# extra 字段命名（保持 snake_case 与 paper_trading 现有命名一致）。
RETRY_ATTEMPT_KEY = (
    "retry_attempt"  # int: 当前 trade 是第几次重试 (1..3)；首单为 0/缺省
)
RETRY_PARENT_TRADE_ID_KEY = "retry_of_trade_id"  # int: 上一笔失败 trade.id
RETRY_ROOT_TRADE_ID_KEY = "retry_root_trade_id"  # int: 链路最早的失败 trade.id
RETRY_LAST_ATTEMPT_AT_KEY = "retry_last_attempt_at"  # ISO8601: 最近一次重试发起时间
RETRY_TERMINATED_BY_CHILD_KEY = (
    "retry_terminated_by_child_trade_id"  # int: 父 trade 被某 child 接管
)
RETRY_TERMINATED_AT_KEY = "retry_terminated_at"  # ISO8601: 父 trade 标记被接管时间
RETRY_FINAL_FAILED_KEY = "retry_final_failed"  # bool: 链路达到上限不再重试
RETRY_FINAL_FAILED_AT_KEY = "retry_final_failed_at"  # ISO8601
RETRY_TRIGGER_REASON_KEY = (
    "retry_trigger_reason"  # 字符串：retry_later / submission_unknown
)


def make_trade_idempotency_prefix(session_id: int, trade_date: str, symbol: str) -> str:
    return f"pt_{session_id}_{trade_date}_{symbol}"


# ---------------------------------------------------------------------------
# 文本归一与提示词集合
# ---------------------------------------------------------------------------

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

_POSITION_INSUFFICIENT_REASON_CODES = {"3"}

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

_FUNDS_INSUFFICIENT_REASON_CODES = {"2"}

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


def _to_optional_float(value: Any) -> float | None:
    """宽松转 float；缺失/非法/布尔/NaN 一律返回 ``None``，不当成 0。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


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
        if ord_rej_reason in _POSITION_INSUFFICIENT_REASON_CODES or _contains_any(
            ord_reason_blob, _POSITION_INSUFFICIENT_HINTS
        ):
            return (
                REJECTION_CATEGORY_POSITION_INSUFFICIENT,
                RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY,
            )
        if ord_rej_reason in _FUNDS_INSUFFICIENT_REASON_CODES or _contains_any(
            ord_reason_blob, _FUNDS_INSUFFICIENT_HINTS
        ):
            return (
                REJECTION_CATEGORY_FUNDS_INSUFFICIENT,
                RECOMMENDED_ACTION_DISPLAY_ONLY,
            )

    if submission_status == "broker_rejected" or order_status == "rejected":
        return REJECTION_CATEGORY_UNKNOWN_BROKER_REJECT, RECOMMENDED_ACTION_DISPLAY_ONLY

    return REJECTION_CATEGORY_NO_ERROR, RECOMMENDED_ACTION_NO_ACTION


def _detail_value_to_text(value: Any) -> str:
    """拒单详情值的确定性字符串化（dict/list 走排序 JSON，其余 str()）。"""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def extract_rejection_detail_text(extra: Any) -> str | None:
    """拒单详情唯一口径：非空 rejection_reason → submission_error → raw_error_message。

    供 ``extract_trade_execution_outcome``（工作台 API）与 Bark 推送
    （``OrderNotice.from_trade``）共用，保证同一 trade 两条出口的详情文本
    完全一致，禁止调用方自行实现选择/字符串化逻辑（历史教训：数字拒单码
    与 dict 错误体在 ``str()`` 切片链路上会抛 TypeError 或产生 repr 漂移）。

    "非空"判定：None 缺失；字符串 strip 后为空视为缺失；其余值（含数字
    拒单码 0）视为存在。
    """
    if not isinstance(extra, dict):
        return None
    for key in ("rejection_reason", "submission_error", "raw_error_message"):
        value = extra.get(key)
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return _detail_value_to_text(value)
    return None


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

    rejection_reason = extract_rejection_detail_text(extra)

    ord_rej_reason = extra.get("ord_rej_reason")
    ord_rej_reason_detail = extra.get("ord_rej_reason_detail")

    return {
        "rejection_category": rejection_category,
        "recommended_action": recommended_action,
        "rejection_reason": rejection_reason,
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
    - 仅对 sell + filled 且尚未落库 gross PnL 的交易尝试计算。
    - 仅使用 trade.extra 中的成本快照，不再查询/依赖当前持仓 avg_cost。
    - 只有 bridge 明确提供覆盖开仓与本次平仓的全生命周期实际费用时才计算 net PnL；
      单边卖出佣金不足以覆盖成本侧。费用缺失或覆盖范围不完整时保留 gross、将 net 留空，
      禁止把 gross 复制成 net。
    - 对历史数据（无快照）保留现有 gross_pnl；若缺少完整实际费用则掩蔽旧 net_pnl，不做不可靠补算。
    """
    # 历史上曾把 gross 复制为 net；没有 full-lifecycle 实际费用证据的一律
    # 不向调用方暴露为真实净收益，即使旧列里遗留了数值。
    actual_fee_total = actual_realized_pnl_fee_total(trade)
    persisted_net_pnl = trade.net_pnl if actual_fee_total is not None else None
    if (
        trade.direction != "sell"
        or trade.order_status != "filled"
        or not trade.filled_price
    ):
        return trade.gross_pnl, persisted_net_pnl
    if trade.gross_pnl is not None and persisted_net_pnl is not None:
        return trade.gross_pnl, persisted_net_pnl

    filled_qty = int(trade.filled_quantity or trade.quantity or 0)
    if filled_qty <= 0:
        return trade.gross_pnl, persisted_net_pnl

    extra = trade.extra if isinstance(trade.extra, dict) else {}
    raw_cost_basis = extra.get("cost_basis_at_fill")
    if raw_cost_basis is None:
        return trade.gross_pnl, persisted_net_pnl

    try:
        cost_basis = float(raw_cost_basis)
    except (TypeError, ValueError):
        return trade.gross_pnl, persisted_net_pnl
    if cost_basis <= 0:
        return trade.gross_pnl, persisted_net_pnl

    gross_pnl = round((float(trade.filled_price) - cost_basis) * filled_qty, 2)
    if actual_fee_total is None:
        return gross_pnl, None
    return gross_pnl, round(gross_pnl - actual_fee_total, 2)


# ---------------------------------------------------------------------------
# 执行守卫
# ---------------------------------------------------------------------------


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


def _get_execution_guard(mode: str, session_id: int) -> _ExecutionGuard:
    key = (mode, session_id)
    with _EXECUTION_GUARDS_LOCK:
        guard = _EXECUTION_GUARDS.get(key)
        if guard is None:
            guard = _ExecutionGuard()
            _EXECUTION_GUARDS[key] = guard
        return guard


# ---------------------------------------------------------------------------
# 涨跌停校验
# ---------------------------------------------------------------------------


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


def _price_limit_bounds_decimal(
    prev_close: float, ratio: float
) -> tuple[Decimal, Decimal]:
    """股票以分报价；先还原行情浮点数代表的前收，再按交易所四舍五入。"""
    prev = Decimal(str(prev_close)).quantize(_CENT, rounding=ROUND_HALF_UP)
    move = prev * Decimal(str(ratio))
    lower = min(prev - _CENT, (prev - move).quantize(_CENT, rounding=ROUND_HALF_UP))
    upper = max(prev + _CENT, (prev + move).quantize(_CENT, rounding=ROUND_HALF_UP))
    return max(_CENT, lower), upper


def _price_limit_bounds(prev_close: float, ratio: float) -> tuple[float, float]:
    lower, upper = _price_limit_bounds_decimal(prev_close, ratio)
    return float(lower), float(upper)


def _normalize_order_price_decimal(price: float) -> Decimal:
    """仅对确有报价表示证据的整分价格还原为精确分档；真实亚分值原样保留。

    仅接受三种数学等价表示：
    1. 本身即精确分档（binary64 精确相等）；
    2. 同一分档经 IEEE 754 binary32 往返产生的精确浮点值（券商/行情单精度序列化）；
    3. 同一分档在 binary64 下的明确算术表示误差（<= 4 个 binary64 ULP）。
    其余真实亚分值（如 4.13005、4.134）原样保留，不向分档圆整。
    """
    dec = Decimal(str(price))
    cent = dec.quantize(_CENT, rounding=ROUND_HALF_UP)
    if dec == cent:
        return cent
    cent_f64 = float(cent)
    if price == cent_f64:
        return cent
    try:
        if price == struct.unpack("f", struct.pack("f", cent_f64))[0]:
            return cent
    except (OverflowError, struct.error):
        pass
    if cent_f64 > 0 and abs(price - cent_f64) <= 4 * math.ulp(cent_f64):
        return cent
    return dec


def _normalize_order_price(price: Any) -> float | None:
    """得出唯一可申报价，供涨跌停校验、涨停排队、bridge HTTP 与落库共用。

    对非有限值、非正值或不可转换值返回 None；真实亚分值保持原值不圆整。
    """
    val = _to_optional_float(price)
    if val is None or val <= 0:
        return None
    return float(_normalize_order_price_decimal(val))


def _quantize_internal_order_price(price: Any) -> float | None:
    """将内部记账推导价（持仓均价、市值/数量）按交易所分档四舍五入为合法整分申报价。

    仅用于内部推导申报价（不改持仓原 avg_cost、cost_basis_at_fill 或费用归因），
    不用于外部显式委托价，避免绕过涨跌停亚分越界拒绝。
    """
    val = _to_optional_float(price)
    if val is None or val <= 0:
        return None
    cent = Decimal(str(val)).quantize(_CENT, rounding=ROUND_HALF_UP)
    if cent < _CENT:
        return None
    return float(cent)


def _format_order_price_text(price: Any) -> str:
    val = _to_optional_float(price)
    if val is None:
        return str(price)
    dec = _normalize_order_price_decimal(val)
    if dec == dec.quantize(_CENT, rounding=ROUND_HALF_UP):
        return f"{dec:.2f}"
    return f"{dec.normalize():f}"


def _is_limit_up_buy_price(
    symbol: str,
    price: float,
    prev_close: float | None,
    name: str = "",
) -> bool:
    """判断买入限价是否恰为当日涨停价；前收缺失时不作推断。"""
    price = _to_optional_float(price)
    prev_close = _to_optional_float(prev_close)
    if prev_close is None or prev_close <= 0 or price is None or price <= 0:
        return False
    _, upper = _price_limit_bounds_decimal(
        prev_close, _get_price_limit_ratio(symbol, name)
    )
    return _normalize_order_price_decimal(price) == upper


def is_limit_up_hold_expired_trade(trade: Any) -> bool:
    """该买单是否为涨停排队超时、且 broker 已受理撤单（T8a）。

    仅认 ``open_buy_cancel_requested_at`` 已写入的订单：撤单被拒或未发出时
    订单仍可能成交，不能据此禁止当日再买。
    """
    extra = getattr(trade, "extra", None)
    if not isinstance(extra, dict):
        return False
    return bool(
        extra.get(_LIMIT_UP_BUY_HOLD_KEY) is True
        and extra.get(_OPEN_BUY_CANCEL_REASON_KEY)
        == _OPEN_BUY_CANCEL_LIMIT_UP_HOLD_TIMEOUT_REASON
        and extra.get(_OPEN_BUY_CANCEL_REQUESTED_AT_KEY)
    )


def _is_stale_open_sell_price(
    limit_price: Any,
    best_ask_price: Any,
) -> bool:
    """卖单限价是否已高于当前卖一（挂单失去成交可能）。

    卖单成交需要买盘抬到限价。限价高于当前卖一时，最优卖价已经在自己的
    价格下方，自己的卖单排在盘口上方，只能等价格涨上去才可能成交。
    任一价格缺失、非法或非正时返回 ``False``：行情不可读不得促成撤单
    这类不可逆动作。
    """
    limit = _to_optional_float(limit_price)
    best_ask = _to_optional_float(best_ask_price)
    if limit is None or best_ask is None:
        return False
    if limit <= 0 or best_ask <= 0:
        return False
    return round(limit, 2) > round(best_ask, 2)


def _validate_price_limit(
    symbol: str,
    price: float,
    prev_close: float | None,
    name: str = "",
) -> tuple[bool, str]:
    """涨跌停预校验。返回 (is_valid, reason)。

    prev_close 为空时跳过校验。
    """
    price = _to_optional_float(price)
    if price is None or price <= 0:
        return False, "委托价无效"
    prev_close = _to_optional_float(prev_close)
    if prev_close is None or prev_close <= 0:
        return True, ""
    ratio = _get_price_limit_ratio(symbol, name)
    lower, upper = _price_limit_bounds_decimal(prev_close, ratio)
    price_dec = _normalize_order_price_decimal(price)
    price_text = (
        f"{price_dec:.2f}"
        if price_dec == price_dec.quantize(_CENT, rounding=ROUND_HALF_UP)
        else f"{price_dec.normalize():f}"
    )
    if price_dec < lower:
        return False, (
            f"委托价 {price_text} 低于跌停价 {lower:.2f}"
            f"（前收 {prev_close:.2f}, 限幅 {ratio:.0%}）"
        )
    if price_dec > upper:
        return False, (
            f"委托价 {price_text} 高于涨停价 {upper:.2f}"
            f"（前收 {prev_close:.2f}, 限幅 {ratio:.0%}）"
        )
    return True, ""


# ---------------------------------------------------------------------------
# 状态判定
# ---------------------------------------------------------------------------


def _is_trade_retry_terminated(trade: Any) -> bool:
    """父 trade 已被某 child retry trade 接管（其资金 / 持仓占用应过户给 child）。"""
    extra = getattr(trade, "extra", None)
    if not isinstance(extra, dict):
        return False
    return _coerce_positive_int(extra.get(RETRY_TERMINATED_BY_CHILD_KEY)) > 0


def _counts_as_effective_order(trade: "PaperTrade | None") -> bool:
    """是否应计入当日下单/资金占用统计。

    被 retry 子 trade 接管的父 trade 不再计入：其等价的资金 / 持仓占用已经由 child trade
    承担；若仍计入会导致同一笔信号被重复扣减资金或重复冻结持仓。
    """
    if trade is None:
        return False
    if trade.order_status not in {
        "submitted",
        "pending",
        "pending_new",
        "pending_trigger",
        "triggered",
        "partially_filled",
        "pending_cancel",
        "suspended",
        ORDER_STATUS_SUBMISSION_UNKNOWN,
        "filled",
    }:
        return False
    return not _is_trade_retry_terminated(trade)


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
    """同日 sell 重试 / 新单是否应被该 trade 阻塞。

    被 retry child 接管的父 trade 不应再阻塞同日 sell：它的"在途"语义已转移给 child。
    """
    if _to_normalized_text(getattr(trade, "direction", None)) != "sell":
        return False
    if _is_trade_retry_terminated(trade):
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


# ---------------------------------------------------------------------------
# 拒单自动重试判定
# ---------------------------------------------------------------------------


def make_retry_idempotency_key(parent_idempotency_key: str, attempt_n: int) -> str:
    """构造 retry trade 的 idempotency_key：parent_key + _retry{N}。"""
    suffix = RETRY_IDEMPOTENCY_KEY_SUFFIX_FORMAT.format(n=attempt_n)
    return f"{parent_idempotency_key}{suffix}"


def _resolve_retry_attempt_count(trade: Any) -> int:
    """当前 trade 在 retry 链路中的位置：首单返回 0，第 N 次重试 child 返回 N。"""
    extra = getattr(trade, "extra", None)
    if not isinstance(extra, dict):
        return 0
    return _coerce_positive_int(extra.get(RETRY_ATTEMPT_KEY))


def _resolve_retry_root_trade_id(trade: Any) -> int | None:
    """获取 retry 链路根 trade.id：首单为自己；child 通过 extra[RETRY_ROOT_TRADE_ID_KEY] 反推。"""
    extra = getattr(trade, "extra", None)
    if isinstance(extra, dict):
        root_id = _coerce_positive_int(extra.get(RETRY_ROOT_TRADE_ID_KEY))
        if root_id > 0:
            return root_id
    trade_id = _coerce_positive_int(getattr(trade, "id", 0))
    return trade_id if trade_id > 0 else None


def _is_retry_trigger_recommended_later(trade: Any) -> bool:
    extra = getattr(trade, "extra", None)
    if not isinstance(extra, dict):
        return False
    return (
        _to_normalized_text(extra.get("recommended_action"))
        == RECOMMENDED_ACTION_RETRY_LATER
    )


def _is_retry_trigger_submission_unknown(trade: Any) -> bool:
    """submission_unknown 的 trade 必须经过 reconcile_orders 至少一次确认 broker 无单后，方可重试。

    判据：order_status == submission_unknown 且 extra 中包含
    `reconcile_submission_unknown_last_at` 时间戳（由 reconcile_orders 写入）。
    """
    order_status = _to_normalized_text(getattr(trade, "order_status", None))
    if order_status != ORDER_STATUS_SUBMISSION_UNKNOWN:
        return False
    extra = getattr(trade, "extra", None)
    if not isinstance(extra, dict):
        return False
    return bool(extra.get("reconcile_submission_unknown_last_at"))


def _resolve_retry_trigger_reason(trade: Any) -> str | None:
    """识别 trade 是否符合"待重试"触发条件，并返回触发原因标签。"""
    if _is_trade_retry_terminated(trade):
        return None
    extra = getattr(trade, "extra", None)
    if isinstance(extra, dict) and bool(extra.get(RETRY_FINAL_FAILED_KEY)):
        return None
    if _is_retry_trigger_recommended_later(trade):
        return RECOMMENDED_ACTION_RETRY_LATER
    if _is_retry_trigger_submission_unknown(trade):
        return ORDER_STATUS_SUBMISSION_UNKNOWN
    return None


def _is_retry_eligible_trade(trade: Any) -> bool:
    """trade 是否符合自动重试触发条件（不考虑退避 / 上限，仅判断"待重试"语义）。"""
    return _resolve_retry_trigger_reason(trade) is not None


def _resolve_retry_last_attempt_at(trade: Any) -> datetime | None:
    """trade 上一次失败 / 重试时间，用于退避基线。

    优先级：extra[RETRY_LAST_ATTEMPT_AT_KEY] > submitted_at > created_at。
    """
    extra = getattr(trade, "extra", None)
    if isinstance(extra, dict):
        ts = _parse_optional_datetime(extra.get(RETRY_LAST_ATTEMPT_AT_KEY))
        if ts is not None:
            return ts
    submitted_at = getattr(trade, "submitted_at", None)
    if isinstance(submitted_at, datetime):
        return (
            submitted_at
            if submitted_at.tzinfo is not None
            else submitted_at.replace(tzinfo=timezone.utc)
        )
    created_at = getattr(trade, "created_at", None)
    if isinstance(created_at, datetime):
        return (
            created_at
            if created_at.tzinfo is not None
            else created_at.replace(tzinfo=timezone.utc)
        )
    return None


def _is_retry_backoff_satisfied(trade: Any, now: datetime, next_attempt_n: int) -> bool:
    """退避时间是否已到。next_attempt_n 是即将发起的"第 N 次重试"（1..RETRY_MAX_ATTEMPTS）。"""
    if next_attempt_n <= 0 or next_attempt_n > RETRY_MAX_ATTEMPTS:
        return False
    last_at = _resolve_retry_last_attempt_at(trade)
    if last_at is None:
        return True
    backoff = timedelta(seconds=RETRY_BACKOFF_SECONDS[next_attempt_n - 1])
    return (now - last_at) >= backoff


# ---------------------------------------------------------------------------
# 类型 / 时间工具
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# 仓位与可卖数量分析
# ---------------------------------------------------------------------------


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
    info = resolve_remaining_position_entry_info(trades, current_qty)
    return info[0] if info is not None else None


def resolve_remaining_position_entry_info(
    trades: list[Any], current_qty: int
) -> tuple[datetime, str | None] | None:
    """Phase B-15：基于买卖流水回放当前剩余仓位，返回最早剩余买入批次的
    (entry_time, trigger_strategy_code) 二元组。

    与 ``resolve_remaining_position_entry_time`` 共享 FIFO 回放逻辑；多出一个
    ``trigger_strategy_code`` 字段，用于按策略级 ``StrategyMeta.time_stop_days``
    个性化决定 time_stop 阈值（差距报告 2.6 止血）。

    - 当前仓位 ``current_qty <= 0`` 或无合格 buy lot 时返回 ``None``；
    - ``trigger_strategy_code`` 可能为 ``None``（历史 trade 未填写 / retry 补单），
      调用方应按 "None 视为未知 → 沿用组级 time_stop_days" 处理。
    """
    lot = resolve_remaining_position_entry_lot(trades, current_qty)
    if lot is None:
        return None
    return lot[0], lot[1]


def resolve_remaining_position_entry_lot(
    trades: list[Any], current_qty: int
) -> tuple[datetime, str | None, Any] | None:
    """FIFO 最早剩余买入批次：``(entry_time, trigger_strategy_code, buy_trade)``。"""
    if current_qty <= 0:
        return None

    def _sort_key(trade: Any) -> tuple[datetime, int]:
        trade_time = _filled_trade_time(trade) or datetime.max.replace(
            tzinfo=timezone.utc
        )
        return (trade_time, _coerce_positive_int(getattr(trade, "id", 0)))

    lots: list[list[Any]] = []  # [qty, entry_time, trigger_code, trade]
    for trade in sorted(trades, key=_sort_key):
        quantity = _filled_trade_quantity(trade)
        if quantity <= 0:
            continue
        trade_time = _filled_trade_time(trade)
        if trade_time is None:
            continue
        direction = _to_normalized_text(getattr(trade, "direction", None))
        if direction == "buy":
            trigger_code = getattr(trade, "trigger_strategy_code", None)
            trigger_code_str = (
                str(trigger_code).strip() if trigger_code not in (None, "") else None
            )
            lots.append([quantity, trade_time, trigger_code_str, trade])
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

    total_remaining = sum(int(lot[0]) for lot in lots)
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
    entry_time = lots[0][1]
    trigger_code = lots[0][2]
    return entry_time, trigger_code, lots[0][3]


def broker_position_sell_inputs(
    position: dict[str, Any] | None,
    *,
    query_ok: bool,
) -> dict[str, int | bool | None]:
    """把 broker 持仓行转成可售量参数。

    查询失败与「成功但该标的不在持仓里」必须分开：前者不可售量未知，
    后者才是确认可售量为 0。不得用空 dict 的 ``or 0`` 把前者压成后者。
    """
    if not query_ok:
        return {
            "broker_sellable_qty": None,
            "broker_volume_today": None,
            "broker_query_ok": False,
        }
    if not position:
        return {
            "broker_sellable_qty": 0,
            "broker_volume_today": 0,
            "broker_query_ok": True,
        }
    sellable = position.get("sellable_quantity")
    volume = position.get("volume_today")
    return {
        "broker_sellable_qty": 0 if sellable is None else int(sellable),
        "broker_volume_today": 0 if volume is None else int(volume),
        "broker_query_ok": True,
    }


def summarize_sellable_quantity(
    today_trades: list[Any],
    current_qty: int,
    *,
    broker_sellable_qty: int | None = None,
    broker_volume_today: int | None = None,
    broker_query_ok: bool = True,
) -> dict[str, int | str | None]:
    """汇总当日可卖数量，并以 broker 当前可用仓位作为最终上限。

    ``broker_query_ok=False`` 表示持仓查询失败：可售量未知，返回 0 且
    ``reason=broker_query_failed``，调用方不得下卖单。
    ``broker_sellable_qty=None`` 且查询成功时保持旧语义：不套 broker 上限。
    """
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
    net_bought_today = max(0, bought_today - sold_today)
    local_sellable_qty = max(
        0,
        int(current_qty) - net_bought_today - total_sell_frozen,
    )
    if not broker_query_ok:
        # 查询失败不能套用调用方误传的 0，也不能按本地估算放行卖单。
        return {
            "sellable_qty": 0,
            "local_sellable_qty": local_sellable_qty,
            "broker_sellable_qty": None,
            "broker_volume_today": None,
            "bought_today": bought_today,
            "sold_today": sold_today,
            "open_sell_frozen": open_sell_frozen,
            "uncertain_sell_frozen": uncertain_sell_frozen,
            "reason": "broker_query_failed",
        }

    normalized_broker_sellable = (
        None
        if broker_sellable_qty is None
        else min(int(current_qty), max(0, int(broker_sellable_qty)))
    )
    sellable_qty = local_sellable_qty
    if normalized_broker_sellable is not None:
        sellable_qty = min(sellable_qty, normalized_broker_sellable)

    reason: str | None = None
    if sellable_qty <= 0:
        normalized_broker_volume_today = max(0, int(broker_volume_today or 0))
        if current_qty <= 0:
            reason = "no_position"
        elif net_bought_today >= int(current_qty) or (
            normalized_broker_sellable == 0
            and normalized_broker_volume_today >= int(current_qty)
        ):
            reason = "bought_today_t_plus_1"
        elif uncertain_sell_frozen > 0:
            reason = "submission_unknown_sell_frozen"
        elif open_sell_frozen > 0:
            reason = "open_sell_frozen"
        elif normalized_broker_sellable == 0:
            reason = "broker_no_sellable_qty"
        else:
            reason = "insufficient_sellable_qty"

    return {
        "sellable_qty": sellable_qty,
        "local_sellable_qty": local_sellable_qty,
        "broker_sellable_qty": normalized_broker_sellable,
        "broker_volume_today": broker_volume_today,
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
    *,
    broker_sellable_qty: int | None = None,
    broker_volume_today: int | None = None,
    broker_query_ok: bool = True,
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
    return summarize_sellable_quantity(
        today_trades,
        current_qty,
        broker_sellable_qty=broker_sellable_qty,
        broker_volume_today=broker_volume_today,
        broker_query_ok=broker_query_ok,
    )


def estimate_sellable_quantity_from_trade_log(
    service: "PaperTradingService",
    session_id: int,
    symbol: str,
    current_qty: int,
    trade_date: str,
    *,
    broker_sellable_qty: int | None = None,
    broker_volume_today: int | None = None,
    broker_query_ok: bool = True,
) -> int:
    """基于当日买卖记录估算可卖数量，避免 T+1 当日买入仓位被误卖出。"""
    summary = analyze_sellable_quantity_from_trade_log(
        service,
        session_id,
        symbol,
        current_qty,
        trade_date,
        broker_sellable_qty=broker_sellable_qty,
        broker_volume_today=broker_volume_today,
        broker_query_ok=broker_query_ok,
    )
    return int(summary["sellable_qty"] or 0)


# ---------------------------------------------------------------------------
# Phase B-15：初始仓位分数（差距报告 2.5 "分批入场"止血）
# ---------------------------------------------------------------------------


def _coerce_initial_size_fraction(raw: Any) -> float:
    """解析 action_policy.initial_size_fraction 为合法的分数。

    非数字 / <=0 / >1 一律回退 1.0，保持向后兼容的"一次性建满仓"行为。
    """
    if raw is None:
        return 1.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 1.0
    if not (0.0 < value <= 1.0):
        return 1.0
    return value


_CENT = Decimal("0.01")
_DEC_ZERO = Decimal("0.00")


def _to_decimal_exact(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return _DEC_ZERO


def estimate_buy_fees(
    gross_amount: Decimal | float | str,
    *,
    commission_rate: Decimal | float | None = None,
    transfer_fee_rate: Decimal | float | None = None,
    min_commission: Decimal | float | None = None,
) -> Decimal:
    """估算单笔买单交易成本（佣金 + 过户费，按分保守向上取整；A 股买入无印花税）。

    使用配置中的真实费率与最低佣金（而非固定现金保留比例）。
    """
    gross = _to_decimal_exact(gross_amount)
    if gross <= 0:
        return _DEC_ZERO
    rate = _to_decimal_exact(
        settings.paper_trading_sweep_sell_commission_rate
        if commission_rate is None
        else commission_rate
    )
    transfer = _to_decimal_exact(
        settings.paper_trading_sweep_sell_transfer_fee_rate
        if transfer_fee_rate is None
        else transfer_fee_rate
    )
    min_c = _to_decimal_exact(
        settings.paper_trading_sweep_sell_min_commission
        if min_commission is None
        else min_commission
    ).quantize(_CENT, rounding=ROUND_CEILING)
    commission = max((gross * rate).quantize(_CENT, rounding=ROUND_CEILING), min_c)
    transfer_fee = (gross * transfer).quantize(_CENT, rounding=ROUND_CEILING)
    return (commission + transfer_fee).quantize(_CENT, rounding=ROUND_CEILING)


def estimate_buy_fees_float(gross_amount: float) -> float:
    return float(estimate_buy_fees(gross_amount))


def estimate_buy_cash_cost(
    quantity: int,
    price: float | Decimal,
    *,
    include_buy_fees: bool = True,
) -> Decimal:
    """计算买入 ``quantity`` 股所需的总现金（成交额 + 可选买入手续费）。"""
    if quantity <= 0:
        return _DEC_ZERO
    px = _to_decimal_exact(price)
    if px <= 0:
        return _DEC_ZERO
    notional = (Decimal(quantity) * px).quantize(_CENT, rounding=ROUND_CEILING)
    if not include_buy_fees:
        return notional
    return (notional + estimate_buy_fees(notional)).quantize(
        _CENT, rounding=ROUND_CEILING
    )


def max_buy_qty_for_cash(
    spendable_cash: float | Decimal,
    price: float | Decimal,
    lot_size: int,
    *,
    include_buy_fees: bool = True,
) -> int:
    """在不超过 ``spendable_cash`` 的前提下，计算最大可买整手股数（含真实交易费用）。"""
    if lot_size <= 0:
        return 0
    cash = _to_decimal_exact(spendable_cash)
    px = _to_decimal_exact(price)
    if cash <= 0 or px <= 0:
        return 0
    lot_cost = px * Decimal(lot_size)
    if lot_cost <= 0:
        return 0
    max_lots = int((cash / lot_cost).to_integral_value(rounding=ROUND_DOWN))
    if max_lots <= 0:
        return 0
    if not include_buy_fees:
        return max_lots * lot_size
    # 从无费上限向下精确微调（通常 0~2 步即可收敛，高价/极大手数也用二分保底）
    if estimate_buy_cash_cost(max_lots * lot_size, px, include_buy_fees=True) <= cash:
        return max_lots * lot_size
    lo = 0
    hi = max_lots - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate_buy_cash_cost(mid * lot_size, px, include_buy_fees=True) <= cash:
            lo = mid
        else:
            hi = mid - 1
    return lo * lot_size


def _parse_hhmm(raw: str | None, default: tuple[int, int] = (10, 0)) -> tuple[int, int]:
    text = str(raw or "").strip()
    if ":" not in text:
        return default
    parts = text.split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return default
    hh, mm = int(parts[0]), int(parts[1])
    if not (0 <= hh <= 23 and 0 <= mm <= 59) or (hh == 0 and mm == 0):
        return default
    return hh, mm


def parse_open_window_buy_budget_policy(
    action_policy: dict[str, Any] | None,
    *,
    max_positions: int | None = None,
) -> dict[str, Any]:
    """解析开盘早段单票累计新增买入预算策略（默认关闭，不影响非目标组）。"""
    policy = action_policy if isinstance(action_policy, dict) else {}
    raw = policy.get("open_window_buy_budget")
    if not isinstance(raw, dict) or not bool(raw.get("enabled", False)):
        return {
            "enabled": False,
            "end_time": "10:00",
            "end_hour": 10,
            "end_minute": 0,
            "divisor": max(1, int(max_positions or 1)),
        }
    end_hour, end_minute = _parse_hhmm(raw.get("end_time"), default=(10, 0))
    raw_divisor = raw.get("divisor")
    if (
        raw_divisor is not None
        and not isinstance(raw_divisor, bool)
        and isinstance(raw_divisor, (int, float))
        and int(raw_divisor) >= 1
    ):
        divisor = int(raw_divisor)
    else:
        divisor = max(1, int(max_positions or 1))
    return {
        "enabled": True,
        "end_time": f"{end_hour:02d}:{end_minute:02d}",
        "end_hour": end_hour,
        "end_minute": end_minute,
        "divisor": divisor,
    }


def normalize_decision_time_cst(
    value: datetime | str | None,
) -> datetime | None:
    """将决策/订单时间规范化到上海时区（Asia/Shanghai）。"""
    if value is None:
        return None
    cst = ZoneInfo("Asia/Shanghai")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    elif isinstance(value, datetime):
        dt = value
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(cst)


def is_decision_in_open_window(
    decision_time: datetime | str | None,
    *,
    end_hour: int = 10,
    end_minute: int = 0,
) -> bool:
    """判断决策时点（上海时间）是否严格早于早段截止时间（t < 10:00）。"""
    dt_cst = normalize_decision_time_cst(decision_time)
    if dt_cst is None:
        return False
    return (dt_cst.hour, dt_cst.minute, dt_cst.second, dt_cst.microsecond) < (
        int(end_hour),
        int(end_minute),
        0,
        0,
    )


def trade_matches_trade_date(trade: Any, trade_date: str) -> bool:
    """跨 PostgreSQL（aware UTC）与 SQLite（naive UTC）判断买单是否属于指定交易日。"""
    target = str(trade_date or "").strip()[:10]
    if not target:
        return False
    extra = getattr(trade, "extra", None)
    if isinstance(extra, dict):
        sb = extra.get("sizing_basis")
        if isinstance(sb, dict) and sb.get("trade_date"):
            return str(sb["trade_date"])[:10] == target
    idem = str(getattr(trade, "idempotency_key", "") or "")
    compact = target.replace("-", "")
    if compact and f"_{compact}_" in idem:
        return True
    ts = getattr(trade, "submitted_at", None) or getattr(trade, "created_at", None)
    dt_cst = normalize_decision_time_cst(ts)
    if dt_cst is not None:
        return dt_cst.date().isoformat() == target
    return False


def _actual_trade_buy_fee(trade: Any) -> Decimal | None:
    extra = getattr(trade, "extra", None)
    if isinstance(extra, dict):
        fees = extra.get("execution_fees")
        if isinstance(fees, dict) and fees.get("status") == "actual":
            raw_total = fees.get("total_fee")
            if raw_total is not None:
                try:
                    val = _to_decimal_exact(raw_total)
                    if val > _DEC_ZERO:
                        return val.quantize(_CENT, rounding=ROUND_CEILING)
                except Exception:  # noqa: BLE001
                    pass
    comm = getattr(trade, "commission", None)
    if comm is not None:
        try:
            val = _to_decimal_exact(comm)
            if val > _DEC_ZERO:
                return val.quantize(_CENT, rounding=ROUND_CEILING)
        except Exception:  # noqa: BLE001
            pass
    return None


def compute_trade_open_window_budget_cost(
    trade: Any,
    *,
    include_buy_fees: bool = True,
    exclude_unfilled_for_retry: bool = False,
) -> Decimal:
    """计算单笔买单在早段累计新增预算中已消耗/仍占用的含费金额。

    语义（§8.6 #2）：
    - 成交部分（filled_quantity）永久消耗早段额度（含实费或估算买费）；
    - 未成交部分（remaining = quantity - filled_quantity）：
      - 仍活跃/待撤未确认/提交不确定（submitted / pending / new / accepted /
        partially_filled / pending_cancel / submission_unknown / bridge_error）
        且未被子单接管（非 retry_terminated / 非 exclude_unfilled_for_retry）时
        全额占用早段预算；
      - 确认撤销/过期/拒单（cancelled / partially_cancelled / expired / rejected /
        price_rejected）立即释放未成交部分，仅保留已成交部分。
    """
    status = str(getattr(trade, "order_status", "") or "").strip().lower()
    qty = max(0, int(getattr(trade, "quantity", 0) or 0))
    filled_qty = max(0, min(qty, int(getattr(trade, "filled_quantity", 0) or 0)))
    rem_qty = max(0, qty - filled_qty)
    sub_px = _to_decimal_exact(getattr(trade, "submitted_price", 0.0) or 0.0)
    fill_px = _to_decimal_exact(getattr(trade, "filled_price", 0.0) or 0.0)
    if fill_px <= _DEC_ZERO:
        fill_px = sub_px

    filled_notional = (
        (Decimal(filled_qty) * fill_px).quantize(_CENT, rounding=ROUND_CEILING)
        if filled_qty > 0 and fill_px > _DEC_ZERO
        else _DEC_ZERO
    )

    confirmed_unfilled_released = status in {
        "rejected",
        "price_rejected",
        "cancelled",
        "canceled",
        "expired",
        "partially_cancelled",
        "partially_canceled",
        "filled",
    }
    unfilled_occupied = (
        rem_qty > 0
        and sub_px > _DEC_ZERO
        and not confirmed_unfilled_released
        and not exclude_unfilled_for_retry
        and not _is_trade_retry_terminated(trade)
    )
    rem_notional = (
        (Decimal(rem_qty) * sub_px).quantize(_CENT, rounding=ROUND_CEILING)
        if unfilled_occupied
        else _DEC_ZERO
    )
    total_notional = (filled_notional + rem_notional).quantize(
        _CENT, rounding=ROUND_CEILING
    )
    if total_notional <= _DEC_ZERO:
        return _DEC_ZERO
    if not include_buy_fees:
        return total_notional
    est_fee = estimate_buy_fees(total_notional)
    actual_fee = _actual_trade_buy_fee(trade) if filled_qty > 0 else None
    if actual_fee is not None and not unfilled_occupied:
        fee = actual_fee
    elif actual_fee is not None:
        fee = max(actual_fee, est_fee)
    else:
        fee = est_fee
    return (total_notional + fee).quantize(_CENT, rounding=ROUND_CEILING)


def compute_buy_quantity(
    *,
    price: float,
    portfolio_value: float,
    available_cash: float,
    max_position_pct: float | None,
    reserved_cash: float,
    current_position_value: float,
    initial_size_fraction: float,
    lot_size: int,
    capital_hold: float = 0.0,
    open_buy_exposure: float = 0.0,
    include_buy_fees: bool = True,
    open_window_symbol_remaining: float | Decimal | None = None,
) -> dict[str, Any]:
    """统一 daily / intraday / retry 的买入 qty 计算（稳定权益 + 逐笔现金 + 真实费用 + 早段分笔预算）。

    核心规则：
    - ``portfolio_value`` 为本批稳定账户权益（同批多笔买单间不因现金消耗而衰减）；
      ``available_cash`` 为本批剩余可委托现金（每笔买单发出后逐笔扣除成交额+费用）；
    - ``capital_hold``：账户级利润锁定 + 保留额 + 在途变现占用（Profit Sweep）；
      从 ``portfolio_value`` 与 ``available_cash`` 扣减一次（默认 0 保持历史行为）；
    - ``max_position_pct=None`` 表示取消全天单票比例上限（仅受现金、早段预算与一手约束）；
      生效时 OPEN 按 ``initial_size_fraction`` 缩放，ADD 扣除 ``current_position_value + open_buy_exposure``；
    - ``open_window_symbol_remaining``：非 None 时表示开盘早段该标的剩余累计新增含费预算，
      与账户剩余可委托现金及单票比例上限共同取最小值，绝不借钱或跨票/跨 tick 扩额；
    - ``include_buy_fees=True``（默认）按真实费率/最低佣金/过户费校验现金，不借钱、不跳 100 股一手；
    - 显式返回 ``block_outcome``（``position_limit_blocked`` vs ``cash_blocked``）和完整资金依据。
    """
    hold = max(0.0, float(capital_hold or 0.0))
    effective_portfolio = max(0.0, float(portfolio_value) - hold)
    existing_pos_val = max(0.0, float(current_position_value or 0.0))
    open_exp_val = max(0.0, float(open_buy_exposure or 0.0))
    total_symbol_exposure = existing_pos_val + open_exp_val
    is_open = total_symbol_exposure <= 0.0
    fraction = _coerce_initial_size_fraction(initial_size_fraction) if is_open else 1.0
    position_cap_enabled = max_position_pct is not None
    open_window_cap_enabled = open_window_symbol_remaining is not None
    open_window_rem_dec = (
        max(_DEC_ZERO, _to_decimal_exact(open_window_symbol_remaining))
        if open_window_cap_enabled
        else None
    )

    if position_cap_enabled:
        pct = max(0.0, float(max_position_pct))
        base_max_invest: float | None = pct * effective_portfolio
        if is_open:
            scaled_max_invest: float | None = base_max_invest * fraction
            remaining_invest: float | None = max(0.0, scaled_max_invest)
        else:
            scaled_max_invest = base_max_invest
            remaining_invest = max(0.0, base_max_invest - total_symbol_exposure)
    else:
        base_max_invest = None
        if is_open and fraction < 1.0:
            scaled_max_invest = effective_portfolio * fraction
            remaining_invest = max(0.0, scaled_max_invest)
        else:
            scaled_max_invest = None
            remaining_invest = None

    spendable_cash_dec = max(
        _DEC_ZERO,
        _to_decimal_exact(available_cash)
        - _to_decimal_exact(reserved_cash)
        - _to_decimal_exact(hold),
    )
    spendable_cash = float(spendable_cash_dec)

    if price <= 0 or lot_size <= 0:
        return {
            "qty": 0,
            "is_open": is_open,
            "applied_fraction": fraction,
            "position_cap_enabled": position_cap_enabled,
            "base_max_invest": base_max_invest,
            "scaled_max_invest": scaled_max_invest,
            "remaining_invest": remaining_invest,
            "current_position_value": existing_pos_val,
            "open_buy_exposure": open_exp_val,
            "total_symbol_exposure": total_symbol_exposure,
            "max_by_pct": 0 if remaining_invest is not None else None,
            "max_by_cash": 0,
            "max_by_open_window": 0 if open_window_cap_enabled else None,
            "open_window_budget_blocked": False,
            "spendable_cash": spendable_cash,
            "capital_hold": hold,
            "effective_portfolio": effective_portfolio,
            "estimated_notional": 0.0,
            "estimated_buy_fee": 0.0,
            "estimated_cash_cost": 0.0,
            "min_lot_notional": 0.0,
            "min_lot_cash_cost": 0.0,
            "include_buy_fees": include_buy_fees,
            "block_outcome": DISPATCH_OUTCOME_PRICE_INVALID,
            "block_reason": "价格或最小交易单位无效",
        }

    px_dec = _to_decimal_exact(price)
    lot_notional_dec = (px_dec * Decimal(lot_size)).quantize(_CENT, rounding=ROUND_CEILING)
    min_lot_cash_cost_dec = estimate_buy_cash_cost(
        lot_size, px_dec, include_buy_fees=include_buy_fees
    )

    if remaining_invest is not None:
        rem_dec = _to_decimal_exact(remaining_invest)
        max_by_pct: int | None = (
            int((rem_dec / (px_dec * Decimal(lot_size))).to_integral_value(rounding=ROUND_DOWN))
            * lot_size
        )
        max_by_pct = max(0, max_by_pct)
    else:
        max_by_pct = None

    max_by_cash = max_buy_qty_for_cash(
        spendable_cash_dec,
        px_dec,
        lot_size,
        include_buy_fees=include_buy_fees,
    )
    if open_window_rem_dec is not None:
        max_by_open_window: int | None = max_buy_qty_for_cash(
            open_window_rem_dec,
            px_dec,
            lot_size,
            include_buy_fees=include_buy_fees,
        )
    else:
        max_by_open_window = None

    qty = max_by_cash
    if max_by_pct is not None:
        qty = min(qty, max_by_pct)
    if max_by_open_window is not None:
        qty = min(qty, max_by_open_window)
    qty = max(0, qty)

    est_notional_dec = (Decimal(qty) * px_dec).quantize(_CENT, rounding=ROUND_CEILING) if qty > 0 else _DEC_ZERO
    est_fee_dec = (
        estimate_buy_fees(est_notional_dec) if (qty > 0 and include_buy_fees) else _DEC_ZERO
    )
    est_cash_cost_dec = (est_notional_dec + est_fee_dec).quantize(
        _CENT, rounding=ROUND_CEILING
    )

    block_outcome: str | None = None
    block_reason: str | None = None
    open_window_budget_blocked = False
    if qty <= 0:
        if max_by_cash <= 0:
            block_outcome = DISPATCH_OUTCOME_CASH_BLOCKED
            block_reason = (
                f"剩余可委托现金不足一手（spendable_cash={spendable_cash:.2f}, "
                f"一手含费需={float(min_lot_cash_cost_dec):.2f}, price={price}）"
            )
        elif max_by_pct is not None and max_by_pct <= 0:
            block_outcome = DISPATCH_OUTCOME_POSITION_LIMIT_BLOCKED
            block_reason = (
                f"单票仓位上限剩余额度不足一手（base_max_invest={base_max_invest or 0.0:.2f}, "
                f"existing_exposure={total_symbol_exposure:.2f}, "
                f"remaining_invest={remaining_invest or 0.0:.2f}, "
                f"一手需={float(lot_notional_dec):.2f}, price={price}）"
            )
        elif max_by_open_window is not None and max_by_open_window <= 0:
            block_outcome = DISPATCH_OUTCOME_POSITION_LIMIT_BLOCKED
            open_window_budget_blocked = True
            block_reason = (
                f"早段单票累计新增预算不足一手（open_window_remaining={float(open_window_rem_dec or _DEC_ZERO):.2f}, "
                f"一手含费需={float(min_lot_cash_cost_dec):.2f}, price={price}）"
            )

    return {
        "qty": qty,
        "is_open": is_open,
        "applied_fraction": fraction,
        "position_cap_enabled": position_cap_enabled,
        "base_max_invest": base_max_invest,
        "scaled_max_invest": scaled_max_invest,
        "remaining_invest": remaining_invest,
        "current_position_value": existing_pos_val,
        "open_buy_exposure": open_exp_val,
        "total_symbol_exposure": total_symbol_exposure,
        "max_by_pct": max_by_pct,
        "max_by_cash": max_by_cash,
        "max_by_open_window": max_by_open_window,
        "open_window_budget_blocked": open_window_budget_blocked,
        "spendable_cash": spendable_cash,
        "capital_hold": hold,
        "effective_portfolio": effective_portfolio,
        "estimated_notional": float(est_notional_dec),
        "estimated_buy_fee": float(est_fee_dec),
        "estimated_cash_cost": float(est_cash_cost_dec),
        "min_lot_notional": float(lot_notional_dec),
        "min_lot_cash_cost": float(min_lot_cash_cost_dec),
        "include_buy_fees": include_buy_fees,
        "block_outcome": block_outcome,
        "block_reason": block_reason,
    }


# ---------------------------------------------------------------------------
# 2026-08-31 委托行为修正：独立信号族 / 占槽 / 派单 outcome / entry thesis
# ---------------------------------------------------------------------------
#
# 背景见 docs/harness/paper-trading-order-behavior-correction-plan-20260831.md。
# 本段只放 daily / intraday 共享的纯函数与常量，禁止在两处各写一份语义实现。

ENTRY_THESIS_VERSION = 1
DISPATCH_VERSION = 1

# 派单 outcome 全集：任何最终为 OPEN/ADD 的决策必须以其中之一收口，
# 禁止 tick/daily finalize 后仍为 pending_dispatch。
DISPATCH_OUTCOME_ORDERED = "ordered"
DISPATCH_OUTCOME_SUBMISSION_UNKNOWN = "submission_unknown"
DISPATCH_OUTCOME_ORDER_REJECTED = "order_rejected"
DISPATCH_OUTCOME_ALREADY_POSITION = "already_position"
DISPATCH_OUTCOME_CAPACITY_BLOCKED = "capacity_blocked"
DISPATCH_OUTCOME_POSITION_SYNC_FAILED = "position_sync_failed"
DISPATCH_OUTCOME_COOLDOWN = "cooldown"
DISPATCH_OUTCOME_OPEN_ORDER_EXISTS = "open_order_exists"
DISPATCH_OUTCOME_WINDOW_BLOCKED = "window_blocked"
DISPATCH_OUTCOME_LOAD_GUARD_BLOCKED = "load_guard_blocked"
DISPATCH_OUTCOME_PRICE_INVALID = "price_invalid"
DISPATCH_OUTCOME_CASH_BLOCKED = "cash_blocked"
DISPATCH_OUTCOME_POSITION_LIMIT_BLOCKED = "position_limit_blocked"
DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT = "order_service_no_result"
DISPATCH_OUTCOME_ORDER_GATE_BLOCKED = "order_gate_blocked"
DISPATCH_OUTCOME_TIME_STOP_EXIT = "time_stop_exit"
DISPATCH_OUTCOME_IDEMPOTENT_REPLAY = "idempotent_replay"
DISPATCH_OUTCOME_PENDING_DISPATCH = "pending_dispatch"
# 仅退出侧：查询成功但确认卖不出。具体原因放 reason_detail，不得拿来表示查询失败。
DISPATCH_OUTCOME_NO_SELLABLE_QTY = "no_sellable_qty"
# 仅退出侧：当日已有提交不确定的卖单，禁止再发一笔。
DISPATCH_OUTCOME_UNCERTAIN_SELL_BLOCKED = "uncertain_sell_blocked"
# T8a：当日该证券的涨停排队买单已因超时被真实撤单，当日不再买入（OPEN/ADD）。
DISPATCH_OUTCOME_LIMIT_UP_HOLD_EXPIRED = "limit_up_hold_expired"

DISPATCH_BLOCKED_OUTCOMES = frozenset(
    {
        DISPATCH_OUTCOME_LIMIT_UP_HOLD_EXPIRED,
        DISPATCH_OUTCOME_ALREADY_POSITION,
        DISPATCH_OUTCOME_CAPACITY_BLOCKED,
        DISPATCH_OUTCOME_POSITION_SYNC_FAILED,
        DISPATCH_OUTCOME_COOLDOWN,
        DISPATCH_OUTCOME_OPEN_ORDER_EXISTS,
        DISPATCH_OUTCOME_WINDOW_BLOCKED,
        DISPATCH_OUTCOME_LOAD_GUARD_BLOCKED,
        DISPATCH_OUTCOME_PRICE_INVALID,
        DISPATCH_OUTCOME_CASH_BLOCKED,
        DISPATCH_OUTCOME_POSITION_LIMIT_BLOCKED,
        DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT,
        DISPATCH_OUTCOME_ORDER_GATE_BLOCKED,
        DISPATCH_OUTCOME_TIME_STOP_EXIT,
        DISPATCH_OUTCOME_IDEMPOTENT_REPLAY,
        DISPATCH_OUTCOME_NO_SELLABLE_QTY,
        DISPATCH_OUTCOME_UNCERTAIN_SELL_BLOCKED,
    }
)

# 派单 outcome 固定 key 集合：不适用字段可为 null，但 key 不得因分支漂移。
DISPATCH_FIELD_KEYS = (
    "version",
    "outcome",
    "action",
    "decision_time",
    "resolved_at",
    "occupied_before",
    "occupied_after",
    "occupied_symbols",
    "max_positions",
    "open_or_uncertain_buy_symbols",
    "trade_id",
    "order_status",
    "price",
    "quantity",
    "reason_detail",
    "sizing_basis",
)

ENTRY_THESIS_FIELD_KEYS = (
    "version",
    "primary_trigger",
    "raw_trigger_codes",
    "independent_signal_families",
    "selected_trigger_by_family",
    "weighted_contributions",
    "strategy_horizons",
    "holding_day_unit",
    "effective_horizon_days",
    "effective_horizon_source",
)

HOLDING_DAY_UNIT_TRADING_DAY = "trading_day"

# 占槽买单状态集合：在 _OPEN_BUY_ORDER_STATUSES 之上额外纳入 bridge_error —— 该
# 状态代表"提交结果不确定"，订单可能已在 broker 侧形成持仓，必须占槽直到下次
# strict sync/reconcile 给出确定结论。
SLOT_OCCUPYING_BUY_STATUSES = _OPEN_BUY_ORDER_STATUSES | {"bridge_error"}
# filled 不是"未终结订单"，不能进入占槽买单查询（否则历史已成交买单会永久占槽）。
# 但本批 OPEN 若 bridge 立即返回 filled，必须立刻加入 batch_reserved。
BATCH_RESERVE_BUY_STATUSES = SLOT_OCCUPYING_BUY_STATUSES | {"filled"}


def build_mutex_group_mapping(members: list[Any]) -> dict[str, str]:
    """从**冻结 members**构建 {strategy_code: mutex_group} 映射。

    只接纳非空字符串；未配置 mutex_group 的成员不出现在映射中（聚合器把未上榜
    策略视为各自独立的信号族）。
    """
    mapping: dict[str, str] = {}
    for member in members or []:
        code = str(getattr(member, "strategy_code", "") or "").strip()
        if not code:
            continue
        group = getattr(member, "mutex_group", None)
        if group is None:
            continue
        text = str(group).strip()
        if not text:
            continue
        mapping[code] = text
    return mapping


def build_entry_thesis(
    *,
    aggregated_detail: dict[str, Any],
    hunt_results: list[Any],
    frozen_mutex_groups: dict[str, str] | None = None,
    strategy_horizon_provider: Any = None,
    fallback_time_stop_days: int = 0,
) -> dict[str, Any]:
    """由聚合 detail 的 T2 字段构建统一 entry thesis（daily/intraday 共享）。

    - ``primary_trigger``：沿用聚合器 top_hunt_code（加权贡献最高者）；
    - ``independent_signal_families`` / ``selected_trigger_by_family`` /
      ``weighted_contributions`` 直接复用聚合器输出（同族已去重）；
    - ``effective_horizon_days``：primary trigger 的 meta.time_stop_days；
      缺失时回退冻结组级 ``action_policy.time_stop_days``；
      不采用最大/加权 horizon（plan §3.5 冻结）。
    - ``strategy_horizons``：所有 triggered 策略各自的 meta 阈值，仅审计用。
    """
    detail = dict(aggregated_detail or {})
    raw_trigger_codes: list[str] = []
    status_by_code: dict[str, str] = {}
    score_by_code: dict[str, float] = {}
    for item in hunt_results or []:
        code = str(getattr(item, "strategy_code", "") or "").strip()
        if not code:
            continue
        status = getattr(item, "status", None)
        status_text = str(getattr(status, "value", status) or "").strip()
        status_by_code[code] = status_text
        if status_text == "triggered":
            raw_trigger_codes.append(code)
        score = getattr(item, "score", None)
        try:
            score_by_code[code] = float(score) if score is not None else 0.0
        except (TypeError, ValueError):
            score_by_code[code] = 0.0

    families = [
        str(item)
        for item in (detail.get("triggered_signal_families") or [])
        if str(item)
    ]
    selected_by_family = {
        str(k): str(v)
        for k, v in (detail.get("selected_trigger_by_family") or {}).items()
        if k is not None and v is not None
    }
    weighted_contributions = {
        str(k): float(v)
        for k, v in (detail.get("weighted_contributions") or {}).items()
        if k is not None
    }
    if not families:
        # 无 mutex 映射 / 老快照：退化为"每个触发策略自身一族"，与聚合器口径一致。
        families = sorted(set(raw_trigger_codes))
        selected_by_family = {code: code for code in families}
        if not weighted_contributions:
            weighted_contributions = {
                code: round(score_by_code.get(code, 0.0), 6) for code in families
            }

    primary_trigger = str(detail.get("top_hunt_code") or "").strip() or None

    strategy_horizons: dict[str, int | None] = {}
    if strategy_horizon_provider is not None:
        for code in raw_trigger_codes:
            try:
                meta = strategy_horizon_provider(code)
            except Exception:  # noqa: BLE001 — 审计字段不得阻断下单
                meta = None
            days = getattr(meta, "time_stop_days", None) if meta is not None else None
            try:
                strategy_horizons[code] = int(days) if days is not None else None
            except (TypeError, ValueError):
                strategy_horizons[code] = None

    effective_days: int | None = None
    effective_source: str | None = None
    if primary_trigger:
        primary_days = strategy_horizons.get(primary_trigger)
        if primary_days is not None and int(primary_days) > 0:
            effective_days = int(primary_days)
            effective_source = "primary_trigger"
    if effective_days is None:
        try:
            fallback = int(fallback_time_stop_days or 0)
        except (TypeError, ValueError):
            fallback = 0
        if fallback > 0:
            effective_days = fallback
            effective_source = "primary_trigger"

    return {
        "version": ENTRY_THESIS_VERSION,
        "primary_trigger": primary_trigger,
        "raw_trigger_codes": raw_trigger_codes,
        "independent_signal_families": families,
        "selected_trigger_by_family": selected_by_family,
        "weighted_contributions": weighted_contributions,
        "strategy_horizons": strategy_horizons,
        "holding_day_unit": HOLDING_DAY_UNIT_TRADING_DAY,
        "effective_horizon_days": effective_days,
        "effective_horizon_source": effective_source,
    }


def build_dispatch_payload(
    *,
    outcome: str,
    action: str,
    decision_time: str | None = None,
    occupied_before: int | None = None,
    occupied_after: int | None = None,
    occupied_symbols: list[str] | None = None,
    max_positions: int | None = None,
    open_or_uncertain_buy_symbols: list[str] | None = None,
    trade_id: int | None = None,
    order_status: str | None = None,
    price: float | None = None,
    quantity: int | None = None,
    reason_detail: str | None = None,
    sizing_basis: dict[str, Any] | None = None,
    resolved_at: str | None = None,
) -> dict[str, Any]:
    """构造 ``DecisionSnapshot.extra.dispatch`` 固定 key 载荷。"""
    if resolved_at is None:
        resolved_at = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(
            timespec="seconds"
        )
    return {
        "version": DISPATCH_VERSION,
        "outcome": outcome,
        "action": action,
        "decision_time": decision_time,
        "resolved_at": resolved_at,
        "occupied_before": occupied_before,
        "occupied_after": occupied_after,
        "occupied_symbols": sorted(set(occupied_symbols or [])),
        "max_positions": max_positions,
        "open_or_uncertain_buy_symbols": sorted(
            set(open_or_uncertain_buy_symbols or [])
        ),
        "trade_id": trade_id,
        "order_status": order_status,
        "price": price,
        "quantity": quantity,
        "reason_detail": reason_detail,
        "sizing_basis": dict(sizing_basis) if isinstance(sizing_basis, dict) else None,
    }


def classify_exit_order_outcome(trade: Any) -> str:
    """按已落库卖单状态收口退出派单结果。无订单视为订单服务无结果。"""
    if trade is None:
        return DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT
    status = str(getattr(trade, "order_status", "") or "").strip().lower()
    if not status:
        return DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT
    if status in {"rejected", "price_rejected"}:
        return DISPATCH_OUTCOME_ORDER_REJECTED
    if status in {"bridge_error", "submission_unknown"}:
        return DISPATCH_OUTCOME_SUBMISSION_UNKNOWN
    return DISPATCH_OUTCOME_ORDERED


def close_exit_dispatch(
    service: "PaperTradingService",
    session_id: int,
    symbol: str,
    decision_time: datetime | None,
    *,
    action: str,
    outcome: str,
    reason_detail: str | None = None,
    trade: Any = None,
    price: float | None = None,
    quantity: int | None = None,
) -> bool:
    """把退出/减仓派单结果写到同一 decision_time 的决策快照。

    只把卖单链接到 ``final_action`` 为 exit/reduce 的行。查不到行时才按本次
    action 补一行；禁止按同日最新行猜测，避免再把卖单挂到无关的 ADD 决策。
    写入失败只记错误，不把异常抛回卖出循环。
    """
    if decision_time is None or not symbol:
        logger.error(
            "exit dispatch skipped: missing decision_time or symbol | session=%s symbol=%s outcome=%s",
            session_id,
            symbol,
            outcome,
        )
        return False
    decision_time_iso = (
        decision_time.isoformat()
        if hasattr(decision_time, "isoformat")
        else str(decision_time)
    )
    trade_id = getattr(trade, "id", None) if trade is not None else None
    try:
        trade_id = int(trade_id) if trade_id is not None else None
    except (TypeError, ValueError):
        trade_id = None
    payload = build_dispatch_payload(
        outcome=outcome,
        action=action,
        decision_time=decision_time_iso,
        trade_id=trade_id,
        order_status=(
            str(getattr(trade, "order_status", "") or "") or None
            if trade is not None
            else None
        ),
        price=price,
        quantity=quantity,
        reason_detail=reason_detail,
    )
    link_id = None
    if trade_id is not None and outcome in {
        DISPATCH_OUTCOME_ORDERED,
        DISPATCH_OUTCOME_SUBMISSION_UNKNOWN,
    }:
        link_id = trade_id
    try:
        existing = (
            service.db.query(DecisionSnapshot)
            .filter(
                DecisionSnapshot.context_type == "paper_trading",
                DecisionSnapshot.context_id == session_id,
                DecisionSnapshot.symbol == symbol,
                DecisionSnapshot.decision_time == decision_time,
            )
            .order_by(DecisionSnapshot.id.desc())
            .first()
        )
        promote_final_action: str | None = None
        if existing is not None and str(existing.final_action or "") not in {
            "exit",
            "reduce",
        }:
            # R9/X1 契约修订（2026-10-20，方案 §8.4）：真实下单（ordered /
            # submission_unknown）发生在非 exit/reduce 行上时，改写该行
            # final_action 并链接卖单——X3 修复后 time-stop/avoid 退出派单落在
            # HOLD/BLOCK_NEW_ENTRY 行，旧行为导致卖单零链接、A2x 空集通过。
            # blocked outcome 不改写（不下单就不是退出决策）；仍按精确
            # decision_time 命中，禁止跨行猜（10-12 型错链防护不变）。
            if link_id is not None:
                promote_final_action = action
                payload = {
                    **payload,
                    "original_final_action": str(existing.final_action or ""),
                }
            else:
                link_id = None
        return bool(
            service.snapshot.merge_decision_snapshot_extra(
                session_id,
                symbol,
                decision_time,
                {"dispatch": payload},
                create_if_missing=existing is None,
                final_action=action if existing is None else promote_final_action,
                linked_trade_id=link_id,
            )
        )
    except Exception:  # noqa: BLE001 — 派单收口失败不得阻断已发生的卖出
        logger.error(
            "exit dispatch write failed | session=%s symbol=%s outcome=%s",
            session_id,
            symbol,
            outcome,
            exc_info=True,
        )
        try:
            service.db.rollback()
        except Exception:  # noqa: BLE001
            logger.error("exit dispatch rollback failed", exc_info=True)
        return False


def resolve_slot_occupying_buy_statuses() -> set[str]:
    """占槽买单状态集合（含 bridge_error 等提交不确定态）。"""
    return set(SLOT_OCCUPYING_BUY_STATUSES)


def is_slot_occupying_buy_status(status: str | None) -> bool:
    """买单状态是否占持仓槽位。

    零成交且确定终态（rejected / price_rejected / cancelled / expired）不占槽。
    """
    text = _to_normalized_text(status)
    if not text:
        return False
    return text in SLOT_OCCUPYING_BUY_STATUSES


def occupying_buy_orders_from_broker_orders(
    items: list[Any] | None,
) -> list[dict[str, Any]]:
    """从 broker ``query_orders_strict`` 结果提取占槽买单明细（含未成交股数与限价）。"""
    from app.services.paper_trading_accounting import _normalize_symbol

    orders: list[dict[str, Any]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        side = str(item.get("order_side") or item.get("side") or "").strip().upper()
        if side not in {"BUY", "B", "1"}:
            continue
        status = str(item.get("order_status") or "").strip().lower()
        if not is_slot_occupying_buy_status(status):
            continue
        symbol = _normalize_symbol(item.get("symbol"))
        if not symbol:
            continue
        raw_order = item.get("raw_order") if isinstance(item.get("raw_order"), dict) else {}
        qty_raw = (
            item.get("requested_quantity")
            or item.get("quantity")
            or item.get("volume")
            or raw_order.get("volume")
            or 0
        )
        filled_raw = (
            item.get("filled_quantity")
            or item.get("filled_volume")
            or raw_order.get("filled_volume")
            or 0
        )
        price_raw = (
            item.get("limit_price")
            or item.get("price")
            or raw_order.get("price")
            or 0.0
        )
        try:
            qty = max(0, int(float(qty_raw or 0)))
        except (TypeError, ValueError):
            qty = 0
        try:
            filled = max(0, int(float(filled_raw or 0)))
        except (TypeError, ValueError):
            filled = 0
        try:
            price = max(0.0, float(price_raw or 0.0))
        except (TypeError, ValueError):
            price = 0.0
        orders.append(
            {
                "symbol": symbol,
                "order_status": status,
                "provider_order_id": str(
                    item.get("provider_order_id") or item.get("order_id") or ""
                ).strip(),
                "client_order_id": str(
                    item.get("client_order_id") or raw_order.get("cl_ord_id") or ""
                ).strip(),
                "quantity": qty,
                "filled_quantity": filled,
                "remaining_quantity": max(0, qty - filled),
                "price": price,
            }
        )
    return orders


def occupying_buy_symbols_from_broker_orders(items: list[Any] | None) -> set[str]:
    """从 broker ``query_orders_strict`` 结果提取占槽买单 symbol。"""
    return {
        str(order["symbol"])
        for order in occupying_buy_orders_from_broker_orders(items)
        if order.get("symbol")
    }


SIGNAL_AUDIT_COUNTER_KEYS = (
    "signal_ensemble.raw_triggered",
    "signal_ensemble.independent_triggered",
    "signal_ensemble.mutex_suppressed",
    "score_audit.unknown_triggered",
)

LOCAL_POSITION_PROJECTED_QTY_KEY = "local_position_projected_qty"


def record_signal_audit_counters(incr: Any, detail: dict[str, Any] | None) -> None:
    payload = detail or {}
    incr(
        "signal_ensemble.raw_triggered",
        int(payload.get("raw_triggered_hunt_count") or 0),
    )
    incr(
        "signal_ensemble.independent_triggered",
        int(payload.get("independent_triggered_hunt_count") or 0),
    )
    incr(
        "signal_ensemble.mutex_suppressed",
        len(payload.get("mutex_suppressed_trigger_codes") or []),
    )
    incr(
        "score_audit.unknown_triggered",
        int(payload.get("score_method_unknown_count") or 0),
    )


def should_reserve_batch_slot(status: str | None) -> bool:
    """本批 OPEN 落库后是否立即加入 ``batch_reserved``。

    含 ``filled``：立即成交已形成持仓，但本地 PaperPosition 要等下次
    strict sync 才可见，必须在本批内占槽。
    """
    text = _to_normalized_text(status)
    if not text:
        return False
    return text in BATCH_RESERVE_BUY_STATUSES


def attach_pending_entry_fields(
    extra: dict[str, Any] | None,
    *,
    action: str,
    decision_time: datetime | None,
    entry_thesis: dict[str, Any] | None,
) -> dict[str, Any]:
    """评估阶段给 OPEN/ADD 快照写入 pending_dispatch 与 entry_thesis。"""
    merged = dict(extra or {})
    if entry_thesis:
        existing_thesis = merged.get("entry_thesis")
        if isinstance(existing_thesis, dict):
            merged["entry_thesis"] = {**existing_thesis, **entry_thesis}
        else:
            merged["entry_thesis"] = dict(entry_thesis)
    decision_time_iso = None
    if decision_time is not None:
        decision_time_iso = (
            decision_time.isoformat()
            if hasattr(decision_time, "isoformat")
            else str(decision_time)
        )
    merged["dispatch"] = build_dispatch_payload(
        outcome=DISPATCH_OUTCOME_PENDING_DISPATCH,
        action=action,
        decision_time=decision_time_iso,
        reason_detail="评估完成，等待派单收口",
    )
    return merged


def count_holding_trading_days(
    calendar: set[str] | list[str],
    buy_date: str,
    trade_date: str,
) -> int:
    """统计 ``(buy_date, trade_date]`` 内交易日数量。

    周五买入、周一检查等于 1。buy_date == trade_date 时为 0。
    """
    start = str(buy_date)[:10]
    end = str(trade_date)[:10]
    return sum(1 for day in calendar if start < str(day)[:10] <= end)


def persist_time_stop_exit_detail(
    service: "PaperTradingService",
    session_id: int,
    trade: Any,
    symbol: str,
    detail: dict[str, Any],
) -> None:
    """把 time-stop 审计写到卖单 extra 与**入场决策快照** extra.time_stop。

    2026-10-12 盘后 D2：原先按 ``(symbol, trade_date)`` 猜「同日最新快照」，会把
    退出审计写到同日无关的 ADD 决策行上（10-12 ``decision 2537411`` 被写入卖单
    ``15479`` 所属 lot 的 time_stop）。现在按 ``detail["entry_buy_trade_id"]``
    对应的入场决策行精确写入，并记录 ``exit_trade_id`` 以便反向追溯。
    """
    extra = trade.extra if isinstance(getattr(trade, "extra", None), dict) else {}
    payload = {**dict(detail), "exit_trade_id": getattr(trade, "id", None)}
    trade.extra = {**extra, "time_stop": payload}
    try:
        service.db.commit()
    except Exception:
        service.db.rollback()
        logger.error("time_stop trade extra 写入失败", exc_info=True)
        return
    entry_buy_trade_id = detail.get("entry_buy_trade_id")
    if entry_buy_trade_id is None:
        logger.warning(
            "time_stop 缺 entry_buy_trade_id，入场决策快照未写入 | session=%s "
            "symbol=%s exit_trade=%s",
            session_id,
            symbol,
            getattr(trade, "id", None),
        )
        return
    try:
        written = service.snapshot.merge_decision_snapshot_extra_for_linked_trade(
            session_id,
            int(entry_buy_trade_id),
            {"time_stop": payload},
        )
    except Exception:
        service.db.rollback()
        logger.error("time_stop 决策快照写入失败", exc_info=True)
        return
    if not written:
        logger.warning(
            "time_stop 入场决策快照未命中 | session=%s symbol=%s "
            "entry_buy_trade_id=%s exit_trade=%s",
            session_id,
            symbol,
            entry_buy_trade_id,
            getattr(trade, "id", None),
        )


def inspect_trade_calendar_result(result: Any) -> dict[str, Any]:
    """把 provider 交易日历结果规范为 time-stop fail-closed 所需字段。"""
    query_info = getattr(result, "query_info", None) or {}
    available = bool(getattr(result, "available", False))
    coverage_complete = bool(query_info.get("coverage_complete"))
    dates = {str(item)[:10] for item in (getattr(result, "data", None) or []) if item}
    source = str(query_info.get("calendar_source") or query_info.get("source") or "")
    status = getattr(getattr(result, "status", None), "value", None) or (
        "ok" if available and coverage_complete else "unavailable"
    )
    return {
        "available": available,
        "coverage_complete": coverage_complete and available,
        "dates": dates,
        "source": source,
        "status": str(status),
        "actual_min_date": query_info.get("actual_min_date"),
        "actual_max_date": query_info.get("actual_max_date"),
    }
