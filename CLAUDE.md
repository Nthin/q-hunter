# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目概述

Q Hunter — A 股量化策略研究工作台。核心流程：**内置策略库 → 策略组组合 → 历史回测 → 模拟交易追踪**。

技术栈：FastAPI + SQLAlchemy + Pydantic + TimescaleDB + Redis，Python ≥ 3.13，依赖管理使用 `uv`。

## 常用命令

```bash
# 启动基础设施（TimescaleDB + Redis）
docker compose up -d

# 安装依赖
uv sync

# 启动服务（启动时自动建表、创建 hypertable、启动回测运行时和模拟盘调度器）
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000

# Lint（项目使用 ruff）
uv run ruff check app/
uv run ruff format app/
```

无自动化测试套件。

## 架构概要

### 分层结构

```
app/main.py              ← FastAPI 入口 + lifespan 管理
app/api/                 ← HTTP 路由层（router.py 聚合，按资源拆分子模块）
app/schemas/             ← Pydantic 请求/响应模型
app/services/            ← 业务服务层（回测、模拟交易、策略组、数据 Provider）
app/domain/              ← 领域层（策略 + 因子，纯计算，不依赖外部 IO）
app/db/                  ← SQLAlchemy ORM 模型 + 引擎（Base 定义在 engine.py）
app/core/                ← 配置（pydantic-settings，读 .env）+ 依赖注入
app/static/              ← 内置前端工作台（单页，HTML/CSS/JS）
```

### 策略体系

- **注册表**：`app/domain/strategies/registry.py` — 单例 `StrategyRegistry`，管理 17 个内置策略的元数据与实例
- **两大类别**：Hunt（猎机，8 个）捕获交易机会 / Avoid（规避，5 个）识别风险
- **状态**：13 个 enabled + 4 个 experimental（依赖 tick_data，当前不可执行）
- **策略协议**：`StrategyProtocol.evaluate(ctx, symbol) -> StrategyResult`，所有策略统一接口
- **信号聚合**：`signal_aggregator.py` — avoid 优先阻断 → hunt 加权评分 → 阈值判定 → ActionVerdict

### 因子体系

- 因子注册分派在 `app/domain/factors/__init__.py`（`compute_factor` 函数）
- 五类因子：technical / price_volume / momentum / order_flow / event
- `FactorContext` 封装原始数据引用，`FactorCache` 单次运行内去重缓存
- 策略通过 `StrategyContext.get_factor(name)` 按需计算并缓存

### 数据服务

- Provider 基类协议：`MarketDataProvider` 和 `EventProvider`（在 `provider_base.py`）
- 实现：AkShare（日线/北向/龙虎榜）、BaoStock（5分钟线→TimescaleDB）、iTick、CnInfo（公告）
- 三级缓存：内存 dict → Redis（优先）→ 磁盘 Parquet/JSON（降级）→ TimescaleDB 分钟线持久化
- LLM 评分：`llm_scorer.py`，OpenAI 兼容协议，可通过 `llm_provider_type` 配置开关

### 回测与模拟交易

- 回测：`backtest_service.py` + `backtest_runtime.py`（后台线程池异步执行），1m bar-by-bar 回放
- 模拟交易：`paper_trading_service.py` + `paper_trading_scheduler.py`（定时调度）
- 外部执行：`bridge_adapter.py` → 独立部署的 `gmtrade_bridge/` HTTP 服务

### 数据库

- TimescaleDB（PostgreSQL 兼容），3 个 hypertable：`backtest_daily_snapshots`、`paper_daily_snapshots`、`minute_bars`
- 所有 ORM 模型在 `app/db/models.py`，Base 在 `app/db/engine.py`
- 依赖注入：`app/core/dependencies.py` 提供 `get_db()` 作为 FastAPI Depends

### 配置

- `app/core/config.py` 使用 pydantic-settings，从项目根目录 `.env` 读取环境变量
- 关键配置项：`DATABASE_URL`、`REDIS_*`、`LLM_*`、`GMTRADE_BRIDGE_*`
- Docker 基础设施配置在 `docker-compose.yaml`（TimescaleDB + Redis）

## 关键约定

- 策略状态冻结：不可在运行时变更策略的 enabled/experimental 状态
- 策略不得绕过 `StrategyContext` 直接查询数据 provider
- 只允许 enabled 策略入组，不开放策略级 `params_override`
- 全局单例模式：`get_registry()`、`get_disk_cache()` 等使用模块级惰性单例
