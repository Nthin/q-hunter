"""StockDB 在线 MCP 数据源 provider（stockdb-mcp-integration-plan-20260730）。

镜像消费模式：本 provider 仅供盘后批任务 / 探测脚本 / 研究脚本调用；
因子、策略、筛选等消费方永远只读本地镜像表，绝不直连 MCP。

护栏（plan §4）:
- 总开关 ``stockdb_mcp_enabled`` 默认 false;
- 每日调用预算 KD-5 分域（2026-08-03 修订）：非 tick 总闸 ``daily_budget=5000`` /
  tick 域独立 ``tick_daily_budget=2880`` / 业务夜镜像 session 预算
  ``mirror_session_budget=2000``；请求间隔 ≥0.5s + 单代码串行；
- 单次调用对 500/超时做退避重试（默认 3 次），并按 AIMD 自适应降速；
- 连续 5 次**逻辑调用**失败（单次调用的重试合并计 1 次）→ 熔断冷却 30 分钟；
- 不经 gmtrade_bridge、不动现有 StockDBProvider、不改任何 base_url。

协议：MCP Streamable HTTP（JSON-RPC 2.0 over POST），自管 ``Mcp-Session-Id``。
参数契约（qh 2026-07-31 以 ``tools/list`` 实测）：
- 工具名统一带 ``stockdb_`` 前缀；
- 参数类型必须逐工具遵循 ``inputSchema``，如 security_info 使用 ``code``、ticks 使用字符串 ``security``；
- ``security_list`` 类工具事实上限 1 代码/次（≥2 报"宽带限制批量请求"）；
- ``get_fundamentals(table=valuation)`` 的 code 必须带 ``.XSHE``/``.XSHG`` 后缀；
- 估值批量/历史一律走 ``get_fundamentals``，``get_valuation`` 退化不接。
"""

from __future__ import annotations

import ast
import json
import logging
import threading
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import requests

from app.core.config import settings
from app.services.data.provider_base import ProviderResult, ProviderStatus

logger = logging.getLogger(__name__)

_CST = ZoneInfo("Asia/Shanghai")
_JSONRPC_VERSION = "2.0"
_MCP_PROTOCOL_VERSION = "2024-11-05"

# 进程级失败域：熔断 / 自适应 pacing 按 domain 隔离（plan §7.1）。
# 非 tick 公共 default 拆分为 7 个独立失败域：一个维度失败不得熔断其它维度。
# 日预算按 domain 分域（KD-5：tick 独立 2880 / 非 tick 共享 5000 总闸），
# 最小请求串行间隔仍进程共享（有意共享上游配额）。
_DOMAIN_LOCK = threading.Lock()
_FAILURE_DOMAINS: dict[str, dict[str, Any]] = {}

# 进程级每日预算与全局限速时间戳（共享）
_BUDGET_LOCK = threading.Lock()
_BUDGET_DAY: str | None = None
_BUDGET_USED = 0
# tick 域独立日预算计数（2026-08-03 KD-5 分域：不与镜像/非 tick 共享）。
# 必须在模块级初始化：global 只声明作用域不创建绑定，未初始化时运行期 NameError
_BUDGET_TICK_DAY: str | None = None
_BUDGET_TICK_USED = 0
_BUDGET_SESSION_KEY: str | None = None
_BUDGET_SESSION_USED = 0
_LAST_REQUEST_AT = 0.0

_DEFAULT_FAILURE_DOMAIN = "default"
_TICK_FAILURE_DOMAIN = "tick"

# 工具 → failure domain 固定映射（plan §7.1 表格）；
# 未列出的工具（探测等）回落实例 failure_domain。
_TOOL_TO_FAILURE_DOMAIN: dict[str, str] = {
    "get_all_securities": "metadata",
    "get_security_info": "metadata",
    "get_billboard_list": "billboard",
    "get_index_stocks": "index",
    "get_index_weights": "index",
    "get_fundamentals": "valuation",
    "get_money_flow": "money_flow",
    "get_extras": "diagnostic",  # is_st
    "get_industry": "diagnostic",
    "get_call_auction": "diagnostic",
    "get_mtss": "diagnostic",
    "get_ticks": "tick",
    "get_last_tick": "tick",
}

# 错误分类（plan §7.2）：
# - policy_denied：403 Request denied by policy → 本轮终止、不重试、不计熔断；
# - rate_limited：429 → 当前 domain 停止、读取 Retry-After；
# - session_expired：401/403(非 policy)/404 → 重建 session 后最多重试 1 次；
# - retryable_server：500/502/503/504/连接超时 → 按上限退避重试；
# - contract_error：业务参数错误 → 非重试、记录契约错误。
_ERROR_TYPE_RETRYABLE_SERVER = "retryable_server"

# 镜像批处理线程级业务夜会话标记：provider 调用自动带上业务夜镜像预算
# （threading.local 保证盘中 tick 等其它线程不受影响）。
_mirror_session_local = threading.local()


def set_mirror_session_key(key: str | None) -> None:
    """设置当前线程的镜像业务夜 key（由镜像调度器在批任务执行期间设置）。"""
    _mirror_session_local.key = str(key) if key else None


def _current_mirror_session_key() -> str | None:
    return getattr(_mirror_session_local, "key", None)


def _domain_state(domain: str) -> dict[str, Any]:
    key = str(domain or _DEFAULT_FAILURE_DOMAIN)
    with _DOMAIN_LOCK:
        st = _FAILURE_DOMAINS.get(key)
        if st is None:
            st = {
                "consecutive_failures": 0,
                "circuit_open_until": 0.0,
                "retry_after_cooldown_until": 0.0,
                "policy_cooldown_until": 0.0,
                "cooldown_reason": None,
                "last_error_type": None,
                "last_error_message": None,
                "last_retryable_error": None,
                "last_success_at": None,  # wall-clock epoch；仅 _record_success 写入
                "pacing_extra_seconds": 0.0,
            }
            _FAILURE_DOMAINS[key] = st
        else:
            # 兼容旧 state 键（进程热升级路径）
            st.setdefault("retry_after_cooldown_until", 0.0)
            st.setdefault("policy_cooldown_until", 0.0)
            st.setdefault("cooldown_reason", None)
            st.setdefault("last_error_type", None)
            st.setdefault("last_error_message", None)
            st.setdefault("last_success_at", None)
        return st


def _reset_runtime_state() -> None:
    """仅供测试复位进程级熔断/预算状态。"""
    global _BUDGET_DAY, _BUDGET_USED, _BUDGET_TICK_DAY, _BUDGET_TICK_USED
    global _BUDGET_SESSION_KEY, _BUDGET_SESSION_USED, _LAST_REQUEST_AT
    with _DOMAIN_LOCK:
        _FAILURE_DOMAINS.clear()
    with _BUDGET_LOCK:
        _BUDGET_DAY = None
        _BUDGET_USED = 0
        _BUDGET_TICK_DAY = None
        _BUDGET_TICK_USED = 0
        _BUDGET_SESSION_KEY = None
        _BUDGET_SESSION_USED = 0
        _LAST_REQUEST_AT = 0.0


class StockDBMcpError(Exception):
    """MCP 调用失败（HTTP/JSON-RPC/工具层错误统一包装）。"""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        status_code: int | None = None,
        error_type: str = _ERROR_TYPE_RETRYABLE_SERVER,
        retry_after_seconds: float | None = None,
    ):
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code
        self.error_type = error_type
        self.retry_after_seconds = retry_after_seconds


def _budget_snapshot() -> dict[str, Any]:
    with _BUDGET_LOCK:
        total = int(settings.stockdb_mcp_daily_budget)
        used = int(_BUDGET_USED or 0)
        return {
            "budget_day": _BUDGET_DAY,
            "budget_used": used,
            "budget_total": total,
            "budget_remaining": max(0, total - used),
        }


