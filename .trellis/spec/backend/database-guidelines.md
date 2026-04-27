# Database Guidelines

> Database patterns and conventions for this project.

---

## Overview

The backend uses SQLAlchemy ORM with a PostgreSQL/TimescaleDB-compatible database. Database wiring is centralized in `app/db/engine.py`; ORM models are currently centralized in `app/db/models.py`.

Real repository examples:

- `app/db/engine.py` builds the SQLAlchemy engine from `settings.resolved_database_url`, configures pool settings, exposes `SessionLocal`, and initializes schema in `init_db()`.
- `app/db/models.py` defines tables such as `StrategyGroup`, `BacktestRun`, `PaperTradingSession`, `PaperTrade`, and `StrategyGroupCandidateSnapshot`.
- API routes receive sessions via `Depends(get_db)` from `app/core/dependencies.py`.
- Background/provider code opens sessions directly via `SessionLocal`, for example `app/services/backtest_runtime.py` and `app/services/data/gm_provider.py`.

---

## Query Patterns

- API request handlers should use the FastAPI dependency session:

```python
def list_backtest_runs(db: Session = Depends(get_db)) -> BacktestRunListResponse:
    rows = db.query(BacktestRun).order_by(BacktestRun.created_at.desc()).all()
```

Example: `app/api/backtest.py:list_backtest_runs()`.

- Services accept an existing `Session` when they participate in request-level work.
  - Examples: `StrategyGroupService(db)` in `app/api/strategy_groups.py`; `PaperTradingService(db)` in `app/api/paper_trading.py`.
- Background jobs and provider persistence create/close their own sessions with `SessionLocal()` and `finally: db.close()`.
  - Examples: `_run_backtest_job()` and `_mark_run_failed_if_needed()` in `app/services/backtest_runtime.py`; `_persist_security_instruments()` in `app/services/data/gm_provider.py`.
- Commit explicitly after write operations and roll back when catching DB-write exceptions.
  - Example: `app/services/data/gm_provider.py:_persist_security_instruments()` commits after `db.execute(...)`, rolls back on exception, logs a warning, and closes the session.
- Existing code uses both ORM query syntax and raw SQLAlchemy `text()` when PostgreSQL/Timescale-specific upsert/DDL is needed.
  - ORM example: `db.query(PaperPosition).filter(...).all()` in `app/api/paper_trading.py`.
  - Native SQL example: `INSERT ... ON CONFLICT` in `app/services/data/gm_provider.py`.

---

## Migrations

There is currently no Alembic migration directory in this repository. Schema initialization and compatibility upgrades are applied at app startup through `app/db/engine.py:init_db()`.

Current pattern:

- Import `app.db.models` to register ORM mappings.
- Ensure TimescaleDB extension exists with `CREATE EXTENSION IF NOT EXISTS timescaledb`.
- Run `Base.metadata.create_all(bind=engine)`.
- Apply additive compatibility DDL with idempotent SQL such as `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`, `CREATE TABLE IF NOT EXISTS`, and `create_hypertable(..., if_not_exists => TRUE)`.

Real examples in `app/db/engine.py`:

- `ALTER TABLE strategy_groups ADD COLUMN IF NOT EXISTS weight_mode ...`
- `SELECT create_hypertable('backtest_daily_snapshots', 'time', if_not_exists => TRUE)`
- `CREATE TABLE IF NOT EXISTS daily_bars (...)`
- `CREATE INDEX IF NOT EXISTS ix_sgcs_group_date_filter_hash ON strategy_group_candidate_snapshot (...)`

Do not document or add Alembic-style migration steps unless the project actually adopts Alembic in a future task.

---

## Naming Conventions

- Table names are lowercase snake_case, usually plural: `strategy_groups`, `strategy_group_members`, `backtest_runs`, `paper_trades_v2`.
- ORM class names are singular PascalCase: `StrategyGroup`, `StrategyGroupMember`, `BacktestRun`, `PaperTrade`.
- Columns are lowercase snake_case and reflect runtime contracts: `group_id`, `trade_date`, `selection_filter_hash`, `input_manifest`, `provider_manifest`, `error_message`.
- Index names typically use `ix_` prefixes and include table/column intent.
  - Examples: `ix_backtest_runs_group_status`, `ix_bt_trade_run_symbol`, `ix_sgm_group_enabled`, `ix_sgcs_group_date_filter_hash`.
- Unique constraints use descriptive names when contract-critical.
  - Example: `uq_strategy_group_candidate_snapshot_group_date` in `StrategyGroupCandidateSnapshot`.
