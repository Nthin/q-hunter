from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any

try:
    from gm.api import *  # type: ignore  # noqa: F403
except Exception as exc:  # pragma: no cover - Windows SDK runtime only
    _GM_IMPORT_ERROR: Exception | None = exc
else:  # pragma: no cover - Windows SDK runtime only
    _GM_IMPORT_ERROR = None

logger = logging.getLogger("gmtrade_bridge.gm_api_agent_probe")

_CONFIG_PATH = os.getenv(
    "GM_BRIDGE_CONFIG_PATH",
    os.path.join(os.path.dirname(__file__), "bridge_config.json"),
)
_PROBE_STATE: dict[str, Any] = {"ticks": 0, "last_error": ""}


def _load_config() -> dict[str, Any]:
    try:
        with open(_CONFIG_PATH, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _agent_config() -> dict[str, Any]:
    payload = _load_config().get("gm_api_agent")
    return payload if isinstance(payload, dict) else {}


logging.basicConfig(level=str(_agent_config().get("probe_log_level") or _agent_config().get("log_level") or "INFO"))


def _strategy_id() -> str:
    return str(_agent_config().get("strategy_id") or "")


def _account_id() -> str:
    return str(_load_config().get("gm_api_account_id") or "")


def _token() -> str:
    return str(_load_config().get("gm_api_token") or "")


def _serv_addr() -> str:
    return str(_load_config().get("serv_addr") or "127.0.0.1:7001")


def _mode_value() -> Any:
    return globals().get("MODE_LIVE", 2)


def _as_count(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, (list, tuple)):
        return len(value)
    return 1


def init(context: Any) -> None:  # pragma: no cover - gm strategy runtime callback
    logger.info("gm.api probe init strategy_id=%s account_id=%s serv_addr=%s", _strategy_id(), _account_id(), _serv_addr())
    timer(timer_func=heartbeat_tick, period=1000, start_delay=0)  # type: ignore[name-defined]
    timer(timer_func=readonly_probe_tick, period=250, start_delay=0)  # type: ignore[name-defined]


def heartbeat_tick(context: Any) -> None:  # pragma: no cover - gm strategy runtime callback
    _PROBE_STATE["heartbeat_at"] = datetime.now(timezone.utc).isoformat()
    logger.info("gm.api probe heartbeat ticks=%s last_error=%s", _PROBE_STATE.get("ticks"), _PROBE_STATE.get("last_error"))


def readonly_probe_tick(context: Any) -> None:  # pragma: no cover - gm strategy runtime callback
    account_id = _account_id()
    _PROBE_STATE["ticks"] = int(_PROBE_STATE.get("ticks") or 0) + 1
    try:
        cash = get_cash(account_id)  # type: ignore[name-defined]
        positions = get_position(account_id)  # type: ignore[name-defined]
        orders = get_orders()  # type: ignore[name-defined]
        unfinished_orders = get_unfinished_orders()  # type: ignore[name-defined]
        execution_reports = get_execution_reports()  # type: ignore[name-defined]
        _PROBE_STATE.update(
            {
                "last_error": "",
                "cash_ready": cash is not None,
                "position_count": _as_count(positions),
                "orders_count": _as_count(orders),
                "unfinished_orders_count": _as_count(unfinished_orders),
                "execution_reports_count": _as_count(execution_reports),
                "last_probe_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        logger.info(
            "gm.api probe readonly ok cash_ready=%s positions=%s orders=%s unfinished=%s reports=%s",
            _PROBE_STATE["cash_ready"],
            _PROBE_STATE["position_count"],
            _PROBE_STATE["orders_count"],
            _PROBE_STATE["unfinished_orders_count"],
            _PROBE_STATE["execution_reports_count"],
        )
    except Exception as exc:
        _PROBE_STATE["last_error"] = f"{type(exc).__name__}: {exc}"
        logger.exception("gm.api probe readonly failed")


def _run_filename() -> str:
    spec_name = getattr(globals().get("__spec__"), "name", None)
    return str(spec_name or "gmtrade_bridge.gm_api_agent_probe")


if __name__ == "__main__":  # pragma: no cover - Windows SDK runtime only
    if _GM_IMPORT_ERROR is not None:
        raise SystemExit(f"gm.api import failed: {_GM_IMPORT_ERROR}")
    if not _token():
        raise SystemExit("bridge_config.json gm_api_token is required")
    if not _strategy_id():
        raise SystemExit("bridge_config.json gm_api_agent.strategy_id is required")
    if not _account_id():
        raise SystemExit("bridge_config.json gm_api_account_id is required")
    run(  # type: ignore[name-defined]
        strategy_id=_strategy_id(),
        filename=_run_filename(),
        mode=_mode_value(),
        token=_token(),
        serv_addr=_serv_addr(),
    )
