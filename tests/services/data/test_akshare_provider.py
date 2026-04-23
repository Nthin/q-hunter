from __future__ import annotations

import sys
import types

import pandas as pd

fake_akshare = types.ModuleType("akshare")
fake_akshare.stock_individual_info_em = lambda *args, **kwargs: None
sys.modules.setdefault("akshare", fake_akshare)

fake_sqlalchemy = types.ModuleType("sqlalchemy")
fake_sqlalchemy.__path__ = []
fake_sqlalchemy.bindparam = lambda *args, **kwargs: None
fake_sqlalchemy.create_engine = lambda *args, **kwargs: object()
fake_sqlalchemy.text = lambda value: value
fake_orm = types.ModuleType("sqlalchemy.orm")


class _FakeSession:
    def close(self):
        pass


class _FakeDeclarativeBase:
    pass


fake_orm.DeclarativeBase = _FakeDeclarativeBase
fake_orm.Session = _FakeSession
fake_orm.sessionmaker = lambda *args, **kwargs: lambda: _FakeSession()
sys.modules.setdefault("sqlalchemy", fake_sqlalchemy)
sys.modules.setdefault("sqlalchemy.orm", fake_orm)

import app.services.data.akshare_provider as akshare_provider
from app.services.data.akshare_provider import AkshareProvider
from app.services.data.provider_base import ProviderResult, ProviderStatus


def _share_info_df(*, listed_date: str | None = None) -> pd.DataFrame:
    rows: list[dict[str, str]] = [
        {"item": "总股本", "value": "100"},
        {"item": "流通股", "value": "80"},
    ]
    if listed_date is not None:
        rows.append({"item": "上市日期", "value": listed_date})
    return pd.DataFrame(rows)


def test_get_individual_share_info_prefers_eastmoney_listed_date(monkeypatch):
    provider = AkshareProvider()
    calls: list[str] = []

    def fake_eastmoney(*args, **kwargs):
        calls.append("eastmoney")
        return ProviderResult(
            status=ProviderStatus.OK,
            data={"listed_date": "2024-01-02"},
            query_info={},
        )

    def fake_xueqiu(*args, **kwargs):
        calls.append("xueqiu")
        return ProviderResult(status=ProviderStatus.MISSING_DATA, query_info={})

    def fake_baostock(*args, **kwargs):
        calls.append("baostock")
        return ProviderResult(status=ProviderStatus.MISSING_DATA, query_info={})

    def fake_stock_individual_info_em(*args, **kwargs):
        calls.append("akshare")
        return _share_info_df(listed_date="2020-01-01")

    monkeypatch.setattr(
        provider,
        "_get_individual_share_info_eastmoney",
        fake_eastmoney,
        raising=False,
    )
    monkeypatch.setattr(
        provider,
        "_get_individual_share_info_xueqiu",
        fake_xueqiu,
        raising=False,
    )
    monkeypatch.setattr(provider, "_get_individual_share_info_baostock", fake_baostock)
    monkeypatch.setattr(
        akshare_provider.ak,
        "stock_individual_info_em",
        fake_stock_individual_info_em,
    )

    result = provider.get_individual_share_info("SH600000")

    assert result.status == ProviderStatus.OK
    assert result.data["listed_date"] == "2024-01-02"
    assert result.data["source"] == "eastmoney"
    assert result.data["total_shares"] == 100.0
    assert result.data["float_shares"] == 80.0
    assert calls == ["eastmoney", "akshare"]


