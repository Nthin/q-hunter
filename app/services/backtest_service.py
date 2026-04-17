"""回测引擎核心服务。

T8-B 阶段实现：完整的回测闭环执行逻辑。
遵循架构文档 §9.0 和 §9.1 的流程约定。
"""

from __future__ import annotations

import json
import logging
import time
from calendar import monthrange
from datetime import date as date_type
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Callable
from uuid import uuid4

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
from app.domain.trading_constants import (
    _COMMISSION_RATE,
    _LOT_SIZE,
    _MIN_COMMISSION,
    _SLIPPAGE_BPS,
    _STAMP_TAX_RATE,
)
from app.domain.strategies.base import StrategyStatus
from app.domain.strategies.registry import get_registry
from app.domain.strategies.signal_aggregator import ActionVerdict
from app.services.decision_snapshot_helper import trade_datetime_cst
from app.services.data.akshare_provider import AkshareProvider
from app.services.data.provider_base import MarketDataProvider
from app.services.strategy_runtime import (
    MAIN_BOARD_ALLOWLIST,
    build_group_snapshot,
    classify_board,
    compute_sector_stats,
    compute_reserved_cash,
    evaluate_symbol_strategies,
    extract_stock_entries,
    filter_coarse_candidates,
    is_symbol_in_cooldown,
    resolve_symbol_sector_data,
    resolve_selection_filters_with_contracts,
    resolve_strategy_data_requirements,
)

_RISK_FREE_RATE_ANNUAL = 0.03
_CANDIDATE_CHUNK_SIZE = 200
_PROGRESS_MIN_STEP = 2.0
_PROGRESS_MIN_INTERVAL_SECONDS = 1.0
_DEFAULT_COARSE_CANDIDATE_LIMIT = 300

logger = logging.getLogger("backtest.service")
_CST = timezone(timedelta(hours=8))


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _cst_today() -> date_type:
    return datetime.now(_CST).date()


def _three_month_floor(value: date_type) -> date_type:
    month = value.month - 3
    year = value.year
    while month <= 0:
        year -= 1
        month += 12
    day = min(value.day, monthrange(year, month)[1])
    return date_type(year, month, day)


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
        self._db: Session | None = SessionLocal()

    def __enter__(self) -> _RunProgressReporter:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False

    def close(self) -> None:
        if self._db is None:
            return
        self._db.close()
        self._db = None

    def update(self, stage: str, progress_pct: float, *, force: bool = False) -> None:
        clamped_progress = max(0.0, min(100.0, float(progress_pct)))
        now = time.monotonic()
        should_persist = force
        if not should_persist:
            should_persist = self._last_stage != stage
        if not should_persist and self._last_progress is None:
            should_persist = True
        if not should_persist and self._last_progress is not None:
            should_persist = (
                abs(clamped_progress - self._last_progress) >= self.min_step
            )
        if not should_persist:
            should_persist = (
                now - self._last_persisted_at
            ) >= self.min_interval_seconds
        if not should_persist and clamped_progress >= 100.0:
            should_persist = True

        if not should_persist:
            return

        db = self._db
        if db is None:
            return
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


