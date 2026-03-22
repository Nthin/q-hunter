# 下一个 Agent 接续提示词：gmtrade 模拟盘接入

你现在接手的项目是：`quan_omission_seeker`。

当前主任务不是泛化做量化，也不是单纯看行情，而是始终围绕这个根本目标推进：

> 识别市场中的量化操作画像 -> 匹配内置交易策略模板 -> 跟踪这些模板在模拟盘中的效果

## 1. 必须遵守的约束

### 用户/仓库级硬约束
- 始终使用简体中文
- 不要提问阻塞流程
- 不要让用户做选择
- 直接按最合理默认方案推进
- 不要使用 LSP
- 不要操作当前工程之外的文件
- 不要新增测试文件
- 不要新增文档，除非用户明确要求（本文件即用户本次明确要求新增的 handoff 文件）
- 不要主动跑测试套件
- 每次修改必须遵守最小范围变更

### 允许的验证方式
只允许：
- `uv run python -m py_compile ...`
- `uv run python -c ...`
- `node --check app/static/app.js`

### Python 相关
- 运行 Python 优先用 `uv run`
- 不要直接依赖系统 `python3`

## 2. 项目目标与业务背景

用户反复强调：

### 根本目标
不是：
- 为了泛化做量化
- 为了单纯看行情

而是：
- 从别人的量化操作中找获利空间
- 所有字段/页面/链路都必须服务于：
  - 量化操作识别
  - 内置策略匹配
  - 模拟盘效果追踪

### 当前主线能力
系统已经从最初的“事件 -> 风险提示”推进到：
- 量化操作画像识别
- 内置策略模板匹配
- 事件级纸面交易
- 时间线资金池效果跟踪
- 外部模拟盘接入骨架
- 现在进一步推进到：默认以 gmtrade 语义完成可运行的外部模拟盘接入链路

## 3. 关于模拟盘系统选型的关键结论

已做过调研，候选包括：
- QMT / miniQMT
- 掘金量化仿真（gmtrade）
- 同花顺 SuperMind

### 当前默认选型
> 掘金量化仿真（gmtrade）

### 选它的原因
- 有公开仿真服务
- Python SDK 明确
- 账户 / 持仓 / 委托查询接口比较清晰
- 比 miniQMT 更适合当前项目快速落地

### 关键技术冲突
- `gmtrade` 官方 wheel 目前只覆盖到 Python cp310
- 当前项目 `pyproject.toml` 是：`requires-python = ">=3.13"`

所以：
- 不能把 gmtrade 硬塞进主项目依赖
- 正确策略是：
  - 主项目保留 `gmtrade_simulator` provider 语义
  - 主项目环境缺少 gmtrade 时，优先走 HTTP bridge
  - 当前仓库已经内置一个本地 bridge demo
  - 这样可以在 Python 3.13 下跑通完整成功链路

## 4. 当前已完成的大块工作

### 4.1 事件/策略/纸面交易/资金池主线
已完成：
- `PaperTradeReplayPoint`
- 事件驱动回放路径
- `PaperPortfolioSnapshot`
- `asof_ts`
- `timeline_seq`
- latest snapshot / peak position / realized pnl / return / max drawdown
- `operation_profile`
- `strategy_family`
- `strategy_template`
- `dominant_operation_profile`
- `dominant_strategy_template`

### 4.2 历史策略快照优先读取
已完成：
- `PaperTrade` 持久化大量策略快照字段
- `EventDetail` / `EventDecisionResponse` 优先读历史策略快照
- 去掉读链路自动回填
- 回填改成显式入口：`POST /api/mvp/backfill-strategy-metadata`
- 前端已有显式“回填历史策略元数据”按钮

### 4.3 外部模拟盘接入主单元
已完成：
- `BrokerSimulatorConfig`
- `BrokerSimulatorAccountSnapshot`
- `BrokerSimulatorOrder`
- `SimulatorIntegrationService`
- `app/api/simulator.py`
- 页面中新增“外部模拟盘接入”区块
- 支持：
  - 保存模拟盘配置
  - 测连接
  - 同步账户
  - 提交当前事件到外部模拟盘
  - 查询当前事件最新外部委托
  - 查询 simulator state

