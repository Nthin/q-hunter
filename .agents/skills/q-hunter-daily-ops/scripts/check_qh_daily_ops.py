#!/usr/bin/env python3

from __future__ import annotations

import argparse
import inspect
import json
import subprocess
import sys
from pathlib import Path
from typing import Any


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="检查 q-hunter qh 日常运维状态")
    parser.add_argument("--timeout", type=int, default=12, help="远端 HTTP 超时秒数")
    parser.add_argument(
        "--session-id", type=int, default=None, help="指定检查的模拟盘会话 ID"
    )
    return parser.parse_args()


def parse_iso(value):
    from datetime import datetime

    if not isinstance(value, str) or not value:
        return None
    # qh 宿主的 Python 3.8 不直接接受 ISO 时间的 Z 后缀。
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def assess_daily_worker_execution(worker: dict, session_id, bar_runtime: dict) -> dict:
    """只使用选定会话的持久完成任务；调度器最后一次可能属于另一会话。"""
    import math
    from datetime import date

    profile = worker.get("execute_daily") or {}
    trade_date = profile.get("trade_date")
    started_at = profile.get("started_at")
    finished_at = profile.get("finished_at")
    seconds = profile.get("total_seconds")
    result = {"status": "unknown", "slow": None, "threshold_seconds": 1800}
    if session_id is None or profile.get("session_id") != session_id:
        return result

    try:
        date.fromisoformat(trade_date)
    except (TypeError, ValueError):
        return result
    start, finish = parse_iso(started_at), parse_iso(finished_at)
    if not (start and finish and start.tzinfo and finish.tzinfo and start <= finish):
        return result
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
        return result
    result.update(
        status="completed",
        source="session.input_manifest.daily_perf",
        session_id=session_id,
        trade_date=trade_date,
        started_at=started_at,
        finished_at=finished_at,
        seconds=seconds,
        slow=seconds > result["threshold_seconds"],
    )

    calls = profile.get("calls") or {}
    counters = profile.get("counters") or {}
    wall = next(
        (
            step.get("seconds")
            for step in (profile.get("steps_desc") or [])
            if step.get("name") == "preload.daily_bars_fetch"
        ),
        None,
    )
    requested = counters.get("daily_bars_preload_requested")
    workers = counters.get("daily_bars_fetch_workers")
    prefix = "daily_bars_batch."
    observed = (calls.get(prefix + "symbol") or {}).get("count")
    queued = (calls.get(prefix + "queue_wait") or {}).get("count")
    status = "unknown"
    if wall is None and requested == 0:
        status = "not_applicable"
    elif wall is not None and type(requested) is int and requested > 0:
        if type(workers) is int and workers > 0 and observed == queued == requested:
            status = "complete"
        elif observed is not None or queued is not None:
            status = "partial"
    matched_runtime = (
        bar_runtime.get("trade_date") == trade_date
        and bar_runtime.get("run_started_at") == started_at
    )

    def call_count(name):
        return (calls.get(prefix + name) or {}).get(
            "count", 0 if status == "complete" else None
        )

    result["daily_bars_fetch"] = {
        "wall_seconds": wall,
        "worker_observation": status,
        "requested": requested,
        "workers": workers,
        "observed_symbols": observed,
        "sina_sdk_attempts": call_count("akshare_attempt.stock_zh_a_daily"),
        "gm_range_calls": call_count("daily_bars_gm"),
        "stockdb_range_calls": call_count("daily_bars_stockdb_range"),
        "stockdb_section_seconds": next(
            (
                step.get("seconds")
                for step in (profile.get("steps_desc") or [])
                if step.get("name") == "preload.daily_bars_stockdb_today"
            ),
            None,
        ),
        "stockdb_section_check": bar_runtime.get("stockdb_section_check")
        if matched_runtime
        else None,
        "stockdb_section_status": bar_runtime.get("stockdb_section_status")
        if matched_runtime
        else None,
        "stockdb_today_rows": counters.get("daily_bars_stockdb_today_rows"),
        "closing_prefix": counters.get("daily_bars_closing_prefix"),
        "closing_prefix_after_sina": counters.get(
            "daily_bars_closing_prefix_after_sina"
        ),
        "calls_prefix": prefix,
    }
    return result


def assess_today_execution(worker, session, now_cst, phase, candidate_date):
    """完成归属看会话落库；调度线程会反复空转，不能覆盖已经完成的任务。"""
    day = now_cst.date().isoformat()
    completed = worker.get("completed_execution") or {}
    scheduler = worker.get("scheduler_profile") or {}
    sid = session.get("id")
    active = sid is not None and session.get("status") == "active"
    known_trade_day = candidate_date == day or phase in (
        "intraday_active",
        "daily_execute_window",
        "standby_market_closed",
    )
    if not active:
        state = "not_applicable"
    elif (
        completed.get("status") == "completed"
        and completed.get("session_id") == sid
        and completed.get("trade_date") == day
    ):
        state = "completed"
    elif phase == "standby_non_trading_day" and candidate_date != day:
        state = "not_applicable"
    elif scheduler.get("session_id") == sid and scheduler.get("trade_date") == day:
        state = "returned_unverified"
    elif worker.get("worker_running") is True:
        started = parse_iso(worker.get("last_started_at"))
        today = (
            started
            and started.tzinfo
            and started.astimezone(now_cst.tzinfo).date() == now_cst.date()
        )
        state = "running" if today else "unknown"
    elif not known_trade_day or worker.get("worker_running") is not False:
        state = "unknown"
    elif now_cst.hour * 60 + now_cst.minute >= 15 * 60 + 45:
        state = "overdue"
    else:
        state = "not_started"
    return {
        "trade_date": day,
        "session_id": sid,
        "state": state,
        "report_ready": state == "completed",
        "slow": completed.get("slow") if state == "completed" else None,
    }


def assess_llm_call_failures(events, enabled, tz):
    """累计超线与未恢复的认证失败分开判断，不拿评分冻结时间冒充 HTTP 响应。"""

    def timestamp(value):
        stamp = parse_iso(value)
        return stamp.astimezone(tz) if stamp and stamp.tzinfo else None

    total = events.get("total_events")
    methods = events.get("score_method_counts")
    failed = (
        methods.get("llm_call_failed_keyword", 0) if isinstance(methods, dict) else None
    )
    sample = type(total) is int and type(failed) is int and 0 <= failed <= total
    exceeded = total >= 100 and failed * 10 > total if sample else None
    failures = events.get("llm_call_failures") or {}
    last_failed = timestamp(failures.get("last_failed_scored_at"))
    later = failures.get("success_events_after")
    auth = events.get("llm_auth") or {}
    rejected = timestamp(auth.get("last_rejected_at"))
    success = timestamp(auth.get("last_success_at"))
    has_401 = bool(
        auth.get("last_rejected_at")
        or auth.get("rejected_events")
        or auth.get("skipped_events")
    )
    auth_pending = has_401 and not (
        rejected
        and success
        and success > rejected
        and auth.get("success_after_rejection") is True
    )
    if auth_pending:
        state = "auth_pending"
    elif exceeded:
        recovered = (
            enabled is True
            and last_failed
            and success
            and success > last_failed
            and type(later) is int
            and 0 < later <= total - failed
        )
        state = "recovered" if recovered else "unresolved"
    elif not sample:
        state = "unknown"
    elif not total:
        state = "no_sample"
    else:
        state = "within_threshold"
    return {
        "state": state,
        "threshold_exceeded": exceeded,
        "failed_events": failed,
        "total_events": total,
        "last_failed_scored_at": last_failed.isoformat() if last_failed else None,
        "success_events_after": later,
        "last_success_at": success.isoformat() if success else None,
        "last_rejected_at": rejected.isoformat() if rejected else None,
    }


def assess_minute_bars_cache(stats: dict, perf: dict, *, active: bool) -> dict:
    verdicts = []
    if active and (not stats or not perf):
        verdicts.append(
            "unknown: 缺缓存/分阶段回显，先核对是否已有完成周期及部署版本，不推断缓存故障"
        )
    elif stats:
        cross = stats.get("cross_instance_hits")
        if isinstance(cross, int) and cross > 0:
            verdicts.append(f"pass: 已记录 {cross} 次读取其他 provider 实例写入的缓存")
        else:
            verdicts.append(
                "observe: 尚无直接跨实例命中证据；结合相同标的/时间桶重复请求核验，不按零命中判失效"
            )
    return {
        "scope": "上一完成盘中周期；计数从 stats_since 累积，不是全天独立请求数",
        "stats": stats,
        "intraday_perf_digest": {
            "steps": [s for s in (perf.get("steps") or []) if isinstance(s, dict)],
            "calls": {
                k: v
                for k, v in (perf.get("calls") or {}).items()
                if k.startswith(("loop.", "warmup."))
            },
            "counters": perf.get("counters"),
        }
        if perf
        else None,
        "verdicts": verdicts,
        "miss_ratio_baseline": "无固定基线；候选轮换、频率、失败重试和统计窗口必须一致",
    }


def assess_tick_prefetch(
    stats: dict,
    manifest: dict,
    *,
    interval: int = 60,
    overrun: float = 1.2,
    expected: bool = True,
    cycle_evidence: dict | None = None,
) -> dict:
    """调用、数据、预算、负载四维独立判断；未知不能压成健康零值。"""
    import math

    def number(value):
        try:
            return (
                float(value)
                if value is not None and math.isfinite(float(value))
                else None
            )
        except (TypeError, ValueError):
            return None

    calls = number(stats.get("prefetch_calls"))
    symbols = number(stats.get("prefetch_symbols"))
    hits = number(stats.get("prefetch_hits"))
    outcomes = stats.get("outcome_counts")
    disabled = "tick_data" in (manifest.get("disabled_data_lanes") or [])
    verdicts = []
    invocation = "unknown"
    if disabled or not expected:
        invocation = "disabled" if disabled else "not_applicable"
        verdicts.append(
            "observe: tick 通道被降载禁用，当前策略能力受限"
            if disabled
            else "not_applicable: 未启用 tick 策略"
        )
    elif ((manifest.get("intraday_perf") or {}).get("counters") or {}).get(
        "tick_prefetch_failed"
    ):
        invocation = "failed"
        verdicts.append("must_handle: 逐笔预取启动或执行失败，不能以调用计数认定成功")
    elif calls is None:
        verdicts.append("unknown: 缺 prefetch_calls，不能判定调用已生效")
    elif manifest.get("candidate_count_after_budget") == 0 and (
        calls == 0 or symbols == 0
    ):
        invocation = "no_targets"
        verdicts.append(
            "not_applicable: 本周期没有候选目标，无需预取；负载状态仍独立判断"
        )
    elif calls == 0:
        invocation = "not_called"
        verdicts.append("must_handle: 预取未调用，核对本周期是否有目标标的及调用点异常")
    else:
        invocation = "executed"

    usable = None
    if isinstance(outcomes, dict):
        fresh, cached = (
            number(outcomes.get("fresh", 0)),
            number(outcomes.get("cache", 0)),
        )
        if fresh is not None and cached is not None:
            usable = fresh + cached
    data_status = "unknown"
    if disabled or not expected or invocation == "no_targets":
        data_status = "not_applicable"
    elif (usable is not None and usable > 0) or (hits is not None and hits > 0):
        failed = sum(
            number(v) or 0
            for k, v in (outcomes or {}).items()
            if k not in {"fresh", "cache"}
        )
        data_status = "partial" if failed > 0 else "available"
        if failed > 0:
            verdicts.append(
                "observe: tick 存在有效数据但也有缺失/跳过，按 outcome 和策略覆盖分开核对"
            )
    elif symbols is not None and symbols > 0 and (usable == 0 or hits == 0):
        data_status = "unavailable"
        verdicts.append(
            "observe: 预取已尝试但没有有效 tick 数据；负缓存/源熔断不等于成功命中"
        )
    else:
        verdicts.append("unknown: 缺有效 tick 结果证据，不能仅凭调用计数判通过")

    budget = number(stats.get("budget_seconds"))
    elapsed = number(stats.get("fetch_elapsed_seconds"))
    budget_status = "unknown"
    if (
        budget is not None
        and budget > 0
        and elapsed is not None
        and isinstance(outcomes, dict)
    ):
        exhausted = sum(
            number(outcomes.get(k, 0)) or 0
            for k in ("budget_exhausted", "day_budget_exhausted", "prefetch_skipped")
        )
        budget_status = "exhausted" if exhausted > 0 or elapsed >= budget else "within"
        if budget_status == "exhausted":
            verdicts.append(
                "observe: tick 预算耗尽或预取收手；需区分预取与评估阶段，不能直接归因于预取挤压"
            )
    else:
        verdicts.append("unknown: 预算/实际耗时/outcome 回显不完整")

    # 不嵌套在预取分支：禁用、未调用、缺字段均不能屏蔽调度 partial。
    load_keys = ("partial_evaluation", "load_shed_applied", "intraday_load_state")
    load_status = "complete" if all(k in manifest for k in load_keys) else "unknown"
    partial = manifest.get("partial_evaluation")
    reason = manifest.get("partial_evaluation_reason")
    shed = manifest.get("load_shed_applied") or manifest.get("intraday_load_state") in {
        "open",
        "half_open",
    }
    evidence = cycle_evidence or {}
    if partial is True and reason == "deadline_reserved_for_orders" and not shed:
        load_status = "order_reserve_partial"
        held = evidence.get("missing_held_symbols")
        if held:
            load_status = "degraded"
            verdicts.append(f"must_handle: 委托预留周期持仓未评估 {held}")
        else:
            verdicts.append(
                "observe: 为委托预留而未评全；"
                + (
                    "持仓已核实，待核下一充足周期"
                    if held == []
                    else "持仓评估证据不足，恢复未知"
                )
            )
    elif partial or shed:
        load_status = "degraded"
        verdicts.append(
            "must_handle: 本周期降载/评估不完整，reason="
            + str(
                (reason or "unknown")
                if partial
                else manifest.get("intraday_load_reason")
            )
        )
    elif load_status == "unknown":
        verdicts.append("unknown: 缺负载/评估完整性回显")
    ratio = number(manifest.get("deadline_ratio"))
    if ratio is not None and ratio > overrun:
        load_status = "degraded"
        verdicts.append(f"must_handle: deadline_ratio={ratio:.3f} 超 overrun={overrun}")
    duration = number(manifest.get("cycle_duration_seconds"))
    worker = manifest.get("worker_profile") or {}
    occupied = number(worker.get("duration_seconds"))
    if worker.get("busy_slots") or (occupied is not None and occupied > interval):
        load_status = "degraded"
        verdicts.append(
            f"must_handle: 盘中线程占用 {occupied}s，业务计时 {duration}s，调度忙跳 {worker.get('busy_slots')}"
        )
    elif "worker_profile" in manifest and occupied is None:
        verdicts.append("unknown: 未匹配同一轮提交后的线程耗时，不判没有漏调")
    if (
        duration is not None
        and duration > interval
        and load_status == "order_reserve_partial"
    ):
        load_status = "degraded"
        verdicts.append("must_handle: 已启用委托预留但周期实际超出调度间隔")
    if duration is not None and duration >= 0.85 * interval:
        verdicts.append(
            "observe: 周期耗时偏高；0.85×interval 仅观察线，不是负载守卫实际熔断条件"
        )
    if cycle_evidence is not None:
        if evidence.get("status") != "observed":
            verdicts.append("unknown: 同轮实评与落库未核实，不判评估完整")
        elif not partial and evidence.get("evaluation_status") not in {
            "complete",
            "no_targets",
        }:
            verdicts.append(
                f"observe: 运行池实评 {evidence['evaluated_count']}/{evidence['target_count']}，"
                f"确认停牌 {evidence['suspended_symbols']}；没有截止截断也不等于已评全"
            )
    actual = evidence.get("tick_inputs")
    if (
        expected
        and actual
        and evidence.get("evaluated_count")
        and not actual["available"]
    ):
        verdicts.append(
            f"observe: 实评 {evidence['evaluated_count']} 只，未查见可用逐笔；"
            f"确认不可用 {actual['unavailable']}、未知 {actual['unknown']}；单看预取命中不能代表已交付"
        )
    if (
        invocation == "executed"
        and data_status == "available"
        and budget_status == "within"
        and load_status == "complete"
        and not verdicts
    ):
        verdicts.append(
            "pass: 本周期调用、有效数据、预算及评估完整性均有证据；不代表全天或收益验收"
        )
    return {
        "scope": "上一完成盘中周期，不代表当前/全天；以 cycle_id 和 manifest 时点定位",
        "cycle_id": manifest.get("cycle_id") or stats.get("cycle_id"),
        "invocation": invocation,
        "data_availability": data_status,
        "budget_status": budget_status,
        "load_status": load_status,
        "prefetch_calls": calls,
        "prefetch_symbols": symbols,
        "prefetch_hits": hits,
        "prefetch_elapsed_seconds": stats.get("prefetch_elapsed_seconds"),
        "outcome_counts": outcomes,
        "usable_outcomes": usable,
        "budget_seconds": budget,
        "fetch_elapsed_seconds": elapsed,
        "cycle_duration_seconds": duration,
        "worker_profile": worker or None,
        "interval_seconds": interval,
        "deadline_ratio": ratio,
        "overrun_ratio_threshold": overrun,
        "tick_lane_disabled": disabled if "disabled_data_lanes" in manifest else None,
        **{
            k: manifest.get(k)
            for k in (
                "candidate_count_before_budget",
                "candidate_count_after_budget",
                "candidate_budget",
                "next_candidate_budget",
                "intraday_load_state",
                "intraday_load_reason",
                "partial_evaluation",
                "partial_evaluation_reason",
                "load_shed_applied",
                "ewma_duration_seconds",
            )
        },
        **{
            k: stats.get(k)
            for k in (
                "fetch_attempts",
                "rr_advanced_on_shrink",
                "rr_pass_id",
                "rr_registered",
                "rr_deferred",
                "remote_fetches",
                "remote_fetches_semantics",
                "http_requests",
                "http_requests_observed",
                "http_request_unknown_attempts",
                "provider_error_counts",
                "day_remote_fetches",
                "max_fetches_per_day",
            )
        },
        "verdicts": verdicts,
    }


