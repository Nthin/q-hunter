# Q Hunter 策略平台 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将当前以 `EventInstance -> Signal -> StrategyPlan -> PaperTrade -> Simulator submit` 为核心的 MVP 链路，增量迁移为以 `StrategySpec -> OrchestrationRun -> FinalDecision -> ExecutionIntent` 为核心的完整策略平台，并先打通 paper / simulator 闭环，再切换后台控制台与旧接口兼容层。

**Architecture:** 保留现有 `FastAPI + SQLAlchemy + app/static` 的骨架，先建立策略定义层、运行时层、执行层、投影层四个新中枢，再将 `strategy_service.py`、`paper_trading_service.py`、`simulator_integration_service.py` 下沉为兼容适配与执行实现。策略域与 broker / simulator 域继续解耦，`avoid` 必须先于 `income`，所有新对象统一围绕 `orchestration_run_id` 串联。

**Tech Stack:** FastAPI, SQLAlchemy ORM, Pydantic v2, SQLite/PostgreSQL-compatible runtime schema helpers, existing static frontend (`app/static/index.html`, `app/static/app.js`, `app/static/styles.css`), existing gmtrade bridge / HTTP simulator adapter.

---

## 0. 实施约束

- 当前仓库没有 Alembic；本计划默认继续沿用 `Base.metadata.create_all()` + `ensure_runtime_schema()` 的增量迁移方式，不额外引入迁移框架。
- 当前主项目依赖里没有 YAML 解析库；第一阶段的“配置驱动策略”默认落到 **数据库 JSON 字段 + Pydantic schema**，文件导入能力只预留接口，不在首轮强上 YAML 依赖。
- 当前仓库使用单文件静态后台（`app/static/index.html + app.js + styles.css`）；控制台迁移优先复用这套结构，不引入前端框架。
- 当前用户要求 **不生成测试文件、不运行测试**；因此本计划不安排测试文件任务，实施阶段以 `lsp_diagnostics`、接口静态连线检查、最小 smoke 校验为主，若后续用户明确要求，再单独补测试计划。
- 当前用户未要求提交 git commit；实施阶段默认 **不提交**，除非用户单独要求。

## 1. 范围说明

该设计稿覆盖多个子系统，但它们通过同一条迁移链路强耦合：

```text
Strategy Definition
  -> Runtime / Decision
  -> Execution / Control Plane
  -> Projection / Console
  -> Legacy Compatibility
```

因此这里先给出一份**单一总计划**，按阶段拆成可以独立交付的任务。若后续需要并行实施，可再把 **Task 2-Task 7** 拆成独立子计划。

## 2. 目标目录与文件职责

### 2.1 保留并改造的现有文件

- `app/core/config.py:10-19`
  - 新增策略平台 feature flags、执行模式开关、兼容层开关。
- `app/db/base.py:38-104`
  - 扩展 SQLite 运行时 schema 初始化逻辑，为新增表、索引、历史列兼容提供入口。
- `app/db/models.py:20-246`
  - 继续作为主 ORM 入口，新增策略定义层 / 运行时层 / 执行层 / 投影层模型。
- `app/services/signal_service.py:10-129`
  - 保留为初始 `Signal Engine`，对外暴露更稳定的信号构造入口。
- `app/services/strategy_service.py:6-263`
  - 从“硬编码策略计划生成器”降级为兼容包装器，内部转发到新 registry / compiler / runtime 体系。
- `app/services/paper_trading_service.py:31-683`
  - 从“plan -> paper trade” 主路径改为 `paper execution engine` 与兼容投影生成器。
- `app/services/paper_portfolio_service.py`
  - 下沉为 paper 账户 / 组合投影更新实现。
- `app/services/simulator_integration_service.py:53-1138`
  - 从“事件直提交通道”改成 `SimulatorExecutionEngine + BrokerAdapter facade`。
- `app/services/event_service.py:29-252`
  - 逐步切到读取新 projection，同时保留旧事件详情兼容视图。
- `app/services/dashboard_service.py:10-358`
  - 逐步切到读取新 projection / execution / runtime 汇总。
- `app/api/router.py:1-16`
  - 挂载新增 strategy / orchestration / execution 路由。
- `app/api/events.py:8-33`
  - 保持旧事件入口，内部查询逻辑逐步转投影层。
- `app/api/paper_trading.py:6-18`
  - 兼容旧纸面详情接口，内部改读新 execution / replay projection。
