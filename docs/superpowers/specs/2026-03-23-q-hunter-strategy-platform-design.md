# Q Hunter 策略平台中间设计稿

- 日期：2026-03-23
- 状态：中间草稿（用于锁定已确认方向，防止后续设计遗漏）
- 范围：策略定义、运行编排、模拟执行、后台控制台、扩展机制

## 1. 背景

当前仓库中的策略链路仍然带有明显 MVP 痕迹：

```text
EventInstance
  -> SignalService
  -> StrategyService
  -> PaperTradingService
  -> SimulatorIntegrationService
```

关键现实锚点：

- `app/services/signal_service.py`：当前主要输出 `risk_score / algo_intensity_score / toxicity_score / policy_hint`
- `app/services/strategy_service.py`：当前主要是事件类型与 `policy_hint` 的硬编码模板映射
- `app/services/paper_trading_service.py`：当前会基于 `StrategyPlan` 直接生成纸面交易与回放
- `app/services/simulator_integration_service.py`：当前把纸面交易快照进一步提交到模拟盘/bridge

`docs/q_hunter` 中的策略则已经明显超出上述 MVP 粒度：文档实际描述的是一个同时包含 `income` 与 `avoid`、支持规则组合、执行约束、全局防御、模拟执行与未来实盘适配的完整策略运行平台。

因此，本轮设计不以“局部修补当前策略服务”为目标，而是将策略提升为系统中的一等公民，允许对现有策略实现层做结构性重构。

## 2. 已确认的设计边界

当前已确认的边界如下：

1. 目标形态：**完整产品方案**
2. 覆盖范围：**端到端全链路**
3. 执行深度：**模拟盘闭环 + 实盘预留**
4. 优先级：**策略模型优先**
5. 自定义策略方式：**配置驱动优先**
6. 前端范围：**完整后台控制台**
7. 数据能力：**现状演进优先**，Level-2 / 逐笔 / 外部事件 / NLP 作为扩展位预留
8. 架构方向：**方案 A 为主**，同时保留少量复杂策略通过代码接入的灵活性
9. 重构态度：允许对当前粗糙的策略实现层做彻底重构

## 3. 总体目标架构

目标系统不再把策略当成 `signal -> plan` 的轻量映射，而是升级为完整的策略运行平台：

```text
数据与事件输入层
  -> 特征与信号计算层
  -> 策略领域中心
       -> Guard / Avoid Layer
       -> Income Strategy Layer
       -> Decision / Risk Layer
  -> Execution Orchestrator
       -> Paper Runtime
       -> Simulator Broker Adapter
       -> Future Live Adapter
  -> 观测与后台管理层
```

### 3.1 核心原则

- **策略是一等公民**：有定义、版本、参数、状态、风控、执行记录、评估结果
- **信号不等于策略**：Signal 负责描述市场/事件状态；Strategy 负责做可执行决策
- **执行域与策略域解耦**：策略不直接感知 gmtrade / HTTP bridge / 订单状态码细节
- **配置驱动为主，代码扩展兜底**：默认新策略通过规格配置接入，复杂策略仅替换局部节点

## 4. 三层策略结构

结合 `docs/q_hunter/q_hunter-gpt.md` 中“硬过滤器 -> 主策略打分 -> 执行引擎”的结构，本系统正式采用三层策略结构：

```text
Layer 1: Guard / Avoid Layer
Layer 2: Income Opportunity Layer
Layer 3: Execution Layer
```

### 4.1 Layer 1：Guard / Avoid Layer

负责识别“不该做、需要约束、需要防御”的情形。

### 4.2 Layer 2：Income Opportunity Layer

负责识别“值得参与、值得加减仓、值得退出”的收益机会。

### 4.3 Layer 3：Execution Layer

负责把上游决策转成纸面执行、模拟盘执行、订单状态同步、组合快照与回放分析。

## 5. `income` / `avoid` 的正式建模

### 5.1 两者都是一等策略类型

统一策略模型继续保留：

- `category: income | avoid`

但 `category` 不再只是标签，而是决定运行语义。

#### `income`

产出正向收益动作，例如：

- 开仓
- 加仓
- 减仓
- 持有
- 分批止盈
- 退出

#### `avoid`

产出规避与防御动作，例如：

- 阻止开仓
- 延后入场
- 降低目标仓位
- 取消挂单
- 强制减仓
- 强制退出
- 冻结范围
- 切换为仅观察

### 5.2 `avoid` 的三种作用方式

- `pre_filter`：前置过滤器
- `runtime_interceptor`：运行中干预器
- `global_guard`：系统级防御器

这意味着 `avoid` 不只是“通过/不通过”的过滤条件，而是一条独立规避策略链。

### 5.3 `avoid` 的子类型

为匹配文档中的不同力度，`avoid` 需要进一步区分：

- `hard_blocker`：硬过滤器，禁止交易或硬阻断
- `soft_guard`：软约束器，允许交易但施加执行约束
- `global_defense`：全局防御器，对账户/组合/系统层面施加保护

## 6. 统一策略模型 `StrategySpec`

统一抽象目标：无论是内置策略、配置策略还是少量代码增强策略，系统内部统一看成 `StrategySpec`。

```text
StrategySpec
  = 基础信息
  + category(income|avoid)
  + effect_mode
  + 数据需求
  + 特征引用
  + 条件树
  + 动作模板
  + 风控模板
  + 运行约束
  + 扩展绑定
```

### 6.1 基础信息

- `strategy_key`
- `name`
- `category`
- `role`
- `horizon`
- `status`
- `owner_type`
- `source_type` (`builtin | config | hybrid_code`)

### 6.1.1 术语对齐

为避免后续实现与 UI 口径混乱，统一约定：

- `category`：仅允许 `income | avoid`
- `role` / `effect_mode`：描述策略在其 category 下承担的语义角色
- `guard` 不是第三个 `category`，而是 `avoid` 体系下的一组角色语义统称

例如：

- `category=avoid, role=hard_blocker`
- `category=avoid, role=soft_guard`
- `category=avoid, role=global_defense`
- `category=income, role=entry`
- `category=income, role=exit`

### 6.2 数据需求

- 必需数据源 / 可选数据源
- 数据粒度
- 刷新频率
- 延迟等级
- 事件依赖
- L2 / 逐笔 / NLP / 外部事件扩展位

### 6.3 特征引用

策略不直接硬编码所有指标，而是通过 `FeatureRef[] -> FeatureCatalog` 引用统一特征目录。

### 6.4 条件树

至少拆成：