def assess_source_error_history(snapshot: dict, manifest: dict) -> dict:
    """last_errors保留历史值，累计错误计数也不证明本周期或当前仍失败。"""
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    errors = snapshot.get("last_errors")
    counters = snapshot.get("counters")
    http_errors = (
        sum(
            value.get("http_error", 0)
            for value in counters.values()
            if isinstance(value, dict) and isinstance(value.get("http_error", 0), int)
        )
        if isinstance(counters, dict)
        else None
    )
    reset_seen = (
        any(
            any(
                token in str(message)
                for token in ("RemoteDisconnected", "ConnectionReset", "RST")
            )
            for message in errors.values()
        )
        if isinstance(errors, dict)
        else None
    )
    observations = []
    completed_at = manifest.get("last_intraday_tick_completed_at")
    if reset_seen or http_errors:
        observations.append(
            f"东财历史错误快照（周期完成于 {completed_at or '未知'}）："
            f"连接重置记录={reset_seen}，累计http_error={http_errors}；"
            "last_errors/累计计数不能证明当前持续故障，须结合对应周期有效数据、HTTP结果及原始时点；不自动开关数据源"
        )
    return {
        "scope": "cumulative_error_history_in_last_completed_cycle",
        "cycle_completed_at": completed_at,
        "connection_reset_recorded": reset_seen,
        "http_error_count_recorded": http_errors,
        "current_failure_proven": False,
        "must_handle": [],
        "observations": observations,
    }


def assess_tick_freshness_and_upstream(stats: dict, eastmoney_snapshot: dict) -> dict:
    """区分当轮远程过期比与含正缓存有效数；进程级 last_upstream_failure_at 不否决当前周期恢复。"""
    stats = stats if isinstance(stats, dict) else {}
    eastmoney_snapshot = (
        eastmoney_snapshot if isinstance(eastmoney_snapshot, dict) else {}
    )
    outcomes = stats.get("outcome_counts")
    has_outcomes = isinstance(outcomes, dict)
    fresh = int(outcomes.get("fresh") or 0) if has_outcomes else None
    cached = int(outcomes.get("cache") or 0) if has_outcomes else None
    stale = int(outcomes.get("stale_rejected") or 0) if has_outcomes else None
    negative_cached = int(outcomes.get("negative_cache") or 0) if has_outcomes else None
    usable = (fresh + cached) if (fresh is not None and cached is not None) else None
    remote_checked = (
        (fresh + stale) if (fresh is not None and stale is not None) else None
    )
    effective_base = (
        (usable + stale) if (usable is not None and stale is not None) else None
    )
    remote_stale_ratio = (
        round(stale / remote_checked, 4)
        if remote_checked and remote_checked > 0
        else None
    )
    effective_stale_ratio = (
        round(stale / effective_base, 4)
        if effective_base and effective_base > 0
        else None
    )

    try:
        cooldown_remaining = float(
            stats.get("source_cooldown_remaining_seconds") or 0.0
        )
    except (TypeError, ValueError):
        cooldown_remaining = 0.0
    tick_breaker = ((eastmoney_snapshot.get("breakers") or {}).get("tick")) or {}
    breaker_open = tick_breaker.get("open") is True
    provider_errors = (
        stats.get("provider_error_counts")
        if isinstance(stats.get("provider_error_counts"), dict)
        else None
    )
    cycle_upstream_errors = (
        sum(
            int(v or 0) for v in provider_errors.values() if isinstance(v, (int, float))
        )
        if provider_errors is not None
        else None
    )
    last_failure_at = stats.get("last_upstream_failure_at")

    high_stale = bool(
        stale is not None
        and effective_stale_ratio is not None
        and (
            effective_stale_ratio > 0.5
            or (
                remote_stale_ratio is not None
                and remote_stale_ratio > 0.5
                and (remote_checked or 0) >= 5
            )
        )
    )

    if not stats or not has_outcomes:
        cycle_status = "unknown"
        recovered = None
    elif cooldown_remaining > 0 or breaker_open:
        cycle_status = "cooling_down"
        recovered = False
    elif usable is not None and usable > 0:
        cycle_status = (
            "available"
            if (cycle_upstream_errors == 0 and not high_stale)
            else "partial_available"
        )
        recovered = True
    else:
        cycle_status = "no_usable_data"
        recovered = False

    observations = []
    if high_stale:
        observations.append(
            f"tick 本轮新拉取过期拒绝 {stale}/{remote_checked}（{remote_stale_ratio:.1%}），"
            f"计入正缓存后过期比 {effective_stale_ratio:.1%}（本周期有效结果 {usable}：fresh={fresh}, cache={cached}）；"
            "东财快照分片滞后已由 15 分钟门禁隔离为 MISSING_DATA，不升级 must_handle、不自动开关数据源"
        )

    return {
        "scope": "last_completed_intraday_cycle",
        "cycle_id": stats.get("cycle_id"),
        "cycle_status": cycle_status,
        "usable_data_recovered_in_cycle": recovered,
        "fresh": fresh,
        "cache": cached,
        "usable_outcomes": usable,
        "stale_rejected": stale,
        "negative_cache": negative_cached,
        "remote_freshness_checked": remote_checked,
        "remote_stale_ratio": remote_stale_ratio,
        "effective_stale_ratio_with_cache": effective_stale_ratio,
        "source_cooldown_active": cooldown_remaining > 0,
        "source_cooldown_remaining_seconds": round(cooldown_remaining, 1),
        "tick_breaker_open": breaker_open,
        "cycle_upstream_error_count": cycle_upstream_errors,
        "last_upstream_failure_at": last_failure_at,
        "last_upstream_failure_blocks_recovery": False,
        "last_upstream_failure_semantics": (
            "进程单例跨周期保留的最近一次单票或域异常时间戳，begin_cycle 不清零；"
            "不能据此判定当前周期仍在失败或否决恢复，须以本周期冷却/熔断、provider_error_counts 和 usable_outcomes 为准"
        ),
        "must_handle": [],
        "observations": observations,
    }


def assess_quote_price_fields(stats: dict, manifest: dict) -> dict:
    """停牌需逐标的源端状态证明；旧计数/未知原因不能被正常排除。"""
    missing = stats.get("quote_price_fields_missing")
    details = stats.get("quote_price_fields_missing_details")
    details = details if isinstance(details, list) else []
    suspended = sum(
        1
        for row in details
        if isinstance(row, dict)
        and row.get("trading_status") == "suspended"
        and row.get("reason") == "suspended"
    )
    unknown = (
        max(0, missing - min(missing, suspended)) if isinstance(missing, int) else None
    )
    completed = manifest.get("last_intraday_tick_completed_at")
    risks = []
    if unknown:
        risks.append(
            f"上一完成周期（{completed or '时点未知'}）{unknown} 个标的缺必需报价字段且未确认停牌；"
            "已拒绝伪造OHLC，查看逐标的来源/状态；独立期限退出接线不变"
        )
    return {
        "scope": "last_completed_intraday_cycle_not_current_or_daily_total",
        "cycle_completed_at": completed,
        "missing": missing,
        "confirmed_suspended": min(missing, suspended)
        if isinstance(missing, int)
        else None,
        "unexplained_missing": unknown,
        "details": details,
        "status": "missing"
        if unknown
        else "normal_exclusion"
        if suspended
        else "unknown"
        if missing is None
        else "ok",
        "must_handle": risks,
    }


def assess_completed_manifest(raw, session_id, worker_profile=None):
    """API 与数据库共用同一完成时点选择规则。旧版仅允许未被下一轮覆盖的快照。"""
    from datetime import datetime, timedelta, timezone

    saved = raw.get("completed_intraday_cycle")
    end = raw.get("last_intraday_tick_completed_at")
    latest = raw.get("last_intraday_tick_started_at")
    coord = (raw.get("tick_data_coordinator") or {}).get("cycle_id")
    if raw.get("last_intraday_tick_error_type") or raw.get("last_intraday_tick_error"):
        return {}
    if saved is not None:
        if not isinstance(saved, dict) or saved.get("completed_at") != end:
            return {}
        cycle, start = saved.get("cycle_id"), saved.get("started_at")
        load = saved.get("load")
        if (coord and cycle != coord) or not isinstance(load, dict) or not load:
            return {}
        view = {
            **raw,
            **load,
            "runtime_candidate_count": load.get("candidate_count_after_budget"),
            "disabled_data_lanes": saved.get("disabled_lanes_at_start"),
        }
    else:
        cycle, start, view = coord, latest, raw
    if not isinstance(cycle, str) or not cycle.startswith(f"{session_id}:"):
        return {}
    try:
        stamp = datetime.strptime(cycle.split(":", 1)[1], "%Y-%m-%d:%H%M").replace(
            tzinfo=timezone(timedelta(hours=8))
        )
        began = datetime.fromisoformat(start)
        finished = datetime.fromisoformat(end)
        in_flight = datetime.fromisoformat(latest) > finished
        if not (0 <= (began - stamp).total_seconds() < 120 and began <= finished):
            return {}
        if latest != start and not in_flight:
            return {}
    except (TypeError, ValueError):
        return {}
    if str(view.get("partial_evaluation_reason")).startswith("exception:"):
        return {}
    if worker_profile is not None:
        worker = (worker_profile.get("sessions") or {}).get(str(session_id)) or {}
        if worker.get("cycle_id") == cycle and worker.get("completed_at") == end:
            view = {
                **view,
                "worker_profile": worker,
                "next_candidate_budget": worker.get("next_candidate_budget"),
            }
        else:
            view = {**view, "worker_profile": None}
    return {
        **view,
        "last_intraday_tick_started_at": start,
        "cycle_id": cycle,
        "decision_time": stamp.isoformat(),
        "in_flight_started_at": latest if in_flight else None,
    }


def assess_cycle_inputs(manifest, probe):
    """只联结同一次提交的 manifest 和同一会话/分钟的实际策略决策。"""
    from collections import Counter

    cycle = manifest.get("cycle_id")
    completed = manifest.get("last_intraday_tick_completed_at")
    if not (
        cycle
        and completed
        and probe
        and probe.get("id") == cycle
        and probe.get("completed_at") == completed
        and probe.get("started_at") == manifest.get("last_intraday_tick_started_at")
        and isinstance(probe.get("rows"), list)
    ):
        return {"status": "unknown", "reason": "无匹配的已完成周期", "cycle_id": cycle}
    written, ann, turnover = set(), Counter(), Counter()
    tick_inputs = Counter(available=0, unavailable=0, unknown=0)

    def count_tick(value):
        key = (
            "available"
            if value is True
            else "unavailable"
            if value is False
            else "unknown"
        )
        tick_inputs[key] += 1

    rows = probe["rows"]
    for r in rows:
        q = r.get("quality") or {}
        if q:
            written.add(r["symbol"])
            count_tick((r.get("tick") or {}).get("available"))
        a = q.get("announcement_coverage") or {}
        if a.get("confirmed") is True and isinstance(a.get("event_count"), int):
            ann["confirmed_empty" if a["event_count"] == 0 else "confirmed_events"] += 1
        else:
            ann["uncovered" if a.get("confirmed") is False else "unknown"] += 1
        price = q.get("quote_price_contract") or {}
        source = (price.get("field_sources") or {}).get("turnover_rate")
        turnover[source or ("missing" if price else "unknown")] += 1
    d = manifest.get("dragon_tiger_runtime") or {}
    prov = d.get("provenance") or {}
    audit = prov.get("single_day_audit")
    slot = manifest.get("entry_slot") or {}
    stored = manifest.get("decision_rows_written")
    dedup = manifest.get("decision_rows_deduped")
    progress = manifest.get("candidate_progress") or {}
    n = progress.get("evaluated")
    target = manifest.get("candidate_count_after_budget")
    # 内容相同的非交易决策被跳过，不会在这一分钟多出一行。
    skipped = progress.get("deduped_tick_available", {} if dedup == 0 else None)
    counted = (
        all(type(i) is int and i >= 0 for i in (stored, dedup, n, target))
        and len(rows) == len(written) == stored
        and n == stored + dedup <= target
        and not progress.get("flush_failed")
        and type(progress.get("budget_at_start")) is int
        and progress["budget_at_start"] == manifest.get("candidate_budget")
        and type(manifest.get("partial_evaluation")) is bool
        and (
            skipped is None
            or (
                isinstance(skipped, dict)
                and len(skipped) == dedup
                and len(written.union(skipped)) == n
            )
        )
    )
    evaluated = None
    if counted:
        if skipped is None:
            # 旧版只有去重数量，没有可核对的逐票输入和持仓覆盖。
            tick_inputs["unknown"] += dedup
        else:
            evaluated = written.union(skipped)
            for available in skipped.values():
                count_tick(available)
    held = progress.get("held_symbols_at_start")
    if held is None and slot.get("query_ok") and probe.get("holdings_stable"):
        held = slot.get("positions")
    if not isinstance(held, list) or len(held) != progress.get("held_at_start"):
        held = None
    bars = manifest.get("intraday_bars_stats") or {}
    suspended = sorted(
        {
            row["symbol"]
            for row in bars.get("quote_price_fields_missing_details") or []
            if row.get("symbol")
            and row.get("trading_status") == row.get("reason") == "suspended"
        }
    )
    if not counted:
        evaluation_status = "unknown"
    elif not target:
        evaluation_status = "no_targets"
    elif manifest.get("partial_evaluation"):
        evaluation_status = "partial"
    elif n == target:
        evaluation_status = "complete"
    elif n + len(suspended) == target:
        evaluation_status = "suspended_exclusions"
    else:
        evaluation_status = "not_fully_evaluated"
    return {
        "status": "observed" if counted else "incomplete",
        "cycle_id": cycle,
        "started_at": manifest.get("last_intraday_tick_started_at"),
        "completed_at": completed,
        "in_flight_started_at": manifest.get("in_flight_started_at"),
        "config_generation_id": (manifest.get("completed_intraday_cycle") or {}).get(
            "config_generation_id",
            (manifest.get("config_generation") or {}).get("generation_id"),
        ),
        "budget_at_start": progress.get("budget_at_start"),
        "candidate_count_before_budget": manifest.get("candidate_count_before_budget"),
        "target_count": target,
        "evaluated_count": n,
        "evaluation_status": evaluation_status,
        "suspended_symbols": suspended,
        "partial_evaluation": manifest.get("partial_evaluation"),
        "partial_evaluation_reason": manifest.get("partial_evaluation_reason"),
        "next_candidate_budget": manifest.get("next_candidate_budget"),
        "decision_rows_written": stored,
        "decision_rows_deduped": dedup,
        "decision_rows": len(rows),
        "evaluated_symbols": sorted(evaluated) if evaluated is not None else None,
        "missing_held_symbols": sorted(set(held) - evaluated)
        if held is not None and evaluated is not None
        else None,
        "nonheld_decision_rows": len(written.difference(held))
        if counted and held is not None
        else None,
        "tick_inputs": dict(tick_inputs) if counted else None,
        "candidate_progress": manifest.get("candidate_progress"),
        "announcement_counts": dict(ann) if counted else None,
        "turnover_field_sources": dict(turnover) if counted else None,
        "turnover_missing_in_frames": bars.get("turnover_missing"),
        "t1_fallback_legacy": bars.get("turnover_t1_fallback"),
        "dragon_tiger": {
            "trade_date": d.get("trade_date"),
            "lane": d.get("lane_source"),
            "status": d.get("provider_status"),
            "report": prov.get("report_name"),
            "raw_rows": prov.get("source_row_count"),
            "single_day_audit": audit,
            "single_day_symbols": prov.get("standardized_count")
            if isinstance(audit, dict)
            else None,
        },
    }


