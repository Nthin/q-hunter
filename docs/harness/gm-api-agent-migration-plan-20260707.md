# gm.api 策略代理模式迁移实现方案与 Tasklist

> 创建时间：2026-07-07  
> 适用对象：后续负责实现、复核、部署 Windows bridge 交易后端的 agent  
> 状态：**已实现并部署**（2026-08 现网 `backend=gm_api_agent` 生效）；本文保留为设计/迁移历史。
> 结论：不直接把 `gmtrade_bridge` 的 FastAPI 请求线程迁到 `gm.api`；使用独立 `gm_api_agent.py` 策略进程，由 bridge 通过本地持久队列发命令并保持现有 HTTP 契约不变。

## 1. 背景与目标

当前 q-hunter 交易执行链路是：

```text
q_hunter_app
  -> app/services/bridge_adapter.py
  -> Windows gmtrade_bridge FastAPI HTTP 服务
  -> gmtrade SDK / 掘金终端服务
```

本方案要解决的问题不是重写 q-hunter 交易业务，而是为 Windows bridge 增加一个可落地的长期替代交易后端：用 `gm.api` 的实时策略运行模型执行仿真交易，同时保持 q-hunter 主应用继续调用现有 `/account`、`/orders`、`/orders/query`、`/orders/cancel` HTTP 接口。

明确目标：

1. q-hunter 主应用业务层不改：`BridgeAdapter`、盘中执行、订单幂等、重试、对账、T+1 卖出防重的语义保持不变。
2. Windows bridge 继续提供现有 HTTP 契约。
3. `gmtrade` 后端保留为默认与回滚路径。
4. `gm.api` 后端采用独立策略代理进程，不在 FastAPI 请求线程里直接运行 `gm.api.run()`。
5. 命令队列必须可追踪、可恢复、可幂等，不能因为 bridge 请求超时导致重复下单。

## 2. 官方 SDK 依据

本方案依据以下官方说明和已抓取页面文本：

- `smart-search fetch "https://www.myquant.cn/docs2/sdk/python/API%E4%BB%8B%E7%BB%8D/%E5%9F%BA%E6%9C%AC%E5%87%BD%E6%95%B0.html" --format markdown`
- `smart-search fetch "https://www.myquant.cn/docs2/sdk/python/API%E4%BB%8B%E7%BB%8D/%E4%BA%A4%E6%98%93%E5%87%BD%E6%95%B0.html" --format markdown`
- `smart-search fetch "https://www.myquant.cn/docs2/sdk/python/API%E4%BB%8B%E7%BB%8D/%E4%BA%A4%E6%98%93%E6%9F%A5%E8%AF%A2%E5%87%BD%E6%95%B0.html" --format markdown`
- `smart-search fetch "https://www.myquant.cn/docs2/sdk/python/%E6%95%B0%E6%8D%AE%E7%BB%93%E6%9E%84.html" --format markdown`
- `smart-search fetch "https://www.myquant.cn/docs2/sdk/python/%E6%9E%9A%E4%B8%BE%E5%B8%B8%E9%87%8F.html" --format markdown`
- `smart-search fetch "https://www.myquant.cn/docs2/faq/" --format markdown`

关键依据：

1. `gm.api.run(...)` 是策略运行入口，参数包含 `strategy_id`、`filename`、`mode`、`token`、`serv_addr`；`serv_addr` 用于指定终端服务地址，例如 `127.0.0.1:7001` 或 Windows 终端 IP。
2. `timer(timer_func, period, start_delay)` 适用于仿真、实盘场景，可用于策略进程定时拉取本地命令队列。
3. `order_volume(symbol, volume, side, order_type, position_effect, price=..., account='')` 支持按指定量委托，`account` 为 account id / account name / None。
4. `order_cancel(wait_cancel_orders)` 接收单个或多个待撤委托对象；文档示例中每个对象至少包含 `cl_ord_id`、`account_id`。
5. `get_orders()`、`get_unfinished_orders()`、`get_execution_reports()` 返回日内委托、未结委托和执行回报。
6. `get_cash(account_id=None)`、`get_position(account_id=None)` 是 `gm SDK 3.0.163` 新增交易查询函数；官方说明其直接查询终端最新数据，不需要像 `context.account().cash` / `context.account().positions()` 依赖 context 更新。
7. FAQ 明确 `gmtrade SDK` 是独立交易接口，可下单、撤单、查资金、持仓和委托成交；仿真不需要接入掘金终端，实盘必须接入掘金终端。也就是说 `gmtrade` 仍是官方描述的交易 SDK；迁移到 `gm.api` 不是因为 `gmtrade` 已确认废弃，而是长期备选架构。
8. 实时模式下 `order_*` 函数会同步返回，但 `on_order_status` / `on_execution_report` 在当前事件执行完后再进入，因此代理进程必须同时支持“同步返回值落库”和“回调事件补偿更新”。

## 3. 当前代码边界

### 3.1 q-hunter 主应用调用契约

`app/services/bridge_adapter.py` 是主应用唯一交易 HTTP 适配层：

- `place_order(...)` 调用 `POST /orders`，发送：
  - `client_order_id`
  - `account_id`
  - `symbol`
  - `order_side`
  - `order_type`
  - `requested_quantity`
  - `limit_price`
- `get_account_snapshot()` 调用 `GET /account?account_id=...`。
- `get_orders()` / `get_order()` / `get_order_by_client_order_id()` 调用 `GET /orders/query`。
- `cancel_order()` 调用 `POST /orders/cancel`。
- `_normalize_order_status(...)` 已承担掘金原始状态码到 q-hunter 状态字符串的转换：例如 `status=5` 按成交数量分成 `cancelled` / `partially_cancelled`。

### 3.2 下单与对账语义

`app/services/paper_trading_orders.py`：

