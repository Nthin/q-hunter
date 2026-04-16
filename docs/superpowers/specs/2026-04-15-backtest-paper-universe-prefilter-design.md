# 回测范围收紧与模拟盘全主板预筛设计

日期：2026-04-15

## 背景

当前系统的回测与模拟盘在“标的范围”和“候选池生成职责”上存在两个问题：

1. 回测仍保留较宽的 universe 入口语义，容易被当成“大范围筛股 + 多日回放”工具使用。
2. 模拟盘默认粗筛虽然当前仍限制候选池规模，但业务上希望覆盖沪深主板全量，工程上又不能直接把几千只股票全部带入盘中执行链路。

本次设计目标不是把系统升级成全市场实时扫描引擎，而是在当前单体架构和现有数据源条件下，重新划清：

- 回测负责什么。
- 模拟盘负责什么。
- 三个策略组的粗筛和执行前置预筛如何定义。
- 哪些过滤条件当前可以真正落地，哪些必须等数据质量治理补齐后再接入。
- 新增统计接口后，静态前端应该在哪里展示这些信息。

## 目标

### 业务目标

- 将回测收敛为“少量自选主板股票的快速验证工具”。
- 将模拟盘的业务口径放开为“沪深主板全量”。
- 通过日级候选池和组级预筛，避免盘中直接全量硬跑。
- 让三种主策略组的候选规模和风格差异可以被计算、展示和回看。

### 技术目标

- 保持第一阶段改动尽量集中在现有 API / service / 静态前端内。
- 不引入新的重型基础设施（如独立队列、Redis 集群、Kafka）。
- 把“配置里写了但系统并未稳定执行”的条件显式分层，避免伪能力。

## 非目标

- 不在本次设计中引入分布式调度或多 worker 编排。
- 不修改交易撮合语义、账户同步语义或订单桥接协议。
- 不承诺在第一阶段就让数据完整率等条件全部进入执行链路；`min_market_cap` 与 `exclude_new_listing_days_lt` 后续已以带降级语义的最小实现补入。
- 不把北向 / 龙虎榜 / 公告存在性直接纳入第一阶段硬门槛。

## 当前事实

### 1. 三个主策略组已在 ali 数据库中落库

当前线上启用的三组为：

- 均衡型主策略组（id=2）
  - `min_market_cap = 80`
  - `min_turnover_rate = 0.015`
  - `exclude_st = true`
  - `exclude_new_listing_days_lt = 90`
- 激进型主策略组（id=4）
  - `min_market_cap = 60`
  - `min_turnover_rate = 0.02`
  - `exclude_st = true`
  - `exclude_new_listing_days_lt = 90`
- 保守型主策略组（id=5）
  - `min_market_cap = 120`
  - `min_turnover_rate = 0.018`
  - `exclude_st = true`
  - `exclude_new_listing_days_lt = 180`

这些配置是本次设计的基线真值来源；`docs/refactoring/group_recommendations.md` 仅作为语义辅助说明。

### 2. 当前粗筛实现能力不等于配置能力

现有共享粗筛只稳定支撑：

- 主板过滤
- `exclude_st`
- 候选上限 limit

数据库中已存在但当前不应视为“第一阶段已稳定执行”的条件包括：

- `min_market_cap`
- `exclude_new_listing_days_lt`
- 最近 20 日关键字段缺失检查
- 最近 60 日数据完整率检查

### 3. 事件/资金类存在性数据当前不稳定

从代码与 ali 线上库验证结果看：

- 北向资金：无持久化落库，仅实时 API + 短熔断缓存
- 龙虎榜：无持久化落库，仅实时 API + 短熔断缓存
- 公告原始数据：实时拉取
- 只有公告事件评分会落到 `event_score_snapshots`
- `event_score_snapshots` 近 30 天仅 7 个活跃日，覆盖和新鲜度不足以作为稳定筛选依据

因此：

> 第一阶段不将“最近 5 日北向 / 龙虎榜 / 公告存在性”纳入 execution prefilter，也不作为稳定加权规则；后续统一纳入数据质量治理设计。

## 方案比较

### 方案 A：直接放开模拟盘到全主板并继续沿用现有盘中链路

优点：

- 改动最小。

缺点：

- 盘中候选会从数百只直接扩张到几千只。
- 当前系统缺少成熟的回压、分层缓存和稳定降级机制。
- 数据源稳定性不足时会直接放大运行风险。

### 方案 B：全主板作为业务 universe，盘中只消费日级候选池（采用）

优点：

- 同时满足“模拟盘覆盖沪深主板全量”和“盘中执行可控”。
- 候选池规模可统计、可缓存、可回看。
- 与业界常见 coarse -> execution candidate 分层模式一致。

缺点：

- 需要新增日级摘要与候选池快照概念。
- 需要把过滤能力按阶段分层，不能一次性假设全生效。

### 方案 C：全主板 + 分桶轮询盘中扫描

优点：

