"""StockDB 在线 MCP 数据源 provider（stockdb-mcp-integration-plan-20260730）。

镜像消费模式：本 provider 仅供盘后批任务 / 探测脚本 / 研究脚本调用；
因子、策略、筛选等消费方永远只读本地镜像表，绝不直连 MCP。

护栏（plan §4）：
- 总开关 ``stockdb_mcp_enabled`` 默认 false；
- 每日调用预算（默认 2000 次/日）+ 请求间隔 ≥0.5s + 单代码串行；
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

# 进程级熔断状态（与 stockdb_provider 的 bridge 熔断相互独立）
_CIRCUIT_LOCK = threading.Lock()
_CONSECUTIVE_FAILURES = 0
_CIRCUIT_OPEN_UNTIL = 0.0
# 最近一次可重试的真实上游错误；熔断期间用于观测，不把“冷却中”误当根因。
_LAST_RETRYABLE_ERROR: str | None = None

# 进程级每日预算与限速状态
_BUDGET_LOCK = threading.Lock()
_BUDGET_DAY: str | None = None
_BUDGET_USED = 0
_LAST_REQUEST_AT = 0.0
# 自适应节奏：叠加在 min_interval 之上的额外间隔（失败翻倍降速、成功逐步恢复）
_PACING_EXTRA_SECONDS = 0.0


def _reset_runtime_state() -> None:
    """仅供测试复位进程级熔断/预算状态。"""
    global _CONSECUTIVE_FAILURES, _CIRCUIT_OPEN_UNTIL, _LAST_RETRYABLE_ERROR
    global _BUDGET_DAY, _BUDGET_USED, _LAST_REQUEST_AT, _PACING_EXTRA_SECONDS
    with _CIRCUIT_LOCK:
        _CONSECUTIVE_FAILURES = 0
        _CIRCUIT_OPEN_UNTIL = 0.0
        _LAST_RETRYABLE_ERROR = None
    with _BUDGET_LOCK:
        _BUDGET_DAY = None
        _BUDGET_USED = 0
        _LAST_REQUEST_AT = 0.0
        _PACING_EXTRA_SECONDS = 0.0


class StockDBMcpError(Exception):
    """MCP 调用失败（HTTP/JSON-RPC/工具层错误统一包装）。"""

    def __init__(
        self, message: str, *, retryable: bool = False, status_code: int | None = None
    ):
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code


def _budget_snapshot() -> dict[str, Any]:
    with _BUDGET_LOCK:
        return {
            "budget_day": _BUDGET_DAY,
            "budget_used": _BUDGET_USED,
            "budget_total": settings.stockdb_mcp_daily_budget,
        }


def _acquire_budget() -> bool:
    """占用一次当日调用预算；耗尽返回 False。

    以 CST 日界计数：镜像业务夜跨零点（19:30→次日 08:30），若用容器本地/UTC
    日界会把同一业务夜切成两个预算日，"每日 ≤2000"可被翻倍突破。
    """
    global _BUDGET_DAY, _BUDGET_USED
    today = datetime.now(_CST).date().isoformat()
    with _BUDGET_LOCK:
        if _BUDGET_DAY != today:
            _BUDGET_DAY = today
            _BUDGET_USED = 0
        if _BUDGET_USED >= settings.stockdb_mcp_daily_budget:
            return False
        _BUDGET_USED += 1
        return True


def _respect_min_interval() -> None:
    """请求间隔 ≥ min_interval + 自适应额外间隔（单代码串行护栏）。"""
    global _LAST_REQUEST_AT
    with _BUDGET_LOCK:
        interval = settings.stockdb_mcp_min_interval_seconds + _PACING_EXTRA_SECONDS
        wait = _LAST_REQUEST_AT + interval - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    with _BUDGET_LOCK:
        _LAST_REQUEST_AT = time.monotonic()


def _adjust_pacing(*, failed: bool) -> None:
    """自适应节奏（AIMD）：失败翻倍降速、成功线性恢复。

    上游不稳时主动放慢比反复撞熔断更划算：熔断一开就是整整
    ``circuit_cooldown_seconds`` 颗粒的停摆，而降速只损失单次调用的延迟。
    """
    global _PACING_EXTRA_SECONDS
    step = max(settings.stockdb_mcp_min_interval_seconds, 0.5)
    cap = max(
        0.0,
        settings.stockdb_mcp_max_interval_seconds
        - settings.stockdb_mcp_min_interval_seconds,
    )
    with _BUDGET_LOCK:
        if failed:
            grown = _PACING_EXTRA_SECONDS * 2 if _PACING_EXTRA_SECONDS else step
            _PACING_EXTRA_SECONDS = min(grown, cap)
        elif _PACING_EXTRA_SECONDS:
            _PACING_EXTRA_SECONDS = max(0.0, _PACING_EXTRA_SECONDS - step)


def pacing_extra_seconds() -> float:
    """当前自适应额外间隔（观测用；0 表示上游健康、按基础间隔全速跑）。"""
    with _BUDGET_LOCK:
        return round(_PACING_EXTRA_SECONDS, 3)


def _circuit_state() -> tuple[bool, float]:
    """返回 (open, retry_after_seconds)；冷却到期时复位失败计数。"""
    global _CONSECUTIVE_FAILURES, _CIRCUIT_OPEN_UNTIL
    with _CIRCUIT_LOCK:
        now = time.monotonic()
        if _CIRCUIT_OPEN_UNTIL > now:
            return True, _CIRCUIT_OPEN_UNTIL - now
        if _CIRCUIT_OPEN_UNTIL:
            # 冷却结束：重新给满"连续 N 次"额度，否则下一次单点失败即再开 30 分钟
            _CIRCUIT_OPEN_UNTIL = 0.0
            _CONSECUTIVE_FAILURES = 0
        return False, 0.0


def _record_failure(error_message: str | None = None) -> None:
    global _CONSECUTIVE_FAILURES, _CIRCUIT_OPEN_UNTIL, _LAST_RETRYABLE_ERROR
    with _CIRCUIT_LOCK:
        _CONSECUTIVE_FAILURES += 1
        if error_message:
            _LAST_RETRYABLE_ERROR = error_message
        if _CONSECUTIVE_FAILURES >= settings.stockdb_mcp_circuit_failure_threshold:
            _CIRCUIT_OPEN_UNTIL = (
                time.monotonic() + settings.stockdb_mcp_circuit_cooldown_seconds
            )
            logger.warning(
                "StockDB MCP 熔断开启：连续 %s 次失败，冷却 %ss",
                _CONSECUTIVE_FAILURES,
                settings.stockdb_mcp_circuit_cooldown_seconds,
            )


def _record_success() -> None:
    global _CONSECUTIVE_FAILURES, _CIRCUIT_OPEN_UNTIL, _LAST_RETRYABLE_ERROR
    with _CIRCUIT_LOCK:
        _CONSECUTIVE_FAILURES = 0
        _CIRCUIT_OPEN_UNTIL = 0.0
        _LAST_RETRYABLE_ERROR = None


def _last_retryable_error() -> str | None:
    with _CIRCUIT_LOCK:
        return _LAST_RETRYABLE_ERROR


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
        self, payload: dict[str, Any], *, expect_response: bool = True
    ) -> dict[str, Any] | None:
        try:
            resp = self._session.post(
                self.base_url,
                json=payload,
                headers=self._headers(),
                timeout=self.timeout,
            )
        except requests.RequestException as e:
            raise StockDBMcpError(f"MCP 请求失败: {e}", retryable=True) from e

        session_id = resp.headers.get("Mcp-Session-Id")
        if session_id:
            self._session_id = session_id

        if resp.status_code >= 500:
            raise StockDBMcpError(
                f"MCP 服务端错误 HTTP {resp.status_code}",
                retryable=True,
                status_code=resp.status_code,
            )
        if resp.status_code in (401, 403, 404):
            # 会话失效（部分实现用 404 表示 session 过期）→ 允许上层重握手
            self._session_id = None
            raise StockDBMcpError(
                f"MCP 会话/鉴权错误 HTTP {resp.status_code}",
                retryable=True,
                status_code=resp.status_code,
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

    def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        """调用 MCP 工具并解析 content；工具级 isError 视为不可重试失败。"""
        with self._lock:
            self._ensure_session()
            body = self._post(
                {
                    "jsonrpc": _JSONRPC_VERSION,
                    "id": self._next_id(),
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                }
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
    ):
        self._client = client or StockDBMcpClient()
        self.last_call_info: dict[str, Any] | None = None
        # 仅供只读探测/观察路径：P1 子开关控制的是"写正式表"，而 Phase 0
        # 探测本身不落库；不旁路则默认配置下 9 个验收工具最多成功 5 个。
        # 总开关/预算/熔断/限速护栏不受影响。
        self._bypass_dimension_switches = bool(bypass_dimension_switches)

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

    def _call(self, query: str, tool: str, arguments: dict[str, Any]) -> ProviderResult:
        """带护栏的工具调用：开关/熔断/预算/限速/退避重试。"""
        if not self._is_enabled():
            return self._unavailable(query, "stockdb_mcp_enabled=false")

        resolved_tool = tool if tool.startswith("stockdb_") else f"stockdb_{tool}"
        circuit_open, retry_after = _circuit_state()
        if circuit_open:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info={
                    "provider": "stockdb_mcp",
                    "query": query,
                    "circuit_open": True,
                    "retry_after_seconds": round(retry_after, 1),
                    "last_upstream_error": _last_retryable_error(),
                    "pacing_extra_seconds": pacing_extra_seconds(),
                },
                degrade_reason="MCP 熔断冷却中",
            )

        last_error: StockDBMcpError | None = None
        for attempt in range(settings.stockdb_mcp_max_retries + 1):
            if not _acquire_budget():
                return ProviderResult(
                    status=ProviderStatus.UNAVAILABLE,
                    query_info={
                        "provider": "stockdb_mcp",
                        "query": query,
                        "budget_exhausted": True,
                        **_budget_snapshot(),
                    },
                    degrade_reason="MCP 每日调用预算已耗尽",
                )
            _respect_min_interval()
            started = time.monotonic()
            try:
                data = self._client.call_tool(resolved_tool, arguments)
            except StockDBMcpError as e:
                last_error = e
                if e.retryable:
                    # 降速但不计熔断：熔断按"逻辑调用"计数，整次调用（含重试）
                    # 耗尽后才记一次失败。否则 max_retries=3 时单个坏代码就吃掉
                    # 5 次阈值中的 4 次，一个瞬时抖动即触发 30 分钟停摆。
                    _adjust_pacing(failed=True)
                    if attempt >= settings.stockdb_mcp_max_retries:
                        break
                    time.sleep(min(2.0**attempt, 8.0))
                    continue
                # 工具层/参数错误：不计熔断、不重试
                return ProviderResult(
                    status=ProviderStatus.ERROR,
                    query_info={
                        "provider": "stockdb_mcp",
                        "query": query,
                        "tool": resolved_tool,
                    },
                    error_message=str(e),
                )
            _record_success()
            _adjust_pacing(failed=False)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            self.last_call_info = {
                "tool": resolved_tool,
                "elapsed_ms": elapsed_ms,
                **_budget_snapshot(),
            }
            if data is None or (isinstance(data, (list, dict)) and not data):
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    data=data,
                    query_info={
                        "provider": "stockdb_mcp",
                        "query": query,
                        "tool": resolved_tool,
                        "elapsed_ms": elapsed_ms,
                    },
                    degrade_reason="MCP 返回空数据",
                )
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

        _record_failure(str(last_error) if last_error else None)
        return ProviderResult(
            status=ProviderStatus.ERROR,
            query_info={
                "provider": "stockdb_mcp",
                "query": query,
                "tool": resolved_tool,
                "pacing_extra_seconds": pacing_extra_seconds(),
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
        """
        if not self._dimension_enabled(settings.stockdb_mcp_valuation_enabled):
            return self._unavailable("valuation", "stockdb_mcp_valuation_enabled=false")
        codes = [_to_jq_code(s) for s in symbols]
        result = self._call(
            "valuation",
            "get_fundamentals",
            {
                "table": "valuation",
                "filters": [{"column": "code", "op": "in_", "values": codes}],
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

    # -- P2：研究通道（历史 tick / 竞价 / 两融），不进生产链路 -----------------

    def get_ticks(self, symbol: str, end_dt: str, count: int = 100) -> ProviderResult:
        """历史逐笔快照（盘后 15:00 更新，非实时；仅研究用途）。

        ``security`` 按当前 inputSchema 必须为字符串。
        """
        return self._call(
            "ticks",
            "get_ticks",
            {"security": str(symbol), "count": int(count), "end_dt": str(end_dt)},
        )

    def get_call_auction(
        self, symbol: str, start_date: str, end_date: str
    ) -> ProviderResult:
        """集合竞价价量 + 五档盘口（security 必须为 list；仅研究用途）。"""
        return self._call(
            "call_auction",
            "get_call_auction",
            {
                "security": [str(symbol)],
                "start_date": str(start_date),
                "end_date": str(end_date),
            },
        )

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
        circuit_open, retry_after = _circuit_state()
        if circuit_open:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info={
                    "provider": "stockdb_mcp",
                    "query": "tools_list",
                    "circuit_open": True,
                    "retry_after_seconds": round(retry_after, 1),
                },
                degrade_reason="MCP 熔断冷却中",
            )
        if not _acquire_budget():
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info={
                    "provider": "stockdb_mcp",
                    "query": "tools_list",
                    "budget_exhausted": True,
                    **_budget_snapshot(),
                },
                degrade_reason="MCP 每日调用预算已耗尽",
            )
        _respect_min_interval()
        started = time.monotonic()
        try:
            tools = self._client.list_tools()
        except StockDBMcpError as e:
            _record_failure()
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info={"provider": "stockdb_mcp", "query": "tools_list"},
                error_message=str(e),
            )
        _record_success()
        return ProviderResult(
            status=ProviderStatus.OK,
            data=[t.get("name") for t in tools],
            query_info={
                "provider": "stockdb_mcp",
                "query": "tools_list",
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
