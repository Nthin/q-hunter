"""单元测试：Phase B-18 event_provider LLM 预算优先级（差距报告 3.10 止血）。

qh 实测事实（2026-05-08 probe）
-------------------------------
- 巨潮 POST ``hisAnnouncement/query`` 无视客户端 ``pageSize``，固定 ~30 条 / 页；
  传 50 也只返回 30。故 ``fetch_market_events`` 默认 ``page_size=30``。
- 单 seDate 在 ``totalRecordNum=15381`` 级别时，szse 约第 24 页、sse 约第 62 页后
  服务端返回非 JSON / 5xx；``_query_column`` 遇到异常即停止并保留已得结果。
  因此 "200 batch × 20 = 4000" 事件级换算是对 batch 语义的误读（真实预算以事件为单位）。

本测试覆盖：

1. 预算分配按 ``_LLM_PRIORITY_ORDER``（regulatory > announcement_negative >
   announcement_positive > index_rebalance）稳定排序：低预算下 regulatory 必保住。
2. ``ScoreFreezeManifest.llm_truncated`` / ``llm_truncated_by_type`` 按 event_type
   归档被截断条数，用于 qh 预算告警。
3. 预算为 0 时等同禁用 LLM（回落 keyword），不会误判为 "budget 为 None 取默认"。
4. 同优先级内保持 idx 稳定（同 event_type 内部按输入顺序落位）。
5. ``_llm_priority_rank`` 对未知 event_type 返回尾端（>= len(_LLM_PRIORITY_ORDER)）。
6. ``fetch_market_events`` 默认 ``page_size=30``，qh 实测口径。
"""

from __future__ import annotations

import inspect
from typing import Any
from unittest.mock import patch

import pytest

from app.services.data.event_provider import (
    EventDataProvider,
    RawEventItem,
    SCORE_METHOD_KEYWORD_NEUTRAL,
    SCORE_METHOD_LLM,
    SCORE_METHOD_LLM_BUDGET_EXCEEDED_KEYWORD,
    SCORE_METHOD_LLM_CALL_FAILED_KEYWORD,
    SCORE_METHOD_LLM_DISABLED_KEYWORD,
    _LLM_PRIORITY_ORDER,
    _llm_priority_rank,
)


# ---------------------------------------------------------------------------
# 辅助：构造 RawEventItem
# ---------------------------------------------------------------------------


def _mk_event(fp: str, event_type: str, symbol: str = "600000") -> RawEventItem:
    return RawEventItem(
        event_fingerprint=fp,
        symbol=symbol,
        event_type=event_type,
        raw_text=f"[{event_type}] {fp}",
    )


# ---------------------------------------------------------------------------
# fake LLM scorer：只记录被送入 LLM 的 fingerprint 列表
# ---------------------------------------------------------------------------


