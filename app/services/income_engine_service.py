from __future__ import annotations

from typing import Any

from app.db.models import (
    GUARD_STATE_ENFORCING,
    GUARD_STATE_TRIGGERED,
    INCOME_STATE_BLOCKED,
    INCOME_STATE_CONFIRMED,
    INCOME_STATE_PENDING_ENTRY,
    INCOME_STATE_REDUCING,
    IncomeDecision,
    GuardEnvelope,
    StrategyRunInstance,
    StrategyStateTransition,
    STRATEGY_CATEGORY_INCOME,
)
from app.schemas.runtime import RuntimeContext


class IncomeEngineService:
    def evaluate(
        self,
        *,
        session,
        runtime_context: RuntimeContext,
        guard_envelope: GuardEnvelope,
    ) -> list[IncomeDecision]:
        compiled_income = [
            item for item in runtime_context.compiled_strategies if item.category == "income"
        ]
        decisions: list[IncomeDecision] = []

        for compiled in compiled_income:
            payload = dict(compiled.compiler_payload or {})
            constraints = dict(guard_envelope.aggregated_constraints_json or {})

            desired_position_pct = _resolve_desired_position_pct(
                payload=payload,
                parameter_set=dict(compiled.parameter_set or {}),
                policy_hint=runtime_context.policy_hint,
            )
            entry_delay_minutes = _resolve_entry_delay(
                payload=payload,
                policy_hint=runtime_context.policy_hint,
            )
            suggested_action = str(
                (payload.get("action_map") or {}).get(runtime_context.policy_hint)
                or payload.get("default_action")
                or "allow_entry"
            )

            (
                state,
                decision_status,
                adjusted_position_pct,
                adjusted_delay,
                guard_reason,
                final_action,
            ) = _apply_guard_envelope_to_income(
                guard_envelope=guard_envelope,
                desired_position_pct=desired_position_pct,
                entry_delay_minutes=entry_delay_minutes,
                suggested_action=suggested_action,
            )

            manual_confirm_required = bool(
                (compiled.capabilities.trading_constraints or {}).get(
                    "requires_manual_review", False
                )
                or bool(payload.get("requires_manual_review", False))
                or compiled.runtime_readiness != "ready"
            )
            review_before_submit = bool(
                payload.get("review_before_submit", False) or manual_confirm_required
            )

            run_instance = StrategyRunInstance(
                orchestration_run_id=runtime_context.orchestration_run_id,
                strategy_spec_id=compiled.spec_id,
                strategy_version_id=compiled.version_id,
                event_id=runtime_context.event_id,
                category=STRATEGY_CATEGORY_INCOME,
                role=compiled.role,
                effect_mode=compiled.effect_mode,
                scope_level=runtime_context.scope_level,
                scope_key=runtime_context.scope_key,
                runtime_readiness=compiled.runtime_readiness,
                market_regime_tags=list(compiled.environment.market_regime_tags),
                strategy_priority=compiled.governance.strategy_priority,
                guard_priority=compiled.governance.guard_priority,
                conflict_resolution_policy=compiled.governance.conflict_resolution_policy,
                state=state,
                decision_status=decision_status,
                score=runtime_context.risk_score,
                confidence=max(
                    runtime_context.algo_intensity_score,
                    runtime_context.toxicity_score,
                ),
                reason=guard_reason,
                summary=f"income({compiled.strategy_key}) -> {final_action}",
                raw_payload_json={
                    "strategy_key": compiled.strategy_key,
                    "policy_hint": runtime_context.policy_hint,
                },
            )
            session.add(run_instance)
            session.flush()

            decision = IncomeDecision(
                orchestration_run_id=runtime_context.orchestration_run_id,
                strategy_run_instance_id=run_instance.id,
                category=STRATEGY_CATEGORY_INCOME,
                role=compiled.role,
                effect_mode=compiled.effect_mode,
                scope_level=runtime_context.scope_level,
                scope_key=runtime_context.scope_key,
                state=state,
                decision_status=decision_status,
                direction="long" if final_action != "blocked" else "flat",
                suggested_action=final_action,
                score=runtime_context.risk_score,
                confidence=max(
                    runtime_context.algo_intensity_score,
                    runtime_context.toxicity_score,
                ),
                desired_position_pct=desired_position_pct,
                adjusted_position_pct=adjusted_position_pct,
                entry_delay_minutes=adjusted_delay,
                manual_confirm_required=manual_confirm_required,
                review_before_submit=review_before_submit,
                runtime_readiness=compiled.runtime_readiness,
                market_regime_tags=list(compiled.environment.market_regime_tags),
                strategy_priority=compiled.governance.strategy_priority,
                guard_priority=compiled.governance.guard_priority,
                conflict_resolution_policy=compiled.governance.conflict_resolution_policy,
                reason=guard_reason,
                summary=f"income decision: {final_action}",
                timing_plan_json={
                    "entry_delay_minutes": adjusted_delay,
                },
                invalidation_plan_json={
                    "invalidation_on_guard_status": ["enforcing", "triggered"],
                },
                applied_constraints_json=constraints,
                raw_payload_json={
                    "strategy_key": compiled.strategy_key,
                    "base_action": suggested_action,
                    "guard_effective_action": guard_envelope.effective_effect,
                },
            )
            session.add(decision)
            session.flush()

            session.add(
                StrategyStateTransition(
                    orchestration_run_id=runtime_context.orchestration_run_id,
                    strategy_run_instance_id=run_instance.id,
                    category=STRATEGY_CATEGORY_INCOME,
                    from_state="draft",
                    to_state=state,
                    transition_reason=guard_reason,
                    metadata_json={
                        "decision_id": decision.id,
                        "suggested_action": final_action,
                    },
                )
            )

            decisions.append(decision)

        return decisions


