from __future__ import annotations

from typing import Any

from app.db.models import (
    GUARD_STATE_ENFORCING,
    GUARD_STATE_MONITORING,
    GUARD_STATE_TRIGGERED,
    GuardDecision,
    GuardEnvelope,
    StrategyRunInstance,
    StrategyStateTransition,
    STRATEGY_CATEGORY_AVOID,
    STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS,
    STRATEGY_RUNTIME_READINESS_READY,
    STRATEGY_SCOPE_GLOBAL,
    STRATEGY_SCOPE_GLOBAL_KEY,
)
from app.schemas.runtime import RuntimeContext

_GUARD_ROLE_ORDER = {
    "hard_blocker": 0,
    "soft_guard": 1,
    "global_defense": 2,
}


class GuardEngineService:
    def evaluate(
        self,
        *,
        session,
        runtime_context: RuntimeContext,
    ) -> tuple[list[GuardDecision], GuardEnvelope]:
        compiled_avoid = [
            item for item in runtime_context.compiled_strategies if item.category == "avoid"
        ]

        decisions: list[GuardDecision] = []
        for compiled in compiled_avoid:
            scope_level, scope_key = _resolve_guard_scope(
                role=compiled.role,
                context_scope_level=runtime_context.scope_level,
                context_scope_key=runtime_context.scope_key,
            )
            state, decision_status, verdict, action, constraints, reason = (
                _resolve_guard_decision_payload(
                    role=compiled.role,
                    effect_mode=compiled.effect_mode,
                    policy_hint=runtime_context.policy_hint,
                    risk_score=runtime_context.risk_score,
                )
            )

            run_instance = StrategyRunInstance(
                orchestration_run_id=runtime_context.orchestration_run_id,
                strategy_spec_id=compiled.spec_id,
                strategy_version_id=compiled.version_id,
                event_id=runtime_context.event_id,
                category=STRATEGY_CATEGORY_AVOID,
                role=compiled.role,
                effect_mode=compiled.effect_mode,
                scope_level=scope_level,
                scope_key=scope_key,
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
                reason=reason,
                summary=f"guard({compiled.strategy_key}) -> {action}",
                raw_payload_json={
                    "strategy_key": compiled.strategy_key,
                    "policy_hint": runtime_context.policy_hint,
                },
            )
            session.add(run_instance)
            session.flush()

            decision = GuardDecision(
                orchestration_run_id=runtime_context.orchestration_run_id,
                strategy_run_instance_id=run_instance.id,
                category=STRATEGY_CATEGORY_AVOID,
                role=compiled.role,
                effect_mode=compiled.effect_mode,
                scope_level=scope_level,
                scope_key=scope_key,
                state=state,
                decision_status=decision_status,
                verdict=verdict,
                decision_action=action,
                runtime_readiness=compiled.runtime_readiness,
                market_regime_tags=list(compiled.environment.market_regime_tags),
                strategy_priority=compiled.governance.strategy_priority,
                guard_priority=compiled.governance.guard_priority,
                conflict_resolution_policy=compiled.governance.conflict_resolution_policy,
                reason=reason,
                summary=f"{compiled.role or 'guard'}:{action}",
                raw_actions_json={
                    "action": action,
                    "strategy_key": compiled.strategy_key,
                    "scope_level": scope_level,
                    "scope_key": scope_key,
                },
                raw_constraints_json=constraints,
                raw_payload_json={
                    "strategy_key": compiled.strategy_key,
                    "effect_mode": compiled.effect_mode,
                },
            )
            session.add(decision)
            session.flush()

            session.add(
                StrategyStateTransition(
                    orchestration_run_id=runtime_context.orchestration_run_id,
                    strategy_run_instance_id=run_instance.id,
                    category=STRATEGY_CATEGORY_AVOID,
                    from_state="draft",
                    to_state=state,
                    transition_reason=reason,
                    metadata_json={
                        "decision_id": decision.id,
                        "decision_action": action,
                    },
                )
            )
            decisions.append(decision)

        envelope = _build_guard_envelope(
            orchestration_run_id=runtime_context.orchestration_run_id,
            scope_level=runtime_context.scope_level,
            scope_key=runtime_context.scope_key,
            decisions=decisions,
        )
        session.add(envelope)
        session.flush()

        return decisions, envelope


