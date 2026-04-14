# Windows GM Bridge Migration Design

**日期**: 2026-04-12  
**范围**: gmtrade_bridge 迁移到 Windows 掘金终端本机，并扩展可用 GM 数据查询 HTTP API  
**状态**: 已批准，待转 implementation plan

---

## 1. 背景

前序排查已经确认：

1. GM SDK 在 Windows 掘金终端本机访问 `127.0.0.1:7001` 时，
   `current_price/current/history/history_n/get_history_symbol/stk_get_index_constituents/get_trading_dates/get_instrumentinfos`
   可用；
2. 同一机器改用 FRP 暴露地址 `47.103.113.160:47001` 后，上述调用全部返回 `1001 无法连接到终端服务`；
3. `subscribe` 通过 FRP 地址时连 `gm.run()` 都无法建立；
4. 现有 `gmtrade_bridge` 部署在服务器侧，继续让服务器通过 FRP 直连终端服务不可行。

因此，本次设计将 GM SDK 调用下沉到 Windows 掘金终端本机，服务器仅通过 HTTP bridge
间接访问，并趁迁移一次性把已验证可用的数据查询能力暴露出来，减少后续反复补接口的成本。

---

## 2. 目标

本次目标：

1. 将 `gmtrade_bridge` 迁移为在 Windows 掘金终端机器本机运行；
2. bridge 内部仅连接本机 `127.0.0.1:7001`，不再通过 FRP 访问 GM 终端服务；
3. 保持现有桥接健康检查、账户、订单相关 HTTP 契约基本不变；
4. 新增一组只读数据查询 HTTP API，覆盖探针验证成功的方法；
5. 对 bridge 代码做最小必要分层，避免继续在单个大文件里累积逻辑；
6. 保证代码可在 Windows + Python 环境下直接通过 `uvicorn` 启动。

---

## 3. 非目标

本次不处理：

1. 不做 GM `subscribe` 的流式推送封装；
2. 不做 WebSocket/SSE；
3. 不做 Windows 服务化、守护、自动重启或托盘化；
4. 不暴露探针验证失败或无权限的 GM 方法；
5. 不一次性重写 Q Hunter 全部业务层去消费新接口；
6. 不做通用 GM API 动态透传路由。

---

## 4. 现状问题

### 4.1 现有部署拓扑错误

当前 bridge 部署在服务器侧，并尝试通过 FRP 访问 Windows 终端服务。实际验证表明，FRP 暴露出来的 `47001` 对 GM SDK
整体不可用，因此当前部署拓扑本身就不成立。

### 4.2 bridge 文件职责混杂

`gmtrade_bridge/main.py` 当前已超过 1500 行，混合了：

1. gmtrade session 管理；
2. quote/query 调用；
3. 参数解析；
4. JSON 序列化；
5. 路由注册。

若继续直接在该文件里堆新接口，后续维护成本会持续上升。

### 4.3 当前数据接口覆盖面不足

现有 bridge 仅对外暴露：

- `/health`
- `/terminal/health`
- `/quotes/snapshot`
- `/session`
- `/account`
- `/orders`
- `/orders/query`

但这次探针已经证明，Windows 本机还有一批稳定可用的只读查询接口。若本轮不一起纳入，后续业务一旦需要又要重复补桥接层。

---

## 5. 设计

### 5.1 部署形态

迁移后的目标拓扑：

1. `gmtrade_bridge` 在 Windows 掘金终端机器运行；
2. bridge 内部通过 `serv_addr=127.0.0.1:7001` 访问终端服务；
3. 通过 FRP 或其他内网穿透方式，对外暴露的是 bridge 自己的 HTTP 端口，而不是 GM 终端端口；
4. 服务器侧 Q Hunter 继续使用 `gmtrade_bridge_base_url` + bearer token 访问 bridge。

这意味着：

- GM SDK ↔ 掘金终端 保持本机访问；
- Q Hunter ↔ bridge 走 HTTP；
- 服务器不再直接感知 GM 终端地址。

### 5.2 代码分层

在保留现有 FastAPI 入口的前提下，将 bridge 内部拆为三层：

1. **gmtrade 会话层**
    - 负责 token、endpoint、account login、session cache、account snapshot、order query / submit；
    - 保留现有 session 复用与错误标记逻辑。

