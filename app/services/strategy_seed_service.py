from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select

from app.db.base import SessionLocal
from app.db.models import (
    STRATEGY_SCOPE_GLOBAL_KEY,
    StrategyDataRequirement,
    StrategyExtensionBinding,
    StrategyParameterSet,
    StrategySpec,
    StrategyVersion,
)
from app.schemas.strategy_definition import StrategyBuiltinSeedResponse
from app.services.strategy_service import (
    _resolve_action,
    _resolve_entry_delay_minutes,
    _resolve_holding_minutes,
    resolve_operation_profile,
    resolve_strategy_family,
    resolve_strategy_template,
)

_SUPPORTED_EVENT_TYPES = (
    "book_flicker",
    "imbalance_spike",
    "trade_intensity_spike",
)
_SUPPORTED_POLICY_HINTS = ("ALLOW", "DEFER", "THROTTLE", "BLOCK")


@dataclass(frozen=True)
class _BuiltinSpecBlueprint:
    code: str
    name: str
    category: str
    avoid_role: str | None
    event_type_code: str
    policy_hint: str
    strategy_family: str
    strategy_template: str
    description: str
    strategy_priority: int
    guard_priority: int
    compiler_payload: dict
    trading_constraints: dict
    allowed_order_types: list[str]
    entry_style_constraints: dict
    symbol_trading_restrictions: dict
    execution_mode_override: dict


class StrategySeedService:
    def seed_builtin_registry(self) -> StrategyBuiltinSeedResponse:
        specs_created = 0
        versions_created = 0
        parameter_sets_created = 0
        data_requirements_created = 0
        extension_bindings_created = 0

        with SessionLocal() as session:
            blueprints = _build_builtin_blueprints()
            for blueprint in blueprints:
                spec, spec_is_created = _upsert_spec(session, blueprint)
                if spec_is_created:
                    specs_created += 1

                version, version_is_created = _upsert_version(session, spec, blueprint)
                if version_is_created:
                    versions_created += 1

                if _upsert_parameter_set(session, version, blueprint):
                    parameter_sets_created += 1

                if _upsert_data_requirement(session, version, blueprint):
                    data_requirements_created += 1

                if _upsert_extension_binding(session, version, blueprint):
                    extension_bindings_created += 1

            session.commit()

        return StrategyBuiltinSeedResponse(
            specs_created=specs_created,
            versions_created=versions_created,
            parameter_sets_created=parameter_sets_created,
            data_requirements_created=data_requirements_created,
            extension_bindings_created=extension_bindings_created,
            message="builtin 策略定义已按 event_type + policy_hint 完成最小注册。",
        )


def _build_builtin_blueprints() -> list[_BuiltinSpecBlueprint]:
    blueprints: list[_BuiltinSpecBlueprint] = []
    for event_type in _SUPPORTED_EVENT_TYPES:
        for policy_hint in _SUPPORTED_POLICY_HINTS:
            operation_profile = resolve_operation_profile(event_type)
            strategy_family = resolve_strategy_family(event_type, policy_hint)
            strategy_template = resolve_strategy_template(operation_profile, policy_hint)
            category = "avoid" if policy_hint == "BLOCK" else "income"
            avoid_role = "hard_blocker" if policy_hint == "BLOCK" else None
            strategy_priority = 10 if category == "avoid" else 100
            guard_priority = 10 if category == "avoid" else 100
            code = f"builtin.{event_type}.{policy_hint.lower()}"

            compiler_payload = {
                "action_map": {policy_hint: _resolve_action(policy_hint)},
                "entry_delay_minutes": _resolve_entry_delay_minutes(policy_hint),
                "planned_holding_minutes": _resolve_holding_minutes(event_type),
                "base_edge_bps": _resolve_base_edge_bps(event_type),
                "max_target_position_pct": 0.3 if policy_hint != "BLOCK" else 0.0,
            }
            trading_constraints = {
                "max_target_position_pct": 0.3 if policy_hint != "BLOCK" else 0.0,
                "requires_manual_review": policy_hint == "BLOCK",
            }
            allowed_order_types = [] if policy_hint == "BLOCK" else ["LIMIT", "MARKET"]
            entry_style_constraints = {
                "delay_minutes": _resolve_entry_delay_minutes(policy_hint)
            }
            symbol_trading_restrictions = {
                "allow_all_symbols": True,
                "blocked_symbols": [],
            }
            execution_mode_override = {
                "mode": "paper",
                "block_execution": policy_hint == "BLOCK",
            }
            blueprints.append(
                _BuiltinSpecBlueprint(
                    code=code,
                    name=operation_profile,
                    category=category,
                    avoid_role=avoid_role,
                    event_type_code=event_type,
                    policy_hint=policy_hint,
                    strategy_family=strategy_family,
                    strategy_template=strategy_template,
                    description=f"内置策略：{event_type} + {policy_hint}",
                    strategy_priority=strategy_priority,
                    guard_priority=guard_priority,
                    compiler_payload=compiler_payload,
                    trading_constraints=trading_constraints,
                    allowed_order_types=allowed_order_types,
                    entry_style_constraints=entry_style_constraints,
                    symbol_trading_restrictions=symbol_trading_restrictions,
                    execution_mode_override=execution_mode_override,
                )
            )
    return blueprints


