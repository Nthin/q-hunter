from fastapi import APIRouter

from app.schemas.mvp import BootstrapResponse, StrategyMetadataBackfillResponse
from app.services.mvp_bootstrap_service import MvpBootstrapService

router = APIRouter(prefix="/mvp", tags=["mvp"])
_bootstrap_service = MvpBootstrapService()


@router.post("/bootstrap", response_model=BootstrapResponse)
def bootstrap_seed_data() -> BootstrapResponse:
    return _bootstrap_service.bootstrap()


@router.post("/backfill-strategy-metadata", response_model=StrategyMetadataBackfillResponse)
def backfill_strategy_metadata() -> StrategyMetadataBackfillResponse:
    return _bootstrap_service.backfill_strategy_metadata()