class BacktestEngine:
    """回测引擎核心。

    负责一次完整回测的全生命周期管理：
    粗筛候选池 → 策略评估 → 信号聚合 → 模拟交易 → 汇总指标。
    """

    def __init__(
        self,
        db: Session,
        provider: AkshareProvider | None = None,
    ) -> None:
        self.db = db
        self.provider: AkshareProvider = provider or AkshareProvider()
        self.registry = get_registry()
        self._event_provider = None
        self._baostock_provider = None
        self._xueqiu_provider = None

    def _materialize_frozen_group(
        self,
        group_id: int,
        group_snapshot: dict[str, Any] | None,
        action_policy_snapshot: dict[str, Any] | None,
    ) -> Any:
        snap = group_snapshot or {}
        return SimpleNamespace(
            id=group_id,
            name=snap.get("name", f"group_{group_id}"),
            universe_scope=snap.get("universe_scope", "main_board_a_share"),
            selection_filters=snap.get("selection_filters", {}),
            rebalance_schedule=snap.get("rebalance_schedule", "daily_close"),
            signal_threshold=float(snap.get("signal_threshold", 0.5)),
            weight_mode=snap.get("weight_mode", "triggered_relative"),
            risk_budget=snap.get("risk_budget", {}),
            max_positions=int(snap.get("max_positions", 10)),
            max_position_pct=float(snap.get("max_position_pct", 0.2)),
            cooldown_days=int(snap.get("cooldown_days", 0)),
            avoid_policy=snap.get("avoid_policy", "block_only"),
            execution_constraints=snap.get("execution_constraints", {}),
            action_policy=(action_policy_snapshot or snap.get("action_policy") or {}),
        )

    def _materialize_frozen_members(
        self,
        group_id: int,
        member_snapshots: list[dict[str, Any]] | None,
    ) -> list[Any]:
        result = []
        for idx, member in enumerate(member_snapshots or []):
            result.append(
                SimpleNamespace(
                    id=None,
                    group_id=group_id,
                    strategy_code=member.get("strategy_code", ""),
                    weight=float(member.get("weight", 1.0)),
                    params_override=member.get("params_override") or {},
                    role=member.get("role"),
                    notes=member.get("notes"),
                    display_order=int(member.get("display_order", idx * 10)),
                    enabled=bool(member.get("enabled", True)),
                )
            )
        return result

    def _get_event_provider(self):
        if self._event_provider is None:
            from app.services.data.event_provider import EventDataProvider

            self._event_provider = EventDataProvider()
        return self._event_provider

    def _get_baostock_provider(self):
        if self._baostock_provider is None:
            from app.services.data.baostock_provider import BaostockProvider

            self._baostock_provider = BaostockProvider()
        return self._baostock_provider

    def _get_xueqiu_provider(self):
        if self._xueqiu_provider is None:
            from app.services.data.xueqiu_provider import XueqiuProvider

            self._xueqiu_provider = XueqiuProvider()
        return self._xueqiu_provider

    def _get_xueqiu_candidate_scores(
        self, selection_filters: dict[str, Any] | None = None
    ) -> dict[str, float]:
        filters = dict(selection_filters or {})
        raw_limit = filters.get("candidate_limit", filters.get("limit"))
        try:
            parsed_limit = int(raw_limit) if raw_limit is not None else None
        except (TypeError, ValueError):
            parsed_limit = None
        candidate_limit = (
            parsed_limit
            if parsed_limit is not None and parsed_limit > 0
            else _DEFAULT_COARSE_CANDIDATE_LIMIT
        )
        fetch_size = min(500, max(200, candidate_limit * 2))
        try:
            result = self._get_xueqiu_provider().get_screener_rank_map(size=fetch_size)
        except Exception:
            logger.debug("回测雪球 screener 排序加载失败", exc_info=True)
            return {}
        if not result.available or not isinstance(result.data, dict):
            return {}
        score_by_symbol = result.data.get("score_by_symbol")
        return score_by_symbol if isinstance(score_by_symbol, dict) else {}

    def _needs_minute_bars(self, strategies: dict[str, Any]) -> bool:
        """检查当前策略组是否包含需要分钟线的策略。"""
        return resolve_strategy_data_requirements(
            self.registry, strategies.keys()
        ).need_minute_bars

    def _needs_sector_data(self, strategies: dict[str, Any]) -> bool:
        """检查当前策略组是否包含需要板块成分数据的策略。"""
        return resolve_strategy_data_requirements(
            self.registry, strategies.keys()
        ).need_sector_data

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
        detail = getattr(result, "error_message", None) or getattr(
            result, "degrade_reason", None
        )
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

        stock_list_result = self.provider.get_stock_list()
        if not stock_list_result.available or stock_list_result.data is None:
            raise ValueError("股票目录加载失败，无法校验回测标的范围")
        self._validate_backtest_request_constraints(
            start_date=start_date,
            end_date=end_date,
            universe=universe,
            stock_df=stock_list_result.data,
        )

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
        # 1. 获取或创建 BacktestRun，并更新为 running
        if run_id is not None:
            run = self.db.get(BacktestRun, run_id)
            if run is None:
                raise ValueError(f"回测记录 {run_id} 不存在")
            group_id = run.group_id
            frozen_inputs = dict(run.input_manifest or {})
            start_date = str(
                run.start_date or frozen_inputs.get("start_date") or start_date
            )
            end_date = str(run.end_date or frozen_inputs.get("end_date") or end_date)
            initial_cash = float(frozen_inputs.get("initial_cash", initial_cash))
            universe = frozen_inputs.get("universe", universe)
            run.status = "running"
            run.stage = "initializing"
            run.progress_pct = 0.0
            run.error_message = None
            run.started_at = _utc_now()
            run.finished_at = None
            self.db.commit()
            self.db.refresh(run)

            group = self._materialize_frozen_group(
                group_id,
                run.group_snapshot,
                run.action_policy_snapshot,
            )
            members = self._materialize_frozen_members(
                group_id,
                (run.group_snapshot or {}).get("members", []),
            )
        else:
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

            # 断点恢复：检查已有 daily snapshots，从最后一个快照恢复状态
            _checkpoint_snapshot = (
                self.db.query(BacktestDailySnapshot)
                .filter(BacktestDailySnapshot.run_id == run.id)
                .order_by(BacktestDailySnapshot.trade_date.desc())
                .first()
            )
            _resume_from_date: str | None = None
            if _checkpoint_snapshot is not None:
                cash = _checkpoint_snapshot.cash
                positions = {
                    sym: {
                        "qty": int(pos_data.get("qty", 0)),
                        "avg_cost": float(pos_data.get("avg_cost", 0.0)),
                        "buy_date": str(pos_data.get("buy_date", "")),
                    }
                    for sym, pos_data in (
                        _checkpoint_snapshot.position_snapshot or {}
                    ).items()
                    if int(pos_data.get("qty", 0)) > 0
                }
                _resume_from_date = _checkpoint_snapshot.trade_date
                prev_portfolio_value = _checkpoint_snapshot.portfolio_value
                logger.info(
                    "回测断点恢复 | run_id=%s | resume_from=%s | cash=%.2f | positions=%d",
                    run.id,
                    _resume_from_date,
                    cash,
                    len(positions),
                )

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
                raise RuntimeError(f"策略组 {group_id} 当前没有可执行的正式回测策略")

            # 预加载行业板块映射（板块龙头扩散策略需要）
            industry_map: dict[str, Any] | None = None
            ths_sector_map: dict[str, Any] | None = None
            if self._needs_sector_data(strategies):
                try:
                    board_result = self.provider.get_industry_board_map()
                    if board_result.available and board_result.data:
                        industry_map = board_result.data
                        logger.info(
                            "行业板块映射加载完成 | boards=%d symbols=%d",
                            len(industry_map.get("industry_to_symbols", {})),
                            len(industry_map.get("symbol_to_industry", {})),
                        )
                except Exception:
                    logger.debug("行业板块映射加载失败，板块策略将降级", exc_info=True)
                try:
                    ths_result = self.provider.get_ths_sector_map()
                    if ths_result.available and ths_result.data:
                        ths_sector_map = ths_result.data
                except Exception:
                    logger.debug(
                        "THS 板块映射加载失败，自动回退 BaoStock 行业", exc_info=True
                    )

            # 5. 遍历每个交易日
            if _resume_from_date is None:
                prev_portfolio_value = initial_cash
            last_processed_date = _resume_from_date
            # 粗筛候选池仅在本次回测开始时获取一次，避免逐日重复拉取全量股票列表
            try:
                coarse_candidates = self._get_coarse_candidates(
                    group, universe=universe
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
                    run_id=run.id,
                    group_id=group_id,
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

            # 预构建日期索引，加速逐日切片和收盘价查询
            date_index = self._build_date_index(preloaded_daily_bars)

            total_days = max(len(trade_dates), 1)
            total_chunks = max(
                1,
                (len(coarse_candidates) + _CANDIDATE_CHUNK_SIZE - 1)
                // _CANDIDATE_CHUNK_SIZE,
            )
            _DB_FLUSH_INTERVAL = 10  # 每 N 个交易日批量提交一次
            recent_buy_dates = self._load_recent_buy_dates(run.id)

            # 断点恢复：跳过已完成的交易日
            if _resume_from_date is not None:
                trade_dates = [d for d in trade_dates if d > _resume_from_date]
                if not trade_dates:
                    logger.info(
                        "回测断点恢复：所有交易日已完成，直接进入汇总 | run_id=%s",
                        run.id,
                    )
                total_days = max(len(trade_dates), 1)
                total_chunks = max(
                    1,
                    (len(coarse_candidates) + _CANDIDATE_CHUNK_SIZE - 1)
                    // _CANDIDATE_CHUNK_SIZE,
                )

            for idx, trade_date in enumerate(trade_dates, start=1):
                try:
                    cash, positions, _day_trades, close_price_map = (
                        self._process_trading_day(
                            trade_date=trade_date,
                            run=run,
                            group=group,
                            members=members,
                            coarse_candidates=coarse_candidates,
                            preloaded_daily_bars=preloaded_daily_bars,
                            date_index=date_index,
                            cash=cash,
                            positions=positions,
                            strategies=strategies,
                            recent_buy_dates=recent_buy_dates,
                            industry_map=industry_map,
                            ths_sector_map=ths_sector_map,
                            progress_callback=lambda chunk_done, _chunk_total, day_index=idx: (
                                self._update_progress(
                                    run,
                                    stage="evaluating",
                                    progress_pct=25.0
                                    + (
                                        70.0
                                        * (
                                            (
                                                ((day_index - 1) * total_chunks)
                                                + chunk_done
                                            )
                                            / max(total_days * total_chunks, 1)
                                        )
                                    ),
                                    reporter=progress_reporter,
                                )
                            ),
                        )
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

                # 保存日快照（延迟批量提交）
                snap = BacktestDailySnapshot(
                    run_id=run.id,
                    time=trade_datetime_cst(trade_date, 0, 0, 0),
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
                if idx % _DB_FLUSH_INTERVAL == 0 or idx == len(trade_dates):
                    self.db.commit()

                prev_portfolio_value = portfolio_value
                last_processed_date = trade_date

            # 6. 计算汇总指标
            self._update_progress(
                run,
                stage="summarizing",
                progress_pct=98.0,
                reporter=progress_reporter,
                force=True,
            )
            valuation_date = last_processed_date or end_date
            valuation_close_price_map = self._build_daily_close_map(
                date_index, valuation_date
            )
            unrealized_pnl = self._calc_unrealized_pnl(
                trade_date=valuation_date,
                positions=positions,
                close_price_map=valuation_close_price_map,
                preloaded_daily_bars=preloaded_daily_bars,
            )
            summary = self._calculate_summary(
                run.id,
                initial_cash,
                unrealized_pnl=unrealized_pnl,
            )
            strategy_returns = self._load_run_daily_returns(run.id)
            benchmark_code = (run.benchmark_code or "000300").strip() or "000300"
            benchmark_metrics = self._calculate_benchmark_metrics(
                benchmark_code=benchmark_code,
                start_date=start_date,
                end_date=end_date,
                strategy_returns=strategy_returns,
            )

            # 7. 更新 BacktestRun
            run.status = "completed"
            run.stage = "completed"
            run.progress_pct = 100.0
            run.finished_at = _utc_now()
            run.total_return = summary.get("total_return")
            run.unrealized_pnl = unrealized_pnl
            run.annualized_return = summary.get("annualized_return")
            run.max_drawdown = summary.get("max_drawdown")
            run.sharpe_ratio = summary.get("sharpe_ratio")
            run.win_rate = summary.get("win_rate")
            run.trade_count = summary.get("trade_count")
            run.benchmark_code = benchmark_code
            run.benchmark_metrics = benchmark_metrics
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
        finally:
            progress_reporter.close()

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
        run_id: int | None = None,
        group_id: int | None = None,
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
                normalized["__bt_date_key"] = (
                    normalized["date"].astype(str).str.slice(0, 10)
                )
                daily_bars = normalized.sort_values("__bt_date_key").reset_index(
                    drop=True
                )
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
                except Exception as exc:
                    failed_symbol = futures[future]
                    logger.error(
                        "并发预拉取日线失败，终止当前回测 | run_id=%s group_id=%s symbol=%s start_date=%s end_date=%s",
                        run_id,
                        group_id,
                        failed_symbol,
                        preload_start,
                        end_date,
                        exc_info=True,
                    )
                    raise RuntimeError(
                        "并发预拉取日线失败 | "
                        f"run_id={run_id} | group_id={group_id} | symbol={failed_symbol} | "
                        f"start_date={preload_start} | end_date={end_date} | "
                        f"error={type(exc).__name__}: {exc}"
                    ) from exc
                with lock:
                    completed_count += 1
                    if progress_callback is not None:
                        progress_callback(completed_count, total)
        return bars_cache

    @staticmethod
    def _build_date_index(preloaded_daily_bars: dict[str, Any]) -> dict[str, Any]:
        """为每只股票预构建日期→行索引映射，避免逐日 searchsorted。

        返回 {symbol: {"date_keys": np.ndarray, "close": np.ndarray, "df": DataFrame}}
        """
        import numpy as np

        index: dict[str, Any] = {}
        for symbol, df in preloaded_daily_bars.items():
            if df is None or df.empty:
                continue
            if "__bt_date_key" in df.columns:
                date_keys = df["__bt_date_key"].to_numpy()
            elif "date" in df.columns:
                date_keys = df["date"].astype(str).str.slice(0, 10).to_numpy()
            else:
                continue
            close_arr = (
                df["close"].to_numpy() if "close" in df.columns else np.array([])
            )
            index[symbol] = {
                "date_keys": date_keys,
                "close": close_arr,
                "df": df,
            }
        return index

    @staticmethod
    def _build_daily_close_map(
        date_index: dict[str, Any],
        trade_date: str,
    ) -> dict[str, float]:
        """利用预构建索引快速提取当日收盘价映射。"""
        close_map: dict[str, float] = {}
        for symbol, info in date_index.items():
            date_keys = info["date_keys"]
            close_arr = info["close"]
            if len(close_arr) == 0:
                continue
            end_idx = int(date_keys.searchsorted(trade_date, side="right"))
            if end_idx > 0:
                try:
                    price = float(close_arr[end_idx - 1])
                    if price > 0:
                        close_map[symbol] = price
                except (IndexError, ValueError, TypeError):
                    pass
        return close_map

    @staticmethod
    def _fast_slice_daily_bars(
        date_index: dict[str, Any],
        symbol: str,
        trade_date: str,
    ) -> Any:
        """利用预构建索引快速切片，避免重复 searchsorted。"""
        import pandas as pd

        info = date_index.get(symbol)
        if info is None:
            return pd.DataFrame()
        date_keys = info["date_keys"]
        end_idx = int(date_keys.searchsorted(trade_date, side="right"))
        if end_idx == 0:
            return pd.DataFrame()
        return info["df"].iloc[:end_idx]

    @staticmethod
    def _iter_symbol_chunks(
        symbols: list[str], chunk_size: int = _CANDIDATE_CHUNK_SIZE
    ):
        for idx in range(0, len(symbols), chunk_size):
            yield symbols[idx : idx + chunk_size]

    @staticmethod
    def _compute_sector_stats(
        trade_date: str,
        date_index: dict[str, Any],
        industry_map: dict[str, Any],
        day_northbound: dict[str, float],
        day_dragon_tiger: list[dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        return compute_sector_stats(
            trade_date=trade_date,
            date_index=date_index,
            industry_map=industry_map,
            northbound=day_northbound,
            dragon_tiger=day_dragon_tiger,
        )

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
        group_snapshot, strategy_fingerprints = build_group_snapshot(
            group=group,
            members=members,
            registry=self.registry,
        )

        # provider 状态清单
        provider_manifest = {
            "akshare": "active",
            "baostock": "active",
            "cninfo": "active",
            "event_provider": "active",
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

        if universe is not None:
            return self._resolve_universe_symbols(universe, df)

        selection_resolution = resolve_selection_filters_with_contracts(
            df,
            group.selection_filters,
            db=self.db,
        )

        return filter_coarse_candidates(
            df,
            selection_filters=selection_resolution.effective_filters,
            default_limit=_DEFAULT_COARSE_CANDIDATE_LIMIT,
            candidate_scores=self._get_xueqiu_candidate_scores(group.selection_filters),
        )

    def get_universe_catalog(self) -> list[dict[str, str]]:
        """返回稳定版标的范围目录：code/name/board。"""
        result = self.provider.get_stock_list()
        if not result.available or result.data is None:
            return []

        catalog: list[dict[str, str]] = []
        for code, name in extract_stock_entries(result.data):
            board = classify_board(code)
            if board is None or board not in MAIN_BOARD_ALLOWLIST:
                continue
            catalog.append({"code": code, "name": name, "board": board})

        catalog.sort(key=lambda item: item["code"])
        return catalog

    def _validate_backtest_request_constraints(
        self,
        *,
        start_date: str,
        end_date: str,
        universe: dict[str, Any] | None,
        stock_df: Any,
    ) -> None:
        if not universe:
            raise ValueError("回测仅支持自选股票列表")

        scope = str(universe.get("scope") or "").strip().lower()
        if scope != "custom":
            raise ValueError("回测仅支持自选股票列表")
        if universe.get("boards"):
            raise ValueError("回测不支持按板块选择标的")

        stocks: list[str] = []
        seen: set[str] = set()
        for raw in universe.get("stocks") or []:
            code = str(raw or "").strip()
            if not code:
                continue
            if len(code) != 6 or not code.isdigit():
                raise ValueError("回测股票代码必须是 6 位数字")
            if code not in seen:
                seen.add(code)
                stocks.append(code)

        if not stocks:
            raise ValueError("回测至少选择 1 只股票")
        if len(stocks) > 5:
            raise ValueError("回测最多只能选择 5 只股票")

        catalog = {
            code
            for code, _ in extract_stock_entries(stock_df)
            if classify_board(code) in MAIN_BOARD_ALLOWLIST
        }
        invalid = [code for code in stocks if code not in catalog]
        if invalid:
            raise ValueError(f"回测仅支持沪深主板股票，非法代码: {', '.join(invalid)}")

        start = date_type.fromisoformat(start_date)
        end = date_type.fromisoformat(end_date)
        floor = _three_month_floor(_cst_today())
        if start < floor or end < floor:
            raise ValueError("回测时间必须限制在最近 3 个月内")

        cal_result = self.provider.get_trade_calendar(start_date, end_date)
        if not cal_result.available:
            raise ValueError("交易日历加载失败，无法校验回测区间")

        trade_days = list(cal_result.data or [])
        if len(trade_days) > 15:
            raise ValueError("回测区间最多允许 15 个交易日")

    def _resolve_universe_symbols(
        self, universe: dict[str, Any], stock_df: Any
    ) -> list[str]:
        """将 universe 选择解析为最终 symbol 列表。"""
        entries = extract_stock_entries(stock_df)
        code_to_board: dict[str, str] = {}
        for code, _ in entries:
            board = classify_board(code)
            if board is not None:
                code_to_board[code] = board

        scope = str(universe.get("scope") or "all").lower()
        selected_boards = {
            str(board).strip().lower()
            for board in (universe.get("boards") or [])
            if str(board).strip().lower() in MAIN_BOARD_ALLOWLIST
        }
        selected_stocks: set[str] = set()
        for stock in universe.get("stocks") or []:
            raw = str(stock).strip()
            if not raw:
                continue
            normalized = raw.zfill(6)
            if len(normalized) == 6 and normalized.isdigit():
                board = code_to_board.get(normalized)
                if board in MAIN_BOARD_ALLOWLIST:
                    selected_stocks.add(normalized)

        if scope == "all":
            return sorted(
                code
                for code, board in code_to_board.items()
                if board in MAIN_BOARD_ALLOWLIST
            )

        symbols: set[str] = set()
        if selected_boards:
            symbols.update(
                code
                for code, board in code_to_board.items()
                if board in selected_boards
            )
        symbols.update(selected_stocks)
        return sorted(symbols)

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
        positions: dict[str, Any],
        strategies: dict[str, Any],
        recent_buy_dates: dict[str, str],
        progress_callback: Callable[[int, int], None] | None = None,
        date_index: dict[str, Any] | None = None,
        industry_map: dict[str, Any] | None = None,
        ths_sector_map: dict[str, Any] | None = None,
    ) -> tuple[float, dict[str, Any], list[BacktestTrade], dict[str, float]]:
        """处理单个交易日。返回 (new_cash, new_positions, trades, close_price_map)。"""
        all_trades: list[BacktestTrade] = []
        # 当日价格缓存：利用预构建索引批量提取，避免逐股票 searchsorted
        if date_index is not None:
            close_price_map = self._build_daily_close_map(date_index, trade_date)
        else:
            close_price_map = {}

        # 构建成员配置字典
        weights = {m.strategy_code: m.weight for m in members}
        params_overrides = {m.strategy_code: (m.params_override or {}) for m in members}

        # ------------------------------------------------------------------
        # 预加载当日市场级数据（所有候选股共享）
        # ------------------------------------------------------------------
        day_events: list[Any] = []
        day_event_scores: dict[str, Any] = {}
        day_northbound: dict[str, float] = {}
        day_dragon_tiger: list[dict[str, Any]] = []

        # 事件数据
        ep = self._get_event_provider()
        try:
            market_events_result = ep.fetch_market_events(trade_date, page_size=50)
            if market_events_result.available and market_events_result.data:
                day_events = market_events_result.data
                day_event_scores = ep.score_events(
                    day_events,
                    context_type="backtest",
                    context_id=run.id,
                    use_business_context=False,
                )
        except Exception:
            logger.debug("事件数据加载失败 | trade_date=%s", trade_date, exc_info=True)

        # 预构建 symbol → events / event_scores 索引（避免逐股票遍历全量列表）
        events_by_symbol: dict[str, list[Any]] = {}
        for e in day_events:
            sym = getattr(e, "symbol", "")
            events_by_symbol.setdefault(sym, []).append(e)
        scores_by_symbol: dict[str, dict[str, Any]] = {}
        for fp, score in day_event_scores.items():
            sym = getattr(score, "symbol", "")
            scores_by_symbol.setdefault(sym, {})[fp] = score

        # 北向资金标的级
        try:
            nb_result = self.provider.get_northbound_stock_statistics(trade_date)
            if nb_result.available and nb_result.data:
                day_northbound = nb_result.data
        except Exception:
            logger.debug(
                "北向资金数据加载失败 | trade_date=%s", trade_date, exc_info=True
            )

        # 龙虎榜（市场事件聚合）
        try:
            dt_result = self.provider.get_dragon_tiger_standardized(trade_date)
            if dt_result.available and dt_result.data:
                day_dragon_tiger = dt_result.data
        except Exception:
            logger.debug(
                "龙虎榜数据加载失败 | trade_date=%s", trade_date, exc_info=True
            )

        # ------------------------------------------------------------------
        # 板块级统计预计算（板块龙头扩散策略需要）
        # ------------------------------------------------------------------
        day_sector_stats: dict[str, dict[str, Any]] | None = None
        day_ths_sector_stats: dict[str, dict[str, Any]] | None = None
        if industry_map is not None and date_index is not None:
            day_sector_stats = self._compute_sector_stats(
                trade_date=trade_date,
                date_index=date_index,
                industry_map=industry_map,
                day_northbound=day_northbound,
                day_dragon_tiger=day_dragon_tiger,
            )
        if ths_sector_map is not None and date_index is not None:
            day_ths_sector_stats = self._compute_sector_stats(
                trade_date=trade_date,
                date_index=date_index,
                industry_map={
                    "industry_to_symbols": ths_sector_map.get("sector_to_symbols", {}),
                },
                day_northbound=day_northbound,
                day_dragon_tiger=day_dragon_tiger,
            )

        # 是否需要分钟线
        need_minute = self._needs_minute_bars(strategies)
        minute_cache: dict[str, Any] = {}
        if need_minute and coarse_candidates:
            bp = self._get_baostock_provider()
            for symbol in coarse_candidates:
                try:
                    mb_result = bp.get_minute_bars(symbol, trade_date, freq="5")
                    if mb_result.available and mb_result.data is not None:
                        minute_cache[symbol] = mb_result.data
                except Exception:
                    continue

        # 1. 使用预先获取的粗筛候选池
        candidate_chunks = list(self._iter_symbol_chunks(coarse_candidates)) or [[]]

        # 2. 对每只候选股票评估
        open_signals: list[tuple[str, float, str]] = []
        add_signals: list[tuple[str, float, str]] = []
        reduce_signals: set[str] = set()
        exit_signals: set[str] = set()  # 需要卖出的持仓 symbol
        day_decision_snaps: list[DecisionSnapshot] = []
        total_chunks = len(candidate_chunks)
        for chunk_idx, candidate_chunk in enumerate(candidate_chunks, start=1):
            (
                batch_open_signals,
                batch_add_signals,
                batch_reduce_signals,
                batch_exit_signals,
                batch_close_price_map,
                batch_decision_snaps,
            ) = self._evaluate_candidate_batch(
                trade_date=trade_date,
                run=run,
                group=group,
                positions=positions,
                weights=weights,
                params_overrides=params_overrides,
                strategies=strategies,
                candidates=candidate_chunk,
                preloaded_daily_bars=preloaded_daily_bars,
                date_index=date_index,
                day_events=day_events,
                day_event_scores=day_event_scores,
                events_by_symbol=events_by_symbol,
                scores_by_symbol=scores_by_symbol,
                event_provider=ep,
                day_northbound=day_northbound,
                day_dragon_tiger=day_dragon_tiger,
                need_minute_bars=need_minute,
                minute_cache=minute_cache,
                day_sector_stats=day_sector_stats,
                industry_map=industry_map,
                day_ths_sector_stats=day_ths_sector_stats,
                ths_sector_map=ths_sector_map,
            )
            open_signals.extend(batch_open_signals)
            add_signals.extend(batch_add_signals)
            reduce_signals.update(batch_reduce_signals)
            exit_signals.update(batch_exit_signals)
            close_price_map.update(batch_close_price_map)
            if batch_decision_snaps:
                day_decision_snaps.extend(batch_decision_snaps)
            if progress_callback is not None:
                progress_callback(chunk_idx, total_chunks)

        # 按交易日批量写入 DecisionSnapshot，减少 session 脏对象数量
        if day_decision_snaps:
            self.db.add_all(day_decision_snaps)

        decision_snap_map = {snap.symbol: snap for snap in day_decision_snaps}
        pending_snapshot_trade_links: list[tuple[DecisionSnapshot, BacktestTrade]] = []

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
                matched_snapshot = decision_snap_map.get(symbol)
                if matched_snapshot is not None:
                    pending_snapshot_trade_links.append((matched_snapshot, trade))

        reduce_fraction = float((group.action_policy or {}).get("reduce_fraction", 0.5))
        for symbol in list(reduce_signals):
            if symbol not in positions:
                continue
            pos = positions[symbol]
            if pos.get("buy_date") == trade_date:
                continue

            price = self._get_close_price(
                symbol,
                trade_date,
                close_price_map,
                preloaded_daily_bars=preloaded_daily_bars,
            )
            if price is None:
                continue

            reduce_qty = int(pos["qty"] * reduce_fraction / _LOT_SIZE) * _LOT_SIZE
            if reduce_qty <= 0:
                continue

            cash, positions, trade = self._execute_sell(
                symbol=symbol,
                price=price,
                cash=cash,
                positions=positions,
                run_id=run.id,
                trade_date=trade_date,
                trigger_code="reduce_signal",
                quantity=reduce_qty,
            )
            if trade is not None:
                all_trades.append(trade)
                matched_snapshot = decision_snap_map.get(symbol)
                if matched_snapshot is not None:
                    pending_snapshot_trade_links.append((matched_snapshot, trade))

        # 4. 执行买入/加仓（按 hunt_score 排序，资金和持仓数量限制）
        add_signals.sort(key=lambda x: x[1], reverse=True)
        open_signals.sort(key=lambda x: x[1], reverse=True)

        current_positions_value = self._calc_positions_value(
            trade_date,
            positions,
            close_price_map,
            preloaded_daily_bars=preloaded_daily_bars,
        )
        portfolio_value = cash + current_positions_value

        for symbol, _hunt_score, trigger_code in add_signals:
            if symbol not in positions:
                continue
            if self._is_symbol_in_entry_cooldown(
                recent_buy_dates, symbol, trade_date, group
            ):
                continue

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
                recent_buy_dates[symbol] = trade_date
                matched_snapshot = decision_snap_map.get(symbol)
                if matched_snapshot is not None:
                    pending_snapshot_trade_links.append((matched_snapshot, trade))

        for symbol, _hunt_score, trigger_code in open_signals:
            # 已有持仓则跳过（避免重复买入）
            if symbol in positions:
                continue

            if self._is_symbol_in_entry_cooldown(
                recent_buy_dates, symbol, trade_date, group
            ):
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
                recent_buy_dates[symbol] = trade_date
                matched_snapshot = decision_snap_map.get(symbol)
                if matched_snapshot is not None:
                    pending_snapshot_trade_links.append((matched_snapshot, trade))

        if all_trades:
            self.db.add_all(all_trades)
            self.db.flush()
            for snapshot, trade in pending_snapshot_trade_links:
                if snapshot.linked_trade_id is None:
                    snapshot.linked_trade_id = trade.id

        return cash, positions, all_trades, close_price_map

    def _evaluate_candidate_batch(
        self,
        trade_date: str,
        run: BacktestRun,
        group: StrategyGroup,
        positions: dict[str, dict[str, Any]],
        weights: dict[str, float],
        params_overrides: dict[str, dict[str, Any]],
        strategies: dict[str, Any],
        candidates: list[str],
        preloaded_daily_bars: dict[str, Any],
        date_index: dict[str, Any] | None = None,
        day_events: list[Any] | None = None,
        day_event_scores: dict[str, Any] | None = None,
        events_by_symbol: dict[str, list[Any]] | None = None,
        scores_by_symbol: dict[str, dict[str, Any]] | None = None,
        event_provider: Any | None = None,
        day_northbound: dict[str, float] | None = None,
        day_dragon_tiger: list[dict[str, Any]] | None = None,
        need_minute_bars: bool = False,
        minute_cache: dict[str, Any] | None = None,
        day_sector_stats: dict[str, dict[str, Any]] | None = None,
        industry_map: dict[str, Any] | None = None,
        day_ths_sector_stats: dict[str, dict[str, Any]] | None = None,
        ths_sector_map: dict[str, Any] | None = None,
    ) -> tuple[
        list[tuple[str, float, str]],
        list[tuple[str, float, str]],
        set[str],
        set[str],
        dict[str, float],
        list[DecisionSnapshot],
    ]:
        open_signals: list[tuple[str, float, str]] = []
        add_signals: list[tuple[str, float, str]] = []
        reduce_signals: set[str] = set()
        exit_signals: set[str] = set()
        close_price_map: dict[str, float] = {}
        decision_snaps: list[DecisionSnapshot] = []

        _day_events = day_events or []
        _day_event_scores = day_event_scores or {}
        _events_by_symbol = events_by_symbol or {}
        _scores_by_symbol = scores_by_symbol or {}
        _day_northbound = day_northbound or {}
        _day_dragon_tiger = day_dragon_tiger or []
        _minute_cache = minute_cache or {}

        for symbol in candidates:
            if date_index is not None:
                daily_bars = self._fast_slice_daily_bars(date_index, symbol, trade_date)
            else:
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

            # 过滤该标的相关事件（使用预构建索引，O(1) 查找）
            symbol_events = _events_by_symbol.get(symbol, [])
            symbol_event_scores = _scores_by_symbol.get(symbol, {})
            if event_provider is not None:
                symbol_events, symbol_event_scores = (
                    event_provider.build_symbol_event_view(
                        symbol=symbol,
                        trade_date=trade_date,
                        base_events=symbol_events,
                        base_scores=symbol_event_scores,
                        context_type="backtest",
                        context_id=run.id,
                    )
                )

            # 北向资金：标的级 dict 直接传给因子
            northbound_data = _day_northbound.get(symbol)

            # 分钟线：按需加载
            minute_bars = None
            if need_minute_bars:
                minute_bars = _minute_cache.get(symbol)

            # 板块数据：从预计算的 day_sector_stats 中提取该标的的板块信息
            sector_data = resolve_symbol_sector_data(
                symbol=symbol,
                baostock_map=industry_map,
                baostock_stats=day_sector_stats,
                ths_sector_map=ths_sector_map,
                ths_sector_stats=day_ths_sector_stats,
            )

            try:
                evaluation = evaluate_symbol_strategies(
                    symbol=symbol,
                    trade_date=trade_date,
                    daily_bars=daily_bars,
                    minute_bars=minute_bars,
                    northbound=northbound_data,
                    dragon_tiger=_day_dragon_tiger,
                    events=symbol_events,
                    event_scores=symbol_event_scores,
                    sector_data=sector_data,
                    extra_context={},
                    strategies=strategies,
                    registry=self.registry,
                    params_overrides=params_overrides,
                    weights=weights,
                    signal_threshold=group.signal_threshold,
                    avoid_policy=group.avoid_policy,
                    weight_mode=group.weight_mode,
                    action_policy=group.action_policy or {},
                    has_position=symbol in positions,
                    logger=logger,
                )
            except Exception:
                logger.error(
                    "evaluate_symbol_strategies failed: symbol=%s trade_date=%s",
                    symbol,
                    trade_date,
                    exc_info=True,
                )
                continue
            factor_cache = evaluation.factor_cache
            hunt_results = evaluation.hunt_results
            avoid_results = evaluation.avoid_results
            aggregated = evaluation.aggregated

            # 仅保存有实际信号的决策快照（OPEN/EXIT/REDUCE/BLOCK），
            # 跳过无信号的 HOLD 以大幅减少 DB 写入量
            if aggregated.verdict != ActionVerdict.HOLD:
                decision_snaps.append(
                    DecisionSnapshot(
                        context_type="backtest",
                        context_id=run.id,
                        symbol=symbol,
                        decision_time=trade_datetime_cst(trade_date, 15, 0, 0),
                        hunt_signals=[
                            {
                                "strategy_code": r.strategy_code,
                                "status": r.status.value,
                                "score": r.score,
                                "reason": r.reason,
                                "detail": r.detail or {},
                            }
                            for r in hunt_results
                        ],
                        avoid_hits=[
                            {
                                "strategy_code": r.strategy_code,
                                "status": r.status.value,
                                "score": r.score,
                                "reason": r.reason,
                                "detail": r.detail or {},
                            }
                            for r in aggregated.avoid_hits
                        ],
                        final_action=aggregated.verdict.value,
                        final_score=aggregated.hunt_score,
                        reason_summary=aggregated.reason_summary,
                        extra=aggregated.detail,
                    )
                )

            trigger_code = str(aggregated.detail.get("top_hunt_code", ""))

            if aggregated.verdict == ActionVerdict.OPEN:
                open_signals.append(
                    (symbol, aggregated.hunt_score or 0.0, trigger_code)
                )

            if aggregated.verdict == ActionVerdict.ADD:
                add_signals.append((symbol, aggregated.hunt_score or 0.0, trigger_code))

            if symbol in positions and aggregated.verdict == ActionVerdict.EXIT:
                exit_signals.add(symbol)

            if symbol in positions and aggregated.verdict == ActionVerdict.REDUCE:
                reduce_signals.add(symbol)

        return (
            open_signals,
            add_signals,
            reduce_signals,
            exit_signals,
            close_price_map,
            decision_snaps,
        )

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

        # 单票最大可投金额 = max_position_pct * portfolio_value；若已有持仓，仅允许补足到上限
        max_invest = group.max_position_pct * portfolio_value
        reserved_cash = compute_reserved_cash(group.risk_budget, portfolio_value)
        current_position_value = 0.0
        if symbol in positions:
            current_position_value = positions[symbol].get("qty", 0) * exec_price
        remaining_invest = max(0.0, max_invest - current_position_value)

        # 可买股数（不超过 max_invest 且不超过可用现金）
        max_by_pct = int(remaining_invest / exec_price / _LOT_SIZE) * _LOT_SIZE
        spendable_cash = max(0.0, cash - reserved_cash)
        max_by_cash = int(spendable_cash / exec_price / _LOT_SIZE) * _LOT_SIZE
        qty = min(max_by_pct, max_by_cash)

        if qty <= 0:
            return cash, positions, None

        gross_amount = qty * exec_price
        commission = max(gross_amount * _COMMISSION_RATE, _MIN_COMMISSION)
        total_cost = gross_amount + commission

        if total_cost > cash:
            # 资金不足，尝试减少至可负担的最大数量
            qty = (
                int((spendable_cash - _MIN_COMMISSION) / exec_price / _LOT_SIZE)
                * _LOT_SIZE
            )
            if qty <= 0:
                return cash, positions, None
            gross_amount = qty * exec_price
            commission = max(gross_amount * _COMMISSION_RATE, _MIN_COMMISSION)
            total_cost = gross_amount + commission

        cash -= total_cost

        # 更新持仓（支持加仓）
        prev_qty = positions.get(symbol, {}).get("qty", 0)
        prev_avg_cost = positions.get(symbol, {}).get("avg_cost", exec_price)
        new_qty = prev_qty + qty
        new_avg_cost = (
            (prev_qty * prev_avg_cost + qty * exec_price) / new_qty
            if new_qty > 0
            else exec_price
        )
        positions[symbol] = {
            "qty": new_qty,
            "avg_cost": new_avg_cost,
            "buy_date": positions.get(symbol, {}).get("buy_date", trade_date),
        }
        trade = BacktestTrade(
            run_id=run_id,
            symbol=symbol,
            pair_id="",
            direction="buy",
            entry_time=trade_datetime_cst(trade_date, 15, 0, 0),
            entry_price=exec_price,
            quantity=qty,
            commission=commission,
            slippage_bps=_SLIPPAGE_BPS * 10000,
            trigger_strategy_code=trigger_code,
            extra={"gross_amount": gross_amount, "post_qty": new_qty},
        )
        pair_suffix = str(trade.id) if trade.id is not None else uuid4().hex[:8]
        trade.pair_id = f"{run_id}_{symbol}_{trade_date}_{pair_suffix}"
        return cash, positions, trade

    def _load_recent_buy_dates(self, run_id: int) -> dict[str, str]:
        rows = (
            self.db.query(BacktestTrade)
            .filter(
                BacktestTrade.run_id == run_id,
                BacktestTrade.direction == "buy",
            )
            .order_by(BacktestTrade.entry_time.asc(), BacktestTrade.id.asc())
            .all()
        )
        recent_buy_dates: dict[str, str] = {}
        for row in rows:
            if row.entry_time is None:
                continue
            recent_buy_dates[row.symbol] = (
                row.entry_time.astimezone(timezone(timedelta(hours=8)))
                .date()
                .isoformat()
            )
        return recent_buy_dates

    def _is_symbol_in_entry_cooldown(
        self,
        recent_buy_dates: dict[str, str],
        symbol: str,
        trade_date: str,
        group: StrategyGroup,
    ) -> bool:
        cooldown_days = int(getattr(group, "cooldown_days", 0) or 0)
        if cooldown_days <= 0:
            return False
        last_trade_date = recent_buy_dates.get(symbol)
        return is_symbol_in_cooldown(trade_date, last_trade_date, cooldown_days)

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
        quantity: int | None = None,
    ) -> tuple[float, dict[str, Any], BacktestTrade | None]:
        """模拟卖出（支持全量/部分卖出，含佣金、印花税、滑点）。"""
        if symbol not in positions or price <= 0:
            return cash, positions, None

        pos = positions[symbol]
        held_qty = pos["qty"]
        qty = held_qty if quantity is None else min(int(quantity), held_qty)
        if qty <= 0:
            return cash, positions, None
        # cost_basis_at_fill 必须使用成交时持仓快照中的 avg_cost，
        # 不能依赖外部传入成本，避免与真实持仓漂移。
        avg_cost = float(pos["avg_cost"])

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

        # 更新持仓
        remain_qty = held_qty - qty
        if remain_qty > 0:
            positions[symbol]["qty"] = remain_qty
        else:
            del positions[symbol]

        pair_id = self._get_latest_buy_pair_id(run_id=run_id, symbol=symbol)

        trade = BacktestTrade(
            run_id=run_id,
            symbol=symbol,
            pair_id=pair_id,
            direction="sell",
            exit_time=trade_datetime_cst(trade_date, 15, 0, 0),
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
                "cost_basis_at_fill": avg_cost,
                "remaining_qty": max(0, remain_qty),
            },
        )
        return cash, positions, trade

    def _get_latest_buy_pair_id(self, run_id: int, symbol: str) -> str | None:
        latest_buy_trade = (
            self.db.query(BacktestTrade)
            .filter(
                BacktestTrade.run_id == run_id,
                BacktestTrade.symbol == symbol,
                BacktestTrade.direction == "buy",
            )
            .order_by(BacktestTrade.entry_time.desc(), BacktestTrade.id.desc())
            .first()
        )
        if latest_buy_trade is None:
            return None
        return latest_buy_trade.pair_id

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

    def _calc_unrealized_pnl(
        self,
        trade_date: str,
        positions: dict[str, dict[str, Any]],
        close_price_map: dict[str, float] | None = None,
        preloaded_daily_bars: dict[str, Any] | None = None,
    ) -> float:
        """按指定交易日收盘价计算未平仓浮动盈亏。"""
        unrealized = 0.0
        for symbol, pos in positions.items():
            price = self._get_close_price(
                symbol,
                trade_date,
                close_price_map,
                preloaded_daily_bars=preloaded_daily_bars,
            )
            if price is None:
                continue
            qty = int(pos.get("qty", 0))
            avg_cost = float(pos.get("avg_cost", 0.0))
            unrealized += (price - avg_cost) * qty
        return unrealized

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

    def _calculate_summary(
        self,
        run_id: int,
        initial_cash: float,
        unrealized_pnl: float = 0.0,
    ) -> dict[str, Any]:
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
            self.db.query(BacktestTrade).filter(BacktestTrade.run_id == run_id).all()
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
        total_return = (
            (final_value - initial_cash) / initial_cash if initial_cash > 0 else 0.0
        )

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
                rf_daily = _RISK_FREE_RATE_ANNUAL / 250
                sharpe_ratio = ((mean_r - rf_daily) / std_r) * (250**0.5)

        # 胜率（已完成卖出交易中盈利的占比）
        sell_trades = [t for t in trades if t.direction == "sell"]
        win_rate = None
        if sell_trades:
            wins = sum(1 for t in sell_trades if (t.net_pnl or 0.0) > 0)
            win_rate = wins / len(sell_trades)

        trade_count = len(trades)

        return {
            "total_return": total_return,
            "unrealized_pnl": unrealized_pnl,
            "annualized_return": annualized_return,
            "max_drawdown": max_drawdown,
            "sharpe_ratio": sharpe_ratio,
            "win_rate": win_rate,
            "trade_count": trade_count,
        }

    def _load_run_daily_returns(self, run_id: int) -> list[float]:
        rows = (
            self.db.query(BacktestDailySnapshot.daily_return)
            .filter(BacktestDailySnapshot.run_id == run_id)
            .order_by(BacktestDailySnapshot.trade_date.asc())
            .all()
        )
        returns: list[float] = []
        for row in rows:
            daily_return = row[0]
            if daily_return is None:
                continue
            returns.append(float(daily_return))
        return returns

    def compute_strategy_attribution(self, run_id: int) -> dict[str, dict[str, Any]]:
        """按 trigger_strategy_code 统计策略级交易归因。"""
        trades = (
            self.db.query(BacktestTrade)
            .filter(BacktestTrade.run_id == run_id)
            .order_by(BacktestTrade.id.asc())
            .all()
        )
        if not trades:
            return {}

        def _strategy_code_of(trade: BacktestTrade) -> str:
            return (trade.trigger_strategy_code or "unknown").strip() or "unknown"

        result: dict[str, dict[str, Any]] = {}
        pair_buy: dict[str, dict[str, Any]] = {}
        pair_sell: dict[str, dict[str, float]] = {}

        for trade in trades:
            strategy_code = _strategy_code_of(trade)
            stats = result.setdefault(
                strategy_code,
                {
                    "trade_count": {"buy": 0, "sell": 0},
                    "realized_pnl": 0.0,
                    "win_rate": None,
                    "avg_return": None,
                },
            )
            if trade.direction == "buy":
                stats["trade_count"]["buy"] += 1
            elif trade.direction == "sell":
                stats["trade_count"]["sell"] += 1

            pair_id = (trade.pair_id or "").strip()
            if not pair_id:
                continue

            if trade.direction == "buy":
                amount = float((trade.entry_price or 0.0) * (trade.quantity or 0))
                buy_commission = float(trade.commission or 0.0)
                pair_meta = pair_buy.setdefault(
                    pair_id,
                    {
                        "strategy_code": strategy_code,
                        "buy_qty": 0,
                        "buy_cost": 0.0,
                    },
                )
                pair_meta["buy_qty"] += int(trade.quantity or 0)
                pair_meta["buy_cost"] += amount + buy_commission

            elif trade.direction == "sell":
                pair_meta = pair_sell.setdefault(
                    pair_id,
                    {
                        "sell_qty": 0,
                        "realized_pnl": 0.0,
                    },
                )
                pair_meta["sell_qty"] += int(trade.quantity or 0)
                pair_meta["realized_pnl"] += float(trade.net_pnl or 0.0)

        closed_totals: dict[str, int] = {}
        closed_wins: dict[str, int] = {}
        closed_returns_sum: dict[str, float] = {}

        for pair_id, buy_meta in pair_buy.items():
            sell_meta = pair_sell.get(pair_id)
            if sell_meta is None:
                continue
            buy_qty = int(buy_meta["buy_qty"] or 0)
            sell_qty = int(sell_meta["sell_qty"] or 0)
            if buy_qty <= 0 or sell_qty < buy_qty:
                continue

            strategy_code = str(buy_meta["strategy_code"])
            pair_pnl = float(sell_meta["realized_pnl"])
            buy_cost = float(buy_meta["buy_cost"])
            pair_return = (pair_pnl / buy_cost) if buy_cost > 0 else 0.0

            result[strategy_code]["realized_pnl"] += pair_pnl
            closed_totals[strategy_code] = closed_totals.get(strategy_code, 0) + 1
            if pair_pnl > 0:
                closed_wins[strategy_code] = closed_wins.get(strategy_code, 0) + 1
            closed_returns_sum[strategy_code] = (
                closed_returns_sum.get(strategy_code, 0.0) + pair_return
            )

        for strategy_code, stats in result.items():
            total_closed = closed_totals.get(strategy_code, 0)
            if total_closed > 0:
                stats["win_rate"] = closed_wins.get(strategy_code, 0) / total_closed
                stats["avg_return"] = (
                    closed_returns_sum.get(strategy_code, 0.0) / total_closed
                )
            stats["realized_pnl"] = float(stats["realized_pnl"])

        return result

    def compute_cost_attribution(self, run_id: int) -> dict[str, Any]:
        """统计交易成本归因（佣金/印花税/滑点）及其占收益比例。"""
        trades = (
            self.db.query(BacktestTrade)
            .filter(BacktestTrade.run_id == run_id)
            .order_by(BacktestTrade.id.asc())
            .all()
        )
        if not trades:
            return {
                "total_commission": 0.0,
                "total_stamp_tax": 0.0,
                "total_slippage_cost": 0.0,
                "total_realized_pnl": 0.0,
                "commission_ratio": None,
                "stamp_tax_ratio": None,
                "slippage_cost_ratio": None,
            }

        total_commission = 0.0
        total_stamp_tax = 0.0
        total_slippage_cost = 0.0
        total_realized_pnl = 0.0

        for trade in trades:
            total_commission += float(trade.commission or 0.0)

            if trade.direction == "sell":
                total_realized_pnl += float(trade.net_pnl or 0.0)
                extra = trade.extra or {}
                total_stamp_tax += float(extra.get("stamp_tax") or 0.0)

            slippage_rate = float(trade.slippage_bps or 0.0) / 10000.0
            if slippage_rate <= 0:
                continue

            extra = trade.extra or {}
            gross_amount = float(extra.get("gross_amount") or 0.0)
            if gross_amount <= 0:
                if trade.direction == "buy":
                    gross_amount = float(
                        (trade.entry_price or 0.0) * (trade.quantity or 0)
                    )
                else:
                    gross_amount = float(
                        (trade.exit_price or 0.0) * (trade.quantity or 0)
                    )

            if gross_amount <= 0:
                continue

            if trade.direction == "buy":
                total_slippage_cost += (
                    gross_amount * slippage_rate / (1.0 + slippage_rate)
                )
            elif trade.direction == "sell" and slippage_rate < 1.0:
                total_slippage_cost += (
                    gross_amount * slippage_rate / (1.0 - slippage_rate)
                )

        ratio_base = total_realized_pnl if total_realized_pnl != 0 else None
        return {
            "total_commission": total_commission,
            "total_stamp_tax": total_stamp_tax,
            "total_slippage_cost": total_slippage_cost,
            "total_realized_pnl": total_realized_pnl,
            "commission_ratio": (
                total_commission / ratio_base if ratio_base is not None else None
            ),
            "stamp_tax_ratio": (
                total_stamp_tax / ratio_base if ratio_base is not None else None
            ),
            "slippage_cost_ratio": (
                total_slippage_cost / ratio_base if ratio_base is not None else None
            ),
        }

    def _calculate_benchmark_metrics(
        self,
        benchmark_code: str,
        start_date: str,
        end_date: str,
        strategy_returns: list[float] | None = None,
    ) -> dict[str, float] | None:
        if not benchmark_code:
            return None

        result = self.provider.get_daily_bars(benchmark_code, start_date, end_date)
        if not result.available or result.data is None:
            return None

        bars = result.data
        if bars.empty or "close" not in bars.columns:
            return None

        if "__bt_date_key" in bars.columns:
            bars = bars[
                (bars["__bt_date_key"] >= start_date)
                & (bars["__bt_date_key"] <= end_date)
            ]
        elif "date" in bars.columns:
            normalized_dates = bars["date"].astype(str).str.slice(0, 10)
            bars = bars[
                (normalized_dates >= start_date) & (normalized_dates <= end_date)
            ]

        if bars.empty:
            return None

        try:
            first_close = float(bars["close"].iloc[0])
            last_close = float(bars["close"].iloc[-1])
        except (IndexError, ValueError, TypeError):
            return None

        if first_close <= 0:
            return None

        total_return = (last_close - first_close) / first_close
        n_days = len(bars)
        annualized_return = (
            (1 + total_return) ** (250 / n_days) - 1
            if n_days > 0 and total_return > -1
            else 0.0
        )

        metrics: dict[str, float] = {
            "total_return": total_return,
            "annualized_return": annualized_return,
        }

        benchmark_returns = [
            float(value)
            for value in bars["close"].pct_change().dropna().tolist()
            if value is not None
        ]

        if strategy_returns and benchmark_returns:
            sample_days = min(len(strategy_returns), len(benchmark_returns))
            if sample_days > 1:
                import statistics

                strategy_sample = strategy_returns[-sample_days:]
                benchmark_sample = benchmark_returns[-sample_days:]

                mean_strategy = statistics.mean(strategy_sample)
                mean_benchmark = statistics.mean(benchmark_sample)
                var_benchmark = statistics.variance(benchmark_sample)

                if var_benchmark > 0:
                    cov = sum(
                        (strategy_sample[i] - mean_strategy)
                        * (benchmark_sample[i] - mean_benchmark)
                        for i in range(sample_days)
                    ) / (sample_days - 1)
                    beta = cov / var_benchmark
                    rf_daily = _RISK_FREE_RATE_ANNUAL / 250
                    alpha_daily = mean_strategy - (
                        rf_daily + beta * (mean_benchmark - rf_daily)
                    )
                    metrics["beta"] = float(beta)
                    metrics["alpha"] = float(alpha_daily * 250)

                active_returns = [
                    strategy_sample[i] - benchmark_sample[i] for i in range(sample_days)
                ]
                tracking_error = statistics.stdev(active_returns)
                if tracking_error > 0:
                    information_ratio = (
                        statistics.mean(active_returns) / tracking_error
                    ) * (250**0.5)
                    metrics["information_ratio"] = float(information_ratio)

        return metrics
