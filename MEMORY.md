## 2026-03-22 simulator access truth source

- 设置与接入页面的真实配置来源始终是后端 `/api/simulator/state`，不是 `index.html` 或 `app.js` 里的静态默认值。
- 页面输入框会优先回填数据库里已保存的 `config.base_url / account_id / enabled`；静态默认值只在“尚未保存任何配置”时作为初始填充值。
- 当前实现已经移除仓库内置桥接演示链路，并改成显式“仿真交易接入”开关：默认关闭，开启前必须填写 `base_url + account_id + api_token`。
- `app/api/mvp.py` 与 `app/services/mvp_bootstrap_service.py` 中与 MVP 初始数据相关的命名已收口为 bootstrap/seed 语义，不再使用旧演示命名；这部分仅是 MVP 数据初始化，不属于 simulator 外部接入链路。
- 2026-03-22 本地重启新代码后的关键验证结果：
  - `GET /api/simulator/state` -> `{"config":null,"account":null}`
  - 旧内置健康路由 -> `404`
  - `POST /api/simulator/test-connection` -> `400`，`{"detail":"仿真交易接入未开启。"}`
  - `POST /api/simulator/sync-account` -> `400`，`{"detail":"仿真交易接入未开启。"}`

## 2026-03-22 myquant credential/platform constraints

- 官方资料显示掘金量化终端当前仅支持 Windows；未找到官方 macOS 客户端或功能对等的 Web 终端。
- `api_token` 官方主路径是在终端“系统设置 -> 密钥管理”获取；官方资料还提到官网个人中心/安全设置存在重新生成 Token 的 Web 路径。
- `account_id` 是仿真/实盘账户ID，不是 strategy_id；当前掌握的官方资料里，其获取仍主要依赖终端“账户管理”，未确认有明确的 Web 展示入口。

## 2026-03-23 simulator settings page enable checkbox behavior and oversized checkbox root cause

- 配置页“测试/同步”按钮是否可点击，不取决于是否填写 `account_id/api_token`，而取决于是否勾选“仿真交易接入”开关；前端逻辑位于 `app/static/app.js` 的 `toggleSimulatorButtons()`。
- `saveSimulatorConfig()` 只有在 `enabled=true` 时才校验 `base_url/account_id/api_token` 必填；未勾选时保存会提交禁用配置，容易让人误以为“保存没生效”。
- 配置页勾选框过大不是单独组件样式问题，而是 `app/static/styles.css` 中全局 `input, select` 规则把 checkbox 一并应用了 `min-height: 46px` 和 `padding: 0 14px`。
- 当前 HTML 上虽然有 `label.field.field--checkbox`，但没有对应 `.field--checkbox` 专属 CSS；若要最小范围修复，应优先给该类下的 `input[type="checkbox"]` 添加局部覆盖，而不是直接改整站所有输入框样式。

## 2026-03-23 gmtrade bridge sync-account 500 root causes and official sdk signature mismatches

- 160 服务器运行的就是仓库 `gmtrade_bridge/` 目录中的 Docker 化 bridge；可通过 `gmtrade_bridge/deploy.sh` 重新同步、构建并在远端以 `gmtrade-bridge` 容器重启。
- 之前“测试成功但同步 500”不是 `account_id/token` 本身错误，而是 bridge 代码与远端实际安装的官方 `gmtrade.api` SDK 不兼容。
- 160 容器内实际签名已核实：`get_cash(account=None)`、`get_positions(account=None)`、`account(account_id='', account_alias='')`、`login(*args)`；也就是查询函数接收的是 account 对象，不是 `account_id=` 关键字参数。
- 另一个真实不兼容点是远端 SDK 暴露的是 `get_positions`，不是旧代码里写的 `get_position`；这个错误已在容器日志中被直接证实：`AttributeError: module 'gmtrade.api' has no attribute 'get_position'. Did you mean: 'get_positions'?`
- 为适配官方 SDK，`gmtrade_bridge/main.py` 与 `app/services/simulator_integration_service.py` 都已做两类兼容修复：1) 优先用 `get_positions`，无则回退旧 `get_position`；2) `get_cash/get_positions` 传入已登录的 account 对象而不是 `account_id=`。
- 为适配官方 SDK 返回的复杂对象，bridge 与主服务中的 `_as_plain_object()` 都已升级为递归 JSON-safe 清洗，能处理 `datetime`、`Enum`、`bytes`、嵌套 dict/list/set/tuple 以及带 `__dict__` 的 SDK 模型对象，避免 `/account` 因序列化问题再抛 500。
- 修复并重新部署后，`GET http://47.103.113.160:44000/account?account_id=18262620026` 已返回 `200`；但当前返回体中的 `cash/available_cash/market_value/total_equity` 仍全为 `0.0`，后续排查方向要看官方 SDK 对该账号的 `get_cash(account)` 原始返回，而不要再怀疑前端或同步按钮逻辑。

