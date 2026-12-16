from __future__ import annotations

import functools
import importlib.metadata as importlib_metadata
import json
import logging
import os
import platform
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Header
from pydantic import BaseModel, Field

from gmtrade_bridge.stockdb_codec import (
    StockDbCodecError,
    head_hex as _stockdb_head_hex,
    loads as _stockdb_loads_msgpack,
)

app = FastAPI(title="gmtrade HTTP bridge", version="0.1.0")
logger = logging.getLogger("gmtrade_bridge")

_ACCOUNT_SYNC_WAIT_SECONDS = 10
_ACCOUNT_SYNC_POLL_INTERVAL_SECONDS = 1
_SESSION_IDLE_TTL_SECONDS = 300


_SESSION_LOCK = threading.Lock()
_GMTRADE_CALL_LOCK = threading.RLock()
_SESSION_CACHE: dict[str, dict[str, Any]] = {}
_QUOTE_CACHE_LOCK = threading.Lock()
_QUOTE_CACHE: dict[str, dict[str, Any]] = {}
_ORDER_IDEMPOTENCY_LOCK = threading.Lock()
_ORDER_IDEMPOTENCY_CACHE: dict[str, dict[str, Any]] = {}
_ORDER_IDEMPOTENCY_INFLIGHT_LOCK = threading.Lock()
_ORDER_IDEMPOTENCY_INFLIGHT: dict[str, threading.RLock] = {}
_BRIDGE_CONFIG_PATH = os.getenv(
    "GM_BRIDGE_CONFIG_PATH",
    os.path.join(os.path.dirname(__file__), "bridge_config.json"),
)
_ORDER_IDEMPOTENCY_STORE_PATH = os.getenv(
    "GM_BRIDGE_ORDER_IDEMPOTENCY_STORE_PATH",
    os.path.join(os.path.dirname(_BRIDGE_CONFIG_PATH), "order_idempotency.json"),
)
_TERMINAL_HEALTHCHECK_SYMBOL = os.getenv(
    "GM_TERMINAL_HEALTHCHECK_SYMBOL", "SHSE.600000"
)
_STOCKDB_HOST = os.getenv("STOCKDB_HOST", "127.0.0.1")
_STOCKDB_PORT = int(os.getenv("STOCKDB_PORT", "7899") or "7899")
_STOCKDB_TIMEOUT_SECONDS = float(os.getenv("STOCKDB_TIMEOUT_SECONDS", "5") or "5")
_STOCKDB_HEALTH_TTL_SECONDS = float(os.getenv("STOCKDB_HEALTH_TTL_SECONDS", "5") or "5")
_STOCKDB_FRESHNESS_TTL_SECONDS = float(
    os.getenv("STOCKDB_FRESHNESS_TTL_SECONDS", "60") or "60"
)
_STOCKDB_BATCH_MAX_SYMBOLS = int(os.getenv("STOCKDB_BATCH_MAX_SYMBOLS", "200") or "200")
_STOCKDB_BATCH_MAX_WORKERS = int(os.getenv("STOCKDB_BATCH_MAX_WORKERS", "1") or "1")
_STOCKDB_BATCH_ITEM_TIMEOUT_SECONDS = float(
    os.getenv("STOCKDB_BATCH_ITEM_TIMEOUT_SECONDS", "3") or "3"
)
# 总超时须小于 q-hunter 客户端 batch timeout（默认 25s），留出返回余量。
_STOCKDB_BATCH_TOTAL_TIMEOUT_SECONDS = float(
    os.getenv("STOCKDB_BATCH_TOTAL_TIMEOUT_SECONDS", "20") or "20"
)
_STOCKDB_PROBE_SYMBOLS = [
    item.strip()
    for item in os.getenv(
        "STOCKDB_PROBE_SYMBOLS", "600000,600519,000001,601318,000858"
    ).split(",")
    if item.strip()
]
# 全市场截面实测：独立进程直读 14.4s，但在 bridge 进程内（uvicorn + gm-api agent
# 线程竞争 GIL 读 3.5MB）实测 31–55s，且重启 stockdb 后仍为 55s；预留充分余量。
_STOCKDB_HEAVY_TIMEOUT_SECONDS = float(
    os.getenv("STOCKDB_HEAVY_TIMEOUT_SECONDS", "150") or "150"
)
# 重查询会长时间占住 _STOCKDB_REQUEST_LOCK，默认禁止在交易时段执行。
_STOCKDB_HEAVY_TRADING_GUARD = str(
    os.getenv("STOCKDB_HEAVY_TRADING_GUARD", "true")
).strip().lower() not in {"0", "false", "no", "off"}
# 截面查询代码区间：实测 k1=fwd:000001,999999 可返回全市场 7516 行。
_STOCKDB_CROSS_SECTION_CODE_START = os.getenv(
    "STOCKDB_CROSS_SECTION_CODE_START", "000001"
)
_STOCKDB_CROSS_SECTION_CODE_END = os.getenv("STOCKDB_CROSS_SECTION_CODE_END", "999999")
# 引擎忽略字段投影参数，裁剪必须在 bridge 侧完成（3.5MB → 约 1MB）。
_STOCKDB_CROSS_SECTION_DEFAULT_FIELDS = (
    "code",
    "date",
    "name",
    "open",
    "high",
    "low",
    "close",
    "pre_close",
    "volume",
    "amount",
    "turnover",
    "pct_chg",
    "amplitude",
    "is_st",
    "total_share",
    "float_share",
    "total_mv",
    "float_mv",
    "pe_ttm",
    "pb",
)
# stockdb-server 在并发查询下可能阻塞整个进程；所有数据请求必须串行。
_STOCKDB_REQUEST_LOCK = threading.Lock()
_STOCKDB_BATCH_LOCK = threading.Lock()
_STOCKDB_HEALTH_LOCK = threading.Lock()
_STOCKDB_HEALTH_CACHE: dict[str, Any] = {"checked_at": 0.0, "available": False}
_STOCKDB_FRESHNESS_LOCK = threading.Lock()
_STOCKDB_FRESHNESS_CACHE: dict[str, Any] = {"checked_at": 0.0, "payload": None}
# StockDB 默认返回 MessagePack；`json=1` 才返回 JSON（实测 json=true 等效）。
_STOCKDB_JSON_PARAM = os.getenv("STOCKDB_JSON_PARAM", "json")
_STOCKDB_JSON_PARAM_VALUE = os.getenv("STOCKDB_JSON_PARAM_VALUE", "1")
_STOCKDB_NO_PROXY_OPENER: urllib.request.OpenerDirector | None = None
_STOCKDB_NO_PROXY_OPENER_LOCK = threading.Lock()


def _stockdb_opener() -> urllib.request.OpenerDirector:
    """返回显式禁用代理的 opener，专供 StockDB 回环请求使用。

    事故背景（2026-09-16）：`urllib.request.urlopen` 使用进程级全局 opener，它在
    首次调用时构建并**永久缓存** `ProxyHandler` 读到的系统代理。bridge 进程启动时
    系统代理（clash 127.0.0.1:7890）处于开启状态，该代理被固化进 opener；之后代理
    关闭也不会失效——`proxy_bypass()` 在 `ProxyEnable=0` 时直接返回 0，于是 loopback
    的 `127.0.0.1:7899` 请求被转发到已停止的代理端口，表现为
    502/503（connection refused / timed out），而直连探针一切正常。

    StockDB 只监听本机 `127.0.0.1`，任何情况下都不得走代理，因此这里用独立 opener
    并显式传入空 `ProxyHandler`，使该链路不再受系统代理状态影响。
    """
    global _STOCKDB_NO_PROXY_OPENER
    opener = _STOCKDB_NO_PROXY_OPENER
    if opener is None:
        with _STOCKDB_NO_PROXY_OPENER_LOCK:
            opener = _STOCKDB_NO_PROXY_OPENER
            if opener is None:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                _STOCKDB_NO_PROXY_OPENER = opener
    return opener


class GmApiAgentRuntimeConfig(BaseModel):
    db_path: str = "runtime/gm_api_agent.sqlite3"
    strategy_id: str = ""
    command_timeout_seconds: float = 8.0
    command_poll_interval_ms: int = 50
    snapshot_ttl_seconds: float = 3.0
    heartbeat_interval_ms: int = 1000
    heartbeat_stale_seconds: float = 20.0
    poll_interval_ms: int = 250
    max_command_age_seconds: float = 120.0
    max_running_seconds: float = 20.0
    max_attempts: int = 3
    maintenance_interval_seconds: float = 60.0
    events_retention_days: int = 7


class BridgeRuntimeConfig(BaseModel):
    terminal_enabled: bool = False
    serv_addr: str | None = None
    terminal_mode: str = "remote"
    trade_backend: str = "gmtrade"
    bridge_auth_token: str = ""
    gm_api_token: str = ""
    gm_quote_token: str = ""
    gm_api_account_id: str = ""
    gm_api_agent: GmApiAgentRuntimeConfig = Field(
        default_factory=GmApiAgentRuntimeConfig
    )
    quote_cache_ttl_seconds: float = 3.0
    quote_timeout_seconds: float = 5.0
    allow_submit_without_quote_validation: bool = True
    default_sec_type1: int = 1010


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utcnow_millis() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def _build_session_key(endpoint: str, account_id: str, token: str) -> str:
    return f"{endpoint}::{account_id}::{token}"


def _normalized_endpoint() -> str:
    endpoint = os.getenv("GMTRADE_ENDPOINT", "api.myquant.cn:9000")
    if endpoint.startswith("http://"):
        return endpoint[len("http://") :]
    if endpoint.startswith("https://"):
        return endpoint[len("https://") :]
    return endpoint


def _peek_cached_session(
    session_key: str, now: float, *, touch: bool
) -> dict[str, Any] | None:
    with _SESSION_LOCK:
        cached = _SESSION_CACHE.get(session_key)
        if not cached:
            return None
        last_used_at = float(cached.get("last_used_at", cached.get("created_at", 0.0)))
        if now - last_used_at > _SESSION_IDLE_TTL_SECONDS:
            _SESSION_CACHE.pop(session_key, None)
            return None
        if touch:
            cached["last_used_at"] = now
        return cached


def _get_cached_session(session_key: str, now: float) -> dict[str, Any] | None:
    cached = _peek_cached_session(session_key, now, touch=True)
    if not cached:
        return None
    if str(cached.get("state") or "ready") != "ready":
        return None
    return cached


def _store_session(session_key: str, api: dict[str, Any], now: float) -> dict[str, Any]:
    session_payload = {
        "session_key": session_key,
        "api": api,
        "state": "ready",
        "last_error": None,
        "last_synced_at": None,
        "last_snapshot": None,
        "created_at": now,
        "last_used_at": now,
    }
    with _SESSION_LOCK:
        _SESSION_CACHE.clear()
        _SESSION_CACHE[session_key] = session_payload
    return session_payload


def _mark_session_error(session_key: str, detail: str) -> None:
    with _SESSION_LOCK:
        cached = _SESSION_CACHE.get(session_key)
        if not cached:
            return
        cached["state"] = "error"
        cached["last_error"] = detail
        cached["last_used_at"] = time.time()


def _update_session_snapshot(session_key: str, snapshot: dict[str, Any]) -> None:
    with _SESSION_LOCK:
        cached = _SESSION_CACHE.get(session_key)
        if not cached:
            return
        cached["state"] = "ready"
        cached["last_error"] = None
        cached["last_snapshot"] = snapshot
        cached["last_synced_at"] = _utcnow_iso()
        cached["last_used_at"] = time.time()


class OrderRequest(BaseModel):
    client_order_id: str | None = None
    event_id: int | None = None
    account_id: str | None = None
    symbol: str = ""
    order_side: str = "BUY"
    order_type: str = "LIMIT"
    requested_quantity: int = 0
    limit_price: float | None = None
    policy_hint: str | None = None
    operation_profile: str | None = None
    strategy_template: str | None = None
    strategy_action: str | None = None
    planned_holding_minutes: int | None = None


class CancelOrderRequest(BaseModel):
    account_id: str | None = None
    provider_order_id: str = ""


class StockDBShareInfoBatchRequest(BaseModel):
    symbols: list[str] = Field(default_factory=list)
    trade_date: str = ""


def _import_gmtrade():
    """Try multiple import paths for gmtrade SDK compatibility."""
    from importlib import import_module

    for module_path in ("gmtrade.api", "gmtrade"):
        try:
            return import_module(module_path)
        except ImportError:
            continue
    raise ImportError("No gmtrade module found")


def _import_gmquote():
    """Try multiple import paths for gm quote SDK compatibility."""
    from importlib import import_module

    for module_path in ("gm.api", "gm"):
        try:
            return import_module(module_path)
        except ImportError:
            continue
    raise ImportError("No gm quote module found")


def _load_bridge_runtime_config() -> tuple[BridgeRuntimeConfig, str | None]:
    raw_payload: dict[str, Any] = {}
    if os.path.exists(_BRIDGE_CONFIG_PATH):
        try:
            with open(_BRIDGE_CONFIG_PATH, "r", encoding="utf-8") as handle:
                loaded = json.load(handle)
        except Exception as exc:
            return (
                BridgeRuntimeConfig(),
                f"bridge config load failed from {_BRIDGE_CONFIG_PATH}: {exc}",
            )
        if not isinstance(loaded, dict):
            return (
                BridgeRuntimeConfig(),
                f"bridge config at {_BRIDGE_CONFIG_PATH} must be a JSON object",
            )
        raw_payload = loaded
    try:
        return BridgeRuntimeConfig(**raw_payload), None
    except Exception as exc:
        return (
            BridgeRuntimeConfig(),
            f"bridge config validation failed for {_BRIDGE_CONFIG_PATH}: {exc}",
        )


def _using_gm_api_agent(config: BridgeRuntimeConfig) -> bool:
    return config.trade_backend == "gm_api_agent"


def _validate_bridge_auth_token(token: str, config: BridgeRuntimeConfig) -> None:
    expected = (config.bridge_auth_token or "").strip()
    if _using_gm_api_agent(config) and not expected:
        raise HTTPException(
            status_code=503,
            detail="agent 模式要求在 bridge_config.json 配置 bridge_auth_token",
        )
    if expected and token != expected:
        raise HTTPException(status_code=403, detail="Invalid bridge bearer token")


