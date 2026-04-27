# Logging Guidelines

> Actual logging conventions used by the backend.

---

## Overview

The project uses Python's standard `logging` module. Logging is configured in `app/main.py:_configure_logging()` to write application logs to stdout with this format:

```text
%(asctime)s | %(levelname)-7s | %(name)s | %(message)s
```

Application loggers `app` and `paper_trading` are set to `INFO`. Individual modules create loggers with either `logging.getLogger(__name__)` or a stable subsystem name.

Real examples:

- `app/api/paper_trading.py`: `logger = logging.getLogger(__name__)`
- `app/services/backtest_runtime.py`: `logger = logging.getLogger("backtest.runtime")`
- `app/services/data/gm_provider.py`: `logger = logging.getLogger("data.gm_provider")`
- `app/services/strategy_group_service.py`: `logger = logging.getLogger("strategy_group_service")`

---

## Log Levels

- `logger.info(...)`: normal lifecycle or operator-relevant state changes.
  - Examples: `app/services/backtest_runtime.py` logs stale backtest recovery and re-enqueue events; `app/services/strategy_group_service.py` logs HS300 candidate counts.
- `logger.warning(...)`: degraded but recoverable behavior, missing provider data, bridge sub-call failures, or snapshot conflicts.
  - Examples: `app/api/router.py:bridge_health_proxy()` logs bridge account/terminal sub-call failures as warnings; `app/services/data/gm_provider.py` logs DB persistence failures as warnings.
- `logger.exception(...)`: unexpected exceptions where traceback is useful and the caller/background state is being marked failed or degraded.
  - Examples: `app/services/backtest_runtime.py` logs broken process pools and background task exceptions; `app/api/paper_trading.py:create_session()` logs failed initial daily execution.

---

## Message Style

- Both Chinese and English messages exist; operator-facing trading/runtime logs are often Chinese.
- Prefer parameterized logging instead of f-strings when values are separate fields:

```python
logger.info("回测任务已重新入队 | run_id=%s", run.id)
logger.warning("bridge account snapshot failed: %s", acct_exc)
```

- Existing logs often include compact key/value fields in the message body: `run_id=%s`, `session_id=%s`, `trade_date=%s`.
- Use stable logger names for subsystem background services when useful (`backtest.runtime`, `data.gm_provider`) so operators can filter logs.

---

## What to Log

- Startup/runtime lifecycle failures and recovery:
  - `app/services/backtest_runtime.py` logs stale run reconciliation, process-pool recovery, re-enqueue success/failure.
- Paper-trading scheduler and execution anomalies:
  - `app/api/paper_trading.py` logs failed initial `execute_daily` with `session_id` and `trade_date`.
- Data-source degradation:
  - `app/services/data/gm_provider.py` logs failed DB persistence or unavailable upstream data.
- Bridge proxy partial failures:
  - `app/api/router.py` logs account or terminal health sub-call failures while still returning the available health payload.
- Candidate snapshot fingerprint conflicts or missing executable snapshots must be visible in logs/notes, matching the database guideline scenario.

---

## What NOT to Log

- Do not log raw credentials, bearer tokens, or full unmasked database URLs.
  - Example to follow: `app/core/config.py:_mask_database_url()` masks passwords, and `app/api/router.py:get_system_config()` exposes `gmtrade_bridge_has_token` as a boolean instead of the token value.
- Do not log full account/position/trade payloads unless a specific runtime path already stores sanitized manifests; prefer IDs and summary counts.
- Do not log large candidate symbol arrays at high frequency. Existing candidate summary paths expose counts and statuses (`base_coarse_count`, `execution_candidate_count`, `runtime_candidate_count`) rather than dumping every symbol into logs.
