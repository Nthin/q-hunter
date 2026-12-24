import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.router import api_router
from app.api.workbench_login import router as workbench_router
from app.api.livermore import router as livermore_router
from app.db.engine import init_db
from app.services.cache_warmup_service import (
    shutdown_cache_scheduler,
    start_cache_scheduler,
)
from app.services.livermore_runtime import start_worker as start_livermore_worker
from app.services.livermore_runtime import stop_worker as stop_livermore_worker
from app.services.paper_trading_scheduler import (
    shutdown_paper_trading_scheduler,
    start_paper_trading_scheduler,
)


def _configure_logging() -> None:
    """确保应用日志（含调度器守护线程）输出到 stdout。"""
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        root.addHandler(handler)
    # 应用模块日志级别
    for name in ("app", "paper_trading", "cache"):
        lg = logging.getLogger(name)
        lg.setLevel(logging.INFO)


_configure_logging()

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    _enforce_prod_llm_requirement()
    _log_startup_env_banner()
    start_paper_trading_scheduler()
    start_cache_scheduler()
    start_livermore_worker()
    try:
        yield
    finally:
        stop_livermore_worker()
        shutdown_cache_scheduler()
        shutdown_paper_trading_scheduler()


def _enforce_prod_llm_requirement() -> None:
    """prod 环境未配 LLM 时阻断启动。

    差距报告 §2.1 c：事件评分链路在 ``llm_enabled=False`` 时会静默退化为
    关键词粗分，``announcement_event`` / ``regulatory_risk_suppression`` 事实
    贡献趋零。生产环境漏配 LLM 属于"静默失真"最大隐患，故在启动阶段强校验。
    dev / staging 维持现状（允许未配），便于本地与 CI。
    """
    from app.core.config import settings

    if settings.require_llm_in_prod and not settings.llm_enabled:
        raise RuntimeError(
            "ENV=prod requires LLM_PROVIDER_TYPE=openai + LLM_API_KEY, "
            f"got provider_type={settings.llm_provider_type!r} "
            f"api_key_set={bool(settings.llm_api_key)}"
        )


def _log_startup_env_banner() -> None:
    """启动预检 banner：把影响 §2.1 治理动作正确性的关键 env 汇总打印一行。

    - prod 环境已由 ``_enforce_prod_llm_requirement`` 硬阻断，不会执行到本函数；
    - dev / staging 打 INFO，缺配 LLM 打 WARN，便于运维扫日志即刻确认 .env 是否就位，
      避免"代码已合入但漏配 .env 导致静默退化"场景。
    - 当前覆盖：ENV / LLM 启用状态 / 北向 provider chain / bridge 地址 / 预算等。
    """
    from app.core.config import settings

    llm_status = "enabled" if settings.llm_enabled else "DISABLED"
    banner = (
        f"[startup-check] env={settings.env} | llm={llm_status} "
        f"(provider={settings.llm_provider_type}, model={settings.llm_model}, "
        f"budget_per_run={settings.llm_call_budget_per_run}) | "
        f"northbound_chain={settings.northbound_provider_chain!r} | "
        f"bridge={settings.gmtrade_bridge_base_url} | "
        f"stockdb=enabled:{settings.stockdb_enabled}/"
        f"daily:{settings.stockdb_daily_fallback_enabled}/"
        f"share:{settings.stockdb_share_info_enabled}/"
        f"minute_shadow:{settings.stockdb_minute_fallback_enabled}/"
        f"write:{settings.stockdb_minute_write_enabled}"
    )

    logger = logging.getLogger("app.startup")
    if not settings.llm_enabled:
        logger.warning(
            "%s | LLM 未配置：announcement_event / regulatory_risk_suppression "
            "将走关键词兜底（score_method=llm_disabled_keyword），见 §2.1 c。",
            banner,
        )
    else:
        logger.info(banner)


app = FastAPI(title="Q Hunter", lifespan=lifespan)


@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(
    request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": exc.errors()})


app.include_router(api_router)
app.include_router(livermore_router)
app.include_router(workbench_router)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.mount(
    "/livermore/static",
    StaticFiles(directory=STATIC_DIR / "livermore"),
    name="livermore_static",
)


@app.get("/livermore/admin", include_in_schema=False)
@app.get("/livermore/admin/", include_in_schema=False)
def livermore_admin_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "livermore" / "admin.html")


@app.get("/livermore", include_in_schema=False)
@app.get("/livermore/", include_in_schema=False)
def livermore_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "livermore" / "index.html")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
