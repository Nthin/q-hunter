# 系统重构任务拆分

> 本文档把 `docs/refactoring/architecture.md` 与 `docs/refactoring/implementation-plan.md` 拆成可执行任务。任务按依赖顺序排列，默认遵循“大重写、不兼容旧系统”的原则。

---

## 1. 任务总览

| 任务 | 名称 | 目标 | 依赖 |
|------|------|------|------|
| T1 | 固化边界与删除清单 | 锁定运行契约、删除范围、启用矩阵 | 无 |
| T2 | 重建应用骨架与基础模型 | 建立新的 `app/` 主干 | T1 |
| T3 | 建立数据提供层 | 打通 AkShare / Event / iTick provider 契约 | T2 |
| T4 | 建立因子引擎 | 提供可复用因子计算能力 | T3 |
| T5 | 建立策略框架与注册表 | 实现统一策略接口与 17 个内置策略元信息 | T4 |
| T6 | 落地 Phase 1 策略实现 | 完成首批 enabled 策略与 experimental 占位 | T5 |
| T7 | 实现策略组与信号聚合 | 完成策略组 CRUD 和动作聚合 | T5, T6 |
| T8 | 实现回测闭环 | 完成 run / trade / snapshot / metrics / API | T3, T4, T7 |
| T9 | 实现模拟交易闭环 | 完成 session / 调度 / bridge 对接 / API | T3, T4, T7 |
| T10 | 切换与清理 | 删除旧路径，确保只剩新系统主干 | T8, T9 |

---

## 2. 详细任务

### T1：固化边界与删除清单

**目标**

- 把重构边界写死，避免边做边改模型
- 输出统一的删除清单、启用矩阵、运行契约、动作契约

**主要文件**

- 修改：`docs/refactoring/architecture.md`
- 修改：`docs/refactoring/implementation-plan.md`
- 修改：`docs/refactoring/task-breakdown.md`

**实施要点**

- 固化 `StrategyGroup Runtime Contract`
- 固化 `Action Contract`
- 固化 `Run Input Manifest / Query Manifest`
- 固化 `gmtrade_bridge` 事实源边界
- 固化 `Delete List` 与 `Phase 1 Enable Matrix`

**验收标准**

- 文档中不存在“以后再决定”的核心运行字段
- 删除清单与保留清单清晰且互不冲突
- Phase 1 的 enabled / experimental 策略状态明确

---

### T2：重建应用骨架与基础模型

**目标**

- 把当前 `app/` 主干切换为新架构
- 去掉旧系统核心概念（编译器、编排、人工审核）

**主要文件**

- 修改：`app/main.py`
- 修改：`app/core/config.py`
- 修改：`app/db/models.py`
- 新建：`app/core/dependencies.py`
- 新建：`app/db/engine.py`
- 新建：`app/api/router.py`
- 新建：`app/schemas/strategy.py`
- 新建：`app/schemas/backtest.py`
- 新建：`app/schemas/paper_trading.py`

**待删除文件（第一批）**

- `app/api/event_sources.py`
- `app/api/events.py`
- `app/api/execution.py`
- `app/api/orchestration.py`
- `app/api/realtime.py`
- `app/api/historical_eval.py`
- `app/api/signals.py`
- `app/api/dashboard.py`
- `app/api/mvp.py`
- `app/api/simulator.py`

**实施要点**

- 定义新数据库表：`strategy_group`、`strategy_group_member`、`backtest_run`、`backtest_trade`、`backtest_daily_snapshot`、`paper_trading_session`、`paper_trade`、`paper_position`、`paper_daily_snapshot`
- 增加审计表/对象：`decision_snapshot`、`run_query_record`、`event_score_snapshot`
- 新配置只保留新系统所需项：数据库、AkShare、事件 provider、LLM provider、scheduler、gmtrade_bridge endpoint
- `main.py` 仅挂载新 API 路由和新数据库初始化逻辑

**验收标准**

- 新主干具备单一入口
- 旧 API 不再被应用启动路径引用
- 数据模型与文档约定一致

---

