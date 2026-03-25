from sqlalchemy.exc import SQLAlchemyError

from app.db.models import EventInstance
from app.schemas.signals import EventSignalResponse
from app.schemas.strategy import StrategyPlan
from app.services.strategy_compiler_service import StrategyCompilerService
from app.services.strategy_registry_service import StrategyRegistryService


class StrategyService:
    def __init__(
        self,
        registry_service: StrategyRegistryService | None = None,
        compiler_service: StrategyCompilerService | None = None,
    ) -> None:
        self._registry_service = registry_service or StrategyRegistryService()
        self._compiler_service = compiler_service or StrategyCompilerService()

    def build_plan(
        self,
        event: EventInstance,
        signal: EventSignalResponse,
    ) -> StrategyPlan:
        builtin_plan = self._try_build_plan_with_builtin_spec(event=event, signal=signal)
        if builtin_plan is not None:
            return builtin_plan

        return self._build_plan_with_legacy_mapping(event=event, signal=signal)

    def build_plan_from_snapshot(
        self,
        *,
        event_id: int,
        symbol: str,
        operation_profile: str,
        strategy_family: str,
        strategy_template: str,
        strategy_name: str,
        action: str,
        policy_hint: str,
        target_position_pct: float,
        entry_delay_minutes: int,
        planned_holding_minutes: int,
        expected_edge_bps: float,
        confidence: float,
        rationale: str,
    ) -> StrategyPlan:
        return StrategyPlan(
            event_id=event_id,
            symbol=symbol,
            operation_profile=operation_profile,
            strategy_family=strategy_family,
            strategy_template=strategy_template,
            strategy_name=strategy_name,
            action=action,
            policy_hint=policy_hint,
            target_position_pct=target_position_pct,
            entry_delay_minutes=entry_delay_minutes,
            planned_holding_minutes=planned_holding_minutes,
            expected_edge_bps=expected_edge_bps,
            confidence=confidence,
            rationale=rationale,
        )

    def _try_build_plan_with_builtin_spec(
        self,
        *,
        event: EventInstance,
        signal: EventSignalResponse,
    ) -> StrategyPlan | None:
        try:
            matched = self._registry_service.resolve_builtin_spec(
                event_type_code=event.event_type_code,
                policy_hint=signal.policy_hint,
            )
        except SQLAlchemyError:
            return None

        if matched is None:
            return None

        spec, version = matched
        parameter_set, data_requirements, extension_bindings = (
            self._registry_service.get_compile_inputs(version_id=version.id)
        )
        compiled_strategy = self._compiler_service.compile_strategy(
            spec=spec,
            version=version,
            parameter_set=parameter_set,
            data_requirements=data_requirements,
            extension_bindings=extension_bindings,
        )
        return self._compiler_service.compile_plan(
            event=event,
            signal=signal,
            spec=spec,
            version=version,
            compiled_strategy=compiled_strategy,
        )

    def _build_plan_with_legacy_mapping(
        self,
        *,
        event: EventInstance,
        signal: EventSignalResponse,
    ) -> StrategyPlan:
        operation_profile = resolve_operation_profile(
            event_type=event.event_type_code,
            algo_intensity_score=signal.algo_intensity_score,
            toxicity_score=signal.toxicity_score,
            weak_label_hit=event.weak_label_hit,
        )
        strategy_family = resolve_strategy_family(
            event_type=event.event_type_code,
            policy_hint=signal.policy_hint,
        )
        strategy_template = resolve_strategy_template(
            operation_profile=operation_profile,
            policy_hint=signal.policy_hint,
        )
        action = _resolve_action(signal.policy_hint)
        target_position_pct = _resolve_target_position_pct(
            policy_hint=signal.policy_hint,
            risk_score=signal.risk_score,
        )
        entry_delay_minutes = _resolve_entry_delay_minutes(signal.policy_hint)
        planned_holding_minutes = _resolve_holding_minutes(event.event_type_code)
        confidence = round(max(signal.risk_score, signal.algo_intensity_score), 4)
        expected_edge_bps = _resolve_expected_edge_bps(
            event_type=event.event_type_code,
            policy_hint=signal.policy_hint,
            risk_score=signal.risk_score,
        )
        rationale = _build_rationale(
            event_type=event.event_type_code,
            operation_profile=operation_profile,
            strategy_template=strategy_template,
            action=action,
            policy_hint=signal.policy_hint,
            risk_score=signal.risk_score,
        )

        return StrategyPlan(
            event_id=event.id,
            symbol=event.symbol,
            operation_profile=operation_profile,
            strategy_family=strategy_family,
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


def resolve_operation_profile(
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


def resolve_strategy_family(event_type: str, policy_hint: str) -> str:
    if event_type == "book_flicker":
        return "反试探跟随" if policy_hint != "BLOCK" else "流动性规避"
    if event_type == "imbalance_spike":
        return "失衡回摆" if policy_hint != "BLOCK" else "压强规避"
    if event_type == "trade_intensity_spike":
        return "脉冲衰减" if policy_hint != "THROTTLE" else "脉冲降频"
    return "事件响应"


def resolve_strategy_template(operation_profile: str, policy_hint: str) -> str:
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


def _resolve_action(policy_hint: str) -> str:
    if policy_hint == "BLOCK":
        return "阻断交易并人工复核"
    if policy_hint == "THROTTLE":
        return "降低参与率并轻仓观察"
    if policy_hint == "DEFER":
        return "延后入场等待确认"
    return "允许试探性小仓位执行"


def _resolve_target_position_pct(policy_hint: str, risk_score: float) -> float:
    if policy_hint == "BLOCK":
        return 0.0
    if policy_hint == "THROTTLE":
        return round(max(0.1, 0.45 - risk_score * 0.2), 2)
    if policy_hint == "DEFER":
        return round(max(0.18, 0.35 - risk_score * 0.1), 2)
    return round(min(0.3, 0.22 + (0.45 - risk_score) * 0.08), 2)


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
    event_type: str,
    policy_hint: str,
    risk_score: float,
) -> float:
    if policy_hint == "BLOCK":
        return 0.0

    base_edge = {
        "book_flicker": 12.0,
        "imbalance_spike": 18.0,
        "trade_intensity_spike": 26.0,
    }.get(event_type, 10.0)

    multiplier = {
        "ALLOW": 1.0,
        "DEFER": 0.82,
        "THROTTLE": 0.68,
    }.get(policy_hint, 0.0)
    adjusted = base_edge * multiplier * max(0.35, 1.02 - risk_score * 0.45)
    return round(adjusted, 2)


def _build_rationale(
    event_type: str,
    operation_profile: str,
    strategy_template: str,
    action: str,
    policy_hint: str,
    risk_score: float,
) -> str:
    return (
        f"已识别为 {operation_profile}，对应事件类型为 {event_type}。"
        f"当前风险分为 {risk_score:.2f}，匹配 {strategy_template}，建议：{action}。"
        f"执行口径按照 {policy_hint} 档位控制仓位、延迟与持有时长。"
    )
