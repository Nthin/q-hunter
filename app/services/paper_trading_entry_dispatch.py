"""OPEN/ADD 入场派单的槽位硬约束与 outcome 收口（2026-08-31 委托行为修正）。

背景（详见 ``docs/harness/paper-trading-order-behavior-correction-plan-20260831.md``）：

- T3：``max_positions`` 此前只统计本地已持仓标的，其它 symbol 的未终结 / 状态
  不确定买单不占槽，跨 tick 反复发出不同 symbol 的 OPEN，导致 12/21 个日快照
  突破上限 10。
- T4：OPEN/ADD 决策落库后，派单阶段多个 ``continue`` / ``break`` 分支只打日志，
  不更新决策快照结果；tail 已真实触发 20 次、13 次 OPEN，但 0 次关联订单，
  外部无法判断失败点。

本模块提供 **daily / intraday 共用**的一处实现，禁止两侧各写一份族计数或
槽位判定：

- :class:`EntrySlotGate`：订单执行门 + strict 持仓刷新 + 行锁 + batch 占槽集合；
- :func:`execute_entry_dispatch`：遍历候选决策，逐笔收口 outcome 并写回快照。

不变量（plan §3.1 / §3.4）：

.. code-block:: text

    occupied_symbols = 已持仓 symbol ∪ 未终结买单 symbol ∪ 提交不确定买单 symbol
    len(occupied_symbols) <= max_positions
    actionable = ordered + submission_unknown + Σ blocked.<reason>
    finalize 后 pending_dispatch == 0
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text as sa_text

from app.db.models import PaperPosition, PaperTradingSession
from app.domain.trading_constants import _LOT_SIZE
from app.services.paper_trading_accounting import extract_trusted_account_capital
from app.services.paper_trading_helpers import (
    DISPATCH_FIELD_KEYS,
    DISPATCH_OUTCOME_ALREADY_POSITION,
    DISPATCH_OUTCOME_CAPACITY_BLOCKED,
    DISPATCH_OUTCOME_CASH_BLOCKED,
    DISPATCH_OUTCOME_LIMIT_UP_HOLD_EXPIRED,
    DISPATCH_OUTCOME_OPEN_ORDER_EXISTS,
    DISPATCH_OUTCOME_ORDERED,
    DISPATCH_OUTCOME_ORDER_GATE_BLOCKED,
    DISPATCH_OUTCOME_ORDER_REJECTED,
    DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT,
    DISPATCH_OUTCOME_PENDING_DISPATCH,
    DISPATCH_OUTCOME_POSITION_SYNC_FAILED,
    DISPATCH_OUTCOME_SUBMISSION_UNKNOWN,
    DISPATCH_OUTCOME_TIME_STOP_EXIT,
    DISPATCH_OUTCOME_IDEMPOTENT_REPLAY,
    LOCAL_POSITION_PROJECTED_QTY_KEY,
    _coerce_initial_size_fraction,
    _is_trade_retry_terminated,
    build_dispatch_payload,
    is_limit_up_hold_expired_trade,
    compute_buy_quantity,
    compute_trade_open_window_budget_cost,
    estimate_buy_cash_cost,
    estimate_buy_fees,
    is_decision_in_open_window,
    is_slot_occupying_buy_status,
    normalize_decision_time_cst,
    parse_open_window_buy_budget_policy,
    should_reserve_batch_slot,
)
from app.services.strategy_runtime import compute_reserved_cash

_CENT = Decimal("0.01")
_DEC_ZERO = Decimal("0.00")
OPEN_WINDOW_BUDGET_MANIFEST_KEY = "open_window_buy_budget_state"


def _d2(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value.quantize(_CENT, rounding=ROUND_CEILING)
    try:
        return Decimal(str(value or 0)).quantize(_CENT, rounding=ROUND_CEILING)
    except Exception:  # noqa: BLE001
        return _DEC_ZERO


def _d_exact(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value or 0))
    except Exception:  # noqa: BLE001
        return _DEC_ZERO


def _load_persisted_open_window_cash_base(
    manifest: Any,
    trade_date: str | None,
) -> Decimal | None:
    if not isinstance(manifest, dict) or not trade_date:
        return None
    bucket = manifest.get(OPEN_WINDOW_BUDGET_MANIFEST_KEY)
    if not isinstance(bucket, dict):
        return None
    entry = bucket.get(str(trade_date)[:10])
    if not isinstance(entry, dict):
        return None
    raw = entry.get("cash_base")
    if raw is None or isinstance(raw, bool):
        return None
    val = _d_exact(raw)
    if not val.is_finite() or val <= _DEC_ZERO:
        return None
    return val.quantize(_CENT)


def _is_trade_originated_in_open_window(
    trade: Any,
    *,
    end_hour: int,
    end_minute: int,
) -> bool:
    extra = getattr(trade, "extra", None)
    if isinstance(extra, dict):
        sb = extra.get("sizing_basis")
        if isinstance(sb, dict):
            if isinstance(sb.get("open_window_budget_applied"), bool):
                return bool(sb["open_window_budget_applied"])
            if sb.get("open_window_decision_time_cst"):
                return is_decision_in_open_window(
                    sb.get("open_window_decision_time_cst"),
                    end_hour=end_hour,
                    end_minute=end_minute,
                )
    ts = getattr(trade, "submitted_at", None) or getattr(trade, "created_at", None)
    return is_decision_in_open_window(ts, end_hour=end_hour, end_minute=end_minute)


def _trade_matches_broker_open_order(
    trade: Any,
    broker_provider_ids: set[str],
    broker_client_ids: set[str],
) -> bool:
    bridge_id = str(getattr(trade, "bridge_order_id", "") or "").strip()
    if bridge_id and bridge_id in broker_provider_ids:
        return True
    idem_key = str(getattr(trade, "idempotency_key", "") or "").strip()
    if idem_key and idem_key in broker_client_ids:
        return True
    return False


class EntryBatchSizingContext:
    """同一买入批次内的资金上下文：稳定权益与逐笔剩余可委托现金严格分离，并支持开盘早段单票累计新增预算。

    不变量：
    - ``batch_equity`` 与 ``effective_equity`` 在整批内恒定不变（同一账户门内、
      卖出/对账后、第一笔买单前由可信 broker 快照取得，``capital_hold`` 只扣一次）；
    - ``remaining_spendable_cash`` 按每笔有效买单（ordered / submission_unknown）
      的 ``qty * price + buy_fee`` 逐笔扣减，绝不为负；
    - 拒单（rejected / price_rejected）与幂等重放不扣减现金；
    - ADD/重试同时扣除已有持仓市值与未终结买单未成交敞口，避免挤爆单票比例上限；
    - 当 ``open_window_buy_budget.enabled=True`` 且决策时点（上海时间）严格早于截止时间（如 10:00）时：
      每只证券当日早段累计新增买入（含在途、部分成交与买费，确认撤销仅释放未成交部分）
      不得超过 ``open_window_cash_base / divisor``；跨 tick/ADD/重试/重启共享持久基数与累计消耗，
      09:59 迟派或重试不得扩大原预算，10:00 起新合规决策不再受该早段分笔限制。
    """

    def __init__(
        self,
        *,
        batch_equity: float | Decimal,
        broker_available_cash: float | Decimal,
        broker_frozen_cash: float | Decimal | None = None,
        capital_hold: float | Decimal = 0.0,
        reserved_cash: float | Decimal = 0.0,
        max_position_pct: float | None = 0.2,
        initial_size_fraction: float = 1.0,
        lot_size: int = _LOT_SIZE,
        broker_open_buy_orders: Sequence[dict[str, Any]] | None = None,
        unfrozen_open_buy_reserve: float | Decimal = 0.0,
        unfrozen_reserve_by_trade_id: dict[int, Decimal] | None = None,
        include_buy_fees: bool = True,
        trade_date: str | None = None,
        open_window_policy: dict[str, Any] | None = None,
        open_window_cash_base: float | Decimal | None = None,
        open_window_cash_base_persisted: bool = False,
        open_window_cash_base_source: str = "disabled",
    ) -> None:
        self.batch_equity: Decimal = max(_DEC_ZERO, _d2(batch_equity))
        self.broker_available_cash: Decimal = max(_DEC_ZERO, _d2(broker_available_cash))
        self.broker_frozen_cash: Decimal | None = (
            None
            if broker_frozen_cash is None
            else max(_DEC_ZERO, _d2(broker_frozen_cash))
        )
        self.capital_hold: Decimal = max(_DEC_ZERO, _d2(capital_hold))
        self.effective_equity: Decimal = max(
            _DEC_ZERO, (self.batch_equity - self.capital_hold).quantize(_CENT)
        )
        self.reserved_cash: Decimal = max(_DEC_ZERO, _d2(reserved_cash))
        self.unfrozen_open_buy_reserve: Decimal = max(
            _DEC_ZERO, _d2(unfrozen_open_buy_reserve)
        )
        self.unfrozen_reserve_by_trade_id: dict[int, Decimal] = {
            int(k): max(_DEC_ZERO, _d2(v))
            for k, v in (unfrozen_reserve_by_trade_id or {}).items()
        }
        self.initial_spendable_cash: Decimal = max(
            _DEC_ZERO,
            (
                self.broker_available_cash
                - self.reserved_cash
                - self.capital_hold
                - self.unfrozen_open_buy_reserve
            ).quantize(_CENT),
        )
        self.remaining_spendable_cash: Decimal = self.initial_spendable_cash
        self.max_position_pct: float | None = (
            None if max_position_pct is None else float(max_position_pct)
        )
        self.initial_size_fraction: float = _coerce_initial_size_fraction(
            initial_size_fraction
        )
        self.lot_size: int = int(lot_size or _LOT_SIZE)
        self.include_buy_fees: bool = bool(include_buy_fees)
        self.broker_open_buy_orders: list[dict[str, Any]] = list(
            broker_open_buy_orders or []
        )
        self.trade_date: str | None = str(trade_date)[:10] if trade_date else None
        self.open_window_policy: dict[str, Any] = dict(
            open_window_policy
            or {
                "enabled": False,
                "end_time": "10:00",
                "end_hour": 10,
                "end_minute": 0,
                "divisor": 1,
            }
        )
        if open_window_cash_base is not None:
            base_val = _d_exact(open_window_cash_base)
            self.open_window_cash_base: Decimal | None = (
                base_val.quantize(_CENT) if base_val > _DEC_ZERO else None
            )
        elif self.open_window_policy.get("enabled") and self.initial_spendable_cash > _DEC_ZERO:
            self.open_window_cash_base = self.initial_spendable_cash
        else:
            self.open_window_cash_base = None
        self.open_window_cash_base_persisted: bool = bool(
            open_window_cash_base_persisted and self.open_window_cash_base is not None
        )
        self.open_window_cash_base_source: str = (
            open_window_cash_base_source
            if self.open_window_policy.get("enabled")
            else "disabled"
        )
        self._in_memory_open_window_consumed: dict[str, list[tuple[int | None, Decimal]]] = {}
        self.batch_orders_consumed: int = 0
        self.batch_notional_consumed: Decimal = _DEC_ZERO
        self.batch_fee_consumed: Decimal = _DEC_ZERO

    @classmethod
    def from_account_capital(
        cls,
        *,
        account_capital: dict[str, Any],
        group: Any,
        capital_hold: float | Decimal = 0.0,
        local_open_buy_trades: Sequence[Any] | None = None,
        broker_open_buy_orders: Sequence[dict[str, Any]] | None = None,
        lot_size: int = _LOT_SIZE,
        include_buy_fees: bool = True,
        trade_date: str | None = None,
        session: Any = None,
    ) -> EntryBatchSizingContext:
        batch_equity = max(0.0, float(account_capital["total_equity"]))
        broker_available_cash = max(0.0, float(account_capital["available_cash"]))
        raw_frozen = account_capital.get("frozen_cash")
        broker_frozen_cash: float | None = (
            None if raw_frozen is None else max(0.0, float(raw_frozen))
        )
        hold = max(0.0, float(capital_hold or 0.0))
        effective_equity = max(0.0, batch_equity - hold)
        risk_budget = getattr(group, "risk_budget", None)
        reserved_cash = compute_reserved_cash(risk_budget, effective_equity)
        action_policy = getattr(group, "action_policy", None) or {}
        initial_size_fraction = _coerce_initial_size_fraction(
            action_policy.get("initial_size_fraction")
        )
        raw_max_pct = getattr(group, "max_position_pct", 0.2)
        max_position_pct = None if raw_max_pct is None else float(raw_max_pct)
        open_window_policy = parse_open_window_buy_budget_policy(
            action_policy,
            max_positions=getattr(group, "max_positions", None),
        )

        broker_orders = list(broker_open_buy_orders or [])
        broker_provider_ids = {
            str(o.get("provider_order_id") or "").strip()
            for o in broker_orders
            if str(o.get("provider_order_id") or "").strip()
        }
        broker_client_ids = {
            str(o.get("client_order_id") or "").strip()
            for o in broker_orders
            if str(o.get("client_order_id") or "").strip()
        }
        # broker_available_cash 已扣除 broker 侧已受理活跃买单的冻结现金；
        # 仅对本地存在但未出现在 broker 活跃单中的未终结/不确定买单保守补扣预留。
        unfrozen_total = _DEC_ZERO
        unfrozen_by_id: dict[int, Decimal] = {}
        for trade in local_open_buy_trades or []:
            if _is_trade_retry_terminated(trade):
                continue
            if _trade_matches_broker_open_order(
                trade, broker_provider_ids, broker_client_ids
            ):
                continue
            rem_qty = max(
                0,
                int(getattr(trade, "quantity", 0) or 0)
                - int(getattr(trade, "filled_quantity", 0) or 0),
            )
            px = float(getattr(trade, "submitted_price", 0.0) or 0.0)
            if rem_qty <= 0 or px <= 0:
                continue
            cost = estimate_buy_cash_cost(
                rem_qty, px, include_buy_fees=include_buy_fees
            )
            if cost > 0:
                unfrozen_total += cost
                tid = getattr(trade, "id", None)
                if tid is not None:
                    unfrozen_by_id[int(tid)] = cost

        persisted_base = (
            _load_persisted_open_window_cash_base(
                getattr(session, "input_manifest", None), trade_date
            )
            if open_window_policy.get("enabled")
            else None
        )
        initial_spendable = max(
            _DEC_ZERO,
            (
                _d2(broker_available_cash)
                - _d2(reserved_cash)
                - _d2(hold)
                - unfrozen_total
            ).quantize(_CENT),
        )
        if not open_window_policy.get("enabled"):
            ow_base = None
            ow_persisted = False
            ow_source = "disabled"
        elif persisted_base is not None:
            ow_base = persisted_base
            ow_persisted = True
            ow_source = "persisted_manifest"
        elif initial_spendable > _DEC_ZERO:
            ow_base = initial_spendable
            ow_persisted = False
            ow_source = "first_valid_batch_spendable_cash"
        else:
            ow_base = None
            ow_persisted = False
            ow_source = "zero_or_unavailable"

        return cls(
            batch_equity=batch_equity,
            broker_available_cash=broker_available_cash,
            broker_frozen_cash=broker_frozen_cash,
            capital_hold=hold,
            reserved_cash=reserved_cash,
            max_position_pct=max_position_pct,
            initial_size_fraction=initial_size_fraction,
            lot_size=lot_size,
            broker_open_buy_orders=broker_orders,
            unfrozen_open_buy_reserve=unfrozen_total,
            unfrozen_reserve_by_trade_id=unfrozen_by_id,
            include_buy_fees=include_buy_fees,
            trade_date=trade_date,
            open_window_policy=open_window_policy,
            open_window_cash_base=ow_base,
            open_window_cash_base_persisted=ow_persisted,
            open_window_cash_base_source=ow_source,
        )

    def sync_persisted_open_window_cash_base(
        self,
        session: Any,
        trade_date: str | None = None,
    ) -> None:
        """在行锁内重读持久早段现金基数，防止并发/跨 worker 各自取不同基数。"""
        if not self.open_window_policy.get("enabled"):
            return
        td = str(trade_date or self.trade_date or "")[:10]
        if not td:
            return
        persisted = _load_persisted_open_window_cash_base(
            getattr(session, "input_manifest", None), td
        )
        if persisted is not None:
            self.open_window_cash_base = persisted
            self.open_window_cash_base_persisted = True
            self.open_window_cash_base_source = "persisted_manifest"

    def compute_symbol_open_window_used(
        self,
        symbol: str,
        today_buy_trades: Sequence[Any] | None = None,
        *,
        exclude_trade_id: int | None = None,
    ) -> Decimal:
        """汇总某标的在今日早段已成交及仍占用的累计新增买单含费成本（去重）。"""
        end_hour = int(self.open_window_policy.get("end_hour", 10))
        end_minute = int(self.open_window_policy.get("end_minute", 0))
        used = _DEC_ZERO
        seen_trade_ids: set[int] = set()
        seen_provider_ids: set[str] = set()
        seen_client_ids: set[str] = set()

        for trade in today_buy_trades or []:
            if getattr(trade, "symbol", None) != symbol:
                continue
            tid = getattr(trade, "id", None)
            if tid is not None:
                seen_trade_ids.add(int(tid))
            bridge_id = str(getattr(trade, "bridge_order_id", "") or "").strip()
            idem_key = str(getattr(trade, "idempotency_key", "") or "").strip()
            if bridge_id:
                seen_provider_ids.add(bridge_id)
            if idem_key:
                seen_client_ids.add(idem_key)
            if not _is_trade_originated_in_open_window(
                trade, end_hour=end_hour, end_minute=end_minute
            ):
                continue
            exclude_unfilled = (
                exclude_trade_id is not None
                and tid is not None
                and int(tid) == int(exclude_trade_id)
            )
            used += compute_trade_open_window_budget_cost(
                trade,
                include_buy_fees=self.include_buy_fees,
                exclude_unfilled_for_retry=exclude_unfilled,
            )

        # 未匹配到本地买单记录的 broker 活跃买单保守计入占用
        for broker_order in self.broker_open_buy_orders:
            if str(broker_order.get("symbol") or "") != symbol:
                continue
            pid = str(broker_order.get("provider_order_id") or "").strip()
            cid = str(broker_order.get("client_order_id") or "").strip()
            if (pid and pid in seen_provider_ids) or (cid and cid in seen_client_ids):
                continue
            rem_qty = max(0, int(broker_order.get("remaining_quantity") or 0))
            px = float(broker_order.get("price") or 0.0)
            if rem_qty > 0 and px > 0:
                used += estimate_buy_cash_cost(
                    rem_qty, px, include_buy_fees=self.include_buy_fees
                )

        # 本批内存已消耗但尚未出现在 today_buy_trades 中的记录（纯单测无 DB 时生效）
        for mem_tid, mem_cost in self._in_memory_open_window_consumed.get(symbol, []):
            if mem_tid is not None and mem_tid in seen_trade_ids:
                continue
            used += mem_cost

        return used.quantize(_CENT, rounding=ROUND_CEILING)

    def compute_open_buy_exposure(
        self,
        symbol: str,
        price: float,
        local_open_buy_trades: Sequence[Any] | None,
        *,
        exclude_trade_id: int | None = None,
    ) -> float:
        """计算该标的当前所有未终结/不确定买单的未成交敞口（本地与 broker 去重）。"""
        seen_provider_ids: set[str] = set()
        seen_client_ids: set[str] = set()
        exposure = 0.0
        for trade in local_open_buy_trades or []:
            if getattr(trade, "symbol", None) != symbol:
                continue
            tid = getattr(trade, "id", None)
            if exclude_trade_id is not None and tid is not None and int(tid) == int(exclude_trade_id):
                continue
            if _is_trade_retry_terminated(trade):
                continue
            bridge_id = str(getattr(trade, "bridge_order_id", "") or "").strip()
            idem_key = str(getattr(trade, "idempotency_key", "") or "").strip()
            if bridge_id:
                seen_provider_ids.add(bridge_id)
            if idem_key:
                seen_client_ids.add(idem_key)
            rem_qty = max(
                0,
                int(getattr(trade, "quantity", 0) or 0)
                - int(getattr(trade, "filled_quantity", 0) or 0),
            )
            if rem_qty <= 0:
                continue
            order_px = max(float(getattr(trade, "submitted_price", 0.0) or 0.0), float(price or 0.0))
            exposure += rem_qty * order_px

        for broker_order in self.broker_open_buy_orders:
            if str(broker_order.get("symbol") or "") != symbol:
                continue
            pid = str(broker_order.get("provider_order_id") or "").strip()
            cid = str(broker_order.get("client_order_id") or "").strip()
            if (pid and pid in seen_provider_ids) or (cid and cid in seen_client_ids):
                continue
            rem_qty = max(0, int(broker_order.get("remaining_quantity") or 0))
            if rem_qty <= 0:
                continue
            order_px = max(float(broker_order.get("price") or 0.0), float(price or 0.0))
            exposure += rem_qty * order_px
        return exposure

    def effective_remaining_cash(
        self, *, release_reserve_for_trade_id: int | None = None
    ) -> Decimal:
        cash = self.remaining_spendable_cash
        if release_reserve_for_trade_id is not None:
            released = self.unfrozen_reserve_by_trade_id.get(
                int(release_reserve_for_trade_id), _DEC_ZERO
            )
            if released > 0:
                cash = (cash + released).quantize(_CENT)
        return max(_DEC_ZERO, cash)

    def size_order(
        self,
        *,
        symbol: str,
        price: float,
        current_position_qty: int,
        local_open_buy_trades: Sequence[Any] | None = None,
        is_add: bool = False,
        exclude_trade_id: int | None = None,
        over_capacity_existing_positions: bool = False,
        decision_time: datetime | str | None = None,
        today_buy_trades: Sequence[Any] | None = None,
        force_open_window_budget: bool = False,
        max_open_window_symbol_budget: float | Decimal | None = None,
    ) -> dict[str, Any]:
        """按本批稳定权益、当前剩余可委托现金与开盘早段累计新增预算计算买入数量与资金依据。"""
        pos_qty = max(0, int(current_position_qty or 0))
        current_position_value = pos_qty * float(price) if price and price > 0 else 0.0
        open_buy_exposure = self.compute_open_buy_exposure(
            symbol,
            price,
            local_open_buy_trades,
            exclude_trade_id=exclude_trade_id,
        )
        cash_before = self.effective_remaining_cash(
            release_reserve_for_trade_id=exclude_trade_id
        )

        ow_enabled = bool(self.open_window_policy.get("enabled", False))
        end_hour = int(self.open_window_policy.get("end_hour", 10))
        end_minute = int(self.open_window_policy.get("end_minute", 0))
        ow_divisor = max(1, int(self.open_window_policy.get("divisor", 1)))
        decision_cst = normalize_decision_time_cst(decision_time)
        ow_applied = bool(
            ow_enabled
            and (
                force_open_window_budget
                or is_decision_in_open_window(
                    decision_cst, end_hour=end_hour, end_minute=end_minute
                )
            )
        )

        ow_symbol_budget_dec: Decimal | None = None
        ow_symbol_used_dec: Decimal | None = None
        ow_symbol_remaining_dec: Decimal | None = None
        if ow_applied:
            if self.open_window_cash_base is not None and self.open_window_cash_base > _DEC_ZERO:
                ow_symbol_budget_dec = self.open_window_cash_base / Decimal(ow_divisor)
                if max_open_window_symbol_budget is not None:
                    cap_dec = _d_exact(max_open_window_symbol_budget)
                    if cap_dec >= _DEC_ZERO:
                        ow_symbol_budget_dec = min(ow_symbol_budget_dec, cap_dec)
                ow_symbol_used_dec = self.compute_symbol_open_window_used(
                    symbol,
                    today_buy_trades,
                    exclude_trade_id=exclude_trade_id,
                )
                ow_symbol_remaining_dec = max(
                    _DEC_ZERO, ow_symbol_budget_dec - ow_symbol_used_dec
                )
            else:
                ow_symbol_budget_dec = _DEC_ZERO
                ow_symbol_used_dec = _DEC_ZERO
                ow_symbol_remaining_dec = _DEC_ZERO

        # effective_equity 与 cash_before 均已一次性扣除 capital_hold / reserved_cash，
        # 避免重复扣减。
        result = compute_buy_quantity(
            price=price,
            portfolio_value=float(self.effective_equity),
            available_cash=float(cash_before),
            max_position_pct=self.max_position_pct,
            reserved_cash=0.0,
            current_position_value=current_position_value,
            initial_size_fraction=1.0 if is_add else self.initial_size_fraction,
            lot_size=self.lot_size,
            capital_hold=0.0,
            open_buy_exposure=open_buy_exposure,
            include_buy_fees=self.include_buy_fees,
            open_window_symbol_remaining=ow_symbol_remaining_dec if ow_applied else None,
        )
        if (
            ow_applied
            and result["qty"] <= 0
            and result.get("open_window_budget_blocked")
            and ow_symbol_budget_dec is not None
        ):
            result["block_reason"] = (
                f"早段单票累计新增预算不足一手（基数={float(self.open_window_cash_base or _DEC_ZERO):.2f}/"
                f"{ow_divisor}，单票早段总额={float(ow_symbol_budget_dec):.2f}，"
                f"已用={float(ow_symbol_used_dec or _DEC_ZERO):.2f}，"
                f"剩余={float(ow_symbol_remaining_dec or _DEC_ZERO):.2f}，"
                f"一手含费需={float(result['min_lot_cash_cost']):.2f}，price={price}）"
            )
        sizing_basis = {
            "trade_date": self.trade_date,
            "batch_equity": float(self.batch_equity),
            "capital_hold": float(self.capital_hold),
            "effective_equity": float(self.effective_equity),
            "reserved_cash": float(self.reserved_cash),
            "broker_available_cash": float(self.broker_available_cash),
            "broker_frozen_cash": (
                float(self.broker_frozen_cash)
                if self.broker_frozen_cash is not None
                else None
            ),
            "unfrozen_open_buy_reserve": float(self.unfrozen_open_buy_reserve),
            "remaining_cash_before": float(cash_before),
            "remaining_cash_after": float(cash_before),
            "max_position_pct": self.max_position_pct,
            "position_cap_enabled": bool(result["position_cap_enabled"]),
            "current_position_qty": pos_qty,
            "current_position_value": round(current_position_value, 2),
            "open_buy_exposure": round(open_buy_exposure, 2),
            "total_symbol_exposure": round(float(result["total_symbol_exposure"]), 2),
            "base_max_invest": (
                round(float(result["base_max_invest"]), 2)
                if result["base_max_invest"] is not None
                else None
            ),
            "remaining_invest": (
                round(float(result["remaining_invest"]), 2)
                if result["remaining_invest"] is not None
                else None
            ),
            "max_by_pct": result["max_by_pct"],
            "max_by_cash": result["max_by_cash"],
            "max_by_open_window": result["max_by_open_window"],
            "open_window_budget_enabled": ow_enabled,
            "open_window_budget_applied": ow_applied,
            "open_window_budget_blocked": bool(result["open_window_budget_blocked"]),
            "open_window_decision_time_cst": (
                decision_cst.isoformat() if decision_cst is not None else None
            ),
            "open_window_end_time": str(self.open_window_policy.get("end_time", "10:00")),
            "open_window_divisor": ow_divisor,
            "open_window_cash_base": (
                float(self.open_window_cash_base)
                if self.open_window_cash_base is not None
                else None
            ),
            "open_window_cash_base_source": self.open_window_cash_base_source,
            "open_window_symbol_budget": (
                round(float(ow_symbol_budget_dec), 2)
                if ow_symbol_budget_dec is not None
                else None
            ),
            "open_window_symbol_used_before": (
                round(float(ow_symbol_used_dec), 2)
                if ow_symbol_used_dec is not None
                else None
            ),
            "open_window_symbol_remaining_before": (
                round(float(ow_symbol_remaining_dec), 2)
                if ow_symbol_remaining_dec is not None
                else None
            ),
            "open_window_symbol_used_after": (
                round(float(ow_symbol_used_dec), 2)
                if ow_symbol_used_dec is not None
                else None
            ),
            "open_window_symbol_remaining_after": (
                round(float(ow_symbol_remaining_dec), 2)
                if ow_symbol_remaining_dec is not None
                else None
            ),
            "qty": int(result["qty"]),
            "estimated_notional": float(result["estimated_notional"]),
            "estimated_buy_fee": float(result["estimated_buy_fee"]),
            "estimated_cash_cost": float(result["estimated_cash_cost"]),
            "min_lot_notional": float(result["min_lot_notional"]),
            "min_lot_cash_cost": float(result["min_lot_cash_cost"]),
            "lot_size": self.lot_size,
            "initial_size_fraction": float(result["applied_fraction"]),
            "include_buy_fees": self.include_buy_fees,
            "over_capacity_existing_positions": bool(over_capacity_existing_positions),
        }
        return {
            **result,
            "open_window_budget_applied": ow_applied,
            "sizing_basis": sizing_basis,
        }

    def consume_order(
        self,
        symbol: str,
        quantity: int,
        price: float,
        *,
        release_trade_id: int | None = None,
        open_window_applied: bool = False,
        trade_id: int | None = None,
    ) -> dict[str, Decimal]:
        """订单有效送出（ordered / submission_unknown）后扣减本批剩余现金与费用。"""
        if release_trade_id is not None:
            released = self.unfrozen_reserve_by_trade_id.pop(
                int(release_trade_id), _DEC_ZERO
            )
            if released > 0:
                self.remaining_spendable_cash = (
                    self.remaining_spendable_cash + released
                ).quantize(_CENT)
        qty = max(0, int(quantity or 0))
        px = Decimal(str(price or 0))
        if qty <= 0 or px <= 0:
            return {
                "notional": _DEC_ZERO,
                "fee": _DEC_ZERO,
                "cash_cost": _DEC_ZERO,
                "remaining_cash_after": self.remaining_spendable_cash,
            }
        notional = (Decimal(qty) * px).quantize(_CENT, rounding=ROUND_CEILING)
        fee = estimate_buy_fees(notional) if self.include_buy_fees else _DEC_ZERO
        cash_cost = (notional + fee).quantize(_CENT, rounding=ROUND_CEILING)
        self.remaining_spendable_cash = max(
            _DEC_ZERO, (self.remaining_spendable_cash - cash_cost).quantize(_CENT)
        )
        if open_window_applied and cash_cost > _DEC_ZERO:
            self._in_memory_open_window_consumed.setdefault(symbol, []).append(
                (int(trade_id) if trade_id is not None else None, cash_cost)
            )
        self.batch_orders_consumed += 1
        self.batch_notional_consumed = (
            self.batch_notional_consumed + notional
        ).quantize(_CENT)
        self.batch_fee_consumed = (self.batch_fee_consumed + fee).quantize(_CENT)
        return {
            "notional": notional,
            "fee": fee,
            "cash_cost": cash_cost,
            "remaining_cash_after": self.remaining_spendable_cash,
        }

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 入口决策描述
# ---------------------------------------------------------------------------


@dataclass
class EntryDecision:
    """一条待派发的 OPEN/ADD 决策。

    只承载派单所需的最小信息，便于 daily（15:00 决策）与 intraday（分钟级
    决策）用同一结构进入派单层。
    """

    symbol: str
    action: str  # open | add
    score: float
    trigger_code: str
    entry_thesis: dict[str, Any]
    decision_time: datetime | None = None
    price_getter: Callable[[str], float | None] | None = None
    prev_close: float | None = None
    raw: Any = None


@dataclass
class DispatchCounters:
    """派单运行计数（守恒：actionable = ordered + unknown + Σ blocked）。"""

    actionable: int = 0
    ordered: int = 0
    submission_unknown: int = 0
    blocked: dict[str, int] = field(default_factory=dict)
    pending_after_finalize: int = 0
    ordered_unlinked: int = 0

    def incr_blocked(self, reason: str) -> None:
        self.blocked[reason] = self.blocked.get(reason, 0) + 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "actionable": self.actionable,
            "ordered": self.ordered,
            "submission_unknown": self.submission_unknown,
            "blocked": dict(sorted(self.blocked.items())),
            "pending_after_finalize": self.pending_after_finalize,
            "ordered_unlinked": self.ordered_unlinked,
        }


@dataclass
class SlotState:
    """一次 entry batch 的占槽状态。"""

    max_positions: int
    position_symbols: set[str] = field(default_factory=set)
    open_or_uncertain_buy_symbols: set[str] = field(default_factory=set)
    batch_reserved: set[str] = field(default_factory=set)
    strict_broker_buy_symbols: set[str] = field(default_factory=set)

    @property
    def occupied(self) -> set[str]:
        return (
            self.position_symbols
            | self.open_or_uncertain_buy_symbols
            | self.batch_reserved
            | self.strict_broker_buy_symbols
        )


# ---------------------------------------------------------------------------
# 槽位门
# ---------------------------------------------------------------------------


class EntrySlotGate:
    """入场批次的槽位硬约束门（进程级顺序 + 数据库行锁 + batch 预留）。

    使用顺序（daily / intraday 必须一致）：

    1. ``hold()`` 获取账户下单门（失败 → 全部收口 ``order_gate_blocked``）；
    2. ``strict_refresh()`` 做一次 strict broker 持仓刷新（失败 → 全部收口
       ``position_sync_failed``，禁止把失败解释为空仓）；
    3. 每笔 OPEN/ADD 前进入 ``row_lock()``，在锁内只重载数据库持仓与占槽买单，
        与 ``batch_reserved`` 取并集后裁决；
    4. 落单成功且状态占槽 → 立即加入 ``batch_reserved``。
    """

    def __init__(
        self,
        service: Any,
        session_id: int,
        *,
        max_positions: int,
        holder: str,
        trade_date: str | None = None,
    ) -> None:
        self._service = service
        self._session_id = session_id
        self._holder = holder
        self._trade_date: str | None = str(trade_date)[:10] if trade_date else None
        self.state = SlotState(max_positions=max_positions)
        self.acquired = False
        self.sync_ok = False
        self.last_commit_ok = False
        self.pending_order_notices: list[Any] = []
        self.account_capital: dict[str, Any] | None = None
        self.broker_open_buy_orders: list[dict[str, Any]] = []
        self.local_positions_by_symbol: dict[str, Any] = {}
        self.local_open_buy_trades: list[Any] = []
        self.today_buy_trades: list[Any] = []
        self.sizing_context: EntryBatchSizingContext | None = None
        self.sync_failure_reason: str | None = None
        self.sync_failure_detail: str | None = None

    # ---- 生命周期 --------------------------------------------------------

    @contextmanager
    def hold(self) -> Iterator[bool]:
        """持有账户下单门；yield 是否真正 acquired。

        intraday 的周期很短、漏一轮无代价，因此也使用可重试语义：拿不到门
        不放行（plan §4-T3-3 明确禁止沿用 fail-open 继续买入）。
        """
        from app.services.paper_trading_order_gate import get_order_execution_gate
        from app.services.paper_trading_sweep import resolve_account_id

        gate = get_order_execution_gate(resolve_account_id())
        with gate.try_hold_for_orders(self._holder) as acquired:
            self.acquired = bool(acquired)
            yield self.acquired

    def strict_refresh(
        self,
        *,
        reconcile_first: bool = False,
        require_account_capital: bool = True,
    ) -> bool:
        """一次 strict broker 持仓/账户快照与占槽买单刷新，返回是否成功。

        注意：刷新函数内部会 commit，因此**必须**在任何行锁之前调用。
        """
        self.sync_failure_reason = None
        self.sync_failure_detail = None
        self.account_capital = None
        self.broker_open_buy_orders = []
        self.sizing_context = None

        reconciler = self._service.reconciler
        if reconcile_first:
            try:
                reconciler.reconcile_orders(self._session_id)
            except Exception as exc:  # noqa: BLE001
                self.sync_ok = False
                self.sync_failure_reason = "reconcile_orders_failed"
                self.sync_failure_detail = f"门内订单对账失败: {type(exc).__name__}: {exc}"
                logger.error(
                    "entry slot reconcile_orders failed: session=%s holder=%s err=%s",
                    self._session_id,
                    self._holder,
                    exc,
                    exc_info=True,
                )
                return False

        raw_snapshot: dict[str, Any] | None = None
        if hasattr(reconciler, "sync_positions_strict_with_snapshot"):
            ok_positions, positions, raw_snapshot = (
                reconciler.sync_positions_strict_with_snapshot(self._session_id)
            )
        else:
            ok_positions, positions = reconciler.sync_positions_strict(self._session_id)

        broker_open_orders: list[dict[str, Any]] = []
        if hasattr(reconciler, "load_slot_occupying_buy_orders_strict"):
            ok_slots, local_slots, broker_slots, broker_open_orders = (
                reconciler.load_slot_occupying_buy_orders_strict(self._session_id)
            )
        else:
            ok_slots, local_slots, broker_slots = (
                reconciler.load_slot_occupying_buy_symbols_strict(self._session_id)
            )

        self.sync_ok = bool(ok_positions and ok_slots)
        if not self.sync_ok:
            sync_err = getattr(reconciler, "last_sync_error", None)
            if (
                not ok_positions
                and isinstance(sync_err, tuple)
                and len(sync_err) == 2
                and sync_err[0]
            ):
                self.sync_failure_reason = str(sync_err[0])
                self.sync_failure_detail = str(sync_err[1])
            else:
                self.sync_failure_reason = (
                    "broker_position_sync_failed"
                    if not ok_positions
                    else "broker_orders_sync_failed"
                )
                self.sync_failure_detail = (
                    "broker 持仓/占槽订单 strict 刷新失败，禁止以空仓解释"
                )
            logger.error(
                "entry slot strict refresh failed: session=%s holder=%s "
                "positions_ok=%s slots_ok=%s reason=%s detail=%s（本批全部 fail-closed）",
                self._session_id,
                self._holder,
                ok_positions,
                ok_slots,
                self.sync_failure_reason,
                self.sync_failure_detail,
            )
            return False

        if require_account_capital:
            capital = extract_trusted_account_capital(
                raw_snapshot, require_positions=True
            )
            if not capital.get("ok"):
                self.sync_ok = False
                self.sync_failure_reason = str(
                    capital.get("reason") or "broker_account_capital_invalid"
                )
                self.sync_failure_detail = str(
                    capital.get("detail")
                    or "broker 账户权益/可用现金缺失或非法，禁止按零或旧资金放行"
                )
                logger.error(
                    "entry slot account capital untrusted: session=%s holder=%s reason=%s detail=%s",
                    self._session_id,
                    self._holder,
                    self.sync_failure_reason,
                    self.sync_failure_detail,
                )
                return False
            self.account_capital = capital
        elif isinstance(raw_snapshot, dict):
            capital = extract_trusted_account_capital(
                raw_snapshot, require_positions=True
            )
            if capital.get("ok"):
                self.account_capital = capital

        self.state.position_symbols = {
            str(item.get("symbol"))
            for item in positions
            if item.get("symbol") and int(item.get("quantity") or 0) > 0
        }
        self.state.strict_broker_buy_symbols = set(broker_slots)
        self.state.open_or_uncertain_buy_symbols = set(local_slots) | set(broker_slots)
        self.broker_open_buy_orders = list(broker_open_orders)
        try:
            self.local_positions_by_symbol = reconciler.load_local_positions(
                self._session_id
            )
        except Exception:  # noqa: BLE001
            self.local_positions_by_symbol = {}
        try:
            if hasattr(reconciler, "get_slot_occupying_buy_trades"):
                self.local_open_buy_trades = reconciler.get_slot_occupying_buy_trades(
                    self._session_id
                )
            else:
                self.local_open_buy_trades = reconciler.get_open_buy_trades(
                    self._session_id
                )
        except Exception:  # noqa: BLE001
            self.local_open_buy_trades = []
        return True

    def init_batch_sizing(
        self,
        group: Any,
        *,
        session: Any = None,
        trade_date: str | None = None,
        capital_hold: float | None = None,
        lot_size: int = _LOT_SIZE,
        include_buy_fees: bool = True,
    ) -> EntryBatchSizingContext | None:
        """在 ``strict_refresh()`` 成功后读取 ``capital_hold`` 并构造本批资金上下文。

        严格保证先读 broker 账户快照、后读台账 ``capital_hold``（Profit Sweep 终审硬约束 1）。
        """
        if (
            not self.sync_ok
            or not isinstance(self.account_capital, dict)
            or not self.account_capital.get("ok")
        ):
            self.sizing_context = None
            return None
        if trade_date:
            self._trade_date = str(trade_date)[:10]
        effective_td = self._trade_date
        if session is None:
            try:
                session = self._service.db.get(PaperTradingSession, self._session_id)
            except Exception:  # noqa: BLE001
                session = None
        if capital_hold is None:
            from app.services.paper_trading_sweep import read_account_capital_hold

            capital_hold = read_account_capital_hold(self._service.db)
        ctx = EntryBatchSizingContext.from_account_capital(
            account_capital=self.account_capital,
            group=group,
            capital_hold=capital_hold,
            local_open_buy_trades=self.local_open_buy_trades,
            broker_open_buy_orders=self.broker_open_buy_orders,
            lot_size=lot_size,
            include_buy_fees=include_buy_fees,
            trade_date=effective_td,
            session=session,
        )
        self.sizing_context = ctx
        return ctx

    def persist_open_window_cash_base_if_needed(
        self,
        session: Any,
        trade_date: str | None = None,
        *,
        trade: Any = None,
    ) -> bool:
        """在行锁事务内首次持久化当日早段可交易现金基数（零/未知绝不写入）。"""
        ctx = self.sizing_context
        if ctx is None or not ctx.open_window_policy.get("enabled"):
            return False
        if ctx.open_window_cash_base_persisted:
            return False
        if ctx.open_window_cash_base is None or ctx.open_window_cash_base <= _DEC_ZERO:
            return False
        td = str(trade_date or self._trade_date or ctx.trade_date or "")[:10]
        if not td:
            return False
        db_session = session
        if db_session is None:
            try:
                db_session = self._service.db.get(PaperTradingSession, self._session_id)
            except Exception:  # noqa: BLE001
                db_session = None
        if db_session is None:
            return False
        manifest = dict(getattr(db_session, "input_manifest", None) or {})
        existing = _load_persisted_open_window_cash_base(manifest, td)
        if existing is not None:
            ctx.open_window_cash_base = existing
            ctx.open_window_cash_base_persisted = True
            ctx.open_window_cash_base_source = "persisted_manifest"
            return False
        bucket = dict(manifest.get(OPEN_WINDOW_BUDGET_MANIFEST_KEY) or {})
        divisor = max(1, int(ctx.open_window_policy.get("divisor", 1)))
        per_symbol = (ctx.open_window_cash_base / Decimal(divisor)).quantize(_CENT)
        bucket[td] = {
            "trade_date": td,
            "cash_base": float(ctx.open_window_cash_base),
            "divisor": divisor,
            "end_time": str(ctx.open_window_policy.get("end_time", "10:00")),
            "per_symbol_budget": float(per_symbol),
            "broker_available_cash": float(ctx.broker_available_cash),
            "capital_hold": float(ctx.capital_hold),
            "reserved_cash": float(ctx.reserved_cash),
            "unfrozen_open_buy_reserve": float(ctx.unfrozen_open_buy_reserve),
            "initialized_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
            "source_trade_id": (
                int(getattr(trade, "id"))
                if trade is not None and getattr(trade, "id", None) is not None
                else None
            ),
            "source_symbol": (
                str(getattr(trade, "symbol"))
                if trade is not None and getattr(trade, "symbol", None)
                else None
            ),
        }
        # 仅保留最近 10 个交易日的早段基数，避免 manifest 无限膨胀
        if len(bucket) > 10:
            for old_key in sorted(bucket.keys())[:-10]:
                bucket.pop(old_key, None)
        manifest[OPEN_WINDOW_BUDGET_MANIFEST_KEY] = bucket
        db_session.input_manifest = manifest
        ctx.open_window_cash_base_persisted = True
        ctx.open_window_cash_base_source = "persisted_manifest"
        return True

    @contextmanager
    def row_lock(self) -> Iterator[bool]:
        """在数据库事务内锁定 ``PaperTradingSession`` 行，并重载占槽状态。

        yield 是否成功拿到锁；无论成功失败都在退出时释放（commit / rollback），
        避免行锁泄漏阻塞并发访问。
        """
        db = self._service.db
        acquired = False
        self.last_commit_ok = False
        try:
            dialect = getattr(getattr(db, "bind", None), "dialect", None)
            dialect_name = getattr(dialect, "name", "") if dialect is not None else ""
            if dialect_name == "sqlite":
                row = db.execute(
                    sa_text("SELECT id FROM paper_trading_sessions WHERE id = :sid"),
                    {"sid": self._session_id},
                ).first()
            else:
                row = db.execute(
                    sa_text(
                        "SELECT id FROM paper_trading_sessions WHERE id = :sid FOR UPDATE"
                    ),
                    {"sid": self._session_id},
                ).first()
            acquired = row is not None
            if acquired:
                self._reload_from_db()
            else:
                db.rollback()
            yield acquired
        except Exception:
            self.pending_order_notices.clear()
            try:
                db.rollback()
            except Exception:  # noqa: BLE001 — 释放行锁优先
                logger.debug("entry slot row_lock rollback failed", exc_info=True)
            raise
        else:
            try:
                db.commit()
                self.last_commit_ok = True
            except Exception:  # noqa: BLE001 — 释放行锁优先
                db.rollback()
                self.pending_order_notices.clear()
                logger.warning("entry slot row_lock commit failed", exc_info=True)
            else:
                self.flush_order_notices()

    def _reload_from_db(self) -> None:
        """在行锁内只重载数据库持仓、占槽买单与当日买单/早段基数，不请求 broker。"""
        reconciler = self._service.reconciler
        try:
            local_positions = reconciler.load_local_positions(self._session_id)
            if hasattr(reconciler, "get_slot_occupying_buy_trades"):
                open_buy_trades = reconciler.get_slot_occupying_buy_trades(
                    self._session_id
                )
                slot_symbols = {
                    str(t.symbol) for t in open_buy_trades if getattr(t, "symbol", None)
                }
            else:
                slot_symbols = reconciler.get_slot_occupying_buy_symbols(
                    self._session_id
                )
                open_buy_trades = (
                    reconciler.get_open_buy_trades(self._session_id)
                    if hasattr(reconciler, "get_open_buy_trades")
                    else []
                )
            if self._trade_date and hasattr(reconciler, "get_today_buy_trades"):
                today_buy_trades = reconciler.get_today_buy_trades(
                    self._session_id, self._trade_date
                )
            else:
                today_buy_trades = list(open_buy_trades or [])
        except Exception:  # noqa: BLE001
            logger.error(
                "行锁内本地占槽重载失败 | session=%s",
                self._session_id,
                exc_info=True,
            )
            self.sync_ok = False
            return
        self.local_positions_by_symbol = dict(local_positions or {})
        self.local_open_buy_trades = list(open_buy_trades or [])
        self.today_buy_trades = list(today_buy_trades or [])
        self.state.position_symbols = {
            symbol
            for symbol, pos in local_positions.items()
            if int(getattr(pos, "quantity", 0) or 0) > 0
        }
        self.state.open_or_uncertain_buy_symbols = set(slot_symbols) | set(
            self.state.strict_broker_buy_symbols
        )
        if self.sizing_context is not None and self._trade_date:
            try:
                db_session = self._service.db.get(
                    PaperTradingSession, self._session_id
                )
                if db_session is not None:
                    self.sizing_context.sync_persisted_open_window_cash_base(
                        db_session, self._trade_date
                    )
            except Exception:  # noqa: BLE001
                logger.debug("行锁内同步早段现金基数失败", exc_info=True)

    def queue_order_notice(self, trade: Any) -> None:
        if trade is None or getattr(trade, "_idempotent_replay", False):
            return
        from app.services.order_notifier import OrderNotice

        self.pending_order_notices.append(OrderNotice.from_trade(trade))

    def flush_order_notices(self) -> None:
        from app.services.order_notifier import notify_order_placed

        notices = list(self.pending_order_notices)
        self.pending_order_notices.clear()
        if not self.last_commit_ok:
            return
        for notice in notices:
            notify_order_placed(notice)

    # ---- 裁决 ------------------------------------------------------------

    def reserve(self, symbol: str) -> None:
        """把 symbol 加入本批预留槽位（成交 / 在途 / 不确定均占槽）。"""
        self.state.batch_reserved.add(symbol)


# ---------------------------------------------------------------------------
# 派单执行器
# ---------------------------------------------------------------------------


@dataclass
class DispatchContext:
    """派单执行所需的回调与环境。"""

    service: Any
    session: PaperTradingSession
    trade_date: str
    gate: EntrySlotGate
    counters: DispatchCounters
    slot_label: str
    # (symbol, price) -> int；可选，缺省使用 gate.sizing_context（稳定权益 + 逐笔现金/费用）
    quantity_resolver: Callable[[str, float], int] | None = None
    # 冻结策略组对象；提供时由 gate 在账户门内 strict_refresh 后初始化 EntryBatchSizingContext
    group: Any = None
    # 是否在账户门内先执行 reconcile_orders 再 strict_refresh
    reconcile_before_refresh: bool = False
    # 是否强制校验 broker 账户资金快照可信（默认 True；仅当外部测试显式关闭时放宽）
    require_account_capital: bool = True
    # 门内 sizing_context 就绪回调（供上层同步 state.available_cash 等可观测字段）
    on_batch_sizing_ready: Callable[[EntryBatchSizingContext], None] | None = None
    # 可选前置门禁；返回 None 表示放行，否则返回 blocked reason
    pre_check: Callable[[EntryDecision], str | None] | None = None
    # 现金扣减/观测回调（下单成功后按 qty, price 通知）
    on_ordered: Callable[[str, int, float], None] | None = None
    # 价格获取：intraday 用 gateway 快照价，daily 用收盘价
    price_resolver: Callable[[EntryDecision], float | None] | None = None
    prev_close_resolver: Callable[[EntryDecision], float | None] | None = None


def _write_dispatch(
    ctx: DispatchContext,
    decision: EntryDecision,
    payload: dict[str, Any],
    *,
    commit: bool = True,
    linked_trade_id: int | None = None,
) -> bool:
    """把 dispatch 载荷 merge 进 ``DecisionSnapshot.extra.dispatch``。"""
    try:
        from app.services.paper_trading_generation import generation_patch

        ok = ctx.service.snapshot.merge_decision_snapshot_extra(
            ctx.session.id,
            decision.symbol,
            decision.decision_time,
            {"dispatch": payload, **generation_patch(ctx.session)},
            create_if_missing=True,
            final_action=decision.action,
            commit=commit,
            linked_trade_id=linked_trade_id
            if linked_trade_id is not None
            else payload.get("trade_id"),
        )
        if not ok:
            logger.error(
                "dispatch 写入未命中且无法创建决策快照 | session=%s symbol=%s "
                "decision_time=%s outcome=%s",
                ctx.session.id,
                decision.symbol,
                decision.decision_time,
                payload.get("outcome"),
            )
        return bool(ok)
    except Exception:  # noqa: BLE001 — 仍必须留下 error，不能当健康
        logger.error(
            "dispatch 写入失败 | session=%s symbol=%s outcome=%s",
            ctx.session.id,
            decision.symbol,
            payload.get("outcome"),
            exc_info=True,
        )
        return False


def _resolve_dispatch_trade_id(trade: Any) -> int | None:
    if trade is None:
        return None
    trade_id = getattr(trade, "id", None)
    return int(trade_id) if trade_id is not None else None


def _classify_order_outcome(trade: Any) -> str | None:
    """按落库的 PaperTrade 状态判定 outcome。

    返回 None 表示"订单服务无返回"（调用方收口为 order_service_no_result）。
    """
    status = str(getattr(trade, "order_status", "") or "").strip().lower()
    if not status:
        return None
    if status in {"rejected", "price_rejected"}:
        return DISPATCH_OUTCOME_ORDER_REJECTED
    if is_slot_occupying_buy_status(status):
        # 在途 / 成交 / 提交不确定：对"是否最终买到"仍未定，但订单已真实进入
        # broker，因此统一记为 submission_unknown 之外的 ordered？——plan §3.4
        # 要求 outcome 反映结果：accepted 类记为 ordered，不确定类记为
        # submission_unknown。
        if status in {"bridge_error", "submission_unknown"}:
            return DISPATCH_OUTCOME_SUBMISSION_UNKNOWN
        return DISPATCH_OUTCOME_ORDER_REJECTED if False else "ordered"
    return "ordered"


def execute_entry_dispatch(
    ctx: DispatchContext,
    decisions: Sequence[EntryDecision],
    *,
    pre_blocked: dict[str, int] | None = None,
) -> DispatchCounters:
    """逐笔派发 OPEN/ADD 并收口 outcome。

    每个决策必须以 plan §3.4 枚举的 outcome 之一收口；任何分支（含异常）都
    不允许留下 ``pending_dispatch``。
    """
    counters = ctx.counters
    gate = ctx.gate
    if pre_blocked:
        for reason, count in pre_blocked.items():
            for _ in range(max(0, int(count or 0))):
                counters.actionable += 1
                counters.incr_blocked(reason)

    if not decisions:
        return counters

    with gate.hold() as acquired:
        if not acquired:
            for decision in decisions:
                counters.actionable += 1
                counters.incr_blocked(DISPATCH_OUTCOME_ORDER_GATE_BLOCKED)
                _write_dispatch(
                    ctx,
                    decision,
                    build_dispatch_payload(
                        outcome=DISPATCH_OUTCOME_ORDER_GATE_BLOCKED,
                        action=decision.action,
                        decision_time=(
                            decision.decision_time.isoformat()
                            if decision.decision_time is not None
                            else None
                        ),
                        max_positions=gate.state.max_positions,
                        reason_detail="未获取账户下单门（与结算/其它下单段互斥）",
                    ),
                )
            return counters

        if not gate.strict_refresh(
            reconcile_first=ctx.reconcile_before_refresh,
            require_account_capital=ctx.require_account_capital,
        ):
            failure_detail = (
                gate.sync_failure_detail
                or "broker 持仓/占槽订单 strict 刷新失败，禁止以空仓解释"
            )
            for decision in decisions:
                counters.actionable += 1
                counters.incr_blocked(DISPATCH_OUTCOME_POSITION_SYNC_FAILED)
                _write_dispatch(
                    ctx,
                    decision,
                    build_dispatch_payload(
                        outcome=DISPATCH_OUTCOME_POSITION_SYNC_FAILED,
                        action=decision.action,
                        decision_time=(
                            decision.decision_time.isoformat()
                            if decision.decision_time is not None
                            else None
                        ),
                        max_positions=gate.state.max_positions,
                        reason_detail=failure_detail,
                    ),
                )
            return counters

        if ctx.group is not None and gate.sizing_context is None:
            sizing_ctx = gate.init_batch_sizing(
                ctx.group,
                session=ctx.session,
                trade_date=ctx.trade_date,
            )
            if sizing_ctx is None and ctx.quantity_resolver is None:
                for decision in decisions:
                    counters.actionable += 1
                    counters.incr_blocked(DISPATCH_OUTCOME_POSITION_SYNC_FAILED)
                    _write_dispatch(
                        ctx,
                        decision,
                        build_dispatch_payload(
                            outcome=DISPATCH_OUTCOME_POSITION_SYNC_FAILED,
                            action=decision.action,
                            decision_time=(
                                decision.decision_time.isoformat()
                                if decision.decision_time is not None
                                else None
                            ),
                            max_positions=gate.state.max_positions,
                            reason_detail="无法在账户下单门内构造可信资金上下文，禁止放行买入",
                        ),
                    )
                return counters
            if sizing_ctx is not None and ctx.on_batch_sizing_ready is not None:
                ctx.on_batch_sizing_ready(sizing_ctx)

        for decision in decisions:
            _dispatch_single(ctx, decision)

    return counters


def _dispatch_single(ctx: DispatchContext, decision: EntryDecision) -> None:
    counters = ctx.counters
    gate = ctx.gate
    counters.actionable += 1

    decision_time_iso = (
        decision.decision_time.isoformat()
        if decision.decision_time is not None
        else None
    )

    in_lock = False

    def _block(
        reason: str,
        detail: str,
        *,
        occupied_before_count: int | None = None,
        occupied_after_count: int | None = None,
        occupied_symbols: list[str] | None = None,
        price: float | None = None,
        quantity: int | None = None,
        trade_id: int | None = None,
        order_status: str | None = None,
        sizing_basis: dict[str, Any] | None = None,
    ) -> None:
        before = (
            occupied_before_count
            if occupied_before_count is not None
            else len(gate.state.occupied)
        )
        after = (
            occupied_after_count
            if occupied_after_count is not None
            else len(gate.state.occupied)
        )
        symbols = (
            occupied_symbols
            if occupied_symbols is not None
            else sorted(gate.state.occupied)
        )
        counters.incr_blocked(reason)
        _write_dispatch(
            ctx,
            decision,
            build_dispatch_payload(
                outcome=reason,
                action=decision.action,
                decision_time=decision_time_iso,
                occupied_before=before,
                occupied_after=after,
                occupied_symbols=symbols,
                max_positions=gate.state.max_positions,
                open_or_uncertain_buy_symbols=sorted(
                    gate.state.open_or_uncertain_buy_symbols
                ),
                reason_detail=detail,
                price=price,
                quantity=quantity,
                trade_id=trade_id,
                order_status=order_status,
                sizing_basis=sizing_basis,
            ),
            commit=not in_lock,
        )

    if ctx.pre_check is not None:
        pre_reason = ctx.pre_check(decision)
        if pre_reason:
            _block(pre_reason, f"派单前置门禁阻断: {pre_reason}")
            return

    with gate.row_lock() as locked:
        in_lock = True
        if not locked or not gate.sync_ok:
            _block(
                DISPATCH_OUTCOME_POSITION_SYNC_FAILED,
                "行锁内占槽重载失败，禁止以空仓解释",
            )
            return

        occupied_before = set(gate.state.occupied)
        occupied_before_count = len(occupied_before)
        over_capacity_existing = (
            len(gate.state.position_symbols) > gate.state.max_positions
        )

        # T8a：当日该证券的涨停排队买单已超时真实撤单，当日不再买入（OPEN/ADD）。
        if any(
            getattr(t, "symbol", None) == decision.symbol
            and is_limit_up_hold_expired_trade(t)
            for t in gate.today_buy_trades
        ):
            _block(
                DISPATCH_OUTCOME_LIMIT_UP_HOLD_EXPIRED,
                f"{decision.symbol} 当日涨停排队买单已超时撤单，当日不再买入",
                occupied_before_count=occupied_before_count,
                occupied_after_count=occupied_before_count,
                occupied_symbols=sorted(occupied_before),
            )
            return

        if decision.action == "add":
            if decision.symbol not in gate.state.position_symbols:
                _block(
                    DISPATCH_OUTCOME_ALREADY_POSITION,
                    f"{decision.symbol} ADD 时本地已无持仓",
                    occupied_before_count=occupied_before_count,
                    occupied_after_count=occupied_before_count,
                    occupied_symbols=sorted(occupied_before),
                )
                return
            if (
                decision.symbol in gate.state.open_or_uncertain_buy_symbols
                or decision.symbol in gate.state.batch_reserved
            ):
                _block(
                    DISPATCH_OUTCOME_OPEN_ORDER_EXISTS,
                    f"{decision.symbol} 已有在途/不确定买单或本批已占槽，ADD 不重复提交",
                    occupied_before_count=occupied_before_count,
                    occupied_after_count=occupied_before_count,
                    occupied_symbols=sorted(occupied_before),
                )
                return
        else:
            if decision.symbol in occupied_before:
                if (
                    decision.symbol in gate.state.batch_reserved
                    or decision.symbol in gate.state.open_or_uncertain_buy_symbols
                ):
                    reason = DISPATCH_OUTCOME_OPEN_ORDER_EXISTS
                    detail = f"{decision.symbol} 已有在途/不确定买单或本批已占槽"
                else:
                    reason = DISPATCH_OUTCOME_ALREADY_POSITION
                    detail = f"{decision.symbol} 已持仓，OPEN 不重复消耗槽位"
                _block(
                    reason,
                    detail,
                    occupied_before_count=occupied_before_count,
                    occupied_after_count=occupied_before_count,
                    occupied_symbols=sorted(occupied_before),
                )
                return
            if occupied_before_count >= gate.state.max_positions:
                capacity_detail = (
                    f"存量超上限过渡态：已持仓 {len(gate.state.position_symbols)} 只 / "
                    f"总占槽 {occupied_before_count} >= max_positions {gate.state.max_positions}（保留存量不强卖，禁止新开）"
                    if over_capacity_existing
                    else f"名额已满：占槽 {occupied_before_count} >= max_positions {gate.state.max_positions}"
                )
                cap_basis = (
                    {
                        "batch_equity": float(gate.sizing_context.batch_equity),
                        "effective_equity": float(gate.sizing_context.effective_equity),
                        "remaining_cash_before": float(
                            gate.sizing_context.remaining_spendable_cash
                        ),
                        "over_capacity_existing_positions": over_capacity_existing,
                    }
                    if gate.sizing_context is not None
                    else {"over_capacity_existing_positions": over_capacity_existing}
                )
                _block(
                    DISPATCH_OUTCOME_CAPACITY_BLOCKED,
                    capacity_detail,
                    occupied_before_count=occupied_before_count,
                    occupied_after_count=occupied_before_count,
                    occupied_symbols=sorted(occupied_before),
                    sizing_basis=cap_basis,
                )
                return

        price = (
            ctx.price_resolver(decision)
            if ctx.price_resolver is not None
            else (
                decision.price_getter(decision.symbol)
                if decision.price_getter
                else None
            )
        )
        if price is None or price <= 0:
            _block(
                "price_invalid",
                "无法获取有效下单价格",
                occupied_before_count=occupied_before_count,
                occupied_after_count=occupied_before_count,
                occupied_symbols=sorted(occupied_before),
            )
            return

        sizing_basis: dict[str, Any] | None = None
        open_window_applied = False
        zero_outcome = DISPATCH_OUTCOME_CASH_BLOCKED
        zero_detail = f"按现金/仓位上限计算的可买数量为 0（price={price}）"
        if ctx.quantity_resolver is not None:
            qty = int(ctx.quantity_resolver(decision.symbol, price) or 0)
        elif gate.sizing_context is not None:
            pos_obj = gate.local_positions_by_symbol.get(decision.symbol)
            current_pos_qty = int(getattr(pos_obj, "quantity", 0) or 0) if pos_obj is not None else 0
            sized = gate.sizing_context.size_order(
                symbol=decision.symbol,
                price=float(price),
                current_position_qty=current_pos_qty,
                local_open_buy_trades=gate.local_open_buy_trades,
                is_add=(decision.action == "add"),
                over_capacity_existing_positions=over_capacity_existing,
                decision_time=decision.decision_time,
                today_buy_trades=gate.today_buy_trades,
            )
            qty = int(sized["qty"] or 0)
            open_window_applied = bool(sized.get("open_window_budget_applied"))
            sizing_basis = dict(sized["sizing_basis"])
            if qty <= 0:
                zero_outcome = str(
                    sized.get("block_outcome") or DISPATCH_OUTCOME_CASH_BLOCKED
                )
                zero_detail = str(sized.get("block_reason") or zero_detail)
        else:
            _block(
                DISPATCH_OUTCOME_POSITION_SYNC_FAILED,
                "缺少可信资金上下文与数量计算器，禁止放行买入",
                occupied_before_count=occupied_before_count,
                occupied_after_count=occupied_before_count,
                occupied_symbols=sorted(occupied_before),
                price=price,
            )
            return

        if qty <= 0:
            _block(
                zero_outcome,
                zero_detail,
                occupied_before_count=occupied_before_count,
                occupied_after_count=occupied_before_count,
                occupied_symbols=sorted(occupied_before),
                price=price,
                sizing_basis=sizing_basis,
            )
            return

        prev_close = (
            ctx.prev_close_resolver(decision)
            if ctx.prev_close_resolver is not None
            else decision.prev_close
        )

        try:
            trade = ctx.service.orders.place_buy_order(
                session=ctx.session,
                symbol=decision.symbol,
                quantity=qty,
                price=price,
                trade_date=ctx.trade_date,
                trigger_code=decision.trigger_code,
                prev_close=prev_close,
                slot_label=ctx.slot_label,
                entry_thesis=decision.entry_thesis,
                sizing_basis=sizing_basis,
                commit=False,
            )
        except Exception as exc:  # noqa: BLE001 — 异常也必须收口
            _block(
                DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT,
                f"下单服务异常: {type(exc).__name__}: {exc}",
                occupied_before_count=occupied_before_count,
                occupied_after_count=occupied_before_count,
                occupied_symbols=sorted(occupied_before),
                price=price,
                quantity=qty,
                sizing_basis=sizing_basis,
            )
            return

        if trade is None:
            _block(
                DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT,
                "下单服务返回 None（未落库 PaperTrade）",
                occupied_before_count=occupied_before_count,
                occupied_after_count=occupied_before_count,
                occupied_symbols=sorted(occupied_before),
                price=price,
                quantity=qty,
                sizing_basis=sizing_basis,
            )
            return
        if getattr(trade, "_idempotent_replay", False):
            status = str(getattr(trade, "order_status", "") or "").strip().lower()
            _block(
                DISPATCH_OUTCOME_IDEMPOTENT_REPLAY,
                "幂等键命中已有买单，不视为新下单",
                occupied_before_count=occupied_before_count,
                occupied_after_count=occupied_before_count,
                occupied_symbols=sorted(occupied_before),
                price=price,
                quantity=qty,
                trade_id=_resolve_dispatch_trade_id(trade),
                order_status=status or None,
                sizing_basis=sizing_basis,
            )
            return

        status = str(getattr(trade, "order_status", "") or "").strip().lower()
        outcome = (
            _classify_order_outcome(trade) or DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT
        )
        # 立即成交 filled 不在未终结买单集合中，但必须占本批槽位（T3-8）。
        if should_reserve_batch_slot(status) or outcome in {
            DISPATCH_OUTCOME_ORDERED,
            DISPATCH_OUTCOME_SUBMISSION_UNKNOWN,
        }:
            if outcome != DISPATCH_OUTCOME_ORDER_REJECTED:
                gate.reserve(decision.symbol)
                _project_filled_buy_into_local_position(
                    ctx.service, ctx.session.id, trade
                )
        occupied_after = set(gate.state.occupied)
        if outcome == DISPATCH_OUTCOME_ORDERED:
            counters.ordered += 1
        elif outcome == DISPATCH_OUTCOME_SUBMISSION_UNKNOWN:
            counters.submission_unknown += 1
        else:
            counters.incr_blocked(outcome)

        if outcome in {
            DISPATCH_OUTCOME_ORDERED,
            DISPATCH_OUTCOME_SUBMISSION_UNKNOWN,
        }:
            if gate.sizing_context is not None:
                consumed = gate.sizing_context.consume_order(
                    decision.symbol,
                    qty,
                    float(price),
                    open_window_applied=open_window_applied,
                    trade_id=_resolve_dispatch_trade_id(trade),
                )
                if open_window_applied:
                    gate.persist_open_window_cash_base_if_needed(
                        ctx.session,
                        ctx.trade_date,
                        trade=trade,
                    )
                if sizing_basis is not None:
                    sizing_basis["remaining_cash_after"] = float(
                        consumed["remaining_cash_after"]
                    )
                    sizing_basis["estimated_notional"] = float(consumed["notional"])
                    sizing_basis["estimated_buy_fee"] = float(consumed["fee"])
                    sizing_basis["estimated_cash_cost"] = float(consumed["cash_cost"])
                    if open_window_applied:
                        used_before = float(
                            sizing_basis.get("open_window_symbol_used_before") or 0.0
                        )
                        sym_budget = float(
                            sizing_basis.get("open_window_symbol_budget") or 0.0
                        )
                        used_after = round(used_before + float(consumed["cash_cost"]), 2)
                        sizing_basis["open_window_symbol_used_after"] = used_after
                        sizing_basis["open_window_symbol_remaining_after"] = round(
                            max(0.0, sym_budget - used_after), 2
                        )
                        sizing_basis["open_window_cash_base_source"] = (
                            gate.sizing_context.open_window_cash_base_source
                        )
                    if isinstance(getattr(trade, "extra", None), dict):
                        trade.extra = {
                            **trade.extra,
                            "sizing_basis": dict(sizing_basis),
                        }
            if ctx.on_ordered is not None:
                ctx.on_ordered(decision.symbol, qty, price)

        trade_id = _resolve_dispatch_trade_id(trade)
        order_reason_detail: str | None = None
        if outcome == DISPATCH_OUTCOME_ORDER_REJECTED:
            trade_extra = getattr(trade, "extra", None)
            if isinstance(trade_extra, dict) and trade_extra.get("rejection_reason"):
                order_reason_detail = str(trade_extra["rejection_reason"])
        written = _write_dispatch(
            ctx,
            decision,
            build_dispatch_payload(
                outcome=outcome,
                action=decision.action,
                decision_time=decision_time_iso,
                occupied_before=occupied_before_count,
                occupied_after=len(occupied_after),
                occupied_symbols=sorted(occupied_after),
                max_positions=gate.state.max_positions,
                open_or_uncertain_buy_symbols=sorted(
                    gate.state.open_or_uncertain_buy_symbols
                ),
                trade_id=trade_id,
                order_status=status or None,
                price=price,
                quantity=qty,
                reason_detail=order_reason_detail,
                sizing_basis=sizing_basis,
            ),
            commit=False,
            linked_trade_id=trade_id,
        )
        linked = bool(written and trade_id is not None)
        if not linked:
            linked = bool(
                ctx.service.snapshot.link_decision_snapshot_to_trade(
                    ctx.session.id,
                    trade,
                    decision.decision_time,
                    commit=False,
                )
            )
        if not linked and outcome in {
            DISPATCH_OUTCOME_ORDERED,
            DISPATCH_OUTCOME_SUBMISSION_UNKNOWN,
        }:
            if outcome == DISPATCH_OUTCOME_ORDERED:
                counters.ordered = max(0, counters.ordered - 1)
            else:
                counters.submission_unknown = max(0, counters.submission_unknown - 1)
            counters.incr_blocked(DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT)
            counters.ordered_unlinked += 1
            logger.error(
                "ordered-but-unlinked | session=%s symbol=%s trade_id=%s decision_time=%s",
                ctx.session.id,
                decision.symbol,
                trade_id,
                decision.decision_time,
            )
            _write_dispatch(
                ctx,
                decision,
                build_dispatch_payload(
                    outcome=DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT,
                    action=decision.action,
                    decision_time=decision_time_iso,
                    occupied_before=occupied_before_count,
                    occupied_after=len(occupied_after),
                    occupied_symbols=sorted(occupied_after),
                    max_positions=gate.state.max_positions,
                    trade_id=trade_id,
                    order_status=status or None,
                    reason_detail="下单已落库但决策快照精确链接失败",
                    sizing_basis=sizing_basis,
                ),
                commit=False,
                linked_trade_id=trade_id,
            )
        gate.queue_order_notice(trade)
        try:
            ctx.service.attribution.upsert_trade_attribution(trade.id, commit=False)
        except Exception:  # noqa: BLE001 — 归因不得阻断派单收口
            logger.debug("dispatch attribution upsert failed", exc_info=True)


def finalize_pending_dispatches(
    ctx: DispatchContext,
    decisions: Iterable[EntryDecision],
) -> int:
    """finalize 前断言本轮 actionable 快照不存在 pending_dispatch。

    命中 ``outcome == pending_dispatch`` 的快照会被改写为
    ``order_service_no_result`` 并计入 ``pending_after_finalize``。返回处理条数。
    """
    from app.db.models import DecisionSnapshot, PaperTrade

    patched = 0
    for decision in decisions:
        snap = None
        try:
            query = ctx.service.db.query(DecisionSnapshot).filter(
                DecisionSnapshot.context_type == "paper_trading",
                DecisionSnapshot.context_id == ctx.session.id,
                DecisionSnapshot.symbol == decision.symbol,
                DecisionSnapshot.decision_time == decision.decision_time,
            )
            snap = query.order_by(DecisionSnapshot.id.desc()).first()
        except Exception:  # noqa: BLE001
            logger.error(
                "finalize 查询决策快照失败 | session=%s symbol=%s",
                ctx.session.id,
                decision.symbol,
                exc_info=True,
            )
        if snap is None:
            patched += 1
            ctx.counters.pending_after_finalize += 1
            ctx.counters.incr_blocked(DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT)
            logger.error(
                "finalize 找不到 actionable 决策快照 | session=%s symbol=%s decision_time=%s",
                ctx.session.id,
                decision.symbol,
                decision.decision_time,
            )
            payload = build_dispatch_payload(
                outcome=DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT,
                action=decision.action,
                decision_time=(
                    decision.decision_time.isoformat()
                    if decision.decision_time is not None
                    else None
                ),
                reason_detail="finalize 时决策快照不存在，判定为订单服务无结果",
            )
            try:
                ctx.service.snapshot.merge_decision_snapshot_extra(
                    ctx.session.id,
                    decision.symbol,
                    decision.decision_time,
                    {"dispatch": payload},
                    create_if_missing=True,
                    final_action=decision.action,
                )
            except Exception:  # noqa: BLE001
                logger.error("finalize 补写缺失快照失败", exc_info=True)
            continue
        extra = snap.extra if isinstance(snap.extra, dict) else {}
        dispatch = extra.get("dispatch") if isinstance(extra, dict) else None
        outcome = dispatch.get("outcome") if isinstance(dispatch, dict) else None
        if outcome in {DISPATCH_OUTCOME_ORDERED, DISPATCH_OUTCOME_SUBMISSION_UNKNOWN}:
            if snap.linked_trade_id is None:
                trade_id = (
                    dispatch.get("trade_id") if isinstance(dispatch, dict) else None
                )
                trade = ctx.service.db.get(PaperTrade, trade_id) if trade_id else None
                linked = False
                if trade is not None:
                    linked = bool(
                        ctx.service.snapshot.link_decision_snapshot_to_trade(
                            ctx.session.id,
                            trade,
                            decision.decision_time,
                        )
                    )
                if not linked:
                    patched += 1
                    if outcome == DISPATCH_OUTCOME_ORDERED:
                        ctx.counters.ordered = max(0, ctx.counters.ordered - 1)
                    else:
                        ctx.counters.submission_unknown = max(
                            0, ctx.counters.submission_unknown - 1
                        )
                    ctx.counters.incr_blocked(DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT)
                    ctx.counters.ordered_unlinked += 1
                    ctx.counters.pending_after_finalize += 1
                    logger.error(
                        "finalize ordered-but-unlinked | session=%s symbol=%s trade_id=%s",
                        ctx.session.id,
                        decision.symbol,
                        trade_id,
                    )
                    payload = build_dispatch_payload(
                        outcome=DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT,
                        action=decision.action,
                        decision_time=(
                            decision.decision_time.isoformat()
                            if decision.decision_time is not None
                            else None
                        ),
                        trade_id=trade_id,
                        reason_detail="finalize 时 ordered 快照仍无 linked_trade_id",
                    )
                    try:
                        ctx.service.snapshot.merge_decision_snapshot_extra(
                            ctx.session.id,
                            decision.symbol,
                            decision.decision_time,
                            {"dispatch": payload},
                            linked_trade_id=trade_id,
                        )
                    except Exception:  # noqa: BLE001
                        ctx.service.db.rollback()
                        logger.error("ordered-unlinked 收口写入失败", exc_info=True)
            continue
        if isinstance(dispatch, dict) and outcome not in {
            None,
            "",
            DISPATCH_OUTCOME_PENDING_DISPATCH,
        }:
            continue
        patched += 1
        ctx.counters.pending_after_finalize += 1
        ctx.counters.incr_blocked(DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT)
        logger.error(
            "finalize 后仍为 pending_dispatch | session=%s symbol=%s decision_time=%s dispatch=%s",
            ctx.session.id,
            decision.symbol,
            decision.decision_time,
            type(dispatch).__name__,
        )
        current = dispatch if isinstance(dispatch, dict) else {}
        payload = build_dispatch_payload(
            outcome=DISPATCH_OUTCOME_ORDER_SERVICE_NO_RESULT,
            action=current.get("action") or decision.action,
            decision_time=(
                decision.decision_time.isoformat()
                if decision.decision_time is not None
                else None
            ),
            occupied_before=current.get("occupied_before"),
            occupied_after=current.get("occupied_after"),
            occupied_symbols=current.get("occupied_symbols"),
            max_positions=current.get("max_positions"),
            open_or_uncertain_buy_symbols=current.get("open_or_uncertain_buy_symbols"),
            reason_detail="finalize 时仍未收口，判定为订单服务无结果",
        )
        payload = {key: payload.get(key) for key in DISPATCH_FIELD_KEYS}
        try:
            snap.extra = {**extra, "dispatch": {**current, **payload}}
            ctx.service.db.commit()
        except Exception:  # noqa: BLE001
            ctx.service.db.rollback()
            logger.warning("pending_dispatch 收口写入失败", exc_info=True)
    return patched


def _project_filled_buy_into_local_position(
    service: Any, session_id: int, trade: Any
) -> None:
    """filled/部分成交买单在同一事务写入本地持仓，供下一进程行锁 reload 可见。"""
    if getattr(trade, "_idempotent_replay", False):
        return
    filled = int(getattr(trade, "filled_quantity", 0) or 0)
    status = str(getattr(trade, "order_status", "") or "").strip().lower()
    qty = filled
    if qty <= 0 and status == "filled":
        qty = int(getattr(trade, "quantity", 0) or 0)
    if qty <= 0:
        return
    symbol = str(getattr(trade, "symbol", "") or "")
    if not symbol:
        return
    extra = dict(trade.extra) if isinstance(getattr(trade, "extra", None), dict) else {}
    already = 0
    try:
        already = int(extra.get(LOCAL_POSITION_PROJECTED_QTY_KEY) or 0)
    except (TypeError, ValueError):
        already = 0
    delta = qty - already
    if delta <= 0:
        return
    pos = (
        service.db.query(PaperPosition)
        .filter(
            PaperPosition.session_id == session_id,
            PaperPosition.symbol == symbol,
        )
        .first()
    )
    if pos is None:
        service.db.add(
            PaperPosition(
                session_id=session_id,
                symbol=symbol,
                quantity=delta,
                avg_cost=float(
                    getattr(trade, "filled_price", None)
                    or getattr(trade, "submitted_price", 0.0)
                    or 0.0
                ),
            )
        )
    else:
        pos.quantity = int(pos.quantity or 0) + delta
    extra[LOCAL_POSITION_PROJECTED_QTY_KEY] = qty
    trade.extra = extra


def snapshot_entry_slot_state(
    service: Any, session_id: int, max_positions: int
) -> dict[str, Any]:
    """strict 读取持仓与占槽买单。失败覆盖写 query_ok=false，不返回健康空集合。"""
    now = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
    limit = int(max_positions or 0)

    def _failed(stage: str) -> dict[str, Any]:
        return {
            "query_ok": False,
            "failed_stage": stage,
            "failed_at": now,
            "occupied": None,
            "max_positions": limit,
            "open_or_uncertain_buy_symbols": None,
            "positions": None,
        }

    try:
        ok_positions, positions = service.reconciler.sync_positions_strict(session_id)
    except Exception:  # noqa: BLE001
        logger.error(
            "entry_slot 持仓 strict 读取失败 | session=%s", session_id, exc_info=True
        )
        return _failed("positions")
    if not ok_positions:
        return _failed("positions")
    try:
        ok_slots, local_slots, broker_slots = (
            service.reconciler.load_slot_occupying_buy_symbols_strict(session_id)
        )
    except Exception:  # noqa: BLE001
        logger.error(
            "entry_slot 订单 strict 读取失败 | session=%s", session_id, exc_info=True
        )
        return _failed("orders")
    if not ok_slots:
        return _failed("orders")
    position_symbols = {
        str(item.get("symbol"))
        for item in positions
        if item.get("symbol") and int(item.get("quantity") or 0) > 0
    }
    buy_symbols = set(local_slots) | set(broker_slots)
    occupied = position_symbols | buy_symbols
    return {
        "query_ok": True,
        "failed_stage": None,
        "failed_at": None,
        "occupied": len(occupied),
        "max_positions": limit,
        "open_or_uncertain_buy_symbols": sorted(buy_symbols),
        "positions": sorted(position_symbols),
    }


def record_entry_slot_counters(incr: Any, slot: dict[str, Any] | None) -> None:
    payload = slot or {}
    if not payload.get("query_ok"):
        incr("entry_slot.query_failed")
        return
    incr("entry_slot.positions", len(payload.get("positions") or []))
    incr(
        "entry_slot.open_or_uncertain_buy_symbols",
        len(payload.get("open_or_uncertain_buy_symbols") or []),
    )
    incr("entry_slot.occupied", int(payload.get("occupied") or 0))
    incr("entry_slot.max_positions", int(payload.get("max_positions") or 0))


def _decision_row_promoted_to_exit(
    service: Any, session_id: int, decision: Any
) -> bool:
    """同一 (symbol, decision_time) 行是否已被退出派单改写为 exit/reduce。

    盘中 tick 的退出派单先于 ``close_add_signals_for_time_stop`` 执行：真实卖单会把
    同一 decision_time 的 ADD 行按 R9/X1 契约改写为 exit/reduce 并写入
    ``linked_trade_id``。此时不能再覆盖该行，否则卖单会被改回 add 行（2026-12-30
    卖单 16374 被链接到同日 ADD 决策行的反例）。
    """
    try:
        from app.db.models import DecisionSnapshot

        existing = (
            service.db.query(DecisionSnapshot)
            .filter(
                DecisionSnapshot.context_type == "paper_trading",
                DecisionSnapshot.context_id == session_id,
                DecisionSnapshot.symbol == decision.symbol,
                DecisionSnapshot.decision_time == decision.decision_time,
            )
            .order_by(DecisionSnapshot.id.desc())
            .first()
        )
    except Exception:  # noqa: BLE001 — 查询失败保持原写入路径，不吞掉压制记录
        logger.error(
            "time_stop 压制 ADD 查询既有决策行失败 | session=%s symbol=%s",
            session_id,
            decision.symbol,
            exc_info=True,
        )
        return False
    if existing is None:
        return False
    return str(existing.final_action or "") in {"exit", "reduce"}


def close_add_signals_for_time_stop(
    service: Any,
    session: PaperTradingSession,
    trade_date: str,
    add_signals: list[EntryDecision],
    time_stop_symbols: set[str],
) -> tuple[list[EntryDecision], int]:
    """同周期 time-stop 退出压制 ADD，并收口 dispatch.outcome=time_stop_exit。

    已被退出派单改写为 exit/reduce 的行不再覆写 final_action 与 dispatch。
    """
    remaining: list[EntryDecision] = []
    closed = 0
    for decision in add_signals:
        if decision.symbol not in time_stop_symbols:
            remaining.append(decision)
            continue
        closed += 1
        if _decision_row_promoted_to_exit(service, session.id, decision):
            logger.info(
                "time_stop 压制 ADD 跳过覆写已退出行 | session=%s symbol=%s decision_time=%s",
                session.id,
                decision.symbol,
                decision.decision_time,
            )
            continue
        payload = build_dispatch_payload(
            outcome=DISPATCH_OUTCOME_TIME_STOP_EXIT,
            action=decision.action,
            decision_time=(
                decision.decision_time.isoformat()
                if decision.decision_time is not None
                else None
            ),
            reason_detail="同周期 time_stop 退出，压制 ADD",
        )
        try:
            service.snapshot.merge_decision_snapshot_extra(
                session.id,
                decision.symbol,
                decision.decision_time,
                {"dispatch": payload},
                create_if_missing=True,
                final_action=decision.action,
            )
        except Exception:  # noqa: BLE001
            logger.error(
                "time_stop 压制 ADD 写入失败 | session=%s symbol=%s",
                session.id,
                decision.symbol,
                exc_info=True,
            )
    return remaining, closed
