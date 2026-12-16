"""gmtrade_bridge ↔ StockDB 载荷解码回归测试。

覆盖 2026-09-16 事故的两个根因：

1. StockDB.exe HTTP 接口**默认返回 MessagePack**，bridge 按 JSON 解析导致全量 502；
   修复后固定请求 `json=1`，并保留 MessagePack 兜底解析。
2. bridge 进程的全局 urllib opener 在系统代理开启时被固化，loopback 请求被转发到
   已停止的代理端口（127.0.0.1:7890），表现为 502/503；修复后 StockDB 走显式禁用
   代理的独立 opener。

夹具 `tests/fixtures/stockdb_payload_samples.json` 由
`gmtrade_bridge/scripts/capture_stockdb_fixtures.py` 从真实 StockDB 抓取。
"""

from __future__ import annotations

import http.server
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from fastapi import HTTPException

from gmtrade_bridge import main as bridge_main
from gmtrade_bridge import stockdb_codec

FIXTURE_PATH = (
    Path(__file__).resolve().parent / "fixtures" / "stockdb_payload_samples.json"
)


@pytest.fixture(scope="module")
def samples() -> dict[str, dict]:
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    return {item["name"]: item for item in payload["samples"]}


def _body(sample: dict) -> bytes:
    return bytes.fromhex(sample["body_hex"])


def _assert_value_matches(actual: object, expected: object) -> None:
    if isinstance(expected, float):
        assert isinstance(actual, (int, float))
        assert actual == pytest.approx(expected)
    else:
        assert actual == expected


# --------------------------------------------------------------------- 解码器


def test_msgpack_sample_decodes_to_expected_row(samples: dict[str, dict]) -> None:
    decoded = stockdb_codec.loads(_body(samples["daily_bars_one_day_msgpack"]))

    assert isinstance(decoded, list) and len(decoded) == 1
    row = decoded[0]
    assert row["date"] == 20260710
    assert row["code"] == "600633"
    assert row["name"] == "浙数文化"
    # 高低价关系与 JSON 主路径一致，证明 float64（CB）解码正确。
    assert row["low"] <= row["open"] <= row["high"]
    assert row["low"] <= row["close"] <= row["high"]


def test_msgpack_and_json_samples_agree(samples: dict[str, dict]) -> None:
    msgpack_rows = stockdb_codec.loads(_body(samples["daily_bars_one_day_msgpack"]))
    json_rows = json.loads(_body(samples["daily_bars_one_day_json"]).decode("utf-8-sig"))

    assert len(msgpack_rows) == len(json_rows) == 1
    msgpack_row = msgpack_rows[0]
    json_row = json_rows[0]
    assert set(msgpack_row) == set(json_row)
    assert len(msgpack_row) == 21
    for key, expected in json_row.items():
        _assert_value_matches(msgpack_row[key], expected)


def test_msgpack_adjust_factors_sample(samples: dict[str, dict]) -> None:
    """`复权` 表返回 [key, map] 对的形态，需被 pairs 提取器识别。"""
    decoded = stockdb_codec.loads(_body(samples["adjust_factors_msgpack"]))

    pairs = bridge_main._extract_stockdb_pairs(decoded)
    assert len(pairs) == 1
    key, value = pairs[0]
    assert key == "复权:600633:20260612"
    assert value["div"] == pytest.approx(0.17)
    assert value["mult"] == pytest.approx(1.016)


def test_codec_supports_scalar_container_matrix() -> None:
    """覆盖 StockDB 之外的编码分支：bin / ext / 定长整数 / map16。"""
    assert stockdb_codec.loads(bytes.fromhex("C0")) is None
    assert stockdb_codec.loads(bytes.fromhex("C3")) is True
    assert stockdb_codec.loads(bytes.fromhex("FF")) == -1
    assert stockdb_codec.loads(bytes.fromhex("CF" + "00" * 7 + "01")) == 1
    assert stockdb_codec.loads(bytes.fromhex("CA3F800000")) == pytest.approx(1.0)
    assert stockdb_codec.loads(bytes.fromhex("D903616263")) == "abc"
    assert stockdb_codec.loads(bytes.fromhex("C403616263")) == b"abc"
    ext = stockdb_codec.loads(bytes.fromhex("D40141"))
    assert isinstance(ext, stockdb_codec.ExtType)
    assert (ext.code, ext.data) == (1, b"A")


def test_msgpack_truncated_payload_reports_offset() -> None:
    truncated = bytes.fromhex("91DE0015A464617465")

    with pytest.raises(stockdb_codec.StockDbCodecError) as excinfo:
        stockdb_codec.loads(truncated)

    assert "truncated" in str(excinfo.value)


