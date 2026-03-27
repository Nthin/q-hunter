from __future__ import annotations

from datetime import datetime

from sqlalchemy import select

from app.db.base import SessionLocal
from app.db.models import (
    ExecutionControlActionLog,
    ExecutionAccount,
    ExecutionFill,
    ExecutionIntent,
    ExecutionOrder,
    ExecutionPosition,
    FinalDecision,
    ManualReviewTask,
    OrchestrationRun,
    EXECUTION_INTENT_STATUS_BLOCKED,
    EXECUTION_INTENT_STATUS_EXECUTED,
    EXECUTION_INTENT_STATUS_PLANNED,
    EXECUTION_INTENT_STATUS_ROUTE_PENDING,
    EXECUTION_ROUTE_FUTURE_LIVE,
    EXECUTION_ROUTE_PAPER,
    EXECUTION_ROUTE_SIMULATOR,
)
from app.schemas.execution import ExecutionIntentRead, ExecutionOrderRead
from app.schemas.execution import OrderPlanStepPayload
from app.services.execution_control_service import ExecutionControlService
from app.services.execution_intent_service import ExecutionIntentService
from app.services.order_plan_service import OrderPlanService


class ExecutionOrchestratorService:
    def __init__(self) -> None:
        self._control_service = ExecutionControlService()
        self._intent_service = ExecutionIntentService()
        self._plan_service = OrderPlanService()

    def _run_for_orchestration_core(
        self,
        *,
        orchestration_run_id: int,
        route_target_override: str | None = None,
        action_source: str,
        check_existing_intent: bool = False,
    ) -> dict[str, object]:
        with SessionLocal() as session:
            final_decision = session.execute(
                select(FinalDecision)
                .where(FinalDecision.orchestration_run_id == orchestration_run_id)
                .order_by(FinalDecision.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            if final_decision is None:
                return {"intent": None, "created": False}

            if check_existing_intent:
                existing_intent = session.execute(
                    select(ExecutionIntent)
                    .where(ExecutionIntent.orchestration_run_id == orchestration_run_id)
                    .order_by(ExecutionIntent.id.desc())
                    .limit(1)
                ).scalar_one_or_none()
                if existing_intent is not None:
                    return {"intent": existing_intent, "created": False}

            if final_decision.required_manual_review:
                manual_task = session.execute(
                    select(ManualReviewTask)
                    .where(ManualReviewTask.final_decision_id == final_decision.id)
                    .limit(1)
                ).scalar_one_or_none()
                if manual_task is None or manual_task.task_status != "approved":
                    self._control_service.record_action(
                        session=session,
                        orchestration_run_id=final_decision.orchestration_run_id,
                        action="manual_review_gate_blocked",
                        action_status="blocked",
                        reason="required_manual_review=true 且审核未批准，不创建 ExecutionIntent",
                        raw_payload={
                            "final_decision_id": final_decision.id,
                            "required_manual_review": final_decision.required_manual_review,
                        },
                    )
                    session.commit()
                    return {"intent": None, "created": False}

            route_target = route_target_override or _route_selector(final_decision)
            control_flags = self._control_service.resolve_flags(
                session=session,
                scope_level=final_decision.scope_level,
                scope_key=final_decision.scope_key,
                apply_scope="execution",
            )

            intent = self._intent_service.create_intent_from_final_decision(
                session=session,
                final_decision=final_decision,
                route_target=route_target,
                control_flags=control_flags,
            )
            if intent is None:
                return {"intent": None, "created": False}

            if intent.intent_status == EXECUTION_INTENT_STATUS_BLOCKED:
                reason = "manual review gate 或 control rule 阻断执行"
                if intent.route_target == EXECUTION_ROUTE_FUTURE_LIVE:
                    reason = "future_live 路由当前仅预留，不在 Task 4 执行。"
                self._control_service.record_action(
                    session=session,
                    orchestration_run_id=intent.orchestration_run_id,
                    action="execution_blocked",
                    action_status="blocked",
                    reason=reason,
                    raw_payload={
                        "intent_id": intent.id,
                        "control_flags": dict(intent.control_flags_json or {}),
                        "route_target": intent.route_target,
                    },
                )
                session.commit()
                session.refresh(intent)
                return {"intent": intent, "created": True}

            steps = self._plan_service.build_steps(intent=intent)
            intent.intent_status = EXECUTION_INTENT_STATUS_PLANNED
            self._persist_order_steps(session=session, intent=intent, steps=steps)

            if intent.route_target == EXECUTION_ROUTE_SIMULATOR:
                # Task 4 仅保留 simulator 路由字段与占位，不真正提交 simulator。
                intent.intent_status = EXECUTION_INTENT_STATUS_ROUTE_PENDING
                self._control_service.record_action(
                    session=session,
                    orchestration_run_id=intent.orchestration_run_id,
                    action="simulator_route_deferred",
                    action_status="pending",
                    reason="Task 4 保留 simulator 占位，不执行提交",
                    raw_payload={"intent_id": intent.id},
                )
            elif intent.route_target == EXECUTION_ROUTE_FUTURE_LIVE:
                intent.intent_status = EXECUTION_INTENT_STATUS_ROUTE_PENDING
                self._control_service.record_action(
                    session=session,
                    orchestration_run_id=intent.orchestration_run_id,
                    action="future_live_route_reserved",
                    action_status="pending",
                    reason="Task 4 保留 future_live 路由，不执行提交",
                    raw_payload={"intent_id": intent.id},
                )
            else:
                self._execute_paper(session=session, intent=intent, steps=steps)

            session.commit()
            session.refresh(intent)
            return {"intent": intent, "created": True}

    def run_for_orchestration(self, *, orchestration_run_id: int) -> ExecutionIntent | None:
        result = self._run_for_orchestration_core(
            orchestration_run_id=orchestration_run_id,
            action_source="execution_orchestrator_service.run_for_orchestration",
            check_existing_intent=False,
        )
        intent = result.get("intent")
        return intent if isinstance(intent, ExecutionIntent) else None

    def run_realtime_paper_for_orchestration(
        self, *, orchestration_run_id: int
    ) -> dict[str, object]:
        return self._run_for_orchestration_core(
            orchestration_run_id=orchestration_run_id,
            route_target_override=EXECUTION_ROUTE_PAPER,
            action_source="execution_orchestrator_service.run_realtime_paper_for_orchestration",
            check_existing_intent=True,
        )

    def list_control_action_logs(
        self,
        *,
        orchestration_run_id: int,
    ) -> list[ExecutionControlActionLog]:
        with SessionLocal() as session:
            return list(
                session.execute(
                    select(ExecutionControlActionLog)
                    .where(
                        ExecutionControlActionLog.orchestration_run_id
                        == orchestration_run_id
                    )
                    .order_by(
                        ExecutionControlActionLog.created_at.asc(),
                        ExecutionControlActionLog.id.asc(),
                    )
                )
                .scalars()
                .all()
            )

    def list_intents(self, *, limit: int = 200, offset: int = 0) -> list[ExecutionIntent]:
        with SessionLocal() as session:
            return list(
                session.execute(
                    select(ExecutionIntent)
                    .order_by(ExecutionIntent.created_at.desc(), ExecutionIntent.id.desc())
                    .offset(offset)
                    .limit(limit)
                )
                .scalars()
                    .all()
            )

    def get_intent(self, *, intent_id: int) -> ExecutionIntent | None:
        with SessionLocal() as session:
            return session.get(ExecutionIntent, intent_id)

    def list_orders(self, *, limit: int = 500, offset: int = 0) -> list[ExecutionOrder]:
        with SessionLocal() as session:
            return list(
                session.execute(
                    select(ExecutionOrder)
                    .order_by(ExecutionOrder.created_at.desc(), ExecutionOrder.id.desc())
                    .offset(offset)
                    .limit(limit)
                )
                .scalars()
                .all()
            )

    def get_order(self, *, order_id: int) -> ExecutionOrder | None:
        with SessionLocal() as session:
            return session.get(ExecutionOrder, order_id)

    def maybe_run_for_orchestration(self, *, orchestration_run_id: int) -> ExecutionIntent | None:
        with SessionLocal() as session:
            existing = session.execute(
                select(ExecutionIntent)
                .where(ExecutionIntent.orchestration_run_id == orchestration_run_id)
                .order_by(ExecutionIntent.id.desc())
                .limit(1)
            ).scalar_one_or_none()
        if existing is not None:
            return existing
        return self.run_for_orchestration(orchestration_run_id=orchestration_run_id)

    def get_event_execution_bundle(self, *, event_id: int) -> dict | None:
        run = self._get_latest_run_for_event(event_id=event_id)
        if run is None:
            return None
        run_id = run.id

        with SessionLocal() as session:

            intent = session.execute(
                select(ExecutionIntent)
                .where(ExecutionIntent.orchestration_run_id == run_id)
                .order_by(ExecutionIntent.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            final_decision = session.execute(
                select(FinalDecision)
                .where(FinalDecision.orchestration_run_id == run_id)
                .order_by(FinalDecision.id.desc())
                .limit(1)
            ).scalar_one_or_none()

            if intent is None:
                logs = self.list_control_action_logs(orchestration_run_id=run_id)
                return {
                    "orchestration_run": run,
                    "final_decision": final_decision,
                    "intent": None,
                    "orders": [],
                    "fills": [],
                    "logs": logs,
                }

            orders = (
                session.execute(
                    select(ExecutionOrder)
                    .where(ExecutionOrder.execution_intent_id == intent.id)
                    .order_by(ExecutionOrder.step_index.asc(), ExecutionOrder.id.asc())
                )
                .scalars()
                .all()
            )
            fills = (
                session.execute(
                    select(ExecutionFill)
                    .where(ExecutionFill.execution_intent_id == intent.id)
                    .order_by(ExecutionFill.fill_ts.asc(), ExecutionFill.id.asc())
                )
                .scalars()
                .all()
            )
            return {
                "orchestration_run": run,
                "final_decision": final_decision,
                "intent": intent,
                "orders": orders,
                "fills": fills,
                "logs": [],
            }

    @staticmethod
    def _get_latest_run_for_event(*, event_id: int) -> OrchestrationRun | None:
        with SessionLocal() as session:
            return session.execute(
                select(OrchestrationRun)
                .where(OrchestrationRun.event_id == event_id)
                .order_by(OrchestrationRun.id.desc())
                .limit(1)
            ).scalar_one_or_none()

    @staticmethod
    def _persist_order_steps(
        *,
        session,
        intent: ExecutionIntent,
        steps: list[OrderPlanStepPayload],
    ) -> None:
        for step in steps:
            if step.step_kind == "control_action":
                continue
            initial_status = "pending_new"
            if step.step_kind == "wait_until":
                initial_status = "pending_trigger"
            session.add(
                ExecutionOrder(
                    execution_intent_id=intent.id,
                    orchestration_run_id=intent.orchestration_run_id,
                    route_target=intent.route_target,
                    order_status=initial_status,
                    order_side=step.order_side,
                    order_type=step.order_type,
                    symbol=step.symbol,
                    requested_quantity=step.quantity,
                    filled_quantity=0,
                    limit_price=step.limit_price,
                    step_kind=step.step_kind,
                    step_index=step.step_index,
                    note=step.note,
                    raw_payload_json=step.model_dump(mode="json"),
                )
            )
        session.flush()

    def _execute_paper(
        self,
        *,
        session,
        intent: ExecutionIntent,
        steps: list[OrderPlanStepPayload],
    ) -> None:
        account = self._ensure_paper_account(session=session)
        position = self._ensure_paper_position(
            session=session,
            symbol=intent.symbol,
            account_key=account.account_key,
        )

        orders = (
            session.execute(
                select(ExecutionOrder)
                .where(ExecutionOrder.execution_intent_id == intent.id)
                .order_by(ExecutionOrder.step_index.asc(), ExecutionOrder.id.asc())
            )
            .scalars()
            .all()
        )

        last_price = float((intent.risk_limits_json or {}).get("mark_price") or 10.0)
        terminal_statuses = {"filled", "cancelled", "rejected", "expired"}
        orders_by_step_index = {int(item.step_index): item for item in orders}

        for order in orders:
            step_kind = str(order.step_kind or "").lower()

            if step_kind == "wait_until":
                order.order_status = "triggered"
                order.note = _append_note(order.note, "wait_until 条件已满足")
                continue

            if step_kind == "cancel_order":
                target_order = self._resolve_target_order(
                    order=order,
                    orders_by_step_index=orders_by_step_index,
                )
                if target_order is None:
                    order.order_status = "cancelled"
                    order.note = _append_note(order.note, "cancel_order 未找到目标订单")
                    continue

                if target_order.order_status in terminal_statuses:
                    order.order_status = "rejected"
                    order.note = _append_note(
                        order.note,
                        f"cancel_order 失败，目标订单已终态: {target_order.order_status}",
                    )
                    continue

                target_order.order_status = "cancelled"
                target_order.note = _append_note(
                    target_order.note,
                    f"被 cancel_order(step={order.step_index}) 取消",
                )
                order.order_status = "cancelled"
                raw_payload = dict(order.raw_payload_json or {})
                raw_payload["cancelled_order_id"] = target_order.id
                order.raw_payload_json = raw_payload
                continue

            if step_kind == "replace_order":
                target_order = self._resolve_target_order(
                    order=order,
                    orders_by_step_index=orders_by_step_index,
                )
                if target_order is not None:
                    if target_order.order_status == "filled":
                        order.order_status = "rejected"
                        order.note = _append_note(
                            order.note,
                            "replace_order 失败，目标订单已成交",
                        )
                        continue
                    if target_order.order_status not in terminal_statuses:
                        target_order.order_status = "cancelled"
                        target_order.note = _append_note(
                            target_order.note,
                            f"被 replace_order(step={order.step_index}) 替换取消",
                        )

                replace_with = self._extract_replace_with(order=order)
                if replace_with:
                    order.order_side = str(replace_with.get("order_side") or order.order_side)
                    order.order_type = str(replace_with.get("order_type") or order.order_type)
                    order.requested_quantity = _safe_int(
                        replace_with.get("quantity"),
                        default=order.requested_quantity,
                    )
                    order.limit_price = _safe_float_or_none(
                        replace_with.get("limit_price"),
                        default=order.limit_price,
                    )

                raw_payload = dict(order.raw_payload_json or {})
                raw_payload["replace_from_order_id"] = (
                    target_order.id if target_order is not None else None
                )
                raw_payload["replace_applied"] = True
                order.raw_payload_json = raw_payload
                order.note = _append_note(order.note, "replace_order 已应用替代参数")

            if order.order_status in terminal_statuses:
                continue

            self._execute_paper_order(
                session=session,
                intent=intent,
                order=order,
                account=account,
                position=position,
                last_price=last_price,
            )

        aggregated_market_value = session.execute(
            select(ExecutionPosition)
            .where(
                ExecutionPosition.route_target == account.route_target,
                ExecutionPosition.account_key == account.account_key,
            )
            .order_by(ExecutionPosition.id.asc())
        ).scalars().all()
        account.available_cash = account.cash
        account.market_value = round(
            sum(float(item.market_value or 0.0) for item in aggregated_market_value),
            2,
        )
        account.unrealized_pnl = round(
            sum(
                (float(item.mark_price or 0.0) - float(item.avg_cost or 0.0))
                * int(item.quantity or 0)
                for item in aggregated_market_value
            ),
            2,
        )
        account.total_equity = round(account.cash + account.market_value, 2)
        account.raw_payload_json = {
            "symbol": intent.symbol,
            "position_qty": position.quantity,
            "last_mark_price": position.mark_price,
            "aggregated_symbol_count": len(aggregated_market_value),
        }
        position.raw_payload_json = {
            "execution_intent_id": intent.id,
            "orchestration_run_id": intent.orchestration_run_id,
        }
        intent.intent_status = EXECUTION_INTENT_STATUS_EXECUTED
        intent.submitted_at = datetime.utcnow()

    @staticmethod
    def _resolve_target_order(
        *,
        order: ExecutionOrder,
        orders_by_step_index: dict[int, ExecutionOrder],
    ) -> ExecutionOrder | None:
        raw_payload = dict(order.raw_payload_json or {})
        payload = raw_payload.get("payload")
        target_step_index: int | None = None
        if isinstance(payload, dict):
            raw_target = payload.get("target_step_index")
            if isinstance(raw_target, int):
                target_step_index = raw_target
            elif isinstance(raw_target, str) and raw_target.isdigit():
                target_step_index = int(raw_target)
        if target_step_index is None:
            target_step_index = int(order.step_index) - 1
        return orders_by_step_index.get(target_step_index)

    @staticmethod
    def _extract_replace_with(*, order: ExecutionOrder) -> dict:
        raw_payload = dict(order.raw_payload_json or {})
        payload = raw_payload.get("payload")
        if not isinstance(payload, dict):
            return {}
        replace_with = payload.get("replace_with")
        if not isinstance(replace_with, dict):
            return {}
        return replace_with

    @staticmethod
    def _execute_paper_order(
        *,
        session,
        intent: ExecutionIntent,
        order: ExecutionOrder,
        account: ExecutionAccount,
        position: ExecutionPosition,
        last_price: float,
    ) -> None:
        requested = max(int(order.requested_quantity or 0), 0)
        if requested <= 0:
            order.order_status = "cancelled"
            order.note = _append_note(order.note, "quantity=0")
            return

        fill_price = float(order.limit_price or last_price)
        fill_qty = requested
        order.filled_quantity = fill_qty
        order.order_status = "filled"

        if order.order_side == "BUY":
            notional = fill_price * fill_qty
            account.cash = round(account.cash - notional, 2)
            position.quantity += fill_qty
            position.sellable_quantity += fill_qty
            position.avg_cost = _weighted_avg_cost(
                prev_qty=position.quantity - fill_qty,
                prev_cost=position.avg_cost,
                fill_qty=fill_qty,
                fill_price=fill_price,
            )
        elif order.order_side == "SELL":
            executable = min(position.sellable_quantity, fill_qty)
            if executable <= 0:
                order.filled_quantity = 0
                order.order_status = "rejected"
                return
            order.filled_quantity = executable
            notional = fill_price * executable
            account.cash = round(account.cash + notional, 2)
            position.quantity -= executable
            position.sellable_quantity -= executable

        position.mark_price = fill_price
        position.market_value = round(position.quantity * fill_price, 2)

        session.add(
            ExecutionFill(
                execution_order_id=order.id,
                execution_intent_id=intent.id,
                orchestration_run_id=intent.orchestration_run_id,
                symbol=order.symbol,
                fill_quantity=order.filled_quantity,
                fill_price=fill_price,
                fill_side=order.order_side,
                fill_ts=datetime.utcnow(),
                raw_payload_json={
                    "route_target": intent.route_target,
                    "step_kind": order.step_kind,
                },
            )
        )

    @staticmethod
    def _ensure_paper_account(*, session) -> ExecutionAccount:
        row = session.execute(
            select(ExecutionAccount).where(
                ExecutionAccount.route_target == EXECUTION_ROUTE_PAPER,
                ExecutionAccount.account_key == "paper-default",
            )
        ).scalar_one_or_none()
        if row is None:
            row = ExecutionAccount(
                route_target=EXECUTION_ROUTE_PAPER,
                account_key="paper-default",
                cash=100_000.0,
                available_cash=100_000.0,
                market_value=0.0,
                total_equity=100_000.0,
            )
            session.add(row)
            session.flush()
        return row

    @staticmethod
    def _ensure_paper_position(
        *,
        session,
        symbol: str,
        account_key: str,
    ) -> ExecutionPosition:
        row = session.execute(
            select(ExecutionPosition).where(
                ExecutionPosition.route_target == EXECUTION_ROUTE_PAPER,
                ExecutionPosition.account_key == account_key,
                ExecutionPosition.symbol == symbol,
            )
        ).scalar_one_or_none()
        if row is None:
            row = ExecutionPosition(
                route_target=EXECUTION_ROUTE_PAPER,
                account_key=account_key,
                symbol=symbol,
                quantity=0,
                sellable_quantity=0,
                avg_cost=None,
                mark_price=None,
                market_value=0.0,
            )
            session.add(row)
            session.flush()
        return row


def _route_selector(final_decision: FinalDecision) -> str:
    route = (final_decision.route_candidate or "").strip().lower()
    if route in {
        EXECUTION_ROUTE_PAPER,
        EXECUTION_ROUTE_SIMULATOR,
        EXECUTION_ROUTE_FUTURE_LIVE,
    }:
        return route
    return EXECUTION_ROUTE_PAPER


def _weighted_avg_cost(
    *,
    prev_qty: int,
    prev_cost: float | None,
    fill_qty: int,
    fill_price: float,
) -> float:
    prev_qty = max(int(prev_qty), 0)
    fill_qty = max(int(fill_qty), 0)
    if fill_qty <= 0:
        return float(prev_cost or 0.0)
    prev_cost_value = float(prev_cost or 0.0)
    total_qty = prev_qty + fill_qty
    if total_qty <= 0:
        return 0.0
    total_notional = prev_qty * prev_cost_value + fill_qty * fill_price
    return round(total_notional / total_qty, 6)


def _append_note(existing: str | None, message: str) -> str:
    if not existing:
        return message
    if message in existing:
        return existing
    return f"{existing}; {message}"


def _safe_int(value, *, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _safe_float_or_none(value, *, default: float | None) -> float | None:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def maybe_trigger_execution_for_orchestration_run(
    *,
    orchestration_run: OrchestrationRun,
) -> ExecutionIntent | None:
    if orchestration_run.run_status not in {"decided", "awaiting_manual_review"}:
        return None
    return ExecutionOrchestratorService().run_for_orchestration(
        orchestration_run_id=orchestration_run.id
    )


def get_event_execution_bundle(*, event_id: int) -> dict | None:
    return ExecutionOrchestratorService().get_event_execution_bundle(event_id=event_id)


def to_execution_intent_read(intent: ExecutionIntent) -> ExecutionIntentRead:
    return ExecutionIntentRead(
        id=intent.id,
        orchestration_run_id=intent.orchestration_run_id,
        final_decision_id=intent.final_decision_id,
        manual_review_task_id=intent.manual_review_task_id,
        route_target=intent.route_target,
        intent_status=intent.intent_status,
        decision_action=intent.decision_action,
        symbol=intent.symbol,
        scope_level=intent.scope_level,
        scope_key=intent.scope_key,
        required_manual_review=intent.required_manual_review,
        risk_limits_json=dict(intent.risk_limits_json or {}),
        control_flags_json=dict(intent.control_flags_json or {}),
        idempotency_key=intent.idempotency_key,
        rationale=intent.rationale,
        submitted_at=intent.submitted_at,
        created_at=intent.created_at,
        updated_at=intent.updated_at,
    )


def to_execution_order_read(order: ExecutionOrder) -> ExecutionOrderRead:
    return ExecutionOrderRead(
        id=order.id,
        execution_intent_id=order.execution_intent_id,
        orchestration_run_id=order.orchestration_run_id,
        route_target=order.route_target,
        order_status=order.order_status,
        order_side=order.order_side,
        order_type=order.order_type,
        symbol=order.symbol,
        requested_quantity=order.requested_quantity,
        filled_quantity=order.filled_quantity,
        limit_price=order.limit_price,
        step_kind=order.step_kind,
        step_index=order.step_index,
        note=order.note,
        raw_payload_json=dict(order.raw_payload_json or {}),
        created_at=order.created_at,
        updated_at=order.updated_at,
    )
