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
                    {"strategy_code": "opening_auction_continuation", "status": "triggered"},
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
        assert client.get("/api/system/runtime-health", params={"days": 0}).status_code == 422
        # days=31 应被拒绝（le=30）
        assert client.get("/api/system/runtime-health", params={"days": 31}).status_code == 422
