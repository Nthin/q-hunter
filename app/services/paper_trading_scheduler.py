"""模拟交易每日调度器。

每个交易日在执行窗口内自动对所有 active 会话执行 execute_daily。
重启时自动补执行缺失的交易日（最多回补 max_backfill_days 天）。
"""

from __future__ import annotations

from concurrent.futures import Future
import logging
import time as time_module
from datetime import date, datetime, timedelta
from datetime import time as time_type
from threading import Event, Lock, Thread
from typing import Any
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.db.engine import SessionLocal
from app.db.models import PaperDailySnapshot, PaperTradingSession
from app.services.data.akshare_provider import AkshareProvider
from app.services.paper_trading_order_gate import get_order_execution_gate
from app.services.paper_trading_service import PaperTradingService

logger = logging.getLogger("paper_trading.scheduler")

_CST = ZoneInfo("Asia/Shanghai")
_POLL_INTERVAL_SECONDS = 60
_STANDBY_MAX_SLEEP_SECONDS = 1800

_SCHEDULER: PaperTradingScheduler | None = None
_SCHEDULER_LOCK = Lock()


class PaperTradingScheduler:
    """模拟交易每日调度器（守护线程）。"""

    def __init__(self) -> None:
        self._stop_event = Event()
        self._thread: Thread | None = None
        self._provider = AkshareProvider()
        self._trade_calendar_cache: list[str] = []
        self._calendar_cache_date: str = ""
        self._today_executed: set[tuple[int, str]] = set()
        self._intraday_executed: set[tuple[int, str]] = set()
        self._executed_lock = Lock()  # 保护 _today_executed / _intraday_executed
        self._intraday_runtime_enabled = True
        self._last_recovery_date: str = ""
        self._last_candidate_snapshot_warmup_date: str = ""
        self._last_dragon_tiger_refresh_date: str = ""
        self._dragon_tiger_premarket_refresh: dict[str, Any] = {}
        self._candidate_snapshot_warmup_thread: Thread | None = None
        self._last_late_warmup_attempt_at: float = 0.0
        self._last_decision_snapshot_retention_date: str = ""
        self._tick_in_progress = False
        self._tick_started_at: datetime | None = None
        self._tick_completed_at: datetime | None = None
        self._intraday_lock = Lock()
        self._intraday_future: Future[None] | None = None
        self._intraday_worker_started_at: datetime | None = None
        self._intraday_worker_completed_at: datetime | None = None
        self._intraday_worker_last_error: str | None = None
        self._intraday_busy_slots: set[str] = set()
        self._intraday_receipts: dict[int, dict[str, Any]] = {}
        self._intraday_worker_last_profile: dict[str, Any] | None = None

        # daily execution worker（异步线程 + 超时检测）
        self._daily_lock = Lock()
        self._daily_future: Future[None] | None = None
        self._daily_worker_started_at: datetime | None = None
        self._daily_worker_completed_at: datetime | None = None
        self._daily_worker_last_error: str | None = None
        # 耗时观测：只计「决策执行」一段（execute_daily），收盘后分钟线预热
        # 已移到独立线程，见 _predownload_last_profile。
        self._daily_worker_last_profile: dict[str, Any] | None = None

        # 收盘后分钟线预热：独立 daemon 线程 + Future，不占用 daily worker 生命周期。
        # 它只写 minute_bars 缓存，与账户/订单/台账/快照零耦合，不应推迟当日结算。
        self._predownload_lock = Lock()
        self._predownload_future: Future[None] | None = None
        self._predownload_started_at: datetime | None = None
        self._predownload_completed_at: datetime | None = None
        self._predownload_last_error: str | None = None
        self._predownload_last_profile: dict[str, Any] | None = None

        # 账户级 profit sweep 结算 / 提现过期 / Phase2 变现
        self._last_sweep_settle_attempt_date: str = ""
        self._last_sweep_settle_result: dict[str, Any] | None = None
        # 结算被下单段阻塞的观测：首次拿不到下单门的时点与累计时长
        self._sweep_settle_blocked_since: datetime | None = None
        self._last_sweep_settle_blocked_seconds: float | None = None
        self._withdrawal_expired_dates: set[str] = set()
        self._realization_lock = Lock()
        self._last_realization_result: dict[str, Any] | None = None
        self._last_realization_at: datetime | None = None

        # 缓存 phase，避免 get_runtime_status 触发外部 IO
        self._cached_phase: str = "standby_market_closed"

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = Thread(
            target=self._run_loop, name="paper-trading-scheduler", daemon=True
        )
        self._thread.start()
        logger.info("模拟交易调度器已启动")

    def shutdown(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            if self._thread.is_alive():
                logger.warning("调度器线程未在 10s 内退出，可能存在幽灵线程")
            else:
                self._thread = None
        logger.info("模拟交易调度器已关闭")

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def intraday_enabled(self) -> bool:
        return self._intraday_runtime_enabled

    def set_intraday_enabled(self, enabled: bool) -> bool:
        if not enabled:
            logger.warning("盘中模拟交易已改为默认常开，忽略停用请求")
        self._intraday_runtime_enabled = True
        return self._intraday_runtime_enabled

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------

    def _run_loop(self) -> None:
        # 启动时立即做一次重启恢复（带超时保护，避免阻塞主循环）
        try:
            recovery_thread = Thread(
                target=self._recover_missed,
                name="scheduler-recovery",
                daemon=True,
            )
            recovery_thread.start()
            recovery_thread.join(timeout=120)
            if recovery_thread.is_alive():
                logger.warning("调度器重启恢复超时（120s），跳过恢复直接进入调度循环")
        except Exception:
            logger.exception("调度器重启恢复失败")

        while not self._stop_event.is_set():
            try:
                self._tick()
            except Exception:
                logger.exception("调度器 tick 异常")
            self._stop_event.wait(self._sleep_interval_seconds())

    def _tick(self) -> None:
        """单次检查：是否在执行窗口内，且有 active 会话待执行。"""
        now_cst = datetime.now(_CST)
        self._tick_in_progress = True
        self._tick_started_at = now_cst
        try:
            today_str = now_cst.date().isoformat()

            # 缓存 phase，避免 get_runtime_status 触发外部 IO
            self._cached_phase = self._current_runtime_phase(now_cst)

            # 日期变化时清空当日已执行记录
            if self._calendar_cache_date != today_str:
                with self._executed_lock:
                    self._today_executed.clear()
                    self._intraday_executed.clear()

            # 判断当前是否交易日
            trade_date = self._get_trade_date(today_str)
            if trade_date is None:
                return

            if self._last_candidate_snapshot_warmup_date != trade_date:
                current_minutes = now_cst.hour * 60 + now_cst.minute
                if current_minutes < 9 * 60 + 20:
                    # 放到独立线程执行，避免外部 API 卡死主调度循环
                    warmup_thread = self._candidate_snapshot_warmup_thread
                    if warmup_thread is None or not warmup_thread.is_alive():
                        warmup_thread = Thread(
                            target=self._run_premarket_warmup,
                            args=(trade_date,),
                            name="scheduler-warmup",
                            daemon=True,
                        )
                        self._candidate_snapshot_warmup_thread = warmup_thread
                        warmup_thread.start()
                        warmup_thread.join(timeout=120)
                        if warmup_thread.is_alive():
                            logger.warning(
                                "策略组候选快照盘前预热超时（120s），保留原线程，不重复启动"
                            )
                elif current_minutes < 15 * 60 + 35:
                    # 错过 09:20 盘前窗口（例如盘中才重启恢复）时检查当日快照是否缺失；
                    # 若已齐全只补记状态，若缺失则后台异步补建，避免盘中整日空转。
                    self._maybe_recover_missing_candidate_snapshots(trade_date)

            # 每个交易日盘前一次性 retention（与 candidate warmup 同窗口，避免占用盘中 IO）
            if self._last_decision_snapshot_retention_date != trade_date:
                current_minutes = now_cst.hour * 60 + now_cst.minute
                if current_minutes < 9 * 60 + 20:
                    if self._run_decision_snapshot_retention(trade_date):
                        self._last_decision_snapshot_retention_date = trade_date

            # 每日运行一次恢复检查（补执行历史缺失交易日）
            # 放到独立线程执行，避免 execute_daily 卡死主调度循环
            if self._last_recovery_date != today_str:
                self._last_recovery_date = today_str
                recovery_thread = Thread(
                    target=self._recover_missed,
                    name="scheduler-daily-recovery",
                    daemon=True,
                )
                recovery_thread.start()
                recovery_thread.join(timeout=120)
                if recovery_thread.is_alive():
                    logger.warning("每日恢复检查超时（120s），跳过本轮")

            # 提现申请过期：交易日盘中窗口首次进入即执行，不依赖 intraday_runtime 开关
            if self._is_in_intraday_session(now_cst):
                self._expire_pending_withdrawals_once(trade_date)

            # 判断是否在执行窗口
            if self._intraday_runtime_enabled and self._is_in_intraday_session(now_cst):
                self._execute_active_sessions_intraday(now_cst)

            # 账户级 profit sweep 结算：独立步骤，不依赖 active 会话
            # 交易日、≥15:30、下单段未占用下单门、同日持续重试
            self._maybe_run_sweep_settlement(trade_date, now_cst)

            # Phase 2 变现执行器：仅配置启用时在卖出窗口运行（默认关闭）
            self._maybe_run_realization_executor(trade_date, now_cst)

            if not self._is_in_execute_window(now_cst):
                return

            # 执行所有 active 会话（异步线程，避免阻塞主调度循环）
            self._execute_active_sessions_async(trade_date)
        finally:
            self._tick_completed_at = datetime.now(_CST)
            self._tick_in_progress = False

    # ------------------------------------------------------------------
    # 重启恢复
    # ------------------------------------------------------------------

    def _recover_missed(self) -> None:
        """重启恢复：检查 active 会话是否有缺失的交易日未执行，逐日补执行。"""
        db = SessionLocal()
        try:
            active_sessions = (
                db.query(PaperTradingSession)
                .filter(PaperTradingSession.status == "active")
                .order_by(PaperTradingSession.created_at.asc())
                .all()
            )
            active_sessions = self._select_runnable_sessions(active_sessions)
            if not active_sessions:
                logger.info("调度器恢复检查：无 active 会话")
                return

            now_cst = datetime.now(_CST)
            today_str = now_cst.date().isoformat()

            for session in active_sessions:
                # 仅在执行窗口结束后，才把今天纳入补执行范围
                now_cst = datetime.now(_CST)
                target_minutes = (
                    settings.paper_trading_execute_hour * 60
                    + settings.paper_trading_execute_minute
                )
                current_minutes = now_cst.hour * 60 + now_cst.minute
                past_window = current_minutes >= target_minutes + 25
                missed = self._get_missed_dates(
                    db, session, today_str, include_today=past_window
                )
                if not missed:
                    continue
                logger.info(
                    "会话 %d 需补执行 %d 个交易日: %s",
                    session.id,
                    len(missed),
                    missed,
                )
                svc = PaperTradingService(db)
                for td in missed:
                    try:
                        result = svc.daily.execute_daily(session.id, td)
                        logger.info(
                            "会话 %d 补执行 %s 完成: %s",
                            session.id,
                            td,
                            result,
                        )
                    except Exception:
                        db.rollback()
                        logger.exception("会话 %d 补执行 %s 失败", session.id, td)
                        break  # 某日失败则停止继续补执行该会话
        finally:
            db.close()

    def _get_missed_dates(
        self,
        db: Any,
        session: PaperTradingSession,
        today_str: str,
        *,
        include_today: bool = False,
    ) -> list[str]:
        """计算会话缺失的交易日列表。"""
        # 确定起始日期：优先从已有 snapshot 推断，避免依赖 last_daily_executed_at 的语义
        latest_snapshot_date = (
            db.query(PaperDailySnapshot.trade_date)
            .filter(PaperDailySnapshot.session_id == session.id)
            .order_by(PaperDailySnapshot.trade_date.desc())
            .limit(1)
            .scalar()
        )
        if latest_snapshot_date is not None:
            # 从最新 snapshot 的下一天开始
            start = (
                date.fromisoformat(latest_snapshot_date) + timedelta(days=1)
            ).isoformat()
        elif session.started_at is not None:
            start = session.started_at.astimezone(_CST).date().isoformat()
        else:
            return []

        if start > today_str:
            return []

        # 获取交易日历
        calendar = self._load_trade_calendar(start, today_str)
        if not calendar:
            return []

        # 排除今天（今天的执行由正常 tick 处理）和已有 snapshot 的日期
        existing_dates = {
            row.trade_date
            for row in db.query(PaperDailySnapshot.trade_date)
            .filter(PaperDailySnapshot.session_id == session.id)
            .all()
        }

        if include_today:
            missed = [d for d in calendar if d <= today_str and d not in existing_dates]
        else:
            missed = [d for d in calendar if d < today_str and d not in existing_dates]

        # 限制最大回补天数
        max_backfill = settings.paper_trading_max_backfill_days
        if len(missed) > max_backfill:
            missed = missed[-max_backfill:]

        return missed

    # ------------------------------------------------------------------
    # 每日执行
    # ------------------------------------------------------------------

    def _expire_pending_withdrawals_once(self, trade_date: str) -> None:
        """每个交易日盘中窗口首次进入时过期未确认提现申请。"""
        if trade_date in self._withdrawal_expired_dates:
            return
        db = SessionLocal()
        try:
            from app.services.paper_trading_sweep import ProfitSweepService

            result = ProfitSweepService(db).expire_pending_withdrawals()
            self._withdrawal_expired_dates.add(trade_date)
            expired = result.get("expired") or []
            if expired:
                logger.info(
                    "profit sweep 提现申请已过期: trade_date=%s count=%d ids=%s",
                    trade_date,
                    len(expired),
                    expired,
                )
        except Exception:
            logger.exception("profit sweep 提现过期处理失败 trade_date=%s", trade_date)
        finally:
            db.close()

    def _maybe_run_sweep_settlement(self, trade_date: str, now_cst: datetime) -> None:
        """独立结算步骤：≥15:30 即尝试账户级结算，只与下单段互斥。

        不依赖 active 会话；订单静默 / 幂等由 ProfitSweepService.settle 内部处理。
        同日未成功则持续重试（不把 attempt 记为已结算）。

        不再以"daily worker 空闲"为前置：该粒度等于整个日级线程生命周期，会把只读
        评估段与收盘后分钟线预热也算成不可结算，worker 挂起时当日结算被永久跳过，
        且 `_recover_missed` 的补执行下单本就落在该门禁之外。真正需要互斥的下单段
        由账户级下单门保证（见 ``paper_trading_order_gate``）。
        """
        current_minutes = now_cst.hour * 60 + now_cst.minute
        if current_minutes < 15 * 60 + 30:
            return

        # 仍需刷新：清理已完成的 daily future 并记录线程异常（不再作为结算前置）
        self._refresh_daily_worker_state(now_cst)

        # 避免同一分钟内疯狂重试：仅记录最近结果，仍允许后续 tick 重试
        db = SessionLocal()
        try:
            from app.services.paper_trading_realization import RealizationExecutor
            from app.services.paper_trading_sweep import (
                ProfitSweepService,
                resolve_account_id,
            )

            # 对账会改写台账 realization_inflight（进而影响 capital_hold），与 settle
            # 一并纳入下单门临界区；settle 内层为同线程可重入获取。
            gate = get_order_execution_gate(resolve_account_id())
            with gate.try_hold_for_settlement("scheduler_sweep_settle") as acquired:
                if not acquired:
                    if self._sweep_settle_blocked_since is None:
                        self._sweep_settle_blocked_since = now_cst
                    self._last_sweep_settle_blocked_seconds = (
                        now_cst - self._sweep_settle_blocked_since
                    ).total_seconds()
                    return
                if self._sweep_settle_blocked_since is not None:
                    self._last_sweep_settle_blocked_seconds = (
                        now_cst - self._sweep_settle_blocked_since
                    ).total_seconds()
                    logger.info(
                        "profit sweep 结算等待下单段共 %.0fs（trade_date=%s）",
                        self._last_sweep_settle_blocked_seconds,
                        trade_date,
                    )
                    self._sweep_settle_blocked_since = None

                # 对账不受 Phase 2 开关/卖出窗口影响；必须先收敛收盘终态订单再判静默。
                reconciliation = RealizationExecutor(db).reconcile_open_orders()
                result = ProfitSweepService(db).settle(trade_date=trade_date)
                result["realization_reconcile"] = reconciliation
                self._last_sweep_settle_attempt_date = trade_date
                self._last_sweep_settle_result = result
                if result.get("settled"):
                    logger.info(
                        "profit sweep 结算完成: trade_date=%s lockable=%s",
                        trade_date,
                        result.get("lockable_total"),
                    )
                elif result.get("alarm"):
                    logger.warning(
                        "profit sweep 背书告警: trade_date=%s gap=%s",
                        trade_date,
                        result.get("gap"),
                    )
                elif not result.get("skipped"):
                    logger.info(
                        "profit sweep 结算返回: trade_date=%s result=%s",
                        trade_date,
                        {k: result.get(k) for k in ("reason", "alarm", "settled")},
                    )
        except Exception as exc:
            self._last_sweep_settle_attempt_date = trade_date
            self._last_sweep_settle_result = {"error": str(exc)}
            logger.exception("profit sweep 结算异常 trade_date=%s", trade_date)
        finally:
            db.close()

    def _maybe_run_realization_executor(
        self, trade_date: str, now_cst: datetime
    ) -> None:
        """Phase 2 变现执行器钩子：默认配置关闭，启用后在卖出窗口周期运行。"""
        if not settings.paper_trading_sweep_realization_enabled:
            return
        from app.services.paper_trading_realization import RealizationExecutor

        if not RealizationExecutor.is_in_sell_window(now_cst):
            return

        # 简单节流：与 intraday 间隔对齐，避免每 tick 狂打
        if self._last_realization_at is not None:
            elapsed = (now_cst - self._last_realization_at).total_seconds()
            if elapsed < max(30, settings.paper_trading_intraday_interval_seconds):
                return

        if not self._realization_lock.acquire(blocking=False):
            return
        try:
            db = SessionLocal()
            try:
                result = RealizationExecutor(db).run_once(
                    trade_date=trade_date,
                    trade_date_confirmed=True,
                )
                self._last_realization_result = result
                self._last_realization_at = now_cst
                if result.get("placed"):
                    logger.info(
                        "profit sweep 变现轮次: trade_date=%s placed=%s",
                        trade_date,
                        len(result.get("placed") or []),
                    )
            except Exception as exc:
                self._last_realization_result = {"error": str(exc)}
                self._last_realization_at = now_cst
                logger.exception("profit sweep 变现执行异常 trade_date=%s", trade_date)
            finally:
                db.close()
        finally:
            self._realization_lock.release()

    def _execute_active_sessions_intraday(self, now_cst: datetime) -> None:
        """提交盘中评估到独立执行通道。"""
        self._refresh_intraday_worker_state(now_cst)
        worker: Thread | None = None
        with self._intraday_lock:
            future = self._intraday_future
            if future is not None and not future.done():
                slot = now_cst.strftime("%Y-%m-%dT%H:%M")
                if (
                    self._intraday_worker_started_at
                    and slot
                    != self._intraday_worker_started_at.strftime("%Y-%m-%dT%H:%M")
                ):
                    self._intraday_busy_slots.add(slot)
                return

            self._intraday_busy_slots.clear()
            self._intraday_receipts.clear()
            future = Future()
            self._intraday_future = future
            self._intraday_worker_started_at = now_cst
            self._intraday_worker_completed_at = None
            self._intraday_worker_last_error = None

            worker = Thread(
                target=self._run_active_sessions_intraday,
                args=(now_cst, future),
                name="paper-trading-intraday-worker",
                daemon=True,
            )

        if worker is not None:
            worker.start()

    def _run_active_sessions_intraday(
        self, now_cst: datetime, future: Future[None]
    ) -> None:
        """盘中评估的实际执行体，在独立线程中运行。

        P4：多会话时每个会话独立线程 + 独立 DB session 并行执行，
        避免单会话超时吃掉整个 60s slot 导致后续会话错过 tick；
        单会话时保持当前线程直接执行（无额外线程开销）。
        """
        started = time_module.monotonic()
        started_at = datetime.now(_CST)
        try:
            db = SessionLocal()
            try:
                active_sessions = (
                    db.query(PaperTradingSession)
                    .filter(PaperTradingSession.status == "active")
                    .order_by(PaperTradingSession.created_at.asc())
                    .all()
                )
                active_sessions = self._select_runnable_sessions(active_sessions)
                session_ids = [s.id for s in active_sessions]
            finally:
                db.close()
            if not session_ids:
                return

            slot = now_cst.strftime("%Y-%m-%dT%H:%M")
            runnable_ids: list[int] = []
            with self._executed_lock:
                for session_id in session_ids:
                    if (session_id, slot) not in self._intraday_executed:
                        runnable_ids.append(session_id)
            if not runnable_ids:
                return

            if len(runnable_ids) == 1:
                self._execute_one_session_intraday(runnable_ids[0], slot, now_cst)
                return

            threads = [
                Thread(
                    target=self._execute_one_session_intraday,
                    args=(session_id, slot, now_cst),
                    name=f"paper-trading-intraday-session-{session_id}",
                    daemon=True,
                )
                for session_id in runnable_ids
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            with self._intraday_lock:
                if self._intraday_future is future:
                    self._intraday_worker_completed_at = datetime.now(_CST)
                    self._intraday_future = None
                    if self._intraday_receipts:
                        from app.services.paper_trading_intraday import (
                            _get_intraday_load_guard,
                        )

                        duration = time_module.monotonic() - started
                        busy_slots = sorted(self._intraday_busy_slots)
                        profiles = {
                            str(sid): _get_intraday_load_guard(
                                sid
                            ).record_worker_completion(receipt, duration, busy_slots)
                            for sid, receipt in self._intraday_receipts.items()
                        }
                        self._intraday_worker_last_profile = {
                            "started_at": started_at.isoformat(),
                            "finished_at": self._intraday_worker_completed_at.isoformat(),
                            "sessions": profiles,
                        }
                        if busy_slots:
                            logger.warning(
                                "盘中调度忙跳 | duration=%.3f slots=%s",
                                duration,
                                busy_slots,
                            )
            if not future.done():
                future.set_result(None)

    def _execute_one_session_intraday(
        self, session_id: int, slot: str, now_cst: datetime
    ) -> None:
        """单会话盘中 tick：独立 DB session，异常不外溢。"""
        db = SessionLocal()
        try:
            svc = PaperTradingService(db)
            result = svc.daily.execute_intraday(session_id, now_cst=now_cst)
            receipt = (result or {}).get("worker_receipt")
            if receipt:
                with self._intraday_lock:
                    self._intraday_receipts[session_id] = receipt
            with self._executed_lock:
                self._intraday_executed.add((session_id, slot))
        except ValueError as exc:
            db.rollback()
            self._intraday_worker_last_error = str(exc)
            logger.warning(
                "会话 %d 盘中执行 ValueError: %s",
                session_id,
                slot,
                exc_info=True,
            )
        except Exception as exc:
            db.rollback()
            self._intraday_worker_last_error = str(exc)
            logger.exception("会话 %d 盘中执行 %s 失败", session_id, slot)
        finally:
            db.close()

    # ------------------------------------------------------------------
    # 日级执行异步通道（避免阻塞主调度循环）
    # ------------------------------------------------------------------

    def _execute_active_sessions_async(self, trade_date: str) -> None:
        """提交日级执行到独立线程，避免阻塞主 _tick() 循环。

        与 intraday worker 同模式：独立 daemon 线程 + Future + 超时检测。
        """
        now_cst = datetime.now(_CST)
        self._refresh_daily_worker_state(now_cst)
        worker: Thread | None = None
        with self._daily_lock:
            future = self._daily_future
            if future is not None and not future.done():
                return

            future = Future()
            self._daily_future = future
            self._daily_worker_started_at = now_cst
            self._daily_worker_completed_at = None
            self._daily_worker_last_error = None

            worker = Thread(
                target=self._run_active_sessions_daily,
                args=(trade_date, future),
                name="paper-trading-daily-worker",
                daemon=True,
            )

        if worker is not None:
            worker.start()

    def _run_active_sessions_daily(self, trade_date: str, future: Future[None]) -> None:
        """日级执行的实际执行体，在独立线程中运行。

        只跑决策链路 ``execute_daily``：收盘后分钟线预热在本线程收尾（future
        resolve）之后另起线程执行，避免十几分钟的纯缓存预热占着 worker 生命周期。
        """
        db = SessionLocal()
        outer_exc: BaseException | None = None
        predownload_session_ids: list[int] = []
        try:
            active_sessions = (
                db.query(PaperTradingSession)
                .filter(PaperTradingSession.status == "active")
                .order_by(PaperTradingSession.created_at.asc())
                .all()
            )
            active_sessions = self._select_runnable_sessions(active_sessions)
            if not active_sessions:
                return

            svc = PaperTradingService(db)
            for session in active_sessions:
                key = (session.id, trade_date)
                with self._executed_lock:
                    if key in self._today_executed:
                        continue

                # 跳过已有 snapshot 的日期
                existing = (
                    db.query(PaperDailySnapshot)
                    .filter(
                        PaperDailySnapshot.session_id == session.id,
                        PaperDailySnapshot.trade_date == trade_date,
                    )
                    .first()
                )
                if existing is not None:
                    with self._executed_lock:
                        self._today_executed.add(key)
                    continue

                try:
                    execute_started = time_module.monotonic()
                    result = svc.daily.execute_daily(session.id, trade_date)
                    execute_seconds = time_module.monotonic() - execute_started
                    with self._executed_lock:
                        self._today_executed.add(key)
                    predownload_session_ids.append(session.id)
                    self._daily_worker_last_profile = {
                        "session_id": session.id,
                        "trade_date": trade_date,
                        "execute_daily_seconds": round(execute_seconds, 1),
                        "finished_at": datetime.now(_CST).isoformat(),
                    }
                    logger.info(
                        "会话 %d 执行 %s 完成: trades=%s execute_daily=%.1fs",
                        session.id,
                        trade_date,
                        result.get("trades_count", 0),
                        execute_seconds,
                    )
                except Exception as exc:
                    db.rollback()
                    self._daily_worker_last_error = str(exc)
                    logger.exception("会话 %d 执行 %s 失败", session.id, trade_date)
        except BaseException as exc:
            outer_exc = exc
            self._daily_worker_last_error = str(exc)
            logger.exception("日级执行线程顶层异常 | trade_date=%s", trade_date)
        finally:
            db.close()
            with self._daily_lock:
                if self._daily_future is future:
                    self._daily_worker_completed_at = datetime.now(_CST)
                    self._daily_future = None
            if not future.done():
                if outer_exc is not None:
                    future.set_exception(outer_exc)
                else:
                    future.set_result(None)
            # future 先 resolve 再起预热线程：结算 / 提现护栏立刻不再等纯缓存预热
            try:
                self._start_predownload_async(trade_date, predownload_session_ids)
            except Exception:
                logger.exception("分钟线预热线程启动失败 | trade_date=%s", trade_date)

    def _start_predownload_async(self, trade_date: str, session_ids: list[int]) -> None:
        """收盘后分钟线预热：独立 daemon 线程，不占用 daily worker 生命周期。"""
        if not session_ids:
            return
        worker: Thread | None = None
        with self._predownload_lock:
            existing = self._predownload_future
            if existing is not None and not existing.done():
                logger.warning(
                    "分钟线预热上一轮未结束，跳过本轮 | trade_date=%s sessions=%s",
                    trade_date,
                    session_ids,
                )
                return

            predownload_future: Future[None] = Future()
            self._predownload_future = predownload_future
            self._predownload_started_at = datetime.now(_CST)
            self._predownload_completed_at = None
            self._predownload_last_error = None

            worker = Thread(
                target=self._run_predownload,
                args=(trade_date, list(session_ids), predownload_future),
                name="paper-trading-daily-predownload",
                daemon=True,
            )

        if worker is not None:
            worker.start()

    def _run_predownload(
        self, trade_date: str, session_ids: list[int], future: Future[None]
    ) -> None:
        """分钟线预热执行体：只写 minute_bars 缓存，异常不外溢。"""
        db = SessionLocal()
        started = time_module.monotonic()
        errors: list[str] = []
        try:
            svc = PaperTradingService(db)
            for session_id in session_ids:
                try:
                    svc.daily.predownload_minute_bars_for_session(
                        session_id, trade_date
                    )
                except Exception as exc:
                    db.rollback()
                    errors.append(f"session={session_id}: {exc}")
                    logger.exception(
                        "会话 %d 预下载 %s 分钟线失败", session_id, trade_date
                    )
        except BaseException as exc:
            errors.append(str(exc))
            logger.exception("分钟线预热线程顶层异常 | trade_date=%s", trade_date)
        finally:
            db.close()
            elapsed_seconds = time_module.monotonic() - started
            completed_at = datetime.now(_CST)
            with self._predownload_lock:
                self._predownload_completed_at = completed_at
                if errors:
                    self._predownload_last_error = "; ".join(errors[:3])
                self._predownload_last_profile = {
                    "trade_date": trade_date,
                    "session_ids": list(session_ids),
                    "predownload_seconds": round(elapsed_seconds, 1),
                    "error_count": len(errors),
                    "finished_at": completed_at.isoformat(),
                }
                if self._predownload_future is future:
                    self._predownload_future = None
            if not future.done():
                future.set_result(None)
            logger.info(
                "收盘后分钟线预热结束 | trade_date=%s sessions=%s elapsed=%.1fs errors=%d",
                trade_date,
                session_ids,
                elapsed_seconds,
                len(errors),
            )

    def _refresh_daily_worker_state(self, now_cst: datetime) -> None:
        """清理已完成的 daily worker，记录异常。"""
        with self._daily_lock:
            future = self._daily_future
            if future is None:
                return
            if not future.done():
                return

            try:
                future.result()
            except Exception as exc:
                self._daily_worker_last_error = str(exc)
                logger.exception("日级执行线程完成时出现异常")
            finally:
                if self._daily_worker_completed_at is None:
                    self._daily_worker_completed_at = now_cst
                self._daily_future = None

    def _daily_worker_timeout_seconds(self) -> int:
        """日级执行 stuck 检测阈值（秒）。

        仅用于运维告警，不中止挂起线程。阈值取"配置基线"与"上次真实耗时
        × 安全系数"二者较大值，并以绝对上限封顶，避免固定 600s 与真实耗时
        （实测 08-11 约 4.8h，受 evaluate 逐标冷拉取影响）严重失配而误报 stuck。

        - 基线 ``paper_trading_daily_worker_timeout_seconds``（默认 6h）覆盖
          ~2000 只候选评估 + 外部 API + 下单；
        - 进程存在上次 ``_daily_worker_last_profile.execute_daily_seconds`` 时，
          用其 × ``paper_trading_daily_worker_timeout_safety_factor`` 作为自适应
          下限；内存态重启即丢，故不依赖它作为唯一基准；
        - 自适应结果以 ``paper_trading_daily_worker_timeout_max_seconds``（默认
          12h）封顶，防止上次异常超时把阈值撑得过大。
        """
        baseline = int(settings.paper_trading_daily_worker_timeout_seconds)
        safety = float(settings.paper_trading_daily_worker_timeout_safety_factor)
        cap = int(settings.paper_trading_daily_worker_timeout_max_seconds)
        last = self._daily_worker_last_profile or {}
        last_seconds = last.get("execute_daily_seconds")
        adaptive = baseline
        if isinstance(last_seconds, (int, float)) and last_seconds > 0:
            adaptive = max(baseline, int(last_seconds * safety))
        return min(adaptive, cap)

    def _has_missing_enabled_group_snapshots(self, trade_date: str) -> bool:
        """检查是否仍有启用策略组缺少目标交易日且匹配当前筛选指纹的候选快照。"""
        from app.db.models import StrategyGroup, StrategyGroupCandidateSnapshot
        from app.services.paper_trading_candidates import build_selection_filter_hash

        db = SessionLocal()
        try:
            groups = (
                db.query(StrategyGroup)
                .filter(StrategyGroup.enabled.is_(True))
                .all()
            )
            if not groups:
                return False
            existing = {
                (int(row.group_id), str(row.selection_filter_hash or ""))
                for row in db.query(
                    StrategyGroupCandidateSnapshot.group_id,
                    StrategyGroupCandidateSnapshot.selection_filter_hash,
                )
                .filter(StrategyGroupCandidateSnapshot.trade_date == trade_date)
                .all()
            }
            for group in groups:
                expected_hash = build_selection_filter_hash(
                    group.selection_filters,
                    universe_scope=group.universe_scope,
                )
                if (int(group.id), expected_hash) not in existing:
                    return True
            return False
        except Exception:
            logger.warning(
                "检查当日候选快照覆盖失败 | trade_date=%s",
                trade_date,
                exc_info=True,
            )
            return False
        finally:
            db.close()

    def _maybe_recover_missing_candidate_snapshots(self, trade_date: str) -> None:
        """盘中启动错过 09:20 窗口时，后台补建缺失的当日候选快照（不阻塞盘中 tick）。"""
        warmup_thread = self._candidate_snapshot_warmup_thread
        if warmup_thread is not None and warmup_thread.is_alive():
            return
        if not self._has_missing_enabled_group_snapshots(trade_date):
            self._last_candidate_snapshot_warmup_date = trade_date
            return
        now_mono = time_module.monotonic()
        if (
            self._last_late_warmup_attempt_at > 0
            and (now_mono - self._last_late_warmup_attempt_at) < 300.0
        ):
            return
        self._last_late_warmup_attempt_at = now_mono
        logger.warning(
            "交易日盘中检测到缺失当日候选快照，启动后台补建 | trade_date=%s",
            trade_date,
        )
        warmup_thread = Thread(
            target=self._run_premarket_warmup,
            args=(trade_date,),
            name="scheduler-warmup-late",
            daemon=True,
        )
        self._candidate_snapshot_warmup_thread = warmup_thread
        warmup_thread.start()

    def _run_premarket_warmup(self, trade_date: str) -> None:
        if self._warmup_group_candidate_snapshots(trade_date):
            self._last_candidate_snapshot_warmup_date = trade_date

    def _warmup_group_candidate_snapshots(self, trade_date: str) -> bool:
        db = SessionLocal()
        try:
            service = PaperTradingService(db)
            # 刷新失败不挡候选预热；本窗口后续轮询仅重试榜单，成功当日只做一次。
            dragon_tiger_ok = self._warmup_previous_dragon_tiger(service, trade_date)
            summary = service.candidates.warmup_enabled_group_candidate_snapshots(
                trade_date
            )
            logger.info(
                "策略组候选快照盘前预热完成 | trade_date=%s groups=%s refreshed=%s errors=%s",
                trade_date,
                summary.get("group_count", 0),
                summary.get("refreshed", 0),
                len(summary.get("errors", [])),
            )
            return dragon_tiger_ok and not summary.get("errors")
        except Exception:
            db.rollback()
            logger.exception("策略组候选快照盘前预热失败 | trade_date=%s", trade_date)
            return False
        finally:
            db.close()

    def _warmup_previous_dragon_tiger(
        self, service: PaperTradingService, trade_date: str
    ) -> bool:
        if self._last_dragon_tiger_refresh_date == trade_date:
            return True
        from app.services.paper_trading_intraday import (
            _dragon_tiger_lane_cache,
            _dragon_tiger_lane_short_circuit,
            _resolve_prev_trade_date,
        )

        report: dict[str, Any] = {
            "runtime_trade_date": trade_date,
            "attempted_at": datetime.now(_CST).isoformat(),
        }
        try:
            previous = _resolve_prev_trade_date(service, trade_date)
            report["trade_date"] = previous
            if not previous:
                raise ValueError("前一交易日不可用")
            result = service.provider.market_flow.get_dragon_tiger_standardized(
                previous, force_refresh=True
            )
            report.update(
                {
                    "available": result.available,
                    "provider_status": result.status.value,
                    "provenance": dict(result.query_info or {}),
                    "error": result.error_message or result.degrade_reason or None,
                }
            )
            if result.available:
                _dragon_tiger_lane_cache.clear()
                _dragon_tiger_lane_short_circuit.record_success()
                self._last_dragon_tiger_refresh_date = trade_date
                logger.info("龙虎榜盘前强制刷新完成 | result=%s", report)
                return True
            logger.warning("龙虎榜盘前强制刷新不可用，稍后重试 | result=%s", report)
            return False
        except Exception as exc:
            report.update({"available": False, "error": str(exc)[:500]})
            logger.warning(
                "龙虎榜盘前强制刷新失败，稍后重试 | result=%s", report, exc_info=True
            )
            return False
        finally:
            self._dragon_tiger_premarket_refresh = report

    def _run_decision_snapshot_retention(self, trade_date: str) -> bool:
        """每个交易日盘前调用一次 DecisionSnapshot retention。

        返回 True：本次执行完成（disabled 或 ok 都视为完成）；
        返回 False：执行抛异常或 status==error，下次 tick 再尝试。
        """
        db = SessionLocal()
        try:
            report = PaperTradingService(db).snapshot.purge_expired_decision_snapshots()
            status = report.get("status")
            if status == "disabled":
                logger.info(
                    "DecisionSnapshot retention 已禁用 | trade_date=%s retention_days=%s",
                    trade_date,
                    report.get("retention_days"),
                )
                return True
            if status == "ok":
                logger.info(
                    "DecisionSnapshot retention 完成 | trade_date=%s deleted=%s batches=%s cutoff=%s",
                    trade_date,
                    report.get("deleted"),
                    report.get("batches"),
                    report.get("cutoff_iso"),
                )
                return True
            logger.warning(
                "DecisionSnapshot retention 部分失败 | trade_date=%s deleted=%s batches=%s error=%s",
                trade_date,
                report.get("deleted"),
                report.get("batches"),
                report.get("error"),
            )
            return False
        except Exception:
            db.rollback()
            logger.exception(
                "DecisionSnapshot retention 调度入口异常 | trade_date=%s",
                trade_date,
            )
            return False
        finally:
            db.close()

    def _refresh_intraday_worker_state(self, now_cst: datetime) -> None:
        with self._intraday_lock:
            future = self._intraday_future
            if future is None:
                return
            if not future.done():
                return

            try:
                future.result()
            except Exception as exc:
                self._intraday_worker_last_error = str(exc)
                logger.exception("盘中执行线程完成时出现异常")
            finally:
                if self._intraday_worker_completed_at is None:
                    self._intraday_worker_completed_at = now_cst
                self._intraday_future = None

    def _select_runnable_sessions(
        self,
        active_sessions: list[PaperTradingSession],
    ) -> list[PaperTradingSession]:
        if len(active_sessions) <= 1:
            return active_sessions
        logger.error(
            "检测到多个 active 模拟交易会话，共 %d 个。当前版本仅允许单 active 会话执行，已仅保留最早创建的会话 %d",
            len(active_sessions),
            active_sessions[0].id,
        )
        return active_sessions[:1]

    # ------------------------------------------------------------------
    # 辅助
    # ------------------------------------------------------------------

    def _get_trade_date(self, today_str: str) -> str | None:
        """如果今天是交易日返回日期字符串，否则返回 None。"""
        calendar = self._load_trade_calendar(today_str, today_str)
        if today_str in calendar:
            return today_str
        return None

    def _load_trade_calendar(self, start: str, end: str) -> list[str]:
        """加载交易日历，带日级缓存，支持跨年与降级。

        外部 API 调用带 30 秒超时保护，避免卡死主调度循环。
        """
        today_str = datetime.now(_CST).date().isoformat()

        # 确定需要覆盖的年份范围
        start_year = start[:4]
        end_year = end[:4]
        current_year = today_str[:4]
        years = sorted(set([start_year, end_year, current_year]))

        # 如果缓存是今天的且覆盖了所需年份，直接用
        if (
            self._calendar_cache_date == today_str
            and self._trade_calendar_cache
            and all(
                any(d.startswith(y) for d in self._trade_calendar_cache) for y in years
            )
        ):
            return [d for d in self._trade_calendar_cache if start <= d <= end]

        # 重新加载（覆盖所有需要的年份），带 30 秒超时保护
        cal_start = f"{min(years)}-01-01"
        cal_end = f"{max(years)}-12-31"
        result = None

        def _fetch() -> Any:
            return self._provider.bars.get_trade_calendar(cal_start, cal_end)

        fetch_thread = Thread(
            target=lambda: setattr(self, "_cal_result", _fetch()), daemon=True
        )
        fetch_thread.start()
        fetch_thread.join(timeout=30)
        if fetch_thread.is_alive():
            logger.warning("交易日历加载超时（30s），降级使用缓存")
            result = None
        else:
            result = getattr(self, "_cal_result", None)

        if result is not None and result.available and result.data:
            self._trade_calendar_cache = result.data
            self._calendar_cache_date = today_str
            return [d for d in result.data if start <= d <= end]

        # 降级：复用旧缓存（即使不是今天的）
        if self._trade_calendar_cache:
            logger.warning(
                "交易日历加载失败，降级使用缓存 (cache_date=%s): %s",
                self._calendar_cache_date,
                result.error_message or result.degrade_reason
                if result
                else "超时或无响应",
            )
            return [d for d in self._trade_calendar_cache if start <= d <= end]

        logger.warning(
            "交易日历加载失败且无可用缓存: %s",
            result.error_message or result.degrade_reason if result else "超时或无响应",
        )
        return []

    def _is_in_execute_window(self, now_cst: datetime) -> bool:
        """判断当前 CST 时间是否在执行窗口内。"""
        target_hour = settings.paper_trading_execute_hour
        target_minute = settings.paper_trading_execute_minute
        current_minutes = now_cst.hour * 60 + now_cst.minute
        target_minutes = target_hour * 60 + target_minute
        # 窗口：target ~ target + 25 分钟
        return target_minutes <= current_minutes < target_minutes + 25

    def _is_in_intraday_session(self, now_cst: datetime) -> bool:
        current_minutes = now_cst.hour * 60 + now_cst.minute
        in_morning = 9 * 60 + 30 <= current_minutes <= 11 * 60 + 30
        in_afternoon = 13 * 60 <= current_minutes <= 15 * 60
        return in_morning or in_afternoon

    def _current_runtime_phase(self, now_cst: datetime) -> str:
        today_str = now_cst.date().isoformat()
        if self._get_trade_date(today_str) is None:
            return "standby_non_trading_day"
        if self._intraday_runtime_enabled and self._is_in_intraday_session(now_cst):
            return "intraday_active"
        if self._is_in_execute_window(now_cst):
            return "daily_execute_window"
        return "standby_market_closed"

    def _standby_sleep_seconds(self, now_cst: datetime) -> int:
        today = now_cst.date()
        next_points: list[datetime] = []

        def _append_if_future(hour: int, minute: int, *, day_offset: int = 0) -> None:
            candidate = datetime.combine(
                today + timedelta(days=day_offset),
                time_type(hour=hour, minute=minute),
                tzinfo=_CST,
            )
            if candidate > now_cst:
                next_points.append(candidate)

        _append_if_future(9, 30)
        _append_if_future(13, 0)
        _append_if_future(
            settings.paper_trading_execute_hour,
            settings.paper_trading_execute_minute,
        )
        _append_if_future(0, 5, day_offset=1)

        if not next_points:
            return _POLL_INTERVAL_SECONDS

        seconds = int((min(next_points) - now_cst).total_seconds())
        return max(
            _POLL_INTERVAL_SECONDS,
            min(_STANDBY_MAX_SLEEP_SECONDS, seconds),
        )

    def _non_trading_day_sleep_seconds(self, now_cst: datetime) -> int:
        next_day = datetime.combine(
            now_cst.date() + timedelta(days=1),
            time_type(hour=0, minute=5),
            tzinfo=_CST,
        )
        seconds = int((next_day - now_cst).total_seconds())
        return max(
            _POLL_INTERVAL_SECONDS,
            min(_STANDBY_MAX_SLEEP_SECONDS, seconds),
        )

    def get_runtime_status(self) -> dict[str, Any]:
        now_cst = datetime.now(_CST)
        self._refresh_intraday_worker_state(now_cst)
        self._refresh_daily_worker_state(now_cst)
        # 使用缓存的 phase，避免 _current_runtime_phase → _get_trade_date → 外部 API
        phase = self._cached_phase
        last_tick_started_at = (
            self._tick_started_at.isoformat() if self._tick_started_at else None
        )
        last_tick_completed_at = (
            self._tick_completed_at.isoformat() if self._tick_completed_at else None
        )
        intraday_worker_running = False
        intraday_worker_stuck = False
        future = self._intraday_future
        if future is not None and not future.done():
            intraday_worker_running = True
            if self._intraday_worker_started_at is not None:
                elapsed_seconds = (
                    now_cst - self._intraday_worker_started_at
                ).total_seconds()
                intraday_worker_stuck = (
                    elapsed_seconds > self._intraday_worker_timeout_seconds()
                )
        tick_stuck = False
        if self._tick_in_progress and self._tick_started_at is not None:
            elapsed_seconds = (now_cst - self._tick_started_at).total_seconds()
            tick_stuck = elapsed_seconds > max(
                120, self._sleep_interval_seconds(now_cst) * 2
            )

        # daily worker 状态
        daily_worker_running = False
        daily_worker_stuck = False
        daily_future = self._daily_future
        if daily_future is not None and not daily_future.done():
            daily_worker_running = True
            if self._daily_worker_started_at is not None:
                elapsed_seconds = (
                    now_cst - self._daily_worker_started_at
                ).total_seconds()
                daily_worker_stuck = (
                    elapsed_seconds > self._daily_worker_timeout_seconds()
                )

        # 收盘后分钟线预热：独立线程，不参与结算 / 提现护栏判定
        predownload_future = self._predownload_future
        predownload_running = (
            predownload_future is not None and not predownload_future.done()
        )

        # 下单门：结算让位次数 / 下单被迫放行次数是核心观测项
        order_gate_status: dict[str, Any] | None = None
        try:
            from app.services.paper_trading_sweep import resolve_account_id

            order_gate_status = get_order_execution_gate(resolve_account_id()).status()
        except Exception:
            logger.debug("读取下单门状态失败", exc_info=True)

        return {
            "timezone": "GMT+8",
            "current_phase": phase,
            "intraday_polling_active": phase == "intraday_active",
            "next_wake_in_seconds": self._sleep_interval_seconds(now_cst),
            "now": now_cst.isoformat(),
            "last_tick_started_at": last_tick_started_at,
            "last_tick_completed_at": last_tick_completed_at,
            "tick_in_progress": self._tick_in_progress,
            "tick_stuck": tick_stuck,
            "last_intraday_worker_started_at": (
                self._intraday_worker_started_at.isoformat()
                if self._intraday_worker_started_at
                else None
            ),
            "last_intraday_worker_completed_at": (
                self._intraday_worker_completed_at.isoformat()
                if self._intraday_worker_completed_at
                else None
            ),
            "intraday_worker_running": intraday_worker_running,
            "intraday_worker_stuck": intraday_worker_stuck,
            "last_intraday_worker_error": self._intraday_worker_last_error,
            "last_daily_worker_started_at": (
                self._daily_worker_started_at.isoformat()
                if self._daily_worker_started_at
                else None
            ),
            "last_daily_worker_completed_at": (
                self._daily_worker_completed_at.isoformat()
                if self._daily_worker_completed_at
                else None
            ),
            "dragon_tiger_premarket_refresh": dict(
                self._dragon_tiger_premarket_refresh
            ),
            "last_intraday_worker_profile": self._intraday_worker_last_profile,
            "last_daily_worker_profile": self._daily_worker_last_profile,
            "daily_worker_running": daily_worker_running,
            "daily_worker_stuck": daily_worker_stuck,
            "last_daily_worker_error": self._daily_worker_last_error,
            "daily_worker": {
                "running": daily_worker_running,
                "stuck": daily_worker_stuck,
                "last_error": self._daily_worker_last_error,
            },
            "predownload": {
                "running": predownload_running,
                "last_started_at": (
                    self._predownload_started_at.isoformat()
                    if self._predownload_started_at
                    else None
                ),
                "last_completed_at": (
                    self._predownload_completed_at.isoformat()
                    if self._predownload_completed_at
                    else None
                ),
                "last_error": self._predownload_last_error,
                "last_profile": self._predownload_last_profile,
            },
            "order_gate": order_gate_status,
            "sweep_settle": {
                "last_attempt_date": self._last_sweep_settle_attempt_date or None,
                "last_result": self._last_sweep_settle_result,
                "blocked_by_order_gate_seconds": (
                    round(self._last_sweep_settle_blocked_seconds, 1)
                    if self._last_sweep_settle_blocked_seconds is not None
                    else None
                ),
            },
            "sweep_realization": {
                "enabled": bool(settings.paper_trading_sweep_realization_enabled),
                "last_at": (
                    self._last_realization_at.isoformat()
                    if self._last_realization_at
                    else None
                ),
                "last_result": self._last_realization_result,
            },
        }

    def _sleep_interval_seconds(self, now_cst: datetime | None = None) -> int:
        now_cst = now_cst or datetime.now(_CST)
        phase = self._current_runtime_phase(now_cst)
        if phase == "intraday_active":
            return max(1, settings.paper_trading_intraday_interval_seconds)
        if phase == "daily_execute_window":
            return _POLL_INTERVAL_SECONDS
        if phase == "standby_non_trading_day":
            return self._non_trading_day_sleep_seconds(now_cst)
        return self._standby_sleep_seconds(now_cst)

    def _intraday_worker_timeout_seconds(self) -> int:
        return max(120, settings.paper_trading_intraday_interval_seconds * 2)


# ---------------------------------------------------------------------------
# 模块级启停 API
# ---------------------------------------------------------------------------


def start_paper_trading_scheduler() -> None:
    global _SCHEDULER
    with _SCHEDULER_LOCK:
        if _SCHEDULER is None:
            _SCHEDULER = PaperTradingScheduler()
        _SCHEDULER.start()


def shutdown_paper_trading_scheduler() -> None:
    global _SCHEDULER
    with _SCHEDULER_LOCK:
        if _SCHEDULER is not None:
            _SCHEDULER.shutdown()
            if not _SCHEDULER.is_running:
                _SCHEDULER = None


def get_paper_trading_scheduler() -> PaperTradingScheduler | None:
    return _SCHEDULER


def set_paper_trading_intraday_enabled(enabled: bool) -> bool:
    scheduler = get_paper_trading_scheduler()
    if scheduler is None:
        return bool(enabled)
    return scheduler.set_intraday_enabled(enabled)