def _upsert_spec(
    session,
    blueprint: _BuiltinSpecBlueprint,
) -> tuple[StrategySpec, bool]:
    spec = session.execute(
        select(StrategySpec).where(StrategySpec.code == blueprint.code)
    ).scalar_one_or_none()

    created = False
    if spec is None:
        spec = StrategySpec(code=blueprint.code)
        session.add(spec)
        created = True

    spec.name = blueprint.name
    spec.category = blueprint.category
    spec.avoid_role = blueprint.avoid_role
    spec.event_type_code = blueprint.event_type_code
    spec.policy_hint = blueprint.policy_hint
    spec.strategy_family = blueprint.strategy_family
    spec.strategy_template = blueprint.strategy_template
    spec.description = blueprint.description
    spec.enabled = True
    spec.is_builtin = True
    spec.runtime_readiness = "ready"
    spec.market_regime_tags = [blueprint.event_type_code]
    spec.preferred_environment = ["paper", "simulator"]
    spec.forbidden_environment = []
    spec.trading_constraints = blueprint.trading_constraints
    spec.allowed_order_types = blueprint.allowed_order_types
    spec.entry_style_constraints = blueprint.entry_style_constraints
    spec.symbol_trading_restrictions = blueprint.symbol_trading_restrictions
    spec.execution_mode_override = blueprint.execution_mode_override
    spec.strategy_priority = blueprint.strategy_priority
    spec.guard_priority = blueprint.guard_priority
    spec.conflict_resolution_policy = "highest_priority_wins"
    session.flush()
    return spec, created


def _upsert_version(
    session,
    spec: StrategySpec,
    blueprint: _BuiltinSpecBlueprint,
) -> tuple[StrategyVersion, bool]:
    version_code = "builtin-v1"
    version = session.execute(
        select(StrategyVersion).where(
            StrategyVersion.spec_id == spec.id,
            StrategyVersion.version_code == version_code,
        )
    ).scalar_one_or_none()

    created = False
    if version is None:
        version = StrategyVersion(
            spec_id=spec.id,
            version_no=1,
            version_code=version_code,
        )
        session.add(version)
        created = True

    version.enabled = True
    version.is_active = True
    version.runtime_readiness = "ready"
    version.compiler_payload = blueprint.compiler_payload
    version.market_regime_tags = [blueprint.event_type_code]
    version.preferred_environment = ["paper", "simulator"]
    version.forbidden_environment = []
    version.trading_constraints = blueprint.trading_constraints
    version.allowed_order_types = blueprint.allowed_order_types
    version.entry_style_constraints = blueprint.entry_style_constraints
    version.symbol_trading_restrictions = blueprint.symbol_trading_restrictions
    version.execution_mode_override = blueprint.execution_mode_override
    version.strategy_priority = blueprint.strategy_priority
    version.guard_priority = blueprint.guard_priority
    version.conflict_resolution_policy = "highest_priority_wins"
    session.flush()
    return version, created


