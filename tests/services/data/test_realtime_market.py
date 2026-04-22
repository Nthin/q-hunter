from __future__ import annotations

from app.services.data.realtime_market import RealtimeMarketDataProvider


class _FakePytdx:
    def __init__(self, snapshot_cache: dict[str, dict[str, object]]):
        self._snapshot_cache = snapshot_cache
        self.batch_get_quote_snapshots_calls: list[list[str]] = []
        self.batch_prefetch_float_shares_calls: list[list[str]] = []

    def is_enabled(self) -> bool:
        return True

    def batch_get_quote_snapshots(
        self, codes: list[str]
    ) -> dict[str, dict[str, object]]:
        self.batch_get_quote_snapshots_calls.append(list(codes))
        return dict(self._snapshot_cache)

    def batch_prefetch_float_shares(self, symbols: list[str]) -> None:
        self.batch_prefetch_float_shares_calls.append(list(symbols))


class _FakeSina:
    def __init__(self):
        self.calls: list[list[str]] = []

    def batch_get_quote_snapshots(
        self, codes: list[str]
    ) -> dict[str, dict[str, object]]:
        self.calls.append(list(codes))
        return {}

    def clear_prefetch_cache(self) -> None:
        pass


def _make_provider(
    pytdx_cache: dict[str, dict[str, object]], sina: _FakeSina | None = None
):
    provider = RealtimeMarketDataProvider(
        bridge=object(),
        akshare_provider=object(),
        baostock_factory=lambda: object(),
        sina_provider=sina or _FakeSina(),
    )
    provider._pytdx = _FakePytdx(pytdx_cache)
    return provider


def test_prefetch_snapshots_only_prefetches_float_shares_for_successful_pytdx_codes():
    sina = _FakeSina()
    provider = _make_provider({"000001": {"last_price": 1.0}}, sina=sina)

    provider.prefetch_snapshots(["000001", "000002"])

    assert provider._pytdx.batch_get_quote_snapshots_calls == [["000001", "000002"]]
    assert provider._pytdx.batch_prefetch_float_shares_calls == [["000001"]]
    assert sina.calls == []


def test_prefetch_snapshots_skips_float_share_prefetch_when_pytdx_cache_is_empty():
    sina = _FakeSina()
    provider = _make_provider({}, sina=sina)

    provider.prefetch_snapshots(["000001", "000002"])

    assert provider._pytdx.batch_get_quote_snapshots_calls == [["000001", "000002"]]
    assert provider._pytdx.batch_prefetch_float_shares_calls == []
    assert sina.calls == [["000001", "000002"]]