- 买入/卖出都先生成本地 `idempotency_key`，再调用 `self._service.bridge.place_order(...)`。
- 返回 `submission_status=accepted` 时，落库 `order_status`、`bridge_order_id`、`filled_quantity`、`filled_price`。
- 返回 `broker_rejected`、`unknown`、`bridge_error` 时会写入不同状态和重试元数据。
- 卖单有同日阻塞逻辑：`find_same_day_blocking_sell_trade(...)` 会防止同一标的重复卖出。

`app/services/paper_trading_reconciler.py`：

- `sync_positions(...)` 从 `/account` 同步资金和持仓到 `PaperPosition`。
- `reconcile_orders(...)` 查询未终态订单，使用 `bridge_order_id` 或 `client_order_id` 找回 broker 侧订单并更新成交数量、均价、终态。
- `retry_rejected_orders(...)` 依赖 `submission_unknown`、`bridge_error`、`rejected` 等状态做指数退避重试。

因此新后端必须保持：

1. `client_order_id` 幂等可查。
2. `provider_order_id` 稳定映射到掘金 `cl_ord_id`。
3. 查询订单时能返回 `filled_quantity`、`avg_fill_price`、`ord_rej_reason`、`ord_rej_reason_detail`、`raw_order`。
4. 下单超时不能盲目重发，必须转为 `submission_unknown` 并允许后续按 `client_order_id` 找回。

### 3.3 当前 Windows bridge 能力

`gmtrade_bridge/main.py` 当前直接用 `gmtrade`：

- `_get_gmtrade_api(...)` 初始化 `set_token -> set_endpoint -> account -> login`。
- `/account` 调 `_fetch_account_snapshot(...)`，目前已改为 `get_cash(account_id)` 与 `get_positions/get_position(account_id)`。
- `/orders` 调 `order_volume(..., account=account_id)`。
- `/orders/cancel` 调 `order_cancel(...)`。
- `/orders/query` 聚合 `get_orders` / `get_unfinished_orders` / `get_execution_reports`。
- 本地已有订单幂等存储：按 `account_id + client_order_id` 保存 `provider_order_id`、价格上下文、创建时间。

`gmtrade_bridge/bridge_config.json` 当前字段：

```json
{
  "terminal_enabled": true,
  "serv_addr": "127.0.0.1:7001",
  "terminal_mode": "local",
  "quote_cache_ttl_seconds": 3.0,
  "quote_timeout_seconds": 5.0,
  "allow_submit_without_quote_validation": true,
  "default_sec_type1": 1010
}
```

## 4. 方案总览

### 4.1 选择的长期方案

采用“bridge HTTP 门面 + 本地 SQLite 命令队列 + gm.api 策略代理进程”三段式：

```text
q_hunter_app
  -> BridgeAdapter（不改业务语义）
  -> gmtrade_bridge FastAPI
       - trade_backend = gmtrade       # 默认/回滚
       - trade_backend = gm_api_agent  # 新后端
       - 负责 HTTP 鉴权、幂等、同步等待、响应标准化
  -> SQLite command/result/event store（Windows 本地）
  -> gm_api_agent.py
       - 在 gm.api.run(MODE_LIVE) 策略运行时内启动
       - timer 定时拉取命令
       - 在同一策略进程内执行 gm.api 交易函数
       - on_order_status / on_execution_report 回写订单事件
  -> 掘金终端服务 127.0.0.1:7001
```

### 4.2 为什么不用 FastAPI 线程直接调用 gm.api

不采用直接调用的原因：

1. `gm.api.run()` 是策略运行入口，带 `strategy_id`、`filename`、`mode=MODE_LIVE`、`token`、`serv_addr`，它属于策略进程模型，不是每个 HTTP 请求初始化一次的函数。
2. 交易函数和事件回调设计在策略生命周期内运行，直接在 FastAPI 线程里调用会引入运行态、线程安全和回调缺失问题。
3. 当前 q-hunter 下单请求是同步 HTTP，但掘金实时模式下订单状态与成交回报会在当前事件后进入回调；必须有长期驻留的策略进程承接这些回调。
4. SQLite 命令队列能保证进程间解耦、崩溃可恢复、请求超时后仍可追回结果。

### 4.3 为什么优先 SQLite 队列

优先选择 SQLite，而不是 agent 内再开 HTTP 服务：

1. agent 运行在 `gm.api` 策略事件循环中，避免额外 HTTP 线程直接调用 SDK。
2. SQLite WAL 支持 bridge 与 agent 两个进程并发读写，部署简单，不新增 Redis / MQ。
3. 命令、结果、回调事件都能持久化，便于排查和重放。
4. Windows 单机部署最小依赖，符合当前 `gmtrade_bridge` 的轻量结构。

## 5. 新增组件设计

### 5.1 文件规划

建议新增文件：

```text
gmtrade_bridge/
  trade_backend_base.py          # 交易后端协议 / 数据模型
  gmtrade_backend.py             # 抽取现有 gmtrade 直连逻辑，作为默认后端
  gm_api_agent_store.py          # SQLite schema、CRUD、锁、状态转换
  gm_api_agent_client.py         # bridge 侧 agent client：enqueue + wait + normalize
  gm_api_agent.py                # gm.api 策略代理进程，调用 run(...)
```

保留并改造：

```text
gmtrade_bridge/main.py           # FastAPI 路由保持不变，但根据 trade_backend 分派
gmtrade_bridge/bridge_config.json # 增加 gm_api_agent 配置
```

不改或尽量不改：

```text
app/services/bridge_adapter.py
app/services/paper_trading_orders.py
app/services/paper_trading_reconciler.py
```

### 5.2 配置设计

`bridge_config.json` 建议扩展为：