- `entry_conditions`
- `add_conditions`
- `reduce_conditions`
- `exit_conditions`
- `invalidate_conditions`

支持：

- 阈值比较
- 区间比较
- 布尔条件
- 持续满足 N 个窗口
- AND / OR / NOT
- 分层确认

### 6.5 动作模板

基础动作：

- `open_long`
- `add_long`
- `reduce_long`
- `close_long`
- `block_entry`
- `freeze_scope`
- `cancel_pending_orders`
- `observe_only`

### 6.6 风控模板

- 单笔仓位上限
- 单策略仓位上限
- 单标的暴露上限
- 组合总仓限制
- 冷却期
- 最大回撤止损
- 时间止损
- 流动性保护
- 波动率保护
- 黑名单 / 禁入窗口

### 6.7 运行约束

- 是否允许重复触发
- 是否允许同标的并发实例
- 是否允许金字塔加仓
- 最大持有时长
- 是否需要人工确认
- 是否允许自动恢复

### 6.8 扩展绑定

仅开放有限代码扩展点：

- `feature_provider_handler`
- `condition_evaluator_handler`
- `signal_enricher_handler`
- `action_sizer_handler`
- `risk_override_handler`

## 7. 这轮补出的关键遗漏项

对照 `docs/q_hunter` 再核查后，除 `income / avoid` 外，还必须显式纳入以下项：

### 7.1 交易方式约束（之前容易被忽略）

文档中大量动作不是简单“买/卖”，还包括：

- 只用限价单
- 不追突破
- 只做回踩
- 仅观察不自动提交
- 暂停低流动性标的
- 降低总仓位
- 轮动到 ETF / 大票

因此需新增：

- `trading_constraints`
- `allowed_order_types`
- `entry_style_constraints`
- `symbol_trading_restrictions`
- `execution_mode_override`

### 7.2 风控作用域分层

需要支持：

- `symbol`
- `strategy_instance`
- `strategy_family`
- `account`
- `portfolio`
- `global`

并允许多层级叠加生效。

### 7.3 冲突裁决与优先级

需要新增：

- `strategy_priority`
- `guard_priority`
- `conflict_resolution_policy`

默认规则建议：

1. `hard_blocker` 优先于所有 `income`
2. `force_exit` 优先于 `reduce_position`
3. `global_guard` 优先于 `symbol_guard`
4. `soft_guard` 可转为执行约束叠加到 `income`
5. 多个 `income` 之间按评分、置信度、预算排序

### 7.4 数据不足时的运行状态

为适应“现状演进优先”，需新增运行准备度状态：

- `ready`
- `degraded`
- `blocked_by_data`
- `simulation_only`
- `spec_only`

### 7.5 市场环境 / Regime 建模

需补：

- `market_regime_tags`
- `preferred_environment`
- `forbidden_environment`

### 7.6 人工确认门

系统不能只有“自动执行 / 不执行”两档，还需支持：

- `manual_confirm_required`
- `review_before_submit`
- `paper_then_manual_promote`

## 8. 当前系统与目标系统的切换关系

### 8.1 当前链路

```text
EventInstance
  -> build_signal_from_event_instance()
  -> StrategyService.build_plan()
  -> _build_trade_bundle()
  -> submit_event()
```

### 8.2 目标链路

```text
Event / Market Context
  -> Feature Pipeline
  -> Signal Engine
  -> Avoid Strategy Chain
  -> Guard Envelope
  -> Income Strategy Chain
  -> Final Decision Engine
  -> Execution Orchestrator
  -> Paper Runtime / Simulator Adapter
  -> Order / Position / Account Projection
```

### 8.3 明确结论

- 当前 `StrategyPlan` 不能再承担“策略定义”的角色
- 未来至少要拆分为：
  - `StrategySpec`
  - `CompiledStrategy`
  - `StrategyDecision`
  - `ExecutionIntent`
  - `StrategyRunInstance`
- 现有 `signal_service.py`、`paper_trading_service.py`、`simulator_integration_service.py` 中的有价值逻辑应下沉复用，而不是继续把策略主路径堆在 `strategy_service.py` 里

## 9. 第 3 部分：运行时流程与状态机

这一部分定义统一策略模型在真实运行时如何进入“双链策略系统”，并最终进入模拟盘闭环。

### 9.1 运行主链

```text
RuntimeContext
  -> Feature Evaluation
  -> Signal Evaluation
  -> Guard / Avoid Evaluation
  -> Guard Envelope Build
  -> Income Evaluation
  -> Decision Arbitration
  -> Execution Intent Build
  -> Execution Routing
  -> Paper / Simulator Execution
  -> Order / Position / Account Projection
  -> Replay / Analysis / Audit
```

### 9.2 先 Guard 后 Income 的原则

系统运行时必须遵循：

- `avoid` 先于 `income`
- `guard` 约束 `income`
- `income` 不能绕过 `guard`

原因是 `docs/q_hunter` 中的大量 `avoid` 实际承担的是系统级行为约束：

- 假突破当天不追
- 机器震荡日只用限价单
- 流动性毒性升高时全系统降风险
- 高撤单率时冻结自动下单
- 风险提示后不抄第一波

因此不能让 `income` 先开仓，再被动回滚；正确方式是先生成规避包络，再让收益策略在约束下运行。

### 9.3 运行时统一对象

建议运行时至少引入以下对象：

#### `OrchestrationRun`

作为一次完整运行链路的根对象，用于解决多账户、同 symbol 并发、同一触发源多批次运行时的统一主键问题。

- `orchestration_run_id`
- `trigger_source_type`
- `trigger_source_id`
- `portfolio_scope_id`
- `account_scope_id`
- `symbol`
- `run_mode`
- `started_at`
- `ended_at`

后续所有 runtime / decision / execution / audit 对象，均应以 `orchestration_run_id` 为根主键进行串联，而不再依赖 `event_id` 或 `symbol` 作为事实主键。

#### `RuntimeContext`

统一输入上下文：

- `trigger_type`
- `symbol`
- `event_payload`
- `market_snapshot`
- `feature_snapshot`
- `account_snapshot`
- `portfolio_snapshot`
- `system_state`
- `clock`

#### `GuardDecision`

单条 `avoid` 策略的输出：

- `strategy_key`
- `verdict`
- `actions[]`
- `constraints[]`
- `apply_scope`
- `priority`
- `reason`
- `expires_at`

#### `GuardEnvelope`

所有规避策略汇总后的包络对象：