- `app/api/simulator.py:13-66`
  - 新旧 simulator 接口并存，旧提交接口转兼容包装。
- `app/main.py:15-34`
  - 在生命周期中继续触发 schema 初始化与平台引导。
- `app/schemas/strategy.py:1-18`
  - 保留旧 `StrategyPlan` 兼容 schema。
- `app/schemas/paper_trading.py:1-76`
  - 保留旧纸面返回结构，并允许挂接兼容投影数据。
- `app/schemas/simulator.py`
  - 增加新执行层/账户/订单视图兼容字段。
- `app/static/index.html`
  - 从单一 workbench/settings 扩展为多页签后台控制台。
- `app/static/app.js:1-1745`
  - 增加策略中心、编排引擎、执行监控、模拟交易、审计与系统页面的数据装配与交互。
- `app/static/styles.css`
  - 扩展控制台布局与 guard/avoid 专属视觉分层。
- `gmtrade_bridge/main.py`
  - 仅在确有必要时补充 adapter 所需的统一查询能力；不把策略语义下沉进 bridge。

### 2.2 计划新增文件

- `app/schemas/strategy_definition.py`
  - `StrategySpec / StrategyVersion / StrategyParameterSet / StrategyExtensionBinding` 的 Pydantic schema。
- `app/schemas/runtime.py`
  - `OrchestrationRun / RuntimeContext / GuardDecision / GuardEnvelope / IncomeDecision / FinalDecision` schema。
- `app/schemas/execution.py`
  - `ExecutionIntent / ExecutionOrder / ExecutionFill / ExecutionAccount / ExecutionPosition` schema。
- `app/schemas/approval.py`
  - `ManualReviewTask / ManualReviewAction / ExecutionControlRule` schema。
- `app/api/strategy.py`
  - 策略定义、版本、发布、启停、查询 API。
- `app/api/orchestration.py`
  - 编排运行列表、详情、人工确认门 API。
- `app/api/execution.py`
  - 执行意图、订单、控制面、回放 API。
- `app/services/strategy_registry_service.py`
  - 统一策略注册与读取中心。
- `app/services/strategy_compiler_service.py`
  - `StrategySpec -> CompiledStrategy` 编译器。
- `app/services/strategy_seed_service.py`
  - 把现有 builtin 规则映射为首批 builtin strategy specs 的初始化服务。
- `app/services/orchestration_service.py`
  - 创建 `orchestration_runs`、构造 `RuntimeContext`、串联 runtime 主链。
- `app/services/guard_engine_service.py`
  - 执行 `avoid` / `guard` 策略链。
- `app/services/income_engine_service.py`
  - 在 `GuardEnvelope` 下执行 `income` 策略链。
- `app/services/decision_engine_service.py`
  - 负责 guard/income 裁决和 `FinalDecision` 生成。
- `app/services/manual_review_service.py`
  - 负责人工确认门与审批动作持久化。
- `app/services/execution_control_service.py`
  - 负责 freeze / observe_only / mode_override 等控制面规则。
- `app/services/execution_intent_service.py`
  - 负责 `FinalDecision -> ExecutionIntent` 构造。
- `app/services/execution_orchestrator_service.py`
  - 负责 `ExecutionIntent -> OrderPlan -> execution engines` 主路由。
- `app/services/order_plan_service.py`
  - 负责把执行意图拆成 submit/cancel/replace/wait 计划。
- `app/services/strategy_projection_service.py`
  - 负责 runtime / execution -> projection 更新。

### 2.3 目标数据流

```text
EventInstance / Market Context
  -> SignalService
  -> OrchestrationService
       -> GuardEngineService
       -> IncomeEngineService
       -> DecisionEngineService
  -> ExecutionIntentService
  -> ExecutionOrchestratorService
       -> PaperTradingService
       -> SimulatorIntegrationService
  -> StrategyProjectionService
  -> EventService / DashboardService / app/static
```

## 3. 实施顺序

```text
Task 1 基础设施与迁移开关
  -> Task 2 策略定义层
  -> Task 3 运行时与裁决链
  -> Task 4 执行层与 paper 闭环
  -> Task 5 simulator 执行接入
  -> Task 6 projection 与兼容查询
  -> Task 7 后台控制台切换
  -> Task 8 旧路径收口与发布开关
```

---

### Task 1: 基础设施、feature flags 与 schema 扩展入口

