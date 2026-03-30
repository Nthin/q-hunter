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

## 2026-03-24 q_hunter task2 current code status and pending quality fixes

- 当前分支仍在 `master`；此前已把设计/计划与 simulator 加固改动一起提交为 `e118bd1`（`feat: harden simulator integration and add q_hunter design docs`），之后继续在 `master` 上直接开发。
- Task 1 已完成最小基础设施改造：`app/core/config.py` 新增 strategy platform feature flags；`app/main.py` 在启动时调用 `ensure_runtime_schema()`；`app/db/base.py` 把 SQLite schema helper 拆分为更细的函数；`app/db/models.py` 增加 strategy platform 常量与五层分段注释锚点。
- Task 2 已完成第一阶段落地并通过规范审阅：`app/db/models.py` 新增 5 张策略定义层表；`app/schemas/strategy_definition.py` 已有 write/read schema 与 `CompiledStrategy`；`app/services/strategy_registry_service.py` 已支持 `list_specs/get_spec/create_spec/create_version/publish_version/get_compile_inputs`；`app/services/strategy_compiler_service.py` 已支持 `compile_strategy/compile_plan`；`app/services/strategy_service.py` 保持 `build_plan()` 兼容并优先走 builtin registry + compiler；`app/api/strategy.py` 已提供最小主接口加 `registry/seed-builtin/resolve`。
- Task 2 代码质量审阅已明确锁定 4 个必须修复的问题，继续工作前不要忘：
  1. `app/services/strategy_seed_service.py` 把 `_resolve_expected_edge_bps()` 的最终值错误写入 `compiler_payload.base_edge_bps`，导致 `app/services/strategy_compiler_service.py` 再按 policy/risk 二次折损，builtin 的 `expected_edge_bps` 会系统性偏低；修复时要保证 `base_edge_bps` 只保存真正基础边值。
  2. `app/db/models.py` 中 `StrategyParameterSet.scope_key` / `StrategyDataRequirement.scope_key` / `StrategyExtensionBinding.scope_key` 当前可空；配合 UniqueConstraint 会让 `global + NULL` 无法真正去重。后续应统一引入类似 `STRATEGY_SCOPE_GLOBAL_KEY = "__global__"` 的哨兵值，并在 seed / registry 写入路径中统一规范 global scope key。
  3. `app/services/strategy_registry_service.py` 目前还没有系统把 `IntegrityError` 转成稳定业务错误；`app/api/strategy.py` 的 404 判断也不能再依赖模糊的错误文案包含关系。后续应把数据库约束冲突明确转换成稳定的 `ValueError`/HTTP 400 或 409，并只对确定的“策略不存在/版本不存在”走 404。
  4. `app/services/strategy_service.py` 的 `_try_build_plan_with_builtin_spec()` 不能继续 `except Exception: return None` 静默吞掉 builtin 编译异常；builtin 链路若出错，应只保留数据库查询失败时的有限兜底，而不是把所有编译问题悄悄回退到 legacy mapping。

## 2026-03-24 q_hunter task2 quality fix final status

- Task 2 的质量修复已经完成并通过最终代码质量复审，当前可以继续推进 Task 3 runtime/orchestration 实现。
- 已修复：builtin seed 的 `base_edge_bps` 二次折损；registry/api 的异常边界与 404/409/400 稳定映射；`strategy_service` 对 builtin 编译异常的静默吞错回退；compiler 对 `0/0.0` 配置值被 falsy 覆盖的问题。
- 已补数据库层 scope 去重硬化：`app/db/models.py` 中三张策略作用域表的 `scope_key` 已改为非空；`StrategyDataRequirement` 补了唯一约束；`app/db/base.py` 的 `ensure_runtime_schema()` 新增了 strategy scope schema 修复逻辑，会在 SQLite 启动时清洗 blank/global `scope_key` 并创建基于 `ifnull(scope_key, '__null__')` 的表达式唯一索引，尽量关闭历史库里 `NULL scope_key` 绕过去重的问题。
- 复审备注里还有一个非阻断注意点：如果历史 SQLite 库里已经有真正冲突的脏数据，创建新的唯一索引前可能仍需补“检测/去重”迁移逻辑；若后续在启动建索引时报错，优先沿这个方向处理。