## 2026-03-23 gmtrade effective simulator account id and bridge session hardening

- 当前本地配置数据库 `data/mvp.sqlite3` 中 `broker_simulator_configs.account_id` 已经切到新的有效 UUID 账户 `83c287fd-2669-11f1-8180-00163e022aa6`；页面表单回填就是直接来自这条数据库记录，不需要再去改前端默认值。
- 旧账号 `18262620026` 在当前环境下不能作为有效资金读取依据；token 本身可用，但要配合新的 UUID 账户才能稳定取到 `cash=1000000.0`。
- `gmtrade` SDK 使用全局态，bridge 做常驻化时必须防止跨请求互相覆盖；最小可行防御是：1) 只保留单活 session cache；2) 所有 `set_token/set_endpoint/login/get_cash/get_positions/order_volume` 调用串行化；3) session TTL 应按 `last_used_at` 而不是 `created_at` 判断。
- 在当前仓库里，后端 `test_connection()` 已被收口为直接复用 `sync_account()`，因此“测试成功”现在等价于“真实账户同步成功”，不再允许 `/health` 成功但账户资金不可读这种伪成功语义。
- 重新部署并 fresh 验证后，`GET /account?account_id=83c287fd-2669-11f1-8180-00163e022aa6` 连续请求稳定返回 `cash/available_cash/total_equity = 1000000.0`；本地主服务 `/api/simulator/sync-account` 也能同步成功，说明当前有效账户与 token 组合已稳定可用。

## 2026-03-23 bridge session state exposure and relogin boundary

- 当前主服务后端已经把 bridge `/session` 状态接入到 `/api/simulator/state` 的 `config.bridge_session_state / bridge_session_error / bridge_session_last_synced_at / bridge_session_has_snapshot` 字段中；这部分是后端已接好、前端此前未展示的状态。
- `last_checked_at` 与 `/api/simulator/test-connection` 仍然视为外部兼容契约；继续收口语义时优先改内部命名和展示，不直接改 DB/API 字段名或公开路由名。
- bridge session 自动重登的最小安全边界是：1) 只对只读账户同步链路做自动重登重试；2) `/orders` 不做失败后自动重放，避免潜在重复下单；3) session 非 `ready` 时不再复用业务调用，但 `/session` 仍应能读到缓存中的错误状态供前端展示。
- 若代码里明明已有 `bridge_session_*` 字段，但 `http://127.0.0.1:8000/api/simulator/state` 或 `/openapi.json` 看不到它们，优先怀疑本地 uvicorn 仍在跑旧加载态，而不是再次误判为 service/schema 未接线；可用“文件修改时间晚于 uvicorn 进程启动时间 + 直接用 `.venv/bin/python` 调 `SimulatorIntegrationService().get_state()` 能看到新字段”这组证据快速确认。

## 2026-03-23 gmtrade order status normalization and live polling finding

- gmtrade 返回的订单状态码 `1` 高可信语义是 `OrderStatus_New`，即“已报/已提交，等待成交”；后端若直接透传字符串 `"1"`，前端无法稳定映射成可读状态，最小修复应在 `app/services/simulator_integration_service.py` 内统一归一化为 `submitted` 等语义值，同时保留 `raw_response` 中的原始状态码。
- 已通过当前系统真实触发一次下单：`POST /api/simulator/events/1/submit`，实际参数为 `300750.SZ`、`BUY`、`LIMIT`、`300` 股、`77.4588`；返回的 `provider_order_id` 为 `0365f298-267f-11f1-8180-00163e022aa6`。
- 下单后已多轮轮询 `GET /api/simulator/events/1`、`GET /api/simulator/orders`、`POST /api/simulator/sync-account`：订单一直停留在原始状态码 `1`，`filled_quantity=0`，账户 `cash/available_cash/total_equity` 仍为 `1000000.0`，`position_count=0`；说明当前只能确认“委托提交与回执链路成功”，还不能确认“成交与资金持仓变化已发生”。
- 若代码修改后接口看起来“没生效”，优先检查本地 uvicorn 进程启动时间是否早于代码文件修改时间；本次已再次证实这是高频真因。重启本地 8000 后，事件 1 的接口返回立即从原始码 `"1"` 变为语义值 `submitted`。
- 历史订单状态若在数据库里仍保留旧数字码，最小一致性修复可以放在 `SimulatorIntegrationService.__init__()` 启动路径里做一次轻量回填：遍历 `BrokerSimulatorOrder.order_status`，把可识别数字码改写成统一语义值，避免“接口显示已映射但库里还是旧码”的双轨状态长期存在。