**Files:**
- Modify: `app/core/config.py:10-19`
- Modify: `app/db/base.py:38-104`
- Modify: `app/main.py:15-34`
- Modify: `app/db/models.py:20-246`

- [ ] **Step 1: 在 `app/core/config.py` 中补平台级配置项**
  - 增加 `strategy_platform_definition_enabled`
  - 增加 `strategy_platform_runtime_enabled`
  - 增加 `strategy_platform_execution_enabled`
  - 增加 `strategy_platform_projection_enabled`
  - 增加 `strategy_platform_console_enabled`
  - 增加 `strategy_platform_legacy_read_enabled`
  - 默认值全部采用“旧路径继续可用，新能力按阶段开启”的保守配置

- [ ] **Step 2: 统一定义新平台会反复使用的状态枚举/字符串常量落点**
  - 先放在 `app/db/models.py` 附近的常量区或新增轻量常量段
  - 至少覆盖 `income | avoid`、`hard_blocker | soft_guard | global_defense`、`paper | simulator | future_live`
  - 统一 canonical order status 集合，保持与当前 `simulator_integration_service.py` 兼容

- [ ] **Step 3: 扩展 `app/db/base.py` 的 runtime schema helper**
  - 保留现有 `ensure_runtime_schema()` 用法
  - 把新增表/索引/历史列兼容逻辑集中在 helper 内，避免把迁移逻辑散落到 service 层
  - 先保证 SQLite 本地库能通过 `Base.metadata.create_all()` 创建新表，再用 helper 处理老库兼容列和索引

- [ ] **Step 4: 在 `app/main.py` 生命周期中补平台初始化顺序**
  - 保留 `Base.metadata.create_all(bind=engine)`
  - 紧接着调用扩展后的 `ensure_runtime_schema()`
  - 不在启动阶段做数据重算、事件回放、桥接探测这类重活

- [ ] **Step 5: 给 `app/db/models.py` 预留分层注释区**
  - 明确 Source / Strategy Definition / Runtime / Execution / Projection 五层顺序
  - 先重排模型组织顺序，再在后续任务里逐层填充，避免文件继续失控增长

- [ ] **Step 6: 用 `lsp_diagnostics` 校验 `app/core/config.py`、`app/db/base.py`、`app/main.py`、`app/db/models.py` 的语法与引用**

### Task 2: 策略定义层与 builtin 策略注册中心

**Files:**
- Modify: `app/db/models.py`
- Modify: `app/schemas/strategy.py:1-18`
- Create: `app/schemas/strategy_definition.py`
- Create: `app/api/strategy.py`
- Modify: `app/api/router.py:1-16`
- Create: `app/services/strategy_registry_service.py`
- Create: `app/services/strategy_compiler_service.py`
- Create: `app/services/strategy_seed_service.py`
- Modify: `app/services/strategy_service.py:6-263`

- [ ] **Step 1: 在 `app/db/models.py` 增加策略定义层表**
  - 新增 `strategy_specs`
  - 新增 `strategy_versions`
  - 新增 `strategy_parameter_sets`
  - 新增 `strategy_data_requirements`
  - 新增 `strategy_extension_bindings`
  - 所有表都保留 `created_at / updated_at` 或等价冻结时间字段
  - 本任务必须把设计稿 7.1~7.5 的关键建模项落到字段级，而不是只停留在表名：
    - `trading_constraints / allowed_order_types / entry_style_constraints / symbol_trading_restrictions / execution_mode_override`
    - 多层作用域：`symbol / strategy_instance / strategy_family / account / portfolio / global`
    - `strategy_priority / guard_priority / conflict_resolution_policy`
    - `runtime_readiness`
    - `market_regime_tags / preferred_environment / forbidden_environment`

- [ ] **Step 2: 新建 `app/schemas/strategy_definition.py`**
  - 定义 `StrategySpecRead / StrategySpecWrite`
  - 定义 `StrategyVersionRead / StrategyVersionWrite / PublishAction`
  - 定义 `StrategyParameterSetPayload`
  - 定义 `StrategyDataRequirementPayload`
  - 定义 `StrategyExtensionBindingPayload`
  - 上述 schema 必须显式覆盖设计稿 7.1~7.5 的核心字段，避免后续再做破坏性补迁移