## 2026-03-24 q_hunter task3 runtime quality fix latest status

- Task 3 的 runtime / orchestration / guard / manual review 骨架已经完成首轮实现，并已通过规范符合性审阅；当前处于最后一轮代码质量收口阶段。
- 本轮刚修复了 Task 3 质量复审剩余的 2 个阻断点：
  1. `app/services/orchestration_service.py` 已把写事务提交与 detail 组装边界拆开：写事务内只负责落库和 `commit`，提交成功后只记录 `result_run_id`，随后通过新的只读查询 `get_run_detail(run_id=...)` 组装返回；这样 detail 读取异常不会再反向补写 `failed_run`，`failed_run` 只对应真正未提交成功的写事务失败。
  2. `app/services/guard_engine_service.py` 的 `GuardEnvelope` winner 选择已加入“是否生效”优先层：先让 `triggered/enforcing` 或 `verdict in {restrict, block}` 的 guard 优先，再在层内沿用既定顺序 `hard_blocker > soft_guard > global_defense`、`guard_priority`、scope；这样 envelope winner 与 downstream 的 `guard_effective` 判定闭环一致，不会再出现“monitoring 的高优先 guard 覆盖已生效低优先 guard”的语义漂移。
- 当前已确认修改文件至少包括：`app/services/orchestration_service.py`、`app/services/guard_engine_service.py`；下一步是对 Task 3 最新改动做 `python3 -m py_compile` 语法校验，并再做一次最终后端质量复审。

## 2026-03-24 q_hunter task3 final approval and task4 current backend state

- Task 3 已完成并通过最终质量复审：`RuntimeContext.orchestration_run_id` 已收紧为必填；`orchestration_service` 在读取历史 `runtime_context_json` 时会最小兼容回填 `orchestration_run_id`；fallback `signal` 已改为真实 `EventSignalResponse` 实例，不再依赖裸 dict 的隐式转换。
- Task 4 的 execution 后端主路径已经落地并通过规范符合性审阅：execution 七张表、`app/schemas/execution.py`、`execution_control_service.py`、`execution_intent_service.py`、`order_plan_service.py`、`execution_orchestrator_service.py`、`app/api/execution.py` 以及 paper trading / portfolio 兼容读路径都已接上。
- Task 4 还补齐了两个关键规范缺口：1) `cancel_order / replace_order` 已有最小可用规划与 paper 执行语义；2) execution 主触发已从只读懒触发改为写路径触发：`orchestration_service.run_from_event()` 在无 manual gate 且 run 已 decided 后会触发 execution，`manual_review_service` 在 approve 提交成功后也会触发 execution；读路径 `maybe_run_for_orchestration()` 仅保留兜底。
- 当前后端未完成项是 `app/services/paper_trading_service.py` 的一组真实类型错误：旧 `PaperTrade` 上多个可空字段被直接传给 `StrategyService.build_plan_from_snapshot(...)` 的非空参数，问题集中在 `build_strategy_plan_from_trade()`；继续推进 Task 4 前应优先做最小类型收口，然后再补一次后端质量审阅。
- 当前环境已可积极使用 `ty`、`ruff`、`ast-grep` 等工具；但仓库里仍存在较多 `datetime.utcnow()` 的全局 deprecation warning，本轮若未涉及时间语义，不要顺手扩大范围重构。

## 2026-03-24 quan omission seeker console visual baseline spec final review state

