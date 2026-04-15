# Paper Trading Session Heartbeats Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 `paper_trading_sessions.last_executed_at` 拆分为清晰的日终执行时间与盘中心跳时间，避免把日终字段误判为盘中活跃心跳。

**Architecture:** 保留现有日终执行语义，把 `last_executed_at` 重命名为 `last_daily_executed_at`；新增正式列 `last_intraday_tick_at` 承载盘中心跳。数据库迁移沿用 `app/db/engine.py` 的启动时补表策略，不引入 Alembic。

**Tech Stack:** Python 3.13、SQLAlchemy、Pydantic、原生 SQL ALTER TABLE、前端原生 JavaScript

---

## 0. 约束与文件结构

1. 仓库当前无现成测试目录/pytest 配置；本轮以最小范围改动为主，优先做运行级验证和 `lsp_diagnostics` 检查。
2. 不改动 `execute_daily()` 的业务语义，仅重命名字段。
3. 盘中心跳不再只写入 `input_manifest`，同步写正式列。
4. 不提交 git，除非用户后续显式要求。

**Modify:**

- `app/db/models.py` — 重命名 ORM 字段并新增盘中心跳列。
- `app/db/engine.py` — 在 `init_db()` 中补列/兼容旧库字段名。
- `app/schemas/paper_trading.py` — DTO 暴露新字段。
- `app/services/paper_trading_service.py` — 日终执行写入 `last_daily_executed_at`。
- `app/services/paper_trading_intraday.py` — 盘中执行写入 `last_intraday_tick_at`。
- `app/static/app.js` — 最近活跃日期优先读 `last_intraday_tick_at`。

---

### Task 1: 调整 session 字段语义

**Files:**

- Modify: `app/db/models.py`
- Modify: `app/schemas/paper_trading.py`
- Modify: `app/services/paper_trading_service.py`
- Modify: `app/services/paper_trading_intraday.py`
- Modify: `app/static/app.js`

- [ ] 把 ORM/DTO 字段改为 `last_daily_executed_at`，并新增 `last_intraday_tick_at`。
- [ ] 保持 `execute_daily()` 只写日终字段。
- [ ] 在盘中执行结束后写 `last_intraday_tick_at`，同时保留 `input_manifest.last_intraday_tick_at` 兼容值。
- [ ] 前端“活跃日期”优先使用 `last_intraday_tick_at`，再回退 `updated_at`、`last_daily_executed_at`。

---

### Task 2: 兼容旧数据库结构

**Files:**

- Modify: `app/db/engine.py`

- [ ] 在 `init_db()` 中新增 `ALTER TABLE paper_trading_sessions RENAME COLUMN IF EXISTS ...` 兼容旧字段名。
- [ ] 在 `init_db()` 中新增 `ADD COLUMN IF NOT EXISTS last_intraday_tick_at TIMESTAMPTZ`。

---

### Task 3: 最小验证

**Files:**

- Modify: `app/db/models.py`
- Modify: `app/db/engine.py`
- Modify: `app/schemas/paper_trading.py`
- Modify: `app/services/paper_trading_service.py`
- Modify: `app/services/paper_trading_intraday.py`
- Modify: `app/static/app.js`

- [ ] 运行 `lsp_diagnostics` 检查编辑后的 Python/JS 文件。
- [ ] 用静态搜索确认仓库内不再依赖 `last_executed_at`。
- [ ] 汇报变更范围、迁移策略和剩余风险。