def _resolve_quote_token(request_token: str, config: BridgeRuntimeConfig) -> str:
    if _using_gm_api_agent(config):
        quote_token = (config.gm_quote_token or config.gm_api_token or "").strip()
        if not quote_token:
            raise HTTPException(
                status_code=503,
                detail="agent 模式 quote 路径要求在 bridge_config.json 配置 gm_quote_token 或 gm_api_token",
            )
        return quote_token
    return request_token


def _get_agent_client(config: BridgeRuntimeConfig):
    from .gm_api_agent_client import build_agent_client_from_config

    return build_agent_client_from_config(config, config_path=_BRIDGE_CONFIG_PATH)


def _get_gmtrade_backend():
    from .gmtrade_backend import GmtradeBackend

    return GmtradeBackend(
        get_gmtrade_api=_get_gmtrade_api,
        fetch_account_snapshot_with_relogin=_fetch_account_snapshot_with_relogin,
        normalized_endpoint=_normalized_endpoint,
        build_session_key=_build_session_key,
        peek_cached_session=_peek_cached_session,
        order_idempotency_key=_order_idempotency_key,
        get_order_idempotency_inflight_lock=_get_order_idempotency_inflight_lock,
        submit_order_locked=_submit_order_locked,
        load_order_rows=_load_order_rows,
        load_execution_report_rows=_load_execution_report_rows,
        extract_provider_order_id=_extract_provider_order_id,
        get_order_idempotency_record=_get_order_idempotency_record,
        find_order_idempotency_record_by_provider_order_id=_find_order_idempotency_record_by_provider_order_id,
        build_order_query_item=_build_order_query_item,
        build_synthetic_order_query_item_from_record=_build_synthetic_order_query_item_from_record,
        normalize_gm_symbol=_normalize_gm_symbol,
        as_plain_object=_as_plain_object,
        log_sdk_failure=_log_sdk_failure,
        mark_session_error=_mark_session_error,
        gmtrade_call_lock=_GMTRADE_CALL_LOCK,
        logger=logger,
    )


def _package_version(package_name: str) -> str:
    try:
        return importlib_metadata.version(package_name)
    except importlib_metadata.PackageNotFoundError:
        return "not-installed"
    except Exception as exc:
        return f"unknown: {type(exc).__name__}: {exc}"


def _gmtrade_environment_summary() -> dict[str, Any]:
    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "gm_version": _package_version("gm"),
        "gmtrade_version": _package_version("gmtrade"),
        "endpoint": _normalized_endpoint(),
    }


def _summarize_sdk_object(value: Any) -> dict[str, Any]:
    summary: dict[str, Any] = {"type": type(value).__name__}
    try:
        plain = {
            str(key): str(val)
            for key, val in vars(value).items()
            if not str(key).startswith("_") and "token" not in str(key).lower()
        }
    except Exception:
        plain = {}
    if plain:
        summary["fields"] = plain
    return summary


def _log_sdk_failure(
    action: str,
    account_id: str,
    exc: Exception,
    *,
    endpoint: str | None = None,
    elapsed_ms: int | None = None,
) -> None:
    logger.exception(
        "gmtrade SDK call failed action=%s account_id=%s endpoint=%s elapsed_ms=%s "
        "exc_type=%s exc=%r env=%s",
        action,
        account_id,
        endpoint or _normalized_endpoint(),
        elapsed_ms,
        type(exc).__name__,
        exc,
        _gmtrade_environment_summary(),
    )


def _get_gmtrade_api(
    token: str, account_id: str, *, force_refresh: bool = False
) -> dict[str, Any]:
    """Return a cached gmtrade session payload, reusing warm sessions when possible."""
    try:
        gm_api = _import_gmtrade()
    except ImportError as exc:
        raise HTTPException(
            status_code=500,
            detail="gmtrade SDK not installed in bridge environment",
        ) from exc

    endpoint = _normalized_endpoint()

    session_key = _build_session_key(endpoint, account_id, token)
    now = time.time()
    if not force_refresh:
        cached = _get_cached_session(session_key, now)
        if cached is not None:
            return cached

    with _GMTRADE_CALL_LOCK:
        start = time.monotonic()
        try:
            gm_api.set_token(token)
        except Exception as exc:
            _log_sdk_failure(
                "set_token",
                account_id,
                exc,
                endpoint=endpoint,
                elapsed_ms=round((time.monotonic() - start) * 1000),
            )
            raise HTTPException(
                status_code=401,
                detail=f"gmtrade set_token failed: {type(exc).__name__}: {exc}",
            ) from exc

        try:
            start = time.monotonic()
            gm_api.set_endpoint(endpoint)
        except Exception as exc:
            _log_sdk_failure(
                "set_endpoint",
                account_id,
                exc,
                endpoint=endpoint,
                elapsed_ms=round((time.monotonic() - start) * 1000),
            )
            raise HTTPException(
                status_code=502,
                detail=f"gmtrade set_endpoint failed: {type(exc).__name__}: {exc}",
            ) from exc

        try:
            start = time.monotonic()
            account = gm_api.account(account_id=account_id, account_alias="")
        except Exception as exc:
            _log_sdk_failure(
                "account",
                account_id,
                exc,
                endpoint=endpoint,
                elapsed_ms=round((time.monotonic() - start) * 1000),
            )
            raise HTTPException(
                status_code=502,
                detail=(
                    f"gmtrade account lookup failed for {account_id}: "
                    f"{type(exc).__name__}: {exc}"
                ),
            ) from exc

        try:
            start = time.monotonic()
            login_result = gm_api.login(account)
            if login_result is None:
                logger.warning(
                    "gmtrade login returned None account_id=%s elapsed_ms=%s env=%s",
                    account_id,
                    round((time.monotonic() - start) * 1000),
                    _gmtrade_environment_summary(),
                )
        except Exception as exc:
            _log_sdk_failure(
                "login",
                account_id,
                exc,
                endpoint=endpoint,
                elapsed_ms=round((time.monotonic() - start) * 1000),
            )
            raise HTTPException(
                status_code=401,
                detail=f"gmtrade login failed for {account_id}: {type(exc).__name__}: {exc}",
            ) from exc

    get_positions = getattr(gm_api, "get_positions", None)
    if get_positions is None:
        get_positions = getattr(gm_api, "get_position", None)
    if get_positions is None:
        raise HTTPException(
            status_code=500,
            detail="gmtrade SDK missing get_positions/get_position API",
        )

    api = {
        "account": account,
        "get_cash": gm_api.get_cash,
        "get_positions": get_positions,
        "order_volume": gm_api.order_volume,
        "order_cancel": getattr(gm_api, "order_cancel", None),
        "get_orders": getattr(gm_api, "get_orders", None),
        "get_unfinished_orders": getattr(gm_api, "get_unfinished_orders", None),
        "get_execution_reports": getattr(gm_api, "get_execution_reports", None),
        "current": getattr(gm_api, "current", None),
        "current_price": getattr(gm_api, "current_price", None),
        "get_symbols": getattr(gm_api, "get_symbols", None),
        "OrderSide_Buy": gm_api.OrderSide_Buy,
        "OrderSide_Sell": gm_api.OrderSide_Sell,
        "OrderType_Limit": gm_api.OrderType_Limit,
        "OrderType_Market": gm_api.OrderType_Market,
        "PositionEffect_Open": gm_api.PositionEffect_Open,
        "PositionEffect_Close": gm_api.PositionEffect_Close,
    }
    return _store_session(session_key, api, now)


def _to_json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return _to_json_safe(value.value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, dict):
        return {str(key): _to_json_safe(val) for key, val in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_to_json_safe(item) for item in value]
    if hasattr(value, "ListFields") and hasattr(value, "DESCRIPTOR"):
        fields = {}
        for descriptor, field_value in value.ListFields():
            fields[str(descriptor.name)] = _to_json_safe(field_value)
        return fields
    if hasattr(value, "__dict__"):
        return {
            str(key): _to_json_safe(val)
            for key, val in vars(value).items()
            if not key.startswith("_") and not callable(val)
        }
    return str(value)


def _as_plain_object(value: Any) -> dict:
    if value is None:
        return {}
    if isinstance(value, dict):
        normalized = _to_json_safe(value)
        return normalized if isinstance(normalized, dict) else {}
    if hasattr(value, "ListFields") and hasattr(value, "DESCRIPTOR"):
        normalized = _to_json_safe(value)
        return normalized if isinstance(normalized, dict) else {}
    if hasattr(value, "__dict__"):
        normalized = _to_json_safe(value)
        return normalized if isinstance(normalized, dict) else {}
    return {}


def _order_idempotency_key(account_id: str, client_order_id: str | None) -> str | None:
    text = str(client_order_id or "").strip()
    if not text:
        return None
    return f"{account_id}:{text}"


def _load_order_idempotency_store() -> dict[str, dict[str, Any]]:
    with _ORDER_IDEMPOTENCY_LOCK:
        if _ORDER_IDEMPOTENCY_CACHE:
            return dict(_ORDER_IDEMPOTENCY_CACHE)
        try:
            with open(_ORDER_IDEMPOTENCY_STORE_PATH, encoding="utf-8") as fh:
                payload = json.load(fh)
        except FileNotFoundError:
            payload = {}
        except Exception:
            payload = {}
        if isinstance(payload, dict):
            for key, value in payload.items():
                if isinstance(value, dict):
                    _ORDER_IDEMPOTENCY_CACHE[str(key)] = dict(value)
        return dict(_ORDER_IDEMPOTENCY_CACHE)


def _save_order_idempotency_record(key: str, record: dict[str, Any]) -> bool:
    with _ORDER_IDEMPOTENCY_LOCK:
        _ORDER_IDEMPOTENCY_CACHE[key] = dict(record)
        os.makedirs(os.path.dirname(_ORDER_IDEMPOTENCY_STORE_PATH), exist_ok=True)
        tmp_path = f"{_ORDER_IDEMPOTENCY_STORE_PATH}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(
                    _ORDER_IDEMPOTENCY_CACHE,
                    fh,
                    ensure_ascii=False,
                    sort_keys=True,
                )
            os.replace(tmp_path, _ORDER_IDEMPOTENCY_STORE_PATH)
            return True
        except Exception:
            return False


def _get_order_idempotency_record(key: str | None) -> dict[str, Any] | None:
    if not key:
        return None
    return _load_order_idempotency_store().get(key)


def _find_order_idempotency_record_by_provider_order_id(
    account_id: str, provider_order_id: str | None
) -> dict[str, Any] | None:
    provider_order_id = str(provider_order_id or "").strip()
    if not provider_order_id:
        return None
    for record in _load_order_idempotency_store().values():
        if (
            str(record.get("account_id") or "").strip() == account_id
            and str(record.get("provider_order_id") or "").strip() == provider_order_id
        ):
            return record
    return None


def _get_order_idempotency_inflight_lock(key: str | None) -> threading.RLock:
    if not key:
        return _GMTRADE_CALL_LOCK
    with _ORDER_IDEMPOTENCY_INFLIGHT_LOCK:
        lock = _ORDER_IDEMPOTENCY_INFLIGHT.get(key)
        if lock is None:
            lock = threading.RLock()
            _ORDER_IDEMPOTENCY_INFLIGHT[key] = lock
        return lock


def _coerce_float(value: Any, fallback: float | None = 0.0) -> float:
    candidate = value if value is not None else fallback
    if candidate is None:
        return 0.0
    return float(candidate)


def _coerce_optional_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _coerce_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_gm_symbol(value: str) -> str:
    if value.endswith(".SH"):
        return f"SHSE.{value[:-3]}"
    if value.endswith(".SZ"):
        return f"SZSE.{value[:-3]}"
    return value


def _normalize_order_price_precision(symbol: str, price: float) -> float:
    if symbol.startswith(("SHSE.", "SZSE.")) or symbol.endswith((".SH", ".SZ")):
        return round(price, 2)
    return round(price, 4)


def _get_quote_cache(symbol: str, ttl_seconds: float) -> dict[str, Any] | None:
    now = time.time()
    with _QUOTE_CACHE_LOCK:
        cached = _QUOTE_CACHE.get(symbol)
        if not cached:
            return None
        cached_at = float(cached.get("cached_at") or 0.0)
        if ttl_seconds > 0 and now - cached_at > ttl_seconds:
            _QUOTE_CACHE.pop(symbol, None)
            return None
        return dict(cached)


def _set_quote_cache(symbol: str, payload: dict[str, Any]) -> None:
    with _QUOTE_CACHE_LOCK:
        _QUOTE_CACHE[symbol] = {**payload, "cached_at": time.time()}


def _build_terminal_config_summary(config: BridgeRuntimeConfig) -> dict[str, Any]:
    return {
        "terminal_enabled": config.terminal_enabled,
        "serv_addr": config.serv_addr,
        "terminal_mode": config.terminal_mode,
        "quote_cache_ttl_seconds": config.quote_cache_ttl_seconds,
        "quote_timeout_seconds": config.quote_timeout_seconds,
        "allow_submit_without_quote_validation": config.allow_submit_without_quote_validation,
        "default_sec_type1": config.default_sec_type1,
        "config_path": _BRIDGE_CONFIG_PATH,
    }


def _build_quote_unavailable_result(
    *,
    config: BridgeRuntimeConfig,
    status: str,
    warning: str,
    source: str,
) -> dict[str, Any]:
    return {
        "quote_validation_status": status,
        "quote_warning": warning,
        "quote_source": source,
        "quote_context": {
            "last_price": None,
            "best_bid_price": None,
            "best_ask_price": None,
            "upper_limit_price": None,
            "lower_limit_price": None,
            "quote_ts": None,
            "terminal_enabled": config.terminal_enabled,
            "serv_addr": config.serv_addr,
        },
        "limit_price": None,
        "requested_limit_price": None,
        "price_adjusted": False,
        "adjust_reason": None,
        "adjust_reference": None,
    }


