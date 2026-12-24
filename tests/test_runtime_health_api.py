"""单元测试：``GET /api/system/runtime-health``（差距报告 §2.1 b/c 自助核查）。

聚合口径：
- dragon_tiger：仅统计**已完成交易日的日级快照**（CST 15:00 那一分钟）中
  ``hunt_signals[*]`` 里 ``strategy_code=dragon_tiger`` 的 `status` /
  `detail.score_method` / `detail.coverage_insufficient`，按唯一标的去重
  （decision_snapshots 同时存日级与分钟级快照，直接累计会把同一标的重复数百次）；
- event score_method：`event_score_snapshots.llm_response.score_method`。

注：FastAPI TestClient 会在独立线程里执行请求，因此这里**不复用** conftest 的
``in_memory_db`` fixture，改为本文件独立建一个 thread-safe 的 in-memory
SQLite engine（``StaticPool`` + ``check_same_thread=False``），并通过
``app.dependency_overrides[get_db]`` 注入到 FastAPI。
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.dependencies import get_db
from app.db.models import Base, DecisionSnapshot, EventScoreSnapshot
from app.main import app

_CST = ZoneInfo("Asia/Shanghai")


def _utcnow():
    return datetime.now(timezone.utc)


def _last_daily_snapshot_time():
    """上一个已完成交易日的日级快照时刻（CST 15:00）转 UTC。

    聚合只认这一分钟的快照，且当日未收盘时不计入，因此取昨天。
    """
    day = datetime.now(_CST).date() - timedelta(days=1)
    return datetime.combine(day, time(15), tzinfo=_CST).astimezone(timezone.utc)


@pytest.fixture()
def db(tmp_path):
    """thread-safe in-memory SQLite，FastAPI TestClient 可跨线程访问。"""
    engine = create_engine(
        "sqlite:///:memory:",
        future=True,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = Session(engine, future=True)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def client(db):
    """把 FastAPI 的 get_db 依赖 override 到当前 engine。"""

    def _override_get_db():
        yield db

    app.dependency_overrides[get_db] = _override_get_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# dragon_tiger 触发分布聚合
# ---------------------------------------------------------------------------


class TestDragonTigerAggregation:
    def test_empty_db_returns_zero_counts(self, db, client):
        resp = client.get("/api/system/runtime-health", params={"days": 7})
        assert resp.status_code == 200
        body = resp.json()
        assert body["dragon_tiger"]["total_evaluations"] == 0
        assert body["dragon_tiger"]["triggered_ratio"] == 0.0
        assert body["dragon_tiger"]["score_method_counts"] == {}
        assert body["event_score_method"]["llm_call_failures"] == {
            "last_failed_scored_at": None,
            "success_events_after": None,
        }

    def test_aggregates_triggered_vs_not_triggered(self, db, client):
        snapshot_time = _last_daily_snapshot_time()
        # 2 triggered (cross_section_pct) + 1 not_triggered (legacy)
        for i, (status, method) in enumerate(
            [
                ("triggered", "cross_section_pct"),
                ("triggered", "cross_section_pct"),
                ("not_triggered", "legacy_no_cross_section"),
            ]
        ):
            db.add(
                DecisionSnapshot(
                    context_type="paper_trading",
                    context_id=1,
                    symbol=f"60000{i}",
                    decision_time=snapshot_time,
                    hunt_signals=[
                        {
                            "strategy_code": "dragon_tiger",
                            "status": status,
                            "score": 0.9 if status == "triggered" else 0.1,
                            "detail": {
                                "score_method": method,
                                "coverage_insufficient": method
                                == "legacy_no_cross_section",
                            },
                        }
                    ],
                    avoid_hits=[],
                    final_action="open" if status == "triggered" else "hold",
                    final_score=0.9 if status == "triggered" else 0.1,
                    reason_summary="",
                    extra={},
                )
            )
        db.commit()

        resp = client.get("/api/system/runtime-health", params={"days": 7})
        assert resp.status_code == 200
        body = resp.json()
        dt = body["dragon_tiger"]
        assert dt["total_evaluations"] == 3
        assert dt["triggered"] == 2
        assert dt["triggered_ratio"] == pytest.approx(2 / 3, rel=1e-3)
        assert dt["score_method_counts"]["cross_section_pct"] == 2
        assert dt["score_method_counts"]["legacy_no_cross_section"] == 1
        assert dt["coverage_insufficient_count"] == 1

    def test_ignores_other_strategies(self, db, client):
        """hunt_signals 包含其它策略不应污染 dragon_tiger 统计。"""
        db.add(
            DecisionSnapshot(
                context_type="paper_trading",
                context_id=1,
                symbol="600000",
                decision_time=_last_daily_snapshot_time(),
                hunt_signals=[
                    {
                        "strategy_code": "opening_auction_continuation",
                        "status": "triggered",
                    },
                    {
                        "strategy_code": "dragon_tiger",
                        "status": "triggered",
                        "detail": {"score_method": "cross_section_pct"},
                    },
                ],
                avoid_hits=[],
                final_action="open",
                final_score=0.8,
                reason_summary="",
                extra={},
            )
        )
        db.commit()

        resp = client.get("/api/system/runtime-health")
        assert resp.json()["dragon_tiger"]["total_evaluations"] == 1
        assert resp.json()["dragon_tiger"]["triggered"] == 1

    def test_window_days_filter(self, db, client):
        """decision_time 落在窗口外不计入。"""
        old = datetime(2020, 1, 1, tzinfo=timezone.utc)
        db.add(
            DecisionSnapshot(
                context_type="paper_trading",
                context_id=1,
                symbol="600000",
                decision_time=old,
                hunt_signals=[
                    {
                        "strategy_code": "dragon_tiger",
                        "status": "triggered",
                        "detail": {"score_method": "cross_section_pct"},
                    }
                ],
                avoid_hits=[],
                final_action="open",
                final_score=0.9,
                reason_summary="",
                extra={},
            )
        )
        db.commit()

        resp = client.get("/api/system/runtime-health", params={"days": 7})
        # 2020 年的数据不在 7 天窗口内
        assert resp.json()["dragon_tiger"]["total_evaluations"] == 0


# ---------------------------------------------------------------------------
# event score_method 分布聚合
# ---------------------------------------------------------------------------


class TestEventScoreMethodAggregation:
    def test_aggregates_all_five_score_methods(self, db, client):
        """覆盖 §2.1 c 落地的 5 种 score_method 枚举值。"""
        now = _utcnow()
        pairs = [
            ("regulatory", "llm"),
            ("regulatory", "llm"),
            ("announcement_positive", "llm_disabled_keyword"),
            ("announcement_positive", "llm_budget_exceeded_keyword"),
            ("announcement_negative", "llm_call_failed_keyword"),
            ("neutral", "keyword_neutral"),
        ]
        for i, (event_type, method) in enumerate(pairs):
            db.add(
                EventScoreSnapshot(
                    context_type="paper_trading",
                    context_id=1,
                    event_fingerprint=f"fp_{i}_{now.timestamp()}",
                    symbol="600000",
                    event_type=event_type,
                    raw_text=f"e{i}",
                    score=0.5,
                    llm_model="x",
                    llm_response={"score_method": method, "method": "keyword"},
                    scored_at=now,
                    frozen=True,
                )
            )
        db.commit()

        resp = client.get("/api/system/runtime-health", params={"days": 7})
        assert resp.status_code == 200
        ev = resp.json()["event_score_method"]
        assert ev["total_events"] == 6
        counts = ev["score_method_counts"]
        assert counts["llm"] == 2
        assert counts["llm_disabled_keyword"] == 1
        assert counts["llm_budget_exceeded_keyword"] == 1
        assert counts["llm_call_failed_keyword"] == 1
        assert counts["keyword_neutral"] == 1
        # llm_ratio = 2/6 ≈ 0.3333
        assert ev["llm_ratio"] == pytest.approx(2 / 6, rel=1e-3)
        # legacy_fallback_ratio = 3/6 = 0.5（disabled + budget + failed）
        assert ev["legacy_fallback_ratio"] == pytest.approx(0.5, rel=1e-3)
        assert ev["event_type_counts"]["regulatory"] == 2
        assert ev["llm_call_failures"]["success_events_after"] == 0
        assert ev["llm_auth"]["last_rejected_at"] is None

    def test_401_recovery_uses_response_time_not_freeze_order(self, db, client):
        now = _utcnow()

        def store(index, method, offset=None, reason=None):
            payload = {"score_method": method}
            if offset is not None:
                payload["llm_auth_observed_at"] = (
                    now + timedelta(seconds=offset)
                ).isoformat()
            if reason:
                payload["llm_failure_reason"] = reason
            db.add(
                EventScoreSnapshot(
                    context_type="paper_trading",
                    context_id=1,
                    event_fingerprint=f"auth_{index}",
                    symbol="600000",
                    event_type="regulatory",
                    raw_text="test",
                    score=0.0,
                    llm_model="test",
                    llm_response=payload,
                    scored_at=now,
                    frozen=True,
                )
            )

        def read_auth():
            db.commit()
            response = client.get("/api/system/runtime-health")
            assert response.status_code == 200
            return response.json()["event_score_method"]["llm_auth"]

        store(0, "llm_call_failed_keyword", -2, "http_401")
        store(1, "llm_call_failed_keyword", -2, "skipped_after_401")
        store(2, "llm", -3)  # 提前请求成功，但后写入。
        store(3, "llm")  # 历史行无响应时点。
        auth = read_auth()
        assert auth["rejected_events"] == auth["skipped_events"] == 1
        assert auth["success_after_rejection"] is False
        store(4, "llm", -1)
        assert read_auth()["success_after_rejection"] is True
        # 认证已恢复与最后一次回退冻结后的成功数是两种证据，严格按响应时间比较。
        store(5, "llm", 0)
        store(6, "llm", 1)
        db.commit()
        ev = client.get("/api/system/runtime-health").json()["event_score_method"]
        assert ev["llm_call_failures"] == {
            "last_failed_scored_at": now.isoformat(),
            "success_events_after": 1,
        }

    def test_missing_score_method_counted_as_unknown(self, db, client):
        """历史 snapshot 如果没写 score_method，应归 unknown 而非抛错。"""
        db.add(
            EventScoreSnapshot(
                context_type="paper_trading",
                context_id=1,
                event_fingerprint="legacy_fp_1",
                symbol="600000",
                event_type="regulatory",
                raw_text="e",
                score=-0.7,
                llm_model="keyword_rule_v1",
                llm_response={"method": "keyword_classification"},  # 无 score_method
                scored_at=_utcnow(),
                frozen=True,
            )
        )
        db.commit()

        resp = client.get("/api/system/runtime-health")
        counts = resp.json()["event_score_method"]["score_method_counts"]
        assert counts.get("unknown") == 1

    def test_llm_response_as_string_json_parses(self, db, client):
        """llm_response 被某些 dialect 存成 str 时仍应能解析。"""
        import json

        db.add(
            EventScoreSnapshot(
                context_type="paper_trading",
                context_id=1,
                event_fingerprint="str_fp_1",
                symbol="600000",
                event_type="regulatory",
                raw_text="e",
                score=-0.9,
                llm_model="gpt",
                llm_response=json.dumps({"score_method": "llm"}),
                scored_at=_utcnow(),
                frozen=True,
            )
        )
        db.commit()

        resp = client.get("/api/system/runtime-health")
        counts = resp.json()["event_score_method"]["score_method_counts"]
        assert counts.get("llm") == 1


# ---------------------------------------------------------------------------
# 窗口参数与 runbook
# ---------------------------------------------------------------------------


class TestEnvelope:
    def test_response_envelope_contains_both_sections_and_runbook(self, db, client):
        resp = client.get("/api/system/runtime-health", params={"days": 14})
        body = resp.json()
        assert body["window_days"] == 14
        assert "window_since_utc" in body
        assert "runbook" in body["dragon_tiger"]
        assert "runbook" in body["event_score_method"]

    def test_days_query_param_bounds(self, client):
        # days=0 应被 fastapi 拒绝（ge=1）
        assert (
            client.get("/api/system/runtime-health", params={"days": 0}).status_code
            == 422
        )
        # days=31 应被拒绝（le=30）
        assert (
            client.get("/api/system/runtime-health", params={"days": 31}).status_code
            == 422
        )


# Skill 检查必须复用实际脚本，不能用“相似实现”替代验收。
def _load_review_tool(skill, name):
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / ".agents/skills"
        / skill
        / "scripts"
        / (name + ".py")
    )
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_ops_all_failed_is_not_pass_and_disabled_does_not_hide_partial():
    mod = _load_review_tool("q-hunter-daily-ops", "check_qh_daily_ops")
    stats = {
        "prefetch_calls": 1,
        "prefetch_symbols": 200,
        "prefetch_hits": 0,
        "budget_seconds": 25,
        "fetch_elapsed_seconds": 0.06,
        "outcome_counts": {"error": 154, "negative_cache": 246},
    }
    manifest = {
        "cycle_duration_seconds": 26.14,
        "partial_evaluation": False,
        "load_shed_applied": False,
        "intraday_load_state": "closed",
        "deadline_ratio": 0.436,
    }
    result = mod.assess_tick_prefetch(stats, manifest)
    assert result["data_availability"] == "unavailable"
    assert not any(v.startswith("pass:") for v in result["verdicts"])
    manifest.update(disabled_data_lanes=["tick_data"], partial_evaluation=True)
    result = mod.assess_tick_prefetch(stats, manifest)
    assert result["invocation"] == "disabled"
    assert result["load_status"] == "degraded"
    assert any(v.startswith("must_handle:") for v in result["verdicts"])
    assert mod.assess_tick_prefetch({}, {})["data_availability"] == "unknown"
    assert mod.assess_tick_prefetch({}, {})["load_status"] == "unknown"


def test_ops_positive_cached_data_and_remote_template_share_logic():
    import ast

    mod = _load_review_tool("q-hunter-daily-ops", "check_qh_daily_ops")
    stats = {
        "prefetch_calls": 1,
        "prefetch_symbols": 3,
        "prefetch_hits": 3,
        "budget_seconds": 25,
        "fetch_elapsed_seconds": 0,
        "outcome_counts": {"cache": 3},
    }
    manifest = {
        "partial_evaluation": False,
        "load_shed_applied": False,
        "intraday_load_state": "closed",
        "cycle_duration_seconds": 1,
    }
    result = mod.assess_tick_prefetch(stats, manifest)
    assert result["data_availability"] == "available"
    assert any(v.startswith("pass:") for v in result["verdicts"])
    tree = ast.parse(mod.build_remote_script(12, 5))
    functions = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name.startswith("assess_")
    ]
    scope = {}
    exec(  # noqa: S102 — 仅编译仓库内真实判断函数，不接收外部输入
        compile(
            ast.Module(body=functions, type_ignores=[]), "actual_remote_helpers", "exec"
        ),
        scope,
    )
    assert scope["assess_tick_prefetch"](stats, manifest) == result
    assert not any(
        "20%" in v or "30%" in v
        for v in mod.assess_minute_bars_cache(
            {"calls": 100, "hits": 40, "misses": 60, "cross_instance_hits": 2},
            {},
            active=False,
        )["verdicts"]
    )


def test_postmarket_counts_entities_not_rows_and_does_not_invent_weak_exit():
    mod = _load_review_tool("q-hunter-postmarket-review", "postmarket_check")
    rows = [
        {
            "id": 1,
            "decision_time": "2026-10-26T01:30:00+00:00",
            "final_action": "exit",
            "detail": {
                "unevaluated_hunt_codes": ["dropped"],
                "dispatch": {"original_final_action": "hold"},
            },
        },
        {
            "id": 2,
            "decision_time": "2026-10-26T01:30:00+00:00",
            "final_action": "hold",
            "detail": {},
        },
        {
            "id": 3,
            "decision_time": "2026-10-26T01:31:00+00:00",
            "final_action": "exit",
            "detail": {
                "unevaluated_hunt_codes": [],
                "aggregate_action": "exit",
                "decision_branch": "no_effective_hunt",
            },
        },
    ]
    result = mod.decision_audit_summary(rows)
    assert result["unique_intraday_ticks"] == 2
    assert result["intraday_decision_rows"] == 3
    assert result["ticks_with_any_unevaluated_ratio"] == 0.5
    assert result["unevaluated_field_states"] == {
        "nonempty": 1,
        "missing": 1,
        "empty": 1,
    }
    assert result["incomplete_weak_exit_candidates"] == []
    assert (
        mod.decision_audit_summary(rows + [rows[0]])["duplicate_or_unidentified_rows"]
        == 1
    )


def test_legacy_generations_not_claimed_as_same_implementation():
    index = _load_review_tool("q-hunter-postmarket-review", "rebuild_postmarket_index")
    check = _load_review_tool("q-hunter-postmarket-review", "postmarket_check")
    assert index._implementation_key({"generation_id": "old"}) is None
    assert not check.implementation_known({"generation_id": "old"})
    known = {
        "generation_id": "new",
        "implementation": {
            "status": "known",
            "behavior_source": {"sha256": "a" * 64},
            "data_source": {"sha256": "b" * 64},
        },
    }
    assert index._implementation_key(known) == "a" * 64 + ":" + "b" * 64
    assert check.implementation_known(known)
    trades = [
        {
            "id": 1,
            "session_id": 5,
            "symbol": "600000",
            "direction": "buy",
            "order_status": "filled",
            "quantity": 100,
            "filled_price": 10,
            "filled_at": "2026-10-20",
            "commission": 5,
        },
        {
            "id": 2,
            "session_id": 5,
            "symbol": "600000",
            "direction": "sell",
            "order_status": "filled",
            "quantity": 100,
            "filled_price": 11,
            "filled_at": "2026-10-21",
            "config_generation": {"generation_id": "old"},
        },
    ]
    lots, _ = index._fifo_lots(trades, {1: {"generation": "old", "score": 0.8}})
    assert lots[0]["config_generation_relation"] == "same"
    assert lots[0]["generation_relation"] == "unknown"
    assert lots[0]["gross_pnl"] == 100
    trades[1]["config_generation"] = known
    lots, _ = index._fifo_lots(
        trades,
        {
            1: {
                "generation": "new",
                "implementation_key": index._implementation_key(known),
                "score": 0.8,
            }
        },
    )
    assert lots[0]["generation_relation"] == "same"


def test_a11_reads_actual_bytes_and_fails_when_frozen_evidence_changes(tmp_path):
    import hashlib

    mod = _load_review_tool("q-hunter-postmarket-review", "postmarket_check")
    source = tmp_path / "20261026-session-5" / "decisions.json"
    source.parent.mkdir()
    source.write_text('{"items": []}')
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    index = {
        "evidence": {"raw_sha256": {"2026-10-26/session-5": {"decisions.json": digest}}}
    }
    assert mod.verify_raw_hashes(index, tmp_path) == {
        "ok": True,
        "checked": 1,
        "errors": [],
    }
    source.write_text('{"items": [{"id": 1}]}')
    assert mod.verify_raw_hashes(index, tmp_path)["ok"] is False
    source.unlink()
    assert mod.verify_raw_hashes(index, tmp_path)["ok"] is False
    assert (
        mod.verify_raw_hashes({"evidence": {"raw_sha256": {}}}, tmp_path)["ok"] is False
    )


def test_ops_inflight_uses_completed_load_and_counts_skipped_inputs_once():
    mod = _load_review_tool("q-hunter-daily-ops", "check_qh_daily_ops")
    cycle = "5:2026-12-16:1030"
    start = "2026-12-16T10:30:02+08:00"
    end = "2026-12-16T10:30:38+08:00"
    raw = {
        "last_intraday_tick_started_at": "2026-12-16T10:31:03+08:00",
        "last_intraday_tick_completed_at": end,
        "candidate_count_after_budget": 200,
        "candidate_budget": 200,
        "tick_data_coordinator": {"cycle_id": cycle},
        "completed_intraday_cycle": {
            "cycle_id": cycle,
            "started_at": start,
            "completed_at": end,
            "disabled_lanes_at_start": [],
            "load": {
                "candidate_budget": 150,
                "candidate_count_after_budget": 2,
                "next_candidate_budget": 200,
                "partial_evaluation": False,
            },
        },
        "candidate_progress": {
            "budget_at_start": 150,
            "evaluated": 2,
            "held_at_start": 1,
            "held_symbols_at_start": ["000001"],
            "deduped_tick_available": {"000001": False},
        },
        "decision_rows_written": 1,
        "decision_rows_deduped": 1,
    }
    probe = {
        "id": cycle,
        "started_at": start,
        "completed_at": end,
        "rows": [
            {
                "symbol": "600000",
                "quality": {"announcement_coverage": {}},
                "tick": {"available": True},
            }
        ],
    }
    view = mod.assess_completed_manifest(raw, 5)
    inputs = mod.assess_cycle_inputs(view, probe)
    assert inputs["status"] == "observed"
    assert inputs["budget_at_start"] == 150 and inputs["next_candidate_budget"] == 200
    worker = {
        "cycle_id": cycle,
        "completed_at": end,
        "duration_seconds": 64.6,
        "busy_slots": ["2026-12-16T10:31"],
        "planned_next_candidate_budget": 200,
        "next_candidate_budget": 150,
    }
    profile = {"sessions": {"5": worker}}
    aligned = mod.assess_completed_manifest(raw, 5, profile)
    assert mod.assess_cycle_inputs(aligned, probe)["next_candidate_budget"] == 150
    assert mod.assess_tick_prefetch({}, aligned)["load_status"] == "degraded"
    worker["completed_at"] = start
    stale = mod.assess_completed_manifest(raw, 5, profile)
    assert stale["worker_profile"] is None and stale["next_candidate_budget"] == 200
    assert inputs["evaluated_count"] == inputs["target_count"] == 2
    assert inputs["decision_rows"] == inputs["nonheld_decision_rows"] == 1
    assert inputs["missing_held_symbols"] == []
    assert inputs["tick_inputs"] == {"available": 1, "unavailable": 1, "unknown": 0}
    assert (
        mod.assess_cycle_inputs(view, {**probe, "rows": []})["status"] == "incomplete"
    )
    assert (
        mod.assess_cycle_inputs(view, {**probe, "id": "5:2026-12-16:1031"})["status"]
        == "unknown"
    )
    raw["candidate_progress"].pop("deduped_tick_available")
    old = mod.assess_cycle_inputs(mod.assess_completed_manifest(raw, 5), probe)
    assert old["missing_held_symbols"] is None
    assert old["tick_inputs"] == {"available": 1, "unavailable": 0, "unknown": 1}
    raw.pop("completed_intraday_cycle")
    assert not mod.assess_completed_manifest(raw, 5)


def test_ops_empty_candidate_cycle_not_reported_as_invocation_failure():
    mod = _load_review_tool("q-hunter-daily-ops", "check_qh_daily_ops")
    result = mod.assess_tick_prefetch(
        {"prefetch_calls": 0, "prefetch_symbols": 0},
        {"candidate_count_after_budget": 0, "partial_evaluation": True},
    )
    assert result["invocation"] == "no_targets"
    assert result["data_availability"] == "not_applicable"
    assert result["load_status"] == "degraded"
    assert not any("预取未调用" in v for v in result["verdicts"])


def test_postmarket_cli_string_path_reaches_hash_audit(monkeypatch, tmp_path, capsys):
    import hashlib
    import json
    import sys

    mod = _load_review_tool("q-hunter-postmarket-review", "postmarket_check")
    source = tmp_path / "decisions.json"
    source.write_text(
        json.dumps({"session_id": 5, "date": "2026-10-26", "total": 0, "items": []})
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "postmarket_check",
            "--date",
            "2026-10-26",
            "--session-id",
            "5",
            "--raw-root",
            str(tmp_path),  # 不将临时样本与本机同日的真实冻结原件混比
            "--decisions-json",
            str(source),
        ],
    )
    monkeypatch.setattr(
        mod,
        "get_json",
        lambda base, path, **kwargs: {"status": "ok"} if path == "/health" else {},
    )
    assert mod.main() in (0, 1)  # 空结构可FAIL，但CLI必须完整执行而非类型异常
    output = capsys.readouterr().out
    assert "A9x" in output
    assert hashlib.sha256(source.read_bytes()).hexdigest() in output


def test_ops_historical_source_error_never_blocks_current_service():
    import ast

    mod = _load_review_tool("q-hunter-daily-ops", "check_qh_daily_ops")
    snapshot = {
        "last_errors": {"tick": "RemoteDisconnected: ConnectionReset RST"},
        "counters": {"tick": {"http_error": 154}},
    }
    manifest = {"last_intraday_tick_completed_at": "2026-10-26T06:59:45+00:00"}
    result = mod.assess_source_error_history(snapshot, manifest)
    assert result["must_handle"] == []
    assert result["current_failure_proven"] is False
    assert result["connection_reset_recorded"] is True
    assert result["cycle_completed_at"] == manifest["last_intraday_tick_completed_at"]
    assert result["observations"] and "历史" in result["observations"][0]
    assert "已由" not in result["observations"][0]  # 也不得反向伪称已经恢复
    unknown = mod.assess_source_error_history({}, {})
    assert unknown["http_error_count_recorded"] is None
    assert unknown["connection_reset_recorded"] is None

    tree = ast.parse(mod.build_remote_script(12, 5))
    nodes = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name.startswith("assess_")
    ]
    scope = {}
    exec(  # noqa: S102 — 执行仓库内实际判断函数
        compile(
            ast.Module(body=nodes, type_ignores=[]), "actual_remote_helpers", "exec"
        ),
        scope,
    )
    assert scope["assess_source_error_history"](snapshot, manifest) == result
    # 检查实际远程汇总调用，防止helper已改而常见主路径仍把历史文本加入risks。
    history = next(
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "eastmoney_error_history"
    )
    append = next(
        node
        for node in tree.body
        if isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and node.value.func.attr == "extend"
        and isinstance(node.value.func.value, ast.Name)
        and node.value.func.value.id == "suggestions"
        and "eastmoney_error_history" in ast.unparse(node)
    )
    scope.update(
        eastmoney_client_snapshot=snapshot,
        session_input_manifest=manifest,
        risks=[],
        suggestions=[],
    )
    exec(  # noqa: S102 — 执行仓库内实际汇总路径
        compile(
            ast.Module(body=[history, append], type_ignores=[]),
            "actual_remote_history_path",
            "exec",
        ),
        scope,
    )
    assert scope["risks"] == []
    assert scope["suggestions"] == result["observations"]
    # 最终JSON也须回显同一个结构化裁决，不只写中间变量或提示文案。
    assert any(
        isinstance(node, ast.Dict)
        and any(
            isinstance(key, ast.Constant)
            and key.value == "error_history"
            and isinstance(value, ast.Name)
            and value.id == "eastmoney_error_history"
            for key, value in zip(node.keys, node.values, strict=True)
        )
        for node in ast.walk(tree)
    )


@pytest.mark.parametrize(
    "details,expected",
    [
        ([], 1),
        (
            [
                {
                    "symbol": "000635",
                    "trading_status": "suspended",
                    "reason": "suspended",
                }
            ],
            0,
        ),
        (
            [
                {
                    "symbol": "000635",
                    "trading_status": "unknown",
                    "reason": "missing_quote_fields",
                }
            ],
            1,
        ),
    ],
)
def test_ops_quote_missing_needs_entity_evidence_and_survives_postmarket(
    details, expected
):
    import ast

    mod = _load_review_tool("q-hunter-daily-ops", "check_qh_daily_ops")
    manifest = {
        "last_intraday_tick_completed_at": "2026-11-13T06:58:55+00:00",
        "intraday_bars_stats": {
            "quote_price_fields_missing": 1,
            "quote_suspended": 1,
            "quote_price_fields_missing_details": details,
        },
    }
    quality = mod.assess_quote_price_fields(manifest["intraday_bars_stats"], manifest)
    assert quality["unexplained_missing"] == expected
    assert bool(quality["must_handle"]) is bool(expected)
    assert quality["confirmed_suspended"] == 1 - expected
    tree = ast.parse(mod.build_remote_script(12, 5))
    helpers = [
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name.startswith("assess_")
    ]
    scope = {}
    exec(  # noqa: S102 — 仅执行仓库内生成的实际远程判读函数
        compile(
            ast.Module(body=helpers, type_ignores=[]), "actual_remote_helpers", "exec"
        ),
        scope,
    )
    assert (
        scope["assess_quote_price_fields"](manifest["intraday_bars_stats"], manifest)
        == quality
    )
    # 实际汇总必须在session分支直接执行，不藏在active_trading_window之下。
    session_branch = next(
        n
        for n in tree.body
        if isinstance(n, ast.If) and ast.unparse(n.test) == "selected_session_is_active"
    )
    quote_append = next(
        n
        for n in session_branch.body
        if isinstance(n, ast.Expr) and "quote_price_quality" in ast.unparse(n)
    )
    scope.update(quote_price_quality=quality, risks=[], active_trading_window=False)
    exec(  # noqa: S102 — 仅执行仓库内实际汇总分支
        compile(
            ast.Module(body=[quote_append], type_ignores=[]),
            "actual_quote_summary",
            "exec",
        ),
        scope,
    )
    assert scope["risks"] == quality["must_handle"]
    # 预取判读只汇总一次，避免盘中同一观察被常规项和专项重复追加。
    assert "_tk_verdicts" not in ast.unparse(tree)
    assert (
        sum(
            isinstance(n, ast.For)
            and "tick_prefetch_effect.get('verdicts')" in ast.unparse(n.iter)
            for n in ast.walk(tree)
        )
        == 1
    )


@pytest.mark.parametrize(
    "case_name,runtime_now,runtime_phase,has_group_summary,expect_phase_risk,expect_consistent",
    [
        (
            "missing_group_summary_sunday",
            "2026-11-29T13:49:50+08:00",
            "standby_non_trading_day",
            False,
            False,
            None,
        ),
        (
            "sunday_with_group_summary",
            "2026-11-29T13:49:50+08:00",
            "standby_non_trading_day",
            True,
            False,
            True,
        ),
        (
            "weekday_holiday_standby",
            "2026-10-01T10:15:00+08:00",
            "standby_non_trading_day",
            True,
            False,
            True,
        ),
        (
            "weekday_trading_stopped",
            "2026-11-30T10:15:00+08:00",
            "stopped",
            True,
            True,
            True,
        ),
        (
            "weekday_trading_stale_heartbeat",
            "2026-11-30T10:15:00+08:00",
            "intraday_active",
            True,
            True,
            True,
        ),
    ],
)
def test_ops_script_full_entry_handles_missing_summary_and_non_trading_days(
    tmp_path,
    case_name,
    runtime_now,
    runtime_phase,
    has_group_summary,
    expect_phase_risk,
    expect_consistent,
):
    import http.server
    import json
    import subprocess
    import sys
    import threading
    from urllib.parse import urlsplit

    mod = _load_review_tool("q-hunter-daily-ops", "check_qh_daily_ops")

    class _OpsStub(http.server.BaseHTTPRequestHandler):
        def _send(self, code: int, obj: dict):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/health":
                return self._send(200, {"status": "ok"})
            if path == "/api/system/config":
                return self._send(
                    200,
                    {
                        "paper_trading_runtime_now": runtime_now,
                        "paper_trading_runtime_phase": runtime_phase,
                        "paper_trading_daily_worker_running": False,
                        "paper_trading_intraday_interval_seconds": 60,
                    },
                )
            if path == "/api/system/startup-config":
                return self._send(200, {"env": "prod", "llm_enabled": True})
            if path == "/api/system/runtime-health":
                return self._send(
                    200,
                    {
                        "event_score_method": {
                            "total_events": 2269,
                            "score_method_counts": {
                                "llm_call_failed_keyword": 362,
                                "llm": 40,
                            },
                            "llm_auth": {
                                "last_success_at": "2026-11-27T02:09:10+00:00"
                            },
                            "llm_call_failures": {
                                "last_failed_scored_at": "2026-11-26T07:37:03+00:00",
                                "success_events_after": 40,
                            },
                        }
                    },
                )
            if path == "/api/bridge/health" or path in {
                "/account",
                "/terminal/health",
                "/session",
                "/agent/health",
                "/agent/commands",
                "/stockdb/health",
                "/stockdb/daily-bars",
                "/stockdb/share-info",
            }:
                return self._send(503, {"status": "error"})
            if path == "/api/paper-trading/intraday/runtime":
                return self._send(200, {"interval_seconds": 60})
            if path == "/api/paper-trading/sessions":
                return self._send(
                    200,
                    {
                        "items": [
                            {
                                "id": 5,
                                "group_id": 1,
                                "group_name": "main",
                                "status": "active",
                                "last_intraday_tick_at": "2026-11-27T14:59:00+08:00",
                            }
                        ]
                    },
                )
            if path == "/api/paper-trading/sessions/5":
                return self._send(
                    200,
                    {
                        "id": 5,
                        "group_id": 1,
                        "status": "active",
                        "last_intraday_tick_at": "2026-11-27T14:59:00+08:00",
                        "input_manifest": {
                            "daily_perf": {
                                "trade_date": "2026-11-26",
                                "session_id": 5,
                                "started_at": "2026-11-26T07:36:00Z",
                                "finished_at": "2026-11-26T08:58:39Z",
                                "total_seconds": 4959.2,
                            }
                        },
                        "group_snapshot": {"members": []},
                        "provider_manifest": {},
                    },
                )
            if path == "/api/paper-trading/sessions/5/trades":
                return self._send(200, {"items": []})
            if path == "/api/paper-trading/sessions/5/positions":
                return self._send(200, {"items": []})
            if path == "/api/strategy-groups/candidate-summary":
                if not has_group_summary:
                    return self._send(503, {"detail": "summary unavailable"})
                return self._send(
                    200,
                    {
                        "items": [
                            {
                                "group_id": 1,
                                "trade_date": "2026-11-27",
                                "market_cap_coverage_summary": {
                                    "derived_count": 3044,
                                    "candidate_total": 3044,
                                },
                                "notes": ["当前市值派生覆盖 3044 / 3044"],
                            }
                        ]
                    },
                )
            return self._send(200, {"items": []})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            return self._send(503, {"error": "bridge unreachable"})

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OpsStub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env_file = tmp_path / ".env"
        env_file.write_text(
            f"GMTRADE_BRIDGE_BASE_URL=http://127.0.0.1:{server.server_port}\n"
            "GMTRADE_BRIDGE_ACCOUNT_ID=qh-test-only\n"
            "GMTRADE_BRIDGE_BEARER_TOKEN=dummy-token\n",
            encoding="utf-8",
        )
        remote_code = mod.build_remote_script(5, 5)
        remote_code = remote_code.replace(
            "http://127.0.0.1:44000", f"http://127.0.0.1:{server.server_port}"
        ).replace(
            "/root/services/q-hunter/.env", str(env_file)
        )
        script_path = tmp_path / "ops_remote.py"
        script_path.write_text(remote_code, encoding="utf-8")
        # 隔离本地子进程：不接触真实 docker/外网，完整执行 build_remote_script 全部主路径。
        runner = (
            "import runpy, subprocess, sys\n"
            "def _fake_check_output(cmd, **kw):\n"
            "    if cmd[:2] == ['docker', 'exec']:\n"
            "        return '{\"ok\": true, \"strategy_status\": [], \"index_events\": {}}\\n'\n"
            "    return ''\n"
            "subprocess.check_output = _fake_check_output\n"
            "runpy.run_path(sys.argv[1], run_name='__main__')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", runner, str(script_path)],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
            env={
                "PATH": "",
                "NO_PROXY": "127.0.0.1,localhost",
                "no_proxy": "127.0.0.1,localhost",
                "HTTP_PROXY": "http://127.0.0.1:1",
                "HTTPS_PROXY": "http://127.0.0.1:1",
            },
        )
        payload = json.loads(proc.stdout)
        assert payload["service_connectivity"]["app_health"]["status"] == 200
        assert payload["service_connectivity"]["account_api"]["ok"] is False
        assert any(
            "362/2269" in risk
            and "2026-11-26T15:37:03+08:00" in risk
            and "成功事件 40 条" in risk
            for risk in payload["actions"]["observe"]
        )
        assert (
            payload["strategy_health"]["llm_failure_assessment"]["state"] == "recovered"
        )
        worker = payload["operational_health"]["daily_worker"]
        assert worker["completed_execution"]["slow"] is True
        assert worker["today_execution"]["report_ready"] is False
        assert not any(
            "362/2269" in risk or "日级决策耗时" in risk
            for risk in payload["actions"]["must_handle"]
        )
        assert any(
            "bridge" in r for r in payload["actions"]["must_handle"]
        ), payload["actions"]
        consistency = payload["trading_business"]["candidate_pool"][
            "market_cap_note_consistency"
        ]
        assert consistency["consistent"] is expect_consistent
        if not has_group_summary:
            assert consistency["status"] == "unknown"
            assert any(
                "一致性未知" in item for item in payload["actions"]["observe"]
            )
        phase_or_stale = [
            r
            for r in payload["actions"]["must_handle"]
            if ("连续竞价时段" in r or "盘中心跳滞后" in r)
        ]
        assert bool(phase_or_stale) is expect_phase_risk, (
            case_name,
            phase_or_stale,
        )
    finally:
        server.shutdown()
        server.server_close()


def test_ops_tick_stale_and_sticky_upstream_failure_do_not_block():
    import ast

    mod = _load_review_tool("q-hunter-daily-ops", "check_qh_daily_ops")
    em_healthy = {"breakers": {"tick": {"open": False}}}

    # 1) 正缓存未过期（cache=122, fresh=0, stale=4）：不因旧公式 stale/(fresh+stale)=100% 误报
    sawtooth = mod.assess_tick_freshness_and_upstream(
        {
            "cycle_id": "5:2026-12-04:1349",
            "outcome_counts": {"cache": 122, "fresh": 0, "stale_rejected": 4},
            "provider_error_counts": {},
            "source_cooldown_remaining_seconds": 0.0,
        },
        em_healthy,
    )
    assert sawtooth["must_handle"] == []
    assert sawtooth["observations"] == []
    assert sawtooth["usable_outcomes"] == 122
    assert sawtooth["effective_stale_ratio_with_cache"] == round(4 / 126, 4)
    assert sawtooth["cycle_status"] == "available"
    assert sawtooth["usable_data_recovered_in_cycle"] is True

    # 2) 全滞后 100%（14:28 形态）：仅记 observe，不升级 must_handle / blocked
    all_stale = mod.assess_tick_freshness_and_upstream(
        {
            "cycle_id": "5:2026-12-04:1428",
            "outcome_counts": {
                "fresh": 0,
                "cache": 0,
                "stale_rejected": 208,
                "negative_cache": 208,
                "budget_exhausted": 42,
            },
            "provider_error_counts": {},
            "source_cooldown_remaining_seconds": 0.0,
        },
        em_healthy,
    )
    assert all_stale["must_handle"] == []
    assert len(all_stale["observations"]) == 1
    assert "不升级 must_handle" in all_stale["observations"][0]
    assert all_stale["cycle_status"] == "no_usable_data"
    assert all_stale["usable_data_recovered_in_cycle"] is False

    # 3) 进程级保留的 last_upstream_failure_at（单票历史超时）不否决当前周期恢复
    recovered = mod.assess_tick_freshness_and_upstream(
        {
            "cycle_id": "5:2026-12-04:1349",
            "outcome_counts": {"fresh": 42, "cache": 213, "stale_rejected": 21},
            "provider_error_counts": {},
            "source_cooldown_remaining_seconds": 0.0,
            "last_upstream_failure_at": "2026-12-04T13:40:40+08:00",
        },
        em_healthy,
    )
    assert recovered["must_handle"] == []
    assert recovered["observations"] == []
    assert recovered["usable_outcomes"] == 255
    assert recovered["usable_data_recovered_in_cycle"] is True
    assert recovered["last_upstream_failure_blocks_recovery"] is False

    # 4) 远端模板嵌入一致性及主路径不把 stale_rejected 写入 risks
    tree = ast.parse(mod.build_remote_script(12, 5))
    assert "tick stale_rejected 占比" not in ast.unparse(tree)
    helpers = [
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name.startswith("assess_")
    ]
    scope = {}
    exec(  # noqa: S102 — 仅执行仓库内生成的实际远程判读函数
        compile(
            ast.Module(body=helpers, type_ignores=[]), "actual_remote_helpers", "exec"
        ),
        scope,
    )
    assert (
        scope["assess_tick_freshness_and_upstream"](
            {"outcome_counts": {"stale_rejected": 208}}, em_healthy
        )
        == mod.assess_tick_freshness_and_upstream(
            {"outcome_counts": {"stale_rejected": 208}}, em_healthy
        )
    )
    assert any(
        isinstance(node, ast.Dict)
        and any(
            isinstance(key, ast.Constant)
            and key.value == "quality_assessment"
            and isinstance(value, ast.Name)
            and value.id == "tick_quality_assessment"
            for key, value in zip(node.keys, node.values, strict=True)
        )
        for node in ast.walk(tree)
    )


def test_ops_daily_perf_uses_matched_persisted_completion():
    import ast

    mod = _load_review_tool("q-hunter-daily-ops", "check_qh_daily_ops")
    tree = ast.parse(mod.build_remote_script(12, 5), feature_version=(3, 8))
    nodes = [
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef)
        and n.name in ("parse_iso", "assess_daily_worker_execution")
    ]
    scope = {}
    exec(  # noqa: S102 — 仅执行仓库中生成的巡检判断函数
        compile(ast.Module(body=nodes, type_ignores=[]), "remote_assessment", "exec"),
        scope,
    )
    assess = scope["assess_daily_worker_execution"]
    profile = {
        "session_id": 5,
        "trade_date": "2026-12-08",
        "started_at": "2026-12-08T07:36:00+00:00",
        "finished_at": "2026-12-08T08:09:29+00:00",
        "total_seconds": 2009.3,
        "steps_desc": [{"name": "preload.daily_bars_fetch", "seconds": 807.6}],
        "counters": {"daily_bars_preload_requested": 1394},
        "calls": {"daily_bars_sina_http": {"count": 2}},
    }
    worker = {"execute_daily": profile, "scheduler_profile": None}
    actual = assess(worker, 5, {})
    assert actual == mod.assess_daily_worker_execution(worker, 5, {})
    assert actual["slow"] is True
    assert actual["daily_bars_fetch"]["worker_observation"] == "unknown"
    assert actual["daily_bars_fetch"]["sina_sdk_attempts"] is None
    assert actual["daily_bars_fetch"]["closing_prefix_after_sina"] is None
    assert assess(worker, 6, {})["slow"] is None

    worker["scheduler_profile"] = {
        "session_id": 6,
        "trade_date": "2026-12-08",
        "execute_daily_seconds": 2200,
    }
    profile["total_seconds"] = 1800
    assert assess(worker, 5, {})["slow"] is False
    profile["counters"].update(
        daily_bars_fetch_workers=8,
        daily_bars_stockdb_today_rows=0,
        daily_bars_closing_prefix=347,
        daily_bars_closing_prefix_after_sina=801,
    )
    profile["calls"].update(
        {
            "daily_bars_batch.symbol": {"count": 1394},
            "daily_bars_batch.queue_wait": {"count": 1393},
        }
    )
    assert assess(worker, 5, {})["daily_bars_fetch"]["worker_observation"] == "partial"
    profile["calls"]["daily_bars_batch.queue_wait"]["count"] = 1394
    same_runtime = {
        "trade_date": profile["trade_date"],
        "run_started_at": profile["started_at"],
        "stockdb_section_status": "missing_data",
    }
    current = assess(worker, 5, same_runtime)["daily_bars_fetch"]
    assert current["worker_observation"] == "complete"
    assert current["sina_sdk_attempts"] == 0
    assert current["closing_prefix"] == 347
    assert current["closing_prefix_after_sina"] == 801
    assert current["stockdb_section_status"] == "missing_data"
    assert current["gm_range_calls"] == current["stockdb_range_calls"] == 0
    assert current["stockdb_today_rows"] == 0
    del profile["counters"]["daily_bars_stockdb_today_rows"]
    same_runtime.update(
        stockdb_section_status="batch_not_updated",
        stockdb_section_check={
            "checked": 1394,
            "seconds": 30.94,
            "full_requested": False,
            "full_seconds": None,
        },
    )
    profile["steps_desc"].append(
        {"name": "preload.daily_bars_stockdb_today", "seconds": 31.0}
    )
    fetch = assess(worker, 5, same_runtime)["daily_bars_fetch"]
    assert fetch["stockdb_section_check"] == same_runtime["stockdb_section_check"]
    assert (
        fetch["stockdb_section_seconds"] == 31.0 and fetch["stockdb_today_rows"] is None
    )
    same_runtime["run_started_at"] = "2026-12-08T07:37:00+00:00"
    assert (
        assess(worker, 5, same_runtime)["daily_bars_fetch"]["stockdb_section_check"]
        is None
    )
    assert (
        assess(worker, 5, same_runtime)["daily_bars_fetch"]["stockdb_section_status"]
        is None
    )


def test_ops_llm_recovery_needs_later_response_and_no_new_401():
    mod = _load_review_tool("q-hunter-daily-ops", "check_qh_daily_ops")
    events = {
        "total_events": 100,
        "score_method_counts": {"llm_call_failed_keyword": 11, "llm": 4},
        "llm_call_failures": {
            "last_failed_scored_at": "2026-12-16T07:37:03Z",
            "success_events_after": 4,
        },
        "llm_auth": {"last_success_at": "2026-12-17T07:36:36Z"},
    }

    def state(enabled=True):
        return mod.assess_llm_call_failures(events, enabled, _CST)["state"]

    assert state() == "recovered"
    assert state(False) == state(None) == "unresolved"
    auth = events["llm_auth"]
    failures = events["llm_call_failures"]
    for stamp in (None, "bad", "2026-12-17T07:30:00", "2026-12-16T15:37:03+08:00"):
        auth["last_success_at"] = stamp
        assert state() == "unresolved"
    auth["last_success_at"] = "2026-12-17T07:36:36Z"
    failures["success_events_after"] = 0
    assert state() == "unresolved"
    failures["success_events_after"] = 4
    failures["last_failed_scored_at"] = "2026-12-17T15:36:37+08:00"
    assert state() == "unresolved"
    del events["llm_call_failures"]
    assert state() == "unresolved"
    events["score_method_counts"]["llm_call_failed_keyword"] = 10
    assert state() == "within_threshold"
    events["total_events"] = 99
    assert state() == "within_threshold"
    auth.update(last_rejected_at="2026-12-17T07:36:37Z", success_after_rejection=True)
    assert state() == "auth_pending"
    auth["last_success_at"] = "2026-12-17T07:36:38Z"
    assert state() == "within_threshold"
    auth["success_after_rejection"] = False
    assert state() == "auth_pending"
    events.clear()
    assert state() == "unknown"
    events.update(total_events=0, score_method_counts={})
    assert state() == "no_sample"


def test_ops_today_execution_separates_history_inflight_and_committed():
    mod = _load_review_tool("q-hunter-daily-ops", "check_qh_daily_ops")
    session = {"id": 5, "status": "active"}
    day = "2026-12-17"
    prior = {
        "trade_date": "2026-12-16",
        "session_id": 5,
        "status": "completed",
        "slow": True,
    }
    worker = {"completed_execution": prior, "worker_running": False}

    def check(clock, phase="daily_execute_window"):
        now = datetime.fromisoformat(day + "T" + clock + "+08:00")
        return mod.assess_today_execution(worker, session, now, phase, day)

    earlier = check("15:30", "standby_market_closed")
    assert earlier["state"] == "not_started" and earlier["slow"] is None
    assert check("15:45")["state"] == "overdue"
    worker.update(worker_running=True, last_started_at="2026-12-17T07:36:00Z")
    assert check("15:46")["state"] == "running" and not check("15:46")["report_ready"]
    worker["last_started_at"] = "2026-12-16T07:36:00Z"
    assert check("15:46")["state"] == "unknown"
    worker.update(
        worker_running=False, scheduler_profile={"trade_date": day, "session_id": 6}
    )
    assert check("15:47")["state"] == "overdue"
    worker["scheduler_profile"]["session_id"] = 5
    assert check("15:48")["state"] == "returned_unverified"
    worker.update(
        completed_execution={**prior, "trade_date": day}, scheduler_profile=None
    )
    assert check("16:30")["report_ready"] and check("16:30")["slow"] is True
    worker["worker_running"] = True  # 完成后调度空转不覆盖同一会话的持久记录。
    assert check("16:31")["state"] == "completed"
    session["status"] = "closed"
    assert check("16:31")["state"] == "not_applicable"


def test_ops_closing_recheck_matches_decisions_and_actual_prices():
    mod = _load_review_tool("q-hunter-postmarket-review", "daily_bar_audit")
    day, prev, started = "2026-12-17", "2026-12-16", "2026-12-17T07:36:00Z"
    counters = {"runtime_candidates": 1, "evaluated_symbols": 1}
    profile = {
        "session_id": 5,
        "trade_date": day,
        "started_at": started,
        "finished_at": "2026-12-17T07:51:00Z",
        "counters": counters,
    }
    runtime = {"trade_date": day, "run_started_at": started, "expected_prev_date": prev}
    delivery = {
        "path": "closing_prefix",
        "primary_last_date": prev,
        "price_source": "tencent_close",
        "tencent": {
            "status": "valid_close",
            "exchange_time": day + "T15:30:00",
            "raw_prev_close": 10,
            "raw_open": 11,
            "raw_close": 12,
        },
    }
    bar = {
        "status": "current",
        "target_date": day,
        "run_started_at": started,
        "delivery": delivery,
        "used_date": day,
        "source_last_date": day,
        "expected_prev_date": prev,
        "used_prev_date": prev,
        "open": 22,
        "close": 24,
        "prev_close": 20,
        "turnover_rate": 0.1,
        "factor_status": {},
    }

    def check():
        return mod.assess_daily_bars(
            day, 5, profile, runtime, [{"symbol": "600000", "bar": bar}]
        )["closing_recheck"]

    assert check()["status"] == "unknown"
    counters["daily_bars_closing_prefix_after_sina"] = 0
    assert check()["status"] == "not_hit"
    counters["daily_bars_closing_prefix_after_sina"] = 1
    assert check()["status"] == "mismatch"
    delivery["path"] = "closing_prefix_after_sina"
    assert check() == {
        "status": "verified",
        "reported": 1,
        "decision_paths": 1,
        "verified_tencent_prices": 1,
    }
    bar["close"] = 23
    assert check()["status"] == "partial" and check()["verified_tencent_prices"] == 0
    bar["run_started_at"] = "older"
    assert check()["status"] == "unknown" and check()["decision_paths"] is None
