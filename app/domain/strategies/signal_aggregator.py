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
# MISSING_DATA 处理策略（Phase B-17，差距报告 3.6 止血）
# ---------------------------------------------------------------------------
#
# 问题背景（见 `docs/common/Q-Hunter项目vs文档差距与可优化点分析报告.md` §3.6）：
# 原 aggregator 对 MISSING_DATA 采用**单一对称**保守口径：
# - avoid MISSING_DATA → 不视为触发（不阻断，避免因源故障误伤开仓）；
# - hunt MISSING_DATA → 不计入分数（不参与分母也不参与分子）。
#
# 但这对 ``weight_mode="absolute_contribution"`` 实际是"既不分母也不分子"，
# 对 avoid 侧则是"风控空白不被感知"——在数据可用性不稳的真实链路下风险较大。
#
# 本次引入 action_policy 级的 ``missing_data_policy`` 配置（字符串）：
#
# - ``"tolerant"``（默认，完全等同原行为）：
#     * avoid MISSING_DATA：不视为触发；
#     * hunt MISSING_DATA：不计入分数也不计入分母（absolute_contribution 下与 triggered_relative 一致）。
#
# - ``"strict"``（严格保守口径，避免数据空白下盲目开仓）：
#     * avoid MISSING_DATA → 视为 TRIGGERED 计入 ``triggered_avoids``，并参与 ``avoid_severity`` 分级；
#       * 命中 `hard_exit_avoid_codes` 且 has_position=True → EXIT；
#       * 否则按 group 级 avoid_policy（force_exit → EXIT / 其它 → BLOCK_NEW_ENTRY）。
#     * hunt MISSING_DATA → 在 absolute_contribution 下**加入分母**（权重视为"可评估但未触发"），
#       triggered_relative 下依然不参与（否则该模式语义被破坏）。
#     * reason_summary 会显式标记"strict：数据缺失已升级为触发/阻断"。
#
# - ``"weighted_penalty"``（平滑降权，适合对数据可用性敏感但希望继续运行的组合）：
#     * avoid MISSING_DATA：不阻断（同 tolerant）；
#     * hunt MISSING_DATA：按缺失权重比例下调归一化分数——
#         ``penalty_factor = missing_hunt_weight / all_hunt_weight``
#         ``adjusted_norm_score = raw_norm_score * (1 - penalty_factor)``
#       其中分母 ``all_hunt_weight`` 统计 TRIGGERED / NOT_TRIGGERED / MISSING_DATA 三类权重之和。
#     * detail 中会暴露 ``missing_hunt_weight_ratio`` 与 ``raw_norm_score``，便于审计。
#
# 非法值（非字符串 / 未知字符串）在 aggregator 层静默 fallback 到 ``"tolerant"``；
# service 层 ``_validate_action_policy`` 会在入库前拒绝非法值（两级互补）。
MISSING_DATA_POLICY_TOLERANT = "tolerant"
MISSING_DATA_POLICY_STRICT = "strict"
MISSING_DATA_POLICY_WEIGHTED_PENALTY = "weighted_penalty"
SUPPORTED_MISSING_DATA_POLICIES: frozenset[str] = frozenset(
    {
        MISSING_DATA_POLICY_TOLERANT,
        MISSING_DATA_POLICY_STRICT,
        MISSING_DATA_POLICY_WEIGHTED_PENALTY,
    }
)


def _coerce_missing_data_policy(raw: Any) -> str:
    """将任意输入规范化为合法的 missing_data_policy。

    - None / 非字符串 / 未知字符串 → 退回 ``"tolerant"``（保持历史行为）。
    - 字符串前后空白被忽略；大小写敏感（与 avoid_policy / weight_mode 保持一致）。
    """
    if not isinstance(raw, str):
        return MISSING_DATA_POLICY_TOLERANT
    value = raw.strip()
    if value not in SUPPORTED_MISSING_DATA_POLICIES:
        return MISSING_DATA_POLICY_TOLERANT
    return value


