import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

import app.db.models as _db_models  # noqa: F401
from app.api.router import api_router
from app.core.config import settings
from app.db.base import Base, engine, ensure_runtime_schema
from app.services.event_source_adapters import init_default_event_sources
from app.services.strategy_seed_service import StrategySeedService

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    Base.metadata.create_all(bind=engine)
    ensure_runtime_schema()
    init_default_event_sources()
    StrategySeedService().seed_builtin_registry()

    poll_task = None
    if settings.myquant_status_poll_enabled:
        from app.services.myquant_status_poller import start_polling
        poll_task = asyncio.create_task(
            start_polling(interval=settings.myquant_status_poll_interval_seconds)
        )

    yield

    if poll_task is not None:
        poll_task.cancel()


app = FastAPI(title="Quan Omission Seeker", lifespan=lifespan)
app.include_router(api_router)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
