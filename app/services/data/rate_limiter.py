from __future__ import annotations

import threading
import time
from functools import wraps
from typing import Any, Callable

from app.services import daily_perf_probe as perf


class TokenBucket:
    """Token bucket rate limiter (thread-safe)."""

    def __init__(self, rate: float, capacity: int):
        """
        Args:
            rate: tokens per second to refill
            capacity: max tokens (burst size)
        """
        if rate <= 0:
            raise ValueError("rate must be > 0")
        if capacity <= 0:
            raise ValueError("capacity must be > 0")

        self._rate = float(rate)
        self._capacity = float(capacity)
        self._tokens = float(capacity)
        self._last_refill_at = time.monotonic()
        self._lock = threading.Lock()

    def _refill(self, now: float) -> None:
        elapsed = now - self._last_refill_at
        if elapsed <= 0:
            return
        self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
        self._last_refill_at = now

    def acquire(self, timeout: float = 10.0) -> bool:
        """Acquire one token, blocking up to timeout seconds."""
        deadline = time.monotonic() + max(timeout, 0.0)

        while True:
            with self._lock:
                now = time.monotonic()
                self._refill(now)

                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return True

                remaining = deadline - now
                if remaining <= 0:
                    return False

                wait_for_token = (1.0 - self._tokens) / self._rate
                sleep_for = min(wait_for_token, remaining)

            if sleep_for > 0:
                time.sleep(sleep_for)


def rate_limited(
    calls_per_second: float = 5.0, capacity: int = 10, *, perf_bucket: str | None = None
):
    """Decorator: rate-limit a function via token bucket."""

    bucket = TokenBucket(rate=calls_per_second, capacity=capacity)

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if perf_bucket is None:
                acquired = bucket.acquire(timeout=10.0)
            else:
                with perf.timed_call(perf_bucket) as timing:
                    acquired = bucket.acquire(timeout=10.0)
                    timing["outcome"] = "acquired" if acquired else "timeout"
            if not acquired:
                raise TimeoutError(
                    f"Rate limit exceeded for {getattr(func, '__name__', 'function')}"
                )
            return func(*args, **kwargs)

        return wrapper

    return decorator
