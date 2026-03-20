from fastapi import APIRouter

from app.api.dashboard import router as dashboard_router
from app.api.events import router as events_router
from app.api.mvp import router as mvp_router
from app.api.signals import router as signals_router

api_router = APIRouter(prefix="/api")
api_router.include_router(events_router)
api_router.include_router(signals_router)
api_router.include_router(dashboard_router)
api_router.include_router(mvp_router)