- 峰值压力更低。

缺点：

- 会引入扫描时效不一致。
- 策略语义更复杂，第一阶段维护成本高。

## 采用方案

采用 **方案 B：全主板作为业务 universe，盘中只消费日级候选池 + 当前持仓**。

## 目标口径定义

### 1. 回测

回测定位为“验证型回测”，限制如下：

- 仅允许沪深主板股票。
- 仅允许显式自选股票列表。
- 单次回测最多 5 只股票。
- 时间区间必须完全落在最近 3 个月内。
- 交易日数量最多 15 个交易日。

回测不再承担“大范围股票池扫描”职责。

### 2. 模拟盘

模拟盘的业务口径定义为：

- universe = 沪深主板全量
- execution candidate = 日级候选池
- runtime candidate = `当前持仓 ∪ execution candidate`，再经过必要的过载降级

这里必须区分：

- `base_coarse_count`：通用过滤后的基础池数量
- `execution_candidate_count`：某策略组当日真正进入执行评估的候选数
- `runtime_candidate_count`：盘中最终真正消费的数量

## 策略组预筛设计

### 1. 设计原则

- `selection_filters` 负责定义通用 universe 过滤。
- `execution_prefilter` 负责定义组级执行前置过滤。
- execution prefilter 只能承载“硬条件”和“低成本日级摘要”，不能偷跑正式策略评估。

### 2. 建议的配置分层

#### `selection_filters`

用于基础市场过滤，字段来源于策略组当前配置：

- `exclude_st`
- `min_market_cap`
- `exclude_new_listing_days_lt`

补充说明：`selection_filters.min_turnover_rate` 虽然存在于策略组配置中，但当前并未实现为 `selection_filters` 硬过滤；现阶段只能作为配置保留项，不能视为已稳定支撑 `base_coarse_count` 的执行条件。

其中第一阶段仅将“已具备稳定数据来源”的字段视为可执行；其余字段暂按“配置保留项”处理。

#### `execution_prefilter`

新增组级执行前置过滤语义，用于承载：

- 最近 10 日平均换手率
- 最近 10 日平均成交额
- 连续性要求（如保守组 10 日中至少 8 日达标）
- 数据质量状态（后续阶段）

### 3. 三组建议口径

#### 激进型主策略组

建议：

- 维持 `min_market_cap = 60` 为配置基线；当前实现已可在字段契约 ready 时按动态派生市值执行，但覆盖率不足时单票缺失会跳过比较，因此仍需继续补强股本覆盖率与审计能力。
- 将 `min_turnover_rate` 设计建议从数据库当前值 `0.02` 放宽为 `0.018`，作为后续参数调整建议；该字段当前尚未接入 `selection_filters` 硬过滤，现阶段实际运行的换手率筛选仍以 `execution_prefilter` 内置阈值为准。
- execution prefilter 侧偏宽：
  - 最近 10 日平均换手率达标
  - 最近 10 日平均成交额达标
  - 不引入强连续性约束

#### 均衡型主策略组

保持当前配置基线：

- `min_market_cap = 80`
- `min_turnover_rate = 0.015`
- `exclude_new_listing_days_lt = 90`

execution prefilter 侧强调：

- 最近 10 日平均换手率 / 成交额达标
- 候选数量控制在中等规模

#### 保守型主策略组

保持当前配置基线：

- `min_market_cap = 120`
- `min_turnover_rate = 0.018`
- `exclude_new_listing_days_lt = 180`

execution prefilter 侧额外加入：

- 最近 10 个交易日中至少 8 天换手率达标
- 后续阶段接入 60 日数据完整率约束

### 4. 数量关系目标

在相同交易日与相同主板 universe 下，目标关系为：

- `aggressive_execution_candidate_count > balanced_execution_candidate_count > conservative_execution_candidate_count`

第一阶段先保证“可计算、可展示”，不承诺给出固定静态数量。

## 数据源可行性分层

### 第一阶段：当前可执行条件

第一阶段仅允许以下条件进入稳定执行链路：

- 沪深主板过滤
- `exclude_st`
- 最近 10 日平均换手率
- 最近 10 日平均成交额

这些条件应基于日线摘要统一计算，不应在盘中逐票现场重算。

### 第二阶段：补齐静态维度

在补齐可靠数据来源后，再让下列字段真正参与筛选：

- `min_market_cap`
- `exclude_new_listing_days_lt`

第二阶段完成后，三组 `base_coarse_count` 才具备完整业务意义。

### 第三阶段：补齐数据质量治理

后续再统一接入：

- 最近 20 日关键字段全缺失检查
- 最近 60 日日线 / 分钟线完整率检查
- 北向 / 龙虎榜 / 公告 / 事件评分的可用性、新鲜度和覆盖度治理

## 后端设计

### 1. 回测接口与服务约束

保留现有 `BacktestCreatePayload.universe` 结构，但收紧语义：

