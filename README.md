# Quan Omission Seeker

当前仓库是一个基于 **FastAPI + SQLAlchemy + Pydantic** 的 A 股量化事件研究工作台。现阶段实现聚焦于：

- 从 CSV tick 数据中识别疑似程序化交易事件
- 基于事件生成风险评分、策略提示和策略模板
- 对事件执行纸面交易回放与资金池快照汇总
- 将当前事件提交到外部模拟盘链路
- 通过内置静态页面统一查看事件、策略、回放与模拟盘状态

项目不是一个通用量化平台，也不是完整的生产级交易系统；当前更接近 **围绕事件识别 -> 策略匹配 -> 模拟执行 -> 结果回看** 的 MVP 工作台。

## 当前实现范围

### 1. 数据摄取与事件生成

- 入口脚本：`app/scripts/run_ingest.py`
- 输入源：一个或多个 CSV 文件，或包含 CSV 的目录
- 可选补充：`--sector-map` 指定 `symbol,sector` 映射 CSV
- 当前固定窗口：`120` 秒
- 当前必需列：
  - `ts`
  - `symbol`
  - `bid_px_1`
  - `bid_vol_1`
  - `ask_px_1`
  - `ask_vol_1`
  - `last_px`
  - `last_vol`
- 数据质量状态：`ok`、`bad_tick`、`missing_column`、`sparse_window`
- 当前事件类型：
  - `book_flicker`
  - `imbalance_spike`
  - `trade_intensity_spike`

说明：`app/services/pipeline_runner.py` 当前只负责把事件候选入库，不会在导入后自动重建纸面交易链路。

### 2. 模型、信号与策略

- 基线模型：`app/services/baseline_model.py`
  - 默认 artifact 路径：`artifacts/baseline_artifact.json`
  - 支持环境变量：`BASELINE_ARTIFACT_PATH`
  - 若 artifact 缺失，会回退到内置默认权重
- LOB 模型：`app/services/lob_model.py`
  - 当前为降级占位实现
  - 返回状态为 `degraded`
  - 默认消息为 `not configured`
- 事件信号：`app/services/signal_service.py`
  - 生成 `risk_score`
  - 生成 `algo_intensity_score`
  - 生成 `toxicity_score`
  - 生成 `policy_hint`（`ALLOW / THROTTLE / DEFER / BLOCK`）
- 策略服务：`app/services/strategy_service.py`
  - 生成操作画像、策略家族、策略模板、目标仓位、延迟、持有时长、edge 和 rationale

### 3. 纸面交易、资金池与演示数据

- 纸面交易服务：`app/services/paper_trading_service.py`
  - 生成事件级决策与回放点
  - 生成 `PaperPortfolioSnapshot`
- 仪表盘汇总：`app/services/dashboard_service.py`
  - 汇总事件数量、主导画像、策略模板、收益、胜率、回撤、资金池权益等
- MVP 演示数据：`app/services/mvp_bootstrap_service.py`
  - `POST /api/mvp/bootstrap` 会生成演示窗口、事件、纸面交易和资金池快照
  - `POST /api/mvp/backfill-strategy-metadata` 用于回填历史策略元数据

### 4. 外部模拟盘接入

- 核心入口：`app/api/simulator.py`
- 默认 provider 语义：`gmtrade_simulator`
- 当前主项目 Python 版本要求：`>=3.13`
- gmtrade 官方 wheel 当前并不覆盖主项目运行环境，因此仓库内提供了 HTTP bridge fallback 路径
- 内置 bridge demo：`app/simulator_bridge_demo.py`
  - `GET /bridge-demo/health`
  - `GET /bridge-demo/account`
  - `POST /bridge-demo/orders`

当前开发/演示链路默认走：

- provider：`gmtrade_simulator`
- base_url：`http://127.0.0.1:8000/bridge-demo`
- 适配器：HTTP bridge fallback

更详细的接入说明见：`docs/handoff-gmtrade-simulator-integration.md`。

### 5. 前端工作台

- 根路径 `/` 直接返回 `app/static/index.html`
- 静态资源挂载于 `/static`
- 页面当前包含两个主视图：
  - 主工作台
  - 设置与接入
- 页面当前聚合的信息区域包括：
  - 事件池与筛选
  - 事件识别
  - 策略评估
  - 事件模拟
  - 资金池结算
  - 模型解释
  - 外部模拟盘状态
  - 连接日志
  - 账户快照
  - 最新委托与委托历史

## 运行方式

### 依赖与环境

- Python：`>=3.13`
- 依赖管理：`uv` + `uv.lock`
- 默认数据库：SQLite，路径为 `data/mvp.sqlite3`
- 可通过项目根目录 `.env` 中的 `DATABASE_URL` 覆盖数据库连接

当使用 SQLite 时，`app/db/base.py` 会自动创建 `data/` 目录，并在运行时补齐部分历史 schema 字段。

### 启动服务

```bash
uv sync
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

启动后可访问：

- 工作台：`http://127.0.0.1:8000/`
- 健康检查：`http://127.0.0.1:8000/health`

### 可选脚本

单独建表：

```bash
uv run python app/scripts/init_db.py
```

导入 CSV 并生成事件：

```bash
uv run python app/scripts/run_ingest.py <csv 文件或目录> [--sector-map <sector-map.csv>]
```

## 主要 HTTP 接口

### 基础入口

- `GET /`
- `GET /health`

### 事件与信号

- `GET /api/events`
- `GET /api/events/{event_id}`
- `GET /api/signals/from-event/{event_id}`

### 仪表盘与纸面交易

- `GET /api/dashboard/summary`
- `GET /api/paper-trading/events/{event_id}`

### MVP 数据

- `POST /api/mvp/bootstrap`
- `POST /api/mvp/backfill-strategy-metadata`

### 模拟盘接入

- `GET /api/simulator/state`
- `GET /api/simulator/connection-logs`
- `GET /api/simulator/orders`
- `GET /api/simulator/events/{event_id}`
- `POST /api/simulator/configure`
- `POST /api/simulator/test-connection`
- `POST /api/simulator/sync-account`
- `POST /api/simulator/events/{event_id}/submit`

### 本地 bridge demo

- `GET /bridge-demo/health`
- `GET /bridge-demo/account`
- `POST /bridge-demo/orders`

## 目录速览

- `app/main.py`：FastAPI 主入口
- `app/api/`：HTTP API 路由
- `app/services/`：事件、模型、策略、纸面交易、模拟盘等核心逻辑
- `app/db/`：数据库引擎、模型与运行时 schema 处理
- `app/schemas/`：请求/响应与领域结构
- `app/scripts/`：数据导入与初始化脚本
- `app/static/`：内置工作台页面
- `docs/handoff-gmtrade-simulator-integration.md`：模拟盘接入现状说明
- `docs/deep-research-report.md`：历史研究归档与当前实现对照

## 当前限制

- 当前只支持基于 CSV 的离线导入，不包含真实实时行情接入
- LOB 模型尚未接入真实模型推理能力，当前为降级占位
- `run_ingest.py` 当前只负责事件入库，不自动重建完整纸面交易结果
- gmtrade 原生链路受 Python 版本兼容性影响，当前默认演示路径是本地 HTTP bridge fallback
- 仓库当前没有成体系的自动化测试套件与构建流水线说明
