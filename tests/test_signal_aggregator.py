"""单元测试：``app.domain.strategies.signal_aggregator.aggregate_signals``。

覆盖 `docs/common/Q-Hunter项目vs文档差距与可优化点分析报告.md` 第五节"最高优先级建议 3"
列出的聚合器全分支关键路径：

A. avoid 分支
   A1. 无 avoid 无 hunt → HOLD
   A2. avoid triggered + block_only → BLOCK_NEW_ENTRY
   A3. avoid triggered + force_exit → EXIT
   A4. avoid MISSING_DATA 不视为触发
   A5. 多个 avoid 同时触发 → 汇总 reason
   A6. avoid 触发时返回的 avoid_hits 与 hunt_signals 原样回传

B. hunt 加权评分
   B1. hunt triggered，open_threshold 下开仓 → OPEN
   B2. hunt triggered 低于 open_threshold → HOLD
   B3. has_position + norm_score ≥ add_threshold → ADD
   B4. has_position + norm_score ≤ exit_threshold → EXIT
   B5. has_position + norm_score ≤ reduce_threshold 但 > exit_threshold → REDUCE
   B6. has_position + 无 hunt 触发 + exit_threshold=0.3 → EXIT（弱信号退出路径）
   B7. has_position + 无 hunt 触发 + 只有 reduce_threshold → REDUCE（弱信号减仓路径）

C. weight_mode
   C1. triggered_relative：分母仅含已触发权重，噪声策略权重不稀释（差距报告 2.3 单策略触发陷阱）
   C2. absolute_contribution：分母含所有可评估 hunt 权重

D. custom weights
   D1. 自定义 weights={code: w} 生效

E. mutex_groups
   E1. 同 group 两个 hunt 都 triggered → 保留 score 更高的
   E2. 同 group hunt + 其它 group hunt 并存 → 互不影响
   E3. 同 group 两个 avoid 都 triggered → 保留 score 更高的

F. MISSING_DATA 处理
   F1. hunt MISSING_DATA 不计入分数但记入 detail
   F2. 全部 hunt MISSING_DATA → HOLD（与 NOT_TRIGGERED 同路径）

G. 最小触发数门槛（Phase B-13，差距报告 2.3 "单 hunt 触发陷阱"止血）
   G1. min_triggered_hunts_for_open=2 + 单 hunt 触发 + score 跨过 open_threshold → HOLD（止血生效）
   G2. min_triggered_hunts_for_open=2 + 两个 hunt 同时触发 → OPEN（多信号共振放行）
   G3. min_triggered_hunts_for_open 缺省 → 保持历史行为（单 hunt 触发即 OPEN）
   G4. min_triggered_hunts_for_add=2 + has_position + 单 hunt 触发 + score ≥ add_threshold → HOLD
   G5. min_triggered_hunts_for_add=2 + has_position + 两个 hunt 触发 → ADD
   G6. 门槛不影响 REDUCE / EXIT（无 hunt 触发时仍可触发弱信号退出）
   G7. 门槛不影响 avoid 短路（avoid triggered 仍直通 BLOCK_NEW_ENTRY / EXIT）
   G8. 非法配置（非整数 / <1）由 aggregator 兜底为 1（与 validator 在 service 层拒绝互补）
   G9. detail 中暴露 triggered_hunt_count / min_* / *_ensemble_blocked 用于审计
"""

from __future__ import annotations

from app.domain.strategies.base import StrategyResult, StrategyResultStatus
from app.domain.strategies.signal_aggregator import (
    ActionVerdict,
    aggregate_signals,
)


# ---------------------------------------------------------------------------
# 工厂
# ---------------------------------------------------------------------------