## 5. 此前修掉的重要 bug

### MultipleResultsFound 问题
此前真实遇到过：
- `app/services/simulator_integration_service.py`
  - `_build_state()`
  - `_get_latest_event_order()`
  - 以及配置读取链路
- 对排序查询错误使用了 `scalar_one_or_none()`
- 在数据库已有多条记录时触发 `MultipleResultsFound`

### 已修复策略
相关读取路径已经统一为：
- `order_by(...).limit(1).scalar_one_or_none()`

重点已收口到：
- `_get_or_create_config()`
- `_require_enabled_config()`
- `_build_state()`
- `_get_latest_event_order()`

这块当前不再是主要阻塞点。

## 6. 当前关键代码状态（非常重要）

### 6.1 `app/services/simulator_integration_service.py`
这是当前外部模拟盘接入核心文件。

#### 已具备的关键逻辑
- `_GMTRADE_DEFAULT_BASE_URL = "api.myquant.cn:9000"`
- `_resolve_simulator_base_url(provider, value)`
  - `gmtrade_simulator` 且地址为空时，回填默认 gmtrade 地址
- `_record_connection_failure(session, config, message)`
  - 失败时落库：
    - `connection_status = "error"`
    - `connection_error`
    - `last_checked_at`
- `_run_simulator_action(session, config, action, fallback_message)`
  - 包装 provider 调用
  - 捕获 `ValueError`
  - 也捕获其他运行时异常并转成 `ValueError`
  - 同时把失败状态写回 DB

#### `configure()` 现状
- 启用一个 provider 时会禁用其他 provider
- 保存配置时会清空旧状态：
  - `connection_status = None`
  - `connection_error = None`
  - `last_checked_at = None`

#### `test_connection()` / `sync_account()` / `submit_event()`
都已经统一走 `_run_simulator_action(...)`

#### gmtrade bridge fallback 逻辑
这是当前最关键的接入能力。

当前逻辑是：
- 如果 `provider == "gmtrade_simulator"`
- 且 `base_url` 是 `http://` 或 `https://`
- 且当前环境没有安装 gmtrade (`_is_gmtrade_available() == False`)
- 那么自动使用 `HttpSimulatorAdapter`
- 否则才使用 `GmTradeSimulatorAdapter`

也就是说：

> 在 Python 3.13 主项目里，即使 provider 仍然是 `gmtrade_simulator`，只要 `base_url` 指向 HTTP bridge，就能跑成功链路。

#### `submit_event()` 当前还有一处关键补充
构造 `order_request` 时已额外带上：
- `account_id`

便于 bridge demo 回传一致的账户信息。

### 6.2 `app/simulator_bridge_demo.py`
这是本轮新增的本地 bridge demo。

#### 提供的路由
- `GET /bridge-demo/health`
- `GET /bridge-demo/account?account_id=...`
- `POST /bridge-demo/orders`

#### 返回结构目标
完全对齐 `HttpSimulatorAdapter` 当前预期。

##### `GET /bridge-demo/health`
返回：

```json
{
  "status": "ok",
  "provider": "bridge_demo",
  "message": "local bridge demo ready"
}
```

##### `GET /bridge-demo/account`
返回示例：

```json
{
  "account_id": "paper-demo",
  "cash": 100000.0,
  "available_cash": 98000.0,
  "market_value": 2010.0,
  "total_equity": 100010.0,
  "position_count": 1,
  "positions": [
    {
      "symbol": "600000.SH",
      "quantity": 200,
      "available_quantity": 200,
      "avg_cost": 9.82,
      "market_price": 10.05,
      "market_value": 2010.0
    }
  ],
  "note": "来自仓库内置本地 bridge demo。"
}
```

##### `POST /bridge-demo/orders`
返回兼容下单响应，字段包括：
- `provider_order_id`
- `order_side`
- `order_type`
- `requested_quantity`
- `limit_price`
- `order_status = "submitted"`
- `filled_quantity = 0`
- `avg_fill_price = null`
- `message = "bridge demo 委托已受理。"`
- `account = {...}`

#### 当前意义
这个 demo 让你在没有 gmtrade wheel 的 Python 3.13 环境里，也能直接把“默认选型为 gmtrade”的主链路跑通。

