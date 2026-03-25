from __future__ import annotations

from datetime import datetime, timedelta

from app.db.models import ExecutionIntent
from app.schemas.execution import OrderPlanStepPayload


class OrderPlanService:
    def build_steps(self, *, intent: ExecutionIntent) -> list[OrderPlanStepPayload]:
        action = (intent.decision_action or "").strip().lower()
        if intent.intent_status == "blocked":
            return [
                OrderPlanStepPayload(
                    step_kind="control_action",
                    step_index=0,
                    route_target=intent.route_target,
                    symbol=intent.symbol,
                    control_action="block_execution",
                    note="ExecutionIntent 被门禁或 control rule 阻断，不生成可提交订单。",
                    payload={
                        "intent_status": intent.intent_status,
                        "control_flags": dict(intent.control_flags_json or {}),
                    },
                )
            ]

        if action in {"force_exit", "block"}:
            return [
                OrderPlanStepPayload(
                    step_kind="force_exit_position",
                    step_index=0,
                    route_target=intent.route_target,
                    symbol=intent.symbol,
                    order_side="SELL",
                    order_type="MARKET",
                    quantity=100,
                    limit_price=None,
                    note="强制退出持仓。",
                    payload={"decision_action": intent.decision_action},
                )
            ]

        if action == "defer_entry":
            wait_minutes = int((intent.risk_limits_json or {}).get("defer_entry_minutes") or 3)
            wait_until = datetime.utcnow() + timedelta(minutes=wait_minutes)
            return [
                OrderPlanStepPayload(
                    step_kind="wait_until",
                    step_index=0,
                    route_target=intent.route_target,
                    symbol=intent.symbol,
                    wait_until_ts=wait_until,
                    note="延迟入场等待窗口。",
                    payload={"wait_minutes": wait_minutes},
                ),
                OrderPlanStepPayload(
                    step_kind="replace_order",
                    step_index=1,
                    route_target=intent.route_target,
                    symbol=intent.symbol,
                    order_side="BUY",
                    order_type="LIMIT",
                    quantity=100,
                    limit_price=None,
                    note="延迟窗口后替换订单参数并执行。",
                    payload={
                        "target_step_index": 2,
                        "replace_with": {
                            "order_side": "BUY",
                            "order_type": "LIMIT",
                            "quantity": 100,
                            "limit_price": (intent.risk_limits_json or {}).get("entry_price"),
                        },
                    },
                ),
                OrderPlanStepPayload(
                    step_kind="submit_order",
                    step_index=2,
                    route_target=intent.route_target,
                    symbol=intent.symbol,
                    order_side="BUY",
                    order_type="LIMIT",
                    quantity=100,
                    limit_price=None,
                    note="延迟窗口后的基准订单（可被 replace_order 替代）。",
                    payload={
                        "decision_action": intent.decision_action,
                        "stage": "initial_submit",
                    },
                ),
            ]

        if action == "reduce_position":
            return [
                OrderPlanStepPayload(
                    step_kind="submit_order",
                    step_index=0,
                    route_target=intent.route_target,
                    symbol=intent.symbol,
                    order_side="SELL",
                    order_type="LIMIT",
                    quantity=100,
                    limit_price=None,
                    note="按降仓策略提交减仓单。",
                    payload={"decision_action": intent.decision_action},
                ),
                OrderPlanStepPayload(
                    step_kind="cancel_order",
                    step_index=1,
                    route_target=intent.route_target,
                    symbol=intent.symbol,
                    note="保守路径：后续控制面可取消未成交减仓单。",
                    payload={
                        "target_step_index": 0,
                        "reason": "reduce_position_guardrail",
                    },
                )
            ]

        if action in {"allow_entry", "throttle_size", "buy", "enter"}:
            return [
                OrderPlanStepPayload(
                    step_kind="submit_order",
                    step_index=0,
                    route_target=intent.route_target,
                    symbol=intent.symbol,
                    order_side="BUY",
                    order_type="LIMIT",
                    quantity=100,
                    limit_price=None,
                    note="提交纸面试探买单。",
                    payload={"decision_action": intent.decision_action},
                )
            ]

        return [
            OrderPlanStepPayload(
                step_kind="control_action",
                step_index=0,
                route_target=intent.route_target,
                symbol=intent.symbol,
                control_action="observe",
                note="未识别执行动作，默认控制面观察。",
                payload={"decision_action": intent.decision_action},
            )
        ]
