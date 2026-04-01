"""新系统 API 路由聚合（T2 阶段）。"""
from fastapi import APIRouter

from app.api.strategies import router as strategies_router
from app.api.strategy_groups import router as strategy_groups_router
from app.api.backtest import router as backtest_router
from app.api.paper_trading import router as paper_trading_router
from app.core.config import settings

api_router = APIRouter(prefix="/api")

api_router.include_router(strategies_router)
api_router.include_router(strategy_groups_router)
api_router.include_router(backtest_router)
api_router.include_router(paper_trading_router)


@api_router.get("/system/config")
def get_system_config() -> dict:
    return {
        "app_name": settings.app_name,
        "app_version": settings.app_version,
        "database_backend": settings.database_backend,
        "database_url": settings.masked_database_url,
        "database_host": settings.database_host_display,
        "database_port": settings.database_port_display,
        "database_name": settings.database_name_display,
        "akshare_cache_to_local": settings.akshare_cache_to_local,
        "event_provider_type": settings.event_provider_type,
        "llm_provider_type": settings.llm_provider_type,
        "scheduler_enabled": settings.scheduler_enabled,
        "gmtrade_bridge_base_url": settings.gmtrade_bridge_base_url,
    }
