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

- 支持回测的事件类型：`daily_kline`、`northbound_flow`、`announcement_event`、`dragon_tiger`
- 不支持回测的事件类型（盘口微观结构）：`book_flicker`、`imbalance_spike`、`trade_intensity_spike`
- `daily_kline` 策略使用内建 detector 检测事件
- 非 `daily_kline` 策略通过事件源适配器 + 桥接层 (`event_backtest_bridge.py`) 转换事件
- 支持的 subtype：
  - `daily_kline`: `breakout`, `reversal`, `volume_surge`, `panic_oversold`, `stat_arb_lag`
  - `northbound_flow`: `northbound_surge`, `northbound_reversal`
  - `announcement_event`: `announcement_positive`, `index_rebalance`
  - `dragon_tiger`: `institution_net_buy`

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

### 回测报“策略不支持历史回测”

说明当前所选策略绑定了盘口微观结构类事件（`book_flicker` / `imbalance_spike` / `trade_intensity_spike`），这类事件需要 tick 级数据，暂不支持历史回测。

### 历史评估报 subtype / event_binding 错误

说明 active strategy version 的 `compiler_payload.event_binding` 与 detector subtype 不一致，或缺少合法 subtype。

### AkShare 无数据

优先检查：

- 本机是否安装 `akshare`
- 网络是否可访问对应数据源
- 当前 symbol / date 是否在 AkShare 接口支持范围内
- 若 `MARKET_DATA_SOURCE=akshare`，系统会优先尝试 AkShare，失败后部分链路会回退本地数据

## 8. MyQuant 桥接配置与使用说明

### 概述

MyQuant 桥接允许将策略信号推送到外部量化平台执行。系统通过实时链路的 bridge 组件与 MyQuant 通信。

### 必要配置

```env
REALTIME_BRIDGE_BASE_URL=http://localhost:8080    # MyQuant 桥接服务地址
REALTIME_BRIDGE_BEARER_TOKEN=your_token_here      # 鉴权 Token
MYQUANT_STATUS_POLL_ENABLED=true                  # 开启状态轮询
MYQUANT_STATUS_POLL_INTERVAL_SECONDS=30           # 轮询间隔（秒）
```

### 工作流程

1. 策略引擎产生交易信号
2. 信号通过 `execution_submission` 扩展点提交
3. bridge 将信号格式化为 MyQuant API 格式并推送
4. 状态轮询任务定期检查订单状态并回写

### 注意事项

- 确保 MyQuant 服务可访问且 Token 有效
- 首次使用建议先用 `paper` 执行模式验证链路连通性
- 策略的 `execution_mode_override` 控制是否真实下单：`{"mode": "paper"}` 为模拟，`{"mode": "live"}` 为实盘
- 多个策略可共享同一个 bridge 实例

## 9. 回测参数调优指南

### daily_kline 策略回测

| 参数 | 建议值 | 说明 |
|------|--------|------|
| 日期跨度 | 60-120 天 | 足够覆盖多个市场周期 |
| 标的数量 | 5-20 只 | 过多会显著增加计算时间 |
| slippage_bps | 5-10 | 日K级别 5-10 bps 较合理 |

### 非 daily_kline 策略回测

非 daily_kline 策略（`northbound_flow`、`announcement_event`、`dragon_tiger`）通过事件源适配器 + 桥接层路径回测，有以下特殊限制：

| 参数 | 建议值 | 说明 |
|------|--------|------|
| 日期跨度 | 30-90 天 | 事件源 API 有频率限制，跨度过大可能超时 |
| 标的数量 | 1-10 只 | 事件源按标的逐个查询，数量与耗时线性相关 |
| slippage_bps | 10-20 | 非日K策略通常交易时效性更强，滑点更高 |

### 策略类型特定建议

#### Avoid 策略（`hf_cancel_avoid`、`book_flicker_avoid`）

- **不支持历史回测**：绑定盘口微观结构事件，需要 tick 级数据
- `position_sizing.target_pct = 0.0`，回测中会被 `compute_position_size()` 拦截

#### Income 策略（11 个）

- `exit_rules.mode = "dynamic"`：支持动态止盈止损
- `trailing_stop_pct > 0` 的策略（如 `ofi_rebound_income`、`breakout_follow_income`）在趋势行情中表现更好
- 建议对比开启/关闭 trailing stop 的回测结果

### 公告类策略的 API 限速

AkShare 公告接口已内置 `time.sleep(0.3)` 限速。如果回测 `announcement_event` 策略时跨度较大（>60 天），预计耗时较长属正常现象。
