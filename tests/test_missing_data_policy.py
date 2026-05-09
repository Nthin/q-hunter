"""单元测试：Phase B-17 MISSING_DATA 处理策略（差距报告 3.6 止血）。

覆盖 4 个层面：

1. aggregator 层：`missing_data_policy` 的三档语义
   - ``tolerant``（默认，原行为）：avoid MISSING_DATA 不阻断；hunt MISSING_DATA 不计分不计分母。
   - ``strict``：avoid MISSING_DATA 视为 TRIGGERED，参与分级；hunt MISSING_DATA
     在 ``absolute_contribution`` 下加入分母。
   - ``weighted_penalty``：avoid MISSING_DATA 不阻断；hunt MISSING_DATA 按缺失权重比例下调分数。
2. coercion：``_coerce_missing_data_policy`` 对非法 / 未知值静默 fallback。
3. validator：``_validate_action_policy`` 在 service 层强校验非法值。
4. 与其它 Phase 的叠加：
   - 4a. strict + hard_exit_avoid_codes + has_position=True → EXIT（B-14 语义沿用）。
   - 4b. strict + avoid_policy="force_exit" → EXIT（组级契约）。
   - 4c. weighted_penalty 与 min_triggered_hunts_for_open 互不干扰。
   - 4d. raw_norm_score / norm_score / missing_hunt_weight_ratio 在 detail 暴露。
"""

from __future__ import annotations

import pytest

from app.domain.strategies.base import StrategyResult, StrategyResultStatus
from app.domain.strategies.signal_aggregator import (
    MISSING_DATA_POLICY_STRICT,
    MISSING_DATA_POLICY_TOLERANT,
    MISSING_DATA_POLICY_WEIGHTED_PENALTY,
    SUPPORTED_MISSING_DATA_POLICIES,
    ActionVerdict,
    _coerce_missing_data_policy,
    aggregate_signals,
)
from app.services.strategy_group_service import _validate_action_policy


# ---------------------------------------------------------------------------
# 工厂
# ---------------------------------------------------------------------------


def _result(
    code: str,
    status: StrategyResultStatus,
    *,
    score: float | None = None,
) -> StrategyResult:
    return StrategyResult(
        strategy_code=code,
        symbol="600000",
        trade_date="2026-05-08",
        status=status,
        score=score,
    )


def _triggered(code: str, score: float) -> StrategyResult:
    return _result(code, StrategyResultStatus.TRIGGERED, score=score)


def _not_triggered(code: str) -> StrategyResult:
    return _result(code, StrategyResultStatus.NOT_TRIGGERED, score=0.0)


def _missing(code: str) -> StrategyResult:
    return _result(code, StrategyResultStatus.MISSING_DATA)


def _aggregate(
    hunts: list[StrategyResult],
    avoids: list[StrategyResult] | None = None,
    **kwargs,
):
    return aggregate_signals(
        symbol="600000",
        trade_date="2026-05-08",
        hunt_results=hunts,
        avoid_results=avoids or [],
        **kwargs,
    )


# ===========================================================================
# 1. Aggregator: tolerant（默认，向后兼容）
# ===========================================================================


class TestTolerantDefault:
    """tolerant 完全等同原行为——任何既有用例不传 missing_data_policy 时
    ``test_signal_aggregator.py`` 已覆盖；此处仅补几条显式断言。"""

    def test_tolerant_is_default_when_field_absent(self):
        res = _aggregate(
            [_triggered("opening_auction_continuation", 0.7)],
            [],
            action_policy={"open_threshold": 0.5},
        )
        assert res.detail["missing_data_policy"] == MISSING_DATA_POLICY_TOLERANT
        assert res.verdict == ActionVerdict.OPEN

    def test_avoid_missing_does_not_trigger(self):
        avoids = [_missing("regulatory_risk_suppression")]
        res = _aggregate(
            [_triggered("opening_auction_continuation", 0.9)],
            avoids,
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_TOLERANT,
            },
            hard_exit_avoid_codes={"regulatory_risk_suppression"},
        )
        assert res.verdict == ActionVerdict.OPEN
        assert res.avoid_triggered is False
        # 记录在 detail（hunt 评分路径也保留 avoid missing 列表）
        assert (
            "regulatory_risk_suppression"
            in res.detail["avoid_missing_data"]
        )
        # 未升级 → tolerant 下这个字段可以不出现（不同路径 detail 语义不同）。
        # 我们仅保证若出现则为空。
        assert res.detail.get("avoid_missing_data_escalated", []) == []

    def test_hunt_missing_does_not_affect_score_absolute_contribution(self):
        """tolerant + absolute_contribution：missing 不进分母（原行为）。"""
        hunts = [
            _triggered("opening_auction_continuation", 0.8),
            _not_triggered("hidden_accumulation"),
            _missing("northbound_flow"),
        ]
        res = _aggregate(
            hunts,
            [],
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_TOLERANT,
            },
            weight_mode="absolute_contribution",
        )
        # 分母 = 2（triggered + not_triggered），missing 不加；norm = 0.8/2 = 0.4
        assert abs(res.hunt_score - 0.4) < 1e-9
        assert res.verdict == ActionVerdict.HOLD
        # raw == adjusted（无 penalty）
        assert abs(res.detail["raw_norm_score"] - res.detail["norm_score"]) < 1e-9
        assert res.detail["missing_hunt_weight_ratio"] == 0.0


