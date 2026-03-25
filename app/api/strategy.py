from fastapi import APIRouter, HTTPException, status

from app.schemas.strategy_definition import (
    PublishAction,
    StrategyBuiltinSeedResponse,
    StrategyDefinitionResolutionRequest,
    StrategyDefinitionResolutionResponse,
    StrategyRegistryListResponse,
    StrategySpecDetailResponse,
    StrategySpecListResponse,
    StrategySpecRead,
    StrategySpecWrite,
    StrategyVersionRead,
    StrategyVersionWrite,
)
from app.services.strategy_registry_service import (
    StrategyRegistryConflictError,
    StrategyRegistryNotFoundError,
    StrategyRegistryService,
    StrategyRegistryValidationError,
)
from app.services.strategy_seed_service import StrategySeedService

router = APIRouter(prefix="/strategy", tags=["strategy"])
_registry_service = StrategyRegistryService()
_seed_service = StrategySeedService()


@router.get("/specs", response_model=StrategySpecListResponse)
def list_strategy_specs() -> StrategySpecListResponse:
    return _registry_service.list_specs()


@router.get("/specs/{strategy_key}", response_model=StrategySpecDetailResponse)
def get_strategy_spec(strategy_key: str) -> StrategySpecDetailResponse:
    detail = _registry_service.get_spec(strategy_key=strategy_key)
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Strategy spec not found",
        )
    return detail


@router.post(
    "/specs",
    response_model=StrategySpecRead,
    status_code=status.HTTP_201_CREATED,
)
def create_strategy_spec(payload: StrategySpecWrite) -> StrategySpecRead:
    try:
        return _registry_service.create_spec(payload)
    except StrategyRegistryConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except StrategyRegistryValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post(
    "/specs/{strategy_key}/versions",
    response_model=StrategyVersionRead,
    status_code=status.HTTP_201_CREATED,
)
def create_strategy_version(
    strategy_key: str,
    payload: StrategyVersionWrite,
) -> StrategyVersionRead:
    try:
        return _registry_service.create_version(
            strategy_key=strategy_key,
            payload=payload,
        )
    except StrategyRegistryNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except StrategyRegistryConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except StrategyRegistryValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/versions/{version_id}/publish", response_model=StrategyVersionRead)
def publish_strategy_version(version_id: int, payload: PublishAction) -> StrategyVersionRead:
    try:
        return _registry_service.publish_version(version_id=version_id, payload=payload)
    except StrategyRegistryNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except StrategyRegistryConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except StrategyRegistryValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


@router.get("/registry", response_model=StrategyRegistryListResponse)
def list_strategy_registry() -> StrategyRegistryListResponse:
    return _registry_service.list_builtin_registry()


@router.post("/seed-builtin", response_model=StrategyBuiltinSeedResponse)
def seed_builtin_strategy_registry() -> StrategyBuiltinSeedResponse:
    return _seed_service.seed_builtin_registry()


@router.post("/resolve", response_model=StrategyDefinitionResolutionResponse)
def resolve_strategy_definition(
    payload: StrategyDefinitionResolutionRequest,
) -> StrategyDefinitionResolutionResponse:
    matched = _registry_service.resolve_builtin_spec(
        event_type_code=payload.event_type_code,
        policy_hint=payload.policy_hint,
    )
    if matched is None:
        return StrategyDefinitionResolutionResponse(matched=False)

    spec, version = matched
    return StrategyDefinitionResolutionResponse(
        matched=True,
        code=spec.code,
        version_code=version.version_code,
        strategy_family=spec.strategy_family,
        strategy_template=spec.strategy_template,
    )