- 前端代码仍未开始修改；当前工作焦点是先收口视觉基线 spec，再进入 user review gate，之后才会讨论前端实现。
- 正式母项目仍是 Stitch 项目 `Quan Omission Seeker Formal Redesign`（`projects/18224468747963999064`）。
- 已固定的 3 张正式视觉基线是：
  1. `2e58cf7c737147f2b2dae9b72e8abaf4` → `总览首页`
  2. `15f6fd853c6b4b7a9962c9857106fd78` → `设置与接入`
  3. `10b8cfb67a87432cb3e2196372feafc9` → `编排详情`
- 内容参考稿是 `e18293c19d714205b0a362859b890474`，仅保留工作流、自检区、历史区的组织方式参考，不再作为正式模板继续演化。
- 视觉 spec 文件路径为：`docs/superpowers/specs/2026-03-24-quan-omission-seeker-console-visual-baseline-design.md`。
- 该 spec 已经完成多轮收紧，并已显式锚定 **Material Design 3（M3）**；当前色彩 token、组件交互态、按钮/输入/抽屉/对话框等最小可执行约束已基本齐备。
- 用户已明确拍板两项关键决策：
  1. Material 基线版本 = **Material 3（推荐）**
  2. 编排详情页里的人工审核入口形态 = **仅跳转审核列表页**，详情页只显示审核状态与跳转入口，不直接承载 approve/reject 动作。
- 在最近一轮 spec 复审前，仍剩 2 个边界唯一性问题需要收口：
  1. 把文档中残留的“查看审核详情”统一成“查看审核列表页”；
  2. 把“审计细节”的承载形态收成唯一落点：设置页只保留日志摘要，详细审计信息统一由日志详情抽屉承载，不再把“审计细节”列为独立折叠项。
- 当前正确推进顺序是：补 `MEMORY.md` → 收紧 spec 最后两处歧义 → 再发起 @oracle 复审；只有 spec 审核通过后，才进入 user review gate，而不是直接开始前端实现。

## 2026-03-24 quan omission seeker frontend plan approved and ready for task1

- 视觉基线 spec `docs/superpowers/specs/2026-03-24-quan-omission-seeker-console-visual-baseline-design.md` 已通过 @oracle 复审，也已经过用户 review gate；当前不再继续修改 spec，后续以前端独立实施计划为准推进。
- 已新增并通过复审的独立前端实施计划文件为：`docs/superpowers/plans/2026-03-24-quan-omission-seeker-console-visual-baseline-implementation-plan.md`。
- 正式视觉基线仍固定为 3 张：
  1. `2e58cf7c737147f2b2dae9b72e8abaf4` → `总览首页`
  2. `15f6fd853c6b4b7a9962c9857106fd78` → `设置与接入`
  3. `10b8cfb67a87432cb3e2196372feafc9` → `编排详情`
- 用户已明确选择前端计划执行方式为 **Subagent-Driven（推荐）**；应按 `subagent-driven-development` 流程逐任务派子代理实现，并在每个任务后做规范审阅与质量审阅。
- 当前前端代码仍未开始修改；下一步应从独立前端计划的 **Task 1 页面骨架与导航收敛** 开始，而不是直接并行改整套前端。
- 继续严格遵守用户约束：最小范围改动、不生成测试文件、不跑测试、不主动提交 commit、遇到关键歧义先汇报。

## 2026-03-25 quan omission seeker frontend task1 spec review latest state

- 前端独立计划已经进入实际执行，当前正在做 **Task 1 页面骨架与导航收敛**，尚未进入 Task 2 视觉 token 迁移或 Task 3 `app.js` 状态重组。
- Task 1 的 implementer 子代理已做过两轮最小修改，当前实际改动文件是：`app/static/index.html`、`app/static/app.js`。
- 已稳定成立的部分：
  - 顶部一级导航已收束为 `总览首页 / 编排详情 / 设置与接入`。
  - `人工审核 / 执行监控` 仍仅以次级入口出现，没有回摆成一级导航。
  - 3 个主页面容器与 2 个次级页面容器已建立；三张正式视觉基线的固定区块骨架已落位。
  - `index.html/app.js` 用户可见层中的 `workbench/主工作台/工作台` 旧术语已基本清除。