# ------------------------------------------------------------- 载荷分派（bridge）


def test_decode_dispatches_msgpack_by_content_type(samples: dict[str, dict]) -> None:
    decoded = bridge_main._decode_stockdb_payload(
        _body(samples["daily_bars_one_day_msgpack"]),
        content_type="application/x-msgpack",
    )

    assert decoded[0]["code"] == "600633"


def test_decode_dispatches_json_by_content_type(samples: dict[str, dict]) -> None:
    decoded = bridge_main._decode_stockdb_payload(
        _body(samples["daily_bars_one_day_json"]),
        content_type="application/json; charset=utf-8",
    )

    assert decoded[0]["code"] == "600633"


def test_decode_falls_back_to_msgpack_when_content_type_lies(
    samples: dict[str, dict],
) -> None:
    """上游标错 Content-Type（或又改回 msgpack 默认）时仍要能解出数据。"""
    decoded = bridge_main._decode_stockdb_payload(
        _body(samples["daily_bars_one_day_msgpack"]),
        content_type="application/json; charset=utf-8",
    )

    assert decoded[0]["code"] == "600633"


def test_decode_falls_back_to_json_when_msgpack_declared(
    samples: dict[str, dict],
) -> None:
    decoded = bridge_main._decode_stockdb_payload(
        _body(samples["daily_bars_one_day_json"]),
        content_type="application/x-msgpack",
    )

    assert decoded[0]["code"] == "600633"


def test_decode_gbk_mojibake_payload_is_502_with_diagnostics() -> None:
    """历史 bug 形态：MessagePack 被按 GBK 强制解码后产生乱码文本。"""
    mojibake = "鈽".encode("gbk")

    with pytest.raises(HTTPException) as excinfo:
        bridge_main._decode_stockdb_payload(mojibake, content_type="text/html")

    assert excinfo.value.status_code == 502
    assert "decode failed" in str(excinfo.value.detail)


def test_decode_garbage_reports_diagnostics() -> None:
    garbage = b"\x99\x88\x77not a payload at all"

    with pytest.raises(HTTPException) as excinfo:
        bridge_main._decode_stockdb_payload(garbage, content_type="text/html")

    assert excinfo.value.status_code == 502
    detail = str(excinfo.value.detail)
    assert "content_type=text/html" in detail
    assert "head_hex=998877" in detail


def test_decode_empty_payload_is_502() -> None:
    with pytest.raises(HTTPException) as excinfo:
        bridge_main._decode_stockdb_payload(b"", content_type="application/json")

    assert excinfo.value.status_code == 502
    assert "empty payload" in str(excinfo.value.detail)


def test_extract_rows_handles_decoded_msgpack(samples: dict[str, dict]) -> None:
    decoded = stockdb_codec.loads(_body(samples["daily_bars_one_day_msgpack"]))

    rows = bridge_main._extract_stockdb_rows(decoded)

    assert len(rows) == 1
    assert str(rows[0]["date"]) == "20260710"


def test_extract_rows_handles_wrapped_dict_shape() -> None:
    """`_extract_stockdb_rows` 仍要兼容包一层的 {items: [...]} 形态。"""
    rows = bridge_main._extract_stockdb_rows({"items": [{"code": "600000"}]})

    assert rows == [{"code": "600000"}]


# ----------------------------------------------------------------- 代理隔离


class _LocalJsonHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 接口
        body = b'[{"code":"600633"}]'
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        return


@pytest.fixture()
def local_stockdb_stub() -> str:
    server = http.server.HTTPServer(("127.0.0.1", 0), _LocalJsonHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/?cmd=vals"
    finally:
        server.shutdown()
        server.server_close()


def _install_dead_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """把环境代理指向一个必然连不上的端口，模拟事故现场。"""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)


def test_default_opener_breaks_loopback_when_proxy_env_present(
    monkeypatch: pytest.MonkeyPatch, local_stockdb_stub: str
) -> None:
    """复现事故机制：默认 opener 会把 loopback 请求发给（已停止的）代理。"""
    _install_dead_proxy_env(monkeypatch)

    with pytest.raises(urllib.error.URLError):
        urllib.request.build_opener().open(local_stockdb_stub, timeout=3)


