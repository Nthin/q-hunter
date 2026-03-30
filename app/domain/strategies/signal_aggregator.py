"""信号聚合器：定义动作枚举、结果结构、完整聚合逻辑。

T7 阶段实现完整加权聚合算法，替换 T5 骨架。
聚合规则（冻结）：avoid 优先 → hunt 加权 → action contract
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from app.domain.strategies.base import StrategyResult, StrategyResultStatus


# ---------------------------------------------------------------------------
# 动作枚举（Action Contract）
# ---------------------------------------------------------------------------


class ActionVerdict(str, Enum):
    """最终动作裁决。"""
    BLOCK_NEW_ENTRY = "block_new_entry"
    OPEN = "open"
    ADD = "add"
    REDUCE = "reduce"
    EXIT = "exit"
    HOLD = "hold"


# ---------------------------------------------------------------------------
# 聚合结果
# ---------------------------------------------------------------------------


@dataclass
class AggregatedSignal:
    """单个标的在单个时刻的多策略聚合结果。"""
    symbol: str
    trade_date: str
    verdict: ActionVerdict
    hunt_score: float | None = None    # 归一化 hunt 加权得分（0-1）
    avoid_triggered: bool = False      # 是否有 avoid 策略触发
    hunt_signals: list[StrategyResult] = field(default_factory=list)
    avoid_hits: list[StrategyResult] = field(default_factory=list)
    reason_summary: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 聚合入口（T7 完整实现）
# ---------------------------------------------------------------------------


def aggregate_signals(
    symbol: str,
    trade_date: str,
    hunt_results: list[StrategyResult],
    avoid_results: list[StrategyResult],
    weights: dict[str, float] | None = None,
    threshold: float = 1.0,
    avoid_policy: str = "block_only",
) -> AggregatedSignal:
    """
    将多个策略结果聚合为最终动作裁决。

    完整聚合逻辑：

    Step 1: Avoid 阶段
    - 收集所有 triggered 的 avoid 结果（MISSING_DATA 不视为触发，保守处理）
    - 如果有 avoid 触发：
      - avoid_policy == "block_only" → verdict = BLOCK_NEW_ENTRY
      - avoid_policy == "force_exit" → verdict = EXIT

    Step 2: Hunt 加权评分
    - 对每个 triggered 的 hunt 结果：
      - score_i = result.score * weight_i（weight 默认 1.0）
    - total_score = sum(score_i)
    - 归一化：norm_score = total_score / sum(所有 hunt 权重)（含未触发的）

    Step 3: 阈值判定
    - norm_score >= threshold → OPEN
    - norm_score > 0 but < threshold → HOLD（信号不够强）
    - 无 hunt 触发 → HOLD

    Step 4: MISSING_DATA 处理
    - avoid 结果中有 MISSING_DATA → 不视为触发（不阻断）
    - hunt 结果中有 MISSING_DATA → 不计入分数，但在 detail 中记录
    """
    _weights = weights or {}

    # ------------------------------------------------------------------
    # Step 1: Avoid 阶段
    # ------------------------------------------------------------------
    # MISSING_DATA 不视为触发，只处理 TRIGGERED 状态
    triggered_avoids = [
        r for r in avoid_results
        if r.status == StrategyResultStatus.TRIGGERED
    ]
    missing_data_avoids = [
        r for r in avoid_results
        if r.status == StrategyResultStatus.MISSING_DATA
    ]

    if triggered_avoids:
        # 根据 avoid_policy 决定裁决类型
        if avoid_policy == "force_exit":
            verdict = ActionVerdict.EXIT
        else:
            # 默认 block_only
            verdict = ActionVerdict.BLOCK_NEW_ENTRY

        reason_parts = [f"avoid 触发: {', '.join(r.strategy_code for r in triggered_avoids)}"]
        if missing_data_avoids:
            reason_parts.append(
                f"avoid 数据缺失（未阻断）: {', '.join(r.strategy_code for r in missing_data_avoids)}"
            )

        return AggregatedSignal(
            symbol=symbol,
            trade_date=trade_date,
            verdict=verdict,
            avoid_triggered=True,
            avoid_hits=triggered_avoids,
            hunt_signals=hunt_results,
            reason_summary="; ".join(reason_parts),
            detail={
                "avoid_missing_data": [r.strategy_code for r in missing_data_avoids],
                "avoid_policy": avoid_policy,
            },
        )

    # ------------------------------------------------------------------
    # Step 2: Hunt 加权评分
    # ------------------------------------------------------------------
    # 分离 MISSING_DATA 的 hunt 结果（不参与计分）
    missing_data_hunts = [
        r for r in hunt_results
        if r.status == StrategyResultStatus.MISSING_DATA
    ]
    # triggered 的 hunt 结果（score 不为 None 才参与计分）
    triggered_hunts = [
        r for r in hunt_results
        if r.status == StrategyResultStatus.TRIGGERED and r.score is not None
    ]

    # 计算所有 hunt（非 MISSING_DATA）的权重总和，用于归一化
    valid_hunt_results = [
        r for r in hunt_results
        if r.status != StrategyResultStatus.MISSING_DATA
    ]
    total_weight = sum(_weights.get(r.strategy_code, 1.0) for r in valid_hunt_results)

    # ------------------------------------------------------------------
    # Step 3: 阈值判定
    # ------------------------------------------------------------------
    if not triggered_hunts or total_weight <= 0:
        # 无有效 hunt 触发，或权重为零
        reason = "无 hunt 策略触发"
        if missing_data_hunts:
            reason += f"；数据缺失策略: {', '.join(r.strategy_code for r in missing_data_hunts)}"

        return AggregatedSignal(
            symbol=symbol,
            trade_date=trade_date,
            verdict=ActionVerdict.HOLD,
            hunt_score=0.0,
            hunt_signals=hunt_results,
            avoid_hits=[],
            reason_summary=reason,
            detail={
                "hunt_missing_data": [r.strategy_code for r in missing_data_hunts],
                "avoid_missing_data": [r.strategy_code for r in missing_data_avoids],
            },
        )

    # 加权累计得分（triggered_hunts 中 score 已过滤为非 None）
    weighted_sum = sum(
        (r.score or 0.0) * _weights.get(r.strategy_code, 1.0)
        for r in triggered_hunts
    )
    norm_score = weighted_sum / total_weight

    # 阈值判定
    if norm_score >= threshold:
        verdict = ActionVerdict.OPEN
        reason = (
            f"hunt 加权得分 {norm_score:.4f} >= 阈值 {threshold}，"
            f"触发策略: {', '.join(r.strategy_code for r in triggered_hunts)}"
        )
    else:
        verdict = ActionVerdict.HOLD
        reason = (
            f"hunt 加权得分 {norm_score:.4f} < 阈值 {threshold}，信号不足，"
            f"触发策略: {', '.join(r.strategy_code for r in triggered_hunts)}"
        )

    if missing_data_hunts:
        reason += f"；数据缺失策略（未计分）: {', '.join(r.strategy_code for r in missing_data_hunts)}"

    return AggregatedSignal(
        symbol=symbol,
        trade_date=trade_date,
        verdict=verdict,
        hunt_score=norm_score,
        avoid_triggered=False,
        hunt_signals=hunt_results,
        avoid_hits=[],
        reason_summary=reason,
        detail={
            "weighted_sum": weighted_sum,
            "total_weight": total_weight,
            "norm_score": norm_score,
            "threshold": threshold,
            "hunt_missing_data": [r.strategy_code for r in missing_data_hunts],
            "avoid_missing_data": [r.strategy_code for r in missing_data_avoids],
            "avoid_policy": avoid_policy,
        },
    )