2. **gm quote/query 层**
    - 负责 `set_token`、`set_serv_addr`、方法调用、返回序列化；
    - 统一承接 `current/current_price/history/...` 等只读方法。

3. **HTTP 路由层**
    - 负责鉴权、参数校验、请求模型、响应包装；
    - 避免路由函数直接承载 GM SDK 细节。

本次不是大规模重构，而是按“交易链路”和“只读查询链路”拆开边界，给后续补接口留出稳定挂点。

### 5.3 保留现有接口契约

以下接口保持存在，尽量维持响应语义不变：

- `GET /health`
- `GET /terminal/health`
- `GET /quotes/snapshot`
- `GET /session`
- `GET /account`
- `POST /orders`
- `GET /orders/query`

这样 Q Hunter 现有 `BridgeAdapter`、健康检查代理、模拟交易订单链路无需大改。

### 5.4 新增数据查询接口

本次新增以下只读 HTTP API：

1. `GET /market/current-price`
    - 参数：`symbol`
    - 对应：`gm.current_price`

2. `GET /market/current`
    - 参数：`symbol`
    - 对应：`gm.current`

3. `GET /market/history`
    - 参数：`symbol, frequency, start_time, end_time, adjust, df`
    - 对应：`gm.history`

4. `GET /market/history-n`
    - 参数：`symbol, frequency, count, end_time, adjust, df`
    - 对应：`gm.history_n`

5. `GET /instruments/history-symbol`
    - 参数：`symbol, start_date, end_date`
    - 对应：`gm.get_history_symbol`

6. `GET /instruments/trading-dates`
    - 参数：`exchange, start_date, end_date`
    - 对应：`gm.get_trading_dates`

7. `GET /instruments/info`
    - 参数：`symbols`
    - 对应：`gm.get_instrumentinfos`

8. `GET /indices/constituents`
    - 参数：`index_symbol`
    - 对应：`gm.stk_get_index_constituents`

### 5.5 本轮明确不纳入的 GM 方法

以下方法不纳入 bridge：

1. `stk_get_index_history_constituents`
    - 已验证返回“不支持的服务”；

2. `stk_get_adj_factor`
    - 已验证返回“用户无此数据接口权限”。

它们不属于可稳定交付能力，放进 bridge 只会增加噪音与误导。

### 5.6 统一查询执行器

新增一个只读查询统一执行器，负责：

1. 加载 bridge 运行配置；
2. 调用 `gm.set_token(token)`；
3. 调用 `gm.set_serv_addr(serv_addr)`；
4. 执行目标 GM 方法；
5. 将返回结果转换为 JSON-safe 结构；
6. 将 GM 错误统一映射为 HTTP 错误。

每个新路由只负责：

1. 解析参数；
2. 选择对应方法；
3. 调用统一执行器；
4. 包装响应。

这样后续补一个新查询接口时，不需要复制一整套异常处理与序列化逻辑。

### 5.7 返回结构约定

新增只读接口统一返回 JSON 对象，包含：

- `provider`: 固定为 `gm`
- `function`: GM 方法名
- `params`: 归一化后的调用参数
- `item` 或 `items`
- `count`
- `ts`

该结构兼顾：

1. 便于 Q Hunter 后续直接消费；
2. 保留足够上下文用于调试；
3. 避免把 GM 原始返回完全裸透传给上层。

### 5.8 Windows 运行配置

迁移后的默认 bridge 配置应转为本机模式：

```json
{
  "terminal_enabled": true,
  "serv_addr": "127.0.0.1:7001",
  "strategy_id": "4864d584-28cb-11f1-bcdd-5254003db0a5",
  "terminal_mode": "local",
  "quote_cache_ttl_seconds": 3.0,
  "quote_timeout_seconds": 5.0,
  "allow_submit_without_quote_validation": true,
  "default_sec_type1": 1010
}
```

服务器侧只需要把：

- `GMTRADE_BRIDGE_BASE_URL`

改为 Windows 对外暴露出来的 bridge HTTP 地址。

### 5.9 错误处理语义

新增只读查询接口采用统一错误分层：

1. `1001 无法连接到终端服务`
    - 转为 `502`
    - 响应内附带 `serv_addr`、`terminal_mode`、方法名