def _build_flat_quote_unavailable_result(
    *,
    config: BridgeRuntimeConfig,
    status: str,
    warning: str,
    source: str,
    symbol: str,
) -> dict[str, Any]:
    return {
        "quote_validation_status": status,
        "quote_warning": warning,
        "quote_source": source,
        "symbol": symbol,
        "ts": None,
        "bid_px_1": None,
        "bid_vol_1": None,
        "ask_px_1": None,
        "ask_vol_1": None,
        "last_px": None,
        "last_vol": None,
    }


def _extract_first_payload_row(payload: Any) -> dict[str, Any]:
    if isinstance(payload, list):
        if not payload:
            return {}
        first = payload[0]
        if isinstance(first, (int, float)):
            return {"price": float(first)}
        return _as_plain_object(first)
    if isinstance(payload, (int, float)):
        return {"price": float(payload)}
    return _as_plain_object(payload)


def _extract_payload_rows(payload: Any) -> list[dict[str, Any]]:
    if payload is None:
        return []
    if isinstance(payload, list):
        rows = payload
    else:
        rows = [payload]
    normalized_rows = []
    for row in rows:
        normalized = _as_plain_object(row)
        if normalized:
            normalized_rows.append(normalized)
    return normalized_rows


def _call_optional_api_rows(
    api_fn,
    call_specs: list[tuple[tuple[Any, ...], dict[str, Any]]],
    *,
    api_name: str = "optional_api",
    account_id: str | None = None,
) -> list[dict[str, Any]]:
    if not callable(api_fn):
        logger.warning(
            "gmtrade optional API unavailable api=%s account_id=%s",
            api_name,
            account_id,
        )
        return []
    for args, kwargs in call_specs:
        start = time.monotonic()
        try:
            return _extract_payload_rows(api_fn(*args, **kwargs))
        except TypeError:
            continue
        except Exception as exc:
            _log_sdk_failure(
                api_name,
                account_id or "",
                exc,
                elapsed_ms=round((time.monotonic() - start) * 1000),
            )
            return []
    return []


def _call_optional_api(
    api_fn, call_specs: list[tuple[tuple[Any, ...], dict[str, Any]]]
) -> dict[str, Any]:
    if not callable(api_fn):
        return {}
    for args, kwargs in call_specs:
        try:
            return _extract_first_payload_row(api_fn(*args, **kwargs))
        except TypeError:
            continue
        except Exception:
            return {}
    return {}


def _call_quote_api(
    api_fn,
    call_specs: list[tuple[tuple[Any, ...], dict[str, Any]]],
    *,
    api_name: str,
) -> dict[str, Any]:
    if not callable(api_fn):
        raise RuntimeError(f"{api_name} unavailable")
    last_type_error: Exception | None = None
    for args, kwargs in call_specs:
        try:
            return _extract_first_payload_row(api_fn(*args, **kwargs))
        except TypeError as exc:
            last_type_error = exc
            continue
        except Exception as exc:
            raise RuntimeError(f"{api_name} failed: {exc}") from exc
    if last_type_error is not None:
        raise RuntimeError(f"{api_name} signature unsupported: {last_type_error}")
    raise RuntimeError(f"{api_name} unavailable")


def _extract_level1_quote(
    snapshot: dict[str, Any],
) -> tuple[float | None, float | None]:
    quotes = snapshot.get("quotes")
    if isinstance(quotes, list) and quotes:
        level1 = _as_plain_object(quotes[0])
        return (
            _coerce_optional_float(level1.get("bid_p")),
            _coerce_optional_float(level1.get("ask_p")),
        )
    return (
        _coerce_optional_float(snapshot.get("bid_p")),
        _coerce_optional_float(snapshot.get("ask_p")),
    )


def _load_quote_snapshot(api: dict[str, Any], symbol: str) -> dict[str, Any]:
    snapshot = _call_quote_api(
        api.get("current"),
        [
            ((symbol,), {"include_call_auction": True}),
            (([symbol],), {"include_call_auction": True}),
            ((), {"symbols": symbol, "include_call_auction": True}),
            ((), {"symbols": [symbol], "include_call_auction": True}),
        ],
        api_name="gm.current",
    )
    if snapshot:
        return snapshot
    return _call_quote_api(
        api.get("current_price"),
        [
            ((symbol,), {}),
            (([symbol],), {}),
            ((), {"symbols": symbol}),
            ((), {"symbols": [symbol]}),
        ],
        api_name="gm.current_price",
    )


def _load_symbol_limits(api: dict[str, Any], symbol: str) -> dict[str, Any]:
    return _call_quote_api(
        api.get("get_symbols"),
        [
            ((), {"sec_type1": 1010, "symbols": symbol}),
            ((), {"sec_type1": 1010, "symbols": [symbol]}),
            ((1010, symbol), {}),
            ((1010, [symbol]), {}),
        ],
        api_name="gm.get_symbols",
    )


def _build_quote_client(token: str, config: BridgeRuntimeConfig) -> dict[str, Any]:
    if not config.terminal_enabled:
        raise RuntimeError("terminal quote validation is disabled")
    if not config.serv_addr:
        raise RuntimeError("terminal_enabled=true but serv_addr is missing")
    try:
        gm_quote = _import_gmquote()
    except ImportError as exc:
        raise RuntimeError(f"gm quote SDK unavailable: {exc}") from exc
    try:
        gm_quote.set_token(token)
    except Exception as exc:
        raise RuntimeError(f"gm set_token failed: {exc}") from exc

    set_serv_addr = getattr(gm_quote, "set_serv_addr", None)
    if not callable(set_serv_addr):
        raise RuntimeError("gm quote SDK missing set_serv_addr")
    try:
        set_serv_addr(config.serv_addr)
    except Exception as exc:
        raise RuntimeError(f"gm set_serv_addr failed: {exc}") from exc

    return {
        "current": getattr(gm_quote, "current", None),
        "current_price": getattr(gm_quote, "current_price", None),
        "get_symbols": getattr(gm_quote, "get_symbols", None),
    }


def _fetch_quote_context(
    token: str, symbol: str, config: BridgeRuntimeConfig
) -> dict[str, Any]:
    cached = _get_quote_cache(symbol, config.quote_cache_ttl_seconds)
    if cached is not None:
        return cached

    with _GMTRADE_CALL_LOCK:
        quote_api = _build_quote_client(token, config)
        snapshot = _load_quote_snapshot(quote_api, symbol)
        bid_price, ask_price = _extract_level1_quote(snapshot)
        last_price = _coerce_optional_float(snapshot.get("price"))
        upper_limit = _coerce_optional_float(snapshot.get("upper_limit"))
        lower_limit = _coerce_optional_float(snapshot.get("lower_limit"))

        if upper_limit is None or lower_limit is None:
            symbol_info = _call_quote_api(
                quote_api.get("get_symbols"),
                [
                    ((), {"sec_type1": config.default_sec_type1, "symbols": symbol}),
                    ((), {"sec_type1": config.default_sec_type1, "symbols": [symbol]}),
                    ((config.default_sec_type1, symbol), {}),
                    ((config.default_sec_type1, [symbol]), {}),
                ],
                api_name="gm.get_symbols",
            )
            if upper_limit is None:
                upper_limit = _coerce_optional_float(symbol_info.get("upper_limit"))
            if lower_limit is None:
                lower_limit = _coerce_optional_float(symbol_info.get("lower_limit"))

    if (
        last_price is None
        and bid_price is None
        and ask_price is None
        and upper_limit is None
        and lower_limit is None
    ):
        raise RuntimeError(f"gm quote returned empty payload for {symbol}")

    quote_context = {
        "last_price": last_price,
        "best_bid_price": bid_price,
        "best_ask_price": ask_price,
        "upper_limit_price": upper_limit,
        "lower_limit_price": lower_limit,
        "quote_ts": _utcnow_iso(),
        "terminal_enabled": config.terminal_enabled,
        "serv_addr": config.serv_addr,
    }
    _set_quote_cache(symbol, quote_context)
    return quote_context