- `orchestration_run_id`
- `effective_verdict`
- `aggregated_actions[]`
- `aggregated_constraints[]`
- `blocked_scopes[]`
- `required_reviews[]`
- `winning_rules[]`

#### `IncomeDecision`

单条收益策略的输出：

- `strategy_key`
- `direction`
- `confidence`
- `score`
- `proposed_actions[]`
- `desired_position`
- `timing_plan`
- `invalidation_plan`
- `rationale`

#### `FinalDecision`

裁决后的最终结果：

- `orchestration_run_id`
- `status`
- `approved_actions[]`
- `rejected_actions[]`
- `applied_constraints[]`
- `required_manual_review`
- `execution_mode`
- `decision_reason`

#### `ExecutionIntent`

执行编排层的标准输入：

- `intent_id`
- `orchestration_run_id`
- `symbol`
- `action_plan`
- `order_plan`
- `risk_limits`
- `route_target`
- `execution_mode`
- `source_decision_refs`

### 9.4 Guard / Avoid 实例状态机

```text
draft
  -> monitoring
  -> triggered
  -> enforcing
  -> cooling_down
  -> released
  -> archived
```

语义说明：

- `monitoring`：持续观察规避条件
- `triggered`：命中但未完全生效
- `enforcing`：规避动作已开始影响执行
- `cooling_down`：条件开始缓和，但仍在冷却期
- `released`：约束解除

这适用于诸如：高撤单率锁定、VPIN 超阈值防御、监管事件禁入期、机器震荡日的交易约束等场景。

### 9.5 Income 实例状态机

```text
draft
  -> armed
  -> confirmed
  -> pending_entry
  -> entered
  -> scaling
  -> reducing
  -> exiting
  -> exited
  -> invalidated
  -> blocked
```

语义说明：

- `armed`：前置条件已满足，等待确认窗口
- `confirmed`：确认完成，具备形成执行意图的资格
- `pending_entry`：已通过裁决，等待具体执行时点
- `entered`：已建仓
- `scaling`：运行中动态加减仓
- `reducing`：处于主动减仓阶段
- `exiting`：准备平仓
- `invalidated`：逻辑被证伪
- `blocked`：被 `GuardEnvelope` 或系统风控阻断

### 9.6 Guard 与 Income 的交互方式

建议采用 **包络约束模式**：

```text
Avoid Strategy Chain
   -> GuardDecision[]
   -> GuardEnvelope
   -> Income Strategy Chain (under envelope)
```

优势：

- 避免策略之间互相硬编码依赖
- 易于审计“谁拦截了谁”
- 易于在后台控制台展示
- 易于回放和复盘

### 9.7 GuardEnvelope 的裁决规则

默认规则建议如下：

1. `hard_blocker > soft_guard > income`
2. `force_exit > reduce_position > throttle_size > defer_entry`
3. `global > portfolio > account > symbol`
4. 更高优先级 `guard` 覆盖更低优先级 `guard`
5. `income` 只能在 `GuardEnvelope` 允许的范围内选取动作

典型结果包括：

- 禁止开仓：直接阻断 `income`
- 降仓 + 只限价单：允许收益策略存在，但执行规模与方式被收紧
- 强制退出：覆盖收益策略的继续持有动作

### 9.8 人工确认门

人工确认门应放在：

```text
Decision Arbitration -> Manual Review Gate -> Execution Intent Build
```

用于支持以下模式：

- 全自动执行
- 半自动确认
- 纯观察

典型触发场景：

- 新上线策略
- `hybrid_code` 策略
- 高风险事件类策略
- 大资金账户
- 数据降级运行状态下的策略

### 9.9 执行路由与模拟盘闭环

执行编排层统一接收 `ExecutionIntent`，再根据执行目标路由：

```text
ExecutionIntent
   -> ExecutionOrchestrator
       -> PaperExecutionEngine
       -> SimulatorExecutionEngine
       -> FutureLiveExecutionEngine
```

#### `PaperExecutionEngine`

负责：

- 纸面订单生成
- 虚拟成交与回放路径生成
- 组合快照与收益曲线

可吸收现有：

- `app/services/paper_trading_service.py`
- `app/services/paper_portfolio_service.py`

#### `SimulatorExecutionEngine`

负责：

- 路由至模拟盘 broker adapter
- 委托生命周期管理
- 外部订单/账户状态同步与归一化

可吸收现有：

- `app/services/simulator_integration_service.py`
- `gmtrade_bridge/main.py`

### 9.10 投影、回放与审计

控制台、报表、复盘不应直接消费核心运行对象，而应消费投影层：

- `StrategyRunProjection`
- `OrderProjection`
- `PositionProjection`
- `AccountProjection`
- `PortfolioProjection`
- `GuardInterventionProjection`
- `ReplayProjection`

审计链必须至少记录：

```text
OrchestrationRun
 -> RuntimeContext Snapshot
Trigger
 -> Features
 -> Signals
 -> Guard decisions
 -> Guard envelope
 -> Income decisions
 -> Final decision
 -> Execution intent
 -> Orders / fills
 -> Position / account changes
```

### 9.11 与当前系统的迁移落点

- `signal_service.py`：可保留为 `Signal Engine` 初始实现的一部分
- `paper_trading_service.py`：拆分并下沉到 `PaperExecutionEngine + ReplayProjection`
- `simulator_integration_service.py`：下沉到 `SimulatorExecutionEngine + BrokerAdapter`
- `strategy_service.py` 当前主路径：由 `Strategy Compiler + Guard Chain + Income Chain + Decision Engine` 替代
- `StrategyPlan`：拆分为 `StrategySpec / StrategyDecision / ExecutionIntent`

## 10. 第 4 部分：领域对象与持久化模型

这一部分回答的是：数据库和领域对象应如何重构，才能支撑统一策略平台，并替代当前围绕 `EventInstance / PaperTrade / BrokerSimulatorOrder` 的 MVP 粗粒度模型。

### 10.1 当前模型的核心问题

从当前 `app/db/models.py` 可见，现有主要对象为：

- `EventInstance`
- `PaperTrade`
- `PaperTradeReplayPoint`
- `PaperPortfolioSnapshot`
- `BrokerSimulatorConfig`
- `BrokerSimulatorAccountSnapshot`
- `BrokerSimulatorOrder`

主要问题：

1. `EventInstance` 仍是中心，而策略只是附属字段
2. `PaperTrade` 同时承担“策略决策 + 执行记录 + 收益结果”，语义过于混杂
3. `BrokerSimulatorOrder` 仍然过于绑定 `event_id`
4. 多个表默认 `一个 event -> 一条记录`，不适合未来“一次触发 -> 多条策略实例 -> 多个执行意图 -> 多张订单”的结构

