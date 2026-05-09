"""单元测试：Phase B-14 avoid 策略级严重度分级（差距报告 2.4 止血）。

覆盖 4 个层面：

1. StrategyMeta 层：``avoid_severity`` 字段默认值与各策略精确标注：
   - ``regulatory_risk_suppression`` → ``"hard_exit"``（PRD hard avoid 第一闸）
   - 其它 4 个 enabled avoid → ``"block_only"``（默认值）
   - hunt 策略 ``avoid_severity`` 默认 ``"block_only"``（字段存在但无实际意义）
2. aggregator 层：``hard_exit_avoid_codes`` 参数的完整分级矩阵语义。
3. strategy_runtime helper：``_collect_hard_exit_avoid_codes`` 从注册表派生集合。
4. 回归：未传入 ``hard_exit_avoid_codes`` 时保持历史行为（向后兼容）。
"""

from __future__ import annotations

from app.domain.strategies.base import (
    StrategyCategory,
    StrategyResult,
    StrategyResultStatus,
    StrategyStatus,
)
from app.domain.strategies.registry import get_registry
from app.domain.strategies.signal_aggregator import (
    ActionVerdict,
    aggregate_signals,
)
from app.services.strategy_runtime import _collect_hard_exit_avoid_codes


# ---------------------------------------------------------------------------
# 工厂
# ---------------------------------------------------------------------------


def _triggered_avoid(code: str, score: float = 0.7) -> StrategyResult:
    return StrategyResult(
        strategy_code=code,
        symbol="600000",
        trade_date="2026-05-08",
        status=StrategyResultStatus.TRIGGERED,
        score=score,
    )


def _missing_avoid(code: str) -> StrategyResult:
    return StrategyResult(
        strategy_code=code,
        symbol="600000",
        trade_date="2026-05-08",
        status=StrategyResultStatus.MISSING_DATA,
    )


def _aggregate(avoids, *, policy="block_only", has_position=False, hard_exit_codes=None):
    return aggregate_signals(
        symbol="600000",
        trade_date="2026-05-08",
        hunt_results=[],
        avoid_results=avoids,
        avoid_policy=policy,
        has_position=has_position,
        hard_exit_avoid_codes=hard_exit_codes,
    )


# ===========================================================================
# 1. StrategyMeta 层：字段标注
# ===========================================================================


def test_registry_regulatory_risk_is_hard_exit():
    """监管风险规避必须被标记为 hard_exit（PRD hard avoid 第一闸）。"""
    meta = get_registry().get_meta("regulatory_risk_suppression")
    assert meta is not None
    assert meta.category == StrategyCategory.AVOID
    assert meta.status == StrategyStatus.ENABLED
    assert meta.avoid_severity == "hard_exit", (
        "regulatory_risk_suppression 必须为 hard_exit，对应 PRD"
        "'hard avoid 第一闸' 语义，触发即立即全清持仓，覆盖组级 avoid_policy=block_only。"
    )


def test_registry_other_avoids_are_block_only():
    """其它 4 个 enabled avoid 为 block_only（默认，触发仅阻断新开仓）。"""
    block_only_codes = {
        "false_breakout_trap",
        "high_distribution_divergence",
        "crowded_momentum_terminal",
        "machine_oscillation_harvest",
    }
    registry = get_registry()
    for code in block_only_codes:
        meta = registry.get_meta(code)
        assert meta is not None, f"{code} 必须在注册表中"
        assert meta.avoid_severity == "block_only", (
            f"{code} 必须为 block_only：风险等级低于监管类，"
            "不应绕过组级 avoid_policy 强制 EXIT。"
        )


def test_registry_hunt_strategies_default_severity():
    """Hunt 策略 avoid_severity 默认 block_only（字段存在但不被消费）。"""
    registry = get_registry()
    for meta in registry.list_all():
        if meta.category != StrategyCategory.HUNT:
            continue
        # 默认值即可；没有 hunt 策略应显式改为 hard_exit
        assert meta.avoid_severity in ("block_only", "hard_exit")
        # 实际上 hunt 不应该被显式改为 hard_exit（语义错配）。
        assert meta.avoid_severity == "block_only", (
            f"hunt 策略 {meta.code} 不应设置 avoid_severity=hard_exit（语义错配）"
        )


