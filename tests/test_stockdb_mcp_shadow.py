"""StockDB MCP 影子评估 / 验收 verdict / 时段护栏测试（离线）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from app.core.config import settings
from app.services.data import stockdb_mcp_shadow_service as shadow
from app.services.stockdb_mcp_mirror_service import in_trading_window

from app.services.data.provider_base import ProviderResult, ProviderStatus


def _pr(status: ProviderStatus, data: Any = None) -> ProviderResult:
    return ProviderResult(status=status, data=data, query_info={})


class _ProbeFakeProvider:
    """探测矩阵专用假 provider：money_flow 可注入，其余一律 UNAVAILABLE。"""

    def __init__(self, money_flow_result: ProviderResult) -> None:
        self._money_flow_result = money_flow_result

    def get_money_flow(self, *a, **k):
        return self._money_flow_result

    def __getattr__(self, name):
        if name.startswith("get_"):
            return lambda *a, **k: _pr(ProviderStatus.UNAVAILABLE)
        raise AttributeError(name)


def test_probe_money_flow_requires_target_date_freshness(
    monkeypatch: pytest.MonkeyPatch,
):
    """S3 回归：区间查询只返回历史行不算成功，必须拿到目标交易日行。"""
    monkeypatch.setattr(
        shadow.StockDBMcpShadowService,
        "_persist_probe",
        staticmethod(lambda d, p: p),
    )
    stale = _pr(
        ProviderStatus.OK,
        [{"date": "2026-07-25", "net_amount_main": 1.0}],
    )
    service = shadow.StockDBMcpShadowService(provider=_ProbeFakeProvider(stale))
    payload = service.probe_candidate_tools("2026-07-30")
    entry = payload["probes"]["money_flow"]
    assert entry["fresh"] is False
    assert entry["ok"] is False
    assert "陈旧" in entry["reason"]
    assert payload["ok_count"] == 0

    fresh = _pr(
        ProviderStatus.OK,
        [
            {"date": "2026-07-25", "net_amount_main": 1.0},
            {"date": "2026-07-30", "net_amount_main": 2.0},
        ],
    )
    service = shadow.StockDBMcpShadowService(provider=_ProbeFakeProvider(fresh))
    payload = service.probe_candidate_tools("2026-07-30")
    entry = payload["probes"]["money_flow"]
    assert entry["fresh"] is True
    assert entry["ok"] is True
    assert entry["latest_date"] == "2026-07-30"


def test_valuation_sample_excludes_mcp_filled_symbols(
    monkeypatch: pytest.MonkeyPatch,
):
    """S1 回归：抽样排除 MCP 补写行，避免 MCP 与自身比对得到虚假低差异。"""

    class _Rows:
        def __init__(self, rows):
            self._rows = rows

        def mappings(self):
            return self

        def all(self):
            return self._rows

    class _Db:
        def execute(self, clause, *a, **k):
            sql = str(clause)
            if "GROUP BY source" in sql:
                return _Rows([{"source": "xueqiu_screener", "n": 2, "ps_rows": 2}])
            return _Rows(
                [
                    {"symbol": "000001", "ps_ttm": 1.5},  # MCP 补写 → 应排除
                    {"symbol": "600519", "ps_ttm": 9.0},
                ]
            )

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(shadow, "SessionLocal", _Db)
    monkeypatch.setattr(
        shadow.StockDBMcpShadowService,
        "_mcp_filled_ps_ttm_symbols",
        staticmethod(lambda d: {"000001"}),
    )
    monkeypatch.setattr(
        shadow.StockDBMcpShadowService,
        "_valuation_fill_history",
        staticmethod(lambda max_days=5: {"days_observed": 0}),
    )
    monkeypatch.setattr(
        shadow.StockDBMcpShadowService,
        "_persist_valuation_diff",
        staticmethod(lambda d, p: None),
    )
    monkeypatch.setattr(
        shadow.StockDBMcpShadowService,
        "_valuation_diff_history",
        staticmethod(lambda max_days=5: []),
    )

    sampled_symbols: list[list[str]] = []

    class _Provider:
        def get_valuation_fundamentals(self, symbols, trade_date):
            sampled_symbols.append(list(symbols))
            return _pr(
                ProviderStatus.OK,
                [{"symbol": "600519", "ps_ratio": 9.1}],
            )

    service = shadow.StockDBMcpShadowService(provider=_Provider())
    payload = service.compare_valuation_with_xueqiu("2026-07-30", sample_online=True)

    assert sampled_symbols == [["600519"]]  # 000001 被排除
    diff = payload["sample_value_diff"]
    assert diff["status"] == "ok"
    assert diff["compared"] == 1


def test_verdict_valuation_requires_five_days_of_value_diff(
    monkeypatch: pytest.MonkeyPatch,
):
    """S1 回归：估值择优需 5 日值级比对证据，不足记 risk。"""
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)
    base = {"probe_history": [], "mirror_coverage": {}}

    short = dict(
        base,
        valuation_diff={
            "by_source": {},
            "value_diff_history": [
                {"status": "ok", "compared": 10, "mean_abs_rel_diff": 0.01}
            ]
            * 3,
        },
    )
    verdict = shadow.StockDBMcpShadowService._build_verdict(short)
    assert any("3/5" in r for r in verdict["risks"])

    full = dict(
        base,
        valuation_diff={
            "by_source": {},
            "value_diff_history": [
                {"status": "ok", "compared": 10, "mean_abs_rel_diff": 0.01}
            ]
            * 5,
        },
    )
    verdict = shadow.StockDBMcpShadowService._build_verdict(full)
    assert any("估值值级比对" in p and "5 日达标" in p for p in verdict["passes"])


class _FakeCache:
    def __init__(self) -> None:
        self.store: dict[str, Any] = {}

    def get_static(self, key: str, ttl: int):
        return self.store.get(key)

    def put_static(self, key: str, value: Any) -> None:
        self.store[key] = value


def test_valuation_diff_persist_keeps_best_of_day(monkeypatch: pytest.MonkeyPatch):
    """T1 回归：后一轮失败/空样本不得覆盖当日先前成功的值级比对结果。"""
    import app.services.data.cache as cache_mod

    fake = _FakeCache()
    monkeypatch.setattr(cache_mod, "get_market_cache", lambda: fake)

    good = {"status": "ok", "compared": 15, "mean_abs_rel_diff": 0.01}
    shadow.StockDBMcpShadowService._persist_valuation_diff("2026-07-30", good)
    bad = {"status": "no_local_sample"}
    shadow.StockDBMcpShadowService._persist_valuation_diff("2026-07-30", bad)

    kept = fake.store["stockdb_mcp_valuation_diff:2026-07-30"]
    assert kept["status"] == "ok"
    assert kept["compared"] == 15

    better = {"status": "ok", "compared": 20, "mean_abs_rel_diff": 0.02}
    shadow.StockDBMcpShadowService._persist_valuation_diff("2026-07-30", better)
    assert fake.store["stockdb_mcp_valuation_diff:2026-07-30"]["compared"] == 20


def test_legacy_probe_entry_without_fresh_is_rejected():
    """T3 回归：S3 之前的旧缓存 money_flow ok（无 fresh 证据）读取时按失败处理。"""
    legacy = _probe_entry(money_flow=True, all_securities=True)
    assert "fresh" not in legacy["probes"]["money_flow"]

    sanitized = shadow.StockDBMcpShadowService._sanitize_probe_entry(legacy)

    assert sanitized["probes"]["money_flow"]["ok"] is False
    assert "新鲜度证据" in sanitized["probes"]["money_flow"]["reason"]
    assert sanitized["ok_count"] == legacy["ok_count"] - 1

    # 新版记录（带 fresh）不受影响
    modern = _probe_entry(money_flow=True)
    modern["probes"]["money_flow"]["fresh"] = True
    assert (
        shadow.StockDBMcpShadowService._sanitize_probe_entry(modern)["probes"][
            "money_flow"
        ]["ok"]
        is True
    )


def _probe_entry(**ok_flags: bool) -> dict[str, Any]:
    probes = {name: {"ok": False} for name in shadow.CANDIDATE_TOOLS}
    for name, ok in ok_flags.items():
        probes[name] = {"ok": ok}
    ok_count = sum(
        1
        for name, entry in probes.items()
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


def test_verdict_phase0_is_trend_only_not_blocker(monkeypatch: pytest.MonkeyPatch):
    """§13.3.4：Phase 0 五日证据不再作为生产开关阻断项。"""
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)

    verdict = shadow.StockDBMcpShadowService._build_verdict(
        {
            "probe_history": [_probe_entry(money_flow=True)] * 2,
            "mirror_coverage": {},
            "upstream_status": "ok",
        }
    )

    assert not any("Phase 0" in str(b) for b in verdict["blockers"])
    assert any("Phase 0" in str(r) for r in verdict["risks"])


def test_verdict_policy_denied_and_upstream_blocked(monkeypatch: pytest.MonkeyPatch):
    """API 200 且 upstream_status=blocked 可同时成立；policy 必须进 blockers。"""
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)
    verdict = shadow.StockDBMcpShadowService._build_verdict(
        {
            "probe_history": [],
            "mirror_coverage": {},
            "upstream_status": "blocked",
            "runtime": {
                "domains": {
                    "money_flow": {
                        "cooldown_reason": "policy_denied",
                        "cooldown_remaining_seconds": 1200,
                        "last_error_message": "Request denied by policy",
                    }
                }
            },
            "mirror_scheduler": {
                "state": {
                    "last_summary": {
                        "steps": {
                            "money_flow": {
                                "stop_reason": "policy_denied",
                                "actual_attempted": 1,
                                "pending_count": 100,
                            }
                        }
                    }
                }
            },
        }
    )
    assert any("upstream_status=blocked" in b for b in verdict["blockers"])
    assert any("policy_denied" in b for b in verdict["blockers"])


def test_derive_upstream_status_blocked_on_policy(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)
    status = shadow.StockDBMcpShadowService._derive_upstream_status(
        {
            "runtime": {
                "domains": {
                    "tick": {
                        "cooldown_reason": "policy_denied",
                        "cooldown_remaining_seconds": 100,
                    }
                },
                "budgets": {},
            },
            "mirror_scheduler": {"state": {}},
            "probe_history": [],
        }
    )
    assert status == "blocked"


def test_derive_upstream_status_unknown_without_evidence(
    monkeypatch: pytest.MonkeyPatch,
):
    """新进程无 domains/summary/probe 证据时必须 unknown，不得误判 ok。"""
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)
    status = shadow.StockDBMcpShadowService._derive_upstream_status(
        {
            "runtime": {"domains": {}, "budgets": {}},
            "mirror_scheduler": {"state": {}},
            "probe_history": [],
        }
    )
    assert status == "unknown"


def test_derive_upstream_status_ok_with_fresh_success_summary(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)
    from datetime import datetime
    from zoneinfo import ZoneInfo

    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    status = shadow.StockDBMcpShadowService._derive_upstream_status(
        {
            "runtime": {"domains": {}, "budgets": {}},
            "mirror_scheduler": {
                "state": {
                    "last_summary": {
                        "finished_at": now.isoformat(timespec="seconds"),
                        "mirror_session_key": None,
                        "steps": {
                            "index": {
                                "status": "ok",
                                "retryable": False,
                                "actual_attempted": 3,
                            }
                        },
                    }
                }
            },
            "probe_history": [],
        }
    )
    assert status == "ok"


def test_derive_upstream_status_rejects_zero_attempt_summary(
    monkeypatch: pytest.MonkeyPatch,
):
    """status=ok 但 actual_attempted=0 不得判 ok。"""
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)
    from datetime import datetime
    from zoneinfo import ZoneInfo

    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    status = shadow.StockDBMcpShadowService._derive_upstream_status(
        {
            "runtime": {"domains": {}, "budgets": {}},
            "mirror_scheduler": {
                "state": {
                    "last_summary": {
                        "finished_at": now.isoformat(timespec="seconds"),
                        "steps": {
                            "index": {
                                "status": "ok",
                                "actual_attempted": 0,
                            }
                        },
                    }
                }
            },
            "probe_history": [],
        }
    )
    assert status == "unknown"


def test_derive_upstream_status_rejects_budget_without_success(
    monkeypatch: pytest.MonkeyPatch,
):
    """预算 used>0 + 干净 domain 不得反推 ok（无 last_success_at）。"""
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)
    status = shadow.StockDBMcpShadowService._derive_upstream_status(
        {
            "runtime": {
                "domains": {
                    "money_flow": {
                        "last_error_type": None,
                        "cooldown_reason": None,
                        "last_success_at": None,
                        "last_success_age_seconds": None,
                    }
                },
                "budgets": {
                    "non_tick": {"used": 1, "total": 5000, "remaining": 4999},
                    "tick": {"used": 0, "total": 2880, "remaining": 2880},
                },
            },
            "mirror_scheduler": {"state": {}},
            "probe_history": [],
        }
    )
    assert status == "unknown"


def test_derive_upstream_status_ok_with_fresh_last_success(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)
    status = shadow.StockDBMcpShadowService._derive_upstream_status(
        {
            "runtime": {
                "domains": {
                    "money_flow": {
                        "last_success_at": "2026-08-04T12:00:00+08:00",
                        "last_success_age_seconds": 60,
                    }
                },
                "budgets": {},
            },
            "mirror_scheduler": {"state": {}},
            "probe_history": [],
        }
    )
    assert status == "ok"


def test_derive_upstream_status_rejects_stale_history_success(
    monkeypatch: pytest.MonkeyPatch,
):
    """陈旧 history 成功不得把当前上游判为 ok。"""
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)
    status = shadow.StockDBMcpShadowService._derive_upstream_status(
        {
            "runtime": {"domains": {}, "budgets": {}},
            "mirror_scheduler": {"state": {}},
            "probe_history": [
                {
                    "trade_date": "2026-07-28",
                    "probed_at": "2026-07-28T22:00:00+08:00",
                    "daily_success_rate": 0.9,
                }
            ],
        }
    )
    assert status == "unknown"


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


def test_verdict_no_money_flow_consumer_gap_when_main_money_flow_enabled(
    monkeypatch: pytest.MonkeyPatch,
):
    """main_money_flow 已 ENABLED 且消费 money_flow_main → 不得产生"无 ENABLED
    消费策略" blocker（旧断言于 2026-08-03 启用 main_money_flow 后过期）。"""
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)

    verdict = shadow.StockDBMcpShadowService._build_verdict(
        {"probe_history": [], "mirror_coverage": {}}
    )

    assert not any("无 ENABLED 消费策略" in b for b in verdict["blockers"])


