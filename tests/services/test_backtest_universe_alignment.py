import pandas as pd

from app.services.backtest_service import BacktestEngine
from app.services.data.provider_base import ProviderResult, ProviderStatus


class StubProvider:
    provider_name = "stub"

    def __init__(self, stock_df: pd.DataFrame) -> None:
        self._stock_df = stock_df

    def get_stock_list(self) -> ProviderResult:
        return ProviderResult(status=ProviderStatus.OK, data=self._stock_df)


def _build_stock_df() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"code": "000001", "name": "平安银行"},
            {"code": "600000", "name": "浦发银行"},
            {"code": "300001", "name": "创业板样本"},
            {"code": "688001", "name": "科创板样本"},
            {"code": "430001", "name": "北交所样本"},
        ]
    )


def test_get_universe_catalog_should_keep_only_main_board() -> None:
    engine = BacktestEngine(db=None, provider=StubProvider(_build_stock_df()))

    catalog = engine.get_universe_catalog()

    assert [item["code"] for item in catalog] == ["000001", "600000"]


def test_resolve_universe_symbols_scope_all_should_keep_only_main_board() -> None:
    stock_df = _build_stock_df()
    engine = BacktestEngine(db=None, provider=StubProvider(stock_df))

    symbols = engine._resolve_universe_symbols({"scope": "all"}, stock_df)

    assert symbols == ["000001", "600000"]


def test_resolve_universe_symbols_custom_should_prioritize_main_board_filter() -> None:
    stock_df = _build_stock_df()
    engine = BacktestEngine(db=None, provider=StubProvider(stock_df))

    symbols = engine._resolve_universe_symbols(
        {
            "scope": "custom",
            "boards": ["chinext", "star", "bse"],
            "stocks": ["300001", "688001", "430001", "600000"],
        },
        stock_df,
    )

    assert symbols == ["600000"]
