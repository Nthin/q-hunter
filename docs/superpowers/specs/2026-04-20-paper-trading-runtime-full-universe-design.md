# 模拟交易运行时取消 300 截断设计

日期：2026-04-20

## 背景

当前模拟交易运行时复用了共享粗筛逻辑中的默认 `DEFAULT_COARSE_CANDIDATE_LIMIT = 300`。这会导致：

1. 模拟交易页面展示的“有效基础标的”为沪深主板全量口径，但真实运行时只先取前 300 只粗筛候选。
2. 即使 execution prefilter 在全量主板基础池下还能筛出更多执行候选，运行时也会因为 300 截断提前丢失一部分标的。
3. 当前实现与既有文档目标不一致。文档明确要求模拟交易业务 universe 为沪深主板全量，盘中执行只消费 `execution candidates ∪ 当前持仓`，必要时再走过载降级。

## 目标

1. 取消模拟交易真实运行时的 300 粗筛截断。
2. 让模拟交易 `session.input_manifest`、`candidate-summary`、`preview` 与运行时全量口径保持一致。
3. 保持回测现有限制不变，不扩大回测候选池。

## 非目标

1. 不改回测 universe 校验与回测窗口约束。
2. 不新增新的容量控制开关。
3. 不在本次实现中过载降级三档的完整重构，只修正运行时错误继承的 300 截断。

## 问题定义

### 1. 文档口径

文档目标口径是：

- 模拟交易业务 universe = 沪深主板全量
- execution candidates = 在全量主板基础池上执行组级预筛后的结果
- runtime candidates = `execution candidates ∪ 当前持仓`

### 2. 当前代码偏差

当前 `paper_trading_service` 在 `_get_coarse_candidates()` 中调用 `filter_coarse_candidates(..., default_limit=_DEFAULT_COARSE_CANDIDATE_LIMIT)`，仍然继承默认 300 截断。

因此模拟交易真实执行链路不是“主板全量 → execution_prefilter”，而是“主板全量 → 截前 300 → execution_prefilter”。

## 方案比较

### 方案 A：只移除模拟交易运行时的 300 截断（采用）

- 模拟交易运行时在调用 `filter_coarse_candidates()` 时显式使用更大的 limit，覆盖默认 300。
- `session.input_manifest`、快照表、`candidate-summary`、`preview` 都自然跟随运行时新口径。
- 回测逻辑与回测服务常量保持不变。

优点：

- 改动最小
- 风险集中在模拟交易链路
- 与文档目标口径一致

缺点：

- 共享 helper 的默认语义仍然是 300，长期语义不够彻底

### 方案 B：把共享默认 limit 改为不限量，再让回测显式传 300

优点：

- 共享 helper 语义更清晰

缺点：

- 波及面更大
- 需要逐一检查所有调用点

### 方案 C：保留 300，但改为按流动性排序后截断

优点：

- 性能成本低

缺点：

- 仍然违背文档目标
- 只是改善截断，不是修正错误口径

## 采用方案

采用 **方案 A：只移除模拟交易运行时的 300 截断**。

## 设计细节

### 1. 模拟交易运行时

`paper_trading_service._get_coarse_candidates()` 改为：

- 保持沪深主板 / 非 ST / 上市天数 / min_market_cap 等 selection filters 解析逻辑不变
- 但在调用 `filter_coarse_candidates()` 时，不再使用默认 300，而是显式传入足够大的上限，使其覆盖当前主板基础池全量

结果：

- `base_candidates` 代表运行时主板全量基础池
- `execution_candidates` 代表在该全量基础池上执行 Phase A prefilter 的结果

### 2. manifest / 快照 / 摘要 / preview

因为这些值均源于运行时候选池，所以不需要额外单独设计新口径，只需要跟随运行时新 `base_candidates`：

- `session.input_manifest.base_coarse_count`
- `session.input_manifest.execution_candidate_count`
- `session.input_manifest.runtime_candidate_count`
- `strategy_group_candidate_snapshot`
- `candidate-summary`
- `execution-candidates/preview`

都会自动切换到“主板全量基础池”语义。

### 3. 回测保持不变

回测仍保留当前 300 限制或自定义股票小范围执行，不在本次改动范围内。

## 数据与性能影响

1. `base_coarse_count` 会从 300 恢复为主板全量基础池规模。
2. `execution_candidate_count` 会大于或等于当前实现；差值取决于此前被 300 截掉但本应通过 execution prefilter 的股票数。
3. `runtime_candidate_count` 也会相应放大。
4. 运行时会对更多 symbol 执行 `daily_bars` 聚合查询，性能成本会上升，但这符合文档目标；后续若需要容量保护，应走独立的 overload downgrade，而不是继续复用粗筛阶段固定截断。

## 验证标准

1. 模拟交易 active session 的 `base_coarse_count` 不再固定为 300，而应接近沪深主板有效基础池全量。
2. 当全量基础池下可通过 execution prefilter 的股票数大于 300 截断口径时，`execution_candidate_count` 应相应增加。
3. `candidate-summary`、`preview`、`session.input_manifest` 三者口径一致。
4. 回测相关测试与回测限制不变。

## 风险与控制

1. **性能上升**：运行时 `daily_bars` 查询范围扩大。先以现网验证为准；若出现明显性能瓶颈，再单独设计 overload downgrade。
2. **页面数字突然变大**：这是口径纠偏，不是异常，需要接受其变化。
3. **与旧快照数据混用**：部署后新的 daily/intraday 执行会覆盖快照；短时间内旧 inactive group 仍可能保留旧口径，属于可接受过渡状态。

## 结论

本次修复应把模拟交易运行时从“主板全量后先截 300”改回“主板全量后直接做 execution prefilter”。这样才能与文档定义的模拟交易候选池语义一致，并消除当前运行池异常偏小的问题。