def _snapshot_payload_sources(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = [snapshot]
    quote_context = snapshot.get("quote_context")
    if isinstance(quote_context, dict):
        sources.append(quote_context)
    quotes = snapshot.get("quotes")
    if isinstance(quotes, list) and quotes:
        first_quote = _as_plain_object(quotes[0])
        if first_quote:
            sources.append(first_quote)
    return sources


def _extract_snapshot_value(
    snapshot: dict[str, Any], candidate_keys: tuple[str, ...]
) -> Any:
    for source in _snapshot_payload_sources(snapshot):
        for key in candidate_keys:
            value = source.get(key)
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            return value
    return None


def _extract_observation_ts(snapshot: dict[str, Any]) -> Any:
    value = snapshot.get("observation_ts")
    if value is not None:
        return value

    quotes = snapshot.get("quotes")
    if isinstance(quotes, list) and quotes:
        first_quote = _as_plain_object(quotes[0])
        if first_quote:
            return first_quote.get("observation_ts")

    return None


def _coerce_quote_ts_millis(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            numeric = float(text)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return int(parsed.timestamp() * 1000)
        if numeric <= 0:
            return None
        return int(numeric * 1000) if numeric < 1_000_000_000_000 else int(numeric)
    if isinstance(value, (int, float)):
        numeric = float(value)
        if numeric <= 0:
            return None
        return int(numeric * 1000) if numeric < 1_000_000_000_000 else int(numeric)
    return None


def _build_flat_quote_snapshot_result(
    *,
    status: str,
    warning: str | None,
    source: str,
    symbol: str,
    ts: int | None,
    bid_px_1: float | None,
    bid_vol_1: float | None,
    ask_px_1: float | None,
    ask_vol_1: float | None,
    last_px: float | None,
    last_vol: float | None,
    open_px: float | None,
    high_px: float | None,
    low_px: float | None,
    prev_close_px: float | None,
    total_volume: float | None,
    total_amount: float | None,
    upper_limit_px: float | None,
    lower_limit_px: float | None,
) -> dict[str, Any]:
    return {
        "quote_validation_status": status,
        "quote_warning": warning,
        "quote_source": source,
        "symbol": symbol,
        "ts": ts,
        "bid_px_1": bid_px_1,
        "bid_vol_1": bid_vol_1,
        "ask_px_1": ask_px_1,
        "ask_vol_1": ask_vol_1,
        "last_px": last_px,
        "last_vol": last_vol,
        "open_px": open_px,
        "high_px": high_px,
        "low_px": low_px,
        "prev_close_px": prev_close_px,
        "total_volume": total_volume,
        "total_amount": total_amount,
        "upper_limit_px": upper_limit_px,
        "lower_limit_px": lower_limit_px,
    }


def _fetch_flat_quote_snapshot(
    token: str, symbol: str, config: BridgeRuntimeConfig
) -> dict[str, Any]:
    with _GMTRADE_CALL_LOCK:
        quote_api = _build_quote_client(token, config)
        snapshot = _load_quote_snapshot(quote_api, symbol)

    ts = _coerce_quote_ts_millis(_extract_observation_ts(snapshot))
    bid_px_1 = _coerce_optional_float(
        _extract_snapshot_value(snapshot, ("bid_px_1", "bid_p", "bid_price"))
    )
    bid_vol_1 = _coerce_optional_float(
        _extract_snapshot_value(
            snapshot, ("bid_vol_1", "bid_v", "bid_vol", "bid_volume", "bid_qty")
        )
    )
    ask_px_1 = _coerce_optional_float(
        _extract_snapshot_value(snapshot, ("ask_px_1", "ask_p", "ask_price"))
    )
    ask_vol_1 = _coerce_optional_float(
        _extract_snapshot_value(
            snapshot, ("ask_vol_1", "ask_v", "ask_vol", "ask_volume", "ask_qty")
        )
    )
    last_px = _coerce_optional_float(
        _extract_snapshot_value(
            snapshot,
            ("last_px", "price", "last_price", "last", "current_price", "close"),
        )
    )
    last_vol = _coerce_optional_float(
        _extract_snapshot_value(
            snapshot, ("last_vol", "volume", "last_volume", "trade_volume")
        )
    )
    open_px = _coerce_optional_float(
        _extract_snapshot_value(
            snapshot, ("open", "open_px", "open_price", "today_open")
        )
    )
    high_px = _coerce_optional_float(
        _extract_snapshot_value(snapshot, ("high", "high_px", "high_price", "day_high"))
    )
    low_px = _coerce_optional_float(
        _extract_snapshot_value(snapshot, ("low", "low_px", "low_price", "day_low"))
    )
    prev_close_px = _coerce_optional_float(
        _extract_snapshot_value(
            snapshot,
            ("pre_close", "prev_close", "last_close", "yclose", "preclose"),
        )
    )
    total_volume = _coerce_optional_float(
        _extract_snapshot_value(
            snapshot,
            ("cum_volume", "total_volume", "volume", "vol", "business_amount"),
        )
    )
    total_amount = _coerce_optional_float(
        _extract_snapshot_value(
            snapshot,
            ("cum_amount", "total_amount", "amount", "turnover", "business_balance"),
        )
    )
    upper_limit_px = _coerce_optional_float(
        _extract_snapshot_value(snapshot, ("upper_limit", "upper_limit_price"))
    )
    lower_limit_px = _coerce_optional_float(
        _extract_snapshot_value(snapshot, ("lower_limit", "lower_limit_price"))
    )

    ts_warning: str | None = None
    if ts is None and any(
        value is not None
        for value in (
            bid_px_1,
            bid_vol_1,
            ask_px_1,
            ask_vol_1,
            last_px,
            last_vol,
        )
    ):
        ts = _utcnow_millis()
        ts_warning = (
            "gm snapshot missing observation_ts; fallback to bridge receive time"
        )

    missing_fields: list[str] = []
    if ts is None:
        missing_fields.append("ts")
    if bid_px_1 is None:
        missing_fields.append("bid_px_1")
    if bid_vol_1 is None:
        missing_fields.append("bid_vol_1")
    if ask_px_1 is None:
        missing_fields.append("ask_px_1")
    if ask_vol_1 is None:
        missing_fields.append("ask_vol_1")
    if last_px is None:
        missing_fields.append("last_px")
    if last_vol is None:
        missing_fields.append("last_vol")

    if missing_fields:
        raise RuntimeError(
            f"gm quote snapshot missing usable fields: {', '.join(missing_fields)}"
        )

    return _build_flat_quote_snapshot_result(
        status="validated",
        warning=ts_warning,
        source="gm.api",
        symbol=symbol,
        ts=ts,
        bid_px_1=bid_px_1,
        bid_vol_1=bid_vol_1,
        ask_px_1=ask_px_1,
        ask_vol_1=ask_vol_1,
        last_px=last_px,
        last_vol=last_vol,
        open_px=open_px,
        high_px=high_px,
        low_px=low_px,
        prev_close_px=prev_close_px,
        total_volume=total_volume,
        total_amount=total_amount,
        upper_limit_px=upper_limit_px,
        lower_limit_px=lower_limit_px,
    )


def _resolve_submit_price(
    *,
    token: str,
    config: BridgeRuntimeConfig,
    symbol: str,
    order_side: str,
    requested_price: float | None,
) -> dict[str, Any]:
    warning_message = None
    if config.terminal_enabled:
        quote_validation_status = "skipped"
        quote_source = "gm.api"
        quote_context = _build_quote_unavailable_result(
            config=config,
            status="skipped",
            warning="行情校验未启用，按原始交易链路继续下单。",
            source="disabled",
        )["quote_context"]
        try:
            quote_context = _fetch_quote_context(token, symbol, config)
            quote_validation_status = "validated"
            quote_source = "gm.api"
        except Exception as exc:
            warning_message = str(exc)
            quote_validation_status = (
                "warning_only"
                if config.allow_submit_without_quote_validation
                else "failed"
            )
            quote_source = "gm.api_unavailable"
            quote_context = _build_quote_unavailable_result(
                config=config,
                status=quote_validation_status,
                warning=warning_message,
                source=quote_source,
            )["quote_context"]
            if not config.allow_submit_without_quote_validation:
                raise HTTPException(
                    status_code=502,
                    detail=f"gm quote validation failed: {warning_message}",
                )
    else:
        warning_message = "terminal quote validation is disabled"
        quote_validation_status = (
            "warning_only" if config.allow_submit_without_quote_validation else "failed"
        )
        quote_source = "gm.api_unavailable"
        quote_context = _build_quote_unavailable_result(
            config=config,
            status=quote_validation_status,
            warning=warning_message,
            source=quote_source,
        )["quote_context"]
        if not config.allow_submit_without_quote_validation:
            raise HTTPException(
                status_code=502,
                detail=f"gm quote validation failed: {warning_message}",
            )

    bid_price = _coerce_optional_float(quote_context.get("best_bid_price"))
    ask_price = _coerce_optional_float(quote_context.get("best_ask_price"))
    last_price = _coerce_optional_float(quote_context.get("last_price"))
    upper_limit = _coerce_optional_float(quote_context.get("upper_limit_price"))
    lower_limit = _coerce_optional_float(quote_context.get("lower_limit_price"))

    side = order_side.upper()
    preferred_price = ask_price if side == "BUY" else bid_price
    preferred_source = "best_ask" if side == "BUY" else "best_bid"
    if preferred_price is None or preferred_price <= 0:
        preferred_price = last_price
        preferred_source = "last_price"

    adjusted = False
    adjust_reason = None
    final_price = requested_price

    if final_price is None or final_price <= 0:
        final_price = preferred_price
        adjusted = True
        adjust_reason = "missing_or_non_positive_limit_price"

    if (
        final_price is not None
        and lower_limit is not None
        and lower_limit > 0
        and final_price < lower_limit
    ):
        final_price = (
            preferred_price
            if preferred_price is not None and preferred_price >= lower_limit
            else lower_limit
        )
        adjusted = True
        adjust_reason = "below_lower_limit"

    if (
        final_price is not None
        and upper_limit is not None
        and upper_limit > 0
        and final_price > upper_limit
    ):
        final_price = (
            preferred_price
            if preferred_price is not None and preferred_price <= upper_limit
            else upper_limit
        )
        adjusted = True
        adjust_reason = "above_upper_limit"

    if final_price is None or final_price <= 0:
        raise HTTPException(
            status_code=502,
            detail=(
                f"无法为 {symbol} 生成合法委托价；requested_price={requested_price}, "
                f"best_bid={bid_price}, best_ask={ask_price}, last_price={last_price}, "
                f"lower_limit={lower_limit}, upper_limit={upper_limit}"
            ),
        )

    normalized_price = _normalize_order_price_precision(symbol, final_price)
    if requested_price is not None and normalized_price != requested_price:
        adjusted = True
        if adjust_reason is None:
            adjust_reason = "normalized_to_exchange_tick"

    return {
        "quote_validation_status": quote_validation_status,
        "quote_warning": warning_message,
        "quote_source": quote_source,
        "quote_context": quote_context,
        "limit_price": normalized_price,
        "requested_limit_price": requested_price,
        "last_price": last_price,
        "best_bid_price": bid_price,
        "best_ask_price": ask_price,
        "upper_limit_price": upper_limit,
        "lower_limit_price": lower_limit,
        "price_adjusted": adjusted,
        "adjust_reason": adjust_reason,
        "adjust_reference": preferred_source,
    }


def _extract_provider_order_id(payload: dict[str, Any]) -> str | None:
    for key in (
        "cl_ord_id",
        "order_id",
        "ord_no",
        "client_order_id",
        "provider_order_id",
    ):
        value = payload.get(key)
        if value is not None:
            text = str(value).strip()
            if text:
                return text
    return None


def _find_order_row_by_provider_order_id(
    order_rows: list[dict[str, Any]], provider_order_id: str | None
) -> dict[str, Any] | None:
    if not provider_order_id:
        return None
    for order_row in order_rows:
        if _extract_provider_order_id(order_row) == provider_order_id:
            return order_row
    return None


def _load_order_rows(api: dict[str, Any], account_id: str) -> list[dict[str, Any]]:
    rows = _call_optional_api_rows(
        api.get("get_orders"),
        [
            ((), {}),
            ((account_id,), {}),
            ((), {"account": api.get("account")}),
            ((api.get("account"),), {}),
            ((), {"account_id": account_id}),
        ],
        api_name="get_orders",
        account_id=account_id,
    )
    if rows:
        return rows
    return _call_optional_api_rows(
        api.get("get_unfinished_orders"),
        [
            ((), {}),
            ((account_id,), {}),
            ((), {"account": api.get("account")}),
            ((api.get("account"),), {}),
            ((), {"account_id": account_id}),
        ],
        api_name="get_unfinished_orders",
        account_id=account_id,
    )


def _load_execution_report_rows(
    api: dict[str, Any], account_id: str
) -> list[dict[str, Any]]:
    return _call_optional_api_rows(
        api.get("get_execution_reports"),
        [
            ((), {}),
            ((account_id,), {}),
            ((), {"account": api.get("account")}),
            ((api.get("account"),), {}),
            ((), {"account_id": account_id}),
        ],
        api_name="get_execution_reports",
        account_id=account_id,
    )


def _build_order_query_note(
    order: dict[str, Any], execution_reports: list[dict[str, Any]]
) -> str | None:
    reject_detail = str(order.get("ord_rej_reason_detail") or "").strip()
    if reject_detail:
        return reject_detail
    if execution_reports:
        latest_report = execution_reports[-1]
        exec_type = str(latest_report.get("exec_type") or "").strip()
        volume = latest_report.get("volume")
        price = _coerce_optional_float(latest_report.get("price"))
        if exec_type and volume is not None and price is not None:
            return f"已收到执行回报：exec_type={exec_type}，volume={volume}，price={price}。"
        if exec_type:
            return f"已收到执行回报：exec_type={exec_type}。"
    return None


def _build_order_query_item(
    order: dict[str, Any], execution_reports: list[dict[str, Any]]
) -> dict[str, Any]:
    provider_order_id = _extract_provider_order_id(order)
    filled_quantity = order.get("filled_volume") or order.get("filled_quantity") or 0
    if not filled_quantity and execution_reports:
        filled_quantity = sum(
            int(item.get("volume") or 0) for item in execution_reports
        )
    avg_fill_price = order.get("filled_vwap") or order.get("avg_fill_price")
    if avg_fill_price is None and execution_reports:
        avg_fill_price = execution_reports[-1].get("price")
    return {
        "provider_order_id": provider_order_id,
        "symbol": order.get("symbol"),
        "order_side": order.get("side") or order.get("order_side"),
        "order_type": order.get("order_type") or order.get("ord_type"),
        "requested_quantity": order.get("volume")
        or order.get("requested_quantity")
        or 0,
        "limit_price": order.get("price") or order.get("limit_price"),
        "order_status": order.get("status") or order.get("order_status") or "submitted",
        "filled_quantity": filled_quantity,
        "avg_fill_price": avg_fill_price,
        "ord_rej_reason": order.get("ord_rej_reason"),
        "ord_rej_reason_detail": order.get("ord_rej_reason_detail"),
        "execution_reports": execution_reports,
        "realized_fee_coverage": order.get("realized_fee_coverage"),
        "realized_pnl_fee_total": order.get("realized_pnl_fee_total"),
        "note": _build_order_query_note(order, execution_reports),
        "raw_order": order,
    }


def _build_submit_order_response(
    *,
    payload: OrderRequest,
    provider_order_id: str,
    order: dict[str, Any],
    price_context: dict[str, Any],
    config_error: str | None,
    account: dict[str, Any] | None,
    idempotent_replay: bool = False,
) -> dict[str, Any]:
    message = "gmtrade bridge 委托已受理。"
    if idempotent_replay:
        message = "gmtrade bridge 返回已存在的幂等委托。"
    elif config_error:
        message = f"gmtrade bridge 委托已受理，但桥接配置异常：{config_error}"
    elif price_context["quote_validation_status"] != "validated":
        message = "gmtrade bridge 委托已受理，但本次未完成合法价校验，已按 warning-only 策略继续下单。"
    elif price_context["price_adjusted"] and price_context["adjust_reason"] in {
        "below_lower_limit",
        "above_upper_limit",
    }:
        message = "gmtrade bridge 委托已受理，委托价已自动收口到合法范围。"
    elif price_context["price_adjusted"]:
        message = "gmtrade bridge 委托已受理，委托价已做交易所精度规范化。"

    response = {
        "provider_order_id": provider_order_id,
        "client_order_id": payload.client_order_id,
        "idempotent_replay": idempotent_replay,
        "order_side": payload.order_side,
        "order_type": payload.order_type,
        "requested_quantity": order.get("volume")
        or order.get("requested_quantity")
        or payload.requested_quantity,
        "limit_price": order.get("price") or price_context["limit_price"],
        "requested_limit_price": price_context["requested_limit_price"],
        "quote_validation_status": price_context["quote_validation_status"],
        "quote_warning": price_context["quote_warning"] or config_error,
        "quote_source": price_context["quote_source"],
        "quote_context": price_context["quote_context"],
        "price_adjusted": price_context["price_adjusted"],
        "adjust_reason": price_context["adjust_reason"],
        "adjust_reference": price_context["adjust_reference"],
        "last_price": price_context["last_price"],
        "best_bid_price": price_context["best_bid_price"],
        "best_ask_price": price_context["best_ask_price"],
        "upper_limit_price": price_context["upper_limit_price"],
        "lower_limit_price": price_context["lower_limit_price"],
        "order_status": order.get("status") or order.get("order_status") or "submitted",
        "filled_quantity": order.get("filled_volume")
        or order.get("filled_quantity")
        or 0,
        "avg_fill_price": order.get("filled_vwap") or order.get("avg_fill_price"),
        "realized_fee_coverage": order.get("realized_fee_coverage"),
        "realized_pnl_fee_total": order.get("realized_pnl_fee_total"),
        "message": message,
    }
    if account is not None:
        response["account"] = {
            **account,
            "note": "gmtrade bridge 已返回下单后账户快照。",
        }
    return response


def _build_submit_order_replay_from_record(
    *,
    payload: OrderRequest,
    record: dict[str, Any],
    order: dict[str, Any] | None = None,
) -> dict[str, Any]:
    price_context = record.get("price_context")
    if not isinstance(price_context, dict):
        price_context = {}
    provider_order_id = str(record.get("provider_order_id") or "").strip()
    order = order or {}
    return {
        "provider_order_id": provider_order_id,
        "client_order_id": payload.client_order_id,
        "idempotent_replay": True,
        "order_side": payload.order_side,
        "order_type": payload.order_type,
        "requested_quantity": order.get("volume")
        or order.get("requested_quantity")
        or record.get("requested_quantity")
        or payload.requested_quantity,
        "limit_price": order.get("price")
        or price_context.get("limit_price")
        or record.get("limit_price"),
        "requested_limit_price": price_context.get("requested_limit_price"),
        "quote_validation_status": price_context.get("quote_validation_status"),
        "quote_warning": price_context.get("quote_warning")
        or record.get("config_error"),
        "quote_source": price_context.get("quote_source"),
        "quote_context": price_context.get("quote_context"),
        "price_adjusted": price_context.get("price_adjusted"),
        "adjust_reason": price_context.get("adjust_reason"),
        "adjust_reference": price_context.get("adjust_reference"),
        "last_price": price_context.get("last_price"),
        "best_bid_price": price_context.get("best_bid_price"),
        "best_ask_price": price_context.get("best_ask_price"),
        "upper_limit_price": price_context.get("upper_limit_price"),
        "lower_limit_price": price_context.get("lower_limit_price"),
        "order_status": order.get("status")
        or order.get("order_status")
        or "submission_unknown",
        "filled_quantity": order.get("filled_volume")
        or order.get("filled_quantity")
        or 0,
        "avg_fill_price": order.get("filled_vwap") or order.get("avg_fill_price"),
        "message": "gmtrade bridge 返回已存在的幂等委托。",
    }


def _return_idempotent_order_if_exists(
    *,
    api: dict[str, Any],
    account_id: str,
    payload: OrderRequest,
    record: dict[str, Any],
) -> dict[str, Any]:
    provider_order_id = str(record.get("provider_order_id") or "").strip()
    order = None
    if provider_order_id:
        order = _find_order_row_by_provider_order_id(
            _load_order_rows(api, account_id), provider_order_id
        )
    return _ensure_json_serializable(
        _build_submit_order_replay_from_record(
            payload=payload,
            record=record,
            order=order,
        ),
        context="/orders",
    )


def _build_synthetic_order_query_item_from_record(
    record: dict[str, Any], client_order_id: str | None = None
) -> dict[str, Any]:
    price_context = record.get("price_context")
    if not isinstance(price_context, dict):
        price_context = {}
    return {
        "provider_order_id": str(record.get("provider_order_id") or "").strip(),
        "client_order_id": client_order_id or record.get("client_order_id"),
        "symbol": record.get("symbol"),
        "order_side": record.get("order_side"),
        "requested_quantity": record.get("requested_quantity"),
        "limit_price": record.get("limit_price") or price_context.get("limit_price"),
        "order_status": "submission_unknown",
        "filled_quantity": 0,
        "avg_fill_price": None,
        "note": "bridge 幂等记录存在，但当前订单列表暂未返回该委托。",
        "raw_order": {},
    }


def _extract_token(authorization: str | None) -> str:
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing Authorization header")
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=401, detail="Invalid Authorization header format"
        )
    return parts[1]


def _fetch_account_snapshot(
    session_payload: dict[str, Any], account_id: str
) -> dict[str, Any]:
    api = session_payload["api"]
    session_key = str(session_payload.get("session_key") or "")
    last_cash = None
    last_positions = []

    for attempt in range(_ACCOUNT_SYNC_WAIT_SECONDS + 1):
        with _GMTRADE_CALL_LOCK:
            start = time.monotonic()
            try:
                last_cash = api["get_cash"](account_id)
            except Exception as exc:
                _log_sdk_failure(
                    "get_cash",
                    account_id,
                    exc,
                    elapsed_ms=round((time.monotonic() - start) * 1000),
                )
                raise HTTPException(
                    status_code=502,
                    detail=f"gmtrade get_cash failed for {account_id}: {type(exc).__name__}: {exc}",
                ) from exc
            try:
                start = time.monotonic()
                last_positions = api["get_positions"](account_id) or []
            except Exception as exc:
                _log_sdk_failure(
                    "get_positions",
                    account_id,
                    exc,
                    elapsed_ms=round((time.monotonic() - start) * 1000),
                )
                raise HTTPException(
                    status_code=502,
                    detail=f"gmtrade get_positions failed for {account_id}: {type(exc).__name__}: {exc}",
                ) from exc

        if last_cash is not None:
            break
        if attempt < _ACCOUNT_SYNC_WAIT_SECONDS:
            time.sleep(_ACCOUNT_SYNC_POLL_INTERVAL_SECONDS)

    if last_cash is None:
        detail = (
            f"gmtrade account {account_id} cash data not ready after "
            f"{_ACCOUNT_SYNC_WAIT_SECONDS}s; SDK returned cash=None. "
            "If the SDK log also shows error code=1001, the local 掘金终端服务 is not reachable by gmtrade."
        )
        logger.error(
            "gmtrade account snapshot failed account_id=%s reason=cash_none attempts=%s "
            "last_positions_count=%s env=%s",
            account_id,
            _ACCOUNT_SYNC_WAIT_SECONDS + 1,
            len(last_positions) if isinstance(last_positions, list) else "unknown",
            _gmtrade_environment_summary(),
        )
        if session_key:
            _mark_session_error(session_key, detail)
        raise HTTPException(status_code=502, detail=detail)

    cash = _as_plain_object(last_cash)
    positions = [_as_plain_object(item) for item in last_positions]

    market_value = _coerce_float(
        cash.get("market_value"),
        cash.get("sec_value", 0.0),
    )
    total_equity = _coerce_float(
        cash.get("nav"),
        cash.get("total_asset", cash.get("asset", cash.get("cash", 0.0))),
    )
    available_cash = _coerce_float(
        cash.get("available"),
        cash.get("available_cash", cash.get("cash", 0.0)),
    )
    account_cash = _coerce_float(cash.get("cash"), available_cash)
    snapshot = {
        "account_id": account_id,
        "cash": account_cash,
        "available_cash": available_cash,
        "market_value": market_value,
        "total_equity": total_equity,
        "position_count": len(positions),
        "positions": positions,
    }
    if session_key:
        _update_session_snapshot(session_key, snapshot)
    return snapshot


def _fetch_account_snapshot_with_relogin(token: str, account_id: str) -> dict[str, Any]:
    last_exc: HTTPException | None = None
    for attempt in range(2):
        session_payload = _get_gmtrade_api(
            token,
            account_id,
            force_refresh=attempt > 0,
        )
        try:
            return _fetch_account_snapshot(session_payload, account_id)
        except HTTPException as exc:
            last_exc = exc
            if exc.status_code not in (401, 502) or attempt > 0:
                raise
            session_key = str(session_payload.get("session_key") or "")
            if session_key:
                _mark_session_error(session_key, str(exc.detail))
            continue
    if last_exc is not None:
        raise last_exc
    raise HTTPException(
        status_code=502, detail=f"gmtrade account sync failed for {account_id}"
    )


def _ensure_json_serializable(
    payload: dict[str, Any], *, context: str
) -> dict[str, Any]:
    try:
        json.dumps(payload)
    except TypeError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"{context} returned non-JSON-serializable payload: {exc}",
        ) from exc
    return payload


