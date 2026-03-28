from fastapi import APIRouter

from app.core.config import settings
from app.api.backtest import router as backtest_router
from app.api.dashboard import router as dashboard_router
from app.api.execution import router as execution_router
from app.api.events import router as events_router
from app.api.historical_eval import router as historical_eval_router
from app.api.mvp import router as mvp_router
from app.api.orchestration import router as orchestration_router
from app.api.paper_trading import router as paper_trading_router
from app.api.realtime import router as realtime_router
from app.api.signals import router as signals_router
from app.api.simulator import router as simulator_router
from app.api.event_sources import router as event_sources_router
from app.api.strategy import router as strategy_router

api_router = APIRouter(prefix="/api")
api_router.include_router(events_router)
api_router.include_router(signals_router)
api_router.include_router(dashboard_router)
api_router.include_router(mvp_router)
api_router.include_router(paper_trading_router)
api_router.include_router(simulator_router)
api_router.include_router(strategy_router)
api_router.include_router(orchestration_router)
api_router.include_router(execution_router)
api_router.include_router(historical_eval_router)
api_router.include_router(realtime_router)
api_router.include_router(backtest_router)
api_router.include_router(event_sources_router)


@api_router.get("/system/config")
def get_system_config():
    return {
        "market_data_source": settings.market_data_source,
        "akshare_cache_to_local": settings.akshare_cache_to_local,
    }