def _resolve_guard_scope(
    *,
    role: str,
    context_scope_level: str,
    context_scope_key: str,
) -> tuple[str, str]:
    if role == "global_defense":
        return STRATEGY_SCOPE_GLOBAL, STRATEGY_SCOPE_GLOBAL_KEY
    return context_scope_level, context_scope_key


def _resolve_guard_decision_payload(
    *,
    role: str,
    effect_mode: str,
    policy_hint: str,
    risk_score: float,
) -> tuple[str, str, str, str, dict[str, Any], str]:
    normalized_role = (role or "").strip().lower()
    normalized_effect = (effect_mode or "").strip().lower()

    if normalized_role == "hard_blocker" or normalized_effect == "hard_block":
        return (
            GUARD_STATE_ENFORCING,
            "applied",
            "block",
            "force_exit",
            {
                "block_new_orders": True,
                "allow_only_exit": True,
            },
            "hard_blocker 生效，直接阻断收益动作并触发强制退出优先级。",
        )

    if normalized_role == "soft_guard":
        if policy_hint in {"BLOCK", "THROTTLE"}:
            return (
                GUARD_STATE_TRIGGERED,
                "applied",
                "restrict",
                "reduce_position",
                {
                    "max_position_pct": 0.1,
                },
                "soft_guard 命中高风险档位，收益策略仅允许降仓。",
            )
        if policy_hint == "DEFER":
            return (
                GUARD_STATE_TRIGGERED,
                "applied",
                "restrict",
                "defer_entry",
                {
                    "defer_entry_minutes": 8,
                },
                "soft_guard 命中延后档位，收益策略需推迟入场。",
            )
        return (
            GUARD_STATE_MONITORING,
            "monitoring",
            "allow",
            "observe",
            {},
            "soft_guard 仅监控，不施加执行约束。",
        )

    if normalized_role == "global_defense" or normalized_effect == "global_guard":
        if risk_score >= 0.65 or policy_hint in {"BLOCK", "THROTTLE"}:
            return (
                GUARD_STATE_TRIGGERED,
                "applied",
                "restrict",
                "throttle_size",
                {
                    "max_position_pct": 0.15,
                },
                "global_defense 命中系统防御阈值，触发全局降频约束。",
            )
        return (
            GUARD_STATE_MONITORING,
            "monitoring",
            "allow",
            "observe",
            {},
            "global_defense 处于观察态。",
        )

    return (
        GUARD_STATE_MONITORING,
        "monitoring",
        "allow",
        "observe",
        {},
        "未识别 guard 角色，默认观察态。",
    )


