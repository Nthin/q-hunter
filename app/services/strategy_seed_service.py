from __future__ import annotations

import math
from dataclasses import dataclass

from sqlalchemy import func, select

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
    "daily_kline",
    "northbound_flow",
    "announcement_event",
    "dragon_tiger",
)
_SUPPORTED_POLICY_HINTS = ("ALLOW", "DEFER", "THROTTLE", "BLOCK")

# Old cartesian-product code prefix for migration detection
_OLD_BUILTIN_CODE_PREFIX = "builtin."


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
    core_factor: str | None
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
            # Migrate: disable old cartesian-product seeds
            _deprecate_old_seeds(session)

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


_NEW_BUILTIN_CODES = {
    "hf_cancel_avoid",
    "book_flicker_avoid",
    "ofi_rebound_income",
    "vpin_momentum_income",
    "breakout_follow_income",
    "reversal_rebound_income",
    "volume_surge_follow_income",
    "panic_oversold_income",
    "index_rebalance_income",
    "stat_arb_lag_income",
    "northbound_track_income",
    "announcement_event_income",
    "dragon_tiger_track_income",
}


def _deprecate_old_seeds(session) -> int:
    """Disable old cartesian-product builtin seeds that are not in the new set."""
    old_specs = session.execute(
        select(StrategySpec).where(
            StrategySpec.is_builtin.is_(True),
            StrategySpec.code.like(f"{_OLD_BUILTIN_CODE_PREFIX}%"),
            StrategySpec.code.notin_(_NEW_BUILTIN_CODES),
        )
    ).scalars().all()
    count = 0
    for spec in old_specs:
        if spec.enabled:
            spec.enabled = False
            count += 1
    if count:
        session.flush()
    return count


