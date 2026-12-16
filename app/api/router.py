"""新系统 API 路由聚合（T2 阶段）。"""

import logging
import time

from fastapi import APIRouter

from app.api.cache_warmup import router as cache_warmup_router
from app.api.paper_trading import router as paper_trading_router
from app.api.strategies import router as strategies_router
from app.api.strategy_groups import (
    market_universe_router,
    router as strategy_groups_router,
)
from app.api.system_health import router as system_health_router
from app.api.universe import router as universe_router
from app.core.config import settings
from app.services.bridge_adapter import BridgeAdapter
from app.services.paper_trading_accounting import normalize_bridge_account_snapshot
from app.services.paper_trading_scheduler import get_paper_trading_scheduler

logger = logging.getLogger(__name__)

api_router = APIRouter(prefix="/api")

api_router.include_router(strategies_router)
api_router.include_router(strategy_groups_router)
api_router.include_router(market_universe_router)
api_router.include_router(universe_router)
api_router.include_router(paper_trading_router)
api_router.include_router(cache_warmup_router)
api_router.include_router(system_health_router)


@api_router.get("/system/config")
def get_system_config() -> dict:
    scheduler = get_paper_trading_scheduler()
    runtime_status = (
        scheduler.get_runtime_status()
        if scheduler
        else {
            "timezone": "GMT+8",
            "current_phase": "stopped",
            "intraday_polling_active": False,
            "next_wake_in_seconds": None,
            "now": None,
            "last_tick_started_at": None,
            "last_tick_completed_at": None,
            "tick_in_progress": False,
            "tick_stuck": False,
            "last_intraday_worker_started_at": None,
            "last_intraday_worker_completed_at": None,
            "intraday_worker_running": False,
            "intraday_worker_stuck": False,
            "last_intraday_worker_error": None,
            "last_daily_worker_started_at": None,
            "last_daily_worker_completed_at": None,
            "daily_worker_running": False,
            "daily_worker_stuck": False,
            "last_daily_worker_error": None,
        }
    )
    return {
        "app_name": settings.app_name,
        "app_version": settings.app_version,
        "database_backend": settings.database_backend,
        "database_url": settings.masked_database_url,
        "database_host": settings.database_host_display,
        "database_port": settings.database_port_display,
        "database_name": settings.database_name_display,
        "akshare_cache_to_local": settings.akshare_cache_to_local,
        "llm_provider_type": settings.llm_provider_type,
        "llm_enabled": settings.llm_enabled,
        "order_notify_enabled": settings.order_notify_enabled,
        "gmtrade_bridge_base_url": settings.gmtrade_bridge_base_url,
        "gmtrade_bridge_account_id": settings.gmtrade_bridge_account_id,
        "gmtrade_bridge_has_token": bool(settings.gmtrade_bridge_bearer_token),
        "paper_trading_scheduler_enabled": True,
        "paper_trading_scheduler_running": scheduler.is_running if scheduler else False,
        "paper_trading_execute_time": f"{settings.paper_trading_execute_hour:02d}:{settings.paper_trading_execute_minute:02d} GMT+8",
        "paper_trading_intraday_enabled": settings.paper_trading_intraday_enabled,
        "paper_trading_intraday_runtime_enabled": (
            scheduler.intraday_enabled
            if scheduler
            else settings.paper_trading_intraday_enabled
        ),
        "paper_trading_runtime_timezone": runtime_status["timezone"],
        "paper_trading_runtime_phase": runtime_status["current_phase"],
        "paper_trading_intraday_polling_active": runtime_status[
            "intraday_polling_active"
        ],
        "paper_trading_next_wake_in_seconds": runtime_status["next_wake_in_seconds"],
        "paper_trading_runtime_now": runtime_status["now"],
        "paper_trading_last_tick_started_at": runtime_status["last_tick_started_at"],
        "paper_trading_last_tick_completed_at": runtime_status[
            "last_tick_completed_at"
        ],
        "paper_trading_tick_in_progress": runtime_status["tick_in_progress"],
        "paper_trading_tick_stuck": runtime_status["tick_stuck"],
        "paper_trading_last_intraday_worker_started_at": runtime_status[
            "last_intraday_worker_started_at"
        ],
        "paper_trading_last_intraday_worker_completed_at": runtime_status[
            "last_intraday_worker_completed_at"
        ],
        "paper_trading_intraday_worker_running": runtime_status[
            "intraday_worker_running"
        ],
        "paper_trading_intraday_worker_stuck": runtime_status["intraday_worker_stuck"],
        "paper_trading_last_intraday_worker_error": runtime_status[
            "last_intraday_worker_error"
        ],
        "paper_trading_last_intraday_worker_profile": runtime_status.get(
            "last_intraday_worker_profile"
        ),
        "paper_trading_last_daily_worker_started_at": runtime_status[
            "last_daily_worker_started_at"
        ],
        "paper_trading_last_daily_worker_completed_at": runtime_status[
            "last_daily_worker_completed_at"
        ],
        "paper_trading_daily_worker_running": runtime_status["daily_worker_running"],
        "paper_trading_daily_worker_stuck": runtime_status["daily_worker_stuck"],
        "paper_trading_last_daily_worker_error": runtime_status[
            "last_daily_worker_error"
        ],
        # 日级 worker 耗时观测：execute_daily 为决策链路墙钟；收盘后分钟线预热已移出
        # worker 线程单独成段；sweep_settle_blocked_seconds 为结算因下单段互斥被推迟
        # 的秒数（不再包含纯缓存预热）。order_gate 的 orders_forced>0 属异常信号。
        "paper_trading_last_daily_worker_profile": runtime_status.get(
            "last_daily_worker_profile"
        ),
        "paper_trading_predownload": runtime_status.get("predownload"),
        "paper_trading_dragon_tiger_premarket_refresh": runtime_status.get(
            "dragon_tiger_premarket_refresh"
        ),
        "paper_trading_order_gate": runtime_status.get("order_gate"),
        "paper_trading_sweep_settle_blocked_seconds": (
            (runtime_status.get("sweep_settle") or {}).get(
                "blocked_by_order_gate_seconds"
            )
        ),
        "paper_trading_intraday_interval_seconds": settings.paper_trading_intraday_interval_seconds,
        "paper_trading_intraday_entry_window": (
            f"{settings.paper_trading_intraday_entry_start}-{settings.paper_trading_intraday_entry_end}"
        ),
        "paper_trading_intraday_exit_window": (
            f"{settings.paper_trading_intraday_exit_start}-{settings.paper_trading_intraday_exit_end}"
        ),
        "pytdx_enabled": settings.pytdx_enabled,
        "pytdx_hosts_configured": bool(settings.pytdx_hosts.strip()),
    }