def _execute_readonly_query_with_http_mapping(
    *,
    token: str,
    function: str,
    params: dict[str, Any] | None,
    config: BridgeRuntimeConfig,
) -> dict[str, Any]:
    from gmtrade_bridge.query_executor import execute_query

    try:
        return execute_query(
            token=token,
            function=function,
            params=params,
            serv_addr=config.serv_addr,
            terminal_mode=config.terminal_mode,
        )
    except Exception as exc:
        message = str(exc)
        detail = (
            f"function={function}, serv_addr={config.serv_addr}, "
            f"terminal_mode={config.terminal_mode}, message={message}"
        )
        if "无法连接到终端服务" in message:
            raise HTTPException(status_code=502, detail=detail) from exc
        if "无权限" in message:
            raise HTTPException(status_code=403, detail=detail) from exc
        if "不支持的服务" in message:
            raise HTTPException(status_code=501, detail=detail) from exc
        raise HTTPException(status_code=502, detail=detail) from exc


def _execute_readonly_query_route(
    *,
    authorization: str | None,
    function: str,
    params: dict[str, Any] | None,
    route: str,
) -> dict[str, Any]:
    request_token = _extract_token(authorization)
    config, config_error = _load_bridge_runtime_config()
    if config_error:
        raise HTTPException(status_code=503, detail=config_error)
    if _using_gm_api_agent(config):
        _validate_bridge_auth_token(request_token, config)
    return _ensure_json_serializable(
        _execute_readonly_query_with_http_mapping(
            token=_resolve_quote_token(request_token, config),
            function=function,
            params=params,
            config=config,
        ),
        context=route,
    )


def _parse_yyyymmdd(value: str, *, name: str) -> datetime:
    text = str(value or "").strip().replace("-", "")
    if len(text) != 8 or not text.isdigit():
        raise HTTPException(status_code=400, detail=f"{name} must be YYYYMMDD")
    try:
        return datetime.strptime(text, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"{name} must be YYYYMMDD") from exc


def _stockdb_socket_available(timeout_seconds: float | None = None) -> bool:
    timeout = _STOCKDB_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    try:
        with socket.create_connection((_STOCKDB_HOST, _STOCKDB_PORT), timeout=timeout):
            return True
    except OSError:
        return False


def _stockdb_cst_today() -> date:
    return datetime.now(timezone(timedelta(hours=8))).date()


def _stockdb_weekday_lag(asof_date: date | None) -> int | None:
    if asof_date is None:
        return None
    today = _stockdb_cst_today()
    if asof_date > today:
        return 0
    lag = 0
    cursor = asof_date
    while cursor < today:
        cursor += timedelta(days=1)
        if cursor.weekday() < 5:
            lag += 1
    return lag


def _stockdb_freshness_status(*, available: bool, trade_day_lag: int | None) -> str:
    if not available:
        return "unavailable"
    if trade_day_lag is None:
        return "unknown"
    if trade_day_lag <= 1:
        return "fresh"
    if trade_day_lag <= 2:
        return "acceptable"
    return "stale"


def _stockdb_health_payload(
    *,
    available: bool | None = None,
    detail: bool = False,
) -> dict[str, Any]:
    cache_hit = False
    if available is None:
        now = time.monotonic()
        with _STOCKDB_HEALTH_LOCK:
            checked_at = float(_STOCKDB_HEALTH_CACHE.get("checked_at") or 0.0)
            if now - checked_at <= _STOCKDB_HEALTH_TTL_SECONDS:
                is_available = bool(_STOCKDB_HEALTH_CACHE.get("available"))
                cache_hit = True
            else:
                is_available = _stockdb_socket_available(timeout_seconds=0.2)
                _STOCKDB_HEALTH_CACHE.update(
                    {"checked_at": now, "available": is_available}
                )
    else:
        is_available = available
    payload: dict[str, Any] = {
        "available": is_available,
        "host": _STOCKDB_HOST,
        "port": _STOCKDB_PORT,
    }
    if not detail:
        return payload

    now_mono = time.monotonic()
    with _STOCKDB_FRESHNESS_LOCK:
        freshness_checked_at = float(_STOCKDB_FRESHNESS_CACHE.get("checked_at") or 0.0)
        cached_payload = _STOCKDB_FRESHNESS_CACHE.get("payload")
        if (
            is_available
            and cached_payload is not None
            and now_mono - freshness_checked_at <= _STOCKDB_FRESHNESS_TTL_SECONDS
        ):
            merged = dict(cached_payload)
            merged["available"] = is_available
            merged["socket_cache_hit"] = cache_hit
            merged["freshness_cache_hit"] = True
            return merged

    data_asof_date: str | None = None
    probe_results: list[dict[str, Any]] = []
    if is_available:
        end_dt = _stockdb_cst_today()
        start_dt = end_dt - timedelta(days=14)
        # 与真实日线同一单票超时；串行锁排队也占用探针预算，给客户端返回留余量。
        probe_deadline = now_mono + 25.0
        asof_candidates: list[str] = []
        for probe in _STOCKDB_PROBE_SYMBOLS:
            symbol_6 = _normalize_stockdb_symbol(probe)
            item: dict[str, Any] = {"symbol": symbol_6, "status": "error"}
            started = time.monotonic()
            if started >= probe_deadline:
                probe_results.append({"symbol": symbol_6, "status": "not_started"})
                continue
            try:
                rows = _stockdb_daily_rows(
                    symbol_6,
                    start_dt.strftime("%Y%m%d"),
                    end_dt.strftime("%Y%m%d"),
                    require_available=False,
                    timeout_seconds=_STOCKDB_TIMEOUT_SECONDS,
                    probe_deadline=probe_deadline,
                )
                if not rows:
                    item["status"] = "missing"
                elif any(
                    _normalize_stockdb_symbol(row[key]) != symbol_6
                    for row in rows
                    for key in ("code", "symbol")
                    if key in row
                ):
                    item["status"] = "wrong_symbol"
                else:
                    dates = [
                        _parse_yyyymmdd(
                            row.get("date") or row.get("trade_date"), name="date"
                        ).date()
                        for row in rows
                    ]
                    if min(dates) < start_dt or max(dates) > end_dt:
                        item["status"] = "invalid_date"
                    else:
                        latest_date = max(dates).strftime("%Y%m%d")
                        item.update(status="ok", data_asof_date=latest_date)
                        asof_candidates.append(latest_date)
            except Exception as exc:
                cause = exc.__cause__ or exc
                if isinstance(getattr(cause, "reason", cause), TimeoutError):
                    item["status"] = "timeout"
                elif isinstance(exc, HTTPException) and exc.status_code == 400:
                    item["status"] = "invalid_date"
                item["error"] = str(exc)
            item["seconds"] = round(time.monotonic() - started, 3)
            probe_results.append(item)
        if asof_candidates:
            data_asof_date = max(asof_candidates)

    asof_date_obj: date | None = None
    if data_asof_date and len(data_asof_date) == 8 and data_asof_date.isdigit():
        try:
            asof_date_obj = datetime.strptime(data_asof_date, "%Y%m%d").date()
        except ValueError:
            asof_date_obj = None
    trade_day_lag = _stockdb_weekday_lag(asof_date_obj)
    freshness_status = _stockdb_freshness_status(
        available=is_available, trade_day_lag=trade_day_lag
    )
    checked_at_iso = datetime.now(timezone(timedelta(hours=8))).isoformat()
    # `available` 只代表 TCP 端口可达；2026-09-16 事故中端口通、数据面全挂时它仍为
    # true。这里把探针结果显式拆成 data_probe_ok，供监控区分「端口通」与「数据可用」。
    data_probe_ok = bool(probe_results) and all(
        str(item.get("status")) == "ok" for item in probe_results
    )
    data_probe_error_count = sum(
        1 for item in probe_results if str(item.get("status")) != "ok"
    )
    detail_payload = {
        **payload,
        "data_asof_date": data_asof_date,
        "trade_day_lag": trade_day_lag,
        "freshness_status": freshness_status,
        "data_probe_ok": data_probe_ok,
        "data_probe_error_count": data_probe_error_count,
        "probe_timeout_seconds": _STOCKDB_TIMEOUT_SECONDS,
        "data_probe_note": (
            "available 仅表示端口可达；data_probe_ok 要求所有近期日线探针均返回有效日期。"
            "部分失败时截至日仅代表成功样本，不能据此推断其他数据路由。"
        ),
        "probe_symbols": [item.get("symbol") for item in probe_results],
        "probe_results": probe_results,
        "checked_at": checked_at_iso,
        "socket_cache_hit": cache_hit,
        "freshness_cache_hit": False,
    }
    if is_available:
        with _STOCKDB_FRESHNESS_LOCK:
            _STOCKDB_FRESHNESS_CACHE.update(
                {"checked_at": now_mono, "payload": detail_payload}
            )
    return detail_payload


