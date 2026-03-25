from __future__ import annotations

import hashlib

from sqlalchemy import select

from app.db.models import (
    ExecutionIntent,
    FinalDecision,
    ManualReviewTask,
    EXECUTION_INTENT_STATUS_BLOCKED,
    EXECUTION_INTENT_STATUS_PENDING,
    EXECUTION_ROUTE_FUTURE_LIVE,
    MANUAL_REVIEW_TASK_STATUS_APPROVED,
    EXECUTION_ROUTE_PAPER,
    EXECUTION_ROUTE_SIMULATOR,
)


class ExecutionIntentService:
    def create_intent_from_final_decision(
        self,
        *,
        session,
        final_decision: FinalDecision,
        route_target: str,
        control_flags: dict,
    ) -> ExecutionIntent | None:
        manual_task_id = self._extract_manual_task_id(final_decision=final_decision)
        if final_decision.required_manual_review:
            manual_task = session.execute(
                select(ManualReviewTask)
                .where(ManualReviewTask.final_decision_id == final_decision.id)
                .order_by(ManualReviewTask.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            if (
                manual_task is None
                or manual_task.task_status != MANUAL_REVIEW_TASK_STATUS_APPROVED
            ):
                return None
            manual_task_id = manual_task.id

        route = route_target or final_decision.route_candidate or EXECUTION_ROUTE_PAPER
        if control_flags.get("mode_override"):
            route = str(control_flags["mode_override"])

        if route not in {
            EXECUTION_ROUTE_PAPER,
            EXECUTION_ROUTE_SIMULATOR,
            EXECUTION_ROUTE_FUTURE_LIVE,
        }:
            route = EXECUTION_ROUTE_PAPER

        status = EXECUTION_INTENT_STATUS_PENDING
        if control_flags.get("freeze_scope") or control_flags.get("observe_only"):
            status = EXECUTION_INTENT_STATUS_BLOCKED
        if control_flags.get("manual_only"):
            status = EXECUTION_INTENT_STATUS_BLOCKED

        idempotency_key = self._build_idempotency_key(
            final_decision=final_decision,
            route_target=route,
            control_flags=control_flags,
        )
        existing = session.execute(
            select(ExecutionIntent).where(ExecutionIntent.idempotency_key == idempotency_key)
        ).scalar_one_or_none()
        if existing is not None:
            return existing

        intent = ExecutionIntent(
            orchestration_run_id=final_decision.orchestration_run_id,
            final_decision_id=final_decision.id,
            manual_review_task_id=manual_task_id,
            route_target=route,
            intent_status=status,
            decision_action=final_decision.decision_action,
            symbol=_extract_symbol(final_decision),
            scope_level=final_decision.scope_level,
            scope_key=final_decision.scope_key,
            required_manual_review=final_decision.required_manual_review,
            risk_limits_json={
                **dict(final_decision.applied_constraints_json or {}),
                "event_id": self._extract_event_id(final_decision=final_decision),
            },
            control_flags_json=dict(control_flags),
            idempotency_key=idempotency_key,
            rationale=final_decision.rationale,
            submitted_at=None,
        )
        session.add(intent)
        session.flush()
        return intent

    @staticmethod
    def _extract_manual_task_id(*, final_decision: FinalDecision) -> int | None:
        payload = dict(final_decision.raw_payload_json or {})
        value = payload.get("manual_review_task_id")
        if isinstance(value, int):
            return value
        return None

    @staticmethod
    def _extract_event_id(*, final_decision: FinalDecision) -> int | None:
        payload = dict(final_decision.raw_payload_json or {})
        value = payload.get("event_id")
        if isinstance(value, int):
            return value
        return None

    @staticmethod
    def _build_idempotency_key(
        *,
        final_decision: FinalDecision,
        route_target: str,
        control_flags: dict,
    ) -> str:
        base = (
            f"{final_decision.orchestration_run_id}:"
            f"{final_decision.id}:"
            f"{route_target}:"
            f"{final_decision.decision_action}:"
            f"{int(bool(control_flags.get('freeze_scope')))}:"
            f"{int(bool(control_flags.get('observe_only')))}:"
            f"{int(bool(control_flags.get('manual_only')))}"
        )
        return hashlib.sha1(base.encode("utf-8")).hexdigest()


def _extract_symbol(final_decision: FinalDecision) -> str:
    payload = dict(final_decision.raw_payload_json or {})
    symbol = payload.get("symbol")
    if isinstance(symbol, str) and symbol:
        return symbol
    scope = str(final_decision.scope_level or "").lower()
    if scope == "symbol":
        return final_decision.scope_key
    return final_decision.scope_key
