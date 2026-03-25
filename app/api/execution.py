from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import select

from app.db.base import SessionLocal
from app.db.models import (
    ExecutionControlActionLog,
    ExecutionFill,
    ExecutionIntent,
    ExecutionOrder,
    FinalDecision,
    OrchestrationRun,
)
from app.schemas.execution import (
    EventExecutionBundleResponse,
    ExecutionControlActionLogRead,
    ExecutionControlRuleListResponse,
    ExecutionControlRuleRead,
    ExecutionControlRuleWrite,
    ExecutionFillRead,
    ExecutionIntentListResponse,
    ExecutionIntentRead,
    ExecutionOrderListResponse,
    ExecutionOrderRead,
    FinalDecisionSummaryRead,
    OrchestrationRunSummaryRead,
)
from app.services.execution_orchestrator_service import get_event_execution_bundle
from app.services.execution_control_service import ExecutionControlService
from app.services.execution_orchestrator_service import (
    ExecutionOrchestratorService,
    to_execution_intent_read,
    to_execution_order_read,
)

router = APIRouter(prefix="/execution", tags=["execution"])
_orchestrator_service = ExecutionOrchestratorService()
_control_service = ExecutionControlService()


@router.get("/intents", response_model=ExecutionIntentListResponse)
def list_execution_intents(
    limit: int = Query(default=200, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> ExecutionIntentListResponse:
    rows = _orchestrator_service.list_intents(limit=limit, offset=offset)
    return ExecutionIntentListResponse(
        items=[to_execution_intent_read(item) for item in rows],
        total=len(rows),
    )


@router.get("/intents/{intent_id}", response_model=ExecutionIntentRead)
def get_execution_intent(intent_id: int) -> ExecutionIntentRead:
    row = _orchestrator_service.get_intent(intent_id=intent_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Execution intent not found",
        )
    return to_execution_intent_read(row)


@router.get("/orders", response_model=ExecutionOrderListResponse)
def list_execution_orders(
    limit: int = Query(default=500, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> ExecutionOrderListResponse:
    rows = _orchestrator_service.list_orders(limit=limit, offset=offset)
    return ExecutionOrderListResponse(
        items=[to_execution_order_read(item) for item in rows],
        total=len(rows),
    )


@router.get("/orders/{order_id}", response_model=ExecutionOrderRead)
def get_execution_order(order_id: int) -> ExecutionOrderRead:
    row = _orchestrator_service.get_order(order_id=order_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Execution order not found",
        )
    return to_execution_order_read(row)


@router.get("/control-rules", response_model=ExecutionControlRuleListResponse)
def list_execution_control_rules() -> ExecutionControlRuleListResponse:
    rows = _control_service.list_rules()
    return ExecutionControlRuleListResponse(items=rows, total=len(rows))


@router.post("/control-rules", response_model=ExecutionControlRuleRead)
def create_execution_control_rule(
    payload: ExecutionControlRuleWrite,
) -> ExecutionControlRuleRead:
    return _control_service.create_or_update_rule(payload=payload)


def _to_execution_fill_read(fill: ExecutionFill) -> ExecutionFillRead:
    return ExecutionFillRead(
        id=fill.id,
        execution_order_id=fill.execution_order_id,
        execution_intent_id=fill.execution_intent_id,
        orchestration_run_id=fill.orchestration_run_id,
        symbol=fill.symbol,
        fill_quantity=fill.fill_quantity,
        fill_price=fill.fill_price,
        fill_side=fill.fill_side,
        fill_ts=fill.fill_ts,
        raw_payload_json=dict(fill.raw_payload_json or {}),
        created_at=fill.created_at,
        updated_at=fill.updated_at,
    )


def _to_execution_control_action_log_read(log: ExecutionControlActionLog) -> ExecutionControlActionLogRead:
    return ExecutionControlActionLogRead(
        id=log.id,
        orchestration_run_id=log.orchestration_run_id,
        rule_id=log.rule_id,
        action=log.action,
        action_status=log.action_status,
        reason=log.reason,
        raw_payload_json=dict(log.raw_payload_json or {}),
        created_at=log.created_at,
        updated_at=log.updated_at,
    )


def _build_execution_bundle_response(
    *,
    run: OrchestrationRun,
    final_decision: FinalDecision | None,
    intent: ExecutionIntent | None,
    orders: list[ExecutionOrder],
    fills: list[ExecutionFill],
) -> EventExecutionBundleResponse:
    logs = _orchestrator_service.list_control_action_logs(orchestration_run_id=run.id)
    return EventExecutionBundleResponse(
        orchestration_run=OrchestrationRunSummaryRead(
            id=run.id,
            event_id=run.event_id,
            trigger_source_type=run.trigger_source_type,
            symbol=run.symbol,
            scope_level=run.scope_level,
            scope_key=run.scope_key,
            run_mode=run.run_mode,
            run_status=run.run_status,
            reason=run.reason,
            summary=run.summary,
            started_at=run.started_at,
            updated_at=run.updated_at,
        ),
        final_decision=(
            None
            if final_decision is None
            else FinalDecisionSummaryRead(
                id=final_decision.id,
                orchestration_run_id=final_decision.orchestration_run_id,
                scope_level=final_decision.scope_level,
                scope_key=final_decision.scope_key,
                decision_action=final_decision.decision_action,
                decision_status=final_decision.decision_status,
                required_manual_review=final_decision.required_manual_review,
                review_before_submit=final_decision.review_before_submit,
                execution_mode=final_decision.execution_mode,
                route_candidate=final_decision.route_candidate,
                reason=final_decision.reason,
                summary=final_decision.summary,
                rationale=final_decision.rationale,
                created_at=final_decision.created_at,
            )
        ),
        intent=None if intent is None else to_execution_intent_read(intent),
        orders=[to_execution_order_read(item) for item in orders],
        fills=[_to_execution_fill_read(item) for item in fills],
        logs=[_to_execution_control_action_log_read(item) for item in logs],
    )


def _load_execution_bundle_by_run_id(
    *,
    run_id: int,
) -> tuple[OrchestrationRun, FinalDecision | None, ExecutionIntent | None, list[ExecutionOrder], list[ExecutionFill]] | None:
    with SessionLocal() as session:
        run = session.get(OrchestrationRun, run_id)
        if run is None:
            return None

        final_decision = session.execute(
            select(FinalDecision)
            .where(FinalDecision.orchestration_run_id == run.id)
            .order_by(FinalDecision.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        intent = session.execute(
            select(ExecutionIntent)
            .where(ExecutionIntent.orchestration_run_id == run.id)
            .order_by(ExecutionIntent.id.desc())
            .limit(1)
        ).scalar_one_or_none()

        if intent is None:
            return run, final_decision, None, [], []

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
        return run, final_decision, intent, list(orders), list(fills)


@router.get("/events/{event_id}/bundle", response_model=EventExecutionBundleResponse)
def get_event_execution_bundle_api(event_id: int) -> EventExecutionBundleResponse:
    bundle = get_event_execution_bundle(event_id=event_id)
    if bundle is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Execution bundle not found",
        )

    run = bundle["orchestration_run"]
    final_decision = bundle.get("final_decision")
    intent = bundle.get("intent")
    orders = bundle.get("orders") or []
    fills = bundle.get("fills") or []
    return _build_execution_bundle_response(
        run=run,
        final_decision=final_decision,
        intent=intent,
        orders=orders,
        fills=fills,
    )


@router.get("/runs/{run_id}/bundle", response_model=EventExecutionBundleResponse)
def get_run_execution_bundle_api(run_id: int) -> EventExecutionBundleResponse:
    payload = _load_execution_bundle_by_run_id(run_id=run_id)
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Execution bundle not found",
        )
    run, final_decision, intent, orders, fills = payload
    return _build_execution_bundle_response(
        run=run,
        final_decision=final_decision,
        intent=intent,
        orders=orders,
        fills=fills,
    )
