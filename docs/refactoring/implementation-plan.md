# Strategy Group Refactoring Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将当前项目重构为“内置策略库 + 策略组组合 + 历史回测 + 模拟交易追踪”的精简系统，并清理与目标无关的旧能力。

**Architecture:** 采用一次性大重写方案：保留仓库与 `gmtrade_bridge` 外部边界，重建 `app/` 内的领域模型、数据提供层、策略组服务、回测服务和模拟交易服务。策略采用内置注册表，avoid 作为硬过滤器，hunt 作为加权评分器；历史评估按需查询外部数据源，不做全量本地行情同步。

**Tech Stack:** FastAPI、SQLAlchemy 2.0、SQLite、pandas、numpy、AkShare、APScheduler、LLM API、gmtrade_bridge HTTP 接口

---

## 1. 计划前提

### 1.1 已锁定前提

- 旧实现不做兼容，不做“继续优化”
- 初期不支持新建策略，只支持组合内置策略
- 策略分为 `hunt`（收益策略）与 `avoid`（风险过滤器）
- 策略组与策略是多对多关系
- 回测使用历史行情 + 清洗后的历史事件进行评估
- 模拟交易继续使用 `gmtrade_bridge`，但本阶段不重构该模块
- 不再围绕“实时数据常驻同步/缓存”设计系统

### 1.2 本次实现的推荐落地策略

推荐采用：

1. **全量注册 17 个内置策略**，统一建立元数据与运行契约
2. **当前固定启用 5 个策略**，仅保留运行时能力已闭环的策略进入正式执行
3. 其余 12 个策略统一标记为 `experimental`，待分钟线/事件/北向/龙虎榜/L2 等链路补齐后再转正

固定清单如下：

- **enabled（5）**：`opening_auction_continuation`、`hidden_accumulation`、`false_breakout_trap`、`crowded_momentum_terminal`、`machine_oscillation_harvest`
- **experimental（12）**：`tail_execution_continuation`、`index_rebalance`、`announcement_event`、`northbound_flow`、`dragon_tiger`、`high_distribution_divergence`、`regulatory_risk_suppression`、`impact_sweep_recovery`、`liquidity_crash_recovery`、`intraday_execution_follow`、`sector_leader_diffusion`、`liquidity_toxicity_alert`

这样既满足“前期覆盖文档策略”的目标，又不会因为数据源不稳定导致第一阶段交付失控。

---

## 2. 推荐实施路径

### 路径选择

本次重构有两种现实可选路径：

| 路径 | 说明 | 优点 | 缺点 |
|------|------|------|------|
| **A. 大重写切换（推荐）** | 直接重建 `app/` 主体，旧模块列入删除清单 | 结构干净，不背历史包袱，贴合你的要求 | 一次性变更大 |
| B. 新旧并行过渡 | 在旧系统旁新建 `app_v3/` 再切换 | 风险看似更低 | 会长期保留双系统，与你的目标冲突 |

**推荐采用 A：大重写切换。**

原因：

- 你的目标不是“修复偏差”，而是“彻底换故事线”
- 旧系统存在明显过度建模，不值得为兼容付出额外复杂度
- 当前唯一值得保留的边界已经被明确为 `gmtrade_bridge`

---

## 3. 里程碑规划

### 里程碑 M1：范围冻结与旧系统裁剪

**目标**：把新系统边界、删除清单、启用矩阵和运行契约写死，避免实现阶段回头改模型。

**完成标志**：

- `docs/refactoring/architecture.md` 补齐运行契约、动作契约、数据清单、bridge 边界、Delete List、Enable Matrix
- 实施计划与任务拆分文档完成
- 固定 Phase 1 `12 enabled + 5 experimental` 清单

### 里程碑 M2：新基础骨架可启动

**目标**：建立新的 `app/` 结构和最小可运行主干。

**包含内容**：

- 新的 `app/main.py`
- 精简版 `app/core/config.py`
- 新的 `app/db/models.py`
- 新的 `app/api/router.py`
- 旧 API/服务/模型的删除或失效化处理

**完成标志**：

- FastAPI 启动入口切换到新架构
- 数据库只保留新模型骨架
- 旧策略编译、执行编排、人工审核相关代码不再作为启动路径的一部分

### 里程碑 M3：数据层与因子层闭环

**目标**：能从外部数据源获取最小可用输入，并计算策略共享因子。

**包含内容**：

- Provider 抽象接口
- AkShare provider（历史日线/分钟线/北向/龙虎榜/公告/板块热度基础数据）
- Event provider（公告/新闻抓取 + LLM 分析 + 评分冻结）
- iTick provider 占位接口
- price_volume / order_flow / technical / momentum / event 因子

**完成标志**：

- 对单只股票、单日或单区间的数据可拉取并结构化
- 因子引擎能输出标准化因子字典
- 输入清单与查询清单可以被记录

### 里程碑 M4：策略注册与信号聚合闭环

**目标**：能对内置策略做统一枚举、统一评估、统一聚合。

**包含内容**：

- `StrategyMeta` / `StrategyContext` / `StrategySignal`
- Strategy registry
- avoid / hunt 统一接口
- signal aggregator
- 动作契约与优先级落地
- Phase 1 策略实现 + experimental 策略占位

**完成标志**：

- API 能返回完整内置策略目录
- 策略组能引用启用策略
- 给定一组市场输入，可以得到标准化交易动作集合

### 里程碑 M5：回测闭环

**目标**：围绕策略组完成按需查询、调度点驱动的 bar-by-bar 回放、收益统计。