2. “无权限”
    - 转为 `403`

3. “不支持的服务”
    - 转为 `501`

4. 参数非法
    - 转为 `400`

5. 其他 GM/序列化异常
    - 转为 `502` 或 `500`

这样可以快速区分：终端没连上、账号权限问题、方法本身不可用，还是 bridge 内部错误。

---

## 6. 影响文件

### 6.1 `gmtrade_bridge/main.py`

责任：

1. 保留 FastAPI 应用装配；
2. 保留已有路由入口；
3. 将 session / quote-query / 路由逻辑逐步下沉到更清晰的辅助模块或函数区块；
4. 注册新增查询接口。

### 6.2 `gmtrade_bridge/bridge_config.json`

责任：

1. 默认切换为 Windows 本机终端模式；
2. 不再使用 FRP 的 GM 终端映射地址。

### 6.3 `gmtrade_bridge/requirements.txt`

责任：

1. 确保 Windows 运行 bridge 所需依赖完整；
2. 保持 `uvicorn` 启动路径可用。

### 6.4 `app/services/bridge_adapter.py`

责任：

1. 新增对上述只读接口的封装方法；
2. 保持现有健康检查、账户、订单接口兼容；
3. 为后续业务层接入预留稳定入口。

### 6.5 `app/services/data/realtime_market.py`

责任：

1. 本轮至少评估并预留切换到新增 bridge 数据接口的接入点；
2. 不要求一次性重写所有业务消费逻辑。

---

## 7. 数据与控制流

### 7.1 迁移前

1. 服务器上的 bridge 尝试通过 FRP 访问 Windows 终端服务；
2. GM SDK 连接层失败，基础查询与 `run()` 均不可用；
3. bridge 只能维持部分服务器侧已实现能力，无法稳定扩展到更多数据接口。

### 7.2 迁移后

1. Windows 本机 bridge 连接 `127.0.0.1:7001`；
2. bridge 暴露 HTTP 端点给服务器访问；
3. Q Hunter 通过 `BridgeAdapter` 访问账户、订单和新增数据接口；
4. 新增查询请求统一走 query executor；
5. 单个新增接口失败仅影响该接口，不应波及订单主链路。

---

## 8. 风险与约束

### 8.1 风险

1. `gmtrade_bridge/main.py` 当前体量较大，拆分过程中若边界处理不当，可能引入现有订单链路回归；
2. Windows 本机依赖环境与服务器不同，需要确保 SDK 导入与 FastAPI 启动链路在 Windows 下真实可运行；
3. 若后续业务层马上接入新增接口，可能暴露返回结构与业务预期不一致的问题。

### 8.2 约束

1. 必须保持现有 `/account`、`/orders`、`/orders/query` 语义稳定；
2. 必须最小化改动范围，不做无关重构；
3. 不新增测试文件；
4. 不把失败/无权限方法假装成可用接口暴露出去；
5. 不将订阅流式能力混入本次迁移范围。

---

## 9. 验收标准

完成后应满足：

1. bridge 能在 Windows 上通过 `uvicorn` 直接启动；
2. bridge 默认使用 `127.0.0.1:7001`，不再依赖 FRP 访问 GM 终端；
3. 现有 `/health`、`/terminal/health`、`/account`、`/orders`、`/orders/query` 不回归；
4. 新增只读接口全部可返回 JSON-safe 结果；
5. `BridgeAdapter` 已有对应方法可供业务层后续直接调用；
6. 失败/无权限接口未被纳入本轮暴露范围；
7. 服务器只需修改 bridge HTTP 地址即可重新接回 Windows bridge。

---

## 10. 实施顺序建议

1. 先整理 bridge 内部边界，抽出只读查询统一执行器；
2. 再补新增 HTTP 路由与响应包装；
3. 更新 Windows 本机配置默认值；
4. 再补 `BridgeAdapter` 对应方法；
5. 最后用已验证成功的 GM 方法逐个对照 HTTP 端点做手工验证。

---

## 11. 后续阶段（不在本次实现）

下一阶段可单独规划：

1. `subscribe`/实时推送链路；
2. Windows 服务化部署；
3. 业务层全面切换到新桥接数据接口；
4. 更通用的数据能力注册表或权限探测机制。
