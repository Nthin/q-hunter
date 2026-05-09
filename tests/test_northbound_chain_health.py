"""单元测试：北向 chain 进程内滚动健康度 tracker + API endpoint。

差距报告 §2.1 a 运维自动化：验证
  - Tracker 记录 OK / missing_data 观测；
  - ``evaluate_for_status_switchback`` 按 (min_ok_days, max_lag_days) 评估
    是否达到"可切回 ENABLED"；
  - ``MarketFlowProvider.get_northbound_holdings_today_rank`` 调用后
    自动把观测推入 tracker（通过 ``_record_northbound_chain_observation``）。
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.data.northbound_chain_health import (
    NorthboundChainHealthTracker,
    NorthboundChainObservation,
    _record_northbound_chain_observation,
    get_northbound_chain_health_tracker,
)
from app.services.data.provider_base import ProviderResult, ProviderStatus


# ---------------------------------------------------------------------------
# Tracker 单元测试
# ---------------------------------------------------------------------------


def _make_obs(
    *,
    status: str = "ok",
    selected_source: str | None = "xueqiu",
    snapshot_date: str | None = "2026-05-07",
    lag_days: int | None = 1,
    degrade_stage: str | None = None,
    stock_count: int | None = 800,
) -> NorthboundChainObservation:
    return NorthboundChainObservation(
        recorded_at="2026-05-09T00:00:00+00:00",
        status=status,
        selected_source=selected_source,
        snapshot_date=snapshot_date,
        lag_days=lag_days,
        degrade_stage=degrade_stage,
        stock_count=stock_count,
        provider_chain_attempted=None,
    )


class TestTracker:
    def test_empty_tracker_not_ready(self):
        t = NorthboundChainHealthTracker()
        result = t.evaluate_for_status_switchback()
        assert result["ready_for_switchback"] is False
        assert result["ok_days_count"] == 0
        assert result["observations_count"] == 0

    def test_three_distinct_ok_days_ready(self):
        t = NorthboundChainHealthTracker()
        for d in ("2026-05-07", "2026-05-08", "2026-05-09"):
            t.record(_make_obs(snapshot_date=d, lag_days=0))
        result = t.evaluate_for_status_switchback()
        assert result["ready_for_switchback"] is True
        assert result["ok_days_count"] == 3
        assert sorted(result["ok_days"]) == ["2026-05-07", "2026-05-08", "2026-05-09"]
        assert result["selected_source_last"] == "xueqiu"

    def test_same_day_repeated_observations_count_as_one_day(self):
        """同一 snapshot_date 重复观测不应满足 min_ok_days=3（避免缓存命中虚假刷数）。"""
        t = NorthboundChainHealthTracker()
        for _ in range(10):
            t.record(_make_obs(snapshot_date="2026-05-09"))
        result = t.evaluate_for_status_switchback(min_ok_days=3)
        assert result["ready_for_switchback"] is False
        assert result["ok_days_count"] == 1

    def test_lag_exceeds_threshold_not_counted_as_ok_day(self):
        t = NorthboundChainHealthTracker()
        t.record(_make_obs(snapshot_date="2026-05-07", lag_days=5))  # lag 超标
        t.record(_make_obs(snapshot_date="2026-05-08", lag_days=1))
        t.record(_make_obs(snapshot_date="2026-05-09", lag_days=0))
        result = t.evaluate_for_status_switchback(
            min_ok_days=3, max_lag_days=2
        )
        assert result["ready_for_switchback"] is False
        assert result["ok_days_count"] == 2
        assert "2026-05-07" in result["fail_days"]

    def test_missing_data_not_counted(self):
        t = NorthboundChainHealthTracker()
        t.record(
            _make_obs(
                status="missing_data",
                snapshot_date=None,
                lag_days=None,
                selected_source=None,
                degrade_stage="snapshot_lag_too_large",
            )
        )
        t.record(_make_obs(snapshot_date="2026-05-08", lag_days=1))
        t.record(_make_obs(snapshot_date="2026-05-09", lag_days=0))
        result = t.evaluate_for_status_switchback(min_ok_days=3)
        assert result["ready_for_switchback"] is False
        assert result["ok_days_count"] == 2

    def test_per_source_counts_reflect_selected_source(self):
        t = NorthboundChainHealthTracker()
        t.record(_make_obs(snapshot_date="2026-05-07", selected_source="xueqiu"))
        t.record(_make_obs(snapshot_date="2026-05-08", selected_source="xueqiu"))
        t.record(_make_obs(snapshot_date="2026-05-09", selected_source="akshare"))
        result = t.evaluate_for_status_switchback()
        assert result["per_source_ok_counts"] == {"xueqiu": 2, "akshare": 1}

    def test_window_rolls_over_beyond_size(self):
        t = NorthboundChainHealthTracker(window_size=5)
        # 推 7 条观测，只剩最新 5 条
        for i in range(7):
            t.record(_make_obs(snapshot_date=f"2026-05-0{i}"))
        result = t.evaluate_for_status_switchback()
        assert result["observations_count"] == 5


# ---------------------------------------------------------------------------
# _record_northbound_chain_observation 端到端
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_tracker():
    """每条测试独立；模块级单例 tracker reset 防污染。"""
    get_northbound_chain_health_tracker().reset()
    yield
    get_northbound_chain_health_tracker().reset()


class TestRecordFromProviderResult:
    def test_record_ok_result(self):
        result = ProviderResult(
            status=ProviderStatus.OK,
            data={"600000": 1200.5},
            query_info={
                "provider_chain_selected": "xueqiu",
                "snapshot_date": "2026-05-09",
                "lag_days": 0,
                "stock_count": 800,
            },
        )
        _record_northbound_chain_observation(result)
        obs = get_northbound_chain_health_tracker().snapshot()
        assert len(obs) == 1
        assert obs[0].status == "ok"
        assert obs[0].selected_source == "xueqiu"
        assert obs[0].snapshot_date == "2026-05-09"

    def test_record_missing_data_result(self):
        result = ProviderResult(
            status=ProviderStatus.MISSING_DATA,
            query_info={
                "degrade_stage": "all_sources_missing",
                "snapshot_date": None,
            },
            degrade_reason="all sources stale",
        )
        _record_northbound_chain_observation(result)
        obs = get_northbound_chain_health_tracker().snapshot()
        assert len(obs) == 1
        assert obs[0].status == "missing_data"
        assert obs[0].degrade_stage == "all_sources_missing"

    def test_record_swallows_exception(self):
        """tracker 异常绝不干扰业务链路：传入破损对象必须不抛。"""

        class _Broken:
            @property
            def status(self):
                raise RuntimeError("boom")

            query_info = {}

        # 不抛即通过
        _record_northbound_chain_observation(_Broken())
        assert len(get_northbound_chain_health_tracker().snapshot()) == 0


# ---------------------------------------------------------------------------
# MarketFlowProvider chain 调用后自动记录
# ---------------------------------------------------------------------------


class TestChainAutoRecord:
    @staticmethod
    def _make_provider():
        from app.services.data.akshare_market_flow_provider import MarketFlowProvider
        from app.services.data.akshare_provider_base import _ProviderCache

        provider = MarketFlowProvider(_ProviderCache())
        provider._get_cache = lambda key: None  # type: ignore[method-assign]
        provider._set_cache = lambda *args, **kwargs: None  # type: ignore[method-assign]
        return provider

    def test_chain_ok_records_observation(self):
        provider = self._make_provider()

        ok_candidate = ProviderResult(
            status=ProviderStatus.OK,
            data={"600000": 1500.0},
            query_info={
                "snapshot_date": "2026-05-09",
                "lag_days": 0,
                "stock_count": 1,
            },
        )

        with patch.object(
            provider, "_get_northbound_from_xueqiu", return_value=ok_candidate
        ):
            result = provider.get_northbound_holdings_today_rank()

        assert result.status == ProviderStatus.OK
        obs = get_northbound_chain_health_tracker().snapshot()
        assert len(obs) == 1
        assert obs[0].status == "ok"
        assert obs[0].selected_source == "xueqiu"

    def test_chain_all_fail_records_missing_data(self):
        provider = self._make_provider()

        miss_candidate = ProviderResult(
            status=ProviderStatus.MISSING_DATA,
            query_info={"degrade_stage": "snapshot_lag_too_large"},
            degrade_reason="stale",
        )

        with patch.object(
            provider, "_get_northbound_from_xueqiu", return_value=miss_candidate
        ), patch.object(
            provider, "_get_northbound_from_akshare", return_value=miss_candidate
        ):
            result = provider.get_northbound_holdings_today_rank()

        assert result.status == ProviderStatus.MISSING_DATA
        obs = get_northbound_chain_health_tracker().snapshot()
        assert len(obs) == 1
        assert obs[0].status == "missing_data"


# ---------------------------------------------------------------------------
# API endpoint
# ---------------------------------------------------------------------------


class TestNorthboundChainHealthAPI:
    def test_empty_returns_not_ready(self):
        client = TestClient(app)
        resp = client.get("/api/system/northbound-chain-health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["ready_for_switchback"] is False
        assert body["observations_count"] == 0
        assert "runbook" in body

    def test_three_ok_days_returns_ready(self):
        tracker = get_northbound_chain_health_tracker()
        for d in ("2026-05-07", "2026-05-08", "2026-05-09"):
            tracker.record(_make_obs(snapshot_date=d, lag_days=0))
        client = TestClient(app)
        resp = client.get("/api/system/northbound-chain-health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["ready_for_switchback"] is True
        assert body["ok_days_count"] == 3

    def test_custom_thresholds_via_query_params(self):
        tracker = get_northbound_chain_health_tracker()
        tracker.record(_make_obs(snapshot_date="2026-05-09", lag_days=4))
        client = TestClient(app)
        # max_lag_days=5 放宽后能通过
        resp = client.get(
            "/api/system/northbound-chain-health",
            params={"min_ok_days": 1, "max_lag_days": 5},
        )
        assert resp.status_code == 200
        assert resp.json()["ready_for_switchback"] is True
