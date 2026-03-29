from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db.base import SessionLocal
from app.db.models import (
    STRATEGY_SCOPE_GLOBAL,
    STRATEGY_SCOPE_GLOBAL_KEY,
    StrategyDataRequirement,
    StrategyExtensionBinding,
    StrategyParameterSet,
    StrategySpec,
    StrategyVersion,
)
from app.schemas.strategy_definition import (
    PublishAction,
    StrategyDataRequirementPayload,
    StrategyDefinitionCapabilities,
    StrategyEnvironmentProfile,
    StrategyExecutionGovernance,
    StrategyExtensionBindingPayload,
    StrategyParameterSetPayload,
    StrategyRegistryItem,
    StrategyRegistryListResponse,
    StrategySpecDetailResponse,
    StrategySpecListResponse,
    StrategySpecRead,
    StrategySpecUpdate,
    StrategySpecWrite,
    StrategyVersionRead,
    StrategyVersionWrite,
)


class StrategyRegistryError(Exception):
    pass


class StrategyRegistryNotFoundError(StrategyRegistryError):
    pass


class StrategyRegistryConflictError(StrategyRegistryError):
    pass


class StrategyRegistryValidationError(StrategyRegistryError):
    pass


class StrategyRegistryService:
    def list_specs(self) -> StrategySpecListResponse:
        with SessionLocal() as session:
            specs = (
                session.execute(select(StrategySpec).order_by(StrategySpec.id.asc()))
                .scalars()
                .all()
            )
        return StrategySpecListResponse(items=[_to_strategy_spec_read(spec) for spec in specs])

    def get_spec(self, *, strategy_key: str) -> StrategySpecDetailResponse | None:
        with SessionLocal() as session:
            spec = session.execute(
                select(StrategySpec).where(StrategySpec.code == strategy_key)
            ).scalar_one_or_none()
            if spec is None:
                return None
            versions = (
                session.execute(
                    select(StrategyVersion)
                    .where(StrategyVersion.spec_id == spec.id)
                    .order_by(StrategyVersion.version_no.desc())
                )
                .scalars()
                .all()
            )
            session.expunge(spec)
            for version in versions:
                session.expunge(version)
        return StrategySpecDetailResponse(
            spec=_to_strategy_spec_read(spec),
            versions=[_to_strategy_version_read(version) for version in versions],
        )

    def create_spec(self, payload: StrategySpecWrite) -> StrategySpecRead:
        with SessionLocal() as session:
            existing = session.execute(
                select(StrategySpec).where(StrategySpec.code == payload.code)
            ).scalar_one_or_none()
            if existing is not None:
                raise StrategyRegistryConflictError(
                    f"strategy_key '{payload.code}' 已存在"
                )

            spec = StrategySpec(
                code=payload.code,
                name=payload.name,
                category=payload.category,
                avoid_role=payload.avoid_role,
                event_type_code=payload.event_type_code,
                policy_hint=payload.policy_hint,
                strategy_family=payload.strategy_family,
                strategy_template=payload.strategy_template,
                description=payload.description,
                core_factor=payload.core_factor,
                enabled=payload.enabled,
                is_builtin=payload.is_builtin,
                runtime_readiness=payload.environment.runtime_readiness,
                market_regime_tags=list(payload.environment.market_regime_tags),
                preferred_environment=list(payload.environment.preferred_environment),
                forbidden_environment=list(payload.environment.forbidden_environment),
                trading_constraints=dict(payload.capabilities.trading_constraints),
                allowed_order_types=list(payload.capabilities.allowed_order_types),
                entry_style_constraints=dict(payload.capabilities.entry_style_constraints),
                symbol_trading_restrictions=dict(
                    payload.capabilities.symbol_trading_restrictions
                ),
                execution_mode_override=dict(payload.capabilities.execution_mode_override),
                strategy_priority=payload.governance.strategy_priority,
                guard_priority=payload.governance.guard_priority,
                conflict_resolution_policy=payload.governance.conflict_resolution_policy,
            )
            session.add(spec)
            try:
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise StrategyRegistryConflictError(
                    "策略定义写入失败：唯一键或约束冲突。"
                ) from exc
            session.refresh(spec)
            session.expunge(spec)
        return _to_strategy_spec_read(spec)

    def update_strategy(
        self, strategy_key: str, payload: StrategySpecUpdate
    ) -> StrategySpecRead:
        with SessionLocal() as session:
            spec = session.execute(
                select(StrategySpec).where(StrategySpec.code == strategy_key)
            ).scalar_one_or_none()
            if spec is None:
                raise StrategyRegistryNotFoundError("策略不存在")

            updates = payload.model_dump(exclude_unset=True)
            if spec.is_builtin:
                # Builtin strategies: only allow enabled and expected_return_bps
                updates = {
                    k: v
                    for k, v in updates.items()
                    if k in ("enabled", "expected_return_bps")
                }

            if "trading_constraints" in updates:
                spec.trading_constraints = updates.pop("trading_constraints")
            for field, value in updates.items():
                setattr(spec, field, value)

            try:
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise StrategyRegistryConflictError(
                    "策略更新失败：唯一键或约束冲突。"
                ) from exc
            session.refresh(spec)
            session.expunge(spec)
        return _to_strategy_spec_read(spec)

    def delete_strategy(self, strategy_key: str) -> bool:
        with SessionLocal() as session:
            spec = session.execute(
                select(StrategySpec).where(StrategySpec.code == strategy_key)
            ).scalar_one_or_none()
            if spec is None:
                raise StrategyRegistryNotFoundError("策略不存在")
            if spec.is_builtin:
                raise StrategyRegistryValidationError("内置策略不可删除")

            # Cascade delete related records
            for model in (
                StrategyExtensionBinding,
                StrategyDataRequirement,
                StrategyParameterSet,
            ):
                version_ids = [
                    vid
                    for (vid,) in session.execute(
                        select(StrategyVersion.id).where(
                            StrategyVersion.spec_id == spec.id
                        )
                    ).all()
                ]
                if version_ids:
                    session.execute(
                        model.__table__.delete().where(
                            model.strategy_version_id.in_(version_ids)
                        )
                    )
            session.execute(
                StrategyVersion.__table__.delete().where(
                    StrategyVersion.spec_id == spec.id
                )
            )
            session.delete(spec)
            session.commit()
        return True

    def create_version(
        self,
        *,
        strategy_key: str,
        payload: StrategyVersionWrite,
    ) -> StrategyVersionRead:
        with SessionLocal() as session:
            spec = session.execute(
                select(StrategySpec).where(StrategySpec.code == strategy_key)
            ).scalar_one_or_none()
            if spec is None:
                raise StrategyRegistryNotFoundError("策略不存在")

            existing_code = session.execute(
                select(StrategyVersion).where(
                    StrategyVersion.spec_id == spec.id,
                    StrategyVersion.version_code == payload.version_code,
                )
            ).scalar_one_or_none()
            if existing_code is not None:
                raise StrategyRegistryConflictError(
                    f"version_code '{payload.version_code}' 已存在"
                )

            version_no = payload.version_no
            if version_no is None:
                max_version_no = session.execute(
                    select(StrategyVersion.version_no)
                    .where(StrategyVersion.spec_id == spec.id)
                    .order_by(StrategyVersion.version_no.desc())
                    .limit(1)
                ).scalar_one_or_none()
                version_no = int(max_version_no or 0) + 1
            else:
                existing_no = session.execute(
                    select(StrategyVersion).where(
                        StrategyVersion.spec_id == spec.id,
                        StrategyVersion.version_no == version_no,
                    )
                ).scalar_one_or_none()
                if existing_no is not None:
                    raise StrategyRegistryConflictError(
                        f"version_no '{version_no}' 已存在"
                    )

            version = StrategyVersion(
                spec_id=spec.id,
                version_no=version_no,
                version_code=payload.version_code,
                enabled=payload.enabled,
                is_active=False,
                runtime_readiness=payload.environment.runtime_readiness,
                compiler_payload=dict(payload.compiler_payload),
                market_regime_tags=list(payload.environment.market_regime_tags),
                preferred_environment=list(payload.environment.preferred_environment),
                forbidden_environment=list(payload.environment.forbidden_environment),
                trading_constraints=dict(payload.capabilities.trading_constraints),
                allowed_order_types=list(payload.capabilities.allowed_order_types),
                entry_style_constraints=dict(payload.capabilities.entry_style_constraints),
                symbol_trading_restrictions=dict(
                    payload.capabilities.symbol_trading_restrictions
                ),
                execution_mode_override=dict(payload.capabilities.execution_mode_override),
                strategy_priority=payload.governance.strategy_priority,
                guard_priority=payload.governance.guard_priority,
                conflict_resolution_policy=payload.governance.conflict_resolution_policy,
            )
            session.add(version)
            try:
                session.flush()
                self._create_parameter_sets(
                    session=session,
                    version=version,
                    payload=payload,
                )
                self._create_data_requirements(
                    session=session,
                    version=version,
                    payload=payload,
                )
                self._create_extension_bindings(
                    session=session,
                    version=version,
                    payload=payload,
                )
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise StrategyRegistryConflictError(
                    "策略版本写入失败：唯一键或约束冲突。"
                ) from exc
            session.refresh(version)
            session.expunge(version)
        return _to_strategy_version_read(version)

    def publish_version(
        self,
        *,
        version_id: int,
        payload: PublishAction,
    ) -> StrategyVersionRead:
        with SessionLocal() as session:
            version = session.get(StrategyVersion, version_id)
            if version is None:
                raise StrategyRegistryNotFoundError("版本不存在")

            if payload.make_active:
                session.execute(
                    StrategyVersion.__table__.update()
                    .where(StrategyVersion.spec_id == version.spec_id)
                    .values(is_active=False)
                )
                version.is_active = True
            version.enabled = True
            try:
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise StrategyRegistryConflictError(
                    "策略版本发布失败：数据库约束冲突。"
                ) from exc
            session.refresh(version)
            session.expunge(version)
        return _to_strategy_version_read(version)

    def get_compile_inputs(
        self,
        *,
        version_id: int,
    ) -> tuple[
        dict,
        list[StrategyDataRequirement],
        list[StrategyExtensionBinding],
    ]:
        with SessionLocal() as session:
            parameter_rows = (
                session.execute(
                    select(StrategyParameterSet)
                    .where(
                        StrategyParameterSet.strategy_version_id == version_id,
                        StrategyParameterSet.enabled.is_(True),
                    )
                    .order_by(
                        StrategyParameterSet.priority.desc(),
                        StrategyParameterSet.id.desc(),
                    )
                )
                .scalars()
                .all()
            )
            data_requirement_rows = (
                session.execute(
                    select(StrategyDataRequirement)
                    .where(
                        StrategyDataRequirement.strategy_version_id == version_id,
                        StrategyDataRequirement.enabled.is_(True),
                    )
                    .order_by(StrategyDataRequirement.id.asc())
                )
                .scalars()
                .all()
            )
            extension_binding_rows = (
                session.execute(
                    select(StrategyExtensionBinding)
                    .where(
                        StrategyExtensionBinding.strategy_version_id == version_id,
                        StrategyExtensionBinding.enabled.is_(True),
                    )
                    .order_by(StrategyExtensionBinding.id.asc())
                )
                .scalars()
                .all()
            )

            parameter_set: dict = {}
            for row in parameter_rows:
                if row.param_key not in parameter_set:
                    parameter_set[row.param_key] = row.param_value
                if row.runtime_readiness and "runtime_readiness" not in parameter_set:
                    parameter_set["runtime_readiness"] = row.runtime_readiness

            for row in data_requirement_rows:
                session.expunge(row)
            for row in extension_binding_rows:
                session.expunge(row)

        return parameter_set, data_requirement_rows, extension_binding_rows

    def list_builtin_registry(self) -> StrategyRegistryListResponse:
        with SessionLocal() as session:
            rows = (
                session.execute(
                    select(StrategySpec, StrategyVersion)
                    .join(StrategyVersion, StrategyVersion.spec_id == StrategySpec.id)
                    .where(
                        StrategySpec.enabled.is_(True),
                        StrategySpec.is_builtin.is_(True),
                        StrategyVersion.enabled.is_(True),
                        StrategyVersion.is_active.is_(True),
                    )
                    .order_by(StrategySpec.id.asc(), StrategyVersion.version_no.desc())
                )
                .all()
            )

        items = [
            StrategyRegistryItem(
                spec=_to_strategy_spec_read(spec),
                version=_to_strategy_version_read(version),
            )
            for spec, version in rows
        ]
        return StrategyRegistryListResponse(items=items)

    def resolve_builtin_spec(
        self,
        *,
        event_type_code: str,
        policy_hint: str,
    ) -> tuple[StrategySpec, StrategyVersion] | None:
        with SessionLocal() as session:
            row = session.execute(
                select(StrategySpec, StrategyVersion)
                .join(StrategyVersion, StrategyVersion.spec_id == StrategySpec.id)
                .where(
                    StrategySpec.enabled.is_(True),
                    StrategySpec.is_builtin.is_(True),
                    StrategySpec.event_type_code == event_type_code,
                    StrategySpec.policy_hint == policy_hint,
                    StrategyVersion.enabled.is_(True),
                    StrategyVersion.is_active.is_(True),
                )
                .order_by(
                    StrategySpec.strategy_priority.desc(),
                    StrategyVersion.version_no.desc(),
                    StrategySpec.id.asc(),
                )
                .limit(1)
            ).first()

            if row is None:
                return None
            spec, version = row
            session.expunge(spec)
            session.expunge(version)
            return spec, version

    @staticmethod
    def _create_parameter_sets(
        *,
        session,
        version: StrategyVersion,
        payload: StrategyVersionWrite,
    ) -> None:
        for item in payload.parameter_sets:
            scope_key = _normalize_scope_key(item.scope_level, item.scope_key)
            session.add(
                StrategyParameterSet(
                    strategy_version_id=version.id,
                    scope_level=item.scope_level,
                    scope_key=scope_key,
                    param_key=item.param_key,
                    param_value=dict(item.param_value),
                    runtime_readiness=item.environment.runtime_readiness,
                    market_regime_tags=list(item.environment.market_regime_tags),
                    preferred_environment=list(item.environment.preferred_environment),
                    forbidden_environment=list(item.environment.forbidden_environment),
                    priority=item.priority,
                    enabled=item.enabled,
                )
            )

    @staticmethod
    def _create_data_requirements(
        *,
        session,
        version: StrategyVersion,
        payload: StrategyVersionWrite,
    ) -> None:
        for item in payload.data_requirements:
            scope_key = _normalize_scope_key(item.scope_level, item.scope_key)
            session.add(
                StrategyDataRequirement(
                    strategy_version_id=version.id,
                    requirement_key=item.requirement_key,
                    scope_level=item.scope_level,
                    scope_key=scope_key,
                    requirement_spec=dict(item.requirement_spec),
                    runtime_readiness=item.environment.runtime_readiness,
                    market_regime_tags=list(item.environment.market_regime_tags),
                    preferred_environment=list(item.environment.preferred_environment),
                    forbidden_environment=list(item.environment.forbidden_environment),
                    enabled=item.enabled,
                )
            )

    @staticmethod
    def _create_extension_bindings(
        *,
        session,
        version: StrategyVersion,
        payload: StrategyVersionWrite,
    ) -> None:
        for item in payload.extension_bindings:
            scope_key = _normalize_scope_key(item.scope_level, item.scope_key)
            session.add(
                StrategyExtensionBinding(
                    strategy_version_id=version.id,
                    extension_point=item.extension_point,
                    extension_ref=item.extension_ref,
                    scope_level=item.scope_level,
                    scope_key=scope_key,
                    binding_config=dict(item.binding_config),
                    runtime_readiness=item.environment.runtime_readiness,
                    market_regime_tags=list(item.environment.market_regime_tags),
                    preferred_environment=list(item.environment.preferred_environment),
                    forbidden_environment=list(item.environment.forbidden_environment),
                    strategy_priority=item.governance.strategy_priority,
                    guard_priority=item.governance.guard_priority,
                    conflict_resolution_policy=item.governance.conflict_resolution_policy,
                    enabled=item.enabled,
                )
            )