def build_remote_script(timeout: int, session_id: int | None) -> str:
    session_expr = "None" if session_id is None else str(session_id)
    template = r"""
from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import time
import urllib.parse
import urllib.request
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation

__ASSESSMENTS__

TIMEOUT = __TIMEOUT__
SESSION_ID = __SESSION_ID__
BASE = "http://127.0.0.1:44000/api"
STOCKDB_PROBE_SYMBOL = "600633"
STOCKDB_PROBE_START_DATE = "20260701"
STOCKDB_PROBE_END_DATE = "20260710"
STOCKDB_PROBE_TRADE_DATE = "20260710"
STOCKDB_BATCH_PROBE_SYMBOLS = ["600633", "600000", "000001", "601318"]
TICK_HUNT_STRATEGY_CODES = (
    "impact_sweep_recovery",
    "liquidity_crash_recovery",
    "intraday_execution_follow",
)
TICK_STRATEGY_CODES = TICK_HUNT_STRATEGY_CODES + ("liquidity_toxicity_alert",)
INDEX_REBALANCE_STRATEGY_CODE = "index_rebalance"
MAIN_MONEY_FLOW_CODE = "main_money_flow"


def run(cmd):
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.STDOUT, text=True)
        return {"ok": True, "output": out.strip()}
    except subprocess.CalledProcessError as exc:
        return {"ok": False, "code": exc.returncode, "output": (exc.output or "").strip()}


def fetch(url, timeout=TIMEOUT, headers=None):
    started = time.time()
    try:
        req = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            elapsed = round(time.time() - started, 3)
            try:
                data = json.loads(body)
            except Exception:
                data = body
            return {"ok": True, "status": getattr(resp, "status", 200), "seconds": elapsed, "data": data}
    except Exception as exc:
        elapsed = round(time.time() - started, 3)
        return {"ok": False, "seconds": elapsed, "error": f"{type(exc).__name__}: {exc}"}


def read_env_value(name):
    try:
        with open("/root/services/q-hunter/.env", "r", encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                if key == name:
                    return value.strip().strip('"').strip("'")
    except Exception:
        return ""
    return ""


def bridge_fetch(base_url, path, token, params=None, timeout=TIMEOUT, method="GET", body=None):
    if not base_url:
        return {"ok": False, "error": "bridge base url missing"}
    if not token:
        return {"ok": False, "error": "bridge bearer token missing"}
    url = base_url.rstrip("/") + path
    if params and method.upper() == "GET":
        url += "?" + urllib.parse.urlencode(params)
    if method.upper() == "POST":
        started = time.time()
        try:
            data = json.dumps(body or {}).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=data,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                elapsed = round(time.time() - started, 3)
                try:
                    payload = json.loads(raw)
                except Exception:
                    payload = raw
                return {"ok": True, "status": getattr(resp, "status", 200), "seconds": elapsed, "data": payload}
        except Exception as exc:
            elapsed = round(time.time() - started, 3)
            return {"ok": False, "seconds": elapsed, "error": f"{type(exc).__name__}: {exc}"}
    return fetch(url, timeout=timeout, headers={"Authorization": f"Bearer {token}"})


def to_cst_now(system_config):
    runtime_now = ((system_config or {}).get("data") or {}).get("paper_trading_runtime_now")
    parsed = parse_iso(runtime_now)
    if parsed is not None:
        return parsed.astimezone(dt.timezone(dt.timedelta(hours=8)))
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))


def in_trading_window(now_cst):
    if now_cst.weekday() >= 5:
        return False
    hhmm = now_cst.hour * 100 + now_cst.minute
    in_morning = 930 <= hhmm <= 1130
    in_afternoon = 1300 <= hhmm <= 1500
    return in_morning or in_afternoon


def pick_session(sessions_payload):
    items = []
    if isinstance((sessions_payload or {}).get("data"), dict):
        items = sessions_payload["data"].get("items") or []
    if SESSION_ID is not None:
        for item in items:
            if item.get("id") == SESSION_ID:
                return item
    active = [item for item in items if item.get("status") == "active"]
    if active:
        return active[0]
    return items[0] if items else None


def summarize_trades(trades_data, order_flags=None):
    # 最近十笔用于频率；在途、不确定和未识别状态始终扫描整个会话。
    response = trades_data or {}
    payload = response.get("data")
    items = payload.get("items") if isinstance(payload, dict) else None
    ok = response.get("ok") is True and isinstance(items, list) and all(isinstance(t, dict) for t in items)
    if ok and payload.get("total", len(items)) != len(items):
        ok = False
    if not ok:
        return {"query_ok": False, "error": response.get("error") or "订单未取得或清单不完整",
                **dict.fromkeys(("latest_count", "recent", "filled_recent", "anomalies", "recent_counts", "open_orders", "open_order_count", "rejected_count_recent", "submission_unknown_count_recent", "submission_unknown_ratio_recent"))}
    recent, open_orders, anomalies, counts = [], [], [], {}
    for index, item in enumerate(items):
        status = item.get("order_status")
        extra = (order_flags or {}).get(str(item.get("id")), item.get("extra") or {})
        reason = item.get("rejection_reason") or item.get("ord_rej_reason_detail")
        if status == "price_rejected":
            category = "local_price_rejected"
        elif status == "rejected":
            category = "broker_rejected"
        elif status == "pending_cancel":
            category = "pending_cancel"
        elif status in {"bridge_error", "submission_unknown", "unknown_12"} or item.get("submission_status") == "unknown":
            category = "submission_unknown"
        elif status in {"submitted", "pending", "pending_new", "pending_trigger", "triggered", "partially_filled"}:
            category = "limit_up_queue" if item.get("direction") == "buy" and extra.get("limit_up_buy_hold") is True else "working"
        elif status in {"filled", "cancelled", "partially_cancelled", "expired"}:
            category = status
        else:
            category = "unclassified"
        row = {k: item.get(k) for k in ("id", "symbol", "direction", "order_status", "submitted_price", "filled_quantity", "filled_price", "submitted_at", "created_at", "filled_at", "trigger_strategy_name")}
        row.update(category=category, reason=reason, queue_flag_known=str(item.get('id')) in (order_flags or {}) or 'limit_up_buy_hold' in extra,
                   limit_up_buy_hold=extra.get('limit_up_buy_hold'), cancel_requested_at=extra.get("open_buy_cancel_requested_at"))
        if category in {"working", "limit_up_queue", "pending_cancel", "submission_unknown", "unclassified"}:
            open_orders.append(row)
        if index < 10:
            recent.append(row)
            counts[category] = counts.get(category, 0) + 1
            if category in {"broker_rejected", "local_price_rejected", "submission_unknown", "unclassified"}:
                anomalies.append(row)
    unknown = counts.get("submission_unknown", 0)
    return {"query_ok": True, "latest_count": len(recent), "total": len(items), "recent": recent,
            "recent_counts": counts, "open_orders": open_orders, "open_order_count": len(open_orders),
            "filled_recent": [r for r in recent if r["category"] == "filled"], "anomalies": anomalies,
            "rejected_count_recent": counts.get("local_price_rejected", 0) + counts.get("broker_rejected", 0),
            "submission_unknown_count_recent": unknown,
            "submission_unknown_ratio_recent": round(unknown / len(recent), 4) if recent else 0.0}


def audit_price_rejections(summary):
    # 仅当最近订单有价格争议才直连只读 GM；不触发业务行情缓存或真实报单。
    import math, struct
    cache = {}
    def query(path, params):
        key = (path, tuple(params.items()))
        if key not in cache:
            resp = bridge_fetch(bridge_base_url, path, bridge_token, params)
            data = resp.get('data') if resp.get('ok') else None
            cache[key] = (data.get('items') or ([data['item']] if data.get('item') else [])) if isinstance(data, dict) else []
        return cache[key]
    audits = []
    for row in summary.get('recent') or []:
        if row['category'] != 'local_price_rejected':
            continue
        rec = {'id': row['id'], 'symbol': row['symbol'], 'status': 'unknown', 'reason': row['reason']}
        audits.append(rec)
        reason = row['reason'] or ''
        rate = re.search(r'限幅\s*([\d.]+)%', reason)
        stamp = parse_iso(row['created_at'] or row['submitted_at'])
        symbol = row['symbol'] or ''
        if not rate or not stamp or not symbol.startswith(('60','00')) or not any(x in reason for x in ('高于涨停价','低于跌停价')):
            continue
        exchange = 'SHSE' if symbol.startswith('60') else 'SZSE'
        day = stamp.astimezone(dt.timezone(dt.timedelta(hours=8))).date()
        days = query('/instruments/trading-dates', {'exchange':exchange, 'start_date':(day-dt.timedelta(days=32)).isoformat(), 'end_date':day.isoformat()})
        dates = sorted({str((v.get('trade_date') or v.get('date') or v.get('value')) if isinstance(v,dict) else v)[:10] for v in days})
        if day.isoformat() not in dates or dates.index(day.isoformat()) < 1:
            continue
        prev = dates[dates.index(day.isoformat())-1]
        gm_symbol = exchange+'.'+symbol
        bars = query('/market/history', {'symbol':gm_symbol, 'frequency':'1d', 'start_time':prev+' 00:00:00', 'end_time':prev+' 23:59:59', 'adjust':0, 'df':'false'})
        values = [b.get('close') for b in bars if isinstance(b,dict) and str(b.get('eob') or b.get('bob'))[:10]==prev and b.get('symbol',gm_symbol)==gm_symbol]
        if len(values)!=1:
            continue
        try:
            close, price, ratio, tick = Decimal(str(values[0])), Decimal(str(row['submitted_price'])), Decimal(rate[1])/100, Decimal('.01')
            if not (close.is_finite() and price.is_finite() and close > 0 and 0 < ratio < 1):
                continue
            prev_cent = close.quantize(tick, rounding=ROUND_HALF_UP)
            lo = max(tick, min(prev_cent-tick, (prev_cent*(1-ratio)).quantize(tick, rounding=ROUND_HALF_UP)))
            hi = max(prev_cent+tick, (prev_cent*(1+ratio)).quantize(tick, rounding=ROUND_HALF_UP))
            cent = price.quantize(tick, rounding=ROUND_HALF_UP)
            # 独立核报价分档，只接受整分或可证的浮点表示，不把真实亚分四舍五入为合法单。
            f = float(cent)
            # qh 宿主 Python 3.8 没有 math.ulp；正的整分价均为正规 binary64 数，ULP=2**(exp-53)。
            valid_tick = price == cent or float(price)==struct.unpack('f',struct.pack('f',f))[0] or (f>0 and abs(float(price)-f)<=4*math.ldexp(1.0, math.frexp(f)[1]-53))
            rec.update(previous_trade_date=prev, raw_close=str(close), previous_close_cent=str(prev_cent), adjust=0, tick=str(tick), limit_rate_from_order=str(ratio), bounds=[str(lo),str(hi)],
                       status=('invalid_tick' if not valid_tick else 'legal_price_rejected' if lo<=cent<=hi else 'outside_bound'))
        except (ValueError, OverflowError, struct.error, InvalidOperation):
            continue
    return audits


def summarize_positions(positions_data):
    items = []
    if isinstance((positions_data or {}).get("data"), dict):
        items = positions_data["data"].get("items") or []
    return [
        {
            "symbol": item.get("symbol"),
            "quantity": item.get("quantity"),
            "sellable_quantity": item.get("sellable_quantity"),
            "latest_price": item.get("latest_price"),
            "market_value": item.get("market_value"),
            "unrealized_pnl": item.get("unrealized_pnl"),
            "pnl_ratio": item.get("pnl_ratio"),
        }
        for item in items
    ]


def summarize_position_book(positions):
    rows = [item for item in positions if isinstance(item, dict)]

    def number(value):
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0

    pnl_rows = [(item, number(item.get("unrealized_pnl"))) for item in rows]
    top_profit = max(pnl_rows, key=lambda pair: pair[1], default=(None, 0.0))
    top_loss = min(pnl_rows, key=lambda pair: pair[1], default=(None, 0.0))
    return {
        "position_count": len(rows),
        "market_value": round(sum(number(item.get("market_value")) for item in rows), 2),
        "unrealized_pnl": round(sum(pnl for _, pnl in pnl_rows), 2),
        "profitable_count": sum(1 for _, pnl in pnl_rows if pnl > 0),
        "losing_count": sum(1 for _, pnl in pnl_rows if pnl < 0),
        "flat_count": sum(1 for _, pnl in pnl_rows if pnl == 0),
        "top_profit": {
            "symbol": top_profit[0].get("symbol"),
            "unrealized_pnl": top_profit[1],
        } if top_profit[0] else None,
        "top_loss": {
            "symbol": top_loss[0].get("symbol"),
            "unrealized_pnl": top_loss[1],
        } if top_loss[0] else None,
    }


def parse_last_json_line(command_result):
    if not command_result.get("ok"):
        return {"ok": False, "error": command_result.get("output") or "command failed"}
    for line in reversed((command_result.get("output") or "").splitlines()):
        try:
            payload = json.loads(line)
            if isinstance(payload, dict):
                payload.setdefault("ok", True)
                return payload
        except Exception:
            continue
    return {"ok": False, "error": "command returned no JSON", "output": command_result.get("output")}


def query_strategy_data_quality(session_id):
    probe_code = r'''
import json
import sys
from sqlalchemy import text
from app.db.engine import SessionLocal

from datetime import datetime, timezone, timedelta
__DAILY_BAR_AUDIT__
__COMPLETED_MANIFEST__
session_id = int(sys.argv[1])
result = {"strategy_status": [], "index_events": {}}
db = SessionLocal()
try:
    db.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
    if session_id > 0:
        strategy_sql = (
            "WITH expanded AS ("
            " SELECT d.symbol, d.decision_time, signal.value AS signal"
            " FROM decision_snapshots d"
            " CROSS JOIN LATERAL json_array_elements(d.hunt_signals) AS signal(value)"
            " WHERE d.context_type='paper_trading' AND d.context_id=:session_id"
            " AND (d.decision_time AT TIME ZONE 'Asia/Shanghai')::date ="
            " (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai')::date"
            " AND signal.value->>'strategy_code' IN ("
            " 'impact_sweep_recovery','liquidity_crash_recovery',"
            " 'intraday_execution_follow','index_rebalance','main_money_flow')"
            "), latest AS ("
            " SELECT DISTINCT ON (symbol, signal->>'strategy_code')"
            " symbol, decision_time, signal"
            " FROM expanded"
            " ORDER BY symbol, signal->>'strategy_code', decision_time DESC"
            ")"
            " SELECT signal->>'strategy_code' AS strategy_code,"
            " signal->>'status' AS status, COUNT(*)::int AS symbol_count"
            " FROM latest GROUP BY 1,2 ORDER BY 1,2"
        )
        rows = db.execute(text(strategy_sql), {"session_id": session_id}).mappings().all()
        result["strategy_status"] = [dict(row) for row in rows]
        flags = db.execute(text("SELECT id, extra->'limit_up_buy_hold' AS limit_up_buy_hold, extra->>'open_buy_cancel_requested_at' AS open_buy_cancel_requested_at FROM paper_trades_v2 WHERE session_id=:sid AND order_status IN ('submitted','pending','pending_new','pending_trigger','triggered','partially_filled','pending_cancel')"), {"sid": session_id}).mappings()
        result['order_flags'] = {str(r['id']): dict(r) for r in flags}
        m = db.execute(text('SELECT input_manifest FROM paper_trading_sessions WHERE id=:sid'), {'sid': session_id}).scalar() or {}
        view = assess_completed_manifest(m, session_id)
        if view:
            start, end = (view[k] for k in ('last_intraday_tick_started_at', 'last_intraday_tick_completed_at'))
            params = {'sid': session_id, 'stamp': datetime.fromisoformat(view['decision_time']), 'end': datetime.fromisoformat(end)}
            rows = db.execute(text("SELECT symbol, extra->'market_data_quality' AS quality, extra->'tick_data_quality' AS tick FROM decision_snapshots WHERE context_type='paper_trading' AND context_id=:sid AND decision_time=:stamp ORDER BY id"), params).mappings()
            result['cycle'] = {'id': view['cycle_id'], 'started_at': start, 'completed_at': end, 'rows': [dict(r) for r in rows]}
            # 旧版没有开评名单，期间有成交时不能从末态推断持仓漏评。
            if 'held_symbols_at_start' not in (view.get('candidate_progress') or {}):
                result['cycle']['holdings_stable'] = not db.execute(text("SELECT EXISTS(SELECT 1 FROM paper_trades_v2 WHERE session_id=:sid AND filled_at BETWEEN :stamp AND :end)"), params).scalar()

    index_sql = (
        "WITH latest AS (SELECT MAX(effective_date) AS latest_date FROM index_constituent_events)"
        " SELECT latest.latest_date::text AS latest_date,"
        " COUNT(e.id)::int AS rows,"
        " COUNT(DISTINCT e.index_code)::int AS index_count,"
        " COUNT(DISTINCT e.symbol)::int AS symbol_count,"
        " COUNT(*) FILTER (WHERE e.action='add')::int AS add_count,"
        " COUNT(*) FILTER (WHERE e.action='remove')::int AS remove_count,"
        " COUNT(*) FILTER (WHERE e.action NOT IN ('add','remove'))::int AS invalid_action_count"
        " FROM latest LEFT JOIN index_constituent_events e"
        " ON e.effective_date=latest.latest_date GROUP BY latest.latest_date"
    )
    row = db.execute(text(index_sql)).mappings().first()
    result["index_events"] = dict(row) if row else {}
    if session_id > 0:
        profile = m.get('daily_perf') or {}
        day = profile.get('trade_date')
        if day and profile.get('finished_at'):
            # 仅取最近日级任务的 15:00；聚合后再出容器，不传整日策略明细。
            try:
                stamp = datetime.fromisoformat(day + 'T15:00:00+08:00')
                params = {'sid': session_id, 'stamp': stamp}
                rows = db.execute(text("SELECT symbol, extra->'daily_bar_input' AS bar, extra->'factor_snapshot' AS factors, hunt_signals AS hunts FROM decision_snapshots WHERE context_type='paper_trading' AND context_id=:sid AND decision_time=:stamp AND extra->'market_data_quality' IS NULL ORDER BY symbol"), params).mappings()
                result['daily_inputs'] = assess_daily_bars(day, session_id, profile, m.get('daily_bars_runtime') or {}, rows)
            except Exception as exc:
                result['daily_inputs'] = {'status': 'UNKNOWN', 'trade_date': day, 'error': str(exc)[:300]}
    result["ok"] = True
except Exception as exc:
    result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
finally:
    db.close()
print(json.dumps(result, ensure_ascii=False))
'''
    command = run([
        "docker", "exec", "q_hunter_app", "python", "-c", probe_code,
        str(int(session_id or 0)),
    ])
    return parse_last_json_line(command)


docker_ps = run(["docker", "ps", "--format", "{{.Names}}\t{{.Status}}\t{{.Ports}}"])

# 当前启动配置与 runtime-health。
startup_config = fetch(f"{BASE}/system/startup-config")
runtime_health = fetch(f"{BASE}/system/runtime-health?days=7", timeout=max(20, TIMEOUT))

app_health = fetch("http://127.0.0.1:44000/health")
system_config = fetch(f"{BASE}/system/config")
bridge_health = fetch(f"{BASE}/bridge/health")
bridge_base_url = read_env_value("GMTRADE_BRIDGE_BASE_URL")
bridge_account_id = read_env_value("GMTRADE_BRIDGE_ACCOUNT_ID")
bridge_token = read_env_value("GMTRADE_BRIDGE_BEARER_TOKEN")
bridge_terminal_health = bridge_fetch(bridge_base_url, "/terminal/health", bridge_token, timeout=max(15, TIMEOUT))
bridge_session_status = bridge_fetch(bridge_base_url, "/session", bridge_token, {"account_id": bridge_account_id}, timeout=max(15, TIMEOUT))
bridge_agent_health = bridge_fetch(bridge_base_url, "/agent/health", bridge_token, timeout=max(15, TIMEOUT))
bridge_account_snapshot = bridge_fetch(bridge_base_url, "/account", bridge_token, {"account_id": bridge_account_id}, timeout=max(20, TIMEOUT))
bridge_agent_commands = {
    "pending": bridge_fetch(bridge_base_url, "/agent/commands", bridge_token, {"status": "pending", "limit": 20}, timeout=TIMEOUT),
    "running": bridge_fetch(bridge_base_url, "/agent/commands", bridge_token, {"status": "running", "limit": 20}, timeout=TIMEOUT),
    "failed": bridge_fetch(bridge_base_url, "/agent/commands", bridge_token, {"status": "failed", "limit": 20}, timeout=TIMEOUT),
}
stockdb_direct_health = bridge_fetch(bridge_base_url, "/stockdb/health", bridge_token, timeout=max(30, TIMEOUT))
stockdb_daily_bars = bridge_fetch(
    bridge_base_url,
    "/stockdb/daily-bars",
    bridge_token,
    {"symbol": STOCKDB_PROBE_SYMBOL, "start_date": STOCKDB_PROBE_START_DATE, "end_date": STOCKDB_PROBE_END_DATE},
    timeout=max(20, TIMEOUT),
)
stockdb_share_info = bridge_fetch(
    bridge_base_url,
    "/stockdb/share-info",
    bridge_token,
    {"symbol": STOCKDB_PROBE_SYMBOL, "trade_date": STOCKDB_PROBE_TRADE_DATE},
    timeout=max(20, TIMEOUT),
)
stockdb_share_batch = bridge_fetch(
    bridge_base_url,
    "/stockdb/share-info/batch",
    bridge_token,
    timeout=max(30, TIMEOUT),
    method="POST",
    body={"symbols": STOCKDB_BATCH_PROBE_SYMBOLS, "trade_date": STOCKDB_PROBE_TRADE_DATE},
)
intraday_runtime = fetch(f"{BASE}/paper-trading/intraday/runtime")
sessions = fetch(f"{BASE}/paper-trading/sessions")

selected_session = pick_session(sessions)
# pick_session 无 active 会话时会回落到最近一个 closed 会话；该会话的权益/持仓
# 属历史数据（换账户后更是与当前 bridge 账户无关），必须标记后区别对待。
selected_session_is_active = bool(
    selected_session and selected_session.get("status") == "active"
)
session_detail = None
session_trades = None
session_positions = None
group_summary = None
group_preview = None
provider_manifest = None

if selected_session:
    sid = selected_session.get("id")
    group_id = selected_session.get("group_id")
    session_detail = fetch(f"{BASE}/paper-trading/sessions/{sid}")
    session_trades = fetch(f"{BASE}/paper-trading/sessions/{sid}/trades")
    session_positions = fetch(f"{BASE}/paper-trading/sessions/{sid}/positions")
    group_summary = fetch(f"{BASE}/strategy-groups/candidate-summary?group_ids={group_id}")
    group_preview = fetch(f"{BASE}/strategy-groups/{group_id}/execution-candidates/preview?limit=10")
    if session_detail.get("ok") and isinstance(session_detail.get("data"), dict):
        provider_manifest = session_detail["data"].get("provider_manifest")

candidate_summary_all = fetch(f"{BASE}/strategy-groups/candidate-summary", timeout=max(35, TIMEOUT))
base_snapshot = fetch(f"{BASE}/market-universe/base-snapshot")

now_cst = to_cst_now(system_config)
runtime_data = (intraday_runtime.get("data") or {}) if intraday_runtime.get("ok") else {}
config_data = (system_config.get("data") or {}) if system_config.get("ok") else {}
session_data = (session_detail.get("data") or {}) if session_detail and session_detail.get("ok") else {}
session_input_manifest = session_data.get("input_manifest") or {}
worker_profile = config_data.get("paper_trading_last_intraday_worker_profile") or {}
completed_manifest = assess_completed_manifest(session_input_manifest, (selected_session or {}).get("id"), worker_profile)
if completed_manifest and not completed_manifest.get("worker_profile"):
    # 初次读取配置与会话间隔着外部探针；只重读一次，不把另一轮耗时拼到本轮。
    current_config = fetch(f"{BASE}/system/config")
    worker_profile = (current_config.get('data') or {}).get('paper_trading_last_intraday_worker_profile') or {} if current_config.get('ok') else {}
    completed_manifest = assess_completed_manifest(session_input_manifest, (selected_session or {}).get("id"), worker_profile)
group_snapshot = session_data.get("group_snapshot") or {}
group_members = group_snapshot.get("members") or []
enabled_member_codes = {
    str(member.get("strategy_code"))
    for member in group_members
    if isinstance(member, dict)
    and member.get("strategy_code")
    and member.get("enabled", True) is not False
}
tick_enabled_members = sorted(set(TICK_STRATEGY_CODES) & enabled_member_codes)
missing_tick_session_members = sorted(set(TICK_STRATEGY_CODES) - enabled_member_codes)
index_rebalance_enabled_member = INDEX_REBALANCE_STRATEGY_CODE in enabled_member_codes
tick_coordinator_stats = completed_manifest.get("tick_data_coordinator") or {}
disabled_data_lanes = list(completed_manifest.get("disabled_data_lanes") or [])
# 东财直连客户端只读快照（paper_trading_intraday 写入 intraday manifest）；
# 仅在 active session 完成一个盘中周期后存在，非盘中为空。
eastmoney_client_snapshot = completed_manifest.get("eastmoney_quote_client") or {}

# 日级任务当前状态：分步耗时 + provider 来源分布
daily_perf = session_input_manifest.get("daily_perf") or {}
daily_perf_predownload = session_input_manifest.get("daily_perf_predownload") or {}

# 盘中 tick 分阶段耗时回显（2026-10-20 部署镜像 20261020-155559-4b8c4fb 起）。
# 部署前/未完成首个周期时为空，不判故障；盘中首个周期完成后应非空。
intraday_perf_stats = completed_manifest.get("intraday_perf") or {}
minute_bars_cache_stats = completed_manifest.get("minute_bars_cache") or {}


def _perf_digest(payload):
    if not isinstance(payload, dict) or not payload:
        return None
    steps = [s for s in (payload.get("steps") or []) if isinstance(s, dict)]
    steps_sorted = sorted(steps, key=lambda s: s.get("seconds") or 0, reverse=True)
    return {
        "trade_date": payload.get("trade_date"),
        "session_id": payload.get("session_id"),
        "started_at": payload.get("started_at"),
        "finished_at": payload.get("finished_at"),
        "total_seconds": payload.get("total_seconds"),
        "steps_desc": steps_sorted,
        "calls": payload.get("calls") or {},
        "counters": payload.get("counters") or {},
    }


daily_worker_perf = {
    "source": "session.input_manifest.daily_perf",
    "worker_running": config_data.get("paper_trading_daily_worker_running"),
    "worker_stuck": config_data.get("paper_trading_daily_worker_stuck"),
    "last_started_at": config_data.get("paper_trading_last_daily_worker_started_at"),
    "last_completed_at": config_data.get("paper_trading_last_daily_worker_completed_at"),
    "last_error": config_data.get("paper_trading_last_daily_worker_error"),
    "scheduler_profile": config_data.get("paper_trading_last_daily_worker_profile"),
    "predownload_thread": config_data.get("paper_trading_predownload"),
    "order_gate": config_data.get("paper_trading_order_gate"),
    "sweep_settle_blocked_seconds": config_data.get("paper_trading_sweep_settle_blocked_seconds"),
    "execute_daily": _perf_digest(daily_perf),
    "predownload": _perf_digest(daily_perf_predownload),
}
daily_worker_perf["completed_execution"] = assess_daily_worker_execution(
    daily_worker_perf, (selected_session or {}).get("id"),
    session_input_manifest.get("daily_bars_runtime") or {},
)
strategy_data_db_probe = query_strategy_data_quality((selected_session or {}).get("id"))
daily_inputs = strategy_data_db_probe.get('daily_inputs') or {'status': 'UNKNOWN'}
if (daily_inputs.get('finished_at') != daily_perf.get('finished_at') or
        daily_inputs.get('trade_date') != daily_perf.get('trade_date') or
        daily_inputs.get('session_id') != (selected_session or {}).get('id')):
    daily_inputs = {'status': 'UNKNOWN', 'trade_date': daily_perf.get('trade_date'),
                    'reason': daily_inputs.get('error') or '未读到同一会话同一次完成任务的日级决策'}
daily_worker_perf['daily_bar_inputs'] = daily_inputs
strategy_status_rows = (
    strategy_data_db_probe.get("strategy_status")
    if strategy_data_db_probe.get("ok") and isinstance(strategy_data_db_probe.get("strategy_status"), list)
    else []
)
strategy_status_summary = {}
for code in TICK_HUNT_STRATEGY_CODES + (INDEX_REBALANCE_STRATEGY_CODE, MAIN_MONEY_FLOW_CODE):
    counts = {
        str(row.get("status")): int(row.get("symbol_count") or 0)
        for row in strategy_status_rows
        if isinstance(row, dict) and row.get("strategy_code") == code
    }
    total = sum(counts.values())
    missing_count = int(counts.get("missing_data") or 0)
    strategy_status_summary[code] = {
        "latest_symbol_count": total,
        "status_counts": counts,
        "missing_ratio": round(missing_count / total, 4) if total else None,
    }
group_summary_item = None
if group_summary and group_summary.get("ok") and isinstance(group_summary.get("data"), dict):
    items = group_summary["data"].get("items") or []
    if items:
        group_summary_item = items[0]

trade_summary = summarize_trades(session_trades, strategy_data_db_probe.get("order_flags"))
trade_summary['price_checks'] = audit_price_rejections(trade_summary) if selected_session_is_active else []
position_summary = summarize_positions(session_positions)
position_book_summary = summarize_position_book(position_summary)
risks = []
suggestions = []
bridge_health_data = (bridge_health.get("data") or {}) if bridge_health.get("ok") else {}

if not app_health.get("ok") or app_health.get("status") != 200:
    risks.append("应用 /health 检查失败")
if not bridge_health.get("ok") or bridge_health.get("status") != 200 or bridge_health_data.get("status") != "ok":
    risks.append("bridge 代理健康检查失败")
else:
    latency_ms = (bridge_health_data.get("latency_ms") or 0)
    try:
        if float(latency_ms) > 2000:
            risks.append(f"bridge 健康检查延迟 {latency_ms}ms，超过 2000ms")
    except Exception:
        pass

agent_health_data = (bridge_agent_health.get("data") or {}) if bridge_agent_health.get("ok") else {}
if not bridge_agent_health.get("ok"):
    risks.append("gm-api agent 健康检查不可用：" + (bridge_agent_health.get("error") or ""))
elif agent_health_data.get("healthy") is not True:
    risks.append("gm-api agent heartbeat 不健康或已过期")

session_status_data = (bridge_session_status.get("data") or {}) if bridge_session_status.get("ok") else {}
if bridge_session_status.get("ok"):
    if session_status_data.get("backend") != "gm_api_agent":
        risks.append(f"bridge session backend={session_status_data.get('backend')}，未切到 gm_api_agent")
    if session_status_data.get("state") not in {"healthy", "ok"}:
        risks.append(f"bridge session 状态异常：{session_status_data.get('state')}")
else:
    risks.append("bridge /session 检查失败：" + (bridge_session_status.get("error") or ""))

terminal_data = (bridge_terminal_health.get("data") or {}) if bridge_terminal_health.get("ok") else {}
if not bridge_terminal_health.get("ok") or terminal_data.get("status") != "ok":
    risks.append("bridge /terminal/health 异常，quote 路径或 gm_quote_token 可能不可用")

account_snapshot_data = (bridge_account_snapshot.get("data") or {}) if bridge_account_snapshot.get("ok") else {}
if not bridge_account_snapshot.get("ok"):
    risks.append("bridge /account 账户快照不可用：" + (bridge_account_snapshot.get("error") or ""))
else:
    try:
        if float(account_snapshot_data.get("total_equity") or 0) <= 0:
            risks.append("bridge /account total_equity 非正，账户快照异常")
    except Exception:
        risks.append("bridge /account total_equity 无法解析")

command_queue_summary = {}
for command_status, payload in bridge_agent_commands.items():
    items = []
    if payload.get("ok") and isinstance(payload.get("data"), dict):
        items = payload["data"].get("items") or []
    elif not payload.get("ok"):
        risks.append(f"gm-api agent 命令队列 {command_status} 查询失败：{payload.get('error') or 'unknown'}")
    command_queue_summary[command_status] = {"ok": payload.get("ok"), "count": len(items), "items": items[:5]}
if command_queue_summary.get("pending", {}).get("count", 0) > 0:
    risks.append(f"gm-api agent pending 命令积压 {command_queue_summary['pending']['count']} 条")
if command_queue_summary.get("running", {}).get("count", 0) > 5:
    risks.append(f"gm-api agent running 命令超过 5 条：{command_queue_summary['running']['count']}")
if command_queue_summary.get("failed", {}).get("count", 0) > 0:
    suggestions.append(f"gm-api agent failed 命令 {command_queue_summary['failed']['count']} 条，需查看 /agent/commands?status=failed")

stockdb_daily_data = stockdb_daily_bars.get("data") if stockdb_daily_bars.get("ok") else None
stockdb_daily_rows = []
stockdb_daily_meta = {}
if isinstance(stockdb_daily_data, list):
    stockdb_daily_rows = stockdb_daily_data
elif isinstance(stockdb_daily_data, dict):
    stockdb_daily_meta = {
        "source": stockdb_daily_data.get("source"),
        "actual_adjust": stockdb_daily_data.get("actual_adjust"),
        "start_date": stockdb_daily_data.get("start_date"),
        "end_date": stockdb_daily_data.get("end_date"),
        "rows_meta": stockdb_daily_data.get("rows"),
    }
    items = stockdb_daily_data.get("items") or stockdb_daily_data.get("rows") or stockdb_daily_data.get("data")
    if isinstance(items, list):
        stockdb_daily_rows = items
stockdb_daily_sample = stockdb_daily_rows[0] if stockdb_daily_rows and isinstance(stockdb_daily_rows[0], dict) else {}
stockdb_share_data = stockdb_share_info.get("data") if stockdb_share_info.get("ok") and isinstance(stockdb_share_info.get("data"), dict) else {}
stockdb_health_data = stockdb_direct_health.get("data") if stockdb_direct_health.get("ok") and isinstance(stockdb_direct_health.get("data"), dict) else {}
stockdb_batch_data = stockdb_share_batch.get("data") if stockdb_share_batch.get("ok") and isinstance(stockdb_share_batch.get("data"), dict) else {}
stockdb_probe_summary = {
    "direct_health": stockdb_direct_health,
    "freshness": {
        "available": stockdb_health_data.get("available"),
        "data_asof_date": stockdb_health_data.get("data_asof_date"),
        "trade_day_lag": stockdb_health_data.get("trade_day_lag"),
        "freshness_status": stockdb_health_data.get("freshness_status"),
        "probe_symbols": stockdb_health_data.get("probe_symbols"),
        "probe_timeout_seconds": stockdb_health_data.get("probe_timeout_seconds"),
        "data_probe_ok": stockdb_health_data.get("data_probe_ok"),
        "data_probe_error_count": stockdb_health_data.get("data_probe_error_count"),
        "probe_statuses": [item.get("status") for item in stockdb_health_data.get("probe_results") or [] if isinstance(item, dict)] or None,
        "checked_at": stockdb_health_data.get("checked_at"),
        "freshness_cache_hit": stockdb_health_data.get("freshness_cache_hit"),
    },
    "daily_bars": {
        "ok": stockdb_daily_bars.get("ok"),
        "seconds": stockdb_daily_bars.get("seconds"),
        "symbol": STOCKDB_PROBE_SYMBOL,
        "start_date": STOCKDB_PROBE_START_DATE,
        "end_date": STOCKDB_PROBE_END_DATE,
        "rows": len(stockdb_daily_rows),
        "actual_adjust": stockdb_daily_meta.get("actual_adjust"),
        "source": stockdb_daily_meta.get("source"),
        "sample_has_turnover": "turnover" in stockdb_daily_sample or "turnover_rate" in stockdb_daily_sample,
        "sample_has_amount": "amount" in stockdb_daily_sample,
        "sample_has_pct_chg": "pct_chg" in stockdb_daily_sample or "pct_change" in stockdb_daily_sample,
        "error": stockdb_daily_bars.get("error"),
    },
    "share_info": {
        "ok": stockdb_share_info.get("ok"),
        "seconds": stockdb_share_info.get("seconds"),
        "symbol": STOCKDB_PROBE_SYMBOL,
        "trade_date": STOCKDB_PROBE_TRADE_DATE,
        "has_total_share": stockdb_share_data.get("total_share") is not None,
        "has_float_share": stockdb_share_data.get("float_share") is not None,
        "has_total_mv": stockdb_share_data.get("total_mv") is not None,
        "has_float_mv": stockdb_share_data.get("float_mv") is not None,
        "source": stockdb_share_data.get("source"),
        "error": stockdb_share_info.get("error"),
    },
    "share_info_batch": {
        "ok": stockdb_share_batch.get("ok"),
        "seconds": stockdb_share_batch.get("seconds") if stockdb_share_batch.get("seconds") is not None else stockdb_batch_data.get("seconds"),
        "requested": stockdb_batch_data.get("requested"),
        "hit": stockdb_batch_data.get("hit"),
        "missing": stockdb_batch_data.get("missing"),
        "error_count": stockdb_batch_data.get("error"),
        "error": stockdb_share_batch.get("error"),
    },
}
if not stockdb_direct_health.get("ok") or stockdb_health_data.get("available") is not True:
    risks.append("Windows bridge /stockdb/health 不可用")
else:
    if stockdb_health_data.get("data_probe_ok") is False:
        risks.append(
            f"StockDB 端口可达但近期日线未查全：异常 {stockdb_health_data.get('data_probe_error_count')}，"
            f"状态 {stockdb_probe_summary['freshness']['probe_statuses']}；固定历史样本不可替代"
        )
    elif stockdb_health_data.get("data_probe_ok") is not True:
        suggestions.append("StockDB 缺近期日线探针结果，查全状态未知")
    freshness_status = stockdb_health_data.get("freshness_status")
    trade_day_lag = stockdb_health_data.get("trade_day_lag")
    try:
        lag_value = int(trade_day_lag) if trade_day_lag is not None else None
    except Exception:
        lag_value = None
    if freshness_status == "stale" or (lag_value is not None and lag_value > 2):
        risks.append(
            f"StockDB 数据陈旧：freshness_status={freshness_status}, trade_day_lag={trade_day_lag}, data_asof_date={stockdb_health_data.get('data_asof_date')}"
        )
    elif freshness_status == "unknown":
        suggestions.append("StockDB freshness_status=unknown，探针未能判定数据截至日")
if not stockdb_daily_bars.get("ok") or len(stockdb_daily_rows) == 0:
    risks.append("StockDB daily-bars 探针无可用数据")
if stockdb_daily_bars.get("ok") and stockdb_daily_meta.get("actual_adjust") not in (None, "none", "raw"):
    risks.append(f"StockDB daily-bars actual_adjust={stockdb_daily_meta.get('actual_adjust')}，期望 none/raw")
if stockdb_daily_bars.get("ok") and stockdb_daily_bars.get("seconds", 0) > 5:
    suggestions.append(f"StockDB daily-bars 探针耗时 {stockdb_daily_bars['seconds']} 秒，需观察是否拖慢盘中接口")
if stockdb_share_info.get("ok") and stockdb_share_info.get("seconds", 0) > 5:
    suggestions.append(f"StockDB share-info 探针耗时 {stockdb_share_info['seconds']} 秒，需观察是否拖慢估值/股本补源")
if not stockdb_share_info.get("ok") or not stockdb_probe_summary["share_info"]["has_total_share"] or not stockdb_probe_summary["share_info"]["has_float_share"]:
    risks.append("StockDB share-info 探针缺失 total_share/float_share")
if stockdb_daily_rows and not stockdb_probe_summary["daily_bars"]["sample_has_turnover"]:
    suggestions.append("StockDB daily-bars 样本缺少 turnover/turnover_rate，需确认换手率补源质量")
if not stockdb_share_batch.get("ok"):
    suggestions.append("StockDB share-info/batch 探针失败，股本补源可能仍走逐票并发回退：" + str(stockdb_share_batch.get("error") or ""))
elif stockdb_share_batch.get("ok") and stockdb_probe_summary["share_info_batch"].get("seconds", 0) and float(stockdb_probe_summary["share_info_batch"].get("seconds") or 0) > 8:
    suggestions.append(f"StockDB share-info/batch 探针耗时 {stockdb_probe_summary['share_info_batch'].get('seconds')} 秒，需观察批量补源性能")

# 错误文本和累计计数只能证明历史发生过，不直接加入阻塞汇总，也不声称已被吸收。
eastmoney_error_history = assess_source_error_history(eastmoney_client_snapshot, session_input_manifest)
quote_price_quality = assess_quote_price_fields(completed_manifest.get("intraday_bars_stats") or {}, completed_manifest)
suggestions.extend(eastmoney_error_history["observations"])

runtime_phase = config_data.get("paper_trading_runtime_phase")
active_trading_window = (
    in_trading_window(now_cst) and runtime_phase != "standby_non_trading_day"
)

# 判断函数与本地回归测试共用；远端嵌入同一实现，不维护第二份口径。
minute_bars_cache_effect = assess_minute_bars_cache(
    minute_bars_cache_stats, intraday_perf_stats,
    active=active_trading_window and runtime_phase == "intraday_active",
)
cycle_inputs = assess_cycle_inputs(completed_manifest, strategy_data_db_probe.get('cycle'))
tick_prefetch_effect = assess_tick_prefetch(
    tick_coordinator_stats, completed_manifest,
    interval=int(runtime_data.get("interval_seconds") or config_data.get("paper_trading_intraday_interval_seconds") or 60),
    overrun=float(config_data.get("paper_trading_intraday_load_overrun_ratio") or 1.2),
    expected=bool(tick_enabled_members), cycle_evidence=cycle_inputs,
)
tick_quality_assessment = assess_tick_freshness_and_upstream(
    tick_coordinator_stats, eastmoney_client_snapshot
)
index_event_db = (
    strategy_data_db_probe.get("index_events")
    if strategy_data_db_probe.get("ok") and isinstance(strategy_data_db_probe.get("index_events"), dict)
    else {}
)
data_source_strategy_summary = {
    "session_members": {
        "tick_enabled": tick_enabled_members,
        "tick_missing": missing_tick_session_members,
        "index_rebalance_enabled": index_rebalance_enabled_member,
        "main_money_flow_enabled": MAIN_MONEY_FLOW_CODE in enabled_member_codes,
    },
    "tick": {
        "coordinator": tick_coordinator_stats,
        "quality_assessment": tick_quality_assessment,
        "prefetch_effect": tick_prefetch_effect,
        "actual_inputs": cycle_inputs.get("tick_inputs"),
        "minute_bars_cache_effect": minute_bars_cache_effect,
        "disabled_by_load_guard": "tick_data" in disabled_data_lanes if completed_manifest else None,
        "latest_hunt_status": {
            code: strategy_status_summary.get(code) for code in TICK_HUNT_STRATEGY_CODES
        },
        "liquidity_toxicity_observability": (
            "non-triggered avoid MISSING_DATA 不写入 decision_snapshots.avoid_hits；"
            "只能结合 tick_data lane 与协调器诊断，不得伪造完整缺数率"
        ),
    },
    "index_rebalance": {
        "production_update_status": "frozen_no_writer",
        "latest_event_distribution": index_event_db,
        "latest_strategy_status": strategy_status_summary.get(
            INDEX_REBALANCE_STRATEGY_CODE
        ),
    },
    "main_money_flow": {
        "production_input_status": "unavailable_fail_closed_expected",
        "latest_strategy_status": strategy_status_summary.get(MAIN_MONEY_FLOW_CODE),
    },
    "db_probe": {
        "ok": strategy_data_db_probe.get("ok"),
        "error": strategy_data_db_probe.get("error"),
    },
}

if not strategy_data_db_probe.get("ok"):
    suggestions.append(
        "策略数据质量只读 DB 探针失败："
        + str(strategy_data_db_probe.get("error") or "unknown")
    )

invalid_index_actions = int(index_event_db.get("invalid_action_count") or 0)
if invalid_index_actions > 0:
    risks.append(f"index_constituent_events 存在 {invalid_index_actions} 条非法 action")
if selected_session_is_active:
    # 盘后同样保留最后周期异常；明确历史范围，不因离开交易窗口消失。
    risks.extend(quote_price_quality["must_handle"])
    alignment_missing = (completed_manifest.get("intraday_bars_stats") or {}).get("price_alignment_missing")
    if (completed_manifest.get('candidate_progress') or {}).get('flush_failed'):
        risks.append(f"{completed_manifest['cycle_id']} 盘中决策逐条回退后仍有写入失败")
    elif cycle_inputs['status'] == 'incomplete':
        suggestions.append(f"{cycle_inputs['cycle_id']} 实评、去重与同分钟落库未对齐，不能认定已评全")
    elif cycle_inputs['status'] == 'unknown' and (completed_manifest or active_trading_window):
        suggestions.append("无同一已完成周期的可核实证据；不以在途负载或上轮决策推断当前运行池")
    if isinstance(alignment_missing, int) and alignment_missing > 0:
        risks.append(f"上一完成周期（{quote_price_quality['cycle_completed_at'] or '时点未知'}）{alignment_missing} 个标的缺价格转换依据，已拒绝混拼 raw/hfq；核对逐标的行情来源")
    if active_trading_window and missing_tick_session_members:
        message = "active session 缺少 tick 策略成员：" + ",".join(missing_tick_session_members)
        if len(missing_tick_session_members) == len(TICK_STRATEGY_CODES):
            risks.append(message + "；盘中 tick 策略未进入运行链路")
        else:
            suggestions.append(message + "；仅已启用成员参与当前运行")
    if active_trading_window and tick_enabled_members:
        if not tick_coordinator_stats and completed_manifest:
            risks.append("active session 已包含 tick 策略，但 input_manifest 缺 tick_data_coordinator 诊断")
        if "tick_data" in disabled_data_lanes:
            suggestions.append("本周期 tick_data lane 被负载守卫禁用，4 个 tick 策略已 fail-closed 剔除")
        timeout_count = int(tick_coordinator_stats.get("timeouts") or 0)
        if timeout_count > 0:
            suggestions.append(f"本周期 tick 远程取数超时 {timeout_count} 次，检查 MISSING_DATA 占比")
        day_fetches = int(tick_coordinator_stats.get("day_remote_fetches") or 0)
        day_limit = int(tick_coordinator_stats.get("max_fetches_per_day") or 0)
        if day_limit > 0 and day_fetches >= day_limit:
            suggestions.append(f"tick 日预算已耗尽：{day_fetches}/{day_limit}，后续策略将 MISSING_DATA")
        # 东财逐笔为无实时 SLA 的在线快照源：stale_rejected 由 15 分钟门禁 fail-closed
        # 隔离为策略 MISSING_DATA，纳入正缓存核计并仅归入 observe，不升级 must_handle。
        _outcome_counts = tick_coordinator_stats.get("outcome_counts") or {}
        _tk_fresh = int(_outcome_counts.get("fresh") or 0)
        _tk_remote = int(tick_coordinator_stats.get("remote_fetches") or 0)
        if _tk_remote > 0 and _tk_fresh == 0:
            suggestions.append("tick fresh=0 但存在 provider 调用尝试；不代表发生了 HTTP 请求，核对 http_requests/provider_error_counts")
        risks.extend(tick_quality_assessment["must_handle"])
        suggestions.extend(tick_quality_assessment["observations"])
        if tick_coordinator_stats and tick_coordinator_stats.get("cycle_holders") is None:
            suggestions.append(
                "tick manifest 缺 cycle_holders，无法确认进程级共享周期状态"
            )
        # 预取调用插桩（2026-10-16）：prefetch_calls=0 与「已调用但全部命中缓存」
        # 必须分开判读；前者是调用点异常被 except 吞掉的典型症状，按需处理项。
        # tick_data lane 被禁用时预取按设计不会进入，不算调用点故障。
        if tick_coordinator_stats.get("prefetch_calls") is None:
            suggestions.append(
                "tick manifest 缺 prefetch_calls，无法区分「预取未调用」与「预取全命中缓存」"
            )
        for code in TICK_HUNT_STRATEGY_CODES:
            status = strategy_status_summary.get(code) or {}
            total = int(status.get("latest_symbol_count") or 0)
            missing_ratio = status.get("missing_ratio")
            if total == 0:
                suggestions.append(f"{code} 今日尚无可统计的最新策略状态")
            elif isinstance(missing_ratio, (int, float)) and total >= 5 and missing_ratio >= 0.8:
                suggestions.append(
                    f"{code} 最新标的 MISSING_DATA 占比 {missing_ratio:.1%}（{total} 个），"
                    "tick 数据质量或轮转覆盖偏低"
                )
    index_status = strategy_status_summary.get(INDEX_REBALANCE_STRATEGY_CODE) or {}
    index_missing = int((index_status.get("status_counts") or {}).get("missing_data") or 0)
    if index_missing > 0:
        suggestions.append(
            f"index_rebalance 最新状态中有 {index_missing} 个 MISSING_DATA；"
            "正常无事件应为 NOT_TRIGGERED，需查事件注入或因子异常"
        )

if active_trading_window and runtime_phase != "intraday_active":
    risks.append(f"当前处于连续竞价时段，但调度状态为 {runtime_phase or 'unknown'}")

if not selected_session_is_active:
    if active_trading_window:
        risks.append(
            "连续竞价时段没有 active 模拟盘会话"
            + (
                f"（仅找到已关闭会话 id={selected_session.get('id')}）"
                if selected_session
                else "（会话列表为空）"
            )
        )
    elif selected_session:
        suggestions.append(
            f"当前无 active 会话，巡检回落到已关闭会话 id={selected_session.get('id')}"
            f"（status={selected_session.get('status')}）；其权益/持仓为历史数据，"
            "换账户后与当前 bridge 账户无关，不可当作现状"
        )
else:
    last_tick = parse_iso(session_data.get("last_intraday_tick_at") or selected_session.get("last_intraday_tick_at"))
    interval_seconds = int(runtime_data.get("interval_seconds") or config_data.get("paper_trading_intraday_interval_seconds") or 60)
    stale_seconds = max(180, 3 * interval_seconds)
    if active_trading_window and last_tick is not None:
        lag = (now_cst.astimezone(last_tick.tzinfo) - last_tick).total_seconds()
        if lag > stale_seconds:
            risks.append(f"盘中心跳滞后 {int(lag)} 秒，超过阈值 {stale_seconds} 秒")
    if not trade_summary["query_ok"]:
        risks.append("订单查询未知，不能断言无拒单或在途：" + trade_summary["error"])
    elif any(r["category"] in {"submission_unknown", "unclassified"} for r in trade_summary["open_orders"]):
        risks.append("会话仍有送达或终态未确认的委托，核对券商对账")
    for check in trade_summary['price_checks']:
        if check['status'] == 'legal_price_rejected':
            risks.append(f"本地价格拒单 {check['id']}：按同股上一交易日未复权昨收和订单限幅是合法价")
        elif check['status'] == 'unknown':
            suggestions.append(f"本地拒单 {check['id']} 的真实价格边界缺证，不能定性误拒")
    if trade_summary["query_ok"] and trade_summary["recent_counts"].get("broker_rejected"):
        suggestions.append("最近有券商拒单，按具体订单及拒因核对，不与本地价格保护合并")
    if trade_summary["query_ok"] and trade_summary["submission_unknown_ratio_recent"] > 0.05:
        suggestions.append(
            f"最近交易 submission_unknown 占比 {trade_summary['submission_unknown_ratio_recent']:.2%}，"
            "需观察 gm-api agent 下单确认与 /orders/query 找回链路"
        )

if candidate_summary_all.get("ok"):
    if candidate_summary_all.get("seconds", 0) > 20:
        risks.append(f"candidate-summary 全量接口耗时 {candidate_summary_all['seconds']} 秒，超过 20 秒")
else:
    risks.append("candidate-summary 全量接口不可用")

tick_candidate_note_consistency = {
    "status": "unknown",
    "reason": "group_summary_unavailable",
    "summary_derived": None,
    "summary_candidate_total": None,
    "note_counts": None,
    "coverage_note_count": 0,
    "consistent": None,
}
if group_summary_item:
    selection_status = group_summary_item.get("selection_filter_status")
    if selection_status == "selection_filters_contract_degraded":
        suggestions.append("selection_filters 仍处于 contract degraded，需结合 execution_prefilter 一起解读")
    # 候选池覆盖文案一致性（2026-10-16 修复专项）：notes 里的市值覆盖计数必须与
    # market_cap_coverage_summary 同源。旧实现用未过滤股票列表全量作分母，
    # 与 summary 的 scope 分母不同，导致同一接口自相矛盾（生产实例 3197/5572 vs 3044/3044）。
    _mc_summary = group_summary_item.get("market_cap_coverage_summary") or {}
    _mc_derived = _mc_summary.get("derived_count")
    _mc_total = _mc_summary.get("candidate_total")
    _coverage_notes = [
        n
        for n in (group_summary_item.get("notes") or [])
        if isinstance(n, str) and n.startswith("当前市值派生覆盖")
    ]
    _mc_note_nums = None
    if _coverage_notes:
        _m = re.search(r"覆盖\s*(\d+)\s*/\s*(\d+)", _coverage_notes[0])
        if _m:
            _mc_note_nums = (int(_m.group(1)), int(_m.group(2)))
    tick_candidate_note_consistency = {
        "summary_derived": _mc_derived,
        "summary_candidate_total": _mc_total,
        "note_counts": list(_mc_note_nums) if _mc_note_nums else None,
        "coverage_note_count": len(_coverage_notes),
        "consistent": None,
    }
    if _mc_note_nums and _mc_derived is not None and _mc_total is not None:
        tick_candidate_note_consistency["consistent"] = _mc_note_nums == (
            int(_mc_derived),
            int(_mc_total),
        )
        if not tick_candidate_note_consistency["consistent"]:
            risks.append(
                f"候选池市值覆盖文案与 summary 口径漂移：notes {_mc_note_nums[0]}/{_mc_note_nums[1]} "
                f"vs summary {_mc_derived}/{_mc_total}；同一接口存在两套覆盖计数"
            )
    elif _mc_note_nums is None:
        suggestions.append(
            "候选池摘要缺市值覆盖文案，无法核对 notes 与 market_cap_coverage_summary 是否同源"
        )
    if len(_coverage_notes) > 1:
        suggestions.append(
            f"候选池摘要出现 {len(_coverage_notes)} 条市值覆盖文案，应只有 1 条（重算后未去重）"
        )
else:
    suggestions.append(
        "策略组候选池摘要不可用，候选池市值覆盖文案一致性未知"
    )

# tick 预取专项结论：只要 manifest 带协调器快照就报，不依赖 tick 策略成员或交易时段。
# 预取由盘中调度在每个 tick 调用（只受 tick_data lane 门禁），与 tick 策略是否入组无关。
if tick_coordinator_stats or (selected_session_is_active and active_trading_window and tick_enabled_members):
    for _verdict in tick_prefetch_effect.get("verdicts") or []:
        if _verdict.startswith("must_handle:"):
            risks.append("tick 预取专项核查 " + _verdict)
        elif _verdict.startswith(("observe:", "unknown:")):
            suggestions.append("tick 预取专项核查 " + _verdict)

# 分钟线 bucket 缓存回显专项（2026-10-20 部署后）：与预取专项同口径汇入。
if minute_bars_cache_stats or intraday_perf_stats or (selected_session_is_active and active_trading_window):
    for _verdict in minute_bars_cache_effect.get("verdicts") or []:
        if _verdict.startswith("must_handle:"):
            risks.append("分钟线缓存专项核查 " + _verdict)
        elif _verdict.startswith(("observe:", "unknown:")):
            suggestions.append("分钟线缓存专项核查 " + _verdict)

if provider_manifest:
    unavailable = sorted([key for key, value in provider_manifest.items() if value == "unavailable"])
    severe = [key for key in unavailable if key != "itick"]
    if unavailable:
        suggestions.append("数据源降级：" + ", ".join(unavailable))
    if severe:
        risks.append("主链路相关 provider 不可用：" + ", ".join(severe))

# 启动配置：通过 API 获取启动时的关键配置快照
startup_config_data = (startup_config.get("data") or {}) if startup_config.get("ok") else {}
if not startup_config.get("ok"):
    suggestions.append("启动配置 API 不可用，无法验证 .env 配置是否就位")
else:
    # 检查关键配置
    llm_enabled = startup_config_data.get("llm_enabled", False)
    env = startup_config_data.get("env", "")
    if not llm_enabled:
        suggestions.append("启动配置显示 llm_enabled=False，确认 .env 的 LLM_PROVIDER_TYPE / LLM_API_KEY 是否配置（prod 下会硬阻断启动）")
    # env=prod 但仍然启动成功说明 LLM 已配；dev/staging 允许未配，不告警
    if env == "prod" and not llm_enabled:
        risks.append("启动配置自相矛盾：env=prod 且 llm_enabled=False（理论上 _enforce_prod_llm_requirement 会阻断，异常需查）")

# 当前策略健康：dragon_tiger 运行质量 + event 评分方法分布
rh_data = runtime_health.get("data") if runtime_health.get("ok") else None
llm_assessment = {"state": "unknown"}
if isinstance(rh_data, dict):
    dt_section = rh_data.get("dragon_tiger") or {}
    ev_section = rh_data.get("event_score_method") or {}
    dt_total = int(dt_section.get("total_evaluations") or 0)
    dt_ratio = float(dt_section.get("triggered_ratio") or 0.0)
    ev_total = int(ev_section.get("total_events") or 0)
    ev_llm_ratio = float(ev_section.get("llm_ratio") or 0.0)
    ev_fallback_ratio = float(ev_section.get("legacy_fallback_ratio") or 0.0)

    # dragon_tiger 已改为"已完成交易日 × 唯一标的"口径。先检查源样本与
    # 运行池优先保留率，不能再对分钟快照累计触发率直接调阈值。
    dt_daily = [item for item in (dt_section.get("daily") or []) if isinstance(item, dict)]
    current_dt_runtime = dt_section.get("current_runtime") or {}
    source_insufficient_days = [
        item.get("trade_date")
        for item in dt_daily
        if int(item.get("max_cross_section_sample_count") or 0) < 30
    ]
    if source_insufficient_days:
        suggestions.append(
            "dragon_tiger 以下交易日横向样本不足 30："
            + ", ".join(str(day) for day in source_insufficient_days)
            + "；先核查龙虎榜上游/预热，不调整 min_cross_section_pct"
        )
    priority_recall = current_dt_runtime.get("runtime_priority_recall")
    top_signal_recall = current_dt_runtime.get("top_signal_recall")
    if isinstance(priority_recall, (int, float)) and priority_recall < 0.9:
        risks.append(
            f"dragon_tiger 运行池仅保留 {priority_recall:.1%} 的有效龙虎榜候选，"
            "候选预算正在丢失策略信号"
        )
    if isinstance(top_signal_recall, (int, float)) and top_signal_recall < 0.9:
        risks.append(
            f"dragon_tiger 运行池仅保留 {top_signal_recall:.1%} 的龙虎榜高分标的，"
            "需检查候选优先排序"
        )
    if len(dt_daily) >= 3:
        recent_daily = dt_daily[-3:]
        trigger_counts = [int(item.get("unique_triggered") or 0) for item in recent_daily]
        source_healthy = not any(
            int(item.get("max_cross_section_sample_count") or 0) < 30
            for item in recent_daily
        )
        priority_healthy = not isinstance(priority_recall, (int, float)) or priority_recall >= 0.9
        top_signal_healthy = not isinstance(top_signal_recall, (int, float)) or top_signal_recall >= 0.9
        if source_healthy and priority_healthy and top_signal_healthy and all(count < 5 for count in trigger_counts):
            suggestions.append(
                "dragon_tiger 连续 3 个已完成交易日唯一触发数低于 5，且源样本与运行池保留正常；"
                "可评估将 min_cross_section_pct 从 0.85 小幅下调至 0.80"
            )
        if any(count > 15 for count in trigger_counts):
            suggestions.append(
                "dragon_tiger 最近 3 个交易日存在唯一触发数超过 15，"
                "需复核 min_cross_section_pct 是否过松"
            )
    method_counts = ev_section.get("score_method_counts") or {}
    llm_assessment = assess_llm_call_failures(ev_section, startup_config_data.get("llm_enabled"), now_cst.tzinfo)
    llm_state = llm_assessment["state"]
    failure_summary = ""
    if llm_assessment["threshold_exceeded"]:
        last_failed = parse_iso(llm_assessment["last_failed_scored_at"])
        later_success = llm_assessment["success_events_after"]
        failure_summary = f"event 链路 llm_call_failed_keyword 样本累计 {llm_assessment['failed_events']}/{ev_total}（>10%）。"
        if last_failed and type(later_success) is int:
            failure_summary += f"最近一次回退评分 {last_failed.isoformat(timespec='seconds')}，此后有响应时间的成功事件 {later_success} 条。"
        else:
            failure_summary += "缺少最近失败及后续响应时序。"
    auth = ev_section.get("llm_auth") or {}
    if llm_state == "auth_pending":
        risks.append(
            f"{failure_summary}公告 LLM 认证被拒（HTTP 401）：最近 {llm_assessment['last_rejected_at'] or '时间未知'}；"
            f"样本内被拒事件 {auth.get('rejected_events')} 条，同批跳过 {auth.get('skipped_events')} 条。"
            "未核实此后评分成功，先核对服务地址和凭证，不调预算"
        )
    elif llm_state == "unresolved":
        risks.append(failure_summary + "未确认恢复，核对 LLM 服务、凭证与网络，勿直接调预算")
    elif llm_state == "recovered":
        auth_note = "曾有 401；" if llm_assessment["last_rejected_at"] else ""
        suggestions.append(f"{failure_summary}{auth_note}最近成功响应 {llm_assessment['last_success_at']}，历史累计超线，观察有无新增失败")
    elif llm_state == "unknown":
        suggestions.append("事件评分样本或评分方式计数缺失，无法判断 LLM 失败比例")
    elif llm_assessment["last_rejected_at"]:
        suggestions.append(f"公告 LLM 曾有 401，此后样本已有成功评分 {llm_assessment['last_success_at']}，不代表全部恢复")
    if llm_state in ("within_threshold", "recovered") and ev_total >= 100 and ev_llm_ratio < 0.30 and ev_fallback_ratio > 0.40:
        suggestions.append(
            f"event 评分链路 LLM 占比 {ev_llm_ratio:.2%}、legacy_fallback 占比 {ev_fallback_ratio:.2%}（样本 {ev_total}）；"
            " 核对配置、预算与回退原因，不直接调整预算"
        )
    # budget_exceeded 占比过高单独提示
    budget_count = int(method_counts.get("llm_budget_exceeded_keyword") or 0)
    if llm_state in ("within_threshold", "recovered") and ev_total > 0 and budget_count / ev_total > 0.30:
        suggestions.append(
            f"event 链路 llm_budget_exceeded_keyword 占比 {budget_count}/{ev_total}，"
            "核对实际预算与截断分布，再评估是否需要调整"
        )
    # 新增：LLM 恢复到高健康度 → 如果曾因噪声上调过 budget,可评估是否回调
    if llm_state == "within_threshold" and ev_total >= 200 and ev_llm_ratio > 0.70 and budget_count == 0 and ev_fallback_ratio < 0.05:
        suggestions.append(
            f"event 链路 LLM 占比 {ev_llm_ratio:.2%}（样本 {ev_total}），budget_exceeded=0 且 legacy_fallback<5%；"
            "若曾把 llm_call_budget_per_run 从 200 上调到 500，可考虑回调观察：若仍健康则长期保留 500，否则回 200 节省成本"
        )
else:
    risks.append("runtime-health API 不可用：" + (runtime_health.get("error") or "响应格式异常"))

# ---------------------------------------------------------------------------
# 当日龙虎榜 T-1 拉取失败告警：直接读取近 24h 日志，避免只看聚合结果。
# ---------------------------------------------------------------------------
dt_log = run(
    [
        "bash",
        "-lc",
        "docker logs --since 24h q_hunter_app 2>&1 "
        "| grep -E '龙虎榜 T-1 拉取失败|龙虎榜 T-1 榜单为空|模拟盘龙虎榜加载异常' "
        "| tail -5",
    ]
)
dt_log_lines = [line for line in (dt_log.get("output") or "").splitlines() if line.strip()]
if dt_log.get("ok") and dt_log_lines:
    failed_lines = [l for l in dt_log_lines if ("拉取失败" in l or "加载异常" in l)]
    empty_lines = [l for l in dt_log_lines if "榜单为空" in l]
    if failed_lines:
        risks.append(
            "当日龙虎榜 T-1 拉取失败/不可用（近 24h 日志）:\n"
            + "\n".join(failed_lines[:3])
            + "\n后果：截面分位 100% 回退 legacy_source_sample_insufficient，"
            "先查上游 AkShare/Eastmoney 与缓存 TTL"
        )
    if empty_lines:
        suggestions.append(
            "当日龙虎榜 T-1 榜单为空（近 24h 日志）：" + empty_lines[0][:160]
        )
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 当前账户浮盈落袋与资金不变量
# ---------------------------------------------------------------------------


def _dec(value):
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _floor_step(amount, step):
    if amount is None or step is None or step <= 0:
        return None
    return ((amount / step).to_integral_value(rounding=ROUND_DOWN) * step).quantize(
        Decimal("0.01")
    )


sweep_ledger = fetch(f"{BASE}/paper-trading/sweep/ledger")
sweep_events = fetch(f"{BASE}/paper-trading/sweep/events?limit=30")
sweep_silence = fetch(f"{BASE}/paper-trading/sweep/order-silence", timeout=max(20, TIMEOUT))
sweep_realization = fetch(f"{BASE}/paper-trading/sweep/realization/orders?limit=100")
sweep_capital_hold_log = run(
    [
        "bash",
        "-lc",
        "docker logs --since 12h q_hunter_app 2>&1 "
        "| grep -o 'capital_hold=[0-9.]*' | tail -3 | tr '\\n' ' '",
    ]
)

sweep_summary = {"enabled": False, "state": "unknown"}
ledger_data = sweep_ledger.get("data") if sweep_ledger.get("ok") else None

if not sweep_ledger.get("ok"):
    sweep_summary["state"] = "api_unavailable"
    risks.append("profit sweep 台账 API 不可用：" + (sweep_ledger.get("error") or ""))
elif not isinstance(ledger_data, dict) or not ledger_data.get("exists"):
    sweep_summary["state"] = "not_enabled"
    risks.append("profit sweep 台账不存在或未启用，与当前生产配置不一致")
else:
    status = ledger_data.get("status")
    ratio = _dec(ledger_data.get("sweep_ratio"))
    step = _dec(ledger_data.get("sweep_step"))
    trigger = _dec(ledger_data.get("sweep_trigger"))
    locked = _dec(ledger_data.get("locked_in_account"))
    capital_hold = _dec(ledger_data.get("capital_hold"))
    backing_required = _dec(ledger_data.get("backing_required"))
    last_settled = ledger_data.get("last_settled_trade_date")
    sweep_summary.update(
        {
            "enabled": True,
            "state": status,
            "account_id": ledger_data.get("account_id"),
            "principal": ledger_data.get("principal"),
            "profit_high_water": ledger_data.get("profit_high_water"),
            "swept_total": ledger_data.get("swept_total"),
            "withdrawn_total": ledger_data.get("withdrawn_total"),
            "locked_in_account": ledger_data.get("locked_in_account"),
            "capital_hold": ledger_data.get("capital_hold"),
            "pending_realization": ledger_data.get("pending_realization"),
            "realization_inflight": ledger_data.get("realization_inflight"),
            "realized_cash_reserved": ledger_data.get("realized_cash_reserved"),
            "config": {
                "sweep_ratio": ledger_data.get("sweep_ratio"),
                "sweep_trigger": ledger_data.get("sweep_trigger"),
                "sweep_step": ledger_data.get("sweep_step"),
            },
            "last_settled_trade_date": last_settled,
        }
    )

    if status == "alarm_readonly":
        risks.append(
            "profit sweep 台账处于 alarm_readonly（背书缺口）：账户现金低于在账锁定额，"
            "结算已停摆，需核对是否有未登记的外部出入金"
        )
    elif status != "enabled":
        risks.append(f"profit sweep 台账状态为 {status}，与当前 enabled 配置不一致")

    # —— 当前交易日结算及时性：15:30 起进入结算窗口；15:45 后应完成 ——
    today_str = now_cst.date().isoformat()
    current_minutes = now_cst.hour * 60 + now_cst.minute
    is_current_trade_day = (group_summary_item or {}).get("trade_date") == today_str
    in_settle_window = 15 * 60 + 30 <= current_minutes < 15 * 60 + 45
    after_settle_deadline = current_minutes >= 15 * 60 + 45
    settled_today = last_settled == today_str
    if not is_current_trade_day:
        settlement_state = "not_due"
    elif settled_today:
        settlement_state = "settled"
    elif current_minutes < 15 * 60 + 30:
        settlement_state = "waiting_window"
    elif in_settle_window:
        settlement_state = "pending_scheduler"
    else:
        settlement_state = "overdue"
    sweep_summary["today_settlement"] = {
        "trade_date": today_str,
        "is_trade_day": is_current_trade_day,
        "state": settlement_state,
        "last_settled_trade_date": last_settled,
    }
    if status == "enabled" and is_current_trade_day and in_settle_window and not settled_today:
        suggestions.append(
            f"profit sweep 已进入结算窗口但尚未 settle（当前 {now_cst.strftime('%H:%M')}）；"
            "15:45 后仍未完成再按异常处理"
        )
    if status == "enabled" and is_current_trade_day and after_settle_deadline and not settled_today:
        risks.append(
            f"profit sweep 当日（{today_str}）结算未完成，last_settled_trade_date={last_settled}；"
            "先看订单静默与 bridge 查询是否失败，必要时 strict 对账后手工 settle"
        )

    # —— 背书校验（以 bridge 实际可用现金为准）——
    bridge_available_cash = None
    acct_payload = (bridge_account_snapshot or {}).get("data")
    if isinstance(acct_payload, dict):
        bridge_available_cash = _dec(
            acct_payload.get("available_cash")
            if acct_payload.get("available_cash") is not None
            else acct_payload.get("cash")
        )
    sweep_summary["bridge_available_cash"] = (
        str(bridge_available_cash) if bridge_available_cash is not None else None
    )
    if (
        bridge_available_cash is not None
        and backing_required is not None
        and bridge_available_cash < backing_required - Decimal("1")
    ):
        risks.append(
            f"profit sweep 背书缺口：bridge 可用现金 {bridge_available_cash} < "
            f"应背书额 {backing_required}（locked+reserved）"
        )

    # —— 从持久事件读回并重算 target_swept 与锁定额 ——
    if not sweep_events.get("ok"):
        risks.append("profit sweep 事件 API 不可用，无法读回结算与 sweep 事件核对资金口径")
    events_payload = sweep_events.get("data") if sweep_events.get("ok") else None
    events = (events_payload or {}).get("items") if isinstance(events_payload, dict) else None
    latest_settlement = None
    settlement_sweeps = {}
    if isinstance(events, list):
        for item in events:
            if not isinstance(item, dict):
                continue
            if item.get("event_type") == "settlement" and latest_settlement is None:
                latest_settlement = item
            if item.get("event_type") == "sweep":
                settlement_sweeps.setdefault(item.get("trade_date"), item)
        sweep_summary["recent_event_types"] = [
            {"event_type": i.get("event_type"), "trade_date": i.get("trade_date")}
            for i in events[:8]
            if isinstance(i, dict)
        ]

    if latest_settlement is not None:
        payload = latest_settlement.get("payload") or {}
        eligible_profit = _dec(payload.get("eligible_profit"))
        actual_target = _dec(payload.get("target_swept"))
        lockable_total = _dec(payload.get("lockable_total"))
        expected_target = None
        if eligible_profit is not None and step is not None:
            expected_target = _floor_step(max(eligible_profit, Decimal("0")), step)
        snap = payload.get("before") if isinstance(payload.get("before"), dict) else {}
        legacy_ratio = _dec(snap.get("sweep_ratio"))
        if legacy_ratio is None:
            legacy_ratio = ratio
        legacy_trigger = _dec(snap.get("sweep_trigger"))
        if legacy_trigger is None:
            legacy_trigger = trigger
        legacy_step = _dec(snap.get("sweep_step")) or step
        legacy_expected = None
        if (
            eligible_profit is not None
            and legacy_ratio is not None
            and legacy_trigger is not None
            and legacy_step is not None
        ):
            if eligible_profit >= legacy_trigger:
                legacy_expected = _floor_step(eligible_profit * legacy_ratio, legacy_step)
            else:
                legacy_expected = Decimal("0.00")
        actual_q = (
            actual_target.quantize(Decimal("0.01")) if actual_target is not None else None
        )
        target_match = expected_target is not None and actual_q == expected_target
        legacy_match = (
            not target_match
            and legacy_expected is not None
            and actual_q == legacy_expected.quantize(Decimal("0.01"))
        )
        verification = {
            "trade_date": latest_settlement.get("trade_date"),
            "eligible_profit": str(eligible_profit) if eligible_profit is not None else None,
            "actual_target_swept": str(actual_target) if actual_target is not None else None,
            "expected_target_swept": str(expected_target) if expected_target is not None else None,
            "formula": "floor(eligible_profit / sweep_step) * sweep_step；触发线与锁定比例已停用",
            "target_swept_match": target_match,
            "legacy_formula_match": legacy_match,
            "lockable_total": str(lockable_total) if lockable_total is not None else None,
        }
        if legacy_match:
            verification["note"] = (
                "最近一次结算仍按已停用的触发线/半额比例计算，不视为账实不符；"
                "新规则自下一交易日结算生效，水下时锁定增量为 0"
            )
        # sweep 事件金额必须等于当日 lockable_total
        same_day_sweep = settlement_sweeps.get(latest_settlement.get("trade_date"))
        if same_day_sweep is not None:
            sweep_amount = _dec((same_day_sweep.get("payload") or {}).get("amount"))
            verification["sweep_event_amount"] = (
                str(sweep_amount) if sweep_amount is not None else None
            )
            verification["sweep_amount_match"] = (
                sweep_amount is not None
                and lockable_total is not None
                and sweep_amount == lockable_total
            )
            if verification["sweep_amount_match"] is False:
                risks.append(
                    f"profit sweep 当日 sweep 事件金额 {sweep_amount} 与 lockable_total "
                    f"{lockable_total} 不一致，锁定额账实不符"
                )
        elif lockable_total is not None and lockable_total > 0:
            risks.append(
                f"profit sweep 结算 lockable_total={lockable_total} 但缺少对应 sweep 事件，事件流不完整"
            )
        if expected_target is not None and not target_match and not legacy_match:
            risks.append(
                f"profit sweep 锁定目标口径不符：实际 target_swept={actual_target}，"
                f"按 floor({eligible_profit} / {step}) × {step} 应为 {expected_target}"
            )
        sweep_summary["settlement_verification"] = verification

    # —— sizing 是否真的看到了锁定额：盘中日志 capital_hold vs 台账 capital_hold ——
    log_holds = []
    if sweep_capital_hold_log.get("ok"):
        log_holds = re.findall(r"capital_hold=([0-9.]+)", sweep_capital_hold_log.get("output") or "")
    sweep_summary["intraday_log_capital_hold"] = log_holds
    if log_holds and capital_hold is not None:
        latest_log_hold = _dec(log_holds[-1])
        sweep_summary["intraday_log_capital_hold_latest"] = str(latest_log_hold)
        if latest_log_hold is not None and abs(latest_log_hold - capital_hold) > Decimal("1"):
            risks.append(
                f"profit sweep sizing 口径不一致：盘中日志 capital_hold={latest_log_hold}，"
                f"台账 capital_hold={capital_hold}；买入 sizing 可能未扣减锁定额"
            )
    elif capital_hold is not None and capital_hold > 0 and not log_holds:
        suggestions.append(
            "profit sweep 台账 capital_hold>0 但近 12 小时盘中日志未见 capital_hold 字段；"
            "非交易时段属正常，交易时段需确认盘中 tick 是否在跑"
        )

    # —— 变现执行器、订单与占用不变量 ——
    realization_payload = sweep_realization.get("data") if sweep_realization.get("ok") else None
    if isinstance(realization_payload, dict):
        realization_enabled = bool(realization_payload.get("enabled"))
        orders = realization_payload.get("items") or []
        non_terminal_statuses = {
            "pending",
            "submitted",
            "accepted",
            "partially_filled",
            "pending_cancel",
            "submission_unknown",
            "reconcile_pending_price",
        }
        non_terminal = [
            o
            for o in orders
            if isinstance(o, dict) and o.get("status") in non_terminal_statuses
        ]
        occupied_sum = Decimal("0")
        for o in non_terminal:
            amount = _dec(o.get("occupied_amount"))
            if amount is not None:
                occupied_sum += amount
        inflight = _dec(ledger_data.get("realization_inflight"))
        sweep_summary["realization"] = {
            "enabled": realization_enabled,
            "order_count": len(orders),
            "non_terminal_count": len(non_terminal),
            "occupied_sum": str(occupied_sum),
            "ledger_inflight": str(inflight) if inflight is not None else None,
            "inflight_matches_occupied": (
                inflight is not None and inflight == occupied_sum
            ),
            "pending_price_orders": [
                o.get("client_order_id")
                for o in non_terminal
                if o.get("status") == "reconcile_pending_price"
            ],
        }
        if inflight is not None and inflight != occupied_sum:
            risks.append(
                f"profit sweep 占用不变量被破坏：台账 realization_inflight={inflight}，"
                f"未终态订单 occupied_amount 合计={occupied_sum}"
            )
        stuck = sweep_summary["realization"]["pending_price_orders"]
        if stuck:
            risks.append(
                f"profit sweep 有 {len(stuck)} 笔变现订单卡在 reconcile_pending_price："
                f"{stuck}；会持续破坏订单静默并阻塞结算，先 POST /sweep/realization/reconcile，"
                "仍不恢复则用 /sweep/realization/force-close（需 note）"
            )
        if not realization_enabled:
            risks.append("profit sweep 变现执行器未启用，与当前生产配置不一致；禁止巡检自动开启")
    else:
        risks.append("profit sweep 变现订单 API 不可用，无法核对占用不变量")

    # —— 订单静默（结算前置条件）——
    silence_payload = sweep_silence.get("data") if sweep_silence.get("ok") else None
    if isinstance(silence_payload, dict):
        sweep_summary["order_silence"] = silence_payload
        if silence_payload.get("reason") == "bridge_query_failed":
            risks.append(
                "profit sweep 订单静默判定失败（bridge 查询不可用）：结算/提现按设计保守停摆，"
                "需先修 bridge"
            )
    else:
        risks.append("profit sweep 订单静默 API 不可用，无法确认结算前置条件")

    # —— 提现在途提醒 ——
    pending_withdrawal = _dec(ledger_data.get("pending_withdrawal"))
    if pending_withdrawal is not None and pending_withdrawal > 0:
        suggestions.append(
            f"profit sweep 存在在途提现申请 {pending_withdrawal}；"
            "需在次日 09:30 前 confirm（校验现金差）或 cancel，否则盘中窗口会自动过期"
        )

# —— 日级 worker 耗时与结算阻塞判定 ——
_dw_completed = daily_worker_perf["completed_execution"]
_dw_today = assess_today_execution(
    daily_worker_perf, selected_session or {}, now_cst, runtime_phase, (group_summary_item or {}).get("trade_date")
)
daily_worker_perf["today_execution"] = _dw_today
_dw_predownload_thread = daily_worker_perf.get("predownload_thread") or {}
_dw_predownload_seconds = (_dw_predownload_thread.get("last_profile") or {}).get("predownload_seconds")
_dw_order_gate = daily_worker_perf.get("order_gate") or {}
_dw_blocked_seconds = daily_worker_perf.get("sweep_settle_blocked_seconds")

if daily_inputs.get('zero_current_coverage'):
    risks.append(f"{daily_inputs['trade_date']} 盘后实评 {daily_inputs['daily_rows']} 只，目标日价格交付为零（旧价已隔离）；核查同时点主备源")
if daily_inputs['status'] == 'FAIL':
    risks.append(f"{daily_inputs['trade_date']} 盘后策略行情日期或因子矛盾，{daily_inputs['violations']} 只证券；见 daily_bar_inputs")
elif _dw_today['report_ready'] and daily_inputs['status'] in ('PARTIAL', 'UNKNOWN'):
    suggestions.append(f"{daily_perf.get('trade_date')} 盘后行情：" + ('当日价柱、相邻昨收或换手未齐，依赖它的判断不能算已评估' if daily_inputs['status']=='PARTIAL' else '缺少同次任务完整逐票证据，不能验证日期'))
if daily_worker_perf.get("worker_stuck") is True:
    risks.append(
        "日级 worker 已被判定 stuck（last_started_at="
        + str(daily_worker_perf.get("last_started_at"))
        + "）；结算已不再被它阻塞，但提现申请闸门仍会被挡"
    )
if daily_worker_perf.get("last_error"):
    risks.append("日级 worker 最近错误：" + str(daily_worker_perf.get("last_error")))
if (_dw_predownload_thread.get("last_error")):
    suggestions.append(
        "分钟线预热最近错误：" + str(_dw_predownload_thread.get("last_error"))
    )
if _dw_today["slow"] is True:
    risks.append(
        f"会话 {_dw_completed['session_id']} {_dw_completed['trade_date']} 日级决策耗时 "
        f"{_dw_completed['seconds'] / 60:.1f} 分钟（>30 分）；"
        "核对同次任务分步耗时与取数观测覆盖，不据此推断交易或结算阻断"
    )
if isinstance(_dw_predownload_seconds, (int, float)) and _dw_predownload_seconds > 900:
    risks.append(
        "收盘后分钟线预热耗时 "
        + str(round(_dw_predownload_seconds / 60, 1))
        + " 分钟（>15 分）；已移出 worker 线程，仅影响次日盘中缓存新鲜度"
    )
if isinstance(_dw_blocked_seconds, (int, float)) and _dw_blocked_seconds > 300:
    risks.append(
        "profit sweep 结算因下单段互斥被推迟 "
        + str(round(_dw_blocked_seconds / 60, 1))
        + " 分钟（>5 分，正常应为秒级）；查下单段是否异常长或下单门未释放"
    )
if isinstance(_dw_order_gate.get("orders_forced"), int) and _dw_order_gate["orders_forced"] > 0:
    risks.append(
        "下单门曾在未获取的情况下放行下单 orders_forced="
        + str(_dw_order_gate["orders_forced"])
        + "：下单与结算可能并发过，必须核对当日 capital_hold 与背书告警"
    )
if isinstance(_dw_order_gate.get("stale_reclaimed"), int) and _dw_order_gate["stale_reclaimed"] > 0:
    risks.append(
        "下单门持有超时被强制回收 stale_reclaimed="
        + str(_dw_order_gate["stale_reclaimed"])
        + "：下单段挂死过（>600s），查 bridge 下单是否卡死"
    )
if _dw_today["state"] == "returned_unverified":
    suggestions.append("当日日级任务已返回，但缺同会话的持久完成明细；耗时与来源未知")
elif _dw_today["state"] == "overdue":
    risks.append(
        f"当日日级任务未见完成证据：当前交易日={_dw_today['trade_date']}，"
        f"最近持久完成 trade_date={_dw_completed.get('trade_date')}；核对当日任务日志和日级快照"
    )
elif _dw_today["state"] == "unknown" and (now_cst.hour, now_cst.minute) >= (15, 45):
    suggestions.append("当日日级任务状态未知，核对交易日、调度线程与同会话完成记录")
if _dw_today["report_ready"]:
    recheck = daily_inputs.get("closing_recheck") or {}
    if recheck.get("status") in ("mismatch", "partial"):
        suggestions.append("日线补后免查与逐票用价未完全对齐，核对同次日历、来源和缺价记录；见 closing_recheck")

bridge_health_account = (
    bridge_health_data.get("account")
    if isinstance(bridge_health_data.get("account"), dict)
    else {}
)
current_account_summary = {
    "account_id": account_snapshot_data.get("account_id") or bridge_account_id,
    "total_equity": account_snapshot_data.get("total_equity"),
    "total_assets": bridge_health_account.get("total_assets"),
    "available_cash": account_snapshot_data.get("available_cash"),
    "market_value": account_snapshot_data.get("market_value"),
    "floating_pnl": account_snapshot_data.get("floating_pnl")
    if account_snapshot_data.get("floating_pnl") is not None
    else bridge_health_account.get("floating_pnl"),
    "frozen_cash": bridge_health_account.get("frozen_cash"),
    "position_count": account_snapshot_data.get("position_count"),
}
selected_session_summary = {
    "id": (selected_session or {}).get("id"),
    "is_active": selected_session_is_active,
    "stale_closed_fallback": bool(selected_session) and not selected_session_is_active,
    "group_id": (selected_session or {}).get("group_id"),
    "group_name": (selected_session or {}).get("group_name"),
    "status": (selected_session or {}).get("status"),
    "last_intraday_tick_at": session_data.get("last_intraday_tick_at")
    or (selected_session or {}).get("last_intraday_tick_at"),
    "position_count": session_data.get("position_count")
    or (selected_session or {}).get("position_count"),
    "current_equity": session_data.get("current_equity")
    or (selected_session or {}).get("current_equity"),
    "available_cash": session_data.get("available_cash")
    or (selected_session or {}).get("available_cash"),
}
action_status = "blocked" if risks else ("attention" if suggestions else "healthy")

result = {
    "collected_at": now_cst.isoformat(),
    "service_connectivity": {
        "container_status": docker_ps,
        "app_health": app_health,
        "system_config": system_config,
        "startup_config": startup_config_data if startup_config.get("ok") else None,
        "bridge": {
            "health": bridge_health,
            "terminal_health": bridge_terminal_health,
            "url": bridge_base_url,
            "account_id": bridge_account_id,
            "bearer_token_configured": bool(bridge_token),
        },
        "gm_api_agent": {
            "health": bridge_agent_health,
            "session": bridge_session_status,
            "command_queue": command_queue_summary,
        },
        "account_api": {
            "ok": bridge_account_snapshot.get("ok"),
            "seconds": bridge_account_snapshot.get("seconds"),
            "error": bridge_account_snapshot.get("error"),
        },
    },
    "trading_business": {
        "runtime_phase": runtime_phase,
        "intraday_runtime": intraday_runtime,
        "selected_session": selected_session_summary,
        "orders": trade_summary,
        # 入场闸门回显（只读 manifest 原值；缺失保留 None，不推断为 0）：
        # 槽位占用、早段预算状态、涨停排队买单撤单时限（T8a，盘中周期才写入）。
        "entry_gate": {
            "entry_slot": session_input_manifest.get("entry_slot"),
            "config_generation_id": (
                (session_input_manifest.get("config_generation") or {}).get("generation_id")
            ),
            "open_window_buy_budget_state": session_input_manifest.get(
                "open_window_buy_budget_state"
            ),
            "limit_up_hold_cancel": session_input_manifest.get("limit_up_hold_cancel"),
        },
        "positions": {
            "summary": position_book_summary,
            "items": position_summary,
        },
        "candidate_pool": {
            "group_summary": group_summary_item,
            "market_cap_note_consistency": tick_candidate_note_consistency,
            "group_preview": (
                group_preview.get("data")
                if group_preview and group_preview.get("ok")
                else group_preview
            ),
            "all_groups_probe": candidate_summary_all,
        },
        "market_universe": base_snapshot,
    },
    "data_source_quality": {
        "provider_manifest": provider_manifest,
        "stockdb": stockdb_probe_summary,
        "completed_cycle_inputs": cycle_inputs,
        "tick": data_source_strategy_summary.get("tick"),
        "index_rebalance": data_source_strategy_summary.get("index_rebalance"),
        "main_money_flow": data_source_strategy_summary.get("main_money_flow"),
        "eastmoney": {
            "client_snapshot": eastmoney_client_snapshot,
            "error_history": eastmoney_error_history,
            "snapshot_scope": "active session 完成盘中周期后写入；非盘中为空不代表故障",
        },
        "db_probe": data_source_strategy_summary.get("db_probe"),
    },
    "strategy_health": {
        "runtime_versions": session_input_manifest.get("runtime_versions"),
        "config_generation": session_input_manifest.get("config_generation"),
        "intraday_bars_stats": completed_manifest.get("intraday_bars_stats"),
        "quote_price_quality": quote_price_quality,
        "dragon_tiger_premarket_refresh": config_data.get("paper_trading_dragon_tiger_premarket_refresh"),
        "session_members": data_source_strategy_summary.get("session_members"),
        "latest_strategy_status": strategy_status_summary,
        "runtime_health": runtime_health,
        "llm_failure_assessment": llm_assessment,
    },
    "profit_and_capital": {
        "account": current_account_summary,
        "session": {
            "session_id": selected_session_summary.get("id"),
            "is_active": selected_session_summary.get("is_active"),
            "current_equity": selected_session_summary.get("current_equity"),
            "available_cash": selected_session_summary.get("available_cash"),
        },
        "positions": position_book_summary,
        "profit_sweep": sweep_summary,
    },
    "operational_health": {
        "daily_worker": daily_worker_perf,
    },
    "actions": {
        "status": action_status,
        "must_handle": risks,
        "observe": suggestions,
    },
}

print(json.dumps(result, ensure_ascii=False, indent=2))
"""
    return (
        template.replace("__TIMEOUT__", str(timeout))
        .replace("__SESSION_ID__", session_expr)
        .replace(
            "__DAILY_BAR_AUDIT__",
            (
                Path(__file__).resolve().parents[2]
                / "q-hunter-postmarket-review/scripts/daily_bar_audit.py"
            ).read_text(encoding="utf-8"),
        )
        .replace("__COMPLETED_MANIFEST__", inspect.getsource(assess_completed_manifest))
        .replace(
            "__ASSESSMENTS__",
            inspect.getsource(parse_iso)
            + "\n\n"
            + inspect.getsource(assess_daily_worker_execution)
            + "\n\n"
            + inspect.getsource(assess_today_execution)
            + "\n\n"
            + inspect.getsource(assess_llm_call_failures)
            + "\n\n"
            + inspect.getsource(assess_minute_bars_cache)
            + "\n"
            + inspect.getsource(assess_tick_prefetch)
            + "\n"
            + inspect.getsource(assess_source_error_history)
            + "\n\n"
            + inspect.getsource(assess_tick_freshness_and_upstream)
            + "\n\n"
            + inspect.getsource(assess_quote_price_fields)
            + "\n\n"
            + inspect.getsource(assess_completed_manifest)
            + "\n\n"
            + inspect.getsource(assess_cycle_inputs),
        )
    )


