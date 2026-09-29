"""单元测试：Phase c（差距报告 §2.1 c）关键词字典 v2。

覆盖：
1. JSON 文件默认存在且结构合法。
2. regulatory 分级：立案 / 处罚 / 警示 / 问询 4 档分值不同且递减。
3. announcement_positive/negative 多档分级（拟收购 vs 终止收购）。
4. JSON 缺失 / 格式损坏 → 降级到 v1 不抛异常。
5. _classify_event 主入口走 v2 优先。
6. 词量覆盖：regulatory 40+ / positive 30+ / negative 30+ / index_rebalance 10+。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.data.event_provider import (
    _EVENT_KEYWORDS_JSON_PATH,
    _KEYWORDS_V2,
    _classify_event,
    _classify_event_v2,
    _load_keywords_v2,
)


class TestKeywordsV2Load:
    def test_default_json_loaded_at_module_import(self) -> None:
        """模块 import 时 _KEYWORDS_V2 已就位（JSON 真实文件存在）。"""
        assert _KEYWORDS_V2 is not None
        # 4 大类齐全
        for cat in (
            "regulatory",
            "announcement_positive",
            "announcement_negative",
            "index_rebalance",
        ):
            assert cat in _KEYWORDS_V2

    def test_minimum_keyword_coverage(self) -> None:
        """分级字典需达到最小词量阈值（验收标准）。"""
        assert _KEYWORDS_V2 is not None
        assert len(_KEYWORDS_V2["regulatory"]) >= 40
        assert len(_KEYWORDS_V2["announcement_positive"]) >= 30
        assert len(_KEYWORDS_V2["announcement_negative"]) >= 30
        assert len(_KEYWORDS_V2["index_rebalance"]) >= 10

    def test_load_returns_none_when_file_missing(self, tmp_path: Path) -> None:
        fake_path = tmp_path / "does_not_exist.json"
        result = _load_keywords_v2(fake_path)
        assert result is None

    def test_load_returns_none_when_json_corrupted(self, tmp_path: Path) -> None:
        bad = tmp_path / "broken.json"
        bad.write_text("{not valid json", encoding="utf-8")
        result = _load_keywords_v2(bad)
        assert result is None

    def test_load_returns_none_when_root_not_dict(self, tmp_path: Path) -> None:
        bad = tmp_path / "list_root.json"
        bad.write_text("[1, 2, 3]", encoding="utf-8")
        result = _load_keywords_v2(bad)
        assert result is None

    def test_load_filters_invalid_entries(self, tmp_path: Path) -> None:
        """字典内非法 entry（缺 score / 非 dict）被跳过，不抛异常。"""
        p = tmp_path / "mixed.json"
        p.write_text(
            json.dumps(
                {
                    "regulatory": {
                        "立案": {"score": -0.9, "risk_flag": True},
                        "garbage": "not a dict",
                        "no_score": {"risk_flag": True},
                    },
                    "unknown_category": {"foo": {"score": 0.1}},
                }
            ),
            encoding="utf-8",
        )
        result = _load_keywords_v2(p)
        assert result is not None
        assert "立案" in result["regulatory"]
        assert "garbage" not in result["regulatory"]
        assert "no_score" not in result["regulatory"]
        # 未知大类被忽略
        assert "unknown_category" not in result


class TestRegulatorySubCategoryGrading:
    """regulatory 内 4+ 档分级必须有区分度，不能全部 -0.7 同分。"""

    @pytest.fixture(autouse=True)
    def _ensure_loaded(self) -> None:
        assert _KEYWORDS_V2 is not None

    def test_立案_highest_severity(self) -> None:
        assert _KEYWORDS_V2 is not None
        reg = _KEYWORDS_V2["regulatory"]
        assert "立案" in reg
        assert reg["立案"]["score"] <= -0.85
        assert reg["立案"]["risk_flag"] is True

    def test_处罚_high_severity(self) -> None:
        assert _KEYWORDS_V2 is not None
        reg = _KEYWORDS_V2["regulatory"]
        assert "处罚" in reg
        assert reg["处罚"]["score"] <= -0.75

    def test_警示_medium_severity(self) -> None:
        assert _KEYWORDS_V2 is not None
        reg = _KEYWORDS_V2["regulatory"]
        assert "警示函" in reg
        assert -0.7 <= reg["警示函"]["score"] <= -0.4

    def test_问询_low_severity(self) -> None:
        assert _KEYWORDS_V2 is not None
        reg = _KEYWORDS_V2["regulatory"]
        assert "问询函" in reg
        assert reg["问询函"]["score"] > -0.5
        # 问询函 未必触发 risk_flag（比立案/处罚轻）
        assert reg["问询函"]["risk_flag"] is False

    def test_4_levels_have_distinct_scores(self) -> None:
        """4 档分级 score 严格递增（分差足够区分）。"""
        assert _KEYWORDS_V2 is not None
        reg = _KEYWORDS_V2["regulatory"]
        s_立案 = reg["立案"]["score"]
        s_处罚 = reg["处罚"]["score"]
        s_警示 = reg["警示函"]["score"]
        s_问询 = reg["问询函"]["score"]
        assert s_立案 < s_处罚 < s_警示 < s_问询, (
            f"档次必须严格递减： 立案={s_立案} 处罚={s_处罚} 警示={s_警示} 问询={s_问询}"
        )


class TestPositiveNegativeGrading:
    """positive/negative 多档分级：并购类不能粗分到同一档。"""

    def test_拟收购_vs_终止收购_not_same_score(self) -> None:
        """v2 要让"拟收购"与"终止收购"区分；v1 会都命中"收购"。"""
        v2_buy = _classify_event_v2("公司拟收购XX科技100%股权")
        v2_terminate = _classify_event_v2("公司终止收购XX科技股权")

        assert v2_buy is not None
        assert v2_terminate is not None

        event_type_buy, score_buy, _, _ = v2_buy
        event_type_terminate, score_terminate, _, _ = v2_terminate

        assert event_type_buy == "announcement_positive"
        assert event_type_terminate == "announcement_negative"
        assert score_buy > 0
        assert score_terminate < 0

    def test_业绩预增_higher_than_合同(self) -> None:
        """业绩预增应比普通合同得分更高（分级）。"""
        pred_inc = _classify_event_v2("公司发布业绩预增公告")
        contract = _classify_event_v2("公司签署合同")
        assert pred_inc is not None and contract is not None
        assert pred_inc[1] > contract[1]

    def test_清仓式减持_harshest_negative(self) -> None:
        """清仓式减持应比普通减持得分更低。"""
        clean = _classify_event_v2("股东清仓式减持 3% 股份")
        regular = _classify_event_v2("股东计划减持不超过 1%")
        assert clean is not None and regular is not None
        assert clean[1] < regular[1]


class TestFallbackToV1WhenV2Unloaded:
    """JSON 损坏 / 缺失时 _classify_event 回落到 v1 硬编码，不抛异常。"""

    def test_classify_event_falls_back_to_v1_when_v2_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 临时把模块级 _KEYWORDS_V2 设为 None → _classify_event_v2 返回 None → 走 v1
        monkeypatch.setattr("app.services.data.event_provider._KEYWORDS_V2", None)
        event_type, score, risk_flag = _classify_event("立案调查")
        # v1 硬编码能命中"立案"
        assert event_type == "regulatory"
        assert risk_flag is True
        # v1 对所有 regulatory 都返回 -0.7（这正是 v2 要改进的粗分）
        assert score == pytest.approx(-0.7)

    def test_classify_event_empty_title_returns_neutral(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 空 title 即使 v2 就绪也回 neutral
        event_type, score, risk_flag = _classify_event("")
        assert event_type == "neutral"
        assert score == 0.0
        assert risk_flag is False


class TestV2PrimaryPath:
    """_classify_event 优先走 v2，只有 v2 miss 才 fallback。"""

    def test_立案调查_uses_v2_fine_grained_score(self) -> None:
        # v2 下"立案调查" score < -0.9，明显严于 v1 的固定 -0.7
        event_type, score, _ = _classify_event("立案调查")
        assert event_type == "regulatory"
        assert score < -0.85

    def test_问询函_uses_v2_milder_score(self) -> None:
        # v2 下"问询函" score > -0.5，v1 会给 -0.7
        event_type, score, risk_flag = _classify_event("收到问询函")
        assert event_type == "regulatory"
        assert score > -0.5
        assert risk_flag is False


class TestKnownNeutralHoles:
    """2026-09-28 现网中性漏判：硬事件进监管闸，轻披露只送精判。"""

    def test_hard_risk_titles_are_regulatory(self) -> None:
        cases = (
            "关于实际控制人被司法拍卖的股份完成过户暨股东权益变动的提示性公告",
            "关于参股公司被法院受理破产清算申请的公告",
            "关于与产业投资人解除重整投资协议暨预重整进展的公告",
            "关于控股股东部分股份司法拍卖中止的进展公告",
        )
        for title in cases:
            event_type, score, risk_flag = _classify_event(title)
            assert event_type == "regulatory", title
            assert risk_flag is True, title
            assert score <= -0.7, title

    def test_departure_matches_resignation_band(self) -> None:
        event_type, score, risk_flag = _classify_event("关于公司高级管理人员离任的公告")
        assert event_type == "announcement_negative"
        assert risk_flag is False
        assert score == pytest.approx(-0.45)

    def test_ambiguous_disclosures_enter_review_without_hard_gate(self) -> None:
        cases = (
            "关于控股股东权益变动触及1%整数倍的公告",
            "关于控股子公司股权转让的公告",
            "关于公司股东股份协议转让的进展公告",
        )
        for title in cases:
            event_type, score, risk_flag = _classify_event(title)
            assert event_type == "announcement_negative", title
            assert risk_flag is False, title
            assert -0.4 < score < 0, title
        terminate_type, terminate_score, terminate_risk = _classify_event(
            "关于终止本次交易相关主体买卖股票情况自查报告的公告"
        )
        assert terminate_type == "announcement_negative"
        assert terminate_risk is False
        assert terminate_score == pytest.approx(-0.5)

    def test_halt_and_risk_relief_are_positive_candidates(self) -> None:
        halt_type, halt_score, halt_risk = _classify_event(
            "关于筹划发行股份及支付现金方式购买资产并募集配套资金事项的停牌公告"
        )
        relief_type, relief_score, relief_risk = _classify_event(
            "关于收到吉林省药品监督管理局解除风险控制措施通知书的公告"
        )
        assert halt_type == "announcement_positive"
        assert halt_risk is False
        assert 0 < halt_score < 0.6
        assert relief_type == "announcement_positive"
        assert relief_risk is False
        assert 0 < relief_score < 0.6

    def test_acquisition_with_transfer_instrument_stays_positive(self) -> None:
        event_type, score, risk_flag = _classify_event(
            "关于筹划收购股权暨签署股权转让框架协议的公告"
        )
        assert event_type == "announcement_positive"
        assert score > 0
        assert risk_flag is False

    def test_routine_board_resolution_stays_neutral(self) -> None:
        event_type, score, risk_flag = _classify_event(
            "第七届董事会第三十四次会议决议公告"
        )
        assert event_type == "neutral"
        assert score == 0.0
        assert risk_flag is False


def test_event_keywords_json_is_at_expected_location() -> None:
    """确保 JSON 路径与代码期望一致，避免部署时遗漏。"""
    assert _EVENT_KEYWORDS_JSON_PATH.exists()
    assert _EVENT_KEYWORDS_JSON_PATH.name == "event_keywords.json"
