import pandas as pd
import pytest

from app.services.backtest_service import BacktestEngine
from app.services.data.provider_base import ProviderResult, ProviderStatus


class StubProvider:
    provider_name = "stub"

    def __init__(self, stock_df: pd.DataFrame, trade_days: list[str]) -> None:
        self._stock_df = stock_df
        self._trade_days = trade_days

    def get_stock_list(self) -> ProviderResult:
        return ProviderResult(status=ProviderStatus.OK, data=self._stock_df)

    def get_trade_calendar(
        self,
        start_date: str,
        end_date: str,
        exchange: str = "SSE",
    ) -> ProviderResult:
        return ProviderResult(status=ProviderStatus.OK, data=self._trade_days)


def _build_stock_df() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"code": "600000", "name": "浦发银行"},
            {"code": "600001", "name": "邯郸钢铁"},
            {"code": "600002", "name": "齐鲁石化"},
            {"code": "600003", "name": "ST 东北高"},
            {"code": "000001", "name": "平安银行"},
            {"code": "002001", "name": "新和成"},
            {"code": "300001", "name": "创业板样本"},
        ]
    )


def test_validate_backtest_request_should_reject_more_than_five_stocks() -> None:
    engine = BacktestEngine(
        db=None, provider=StubProvider(_build_stock_df(), ["2026-04-01"])
    )

    with pytest.raises(ValueError, match="回测最多只能选择 5 只股票"):
        engine._validate_backtest_request_constraints(
            start_date="2026-04-01",
            end_date="2026-04-01",
            universe={
                "scope": "custom",
                "boards": [],
                "stocks": ["600000", "600001", "600002", "600003", "000001", "002001"],
            },
            stock_df=_build_stock_df(),
        )


def test_validate_backtest_request_should_reject_non_main_board_stock() -> None:
    engine = BacktestEngine(
        db=None, provider=StubProvider(_build_stock_df(), ["2026-04-01"])
    )

    with pytest.raises(ValueError, match="回测仅支持沪深主板股票"):
        engine._validate_backtest_request_constraints(
            start_date="2026-04-01",
            end_date="2026-04-01",
            universe={"scope": "custom", "boards": [], "stocks": ["300001"]},
            stock_df=_build_stock_df(),
        )


def test_validate_backtest_request_should_reject_more_than_fifteen_trade_days() -> None:
    trade_days = [f"2026-03-{day:02d}" for day in range(1, 17)]
    engine = BacktestEngine(
        db=None, provider=StubProvider(_build_stock_df(), trade_days)
    )

    with pytest.raises(ValueError, match="回测区间最多允许 15 个交易日"):
        engine._validate_backtest_request_constraints(
            start_date="2026-03-01",
            end_date="2026-03-31",
            universe={"scope": "custom", "boards": [], "stocks": ["600000"]},
            stock_df=_build_stock_df(),
        )