def _build_builtin_blueprints() -> list[_BuiltinSpecBlueprint]:
    return [
        _BuiltinSpecBlueprint(
            code="hf_cancel_avoid",
            name="高频报撤规避策略",
            category="avoid",
            avoid_role="hard_blocker",
            event_type_code="book_flicker",
            policy_hint="BLOCK",
            strategy_family="hf_microstructure",
            strategy_template="cancel_rate_guard",
            description="检测高频报撤行为（CancelRate 异常 + OrderFlowToxicity 升高），触发交易阻断。",
            core_factor="CancelRate, OrderFlowToxicity",
            strategy_priority=10,
            guard_priority=10,
            compiler_payload=_build_v2_compiler_payload(
                {
                    "action_map": {"BLOCK": "block_order"},
                    "entry_delay_minutes": 0,
                    "planned_holding_minutes": 30,
                    "base_edge_bps": 0.0,
                    "max_target_position_pct": 0.0,
                    "factors": ["CancelRate", "OrderFlowToxicity"],
                    "thresholds": {"cancel_rate_pct": 0.6, "toxicity_z": 2.0},
                },
                entry_conditions=[
                    {"field": "cancel_rate_pct", "op": ">=", "value": 0.6},
                    {"field": "toxicity_z", "op": ">=", "value": 2.0},
                ],
                exit_rules={"mode": "fixed", "max_holding_days": 1, "trailing_stop_pct": 0.0, "take_profit_pct": 0.0, "stop_loss_pct": 0.0},
                position_sizing={"mode": "fixed_pct", "target_pct": 0.0, "max_pct": 0.0},
                risk_control={"max_daily_trades": 10, "max_concurrent_positions": 0, "cooldown_bars": 5},
            ),
            trading_constraints={"max_target_position_pct": 0.0, "requires_manual_review": True},
            allowed_order_types=[],
            entry_style_constraints={"delay_minutes": 0},
            symbol_trading_restrictions={"allow_all_symbols": True, "blocked_symbols": []},
            execution_mode_override={"mode": "paper", "block_execution": True},
        ),
        _BuiltinSpecBlueprint(
            code="book_flicker_avoid",
            name="盘口闪烁规避策略",
            category="avoid",
            avoid_role="hard_blocker",
            event_type_code="book_flicker",
            policy_hint="BLOCK",
            strategy_family="hf_microstructure",
            strategy_template="flicker_guard",
            description="检测盘口闪烁（BookFlickerScore 异常 + SpreadVolatility 升高），触发交易阻断。",
            core_factor="BookFlickerScore, SpreadVolatility",
            strategy_priority=10,
            guard_priority=10,
            compiler_payload=_build_v2_compiler_payload(
                {
                    "action_map": {"BLOCK": "block_order"},
                    "entry_delay_minutes": 0,
                    "planned_holding_minutes": 30,
                    "base_edge_bps": 0.0,
                    "max_target_position_pct": 0.0,
                    "factors": ["BookFlickerScore", "SpreadVolatility"],
                    "thresholds": {"flicker_score": 0.7, "spread_vol_z": 2.5},
                },
                entry_conditions=[
                    {"field": "flicker_score", "op": ">=", "value": 0.7},
                    {"field": "spread_vol_z", "op": ">=", "value": 2.5},
                ],
                exit_rules={"mode": "fixed", "max_holding_days": 1, "trailing_stop_pct": 0.0, "take_profit_pct": 0.0, "stop_loss_pct": 0.0},
                position_sizing={"mode": "fixed_pct", "target_pct": 0.0, "max_pct": 0.0},
                risk_control={"max_daily_trades": 10, "max_concurrent_positions": 0, "cooldown_bars": 5},
            ),
            trading_constraints={"max_target_position_pct": 0.0, "requires_manual_review": True},
            allowed_order_types=[],
            entry_style_constraints={"delay_minutes": 0},
            symbol_trading_restrictions={"allow_all_symbols": True, "blocked_symbols": []},
            execution_mode_override={"mode": "paper", "block_execution": True},
        ),
        _BuiltinSpecBlueprint(
            code="ofi_rebound_income",
            name="OFI 回补获利策略",
            category="income",
            avoid_role=None,
            event_type_code="imbalance_spike",
            policy_hint="ALLOW",
            strategy_family="order_flow",
            strategy_template="ofi_rebound",
            description="利用 OFI（Order Flow Imbalance）极端偏离后的均值回归特征，在失衡修复阶段入场获利。",
            core_factor="OFI",
            strategy_priority=100,
            guard_priority=100,
            compiler_payload=_build_v2_compiler_payload(
                {
                    "action_map": {"ALLOW": "submit_order"},
                    "entry_delay_minutes": 5,
                    "planned_holding_minutes": 60,
                    "base_edge_bps": 18.0,
                    "max_target_position_pct": 0.3,
                    "factors": ["OFI"],
                    "thresholds": {"ofi_z": -2.0},
                },
                entry_conditions=[{"field": "ofi_z", "op": "<=", "value": -2.0}],
                exit_rules={"mode": "dynamic", "max_holding_days": 5, "trailing_stop_pct": 0.04, "take_profit_pct": 0.06, "stop_loss_pct": 0.02},
                position_sizing={"mode": "fixed_pct", "target_pct": 0.15, "max_pct": 0.3},
            ),
            trading_constraints={"max_target_position_pct": 0.3, "requires_manual_review": False},
            allowed_order_types=["LIMIT", "MARKET"],
            entry_style_constraints={"delay_minutes": 5},
            symbol_trading_restrictions={"allow_all_symbols": True, "blocked_symbols": []},
            execution_mode_override={"mode": "paper", "block_execution": False},
        ),
        _BuiltinSpecBlueprint(
            code="vpin_momentum_income",
            name="VPIN 动量跟随策略",
            category="income",
            avoid_role=None,
            event_type_code="trade_intensity_spike",
            policy_hint="ALLOW",
            strategy_family="order_flow",
            strategy_template="vpin_momentum",
            description="利用 VPIN 和 TradeIntensity 信号捕捉知情交易驱动的动量行情。",
            core_factor="VPIN, TradeIntensity",
            strategy_priority=100,
            guard_priority=100,
            compiler_payload=_build_v2_compiler_payload(
                {
                    "action_map": {"ALLOW": "submit_order"},
                    "entry_delay_minutes": 3,
                    "planned_holding_minutes": 45,
                    "base_edge_bps": 26.0,
                    "max_target_position_pct": 0.3,
                    "factors": ["VPIN", "TradeIntensity"],
                    "thresholds": {"vpin": 0.7, "intensity_z": 2.0},
                },
                entry_conditions=[
                    {"field": "vpin", "op": ">=", "value": 0.7},
                    {"field": "intensity_z", "op": ">=", "value": 2.0},
                ],
                exit_rules={"mode": "dynamic", "max_holding_days": 5, "trailing_stop_pct": 0.0, "take_profit_pct": 0.08, "stop_loss_pct": 0.03},
                position_sizing={"mode": "fixed_pct", "target_pct": 0.15, "max_pct": 0.3},
            ),
            trading_constraints={"max_target_position_pct": 0.3, "requires_manual_review": False},
            allowed_order_types=["LIMIT", "MARKET"],
            entry_style_constraints={"delay_minutes": 3},
            symbol_trading_restrictions={"allow_all_symbols": True, "blocked_symbols": []},
            execution_mode_override={"mode": "paper", "block_execution": False},
        ),
        _BuiltinSpecBlueprint(
            code="breakout_follow_income",
            name="日K突破跟随策略",
            category="income",
            avoid_role=None,
            event_type_code="daily_kline",
            policy_hint="ALLOW",
            strategy_family="technical_daily",
            strategy_template="breakout_follow",
            description="基于日K线突破百分比和成交量比率，跟随突破方向入场。",
            core_factor="BreakoutPct, VolumeRatio",
            strategy_priority=100,
            guard_priority=100,
            compiler_payload=_build_v2_compiler_payload(
                {
                    "action_map": {"ALLOW": "submit_order"},
                    "entry_delay_minutes": 0,
                    "planned_holding_minutes": 240,
                    "base_edge_bps": 15.0,
                    "max_target_position_pct": 0.2,
                    "factors": ["BreakoutPct", "VolumeRatio"],
                    "thresholds": {"breakout_pct": 0.03, "volume_ratio": 1.5},
                },
                entry_conditions=[
                    {"field": "breakout_pct", "op": ">=", "value": 0.03},
                    {"field": "volume_ratio", "op": ">=", "value": 1.5},
                ],
                exit_rules={"mode": "dynamic", "max_holding_days": 10, "trailing_stop_pct": 0.05, "take_profit_pct": 0.08, "stop_loss_pct": 0.03},
                position_sizing={"mode": "fixed_pct", "target_pct": 0.1, "max_pct": 0.15},
                event_binding={"event_type": "daily_kline", "event_subtype": "breakout"},
            ),
            trading_constraints={"max_target_position_pct": 0.2, "requires_manual_review": False},
            allowed_order_types=["LIMIT"],
            entry_style_constraints={"delay_minutes": 0},
            symbol_trading_restrictions={"allow_all_symbols": True, "blocked_symbols": []},
            execution_mode_override={"mode": "paper", "block_execution": False},
        ),
        _BuiltinSpecBlueprint(
            code="reversal_rebound_income",
            name="日K反转回补策略",
            category="income",
            avoid_role=None,
            event_type_code="daily_kline",
            policy_hint="ALLOW",
            strategy_family="technical_daily",
            strategy_template="reversal_rebound",
            description="基于日K线回撤幅度和反转实体比率，在超跌反弹阶段入场。",
            core_factor="DrawdownPct, ReversalBodyPct",
            strategy_priority=100,
            guard_priority=100,
            compiler_payload=_build_v2_compiler_payload(
                {
                    "action_map": {"ALLOW": "submit_order"},
                    "entry_delay_minutes": 0,
                    "planned_holding_minutes": 240,
                    "base_edge_bps": 12.0,
                    "max_target_position_pct": 0.2,
                    "factors": ["DrawdownPct", "ReversalBodyPct"],
                    "thresholds": {"drawdown_pct": -0.05, "reversal_body_pct": 0.06},
                },
                entry_conditions=[
                    {"field": "drawdown_pct", "op": "<=", "value": -0.05},
                    {"field": "reversal_body_pct", "op": ">=", "value": 0.06},
                ],
                exit_rules={"mode": "dynamic", "max_holding_days": 8, "trailing_stop_pct": 0.0, "take_profit_pct": 0.06, "stop_loss_pct": 0.04},
                position_sizing={"mode": "fixed_pct", "target_pct": 0.1, "max_pct": 0.15},
                event_binding={"event_type": "daily_kline", "event_subtype": "reversal"},
            ),
            trading_constraints={"max_target_position_pct": 0.2, "requires_manual_review": False},
            allowed_order_types=["LIMIT"],
            entry_style_constraints={"delay_minutes": 0},
            symbol_trading_restrictions={"allow_all_symbols": True, "blocked_symbols": []},
            execution_mode_override={"mode": "paper", "block_execution": False},
        ),
        _BuiltinSpecBlueprint(
            code="volume_surge_follow_income",
            name="日K放量异动跟随策略",
            category="income",
            avoid_role=None,
            event_type_code="daily_kline",
            policy_hint="ALLOW",
            strategy_family="technical_daily",
            strategy_template="abnormal_activity_follow",
            description="基于日K线放量倍数、振幅和涨跌幅绝对值，跟随放量异动方向入场。",
            core_factor="VolumeRatio, Amplitude, AbsChangePct",
            strategy_priority=100,
            guard_priority=100,
            compiler_payload=_build_v2_compiler_payload(
                {
                    "action_map": {"ALLOW": "submit_order"},
                    "entry_delay_minutes": 0,
                    "planned_holding_minutes": 240,
                    "base_edge_bps": 15.0,
                    "max_target_position_pct": 0.2,
                    "factors": ["VolumeRatio", "Amplitude", "AbsChangePct"],
                    "thresholds": {
                        "volume_ratio": 2.5,
                        "amplitude": 4.0,
                        "abs_change_pct": 1.5,
                    },
                },
                entry_conditions=[
                    {"field": "volume_ratio", "op": ">=", "value": 2.5},
                    {"field": "amplitude", "op": ">=", "value": 4.0},
                    {"field": "abs_change_pct", "op": ">=", "value": 1.5},
                ],
                exit_rules={"mode": "dynamic", "max_holding_days": 5, "trailing_stop_pct": 0.0, "take_profit_pct": 0.06, "stop_loss_pct": 0.03},
                position_sizing={"mode": "fixed_pct", "target_pct": 0.1, "max_pct": 0.15},
                event_binding={"event_type": "daily_kline", "event_subtype": "volume_surge"},
            ),
            trading_constraints={"max_target_position_pct": 0.2, "requires_manual_review": False},
            allowed_order_types=["LIMIT"],
            entry_style_constraints={"delay_minutes": 0},
            symbol_trading_restrictions={"allow_all_symbols": True, "blocked_symbols": []},
            execution_mode_override={"mode": "paper", "block_execution": False},
        ),
        _BuiltinSpecBlueprint(
            code="panic_oversold_income",
            name="恐慌超跌反弹策略",
            category="income",
            avoid_role=None,
            event_type_code="daily_kline",
            policy_hint="ALLOW",
            strategy_family="technical_daily",
            strategy_template="panic_reversal",
            description="捕捉超跌恐慌后的技术反弹机会，NLP 情绪条件仅做预留字段。",
            core_factor="RSI, NLP",
            strategy_priority=90,
            guard_priority=90,
            compiler_payload=_build_v2_compiler_payload(
                {
                    "action_map": {"ALLOW": "submit_order"},
                    "entry_delay_minutes": 0,
                    "planned_holding_minutes": 240,
                    "base_edge_bps": 10.0,
                    "max_target_position_pct": 0.15,
                    "factors": ["RSI", "SentScore"],
                    "thresholds": {"rsi": 30.0, "sent_score": 0.55},
                },
                entry_conditions=[{"field": "rsi", "op": "<=", "value": 30.0}],
                exit_rules={"mode": "dynamic", "max_holding_days": 5, "trailing_stop_pct": 0.0, "take_profit_pct": 0.08, "stop_loss_pct": 0.04},
                position_sizing={"mode": "fixed_pct", "target_pct": 0.1, "max_pct": 0.2},
                event_binding={"event_type": "daily_kline", "event_subtype": "panic_oversold"},
            ),
            trading_constraints={"max_target_position_pct": 0.15, "requires_manual_review": False},
            allowed_order_types=["LIMIT"],
            entry_style_constraints={"delay_minutes": 0},
            symbol_trading_restrictions={"allow_all_symbols": True, "blocked_symbols": []},
            execution_mode_override={"mode": "paper", "block_execution": False},
        ),
        _BuiltinSpecBlueprint(
            code="index_rebalance_income",
            name="指数调仓择优策略",
            category="income",
            avoid_role=None,
            event_type_code="announcement_event",
            policy_hint="ALLOW",
            strategy_family="fundamental_event",
            strategy_template="index_rebalance",
            description="结合 PE、ROE、PB 分位过滤，在指数调仓相关事件中择优入场。",
            core_factor="PE, ROE, PB",
            strategy_priority=110,
            guard_priority=110,
            compiler_payload=_build_v2_compiler_payload(
                {
                    "action_map": {"ALLOW": "submit_order"},
                    "entry_delay_minutes": 0,
                    "planned_holding_minutes": 960,
                    "base_edge_bps": 10.0,
                    "max_target_position_pct": 0.15,
                    "factors": ["PE", "ROE", "PB"],
                    "thresholds": {
                        "pe_pct_rank": 0.4,
                        "roe_pct_rank": 0.6,
                        "pb_pct_rank": 0.4,
                    },
                },
                entry_conditions=[
                    {"field": "pe_pct_rank", "op": "<=", "value": 0.4},
                    {"field": "roe_pct_rank", "op": ">=", "value": 0.6},
                    {"field": "pb_pct_rank", "op": "<=", "value": 0.4},
                ],
                exit_rules={"mode": "dynamic", "max_holding_days": 20, "trailing_stop_pct": 0.0, "take_profit_pct": 0.10, "stop_loss_pct": 0.05},
                position_sizing={"mode": "fixed_pct", "target_pct": 0.08, "max_pct": 0.15},
                event_binding={"event_type": "announcement_event", "event_subtype": "index_rebalance"},
            ),
            trading_constraints={"max_target_position_pct": 0.15, "requires_manual_review": False},
            allowed_order_types=["LIMIT"],
            entry_style_constraints={"delay_minutes": 0},
            symbol_trading_restrictions={"allow_all_symbols": True, "blocked_symbols": []},
            execution_mode_override={"mode": "paper", "block_execution": False},
        ),
        _BuiltinSpecBlueprint(
            code="stat_arb_lag_income",
            name="统计套利滞后回归策略",
            category="income",
            avoid_role=None,
            event_type_code="daily_kline",
            policy_hint="ALLOW",
            strategy_family="stat_arb_daily",
            strategy_template="zscore_reversion",
            description="基于 Z-score 偏离的均值回归信号，在滞后修复阶段入场。",
            core_factor="Z-score",
            strategy_priority=80,
            guard_priority=80,
            compiler_payload=_build_v2_compiler_payload(
                {
                    "action_map": {"ALLOW": "submit_order"},
                    "entry_delay_minutes": 0,
                    "planned_holding_minutes": 480,
                    "base_edge_bps": 10.0,
                    "max_target_position_pct": 0.12,
                    "factors": ["ZScore"],
                    "thresholds": {"abs_zscore": 2.0},
                },
                entry_conditions=[{"field": "abs_zscore", "op": ">=", "value": 2.0}],
                exit_rules={"mode": "dynamic", "max_holding_days": 10, "trailing_stop_pct": 0.0, "take_profit_pct": 0.06, "stop_loss_pct": 0.03},
                position_sizing={"mode": "fixed_pct", "target_pct": 0.1, "max_pct": 0.15},
                event_binding={"event_type": "daily_kline", "event_subtype": "stat_arb_lag"},
            ),
            trading_constraints={"max_target_position_pct": 0.12, "requires_manual_review": False},
            allowed_order_types=["LIMIT"],
            entry_style_constraints={"delay_minutes": 0},
            symbol_trading_restrictions={"allow_all_symbols": True, "blocked_symbols": []},
            execution_mode_override={"mode": "paper", "block_execution": False},
        ),
        _BuiltinSpecBlueprint(
            code="northbound_track_income",
            name="北向资金跟踪策略",
            category="income",
            avoid_role=None,
            event_type_code="northbound_flow",
            policy_hint="ALLOW",
            strategy_family="cross_border_flow",
            strategy_template="northbound_tracking",
            description="跟踪北向资金净流入异常强度，捕捉跨境资金驱动机会。",
            core_factor="NorthFlow",
            strategy_priority=100,
            guard_priority=100,
            compiler_payload=_build_v2_compiler_payload(
                {
                    "action_map": {"ALLOW": "submit_order"},
                    "entry_delay_minutes": 0,
                    "planned_holding_minutes": 240,
                    "base_edge_bps": 10.0,
                    "max_target_position_pct": 0.2,
                    "factors": ["NorthFlow"],
                    "thresholds": {"net_inflow_z": 2.0},
                },
                entry_conditions=[{"field": "net_inflow_z", "op": ">=", "value": 2.0}],
                exit_rules={"mode": "dynamic", "max_holding_days": 10, "trailing_stop_pct": 0.0, "take_profit_pct": 0.08, "stop_loss_pct": 0.04},
                position_sizing={"mode": "fixed_pct", "target_pct": 0.1, "max_pct": 0.2},
                event_binding={"event_type": "northbound_flow", "event_subtype": "northbound_surge"},
            ),
            trading_constraints={"max_target_position_pct": 0.2, "requires_manual_review": False},
            allowed_order_types=["LIMIT"],
            entry_style_constraints={"delay_minutes": 0},
            symbol_trading_restrictions={"allow_all_symbols": True, "blocked_symbols": []},
            execution_mode_override={"mode": "paper", "block_execution": False},
        ),
        _BuiltinSpecBlueprint(
            code="announcement_event_income",
            name="公告事件情绪策略",
            category="income",
            avoid_role=None,
            event_type_code="announcement_event",
            policy_hint="ALLOW",
            strategy_family="event_driven",
            strategy_template="announcement_sentiment",
            description="基于公告事件文本情绪分数筛选机会，在正向情绪区间入场。",
            core_factor="SentScore",
            strategy_priority=95,
            guard_priority=95,
            compiler_payload=_build_v2_compiler_payload(
                {
                    "action_map": {"ALLOW": "submit_order"},
                    "entry_delay_minutes": 0,
                    "planned_holding_minutes": 720,
                    "base_edge_bps": 10.0,
                    "max_target_position_pct": 0.15,
                    "factors": ["SentScore"],
                    "thresholds": {"sent_score": 0.6},
                },
                entry_conditions=[{"field": "sent_score", "op": ">=", "value": 0.6}],
                exit_rules={"mode": "dynamic", "max_holding_days": 15, "trailing_stop_pct": 0.0, "take_profit_pct": 0.10, "stop_loss_pct": 0.05},
                position_sizing={"mode": "fixed_pct", "target_pct": 0.1, "max_pct": 0.15},
                event_binding={"event_type": "announcement_event", "event_subtype": "announcement_positive"},
            ),
            trading_constraints={"max_target_position_pct": 0.15, "requires_manual_review": False},
            allowed_order_types=["LIMIT"],
            entry_style_constraints={"delay_minutes": 0},
            symbol_trading_restrictions={"allow_all_symbols": True, "blocked_symbols": []},
            execution_mode_override={"mode": "paper", "block_execution": False},
        ),
        _BuiltinSpecBlueprint(
            code="dragon_tiger_track_income",
            name="龙虎榜机构跟踪策略",
            category="income",
            avoid_role=None,
            event_type_code="dragon_tiger",
            policy_hint="ALLOW",
            strategy_family="institutional_flow",
            strategy_template="dragon_tiger_tracking",
            description="跟踪龙虎榜机构行为强度，捕捉机构主导的短周期机会。",
            core_factor="InstitScore",
            strategy_priority=100,
            guard_priority=100,
            compiler_payload=_build_v2_compiler_payload(
                {
                    "action_map": {"ALLOW": "submit_order"},
                    "entry_delay_minutes": 0,
                    "planned_holding_minutes": 360,
                    "base_edge_bps": 10.0,
                    "max_target_position_pct": 0.18,
                    "factors": ["InstitScore"],
                    "thresholds": {"instit_score": 0.7},
                },
                entry_conditions=[{"field": "instit_score", "op": ">=", "value": 0.7}],
                exit_rules={"mode": "dynamic", "max_holding_days": 8, "trailing_stop_pct": 0.0, "take_profit_pct": 0.08, "stop_loss_pct": 0.04},
                position_sizing={"mode": "fixed_pct", "target_pct": 0.1, "max_pct": 0.2},
                event_binding={"event_type": "dragon_tiger", "event_subtype": "institution_net_buy"},
            ),
            trading_constraints={"max_target_position_pct": 0.18, "requires_manual_review": False},
            allowed_order_types=["LIMIT"],
            entry_style_constraints={"delay_minutes": 0},
            symbol_trading_restrictions={"allow_all_symbols": True, "blocked_symbols": []},
            execution_mode_override={"mode": "paper", "block_execution": False},
        ),
    ]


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
    spec.core_factor = blueprint.core_factor
    spec.conflict_resolution_policy = "highest_priority_wins"
    session.flush()
    return spec, created