- 但 Task 1 的 **规范审阅尚未通过**，当前只剩 2 个未闭合问题：
  1. `编排详情` 页里仍保留过多旧工作台核心体验（对象筛选表单 + 对象列表表格 + 大段详情联动 + 右侧执行接入摘要），还没有真正收成“编排详情骨架 + 最小对象上下文”。
  2. `app/static/app.js` 仍引用不存在的 `.events-panel` / `.detail-panel` 选择器，HTML/JS 挂点一致性未完全闭合。
- 正确的下一步是：继续回到同一个 Task 1 implementer 子代理，只修上述两点；只有 **规范复核通过** 后，才能进入 Task 1 的代码质量审阅。

## 2026-03-25 frontend task1 latest implementation state

- Task 1 implementer 已继续完成后续两轮最小修复，仍只修改：`app/static/index.html`、`app/static/app.js`。
- 已关闭的问题：
  1. `app/static/app.js` 不再引用不存在的 `.events-panel` / `.detail-panel`；相关挂点已改为存在且稳定的 `orchestration-context-card`、`detail-content`，HTML/JS 挂点一致性已闭合。
  2. `index.html/app.js` 用户可见层中的旧 `workbench/主工作台/工作台` 术语已基本清除。
- 当前 Task 1 的最新实现方式是：
  - 编排详情页的可见层只保留“编排详情骨架 + 最小对象上下文说明 + 次级入口按钮（人工审核 / 执行监控） + 轻量执行接入说明”。
  - 旧对象联动链路（`filter-form`、`events-table-body`、`detail-empty`、`detail-content`、`orchestration-simulator-route-line`、`simulator-submit-button` 等）已经整体迁入隐藏兼容层：`#orchestration-context-compat.hidden[aria-hidden="true"]`。
  - 兼容层仅用于维持当前 `app.js` 数据绑定，不再构成主可见体验；其技术债应留待后续 Task 3 再系统清理。
- 上一轮规范复核结论是：Task 1 只剩 1 个重要问题——需要确认“编排详情页是否还残留旧工作台主语义”。
- implementer 最新一轮已进一步把可见层收缩为真正轻量结构，并将旧联动链路整体移入隐藏兼容层；下一步应重新发起 Task 1 规范复核。若规范通过，再进入 Task 1 的代码质量审阅。

## 2026-03-25 frontend execution autonomy instruction

- 用户已明确要求：**继续直到前端任务完成**，除非用户主动提出，否则不要再就执行选项或实现路径找用户确认。
- 后续若出现实现细节不确定，应优先依据以下顺序自主决策并继续推进，而不是阻塞：
  1. 已批准视觉 spec：`docs/superpowers/specs/2026-03-24-quan-omission-seeker-console-visual-baseline-design.md`
  2. 已通过复审的独立前端实施计划：`docs/superpowers/plans/2026-03-24-quan-omission-seeker-console-visual-baseline-implementation-plan.md`
  3. 当前代码与此前长期记忆中的实现边界
- 继续遵守用户既有约束：最小范围改动、不生成测试文件、不跑测试、不主动提交 commit。

## 2026-03-25 frontend task1 completed and task2 ready

- 前端独立实施计划 `docs/superpowers/plans/2026-03-24-quan-omission-seeker-console-visual-baseline-implementation-plan.md` 已正式进入执行阶段，Task 1「页面骨架与导航收敛」已经完成 implementer 修复、规范审阅通过、代码质量审阅通过。
- Task 1 最终落地结果：
  1. 顶部一级导航已稳定为 `总览首页 / 编排详情 / 设置与接入`。
  2. `人工审核 / 执行监控` 仍仅作次级入口，不进入一级导航。
  3. 3 个主页面容器、2 个次级页面容器与抽屉占位已建立。
  4. 三张正式视觉基线页面的固定区块骨架已落位。
  5. 编排详情页主可见层已收口为“编排详情骨架 + 最小对象上下文”，旧对象联动链路仅保留在隐藏兼容层 `#orchestration-context-compat`，不再构成主可见体验。
  6. 设置页已收口为单一可见骨架，旧设置主内容已进入隐藏兼容层 `#settings-compat`，不会阻断 Task 2 起步。
  7. HTML/JS 挂点一致性已闭合；`app.js` 不再引用已删除节点，`getElementById(...)` 对应 id 在 `index.html` 中完整存在。