### T3：建立数据提供层

**目标**

- 统一数据访问入口，隔离 AkShare / iTick / 事件抓取实现细节

**主要文件**

- 新建：`app/services/data/provider_base.py`
- 新建：`app/services/data/akshare_provider.py`
- 新建：`app/services/data/itick_provider.py`
- 新建：`app/services/data/event_provider.py`

**参考文件**

- `docs/q_hunter/*.md`
- `docs/akshare_data_source_guide.md`
- 旧：`app/services/akshare_market_data_provider.py`
- 旧：`app/services/historical_market_data_service.py`
- 旧：`app/services/realtime_market_data_service.py`
- 旧：`app/services/event_service.py`

**实施要点**

- 定义统一接口：行情、分钟线、北向资金、龙虎榜、公告/新闻、交易日历、板块/行业基础数据
- `akshare_provider.py` 负责 Phase 1 主数据链路
- `event_provider.py` 负责文本抓取、LLM 评分、评分冻结与 query manifest
- `itick_provider.py` Phase 1 至少提供接口和空实现/占位实现，不强制真接入
- 固定采用“粗筛候选池 → 细查明细数据”的两段式查询
- 固定候选池粗筛 contract：量价分钟类、日线结构类、事件类、资金类各自都有明确入池路径

**验收标准**

- 上层服务不直接依赖 AkShare 具体函数签名
- provider 能返回统一结构的市场/事件数据对象
- 数据查询失败与降级路径有统一返回结构
- 已启用策略依赖的数据面全部被 provider contract 覆盖

---

### T4：建立因子引擎

**目标**

- 把文档中的公式抽象为共享因子，而不是写死在单个策略中

**主要文件**

- 新建：`app/domain/factors/base.py`
- 新建：`app/domain/factors/price_volume.py`
- 新建：`app/domain/factors/order_flow.py`
- 新建：`app/domain/factors/momentum.py`
- 新建：`app/domain/factors/technical.py`
- 新建：`app/domain/factors/event.py`

**实施要点**

- 统一输入输出：输入市场上下文，输出标准化因子值
- 支持基础因子缓存（单次 run 内）
- 对缺失数据给出可识别状态，而不是静默返回默认值
- 把逐笔/L2 因子与 Phase 1 可用因子解耦

**验收标准**

- Phase 1 enabled 策略依赖的因子都可计算
- experimental 策略依赖的因子至少有明确的 unavailable / experimental 状态
- 因子命名与 `architecture.md` 中定义一致

---

### T5：建立策略框架与注册表

**目标**

- 让策略成为统一接口对象，而不是散落公式或配置

**主要文件**

- 新建：`app/domain/strategies/base.py`
- 新建：`app/domain/strategies/registry.py`
- 新建：`app/domain/strategies/signal_aggregator.py`
- 新建：`app/domain/strategies/hunt/__init__.py`
- 新建：`app/domain/strategies/avoid/__init__.py`

**实施要点**

- 定义 `StrategyMeta`、`StrategyContext`、`StrategyResult`
- 定义 hunt / avoid 统一接口
- 注册表返回 17 个内置策略完整目录
- 注册表中冻结以下状态：12 个 `enabled`、5 个 `experimental`

**验收标准**

- 系统能列出 17 个内置策略
- 每个策略都具备名称、类别、因子依赖、持仓周期、数据依赖、默认参数
- 上层服务不需要知道策略实现类细节

---

### T6：落地 Phase 1 策略实现

**目标**

- 先完成首批 enabled 策略的真实评估逻辑
- 同时给 experimental 策略预留统一占位实现

**主要文件**

