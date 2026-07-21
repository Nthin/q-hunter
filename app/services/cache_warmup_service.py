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

    def run_daily_incremental(self, trade_date: str) -> dict[str, Any]:
        """缓存单个交易日的增量数据。返回执行摘要。"""
        summary: dict[str, Any] = {"trade_date": trade_date, "errors": []}

        symbols = self._get_sh_sz_symbols()
        if not symbols:
            summary["errors"].append("股票列表获取失败")
            return summary
        summary["symbol_count"] = len(symbols)

        # 日线：拉取当日（provider 内部会与已缓存数据合并）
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

        with ThreadPoolExecutor(max_workers=min(8, len(symbols))) as executor:
            futures = [executor.submit(_fetch_daily, sym) for sym in symbols]
            for f in as_completed(futures):
                f.result()
        summary["daily_bars"] = done

        # 北向资金
        try:
            self._akshare.market_flow.get_northbound_holdings_today_rank()
            summary["northbound"] = "ok"
        except Exception as e:
            summary["northbound"] = "failed"
            summary["errors"].append(f"northbound: {e}")

        # 龙虎榜
        try:
            self._akshare.market_flow.get_dragon_tiger_standardized(trade_date)
            summary["dragon_tiger"] = "ok"
        except Exception as e:
            summary["dragon_tiger"] = "failed"
            summary["errors"].append(f"dragon_tiger: {e}")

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
        """逐交易日拉取龙虎榜；北向今日排行接口仅支持当前快照，统一只调 1 次。"""
        _update_state(stage="market_daily", progress_pct=32.0)
        # 北向：今日排行接口无法按历史日期回溯，调一次即可（仅内存 4h）
        try:
            self._akshare.market_flow.get_northbound_holdings_today_rank()
        except Exception:
            logger.debug("北向今日排行预缓存失败", exc_info=True)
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


class CacheScheduler:
    """每日收盘后自动缓存当日增量数据（守护线程）。"""

    def __init__(self) -> None:
        self._stop_event = Event()
        self._thread: Thread | None = None
        self._today_done: str = ""
        self._daily_worker_wait_logged_date: str = ""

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

        # 判断是否在执行窗口（配置时间起 30 分钟内）
        target_minutes = (
            settings.cache_scheduler_hour * 60 + settings.cache_scheduler_minute
        )
        current_minutes = now_cst.hour * 60 + now_cst.minute
        if not (target_minutes <= current_minutes < target_minutes + 30):
            return

        # 判断今天是否交易日
        from app.services.data.akshare_provider import AkshareProvider

        provider = AkshareProvider()
        cal_result = provider.bars.get_trade_calendar(today_str, today_str)
        if not cal_result.ok or not cal_result.data or today_str not in cal_result.data:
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
        summary = svc.run_daily_incremental(today_str)
        self._today_done = today_str
        logger.info(
            "缓存增量调度器执行完成 | trade_date=%s symbols=%s errors=%d",
            today_str,
            summary.get("symbol_count", 0),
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