def _tick_budget_snapshot() -> dict[str, Any]:
    with _BUDGET_LOCK:
        total = int(settings.stockdb_mcp_tick_daily_budget)
        used = int(_BUDGET_TICK_USED or 0)
        return {
            "budget_day": _BUDGET_TICK_DAY,
            "budget_used": used,
            "budget_total": total,
            "budget_remaining": max(0, total - used),
        }


def _acquire_budget(
    domain: str = _DEFAULT_FAILURE_DOMAIN, session_key: str | None = None
) -> str | None:
    """占用一次当日调用预算；成功返回 None，耗尽返回原因字符串。

    返回值：
    - None：已占用成功；
    - ``budget_exhausted``：非 tick 日闸或 tick 日预算耗尽；
    - ``mirror_session_budget_exhausted``：业务夜 session 预算耗尽（日计数已回滚）。

    以 CST 日界计数：镜像业务夜跨零点（19:30→次日 08:30），若用容器本地/UTC
    日界会把同一业务夜切成两个预算日，“每日预算”可被翻倍突破。
    tick 域使用独立日预算（``stockdb_mcp_tick_daily_budget``），不与镜像/非
    tick 共享（2026-08-03 KD-5 分域）；其余域共享 ``stockdb_mcp_daily_budget``。

    评审修订 P2：非 tick 域在**同一把锁内**先扣日预算再判 session 预算，
    session 拒绝时原子回滚日计数（不再先扣后判造成轻度泄漏）。
    """
    if domain == "tick":
        # tick 域不占 session 预算（KD-5：tick 只受 tick_daily_budget 约束）
        global _BUDGET_TICK_DAY, _BUDGET_TICK_USED
        today = datetime.now(_CST).date().isoformat()
        with _BUDGET_LOCK:
            if _BUDGET_TICK_DAY != today:
                _BUDGET_TICK_DAY = today
                _BUDGET_TICK_USED = 0
            if _BUDGET_TICK_USED >= settings.stockdb_mcp_tick_daily_budget:
                return "budget_exhausted"
            _BUDGET_TICK_USED += 1
            return None
    global _BUDGET_DAY, _BUDGET_USED, _BUDGET_SESSION_KEY, _BUDGET_SESSION_USED
    today = datetime.now(_CST).date().isoformat()
    with _BUDGET_LOCK:
        if _BUDGET_DAY != today:
            _BUDGET_DAY = today
            _BUDGET_USED = 0
        if _BUDGET_USED >= settings.stockdb_mcp_daily_budget:
            return "budget_exhausted"
        _BUDGET_USED += 1
        if session_key:
            if session_key != _BUDGET_SESSION_KEY:
                _BUDGET_SESSION_KEY = session_key
                _BUDGET_SESSION_USED = 0
            if _BUDGET_SESSION_USED >= settings.stockdb_mcp_mirror_session_budget:
                _BUDGET_USED -= 1  # 原子回滚：session 拒绝不浪费日计数
                return "mirror_session_budget_exhausted"
            _BUDGET_SESSION_USED += 1
        return None


def _acquire_session_budget(session_key: str | None) -> bool:
    """占用一次业务夜镜像预算；耗尽返回 False（plan §5.6/§7.1）。

    按同一 mirror_session_key（19:30–次日 08:30）计数，午夜不重置；
    tick 的 2880 次上限按交易日独立计数（tick_daily_budget），不占用
    业务夜镜像预算（KD-5 分域，2026-08-03）。
    注：非 tick 域已在 :func:`_acquire_budget` 内原子合并判定（P2 修订），
    本函数保留为独立判定入口（无当前调用方，供外部探测脚本使用）。
    """
    if not session_key:
        return True
    global _BUDGET_SESSION_KEY, _BUDGET_SESSION_USED
    with _BUDGET_LOCK:
        if _BUDGET_SESSION_KEY != str(session_key):
            _BUDGET_SESSION_KEY = str(session_key)
            _BUDGET_SESSION_USED = 0
        if _BUDGET_SESSION_USED >= settings.stockdb_mcp_mirror_session_budget:
            return False
        _BUDGET_SESSION_USED += 1
        return True


def _session_budget_snapshot() -> dict[str, Any]:
    with _BUDGET_LOCK:
        total = int(settings.stockdb_mcp_mirror_session_budget)
        used = int(_BUDGET_SESSION_USED or 0)
        return {
            "mirror_session_key": _BUDGET_SESSION_KEY,
            "mirror_session_used": used,
            "mirror_session_total": total,
            "mirror_session_remaining": max(0, total - used),
        }


def _respect_min_interval(*, domain: str = _DEFAULT_FAILURE_DOMAIN) -> None:
    """请求间隔 ≥ min_interval + **本 domain** 自适应额外间隔。

    全站串行时间戳共享，避免打爆上游；额外降速仅作用于本失败域，
    tick 连续超时不会拖慢镜像批处理。
    """
    global _LAST_REQUEST_AT
    st = _domain_state(domain)
    with _DOMAIN_LOCK:
        pacing_extra = float(st.get("pacing_extra_seconds") or 0.0)
    with _BUDGET_LOCK:
        interval = settings.stockdb_mcp_min_interval_seconds + pacing_extra
        wait = _LAST_REQUEST_AT + interval - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    with _BUDGET_LOCK:
        _LAST_REQUEST_AT = time.monotonic()


def _adjust_pacing(*, failed: bool, domain: str = _DEFAULT_FAILURE_DOMAIN) -> None:
    """自适应节奏（AIMD）：失败翻倍降速、成功线性恢复；按 domain 隔离。"""
    step = max(settings.stockdb_mcp_min_interval_seconds, 0.5)
    cap = max(
        0.0,
        settings.stockdb_mcp_max_interval_seconds
        - settings.stockdb_mcp_min_interval_seconds,
    )
    st = _domain_state(domain)
    with _DOMAIN_LOCK:
        extra = float(st.get("pacing_extra_seconds") or 0.0)
        if failed:
            grown = extra * 2 if extra else step
            st["pacing_extra_seconds"] = min(grown, cap)
        elif extra:
            st["pacing_extra_seconds"] = max(0.0, extra - step)


def pacing_extra_seconds(domain: str = _DEFAULT_FAILURE_DOMAIN) -> float:
    """当前 domain 自适应额外间隔（观测用；0 表示该域按基础间隔跑）。"""
    st = _domain_state(domain)
    with _DOMAIN_LOCK:
        return round(float(st.get("pacing_extra_seconds") or 0.0), 3)


def _expire_domain_cooldowns_unlocked(st: dict[str, Any], now: float) -> None:
    """清理已到期的冷却字段（调用方持有 _DOMAIN_LOCK）。"""
    policy_until = float(st.get("policy_cooldown_until") or 0.0)
    retry_until = float(st.get("retry_after_cooldown_until") or 0.0)
    circuit_until = float(st.get("circuit_open_until") or 0.0)
    cleared_circuit = False
    if policy_until and policy_until <= now:
        st["policy_cooldown_until"] = 0.0
        if st.get("cooldown_reason") == "policy_denied":
            st["cooldown_reason"] = None
        policy_until = 0.0
    if retry_until and retry_until <= now:
        st["retry_after_cooldown_until"] = 0.0
        if st.get("cooldown_reason") == "rate_limited":
            st["cooldown_reason"] = None
        retry_until = 0.0
    if circuit_until and circuit_until <= now:
        st["circuit_open_until"] = 0.0
        if st.get("cooldown_reason") == "circuit_open":
            st["cooldown_reason"] = None
        cleared_circuit = True
        circuit_until = 0.0
    # 5xx 熔断到期后重新给满连续失败额度
    if cleared_circuit:
        st["consecutive_failures"] = 0


