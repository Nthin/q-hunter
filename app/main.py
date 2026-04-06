from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.router import api_router
from app.db.engine import init_db
from app.services.backtest_runtime import shutdown_backtest_runtime, start_backtest_runtime
from app.services.cache_warmup_service import shutdown_cache_scheduler, start_cache_scheduler
from app.services.paper_trading_scheduler import (
    shutdown_paper_trading_scheduler,
    start_paper_trading_scheduler,
)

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
app.include_router(api_router)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
