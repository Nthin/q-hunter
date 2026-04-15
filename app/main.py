import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.backtest import format_backtest_validation_error
from app.api.router import api_router
from app.db.engine import init_db
from app.services.backtest_runtime import (
    shutdown_backtest_runtime,
    start_backtest_runtime,
)
from app.services.cache_warmup_service import (
    shutdown_cache_scheduler,
    start_cache_scheduler,
)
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
    for name in ("app", "paper_trading"):
        lg = logging.getLogger(name)
        lg.setLevel(logging.INFO)


_configure_logging()

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    start_backtest_runtime()
    start_paper_trading_scheduler()
    start_cache_scheduler()
    try:
        yield
    finally:
        shutdown_cache_scheduler()
        shutdown_paper_trading_scheduler()
        shutdown_backtest_runtime()


app = FastAPI(title="Q Hunter", lifespan=lifespan)


@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(
    request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    if request.method == "POST" and request.url.path == "/backtests":
        return JSONResponse(
            status_code=400,
            content={"detail": format_backtest_validation_error(exc.errors())},
        )
    return JSONResponse(status_code=422, content={"detail": exc.errors()})


app.include_router(api_router)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