def _upsert_parameter_set(
    session,
    version: StrategyVersion,
    blueprint: _BuiltinSpecBlueprint,
) -> bool:
    record = session.execute(
        select(StrategyParameterSet).where(
            StrategyParameterSet.strategy_version_id == version.id,
            StrategyParameterSet.scope_level == "strategy_family",
            StrategyParameterSet.scope_key == blueprint.strategy_family,
            StrategyParameterSet.param_key == "risk_control",
        )
    ).scalar_one_or_none()

    created = False
    if record is None:
        record = StrategyParameterSet(
            strategy_version_id=version.id,
            scope_level="strategy_family",
            scope_key=blueprint.strategy_family,
            param_key="risk_control",
        )
        session.add(record)
        created = True

    record.param_value = {
        "policy_hint": blueprint.policy_hint,
        "max_target_position_pct": blueprint.trading_constraints.get(
            "max_target_position_pct", 0.0
        ),
    }
    record.runtime_readiness = "ready"
    record.market_regime_tags = [blueprint.event_type_code]
    record.preferred_environment = ["paper", "simulator"]
    record.forbidden_environment = []
    record.priority = blueprint.strategy_priority
    record.enabled = True
    return created


def _upsert_data_requirement(
    session,
    version: StrategyVersion,
    blueprint: _BuiltinSpecBlueprint,
) -> bool:
    record = session.execute(
        select(StrategyDataRequirement).where(
            StrategyDataRequirement.strategy_version_id == version.id,
            StrategyDataRequirement.requirement_key == "signal_inputs",
            StrategyDataRequirement.scope_level == "global",
            StrategyDataRequirement.scope_key == STRATEGY_SCOPE_GLOBAL_KEY,
        )
    ).scalar_one_or_none()

    created = False
    if record is None:
        record = StrategyDataRequirement(
            strategy_version_id=version.id,
            requirement_key="signal_inputs",
            scope_level="global",
            scope_key=STRATEGY_SCOPE_GLOBAL_KEY,
        )
        session.add(record)
        created = True

    record.requirement_spec = {
        "required_fields": [
            "event_type",
            "policy_hint",
            "risk_score",
            "algo_intensity_score",
            "toxicity_score",
        ]
    }
    record.runtime_readiness = "ready"
    record.market_regime_tags = [blueprint.event_type_code]
    record.preferred_environment = ["paper", "simulator"]
    record.forbidden_environment = []
    record.enabled = True
    return created


def _upsert_extension_binding(
    session,
    version: StrategyVersion,
    blueprint: _BuiltinSpecBlueprint,
) -> bool:
    record = session.execute(
        select(StrategyExtensionBinding).where(
            StrategyExtensionBinding.strategy_version_id == version.id,
            StrategyExtensionBinding.extension_point == "execution_submission",
            StrategyExtensionBinding.scope_level == "global",
            StrategyExtensionBinding.scope_key == STRATEGY_SCOPE_GLOBAL_KEY,
        )
    ).scalar_one_or_none()

    created = False
    if record is None:
        record = StrategyExtensionBinding(
            strategy_version_id=version.id,
            extension_point="execution_submission",
            extension_ref="paper_trading",
            scope_level="global",
            scope_key=STRATEGY_SCOPE_GLOBAL_KEY,
        )
        session.add(record)
        created = True

    record.binding_config = {
        "execution_mode": blueprint.execution_mode_override.get("mode", "paper"),
        "block_execution": blueprint.execution_mode_override.get(
            "block_execution", False
        ),
    }
    record.runtime_readiness = "ready"
    record.market_regime_tags = [blueprint.event_type_code]
    record.preferred_environment = ["paper", "simulator"]
    record.forbidden_environment = []
    record.strategy_priority = blueprint.strategy_priority
    record.guard_priority = blueprint.guard_priority
    record.conflict_resolution_policy = "highest_priority_wins"
    record.enabled = True
    return created


def _resolve_base_edge_bps(event_type: str) -> float:
    return {
        "book_flicker": 12.0,
        "imbalance_spike": 18.0,
        "trade_intensity_spike": 26.0,
    }.get(event_type, 10.0)