def run_remote_python(script: str) -> str:
    proc = subprocess.run(
        ["ssh", "qh", "python3", "-"],
        input=script,
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        message = proc.stderr.strip() or proc.stdout.strip() or "远端执行失败"
        raise RuntimeError(message)
    return proc.stdout


def observe_reserve_recovery(payload, cache_dir):
    """只在本机保留待复核周期；绝不把同一周期或隔日、跨代观察算作恢复。"""
    import os
    import tempfile
    from datetime import datetime

    trade = payload["trading_business"]
    cycle = payload["data_source_quality"]["completed_cycle_inputs"]
    effect = payload["data_source_quality"]["tick"]["prefetch_effect"]
    session = trade["selected_session"]
    if not session.get("is_active") or cycle.get("status") != "observed":
        return
    key = cycle["cycle_id"]
    group = cycle.get("config_generation_id")
    target = cycle.get("target_count")
    if not group or not isinstance(target, int) or target <= 0:
        return
    path = cache_dir / ("reserve-%s.json" % session["id"])
    prior = json.loads(path.read_text()) if path.is_file() else None
    now = datetime.fromisoformat(cycle["completed_at"])
    scope = [group, key.split(":")[1], target]
    if (
        prior
        and prior["scope"] == scope
        and prior["cycle_id"] != key
        and now > datetime.fromisoformat(prior["completed_at"])
    ):
        # 仅判读确实观察到的下一充足轮；跳过了中间周期就不能断言立即恢复。
        lag = (
            datetime.strptime(key.rsplit(":", 1)[1], "%H%M")
            - datetime.strptime(prior["cycle_id"].rsplit(":", 1)[1], "%H%M")
        ).total_seconds()
        ample = (
            effect["load_status"] == "complete"
            and effect.get("partial_evaluation") is False
        )
        if ample and 0 < lag <= effect["interval_seconds"]:
            n = cycle["evaluated_count"]
            effect["reserve_followup"] = {
                "from": prior["cycle_id"],
                "to": key,
                "evaluated": n,
                "target": target,
                "held_previously_verified": prior["missing_held_symbols"] == [],
            }
            if n + len(cycle["suspended_symbols"]) < target:
                msg = f"委托预留后的充足周期仍只评估 {n}/{target} 只，需核对缺票"
                payload["actions"]["must_handle"].append(msg)
                payload["actions"]["status"] = "blocked"
        elif ample:
            effect["reserve_followup"] = {
                "from": prior["cycle_id"],
                "to": key,
                "immediate_recovery": "unknown_not_consecutively_observed",
            }
    if (
        effect.get("partial_evaluation_reason") == "deadline_reserved_for_orders"
        and effect.get("partial_evaluation") is True
    ):
        cache_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=cache_dir, delete=False) as f:
            json.dump(
                {
                    **{
                        k: cycle[k]
                        for k in ("cycle_id", "completed_at", "missing_held_symbols")
                    },
                    "scope": scope,
                },
                f,
            )
        os.replace(f.name, path)
    elif prior and prior["cycle_id"] != key:
        path.unlink(missing_ok=True)


def main() -> int:
    import os
    from pathlib import Path

    args = parse_args()
    try:
        output = run_remote_python(build_remote_script(args.timeout, args.session_id))
        payload: Any = json.loads(output)
        try:
            observe_reserve_recovery(
                payload,
                Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
                / "q-hunter-daily-ops",
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            payload["actions"]["observe"].append(f"委托预留的跨轮证据未知：{exc}")
            if payload["actions"]["status"] == "healthy":
                payload["actions"]["status"] = "attention"
    except Exception as exc:
        print(
            json.dumps(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