```json
{
  "terminal_enabled": true,
  "serv_addr": "127.0.0.1:7001",
  "terminal_mode": "local",
  "trade_backend": "gmtrade",
  "bridge_auth_token": "",
  "gm_api_token": "",
  "gm_quote_token": "",
  "gm_api_account_id": "",
  "gm_api_agent": {
    "db_path": "runtime/gm_api_agent.sqlite3",
    "strategy_id": "",
    "command_timeout_seconds": 8.0,
    "command_poll_interval_ms": 50,
    "snapshot_ttl_seconds": 3.0,
    "heartbeat_interval_ms": 1000,
    "heartbeat_stale_seconds": 20.0,
    "poll_interval_ms": 250,
    "max_command_age_seconds": 120,
    "max_running_seconds": 20,
    "max_attempts": 3,
    "maintenance_interval_seconds": 60,
    "events_retention_days": 7,
    "log_level": "INFO",
    "probe_log_level": "INFO"
  },
  "quote_cache_ttl_seconds": 3.0,
  "quote_timeout_seconds": 5.0,
  "allow_submit_without_quote_validation": true,
  "default_sec_type1": 1010
}
```

安全边界：

1. 当前 `_extract_token(...)` 只是从 HTTP `Authorization` 取 token。切到 agent 后必须拆分三类 token，并统一写入 `bridge_config.json`：
   - `bridge_auth_token`：q-hunter 访问 bridge 的 HTTP bearer token，通常等于 q-hunter 侧 `GMTRADE_BRIDGE_BEARER_TOKEN`。
   - `gm_api_token`：agent 进程启动 `gm.api.run(..., token=...)` 使用的掘金 token。
   - `gm_quote_token`：bridge 侧 `/quotes/snapshot`、`/market/*`、`/instruments/*` 等只读行情/证券信息路由继续调用 `gm.api` / `gmquote` 时使用的 SDK token；通常可与 `gm_api_token` 相同，但不能再从 HTTP bearer 反推。
2. `gm_api_token` 与 `gm_quote_token` 不写入 SQLite 命令队列，不出现在 HTTP response，不进入日志。
3. 为保持 q-hunter 主应用代码不变，`GMTRADE_BRIDGE_BEARER_TOKEN` 仍由 q-hunter 作为 HTTP bearer 发送；Windows bridge 本地用 `bridge_auth_token` 校验它。
4. agent 模式下 `_extract_token(...)` 只负责鉴权并返回“已认证”信号；交易命令不再把 bearer 透传给 SDK。quote 路径从 `gm_quote_token` 读取 SDK token，缺省时可回退使用 `gm_api_token`。

## 6. SQLite 队列模型

数据库路径默认：`gmtrade_bridge/runtime/gm_api_agent.sqlite3`。

启用 WAL：

```sql
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA busy_timeout=3000;
```

### 6.1 `agent_state`

```sql
CREATE TABLE IF NOT EXISTS agent_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
```

核心 key：

- `heartbeat_at`
- `agent_pid`
- `strategy_id`
- `serv_addr`
- `mode`
- `last_error`
- `started_at`

### 6.2 `agent_commands`

```sql
CREATE TABLE IF NOT EXISTS agent_commands (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  command_key TEXT NOT NULL UNIQUE,
  action TEXT NOT NULL,
  account_id TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL,
  priority INTEGER NOT NULL DEFAULT 100,
  attempts INTEGER NOT NULL DEFAULT 0,
  max_attempts INTEGER NOT NULL DEFAULT 3,
  hard_timeout_seconds REAL NOT NULL DEFAULT 15.0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  claimed_at TEXT,
  running_deadline_at TEXT,
  completed_at TEXT,
  expires_at TEXT,
  error_code TEXT,
  error_message TEXT,
  result_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_agent_commands_status_priority
ON agent_commands(status, priority, id);

CREATE INDEX IF NOT EXISTS idx_agent_commands_account_action
ON agent_commands(account_id, action, created_at);
```

`running_deadline_at` 用于判定被 agent 领取但长时间未完成的命令；agent 启动和定时清理时扫描 `status='running' AND running_deadline_at < now`，若 `attempts < max_attempts` 则重置为 `pending` 并递增 `attempts`，否则置为 `failed`，避免毒命令无限重放。

状态机：

```text
pending -> running -> succeeded
pending -> running -> failed
pending/running -> expired
```

命令类型：

- `health_ping`
- `account_snapshot`
- `place_order`
- `cancel_order`
- `query_orders`

`command_key` 规则：

```text
account_snapshot:{account_id}:{bucket_ts}
place_order:{account_id}:{client_order_id}
cancel_order:{account_id}:{provider_order_id}
query_orders:{account_id}:{provider_order_id|client_order_id|symbol|all}:{bucket_ts}
```

其中 `place_order` 必须强幂等，`command_key` 不能带时间桶。

### 6.3 `agent_order_map`

```sql
CREATE TABLE IF NOT EXISTS agent_order_map (
  account_id TEXT NOT NULL,
  client_order_id TEXT NOT NULL,
  provider_order_id TEXT,
  command_id INTEGER,
  symbol TEXT,
  order_side TEXT,
  requested_quantity INTEGER,
  limit_price REAL,
  status TEXT NOT NULL,
  raw_order_json TEXT,
  last_result_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(account_id, client_order_id)
);

CREATE INDEX IF NOT EXISTS idx_agent_order_map_provider
ON agent_order_map(account_id, provider_order_id);
```

用途：

1. agent 后端使用此表持久保存当前 `main.py` 中 `"{account_id}:{client_order_id}"` 同形幂等语义；`gmtrade` 后端初期继续使用现有 `order_idempotency.json`，待 agent 稳定后再评估是否统一迁入 SQLite，不能在同一变更中同时替换两个后端的幂等存储。
2. bridge 在 `/orders` 收到同一 `client_order_id` 时先通过 `INSERT OR IGNORE` 原子创建 `agent_commands` 与 `agent_order_map`，避免 check-then-act 竞态导致重复下单。
3. `place_order` 如果 HTTP 等待超时，仍记录 `status=submission_unknown` 与 `command_id`。
4. agent 后续执行成功后补写 `provider_order_id=cl_ord_id`，`/orders/query?client_order_id=...` 可找回。

### 6.4 `agent_order_events`

```sql
CREATE TABLE IF NOT EXISTS agent_order_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id TEXT,
  provider_order_id TEXT,
  client_order_id TEXT,
  event_type TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_order_events_provider
ON agent_order_events(account_id, provider_order_id, created_at);
```