# ---------------------------------------------------------------------------
# 评分口径分类（Phase B-16，差距报告 3.5 止血）
# ---------------------------------------------------------------------------
#
# 策略层 ``StrategyResult.detail.score_method`` 的字符串会落入下面三类：
#
# - ``"percentile_dynamic"``：
#     * ``rolling_pct_60d``（60 日滚动分位）
#     * ``cross_section_pct``（同日候选池横向分位）
#     这类评分具备自适应分布，尺度在 [0, 1] 并随样本重标定。
#
# - ``"rule_based"``：
#     * ``event_score_0_1`` / ``rebalance_score_0_1`` / ``rule_based_0_1`` /
#       ``legacy_no_history``（tail_execution_continuation 规则评分）
#     这类评分不涉及分位归一，直接是 [0, 1] 规则公式产出，代价是不同策略间的
#     绝对尺度可能不可比——但在 triggered_relative 模式下每票独立归一化,
#     尺度不一致的风险主要出现在 absolute_contribution 模式下的 hunt 间加权。
#
# - ``"legacy_fallback"``：
#     * ``legacy_fallback`` / ``legacy_no_cross_section``
#     percentile_preferred 策略在冷启动（< 30 日样本）时的兜底口径。
#     出现频率反映数据健康度：长期高比例 → 该策略的横向/滚动样本覆盖不足，
#     应检查 data_source_registry 对应链路。
#
# 分类目的：aggregator 暴露 ``score_methods`` / ``score_method_classes`` /
# ``score_method_mixed`` 三个 detail 字段，便于决策快照 / 归因层审计单次决策
# 是否把不同尺度的分数直接相加（差距报告 3.5 "aggregator 简单加权时其实是把
# 不同尺度直接相加"的根源止血）。
SCORE_METHOD_CLASS_PERCENTILE_DYNAMIC = "percentile_dynamic"
SCORE_METHOD_CLASS_RULE_BASED = "rule_based"
SCORE_METHOD_CLASS_LEGACY_FALLBACK = "legacy_fallback"
SCORE_METHOD_CLASS_UNKNOWN = "unknown"

_SCORE_METHOD_CLASS_MAP: dict[str, str] = {
    # percentile 派生：rolling / cross-section
    "rolling_pct_60d": SCORE_METHOD_CLASS_PERCENTILE_DYNAMIC,
    "cross_section_pct": SCORE_METHOD_CLASS_PERCENTILE_DYNAMIC,
    # 规则驱动：事件类 / 尾盘规则 / LLM [0,1] 评分
    "event_score_0_1": SCORE_METHOD_CLASS_RULE_BASED,
    "rebalance_score_0_1": SCORE_METHOD_CLASS_RULE_BASED,
    "rule_based_0_1": SCORE_METHOD_CLASS_RULE_BASED,
    "legacy_no_history": SCORE_METHOD_CLASS_RULE_BASED,
    # 冷启动 fallback：percentile_preferred 策略在样本不足时退化
    "legacy_fallback": SCORE_METHOD_CLASS_LEGACY_FALLBACK,
    "legacy_no_cross_section": SCORE_METHOD_CLASS_LEGACY_FALLBACK,
    "legacy_source_sample_insufficient": SCORE_METHOD_CLASS_LEGACY_FALLBACK,
    "legacy_cross_section_unavailable": SCORE_METHOD_CLASS_LEGACY_FALLBACK,
    # 未上榜是龙虎榜策略的正常无信号，不应污染数据降级比例。
    "not_listed": SCORE_METHOD_CLASS_RULE_BASED,
    # Phase c（差距报告 §2.1 c）：event LLM 链路审计。
    # `llm` 本身就是"规则驱动 [0,1] 评分"的最佳形态（LLM 产出经 event_provider 归一化）。
    "llm": SCORE_METHOD_CLASS_RULE_BASED,
    # 以下三类都代表 LLM 路径退化到关键词粗分，归入 legacy_fallback 让诊断字段
    # `score_method_legacy_fallback_ratio` 能直接反映 event 链路健康度：
    "llm_disabled_keyword": SCORE_METHOD_CLASS_LEGACY_FALLBACK,
    "llm_budget_exceeded_keyword": SCORE_METHOD_CLASS_LEGACY_FALLBACK,
    "llm_call_failed_keyword": SCORE_METHOD_CLASS_LEGACY_FALLBACK,
    # neutral 事件本就不需要 LLM，算"正确的无信号"，归 rule_based 不污染 legacy 比例。
    "keyword_neutral": SCORE_METHOD_CLASS_RULE_BASED,
}


