from __future__ import annotations

import pytest

from app.services.data.provider_base import ProviderStatus
from app.services.data.xueqiu_provider import XueqiuProvider


@pytest.mark.parametrize(
    ("input_symbol", "expected_symbol"),
    [
        ("000001", "SZ000001"),
        ("600519", "SH600519"),
    ],
)
def test_get_company_profile_uses_prefixed_symbol(
    monkeypatch, input_symbol, expected_symbol
):
    provider = XueqiuProvider()
    seen_params: dict[str, str] = {}

    def fake_get_json(url, *, params):
        seen_params.update(params)
        return {"data": {"company": {"listed_date": "2024-01-02"}}}

    monkeypatch.setattr(provider, "_get_json", fake_get_json)

    result = provider.get_company_profile(symbol=input_symbol)

    assert result.data["listed_date"] == "2024-01-02"
    assert seen_params["symbol"] == expected_symbol


def test_get_company_profile_does_not_prefix_bj_code(monkeypatch):
    provider = XueqiuProvider()
    seen_params: dict[str, str] = {}

    def fake_get_json(url, *, params):
        seen_params.update(params)
        return {"data": {"company": {"listed_date": "2024-01-02"}}}

    monkeypatch.setattr(provider, "_get_json", fake_get_json)

    result = provider.get_company_profile(symbol="830001")

    assert result.status == ProviderStatus.OK
    assert seen_params["symbol"] == "830001"


def test_get_company_profile_requires_listed_date(monkeypatch):
    provider = XueqiuProvider()

    def fake_get_json(url, *, params):
        return {"data": {"company": {"established_date": "2010-01-01"}}}

    monkeypatch.setattr(provider, "_get_json", fake_get_json)

    result = provider.get_company_profile(symbol="600519")

    assert result.status == ProviderStatus.MISSING_DATA