def _domain_block_state(domain: str = _DEFAULT_FAILURE_DOMAIN) -> dict[str, Any] | None:
    """domain 冷却短路：返回阻断 query_info 片段，未阻断返回 None。

    三类原因可区分，优先级 policy_denied > rate_limited > circuit_open。
    短路发生在预算扣减与 HTTP 之前（plan §13.3.1）。
    """
    st = _domain_state(domain)
    with _DOMAIN_LOCK:
        now = time.monotonic()
        _expire_domain_cooldowns_unlocked(st, now)
        policy_until = float(st.get("policy_cooldown_until") or 0.0)
        retry_until = float(st.get("retry_after_cooldown_until") or 0.0)
        circuit_until = float(st.get("circuit_open_until") or 0.0)

        for reason, cooldown_until in (
            ("policy_denied", policy_until),
            ("rate_limited", retry_until),
            ("circuit_open", circuit_until),
        ):
            if cooldown_until > now:
                return _domain_block_payload(
                    st,
                    reason=reason,
                    cooldown_until=cooldown_until,
                    now=now,
                )
        return None


def _domain_block_payload(
    st: dict[str, Any], *, reason: str, cooldown_until: float, now: float
) -> dict[str, Any]:
    """构造处于冷却期的 domain query_info。"""
    last_error = st.get("last_error_message")
    last_retryable_error = st.get("last_retryable_error")
    last_upstream_error = (
        last_retryable_error or last_error
        if reason == "circuit_open"
        else last_error or last_retryable_error
    )
    reason_flag = {
        "policy_denied": "policy_denied",
        "rate_limited": "rate_limited",
        "circuit_open": "circuit_open",
    }[reason]
    return {
        "domain_blocked": True,
        reason_flag: True,
        "cooldown_reason": reason,
        "retry_after_seconds": round(cooldown_until - now, 1),
        "last_error_type": st.get("last_error_type") or reason,
        "last_error_message": last_error,
        "last_upstream_error": last_upstream_error,
        "consecutive_failures": int(st.get("consecutive_failures") or 0),
        "pacing_extra_seconds": round(float(st.get("pacing_extra_seconds") or 0.0), 3),
    }


def _cooldown_degrade_reason(domain: str, block: dict[str, Any]) -> str:
    reason = block.get("cooldown_reason") or "circuit_open"
    prefix = {
        "policy_denied": "MCP policy_denied 冷却中",
        "rate_limited": "MCP 429 冷却中",
        "circuit_open": "MCP 熔断冷却中",
    }.get(reason, "MCP 熔断冷却中")
    return f"{prefix} domain={domain}"


def _blocked_provider_result(
    *, query: str, domain: str, block: dict[str, Any]
) -> ProviderResult:
    return ProviderResult(
        status=ProviderStatus.UNAVAILABLE,
        query_info={
            "provider": "stockdb_mcp",
            "query": query,
            "failure_domain": domain,
            **block,
        },
        degrade_reason=_cooldown_degrade_reason(domain, block),
    )


def _budget_unavailable_result(
    *,
    query: str,
    domain: str,
    session_budget_exhausted: bool = False,
    include_session_snapshot: bool = False,
) -> ProviderResult:
    """返回预算耗尽结果，并按调用入口保留原有 query_info 字段。"""
    if domain == "tick":
        snapshot = _tick_budget_snapshot()
        degrade_reason = "MCP tick 日预算已耗尽"
    else:
        snapshot = _budget_snapshot()
        if include_session_snapshot:
            snapshot = {**snapshot, **_session_budget_snapshot()}
        degrade_reason = "MCP 每日调用预算已耗尽"
        if session_budget_exhausted:
            degrade_reason = "MCP 业务夜镜像预算已耗尽"

    query_info: dict[str, Any] = {
        "provider": "stockdb_mcp",
        "query": query,
        "failure_domain": domain,
        "budget_exhausted": not session_budget_exhausted,
        **snapshot,
    }
    if include_session_snapshot:
        query_info["mirror_session_budget_exhausted"] = session_budget_exhausted
    return ProviderResult(
        status=ProviderStatus.UNAVAILABLE,
        query_info=query_info,
        degrade_reason=degrade_reason,
    )


def _cooldown_error_result(
    *,
    query: str,
    domain: str,
    error: StockDBMcpError,
    reason: str,
    cooldown_seconds: float,
    tool: str | None = None,
) -> ProviderResult:
    """返回 policy/429 冷却错误，保留业务调用与探测调用的字段契约。"""
    message = str(error)
    query_info: dict[str, Any] = {
        "provider": "stockdb_mcp",
        "query": query,
        "failure_domain": domain,
        reason: True,
        "domain_blocked": True,
        "cooldown_reason": reason,
        "retry_after_seconds": cooldown_seconds,
        "upstream_error": message,
        "last_error_type": reason,
        "last_error_message": message,
    }
    if tool is not None:
        query_info["tool"] = tool
    if reason == "policy_denied":
        query_info["pacing_extra_seconds"] = pacing_extra_seconds(domain)
    return ProviderResult(
        status=ProviderStatus.ERROR,
        query_info=query_info,
        error_message=message,
        degrade_reason={
            "policy_denied": "MCP 策略拒绝（Request denied by policy），本轮终止",
            "rate_limited": "MCP 限流 HTTP 429，当前 domain 停止",
        }[reason],
    )


def _circuit_state(domain: str = _DEFAULT_FAILURE_DOMAIN) -> tuple[bool, float]:
    """返回 (open, 剩余秒)；兼容旧调用面。

    open=True 表示任一类冷却未到期（policy / 429 / 5xx 熔断）。
    新代码优先用 :func:`_domain_block_state` 区分原因。
    """
    block = _domain_block_state(domain)
    if not block:
        return False, 0.0
    return True, float(block.get("retry_after_seconds") or 0.0)


def _record_failure(
    error_message: str | None = None, *, domain: str = _DEFAULT_FAILURE_DOMAIN
) -> None:
    st = _domain_state(domain)
    with _DOMAIN_LOCK:
        st["consecutive_failures"] = int(st.get("consecutive_failures") or 0) + 1
        if error_message:
            st["last_retryable_error"] = error_message
            st["last_error_message"] = error_message
            st["last_error_type"] = st.get("last_error_type") or "retryable_server"
        failures = int(st["consecutive_failures"])
        if failures >= settings.stockdb_mcp_circuit_failure_threshold:
            st["circuit_open_until"] = (
                time.monotonic() + settings.stockdb_mcp_circuit_cooldown_seconds
            )
            st["cooldown_reason"] = "circuit_open"
            st["last_error_type"] = "circuit_open"
            logger.warning(
                "StockDB MCP 熔断开启 domain=%s：连续 %s 次失败，冷却 %ss",
                domain,
                failures,
                settings.stockdb_mcp_circuit_cooldown_seconds,
            )


def _set_domain_cooldown(
    domain: str = _DEFAULT_FAILURE_DOMAIN,
    cooldown_seconds: float | None = None,
    *,
    error_message: str | None = None,
) -> None:
    """按上游 Retry-After 设置当前 domain 冷却到期（评审修订 P3）。

    429 的 Retry-After 冷却独立于 5 次失败熔断（评审修订 P2-5）：写入独立字段
    ``retry_after_cooldown_until``，使 _record_success 的并发成功不会误清冷却。
    不增加 consecutive_failures。
    """
    if not cooldown_seconds or cooldown_seconds <= 0:
        return
    st = _domain_state(domain)
    with _DOMAIN_LOCK:
        until = time.monotonic() + float(cooldown_seconds)
        if until > float(st.get("retry_after_cooldown_until") or 0.0):
            st["retry_after_cooldown_until"] = until
            st["cooldown_reason"] = "rate_limited"
            st["last_error_type"] = "rate_limited"
            if error_message:
                st["last_error_message"] = error_message
                st["last_retryable_error"] = error_message
            logger.warning(
                "StockDB MCP 429 Retry-After 冷却 domain=%s：%.0fs",
                domain,
                cooldown_seconds,
            )


