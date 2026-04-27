# Quality Guidelines

> Current backend quality standards inferred from the repository's actual code.

---

## Overview

This repository is a FastAPI + SQLAlchemy + Pydantic codebase focused on A-share strategy groups, backtests, and paper trading. Quality work should preserve existing runtime contracts and avoid broad rewrites.

Important current-state facts:

- Python target is `>=3.13` and dependency management uses `uv` (`pyproject.toml`, `uv.lock`).
- The repository currently has no broad automated test suite (`README.md` states this explicitly).
- Backend/user-facing API messages and UI labels are commonly Chinese.
- Backtest and paper-trading candidate execution must remain scoped to Shanghai/Shenzhen main-board A-shares unless an existing code path explicitly supports another source such as HS300.

---

## Forbidden Patterns

- Do not invent a new architecture layer or framework for small changes. Follow the existing API → service → DB/domain split.
  - Examples to follow: `app/api/strategy_groups.py` delegates to `app/services/strategy_group_service.py`; `app/api/backtest.py` delegates to `app/services/backtest_service.py` and `app/services/backtest_runtime.py`.
- Do not read environment variables directly from business code. Use `settings` from `app/core/config.py`.
- Do not bypass `SessionLocal`/`get_db` patterns with ad-hoc database engines.
  - API routes use `Depends(get_db)` from `app/core/dependencies.py`; background/provider code uses `SessionLocal` from `app/db/engine.py`.
- Do not use stale or mismatched strategy group candidate snapshots for live opens. Follow the fingerprint scenario in `database-guidelines.md`.
- Do not broaden the executable universe beyond the existing main-board A-share rules without a specific task and supporting data-contract changes.
  - Existing helpers include `MAIN_BOARD_ALLOWLIST`, `classify_board()`, and `filter_coarse_candidates()` in `app/services/strategy_runtime.py` and related service paths.
- Do not add test files or documentation-only artifacts during implementation unless the task explicitly asks for them.

---

## Required Patterns

- Keep route handlers thin. Validate request-level concerns, call a service, map service errors to HTTP responses, and return Pydantic DTOs.
  - Example: `app/api/strategy_groups.py:create_strategy_group()` calls `StrategyGroupService.create_group()` and returns `StrategyGroupDTO`.
- Use `response_model` for stable API DTOs.
  - Examples: `BacktestRunListResponse` in `app/api/backtest.py`, `PaperTradingSessionDTO` in `app/api/paper_trading.py`, `StrategyGroupCandidateSummaryResponse` in `app/api/strategy_groups.py`.
- Preserve observable runtime fields when changing execution flows.
  - Examples: backtest fields such as `status`, `stage`, `progress_pct`, `error_message`; candidate snapshot fields such as `used_snapshot_trade_date`, `stale_snapshot`, `snapshot_missing` semantics in service/API payloads.
- Use explicit Chinese detail strings for operator/user-facing API errors where existing endpoints do so.
- For external data/source changes, verify available stable fields before using them in execution filters. The repo already models data-contract status and degradation through `field_contracts`, `selection_filter_status`, and `market_cap_coverage_summary` in strategy-group candidate paths.

---

## Testing and Verification Expectations

The current repository does not have a broad automated test suite, so do not claim a mandatory test policy that does not exist. For code changes, prefer lightweight, scope-appropriate checks requested by the task, such as:

- Python syntax/compile checks for touched modules when code changes are made.
- Focused lint/type checks only if the task asks for them or the project workflow explicitly requires them.
- Manual contract checks against existing paths for documentation-only changes.

For this bootstrap guideline task, modifying `.trellis/spec/backend/*.md` and the task PRD only requires lightweight file/content inspection, not running tests.

---

## Code Review Checklist

- Does the change touch only the intended layer and preserve the API → service → DB/domain separation?
- Are real existing paths used when documenting or following conventions (`app/api/...`, `app/services/...`, `app/db/...`)?
- Are database compatibility changes placed in the existing model/init pattern rather than a non-existent migration framework?
- Are API errors mapped to 400/404/500 consistently with current route handlers?
- Are logs parameterized and free of secrets/tokens/full database URLs?
- For backtest/paper-trading/candidate changes, are main-board A-share scope, snapshot fingerprint behavior, and runtime observability preserved?