def test_registry_hard_exit_enumeration_is_single_source_of_truth():
    """从注册表遍历所有 hard_exit 策略，当前应严格等于 {regulatory_risk_suppression}。

    该测试保证"hard avoid 白名单"始终从注册表派生，避免上层硬编码；
    若未来新增 hard_exit 策略，需同步更新本测试与 docs/common/architecture.md 8.3 节。
    """
    registry = get_registry()
    hard_exit_codes = {
        m.code
        for m in registry.list_all()
        if m.category == StrategyCategory.AVOID and m.avoid_severity == "hard_exit"
    }
    assert hard_exit_codes == {"regulatory_risk_suppression"}, (
        f"hard_exit avoid 策略集合非预期：{hard_exit_codes}。"
        "若确需新增，请同步更新本测试与 docs/common/architecture.md 8.3 节。"
    )


# ===========================================================================
# 2. aggregator 层：完整分级矩阵
# ===========================================================================

# 分级矩阵（has_position=True 场景）：
#   group avoid_policy \ strategy severity | block_only        | hard_exit
#   block_only                             | BLOCK_NEW_ENTRY   | EXIT（B-14 升级）
#   force_exit                             | EXIT              | EXIT
# 无持仓（has_position=False）：
#   - hard_exit 不升级（避免"无持仓还 EXIT"）
#   - force_exit 保持历史行为：仍返回 EXIT（由下游按持仓过滤；这是原系统契约）


def test_A_block_only_policy_block_only_avoid_stays_block():
    """block_only 组 × block_only 策略 × has_position → BLOCK_NEW_ENTRY（历史行为）。"""
    res = _aggregate(
        [_triggered_avoid("false_breakout_trap")],
        policy="block_only",
        has_position=True,
        hard_exit_codes=frozenset(),  # 当前触发的策略不在 hard_exit 集合中
    )
    assert res.verdict == ActionVerdict.BLOCK_NEW_ENTRY
    assert res.detail["avoid_severity_resolved"] == "block_only"
    assert res.detail["hard_exit_avoids"] == []


def test_B_block_only_policy_hard_exit_avoid_with_position_upgrades_to_exit():
    """Phase B-14 核心：block_only 组 × hard_exit 策略 × has_position → EXIT（升级）。"""
    res = _aggregate(
        [_triggered_avoid("regulatory_risk_suppression", score=0.9)],
        policy="block_only",
        has_position=True,
        hard_exit_codes=frozenset({"regulatory_risk_suppression"}),
    )
    assert res.verdict == ActionVerdict.EXIT, (
        "hard_exit 策略触发必须覆盖组级 block_only，强制清仓"
    )
    assert res.detail["avoid_severity_resolved"] == "hard_exit"
    assert res.detail["hard_exit_avoids"] == ["regulatory_risk_suppression"]
    assert "hard_exit 触发" in (res.reason_summary or "")


def test_C_block_only_policy_hard_exit_avoid_without_position_still_blocks():
    """hard_exit 在无持仓时不升级 EXIT（避免"无持仓还 EXIT"噪声）→ BLOCK_NEW_ENTRY。"""
    res = _aggregate(
        [_triggered_avoid("regulatory_risk_suppression")],
        policy="block_only",
        has_position=False,
        hard_exit_codes=frozenset({"regulatory_risk_suppression"}),
    )
    assert res.verdict == ActionVerdict.BLOCK_NEW_ENTRY
    assert res.detail["avoid_severity_resolved"] == "block_only"
    # hard_exit_avoids 仍记录命中，便于审计
    assert res.detail["hard_exit_avoids"] == ["regulatory_risk_suppression"]


def test_D_force_exit_policy_block_only_avoid_still_exits():
    """force_exit 组 × block_only 策略 → EXIT（历史行为保持向后兼容）。"""
    res = _aggregate(
        [_triggered_avoid("false_breakout_trap")],
        policy="force_exit",
        has_position=True,
        hard_exit_codes=frozenset(),
    )
    assert res.verdict == ActionVerdict.EXIT
    assert res.detail["avoid_severity_resolved"] == "group_force_exit"
    assert res.detail["hard_exit_avoids"] == []


def test_E_force_exit_policy_hard_exit_avoid_resolved_as_hard_exit():
    """force_exit 组 × hard_exit 策略 × has_position → EXIT，detail 标记 hard_exit（更精确归因）。"""
    res = _aggregate(
        [_triggered_avoid("regulatory_risk_suppression")],
        policy="force_exit",
        has_position=True,
        hard_exit_codes=frozenset({"regulatory_risk_suppression"}),
    )
    assert res.verdict == ActionVerdict.EXIT
    # hard_exit 优先分类，避免把监管触发误判为 group_force_exit
    assert res.detail["avoid_severity_resolved"] == "hard_exit"