def _build_guard_envelope(
    *,
    orchestration_run_id: int,
    scope_level: str,
    scope_key: str,
    decisions: list[GuardDecision],
) -> GuardEnvelope:
    if not decisions:
        return GuardEnvelope(
            orchestration_run_id=orchestration_run_id,
            effective_guard_decision_id=None,
            effective_status=GUARD_STATE_MONITORING,
            effective_verdict="allow",
            effective_role=None,
            effective_effect=None,
            scope_level=scope_level,
            scope_key=scope_key,
            runtime_readiness=STRATEGY_RUNTIME_READINESS_READY,
            market_regime_tags=[],
            strategy_priority=100,
            guard_priority=100,
            conflict_resolution_policy=STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS,
            reason="当前未匹配 avoid 策略，GuardEnvelope 默认放行。",
            summary="guard_envelope: allow",
            winning_rules_json=[],
            aggregated_actions_json=[],
            aggregated_constraints_json={},
            raw_payload_json={"source": "guard_engine", "decisions": 0},
        )

    sorted_decisions = sorted(
        decisions,
        key=lambda item: (
            0 if _is_guard_effective(item) else 1,
            _GUARD_ROLE_ORDER.get((item.role or "").strip().lower(), 99),
            int(item.guard_priority or 100),
            0 if item.scope_level == STRATEGY_SCOPE_GLOBAL else 1,
            int(item.id or 0),
        ),
    )
    winning = sorted_decisions[0]

    max_position_pct = None
    defer_entry_minutes = None
    block_new_orders = False
    market_regime_tags: set[str] = set()
    aggregated_actions: list[dict[str, Any]] = []
    winning_rules: list[dict[str, Any]] = []

    for decision in sorted_decisions:
        market_regime_tags.update(list(decision.market_regime_tags or []))
        actions_payload = dict(decision.raw_actions_json or {})
        constraints_payload = dict(decision.raw_constraints_json or {})

        aggregated_actions.append(
            {
                "decision_id": decision.id,
                "action": actions_payload.get("action") or decision.decision_action,
                "scope_level": decision.scope_level,
                "scope_key": decision.scope_key,
                "role": decision.role,
            }
        )
        winning_rules.append(
            {
                "decision_id": decision.id,
                "role": decision.role,
                "effect_mode": decision.effect_mode,
                "action": decision.decision_action,
                "scope_level": decision.scope_level,
                "scope_key": decision.scope_key,
                "guard_priority": decision.guard_priority,
            }
        )

        max_pos = constraints_payload.get("max_position_pct")
        if isinstance(max_pos, (int, float)):
            max_position_pct = (
                float(max_pos)
                if max_position_pct is None
                else min(max_position_pct, float(max_pos))
            )

        defer_minutes = constraints_payload.get("defer_entry_minutes")
        if isinstance(defer_minutes, int):
            defer_entry_minutes = (
                defer_minutes
                if defer_entry_minutes is None
                else max(defer_entry_minutes, defer_minutes)
            )

        if bool(constraints_payload.get("block_new_orders")):
            block_new_orders = True

    aggregated_constraints: dict[str, Any] = {}
    if max_position_pct is not None:
        aggregated_constraints["max_position_pct"] = max_position_pct
    if defer_entry_minutes is not None:
        aggregated_constraints["defer_entry_minutes"] = defer_entry_minutes
    if block_new_orders:
        aggregated_constraints["block_new_orders"] = True

    return GuardEnvelope(
        orchestration_run_id=orchestration_run_id,
        effective_guard_decision_id=winning.id,
        effective_status=winning.state,
        effective_verdict=winning.verdict,
        effective_role=winning.role,
        effective_effect=winning.effect_mode,
        scope_level=winning.scope_level,
        scope_key=winning.scope_key,
        runtime_readiness=winning.runtime_readiness,
        market_regime_tags=sorted(market_regime_tags),
        strategy_priority=min(int(item.strategy_priority or 100) for item in sorted_decisions),
        guard_priority=min(int(item.guard_priority or 100) for item in sorted_decisions),
        conflict_resolution_policy=(
            winning.conflict_resolution_policy
            or STRATEGY_CONFLICT_RESOLUTION_HIGHEST_PRIORITY_WINS
        ),
        reason="按 hard_blocker > soft_guard > global_defense 聚合 GuardEnvelope。",
        summary=f"guard_envelope: {winning.decision_action}",
        winning_rules_json=winning_rules,
        aggregated_actions_json=aggregated_actions,
        aggregated_constraints_json=aggregated_constraints,
        raw_payload_json={
            "source": "guard_engine",
            "decision_count": len(sorted_decisions),
            "winner_guard_effective": _is_guard_effective(winning),
        },
    )


def _is_guard_effective(decision: GuardDecision) -> bool:
    state = (decision.state or "").strip().lower()
    verdict = (decision.verdict or "").strip().lower()
    if state in {GUARD_STATE_TRIGGERED, GUARD_STATE_ENFORCING}:
        return True
    if verdict in {"restrict", "block"}:
        return True
    return False