def _require_stockdb_available() -> None:
    if not _stockdb_socket_available():
        raise HTTPException(
            status_code=503, detail=_stockdb_health_payload(available=False)
        )


def _stockdb_decode_error_detail(
    raw: bytes, *, content_type: str, stage: str, error: Exception
) -> str:
    """构造带现场信息的 502 详情；不打印响应体全文，只留头部十六进制。"""
    return (
        f"stockdb {stage} decode failed: {error} "
        f"(content_type={content_type or 'unknown'}, bytes={len(raw)}, "
        f"head_hex={_stockdb_head_hex(raw)})"
    )


def _stockdb_parse_json(raw: bytes) -> Any:
    """按 JSON 解析；任何解码/语法问题都以异常抛出，由调用方选择兜底。"""
    text = raw.decode("utf-8-sig")
    return json.loads(text)


def _stockdb_parse_msgpack(raw: bytes) -> Any:
    return _stockdb_loads_msgpack(raw)


def _decode_stockdb_payload(raw: bytes, *, content_type: str) -> Any:
    """按 Content-Type 分派解析，另一种格式兜底重试一次。

    StockDB 实测：默认 `application/x-msgpack`，带 `json=1` 时
    `application/json; charset=utf-8`。上游历史上改过默认编码，所以这里不依赖
    单一格式，也不完全信任 Content-Type。
    """
    if not raw.strip():
        raise HTTPException(
            status_code=502,
            detail=(
                "stockdb returned empty payload "
                f"(content_type={content_type or 'unknown'})"
            ),
        )

    if "msgpack" in content_type.lower():
        parsers: tuple[tuple[str, Any], ...] = (
            ("msgpack", _stockdb_parse_msgpack),
            ("json", _stockdb_parse_json),
        )
    else:
        parsers = (
            ("json", _stockdb_parse_json),
            ("msgpack", _stockdb_parse_msgpack),
        )

    first_stage, _first_parser = parsers[0]
    first_error: Exception | None = None
    last_stage: str | None = None
    last_error: Exception | None = None
    for stage, parser in parsers:
        try:
            return parser(raw)
        except (StockDbCodecError, ValueError, UnicodeDecodeError) as exc:
            if first_error is None:
                first_error = exc
            last_stage, last_error = stage, exc
    detail = _stockdb_decode_error_detail(
        raw, content_type=content_type, stage=first_stage, error=first_error
    )
    if last_stage is not None and (last_stage, last_error) != (first_stage, first_error):
        detail += f" ; {last_stage} fallback also failed: {last_error}"
    raise HTTPException(status_code=502, detail=detail)


def _stockdb_get_payload(
    params: dict[str, str],
    *,
    require_available: bool = True,
    timeout_seconds: float | None = None,
    probe_deadline: float | None = None,
) -> Any:
    """请求 StockDB 并返回已解析的结构化载荷。

    固定附带 `json=1`：不依赖上游默认编码。返回体仍可能是 MessagePack
    （参数被忽略或上游改回默认），由 `_decode_stockdb_payload` 兜底。
    请求走显式禁用代理的 opener——见 `_stockdb_opener()`。
    """
    if require_available:
        _require_stockdb_available()
    query_params = dict(params)
    query_params.setdefault(_STOCKDB_JSON_PARAM, _STOCKDB_JSON_PARAM_VALUE)
    query = urllib.parse.urlencode(query_params)
    url = f"http://{_STOCKDB_HOST}:{_STOCKDB_PORT}/?{query}"
    timeout = _STOCKDB_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    try:
        wait_seconds = (
            -1
            if probe_deadline is None
            else max(0.0, probe_deadline - time.monotonic())
        )
        if not _STOCKDB_REQUEST_LOCK.acquire(timeout=wait_seconds):
            raise TimeoutError("stockdb probe lock timeout")
        try:
            if probe_deadline is not None:
                timeout = min(timeout, probe_deadline - time.monotonic())
                if timeout <= 0:
                    raise TimeoutError("stockdb probe deadline")
            request = urllib.request.Request(
                url,
                headers={
                    "Accept": "application/json, application/x-msgpack;q=0.9, */*;q=0.1"
                },
            )
            with _stockdb_opener().open(request, timeout=timeout) as response:
                raw = response.read()
                content_type = str(response.headers.get("Content-Type") or "")
        finally:
            _STOCKDB_REQUEST_LOCK.release()
    except urllib.error.HTTPError as exc:
        raise HTTPException(
            status_code=502, detail=f"stockdb http error: {exc.code} (url={url})"
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail=f"stockdb unavailable: {exc} (url={url})"
        ) from exc
    return _decode_stockdb_payload(raw, content_type=content_type)


def _extract_stockdb_rows(payload: Any, *, probe: bool = False) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        rows = [row for row in payload if isinstance(row, dict)]
        if probe and len(rows) != len(payload):
            raise ValueError("invalid stockdb probe row")
        return rows
    if isinstance(payload, dict):
        if probe and (payload.get("error") or payload.get("ok") is False):
            raise ValueError("stockdb probe returned an error")
        for key in ("items", "data", "rows", "values", "vals"):
            value = payload.get(key)
            if isinstance(value, list):
                return _extract_stockdb_rows(value, probe=probe)
            if isinstance(value, dict):
                nested = _extract_stockdb_rows(value, probe=probe)
                if nested or probe:
                    return nested
    if probe:
        raise ValueError("invalid stockdb probe payload")
    return []


def _normalize_stockdb_symbol(symbol: str) -> str:
    text = str(symbol or "").strip()
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) >= 6:
        return digits[-6:]
    return text[-6:]


def _stockdb_daily_rows(
    symbol: str,
    start_date: str,
    end_date: str,
    *,
    require_available: bool = True,
    timeout_seconds: float | None = None,
    probe_deadline: float | None = None,
) -> list[dict[str, Any]]:
    payload = _stockdb_get_payload(
        {
            "cmd": "vals",
            "t": "日k",
            "k1": f"key:{symbol}",
            "k2": f"fwd:{start_date},{end_date}",
        },
        require_available=require_available,
        timeout_seconds=timeout_seconds,
        probe_deadline=probe_deadline,
    )
    return _extract_stockdb_rows(payload, probe=probe_deadline is not None)


def _stockdb_minute_rows(
    symbol: str,
    start_ts: str,
    end_ts: str,
    *,
    require_available: bool = True,
    timeout_seconds: float | None = None,
) -> list[dict[str, Any]]:
    payload = _stockdb_get_payload(
        {
            "cmd": "vals",
            "t": "分钟k",
            "k1": f"key:{symbol}",
            "k2": f"fwd:{start_ts},{end_ts}",
        },
        require_available=require_available,
        timeout_seconds=timeout_seconds,
    )
    return _extract_stockdb_rows(payload)


def _stockdb_share_info_row(symbol_6: str, trade_date: str) -> dict[str, Any] | None:
    end_dt = _parse_yyyymmdd(trade_date, name="trade_date")
    rows = _stockdb_daily_rows(
        symbol_6,
        end_dt.strftime("%Y%m%d"),
        end_dt.strftime("%Y%m%d"),
        require_available=False,
        timeout_seconds=_STOCKDB_BATCH_ITEM_TIMEOUT_SECONDS,
    )
    if not rows:
        start_dt = end_dt - timedelta(days=31)
        rows = _stockdb_daily_rows(
            symbol_6,
            start_dt.strftime("%Y%m%d"),
            end_dt.strftime("%Y%m%d"),
            require_available=False,
            timeout_seconds=_STOCKDB_BATCH_ITEM_TIMEOUT_SECONDS,
        )
    if not rows:
        return None
    rows = sorted(
        rows, key=lambda row: str(row.get("date") or row.get("trade_date") or "")
    )
    row = rows[-1]
    return {
        "symbol": symbol_6,
        "trade_date": str(row.get("date") or row.get("trade_date") or trade_date),
        "total_share": row.get("total_share"),
        "float_share": row.get("float_share"),
        "total_mv": row.get("total_mv"),
        "float_mv": row.get("float_mv"),
        "pe_ttm": row.get("pe_ttm"),
        "pb": row.get("pb"),
        "is_st": row.get("is_st"),
        "pre_close": row.get("pre_close"),
        "source": "stockdb",
    }


def _stockdb_daily_bars_payload(
    symbol_6: str, start_date: str, end_date: str
) -> dict[str, Any]:
    rows = _stockdb_daily_rows(symbol_6, start_date, end_date)
    return {
        "source": "stockdb",
        "actual_adjust": "none",
        "symbol": symbol_6,
        "start_date": start_date,
        "end_date": end_date,
        "rows": len(rows),
        "items": rows,
    }


def _stockdb_minute_bars_payload(
    symbol_6: str, start_date: str, end_date: str
) -> dict[str, Any]:
    start_ts = start_date if len(start_date) >= 14 else f"{start_date[:8]}000000"
    end_ts = end_date if len(end_date) >= 14 else f"{end_date[:8]}235959"
    rows = _stockdb_minute_rows(symbol_6, start_ts, end_ts)
    data_asof = None
    if rows:
        latest = sorted(
            rows,
            key=lambda row: str(
                row.get("date") or row.get("time") or row.get("datetime") or ""
            ),
        )[-1]
        raw_asof = str(
            latest.get("date") or latest.get("time") or latest.get("datetime") or ""
        )
        digits = "".join(ch for ch in raw_asof if ch.isdigit())
        if len(digits) >= 8:
            data_asof = digits[:8]
    return {
        "source": "stockdb",
        "actual_adjust": "none",
        "frequency": "1m",
        "symbol": symbol_6,
        "start_date": start_date[:8],
        "end_date": end_date[:8],
        "start_ts": start_ts,
        "end_ts": end_ts,
        "rows": len(rows),
        "data_asof_date": data_asof,
        "items": rows,
        "lane": "experimental/shadow",
        "bar_time_semantics": "raw_stockdb_timestamp",
    }


def _extract_stockdb_pairs(payload: Any) -> list[tuple[str, Any]]:
    """解析 `["表:key1:key2", {...}]` 形态的 KV 返回体。

    `复权` / `板块*` 表与 `日k` 不同，返回的是 [key, value] 对而非扁平 dict。
    """
    pairs: list[tuple[str, Any]] = []
    if not isinstance(payload, list):
        return pairs
    for row in payload:
        if isinstance(row, (list, tuple)) and len(row) >= 2:
            pairs.append((str(row[0]), row[1]))
    return pairs


def _stockdb_heavy_guard(route: str, allow_trading_hours: bool) -> None:
    """重查询交易时段保护：避免长时间占住 stockdb 串行锁影响盘中链路。"""
    if allow_trading_hours or not _STOCKDB_HEAVY_TRADING_GUARD:
        return
    now = datetime.now(timezone(timedelta(hours=8)))
    if now.weekday() >= 5:
        return
    minutes = now.hour * 60 + now.minute
    if (9 * 60 + 15) <= minutes <= (15 * 60 + 2):
        raise HTTPException(
            status_code=409,
            detail=(
                f"{route} is blocked during trading hours "
                "(pass allow_trading_hours=true to override)"
            ),
        )


def _stockdb_cross_section_payload(
    trade_date: str, fields: tuple[str, ...]
) -> dict[str, Any]:
    """全市场单日截面；字段裁剪在 bridge 侧完成。"""
    started = time.monotonic()
    payload = _stockdb_get_payload(
        {
            "cmd": "vals",
            "t": "日k",
            "k1": (
                f"fwd:{_STOCKDB_CROSS_SECTION_CODE_START},"
                f"{_STOCKDB_CROSS_SECTION_CODE_END}"
            ),
            "k2": f"fwd:{trade_date},{trade_date}",
        },
        timeout_seconds=_STOCKDB_HEAVY_TIMEOUT_SECONDS,
    )
    rows = _extract_stockdb_rows(payload)
    items: list[dict[str, Any]] = []
    mismatched_date = 0
    for row in rows:
        row_date = str(row.get("date") or row.get("trade_date") or "").replace("-", "")[
            :8
        ]
        if row_date and row_date != trade_date:
            mismatched_date += 1
            continue
        items.append({key: row.get(key) for key in fields if key in row})
    return {
        "source": "stockdb",
        "actual_adjust": "none",
        "trade_date": trade_date,
        "rows": len(items),
        "raw_rows": len(rows),
        "mismatched_date_rows": mismatched_date,
        "fields": list(fields),
        "seconds": round(time.monotonic() - started, 3),
        "items": items,
    }


def _stockdb_adjust_factors_payload(symbol_6: str) -> dict[str, Any]:
    """复权因子事件列表；不在 bridge 做任何价格换算。

    上游 SDK 口径：hfq = raw * cum_current，qfq = raw / (cum_latest / cum_current)。
    """
    payload = _stockdb_get_payload(
        {
            "cmd": "get",
            "t": "复权",
            "k1": f"key:{symbol_6}",
            "k2": "fwd:19900101,29991231",
        }
    )
    items: list[dict[str, Any]] = []
    for key, value in _extract_stockdb_pairs(payload):
        if not isinstance(value, dict):
            continue
        parts = key.split(":")
        ex_date = parts[-1] if parts else ""
        digits = "".join(ch for ch in ex_date if ch.isdigit())[:8]
        if len(digits) != 8:
            continue
        items.append(
            {
                "date": digits,
                "cum": value.get("cum"),
                "mult": value.get("mult"),
                "div": value.get("div"),
                "give": value.get("give"),
                "trans": value.get("trans"),
            }
        )
    items.sort(key=lambda item: str(item.get("date")))
    return {
        "source": "stockdb",
        "symbol": symbol_6,
        "rows": len(items),
        "factor_semantics": "hfq=raw*cum_current; qfq=raw/(cum_latest/cum_current)",
        "items": items,
    }


