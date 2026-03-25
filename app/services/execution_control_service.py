from __future__ import annotations

from typing import Any

from sqlalchemy import or_, select

from app.db.base import SessionLocal
from app.db.models import (
    ExecutionControlActionLog,
    ExecutionControlRule,
    EXECUTION_CONTROL_RULE_STATUS_ACTIVE,
    EXECUTION_CONTROL_RULE_TYPE_FREEZE_SCOPE,
    EXECUTION_CONTROL_RULE_TYPE_MANUAL_ONLY,
    EXECUTION_CONTROL_RULE_TYPE_MODE_OVERRIDE,
    EXECUTION_CONTROL_RULE_TYPE_OBSERVE_ONLY,
    STRATEGY_SCOPE_GLOBAL,
    STRATEGY_SCOPE_GLOBAL_KEY,
)
from app.schemas.execution import ExecutionControlRuleRead, ExecutionControlRuleWrite


class ExecutionControlService:
    def list_rules(self) -> list[ExecutionControlRuleRead]:
        with SessionLocal() as session:
            rows = (
                session.execute(
                    select(ExecutionControlRule).order_by(
                        ExecutionControlRule.created_at.desc(),
                        ExecutionControlRule.id.desc(),
                    )
                )
                .scalars()
                .all()
            )
            return [_to_control_rule_read(item) for item in rows]

    def create_or_update_rule(
        self,
        *,
        payload: ExecutionControlRuleWrite,
    ) -> ExecutionControlRuleRead:
        with SessionLocal() as session:
            row = session.execute(
                select(ExecutionControlRule).where(
                    ExecutionControlRule.rule_type == payload.rule_type,
                    ExecutionControlRule.apply_scope == payload.apply_scope,
                    ExecutionControlRule.scope_level == payload.scope_level,
                    ExecutionControlRule.scope_key == payload.scope_key,
                )
            ).scalar_one_or_none()

            if row is None:
                row = ExecutionControlRule(
                    orchestration_run_id=payload.orchestration_run_id,
                    rule_type=payload.rule_type,
                    apply_scope=payload.apply_scope,
                    scope_level=payload.scope_level,
                    scope_key=payload.scope_key,
                    status=payload.status,
                    mode_override=payload.mode_override,
                    reason=payload.reason,
                    raw_payload_json=dict(payload.payload),
                )
                session.add(row)
                session.flush()
            else:
                row.orchestration_run_id = payload.orchestration_run_id
                row.status = payload.status
                row.mode_override = payload.mode_override
                row.reason = payload.reason
                row.raw_payload_json = dict(payload.payload)

            self.record_action(
                session=session,
                rule_id=row.id,
                orchestration_run_id=payload.orchestration_run_id,
                action="upsert_rule",
                action_status="applied",
                reason=payload.reason,
                raw_payload={
                    "rule_type": payload.rule_type,
                    "scope_level": payload.scope_level,
                    "scope_key": payload.scope_key,
                },
            )

            session.commit()
            session.refresh(row)
            return _to_control_rule_read(row)

    def resolve_flags(
        self,
        *,
        session,
        scope_level: str,
        scope_key: str,
        apply_scope: str = "execution",
    ) -> dict[str, Any]:
        rows = (
            session.execute(
                select(ExecutionControlRule)
                .where(
                    ExecutionControlRule.status == EXECUTION_CONTROL_RULE_STATUS_ACTIVE,
                    or_(
                        ExecutionControlRule.apply_scope == apply_scope,
                        ExecutionControlRule.apply_scope == "all",
                    ),
                    or_(
                        (
                            ExecutionControlRule.scope_level == STRATEGY_SCOPE_GLOBAL
                        )
                        & (ExecutionControlRule.scope_key == STRATEGY_SCOPE_GLOBAL_KEY),
                        (ExecutionControlRule.scope_level == scope_level)
                        & (ExecutionControlRule.scope_key == scope_key),
                    ),
                )
                .order_by(ExecutionControlRule.created_at.asc(), ExecutionControlRule.id.asc())
            )
            .scalars()
            .all()
        )

        flags: dict[str, Any] = {
            "freeze_scope": False,
            "observe_only": False,
            "manual_only": False,
            "mode_override": None,
            "matched_rule_ids": [],
        }
        for row in rows:
            flags["matched_rule_ids"].append(row.id)
            if row.rule_type == EXECUTION_CONTROL_RULE_TYPE_FREEZE_SCOPE:
                flags["freeze_scope"] = True
            elif row.rule_type == EXECUTION_CONTROL_RULE_TYPE_OBSERVE_ONLY:
                flags["observe_only"] = True
            elif row.rule_type == EXECUTION_CONTROL_RULE_TYPE_MANUAL_ONLY:
                flags["manual_only"] = True
            elif row.rule_type == EXECUTION_CONTROL_RULE_TYPE_MODE_OVERRIDE:
                flags["mode_override"] = row.mode_override or (
                    row.raw_payload_json or {}
                ).get("mode_override")

        return flags

    def record_action(
        self,
        *,
        session,
        action: str,
        action_status: str,
        reason: str | None,
        raw_payload: dict[str, Any],
        orchestration_run_id: int | None = None,
        rule_id: int | None = None,
    ) -> ExecutionControlActionLog:
        row = ExecutionControlActionLog(
            orchestration_run_id=orchestration_run_id,
            rule_id=rule_id,
            action=action,
            action_status=action_status,
            reason=reason,
            raw_payload_json=dict(raw_payload),
        )
        session.add(row)
        session.flush()
        return row


def _to_control_rule_read(item: ExecutionControlRule) -> ExecutionControlRuleRead:
    return ExecutionControlRuleRead(
        id=item.id,
        orchestration_run_id=item.orchestration_run_id,
        rule_type=item.rule_type,
        apply_scope=item.apply_scope,
        scope_level=item.scope_level,
        scope_key=item.scope_key,
        status=item.status,
        mode_override=item.mode_override,
        reason=item.reason,
        raw_payload_json=dict(item.raw_payload_json or {}),
        created_at=item.created_at,
        updated_at=item.updated_at,
    )