- [ ] **Step 3: 新建 `app/services/strategy_registry_service.py`**
  - 提供 `list_specs()`、`get_spec()`、`create_spec()`、`create_version()`、`publish_version()`
  - 统一处理 `strategy_key` 唯一性、版本 current 标记、source_type 区分
  - 默认把配置驱动策略内容存到 DB JSON 字段，不引入外部 YAML 依赖

- [ ] **Step 4: 新建 `app/services/strategy_compiler_service.py`**
  - 输入：`strategy_spec + strategy_version + parameter_set + data_requirements`
  - 输出：可供 runtime 层直接执行的 `CompiledStrategy` 字典或 schema
  - 对 `category`、`role`、`effect_mode`、`runtime_readiness` 做严格归一

- [ ] **Step 5: 新建 `app/services/strategy_seed_service.py`，把现有硬编码 builtin 迁入定义层**
  - 把 `strategy_service.py` 中现有 `event_type + policy_hint` 逻辑映射为首批 builtin `strategy_specs`
  - 保证至少能生成“旧系统同等语义”的 builtin 收益策略与规避策略占位定义
  - 该 seed 服务只负责初始化/回填，不直接承担线上运行判断

- [ ] **Step 6: 改造 `app/services/strategy_service.py` 为兼容适配器**
  - 保留 `build_plan()` 出口，避免旧接口立即断裂
  - 删除重复的 `build_plan_from_snapshot()` 定义
  - 内部先尝试从 registry / compiler 取 builtin spec，再生成兼容 `StrategyPlan`
  - 任何新逻辑不要继续堆成更深的 `if/else`

- [ ] **Step 7: 新建 `app/api/strategy.py` 并挂到 `app/api/router.py`**
  - 提供策略列表、策略详情、版本列表、创建版本、发布版本接口
  - 先做后端 API，不在这一步接前端页面

- [ ] **Step 8: 用 `lsp_diagnostics` 校验新增 schema / service / api 文件**

### Task 3: 运行时层、Guard 优先裁决链与人工确认门骨架

**Files:**
- Modify: `app/db/models.py`
- Create: `app/schemas/runtime.py`
- Create: `app/schemas/approval.py`
- Create: `app/api/orchestration.py`
- Modify: `app/api/router.py:1-16`
- Modify: `app/services/signal_service.py:10-129`
- Create: `app/services/orchestration_service.py`
- Create: `app/services/guard_engine_service.py`
- Create: `app/services/income_engine_service.py`
- Create: `app/services/decision_engine_service.py`
- Create: `app/services/manual_review_service.py`
- Modify: `app/services/strategy_service.py`

- [ ] **Step 1: 在 `app/db/models.py` 增加 runtime 层表**
  - 新增 `orchestration_runs`
  - 新增 `strategy_run_instances`
  - 新增 `guard_decisions`
  - 新增 `guard_envelopes`
  - 新增 `income_decisions`
  - 新增 `final_decisions`
  - 新增 `strategy_state_transitions`
  - 新增 `manual_review_tasks`
  - 新增 `manual_review_task_actions`
  - 所有 runtime / decision 表必须能回溯到 `orchestration_run_id`
  - `manual_review_tasks` 必须能直接关联 `orchestration_run_id` 与 `final_decision_id`，保证 runtime 阶段可以独立产出审核任务

- [ ] **Step 2: 新建 `app/schemas/runtime.py`**
  - 明确定义 `RuntimeContext`
  - 定义 `GuardDecisionSchema`、`GuardEnvelopeSchema`
  - 定义 `IncomeDecisionSchema`、`FinalDecisionSchema`
  - 定义 orchestration 列表 / 详情响应
  - `RuntimeContext / FinalDecisionSchema` 必须显式携带或映射：`runtime_readiness`、作用域信息、priority / conflict policy、market regime 信息

- [ ] **Step 3: 新建 `app/schemas/approval.py` 的人工审核 schema**
  - 定义 `ManualReviewTaskRead`
  - 定义 `ManualReviewActionWrite`
  - 定义 `ExecutionControlRuleRead` 的基础结构，先供 runtime 层引用
  - `ManualReviewTaskRead` 必须覆盖 `required_manual_review`、`review_before_submit`、审批状态、审批意见、审计时间轴

- [ ] **Step 4: 改造 `app/services/signal_service.py`**
  - 保留现有对 `EventInstance` 的评分逻辑
  - 提供更明确的 `build_signal_from_runtime_context()` 或等价辅助入口
  - 不把策略裁决、审批逻辑塞进 signal service