def _stockdb_boards_payload() -> dict[str, Any]:
    """全量板块镜像（申万一/二/三级 + 概念，含成分列表）。"""
    started = time.monotonic()
    payload = _stockdb_get_payload(
        {"cmd": "get", "t": "板块*"},
        timeout_seconds=_STOCKDB_HEAVY_TIMEOUT_SECONDS,
    )
    items: list[dict[str, Any]] = []
    sources: dict[str, int] = {}
    categories: dict[str, int] = {}
    for key, value in _extract_stockdb_pairs(payload):
        if not isinstance(value, dict):
            continue
        symbols = value.get("symbols")
        if not isinstance(symbols, list):
            symbols = []
        normalized: list[str] = []
        for raw_symbol in symbols:
            symbol_6 = _normalize_stockdb_symbol(raw_symbol)
            if len(symbol_6) == 6 and symbol_6.isdigit():
                normalized.append(symbol_6)
        source = str(value.get("source") or "")
        category = str(value.get("category") or "")
        sources[source] = sources.get(source, 0) + 1
        categories[category] = categories.get(category, 0) + 1
        items.append(
            {
                "key": key,
                "code": value.get("code"),
                "name": value.get("name"),
                "source": source,
                "type": value.get("type"),
                "group": value.get("group"),
                "category": category,
                "symbol_count": len(normalized),
                "symbols": normalized,
            }
        )
    return {
        "source": "stockdb",
        "rows": len(items),
        "source_counts": sources,
        "category_counts": categories,
        "seconds": round(time.monotonic() - started, 3),
        "items": items,
    }


def _drop_none_values(params: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in params.items() if value is not None}


@app.get("/health")
def health():
    try:
        _import_gmtrade()
    except ImportError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"gmtrade SDK unavailable: {exc}",
        ) from exc
    config, config_error = _load_bridge_runtime_config()
    return {
        "status": "ok",
        "provider": "gmtrade_bridge",
        "message": "gmtrade HTTP bridge ready",
        "terminal": {
            **_build_terminal_config_summary(config),
            "config_error": config_error,
        },
        "stockdb": _stockdb_health_payload(),
    }


@app.get("/stockdb/health")
def stockdb_health(authorization: str | None = Header(None)):
    _extract_token(authorization)
    payload = _stockdb_health_payload(detail=True)
    if not payload["available"]:
        raise HTTPException(status_code=503, detail=payload)
    return payload


@app.get("/stockdb/daily-bars")
def stockdb_daily_bars(
    symbol: str = Query(...),
    start_date: str = Query(...),
    end_date: str = Query(...),
    authorization: str | None = Header(None),
):
    _extract_token(authorization)
    symbol_6 = _normalize_stockdb_symbol(symbol)
    if len(symbol_6) != 6 or not symbol_6.isdigit():
        raise HTTPException(status_code=400, detail="symbol must contain 6 digits")
    start_dt = _parse_yyyymmdd(start_date, name="start_date")
    end_dt = _parse_yyyymmdd(end_date, name="end_date")
    if start_dt > end_dt:
        raise HTTPException(status_code=400, detail="start_date must be <= end_date")
    return _stockdb_daily_bars_payload(
        symbol_6,
        start_dt.strftime("%Y%m%d"),
        end_dt.strftime("%Y%m%d"),
    )


@app.get("/stockdb/minute-bars")
def stockdb_minute_bars(
    symbol: str = Query(...),
    start_date: str = Query(...),
    end_date: str = Query(...),
    authorization: str | None = Header(None),
):
    """只读原始 1m 分钟线；首期 experimental/shadow，不做内存复权。"""
    _extract_token(authorization)
    symbol_6 = _normalize_stockdb_symbol(symbol)
    if len(symbol_6) != 6 or not symbol_6.isdigit():
        raise HTTPException(status_code=400, detail="symbol must contain 6 digits")
    start_raw = str(start_date or "").strip().replace("-", "")
    end_raw = str(end_date or "").strip().replace("-", "")
    start_digits = "".join(ch for ch in start_raw if ch.isdigit())
    end_digits = "".join(ch for ch in end_raw if ch.isdigit())
    if len(start_digits) < 8 or len(end_digits) < 8:
        raise HTTPException(
            status_code=400,
            detail="start_date/end_date must be YYYYMMDD or YYYYMMDDHHmmss",
        )
    start_day = start_digits[:8]
    end_day = end_digits[:8]
    start_dt = _parse_yyyymmdd(start_day, name="start_date")
    end_dt = _parse_yyyymmdd(end_day, name="end_date")
    if start_dt > end_dt:
        raise HTTPException(status_code=400, detail="start_date must be <= end_date")
    start_ts = start_digits if len(start_digits) >= 14 else start_day
    end_ts = end_digits if len(end_digits) >= 14 else end_day
    return _stockdb_minute_bars_payload(symbol_6, start_ts, end_ts)


@app.get("/stockdb/share-info")
def stockdb_share_info(
    symbol: str = Query(...),
    trade_date: str = Query(...),
    authorization: str | None = Header(None),
):
    _extract_token(authorization)
    symbol_6 = _normalize_stockdb_symbol(symbol)
    if len(symbol_6) != 6 or not symbol_6.isdigit():
        raise HTTPException(status_code=400, detail="symbol must contain 6 digits")
    _parse_yyyymmdd(trade_date, name="trade_date")
    _require_stockdb_available()
    row = _stockdb_share_info_row(symbol_6, trade_date)
    if not row:
        raise HTTPException(status_code=404, detail="stockdb share info missing")
    return row


def _serialize_stockdb_batch(func):
    @functools.wraps(func)
    def _wrapped(*args, **kwargs):
        if not _STOCKDB_BATCH_LOCK.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="stockdb batch request is busy")
        try:
            return func(*args, **kwargs)
        finally:
            _STOCKDB_BATCH_LOCK.release()

    return _wrapped


@app.post("/stockdb/share-info/batch")
@_serialize_stockdb_batch
def stockdb_share_info_batch(
    body: StockDBShareInfoBatchRequest,
    authorization: str | None = Header(None),
):
    _extract_token(authorization)
    trade_date = str(body.trade_date or "").strip()
    _parse_yyyymmdd(trade_date, name="trade_date")
    raw_symbols = body.symbols or []
    if not raw_symbols:
        raise HTTPException(status_code=400, detail="symbols must not be empty")
    if len(raw_symbols) > _STOCKDB_BATCH_MAX_SYMBOLS:
        raise HTTPException(
            status_code=400,
            detail=f"symbols exceeds max {_STOCKDB_BATCH_MAX_SYMBOLS}",
        )

    symbols: list[str] = []
    seen: set[str] = set()
    for symbol in raw_symbols:
        symbol_6 = _normalize_stockdb_symbol(symbol)
        if len(symbol_6) != 6 or not symbol_6.isdigit():
            continue
        if symbol_6 in seen:
            continue
        seen.add(symbol_6)
        symbols.append(symbol_6)
    if not symbols:
        raise HTTPException(status_code=400, detail="no valid 6-digit symbols")

    _require_stockdb_available()
    started = time.monotonic()
    deadline = started + _STOCKDB_BATCH_TOTAL_TIMEOUT_SECONDS
    items: dict[str, dict[str, Any]] = {}
    hit = 0
    missing = 0
    error = 0
    timed_out = False
    max_workers = max(1, min(_STOCKDB_BATCH_MAX_WORKERS, len(symbols)))

    def _fetch_one(symbol_6: str) -> tuple[str, dict[str, Any]]:
        try:
            row = _stockdb_share_info_row(symbol_6, trade_date)
            if row is None:
                return symbol_6, {"symbol": symbol_6, "status": "missing"}
            return symbol_6, {"status": "ok", **row}
        except Exception as exc:
            return symbol_6, {
                "symbol": symbol_6,
                "status": "error",
                "error": str(exc),
            }

    # 不使用 with+wait=True：超时后立即返回并 cancel，避免晚于 q-hunter 客户端超时。
    executor = ThreadPoolExecutor(max_workers=max_workers)
    future_map: dict[Any, str] = {
        executor.submit(_fetch_one, symbol_6): symbol_6 for symbol_6 in symbols
    }
    try:
        pending = set(future_map.keys())
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            done, pending = wait(
                pending, timeout=remaining, return_when=FIRST_COMPLETED
            )
            if not done and remaining > 0 and pending:
                # wait 超时
                timed_out = True
                break
            for future in done:
                symbol_6 = future_map[future]
                try:
                    item_timeout = min(
                        _STOCKDB_BATCH_ITEM_TIMEOUT_SECONDS,
                        max(0.05, deadline - time.monotonic()),
                    )
                    _, item = future.result(timeout=item_timeout)
                except Exception as exc:
                    item = {
                        "symbol": symbol_6,
                        "status": "error",
                        "error": str(exc),
                    }
                status = str(item.get("status") or "error")
                if status == "ok":
                    hit += 1
                elif status == "missing":
                    missing += 1
                else:
                    error += 1
                items[symbol_6] = item
    finally:
        for future, symbol_6 in future_map.items():
            if symbol_6 in items:
                continue
            future.cancel()
            items[symbol_6] = {
                "symbol": symbol_6,
                "status": "error",
                "error": "batch total timeout" if timed_out else "not completed",
            }
            error += 1
        try:
            executor.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            executor.shutdown(wait=False)

    seconds = round(time.monotonic() - started, 3)
    return {
        "source": "stockdb",
        "trade_date": trade_date,
        "requested": len(symbols),
        "hit": hit,
        "missing": missing,
        "error": error,
        "seconds": seconds,
        "max_workers": max_workers,
        "timed_out": timed_out,
        "timeout_budget_seconds": _STOCKDB_BATCH_TOTAL_TIMEOUT_SECONDS,
        "items": items,
    }


@app.get("/stockdb/daily-cross-section")
@_serialize_stockdb_batch
def stockdb_daily_cross_section(
    trade_date: str = Query(...),
    fields: str | None = Query(None),
    allow_trading_hours: bool = Query(False),
    authorization: str | None = Header(None),
):
    """全市场单日截面（只读）；实测约 7500 行 / 14s，默认仅盘后可用。"""
    _extract_token(authorization)
    parsed = _parse_yyyymmdd(trade_date, name="trade_date")
    _stockdb_heavy_guard("/stockdb/daily-cross-section", allow_trading_hours)
    if fields:
        requested = tuple(
            item.strip() for item in str(fields).split(",") if item.strip()
        )
        if not requested:
            raise HTTPException(status_code=400, detail="fields must not be empty")
        selected = requested
    else:
        selected = _STOCKDB_CROSS_SECTION_DEFAULT_FIELDS
    _require_stockdb_available()
    return _stockdb_cross_section_payload(parsed.strftime("%Y%m%d"), selected)


@app.get("/stockdb/adjust-factors")
def stockdb_adjust_factors(
    symbol: str = Query(...),
    authorization: str | None = Header(None),
):
    """复权因子表（只读）；bridge 不做价格换算，由 q-hunter 侧生成 hfq。"""
    _extract_token(authorization)
    symbol_6 = _normalize_stockdb_symbol(symbol)
    if len(symbol_6) != 6 or not symbol_6.isdigit():
        raise HTTPException(status_code=400, detail="symbol must contain 6 digits")
    _require_stockdb_available()
    return _stockdb_adjust_factors_payload(symbol_6)


@app.get("/stockdb/boards")
def stockdb_boards(authorization: str | None = Header(None)):
    """板块镜像（只读）；实测 1337 板块 / 1MB / 约 35ms，无需交易时段护栏。"""
    _extract_token(authorization)
    _require_stockdb_available()
    return _stockdb_boards_payload()


@app.get("/terminal/health")
def terminal_health(authorization: str | None = Header(None)):
    token = _extract_token(authorization)
    config, config_error = _load_bridge_runtime_config()
    if config_error:
        return {
            "status": "degraded",
            "message": config_error,
            "terminal": _build_terminal_config_summary(config),
        }
    if not config.terminal_enabled:
        return {
            "status": "disabled",
            "message": "终端行情校验未启用。",
            "terminal": _build_terminal_config_summary(config),
        }
    try:
        quote_context = _fetch_quote_context(
            token, _TERMINAL_HEALTHCHECK_SYMBOL, config
        )
    except Exception as exc:
        return {
            "status": "degraded",
            "message": str(exc),
            "terminal": _build_terminal_config_summary(config),
        }
    return {
        "status": "ok",
        "message": "终端行情服务可用。",
        "terminal": _build_terminal_config_summary(config),
        "quote_context": quote_context,
    }


@app.get("/quotes/snapshot")
def quotes_snapshot(
    symbol: str = Query(..., min_length=1),
    authorization: str | None = Header(None),
):
    request_token = _extract_token(authorization)
    config, config_error = _load_bridge_runtime_config()
    normalized_symbol = _normalize_gm_symbol(symbol)
    if config_error:
        raise HTTPException(
            status_code=503,
            detail=config_error,
        )
    if _using_gm_api_agent(config):
        _validate_bridge_auth_token(request_token, config)
    try:
        quote_snapshot = _fetch_flat_quote_snapshot(
            _resolve_quote_token(request_token, config), normalized_symbol, config
        )
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=str(exc),
        )
    return _ensure_json_serializable(
        quote_snapshot,
        context="/quotes/snapshot",
    )


@app.get("/quotes/snapshots")
def quotes_snapshots(
    symbols: str = Query(..., min_length=1),
    authorization: str | None = Header(None),
):
    """批量快照：一次 HTTP 往返返回多标的 flat snapshot。

    - `symbols`：逗号分隔（支持 6 位代码或 GM 格式），上限 50 个；
    - 单标的失败不阻断整体，失败项记入 `errors`；
    - 返回 `{"items": {symbol: snapshot}, "errors": {symbol: reason}}`。
    """
    request_token = _extract_token(authorization)
    config, config_error = _load_bridge_runtime_config()
    if config_error:
        raise HTTPException(status_code=503, detail=config_error)
    if _using_gm_api_agent(config):
        _validate_bridge_auth_token(request_token, config)
    requested = [s.strip() for s in symbols.split(",") if s.strip()]
    if not requested:
        raise HTTPException(status_code=422, detail="symbols is empty")
    if len(requested) > 50:
        raise HTTPException(status_code=422, detail="symbols exceeds limit 50")
    quote_token = _resolve_quote_token(request_token, config)
    items: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for raw_symbol in requested:
        normalized_symbol = _normalize_gm_symbol(raw_symbol)
        try:
            items[raw_symbol] = _fetch_flat_quote_snapshot(
                quote_token, normalized_symbol, config
            )
        except Exception as exc:
            errors[raw_symbol] = str(exc)
    return _ensure_json_serializable(
        {"items": items, "errors": errors},
        context="/quotes/snapshots",
    )


