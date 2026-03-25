from fastapi import APIRouter, HTTPException, Query, status

from app.schemas.approval import (
    ManualReviewActionWrite,
    ManualReviewTaskListResponse,
    ManualReviewTaskRead,
)
from app.schemas.runtime import (
    OrchestrationRunDetailResponse,
    OrchestrationRunListResponse,
)
from app.services.manual_review_service import ManualReviewService
from app.services.manual_review_service import ManualReviewActionError
from app.services.orchestration_service import OrchestrationService

router = APIRouter(prefix="/orchestration", tags=["orchestration"])
_orchestration_service = OrchestrationService()
_manual_review_service = ManualReviewService()


@router.get("/runs", response_model=OrchestrationRunListResponse)
def list_orchestration_runs(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> OrchestrationRunListResponse:
    return _orchestration_service.list_runs(limit=limit, offset=offset)


@router.get("/runs/{run_id}", response_model=OrchestrationRunDetailResponse)
def get_orchestration_run_detail(run_id: int) -> OrchestrationRunDetailResponse:
    detail = _orchestration_service.get_run_detail(run_id=run_id)
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Orchestration run not found",
        )
    return detail


@router.get("/manual-review-tasks", response_model=ManualReviewTaskListResponse)
def list_manual_review_tasks() -> ManualReviewTaskListResponse:
    return _manual_review_service.list_tasks()


@router.get("/manual-review-tasks/{task_id}", response_model=ManualReviewTaskRead)
def get_manual_review_task(task_id: int) -> ManualReviewTaskRead:
    task = _manual_review_service.get_task(task_id=task_id)
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Manual review task not found",
        )
    return task


@router.post(
    "/manual-review-tasks/{task_id}/actions",
    response_model=ManualReviewTaskRead,
)
def write_manual_review_action(
    task_id: int,
    payload: ManualReviewActionWrite,
) -> ManualReviewTaskRead:
    try:
        task = _manual_review_service.write_action(task_id=task_id, payload=payload)
    except ManualReviewActionError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Manual review task not found",
        )
    return task
