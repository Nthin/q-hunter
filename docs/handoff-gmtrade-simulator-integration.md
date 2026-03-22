# gmtrade 模拟盘接入现状

本文件描述仓库当前已经落地的模拟盘接入行为，重点说明 **gmtrade provider 语义、HTTP bridge fallback 逻辑、前端默认配置和接口边界**。

## 文档定位

- 这是当前实现说明，不再作为阶段性交接提示词使用
- 结论一律以当前代码为准：
  - `app/api/simulator.py`
  - `app/services/simulator_integration_service.py`
  - `app/simulator_bridge_demo.py`
  - `app/static/index.html`
  - `app/static/app.js`

## 当前接入目标

当前仓库围绕以下链路工作：

> 识别量化事件 -> 生成策略提示 -> 回放纸面交易 -> 将当前事件提交到外部模拟盘

这里的“外部模拟盘”当前默认按 **`gmtrade_simulator` 语义** 组织，但为了适配主项目 `Python >= 3.13` 的运行环境，仓库内又提供了 **HTTP bridge fallback**。

## 当前接口总览

### 模拟盘 API

- `GET /api/simulator/state`
- `GET /api/simulator/connection-logs`
- `GET /api/simulator/orders`
- `GET /api/simulator/events/{event_id}`
- `POST /api/simulator/configure`
- `POST /api/simulator/test-connection`
- `POST /api/simulator/sync-account`
- `POST /api/simulator/events/{event_id}/submit`

### 仓库内置 bridge demo

- `GET /bridge-demo/health`
- `GET /bridge-demo/account?account_id=...`
- `POST /bridge-demo/orders`

这些 bridge demo 路由已经在 `app/main.py` 中注册，跟主应用一起启动。

## 配置模型

`app/schemas/simulator.py` 中当前请求模型为：

- `provider`：默认值 `gmtrade_simulator`
- `base_url`
- `account_id`
- `api_token`
- `enabled`

当前前端页面默认也会把 provider 填成 `gmtrade_simulator`。

## 适配器选择逻辑

`app/services/simulator_integration_service.py` 当前核心逻辑可以概括为：

1. 如果 `provider == "gmtrade_simulator"`
2. 且 `base_url` 是 `http://` 或 `https://` 地址
3. 且当前环境没有安装 gmtrade
4. 则自动走 `HttpSimulatorAdapter`
5. 否则走 `GmTradeSimulatorAdapter`

对于其他 provider，当前也会走 `HttpSimulatorAdapter`。

### 一个容易误解的点

`gmtrade_simulator` **并不等于一定走 HTTP bridge**。

只有同时满足下面两个条件，才会触发 fallback：

- `base_url` 明确是 HTTP/HTTPS 地址
- 当前环境不可用 gmtrade 原生 SDK

如果 `base_url` 留空，后端会通过 `_resolve_simulator_base_url()` 自动补成：

```text
api.myquant.cn:9000
```

这时它不再是 HTTP bridge 地址，因此不会进入 bridge fallback，而是会尝试 gmtrade 原生链路。

## 当前推荐运行路径

在当前仓库和默认前端配置下，推荐路径是：

- provider：`gmtrade_simulator`
- base_url：`http://127.0.0.1:8000/bridge-demo`
- account_id：任意非空值，前端默认工作流通常使用 `paper-demo`

在这条路径下：

- 模拟盘语义仍然保持为 `gmtrade_simulator`
- 实际网络对接走仓库内置 HTTP bridge demo
- 可以在 Python 3.13 主项目里跑通保存配置、测连接、同步账户、提交事件的完整链路

## 前端默认行为

前端实现位于 `app/static/index.html` 与 `app/static/app.js`，当前行为包括：

- 默认 provider 标签：`gmtrade_simulator（默认）`
- 默认 fallback 文案：当前通过本地 HTTP bridge demo fallback 运行
- 默认 bridge 地址常量：`http://127.0.0.1:8000/bridge-demo`
- 页面支持以下操作：
  - 保存模拟盘配置
  - 测试连接
  - 同步账户
  - 提交当前事件
- 页面会同时展示：
  - 当前连接状态
  - 当前账户快照
  - 当前事件最新委托
  - 最近连接日志
  - 委托历史

当前前端在模拟盘操作失败时，会优先刷新 simulator state，而不是把整页打成统一错误态。

## bridge demo 当前契约

### `GET /bridge-demo/health`

返回健康状态，当前固定包含：

- `status = "ok"`
- `provider = "bridge_demo"`
- `message = "local bridge demo ready"`

### `GET /bridge-demo/account`

要求：

- 查询参数 `account_id` 必填

当前返回字段包括：

- `account_id`
- `cash`
- `available_cash`
- `market_value`
- `total_equity`
- `position_count`
- `positions`
- `note`

### `POST /bridge-demo/orders`

当前请求体支持字段包括：

- `client_order_id`
- `event_id`
- `account_id`
- `symbol`
- `order_side`
- `order_type`
- `requested_quantity`
- `limit_price`
- `policy_hint`
- `operation_profile`
- `strategy_template`
- `strategy_action`
- `planned_holding_minutes`

当前返回字段包括：

- `provider_order_id`
- `order_side`
- `order_type`
- `requested_quantity`
- `limit_price`
- `order_status`
- `filled_quantity`
- `avg_fill_price`
- `message`
- `account`

当前 bridge demo 会把下单结果固定为 `submitted`，用于演示链路打通，而不是用于真实撮合仿真。

## 状态落库与可观测性

当前实现会把模拟盘交互的一部分状态写回数据库，包括：

- 当前配置状态
- 最近一次连接状态
- 最近一次连接错误
- 最近检查时间
- 连接日志
- 历史委托

其中：

- 失败路径会通过 `_record_connection_failure()` 把错误写回配置和日志
- `GET /api/simulator/connection-logs` 用于读取最近连接日志
- `GET /api/simulator/orders` 用于读取最近委托历史
- `GET /api/simulator/events/{event_id}` 用于读取当前事件对应的最新外部委托

## 当前限制

- 主项目要求 `Python >= 3.13`，而 gmtrade 官方 wheel 当前并未覆盖该运行环境
- 因此默认可用的稳定演示路径是本地 HTTP bridge fallback，不是原生 gmtrade SDK
- bridge demo 当前只提供健康检查、账户查询和下单受理，不提供真实成交回报与复杂撮合语义
- provider 虽然可以传入其他值，但仓库当前长期维护和页面文案聚焦的仍是 `gmtrade_simulator` 这条路径

## 最小使用流程

1. 启动主服务：`uv run uvicorn app.main:app --host 127.0.0.1 --port 8000`
2. 打开工作台：`http://127.0.0.1:8000/`
3. 先执行一次“初始化演示数据”
4. 选择任意事件
5. 在“设置与接入”或模拟盘区域保持默认 provider 与默认 bridge 地址
6. 依次执行：
   - 保存模拟盘配置
   - 测试连接
   - 同步账户
   - 提交当前事件

这条路径是当前仓库中与实现最一致的模拟盘演示流程。