# ===========================================================================
# 2. Aggregator: strict
# ===========================================================================


class TestStrict:
    def test_avoid_missing_upgraded_to_block_new_entry(self):
        """strict + block_only（默认）：avoid missing → BLOCK_NEW_ENTRY。"""
        avoids = [_missing("regulatory_risk_suppression")]
        res = _aggregate(
            [_triggered("opening_auction_continuation", 0.9)],
            avoids,
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_STRICT,
            },
        )
        assert res.verdict == ActionVerdict.BLOCK_NEW_ENTRY
        assert res.avoid_triggered is True
        assert res.detail["avoid_severity_resolved"] == "block_only"
        # 在 triggered_avoids 列表中（派生自 missing_data）
        codes = {r.strategy_code for r in res.avoid_hits}
        assert "regulatory_risk_suppression" in codes
        # 明确标注升级 lineage
        assert (
            "regulatory_risk_suppression"
            in res.detail["avoid_missing_data_escalated"]
        )
        # reason 中显式标记 strict 升级
        assert "strict missing_data_policy" in (res.reason_summary or "")

    def test_avoid_missing_upgraded_hard_exit_with_position(self):
        """strict + hard_exit_avoid_codes + has_position=True → EXIT（覆盖组级 block_only）。"""
        avoids = [_missing("regulatory_risk_suppression")]
        res = _aggregate(
            [_triggered("opening_auction_continuation", 0.9)],
            avoids,
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_STRICT,
            },
            avoid_policy="block_only",
            has_position=True,
            hard_exit_avoid_codes={"regulatory_risk_suppression"},
        )
        assert res.verdict == ActionVerdict.EXIT
        assert res.detail["avoid_severity_resolved"] == "hard_exit"
        assert (
            "regulatory_risk_suppression"
            in res.detail["hard_exit_avoids"]
        )

    def test_avoid_missing_no_position_hard_exit_fallback_to_block(self):
        """strict + hard_exit_code + has_position=False → 仍仅 BLOCK_NEW_ENTRY（B-14 语义）。"""
        avoids = [_missing("regulatory_risk_suppression")]
        res = _aggregate(
            [_triggered("opening_auction_continuation", 0.9)],
            avoids,
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_STRICT,
            },
            has_position=False,
            hard_exit_avoid_codes={"regulatory_risk_suppression"},
        )
        assert res.verdict == ActionVerdict.BLOCK_NEW_ENTRY
        assert res.detail["avoid_severity_resolved"] == "block_only"

    def test_avoid_missing_force_exit_group_policy(self):
        """strict + group avoid_policy=force_exit → EXIT，无论 has_position。"""
        avoids = [_missing("false_breakout_trap")]
        res = _aggregate(
            [_triggered("opening_auction_continuation", 0.9)],
            avoids,
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_STRICT,
            },
            avoid_policy="force_exit",
        )
        assert res.verdict == ActionVerdict.EXIT
        assert res.detail["avoid_severity_resolved"] == "group_force_exit"

    def test_hunt_missing_enters_denominator_in_absolute_contribution(self):
        """strict + absolute_contribution：hunt missing 纳入分母，稀释分数。"""
        hunts = [
            _triggered("opening_auction_continuation", 0.8),
            _not_triggered("hidden_accumulation"),
            _missing("northbound_flow"),
        ]
        res = _aggregate(
            hunts,
            [],
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_STRICT,
            },
            weight_mode="absolute_contribution",
        )
        # 分母 = 3（triggered + not_triggered + missing），norm = 0.8/3 ≈ 0.2667
        assert abs(res.hunt_score - (0.8 / 3.0)) < 1e-9
        assert res.verdict == ActionVerdict.HOLD
        assert res.detail["total_weight"] == pytest.approx(3.0)
        # 注意：strict 没有启用 weighted_penalty，missing_hunt_weight_ratio 仍 0
        assert res.detail["missing_hunt_weight_ratio"] == 0.0

    def test_hunt_missing_unchanged_in_triggered_relative_mode(self):
        """strict + triggered_relative：hunt missing 依然不进分母（保持该模式语义）。"""
        hunts = [
            _triggered("opening_auction_continuation", 0.8),
            _not_triggered("hidden_accumulation"),
            _missing("northbound_flow"),
        ]
        res = _aggregate(
            hunts,
            [],
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_STRICT,
            },
            weight_mode="triggered_relative",
        )
        # 分母仅 1（triggered 权重），norm = 0.8
        assert abs(res.hunt_score - 0.8) < 1e-9
        assert res.verdict == ActionVerdict.OPEN

    def test_strict_no_missing_data_equivalent_to_tolerant(self):
        """strict 模式下如没有任何 MISSING_DATA → 与 tolerant 完全等价。"""
        hunts = [_triggered("opening_auction_continuation", 0.7)]
        res_strict = _aggregate(
            hunts,
            [],
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_STRICT,
            },
        )
        res_tolerant = _aggregate(
            hunts,
            [],
            action_policy={"open_threshold": 0.5},
        )
        assert res_strict.verdict == res_tolerant.verdict == ActionVerdict.OPEN
        assert res_strict.hunt_score == res_tolerant.hunt_score


