"""行业板块映射单元测试（StockDB 申万一级为唯一来源）。

覆盖 `MarketFlowProvider.get_industry_board_map()`：

1. StockDB 板块镜像（`type=sw_1`）构建 symbol→industry 映射；
2. 多归属标的按板块名排序取值，保证跨次构建可复现；
3. 磁盘键命中后不再回打上游；
4. StockDB 不可用 / 开关关闭时返回 MISSING_DATA，并短负缓存，避免盘中逐票重打 bridge；
5. BaoStock 行业兜底已移除（实测单次失败耗 131s），不得再被引回；
6. 真实来源标签透传到 `resolve_symbol_sector_data` 的 `symbol_sector_source`；
7. `ths_sector_purity` 仍然只认 THS 口径，不会把行业来源误当概念。

全程 stub StockDB provider 与磁盘缓存，不发起任何 HTTP。
"""

from __future__ import annotations

from typing import Any, ClassVar

import pytest

from app.services.data import akshare_market_flow_provider as flow_mod
from app.services.data.akshare_market_flow_provider import MarketFlowProvider
from app.services.data.akshare_provider_base import _ProviderCache
from app.services.data.provider_base import ProviderResult, ProviderStatus

SW_L1_BOARDS = ProviderResult(
    status=ProviderStatus.OK,
    data={
        "sector_to_symbols": {
            "传媒": ["600633", "000007"],
            "银行": ["000001"],
        },
        "symbol_to_sectors": {
            "600633": ["传媒"],
            "000007": ["传媒"],
            "000001": ["银行"],
        },
    },
    query_info={},
)


class _FakeStockDB:
    """记录 get_boards 调用参数的最小 stub。"""

    def __init__(self, result: ProviderResult) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    def get_boards(self, **kwargs: Any) -> ProviderResult:
        self.calls.append(kwargs)
        return self.result


class _FakeDiskCache:
    def __init__(self) -> None:
        self.store: dict[str, Any] = {}

    def get_static(self, key: str, ttl_seconds: int | None = None) -> Any:
        return self.store.get(key)

    def put_static(self, key: str, payload: Any) -> None:
        self.store[key] = payload


@pytest.fixture()
def disk_cache() -> _FakeDiskCache:
    return _FakeDiskCache()


@pytest.fixture()
def make_flow_provider(monkeypatch, disk_cache):
    def _make(stockdb_result: ProviderResult) -> tuple[MarketFlowProvider, _FakeStockDB]:
        fake = _FakeStockDB(stockdb_result)
        monkeypatch.setattr(flow_mod, "_stockdb_provider_instance", fake)
        provider = MarketFlowProvider(_ProviderCache())
        monkeypatch.setattr(provider, "_get_disk_cache", lambda: disk_cache)
        return provider, fake

    return _make


