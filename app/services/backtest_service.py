"""回测引擎核心服务。

T8-B 阶段实现：完整的回测闭环执行逻辑。
遵循架构文档 §9.0 和 §9.1 的流程约定。
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import date as date_type
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.db.engine import SessionLocal
from app.db.models import (
    BacktestDailySnapshot,
    BacktestRun,
    BacktestTrade,
    DecisionSnapshot,
    StrategyGroup,
    StrategyGroupMember,
)
from app.domain.factors.base import FactorCache, FactorContext
from app.domain.strategies.base import StrategyCategory, StrategyContext, StrategyStatus
from app.domain.strategies.registry import get_registry
from app.domain.strategies.signal_aggregator import ActionVerdict, aggregate_signals
from app.services.data.akshare_provider import AkshareProvider


# ---------------------------------------------------------------------------
# 交易约束常量
# ---------------------------------------------------------------------------

_COMMISSION_RATE = 0.00025   # 万2.5，双向
_STAMP_TAX_RATE = 0.001      # 印花税 千1，仅卖出
_SLIPPAGE_BPS = 0.0005       # 滑点 5bps
_MIN_COMMISSION = 5.0        # 最低佣金 5 元
_LOT_SIZE = 100              # A股最小买入单位 100 股
_CANDIDATE_CHUNK_SIZE = 50
_PROGRESS_MIN_STEP = 2.0
_PROGRESS_MIN_INTERVAL_SECONDS = 1.0

logger = logging.getLogger("backtest.service")

_UNIVERSE_BOARD_KEYS: set[str] = {
    "sh_main",
    "sz_main",
    "chinext",
    "star",
    "bse",
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class _RunProgressReporter:
    """独立 session 的进度写入器，避免频繁 commit 主执行 session。"""

    def __init__(
        self,
        run_id: int,
        min_step: float = _PROGRESS_MIN_STEP,
        min_interval_seconds: float = _PROGRESS_MIN_INTERVAL_SECONDS,
    ) -> None:
        self.run_id = run_id
        self.min_step = min_step
        self.min_interval_seconds = min_interval_seconds
        self._last_stage: str | None = None
        self._last_progress: float | None = None
        self._last_persisted_at = 0.0

    def update(self, stage: str, progress_pct: float, *, force: bool = False) -> None:
        clamped_progress = max(0.0, min(100.0, float(progress_pct)))
        now = time.monotonic()
        should_persist = force
        if not should_persist:
            should_persist = self._last_stage != stage
        if not should_persist and self._last_progress is None:
            should_persist = True
        if not should_persist and self._last_progress is not None:
            should_persist = abs(clamped_progress - self._last_progress) >= self.min_step
        if not should_persist:
            should_persist = (now - self._last_persisted_at) >= self.min_interval_seconds
        if not should_persist and clamped_progress >= 100.0:
            should_persist = True

        if not should_persist:
            return

        db = SessionLocal()
        try:
            run = db.get(BacktestRun, self.run_id)
            if run is None or run.status in ("completed", "failed"):
                return
            run.stage = stage
            run.progress_pct = clamped_progress
            db.commit()
            self._last_stage = stage
            self._last_progress = clamped_progress
            self._last_persisted_at = now
        except OperationalError:
            db.rollback()
            logger.exception(
                "回测进度写入失败，已降级忽略 | run_id=%s stage=%s progress=%.2f",
                self.run_id,
                stage,
                clamped_progress,
            )
        except Exception:
            db.rollback()
            logger.exception(
                "回测进度写入失败，已降级忽略 | run_id=%s stage=%s progress=%.2f",
                self.run_id,
                stage,
                clamped_progress,
            )
        finally:
            db.close()


class BacktestEngine:
    """回测引擎核心。

    负责一次完整回测的全生命周期管理：
    粗筛候选池 → 策略评估 → 信号聚合 → 模拟交易 → 汇总指标。
    """

    def __init__(self, db: Session) -> None:
        self.db = db
        self.provider = AkshareProvider()
        self.registry = get_registry()

    @staticmethod
    def _safe_repr(value: Any, limit: int = 240) -> str:
        try:
            text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        except TypeError:
            text = repr(value)
        if len(text) <= limit:
            return text
        return f"{text[: limit - 3]}..."

    def _format_stage_exception(
        self,
        stage: str,
        exc: Exception,
        **context: Any,
    ) -> str:
        parts = [f"stage={stage}"]
        parts.extend(
            f"{key}={self._safe_repr(value)}"
            for key, value in context.items()
            if value is not None
        )
        parts.append(f"error={type(exc).__name__}: {exc}")
        return "回测阶段异常 | " + " | ".join(parts)

    def _format_provider_failure(
        self,
        stage: str,
        result: Any,
        **context: Any,
    ) -> str:
        parts = [f"stage={stage}"]
        parts.extend(
            f"{key}={self._safe_repr(value)}"
            for key, value in context.items()
            if value is not None
        )
        status = getattr(result, "status", None)
        status_text = getattr(status, "value", status)
        if status_text is not None:
            parts.append(f"provider_status={status_text}")
        query_info = getattr(result, "query_info", None)
        if query_info:
            parts.append(f"query={self._safe_repr(query_info)}")
        detail = getattr(result, "error_message", None) or getattr(result, "degrade_reason", None)
        if detail:
            parts.append(f"detail={detail}")
        return "回测阶段失败 | " + " | ".join(parts)

    # ------------------------------------------------------------------
    # 主入口
    # ------------------------------------------------------------------

    def create_pending_run(
        self,
        group_id: int,
        start_date: str,
        end_date: str,
        initial_cash: float = 1_000_000.0,
        universe: dict[str, Any] | None = None,
    ) -> BacktestRun:
        """创建 pending 状态回测任务记录。"""
        group = self.db.get(StrategyGroup, group_id)
        if group is None:
            raise ValueError(f"策略组 {group_id} 不存在")

        members = (
            self.db.query(StrategyGroupMember)
            .filter(
                StrategyGroupMember.group_id == group_id,
                StrategyGroupMember.enabled.is_(True),
            )
            .all()
        )
        if not members:
            raise ValueError(f"策略组 {group_id} 没有已启用的成员")
        executable_members = [
            member
            for member in members
            if (
                (meta := self.registry.get_meta(member.strategy_code)) is not None
                and meta.status == StrategyStatus.ENABLED
                and self.registry.get_instance(member.strategy_code) is not None
            )
        ]
        if not executable_members:
            raise ValueError(f"策略组 {group_id} 当前没有可执行的正式回测策略")

        snapshots = self._build_run_snapshots(
            group,
            members,
            start_date,
            end_date,
            initial_cash,
            universe=universe,
        )
        run = BacktestRun(
            group_id=group_id,
            status="pending",
            stage="queued",
            progress_pct=0.0,
            start_date=start_date,
            end_date=end_date,
            group_snapshot=snapshots["group_snapshot"],
            strategy_fingerprints=snapshots["strategy_fingerprints"],
            provider_manifest=snapshots["provider_manifest"],
            action_policy_snapshot=snapshots["action_policy_snapshot"],
            input_manifest=snapshots["input_manifest"],
        )
        self.db.add(run)
        self.db.commit()
        self.db.refresh(run)
        return run

    def run_backtest(
        self,
        group_id: int,
        start_date: str,
        end_date: str,
        initial_cash: float = 1_000_000.0,
        run_id: int | None = None,
        universe: dict[str, Any] | None = None,
    ) -> BacktestRun:
        """执行一次完整回测。

        同步执行，返回更新后的 BacktestRun 记录。
        """
        # 1. 加载策略组 + 成员
        group = self.db.get(StrategyGroup, group_id)
        if group is None:
            raise ValueError(f"策略组 {group_id} 不存在")

        members = (
            self.db.query(StrategyGroupMember)
            .filter(
                StrategyGroupMember.group_id == group_id,
                StrategyGroupMember.enabled.is_(True),
            )
            .all()
        )
        if not members:
            raise ValueError(f"策略组 {group_id} 没有已启用的成员")

        # 2. 获取或创建 BacktestRun，并更新为 running
        if run_id is not None:
            run = self.db.get(BacktestRun, run_id)
            if run is None:
                raise ValueError(f"回测记录 {run_id} 不存在")
            run.status = "running"
            run.stage = "initializing"
            run.progress_pct = 0.0
            run.error_message = None
            run.started_at = _utc_now()
            run.finished_at = None
            self.db.commit()
            self.db.refresh(run)
        else:
            snapshots = self._build_run_snapshots(
                group,
                members,
                start_date,
                end_date,
                initial_cash,
                universe=universe,
            )
            run = BacktestRun(
                group_id=group_id,
                status="running",
                stage="initializing",
                progress_pct=0.0,
                start_date=start_date,
                end_date=end_date,
                group_snapshot=snapshots["group_snapshot"],
                strategy_fingerprints=snapshots["strategy_fingerprints"],
                provider_manifest=snapshots["provider_manifest"],
                action_policy_snapshot=snapshots["action_policy_snapshot"],
                input_manifest=snapshots["input_manifest"],
                started_at=_utc_now(),
            )
            self.db.add(run)
            self.db.commit()
            self.db.refresh(run)

        progress_reporter = _RunProgressReporter(run.id)

        try:
            # 3. 获取交易日历
            self._update_progress(
                run,
                stage="loading_calendar",
                progress_pct=5.0,
                reporter=progress_reporter,
                force=True,
            )
            cal_result = self.provider.get_trade_calendar(start_date, end_date)
            if not cal_result.ok:
                raise RuntimeError(
                    self._format_provider_failure(
                        "loading.trade_calendar",
                        cal_result,
                        group_id=group_id,
                        start_date=start_date,
                        end_date=end_date,
                    )
                )
            trade_dates: list[str] = cal_result.data

            # 4. 初始化虚拟账户
            cash = initial_cash
            positions: dict[str, dict[str, Any]] = {}
            # {symbol: {"qty": int, "avg_cost": float, "buy_date": str}}

            # 加载策略实例（仅使用 enabled 成员对应的已启用策略）
            strategies: dict[str, Any] = {}
            for member in members:
                instance = self.registry.get_instance(member.strategy_code)
                meta = self.registry.get_meta(member.strategy_code)
                if (
                    instance is not None
                    and meta is not None
                    and meta.status == StrategyStatus.ENABLED
                ):
                    strategies[member.strategy_code] = instance
            if not strategies:
                raise RuntimeError(
                    f"策略组 {group_id} 当前没有可执行的正式回测策略"
                )

            # 5. 遍历每个交易日
            prev_portfolio_value = initial_cash
            # 粗筛候选池仅在本次回测开始时获取一次，避免逐日重复拉取全量股票列表
            try:
                coarse_candidates = self._get_coarse_candidates(
                    group,
                    members,
                    universe=universe,
                )
            except Exception as exc:
                raise RuntimeError(
                    self._format_stage_exception(
                        "loading.coarse_candidates",
                        exc,
                        group_id=group_id,
                        universe=universe,
                    )
                ) from exc
            try:
                self._update_progress(
                    run,
                    stage="loading_market_data",
                    progress_pct=10.0,
                    reporter=progress_reporter,
                )
                preloaded_daily_bars = self._prefetch_daily_bars(
                    symbols=coarse_candidates,
                    start_date=start_date,
                    end_date=end_date,
                    lookback_days=60,
                    progress_callback=lambda processed, total: self._update_progress(
                        run,
                        stage="loading_market_data",
                        progress_pct=10.0 + (15.0 * processed / max(total, 1)),
                        reporter=progress_reporter,
                    ),
                )
            except Exception as exc:
                raise RuntimeError(
                    self._format_stage_exception(
                        "loading.prefetch_daily_bars",
                        exc,
                        group_id=group_id,
                        symbol_count=len(coarse_candidates),
                        start_date=start_date,
                        end_date=end_date,
                    )
                ) from exc

            total_days = max(len(trade_dates), 1)
            total_chunks = max(
                1,
                (len(coarse_candidates) + _CANDIDATE_CHUNK_SIZE - 1) // _CANDIDATE_CHUNK_SIZE,
            )
            for idx, trade_date in enumerate(trade_dates, start=1):
                try:
                    cash, positions, _day_trades, close_price_map = self._process_trading_day(
                        trade_date=trade_date,
                        run=run,
                        group=group,
                        members=members,
                        coarse_candidates=coarse_candidates,
                        preloaded_daily_bars=preloaded_daily_bars,
                        cash=cash,
                        positions=positions,
                        strategies=strategies,
                        prev_portfolio_value=prev_portfolio_value,
                        progress_callback=lambda chunk_done, chunk_total, day_index=idx: self._update_progress(
                            run,
                            stage="evaluating",
                            progress_pct=25.0
                            + (
                                70.0
                                * ((((day_index - 1) * total_chunks) + chunk_done)
                                / max(total_days * total_chunks, 1))
                            ),
                            reporter=progress_reporter,
                        ),
                    )
                except Exception as exc:
                    raise RuntimeError(
                        self._format_stage_exception(
                            "evaluating.process_trading_day",
                            exc,
                            group_id=group_id,
                            trade_date=trade_date,
                            symbol_count=len(coarse_candidates),
                        )
                    ) from exc
                # 计算当日持仓市值
                positions_value = self._calc_positions_value(
                    trade_date,
                    positions,
                    close_price_map,
                    preloaded_daily_bars=preloaded_daily_bars,
                )
                portfolio_value = cash + positions_value

                # 计算日收益率
                daily_return = (
                    (portfolio_value - prev_portfolio_value) / prev_portfolio_value
                    if prev_portfolio_value > 0
                    else 0.0
                )

                # 保存日快照
                snap = BacktestDailySnapshot(
                    run_id=run.id,
                    trade_date=trade_date,
                    portfolio_value=portfolio_value,
                    cash=cash,
                    daily_return=daily_return,
                    drawdown=None,  # 后续在汇总阶段统一计算
                    position_snapshot={
                        sym: {
                            "qty": pos["qty"],
                            "avg_cost": pos["avg_cost"],
                            "buy_date": pos["buy_date"],
                        }
                        for sym, pos in positions.items()
                    },
                )
                self.db.add(snap)
                self.db.commit()

                prev_portfolio_value = portfolio_value

            # 6. 计算汇总指标
            self._update_progress(
                run,
                stage="summarizing",
                progress_pct=98.0,
                reporter=progress_reporter,
                force=True,
            )
            summary = self._calculate_summary(run.id, initial_cash)

            # 7. 更新 BacktestRun
            run.status = "completed"
            run.stage = "completed"
            run.progress_pct = 100.0
            run.finished_at = _utc_now()
            run.total_return = summary.get("total_return")
            run.annualized_return = summary.get("annualized_return")
            run.max_drawdown = summary.get("max_drawdown")
            run.sharpe_ratio = summary.get("sharpe_ratio")
            run.win_rate = summary.get("win_rate")
            run.trade_count = summary.get("trade_count")
            self.db.commit()
            self.db.refresh(run)
            progress_reporter.update("completed", 100.0, force=True)

        except Exception as exc:
            # 回测失败：更新状态
            failed_stage = run.stage
            self.db.rollback()
            persisted_run = self.db.get(BacktestRun, run.id)
            target_run = persisted_run or run
            target_run.status = "failed"
            target_run.stage = "failed"
            target_run.error_message = (
                "回测运行失败 | "
                f"run_id={run.id} | group_id={group_id} | failed_stage={failed_stage} | "
                f"start_date={start_date} | end_date={end_date} | "
                f"error={type(exc).__name__}: {exc}"
            )
            target_run.finished_at = _utc_now()
            self.db.commit()
            self.db.refresh(target_run)
            raise

        return run

    def _update_progress(
        self,
        run: BacktestRun,
        stage: str,
        progress_pct: float,
        reporter: _RunProgressReporter | None = None,
        *,
        force: bool = False,
    ) -> None:
        clamped = max(0.0, min(100.0, float(progress_pct)))
        if reporter is not None:
            # reporter 使用独立 session 更新进度，主 session 不能有未提交的脏写
            # 否则 PostgreSQL 行锁会导致 reporter 的 UPDATE 阻塞
            if self.db.dirty:
                self.db.commit()
            reporter.update(stage, clamped, force=force)
            return
        run.stage = stage
        run.progress_pct = clamped
        self.db.commit()

    def _prefetch_daily_bars(
        self,
        symbols: list[str],
        start_date: str,
        end_date: str,
        lookback_days: int = 60,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> dict[str, Any]:
        """按 symbol 一次性预拉取全区间日线，减少重复 provider 调用。

        使用 ThreadPoolExecutor 并发拉取，AkshareProvider 内部的
        _throttle_lock 保证全局限速安全。
        """
        if not symbols:
            if progress_callback is not None:
                progress_callback(1, 1)
            return {}
        start_dt = date_type.fromisoformat(start_date)
        preload_start = (start_dt - timedelta(days=lookback_days)).isoformat()

        bars_cache: dict[str, Any] = {}
        total = len(symbols)
        completed_count = 0
        lock = __import__("threading").Lock()

        def _fetch_one(symbol: str) -> tuple[str, Any]:
            result = self.provider.get_daily_bars(symbol, preload_start, end_date)
            if not result.available or result.data is None or result.data.empty:
                return symbol, None
            daily_bars = result.data
            if "date" in daily_bars.columns:
                normalized = daily_bars.copy()
                normalized["__bt_date_key"] = normalized["date"].astype(str).str.slice(0, 10)
                daily_bars = normalized.sort_values("__bt_date_key").reset_index(drop=True)
            return symbol, daily_bars

        from concurrent.futures import ThreadPoolExecutor, as_completed

        max_workers = min(8, max(1, len(symbols)))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(_fetch_one, sym): sym for sym in symbols}
            for future in as_completed(futures):
                try:
                    symbol, daily_bars = future.result()
                    if daily_bars is not None:
                        bars_cache[symbol] = daily_bars
                except Exception:
                    logger.debug(
                        "并发预拉取日线失败 | symbol=%s",
                        futures[future],
                        exc_info=True,
                    )
                with lock:
                    completed_count += 1
                    if progress_callback is not None:
                        progress_callback(completed_count, total)
        return bars_cache

    @staticmethod
    def _iter_symbol_chunks(symbols: list[str], chunk_size: int = _CANDIDATE_CHUNK_SIZE):
        for idx in range(0, len(symbols), chunk_size):
            yield symbols[idx: idx + chunk_size]

    # ------------------------------------------------------------------
    # 快照构建
    # ------------------------------------------------------------------

    def _build_run_snapshots(
        self,
        group: StrategyGroup,
        members: list[StrategyGroupMember],
        start_date: str,
        end_date: str,
        initial_cash: float,
        universe: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """构建运行快照字段，用于回测可重现性追溯。"""
        # 策略组基本配置快照
        group_snapshot = {
            "id": group.id,
            "name": group.name,
            "universe_scope": group.universe_scope,
            "signal_threshold": group.signal_threshold,
            "max_positions": group.max_positions,
            "max_position_pct": group.max_position_pct,
            "avoid_policy": group.avoid_policy,
            "rebalance_schedule": group.rebalance_schedule,
            "members": [
                {
                    "strategy_code": m.strategy_code,
                    "weight": m.weight,
                    "role": m.role,
                }
                for m in members
            ],
        }

        # 策略指纹：基于元数据 + 默认参数的 hash
        strategy_fingerprints: dict[str, str] = {}
        for member in members:
            meta = self.registry.get_meta(member.strategy_code)
            if meta is not None:
                raw = json.dumps(
                    {
                        "code": meta.code,
                        "name": meta.name,
                        "status": meta.status,
                        "default_params": meta.default_params,
                        "factor_dependencies": meta.factor_dependencies,
                    },
                    sort_keys=True,
                )
                strategy_fingerprints[member.strategy_code] = hashlib.md5(
                    raw.encode()
                ).hexdigest()

        # provider 状态清单
        provider_manifest = {
            "akshare": "active",
            "itick": "unavailable",
        }

        # 动作策略快照
        action_policy_snapshot = group.action_policy or {}

        # 输入参数清单
        input_manifest: dict[str, Any] = {
            "start_date": start_date,
            "end_date": end_date,
            "initial_cash": initial_cash,
            "group_id": group.id,
        }
        if universe:
            input_manifest["universe"] = universe

        return {
            "group_snapshot": group_snapshot,
            "strategy_fingerprints": strategy_fingerprints,
            "provider_manifest": provider_manifest,
            "action_policy_snapshot": action_policy_snapshot,
            "input_manifest": input_manifest,
        }

    # ------------------------------------------------------------------
    # 粗筛候选池
    # ------------------------------------------------------------------

    def _get_coarse_candidates(
        self,
        group: StrategyGroup,
        members: list[StrategyGroupMember],
        universe: dict[str, Any] | None = None,
    ) -> list[str]:
        """粗筛候选池（Phase 1 冻结规则）。

        1. 获取 A 股列表 → 基础过滤（排除 ST/创业板/科创板/北交所）
        2. 截断到 300 只
        返回代码列表（6 位数字格式）。
        """
        result = self.provider.get_stock_list()
        if not result.available or result.data is None:
            raise RuntimeError(
                self._format_provider_failure(
                    "loading.stock_list",
                    result,
                    group_id=group.id,
                    universe=universe,
                )
            )

        df = result.data
        # 提取代码列（列名可能是 "code"/"股票代码"/"代码" 等）
        code_col = None
        name_col = None
        for col in df.columns:
            col_lower = str(col).lower()
            if col_lower in ("code", "股票代码", "代码"):
                code_col = col
            if col_lower in ("name", "股票名称", "名称"):
                name_col = col

        # 若未找到标准列，尝试第一列为 code
        if code_col is None and len(df.columns) >= 1:
            code_col = df.columns[0]
        if name_col is None and len(df.columns) >= 2:
            name_col = df.columns[1]

        if universe is not None:
            return self._resolve_universe_symbols(universe, df)

        candidates = []
        for _, row in df.iterrows():
            code = str(row[code_col]).strip().zfill(6) if code_col else ""
            name = str(row[name_col]).strip() if name_col else ""

            if not code or len(code) < 6:
                continue

            # 排除创业板（3xxxxx）、科创板（688xxx）、北交所（8xxxxx/4xxxxx/92xxxx）
            if code.startswith("3") or code.startswith("688") or code.startswith("8") or code.startswith("4") or code.startswith("92"):
                continue

            # 排除 ST 及 *ST
            if "ST" in name.upper():
                continue

            candidates.append(code)

        # Phase 1 简化：按代码排序后截断到 300
        candidates = sorted(set(candidates))[:300]
        return candidates

    def get_universe_catalog(self) -> list[dict[str, str]]:
        """返回稳定版标的范围目录：code/name/board。"""
        result = self.provider.get_stock_list()
        if not result.available or result.data is None:
            return []

        catalog: list[dict[str, str]] = []
        for code, name in self._extract_stock_entries(result.data):
            board = self._classify_board(code)
            if board is None:
                continue
            catalog.append({"code": code, "name": name, "board": board})

        catalog.sort(key=lambda item: item["code"])
        return catalog

    def _resolve_universe_symbols(self, universe: dict[str, Any], stock_df: Any) -> list[str]:
        """将 universe 选择解析为最终 symbol 列表。"""
        entries = self._extract_stock_entries(stock_df)
        code_to_board: dict[str, str] = {}
        for code, _ in entries:
            board = self._classify_board(code)
            if board is not None:
                code_to_board[code] = board

        scope = str(universe.get("scope") or "all").lower()
        selected_boards = {
            str(board).strip().lower()
            for board in (universe.get("boards") or [])
            if str(board).strip().lower() in _UNIVERSE_BOARD_KEYS
        }
        selected_stocks: set[str] = set()
        for stock in (universe.get("stocks") or []):
            raw = str(stock).strip()
            if not raw:
                continue
            normalized = raw.zfill(6)
            if len(normalized) == 6 and normalized.isdigit():
                selected_stocks.add(normalized)

        if scope == "all":
            return sorted(code_to_board.keys())

        symbols: set[str] = set()
        if selected_boards:
            symbols.update(
                code
                for code, board in code_to_board.items()
                if board in selected_boards
            )
        symbols.update(selected_stocks)
        return sorted(symbols)

    def _extract_stock_entries(self, df: Any) -> list[tuple[str, str]]:
        """从 provider 返回 dataframe 中提取 (code, name)。"""
        code_col = None
        name_col = None
        for col in df.columns:
            col_lower = str(col).lower()
            if col_lower in ("code", "股票代码", "代码"):
                code_col = col
            if col_lower in ("name", "股票名称", "名称"):
                name_col = col

        if code_col is None and len(df.columns) >= 1:
            code_col = df.columns[0]
        if name_col is None and len(df.columns) >= 2:
            name_col = df.columns[1]

        entries: list[tuple[str, str]] = []
        for _, row in df.iterrows():
            code = str(row[code_col]).strip().zfill(6) if code_col else ""
            name = str(row[name_col]).strip() if name_col else ""
            if not code or len(code) != 6 or not code.isdigit():
                continue
            entries.append((code, name))
        return entries

    @staticmethod
    def _classify_board(code: str) -> str | None:
        if code.startswith("688"):
            return "star"
        if code.startswith("300") or code.startswith("301"):
            return "chinext"
        if code.startswith("8") or code.startswith("4") or code.startswith("92"):
            return "bse"
        if code.startswith("60"):
            return "sh_main"
        if code.startswith("00") or code.startswith("001") or code.startswith("002"):
            return "sz_main"
        return None

    # ------------------------------------------------------------------
    # 单日处理
    # ------------------------------------------------------------------

    def _process_trading_day(
        self,
        trade_date: str,
        run: BacktestRun,
        group: StrategyGroup,
        members: list[StrategyGroupMember],
        coarse_candidates: list[str],
        preloaded_daily_bars: dict[str, Any],
        cash: float,
        positions: dict[str, dict[str, Any]],
        strategies: dict[str, Any],
        prev_portfolio_value: float,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> tuple[float, dict[str, Any], list[BacktestTrade], dict[str, float]]:
        """处理单个交易日。返回 (new_cash, new_positions, trades, close_price_map)。"""
        all_trades: list[BacktestTrade] = []
        # 当日价格缓存：避免同一交易日重复查询同一股票收盘价
        close_price_map: dict[str, float] = {}

        # 构建权重字典（strategy_code → weight）
        weights = {m.strategy_code: m.weight for m in members}

        # 1. 使用预先获取的粗筛候选池
        candidate_chunks = list(self._iter_symbol_chunks(coarse_candidates)) or [[]]

        # 2. 对每只候选股票评估
        open_signals: list[tuple[str, float, str]] = []
        exit_signals: set[str] = set()   # 需要卖出的持仓 symbol
        day_decision_snaps: list[DecisionSnapshot] = []
        total_chunks = len(candidate_chunks)
        for chunk_idx, candidate_chunk in enumerate(candidate_chunks, start=1):
            (
                batch_open_signals,
                batch_exit_signals,
                batch_close_price_map,
                batch_decision_snaps,
            ) = self._evaluate_candidate_batch(
                trade_date=trade_date,
                run=run,
                group=group,
                positions=positions,
                weights=weights,
                strategies=strategies,
                candidates=candidate_chunk,
                preloaded_daily_bars=preloaded_daily_bars,
            )
            open_signals.extend(batch_open_signals)
            exit_signals.update(batch_exit_signals)
            close_price_map.update(batch_close_price_map)
            if batch_decision_snaps:
                day_decision_snaps.extend(batch_decision_snaps)
            if progress_callback is not None:
                progress_callback(chunk_idx, total_chunks)

        # 按交易日批量写入 DecisionSnapshot，减少 session 脏对象数量
        if day_decision_snaps:
            self.db.add_all(day_decision_snaps)

        # 3. 执行卖出（先卖再买，T+1 约束）
        for symbol in list(exit_signals):
            if symbol not in positions:
                continue
            pos = positions[symbol]
            # T+1 约束：当日买入不可卖出
            if pos.get("buy_date") == trade_date:
                continue

            # 获取当日收盘价
            price = self._get_close_price(
                symbol,
                trade_date,
                close_price_map,
                preloaded_daily_bars=preloaded_daily_bars,
            )
            if price is None:
                continue

            cash, positions, trade = self._execute_sell(
                symbol=symbol,
                price=price,
                cash=cash,
                positions=positions,
                run_id=run.id,
                trade_date=trade_date,
                trigger_code="exit_signal",
            )
            if trade is not None:
                all_trades.append(trade)

        # 4. 执行买入（按 hunt_score 排序，资金和持仓数量限制）
        open_signals.sort(key=lambda x: x[1], reverse=True)

        current_positions_value = self._calc_positions_value(
            trade_date,
            positions,
            close_price_map,
            preloaded_daily_bars=preloaded_daily_bars,
        )
        portfolio_value = cash + current_positions_value

        for symbol, hunt_score, trigger_code in open_signals:
            # 已有持仓则跳过（避免重复买入）
            if symbol in positions:
                continue

            # 持仓数量上限
            if len(positions) >= group.max_positions:
                break

            # 获取当日收盘价
            price = self._get_close_price(
                symbol,
                trade_date,
                close_price_map,
                preloaded_daily_bars=preloaded_daily_bars,
            )
            if price is None:
                continue

            cash, positions, trade = self._execute_buy(
                symbol=symbol,
                price=price,
                cash=cash,
                positions=positions,
                group=group,
                run_id=run.id,
                trade_date=trade_date,
                trigger_code=trigger_code,
                portfolio_value=portfolio_value,
            )
            if trade is not None:
                all_trades.append(trade)

        if all_trades:
            self.db.add_all(all_trades)

        return cash, positions, all_trades, close_price_map

    def _evaluate_candidate_batch(
        self,
        trade_date: str,
        run: BacktestRun,
        group: StrategyGroup,
        positions: dict[str, dict[str, Any]],
        weights: dict[str, float],
        strategies: dict[str, Any],
        candidates: list[str],
        preloaded_daily_bars: dict[str, Any],
    ) -> tuple[
        list[tuple[str, float, str]],
        set[str],
        dict[str, float],
        list[DecisionSnapshot],
    ]:
        open_signals: list[tuple[str, float, str]] = []
        exit_signals: set[str] = set()
        close_price_map: dict[str, float] = {}
        decision_snaps: list[DecisionSnapshot] = []

        for symbol in candidates:
            daily_bars = self._slice_daily_bars_until(
                preloaded_daily_bars.get(symbol),
                trade_date,
            )
            if daily_bars.empty:
                continue
            if "close" in daily_bars.columns:
                try:
                    close_price_map[symbol] = float(daily_bars["close"].iloc[-1])
                except (IndexError, ValueError, TypeError):
                    pass

            factor_ctx = FactorContext(
                symbol=symbol,
                trade_date=trade_date,
                daily_bars=daily_bars,
                minute_bars=None,
                northbound=None,
                dragon_tiger=None,
                events=[],
                event_scores={},
                extra={},
            )

            factor_cache = FactorCache()
            hunt_results = []
            avoid_results = []

            for code, strategy_instance in strategies.items():
                meta = self.registry.get_meta(code)
                if meta is None:
                    continue

                ctx = StrategyContext(
                    factor_ctx=factor_ctx,
                    factor_cache=factor_cache,
                    params=meta.default_params,
                )
                try:
                    result = strategy_instance.evaluate(ctx, symbol)
                except Exception:
                    continue

                if meta.category == StrategyCategory.HUNT:
                    hunt_results.append(result)
                else:
                    avoid_results.append(result)

            aggregated = aggregate_signals(
                symbol=symbol,
                trade_date=trade_date,
                hunt_results=hunt_results,
                avoid_results=avoid_results,
                weights={code: weights.get(code, 1.0) for code in weights},
                threshold=group.signal_threshold,
                avoid_policy=group.avoid_policy,
            )

            decision_snaps.append(
                DecisionSnapshot(
                    context_type="backtest",
                    context_id=run.id,
                    symbol=symbol,
                    decision_time=datetime.fromisoformat(f"{trade_date}T15:00:00+00:00"),
                    hunt_signals=[
                        {
                            "strategy_code": r.strategy_code,
                            "status": r.status.value,
                            "score": r.score,
                            "reason": r.reason,
                        }
                        for r in hunt_results
                    ],
                    avoid_hits=[
                        {
                            "strategy_code": r.strategy_code,
                            "status": r.status.value,
                            "score": r.score,
                            "reason": r.reason,
                        }
                        for r in aggregated.avoid_hits
                    ],
                    final_action=aggregated.verdict.value,
                    final_score=aggregated.hunt_score,
                    reason_summary=aggregated.reason_summary,
                    extra=aggregated.detail,
                )
            )

            if aggregated.verdict == ActionVerdict.OPEN:
                trigger_code = (
                    aggregated.hunt_signals[0].strategy_code
                    if aggregated.hunt_signals
                    else ""
                )
                open_signals.append((symbol, aggregated.hunt_score or 0.0, trigger_code))

            if symbol in positions and aggregated.verdict in (
                ActionVerdict.EXIT,
                ActionVerdict.REDUCE,
            ):
                exit_signals.add(symbol)

        return open_signals, exit_signals, close_price_map, decision_snaps

    # ------------------------------------------------------------------
    # 买入执行
    # ------------------------------------------------------------------

    def _execute_buy(
        self,
        symbol: str,
        price: float,
        cash: float,
        positions: dict[str, dict[str, Any]],
        group: StrategyGroup,
        run_id: int,
        trade_date: str,
        trigger_code: str,
        portfolio_value: float,
    ) -> tuple[float, dict[str, Any], BacktestTrade | None]:
        """模拟买入（含佣金、滑点，100 股整数倍）。"""
        if price <= 0:
            return cash, positions, None

        # 滑点：买入按略高价成交
        exec_price = price * (1 + _SLIPPAGE_BPS)

        # 单票最大可投金额 = max_position_pct * portfolio_value
        max_invest = group.max_position_pct * portfolio_value

        # 可买股数（不超过 max_invest 且不超过可用现金）
        max_by_pct = int(max_invest / exec_price / _LOT_SIZE) * _LOT_SIZE
        max_by_cash = int(cash / exec_price / _LOT_SIZE) * _LOT_SIZE
        qty = min(max_by_pct, max_by_cash)

        if qty <= 0:
            return cash, positions, None

        gross_amount = qty * exec_price
        commission = max(gross_amount * _COMMISSION_RATE, _MIN_COMMISSION)
        total_cost = gross_amount + commission

        if total_cost > cash:
            # 资金不足，尝试减少至可负担的最大数量
            qty = int((cash - _MIN_COMMISSION) / exec_price / _LOT_SIZE) * _LOT_SIZE
            if qty <= 0:
                return cash, positions, None
            gross_amount = qty * exec_price
            commission = max(gross_amount * _COMMISSION_RATE, _MIN_COMMISSION)
            total_cost = gross_amount + commission

        cash -= total_cost

        # 更新持仓
        positions[symbol] = {
            "qty": qty,
            "avg_cost": exec_price,
            "buy_date": trade_date,
        }

        trade = BacktestTrade(
            run_id=run_id,
            symbol=symbol,
            direction="buy",
            entry_time=datetime.fromisoformat(f"{trade_date}T09:30:00+00:00"),
            entry_price=exec_price,
            quantity=qty,
            commission=commission,
            slippage_bps=_SLIPPAGE_BPS * 10000,
            trigger_strategy_code=trigger_code,
            extra={"gross_amount": gross_amount},
        )
        return cash, positions, trade

    # ------------------------------------------------------------------
    # 卖出执行
    # ------------------------------------------------------------------

    def _execute_sell(
        self,
        symbol: str,
        price: float,
        cash: float,
        positions: dict[str, dict[str, Any]],
        run_id: int,
        trade_date: str,
        trigger_code: str,
    ) -> tuple[float, dict[str, Any], BacktestTrade | None]:
        """模拟卖出（全量卖出持仓，含佣金、印花税、滑点）。"""
        if symbol not in positions or price <= 0:
            return cash, positions, None

        pos = positions[symbol]
        qty = pos["qty"]
        avg_cost = pos["avg_cost"]

        # 滑点：卖出按略低价成交
        exec_price = price * (1 - _SLIPPAGE_BPS)

        gross_amount = qty * exec_price
        commission = max(gross_amount * _COMMISSION_RATE, _MIN_COMMISSION)
        stamp_tax = gross_amount * _STAMP_TAX_RATE
        total_fee = commission + stamp_tax

        net_proceed = gross_amount - total_fee
        cash += net_proceed

        # 计算盈亏
        cost_basis = qty * avg_cost
        gross_pnl = gross_amount - cost_basis
        net_pnl = net_proceed - cost_basis

        # 移除持仓
        del positions[symbol]

        trade = BacktestTrade(
            run_id=run_id,
            symbol=symbol,
            direction="sell",
            exit_time=datetime.fromisoformat(f"{trade_date}T15:00:00+00:00"),
            exit_price=exec_price,
            quantity=qty,
            gross_pnl=gross_pnl,
            net_pnl=net_pnl,
            commission=commission,
            slippage_bps=_SLIPPAGE_BPS * 10000,
            trigger_strategy_code=trigger_code,
            extra={
                "stamp_tax": stamp_tax,
                "gross_amount": gross_amount,
                "avg_cost": avg_cost,
            },
        )
        return cash, positions, trade

    # ------------------------------------------------------------------
    # 辅助方法
    # ------------------------------------------------------------------

    def _get_close_price(
        self,
        symbol: str,
        trade_date: str,
        close_price_map: dict[str, float] | None = None,
        preloaded_daily_bars: dict[str, Any] | None = None,
    ) -> float | None:
        """获取指定日期的收盘价。"""
        if close_price_map is not None:
            cached_price = close_price_map.get(symbol)
            if cached_price is not None and cached_price > 0:
                return cached_price

        if preloaded_daily_bars is not None:
            sliced = self._slice_daily_bars_until(
                preloaded_daily_bars.get(symbol),
                trade_date,
            )
            if not sliced.empty and "close" in sliced.columns:
                try:
                    close_price = float(sliced["close"].iloc[-1])
                    if close_price_map is not None and close_price > 0:
                        close_price_map[symbol] = close_price
                    return close_price
                except (IndexError, ValueError, TypeError):
                    return None

        result = self.provider.get_daily_bars(symbol, trade_date, trade_date)
        if not result.available or result.data is None:
            return None
        df = result.data
        if df.empty or "close" not in df.columns:
            return None
        try:
            close_price = float(df["close"].iloc[-1])
            if close_price_map is not None and close_price > 0:
                close_price_map[symbol] = close_price
            return close_price
        except (IndexError, ValueError):
            return None

    def _calc_positions_value(
        self,
        trade_date: str,
        positions: dict[str, dict[str, Any]],
        close_price_map: dict[str, float] | None = None,
        preloaded_daily_bars: dict[str, Any] | None = None,
    ) -> float:
        """按当日收盘价估算持仓总市值。

        若无法获取价格则按持仓成本计算（保守估计）。
        """
        total = 0.0
        for symbol, pos in positions.items():
            price = self._get_close_price(
                symbol,
                trade_date,
                close_price_map,
                preloaded_daily_bars=preloaded_daily_bars,
            )
            if price is not None and price > 0:
                total += pos["qty"] * price
            else:
                # 降级：按成本价估算
                total += pos["qty"] * pos["avg_cost"]
        return total

    @staticmethod
    def _slice_daily_bars_until(daily_bars: Any, trade_date: str) -> Any:
        """按交易日切片日线数据（包含 trade_date）。"""
        if daily_bars is None:
            import pandas as pd

            return pd.DataFrame()
        if daily_bars.empty:
            return daily_bars

        if "__bt_date_key" in daily_bars.columns:
            date_keys = daily_bars["__bt_date_key"].to_numpy()
            end_idx = date_keys.searchsorted(trade_date, side="right")
            return daily_bars.iloc[:end_idx]
        if "date" in daily_bars.columns:
            normalized = daily_bars["date"].astype(str).str.slice(0, 10)
            return daily_bars[normalized <= trade_date]
        return daily_bars

    # ------------------------------------------------------------------
    # 汇总指标计算
    # ------------------------------------------------------------------

    def _calculate_summary(self, run_id: int, initial_cash: float) -> dict[str, Any]:
        """从 BacktestDailySnapshot 计算汇总指标。

        计算指标：total_return, annualized_return, max_drawdown,
        sharpe_ratio, win_rate, trade_count。
        """
        snapshots = (
            self.db.query(BacktestDailySnapshot)
            .filter(BacktestDailySnapshot.run_id == run_id)
            .order_by(BacktestDailySnapshot.trade_date)
            .all()
        )
        trades = (
            self.db.query(BacktestTrade)
            .filter(BacktestTrade.run_id == run_id)
            .all()
        )

        if not snapshots:
            return {}

        # 计算回撤并回写
        peak = initial_cash
        for snap in snapshots:
            if snap.portfolio_value > peak:
                peak = snap.portfolio_value
            drawdown = (peak - snap.portfolio_value) / peak if peak > 0 else 0.0
            snap.drawdown = drawdown
        self.db.commit()

        final_value = snapshots[-1].portfolio_value
        total_return = (final_value - initial_cash) / initial_cash if initial_cash > 0 else 0.0

        # 年化收益率（按 250 个交易日）
        n_days = len(snapshots)
        if n_days > 0 and total_return > -1:
            annualized_return = (1 + total_return) ** (250 / n_days) - 1
        else:
            annualized_return = 0.0

        # 最大回撤
        max_drawdown = max((s.drawdown or 0.0) for s in snapshots)

        # Sharpe 比率（简化：用日收益率计算）
        daily_returns = [
            s.daily_return for s in snapshots if s.daily_return is not None
        ]
        sharpe_ratio = None
        if len(daily_returns) > 1:
            import statistics
            mean_r = statistics.mean(daily_returns)
            std_r = statistics.stdev(daily_returns)
            if std_r > 0:
                # 年化 Sharpe（250 个交易日）
                sharpe_ratio = (mean_r / std_r) * (250 ** 0.5)

        # 胜率（已完成卖出交易中盈利的占比）
        sell_trades = [t for t in trades if t.direction == "sell"]
        win_rate = None
        if sell_trades:
            wins = sum(1 for t in sell_trades if (t.net_pnl or 0.0) > 0)
            win_rate = wins / len(sell_trades)

        trade_count = len(trades)

        return {
            "total_return": total_return,
            "annualized_return": annualized_return,
            "max_drawdown": max_drawdown,
            "sharpe_ratio": sharpe_ratio,
            "win_rate": win_rate,
            "trade_count": trade_count,
        }