def _to_strategy_spec_read(spec: StrategySpec) -> StrategySpecRead:
    return StrategySpecRead(
        id=spec.id,
        code=spec.code,
        name=spec.name,
        category=spec.category,
        avoid_role=spec.avoid_role,
        event_type_code=spec.event_type_code,
        policy_hint=spec.policy_hint,
        strategy_family=spec.strategy_family,
        strategy_template=spec.strategy_template,
        description=spec.description,
        enabled=spec.enabled,
        is_builtin=spec.is_builtin,
        core_factor=spec.core_factor,
        capabilities=StrategyDefinitionCapabilities(
            trading_constraints=dict(spec.trading_constraints or {}),
            allowed_order_types=list(spec.allowed_order_types or []),
            entry_style_constraints=dict(spec.entry_style_constraints or {}),
            symbol_trading_restrictions=dict(spec.symbol_trading_restrictions or {}),
            execution_mode_override=dict(spec.execution_mode_override or {}),
        ),
        governance=StrategyExecutionGovernance(
            strategy_priority=spec.strategy_priority,
            guard_priority=spec.guard_priority,
            conflict_resolution_policy=spec.conflict_resolution_policy,
        ),
        environment=StrategyEnvironmentProfile(
            runtime_readiness=spec.runtime_readiness,
            market_regime_tags=list(spec.market_regime_tags or []),
            preferred_environment=list(spec.preferred_environment or []),
            forbidden_environment=list(spec.forbidden_environment or []),
        ),
        created_at=spec.created_at,
        updated_at=spec.updated_at,
    )


