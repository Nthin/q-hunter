from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.router import api_router
from app.db.base import Base, engine, ensure_runtime_schema
from app.db.models import EventInstance
from app.services.event_source_adapters import init_default_event_sources

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    _ = EventInstance
    Base.metadata.create_all(bind=engine)
    ensure_runtime_schema()
    init_default_event_sources()
    yield


app = FastAPI(title="Quan Omission Seeker", lifespan=lifespan)
app.include_router(api_router)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
