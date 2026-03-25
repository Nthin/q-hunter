from __future__ import annotations

from app.db.models import (
    FINAL_DECISION_STATUS_APPROVED,
    FINAL_DECISION_STATUS_AWAITING_MANUAL_REVIEW,
    FINAL_DECISION_STATUS_BLOCKED,
    FinalDecision,
    GUARD_STATE_ENFORCING,
    GUARD_STATE_TRIGGERED,
    GuardEnvelope,
    IncomeDecision,
    STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS,
)
from app.schemas.runtime import RuntimeContext


class DecisionEngineService:
    def decide(
        self,
        *,
        session,
        runtime_context: RuntimeContext,
        guard_envelope: GuardEnvelope,
        income_decisions: list[IncomeDecision],
    ) -> FinalDecision:
        selected_income = _select_income_decision(income_decisions)

        (
            decision_action,
            decision_status,
            required_manual_review,
            review_before_submit,
            approved_actions,
            rejected_actions,
            applied_constraints,
            rationale,
        ) = _arbitrate_final_decision(
            guard_envelope=guard_envelope,
            selected_income=selected_income,
        )

        final_decision = FinalDecision(
            orchestration_run_id=runtime_context.orchestration_run_id,
            guard_envelope_id=guard_envelope.id,
            primary_income_decision_id=selected_income.id if selected_income else None,
            scope_level=runtime_context.scope_level,
            scope_key=runtime_context.scope_key,
            runtime_readiness=runtime_context.runtime_readiness,
            market_regime_tags=list(runtime_context.market_regime_tags),
            strategy_priority=(
                int(selected_income.strategy_priority)
                if selected_income is not None
                else int(guard_envelope.strategy_priority)
            ),
            guard_priority=int(guard_envelope.guard_priority),
            conflict_resolution_policy=(
                selected_income.conflict_resolution_policy
                if selected_income is not None
                else guard_envelope.conflict_resolution_policy
            )
            or STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS,
            decision_action=decision_action,
            decision_status=decision_status,
            required_manual_review=required_manual_review,
            review_before_submit=review_before_submit,
            execution_mode="paper",
            route_candidate="paper",
            reason=_build_reason(decision_action, decision_status),
            summary=f"final decision: {decision_action}",
            rationale=rationale,
            approved_actions_json=approved_actions,
            rejected_actions_json=rejected_actions,
            applied_constraints_json=applied_constraints,
            raw_payload_json={
                "guard_envelope_id": guard_envelope.id,
                "income_decision_id": selected_income.id if selected_income else None,
            },
        )
        session.add(final_decision)
        session.flush()
        return final_decision


def _select_income_decision(
    income_decisions: list[IncomeDecision],
) -> IncomeDecision | None:
    if not income_decisions:
        return None

    return sorted(
        income_decisions,
        key=lambda item: (
            int(item.strategy_priority or 100),
            int(item.guard_priority or 100),
            int(item.id or 0),
        ),
    )[0]


def _arbitrate_final_decision(
    *,
    guard_envelope: GuardEnvelope,
    selected_income: IncomeDecision | None,
) -> tuple[
    str,
    str,
    bool,
    bool,
    list[dict],
    list[dict],
    dict,
    str,
]:
    effective_status = (guard_envelope.effective_status or "").strip().lower()
    effective_verdict = (guard_envelope.effective_verdict or "").strip().lower()
    guard_effective = _is_guard_effective(
        effective_status=effective_status,
        effective_verdict=effective_verdict,
    )

    if guard_effective and effective_verdict == "block":
        # hard_blocker > income
        return (
            "force_exit" if _is_force_exit(guard_envelope) else "block",
            FINAL_DECISION_STATUS_BLOCKED,
            True,
            True,
            [
                {
                    "source": "guard",
                    "decision": "hard_blocker",
                    "action": "force_exit",
                }
            ],
            [
                {
                    "source": "income",
                    "decision": "blocked_by_guard",
                }
            ],
            dict(guard_envelope.aggregated_constraints_json or {}),
            "hard_blocker 优先级高于 income，最终裁决直接阻断。",
        )

    if selected_income is None:
        return (
            "hold",
            FINAL_DECISION_STATUS_BLOCKED,
            False,
            False,
            [],
            [],
            dict(guard_envelope.aggregated_constraints_json or {}),
            "未产生可用 income 决策，保持观望。",
        )

    income_action = (selected_income.suggested_action or "").strip().lower()
    approved_actions = [
        {
            "source": "income",
            "decision_id": selected_income.id,
            "action": selected_income.suggested_action,
        }
    ]
    rejected_actions: list[dict] = []

    applied_constraints = dict(guard_envelope.aggregated_constraints_json or {})
    requires_review = bool(
        selected_income.manual_confirm_required or selected_income.review_before_submit
    )
    review_before_submit = bool(selected_income.review_before_submit)

    # force_exit > reduce_position
    if guard_effective and _is_force_exit(guard_envelope):
        return (
            "force_exit",
            FINAL_DECISION_STATUS_AWAITING_MANUAL_REVIEW
            if requires_review
            else FINAL_DECISION_STATUS_APPROVED,
            requires_review,
            True,
            approved_actions,
            rejected_actions,
            applied_constraints,
            "GuardEnvelope 命中强制退出规则，覆盖 income 动作。",
        )

    if income_action == "defer_entry":
        return (
            "defer_entry",
            FINAL_DECISION_STATUS_AWAITING_MANUAL_REVIEW
            if requires_review
            else FINAL_DECISION_STATUS_APPROVED,
            requires_review,
            review_before_submit,
            approved_actions,
            rejected_actions,
            applied_constraints,
            "收益动作需延后执行，且不允许绕过 guard。",
        )

    if income_action == "reduce_position":
        return (
            "reduce_position",
            FINAL_DECISION_STATUS_AWAITING_MANUAL_REVIEW
            if requires_review
            else FINAL_DECISION_STATUS_APPROVED,
            requires_review,
            review_before_submit,
            approved_actions,
            rejected_actions,
            applied_constraints,
            "收益动作在 guard 约束下执行降仓。",
        )

    return (
        selected_income.suggested_action,
        FINAL_DECISION_STATUS_AWAITING_MANUAL_REVIEW
        if requires_review
        else FINAL_DECISION_STATUS_APPROVED,
        requires_review,
        review_before_submit,
        approved_actions,
        rejected_actions,
        applied_constraints,
        "收益动作通过 guard 裁决，进入最终决策。",
    )


def _is_force_exit(guard_envelope: GuardEnvelope) -> bool:
    actions = list(guard_envelope.aggregated_actions_json or [])
    for item in actions:
        action = str(item.get("action") or "").strip().lower()
        if action == "force_exit":
            return True
    return False


def _is_guard_effective(*, effective_status: str, effective_verdict: str) -> bool:
    if effective_status in {GUARD_STATE_TRIGGERED, GUARD_STATE_ENFORCING}:
        return True
    if effective_verdict in {"restrict", "block"}:
        return True
    return False


def _build_reason(decision_action: str, decision_status: str) -> str:
    return f"decision_action={decision_action}, decision_status={decision_status}"