- [ ] **Step 5: 新建 `app/services/orchestration_service.py`**
  - 负责创建 `orchestration_runs`
  - 负责构造 `RuntimeContext`
  - 负责调用 guard engine、income engine、decision engine
  - 负责在 feature flag 关闭时回退到旧 `StrategyService`

- [ ] **Step 6: 新建 `app/services/guard_engine_service.py`**
  - 读取 `category=avoid` 的 compiled strategies
  - 先按 `hard_blocker > soft_guard > global_defense` 聚合出 `GuardEnvelope`
  - 记录 `guard_decisions` 与 `guard_envelopes`

- [ ] **Step 7: 新建 `app/services/income_engine_service.py`**
  - 在 `GuardEnvelope` 已经生效的前提下评估 `income` 策略
  - 对被拦截、被降仓、被延迟的收益动作明确写入状态
  - 不允许 `income` 直接绕过 guard

- [ ] **Step 8: 新建 `app/services/decision_engine_service.py`**
  - 负责 guard / income 冲突裁决
  - 生成 `FinalDecision`
  - 把 `manual_confirm_required`、`review_before_submit` 写入 `required_manual_review`
  - 明确落实 `hard_blocker > income`、`global_guard > symbol_guard`、`force_exit > reduce_position` 等优先级规则

- [ ] **Step 9: 新建 `app/services/manual_review_service.py`**
  - 先提供待审核任务写入与状态流转骨架
  - 当前阶段不接前端，只保证 runtime 可以产出任务
  - 审核任务的写入必须发生在 `ExecutionIntent` 之前；未批准时只能停留在 `FinalDecision + ManualReviewTask`

- [ ] **Step 10: 新建 `app/api/orchestration.py` 并注册到 `app/api/router.py`**
  - 提供编排运行列表、详情、待审核任务列表接口
  - 提供 `POST /api/orchestration/manual-review-tasks/{task_id}/actions` 作为唯一人工审核动作入口

- [ ] **Step 11: 用 `lsp_diagnostics` 校验 runtime / approval / orchestration 相关文件**

### Task 4: 执行层、control plane 与 paper 闭环切换

**Files:**
- Modify: `app/db/models.py`
- Create: `app/schemas/execution.py`
- Create: `app/services/execution_control_service.py`
- Create: `app/services/execution_intent_service.py`
- Create: `app/services/order_plan_service.py`
- Create: `app/services/execution_orchestrator_service.py`
- Modify: `app/services/paper_trading_service.py:31-683`
- Modify: `app/services/paper_portfolio_service.py`
- Create: `app/api/execution.py`
- Modify: `app/api/router.py:1-16`
- Modify: `app/schemas/paper_trading.py:1-76`

- [ ] **Step 1: 在 `app/db/models.py` 增加 execution 层表**
  - 新增 `execution_intents`
  - 新增 `execution_orders`
  - 新增 `execution_fills`
  - 新增 `execution_accounts`
  - 新增 `execution_positions`
  - 新增 `execution_control_rules`
  - 新增 `execution_control_action_logs`

- [ ] **Step 2: 新建 `app/schemas/execution.py`**
  - 定义 `ExecutionIntentRead`
  - 定义 `ExecutionOrderRead`
  - 定义 `ExecutionFillRead`
  - 定义 `ExecutionAccountRead`
  - 定义 `ExecutionPositionRead`
  - 定义 `OrderPlanStepPayload`

- [ ] **Step 3: 新建 `app/services/execution_control_service.py`**
  - 统一实现 `freeze_scope`、`observe_only`、`mode_override`、`manual_only`
  - runtime 和执行层都通过它读取/写入控制规则
  - 不再把冻结/观察/模式切换散落到 if/else 中

- [ ] **Step 4: 新建 `app/services/execution_intent_service.py`**
  - 输入“已满足提交条件的 `FinalDecision`”
  - 输出 `ExecutionIntent`
  - 明确 `route_target`、`risk_limits_json`、`idempotency_key`
  - 明确 `Manual Review Gate` 位于 `ExecutionIntent` 之前：当 `required_manual_review=true` 且任务未批准时，不得创建 `ExecutionIntent`

- [ ] **Step 5: 新建 `app/services/order_plan_service.py`**
  - 把目标动作拆解成 `submit_order / cancel_order / replace_order / wait_until / force_exit_position`
  - 允许 `avoid` 产出控制面动作而非订单动作

