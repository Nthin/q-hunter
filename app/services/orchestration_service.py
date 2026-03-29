from __future__ import annotations

import hashlib
import json
from datetime import datetime
from dataclasses import dataclass
from typing import cast

from sqlalchemy import func, select

from app.core.config import settings
from app.db.base import SessionLocal
from app.db.models import (
    EventInstance,
    FinalDecision,
    GuardDecision,
    GuardEnvelope,
    IncomeDecision,
    ManualReviewTask,
    OrchestrationRun,
    ORCHESTRATION_RUN_STATUS_AWAITING_MANUAL_REVIEW,
    ORCHESTRATION_RUN_STATUS_DECIDED,
    ORCHESTRATION_RUN_STATUS_FAILED,
    ORCHESTRATION_RUN_STATUS_LEGACY_FALLBACK,
    ORCHESTRATION_RUN_STATUS_PENDING,
    StrategySpec,
    StrategyVersion,
    STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS,
    STRATEGY_RUNTIME_READINESS_READY,
)
from app.schemas.runtime import (
    FinalDecisionSchema,
    GuardDecisionSchema,
    GuardEnvelopeSchema,
    IncomeDecisionSchema,
    OrchestrationRunDetailResponse,
    OrchestrationRunListResponse,
    OrchestrationRunRead,
    RuntimeContext,
)
from app.schemas.signals import EventSignalResponse
from app.services.decision_engine_service import DecisionEngineService
from app.services.execution_control_service import ExecutionControlService
from app.services.execution_orchestrator_service import ExecutionOrchestratorService
from app.services.guard_engine_service import GuardEngineService
from app.services.income_engine_service import IncomeEngineService
from app.services.manual_review_service import ManualReviewService
from app.services.signal_service import build_signal_from_event_instance
from app.services.strategy_compiler_service import StrategyCompilerService
from app.services.strategy_registry_service import StrategyRegistryService
from app.services.strategy_service import StrategyService


@dataclass(slots=True)
class RealtimeAutoOrchestrationResult:
    detail: OrchestrationRunDetailResponse | None
    orchestration_created: bool
    execution_created: bool
    execution_intent_id: int | None
    execution_status: str | None
    downstream_failed: bool


