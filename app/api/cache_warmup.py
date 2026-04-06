"""预缓存 API 路由。"""
from fastapi import APIRouter, HTTPException

from app.schemas.cache_warmup import CacheWarmupRequest, CacheWarmupResponse
from app.services.cache_warmup_service import get_warmup_state, start_warmup

router = APIRouter(prefix="/cache", tags=["cache"])


@router.post("/warmup", response_model=CacheWarmupResponse, status_code=202)
def trigger_warmup(payload: CacheWarmupRequest) -> CacheWarmupResponse:
    """触发预缓存（后台线程异步执行）。"""
    current = get_warmup_state()
    if current["status"] == "running":
        raise HTTPException(status_code=409, detail="预缓存正在运行中")
    state = start_warmup(payload.start_date, payload.end_date)
    return CacheWarmupResponse(**state)


@router.get("/warmup", response_model=CacheWarmupResponse)
def get_warmup_progress() -> CacheWarmupResponse:
    """查询预缓存进度。"""
    state = get_warmup_state()
    return CacheWarmupResponse(**state)
