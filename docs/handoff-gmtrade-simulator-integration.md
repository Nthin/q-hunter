# gmtrade 模拟盘接入现状

本文件描述仓库当前已经落地的模拟盘接入行为，重点说明 **显式接入开关、gmtrade provider 语义、HTTP bridge / 原生 gmtrade 适配逻辑，以及前端页面与后端状态边界**。

## 文档定位

- 这是当前实现说明，不再作为阶段性交接提示词使用
- 结论一律以当前代码为准：
  - `app/api/simulator.py`
  - `app/services/simulator_integration_service.py`
  - `app/main.py`
  - `app/static/index.html`
  - `app/static/app.js`
  - `gmtrade_bridge/main.py`

## 当前接入目标

当前仓库围绕以下链路工作：

> 识别量化事件 -> 生成策略提示 -> 回放纸面交易 -> 将当前事件提交到外部模拟盘

这里的“外部模拟盘”当前统一按 **`gmtrade_simulator` 语义** 组织；前端和后端都已经切到显式“仿真交易接入”开关，不再提供仓库内置桥接演示链路。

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

### 外部 bridge 契约

当前主应用期望对接的外部 HTTP bridge 契约为：

- `GET /health`
- `GET /account?account_id=...`
- `POST /orders`

该契约由独立服务提供，当前仓库中的参考实现位于 `gmtrade_bridge/main.py`，不再由 `app/main.py` 内嵌挂载。

## 配置模型

`app/schemas/simulator.py` 中当前请求模型为：

- `provider`：默认值 `gmtrade_simulator`
- `base_url`：默认空字符串
- `account_id`：默认空字符串
- `api_token`
- `enabled`：默认 `False`

说明：`provider` 字段仍保留在协议里，但前端不再暴露 provider 选择器，后端会把它归一化为 `gmtrade_simulator`。

## 开关与校验语义

当前行为是：

- 默认关闭仿真交易接入
- 只有在用户显式开启时，才允许外部模拟盘动作
- 开启前必须完整填写并保存：
  - `base_url`
  - `account_id`
  - `api_token`

关闭状态下：

- `POST /api/simulator/test-connection` 会返回 `400`
- `POST /api/simulator/sync-account` 会返回 `400`
- `POST /api/simulator/events/{event_id}/submit` 会返回 `400`

当前错误文案统一围绕“仿真交易接入未开启”或“开启前缺少必填项”。

## 适配器选择逻辑

`app/services/simulator_integration_service.py` 当前核心逻辑可以概括为：

1. `provider` 会先被归一化为 `gmtrade_simulator`
2. 若当前配置未开启，直接拒绝执行外部模拟盘动作
3. 若 `base_url` 是 `http://` 或 `https://` 地址，且当前环境没有安装 gmtrade，则走 `HttpSimulatorAdapter`
4. 否则走 `GmTradeSimulatorAdapter`

### 一个容易误解的点

`gmtrade_simulator` **并不等于一定走 HTTP bridge**。

只有同时满足下面两个条件，才会触发 HTTP bridge 路径：

- `base_url` 明确是 HTTP/HTTPS 地址
- 当前环境不可用 gmtrade 原生 SDK

与旧实现不同，当前后端**不会再对空 `base_url` 自动补默认 endpoint**；空地址会被视为未完整配置。

## 当前推荐运行路径

在当前仓库下，推荐路径是：

- provider：`gmtrade_simulator`
- base_url：指向独立部署的 gmtrade bridge，例如 `http://47.103.113.160:44000`
- account_id：真实仿真账户 ID
- api_token：真实 API Token

在这条路径下：

- 模拟盘语义仍然保持为 `gmtrade_simulator`
- 主项目通过 HTTP bridge 或兼容环境里的 gmtrade 原生 SDK 访问外部模拟盘
- 可以在 Python 3.13 主项目里跑通保存配置、测连接、同步账户、提交事件的完整链路

## 前端默认行为

当前前端实现位于 `app/static/index.html` 与 `app/static/app.js`，当前行为包括：

- 页面不再暴露 provider 下拉，而是提供单一“仿真交易接入”开关
- 默认文案强调“默认关闭，开启前必须填写服务器地址、账户 ID 与 API Token”
- 默认 bridge 地址填充值仍可指向远程 bridge，但页面真实状态以 `/api/simulator/state` 为准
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

## 外部 bridge 契约摘要

当前主应用对接独立 bridge 时，关键字段语义是：

- `GET /health`：返回 bridge 健康状态
- `GET /account?account_id=...`：返回账户快照，包括 `cash / available_cash / market_value / total_equity / position_count / positions / note`
- `POST /orders`：提交委托，返回 `provider_order_id / order_status / filled_quantity / avg_fill_price / message / account`

其中：

- 主应用会把 `api_token` 以 `Authorization: Bearer <token>` 形式转发给 bridge
- `account_id` 由前端保存到主应用，再由主应用传给 bridge
- `gmtrade_bridge/main.py` 是当前仓库中的参考实现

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
- 服务启动、读取状态、保存配置时会主动清理历史内置桥接残留数据（例如旧演示账户或旧演示地址模式对应的配置与历史）

## 当前限制

- 主项目要求 `Python >= 3.13`，而 gmtrade 官方 wheel 当前并未覆盖该运行环境
- 因此当前建议通过独立 HTTP bridge 或兼容环境运行原生 gmtrade SDK
- 当前仓库不再内置桥接演示链路，联调必须依赖真实 bridge 地址、真实账户 ID 与真实 API Token
- provider 虽然仍存在于协议里，但页面和后端当前都围绕 `gmtrade_simulator` 这条路径维护

## 最小使用流程

1. 启动主服务：`uv run uvicorn app.main:app --host 127.0.0.1 --port 8000`
2. 打开工作台：`http://127.0.0.1:8000/`
3. 先执行一次“初始化演示数据”
4. 选择任意事件
5. 在“设置与接入”里填写：
   - 服务器地址
   - 账户 ID
   - API Token
6. 打开“仿真交易接入”开关并保存配置
7. 依次执行：
   - 保存模拟盘配置
   - 测试连接
   - 同步账户
   - 提交当前事件

这条路径是当前仓库中与实现最一致的真实仿真联调流程。