class TestIndustryBoardMapStockDB:
    def test_stockdb_sw_l1_is_primary(self, make_flow_provider, disk_cache):
        provider, fake = make_flow_provider(SW_L1_BOARDS)

        result = provider.get_industry_board_map()

        assert result.status is ProviderStatus.OK
        assert result.query_info["source"] == "stockdb_boards"
        assert result.query_info["taxonomy"] == "sw_l1"
        assert result.data["source"] == "stockdb_sw_l1"
        # 申万一级为单一归属，symbol→industry 必须是 1:1 的字符串
        assert result.data["symbol_to_industry"] == {
            "600633": "传媒",
            "000007": "传媒",
            "000001": "银行",
        }
        assert sorted(result.data["industry_to_symbols"]) == ["传媒", "银行"]
        # 只按 sw_1 过滤，且不套用概念口径的非题材名单
        assert fake.calls == [{"types": ("sw_1",), "exclude_names": frozenset()}]
        assert (
            disk_cache.store[MarketFlowProvider.INDUSTRY_BOARD_MAP_STOCKDB_DISK_KEY]
            is result.data
        )

    def test_multi_assigned_symbol_is_deterministic(self, make_flow_provider):
        """qh 实测有 15 只票同挂两个申万一级板块（均涉及“采掘”）。

        取值必须按板块名排序，不能依赖上游行序，否则同一份镜像两次构建可能给出
        不同归属，回测不可复现。
        """
        forward = ProviderResult(
            status=ProviderStatus.OK,
            data={
                "sector_to_symbols": {"采掘": ["000629"], "钢铁": ["000629"]},
                "symbol_to_sectors": {"000629": ["采掘", "钢铁"]},
            },
            query_info={},
        )
        reversed_order = ProviderResult(
            status=ProviderStatus.OK,
            data={
                "sector_to_symbols": {"钢铁": ["000629"], "采掘": ["000629"]},
                "symbol_to_sectors": {"000629": ["钢铁", "采掘"]},
            },
            query_info={},
        )

        provider_a, _ = make_flow_provider(forward)
        result_a = provider_a.get_industry_board_map()
        provider_b, _ = make_flow_provider(reversed_order)
        result_b = provider_b.get_industry_board_map()

        # sorted(["采掘", "钢铁"])[0] == "采掘"（按 Unicode 码点）
        assert result_a.data["symbol_to_industry"]["000629"] == "采掘"
        assert (
            result_a.data["symbol_to_industry"]
            == result_b.data["symbol_to_industry"]
        )
        assert result_a.data["multi_assigned_count"] == 1
        assert result_a.query_info["multi_assigned_count"] == 1

    def test_sw_disk_cache_hit_skips_upstream(self, make_flow_provider, disk_cache):
        disk_cache.store[MarketFlowProvider.INDUSTRY_BOARD_MAP_STOCKDB_DISK_KEY] = {
            "symbol_to_industry": {"600633": "传媒"},
            "industry_to_symbols": {"传媒": ["600633"]},
            "taxonomy": "sw_l1",
            "source": "stockdb_sw_l1",
            "multi_assigned_count": 15,
        }
        provider, fake = make_flow_provider(SW_L1_BOARDS)

        result = provider.get_industry_board_map()

        assert result.status is ProviderStatus.OK
        assert result.query_info["source"] == "stockdb_boards_disk_cache"
        assert result.query_info["taxonomy"] == "sw_l1"
        # 磁盘命中是常态路径（TTL 24h），观测字段不能在这里退化成 None
        assert result.query_info["multi_assigned_count"] == 15
        assert fake.calls == []

    def test_missing_data_when_stockdb_unavailable(self, make_flow_provider):
        provider, _ = make_flow_provider(
            ProviderResult(status=ProviderStatus.UNAVAILABLE, query_info={})
        )

        result = provider.get_industry_board_map()

        assert result.status is ProviderStatus.MISSING_DATA
        assert "按缺失处理" in (result.degrade_reason or "")

    def test_missing_data_is_negatively_cached(self, make_flow_provider):
        """行业映射已无兜底源，故障时必须短负缓存。

        `get_industry_board_map()` 也在盘中逐票链路被调用，若不缓存缺失结果，
        StockDB 板块故障期间每只票都会再打一次 bridge。
        """
        provider, fake = make_flow_provider(
            ProviderResult(status=ProviderStatus.UNAVAILABLE, query_info={})
        )

        first = provider.get_industry_board_map()
        second = provider.get_industry_board_map()

        assert first.status is ProviderStatus.MISSING_DATA
        assert second is first
        assert len(fake.calls) == 1

    def test_boards_disabled_yields_missing_data_without_upstream_call(
        self, make_flow_provider, monkeypatch
    ):
        monkeypatch.setattr(flow_mod.settings, "stockdb_boards_enabled", False)
        provider, fake = make_flow_provider(SW_L1_BOARDS)

        result = provider.get_industry_board_map()

        assert result.status is ProviderStatus.MISSING_DATA
        assert fake.calls == []

    def test_no_baostock_industry_fallback_remains(self):
        """兜底已移除：BaoStock 行业分类实测单次失败耗 131s，不得再被引回。"""
        assert not hasattr(MarketFlowProvider, "_get_industry_board_map_baostock")


class TestIndustrySourceLabelPropagation:
    def test_stockdb_source_reaches_sector_data(self):
        from app.services.strategy_runtime import resolve_symbol_sector_data

        sector_data = resolve_symbol_sector_data(
            symbol="600633",
            industry_map={
                "symbol_to_industry": {"600633": "传媒"},
                "source": "stockdb_sw_l1",
            },
            industry_stats={
                "传媒": {
                    "leader": {"strength": 1.0},
                    "breadth": 0.5,
                    "size": 2,
                    "returns_sorted": [],
                }
            },
        )

        assert sector_data is not None
        assert sector_data["symbol_sector"] == "传媒"
        assert sector_data["symbol_sector_source"] == "stockdb_sw_l1"

    def test_payload_without_source_gets_neutral_label(self):
        from app.services.strategy_runtime import resolve_symbol_sector_data

        sector_data = resolve_symbol_sector_data(
            symbol="600000",
            industry_map={"symbol_to_industry": {"600000": "银行"}},
            industry_stats={
                "银行": {
                    "leader": {},
                    "breadth": 0.0,
                    "size": 1,
                    "returns_sorted": [],
                }
            },
        )

        assert sector_data is not None
        assert sector_data["symbol_sector_source"] == "industry_map"

    def test_ths_purity_still_rejects_industry_source(self):
        from app.domain.factors.event import compute_ths_sector_purity

        class _Ctx:
            sector_data: ClassVar[dict[str, Any]] = {
                "symbol_sector_source": "stockdb_sw_l1",
                "symbol_sector_candidates": ["传媒"],
            }

        result = compute_ths_sector_purity(_Ctx())

        assert result.status.name == "MISSING_DATA"
        assert "非 THS" in (result.reason or "")
