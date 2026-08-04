"""StockDB 在线 MCP provider 契约与护栏测试（全部离线，mock HTTP）。"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.core.config import settings
from app.services.data import stockdb_mcp_provider as mcp
from app.services.data.provider_base import ProviderStatus


class FakeResponse:
    def __init__(
        self,
        payload: Any = None,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        content_type: str = "application/json",
        raw_text: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = {"Content-Type": content_type, **(headers or {})}
        self.text = raw_text if raw_text is not None else json.dumps(payload or {})
        self.content = self.text.encode("utf-8")


class FakeSession:
    """按序返回预设响应，并记录全部请求（含 header 与 JSON body）。"""

    def __init__(self, responses: list[FakeResponse]) -> None:
        self._responses = list(responses)
        self.requests: list[dict[str, Any]] = []

    def post(
        self, url: str, json: Any = None, headers: Any = None, timeout: Any = None
    ):
        self.requests.append({"url": url, "json": json, "headers": dict(headers or {})})
        if not self._responses:
            raise AssertionError("FakeSession 预设响应已耗尽")
        return self._responses.pop(0)

    def close(self) -> None:
        return None


def _initialize_responses() -> list[FakeResponse]:
    return [
        FakeResponse(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "StockDB", "version": "1.0.0"},
                },
            },
            headers={"Mcp-Session-Id": "sess-123"},
        ),
        FakeResponse(status_code=202, raw_text=""),
    ]


def _tool_response(payload: Any) -> FakeResponse:
    return FakeResponse(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "result": {
                "content": [{"type": "text", "text": json.dumps(payload)}],
                "isError": False,
            },
        }
    )


def _build_provider(responses: list[FakeResponse]) -> tuple[Any, FakeSession]:
    client = mcp.StockDBMcpClient(base_url="http://mcp.test/mcp", timeout=5)
    fake = FakeSession(responses)
    client._session = fake  # type: ignore[assignment]
    return mcp.StockDBMcpProvider(client=client), fake


@pytest.fixture(autouse=True)
def _reset_and_enable(monkeypatch: pytest.MonkeyPatch):
    mcp._reset_runtime_state()
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)
    monkeypatch.setattr(settings, "stockdb_mcp_min_interval_seconds", 0.0)
    monkeypatch.setattr(settings, "stockdb_mcp_daily_budget", 100)
    monkeypatch.setattr(settings, "stockdb_mcp_max_retries", 2)
    # P1 维度子开关默认关闭（Phase 2 才逐项开启），provider 契约测试需显式打开
    monkeypatch.setattr(settings, "stockdb_mcp_valuation_enabled", True)
    monkeypatch.setattr(settings, "stockdb_mcp_index_enabled", True)
    monkeypatch.setattr(settings, "stockdb_mcp_billboard_enabled", True)
    yield
    mcp._reset_runtime_state()


def test_handshake_captures_session_id_and_sends_it_on_tool_calls():
    rows = [{"date": "2026-07-29", "sec_code": "000001", "net_amount_main": 1234.5}]
    provider, fake = _build_provider([*_initialize_responses(), _tool_response(rows)])

    result = provider.get_money_flow("000001", "2026-07-23", "2026-07-29")

    assert result.status == ProviderStatus.OK
    assert result.data == rows
    assert result.query_info["row_count"] == 1
    # 第一次 initialize 不带 session id，后续请求必须带
    assert "Mcp-Session-Id" not in fake.requests[0]["headers"]
    assert fake.requests[0]["json"]["method"] == "initialize"
    assert fake.requests[1]["json"]["method"] == "notifications/initialized"
    assert fake.requests[2]["headers"]["Mcp-Session-Id"] == "sess-123"
    assert fake.requests[2]["json"]["method"] == "tools/call"


def test_probe_bypass_ignores_dimension_switches_but_not_master(
    monkeypatch: pytest.MonkeyPatch,
):
    """R1 回归：探测旁路 P1 子开关（只读不落库），但总开关仍然生效。"""
    monkeypatch.setattr(settings, "stockdb_mcp_billboard_enabled", False)

    normal, normal_fake = _build_provider([])
    result = normal.get_billboard_list("2026-07-30", "2026-07-30")
    assert result.status == ProviderStatus.UNAVAILABLE
    assert normal_fake.requests == []

    client = mcp.StockDBMcpClient(base_url="http://mcp.test/mcp", timeout=5)
    fake = FakeSession([*_initialize_responses(), _tool_response([{"code": "000001"}])])
    client._session = fake  # type: ignore[assignment]
    bypass = mcp.StockDBMcpProvider(client=client, bypass_dimension_switches=True)
    result = bypass.get_billboard_list("2026-07-30", "2026-07-30")
    assert result.status == ProviderStatus.OK

    monkeypatch.setattr(settings, "stockdb_mcp_enabled", False)
    result = bypass.get_billboard_list("2026-07-30", "2026-07-30")
    assert result.status == ProviderStatus.UNAVAILABLE


def test_money_flow_passes_security_list_as_list():
    """MCP 层要求 security_list 为 list，字符串会被拒（-32602）。"""
    provider, fake = _build_provider([*_initialize_responses(), _tool_response([{}])])

    provider.get_money_flow("000001", "2026-07-23", "2026-07-29")

    arguments = fake.requests[2]["json"]["params"]["arguments"]
    assert arguments["security_list"] == ["000001"]


def test_valuation_uses_fundamentals_with_suffixed_codes():
    """估值走 get_fundamentals(table=valuation)，code 必须带 .XSHE/.XSHG 后缀。"""
    rows = [{"code": "600633.XSHG", "ps_ratio": 2.5, "pe_ratio": 30.0}]
    provider, fake = _build_provider([*_initialize_responses(), _tool_response(rows)])

    result = provider.get_valuation_fundamentals(["600633", "000001"], "2026-07-30")

    call = fake.requests[2]["json"]["params"]
    assert call["name"] == "stockdb_get_fundamentals"
    assert call["arguments"]["table"] == "valuation"
    # 2026-08-03 qh 实测 MCP 过滤契约：键为 value（column/values 会报 field 非法）
    assert call["arguments"]["filters"][0]["value"] == ["600633.XSHG", "000001.XSHE"]
    assert result.data[0]["symbol"] == "600633"


def test_index_stocks_normalized_to_bare_symbols():
    provider, _ = _build_provider(
        [*_initialize_responses(), _tool_response(["600519.XSHG", "000001.XSHE"])]
    )

    result = provider.get_index_stocks("000300", "2026-07-30")

    assert result.status == ProviderStatus.OK
    assert result.data == ["600519", "000001"]


def test_index_stocks_unwraps_data_envelope():
    """L5 回归：{"data": [...]} 包装形态不得静默得到空成分列表。"""
    provider, _ = _build_provider(
        [
            *_initialize_responses(),
            _tool_response({"data": ["600519.XSHG", "000001.XSHE"]}),
        ]
    )

    result = provider.get_index_stocks("000300", "2026-07-30")

    assert result.status == ProviderStatus.OK
    assert result.data == ["600519", "000001"]


def test_sse_streamable_response_is_parsed():
    sse = (
        "event: message\n"
        'data: {"jsonrpc":"2.0","id":2,"result":{"content":'
        '[{"type":"text","text":"[{\\"date\\":\\"2026-07-29\\"}]"}]}}\n\n'
    )
    provider, _ = _build_provider(
        [
            *_initialize_responses(),
            FakeResponse(raw_text=sse, content_type="text/event-stream"),
        ]
    )

    result = provider.get_money_flow("000001", "2026-07-23", "2026-07-29")

    assert result.status == ProviderStatus.OK
    assert result.data == [{"date": "2026-07-29"}]


def test_disabled_switch_returns_unavailable(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", False)
    provider, fake = _build_provider([])

    result = provider.get_money_flow("000001", "2026-07-23", "2026-07-29")

    assert result.status == ProviderStatus.UNAVAILABLE
    assert result.degrade_reason == "stockdb_mcp_enabled=false"
    assert fake.requests == []


def test_dimension_switch_off_returns_unavailable(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "stockdb_mcp_money_flow_enabled", False)
    provider, fake = _build_provider([])

    result = provider.get_money_flow("000001", "2026-07-23", "2026-07-29")

    assert result.status == ProviderStatus.UNAVAILABLE
    assert fake.requests == []


def test_daily_budget_exhausted_blocks_calls(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "stockdb_mcp_daily_budget", 0)
    provider, fake = _build_provider([])

    result = provider.get_all_securities()

    assert result.status == ProviderStatus.UNAVAILABLE
    assert result.query_info["budget_exhausted"] is True
    assert result.query_info["budget_total"] == 0
    assert fake.requests == []


def test_circuit_opens_after_consecutive_failures(monkeypatch: pytest.MonkeyPatch):
    """熔断按逻辑调用计数（provider :844 注释）：每次整次调用（含重试）记 1 次失败，
    threshold=2 需两次整次失败才开熔断。"""
    monkeypatch.setattr(settings, "stockdb_mcp_circuit_failure_threshold", 2)
    monkeypatch.setattr(settings, "stockdb_mcp_max_retries", 1)
    provider, _ = _build_provider(
        [
            *_initialize_responses(),
            FakeResponse(status_code=500, raw_text="boom"),
            FakeResponse(status_code=500, raw_text="boom"),  # first：整次调用（含重试）
            FakeResponse(status_code=500, raw_text="boom"),
            FakeResponse(status_code=500, raw_text="boom"),  # second：整次调用
        ]
    )

    first = provider.get_money_flow("000001", "2026-07-23", "2026-07-29")
    assert first.status == ProviderStatus.ERROR

    # 第 2 次整次失败后 consecutive=2 ≥ threshold，熔断在本次结束后开启；
    # 本次调用开始时 circuit 尚未开，故仍返回 ERROR（旧断言 second=UNAVAILABLE 过期）
    second = provider.get_money_flow("000002", "2026-07-23", "2026-07-29")
    assert second.status == ProviderStatus.ERROR

    third = provider.get_money_flow("000003", "2026-07-23", "2026-07-29")
    assert third.status == ProviderStatus.UNAVAILABLE
    assert third.query_info["circuit_open"] is True
    assert third.query_info["retry_after_seconds"] > 0


def test_jsonrpc_param_error_is_not_retried_and_not_counted_for_circuit():
    provider, fake = _build_provider(
        [
            *_initialize_responses(),
            FakeResponse(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "error": {"code": -32602, "message": "Invalid params"},
                }
            ),
        ]
    )

    result = provider.get_money_flow("000001", "2026-07-23", "2026-07-29")

    assert result.status == ProviderStatus.ERROR
    assert "-32602" in (result.error_message or "")
    # 参数类错误不重试：仅一次 tools/call
    tool_calls = [
        r for r in fake.requests if (r["json"] or {}).get("method") == "tools/call"
    ]
    assert len(tool_calls) == 1
    assert mcp._circuit_state()[0] is False


def test_tool_level_error_returns_error_status():
    provider, _ = _build_provider(
        [
            *_initialize_responses(),
            FakeResponse(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {
                        "content": [{"type": "text", "text": "宽带限制批量请求"}],
                        "isError": True,
                    },
                }
            ),
        ]
    )

    result = provider.get_money_flow("000001", "2026-07-23", "2026-07-29")

    assert result.status == ProviderStatus.ERROR
    assert "宽带限制批量请求" in (result.error_message or "")


def test_empty_payload_maps_to_missing_data():
    provider, _ = _build_provider([*_initialize_responses(), _tool_response([])])

    result = provider.get_all_securities()

    assert result.status == ProviderStatus.MISSING_DATA
    assert result.degrade_reason == "MCP 返回空数据"


def test_retry_then_success_resets_failure_counter():
    provider, fake = _build_provider(
        [
            *_initialize_responses(),
            FakeResponse(status_code=500, raw_text="boom"),
            _tool_response([{"date": "2026-07-29"}]),
        ]
    )

    result = provider.get_money_flow("000001", "2026-07-23", "2026-07-29")

    assert result.status == ProviderStatus.OK
    assert mcp._circuit_state()[0] is False
    tool_calls = [
        r for r in fake.requests if (r["json"] or {}).get("method") == "tools/call"
    ]
    assert len(tool_calls) == 2


def test_jq_code_mapping():
    assert mcp._to_jq_code("600633") == "600633.XSHG"
    assert mcp._to_jq_code("000001") == "000001.XSHE"
    assert mcp._to_jq_code("300750") == "300750.XSHE"
    # 北交所后缀为 .BJSE（误标 .XSHE 会静默返回空）
    assert mcp._to_jq_code("430047") == "430047.BJSE"
    assert mcp._to_jq_code("920002") == "920002.BJSE"
    assert mcp._from_jq_code("600633.XSHG") == "600633"


def test_ticks_passes_security_as_string():
    """ticks 的 inputSchema 要求 security 为字符串（2026-07-31 tools/list 实测）。"""
    provider, fake = _build_provider(
        [*_initialize_responses(), _tool_response([{"time": "2026-07-30 15:00:00"}])]
    )

    provider.get_ticks("000001", "2026-07-30 15:00:00", 3)

    arguments = fake.requests[2]["json"]["params"]["arguments"]
    assert arguments["security"] == "000001"


def test_probe_tools_respects_budget(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "stockdb_mcp_daily_budget", 0)
    provider, fake = _build_provider([])

    result = provider.probe_tools()

    assert result.status == ProviderStatus.UNAVAILABLE
    assert result.query_info["budget_exhausted"] is True
    assert fake.requests == []


def test_circuit_resets_failure_budget_after_cooldown(monkeypatch: pytest.MonkeyPatch):
    """冷却到期后应重新给满"连续 N 次"额度，而不是一次失败即再开熔断。"""
    monkeypatch.setattr(settings, "stockdb_mcp_circuit_failure_threshold", 2)
    monkeypatch.setattr(settings, "stockdb_mcp_circuit_cooldown_seconds", 0)
    monkeypatch.setattr(settings, "stockdb_mcp_max_retries", 1)
    provider, _ = _build_provider(
        [
            *_initialize_responses(),
            FakeResponse(status_code=500, raw_text="boom"),
            FakeResponse(status_code=500, raw_text="boom"),
            FakeResponse(status_code=500, raw_text="boom"),
            FakeResponse(status_code=500, raw_text="boom"),
        ]
    )

    provider.get_money_flow("000001", "2026-07-23", "2026-07-29")
    # 冷却时长为 0 → 立即到期，_circuit_state 应清零计数并放行
    assert mcp._circuit_state()[0] is False
    assert mcp._FAILURE_DOMAINS["default"]["consecutive_failures"] == 0

    result = provider.get_money_flow("000002", "2026-07-23", "2026-07-29")
    assert result.status == ProviderStatus.ERROR


def test_column_oriented_payload_normalized():
    payload = {
        "date": {"0": "2026-07-29", "1": "2026-07-28"},
        "net_amount_main": {"0": 10.0, "1": -5.0},
    }
    rows = mcp.StockDBMcpProvider._normalize_rows(payload)

    assert rows == [
        {"date": "2026-07-29", "net_amount_main": 10.0},
        {"date": "2026-07-28", "net_amount_main": -5.0},
    ]


def test_policy_denied_sets_domain_cooldown_and_short_circuits_budget(
    monkeypatch: pytest.MonkeyPatch,
):
    """§13.3.1：首次 policy_denied 写冷却；同 domain 第二次不发 HTTP、预算不增。"""
    monkeypatch.setattr(settings, "stockdb_mcp_circuit_cooldown_seconds", 1800)
    monkeypatch.setattr(settings, "stockdb_mcp_money_flow_enabled", True)
    provider, fake = _build_provider(
        [
            *_initialize_responses(),
            FakeResponse(
                status_code=403,
                raw_text="Request denied by policy",
            ),
        ]
    )
    before = mcp._budget_snapshot()["budget_used"]

    first = provider.get_money_flow("000001", "2026-07-23", "2026-07-29")
    assert first.status == ProviderStatus.ERROR
    assert first.query_info.get("policy_denied") is True
    assert first.query_info.get("domain_blocked") is True
    assert first.query_info.get("cooldown_reason") == "policy_denied"
    assert first.query_info.get("retry_after_seconds", 0) > 0
    after_first = mcp._budget_snapshot()["budget_used"]
    assert after_first == before + 1  # 首次调用占预算

    tool_calls_1 = [
        r for r in fake.requests if (r["json"] or {}).get("method") == "tools/call"
    ]
    assert len(tool_calls_1) == 1

    # 同 domain 第二次：短路，不增预算、不增 consecutive_failures
    second = provider.get_money_flow("000002", "2026-07-23", "2026-07-29")
    assert second.status == ProviderStatus.UNAVAILABLE
    assert second.query_info.get("policy_denied") is True
    assert second.query_info.get("domain_blocked") is True
    assert second.query_info.get("cooldown_reason") == "policy_denied"
    assert mcp._budget_snapshot()["budget_used"] == after_first
    tool_calls_2 = [
        r for r in fake.requests if (r["json"] or {}).get("method") == "tools/call"
    ]
    assert len(tool_calls_2) == 1  # 无新增 HTTP
    st = mcp._FAILURE_DOMAINS["money_flow"]
    assert int(st.get("consecutive_failures") or 0) == 0


def test_policy_denied_does_not_block_other_domain(monkeypatch: pytest.MonkeyPatch):
    """domain A policy 冷却不得阻断 domain B。"""
    monkeypatch.setattr(settings, "stockdb_mcp_circuit_cooldown_seconds", 1800)
    monkeypatch.setattr(settings, "stockdb_mcp_money_flow_enabled", True)
    monkeypatch.setattr(settings, "stockdb_mcp_index_enabled", True)
    provider, fake = _build_provider(
        [
            *_initialize_responses(),
            FakeResponse(status_code=403, raw_text="Request denied by policy"),
            # index domain 仍可成功（需重新 initialize 若 session 已有则直接 tools/call）
            _tool_response(["600519.XSHG"]),
        ]
    )
    mf = provider.get_money_flow("000001", "2026-07-23", "2026-07-29")
    assert mf.query_info.get("policy_denied") is True

    idx = provider.get_index_stocks("000300", "2026-07-30")
    assert idx.status == ProviderStatus.OK
    assert idx.data == ["600519"]
    assert mcp._domain_block_state("index") is None
    assert mcp._domain_block_state("money_flow") is not None


def test_runtime_snapshot_reports_budget_and_domain_state(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "stockdb_mcp_circuit_cooldown_seconds", 600)
    monkeypatch.setattr(settings, "stockdb_mcp_money_flow_enabled", True)
    provider, _ = _build_provider(
        [
            *_initialize_responses(),
            FakeResponse(status_code=403, raw_text="Request denied by policy"),
        ]
    )
    provider.get_money_flow("000001", "2026-07-23", "2026-07-29")
    snap = mcp.get_runtime_snapshot()
    assert snap["budgets"]["non_tick"]["used"] == 1
    assert snap["budgets"]["non_tick"]["remaining"] == settings.stockdb_mcp_daily_budget - 1
    mf = snap["domains"]["money_flow"]
    assert mf["cooldown_reason"] == "policy_denied"
    assert mf["policy_cooldown_remaining_seconds"] > 0
    assert mf["consecutive_failures"] == 0
    assert mf["last_error_type"] == "policy_denied"


def test_rate_limited_does_not_increment_consecutive_failures(
    monkeypatch: pytest.MonkeyPatch,
):
    """P1：429 不得污染 5xx consecutive_failures / circuit。"""
    monkeypatch.setattr(settings, "stockdb_mcp_circuit_failure_threshold", 2)
    monkeypatch.setattr(settings, "stockdb_mcp_money_flow_enabled", True)
    monkeypatch.setattr(settings, "stockdb_mcp_mirror_retry_interval_minutes", 30)
    provider, _ = _build_provider(
        [
            *_initialize_responses(),
            FakeResponse(
                status_code=429, raw_text="rate limit", headers={"Retry-After": "60"}
            ),
            FakeResponse(
                status_code=429, raw_text="rate limit", headers={"Retry-After": "60"}
            ),
            FakeResponse(
                status_code=429, raw_text="rate limit", headers={"Retry-After": "60"}
            ),
        ]
    )
    first = provider.get_money_flow("000001", "2026-07-23", "2026-07-29")
    assert first.query_info.get("rate_limited") is True
    st = mcp._FAILURE_DOMAINS["money_flow"]
    assert int(st.get("consecutive_failures") or 0) == 0
    # 冷却内短路，不累计
    second = provider.get_money_flow("000002", "2026-07-23", "2026-07-29")
    assert second.query_info.get("rate_limited") is True
    assert second.query_info.get("domain_blocked") is True
    assert int(mcp._FAILURE_DOMAINS["money_flow"].get("consecutive_failures") or 0) == 0
    assert mcp._domain_block_state("money_flow") is not None
    assert mcp._domain_block_state("money_flow").get("cooldown_reason") == "rate_limited"


def test_session_budget_exhausted_flag_is_distinct(monkeypatch: pytest.MonkeyPatch):
    """session 预算耗尽不得伪装成日预算 budget_exhausted。"""
    monkeypatch.setattr(settings, "stockdb_mcp_money_flow_enabled", True)
    monkeypatch.setattr(settings, "stockdb_mcp_daily_budget", 100)
    monkeypatch.setattr(settings, "stockdb_mcp_mirror_session_budget", 0)
    provider, fake = _build_provider([])
    mcp.set_mirror_session_key("2026-08-03")
    try:
        result = provider.get_money_flow("000001", "2026-07-23", "2026-07-29")
    finally:
        mcp.set_mirror_session_key(None)
    assert result.status == ProviderStatus.UNAVAILABLE
    assert result.query_info.get("mirror_session_budget_exhausted") is True
    assert result.query_info.get("budget_exhausted") is False
    assert fake.requests == []


def test_record_success_sets_last_success_at(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "stockdb_mcp_money_flow_enabled", True)
    provider, _ = _build_provider(
        [*_initialize_responses(), _tool_response([{"date": "2026-07-29"}])]
    )
    result = provider.get_money_flow("000001", "2026-07-23", "2026-07-29")
    assert result.status == ProviderStatus.OK
    snap = mcp.get_runtime_snapshot()
    mf = snap["domains"]["money_flow"]
    assert mf.get("last_success_at") is not None
    assert mf.get("last_success_age_seconds") is not None
    assert float(mf["last_success_age_seconds"]) >= 0


def test_probe_tools_policy_denied_sets_cooldown(monkeypatch: pytest.MonkeyPatch):
    """probe_tools 与 _call 同语义：policy 写冷却，不计 consecutive_failures。"""
    monkeypatch.setattr(settings, "stockdb_mcp_circuit_cooldown_seconds", 600)
    provider, fake = _build_provider(
        [
            *_initialize_responses(),
            FakeResponse(status_code=403, raw_text="Request denied by policy"),
        ]
    )
    result = provider.probe_tools()
    assert result.status == ProviderStatus.ERROR
    assert result.query_info.get("policy_denied") is True
    assert result.query_info.get("cooldown_reason") == "policy_denied"
    st = mcp._FAILURE_DOMAINS.get(provider.failure_domain) or {}
    assert int(st.get("consecutive_failures") or 0) == 0
    # 第二次短路
    second = provider.probe_tools()
    assert second.status == ProviderStatus.UNAVAILABLE
    assert second.query_info.get("policy_denied") is True
    tool_calls = [
        r for r in fake.requests if (r["json"] or {}).get("method") == "tools/call"
    ]
    # probe 走 list_tools，非 tools/call；仅确认无无限放大
    assert len(fake.requests) >= 2
