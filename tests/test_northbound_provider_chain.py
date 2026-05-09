"""北向资金 provider chain 单元测试（P0 §2.1 a 整改，2026-05-09 新增）。

覆盖：
1. XueqiuProvider.get_northbound_holdings_today_rank 的解析 / snapshot_date 判定 /
   schema_drift / lag 判定 / 短熔断：完整失败分支矩阵。
2. MarketFlowProvider.get_northbound_holdings_today_rank 的 provider chain：
   - 雪球 OK → chain 直接返回 OK，不调 AkShare；
   - 雪球 MISSING_DATA → 回落 AkShare，AkShare OK → OK；
   - 雪球 OK 但 lag > 7 → 雪球层降级 → 回落 AkShare；
   - 全部源 MISSING_DATA → 最终 MISSING_DATA + provider_chain_attempted 审计；
   - chain 配置 `akshare` only（单源 fallback） / 非法 chain → 回到默认。
3. XueqiuProvider 短熔断打开时 `_can_attempt_request=False`，不触发 HTTP。
4. Mock `requests.get` / `requests.Session.get`，不真调雪球。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Mapping
from unittest.mock import MagicMock

import pandas as pd
import pytest

from app.services.data.akshare_market_flow_provider import MarketFlowProvider
from app.services.data.akshare_provider_base import (
    _ProviderCache,
    northbound_holdings_today_breaker,
)
from app.services.data.provider_base import ProviderResult, ProviderStatus
from app.services.data.xueqiu_provider import (
    XueqiuProvider,
    _XUEQIU_HSGT_TOP_LIST_URL,
    _XUEQIU_WARMUP_URL,
)


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------


TODAY_ISO = date.today().isoformat()
OLD_DATE_ISO = (date.today() - timedelta(days=600)).isoformat()


def _make_hsgt_payload(
    rows: list[Mapping[str, Any]],
    *,
    snapshot_date: str | None = TODAY_ISO,
    top_level_key: str = "items",
) -> dict[str, Any]:
    """构造雪球 /hsgt/top_list.json 响应。

    top_level_key 允许模拟 schema 漂移（items / list / market_list 等）。
    """
    data: dict[str, Any] = {}
    if snapshot_date is not None:
        data["timestamp"] = snapshot_date
    data[top_level_key] = list(rows)
    return {"error_code": 0, "data": data}


def _mock_requests_response(payload: Any, *, status: int = 200) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.raise_for_status = MagicMock()
    resp.json = MagicMock(return_value=payload)
    return resp


@pytest.fixture(autouse=True)
def _reset_module_state() -> None:
    """每个 case 前清空 AkShare 北向熔断器，避免跨 case 污染。"""
    northbound_holdings_today_breaker.record_success()
    yield
    northbound_holdings_today_breaker.record_success()


def _fresh_xueqiu() -> XueqiuProvider:
    """构造一个已预热、非熔断的 XueqiuProvider（不触发真实 HTTP）。"""
    xq = XueqiuProvider()
    # 绕过 /hq 预热：直接把 warmup 有效期前移
    xq._warmed_until = float("inf")
    # 给 session.cookies 填充一个匿名 cookie，避免 _ensure_ready_session 抛 "未获得 cookie"
    xq._session.cookies.set("xq_a_token", "t")
    # 清空内部缓存与熔断
    xq._cache.clear()
    xq._failure_count = 0
    xq._unhealthy = False
    return xq


def _patch_session_get(
    monkeypatch: pytest.MonkeyPatch,
    xq: XueqiuProvider,
    response: MagicMock | Exception,
) -> MagicMock:
    """替换 XueqiuProvider._session.get，返回指定 response 或抛异常。"""
    mock = MagicMock()
    if isinstance(response, Exception):
        mock.side_effect = response
    else:
        mock.return_value = response
    monkeypatch.setattr(xq._session, "get", mock)
    return mock


def _make_flow_provider() -> MarketFlowProvider:
    cache = _ProviderCache()
    return MarketFlowProvider(cache)


# ---------------------------------------------------------------------------
# 1. XueqiuProvider.get_northbound_holdings_today_rank
# ---------------------------------------------------------------------------


class TestXueqiuNorthbound:
    def test_happy_path_returns_ok_mapping(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        xq = _fresh_xueqiu()
        payload = _make_hsgt_payload(
            [
                {"symbol": "SH600519", "net_amount": 1_234_567_890.0},
                {"symbol": "SZ000858", "net_amount": -50_000_000.0},
            ],
            snapshot_date=TODAY_ISO,
        )
        _patch_session_get(monkeypatch, xq, _mock_requests_response(payload))

        result = xq.get_northbound_holdings_today_rank()

        assert result.status == ProviderStatus.OK
        assert result.data == {
            "600519": 123_456.789,
            "000858": -5_000.0,
        }
        assert result.query_info["snapshot_date"] == TODAY_ISO
        assert result.query_info["lag_days"] == 0
        assert result.query_info["value_unit"] == "10000_cny"
        assert result.query_info["value_semantics"] == "today_net_buy_estimate"

    def test_schema_drift_when_no_items(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        xq = _fresh_xueqiu()
        # data 下挂一个完全不认识的节点
        payload = {"error_code": 0, "data": {"unexpected_shape": {"a": 1}}}
        _patch_session_get(monkeypatch, xq, _mock_requests_response(payload))

        result = xq.get_northbound_holdings_today_rank()

        assert result.status == ProviderStatus.MISSING_DATA
        assert result.query_info["degrade_stage"] == "schema_drift"

    def test_parsed_zero_rows_when_items_missing_net_fields(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        xq = _fresh_xueqiu()
        payload = _make_hsgt_payload(
            [
                {"symbol": "SH600519", "hold_value": 999},  # 持仓市值，不应被识别
                {"symbol": "SZ000858", "hold_value": 888},
            ],
            snapshot_date=TODAY_ISO,
        )
        _patch_session_get(monkeypatch, xq, _mock_requests_response(payload))

        result = xq.get_northbound_holdings_today_rank()

        assert result.status == ProviderStatus.MISSING_DATA
        assert result.query_info["degrade_stage"] == "parsed_zero_rows"

    def test_snapshot_lag_too_large_triggers_degrade(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        xq = _fresh_xueqiu()
        payload = _make_hsgt_payload(
            [{"symbol": "SH600519", "net_amount": 1e9}],
            snapshot_date=OLD_DATE_ISO,
        )
        _patch_session_get(monkeypatch, xq, _mock_requests_response(payload))

        result = xq.get_northbound_holdings_today_rank()

        assert result.status == ProviderStatus.MISSING_DATA
        assert result.query_info["degrade_stage"] == "snapshot_lag_too_large"
        assert result.query_info["snapshot_date"] == OLD_DATE_ISO

    def test_snapshot_missing_treated_as_stale(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        xq = _fresh_xueqiu()
        payload = _make_hsgt_payload(
            [{"symbol": "SH600519", "net_amount": 1e9}],
            snapshot_date=None,
        )
        _patch_session_get(monkeypatch, xq, _mock_requests_response(payload))

        result = xq.get_northbound_holdings_today_rank()

        assert result.status == ProviderStatus.MISSING_DATA
        assert result.query_info["degrade_stage"] == "snapshot_lag_too_large"
        assert result.query_info["snapshot_date"] is None

    def test_api_exception_wrapped_as_missing_data(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        xq = _fresh_xueqiu()
        _patch_session_get(monkeypatch, xq, RuntimeError("network boom"))

        result = xq.get_northbound_holdings_today_rank()

        assert result.status == ProviderStatus.MISSING_DATA
        assert result.query_info["degrade_stage"] == "api_exception"
        # XueqiuProvider 内部 _record_failure 累积；首次失败不应立刻触发
        # circuit_breaker_open（failure_threshold=2）
        assert xq._unhealthy is False

    def test_circuit_breaker_open_short_circuits_without_http(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        xq = _fresh_xueqiu()
        # 手工把 provider 推入 unhealthy 状态
        xq._unhealthy = True
        xq._last_health_check_at = 10**9  # monotonic() 无论多大都比它小
        # 确保 HTTP mock 不会被调用
        session_mock = _patch_session_get(
            monkeypatch, xq, RuntimeError("should_not_be_called")
        )

        result = xq.get_northbound_holdings_today_rank()

        assert result.status == ProviderStatus.MISSING_DATA
        assert result.query_info["degrade_stage"] == "circuit_breaker_open"
        assert session_mock.call_count == 0

    def test_does_not_warm_session_when_already_warm(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_ensure_ready_session 仅在 warm 过期时触发；本 fixture 已预热。"""
        xq = _fresh_xueqiu()
        payload = _make_hsgt_payload(
            [{"symbol": "SH600519", "net_amount": 1e9}],
            snapshot_date=TODAY_ISO,
        )
        mock_get = _patch_session_get(
            monkeypatch, xq, _mock_requests_response(payload)
        )

        xq.get_northbound_holdings_today_rank()

        # 理论上只有 1 次 top_list 调用（无预热）
        assert mock_get.call_count == 1
        called_url = mock_get.call_args[0][0]
        assert called_url == _XUEQIU_HSGT_TOP_LIST_URL
        assert called_url != _XUEQIU_WARMUP_URL