class _FakeLLMScorer:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def score_batch(self, requests: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
        self.calls.extend(requests)
        out: dict[int, dict[str, Any]] = {}
        for req in requests:
            out[req["index"]] = {
                "score": 0.42,
                "risk_flag": req["event_type"] == "regulatory",
                "model": "fake-llm",
                "reasoning": "fake",
            }
        return out


@pytest.fixture()
def fake_scorer() -> _FakeLLMScorer:
    return _FakeLLMScorer()


@pytest.fixture()
def provider(fake_scorer: _FakeLLMScorer):
    """EventDataProvider 注入 fake scorer + 关闭冻结 DB I/O + LLM 开关打开。"""
    ep = EventDataProvider()
    ep._llm_scorer = fake_scorer  # type: ignore[attr-defined]

    class _FakeSettings:
        llm_enabled = True
        llm_call_budget_per_run = 200
        llm_batch_size = 20
        llm_model = "fake-llm"

    with (
        patch.object(
            EventDataProvider, "_load_frozen_scores", staticmethod(lambda fps: {})
        ),
        patch.object(
            EventDataProvider, "_persist_scores_batch", staticmethod(lambda *a, **kw: set())
        ),
        patch.object(EventDataProvider, "_get_symbol_business_context", return_value=""),
        # ``score_events`` 内用 ``from app.core.config import settings`` 引入，
        # 必须在源模块上 patch 才能拦截 llm_enabled / llm_call_budget_per_run 等查询。
        patch("app.core.config.settings", _FakeSettings()),
    ):
        yield ep


# ---------------------------------------------------------------------------
# 1. _llm_priority_rank 基线
# ---------------------------------------------------------------------------


class TestPriorityRank:
    def test_priority_order_constant_is_stable(self) -> None:
        assert _LLM_PRIORITY_ORDER == (
            "regulatory",
            "announcement_negative",
            "announcement_positive",
            "index_rebalance",
        )

    @pytest.mark.parametrize(
        "event_type,expected",
        [
            ("regulatory", 0),
            ("announcement_negative", 1),
            ("announcement_positive", 2),
            ("index_rebalance", 3),
        ],
    )
    def test_known_types_return_their_index(self, event_type: str, expected: int) -> None:
        assert _llm_priority_rank(event_type) == expected

    def test_unknown_type_returns_tail(self) -> None:
        # 未知类型视为低优先级（等于 len）
        assert _llm_priority_rank("neutral") == len(_LLM_PRIORITY_ORDER)
        assert _llm_priority_rank("") == len(_LLM_PRIORITY_ORDER)
        assert _llm_priority_rank("future_new_type") == len(_LLM_PRIORITY_ORDER)


# ---------------------------------------------------------------------------
# 2. 预算优先级截断：regulatory 必进 LLM
# ---------------------------------------------------------------------------


class TestBudgetPriorityTruncation:
    def test_regulatory_preserved_when_budget_lt_candidates(
        self, provider: EventDataProvider, fake_scorer: _FakeLLMScorer
    ) -> None:
        # 6 个事件 / 3 类；budget=2：应保住 1 × regulatory + 1 × announcement_negative
        events = [
            _mk_event("idx_a", "index_rebalance"),
            _mk_event("pos_a", "announcement_positive"),
            _mk_event("neg_a", "announcement_negative"),
            _mk_event("reg_a", "regulatory"),
            _mk_event("neg_b", "announcement_negative"),
            _mk_event("pos_b", "announcement_positive"),
        ]
        scores = provider.score_events(events, llm_call_budget=2)

        scored_fps = {c["fingerprint"] for c in fake_scorer.calls}
        # regulatory 必进；接下来应是最早的 announcement_negative（neg_a）
        assert "reg_a" in scored_fps
        assert "neg_a" in scored_fps
        assert len(scored_fps) == 2

        # 未进 LLM 的事件仍应在 scores 里（回落 keyword），但 llm_response.method != "llm"
        assert set(scores.keys()) == {e.event_fingerprint for e in events}
        non_llm = {
            fp for fp, r in scores.items()
            if r.llm_response.get("method") != "llm"
        }
        assert non_llm == {"idx_a", "pos_a", "neg_b", "pos_b"}

    def test_budget_zero_disables_llm(
        self, provider: EventDataProvider, fake_scorer: _FakeLLMScorer
    ) -> None:
        events = [
            _mk_event("reg_a", "regulatory"),
            _mk_event("pos_a", "announcement_positive"),
        ]
        provider.score_events(events, llm_call_budget=0)
        assert fake_scorer.calls == []  # 0 等同禁用 LLM，不走批量评分

    def test_budget_large_enough_all_pass(
        self, provider: EventDataProvider, fake_scorer: _FakeLLMScorer
    ) -> None:
        events = [
            _mk_event("reg_a", "regulatory"),
            _mk_event("pos_a", "announcement_positive"),
            _mk_event("idx_a", "index_rebalance"),
        ]
        provider.score_events(events, llm_call_budget=10)
        assert {c["fingerprint"] for c in fake_scorer.calls} == {
            "reg_a",
            "pos_a",
            "idx_a",
        }

    def test_neutral_events_never_hit_llm(
        self, provider: EventDataProvider, fake_scorer: _FakeLLMScorer
    ) -> None:
        # neutral 不属于 _LLM_WORTHY_TYPES，不占用预算也不会被截断记账
        events = [
            _mk_event("neu_a", "neutral"),
            _mk_event("neu_b", "neutral"),
            _mk_event("reg_a", "regulatory"),
        ]
        provider.score_events(events, llm_call_budget=1)
        # regulatory 是唯一 worthy 候选 × budget=1 → 不会触发截断
        assert {c["fingerprint"] for c in fake_scorer.calls} == {"reg_a"}


# ---------------------------------------------------------------------------
# 3. 同优先级内保持稳定顺序
# ---------------------------------------------------------------------------


class TestStableOrderWithinSamePriority:
    def test_same_type_preserves_input_order(
        self, provider: EventDataProvider, fake_scorer: _FakeLLMScorer
    ) -> None:
        # 4 个 announcement_negative + budget=2 → 保留前 2 个（idx 顺序）
        events = [
            _mk_event("neg_1", "announcement_negative"),
            _mk_event("neg_2", "announcement_negative"),
            _mk_event("neg_3", "announcement_negative"),
            _mk_event("neg_4", "announcement_negative"),
        ]
        provider.score_events(events, llm_call_budget=2)
        scored_fps = [c["fingerprint"] for c in fake_scorer.calls]
        # 截断后两条；进入 LLM 的是 neg_1 / neg_2（同优先级按 idx 稳定排序）
        assert set(scored_fps) == {"neg_1", "neg_2"}

    def test_cross_type_keeps_priority(
        self, provider: EventDataProvider, fake_scorer: _FakeLLMScorer
    ) -> None:
        # 顺序上 index_rebalance 在前，但优先级低，应被 regulatory / negative 挤出
        events = [
            _mk_event("idx_a", "index_rebalance"),
            _mk_event("idx_b", "index_rebalance"),
            _mk_event("neg_a", "announcement_negative"),
            _mk_event("reg_a", "regulatory"),
        ]
        provider.score_events(events, llm_call_budget=2)
        scored_fps = {c["fingerprint"] for c in fake_scorer.calls}
        assert scored_fps == {"reg_a", "neg_a"}


# ---------------------------------------------------------------------------
# 4. manifest 截断审计字段：llm_truncated_by_type
# ---------------------------------------------------------------------------


class TestManifestTruncationBreakdown:
    def test_manifest_fields_exist_in_dataclass(self) -> None:
        from app.services.data.event_provider import ScoreFreezeManifest

        mf = ScoreFreezeManifest()
        # 新字段存在且默认空 dict
        assert hasattr(mf, "llm_truncated_by_type")
        assert mf.llm_truncated_by_type == {}

    def test_truncation_tracked_via_debug_log(
        self,
        provider: EventDataProvider,
        fake_scorer: _FakeLLMScorer,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        events = [
            _mk_event("reg_a", "regulatory"),
            _mk_event("neg_a", "announcement_negative"),
            _mk_event("pos_a", "announcement_positive"),
            _mk_event("idx_a", "index_rebalance"),
            _mk_event("idx_b", "index_rebalance"),
        ]
        with caplog.at_level("DEBUG", logger="data.event_provider"):
            provider.score_events(events, llm_call_budget=2)
        # 日志里应出现 llm_truncated=3 以及分类统计
        joined = "\n".join(r.getMessage() for r in caplog.records)
        assert "llm_truncated=3" in joined
        # 被挤出的 3 条：2 × index_rebalance + 1 × announcement_positive
        assert "'index_rebalance': 2" in joined or "index_rebalance': 2" in joined
        assert "'announcement_positive': 1" in joined or "announcement_positive': 1" in joined


# ---------------------------------------------------------------------------
# 5. fetch_market_events 默认 page_size=30（qh 实测口径）
# ---------------------------------------------------------------------------


class TestFetchMarketEventsSignature:
    def test_default_page_size_is_30(self) -> None:
        # 差距报告 3.10：CnInfo 无视客户端 pageSize 固定 30 条/页。
        # 本方法签名默认应与服务端实际行为对齐，避免调用方传 50 产生误导。
        sig = inspect.signature(EventDataProvider.fetch_market_events)
        assert sig.parameters["page_size"].default == 30

    def test_priority_order_stable_for_forward_compat(self) -> None:
        # 未来若新增 event_type，应追加到 _LLM_PRIORITY_ORDER 末尾，
        # 以避免测试中隐式依赖 regulatory 固定在第 0 位。
        assert _LLM_PRIORITY_ORDER[0] == "regulatory"
        assert "index_rebalance" in _LLM_PRIORITY_ORDER


# ---------------------------------------------------------------------------
# 6. Phase c（差距报告 §2.1 c）：score_method 审计字段
# ---------------------------------------------------------------------------
#
# EventScoreResult.llm_response["score_method"] 需反映真实 LLM 链路路径：
# - "llm"                         ：LLM 成功
# - "llm_disabled_keyword"        ：settings.llm_enabled=False / scorer 未就绪
# - "llm_budget_exceeded_keyword" ：LLM 启用但本条被 priority 截断
# - "llm_call_failed_keyword"     ：LLM 启用 + 进入 batch 但返回不完整 / 异常
# - "keyword_neutral"             ：neutral 事件，天然不进 LLM 路径
#
# 这些值向下游透传到 StrategyResult.detail.score_method，并由
# signal_aggregator._SCORE_METHOD_CLASS_MAP 归到 legacy_fallback / rule_based 两类。


class _AlwaysFailScorer:
    """模拟 LLM scorer 调用异常，触发 llm_call_failed_keyword 路径。"""

    def __init__(self) -> None:
        self.calls = 0

    def score_batch(self, requests: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
        self.calls += 1
        raise RuntimeError("simulated scorer outage")


def _run_score_events(
    *,
    events: list[RawEventItem],
    llm_enabled: bool,
    budget: int,
    scorer: Any = None,
    llm_call_budget: int | None = None,
) -> dict[str, Any]:
    """统一的 score_events 调用包装，把 settings / scorer / budget 全部注入。

    返回 ``EventDataProvider.score_events`` 的输出 dict。
    """

    class _FakeSettings:
        pass

    fake_settings = _FakeSettings()
    fake_settings.llm_enabled = llm_enabled
    fake_settings.llm_call_budget_per_run = budget
    fake_settings.llm_batch_size = 20
    fake_settings.llm_model = "fake-llm"

    ep = EventDataProvider()
    if scorer is not None:
        ep._llm_scorer = scorer  # type: ignore[attr-defined]

    with (
        patch.object(
            EventDataProvider, "_load_frozen_scores", staticmethod(lambda fps: {})
        ),
        patch.object(
            EventDataProvider, "_persist_scores_batch", staticmethod(lambda *a, **kw: set())
        ),
        patch.object(EventDataProvider, "_get_symbol_business_context", return_value=""),
        patch("app.core.config.settings", fake_settings),
    ):
        return ep.score_events(events, llm_call_budget=llm_call_budget)


class TestScoreMethodAuditField:
    def test_score_method_llm_when_llm_succeeds(self, fake_scorer: _FakeLLMScorer) -> None:
        events = [_mk_event("reg_a", "regulatory")]
        result = _run_score_events(
            events=events, llm_enabled=True, budget=200, scorer=fake_scorer
        )
        assert result["reg_a"].llm_response["score_method"] == SCORE_METHOD_LLM
        assert result["reg_a"].llm_response["method"] == "llm"

    def test_score_method_disabled_keyword_when_llm_off(self) -> None:
        # llm_enabled=False → 全部 LLM-worthy 事件走 keyword，score_method="llm_disabled_keyword"
        events = [
            _mk_event("reg_a", "regulatory"),
            _mk_event("pos_a", "announcement_positive"),
        ]
        result = _run_score_events(events=events, llm_enabled=False, budget=200)
        for fp in ("reg_a", "pos_a"):
            assert (
                result[fp].llm_response["score_method"]
                == SCORE_METHOD_LLM_DISABLED_KEYWORD
            )

    def test_score_method_budget_exceeded_for_truncated_events(
        self, fake_scorer: _FakeLLMScorer
    ) -> None:
        # budget=1 + 2 × regulatory：第 1 条进 LLM（"llm"），第 2 条被截断（"llm_budget_exceeded_keyword"）
        events = [
            _mk_event("reg_a", "regulatory"),
            _mk_event("reg_b", "regulatory"),
        ]
        result = _run_score_events(
            events=events,
            llm_enabled=True,
            budget=200,
            scorer=fake_scorer,
            llm_call_budget=1,
        )
        methods = {fp: result[fp].llm_response["score_method"] for fp in result}
        # reg_a 保留在前（同优先级内按 idx 稳定排序）
        assert methods["reg_a"] == SCORE_METHOD_LLM
        assert methods["reg_b"] == SCORE_METHOD_LLM_BUDGET_EXCEEDED_KEYWORD

    def test_score_method_budget_zero_maps_to_llm_disabled(self) -> None:
        # budget=0 等同禁用 LLM（整体链路不可用），归 llm_disabled_keyword 而非 budget_exceeded。
        events = [_mk_event("reg_a", "regulatory")]
        result = _run_score_events(
            events=events, llm_enabled=True, budget=200, llm_call_budget=0
        )
        assert (
            result["reg_a"].llm_response["score_method"]
            == SCORE_METHOD_LLM_DISABLED_KEYWORD
        )

    def test_score_method_call_failed_when_scorer_raises(self) -> None:
        # scorer.score_batch 抛异常 → llm_batch_results 为空，但事件已进入候选 → "llm_call_failed_keyword"
        events = [_mk_event("reg_a", "regulatory")]
        result = _run_score_events(
            events=events,
            llm_enabled=True,
            budget=200,
            scorer=_AlwaysFailScorer(),
        )
        assert (
            result["reg_a"].llm_response["score_method"]
            == SCORE_METHOD_LLM_CALL_FAILED_KEYWORD
        )
        # llm_fallback 旧字段保持，向后兼容
        assert result["reg_a"].llm_response.get("llm_fallback") is True

    def test_score_method_keyword_neutral_for_neutral_events(
        self, fake_scorer: _FakeLLMScorer
    ) -> None:
        events = [_mk_event("neu_a", "neutral")]
        result = _run_score_events(
            events=events, llm_enabled=True, budget=200, scorer=fake_scorer
        )
        # neutral 不进入 LLM → keyword_neutral
        assert (
            result["neu_a"].llm_response["score_method"]
            == SCORE_METHOD_KEYWORD_NEUTRAL
        )
        assert fake_scorer.calls == []


class TestScoreMethodDownstreamTransmission:
    """策略层从 ctx.event_scores 透传 score_method 到 StrategyResult.detail。"""

    def _build_ctx_with_scores(
        self,
        symbol: str,
        score_method: str,
        *,
        risk_flag: bool = False,
        score: float = 0.75,
    ):
        from app.domain.factors.base import (
            FactorCache,
            FactorContext,
            FactorResult,
            FactorStatus,
        )
        from app.domain.strategies.base import StrategyContext
        from app.services.data.event_provider import EventScoreResult

        cache = FactorCache()
        for name, value in (
            ("event_score", score),
            ("risk_flag", risk_flag),
            ("gap", 0.0),
        ):
            cache.set(
                FactorResult(
                    name=name,
                    status=FactorStatus.OK,
                    value=value,
                    meta={"symbol": symbol, "trade_date": "2026-05-08"},
                )
            )

        fctx = FactorContext(symbol=symbol, trade_date="2026-05-08")
        fctx.event_scores = {
            "fp1": EventScoreResult(
                event_fingerprint="fp1",
                symbol=symbol,
                event_type="regulatory" if risk_flag else "announcement_positive",
                score=score,
                risk_flag=risk_flag,
                llm_model="fake",
                llm_response={"method": "keyword_classification", "score_method": score_method},
            )
        }
        return StrategyContext(factor_ctx=fctx, factor_cache=cache, params={})

    def test_announcement_event_triggered_passthrough(self) -> None:
        from app.domain.strategies.registry import get_registry

        ctx = self._build_ctx_with_scores("600000", SCORE_METHOD_LLM, score=0.8)
        result = get_registry().get_instance("announcement_event").evaluate(ctx, "600000")
        assert result.detail["score_method"] == SCORE_METHOD_LLM

    def test_announcement_event_not_triggered_passthrough(self) -> None:
        from app.domain.strategies.registry import get_registry

        # event_score 低于 0.6 阈值 → NOT_TRIGGERED，仍然需要透传 score_method
        ctx = self._build_ctx_with_scores(
            "600000", SCORE_METHOD_LLM_DISABLED_KEYWORD, score=0.3
        )
        result = get_registry().get_instance("announcement_event").evaluate(ctx, "600000")
        assert result.detail["score_method"] == SCORE_METHOD_LLM_DISABLED_KEYWORD

    def test_announcement_event_risk_block_passthrough(self) -> None:
        from app.domain.strategies.registry import get_registry

        ctx = self._build_ctx_with_scores(
            "600000", SCORE_METHOD_LLM, risk_flag=True, score=0.9
        )
        result = get_registry().get_instance("announcement_event").evaluate(ctx, "600000")
        assert result.detail["score_method"] == SCORE_METHOD_LLM

    def test_regulatory_risk_triggered_passthrough(self) -> None:
        from app.domain.strategies.registry import get_registry

        ctx = self._build_ctx_with_scores(
            "600000", SCORE_METHOD_LLM, risk_flag=True, score=-0.9
        )
        result = get_registry().get_instance("regulatory_risk_suppression").evaluate(ctx, "600000")
        assert result.detail["score_method"] == SCORE_METHOD_LLM

    def test_regulatory_risk_not_triggered_passthrough(self) -> None:
        from app.domain.strategies.registry import get_registry

        # risk_flag=False + event_score > max → NOT_TRIGGERED，透传 score_method
        ctx = self._build_ctx_with_scores(
            "600000", SCORE_METHOD_LLM_BUDGET_EXCEEDED_KEYWORD, risk_flag=False, score=0.1
        )
        result = get_registry().get_instance("regulatory_risk_suppression").evaluate(ctx, "600000")
        assert result.detail["score_method"] == SCORE_METHOD_LLM_BUDGET_EXCEEDED_KEYWORD

    def test_fallback_to_legacy_value_when_scores_empty(self) -> None:
        """无 event_scores 条目时，保留原写死的 fallback 值，维持向后兼容。"""
        from app.domain.factors.base import (
            FactorCache,
            FactorContext,
            FactorResult,
            FactorStatus,
        )
        from app.domain.strategies.base import StrategyContext
        from app.domain.strategies.registry import get_registry

        cache = FactorCache()
        for name, value in (("event_score", 0.8), ("risk_flag", False), ("gap", 0.0)):
            cache.set(
                FactorResult(
                    name=name,
                    status=FactorStatus.OK,
                    value=value,
                    meta={"symbol": "600000", "trade_date": "2026-05-08"},
                )
            )
        fctx = FactorContext(symbol="600000", trade_date="2026-05-08")
        # 不设置 event_scores
        ctx = StrategyContext(factor_ctx=fctx, factor_cache=cache, params={})

        result = get_registry().get_instance("announcement_event").evaluate(ctx, "600000")
        assert result.detail["score_method"] == "event_score_0_1"


def test_http_401_stops_only_this_batch_and_keeps_fallback_auditable(
    provider, monkeypatch, caplog
):
    import httpx
    from openai import OpenAI

    from app.core.config import settings
    from app.services.data.llm_scorer import LLMEventScorer

    monkeypatch.setattr(settings, "llm_batch_size", 1)
    monkeypatch.setattr(settings, "llm_max_tokens", 512, raising=False)
    monkeypatch.setattr(settings, "llm_temperature", 1, raising=False)
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if len(calls) == 2:
            return httpx.Response(401, json={"error": {"message": "must-not-surface"}})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": '[{"index":0,"score":0.3}]',
                        }
                    }
                ]
            },
        )

    scorer = LLMEventScorer()
    provider._llm_scorer = scorer
    with OpenAI(
        api_key="test-only",
        base_url="http://localhost/v1",
        http_client=httpx.Client(transport=httpx.MockTransport(respond)),
    ) as client:
        scorer._client = client
        events = [_mk_event(str(i), "regulatory") for i in range(4)]
        events.append(_mk_event("other", "neutral"))
        results = provider.score_events(events, llm_call_budget=3)
        assert len(calls) == 2
        audit = {k: v.llm_response for k, v in results.items()}
        assert audit["0"]["score_method"] == SCORE_METHOD_LLM
        assert audit["1"]["llm_failure_reason"] == "http_401"
        assert audit["2"]["llm_failure_reason"] == "skipped_after_401"
        assert all(
            audit[k]["score_method"] == SCORE_METHOD_LLM_CALL_FAILED_KEYWORD
            for k in ("1", "2")
        )
        assert audit["3"]["score_method"] == SCORE_METHOD_LLM_BUDGET_EXCEEDED_KEYWORD
        assert audit["other"]["score_method"] == SCORE_METHOD_KEYWORD_NEUTRAL
        assert "must-not-surface" not in str(audit) + caplog.text
        assert (
            provider.score_events([_mk_event("new", "regulatory")])["new"].llm_model
            == "fake-llm"
        )
        assert len(calls) == 3