### 10.2 新的数据模型分层

建议把持久化模型拆成 5 层：

```text
L1. Source Layer
L2. Strategy Definition Layer
L3. Runtime Layer
L4. Execution Layer
L5. Projection Layer
```

### 10.3 L1：Source Layer

这一层保留现有事件资产，但不再作为策略域中心。

#### 保留核心对象：`EventInstance`

继续作为事件源对象，保留：

- `event_type_code`
- `symbol`
- `sector`
- `start_ts`
- `end_ts`
- `severity`
- `baseline_score`
- `lob_score`
- `top_features`
- `weak_label_hit`
- `data_quality_status`

#### 建议新增的 source 对象

- `MarketSnapshot`
- `FeatureSnapshot`
- `ExternalSignalSnapshot`

原因：未来策略输入不可能只靠 `EventInstance`，还需要盘中行情快照、特征快照、外部事件与情绪快照。

### 10.4 L2：Strategy Definition Layer

这是当前系统最缺失的一层。

#### `strategy_specs`

定义“策略是什么”。建议字段：

- `id`
- `strategy_key`
- `name`
- `category`
- `role`
- `horizon`
- `owner_type`
- `source_type`
- `status`
- `description`
- `created_at`
- `updated_at`

#### `strategy_versions`

定义“某个策略的具体版本”。建议字段：

- `id`
- `strategy_spec_id`
- `version_no`
- `is_current`
- `change_summary`
- `compiled_status`
- `runtime_readiness`
- `created_at`
- `published_at`

独立版本表的原因：

- 后台需要版本管理
- 回放与审计必须绑定具体版本
- 内置策略与自定义策略都需要冻结版本执行

#### `strategy_parameter_sets`

用于记录阈值、窗口、持有期、仓位比例、冷却期、止损止盈等策略参数集。

#### `strategy_data_requirements`

用于记录：

- required source
- optional source
- granularity
- latency
- degradation policy

#### `strategy_extension_bindings`

用于给 `hybrid_code` 策略绑定扩展点：

- `handler_type`
- `handler_key`
- `config_json`

### 10.5 L3：Runtime Layer

这是新系统的核心层。

#### `orchestration_runs`

作为一次完整运行链路的根记录表，用于承接同一触发源在多账户、多作用域、同 symbol 并发场景下的统一运行主键。建议字段：

- `id`
- `trigger_source_type`
- `trigger_source_id`
- `portfolio_scope_id`
- `account_scope_id`
- `symbol`
- `run_mode`
- `run_status`
- `runtime_context_hash`
- `started_at`
- `ended_at`
- `created_at`

建议约束：

- `id` 作为所有 runtime / decision / execution / audit 对象的统一根引用
- 对 `trigger_source_type + trigger_source_id + account_scope_id + symbol + runtime_context_hash` 建唯一性或幂等约束，避免重复生成同批次运行根记录
- 审计与回放必须以 `orchestration_run_id` 为首要检索键

#### `strategy_run_instances`

表示“某个策略版本在某次上下文中的一次运行实例”。建议字段：

- `id`
- `orchestration_run_id`
- `strategy_spec_id`
- `strategy_version_id`
- `trigger_source_type`
- `trigger_source_id`
- `portfolio_scope_id`
- `account_scope_id`
- `symbol`
- `runtime_context_hash`
- `category`
- `state`
- `score`
- `confidence`
- `started_at`
- `updated_at`
- `ended_at`

#### `guard_decisions`

持久化单条 `avoid` 策略输出。建议字段：

- `id`
- `run_instance_id`
- `verdict`
- `apply_scope`
- `priority`
- `reason`
- `expires_at`
- `raw_actions_json`
- `raw_constraints_json`
- `created_at`

#### `guard_envelopes`

持久化某次规避链汇总结果。建议字段：

- `id`
- `orchestration_run_id`
- `portfolio_scope_id`
- `account_scope_id`
- `symbol`
- `trigger_source_type`
- `trigger_source_id`
- `effective_verdict`
- `winning_rules_json`
- `aggregated_actions_json`
- `aggregated_constraints_json`
- `created_at`

#### `income_decisions`

持久化收益策略输出。建议字段：

- `id`
- `orchestration_run_id`
- `run_instance_id`
- `direction`
- `score`
- `confidence`
- `desired_position_pct`
- `timing_plan_json`
- `invalidation_plan_json`
- `rationale`
- `created_at`

#### `final_decisions`

记录最终裁决。建议字段：

- `id`
- `orchestration_run_id`
- `portfolio_scope_id`
- `account_scope_id`
- `trigger_source_type`
- `trigger_source_id`
- `symbol`
- `status`
- `required_manual_review`
- `execution_mode`
- `decision_reason`
- `approved_actions_json`
- `rejected_actions_json`
- `applied_constraints_json`
- `created_at`

#### `strategy_state_transitions`

记录策略实例状态机流转。建议字段：

- `id`
- `run_instance_id`
- `from_state`
- `to_state`
- `transition_reason`
- `metadata_json`
- `created_at`

这张表对以下场景至关重要：

- 策略回放
- 运行态监控
- 审计与调试
- 运营排障

### 10.6 L4：Execution Layer

当前 `PaperTrade` 与 `BrokerSimulatorOrder` 的大部分职责应拆入这一层。

#### `execution_intents`

统一执行意图对象，承接 runtime 与 execution。建议字段：

- `id`
- `orchestration_run_id`
- `final_decision_id`
- `run_instance_id`
- `portfolio_scope_id`
- `account_scope_id`
- `symbol`
- `execution_mode`
- `route_target`
- `status`
- `idempotency_key`
- `retry_count`
- `last_retry_at`
- `recovery_status`
- `action_plan_json`
- `order_plan_json`
- `risk_limits_json`
- `created_at`

#### `execution_orders`

统一订单对象，抽象 paper / simulator / live。建议字段：

- `id`
- `execution_intent_id`
- `orchestration_run_id`
- `symbol`
- `account_scope_id`
- `order_side`
- `order_type`
- `requested_quantity`
- `limit_price`
- `status`
- `filled_quantity`
- `avg_fill_price`
- `submitted_at`
- `updated_at`
- `broker_type`
- `broker_order_ref`
- `submission_idempotency_key`
- `attempt_no`
- `superseded_by_order_id`
- `raw_request_json`
- `raw_response_json`

