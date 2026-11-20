"""受控一次性外部资金对齐与参数迁移服务（QH-CAP-20261119）。

职责边界：
- 仅在显式调用（API 或 CLI）时执行，**严禁在应用启动或调度器初始化时自动执行**；
- 绝不向掘金/bridge 发出任何入金、出金、下单、撤单或人为结算指令；
- 绝不盲信调用方提供的“已到账”标志，所有金额/持仓/静默前置均由服务端重读 DB 与 broker 交叉核验；
- 支持默认只读预演（``dry_run=True``）与单事务原子执行（``dry_run=False``）；
- 以稳定事件号 ``event_id`` + 规范化请求指纹 + 数据库唯一索引 ``(account_id, idempotency_key)``
  + 账户下单互斥门 + 行锁保证幂等与防并发重复加钱：
  - 同号同义重跑/并发 → 读回原收据，不加任何一元；
  - 同号异义或前置不符 → 立即停止拒绝（409/503），不擅自纠数；
- 严格保留历史 ``PaperDailySnapshot``、历史订单/成交/FIFO、原始 ``initial_cash``、
  毛累计 ``swept_total`` / ``withdrawn_total`` 与 ``ledger.status``（不自动开关 Profit Sweep）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
import uuid
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import (
    AccountSweepEvent,
    AccountSweepLedger,
    AccountWithdrawalRequest,
    PaperDailySnapshot,
    PaperPosition,
    PaperTrade,
    PaperTradingSession,
    StrategyGroup,
    StrategyGroupAuditLog,
    utc_now,
)
from app.services.bridge_adapter import BridgeAdapter
from app.services.paper_trading_accounting import extract_trusted_account_capital
from app.services.paper_trading_generation import ensure_session_config_generation
from app.services.paper_trading_observability import build_risk_state, merge_risk_state
from app.services.paper_trading_order_gate import get_order_execution_gate
from app.services.paper_trading_sweep import (
    LEDGER_STATUS_ALARM,
    ProfitSweepService,
    SweepError,
    WITHDRAWAL_STATUS_REQUESTED,
    _d,
    _ledger_snapshot,
    net_withdrawn_total,
    reinvested_withdrawn_total_of,
    resolve_account_id,
)
from app.services.strategy_group_service import (
    _validate_action_policy,
    _validate_capacity_params,
)

logger = logging.getLogger(__name__)

_CST = ZoneInfo("Asia/Shanghai")
_MONEY = Decimal("0.01")
_ZERO = Decimal("0.00")
_DEFAULT_CASH_TOLERANCE = Decimal("0.05")
_UNSET = object()


def _d_round(value: Any) -> Decimal:
    if value is None:
        return _ZERO
    if isinstance(value, Decimal):
        return value.quantize(_MONEY, rounding=ROUND_HALF_UP)
    try:
        return Decimal(str(value)).quantize(_MONEY, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        return _ZERO


def _is_cn_market_hours(now_cst: datetime) -> bool:
    """保守判断当前是否处于 A 股交易时段窗口（09:15-11:30 / 13:00-15:05 CST）。"""
    if now_cst.weekday() >= 5:
        return False
    mins = now_cst.hour * 60 + now_cst.minute
    return (9 * 60 + 15 <= mins <= 11 * 60 + 30) or (
        13 * 60 <= mins <= 15 * 60 + 5
    )


@dataclass
class GroupParamUpdates:
    """可选的策略组与活跃会话容量参数更新（显式区分未提供与显式设为 None）。"""

    max_positions: int | Any = _UNSET
    max_position_pct: float | None | Any = _UNSET
    cooldown_days: int | Any = _UNSET
    reserve_cash_pct: float | None | Any = _UNSET
    initial_size_fraction: float | Any = _UNSET
    open_window_buy_budget: dict[str, Any] | None | Any = _UNSET

    def is_empty(self) -> bool:
        return all(
            v is _UNSET
            for v in (
                self.max_positions,
                self.max_position_pct,
                self.cooldown_days,
                self.reserve_cash_pct,
                self.initial_size_fraction,
                self.open_window_buy_budget,
            )
        )

    def to_canonical_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.max_positions is not _UNSET:
            out["max_positions"] = int(self.max_positions)
        if self.max_position_pct is not _UNSET:
            out["max_position_pct"] = (
                None if self.max_position_pct is None else float(self.max_position_pct)
            )
        if self.cooldown_days is not _UNSET:
            out["cooldown_days"] = int(self.cooldown_days)
        if self.reserve_cash_pct is not _UNSET:
            out["reserve_cash_pct"] = (
                None if self.reserve_cash_pct is None else float(self.reserve_cash_pct)
            )
        if self.initial_size_fraction is not _UNSET:
            out["initial_size_fraction"] = float(self.initial_size_fraction)
        if self.open_window_buy_budget is not _UNSET:
            if self.open_window_buy_budget is None:
                out["open_window_buy_budget"] = None
            elif isinstance(self.open_window_buy_budget, dict):
                normalized_ow: dict[str, Any] = {
                    "enabled": bool(self.open_window_buy_budget.get("enabled", False)),
                    "end_time": str(
                        self.open_window_buy_budget.get("end_time", "10:00")
                    ).strip(),
                }
                if self.open_window_buy_budget.get("divisor") is not None:
                    normalized_ow["divisor"] = int(
                        self.open_window_buy_budget["divisor"]
                    )
                out["open_window_buy_budget"] = normalized_ow
            else:
                out["open_window_buy_budget"] = self.open_window_buy_budget
        return out


@dataclass
class CapitalReconcileRequest:
    """外部资金到位对账与可选参数迁移请求。"""

    event_id: str
    new_principal_amount: Decimal | float | str
    reinvested_withdrawn_amount: Decimal | float | str = Decimal("0.00")
    note: str = ""
    account_id: str | None = None
    session_id: int | None = None
    group_id: int | None = None
    expected_total_cash_delta: Decimal | float | str | None = None
    effective_date: str | None = None
    group_param_updates: GroupParamUpdates | None = None
    dry_run: bool = True
    allow_during_market_hours: bool = False
    cash_tolerance: Decimal = _DEFAULT_CASH_TOLERANCE
    extra_meta: dict[str, Any] = field(default_factory=dict)


def _canonical_request_fingerprint(
    *,
    event_id: str,
    account_id: str,
    session_id: int,
    group_id: int,
    new_principal_amount: Decimal,
    reinvested_withdrawn_amount: Decimal,
    effective_date: str,
    param_updates: dict[str, Any],
) -> str:
    payload = {
        "event_id": event_id,
        "account_id": account_id,
        "session_id": int(session_id),
        "group_id": int(group_id),
        "new_principal_amount": str(new_principal_amount),
        "reinvested_withdrawn_amount": str(reinvested_withdrawn_amount),
        "effective_date": effective_date,
        "group_param_updates": param_updates,
    }
    blob = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _parse_strict_money(raw: Any, field_name: str) -> Decimal:
    if raw is None or isinstance(raw, bool):
        raise SweepError(f"{field_name} 必须为有效金额数字", status_code=400)
    try:
        dec = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise SweepError(f"{field_name} 不是合法金额: {raw!r}", status_code=400) from exc
    if not dec.is_finite() or dec < 0:
        raise SweepError(f"{field_name} 必须为 >= 0 的有限金额: {raw!r}", status_code=400)
    quantized = dec.quantize(_MONEY, rounding=ROUND_HALF_UP)
    if abs(dec - quantized) > Decimal("0.0001"):
        raise SweepError(
            f"{field_name} 最多精确到分（0.01 元），当前值={raw!r}", status_code=400
        )
    return quantized


def _resolve_target_session(
    db: Session,
    *,
    session_id: int | None,
    group_id: int | None,
    lock: bool = False,
) -> PaperTradingSession:
    if session_id is not None:
        query = db.query(PaperTradingSession).filter(
            PaperTradingSession.id == int(session_id)
        )
        if lock:
            query = query.with_for_update()
        session = query.first()
        if session is None:
            raise SweepError(f"模拟交易会话 {session_id} 不存在", status_code=404)
    else:
        query = db.query(PaperTradingSession).filter(
            PaperTradingSession.status == "active"
        )
        if group_id is not None:
            query = query.filter(PaperTradingSession.group_id == int(group_id))
        if lock:
            query = query.with_for_update()
        active_rows = query.order_by(PaperTradingSession.id.asc()).all()
        if not active_rows:
            raise SweepError("未找到目标 active 模拟交易会话，请显式指定 session_id", status_code=404)
        if len(active_rows) > 1:
            raise SweepError(
                f"存在多个 active 会话 {[r.id for r in active_rows]}，请显式指定 session_id",
                status_code=409,
            )
        session = active_rows[0]

    if session.status not in {"active", "paused"}:
        raise SweepError(
            f"会话 {session.id} 状态为 {session.status}，仅 active/paused 会话允许受控对账",
            status_code=409,
        )
    if group_id is not None and int(session.group_id) != int(group_id):
        raise SweepError(
            f"会话 {session.id} 属于策略组 {session.group_id}，与传入 group_id={group_id} 不一致",
            status_code=409,
        )
    return session


def _check_existing_event(
    db: Session,
    *,
    account_id: str,
    event_id: str,
    request_fingerprint: str,
) -> AccountSweepEvent | None:
    existing = (
        db.query(AccountSweepEvent)
        .filter(
            AccountSweepEvent.account_id == account_id,
            AccountSweepEvent.idempotency_key == event_id,
        )
        .first()
    )
    if existing is None:
        return None
    payload = existing.payload if isinstance(existing.payload, dict) else {}
    existing_fp = payload.get("request_fingerprint")
    if existing_fp != request_fingerprint:
        raise SweepError(
            f"稳定事件号 {event_id} 已存在但语义/参数指纹不一致（同号异义），拒绝修改原记录",
            status_code=409,
        )
    return existing


def _validate_param_updates(
    group: StrategyGroup,
    updates: GroupParamUpdates | None,
) -> dict[str, Any]:
    if updates is None or updates.is_empty():
        return {}
    canonical = updates.to_canonical_dict()
    new_max_positions = canonical.get("max_positions", group.max_positions)
    new_max_position_pct = (
        canonical["max_position_pct"]
        if "max_position_pct" in canonical
        else group.max_position_pct
    )
    new_cooldown_days = canonical.get("cooldown_days", group.cooldown_days)
    try:
        _validate_capacity_params(
            max_positions=new_max_positions,
            max_position_pct=new_max_position_pct,
            cooldown_days=new_cooldown_days,
        )
    except ValueError as exc:
        raise SweepError(str(exc), status_code=400) from exc

    if "reserve_cash_pct" in canonical and canonical["reserve_cash_pct"] is not None:
        rc = float(canonical["reserve_cash_pct"])
        if not (0.0 <= rc <= 1.0):
            raise SweepError(
                f"reserve_cash_pct 必须在 [0, 1] 之间或为 null，当前值={rc}",
                status_code=400,
            )

    if "initial_size_fraction" in canonical or "open_window_buy_budget" in canonical:
        test_policy = dict(group.action_policy or {})
        if "initial_size_fraction" in canonical:
            test_policy["initial_size_fraction"] = canonical["initial_size_fraction"]
        if "open_window_buy_budget" in canonical:
            test_policy["open_window_buy_budget"] = canonical["open_window_buy_budget"]
        try:
            _validate_action_policy(test_policy, group.signal_threshold)
        except ValueError as exc:
            raise SweepError(str(exc), status_code=400) from exc

    return canonical


def _format_receipt_from_existing(
    existing: AccountSweepEvent,
    *,
    dry_run: bool,
) -> dict[str, Any]:
    payload = deepcopy(existing.payload) if isinstance(existing.payload, dict) else {}
    return {
        "ok": True,
        "dry_run": dry_run,
        "status": "already_applied",
        "already_applied": True,
        "changed": False,
        "event_id": existing.idempotency_key,
        "event_uid": existing.event_uid,
        "account_id": existing.account_id,
        "trade_date": existing.trade_date,
        "applied_at": existing.created_at.isoformat() if existing.created_at else None,
        "receipt": payload,
    }


def reconcile_external_capital_and_params(
    db: Session,
    request: CapitalReconcileRequest,
    *,
    bridge: BridgeAdapter | None = None,
    now_cst: datetime | None = None,
) -> dict[str, Any]:
    """执行只读预演或受控单事务外部资金对齐 + 可选参数迁移。"""
    event_id = str(request.event_id or "").strip()
    if not event_id or len(event_id) > 96:
        raise SweepError("event_id 必填且长度须在 1..96 之间", status_code=400)
    note = str(request.note or "").strip()
    if not note:
        raise SweepError("受控对账必须填写操作备注 note", status_code=400)

    new_principal = _parse_strict_money(
        request.new_principal_amount, "new_principal_amount"
    )
    reinvested_withdrawn = _parse_strict_money(
        request.reinvested_withdrawn_amount, "reinvested_withdrawn_amount"
    )
    expected_total_delta = (new_principal + reinvested_withdrawn).quantize(_MONEY)
    if request.expected_total_cash_delta is not None:
        explicit_total = _parse_strict_money(
            request.expected_total_cash_delta, "expected_total_cash_delta"
        )
        if explicit_total != expected_total_delta:
            raise SweepError(
                f"expected_total_cash_delta ({explicit_total}) 与 "
                f"new_principal_amount ({new_principal}) + reinvested_withdrawn_amount "
                f"({reinvested_withdrawn}) 之和 ({expected_total_delta}) 不一致",
                status_code=400,
            )

    observed = now_cst or datetime.now(_CST)
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=_CST)
    else:
        observed = observed.astimezone(_CST)
    effective_date = (
        str(request.effective_date).strip()[:10]
        if request.effective_date
        else observed.date().isoformat()
    )
    aid = resolve_account_id(request.account_id)
    tolerance = _d_round(request.cash_tolerance)
    if tolerance < _ZERO:
        tolerance = _DEFAULT_CASH_TOLERANCE

    sweep_svc = ProfitSweepService(db, bridge=bridge)
    active_bridge = sweep_svc.bridge
    if str(active_bridge.account_id or "").strip() and str(
        active_bridge.account_id
    ).strip() != aid:
        raise SweepError(
            f"目标 account_id={aid} 与当前 bridge 配置账号 {active_bridge.account_id} 不一致",
            status_code=409,
        )

    # 先定位目标会话/策略组，计算规范化请求指纹以便幂等短路
    preview_session = _resolve_target_session(
        db,
        session_id=request.session_id,
        group_id=request.group_id,
        lock=False,
    )
    preview_group = db.get(StrategyGroup, preview_session.group_id)
    if preview_group is None:
        raise SweepError(f"策略组 {preview_session.group_id} 不存在", status_code=404)
    canonical_param_updates = _validate_param_updates(
        preview_group, request.group_param_updates
    )
    request_fingerprint = _canonical_request_fingerprint(
        event_id=event_id,
        account_id=aid,
        session_id=preview_session.id,
        group_id=preview_group.id,
        new_principal_amount=new_principal,
        reinvested_withdrawn_amount=reinvested_withdrawn,
        effective_date=effective_date,
        param_updates=canonical_param_updates,
    )

    # 幂等前置检查（同号同义直接返原收据；同号异义 409）
    existing = _check_existing_event(
        db,
        account_id=aid,
        event_id=event_id,
        request_fingerprint=request_fingerprint,
    )
    if existing is not None:
        return _format_receipt_from_existing(existing, dry_run=request.dry_run)

    # 账户下单互斥门
    gate = get_order_execution_gate(aid)
    with gate.try_hold_for_orders(f"capital-reconcile:{event_id}") as acquired:
        if not acquired:
            raise SweepError(
                f"账户 {aid} 当前正处于下单/结算互斥区，请等待静默后重试",
                status_code=409,
            )

        # 时段与调度器静默检查
        checks: list[dict[str, Any]] = []
        scheduler_running_worker = False
        scheduler_phase = None
        try:
            from app.services.paper_trading_scheduler import get_paper_trading_scheduler

            scheduler = get_paper_trading_scheduler()
            if scheduler is not None:
                rt = scheduler.get_runtime_status()
                scheduler_phase = rt.get("current_phase")
                scheduler_running_worker = bool(
                    rt.get("daily_worker_running")
                    or rt.get("intraday_worker_running")
                    or rt.get("tick_in_progress")
                )
        except Exception:  # noqa: BLE001 — 独立 CLI 进程可能未启动全局 scheduler
            scheduler_phase = None
            scheduler_running_worker = False

        in_market = (
            _is_cn_market_hours(observed) or scheduler_phase == "intraday_active"
        )
        if not request.allow_during_market_hours and in_market:
            raise SweepError(
                f"当前处于交易时段（{observed.isoformat(timespec='seconds')}, phase={scheduler_phase}），"
                "禁止执行外部资金对齐与参数迁移",
                status_code=409,
            )
        checks.append(
            {
                "key": "non_trading_window",
                "ok": True,
                "detail": f"observed_cst={observed.isoformat(timespec='seconds')} phase={scheduler_phase}",
            }
        )
        if scheduler_running_worker:
            raise SweepError(
                "调度器当前有运行中的 daily/intraday worker 或 tick，请等待完成后重试",
                status_code=409,
            )
        checks.append(
            {
                "key": "scheduler_idle",
                "ok": True,
                "detail": "daily/intraday worker 均未运行",
            }
        )

        # 在锁内重读全部前置状态（dry_run 只读不锁，apply 使用 FOR UPDATE）
        lock_rows = not request.dry_run
        try:
            ledger_query = db.query(AccountSweepLedger).filter(
                AccountSweepLedger.account_id == aid
            )
            if lock_rows:
                ledger_query = ledger_query.with_for_update()
            ledger = ledger_query.first()
            if ledger is None:
                raise SweepError(f"账户 {aid} 的 Profit Sweep 台账不存在", status_code=404)

            session = _resolve_target_session(
                db,
                session_id=preview_session.id,
                group_id=preview_group.id,
                lock=lock_rows,
            )
            group_query = db.query(StrategyGroup).filter(
                StrategyGroup.id == session.group_id
            )
            if lock_rows:
                group_query = group_query.with_for_update()
            group = group_query.first()
            if group is None:
                raise SweepError(f"策略组 {session.group_id} 不存在", status_code=404)

            # 行锁内二次幂等检查（防止并发两请求同时穿透首次检查）
            existing = _check_existing_event(
                db,
                account_id=aid,
                event_id=event_id,
                request_fingerprint=request_fingerprint,
            )
            if existing is not None:
                if lock_rows:
                    db.rollback()
                return _format_receipt_from_existing(existing, dry_run=request.dry_run)

            # 台账初态核验
            if ledger.status == LEDGER_STATUS_ALARM:
                raise SweepError(
                    "台账处于 alarm_readonly 状态，停止对账；请先排查背书缺口",
                    status_code=409,
                )
            if _d(ledger.pending_withdrawal) != _ZERO:
                raise SweepError(
                    f"台账存在未结提现 pending_withdrawal={ledger.pending_withdrawal}，拒绝执行",
                    status_code=409,
                )
            active_wd_count = (
                db.query(AccountWithdrawalRequest)
                .filter(
                    AccountWithdrawalRequest.account_id == aid,
                    AccountWithdrawalRequest.status == WITHDRAWAL_STATUS_REQUESTED,
                )
                .count()
            )
            if active_wd_count > 0:
                raise SweepError(
                    f"存在 {active_wd_count} 笔活跃提现申请，拒绝执行",
                    status_code=409,
                )
            if (
                _d(ledger.pending_realization) != _ZERO
                or _d(ledger.realization_inflight) != _ZERO
                or _d(ledger.realized_cash_reserved) != _ZERO
            ):
                raise SweepError(
                    "台账存在未清空的变现缺口/在途/保留额"
                    f"（pending={ledger.pending_realization}, inflight={ledger.realization_inflight}, "
                    f"reserved={ledger.realized_cash_reserved}），拒绝执行",
                    status_code=409,
                )

            net_wd_before = net_withdrawn_total(ledger)
            if reinvested_withdrawn > net_wd_before:
                raise SweepError(
                    f"返投额 {reinvested_withdrawn} 超过当前净留在场外提现额 {net_wd_before} "
                    f"（withdrawn_total={ledger.withdrawn_total}, "
                    f"reinvested_withdrawn_total={reinvested_withdrawn_total_of(ledger)}），拒绝执行",
                    status_code=409,
                )
            checks.append(
                {
                    "key": "ledger_initial_state",
                    "ok": True,
                    "detail": (
                        f"status={ledger.status} principal={ledger.principal} "
                        f"hw={ledger.profit_high_water} swept={ledger.swept_total} "
                        f"withdrawn={ledger.withdrawn_total} "
                        f"reinvested={reinvested_withdrawn_total_of(ledger)} "
                        f"net_withdrawn={net_wd_before}"
                    ),
                }
            )

            # 账户订单与执行器静默核验（含本地、变现表、bridge strict）
            silence = sweep_svc.check_order_silence(aid)
            if not silence.silent:
                code = (
                    503
                    if silence.reason
                    in {"bridge_query_failed", "realization_query_failed"}
                    else 409
                )
                raise SweepError(
                    f"账户订单/执行器未静默: reason={silence.reason} "
                    f"local={silence.local_open_count} bridge={silence.bridge_open_count} "
                    f"err={silence.query_error}",
                    status_code=code,
                )
            checks.append(
                {
                    "key": "order_and_executor_silence",
                    "ok": True,
                    "detail": "local_open=0 realization_open=0 bridge_open=0",
                }
            )

            # 实时读取并校验 broker 账户快照
            raw_snap = active_bridge.get_account_snapshot()
            capital = extract_trusted_account_capital(raw_snap)
            if not capital.get("ok"):
                raise SweepError(
                    f"broker 账户快照不可信: {capital.get('reason')} ({capital.get('detail')})",
                    status_code=503,
                )

            broker_cash = _d_round(capital["available_cash"])
            broker_equity = _d_round(capital["total_equity"])
            if capital.get("frozen_cash") is None:
                raise SweepError(
                    "broker 账户快照缺少 frozen_cash 与 cash 总额，无法确认冻结资金为 0，停止对账",
                    status_code=409,
                )
            broker_frozen = _d_round(capital["frozen_cash"])
            broker_mv = _d_round(capital["holding_market_value"])
            broker_floating_pnl = float(capital["floating_pnl"])
            if broker_frozen > tolerance:
                raise SweepError(
                    f"broker 仍有冻结资金 frozen_cash={broker_frozen}，请确认无在途委托后重试",
                    status_code=409,
                )

            # 交叉核验 1：真实持仓身份与数量逐标的严格匹配
            local_positions = (
                db.query(PaperPosition)
                .filter(
                    PaperPosition.session_id == session.id,
                    PaperPosition.quantity > 0,
                )
                .all()
            )
            local_pos_qty = {
                str(p.symbol).strip(): int(p.quantity or 0)
                for p in local_positions
                if str(p.symbol or "").strip() and int(p.quantity or 0) > 0
            }
            broker_pos_qty = {
                str(p.get("symbol") or "").strip(): int(p.get("quantity") or 0)
                for p in (capital.get("positions") or [])
                if str(p.get("symbol") or "").strip() and int(p.get("quantity") or 0) > 0
            }
            if local_pos_qty != broker_pos_qty:
                raise SweepError(
                    "持仓身份/数量与 broker 不一致，停止对账"
                    f"（local={sorted(local_pos_qty.items())}, "
                    f"broker={sorted(broker_pos_qty.items())}）",
                    status_code=409,
                )
            checks.append(
                {
                    "key": "positions_identity_and_qty_match",
                    "ok": True,
                    "detail": f"position_count={len(broker_pos_qty)} 逐标的身份与数量一致",
                }
            )

            # 交叉核验 2：余额差与资金流调整经济损益守恒
            terminal_account_before = (
                dict(session.metrics_json.get("terminal_account") or {})
                if isinstance(session.metrics_json, dict)
                else {}
            )
            local_mv = _d_round(sum(float(p.market_value or 0.0) for p in local_positions))
            session_cash_before = _d_round(
                terminal_account_before.get("available_cash", session.current_cash)
            )
            session_equity_before = _d_round(
                terminal_account_before.get(
                    "total_assets", float(session_cash_before + local_mv)
                )
            )
            latest_daily_snap = (
                db.query(PaperDailySnapshot)
                .filter(PaperDailySnapshot.session_id == session.id)
                .order_by(PaperDailySnapshot.trade_date.desc())
                .first()
            )

            principal_before = _d(ledger.principal)
            principal_after = (principal_before + new_principal).quantize(_MONEY)
            hw_before = _d(ledger.profit_high_water)
            hw_after = (hw_before + new_principal).quantize(_MONEY)
            reinvested_before = reinvested_withdrawn_total_of(ledger)
            reinvested_after = (reinvested_before + reinvested_withdrawn).quantize(
                _MONEY
            )
            net_wd_after = (
                _d(ledger.withdrawn_total) - reinvested_after
            ).quantize(_MONEY)

            observed_cash_delta = (broker_cash - session_cash_before).quantize(_MONEY)
            observed_equity_delta = (broker_equity - session_equity_before).quantize(
                _MONEY
            )
            econ_pnl_before = (
                session_equity_before + net_wd_before - principal_before
            ).quantize(_MONEY)
            econ_pnl_after = (
                broker_equity + net_wd_after - principal_after
            ).quantize(_MONEY)

            verification_basis = "session_visible_vs_broker"
            baseline_cash_used = session_cash_before
            baseline_equity_used = session_equity_before

            cash_match = abs(observed_cash_delta - expected_total_delta) <= tolerance
            econ_match = abs(econ_pnl_after - econ_pnl_before) <= tolerance
            equity_cash_side_delta = (
                (broker_equity - broker_mv) - (session_equity_before - local_mv)
            ).quantize(_MONEY)
            cash_side_match = (
                abs(equity_cash_side_delta - expected_total_delta) <= tolerance
            )

            if not (cash_match and econ_match and cash_side_match):
                # 兜底识别：仅当会话现金已被提前 sync 为 broker 值，且最近收盘快照完全吻合
                # 入金前持仓/余额且快照后零成交时，允许以最近日快照作为核验基线。
                can_fallback_snapshot = False
                if (
                    latest_daily_snap is not None
                    and abs(broker_cash - session_cash_before) <= tolerance
                    and expected_total_delta > _ZERO
                ):
                    snap_pos_qty = {
                        str(sym).strip(): int((info or {}).get("qty") or 0)
                        for sym, info in (
                            latest_daily_snap.position_snapshot or {}
                        ).items()
                        if str(sym or "").strip() and int((info or {}).get("qty") or 0) > 0
                    }
                    snap_cash = _d_round(latest_daily_snap.cash)
                    snap_equity = _d_round(latest_daily_snap.portfolio_value)
                    snap_cash_delta = (broker_cash - snap_cash).quantize(_MONEY)
                    snap_econ_before = (
                        snap_equity + net_wd_before - principal_before
                    ).quantize(_MONEY)
                    snap_created_at = latest_daily_snap.created_at
                    trades_after_snap = 0
                    if snap_created_at is not None:
                        trades_after_snap = (
                            db.query(PaperTrade)
                            .filter(
                                PaperTrade.session_id == session.id,
                                PaperTrade.created_at > snap_created_at,
                                PaperTrade.filled_quantity > 0,
                            )
                            .count()
                        )
                    if (
                        snap_pos_qty == broker_pos_qty
                        and trades_after_snap == 0
                        and abs(snap_cash_delta - expected_total_delta) <= tolerance
                        and abs(econ_pnl_after - snap_econ_before) <= tolerance
                    ):
                        can_fallback_snapshot = True
                        verification_basis = "latest_daily_snapshot_after_session_sync"
                        baseline_cash_used = snap_cash
                        baseline_equity_used = snap_equity
                        observed_cash_delta = snap_cash_delta
                        observed_equity_delta = (broker_equity - snap_equity).quantize(
                            _MONEY
                        )
                        econ_pnl_before = snap_econ_before

                if not can_fallback_snapshot:
                    raise SweepError(
                        "余额差或资金流调整经济损益交叉核验失败，拒绝执行："
                        f"expected_delta={expected_total_delta}, "
                        f"observed_cash_delta={observed_cash_delta} "
                        f"(broker_cash={broker_cash}, session_cash={session_cash_before}), "
                        f"observed_equity_delta={observed_equity_delta} "
                        f"(broker_equity={broker_equity}, session_equity={session_equity_before}), "
                        f"econ_pnl_before={econ_pnl_before}, econ_pnl_after={econ_pnl_after}",
                        status_code=409,
                    )

            checks.append(
                {
                    "key": "cash_delta_and_economic_pnl_conservation",
                    "ok": True,
                    "detail": (
                        f"basis={verification_basis} "
                        f"expected_delta={expected_total_delta} "
                        f"observed_cash_delta={observed_cash_delta} "
                        f"observed_equity_delta={observed_equity_delta} "
                        f"econ_pnl_before={econ_pnl_before} "
                        f"econ_pnl_after={econ_pnl_after}"
                    ),
                }
            )

            # 组装前后对比（预演与落库共享同一组计算值）
            ledger_before = _ledger_snapshot(ledger)
            ledger_after_preview = {
                **ledger_before,
                "principal": str(principal_after),
                "profit_high_water": str(hw_after),
                "reinvested_withdrawn_total": str(reinvested_after),
                "net_withdrawn_total": str(net_wd_after),
            }
            group_before = {
                "max_positions": group.max_positions,
                "max_position_pct": group.max_position_pct,
                "cooldown_days": group.cooldown_days,
                "reserve_cash_pct": (group.risk_budget or {}).get("reserve_cash_pct"),
                "initial_size_fraction": (group.action_policy or {}).get(
                    "initial_size_fraction"
                ),
                "open_window_buy_budget": deepcopy(
                    (group.action_policy or {}).get("open_window_buy_budget")
                ),
            }
            group_after_preview = dict(group_before)
            for k, v in canonical_param_updates.items():
                group_after_preview[k] = v

            session_before_summary = {
                "session_id": session.id,
                "group_id": session.group_id,
                "status": session.status,
                "initial_cash": float(session.initial_cash or 0.0),
                "baseline_equity": float(session.baseline_equity or 0.0),
                "current_cash": float(session.current_cash or 0.0),
                "terminal_account": terminal_account_before,
                "generation_id": (
                    (session.input_manifest or {})
                    .get("config_generation", {})
                    .get("generation_id")
                ),
            }

            if request.dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "status": "dry_run_passed",
                    "already_applied": False,
                    "changed": False,
                    "event_id": event_id,
                    "account_id": aid,
                    "session_id": session.id,
                    "group_id": group.id,
                    "effective_date": effective_date,
                    "note": note,
                    "request_fingerprint": request_fingerprint,
                    "verification_basis": verification_basis,
                    "checks": checks,
                    "cash_breakdown": {
                        "new_principal_amount": str(new_principal),
                        "reinvested_withdrawn_amount": str(reinvested_withdrawn),
                        "expected_total_cash_delta": str(expected_total_delta),
                        "observed_cash_delta": str(observed_cash_delta),
                        "observed_equity_delta": str(observed_equity_delta),
                        "economic_pnl_before": str(econ_pnl_before),
                        "economic_pnl_after": str(econ_pnl_after),
                    },
                    "broker_snapshot": {
                        "total_equity": str(broker_equity),
                        "available_cash": str(broker_cash),
                        "frozen_cash": str(broker_frozen),
                        "holding_market_value": str(broker_mv),
                        "floating_pnl": broker_floating_pnl,
                        "position_count": len(broker_pos_qty),
                    },
                    "before": {
                        "ledger": ledger_before,
                        "session": session_before_summary,
                        "group_params": group_before,
                    },
                    "after_preview": {
                        "ledger": ledger_after_preview,
                        "session": {
                            **session_before_summary,
                            "baseline_equity": float(principal_after),
                            "current_cash": float(capital["available_cash"]),
                        },
                        "group_params": group_after_preview,
                    },
                    "invariants_preserved": {
                        "no_broker_order_or_transfer": True,
                        "ledger_status_unchanged": ledger.status,
                        "historical_daily_snapshots_untouched": True,
                        "historical_positions_untouched": True,
                        "historical_trades_and_fifo_untouched": True,
                        "gross_swept_and_withdrawn_preserved": {
                            "swept_total": str(ledger.swept_total),
                            "withdrawn_total": str(ledger.withdrawn_total),
                            "target_swept_high_water": str(
                                ledger.target_swept_high_water
                            ),
                        },
                    },
                }

            # ==============================================================
            # 单事务原子提交（dry_run=False）
            # ==============================================================
            applied_at = utc_now()

            # 1) 更新台账（仅新增本金平移 principal 与 profit_high_water；返投计入 reinvested_withdrawn_total）
            ledger.principal = principal_after
            ledger.profit_high_water = hw_after
            ledger.reinvested_withdrawn_total = reinvested_after
            ledger.updated_at = applied_at

            # 2) 记录两段真实现金流事件
            cash_flow_event_uids: dict[str, str] = {}
            if new_principal > _ZERO:
                ev_dep = AccountSweepEvent(
                    event_uid=str(uuid.uuid4()),
                    account_id=aid,
                    event_type="principal_deposit",
                    idempotency_key=f"{event_id}:principal_deposit",
                    trade_date=effective_date,
                    payload={
                        "parent_event_id": event_id,
                        "amount": str(new_principal),
                        "principal_before": str(principal_before),
                        "principal_after": str(principal_after),
                        "profit_high_water_before": str(hw_before),
                        "profit_high_water_after": str(hw_after),
                        "note": note,
                    },
                )
                db.add(ev_dep)
                cash_flow_event_uids["principal_deposit"] = ev_dep.event_uid

            if reinvested_withdrawn > _ZERO:
                ev_reinv = AccountSweepEvent(
                    event_uid=str(uuid.uuid4()),
                    account_id=aid,
                    event_type="withdrawn_reinvest",
                    idempotency_key=f"{event_id}:withdrawn_reinvest",
                    trade_date=effective_date,
                    payload={
                        "parent_event_id": event_id,
                        "amount": str(reinvested_withdrawn),
                        "withdrawn_total": str(ledger.withdrawn_total),
                        "reinvested_withdrawn_before": str(reinvested_before),
                        "reinvested_withdrawn_after": str(reinvested_after),
                        "net_withdrawn_before": str(net_wd_before),
                        "net_withdrawn_after": str(net_wd_after),
                        "note": note,
                    },
                )
                db.add(ev_reinv)
                cash_flow_event_uids["withdrawn_reinvest"] = ev_reinv.event_uid

            # 3) 真实券商现金与权益覆盖会话可见值（绝不在旧值上再加 106,000）
            session.current_cash = float(capital["available_cash"])
            session.baseline_equity = float(principal_after)
            new_terminal_account = {
                "total_assets": float(capital["total_equity"]),
                "available_cash": float(capital["available_cash"]),
                "holding_market_value": float(capital["holding_market_value"]),
                "floating_pnl": float(capital["floating_pnl"]),
                "position_count": int(capital["position_count"]),
                "synced_at": applied_at.isoformat(),
            }
            session.metrics_json = {
                **(session.metrics_json or {}),
                "terminal_account": new_terminal_account,
            }

            # 4) 如显式提供裁决后的容量参数，同步更新 live 组模板、会话冻结快照和 action_policy_snapshot
            if canonical_param_updates:
                new_group_risk_budget = dict(group.risk_budget or {})
                new_group_action_policy = dict(group.action_policy or {})
                new_session_group_snap = deepcopy(dict(session.group_snapshot or {}))
                new_session_risk_budget = dict(
                    new_session_group_snap.get("risk_budget") or {}
                )
                new_session_group_action_policy = dict(
                    new_session_group_snap.get("action_policy") or {}
                )
                new_session_action_policy = dict(session.action_policy_snapshot or {})

                if "max_positions" in canonical_param_updates:
                    val = int(canonical_param_updates["max_positions"])
                    group.max_positions = val
                    new_session_group_snap["max_positions"] = val
                if "max_position_pct" in canonical_param_updates:
                    val = canonical_param_updates["max_position_pct"]
                    group.max_position_pct = val
                    new_session_group_snap["max_position_pct"] = val
                if "cooldown_days" in canonical_param_updates:
                    val = int(canonical_param_updates["cooldown_days"])
                    group.cooldown_days = val
                    new_session_group_snap["cooldown_days"] = val
                if "reserve_cash_pct" in canonical_param_updates:
                    val = canonical_param_updates["reserve_cash_pct"]
                    new_group_risk_budget["reserve_cash_pct"] = val
                    new_session_risk_budget["reserve_cash_pct"] = val
                if "initial_size_fraction" in canonical_param_updates:
                    val = float(canonical_param_updates["initial_size_fraction"])
                    new_group_action_policy["initial_size_fraction"] = val
                    new_session_group_action_policy["initial_size_fraction"] = val
                    new_session_action_policy["initial_size_fraction"] = val
                if "open_window_buy_budget" in canonical_param_updates:
                    val = deepcopy(canonical_param_updates["open_window_buy_budget"])
                    if val is None:
                        new_group_action_policy.pop("open_window_buy_budget", None)
                        new_session_group_action_policy.pop(
                            "open_window_buy_budget", None
                        )
                        new_session_action_policy.pop("open_window_buy_budget", None)
                    else:
                        new_group_action_policy["open_window_buy_budget"] = val
                        new_session_group_action_policy["open_window_buy_budget"] = (
                            deepcopy(val)
                        )
                        new_session_action_policy["open_window_buy_budget"] = deepcopy(
                            val
                        )

                group.risk_budget = new_group_risk_budget
                group.action_policy = new_group_action_policy
                group.updated_at = applied_at

                new_session_group_snap["risk_budget"] = new_session_risk_budget
                new_session_group_snap["action_policy"] = new_session_group_action_policy
                session.group_snapshot = new_session_group_snap
                session.action_policy_snapshot = new_session_action_policy

                db.add(
                    StrategyGroupAuditLog(
                        group_id=group.id,
                        action="update",
                        snapshot_json={
                            "event_id": event_id,
                            "before": group_before,
                            "after": group_after_preview,
                            "note": note,
                        },
                        changed_by=f"capital_reconcile:{event_id}",
                    )
                )

            # 5) 推进配置代际（附生效时间）并在原 input_manifest 上 merge 资金流记录与收据
            generation, generation_changed = ensure_session_config_generation(
                session,
                now=applied_at,
                reason=f"capital_alignment:{event_id}",
            )
            manifest = deepcopy(dict(session.input_manifest or {}))
            capital_events = [
                item
                for item in (manifest.get("capital_events") or [])
                if isinstance(item, dict)
            ]
            effective_anchor_snap = (
                db.query(PaperDailySnapshot)
                .filter(
                    PaperDailySnapshot.session_id == session.id,
                    PaperDailySnapshot.trade_date <= effective_date,
                )
                .order_by(PaperDailySnapshot.trade_date.desc())
                .first()
            )
            capital_event_record = {
                "event_id": event_id,
                "applied_at": applied_at.isoformat(),
                "effective_date": effective_date,
                "applied_after_snapshot_trade_date": (
                    latest_daily_snap.trade_date if latest_daily_snap is not None else None
                ),
                "effective_after_snapshot_trade_date": (
                    effective_anchor_snap.trade_date
                    if effective_anchor_snap is not None
                    else (
                        latest_daily_snap.trade_date
                        if latest_daily_snap is not None
                        else None
                    )
                ),
                "new_principal_amount": float(new_principal),
                "reinvested_withdrawn_amount": float(reinvested_withdrawn),
                "total_cash_inflow": float(expected_total_delta),
                "principal_before": float(principal_before),
                "principal_after": float(principal_after),
                "profit_high_water_before": float(hw_before),
                "profit_high_water_after": float(hw_after),
                "net_withdrawn_before": float(net_wd_before),
                "net_withdrawn_after": float(net_wd_after),
                "economic_pnl_before": float(econ_pnl_before),
                "economic_pnl_after": float(econ_pnl_after),
                "broker_equity_at_apply": float(broker_equity),
                "broker_cash_at_apply": float(broker_cash),
                "cash_flow_event_uids": cash_flow_event_uids,
                "note": note,
            }
            capital_events.append(capital_event_record)
            manifest["capital_events"] = capital_events

            ledger_after = _ledger_snapshot(ledger)
            receipt_payload = {
                "version": "capital_alignment_v1",
                "event_id": event_id,
                "request_fingerprint": request_fingerprint,
                "account_id": aid,
                "session_id": session.id,
                "group_id": group.id,
                "effective_date": effective_date,
                "applied_at": applied_at.isoformat(),
                "note": note,
                "verification_basis": verification_basis,
                "checks": checks,
                "cash_breakdown": {
                    "new_principal_amount": str(new_principal),
                    "reinvested_withdrawn_amount": str(reinvested_withdrawn),
                    "expected_total_cash_delta": str(expected_total_delta),
                    "observed_cash_delta": str(observed_cash_delta),
                    "observed_equity_delta": str(observed_equity_delta),
                    "baseline_cash_used": str(baseline_cash_used),
                    "baseline_equity_used": str(baseline_equity_used),
                    "economic_pnl_before": str(econ_pnl_before),
                    "economic_pnl_after": str(econ_pnl_after),
                },
                "cash_flow_event_uids": cash_flow_event_uids,
                "before": {
                    "ledger": ledger_before,
                    "session": session_before_summary,
                    "group_params": group_before,
                },
                "after": {
                    "ledger": ledger_after,
                    "session": {
                        "session_id": session.id,
                        "group_id": session.group_id,
                        "status": session.status,
                        "initial_cash": float(session.initial_cash or 0.0),
                        "baseline_equity": float(session.baseline_equity or 0.0),
                        "current_cash": float(session.current_cash or 0.0),
                        "terminal_account": new_terminal_account,
                        "generation_id": generation.get("generation_id"),
                        "generation_changed": generation_changed,
                        "generation_effective_from": generation.get("effective_from"),
                    },
                    "group_params": group_after_preview,
                },
                "group_param_updates": canonical_param_updates,
                "positions_verified": {
                    "count": len(broker_pos_qty),
                    "symbols": sorted(broker_pos_qty.keys()),
                },
                "extra_meta": dict(request.extra_meta or {}),
            }

            migrations = dict(manifest.get("migrations") or {})
            migrations[event_id] = deepcopy(receipt_payload)
            manifest["migrations"] = migrations
            session.input_manifest = manifest
            risk_state = build_risk_state(
                session,
                account_snapshot=new_terminal_account,
                observed_at=applied_at,
                ledger=ledger,
            )
            session.input_manifest = merge_risk_state(session.input_manifest, risk_state)
            session.updated_at = applied_at

            # 6) 写入主对账收据事件（数据库唯一索引兜底并发幂等）
            main_event = AccountSweepEvent(
                event_uid=str(uuid.uuid4()),
                account_id=aid,
                event_type="capital_alignment",
                idempotency_key=event_id,
                trade_date=effective_date,
                payload=receipt_payload,
            )
            db.add(main_event)
            db.flush()
            db.commit()
            db.refresh(ledger)
            db.refresh(session)
            db.refresh(group)
            return {
                "ok": True,
                "dry_run": False,
                "status": "applied",
                "already_applied": False,
                "changed": True,
                "event_id": event_id,
                "event_uid": main_event.event_uid,
                "account_id": aid,
                "trade_date": effective_date,
                "applied_at": applied_at.isoformat(),
                "receipt": receipt_payload,
            }
        except IntegrityError:
            db.rollback()
            # 并发撞上数据库唯一索引：重读已有事件，同指纹幂等返原收据，异指纹 409
            raced = _check_existing_event(
                db,
                account_id=aid,
                event_id=event_id,
                request_fingerprint=request_fingerprint,
            )
            if raced is not None:
                return _format_receipt_from_existing(raced, dry_run=request.dry_run)
            raise
        except SweepError:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise


def _parse_optional_float_or_none(raw: str) -> float | None:
    text = str(raw).strip().lower()
    if text in {"none", "null", "unlimited"}:
        return None
    return float(text)


def main(argv: list[str] | None = None) -> int:
    """命令行入口：支持只读预演（默认 --dry-run）与一次性受控执行（--apply）。"""
    parser = argparse.ArgumentParser(
        description="q-hunter 受控外部资金对齐与参数迁移（默认只读预演）"
    )
    parser.add_argument("--event-id", required=True, help="稳定事件号，如 QH-CAP-20261119")
    parser.add_argument(
        "--new-principal",
        required=True,
        help="新增实缴本金（如 100000.00）",
    )
    parser.add_argument(
        "--reinvested-withdrawn",
        default="0.00",
        help="历史已提现利润返投金额（如 6000.00）",
    )
    parser.add_argument("--note", required=True, help="必填操作备注")
    parser.add_argument("--account-id", default=None, help="默认自动从配置带出")
    parser.add_argument("--session-id", type=int, default=None, help="默认自动发现唯一 active 会话")
    parser.add_argument("--group-id", type=int, default=None, help="默认自动从会话带出并核验")
    parser.add_argument("--effective-date", default=None, help="YYYY-MM-DD，默认当天 CST")
    parser.add_argument("--max-positions", type=int, default=None)
    parser.add_argument(
        "--max-position-pct",
        default=None,
        help="单票比例 (0, 1] 或 'none'/'unlimited' 表示取消上限",
    )
    parser.add_argument("--cooldown-days", type=int, default=None)
    parser.add_argument(
        "--reserve-cash-pct",
        default=None,
        help="策略现金预留 [0, 1] 或 'none' 表示不额外留现金",
    )
    parser.add_argument("--initial-size-fraction", type=float, default=None)
    parser.add_argument(
        "--open-window-budget-enabled",
        choices=("true", "false", "clear"),
        default=None,
        help="是否启用开盘早段单票累计新增预算（true / false / clear）",
    )
    parser.add_argument(
        "--open-window-budget-end-time",
        default="10:00",
        help="早段分笔截止时间（上海时间 HH:MM，默认 10:00）",
    )
    parser.add_argument(
        "--open-window-budget-divisor",
        type=int,
        default=None,
        help="早段分笔份数（如 5 表示单票最多使用早段可交易现金基数的 1/5）",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="实际提交写入（不传此开关时默认 --dry-run 只读预演）",
    )
    parser.add_argument(
        "--allow-during-market-hours",
        action="store_true",
        help="仅受控测试用：放宽交易时段拦截",
    )
    args = parser.parse_args(argv)

    ow_budget_val: Any = _UNSET
    if args.open_window_budget_enabled == "clear":
        ow_budget_val = None
    elif args.open_window_budget_enabled in {"true", "false"}:
        ow_budget_val = {
            "enabled": args.open_window_budget_enabled == "true",
            "end_time": args.open_window_budget_end_time,
            **(
                {"divisor": int(args.open_window_budget_divisor)}
                if args.open_window_budget_divisor is not None
                else {}
            ),
        }

    updates = GroupParamUpdates(
        max_positions=_UNSET if args.max_positions is None else args.max_positions,
        max_position_pct=(
            _UNSET
            if args.max_position_pct is None
            else _parse_optional_float_or_none(args.max_position_pct)
        ),
        cooldown_days=_UNSET if args.cooldown_days is None else args.cooldown_days,
        reserve_cash_pct=(
            _UNSET
            if args.reserve_cash_pct is None
            else _parse_optional_float_or_none(args.reserve_cash_pct)
        ),
        initial_size_fraction=(
            _UNSET
            if args.initial_size_fraction is None
            else args.initial_size_fraction
        ),
        open_window_buy_budget=ow_budget_val,
    )

    from app.db.engine import SessionLocal

    db = SessionLocal()
    try:
        req = CapitalReconcileRequest(
            event_id=args.event_id,
            new_principal_amount=args.new_principal,
            reinvested_withdrawn_amount=args.reinvested_withdrawn,
            note=args.note,
            account_id=args.account_id,
            session_id=args.session_id,
            group_id=args.group_id,
            effective_date=args.effective_date,
            group_param_updates=None if updates.is_empty() else updates,
            dry_run=not args.apply,
            allow_during_market_hours=bool(args.allow_during_market_hours),
        )
        result = reconcile_external_capital_and_params(db, req)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except SweepError as exc:
        print(
            json.dumps(
                {"ok": False, "status_code": exc.status_code, "error": exc.message},
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
