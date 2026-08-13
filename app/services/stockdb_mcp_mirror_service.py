"""StockDB 在线 MCP 盘后镜像批任务（stockdb-mcp-integration-plan-20260730 §4/§5）。

镜像消费模式：本服务是唯一直连 MCP 的生产链路调用方；所有拉取结果落本地镜像表，
消费方只读镜像。宽窗重试（默认 19:30 首跑 → 每 30 分钟 → 次日 08:30 截止）把
MCP 的分钟级~小时级中断转化为"镜像更新延迟"而非链路故障。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from threading import Event, Thread
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.core.config import settings
from app.db.engine import SessionLocal
from app.services.data import stockdb_mcp_mirror_store as store
from app.services.data.provider_base import ProviderResult, ProviderStatus
from app.services.data.stockdb_mcp_provider import (
    StockDBMcpProvider,
    get_stockdb_mcp_provider,
    pacing_extra_seconds,
    set_mirror_session_key,
)

logger = logging.getLogger("data.stockdb_mcp_mirror_service")
_CST = ZoneInfo("Asia/Shanghai")
_POLL_INTERVAL_SECONDS = 60
_VALUATION_CHUNK_SIZE = 50
# 单票 listed_date 兜底每轮上限（全量接口未覆盖的残余空洞）
_LISTED_DATE_FALLBACK_LIMIT = 50
# 空响应异常判定：样本 ≥10 且 MISSING 占比 >20% 视为上游未出数（保留重试）
_MISSING_ANOMALY_MIN_SAMPLE = 10
_MISSING_ANOMALY_RATIO = 0.2
# 盘中禁止手动触发在线调用的时段（CST）
_TRADING_WINDOW_START_MINUTES = 9 * 60 + 15
_TRADING_WINDOW_END_MINUTES = 15 * 60 + 30


_MONEY_FLOW_CKPT_DIMENSION = "money_flow"
# 逐票 checkpoint：业务参数错误等契约错误不可重试（上游参数/代码缺陷）
_CKPT_TERMINAL_ERROR_TYPES = {"contract_error"}


def in_trading_window(now: datetime | None = None) -> bool:
    """是否处于交易时段（plan §4.6：盘中一律不调用 MCP）。"""
    current = now or datetime.now(_CST)
    if current.weekday() >= 5:
        return False
    minutes = current.hour * 60 + current.minute
    return _TRADING_WINDOW_START_MINUTES <= minutes <= _TRADING_WINDOW_END_MINUTES


def mirror_session_key(current: datetime) -> str | None:
    """当前时刻所属的镜像业务夜（YYYY-MM-DD），窗口外返回 None。"""
    start_minutes = (
        settings.stockdb_mcp_mirror_start_hour * 60
        + settings.stockdb_mcp_mirror_start_minute
    )
    deadline_minutes = (
        settings.stockdb_mcp_mirror_deadline_hour * 60
        + settings.stockdb_mcp_mirror_deadline_minute
    )
    minutes = current.hour * 60 + current.minute
    if minutes >= start_minutes:
        return current.date().isoformat()
    if minutes < deadline_minutes:
        return (current.date() - timedelta(days=1)).isoformat()
    return None


def _compact(value: date | str) -> str:
    if isinstance(value, date):
        return value.strftime("%Y%m%d")
    return str(value).replace("-", "")[:8]


def _iso(value: date | str) -> str:
    if isinstance(value, date):
        return value.isoformat()
    raw = str(value).replace("-", "")[:8]
    return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}" if len(raw) == 8 else str(value)


# 硬停止原因：收到后终止当前步骤循环，不再逐 scope 放大（plan §13.3.2）
_HARD_STOP_REASONS = (
    "policy_denied",
    "domain_blocked",
    "rate_limited",
    "circuit_open",
    "budget_exhausted",
    "mirror_session_budget_exhausted",
)
# 全局预算类：允许跳过后续独立在线步骤
_GLOBAL_BUDGET_STOP_REASONS = (
    "budget_exhausted",
    "mirror_session_budget_exhausted",
)


def _classify_hard_stop(query_info: dict[str, Any] | None) -> str | None:
    """从 provider query_info 识别是否应终止当前步骤；返回 stop_reason 或 None。"""
    info = query_info or {}
    if info.get("policy_denied"):
        return "policy_denied"
    if info.get("rate_limited"):
        return "rate_limited"
    if info.get("circuit_open"):
        return "circuit_open"
    # session 预算必须优先于日预算：provider 曾同时打两个 flag
    if info.get("mirror_session_budget_exhausted"):
        return "mirror_session_budget_exhausted"
    if info.get("budget_exhausted"):
        return "budget_exhausted"
    if info.get("domain_blocked"):
        # 冷却短路但未带细分 flag 时的兜底
        return str(info.get("cooldown_reason") or "domain_blocked")
    return None


def _error_type_from_result(result: Any) -> str:
    info = getattr(result, "query_info", None) or {}
    if info.get("policy_denied"):
        return "policy_denied"
    if info.get("rate_limited"):
        return "rate_limited"
    if info.get("circuit_open"):
        return "circuit_open"
    if info.get("budget_exhausted"):
        return "budget_exhausted"
    if info.get("mirror_session_budget_exhausted"):
        return "mirror_session_budget_exhausted"
    if info.get("contract_error"):
        return "contract_error"
    if info.get("last_error_type"):
        return str(info["last_error_type"])
    return str(info.get("failure_domain") or "error")


class StockDBMcpMirrorService:
    """盘后 MCP 镜像批任务编排。"""

    def __init__(self, provider: StockDBMcpProvider | None = None) -> None:
        self._provider = provider or get_stockdb_mcp_provider()
        # 业务夜完成标记已由持久化 checkpoint 取代（stockdb_mcp_task_checkpoints）

    # ------------------------------------------------------------------
    # 编排入口
    # ------------------------------------------------------------------

    def run_daily_mirror(self, trade_date: str | date | None = None) -> dict[str, Any]:
        """执行当日全部镜像步骤；返回摘要（含 retryable 标记供宽窗重试判断）。"""
        target = store.to_date(trade_date) or self._latest_completed_trade_date()
        summary: dict[str, Any] = {
            "trade_date": target.isoformat(),
            "started_at": datetime.now(_CST).isoformat(timespec="seconds"),
            "enabled": bool(settings.stockdb_mcp_enabled),
            "steps": {},
            "retryable_steps": [],
        }
        if not settings.stockdb_mcp_enabled:
            summary["skipped"] = "stockdb_mcp_enabled=false"
            summary["finished_at"] = datetime.now(_CST).isoformat(timespec="seconds")
            return summary

        # 业务夜镜像预算：provider 调用按线程自动带上 session key（午夜不重置）。
        session_key = mirror_session_key(datetime.now(_CST))
        summary["mirror_session_key"] = session_key
        set_mirror_session_key(session_key)
        try:
            # 固定优先级 index → listed_date → billboard → valuation → money_flow
            # （plan §4 / §13.3.2 T6）：高调用量 money_flow 不得饿死低调用量高价值步骤。
            # checkpoint 化后（plan §7.3）每轮只执行 pending/retryable_failed 步骤，
            # completed/empty_completed 步骤不再重复调用。
            # policy_denied 只停当前 domain/步骤；全局预算耗尽才跳过后续在线步骤。
            steps = (
                ("index", lambda: self.mirror_index(target)),
                ("listed_date", lambda: self.mirror_listed_dates(target)),
                ("billboard", lambda: self.mirror_billboard(target)),
                ("valuation", lambda: self.mirror_valuation(target)),
                ("money_flow", lambda: self.mirror_money_flow(target)),
            )
            global_budget_stop = False
            for name, runner in steps:
                if global_budget_stop:
                    step_summary = {
                        "status": "skipped",
                        "reason": "global_budget_exhausted",
                        "stop_reason": "budget_exhausted",
                        "retryable": True,
                    }
                    summary["steps"][name] = step_summary
                    summary["retryable_steps"].append(name)
                    continue
                try:
                    step_summary = runner()
                except Exception as exc:
                    logger.warning("MCP 镜像步骤异常 | step=%s", name, exc_info=True)
                    step_summary = {
                        "status": "error",
                        "error": f"{type(exc).__name__}: {exc}",
                        "retryable": True,
                    }
                summary["steps"][name] = step_summary
                if step_summary.get("retryable"):
                    summary["retryable_steps"].append(name)
                stop_reason = step_summary.get("stop_reason")
                if stop_reason in _GLOBAL_BUDGET_STOP_REASONS:
                    global_budget_stop = True
        finally:
            set_mirror_session_key(None)

        summary["finished_at"] = datetime.now(_CST).isoformat(timespec="seconds")
        return summary

    # ------------------------------------------------------------------
    # P0-1 个股资金流（主源=唯一源）
    # ------------------------------------------------------------------

    def mirror_money_flow(self, trade_date: date) -> dict[str, Any]:
        """个股资金流镜像（唯一源=主源；checkpoint 逐票持久化，plan §7.3）。

        - 候选池公平排序（持仓优先/组轮转/稳定哈希，plan §5.6）；
        - 已完成（completed / empty_completed）标的不重拉，进程重启不重跑；
        - 合法空结果（停牌/新股 MISSING）标记 empty_completed，但整轮 MISSING
          占比异常时回滚为 retryable_failed（上游整体未出数不能提前终止）；
        - 熔断/预算耗尽不写 checkpoint（保持 pending，下一轮再试）。
        """
        if not settings.stockdb_mcp_money_flow_enabled:
            return {"status": "skipped", "reason": "money_flow 子开关关闭"}

        limit = max(0, int(settings.stockdb_mcp_money_flow_max_symbols))
        # 截断在公平池函数内完成（评审修订）：covered 按截断后统计，shadow 顶层
        # pass 也基于同一截断口径，避免调用方截断与统计不一致。
        pool, pool_source, pool_stats = self._candidate_pool_symbols_priority(
            limit=limit
        )
        if not pool:
            # 不回落全市场逐票扫描（plan §4.8 明令禁止）：候选池缺失即等下一轮
            return {
                "status": "skipped",
                "reason": "候选池快照缺失；不回落全市场逐票扫描",
                "retryable": True,
                "pool_error": pool_stats.get("error"),
            }
        truncated = bool(pool_stats.get("truncated"))

        # checkpoint：已完成标的不再调用（跨进程持久，替代整表扫描去重）
        done = {
            c["scope_key"]
            for c in store.load_task_checkpoints(
                dimension=_MONEY_FLOW_CKPT_DIMENSION,
                data_date=trade_date,
                statuses=("completed", "empty_completed"),
            )
        }
        pending = [symbol for symbol in pool if symbol not in done]
        pending_count = len(pending)

        start = (trade_date - timedelta(days=7)).isoformat()
        end = trade_date.isoformat()
        ok = 0
        missing = 0
        failed = 0
        stale_only = 0
        rows_written = 0
        actual_attempted = 0
        error_samples: list[str] = []
        circuit_open = False
        stop_reason: str | None = None
        stop_failure_domain: str | None = None
        last_error_type: str | None = None
        last_error_message: str | None = None
        checkpoint_updates: list[dict[str, Any]] = []

        # 评审修订 P1-C：empty_completed 不参与循环内增量 flush，必须等整轮
        # anomaly 判定后一次性写——否则进程在 flush 与 rollback 之间被杀，会把
        # 「上游全空」固化成 empty_completed，下轮 done 集合直接跳过永不重拉。
        # 评审修订 P1-新（五轮）：include_empty 开关——anomaly 判定后的最终 flush
        # 必须传 include_empty=True，否则 empty_completed 对 money_flow 永远写不进库，
        # 幂等保护反向失效（每夜重拉全部停牌/新股）
        def _flush_checkpoints(include_empty: bool = False) -> None:
            nonlocal checkpoint_updates
            pending = [
                it
                for it in checkpoint_updates
                if include_empty or it.get("status") != "empty_completed"
            ]
            if not pending:
                return
            store.upsert_task_checkpoints_batch(pending)
            if include_empty:
                checkpoint_updates = []
            else:
                # empty_completed 留在内存，等 anomaly 判定后一次性写
                checkpoint_updates = [
                    it
                    for it in checkpoint_updates
                    if it.get("status") == "empty_completed"
                ]

        def _fail_flush(exc: Exception) -> dict[str, Any]:
            # 评审修订 P2-6：flush 失败时已统计的 ok/missing/rows 不丢（返回
            # 带统计的 error dict），不再整步退化为无信息 error
            logger.error(
                "money_flow checkpoint flush 失败，返回带统计摘要", exc_info=exc
            )
            return {
                "status": "error",
                "pool_source": pool_source,
                "pool_size": len(pool),
                "already_done": len(done),
                "pending_count": pending_count,
                "actual_attempted": actual_attempted,
                "attempted": actual_attempted,
                "ok": ok,
                "missing": missing,
                "failed": failed,
                "stale_only": stale_only,
                "stop_reason": stop_reason,
                "stop_failure_domain": stop_failure_domain,
                "last_error_type": last_error_type or "checkpoint_flush",
                "last_error_message": last_error_message
                or f"{type(exc).__name__}: {exc}",
                "rows_written": rows_written,
                "error": f"checkpoint flush 失败: {type(exc).__name__}: {exc}",
                "retryable": True,
            }

        # 本轮标记 empty_completed 的 symbol：空异常回滚时改回 retryable_failed
        empty_marks: list[str] = []
        retry_in = datetime.now(_CST) + timedelta(
            minutes=max(1, int(settings.stockdb_mcp_mirror_retry_interval_minutes))
        )

        for symbol in pending:
            result = self._provider.get_money_flow(symbol, start, end)
            actual_attempted += 1
            if result.status == ProviderStatus.OK:
                records = [
                    store.normalize_money_flow_row(row, symbol)
                    for row in (result.data or [])
                ]
                records = [r for r in records if r]
                if records:
                    rows_written += store.upsert_money_flow_rows(records)
                    # 只有拿到目标交易日行才算 resolved；仅历史行说明上游当日
                    # 数据尚未发布，必须保留宽窗重试
                    if any(r["trade_date"] == trade_date for r in records):
                        ok += 1
                        checkpoint_updates.append(
                            {
                                "dimension": _MONEY_FLOW_CKPT_DIMENSION,
                                "scope_key": symbol,
                                "data_date": trade_date,
                                "status": "completed",
                                "rows_written": sum(
                                    1 for r in records if r["trade_date"] == trade_date
                                ),
                            }
                        )
                    else:
                        stale_only += 1
                        checkpoint_updates.append(
                            {
                                "dimension": _MONEY_FLOW_CKPT_DIMENSION,
                                "scope_key": symbol,
                                "data_date": trade_date,
                                "status": "retryable_failed",
                                "last_error_type": "stale_data",
                                "last_error_message": "仅返回历史行，目标交易日未发布",
                                "next_retry_at": retry_in,
                            }
                        )
                else:
                    missing += 1
                    empty_marks.append(symbol)
                    checkpoint_updates.append(
                        {
                            "dimension": _MONEY_FLOW_CKPT_DIMENSION,
                            "scope_key": symbol,
                            "data_date": trade_date,
                            "status": "empty_completed",
                        }
                    )
            elif result.status == ProviderStatus.MISSING_DATA:
                missing += 1
                empty_marks.append(symbol)
                checkpoint_updates.append(
                    {
                        "dimension": _MONEY_FLOW_CKPT_DIMENSION,
                        "scope_key": symbol,
                        "data_date": trade_date,
                        "status": "empty_completed",
                        "last_error_type": "data_missing",
                        "last_error_message": result.degrade_reason,
                    }
                )
            else:
                failed += 1
                # 先采样再判断中止：熔断/预算 break 早于采样会让 error_samples
                # 恒为空，整夜看不到上游真实报错
                err_msg = (
                    result.query_info.get("last_upstream_error")
                    or result.query_info.get("last_error_message")
                    or result.error_message
                    or result.degrade_reason
                    or "unknown"
                )
                if len(error_samples) < 5:
                    error_samples.append(err_msg)
                hard_stop = _classify_hard_stop(result.query_info)
                err_type = _error_type_from_result(result)
                last_error_type = err_type
                last_error_message = str(err_msg)[:500]
                # 契约错误（上游参数/代码缺陷）不可重试；硬停止一律 retryable_failed
                # （已调用 scope 可写 checkpoint，未调用 scope 不得伪造）
                is_contract = (
                    bool(result.query_info.get("contract_error")) and not hard_stop
                )
                if is_contract:
                    checkpoint_updates.append(
                        {
                            "dimension": _MONEY_FLOW_CKPT_DIMENSION,
                            "scope_key": symbol,
                            "data_date": trade_date,
                            "status": "terminal_failed",
                            "last_error_type": "contract_error",
                            "last_error_message": result.error_message,
                        }
                    )
                else:
                    checkpoint_updates.append(
                        {
                            "dimension": _MONEY_FLOW_CKPT_DIMENSION,
                            "scope_key": symbol,
                            "data_date": trade_date,
                            "status": "retryable_failed",
                            "last_error_type": err_type,
                            "last_error_message": result.error_message
                            or last_error_message,
                            "next_retry_at": retry_in,
                        }
                    )
                if hard_stop:
                    stop_reason = hard_stop
                    stop_failure_domain = result.query_info.get("failure_domain")
                    circuit_open = True
                    break
            # 评审修订 P2-3：每 200 条增量 flush，避免进程中断/批量失败时
            # 整轮进度丢失（数据行已逐票落库，浪费的是最多 1800 次 MCP 配额）
            # 评审修订 P2-①（六轮）：触发条件只数非 empty 项——empty_completed
            # 按设计滞留在缓冲中（等 anomaly 判定），若按整个缓冲长度计数会只增
            # 不减，滞留 empty 达到 ~199 后退化为每新增 1 条就 flush 一次单条
            # upsert（最坏 ~688 次多余 DB 会话+commit）
            if (
                sum(
                    1
                    for it in checkpoint_updates
                    if it.get("status") != "empty_completed"
                )
                >= 200
            ):
                try:
                    _flush_checkpoints()
                except Exception as exc:  # 评审修订 P2-1：增量 flush 失败同样带统计
                    return _fail_flush(exc)

        eastmoney_filled = 0
        eastmoney_failed = 0
        eastmoney_missing = 0
        eastmoney_elapsed_seconds = 0.0
        gap_symbols: list[str] = []
        if (
            settings.eastmoney_fallback_enabled
            and settings.eastmoney_money_flow_fallback_enabled
        ):
            fallback_started = time.monotonic()
            try:
                mirrored_symbols = store.load_mirrored_money_flow_symbols(trade_date)
                gap_symbols = [
                    symbol for symbol in pool if symbol not in mirrored_symbols
                ]
                if gap_symbols:
                    from app.services.data.akshare_market_flow_provider import (
                        MarketFlowProvider,
                    )

                    from app.services.data.akshare_provider_base import _ProviderCache

                    fallback_provider = MarketFlowProvider(_ProviderCache())

                    def _fetch_fallback(symbol: str) -> tuple[str, ProviderResult]:
                        return symbol, fallback_provider.get_stock_money_flow_daily(
                            symbol,
                            limit=1,
                        )

                    with ThreadPoolExecutor(max_workers=8) as executor:
                        futures = [
                            executor.submit(_fetch_fallback, symbol)
                            for symbol in gap_symbols
                        ]
                        for future in as_completed(futures):
                            symbol, fallback_result = future.result()
                            query_info = fallback_result.query_info or {}
                            if fallback_result.status == ProviderStatus.OK:
                                records = [
                                    store.normalize_money_flow_row(
                                        row,
                                        symbol,
                                        source="eastmoney_fflow",
                                    )
                                    for row in (fallback_result.data or [])
                                ]
                                records = [
                                    row
                                    for row in records
                                    if row and row["trade_date"] == trade_date
                                ]
                                if records:
                                    rows_written += store.upsert_money_flow_rows(
                                        records
                                    )
                                    eastmoney_filled += 1
                                    checkpoint_updates.append(
                                        {
                                            "dimension": _MONEY_FLOW_CKPT_DIMENSION,
                                            "scope_key": symbol,
                                            "data_date": trade_date,
                                            "status": "completed",
                                            "rows_written": len(records),
                                            "last_error_type": "eastmoney_fallback",
                                            "last_error_message": "MCP 缺口由东财资金流兜底补齐",
                                        }
                                    )
                                    continue
                            if fallback_result.status == ProviderStatus.MISSING_DATA:
                                if query_info.get("data_missing"):
                                    eastmoney_missing += 1
                                    empty_marks.append(symbol)
                                    checkpoint_updates.append(
                                        {
                                            "dimension": _MONEY_FLOW_CKPT_DIMENSION,
                                            "scope_key": symbol,
                                            "data_date": trade_date,
                                            "status": "empty_completed",
                                            "last_error_type": "eastmoney_data_missing",
                                            "last_error_message": fallback_result.degrade_reason,
                                        }
                                    )
                                else:
                                    eastmoney_failed += 1
                                    checkpoint_updates.append(
                                        {
                                            "dimension": _MONEY_FLOW_CKPT_DIMENSION,
                                            "scope_key": symbol,
                                            "data_date": trade_date,
                                            "status": "retryable_failed",
                                            "last_error_type": (
                                                "eastmoney_empty_rows"
                                                if query_info.get("empty_rows")
                                                else "eastmoney_unavailable"
                                            ),
                                            "last_error_message": fallback_result.degrade_reason,
                                            "next_retry_at": retry_in,
                                        }
                                    )
                                continue
                            eastmoney_failed += 1
                            checkpoint_updates.append(
                                {
                                    "dimension": _MONEY_FLOW_CKPT_DIMENSION,
                                    "scope_key": symbol,
                                    "data_date": trade_date,
                                    "status": "retryable_failed",
                                    "last_error_type": "eastmoney_unavailable",
                                    "last_error_message": fallback_result.degrade_reason,
                                    "next_retry_at": retry_in,
                                }
                            )
            except Exception as exc:  # noqa: BLE001 — 兜底失败不得拖垮 MCP 汇总
                accounted = eastmoney_filled + eastmoney_missing + eastmoney_failed
                eastmoney_failed += max(0, len(gap_symbols) - accounted)
                logger.warning(
                    "东财资金流 gap-fill 异常 | trade_date=%s err=%s",
                    trade_date,
                    exc,
                    exc_info=True,
                )
            finally:
                eastmoney_elapsed_seconds = time.monotonic() - fallback_started

        # 空响应异常检测：MISSING 正常来源是停牌/新股（占比很小），若本轮样本
        # 足够（≥10）且 MISSING 占比 >20%，更可能是上游整体未出数/异常返回全空，
        # 此时 MISSING 不可信、不能据此终止整夜重试 → 回滚 empty_completed
        attempted_outcomes = ok + missing + eastmoney_filled + eastmoney_missing
        empty_anomaly = (
            attempted_outcomes >= _MISSING_ANOMALY_MIN_SAMPLE
            and (missing + eastmoney_missing) / attempted_outcomes
            > _MISSING_ANOMALY_RATIO
        )
        if empty_anomaly:
            for item in checkpoint_updates:
                if (
                    item.get("status") == "empty_completed"
                    and item.get("scope_key") in empty_marks
                ):
                    item["status"] = "retryable_failed"
                    item["last_error_type"] = "empty_anomaly"
                    item["last_error_message"] = "整轮 MISSING 占比异常，回滚重试"
                    item["next_retry_at"] = retry_in

        # 评审修订 P1-新：anomaly 判定后 include_empty=True 全量 flush（含被改回
        # retryable_failed 的 empty 项；非 anomaly 时 empty_completed 原样写入）
        try:
            _flush_checkpoints(include_empty=True)
        except Exception as exc:
            return _fail_flush(exc)

        # resolved = 拿到目标日数据 + 明确无数据（停牌/新股属正常 MISSING，不算未覆盖）；
        # stale_only 不算 resolved（等上游出数后下一轮重试补齐）。
        # 评审修订（八轮测试回归）：resolve_rate 分子只算**池内**已镜像 checkpoint——
        # 候选池截断/缩容后，当日池外 checkpoint 仍存在，若计入分子会把 resolve_rate
        # 抬高到 0.99 以上导致池内未镜像/失败标的提前停止重试。
        pool_set = set(pool)
        done_in_pool = len([s for s in done if s in pool_set])
        resolved = done_in_pool + ok + missing + eastmoney_filled + eastmoney_missing
        resolve_rate = round(resolved / len(pool), 4) if pool else 0.0
        retryable = circuit_open or empty_anomaly or resolve_rate < 0.99
        return {
            "status": "ok" if not retryable else "degraded",
            "pool_source": pool_source,
            "pool_size": len(pool),
            "pool_groups": pool_stats.get("groups"),
            "pool_coverage": pool_stats.get("coverage"),
            "truncated": truncated,
            "already_done": len(done),
            "already_done_in_pool": done_in_pool,
            # pending_count=进入本轮未完成数；actual_attempted=本轮实际调 provider 数
            # attempted 兼容字段必须等于 actual_attempted（plan §13.3.2）
            "pending_count": pending_count,
            "actual_attempted": actual_attempted,
            "attempted": actual_attempted,
            "ok": ok,
            "missing": missing,
            "failed": failed,
            "stale_only": stale_only,
            "rows_written": rows_written,
            "resolve_rate": resolve_rate,
            "empty_anomaly": empty_anomaly,
            "circuit_or_budget_stop": circuit_open,
            "stop_reason": stop_reason,
            "stop_failure_domain": stop_failure_domain,
            "last_error_type": last_error_type,
            "last_error_message": last_error_message,
            "pacing_extra_seconds": pacing_extra_seconds(),
            "error_samples": error_samples,
            "eastmoney_filled": eastmoney_filled,
            "eastmoney_failed": eastmoney_failed,
            "eastmoney_missing": eastmoney_missing,
            "eastmoney_elapsed_seconds": round(eastmoney_elapsed_seconds, 3),
            "retryable": retryable,
        }

    # ------------------------------------------------------------------
    # P0-2 listed_date 补空（GM 仍主源，镜像只补空不覆盖；checkpoint 化）
    # ------------------------------------------------------------------

    def mirror_listed_dates(self, trade_date: date) -> dict[str, Any]:
        if not settings.stockdb_mcp_listed_date_enabled:
            return {"status": "skipped", "reason": "listed_date 子开关关闭"}

        # 每业务夜只跑一次全量：checkpoint (listed_date, all, target) 完成即跳过
        ckpt = store.get_task_checkpoint("listed_date", "all", trade_date)
        if ckpt and ckpt["status"] in ("completed", "empty_completed"):
            return {
                "status": "skipped",
                "reason": "本业务夜 listed_date 已完成（checkpoint）",
                "checkpoint": ckpt["status"],
            }

        missing_before = store.count_missing_listed_dates()
        if missing_before == 0:
            store.upsert_task_checkpoint(
                "listed_date",
                "all",
                trade_date,
                status="completed",
                rows_written=0,
                attempt_count=0,  # 无远程调用
            )
            return {
                "status": "ok",
                "missing_before": 0,
                "missing_after": 0,
                "updated": 0,
            }

        result = self._provider.get_all_securities()
        actual_attempted = 1
        if result.status != ProviderStatus.OK:
            hard_stop = _classify_hard_stop(result.query_info)
            err_type = _error_type_from_result(result)
            store.upsert_task_checkpoint(
                "listed_date",
                "all",
                trade_date,
                status="retryable_failed",
                attempt_count=actual_attempted,
                last_error_type=err_type,
                last_error_message=result.error_message,
                next_retry_at=datetime.now(_CST)
                + timedelta(
                    minutes=max(
                        1, int(settings.stockdb_mcp_mirror_retry_interval_minutes)
                    )
                ),
            )
            return {
                "status": "unavailable",
                "reason": result.degrade_reason or result.error_message,
                "pending_count": 1,
                "actual_attempted": actual_attempted,
                "attempted": actual_attempted,
                "stop_reason": hard_stop,
                "stop_failure_domain": result.query_info.get("failure_domain"),
                "last_error_type": err_type,
                "last_error_message": result.error_message or result.degrade_reason,
                "retryable": True,
            }

        listed_dates: dict[str, str] = {}
        for row in result.data or []:
            code = row.get("code") or row.get("symbol") or row.get("security")
            start_date = store.to_date(row.get("start_date"))
            if not code or start_date is None:
                continue
            symbol = str(code).strip().split(".")[0][-6:]
            listed_dates[symbol] = start_date.isoformat()

        updated = store.fill_missing_listed_dates(listed_dates)
        missing_after = store.count_missing_listed_dates()

        # 单票兜底（plan §3 P0）：全量接口未覆盖的残余空洞逐个补，限量避免逐票扫描
        # 任一 ProviderStatus.ERROR（含 503 等普通暂态）→ aggregate retryable_failed；
        # MISSING_DATA 视为业务空结果，可继续；hard-stop 立即终止循环。
        fallback_updated = 0
        fallback_attempted = 0
        fallback_errors = 0
        stop_reason: str | None = None
        stop_failure_domain: str | None = None
        last_error_type: str | None = None
        last_error_message: str | None = None
        if missing_after > 0:
            residual = store.load_missing_listed_date_symbols(
                limit=_LISTED_DATE_FALLBACK_LIMIT
            )
            for symbol in residual:
                fallback_attempted += 1
                info = self._provider.get_security_info(symbol)
                actual_attempted += 1
                if info.status == ProviderStatus.OK:
                    rows = info.data if isinstance(info.data, list) else []
                    start_date = None
                    for row in rows:
                        if not isinstance(row, dict):
                            continue
                        start_date = store.to_date(row.get("start_date"))
                        if start_date is not None:
                            break
                    if start_date is not None:
                        fallback_updated += store.fill_missing_listed_dates(
                            {symbol: start_date.isoformat()}
                        )
                    continue
                hard_stop = _classify_hard_stop(info.query_info)
                if hard_stop:
                    stop_reason = hard_stop
                    stop_failure_domain = info.query_info.get("failure_domain")
                    last_error_type = _error_type_from_result(info)
                    last_error_message = info.error_message or info.degrade_reason
                    fallback_errors += 1
                    break
                if info.status == ProviderStatus.ERROR:
                    # 普通暂态（503 等）：aggregate 必须 retryable，禁止 completed
                    fallback_errors += 1
                    last_error_type = _error_type_from_result(info)
                    last_error_message = info.error_message or info.degrade_reason
                    continue
                # MISSING_DATA / 软 UNAVAILABLE（无 hard-stop）：业务永久空洞，可 completed
            missing_after = store.count_missing_listed_dates()

        # hard-stop 或普通 ERROR 均不得 completed，否则空洞/失败永久跳过
        if stop_reason or fallback_errors > 0:
            store.upsert_task_checkpoint(
                "listed_date",
                "all",
                trade_date,
                status="retryable_failed",
                attempt_count=actual_attempted,
                rows_written=updated + fallback_updated,
                last_error_type=last_error_type or (stop_reason or "fallback_error"),
                last_error_message=last_error_message,
                next_retry_at=datetime.now(_CST)
                + timedelta(
                    minutes=max(
                        1, int(settings.stockdb_mcp_mirror_retry_interval_minutes)
                    )
                ),
                payload_meta={
                    "missing_after": missing_after,
                    "securities": len(listed_dates),
                    "fallback_attempted": fallback_attempted,
                    "fallback_errors": fallback_errors,
                    "stop_reason": stop_reason,
                    "actual_attempted": actual_attempted,
                },
            )
            return {
                "status": "degraded",
                "securities": len(listed_dates),
                "missing_before": missing_before,
                "updated": updated,
                "fallback_attempted": fallback_attempted,
                "fallback_updated": fallback_updated,
                "fallback_errors": fallback_errors,
                "missing_after": missing_after,
                "pending_count": 1,
                "actual_attempted": actual_attempted,
                "attempted": actual_attempted,
                "stop_reason": stop_reason,
                "stop_failure_domain": stop_failure_domain,
                "last_error_type": last_error_type,
                "last_error_message": last_error_message,
                "retryable": True,
            }

        # 无 ERROR：残余空洞多为全量接口永久不覆盖代码，本轮 completed
        store.upsert_task_checkpoint(
            "listed_date",
            "all",
            trade_date,
            status="completed",
            attempt_count=actual_attempted,
            rows_written=updated + fallback_updated,
            payload_meta={
                "missing_after": missing_after,
                "securities": len(listed_dates),
                "actual_attempted": actual_attempted,
            },
        )
        return {
            "status": "ok",
            "securities": len(listed_dates),
            "missing_before": missing_before,
            "updated": updated,
            "fallback_attempted": fallback_attempted,
            "fallback_updated": fallback_updated,
            "fallback_errors": 0,
            "missing_after": missing_after,
            "actual_attempted": actual_attempted,
            "attempted": actual_attempted,
        }

    # ------------------------------------------------------------------
    # P1-1 龙虎榜（与 AkShare 并行比对；镜像先落表）
    # ------------------------------------------------------------------

    def mirror_billboard(self, trade_date: date) -> dict[str, Any]:
        """龙虎榜镜像；MCP 无产出时使用东财汇总+席位双层镜像。"""
        if not (
            settings.stockdb_mcp_billboard_enabled
            or settings.eastmoney_billboard_seat_mirror_enabled
        ):
            return {"status": "skipped", "reason": "billboard 子开关关闭"}
        ckpt = store.get_task_checkpoint("billboard", "all", trade_date)
        if ckpt and ckpt["status"] in ("completed", "empty_completed"):
            return {
                "status": "skipped",
                "reason": "本业务夜 billboard 已完成（checkpoint）",
                "checkpoint": ckpt["status"],
            }

        mcp_result = None
        if settings.stockdb_mcp_billboard_enabled:
            mcp_result = self._provider.get_billboard_list(
                trade_date.isoformat(), trade_date.isoformat()
            )
            if mcp_result.status == ProviderStatus.OK:
                records = [
                    store.normalize_billboard_row(row)
                    for row in (mcp_result.data or [])
                ]
                records = [r for r in records if r]
                if records:
                    written = store.replace_billboard_rows(trade_date, records)
                    store.upsert_task_checkpoint(
                        "billboard",
                        "all",
                        trade_date,
                        status="completed",
                        attempt_count=1,
                        rows_written=written,
                        payload_meta={"symbols": len({r["symbol"] for r in records})},
                    )
                    return {
                        "status": "ok",
                        "source": "stockdb_mcp",
                        "rows_returned": len(mcp_result.data or []),
                        "rows_written": written,
                        "symbols": len({r["symbol"] for r in records}),
                        "actual_attempted": 1,
                        "attempted": 1,
                    }

        if (
            settings.eastmoney_fallback_enabled
            and settings.eastmoney_billboard_seat_mirror_enabled
        ):
            try:
                written, all_present, partial_failure = (
                    self._mirror_billboard_eastmoney(trade_date)
                )
                mcp_retryable = bool(
                    mcp_result is not None
                    and mcp_result.status
                    not in (ProviderStatus.OK, ProviderStatus.MISSING_DATA)
                )
                retryable = (
                    partial_failure or mcp_retryable or (all_present and written == 0)
                )
                checkpoint_status = "retryable_failed" if retryable else "completed"
                checkpoint_error_type = (
                    "eastmoney_partial_report"
                    if partial_failure
                    else (
                        "eastmoney_normalize_empty"
                        if all_present and written == 0
                        else (
                            _error_type_from_result(mcp_result)
                            if mcp_retryable
                            else None
                        )
                    )
                )
                checkpoint_message = (
                    "东财龙虎榜 BUY/SELL 部分报表缺失，已仅写 ALL，等待后续重试"
                    if partial_failure
                    else (
                        "东财龙虎榜 ALL 报表有数据但字段映射为空，等待后续重试"
                        if all_present and written == 0
                        else (
                            mcp_result.error_message or mcp_result.degrade_reason
                            if mcp_retryable and mcp_result is not None
                            else None
                        )
                    )
                )
                store.upsert_task_checkpoint(
                    "billboard",
                    "all",
                    trade_date,
                    status=checkpoint_status,
                    attempt_count=1,
                    rows_written=written,
                    last_error_type=checkpoint_error_type,
                    last_error_message=checkpoint_message,
                    next_retry_at=(
                        datetime.now(_CST)
                        + timedelta(
                            minutes=max(
                                1,
                                int(settings.stockdb_mcp_mirror_retry_interval_minutes),
                            )
                        )
                        if retryable
                        else None
                    ),
                )
                return {
                    "status": "degraded" if retryable else "ok",
                    "source": "eastmoney_billboard",
                    "rows_written": written,
                    "all_report_present": all_present,
                    "partial_report_failure": partial_failure,
                    "actual_attempted": 1,
                    "attempted": 1,
                    "retryable": retryable,
                }
            except Exception as exc:  # noqa: BLE001 — 兜底失败也必须可重试
                from app.services.data.eastmoney_quote_client import (
                    EastmoneyDataMissing,
                )

                mcp_retryable = bool(
                    mcp_result is not None
                    and mcp_result.status
                    not in (ProviderStatus.OK, ProviderStatus.MISSING_DATA)
                )
                if isinstance(exc, EastmoneyDataMissing) and not mcp_retryable:
                    store.upsert_task_checkpoint(
                        "billboard",
                        "all",
                        trade_date,
                        status="empty_completed",
                        attempt_count=1,
                        last_error_type="eastmoney_data_missing",
                        last_error_message=str(exc)[:500],
                    )
                    return {
                        "status": "missing_data",
                        "source": "eastmoney_billboard",
                        "rows_written": 0,
                        "actual_attempted": 1,
                        "attempted": 1,
                        "retryable": False,
                    }
                error_type = (
                    _error_type_from_result(mcp_result)
                    if mcp_retryable and mcp_result is not None
                    else type(exc).__name__
                )
                store.upsert_task_checkpoint(
                    "billboard",
                    "all",
                    trade_date,
                    status="retryable_failed",
                    attempt_count=1,
                    last_error_type=error_type,
                    last_error_message=str(exc)[:500],
                    next_retry_at=datetime.now(_CST)
                    + timedelta(
                        minutes=max(
                            1, int(settings.stockdb_mcp_mirror_retry_interval_minutes)
                        )
                    ),
                )
                return {
                    "status": "unavailable",
                    "reason": str(exc)[:500],
                    "actual_attempted": 1,
                    "attempted": 1,
                    "last_error_type": error_type,
                    "last_error_message": str(exc)[:500],
                    "retryable": True,
                }

        if mcp_result is not None and mcp_result.status == ProviderStatus.MISSING_DATA:
            store.upsert_task_checkpoint(
                "billboard",
                "all",
                trade_date,
                status="empty_completed",
                attempt_count=1,
            )
            return {
                "status": "missing_data",
                "trade_date": trade_date.isoformat(),
                "checkpoint": "empty_completed",
                "actual_attempted": 1,
                "attempted": 1,
                "retryable": False,
            }

        info = mcp_result.query_info if mcp_result is not None else {}
        error_type = (
            _error_type_from_result(mcp_result)
            if mcp_result is not None
            else "disabled"
        )
        message = (
            (mcp_result.error_message or mcp_result.degrade_reason)
            if mcp_result is not None
            else "MCP billboard 未启用且东财 fallback 未启用"
        )
        store.upsert_task_checkpoint(
            "billboard",
            "all",
            trade_date,
            status="retryable_failed",
            attempt_count=1 if mcp_result is not None else 0,
            last_error_type=error_type,
            last_error_message=message,
            next_retry_at=datetime.now(_CST)
            + timedelta(
                minutes=max(1, int(settings.stockdb_mcp_mirror_retry_interval_minutes))
            ),
        )
        return {
            "status": "unavailable",
            "reason": message,
            "stop_reason": _classify_hard_stop(info),
            "stop_failure_domain": info.get("failure_domain"),
            "actual_attempted": 1 if mcp_result is not None else 0,
            "attempted": 1 if mcp_result is not None else 0,
            "retryable": True,
        }

    def _mirror_billboard_eastmoney(self, trade_date: date) -> tuple[int, bool, bool]:
        from app.services.data.eastmoney_quote_client import get_eastmoney_quote_client

        client = get_eastmoney_quote_client()
        day = trade_date.isoformat()
        all_rows = client.fetch_datacenter_report(
            "RPT_DAILYBILLBOARD_DETAILSNEW", trade_date=day
        )
        all_present = bool(all_rows)
        mapped: list[dict[str, Any]] = []
        partial_failure = False
        try:
            buy_rows = client.fetch_datacenter_report(
                "RPT_BILLBOARD_DAILYDETAILSBUY", trade_date=day
            )
        except Exception as exc:
            logger.warning("东财龙虎榜买方席位缺失 | trade_date=%s err=%s", day, exc)
            buy_rows = []
            partial_failure = True
        try:
            sell_rows = client.fetch_datacenter_report(
                "RPT_BILLBOARD_DAILYDETAILSSELL", trade_date=day
            )
        except Exception as exc:
            logger.warning("东财龙虎榜卖方席位缺失 | trade_date=%s err=%s", day, exc)
            sell_rows = []
            partial_failure = True

        def number(value: Any) -> float | None:
            try:
                return float(value) if value not in (None, "") else None
            except (TypeError, ValueError):
                return None

        def code(row: dict[str, Any]) -> str:
            return (
                str(row.get("SECURITY_CODE") or row.get("SECURITYCODE") or "")
                .strip()
                .zfill(6)
            )

        for row in all_rows:
            symbol = code(row)
            if symbol:
                mapped.append(
                    {
                        "code": symbol,
                        "trade_date": str(row.get("TRADE_DATE") or day)[:10],
                        "abnormal_code": row.get("CHANGE_TYPE"),
                        "abnormal_name": row.get("EXPLANATION"),
                        "sales_depart_name": "",
                        "direction": "ALL",
                        "buy_value": number(row.get("BILLBOARD_BUY_AMT")),
                        "sell_value": number(row.get("BILLBOARD_SELL_AMT")),
                        "net_value": number(row.get("BILLBOARD_NET_AMT")),
                        "amount": number(row.get("ACCUM_AMOUNT")),
                        "buy_rate": number(row.get("BUY_RATIO")),
                        "sell_rate": number(row.get("SELL_RATIO")),
                        "source": "eastmoney_billboard",
                    }
                )
        for direction, rows, amount_key in (
            ("buy", buy_rows, "BUY"),
            ("sell", sell_rows, "SELL"),
        ):
            grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for row in rows:
                symbol = code(row)
                key = (
                    symbol,
                    str(row.get("CHANGE_TYPE") or row.get("EXPLANATION") or ""),
                )
                if symbol:
                    grouped.setdefault(key, []).append(row)
            for (symbol, abnormal_code), group in grouped.items():
                group.sort(
                    key=lambda item: number(item.get(amount_key)) or 0.0, reverse=True
                )
                for rank, row in enumerate(group, 1):
                    mapped.append(
                        {
                            "code": symbol,
                            "trade_date": str(row.get("TRADE_DATE") or day)[:10],
                            "abnormal_code": abnormal_code,
                            "abnormal_name": row.get("EXPLANATION"),
                            "sales_depart_name": row.get("OPERATEDEPT_NAME"),
                            "direction": direction,
                            "rank": rank,
                            "buy_value": number(row.get("BUY")),
                            "sell_value": number(row.get("SELL")),
                            "net_value": number(row.get("NET")),
                            "buy_rate": (
                                (number(row.get("TOTAL_BUYRIO")) or 0.0) * 100.0
                                if direction == "buy"
                                and number(row.get("TOTAL_BUYRIO")) is not None
                                else None
                            ),
                            "sell_rate": (
                                (number(row.get("TOTAL_SELLRIO")) or 0.0) * 100.0
                                if direction == "sell"
                                and number(row.get("TOTAL_SELLRIO")) is not None
                                else None
                            ),
                            "source": "eastmoney_billboard",
                        }
                    )
        records = [store.normalize_billboard_row(row) for row in mapped]
        records = [row for row in records if row]
        if not records:
            return 0, all_present, partial_failure
        written = store.replace_billboard_rows(trade_date, records)
        return written, all_present, partial_failure

    # ------------------------------------------------------------------
    # P1-2 估值补源（get_fundamentals(table=valuation)；含 ps_ttm）
    # ------------------------------------------------------------------

    def mirror_valuation(self, trade_date: date) -> dict[str, Any]:
        """估值补源（get_fundamentals(table=valuation)；含 ps_ttm）。

        Phase D（plan §6.4）：本地 StockDB 截面是 PE/PB/股本基础快照主源，
        必须先写库；无基础行时先尝试本地截面写入，仍拿不到则**不调用 MCP**
        （跳过本轮，等待日级基础快照落地后宽窗重试）。MCP 只补空不 INSERT。
        """
        if not settings.stockdb_mcp_valuation_enabled:
            return {"status": "skipped", "reason": "valuation 子开关关闭"}

        ckpt = store.get_task_checkpoint("valuation", "all", trade_date)
        if ckpt and ckpt["status"] in ("completed", "empty_completed"):
            return {
                "status": "skipped",
                "reason": "本业务夜 valuation 已完成（checkpoint）",
                "checkpoint": ckpt["status"],
            }

        # §4.3 新鲜度护栏：过期交易日的估值不再补源（不用陈旧值冒充新值）
        lag = store.trade_day_lag(trade_date)
        if lag > settings.stockdb_mcp_valuation_max_lag_days:
            return {
                "status": "skipped",
                "reason": (
                    f"目标交易日 lag={lag} > "
                    f"{settings.stockdb_mcp_valuation_max_lag_days}，放弃估值补源"
                ),
                "lag_days": lag,
            }

        symbols, pool_source = self._candidate_pool_symbols()
        if not symbols:
            return {
                "status": "skipped",
                "reason": "候选池快照缺失；不回落全市场逐票扫描",
                "retryable": True,
            }

        # Phase D 基础快照门禁：本地 StockDB 截面主源先行，无基础行不发 MCP
        base_rows = store.count_basic_snapshot_rows(trade_date)
        if base_rows == 0:
            base_written = self._mirror_local_basic_snapshot(symbols, trade_date)
            base_rows = store.count_basic_snapshot_rows(trade_date)
            if base_rows == 0:
                return {
                    "status": "skipped",
                    "reason": (
                        "daily_basic_snapshots 无基础行且本地 StockDB 截面未写成功；"
                        "不调用 MCP valuation（plan §6.4）"
                    ),
                    "local_base_written": base_written,
                    "retryable": True,
                }

        updated = 0
        skipped_no_base_row = 0
        rows_returned = 0
        failed_chunks = 0
        actual_attempted = 0
        circuit_open = False
        stop_reason: str | None = None
        stop_failure_domain: str | None = None
        last_error_type: str | None = None
        last_error_message: str | None = None
        filled_fields: dict[str, int] = {}
        ps_ttm_filled_symbols: list[str] = []
        chunks = [
            symbols[i : i + _VALUATION_CHUNK_SIZE]
            for i in range(0, len(symbols), _VALUATION_CHUNK_SIZE)
        ]
        pending_count = len(chunks)
        for chunk in chunks:
            result = self._provider.get_valuation_fundamentals(
                chunk, trade_date.isoformat()
            )
            actual_attempted += 1
            if result.status != ProviderStatus.OK:
                failed_chunks += 1
                hard_stop = _classify_hard_stop(result.query_info)
                last_error_type = _error_type_from_result(result)
                last_error_message = (
                    result.error_message
                    or result.degrade_reason
                    or result.query_info.get("last_error_message")
                )
                if hard_stop:
                    stop_reason = hard_stop
                    stop_failure_domain = result.query_info.get("failure_domain")
                    circuit_open = True
                    break
                continue
            rows = result.data or []
            rows_returned += len(rows)
            counts = store.upsert_valuation_rows(trade_date, rows)
            updated += counts["updated"]
            skipped_no_base_row += counts["skipped_no_base_row"]
            for field, n in (counts.get("filled_fields") or {}).items():
                filled_fields[field] = filled_fields.get(field, 0) + int(n)
            ps_ttm_filled_symbols.extend(counts.get("ps_ttm_filled_symbols") or [])

        self._persist_valuation_fill(
            trade_date, filled_fields, ps_ttm_filled_symbols, updated
        )
        total_chunks = pending_count
        retryable = circuit_open or (
            total_chunks > 0 and failed_chunks / total_chunks > 0.1
        )
        # 仅在实际发起过 MCP 时写 checkpoint；attempt_count=本轮 chunk 调用数
        if actual_attempted > 0:
            checkpoint_status = "completed"
            checkpoint_error_type = None
            checkpoint_error_message = None
            next_retry_at = None
            if retryable:
                checkpoint_status = "retryable_failed"
                checkpoint_error_type = last_error_type or "chunk_failures"
                checkpoint_error_message = (
                    last_error_message
                    or f"failed_chunks={failed_chunks}/{total_chunks}"
                )
                next_retry_at = datetime.now(_CST) + timedelta(
                    minutes=max(
                        1, int(settings.stockdb_mcp_mirror_retry_interval_minutes)
                    )
                )
            store.upsert_task_checkpoint(
                "valuation",
                "all",
                trade_date,
                status=checkpoint_status,
                attempt_count=actual_attempted,
                rows_written=updated,
                last_error_type=checkpoint_error_type,
                last_error_message=checkpoint_error_message,
                next_retry_at=next_retry_at,
                payload_meta={
                    "base_rows": base_rows,
                    "local_base_written": locals().get("base_written"),
                    "actual_attempted": actual_attempted,
                    "pending_count": pending_count,
                },
            )
        return {
            "status": "ok" if not retryable else "degraded",
            "pool_source": pool_source,
            "symbols": len(symbols),
            "chunks": total_chunks,
            "pending_count": pending_count,
            "actual_attempted": actual_attempted,
            "attempted": actual_attempted,
            "failed_chunks": failed_chunks,
            "rows_returned": rows_returned,
            "updated": updated,
            # source 保持原值，MCP 贡献只能靠该按字段补空计数识别
            "filled_fields": filled_fields,
            "ps_ttm_filled_count": len(ps_ttm_filled_symbols),
            # 无基础行不插新行，避免抢占 daily_basic 雪球补源链路
            "skipped_no_base_row": skipped_no_base_row,
            "base_rows": base_rows,
            "circuit_or_budget_stop": circuit_open,
            "stop_reason": stop_reason,
            "stop_failure_domain": stop_failure_domain,
            "last_error_type": last_error_type,
            "last_error_message": last_error_message,
            "retryable": retryable,
        }

    def _mirror_local_basic_snapshot(self, symbols: list[str], trade_date: date) -> int:
        """本地 StockDB 截面 → daily_basic_snapshots 基础快照（plan §6.4 步骤 4）。

        只做候选池截面（禁止全市场逐票扫描同口径）；返回写入行数。
        """
        try:
            from app.services.data.akshare_security_master_provider import (
                _get_stockdb_provider,
            )

            rows = _get_stockdb_provider().batch_get_share_info(
                symbols, trade_date.isoformat()
            )
        except Exception:
            logger.warning("本地 StockDB 基础快照截面失败", exc_info=True)
            return 0
        if not rows:
            return 0
        records = [
            {**info, "symbol": symbol}
            for symbol, info in (rows or {}).items()
            if isinstance(info, dict)
        ]
        if not records:
            return 0
        counts = store.upsert_basic_snapshot_rows(
            trade_date, records, source="stockdb_local"
        )
        return int(counts.get("inserted") or 0)

    @staticmethod
    def _persist_valuation_fill(
        trade_date: date,
        filled_fields: dict[str, int],
        ps_ttm_filled_symbols: list[str],
        updated: int,
    ) -> None:
        """按日**合并**持久化补空证据（影子抽样排除 MCP 补写行 + 5 日 verdict 用）。

        宽窗重试会重复执行 valuation：首轮补空后，后续轮字段已非空、
        本轮计数全为零，直接覆盖会把当晚证据清空，必须与既有记录合并
        （symbol 并集、字段计数累计）。
        """
        try:
            from app.services.data.cache import get_market_cache

            cache = get_market_cache()
            key = f"stockdb_mcp_valuation_fill:{trade_date.isoformat()}"
            previous = cache.get_static(key, 15 * 24 * 3600)
            merged_fields = dict(filled_fields)
            merged_symbols = set(ps_ttm_filled_symbols)
            merged_updated = int(updated)
            if isinstance(previous, dict):
                for field, n in (previous.get("filled_fields") or {}).items():
                    merged_fields[field] = merged_fields.get(field, 0) + int(n)
                merged_symbols.update(
                    str(s) for s in previous.get("ps_ttm_filled_symbols") or []
                )
                merged_updated += int(previous.get("updated") or 0)
            cache.put_static(
                key,
                {
                    "trade_date": trade_date.isoformat(),
                    "updated": merged_updated,
                    "filled_fields": merged_fields,
                    "ps_ttm_filled_symbols": sorted(merged_symbols),
                },
            )
        except Exception:
            logger.debug("估值补空证据持久化失败", exc_info=True)

    # ------------------------------------------------------------------
    # P1-3 指数权重 + 历史成分 diff（唯一源=主源）
    # ------------------------------------------------------------------

    def mirror_index(self, trade_date: date) -> dict[str, Any]:
        """月度权重 + 月末成分 diff。

        权重与成分都按**月末**取（MCP 权重为月度快照，非月末日恒 MISSING_DATA），
        diff 基准是"上月末 vs 本月末"，产出的才是调仓事件而非每日快照差。
        """
        if not settings.stockdb_mcp_index_enabled:
            return {"status": "skipped", "reason": "index 子开关关闭"}
        index_codes = [
            code.strip()
            for code in str(settings.stockdb_mcp_index_codes or "").split(",")
            if code.strip()
        ]
        if not index_codes:
            return {"status": "skipped", "reason": "未配置 stockdb_mcp_index_codes"}

        current_month_end = self._previous_month_end(trade_date)
        prev_month_end = self._previous_month_end(current_month_end)
        per_index: dict[str, Any] = {}
        retryable = False
        actual_attempted = 0
        stop_reason: str | None = None
        stop_failure_domain: str | None = None
        last_error_type: str | None = None
        last_error_message: str | None = None
        retry_in = datetime.now(_CST) + timedelta(
            minutes=max(1, int(settings.stockdb_mcp_mirror_retry_interval_minutes))
        )
        # pending_count = 进入本轮全部未完成指数数（非循环中途累计）
        pending_indexes = 0
        for index_code in index_codes:
            ckpt0 = store.get_task_checkpoint("index", index_code, current_month_end)
            if not (ckpt0 and ckpt0["status"] == "completed"):
                pending_indexes += 1

        def _write_index_ckpt(
            *,
            index_code: str,
            status: str,
            index_attempted: int,
            rows_written: int = 0,
            err_type: str | None = None,
            err_msg: str | None = None,
            payload_meta: dict[str, Any] | None = None,
        ) -> None:
            """已调用 scope 才写；attempt_count=本指数本轮 provider 调用数。"""
            if index_attempted <= 0:
                return
            store.upsert_task_checkpoint(
                "index",
                index_code,
                current_month_end,
                status=status,
                attempt_count=index_attempted,
                rows_written=rows_written,
                last_error_type=err_type,
                last_error_message=err_msg,
                next_retry_at=None if status == "completed" else retry_in,
                payload_meta={
                    **(payload_meta or {}),
                    "index_attempted": index_attempted,
                },
            )

        def _record_index_hard_stop(
            result: Any,
            entry: dict[str, Any],
            index_attempted: int,
            *,
            constituents_status: str | None = None,
        ) -> bool:
            """持久化已调用指数的硬停止状态，并通知外层终止循环。"""
            nonlocal retryable, stop_reason, stop_failure_domain
            nonlocal last_error_type, last_error_message
            hard_stop = _classify_hard_stop(result.query_info)
            if not hard_stop:
                return False

            stop_reason = hard_stop
            stop_failure_domain = result.query_info.get("failure_domain")
            last_error_type = _error_type_from_result(result)
            last_error_message = result.error_message or result.degrade_reason
            if constituents_status is None:
                entry["weights_status"] = result.status.value
                entry["weights_reason"] = last_error_message
            else:
                entry["constituents_status"] = constituents_status
            entry["stop_reason"] = hard_stop
            entry["index_attempted"] = index_attempted
            _write_index_ckpt(
                index_code=index_code,
                status="retryable_failed",
                index_attempted=index_attempted,
                rows_written=int(entry.get("weights_written") or 0),
                err_type=last_error_type,
                err_msg=last_error_message,
                payload_meta={"stop_reason": hard_stop},
            )
            per_index[index_code] = entry
            retryable = True
            return True

        for index_code in index_codes:
            entry: dict[str, Any] = {}
            index_attempted = 0
            # 月末 checkpoint：completed 不重拉（宽窗重试期间权重/成分已成功即跳过）
            ckpt = store.get_task_checkpoint("index", index_code, current_month_end)
            if ckpt and ckpt["status"] == "completed":
                entry["checkpoint"] = "completed"
                entry["weights_written"] = ckpt.get("rows_written")
                entry["adds"] = ckpt.get("payload_meta", {}).get("adds")
                entry["removes"] = ckpt.get("payload_meta", {}).get("removes")
                per_index[index_code] = entry
                continue

            # 必需子步骤：weights + current 成分 + previous 成分
            # completed 仅当三者均 OK 且 diff 可执行；weights ERROR/MISSING 均 retryable
            weights_ok = False
            weights = self._provider.get_index_weights(
                index_code, current_month_end.isoformat()
            )
            index_attempted += 1
            actual_attempted += 1
            if _record_index_hard_stop(weights, entry, index_attempted):
                break
            if weights.status == ProviderStatus.OK:
                weights_ok = True
                entry["weights_written"] = store.replace_index_weights(
                    index_code, current_month_end, weights.data or []
                )
            else:
                # ERROR / MISSING_DATA / UNAVAILABLE：均不可 completed（现网 weights=0
                # 时 MISSING 也应宽窗重试，而非伪装完成）
                entry["weights_status"] = weights.status.value
                entry["weights_reason"] = (
                    weights.degrade_reason or weights.error_message
                )
                retryable = True
                if weights.status == ProviderStatus.ERROR:
                    # 普通 ERROR：仍可拉成分作辅助，但 checkpoint 必 retryable
                    last_error_type = last_error_type or _error_type_from_result(
                        weights
                    )
                    last_error_message = (
                        last_error_message
                        or weights.error_message
                        or weights.degrade_reason
                    )

            current = self._provider.get_index_stocks(
                index_code, current_month_end.isoformat()
            )
            index_attempted += 1
            actual_attempted += 1
            if _record_index_hard_stop(
                current,
                entry,
                index_attempted,
                constituents_status=f"current={current.status.value}",
            ):
                break

            previous = self._provider.get_index_stocks(
                index_code, prev_month_end.isoformat()
            )
            index_attempted += 1
            actual_attempted += 1
            if _record_index_hard_stop(
                previous,
                entry,
                index_attempted,
                constituents_status=(
                    f"current={current.status.value},prev={previous.status.value}"
                ),
            ):
                break

            current_symbols = (
                current.data if current.status == ProviderStatus.OK else None
            )
            prev_symbols = (
                previous.data if previous.status == ProviderStatus.OK else None
            )
            constituents_ok = False
            adds = 0
            removes = 0
            if current_symbols and prev_symbols:
                events = store.diff_index_constituents(prev_symbols, current_symbols)
                entry["events_written"] = store.replace_index_constituent_events(
                    index_code, prev_month_end, current_month_end, events
                )
                adds = sum(1 for _, action in events if action == "add")
                removes = sum(1 for _, action in events if action == "remove")
                entry["adds"] = adds
                entry["removes"] = removes
                constituents_ok = True
            else:
                # 任一端为空即跳过：空列表做 diff 会产出整指数规模的虚假调仓事件
                entry["constituents_status"] = (
                    f"current={current.status.value}({len(current_symbols or [])}),"
                    f"prev={previous.status.value}({len(prev_symbols or [])})"
                )
                if ProviderStatus.ERROR in (current.status, previous.status):
                    retryable = True
                elif not current_symbols or not prev_symbols:
                    # 成分 MISSING/空：本月末数据未齐，宽窗重试
                    retryable = True
            entry["index_attempted"] = index_attempted
            # completed 必须 weights 与成分双端均成功；任一失败 → retryable
            if weights_ok and constituents_ok:
                _write_index_ckpt(
                    index_code=index_code,
                    status="completed",
                    index_attempted=index_attempted,
                    rows_written=int(entry.get("weights_written") or 0),
                    payload_meta={
                        "adds": adds,
                        "removes": removes,
                        "events_written": int(entry.get("events_written") or 0),
                    },
                )
            else:
                if not weights_ok:
                    retryable = True
                _write_index_ckpt(
                    index_code=index_code,
                    status="retryable_failed",
                    index_attempted=index_attempted,
                    rows_written=int(entry.get("weights_written") or 0),
                    err_type=(
                        last_error_type
                        or str(entry.get("constituents_status") or "")[:64]
                        or entry.get("weights_status")
                    ),
                    err_msg=(
                        last_error_message
                        or entry.get("weights_reason")
                        or "成分/权重未取全"
                    ),
                )
            per_index[index_code] = entry

        return {
            "status": "ok" if not retryable else "degraded",
            "current_month_end": current_month_end.isoformat(),
            "prev_month_end": prev_month_end.isoformat(),
            "indexes": per_index,
            "pending_count": pending_indexes,
            "actual_attempted": actual_attempted,
            "attempted": actual_attempted,
            "stop_reason": stop_reason,
            "stop_failure_domain": stop_failure_domain,
            "last_error_type": last_error_type,
            "last_error_message": last_error_message,
            "retryable": retryable,
        }

    # ------------------------------------------------------------------
    # 低频抽查 / 诊断（手动或观测入口调用；不进日常批任务）
    # ------------------------------------------------------------------

    def check_st_status(self, symbols: list[str], trade_date: date) -> dict[str, Any]:
        """ST 状态辅助校验：与名称过滤结论比对（单票串行、低频抽查）。"""
        out: dict[str, Any] = {"trade_date": trade_date.isoformat(), "samples": []}
        for symbol in symbols:
            result = self._provider.get_is_st(
                symbol, trade_date.isoformat(), trade_date.isoformat()
            )
            out["samples"].append(
                {
                    "symbol": symbol,
                    "status": result.status.value,
                    "data": result.data,
                    "name_filter_is_st": self._name_filter_is_st(symbol),
                }
            )
        return out

    def diagnose_industry(self, symbols: list[str], trade_date: date) -> dict[str, Any]:
        """行业三套分类单票诊断：校验本地申万口径缺口（北交所/2021 版新行业）。"""
        out: dict[str, Any] = {"trade_date": trade_date.isoformat(), "samples": []}
        for symbol in symbols:
            result = self._provider.get_industry(symbol, trade_date.isoformat())
            out["samples"].append(
                {
                    "symbol": symbol,
                    "status": result.status.value,
                    "data": result.data,
                }
            )
        return out

    @staticmethod
    def _name_filter_is_st(symbol: str) -> bool | None:
        db = SessionLocal()
        try:
            row = (
                db.execute(
                    text(
                        "SELECT name FROM security_instruments WHERE symbol = :symbol"
                    ),
                    {"symbol": symbol},
                )
                .mappings()
                .first()
            )
        except Exception:
            db.rollback()
            return None
        else:
            if row is None or not row.get("name"):
                return None
            return "ST" in str(row["name"]).upper()
        finally:
            db.close()

    # ------------------------------------------------------------------
    # 公共辅助
    # ------------------------------------------------------------------

    @staticmethod
    def _latest_completed_trade_date() -> date:
        """最近已收盘交易日；优先 daily_bars 实际最大交易日。"""
        db = SessionLocal()
        try:
            row = (
                db.execute(text("SELECT MAX(trade_date) AS d FROM daily_bars"))
                .mappings()
                .first()
            )
            if row is not None:
                parsed = store.to_date(row.get("d"))
                if parsed is not None:
                    return parsed
        except Exception:
            db.rollback()
        finally:
            db.close()
        now = datetime.now(_CST)
        cursor = now.date() if now.hour >= 16 else now.date() - timedelta(days=1)
        while cursor.weekday() >= 5:
            cursor -= timedelta(days=1)
        return cursor

    @staticmethod
    def _previous_month_end(trade_date: date) -> date:
        """上一自然月最后一日（月末成分 diff 基准）。"""
        first_of_month = trade_date.replace(day=1)
        return first_of_month - timedelta(days=1)

    @staticmethod
    def _normalize_codes(payload: Any) -> list[str]:
        """候选/持仓 JSON → 6 位裸代码有序去重列表。"""
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (ValueError, TypeError):
                payload = []
        out: list[str] = []
        seen: set[str] = set()
        for item in payload or []:
            code = str(item).strip().split(".")[0][-6:]
            if len(code) == 6 and code.isdigit() and code not in seen:
                seen.add(code)
                out.append(code)
        return out

    @classmethod
    def _candidate_pool_symbols_priority(
        cls, limit: int = 0
    ) -> tuple[list[str], str, dict[str, Any]]:
        """money_flow 公平候选池（plan §5.6）。

        - 只取包含 ``main_money_flow`` 且成员 enabled 的策略组最新 execution
          candidate snapshot（不混入其它组，避免预算被无消费方组稀释）；
        - 当前持仓优先；随后按组轮转、组内 (trade_date, group_id, symbol)
          稳定哈希排序，预算截断不恒偏向同一批标的；
        - ``limit>0`` 时按公平顺序截断并在**截断后**统计每组 covered
          （评审修订：covered 不得在截断前统计，否则恒等于 requested）；
        - 返回 ``(ordered_symbols, source, stats)``，stats 含 coverage /
          groups_detail / held_symbols / error，供调度摘要与 shadow 覆盖率验收。
        """
        groups: list[dict[str, Any]] = []
        db = SessionLocal()
        try:
            rows = db.execute(
                text(
                    """
                    SELECT s.group_id, s.trade_date, s.candidate_symbols,
                           s.held_symbols
                    FROM strategy_group_candidate_snapshot s
                    JOIN strategy_groups g ON g.id = s.group_id AND g.enabled = TRUE
                    WHERE s.trade_date = (
                        SELECT MAX(trade_date) FROM strategy_group_candidate_snapshot
                    )
                      AND s.group_id IN (
                          SELECT m.group_id FROM strategy_group_members m
                          WHERE m.strategy_code = 'main_money_flow'
                            AND m.enabled = TRUE
                      )
                    """
                )
            ).mappings()
            for row in rows:
                groups.append(
                    {
                        "group_id": int(row.get("group_id") or 0),
                        "trade_date": str(row.get("trade_date") or ""),
                        "candidates": cls._normalize_codes(
                            row.get("candidate_symbols")
                        ),
                        "held": cls._normalize_codes(row.get("held_symbols")),
                    }
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("公平候选池读取失败 | err=%s", exc, exc_info=True)
            return (
                [],
                "strategy_group_candidate_snapshot",
                {
                    "groups": 0,
                    "coverage": [],
                    "error": f"{type(exc).__name__}: {exc}",
                },
            )
        finally:
            db.close()
        if not groups:
            return (
                [],
                "strategy_group_candidate_snapshot",
                {
                    "groups": 0,
                    "coverage": [],
                    # 与读取失败区分：这是“确认无消费组快照”，不是读失败
                    "error": None,
                },
            )

        def _stable_key(g: dict[str, Any], symbol: str) -> str:
            return hashlib.sha256(
                f"{g.get('trade_date')}|{g.get('group_id')}|{symbol}".encode()
            ).hexdigest()

        # 当前持仓优先（跨组并集，组内同样稳定哈希）
        ordered: list[str] = []
        used: set[str] = set()
        held_all: list[str] = []
        held_seen: set[str] = set()
        for g in groups:
            for s in g["held"]:
                if s not in held_seen:
                    held_seen.add(s)
                    held_all.append(s)
        for s in held_all:
            if s not in used:
                used.add(s)
                ordered.append(s)

        per_group = [
            {
                **g,
                # 评审修订：轮转必须读取稳定哈希排序后的组内顺序；否则截断顺序
                # 仍为快照 JSON 原始顺序，字典序偏置实际未消除
                "order": sorted(g["candidates"], key=lambda s: _stable_key(g, s)),
            }
            for g in groups
        ]
        max_len = max((len(g["candidates"]) for g in per_group), default=0)
        # 组轮转：第 i 轮取 group[i % n] 的下一个候选，预算不足时公平覆盖
        for i in range(max_len):
            for g in per_group:
                if i < len(g["order"]):
                    symbol = g["order"][i]
                    if symbol not in used:
                        used.add(symbol)
                        ordered.append(symbol)

        truncated = False
        if limit > 0 and len(ordered) > limit:
            ordered = ordered[:limit]
            truncated = True
        selected_set = set(ordered)
        coverage = [
            {
                "group_id": g["group_id"],
                "requested": len(g["candidates"]),
                # 截断后统计：公平池选中且进入截断后 pool 的候选数
                "covered": sum(1 for s in g["candidates"] if s in selected_set),
            }
            for g in per_group
        ]
        return (
            ordered,
            "strategy_group_candidate_snapshot(main_money_flow)",
            {
                "groups": len(per_group),
                "truncated": truncated,
                "limit": limit,
                "coverage": coverage,
                # 持仓集合（T0 覆盖率验收用，plan §11.2）
                "held_symbols": held_all,
                # 组级镜像覆盖率观测需要各组候选明细（shadow coverage 统计用）
                "groups_detail": [
                    {
                        "group_id": g["group_id"],
                        "candidates": g["candidates"],
                        "covered": sum(1 for s in g["candidates"] if s in selected_set),
                    }
                    for g in per_group
                ],
                "error": None,
            },
        )

    @staticmethod
    def _candidate_pool_symbols() -> tuple[list[str], str]:
        """候选池标的：最近一日策略组候选快照并集。

        返回 ``(symbols, source)``。**刻意不回落全市场**：plan §4.8 禁止全市场逐票
        扫描，候选快照缺失时应当跳过本轮并等待下一次宽窗重试。
        """
        symbols: set[str] = set()
        db = SessionLocal()
        try:
            rows = db.execute(
                text(
                    """
                    SELECT candidate_symbols
                    FROM strategy_group_candidate_snapshot
                    WHERE trade_date = (
                        SELECT MAX(trade_date) FROM strategy_group_candidate_snapshot
                    )
                    """
                )
            ).mappings()
            for row in rows:
                payload = row.get("candidate_symbols")
                if isinstance(payload, str):
                    try:
                        payload = json.loads(payload)
                    except (ValueError, TypeError):
                        payload = []
                for item in payload or []:
                    code = str(item).strip().split(".")[0][-6:]
                    if len(code) == 6 and code.isdigit():
                        symbols.add(code)
        except Exception:
            logger.debug("候选池快照读取失败", exc_info=True)
        finally:
            db.close()
        return sorted(symbols), "strategy_group_candidate_snapshot"


# ---------------------------------------------------------------------------
# 宽窗重试调度器（plan §4.2：19:30 首跑，每 30 分钟重试，次日 08:30 截止）
# ---------------------------------------------------------------------------

_mirror_state: dict[str, Any] = {"status": "idle", "last_summary": None}
_mirror_state_lock = threading.Lock()
# 夜间调度与手动补跑共享：禁止并发跑两份镜像（双倍写入 + 双倍预算消耗）
MIRROR_RUN_LOCK = threading.Lock()


def get_mirror_state() -> dict[str, Any]:
    with _mirror_state_lock:
        return dict(_mirror_state)


def _update_mirror_state(**kwargs: Any) -> None:
    with _mirror_state_lock:
        _mirror_state.update(kwargs)


class StockDBMcpMirrorScheduler:
    """盘后镜像宽窗调度：跨越 MCP 小时级中断，靠重试而非降低角色定位。"""

    def __init__(self, service: StockDBMcpMirrorService | None = None) -> None:
        self._service = service or StockDBMcpMirrorService()
        self._stop_event = Event()
        self._thread: Thread | None = None
        # 以"业务夜"（19:30 起，跨零点归属前一日）为完成标记
        self._session_done: str = ""
        self._last_attempt_at: datetime | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = Thread(
            target=self._run_loop, name="stockdb-mcp-mirror-scheduler", daemon=True
        )
        self._thread.start()
        logger.info("StockDB MCP 镜像调度器已启动")

    def shutdown(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None
        logger.info("StockDB MCP 镜像调度器已关闭")

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._tick()
            except Exception:
                logger.exception("StockDB MCP 镜像调度器 tick 异常")
            self._stop_event.wait(_POLL_INTERVAL_SECONDS)

    def _tick(self, now: datetime | None = None) -> None:
        current = now or datetime.now(_CST)
        session_key = self._session_key(current)
        if session_key is None or self._session_done == session_key:
            return
        if self._last_attempt_at is not None:
            elapsed_minutes = (current - self._last_attempt_at).total_seconds() / 60.0
            if elapsed_minutes < settings.stockdb_mcp_mirror_retry_interval_minutes:
                return

        self._last_attempt_at = current
        _update_mirror_state(status="running", session=session_key)
        if not MIRROR_RUN_LOCK.acquire(blocking=False):
            _update_mirror_state(status="idle", skipped="手动补跑占用中")
            return
        try:
            summary = self._service.run_daily_mirror()
        finally:
            MIRROR_RUN_LOCK.release()
        _update_mirror_state(
            status="idle",
            session=session_key,
            last_summary=summary,
            last_run_at=current.isoformat(timespec="seconds"),
        )
        self._persist_summary(session_key, summary)

        if summary.get("skipped"):
            self._session_done = session_key
            return
        if summary.get("retryable_steps"):
            logger.warning(
                "MCP 镜像存在可重试步骤，保留宽窗重试 | session=%s steps=%s",
                session_key,
                summary["retryable_steps"],
            )
            return
        self._session_done = session_key

    @staticmethod
    def _session_key(current: datetime) -> str | None:
        """当前时刻所属的镜像业务夜（YYYY-MM-DD），窗口外返回 None。"""
        return mirror_session_key(current)

    @staticmethod
    def _persist_summary(session_key: str, summary: dict[str, Any]) -> None:
        try:
            from app.services.data.cache import get_market_cache

            get_market_cache().put_static(
                f"stockdb_mcp_mirror_summary:{session_key}", summary
            )
        except Exception:
            logger.debug("MCP 镜像摘要持久化失败", exc_info=True)


_SCHEDULER: StockDBMcpMirrorScheduler | None = None
_SCHEDULER_LOCK = threading.Lock()


def start_stockdb_mcp_mirror_scheduler() -> None:
    global _SCHEDULER
    if not settings.stockdb_mcp_enabled:
        logger.info("StockDB MCP 镜像调度器未启用 (stockdb_mcp_enabled=false)")
        return
    with _SCHEDULER_LOCK:
        if _SCHEDULER is None:
            _SCHEDULER = StockDBMcpMirrorScheduler()
        _SCHEDULER.start()


def shutdown_stockdb_mcp_mirror_scheduler() -> None:
    global _SCHEDULER
    with _SCHEDULER_LOCK:
        if _SCHEDULER is not None:
            _SCHEDULER.shutdown()
            _SCHEDULER = None


def get_stockdb_mcp_mirror_scheduler() -> StockDBMcpMirrorScheduler | None:
    with _SCHEDULER_LOCK:
        return _SCHEDULER