#### `execution_control_rules`

用于持久化 Execution Control Plane 的当前有效控制状态。建议字段：

- `id`
- `rule_type`（freeze / observe_only / mode_override / manual_only 等）
- `apply_scope`
- `portfolio_scope_id`
- `account_scope_id`
- `symbol`
- `strategy_spec_id`
- `status`
- `reason`
- `effective_from`
- `effective_until`
- `created_by_type`（system / user）
- `created_by_ref`
- `created_at`

#### `execution_control_action_logs`

记录控制面动作审计。建议字段：

- `id`
- `control_rule_id`
- `action_type`
- `from_status`
- `to_status`
- `reason`
- `actor_type`
- `actor_ref`
- `created_at`

#### `manual_review_tasks`

用于持久化人工确认门任务。建议字段：

- `id`
- `orchestration_run_id`
- `final_decision_id`
- `execution_intent_id`
- `task_status`（pending / approved / rejected / expired / cancelled）
- `review_scope`
- `reason`
- `deadline_at`
- `created_at`

#### `manual_review_task_actions`

记录人工确认任务的处理动作。建议字段：

- `id`
- `manual_review_task_id`
- `action`
- `comment`
- `actor_ref`
- `created_at`

#### `execution_fills`

未来不能假设“一单一成交”，因此需要显式成交表：

- `id`
- `execution_order_id`
- `fill_price`
- `fill_quantity`
- `fill_ts`
- `fee`
- `raw_fill_json`

#### `execution_accounts`

统一账户快照中心。建议字段：

- `id`
- `account_scope_id`
- `mode`
- `asof_ts`
- `cash`
- `available_cash`
- `market_value`
- `total_equity`
- `positions_json`
- `source_ref`

#### `execution_positions`

统一持仓投影中心。建议字段：

- `id`
- `account_scope_id`
- `symbol`
- `quantity`
- `sellable_quantity`
- `avg_cost`
- `mark_price`
- `market_value`
- `unrealized_pnl`
- `asof_ts`

### 10.7 L5：Projection Layer

这一层面向 UI、分析、回放，不直接参与核心裁决。

建议投影对象：

- `strategy_run_projections`
- `guard_intervention_projections`
- `order_projections`
- `portfolio_projections`
- `replay_projections`

### 10.8 现有表的处理建议

#### 保留并继续利用

- `EventInstance`：保留为 source layer 入口
- `PaperTradeReplayPoint`：其“回放点”概念有价值，可迁移至 `ReplayProjection`
- `BrokerSimulatorConfig`：保留为 broker adapter 配置
- `BrokerSimulatorConnectionLog`：保留为 adapter 运维日志

#### 重构吸收

- `PaperPortfolioSnapshot` -> 拆成 `execution_accounts + execution_positions + portfolio_projections`
- `BrokerSimulatorAccountSnapshot` -> 并入统一账户快照模型
- `BrokerSimulatorOrder` -> 并入统一 `execution_orders`

#### 降级为过渡表 / 最终替代

- `PaperTrade` 不应再是核心交易中心，后续应拆成：
  - `income_decisions`
  - `final_decisions`
  - `execution_intents`
  - `execution_orders`
  - `portfolio_projections`

### 10.9 与当前 `event -> one record` 结构的冲突

当前多个表默认：

```text
一个 event_id -> 一条记录
```

例如：

- `PaperTrade.event_id` 唯一
- `PaperPortfolioSnapshot.event_id` 唯一

这对 MVP 有利，但对目标系统会形成硬限制，因为未来需要支持：

- 一个事件触发多条收益策略
- 一个事件同时命中多条规避策略
- 一个策略实例产生多次动作
- 一个执行意图拆成多张订单
- 一个账户随时间形成连续快照

因此未来核心关系应改为：

```text
trigger_source
  -> orchestration_run
  -> strategy_run_instance
  -> final_decision
  -> execution_intent
  -> execution_order
```

而不是继续停留在：

```text
event
  -> paper_trade
  -> broker_order
```

### 10.10 本部分结论

一句话总结：

> 持久化模型的中心必须从 `event / paper_trade` 转向 `strategy_run / execution_intent`。

这是完整后台控制台、回放审计、冲突裁决、独立规避链、配置驱动策略版本化能够成立的前提。

## 11. 第 5 部分：执行编排与模拟盘闭环

这一部分回答的是：策略裁决完成后，系统如何进入 paper runtime，如何接模拟盘，如何同步状态，并最终形成统一执行闭环。

### 11.1 执行层目标

执行层的目标不是“把一个策略动作发出去”，而是提供一套统一运行时，支持：

- 收益策略动作执行
- 规避策略动作执行
- `paper / simulator / future_live` 统一抽象
- 订单生命周期跟踪
- 账户与持仓状态投影
- 回放、审计、监控
- 后续实盘接入时不改策略域

因此必须将：

```text
Strategy Domain
```

与：

```text
Broker / Simulator Domain
```

彻底解耦。

### 11.2 执行总链路

建议执行主链明确为：

```text
OrchestrationRun
  -> FinalDecision
  -> ExecutionIntentBuilder
  -> ExecutionOrchestrator
      -> PolicyNormalizer
      -> RiskCheckGate
      -> RouteSelector
      -> OrderPlanBuilder
      -> PaperExecutionEngine / SimulatorExecutionEngine
      -> Fill / Status Sync
      -> Account / Position Projection
      -> Replay / Audit Emit
```

### 11.3 `ExecutionOrchestrator`

`ExecutionOrchestrator` 是执行层总入口，负责：

1. 接收 `ExecutionIntent`
2. 归一化动作与约束
3. 应用执行前风控
4. 选择执行路由
5. 生成订单计划
6. 下发到 paper 或 simulator
7. 处理回执和状态同步
8. 更新投影与审计链

它不负责：

- 策略判断
- 信号计算
- 直接理解 q_hunter 策略语义
- 直接依赖 gmtrade 细节

### 11.4 `ExecutionIntentBuilder`

在 `FinalDecision -> ExecutionIntent` 之间需要单独的 builder 层。

原因：`FinalDecision` 仍属于决策语义，不能直接当成订单。它可能包含：

- 开仓动作
- 降仓约束
- 仅限价单
- 延后到某时间点执行
- 仅观察不自动下发

`ExecutionIntentBuilder` 负责输出：

- 标准化动作
- 下单模式
- 时间窗
- 仓位预算
- 风控限制
- 路由目标
- 执行说明

### 11.5 执行前标准化

#### `PolicyNormalizer`

