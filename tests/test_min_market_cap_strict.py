"""单元测试：Phase B-18 min_market_cap_hard_filter_strict 严格性开关
（差距报告 3.11 P2 止血）。

覆盖 4 个层面：
1. helper 层：``_extract_min_market_cap_strict_flag`` 解析矩阵（bool / int / 字符串 / 非法）。
2. filter 层：``filter_coarse_candidates`` 在 strict=True / False 两种模式下的剔除行为差异。
3. 契约 note 层：``resolve_selection_filters_with_contracts`` 在 ready 派生下 strict 与 best-effort
   分支的 runtime_note / 诊断 note 都能正确反映语义。
4. validator 层：``_validate_selection_filters`` 拒绝非 bool 类型。

核心语义：
- 派生链路整体 ready 但**单标的缺少 close/total_shares** 时：
  - strict=True  → 该标的被剔除（口径不会被动放宽）；
  - strict=False → 该标的跳过市值比较（历史 best-effort 行为）。
- 当 threshold=0 或 derived_map 空（链路整体 degraded）时，strict 标志不生效。
"""

from __future__ import annotations

import pandas as pd
import pytest

from app.services.strategy_group_service import _validate_selection_filters
from app.services.strategy_runtime import (
    MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY,
    SELECTION_FILTERS_READY_STATUS,
    _extract_min_market_cap_strict_flag,
    _MARKET_CAP_BY_SYMBOL_FILTER_KEY,
    filter_coarse_candidates,
    resolve_selection_filters_with_contracts,
)


# ---------------------------------------------------------------------------
# 测试 DataFrame fixture —— 覆盖沪深主板 + ST + 不同市值样本
# ---------------------------------------------------------------------------


def _stock_df() -> pd.DataFrame:
    """3 只沪深主板标的：
    - 600000 浦发：已派生 market_cap=50
    - 600001 普通：未派生（模拟 close/股本缺失）
    - 000001 平安：已派生 market_cap=200
    """
    return pd.DataFrame(
        [
            {"code": "600000", "name": "浦发", "board": "sh_main"},
            {"code": "600001", "name": "普通", "board": "sh_main"},
            {"code": "000001", "name": "平安", "board": "sz_main"},
        ]
    )


# ---------------------------------------------------------------------------
# 1. _extract_min_market_cap_strict_flag —— 解析矩阵
# ---------------------------------------------------------------------------


class TestExtractStrictFlag:
    def test_missing_key_defaults_to_false(self):
        assert _extract_min_market_cap_strict_flag({}) is False

    def test_explicit_none_defaults_to_false(self):
        assert (
            _extract_min_market_cap_strict_flag(
                {MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: None}
            )
            is False
        )

    def test_bool_true(self):
        assert (
            _extract_min_market_cap_strict_flag(
                {MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: True}
            )
            is True
        )

    def test_bool_false(self):
        assert (
            _extract_min_market_cap_strict_flag(
                {MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: False}
            )
            is False
        )

    @pytest.mark.parametrize("value", ["true", "True", "TRUE", "1", "yes", "on"])
    def test_string_truthy(self, value: str):
        assert (
            _extract_min_market_cap_strict_flag(
                {MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: value}
            )
            is True
        )

    @pytest.mark.parametrize("value", ["false", "False", "0", "no", "off", ""])
    def test_string_falsy(self, value: str):
        assert (
            _extract_min_market_cap_strict_flag(
                {MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: value}
            )
            is False
        )

    def test_int_truthy(self):
        assert (
            _extract_min_market_cap_strict_flag(
                {MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: 1}
            )
            is True
        )

    def test_int_zero_falsy(self):
        assert (
            _extract_min_market_cap_strict_flag(
                {MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: 0}
            )
            is False
        )

    def test_unknown_string_falls_back_to_false(self):
        assert (
            _extract_min_market_cap_strict_flag(
                {MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: "maybe"}
            )
            is False
        )

    def test_garbage_value_falls_back_to_false(self):
        assert (
            _extract_min_market_cap_strict_flag(
                {MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: object()}
            )
            is False
        )


