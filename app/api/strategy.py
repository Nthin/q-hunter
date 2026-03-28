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
    StrategySpecUpdate,
    StrategySpecWrite,
    StrategyVersionRead,
    StrategyVersionWrite,
)
from app.schemas.strategy_performance import (
    StrategyCompareRequest,
    StrategyCompareResponse,
    StrategyPerformanceDetailResponse,
    StrategyPerformanceListResponse,
    StrategyTradeListResponse,
)
from app.schemas.deviation_analysis import (
    DeviationAnalysisResponse,
    DeviationDetailResponse,
    ExpectedReturnUpdate,
)
from app.schemas.strategy_optimizer import (
    ApplySuggestionRequest,
    DismissSuggestionRequest,
    OptimizerDashboardResponse,
    StrategyHealthReport,
)
from app.services.auto_trade_dispatcher import AutoTradeDispatcher
from app.services.deviation_analysis_service import DeviationAnalysisService
from app.services.position_summary_service import PositionSummaryService
from app.services.strategy_optimizer_service import StrategyOptimizerService
from app.services.strategy_performance_service import StrategyPerformanceService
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
_performance_service = StrategyPerformanceService()
_position_service = PositionSummaryService()
_dispatcher = AutoTradeDispatcher()
_deviation_service = DeviationAnalysisService()
_optimizer_service = StrategyOptimizerService()


@router.get("/positions")
def list_active_positions() -> dict:
    items = _position_service.get_active_positions()
    return {
        "items": [
            {
                "symbol": p.symbol,
                "strategy_name": p.strategy_name,
                "strategy_key": p.strategy_key,
                "quantity": p.quantity,
                "avg_cost": p.avg_cost,
                "current_price": p.current_price,
                "unrealized_pnl": p.unrealized_pnl,
                "holding_since": p.holding_since,
                "data_source": p.data_source,
            }
            for p in items
        ]
    }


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


@router.put("/specs/{strategy_key}", response_model=StrategySpecRead)
def update_strategy_spec(
    strategy_key: str, payload: StrategySpecUpdate
) -> StrategySpecRead:
    try:
        return _registry_service.update_strategy(strategy_key, payload)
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


@router.delete(
    "/specs/{strategy_key}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_strategy_spec(strategy_key: str):
    try:
        _registry_service.delete_strategy(strategy_key)
    except StrategyRegistryNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except StrategyRegistryValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from exc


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


@router.get("/performance", response_model=StrategyPerformanceListResponse)
def list_strategy_performance() -> StrategyPerformanceListResponse:
    return _performance_service.list_performance()


@router.get("/performance/{strategy_key}", response_model=StrategyPerformanceDetailResponse)
def get_strategy_performance(strategy_key: str) -> StrategyPerformanceDetailResponse:
    detail = _performance_service.get_performance_detail(strategy_key)
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Strategy not found",
        )
    return detail


@router.get("/performance/{strategy_key}/trades", response_model=StrategyTradeListResponse)
def list_strategy_trades(
    strategy_key: str,
    limit: int = 50,
    offset: int = 0,
) -> StrategyTradeListResponse:
    result = _performance_service.list_trades(strategy_key, limit=limit, offset=offset)
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Strategy not found",
        )
    return result


@router.post("/compare", response_model=StrategyCompareResponse)
def compare_strategies(payload: StrategyCompareRequest) -> StrategyCompareResponse:
    return _performance_service.compare(payload)


@router.post("/dispatch-trade/{event_id}")
def dispatch_trade(event_id: int):
    """根据当前 trading_mode 自动路由策略触发的模拟交易。"""
    result = _dispatcher.dispatch(event_id)
    if not result.success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=result.to_dict(),
        )
    return result.to_dict()


# ── Phase 3A: 偏差分析 ──


@router.get("/deviation/scatter", response_model=DeviationAnalysisResponse)
def get_deviation_scatter() -> DeviationAnalysisResponse:
    return _deviation_service.get_scatter()


@router.get("/deviation/{strategy_key}", response_model=DeviationDetailResponse)
def get_deviation_detail(strategy_key: str) -> DeviationDetailResponse:
    detail = _deviation_service.get_detail(strategy_key)
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Strategy not found",
        )
    return detail


@router.put("/specs/{strategy_key}/expected-return")
def update_expected_return(strategy_key: str, payload: ExpectedReturnUpdate):
    ok = _deviation_service.update_expected_return(strategy_key, payload.expected_return_bps)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Strategy not found",
        )
    return {"ok": True}


# ── Phase 3B: 优化建议 ──


@router.get("/optimizer/dashboard", response_model=OptimizerDashboardResponse)
def get_optimizer_dashboard() -> OptimizerDashboardResponse:
    return _optimizer_service.get_dashboard()


@router.get("/optimizer/{strategy_key}", response_model=StrategyHealthReport)
def get_optimizer_report(strategy_key: str) -> StrategyHealthReport:
    report = _optimizer_service.get_report(strategy_key)
    if report is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Strategy not found",
        )
    return report


@router.post("/optimizer/{strategy_key}/apply")
def apply_optimizer_suggestion(strategy_key: str, payload: ApplySuggestionRequest):
    ok = _optimizer_service.apply_suggestion(strategy_key, payload.suggestion_index)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无法应用该建议",
        )
    return {"ok": True}


@router.post("/optimizer/{strategy_key}/dismiss")
def dismiss_optimizer_suggestion(strategy_key: str, payload: DismissSuggestionRequest):
    _optimizer_service.dismiss_suggestion(strategy_key, payload.suggestion_index)
    return {"ok": True}


@router.post("/specs/{strategy_key}/trigger-trade")
def trigger_trade_for_strategy(strategy_key: str):
    """从策略卡片触发模拟交易：找到该策略最近的事件并 dispatch。"""
    from sqlalchemy import select
    from app.db.base import SessionLocal
    from app.db.models import EventInstance, StrategySpec

    with SessionLocal() as session:
        spec = session.execute(
            select(StrategySpec).where(StrategySpec.code == strategy_key)
        ).scalar_one_or_none()
        if spec is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="策略不存在。",
            )
        event = session.execute(
            select(EventInstance)
            .where(EventInstance.event_type_code == spec.event_type_code)
            .order_by(EventInstance.start_ts.desc())
            .limit(1)
        ).scalar_one_or_none()
        if event is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="该策略关联的事件类型暂无事件记录，无法触发模拟交易。",
            )
        event_id = event.id

    result = _dispatcher.dispatch(event_id)
    if not result.success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=result.to_dict(),
        )
    return result.to_dict()