@app.get("/market/current-price")
def market_current_price(
    symbol: str = Query(..., min_length=1),
    authorization: str | None = Header(None),
):
    return _execute_readonly_query_route(
        authorization=authorization,
        function="current_price",
        params={"symbol": _normalize_gm_symbol(symbol)},
        route="/market/current-price",
    )


@app.get("/market/current")
def market_current(
    symbol: str = Query(..., min_length=1),
    authorization: str | None = Header(None),
):
    return _execute_readonly_query_route(
        authorization=authorization,
        function="current",
        params={"symbol": _normalize_gm_symbol(symbol)},
        route="/market/current",
    )


@app.get("/market/history")
def market_history(
    symbol: str = Query(..., min_length=1),
    frequency: str = Query(..., min_length=1),
    start_time: str = Query(..., min_length=1),
    end_time: str = Query(..., min_length=1),
    adjust: int | None = Query(None),
    df: bool | None = Query(None),
    authorization: str | None = Header(None),
):
    return _execute_readonly_query_route(
        authorization=authorization,
        function="history",
        params=_drop_none_values(
            {
                "symbol": _normalize_gm_symbol(symbol),
                "frequency": frequency,
                "start_time": start_time,
                "end_time": end_time,
                "adjust": adjust,
                "df": df,
            }
        ),
        route="/market/history",
    )


@app.get("/market/history-n")
def market_history_n(
    symbol: str = Query(..., min_length=1),
    frequency: str = Query(..., min_length=1),
    count: int = Query(..., ge=1),
    end_time: str = Query(..., min_length=1),
    adjust: int | None = Query(None),
    df: bool | None = Query(None),
    authorization: str | None = Header(None),
):
    return _execute_readonly_query_route(
        authorization=authorization,
        function="history_n",
        params=_drop_none_values(
            {
                "symbol": _normalize_gm_symbol(symbol),
                "frequency": frequency,
                "count": count,
                "end_time": end_time,
                "adjust": adjust,
                "df": df,
            }
        ),
        route="/market/history-n",
    )


@app.get("/instruments/history-symbol")
def instruments_history_symbol(
    symbol: str = Query(..., min_length=1),
    start_date: str = Query(..., min_length=1),
    end_date: str = Query(..., min_length=1),
    df: bool | None = Query(None),
    authorization: str | None = Header(None),
):
    return _execute_readonly_query_route(
        authorization=authorization,
        function="get_history_symbol",
        params=_drop_none_values(
            {
                "symbol": _normalize_gm_symbol(symbol),
                "start_date": start_date,
                "end_date": end_date,
                "df": df,
            }
        ),
        route="/instruments/history-symbol",
    )


@app.get("/instruments/trading-dates")
def instruments_trading_dates(
    exchange: str = Query(..., min_length=1),
    start_date: str = Query(..., min_length=1),
    end_date: str = Query(..., min_length=1),
    authorization: str | None = Header(None),
):
    return _execute_readonly_query_route(
        authorization=authorization,
        function="get_trading_dates",
        params={
            "exchange": exchange,
            "start_date": start_date,
            "end_date": end_date,
        },
        route="/instruments/trading-dates",
    )


@app.get("/instruments/info")
def instruments_info(
    symbols: str = Query(..., min_length=1),
    df: bool | None = Query(None),
    authorization: str | None = Header(None),
):
    return _execute_readonly_query_route(
        authorization=authorization,
        function="get_instrumentinfos",
        params=_drop_none_values(
            {
                "symbols": symbols,
                "df": df,
            }
        ),
        route="/instruments/info",
    )


@app.get("/indices/constituents")
def indices_constituents(
    index_symbol: str = Query(..., min_length=1),
    authorization: str | None = Header(None),
):
    return _execute_readonly_query_route(
        authorization=authorization,
        function="stk_get_index_constituents",
        params={"index_symbol": _normalize_gm_symbol(index_symbol)},
        route="/indices/constituents",
    )


@app.get("/session")
def session_status(
    account_id: str = Query(..., min_length=1),
    authorization: str | None = Header(None),
):
    token = _extract_token(authorization)
    config, config_error = _load_bridge_runtime_config()
    if _using_gm_api_agent(config):
        _validate_bridge_auth_token(token, config)
        health_payload = _get_agent_client(config).health()
        return {
            "account_id": account_id,
            "state": "healthy" if health_payload.get("healthy") else "stale",
            "last_error": health_payload.get("state", {})
            .get("last_error", {})
            .get("value"),
            "last_synced_at": health_payload.get("state", {})
            .get("heartbeat_at", {})
            .get("value"),
            "has_snapshot": False,
            "backend": "gm_api_agent",
            "agent": health_payload,
        }
    return _get_gmtrade_backend().session_status(token=token, account_id=account_id)


@app.get("/agent/health")
def agent_health(authorization: str | None = Header(None)):
    token = _extract_token(authorization)
    config, config_error = _load_bridge_runtime_config()
    if config_error:
        raise HTTPException(status_code=503, detail=config_error)
    _validate_bridge_auth_token(token, config)
    return _ensure_json_serializable(
        _get_agent_client(config).health(), context="/agent/health"
    )


@app.get("/agent/commands")
def agent_commands(
    status: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    authorization: str | None = Header(None),
):
    token = _extract_token(authorization)
    config, config_error = _load_bridge_runtime_config()
    if config_error:
        raise HTTPException(status_code=503, detail=config_error)
    _validate_bridge_auth_token(token, config)
    return _ensure_json_serializable(
        {"items": _get_agent_client(config).list_commands(status=status, limit=limit)},
        context="/agent/commands",
    )


@app.get("/agent/orders")
def agent_orders(
    account_id: str | None = Query(None),
    client_order_id: str | None = Query(None),
    provider_order_id: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    authorization: str | None = Header(None),
):
    token = _extract_token(authorization)
    config, config_error = _load_bridge_runtime_config()
    if config_error:
        raise HTTPException(status_code=503, detail=config_error)
    _validate_bridge_auth_token(token, config)
    return _ensure_json_serializable(
        {
            "items": _get_agent_client(config).list_orders(
                account_id=account_id,
                client_order_id=client_order_id,
                provider_order_id=provider_order_id,
                limit=limit,
            )
        },
        context="/agent/orders",
    )


@app.get("/account")
def account(
    account_id: str = Query(..., min_length=1),
    authorization: str | None = Header(None),
):
    token = _extract_token(authorization)
    config, config_error = _load_bridge_runtime_config()
    if _using_gm_api_agent(config):
        _validate_bridge_auth_token(token, config)
        snapshot = _get_agent_client(config).account_snapshot(account_id=account_id)
        return _ensure_json_serializable(
            {
                **snapshot,
                "note": "来自 gm.api agent bridge 账户同步。",
            },
            context="/account",
        )
    return _ensure_json_serializable(
        _get_gmtrade_backend().get_account_snapshot(token=token, account_id=account_id),
        context="/account",
    )


@app.post("/orders")
def submit_order(
    payload: OrderRequest,
    authorization: str | None = Header(None),
):
    token = _extract_token(authorization)
    if payload.requested_quantity <= 0:
        raise HTTPException(status_code=400, detail="requested_quantity 必须大于 0")
    if not payload.symbol:
        raise HTTPException(status_code=400, detail="symbol 不能为空")
    account_id = (payload.account_id or "").strip()
    if not account_id:
        raise HTTPException(status_code=400, detail="account_id 不能为空")

    config, config_error = _load_bridge_runtime_config()
    normalized_symbol = _normalize_gm_symbol(payload.symbol)
    if _using_gm_api_agent(config):
        _validate_bridge_auth_token(token, config)
        price_context = _resolve_submit_price(
            token=_resolve_quote_token(token, config),
            config=config,
            symbol=normalized_symbol,
            order_side=payload.order_side,
            requested_price=_coerce_optional_float(payload.limit_price),
        )
        return _ensure_json_serializable(
            _get_agent_client(config).place_order(
                payload=payload,
                account_id=account_id,
                normalized_symbol=normalized_symbol,
                price_context=price_context,
                config_error=config_error,
            ),
            context="/orders",
        )
    return _get_gmtrade_backend().place_order(
        token=token,
        payload=payload,
        config=config,
        config_error=config_error,
        account_id=account_id,
        normalized_symbol=normalized_symbol,
    )


def _submit_order_locked(
    *,
    payload: OrderRequest,
    token: str,
    config: BridgeRuntimeConfig,
    config_error: str | None,
    account_id: str,
    session_payload: dict[str, Any],
    api: dict[str, Any],
    session_key: str,
    normalized_symbol: str,
    idempotency_key: str | None,
) -> dict[str, Any]:
    existing_record = _get_order_idempotency_record(idempotency_key)
    if existing_record is not None:
        return _return_idempotent_order_if_exists(
            api=api,
            account_id=account_id,
            payload=payload,
            record=existing_record,
        )

    price_context = _resolve_submit_price(
        token=token,
        config=config,
        symbol=normalized_symbol,
        order_side=payload.order_side,
        requested_price=_coerce_optional_float(payload.limit_price),
    )
    with _GMTRADE_CALL_LOCK:
        start = time.monotonic()
        try:
            orders = api["order_volume"](
                symbol=normalized_symbol,
                volume=payload.requested_quantity,
                side=api["OrderSide_Buy"]
                if payload.order_side.upper() == "BUY"
                else api["OrderSide_Sell"],
                order_type=api["OrderType_Limit"]
                if payload.order_type.upper() == "LIMIT"
                else api["OrderType_Market"],
                position_effect=api["PositionEffect_Open"]
                if payload.order_side.upper() == "BUY"
                else api["PositionEffect_Close"],
                price=price_context["limit_price"],
                account=account_id,
            )
        except HTTPException:
            raise
        except Exception as exc:
            _log_sdk_failure(
                "order_volume",
                account_id,
                exc,
                elapsed_ms=round((time.monotonic() - start) * 1000),
            )
            if session_key:
                _mark_session_error(
                    session_key,
                    f"gmtrade order_volume failed: {type(exc).__name__}: {exc}",
                )
            raise HTTPException(
                status_code=502,
                detail=f"gmtrade order_volume failed: {type(exc).__name__}: {exc}",
            ) from exc
    order = _as_plain_object(
        orders[0] if isinstance(orders, list) and orders else orders
    )

    provider_order_id = (
        order.get("cl_ord_id") or order.get("order_id") or order.get("ord_no")
    )
    if not provider_order_id and payload.client_order_id:
        provider_order_id = payload.client_order_id
    if not provider_order_id:
        provider_order_id = f"bridge-{payload.event_id or 0}-{int(datetime.now(timezone.utc).timestamp())}"
    idempotency_persisted = True
    if idempotency_key:
        idempotency_persisted = _save_order_idempotency_record(
            idempotency_key,
            {
                "provider_order_id": provider_order_id,
                "account_id": account_id,
                "client_order_id": payload.client_order_id,
                "symbol": normalized_symbol,
                "order_side": payload.order_side,
                "requested_quantity": payload.requested_quantity,
                "limit_price": price_context["limit_price"],
                "price_context": price_context,
                "config_error": config_error,
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        if not idempotency_persisted and session_key:
            _mark_session_error(
                session_key,
                f"gmtrade order idempotency persist failed: {idempotency_key}",
            )

    response = _build_submit_order_response(
        payload=payload,
        provider_order_id=provider_order_id,
        order=order,
        price_context=price_context,
        config_error=config_error,
        account=None,
    )
    response["idempotency_persisted"] = idempotency_persisted
    if not idempotency_persisted:
        response["idempotency_warning"] = (
            "client_order_id 幂等记录仅保存在内存，未成功落盘。"
        )
    return response


@app.post("/orders/cancel")
def cancel_order(
    payload: CancelOrderRequest,
    authorization: str | None = Header(None),
):
    token = _extract_token(authorization)
    account_id = (payload.account_id or "").strip()
    provider_order_id = str(payload.provider_order_id or "").strip()
    if not account_id:
        raise HTTPException(status_code=400, detail="account_id 不能为空")
    if not provider_order_id:
        raise HTTPException(status_code=400, detail="provider_order_id 不能为空")

    config, config_error = _load_bridge_runtime_config()
    if _using_gm_api_agent(config):
        _validate_bridge_auth_token(token, config)
        return _ensure_json_serializable(
            _get_agent_client(config).cancel_order(
                account_id=account_id,
                provider_order_id=provider_order_id,
            ),
            context="/orders/cancel",
        )

    return _ensure_json_serializable(
        _get_gmtrade_backend().cancel_order(
            token=token,
            account_id=account_id,
            provider_order_id=provider_order_id,
        ),
        context="/orders/cancel",
    )


@app.get("/orders/query")
def query_orders(
    account_id: str = Query(..., min_length=1),
    provider_order_id: str | None = Query(None),
    client_order_id: str | None = Query(None),
    symbol: str | None = Query(None),
    authorization: str | None = Header(None),
):
    token = _extract_token(authorization)
    config, config_error = _load_bridge_runtime_config()
    if _using_gm_api_agent(config):
        _validate_bridge_auth_token(token, config)
        return _ensure_json_serializable(
            _get_agent_client(config).query_orders(
                account_id=account_id,
                provider_order_id=provider_order_id,
                client_order_id=client_order_id,
                symbol=_normalize_gm_symbol(symbol) if symbol else None,
            ),
            context="/orders/query",
        )

    return _ensure_json_serializable(
        _get_gmtrade_backend().query_orders(
            token=token,
            account_id=account_id,
            provider_order_id=provider_order_id,
            client_order_id=client_order_id,
            symbol=symbol,
        ),
        context="/orders/query",
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=4400)
