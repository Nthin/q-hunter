# 模拟交易候选池摘要对齐与快照化设计

日期：2026-04-20

## 背景

当前模拟交易页的“运行池概览”存在两个结构性问题：

1. 页面进入时会调用候选池摘要接口，而该接口会现场重算候选池，导致加载明显变慢。
2. 页面展示数值、候选预览接口与真实模拟交易运行时并非同一权威来源，容易出现摘要、预览、实际运行态三者不一致。

这与既有设计文档中“日级候选池前移计算、盘中只消费 execution candidates ∪ 当前持仓、页面只读快照”的目标不一致。

## 目标

1. 让页面与接口查到的候选池数值与后端真实运行时口径一致。
2. 让模拟交易页查询候选池摘要时不再触发实时重算，显著降低等待时间。
3. 保持回测逻辑不变，仅修正模拟交易候选池摘要、预览与快照链路。

## 非目标

1. 不改回测执行逻辑与回测约束。
2. 不引入新的重型基础设施。
3. 不在本次设计中重写整个调度体系，只补齐候选池快照与读取链路。

## 问题定义

### 1. 当前权威数据源混乱

- `session.input_manifest` 已在 daily execute / intraday execute 中写入 `base_coarse_count`、`execution_candidate_count`、`runtime_candidate_count`，但模拟交易页列表接口不直接暴露该快照。
- `candidate-summary` 接口会现场重算候选池，再对 active session 做部分 manifest 覆盖，导致数值语义混合。
- `preview` 接口走实时计算，展示的是请求时刻的 execution candidates，而不是当日已生成的候选池快照。

### 2. 页面慢的根因

模拟交易页加载时并发请求候选池摘要接口；该接口每次都执行：

- 股票列表加载
- selection filters 解析
- coarse candidates 计算
- execution prefilter 计算

因此页面是在“读摘要”时触发了“算候选池”。

## 设计原则

1. **运行中策略组以会话运行态为权威事实源。**
2. **非运行中策略组以日级候选快照为权威事实源。**
3. **页面与摘要接口只读快照，不做候选池实时计算。**
4. **preview 与 summary 必须建立在同一份候选快照之上。**
5. **盘中只更新 runtime 层，不重算 base / execution 层。**

## 方案比较

### 方案 A：摘要接口改成只读权威快照（采用）

- active session：直接读 `paper_trading_session.input_manifest`
- inactive / 未运行组：读日级候选快照
- preview：读同一份日级候选快照中的 `candidate_symbols`

优点：

- 页面数值与真实运行时一致
- 页面不再触发实时重算
- summary / preview / runtime 语义清晰

缺点：

- 需要补一个轻量的日级候选快照落盘层

### 方案 B：保留现有实时计算，增加缓存

优点：

- 改动小

缺点：

- 缓存的是重算结果，不是运行时权威值
- 仍然存在口径漂移风险
- preview 与 summary 仍可能语义不一致

### 方案 C：前端改读更多接口，后端不动

优点：

- 前端可短期缓解展示问题

缺点：

- 根因仍在后端
- 慢接口仍存在
- 难以保证统一口径

## 采用方案

采用 **方案 A：将候选池摘要与预览改为只读权威快照**。

## 数据模型设计

新增一张轻量日级候选快照表，用于存放非运行中策略组或跨页面查看时所需的候选池结果。

建议字段：

- `group_id`
- `trade_date`
- `base_coarse_count`
- `execution_candidate_count`
- `runtime_candidate_count`
- `held_symbol_count`
- `execution_prefilter_status`
- `selection_filter_status`
- `market_cap_coverage_summary`
- `field_contract_summary`
- `contract_violation_count`
- `contract_violation_audit_summary`
- `contract_violation_audit_matrix`
- `selection_filter_notes`
- `field_contracts`
- `candidate_symbols`
- `held_symbols`
- `created_at`
- `updated_at`

约束：

- `(group_id, trade_date)` 唯一
- `candidate_symbols` 存 execution candidates，不存 runtime union 后的结果

## 数据流设计

### 1. daily execute

