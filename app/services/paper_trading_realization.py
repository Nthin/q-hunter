"""账户级浮盈主动变现执行器（Profit Sweep Phase 2）。

默认关闭（``paper_trading_sweep_realization_enabled=False``）。
编码落地满足：
- DB-first 下单意图 + realization_inflight 占用连续性
- strict 查询恢复；仅 success and not found 允许重发
- 累计金额求差成交处理 + 单调校验（硬约束 3）
- 均价缺失 → reconcile_pending_price 保持占用（硬约束 2）
- estimate_sell_fees 整笔累计口径（硬约束 4：禁止硬编码示例金额）
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import (
    AccountRealizationOrder,
    AccountSweepEvent,
    AccountSweepLedger,
    utc_now,
)
from app.domain.trading_constants import _LOT_SIZE
from app.services.bridge_adapter import BridgeAdapter, _TERMINAL_STATUSES
from app.services.paper_trading_accounting import normalize_bridge_account_snapshot
from app.services.paper_trading_order_gate import get_order_execution_gate
from app.services.paper_trading_sweep import (
    LEDGER_STATUS_ENABLED,
    ProfitSweepService,
    SweepError,
    _d,
    _ZERO,
    resolve_account_id,
)

logger = logging.getLogger(__name__)

_CST = ZoneInfo("Asia/Shanghai")
_MONEY = Decimal("0.01")

# 未终态（含可重试对账状态）；reconcile_pending_price 保持占用
_NON_TERMINAL_REALIZATION_STATUSES = frozenset(
    {
        "pending",
        "submitted",
        "accepted",
        "partially_filled",
        "pending_cancel",
        "submission_unknown",
        "reconcile_pending_price",
    }
)

# 人工入口（对账 / 强制关单）等待下单段让出的上限；超时即 409 让运维重试，
# 既不静默跳过（空结果会被误读成"无未终态订单"/"已释放"）也不强行放行
_MANUAL_GATE_WAIT_SECONDS = 5.0


def estimate_sell_fees(gross_amount: Decimal | float | str) -> Decimal:
    """整笔累计成交额卖出费用估算（保守偏高）。

    佣金 = max(gross * commission_rate, min_commission)
    印花税 = gross * stamp_tax_rate（仅卖出）
    过户费 = gross * transfer_fee_rate（沪深统一保守计提）
    最低佣金在部分成交间不重复：因对整笔累计额只算一次。
    """
    gross = _d(gross_amount)
    if gross <= 0:
        return _ZERO
    rate = Decimal(str(settings.paper_trading_sweep_sell_commission_rate))
    stamp = Decimal(str(settings.paper_trading_sweep_sell_stamp_tax_rate))
    transfer = Decimal(str(settings.paper_trading_sweep_sell_transfer_fee_rate))
    min_c = _d(settings.paper_trading_sweep_sell_min_commission)
    commission = max((gross * rate).quantize(_MONEY, rounding=ROUND_DOWN), min_c)
    stamp_tax = (gross * stamp).quantize(_MONEY, rounding=ROUND_DOWN)
    transfer_fee = (gross * transfer).quantize(_MONEY, rounding=ROUND_DOWN)
    return (commission + stamp_tax + transfer_fee).quantize(_MONEY, rounding=ROUND_DOWN)


def estimate_net_proceeds(gross_amount: Decimal | float | str) -> Decimal:
    gross = _d(gross_amount)
    if gross <= 0:
        return _ZERO
    return max(_ZERO, gross - estimate_sell_fees(gross)).quantize(
        _MONEY, rounding=ROUND_DOWN
    )


class RealizationExecutor:
    """账户级单实例变现执行器。"""

    def __init__(
        self,
        db: Session,
        bridge: BridgeAdapter | None = None,
    ) -> None:
        self.db = db
        self.bridge = bridge or BridgeAdapter(
            base_url=settings.gmtrade_bridge_base_url,
            bearer_token=settings.gmtrade_bridge_bearer_token,
            account_id=settings.gmtrade_bridge_account_id,
        )

    # ------------------------------------------------------------------
    # 入口
    # ------------------------------------------------------------------

    def run_once(
        self,
        *,
        trade_date: str | None = None,
        account_id: str | None = None,
        trade_date_confirmed: bool = False,
    ) -> dict[str, Any]:
        """变现轮次入口：先取账户级下单门，再进入 :meth:`_run_once_impl`。

        变现同样是下单路径（``_db_first_place`` 下新单、``recover_resubmit``
        同幂等键重发），且会改写 ``realization_inflight`` 进而改写 sizing 扣减
        口径 ``capital_hold``，必须与日级下单段、账户级结算互斥。

        与日级下单段不同：变现由 scheduler tick 内联周期触发（卡住会拖累整个
        tick），且卖出窗口内每轮都会重试，因此拿不到门直接跳过本轮，
        既不阻塞也不强行放行。
        """
        if not settings.paper_trading_sweep_realization_enabled:
            return {"skipped": True, "reason": "realization_disabled"}

        now_cst = datetime.now(_CST)
        if not self.is_in_sell_window(now_cst):
            return {"skipped": True, "reason": "outside_sell_window"}

        aid = resolve_account_id(account_id)
        td = trade_date or now_cst.date().isoformat()
        if not trade_date_confirmed and not self._is_trade_date(td):
            return {"skipped": True, "reason": "non_trading_day"}

        gate = get_order_execution_gate(aid)
        with gate.try_hold_for_orders("realization_run_once") as acquired:
            if not acquired:
                return {
                    "skipped": True,
                    "reason": "order_execution_in_progress",
                    "account_id": aid,
                }
            return self._run_once_impl(trade_date=td, account_id=aid)

    def _run_once_impl(self, *, trade_date: str, account_id: str) -> dict[str, Any]:
        """单轮变现主体：NOWAIT 抢占、恢复、对账、DB-first 下单。

        入口和每笔下单意图均使用台账 ``FOR UPDATE NOWAIT``；入口抢锁失败
        直接跳过，意图事务内再次复核剩余额度，避免 API 与 scheduler 并发时
        重复占用或超出 ``pending_realization``。

        调用方必须已持有账户级下单门。
        """
        aid = account_id
        td = trade_date
        try:
            ledger = (
                self.db.query(AccountSweepLedger)
                .filter(AccountSweepLedger.account_id == aid)
                .populate_existing()
                .with_for_update(nowait=True)
                .first()
            )
        except OperationalError:
            self.db.rollback()
            return {"skipped": True, "reason": "realization_busy"}

        if ledger is None:
            return {"skipped": True, "reason": "ledger_missing"}
        if ledger.status != LEDGER_STATUS_ENABLED:
            return {"skipped": True, "reason": f"status_{ledger.status}"}

        # 崩溃恢复：仅 strict success and not found 时重发。
        recovery_report = self.recover_resubmit(account_id=aid)
        reconcile_report = self.reconcile_open_orders(account_id=aid)

        # 对账 / 恢复可能已提交，重新 NOWAIT 锁定台账计算当前剩余额度。
        try:
            ledger = (
                self.db.query(AccountSweepLedger)
                .filter(AccountSweepLedger.account_id == aid)
                .populate_existing()
                .with_for_update(nowait=True)
                .first()
            )
        except OperationalError:
            self.db.rollback()
            return {
                "skipped": True,
                "reason": "realization_busy_after_reconcile",
                "recovery": recovery_report,
                "reconcile": reconcile_report,
            }
        if ledger is None or ledger.status != LEDGER_STATUS_ENABLED:
            return {
                "skipped": True,
                "reason": "ledger_unavailable_after_reconcile",
                "recovery": recovery_report,
                "reconcile": reconcile_report,
            }

        remaining = self._remaining_budget(ledger, aid, td)
        if remaining < _d(ledger.sweep_step):
            return {
                "recovery": recovery_report,
                "reconcile": reconcile_report,
                "placed": [],
                "remaining": str(remaining),
                "reason": "below_step_or_cap",
            }

        placed = self._place_candidates(
            account_id=aid,
            trade_date=td,
            remaining=remaining,
            sweep_step=_d(ledger.sweep_step),
        )
        ledger = (
            self.db.query(AccountSweepLedger)
            .filter(AccountSweepLedger.account_id == aid)
            .first()
        )
        remaining_after = (
            self._remaining_budget(ledger, aid, td) if ledger is not None else _ZERO
        )
        return {
            "recovery": recovery_report,
            "reconcile": reconcile_report,
            "placed": placed,
            "remaining_after": str(remaining_after),
        }

    def _is_trade_date(self, trade_date: str) -> bool:
        """手工入口交易日校验；scheduler 可显式传入已确认日期跳过外呼。"""
        return ProfitSweepService(self.db, bridge=self.bridge)._is_trade_date(
            trade_date
        )

    @staticmethod
    def is_in_sell_window(now_cst: datetime | None = None) -> bool:
        """变现仅允许交易时段内的配置卖出窗口。"""
        now = now_cst or datetime.now(_CST)
        current = now.hour * 60 + now.minute
        try:
            sh, sm = [
                int(value)
                for value in settings.paper_trading_intraday_exit_start.split(":", 1)
            ]
            eh, em = [
                int(value)
                for value in settings.paper_trading_intraday_exit_end.split(":", 1)
            ]
        except (TypeError, ValueError):
            return False
        in_market = (9 * 60 + 30 <= current <= 11 * 60 + 30) or (
            13 * 60 <= current <= 15 * 60
        )
        return in_market and sh * 60 + sm <= current <= eh * 60 + em

    # ------------------------------------------------------------------
    # 对账（§6.3）
    # ------------------------------------------------------------------

    def reconcile_open_orders(self, account_id: str | None = None) -> dict[str, Any]:
        """对账入口：先取账户级下单门，再进入 :meth:`_reconcile_open_orders_impl`。

        对账本身不下单，但会按累计成交口径改写 ``realization_inflight``（进而改写
        sizing 扣减口径 ``capital_hold``）并释放占用，必须与日级下单段、账户级结算
        互斥。

        scheduler 收盘对账与 :meth:`_run_once_impl` 都已在门内调用，此处为同线程可
        重入获取；真正会竞争的是独立 API ``POST /sweep/realization/reconcile``。人工
        入口拿不到门时抛 409 让运维重试，不返回空对账结果——那会被误读成"没有未终态
        订单"。
        """
        aid = resolve_account_id(account_id)
        gate = get_order_execution_gate(aid)
        with gate.try_hold_for_orders(
            "realization_reconcile", wait_seconds=_MANUAL_GATE_WAIT_SECONDS
        ) as acquired:
            if not acquired:
                raise SweepError("下单执行中，请稍后重试变现对账", status_code=409)
            return self._reconcile_open_orders_impl(account_id=aid)

    def _reconcile_open_orders_impl(self, *, account_id: str) -> dict[str, Any]:
        """对账主体；调用方必须已持有账户级下单门。"""
        aid = account_id
        orders = (
            self.db.query(AccountRealizationOrder)
            .filter(
                AccountRealizationOrder.account_id == aid,
                AccountRealizationOrder.status.in_(
                    sorted(_NON_TERMINAL_REALIZATION_STATUSES)
                ),
            )
            .order_by(AccountRealizationOrder.id.asc())
            .all()
        )
        reports: list[dict[str, Any]] = []
        for order in orders:
            reports.append(self._reconcile_one(order))
        if reports:
            self.db.commit()
        return {"count": len(reports), "items": reports}

    def _reconcile_one(self, order: AccountRealizationOrder) -> dict[str, Any]:
        """以累计成交口径对账单笔订单；异常时不动占用。"""
        q = self.bridge.get_order_by_client_order_id_strict(order.client_order_id)
        if not q.success:
            return {
                "client_order_id": order.client_order_id,
                "action": "query_failed",
                "error": q.error,
            }
        if not q.found:
            return {
                "client_order_id": order.client_order_id,
                "action": "not_found",
                "status": order.status,
            }

        # 对账写入前锁订单，避免并行 API / scheduler 轮次覆盖累计金额。
        order = (
            self.db.query(AccountRealizationOrder)
            .filter(AccountRealizationOrder.id == order.id)
            .populate_existing()
            .with_for_update()
            .first()
        )
        if order is None:
            return {"action": "order_missing"}

        item = q.items[0]
        bridge_status = str(item.get("order_status") or "").strip()
        filled_qty = int(
            float(item.get("filled_quantity") or item.get("filled_volume") or 0)
        )
        # 禁止用订单限价 ``price`` 代替成交均价；filled_vwap/vwap 均为成交口径。
        avg_price = item.get("avg_fill_price")
        if avg_price is None:
            avg_price = item.get("filled_vwap") or item.get("vwap")
        is_terminal = bridge_status in _TERMINAL_STATUSES

        # 硬约束 3：累计数量回退与累计净额回退均不覆盖、不动占用。
        if filled_qty < order.filled_quantity:
            self._append_event(
                account_id=order.account_id,
                event_type="reconcile_anomaly",
                payload={
                    "client_order_id": order.client_order_id,
                    "reason": "filled_quantity_regressed",
                    "prev_filled_quantity": order.filled_quantity,
                    "new_filled_quantity": filled_qty,
                    "bridge_status": bridge_status,
                },
                trade_date=order.trade_date,
            )
            return {
                "client_order_id": order.client_order_id,
                "action": "quantity_regression",
                "prev_filled_quantity": order.filled_quantity,
                "new_filled_quantity": filled_qty,
            }

        if filled_qty > order.quantity:
            self._append_event(
                account_id=order.account_id,
                event_type="reconcile_anomaly",
                payload={
                    "client_order_id": order.client_order_id,
                    "reason": "filled_quantity_exceeds_requested",
                    "requested_quantity": order.quantity,
                    "filled_quantity": filled_qty,
                    "bridge_status": bridge_status,
                },
                trade_date=order.trade_date,
            )
            return {
                "client_order_id": order.client_order_id,
                "action": "quantity_exceeds_requested",
                "requested_quantity": order.quantity,
                "filled_quantity": filled_qty,
            }

        # 硬约束 2：终态 + 有成交但均价缺失，保持占用并持续 strict 重试。
        if filled_qty > order.filled_quantity and avg_price is None:
            if is_terminal:
                order.status = "reconcile_pending_price"
                order.updated_at = utc_now()
            return {
                "client_order_id": order.client_order_id,
                "action": "pending_price",
                "filled_quantity": filled_qty,
                "is_terminal": is_terminal,
            }

        previous_status = order.status
        if filled_qty > order.filled_quantity and avg_price is not None:
            try:
                avg_d = Decimal(str(avg_price))
                if avg_d <= 0:
                    raise InvalidOperation
            except (InvalidOperation, ValueError):
                if is_terminal:
                    order.status = "reconcile_pending_price"
                    order.updated_at = utc_now()
                return {
                    "client_order_id": order.client_order_id,
                    "action": "invalid_avg_price",
                }

            new_cumulative_gross = (Decimal(filled_qty) * avg_d).quantize(
                _MONEY, rounding=ROUND_DOWN
            )
            new_cumulative_net = estimate_net_proceeds(new_cumulative_gross)
            if new_cumulative_net < _d(order.estimated_net_proceeds):
                self._append_event(
                    account_id=order.account_id,
                    event_type="reconcile_anomaly",
                    payload={
                        "client_order_id": order.client_order_id,
                        "reason": "net_proceeds_regressed",
                        "prev_net": str(order.estimated_net_proceeds),
                        "new_net": str(new_cumulative_net),
                        "filled_quantity": filled_qty,
                        "avg_fill_price": str(avg_d),
                    },
                    trade_date=order.trade_date,
                )
                return {
                    "client_order_id": order.client_order_id,
                    "action": "monotonic_violation",
                    "prev_net": str(order.estimated_net_proceeds),
                    "new_net": str(new_cumulative_net),
                }

            fill_net_delta = new_cumulative_net - _d(order.estimated_net_proceeds)
            ledger = (
                self.db.query(AccountSweepLedger)
                .filter(AccountSweepLedger.account_id == order.account_id)
                .populate_existing()
                .with_for_update()
                .first()
            )
            if ledger is None:
                self._append_event(
                    account_id=order.account_id,
                    event_type="reconcile_anomaly",
                    payload={
                        "client_order_id": order.client_order_id,
                        "reason": "ledger_missing",
                    },
                    trade_date=order.trade_date,
                )
                return {
                    "client_order_id": order.client_order_id,
                    "action": "ledger_missing",
                }

            released = min(_d(order.occupied_amount), fill_net_delta)
            order.occupied_amount = _d(order.occupied_amount) - released
            order.filled_quantity = filled_qty
            order.estimated_net_proceeds = new_cumulative_net
            self._release_inflight(
                ledger=ledger,
                amount=released,
                order=order,
                reason="fill_net_delta",
            )
            ledger.realized_cash_reserved = (
                _d(ledger.realized_cash_reserved) + fill_net_delta
            )
            ledger.pending_realization = max(
                _ZERO, _d(ledger.pending_realization) - fill_net_delta
            )
            ledger.updated_at = utc_now()
            order.updated_at = utc_now()

        # 补价成功后必须转出 reconcile_pending_price，并在同一轮关闭终态残余。
        if is_terminal:
            if filled_qty > 0 and avg_price is None:
                order.status = "reconcile_pending_price"
                order.updated_at = utc_now()
                return {
                    "client_order_id": order.client_order_id,
                    "action": "pending_price_terminal",
                }

            residual = _d(order.occupied_amount)
            if residual > 0:
                ledger = (
                    self.db.query(AccountSweepLedger)
                    .filter(AccountSweepLedger.account_id == order.account_id)
                    .populate_existing()
                    .with_for_update()
                    .first()
                )
                if ledger is None:
                    return {
                        "client_order_id": order.client_order_id,
                        "action": "ledger_missing_for_residual",
                    }
                self._release_inflight(
                    ledger=ledger,
                    amount=residual,
                    order=order,
                    reason="terminal_residual",
                )
                ledger.updated_at = utc_now()
                order.occupied_amount = _ZERO

            order.status = bridge_status
            order.updated_at = utc_now()
            if item.get("order_id") or item.get("cl_ord_id"):
                order.bridge_order_id = (
                    str(item.get("order_id") or item.get("cl_ord_id") or "")
                    or order.bridge_order_id
                )
            return {
                "client_order_id": order.client_order_id,
                "action": (
                    "closed_after_price"
                    if previous_status == "reconcile_pending_price"
                    else "closed"
                ),
                "status": order.status,
                "released_residual": str(residual),
            }

        if bridge_status and order.status != "reconcile_pending_price":
            if bridge_status in _NON_TERMINAL_REALIZATION_STATUSES:
                order.status = bridge_status
            elif bridge_status not in _TERMINAL_STATUSES:
                # 未知 bridge 枚举 fail-closed：保持占用且纳入后续 strict 对账。
                order.status = "submission_unknown"
                self._append_event(
                    account_id=order.account_id,
                    event_type="reconcile_anomaly",
                    payload={
                        "client_order_id": order.client_order_id,
                        "reason": "unknown_bridge_order_status",
                        "bridge_status": bridge_status,
                    },
                    trade_date=order.trade_date,
                )
            order.updated_at = utc_now()
        return {
            "client_order_id": order.client_order_id,
            "action": "updated",
            "status": order.status,
            "filled_quantity": order.filled_quantity,
        }

    # ------------------------------------------------------------------
    # 下单
    # ------------------------------------------------------------------

    def _place_candidates(
        self,
        *,
        account_id: str,
        trade_date: str,
        remaining: Decimal,
        sweep_step: Decimal,
    ) -> list[dict[str, Any]]:
        snap_raw = self.bridge.get_account_snapshot()
        if snap_raw is None:
            return [{"error": "bridge_snapshot_unavailable"}]
        snap = normalize_bridge_account_snapshot(snap_raw)
        positions = snap.get("positions") or []

        # 仅浮盈持仓，pnl_ratio 降序
        candidates: list[dict[str, Any]] = []
        for p in positions:
            if not isinstance(p, dict):
                continue
            qty = int(p.get("quantity") or 0)
            # 归一化后的 broker 可用数量规避 T+1
            available_qty = int(p.get("sellable_quantity") or 0)
            if available_qty <= 0:
                available_qty = 0
            sellable = min(qty, available_qty) if available_qty > 0 else 0
            # 若无 available 字段，保守跳过（避免 T+1 拒单）
            if sellable < _LOT_SIZE:
                continue
            price = float(p.get("price") or p.get("latest_price") or 0)
            avg_cost = float(p.get("avg_cost") or p.get("vwap") or 0)
            if price <= 0 or avg_cost <= 0:
                continue
            pnl_ratio = (price - avg_cost) / avg_cost
            if pnl_ratio <= 0:
                continue
            candidates.append(
                {
                    "symbol": str(p.get("symbol") or "").strip(),
                    "sellable": sellable,
                    "price": price,
                    "pnl_ratio": pnl_ratio,
                }
            )
        candidates.sort(key=lambda x: x["pnl_ratio"], reverse=True)

        placed: list[dict[str, Any]] = []
        budget = remaining
        for c in candidates:
            if budget < sweep_step:
                break
            symbol = c["symbol"]
            if not symbol:
                continue
            # 整手累计，不超过 budget
            max_by_budget = int(float(budget) / c["price"] / _LOT_SIZE) * _LOT_SIZE
            qty = min(c["sellable"], max_by_budget)
            qty = (qty // _LOT_SIZE) * _LOT_SIZE
            if qty < _LOT_SIZE:
                continue
            estimated_gross = _d(qty * c["price"])
            estimated_net = estimate_net_proceeds(estimated_gross)
            if estimated_net <= 0:
                continue
            # occupied 用估算净回款（保守预留）
            occupied = estimated_net

            result = self._db_first_place(
                account_id=account_id,
                trade_date=trade_date,
                symbol=symbol,
                quantity=qty,
                limit_price=c["price"],
                estimated_amount=estimated_gross,
                occupied_amount=occupied,
            )
            placed.append(result)
            if result.get("accepted") or result.get("submission_unknown"):
                budget = max(_ZERO, budget - occupied)
        return placed

    def _db_first_place(
        self,
        *,
        account_id: str,
        trade_date: str,
        symbol: str,
        quantity: int,
        limit_price: float,
        estimated_amount: Decimal,
        occupied_amount: Decimal,
    ) -> dict[str, Any]:
        # DB-first 意图事务：重新 NOWAIT 锁台账并复核额度，绝不依赖轮次的陈旧对象。
        try:
            ledger = (
                self.db.query(AccountSweepLedger)
                .filter(AccountSweepLedger.account_id == account_id)
                .populate_existing()
                .with_for_update(nowait=True)
                .first()
            )
        except OperationalError:
            self.db.rollback()
            return {
                "skipped": True,
                "reason": "realization_busy_at_intent",
                "symbol": symbol,
            }
        if ledger is None or ledger.status != LEDGER_STATUS_ENABLED:
            self.db.rollback()
            return {
                "skipped": True,
                "reason": "ledger_unavailable_at_intent",
                "symbol": symbol,
            }

        remaining = self._remaining_budget(ledger, account_id, trade_date)
        if occupied_amount > remaining:
            self.db.rollback()
            return {
                "skipped": True,
                "reason": "insufficient_remaining_at_intent",
                "symbol": symbol,
                "remaining": str(remaining),
                "requested_occupied": str(occupied_amount),
            }

        max_seq = (
            self.db.query(func.max(AccountRealizationOrder.sequence))
            .filter(
                AccountRealizationOrder.account_id == account_id,
                AccountRealizationOrder.trade_date == trade_date,
                AccountRealizationOrder.symbol == symbol,
            )
            .scalar()
        )
        sequence = int(max_seq or 0) + 1
        client_order_id = (
            f"sweep_realize_{account_id}_{trade_date}_{symbol}_{sequence}_{uuid.uuid4().hex[:8]}"
        )[:160]
        order = AccountRealizationOrder(
            account_id=account_id,
            trade_date=trade_date,
            symbol=symbol,
            sequence=sequence,
            client_order_id=client_order_id,
            status="pending",
            quantity=quantity,
            filled_quantity=0,
            limit_price=limit_price,
            estimated_amount=estimated_amount,
            estimated_net_proceeds=_ZERO,
            occupied_amount=occupied_amount,
        )
        # inflight 自意图创建起参与 sizing；与 order INSERT 同事务提交。
        ledger.realization_inflight = _d(ledger.realization_inflight) + occupied_amount
        ledger.updated_at = utc_now()
        self.db.add(order)
        self.db.commit()
        order_id = order.id

        # 调 bridge
        resp = self.bridge.place_order(
            idempotency_key=client_order_id,
            symbol=symbol,
            side="SELL",
            quantity=quantity,
            price_mode="LIMIT",
            limit_price=limit_price,
        )
        submission = str(resp.get("submission_status") or "")
        order_status = str(resp.get("order_status") or "")

        # 写回 bridge 提交结果时重新锁定订单和台账。
        ledger = (
            self.db.query(AccountSweepLedger)
            .filter(AccountSweepLedger.account_id == account_id)
            .populate_existing()
            .with_for_update()
            .first()
        )
        order = (
            self.db.query(AccountRealizationOrder)
            .filter(AccountRealizationOrder.id == order_id)
            .populate_existing()
            .with_for_update()
            .first()
        )
        if order is None:
            return {
                "error": "order_missing_after_submit",
                "client_order_id": client_order_id,
            }

        if submission in {"rejected", "broker_rejected"} or order_status == "rejected":
            # 拒单释放占用
            if ledger is not None:
                self._release_inflight(
                    ledger=ledger,
                    amount=_d(order.occupied_amount),
                    order=order,
                    reason="submission_rejected",
                )
                ledger.updated_at = utc_now()
            order.occupied_amount = _ZERO
            order.status = "rejected"
            order.submitted_at = utc_now()
            order.updated_at = utc_now()
            order.extra = {
                **(order.extra or {}),
                "bridge_resp": {
                    k: resp.get(k)
                    for k in (
                        "submission_status",
                        "order_status",
                        "error",
                        "error_code",
                        "ord_rej_reason",
                        "ord_rej_reason_detail",
                    )
                },
            }
            self.db.commit()
            return {
                "accepted": False,
                "client_order_id": client_order_id,
                "status": "rejected",
                "symbol": symbol,
                "quantity": quantity,
            }

        if submission == "unknown" or order_status == "submission_unknown":
            # unknown 保持占用
            order.status = "submission_unknown"
            order.submitted_at = utc_now()
            order.updated_at = utc_now()
            order.bridge_order_id = (
                str(resp.get("order_id") or resp.get("cl_ord_id") or "") or None
            )
            self.db.commit()
            return {
                "accepted": False,
                "submission_unknown": True,
                "client_order_id": client_order_id,
                "status": "submission_unknown",
                "symbol": symbol,
                "quantity": quantity,
            }

        # accepted：即使提交响应声称终态，仍以 strict 查询完成累计成交对账，
        # 不能直接写终态导致 occupied_amount 遗留。
        order.status = "submitted"
        order.submitted_at = utc_now()
        order.updated_at = utc_now()
        order.bridge_order_id = (
            str(resp.get("order_id") or resp.get("cl_ord_id") or "") or None
        )
        order.extra = {**(order.extra or {}), "submit_order_status": order_status}
        self.db.commit()
        return {
            "accepted": True,
            "client_order_id": client_order_id,
            "status": order.status,
            "symbol": symbol,
            "quantity": quantity,
            "occupied_amount": str(occupied_amount),
        }

    # ------------------------------------------------------------------
    # 恢复：submission_unknown / pending 且 bridge not found → 重发
    # ------------------------------------------------------------------

    def recover_resubmit(self, account_id: str | None = None) -> dict[str, Any]:
        """仅 success and not found 允许同幂等键重发。"""
        aid = resolve_account_id(account_id)
        orders = (
            self.db.query(AccountRealizationOrder)
            .filter(
                AccountRealizationOrder.account_id == aid,
                AccountRealizationOrder.status.in_(["pending", "submission_unknown"]),
            )
            .all()
        )
        results: list[dict[str, Any]] = []
        for order in orders:
            q = self.bridge.get_order_by_client_order_id_strict(order.client_order_id)
            if not q.success:
                results.append(
                    {
                        "client_order_id": order.client_order_id,
                        "action": "query_failed",
                        "error": q.error,
                    }
                )
                continue
            if q.found:
                results.append(self._reconcile_one(order))
                continue

            # 重发前刷新并锁定订单，避免基于会话缓存状态重复提交。
            order = (
                self.db.query(AccountRealizationOrder)
                .filter(AccountRealizationOrder.id == order.id)
                .populate_existing()
                .with_for_update()
                .first()
            )
            if order is None or order.status not in {
                "pending",
                "submission_unknown",
            }:
                results.append(
                    {
                        "client_order_id": (
                            order.client_order_id if order is not None else None
                        ),
                        "action": "resubmit_skipped_state_changed",
                    }
                )
                continue
            # strict success and not found → 同幂等键重发
            resp = self.bridge.place_order(
                idempotency_key=order.client_order_id,
                symbol=order.symbol,
                side="SELL",
                quantity=order.quantity,
                price_mode="LIMIT",
                limit_price=order.limit_price,
            )
            submission = str(resp.get("submission_status") or "")
            if submission in {"rejected", "broker_rejected"}:
                ledger = (
                    self.db.query(AccountSweepLedger)
                    .filter(AccountSweepLedger.account_id == aid)
                    .populate_existing()
                    .with_for_update()
                    .first()
                )
                if ledger is not None:
                    self._release_inflight(
                        ledger=ledger,
                        amount=_d(order.occupied_amount),
                        order=order,
                        reason="resubmit_rejected",
                    )
                    ledger.updated_at = utc_now()
                order.occupied_amount = _ZERO
                order.status = "rejected"
            elif submission == "unknown":
                order.status = "submission_unknown"
            else:
                # 重发响应也必须经下一轮 strict 查询完成累计成交对账。
                order.status = "submitted"
            order.submitted_at = utc_now()
            order.updated_at = utc_now()
            results.append(
                {
                    "client_order_id": order.client_order_id,
                    "action": "resubmitted",
                    "status": order.status,
                }
            )
        if results:
            self.db.commit()
        return {"items": results}

    def force_close(
        self,
        *,
        client_order_id: str,
        note: str,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        """人工强制关单入口：先取账户级下单门，再进入 :meth:`_force_close_impl`。

        强制关单本身不下单，但会把订单占用整笔释放回台账（``realization_inflight``
        减少即 ``capital_hold`` 减少），与结算读 ``available_cash``、日级买入循环只读
        一次 ``capital_hold`` 均存在竞态，必须互斥。拿不到门时抛 409 让运维重试。
        """
        if not note or not note.strip():
            raise SweepError("强制关闭必须填写 note", status_code=400)
        aid = resolve_account_id(account_id)
        gate = get_order_execution_gate(aid)
        with gate.try_hold_for_orders(
            "realization_force_close", wait_seconds=_MANUAL_GATE_WAIT_SECONDS
        ) as acquired:
            if not acquired:
                raise SweepError("下单执行中，请稍后重试强制关闭", status_code=409)
            return self._force_close_impl(
                client_order_id=client_order_id,
                note=note,
                account_id=aid,
            )

    def _force_close_impl(
        self,
        *,
        client_order_id: str,
        note: str,
        account_id: str,
    ) -> dict[str, Any]:
        """人工终止不可恢复变现订单主体；必须留存备注与事件。

        调用方必须已持有账户级下单门。
        """
        aid = account_id
        # strict success/not found 已证明不存在活单，可作为人工释放的安全出口；
        # strict found 时仍必须为终态，禁止释放真实在途卖单。
        strict = self.bridge.get_order_by_client_order_id_strict(client_order_id)
        if not strict.success:
            raise SweepError(
                f"bridge 订单查询失败，拒绝强制关闭: {strict.error}",
                status_code=503,
            )
        if not strict.found:
            bridge_status = None
            close_reason = "bridge_order_absent"
        else:
            bridge_status = str(strict.items[0].get("order_status") or "").strip()
            if bridge_status not in _TERMINAL_STATUSES:
                raise SweepError(
                    f"bridge 订单尚未终态: {bridge_status}", status_code=409
                )
            close_reason = "bridge_order_terminal"

        order = (
            self.db.query(AccountRealizationOrder)
            .filter(
                AccountRealizationOrder.account_id == aid,
                AccountRealizationOrder.client_order_id == client_order_id,
            )
            .populate_existing()
            .with_for_update()
            .first()
        )
        if order is None:
            raise SweepError("变现订单不存在", status_code=404)
        if order.status not in _NON_TERMINAL_REALIZATION_STATUSES:
            raise SweepError(
                f"仅可强制关闭未终态订单，当前状态={order.status}",
                status_code=409,
            )
        ledger = (
            self.db.query(AccountSweepLedger)
            .filter(AccountSweepLedger.account_id == aid)
            .populate_existing()
            .with_for_update()
            .first()
        )
        if ledger is None:
            raise SweepError("台账不存在", status_code=404)

        occupied = _d(order.occupied_amount)
        previous_status = order.status
        self._release_inflight(
            ledger=ledger,
            amount=occupied,
            order=order,
            reason="manual_force_close",
        )
        order.occupied_amount = _ZERO
        order.status = "force_closed"
        order.updated_at = utc_now()
        order.extra = {
            **(order.extra or {}),
            "force_close_note": note.strip(),
            "force_closed_at": utc_now().isoformat(),
        }
        ledger.updated_at = utc_now()
        self._append_event(
            account_id=aid,
            event_type="force_close",
            payload={
                "client_order_id": client_order_id,
                "order_id": order.id,
                "previous_status": previous_status,
                "bridge_status": bridge_status,
                "reason": close_reason,
                "released_occupied_amount": str(occupied),
                "note": note.strip(),
            },
            trade_date=order.trade_date,
        )
        self.db.commit()
        return {
            "client_order_id": client_order_id,
            "status": order.status,
            "released_occupied_amount": str(occupied),
        }

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def list_orders(
        self,
        *,
        account_id: str | None = None,
        trade_date: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        aid = resolve_account_id(account_id)
        q = self.db.query(AccountRealizationOrder).filter(
            AccountRealizationOrder.account_id == aid
        )
        if trade_date:
            q = q.filter(AccountRealizationOrder.trade_date == trade_date)
        rows = (
            q.order_by(AccountRealizationOrder.created_at.desc())
            .limit(min(max(1, limit), 200))
            .all()
        )
        return [
            {
                "id": r.id,
                "account_id": r.account_id,
                "trade_date": r.trade_date,
                "symbol": r.symbol,
                "sequence": r.sequence,
                "client_order_id": r.client_order_id,
                "status": r.status,
                "quantity": r.quantity,
                "filled_quantity": r.filled_quantity,
                "limit_price": r.limit_price,
                "estimated_amount": str(r.estimated_amount),
                "estimated_net_proceeds": str(r.estimated_net_proceeds),
                "occupied_amount": str(r.occupied_amount),
                "bridge_order_id": r.bridge_order_id,
                "submitted_at": r.submitted_at.isoformat() if r.submitted_at else None,
            }
            for r in rows
        ]

    def count_non_terminal(self, account_id: str | None = None) -> int:
        aid = resolve_account_id(account_id)
        return (
            self.db.query(AccountRealizationOrder)
            .filter(
                AccountRealizationOrder.account_id == aid,
                AccountRealizationOrder.status.in_(
                    sorted(_NON_TERMINAL_REALIZATION_STATUSES)
                ),
            )
            .count()
        )

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _release_inflight(
        self,
        *,
        ledger: AccountSweepLedger,
        amount: Decimal,
        order: AccountRealizationOrder,
        reason: str,
    ) -> None:
        """释放订单占用；台账不足时记录异常，禁止静默钳制。"""
        current = _d(ledger.realization_inflight)
        if amount > current:
            self._append_event(
                account_id=ledger.account_id,
                event_type="reconcile_anomaly",
                payload={
                    "client_order_id": order.client_order_id,
                    "reason": "realization_inflight_underflow",
                    "operation": reason,
                    "ledger_inflight": str(current),
                    "release_amount": str(amount),
                    "occupied_amount": str(order.occupied_amount),
                },
                trade_date=order.trade_date,
            )
            ledger.realization_inflight = _ZERO
            return
        ledger.realization_inflight = current - amount

    def _remaining_budget(
        self,
        ledger: AccountSweepLedger,
        account_id: str,
        trade_date: str,
    ) -> Decimal:
        """当前可新建意图的净额预算；必须在台账行锁内调用。"""
        remaining = max(
            _ZERO,
            _d(ledger.pending_realization) - _d(ledger.realization_inflight),
        )
        daily_cap = _d(settings.paper_trading_sweep_realization_daily_cap)
        if daily_cap > 0:
            remaining = max(
                _ZERO,
                min(
                    remaining,
                    daily_cap - self._day_estimated_net_total(account_id, trade_date),
                ),
            )
        return remaining

    def _day_estimated_net_total(self, account_id: str, trade_date: str) -> Decimal:
        """当日已提交订单的预计净回款，和 net 口径 daily_cap 保持一致。"""
        rows = (
            self.db.query(AccountRealizationOrder)
            .filter(
                AccountRealizationOrder.account_id == account_id,
                AccountRealizationOrder.trade_date == trade_date,
                AccountRealizationOrder.status.notin_(["rejected", "force_closed"]),
            )
            .all()
        )
        total = _ZERO
        for r in rows:
            total += estimate_net_proceeds(_d(r.estimated_amount))
        return total

    def _append_event(
        self,
        *,
        account_id: str,
        event_type: str,
        payload: dict[str, Any],
        trade_date: str | None = None,
    ) -> None:
        self.db.add(
            AccountSweepEvent(
                event_uid=str(uuid.uuid4()),
                account_id=account_id,
                event_type=event_type,
                trade_date=trade_date,
                payload=payload,
            )
        )