def test_get_individual_share_info_falls_back_to_xueqiu_before_akshare(monkeypatch):
    provider = AkshareProvider()
    calls: list[str] = []

    def fake_eastmoney(*args, **kwargs):
        calls.append("eastmoney")
        return ProviderResult(status=ProviderStatus.MISSING_DATA, query_info={})

    def fake_xueqiu(*args, **kwargs):
        calls.append("xueqiu")
        return ProviderResult(
            status=ProviderStatus.OK, data={"listed_date": "2023-05-06"}, query_info={}
        )

    def fake_baostock(*args, **kwargs):
        calls.append("baostock")
        return ProviderResult(status=ProviderStatus.MISSING_DATA, query_info={})

    def fake_stock_individual_info_em(*args, **kwargs):
        calls.append("akshare")
        return _share_info_df()

    monkeypatch.setattr(
        provider,
        "_get_individual_share_info_eastmoney",
        fake_eastmoney,
        raising=False,
    )
    monkeypatch.setattr(
        provider,
        "_get_individual_share_info_xueqiu",
        fake_xueqiu,
        raising=False,
    )
    monkeypatch.setattr(provider, "_get_individual_share_info_baostock", fake_baostock)
    monkeypatch.setattr(
        akshare_provider.ak,
        "stock_individual_info_em",
        fake_stock_individual_info_em,
    )

    result = provider.get_individual_share_info("SH600000")

    assert result.status == ProviderStatus.OK
    assert result.data["listed_date"] == "2023-05-06"
    assert result.data["source"] == "xueqiu"
    assert result.data["total_shares"] == 100.0
    assert result.data["float_shares"] == 80.0
    assert calls == ["eastmoney", "xueqiu", "akshare"]


def test_get_individual_share_info_falls_back_to_baostock_last(monkeypatch):
    provider = AkshareProvider()
    calls: list[str] = []

    def fake_eastmoney(*args, **kwargs):
        calls.append("eastmoney")
        return ProviderResult(status=ProviderStatus.MISSING_DATA, query_info={})

    def fake_xueqiu(*args, **kwargs):
        calls.append("xueqiu")
        return ProviderResult(status=ProviderStatus.MISSING_DATA, query_info={})

    def fake_baostock(*args, **kwargs):
        calls.append("baostock")
        return ProviderResult(
            status=ProviderStatus.OK,
            data={"listed_date": "2019-09-10"},
            query_info={},
        )

    def fake_stock_individual_info_em(*args, **kwargs):
        calls.append("akshare")
        return _share_info_df()

    monkeypatch.setattr(
        provider,
        "_get_individual_share_info_eastmoney",
        fake_eastmoney,
        raising=False,
    )
    monkeypatch.setattr(
        provider,
        "_get_individual_share_info_xueqiu",
        fake_xueqiu,
        raising=False,
    )
    monkeypatch.setattr(provider, "_get_individual_share_info_baostock", fake_baostock)
    monkeypatch.setattr(
        akshare_provider.ak,
        "stock_individual_info_em",
        fake_stock_individual_info_em,
    )

    result = provider.get_individual_share_info("SH600000")

    assert result.status == ProviderStatus.OK
    assert result.data["listed_date"] == "2019-09-10"
    assert result.data["source"] == "baostock"
    assert result.data["total_shares"] == 100.0
    assert result.data["float_shares"] == 80.0
    assert calls == ["eastmoney", "xueqiu", "akshare", "baostock"]


def test_get_individual_share_info_reuses_xueqiu_provider_instance(monkeypatch):
    provider = AkshareProvider()
    init_calls: list[int] = []

    class FakeXueqiuProvider:
        def __init__(self):
            init_calls.append(1)

        def get_company_profile(self, *, symbol):
            return ProviderResult(
                status=ProviderStatus.OK,
                data={"listed_date": "2023-01-02"},
                query_info={"symbol": symbol},
            )

    monkeypatch.setattr(akshare_provider, "XueqiuProvider", FakeXueqiuProvider)

    first = provider._get_individual_share_info_xueqiu("600000")
    second = provider._get_individual_share_info_xueqiu("600001")

    assert first.status == ProviderStatus.OK
    assert second.status == ProviderStatus.OK
    assert init_calls == [1]


def test_get_individual_share_info_eastmoney_parses_listed_date_from_row(monkeypatch):
    provider = AkshareProvider()
    seen_params: dict[str, str] = {}

    def fake_eastmoney_get_json(*args, **kwargs):
        seen_params.update(kwargs["params"])
        return {
            "result": {
                "data": [
                    {
                        "SECUCODE": "000001.SZ",
                        "SECURITY_CODE": "000001",
                        "LISTING_DATE": "1991-04-03",
                    }
                ]
            }
        }

    monkeypatch.setattr(provider, "_eastmoney_get_json", fake_eastmoney_get_json)

    result = provider._get_individual_share_info_eastmoney("000001")

    assert result.status == ProviderStatus.OK
    assert result.data == {
        "code": "000001",
        "listed_date": "1991-04-03",
        "source": "eastmoney",
    }
    assert seen_params["filter"] == '(SECURITY_CODE="000001")'
