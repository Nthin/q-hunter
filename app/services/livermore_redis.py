"""新模块专用 Redis 客户端：仅会话/导入预览/可丢缓存。

PG 是池/任务/结果/输入快照的事实源；Redis 清空不丢业务数据。
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.config import settings

logger = logging.getLogger("app.livermore.redis")

_client: Any = None


def get_client() -> Any:
    global _client
    if _client is not None:
        return _client
    try:
        import redis

        c = redis.Redis(
            host=settings.redis_host,
            port=settings.redis_port,
            db=settings.redis_db,
            password=settings.redis_password,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
        )
        c.ping()
        _client = c
        return _client
    except Exception:
        logger.warning("livermore Redis 不可用", exc_info=True)
        return None


def reset_client() -> None:
    global _client
    _client = None