事件来源：

- `order_return`：`order_volume` 同步返回。
- `order_status`：`on_order_status` 回调。
- `execution_report`：`on_execution_report` 回调。
- `query_snapshot`：主动 `get_orders/get_execution_reports` 查询结果。

留存策略：`events_retention_days` 默认 7 天。agent 启动时和每日低频维护时删除 `created_at < now - events_retention_days` 的事件；仅在大批量删除后或人工维护窗口执行 `VACUUM`，避免盘中阻塞。

## 7. agent 进程设计

### 7.1 启动方式

从 `gmtrade_bridge` 父目录启动，避免包导入路径问题：

```powershell
cd C:\Users\Xuefe\Downloads
uv --project .\gmtrade_bridge run python -m gmtrade_bridge.gm_api_agent
```

`gm_api_token`、`strategy_id`、`serv_addr` 均从 `bridge_config.json` 读取，不再通过环境变量拆分配置。

`gm_api_agent.py` 内部：

```python
from gm.api import *


def init(context):
    context.agent_store = AgentStore(DB_PATH)
    context.agent_store.mark_started(...)
    context.agent_store.recover_stale_running(max_running_seconds=MAX_RUNNING_SECONDS)
    timer(timer_func=heartbeat_tick, period=HEARTBEAT_INTERVAL_MS, start_delay=0)
    timer(timer_func=agent_tick, period=POLL_INTERVAL_MS, start_delay=0)


def heartbeat_tick(context):
    context.agent_store.heartbeat()


def agent_tick(context):
    context.agent_store.heartbeat()
    context.agent_store.cleanup_expired_events(retention_days=EVENTS_RETENTION_DAYS)
    for command in context.agent_store.claim_pending(limit=1):
        context.agent_store.heartbeat()
        execute_command_with_hard_timeout(context, command)
        context.agent_store.heartbeat()


def on_order_status(context, order):
    context.agent_store.upsert_order_event("order_status", order)


def on_execution_report(context, execrpt):
    context.agent_store.upsert_order_event("execution_report", execrpt)


if __name__ == "__main__":
    run(
        strategy_id=config.gm_api_agent.strategy_id,
        filename=__file__,
        mode=MODE_LIVE,
        token=config.gm_api_token,
        serv_addr=config.serv_addr,
    )
```

注意：

1. `strategy_id` 必须来自掘金终端策略页中已创建且可绑定交易账户的合法策略；P0 前置任务必须确认可用策略 ID，不能用 account_id 代替。
2. `filename=__file__` 是否被当前 Windows 终端接受必须先做探针；若不接受，改为脚本文件名或终端要求的相对路径。
3. 心跳与命令处理必须解耦：至少使用独立 heartbeat timer，并在每次 SDK 调用前后各写一次 heartbeat。`heartbeat_stale_seconds` 默认不低于 20 秒，避免慢速 `order_volume/get_orders` 造成误判。
4. agent 内所有 gm.api 交易函数只在 agent 进程中执行，不在 bridge 线程里导入并调用 `gm.api.order_volume`。
5. `execute_command_with_hard_timeout(...)` 初期可采用“单 SDK worker + join timeout + command failed/stale 标记”的实现，但必须在 P0/P1 验证 gm.api 在该线程模型下安全；若验证失败，降级为进程级 watchdog（超时重启 agent），不能让一个阻塞 SDK 调用永久占用命令处理。

### 7.2 命令执行映射

#### `account_snapshot`

agent 执行：

```python
cash = get_cash(account_id)
positions = get_position(account_id)
```

返回给 bridge 的标准结构对齐当前 `/account`：

```json
{
  "account_id": "...",
  "cash": 0.0,
  "available_cash": 0.0,
  "market_value": 0.0,
  "total_equity": 0.0,
  "position_count": 0,
  "positions": []
}
```

字段映射：

- `cash.nav` -> `total_equity`
- `cash.available` -> `available_cash`
- `cash.market_value` -> `market_value`
- `cash.cash` 或 `cash.balance` -> `cash`
- position 保留原始字段，并确保 `symbol`、`volume`、`vwap`、`cost`、`price`、`fpnl`、`market_value` 可被 `normalize_bridge_position(...)` 消费。

#### `place_order`

agent 执行：

```python
orders = order_volume(
    symbol=symbol,
    volume=requested_quantity,
    side=OrderSide_Buy if order_side == "BUY" else OrderSide_Sell,
    order_type=OrderType_Limit if order_type == "LIMIT" else OrderType_Market,
    position_effect=PositionEffect_Open if order_side == "BUY" else PositionEffect_Close,
    price=limit_price,
    account=account_id,
)
```

`gm.api.order_volume(...)` 不接受外部传入 `cl_ord_id`，`cl_ord_id` 由 SDK 生成。因此关键窗口是“SDK 已送单但 agent 尚未把返回值落库”。处理规则必须固定为：

1. agent 领取命令后立即在同一事务中把 `agent_commands.status` 改为 `running`、写 `claimed_at/running_deadline_at`，并把 `agent_order_map.status` 改为 `running`、写 `command_id`。
2. `order_volume` 返回列表非空时，取第一条 order，在同一 SQLite 事务中写入 `provider_order_id = order.cl_ord_id or order.order_id or order.ord_no`、`raw_order_json`、`last_result_json`、`status=succeeded|broker_rejected`，再完成 command。
3. `order_volume` 返回空列表或返回值无法解析时，不得当作成功；写 `agent_order_map.status='submission_unknown'`、`agent_commands.status='succeeded'` 且 `result_json.order_status='submission_unknown'`，随后主动 enqueue 一次 `query_orders` 兜底。
4. `order_volume` 抛异常时写 command failed；若异常发生在 SDK 可能已送达后的不确定窗口，bridge 响应仍按 `submission_unknown` 处理，并允许后续按 `client_order_id` 找回。

bridge 标准响应仍为当前 `/orders` 格式，并且 quote 校验字段仍由 bridge 侧生成，agent 不参与 quote 校验：