# ---------------------------------------------------------------------------
# 2. filter_coarse_candidates —— strict vs best-effort
# ---------------------------------------------------------------------------


class TestFilterCoarseCandidatesStrictMode:
    def test_threshold_zero_strict_flag_not_applied(self):
        """threshold=0 → strict 标志完全不生效，所有主板标的都保留。"""
        df = _stock_df()
        selection_filters = {
            "boards": ["sh_main", "sz_main"],
            "exclude_st": True,
            "min_market_cap": 0,
            MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: True,
            _MARKET_CAP_BY_SYMBOL_FILTER_KEY: {"600000": 50.0, "000001": 200.0},
        }
        result = filter_coarse_candidates(df, selection_filters=selection_filters)
        assert set(result) == {"600000", "600001", "000001"}

    def test_strict_false_keeps_uncovered_symbols(self):
        """threshold=40 + strict=False + 派生 map 含 600000/000001：
        - 600000(50) 通过阈值；
        - 000001(200) 通过阈值；
        - 600001 未派生 → best-effort 保留。
        """
        df = _stock_df()
        selection_filters = {
            "boards": ["sh_main", "sz_main"],
            "exclude_st": True,
            "min_market_cap": 40,
            MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: False,
            _MARKET_CAP_BY_SYMBOL_FILTER_KEY: {"600000": 50.0, "000001": 200.0},
        }
        result = filter_coarse_candidates(df, selection_filters=selection_filters)
        assert set(result) == {"600000", "600001", "000001"}

    def test_strict_true_drops_uncovered_symbols(self):
        """threshold=40 + strict=True + 派生 map 不含 600001 → 直接剔除 600001。"""
        df = _stock_df()
        selection_filters = {
            "boards": ["sh_main", "sz_main"],
            "exclude_st": True,
            "min_market_cap": 40,
            MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: True,
            _MARKET_CAP_BY_SYMBOL_FILTER_KEY: {"600000": 50.0, "000001": 200.0},
        }
        result = filter_coarse_candidates(df, selection_filters=selection_filters)
        assert set(result) == {"600000", "000001"}

    def test_strict_true_also_filters_below_threshold(self):
        """strict 模式下，已派生但低于阈值的标的也会被剔除（与 best-effort 一致行为）。"""
        df = _stock_df()
        selection_filters = {
            "boards": ["sh_main", "sz_main"],
            "exclude_st": True,
            "min_market_cap": 100,
            MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: True,
            _MARKET_CAP_BY_SYMBOL_FILTER_KEY: {"600000": 50.0, "000001": 200.0},
        }
        result = filter_coarse_candidates(df, selection_filters=selection_filters)
        # 600000(50<100) 剔除 / 600001 未派生 strict 剔除 / 000001(200>=100) 保留
        assert set(result) == {"000001"}

    def test_strict_true_keeps_symbols_above_threshold(self):
        df = _stock_df()
        selection_filters = {
            "boards": ["sh_main", "sz_main"],
            "exclude_st": True,
            "min_market_cap": 40,
            MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: True,
            _MARKET_CAP_BY_SYMBOL_FILTER_KEY: {"600000": 50.0, "000001": 200.0},
        }
        result = filter_coarse_candidates(df, selection_filters=selection_filters)
        assert "600000" in result
        assert "000001" in result

    def test_strict_flag_without_derived_map_no_effect(self):
        """derived_map 空 → strict 标志不生效（与 threshold=0 同等语义）。"""
        df = _stock_df()
        selection_filters = {
            "boards": ["sh_main", "sz_main"],
            "exclude_st": True,
            "min_market_cap": 40,
            MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: True,
            # 未注入 _MARKET_CAP_BY_SYMBOL_FILTER_KEY
        }
        result = filter_coarse_candidates(df, selection_filters=selection_filters)
        # 派生链路 degraded / map 为空 → 降级跳过市值过滤
        assert set(result) == {"600000", "600001", "000001"}

    def test_strict_false_and_below_threshold_still_excluded(self):
        """best-effort 模式下，已派生但低于阈值的标的仍会被剔除。"""
        df = _stock_df()
        selection_filters = {
            "boards": ["sh_main", "sz_main"],
            "exclude_st": True,
            "min_market_cap": 100,
            MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: False,
            _MARKET_CAP_BY_SYMBOL_FILTER_KEY: {"600000": 50.0, "000001": 200.0},
        }
        result = filter_coarse_candidates(df, selection_filters=selection_filters)
        # 600000(50<100) 剔除 / 600001 未派生 best-effort 保留 / 000001 保留
        assert set(result) == {"600001", "000001"}


