from fastapi import APIRouter

from app.schemas.mvp import BootstrapResponse
from app.services.mvp_bootstrap_service import MvpBootstrapService

router = APIRouter(prefix="/mvp", tags=["mvp"])
_bootstrap_service = MvpBootstrapService()


@router.post("/bootstrap", response_model=BootstrapResponse)
def bootstrap_demo_data() -> BootstrapResponse:
    return _bootstrap_service.bootstrap()
