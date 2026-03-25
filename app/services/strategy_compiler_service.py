from __future__ import annotations

from app.db.models import (
    StrategyDataRequirement,
    StrategyExtensionBinding,
    StrategySpec,
    StrategyVersion,
)
from app.schemas.signals import EventSignalResponse
from app.schemas.strategy import StrategyPlan
from app.schemas.strategy_definition import (
    CompiledStrategy,
    StrategyDataRequirementPayload,
    StrategyDefinitionCapabilities,
    StrategyEnvironmentProfile,
    StrategyExecutionGovernance,
    StrategyExtensionBindingPayload,
)
from app.services.strategy_registry_service import (
    to_strategy_data_requirement_payload,
    to_strategy_extension_binding_payload,
)


class StrategyCompilerService:
    def compile_strategy(
        self,
        *,
        spec: StrategySpec,
        version: StrategyVersion,
        parameter_set: dict,
        data_requirements: list[StrategyDataRequirement],
        extension_bindings: list[StrategyExtensionBinding] | None = None,
    ) -> CompiledStrategy:
        effect_mode = _normalize_effect_mode(spec.category, spec.avoid_role)
        role = _normalize_role(spec.category, spec.avoid_role, effect_mode)
        runtime_readiness = _normalize_runtime_readiness(
            version.runtime_readiness,
            spec.runtime_readiness,
            parameter_set,
            data_requirements,
        )
        return CompiledStrategy(
            spec_id=spec.id,
            strategy_key=spec.code,
            version_id=version.id,
            version_code=version.version_code,
            category=_normalize_category(spec.category),
            role=role,
            effect_mode=effect_mode,
            runtime_readiness=runtime_readiness,
            event_type_code=spec.event_type_code,
            policy_hint=spec.policy_hint,
            strategy_family=spec.strategy_family,
            strategy_template=spec.strategy_template,
            capabilities=StrategyDefinitionCapabilities(
                trading_constraints=dict(version.trading_constraints or {}),
                allowed_order_types=list(version.allowed_order_types or []),
                entry_style_constraints=dict(version.entry_style_constraints or {}),
                symbol_trading_restrictions=dict(
                    version.symbol_trading_restrictions or {}
                ),
                execution_mode_override=dict(version.execution_mode_override or {}),
            ),
            governance=StrategyExecutionGovernance(
                strategy_priority=version.strategy_priority,
                guard_priority=version.guard_priority,
                conflict_resolution_policy=version.conflict_resolution_policy,
            ),
            environment=StrategyEnvironmentProfile(
                runtime_readiness=runtime_readiness,
                market_regime_tags=list(version.market_regime_tags or []),
                preferred_environment=list(version.preferred_environment or []),
                forbidden_environment=list(version.forbidden_environment or []),
            ),
            compiler_payload=dict(version.compiler_payload or {}),
            parameter_set=dict(parameter_set),
            data_requirements=[
                to_strategy_data_requirement_payload(item) for item in data_requirements
            ],
            extension_bindings=[
                to_strategy_extension_binding_payload(item)
                for item in (extension_bindings or [])
            ],
        )

    def compile_plan(
        self,
        *,
        event,
        signal: EventSignalResponse,
        spec: StrategySpec,
        version: StrategyVersion,
        parameter_set: dict | None = None,
        data_requirements: list[StrategyDataRequirementPayload] | None = None,
        compiled_strategy: CompiledStrategy | None = None,
    ) -> StrategyPlan:
        compiled = compiled_strategy
        if compiled is None:
            compiled = self.compile_strategy(
                spec=spec,
                version=version,
                parameter_set=parameter_set or {},
                data_requirements=[],
            )

        payload = dict(compiled.compiler_payload or {})
        merged_parameter_set = dict(compiled.parameter_set or {})
        action_map = dict(payload.get("action_map") or {})

        operation_profile = str(
            payload.get("operation_profile")
            or _resolve_operation_profile(
                event_type=event.event_type_code,
                algo_intensity_score=signal.algo_intensity_score,
                toxicity_score=signal.toxicity_score,
                weak_label_hit=event.weak_label_hit,
            )
        )
        strategy_template = str(
            payload.get("strategy_template")
            or compiled.strategy_template
            or _resolve_strategy_template(
                operation_profile=operation_profile,
                policy_hint=signal.policy_hint,
            )
        )

        action = str(action_map.get(signal.policy_hint) or _resolve_action(signal.policy_hint))
        target_position_pct = _resolve_target_position_pct(
            policy_hint=signal.policy_hint,
            risk_score=signal.risk_score,
            payload=payload,
            parameter_set=merged_parameter_set,
            spec=spec,
            version=version,
        )
        entry_delay_minutes = int(
            _coalesce(
                payload.get("entry_delay_minutes"),
                merged_parameter_set.get("entry_delay_minutes"),
                _resolve_entry_delay_minutes(signal.policy_hint),
            )
        )
        planned_holding_minutes = int(
            _coalesce(
                payload.get("planned_holding_minutes"),
                merged_parameter_set.get("planned_holding_minutes"),
                _resolve_holding_minutes(event.event_type_code),
            )
        )
        expected_edge_bps = _resolve_expected_edge_bps(
            event_type=event.event_type_code,
            policy_hint=signal.policy_hint,
            risk_score=signal.risk_score,
            payload=payload,
        )
        confidence = round(max(signal.risk_score, signal.algo_intensity_score), 4)
        rationale = _build_rationale(
            event_type=event.event_type_code,
            operation_profile=operation_profile,
            strategy_template=strategy_template,
            action=action,
            policy_hint=signal.policy_hint,
            risk_score=signal.risk_score,
            spec_code=spec.code,
            version_code=version.version_code,
        )

        return StrategyPlan(
            event_id=event.id,
            symbol=event.symbol,
            operation_profile=operation_profile,
            strategy_family=compiled.strategy_family,
            strategy_template=strategy_template,
            strategy_name=strategy_template,
            action=action,
            policy_hint=signal.policy_hint,
            target_position_pct=target_position_pct,
            entry_delay_minutes=entry_delay_minutes,
            planned_holding_minutes=planned_holding_minutes,
            expected_edge_bps=expected_edge_bps,
            confidence=confidence,
            rationale=rationale,
        )


