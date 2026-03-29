# 运行与部署操作指南

## 1. 启动前提

- Python 环境可正常安装项目依赖
- 默认数据库为 SQLite：`data/mvp.sqlite3`
- 如需 AkShare 数据源，需额外安装 `akshare`

## 2. 关键配置项

配置来源为 `app/core/config.py`，支持通过 `.env` 覆盖。

### 数据库与历史评估

- `DATABASE_URL`
  - 默认：`sqlite+pysqlite:///data/mvp.sqlite3`
- `HISTORICAL_EVAL_ENABLED`
  - 是否开启历史评估链路
- `HISTORICAL_EVAL_DATABASE_URL`
  - 历史评估数据库地址
- `HISTORICAL_EVAL_MAX_LIMIT`
  - 历史评估单次最大查询量，默认 `200`
- `HISTORICAL_EVAL_MAX_DATE_SPAN_DAYS`
  - 历史评估最大日期跨度，默认 `120`
- `HISTORICAL_EVAL_MAX_SYMBOLS_PER_REQUEST`
  - 历史评估单次最大标的数，默认 `20`
- `HISTORICAL_EVAL_CACHE_TTL_SECONDS`
  - 历史评估缓存 TTL，默认 `300`

### 实时链路

- `REALTIME_LOOP_ENABLED`
- `REALTIME_SOURCE_TYPE`
- `REALTIME_SYMBOLS`
- `REALTIME_BRIDGE_BASE_URL`
- `REALTIME_BRIDGE_BEARER_TOKEN`
- `REALTIME_POLL_INTERVAL_SECONDS`
- `REALTIME_QUOTE_STALENESS_SECONDS`
- `REALTIME_AUTO_ORCHESTRATION_ENABLED`
- `REALTIME_AUTOSTART_ON_BOOT`

### 策略平台开关

- `STRATEGY_PLATFORM_DEFINITION_ENABLED`
- `STRATEGY_PLATFORM_RUNTIME_ENABLED`
- `STRATEGY_PLATFORM_EXECUTION_ENABLED`
- `STRATEGY_PLATFORM_PROJECTION_ENABLED`
- `STRATEGY_PLATFORM_CONSOLE_ENABLED`
- `STRATEGY_PLATFORM_LEGACY_READ_ENABLED`

### 行情与 AkShare

- `MARKET_DATA_SOURCE`
  - `local`：优先本地历史库
  - `akshare`：优先 AkShare，再失败回退本地
- `AKSHARE_CACHE_TO_LOCAL`
  - 是否把 AkShare 日K缓存写回本地 `daily_kline`

### MyQuant 状态轮询

- `MYQUANT_STATUS_POLL_ENABLED`
- `MYQUANT_STATUS_POLL_INTERVAL_SECONDS`

## 3. 启动行为

应用启动入口在 `app/main.py` 的 `lifespan()`：

1. `Base.metadata.create_all(bind=engine)`
2. `ensure_runtime_schema()` 进行 SQLite 兼容补列
3. `init_default_event_sources()` 注册默认事件源
4. `StrategySeedService().seed_builtin_registry()` 自动幂等种子化 builtin 策略
5. 如果开启 MyQuant 轮询，则启动状态轮询任务

这意味着：

- builtin 策略现在会在服务启动时自动补齐
- 历史回测新增字段（如 `backtest_runs.slippage_bps`）依赖 runtime schema 补齐

## 4. 常用 API

### 策略管理

- `GET /api/strategy/specs`
- `GET /api/strategy/specs/{strategy_key}`
- `POST /api/strategy/specs`
- `PUT /api/strategy/specs/{strategy_key}`
- `DELETE /api/strategy/specs/{strategy_key}`
- `POST /api/strategy/seed-builtin`

### 回测

- `POST /api/backtest/run`
- `GET /api/backtest/history`
- `POST /api/backtest/compare`

### 事件源

- `GET /api/event-sources`
- `GET /api/event-sources/{source_type}/status`
- `POST /api/event-sources/{source_type}/test`

## 5. 当前运行约束

### 历史回测约束

- 当前通用历史回测服务仅支持 `daily_kline` 策略
- `daily_kline` 策略必须提供合法 `compiler_payload.event_binding.event_subtype`
- 当前支持的 `daily_kline` subtype：
  - `breakout`
  - `reversal`
  - `volume_surge`
  - `panic_oversold`
  - `stat_arb_lag`

### 自动种子化约束

- 启动时会无条件调用 builtin seed
- 单进程下依赖现有 upsert 保持幂等
- 多 worker 并发启动仍可能存在竞争窗口，部署时建议先用单实例完成初始化

### 历史评估约束

- 历史评估主语义统一为 `daily_kline + event_subtype`
- 旧 key / 旧 query 仅保留读兼容

## 6. 推荐启动顺序

1. 配置 `.env`
2. 确认数据库可写
3. 如需 AkShare，先安装 `akshare`
4. 启动服务
5. 打开策略中心确认 builtin 已自动注册
6. 如需历史评估，确认 `HISTORICAL_EVAL_ENABLED=true` 且历史库可用

## 7. 故障排查

### 启动后看不到 builtin 策略

优先检查：

- `DATABASE_URL` 是否指向预期数据库
- 启动时是否成功执行 `lifespan()`
- `strategy_specs` / `strategy_versions` 表是否可写

### 回测报“当前仅支持 daily_kline 历史回测”

说明当前所选策略是事件驱动型（例如 `announcement_event` / `northbound_flow` / `dragon_tiger`），尚未接入通用历史回测服务。

### 历史评估报 subtype / event_binding 错误

说明 active strategy version 的 `compiler_payload.event_binding` 与 detector subtype 不一致，或缺少合法 subtype。

### AkShare 无数据

优先检查：

- 本机是否安装 `akshare`
- 网络是否可访问对应数据源
- 当前 symbol / date 是否在 AkShare 接口支持范围内
- 若 `MARKET_DATA_SOURCE=akshare`，系统会优先尝试 AkShare，失败后部分链路会回退本地数据