def _upsert_version(
    session,
    spec: StrategySpec,
    blueprint: _BuiltinSpecBlueprint,
) -> tuple[StrategyVersion, bool]:
    version_code = "builtin-v2"
    version = session.execute(
        select(StrategyVersion).where(
            StrategyVersion.spec_id == spec.id,
            StrategyVersion.version_code == version_code,
        )
    ).scalar_one_or_none()

    created = False
    if version is None:
        max_version_no = session.execute(
            select(func.max(StrategyVersion.version_no)).where(
                StrategyVersion.spec_id == spec.id,
            )
        ).scalar_one_or_none()
        next_version_no = (int(max_version_no) + 1) if max_version_no is not None else 1

        version = StrategyVersion(
            spec_id=spec.id,
            version_no=next_version_no,
            version_code=version_code,
        )
        session.add(version)
        created = True

    builtin_v1_versions = session.execute(
        select(StrategyVersion).where(
            StrategyVersion.spec_id == spec.id,
            StrategyVersion.version_code == "builtin-v1",
        )
    ).scalars().all()
    for builtin_v1 in builtin_v1_versions:
        builtin_v1.is_active = False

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


def _minutes_to_holding_days(planned_holding_minutes: int | float | None) -> int:
    if planned_holding_minutes is None:
        return 1

    try:
        minutes = float(planned_holding_minutes)
    except (TypeError, ValueError):
        return 1

    if minutes <= 0:
        return 1
    return max(1, math.ceil(minutes / 240.0))