负责将策略层输出统一成执行层能力，例如将：

- `only_limit_orders`
- `no_breakout_chasing`
- `pullback_only`
- `observe_only`
- `freeze_scope`

转成统一执行约束对象。

#### `RiskCheckGate`

这是执行层最后一道硬门。它与策略层 risk template 不同，执行层关注：

- 账户现金是否足够
- 当前组合暴露是否超限
- 是否有全局冻结
- 是否存在重复下单
- 当前模式是否允许自动下单
- 当前标的是否在禁止名单

原则是：

```text
策略允许 != 执行允许
```

### 11.6 `RouteSelector`

决定执行去哪。建议支持：

- `paper`
- `simulator`
- `future_live`

选择依据包括：

- `execution_mode`
- 策略版本 readiness
- 账户模式
- 是否人工批准
- 是否为降级运行
- 当前系统开关

推荐规则：

- `spec_only / blocked_by_data`：不进入执行
- `simulation_only`：仅允许 `paper / simulator`
- `manual_review_required` 未通过：不下发
- live 未开放：强制 simulator

`RiskCheckGate / RouteSelector` 不能只依赖内存态，它们必须读取持久化的：

- `execution_control_rules`
- `manual_review_tasks`
- `final_decisions`

才能保证系统重启后仍可恢复控制状态和审批状态。

### 11.7 `OrderPlanBuilder`

负责把 `ExecutionIntent` 转成一组订单计划。

原因：目标动作往往不是一张单，而可能是：

- 分批建仓
- 尾盘定时挂单
- 触发后撤单重挂
- 强制减仓
- 全部撤单
- 限价转市价 fallback

建议输出：

```text
OrderPlan
- plan_id
- intent_id
- steps[]
```

每个 step 可以是：

- `submit_order`
- `cancel_order`
- `replace_order`
- `wait_until`
- `check_condition`
- `force_exit_position`

### 11.8 `PaperExecutionEngine`

这一层不是简单 mock 下单，而是完整的 paper runtime。

职责包括：

- 接收标准化订单计划
- 模拟委托提交
- 模拟成交规则
- 推进持仓与账户变化
- 写入 paper execution orders / fills
- 生成 replay points
- 生成账户/组合投影

应吸收现有：

- `app/services/paper_trading_service.py` 的交易生成能力
- `app/services/paper_portfolio_service.py` 的账户与收益轨迹能力
- `PaperTradeReplayPoint` 的阶段回放概念

旧链路：

```text
plan -> paper trade
```

目标链路：

```text
execution intent -> order plan -> paper orders/fills -> position/account projections
```

### 11.9 `SimulatorExecutionEngine`

这是 paper 之上的真实外部模拟盘接入层。

职责包括：

- 将统一订单计划翻译成 broker adapter 命令
- 提交到 gmtrade bridge / simulator provider
- 轮询或订阅订单状态
- 做状态归一化
- 同步账户和持仓
- 写回统一执行层对象

应吸收现有：

- `app/services/simulator_integration_service.py`
- `gmtrade_bridge/main.py`
- 订单状态归一化逻辑
- 账户同步逻辑
- 连接状态与错误处理逻辑

### 11.10 Broker Adapter 边界

建议分层：

```text
SimulatorExecutionEngine
  -> BrokerAdapter Interface
      -> GmtradeBridgeAdapter
      -> FutureBrokerAdapters...
```

Adapter 只负责：

- `submit_order`
- `cancel_order`
- `query_order`
- `query_account`
- `query_positions`
- `health_check`

Adapter 不负责：

- 策略语义
- 风控裁决
- 回放逻辑
- UI 投影

这样未来切实盘时，只替换 adapter，不碰策略域和 orchestrator 主逻辑。

### 11.11 统一订单状态模型

当前系统已有订单状态归一化思路，应保留并上升为平台标准。

平台内部应采用 **canonical 状态 + alias 映射**：

canonical 集合建议至少覆盖：

- `created`
- `pending_new`
- `submitted`
- `acknowledged`
- `partially_filled`
- `filled`
- `pending_cancel`
- `cancelled`
- `rejected`
- `expired`
- `pending_trigger`
- `triggered`
- `failed`

说明：

- 当前仓库与 bridge 历史语义里已存在 `pending_new / pending_trigger / triggered` 等状态，因此平台状态集合不能丢失这些语义
- `cancel_pending` 视为 `pending_cancel` 的 alias，不再作为单独 canonical 状态
- 历史数字码、旧别名、不同 broker 状态码都必须映射到上述 canonical 集合

### 11.12 账户与持仓同步闭环

执行闭环不完整的典型问题是：下了单，但系统不知道账户最终变成什么样。

因此建议强制定一个“执行后投影刷新”链路：

```text
order status changed
  -> reconcile fills
  -> refresh account snapshot
  -> refresh position snapshot
  -> refresh portfolio projection
  -> emit strategy run update
```

至少要形成：

- 订单线
- 成交线
- 持仓线
- 账户线
- 组合线
- 策略实例线

### 11.13 对 `avoid` 动作的执行支持

执行层不能只支持 `income` 的买卖动作，还必须支持：

- `block_entry`
- `defer_entry`
- `cancel_pending_orders`
- `reduce_position`
- `force_exit`
- `freeze_scope`
- `observe_only`

其中分为两类：

#### 订单级动作

- cancel order
- replace order
- submit reduce-only order

#### 账户 / 系统级动作

- freeze strategy
- freeze symbol
- freeze account
- downgrade to manual review
- switch to observe-only

这要求执行层除了订单引擎，还必须有一个 **Execution Control Plane**。

### 11.14 Execution Control Plane

建议单独抽象，不与订单执行混在一起。

职责：

- 冻结 symbol / strategy / account / global scope
- 解除冻结
- 切换 execution mode
- 注入临时约束
- 记录控制动作审计日志

触发来源包括：

- `avoid / global_defense`
- 管理台人工操作
- broker 健康异常
- 风控熔断
- 数据质量异常

### 11.15 重试、幂等与恢复

执行层必须支持：

- intent 幂等键
- order submission 幂等键
- 重试次数限制
- 网络失败后补偿查询
- bridge 超时后的状态回查
- 重启后恢复未完成 intent

原则：

```text
任何执行动作都必须可恢复、可重放、可审计
```

### 11.16 异常分层

建议将异常分成三层：

#### 策略域异常

- 条件不可计算
- 数据缺失
- 版本未发布

#### 执行域异常

- 账户现金不足
- 风控拒绝
- 重复下单
- 冻结中