# ---------------------------------------------------------------------------
# 3. resolve_selection_filters_with_contracts —— notes / contract 透出
# ---------------------------------------------------------------------------


class _RecordingDb:
    """最小化 Session mock：模拟 daily_bars + security_instruments 查询返回派生数据。

    注意：``_derive_market_caps_by_symbol`` 使用 ``db.execute(stmt, params).mappings()``；
    本 mock 返回一个 list，list 内每项是 dict（mappings 遍历兼容 dict-like）。
    """

    def __init__(self, derived: dict[str, tuple[float, float]]):
        """derived: symbol -> (total_shares_cap_in_yi, float_shares_cap_in_yi)
        为便于测试直接构造最终派生值，这里注入 ``close * total_shares / 1e8``
        所需的最小行（close=1 + total_shares = cap_in_yi * 1e8）。
        """
        self._derived = derived

    def execute(self, _stmt, _params):
        rows = []
        symbols = _params.get("symbols") or []
        for symbol in symbols:
            entry = self._derived.get(symbol)
            if entry is None:
                # 模拟 close/股本缺失 → 跳过，不进入 derived_map
                rows.append(
                    {
                        "symbol": symbol,
                        "total_shares": None,
                        "float_shares": None,
                        "close": None,
                    }
                )
                continue
            total_cap, float_cap = entry
            rows.append(
                {
                    "symbol": symbol,
                    "total_shares": total_cap * 1e8,
                    "float_shares": float_cap * 1e8,
                    "close": 1.0,
                }
            )

        class _Result:
            def __init__(self, data):
                self._data = data

            def mappings(self):
                return self._data

        return _Result(rows)

    def rollback(self):  # pragma: no cover - not used in success path
        pass