class OrchestrationService:
    def __init__(
        self,
        *,
        registry_service: StrategyRegistryService | None = None,
        compiler_service: StrategyCompilerService | None = None,
        guard_engine_service: GuardEngineService | None = None,
        income_engine_service: IncomeEngineService | None = None,
        decision_engine_service: DecisionEngineService | None = None,
        manual_review_service: ManualReviewService | None = None,
        strategy_service: StrategyService | None = None,
    ) -> None:
        self._registry_service = registry_service or StrategyRegistryService()
        self._compiler_service = compiler_service or StrategyCompilerService()
        self._guard_engine_service = guard_engine_service or GuardEngineService()
        self._income_engine_service = income_engine_service or IncomeEngineService()
        self._decision_engine_service = decision_engine_service or DecisionEngineService()
        self._manual_review_service = manual_review_service or ManualReviewService()
        self._strategy_service = strategy_service or StrategyService()
        self._execution_orchestrator_service = ExecutionOrchestratorService()
        self._execution_control_service = ExecutionControlService()

    def run_from_event(
        self,
        *,
        event_id: int,
        trigger_source_type: str = "event",
        trigger_source_id: str | None = None,
        scope_level: str = "symbol",
        scope_key: str | None = None,
        portfolio_scope_id: str | None = None,
        account_scope_id: str | None = None,
    ) -> OrchestrationRunDetailResponse | None:
        result = self._run_from_event_core(
            event_id=event_id,
            trigger_source_type=trigger_source_type,
            trigger_source_id=trigger_source_id,
            scope_level=scope_level,
            scope_key=scope_key,
            portfolio_scope_id=portfolio_scope_id,
            account_scope_id=account_scope_id,
            auto_route_mode="legacy",
        )
        return cast(OrchestrationRunDetailResponse | None, result)

    def run_from_event_realtime_auto(
        self,
        *,
        event_id: int,
        trigger_source_type: str = "event",
        trigger_source_id: str | None = None,
        scope_level: str = "symbol",
        scope_key: str | None = None,
        portfolio_scope_id: str | None = None,
        account_scope_id: str | None = None,
    ) -> RealtimeAutoOrchestrationResult | None:
        result = self._run_from_event_core(
            event_id=event_id,
            trigger_source_type=trigger_source_type,
            trigger_source_id=trigger_source_id,
            scope_level=scope_level,
            scope_key=scope_key,
            portfolio_scope_id=portfolio_scope_id,
            account_scope_id=account_scope_id,
            auto_route_mode="realtime_paper_only",
            realtime_return_mode=True,
        )
        return cast(RealtimeAutoOrchestrationResult | None, result)

    def _run_from_event_core(
        self,
        *,
        event_id: int,
        trigger_source_type: str,
        trigger_source_id: str | None,
        scope_level: str,
        scope_key: str | None,
        portfolio_scope_id: str | None,
        account_scope_id: str | None,
        auto_route_mode: str,
        realtime_return_mode: bool = False,
    ) -> object | None:
        with SessionLocal() as session:
            event = session.get(EventInstance, event_id)
            if event is None:
                return None

            resolved_scope_key = scope_key or event.symbol
            signal = build_signal_from_event_instance(event)

            run = OrchestrationRun(
                event_id=event.id,
                trigger_source_type=trigger_source_type,
                trigger_source_id=trigger_source_id or str(event.id),
                portfolio_scope_id=portfolio_scope_id,
                account_scope_id=account_scope_id,
                symbol=event.symbol,
                event_type_code=event.event_type_code,
                scope_level=scope_level,
                scope_key=resolved_scope_key,
                run_mode="runtime",
                run_status=ORCHESTRATION_RUN_STATUS_PENDING,
                runtime_readiness=STRATEGY_RUNTIME_READINESS_READY,
                market_regime_tags=[event.event_type_code],
                strategy_priority=100,
                guard_priority=100,
                conflict_resolution_policy=STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS,
                started_at=datetime.utcnow(),
                reason="runtime 编排初始化",
                summary="runtime chain pending",
            )

            result_run_id: int | None = None
            try:
                session.add(run)
                session.flush()

                compiled_strategies = self._compile_runtime_strategies(
                    session=session,
                    event_type_code=event.event_type_code,
                    policy_hint=signal.policy_hint,
                )

                runtime_context = RuntimeContext(
                    orchestration_run_id=run.id,
                    event_id=event.id,
                    trigger_source_type=run.trigger_source_type,
                    trigger_source_id=run.trigger_source_id,
                    symbol=event.symbol,
                    event_type_code=event.event_type_code,
                    scope_level=run.scope_level,
                    scope_key=run.scope_key,
                    portfolio_scope_id=run.portfolio_scope_id,
                    account_scope_id=run.account_scope_id,
                    runtime_readiness=_resolve_runtime_readiness(compiled_strategies),
                    market_regime_tags=_resolve_market_regime_tags(
                        event_type_code=event.event_type_code,
                        compiled_strategies=compiled_strategies,
                    ),
                    strategy_priority=_resolve_strategy_priority(compiled_strategies),
                    guard_priority=_resolve_guard_priority(compiled_strategies),
                    conflict_resolution_policy=_resolve_conflict_policy(compiled_strategies),
                    risk_score=signal.risk_score,
                    algo_intensity_score=signal.algo_intensity_score,
                    toxicity_score=signal.toxicity_score,
                    policy_hint=signal.policy_hint,
                    signal=signal,
                    event_snapshot={
                        "event_id": event.id,
                        "event_type_code": event.event_type_code,
                        "symbol": event.symbol,
                        "severity": event.severity,
                        "weak_label_hit": event.weak_label_hit,
                    },
                    compiled_strategies=compiled_strategies,
                    metadata={"source": "orchestration_service"},
                )

                run.runtime_context_json = runtime_context.model_dump(mode="json")
                run.runtime_context_hash = _build_runtime_context_hash(runtime_context)
                run.runtime_readiness = runtime_context.runtime_readiness
                run.market_regime_tags = list(runtime_context.market_regime_tags)
                run.strategy_priority = runtime_context.strategy_priority
                run.guard_priority = runtime_context.guard_priority
                run.conflict_resolution_policy = runtime_context.conflict_resolution_policy

                if not settings.strategy_platform_runtime_enabled:
                    legacy_plan = self._strategy_service.build_plan(event=event, signal=signal)
                    run.run_status = ORCHESTRATION_RUN_STATUS_LEGACY_FALLBACK
                    run.reason = "runtime feature flag 关闭，回退旧 StrategyService。"
                    run.summary = "legacy strategy plan fallback"
                    run.raw_payload_json = {
                        "legacy_plan": legacy_plan.model_dump(),
                        "runtime_feature_enabled": False,
                    }
                    session.commit()
                    result_run_id = run.id
                else:
                    guard_decisions, guard_envelope = self._guard_engine_service.evaluate(
                        session=session,
                        runtime_context=runtime_context,
                    )
                    income_decisions = self._income_engine_service.evaluate(
                        session=session,
                        runtime_context=runtime_context,
                        guard_envelope=guard_envelope,
                    )

                    final_decision = self._decision_engine_service.decide(
                        session=session,
                        runtime_context=runtime_context,
                        guard_envelope=guard_envelope,
                        income_decisions=income_decisions,
                    )
                    final_decision.raw_payload_json = {
                        **dict(final_decision.raw_payload_json or {}),
                        "event_id": event.id,
                    }

                    manual_task = self._manual_review_service.create_task_for_final_decision(
                        session=session,
                        final_decision=final_decision,
                    )

                    run.raw_payload_json = {
                        "guard_decision_count": len(guard_decisions),
                        "income_decision_count": len(income_decisions),
                        "guard_envelope_id": guard_envelope.id,
                        "final_decision_id": final_decision.id,
                        "manual_review_task_id": manual_task.id if manual_task else None,
                    }
                    final_decision.raw_payload_json = {
                        **dict(final_decision.raw_payload_json or {}),
                        "manual_review_task_id": manual_task.id if manual_task else None,
                    }
                    run.run_status = (
                        ORCHESTRATION_RUN_STATUS_AWAITING_MANUAL_REVIEW
                        if manual_task is not None
                        else ORCHESTRATION_RUN_STATUS_DECIDED
                    )
                    run.reason = final_decision.reason
                    run.summary = final_decision.summary
                    run.ended_at = datetime.utcnow()
                    session.commit()
                    result_run_id = run.id
            except Exception as exc:
                session.rollback()

                failed_run = OrchestrationRun(
                    event_id=event.id,
                    trigger_source_type=trigger_source_type,
                    trigger_source_id=trigger_source_id or str(event.id),
                    portfolio_scope_id=portfolio_scope_id,
                    account_scope_id=account_scope_id,
                    symbol=event.symbol,
                    event_type_code=event.event_type_code,
                    scope_level=scope_level,
                    scope_key=resolved_scope_key,
                    run_mode="runtime",
                    run_status=ORCHESTRATION_RUN_STATUS_FAILED,
                    runtime_readiness=STRATEGY_RUNTIME_READINESS_READY,
                    market_regime_tags=[event.event_type_code],
                    strategy_priority=100,
                    guard_priority=100,
                    conflict_resolution_policy=STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS,
                    started_at=datetime.utcnow(),
                    ended_at=datetime.utcnow(),
                    reason=str(exc),
                    summary="runtime chain failed",
                    raw_payload_json={"error": str(exc)},
                )
                session.add(failed_run)
                session.commit()
                result_run_id = failed_run.id

            if result_run_id is None:
                return None

            detail = self.get_run_detail(run_id=result_run_id)
            if detail is None:
                raise RuntimeError(f"orchestration run not found: {result_run_id}")

            should_trigger_execution = (
                detail.manual_review_task_id is None
                and detail.final_decision is not None
                and detail.run.run_status == ORCHESTRATION_RUN_STATUS_DECIDED
            )
            execution_result: dict[str, object] | None = None
            if should_trigger_execution:
                try:
                    if auto_route_mode == "realtime_paper_only":
                        execution_result = self._execution_orchestrator_service.run_realtime_paper_for_orchestration(
                            orchestration_run_id=result_run_id
                        )
                    else:
                        self._execution_orchestrator_service.maybe_run_for_orchestration(
                            orchestration_run_id=result_run_id
                        )
                except Exception as exc:
                    with SessionLocal() as log_session:
                        self._execution_control_service.record_action(
                            session=log_session,
                            orchestration_run_id=result_run_id,
                            action="execution_trigger_failed",
                            action_status="failed",
                            reason=str(exc),
                            raw_payload={
                                "source": "orchestration_service.run_from_event",
                                "orchestration_run_id": result_run_id,
                            },
                        )
                        log_session.commit()
            if realtime_return_mode:
                execution_intent = None
                execution_created = False
                execution_intent_id = None
                execution_status = None
                downstream_failed = detail.run.run_status == ORCHESTRATION_RUN_STATUS_FAILED
                if isinstance(execution_result, dict):
                    execution_intent = execution_result.get("intent")
                    execution_created = bool(execution_result.get("created"))
                    if execution_intent is not None:
                        execution_intent_id = getattr(execution_intent, "id", None)
                        execution_status = getattr(execution_intent, "intent_status", None)
                    downstream_failed = downstream_failed or execution_intent is None or execution_status is None
                else:
                    downstream_failed = True
                return RealtimeAutoOrchestrationResult(
                    detail=detail,
                    orchestration_created=run.id == result_run_id,
                    execution_created=execution_created,
                    execution_intent_id=execution_intent_id,
                    execution_status=execution_status,
                    downstream_failed=downstream_failed,
                )

            return detail

    def list_runs(self, *, limit: int = 100, offset: int = 0) -> OrchestrationRunListResponse:
        with SessionLocal() as session:
            total = session.execute(
                select(func.count()).select_from(OrchestrationRun)
            ).scalar_one()
            runs = (
                session.execute(
                    select(OrchestrationRun)
                    .order_by(OrchestrationRun.started_at.desc(), OrchestrationRun.id.desc())
                    .offset(offset)
                    .limit(limit)
                )
                .scalars()
                .all()
            )
            return OrchestrationRunListResponse(
                items=[_to_orchestration_run_read(item) for item in runs],
                total=total,
            )

    def get_run_detail(self, *, run_id: int) -> OrchestrationRunDetailResponse | None:
        with SessionLocal() as session:
            run = session.get(OrchestrationRun, run_id)
            if run is None:
                return None
            return self._build_detail(session=session, run=run)

    def _build_detail(self, *, session, run: OrchestrationRun) -> OrchestrationRunDetailResponse:
        guard_decisions = (
            session.execute(
                select(GuardDecision)
                .where(GuardDecision.orchestration_run_id == run.id)
                .order_by(GuardDecision.id.asc())
            )
            .scalars()
            .all()
        )
        guard_envelope = session.execute(
            select(GuardEnvelope)
            .where(GuardEnvelope.orchestration_run_id == run.id)
            .order_by(GuardEnvelope.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        income_decisions = (
            session.execute(
                select(IncomeDecision)
                .where(IncomeDecision.orchestration_run_id == run.id)
                .order_by(IncomeDecision.id.asc())
            )
            .scalars()
            .all()
        )
        final_decision = session.execute(
            select(FinalDecision)
            .where(FinalDecision.orchestration_run_id == run.id)
            .order_by(FinalDecision.id.desc())
            .limit(1)
        ).scalar_one_or_none()

        manual_review_task_id = None
        if final_decision is not None:
            manual_review_task = session.execute(
                select(ManualReviewTask)
                .where(ManualReviewTask.final_decision_id == final_decision.id)
                .order_by(ManualReviewTask.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            if manual_review_task is not None:
                manual_review_task_id = manual_review_task.id

        runtime_context = _resolve_runtime_context_from_run(run)

        return OrchestrationRunDetailResponse(
            run=_to_orchestration_run_read(run),
            runtime_context=runtime_context,
            guard_decisions=[_to_guard_decision_schema(item) for item in guard_decisions],
            guard_envelope=_to_guard_envelope_schema(guard_envelope)
            if guard_envelope is not None
            else None,
            income_decisions=[_to_income_decision_schema(item) for item in income_decisions],
            final_decision=_to_final_decision_schema(final_decision)
            if final_decision is not None
            else None,
            manual_review_task_id=manual_review_task_id,
        )

    def _compile_runtime_strategies(
        self,
        *,
        session,
        event_type_code: str,
        policy_hint: str,
    ):
        rows = session.execute(
            select(StrategySpec, StrategyVersion)
            .join(StrategyVersion, StrategyVersion.spec_id == StrategySpec.id)
            .where(
                StrategySpec.enabled.is_(True),
                StrategySpec.is_builtin.is_(True),
                StrategyVersion.enabled.is_(True),
                StrategyVersion.is_active.is_(True),
                StrategySpec.event_type_code == event_type_code,
            )
            .order_by(
                StrategySpec.category.asc(),
                StrategySpec.strategy_priority.desc(),
                StrategyVersion.version_no.desc(),
                StrategySpec.id.asc(),
            )
        ).all()

        compiled_avoids = []
        compiled_income = None
        for spec, version in rows:
            if spec.event_type_code != event_type_code:
                continue
            if spec.policy_hint != policy_hint and spec.category != "avoid":
                continue
            compile_inputs = self._registry_service.get_compile_inputs(version_id=version.id)
            parameter_set, data_requirements, extension_bindings = compile_inputs
            compiled_strategy = self._compiler_service.compile_strategy(
                spec=spec,
                version=version,
                parameter_set=parameter_set,
                data_requirements=data_requirements,
                extension_bindings=extension_bindings,
            )
            if spec.category == "avoid":
                compiled_avoids.append(compiled_strategy)
                continue
            if compiled_income is None:
                compiled_income = compiled_strategy

        result = list(compiled_avoids)
        if compiled_income is not None:
            result.append(compiled_income)
        return result


def _resolve_runtime_context_from_run(run: OrchestrationRun) -> RuntimeContext:
    payload = dict(run.runtime_context_json or {})
    if payload:
        if payload.get("orchestration_run_id") is None:
            payload["orchestration_run_id"] = run.id
        return RuntimeContext.model_validate(payload)

    return RuntimeContext(
        orchestration_run_id=run.id,
        event_id=run.event_id,
        trigger_source_type=run.trigger_source_type,
        trigger_source_id=run.trigger_source_id,
        symbol=run.symbol,
        event_type_code=run.event_type_code,
        scope_level=run.scope_level,
        scope_key=run.scope_key,
        portfolio_scope_id=run.portfolio_scope_id,
        account_scope_id=run.account_scope_id,
        runtime_readiness=run.runtime_readiness,
        market_regime_tags=list(run.market_regime_tags or []),
        strategy_priority=run.strategy_priority,
        guard_priority=run.guard_priority,
        conflict_resolution_policy=run.conflict_resolution_policy,
        risk_score=0.0,
        algo_intensity_score=0.0,
        toxicity_score=0.0,
        policy_hint="ALLOW",
        signal=EventSignalResponse(
            event_id=run.event_id or 0,
            symbol=run.symbol,
            event_type=run.event_type_code or "unknown",
            risk_score=0.0,
            algo_intensity_score=0.0,
            toxicity_score=0.0,
            policy_hint="ALLOW",
            reasoning="runtime context fallback",
            explain_topk=[],
        ),
        event_snapshot={},
        compiled_strategies=[],
        metadata={"fallback": True},
    )


def _resolve_runtime_readiness(compiled_strategies) -> str:
    for item in compiled_strategies:
        value = (item.runtime_readiness or "").strip().lower()
        if value and value != "ready":
            return value
    return STRATEGY_RUNTIME_READINESS_READY


def _resolve_market_regime_tags(*, event_type_code: str, compiled_strategies) -> list[str]:
    tags = {event_type_code}
    for item in compiled_strategies:
        tags.update(list(item.environment.market_regime_tags or []))
    return sorted(tag for tag in tags if tag)


def _resolve_strategy_priority(compiled_strategies) -> int:
    if not compiled_strategies:
        return 100
    return min(int(item.governance.strategy_priority or 100) for item in compiled_strategies)


def _resolve_guard_priority(compiled_strategies) -> int:
    if not compiled_strategies:
        return 100
    return min(int(item.governance.guard_priority or 100) for item in compiled_strategies)


def _resolve_conflict_policy(compiled_strategies) -> str:
    for item in compiled_strategies:
        policy = (item.governance.conflict_resolution_policy or "").strip()
        if policy:
            return policy
    return STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS


def _build_runtime_context_hash(runtime_context: RuntimeContext) -> str:
    payload = runtime_context.model_dump(mode="json")
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(canonical.encode("utf-8")).hexdigest()


def _to_orchestration_run_read(run: OrchestrationRun) -> OrchestrationRunRead:
    return OrchestrationRunRead(
        id=run.id,
        event_id=run.event_id,
        trigger_source_type=run.trigger_source_type,
        trigger_source_id=run.trigger_source_id,
        portfolio_scope_id=run.portfolio_scope_id,
        account_scope_id=run.account_scope_id,
        symbol=run.symbol,
        event_type_code=run.event_type_code,
        scope_level=run.scope_level,
        scope_key=run.scope_key,
        run_mode=run.run_mode,
        run_status=run.run_status,
        runtime_context_hash=run.runtime_context_hash,
        runtime_readiness=run.runtime_readiness,
        market_regime_tags=list(run.market_regime_tags or []),
        strategy_priority=run.strategy_priority,
        guard_priority=run.guard_priority,
        conflict_resolution_policy=run.conflict_resolution_policy,
        reason=run.reason,
        summary=run.summary,
        started_at=run.started_at,
        ended_at=run.ended_at,
        created_at=run.created_at,
        updated_at=run.updated_at,
    )


def _to_guard_decision_schema(item: GuardDecision) -> GuardDecisionSchema:
    raw_payload = dict(item.raw_payload_json or {})
    return GuardDecisionSchema(
        id=item.id,
        orchestration_run_id=item.orchestration_run_id,
        strategy_run_instance_id=item.strategy_run_instance_id,
        strategy_key=raw_payload.get("strategy_key"),
        category=item.category,
        role=item.role,
        effect_mode=item.effect_mode,
        scope_level=item.scope_level,
        scope_key=item.scope_key,
        state=item.state,
        decision_status=item.decision_status,
        verdict=item.verdict,
        decision_action=item.decision_action,
        runtime_readiness=item.runtime_readiness,
        market_regime_tags=list(item.market_regime_tags or []),
        strategy_priority=item.strategy_priority,
        guard_priority=item.guard_priority,
        conflict_resolution_policy=item.conflict_resolution_policy,
        reason=item.reason,
        summary=item.summary,
        raw_actions_json=dict(item.raw_actions_json or {}),
        raw_constraints_json=dict(item.raw_constraints_json or {}),
        created_at=item.created_at,
    )


def _to_guard_envelope_schema(item: GuardEnvelope) -> GuardEnvelopeSchema:
    return GuardEnvelopeSchema(
        id=item.id,
        orchestration_run_id=item.orchestration_run_id,
        effective_guard_decision_id=item.effective_guard_decision_id,
        effective_status=item.effective_status,
        effective_verdict=item.effective_verdict,
        effective_role=item.effective_role,
        effective_effect=item.effective_effect,
        scope_level=item.scope_level,
        scope_key=item.scope_key,
        runtime_readiness=item.runtime_readiness,
        market_regime_tags=list(item.market_regime_tags or []),
        strategy_priority=item.strategy_priority,
        guard_priority=item.guard_priority,
        conflict_resolution_policy=item.conflict_resolution_policy,
        reason=item.reason,
        summary=item.summary,
        winning_rules_json=list(item.winning_rules_json or []),
        aggregated_actions_json=list(item.aggregated_actions_json or []),
        aggregated_constraints_json=dict(item.aggregated_constraints_json or {}),
        created_at=item.created_at,
    )


def _to_income_decision_schema(item: IncomeDecision) -> IncomeDecisionSchema:
    raw_payload = dict(item.raw_payload_json or {})
    return IncomeDecisionSchema(
        id=item.id,
        orchestration_run_id=item.orchestration_run_id,
        strategy_run_instance_id=item.strategy_run_instance_id,
        strategy_key=raw_payload.get("strategy_key"),
        category=item.category,
        role=item.role,
        effect_mode=item.effect_mode,
        scope_level=item.scope_level,
        scope_key=item.scope_key,
        state=item.state,
        decision_status=item.decision_status,
        direction=item.direction,
        suggested_action=item.suggested_action,
        score=item.score,
        confidence=item.confidence,
        desired_position_pct=item.desired_position_pct,
        adjusted_position_pct=item.adjusted_position_pct,
        entry_delay_minutes=item.entry_delay_minutes,
        manual_confirm_required=item.manual_confirm_required,
        review_before_submit=item.review_before_submit,
        runtime_readiness=item.runtime_readiness,
        market_regime_tags=list(item.market_regime_tags or []),
        strategy_priority=item.strategy_priority,
        guard_priority=item.guard_priority,
        conflict_resolution_policy=item.conflict_resolution_policy,
        reason=item.reason,
        summary=item.summary,
        timing_plan_json=dict(item.timing_plan_json or {}),
        invalidation_plan_json=dict(item.invalidation_plan_json or {}),
        applied_constraints_json=dict(item.applied_constraints_json or {}),
        created_at=item.created_at,
    )


def _to_final_decision_schema(item: FinalDecision) -> FinalDecisionSchema:
    return FinalDecisionSchema(
        id=item.id,
        orchestration_run_id=item.orchestration_run_id,
        guard_envelope_id=item.guard_envelope_id,
        primary_income_decision_id=item.primary_income_decision_id,
        scope_level=item.scope_level,
        scope_key=item.scope_key,
        runtime_readiness=item.runtime_readiness,
        market_regime_tags=list(item.market_regime_tags or []),
        strategy_priority=item.strategy_priority,
        guard_priority=item.guard_priority,
        conflict_resolution_policy=item.conflict_resolution_policy,
        decision_action=item.decision_action,
        decision_status=item.decision_status,
        required_manual_review=item.required_manual_review,
        review_before_submit=item.review_before_submit,
        execution_mode=item.execution_mode,
        route_candidate=item.route_candidate,
        reason=item.reason,
        summary=item.summary,
        rationale=item.rationale,
        approved_actions_json=list(item.approved_actions_json or []),
        rejected_actions_json=list(item.rejected_actions_json or []),
        applied_constraints_json=dict(item.applied_constraints_json or {}),
        created_at=item.created_at,
    )