def _set_policy_cooldown(
    domain: str = _DEFAULT_FAILURE_DOMAIN,
    cooldown_seconds: float | None = None,
    *,
    error_message: str | None = None,
) -> float:
    """policy_denied 独立 domain 冷却（plan §13.3.1）。

    - 不增加 consecutive_failures；
    - 不写入 5xx circuit_open_until；
    - 默认时长使用 stockdb_mcp_circuit_cooldown_seconds。
    返回实际生效的冷却秒数。
    """
    seconds = (
        float(settings.stockdb_mcp_circuit_cooldown_seconds)
        if cooldown_seconds is None or cooldown_seconds <= 0
        else float(cooldown_seconds)
    )
    if seconds <= 0:
        return 0.0
    st = _domain_state(domain)
    with _DOMAIN_LOCK:
        until = time.monotonic() + seconds
        if until > float(st.get("policy_cooldown_until") or 0.0):
            st["policy_cooldown_until"] = until
        st["cooldown_reason"] = "policy_denied"
        st["last_error_type"] = "policy_denied"
        if error_message:
            st["last_error_message"] = error_message
            st["last_retryable_error"] = error_message
        logger.warning(
            "StockDB MCP policy_denied 冷却 domain=%s：%.0fs",
            domain,
            seconds,
        )
    return seconds


def _record_success(*, domain: str = _DEFAULT_FAILURE_DOMAIN) -> None:
    st = _domain_state(domain)
    with _DOMAIN_LOCK:
        st["consecutive_failures"] = 0
        # 成功清理本 domain 的 5xx 熔断与 policy 冷却；不动 429 Retry-After
        # （P2-5：并发成功不得误清限流冷却）
        st["circuit_open_until"] = 0.0
        st["policy_cooldown_until"] = 0.0
        if st.get("cooldown_reason") in ("policy_denied", "circuit_open"):
            st["cooldown_reason"] = None
        st["last_retryable_error"] = None
        st["last_error_type"] = None
        st["last_error_message"] = None
        # 进程内正向健康证据：仅真实成功更新，禁止从预算消耗反推
        st["last_success_at"] = time.time()


def _last_retryable_error(domain: str = _DEFAULT_FAILURE_DOMAIN) -> str | None:
    st = _domain_state(domain)
    with _DOMAIN_LOCK:
        return st.get("last_retryable_error") or st.get("last_error_message")


def get_runtime_snapshot() -> dict[str, Any]:
    """只读 runtime 快照：预算 + 各 domain 冷却/错误（plan §13.3.1/§13.5）。

    时间字段只暴露剩余秒数，不暴露 time.monotonic() 原始值。
    """
    non_tick = _budget_snapshot()
    tick = _tick_budget_snapshot()
    session = _session_budget_snapshot()
    domains: dict[str, Any] = {}
    with _DOMAIN_LOCK:
        now = time.monotonic()
        for name, st in list(_FAILURE_DOMAINS.items()):
            _expire_domain_cooldowns_unlocked(st, now)
            policy_until = float(st.get("policy_cooldown_until") or 0.0)
            retry_until = float(st.get("retry_after_cooldown_until") or 0.0)
            circuit_until = float(st.get("circuit_open_until") or 0.0)
            policy_rem = max(0.0, policy_until - now) if policy_until else 0.0
            retry_rem = max(0.0, retry_until - now) if retry_until else 0.0
            circuit_rem = max(0.0, circuit_until - now) if circuit_until else 0.0
            reason = st.get("cooldown_reason")
            if not reason:
                if policy_rem > 0:
                    reason = "policy_denied"
                elif retry_rem > 0:
                    reason = "rate_limited"
                elif circuit_rem > 0:
                    reason = "circuit_open"
            success_at = st.get("last_success_at")
            success_iso = None
            success_age = None
            if success_at:
                try:
                    success_iso = datetime.fromtimestamp(
                        float(success_at), tz=_CST
                    ).isoformat(timespec="seconds")
                    success_age = round(max(0.0, time.time() - float(success_at)), 1)
                except (TypeError, ValueError, OSError):
                    success_iso = None
                    success_age = None
            domains[name] = {
                "last_error_type": st.get("last_error_type"),
                "last_error_message": st.get("last_error_message")
                or st.get("last_retryable_error"),
                "last_success_at": success_iso,
                "last_success_age_seconds": success_age,
                "cooldown_reason": reason,
                "policy_cooldown_remaining_seconds": round(policy_rem, 1),
                "rate_limit_cooldown_remaining_seconds": round(retry_rem, 1),
                "circuit_open_remaining_seconds": round(circuit_rem, 1),
                "cooldown_remaining_seconds": round(
                    max(policy_rem, retry_rem, circuit_rem), 1
                ),
                "consecutive_failures": int(st.get("consecutive_failures") or 0),
                "pacing_extra_seconds": round(
                    float(st.get("pacing_extra_seconds") or 0.0), 3
                ),
            }
    return {
        "budgets": {
            "non_tick": {
                "used": non_tick.get("budget_used"),
                "total": non_tick.get("budget_total"),
                "remaining": non_tick.get("budget_remaining"),
                "day": non_tick.get("budget_day"),
            },
            "tick": {
                "used": tick.get("budget_used"),
                "total": tick.get("budget_total"),
                "remaining": tick.get("budget_remaining"),
                "day": tick.get("budget_day"),
            },
            "session": {
                "key": session.get("mirror_session_key"),
                "used": session.get("mirror_session_used"),
                "total": session.get("mirror_session_total"),
                "remaining": session.get("mirror_session_remaining"),
            },
        },
        "domains": domains,
    }


def _to_jq_code(symbol: str) -> str:
    """6 位裸代码 → 聚宽风格带后缀代码（fundamentals 必须）。"""
    sym = str(symbol).strip().split(".")[0][-6:]
    # 北交所（43/83/87/920 开头）优先判定：920 与沪市 9 开头前缀重叠
    if sym.startswith(("43", "83", "87", "920")):
        return f"{sym}.BJSE"
    if sym.startswith(("6", "9", "5")):
        return f"{sym}.XSHG"
    return f"{sym}.XSHE"


def _from_jq_code(code: str) -> str:
    return str(code).strip().split(".")[0][-6:]