- Task 1 的隐藏兼容层方案属于当前阶段的最小实现，技术债（旧链路的彻底拆除）应留给后续 Task 3 页面状态与路由重组统一处理，而不是在 Task 1 扩范围清理。
- 下一步应直接进入 Task 2「M3 视觉 token 与卡片体系迁移」，重点处理：
  1. 将 `app/static/styles.css` 从旧暖色 token 收口到 spec 中的 Material Design 3 token；
  2. 建立统一卡片层级、标题层级、状态 badge、按钮/输入/抽屉/对话框基线；
  3. 明确实现 hover / pressed / disabled 等交互态；
  4. 保持最小范围改动，不提前进入 Task 3 的状态模型重构。

## 2026-03-25 frontend task2 in review loop

- Task 2 implementer（同一前端子代理）已完成第一轮 `app/static/styles.css` 迁移，只改了 `styles.css`，未触碰 `index.html` / `app.js`。
- Task 2 当前已落地的核心结果：
  1. `:root` 已迁移到视觉 spec 锚定的 Material Design 3 token：Primary `#0F766E`、On Primary `#FFFFFF`、Primary Container `#D9F3EF`、Secondary `#4B5563`、Secondary Container `#E5E7EB`、Tertiary `#7C3AED`、Surface `#F8FAFC`、Surface Container `#FFFFFF`、Surface Container High `#F1F5F9`、Outline `#CBD5E1`、Error `#DC2626`、Error Container `#FEE2E2`，并保留 Success `#16A34A`、Warning `#D97706` 作为扩展语义色。
  2. 已建立 L1/L2/L3 卡片层级、标题与文字层级、状态色与 badge 体系、40px 控件基线、2px focus ring、抽屉样式与交互态。
  3. Task 1 的隐藏兼容层（如 `#orchestration-context-compat`、`#settings-compat`）继续存在，但 Task 2 只处理视觉 token 与样式层，不应借机扩展到 Task 3 的状态重构。
- Task 2 第一轮规范审阅结果：仍有 3 个重要问题，需要按严格 spec/plan 口径修，不接受例外：
  1. 对话框（dialog/modal）基线缺失；
  2. 主布局间距未真正应用到 `24px`（如 `page-stack/page-view` 仍在用 `16px`）；
  3. 存在额外 `13px` 字号层级与 `38px` 控件高度（如 `.compact` / `.settings-link`），与 `28/20/16/14/12` 与 `40px` 基线冲突。
- 后续正确顺序：
  1. implementer 只修 Task 2 当前规范问题；
  2. 若规范通过，再做 Task 2 代码质量审阅；
  3. 若质量也通过，才能把 Task 2 标记完成并进入 Task 3。

## 2026-03-25 frontend task2 completed and task3 current blocker

- Task 2「M3 视觉 token 与卡片体系迁移」已经完成并通过规范/质量审阅，当前可视为正式结束；本轮仅修改了 `app/static/styles.css`。
- Task 2 已最终落地：M3 token、L1/L2/L3 卡片层级、文字层级、状态 badge 体系、40px 控件基线、2px focus ring、drawer/dialog 基线、hover/pressed/disabled、响应式规则都已收口到视觉 spec 要求。
- Task 2 中最后关闭的质量问题包括：
  1. 去掉全局 `[data-tone] ... !important` 污染，改为低特异性 `:where([data-tone=...])` 默认文本映射；
  2. 为 dialog footer 增加窄屏专门规则，避免 `column + width:100%` 冲突。