@api_router.get("/bridge/health")
def bridge_health_proxy() -> dict:
    """后端代理：检查 gmtrade_bridge 健康状态，避免前端跨域直连。

    成功时额外获取账户快照，返回 account 字段供前端展示资产信息。
    """
    adapter = BridgeAdapter(
        base_url=settings.gmtrade_bridge_base_url,
        bearer_token=settings.gmtrade_bridge_bearer_token,
        account_id=settings.gmtrade_bridge_account_id,
    )
    start = time.monotonic()
    try:
        data = adapter.health_check()
        latency_ms = max(1, round((time.monotonic() - start) * 1000))
        result: dict = {
            "status": "ok",
            "latency_ms": latency_ms,
            "bridge_url": settings.gmtrade_bridge_base_url,
            **data,
        }
        # 获取账户快照，填充资产数据
        try:
            snapshot = adapter.get_account_snapshot()
            if snapshot:
                normalized_account = normalize_bridge_account_snapshot(snapshot)
                result["account"] = {
                    "total_assets": normalized_account.get("total_assets"),
                    "available_cash": normalized_account.get("available_cash"),
                    "market_value": normalized_account.get("holding_market_value"),
                    "floating_pnl": normalized_account.get("floating_pnl"),
                    "frozen_cash": normalized_account.get("frozen_cash"),
                    "position_count": normalized_account.get("position_count"),
                }
        except Exception as acct_exc:
            logger.warning("bridge account snapshot failed: %s", acct_exc)
        try:
            terminal = adapter.terminal_health()
            if terminal is not None:
                result["terminal"] = terminal
        except Exception as terminal_exc:
            logger.warning("bridge terminal health failed: %s", terminal_exc)
        return result
    except Exception as exc:
        latency_ms = max(1, round((time.monotonic() - start) * 1000))
        logger.warning("bridge health proxy failed: %s", exc)
        return {
            "status": "error",
            "latency_ms": latency_ms,
            "bridge_url": settings.gmtrade_bridge_base_url,
            "error": str(exc),
        }


@api_router.get("/system/startup-config")
def get_startup_config() -> dict:
    """返回启动时的关键配置快照，用于巡检替代 docker logs 方式。

    与 `_log_startup_env_banner` 输出的字段保持一致，确保巡检脚本
    可以通过 API 获取配置信息，避免日志滚掉导致的误报。
    """
    return {
        "env": settings.env,
        "llm_enabled": settings.llm_enabled,
        "llm_provider_type": settings.llm_provider_type,
        "llm_model": settings.llm_model,
        "llm_call_budget_per_run": settings.llm_call_budget_per_run,
        "northbound_provider_chain": settings.northbound_provider_chain,
        "gmtrade_bridge_base_url": settings.gmtrade_bridge_base_url,
        "gmtrade_bridge_account_id": settings.gmtrade_bridge_account_id,
        "gmtrade_bridge_has_token": bool(settings.gmtrade_bridge_bearer_token),
        "stockdb_enabled": settings.stockdb_enabled,
        "stockdb_circuit_breaker_cooldown_seconds": (
            settings.stockdb_circuit_breaker_cooldown_seconds
        ),
        "stockdb_daily_fallback_enabled": settings.stockdb_daily_fallback_enabled,
        "stockdb_share_info_enabled": settings.stockdb_share_info_enabled,
        "stockdb_minute_fallback_enabled": settings.stockdb_minute_fallback_enabled,
        "stockdb_cache_warmup_enabled": settings.stockdb_cache_warmup_enabled,
        "stockdb_minute_write_enabled": settings.stockdb_minute_write_enabled,
        "stockdb_shadow_max_symbols": settings.stockdb_shadow_max_symbols,
        "stockdb_shadow_max_days": settings.stockdb_shadow_max_days,
        "cache_scheduler_enabled": settings.cache_scheduler_enabled,
        "cache_scheduler_time": (
            f"{settings.cache_scheduler_hour:02d}:"
            f"{settings.cache_scheduler_minute:02d} GMT+8"
        ),
    }