def _normalize_category(value: str) -> str:
    normalized = (value or "").strip().lower()
    if normalized == "avoid":
        return "avoid"
    return "income"


def _normalize_effect_mode(category: str, role: str | None) -> str:
    normalized_category = _normalize_category(category)
    if normalized_category == "avoid":
        if (role or "").strip().lower() == "hard_blocker":
            return "hard_block"
        if (role or "").strip().lower() == "global_defense":
            return "global_guard"
        return "soft_guard"
    return "income_action"


def _normalize_role(category: str, role: str | None, effect_mode: str) -> str:
    normalized_role = (role or "").strip().lower()
    if normalized_role:
        return normalized_role
    if _normalize_category(category) == "avoid":
        if effect_mode == "hard_block":
            return "hard_blocker"
        if effect_mode == "global_guard":
            return "global_defense"
        return "soft_guard"
    return "entry"


def _normalize_runtime_readiness(
    version_runtime_readiness: str,
    spec_runtime_readiness: str,
    parameter_set: dict,
    data_requirements: list[StrategyDataRequirement],
) -> str:
    values = [
        (version_runtime_readiness or "").strip().lower(),
        (spec_runtime_readiness or "").strip().lower(),
        str(parameter_set.get("runtime_readiness") or "").strip().lower(),
    ]
    values.extend(
        (item.runtime_readiness or "").strip().lower() for item in data_requirements
    )
    for value in values:
        if value and value != "ready":
            return value
    return "ready"


def _resolve_target_position_pct(
    *,
    policy_hint: str,
    risk_score: float,
    payload: dict,
    parameter_set: dict,
    spec: StrategySpec,
    version: StrategyVersion,
) -> float:
    hard_cap = float(
        _coalesce(
            parameter_set.get("max_target_position_pct"),
            payload.get("max_target_position_pct"),
            (version.trading_constraints or {}).get("max_target_position_pct"),
            (spec.trading_constraints or {}).get("max_target_position_pct"),
            1.0,
        )
    )

    if policy_hint == "BLOCK":
        return 0.0
    if policy_hint == "THROTTLE":
        return round(min(hard_cap, max(0.1, 0.45 - risk_score * 0.2)), 2)
    if policy_hint == "DEFER":
        return round(min(hard_cap, max(0.18, 0.35 - risk_score * 0.1)), 2)
    return round(min(hard_cap, min(0.3, 0.22 + (0.45 - risk_score) * 0.08)), 2)