- 当前执行焦点已切到 Task 3「`app.js` 页面状态与路由重组」。
- Task 3 implementer 第一轮已完成的核心结构：
  - `state.route.mainPage / secondaryPage / lastMainPage`
  - `state.drawer.active / context`
  - `elementGroups` 分组后再合并成 `elements`
  - 页面级 loaders：`loadOverviewPage / loadOrchestrationPage / loadSettingsPage / loadManualReviewPage / loadExecutionMonitorPage`
  - `loadPageData(pageName)` 与 `activatePage(pageName)`
  - `refreshAll()` 已降级为委托 `refreshCurrentPageData()`
  - `loadEvents/selectEvent` 已被降级为“编排详情对象上下文链路”
  - 已有 `openDrawer / closeDrawers / returnFromSecondaryPage`
- Task 3 当前唯一未闭合的规范问题是：**次级页返回链路没有真正被 `returnFromSecondaryPage()` 统一接管**。
  - `pageTabs` 仍对所有 `[data-page-target]` 统一绑定 `mousedown / pointerup / click -> handlePageSwitchRequest()`；
  - 次级页内部的返回按钮拦截只在容器 click 层做，太晚，可能导致 `lastMainPage` 被提前改写；
  - 一次点击可能触发多次 `activatePage()`，引发返回路径不稳定和重复加载。
- 下一步应继续回到同一个 implementer 子代理，仅修这个 Task 3 剩余规范问题；规范通过后，才能进入 Task 3 的代码质量审阅。

## 2026-03-25 frontend task4 overview page completed and approved with frontend-only data composition

- Task 4《总览首页落地》已完成，并通过规范审阅与代码质量审阅。
- 本轮仅改动：`app/static/index.html`、`app/static/app.js`、`app/static/styles.css`；未改后端。

## 2026-03-30 strategy-group runtime refactor current code baseline

- 当前工作分支：`refactor-strategy-group-runtime`，已脱离 `master` 直接开发。
- 文档实施基线仍以 `docs/refactoring/architecture.md`、`docs/refactoring/implementation-plan.md`、`docs/refactoring/task-breakdown.md` 为准；不再沿用旧 q_hunter runtime/orchestration 体系。
- 代码侧已完成 T2~T5 主骨架：
  - `app/main.py` / `app/api/router.py` 已切到新入口，只挂 `strategies / strategy_groups / backtests / paper_trading / system/config`。
  - `app/db/models.py` 已切到新核心表与审计表；`StrategyGroup` 已显式建模 runtime contract；`DecisionSnapshot` 已有唯一约束 `(context_type, context_id, symbol, decision_time)`。
  - `app/services/data/*` 已建立 provider contract；`AkshareProvider` / `EventDataProvider` / `ITickProvider` 仍以占位返回为主，真实接入待 T6。
  - `app/domain/factors/*` 已建立 19 个因子注册入口；`app/domain/strategies/registry.py` 已冻结 17 个内置策略元数据（12 enabled + 5 experimental）。
- 运行边界继续固定：Phase 1 仅允许 enabled 策略入组；不开放 `params_override`；`gmtrade_bridge` 仍是执行与账户状态唯一事实源，本仓库只做 tracking projection / audit。
- 当前刚做过两处关键手工收口：
  1. `app/domain/factors/__init__.py` 已把 `_REGISTRY` 收紧为 `Callable[[FactorContext], FactorResult]`；若 `lsp_diagnostics` 仍报 `call-non-callable`，优先视为 ty/LSP 滞留诊断，先以源码和导入验证为准。
  2. `app/domain/strategies/signal_aggregator.py` 已从旧的 `BUY / SKIP / BLOCK / DEGRADE` 骨架动作改向冻结文档动作契约：`block_new_entry / open / add / reduce / exit / hold`；继续实现前先读取并校验该文件，再在 T7 完整聚合逻辑中彻底收口。