**包含内容**：

- `StrategyGroupService`
- `BacktestService`
- `backtest_run` 持久化 `group_snapshot`、`strategy_fingerprints`、`provider_manifest`、`action_policy_snapshot`、`input_manifest`
- backtest run / trade / daily snapshot 持久化
- decision snapshot / query record / event score snapshot 持久化
- 组合收益、最大回撤、胜率、收益归因等统计
- 回测 API

**完成标志**：

- 可创建策略组
- 可针对日期区间发起**调度点驱动的 bar-by-bar 回测**
- 可查询回测摘要与交易明细
- 可解释某次回测到底使用了哪些输入、哪些降级路径、哪些策略触发/阻断了动作

### 里程碑 M6：模拟交易闭环

**目标**：策略组可以按交易日节奏运行，并通过 `gmtrade_bridge` 做模拟交易。

**包含内容**：

- `PaperTradingService`
- `paper_trading_session` 持久化 `group_snapshot`、`strategy_fingerprints`、`provider_manifest`、`action_policy_snapshot`、`input_manifest`
- paper session / trade / position / daily snapshot 持久化
- APScheduler 定时执行
- `gmtrade_bridge` 下单与账户同步接口适配
- 本地 tracking projection 与 bridge 事实源对齐
- 模拟交易 API

**完成标志**：

- 可启动/暂停/停止模拟交易会话
- 定时任务可按策略组配置执行扫描
- 下单结果与账户状态能从 bridge 回填
- 可以持续查看模拟交易收益走势

### 里程碑 M7：旧系统彻底退场

**目标**：完成从“旧系统残留”到“新系统唯一主干”的切换。

**包含内容**：

- 删除旧路由和旧服务文件
- 清理不再使用的 schema 和配置项
- 精简 README / MEMORY 记录（仅在需要时）
- 保证仓库中不存在第二套并行启动路径

**完成标志**：

- `app/` 内仅保留新系统主干
- 旧系统特有概念（编译器、人工审核、编排运行态）不再出现

---

## 4. 实施顺序

### Step 1：先删边界，再写骨架

不要先在旧服务上打补丁；应先切断旧系统主路径，再建立新骨架。

### Step 2：先契约，后实现

实现顺序固定为：

1. Provider contract
2. Factor contract
3. Strategy contract
4. Signal / Action contract
5. Runtime contract
6. Service orchestration
7. API exposure

### Step 3：先闭环，再补高依赖策略

优先完成：

- 可运行策略组
- 可解释回测
- 可追踪模拟交易

再推进：

- 逐笔/L2 高依赖策略
- 板块扩散类策略
- 更复杂的事件联动策略

### Step 4：先粗筛，再细查

为了兼顾“主板全市场扫描”和“按需外部查询”，Phase 1 固定采用：

1. 先用低成本数据做候选池粗筛
2. 再对候选池拉分钟线/事件/北向等细粒度数据
3. 粗筛 contract 必须包含板块/行业基础数据，覆盖已启用的 `crowded_momentum_terminal`
4. 单次调度候选池上限固定为 `300`

粗筛 contract 同时必须覆盖以下入池路径：

- 量价分钟类：开盘/尾盘/震荡信号预筛
- 日线结构类：假突破、高位派发、隐性吸筹、拥挤动量预筛
- 事件类：公告/监管/龙虎榜/指数调整直接入池
- 资金类：北向资金相关标的或 ETF/成分映射入池

---

## 5. 关键设计约束

### 5.1 数据约束

- 历史行情不做全量入库
- 每次回测必须保留 query manifest
- 事件类评分必须 run 内冻结

### 5.2 交易约束

- A 股 `T+1`
- 涨跌停影响成交可得性
- 同一标的不允许无冷却期重复开仓

### 5.3 账务约束

- 回测：本系统自己维护完整回测账本
- 模拟交易：`gmtrade_bridge` 是账户事实源，本地只保存 tracking projection

### 5.4 范围约束

- 不实现用户自定义策略
- Phase 1 不开放策略级参数覆盖
- 不实现实盘交易
- 不在本阶段重构 `gmtrade_bridge`
- 不保留旧系统兼容层

---

## 6. 风险与决策点

### 风险点 R1：experimental 策略转正条件

本计划已经冻结 `12 enabled + 5 experimental`，后续若要把 experimental 提前转正，视为范围变更，而不是实施阶段的自由扩展。

### 决策点 D2：LLM 事件分析供应商

需要在实施前锁定：

- OpenAI API
- 本地模型
- 或两者兼容的 provider 接口

### 决策点 D3：iTick 是否在 Phase 1 真接入

推荐：

- Phase 1 保留 provider 接口与 experimental 策略占位
- 不把 iTick 真接入作为闭环交付前置条件

### 风险点 R2：bridge 实际接口与文档契约偏离

文档侧已经冻结桥接契约；实施风险只剩“现有 `gmtrade_bridge` 实际接口是否与该契约一致”。如果不一致，应优先在适配层吸收，而不是反向放宽文档基线。

---

## 7. 完成定义（Definition of Done）

当以下条件同时成立时，本次重构可视为完成：

- 新系统目录结构已切换完成
- 策略组可创建、编辑、启停
- 至少一批启用策略可用于回测与模拟交易
- 回测结果包含收益摘要、交易明细、输入清单、查询记录、决策快照
- 模拟交易通过 `gmtrade_bridge` 下单并追踪收益
- 旧策略编译/编排/人工审核/旧实时同步路径已移除
- 仓库中不存在新的历史包袱或双系统并行入口