- 新建：`app/domain/strategies/hunt/tail_execution.py`
- 新建：`app/domain/strategies/hunt/opening_auction.py`
- 新建：`app/domain/strategies/hunt/hidden_accumulation.py`
- 新建：`app/domain/strategies/hunt/index_rebalance.py`
- 新建：`app/domain/strategies/hunt/announcement_event.py`
- 新建：`app/domain/strategies/hunt/northbound_flow.py`
- 新建：`app/domain/strategies/hunt/dragon_tiger.py`
- 新建：`app/domain/strategies/avoid/false_breakout.py`
- 新建：`app/domain/strategies/avoid/high_distribution.py`
- 新建：`app/domain/strategies/avoid/crowded_momentum.py`
- 新建：`app/domain/strategies/avoid/machine_oscillation.py`
- 新建：`app/domain/strategies/avoid/regulatory_risk.py`
- 新建：`app/domain/strategies/hunt/impact_sweep_recovery.py`
- 新建：`app/domain/strategies/hunt/liquidity_crash.py`
- 新建：`app/domain/strategies/hunt/intraday_execution.py`
- 新建：`app/domain/strategies/hunt/sector_leader.py`
- 新建：`app/domain/strategies/avoid/liquidity_toxicity.py`

**实施要点**

- enabled 策略必须具备可运行逻辑
- experimental 策略至少返回“依赖未满足/未启用”的标准结果，而不是缺失实现
- 避免每个策略自行查询数据，全部通过 `StrategyContext` 获取

**冻结清单**

- **enabled（5）**：`opening_auction_continuation`、`hidden_accumulation`、`false_breakout_trap`、`crowded_momentum_terminal`、`machine_oscillation_harvest`
- **experimental（12）**：`tail_execution_continuation`、`index_rebalance`、`announcement_event`、`northbound_flow`、`dragon_tiger`、`high_distribution_divergence`、`regulatory_risk_suppression`、`impact_sweep_recovery`、`liquidity_crash_recovery`、`intraday_execution_follow`、`sector_leader_diffusion`、`liquidity_toxicity_alert`

**验收标准**

- enabled 策略可被回测与模拟交易调用
- experimental 策略不会误参与正式执行
- 策略触发结果统一映射到动作契约

---

### T7：实现策略组与信号聚合

**目标**

- 支持用户基于内置策略创建策略组，并把多个策略结果聚合为最终动作

**主要文件**

- 新建：`app/services/strategy_group_service.py`
- 新建：`app/api/strategies.py`
- 新建：`app/api/strategy_groups.py`
- 修改：`app/domain/strategies/signal_aggregator.py`
- 修改：`app/schemas/strategy.py`

**实施要点**

- 策略组成员支持权重、启用开关
- 聚合逻辑遵循：avoid 优先 → hunt 加权 → action contract
- 组级运行字段必须入库并可通过 API 维护
- Phase 1 不开放策略级 `params_override`

**验收标准**

- 可增删改查策略组
- 可校验组内策略是否合法（Phase 1 仅允许 enabled 策略加入任何可保存的策略组）
- 给定一组策略结果能稳定产出最终动作

---

### T8：实现回测闭环

**目标**

- 让策略组可以基于按需查询的历史数据运行回测并产生可解释结果

**主要文件**

- 新建：`app/services/backtest_service.py`
- 新建：`app/api/backtest.py`
- 修改：`app/schemas/backtest.py`

**参考文件**

- 旧：`app/api/backtest.py`
- 旧：`app/services/strategy_backtest_service.py`
- 旧：`app/services/historical_market_data_service.py`
- 旧：`app/services/historical_event_detector.py`

**实施要点**

- 以调度点驱动的 bar-by-bar 回放内核执行回测
- 执行动作契约与 A 股成交约束
- 采用“粗筛候选池 → 细查”查询预算策略
- 候选池粗筛规则必须与架构文档保持一致；当前实现为主板 A 股基础过滤后按代码去重排序并截断，`strategy_coarse_score` 保留为后续能力补充
- `backtest_run` 必须持久化 `group_snapshot`、`strategy_fingerprints`、`provider_manifest`、`action_policy_snapshot`、`input_manifest`
- 生成 run / trade / daily snapshot / decision snapshot / result summary
- 持久化 decision snapshot / run query record / event score snapshot / input manifest / query manifest / strategy fingerprints

**验收标准**

- 可以发起一次完整回测
- 可以查看收益率、回撤、交易明细、日净值与输入清单
- 回测失败、降级、缺数都有可解释记录

