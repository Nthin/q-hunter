"""内置策略列表接口（只读）。"""
from fastapi import APIRouter

from app.domain.strategies.registry import get_registry
from app.schemas.strategy import BuiltinStrategyDTO, BuiltinStrategyListResponse

router = APIRouter(prefix="/strategies", tags=["strategies"])


@router.get("", response_model=BuiltinStrategyListResponse)
def list_strategies() -> BuiltinStrategyListResponse:
    """列出所有内置策略（从注册表返回 17 个完整元数据）。"""
    registry = get_registry()
    items = [
        BuiltinStrategyDTO(
            code=meta.code,
            name=meta.name,
            category=meta.category.value,
            status=meta.status.value,
            description=meta.description,
            factor_dependencies=meta.factor_dependencies,
            data_dependencies=meta.data_dependencies,
            holding_period=meta.holding_period,
            default_params=meta.default_params,
        )
        for meta in registry.list_all()
    ]
    return BuiltinStrategyListResponse(items=items, total=len(items))
