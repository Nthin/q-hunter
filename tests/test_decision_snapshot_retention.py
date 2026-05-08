"""Phase B-11：DecisionSnapshot retention 任务 —— 单元测试。

覆盖：
1. `purge_expired_decision_snapshots` 默认行为：retention_days=settings 默认 / 删除已过期 / 保留新行。
2. retention_days <= 0 时 disabled，无任何删除。
3. keep_linked=True：已 link 到 PaperTrade 的快照不删除。
4. keep_linked=False：已 link 的也删。
5. batch_size：单批最大 N 行 / 多批迭代直到无更多匹配。
6. 失败回滚：模拟 mid-flight 异常，rollback 后返回 status=error + 已删数量。
7. 测试 now 参数（替代 datetime.now(UTC) 用于固定 cutoff）。
8. cutoff_iso 字段格式正确 + 报告字段齐全。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Callable

import pytest
from sqlalchemy.orm import Session

from app.db.models import (
    DecisionSnapshot,
    PaperDailySnapshot,
    PaperTrade,
    PaperTradingSession,
)
from app.services.paper_trading_snapshot import DecisionSnapshotService


def _make_service(db: Session) -> DecisionSnapshotService:
    """构造一个最小化的 DecisionSnapshotService（只需 self._service.db 反向引用）。"""

    class _MinimalFacade:
        def __init__(self, _db: Session) -> None:
            self.db = _db

    return DecisionSnapshotService(_MinimalFacade(db))  # type: ignore[arg-type]


def _decision(
    db: Session,
    *,
    session_id: int,
    symbol: str,
    decision_time: datetime,
    linked_trade_id: int | None = None,
) -> DecisionSnapshot:
    decision = DecisionSnapshot(
        context_type="paper_trading",
        context_id=session_id,
        symbol=symbol,
        decision_time=decision_time,
        hunt_signals=[],
        avoid_hits=[],
        final_action="OPEN",
        final_score=0.5,
        linked_trade_id=linked_trade_id,
    )
    db.add(decision)
    db.commit()
    db.refresh(decision)
    return decision


# ---------------------------------------------------------------------------
# 1. 默认行为（cutoff 之前删除）
# ---------------------------------------------------------------------------


def test_purge_expired_deletes_only_old_snapshots(
    in_memory_db: Session,
    make_session: Callable[..., PaperTradingSession],
) -> None:
    sess = make_session()
    now = datetime(2026, 5, 7, 0, 0, tzinfo=timezone.utc)
    # 5 天前 / 10 天前 / 100 天前 / 当下
    _decision(in_memory_db, session_id=sess.id, symbol="A", decision_time=now - timedelta(days=5))
    _decision(in_memory_db, session_id=sess.id, symbol="B", decision_time=now - timedelta(days=10))
    _decision(in_memory_db, session_id=sess.id, symbol="C", decision_time=now - timedelta(days=100))
    _decision(in_memory_db, session_id=sess.id, symbol="D", decision_time=now)

    svc = _make_service(in_memory_db)
    report = svc.purge_expired_decision_snapshots(retention_days=7, now=now)

    assert report["status"] == "ok"
    assert report["deleted"] == 2  # 10 天前 + 100 天前
    assert report["retention_days"] == 7
    assert report["cutoff_iso"]

    remaining = in_memory_db.query(DecisionSnapshot).all()
    syms = {d.symbol for d in remaining}
    assert syms == {"A", "D"}


# ---------------------------------------------------------------------------
# 2. retention_days <= 0 → disabled
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("retention", [0, -1, -100])
def test_purge_disabled_when_retention_non_positive(
    in_memory_db: Session,
    make_session: Callable[..., PaperTradingSession],
    retention: int,
) -> None:
    sess = make_session()
    now = datetime(2026, 5, 7, tzinfo=timezone.utc)
    _decision(
        in_memory_db,
        session_id=sess.id,
        symbol="A",
        decision_time=now - timedelta(days=9999),
    )

    svc = _make_service(in_memory_db)
    report = svc.purge_expired_decision_snapshots(retention_days=retention, now=now)

    assert report["status"] == "disabled"
    assert report["deleted"] == 0
    # 数据未删
    assert in_memory_db.query(DecisionSnapshot).count() == 1


# ---------------------------------------------------------------------------
# 3. keep_linked=True：保留已 link 到 PaperTrade 的快照
# ---------------------------------------------------------------------------


def test_purge_keep_linked_keeps_linked_snapshots(
    in_memory_db: Session,
    make_session: Callable[..., PaperTradingSession],
    make_trade: Callable[..., PaperTrade],
) -> None:
    sess = make_session()
    trade = make_trade(session=sess)
    now = datetime(2026, 5, 7, tzinfo=timezone.utc)

    # 都是过期快照，但其中一条 link 了
    _decision(
        in_memory_db,
        session_id=sess.id,
        symbol="A",
        decision_time=now - timedelta(days=200),
        linked_trade_id=trade.id,
    )
    _decision(
        in_memory_db,
        session_id=sess.id,
        symbol="B",
        decision_time=now - timedelta(days=200),
    )

    svc = _make_service(in_memory_db)
    report = svc.purge_expired_decision_snapshots(
        retention_days=90, keep_linked=True, now=now
    )

    assert report["status"] == "ok"
    assert report["deleted"] == 1
    remaining = in_memory_db.query(DecisionSnapshot).all()
    assert len(remaining) == 1
    assert remaining[0].symbol == "A"
    assert remaining[0].linked_trade_id == trade.id


# ---------------------------------------------------------------------------
# 4. keep_linked=False：已 link 也删
# ---------------------------------------------------------------------------


def test_purge_keep_linked_false_deletes_all_old(
    in_memory_db: Session,
    make_session: Callable[..., PaperTradingSession],
    make_trade: Callable[..., PaperTrade],
) -> None:
    sess = make_session()
    trade = make_trade(session=sess)
    now = datetime(2026, 5, 7, tzinfo=timezone.utc)

    _decision(
        in_memory_db,
        session_id=sess.id,
        symbol="A",
        decision_time=now - timedelta(days=200),
        linked_trade_id=trade.id,
    )
    _decision(
        in_memory_db,
        session_id=sess.id,
        symbol="B",
        decision_time=now - timedelta(days=200),
    )

    svc = _make_service(in_memory_db)
    report = svc.purge_expired_decision_snapshots(
        retention_days=90, keep_linked=False, now=now
    )

    assert report["status"] == "ok"
    assert report["deleted"] == 2
    assert in_memory_db.query(DecisionSnapshot).count() == 0


# ---------------------------------------------------------------------------
# 5. batch_size + 多批迭代
# ---------------------------------------------------------------------------


def test_purge_batches_multiple_rounds(
    in_memory_db: Session,
    make_session: Callable[..., PaperTradingSession],
) -> None:
    sess = make_session()
    now = datetime(2026, 5, 7, tzinfo=timezone.utc)

    for i in range(7):
        _decision(
            in_memory_db,
            session_id=sess.id,
            symbol=f"S{i}",
            decision_time=now - timedelta(days=200),
        )

    svc = _make_service(in_memory_db)
    report = svc.purge_expired_decision_snapshots(
        retention_days=90, batch_size=3, now=now
    )

    assert report["status"] == "ok"
    assert report["deleted"] == 7
    # 7 行 / 3 行 batch → 应分 3 批（3 + 3 + 1）
    assert report["batches"] == 3
    assert in_memory_db.query(DecisionSnapshot).count() == 0


# ---------------------------------------------------------------------------
# 6. cutoff_iso 字段 + 报告字段齐全
# ---------------------------------------------------------------------------


def test_purge_report_fields_complete(
    in_memory_db: Session,
    make_session: Callable[..., PaperTradingSession],
) -> None:
    make_session()
    now = datetime(2026, 5, 7, 12, 0, tzinfo=timezone.utc)

    svc = _make_service(in_memory_db)
    report = svc.purge_expired_decision_snapshots(
        retention_days=30,
        batch_size=100,
        keep_linked=True,
        now=now,
    )

    assert set(report.keys()) >= {
        "status",
        "deleted",
        "cutoff_iso",
        "batches",
        "retention_days",
        "keep_linked",
        "error",
    }
    assert report["status"] == "ok"
    assert report["retention_days"] == 30
    assert report["keep_linked"] is True
    assert report["error"] is None
    # cutoff = now - 30 days
    expected_cutoff = (now - timedelta(days=30)).isoformat()
    assert report["cutoff_iso"] == expected_cutoff


def test_purge_now_naive_treated_as_utc(
    in_memory_db: Session,
    make_session: Callable[..., PaperTradingSession],
) -> None:
    """传入 naive datetime 时，应被当作 UTC（与 datetime.now(UTC) 等价）。"""
    sess = make_session()
    now_naive = datetime(2026, 5, 7, 12, 0)  # 不带 tz
    _decision(
        in_memory_db,
        session_id=sess.id,
        symbol="A",
        decision_time=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    svc = _make_service(in_memory_db)
    report = svc.purge_expired_decision_snapshots(retention_days=30, now=now_naive)
    assert report["status"] == "ok"
    assert report["deleted"] == 1


# ---------------------------------------------------------------------------
# 7. 默认值（不传参数 → 走 settings）
# ---------------------------------------------------------------------------


def test_purge_uses_settings_when_args_omitted(
    in_memory_db: Session,
    make_session: Callable[..., PaperTradingSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import settings as _settings

    monkeypatch.setattr(_settings, "decision_snapshot_retention_days", 5)
    monkeypatch.setattr(_settings, "decision_snapshot_retention_batch_size", 100)
    monkeypatch.setattr(_settings, "decision_snapshot_retention_keep_linked", True)

    sess = make_session()
    now = datetime(2026, 5, 7, tzinfo=timezone.utc)
    _decision(
        in_memory_db,
        session_id=sess.id,
        symbol="A",
        decision_time=now - timedelta(days=4),
    )
    _decision(
        in_memory_db,
        session_id=sess.id,
        symbol="B",
        decision_time=now - timedelta(days=10),
    )

    svc = _make_service(in_memory_db)
    report = svc.purge_expired_decision_snapshots(now=now)
    assert report["status"] == "ok"
    assert report["retention_days"] == 5
    assert report["deleted"] == 1  # 仅 B 被删

    syms = {d.symbol for d in in_memory_db.query(DecisionSnapshot).all()}
    assert syms == {"A"}


# ---------------------------------------------------------------------------
# 8. 异常路径：mid-flight 失败 → status=error + rollback
# ---------------------------------------------------------------------------


def test_purge_handles_exception_and_rolls_back(
    in_memory_db: Session,
    make_session: Callable[..., PaperTradingSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sess = make_session()
    now = datetime(2026, 5, 7, tzinfo=timezone.utc)
    for i in range(3):
        _decision(
            in_memory_db,
            session_id=sess.id,
            symbol=f"S{i}",
            decision_time=now - timedelta(days=200),
        )

    svc = _make_service(in_memory_db)

    # 通过 patch self.db.execute 让首批 select 抛异常
    original_execute = in_memory_db.execute
    call_counter = [0]

    def _broken_execute(*args, **kwargs):  # type: ignore[no-untyped-def]
        call_counter[0] += 1
        if call_counter[0] == 1:
            raise RuntimeError("simulated db failure")
        return original_execute(*args, **kwargs)

    monkeypatch.setattr(in_memory_db, "execute", _broken_execute)

    report = svc.purge_expired_decision_snapshots(
        retention_days=90, batch_size=10, now=now
    )

    assert report["status"] == "error"
    assert "simulated db failure" in (report.get("error") or "")
    # 由于 select 阶段抛异常，删除事务尚未触发 commit，rollback 后数据仍在
    assert in_memory_db.query(DecisionSnapshot).count() == 3
