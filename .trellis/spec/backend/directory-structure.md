# Directory Structure

> Actual backend layout and placement conventions in this repository.

---

## Overview

The backend is a single FastAPI application under `app/`, with a separate HTTP bridge service under `gmtrade_bridge/`. New backend work should extend the existing layered layout instead of introducing a new top-level backend package.

The current runtime story is documented by real code paths such as `app/main.py`, `app/api/router.py`, `app/services/paper_trading_service.py`, and `app/db/models.py`.

---

## Directory Layout

```text
app/
├── main.py                         # FastAPI app, lifespan startup/shutdown, static index, health check
├── api/                            # HTTP routers, grouped by business area
│   ├── router.py                   # /api aggregate router and system/bridge endpoints
│   ├── backtest.py                 # /api/backtests endpoints
│   ├── paper_trading.py            # /api/paper-trading endpoints
│   └── strategy_groups.py          # /api/strategy-groups and /api/market-universe endpoints
├── core/                           # configuration and FastAPI dependencies
│   ├── config.py                   # pydantic-settings Settings
│   └── dependencies.py             # get_db dependency
├── db/                             # SQLAlchemy engine, session, and ORM models
│   ├── engine.py                   # engine, SessionLocal, init_db DDL compatibility layer
│   └── models.py                   # all current SQLAlchemy ORM models
├── domain/                         # domain enums, factors, and strategy registry/implementations
│   ├── factors/                    # technical, price/volume, momentum, order-flow, event factors
│   └── strategies/                 # base types, registry, hunt/avoid strategies
├── schemas/                        # Pydantic request/response DTOs
├── services/                       # business logic and integrations
│   ├── backtest_service.py         # backtest engine
│   ├── backtest_runtime.py         # background process runtime for backtests
│   ├── paper_trading_service.py    # paper-trading business logic
│   ├── strategy_group_service.py   # strategy-group CRUD/candidate summaries
│   └── data/                       # provider implementations: AkShare, BaoStock, GM, iTick, events
└── static/                         # bundled SPA/workbench frontend assets
gmtrade_bridge/                     # independent HTTP bridge service for gmtrade integration
config/                             # runtime environment config files
docs/                               # design/reference docs, not runtime code
```

---

## Module Organization

- Put HTTP request handling in `app/api/`. Routers use `APIRouter(prefix=..., tags=[...])`, then get mounted by `app/api/router.py` under `/api`.
  - Examples: `app/api/backtest.py`, `app/api/paper_trading.py`, `app/api/strategy_groups.py`.
- Put business rules in `app/services/`, not directly in route handlers.
  - Examples: `app/api/strategy_groups.py` delegates CRUD/candidate work to `StrategyGroupService` in `app/services/strategy_group_service.py`; `app/api/paper_trading.py` delegates session execution to `PaperTradingService` in `app/services/paper_trading_service.py`.
- Put database session wiring and model definitions in `app/db/`.
  - `app/db/engine.py` owns `engine`, `SessionLocal`, `get_db_session()`, and `init_db()`.
  - `app/db/models.py` currently contains all ORM classes, including `StrategyGroup`, `BacktestRun`, `PaperTradingSession`, and `StrategyGroupCandidateSnapshot`.
- Put Pydantic DTO contracts in `app/schemas/`; route handlers should use `response_model` when the response has a stable schema.
  - Examples: `app/schemas/backtest.py`, `app/schemas/paper_trading.py`, `app/schemas/strategy.py`.
- Put reusable trading-domain concepts under `app/domain/`.
  - Strategy registry: `app/domain/strategies/registry.py`.
  - Strategy implementations: `app/domain/strategies/hunt/` and `app/domain/strategies/avoid/`.
  - Factor functions: `app/domain/factors/technical.py`, `app/domain/factors/price_volume.py`.
- Keep `gmtrade_bridge/` separate. Main app code calls it through adapters such as `app/services/bridge_adapter.py`; do not mix bridge server routes into `app/api/`.

---

## Naming Conventions

- Python modules use snake_case: `paper_trading_service.py`, `strategy_group_service.py`, `cache_warmup_service.py`.
- Router files are named after the API business area: `backtest.py`, `paper_trading.py`, `strategy_groups.py`.
- Service classes use `*Service` names when they carry business workflows: `BacktestEngine`, `PaperTradingService`, `StrategyGroupService`.
- Pydantic DTOs use explicit suffixes found in the repo: `*Payload`, `*DTO`, `*Response`, `*ListResponse`.
  - Examples: `BacktestCreatePayload`, `PaperTradingSessionDTO`, `StrategyGroupCandidateSummaryResponse`.
- Database models use singular domain names mapped to existing plural table names.
  - Examples: `StrategyGroup.__tablename__ = "strategy_groups"`, `PaperTrade.__tablename__ = "paper_trades_v2"`.

---

## Examples to Follow

- API-to-service split: `app/api/strategy_groups.py` + `app/services/strategy_group_service.py`.
- Background runtime split: `app/api/backtest.py` creates/enqueues runs, while `app/services/backtest_runtime.py` owns process-pool execution and stale-run reconciliation.
- Provider integration: `app/services/data/gm_provider.py` wraps `BridgeAdapter` and returns provider-shaped results rather than leaking raw bridge calls throughout the app.
- Central settings: `app/core/config.py` reads `.env` via `pydantic-settings`; downstream code imports `settings` instead of reading environment variables directly.

---

## Patterns to Avoid

- Do not add a second ORM model registry outside `app/db/models.py` unless a future refactor explicitly splits models.
- Do not place slow trading or data-provider logic inside route handlers; existing routes are thin wrappers around services.
- Do not put backend runtime code under `docs/` or `app/static/`; those paths are documentation and frontend assets respectively.