```json
{
  "provider_order_id": "cl_ord_id",
  "account_id": "...",
  "symbol": "SHSE.600000",
  "order_status": 1,
  "filled_quantity": 0,
  "avg_fill_price": null,
  "ord_rej_reason": 0,
  "ord_rej_reason_detail": "",
  "raw_order": {},
  "client_order_id": "q-hunter idempotency key",
  "quote_validation_status": "ok|skipped|unavailable",
  "price_adjusted": false,
  "upper_limit_price": null,
  "lower_limit_price": null,
  "quote_source": "bridge|cache|fallback",
  "quote_context": {}
}
```

`BridgeAdapter` 会继续标准化 `order_status` 并生成 `submission_status`。若 bridge 等待 agent 超时，payload 必须至少包含 `order_status="submission_unknown"`、`provider_order_id=null`、`client_order_id`、`command_id`，供后续 `get_order_by_client_order_id(...)` 找回。

#### `cancel_order`

agent 执行：

```python
order_cancel([
    {
        "cl_ord_id": provider_order_id,
        "account_id": account_id,
    }
])
```

返回结构对齐当前 `/orders/cancel`：

```json
{
  "provider_order_id": "...",
  "account_id": "...",
  "order_status": "pending_cancel",
  "ord_rej_reason": null,
  "ord_rej_reason_detail": null,
  "message": "gm.api agent 撤单请求已提交。",
  "raw_order": {}
}
```

#### `query_orders`

agent 执行：

```python
orders = get_orders() or []
unfinished = get_unfinished_orders() or []
reports = get_execution_reports() or []
```

合并策略：

1. `get_orders()` 作为主订单集合。
2. `get_unfinished_orders()` 补充未结委托中主集合缺失的订单。
3. `get_execution_reports()` 按 `cl_ord_id` 合并成交回报，推导 `filled_quantity` 与 `avg_fill_price`。
4. 每个 item 必须同时提供 `filled_quantity` 与 `filled_volume`（值相同也可以），因为 `BridgeAdapter._normalize_order_status(...)` 对 `status=5` 需要依据成交数量区分 `cancelled` / `partially_cancelled`。
5. 按 `account_id`、`provider_order_id`、`client_order_id`、`symbol` 过滤。
6. 如果 `client_order_id` 存在但尚未拿到 broker 订单，使用 `agent_order_map` 生成 synthetic item，状态为 `submission_unknown`。
7. 未指定单笔订单时返回 `200 + items=[]`；指定 `provider_order_id` 或 `client_order_id` 且明确查不到时维持当前语义返回 404，供 `BridgeAdapter.get_order(...)` / `get_order_by_client_order_id(...)` 识别为 `None`。

## 8. bridge 后端抽象

### 8.1 后端协议

建议定义最小协议：

```python
class TradeBackend(Protocol):
    def get_account_snapshot(self, token: str, account_id: str) -> dict[str, Any]: ...
    def place_order(self, token: str, payload: OrderRequest) -> dict[str, Any]: ...
    def cancel_order(self, token: str, payload: CancelOrderRequest) -> dict[str, Any]: ...
    def query_orders(
        self,
        token: str,
        account_id: str,
        provider_order_id: str | None,
        client_order_id: str | None,
        symbol: str | None,
    ) -> dict[str, Any]: ...
    def session_status(self, token: str, account_id: str) -> dict[str, Any]: ...
    def quote_token(self) -> str: ...
```

`main.py` 路由只做：鉴权、参数校验、选择 backend、返回 JSON。

### 8.2 后端选择

```python
def _get_trade_backend(config: BridgeRuntimeConfig) -> TradeBackend:
    if config.trade_backend == "gm_api_agent":
        return GmApiAgentBackend(config)
    return GmtradeBackend(config)
```

保留 `gmtrade` 默认值，避免未完成 agent 时影响生产。

### 8.3 HTTP 行为要求

`gm_api_agent` 后端必须保持当前 HTTP 行为：

| 路由 | 成功 | broker 拒绝 | agent/SDK 异常 | 等待超时 |
|---|---|---|---|---|
| `GET /account` | 200 snapshot | 不适用 | 502 | 502 或返回 stale snapshot + degraded 标记（需显式配置） |
| `POST /orders` | 200 order payload | 200 + `ord_rej_reason` | 502 | 202/200 + `order_status=submission_unknown`，推荐保持 200 以兼容当前 `BridgeAdapter` |
| `POST /orders/cancel` | 200 | 200 + 拒绝字段 | 502 | 200 + `order_status=pending_cancel` 或 `bridge_error` |
| `GET /orders/query` | 200 items | 不适用 | 502 | 指定订单明确查不到返回 404；agent 不可达应 502 |
| `GET /session` | 200 session state | 不适用 | 502 | agent 模式返回 heartbeat / last_error / last_synced_at；gmtrade 模式沿用现有 session cache |
| quote / market / instruments 路由 | 200 readonly payload | 不适用 | 502/403/501 | 不走 agent；继续由 bridge 只读 SDK 路径执行，但 SDK token 来自 `gm_quote_token` |

下单超时建议仍返回 200 + `submission_unknown` 语义，而不是 HTTP 504，因为当前 `BridgeAdapter.place_order(...)` 对 5xx 会归为 `unknown`，但响应体中丢失 `client_order_id` / `command_id` 会降低后续可追踪性。

bridge 等待 agent 命令完成采用 SQLite 轮询：`command_poll_interval_ms` 默认 50ms，整体不超过 `command_timeout_seconds`。这会比当前 gmtrade 同步直连多出一次队列排队和轮询延迟，P95 需要在灰度期单独统计；若排队或 SDK 调用过慢，不得通过降低 poll interval 到高 CPU 占用来掩盖。

## 9. 幂等与恢复规则

### 9.1 下单幂等