- [ ] **Step 6: 新建 `app/services/execution_orchestrator_service.py`**
  - 串联 `PolicyNormalizer`、`RiskCheckGate`、`RouteSelector`、`OrderPlanBuilder`
  - 先以 paper 为默认主路由
  - 所有执行动作都先落 `execution_intents` / `execution_orders`
  - 硬验收：`required_manual_review=true` 且未批准时，不得创建可提交订单，不得进入 simulator 路由

- [ ] **Step 7: 改造 `app/services/paper_trading_service.py`**
  - 从 `StrategyPlan -> PaperTrade` 改为 `ExecutionIntent / OrderPlan -> paper orders/fills/projections`
  - 保留旧 `get_event_decision()` 出口，但内部基于新 execution 数据生成兼容视图
  - `PaperTrade` 从这一步开始只保留兼容投影含义，不再作为核心写入目标

- [ ] **Step 8: 改造 `app/services/paper_portfolio_service.py`**
  - 输入从 `PaperTrade` 转为 `execution_orders + execution_fills + execution_positions`
  - 输出统一到账户与组合投影

- [ ] **Step 9: 新建 `app/api/execution.py`，并补 `app/schemas/paper_trading.py` 兼容字段**
  - execution API 只提供执行意图、订单流、控制面规则入口
  - 旧 paper-trading API 继续返回兼容结构

- [ ] **Step 10: 用 `lsp_diagnostics` 校验 execution 相关文件**

### Task 5: SimulatorExecutionEngine 与 broker adapter 收口

**Files:**
- Modify: `app/services/simulator_integration_service.py:53-1138`
- Modify: `app/api/simulator.py:13-66`
- Modify: `app/schemas/simulator.py`
- Modify: `app/db/models.py`
- Modify: `gmtrade_bridge/main.py`

- [ ] **Step 1: 在 `app/services/simulator_integration_service.py` 中抽出明确的 broker adapter 边界**
  - 保留 `HttpSimulatorAdapter`、`GmTradeSimulatorAdapter`
  - 新增统一 adapter 接口语义：`submit_order / cancel_order / query_order / query_account / query_positions / health_check`
  - 不把策略含义塞进 adapter

- [ ] **Step 2: 把 simulator service 的核心输入从 `event_id -> PaperTrade` 改成 `execution_intent / execution_order`**
  - 新增主路径：根据 execution intent / order 提交 simulator
  - 旧 `/simulator/events/{event_id}/submit` 保留为兼容包装：先查该事件对应的最高优先级 execution intent，再路由提交

- [ ] **Step 3: 统一 simulator 订单状态与平台 canonical 状态**
  - 保留当前 `_ORDER_STATUS_MAP`
  - 扩展到 execution 层统一状态
  - 保持 `pending_new / pending_trigger / triggered` 等历史语义不丢失

- [ ] **Step 4: 同步账户、持仓与订单回执到新 execution 表**
  - 订单状态变化更新 `execution_orders`
  - 账户同步写入 `execution_accounts`
  - 持仓同步写入 `execution_positions`
  - 旧 `BrokerSimulatorAccountSnapshot / BrokerSimulatorOrder` 仅保留兼容读取或运维追踪意义

- [ ] **Step 5: 只在确有必要时补 `gmtrade_bridge/main.py`**
  - 仅补统一 query/cancel/health 所需接口
  - 严禁把策略编排、风险裁决逻辑下沉到 bridge

- [ ] **Step 6: 改造 `app/api/simulator.py` 与 `app/schemas/simulator.py`**
  - 新接口支持基于 execution objects 的查询
  - 旧接口响应里补充 execution 关联字段，便于前端渐进切换

- [ ] **Step 7: 用 `lsp_diagnostics` 校验 simulator / bridge 相关 Python 文件**

### Task 6: Projection 层与旧查询接口兼容

**Files:**
- Modify: `app/db/models.py`
- Create: `app/services/strategy_projection_service.py`
- Modify: `app/services/event_service.py:29-252`
- Modify: `app/services/dashboard_service.py:10-358`
- Modify: `app/services/paper_trading_service.py`
- Modify: `app/api/events.py:8-33`
- Modify: `app/api/dashboard.py:6-12`
- Modify: `app/api/paper_trading.py:6-18`
- Modify: `app/schemas/events.py`
- Modify: `app/schemas/dashboard.py`
- Modify: `app/schemas/paper_trading.py:1-76`