#### 适配器域异常

- bridge 不可达
- broker 拒单
- 状态同步失败
- 返回格式异常

这样可以在控制台和日志中明确区分：是策略不让做、执行层不让做，还是 broker 出问题。

### 11.17 与当前代码的映射关系

#### 当前可复用

- `simulator_integration_service.py`
  - 保留其连接测试、账户同步、订单状态归一化能力
  - 但角色下沉为 `SimulatorExecutionEngine / BrokerAdapter`

- `gmtrade_bridge/main.py`
  - 保留为外部 bridge 适配实现
  - 不直接进入策略域

- `paper_trading_service.py`
  - “从策略直接产出交易”的主路径要被替代
  - 但内部关于回放点和收益过程的能力可下沉到 paper runtime

#### 当前应被替代

- `PaperTrade` 作为统一执行中心
- `event_id -> broker_order` 的绑定模型
- `StrategyPlan` 直接驱动 paper / simulator 的路径

### 11.18 本部分结论

一句话总结：

> 执行编排层的核心不是“下单”，而是把策略裁决转成可恢复、可审计、可切换路由的执行闭环。

## 12. 第 6 部分：后台控制台信息架构

这一部分回答的是：完整后台控制台应如何围绕“策略是一等公民”来组织信息架构，并清晰体现 `avoid / guard / income / execution` 的差异。

### 12.1 一级导航结构

推荐 6 个一级导航：

1. **策略中心**
2. **编排引擎**
3. **执行监控**
4. **模拟交易**
5. **账户与权限**
6. **审计与系统**

这 6 个导航分别覆盖：

- 策略定义与版本管理
- 运行编排与人工确认门
- 实时监控与冻结/解冻
- 模拟账户、订单、回放、绩效
- 多账户、作用域、权限体系
- 操作日志、审计追踪、系统配置、扩展机制

### 12.2 策略中心

#### 页面结构

- `策略库`
- `策略详情`
- `策略编辑器`
- `Guard / Avoid 专页`

#### 关键展示对象

- 策略名称
- 策略分类标签（`income / avoid`）
- 策略角色标签（如 `entry / exit / hard_blocker / soft_guard / global_defense`）
- 当前版本号
- 发布状态（草稿 / 已发布 / 已冻结 / 已停用）
- 作用域
- 最近更新时间
- 最近执行摘要

#### 关键要求

`avoid / guard` 必须独立可视化，不能与普通收益策略混排，否则会削弱其运行优先级和运维可见性。

### 12.3 编排引擎

#### 页面结构

- `编排列表`
- `编排详情`
- `人工确认门`
- `编排版本`

#### 核心信息

- 编排名称
- 三层链路结构（Guard -> Income -> Execution）
- 触发条件范围
- 作用域过滤（symbol / strategy / account / portfolio）
- 当前运行状态（运行中 / 暂停 / 待确认 / 降级）
- 触发统计、通过率、阻断率

#### 关键要求

编排详情页必须直观看到 `avoid` 如何先于 `income` 生效，而不是把策略当成平铺列表。

### 12.4 执行监控

#### 页面结构

- `实时监控`
- `订单流`
- `冻结管理`
- `异常告警`

#### 核心卡片 / 表格

- 运行中策略实例数
- 当前生效 Guard 数
- 当前冻结作用域数
- 待人工确认任务数
- 订单状态分布
- 执行异常分层统计（策略域 / 执行域 / 适配器域）

#### 关键要求

- 订单表中必须显示策略来源分类（`income / avoid`）与角色（如 `hard_blocker / soft_guard / global_defense / entry / exit`）
- 冻结管理中必须可见作用域路径（global -> portfolio -> account -> symbol）
- 异常必须区分“策略不允许”“执行不允许”“broker 失败”三类

### 12.5 模拟交易

#### 页面结构

- `模拟账户`
- `模拟订单`
- `回放分析`
- `绩效分析`

#### 核心信息

- 账户余额、可用资金、总权益、持仓数
- 订单状态时间线
- 成交与持仓变化
- 收益曲线、回撤、胜率、盈亏分布
- 单策略 / 单版本 / 单编排 / 单作用域绩效对比

#### 关键要求

回放分析不能只看价格轨迹，还要同时展示：

- 触发上下文
- Guard 决策
- FinalDecision
- ExecutionIntent
- 订单 / 成交 / 账户变化

### 12.6 账户与权限

#### 页面结构

- `账户管理`
- `作用域配置`
- `权限矩阵`
- `账户关联`

#### 关键对象

- 账户模式（paper / simulator / future_live）
- 账户可用路由
- 作用域树
- 用户角色与操作权限
- 账户与编排、账户与策略的绑定关系

#### 关键要求

后台需要清晰体现：不是所有账户都能执行所有策略，也不是所有账户都能自动下单。

### 12.7 审计与系统

#### 页面结构

- `操作日志`
- `审计追踪`
- `系统配置`
- `扩展机制`

#### 关键对象

- 配置变更记录
- 策略版本变更记录
- 编排切换记录
- 冻结 / 解冻记录
- 人工确认处理记录
- 扩展 handler 注册与启停状态

### 12.8 最重要的 3 条交互原则

#### 原则 1：`avoid` 及其 guard 角色必须独立可视化

它们不是普通策略标签，而是系统防护链的一部分，因此：

- 策略库必须分栏或分 tab 展示
- 编排链路必须单独画出 Guard 层
- 监控页必须有“防护触发统计”而不是只看收益策略执行数

#### 原则 2：执行链路必须可追溯

用户应能从任意订单、任意冻结动作、任意策略实例，反查到：

- 来源策略版本
- 所属编排
- 触发条件
- Guard 拦截情况
- 最终裁决原因

#### 原则 3：操作闭环必须有反馈

涉及冻结、恢复、切换模式、人工确认、版本切换等操作，必须提供：

- 即时状态反馈
- 审计记录
- 失败原因
- 可恢复路径

### 12.9 必须单独可视化 `avoid` 及其 guard 角色的页面

至少以下页面必须单独展示：

1. `策略库首页`
2. `编排详情`
3. `执行监控 - 订单流`
4. `实时监控总览`

否则很容易把“收益行为”和“防护行为”混成一类，削弱整个系统的核心设计主张。

### 12.10 本部分结论

一句话总结：

> 后台控制台不是普通量化看板，而是围绕“策略定义、规避优先、执行闭环、审计追踪”组织的策略运维平台。

## 13. 第 7 部分：渐进迁移路径

