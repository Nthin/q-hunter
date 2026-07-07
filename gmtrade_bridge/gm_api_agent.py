from __future__ import annotations

import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any, Callable

from .gm_api_agent_store import AgentCommand, AgentStore

try:
    from gm.api import *  # type: ignore  # noqa: F403
except Exception as exc:  # pragma: no cover - Windows SDK runtime only
    _GM_IMPORT_ERROR: Exception | None = exc
else:  # pragma: no cover - Windows SDK runtime only
    _GM_IMPORT_ERROR = None

logger = logging.getLogger("gmtrade_bridge.gm_api_agent")

# Windows 启动方式：从 gmtrade_bridge 父目录执行
#   在 bridge_config.json 中配置 gm_api_token 与 gm_api_agent.strategy_id
#   uv --project .\gmtrade_bridge run python -m gmtrade_bridge.gm_api_agent
# 回滚方式：停止本进程，将 bridge_config.json 的 trade_backend 改回 gmtrade 后重启 bridge。
_CONFIG_PATH = os.getenv(
    "GM_BRIDGE_CONFIG_PATH",
    os.path.join(os.path.dirname(__file__), "bridge_config.json"),
)


def _load_config() -> dict[str, Any]:
    try:
        with open(_CONFIG_PATH, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return {}
    if not isinstance(payload, dict):
        return {}
    return payload


def _agent_config() -> dict[str, Any]:
    payload = _load_config().get("gm_api_agent")
    return payload if isinstance(payload, dict) else {}


def _config_value(name: str, default: Any) -> Any:
    return _agent_config().get(name, default)


logging.basicConfig(level=str(_config_value("log_level", "INFO")))


def _db_path() -> str:
    path = str(_config_value("db_path", "runtime/gm_api_agent.sqlite3"))
    if os.path.isabs(path):
        return path
    return os.path.join(os.path.dirname(os.path.abspath(_CONFIG_PATH)), path)


def _serv_addr() -> str:
    return str(_load_config().get("serv_addr") or "127.0.0.1:7001")


def _strategy_id() -> str:
    return str(_config_value("strategy_id", ""))


def _token() -> str:
    return str(_load_config().get("gm_api_token") or "")


def _mode_value() -> Any:
    return globals().get("MODE_LIVE", 2)


def _timer_period_ms(name: str, default: int) -> int:
    return int(_config_value(name, default))


def _as_plain_object(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return dict(value)
    if hasattr(value, "__dict__"):
        return {key: item for key, item in vars(value).items() if not key.startswith("_")}
    result: dict[str, Any] = {}
    for name in dir(value):
        if name.startswith("_"):
            continue
        try:
            item = getattr(value, name)
        except Exception:
            continue
        if callable(item):
            continue
        if isinstance(item, (str, int, float, bool, type(None), list, tuple, dict)):
            result[name] = item
    return result


def _as_rows(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, list):
        return [_as_plain_object(item) for item in value]
    if isinstance(value, tuple):
        return [_as_plain_object(item) for item in value]
    return [_as_plain_object(value)]


def _provider_order_id(row: dict[str, Any]) -> str | None:
    value = row.get("cl_ord_id") or row.get("order_id") or row.get("ord_no") or row.get("provider_order_id")
    return str(value).strip() if value else None


def _call_optional(function_name: str, patterns: list[tuple[tuple[Any, ...], dict[str, Any]]]) -> Any:
    function = globals().get(function_name)
    if not callable(function):
        raise RuntimeError(f"gm.api missing {function_name}")
    last_error: Exception | None = None
    for args, kwargs in patterns:
        try:
            return function(*args, **kwargs)
        except TypeError as exc:
            last_error = exc
            continue
    if last_error:
        raise last_error
    return function()


def _get_cash(account_id: str) -> dict[str, Any]:
    return _as_plain_object(_call_optional("get_cash", [((account_id,), {}), ((), {"account_id": account_id}), ((), {})]))


def _get_positions(account_id: str) -> list[dict[str, Any]]:
    function_name = "get_position" if callable(globals().get("get_position")) else "get_positions"
    return _as_rows(_call_optional(function_name, [((account_id,), {}), ((), {"account_id": account_id}), ((), {})]))


def _get_orders() -> list[dict[str, Any]]:
    function = globals().get("get_orders")
    if not callable(function):
        raise RuntimeError("gm.api missing get_orders")
    return _as_rows(function())


def _get_unfinished_orders() -> list[dict[str, Any]]:
    function = globals().get("get_unfinished_orders")
    if not callable(function):
        return []
    return _as_rows(function())


def _get_execution_reports() -> list[dict[str, Any]]:
    function = globals().get("get_execution_reports")
    if not callable(function):
        return []
    return _as_rows(function())


def _normalize_account_snapshot(account_id: str, cash: dict[str, Any], positions: list[dict[str, Any]]) -> dict[str, Any]:
    market_value = cash.get("market_value", cash.get("sec_value", 0.0)) or 0.0
    total_equity = cash.get("nav", cash.get("total_asset", cash.get("asset", cash.get("cash", 0.0)))) or 0.0
    available_cash = cash.get("available", cash.get("available_cash", cash.get("cash", 0.0))) or 0.0
    account_cash = cash.get("cash", available_cash) or 0.0
    return {
        "account_id": account_id,
        "cash": account_cash,
        "available_cash": available_cash,
        "market_value": market_value,
        "total_equity": total_equity,
        "position_count": len(positions),
        "positions": positions,
    }


def _order_query_item(order: dict[str, Any], reports: list[dict[str, Any]], client_order_id: str | None = None) -> dict[str, Any]:
    filled_quantity = order.get("filled_volume") or order.get("filled_quantity") or 0
    if not filled_quantity and reports:
        filled_quantity = sum(int(item.get("volume") or item.get("filled_volume") or 0) for item in reports)
    avg_fill_price = order.get("filled_vwap") or order.get("avg_fill_price")
    if avg_fill_price is None and reports:
        total_volume = sum(float(item.get("volume") or item.get("filled_volume") or 0) for item in reports)
        total_amount = sum(
            float(item.get("volume") or item.get("filled_volume") or 0) * float(item.get("price") or 0)
            for item in reports
        )
        avg_fill_price = total_amount / total_volume if total_volume > 0 else reports[-1].get("price")
    return {
        "provider_order_id": _provider_order_id(order),
        "client_order_id": client_order_id,
        "symbol": order.get("symbol"),
        "order_side": order.get("side") or order.get("order_side"),
        "order_type": order.get("order_type") or order.get("ord_type"),
        "requested_quantity": order.get("volume") or order.get("requested_quantity") or 0,
        "limit_price": order.get("price") or order.get("limit_price"),
        "order_status": order.get("status") or order.get("order_status") or "submitted",
        "filled_quantity": filled_quantity,
        "filled_volume": filled_quantity,
        "avg_fill_price": avg_fill_price,
        "ord_rej_reason": order.get("ord_rej_reason"),
        "ord_rej_reason_detail": order.get("ord_rej_reason_detail"),
        "execution_reports": reports,
        "raw_order": order,
    }


def _synthetic_order_map_item(order_map: dict[str, Any], client_order_id: str | None) -> dict[str, Any]:
    raw_order = order_map.get("raw_order") or {}
    return {
        "provider_order_id": order_map.get("provider_order_id"),
        "client_order_id": client_order_id or order_map.get("client_order_id"),
        "symbol": order_map.get("symbol"),
        "order_side": order_map.get("order_side"),
        "requested_quantity": order_map.get("requested_quantity"),
        "limit_price": order_map.get("limit_price"),
        "order_status": raw_order.get("status") or raw_order.get("order_status") or order_map.get("status") or "submission_unknown",
        "filled_quantity": raw_order.get("filled_quantity") or raw_order.get("filled_volume") or 0,
        "filled_volume": raw_order.get("filled_volume") or raw_order.get("filled_quantity") or 0,
        "avg_fill_price": raw_order.get("avg_fill_price") or raw_order.get("filled_vwap"),
        "ord_rej_reason": raw_order.get("ord_rej_reason"),
        "ord_rej_reason_detail": raw_order.get("ord_rej_reason_detail"),
        "raw_order": raw_order,
    }


def _filter_orders(
    *,
    account_id: str,
    provider_order_id: str | None,
    client_order_id: str | None,
    symbol: str | None,
    store: AgentStore,
) -> list[dict[str, Any]]:
    order_map = store.find_order_map(account_id=account_id, client_order_id=client_order_id) if client_order_id else None
    resolved_provider_order_id = provider_order_id or (order_map or {}).get("provider_order_id")
    if client_order_id and not resolved_provider_order_id:
        return [_synthetic_order_map_item(order_map, client_order_id)] if order_map is not None else []

    orders = _get_orders()
    unfinished_by_id = {_provider_order_id(row): row for row in _get_unfinished_orders() if _provider_order_id(row)}
    for order_id, row in unfinished_by_id.items():
        if not any(_provider_order_id(order) == order_id for order in orders):
            orders.append(row)
    reports_by_order_id: dict[str, list[dict[str, Any]]] = {}
    for report in _get_execution_reports():
        order_id = _provider_order_id(report)
        if order_id:
            reports_by_order_id.setdefault(order_id, []).append(report)
    items: list[dict[str, Any]] = []
    for order in orders:
        order_id = _provider_order_id(order)
        if resolved_provider_order_id and order_id != resolved_provider_order_id:
            continue
        if symbol and str(order.get("symbol") or "").strip() != symbol:
            continue
        current_map = store.find_order_map(account_id=account_id, provider_order_id=order_id) if order_id else None
        current_client_order_id = (current_map or {}).get("client_order_id") or client_order_id
        item = _order_query_item(order, reports_by_order_id.get(order_id or "", []), current_client_order_id)
        if current_client_order_id and order_id:
            store.upsert_order_map(
                account_id=account_id,
                client_order_id=str(current_client_order_id),
                provider_order_id=order_id,
                status=str(item.get("order_status") or "submitted"),
                raw_order=order,
                last_result=item,
            )
        items.append(item)
    if client_order_id and order_map is not None and not items:
        items.append(_synthetic_order_map_item(order_map, client_order_id))
    return items


def heartbeat_tick(context: Any) -> None:
    context.agent_store.heartbeat()


def agent_tick(context: Any) -> None:
    store: AgentStore = context.agent_store
    store.heartbeat()
    now = time.monotonic()
    maintenance_interval_seconds = float(_config_value("maintenance_interval_seconds", 60))
    last_maintenance_at = float(getattr(context, "agent_last_maintenance_at", 0.0) or 0.0)
    if now - last_maintenance_at >= maintenance_interval_seconds:
        context.agent_last_maintenance_at = now
        store.expire_pending()
        store.recover_stale_running(max_running_seconds=float(_config_value("max_running_seconds", 20)))
        store.cleanup_expired_events(retention_days=int(_config_value("events_retention_days", 7)))
    for command in store.claim_pending(limit=1):
        store.heartbeat()
        # SDK 调用仍在策略进程内同步执行；Windows P0/P1 必须验证慢调用不会阻塞 timer，
        # 若验证失败，应改为进程级 watchdog 重启 agent，而不是在 FastAPI 线程调用 gm.api。
        _execute_command(context, command)
        store.heartbeat()


def init(context: Any) -> None:  # pragma: no cover - gm strategy runtime callback
    store = AgentStore(_db_path())
    context.agent_store = store
    store.mark_started(
        strategy_id=_strategy_id(),
        serv_addr=_serv_addr(),
        mode="MODE_LIVE",
        pid=os.getpid(),
    )
    store.recover_stale_running(max_running_seconds=float(_config_value("max_running_seconds", 20)))
    store.cleanup_expired_events(retention_days=int(_config_value("events_retention_days", 7)))
    context.agent_last_maintenance_at = time.monotonic()
    heartbeat_interval_ms = _timer_period_ms("heartbeat_interval_ms", 1000)
    poll_interval_ms = _timer_period_ms("poll_interval_ms", 250)
    timer(timer_func=heartbeat_tick, period=heartbeat_interval_ms, start_delay=0)  # type: ignore[name-defined]
    timer(timer_func=agent_tick, period=poll_interval_ms, start_delay=0)  # type: ignore[name-defined]
    logger.info("gm.api agent initialized db_path=%s strategy_id=%s serv_addr=%s", _db_path(), _strategy_id(), _serv_addr())


def _execute_command(context: Any, command: AgentCommand) -> None:
    store: AgentStore = context.agent_store
    try:
        action = command.action
        if action == "health_ping":
            result = {"ok": True, "now": datetime.now(timezone.utc).isoformat()}
        elif action == "account_snapshot":
            result = _execute_account_snapshot(command)
        elif action == "query_orders":
            result = _execute_query_orders(store, command)
        elif action == "place_order":
            result = _execute_place_order(store, command)
        elif action == "cancel_order":
            result = _execute_cancel_order(command)
        else:
            raise RuntimeError(f"unknown command action: {action}")
        store.complete_command(command.id, result)
        logger.info("gm.api agent command succeeded id=%s action=%s account_id=%s", command.id, command.action, command.account_id)
    except Exception as exc:
        store.fail_command(
            command.id,
            error_code=type(exc).__name__,
            error_message=str(exc),
            result={"order_status": "submission_unknown"} if command.action == "place_order" else None,
        )
        store.set_last_error(f"{command.action} {type(exc).__name__}: {exc}")
        logger.exception("gm.api agent command failed id=%s action=%s account_id=%s", command.id, command.action, command.account_id)


def _execute_account_snapshot(command: AgentCommand) -> dict[str, Any]:
    account_id = command.account_id
    return _normalize_account_snapshot(account_id, _get_cash(account_id), _get_positions(account_id))


def _execute_query_orders(store: AgentStore, command: AgentCommand) -> dict[str, Any]:
    payload = command.payload
    account_id = command.account_id
    return {
        "account_id": account_id,
        "provider_order_id": payload.get("provider_order_id"),
        "client_order_id": payload.get("client_order_id"),
        "symbol": payload.get("symbol"),
        "items": _filter_orders(
            account_id=account_id,
            provider_order_id=payload.get("provider_order_id"),
            client_order_id=payload.get("client_order_id"),
            symbol=payload.get("symbol"),
            store=store,
        ),
    }


def _execute_place_order(store: AgentStore, command: AgentCommand) -> dict[str, Any]:
    payload = command.payload
    account_id = command.account_id
    client_order_id = str(payload.get("client_order_id") or "").strip()
    if not client_order_id:
        raise RuntimeError("place_order missing client_order_id")
    existing_map = store.find_order_map(account_id=account_id, client_order_id=client_order_id)
    if existing_map and existing_map.get("provider_order_id"):
        raw_order = existing_map.get("raw_order") or {}
        result = existing_map.get("last_result") or {}
        if not isinstance(result, dict):
            result = {}
        result.update(
            {
                "provider_order_id": existing_map.get("provider_order_id"),
                "client_order_id": client_order_id,
                "order_status": raw_order.get("status") or raw_order.get("order_status") or existing_map.get("status") or "submitted",
                "raw_order": raw_order,
                "message": "gm.api agent 检测到已落库 provider_order_id，跳过重复下单。",
            }
        )
        store.upsert_order_map(
            account_id=account_id,
            client_order_id=client_order_id,
            command_id=command.id,
            last_result=result,
        )
        return result
    store.upsert_order_map(
        account_id=account_id,
        client_order_id=client_order_id,
        command_id=command.id,
        symbol=payload.get("symbol"),
        order_side=payload.get("order_side"),
        requested_quantity=payload.get("requested_quantity"),
        limit_price=payload.get("limit_price"),
        status="running",
    )
    side = globals().get("OrderSide_Buy") if str(payload.get("order_side") or "").upper() == "BUY" else globals().get("OrderSide_Sell")
    order_type = globals().get("OrderType_Limit") if str(payload.get("order_type") or "").upper() == "LIMIT" else globals().get("OrderType_Market")
    position_effect = globals().get("PositionEffect_Open") if str(payload.get("order_side") or "").upper() == "BUY" else globals().get("PositionEffect_Close")
    orders = order_volume(  # type: ignore[name-defined]
        symbol=payload.get("symbol"),
        volume=int(payload.get("requested_quantity") or 0),
        side=side,
        order_type=order_type,
        position_effect=position_effect,
        price=payload.get("limit_price"),
        account=account_id,
    )
    rows = _as_rows(orders)
    if not rows:
        result = {
            "provider_order_id": None,
            "client_order_id": client_order_id,
            "order_status": "submission_unknown",
            "raw_order": {},
            "message": "gm.api order_volume 返回空结果，已标记 submission_unknown。",
        }
        store.upsert_order_map(
            account_id=account_id,
            client_order_id=client_order_id,
            command_id=command.id,
            status="submission_unknown",
            last_result=result,
        )
        store.enqueue_command(
            command_key=f"query_orders:{account_id}:{client_order_id}:followup",
            action="query_orders",
            account_id=account_id,
            payload={"account_id": account_id, "client_order_id": client_order_id},
            priority=30,
            max_attempts=int(_config_value("max_attempts", 3)),
            hard_timeout_seconds=float(_config_value("max_running_seconds", 20)),
        )
        return result
    order = rows[0]
    provider_order_id = _provider_order_id(order)
    order_status = order.get("status") or order.get("order_status") or "submitted"
    result = {
        "provider_order_id": provider_order_id,
        "client_order_id": client_order_id,
        "order_status": order_status,
        "filled_quantity": order.get("filled_volume") or order.get("filled_quantity") or 0,
        "avg_fill_price": order.get("filled_vwap") or order.get("avg_fill_price"),
        "ord_rej_reason": order.get("ord_rej_reason"),
        "ord_rej_reason_detail": order.get("ord_rej_reason_detail"),
        "raw_order": order,
        "message": "gm.api agent 委托已受理。",
    }
    store.insert_order_event(
        event_type="order_return",
        payload=order,
        account_id=account_id,
        provider_order_id=provider_order_id,
        client_order_id=client_order_id,
    )
    store.upsert_order_map(
        account_id=account_id,
        client_order_id=client_order_id,
        provider_order_id=provider_order_id,
        command_id=command.id,
        status=str(order_status),
        raw_order=order,
        last_result=result,
    )
    return result


def _execute_cancel_order(command: AgentCommand) -> dict[str, Any]:
    provider_order_id = str(command.payload.get("provider_order_id") or "").strip()
    account_id = command.account_id
    if not provider_order_id:
        raise RuntimeError("cancel_order missing provider_order_id")
    rows = _as_rows(order_cancel([{"cl_ord_id": provider_order_id, "account_id": account_id}]))  # type: ignore[name-defined]
    raw_order = rows[0] if rows else {}
    return {
        "provider_order_id": _provider_order_id(raw_order) or provider_order_id,
        "account_id": account_id,
        "order_status": raw_order.get("status") or raw_order.get("order_status") or "pending_cancel",
        "ord_rej_reason": raw_order.get("ord_rej_reason"),
        "ord_rej_reason_detail": raw_order.get("ord_rej_reason_detail"),
        "message": "gm.api agent 撤单请求已提交。",
        "raw_order": raw_order,
    }


def on_order_status(context: Any, order: Any) -> None:  # pragma: no cover - gm strategy runtime callback
    _record_order_event(context, "order_status", order)


def on_execution_report(context: Any, execrpt: Any) -> None:  # pragma: no cover - gm strategy runtime callback
    _record_order_event(context, "execution_report", execrpt)


def _record_order_event(context: Any, event_type: str, payload: Any) -> None:
    store: AgentStore | None = getattr(context, "agent_store", None)
    if store is None:
        return
    row = _as_plain_object(payload)
    account_id = row.get("account_id") or row.get("account")
    provider_order_id = _provider_order_id(row)
    order_map = store.find_order_map(account_id=str(account_id), provider_order_id=provider_order_id) if account_id and provider_order_id else None
    client_order_id = (order_map or {}).get("client_order_id")
    store.insert_order_event(
        event_type=event_type,
        payload=row,
        account_id=str(account_id) if account_id else None,
        provider_order_id=provider_order_id,
        client_order_id=str(client_order_id) if client_order_id else None,
    )
    if order_map and account_id and client_order_id:
        store.upsert_order_map(
            account_id=str(account_id),
            client_order_id=str(client_order_id),
            provider_order_id=provider_order_id,
            status=str(row.get("status") or row.get("order_status") or order_map.get("status") or "submitted"),
            raw_order=row,
            last_result=row,
        )


def _run_filename() -> str:
    spec_name = getattr(globals().get("__spec__"), "name", None)
    return str(spec_name or "gmtrade_bridge.gm_api_agent")


if __name__ == "__main__":  # pragma: no cover - Windows SDK runtime only
    if _GM_IMPORT_ERROR is not None:
        raise SystemExit(f"gm.api import failed: {_GM_IMPORT_ERROR}")
    if not _token():
        raise SystemExit("bridge_config.json gm_api_token is required")
    if not _strategy_id():
        raise SystemExit("bridge_config.json gm_api_agent.strategy_id is required")
    run(  # type: ignore[name-defined]
        strategy_id=_strategy_id(),
        filename=_run_filename(),
        mode=_mode_value(),
        token=_token(),
        serv_addr=_serv_addr(),
    )