- 仅接受 `scope = "custom"`
- `boards` 必须为空
- `stocks` 必须为 1~5 只 6 位股票代码

校验分两层：

#### schema 层

- 股票代码格式
- 去重后最多 5 只
- `start_date <= end_date`

#### service 层

- 股票必须属于沪深主板
- 时间区间必须完全落在最近 3 个月内
- 交易日数量不得超过 15

错误返回应收敛为明确的 4xx 业务错误，而不是泛化为 500。

### 2. 日级基础摘要

新增日级基础摘要概念，用于承载：

- 股票代码、名称、板块
- ST 状态
- 最近 10 日平均换手率
- 最近 10 日平均成交额
- 后续可扩展市值、上市日期、数据质量指标

该摘要由日级任务统一生成，不在盘中执行链路现场计算。

### 3. 组级候选池

新增组级候选池计算概念：

- 输入：日级基础摘要 + 策略组配置
- 输出：
  - `base_coarse_count`
  - `execution_candidate_count`
  - `candidate_symbols`
  - 剪枝原因统计

盘中执行只消费：

- 当前持仓
- 当日 `candidate_symbols`

### 4. 过载降级

为避免候选池规模失控，需定义轻量降级策略：

- 正常：消费全部 `current_positions ∪ candidate_symbols`
- 轻度过载：保留当前持仓和高优先级候选，其余延后
- 中度过载：延长缓存 TTL / 降低低优先级刷新频率
- 重度过载：仅保证持仓和高优先级候选

## API 设计

建议新增或扩展以下接口：

### 1. 基础市场池快照

`GET /market-universe/base-snapshot?trade_date=YYYY-MM-DD`

返回：

- `trade_date`
- `main_board_total`
- `non_st_total`
- `base_coarse_count`
- 各过滤步骤统计

### 2. 单组候选池预览

`GET /strategy-groups/{group_id}/execution-candidates/preview?trade_date=YYYY-MM-DD`

返回：

- `group_id`
- `group_name`
- `selection_filters`
- `execution_prefilter`
- `base_coarse_count`
- `execution_candidate_count`
- `candidate_symbols`（可分页）
- `pruning_reason_breakdown`
- `enforcement_status`

### 3. 三组对比摘要

`GET /strategy-groups/candidate-summary?trade_date=YYYY-MM-DD&group_ids=2,4,5`

返回每组：

- `group_id`
- `group_name`
- `base_coarse_count`
- `execution_candidate_count`
- `runtime_candidate_count`
- `degraded`

## 前端集成设计

当前前端在本仓库内，以 `app/static/index.html` + `app/static/app.js` 为主的静态 SPA 形式存在，因此本次设计必须同步包含前端落位。

### 第一阶段前端落位

#### 1. 回测创建面板

新增回测限制提示与前端预校验：

- 最多 5 只主板股票
- 最近 3 个月内
- 最多 15 个交易日

#### 2. 策略组页

新增三组 candidate summary 对比卡片 / 表格，展示：

- 策略组名
- `base_coarse_count`
- `execution_candidate_count`
- `runtime_candidate_count`
- 最近更新时间
- 当前哪些过滤条件已执行 / 未执行

#### 3. 模拟交易页

在会话详情或运行态区域展示：

- 当前持仓数
- `execution_candidate_count`
- `runtime_candidate_count`
- 是否触发降级

### 第二阶段前端增强

- 单组候选预览详情
- 剪枝原因分布
- 最近 N 日候选规模趋势

## 实施阶段建议

### 阶段 A：先落能力骨架

1. 回测限制校验
2. 日级基础摘要
3. 组级候选池快照
4. 候选池统计接口
5. 静态前端三处基本展示

### 阶段 B：补齐静态维度

1. 上市日期 / 上市天数
2. 市值口径
3. 让配置中的 `min_market_cap`、`exclude_new_listing_days_lt` 真正生效

### 阶段 C：补齐数据质量治理

1. 20 日关键字段缺失
2. 60 日数据完整率
3. 事件 / 资金类数据源可用性治理

## 关键原则

本次设计必须遵守以下原则：

> 过滤条件只有在当前系统具备稳定、低成本、可缓存的数据来源时，才进入执行链路；否则只能作为配置保留项或后续阶段目标，不能假定已被实际执行。

## 验证要求

本次仅设计，不进入实现。后续实施时至少验证：

1. 回测是否严格收口为 1~5 只主板股票与 15 个交易日内。
2. 模拟盘盘中是否只消费候选池 + 当前持仓，而非现场全量扫描。
3. 三组 candidate summary 是否可查询、可展示、可回看。
4. 前端是否明确展示“哪些过滤项已执行，哪些尚未执行”。
5. 北向 / 龙虎榜 / 公告相关存在性信号未被误接入第一阶段 execution prefilter。

## 实施说明

- 本文档作为 brainstorming 阶段的设计产物。
- 按当前仓库操作约束，本次先写文档，不创建 git commit；如需提交再由你明确指令触发。
