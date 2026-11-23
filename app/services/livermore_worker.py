"""持久队列与有限串行执行（plan §7）。

PG session advisory lock 保证至多一个执行者（专用连接持锁，进程/连接消失
自动释放）；每次调度/领取/逐票提交/终态更新均核对专用连接 backend_pid 与
pg_locks 持锁事实，防止仅锁连接断开而进程仍存活时越权领取或写回（R1-01）；
owner_token 防旧 worker 写回；slot 唯一键防重复周期；领取时重检暂停/归档与
21:30 截止门禁（R1-04）；逐票异常隔离不吞整批（R1-02）；恢复/终态统一从持久
结果明细反算三类汇总（R1-05）。HTTP 只入队，不承担长计算。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, undefer

from app.db.engine import SessionLocal, engine
from app.db.models import (
    LivermoreMarketSnapshot,
    LivermorePool,
    LivermoreResult,
    LivermoreRun,
)
from app.domain.livermore import chart as chart_mod
from app.domain.livermore import etf_engine, stock_engine
from app.domain.livermore.contracts import unavailable_result, validate_bars
from app.domain.livermore.windows import (
    ETF_DAILY_LOOKBACK_DAYS,
    derive_etf_windows,
    derive_stock_windows,
    stock_fetch_start,
)
from app.services import livermore_limits as L
from app.services import livermore_quota as quota_mod
from app.services.livermore_data import (
    BJ_TZ,
    CalendarService,
    ChildRunner,
    GmAdapter,
    MarketGateway,
    SourceBreaker,
    UpstreamLimiter,
    now_bj,
)
from app.services.livermore_schedule import next_due, retry_deadline, slot_key
from app.services.livermore_service import (
    LivermoreService,
    params_for,
    rule_version_for,
)

logger = logging.getLogger("app.livermore.worker")

# 本模块独有的 advisory lock 键（与交易系统锁隔离）
_LOCK_KEY1 = 0x4C495645  # "LIVE"
_LOCK_KEY2 = 0x524D4F52  # "RMOR"

_PG_LOCK_CHECK_SQL = text(
    "SELECT pg_backend_pid() = :pid AND EXISTS ("
    "  SELECT 1 FROM pg_locks "
    "  WHERE locktype = 'advisory' AND pid = :pid "
    "    AND classid = :k1 AND objid = :k2 AND objsubid = 2 AND granted = true"
    ")"
)


def _lock_guard_clause(lock_pid: int | None):
    """在写语句执行瞬间由 PostgreSQL 服务端原子校验原持锁 backend 仍持有全局锁。"""
    if lock_pid is None:
        return text("true")
    return text(
        f"EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
        f"AND pid = {int(lock_pid)} AND classid = {int(_LOCK_KEY1)} "
        f"AND objid = {int(_LOCK_KEY2)} AND objsubid = 2 AND granted = true)"
    )


class LostOwnership(Exception):
    pass


class LivermoreWorker:
    def __init__(
        self,
        service: LivermoreService,
        catalog,
        gateway: MarketGateway,
        calendar: CalendarService,
        gm: GmAdapter,
        limiter: UpstreamLimiter,
        breaker: SourceBreaker,
        runner: ChildRunner,
    ) -> None:
        self.service = service
        self.catalog = catalog
        self.gateway = gateway
        self.calendar = calendar
        self.gm = gm
        self.limiter = limiter
        self.breaker = breaker
        self.runner = runner
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_origin: str | None = None
        self._last_cleanup_date: str | None = None
        self._refresh_retry_after = 0.0
        self._lock_conn: Any = None
        self._lock_backend_pid: int | None = None
        self._pending_token: str | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="livermore-worker", daemon=True
        )
        self._thread.start()
        logger.info("livermore worker started pid=%s", os.getpid())

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=15)
            self._thread = None
        logger.info("livermore worker stopped")

    # ---------------- 专用连接持锁核验与提交门禁（R1-01 / R2-01） ----------------

    def _assert_lock_held(self) -> None:
        """核对专用连接未失效、未重连换壳，且对应 PG backend 仍真实持有 advisory lock。"""
        conn = self._lock_conn
        expected_pid = self._lock_backend_pid
        if conn is None and expected_pid is None:
            return
        if conn is None or expected_pid is None:
            raise LostOwnership("lock connection state incomplete")
        if getattr(conn, "closed", False) or getattr(conn, "invalidated", False):
            raise LostOwnership(
                f"lock connection invalidated/closed (expected backend={expected_pid})"
            )
        try:
            was_in_tx = (
                conn.get_isolation_level() != "AUTOCOMMIT"
            ) and conn.in_transaction()
            alive = bool(
                conn.execute(
                    _PG_LOCK_CHECK_SQL,
                    {"pid": expected_pid, "k1": _LOCK_KEY1, "k2": _LOCK_KEY2},
                ).scalar()
            )
            if (
                not was_in_tx
                and conn.get_isolation_level() != "AUTOCOMMIT"
                and conn.in_transaction()
            ):
                conn.rollback()
        except Exception as exc:
            raise LostOwnership(f"lock connection probe failed: {exc}") from exc
        if not alive:
            raise LostOwnership(f"backend={expected_pid} no longer holds advisory lock")

    @contextmanager
    def _owner_session(self):
        """在持锁同一 PG 连接上执行持久写事务，并在 COMMIT 边界内原子核验 backend_pid 与 pg_locks（R2-01）。

        - 正常生产路径（_loop 持有事务模式 _lock_conn）：所有读写与 COMMIT 均发生在该持锁 backend 自身，
          若锁连接被终止或失锁，事务被 PostgreSQL 服务端当场中止，绝无可能在另一连接绕过门禁提交；
        - 兼容外部注入 AUTOCOMMIT 锁连接：在提交前同时探测锁连接并在事务内校验 pg_locks；
        - 未经过 _loop 的直接方法调用：临时申请同一 session advisory lock 并在该连接上提交，缺锁绝不放行。
        """
        conn = self._lock_conn
        expected_pid = self._lock_backend_pid

        if conn is None and expected_pid is None:
            temp_conn = engine.connect()
            got = False
            try:
                got = bool(
                    temp_conn.execute(
                        text("SELECT pg_try_advisory_lock(:k1, :k2)"),
                        {"k1": _LOCK_KEY1, "k2": _LOCK_KEY2},
                    ).scalar()
                )
                if not got:
                    temp_conn.rollback()
                    raise LostOwnership(
                        "advisory lock held by another worker; unlocked write refused"
                    )
                t_pid = int(temp_conn.execute(text("SELECT pg_backend_pid()")).scalar())
                temp_conn.commit()
                db = Session(bind=temp_conn)
                orig_commit = db.commit

                def temp_guarded_commit() -> None:
                    if getattr(temp_conn, "closed", False) or getattr(
                        temp_conn, "invalidated", False
                    ):
                        raise LostOwnership("temporary lock connection invalidated")
                    alive = bool(
                        db.execute(
                            _PG_LOCK_CHECK_SQL,
                            {"pid": t_pid, "k1": _LOCK_KEY1, "k2": _LOCK_KEY2},
                        ).scalar()
                    )
                    if not alive:
                        db.rollback()
                        raise LostOwnership(
                            f"temporary backend={t_pid} lost advisory lock before commit"
                        )
                    orig_commit()

                db.commit = temp_guarded_commit  # type: ignore[method-assign]
                try:
                    yield db
                finally:
                    db.close()
                    if not getattr(temp_conn, "closed", False) and not getattr(
                        temp_conn, "invalidated", False
                    ):
                        if temp_conn.in_transaction():
                            temp_conn.rollback()
            finally:
                if (
                    got
                    and not getattr(temp_conn, "closed", False)
                    and not getattr(temp_conn, "invalidated", False)
                ):
                    try:
                        temp_conn.execute(
                            text("SELECT pg_advisory_unlock(:k1, :k2)"),
                            {"k1": _LOCK_KEY1, "k2": _LOCK_KEY2},
                        )
                        if temp_conn.in_transaction():
                            temp_conn.commit()
                    except Exception:
                        pass
                try:
                    temp_conn.close()
                except Exception:
                    pass
            return

        if conn is None or expected_pid is None:
            raise LostOwnership("lock connection state incomplete")
        if getattr(conn, "closed", False) or getattr(conn, "invalidated", False):
            raise LostOwnership(
                f"lock connection invalidated/closed (expected backend={expected_pid})"
            )

        if conn.get_isolation_level() == "AUTOCOMMIT":
            self._assert_lock_held()
            with SessionLocal() as db:
                orig_ac_commit = db.commit

                def ac_guarded_commit() -> None:
                    self._assert_lock_held()
                    still_granted = bool(
                        db.execute(
                            text(
                                "SELECT EXISTS (SELECT 1 FROM pg_locks "
                                "WHERE locktype = 'advisory' AND pid = :pid "
                                "AND classid = :k1 AND objid = :k2 AND objsubid = 2 AND granted = true)"
                            ),
                            {"pid": expected_pid, "k1": _LOCK_KEY1, "k2": _LOCK_KEY2},
                        ).scalar()
                    )
                    if not still_granted:
                        db.rollback()
                        raise LostOwnership(
                            f"backend={expected_pid} lost advisory lock before commit"
                        )
                    orig_ac_commit()

                db.commit = ac_guarded_commit  # type: ignore[method-assign]
                yield db
            return

        # 生产标准路径：直接在持锁连接 conn 上开启事务并在 COMMIT 前核验同一 backend 持锁事实
        try:
            if conn.in_transaction():
                conn.rollback()
        except Exception as exc:
            raise LostOwnership(
                f"lock connection unusable before session: {exc}"
            ) from exc

        db = Session(bind=conn)
        orig_commit = db.commit

        def prod_guarded_commit() -> None:
            if (
                getattr(conn, "closed", False)
                or getattr(conn, "invalidated", False)
                or self._lock_conn is not conn
            ):
                try:
                    db.rollback()
                except Exception:
                    pass
                raise LostOwnership(
                    f"lock connection lost before commit (expected={expected_pid})"
                )
            try:
                still_owner = bool(
                    db.execute(
                        _PG_LOCK_CHECK_SQL,
                        {"pid": expected_pid, "k1": _LOCK_KEY1, "k2": _LOCK_KEY2},
                    ).scalar()
                )
            except Exception as exc:
                try:
                    db.rollback()
                except Exception:
                    pass
                raise LostOwnership(
                    f"commit-boundary lock check failed: {exc}"
                ) from exc
            if not still_owner:
                try:
                    db.rollback()
                except Exception:
                    pass
                raise LostOwnership(
                    f"backend={expected_pid} no longer holds advisory lock at commit boundary"
                )
            try:
                orig_commit()
            except Exception as exc:
                if getattr(conn, "closed", False) or getattr(
                    conn, "invalidated", False
                ):
                    raise LostOwnership(
                        f"commit aborted due to terminated lock connection: {exc}"
                    ) from exc
                raise

        db.commit = prod_guarded_commit  # type: ignore[method-assign]
        try:
            yield db
        finally:
            try:
                db.close()
            except Exception:
                pass
            if not getattr(conn, "closed", False) and not getattr(
                conn, "invalidated", False
            ):
                try:
                    if conn.in_transaction():
                        conn.rollback()
                except Exception as exc:
                    raise LostOwnership(
                        f"lock connection cleanup failed: {exc}"
                    ) from exc

    # ---------------- 主循环 ----------------

    def _loop(self) -> None:
        while not self._stop.is_set():
            lock_conn = None
            try:
                lock_conn = engine.connect()
                got = bool(
                    lock_conn.execute(
                        text("SELECT pg_try_advisory_lock(:k1, :k2)"),
                        {"k1": _LOCK_KEY1, "k2": _LOCK_KEY2},
                    ).scalar()
                )
                if not got:
                    lock_conn.rollback()
                    lock_conn.close()
                    lock_conn = None
                    self._stop.wait(2.0)
                    continue
                backend_pid = int(
                    lock_conn.execute(text("SELECT pg_backend_pid()")).scalar()
                )
                lock_conn.commit()
                self._lock_conn = lock_conn
                self._lock_backend_pid = backend_pid
                logger.info(
                    "livermore worker acquired lock pid=%s pg_backend=%s",
                    os.getpid(),
                    backend_pid,
                )

                self._assert_lock_held()
                self._recover_interrupted()
                self._assert_lock_held()
                self._migrate_fixed_run_time()
                while not self._stop.is_set():
                    self._assert_lock_held()
                    self._trigger_due_tasks()
                    self._assert_lock_held()
                    self._schedule_retries()
                    self._assert_lock_held()
                    self._maybe_refresh_catalog()
                    self._assert_lock_held()
                    self._maybe_cleanup()
                    self._assert_lock_held()
                    run_id = self._claim_next()
                    if run_id is None:
                        self._stop.wait(2.0)
                        continue
                    self._assert_lock_held()
                    self._execute(run_id)
            except LostOwnership as exc:
                logger.warning(
                    "livermore worker lost lock ownership (%s), releasing & re-entering",
                    exc,
                )
                self._stop.wait(1.0)
            except Exception:
                logger.warning("livermore worker loop error", exc_info=True)
                self._stop.wait(3.0)
            finally:
                self._lock_conn = None
                self._lock_backend_pid = None
                if lock_conn is not None:
                    try:
                        if not getattr(lock_conn, "closed", False) and not getattr(
                            lock_conn, "invalidated", False
                        ):
                            if lock_conn.in_transaction():
                                lock_conn.rollback()
                            lock_conn.execute(
                                text("SELECT pg_advisory_unlock(:k1, :k2)"),
                                {"k1": _LOCK_KEY1, "k2": _LOCK_KEY2},
                            )
                            if lock_conn.in_transaction():
                                lock_conn.commit()
                    except Exception:
                        pass
                    try:
                        lock_conn.close()
                    except Exception:
                        pass

    # ---------------- 恢复 / 调度 ----------------

    def _migrate_fixed_run_time(self) -> None:
        """旧任务 19:30/20:00/20:30 统一改为固定 18:05：保留原目标交易日，只替换时刻（plan §3.5）。"""
        self._assert_lock_held()
        hh, mm = (int(x) for x in L.FIXED_RUN_TIME.split(":"))
        with self._owner_session() as db:
            rows = (
                db.execute(
                    select(LivermorePool)
                    .where(
                        LivermorePool.mode == "task",
                        or_(
                            LivermorePool.run_time.is_(None),
                            LivermorePool.run_time != L.FIXED_RUN_TIME,
                        ),
                    )
                    .with_for_update()
                )
                .scalars()
                .all()
            )
            if not rows:
                return
            for t in rows:
                old_time, old_due = t.run_time, t.next_due_at
                t.run_time = L.FIXED_RUN_TIME
                if t.next_due_at is not None:
                    d = t.next_due_at.astimezone(BJ_TZ).date()
                    t.next_due_at = datetime(
                        d.year, d.month, d.day, hh, mm, tzinfo=BJ_TZ
                    )
                t.version = t.version + 1
                t.updated_at = datetime.now(timezone.utc)
                logger.info(
                    "task=%s run_time %s->%s next_due %s->%s",
                    t.id,
                    old_time,
                    t.run_time,
                    old_due,
                    t.next_due_at,
                )
            db.commit()

    def _recover_interrupted(self) -> None:
        self._assert_lock_held()
        with self._owner_session() as db:
            stale = (
                db.execute(select(LivermoreRun).where(LivermoreRun.status == "running"))
                .scalars()
                .all()
            )
            if not stale:
                return
            for run in stale:
                run.status = "interrupted"
                run.finished_at = now_bj().astimezone(timezone.utc)
                run.business_reason = "执行进程中断，恢复后补齐未分析项"
                run.error_category = "recoverable"
                self.service._fill_unprocessed(db, run, "执行中断，未分析")
                self._set_retry(db, run)
                logger.info(
                    "recovered interrupted run=%s pid=%s m/u/ua=%s/%s/%s",
                    run.id,
                    os.getpid(),
                    run.matched_count,
                    run.unmatched_count,
                    run.unavailable_count,
                )
            db.commit()

    def _schedule_calendar(
        self,
        cycle: str = "daily",
        run_time: str = L.FIXED_RUN_TIME,
        after: datetime | None = None,
    ) -> list[str] | None:
        return self.calendar.get_for_schedule(cycle, run_time, after or now_bj())

    def _trigger_due_tasks(self) -> None:
        self._assert_lock_held()
        now = now_bj()
        with self._owner_session() as db:
            # 自愈补齐：已启用但因历史日历暂缺导致 next_due_at 为空的任务，日历恢复后自动重算下次时刻（补核 2 + R2-04）
            orphan_tasks = (
                db.execute(
                    select(LivermorePool)
                    .where(
                        LivermorePool.mode == "task",
                        LivermorePool.enabled.is_(True),
                        LivermorePool.archived_at.is_(None),
                        LivermorePool.next_due_at.is_(None),
                    )
                    .order_by(LivermorePool.id)
                )
                .scalars()
                .all()
            )
            if orphan_tasks:
                for ot in orphan_tasks:
                    cal_h = self.calendar.get_for_schedule(
                        ot.cycle, L.FIXED_RUN_TIME, now
                    )
                    if not cal_h:
                        continue
                    locked_ot = db.execute(
                        select(LivermorePool)
                        .where(LivermorePool.id == ot.id)
                        .with_for_update()
                    ).scalar_one()
                    if (
                        locked_ot.enabled
                        and locked_ot.archived_at is None
                        and locked_ot.next_due_at is None
                    ):
                        healed = next_due(locked_ot.cycle, L.FIXED_RUN_TIME, now, cal_h)
                        if healed is not None:
                            locked_ot.next_due_at = healed
                    db.commit()

            due_tasks = (
                db.execute(
                    select(LivermorePool)
                    .where(
                        LivermorePool.mode == "task",
                        LivermorePool.enabled.is_(True),
                        LivermorePool.archived_at.is_(None),
                        LivermorePool.next_due_at.is_not(None),
                        LivermorePool.next_due_at <= now,
                    )
                    .order_by(LivermorePool.next_due_at)
                )
                .scalars()
                .all()
            )
            if not due_tasks:
                return
            queued_sched = (
                db.execute(
                    select(func.count())
                    .select_from(LivermoreRun)
                    .where(
                        LivermoreRun.origin.in_(["scheduled", "retry"]),
                        LivermoreRun.status == "queued",
                    )
                ).scalar()
                or 0
            )
            for task_stub in due_tasks:
                self._assert_lock_held()
                if queued_sched >= L.SCHEDULED_QUEUE_MAX:
                    break  # 保持 due 等待，不静默丢弃
                cal = self.calendar.get_for_schedule(
                    task_stub.cycle, L.FIXED_RUN_TIME, now
                )
                if cal is None:
                    # 即使远期下周期日历暂未证明，只要当前到期日本身在已确认日历内仍可判断本轮入队
                    cal = self.calendar.get_for_run(now)
                if cal is None:
                    logger.warning(
                        "calendar unavailable, defer task=%s without clearing next_due_at",
                        task_stub.id,
                    )
                    continue
                # 事务内锁任务行，重读状态，原子生成 slot/推进 next_due
                task = db.execute(
                    select(LivermorePool)
                    .where(LivermorePool.id == task_stub.id)
                    .with_for_update()
                ).scalar_one()
                if (
                    not task.enabled
                    or task.archived_at is not None
                    or task.next_due_at is None
                ):
                    db.commit()
                    continue
                if task.next_due_at > now:
                    db.commit()
                    continue
                slot_dt = task.next_due_at.astimezone(now.tzinfo)
                target_day = slot_dt.date().isoformat()
                sk = slot_key(task.id, target_day, task.cycle)
                cutoff = datetime.combine(
                    slot_dt.date(),
                    datetime.strptime(L.RETRY_CUTOFF, "%H:%M").time(),
                    tzinfo=now.tzinfo,
                )
                if slot_dt.date() < now.date() or now > cutoff:
                    cal_next = (
                        self.calendar.get_for_schedule(
                            task.cycle, L.FIXED_RUN_TIME, now
                        )
                        or cal
                    )
                    nxt = next_due(task.cycle, L.FIXED_RUN_TIME, now, cal_next)
                    logger.info(
                        "skip past/cutoff slot task=%s slot=%s now=%s",
                        task.id,
                        sk,
                        now.isoformat(),
                    )
                    task.next_due_at = nxt
                    db.commit()
                    continue
                exists = db.execute(
                    select(LivermoreRun.id).where(
                        LivermoreRun.pool_id == task.id,
                        LivermoreRun.slot_key == sk,
                        LivermoreRun.attempt_no == 1,
                    )
                ).scalar_one_or_none()
                cal_next = (
                    self.calendar.get_for_schedule(
                        task.cycle, L.FIXED_RUN_TIME, slot_dt
                    )
                    or cal
                )
                nxt = next_due(task.cycle, L.FIXED_RUN_TIME, slot_dt, cal_next)
                if exists is None:
                    rv = self.catalog.latest_version(task.kind)
                    keys = [(m["exchange"], m["code"]) for m in task.members]
                    meta = self.catalog.get_members(keys)
                    snapshot = [
                        {
                            "exchange": m["exchange"],
                            "code": m["code"],
                            "asset_type": (meta.get((m["exchange"], m["code"])) or m)[
                                "asset_type"
                            ],
                            "name": (meta.get((m["exchange"], m["code"])) or {}).get(
                                "name"
                            )
                            or m.get("name")
                            or m["code"],
                            "status": (meta.get((m["exchange"], m["code"])) or {}).get(
                                "status"
                            )
                            or m.get("status", "unknown"),
                        }
                        for m in task.members
                    ]
                    params_snap = {
                        **params_for(task.kind),
                        "kind": task.kind,
                        "pool_name": task.name,
                        "pool_mode": "task",
                    }
                    try:
                        db.add(
                            LivermoreRun(
                                user_id=task.user_id,
                                pool_id=task.id,
                                origin="scheduled",
                                pool_version=task.version,
                                members_snapshot=snapshot,
                                params_snapshot=params_snap,
                                catalog_version=rv["version"] if rv else 0,
                                rule_version=rule_version_for(task.kind),
                                r_date=slot_dt.date(),
                                d_date=slot_dt.date(),
                                slot_key=sk,
                                attempt_no=1,
                                slot_first_at=task.next_due_at,
                                request_key=f"sched:{sk}:1",
                                status="queued",
                                total_count=len(snapshot),
                            )
                        )
                        db.flush()
                        queued_sched += 1
                    except IntegrityError:
                        db.rollback()
                        logger.info("slot race lost task=%s slot=%s", task.id, sk)
                        continue
                task.next_due_at = nxt
                db.commit()

    def _schedule_retries(self) -> None:
        self._assert_lock_held()
        now = now_bj()
        now_utc = now.astimezone(timezone.utc)
        with self._owner_session() as db:
            candidates = (
                db.execute(
                    select(LivermoreRun)
                    .where(
                        LivermoreRun.origin.in_(["scheduled", "retry"]),
                        LivermoreRun.status.in_(["partial", "failed", "interrupted"]),
                        LivermoreRun.retry_not_before.is_not(None),
                        LivermoreRun.retry_not_before <= now_utc,
                        LivermoreRun.attempt_no < L.RETRY_MAX_ATTEMPTS,
                    )
                    .order_by(LivermoreRun.retry_not_before)
                )
                .scalars()
                .all()
            )
            if not candidates:
                return
            queued_sched = (
                db.execute(
                    select(func.count())
                    .select_from(LivermoreRun)
                    .where(
                        LivermoreRun.origin.in_(["scheduled", "retry"]),
                        LivermoreRun.status == "queued",
                    )
                ).scalar()
                or 0
            )
            for run in candidates:
                self._assert_lock_held()
                if queued_sched >= L.SCHEDULED_QUEUE_MAX:
                    break
                task = (
                    db.execute(
                        select(LivermorePool)
                        .where(LivermorePool.id == run.pool_id)
                        .with_for_update()
                    ).scalar_one_or_none()
                    if run.pool_id
                    else None
                )
                if task is None or not task.enabled or task.archived_at is not None:
                    run.retry_not_before = None  # 暂停/归档阻止补跑
                    db.commit()
                    continue
                slot_base = (
                    run.slot_first_at.astimezone(now.tzinfo)
                    if run.slot_first_at
                    else datetime.combine(
                        run.r_date, datetime.min.time(), tzinfo=now.tzinfo
                    )
                )
                cutoff = datetime.combine(
                    slot_base.date(),
                    datetime.strptime(L.RETRY_CUTOFF, "%H:%M").time(),
                    tzinfo=now.tzinfo,
                )
                if slot_base.date() < now.date() or now > cutoff:
                    run.retry_not_before = None
                    db.commit()
                    continue
                newer = db.execute(
                    select(LivermoreRun.id).where(
                        LivermoreRun.pool_id == run.pool_id,
                        LivermoreRun.slot_key == run.slot_key,
                        LivermoreRun.attempt_no > run.attempt_no,
                    )
                ).first()
                if newer:
                    run.retry_not_before = None
                    db.commit()
                    continue
                attempt = run.attempt_no + 1
                db.add(
                    LivermoreRun(
                        user_id=run.user_id,
                        pool_id=run.pool_id,
                        origin="retry",
                        pool_version=run.pool_version,
                        members_snapshot=json.loads(json.dumps(run.members_snapshot)),
                        params_snapshot=json.loads(json.dumps(run.params_snapshot)),
                        catalog_version=run.catalog_version,
                        rule_version=run.rule_version,
                        r_date=run.r_date,
                        d_date=run.d_date,
                        slot_key=run.slot_key,
                        attempt_no=attempt,
                        slot_first_at=run.slot_first_at,
                        request_key=f"sched:{run.slot_key}:{attempt}",
                        status="queued",
                        total_count=run.total_count,
                    )
                )
                run.retry_not_before = None
                queued_sched += 1
                db.commit()

    def _set_retry(self, db, run: LivermoreRun) -> None:
        if (
            run.origin not in ("scheduled", "retry")
            or run.attempt_no >= L.RETRY_MAX_ATTEMPTS
        ):
            return
        if run.error_category != "recoverable":
            return
        planned = (
            retry_deadline(run.slot_first_at, run.attempt_no + 1)
            if run.slot_first_at
            else None
        )
        if planned is None:
            return
        now = now_bj()
        slot_base = run.slot_first_at.astimezone(now.tzinfo)
        cutoff = datetime.combine(
            slot_base.date(),
            datetime.strptime(L.RETRY_CUTOFF, "%H:%M").time(),
            tzinfo=now.tzinfo,
        )
        if slot_base.date() < now.date() or now > cutoff:
            return
        if planned < now:
            planned = now + timedelta(minutes=30)  # 延误合并，不连发
            if planned > cutoff:
                return
        run.retry_not_before = planned

    # ---------------- 目录 / 清理 ----------------

    def _maybe_refresh_catalog(self) -> None:
        if time.monotonic() < self._refresh_retry_after:
            return
        now = now_bj()
        need = False
        for kind in ("stock", "etf"):
            info = self.catalog.latest_version(kind)
            if info is None:
                need = True  # 首次初始化后台刷新
            elif now.hour >= L.CATALOG_REFRESH_HOUR:
                pub = datetime.fromisoformat(info["published_at"]).astimezone(
                    now.tzinfo
                )
                if pub.date() < now.date():
                    need = True
        if not need:
            return
        for kind in ("stock", "etf"):
            if self._stop.is_set():
                return
            self._assert_lock_held()
            info = self.catalog.latest_version(kind)
            if info is not None and now.hour < L.CATALOG_REFRESH_HOUR:
                continue
            if info is not None:
                pub = datetime.fromisoformat(info["published_at"]).astimezone(
                    now.tzinfo
                )
                if pub.date() >= now.date():
                    continue
            started = time.monotonic()
            try:
                report = self.catalog.refresh(
                    kind,
                    deadline=started + L.CATALOG_REFRESH_BUDGET_SECONDS,
                    session_factory=self._owner_session,
                )
                logger.info(
                    "catalog refresh kind=%s ok=%s elapsed=%.1fs",
                    kind,
                    report.get("ok"),
                    time.monotonic() - started,
                )
                if not report.get("ok"):
                    self._refresh_retry_after = time.monotonic() + 60
            except LostOwnership:
                raise
            except Exception:
                logger.warning("catalog refresh failed kind=%s", kind, exc_info=True)
                self._refresh_retry_after = time.monotonic() + 60

    def _maybe_cleanup(self) -> None:
        today = now_bj().date().isoformat()
        if self._last_cleanup_date == today:
            return
        self._assert_lock_held()
        cutoff_runs = now_bj().astimezone(timezone.utc) - timedelta(
            days=L.REPORT_RETENTION_DAYS
        )
        cutoff_snap = now_bj().astimezone(timezone.utc) - timedelta(
            days=L.SNAPSHOT_RETENTION_DAYS
        )
        with self._owner_session() as db:
            old_runs = (
                db.execute(
                    select(LivermoreRun.id).where(
                        LivermoreRun.status.in_(
                            [
                                "completed",
                                "partial",
                                "failed",
                                "cancelled",
                                "interrupted",
                            ]
                        ),
                        LivermoreRun.finished_at < cutoff_runs,
                    )
                )
                .scalars()
                .all()
            )
            if old_runs:
                db.execute(
                    LivermoreResult.__table__.delete().where(
                        LivermoreResult.run_id.in_(old_runs)
                    )
                )
                db.execute(
                    LivermoreRun.__table__.delete().where(LivermoreRun.id.in_(old_runs))
                )
            active_snap_ids = select(LivermoreResult.input_snapshot_id).where(
                LivermoreResult.run_id.in_(
                    select(LivermoreRun.id).where(
                        LivermoreRun.status.in_(["queued", "running"])
                    )
                ),
                LivermoreResult.input_snapshot_id.is_not(None),
            )
            db.execute(
                update(LivermoreMarketSnapshot)
                .where(
                    LivermoreMarketSnapshot.fetched_at < cutoff_snap,
                    LivermoreMarketSnapshot.bars_body.is_not(None),
                    LivermoreMarketSnapshot.id.not_in(active_snap_ids),
                )
                .values(bars_body=None)
            )
            db.commit()
        self._last_cleanup_date = today

    # ---------------- 领取与执行（R1-01 / R1-04 / R2-01 / R2-02） ----------------

    def _retire_invalid_scheduled_queued(self, db, now: datetime) -> int | None:
        """在父任务 FOR UPDATE 行锁与子运行 FOR UPDATE 行锁下串行检查 scheduled/retry 队列（R2-02）：
        - 若父任务已暂停或已归档，当场原子结案为 cancelled，绝不置 running；
        - 若跨日或实际启动时刻已超过 21:30，当场结案为 failed/not_recoverable；
        - 返回首个已持有父任务 + 子运行行锁的合法可启动 ID（同一事务内随即置 running 并提交，与 PATCH/DELETE 严格串行）。
        """
        cutoff_time = datetime.strptime(L.RETRY_CUTOFF, "%H:%M").time()
        queued_ids = db.execute(
            select(LivermoreRun.id, LivermoreRun.pool_id)
            .where(
                LivermoreRun.status == "queued",
                LivermoreRun.origin.in_(["scheduled", "retry"]),
            )
            .order_by(LivermoreRun.slot_first_at.nulls_last(), LivermoreRun.id)
        ).all()
        for q_id, p_id in queued_ids:
            self._assert_lock_held()
            # 按与 patch_task / archive_task 一致的锁序先锁父任务行再锁运行行，杜绝交错竞争与死锁
            task = (
                db.execute(
                    select(LivermorePool)
                    .where(LivermorePool.id == p_id)
                    .with_for_update()
                ).scalar_one_or_none()
                if p_id
                else None
            )
            qrun = db.execute(
                select(LivermoreRun).where(LivermoreRun.id == q_id).with_for_update()
            ).scalar_one_or_none()
            if qrun is None or qrun.status != "queued":
                continue
            now_claim = now_bj()
            now_utc = now_claim.astimezone(timezone.utc)
            if task is None or not task.enabled or task.archived_at is not None:
                qrun.status = "cancelled"
                qrun.business_reason = "任务已暂停或归档，未启动执行"
                qrun.error_category = None
                qrun.retry_not_before = None
                qrun.finished_at = now_utc
                self.service._fill_unprocessed(db, qrun, "任务已暂停或归档，未分析")
                db.commit()
                continue
            slot_base = (
                qrun.slot_first_at.astimezone(now_claim.tzinfo)
                if qrun.slot_first_at is not None
                else datetime.combine(
                    qrun.r_date, datetime.min.time(), tzinfo=now_claim.tzinfo
                )
            )
            cutoff = datetime.combine(
                slot_base.date(), cutoff_time, tzinfo=now_claim.tzinfo
            )
            if slot_base.date() < now_claim.date() or now_claim > cutoff:
                qrun.status = "failed"
                qrun.business_reason = "超过当日 21:30 截止时刻，不再启动执行"
                qrun.error_category = "not_recoverable"
                qrun.retry_not_before = None
                qrun.finished_at = now_utc
                self.service._fill_unprocessed(
                    db, qrun, "超过当日 21:30 截止时刻，未分析"
                )
                db.commit()
                continue
            return qrun.id
        return None

    def _reject_unstarted(self, db, run: LivermoreRun, reason: str) -> None:
        """账号被暂停或额度用尽：在领取事务内把排队运行结案为 cancelled，不执行、不计次。"""
        run.status = "cancelled"
        run.business_reason = reason
        run.error_category = None
        run.retry_not_before = None
        run.finished_at = now_bj().astimezone(timezone.utc)
        self.service._fill_unprocessed(db, run, reason)
        db.commit()

    def _claim_next(self) -> int | None:
        self._assert_lock_held()
        with self._owner_session() as db:
            manual_id = db.execute(
                select(LivermoreRun.id)
                .where(LivermoreRun.status == "queued", LivermoreRun.origin == "manual")
                .order_by(LivermoreRun.id)
                .limit(1)
            ).scalar_one_or_none()
            has_sched = db.execute(
                select(LivermoreRun.id)
                .where(
                    LivermoreRun.status == "queued",
                    LivermoreRun.origin.in_(["scheduled", "retry"]),
                )
                .limit(1)
            ).scalar_one_or_none()

            prefer_manual = manual_id is not None and (
                has_sched is None or self._last_origin == "scheduled"
            )
            order_try = ("manual", "sched") if prefer_manual else ("sched", "manual")

            for branch in order_try:
                if branch == "manual":
                    if manual_id is None:
                        continue
                    mrun = db.execute(
                        select(LivermoreRun)
                        .where(LivermoreRun.id == manual_id)
                        .with_for_update()
                    ).scalar_one_or_none()
                    if mrun is None or mrun.status != "queued":
                        continue
                    reject = quota_mod.charge_run_start(db, mrun)
                    if reject:
                        self._reject_unstarted(db, mrun, reject)
                        continue
                    token = uuid.uuid4().hex
                    mrun.status = "running"
                    mrun.owner_token = token
                    mrun.started_at = now_bj().astimezone(timezone.utc)
                    db.commit()
                    self._pending_token = token
                    self._last_origin = mrun.origin
                    return mrun.id
                else:
                    sched_id = self._retire_invalid_scheduled_queued(db, now_bj())
                    if sched_id is None:
                        continue
                    # _retire_invalid_scheduled_queued 已在当前事务内锁定父 LivermorePool 与子 LivermoreRun FOR UPDATE；
                    # 若测试钩子在返回前放行了外部 PATCH，这里在真正置 running 前再次锁定父任务复核一次，确保万无一失（R2-02）
                    srun = db.execute(
                        select(LivermoreRun)
                        .where(LivermoreRun.id == sched_id)
                        .with_for_update()
                    ).scalar_one_or_none()
                    if srun is None or srun.status != "queued":
                        db.rollback()
                        continue
                    ptask = (
                        db.execute(
                            select(LivermorePool)
                            .where(LivermorePool.id == srun.pool_id)
                            .with_for_update()
                        ).scalar_one_or_none()
                        if srun.pool_id
                        else None
                    )
                    now_claim = now_bj()
                    now_utc = now_claim.astimezone(timezone.utc)
                    if (
                        ptask is None
                        or not ptask.enabled
                        or ptask.archived_at is not None
                    ):
                        srun.status = "cancelled"
                        srun.business_reason = "任务已暂停或归档，未启动执行"
                        srun.error_category = None
                        srun.retry_not_before = None
                        srun.finished_at = now_utc
                        self.service._fill_unprocessed(
                            db, srun, "任务已暂停或归档，未分析"
                        )
                        db.commit()
                        continue
                    cutoff_time = datetime.strptime(L.RETRY_CUTOFF, "%H:%M").time()
                    slot_base = (
                        srun.slot_first_at.astimezone(now_claim.tzinfo)
                        if srun.slot_first_at is not None
                        else datetime.combine(
                            srun.r_date, datetime.min.time(), tzinfo=now_claim.tzinfo
                        )
                    )
                    cutoff = datetime.combine(
                        slot_base.date(), cutoff_time, tzinfo=now_claim.tzinfo
                    )
                    if slot_base.date() < now_claim.date() or now_claim > cutoff:
                        srun.status = "failed"
                        srun.business_reason = "超过当日 21:30 截止时刻，不再启动执行"
                        srun.error_category = "not_recoverable"
                        srun.retry_not_before = None
                        srun.finished_at = now_utc
                        self.service._fill_unprocessed(
                            db, srun, "超过当日 21:30 截止时刻，未分析"
                        )
                        db.commit()
                        continue
                    reject = quota_mod.charge_run_start(db, srun)
                    if reject:
                        self._reject_unstarted(db, srun, reject)
                        continue
                    token = uuid.uuid4().hex
                    srun.status = "running"
                    srun.owner_token = token
                    srun.started_at = now_utc
                    db.commit()
                    self._pending_token = token
                    self._last_origin = srun.origin
                    return srun.id
            return None

    def _execute(self, run_id: int) -> None:
        self._assert_lock_held()
        token = getattr(self, "_pending_token", None)
        started = time.monotonic()
        counters: dict[str, Any] = {
            "members_entered_fetch": 0,
            "network_requests": 0,
            "cache_hits": 0,
            "not_updated": 0,
            "failures": 0,
            "fallback_used": 0,
            "cooldown_skips": 0,
            "cancelled_members": 0,
            "interrupted_members": 0,
            "budget_exceeded_members": 0,
            "member_errors": 0,
            # 批量预取与同日结果复用（plan §5.2）：区分“从未调用”与“已调用但全命中”
            "prefetch_batches": 0,
            "prefetch_batch_failures": 0,
            "prefetch_symbols_requested": 0,
            "prefetch_symbols_returned": 0,
            "prefetch_used": 0,
            "results_reused": 0,
            "members_computed": 0,
        }
        manifest: dict[str, Any] = {
            "pid": os.getpid(),
            "pg_lock_backend_pid": self._lock_backend_pid,
            "owner_token": token,
            "limits": {
                "upstream_min_interval": L.UPSTREAM_MIN_INTERVAL,
                "bridge_timeout": L.BRIDGE_TIMEOUT,
                "sina_total_budget": L.SINA_TOTAL_BUDGET,
                "sina_http_timeout": L.SINA_HTTP_TIMEOUT,
                "run_budget_seconds": L.RUN_BUDGET_SECONDS,
                "source_fail_threshold": L.SOURCE_FAIL_THRESHOLD,
                "source_cooldown_seconds": L.SOURCE_COOLDOWN_SECONDS,
                "analysis_concurrency": L.ANALYSIS_CONCURRENCY,
                "gm_batch_size": L.GM_BATCH_SIZE,
                "gm_batch_timeout": L.GM_BATCH_TIMEOUT,
            },
            "counters": counters,
            "limiter_starts": self.limiter.starts,
        }
        stop_mode: str | None = None
        snapshot: list = []
        try:
            with self._owner_session() as db:
                run = db.get(LivermoreRun, run_id)
                if run is None or run.status != "running" or run.owner_token != token:
                    raise LostOwnership("run not owned at execute start")
                snapshot = list(run.members_snapshot or [])
                r_date, d_date = run.r_date.isoformat(), run.d_date.isoformat()
                ps = run.params_snapshot or {}
                if ps.get("kind"):
                    kind = ps["kind"]
                else:
                    pool_obj = (
                        db.get(LivermorePool, run.pool_id) if run.pool_id else None
                    )
                    kind = pool_obj.kind if pool_obj else "stock"
            cal = self.calendar.get_for_run_dates(
                date.fromisoformat(r_date),
                date.fromisoformat(d_date),
            )
            live_counts = {"matched": 0, "unmatched": 0, "unavailable": 0}
            rule_version = rule_version_for(kind)
            reused: dict[tuple[str, str], dict] = {}
            prefetched: dict[tuple[str, str], list[dict]] = {}
            chunk_plan: dict = {}
            if cal is not None and snapshot:
                try:
                    reused, chunk_plan, pre_stop = self._prepare_inputs(
                        run_id,
                        token,
                        snapshot,
                        r_date,
                        d_date,
                        cal,
                        rule_version,
                        counters,
                        started,
                    )
                except LostOwnership:
                    raise
                except Exception:
                    # 预取/复用只是加速路径；异常时全部回到逐只路径，不影响裁决
                    logger.warning(
                        "run=%s prepare inputs failed, fallback per-member",
                        run_id,
                        exc_info=True,
                    )
                    reused, chunk_plan, pre_stop = {}, {}, None
                if pre_stop:
                    stop_mode = pre_stop
            for i, member in enumerate(snapshot):
                if stop_mode:
                    break
                self._assert_lock_held()
                if self._stop.is_set():
                    stop_mode = "server_stopping"
                    break
                if time.monotonic() - started > L.RUN_BUDGET_SECONDS:
                    stop_mode = "budget_exceeded"
                    break
                with self._owner_session() as db:
                    run = db.get(LivermoreRun, run_id)
                    if (
                        run is None
                        or run.status != "running"
                        or run.owner_token != token
                    ):
                        raise LostOwnership("run ownership lost before member")
                    if run.cancel_requested:
                        stop_mode = "user_cancelled"
                        break
                mkey = (member["exchange"], member["code"])
                if mkey in chunk_plan and mkey not in reused:
                    plan_ws, plan_chunk = chunk_plan[mkey]
                    for ck in plan_chunk:
                        chunk_plan.pop(ck, None)
                    pf_stop = self._prefetch_chunk(
                        run_id,
                        token,
                        plan_ws,
                        plan_chunk,
                        d_date,
                        counters,
                        started,
                        prefetched,
                    )
                    if pf_stop:
                        stop_mode = pf_stop
                        break
                try:
                    if mkey in reused:
                        outcome = reused[mkey]
                        counters["results_reused"] += 1
                    else:
                        outcome = self._analyze_member(
                            member,
                            kind,
                            r_date,
                            d_date,
                            cal,
                            counters,
                            prefetched_bars=prefetched.pop(mkey, None),
                        )
                        counters["members_computed"] += 1
                except LostOwnership:
                    raise
                except Exception:
                    # R1-02：单标的异常隔离为当前证券 unavailable，不吞整批，不向用户暴露内部异常名或堆栈
                    logger.warning(
                        "run=%s member=%s.%s isolated error",
                        run_id,
                        member.get("exchange"),
                        member.get("code"),
                        exc_info=True,
                    )
                    counters["member_errors"] += 1
                    outcome = {
                        **unavailable_result(
                            "单标的行情或指标计算异常，暂无法判断",
                            rule_id="member_error",
                        ),
                        "source": None,
                        "snapshot_id": None,
                        "input_hash": None,
                        "reason_key": "member_error",
                    }
                oc = outcome["outcome"]
                if oc in live_counts:
                    live_counts[oc] += 1
                self._assert_lock_held()
                with self._owner_session() as db:
                    res = db.execute(
                        update(LivermoreRun)
                        .where(
                            LivermoreRun.id == run_id,
                            LivermoreRun.status == "running",
                            LivermoreRun.owner_token == token,
                            _lock_guard_clause(self._lock_backend_pid),
                        )
                        .values(
                            progress_done=i + 1,
                            matched_count=live_counts["matched"],
                            unmatched_count=live_counts["unmatched"],
                            unavailable_count=live_counts["unavailable"],
                        )
                    )
                    if res.rowcount == 0:
                        db.rollback()
                        raise LostOwnership("progress update matched 0 rows")
                    self._upsert_result(db, run_id, i, member, outcome)
                    db.commit()
            self._finalize(
                run_id, token, snapshot, stop_mode, counters, manifest, started
            )
        except LostOwnership as exc:
            logger.warning("run=%s lost ownership (%s), stop writing", run_id, exc)
            if self._lock_conn is not None:
                raise
        except Exception:
            logger.warning("run=%s outer execute error", run_id, exc_info=True)
            try:
                self._finalize(
                    run_id,
                    token,
                    snapshot,
                    "unexpected_error",
                    counters,
                    manifest,
                    started,
                )
            except LostOwnership:
                if self._lock_conn is not None:
                    raise
            except Exception:
                logger.warning("run=%s finalize failed", run_id, exc_info=True)

    @staticmethod
    def _window_start(asset_type: str, r_date: str, cal: list[str]) -> str:
        if asset_type == "stock":
            ws = stock_fetch_start(date.fromisoformat(r_date), cal)
            if ws is None:
                ws = (date.fromisoformat(r_date) - timedelta(days=520)).isoformat()
            return ws
        return (
            date.fromisoformat(r_date) - timedelta(days=ETF_DAILY_LOOKBACK_DAYS)
        ).isoformat()

    def _prepare_inputs(
        self,
        run_id: int,
        token: str | None,
        snapshot: list,
        r_date: str,
        d_date: str,
        cal: list[str],
        rule_version: str,
        counters: dict,
        started: float,
    ) -> tuple[dict, dict, str | None]:
        """同日结果复用 + 批量 GM 预取计划（plan §5.2）。不改变裁决路径，只减少重复取数与计算。

        复用条件：已存在的有效成功快照内容摘要（含交易所/代码/来源/窗口/R/D/字段版本）、
        规则版本、名称与类型均相同的已持久结果。
        """
        ws_cache: dict[str, str] = {}
        identities: list[dict] = []
        for m in snapshot:
            at = m["asset_type"]
            if at not in ws_cache:
                ws_cache[at] = self._window_start(at, r_date, cal)
            ident = MarketGateway.identity_for(
                m["exchange"], m["code"], r_date, d_date, ws_cache[at]
            )
            ident["asset_type"] = at
            identities.append(ident)
        snap_idx = self.gateway.fresh_snapshot_index(identities)

        reused: dict[tuple[str, str], dict] = {}
        hashes = sorted({v["content_hash"] for v in snap_idx.values()})
        if hashes:
            with SessionLocal() as db:
                rows = (
                    db.execute(
                        select(LivermoreResult)
                        .options(undefer(LivermoreResult.chart_body))
                        .join(LivermoreRun, LivermoreRun.id == LivermoreResult.run_id)
                        .where(
                            LivermoreResult.input_hash.in_(hashes),
                            LivermoreResult.run_id != run_id,
                            LivermoreRun.rule_version == rule_version,
                            LivermoreRun.r_date == date.fromisoformat(r_date),
                            LivermoreRun.d_date == date.fromisoformat(d_date),
                        )
                        .order_by(LivermoreResult.id.desc())
                    )
                    .scalars()
                    .all()
                )
                by_hash: dict[tuple, LivermoreResult] = {}
                for r in rows:
                    k = (r.input_hash, r.exchange, r.code, r.name, r.asset_type)
                    by_hash.setdefault(k, r)
                for m in snapshot:
                    key = (m["exchange"], m["code"])
                    si = snap_idx.get(key)
                    if si is None:
                        continue
                    src = by_hash.get(
                        (
                            si["content_hash"],
                            m["exchange"],
                            m["code"],
                            m.get("name", m["code"]),
                            m["asset_type"],
                        )
                    )
                    if src is None:
                        continue
                    if src.chart_body is None and chart_mod.wants_chart(
                        src.outcome,
                        src.fail_count
                        if src.fail_count is not None
                        else chart_mod.fail_count(src.outcome, src.conditions),
                    ):
                        # 旧版本生成、没有保存走势的命中/接近命中结果：重新计算（快照在库，不取数）
                        continue
                    reused[key] = {
                        "outcome": src.outcome,
                        "primary_reason": src.primary_reason,
                        "primary_rule_id": src.primary_rule_id,
                        "conditions": json.loads(json.dumps(src.conditions or [])),
                        "metrics": json.loads(json.dumps(src.metrics or {})),
                        "reference_plan": json.loads(json.dumps(src.reference_plan))
                        if src.reference_plan
                        else None,
                        "score": src.score,
                        "data_asof": src.data_asof.isoformat()
                        if src.data_asof
                        else None,
                        "weekly_asof": src.weekly_asof.isoformat()
                        if src.weekly_asof
                        else None,
                        "weekly_partial": bool(src.weekly_partial),
                        "source": src.source,
                        "input_hash": src.input_hash,
                        "snapshot_id": src.input_snapshot_id,
                        "fail_count": src.fail_count,
                        "chart_body": src.chart_body,
                    }

        # 批量预取：既无复用结果、也无有效快照、也未命中 60 秒失败短缓存的成员
        groups: dict[str, list[tuple[str, str]]] = {}
        for m, ident in zip(snapshot, identities):
            key = (m["exchange"], m["code"])
            if key in reused or key in snap_idx:
                continue
            base = {k: v for k, v in ident.items() if k != "asset_type"}
            if self.gateway.has_recent_failure(base):
                continue
            groups.setdefault(ident["window_start"], []).append(key)
        # 懒取计划：每个成员映射到其所在批（同一 list 对象）。_execute 处理到该批第一个成员时才发
        # 一次批量请求，成员分析后即释放，内存只积压一批（全市场 5200 只不会一次读入内存）。
        chunk_plan: dict[tuple[str, str], tuple[str, list[tuple[str, str]]]] = {}
        for ws, keys in groups.items():
            if len(keys) < 2:
                # 单只不值得批量：直接走逐只路径，避免批量失败/超时后对同一请求再发一次
                continue
            for i in range(0, len(keys), L.GM_BATCH_SIZE):
                chunk = keys[i : i + L.GM_BATCH_SIZE]
                if len(chunk) < 2:
                    continue
                for k in chunk:
                    chunk_plan[k] = (ws, chunk)
        return reused, chunk_plan, None

    def _prefetch_chunk(
        self,
        run_id: int,
        token: str | None,
        ws: str,
        chunk: list[tuple[str, str]],
        d_date: str,
        counters: dict,
        started: float,
        prefetched: dict,
    ) -> str | None:
        """取一批 GM 日线放入 prefetched；返回停止原因（取消/预算/停机）或 None。"""
        self._assert_lock_held()
        if self._stop.is_set():
            return "server_stopping"
        if time.monotonic() - started > L.RUN_BUDGET_SECONDS:
            return "budget_exceeded"
        with self._owner_session() as db:
            run = db.get(LivermoreRun, run_id)
            if run is None or run.status != "running" or run.owner_token != token:
                raise LostOwnership("run ownership lost during prefetch")
            if run.cancel_requested:
                return "user_cancelled"
        syms = [f"{ex}.{code}" for ex, code in chunk]
        res = self.gm.history_batch(syms, ws, d_date)
        if res.get("network_called"):
            counters["prefetch_batches"] += 1
            counters["network_requests"] += 1
        counters["prefetch_symbols_requested"] += len(chunk)
        if res["status"] != "ok":
            counters["prefetch_batch_failures"] += 1
            return None
        for (ex, code), sym in zip(chunk, syms):
            bars = res["by_symbol"].get(sym)
            if bars:
                prefetched[(ex, code)] = bars
                counters["prefetch_symbols_returned"] += 1
        return None

    def _analyze_member(
        self,
        member: dict,
        kind: str,
        r_date: str,
        d_date: str,
        cal: list[str] | None,
        counters: dict,
        prefetched_bars: list[dict] | None = None,
    ) -> dict:
        ex, code, at = member["exchange"], member["code"], member["asset_type"]
        name = member.get("name", code)
        if cal is None:
            return {
                **unavailable_result("交易日历不可用，暂无法判断", rule_id="calendar"),
                "source": None,
                "snapshot_id": None,
                "input_hash": None,
                "reason_key": "calendar_unavailable",
            }
        ws = self._window_start(at, r_date, cal)
        fetch = self.gateway.fetch_daily(
            exchange=ex,
            code=code,
            asset_type=at,
            r_date=r_date,
            d_date=d_date,
            window_start=ws,
            session_factory=self._owner_session,
            prefetched_bars=prefetched_bars,
        )
        for k in (
            "network_requests",
            "cache_hits",
            "not_updated",
            "failures",
            "fallback_used",
            "cooldown_skips",
            "prefetch_used",
        ):
            counters[k] += fetch.get("counters", {}).get(k, 0)
        counters["members_entered_fetch"] += fetch.get("counters", {}).get(
            "entered_fetch", 0
        )
        if fetch["status"] != "ok":
            return {
                **unavailable_result(
                    fetch.get("detail", "取数失败，暂无法判断"), rule_id="data_fetch"
                ),
                "unavailable_reason": fetch.get("reason"),
                "source": None,
                "snapshot_id": None,
                "input_hash": None,
                "reason_key": fetch.get("reason"),
            }
        bars = fetch["bars"]
        # R1-02：在窗口派生与周线聚合前执行输入质量门，防止缺字段/NaN/Inf 在周聚合阶段抛出异常
        if at == "stock":
            bars_upto_d = [
                b
                for b in bars
                if isinstance(b.get("trade_date"), str) and b["trade_date"] <= d_date
            ]
            q_err = validate_bars(bars_upto_d, require_amount=False)
            if q_err is not None:
                return {
                    **unavailable_result(
                        f"行情数据异常：{q_err}", rule_id="input_quality"
                    ),
                    "source": fetch["provider"],
                    "snapshot_id": fetch.get("snapshot_id"),
                    "input_hash": fetch.get("input_hash"),
                    "reason_key": "input_quality",
                }
            win = derive_stock_windows(bars_upto_d, r_date, d_date, cal)
            result = stock_engine.analyze_stock(
                name=name,
                daily_bars=win["daily"],
                weekly_bars=win["weekly"],
                expected_d=d_date,
                weekly_asof=win["weekly_asof"],
                source=fetch["provider"],
            )
            chart_src = win["daily"]
        else:
            daily_start = (
                date.fromisoformat(r_date) - timedelta(days=ETF_DAILY_LOOKBACK_DAYS)
            ).isoformat()
            daily_win = [
                b
                for b in bars
                if isinstance(b.get("trade_date"), str)
                and daily_start <= b["trade_date"] <= d_date
            ]
            q_err = validate_bars(daily_win, require_amount=True)
            if q_err is not None:
                return {
                    **unavailable_result(
                        f"行情数据异常：{q_err}", rule_id="input_quality"
                    ),
                    "source": fetch["provider"],
                    "snapshot_id": fetch.get("snapshot_id"),
                    "input_hash": fetch.get("input_hash"),
                    "reason_key": "input_quality",
                }
            win = derive_etf_windows(daily_win, r_date, d_date, cal)
            result = etf_engine.analyze_etf(
                name=name,
                daily_bars=win["daily"],
                expected_d=d_date,
                weekly_asof=win["weekly_asof"],
                weekly_partial=win["weekly_partial"],
                source=fetch["provider"],
            )
            chart_src = win["daily"]
        self._attach_chart(result, kind_of=("stock" if at == "stock" else "etf"), daily=chart_src)
        result["snapshot_id"] = fetch.get("snapshot_id")
        result["input_hash"] = fetch.get("input_hash")
        result["reason_key"] = result.get("unavailable_reason")
        return result

    @staticmethod
    def _attach_chart(result: dict, *, kind_of: str, daily: list[dict]) -> None:
        """未通过规则数 + 走势（仅命中与“仅差 1–2 项”）；与裁决同一输入窗口，前端不重算。"""
        fc = chart_mod.fail_count(result.get("outcome"), result.get("conditions"))
        result["fail_count"] = fc
        if chart_mod.wants_chart(result.get("outcome"), fc):
            result["chart_body"] = chart_mod.encode_chart(
                chart_mod.build_chart(kind_of, daily)
            )

    @staticmethod
    def _upsert_result(
        db, run_id: int, order: int, member: dict, outcome: dict
    ) -> None:
        existing = db.execute(
            select(LivermoreResult).where(
                LivermoreResult.run_id == run_id,
                LivermoreResult.exchange == member["exchange"],
                LivermoreResult.code == member["code"],
            )
        ).scalar_one_or_none()
        fields = dict(
            pool_order=order,
            name=member.get("name", member["code"]),
            asset_type=member["asset_type"],
            outcome=outcome["outcome"],
            primary_reason=outcome.get("primary_reason"),
            primary_rule_id=outcome.get("primary_rule_id"),
            conditions=outcome.get("conditions", []),
            metrics=outcome.get("metrics", {}),
            reference_plan=outcome.get("reference_plan"),
            score=outcome.get("score"),
            data_asof=date.fromisoformat(outcome["data_asof"])
            if outcome.get("data_asof")
            else None,
            weekly_asof=date.fromisoformat(outcome["weekly_asof"])
            if outcome.get("weekly_asof")
            else None,
            weekly_partial=bool(outcome.get("weekly_partial")),
            source=outcome.get("source"),
            input_hash=outcome.get("input_hash"),
            input_snapshot_id=outcome.get("snapshot_id"),
            fail_count=outcome.get("fail_count", chart_mod.fail_count(
                outcome["outcome"], outcome.get("conditions")
            )),
            chart_body=outcome.get("chart_body"),
        )
        if existing is None:
            db.add(
                LivermoreResult(
                    run_id=run_id,
                    exchange=member["exchange"],
                    code=member["code"],
                    **fields,
                )
            )
        else:
            for k, v in fields.items():
                setattr(existing, k, v)

    def _finalize(
        self,
        run_id: int,
        token: str | None,
        snapshot: list,
        stop_mode: str | None,
        counters: dict,
        manifest: dict,
        started: float,
    ) -> None:
        self._assert_lock_held()
        with self._owner_session() as db:
            db.autoflush = False
            run = db.get(LivermoreRun, run_id)
            if run is None or run.owner_token != token or run.status != "running":
                raise LostOwnership("run not owned in finalize")

            if stop_mode == "budget_exceeded":
                added = self.service._fill_unprocessed(
                    db, run, "运行预算用完，未分析", rule_id="budget_exceeded"
                )
                counters["budget_exceeded_members"] = added
            elif stop_mode == "user_cancelled":
                added = self.service._fill_unprocessed(
                    db, run, "已取消，未分析", rule_id="not_processed"
                )
                counters["cancelled_members"] = added
            elif stop_mode == "server_stopping":
                added = self.service._fill_unprocessed(
                    db, run, "服务关闭中断，未分析", rule_id="not_processed"
                )
                counters["interrupted_members"] = added
            elif stop_mode == "unexpected_error":
                self.service._fill_unprocessed(
                    db, run, "运行异常中断，暂无法判断", rule_id="run_error"
                )
            else:
                self.service._fill_unprocessed(
                    db, run, "未执行分析", rule_id="not_processed"
                )

            matched, unmatched, unavailable, done_cnt = (
                self.service.recount_run_results(db, run)
            )
            results = (
                db.execute(
                    select(LivermoreResult).where(LivermoreResult.run_id == run_id)
                )
                .scalars()
                .all()
            )

            reason_keys = {
                r.primary_rule_id for r in results if r.outcome == "unavailable"
            }
            recoverable = bool(
                reason_keys
                & {
                    "data_fetch",
                    "calendar",
                    "not_processed",
                    "budget_exceeded",
                    "run_error",
                }
            )

            if stop_mode == "user_cancelled":
                run.status = "cancelled"
                run.business_reason = "用户取消"
                run.error_category = None
            elif stop_mode == "server_stopping":
                run.status = "interrupted"
                run.business_reason = "服务关闭中断，恢复后可按规则补跑"
                run.error_category = "recoverable"
            else:
                if matched + unmatched == run.total_count:
                    run.status = "completed"
                    run.error_category = None
                elif matched + unmatched > 0:
                    run.status = "partial"
                    run.error_category = (
                        "recoverable" if recoverable else "not_recoverable"
                    )
                else:
                    run.status = "failed"
                    run.error_category = (
                        "recoverable" if recoverable else "not_recoverable"
                    )
                if stop_mode == "budget_exceeded":
                    run.business_reason = "单次运行达到 20 分钟预算上限"
                elif stop_mode == "unexpected_error":
                    run.business_reason = "运行异常中断，请稍后重试"
                elif any(
                    r.primary_rule_id == "data_fetch"
                    and "尚未更新" in (r.primary_reason or "")
                    for r in results
                ):
                    run.business_reason = "等待当日数据更新"

            run.finished_at = now_bj().astimezone(timezone.utc)
            manifest["stop_mode"] = stop_mode
            manifest["counters"] = counters
            manifest["breaker"] = self.breaker.state()
            manifest["wall_seconds"] = round(time.monotonic() - started, 2)
            manifest["limiter_starts_end"] = self.limiter.starts
            manifest["limiter_min_launch_gap_s"] = self.limiter.min_launch_gap
            manifest["limiter_max_in_flight"] = self.limiter.max_in_flight
            manifest["breaker_state"] = self.breaker.state()
            manifest["finished_at"] = run.finished_at.isoformat()
            run.execution_manifest = manifest
            self._set_retry(db, run)

            self._assert_lock_held()
            res = db.execute(
                update(LivermoreRun)
                .where(
                    LivermoreRun.id == run_id,
                    LivermoreRun.status == "running",
                    LivermoreRun.owner_token == token,
                    _lock_guard_clause(self._lock_backend_pid),
                )
                .values(
                    status=run.status,
                    matched_count=matched,
                    unmatched_count=unmatched,
                    unavailable_count=unavailable,
                    progress_done=done_cnt,
                    business_reason=run.business_reason,
                    error_category=run.error_category,
                    finished_at=run.finished_at,
                    execution_manifest=manifest,
                    retry_not_before=run.retry_not_before,
                )
            )
            if res.rowcount == 0:
                db.rollback()
                raise LostOwnership("finalize update matched 0 rows")
            db.commit()
            logger.info(
                "run=%s finalized status=%s m/u/ua=%s/%s/%s wall=%.1fs",
                run_id,
                run.status,
                matched,
                unmatched,
                unavailable,
                manifest["wall_seconds"],
            )