### 6.3 `app/main.py`
已注册：
- `simulator_bridge_demo_router`

因此当前主服务启动后，直接暴露：
- `/bridge-demo/health`
- `/bridge-demo/account`
- `/bridge-demo/orders`

### 6.4 前端 `app/static/index.html`
外部模拟盘区块当前默认值已经改成：
- provider 默认：`gmtrade_simulator`
- base_url 默认：`http://127.0.0.1:8000/bridge-demo`

说明文案也已更新为：
- 默认选型是 gmtrade
- 仓库内置本地 bridge demo
- 可以直接走通成功链路

按钮已全部显式：
- `type="button"`

避免 submit 干扰。

### 6.5 前端 `app/static/app.js`
当前 simulator UI 状态逻辑已经过一轮收口。

#### 当前状态字段

```js
state = {
  selectedEventId,
  events,
  eventsRequestToken,
  detailRequestToken,
  simulatorState,
  selectedSimulatorOrder,
  simulatorBaseUrlTouched
}
```

#### 关键常量

```js
const LOCAL_BRIDGE_DEMO_URL = "http://127.0.0.1:8000/bridge-demo";
```

#### 关键行为
- 未配置时默认回填 bridge demo 地址
- `gmtrade_simulator` 仅要求 `account_id` 必填
- `http_simulator` 仍要求 `base_url + account_id`
- 模拟盘操作失败时，不再调用 `showError()` 把整页打成错误
- 而是刷新 simulator state，让右下角区块显示真实失败信息
- 当前事件已有外部委托时，不会因为刷新 state 而被错误清空

#### 已修过的前端坑
曾经有：
- `loadSimulatorState()` 调 `renderSimulatorState(payload, null)`
- 这会把当前事件外部委托展示清空

现在已经修成：
- `renderSimulatorState(payload, state.selectedSimulatorOrder)`

## 7. 当前服务启动与人工操作流程

### 当前服务地址
主服务：
- `http://127.0.0.1:8000/`

### 当前服务启动命令
若 8000 端口未被占用，可直接以前台方式启动：

```bash
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

若需要后台启动，可使用：

```bash
nohup uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 >/tmp/quan_omission_seeker_uvicorn.log 2>&1 &
```

启动后可用以下方式确认服务健康：

```bash
uv run python -c "from urllib.request import urlopen; print(urlopen('http://127.0.0.1:8000/health').read().decode())"
```

如果 `8000` 端口已被旧进程占用，先检查监听进程再决定是否重启当前代码版本：

```bash
lsof -n -P -iTCP:8000 -sTCP:LISTEN
```

### 当前人工操作流程
1. 打开：`http://127.0.0.1:8000/`
2. 点击：`初始化演示数据`
3. 在左侧事件列表选中任意事件
4. 在右下角“外部模拟盘接入”区块保持：
   - provider = `掘金仿真（gmtrade）`
   - base_url = `http://127.0.0.1:8000/bridge-demo`
   - account_id = `paper-demo`
   - token 可留空
5. 依次点击：
   - `保存模拟盘配置`
   - `测试连接`
   - `同步账户`
   - `提交当前事件`

### 当前预期页面效果
- 连接状态显示 `ok`
- 账户权益 / 可用资金更新
- 最新委托显示：
  - `submitted`
  - 外部单号
  - 数量
  - 价格

## 8. 已经做过的验证（下一个 agent 不要重复凭空假设）

### 8.1 语法/编译验证
已跑过：

```bash
uv run python -m py_compile app/main.py app/services/simulator_integration_service.py app/simulator_bridge_demo.py app/api/simulator.py app/db/models.py
node --check app/static/app.js
```

### 8.2 路由存在性验证
已跑过：

```bash
uv run python -c "from app.main import app; paths=sorted({route.path for route in app.routes}); required=['/bridge-demo/health','/bridge-demo/account','/bridge-demo/orders','/api/simulator/state']; missing=[p for p in required if p not in paths]; assert not missing, missing; print('routes_ok')"
```

输出：
- `routes_ok`

### 8.3 bridge demo 独立 HTTP 链路验证
已验证：
- `/bridge-demo/health`
- `/bridge-demo/account?account_id=paper-demo`
- `POST /bridge-demo/orders`

