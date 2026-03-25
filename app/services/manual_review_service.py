from __future__ import annotations

from datetime import datetime

from sqlalchemy import select

from app.db.base import SessionLocal
from app.db.models import (
    FINAL_DECISION_STATUS_AWAITING_MANUAL_REVIEW,
    FINAL_DECISION_STATUS_APPROVED,
    FINAL_DECISION_STATUS_REJECTED,
    FinalDecision,
    ManualReviewTask,
    ManualReviewTaskAction,
    MANUAL_REVIEW_ACTION_APPROVE,
    MANUAL_REVIEW_ACTION_CANCEL,
    MANUAL_REVIEW_ACTION_COMMENT,
    MANUAL_REVIEW_ACTION_REJECT,
    MANUAL_REVIEW_TASK_STATUS_APPROVED,
    MANUAL_REVIEW_TASK_STATUS_CANCELLED,
    MANUAL_REVIEW_TASK_STATUS_PENDING,
    MANUAL_REVIEW_TASK_STATUS_REJECTED,
    OrchestrationRun,
    ORCHESTRATION_RUN_STATUS_AWAITING_MANUAL_REVIEW,
    ORCHESTRATION_RUN_STATUS_DECIDED,
)
from app.schemas.approval import (
    ManualReviewActionRead,
    ManualReviewActionWrite,
    ManualReviewTaskListResponse,
    ManualReviewTaskRead,
)
from app.services.execution_control_service import ExecutionControlService
from app.services.execution_orchestrator_service import ExecutionOrchestratorService


class ManualReviewActionError(Exception):
    pass


_TERMINAL_REVIEW_ACTIONS = {
    MANUAL_REVIEW_ACTION_APPROVE,
    MANUAL_REVIEW_ACTION_REJECT,
    MANUAL_REVIEW_ACTION_CANCEL,
}


