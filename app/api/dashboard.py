from fastapi import APIRouter

from app.schemas.dashboard import DashboardSummary
from app.services.dashboard_service import DashboardService

router = APIRouter(prefix="/dashboard", tags=["dashboard"])
_dashboard_service = DashboardService()


@router.get("/summary", response_model=DashboardSummary)
def get_summary() -> DashboardSummary:
    return _dashboard_service.get_summary()
