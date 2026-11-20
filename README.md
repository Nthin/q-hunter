# Q Hunter

基于 **FastAPI + SQLAlchemy + Pydantic** 的 A 股量化策略研究工作台。当前系统聚焦于：

- 内置策略库：18 个预定义策略（hunt 猎机 + avoid 规避），支持只读查询
- 策略组管理：将多个策略组合为策略组，支持完整 CRUD 与成员管理
- 模拟交易：创建模拟交易会话，支持每日执行、持仓同步与对账
- 通过 gmtrade_bridge 对接外部仿真交易执行环境
- 内置静态工作台页面，统一查看策略与模拟交易状态

项目的核心故事线是：**内置策略库 → 策略组组合 → 模拟交易实测 → 收益追踪**（历史回测链路已下线，见
`docs/common/architecture.md` 顶部说明；零星重放需求可在脚本层手工驱动 `paper_trading_daily.execute_daily`）。

## 系统架构

### 1. 内置策略库

- 策略注册表：`app/domain/strategies/registry.py`
- 当前共 18 个内置策略，状态为 17 个 enabled + 1 个 disabled（northbound_flow 已退役）
- 策略分为两大类：
  - **Hunt（猎机）**：捕获交易机会，包括尾盘量价延续、竞价延续、隐蔽吸筹、指数调仓流入、
    主力资金趋势跟随、板块龙头扩散、公告事件驱动、北向资金跟踪、龙虎榜强势跟踪
  - **Avoid（规避）**：识别并规避风险，包括假突破陷阱规避、高位出货背离规避、拥挤动量末端规避、机器震荡收割规避、监管风险压制规避
- 4 个 tick 策略（冲击清扫恢复、流动性崩溃恢复、日内执行跟随、流动性毒性警报）已启用并进入盘中模拟盘，经 `TickDataCoordinator` 受预算/缓存/新鲜度护栏保护
- 策略基类与实现：`app/domain/strategies/base.py`、`app/domain/strategies/hunt/`、`app/domain/strategies/avoid/`

### 2. 因子体系

- 因子注册入口：`app/domain/factors/__init__.py`
- 因子分类：
  - 技术因子：`app/domain/factors/technical.py`（均线、RSI、振幅、VWAP 等）
  - 量价因子：`app/domain/factors/price_volume.py`（换手率、量比、偏离度等）
  - 动量因子：`app/domain/factors/momentum.py`（收益率、拥挤度等）
  - 订单流因子：`app/domain/factors/order_flow.py`（异常买卖比等）
  - 事件因子：`app/domain/factors/event.py`（事件评分、风险标记、龙虎榜强度等）

### 3. 策略组管理

- 服务层：`app/services/strategy_group_service.py`
- 数据模型：`app/db/models.py` 中的 `StrategyGroup` + `StrategyGroupMember`
- 策略组是运行时核心实体，模拟交易基于策略组发起
- 只允许 enabled 策略入组；策略级 `params_override` 可在成员创建/更新时传入，
  仅允许覆盖该策略 `default_params` 已有键（由 `strategy_group_service`
  `_validate_params_override` 校验并按 default 值做类型强制/一致性检查），
  迁移等内部路径也用它写噪声地板参数

### 4. 模拟交易

- 服务层：`app/services/paper_trading_service.py`
- 会话生命周期：创建 → 运行 → 暂停/恢复 → 关闭
- 支持每日执行、持仓同步、订单对账
- 数据模型：`PaperTradingSession`、`PaperTrade`、`PaperPosition`、`PaperDailySnapshot`
- 外部执行桥接：`app/services/bridge_adapter.py` → `gmtrade_bridge/`

### 5. 数据服务

- Provider 基类：`app/services/data/provider_base.py`
- AkShare 数据源：`app/services/data/akshare_provider.py`（A 股日线、交易日历、北向资金、龙虎榜、指数成分、行业板块）
- StockDB 本地补源（默认启用）：`app/services/data/stockdb_provider.py`（经 Windows `gmtrade_bridge` 访问 free-stockdb；补 GM 日线非价格字段与股本/估值批量；分钟线 shadow 默认可读、写库关；观察 skill：`/free-stockdb-upgrade-observe`）
- BaoStock 数据源：`app/services/data/baostock_provider.py`（5 分钟线历史数据，写入 TimescaleDB `minute_bars`）
- iTick 数据源：`app/services/data/itick_provider.py`
- 事件数据源：`app/services/data/event_provider.py`（公告采集、关键词分类、LLM 批量评分、冻结持久化）
- 缓存层：内存 dict + Redis 优先 + 磁盘降级 + TimescaleDB 分钟线持久化
- 事件 Provider 类型可通过配置切换：`akshare | itick | mock`

### 6. 审计与快照

- `DecisionSnapshot`：策略决策快照，含上下文、信号、动作等完整记录
- `RunQueryRecord`：运行时数据查询记录
- `EventScoreSnapshot`：事件评分快照

### 7. 前端工作台

- 根路径 `/` 返回 `app/static/index.html`
- 静态资源挂载于 `/static`
- 页面结构：
  - **总览首页**：状态摘要、KPI 概览、最近运行与事件
  - **编排详情**：策略组配置、模拟交易详情
  - **设置与接入**：数据源配置、桥接健康、系统参数
  - **人工审核**（次级页）：审核任务列表与详情
  - **执行监控**（次级页）：订单流、路由状态、执行链

### 8. gmtrade Bridge

