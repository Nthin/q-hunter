from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _import_gmquote():
    """Try multiple import paths for gm quote SDK compatibility."""
    from importlib import import_module

    for module_path in ("gm.api", "gm"):
        try:
            return import_module(module_path)
        except ImportError:
            continue
    raise ImportError("No gm quote module found")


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


def _as_plain_object(value: Any) -> dict[str, Any]:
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


def _extract_payload_items(payload: Any) -> list[dict[str, Any]]:
    if payload is None:
        return []
    rows = payload if isinstance(payload, list) else [payload]
    normalized_rows: list[dict[str, Any]] = []
    for row in rows:
        if isinstance(row, (int, float, str, bool)):
            normalized_rows.append({"value": _to_json_safe(row)})
            continue
        normalized = _as_plain_object(row)
        if normalized:
            normalized_rows.append(normalized)
    return normalized_rows


def _normalize_params(function: str, params: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    normalized = {**params}
    notes: list[str] = []

    if function in {"current", "current_price"}:
        if "symbols" not in normalized and "symbol" in normalized:
            normalized["symbols"] = normalized.pop("symbol")
            notes.append("symbol 已兼容映射为 symbols")

    if function == "get_trading_dates":
        if "exchange" not in normalized and "market" in normalized:
            normalized["exchange"] = normalized.pop("market")
            notes.append("market 已兼容映射为 exchange")

    if function == "stk_get_index_constituents":
        if "index" not in normalized:
            if "symbol" in normalized:
                normalized["index"] = normalized.pop("symbol")
                notes.append("symbol 已兼容映射为 index")
            elif "index_symbol" in normalized:
                normalized["index"] = normalized.pop("index_symbol")
                notes.append("index_symbol 已兼容映射为 index")

    note = "；".join(notes) if notes else None
    return normalized, note


def _build_call_specs(function: str, params: dict[str, Any]) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
    if function in {"current", "current_price"}:
        symbols = params.get("symbols")
        if symbols is None:
            return [((), params)]
        return [
            ((), params),
            ((symbols,), {}),
            (([symbols],), {}) if isinstance(symbols, str) else ((symbols,), {}),
        ]
    if function == "get_trading_dates":
        exchange = params.get("exchange")
        start_date = params.get("start_date")
        end_date = params.get("end_date")
        specs: list[tuple[tuple[Any, ...], dict[str, Any]]] = [((), params)]
        if exchange is not None and start_date is not None and end_date is not None:
            specs.append(((exchange, start_date, end_date), {}))
        return specs
    if function == "stk_get_index_constituents":
        index = params.get("index")
        date = params.get("date")
        specs: list[tuple[tuple[Any, ...], dict[str, Any]]] = [((), params)]
        if index is not None and date is not None:
            specs.append(((index, date), {}))
        elif index is not None:
            specs.append(((index,), {}))
        return specs
    return [((), params)]


def _call_with_specs(
    api_fn: Callable[..., Any],
    function: str,
    call_specs: list[tuple[tuple[Any, ...], dict[str, Any]]],
) -> Any:
    last_type_error: Exception | None = None
    for args, kwargs in call_specs:
        try:
            return api_fn(*args, **kwargs)
        except TypeError as exc:
            last_type_error = exc
            continue
    if last_type_error is not None:
        raise RuntimeError(f"不支持的服务: {function} 参数不兼容: {last_type_error}")
    raise RuntimeError(f"不支持的服务: {function} 调用失败")


_ALLOWED_QUERY_FUNCTIONS = {
    "current_price",
    "current",
    "history",
    "history_n",
    "get_history_symbol",
    "get_trading_dates",
    "get_instrumentinfos",
    "stk_get_index_constituents",
}


def execute_query(
    *,
    token: str,
    function: str,
    params: dict[str, Any] | None = None,
    serv_addr: str | None = None,
    terminal_mode: str = "remote",
) -> dict[str, Any]:
    if function not in _ALLOWED_QUERY_FUNCTIONS:
        raise RuntimeError(f"不支持的服务: {function}")

    if terminal_mode not in {"remote", "local"}:
        raise RuntimeError(f"不支持的服务: terminal_mode={terminal_mode}")

    try:
        gm_quote = _import_gmquote()
    except ImportError as exc:
        raise RuntimeError(f"不支持的服务: gm quote SDK unavailable: {exc}") from exc

    try:
        gm_quote.set_token(token)
    except Exception as exc:
        raise RuntimeError(f"无权限: {exc}") from exc

    if terminal_mode == "remote":
        set_serv_addr = getattr(gm_quote, "set_serv_addr", None)
        if not callable(set_serv_addr):
            raise RuntimeError("不支持的服务: gm quote SDK missing set_serv_addr")
        if not serv_addr:
            raise RuntimeError("无法连接到终端服务: serv_addr 不能为空")
        try:
            set_serv_addr(serv_addr)
        except Exception as exc:
            raise RuntimeError(f"无法连接到终端服务: {exc}") from exc

    api_fn = getattr(gm_quote, function, None)
    if not callable(api_fn):
        raise RuntimeError(f"不支持的服务: {function} unavailable")

    input_params = params or {}
    normalized_params, param_note = _normalize_params(function, input_params)
    call_specs = _build_call_specs(function, normalized_params)
    try:
        payload = _call_with_specs(api_fn, function, call_specs)
    except RuntimeError:
        raise
    except Exception as exc:
        message = str(exc)
        if "权限" in message or "permission" in message.lower() or "token" in message.lower():
            raise RuntimeError(f"无权限: {exc}") from exc
        if (
            "连接" in message
            or "connect" in message.lower()
            or "timeout" in message.lower()
            or "refused" in message.lower()
        ):
            raise RuntimeError(f"无法连接到终端服务: {exc}") from exc
        raise RuntimeError(str(exc)) from exc

    items = _extract_payload_items(payload)
    response: dict[str, Any] = {
        "provider": "gm.api",
        "function": function,
        "params": _to_json_safe(normalized_params),
        "count": len(items),
        "ts": _utcnow_iso(),
    }
    if param_note:
        response["param_adaptation"] = param_note

    if isinstance(payload, list):
        response["items"] = items
    else:
        response["item"] = items[0] if items else None

    return response