# ===========================================================================
# 3. Aggregator: weighted_penalty
# ===========================================================================


class TestWeightedPenalty:
    def test_single_missing_proportional_penalty(self):
        """1 个 missing / 3 个 hunt → penalty = 1/3，norm 下调到 2/3。"""
        hunts = [
            _triggered("opening_auction_continuation", 0.9),
            _not_triggered("hidden_accumulation"),
            _missing("northbound_flow"),
        ]
        res = _aggregate(
            hunts,
            [],
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_WEIGHTED_PENALTY,
            },
            weight_mode="triggered_relative",
        )
        # raw_norm = 0.9（triggered_relative 分母仅 triggered）
        # missing 占比 = 1/3
        # norm = 0.9 * (1 - 1/3) = 0.6
        assert abs(res.detail["raw_norm_score"] - 0.9) < 1e-9
        assert abs(res.detail["missing_hunt_weight_ratio"] - (1 / 3)) < 1e-9
        assert abs(res.hunt_score - 0.6) < 1e-9
        assert res.verdict == ActionVerdict.OPEN
        # reason_summary 显式说明 penalty 换算
        assert "weighted_penalty" in (res.reason_summary or "")

    def test_penalty_respects_custom_weights(self):
        """自定义权重下，missing 权重占比按加权计算。"""
        hunts = [
            _triggered("opening_auction_continuation", 0.9),
            _missing("northbound_flow"),
        ]
        res = _aggregate(
            hunts,
            [],
            weights={
                "opening_auction_continuation": 3.0,
                "northbound_flow": 1.0,
            },
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_WEIGHTED_PENALTY,
            },
        )
        # raw_norm = 0.9 * 3 / 3 = 0.9
        # missing 权重占比 = 1 / (3 + 1) = 0.25
        # norm = 0.9 * 0.75 = 0.675
        assert abs(res.detail["raw_norm_score"] - 0.9) < 1e-9
        assert abs(res.detail["missing_hunt_weight_ratio"] - 0.25) < 1e-9
        assert abs(res.hunt_score - 0.675) < 1e-9

    def test_penalty_can_push_below_open_threshold(self):
        """penalty 足够大时，原本能开仓的信号被压到 HOLD。"""
        hunts = [
            _triggered("opening_auction_continuation", 0.55),  # 刚过 0.5
            _missing("m1"),
            _missing("m2"),
            _missing("m3"),
            _missing("m4"),
        ]
        res = _aggregate(
            hunts,
            [],
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_WEIGHTED_PENALTY,
            },
        )
        # raw_norm = 0.55；missing 占比 = 4/5 = 0.8；norm = 0.55 * 0.2 = 0.11
        assert abs(res.hunt_score - 0.11) < 1e-9
        assert res.verdict == ActionVerdict.HOLD

    def test_no_missing_no_penalty(self):
        """无 missing 时 penalty=0，norm=raw_norm（与 tolerant 一致）。"""
        hunts = [
            _triggered("opening_auction_continuation", 0.8),
            _not_triggered("hidden_accumulation"),
        ]
        res = _aggregate(
            hunts,
            [],
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_WEIGHTED_PENALTY,
            },
        )
        assert res.detail["missing_hunt_weight_ratio"] == 0.0
        assert res.detail["raw_norm_score"] == res.detail["norm_score"]

    def test_weighted_penalty_does_not_escalate_avoid_missing(self):
        """weighted_penalty 语义只影响 hunt；avoid missing 仍不阻断。"""
        avoids = [_missing("regulatory_risk_suppression")]
        res = _aggregate(
            [_triggered("opening_auction_continuation", 0.9)],
            avoids,
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_WEIGHTED_PENALTY,
            },
            hard_exit_avoid_codes={"regulatory_risk_suppression"},
            has_position=False,
        )
        assert res.avoid_triggered is False
        assert res.verdict == ActionVerdict.OPEN