def _to_strategy_version_read(version: StrategyVersion) -> StrategyVersionRead:
    return StrategyVersionRead(
        id=version.id,
        spec_id=version.spec_id,
        version_no=version.version_no,
        version_code=version.version_code,
        enabled=version.enabled,
        is_active=version.is_active,
        compiler_payload=dict(version.compiler_payload or {}),
        capabilities=StrategyDefinitionCapabilities(
            trading_constraints=dict(version.trading_constraints or {}),
            allowed_order_types=list(version.allowed_order_types or []),
            entry_style_constraints=dict(version.entry_style_constraints or {}),
            symbol_trading_restrictions=dict(version.symbol_trading_restrictions or {}),
            execution_mode_override=dict(version.execution_mode_override or {}),
        ),
        governance=StrategyExecutionGovernance(
            strategy_priority=version.strategy_priority,
            guard_priority=version.guard_priority,
            conflict_resolution_policy=version.conflict_resolution_policy,
        ),
        environment=StrategyEnvironmentProfile(
            runtime_readiness=version.runtime_readiness,
            market_regime_tags=list(version.market_regime_tags or []),
            preferred_environment=list(version.preferred_environment or []),
            forbidden_environment=list(version.forbidden_environment or []),
        ),
        created_at=version.created_at,
        updated_at=version.updated_at,
    )


