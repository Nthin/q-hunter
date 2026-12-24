"""回测数据预缓存服务。

后台线程批量拉取日线/分钟线/北向/龙虎榜/行业映射，
写入 Redis/TimescaleDB，使后续回测直接命中缓存。
包含每日增量调度器，收盘后自动缓存当日新数据。
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date as date_type, datetime, timedelta
from threading import Event, Thread
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger("cache.warmup")

_CST = ZoneInfo("Asia/Shanghai")

# ---------------------------------------------------------------------------
# 全局进度状态（全量预缓存用）
# ---------------------------------------------------------------------------

_warmup_state: dict[str, Any] = {
    "status": "idle",
    "stage": None,
    "progress_pct": 0.0,
    "detail": {},
}
_warmup_lock = threading.Lock()


def get_warmup_state() -> dict[str, Any]:
    with _warmup_lock:
        return dict(_warmup_state)


def _update_state(
    status: str | None = None,
    stage: str | None = None,
    progress_pct: float | None = None,
    **detail_kw: Any,
) -> None:
    with _warmup_lock:
        if status is not None:
            _warmup_state["status"] = status
        if stage is not None:
            _warmup_state["stage"] = stage
        if progress_pct is not None:
            _warmup_state["progress_pct"] = max(0.0, min(100.0, progress_pct))
        if detail_kw:
            _warmup_state["detail"].update(detail_kw)


# ---------------------------------------------------------------------------
# 沪深主板股票筛选
# ---------------------------------------------------------------------------


def _is_sh_sz_main(code: str) -> bool:
    """判断是否为沪深主板股票（60xxxx / 00xxxx）。"""
    return code.startswith("60") or code.startswith("00")


# ---------------------------------------------------------------------------
# 预缓存核心逻辑
# ---------------------------------------------------------------------------


class CacheWarmupService:
    def __init__(self) -> None:
        from app.services.data.akshare_provider import AkshareProvider
        from app.services.data.baostock_provider import BaostockProvider
        from app.services.security_share_backfill_service import (
            SecurityShareBackfillService,
        )

        self._akshare = AkshareProvider()
        self._baostock = BaostockProvider()
        self._share_backfill = SecurityShareBackfillService()

    # ------------------------------------------------------------------
    # 全量预缓存（手动触发 API 用）
    # ------------------------------------------------------------------

    def run_warmup(self, start_date: str, end_date: str) -> None:
        """执行完整的预缓存流程（同步，应在后台线程调用）。"""
        _update_state(
            status="running",
            stage="trade_calendar",
            progress_pct=0.0,
            start_date=start_date,
            end_date=end_date,
            started_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
        )

        try:
            # 1. 交易日历
            trade_dates = self._warmup_trade_calendar(start_date, end_date)
            if not trade_dates:
                _update_state(
                    status="failed", stage="trade_calendar", error="交易日历获取失败"
                )
                return

            # 2. 沪深主板股票列表
            _update_state(stage="stock_list", progress_pct=2.0)
            symbols = self._get_sh_sz_symbols()
            if not symbols:
                _update_state(
                    status="failed", stage="stock_list", error="股票列表获取失败"
                )
                return
            _update_state(symbol_count=len(symbols), trade_day_count=len(trade_dates))

            # 低频静态字段补空：后台预热链路执行，避免盘中交易路径实时依赖雪球。
            try:
                share_summary = (
                    self._share_backfill.backfill_missing_from_xueqiu_screener()
                )
                _update_state(xueqiu_shares_backfill=share_summary)
            except Exception:
                logger.debug("雪球 screener 股本补空失败", exc_info=True)

            # 3. 日线数据（权重 30%：2% ~ 32%）
            self._warmup_daily_bars(symbols, start_date, end_date)

            # 4. 北向资金 + 龙虎榜（权重 10%：32% ~ 42%）
            self._warmup_market_daily_data(trade_dates)

            # 5. 行业板块映射（权重 3%：42% ~ 45%）
            self._warmup_industry_map()

            # 6. 分钟线数据（权重 55%：45% ~ 100%）
            self._warmup_minute_bars(symbols, trade_dates)
            # StockDB 分钟 shadow 仅由 /free-stockdb-upgrade-observe 或
            # GET /api/system/stockdb-upgrade-observe 手动触发，避免盘后 warmup 重复采样。

            _update_state(
                status="completed",
                stage="completed",
                progress_pct=100.0,
                finished_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            )
        except Exception as exc:
            logger.exception("预缓存执行失败")
            _update_state(
                status="failed",
                stage="error",
                error=f"{type(exc).__name__}: {exc}",
            )

    # ------------------------------------------------------------------
    # 单日增量缓存（调度器用）
    # ------------------------------------------------------------------

    @staticmethod
    def _get_daily_bars_covered_symbols(
        trade_date: str, symbols: list[str]
    ) -> set[str]:
        """查询 daily_bars 表在目标交易日已落库的标的集合。"""
        if not symbols:
            return set()
        try:
            from sqlalchemy import text

            from app.db.engine import SessionLocal

            db = SessionLocal()
            try:
                rows = db.execute(
                    text("SELECT symbol FROM daily_bars WHERE trade_date = :td"),
                    {"td": trade_date},
                ).fetchall()
                symbol_set = set(symbols)
                return {
                    str(row[0]).strip().zfill(6)
                    for row in rows
                    if row and row[0] is not None and str(row[0]).strip().zfill(6) in symbol_set
                }
            finally:
                db.close()
        except Exception:
            logger.warning(
                "查询 daily_bars 目标日覆盖失败 | trade_date=%s",
                trade_date,
                exc_info=True,
            )
            return set()

    def run_daily_incremental(
        self,
        trade_date: str,
        *,
        retry_dragon_tiger_only: bool = False,
        retry_missing_daily_only: bool = False,
    ) -> dict[str, Any]:
        """缓存单个交易日的增量数据；关键步骤失败或目标日日线未齐时可轻量重试。"""
        summary: dict[str, Any] = {
            "trade_date": trade_date, "errors": [], "retryable_errors": []
        }

        def record_dragon_tiger() -> None:
            try:
                dragon_tiger_result = (
                    self._akshare.market_flow.get_dragon_tiger_standardized(trade_date)
                )
                rows = (
                    dragon_tiger_result.data
                    if isinstance(dragon_tiger_result.data, list)
                    else []
                )
                unique_symbols = {
                    str(item.get("symbol", item.get("code", ""))).strip()
                    for item in rows
                    if isinstance(item, dict)
                    and str(item.get("symbol", item.get("code", ""))).strip()
                }
                provider_status = getattr(
                    dragon_tiger_result.status, "value", dragon_tiger_result.status
                )
                summary["dragon_tiger"] = {
                    "status": str(provider_status),
                    "available": bool(dragon_tiger_result.available),
                    "rows": len(rows),
                    "unique_symbols": len(unique_symbols),
                    "source": (dragon_tiger_result.query_info or {}).get("source"),
                    "degrade_reason": dragon_tiger_result.degrade_reason,
                }
                if not dragon_tiger_result.available:
                    message = (
                        "dragon_tiger unavailable: "
                        f"status={provider_status} error={dragon_tiger_result.error_message or ''}"
                    )
                    summary["errors"].append(message)
                    summary["retryable_errors"].append(message)
            except Exception as exc:
                summary["dragon_tiger"] = {"status": "exception", "available": False}
                message = f"dragon_tiger exception: {exc}"
                summary["errors"].append(message)
                summary["retryable_errors"].append(message)

        def refresh_candidate_snapshots() -> None:
            try:
                from app.db.engine import SessionLocal
                from app.services.paper_trading_service import PaperTradingService

                db = SessionLocal()
                try:
                    summary["strategy_group_candidate_snapshots"] = PaperTradingService(
                        db
                    ).candidates.warmup_enabled_group_candidate_snapshots(trade_date)
                    snapshot_errors = summary["strategy_group_candidate_snapshots"].get(
                        "errors", []
                    )
                    summary["errors"].extend(
                        f"strategy_group_candidate_snapshots: {error}"
                        for error in snapshot_errors
                    )
                finally:
                    db.close()
            except Exception as e:
                summary["strategy_group_candidate_snapshots"] = "failed"
                summary["errors"].append(f"strategy_group_candidate_snapshots: {e}")

        def fetch_and_verify_daily_bars(target_symbols: list[str], all_symbols: list[str]) -> bool:
            start_dt = date_type.fromisoformat(trade_date)
            lookback_start = (start_dt - timedelta(days=60)).isoformat()
            done = 0
            lock = threading.Lock()

            def _fetch_daily(sym: str) -> None:
                nonlocal done
                try:
                    self._akshare.bars.get_daily_bars(sym, lookback_start, trade_date)
                except Exception:
                    pass
                with lock:
                    done += 1

            if target_symbols:
                with ThreadPoolExecutor(max_workers=min(8, len(target_symbols))) as executor:
                    futures = [executor.submit(_fetch_daily, sym) for sym in target_symbols]
                    for f in as_completed(futures):
                        f.result()
            summary["daily_bars"] = done
            covered = self._get_daily_bars_covered_symbols(trade_date, all_symbols)
            total_n = len(all_symbols)
            ratio = (len(covered) / total_n) if total_n > 0 else 0.0
            summary["daily_bars_coverage"] = {
                "present": len(covered),
                "total": total_n,
                "ratio": round(ratio, 4),
            }
            if total_n > 0 and ratio < _DAILY_BARS_MIN_COVERAGE_RATIO:
                message = (
                    f"daily_bars_incomplete: trade_date={trade_date} "
                    f"present={len(covered)}/{total_n} ({ratio:.1%})"
                )
                summary["errors"].append(message)
                summary["retryable_errors"].append(message)
                logger.warning("日线增量缓存目标日覆盖不足，将保留重试 | %s", message)
                return False
            return True

        if retry_dragon_tiger_only:
            record_dragon_tiger()
            summary["retry_mode"] = "dragon_tiger_only"
            return summary

        symbols = self._get_sh_sz_symbols()
        if not symbols:
            summary["errors"].append("股票列表获取失败")
            return summary
        summary["symbol_count"] = len(symbols)

        if retry_missing_daily_only:
            summary["retry_mode"] = "missing_daily_only"
            already_covered = self._get_daily_bars_covered_symbols(trade_date, symbols)
            missing_symbols = [sym for sym in symbols if sym not in already_covered]
            summary["daily_bars_missing_before_retry"] = len(missing_symbols)
            daily_ok = fetch_and_verify_daily_bars(missing_symbols, symbols)
            record_dragon_tiger()
            if daily_ok:
                refresh_candidate_snapshots()
            return summary

        # 日线：拉取当日（provider 内部会与已缓存数据合并）并校验目标日实际落库覆盖率
        fetch_and_verify_daily_bars(symbols, symbols)
        lock = threading.Lock()

        # 北向预热已移除（2026-07-26 退役）：雪球 hsgt/top_list 端点下线（403）、
        # EM RPT_MUTUAL_STOCK_NORTHSTA 报表移除，双源均不可恢复；运行时链路保留
        # 优雅降级（短熔断 + 因子缺失计 0），不再浪费预热调用。

        # 龙虎榜
        record_dragon_tiger()

        # 行业板块映射（刷新）
        try:
            self._akshare.market_flow.get_industry_board_map()
            summary["industry_map"] = "ok"
        except Exception as e:
            summary["industry_map"] = "failed"
            summary["errors"].append(f"industry_map: {e}")

        # 分钟线
        done_min = 0

        def _fetch_minute(sym: str) -> None:
            nonlocal done_min
            try:
                self._baostock.get_minute_bars(sym, trade_date, freq="5")
            except Exception:
                pass
            with lock:
                done_min += 1

        with ThreadPoolExecutor(max_workers=min(4, len(symbols))) as executor:
            futures = [executor.submit(_fetch_minute, sym) for sym in symbols]
            for f in as_completed(futures):
                f.result()
        summary["minute_bars"] = done_min

        # 低频缺失回填：先用雪球 screener 批量补股本空值，再用 AkShare 小批量补剩余字段/上市日期
        try:
            summary["xueqiu_shares_backfill"] = (
                self._share_backfill.backfill_missing_from_xueqiu_screener()
            )
        except Exception as e:
            summary["xueqiu_shares_backfill"] = {
                "failed": 1,
                "errors": 1,
                "error_samples": [str(e)],
            }
            summary["errors"].append(f"xueqiu_shares_backfill: {e}")

        # 低频缺失回填：补 security_instruments 中缺失股本字段/上市日期的前 N 只
        try:
            summary["shares_backfill"] = self._akshare.security_master.backfill_missing_share_fields(
                limit=_DAILY_SHARES_BACKFILL_LIMIT
            )
        except Exception as e:
            summary["shares_backfill"] = {
                "requested_limit": _DAILY_SHARES_BACKFILL_LIMIT,
                "hard_limit": _DAILY_SHARES_BACKFILL_LIMIT,
                "failed": 1,
                "errors": [str(e)],
            }
            summary["errors"].append(f"shares_backfill: {e}")

        # 策略组 execution candidates 快照：收盘后预热，供盘前/盘中只读使用。
        refresh_candidate_snapshots()

        return summary

    # ------------------------------------------------------------------
    # 公共辅助
    # ------------------------------------------------------------------

    def _get_sh_sz_symbols(self) -> list[str]:
        """获取沪深主板股票列表。"""
        result = self._akshare.security_master.get_stock_list()
        if not result.available or result.data is None:
            return []
        df = result.data
        code_col = None
        for col in df.columns:
            if str(col).lower() in ("code", "股票代码", "代码"):
                code_col = col
                break
        if code_col is None and len(df.columns) >= 1:
            code_col = df.columns[0]
        symbols = []
        for _, row in df.iterrows():
            code = str(row[code_col]).strip().zfill(6) if code_col else ""
            if code and len(code) == 6 and _is_sh_sz_main(code):
                symbols.append(code)
        return sorted(set(symbols))

    # ------------------------------------------------------------------
    # 全量预缓存各阶段
    # ------------------------------------------------------------------

    def _warmup_trade_calendar(self, start_date: str, end_date: str) -> list[str]:
        _update_state(stage="trade_calendar", progress_pct=1.0)
        result = self._akshare.bars.get_trade_calendar(start_date, end_date)
        if not result.ok or not result.data:
            return []
        return result.data

    def _warmup_daily_bars(
        self, symbols: list[str], start_date: str, end_date: str
    ) -> None:
        _update_state(stage="daily_bars", progress_pct=2.0)
        start_dt = date_type.fromisoformat(start_date)
        preload_start = (start_dt - timedelta(days=60)).isoformat()
        total = len(symbols)
        completed = 0
        lock = threading.Lock()

        def _fetch(sym: str) -> None:
            nonlocal completed
            try:
                self._akshare.bars.get_daily_bars(sym, preload_start, end_date)
            except Exception:
                logger.debug("日线预缓存失败 | symbol=%s", sym, exc_info=True)
            with lock:
                completed += 1
                if completed % 50 == 0 or completed == total:
                    pct = 2.0 + 30.0 * completed / max(total, 1)
                    _update_state(
                        stage="daily_bars", progress_pct=pct, daily_bars_done=completed
                    )

        max_workers = min(8, max(1, total))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(_fetch, sym) for sym in symbols]
            for f in as_completed(futures):
                f.result()

        _update_state(progress_pct=32.0, daily_bars_done=total)

    def _warmup_market_daily_data(self, trade_dates: list[str]) -> None:
        """逐交易日拉取龙虎榜；北向预热已移除（2026-07-26 双源退役）。"""
        _update_state(stage="market_daily", progress_pct=32.0)
        total = len(trade_dates)
        for idx, td in enumerate(trade_dates, 1):
            try:
                self._akshare.market_flow.get_dragon_tiger_standardized(td)
            except Exception:
                logger.debug("龙虎榜预缓存失败 | trade_date=%s", td, exc_info=True)
            pct = 32.0 + 10.0 * idx / max(total, 1)
            _update_state(progress_pct=pct, market_daily_done=idx)

    def _warmup_industry_map(self) -> None:
        _update_state(stage="industry_map", progress_pct=42.0)
        try:
            self._akshare.market_flow.get_industry_board_map()
        except Exception:
            logger.debug("行业板块映射预缓存失败", exc_info=True)
        _update_state(progress_pct=45.0)

    def _warmup_minute_bars(self, symbols: list[str], trade_dates: list[str]) -> None:
        """批量拉取 5 分钟线写入 TimescaleDB。按交易日串行，日内 4 线程并发。"""
        _update_state(stage="minute_bars", progress_pct=45.0)
        total_work = len(trade_dates) * len(symbols)
        completed = 0
        lock = threading.Lock()

        for day_idx, td in enumerate(trade_dates):

            def _fetch_minute(sym: str, _td: str = td) -> None:
                nonlocal completed
                try:
                    self._baostock.get_minute_bars(sym, _td, freq="5")
                except Exception:
                    logger.debug(
                        "分钟线预缓存失败 | symbol=%s trade_date=%s",
                        sym,
                        _td,
                        exc_info=True,
                    )
                with lock:
                    completed += 1

            max_workers = min(4, max(1, len(symbols)))
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = [executor.submit(_fetch_minute, sym) for sym in symbols]
                for f in as_completed(futures):
                    f.result()

            pct = 45.0 + 55.0 * (day_idx + 1) / max(len(trade_dates), 1)
            _update_state(
                progress_pct=pct,
                minute_bars_done=completed,
                minute_bars_total=total_work,
                minute_bars_day=td,
            )


# ---------------------------------------------------------------------------
# 后台线程启动器（全量预缓存 API 用）
# ---------------------------------------------------------------------------

_warmup_thread: threading.Thread | None = None


def start_warmup(start_date: str, end_date: str) -> dict[str, Any]:
    """启动预缓存后台线程。返回当前状态。"""
    global _warmup_thread

    current = get_warmup_state()
    if current["status"] == "running":
        return current

    # 重置状态
    with _warmup_lock:
        _warmup_state.update(
            {
                "status": "idle",
                "stage": None,
                "progress_pct": 0.0,
                "detail": {},
            }
        )

    def _run() -> None:
        svc = CacheWarmupService()
        svc.run_warmup(start_date, end_date)

    _warmup_thread = threading.Thread(target=_run, daemon=True, name="cache-warmup")
    _warmup_thread.start()
    return get_warmup_state()


# ---------------------------------------------------------------------------
# 每日增量缓存调度器
# ---------------------------------------------------------------------------

_POLL_INTERVAL_SECONDS = 60
_DAILY_SHARES_BACKFILL_LIMIT = 100
_DAILY_BARS_MIN_COVERAGE_RATIO = 0.85
_RETRY_COOLDOWN_SECONDS = 1800.0
_MAX_DAILY_RETRIES = 4


class CacheScheduler:
    """每日收盘后自动缓存当日增量数据（守护线程）。"""

    def __init__(self) -> None:
        self._stop_event = Event()
        self._thread: Thread | None = None
        self._today_done: str = ""
        self._daily_worker_wait_logged_date: str = ""
        self._calendar_fail_logged_date: str = ""
        self._daily_incremental_started_date: str = ""
        self._last_retry_date: str = ""
        self._last_retry_at: float = 0.0
        self._retry_count: int = 0
        self._pending_retry_missing_daily: bool = False

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = Thread(
            target=self._run_loop, name="cache-scheduler", daemon=True
        )
        self._thread.start()
        logger.info("缓存增量调度器已启动")

    def shutdown(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None
        logger.info("缓存增量调度器已关闭")

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._tick()
            except Exception:
                logger.exception("缓存增量调度器 tick 异常")
            self._stop_event.wait(_POLL_INTERVAL_SECONDS)

    def _tick(self) -> None:
        from app.core.config import settings

        now_cst = datetime.now(_CST)
        today_str = now_cst.date().isoformat()

        # 当日已执行过则跳过
        if self._today_done == today_str:
            return
        if self._last_retry_date != today_str:
            self._last_retry_date = today_str
            self._last_retry_at = 0.0
            self._retry_count = 0
            self._pending_retry_missing_daily = False
        elif (
            self._daily_incremental_started_date == today_str
            and self._last_retry_at > 0
            and (time.monotonic() - self._last_retry_at) < _RETRY_COOLDOWN_SECONDS
        ):
            return

        # 判断是否到达执行时间。历史版本限定 [target, target+30min) 窗口，
        # 若窗口内日级 Worker 未结束则当日静默跳过，导致全市场日线覆盖持续
        # 衰减（2026-07-21~24 实测事故）。现改为：当日 target 时间之后任意
        # 时刻未执行则重试，直到成功或跨天。
        target_minutes = (
            settings.cache_scheduler_hour * 60 + settings.cache_scheduler_minute
        )
        current_minutes = now_cst.hour * 60 + now_cst.minute
        if current_minutes < target_minutes:
            return

        # 判断今天是否交易日
        from app.services.data.akshare_provider import AkshareProvider

        provider = AkshareProvider()
        cal_result = provider.bars.get_trade_calendar(today_str, today_str)
        if not cal_result.ok:
            # 日历源失败不标记完成，下个 poll 重试（历史版本误标完成 → 当日永久跳过）
            if self._calendar_fail_logged_date != today_str:
                logger.warning(
                    "缓存增量调度器：交易日历获取失败，稍后重试 | date=%s", today_str
                )
                self._calendar_fail_logged_date = today_str
            return
        if not cal_result.data or today_str not in cal_result.data:
            # 非交易日，标记为已完成避免重复检查
            self._today_done = today_str
            return

        # 日级模拟盘与 cache incremental 都会批量拉取日线；禁止两者重叠。
        from app.services.paper_trading_scheduler import (
            get_paper_trading_scheduler,
        )

        paper_scheduler = get_paper_trading_scheduler()
        if paper_scheduler is not None:
            runtime_status = paper_scheduler.get_runtime_status()
            if runtime_status.get("daily_worker_running"):
                if self._daily_worker_wait_logged_date != today_str:
                    logger.info(
                        "缓存增量调度器等待：日级 Worker 仍在运行 | trade_date=%s",
                        today_str,
                    )
                    self._daily_worker_wait_logged_date = today_str
                return
        self._daily_worker_wait_logged_date = ""

        logger.info("缓存增量调度器开始执行 | trade_date=%s", today_str)
        svc = CacheWarmupService()
        already_started_today = self._daily_incremental_started_date == today_str
        retry_missing_daily_only = (
            already_started_today and self._pending_retry_missing_daily
        )
        retry_dragon_tiger_only = (
            already_started_today and not retry_missing_daily_only
        )
        summary = svc.run_daily_incremental(
            today_str,
            retry_dragon_tiger_only=retry_dragon_tiger_only,
            retry_missing_daily_only=retry_missing_daily_only,
        )
        self._daily_incremental_started_date = today_str
        summary["finished_at"] = datetime.now(_CST).isoformat(timespec="seconds")
        retryable_errors = summary.get("retryable_errors") or []
        if not retryable_errors:
            self._today_done = today_str
            self._pending_retry_missing_daily = False
        else:
            self._retry_count += 1
            self._last_retry_at = time.monotonic()
            self._pending_retry_missing_daily = any(
                "daily_bars_incomplete" in str(err) for err in retryable_errors
            )
            if self._retry_count >= _MAX_DAILY_RETRIES:
                self._today_done = today_str
                logger.warning(
                    "缓存增量调度器达到当日最大重试次数(%d)，停止当日重试 | trade_date=%s errors=%s",
                    _MAX_DAILY_RETRIES,
                    today_str,
                    retryable_errors,
                )
            else:
                logger.warning(
                    "缓存增量调度器存在可重试关键失败，%.0fs 后重试 (%d/%d) | trade_date=%s errors=%s",
                    _RETRY_COOLDOWN_SECONDS,
                    self._retry_count,
                    _MAX_DAILY_RETRIES,
                    today_str,
                    retryable_errors,
                )
        # 持久化执行摘要到 Redis（容器重建后可追溯）+ 内存状态（API 可见）
        try:
            from app.services.data.cache import get_market_cache

            get_market_cache().put_static(
                f"warmup_daily_summary:{today_str}", summary
            )
        except Exception:
            logger.debug("warmup 日级摘要持久化失败", exc_info=True)
        _update_state(daily_incremental=summary)
        logger.info(
            "缓存增量调度器执行完成 | trade_date=%s symbols=%s daily_coverage=%s errors=%d",
            today_str,
            summary.get("symbol_count", 0),
            summary.get("daily_bars_coverage"),
            len(summary.get("errors", [])),
        )


_SCHEDULER: CacheScheduler | None = None
_SCHEDULER_LOCK = threading.Lock()


def start_cache_scheduler() -> None:
    from app.core.config import settings

    global _SCHEDULER
    if not settings.cache_scheduler_enabled:
        logger.info("缓存增量调度器未启用 (cache_scheduler_enabled=false)")
        return
    with _SCHEDULER_LOCK:
        if _SCHEDULER is None:
            _SCHEDULER = CacheScheduler()
        _SCHEDULER.start()


def shutdown_cache_scheduler() -> None:
    global _SCHEDULER
    with _SCHEDULER_LOCK:
        if _SCHEDULER is not None:
            _SCHEDULER.shutdown()
            _SCHEDULER = None