daily execute 仍是候选池生成主入口，但需要在完成当前候选池计算后，同时做两件事：

1. 写入 `session.input_manifest`，作为 active session 权威运行态快照。
2. upsert 当日 `strategy_group_candidate_snapshot`，作为摘要/预览的只读快照来源。

其中：

- `base_coarse_count` = 通用过滤后的基础池数量
- `execution_candidate_count` = execution prefilter 后候选数量
- `runtime_candidate_count` = `execution candidates ∪ 当前持仓`

### 2. intraday execute

盘中执行不再重算 base / execution 层，只做：

- 更新当前持仓
- 重新计算 `runtime_candidate_count = execution candidates ∪ 当前持仓`
- 回写 active session 的 `input_manifest`

若需要同步日级快照中的 runtime 数值，也仅更新 runtime 相关字段，不重算 candidate list。

### 3. candidate-summary

按组返回摘要时：

- 若组存在 active session：
  - 计数字段优先读取该 session 的 `input_manifest`
  - 描述该组“当前真实运行态”
- 若组不存在 active session：
  - 读取最近交易日的 `strategy_group_candidate_snapshot`
  - 描述该组最近一次已生成候选池的日级状态

该接口不再触发实时候选池计算。

### 4. preview

preview 统一读取日级候选快照中的 `candidate_symbols` 与相关统计字段，不再实时重算。

若当日快照不存在，则返回明确的“快照尚未生成”状态，而不是隐式现场计算。

## API 语义调整

### `GET /strategy-groups/candidate-summary`

语义调整为：

> 返回各策略组当前可读的候选池权威摘要；运行中组优先返回 active session 运行态，未运行组返回最近日级快照。

### `GET /strategy-groups/{group_id}/execution-candidates/preview`

语义调整为：

> 返回指定策略组最近可用日级候选快照中的 execution candidates 预览，不做现场重算。

可增加状态字段：

- `snapshot_trade_date`
- `snapshot_status`：`ready` / `missing`

## 前端行为调整

模拟交易页保持原有三个请求结构，但候选池摘要接口改为快照型接口后：

1. 页面进入时不再等待现场重算候选池。
2. 运行中组卡片显示 active session 对应的权威计数。
3. 若某未运行组缺少快照，则显示“候选快照未生成”，而不是卡住等待。

前端不承担口径修正逻辑，只消费后端已统一的语义。

## 错误与降级语义

1. active session 存在但 manifest 缺少候选池字段：返回 `snapshot_status=missing_runtime_manifest`。
2. inactive group 缺少当日候选快照：返回最近可用交易日快照；若仍不存在，则返回 `snapshot_status=missing`。
3. 不允许为兜底展示而在接口内触发候选池现场重算。

## 验证标准

1. 模拟交易页中运行中策略组显示的 `base / execution / runtime` 与 active session `input_manifest` 完全一致。
2. `candidate-summary` 查询不再执行股票列表加载后的候选池重算链路。
3. `preview` 返回的 execution candidates 来自快照，和 summary 属于同一数据批次。
4. 页面首次进入等待时间显著下降，且不再因候选池重算而阻塞。
5. 回测逻辑与回测接口行为不变。

## 风险与控制

1. **旧 active session 无 manifest 字段**：需要兼容缺字段情况，只标记缺失，不现场重算。
2. **快照未生成的首日空窗**：需要明确 fallback 规则（最近可用交易日或 missing 状态）。
3. **runtime 随盘中持仓变化而变化**：active session 优先读 manifest，因此不会受日级快照静态值影响。

## 实施顺序

1. 新增日级候选快照存储模型与初始化逻辑。
2. 在 daily execute 完成后落盘候选快照。
3. 在 intraday execute 中只更新 runtime 层快照字段。
4. 重写 `candidate-summary` / `preview` 为快照读取模式。
5. 前端保持现有调用方式，只验证加载速度和口径一致性。

## 结论

本次修复的关键不是继续优化实时计算，而是把候选池摘要、预览与真实运行态统一到“会话快照 + 日级候选快照”两层权威数据源上。这样才能同时解决“数值不一致”和“页面请求慢”两个问题。
