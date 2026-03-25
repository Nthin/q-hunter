from __future__ import annotations

from app.services.execution_orchestrator_service import get_event_execution_bundle


class ExecutionSyncService:
    """Task 4 边界层：为 Task 5 simulator 适配预留 execution 输入入口。"""

    def get_event_execution_bundle(self, *, event_id: int) -> dict | None:
        return get_event_execution_bundle(event_id=event_id)
