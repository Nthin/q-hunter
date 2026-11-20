"""模拟交易委托对账与持仓同步 sub-service。

负责：
- `sync_positions`：从 bridge 同步持仓 → 本地 PaperPosition + session.metrics_json。
- `reconcile_orders`：未终态订单状态轮询、bridge_order_id 反查、自动平单、stale buy 撤单。
- 单笔交易 PnL 回填（`apply_trade_pnl_if_possible`）。
- 同日卖单阻塞判定（`find_same_day_blocking_sell_trade`）。
- 公开 open buy / open sell 列表与 map（被 intraday 直接使用）。
- 本地持仓加载（`load_local_positions`）。

跨域调用：
- `_place_buy_order` / `_place_sell_order` 在落库前会调
  `service.reconciler.apply_trade_pnl_if_possible(...)`。
- daily / intraday 会用 `get_open_buy_trade_map` / `get_open_sell_trade_map`
  / `find_same_day_blocking_sell_trade` / `load_local_positions`
  / `find_same_day_blocking_sell_trade`。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.db.models import PaperPosition, PaperTrade
from app.services.bridge_adapter import _TERMINAL_STATUSES
from app.services.paper_trading_accounting import (
    actual_execution_fee_total,
    actual_realized_pnl_fee_total,
    extract_trusted_account_capital,
    get_trade_execution_fees,
    merge_execution_fees,
    normalize_execution_fees,
)
from app.services.paper_trading_base import (
    SERVICE_LAYER_L1_ATOMIC,
    BasePaperSubService,
)
from app.services.paper_trading_helpers import (
    ORDER_STATUS_SUBMISSION_UNKNOWN,
    RETRY_FINAL_FAILED_AT_KEY,
    RETRY_FINAL_FAILED_KEY,
    RETRY_MAX_ATTEMPTS,
    RETRY_TERMINATED_AT_KEY,
    RETRY_TERMINATED_BY_CHILD_KEY,
    RETRY_TRIGGER_REASON_KEY,
    _OPEN_BUY_CANCEL_ERROR_CODE_KEY,
    _OPEN_BUY_CANCEL_ERROR_KEY,
    _OPEN_BUY_CANCEL_LAST_ATTEMPT_AT_KEY,
    _OPEN_BUY_CANCEL_LIMIT_UP_HOLD_AT_KEY,
    _OPEN_BUY_CANCEL_LIMIT_UP_HOLD_REASON,
    _OPEN_BUY_CANCEL_LIMIT_UP_HOLD_TIMEOUT_REASON,
    _LIMIT_UP_BUY_HOLD_MAX_AGE,
    _OPEN_BUY_CANCEL_MIN_AGE,
    _OPEN_BUY_CANCEL_REASON_KEY,
    _OPEN_BUY_CANCEL_REQUESTED_AT_KEY,
    _OPEN_BUY_CANCEL_RETRY_COOLDOWN,
    _OPEN_BUY_CANCEL_SUBMISSION_STATUS_KEY,
    _LIMIT_UP_BUY_HOLD_KEY,
    _OPEN_BUY_ORDER_STATUSES,
    _OPEN_SELL_CANCEL_ERROR_CODE_KEY,
    _OPEN_SELL_CANCEL_ERROR_KEY,
    _OPEN_SELL_CANCEL_LAST_ATTEMPT_AT_KEY,
    _OPEN_SELL_CANCEL_MIN_AGE,
    _OPEN_SELL_CANCEL_REASON_KEY,
    _OPEN_SELL_CANCEL_REASON_STALE,
    _OPEN_SELL_CANCEL_REQUESTED_AT_KEY,
    _OPEN_SELL_CANCEL_RETRY_COOLDOWN,
    _OPEN_SELL_CANCEL_SUBMISSION_STATUS_KEY,
    _OPEN_SELL_ORDER_STATUSES,
    _RECONCILABLE_ORDER_STATUSES,
    _RECONCILE_MISSING_ORDER_AUTO_CLOSED_AT_KEY,
    _RECONCILE_MISSING_ORDER_COUNT_KEY,
    _RECONCILE_MISSING_ORDER_LAST_AT_KEY,
    _RECONCILE_MISSING_ORDER_MIN_AGE,
    _RECONCILE_MISSING_ORDER_REASON_KEY,
    _RECONCILE_MISSING_ORDER_THRESHOLD,
    _RECONCILE_PENDING_CANCEL_AUTO_CLOSED_AT_KEY,
    _RECONCILE_PENDING_CANCEL_FIRST_SEEN_AT_KEY,
    _RECONCILE_PENDING_CANCEL_LAST_AT_KEY,
    _RECONCILE_PENDING_CANCEL_MIN_AGE,
    _RECONCILE_PENDING_CANCEL_REASON_KEY,
    _coerce_positive_int,
    _counts_as_effective_order,
    _is_open_buy_order_status,
    _is_open_sell_order_status,
    _is_stale_open_sell_price,
    _is_retry_backoff_satisfied,
    _is_submission_uncertain_trade,
    _is_trade_retry_terminated,
    _parse_optional_datetime,
    SLOT_OCCUPYING_BUY_STATUSES,
    estimate_buy_fees,
    normalize_decision_time_cst,
    occupying_buy_orders_from_broker_orders,
    should_reserve_batch_slot,
    trade_matches_trade_date,
    _resolve_retry_attempt_count,
    _resolve_retry_root_trade_id,
    _resolve_retry_trigger_reason,
    _should_auto_close_missing_uncertain_trade,
    _to_normalized_text,
    _to_optional_float,
    _utc_now,
    classify_trade_submission_result,
    derive_trade_pnl_from_snapshot,
    make_trade_idempotency_prefix,
)

logger = logging.getLogger(__name__)

_LEGACY_PENDING_NEW_RECOVERY_ATTEMPTED_AT_KEY = (
    "legacy_pending_new_recovery_attempted_at"
)
_LEGACY_PENDING_NEW_RECOVERY_RETRY_COOLDOWN = timedelta(minutes=30)


def _align_datetime_axis(now: datetime, other: datetime) -> tuple[datetime, datetime]:
    """把两个 datetime 对齐到同一时间轴，避免 tz 混用导致比较抛 TypeError。

    生产 PG 的 `DateTime(timezone=True)` 返回 tz-aware，而本地 SQLite 与部分旧行
    返回 naive。直接相减会抛 "can't subtract offset-naive and offset-aware"。
    这里只对齐时区标记，不改变实际时刻语义：naive 一侧按另一侧的时区补齐。
    """
    if (now.tzinfo is None) == (other.tzinfo is None):
        return now, other
    if now.tzinfo is None:
        return now.replace(tzinfo=other.tzinfo), other
    return now, other.replace(tzinfo=now.tzinfo)


class OrderReconcilerService(BasePaperSubService):
    """委托对账与持仓同步 sub-service。

    Phase B-16 layering（差距报告 3.4）：L1 atomic。可调 L0
    (``lifecycle``) 做会话校验；同层 peer 仅允许 ``orders`` / ``attribution``。
    """

    SERVICE_LAYER = SERVICE_LAYER_L1_ATOMIC
    ALLOWED_CROSS_CALLS = frozenset({"lifecycle", "orders", "attribution"})

    # ---- open buy/sell 列表与 map -------------------------------------------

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

    def get_slot_occupying_buy_trades(self, session_id: int) -> list[PaperTrade]:
        """返回占槽买单对象列表（排除已被子重试单接管的父单）。"""
        rows = (
            self.db.query(PaperTrade)
            .filter(
                PaperTrade.session_id == session_id,
                PaperTrade.direction == "buy",
                PaperTrade.order_status.in_(sorted(SLOT_OCCUPYING_BUY_STATUSES)),
            )
            .order_by(PaperTrade.created_at.asc())
            .all()
        )
        return [trade for trade in rows if not _is_trade_retry_terminated(trade)]

    def get_today_buy_trades(
        self,
        session_id: int,
        trade_date: str,
        symbol: str | None = None,
    ) -> list[PaperTrade]:
        """加载该会话当日全部买单（含成交/部分成交/在途/撤单/拒单），供早段累计新增预算核定。"""
        query = self.db.query(PaperTrade).filter(
            PaperTrade.session_id == session_id,
            PaperTrade.direction == "buy",
        )
        if symbol is not None:
            query = query.filter(PaperTrade.symbol == symbol)
        rows = query.order_by(PaperTrade.created_at.asc(), PaperTrade.id.asc()).all()
        return [trade for trade in rows if trade_matches_trade_date(trade, trade_date)]

    def get_slot_occupying_buy_symbols(self, session_id: int) -> set[str]:
        """占持仓槽位的买单 symbol 集合（2026-08-31 委托行为修正 T3）。

        在 ``_OPEN_BUY_ORDER_STATUSES`` 之上额外纳入 ``bridge_error``：该状态代表
        提交结果不确定，订单可能已在 broker 侧形成持仓，必须占槽直到下一次
        strict sync/reconcile 给出确定结论。

        注意：本方法不区分"查询失败"与"成功但为空"——调用方必须使用
        :meth:`load_slot_occupying_buy_symbols_strict` 获取带成功标志的结果，
        不得把查询失败解释为空集合后继续开仓。
        """
        trades = self.get_slot_occupying_buy_trades(session_id)
        return {str(trade.symbol) for trade in trades if trade.symbol}

    def load_slot_occupying_buy_orders_strict(
        self, session_id: int
    ) -> tuple[bool, set[str], set[str], list[dict[str, Any]]]:
        """strict 版占槽买单查询：返回 ``(ok, local_symbols, broker_symbols, broker_orders)``。"""
        try:
            local_symbols = self.get_slot_occupying_buy_symbols(session_id)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "占槽买单本地查询失败 | session=%s err=%s",
                session_id,
                exc,
                exc_info=True,
            )
            return False, set(), set(), []
        query_result = self._service.bridge.query_orders_strict()
        if not query_result.success:
            logger.error(
                "占槽买单 broker 订单刷新失败，禁止解释为空集合 | session=%s err=%s",
                session_id,
                query_result.error,
            )
            return False, set(), set(), []
        broker_orders = occupying_buy_orders_from_broker_orders(query_result.items)
        broker_symbols = {
            str(order["symbol"]) for order in broker_orders if order.get("symbol")
        }
        return True, set(local_symbols), broker_symbols, broker_orders

    def load_slot_occupying_buy_symbols_strict(
        self, session_id: int
    ) -> tuple[bool, set[str], set[str]]:
        """strict 版占槽查询：返回 ``(ok, local_symbols, broker_symbols)``。

        ``ok=False`` 表示查询失败，集合视为未知而非空；调用方必须
        fail-closed（禁止新 OPEN/ADD）。
        """
        ok, local_symbols, broker_symbols, _ = self.load_slot_occupying_buy_orders_strict(
            session_id
        )
        return ok, local_symbols, broker_symbols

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
        from app.services.paper_trading_helpers import _should_block_same_day_sell_retry

        for trade in trades:
            if _should_block_same_day_sell_retry(trade):
                return trade
        return None

    # ---- 本地持仓加载 -------------------------------------------------------

    def load_local_positions(self, session_id: int) -> dict[str, PaperPosition]:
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

    # ---- 持仓同步 -----------------------------------------------------------

    def sync_positions(
        self,
        session_id: int,
        *,
        account_snapshot: Any = ...,
        validated_capital: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """从 bridge 同步持仓状态到本地 PaperPosition。

        写入前严格校验账户资金（显式可用现金或可验证净额、总权益）与持仓明细
        （不得把缺失/异常/与 position_count 或 market_value 矛盾的 positions 当作空仓
        清零旧持仓）；真实空仓 ``positions=[]`` 且校验通过时仍正常清零本地旧持仓。
        快照不可用或校验失败时**不改账户现金、不改 metrics_json、不改任何持仓、不提交**，
        返回空列表；需要 fail-closed 的调用方走 :meth:`sync_positions_strict`。
        """
        self.last_sync_error: tuple[str, str] | None = None
        session = self._service.lifecycle.get_session(session_id)
        bridge_snap = (
            self._service.bridge.get_account_snapshot()
            if account_snapshot is ...
            else account_snapshot
        )

        if bridge_snap is None:
            self.last_sync_error = (
                "broker_account_snapshot_unavailable",
                "broker 未返回账户快照",
            )
            return []

        capital = (
            validated_capital
            if isinstance(validated_capital, dict) and validated_capital.get("ok")
            else extract_trusted_account_capital(bridge_snap, require_positions=True)
        )
        if not capital.get("ok"):
            reason = str(capital.get("reason") or "broker_account_snapshot_invalid")
            detail = str(capital.get("detail") or "broker 账户快照校验失败")
            self.last_sync_error = (reason, detail)
            logger.error(
                "sync_positions 拒绝不可信 broker 快照（保持原账户与持仓不变） | "
                "session=%s reason=%s detail=%s",
                session_id,
                reason,
                detail,
            )
            return []

        result: list[dict[str, Any]] = []
        session.current_cash = float(capital["available_cash"])
        session.metrics_json = {
            **(session.metrics_json or {}),
            "terminal_account": {
                "total_assets": float(capital["total_equity"]),
                "available_cash": float(capital["available_cash"]),
                "frozen_cash": capital.get("frozen_cash"),
                "holding_market_value": float(
                    capital.get("holding_market_value") or 0.0
                ),
                "floating_pnl": float(capital.get("floating_pnl") or 0.0),
                "position_count": int(capital.get("position_count") or 0),
                "synced_at": _utc_now().isoformat(),
            },
        }

        bridge_positions = capital.get("positions", [])
        seen_symbols: set[str] = set()

        for bp in bridge_positions:
            symbol = str(bp.get("symbol", "")).strip()
            if not symbol:
                continue
            seen_symbols.add(symbol)

            qty = int(float(bp.get("quantity") or 0))
            sellable_qty = int(float(bp.get("sellable_quantity")))
            volume_today = int(float(bp.get("volume_today") or 0))
            order_frozen = int(float(bp.get("order_frozen") or 0))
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
                    "sellable_quantity": sellable_qty,
                    "volume_today": volume_today,
                    "order_frozen": order_frozen,
                    "avg_cost": avg_cost,
                    "market_value": market_value,
                }
            )

        # 清零 bridge 已确认不再持有的本地持仓（仅在快照严格校验通过后执行）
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

    def sync_positions_strict_with_snapshot(
        self, session_id: int
    ) -> tuple[bool, list[dict[str, Any]], dict[str, Any] | None]:
        """strict 版持仓同步并返回原始 broker 账户快照，避免同一批次重复查 /account。

        严格校验先于账户/持仓写回：凡资金字段缺失/不可验证或持仓明细缺失/矛盾，
        立即 fail-closed 返回 False，绝不写入 session 资金或清零旧持仓。
        """
        self.last_sync_error = None
        try:
            snapshot = self._service.bridge.get_account_snapshot()
        except Exception as exc:  # noqa: BLE001
            self.last_sync_error = (
                "broker_account_snapshot_error",
                f"broker 账户快照查询异常: {type(exc).__name__}: {exc}",
            )
            logger.error(
                "strict 持仓同步失败 | session=%s err=%s",
                session_id,
                exc,
                exc_info=True,
            )
            return False, [], None
        capital = extract_trusted_account_capital(snapshot, require_positions=True)
        if not capital.get("ok"):
            reason = str(capital.get("reason") or "broker_account_snapshot_invalid")
            detail = str(capital.get("detail") or "broker 账户快照不可信")
            self.last_sync_error = (reason, detail)
            logger.error(
                "strict 持仓同步拒绝不可信 broker 快照（未写回账户与持仓） | "
                "session=%s reason=%s detail=%s",
                session_id,
                reason,
                detail,
            )
            return False, [], None
        try:
            positions = self.sync_positions(
                session_id,
                account_snapshot=snapshot,
                validated_capital=capital,
            )
            return True, positions, snapshot
        except Exception as exc:  # noqa: BLE001
            self.last_sync_error = (
                "broker_position_sync_apply_failed",
                f"strict 持仓同步应用失败: {type(exc).__name__}: {exc}",
            )
            logger.error(
                "strict 持仓同步应用失败 | session=%s err=%s",
                session_id,
                exc,
                exc_info=True,
            )
            return False, [], None

    def sync_positions_strict(
        self, session_id: int
    ) -> tuple[bool, list[dict[str, Any]]]:
        """strict 版持仓同步：返回 ``(ok, positions)``（2026-08-31 委托行为修正 T3）。

        broker 查询失败与"成功但空持仓"必须区分：``ok=False`` 时 positions 视为
        未知，调用方必须 fail-closed（禁止新 OPEN/ADD），不得把失败解释为空仓。
        ``get_account_snapshot()`` 返回 ``None`` 视为查询失败，即使未抛异常。
        """
        ok, positions, _ = self.sync_positions_strict_with_snapshot(session_id)
        return ok, positions

    # ---- 订单对账 -----------------------------------------------------------

    def _load_legacy_pending_new_recovery_candidates(
        self, session_id: int
    ) -> list[PaperTrade]:
        now_cst = _utc_now().astimezone(ZoneInfo("Asia/Shanghai"))
        cutoff = now_cst.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(
            ZoneInfo("UTC")
        )
        rows = (
            self.db.query(PaperTrade)
            .filter(
                PaperTrade.session_id == session_id,
                PaperTrade.order_status == "expired",
                PaperTrade.filled_quantity == 0,
                PaperTrade.submitted_at >= cutoff,
            )
            .all()
        )
        candidates = []
        now = _utc_now()
        for trade in rows:
            extra = trade.extra if isinstance(trade.extra, dict) else {}
            if _to_normalized_text(extra.get("submission_status")) != "accepted":
                continue
            attempted_at = _parse_optional_datetime(
                extra.get(_LEGACY_PENDING_NEW_RECOVERY_ATTEMPTED_AT_KEY)
            )
            if attempted_at is not None:
                if now.tzinfo is None and attempted_at.tzinfo is not None:
                    attempted_at = attempted_at.replace(tzinfo=None)
                elif now.tzinfo is not None and attempted_at.tzinfo is None:
                    attempted_at = attempted_at.replace(tzinfo=now.tzinfo)
                if now - attempted_at < _LEGACY_PENDING_NEW_RECOVERY_RETRY_COOLDOWN:
                    continue
            candidates.append(trade)
        return candidates

    def reconcile_orders(self, session_id: int) -> list[dict[str, Any]]:
        """检查未终态订单，从 bridge 查询最新状态并更新。"""
        self._service.lifecycle.get_session(session_id)  # 校验存在

        pending_trades = (
            self.db.query(PaperTrade)
            .filter(
                PaperTrade.session_id == session_id,
                PaperTrade.order_status.in_(sorted(_RECONCILABLE_ORDER_STATUSES)),
            )
            .all()
        )

        bridge = self._service.bridge
        legacy_recovery_trades = self._load_legacy_pending_new_recovery_candidates(
            session_id
        )
        legacy_recovery_ids = {trade.id for trade in legacy_recovery_trades}
        pending_trades.extend(legacy_recovery_trades)
        if not pending_trades:
            return []

        if legacy_recovery_trades:
            attempted_at = _utc_now().isoformat()
            for trade in legacy_recovery_trades:
                extra = trade.extra.copy() if isinstance(trade.extra, dict) else {}
                extra[_LEGACY_PENDING_NEW_RECOVERY_ATTEMPTED_AT_KEY] = attempted_at
                trade.extra = extra

        query_result = bridge.query_orders_strict()
        if not query_result.success:
            logger.warning(
                "paper order reconcile skipped because bridge query failed: session=%s error=%s",
                session_id,
                query_result.error,
            )
            self.db.commit()
            return []

        orders_by_provider_id: dict[str, dict[str, Any]] = {}
        orders_by_client_id: dict[str, dict[str, Any]] = {}
        for item in query_result.items:
            provider_order_id = str(item.get("provider_order_id") or "").strip()
            client_order_id = str(item.get("client_order_id") or "").strip()
            if provider_order_id:
                orders_by_provider_id[provider_order_id] = item
            if client_order_id:
                orders_by_client_id[client_order_id] = item

        updated = []
        recovered_trade_ids: set[int] = set()
        for trade in pending_trades:
            is_legacy_recovery = trade.id in legacy_recovery_ids
            extra = trade.extra.copy() if isinstance(trade.extra, dict) else {}
            provider_order_id = str(trade.bridge_order_id or "").strip()
            client_order_id = str(
                extra.get("client_order_id") or trade.idempotency_key or ""
            ).strip()
            order_info = orders_by_provider_id.get(
                provider_order_id
            ) or orders_by_client_id.get(client_order_id)
            if order_info is not None and not provider_order_id:
                recovered_provider_order_id = str(
                    order_info.get("provider_order_id") or ""
                ).strip()
                if recovered_provider_order_id:
                    trade.bridge_order_id = recovered_provider_order_id
                    recovered_trade_ids.add(trade.id)
                    updated.append(
                        {
                            "trade_id": trade.id,
                            "bridge_order_id": recovered_provider_order_id,
                            "old_status": trade.order_status,
                            "new_status": trade.order_status,
                            "filled_quantity": int(trade.filled_quantity or 0),
                        }
                    )
            if order_info is None:
                if is_legacy_recovery:
                    continue
                extra = trade.extra.copy() if isinstance(trade.extra, dict) else {}
                miss_count = (
                    _coerce_positive_int(extra.get(_RECONCILE_MISSING_ORDER_COUNT_KEY))
                    + 1
                )
                now = _utc_now()
                extra[_RECONCILE_MISSING_ORDER_COUNT_KEY] = miss_count
                extra[_RECONCILE_MISSING_ORDER_LAST_AT_KEY] = now.isoformat()

                submitted_at = trade.submitted_at or trade.created_at or now
                if submitted_at.tzinfo is None and now.tzinfo is not None:
                    submitted_at = submitted_at.replace(tzinfo=now.tzinfo)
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
                "execution_fees": merge_execution_fees(
                    extra.get("execution_fees"),
                    normalize_execution_fees(
                        order_info,
                        filled_quantity=filled_qty,
                        source="bridge_order_query",
                    ),
                ),
            }
            for fee_key in ("realized_fee_coverage", "realized_pnl_fee_total"):
                if order_info.get(fee_key) is not None:
                    reconciled_extra[fee_key] = order_info[fee_key]
            if new_status == "rejected":
                reconciled_extra["submission_status"] = "broker_rejected"
                reconciled_extra["rejection_reason"] = (
                    order_info.get("error")
                    or order_info.get("ord_rej_reason_detail")
                    or order_info.get("ord_rej_reason")
                    or order_info.get("note")
                )
            fee_snapshot = reconciled_extra["execution_fees"]
            order_fee_total = actual_execution_fee_total(fee_snapshot)
            if order_fee_total is not None and trade.commission != order_fee_total:
                # commission 是历史兼容列；实际保存掘金“已成手续费”总额。
                trade.commission = order_fee_total
                changed = True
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
            self.apply_trade_pnl_if_possible(trade)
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

    # ---- stale sell 撤单（2026-10-26，§8.5）--------------------------------

    def cancel_stale_open_sells(self, session_id: int) -> int:
        """撤掉本会话中已失去成交可能的卖单，返回实际发出撤单的笔数。

        行情按 symbol 缓存，同一 tick 内多笔同标的订单只拉一次。仅在真的
        发生变更时提交，避免无意义的 flush。
        """
        try:
            trades = self.get_open_sell_trades(session_id)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "stale sell cancel skipped: local query failed | session=%s err=%s",
                session_id,
                exc,
                exc_info=True,
            )
            return 0
        if not trades:
            return 0

        quote_cache: dict[str, float | None] = {}
        cancelled = 0
        changed = False
        for trade in trades:
            try:
                touched = self._maybe_cancel_stale_open_sell(
                    trade, quote_cache=quote_cache
                )
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "stale sell cancel failed: trade_id=%s symbol=%s err=%s",
                    trade.id,
                    trade.symbol,
                    exc,
                    exc_info=True,
                )
                continue
            if not touched:
                continue
            changed = True
            if trade.order_status == "pending_cancel":
                cancelled += 1
        if changed:
            self.db.commit()
        return cancelled

    def _current_best_ask(
        self, symbol: str, cache: dict[str, float | None] | None = None
    ) -> float | None:
        """取当前卖一价；取不到返回 ``None``（调用方不得据此撤单）。"""
        key = str(symbol or "").strip()
        if not key:
            return None
        if cache is not None and key in cache:
            return cache[key]
        payload = None
        try:
            payload = self._service.bridge.get_quote_snapshot(key)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "stale sell cancel quote fetch failed: symbol=%s err=%s", key, exc
            )
        best_ask: float | None = None
        if isinstance(payload, dict):
            for field in ("best_ask_price", "ask_px_1"):
                best_ask = _to_optional_float(payload.get(field))
                if best_ask is not None:
                    break
        if cache is not None:
            cache[key] = best_ask
        return best_ask

    def _maybe_cancel_stale_open_sell(
        self,
        trade: PaperTrade,
        *,
        quote_cache: dict[str, float | None] | None = None,
    ) -> bool:
        """价格反向走高后卖单永远吸不到撮合时，主动撤单解除 open_sell 阻塞。

        背景：卖单只能 stale 滞留。订单既不成也不报错，每个 tick 都被
        ``open_sell_exists`` 挡住退出，收盘又挡住 Profit Sweep 静默检查。

        保守边界：
        - 只处理 ``_OPEN_SELL_ORDER_STATUSES`` 且带 ``bridge_order_id`` 的卖单；
          提交结果不确定（``submission_unknown`` / ``bridge_error``）保持冻结。
        - 行情取不到时不撤单；必须能确认当前卖一高于限价才动作。
        - 撤单成功只置 ``pending_cancel``，终态交给既有 reconcile 路径收敛。
        - 同单两次尝试至少隔 ``_OPEN_SELL_CANCEL_RETRY_COOLDOWN``。
        """
        if (
            trade.direction != "sell"
            or not trade.bridge_order_id
            or not _is_open_sell_order_status(trade.order_status)
        ):
            return False
        if _is_submission_uncertain_trade(trade):
            return False
        if trade.order_status == "pending_cancel":
            # 已在撤单途中，交给既有 pending_cancel 超时路径收口。
            return False

        remaining_qty = max(
            0, int(trade.quantity or 0) - int(trade.filled_quantity or 0)
        )
        if remaining_qty <= 0:
            return False

        now = _utc_now()
        submitted_at = trade.submitted_at or trade.created_at or now
        # 统一到同一时间轴：生产 PG 返回 tz-aware，本地 SQLite 与旧行可能返回
        # naive。「can't subtract offset-naive and offset-aware」不能当成「不需撤单」。
        now, submitted_at = _align_datetime_axis(now, submitted_at)
        if now - submitted_at < _OPEN_SELL_CANCEL_MIN_AGE:
            return False

        old_extra = trade.extra if isinstance(trade.extra, dict) else {}
        extra = old_extra.copy()
        last_attempt_at = _parse_optional_datetime(
            extra.get(_OPEN_SELL_CANCEL_LAST_ATTEMPT_AT_KEY)
        )
        if last_attempt_at is not None:
            aligned_now, aligned_attempt = _align_datetime_axis(now, last_attempt_at)
            if aligned_now - aligned_attempt < _OPEN_SELL_CANCEL_RETRY_COOLDOWN:
                return False

        best_ask = self._current_best_ask(trade.symbol, quote_cache)
        if not _is_stale_open_sell_price(trade.submitted_price, best_ask):
            return False

        cancel_resp = self._service.bridge.cancel_order(trade.bridge_order_id)
        cancel_submission_status = _to_normalized_text(
            cancel_resp.get("submission_status")
        )
        extra[_OPEN_SELL_CANCEL_LAST_ATTEMPT_AT_KEY] = now.isoformat()
        extra[_OPEN_SELL_CANCEL_REASON_KEY] = _OPEN_SELL_CANCEL_REASON_STALE
        extra[_OPEN_SELL_CANCEL_SUBMISSION_STATUS_KEY] = (
            cancel_submission_status or "unknown"
        )
        extra[_OPEN_SELL_CANCEL_ERROR_KEY] = cancel_resp.get(
            "error"
        ) or cancel_resp.get("message")
        extra[_OPEN_SELL_CANCEL_ERROR_CODE_KEY] = cancel_resp.get("error_code")
        extra["stale_sell_best_ask_at_cancel"] = best_ask

        if cancel_submission_status == "accepted":
            trade.order_status = str(
                cancel_resp.get("order_status") or "pending_cancel"
            )
            extra[_OPEN_SELL_CANCEL_REQUESTED_AT_KEY] = now.isoformat()
            logger.warning(
                "requested cancel for stale open sell order: trade_id=%s bridge_order_id=%s symbol=%s limit_price=%s best_ask=%s age_seconds=%s remaining_qty=%s status=%s",
                trade.id,
                trade.bridge_order_id,
                trade.symbol,
                trade.submitted_price,
                best_ask,
                round((now - submitted_at).total_seconds(), 1),
                remaining_qty,
                trade.order_status,
            )
        elif cancel_submission_status == "unsupported":
            logger.warning(
                "bridge cancel unsupported for stale open sell order: trade_id=%s bridge_order_id=%s symbol=%s limit_price=%s best_ask=%s",
                trade.id,
                trade.bridge_order_id,
                trade.symbol,
                trade.submitted_price,
                best_ask,
            )
        else:
            logger.warning(
                "bridge cancel failed for stale open sell order: trade_id=%s bridge_order_id=%s symbol=%s limit_price=%s best_ask=%s submission_status=%s error=%s",
                trade.id,
                trade.bridge_order_id,
                trade.symbol,
                trade.submitted_price,
                best_ask,
                cancel_submission_status or "unknown",
                cancel_resp.get("error") or cancel_resp.get("message"),
            )

        extra["order_status"] = trade.order_status
        if extra != old_extra:
            trade.extra = extra
        return True

    # ---- 单笔交易 PnL 回填（被 orders / reconciler 共用） -------------------

    def _apply_realized_fee_coverage_if_possible(self, trade: PaperTrade) -> bool:
        """以归因链同一 FIFO 配对合并买卖两端实际手续费。"""
        if (
            trade.id is None
            or _to_normalized_text(trade.direction) != "sell"
            or _to_normalized_text(trade.order_status) != "filled"
        ):
            return False
        # bridge 若明确给出全生命周期费用，优先保留，不用本地结果覆盖。
        extra = trade.extra if isinstance(trade.extra, dict) else {}
        detail = extra.get("realized_fee_detail")
        if actual_realized_pnl_fee_total(trade) is not None and not (
            isinstance(detail, dict)
            and detail.get("source") == "local_fifo_execution_fees"
        ):
            return False

        sell_fee = actual_execution_fee_total(get_trade_execution_fees(trade))
        sell_qty = int(trade.filled_quantity or trade.quantity or 0)
        if sell_fee is None or sell_qty <= 0:
            return False
        allocations = self._service.attribution.fifo_sell_allocations(trade)
        if sum(int(item.get("quantity") or 0) for item in allocations) != sell_qty:
            return False

        buy_fee_total = 0.0
        fee_allocations: list[dict[str, Any]] = []
        for allocation in allocations:
            buy = self.db.get(PaperTrade, allocation.get("buy_trade_id"))
            consumed = int(allocation.get("quantity") or 0)
            buy_qty = int(
                (buy.filled_quantity or buy.quantity or 0) if buy is not None else 0
            )
            if buy is None or consumed <= 0 or buy_qty <= 0:
                return False
            buy_order_fee = actual_execution_fee_total(get_trade_execution_fees(buy))
            if buy_order_fee is None:
                return False
            allocated_fee = buy_order_fee * consumed / buy_qty
            buy_fee_total += allocated_fee
            fee_allocations.append(
                {
                    "buy_trade_id": buy.id,
                    "quantity": consumed,
                    "buy_filled_quantity": buy_qty,
                    "buy_order_fee_total": round(buy_order_fee, 6),
                    "allocated_fee": round(allocated_fee, 6),
                }
            )

        realized_fee_total = round(buy_fee_total + sell_fee, 6)
        realized_fee_detail = {
            "schema_version": 1,
            "source": "local_fifo_execution_fees",
            "sell_order_fee_total": round(sell_fee, 6),
            "buy_fee_total": round(buy_fee_total, 6),
            "fifo_entry_allocations": fee_allocations,
            "covered_quantity": sell_qty,
        }
        patch = {
            **extra,
            "realized_fee_coverage": "full_lifecycle",
            "realized_pnl_fee_total": realized_fee_total,
            "realized_fee_detail": realized_fee_detail,
        }
        if patch == extra:
            return False
        trade.extra = patch
        return True

    def apply_trade_pnl_if_possible(self, trade: PaperTrade) -> None:
        self._apply_realized_fee_coverage_if_possible(trade)
        gross_pnl, net_pnl = derive_trade_pnl_from_snapshot(trade)
        trade.gross_pnl = gross_pnl
        trade.net_pnl = net_pnl
        # 任务 #6 - A：PnL 已知后回填归因明细的 gross/net pnl share（幂等）。
        # service 内部自带 try/except，失败仅 warning，不影响主链路。
        if trade.id is not None:
            self._service.attribution.apply_trade_pnl_attribution(trade)

    # ---- stale buy 撤单 -----------------------------------------------------

    def _maybe_cancel_stale_open_buy(self, trade: PaperTrade) -> bool:
        if (
            trade.direction != "buy"
            or not trade.bridge_order_id
            or not _is_open_buy_order_status(trade.order_status)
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
        limit_up_hold = extra.get(_LIMIT_UP_BUY_HOLD_KEY) is True
        if limit_up_hold and order_age < _LIMIT_UP_BUY_HOLD_MAX_AGE:
            if (
                extra.get(_OPEN_BUY_CANCEL_REASON_KEY)
                != _OPEN_BUY_CANCEL_LIMIT_UP_HOLD_REASON
            ):
                extra[_OPEN_BUY_CANCEL_REASON_KEY] = (
                    _OPEN_BUY_CANCEL_LIMIT_UP_HOLD_REASON
                )
                extra[_OPEN_BUY_CANCEL_LIMIT_UP_HOLD_AT_KEY] = now.isoformat()
                trade.extra = extra
            return extra != old_extra

        last_attempt_at = _parse_optional_datetime(
            extra.get(_OPEN_BUY_CANCEL_LAST_ATTEMPT_AT_KEY)
        )
        if (
            last_attempt_at is not None
            and now - last_attempt_at < _OPEN_BUY_CANCEL_RETRY_COOLDOWN
        ):
            return False

        cancel_resp = self._service.bridge.cancel_order(trade.bridge_order_id)
        cancel_submission_status = _to_normalized_text(
            cancel_resp.get("submission_status")
        )
        extra[_OPEN_BUY_CANCEL_LAST_ATTEMPT_AT_KEY] = now.isoformat()
        extra[_OPEN_BUY_CANCEL_REASON_KEY] = (
            _OPEN_BUY_CANCEL_LIMIT_UP_HOLD_TIMEOUT_REASON
            if limit_up_hold
            else "stale_open_buy_order"
        )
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

    # ---- 拒单自动重试 -----------------------------------

    def retry_rejected_orders(
        self,
        session_id: int,
        trade_date: str | None = None,
        *,
        now: datetime | None = None,
        bridge_positions_by_symbol: dict[str, dict[str, Any]] | None = None,
        max_positions: int | None = None,
        slot_gate: Any = None,
        sizing_context: Any = None,
        skip_buys: bool = False,
        broker_query_ok: bool = True,
    ) -> list[dict[str, Any]]:
        """扫描会话内可重试的拒单 / 未确认 trade，按指数退避节奏触发新一轮重试。

        触发条件（任一即可）：
          1. ``recommended_action == retry_later``（rate_limited / network_error
             类瞬时失败，由 :func:`classify_trade_submission_result` 标记）。
          2. ``order_status == submission_unknown`` 且已经过 :meth:`reconcile_orders`
             至少一次确认 broker 端无对应订单（依据
             ``extra['reconcile_submission_unknown_last_at']``）。

        退避：第 1 / 2 / 3 次重试相对上一笔失败时间分别延迟 60 / 180 / 540 秒
        （:data:`RETRY_BACKOFF_SECONDS`），未到时间窗口的 trade 当轮跳过。

        上限：同一根 trade 链路总重试次数不超过 :data:`RETRY_MAX_ATTEMPTS`，
        达到上限后通过 ``extra[RETRY_FINAL_FAILED_KEY]`` 终态标记，下次扫描跳过。

        重试 trade 的 idempotency_key 形如 ``parent_idempotency_key + _retry{N}``；
        实际下单走 :class:`OrderPlacementService`，并由其 ``retry_attempt`` /
        ``parent_trade`` 关键字参数注入 retry 元数据；卖单 retry 自动 bypass
        ``find_same_day_blocking_sell_trade``（父 trade 通过
        ``retry_terminated_by_child_trade_id`` 标记不再阻塞）。

        本方法**只在 intraday tick 主循环内被 :func:`_execute_intraday_impl` 调用**，
        必须紧跟在 ``reconcile_orders`` + ``sync_positions`` 之后，确保候选状态最新。

        参数：
            session_id: 会话主键。
            trade_date: 交易日（``YYYY-MM-DD``），缺省取 CST 当日。
            now: 测试注入用，覆盖"当前时间"基准。

        返回：每笔成功 retry 的元数据列表，包含 ``parent_trade_id`` /
        ``child_trade_id`` / ``attempt`` / ``direction`` / ``symbol`` /
        ``trigger_reason`` / ``child_status``。
        """
        self._service.lifecycle.get_session(session_id)  # 校验存在

        if now is None:
            now = _utc_now()
        if trade_date is None:
            trade_date = now.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()

        eligible_statuses = {
            "rejected",
            "bridge_error",
            ORDER_STATUS_SUBMISSION_UNKNOWN,
        }
        candidates = (
            self.db.query(PaperTrade)
            .filter(
                PaperTrade.session_id == session_id,
                PaperTrade.order_status.in_(sorted(eligible_statuses)),
            )
            .order_by(PaperTrade.id.asc())
            .all()
        )

        results: list[dict[str, Any]] = []
        any_state_changed = False
        for trade in candidates:
            trigger_reason = _resolve_retry_trigger_reason(trade)
            if trigger_reason is None:
                continue

            current_attempt = _resolve_retry_attempt_count(trade)
            next_attempt = current_attempt + 1
            if next_attempt > RETRY_MAX_ATTEMPTS:
                if self._mark_retry_final_failed(trade, now):
                    any_state_changed = True
                continue

            if not _is_retry_backoff_satisfied(trade, now, next_attempt):
                continue
            if skip_buys and (trade.direction or "").lower() == "buy":
                logger.error(
                    "retry buy skipped: slot gate/strict refresh unavailable | trade_id=%s",
                    trade.id,
                )
                continue

            root_id = _resolve_retry_root_trade_id(trade)
            if root_id is None or root_id <= 0:
                logger.warning(
                    "retry_rejected_orders: trade_id=%s missing root id, skipping",
                    trade.id,
                )
                continue
            root_trade = self.db.get(PaperTrade, root_id) or trade

            try:
                child_trade = self._dispatch_retry_for_trade(
                    trade,
                    root_trade,
                    next_attempt,
                    trade_date,
                    bridge_positions_by_symbol=bridge_positions_by_symbol,
                    max_positions=max_positions,
                    slot_gate=slot_gate,
                    sizing_context=sizing_context,
                    broker_query_ok=broker_query_ok,
                )
            except Exception:
                logger.warning(
                    "retry order dispatch failed: trade_id=%s symbol=%s direction=%s",
                    trade.id,
                    trade.symbol,
                    trade.direction,
                    exc_info=True,
                )
                continue

            if child_trade is None or child_trade.id == trade.id:
                # 没有发出 retry（idempotency 短路 / 价格无法获取等），下一轮再试
                continue

            self._mark_parent_terminated_by_retry(
                trade, child_trade, now, trigger_reason
            )
            any_state_changed = True
            results.append(
                {
                    "parent_trade_id": trade.id,
                    "child_trade_id": child_trade.id,
                    "attempt": next_attempt,
                    "direction": trade.direction,
                    "symbol": trade.symbol,
                    "trigger_reason": trigger_reason,
                    "child_status": child_trade.order_status,
                }
            )

        if any_state_changed:
            self.db.commit()
        return results

    def _dispatch_retry_for_trade(
        self,
        trade: PaperTrade,
        root_trade: PaperTrade,
        attempt: int,
        trade_date: str,
        *,
        bridge_positions_by_symbol: dict[str, dict[str, Any]] | None = None,
        max_positions: int | None = None,
        slot_gate: Any = None,
        sizing_context: Any = None,
        broker_query_ok: bool = True,
    ) -> PaperTrade | None:
        """根据 trade 方向调用 :class:`OrderPlacementService`，并把失败的父 trade 透传。

        注意 ``parent_trade`` 始终传入**直接父**（即 trade 自己），而不是 root；
        子 trade 通过 :meth:`_resolve_retry_root_trade_id` 自行回溯到 root。
        """
        session = self._service.lifecycle.get_session(trade.session_id)
        symbol = trade.symbol
        quantity = max(
            0,
            int(trade.quantity or 0) - int(trade.filled_quantity or 0),
        )
        if quantity <= 0:
            return None
        trigger_code = (
            trade.trigger_strategy_code or root_trade.trigger_strategy_code or "retry"
        )

        prev_close = self._service.orders.get_prev_close(symbol, trade_date)

        if trade.direction == "buy":
            price = trade.submitted_price
            if price is None or price <= 0:
                return None
            if slot_gate is None:
                logger.error(
                    "retry buy skipped: missing slot gate | trade_id=%s symbol=%s",
                    trade.id,
                    symbol,
                )
                return None
            active_sizing = (
                sizing_context
                if sizing_context is not None
                else getattr(slot_gate, "sizing_context", None)
            )
            if active_sizing is None:
                logger.error(
                    "retry buy skipped: missing trusted batch sizing context (fail-closed) | "
                    "trade_id=%s symbol=%s",
                    trade.id,
                    symbol,
                )
                return None
            with slot_gate.row_lock() as locked:
                if not locked or not slot_gate.sync_ok:
                    logger.error(
                        "retry buy skipped: row lock/reload failed | trade_id=%s symbol=%s",
                        trade.id,
                        symbol,
                    )
                    return None
                gate_state = slot_gate.state
                has_split_state = hasattr(gate_state, "position_symbols")
                position_symbols = (
                    set(getattr(gate_state, "position_symbols", set()) or set())
                    if has_split_state
                    else set()
                )
                batch_reserved = set(
                    getattr(gate_state, "batch_reserved", set()) or set()
                )
                local_open_trades = list(
                    getattr(slot_gate, "local_open_buy_trades", []) or []
                )
                other_local_buy_symbols = {
                    str(t.symbol)
                    for t in local_open_trades
                    if getattr(t, "symbol", None)
                    and getattr(t, "id", None) != trade.id
                    and not _is_trade_retry_terminated(t)
                }
                parent_bridge_id = str(getattr(trade, "bridge_order_id", "") or "").strip()
                parent_idem_key = str(getattr(trade, "idempotency_key", "") or "").strip()
                broker_open_orders = list(
                    getattr(slot_gate, "broker_open_buy_orders", []) or []
                )
                other_broker_buy_symbols = {
                    str(o.get("symbol") or "")
                    for o in broker_open_orders
                    if o.get("symbol")
                    and not (
                        (
                            parent_bridge_id
                            and str(o.get("provider_order_id") or "").strip()
                            == parent_bridge_id
                        )
                        or (
                            parent_idem_key
                            and str(o.get("client_order_id") or "").strip()
                            == parent_idem_key
                        )
                    )
                }
                if not broker_open_orders:
                    other_broker_buy_symbols = set(
                        getattr(gate_state, "strict_broker_buy_symbols", set()) or set()
                    )

                # 同标的若已有其它在途/不确定买单或本批已占槽，严禁重试重复下单
                if (
                    symbol in other_local_buy_symbols
                    or symbol in other_broker_buy_symbols
                    or symbol in batch_reserved
                ):
                    logger.warning(
                        "retry buy skipped: open/uncertain buy order already exists | "
                        "trade_id=%s symbol=%s",
                        trade.id,
                        symbol,
                    )
                    return None

                if has_split_state:
                    other_occupied = (
                        position_symbols
                        | other_local_buy_symbols
                        | other_broker_buy_symbols
                        | batch_reserved
                    )
                else:
                    other_occupied = set(getattr(gate_state, "occupied", set()) or set())

                limit = int(getattr(gate_state, "max_positions", 0) or max_positions or 0)
                is_add_retry = symbol in position_symbols
                # 只要占位 >= 新上限（含存量超新上限过渡态），新标的（含父单为 submission_unknown 者）
                # 绝不得借父单自身占槽绕过容量上限开出第 N+1 只。
                if not is_add_retry and limit > 0 and len(other_occupied) >= limit:
                    logger.warning(
                        "retry buy skipped by capacity: trade_id=%s symbol=%s "
                        "occupied_excluding_self=%s positions=%s max=%s",
                        trade.id,
                        symbol,
                        len(other_occupied),
                        len(position_symbols),
                        limit,
                    )
                    return None

                pos_map = getattr(slot_gate, "local_positions_by_symbol", None) or {}
                pos_obj = pos_map.get(symbol)
                current_pos_qty = (
                    int(getattr(pos_obj, "quantity", 0) or 0)
                    if pos_obj is not None
                    else 0
                )
                # 继承根买单的原始决策时点与早段预算边界：09:59 信号晚派/重试绝不得扩大原预算。
                root_extra = (
                    root_trade.extra if isinstance(getattr(root_trade, "extra", None), dict) else {}
                )
                trade_extra = (
                    trade.extra if isinstance(getattr(trade, "extra", None), dict) else {}
                )
                root_sb = (
                    root_extra.get("sizing_basis")
                    if isinstance(root_extra.get("sizing_basis"), dict)
                    else (
                        trade_extra.get("sizing_basis")
                        if isinstance(trade_extra.get("sizing_basis"), dict)
                        else {}
                    )
                )
                origin_decision_time = (
                    root_sb.get("open_window_decision_time_cst")
                    or getattr(root_trade, "submitted_at", None)
                    or getattr(root_trade, "created_at", None)
                    or getattr(trade, "submitted_at", None)
                    or getattr(trade, "created_at", None)
                )
                root_ow_applied = bool(root_sb.get("open_window_budget_applied") is True)
                root_ow_symbol_budget = (
                    root_sb.get("open_window_symbol_budget")
                    if root_ow_applied
                    else None
                )
                today_buy_trades = list(
                    getattr(slot_gate, "today_buy_trades", None)
                    or self.get_today_buy_trades(trade.session_id, trade_date, symbol=symbol)
                )
                sized = active_sizing.size_order(
                    symbol=symbol,
                    price=float(price),
                    current_position_qty=current_pos_qty,
                    local_open_buy_trades=local_open_trades,
                    is_add=is_add_retry,
                    exclude_trade_id=trade.id,
                    over_capacity_existing_positions=(
                        limit > 0 and len(position_symbols) > limit
                    ),
                    decision_time=origin_decision_time,
                    today_buy_trades=today_buy_trades,
                    force_open_window_budget=root_ow_applied,
                    max_open_window_symbol_budget=root_ow_symbol_budget,
                )
                lot_size = max(1, int(getattr(active_sizing, "lot_size", 100) or 100))
                allowed_qty = int(sized["qty"] or 0)
                retry_qty = (min(quantity, allowed_qty) // lot_size) * lot_size
                if retry_qty <= 0:
                    logger.warning(
                        "retry buy skipped by sizing/cash/limit: trade_id=%s symbol=%s "
                        "requested=%s allowed=%s outcome=%s detail=%s",
                        trade.id,
                        symbol,
                        quantity,
                        allowed_qty,
                        sized.get("block_outcome"),
                        sized.get("block_reason"),
                    )
                    return None

                open_window_applied = bool(sized.get("open_window_budget_applied"))
                sizing_basis = dict(sized["sizing_basis"])
                if retry_qty != allowed_qty:
                    notional = round(retry_qty * float(price), 2)
                    buy_fee = (
                        float(estimate_buy_fees(notional))
                        if getattr(active_sizing, "include_buy_fees", True)
                        else 0.0
                    )
                    sizing_basis["qty"] = retry_qty
                    sizing_basis["estimated_notional"] = notional
                    sizing_basis["estimated_buy_fee"] = buy_fee
                    sizing_basis["estimated_cash_cost"] = round(notional + buy_fee, 2)
                sizing_basis["retry_requested_qty"] = quantity
                sizing_basis["retry_allowed_qty"] = allowed_qty
                origin_cst = normalize_decision_time_cst(origin_decision_time)
                if origin_cst is not None and not sizing_basis.get("open_window_decision_time_cst"):
                    sizing_basis["open_window_decision_time_cst"] = origin_cst.isoformat()

                child = self._service.orders.place_buy_order(
                    session=session,
                    symbol=symbol,
                    quantity=retry_qty,
                    price=float(price),
                    trade_date=trade_date,
                    trigger_code=trigger_code,
                    prev_close=prev_close,
                    retry_attempt=attempt,
                    parent_trade=trade,
                    sizing_basis=sizing_basis,
                    commit=False,
                )
                if child is None:
                    return None
                if getattr(child, "_idempotent_replay", False):
                    return None
                slot_gate.queue_order_notice(child)
                try:
                    self._service.attribution.upsert_trade_attribution(
                        child.id, commit=False
                    )
                except Exception:  # noqa: BLE001 — 归因不得阻断重试落库
                    logger.debug(
                        "retry attribution upsert failed: trade_id=%s",
                        getattr(child, "id", None),
                        exc_info=True,
                    )
                child_status = str(getattr(child, "order_status", "") or "").strip().lower()
                if child_status not in {"rejected", "price_rejected"}:
                    if should_reserve_batch_slot(child_status):
                        slot_gate.reserve(symbol)
                        from app.services.paper_trading_entry_dispatch import (
                            _project_filled_buy_into_local_position,
                        )

                        _project_filled_buy_into_local_position(
                            self._service, trade.session_id, child
                        )
                    consumed = active_sizing.consume_order(
                        symbol,
                        retry_qty,
                        float(price),
                        release_trade_id=trade.id,
                        open_window_applied=open_window_applied,
                        trade_id=getattr(child, "id", None),
                    )
                    if open_window_applied and hasattr(
                        slot_gate, "persist_open_window_cash_base_if_needed"
                    ):
                        slot_gate.persist_open_window_cash_base_if_needed(
                            session, trade_date, trade=child
                        )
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
                    if isinstance(getattr(child, "extra", None), dict):
                        child.extra = {
                            **child.extra,
                            "sizing_basis": dict(sizing_basis),
                        }
                return child
        if trade.direction == "sell":
            if not broker_query_ok:
                logger.error(
                    "retry sell skipped: broker position query failed | trade_id=%s symbol=%s",
                    trade.id,
                    symbol,
                )
                return None
            broker_position = (bridge_positions_by_symbol or {}).get(symbol)
            if broker_position is None:
                return None
            quantity = min(
                quantity,
                max(0, int(broker_position.get("sellable_quantity"))),
            )
            if quantity <= 0:
                return None
            price = (
                float(trade.submitted_price)
                if trade.submitted_price and trade.submitted_price > 0
                else None
            )
            child_trade = self._service.orders.place_sell_order(
                session=session,
                symbol=symbol,
                quantity=quantity,
                trade_date=trade_date,
                trigger_code=trigger_code,
                prev_close=prev_close,
                price=price,
                retry_attempt=attempt,
                parent_trade=trade,
            )
            if child_trade is not None and _counts_as_effective_order(child_trade):
                broker_position["sellable_quantity"] = max(
                    0,
                    int(broker_position.get("sellable_quantity"))
                    - int(child_trade.quantity or 0),
                )
            return child_trade
        return None

    @staticmethod
    def _mark_parent_terminated_by_retry(
        trade: PaperTrade,
        child_trade: PaperTrade,
        now: datetime,
        trigger_reason: str,
    ) -> None:
        """父 trade 标记为"被 child 接管"，从 effective order / blocking sell 中排除。"""
        extra = trade.extra.copy() if isinstance(trade.extra, dict) else {}
        extra[RETRY_TERMINATED_BY_CHILD_KEY] = int(child_trade.id)
        extra[RETRY_TERMINATED_AT_KEY] = now.isoformat()
        extra[RETRY_TRIGGER_REASON_KEY] = trigger_reason
        trade.extra = extra
        logger.info(
            "retry order placed: parent_trade=%s child_trade=%s symbol=%s direction=%s "
            "attempt=%s reason=%s child_status=%s",
            trade.id,
            child_trade.id,
            trade.symbol,
            trade.direction,
            _resolve_retry_attempt_count(child_trade),
            trigger_reason,
            child_trade.order_status,
        )

    @staticmethod
    def _mark_retry_final_failed(trade: PaperTrade, now: datetime) -> bool:
        """达到 RETRY_MAX_ATTEMPTS 上限的 trade 标记 final_failed，避免下轮再扫到。

        返回 True 表示本次确实写入了标记（trade.extra 已变更，需要 commit）；
        False 表示已经标记过，无需 commit。
        """
        extra = trade.extra.copy() if isinstance(trade.extra, dict) else {}
        if extra.get(RETRY_FINAL_FAILED_KEY):
            return False
        extra[RETRY_FINAL_FAILED_KEY] = True
        extra[RETRY_FINAL_FAILED_AT_KEY] = now.isoformat()
        trade.extra = extra
        logger.warning(
            "retry exhausted: trade_id=%s symbol=%s direction=%s attempt=%s",
            trade.id,
            trade.symbol,
            trade.direction,
            _resolve_retry_attempt_count(trade),
        )
        return True