1. bridge 收到 `/orders` 后生成当前已有的 `idempotency_key = account_id + client_order_id`，对应 `command_key=place_order:{account_id}:{client_order_id}`。
2. 禁止“先查再插”的非原子流程；必须用 `INSERT OR IGNORE INTO agent_commands(command_key, ...)` 和 `INSERT OR IGNORE INTO agent_order_map(...)`。成功插入的一方负责等待命令结果，失败的一方读取已存在命令并等待同一个 `command_id`。
3. 查 `agent_order_map`：
   - 已有 `provider_order_id`：直接回放结果，必要时触发一次 `query_orders` 刷新状态。
   - 已有 `command_id` 但未完成：返回 `submission_unknown` 或等待同一 command，必须附带 `client_order_id`。
   - 只有 pending/running 记录：不得再次 enqueue 新 `place_order`。
4. `place_order` 的 `command_key` 不能带时间桶；同一 `client_order_id` 严格只允许一次真实 `order_volume`。

### 9.2 agent 崩溃恢复

bridge 判断 agent 健康：

- `agent_state.heartbeat_at` 距当前超过 `heartbeat_stale_seconds`：agent 不健康。
- agent 不健康时：
  - `/account` 返回 502 或 stale snapshot。
  - `/orders` 不新建下单命令，返回 `submission_unknown` 或 `bridge_error`，防止无人执行但主应用误以为 accepted。
  - `/orders/query` 可继续从 `agent_order_map` / `agent_order_events` 返回已知状态，但必须标记 `agent_degraded=true`。

agent 启动后：

1. 扫描 `status='running' AND running_deadline_at < now` 的命令。
2. 若 `attempts < max_attempts`，将其重置为 `pending`、`attempts += 1`、清空 `claimed_at/running_deadline_at`。
3. 若已达到 `max_attempts`，置为 `failed`，写 `error_code='max_attempts_exceeded'`。
4. 对未终态订单执行一次 `query_orders` 刷新。
5. 继续处理 `pending` 命令。

### 9.3 回调补偿

`on_order_status` 和 `on_execution_report` 必须写入 `agent_order_events`，并尝试根据 `cl_ord_id` 更新 `agent_order_map.raw_order_json/status`。

即使 `/orders` 同步返回时没有最终成交，后续 `/orders/query` 也能通过事件表返回最新状态。

## 10. 日志与可观测性

保留低噪声日志：

- agent 启动、停止、heartbeat stale。
- 命令从 pending -> running -> succeeded/failed。
- 下单命令超时返回 `submission_unknown`。
- bridge 等待耗时、agent 排队耗时、SDK 执行耗时，灰度期用于对比 gmtrade 后端 P95。
- broker 拒绝：记录 `ord_rej_reason` / `ord_rej_reason_detail`。
- SDK 异常：记录异常类型、action、account_id、command_id、耗时，禁止记录 token。

新增本地诊断路由：

```text
GET /agent/health
GET /agent/commands?status=pending|running|failed&limit=50
GET /agent/orders?client_order_id=...&provider_order_id=...
```

这些路由仍走 bearer 鉴权。

## 11. 分阶段实施计划

### P0：原型探针，不改生产链路

目标：确认 `gm.api` 策略代理在 Windows 当前掘金终端、Python 3.10、`gm>=3.0.185` 下可运行。

任务：

1. 新建一次性 `gm_api_agent_probe.py`。
2. 在掘金终端策略页确认或新建合法 `strategy_id`，并确认该策略绑定目标仿真交易账户；不能用 account_id 代替 strategy_id。
3. 明确三类 token 归属并统一写入 `bridge_config.json`：HTTP bearer 的 `bridge_auth_token`、agent 启动用 `gm_api_token`、bridge 只读 quote 路径用 `gm_quote_token`。
4. 启动 `run(..., mode=MODE_LIVE, token=gm_api_token, serv_addr='127.0.0.1:7001')`。
5. 在 `init` 或 `timer` 中只执行只读探针：
   - `get_cash(account_id)`
   - `get_position(account_id)`
   - `get_orders()`
   - `get_unfinished_orders()`
   - `get_execution_reports()`
6. 验证 `timer(period=250ms)` 与 heartbeat timer 是否能稳定触发；若 SDK 或终端对低间隔不稳定，把 `poll_interval_ms` 上调到稳定值。
7. 不下单。
8. 记录：策略是否启动、账户是否 `State_LOGGEDIN`、资金/持仓是否能返回、终端是否再出现 `1001`。

通过标准：

- agent 能稳定进入 `init`。
- `timer` 能持续触发。
- `get_cash(account_id)` 返回非空 dict。
- `get_position(account_id)` 返回 list。
- `get_orders()` / `get_unfinished_orders()` 不抛异常。

### P1：实现 SQLite store 与 agent 只读路径

任务：

1. 新增 `gm_api_agent_store.py`。
2. 建表：`agent_state`、`agent_commands`、`agent_order_map`、`agent_order_events`。
3. 实现 WAL、`synchronous=NORMAL`、`busy_timeout`、JSON 序列化、命令 claim。
4. `agent_commands` 必须包含 `max_attempts`、`running_deadline_at`、`hard_timeout_seconds`；`agent_order_events` 必须实现 `events_retention_days` 清理。
5. 新增 `gm_api_agent.py`，先只处理：
   - `health_ping`
   - `account_snapshot`
   - `query_orders`
6. heartbeat 使用独立 timer，命令处理 timer 不负责唯一心跳来源。
7. 新增 `gm_api_agent_client.py`，bridge 可通过 50ms SQLite 轮询等待结果并在超时后返回兼容 payload。
8. `bridge_config.json` 增加 `trade_backend=gm_api_agent` 但默认仍为 `gmtrade`。

通过标准：

- `/agent/health` 能显示 heartbeat。
- `/account` 在 `gm_api_agent` 后端下可返回与当前 `gmtrade` 后端同形结构。
- `/orders/query` 可返回日内订单列表或空列表，不影响 q-hunter 对账代码。

### P2：实现下单路径，但先灰度手动触发

任务：