def to_strategy_parameter_set_payload(
    record: StrategyParameterSet,
) -> StrategyParameterSetPayload:
    return StrategyParameterSetPayload(
        scope_level=record.scope_level,
        scope_key=_display_scope_key(record.scope_level, record.scope_key),
        param_key=record.param_key,
        param_value=dict(record.param_value or {}),
        environment=StrategyEnvironmentProfile(
            runtime_readiness=record.runtime_readiness,
            market_regime_tags=list(record.market_regime_tags or []),
            preferred_environment=list(record.preferred_environment or []),
            forbidden_environment=list(record.forbidden_environment or []),
        ),
        priority=record.priority,
        enabled=record.enabled,
    )


def to_strategy_data_requirement_payload(
    record: StrategyDataRequirement,
) -> StrategyDataRequirementPayload:
    return StrategyDataRequirementPayload(
        requirement_key=record.requirement_key,
        scope_level=record.scope_level,
        scope_key=_display_scope_key(record.scope_level, record.scope_key),
        requirement_spec=dict(record.requirement_spec or {}),
        environment=StrategyEnvironmentProfile(
            runtime_readiness=record.runtime_readiness,
            market_regime_tags=list(record.market_regime_tags or []),
            preferred_environment=list(record.preferred_environment or []),
            forbidden_environment=list(record.forbidden_environment or []),
        ),
        enabled=record.enabled,
    )