- JSON fields are common for manifests/snapshots and use `default=dict` or `default=list` in ORM models.
  - Examples: `StrategyGroup.selection_filters`, `BacktestRun.input_manifest`, `StrategyGroupCandidateSnapshot.field_contracts`, `PaperTrade.extra`.

---

## Common Mistakes

- Do not introduce an Alembic migration assumption; startup compatibility DDL is the actual current pattern.
- Do not create ad-hoc SQLAlchemy engines in services. Reuse `engine`, `SessionLocal`, and FastAPI `get_db` patterns from `app/db/engine.py` and `app/core/dependencies.py`.
- Do not forget to close sessions in background/provider code. Existing direct `SessionLocal()` users close in `finally`.
- Do not silently reuse candidate snapshots by `(group_id, trade_date)` alone. `selection_filter_hash` is a candidate fingerprint and must participate in executable snapshot lookup as described below.
- Do not log or expose raw database credentials. Use `settings.masked_database_url` as in `app/api/router.py:get_system_config()`.

---

## Scenario: Strategy Group Candidate Snapshot Fingerprint

### 1. Scope / Trigger
- Trigger: 修改模拟盘候选快照、候选统计 API、daily execute、intraday execute、缓存预热或 `strategy_group_candidate_snapshot` 表结构/查询时，必须遵守本场景。
- Scope: `strategy_group_candidate_snapshot.selection_filter_hash`、`PaperTradingService._get_execution_candidates()`、`_upsert_group_candidate_snapshot()`、`warmup_enabled_group_candidate_snapshots()`、盘中执行与策略组 candidate summary/preview 展示。
- Current-state note: 字段名仍叫 `selection_filter_hash`，但实际语义已经不是“只对 selection_filters 哈希”，而是候选集 fingerprint。

### 2. Signatures
- DB table: `strategy_group_candidate_snapshot`
  - Unique: `(group_id, trade_date)` via `uq_strategy_group_candidate_snapshot_group_date`；现阶段同一策略组同一交易日不支持多 fingerprint 并存。
  - Indexed lookup: `(group_id, trade_date, selection_filter_hash)` 可用于按 fingerprint 精确读取。
  - Key columns: `group_id`, `trade_date`, `selection_filter_hash`, `base_coarse_count`, `execution_candidate_count`, `runtime_candidate_count`, `execution_prefilter_status`, `selection_filter_status`, `market_cap_coverage_summary`, `selection_filter_notes`, `field_contracts`, `candidate_symbols`, `held_symbols`.
- Fingerprint builder: `build_selection_filter_hash(selection_filters: dict[str, Any] | None, *, universe_scope: str | None = None) -> str`.
- Candidate loader: `_get_execution_candidates(group_id, selection_filters=None, *, trade_date=None, prefer_snapshot=False, snapshot_fallback_trade_days=3, snapshot_only=False, universe_scope=None) -> (base_candidates, execution_candidates, execution_prefilter_status, selection_filter_status, market_cap_coverage_summary, selection_filter_notes, field_contracts, used_snapshot_trade_date, stale_snapshot)`.
- Snapshot upsert: `_upsert_group_candidate_snapshot(..., selection_filter_hash, ..., allow_fingerprint_overwrite=False) -> bool`.
- Daily execute call shape: `prefer_snapshot=True`, `snapshot_fallback_trade_days=0`, `snapshot_only=False`.
- Intraday execute call shape: `prefer_snapshot=True`, `snapshot_only=True`, `snapshot_fallback_trade_days=0`.

### 3. Contracts
- `selection_filter_hash` must be treated as candidate fingerprint. Payload must include:
  - normalized `selection_filters` exactly as used by the strategy group;
  - resolved `candidate_source`: explicit `selection_filters.candidate_source` or `settings.default_candidate_source`, lower-cased/trimmed;
  - `universe_scope`, defaulting to `main_board_a_share` when absent;
  - Phase A `execution_prefilter` rule version and parameters, currently version `phase_a_v1_main_board_non_st_10d_liquidity` with rules for main board / non-ST / recent 10 trading-day turnover + amount liquidity prefilter.
- Snapshot read must filter by the current candidate fingerprint. A snapshot generated with a different fingerprint is not a valid candidate source for opening new positions.
- Daily execute only accepts same-day snapshots (`snapshot_fallback_trade_days=0`). If the same-day matching snapshot is missing, daily execute may compute candidates in real time and continue; real-time computation may write/update the same-day snapshot only when there is no fingerprint conflict or overwrite is explicitly allowed by warmup flow.
- Intraday execute is snapshot-only. It must use `snapshot_only=True` and `snapshot_fallback_trade_days=0`; when no same-day matching snapshot exists, it must return empty execution candidates and keep only existing holdings for exit/risk-control evaluation. It must not use stale candidates for new opens, must not run slow real-time candidate calculation, and must not write a new candidate snapshot during intraday execution.
- API summary/preview may fall back to a stale matching snapshot for display, but responses/manifests must expose `used_snapshot_trade_date`, `stale_snapshot`, and `snapshot_missing` semantics so UI/operators can distinguish display fallback from executable intraday candidates.
- Same group/date currently supports one row only. Warmup may intentionally overwrite that row for the current group/date/fingerprint refresh; live execution must not overwrite an existing same-day row with a different fingerprint. Different fingerprints must not be silently reused.