class TestResolveSelectionFiltersStrict:
    def test_ready_path_strict_note_mentions_strict_mode(self):
        """ready + strict=True → notes 里至少包含"严格模式"措辞。"""
        df = _stock_df()
        db = _RecordingDb(
            derived={
                "600000": (50.0, 40.0),
                "000001": (200.0, 180.0),
                # 600001 不注入 → 模拟缺失
            }
        )
        resolution = resolve_selection_filters_with_contracts(
            df,
            {
                "boards": ["sh_main", "sz_main"],
                "exclude_st": True,
                "min_market_cap": 40,
                MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: True,
            },
            db=db,
            trade_date="2026-05-08",
        )
        assert resolution.status == SELECTION_FILTERS_READY_STATUS
        combined = "\n".join(resolution.notes)
        assert "严格模式" in combined
        assert "硬过滤" in combined

    def test_ready_path_best_effort_note_mentions_放宽(self):
        """ready + strict=False（default） → notes 仍透出"best-effort 可能放宽"措辞。"""
        df = _stock_df()
        db = _RecordingDb(
            derived={
                "600000": (50.0, 40.0),
                "000001": (200.0, 180.0),
            }
        )
        resolution = resolve_selection_filters_with_contracts(
            df,
            {
                "boards": ["sh_main", "sz_main"],
                "exclude_st": True,
                "min_market_cap": 40,
                # strict 未配置 → 默认 best-effort
            },
            db=db,
            trade_date="2026-05-08",
        )
        assert resolution.status == SELECTION_FILTERS_READY_STATUS
        combined = "\n".join(resolution.notes)
        assert "放宽" in combined or "best-effort" in combined.lower()

    def test_ready_path_strict_runtime_note_in_field_contract(self):
        """ready + strict=True → market_cap field_contract.runtime_note 包含"严格模式"。"""
        df = _stock_df()
        db = _RecordingDb(
            derived={
                "600000": (50.0, 40.0),
                "000001": (200.0, 180.0),
            }
        )
        resolution = resolve_selection_filters_with_contracts(
            df,
            {
                "boards": ["sh_main", "sz_main"],
                "exclude_st": True,
                "min_market_cap": 40,
                MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: True,
            },
            db=db,
            trade_date="2026-05-08",
        )
        market_cap_contract = next(
            c
            for c in resolution.field_contracts
            if c.get("field_key") == "security_instruments.market_cap"
        )
        assert "严格模式" in market_cap_contract.get("runtime_note", "")

    def test_coverage_summary_counts_reflect_derived_map(self):
        """scope=3 只主板，派生仅 2 只 → coverage_ratio ≈ 0.6667。"""
        df = _stock_df()
        db = _RecordingDb(
            derived={
                "600000": (50.0, 40.0),
                "000001": (200.0, 180.0),
            }
        )
        resolution = resolve_selection_filters_with_contracts(
            df,
            {
                "boards": ["sh_main", "sz_main"],
                "exclude_st": True,
                "min_market_cap": 40,
                MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: True,
            },
            db=db,
            trade_date="2026-05-08",
        )
        summary = resolution.market_cap_coverage_summary
        assert summary["candidate_total"] == 3
        assert summary["derived_count"] == 2
        assert summary["missing_count"] == 1
        assert summary["coverage_ratio"] == pytest.approx(2 / 3, rel=1e-4)
        assert summary["status"] == "ready"


# ---------------------------------------------------------------------------
# 4. _validate_selection_filters —— validator 边界
# ---------------------------------------------------------------------------


class TestValidateSelectionFilters:
    def test_none_passes(self):
        _validate_selection_filters(None)  # 不抛即可

    def test_missing_key_passes(self):
        _validate_selection_filters({"min_market_cap": 40})

    def test_explicit_none_passes(self):
        _validate_selection_filters({MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: None})

    def test_bool_true_passes(self):
        _validate_selection_filters({MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: True})

    def test_bool_false_passes(self):
        _validate_selection_filters({MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: False})

    def test_string_rejected(self):
        with pytest.raises(
            ValueError, match="min_market_cap_hard_filter_strict 必须为布尔值"
        ):
            _validate_selection_filters({MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: "true"})

    def test_int_rejected(self):
        with pytest.raises(
            ValueError, match="min_market_cap_hard_filter_strict 必须为布尔值"
        ):
            _validate_selection_filters({MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: 1})

    def test_dict_rejected(self):
        with pytest.raises(
            ValueError, match="min_market_cap_hard_filter_strict 必须为布尔值"
        ):
            _validate_selection_filters(
                {MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: {"nested": True}}
            )

    def test_pydantic_model_passes(self):
        """SelectionFilters(extra='allow') pydantic 模型走 BaseModel.model_dump 路径。"""
        from app.schemas.strategy import SelectionFilters

        sf = SelectionFilters.model_validate(
            {
                "boards": ["sh_main"],
                "exclude_st": True,
                MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: True,
            }
        )
        _validate_selection_filters(sf)  # 不抛

    def test_pydantic_model_invalid_type_rejected(self):
        from app.schemas.strategy import SelectionFilters

        sf = SelectionFilters.model_validate(
            {
                "boards": ["sh_main"],
                MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY: "yes",
            }
        )
        with pytest.raises(
            ValueError, match="min_market_cap_hard_filter_strict 必须为布尔值"
        ):
            _validate_selection_filters(sf)