def test_verdict_flags_money_flow_consumer_gap_when_no_consumer(
    monkeypatch: pytest.MonkeyPatch,
):
    """九轮评审 P2-①：_money_flow_consumer_gap 返回非 None 的正向防线仍须触发
    blocker（上一轮改造只保留反向断言，此分支一度零覆盖）。"""
    gap_msg = "money_flow_main 当前无 ENABLED 消费策略"
    monkeypatch.setattr(
        shadow.StockDBMcpShadowService,
        "_money_flow_consumer_gap",
        staticmethod(lambda: gap_msg),
    )

    verdict = shadow.StockDBMcpShadowService._build_verdict(
        {"probe_history": [], "mirror_coverage": {}}
    )

    assert any(gap_msg in b for b in verdict["blockers"])


def test_verdict_notes_disabled_switch_as_risk(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", False)

    verdict = shadow.StockDBMcpShadowService._build_verdict(
        {"probe_history": [], "mirror_coverage": {}}
    )

    assert any("stockdb_mcp_enabled=false" in r for r in verdict["risks"])


def test_billboard_daily_pass_requires_akshare_success(
    monkeypatch: pytest.MonkeyPatch,
):
    """R4 回归：AkShare 报错时空集不能让 MCP "覆盖更全"成为假阳性。"""
    service = shadow.StockDBMcpShadowService(provider=object())
    monkeypatch.setattr(
        shadow.StockDBMcpShadowService,
        "_persist_billboard_diff",
        staticmethod(lambda d, p: None),
    )
    monkeypatch.setattr(
        shadow.StockDBMcpShadowService,
        "load_billboard_diff_history",
        staticmethod(lambda max_days=5: []),
    )

    class _Rows:
        def mappings(self):
            return self

        def all(self):
            return [{"symbol": "000001", "sales_depart_name": "某营业部"}]

    class _Db:
        def execute(self, *a, **k):
            return _Rows()

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(shadow, "SessionLocal", _Db)

    import app.services.data.akshare_market_flow_provider as ak_mod

    def _boom(self, d):
        raise TimeoutError("akshare down")

    monkeypatch.setattr(
        ak_mod.MarketFlowProvider, "get_dragon_tiger_standardized", _boom
    )

    result = service.compare_billboard_with_akshare("2026-07-30")

    assert result["mcp_symbols"] == 1
    assert result["akshare_status"].startswith("error")
    assert result["daily_pass"] is False
    assert result["reversal_candidate"] is False


def test_billboard_reversal_requires_five_days_of_evidence(
    monkeypatch: pytest.MonkeyPatch,
):
    """R4 回归：单日达标不给反转资格，需 5 日证据；verdict 提示进度。"""
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)

    single_day = {
        "mcp_symbols": 50,
        "daily_pass": True,
        "reversal_candidate": False,
        "evidence": {"required_days": 5, "days_observed": 1, "pass_days": 1},
    }
    verdict = shadow.StockDBMcpShadowService._build_verdict(
        {
            "probe_history": [],
            "mirror_coverage": {},
            "billboard_diff": single_day,
        }
    )
    assert any("1/5" in r for r in verdict["risks"])
    assert not any("反转主源候选资格" in p for p in verdict["passes"])

    five_days = dict(single_day, reversal_candidate=True)
    verdict = shadow.StockDBMcpShadowService._build_verdict(
        {
            "probe_history": [],
            "mirror_coverage": {},
            "billboard_diff": five_days,
        }
    )
    assert any("连续 5 个交易日" in p and "反转主源" in p for p in verdict["passes"])