---

### T9：实现模拟交易闭环

**目标**

- 让策略组可在交易日被定时执行，并通过 `gmtrade_bridge` 完成模拟交易

**主要文件**

- 修改：`app/services/paper_trading_service.py`（建议重写）
- 新建：`app/api/paper_trading.py`
- 修改：`app/schemas/paper_trading.py`

**参考文件**

- 旧：`app/api/paper_trading.py`
- 旧：`app/services/paper_trading_service.py`
- 旧：`app/services/simulator_integration_service.py`
- `gmtrade_bridge/main.py`
- `MEMORY.md` 中与 gmtrade bridge 真相源相关记录

**实施要点**

- 以 scheduler 驱动运行，不做本仓库常驻实时撮合循环
- 下单前生成交易意图，发给 `gmtrade_bridge`
- 以 bridge 回报更新本地 tracking projection
- 冻结 bridge adapter contract：幂等键、状态归一化、失败重放与对账节奏
- 明确 `submission_unknown` 仅为本地提交结果状态，不进入订单终态枚举
- `paper_trading_session` 必须持久化 `group_snapshot`、`strategy_fingerprints`、`provider_manifest`、`action_policy_snapshot`、`input_manifest`
- 持久化 decision snapshot / run query record / event score snapshot，保证模拟交易过程可追溯
- 记录 session / trade / position / daily snapshot

**验收标准**

- 可创建并启动一个模拟交易会话
- 会话能按规则周期执行
- 订单与资产状态能和 bridge 对齐
- 本地收益曲线可持续追踪

---

### T10：切换与清理

**目标**

- 清除旧系统残留，确保仓库只剩新系统主干

**主要文件**

- 删除：`app/services/strategy_compiler_service.py`
- 删除：`app/services/strategy_registry_service.py`
- 删除：`app/services/strategy_service.py`
- 删除：`app/services/strategy_seed_service.py`
- 删除：`app/services/orchestration_service.py`
- 删除：`app/services/execution_orchestrator_service.py`
- 删除：`app/services/manual_review_service.py`
- 删除：`app/services/guard_engine_service.py`
- 删除：`app/services/income_engine_service.py`
- 删除：`app/services/decision_engine_service.py`
- 删除：`app/services/realtime_loop_service.py`
- 删除：`app/services/data_ingest.py`
- 删除：`app/services/pipeline_runner.py`
- 删除：`app/services/myquant_status_poller.py`
- 删除：`app/services/execution_intent_service.py`
- 删除：`app/services/execution_sync_service.py`
- 删除：`app/services/execution_control_service.py`
- 删除：`app/services/order_plan_service.py`
- 删除：`app/services/auto_trade_dispatcher.py`
- 删除：`app/services/historical_strategy_adapter.py`
- 删除：`app/services/event_backtest_bridge.py`
- 删除：`app/services/historical_replay_service.py`
- 删除：`app/services/historical_eval_view_service.py`

**实施要点**

- 删除旧服务前确认新路径已完全接管功能
- 清理失效 schema、失效配置项、失效导入
- 确保 `app/api/router.py` 只暴露新路由

**验收标准**

- 仓库不存在第二套旧系统主路径
- 旧概念不再出现在新 API 和新模型中
- `gmtrade_bridge` 之外不再存在旧执行/编排/审核耦合逻辑

---

## 3. 建议执行策略

### 优先级顺序

1. 先完成 T1-T5，锁定骨架
2. 再完成 T6-T8，先拿到可回测闭环
3. 最后完成 T9-T10，收口到模拟交易与仓库切换

### 并行策略

可并行的只有：

- T3 数据 provider
- T4 因子引擎
- T6 策略实现（在 T5 契约完成后可分批并行）

其他任务强依赖前置模型与契约，不建议过早并行。

---

## 4. 当前冻结基线

当前文档已经冻结采用：**17 个全量注册，其中 5 个 enabled、12 个 experimental**。

如果后续要改为“17 个全部进入正式回测/模拟交易”，应视为范围变更，并重写 T6、T8、T9 的工作量评估。