- 独立部署的 HTTP 桥接服务：`gmtrade_bridge/`
- 用于对接掘金量化（gmtrade）仿真交易环境
- 同时代理 Windows 本机 free-stockdb：`/stockdb/health`、`/stockdb/daily-bars`、`/stockdb/share-info`、`POST /stockdb/share-info/batch`、`/stockdb/minute-bars`（shadow）
- Docker 化部署：仓库根 `Dockerfile` + `deploy_remote.sh`；bridge 自身配置见
  `gmtrade_bridge/bridge_config.json`
- 本仓库通过 `bridge_adapter` 与 bridge 通信，只做 tracking projection、审计与本地数据质量补源

## 运行方式

### 依赖与环境

- Python：`>=3.13`
- 依赖管理：`uv` + `uv.lock`
- 主要依赖：`fastapi`、`uvicorn`、`sqlalchemy`、`psycopg`、`pydantic`、`pydantic-settings`、`akshare`、`redis`
- 默认数据库：TimescaleDB（PostgreSQL 协议兼容，默认连接 `127.0.0.1:5432/q_hunter`）
- 默认缓存服务：Redis（默认连接 `127.0.0.1:6379/0`）
- 可通过项目根目录 `.env` 覆盖数据库连接配置（`config/` 目录已不存在）

### 启动服务

```bash
docker compose up -d
uv sync
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

启动时会自动：

- 初始化数据库表结构
- 确保 TimescaleDB 扩展与默认 hypertable 结构就绪
- 启动模拟盘 scheduler

启动后可访问：

- 工作台：`http://127.0.0.1:8000/`。未登录先进入 `/login`，使用固定账号 `q-hunter`；密码以加盐哈希存放在部署配置 `QHUNTER_PASSWORD_HASH`。会话最多 24 小时，退出后需重新登录。
- 此登录仅保护工作台 HTML；不会更改 `/api/*`、健康检查或独立 `/livermore` 的访问方式。远程登录请使用 HTTPS 或 SSH 隧道，不要通过公网明文 HTTP 提交密码。
- 健康检查：`http://127.0.0.1:8000/health`

## 主要 HTTP 接口

### 基础入口

- `GET /` — 工作台页面
- `GET /health` — 健康检查

### 策略

- `GET /api/strategies` — 列出所有内置策略（18 个完整元数据）

### 策略组

- `GET /api/strategy-groups` — 列表（支持 `enabled_only` 过滤）
- `POST /api/strategy-groups` — 创建（含初始成员）
- `GET /api/strategy-groups/{id}` — 详情（含成员列表）
- `PUT /api/strategy-groups/{id}` — 更新组级参数
- `DELETE /api/strategy-groups/{id}` — 删除
- `POST /api/strategy-groups/{id}/members` — 添加成员
- `PUT /api/strategy-groups/{id}/members/{code}` — 更新成员
- `DELETE /api/strategy-groups/{id}/members/{code}` — 移除成员

### 模拟交易

- `POST /api/paper-trading/sessions` — 创建会话
- `GET /api/paper-trading/sessions` — 列表
- `GET /api/paper-trading/sessions/{id}` — 详情
- `POST /api/paper-trading/sessions/{id}/pause` — 暂停
- `POST /api/paper-trading/sessions/{id}/resume` — 恢复
- `POST /api/paper-trading/sessions/{id}/close` — 关闭
- `POST /api/paper-trading/sessions/{id}/execute-daily` — 执行每日策略
- `POST /api/paper-trading/sessions/{id}/sync` — 同步持仓
- `POST /api/paper-trading/sessions/{id}/reconcile` — 对账
- `GET /api/paper-trading/sessions/{id}/trades` — 交易记录
- `GET /api/paper-trading/sessions/{id}/positions` — 当前持仓
- `GET /api/paper-trading/sessions/{id}/snapshots` — 日快照

### 系统

- `GET /api/system/config` — 系统配置信息

## 目录速览

- `app/main.py`：FastAPI 主入口，启动时初始化数据库并启动后台运行时
- `app/api/`：HTTP API 路由（strategies、strategy_groups、paper_trading）
- `app/core/`：配置与依赖注入
- `app/db/`：数据库引擎与 ORM 模型
- `app/domain/`：领域层
  - `app/domain/factors/`：因子定义与计算（技术、量价、动量、订单流、事件）
  - `app/domain/strategies/`：策略定义、注册表与信号聚合器
- `app/services/`：业务服务层（模拟交易、策略组、桥接适配器、数据 Provider）
- `app/schemas/`：Pydantic 请求/响应模型
- `app/static/`：内置工作台前端页面
- `gmtrade_bridge/`：独立的 gmtrade 仿真交易桥接服务
- `docs/`：设计文档与重构计划

## 当前限制

- 无 EXPERIMENTAL 策略；`northbound_flow` 因北向双源退役保持 DISABLED
- 策略级 `params_override` 仅允许覆盖该策略 `default_params` 已有键（由
  `_validate_params_override` 校验并按 default 值做类型强制），迁移等内部路径也用它写噪声地板参数
- 历史回测链路已下线（`backtest_service` / `backtest_runtime` 已删除），回测相关表与 API 不再提供
- gmtrade 原生 SDK 受 Python 版本与平台兼容性影响，当前通过独立 HTTP bridge 接入
- StockDB 依赖 Windows 侧 `stockdb.exe` 与 `数据更新.exe`，只作为本地补源，不替代盘中实时快照主链路
- 自动化测试位于 `tests/`（`pytest` 套件），`gmtrade_bridge/` 下无 Dockerfile/部署脚本，部署走仓库根 `deploy_remote.sh`