# ---------------------------------------------------------------------------
# 2. MarketFlowProvider.get_northbound_holdings_today_rank (provider chain)
# ---------------------------------------------------------------------------


class TestProviderChain:
    def _patch_xueqiu(
        self,
        monkeypatch: pytest.MonkeyPatch,
        flow: MarketFlowProvider,
        result: ProviderResult,
    ) -> MagicMock:
        fake = MagicMock()
        fake.get_northbound_holdings_today_rank = MagicMock(return_value=result)
        flow._xueqiu_provider = fake
        return fake.get_northbound_holdings_today_rank

    def _patch_akshare_df(
        self,
        monkeypatch: pytest.MonkeyPatch,
        flow: MarketFlowProvider,
        df: pd.DataFrame | None,
        *,
        raise_error: Exception | None = None,
    ) -> MagicMock:
        """替换 flow._call_with_retry，让它只在 akshare 分支返回 df。"""
        mock = MagicMock()
        if raise_error is not None:
            mock.side_effect = raise_error
        else:
            mock.return_value = df
        monkeypatch.setattr(flow, "_call_with_retry", mock)
        return mock

    def _force_chain(
        self, monkeypatch: pytest.MonkeyPatch, chain: str
    ) -> None:
        from app.core.config import settings

        monkeypatch.setattr(settings, "northbound_provider_chain", chain)

    # ---- case 1: 雪球 OK → chain 直接返回 OK ----
    def test_xueqiu_ok_short_circuits_chain(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._force_chain(monkeypatch, "xueqiu,akshare")
        flow = _make_flow_provider()
        xq_result = ProviderResult(
            status=ProviderStatus.OK,
            data={"600519": 1234.5, "000858": -500.0},
            query_info={
                "snapshot_date": TODAY_ISO,
                "lag_days": 0,
                "value_unit": "10000_cny",
                "value_semantics": "today_net_buy_estimate",
                "row_count": 2,
                "stock_count": 2,
            },
        )
        xq_mock = self._patch_xueqiu(monkeypatch, flow, xq_result)
        ak_mock = self._patch_akshare_df(monkeypatch, flow, None)

        result = flow.get_northbound_holdings_today_rank()

        assert result.status == ProviderStatus.OK
        assert result.data == {"600519": 1234.5, "000858": -500.0}
        assert xq_mock.call_count == 1
        assert ak_mock.call_count == 0
        assert result.query_info["provider_chain_selected"] == "xueqiu"
        chain_attempted = result.query_info["provider_chain_attempted"]
        assert len(chain_attempted) == 1
        assert chain_attempted[0]["source"] == "xueqiu"
        assert chain_attempted[0]["status"] == "ok"

    # ---- case 2: 雪球 MISSING → AkShare OK ----
    def test_xueqiu_missing_falls_back_to_akshare(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._force_chain(monkeypatch, "xueqiu,akshare")
        flow = _make_flow_provider()
        xq_result = ProviderResult(
            status=ProviderStatus.MISSING_DATA,
            query_info={"degrade_stage": "api_exception"},
            degrade_reason="xueqiu api down",
        )
        self._patch_xueqiu(monkeypatch, flow, xq_result)

        df = pd.DataFrame(
            {
                "代码": ["600519", "000858"],
                "日期": [TODAY_ISO, TODAY_ISO],
                "今日增持估计-市值": [999.0, -100.0],
            }
        )
        ak_mock = self._patch_akshare_df(monkeypatch, flow, df)

        result = flow.get_northbound_holdings_today_rank()

        assert result.status == ProviderStatus.OK
        assert result.data == {"600519": 999.0, "000858": -100.0}
        assert ak_mock.call_count == 1
        assert result.query_info["provider_chain_selected"] == "akshare"
        chain_attempted = result.query_info["provider_chain_attempted"]
        assert [a["source"] for a in chain_attempted] == ["xueqiu", "akshare"]
        assert chain_attempted[0]["status"] == "missing_data"
        assert chain_attempted[1]["status"] == "ok"

    # ---- case 3: 雪球 OK 但 lag > 7 → 雪球层自己降级 → 回落 AkShare ----
    def test_xueqiu_stale_triggers_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """雪球源内部已判定 lag 超阈值，返回 MISSING_DATA(snapshot_lag_too_large)，
        chain 层看到的就是 MISSING_DATA，触发 AkShare fallback。"""
        self._force_chain(monkeypatch, "xueqiu,akshare")
        flow = _make_flow_provider()
        xq_result = ProviderResult(
            status=ProviderStatus.MISSING_DATA,
            query_info={
                "degrade_stage": "snapshot_lag_too_large",
                "snapshot_date": OLD_DATE_ISO,
                "lag_days": 600,
            },
            degrade_reason="xueqiu snapshot stale",
        )
        self._patch_xueqiu(monkeypatch, flow, xq_result)

        df = pd.DataFrame(
            {
                "代码": ["600519"],
                "日期": [TODAY_ISO],
                "今日增持估计-市值": [777.0],
            }
        )
        self._patch_akshare_df(monkeypatch, flow, df)

        result = flow.get_northbound_holdings_today_rank()

        assert result.status == ProviderStatus.OK
        assert result.data == {"600519": 777.0}
        assert result.query_info["provider_chain_selected"] == "akshare"
        # 审计里留有雪球失败的 degrade_stage
        attempted = result.query_info["provider_chain_attempted"]
        assert attempted[0]["degrade_stage"] == "snapshot_lag_too_large"

    # ---- case 4: 全部源 MISSING_DATA → 最终 MISSING_DATA + 审计完整 ----
    def test_all_sources_missing_returns_final_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._force_chain(monkeypatch, "xueqiu,akshare")
        flow = _make_flow_provider()
        xq_result = ProviderResult(
            status=ProviderStatus.MISSING_DATA,
            query_info={"degrade_stage": "api_exception"},
            degrade_reason="xq down",
        )
        self._patch_xueqiu(monkeypatch, flow, xq_result)

        # AkShare 模拟返回历史 stale 快照
        stale_df = pd.DataFrame(
            {
                "代码": ["600519"],
                "日期": [OLD_DATE_ISO],
                "今日增持估计-市值": [100.0],
            }
        )
        self._patch_akshare_df(monkeypatch, flow, stale_df)

        result = flow.get_northbound_holdings_today_rank()

        assert result.status == ProviderStatus.MISSING_DATA
        assert result.query_info["degrade_stage"] == "all_sources_missing"
        attempted = result.query_info["provider_chain_attempted"]
        assert [a["source"] for a in attempted] == ["xueqiu", "akshare"]
        assert attempted[1]["degrade_stage"] == "snapshot_lag_too_large"

    # ---- case 5: chain 配置只含 akshare（运维主动剖除雪球） ----
    def test_chain_config_akshare_only_skips_xueqiu(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._force_chain(monkeypatch, "akshare")
        flow = _make_flow_provider()

        # 雪球若被调用会 raise，验证 chain 绝不触发
        xq_mock = self._patch_xueqiu(
            monkeypatch,
            flow,
            ProviderResult(status=ProviderStatus.OK, data={"X": 1.0}),
        )

        df = pd.DataFrame(
            {
                "代码": ["600519"],
                "日期": [TODAY_ISO],
                "今日增持估计-市值": [123.0],
            }
        )
        self._patch_akshare_df(monkeypatch, flow, df)

        result = flow.get_northbound_holdings_today_rank()

        assert result.status == ProviderStatus.OK
        assert result.query_info["provider_chain_selected"] == "akshare"
        assert xq_mock.call_count == 0

    # ---- case 6: 非法 chain 配置回退默认 ----
    def test_invalid_chain_config_falls_back_to_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._force_chain(monkeypatch, "  ,  ,  ")  # 全空白
        flow = _make_flow_provider()
        xq_result = ProviderResult(
            status=ProviderStatus.OK,
            data={"600519": 42.0},
            query_info={
                "snapshot_date": TODAY_ISO,
                "lag_days": 0,
                "value_unit": "10000_cny",
                "value_semantics": "today_net_buy_estimate",
                "row_count": 1,
                "stock_count": 1,
            },
        )
        self._patch_xueqiu(monkeypatch, flow, xq_result)
        self._patch_akshare_df(monkeypatch, flow, None)

        result = flow.get_northbound_holdings_today_rank()

        assert result.status == ProviderStatus.OK
        assert result.query_info["provider_chain"] == ["xueqiu", "akshare"]

    # ---- case 7: 缓存命中后不再调用任何源 ----
    def test_cache_hit_short_circuits_chain(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._force_chain(monkeypatch, "xueqiu,akshare")
        flow = _make_flow_provider()
        xq_result = ProviderResult(
            status=ProviderStatus.OK,
            data={"600519": 10.0},
            query_info={
                "snapshot_date": TODAY_ISO,
                "lag_days": 0,
                "value_unit": "10000_cny",
                "value_semantics": "today_net_buy_estimate",
            },
        )
        xq_mock = self._patch_xueqiu(monkeypatch, flow, xq_result)

        first = flow.get_northbound_holdings_today_rank()
        second = flow.get_northbound_holdings_today_rank()

        assert first.status == ProviderStatus.OK
        assert second.status == ProviderStatus.OK
        assert second.data == {"600519": 10.0}
        # chain 只调用一次（缓存命中第二次）
        assert xq_mock.call_count == 1