- 当前真实待做主线：T6（12 个 enabled 策略真实 `evaluate()` 逻辑 + 占位因子/Provider 补全）→ T7（完整聚合与策略组）→ T8（回测）→ T9（模拟交易）→ T10（旧文件清理）。

## 2026-03-30 strategy-group refactor implementation baseline

- `docs/refactoring/architecture.md`、`docs/refactoring/implementation-plan.md`、`docs/refactoring/task-breakdown.md` 已完成多轮收口，可直接作为当前后端重构实施基线。
- 当前新系统故事线已锁定为：`内置策略库 -> 策略组组合 -> 历史回测 -> 模拟交易追踪`；旧系统的策略编译/运行编排/人工审核/实时常驻同步都不再是目标能力。
- Phase 1 冻结范围：**17 个策略全量注册，其中 12 个 enabled、5 个 experimental**；只允许 enabled 策略入组；**不开放策略级 `params_override`**。
- 回测内核已锁定为：**调度点驱动的 1m bar-by-bar 回放**；候选池采用基础过滤 + 策略类型粗筛 + `strategy_coarse_score` 排序截断；单次调度候选上限 `300`。
- 模拟交易边界已锁定：`gmtrade_bridge` 是执行与账户状态唯一事实源；本仓库只保存 tracking projection 与分析审计。运行快照字段固定为 `group_snapshot`、`strategy_fingerprints`、`provider_manifest`、`action_policy_snapshot`、`input_manifest`；审计对象固定为 `decision_snapshot`、`run_query_record`、`event_score_snapshot`。
- 首页已固定为：顶部状态摘要、KPI 概览、最近运行、最近事件、风险队列、人工审核待办、快捷入口卡。
- Task 4 明确采用“前端组合现有接口、不补后端”的边界：复用 `/api/dashboard/summary`、`/api/orchestration/runs`、`/api/orchestration/manual-review-tasks`、`/api/execution/intents`、`/api/execution/orders`、`/api/execution/control-rules`。
- Task 4 质量修复中关闭的关键问题：控制规则状态判断不再把 `inactive` 误判为 `active`。

## 2026-03-25 frontend task5 orchestration detail and manual review flow completed with event-id-only run matching

- Task 5《编排详情与人工审核入口落地》已完成，并通过规范审阅与代码质量审阅。
- 编排详情页已固定为：基本信息/当前状态、参数配置、数据范围、工作流编排、校验与预执行检查、最近变更/历史记录；人工审核只显示状态与进入人工审核列表页入口。
- 用户已明确拍板：`保存 / 保存并运行` 仅做占位 CTA，不补真实 orchestration 保存/触发 API。
- 用户已明确拍板：编排详情关联 run 只按 `event_id` 精确匹配，不再允许 `symbol + scope_key` 回退。
- manual review 已完成最小闭环：列表页承载批量任务，抽屉承载单条详情与 `approve / reject / comment / cancel` 动作；动作提交后会刷新列表、抽屉详情、首页审核摘要、编排页审核摘要。
- Task 5 质量修复中关闭的关键问题：
  1. 次级页返回按钮按 `data-page-target` 直达目标主页，不再错误复用 `returnFromSecondaryPage()`；
  2. 编排详情异步摘要增加 requestToken/selectedEventId 防陈旧保护；
  3. run 查找改为分页迭代，消除固定前 20 条窗口漏匹配；
  4. `formatSimulatorConnectionStatus(config)` 改为 null-safe。

## 2026-03-25 frontend task6 settings convergence completed with log drawer and compat-safe fallback handling

