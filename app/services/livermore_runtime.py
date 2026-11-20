"""新模块运行时装配：单一对象图，供 API 与生命周期共用。"""

from __future__ import annotations

import logging

from app.services.livermore_catalog import CatalogService
from app.services.livermore_data import (
    CalendarService, ChildRunner, GmAdapter, MarketGateway, SourceBreaker, UpstreamLimiter,
)
from app.services.livermore_service import LivermoreService
from app.services.livermore_worker import LivermoreWorker

logger = logging.getLogger("app.livermore.runtime")

_runtime: dict | None = None


def get_runtime() -> dict:
    global _runtime
    if _runtime is None:
        limiter = UpstreamLimiter()
        breaker = SourceBreaker()
        runner = ChildRunner(limiter)
        gm = GmAdapter(limiter, breaker)
        calendar = CalendarService(gm, runner)
        gateway = MarketGateway(gm, limiter, breaker, runner)
        catalog = CatalogService(gm, limiter, breaker, runner)
        service = LivermoreService(catalog, calendar)
        worker = LivermoreWorker(service, catalog, gateway, calendar, gm, limiter, breaker, runner)
        _runtime = {
            "limiter": limiter, "breaker": breaker, "runner": runner, "gm": gm,
            "calendar": calendar, "gateway": gateway, "catalog": catalog,
            "service": service, "worker": worker,
        }
    return _runtime


def start_worker() -> None:
    try:
        get_runtime()["worker"].start()
    except Exception:
        logger.warning("livermore worker 启动失败，不影响原服务", exc_info=True)


def stop_worker() -> None:
    global _runtime
    try:
        if _runtime is not None:
            _runtime["worker"].stop()
    except Exception:
        logger.warning("livermore worker 关闭失败", exc_info=True)