class ManualReviewService:
    def __init__(self) -> None:
        self._execution_orchestrator_service = ExecutionOrchestratorService()
        self._execution_control_service = ExecutionControlService()

    def create_task_for_final_decision(
        self,
        *,
        session,
        final_decision: FinalDecision,
    ) -> ManualReviewTask | None:
        if not final_decision.required_manual_review:
            return None

        existing = session.execute(
            select(ManualReviewTask).where(
                ManualReviewTask.final_decision_id == final_decision.id,
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing

        task = ManualReviewTask(
            orchestration_run_id=final_decision.orchestration_run_id,
            final_decision_id=final_decision.id,
            task_status=MANUAL_REVIEW_TASK_STATUS_PENDING,
            required_manual_review=True,
            review_before_submit=final_decision.review_before_submit,
            review_scope_level=final_decision.scope_level,
            review_scope_key=final_decision.scope_key,
            reason=final_decision.reason,
            summary="等待人工审核",
            audit_timeline_json=[
                {
                    "ts": datetime.utcnow().isoformat(),
                    "event": "task_created",
                    "status": MANUAL_REVIEW_TASK_STATUS_PENDING,
                }
            ],
            raw_payload_json={
                "final_decision_status": final_decision.decision_status,
                "decision_action": final_decision.decision_action,
            },
        )
        session.add(task)
        session.flush()

        final_decision.decision_status = FINAL_DECISION_STATUS_AWAITING_MANUAL_REVIEW
        orchestration_run = session.get(OrchestrationRun, final_decision.orchestration_run_id)
        if orchestration_run is not None:
            orchestration_run.run_status = ORCHESTRATION_RUN_STATUS_AWAITING_MANUAL_REVIEW
            orchestration_run.summary = "final_decision 已生成，等待人工审核任务完成。"
        return task

    def list_tasks(self) -> ManualReviewTaskListResponse:
        with SessionLocal() as session:
            tasks = (
                session.execute(
                    select(ManualReviewTask)
                    .order_by(ManualReviewTask.created_at.desc(), ManualReviewTask.id.desc())
                )
                .scalars()
                .all()
            )
            items = [self._to_task_read(session=session, task=task) for task in tasks]
        return ManualReviewTaskListResponse(items=items, total=len(items))

    def get_task(self, *, task_id: int) -> ManualReviewTaskRead | None:
        with SessionLocal() as session:
            task = session.get(ManualReviewTask, task_id)
            if task is None:
                return None
            return self._to_task_read(session=session, task=task)

    def write_action(
        self,
        *,
        task_id: int,
        payload: ManualReviewActionWrite,
    ) -> ManualReviewTaskRead | None:
        with SessionLocal() as session:
            task = session.get(ManualReviewTask, task_id)
            if task is None:
                return None

            final_decision = session.get(FinalDecision, task.final_decision_id)
            if final_decision is None:
                return None

            if (
                payload.action in _TERMINAL_REVIEW_ACTIONS
                and task.task_status != MANUAL_REVIEW_TASK_STATUS_PENDING
            ):
                raise ManualReviewActionError(
                    "审核任务已是终态，不能再执行 approve/reject/cancel。"
                )

            action = ManualReviewTaskAction(
                orchestration_run_id=task.orchestration_run_id,
                manual_review_task_id=task.id,
                final_decision_id=task.final_decision_id,
                action=payload.action,
                action_status="applied",
                comment=payload.comment,
                actor_type=payload.actor_type,
                actor_ref=payload.actor_ref,
                metadata_json=dict(payload.metadata),
                raw_payload_json=payload.model_dump(),
            )
            session.add(action)
            session.flush()

            self._apply_action_state(
                session=session,
                task=task,
                final_decision=final_decision,
                payload=payload,
            )

            timeline = list(task.audit_timeline_json or [])
            timeline.append(
                {
                    "ts": datetime.utcnow().isoformat(),
                    "event": "action_applied",
                    "action": payload.action,
                    "status": task.task_status,
                    "actor": payload.actor_ref,
                }
            )
            task.audit_timeline_json = timeline

            should_trigger_execution = payload.action == MANUAL_REVIEW_ACTION_APPROVE

            session.commit()
            session.refresh(task)
            task_read = self._to_task_read(session=session, task=task)

            if should_trigger_execution and task.task_status == MANUAL_REVIEW_TASK_STATUS_APPROVED:
                try:
                    self._execution_orchestrator_service.maybe_run_for_orchestration(
                        orchestration_run_id=task.orchestration_run_id
                    )
                except Exception as exc:
                    with SessionLocal() as log_session:
                        self._execution_control_service.record_action(
                            session=log_session,
                            orchestration_run_id=task.orchestration_run_id,
                            action="execution_trigger_failed",
                            action_status="failed",
                            reason=str(exc),
                            raw_payload={
                                "source": "manual_review_service.write_action",
                                "manual_review_task_id": task.id,
                            },
                        )
                        log_session.commit()

            return task_read

    @staticmethod
    def _apply_action_state(
        *,
        session,
        task: ManualReviewTask,
        final_decision: FinalDecision,
        payload: ManualReviewActionWrite,
    ) -> None:
        action = payload.action
        if action == MANUAL_REVIEW_ACTION_APPROVE:
            task.task_status = MANUAL_REVIEW_TASK_STATUS_APPROVED
            task.reviewed_by = payload.actor_ref
            task.reviewed_at = datetime.utcnow()
            task.approval_comment = payload.comment
            final_decision.decision_status = FINAL_DECISION_STATUS_APPROVED
            orchestration_run = session.get(OrchestrationRun, task.orchestration_run_id)
            if orchestration_run is not None:
                orchestration_run.run_status = ORCHESTRATION_RUN_STATUS_DECIDED
            return

        if action == MANUAL_REVIEW_ACTION_REJECT:
            task.task_status = MANUAL_REVIEW_TASK_STATUS_REJECTED
            task.reviewed_by = payload.actor_ref
            task.reviewed_at = datetime.utcnow()
            task.approval_comment = payload.comment
            final_decision.decision_status = FINAL_DECISION_STATUS_REJECTED
            orchestration_run = session.get(OrchestrationRun, task.orchestration_run_id)
            if orchestration_run is not None:
                orchestration_run.run_status = ORCHESTRATION_RUN_STATUS_DECIDED
            return

        if action == MANUAL_REVIEW_ACTION_CANCEL:
            task.task_status = MANUAL_REVIEW_TASK_STATUS_CANCELLED
            task.reviewed_by = payload.actor_ref
            task.reviewed_at = datetime.utcnow()
            task.approval_comment = payload.comment
            final_decision.decision_status = FINAL_DECISION_STATUS_REJECTED
            orchestration_run = session.get(OrchestrationRun, task.orchestration_run_id)
            if orchestration_run is not None:
                orchestration_run.run_status = ORCHESTRATION_RUN_STATUS_DECIDED
            return

        if action == MANUAL_REVIEW_ACTION_COMMENT:
            if payload.comment:
                task.approval_comment = payload.comment

    @staticmethod
    def _to_task_read(*, session, task: ManualReviewTask) -> ManualReviewTaskRead:
        actions = (
            session.execute(
                select(ManualReviewTaskAction)
                .where(ManualReviewTaskAction.manual_review_task_id == task.id)
                .order_by(
                    ManualReviewTaskAction.created_at.asc(),
                    ManualReviewTaskAction.id.asc(),
                )
            )
            .scalars()
            .all()
        )
        return ManualReviewTaskRead(
            id=task.id,
            orchestration_run_id=task.orchestration_run_id,
            final_decision_id=task.final_decision_id,
            task_status=task.task_status,
            required_manual_review=task.required_manual_review,
            review_before_submit=task.review_before_submit,
            review_scope_level=task.review_scope_level,
            review_scope_key=task.review_scope_key,
            reason=task.reason,
            summary=task.summary,
            approval_comment=task.approval_comment,
            reviewed_by=task.reviewed_by,
            reviewed_at=task.reviewed_at,
            deadline_at=task.deadline_at,
            audit_timeline=list(task.audit_timeline_json or []),
            actions=[
                ManualReviewActionRead(
                    id=item.id,
                    orchestration_run_id=item.orchestration_run_id,
                    manual_review_task_id=item.manual_review_task_id,
                    final_decision_id=item.final_decision_id,
                    action=item.action,
                    action_status=item.action_status,
                    comment=item.comment,
                    actor_type=item.actor_type,
                    actor_ref=item.actor_ref,
                    metadata=dict(item.metadata_json or {}),
                    created_at=item.created_at,
                )
                for item in actions
            ],
            created_at=task.created_at,
            updated_at=task.updated_at,
        )
