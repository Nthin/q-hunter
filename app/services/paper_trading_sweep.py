"""账户级浮盈落袋（Profit Sweep）Phase 1 服务。

覆盖：
- 日终结算（高水位 / 锁定 / 保留额转正 / 背书告警两分支）
- 订单静默严格检查（含变现未终态；bridge fail-closed）
- 启用 / 停用 / 配置变更 / epoch 重置
- 提现申请—确认—取消—过期
- 入金调整
- sizing 用 capital_hold 读取（先现金后占用的读取顺序由调用方保证）

Phase 2 主动变现执行器见 ``paper_trading_realization.py``（默认关闭）。
本模块字段 ``realized_cash_reserved`` / ``realization_inflight`` /
``pending_realization`` 参与结算与 capital_hold。
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import (
    AccountSweepEvent,
    AccountSweepLedger,
    AccountWithdrawalRequest,
    PaperDailySnapshot,
    PaperTrade,
    PaperTradingSession,
    utc_now,
)
from app.services.bridge_adapter import BridgeAdapter, _TERMINAL_STATUSES
from app.services.paper_trading_accounting import (
    extract_trusted_account_capital,
    normalize_bridge_account_snapshot,
)
from app.services.paper_trading_helpers import (
    ORDER_STATUS_SUBMISSION_UNKNOWN,
    _OPEN_BUY_ORDER_STATUSES,
)
from app.services.paper_trading_order_gate import get_order_execution_gate

logger = logging.getLogger(__name__)

_CST = ZoneInfo("Asia/Shanghai")
_MONEY = Decimal("0.01")
_ZERO = Decimal("0")
_SNAPSHOT_BACKFILL_RETRY_DATE_LIMIT = 20

LEDGER_STATUS_DISABLED = "disabled"
LEDGER_STATUS_ENABLED = "enabled"
LEDGER_STATUS_ALARM = "alarm_readonly"

WITHDRAWAL_STATUS_REQUESTED = "requested"
WITHDRAWAL_STATUS_CONFIRMED = "confirmed"
WITHDRAWAL_STATUS_CANCELLED = "cancelled"
WITHDRAWAL_STATUS_EXPIRED = "expired"

# 本地未终态订单（与 open buy/sell 集合对齐，含 submission_unknown）
_LOCAL_OPEN_ORDER_STATUSES = frozenset(_OPEN_BUY_ORDER_STATUSES) | {
    "accepted",
    "bridge_error",
}

# bridge 终态：不在该集合即视为 open（fail-closed，未知枚举不判静默）
_BRIDGE_TERMINAL_STATUSES = _TERMINAL_STATUSES


class SweepError(Exception):
    """业务可预期错误（映射 HTTP 状态）。"""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


@dataclass(frozen=True)
class OrderSilenceResult:
    silent: bool
    reason: str | None = None
    local_open_count: int = 0
    bridge_open_count: int = 0
    query_error: str | None = None


def _d(value: Any) -> Decimal:
    """安全转 Decimal，金额统一量化到分。"""
    if value is None:
        return _ZERO
    if isinstance(value, Decimal):
        return value.quantize(_MONEY, rounding=ROUND_DOWN)
    try:
        return Decimal(str(value)).quantize(_MONEY, rounding=ROUND_DOWN)
    except (InvalidOperation, ValueError, TypeError):
        return _ZERO


def _money_to_float(value: Decimal) -> float:
    return float(value.quantize(_MONEY, rounding=ROUND_DOWN))


def _floor_to_step(amount: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        return _ZERO
    units = (amount / step).to_integral_value(rounding=ROUND_DOWN)
    return (units * step).quantize(_MONEY, rounding=ROUND_DOWN)


# 2026-10-23 起触发线与锁定比例停用。列仍保留，只允许这两个哨兵，结算不读取。
RETIRED_SWEEP_RATIO = Decimal("1")
RETIRED_SWEEP_TRIGGER = _ZERO


def target_swept_amount(eligible_profit: Decimal, sweep_step: Decimal) -> Decimal:
    """超过本金的高水位盈利按步进全额锁定。

    不看触发线，也不乘锁定比例。不足一个步进为 0。
    """
    if eligible_profit <= 0 or sweep_step <= 0:
        return _ZERO
    return _floor_to_step(eligible_profit, sweep_step)


def _ledger_snapshot(ledger: AccountSweepLedger) -> dict[str, Any]:
    reinvested = _d(getattr(ledger, "reinvested_withdrawn_total", _ZERO))
    net_withdrawn = net_withdrawn_total(ledger)
    return {
        "account_id": ledger.account_id,
        "status": ledger.status,
        "principal": str(ledger.principal),
        "profit_high_water": str(ledger.profit_high_water),
        "target_swept_high_water": str(ledger.target_swept_high_water),
        "swept_total": str(ledger.swept_total),
        "withdrawn_total": str(ledger.withdrawn_total),
        "reinvested_withdrawn_total": str(reinvested),
        "net_withdrawn_total": str(net_withdrawn),
        "pending_withdrawal": str(ledger.pending_withdrawal),
        "pending_realization": str(ledger.pending_realization),
        "realization_inflight": str(ledger.realization_inflight),
        "realized_cash_reserved": str(ledger.realized_cash_reserved),
        "sweep_ratio": str(ledger.sweep_ratio),
        "sweep_trigger": str(ledger.sweep_trigger),
        "sweep_step": str(ledger.sweep_step),
        "last_settled_trade_date": (
            ledger.last_settled_trade_date.isoformat()
            if ledger.last_settled_trade_date
            else None
        ),
        "created_at": ledger.created_at.isoformat() if ledger.created_at else None,
        "updated_at": ledger.updated_at.isoformat() if ledger.updated_at else None,
    }


def reinvested_withdrawn_total_of(ledger: AccountSweepLedger) -> Decimal:
    return _d(getattr(ledger, "reinvested_withdrawn_total", _ZERO))


def net_withdrawn_total(ledger: AccountSweepLedger) -> Decimal:
    """净留在场外的历史已提现额 = 毛累计提现 - 累计已返投。"""
    return max(
        _ZERO, _d(ledger.withdrawn_total) - reinvested_withdrawn_total_of(ledger)
    ).quantize(_MONEY)


def locked_in_account(ledger: AccountSweepLedger) -> Decimal:
    return _d(ledger.swept_total) - _d(ledger.withdrawn_total)


def capital_hold_of(ledger: AccountSweepLedger) -> Decimal:
    """sizing 扣减口径：locked + reserved + inflight。"""
    return (
        locked_in_account(ledger)
        + _d(ledger.realized_cash_reserved)
        + _d(ledger.realization_inflight)
    )


def backing_required_of(ledger: AccountSweepLedger) -> Decimal:
    """背书校验口径：不含 inflight。"""
    return locked_in_account(ledger) + _d(ledger.realized_cash_reserved)


def resolve_account_id(account_id: str | None = None) -> str:
    raw = (account_id or settings.gmtrade_bridge_account_id or "default").strip()
    return raw or "default"


class ProfitSweepService:
    """账户级利润锁定 / 提现服务。"""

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
    # 读取 / 序列化
    # ------------------------------------------------------------------

    def get_ledger(self, account_id: str | None = None) -> AccountSweepLedger | None:
        aid = resolve_account_id(account_id)
        return (
            self.db.query(AccountSweepLedger)
            .filter(AccountSweepLedger.account_id == aid)
            .first()
        )

    def read_capital_hold(self, account_id: str | None = None) -> float:
        """返回 float 口径 capital_hold；无台账或字段为 0 时返回 0.0。

        调用方必须先读 bridge 现金，再调用本方法（硬约束 1）。
        """
        ledger = self.get_ledger(account_id)
        if ledger is None:
            return 0.0
        return _money_to_float(capital_hold_of(ledger))

    def _latest_daily_snapshot_ts(self, trade_date: str) -> str | None:
        """返回指定交易日最新 PaperDailySnapshot 的 created_at（ISO）。

        进程重启后 daily_worker 完成时间不在本进程内存中，gate 依赖此持久化
        证据判断当日盘后 worker 是否已完成；无当日 snapshot 返回 None。
        """
        ts = (
            self.db.query(PaperDailySnapshot.created_at)
            .filter(PaperDailySnapshot.trade_date == trade_date)
            .order_by(PaperDailySnapshot.created_at.desc())
            .limit(1)
            .scalar()
        )
        return ts.isoformat() if ts is not None else None

    def evaluate_withdrawal_request_gate(
        self,
        *,
        account_id: str | None = None,
        ledger: AccountSweepLedger | None = None,
        now_cst: datetime | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """返回与提现申请共用的后台权威护栏裁决。"""
        aid = resolve_account_id(account_id)
        observed = now_cst or datetime.now(_CST)
        today = observed.date()
        current_ledger = ledger if ledger is not None else self.get_ledger(aid)

        def check(
            key: str,
            status: str,
            label: str,
            detail: str,
            *,
            reason_code: str,
            http_status: int = 409,
            error: str | None = None,
            source_at: str | None = None,
        ) -> dict[str, Any]:
            return {
                "key": key,
                "status": status,
                "ok": status == "ok",
                "label": label,
                "detail": detail,
                "reason_code": reason_code,
                "error": error,
                "http_status": http_status,
                "source_at": source_at,
            }

        checks: list[dict[str, Any]] = []
        after_1530 = observed.hour * 60 + observed.minute >= 15 * 60 + 30
        checks.append(
            check(
                "time_window",
                "ok" if after_1530 else "blocked",
                "服务器时间窗 ≥15:30（GMT+8）",
                observed.isoformat(timespec="seconds")
                if after_1530
                else f"服务器当前时间 {observed.isoformat(timespec='seconds')}，尚未进入申请窗口",
                reason_code="withdraw_window_open"
                if after_1530
                else "withdraw_window_not_open",
                source_at=observed.isoformat(timespec="seconds"),
            )
        )

        scheduler_source = None
        try:
            from app.services.paper_trading_scheduler import (
                get_paper_trading_scheduler,
            )

            scheduler = get_paper_trading_scheduler()
            if scheduler is None:
                checks.append(
                    check(
                        "daily_worker",
                        "unknown",
                        "daily worker 已结束",
                        "调度器不可用，无法取得本进程正向证据",
                        reason_code="scheduler_unavailable",
                        http_status=503,
                        error="调度器不可用，无法确认 daily worker 已结束",
                    )
                )
            else:
                runtime = scheduler.get_runtime_status()
                running = bool(runtime.get("daily_worker_running"))
                stuck = bool(runtime.get("daily_worker_stuck"))
                started_at = runtime.get("last_daily_worker_started_at")
                completed_at = runtime.get("last_daily_worker_completed_at")
                scheduler_source = completed_at or started_at or runtime.get("now")

                def same_cst_day(value: Any) -> bool:
                    if not value:
                        return False
                    try:
                        parsed = datetime.fromisoformat(
                            str(value).replace("Z", "+00:00")
                        )
                        if parsed.tzinfo is None:
                            parsed = parsed.replace(tzinfo=timezone.utc)
                        return parsed.astimezone(_CST).date() == today
                    except (TypeError, ValueError):
                        return False

                completed_today = same_cst_day(completed_at)
                db_snapshot_ts = self._latest_daily_snapshot_ts(today.isoformat())
                if running or stuck:
                    checks.append(
                        check(
                            "daily_worker",
                            "blocked",
                            "daily worker 已结束",
                            f"running={running} stuck={stuck}",
                            reason_code="daily_worker_not_finished",
                            source_at=scheduler_source,
                        )
                    )
                elif completed_today or db_snapshot_ts is not None:
                    evidence = (
                        f"completed_at={completed_at}"
                        if completed_today
                        else f"snapshot_trade_date={today.isoformat()}"
                    )
                    checks.append(
                        check(
                            "daily_worker",
                            "ok",
                            "daily worker 已结束",
                            evidence,
                            reason_code="daily_worker_completed_today"
                            if completed_today
                            else "daily_snapshot_exists_today",
                            source_at=scheduler_source,
                        )
                    )
                else:
                    checks.append(
                        check(
                            "daily_worker",
                            "unknown",
                            "daily worker 已结束",
                            "当前进程没有今日 daily worker 完成证据，且无当日 snapshot",
                            reason_code="daily_worker_completion_unknown",
                            http_status=503,
                            error=runtime.get("last_daily_worker_error"),
                            source_at=scheduler_source,
                        )
                    )
        except Exception as exc:
            checks.append(
                check(
                    "daily_worker",
                    "unknown",
                    "daily worker 已结束",
                    "读取 daily worker 状态失败",
                    reason_code="daily_worker_status_failed",
                    http_status=503,
                    error=str(exc),
                    source_at=scheduler_source,
                )
            )

        ledger_exists = current_ledger is not None
        ledger_enabled = bool(
            current_ledger and current_ledger.status == LEDGER_STATUS_ENABLED
        )
        ledger_source = (
            current_ledger.updated_at.isoformat()
            if current_ledger is not None and current_ledger.updated_at
            else None
        )
        checks.append(
            check(
                "ledger_enabled",
                "ok" if ledger_enabled else "blocked",
                "台账已启用",
                f"status={current_ledger.status}"
                if current_ledger is not None
                else "台账不存在",
                reason_code="ledger_enabled"
                if ledger_enabled
                else "ledger_not_enabled"
                if ledger_exists
                else "ledger_not_found",
                http_status=409 if ledger_exists else 404,
                source_at=ledger_source,
            )
        )

        settled_today = bool(
            current_ledger and current_ledger.last_settled_trade_date == today
        )
        checks.append(
            check(
                "settled_today",
                "ok" if settled_today else "blocked",
                "今日已 settle",
                f"last_settled_trade_date={current_ledger.last_settled_trade_date}"
                if current_ledger is not None
                else "台账不存在，无法确认结算",
                reason_code="settled_today"
                if settled_today
                else "settlement_not_completed_today",
                source_at=ledger_source,
            )
        )

        silence = self.check_order_silence(aid)
        silence_unknown = silence.reason in {
            "bridge_query_failed",
            "realization_query_failed",
        }
        silence_status = (
            "ok" if silence.silent else "unknown" if silence_unknown else "blocked"
        )
        checks.append(
            check(
                "order_silence",
                silence_status,
                "账户订单静默",
                "本地、bridge 与变现订单均无未终态记录"
                if silence.silent
                else (
                    f"reason={silence.reason} local={silence.local_open_count} "
                    f"bridge={silence.bridge_open_count}"
                ),
                reason_code=silence.reason or "order_silence_confirmed",
                http_status=503 if silence_unknown else 409,
                error=silence.query_error,
                source_at=observed.isoformat(timespec="seconds"),
            )
        )

        active_request = (
            self.db.query(AccountWithdrawalRequest)
            .filter(
                AccountWithdrawalRequest.account_id == aid,
                AccountWithdrawalRequest.status == WITHDRAWAL_STATUS_REQUESTED,
            )
            .order_by(AccountWithdrawalRequest.created_at.desc())
            .first()
        )
        checks.append(
            check(
                "no_active_withdrawal",
                "ok" if active_request is None else "blocked",
                "无活跃提现申请",
                "pending_withdrawal_request=0"
                if active_request is None
                else f"request_id={active_request.request_id}",
                reason_code="no_active_withdrawal"
                if active_request is None
                else "active_withdrawal_exists",
                source_at=(
                    active_request.updated_at.isoformat()
                    if active_request is not None and active_request.updated_at
                    else ledger_source
                ),
            )
        )

        pending_realization = _d(
            current_ledger.pending_realization if current_ledger else 0
        )
        realization_inflight = _d(
            current_ledger.realization_inflight if current_ledger else 0
        )
        no_realization = pending_realization <= 0 and realization_inflight <= 0
        checks.append(
            check(
                "no_realization_inflight",
                "ok" if no_realization else "blocked",
                "无变现缺口与在途占用",
                f"pending={pending_realization} inflight={realization_inflight}",
                reason_code="no_realization_inflight"
                if no_realization
                else "realization_inflight_exists",
                source_at=ledger_source,
            )
        )

        locked = locked_in_account(current_ledger) if current_ledger else _ZERO
        pending_withdrawal = _d(
            current_ledger.pending_withdrawal if current_ledger else 0
        )
        withdrawable = max(_ZERO, locked - pending_withdrawal)
        checks.append(
            check(
                "withdrawable_amount",
                "ok" if withdrawable > 0 else "blocked",
                "可提现锁定利润 > 0",
                f"withdrawable={withdrawable}",
                reason_code="withdrawable_amount_available"
                if withdrawable > 0
                else "withdrawable_amount_empty",
                source_at=ledger_source,
            )
        )

        normalized_snapshot = None
        snapshot_error = None
        try:
            raw_snapshot = self.bridge.get_account_snapshot()
            if raw_snapshot is not None:
                normalized_snapshot = normalize_bridge_account_snapshot(raw_snapshot)
        except Exception as exc:
            snapshot_error = str(exc)
        snapshot_ok = normalized_snapshot is not None
        checks.append(
            check(
                "bridge_account_snapshot",
                "ok" if snapshot_ok else "unknown",
                "交易账户快照可读",
                "bridge 账户资产与持仓快照可用"
                if snapshot_ok
                else "bridge 未返回账户快照",
                reason_code="bridge_account_snapshot_ok"
                if snapshot_ok
                else "bridge_account_snapshot_unavailable",
                http_status=503,
                error=snapshot_error,
                source_at=observed.isoformat(timespec="seconds")
                if snapshot_ok
                else None,
            )
        )

        public_snapshot = None
        if normalized_snapshot is not None:
            public_snapshot = {
                "total_assets": normalized_snapshot.get("total_assets"),
                "available_cash": normalized_snapshot.get("available_cash"),
                "market_value": normalized_snapshot.get("holding_market_value"),
                "floating_pnl": normalized_snapshot.get("floating_pnl"),
                "frozen_cash": normalized_snapshot.get("frozen_cash"),
                "position_count": normalized_snapshot.get("position_count"),
            }
        return (
            {
                "status": "ok"
                if all(item["status"] == "ok" for item in checks)
                else "blocked",
                "observed_at": observed.isoformat(timespec="seconds"),
                "source_at": observed.isoformat(timespec="seconds"),
                "age_seconds": 0.0,
                "reason_code": next(
                    (item["reason_code"] for item in checks if item["status"] != "ok"),
                    "withdraw_request_allowed",
                ),
                "error": next(
                    (item["error"] for item in checks if item.get("error")), None
                ),
                "can_request": all(item["status"] == "ok" for item in checks),
                "withdrawable_amount": str(withdrawable),
                "checks": checks,
                "account": public_snapshot,
                "order_silence": {
                    "silent": silence.silent,
                    "reason": silence.reason,
                    "local_open_count": silence.local_open_count,
                    "bridge_open_count": silence.bridge_open_count,
                    "query_error": silence.query_error,
                },
            },
            normalized_snapshot,
        )

    def ledger_to_dict(self, ledger: AccountSweepLedger) -> dict[str, Any]:
        locked = locked_in_account(ledger)
        hold = capital_hold_of(ledger)
        return {
            **_ledger_snapshot(ledger),
            "locked_in_account": str(locked),
            "capital_hold": str(hold),
            "backing_required": str(backing_required_of(ledger)),
            "metrics_aggregation": "account_level_not_summable",
        }

    # ------------------------------------------------------------------
    # 事件
    # ------------------------------------------------------------------

    def _append_event(
        self,
        *,
        account_id: str,
        event_type: str,
        payload: dict[str, Any],
        trade_date: str | None = None,
        idempotency_key: str | None = None,
    ) -> AccountSweepEvent:
        event = AccountSweepEvent(
            event_uid=str(uuid.uuid4()),
            account_id=account_id,
            event_type=event_type,
            idempotency_key=idempotency_key,
            trade_date=trade_date,
            payload=payload,
        )
        self.db.add(event)
        return event

    # ------------------------------------------------------------------
    # 订单静默
    # ------------------------------------------------------------------

    def check_order_silence(self, account_id: str | None = None) -> OrderSilenceResult:
        """账户订单静默严格检查：本地 open + bridge strict 查询。

        查询失败 → 不判静默。
        """
        aid = resolve_account_id(account_id)

        # 本地：所有会话未终态订单
        local_open = (
            self.db.query(PaperTrade)
            .join(
                PaperTradingSession,
                PaperTrade.session_id == PaperTradingSession.id,
            )
            .filter(PaperTrade.order_status.in_(sorted(_LOCAL_OPEN_ORDER_STATUSES)))
            .count()
        )
        if local_open > 0:
            return OrderSilenceResult(
                silent=False,
                reason="local_open_orders",
                local_open_count=local_open,
            )

        # 变现未终态订单同样破坏静默
        try:
            from app.services.paper_trading_realization import RealizationExecutor

            open_realize = RealizationExecutor(
                self.db, bridge=self.bridge
            ).count_non_terminal(aid)
            if open_realize > 0:
                return OrderSilenceResult(
                    silent=False,
                    reason="realization_open_orders",
                    local_open_count=open_realize,
                )
        except Exception as exc:
            return OrderSilenceResult(
                silent=False,
                reason="realization_query_failed",
                query_error=str(exc),
            )

        query = self.bridge.query_orders_strict()
        if not query.success:
            return OrderSilenceResult(
                silent=False,
                reason="bridge_query_failed",
                query_error=query.error,
            )

        bridge_open = [
            item
            for item in query.items
            if str(item.get("order_status") or "").strip()
            not in _BRIDGE_TERMINAL_STATUSES
        ]
        if bridge_open:
            return OrderSilenceResult(
                silent=False,
                reason="bridge_open_orders",
                bridge_open_count=len(bridge_open),
            )
        return OrderSilenceResult(silent=True, local_open_count=0, bridge_open_count=0)

    def _require_order_silence(self, account_id: str) -> None:
        silence = self.check_order_silence(account_id)
        if silence.silent:
            return
        if silence.reason == "bridge_query_failed":
            raise SweepError(
                f"订单查询失败，无法确认静默: {silence.query_error}",
                status_code=503,
            )
        raise SweepError(
            f"账户订单未静默: {silence.reason} "
            f"(local={silence.local_open_count}, bridge={silence.bridge_open_count})",
            status_code=409,
        )

    # ------------------------------------------------------------------
    # 启用 / 停用
    # ------------------------------------------------------------------

    def enable(
        self,
        *,
        principal: Decimal | float | str | None = None,
        account_id: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """启用台账；首次创建时冻结全局默认配置到行。"""
        aid = resolve_account_id(account_id)
        ledger = self._lock_ledger(aid)
        if ledger is not None and ledger.status == LEDGER_STATUS_ENABLED:
            return self.ledger_to_dict(ledger)

        snap = self._require_bridge_snapshot()
        total_assets = _d(snap["total_assets"])
        if principal is None:
            principal_d = total_assets if total_assets > 0 else _ZERO
        else:
            principal_d = _d(principal)
        if principal_d < 0:
            raise SweepError("principal 不能为负", status_code=400)

        ratio = RETIRED_SWEEP_RATIO
        trigger = RETIRED_SWEEP_TRIGGER
        step = _d(settings.paper_trading_sweep_step)
        if step <= 0:
            raise SweepError("paper_trading_sweep_step 须 > 0", status_code=500)

        if ledger is None:
            ledger = AccountSweepLedger(
                account_id=aid,
                status=LEDGER_STATUS_ENABLED,
                principal=principal_d,
                profit_high_water=max(principal_d, total_assets),
                target_swept_high_water=_ZERO,
                swept_total=_ZERO,
                withdrawn_total=_ZERO,
                reinvested_withdrawn_total=_ZERO,
                pending_withdrawal=_ZERO,
                pending_realization=_ZERO,
                realization_inflight=_ZERO,
                realized_cash_reserved=_ZERO,
                sweep_ratio=ratio,
                sweep_trigger=trigger,
                sweep_step=step,
            )
            self.db.add(ledger)
        else:
            if capital_hold_of(ledger) > 0 or _d(ledger.pending_withdrawal) > 0:
                # 允许从 alarm_readonly / disabled 恢复启用，但若仍有在途占用需人工处理
                if ledger.status == LEDGER_STATUS_ALARM:
                    pass
                else:
                    raise SweepError(
                        "台账存在在途占用，不能直接启用；请先完成提现/变现或 epoch_reset",
                        status_code=409,
                    )
            ledger.status = LEDGER_STATUS_ENABLED
            # 已有行不覆写冻结配置与累计字段；仅恢复状态
            if _d(ledger.principal) <= 0 and principal_d > 0:
                ledger.principal = principal_d
                ledger.profit_high_water = max(
                    _d(ledger.profit_high_water), principal_d
                )
                ledger.sweep_trigger = (principal_d * trigger_pct).quantize(
                    _MONEY, rounding=ROUND_DOWN
                )

        ledger.updated_at = utc_now()
        self._append_event(
            account_id=aid,
            event_type="config_change",
            payload={
                "action": "enable",
                "note": note,
                "ledger": _ledger_snapshot(ledger),
                "bridge_total_assets": str(total_assets),
            },
        )
        self.db.commit()
        self.db.refresh(ledger)
        return self.ledger_to_dict(ledger)

    def disable(
        self,
        *,
        account_id: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """停用：仅停止新增结算；已有 capital_hold 仍参与 sizing。"""
        aid = resolve_account_id(account_id)
        ledger = self._lock_ledger(aid)
        if ledger is None:
            raise SweepError("台账不存在", status_code=404)
        if ledger.status == LEDGER_STATUS_DISABLED:
            return self.ledger_to_dict(ledger)
        before = _ledger_snapshot(ledger)
        ledger.status = LEDGER_STATUS_DISABLED
        ledger.updated_at = utc_now()
        self._append_event(
            account_id=aid,
            event_type="config_change",
            payload={"action": "disable", "note": note, "before": before},
        )
        self.db.commit()
        self.db.refresh(ledger)
        return self.ledger_to_dict(ledger)

    # ------------------------------------------------------------------
    # 配置变更（§9.2 时窗）
    # ------------------------------------------------------------------

    def update_config(
        self,
        *,
        sweep_ratio: float | Decimal | None = None,
        sweep_trigger: float | Decimal | None = None,
        sweep_step: float | Decimal | None = None,
        account_id: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """仅在当日已结算且订单静默时允许直接写入新配置。"""
        aid = resolve_account_id(account_id)
        ledger = self._lock_ledger(aid)
        if ledger is None:
            raise SweepError("台账不存在", status_code=404)

        today = datetime.now(_CST).date()
        if ledger.last_settled_trade_date != today:
            raise SweepError(
                "配置变更仅允许在当日结算完成后执行",
                status_code=409,
            )
        self._require_order_silence(aid)

        before = {
            "sweep_ratio": str(ledger.sweep_ratio),
            "sweep_trigger": str(ledger.sweep_trigger),
            "sweep_step": str(ledger.sweep_step),
        }
        if sweep_ratio is not None:
            ratio = _d(sweep_ratio)
            if ratio != RETIRED_SWEEP_RATIO:
                raise SweepError(
                    "sweep_ratio 已停用，结算不再读取，只能保持 1",
                    status_code=400,
                )
            ledger.sweep_ratio = ratio
        if sweep_trigger is not None:
            trigger = _d(sweep_trigger)
            if trigger != RETIRED_SWEEP_TRIGGER:
                raise SweepError(
                    "sweep_trigger 已停用，结算不再读取，只能保持 0",
                    status_code=400,
                )
            ledger.sweep_trigger = trigger
        if sweep_step is not None:
            step = _d(sweep_step)
            if step <= 0:
                raise SweepError("sweep_step 须 > 0", status_code=400)
            ledger.sweep_step = step

        after = {
            "sweep_ratio": str(ledger.sweep_ratio),
            "sweep_trigger": str(ledger.sweep_trigger),
            "sweep_step": str(ledger.sweep_step),
        }
        ledger.updated_at = utc_now()
        self._append_event(
            account_id=aid,
            event_type="config_change",
            payload={
                "action": "update_config",
                "note": note,
                "before": before,
                "after": after,
            },
            trade_date=today.isoformat(),
        )
        self.db.commit()
        self.db.refresh(ledger)
        return self.ledger_to_dict(ledger)

    # ------------------------------------------------------------------
    # epoch 重置（§3.2）
    # ------------------------------------------------------------------

    def epoch_reset(
        self,
        *,
        note: str,
        principal: Decimal | float | str | None = None,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        if not note or not str(note).strip():
            raise SweepError("epoch_reset 必须携带操作备注 note", status_code=400)
        aid = resolve_account_id(account_id)
        ledger = self._lock_ledger(aid)
        if ledger is None:
            raise SweepError("台账不存在", status_code=404)

        # 九项前置
        if ledger.status != LEDGER_STATUS_DISABLED:
            raise SweepError("epoch_reset 要求 status=disabled", status_code=409)
        if locked_in_account(ledger) != _ZERO:
            raise SweepError("epoch_reset 要求 locked_in_account=0", status_code=409)
        if _d(ledger.pending_withdrawal) != _ZERO:
            raise SweepError("epoch_reset 要求 pending_withdrawal=0", status_code=409)
        if _d(ledger.pending_realization) != _ZERO:
            raise SweepError("epoch_reset 要求 pending_realization=0", status_code=409)
        if _d(ledger.realization_inflight) != _ZERO:
            raise SweepError("epoch_reset 要求 realization_inflight=0", status_code=409)
        if _d(ledger.realized_cash_reserved) != _ZERO:
            raise SweepError(
                "epoch_reset 要求 realized_cash_reserved=0", status_code=409
            )

        active_wd = (
            self.db.query(AccountWithdrawalRequest)
            .filter(
                AccountWithdrawalRequest.account_id == aid,
                AccountWithdrawalRequest.status == WITHDRAWAL_STATUS_REQUESTED,
            )
            .count()
        )
        if active_wd > 0:
            raise SweepError("epoch_reset 要求无 requested 提现申请", status_code=409)

        # 无非终态变现订单
        from app.services.paper_trading_realization import RealizationExecutor

        open_realize = RealizationExecutor(
            self.db, bridge=self.bridge
        ).count_non_terminal(aid)
        if open_realize > 0:
            raise SweepError(
                f"epoch_reset 要求无非终态变现订单 (count={open_realize})",
                status_code=409,
            )

        self._require_order_silence(aid)

        before = _ledger_snapshot(ledger)
        snap = self._require_bridge_snapshot()
        total_assets = _d(snap["total_assets"])
        if principal is None:
            principal_d = total_assets if total_assets > 0 else _d(ledger.principal)
        else:
            principal_d = _d(principal)
        if principal_d < 0:
            raise SweepError("principal 不能为负", status_code=400)

        ratio = RETIRED_SWEEP_RATIO
        trigger = RETIRED_SWEEP_TRIGGER
        step = _d(settings.paper_trading_sweep_step)

        ledger.principal = principal_d
        ledger.profit_high_water = max(principal_d, total_assets)
        ledger.target_swept_high_water = _ZERO
        ledger.swept_total = _ZERO
        ledger.withdrawn_total = _ZERO
        ledger.reinvested_withdrawn_total = _ZERO
        ledger.pending_withdrawal = _ZERO
        ledger.pending_realization = _ZERO
        ledger.realization_inflight = _ZERO
        ledger.realized_cash_reserved = _ZERO
        ledger.sweep_ratio = ratio
        ledger.sweep_trigger = trigger
        ledger.sweep_step = step
        ledger.last_settled_trade_date = None
        ledger.status = LEDGER_STATUS_DISABLED
        ledger.updated_at = utc_now()

        after = _ledger_snapshot(ledger)
        self._append_event(
            account_id=aid,
            event_type="epoch_reset",
            payload={
                "before": before,
                "after": after,
                "note": str(note).strip(),
            },
        )
        self.db.commit()
        self.db.refresh(ledger)
        return self.ledger_to_dict(ledger)

    # ------------------------------------------------------------------
    # 入金调整
    # ------------------------------------------------------------------

    def deposit_adjust(
        self,
        *,
        amount: Decimal | float | str,
        account_id: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """同额同步 principal 与 profit_high_water。"""
        aid = resolve_account_id(account_id)
        delta = _d(amount)
        if delta == _ZERO:
            raise SweepError("amount 不能为 0", status_code=400)
        ledger = self._lock_ledger(aid)
        if ledger is None:
            raise SweepError("台账不存在", status_code=404)

        before = {
            "principal": str(ledger.principal),
            "profit_high_water": str(ledger.profit_high_water),
        }
        new_principal = _d(ledger.principal) + delta
        if new_principal < 0:
            raise SweepError("调整后 principal 不能为负", status_code=400)
        ledger.principal = new_principal
        ledger.profit_high_water = _d(ledger.profit_high_water) + delta
        if ledger.profit_high_water < 0:
            raise SweepError("调整后 profit_high_water 不能为负", status_code=400)
        # 启用时冻结的 ratio/trigger/step 保持不变；仅同步 principal 与 high_water
        ledger.updated_at = utc_now()
        self._append_event(
            account_id=aid,
            event_type="deposit_adjust",
            payload={
                "amount": str(delta),
                "note": note,
                "before": before,
                "after": {
                    "principal": str(ledger.principal),
                    "profit_high_water": str(ledger.profit_high_water),
                },
            },
        )
        self.db.commit()
        self.db.refresh(ledger)
        return self.ledger_to_dict(ledger)

    # ------------------------------------------------------------------
    # 结算
    # ------------------------------------------------------------------

    def settle(
        self,
        *,
        trade_date: str | None = None,
        account_id: str | None = None,
        force: bool = False,
        allow_non_today: bool = False,
    ) -> dict[str, Any]:
        """日终结算入口：先与下单段互斥，再进入 :meth:`_settle_impl`。

        互斥门只在真正下单的那几十秒被占用（见 ``paper_trading_order_gate``），
        不再等待整个 daily worker 线程；拿不到门时返回 skipped，由 scheduler
        后续 tick 重试。
        """
        aid = resolve_account_id(account_id)
        gate = get_order_execution_gate(aid)
        with gate.try_hold_for_settlement("sweep_settle") as acquired:
            if not acquired:
                return {
                    "skipped": True,
                    "reason": "order_execution_in_progress",
                    "account_id": aid,
                }
            return self._settle_impl(
                trade_date=trade_date,
                account_id=aid,
                force=force,
                allow_non_today=allow_non_today,
            )

    def _settle_impl(
        self,
        *,
        trade_date: str | None = None,
        account_id: str | None = None,
        force: bool = False,
        allow_non_today: bool = False,
    ) -> dict[str, Any]:
        """日终结算。force 仅放宽 ≥15:30；交易日/当日/静默护栏仍强制。

        backfill 必须 allow_non_today=False 且拒绝非当日。
        """
        aid = resolve_account_id(account_id)
        now_cst = datetime.now(_CST)
        today = now_cst.date()
        settle_date = date.fromisoformat(trade_date) if trade_date else today

        if not allow_non_today and settle_date != today:
            raise SweepError(
                f"非当日结算被拒绝: settle_date={settle_date} today={today}",
                status_code=409,
            )

        # 幂等短路必须位于交易日历外呼之前；scheduler 同日后续 tick 不再访问上游。
        preview = self.get_ledger(aid)
        if preview is None:
            return {
                "skipped": True,
                "reason": "ledger_missing",
                "account_id": aid,
            }
        # 每次进入结算入口先补一个历史缺失投影；重启/跨日后也可最终收敛。
        backfill_retry = self.retry_pending_snapshot_backfills(account_id=aid)
        if (
            preview.last_settled_trade_date is not None
            and preview.last_settled_trade_date >= settle_date
        ):
            return {
                "skipped": True,
                "reason": "already_settled",
                "account_id": aid,
                "last_settled_trade_date": preview.last_settled_trade_date.isoformat(),
                "snapshot_backfill_retry": backfill_retry,
                "ledger": self.ledger_to_dict(preview),
            }

        # 交易日校验：手工 settle 也不得把幂等日期推进到非交易日
        if not self._is_trade_date(settle_date.isoformat()):
            raise SweepError(
                f"结算日非交易日: {settle_date.isoformat()}",
                status_code=409,
            )

        # force 仅跳过 15:30 时窗；当日结算在 force=False 时仍要求 ≥15:30
        if (
            not force
            and settle_date == today
            and now_cst.hour * 60 + now_cst.minute < 15 * 60 + 30
        ):
            raise SweepError(
                "结算仅允许在 ≥15:30 执行（force=true 可放宽时窗）", status_code=409
            )

        ledger = self._lock_ledger(aid)
        if ledger is None:
            return {
                "skipped": True,
                "reason": "ledger_missing",
                "account_id": aid,
            }
        if ledger.status != LEDGER_STATUS_ENABLED:
            # disabled / alarm_readonly 停止新增结算；alarm 恢复后可重试
            if ledger.status == LEDGER_STATUS_ALARM:
                # 仍允许进入以重试背书恢复路径
                pass
            else:
                return {
                    "skipped": True,
                    "reason": f"status_{ledger.status}",
                    "account_id": aid,
                    "ledger": self.ledger_to_dict(ledger),
                }

        if (
            ledger.last_settled_trade_date is not None
            and ledger.last_settled_trade_date >= settle_date
        ):
            return {
                "skipped": True,
                "reason": "already_settled",
                "account_id": aid,
                "last_settled_trade_date": ledger.last_settled_trade_date.isoformat(),
                "ledger": self.ledger_to_dict(ledger),
            }

        silence = self.check_order_silence(aid)
        if not silence.silent:
            return {
                "skipped": True,
                "reason": silence.reason or "orders_not_silent",
                "query_error": silence.query_error,
                "account_id": aid,
            }

        snap = self._require_bridge_snapshot()
        available_cash = _d(snap["available_cash"])
        total_assets = _d(snap["total_assets"])
        epsilon = _d(settings.paper_trading_sweep_backing_epsilon)

        # —— 背书判定必须在一切字段修改之前 ——
        required = backing_required_of(ledger)
        if available_cash < required - epsilon:
            gap = required - available_cash
            if ledger.status != LEDGER_STATUS_ALARM:
                ledger.status = LEDGER_STATUS_ALARM
                ledger.updated_at = utc_now()
            self._append_event(
                account_id=aid,
                event_type="backing_alert",
                payload={
                    "available_cash": str(available_cash),
                    "required": str(required),
                    "gap": str(gap),
                    "epsilon": str(epsilon),
                    "total_assets": str(total_assets),
                },
                trade_date=settle_date.isoformat(),
            )
            # 告警分支直接 COMMIT，不推进幂等日期 / 高水位
            self.db.commit()
            self.db.refresh(ledger)
            return {
                "alarm": True,
                "reason": "backing_gap",
                "available_cash": str(available_cash),
                "required": str(required),
                "gap": str(gap),
                "ledger": self.ledger_to_dict(ledger),
            }

        # 正常结算分支（若从 alarm 恢复，先回到 enabled）
        if ledger.status == LEDGER_STATUS_ALARM:
            ledger.status = LEDGER_STATUS_ENABLED

        before = _ledger_snapshot(ledger)
        net_withdrawn = net_withdrawn_total(ledger)
        reinvested_total = reinvested_withdrawn_total_of(ledger)
        adj_equity = total_assets + net_withdrawn
        ledger.profit_high_water = max(_d(ledger.profit_high_water), adj_equity)

        eligible_profit = max(
            _ZERO, _d(ledger.profit_high_water) - _d(ledger.principal)
        )
        sweep_step = _d(ledger.sweep_step)
        # 触发线与锁定比例已停用，即使台账仍留着旧值也不参与计算。
        target_swept = target_swept_amount(eligible_profit, sweep_step)

        ledger.target_swept_high_water = max(
            _d(ledger.target_swept_high_water), target_swept
        )
        # §5.1：delta 用当日 target_swept，不用已经抬高的 target_swept_high_water。
        # 当日权益支撑不足时不补锁；高水位字段只升不降。
        delta = max(_ZERO, target_swept - _d(ledger.swept_total))
        current_profit = max(_ZERO, adj_equity - _d(ledger.principal))
        supportable_delta = max(_ZERO, current_profit - _d(ledger.swept_total))
        effective_delta = min(delta, supportable_delta)

        pre_conversion_locked = locked_in_account(ledger)
        funding_cash = max(_ZERO, available_cash - pre_conversion_locked)
        lockable_total = _floor_to_step(min(effective_delta, funding_cash), sweep_step)

        reserve_used = min(_d(ledger.realized_cash_reserved), lockable_total)
        if reserve_used > 0:
            ledger.realized_cash_reserved = (
                _d(ledger.realized_cash_reserved) - reserve_used
            )
            self._append_event(
                account_id=aid,
                event_type="reserve_convert",
                payload={"amount": str(reserve_used)},
                trade_date=settle_date.isoformat(),
            )

        if lockable_total > 0:
            ledger.swept_total = _d(ledger.swept_total) + lockable_total
            self._append_event(
                account_id=aid,
                event_type="sweep",
                payload={
                    "amount": str(lockable_total),
                    "reserve_used": str(reserve_used),
                    "from_free_cash": str(lockable_total - reserve_used),
                },
                trade_date=settle_date.isoformat(),
            )

        remaining_delta = max(_ZERO, effective_delta - lockable_total)
        keep_reserved = min(_d(ledger.realized_cash_reserved), remaining_delta)
        release = _d(ledger.realized_cash_reserved) - keep_reserved
        if release > 0:
            ledger.realized_cash_reserved = keep_reserved
            self._append_event(
                account_id=aid,
                event_type="reserve_release",
                payload={"amount": str(release)},
                trade_date=settle_date.isoformat(),
            )
        else:
            ledger.realized_cash_reserved = keep_reserved

        gap = max(_ZERO, remaining_delta - _d(ledger.realized_cash_reserved))
        ledger.pending_realization = gap if gap >= sweep_step else _ZERO

        ledger.last_settled_trade_date = settle_date
        ledger.updated_at = utc_now()

        self._append_event(
            account_id=aid,
            event_type="settlement",
            payload={
                "before": before,
                "after": _ledger_snapshot(ledger),
                "total_assets": str(total_assets),
                "available_cash": str(available_cash),
                "withdrawn_total": str(_d(ledger.withdrawn_total)),
                "reinvested_withdrawn_total": str(reinvested_total),
                "net_withdrawn_total": str(net_withdrawn),
                "adj_equity": str(adj_equity),
                "economic_pnl": str(adj_equity - _d(ledger.principal)),
                "eligible_profit": str(eligible_profit),
                "target_swept": str(target_swept),
                "effective_delta": str(effective_delta),
                "lockable_total": str(lockable_total),
                "pending_realization": str(ledger.pending_realization),
            },
            trade_date=settle_date.isoformat(),
        )
        self.db.commit()
        self.db.refresh(ledger)

        # Phase 3：结算后回填当日会话快照五列；失败不回滚资金结算，后续 tick 自动补偿。
        try:
            self._backfill_session_snapshots(
                settle_date=settle_date,
                ledger=ledger,
                total_assets=total_assets,
                available_cash=available_cash,
                sweep_increment=lockable_total,
            )
            self.db.commit()
        except Exception:
            logger.exception("sweep 结算后快照回填失败（不回滚结算）")
            self.db.rollback()

        return {
            "alarm": False,
            "settled": True,
            "trade_date": settle_date.isoformat(),
            "lockable_total": str(lockable_total),
            "pending_realization": str(ledger.pending_realization),
            "ledger": self.ledger_to_dict(ledger),
        }

    def _backfill_session_snapshots(
        self,
        *,
        settle_date: date,
        ledger: AccountSweepLedger,
        total_assets: Decimal,
        available_cash: Decimal,
        sweep_increment: Decimal,
    ) -> None:
        trade_date_str = settle_date.isoformat()
        locked = locked_in_account(ledger)
        hold = capital_hold_of(ledger)
        backing_gap = max(
            _ZERO, locked + _d(ledger.realized_cash_reserved) - available_cash
        )
        self._backfill_session_snapshot_values(
            trade_date_str=trade_date_str,
            swept_profit=locked,
            sweep_increment=sweep_increment,
            trading_equity=max(_ZERO, total_assets - hold),
            sweep_backing_gap=backing_gap,
            sweep_realization_gap=_d(ledger.pending_realization),
        )

    def _backfill_session_snapshot_values(
        self,
        *,
        trade_date_str: str,
        swept_profit: Decimal,
        sweep_increment: Decimal,
        trading_equity: Decimal,
        sweep_backing_gap: Decimal,
        sweep_realization_gap: Decimal,
    ) -> int:
        """写入单账户 bridge 架构下当日全部会话的账户级冗余投影。"""
        rows = (
            self.db.query(PaperDailySnapshot)
            .filter(PaperDailySnapshot.trade_date == trade_date_str)
            .all()
        )
        for row in rows:
            row.swept_profit = _money_to_float(swept_profit)
            row.sweep_increment = _money_to_float(sweep_increment)
            row.trading_equity = _money_to_float(trading_equity)
            row.sweep_backing_gap = _money_to_float(sweep_backing_gap)
            row.sweep_realization_gap = _money_to_float(sweep_realization_gap)
        return len(rows)

    def retry_pending_snapshot_backfills(
        self,
        *,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        """每次最多检查 20 个缺失投影交易日并补一个，控制调度 tick 开销。"""
        aid = resolve_account_id(account_id)
        missing_dates = (
            self.db.query(PaperDailySnapshot.trade_date)
            .filter(
                or_(
                    PaperDailySnapshot.swept_profit.is_(None),
                    PaperDailySnapshot.sweep_increment.is_(None),
                    PaperDailySnapshot.trading_equity.is_(None),
                    PaperDailySnapshot.sweep_backing_gap.is_(None),
                    PaperDailySnapshot.sweep_realization_gap.is_(None),
                )
            )
            .distinct()
            .order_by(PaperDailySnapshot.trade_date.desc())
            .limit(_SNAPSHOT_BACKFILL_RETRY_DATE_LIMIT)
            .all()
        )
        invalid_payload_dates: list[str] = []
        for (trade_date_str,) in missing_dates:
            result = self._retry_snapshot_backfill(
                account_id=aid,
                settle_date=date.fromisoformat(trade_date_str),
            )
            if result.get("attempted"):
                return {"trade_date": trade_date_str, **result}
            if result.get("reason") == "invalid_settlement_payload":
                invalid_payload_dates.append(trade_date_str)
        if invalid_payload_dates:
            return {
                "attempted": False,
                "reason": "invalid_settlement_payload",
                "trade_dates": invalid_payload_dates,
            }
        return {"attempted": False, "reason": "no_missing_projection"}

    def _retry_snapshot_backfill(
        self,
        *,
        account_id: str,
        settle_date: date,
    ) -> dict[str, Any]:
        """从当日 settlement 事件重建投影，仅补存在 NULL 投影列的快照。"""
        trade_date_str = settle_date.isoformat()
        missing = (
            self.db.query(PaperDailySnapshot.id)
            .filter(
                PaperDailySnapshot.trade_date == trade_date_str,
                or_(
                    PaperDailySnapshot.swept_profit.is_(None),
                    PaperDailySnapshot.sweep_increment.is_(None),
                    PaperDailySnapshot.trading_equity.is_(None),
                    PaperDailySnapshot.sweep_backing_gap.is_(None),
                    PaperDailySnapshot.sweep_realization_gap.is_(None),
                ),
            )
            .first()
        )
        if missing is None:
            return {"attempted": False, "reason": "projection_complete"}

        event = (
            self.db.query(AccountSweepEvent)
            .filter(
                AccountSweepEvent.account_id == account_id,
                AccountSweepEvent.event_type == "settlement",
                AccountSweepEvent.trade_date == trade_date_str,
            )
            .order_by(AccountSweepEvent.created_at.desc())
            .first()
        )
        if event is None:
            return {"attempted": False, "reason": "settlement_event_missing"}

        try:
            payload = event.payload or {}
            after = payload.get("after") or {}
            swept_total = _d(after["swept_total"])
            withdrawn_total = _d(after["withdrawn_total"])
            realized_reserved = _d(after["realized_cash_reserved"])
            inflight = _d(after["realization_inflight"])
            locked = max(_ZERO, swept_total - withdrawn_total)
            total_assets = _d(payload["total_assets"])
            available_cash = _d(payload["available_cash"])
            pending = _d(after["pending_realization"])
            values = {
                "swept_profit": locked,
                "sweep_increment": _d(payload["lockable_total"]),
                "trading_equity": max(
                    _ZERO, total_assets - locked - realized_reserved - inflight
                ),
                "sweep_backing_gap": max(
                    _ZERO, locked + realized_reserved - available_cash
                ),
                "sweep_realization_gap": pending,
            }
        except Exception as exc:
            logger.exception(
                "sweep 快照回填 payload 无法解析 trade_date=%s", trade_date_str
            )
            # 坏历史 payload 不占住补偿队首，调用方继续尝试更早的缺失日。
            return {
                "attempted": False,
                "reason": "invalid_settlement_payload",
                "error": str(exc),
            }

        try:
            rows = self._backfill_session_snapshot_values(
                trade_date_str=trade_date_str,
                **values,
            )
            self.db.commit()
            return {"attempted": True, "rows": rows}
        except Exception as exc:
            self.db.rollback()
            logger.exception("sweep 快照回填重试失败 trade_date=%s", trade_date_str)
            return {"attempted": True, "error": str(exc)}

    # ------------------------------------------------------------------
    # 提现状态机
    # ------------------------------------------------------------------

    def request_withdrawal(
        self,
        *,
        amount: Decimal | float | str,
        account_id: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """六项护栏通过后创建提现申请。"""
        aid = resolve_account_id(account_id)
        amount_d = _d(amount)
        if amount_d <= 0:
            raise SweepError("提现金额必须 > 0", status_code=400)
        today = datetime.now(_CST).date()

        ledger = self._lock_ledger(aid)
        gate, snap = self.evaluate_withdrawal_request_gate(
            account_id=aid,
            ledger=ledger,
        )
        first_block = next(
            (item for item in gate["checks"] if item["status"] != "ok"),
            None,
        )
        if first_block is not None:
            detail = first_block.get("error") or first_block.get("detail")
            raise SweepError(
                f"{first_block.get('label')}: {detail}",
                status_code=int(first_block.get("http_status") or 409),
            )
        if ledger is None:
            raise SweepError("台账不存在", status_code=404)

        locked = locked_in_account(ledger)
        withdrawable = locked - _d(ledger.pending_withdrawal)
        if amount_d > withdrawable:
            raise SweepError(
                f"提现金额超过可提现锁定利润: {amount_d} > {withdrawable}",
                status_code=400,
            )

        if snap is None:
            raise SweepError("bridge 账户快照不可用", status_code=503)
        fingerprint = self._position_fingerprint(snap.get("positions") or [])

        req = AccountWithdrawalRequest(
            request_id=str(uuid.uuid4()),
            account_id=aid,
            amount=amount_d,
            status=WITHDRAWAL_STATUS_REQUESTED,
            requested_cash=_d(snap["available_cash"]),
            requested_total_assets=_d(snap["total_assets"]),
            position_fingerprint=fingerprint,
            note=note,
            requested_at=utc_now(),
        )
        ledger.pending_withdrawal = _d(ledger.pending_withdrawal) + amount_d
        ledger.updated_at = utc_now()
        self.db.add(req)
        self._append_event(
            account_id=aid,
            event_type="withdraw_request",
            payload={
                "request_id": req.request_id,
                "amount": str(amount_d),
                "requested_cash": str(req.requested_cash),
                "requested_total_assets": str(req.requested_total_assets),
                "position_fingerprint": fingerprint,
                "note": note,
            },
            trade_date=today.isoformat(),
        )
        try:
            self.db.commit()
        except Exception as exc:
            self.db.rollback()
            raise SweepError(
                f"提现申请写入失败（可能并发冲突）: {exc}", status_code=409
            )
        self.db.refresh(req)
        self.db.refresh(ledger)
        return self._withdrawal_to_dict(req, ledger)

    def confirm_withdrawal(
        self,
        *,
        request_id: str,
        account_id: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """次日 09:30 前确认：指纹一致 + 申请后零新增订单 + 现金差 ≈ amount。"""
        aid = resolve_account_id(account_id)
        now_cst = datetime.now(_CST)

        ledger = self._lock_ledger(aid)
        if ledger is None:
            raise SweepError("台账不存在", status_code=404)

        req = (
            self.db.query(AccountWithdrawalRequest)
            .filter(
                AccountWithdrawalRequest.request_id == request_id,
                AccountWithdrawalRequest.account_id == aid,
            )
            .with_for_update()
            .first()
        )
        if req is None:
            raise SweepError("提现申请不存在", status_code=404)
        if req.status != WITHDRAWAL_STATUS_REQUESTED:
            raise SweepError(f"提现申请状态不可确认: {req.status}", status_code=409)

        # 确认时窗：申请日次日 09:30 前（含申请当日任意时刻）
        req_at = req.requested_at
        if req_at.tzinfo is None:
            req_at = req_at.replace(tzinfo=timezone.utc)
        req_day = req_at.astimezone(_CST).date()
        deadline = datetime(
            req_day.year, req_day.month, req_day.day, 9, 30, tzinfo=_CST
        ) + timedelta(days=1)
        if now_cst >= deadline:
            raise SweepError(
                f"提现确认已超过次日 09:30 时窗: deadline={deadline.isoformat()}",
                status_code=409,
            )

        snap = self._require_bridge_snapshot()
        fingerprint = self._position_fingerprint(snap.get("positions") or [])
        if fingerprint != req.position_fingerprint:
            raise SweepError("持仓指纹不一致，拒绝确认", status_code=409)

        # 申请后零新增订单：本地 + bridge strict
        local_new = (
            self.db.query(PaperTrade)
            .filter(PaperTrade.created_at >= req.requested_at)
            .count()
        )
        if local_new > 0:
            raise SweepError("申请后存在新增本地订单，拒绝确认", status_code=409)

        bridge_q = self.bridge.query_orders_strict()
        if not bridge_q.success:
            raise SweepError(
                f"bridge 订单查询失败，拒绝确认: {bridge_q.error}",
                status_code=503,
            )
        # 无法可靠过滤 bridge 侧 created_at 时，至少要求当前无 open 单
        silence = self.check_order_silence(aid)
        if not silence.silent:
            raise SweepError(
                f"确认时订单未静默: {silence.reason}",
                status_code=409,
            )

        cash_now = _d(snap["available_cash"])
        cash_drop = _d(req.requested_cash) - cash_now
        epsilon = _d(settings.paper_trading_sweep_backing_epsilon)
        if abs(cash_drop - _d(req.amount)) > epsilon:
            raise SweepError(
                f"现金差与提现金额不符: drop={cash_drop} amount={req.amount}",
                status_code=409,
            )

        amount_d = _d(req.amount)
        ledger.pending_withdrawal = max(_ZERO, _d(ledger.pending_withdrawal) - amount_d)
        ledger.withdrawn_total = _d(ledger.withdrawn_total) + amount_d
        ledger.updated_at = utc_now()
        req.status = WITHDRAWAL_STATUS_CONFIRMED
        req.resolved_at = utc_now()
        req.updated_at = utc_now()
        self._append_event(
            account_id=aid,
            event_type="withdraw_confirm",
            payload={
                "request_id": request_id,
                "amount": str(amount_d),
                "cash_drop": str(cash_drop),
                "note": note,
            },
        )
        self.db.commit()
        self.db.refresh(req)
        self.db.refresh(ledger)
        return self._withdrawal_to_dict(req, ledger)

    def cancel_withdrawal(
        self,
        *,
        request_id: str,
        account_id: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        aid = resolve_account_id(account_id)
        ledger = self._lock_ledger(aid)
        if ledger is None:
            raise SweepError("台账不存在", status_code=404)
        req = (
            self.db.query(AccountWithdrawalRequest)
            .filter(
                AccountWithdrawalRequest.request_id == request_id,
                AccountWithdrawalRequest.account_id == aid,
            )
            .with_for_update()
            .first()
        )
        if req is None:
            raise SweepError("提现申请不存在", status_code=404)
        if req.status != WITHDRAWAL_STATUS_REQUESTED:
            raise SweepError(f"提现申请状态不可取消: {req.status}", status_code=409)

        amount_d = _d(req.amount)
        ledger.pending_withdrawal = max(_ZERO, _d(ledger.pending_withdrawal) - amount_d)
        ledger.updated_at = utc_now()
        req.status = WITHDRAWAL_STATUS_CANCELLED
        req.resolved_at = utc_now()
        req.updated_at = utc_now()
        self._append_event(
            account_id=aid,
            event_type="withdraw_cancel",
            payload={
                "request_id": request_id,
                "amount": str(amount_d),
                "note": note,
            },
        )
        self.db.commit()
        self.db.refresh(req)
        self.db.refresh(ledger)
        return self._withdrawal_to_dict(req, ledger)

    def expire_pending_withdrawals(
        self, account_id: str | None = None
    ) -> dict[str, Any]:
        """盘中窗口首次进入、提交 intraday worker 之前调用。"""
        aid = resolve_account_id(account_id)
        ledger = self._lock_ledger(aid)
        if ledger is None:
            return {"expired": [], "account_id": aid}

        pending = (
            self.db.query(AccountWithdrawalRequest)
            .filter(
                AccountWithdrawalRequest.account_id == aid,
                AccountWithdrawalRequest.status == WITHDRAWAL_STATUS_REQUESTED,
            )
            .with_for_update()
            .all()
        )
        expired_ids: list[str] = []
        for req in pending:
            amount_d = _d(req.amount)
            ledger.pending_withdrawal = max(
                _ZERO, _d(ledger.pending_withdrawal) - amount_d
            )
            req.status = WITHDRAWAL_STATUS_EXPIRED
            req.resolved_at = utc_now()
            req.updated_at = utc_now()
            expired_ids.append(req.request_id)
            self._append_event(
                account_id=aid,
                event_type="withdraw_expire",
                payload={
                    "request_id": req.request_id,
                    "amount": str(amount_d),
                },
            )
        if expired_ids:
            ledger.updated_at = utc_now()
            self.db.commit()
        else:
            self.db.rollback()
        return {"expired": expired_ids, "account_id": aid}

    # ------------------------------------------------------------------
    # 事件查询
    # ------------------------------------------------------------------

    def list_events(
        self,
        *,
        account_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        aid = resolve_account_id(account_id)
        rows = (
            self.db.query(AccountSweepEvent)
            .filter(AccountSweepEvent.account_id == aid)
            .order_by(AccountSweepEvent.created_at.desc())
            .offset(max(0, offset))
            .limit(min(max(1, limit), 200))
            .all()
        )
        return [
            {
                "event_uid": r.event_uid,
                "account_id": r.account_id,
                "event_type": r.event_type,
                "idempotency_key": r.idempotency_key,
                "trade_date": r.trade_date,
                "payload": r.payload,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]

    def list_withdrawals(
        self,
        *,
        account_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        aid = resolve_account_id(account_id)
        rows = (
            self.db.query(AccountWithdrawalRequest)
            .filter(AccountWithdrawalRequest.account_id == aid)
            .order_by(AccountWithdrawalRequest.created_at.desc())
            .limit(min(max(1, limit), 200))
            .all()
        )
        items: list[dict[str, Any]] = []
        for r in rows:
            requested_at = r.requested_at
            if requested_at.tzinfo is None:
                requested_at = requested_at.replace(tzinfo=timezone.utc)
            requested_day = requested_at.astimezone(_CST).date()
            confirmation_deadline = datetime(
                requested_day.year,
                requested_day.month,
                requested_day.day,
                9,
                30,
                tzinfo=_CST,
            ) + timedelta(days=1)
            items.append(
                {
                    "request_id": r.request_id,
                    "account_id": r.account_id,
                    "amount": str(r.amount),
                    "status": r.status,
                    "requested_cash": str(r.requested_cash),
                    "requested_total_assets": str(r.requested_total_assets),
                    "position_fingerprint": r.position_fingerprint,
                    "note": r.note,
                    "requested_at": r.requested_at.isoformat()
                    if r.requested_at
                    else None,
                    "resolved_at": r.resolved_at.isoformat() if r.resolved_at else None,
                    "confirmation_deadline": confirmation_deadline.isoformat(),
                    "updated_at": r.updated_at.isoformat() if r.updated_at else None,
                }
            )
        return items

    def count_events(self, account_id: str | None = None) -> int:
        aid = resolve_account_id(account_id)
        return (
            self.db.query(AccountSweepEvent)
            .filter(AccountSweepEvent.account_id == aid)
            .count()
        )

    def count_withdrawals(self, account_id: str | None = None) -> int:
        aid = resolve_account_id(account_id)
        return (
            self.db.query(AccountWithdrawalRequest)
            .filter(AccountWithdrawalRequest.account_id == aid)
            .count()
        )

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------

    def _lock_ledger(self, account_id: str) -> AccountSweepLedger | None:
        return (
            self.db.query(AccountSweepLedger)
            .filter(AccountSweepLedger.account_id == account_id)
            .with_for_update()
            .first()
        )

    def _is_trade_date(self, date_str: str) -> bool:
        """校验 YYYY-MM-DD 是否为 A 股交易日；日历不可用时拒绝（保守）。"""
        try:
            from app.services.data.akshare_provider import AkshareProvider

            d = date.fromisoformat(date_str)
            start = (d - timedelta(days=14)).isoformat()
            end = (d + timedelta(days=14)).isoformat()
            result = AkshareProvider().bars.get_trade_calendar(start, end)
            if result is None or not getattr(result, "available", False):
                return False
            data = getattr(result, "data", None) or []
            dates = {str(x)[:10] for x in data}
            return date_str in dates
        except Exception:
            logger.exception("交易日校验失败 date=%s", date_str)
            return False

    def _require_bridge_snapshot(self) -> dict[str, Any]:
        raw = self.bridge.get_account_snapshot()
        if raw is None:
            raise SweepError("bridge 账户快照不可用", status_code=503)
        capital = extract_trusted_account_capital(raw, require_positions=True)
        if not capital.get("ok"):
            raise SweepError(
                f"bridge 账户快照不可信: {capital.get('reason')} ({capital.get('detail')})",
                status_code=503,
            )
        return capital

    @staticmethod
    def _position_fingerprint(positions: list[dict[str, Any]]) -> str:
        normalized: list[tuple[str, int]] = []
        for p in positions:
            if not isinstance(p, dict):
                continue
            sym = str(p.get("symbol") or "").strip()
            qty = int(p.get("quantity") or 0)
            if sym and qty > 0:
                normalized.append((sym, qty))
        normalized.sort()
        blob = json.dumps(normalized, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]

    def _withdrawal_to_dict(
        self,
        req: AccountWithdrawalRequest,
        ledger: AccountSweepLedger,
    ) -> dict[str, Any]:
        return {
            "request": {
                "request_id": req.request_id,
                "account_id": req.account_id,
                "amount": str(req.amount),
                "status": req.status,
                "requested_cash": str(req.requested_cash),
                "requested_total_assets": str(req.requested_total_assets),
                "position_fingerprint": req.position_fingerprint,
                "note": req.note,
                "requested_at": (
                    req.requested_at.isoformat() if req.requested_at else None
                ),
                "resolved_at": (
                    req.resolved_at.isoformat() if req.resolved_at else None
                ),
            },
            "ledger": self.ledger_to_dict(ledger),
        }


def read_account_capital_hold(
    db: Session,
    account_id: str | None = None,
) -> float:
    """模块级便捷读取；供 daily/intraday 在 bridge 现金之后调用。"""
    return ProfitSweepService(db).read_capital_hold(account_id)


def read_account_net_withdrawn(
    db: Session,
    account_id: str | None = None,
) -> float:
    """读取账户净留在场外的已提现额（withdrawn_total - reinvested_withdrawn_total）。"""
    ledger = ProfitSweepService(db).get_ledger(account_id)
    if ledger is None:
        return 0.0
    return _money_to_float(net_withdrawn_total(ledger))
