"""单元测试：Phase B-16 策略评分口径统一（差距报告 3.5 止血）。

覆盖 4 个层面：

1. StrategyMeta 层
   - 默认 score_normalization = "percentile_preferred"；
   - 4 个 rule_based 策略精确标注：
     announcement_event / index_rebalance / regulatory_risk_suppression / tail_execution_continuation；
   - 其余 9 个 enabled 策略保持 percentile_preferred。

2. 策略 detail.score_method 完整性
   - 4 个 rule_based 策略触发时必须写 score_method 子键，且值属于 rule_based 类目。
   - percentile_preferred 策略在冷启动（daily_bars < 30 日）触发时 score_method 属于
     legacy_fallback / legacy_no_cross_section 类目。

3. aggregator 诊断字段
   - _collect_score_method_diagnostics 对空输入 / 单策略 / 混合策略的返回。
   - classify_score_method 对已知 / 未知 / 非字符串的分类。
   - aggregate_signals 在 hunt-triggered 分支补齐 score_methods / score_method_classes /
     score_method_mixed / score_method_legacy_fallback_ratio 五个 detail 字段；
     avoid 短路 / 无 hunt 触发分支不产出审计字段（无 triggered_hunts 可审计）。

4. 回归
   - 诊断字段默认值（空集合）不影响 verdict / hunt_score 计算；
   - 未知 score_method 不触发 mixed 告警。
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from app.domain.factors.base import (
    FactorCache,
    FactorContext,
    FactorResult,
    FactorStatus,
)
from app.domain.strategies.base import (
    StrategyCategory,
    StrategyContext,
    StrategyResult,
    StrategyResultStatus,
    StrategyStatus,
)
from app.domain.strategies.registry import get_registry
from app.domain.strategies.signal_aggregator import (
    SCORE_METHOD_CLASS_LEGACY_FALLBACK,
    SCORE_METHOD_CLASS_PERCENTILE_DYNAMIC,
    SCORE_METHOD_CLASS_RULE_BASED,
    SCORE_METHOD_CLASS_UNKNOWN,
    ActionVerdict,
    _collect_score_method_diagnostics,
    aggregate_signals,
    classify_score_method,
)

_SYMBOL = "600000"
_TRADE_DATE = "2026-05-08"


# ---------------------------------------------------------------------------
# 工厂
# ---------------------------------------------------------------------------


def _triggered(
    code: str,
    score: float,
    *,
    score_method: str | None = None,
) -> StrategyResult:
    detail: dict[str, Any] = {}
    if score_method is not None:
        detail["score_method"] = score_method
    return StrategyResult(
        strategy_code=code,
        symbol=_SYMBOL,
        trade_date=_TRADE_DATE,
        status=StrategyResultStatus.TRIGGERED,
        score=score,
        detail=detail,
    )


def _set_factor(
    cache: FactorCache,
    name: str,
    value: Any,
    *,
    status: FactorStatus = FactorStatus.OK,
) -> None:
    cache.set(
        FactorResult(
            name=name,
            status=status,
            value=value,
            meta={"symbol": _SYMBOL, "trade_date": _TRADE_DATE},
        )
    )


def _build_ctx(
    *,
    factors: dict[str, Any] | None = None,
    daily_bars: pd.DataFrame | None = None,
    params: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> StrategyContext:
    cache = FactorCache()
    for name, value in (factors or {}).items():
        _set_factor(cache, name, value)
    fctx = FactorContext(
        symbol=_SYMBOL,
        trade_date=_TRADE_DATE,
        daily_bars=daily_bars,
        extra=extra or {},
    )
    return StrategyContext(factor_ctx=fctx, factor_cache=cache, params=params or {})


# ===========================================================================
# 1. StrategyMeta 层：字段标注
# ===========================================================================


class TestStrategyMetaScoreNormalization:
    def test_default_is_percentile_preferred(self):
        """新建 StrategyMeta 不填 score_normalization → 默认 percentile_preferred。"""
        # 直接访问任意 percentile_preferred 策略
        meta = get_registry().get_meta("opening_auction_continuation")
        assert meta is not None
        assert meta.score_normalization == "percentile_preferred"

    def test_rule_based_strategies_annotation(self):
        """4 个规则驱动策略必须标记为 rule_based_0_1。"""
        rule_based_codes = {
            "announcement_event",
            "index_rebalance",
            "regulatory_risk_suppression",
            "tail_execution_continuation",
        }
        registry = get_registry()
        for code in rule_based_codes:
            meta = registry.get_meta(code)
            assert meta is not None, f"{code} 必须在注册表中"
            assert meta.score_normalization == "rule_based_0_1", (
                f"{code} 必须为 rule_based_0_1：评分口径是 [0,1] 规则公式，"
                "不走 rolling/cross-section percentile。"
            )

    def test_percentile_preferred_strategies_annotation(self):
        """其余 9 个 enabled 策略保持 percentile_preferred。"""
        percentile_codes = {
            "opening_auction_continuation",
            "hidden_accumulation",
            "northbound_flow",
            "dragon_tiger",
            "sector_leader_diffusion",
            "false_breakout_trap",
            "high_distribution_divergence",
            "crowded_momentum_terminal",
            "machine_oscillation_harvest",
        }
        registry = get_registry()
        for code in percentile_codes:
            meta = registry.get_meta(code)
            assert meta is not None, f"{code} 必须在注册表中"
            assert meta.score_normalization == "percentile_preferred", (
                f"{code} 必须为 percentile_preferred：优先用横向 / 滚动分位，"
                "冷启动样本不足时 fallback 到 legacy_score。"
            )

    def test_all_enabled_strategies_have_known_normalization(self):
        """所有 enabled 策略 score_normalization 必须为已知值之一。"""
        registry = get_registry()
        known = {"percentile_preferred", "rule_based_0_1"}
        enabled_metas = registry.list_by_status(StrategyStatus.ENABLED)
        assert len(enabled_metas) >= 10
        for meta in enabled_metas:
            assert meta.score_normalization in known, (
                f"{meta.code} 的 score_normalization={meta.score_normalization!r} "
                f"不在 {known} 中，请显式标注。"
            )


# ===========================================================================
# 2. 策略 detail.score_method 完整性
# ===========================================================================


class TestStrategyDetailScoreMethod:
    """rule_based 策略在触发时必须在 detail 里写 score_method，便于聚合器审计。"""

    def test_announcement_event_triggered_emits_score_method(self):
        ctx = _build_ctx(
            factors={"event_score": 0.75, "risk_flag": False, "gap": 0.02},
        )
        result = (
            get_registry().get_instance("announcement_event").evaluate(ctx, _SYMBOL)
        )
        assert result.status == StrategyResultStatus.TRIGGERED
        assert result.detail.get("score_method") == "event_score_0_1"
        assert (
            classify_score_method(result.detail["score_method"])
            == SCORE_METHOD_CLASS_RULE_BASED
        )

    def test_index_rebalance_triggered_emits_score_method(self):
        ctx = _build_ctx(
            factors={
                "index_rebalance_score": 0.6,
                "northbound_flow": 1000.0,
                "ret_20": 0.05,
            },
        )
        result = get_registry().get_instance("index_rebalance").evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED
        assert result.detail.get("score_method") == "rebalance_score_0_1"
        assert "rebalance_boost" in result.detail
        assert (
            classify_score_method(result.detail["score_method"])
            == SCORE_METHOD_CLASS_RULE_BASED
        )

    def test_regulatory_risk_triggered_by_flag_emits_score_method(self):
        """risk_flag 触发时必须写 rule_based_0_1。"""
        ctx = _build_ctx(factors={"risk_flag": True, "event_score": 0.1})
        result = (
            get_registry()
            .get_instance("regulatory_risk_suppression")
            .evaluate(ctx, _SYMBOL)
        )
        assert result.status == StrategyResultStatus.TRIGGERED
        assert result.detail.get("score_method") == "rule_based_0_1"
        assert (
            classify_score_method(result.detail["score_method"])
            == SCORE_METHOD_CLASS_RULE_BASED
        )

    def test_regulatory_risk_triggered_by_event_score_emits_score_method(self):
        ctx = _build_ctx(factors={"risk_flag": False, "event_score": -0.9})
        result = (
            get_registry()
            .get_instance("regulatory_risk_suppression")
            .evaluate(ctx, _SYMBOL)
        )
        assert result.status == StrategyResultStatus.TRIGGERED
        assert result.detail.get("score_method") == "rule_based_0_1"

    def test_percentile_preferred_cold_start_falls_back_to_legacy(self):
        """opening_auction_continuation 无 60 日序列 → score_method = legacy_fallback。"""
        bars = pd.DataFrame(
            [
                {
                    "trade_date": "2026-05-07",
                    "open": 10.0,
                    "high": 10.05,
                    "low": 9.9,
                    "close": 10.0,
                    "volume": 1_000_000,
                    "turnover_rate": 0.02,
                },
                {
                    "trade_date": _TRADE_DATE,
                    "open": 10.3,
                    "high": 10.4,
                    "low": 10.2,
                    "close": 10.35,
                    "volume": 1_100_000,
                    "turnover_rate": 0.025,
                },
            ]
        )
        ctx = _build_ctx(
            factors={"gap": 0.03, "ma_5": 10.2, "ma_20": 10.0},
            daily_bars=bars,
        )
        result = (
            get_registry()
            .get_instance("opening_auction_continuation")
            .evaluate(ctx, _SYMBOL)
        )
        assert result.status == StrategyResultStatus.TRIGGERED
        assert result.detail.get("score_method") == "legacy_fallback"
        assert (
            classify_score_method(result.detail["score_method"])
            == SCORE_METHOD_CLASS_LEGACY_FALLBACK
        )


# ===========================================================================
# 3. aggregator 诊断字段
# ===========================================================================


class TestClassifyScoreMethod:
    def test_known_percentile_dynamic(self):
        assert (
            classify_score_method("rolling_pct_60d")
            == SCORE_METHOD_CLASS_PERCENTILE_DYNAMIC
        )
        assert (
            classify_score_method("cross_section_pct")
            == SCORE_METHOD_CLASS_PERCENTILE_DYNAMIC
        )

    def test_known_rule_based(self):
        for m in (
            "event_score_0_1",
            "rebalance_score_0_1",
            "rule_based_0_1",
            "legacy_no_history",
        ):
            assert classify_score_method(m) == SCORE_METHOD_CLASS_RULE_BASED, m

    def test_known_legacy_fallback(self):
        assert (
            classify_score_method("legacy_fallback")
            == SCORE_METHOD_CLASS_LEGACY_FALLBACK
        )
        assert (
            classify_score_method("legacy_no_cross_section")
            == SCORE_METHOD_CLASS_LEGACY_FALLBACK
        )

    def test_unknown_defaults_to_unknown(self):
        """未知 score_method 不抛异常 → unknown 类目。"""
        assert classify_score_method("something_new") == SCORE_METHOD_CLASS_UNKNOWN
        assert classify_score_method("") == SCORE_METHOD_CLASS_UNKNOWN
        assert classify_score_method(None) == SCORE_METHOD_CLASS_UNKNOWN
        assert classify_score_method(123) == SCORE_METHOD_CLASS_UNKNOWN


class TestCollectScoreMethodDiagnostics:
    def test_empty_input_returns_zero_shape(self):
        diag = _collect_score_method_diagnostics([])
        assert diag["score_methods"] == {}
        assert diag["score_method_classes"] == {}
        assert diag["score_method_class_counts"] == {}
        assert diag["score_method_mixed"] is False
        assert diag["score_method_legacy_fallback_ratio"] == 0.0

    def test_single_strategy_no_mix(self):
        hunts = [
            _triggered(
                "opening_auction_continuation", 0.8, score_method="rolling_pct_60d"
            )
        ]
        diag = _collect_score_method_diagnostics(hunts)
        assert diag["score_methods"] == {
            "opening_auction_continuation": "rolling_pct_60d"
        }
        assert diag["score_method_classes"] == {
            "opening_auction_continuation": SCORE_METHOD_CLASS_PERCENTILE_DYNAMIC,
        }
        assert diag["score_method_class_counts"] == {
            SCORE_METHOD_CLASS_PERCENTILE_DYNAMIC: 1
        }
        assert diag["score_method_mixed"] is False
        assert diag["score_method_legacy_fallback_ratio"] == 0.0

    def test_missing_score_method_recorded_as_none(self):
        """策略未写 score_method 时映射为 None + unknown class，不污染 mixed 判定。"""
        hunts = [
            _triggered("dragon_tiger", 0.7, score_method="cross_section_pct"),
            _triggered("opening_auction_continuation", 0.8),  # 无 detail.score_method
        ]
        diag = _collect_score_method_diagnostics(hunts)
        assert diag["score_methods"] == {
            "dragon_tiger": "cross_section_pct",
            "opening_auction_continuation": None,
        }
        assert (
            diag["score_method_classes"]["opening_auction_continuation"]
            == SCORE_METHOD_CLASS_UNKNOWN
        )
        # unknown 不计入 mixed 判定 → 只有 1 个 known class
        assert diag["score_method_mixed"] is False

    def test_mixed_percentile_and_rule_based(self):
        hunts = [
            _triggered(
                "opening_auction_continuation", 0.7, score_method="rolling_pct_60d"
            ),
            _triggered("announcement_event", 0.9, score_method="event_score_0_1"),
        ]
        diag = _collect_score_method_diagnostics(hunts)
        assert diag["score_method_mixed"] is True
        assert diag["score_method_class_counts"] == {
            SCORE_METHOD_CLASS_PERCENTILE_DYNAMIC: 1,
            SCORE_METHOD_CLASS_RULE_BASED: 1,
        }

    def test_mixed_percentile_and_legacy_fallback(self):
        hunts = [
            _triggered(
                "opening_auction_continuation", 0.7, score_method="rolling_pct_60d"
            ),
            _triggered("hidden_accumulation", 0.6, score_method="legacy_fallback"),
        ]
        diag = _collect_score_method_diagnostics(hunts)
        assert diag["score_method_mixed"] is True
        assert diag["score_method_legacy_fallback_ratio"] == 0.5

    def test_all_legacy_fallback_high_ratio(self):
        hunts = [
            _triggered(
                "opening_auction_continuation", 0.5, score_method="legacy_fallback"
            ),
            _triggered("hidden_accumulation", 0.6, score_method="legacy_fallback"),
            _triggered("northbound_flow", 0.7, score_method="legacy_no_cross_section"),
        ]
        diag = _collect_score_method_diagnostics(hunts)
        assert diag["score_method_mixed"] is False  # 同一 class，不算 mixed
        assert diag["score_method_legacy_fallback_ratio"] == 1.0

    def test_unknown_only_not_mixed(self):
        """全部 unknown 不触发 mixed；避免新增 score_method 时误告警。"""
        hunts = [
            _triggered("opening_auction_continuation", 0.7, score_method="brand_new"),
            _triggered("hidden_accumulation", 0.6),  # 无 score_method
        ]
        diag = _collect_score_method_diagnostics(hunts)
        assert diag["score_method_mixed"] is False


class TestAggregatorDiagnosticsIntegration:
    """aggregate_signals 把诊断字段写进 detail。"""

    def _aggregate(self, hunts, **kwargs):
        return aggregate_signals(
            symbol=_SYMBOL,
            trade_date=_TRADE_DATE,
            hunt_results=hunts,
            avoid_results=[],
            action_policy=kwargs.pop("action_policy", {"open_threshold": 0.5}),
            **kwargs,
        )

    def test_hunt_triggered_branch_contains_all_diagnostic_keys(self):
        hunts = [
            _triggered(
                "opening_auction_continuation", 0.7, score_method="rolling_pct_60d"
            ),
            _triggered("announcement_event", 0.8, score_method="event_score_0_1"),
        ]
        res = self._aggregate(hunts)
        assert res.verdict == ActionVerdict.OPEN
        for key in (
            "score_methods",
            "score_method_classes",
            "score_method_class_counts",
            "score_method_mixed",
            "score_method_legacy_fallback_ratio",
        ):
            assert key in res.detail, f"detail 中缺少 {key}"
        assert res.detail["score_method_mixed"] is True
        assert res.detail["score_method_class_counts"] == {
            SCORE_METHOD_CLASS_PERCENTILE_DYNAMIC: 1,
            SCORE_METHOD_CLASS_RULE_BASED: 1,
        }

    def test_not_mixed_when_all_percentile_dynamic(self):
        hunts = [
            _triggered(
                "opening_auction_continuation", 0.7, score_method="rolling_pct_60d"
            ),
            _triggered("dragon_tiger", 0.6, score_method="cross_section_pct"),
        ]
        res = self._aggregate(hunts)
        assert res.verdict == ActionVerdict.OPEN
        assert res.detail["score_method_mixed"] is False
        # 全部 percentile_dynamic → legacy_fallback_ratio=0
        assert res.detail["score_method_legacy_fallback_ratio"] == 0.0

    def test_avoid_short_circuit_keeps_diagnostics_keys(self):
        """avoid 短路时也要保留 ``score_method_*`` 键（全零值）。

        2026-10-19 修正：T2「key 不因分支漂移」——所有分支都调用
        ``_collect_score_method_diagnostics``，保证决策快照的 detail shape 稳定，
        下游审计（A1）不需要按分支判断键是否存在。
        """
        hunts = [
            _triggered(
                "opening_auction_continuation", 0.9, score_method="rolling_pct_60d"
            ),
        ]
        avoids = [
            StrategyResult(
                strategy_code="false_breakout_trap",
                symbol=_SYMBOL,
                trade_date=_TRADE_DATE,
                status=StrategyResultStatus.TRIGGERED,
                score=0.5,
            ),
        ]
        res = aggregate_signals(
            symbol=_SYMBOL,
            trade_date=_TRADE_DATE,
            hunt_results=hunts,
            avoid_results=avoids,
            avoid_policy="block_only",
        )
        assert res.verdict == ActionVerdict.BLOCK_NEW_ENTRY
        # avoid 分支不参与加权：诊断字段存在但为空集口径
        assert res.detail["score_method_mixed"] is False
        # avoid 分支的诊断只覆盖 triggered hunt（avoid 自身不参与 score_method 审计）
        assert res.detail["score_methods"] == {
            "opening_auction_continuation": "rolling_pct_60d"
        }
        assert res.detail["score_method_class_counts"] == {"percentile_dynamic": 1}
        assert res.detail["score_method_legacy_fallback_ratio"] == 0.0
        assert res.detail["score_method_audit_ok"] is True

    def test_no_hunt_trigger_hold_keeps_diagnostics_keys(self):
        """无 hunt 触发 → HOLD 分支同样保留全零诊断字段（key 不漂移）。"""
        res = self._aggregate([])  # 无 hunt 触发
        assert res.verdict == ActionVerdict.HOLD
        assert res.detail["score_method_mixed"] is False
        assert res.detail["score_methods"] == {}
        assert res.detail["score_method_class_counts"] == {}
        assert res.detail["score_method_unknown_count"] == 0
        assert res.detail["score_method_audit_ok"] is True

    def test_missing_score_method_does_not_flip_mixed_flag(self):
        """hunt 未写 score_method（历史占位策略）→ unknown 不触发 mixed。"""
        hunts = [
            _triggered(
                "opening_auction_continuation", 0.7, score_method="rolling_pct_60d"
            ),
            _triggered("hidden_accumulation", 0.6),  # 无 score_method
        ]
        res = self._aggregate(hunts)
        assert res.verdict == ActionVerdict.OPEN
        # unknown 不参与 mixed 判定（避免未分类 method 误告警）
        assert res.detail["score_method_mixed"] is False


# ===========================================================================
# 4. 回归：verdict / hunt_score 数值计算不受诊断字段影响
# ===========================================================================


class TestDiagnosticsNonIntrusion:
    """新增诊断字段不能改变 verdict / hunt_score 的数值输出。"""

    def test_norm_score_identical_with_or_without_score_method(self):
        """有 / 无 score_method 时 hunt_score 完全一致。"""
        hunts_with = [
            _triggered(
                "opening_auction_continuation", 0.7, score_method="rolling_pct_60d"
            ),
            _triggered("hidden_accumulation", 0.6, score_method="legacy_fallback"),
        ]
        hunts_without = [
            _triggered("opening_auction_continuation", 0.7),
            _triggered("hidden_accumulation", 0.6),
        ]
        res_with = aggregate_signals(
            symbol=_SYMBOL,
            trade_date=_TRADE_DATE,
            hunt_results=hunts_with,
            avoid_results=[],
            action_policy={"open_threshold": 0.5},
        )
        res_without = aggregate_signals(
            symbol=_SYMBOL,
            trade_date=_TRADE_DATE,
            hunt_results=hunts_without,
            avoid_results=[],
            action_policy={"open_threshold": 0.5},
        )
        assert res_with.verdict == res_without.verdict == ActionVerdict.OPEN
        assert res_with.hunt_score == res_without.hunt_score

    def test_legacy_fallback_ratio_is_diagnostic_only_not_penalty(self):
        """100% legacy_fallback 不会降低 hunt_score（仅作为审计指标）。"""
        hunts = [
            _triggered(
                "opening_auction_continuation", 0.8, score_method="legacy_fallback"
            ),
            _triggered("hidden_accumulation", 0.7, score_method="legacy_fallback"),
        ]
        res = aggregate_signals(
            symbol=_SYMBOL,
            trade_date=_TRADE_DATE,
            hunt_results=hunts,
            avoid_results=[],
            action_policy={"open_threshold": 0.5},
        )
        assert res.verdict == ActionVerdict.OPEN
        # score = (0.8 + 0.7) / 2 = 0.75
        assert abs(res.hunt_score - 0.75) < 1e-9
        # 100% legacy fallback 但不惩罚分数
        assert res.detail["score_method_legacy_fallback_ratio"] == 1.0


# ===========================================================================
# 5. category 校验：score_normalization 字段对 HUNT / AVOID 都存在且合法
# ===========================================================================


def test_avoid_strategies_also_have_score_normalization():
    """avoid 策略虽然没有 hunt_score 加权诉求，score_normalization 仍需存在（统一 contract）。"""
    registry = get_registry()
    for meta in registry.list_by_category(StrategyCategory.AVOID):
        assert hasattr(meta, "score_normalization")
        assert isinstance(meta.score_normalization, str)
        assert meta.score_normalization in {"percentile_preferred", "rule_based_0_1"}


# ===========================================================================
# 6. Phase c（差距报告 §2.1 c）：event LLM 路径 score_method 归类
# ===========================================================================


class TestEventLlmPathScoreMethodClassification:
    """新增的 4 个 LLM 链路 score_method 值归类。"""

    def test_classify_score_method_llm_mapped_to_rule_based(self):
        # "llm" 本身是"规则驱动 [0,1] 评分"的最佳形态
        assert classify_score_method("llm") == SCORE_METHOD_CLASS_RULE_BASED

    def test_classify_score_method_llm_disabled_mapped_to_legacy_fallback(self):
        assert (
            classify_score_method("llm_disabled_keyword")
            == SCORE_METHOD_CLASS_LEGACY_FALLBACK
        )

    def test_classify_score_method_budget_exceeded_mapped_to_legacy_fallback(self):
        assert (
            classify_score_method("llm_budget_exceeded_keyword")
            == SCORE_METHOD_CLASS_LEGACY_FALLBACK
        )

    def test_classify_score_method_call_failed_mapped_to_legacy_fallback(self):
        assert (
            classify_score_method("llm_call_failed_keyword")
            == SCORE_METHOD_CLASS_LEGACY_FALLBACK
        )

    def test_classify_score_method_keyword_neutral_mapped_to_rule_based(self):
        # neutral 是"正确的无信号"，归 rule_based 不污染 legacy_fallback 比例
        assert classify_score_method("keyword_neutral") == SCORE_METHOD_CLASS_RULE_BASED

    def test_legacy_fallback_ratio_reflects_event_llm_health(self):
        """端到端：当 hunt triggered 里既有 event LLM disabled 又有 percentile，诊断字段能正确分类。"""
        from app.domain.strategies.signal_aggregator import (
            _collect_score_method_diagnostics,
        )

        hunts = [
            _triggered("announcement_event", 0.8, score_method="llm_disabled_keyword"),
            _triggered(
                "opening_auction_continuation", 0.7, score_method="rolling_pct_60d"
            ),
        ]
        diag = _collect_score_method_diagnostics(hunts)
        # 1 条 event 策略走了关键词退化 → legacy_fallback
        assert diag["score_method_legacy_fallback_ratio"] == 0.5
        # legacy_fallback vs percentile_dynamic 两类 → mixed=True
        assert diag["score_method_mixed"] is True
