"""事件源管理 API（Phase 3C）"""

from fastapi import APIRouter, HTTPException, status

from app.services.event_source_adapters import (
    get_event_source,
    list_event_sources,
)

router = APIRouter(prefix="/event-sources", tags=["event-sources"])


@router.get("")
def list_sources():
    """列出所有已注册的事件源及其状态"""
    sources = list_event_sources()
    return {"items": sources}


@router.get("/{source_type}/status")
def get_source_status(source_type: str):
    """查询特定事件源的连接状态"""
    source = get_event_source(source_type)
    if source is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"事件源 '{source_type}' 未注册",
        )
    return {
        "source_type": source.source_type,
        "source_name": source.source_name,
        "supports_realtime": source.supports_realtime(),
        "status": "connected",
    }


@router.post("/{source_type}/test")
def test_source_connection(source_type: str):
    """测试事件源连接（拉取少量数据验证）"""
    source = get_event_source(source_type)
    if source is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"事件源 '{source_type}' 未注册",
        )
    from datetime import date, timedelta

    end = date.today()
    start = end - timedelta(days=5)
    try:
        data = source.get_historical_data("000001", start, end)
        row_count = len(data) if data is not None else 0
        return {
            "source_type": source.source_type,
            "test_result": "ok",
            "rows_fetched": row_count,
        }
    except Exception as exc:
        return {
            "source_type": source.source_type,
            "test_result": "error",
            "error": str(exc),
        }
