# Bootstrap guidelines scan

## Existing convention docs

- `AGENTS.md`: Trellis initialization guidance only; no concrete backend coding conventions.
- `pyproject.toml`: project metadata/dependencies and pytest `pythonpath = ["."]`; no concrete backend coding conventions.
- `README.md`: describes runtime architecture, main directories, database/runtime components, and current quality notes.

## Backend structure observed

- Layered FastAPI backend under `app/`:
  - `app/main.py`: application entry point.
  - `app/api/`: HTTP routers, one file per business area. Examples: `app/api/backtest.py`, `app/api/paper_trading.py`, `app/api/strategy_groups.py`.
  - `app/core/`: configuration/dependencies.
  - `app/db/`: database engine/session/model layer. Examples: `app/db/engine.py`, `app/db/models.py`.
  - `app/domain/`: domain constants, factors, and strategies.
  - `app/services/`: business services and provider integrations. Examples: `app/services/backtest_service.py`, `app/services/backtest_runtime.py`, `app/services/data/gm_provider.py`, `app/services/data/akshare_provider.py`.
  - `app/schemas/`: Pydantic request/response DTOs.
  - `app/static/`: static SPA frontend files.
- `gmtrade_bridge/` is a separate bridge service; `config/` and `docs/` contain runtime configuration and design/reference material.

## Database patterns observed

- SQLAlchemy ORM models live in `app/db/models.py`.
- Sessions are acquired through `app/db/engine.py:get_db_session()`.
- There is no Alembic migration directory. Schema compatibility changes are applied in `app/db/engine.py:init_db()` using `Base.metadata.create_all()` plus native SQL `ALTER TABLE`/index DDL.
- Database is PostgreSQL/Timescale-compatible in deployment; README references TimescaleDB and default local PostgreSQL connection.

## API/error handling patterns observed

- FastAPI routers use `APIRouter` and decorators such as `@router.get`, `@router.post`, `@router.put`, `@router.delete`.
- API responses should use Pydantic schema classes through `response_model` when a stable DTO exists.
- Route-level errors commonly raise `HTTPException(status_code=..., detail=...)`. Examples: `app/api/backtest.py`, `app/api/paper_trading.py`, `app/api/strategy_groups.py`.

## Logging patterns observed

- Uses Python standard `logging` module.
- Modules define `logger = logging.getLogger(__name__)` or a dedicated logger name.
- Common levels are `info`, `warning`, and `exception`. Examples: `app/services/backtest_runtime.py`, `app/api/router.py`, `app/services/data/gm_provider.py`.

## Quality constraints observed

- Document actual repository behavior rather than aspirational rules.
- No broad automated test suite was found during scan; do not invent a mandatory test policy that does not match the repo.
- User-facing frontend labels and descriptions must be Chinese.
- Backtest and paper-trading universe filtering must remain strictly scoped to Shanghai/Shenzhen main-board A-shares; exclude ChiNext, STAR Market, and BSE.
- New filters/data-source conditions must be verified against stable available data before entering execution paths.