def test_F_force_exit_policy_without_position_preserves_historical_contract():
    """force_exit 组 × 无持仓：保持历史行为 EXIT（下游自行按持仓过滤）。

    这是 Phase B-14 之前的既定契约（见 paper_trading_intraday
    ``if in_exit_window and symbol in local_positions and ...`` 的过滤层），不做改动。
    """
    res = _aggregate(
        [_triggered_avoid("false_breakout_trap")],
        policy="force_exit",
        has_position=False,
        hard_exit_codes=frozenset(),
    )
    assert res.verdict == ActionVerdict.EXIT
    assert res.detail["avoid_severity_resolved"] == "group_force_exit"


def test_G_mixed_avoids_hard_exit_wins_over_block_only():
    """同时有 block_only 和 hard_exit 两个 avoid 触发 → hard_exit 占优，升级 EXIT。"""
    res = _aggregate(
        [
            _triggered_avoid("false_breakout_trap"),
            _triggered_avoid("regulatory_risk_suppression"),
        ],
        policy="block_only",
        has_position=True,
        hard_exit_codes=frozenset({"regulatory_risk_suppression"}),
    )
    assert res.verdict == ActionVerdict.EXIT
    assert res.detail["avoid_severity_resolved"] == "hard_exit"
    # 完整 avoid_hits 仍保留 2 个，方便上层归因
    assert len(res.avoid_hits) == 2
    assert res.detail["hard_exit_avoids"] == ["regulatory_risk_suppression"]


def test_H_missing_data_does_not_trigger_hard_exit():
    """MISSING_DATA 的 hard_exit 策略不视为触发，不应 EXIT。"""
    res = _aggregate(
        [_missing_avoid("regulatory_risk_suppression")],
        policy="block_only",
        has_position=True,
        hard_exit_codes=frozenset({"regulatory_risk_suppression"}),
    )
    # 无任何 avoid 触发 → hunt 路径，无 hunt 也无持仓弱退 → HOLD
    assert res.verdict == ActionVerdict.HOLD


def test_I_empty_hard_exit_codes_behaves_as_legacy():
    """hard_exit_avoid_codes=None / 空集 → 完全退回 Phase B-14 前的历史行为。"""
    # block_only 组 × 任意命中 → BLOCK_NEW_ENTRY
    res_block = _aggregate(
        [_triggered_avoid("regulatory_risk_suppression")],
        policy="block_only",
        has_position=True,
        hard_exit_codes=None,
    )
    assert res_block.verdict == ActionVerdict.BLOCK_NEW_ENTRY
    assert res_block.detail["avoid_severity_resolved"] == "block_only"
    assert res_block.detail["hard_exit_avoids"] == []

    # force_exit 组 × 任意命中 → EXIT
    res_force = _aggregate(
        [_triggered_avoid("regulatory_risk_suppression")],
        policy="force_exit",
        has_position=True,
        hard_exit_codes=None,
    )
    assert res_force.verdict == ActionVerdict.EXIT
    assert res_force.detail["avoid_severity_resolved"] == "group_force_exit"


def test_J_unknown_hard_exit_code_does_not_crash():
    """hard_exit_avoid_codes 中列了一个未触发或不存在的 code 不应影响裁决。"""
    res = _aggregate(
        [_triggered_avoid("false_breakout_trap")],
        policy="block_only",
        has_position=True,
        # 集合里写了一个当前未触发的策略，不应影响 false_breakout_trap 的裁决
        hard_exit_codes=frozenset({"regulatory_risk_suppression", "__unknown__"}),
    )
    assert res.verdict == ActionVerdict.BLOCK_NEW_ENTRY
    assert res.detail["avoid_severity_resolved"] == "block_only"
    assert res.detail["hard_exit_avoids"] == []


# ===========================================================================
# 3. strategy_runtime helper：_collect_hard_exit_avoid_codes
# ===========================================================================


def test_collect_from_triggered_results_only_includes_hard_exit():
    """从 avoid_results 派生 hard_exit 集合：仅 meta.avoid_severity='hard_exit' 加入。"""
    registry = get_registry()
    results = [
        _triggered_avoid("regulatory_risk_suppression"),
        _triggered_avoid("false_breakout_trap"),
        _missing_avoid("high_distribution_divergence"),  # MISSING 也允许，下游自行决定
    ]
    codes = _collect_hard_exit_avoid_codes(registry, results)
    assert codes == frozenset({"regulatory_risk_suppression"})