1. 实现 `place_order` 命令。
2. bridge 使用 `INSERT OR IGNORE` 原子创建 `agent_commands` 与 `agent_order_map`，禁止并发请求重复 enqueue。
3. agent 领取命令后先写 `running` 与 `running_deadline_at`，再调用 `order_volume(...)`。
4. `order_volume(...)` 返回非空列表后，在同一 SQLite 事务写入 `provider_order_id=cl_ord_id`、`raw_order_json`、`last_result_json`。
5. `order_volume(...)` 返回空列表时写 `submission_unknown` 并 enqueue 一次 `query_orders` 兜底。
6. bridge 等待 `command_timeout_seconds`：
   - 成功：返回当前 `/orders` 同形 payload，quote 校验字段仍由 bridge 生成。
   - 超时：返回 `submission_unknown`，附带 `client_order_id`、`command_id`、`provider_order_id=null`。
7. 实现 `on_order_status` / `on_execution_report` 回写。
8. 增加手动诊断脚本，只允许指定一只低风险标的和最小数量，避免自动盘中链路直接启用。

通过标准：

- 相同 `client_order_id` 重复请求不会重复下单。
- 下单返回的 `provider_order_id` 能在 `/orders/query` 查回。
- `filled_quantity`、`avg_fill_price`、`ord_rej_reason_detail` 能被 `BridgeAdapter` 消费。

### P3：实现撤单与订单对账完整链路

任务：

1. 实现 `cancel_order` 命令。
2. `order_cancel([{'cl_ord_id': ..., 'account_id': ...}])` 后立即返回 `pending_cancel` 或 SDK 返回状态。
3. `/orders/query` 合并：
   - 同步返回订单
   - `get_orders()` 主列表
   - `get_unfinished_orders()` 补充
   - `get_execution_reports()` 成交回报
   - `agent_order_events` 回调事件
   - `agent_order_map` synthetic 记录
4. 验证 q-hunter `reconcile_orders(...)` 能把未终态订单推进到终态。
5. 验证 `find_same_day_blocking_sell_trade(...)` 不因 agent synthetic 记录失效。

通过标准：

- 撤单请求后，对账能变为 `cancelled` / `partially_cancelled` / `pending_cancel`。
- 成交回报能更新 `filled_quantity` 与 `filled_price`。
- broker 拒绝能进入 `broker_rejected` / `rejected` 路径，并触发既有重试分类。

### P4：灰度切换

任务：

1. `bridge_config.json` 将 `trade_backend` 从 `gmtrade` 改为 `gm_api_agent`。
2. 先手动调用：
   - `/agent/health`
   - `/account`
   - `/orders/query`
3. 再开放 q-hunter 盘中链路。
4. 观察一整个交易日：
   - agent heartbeat 与 heartbeat stale 次数
   - pending/running 命令积压
   - `submission_unknown` 数量
   - `orders/query not found` 数量
   - q-hunter 本地 `PaperTrade` 终态比例
   - `/orders`、`/orders/query` P95 延时，并与 gmtrade 后端对比
5. 设置回滚触发条件：例如 30 分钟内 heartbeat stale 超过 3 次、`submission_unknown` 比例超过当日下单数 5%、pending/running 积压超过 10 条或任一命令超过 `max_running_seconds` 后无法恢复。
6. 回滚方式：停止 agent，将 `trade_backend` 改回 `gmtrade`，重启 bridge。

## 12. Tasklist

### 12.1 设计与探针

- [ ] 确认 Windows 掘金终端版本、Python 版本、`gm` 版本、交易账户 ID。
- [ ] 确认或新建掘金策略 ID，并确认该策略绑定目标仿真账户。
- [ ] 确认 `bridge_auth_token`、`gm_api_token`、`gm_quote_token` 三类 token 归属并统一写入 `bridge_config.json`；实现前不得把 token 写入 SQLite。
- [ ] 编写 `gm_api_agent_probe.py`，只跑只读函数，不下单。
- [ ] 在 Windows 父目录启动 probe，验证 `run(..., MODE_LIVE, serv_addr='127.0.0.1:7001')` 可用。
- [ ] 探针额外验证 `timer(period=250ms)` 与独立 heartbeat timer 是否稳定触发。
- [ ] 记录 `get_cash(account_id)`、`get_position(account_id)`、`get_orders()`、`get_unfinished_orders()`、`get_execution_reports()` 的返回形态。
- [ ] 若 probe 仍报 `1001` 或账户未登录，停止迁移实现，先处理终端登录态。

### 12.2 存储层

- [ ] 新增 `gmtrade_bridge/gm_api_agent_store.py`。
- [ ] 初始化 SQLite WAL、`synchronous=NORMAL` 与 `busy_timeout`。
- [ ] 建表 `agent_state`。
- [ ] 建表 `agent_commands`，包含 `max_attempts`、`running_deadline_at`、`hard_timeout_seconds`。
- [ ] 建表 `agent_order_map`，保持 `account_id + client_order_id` 幂等语义。
- [ ] 建表 `agent_order_events`，实现 `events_retention_days` 清理任务。
- [ ] 实现 `enqueue_command(...)`，使用 `INSERT OR IGNORE` 按 `command_key` 原子幂等插入。
- [ ] 实现 `claim_pending(...)`，原子领取 pending 命令并写 `running_deadline_at`。
- [ ] 实现 stale running 复位：未超过 `max_attempts` 重置 pending，超过则 failed。
- [ ] 实现 `complete_command(...)` / `fail_command(...)`。
- [ ] 实现 heartbeat 写入与 stale 判断。

### 12.3 agent 进程