class StockDBMcpClient:
    """最小 MCP Streamable HTTP 客户端（JSON-RPC 2.0，自管 Mcp-Session-Id）。"""

    def __init__(self, base_url: str | None = None, timeout: int | None = None):
        self.base_url = (base_url or settings.stockdb_mcp_base_url).rstrip("/")
        self.timeout = timeout or settings.stockdb_mcp_timeout
        self._session = requests.Session()
        self._session_id: str | None = None
        self._request_id = 0
        self._lock = threading.Lock()

    # -- 底层 ---------------------------------------------------------------

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    def _post(
        self,
        payload: dict[str, Any],
        *,
        expect_response: bool = True,
        timeout: float | None = None,
    ) -> dict[str, Any] | None:
        # 请求级 timeout：禁止调用方改 self.timeout 污染共享 client。
        req_timeout = self.timeout if timeout is None else max(0.5, float(timeout))
        try:
            resp = self._session.post(
                self.base_url,
                json=payload,
                headers=self._headers(),
                timeout=req_timeout,
            )
        except requests.RequestException as e:
            raise StockDBMcpError(f"MCP 请求失败: {e}", retryable=True) from e

        session_id = resp.headers.get("Mcp-Session-Id")
        if session_id:
            self._session_id = session_id

        # 错误分类（plan §7.2）：403 policy denied 与普通会话失效区分；
        # 429 读取 Retry-After 并停止当前 domain；5xx/超时才退避重试。
        if resp.status_code == 403 and "Request denied by policy" in resp.text:
            raise StockDBMcpError(
                "MCP 策略拒绝 HTTP 403 Request denied by policy",
                retryable=False,
                status_code=403,
                error_type="policy_denied",
            )
        if resp.status_code == 429:
            retry_after_raw = resp.headers.get("Retry-After")
            retry_after: float | None = None
            if retry_after_raw:
                # RFC 7231：Retry-After 可以是秒数（纯数字）或 HTTP-date
                try:
                    retry_after = float(retry_after_raw)
                except (TypeError, ValueError):
                    try:
                        parsed = datetime.strptime(
                            retry_after_raw, "%a, %d %b %Y %H:%M:%S GMT"
                        )
                        retry_after = max(
                            0.0, (parsed - datetime.utcnow()).total_seconds()
                        )
                    except (TypeError, ValueError):
                        retry_after = None
            raise StockDBMcpError(
                "MCP 限流 HTTP 429"
                + (f" Retry-After={retry_after_raw}" if retry_after_raw else ""),
                retryable=False,
                status_code=429,
                error_type="rate_limited",
                retry_after_seconds=retry_after,
            )
        if resp.status_code >= 500:
            raise StockDBMcpError(
                f"MCP 服务端错误 HTTP {resp.status_code}",
                retryable=True,
                status_code=resp.status_code,
                error_type="retryable_server",
            )
        if resp.status_code in (401, 403, 404):
            # 会话失效（部分实现用 404 表示 session 过期）→ 重建 session 后重试 1 次
            self._session_id = None
            raise StockDBMcpError(
                f"MCP 会话/鉴权错误 HTTP {resp.status_code}",
                retryable=True,
                status_code=resp.status_code,
                error_type="session_expired",
            )
        if not expect_response or resp.status_code == 202 or not resp.content:
            return None

        body = self._parse_body(resp)
        if "error" in body:
            err = body["error"] or {}
            raise StockDBMcpError(
                f"JSON-RPC 错误 {err.get('code')}: {err.get('message')}",
                retryable=False,
                status_code=resp.status_code,
            )
        return body

    @staticmethod
    def _parse_body(resp: requests.Response) -> dict[str, Any]:
        content_type = resp.headers.get("Content-Type", "")
        text = resp.text
        if "text/event-stream" in content_type:
            # Streamable HTTP：取最后一个 data: 行为 JSON-RPC response
            last_data = None
            for line in text.splitlines():
                if line.startswith("data:"):
                    last_data = line[5:].strip()
            if not last_data:
                raise StockDBMcpError("MCP SSE 响应无 data 帧", retryable=True)
            text = last_data
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError) as e:
            raise StockDBMcpError(f"MCP 响应非 JSON: {e}", retryable=True) from e
        if isinstance(parsed, list):
            parsed = parsed[-1] if parsed else {}
        if not isinstance(parsed, dict):
            raise StockDBMcpError("MCP 响应结构异常", retryable=True)
        return parsed

    # -- 握手 ---------------------------------------------------------------

    def initialize(self) -> dict[str, Any]:
        body = self._post(
            {
                "jsonrpc": _JSONRPC_VERSION,
                "id": self._next_id(),
                "method": "initialize",
                "params": {
                    "protocolVersion": _MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {
                        "name": "q-hunter-stockdb-mcp-provider",
                        "version": settings.app_version,
                    },
                },
            }
        )
        result = (body or {}).get("result") or {}
        self._post(
            {
                "jsonrpc": _JSONRPC_VERSION,
                "method": "notifications/initialized",
                "params": {},
            },
            expect_response=False,
        )
        return result

    def _ensure_session(self) -> None:
        if self._session_id is None:
            self.initialize()

    def close(self) -> None:
        with self._lock:
            self._session_id = None
            self._session.close()
            self._session = requests.Session()

    # -- 工具调用 -----------------------------------------------------------

    def list_tools(self) -> list[dict[str, Any]]:
        with self._lock:
            self._ensure_session()
            body = self._post(
                {
                    "jsonrpc": _JSONRPC_VERSION,
                    "id": self._next_id(),
                    "method": "tools/list",
                    "params": {},
                }
            )
        result = (body or {}).get("result") or {}
        return list(result.get("tools") or [])

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> Any:
        """调用 MCP 工具并解析 content；工具级 isError 视为不可重试失败。

        ``timeout`` 仅作用于本请求的 HTTP 等待，不修改实例默认 timeout。
        """
        with self._lock:
            self._ensure_session()
            body = self._post(
                {
                    "jsonrpc": _JSONRPC_VERSION,
                    "id": self._next_id(),
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
                timeout=timeout,
            )
        result = (body or {}).get("result") or {}
        content = result.get("content") or []
        texts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                texts.append(str(item.get("text", "")))
        joined = "\n".join(texts).strip()
        if result.get("isError"):
            raise StockDBMcpError(
                f"MCP 工具 {name} 返回错误: {joined[:300]}", retryable=False
            )
        if "structuredContent" in result:
            return result["structuredContent"]
        if not joined:
            return None
        if "测试期超2000次" in joined:
            raise StockDBMcpError(joined[:300], retryable=True)
        if joined.startswith("调用") and "失败:" in joined:
            raise StockDBMcpError(joined[:300], retryable=False)
        try:
            return json.loads(joined)
        except (ValueError, TypeError):
            try:
                return ast.literal_eval(joined)
            except (ValueError, SyntaxError):
                return joined


class StockDBMcpProvider:
    """StockDB 在线 MCP provider（盘后批处理专用，禁止盘中链路调用）。"""

    provider_name = "stockdb_mcp"

    def __init__(
        self,
        client: StockDBMcpClient | None = None,
        *,
        bypass_dimension_switches: bool = False,
        failure_domain: str = _DEFAULT_FAILURE_DOMAIN,
    ):
        self._client = client or StockDBMcpClient()
        self.last_call_info: dict[str, Any] | None = None
        # 仅供只读探测/观察路径：P1 子开关控制的是"写正式表"，而 Phase 0
        # 探测本身不落库；不旁路则默认配置下 9 个验收工具最多成功 5 个。
        # 总开关/预算/熔断/限速护栏不受影响。
        self._bypass_dimension_switches = bool(bypass_dimension_switches)
        # 熔断/自适应 pacing 失败域；tick 与镜像隔离，日预算 KD-5 分域独立计数
        # （2026-08-03 修订，最小串行间隔仍进程共享）。
        self.failure_domain = str(failure_domain or _DEFAULT_FAILURE_DOMAIN)

    # -- 通用 ---------------------------------------------------------------

    def _dimension_enabled(self, flag: bool) -> bool:
        return self._bypass_dimension_switches or bool(flag)

    @staticmethod
    def _is_enabled() -> bool:
        return bool(settings.stockdb_mcp_enabled)

    @staticmethod
    def _unavailable(query: str, reason: str) -> ProviderResult:
        return ProviderResult(
            status=ProviderStatus.UNAVAILABLE,
            query_info={"provider": "stockdb_mcp", "query": query},
            degrade_reason=reason,
        )

    def _resolve_domain(self, resolved_tool: str) -> str:
        """工具 → failure domain 固定映射（plan §7.1）；未列出的回落实例 domain。"""
        bare = str(resolved_tool)
        if bare.startswith("stockdb_"):
            bare = bare[len("stockdb_") :]
        return _TOOL_TO_FAILURE_DOMAIN.get(
            bare, self.failure_domain or _DEFAULT_FAILURE_DOMAIN
        )

    def _call(
        self,
        query: str,
        tool: str,
        arguments: dict[str, Any],
        *,
        max_retries: int | None = None,
        request_timeout_seconds: float | None = None,
        mirror_session_key: str | None = None,
    ) -> ProviderResult:
        """带护栏的工具调用：开关/熔断/预算/限速/退避重试。

        ``max_retries`` / ``request_timeout_seconds`` 仅供 tick 等盘中路径收紧：
        默认仍走 settings 全局值，不影响镜像批处理。
        ``mirror_session_key`` 由镜像批处理传入，用于业务夜镜像预算（午夜不重置）。
        """
        if not self._is_enabled():
            return self._unavailable(query, "stockdb_mcp_enabled=false")

        resolved_tool = tool if tool.startswith("stockdb_") else f"stockdb_{tool}"
        retry_limit = (
            settings.stockdb_mcp_max_retries
            if max_retries is None
            else max(0, int(max_retries))
        )
        req_timeout: float | None = None
        if request_timeout_seconds is not None:
            try:
                req_timeout = max(0.5, float(request_timeout_seconds))
            except (TypeError, ValueError):
                req_timeout = None

        domain = self._resolve_domain(resolved_tool)
        # 冷却短路必须在预算扣减 / 限速 / HTTP 之前（plan §13.3.1）
        block = _domain_block_state(domain)
        if block:
            return _blocked_provider_result(query=query, domain=domain, block=block)

        return self._call_with_retries(
            query=query,
            resolved_tool=resolved_tool,
            arguments=arguments,
            retry_limit=retry_limit,
            request_timeout_seconds=req_timeout,
            domain=domain,
            mirror_session_key=mirror_session_key,
        )

    def _call_with_retries(
        self,
        *,
        query: str,
        resolved_tool: str,
        arguments: dict[str, Any],
        retry_limit: int,
        request_timeout_seconds: float | None = None,
        domain: str = _DEFAULT_FAILURE_DOMAIN,
        mirror_session_key: str | None = None,
    ) -> ProviderResult:
        last_error: StockDBMcpError | None = None
        for attempt in range(retry_limit + 1):
            session_key = mirror_session_key or _current_mirror_session_key()
            # 评审修订 P2：日预算+session 预算在同一把锁内原子合并判定
            # （tick 域 session_key 仍为 None，只受 tick 日预算约束）
            budget_deny = _acquire_budget(domain=domain, session_key=session_key)
            if budget_deny is not None:
                is_session = budget_deny == "mirror_session_budget_exhausted"
                return _budget_unavailable_result(
                    query=query,
                    domain=domain,
                    session_budget_exhausted=is_session,
                    include_session_snapshot=True,
                )
            _respect_min_interval(domain=domain)
            started = time.monotonic()
            try:
                data = self._client.call_tool(
                    resolved_tool,
                    arguments,
                    timeout=request_timeout_seconds,
                )
            except StockDBMcpError as e:
                last_error = e
                # 403 policy denied：不重试、不计 consecutive_failures/5xx 熔断，
                # 写入独立 policy 冷却（plan §13.3.1）
                if e.error_type == "policy_denied":
                    _adjust_pacing(failed=True, domain=domain)
                    ra = _set_policy_cooldown(domain, error_message=str(e))
                    return _cooldown_error_result(
                        query=query,
                        tool=resolved_tool,
                        domain=domain,
                        error=e,
                        reason="policy_denied",
                        cooldown_seconds=ra,
                    )
                # 429：读取 Retry-After，当前 domain 停止，禁止继续撞击；
                # 并按 Retry-After 设置该 domain 冷却到期（评审修订 P3：只塞进
                # query_info 不会阻止下一轮立刻再撞，必须让 _circuit_state 直接
                # 放行冷却判断）。
                if e.error_type == "rate_limited":
                    # 429 不计入 consecutive_failures / 5xx 熔断（三类冷却独立）
                    _adjust_pacing(failed=True, domain=domain)
                    # 评审修订 P1-③：Retry-After 为 0/负值（过去 HTTP-date、"0"）时
                    # 同样归一兜底——_set_domain_cooldown 对 <=0 直接 return，
                    # 0.0 is not None 会绕过 None 兜底分支造成无冷却
                    ra = e.retry_after_seconds
                    if ra is None or ra <= 0:
                        ra = settings.stockdb_mcp_mirror_retry_interval_minutes * 60
                    _set_domain_cooldown(domain, ra, error_message=str(e))
                    return _cooldown_error_result(
                        query=query,
                        tool=resolved_tool,
                        domain=domain,
                        error=e,
                        reason="rate_limited",
                        cooldown_seconds=ra,
                    )
                # 401/403(非 policy)/404 会话失效：重建 session 后最多重试 1 次
                if e.error_type == "session_expired":
                    self._client.close()
                    if attempt >= min(retry_limit, 1):
                        break
                    time.sleep(min(2.0**attempt, 8.0))
                    continue
                if e.retryable:
                    # 降速但不计熔断：熔断按"逻辑调用"计数，整次调用（含重试）
                    # 耗尽后才记一次失败。否则 max_retries=3 时单个坏代码就吃掉
                    # 5 次阈值中的 4 次，一个瞬时抖动即触发 30 分钟停摆。
                    _adjust_pacing(failed=True, domain=domain)
                    if attempt >= retry_limit:
                        break
                    time.sleep(min(2.0**attempt, 8.0))
                    continue
                # 工具层/参数错误（contract_error）：不计熔断、不重试
                return ProviderResult(
                    status=ProviderStatus.ERROR,
                    query_info={
                        "provider": "stockdb_mcp",
                        "query": query,
                        "tool": resolved_tool,
                        "failure_domain": domain,
                        "contract_error": e.error_type == "contract_error" or None,
                    },
                    error_message=str(e),
                )
            elapsed_ms = int((time.monotonic() - started) * 1000)
            # 业务错误 / 非结构化载荷必须在记账前识别。
            # 业务错误计连续失败（可触发熔断）；合法空结果记链路成功。
            business_error = self._extract_business_error(data)
            if business_error is not None:
                _record_failure(business_error, domain=domain)
                _adjust_pacing(failed=True, domain=domain)
                return ProviderResult(
                    status=ProviderStatus.ERROR,
                    data=None,
                    query_info={
                        "provider": "stockdb_mcp",
                        "query": query,
                        "tool": resolved_tool,
                        "elapsed_ms": elapsed_ms,
                        "upstream_error": business_error,
                    },
                    error_message=business_error,
                    degrade_reason=f"MCP 业务错误: {business_error}",
                )
            if data is None or (isinstance(data, (list, dict)) and not data):
                # 链路可达但业务无行：重置连续失败，不加速 pacing 失败侧
                _record_success(domain=domain)
                _adjust_pacing(failed=False, domain=domain)
                self.last_call_info = {
                    "tool": resolved_tool,
                    "elapsed_ms": elapsed_ms,
                    **_budget_snapshot(),
                }
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    data=None,
                    query_info={
                        "provider": "stockdb_mcp",
                        "query": query,
                        "tool": resolved_tool,
                        "elapsed_ms": elapsed_ms,
                    },
                    degrade_reason="MCP 返回空数据",
                )
            _record_success(domain=domain)
            _adjust_pacing(failed=False, domain=domain)
            self.last_call_info = {
                "tool": resolved_tool,
                "elapsed_ms": elapsed_ms,
                **_budget_snapshot(),
            }
            return ProviderResult(
                status=ProviderStatus.OK,
                data=data,
                query_info={
                    "provider": "stockdb_mcp",
                    "query": query,
                    "tool": resolved_tool,
                    "elapsed_ms": elapsed_ms,
                },
            )

        _record_failure(str(last_error) if last_error else None, domain=domain)
        return ProviderResult(
            status=ProviderStatus.ERROR,
            query_info={
                "provider": "stockdb_mcp",
                "query": query,
                "tool": resolved_tool,
                "pacing_extra_seconds": pacing_extra_seconds(domain),
                "failure_domain": domain,
            },
            error_message=str(last_error) if last_error else "MCP 调用失败",
        )

    @staticmethod
    def _normalize_rows(data: Any) -> list[dict[str, Any]]:
        """容忍 list[dict] / {"data": [...]} / 列式 dict 三种返回形态。"""
        if isinstance(data, list):
            return [row for row in data if isinstance(row, dict)]
        if isinstance(data, dict):
            for key in ("data", "rows", "items", "result"):
                inner = data.get(key)
                if isinstance(inner, list):
                    return [row for row in inner if isinstance(row, dict)]
            # 列式：{"col1": {"0": v, ...}, "col2": {...}}（pandas to_dict 风格）
            columns = {k: v for k, v in data.items() if isinstance(v, dict)}
            if columns and len(columns) == len(data):
                row_keys: list[Any] = []
                for v in columns.values():
                    for rk in v.keys():
                        if rk not in row_keys:
                            row_keys.append(rk)
                return [
                    {col: vals.get(rk) for col, vals in columns.items()}
                    for rk in row_keys
                ]
            return [data]
        return []

    # -- P0：个股资金流（主源/唯一源） ---------------------------------------

    def get_money_flow(
        self, symbol: str, start_date: str, end_date: str
    ) -> ProviderResult:
        """个股资金流（T-1）：主力/超大/大/中/小单净额与净占比等 11 字段。"""
        if not self._dimension_enabled(settings.stockdb_mcp_money_flow_enabled):
            return self._unavailable(
                "money_flow", "stockdb_mcp_money_flow_enabled=false"
            )
        result = self._call(
            "money_flow",
            "get_money_flow",
            {
                "security_list": [str(symbol)],
                "start_date": str(start_date),
                "end_date": str(end_date),
            },
        )
        if not result.ok:
            return result
        rows = self._normalize_rows(result.data)
        result.data = rows
        result.query_info["row_count"] = len(rows)
        return result

    # -- P0：全市场证券列表（listed_date 补空） -------------------------------

    def get_all_securities(self, types: list[str] | None = None) -> ProviderResult:
        """全市场证券列表（单次全量），含 start_date（上市日）/end_date（退市日）。"""
        if not self._dimension_enabled(settings.stockdb_mcp_listed_date_enabled):
            return self._unavailable(
                "all_securities", "stockdb_mcp_listed_date_enabled=false"
            )
        result = self._call(
            "all_securities",
            "get_all_securities",
            {"types": list(types) if types else ["stock"]},
        )
        if not result.ok:
            return result
        rows = self._normalize_rows(result.data)
        result.data = rows
        result.query_info["row_count"] = len(rows)
        return result

    def get_security_info(self, symbol: str) -> ProviderResult:
        """单票证券信息兜底（含真实上市日期 start_date、退市日 end_date）。"""
        result = self._call(
            "security_info",
            "get_security_info",
            {"code": _to_jq_code(symbol)},
        )
        if not result.ok:
            return result
        rows = self._normalize_rows(result.data)
        result.data = rows
        result.query_info["row_count"] = len(rows)
        return result

    # -- P1：龙虎榜 -----------------------------------------------------------

    def get_billboard_list(self, start_date: str, end_date: str) -> ProviderResult:
        """龙虎榜全市场（含营业部名称、买卖金额、异动类型），单次日期区间全量。"""
        if not self._dimension_enabled(settings.stockdb_mcp_billboard_enabled):
            return self._unavailable("billboard", "stockdb_mcp_billboard_enabled=false")
        result = self._call(
            "billboard",
            "get_billboard_list",
            {
                "stock_list": [],
                "start_date": str(start_date),
                "end_date": str(end_date),
            },
        )
        if not result.ok:
            return result
        rows = self._normalize_rows(result.data)
        result.data = rows
        result.query_info["row_count"] = len(rows)
        return result

    # -- P1：ST 状态辅助校验（单票、低频抽查） --------------------------------

    def get_is_st(self, symbol: str, start_date: str, end_date: str) -> ProviderResult:
        """逐日 ST 布尔（≥2 代码报宽带限制，单代码串行）。"""
        if not self._dimension_enabled(settings.stockdb_mcp_st_check_enabled):
            return self._unavailable("is_st", "stockdb_mcp_st_check_enabled=false")
        return self._call(
            "is_st",
            "get_extras",
            {
                "info": "is_st",
                "security_list": [_to_jq_code(symbol)],
                "start_date": str(start_date),
                "end_date": str(end_date),
            },
        )

    # -- P1：指数权重 / 历史成分（唯一源=主源） -------------------------------

    def get_index_weights(self, index_code: str, trade_date: str) -> ProviderResult:
        if not self._dimension_enabled(settings.stockdb_mcp_index_enabled):
            return self._unavailable("index_weights", "stockdb_mcp_index_enabled=false")
        result = self._call(
            "index_weights",
            "get_index_weights",
            {"index_id": str(index_code), "date": str(trade_date)},
        )
        if not result.ok:
            return result
        rows = self._normalize_rows(result.data)
        result.data = rows
        result.query_info["row_count"] = len(rows)
        return result

    def get_index_stocks(self, index_code: str, trade_date: str) -> ProviderResult:
        """指定历史日期指数成分（跨日 diff 可产出调仓事件）。"""
        if not self._dimension_enabled(settings.stockdb_mcp_index_enabled):
            return self._unavailable("index_stocks", "stockdb_mcp_index_enabled=false")
        result = self._call(
            "index_stocks",
            "get_index_stocks",
            {"index_symbol": str(index_code), "date": str(trade_date)},
        )
        if not result.ok:
            return result
        data = result.data
        # 兼容 {"data": [...]} 等包装形态，避免静默得到空成分列表
        if isinstance(data, dict):
            for key in ("data", "rows", "items", "result"):
                inner = data.get(key)
                if isinstance(inner, list):
                    data = inner
                    break
        symbols: list[str] = []
        if isinstance(data, list):
            for item in data:
                if isinstance(item, str):
                    symbols.append(_from_jq_code(item))
                elif isinstance(item, dict):
                    code = (
                        item.get("code") or item.get("symbol") or item.get("security")
                    )
                    if code:
                        symbols.append(_from_jq_code(str(code)))
        result.data = symbols
        result.query_info["row_count"] = len(symbols)
        return result

    # -- P1：行业三套分类（单票诊断） -----------------------------------------

    def get_industry(
        self, symbol: str, trade_date: str | None = None
    ) -> ProviderResult:
        if not self._dimension_enabled(settings.stockdb_mcp_industry_diag_enabled):
            return self._unavailable(
                "industry", "stockdb_mcp_industry_diag_enabled=false"
            )
        arguments: dict[str, Any] = {"security": [_to_jq_code(symbol)]}
        if trade_date:
            arguments["date"] = str(trade_date)
        return self._call("industry", "get_industry", arguments)

    # -- P1：估值（get_fundamentals(table=valuation) 正确路径） ---------------

    def get_valuation_fundamentals(
        self, symbols: list[str], trade_date: str
    ) -> ProviderResult:
        """估值 14 字段（pe/pb/ps_ratio/市值/换手等），支持多代码 in_ 过滤。

        code 必须带 .XSHE/.XSHG 后缀（裸代码返回空）；此处自动补后缀。
        MCP 过滤契约（qh 2026-08-03 实测）：filters 使用
        ``{"field":"code","op":"in_","value":[...]}``；
        ``column`` / ``values`` 会报 ``field 非法: None`` 或得到空结果。
        """
        if not self._dimension_enabled(settings.stockdb_mcp_valuation_enabled):
            return self._unavailable("valuation", "stockdb_mcp_valuation_enabled=false")
        codes = [_to_jq_code(s) for s in symbols]
        result = self._call(
            "valuation",
            "get_fundamentals",
            {
                "table": "valuation",
                "filters": [{"field": "code", "op": "in_", "value": codes}],
                "date": str(trade_date),
            },
        )
        if not result.ok:
            return result
        rows = self._normalize_rows(result.data)
        for row in rows:
            code = row.get("code")
            if code:
                row["symbol"] = _from_jq_code(str(code))
        result.data = rows
        result.query_info["row_count"] = len(rows)
        return result

    # -- P2：研究通道（历史 tick / 竞价 / 两融），不进盘中主链 -----------------

    @staticmethod
    def _extract_business_error(data: Any) -> str | None:
        """识别 MCP 伪成功业务错误 / 非结构化文本，供 _record_success 前拦截。"""
        if isinstance(data, str):
            text = data.strip()
            if not text:
                return "MCP 返回空字符串"
            return text[:300]
        if not isinstance(data, dict):
            return None
        if data.get("error"):
            return str(data.get("error"))[:300]
        # 嵌套 {'data': {'error': ...}} / {'result': {'error': ...}}
        for key in ("data", "result", "rows", "items"):
            inner = data.get(key)
            if isinstance(inner, dict) and inner.get("error"):
                return str(inner.get("error"))[:300]
            if isinstance(inner, str) and inner.strip():
                # 偶发把错误文本塞进 data 字段
                if "错误" in inner or "error" in inner.lower():
                    return inner.strip()[:300]
        return None

    @staticmethod
    def _normalize_tick_end_dt(end_dt: str) -> str:
        """MCP get_ticks 对纯日期 end_dt 常报参数错误；补齐到 15:00:00。"""
        raw = str(end_dt or "").strip()
        if not raw:
            return raw
        # 已含时间成分则原样返回
        if " " in raw or "T" in raw or ":" in raw:
            return raw
        compact = raw.replace("-", "")
        if len(compact) == 8 and compact.isdigit():
            return f"{compact[:4]}-{compact[4:6]}-{compact[6:8]} 15:00:00"
        return raw

    @classmethod
    def _is_tick_row(cls, row: Any) -> bool:
        if not isinstance(row, dict) or row.get("error"):
            return False
        if row.get("time") is None and row.get("date") is None:
            return False
        # 至少具备价或量之一，避免空壳 dict 冒充 tick
        return any(
            row.get(k) is not None
            for k in ("current", "price", "close", "volume", "money", "a1_p", "b1_p")
        )

    @classmethod
    def _sanitize_tick_payload(
        cls, result: ProviderResult, query: str
    ) -> ProviderResult:
        """按 tick/竞价 schema 消毒；非法载荷清空 data 并降为 ERROR/MISSING。"""
        if result.status not in (ProviderStatus.OK, ProviderStatus.DEGRADED):
            if result.data is not None and result.status != ProviderStatus.MISSING_DATA:
                # 失败路径统一不透传可疑 data
                return ProviderResult(
                    status=result.status,
                    data=None,
                    query_info=result.query_info or {},
                    error_message=result.error_message,
                    degrade_reason=result.degrade_reason,
                )
            return result

        data = result.data
        info = dict(result.query_info or {})
        info.setdefault("provider", "stockdb_mcp")
        info["query"] = query

        business_error = cls._extract_business_error(data)
        if business_error is not None:
            return ProviderResult(
                status=ProviderStatus.ERROR,
                data=None,
                query_info={**info, "upstream_error": business_error},
                error_message=business_error,
                degrade_reason=f"MCP {query} 业务错误: {business_error}",
            )

        rows = cls._normalize_rows(data)
        if query in ("ticks", "last_tick", "call_auction"):
            rows = [row for row in rows if cls._is_tick_row(row)]
            if not rows:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    data=None,
                    query_info=info,
                    degrade_reason=f"MCP {query} 无有效 tick/竞价行",
                )
            return ProviderResult(
                status=ProviderStatus.OK,
                data=rows,
                query_info={**info, "row_count": len(rows)},
            )

        if not rows and data is not None:
            # 非 tick 查询保持原样；tick 路径上面已处理
            return result
        return result

    def get_ticks(
        self,
        symbol: str,
        end_dt: str,
        count: int = 100,
        *,
        max_retries: int | None = None,
        request_timeout_seconds: float | None = None,
    ) -> ProviderResult:
        """历史逐笔快照（盘后更新；参数敏感，失败由调用方降级）。

        ``security`` 按当前 inputSchema 必须为字符串。
        盘中路径可传 ``max_retries=0`` + 短 ``request_timeout_seconds`` 收紧阻塞面。
        """
        result = self._call(
            "ticks",
            "get_ticks",
            {
                "security": str(symbol).split(".")[0],
                "count": int(count),
                "end_dt": self._normalize_tick_end_dt(end_dt),
            },
            max_retries=max_retries,
            request_timeout_seconds=request_timeout_seconds,
        )
        return self._sanitize_tick_payload(result, "ticks")

    def get_last_tick(self, symbol: str, count: int = 1) -> ProviderResult:
        """最新 tick 快照（文档宣传盘中秒级；现网按快照消费，失败可降级）。

        ``security`` 必须为字符串；count 默认 1。
        """
        code = str(symbol).split(".")[0]
        arguments: dict[str, Any] = {"security": code}
        if int(count) != 1:
            arguments["count"] = int(count)
        result = self._call("last_tick", "get_last_tick", arguments)
        return self._sanitize_tick_payload(result, "last_tick")

    def get_call_auction(
        self, symbol: str, start_date: str, end_date: str
    ) -> ProviderResult:
        """集合竞价价量 + 五档盘口（security 必须为 list；仅研究用途）。"""
        result = self._call(
            "call_auction",
            "get_call_auction",
            {
                "security": [str(symbol).split(".")[0]],
                "start_date": str(start_date),
                "end_date": str(end_date),
            },
        )
        return self._sanitize_tick_payload(result, "call_auction")

    def get_mtss(self, symbol: str, start_date: str, end_date: str) -> ProviderResult:
        """融资融券明细（仅研究入口，无生产消费方）。"""
        return self._call(
            "mtss",
            "get_mtss",
            {
                "security_list": [str(symbol)],
                "start_date": str(start_date),
                "end_date": str(end_date),
            },
        )

    # -- 探测辅助 -------------------------------------------------------------

    def probe_tools(self) -> ProviderResult:
        """列出服务端工具（Phase 0 探测用）；同样受熔断/预算/限速护栏约束。"""
        if not self._is_enabled():
            return self._unavailable("tools_list", "stockdb_mcp_enabled=false")
        domain = self.failure_domain
        block = _domain_block_state(domain)
        if block:
            return _blocked_provider_result(
                query="tools_list", domain=domain, block=block
            )
        budget_deny = _acquire_budget(domain=domain)
        if budget_deny is not None:
            return _budget_unavailable_result(
                query="tools_list",
                domain=domain,
            )
        _respect_min_interval(domain=domain)
        started = time.monotonic()
        try:
            tools = self._client.list_tools()
        except StockDBMcpError as e:
            # 与 _call_with_retries 统一：policy/429 不累计 consecutive_failures
            if e.error_type == "policy_denied":
                _adjust_pacing(failed=True, domain=domain)
                ra = _set_policy_cooldown(domain, error_message=str(e))
                return _cooldown_error_result(
                    query="tools_list",
                    domain=domain,
                    error=e,
                    reason="policy_denied",
                    cooldown_seconds=ra,
                )
            if e.error_type == "rate_limited":
                _adjust_pacing(failed=True, domain=domain)
                ra = e.retry_after_seconds
                if ra is None or ra <= 0:
                    ra = settings.stockdb_mcp_mirror_retry_interval_minutes * 60
                _set_domain_cooldown(domain, ra, error_message=str(e))
                return _cooldown_error_result(
                    query="tools_list",
                    domain=domain,
                    error=e,
                    reason="rate_limited",
                    cooldown_seconds=ra,
                )
            if e.error_type == "session_expired":
                self._client.close()
            if e.retryable or e.error_type == "session_expired":
                _record_failure(str(e), domain=domain)
            _adjust_pacing(failed=True, domain=domain)
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info={
                    "provider": "stockdb_mcp",
                    "query": "tools_list",
                    "failure_domain": domain,
                    "last_error_type": e.error_type,
                    "last_error_message": str(e),
                    "contract_error": e.error_type == "contract_error" or None,
                },
                error_message=str(e),
            )
        _record_success(domain=domain)
        _adjust_pacing(failed=False, domain=domain)
        return ProviderResult(
            status=ProviderStatus.OK,
            data=[t.get("name") for t in tools],
            query_info={
                "provider": "stockdb_mcp",
                "query": "tools_list",
                "failure_domain": domain,
                "tool_count": len(tools),
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            },
        )


_PROVIDER_LOCK = threading.Lock()
_PROVIDER_INSTANCE: StockDBMcpProvider | None = None


def get_stockdb_mcp_provider() -> StockDBMcpProvider:
    global _PROVIDER_INSTANCE
    with _PROVIDER_LOCK:
        if _PROVIDER_INSTANCE is None:
            _PROVIDER_INSTANCE = StockDBMcpProvider()
        return _PROVIDER_INSTANCE