def _result(
    code: str,
    status: StrategyResultStatus,
    *,
    score: float | None = None,
    symbol: str = "600000",
    trade_date: str = "2026-05-08",
) -> StrategyResult:
    return StrategyResult(
        strategy_code=code,
        symbol=symbol,
        trade_date=trade_date,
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


# ---------------------------------------------------------------------------
# A. avoid 分支
# ---------------------------------------------------------------------------


def test_A1_no_signals_hold():
    res = _aggregate([], [])
    assert res.verdict == ActionVerdict.HOLD
    assert res.hunt_score == 0.0
    assert res.avoid_triggered is False


def test_A2_avoid_block_only_is_default():
    avoids = [_triggered("false_breakout_trap", 0.6)]
    res = _aggregate([], avoids, avoid_policy="block_only")
    assert res.verdict == ActionVerdict.BLOCK_NEW_ENTRY
    assert res.avoid_triggered is True
    assert res.avoid_hits == avoids
    assert "avoid 触发" in (res.reason_summary or "")


def test_A3_avoid_force_exit_short_circuits_to_exit():
    avoids = [_triggered("regulatory_risk_suppression", 0.9)]
    res = _aggregate(
        [_triggered("opening_auction_continuation", 0.95)],
        avoids,
        avoid_policy="force_exit",
    )
    assert res.verdict == ActionVerdict.EXIT
    assert res.avoid_triggered is True
    # hunt 得分计算应被跳过
    assert res.hunt_score is None


def test_A4_avoid_missing_data_does_not_trigger():
    """MISSING_DATA avoid 不应阻断 hunt 开仓。"""
    hunts = [_triggered("opening_auction_continuation", 0.9)]
    avoids = [_missing("regulatory_risk_suppression")]
    res = _aggregate(
        hunts, avoids, threshold=0.5, action_policy={"open_threshold": 0.5}
    )
    assert res.verdict == ActionVerdict.OPEN
    assert res.avoid_triggered is False
    # detail 中应明确记录 avoid missing
    assert "regulatory_risk_suppression" in res.detail.get("avoid_missing_data", [])


def test_A5_multiple_avoids_triggered_summarized():
    avoids = [
        _triggered("false_breakout_trap", 0.4),
        _triggered("high_distribution_divergence", 0.6),
    ]
    res = _aggregate([], avoids, avoid_policy="block_only")
    assert res.verdict == ActionVerdict.BLOCK_NEW_ENTRY
    assert len(res.avoid_hits) == 2
    assert "false_breakout_trap" in (res.reason_summary or "")
    assert "high_distribution_divergence" in (res.reason_summary or "")


def test_A6_avoid_short_circuit_preserves_hunt_signals_list():
    hunts = [_triggered("opening_auction_continuation", 0.8)]
    avoids = [_triggered("false_breakout_trap", 0.5)]
    res = _aggregate(hunts, avoids, avoid_policy="block_only")
    # hunt 依旧回传，上层审计用
    assert res.hunt_signals == hunts
    assert res.avoid_hits == avoids


# ---------------------------------------------------------------------------
# B. hunt 加权 & 阈值
# ---------------------------------------------------------------------------


def test_B1_hunt_opens_when_score_ge_open_threshold():
    hunts = [_triggered("opening_auction_continuation", 0.7)]
    res = _aggregate(hunts, [], action_policy={"open_threshold": 0.5})
    assert res.verdict == ActionVerdict.OPEN
    assert res.hunt_score is not None
    assert abs(res.hunt_score - 0.7) < 1e-9
    assert res.detail["top_hunt_code"] == "opening_auction_continuation"


def test_B2_hunt_holds_when_score_below_open_threshold():
    hunts = [_triggered("hidden_accumulation", 0.3)]
    res = _aggregate(hunts, [], action_policy={"open_threshold": 0.6})
    assert res.verdict == ActionVerdict.HOLD
    assert res.hunt_score is not None
    assert abs(res.hunt_score - 0.3) < 1e-9


def test_B3_add_when_has_position_and_score_ge_add_threshold():
    hunts = [_triggered("opening_auction_continuation", 0.9)]
    res = _aggregate(
        hunts,
        [],
        action_policy={"open_threshold": 0.5, "add_threshold": 0.8},
        has_position=True,
    )
    assert res.verdict == ActionVerdict.ADD


def test_B4_exit_when_has_position_and_score_le_exit_threshold():
    """加权得分 <= exit_threshold 时直接退出。"""
    hunts = [_triggered("opening_auction_continuation", 0.2)]
    res = _aggregate(
        hunts,
        [],
        action_policy={
            "open_threshold": 0.6,
            "add_threshold": 0.8,
            "exit_threshold": 0.3,
            "reduce_threshold": 0.5,
        },
        has_position=True,
    )
    assert res.verdict == ActionVerdict.EXIT


def test_B5_reduce_when_has_position_and_score_le_reduce_threshold_only():
    """score 处于 (exit_threshold, reduce_threshold] → REDUCE。"""
    hunts = [_triggered("opening_auction_continuation", 0.45)]
    res = _aggregate(
        hunts,
        [],
        action_policy={
            "open_threshold": 0.6,
            "add_threshold": 0.8,
            "exit_threshold": 0.3,
            "reduce_threshold": 0.5,
        },
        has_position=True,
    )
    assert res.verdict == ActionVerdict.REDUCE


def test_B6_weak_signal_exit_path_has_position_no_hunt():
    """无持仓场景保持 HOLD；有持仓 + exit_threshold=0 时 norm=0 → EXIT。

    覆盖 aggregator 在 no-trigger 分支对 has_position=True 的兜底判定。
    """
    res_no_pos = _aggregate([_not_triggered("opening_auction_continuation")], [])
    assert res_no_pos.verdict == ActionVerdict.HOLD

    res_with_pos = _aggregate(
        [_not_triggered("opening_auction_continuation")],
        [],
        action_policy={
            "open_threshold": 0.6,
            "exit_threshold": 0.0,
        },
        has_position=True,
    )
    assert res_with_pos.verdict == ActionVerdict.EXIT


def test_B7_weak_signal_reduce_path_has_position_no_hunt():
    """无 hunt 触发 + 只配 reduce_threshold=0 → REDUCE。"""
    res = _aggregate(
        [_not_triggered("hidden_accumulation")],
        [],
        action_policy={
            "open_threshold": 0.6,
            "reduce_threshold": 0.0,
        },
        has_position=True,
    )
    assert res.verdict == ActionVerdict.REDUCE


# ---------------------------------------------------------------------------
# C. weight_mode
# ---------------------------------------------------------------------------


def test_C1_triggered_relative_isolates_from_non_triggered_noise():
    """差距报告 2.3：triggered_relative 下大量 NOT_TRIGGERED 策略不稀释分数。"""
    hunts = [
        _triggered("opening_auction_continuation", 0.8),
        _not_triggered("hidden_accumulation"),
        _not_triggered("announcement_event"),
        _not_triggered("sector_leader_diffusion"),
    ]
    res = _aggregate(
        hunts,
        [],
        action_policy={"open_threshold": 0.5},
        weight_mode="triggered_relative",
    )
    # 分母只用 opening_auction_continuation 的权重 1.0 → norm=0.8
    assert res.verdict == ActionVerdict.OPEN
    assert abs(res.hunt_score - 0.8) < 1e-9


def test_C2_absolute_contribution_dilutes_score_across_all_available_hunts():
    """absolute_contribution 分母含所有可评估（TRIGGERED/NOT_TRIGGERED）的 hunt 权重。"""
    hunts = [
        _triggered("opening_auction_continuation", 0.8),
        _not_triggered("hidden_accumulation"),
        _not_triggered("announcement_event"),
        _not_triggered("sector_leader_diffusion"),
    ]
    res = _aggregate(
        hunts,
        [],
        action_policy={"open_threshold": 0.5},
        weight_mode="absolute_contribution",
    )
    # 分子 0.8 * 1.0，分母 4.0 → 0.2 → HOLD
    assert abs(res.hunt_score - 0.2) < 1e-9
    assert res.verdict == ActionVerdict.HOLD


# ---------------------------------------------------------------------------
# D. custom weights
# ---------------------------------------------------------------------------


def test_D1_custom_weights_biases_norm_score():
    hunts = [
        _triggered("opening_auction_continuation", 0.4),
        _triggered("hidden_accumulation", 0.9),
    ]
    res = _aggregate(
        hunts,
        [],
        weights={"opening_auction_continuation": 3.0, "hidden_accumulation": 1.0},
        action_policy={"open_threshold": 0.5},
    )
    # weighted_sum = 0.4*3 + 0.9*1 = 2.1；total_weight = 3+1 = 4 → norm=0.525
    assert abs(res.hunt_score - 0.525) < 1e-9
    # top_hunt 按 score*weight 最大：0.4*3=1.2 > 0.9*1=0.9
    assert res.detail["top_hunt_code"] == "opening_auction_continuation"


# ---------------------------------------------------------------------------
# E. mutex_groups
# ---------------------------------------------------------------------------


def test_E1_mutex_group_keeps_highest_score_hunt_only():
    """两个 hunt 同属 mutex_group=event，仅保留 score 较高者参与聚合。

    2026-10-19 修正断言口径（原断言已过期）：T2 起 mutex 去重**只影响加权聚合与
    独立族计数**，不再从 ``hunt_signals`` 移除被淘汰的策略——被淘汰者必须留在
    快照里供审计，并记入 ``mutex_suppressed_trigger_codes``，以维持
    ``raw = independent + len(suppressed)`` 守恒（生产 A4 检查依赖该守恒）。
    """
    hunts = [
        _triggered("announcement_event", 0.4),
        _triggered("sector_leader_diffusion", 0.9),
        _triggered("opening_auction_continuation", 0.2),  # 无 group，保持原样
    ]
    mutex_groups = {
        "announcement_event": "event_like",
        "sector_leader_diffusion": "event_like",
    }
    res = _aggregate(
        hunts,
        [],
        action_policy={"open_threshold": 0.5},
        mutex_groups=mutex_groups,
    )
    # 分母只包含 sector_leader_diffusion (0.9) 和 opening_auction_continuation (0.2)，
    # 均分后 norm = (0.9+0.2)/2 = 0.55 → OPEN
    assert res.verdict == ActionVerdict.OPEN
    # 审计面：三条 triggered 全量保留，被淘汰者单独登记
    codes_in_signals = {r.strategy_code for r in res.hunt_signals}
    assert codes_in_signals == {
        "announcement_event",
        "sector_leader_diffusion",
        "opening_auction_continuation",
    }
    assert res.detail["mutex_suppressed_trigger_codes"] == ["announcement_event"]
    assert res.detail["selected_trigger_by_family"] == {
        "event_like": "sector_leader_diffusion",
        "opening_auction_continuation": "opening_auction_continuation",
    }
    # 聚合面：被淘汰者不进入归一化分母 → 0.55 而非 (0.9+0.2+0.4)/3=0.5
    assert abs((res.hunt_score or 0.0) - 0.55) < 1e-9
    # ``weighted_contributions`` 是**原始**贡献表（供归因重算用），保留全部 triggered
    assert res.detail["weighted_contributions"] == {
        "announcement_event": 0.4,
        "sector_leader_diffusion": 0.9,
        "opening_auction_continuation": 0.2,
    }
    assert res.detail["raw_triggered_hunt_count"] == 3
    assert res.detail["independent_triggered_hunt_count"] == 2
    assert res.detail["raw_triggered_hunt_count"] == res.detail[
        "independent_triggered_hunt_count"
    ] + len(res.detail["mutex_suppressed_trigger_codes"])


def test_E2_mutex_group_does_not_affect_other_groups():
    """mutex 只作用于上榜族；无 group 的策略与其它族不受影响。"""
    hunts = [
        _triggered("announcement_event", 0.3),
        _triggered("sector_leader_diffusion", 0.9),
        _triggered("opening_auction_continuation", 0.9),
        _triggered("hidden_accumulation", 0.1),
    ]
    mutex_groups = {
        "opening_auction_continuation": "price_only",
        "hidden_accumulation": "price_only",
    }
    res = _aggregate(hunts, [], mutex_groups=mutex_groups)
    surviving = {r.strategy_code for r in res.hunt_signals}
    # 审计面：四条全量保留（不因 mutex 移除）
    assert surviving == {
        "announcement_event",
        "sector_leader_diffusion",
        "opening_auction_continuation",
        "hidden_accumulation",
    }
    # price_only group 保留 opening_auction_continuation（0.9 > 0.1）
    assert res.detail["mutex_suppressed_trigger_codes"] == ["hidden_accumulation"]
    assert res.detail["selected_trigger_by_family"]["price_only"] == (
        "opening_auction_continuation"
    )
    # 其它无 group 的策略各自成族
    assert res.detail["independent_triggered_hunt_count"] == 3


def test_E3_mutex_group_is_hunt_only_not_applied_to_avoids():
    """mutex 去重**只作用于 hunt**：avoid 不做同族淘汰。

    依据：``aggregate_signals`` 的 Step 0 只对 ``raw_triggered_hunts`` 调用
    ``_resolve_family_ensemble``；avoid 裁决只看「有无触发 + severity」，
    多触发一个同族 avoid 不改变 verdict，无需去重。生产 group 4 的冻结成员里
    也只有 3 个 hunt 配了 ``mutex_group=abr_tick``，没有任何 avoid 上榜。
    """
    avoids = [
        _triggered("false_breakout_trap", 0.3),
        _triggered("high_distribution_divergence", 0.8),
    ]
    mutex_groups = {
        "false_breakout_trap": "price_risk",
        "high_distribution_divergence": "price_risk",
    }
    res = _aggregate([], avoids, mutex_groups=mutex_groups)
    surviving = {r.strategy_code for r in res.avoid_hits}
    # 两个 avoid 都保留：avoid 不走 mutex 淘汰
    assert surviving == {"false_breakout_trap", "high_distribution_divergence"}
    assert res.verdict == ActionVerdict.BLOCK_NEW_ENTRY
    # hunt 侧没有触发 → 独立族字段保持全零（T2：key 不因分支漂移）
    assert res.detail["mutex_suppressed_trigger_codes"] == []
    assert res.detail["independent_triggered_hunt_count"] == 0


# ---------------------------------------------------------------------------
# F. MISSING_DATA 处理
# ---------------------------------------------------------------------------


def test_F1_missing_hunt_does_not_count_in_score_but_recorded_in_detail():
    hunts = [
        _triggered("opening_auction_continuation", 0.8),
        _missing("northbound_flow"),
    ]
    res = _aggregate(hunts, [], action_policy={"open_threshold": 0.5})
    # missing 不计入：norm = 0.8/1.0 = 0.8
    assert abs(res.hunt_score - 0.8) < 1e-9
    assert "northbound_flow" in res.detail.get("hunt_missing_data", [])


def test_F2_all_missing_hunts_lead_to_hold():
    hunts = [_missing("announcement_event"), _missing("northbound_flow")]
    res = _aggregate(hunts, [])
    assert res.verdict == ActionVerdict.HOLD
    assert res.hunt_score == 0.0
    # reason 中记录数据缺失策略
    assert "announcement_event" in (res.reason_summary or "")


# ---------------------------------------------------------------------------
# G. 最小触发数门槛（Phase B-13，差距报告 2.3 止血）
# ---------------------------------------------------------------------------


def test_G1_min_triggered_hunts_for_open_blocks_single_hunt_breakthrough():
    """差距报告 2.3 核心止血：单 hunt 触发 + 原始 score 跨过 open_threshold 时，
    门槛 2 应阻止裁决为 OPEN，改为 HOLD。"""
    hunts = [
        _triggered("opening_auction_continuation", 0.6),
        _not_triggered("hidden_accumulation"),
        _not_triggered("announcement_event"),
    ]
    res = _aggregate(
        hunts,
        [],
        action_policy={
            "open_threshold": 0.52,
            "min_triggered_hunts_for_open": 2,
        },
        weight_mode="triggered_relative",
    )
    assert res.verdict == ActionVerdict.HOLD
    # 得分仍然如实计算暴露
    assert abs((res.hunt_score or 0) - 0.6) < 1e-9
    assert res.detail["triggered_hunt_count"] == 1
    assert res.detail["min_triggered_hunts_for_open"] == 2
    assert res.detail["open_ensemble_blocked"] is True
    assert "最小独立信号族门槛" in (res.reason_summary or "")


def test_G2_min_triggered_hunts_for_open_releases_when_two_hunts_trigger():
    """两个 hunt 同时触发 → 允许 OPEN。"""
    hunts = [
        _triggered("opening_auction_continuation", 0.6),
        _triggered("hidden_accumulation", 0.7),
        _not_triggered("announcement_event"),
    ]
    res = _aggregate(
        hunts,
        [],
        action_policy={
            "open_threshold": 0.52,
            "min_triggered_hunts_for_open": 2,
        },
        weight_mode="triggered_relative",
    )
    assert res.verdict == ActionVerdict.OPEN
    assert res.detail["triggered_hunt_count"] == 2
    assert res.detail["open_ensemble_blocked"] is False


def test_G3_default_min_triggered_preserves_historical_behaviour():
    """未配置 min_triggered_hunts_for_open → 默认 1，单 hunt 仍可 OPEN（向后兼容）。"""
    hunts = [
        _triggered("opening_auction_continuation", 0.6),
        _not_triggered("hidden_accumulation"),
    ]
    res = _aggregate(
        hunts,
        [],
        action_policy={"open_threshold": 0.52},
    )
    assert res.verdict == ActionVerdict.OPEN
    assert res.detail["min_triggered_hunts_for_open"] == 1


def test_G4_min_triggered_hunts_for_add_blocks_single_hunt_add():
    """has_position + 单 hunt 分数跨过 add_threshold + 门槛 2 → HOLD。"""
    hunts = [
        _triggered("opening_auction_continuation", 0.9),
        _not_triggered("hidden_accumulation"),
    ]
    res = _aggregate(
        hunts,
        [],
        action_policy={
            "open_threshold": 0.5,
            "add_threshold": 0.8,
            "min_triggered_hunts_for_add": 2,
        },
        has_position=True,
    )
    assert res.verdict == ActionVerdict.HOLD
    assert res.detail["add_ensemble_blocked"] is True
    assert res.detail["min_triggered_hunts_for_add"] == 2


def test_G5_min_triggered_hunts_for_add_releases_when_two_hunts_trigger():
    hunts = [
        _triggered("opening_auction_continuation", 0.9),
        _triggered("hidden_accumulation", 0.85),
    ]
    res = _aggregate(
        hunts,
        [],
        action_policy={
            "open_threshold": 0.5,
            "add_threshold": 0.8,
            "min_triggered_hunts_for_add": 2,
        },
        has_position=True,
    )
    assert res.verdict == ActionVerdict.ADD
    assert res.detail["add_ensemble_blocked"] is False


def test_G6_min_triggered_does_not_block_reduce_or_exit():
    """门槛仅限制 OPEN / ADD；弱信号退出不受影响。"""
    # 无 hunt 触发 + has_position + exit_threshold=0 → EXIT（与 B6 一致），
    # 无论门槛多高都不应阻断这条兜底路径。
    res_exit = _aggregate(
        [_not_triggered("opening_auction_continuation")],
        [],
        action_policy={
            "open_threshold": 0.5,
            "exit_threshold": 0.0,
            "min_triggered_hunts_for_open": 5,
            "min_triggered_hunts_for_add": 5,
        },
        has_position=True,
    )
    assert res_exit.verdict == ActionVerdict.EXIT

    # has_position + 单 hunt 触发低分 → REDUCE/EXIT 分支不受门槛影响
    hunts = [_triggered("opening_auction_continuation", 0.1)]
    res_reduce = _aggregate(
        hunts,
        [],
        action_policy={
            "open_threshold": 0.5,
            "add_threshold": 0.8,
            "reduce_threshold": 0.4,
            "exit_threshold": 0.15,
            "min_triggered_hunts_for_open": 3,
            "min_triggered_hunts_for_add": 3,
        },
        has_position=True,
    )
    assert res_reduce.verdict == ActionVerdict.EXIT


def test_G7_min_triggered_does_not_interfere_with_avoid_short_circuit():
    """avoid 短路不受门槛影响：avoid 触发直接 BLOCK_NEW_ENTRY。"""
    hunts = [_triggered("opening_auction_continuation", 0.9)]
    avoids = [_triggered("false_breakout_trap", 0.7)]
    res = _aggregate(
        hunts,
        avoids,
        action_policy={
            "open_threshold": 0.5,
            "min_triggered_hunts_for_open": 3,
        },
    )
    assert res.verdict == ActionVerdict.BLOCK_NEW_ENTRY


def test_G8_invalid_min_triggered_falls_back_to_one_in_aggregator():
    """聚合器层面，对非法配置兜底为 1；service 层 validator 另行拒绝（见
    ``_validate_action_policy``）。此测试聚焦 aggregator 本身的鲁棒性。"""
    hunts = [_triggered("opening_auction_continuation", 0.6)]
    res = _aggregate(
        hunts,
        [],
        action_policy={
            "open_threshold": 0.52,
            "min_triggered_hunts_for_open": "not-a-number",
            "min_triggered_hunts_for_add": 0,
        },
    )
    # 非法值 → 降级为 1（等同未配置），原行为保留
    assert res.verdict == ActionVerdict.OPEN
    assert res.detail["min_triggered_hunts_for_open"] == 1
    assert res.detail["min_triggered_hunts_for_add"] == 1


def test_G9_detail_exposes_ensemble_diagnostics_in_all_verdicts():
    """无论 OPEN / HOLD，detail 均暴露诊断字段便于审计。"""
    # 触发放行
    res_open = _aggregate(
        [
            _triggered("opening_auction_continuation", 0.6),
            _triggered("hidden_accumulation", 0.7),
        ],
        [],
        action_policy={
            "open_threshold": 0.52,
            "min_triggered_hunts_for_open": 2,
        },
    )
    for key in (
        "triggered_hunt_count",
        "min_triggered_hunts_for_open",
        "min_triggered_hunts_for_add",
        "open_ensemble_blocked",
        "add_ensemble_blocked",
    ):
        assert key in res_open.detail, f"missing {key} in OPEN detail"
    # 被门槛拦截
    res_blocked = _aggregate(
        [_triggered("opening_auction_continuation", 0.6)],
        [],
        action_policy={
            "open_threshold": 0.52,
            "min_triggered_hunts_for_open": 2,
        },
    )
    assert res_blocked.detail["open_ensemble_blocked"] is True


def test_evaluation_audit_present_even_on_avoid_and_ensemble_shortcuts():
    for avoid in ([], [_result("risk", StrategyResultStatus.TRIGGERED)]):
        result = aggregate_signals(
            symbol="600000",
            trade_date="2026-10-26",
            hunt_results=[_result("hunt", StrategyResultStatus.TRIGGERED, score=0.9)],
            avoid_results=avoid,
            action_policy={"min_triggered_hunts_for_open": 2},
            unevaluated_hunt_codes=["dropped"],
        )
        assert result.detail["unevaluated_hunt_codes"] == ["dropped"]
        assert result.detail["hunt_evaluation_complete"] is False
        assert result.detail["aggregate_action"] == result.verdict.value
        assert result.detail["decision_branch"] == ("avoid" if avoid else "scored_hunt")


def test_approved_weak_exit_policy_is_unchanged_by_audit_fix():
    common = {
        "symbol": "600000",
        "trade_date": "2026-10-26",
        "avoid_results": [],
        "has_position": True,
        "action_policy": {"exit_threshold": 0.18},
    }
    complete = aggregate_signals(
        **common, hunt_results=[_result("a", StrategyResultStatus.NOT_TRIGGERED)]
    )
    missing = aggregate_signals(
        **common, hunt_results=[_result("a", StrategyResultStatus.MISSING_DATA)]
    )
    dropped = aggregate_signals(
        **common,
        hunt_results=[_result("a", StrategyResultStatus.NOT_TRIGGERED)],
        unevaluated_hunt_codes=["b"],
    )
    assert complete.verdict == ActionVerdict.EXIT
    assert complete.detail["hunt_evaluation_complete"] is True
    assert missing.verdict == dropped.verdict == ActionVerdict.HOLD
    assert missing.detail["decision_branch"] == "no_effective_hunt"