def test_collect_ignores_unknown_codes():
    """注册表中不存在的 code 静默跳过，不抛异常。"""
    registry = get_registry()
    results = [_triggered_avoid("__nonexistent__")]
    codes = _collect_hard_exit_avoid_codes(registry, results)
    assert codes == frozenset()


def test_collect_returns_frozen_set():
    registry = get_registry()
    codes = _collect_hard_exit_avoid_codes(
        registry, [_triggered_avoid("regulatory_risk_suppression")]
    )
    assert isinstance(codes, frozenset)


def test_collect_empty_input():
    registry = get_registry()
    assert _collect_hard_exit_avoid_codes(registry, []) == frozenset()


# ===========================================================================
# 4. 端到端集成：evaluate_symbol_strategies 派生 hard_exit 集合并传入聚合器
# ===========================================================================


def test_integration_evaluate_symbol_strategies_auto_upgrades_regulatory_to_exit():
    """evaluate_symbol_strategies 对触发 regulatory_risk_suppression 的标的：
    即使 group avoid_policy=block_only，只要 has_position=True 就应 EXIT。

    通过构造一个最小 FactorContext + 注入伪策略实例，模拟 avoid 触发。
    """
    import logging

    from app.domain.strategies.base import (
        StrategyMeta,
        StrategyResult as _SR,
    )
    from app.services.strategy_runtime import evaluate_symbol_strategies

    registry = get_registry()

    # 伪策略实例：直接返回 TRIGGERED 的 StrategyResult，绕过真实因子计算
    class _FakeAvoid:
        def __init__(self, meta: StrategyMeta) -> None:
            self.meta = meta

        def evaluate(self, ctx, symbol):
            return _SR(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=ctx.factor_ctx.trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=0.9,
                reason="测试注入",
            )

    reg_meta = registry.get_meta("regulatory_risk_suppression")
    assert reg_meta is not None

    strategies = {"regulatory_risk_suppression": _FakeAvoid(reg_meta)}

    outcome = evaluate_symbol_strategies(
        symbol="600000",
        trade_date="2026-05-08",
        daily_bars=None,
        minute_bars=None,
        northbound=None,
        dragon_tiger=None,
        events=[],
        event_scores={},
        sector_data=None,
        extra_context=None,
        strategies=strategies,
        registry=registry,
        params_overrides={},
        weights={},
        signal_threshold=0.5,
        avoid_policy="block_only",  # 组级仅 block_only
        weight_mode="triggered_relative",
        action_policy={},
        has_position=True,  # 有持仓
        logger=logging.getLogger("test_avoid_severity"),
    )

    assert outcome.aggregated.verdict == ActionVerdict.EXIT, (
        "hard_exit avoid 必须覆盖组级 block_only 强制 EXIT"
    )
    assert outcome.aggregated.detail["avoid_severity_resolved"] == "hard_exit"
    assert outcome.aggregated.detail["hard_exit_avoids"] == [
        "regulatory_risk_suppression"
    ]


def test_integration_evaluate_symbol_strategies_block_only_avoid_keeps_block():
    """evaluate_symbol_strategies 对触发 false_breakout_trap（block_only 策略）的标的：
    组 avoid_policy=block_only → 继续 BLOCK_NEW_ENTRY，不误升级 EXIT。"""
    import logging

    from app.domain.strategies.base import (
        StrategyMeta,
        StrategyResult as _SR,
    )
    from app.services.strategy_runtime import evaluate_symbol_strategies

    registry = get_registry()

    class _FakeAvoid:
        def __init__(self, meta: StrategyMeta) -> None:
            self.meta = meta

        def evaluate(self, ctx, symbol):
            return _SR(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=ctx.factor_ctx.trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=0.6,
            )

    meta = registry.get_meta("false_breakout_trap")
    assert meta is not None

    outcome = evaluate_symbol_strategies(
        symbol="600000",
        trade_date="2026-05-08",
        daily_bars=None,
        minute_bars=None,
        northbound=None,
        dragon_tiger=None,
        events=[],
        event_scores={},
        sector_data=None,
        extra_context=None,
        strategies={"false_breakout_trap": _FakeAvoid(meta)},
        registry=registry,
        params_overrides={},
        weights={},
        signal_threshold=0.5,
        avoid_policy="block_only",
        weight_mode="triggered_relative",
        action_policy={},
        has_position=True,
        logger=logging.getLogger("test_avoid_severity"),
    )

    assert outcome.aggregated.verdict == ActionVerdict.BLOCK_NEW_ENTRY
    assert outcome.aggregated.detail["avoid_severity_resolved"] == "block_only"
    assert outcome.aggregated.detail["hard_exit_avoids"] == []