def _build_v2_compiler_payload(
    base_payload: dict,
    *,
    entry_conditions: list[dict],
    entry_logic: str = "AND",
    exit_rules: dict | None = None,
    position_sizing: dict | None = None,
    risk_control: dict | None = None,
    event_binding: dict | None = None,
) -> dict:
    payload = dict(base_payload)
    max_target_position_pct = float(payload.get("max_target_position_pct", 0.0) or 0.0)

    default_exit_rules = {
        "mode": "fixed",
        "max_holding_days": _minutes_to_holding_days(
            payload.get("planned_holding_minutes")
        ),
        "trailing_stop_pct": 0.0,
        "take_profit_pct": 0.0,
        "stop_loss_pct": 0.0,
    }
    default_position_sizing = {
        "mode": "fixed_pct",
        "target_pct": max_target_position_pct,
        "max_pct": max_target_position_pct,
    }
    default_risk_control = {
        "max_daily_trades": 5,
        "max_concurrent_positions": 3,
        "cooldown_bars": 2,
    }

    payload.update(
        {
            "formula_version": "v2",
            "entry_rules": {
                "conditions": entry_conditions,
                "logic": entry_logic,
            },
            "exit_rules": exit_rules if exit_rules is not None else default_exit_rules,
            "position_sizing": position_sizing if position_sizing is not None else default_position_sizing,
            "risk_control": risk_control if risk_control is not None else default_risk_control,
        }
    )

    if event_binding is not None:
        payload["event_binding"] = event_binding

    return payload