这一部分回答的是：在“现状演进优先”的前提下，如何从当前 MVP 架构迁移到目标策略平台，而不要求一次性推倒重来。

### 13.1 迁移原则

迁移必须遵循 5 条原则：

1. **先建新中枢，再逐步替换旧路径**
2. **先统一模型，再替换执行实现**
3. **新旧路径允许短期并行，但裁决口必须逐步收口**
4. **对模拟盘闭环优先完成，再预留实盘切换点**
5. **以可回退、可审计、可观测为前提迁移**

### 13.2 阶段 0：现有资产冻结与映射

目标：不改主路径行为，先建立“旧对象 -> 新模型”的映射关系。

动作：

- 保留 `EventInstance` 作为 source 入口
- 识别当前 `signal_service.py` 的可复用 signal 逻辑
- 识别当前 `strategy_service.py` 中的内置规则模板，整理为未来 `builtin StrategySpec` 的初始集合
- 识别 `paper_trading_service.py` 与 `simulator_integration_service.py` 中可以下沉的能力边界
- 明确 `PaperTrade / BrokerSimulatorOrder` 的过渡语义

输出：

- 旧模型映射表
- 首批内置策略清单
- 首批 guard 策略清单
- 迁移开关位定义

### 13.3 阶段 1：先落 Strategy Definition Layer

目标：先让“策略定义、版本、参数、数据需求、扩展绑定”独立出来。

动作：

- 建立 `strategy_specs / strategy_versions / strategy_parameter_sets / strategy_data_requirements / strategy_extension_bindings`
- 把当前内置规则映射成首版 builtin 策略定义
- 建立 `StrategySpec -> CompiledStrategy` 的编译链路
- 暂不替换旧执行链，只做定义层和只读编译层

输出：

- 统一策略注册中心
- 可版本化策略目录
- 内置策略初版迁移完成

### 13.4 阶段 2：先落 Runtime Layer，但先只接 paper

目标：先建立 `Guard -> Income -> FinalDecision` 的新裁决主链，但先只走 paper runtime。

动作：

- 建立 `strategy_run_instances / guard_decisions / guard_envelopes / income_decisions / final_decisions / strategy_state_transitions`
- 让旧 `strategy_service.py` 退化为兼容适配器，而不再是主裁决器
- 把 `avoid` 独立规避链优先接通
- 把 `FinalDecision` 作为新执行入口

输出：

- 新运行时主链可用
- `avoid` 优先于 `income` 的机制落地
- 具备可审计的运行实例记录

### 13.5 阶段 3：建立统一 Execution Layer

目标：以 `ExecutionIntent` 为中枢，逐步替代 `plan -> paper trade` 和 `event -> broker order` 两条旧路径。

动作：

- 建立 `execution_intents / execution_orders / execution_fills / execution_accounts / execution_positions`
- 建立 `ExecutionIntentBuilder / ExecutionOrchestrator / RouteSelector / OrderPlanBuilder`
- 让 paper runtime 先全面切换到新执行层
- 建立 `legacy_event_trade_projection` 兼容投影，仅用于旧 API / 旧查询读取
- 从本阶段开始，`PaperTrade` 进入只读冻结，不再作为新链路写入目标

输出：

- 新 paper 执行闭环跑通
- 旧 `PaperTrade` 退出核心路径

### 13.6 阶段 4：接入 SimulatorExecutionEngine

目标：把当前 `simulator_integration_service.py` 收编到统一执行层，而不是让其继续直接依赖 `PaperTrade` 闭合快照。

动作：

- 以 `ExecutionIntent / ExecutionOrder` 替代 `submit_event(event_id)` 的旧提交方式
- 抽出 `BrokerAdapter Interface`
- 保留 gmtrade bridge 和状态归一化逻辑，但下沉为 adapter 实现
- 建立模拟账户/订单/持仓的统一投影更新链

输出：

- paper / simulator 统一执行语义
- broker 状态与平台状态解耦

### 13.7 阶段 5：投影层与后台控制台切换

目标：让控制台不再直接消费旧表，而逐步转向新投影层。

动作：

- 建立 `strategy_run_projections / guard_intervention_projections / order_projections / portfolio_projections / replay_projections`
- 后台优先切换：
  1. 策略中心
  2. 执行监控
  3. 模拟交易
  4. 审计与系统
- 旧 dashboard / event detail 查询逐步改为从新投影层读取

输出：

- 控制台可围绕新模型稳定运行
- 旧表不再承担主要展示责任

### 13.8 阶段 6：清退旧路径

目标：在新链路稳定后，逐步清退旧中心对象。

优先清退：

- `StrategyPlan` 作为唯一策略对象的角色
- `PaperTrade` 作为统一交易中心的角色
- `event_id -> broker_order` 的直连模型

保留为兼容或镜像的对象：

- `EventInstance`
- `BrokerSimulatorConfig`
- `BrokerSimulatorConnectionLog`
- `PaperTradeReplayPoint`（若已成功迁移可再择机并表）

### 13.9 迁移期间的新旧并行策略

为了避免一次性切换风险，建议迁移期间允许：

- 旧查询层继续读旧表或兼容投影
- 新运行时与新执行层写入新模型；旧接口通过兼容投影读取，不再要求回写 `PaperTrade`
- 通过 feature flag 控制：
  - 新策略定义是否生效
  - 新 runtime 是否主裁决
  - 新 execution layer 是否主路由
  - 新控制台是否读新投影

兼容投影需要定义“多意图聚合规则”，例如：

- 只暴露最高优先级主意图
- 或按 `final_decision` 聚合生成单事件旧视图

但兼容投影只承担旧接口展示职责，不参与新链路主语义。

### 13.10 回退策略

每个迁移阶段都必须有回退方案：

- 若新 runtime 异常：回退到旧 `strategy_service.py` 主裁决
- 若新 execution layer 异常：回退到旧 paper 生成路径
- 若 simulator adapter 异常：切回 paper-only 模式
- 若新 projection 查询异常：控制台切回旧 dashboard / event detail

### 13.11 本部分结论

一句话总结：

> 迁移不是“一次性重写”，而是先把策略定义、运行时、执行层、投影层逐层立起来，再逐步抽空旧 MVP 主路径。

## 14. 当前阶段结论

本轮设计已经从“在现有 MVP 策略链上补更多规则”转为“设计一个统一策略运行平台”。

一句话总结：

> 现有系统把策略当成事件解释结果；目标系统把策略当成可定义、可编译、可运行、可执行、可观测的核心产品对象。