- [ ] 新增 `gmtrade_bridge/gm_api_agent.py`。
- [ ] 在 `init(context)` 初始化 store、写 started 状态、执行 stale running 复位、注册独立 heartbeat timer 与命令处理 timer。
- [ ] 在每条 SDK 调用前后写 heartbeat，避免慢调用导致误判 agent stale。
- [ ] 实现命令 hard timeout；若 SDK worker 线程模型不安全，则改用进程级 watchdog 和 agent 自动重启策略。
- [ ] 实现 `account_snapshot` 命令。
- [ ] 实现 `query_orders` 命令。
- [ ] 实现 `place_order` 命令，覆盖 `order_volume` 返回空列表路径。
- [ ] 实现 `cancel_order` 命令。
- [ ] 实现 `on_order_status(context, order)` 回调落库。
- [ ] 实现 `on_execution_report(context, execrpt)` 回调落库。
- [ ] 所有 SDK 调用异常必须写入 command failure，禁止吞异常后返回空成功。

### 12.4 bridge client 与后端抽象

- [ ] 新增 `gmtrade_bridge/trade_backend_base.py`。
- [ ] 新增或抽取 `gmtrade_bridge/gmtrade_backend.py`，保持现有 gmtrade 行为。
- [ ] 新增 `gmtrade_bridge/gm_api_agent_client.py`。
- [ ] 在 `BridgeRuntimeConfig` 增加 `trade_backend`、`bridge_auth_token`、`gm_quote_token`、`gm_api_agent` 配置。
- [ ] 修改 `_extract_token(...)`：在 agent 模式下做 HTTP bearer 校验，而不是把 bearer 当 SDK token 传入 agent 或 quote 路径。
- [ ] quote / market / instruments 路径改为从 `gm_quote_token` 读取 SDK token，不能复用 bearer。
- [ ] 实现 bridge 等待命令完成的 SQLite 轮询策略：默认 50ms，整体受 `command_timeout_seconds` 控制。
- [ ] `main.py` 路由改为调用 `TradeBackend`，HTTP 路由签名和响应结构保持不变。
- [ ] 保留 `gmtrade` 后端为默认值和回滚路径。

### 12.5 HTTP 契约与标准化

- [ ] `/account` 返回字段对齐当前 `_fetch_account_snapshot(...)` 输出。
- [ ] `/orders` 返回字段对齐当前 `_build_submit_order_response(...)` 输出，quote 校验字段仍由 bridge 生成，agent 不参与 quote 校验。
- [ ] `/orders/cancel` 返回字段对齐当前 cancel response。
- [ ] `/orders/query` 返回 `items`，每个 item 可被 `BridgeAdapter._normalize_order_status(...)` 消费。
- [ ] `/orders/query` 维持当前语义：列表查询无结果返回 `200 + items=[]`；指定订单明确查不到返回 404。
- [ ] 保证 `provider_order_id` 优先使用 `cl_ord_id`。
- [ ] 保证 `client_order_id` 可从 `agent_order_map` 反查。
- [ ] 保证 `filled_quantity` 与 `filled_volume` 同时存在，优先来自 SDK `filled_volume` 或 execution reports 汇总。
- [ ] 保证 `avg_fill_price` 优先来自 `filled_vwap` 或执行回报加权均价。
- [ ] 保证 broker 拒绝字段 `ord_rej_reason` / `ord_rej_reason_detail` 原样透传。

### 12.6 诊断与运维

- [ ] 新增 `GET /agent/health`。
- [ ] 新增 `GET /agent/commands` 诊断路由。
- [ ] 新增 `GET /agent/orders` 诊断路由。
- [ ] 日志中禁止打印 token。
- [ ] agent 启停、heartbeat stale、命令失败、下单超时、broker 拒绝必须有日志。
- [ ] 写 Windows 启动命令到运维说明或部署脚本注释中。
- [ ] 确保 bridge 和 agent 都从 `C:\Users\Xuefe\Downloads` 这类父目录启动，避免包导入失败。

### 12.7 灰度验证

- [ ] agent 后端只读模式验证 `/account`。
- [ ] agent 后端只读模式验证 `/orders/query`。
- [ ] 手动最小数量下单验证 `/orders`。
- [ ] 手动撤单验证 `/orders/cancel`。
- [ ] q-hunter `sync_positions(...)` 能同步账户。
- [ ] q-hunter `reconcile_orders(...)` 能推进订单终态。
- [ ] q-hunter `retry_rejected_orders(...)` 不重复提交已执行命令。
- [ ] 对比 agent 后端与 gmtrade 后端的 `/orders`、`/orders/query` P95 延时。
- [ ] 设置并演练回滚触发条件：heartbeat stale、submission_unknown 比例、pending/running 积压、stale running 无法恢复。
- [ ] 观察一整个交易日后再考虑作为默认后端。

## 13. 必须避免的实现错误

1. 不要在 FastAPI 请求线程里调用 `gm.api.run()`。
2. 不要为每个 HTTP 请求启动一个策略进程。
3. 不要把 q-hunter 的 `client_order_id` 直接假设为掘金 `cl_ord_id`；必须保存映射。
4. 不要在 `/orders` 超时后删除命令；这会导致后续无法找回真实下单结果。
5. 不要把 agent 不健康误报为 broker 拒单；agent 不健康应是 bridge/agent 层错误或 submission_unknown。
6. 不要在 SQLite、日志、HTTP response 中写明文 token。
7. 不要移除 `gmtrade` 后端，直到 agent 至少完整跑过一个交易日且可回滚。
8. 不要修改 q-hunter 主应用的候选池、盘中调度、订单重试语义；本迁移只替换 Windows bridge 交易后端。

## 14. 完成标准

可以认为本方案实现完成，必须同时满足：

1. `trade_backend=gmtrade` 时行为与当前版本一致。
2. `trade_backend=gm_api_agent` 时 `/account`、`/orders`、`/orders/query`、`/orders/cancel` 均返回与当前 `BridgeAdapter` 兼容的结构。
3. agent 崩溃重启后，未完成命令不会丢失，已执行下单不会重复提交。
4. `client_order_id -> provider_order_id` 映射可持久恢复。
5. `on_order_status` / `on_execution_report` 能补偿更新订单状态。
6. q-hunter 的 `sync_positions`、`reconcile_orders`、`retry_rejected_orders`、同日卖单阻塞逻辑无需业务改造即可正常工作。
7. Windows 侧可通过配置一键回滚到 `gmtrade`。