- [ ] **Step 1: 在 `app/db/models.py` 增加 projection 层表或等价持久化对象**
  - 新增 `strategy_run_projections`
  - 新增 `guard_intervention_projections`
  - 新增 `order_projections`
  - 新增 `portfolio_projections`
  - 新增 `replay_projections`

- [ ] **Step 2: 新建 `app/services/strategy_projection_service.py`**
  - 从 runtime / execution 层对象生成控制台友好的投影
  - 统一处理 `orchestration_run_id` 到旧 `event_id` 的兼容映射
  - 生成 `legacy_event_trade_projection`，只服务旧接口读取

- [ ] **Step 3: 改造 `app/services/event_service.py`**
  - 保留旧 `/events` 与 `/events/{id}` 路径
  - 内部优先读取新 projection，缺失时再回退旧 `PaperTrade / PaperPortfolioSnapshot`
  - 逐步增加 guard / orchestration / execution 摘要字段

- [ ] **Step 4: 改造 `app/services/dashboard_service.py`**
  - 统计数据来源切到 projection / execution 层
  - 保留当前 dashboard 输出结构，避免前端一次性崩掉
  - 新增 `guard 命中数 / 冻结作用域数 / 待人工确认任务数` 等关键指标

- [ ] **Step 5: 改造旧 API 与 schema 以消费兼容投影**
  - `app/api/paper_trading.py` 继续输出旧结构，但背后来自新 execution / replay projection
  - `app/schemas/events.py`、`app/schemas/dashboard.py`、`app/schemas/paper_trading.py` 逐步补新摘要字段

- [ ] **Step 6: 用 `lsp_diagnostics` 校验 projection / query 相关文件**

### Task 7: 后台控制台迁移到策略运维平台视图

**Files:**
- Modify: `app/static/index.html`
- Modify: `app/static/app.js:1-1745`
- Modify: `app/static/styles.css`
- Modify: `app/api/strategy.py`
- Modify: `app/api/orchestration.py`
- Modify: `app/api/execution.py`
- Modify: `app/api/dashboard.py:6-12`
- Modify: `app/api/simulator.py:13-66`

- [ ] **Step 1: 在 `app/static/index.html` 中补一级导航结构**
  - 增加 `策略中心`
  - 增加 `编排引擎`
  - 增加 `执行监控`
  - 增加 `模拟交易`
  - 增加 `账户与权限`
  - 增加 `审计与系统`
  - 保留现有 workbench / settings 内容作为迁移期 fallback 区块

- [ ] **Step 2: 在 `app/static/app.js` 中建立新页面状态树与数据加载器**
  - 把当前 `state.currentPage` 从双页签扩展到多页面
  - 增加 strategy list / strategy detail / orchestration list / execution monitor / manual review / freeze rules 状态
  - 保留现有 simulator 配置与事件详情逻辑，不做一次性删改

- [ ] **Step 3: 单独实现 `avoid / guard` 的可视化区块**
  - 策略库中单独分组显示 `income` 与 `avoid`
  - 编排详情中按 `Guard -> Income -> Execution` 顺序展示
  - 执行监控中标出防护触发来源、冻结作用域与强制退出动作

- [ ] **Step 4: 为人工审核与控制面做前端操作入口**
  - 增加 manual review 待办列表
  - 增加 freeze / unfreeze / observe-only / mode override 管理入口
  - 所有动作都要求前端消费后端审计回执，不做纯前端假状态

- [ ] **Step 5: 在 `app/static/styles.css` 中补控制台布局层次**
  - 为 guard/avoid 区块提供明显区分的视觉语义
  - 为执行状态、冻结状态、审批状态提供稳定 tone 映射
  - 避免再次误伤全局控件样式，优先使用局部 class 扩展

- [ ] **Step 6: 对应补齐后端 API 让前端可读**
  - 若策略/编排/执行接口字段还不够，回补到 `app/api/strategy.py`、`app/api/orchestration.py`、`app/api/execution.py`
  - 控制台不直接拼 ORM 原始字段，要走 schema

- [ ] **Step 7: 用 `lsp_diagnostics` 校验前后端变更涉及的 Python 文件；前端部分只做静态结构自检，不引入新构建链**

### Task 8: 旧路径收口、兼容开关与发布顺序

**Files:**
- Modify: `app/services/strategy_service.py`
- Modify: `app/services/paper_trading_service.py`
- Modify: `app/services/simulator_integration_service.py`
- Modify: `app/services/event_service.py`
- Modify: `app/services/dashboard_service.py`
- Modify: `app/core/config.py`
- Modify: `app/main.py`

