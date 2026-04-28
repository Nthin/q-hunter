from __future__ import annotations

import time


class HttpFailureCooldown:
    """HTTP provider 失败冷却；按错误类型分桶。"""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        recovery_interval_seconds: float = 30.0,
    ) -> None:
        self._failure_threshold = max(1, int(failure_threshold))
        self._recovery_interval_seconds = max(1.0, float(recovery_interval_seconds))
        self._failure_count = 0
        self._unhealthy = False
        self._last_health_check_at = 0.0
        self._last_failure_cooldown_seconds = self._recovery_interval_seconds

    @staticmethod
    def cooldown_seconds_for_status(status_code: int | None) -> float:
        if status_code == 429:
            return 120.0
        if status_code == 403:
            return 300.0
        return 30.0

    def can_attempt_request(self) -> bool:
        if not self._unhealthy:
            return True
        return (
            time.monotonic() - self._last_health_check_at
        ) >= self._last_failure_cooldown_seconds

    def record_failure(self, status_code: int | None = None) -> None:
        self._failure_count += 1
        self._last_failure_cooldown_seconds = max(
            self.cooldown_seconds_for_status(status_code),
            self._recovery_interval_seconds,
        )
        if self._failure_count >= self._failure_threshold:
            self._unhealthy = True
            self._last_health_check_at = time.monotonic()

    def record_success(self) -> None:
        self._failure_count = 0
        self._unhealthy = False
        self._last_health_check_at = 0.0
        self._last_failure_cooldown_seconds = self._recovery_interval_seconds

    @property
    def is_healthy(self) -> bool:
        if self._unhealthy and self.can_attempt_request():
            return True
        return not self._unhealthy