# ===========================================================================
# 4. Coercion: _coerce_missing_data_policy 鲁棒性
# ===========================================================================


class TestCoerceMissingDataPolicy:
    def test_none_returns_tolerant(self):
        assert _coerce_missing_data_policy(None) == MISSING_DATA_POLICY_TOLERANT

    def test_non_string_returns_tolerant(self):
        assert _coerce_missing_data_policy(42) == MISSING_DATA_POLICY_TOLERANT
        assert _coerce_missing_data_policy(True) == MISSING_DATA_POLICY_TOLERANT
        assert _coerce_missing_data_policy([]) == MISSING_DATA_POLICY_TOLERANT

    def test_unknown_string_returns_tolerant(self):
        assert _coerce_missing_data_policy("invalid") == MISSING_DATA_POLICY_TOLERANT
        assert _coerce_missing_data_policy("") == MISSING_DATA_POLICY_TOLERANT
        assert _coerce_missing_data_policy("STRICT") == MISSING_DATA_POLICY_TOLERANT

    def test_whitespace_trimmed(self):
        assert _coerce_missing_data_policy(" strict ") == MISSING_DATA_POLICY_STRICT
        assert (
            _coerce_missing_data_policy("weighted_penalty\n")
            == MISSING_DATA_POLICY_WEIGHTED_PENALTY
        )

    def test_supported_constants_match(self):
        """常量三档与 SUPPORTED 集合一致，避免手误漂移。"""
        assert SUPPORTED_MISSING_DATA_POLICIES == {
            MISSING_DATA_POLICY_TOLERANT,
            MISSING_DATA_POLICY_STRICT,
            MISSING_DATA_POLICY_WEIGHTED_PENALTY,
        }

    def test_aggregator_silent_fallback_for_bad_value(self):
        """非法值经 aggregator 回落到 tolerant（与 validator 层互补）。"""
        hunts = [
            _triggered("opening_auction_continuation", 0.8),
            _missing("northbound_flow"),
        ]
        res = _aggregate(
            hunts,
            [],
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": "weighted-penalty",  # 语法错误的值
            },
        )
        # 实际按 tolerant 行为：norm = 0.8，missing 不降分
        assert abs(res.hunt_score - 0.8) < 1e-9
        assert res.detail["missing_data_policy"] == MISSING_DATA_POLICY_TOLERANT


# ===========================================================================
# 5. Service validator: _validate_action_policy
# ===========================================================================


