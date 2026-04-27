# Error Handling

> Actual error handling conventions used by the FastAPI backend.

---

## Overview

The repository primarily uses standard Python exceptions inside services and translates them to FastAPI `HTTPException` at the API boundary. There is no central custom error class hierarchy today.

Real examples:

- `app/api/backtest.py:create_backtest_run()` catches `ValueError` as a 400 and unexpected exceptions as a 500 with a Chinese detail string.
- `app/api/strategy_groups.py` maps missing resources to 404 by inspecting service `ValueError` messages containing `不存在`.
- `app/main.py` registers a `RequestValidationError` handler and returns FastAPI-style `{"detail": ...}` responses.

---

## Error Types

- **Validation/business errors:** services raise `ValueError`; API handlers convert these to `HTTPException(status_code=400, detail=str(exc))` unless the case is a missing resource.
  - Examples: `app/api/strategy_groups.py`, `app/api/paper_trading.py`.
- **Not-found errors:** route handlers raise `HTTPException(status_code=404, detail="...")` when `db.get(...)` returns `None` or service messages indicate missing entities.
  - Examples: `app/api/backtest.py:get_backtest_run()`, `app/api/strategy_groups.py:get_strategy_group()`.
- **Runtime/background errors:** background services log exceptions and persist status/error fields where applicable.
  - Example: `app/services/backtest_runtime.py` calls `_mark_run_failed_if_needed()` and writes `BacktestRun.status = "failed"`, `stage = "failed"`, and `error_message`.
- **External provider/bridge degradation:** provider code often catches exceptions, rolls back if a DB write was attempted, logs a warning, and returns unavailable/degraded provider results rather than crashing callers.
  - Example: `app/services/data/gm_provider.py:_persist_security_instruments()` rolls back and logs `security_instruments 落库失败`.

---

## Error Handling Patterns

Use the existing API-boundary pattern:

```python
try:
    group = svc.update_group(group_id, payload)
except ValueError as exc:
    detail = str(exc)
    if "不存在" in detail:
        raise HTTPException(status_code=404, detail=detail) from exc
    raise HTTPException(status_code=400, detail=detail) from exc
```

Examples in the repo: `app/api/strategy_groups.py:update_strategy_group()` and `app/api/strategy_groups.py:get_strategy_group_candidate_preview()`.

For request DTO validation, keep the response body shape compatible with FastAPI `detail`:

```python
return JSONResponse(status_code=422, content={"detail": exc.errors()})
```

Example: `app/main.py:request_validation_exception_handler()`.

For background tasks, do not let failures disappear silently. Mark the affected DB run/session failed when the model supports it and include the exception type/message in the persisted error field.

Example: `app/services/backtest_runtime.py:_handle_done()` logs the exception and calls `_mark_run_failed_if_needed()`.

---

## API Error Responses

- API errors use `HTTPException` with a plain `detail` string in Chinese for user/operator-facing messages.
  - Examples: `回测记录 {run_id} 不存在`, `策略组 {group_id} 不存在`, `group_ids 必须为逗号分隔的整数列表`.
- FastAPI validation errors return `{"detail": exc.errors()}` with status 422 by default.
- The backtest create validation path has a special Chinese message formatter in `app/api/backtest.py:format_backtest_validation_error()` and `app/main.py`.

---

## Common Mistakes to Avoid

- Do not expose raw stack traces in API `detail`; existing handlers use human-readable Chinese messages.
- Do not catch `Exception` and ignore it. If a failure is intentionally non-fatal, log it and write an observable manifest/error field when available.
  - Example to follow: `app/api/paper_trading.py:create_session()` logs initial `execute_daily` failure, stores `initial_execute_error` in `session.input_manifest`, commits, then still returns the created session.
- Do not convert all service errors to 500. Existing business validation errors are generally 400, while missing entities are 404.
- Do not use stale/different candidate snapshots for execution error recovery. The strategy-group candidate snapshot fingerprint contract in `database-guidelines.md` controls that behavior.
