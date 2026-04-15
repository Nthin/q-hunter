import pandas as pd
from types import SimpleNamespace

from app.services.strategy_group_service import (
    StrategyGroupService,
    _PHASE_A_RUNTIME_CACHE,
    _build_group_candidate_snapshot,
    _build_market_universe_base_snapshot,
)


def _build_stock_df() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"code": "600000", "name": "浦发银行"},
            {"code": "600001", "name": "ST 样本"},
            {"code": "000001", "name": "平安银行"},
            {"code": "002001", "name": "中小板样本"},
            {"code": "300001", "name": "创业板样本"},
            {"code": "688001", "name": "科创板样本"},
            {"code": "830001", "name": "北交所样本"},
        ]
    )


def test_build_market_universe_base_snapshot_should_count_main_board_and_non_st() -> (
    None
):
    snapshot = _build_market_universe_base_snapshot(
        _build_stock_df(), trade_date="2026-04-16"
    )

    assert snapshot["trade_date"] == "2026-04-16"
    assert snapshot["main_board_total"] == 4
    assert snapshot["non_st_total"] == 3
    assert snapshot["execution_prefilter_status"] == "selection_filters_only"


def test_build_group_candidate_snapshot_should_merge_holdings_into_runtime_count() -> (
    None
):
    snapshot = _build_group_candidate_snapshot(
        _build_stock_df(),
        {"boards": ["sh_main", "sz_main"], "exclude_st": True, "candidate_limit": 2},
        held_symbols=["600000", "000002"],
        group_id=4,
        group_name="激进型主策略组",
        trade_date="2026-04-16",
        active_session_id=12,
    )

    assert snapshot["base_coarse_count"] == 2
    assert snapshot["execution_candidate_count"] == 2
    assert snapshot["runtime_candidate_count"] == 3
    assert snapshot["held_symbol_count"] == 2
    assert set(snapshot["candidate_symbols"]).issubset({"600000", "000001", "002001"})
    assert snapshot["held_symbols"] == ["000002", "600000"]


def test_load_stock_df_should_hit_runtime_cache_within_ttl() -> None:
    _PHASE_A_RUNTIME_CACHE.clear()
    calls = {"count": 0}

    class StubProvider:
        def get_stock_list(self):
            calls["count"] += 1
            return SimpleNamespace(available=True, data=_build_stock_df())

    svc = StrategyGroupService(db=None)
    svc.provider = StubProvider()

    first = svc._load_stock_df()
    second = svc._load_stock_df()

    assert calls["count"] == 1
    assert first is second