- Task 6《设置与接入页收敛》已完成，并通过规范审阅与代码质量审阅。
- 设置页已收束为系统控制页，只保留：数据源接入、账户/权限摘要、桥接健康、错误/日志摘要、基础参数、高级设置折叠区。
- 用户已明确拍板：不补后端；日志详情抽屉只展示现有 connection log 字段；可见层移除“最新委托”“委托历史”“系统操作区”。
- 新增设置页专属日志详情抽屉 `#settings-log-drawer`，并将 `保存设置` 接到 `saveSimulatorConfig()`、`重新校验接入状态` 接到 `syncSimulatorAccount()`。
- `#settings-compat` 继续保留为 hidden compat 层，不能贸然删除。
- Task 6 质量修复中关闭的关键问题：
  1. 连接日志选中态从纯 index 升级为稳定 key 重映射优先，避免刷新后静默漂移；
  2. simulator 降级时会联动清空 settings 日志抽屉旧详情；
  3. legacy `settingsOrder*` 写入已集中到 helper 并加存在性保护。

## 2026-03-25 frontend task7 execution monitor page and minimal execution bundle API completed

- Task 7《执行监控次级页与对象级执行摘要》已完成，并通过规范审阅与代码质量审阅。
- 用户已明确拍板：Task 7 采用“补最小聚合 API”方案，而不是前端-only。
- 本轮最终改动文件：
  - `app/static/index.html`
  - `app/static/app.js`
  - `app/static/styles.css`
  - `app/api/execution.py`
  - `app/schemas/execution.py`
- execution monitor 已从占位页变成真实次级页，包含：订单流摘要、路由状态、失败原因/控制规则摘要、执行链列表、单条详情抽屉。
- 新增最小 execution bundle API：
  - `GET /api/execution/events/{event_id}/bundle`
  - `GET /api/execution/runs/{run_id}/bundle`
- 规范修复中关闭的关键问题：
  1. 抽屉改为按 `orchestration_run_id` 精确查询，保证列表行与抽屉一一对应；
  2. 控制动作日志统一按 `run.id` 回填，不再依赖 service 内置 `logs`。
- 质量修复中关闭的关键问题：
  1. execution monitor 列表已与后端 run bundle 对齐为“latest intent（按 `ExecutionIntent.id` 最大）+ 该 intent 的 orders”口径；
  2. run 无 intent 的兜底分支改为按最大 `execution_intent_id` 聚合，并稳定选择最新订单状态；
  3. simulator 补充请求已避免 `event_id=null -> /api/simulator/events/0`；
  4. 首页“人工闸门待放行”改为基于 `/api/orchestration/manual-review-tasks` 统计，不再错误使用 execution intent 口径。

## 2026-03-25 frontend task8 old shell convergence completed and visual-baseline frontend plan fully closed

- Task 8《旧壳收口与整体一致性检查》已完成，并通过规范审阅与代码质量审阅。
- 本轮只做最小范围收口，最终改动集中在：`app/static/index.html`、`app/static/app.js`、`app/static/styles.css`。
- 已关闭的显性旧壳残留包括：
  1. 总览首页与编排详情 CTA 已统一为：`进入编排详情`、`进入执行监控页`、`进入人工审核列表页`；
  2. 编排详情迁移期说明文案已改为稳定产品文案，不再出现“对象级详情语义”“旧编号式研究工作流语义”；
  3. `styles.css` 中旧 `.workbench-grid` 命名已删除，且未留下新的无消费残片；
  4. 运行时文案中的“审核列表页”已统一为“人工审核列表页”。
- hidden compat 层 `#orchestration-context-compat`、`#orchestration-detail-compat`、`#settings-compat` 仍保留且继续 hidden；Task 8 结论是它们当前属于必要兼容层，不应在本轮贸然删除。
- 至此，独立前端计划 Task 1-8 已全部闭环完成；前端静态结构已收束为：
  - `总览首页`
  - `编排详情`
  - `设置与接入`
  - `人工审核` 次级列表页
  - `执行监控` 次级监控页
- 本阶段持续约束仍成立：用户授权直接在 `master` 上开发；未创建 worktree；未生成测试文件；未跑测试；未主动提交 commit。