def test_stockdb_opener_ignores_proxy_environment(
    monkeypatch: pytest.MonkeyPatch, local_stockdb_stub: str
) -> None:
    """修复点：StockDB 专用 opener 在同样的代理环境下仍直连回环。"""
    _install_dead_proxy_env(monkeypatch)
    monkeypatch.setattr(bridge_main, "_STOCKDB_NO_PROXY_OPENER", None)

    opener = bridge_main._stockdb_opener()

    # 显式传入空 ProxyHandler 后，opener 内不得存在任何生效的代理配置。
    for handler in opener.handlers:
        if isinstance(handler, urllib.request.ProxyHandler):
            assert handler.proxies == {}

    with opener.open(local_stockdb_stub, timeout=3) as response:
        assert response.status == 200
        assert b"600633" in response.read()


def test_health_distinguishes_port_from_current_daily_data(monkeypatch):
    from datetime import date
    from urllib.error import URLError

    from app.services.bridge_adapter import STOCKDB_HEALTH_TIMEOUT

    monkeypatch.setattr(
        bridge_main, "_STOCKDB_PROBE_SYMBOLS", [f"60000{i}" for i in range(5)]
    )
    monkeypatch.setattr(bridge_main, "_STOCKDB_FRESHNESS_CACHE", {})
    monkeypatch.setattr(bridge_main, "_STOCKDB_TIMEOUT_SECONDS", 5)
    monkeypatch.setattr(bridge_main, "_stockdb_cst_today", lambda: date(2026, 12, 16))
    seen = []

    def rows(code, start, end, **kw):
        seen.append(kw["timeout_seconds"])
        if code == "600001":
            return []
        if code == "600002":
            raise URLError(TimeoutError("timed out"))
        if code == "600003":
            return [{"date": 20261245}]
        if code == "600004":
            return [{"trade_date": "2026-12-17"}]
        return [{"date": 20261215}, {"trade_date": "2026-12-14"}]

    monkeypatch.setattr(bridge_main, "_stockdb_daily_rows", rows)
    result = bridge_main._stockdb_health_payload(available=True, detail=True)
    assert seen == [5] * 5 and STOCKDB_HEALTH_TIMEOUT > sum(seen)
    assert result["available"] and not result["data_probe_ok"]
    assert (
        result["data_asof_date"] == "20261215" and result["data_probe_error_count"] == 4
    )
    assert [r["status"] for r in result["probe_results"]] == [
        "ok",
        "missing",
        "timeout",
        "invalid_date",
        "invalid_date",
    ]
    assert bridge_main._stockdb_health_payload(available=True, detail=True)[
        "freshness_cache_hit"
    ]
    monkeypatch.setattr(bridge_main, "_STOCKDB_FRESHNESS_CACHE", {})
    monkeypatch.setattr(
        bridge_main, "_stockdb_daily_rows", lambda *a, **kw: [{"date": 20261216}]
    )
    full = bridge_main._stockdb_health_payload(available=True, detail=True)
    assert full["data_probe_ok"] and full["data_probe_error_count"] == 0
    assert full["data_asof_date"] == "20261216"


def test_daily_probe_checks_real_rows_and_does_not_infer_timeouts(monkeypatch, samples):
    from datetime import date

    from app.services.data.stockdb_shadow_service import StockDBShadowService

    actual = stockdb_codec.loads(_body(samples["daily_bars_one_day_msgpack"]))
    monkeypatch.setattr(bridge_main, "_stockdb_cst_today", lambda: date(2026, 7, 10))
    monkeypatch.setattr(bridge_main, "_STOCKDB_PROBE_SYMBOLS", ["600633", "000001"])
    for payload, expected in (
        ({"items": actual}, ["ok", "wrong_symbol"]),
        ({"data": {"rows": []}}, ["missing", "missing"]),
        ({"error": "failure", "items": []}, ["error", "error"]),
        ([None, *actual], ["error", "error"]),
    ):
        monkeypatch.setattr(bridge_main, "_STOCKDB_FRESHNESS_CACHE", {})
        monkeypatch.setattr(
            bridge_main, "_stockdb_get_payload", lambda *a, **kw: payload
        )
        health = bridge_main._stockdb_health_payload(available=True, detail=True)
        assert [item["status"] for item in health["probe_results"]] == expected
        assert not health["data_probe_ok"]
        assert health["data_asof_date"] == ("20260710" if "ok" in expected else None)
        verdict = StockDBShadowService._build_verdict({"health": health})
        assert any("未查全" in msg for msg in verdict["risks"])
        assert not any("全部超时" in msg for msg in verdict["risks"])
        assert not any("新鲜度可接受" in msg for msg in verdict["passes"])
    health["probe_results"] = [{"status": "timeout"}] * 2
    verdict = StockDBShadowService._build_verdict({"health": health})
    assert any("全部超时" in msg for msg in verdict["risks"])
