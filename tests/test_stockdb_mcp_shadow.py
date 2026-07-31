"""StockDB MCP 影子评估 / 验收 verdict / 时段护栏测试（离线）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from app.core.config import settings
from app.services.data import stockdb_mcp_shadow_service as shadow
from app.services.stockdb_mcp_mirror_service import in_trading_window


def _probe_entry(**ok_flags: bool) -> dict[str, Any]:
    probes = {name: {"ok": False} for name in shadow.CANDIDATE_TOOLS}
    for name, ok in ok_flags.items():
        probes[name] = {"ok": ok}
    ok_count = sum(
        1 for name, entry in probes.items()
        if name in shadow.ACCEPTANCE_TOOLS and entry["ok"]
    )
    return {
        "trade_date": "2026-07-30",
        "probes": probes,
        "ok_count": ok_count,
        "daily_success_rate": round(ok_count / len(shadow.ACCEPTANCE_TOOLS), 4),
    }


def test_research_tools_excluded_from_acceptance_denominator():
    """P2 研究类接口不该把 P0/P1 全绿的夜晚拉到验收线以下。"""
    assert set(shadow.RESEARCH_ONLY_TOOLS) == {"ticks", "call_auction", "mtss"}
    assert len(shadow.ACCEPTANCE_TOOLS) == len(shadow.CANDIDATE_TOOLS) - 3
    assert "ticks" not in shadow.ACCEPTANCE_TOOLS

    all_production_ok = _probe_entry(**{name: True for name in shadow.ACCEPTANCE_TOOLS})

    assert all_production_ok["daily_success_rate"] == 1.0


def test_probe_merge_keeps_best_of_night():
    """按日最终成功率：同一交易日多次探测取"成功过即算成功"。"""
    first = _probe_entry(money_flow=True, all_securities=False)
    second = _probe_entry(money_flow=False, all_securities=True)

    merged = shadow.StockDBMcpShadowService._merge_probe(first, second)

    assert merged["probes"]["money_flow"]["ok"] is True
    assert merged["probes"]["all_securities"]["ok"] is True
    assert merged["ok_count"] == 2
    assert merged["probe_attempts"] == 2


def test_verdict_blocks_until_five_days_of_evidence(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)

    verdict = shadow.StockDBMcpShadowService._build_verdict(
        {"probe_history": [_probe_entry(money_flow=True)] * 2, "mirror_coverage": {}}
    )

    assert verdict["status"] == "observe"
    assert any("连续 5 个交易日" in b for b in verdict["blockers"])


def test_verdict_reports_net_improvement_for_zero_availability_dimensions(
    monkeypatch: pytest.MonkeyPatch,
):
    """资金流/指数维度现有源可用率为 0，任何 >0 成功率都是净改善。"""
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)
    history = [_probe_entry(money_flow=True, index_weights=True)] * 5

    verdict = shadow.StockDBMcpShadowService._build_verdict(
        {"probe_history": history, "mirror_coverage": {}}
    )

    assert verdict["net_improvement"]["money_flow"]["net_improvement"] is True
    assert verdict["net_improvement"]["money_flow"]["ok_days"] == 5
    assert verdict["net_improvement"]["index_stocks"]["net_improvement"] is False
    assert any("净改善" in p for p in verdict["passes"])


def test_verdict_flags_money_flow_consumer_gap(monkeypatch: pytest.MonkeyPatch):
    """northbound_flow 已退役 → money_flow_main 无 ENABLED 消费方，必须显式阻塞。"""
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)

    verdict = shadow.StockDBMcpShadowService._build_verdict(
        {"probe_history": [], "mirror_coverage": {}}
    )

    assert any("无 ENABLED 消费策略" in b for b in verdict["blockers"])


def test_verdict_notes_disabled_switch_as_risk(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", False)

    verdict = shadow.StockDBMcpShadowService._build_verdict(
        {"probe_history": [], "mirror_coverage": {}}
    )

    assert any("stockdb_mcp_enabled=false" in r for r in verdict["risks"])


@pytest.mark.parametrize(
    "moment,expected",
    [
        (datetime(2026, 7, 30, 9, 14), False),
        (datetime(2026, 7, 30, 9, 15), True),
        (datetime(2026, 7, 30, 11, 0), True),
        (datetime(2026, 7, 30, 15, 30), True),
        (datetime(2026, 7, 30, 15, 31), False),
        (datetime(2026, 7, 30, 19, 30), False),
        (datetime(2026, 8, 1, 10, 0), False),  # 周六
    ],
)
def test_trading_window_guard(moment: datetime, expected: bool):
    assert in_trading_window(moment) is expected


def test_enabled_snapshot_exposes_all_guardrails():
    snapshot = shadow.StockDBMcpShadowService().enabled_snapshot()

    assert snapshot["stockdb_mcp_daily_budget"] == settings.stockdb_mcp_daily_budget
    assert "mirror_window" in snapshot
    assert set(snapshot["dimension_switches"]) == {
        "money_flow",
        "listed_date",
        "billboard",
        "valuation",
        "index",
        "st_check",
        "industry_diag",
    }
