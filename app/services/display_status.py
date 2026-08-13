"""面向控制台展示的只读状态契约。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.services.bridge_adapter import BridgeAdapter
from app.services.data.stockdb_mcp_shadow_service import StockDBMcpShadowService
from app.services.paper_trading_accounting import normalize_bridge_account_snapshot
from app.services.paper_trading_scheduler import get_paper_trading_scheduler


_CST = ZoneInfo("Asia/Shanghai")
_VALID_STATUSES = {"ok", "degraded", "blocked", "unknown"}
_STATUS_PRIORITY = {"ok": 0, "unknown": 1, "degraded": 2, "blocked": 3}


def now_cst() -> datetime:
    return datetime.now(_CST)


def iso_datetime(value: Any) -> str | None:
    parsed = parse_datetime(value)
    return parsed.isoformat(timespec="seconds") if parsed else None


def parse_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(_CST)


def age_seconds(source_at: Any, *, observed_at: datetime | None = None) -> float | None:
    source = parse_datetime(source_at)
    if source is None:
        return None
    observed = observed_at or now_cst()
    return round(max(0.0, (observed - source).total_seconds()), 1)


def status_item(
    status: str,
    *,
    observed_at: datetime,
    source_at: Any = None,
    reason_code: str | None = None,
    error: str | None = None,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    normalized = status if status in _VALID_STATUSES else "unknown"
    source_iso = iso_datetime(source_at)
    payload: dict[str, Any] = {
        "status": normalized,
        "observed_at": observed_at.isoformat(timespec="seconds"),
        "source_at": source_iso,
        "age_seconds": age_seconds(source_iso, observed_at=observed_at),
        "reason_code": reason_code,
        "error": error,
    }
    if data is not None:
        payload["data"] = data
    return payload


def combine_status(
    items: Iterable[dict[str, Any]],
) -> tuple[str, dict[str, Any] | None]:
    materialized = list(items)
    if not materialized:
        return "unknown", None
    worst = max(
        materialized,
        key=lambda item: _STATUS_PRIORITY.get(str(item.get("status")), 1),
    )
    return str(worst.get("status") or "unknown"), worst


def build_scheduler_status(observed_at: datetime | None = None) -> dict[str, Any]:
    observed = observed_at or now_cst()
    scheduler = get_paper_trading_scheduler()
    if scheduler is None:
        return status_item(
            "unknown",
            observed_at=observed,
            reason_code="scheduler_unavailable",
            error="当前进程没有调度器实例",
        )
    try:
        runtime = scheduler.get_runtime_status()
    except Exception as exc:
        return status_item(
            "unknown",
            observed_at=observed,
            reason_code="scheduler_status_failed",
            error=str(exc),
        )

    status = "ok"
    reason_code = "scheduler_running"
    error = None
    if not scheduler.is_running:
        status = "blocked"
        reason_code = "scheduler_not_running"
    elif runtime.get("tick_stuck") or runtime.get("intraday_worker_stuck"):
        status = "blocked"
        reason_code = "intraday_worker_stuck"
    elif runtime.get("daily_worker_stuck"):
        status = "blocked"
        reason_code = "daily_worker_stuck"
    elif runtime.get("last_intraday_worker_error"):
        status = "degraded"
        reason_code = "intraday_worker_error"
        error = str(runtime.get("last_intraday_worker_error"))
    elif runtime.get("last_daily_worker_error"):
        status = "degraded"
        reason_code = "daily_worker_error"
        error = str(runtime.get("last_daily_worker_error"))

    return status_item(
        status,
        observed_at=observed,
        source_at=runtime.get("now"),
        reason_code=reason_code,
        error=error,
        data=runtime,
    )


def _bridge_adapter() -> BridgeAdapter:
    return BridgeAdapter(
        base_url=settings.gmtrade_bridge_base_url,
        bearer_token=settings.gmtrade_bridge_bearer_token,
        account_id=settings.gmtrade_bridge_account_id,
    )


def _first_timestamp(payload: dict[str, Any] | None, keys: tuple[str, ...]) -> Any:
    if not isinstance(payload, dict):
        return None
    for key in keys:
        if payload.get(key):
            return payload[key]
    return None


def build_bridge_statuses(
    observed_at: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    observed = observed_at or now_cst()
    adapter = _bridge_adapter()
    bridge_health: dict[str, Any] | None = None
    bridge_error: str | None = None
    try:
        bridge_health = adapter.health_check()
    except Exception as exc:
        bridge_error = str(exc)

    raw_account = None
    if bridge_health is not None:
        try:
            raw_account = adapter.get_account_snapshot()
        except Exception as exc:
            bridge_error = str(exc)

    if bridge_health is None:
        trading_account = status_item(
            "blocked",
            observed_at=observed,
            reason_code="bridge_unreachable",
            error=bridge_error or "gmtrade bridge 不可达",
            data={"account_id": settings.gmtrade_bridge_account_id},
        )
    elif raw_account is None:
        trading_account = status_item(
            "blocked",
            observed_at=observed,
            reason_code="account_snapshot_unavailable",
            error=bridge_error or "bridge 未返回账户快照",
            data={"account_id": settings.gmtrade_bridge_account_id},
        )
    else:
        account = normalize_bridge_account_snapshot(raw_account)
        source_at = (
            _first_timestamp(
                raw_account,
                ("source_at", "snapshot_at", "updated_at", "timestamp", "created_at"),
            )
            or observed
        )
        trading_account = status_item(
            "ok",
            observed_at=observed,
            source_at=source_at,
            reason_code="bridge_account_snapshot_ok",
            data={
                "account_id": settings.gmtrade_bridge_account_id,
                "total_assets": account.get("total_assets"),
                "available_cash": account.get("available_cash"),
                "market_value": account.get("holding_market_value"),
                "floating_pnl": account.get("floating_pnl"),
                "frozen_cash": account.get("frozen_cash"),
                "position_count": account.get("position_count"),
                "provider": (bridge_health or {}).get("provider") or "gmtrade_bridge",
            },
        )

    terminal = None
    if bridge_health is not None:
        try:
            terminal = adapter.terminal_health()
        except Exception:
            terminal = None
    terminal_source = None
    if isinstance(terminal, dict):
        quote_context = terminal.get("quote_context") or {}
        terminal_source = _first_timestamp(
            quote_context,
            ("quote_ts", "source_at", "updated_at", "timestamp"),
        )
    if isinstance(terminal, dict) and terminal.get("status") == "ok":
        terminal_quote = status_item(
            "ok",
            observed_at=observed,
            source_at=terminal_source or observed,
            reason_code="terminal_quote_ok",
            data={
                "message": terminal.get("message"),
                "quote_context": terminal.get("quote_context"),
                "provider_chain": ["bridge_snapshot", "pytdx", "sina", "tencent"],
            },
        )
    elif settings.pytdx_enabled and settings.pytdx_hosts.strip():
        terminal_quote = status_item(
            "degraded",
            observed_at=observed,
            source_at=terminal_source,
            reason_code="terminal_quote_fallback",
            error=(terminal or {}).get("message")
            if isinstance(terminal, dict)
            else None,
            data={"provider_chain": ["bridge_snapshot", "pytdx", "sina", "tencent"]},
        )
    else:
        terminal_quote = status_item(
            "blocked" if bridge_health is not None else "unknown",
            observed_at=observed,
            source_at=terminal_source,
            reason_code="terminal_quote_unavailable",
            error=(terminal or {}).get("message")
            if isinstance(terminal, dict)
            else "终端行情状态不可读",
            data={"provider_chain": ["bridge_snapshot", "pytdx", "sina", "tencent"]},
        )

    stockdb = None
    if bridge_health is not None:
        try:
            stockdb = adapter.get_stockdb_health()
        except Exception:
            stockdb = None
    if not isinstance(stockdb, dict):
        local_stockdb = status_item(
            "unknown",
            observed_at=observed,
            reason_code="local_stockdb_status_unavailable",
            error="无法通过 bridge 读取本地 StockDB 状态",
        )
    else:
        available = stockdb.get("available") is True
        freshness = str(stockdb.get("freshness_status") or "unknown")
        if not available:
            stockdb_status = "blocked"
            stockdb_reason = "local_stockdb_unavailable"
        elif freshness == "fresh":
            stockdb_status = "ok"
            stockdb_reason = "local_stockdb_fresh"
        else:
            stockdb_status = "degraded"
            stockdb_reason = f"local_stockdb_{freshness}"
        local_stockdb = status_item(
            stockdb_status,
            observed_at=observed,
            source_at=stockdb.get("checked_at") or observed,
            reason_code=stockdb_reason,
            error=stockdb.get("error"),
            data=stockdb,
        )

    return {
        "trading_account": trading_account,
        "terminal_quote": terminal_quote,
        "local_stockdb": local_stockdb,
    }


def _latest_datetime(values: Iterable[Any]) -> str | None:
    parsed = [parse_datetime(value) for value in values]
    valid = [value for value in parsed if value is not None]
    return max(valid).isoformat(timespec="seconds") if valid else None


def build_mcp_statuses(
    observed_at: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    observed = observed_at or now_cst()
    try:
        payload = StockDBMcpShadowService().run_observe(
            include_probe=False,
            include_billboard_diff=False,
            include_valuation_diff=False,
        )
    except Exception as exc:
        unknown = status_item(
            "unknown",
            observed_at=observed,
            reason_code="stockdb_mcp_observe_failed",
            error=str(exc),
        )
        return {"online_mcp": unknown, "tick_coordinator": dict(unknown)}

    runtime = payload.get("runtime") or {}
    domains = runtime.get("domains") or {}
    scheduler_summary = (
        (payload.get("mirror_scheduler") or {}).get("state") or {}
    ).get("last_summary") or {}
    source_at = _latest_datetime(
        [
            *(
                item.get("last_success_at")
                for item in domains.values()
                if isinstance(item, dict)
            ),
            scheduler_summary.get("finished_at"),
            payload.get("generated_at"),
        ]
    )
    upstream_status = str(payload.get("upstream_status") or "unknown")
    fallback_evidence = payload.get("main_chain_fallback") or {}
    fallback_protected = upstream_status == "blocked" and bool(
        fallback_evidence.get("protected")
    )
    verdict = payload.get("verdict") or {}
    blockers = verdict.get("blockers") or []
    risks = verdict.get("risks") or []
    upstream_error = None
    for item in domains.values():
        if isinstance(item, dict) and item.get("last_error_message"):
            upstream_error = str(item.get("last_error_message"))
            break
    online_mcp = status_item(
        upstream_status,
        observed_at=observed,
        source_at=source_at,
        reason_code=f"stockdb_mcp_{upstream_status}",
        error=upstream_error,
        data={
            "upstream_status": upstream_status,
            "enabled": (payload.get("config") or {}).get("stockdb_mcp_enabled"),
            "dimension_switches": (payload.get("config") or {}).get(
                "dimension_switches"
            ),
            "blockers": blockers,
            "risks": risks,
            "budgets": runtime.get("budgets"),
            "domains": domains,
            "mirror_coverage": payload.get("mirror_coverage"),
            "mirror_scheduler": payload.get("mirror_scheduler"),
            "main_chain_fallback": fallback_evidence,
            "main_chain_fallback_protected": fallback_protected,
        },
    )
    # 组件状态原样保留；unknown/degraded 属上游观察，blocked 仅在兜底证据不足时
    # 升级主链风险。页面仍可在系统接入详情看到无证据/403 原始事实。
    online_mcp["primary_risk"] = upstream_status == "blocked" and not fallback_protected

    tick = runtime.get("tick_coordinator")
    load_guard = runtime.get("load_guard") or {}
    if not isinstance(tick, dict) or not tick:
        tick_coordinator = status_item(
            "unknown",
            observed_at=observed,
            reason_code="tick_coordinator_no_evidence",
            error="当前进程没有 tick coordinator 正向证据",
            data={"load_guard": load_guard},
        )
    else:
        cooldown_reason = tick.get("source_cooldown_reason")
        cooldown_remaining = float(tick.get("source_cooldown_remaining_seconds") or 0)
        tick_disabled = bool(load_guard.get("tick_data_disabled"))
        if cooldown_reason and cooldown_remaining > 0:
            tick_status = "blocked"
            tick_reason = f"tick_source_{cooldown_reason}"
        elif tick_disabled:
            tick_status = "degraded"
            tick_reason = "tick_load_guard_disabled"
        elif tick.get("last_upstream_error_type"):
            tick_status = "degraded"
            tick_reason = "tick_recent_upstream_error"
        elif tick.get("day_key"):
            tick_status = "ok"
            tick_reason = "tick_coordinator_active"
        else:
            tick_status = "unknown"
            tick_reason = "tick_coordinator_no_evidence"
        tick_coordinator = status_item(
            tick_status,
            observed_at=observed,
            source_at=tick.get("last_upstream_failure_at") or source_at,
            reason_code=tick_reason,
            error=tick.get("last_upstream_error_message"),
            data={**tick, "load_guard": load_guard},
        )

    return {"online_mcp": online_mcp, "tick_coordinator": tick_coordinator}


def build_dashboard_status(db: Session) -> dict[str, Any]:
    observed = now_cst()
    application = status_item(
        "ok",
        observed_at=observed,
        source_at=observed,
        reason_code="application_online",
        data={"app_name": settings.app_name, "app_version": settings.app_version},
    )
    try:
        db.execute(text("SELECT 1"))
        database = status_item(
            "ok",
            observed_at=observed,
            source_at=observed,
            reason_code="database_query_ok",
            data={"backend": settings.database_backend},
        )
    except Exception as exc:
        database = status_item(
            "blocked",
            observed_at=observed,
            reason_code="database_query_failed",
            error=str(exc),
            data={"backend": settings.database_backend},
        )

    components = {
        "application": application,
        "database": database,
        **build_bridge_statuses(observed),
        "scheduler": build_scheduler_status(observed),
        **build_mcp_statuses(observed),
    }
    primary_components = [
        item for item in components.values() if item.get("primary_risk", True)
    ]
    overall_status, worst = combine_status(primary_components)
    risks = [
        {
            "component": name,
            "status": item.get("status"),
            "reason_code": item.get("reason_code"),
            "error": item.get("error"),
        }
        for name, item in components.items()
        if item.get("status") != "ok" and item.get("primary_risk", True)
    ]
    observations = [
        {
            "component": name,
            "status": item.get("status"),
            "reason_code": item.get("reason_code"),
            "error": item.get("error"),
        }
        for name, item in components.items()
        if item.get("status") != "ok" and not item.get("primary_risk", True)
    ]
    return {
        **status_item(
            overall_status,
            observed_at=observed,
            source_at=observed,
            reason_code=(worst or {}).get("reason_code"),
            error=(worst or {}).get("error"),
        ),
        "components": components,
        "risks": risks,
        "observations": observations,
    }