def _resolve_entry_delay_minutes(policy_hint: str) -> int:
    if policy_hint == "BLOCK":
        return 0
    if policy_hint == "THROTTLE":
        return 15
    if policy_hint == "DEFER":
        return 8
    return 3


def _resolve_holding_minutes(event_type: str) -> int:
    if event_type == "trade_intensity_spike":
        return 35
    if event_type == "imbalance_spike":
        return 28
    return 18


def _resolve_expected_edge_bps(
    *,
    event_type: str,
    policy_hint: str,
    risk_score: float,
    payload: dict,
) -> float:
    if policy_hint == "BLOCK":
        return 0.0

    base_edge = float(
        _coalesce(
            payload.get("base_edge_bps"),
            {
                "book_flicker": 12.0,
                "imbalance_spike": 18.0,
                "trade_intensity_spike": 26.0,
            }.get(event_type, 10.0),
        )
    )

    multiplier = {
        "ALLOW": 1.0,
        "DEFER": 0.82,
        "THROTTLE": 0.68,
    }.get(policy_hint, 0.0)
    adjusted = base_edge * multiplier * max(0.35, 1.02 - risk_score * 0.45)
    return round(adjusted, 2)


def _coalesce(*values):
    for value in values:
        if value is not None:
            return value
    return None


def _resolve_action(policy_hint: str) -> str:
    if policy_hint == "BLOCK":
        return "阻断交易并人工复核"
    if policy_hint == "THROTTLE":
        return "降低参与率并轻仓观察"
    if policy_hint == "DEFER":
        return "延后入场等待确认"
    return "允许试探性小仓位执行"


def _build_rationale(
    *,
    event_type: str,
    operation_profile: str,
    strategy_template: str,
    action: str,
    policy_hint: str,
    risk_score: float,
    spec_code: str,
    version_code: str,
) -> str:
    return (
        f"已匹配 builtin 策略 {spec_code}@{version_code}，事件类型为 {event_type}。"
        f"已识别为 {operation_profile}，当前风险分为 {risk_score:.2f}，匹配 {strategy_template}，建议：{action}。"
        f"执行口径按照 {policy_hint} 档位控制仓位、延迟与持有时长。"
    )


def _resolve_operation_profile(
    *,
    event_type: str,
    algo_intensity_score: float | None = None,
    toxicity_score: float | None = None,
    weak_label_hit: bool | None = None,
) -> str:
    algo_score = float(algo_intensity_score or 0.0)
    tox_score = float(toxicity_score or 0.0)

    if event_type == "book_flicker":
        if weak_label_hit or tox_score >= 0.72:
            return "流动性试探撤单型量化操作"
        return "流动性试探诱导型量化操作"
    if event_type == "imbalance_spike":
        if tox_score >= 0.68:
            return "单边压强扫板型量化操作"
        return "单边压强回摆型量化操作"
    if event_type == "trade_intensity_spike":
        if algo_score >= 0.8:
            return "成交脉冲抢跑型量化操作"
        return "成交脉冲衰减型量化操作"
    return "未归类量化操作"


def _resolve_strategy_template(operation_profile: str, policy_hint: str) -> str:
    if operation_profile == "流动性试探撤单型量化操作":
        return "流动性撤单回补模板"
    if operation_profile == "流动性试探诱导型量化操作":
        return "流动性试探反制模板"
    if operation_profile == "单边压强扫板型量化操作":
        return "单边压强降速模板"
    if operation_profile == "单边压强回摆型量化操作":
        return "单边压强回摆模板"
    if operation_profile == "成交脉冲抢跑型量化操作":
        if policy_hint == "THROTTLE":
            return "成交脉冲抢跑抑制模板"
        return "成交脉冲抢跑跟踪模板"
    if operation_profile == "成交脉冲衰减型量化操作":
        if policy_hint == "THROTTLE":
            return "成交脉冲降频跟踪模板"
        return "成交脉冲衰减跟踪模板"
    return "事件驱动纸面策略模板"