class TestValidator:
    def test_accepts_missing_field(self):
        """字段缺省（None / 未传）应通过。"""
        _validate_action_policy({"open_threshold": 0.5}, signal_threshold=0.5)
        _validate_action_policy(
            {"open_threshold": 0.5, "missing_data_policy": None},
            signal_threshold=0.5,
        )

    @pytest.mark.parametrize(
        "value",
        [
            MISSING_DATA_POLICY_TOLERANT,
            MISSING_DATA_POLICY_STRICT,
            MISSING_DATA_POLICY_WEIGHTED_PENALTY,
        ],
    )
    def test_accepts_all_supported_values(self, value: str):
        _validate_action_policy(
            {"open_threshold": 0.5, "missing_data_policy": value},
            signal_threshold=0.5,
        )

    def test_rejects_non_string(self):
        with pytest.raises(ValueError, match="必须为字符串"):
            _validate_action_policy(
                {"open_threshold": 0.5, "missing_data_policy": 1},
                signal_threshold=0.5,
            )

    def test_rejects_unknown_value(self):
        with pytest.raises(ValueError, match="missing_data_policy 仅支持"):
            _validate_action_policy(
                {"open_threshold": 0.5, "missing_data_policy": "strictt"},
                signal_threshold=0.5,
            )
        with pytest.raises(ValueError, match="missing_data_policy 仅支持"):
            _validate_action_policy(
                {"open_threshold": 0.5, "missing_data_policy": ""},
                signal_threshold=0.5,
            )


# ===========================================================================
# 6. 与其它 Phase 的兼容性
# ===========================================================================


class TestInteractionWithOtherPhases:
    def test_weighted_penalty_respects_min_triggered_hunts(self):
        """penalty 后的 norm 仍需通过 min_triggered_hunts_for_open 门槛。

        单 hunt 触发 + 门槛 2 → 无论 penalty 多小都应 HOLD。
        """
        hunts = [
            _triggered("opening_auction_continuation", 0.9),
            _not_triggered("hidden_accumulation"),
            _missing("northbound_flow"),
        ]
        res = _aggregate(
            hunts,
            [],
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_WEIGHTED_PENALTY,
                "min_triggered_hunts_for_open": 2,
            },
        )
        assert res.verdict == ActionVerdict.HOLD
        assert res.detail["open_ensemble_blocked"] is True

    def test_strict_absolute_and_min_triggered_cooperate(self):
        """strict + absolute_contribution + 多 hunt 触发 + 门槛 2 → OPEN。"""
        hunts = [
            _triggered("opening_auction_continuation", 0.8),
            _triggered("hidden_accumulation", 0.8),
            _missing("northbound_flow"),
        ]
        res = _aggregate(
            hunts,
            [],
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_STRICT,
                "min_triggered_hunts_for_open": 2,
            },
            weight_mode="absolute_contribution",
        )
        # 分母 = 3（2 triggered + 1 missing in strict），norm = (0.8+0.8)/3 ≈ 0.533
        assert abs(res.hunt_score - (1.6 / 3.0)) < 1e-9
        assert res.verdict == ActionVerdict.OPEN

    def test_detail_exposes_diagnostics_in_hunt_path(self):
        """hunt 评分路径的 detail 必须包含所有 B-17 诊断字段。"""
        hunts = [
            _triggered("opening_auction_continuation", 0.9),
            _missing("northbound_flow"),
        ]
        res = _aggregate(
            hunts,
            [],
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_WEIGHTED_PENALTY,
            },
        )
        for key in (
            "missing_data_policy",
            "raw_norm_score",
            "norm_score",
            "missing_hunt_weight",
            "missing_hunt_weight_ratio",
            "hunt_missing_data",
        ):
            assert key in res.detail, f"missing {key}"

    def test_detail_exposes_diagnostics_in_avoid_short_circuit_path(self):
        """avoid 短路路径的 detail 也需包含 B-17 诊断字段（strict 下升级追踪）。"""
        avoids = [_missing("regulatory_risk_suppression")]
        res = _aggregate(
            [],
            avoids,
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_STRICT,
            },
        )
        assert res.detail["missing_data_policy"] == MISSING_DATA_POLICY_STRICT
        assert "avoid_missing_data_escalated" in res.detail
        assert (
            "regulatory_risk_suppression"
            in res.detail["avoid_missing_data_escalated"]
        )

    def test_detail_exposes_diagnostics_in_no_trigger_hold_path(self):
        """无 hunt 触发（HOLD）路径的 detail 也需包含 missing_data_policy。"""
        res = _aggregate(
            [_not_triggered("opening_auction_continuation")],
            [],
            action_policy={
                "open_threshold": 0.5,
                "missing_data_policy": MISSING_DATA_POLICY_STRICT,
            },
        )
        assert res.verdict == ActionVerdict.HOLD
        assert res.detail["missing_data_policy"] == MISSING_DATA_POLICY_STRICT