def to_strategy_extension_binding_payload(
    record: StrategyExtensionBinding,
) -> StrategyExtensionBindingPayload:
    return StrategyExtensionBindingPayload(
        extension_point=record.extension_point,
        extension_ref=record.extension_ref,
        scope_level=record.scope_level,
        scope_key=_display_scope_key(record.scope_level, record.scope_key),
        binding_config=dict(record.binding_config or {}),
        environment=StrategyEnvironmentProfile(
            runtime_readiness=record.runtime_readiness,
            market_regime_tags=list(record.market_regime_tags or []),
            preferred_environment=list(record.preferred_environment or []),
            forbidden_environment=list(record.forbidden_environment or []),
        ),
        governance=StrategyExecutionGovernance(
            strategy_priority=record.strategy_priority,
            guard_priority=record.guard_priority,
            conflict_resolution_policy=record.conflict_resolution_policy,
        ),
        enabled=record.enabled,
    )


def _normalize_scope_key(scope_level: str, scope_key: str | None) -> str | None:
    if scope_level == STRATEGY_SCOPE_GLOBAL:
        return STRATEGY_SCOPE_GLOBAL_KEY
    normalized = (scope_key or "").strip()
    if not normalized:
        raise StrategyRegistryValidationError(
            f"scope_level '{scope_level}' 必须提供非空 scope_key"
        )
    return normalized


def _display_scope_key(scope_level: str, scope_key: str | None) -> str | None:
    if scope_level == STRATEGY_SCOPE_GLOBAL and scope_key == STRATEGY_SCOPE_GLOBAL_KEY:
        return None
    return scope_key