### 4. Validation & Error Matrix
| Condition | Required behavior |
|---|---|
| Same `group_id`/`trade_date`, same fingerprint | Read or update the existing snapshot normally. |
| Same `group_id`/`trade_date`, different fingerprint during live execution | Return/keep current runtime candidates without overwriting snapshot; log warning and add `snapshot_fingerprint_conflict` note. |
| Same-day matching snapshot missing in daily execute | Compute candidates in real time; `used_snapshot_trade_date=None`, `stale_snapshot=False`; same-day snapshot may be created if no fingerprint conflict. |
| Same-day matching snapshot missing in intraday execute | `execution_candidates=[]`, `selection_filter_status="snapshot_missing_readonly"`, `execution_prefilter_status="snapshot_missing"`; only holdings remain in runtime universe. |
| Stale matching snapshot used by API summary/preview | Response must set `used_snapshot_trade_date` to the stale date and `stale_snapshot=True`; display is allowed, executable intraday opens are not. |
| Snapshot exists but fingerprint differs | Treat as missing for this fingerprint; do not use the old candidate list for new opens. |
| `selection_filters.candidate_source` absent | Resolve from `settings.default_candidate_source` before hashing. |
| `universe_scope` absent | Hash with `main_board_a_share` default, matching runtime behavior. |

### 5. Good/Base/Bad Cases
- Good: cache warmup for group 7 on `2026-04-24` builds fingerprint from selection filters + resolved default candidate source + `main_board_a_share` + Phase A version, then writes one snapshot row for `(7, 2026-04-24)`.
- Base: daily execute on `2026-04-24` finds no matching same-day snapshot, computes candidates once in real time, uses those candidates for opens/exits, and records `used_snapshot_trade_date=None` / `stale_snapshot=False` in the runtime manifest.
- Good: intraday execute on `2026-04-24` finds the matching same-day snapshot and evaluates `candidate_symbols ∪ held_symbols`.
- Good: API preview for `2026-04-24` may show `2026-04-23` matching fingerprint data with `used_snapshot_trade_date="2026-04-23"` and `stale_snapshot=True`.
- Bad: intraday execute on `2026-04-24` falls back to `2026-04-23` candidates and opens a new position.
- Bad: group selection filters changed at noon, live execution overwrites the morning snapshot row with a different fingerprint.
- Bad: reading snapshots by `(group_id, trade_date)` only and ignoring `selection_filter_hash`.

### 6. Tests Required
- Unit: `build_selection_filter_hash()` changes when `selection_filters`, resolved/default candidate source, `universe_scope`, or Phase A fingerprint version/rules change; stable for JSON key order changes.
- Unit/integration: `_get_execution_candidates(... prefer_snapshot=True, snapshot_fallback_trade_days=0)` returns only same-day matching snapshots and does not return earlier dates.
- Integration: daily execute with missing same-day snapshot computes candidates in real time and exposes `used_snapshot_trade_date=None`, `stale_snapshot=False`.
- Integration: intraday execute with missing same-day matching snapshot keeps positions only, sets snapshot-missing statuses, and does not call snapshot upsert or slow candidate calculation.
- API: candidate summary/preview stale display includes `used_snapshot_trade_date`, `stale_snapshot`, and `snapshot_missing`/missing semantics.
- Integration: existing same group/date row with different fingerprint is not overwritten by live execution; conflict note/log is produced.

### 7. Wrong vs Correct
#### Wrong
```python
# Uses whatever latest snapshot exists for the group and may open from stale/different candidates.
snapshot = query.filter_by(group_id=group_id).order_by(trade_date.desc()).first()
execution_candidates = snapshot.candidate_symbols
```

#### Correct
```python
fingerprint = build_selection_filter_hash(selection_filters, universe_scope=universe_scope)
snapshot = _get_recent_group_candidate_snapshot(
    group_id,
    trade_date=trade_date,
    fallback_trade_days=0,
    selection_filter_hash=fingerprint,
)
if intraday and snapshot is None:
    execution_candidates = []  # holdings-only runtime; no slow calc, no stale opens
```