def test_compare_billboard_persists_daily_evidence(monkeypatch: pytest.MonkeyPatch):
    """R4：比对结果按日落缓存，reversal_candidate 由 5 日历史推导。"""
    service = shadow.StockDBMcpShadowService(provider=object())
    persisted: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        shadow.StockDBMcpShadowService,
        "_persist_billboard_diff",
        staticmethod(lambda d, p: persisted.append((d, p))),
    )
    monkeypatch.setattr(
        shadow.StockDBMcpShadowService,
        "load_billboard_diff_history",
        staticmethod(lambda max_days=5: [{"daily_pass": True}] * 5),
    )

    class _Rows:
        def mappings(self):
            return self

        def all(self):
            return [{"symbol": "000001", "sales_depart_name": "某营业部"}]

    class _Db:
        def execute(self, *a, **k):
            return _Rows()

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(shadow, "SessionLocal", _Db)

    class _AkResult:
        status = type("S", (), {"value": "ok"})()
        data = [{"symbol": "000001"}]

    import app.services.data.akshare_market_flow_provider as ak_mod

    monkeypatch.setattr(
        ak_mod.MarketFlowProvider,
        "get_dragon_tiger_standardized",
        lambda self, d: _AkResult(),
    )

    result = service.compare_billboard_with_akshare("2026-07-30")

    assert result["daily_pass"] is True
    assert result["reversal_candidate"] is True
    assert result["evidence"]["pass_days"] == 5
    assert persisted and persisted[0][0] == "2026-07-30"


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
        "billboard_prefer_mirror",
        "valuation",
        "index",
        "st_check",
        "industry_diag",
        "tick",
    }