def classify_score_method(method: Any) -> str:
    """将策略 detail 中的 ``score_method`` 字符串映射到 3 个归一类目。

    返回 ``"percentile_dynamic"`` / ``"rule_based"`` / ``"legacy_fallback"`` / ``"unknown"``
    其中之一；未知或缺失返回 ``"unknown"`` 而非抛异常，避免因新增 score_method
    时 aggregator 崩溃（后续在 registry 扩展时再归类）。
    """
    if not isinstance(method, str) or not method:
        return SCORE_METHOD_CLASS_UNKNOWN
    return _SCORE_METHOD_CLASS_MAP.get(method, SCORE_METHOD_CLASS_UNKNOWN)


def _collect_score_method_diagnostics(
    triggered_hunts: list[StrategyResult],
) -> dict[str, Any]:
    """聚合 triggered hunt 的 score_method / score_method_class 审计字段。

    返回字段：
    - ``score_methods``: ``{code: score_method_str | None}``，None 表示策略未写 detail.score_method。
    - ``score_method_classes``: ``{code: class_str}``（percentile_dynamic / rule_based / legacy_fallback / unknown）。
    - ``score_method_class_counts``: ``{class: count}``，便于快速扫描 legacy fallback 占比。
    - ``score_method_mixed``: bool，是否混合 >1 个 class（unknown 不计入 mixed 判定以免污染告警）。
    - ``score_method_legacy_fallback_ratio``: float，legacy_fallback 占触发 hunt 数比例（0~1）。

    空列表返回全零空字段，保持 detail shape 稳定。
    """
    methods: dict[str, str | None] = {}
    classes: dict[str, str] = {}
    class_counts: dict[str, int] = {}
    for result in triggered_hunts:
        code = result.strategy_code
        raw_method = None
        if isinstance(result.detail, dict):
            raw_method = result.detail.get("score_method")
        method_str = raw_method if isinstance(raw_method, str) else None
        methods[code] = method_str
        cls = classify_score_method(method_str)
        classes[code] = cls
        class_counts[cls] = class_counts.get(cls, 0) + 1

    # mixed：仅统计 known 类目是否 >1（legacy_fallback vs percentile_dynamic vs rule_based），
    # unknown 忽略；避免未分类的新 method 误触发审计告警。
    known_classes = {c for c in classes.values() if c != SCORE_METHOD_CLASS_UNKNOWN}
    mixed = len(known_classes) > 1

    total_triggered = len(triggered_hunts)
    legacy_ratio = 0.0
    if total_triggered > 0:
        legacy_ratio = (
            class_counts.get(SCORE_METHOD_CLASS_LEGACY_FALLBACK, 0) / total_triggered
        )

    return {
        "score_methods": methods,
        "score_method_classes": classes,
        "score_method_class_counts": class_counts,
        "score_method_mixed": mixed,
        "score_method_legacy_fallback_ratio": round(legacy_ratio, 4),
    }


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
    hunt_score: float | None = None  # 归一化 hunt 加权得分（0-1）
    avoid_triggered: bool = False  # 是否有 avoid 策略触发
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
    weight_mode: str = "triggered_relative",
    action_policy: dict[str, Any] | None = None,
    has_position: bool = False,
    mutex_groups: dict[str, str] | None = None,
    hard_exit_avoid_codes: set[str] | frozenset[str] | None = None,
    non_escalatable_missing_avoid_codes: set[str] | frozenset[str] | None = None,
) -> AggregatedSignal:
    """
    将多个策略结果聚合为最终动作裁决。

    完整聚合逻辑：

    Step 1: Avoid 阶段
    - 收集所有 triggered 的 avoid 结果（MISSING_DATA 不视为触发，保守处理）
    - 如果有 avoid 触发：
      - Phase B-14（差距报告 2.4）：按策略级 `avoid_severity` 分级裁决。
        由调用方传入 `hard_exit_avoid_codes`（从 StrategyMeta.avoid_severity="hard_exit"
        派生），命中其中任一策略且 `has_position=True` → EXIT，覆盖 group 级 avoid_policy。
      - 否则回退到组级 avoid_policy 语义：
        - avoid_policy == "block_only" → verdict = BLOCK_NEW_ENTRY
        - avoid_policy == "force_exit" + has_position=True → verdict = EXIT
        - avoid_policy == "force_exit" + has_position=False → verdict = BLOCK_NEW_ENTRY
          （无持仓场景下无标的可 EXIT，语义等价于仅阻断新开仓）

    Step 2: Hunt 加权评分
    - 对每个 triggered 的 hunt 结果：
      - score_i = result.score * weight_i（weight 默认 1.0）
    - total_score = sum(score_i)
    - `triggered_relative`：norm_score = total_score / sum(triggered hunt 权重)
    - `absolute_contribution`：norm_score = total_score / sum(可评估 hunt 权重)

    Step 3: 阈值判定
    - 无持仓：norm_score >= open_threshold 且 triggered_count >= min_triggered_hunts_for_open → OPEN
    - 有持仓：
      - norm_score >= add_threshold 且 triggered_count >= min_triggered_hunts_for_add → ADD
      - norm_score <= exit_threshold → EXIT
      - norm_score <= reduce_threshold → REDUCE
    - 无 hunt 触发 → HOLD

    Step 4: MISSING_DATA 处理（Phase B-17，差距报告 3.6 止血）

    - 由 action_policy 的 ``missing_data_policy`` 字段控制，三档：
      ``tolerant`` / ``strict`` / ``weighted_penalty``（默认 ``tolerant`` 保持历史行为）。
    - ``tolerant``（原行为）：avoid MISSING_DATA 不阻断；hunt MISSING_DATA 不计分也不计分母。
    - ``strict``：avoid MISSING_DATA **视为 TRIGGERED**（参与 avoid_severity 分级裁决）；
      hunt MISSING_DATA 在 ``absolute_contribution`` 模式下加入分母（相当于"可评估但未贡献"）。
    - ``weighted_penalty``：avoid MISSING_DATA 不阻断；hunt MISSING_DATA 按
      ``missing_weight / total_weight(incl. missing)`` 比例线性下调 norm_score。
    - 见 signal_aggregator 文件头部说明与 ``_coerce_missing_data_policy``。

    Step 5: 最小触发数门槛（Phase B-13，差距报告 2.3 止血）
    - 由 action_policy 的 min_triggered_hunts_for_open / min_triggered_hunts_for_add 控制。
    - 默认值均为 1，保持历史行为；设置 >= 2 时，会在 triggered_relative 模式下抵消"单 hunt 原始
      score 跨过开仓线"的噪声陷阱，强制要求多信号共振（见 docs/common/group-recommendations.md）。
    - 仅限制 OPEN / ADD 这类激进动作；REDUCE / EXIT / HOLD 不受影响，避免门槛反向阻止退出。

    Step 6: 评分口径审计（Phase B-16，差距报告 3.5 止血）
    - 不改变 verdict / hunt_score 的数值计算；仅在 triggered hunts 存在时附加审计字段：
      * ``score_methods``: {code: detail.score_method 字符串}，策略未声明则 None。
      * ``score_method_classes``: {code: class}，class ∈ {percentile_dynamic, rule_based,
        legacy_fallback, unknown}（分类表见 ``_SCORE_METHOD_CLASS_MAP`` / ``classify_score_method``）。
      * ``score_method_class_counts``: {class: count}。
      * ``score_method_mixed``: bool，当本次加权同时混合 >1 个 known class → 表示把"分位派生
        评分"与"规则评分 / legacy fallback"直接相加；下游决策快照与归因层可据此打审计标签。
      * ``score_method_legacy_fallback_ratio``: legacy_fallback / triggered_hunt_count 的比例，
        反映当前批次 percentile_preferred 策略的冷启动退化健康度。
    - 与 ``StrategyMeta.score_normalization`` 声明字段互为验证：
      * ``percentile_preferred`` 策略在 triggered 时，score_method 应落在 percentile_dynamic
        （样本 >=30）或 legacy_fallback（冷启动）；
      * ``rule_based_0_1`` 策略在 triggered 时应稳定落在 rule_based。
    - 诊断字段仅出现在 hunt-triggered 分支的 detail 中；其它分支（avoid 短路 / 无触发 HOLD）
      不产生 triggered hunts，故不需要口径审计。
    """
    _weights = weights or {}
    _action_policy = action_policy or {}
    _hard_exit_set: frozenset[str] = (
        frozenset(hard_exit_avoid_codes) if hard_exit_avoid_codes else frozenset()
    )

    if mutex_groups:

        def _deduplicate_by_mutex(
            results: list[StrategyResult],
        ) -> list[StrategyResult]:
            grouped: dict[str, list[StrategyResult]] = {}
            passthrough: list[StrategyResult] = []
            for result in results:
                mutex_group = mutex_groups.get(result.strategy_code)
                if not mutex_group:
                    passthrough.append(result)
                    continue
                grouped.setdefault(mutex_group, []).append(result)

            selected = [
                max(group_items, key=lambda r: r.score if r.score is not None else -1.0)
                for group_items in grouped.values()
            ]
            return passthrough + selected

        hunt_results = _deduplicate_by_mutex(hunt_results)
        avoid_results = _deduplicate_by_mutex(avoid_results)

    open_threshold = float(_action_policy.get("open_threshold", threshold))
    add_threshold_raw = _action_policy.get("add_threshold")
    reduce_threshold_raw = _action_policy.get("reduce_threshold")
    exit_threshold_raw = _action_policy.get("exit_threshold")
    add_threshold = float(add_threshold_raw) if add_threshold_raw is not None else 1.01
    reduce_threshold = (
        float(reduce_threshold_raw) if reduce_threshold_raw is not None else -1.0
    )
    exit_threshold = (
        float(exit_threshold_raw) if exit_threshold_raw is not None else -1.0
    )

    # Phase B-13：最小触发数门槛（差距报告 2.3 "单 hunt 触发陷阱"）。
    # 仅约束激进动作 OPEN / ADD；默认 1 保持向后兼容。
    def _coerce_min_triggered(key: str) -> int:
        raw = _action_policy.get(key)
        if raw is None:
            return 1
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return 1
        return value if value >= 1 else 1

    min_triggered_hunts_for_open = _coerce_min_triggered("min_triggered_hunts_for_open")
    min_triggered_hunts_for_add = _coerce_min_triggered("min_triggered_hunts_for_add")

    # Phase B-17（差距报告 3.6）：MISSING_DATA 处理策略。
    # 默认 "tolerant"，完全等同历史行为；非法值静默 fallback 到 tolerant。
    missing_data_policy = _coerce_missing_data_policy(
        _action_policy.get("missing_data_policy")
    )

    # ------------------------------------------------------------------
    # Step 1: Avoid 阶段
    # ------------------------------------------------------------------
    # tolerant / weighted_penalty：MISSING_DATA 不视为触发（原行为）。
    # strict：MISSING_DATA 视为 TRIGGERED，参与 avoid_severity 分级 & group avoid_policy。
    # 例外：meta.missing_data_escalatable=False 的 avoid（如 tick 依赖）永不被 strict 升级，
    # 保证源故障只让本策略 MISSING，不阻断全组开仓 / force_exit。
    non_escalatable_missing_codes = set(non_escalatable_missing_avoid_codes or ())
    missing_data_avoids = [
        r for r in avoid_results if r.status == StrategyResultStatus.MISSING_DATA
    ]
    escalatable_missing_avoids = [
        r
        for r in missing_data_avoids
        if r.strategy_code not in non_escalatable_missing_codes
    ]
    triggered_avoids_raw = [
        r for r in avoid_results if r.status == StrategyResultStatus.TRIGGERED
    ]
    if missing_data_policy == MISSING_DATA_POLICY_STRICT:
        # 保序：先真实 TRIGGERED，再升级的 MISSING_DATA。上层 reason 摘要依赖此顺序便于审计。
        triggered_avoids = triggered_avoids_raw + escalatable_missing_avoids
        missing_avoids_escalated = escalatable_missing_avoids
    else:
        triggered_avoids = triggered_avoids_raw
        missing_avoids_escalated = []

    if triggered_avoids:
        # Phase B-14（差距报告 2.4）：按策略级 `avoid_severity` 分级裁决。
        # - 若任一触发的 avoid 策略在 `hard_exit_avoid_codes` 中且 has_position=True
        #   → verdict=EXIT（覆盖 group 级 avoid_policy="block_only"）；
        # - 否则回退到 group 级 avoid_policy（历史行为，保持向后兼容）：
        #   - "force_exit" → EXIT（无论有无持仓；历史契约，由下游按 `symbol in local_positions` 自行过滤）
        #   - 其它 → BLOCK_NEW_ENTRY
        # 注意：hard_exit 升级仅在 has_position=True 时生效，是为避免"无持仓还 EXIT"
        # 扰乱上层日志与 DecisionSnapshot 语义；这是向前兼容的严格化。
        hard_exit_hits = [
            r for r in triggered_avoids if r.strategy_code in _hard_exit_set
        ]
        if hard_exit_hits and has_position:
            verdict = ActionVerdict.EXIT
            severity_resolved = "hard_exit"
        elif avoid_policy == "force_exit":
            verdict = ActionVerdict.EXIT
            severity_resolved = "group_force_exit"
        else:
            verdict = ActionVerdict.BLOCK_NEW_ENTRY
            severity_resolved = "block_only"

        reason_parts = [
            f"avoid 触发: {', '.join(r.strategy_code for r in triggered_avoids)}"
        ]
        if hard_exit_hits:
            reason_parts.append(
                f"其中 hard_exit 触发: {', '.join(r.strategy_code for r in hard_exit_hits)}"
            )
        if missing_avoids_escalated:
            # strict 下数据缺失被升级，显式告知调用方这不是真实触发而是保守阻断。
            reason_parts.append(
                "strict missing_data_policy：avoid 数据缺失已升级为触发: "
                f"{', '.join(r.strategy_code for r in missing_avoids_escalated)}"
            )
        non_block_missing = [
            r for r in missing_data_avoids if r not in missing_avoids_escalated
        ]
        if non_block_missing:
            reason_parts.append(
                "avoid 数据缺失（未阻断"
                + (
                    "/已隔离不升级"
                    if any(
                        r.strategy_code in non_escalatable_missing_codes
                        for r in non_block_missing
                    )
                    else ""
                )
                + f"): {', '.join(r.strategy_code for r in non_block_missing)}"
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
                "avoid_missing_data_escalated": [
                    r.strategy_code for r in missing_avoids_escalated
                ],
                "avoid_policy": avoid_policy,
                "avoid_severity_resolved": severity_resolved,
                "hard_exit_avoids": [r.strategy_code for r in hard_exit_hits],
                "weight_mode": weight_mode,
                "missing_data_policy": missing_data_policy,
                "has_position": has_position,
                "action_policy": {
                    "open_threshold": open_threshold,
                    "add_threshold": add_threshold_raw,
                    "reduce_threshold": reduce_threshold_raw,
                    "exit_threshold": exit_threshold_raw,
                },
            },
        )

    # ------------------------------------------------------------------
    # Step 2: Hunt 加权评分
    # ------------------------------------------------------------------
    # 分离 MISSING_DATA 的 hunt 结果（默认不参与计分；strict / weighted_penalty 另行处理）
    missing_data_hunts = [
        r for r in hunt_results if r.status == StrategyResultStatus.MISSING_DATA
    ]
    # triggered 的 hunt 结果（score 不为 None 才参与计分）
    triggered_hunts = [
        r
        for r in hunt_results
        if r.status == StrategyResultStatus.TRIGGERED and r.score is not None
    ]

    available_hunts = [
        r
        for r in hunt_results
        if r.status
        in (StrategyResultStatus.TRIGGERED, StrategyResultStatus.NOT_TRIGGERED)
    ]

    # Phase B-17：strict 下 absolute_contribution 把 MISSING_DATA 纳入分母（"可评估但未贡献"）。
    # triggered_relative 语义是"已触发权重归一化"，纳入 missing 会破坏该模式初衷，保持原行为。
    strict_absolute = (
        missing_data_policy == MISSING_DATA_POLICY_STRICT
        and weight_mode == "absolute_contribution"
    )

    missing_hunt_weight = sum(
        _weights.get(r.strategy_code, 1.0) for r in missing_data_hunts
    )
    available_hunt_weight = sum(
        _weights.get(r.strategy_code, 1.0) for r in available_hunts
    )
    triggered_hunt_weight = sum(
        _weights.get(r.strategy_code, 1.0) for r in triggered_hunts
    )

    if weight_mode == "absolute_contribution":
        total_weight = (
            available_hunt_weight + missing_hunt_weight
            if strict_absolute
            else available_hunt_weight
        )
    else:
        # 仅用 triggered hunt 的权重总和做归一化，
        # 避免大量 NOT_TRIGGERED 策略稀释分数导致永远无法达到阈值
        total_weight = triggered_hunt_weight

    # ------------------------------------------------------------------
    # Step 3: 阈值判定
    # ------------------------------------------------------------------
    if not triggered_hunts or total_weight <= 0:
        # 无有效 hunt 触发，或权重为零。
        # 对已有持仓，允许按弱信号阈值触发 REDUCE / EXIT；无持仓保持 HOLD。
        norm_score = 0.0
        if has_position and 0 <= exit_threshold and norm_score <= exit_threshold:
            verdict = ActionVerdict.EXIT
            reason = f"无有效 hunt 触发，且得分 {norm_score:.4f} <= 退出阈值 {exit_threshold}"
        elif has_position and 0 <= reduce_threshold and norm_score <= reduce_threshold:
            verdict = ActionVerdict.REDUCE
            reason = f"无有效 hunt 触发，且得分 {norm_score:.4f} <= 减仓阈值 {reduce_threshold}"
        else:
            verdict = ActionVerdict.HOLD
            reason = "无 hunt 策略触发"

        if missing_data_hunts:
            reason += f"；数据缺失策略: {', '.join(r.strategy_code for r in missing_data_hunts)}"

        return AggregatedSignal(
            symbol=symbol,
            trade_date=trade_date,
            verdict=verdict,
            hunt_score=norm_score,
            hunt_signals=hunt_results,
            avoid_hits=[],
            reason_summary=reason,
            detail={
                "hunt_missing_data": [r.strategy_code for r in missing_data_hunts],
                "avoid_missing_data": [r.strategy_code for r in missing_data_avoids],
                "weight_mode": weight_mode,
                "missing_data_policy": missing_data_policy,
                "has_position": has_position,
                "action_policy": {
                    "open_threshold": open_threshold,
                    "add_threshold": add_threshold_raw,
                    "reduce_threshold": reduce_threshold_raw,
                    "exit_threshold": exit_threshold_raw,
                },
            },
        )

    # 加权累计得分（triggered_hunts 中 score 已过滤为非 None）
    weighted_sum = sum(
        (r.score or 0.0) * _weights.get(r.strategy_code, 1.0) for r in triggered_hunts
    )
    raw_norm_score = weighted_sum / total_weight

    # Phase B-17：weighted_penalty 按 missing 权重比例下调 norm_score。
    # 分母统计 TRIGGERED / NOT_TRIGGERED / MISSING_DATA 三类权重之和，
    # 缺一策略等效下调 ``w_missing / w_all`` 比例；全部可用时 penalty=0 无影响。
    missing_hunt_weight_ratio = 0.0
    if (
        missing_data_policy == MISSING_DATA_POLICY_WEIGHTED_PENALTY
        and missing_hunt_weight > 0
    ):
        combined_weight = available_hunt_weight + missing_hunt_weight
        if combined_weight > 0:
            missing_hunt_weight_ratio = missing_hunt_weight / combined_weight
            # clamp 理论上不超过 1，但浮点安全起见显式截断
            missing_hunt_weight_ratio = max(0.0, min(1.0, missing_hunt_weight_ratio))
    norm_score = raw_norm_score * (1.0 - missing_hunt_weight_ratio)

    top_hunt = max(
        triggered_hunts,
        key=lambda r: (r.score or 0.0) * _weights.get(r.strategy_code, 1.0),
    )

    triggered_count = len(triggered_hunts)
    # 达到开仓阈值但 triggered 数不足时，认为是单 hunt 噪声突破，动作降级为 HOLD。
    open_ensemble_ok = triggered_count >= min_triggered_hunts_for_open
    add_ensemble_ok = triggered_count >= min_triggered_hunts_for_add
    open_ensemble_blocked = False
    add_ensemble_blocked = False

    # 阈值判定
    if has_position:
        if norm_score >= add_threshold:
            if add_ensemble_ok:
                verdict = ActionVerdict.ADD
                reason = (
                    f"hunt 加权得分 {norm_score:.4f} >= 加仓阈值 {add_threshold}，"
                    f"触发策略: {', '.join(r.strategy_code for r in triggered_hunts)}"
                )
            else:
                # 分数够，但触发数不足 min_triggered_hunts_for_add → 降级 HOLD。
                add_ensemble_blocked = True
                verdict = ActionVerdict.HOLD
                reason = (
                    f"hunt 加权得分 {norm_score:.4f} >= 加仓阈值 {add_threshold}，"
                    f"但仅 {triggered_count} 个 hunt 触发，未达到最小触发数门槛 "
                    f"{min_triggered_hunts_for_add}（min_triggered_hunts_for_add），降级 HOLD；"
                    f"触发策略: {', '.join(r.strategy_code for r in triggered_hunts)}"
                )
        elif 0 <= exit_threshold and norm_score <= exit_threshold:
            verdict = ActionVerdict.EXIT
            reason = (
                f"hunt 加权得分 {norm_score:.4f} <= 退出阈值 {exit_threshold}，"
                f"触发策略: {', '.join(r.strategy_code for r in triggered_hunts)}"
            )
        elif 0 <= reduce_threshold and norm_score <= reduce_threshold:
            verdict = ActionVerdict.REDUCE
            reason = (
                f"hunt 加权得分 {norm_score:.4f} <= 减仓阈值 {reduce_threshold}，"
                f"触发策略: {', '.join(r.strategy_code for r in triggered_hunts)}"
            )
        else:
            verdict = ActionVerdict.HOLD
            reason = (
                f"hunt 加权得分 {norm_score:.4f} 未达到加仓阈值 {add_threshold}，"
                f"且未触发减仓/退出，触发策略: {', '.join(r.strategy_code for r in triggered_hunts)}"
            )
    else:
        if norm_score >= open_threshold:
            if open_ensemble_ok:
                verdict = ActionVerdict.OPEN
                reason = (
                    f"hunt 加权得分 {norm_score:.4f} >= 开仓阈值 {open_threshold}，"
                    f"触发策略: {', '.join(r.strategy_code for r in triggered_hunts)}"
                )
            else:
                # 分数够，但触发数不足 min_triggered_hunts_for_open → 降级 HOLD。
                # 这是 docs/common/Q-Hunter项目vs文档差距与可优化点分析报告.md 2.3
                # 的"单 hunt 触发陷阱"核心止血点。
                open_ensemble_blocked = True
                verdict = ActionVerdict.HOLD
                reason = (
                    f"hunt 加权得分 {norm_score:.4f} >= 开仓阈值 {open_threshold}，"
                    f"但仅 {triggered_count} 个 hunt 触发，未达到最小触发数门槛 "
                    f"{min_triggered_hunts_for_open}（min_triggered_hunts_for_open），降级 HOLD；"
                    f"触发策略: {', '.join(r.strategy_code for r in triggered_hunts)}"
                )
        else:
            verdict = ActionVerdict.HOLD
            reason = (
                f"hunt 加权得分 {norm_score:.4f} < 开仓阈值 {open_threshold}，信号不足，"
                f"触发策略: {', '.join(r.strategy_code for r in triggered_hunts)}"
            )

    if missing_data_hunts:
        if missing_data_policy == MISSING_DATA_POLICY_WEIGHTED_PENALTY:
            reason += (
                f"；weighted_penalty：数据缺失权重占比 "
                f"{missing_hunt_weight_ratio:.2%}，原始得分 {raw_norm_score:.4f} → 调整后 "
                f"{norm_score:.4f}；缺失策略: "
                f"{', '.join(r.strategy_code for r in missing_data_hunts)}"
            )
        else:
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
            "raw_norm_score": raw_norm_score,
            "threshold": threshold,
            "open_threshold": open_threshold,
            "add_threshold": add_threshold_raw,
            "reduce_threshold": reduce_threshold_raw,
            "exit_threshold": exit_threshold_raw,
            "weight_mode": weight_mode,
            "missing_data_policy": missing_data_policy,
            "missing_hunt_weight": missing_hunt_weight,
            "missing_hunt_weight_ratio": missing_hunt_weight_ratio,
            "has_position": has_position,
            "top_hunt_code": top_hunt.strategy_code,
            "hunt_missing_data": [r.strategy_code for r in missing_data_hunts],
            "avoid_missing_data": [r.strategy_code for r in missing_data_avoids],
            "avoid_policy": avoid_policy,
            "triggered_hunt_count": triggered_count,
            "min_triggered_hunts_for_open": min_triggered_hunts_for_open,
            "min_triggered_hunts_for_add": min_triggered_hunts_for_add,
            "open_ensemble_blocked": open_ensemble_blocked,
            "add_ensemble_blocked": add_ensemble_blocked,
            # Phase B-16（差距报告 3.5）：triggered hunt 评分口径审计字段。
            # score_method_mixed=True 表示本次加权把不同尺度（percentile vs rule_based
            # vs legacy_fallback）的分数直接相加，下游决策快照 / 归因层可据此打标签。
            **_collect_score_method_diagnostics(triggered_hunts),
        },
    )