结果：
- `bridge_demo_http_ok`

### 8.4 主服务 API 完整模拟盘链路验证
已验证：
- `POST /api/simulator/configure`
- `POST /api/simulator/test-connection`
- `POST /api/simulator/sync-account`
- `POST /api/simulator/events/1/submit`
- `GET /api/simulator/events/1`

成功证明：
- `provider` 仍然可以保持 `gmtrade_simulator`
- 在当前无 gmtrade wheel 环境里
- 只要 `base_url` 指向本地 bridge demo
- 外部模拟盘完整链路就能成功走通

## 9. 当前工作区里最相关的文件

### 核心后端
- `app/main.py`
- `app/api/router.py`
- `app/api/simulator.py`
- `app/services/simulator_integration_service.py`
- `app/simulator_bridge_demo.py`
- `app/db/models.py`
- `app/schemas/simulator.py`

### MVP / 演示数据
- `app/services/mvp_bootstrap_service.py`
- `app/api/mvp.py`

### 纸面交易 / 策略 / 事件
- `app/services/paper_trading_service.py`
- `app/services/paper_portfolio_service.py`
- `app/services/strategy_service.py`
- `app/services/event_service.py`
- `app/services/dashboard_service.py`
- `app/schemas/paper_trading.py`
- `app/schemas/events.py`
- `app/schemas/dashboard.py`

### 前端
- `app/static/index.html`
- `app/static/app.js`
- `app/static/styles.css`

### 需求/计划参考
- `MEMORY.md`
- `docs/deep-research-report.md`
- `docs/superpowers/specs/2026-03-19-a-share-quant-omission-mvp-design.md`
- `docs/superpowers/plans/2026-03-19-a-share-quant-omission-mvp-implementation-plan.md`

## 10. 下一个 agent 最应该继续做什么

按优先级推进：

### P1：把当前 bridge demo 收口成更像真实 gmtrade bridge 的适配层
目标不是引入 gmtrade 主依赖，而是：
- 让 bridge demo 的字段命名、错误语义、更接近真实 gmtrade
- 但仍然保持主项目 Python 3.13 可运行
- 且仍然保持：默认 provider = `gmtrade_simulator`

建议重点看：
- `app/simulator_bridge_demo.py`
- `app/services/simulator_integration_service.py`

### P2：让 UI 更明确说明“当前是 gmtrade bridge 兼容模式”
要求：
- 不能破坏“默认选型是 gmtrade”的叙事
- 但应让用户更清楚：当前成功链路其实走的是 HTTP bridge fallback
- 这部分应尽量少改
- 优先只动：
  - `app/static/index.html`
  - `app/static/app.js`

### P3：进一步收口 simulator 前端状态管理
当前 `app/static/app.js` 里的 simulator 状态逻辑已经比之前稳定，但仍有收口空间：
- `selectedSimulatorOrder`
- `simulatorState`
- `simulatorBaseUrlTouched`

如果你继续优化：
- 必须遵守最小范围修改
- 不要顺手重构过多
- 不要把页面其他区域拖进来

## 11. 如果你要继续开发，建议的执行顺序
1. 先读这几个文件：
   - `app/services/simulator_integration_service.py`
   - `app/simulator_bridge_demo.py`
   - `app/static/app.js`
   - `app/static/index.html`
2. 确认当前主服务仍然跑的是最新代码
3. 用用户允许的方式做最小验证
4. 只在 simulator / bridge 范围内做改动
5. 修改后继续只用以下方式验证：
   - `uv run python -m py_compile ...`
   - `uv run python -c ...`
   - `node --check app/static/app.js`

## 12. 必须记住的事实
- 当前不是“还没接上模拟盘”
- 而是：
  - 已经接上了
  - 并且已经能在本仓库里直接看到成功链路
- 只是这条成功链路当前通过的是：
  - `gmtrade_simulator` 语义
  - + 本地 HTTP bridge demo fallback
- 这正是为了绕开：
  - `gmtrade` wheel 只支持 cp310
  - 主项目是 Python 3.13
- 所以接下来不要再回退到“又只能报未安装 gmtrade”的错误态