- [ ] **Step 1: 明确新旧路径 feature flag 切换点**
  - 策略定义层是否生效
  - runtime 是否主裁决
  - execution 是否主路由
  - projection 是否主读取
  - console 是否读取新平台接口

- [ ] **Step 2: 让 `app/services/strategy_service.py` 彻底退化为兼容层**
  - 新主路径由 orchestration / decision / execution 驱动
  - 旧 `build_plan()` 仅服务旧接口或过渡逻辑

- [ ] **Step 3: 让 `PaperTrade` 与 `event_id -> broker_order` 退出核心写路径**
  - 新数据只写 `final_decisions / execution_intents / execution_orders / projections`
  - `PaperTrade` 仅保留兼容只读投影角色

- [ ] **Step 4: 为回退策略保留最小切换面**
  - runtime 异常可回退到旧 `StrategyService`
  - execution 异常可回退到旧 paper 生成逻辑
  - simulator 异常可强制切回 paper-only 模式
  - projection 异常可让事件/仪表盘回退旧查询

- [ ] **Step 5: 全量用 `lsp_diagnostics` 检查本阶段所有 Python 改动入口**
  - 至少覆盖 `app/core/config.py`
  - 至少覆盖 `app/db/models.py`
  - 至少覆盖新增 API / services / schemas

## 4. 实施时的关键接口约束

### 4.1 兼容接口不要立刻删除

- 继续保留 `StrategyPlan`
- 继续保留 `GET /api/events`
- 继续保留 `GET /api/events/{event_id}`
- 继续保留 `GET /api/paper-trading/events/{event_id}`
- 继续保留 `POST /api/simulator/events/{event_id}/submit`

它们都要转成**兼容视图**，而不是新主路径。

### 4.2 新平台最小接口集合

- `GET /api/strategy/specs`
- `GET /api/strategy/specs/{strategy_key}`
- `POST /api/strategy/specs`
- `POST /api/strategy/specs/{strategy_key}/versions`
- `POST /api/strategy/versions/{version_id}/publish`
- `GET /api/orchestration/runs`
- `GET /api/orchestration/runs/{run_id}`
- `GET /api/orchestration/manual-review-tasks`
- `POST /api/orchestration/manual-review-tasks/{task_id}/actions`
- `GET /api/execution/intents`
- `GET /api/execution/orders`
- `GET /api/execution/control-rules`
- `POST /api/execution/control-rules`

### 4.3 新主路径完成条件

满足以下条件后，才可认为新平台主链可切主：

- builtin 策略已迁入 `strategy_specs + strategy_versions`
- `avoid` 可先于 `income` 生效
- `Manual Review Gate` 已位于 `FinalDecision -> ExecutionIntent` 之间，未审批决策不会进入下单路径
- `FinalDecision -> ExecutionIntent -> PaperExecution` 路径已替代旧 `StrategyPlan -> PaperTrade`
- simulator 提交已基于 `execution_orders` 而非 `PaperTrade`
- 事件详情 / 仪表盘 / 静态控制台至少能从 projection 读取核心数据

## 5. 风险与回退提示

- **最大技术风险 1：** 当前没有 Alembic，`app/db/base.py` 的 runtime schema helper 会变复杂；实现时要保证 helper 只做最小兼容，不演变成第二套 ORM。
- **最大技术风险 2：** `app/static/app.js` 已经很大；前端迁移时如果继续无边界增长，后续维护会恶化。因此新增页面逻辑必须按模块函数分组，哪怕仍然保留在单文件。
- **最大技术风险 3：** `PaperTrade` 与 `event_id` 绑定太深；兼容投影必须尽早建立，否则新 execution 层落地后旧接口会大量断裂。
- **最大技术风险 4：** simulator 接入当前仍带 bridge / SDK 差异；执行域与 adapter 域边界必须先收紧，再继续加功能。

## 6. 实施完成后的收口顺序

1. 先开 `strategy_platform_definition_enabled`
2. 再开 `strategy_platform_runtime_enabled`
3. 再开 `strategy_platform_execution_enabled`
4. 再开 `strategy_platform_projection_enabled`
5. 最后开 `strategy_platform_console_enabled`

发布顺序必须遵守“后端定义层 -> runtime -> execution -> projection -> console”，不要反过来先切 UI。