## 2026-03-23 bridge session 404 lifecycle verification hints

- 直接请求 bridge `/session?account_id=...` 时出现 `404 No active gmtrade session`，并不必然表示 bridge 故障；更可能是当前没有活跃缓存 session。后续若调用 `/account` 成功，再查 `/session` 可能恢复为 `ready`，说明 `/account` 具有建会话/刷新快照作用。
- 验证这类现象时，不要混着做长期轮询；应使用受控顺序抓证据：1) 先查 `/session`；2) 再查 `/account`；3) 再查 `/session`；4) 如需验证 TTL，再空闲一段时间后重复。否则容易把“主服务 sync-account 顺手重建 session”误看成 bridge 一直稳定。
- 已完成一次明确的 TTL 受控实验：在 `2026-03-23T07:41:11Z` 建立/刷新 session 后，空闲 `310s` 再查 `/session`，返回 `404 No active gmtrade session`；随后调用 `/account` 返回 `200`，再查 `/session` 立即恢复 `ready`。这与 `gmtrade_bridge/main.py` 中 `_SESSION_IDLE_TTL_SECONDS = 300` 的实现完全一致，可视为“session 超过 TTL 会被清理，而 `/account` 会重建 session”的实证结论。

## 2026-03-24 q_hunter strategy platform approved design baseline

- `docs/superpowers/specs/2026-03-23-q-hunter-strategy-platform-design.md` 已被用户明确批准，当前阶段从设计转入实施计划编写，尚未进入代码实现。
- 用户确认的总方向是“完整产品方案 + 端到端全链路 + 模拟盘闭环优先 + 实盘预留 + 配置驱动优先 + 完整后台控制台 + 基于现状演进”。
- 策略平台的核心约束已锁定：`strategy` 是一等公民；`signal != strategy`；`avoid` 与 `income` 是两类正式策略；`avoid` 必须先于 `income` 执行，`guard` 只是 `avoid` 体系内的角色语义，不是第三类 category。
- 新架构的持久化与运行时根主键是 `orchestration_run` / `orchestration_run_id`，后续 runtime / decision / execution / audit 对象都应围绕它串联，而不再以 `event_id` 或 `PaperTrade` 为中心。
- 当前代码真实边界仍是 MVP 闭环：`EventInstance -> signal_service -> strategy_service -> paper_trading_service -> simulator_integration_service`；仓库里还没有策略注册/插件机制、运行编排实体、人工审核实体、执行控制规则、策略 DSL/YAML 配置入口。
- 下一阶段若继续，应优先参考上述设计稿与后续计划文档，避免再次把策略能力堆回 `strategy_service.py` 或继续强化 `PaperTrade`/`event_id` 为中心的旧路径。

## 2026-03-24 q_hunter implementation plan review corrections

- 计划审阅已发现 4 个必须修正点：1) `manual_review_tasks/manual_review_task_actions` 不能放到 execution 阶段之后，若 runtime 阶段要产出人工审核任务，则相关建表必须前置；2) 人工审核动作接口路径必须统一，当前最小契约是 `/api/orchestration/manual-review-tasks/{task_id}/actions`，不要一半放 orchestration 一半放 execution；3) `Manual Review Gate` 必须位于 `ExecutionIntent` 之前，未审批的 `FinalDecision` 不能进入可提交订单路径；4) Spec 7.1~7.5 中的关键建模项（`trading_constraints`、多层作用域、priority/conflict policy、runtime_readiness、market_regime`）必须在字段级任务里显式落实，不能只靠表名泛化带过。
- 用户已明确表示：审阅完成后无需再次确认，直接进入编码阶段；实施顺序要求“先后端、再前端”，并持续推进直到按计划编码落地且 review 通过。