def _resolve_desired_position_pct(
    *,
    payload: dict[str, Any],
    parameter_set: dict[str, Any],
    policy_hint: str,
) -> float:
    direct = payload.get("max_target_position_pct")
    if isinstance(direct, (int, float)):
        return float(direct)

    risk_control = parameter_set.get("risk_control")
    if isinstance(risk_control, dict):
        value = risk_control.get("max_target_position_pct")
        if isinstance(value, (int, float)):
            return float(value)

    if policy_hint == "THROTTLE":
        return 0.2
    if policy_hint == "DEFER":
        return 0.25
    if policy_hint == "BLOCK":
        return 0.0
    return 0.3


def _resolve_entry_delay(*, payload: dict[str, Any], policy_hint: str) -> int:
    delay = payload.get("entry_delay_minutes")
    if isinstance(delay, int):
        return delay
    if policy_hint == "THROTTLE":
        return 15
    if policy_hint == "DEFER":
        return 8
    return 3


def _apply_guard_envelope_to_income(
    *,
    guard_envelope: GuardEnvelope,
    desired_position_pct: float,
    entry_delay_minutes: int,
    suggested_action: str,
) -> tuple[str, str, float, int, str, str]:
    effective_status = (guard_envelope.effective_status or "").strip().lower()
    constraints = dict(guard_envelope.aggregated_constraints_json or {})
    effective_action = (guard_envelope.effective_effect or "").strip().lower()
    effective_role = (guard_envelope.effective_role or "").strip().lower()
    effective_verdict = (guard_envelope.effective_verdict or "").strip().lower()
    guard_effective = _is_guard_effective(
        effective_status=effective_status,
        effective_verdict=effective_verdict,
    )

    if guard_effective and (
        effective_verdict == "block" or constraints.get("block_new_orders")
    ):
        return (
            INCOME_STATE_BLOCKED,
            "blocked",
            0.0,
            entry_delay_minutes,
            "GuardEnvelope 为阻断态，income 不允许绕过 guard。",
            "blocked",
        )

    max_position_pct = constraints.get("max_position_pct")
    if (
        guard_effective
        and isinstance(max_position_pct, (int, float))
        and float(max_position_pct) < desired_position_pct
    ):
        return (
            INCOME_STATE_REDUCING,
            "adjusted",
            float(max_position_pct),
            entry_delay_minutes,
            "GuardEnvelope 触发降仓约束，income 被收敛到允许仓位。",
            "reduce_position",
        )

    defer_entry_minutes = constraints.get("defer_entry_minutes")
    if (
        guard_effective
        and isinstance(defer_entry_minutes, int)
        and defer_entry_minutes > entry_delay_minutes
    ):
        return (
            INCOME_STATE_PENDING_ENTRY,
            "deferred",
            desired_position_pct,
            int(defer_entry_minutes),
            "GuardEnvelope 触发延迟约束，income 被延后执行。",
            "defer_entry",
        )

    if (
        guard_effective
        and effective_action == "global_guard"
        and effective_role == "global_defense"
    ):
        return (
            INCOME_STATE_REDUCING,
            "adjusted",
            min(desired_position_pct, 0.15),
            entry_delay_minutes,
            "global_defense 生效，income 采用全局保守仓位。",
            "throttle_size",
        )

    return (
        INCOME_STATE_CONFIRMED,
        "approved",
        desired_position_pct,
        entry_delay_minutes,
        "GuardEnvelope 放行，income 按约束内动作继续。",
        suggested_action,
    )


def _is_guard_effective(*, effective_status: str, effective_verdict: str) -> bool:
    if effective_status in {GUARD_STATE_TRIGGERED, GUARD_STATE_ENFORCING}:
        return True
    if effective_verdict in {"restrict", "block"}:
        return True
    return False
