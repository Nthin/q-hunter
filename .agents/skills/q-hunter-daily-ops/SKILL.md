---
name: q-hunter-daily-ops
description: Use when checking current q-hunter service connectivity, paper-trading business status, production data-source quality, strategy health, account P&L and capital state, Profit Sweep, daily task health, or intraday tick-prefetch effectiveness and cycle budget pressure on qh.
---

# Q-Hunter Daily Ops

用于检查 qh 现网在**采集时点**的 IT 与交易业务状态。先运行采集脚本，再基于结构化 JSON 输出中文结论。报告只描述当前事实、最近一次任务状态和需要执行的动作，不保留历史接入任务、部署验收或阶段里程碑口径。

## 运行

```bash
python3 .agents/skills/q-hunter-daily-ops/scripts/check_qh_daily_ops.py
```

可选参数：

```bash
python3 .agents/skills/q-hunter-daily-ops/scripts/check_qh_daily_ops.py --timeout 15 --session-id <会话ID>
```

输出顶层固定为：

- `service_connectivity`：API、bridge、终端、gm-api agent 与账户接口。
- `trading_business`：模拟盘、订单、持仓、候选池和市场范围。
- `data_source_quality`：StockDB、东财、tick 与策略输入数据。
- `strategy_health`：会话策略成员、龙虎榜、事件评分和最新策略状态。
- `profit_and_capital`：当前权益、现金、浮盈亏、持仓盈亏与 Profit Sweep。
- `operational_health`：日级任务、预热和下单门。
- `actions`：`must_handle` 与 `observe`。

## 报告原则

1. 先看 `actions.must_handle`，再按下列维度核对证据；不能只复述动作列表。
2. 只报告当前状态。历史日期仅用于说明最近一次成功、失败、结算或任务运行时间。
3. 正常等待、已启用开关、预期 fail-closed 等状态不得写成动作项。
4. 行情可用不能替代交易账户可用；必须同时看 bridge、gm-api agent、账户快照和命令队列。
5. 无 active session 时，历史 closed session 的权益和持仓不得当作当前账户状态。
6. 不检查或报告磁盘、Docker build cache、镜像 tag、容器大小等资源维度。
7. 盘中运行（连续竞价时段）时必须额外执行「预取生效性与周期预算挤压」专项，并报 `data_source_quality.tick.prefetch_effect` 整块与 `verdicts` 结论。
8. 盘中运行时同步报 `data_source_quality.tick.minute_bars_cache_effect`：分钟线 bucket 缓存（2026-10-20 新增回显，2026-10-21 修正验收口径）与 `intraday_perf` 分阶段耗时。盘中周期已完成但 `minute_bars_cache`/`intraday_perf` 缺失 → 必须处理（回显写入链路故障）。**缓存生效必须同时满足 `provider_instances>1` 且 `hits>0`**：2026-10-21 现场已证实旧实现下 `hits` 恒为 0、`cache_size` 恒等于 `calls`（缓存随 provider 实例每 tick 重建）。单实例复用下的高命中不能判通过；`provider_instances` 缺失视为观察（旧镜像无法区分两种语义）。`misses/calls>30%` 只作观察（stats 跨 bucket 累积，稳态期望 ~20%）。`partial_evaluation=true` 时注意 `intraday_load_reason=deadline_reserved_for_orders` 与 `deadline_ratio` 超阈是两条独立触发路径，ratio 正常不能否定 partial。

## 一、API 与服务连接

核对 `service_connectivity`：

- 应用 `/health` 必须为 200。
- `/api/bridge/health` 必须为 200、`status=ok`，延迟超过 2 秒进入 `must_handle`。
- bridge `/terminal/health.status` 非 ok：行情或 quote token 异常；不能单独推断交易账户不可用。
- gm-api agent 必须满足：`healthy=true`、heartbeat 未过期、session `backend=gm_api_agent`、state 为 healthy/ok。
- 命令队列：pending > 0、running > 5 为必须处理；failed > 0 为观察并查看失败原因。
- `/account` 必须可用且 total_equity 为正。
- 报告时列出应用、bridge、终端、agent、账户接口五项结论，不堆砌完整 HTTP 回显。

## 二、交易业务状态

核对 `trading_business`：

### 模拟盘运行

- 连续竞价期间必须有 active session，调度阶段必须为 `intraday_active`。
- 心跳滞后阈值为 `max(180 秒, 3 × interval_seconds)`。
- 先声明 session 是否 active，再报告策略组、权益、现金、持仓数和最近 tick。
- 最近订单重点看：异常状态、拒单原因、`pending_cancel`、`submission_unknown`；占比超过 5% 进入观察。
- 当日买入持仓 `sellable_quantity=0` 通常是 T+1 正常状态，不得误判为仓位异常。

### 候选池与市场范围

- 报告基础池、执行候选、运行池、持仓数、快照交易日和是否 stale。
- 主 universe 只允许 `sh_main` / `sz_main`；创业板、科创板、北交所不应进入主链路。
- `candidate-summary` 不可用或全量接口超过 20 秒进入必须处理。
- `selection_filters_contract_degraded`、`itick=degraded` 可作为数据降级观察；只有主链 provider `unavailable` 才进入必须处理。
- 字段契约需报告 ready/degraded 数量、覆盖率和 execution prefilter 状态，不能只报候选数量。
- 必报 `market_cap_note_consistency`：候选池 `notes` 里的市值覆盖计数必须与 `market_cap_coverage_summary` 完全一致（旧实现用未过滤股票列表全量作分母，生产实例曾出现 notes 3197/5572 vs summary 3044/3044，属同一接口两套口径）。`consistent=false` 为**必须处理**；`coverage_note_count>1` 为观察（同一次重算未去重）。
- 快照由调度器在**交易日 09:20 前的预热窗口**写入，当日 15:35 日级执行命中当日快照时不重写；因此候选池生成逻辑的修复要到下一个交易日盘前预热后才体现，当天旧快照仍会显示旧文案，不得当作修复未生效。

## 三、数据源质量

核对 `data_source_quality`，按生产依赖分别判断，不得互相替代。

### 本地 StockDB

生产只检查 Windows bridge 本地 StockDB：

- `/stockdb/health.available=true`。
- `freshness_status=stale` 或 `trade_day_lag>2`：必须处理。
- 日线探针必须有数据，`actual_adjust` 只能是 `none/raw`。
- share-info 必须包含 total_share/float_share；batch 失败进入观察。
- 报告 `data_asof_date`、lag、freshness、日线/股本/批量探针结果。
- 不检查公共在线 MCP；若生产配置重新出现 `stockdb_mcp_*`，按配置回退风险处理。

### 东方财富直连

- 当前允许的 push 行情 host 仅为 `push2test` / `push2delay`；其他 push2 系 host 不得恢复。
- `last_errors` 命中 `RemoteDisconnected`、`ConnectionReset` 或 `RST`：必须处理，并明确关闭 `eastmoney_fallback_enabled` 总闸。
- 普通 SSL/超时类 `http_error` 由 host failover 与按域熔断吸收，进入观察；同时报告备用 host 命中和 breaker 状态。
- `empty_rows`、`data_missing` 不属于 RST 杀闸条件。
- tick 的 `stale_rejected/(fresh+stale_rejected)>50%`：必须处理，并明确关闭 `eastmoney_tick_enabled`。

### Tick 数据

- active session 必须真实包含四个 tick 策略成员；缺失时说明当前未进入运行链路。
- 协调器固定契约：每周期 300、每日 72000。正缓存 / 负缓存 TTL、远程窗口预算、预取线程数一律以 manifest 实际回显值为准（2026-10-16 实测 90s / 120s / 25s / 4），不得仅凭本文件或文档声明推定；不一致时报实际值并进入观察。
- 必报 `cache_ttl_seconds`、`negative_cache_ttl_seconds`、`prefetch_workers`、`budget_seconds`、`cycle_holders`、`day_remote_fetches`、timeouts、轮转字段、cache_size 与 outcome_counts。
- 必报 `prefetch_calls` / `prefetch_symbols`：`prefetch_calls=0` 表示本周期预取**未被调用**（典型成因是调用点异常被 `except` 静默吞掉）；与「已调用但全部命中缓存（`prefetch_calls>0`、`prefetch_hits` 可能为 0）」严格区分，前者属需要处理项。
- `remote_fetches=0` 可能是正/负缓存命中，不得单独判故障。
- 三类 hunt 样本至少 5 且 MISSING_DATA ≥80% 时进入观察；不扩大为模拟盘主链故障。
- `liquidity_toxicity_alert` 的非触发 MISSING_DATA 不写快照，不能伪造完整缺数率。

#### 预取生效性与周期预算挤压（2026-10-16 修复后专项，盘中必报）

必须执行：盘中运行本 skill 时，除常规 tick 项外，额外读取并报告
`data_source_quality.tick.prefetch_effect` 整块，并按其 `verdicts` 给出结论。
背景：预取调用点曾把已是 ISO 字符串的 `state.trade_date` 当 date 对象调 `.isoformat()`，
抛 `AttributeError` 后被同层 `except` 静默吞掉，导致并发预取自 2026-08-13 接入起从未执行；
2026-10-16 已修复并部署（镜像 `20261016-160023-01d2122`）。此专项用于确认
（a）预取真的被调用，（b）它没有挤压策略评估阶段的取数预算。

必报字段（全部取自上一完成周期的 manifest 快照）：

- 生效性：`prefetch_calls`、`prefetch_symbols`、`prefetch_hits`、`prefetch_elapsed_seconds`。
- 护栏回显：`budget_seconds`、`fetch_elapsed_seconds`、`cycle_duration_seconds`、`deadline_ratio`、`ewma_duration_seconds`。
- 负载上下文：`candidate_count_before_budget`、`candidate_count_after_budget`、`candidate_budget`、`next_candidate_budget`、`intraday_load_state`、`intraday_load_reason`、`load_shed_applied`、`partial_evaluation`、`tick_lane_disabled`。
- 预算消耗：`budget_exhausted`、`prefetch_skipped`、`day_remote_fetches` / `max_fetches_per_day`。

判断逻辑（预取与评估共享同一周期远程墙钟预算与每周期取数额度，故预取耗时必然计入评估可用窗口）：

| 观测 | 判定 |
| --- | --- |
| `prefetch_calls >= 1` 且无下列任一异常 | 通过：预取已执行且未观测到预算挤压 |
| `prefetch_calls = 0` 且 `tick_lane_disabled = false` | **必须处理**：调用点异常被 `except` 吞掉的典型症状 |
| `prefetch_calls = 0` 且 `tick_lane_disabled = true` | 不适用：预取按设计未进入，按降载解读而非缺陷 |
| `prefetch_calls` 字段缺失 | 观察：无法区分「未调用」与「全命中缓存」 |
| `prefetch_symbols / candidate_count_after_budget < 50%` | 观察：预取未跑满运行池 |
| `prefetch_elapsed_seconds >= 0.9 × budget_seconds` | 观察：预取吃满远程预算，评估窗口被压缩 |
| `fetch_elapsed_seconds >= budget_seconds` | 观察：本周期后续取数将被 `budget_exhausted` 拒绝 |
| `budget_exhausted > 0` | 观察：须区分「预取自身按预算收手」与「评估阶段取数被拒」；后者表现为 tick 策略 MISSING_DATA 上升 |
| `prefetch_skipped > 0` | 观察：预取已因预算耗尽收手并取消剩余预取 |
| `cycle_duration_seconds >= 0.85 × interval_seconds` | **必须处理**：达到慢 tick 阈值，负载守卫将累积降载（连续 3 次推进 breaker） |
| `deadline_ratio > 1.2` | **必须处理**：超 overrun 阈值，直接记 breaker 失败 |
| `load_shed_applied = true` 或 `partial_evaluation = true` | **必须处理**：本周期已降载或未跑完 |
| `intraday_load_state != closed` | **必须处理**：breaker 非闭合（`half_open` / `open`），`open` 时为保护性只平仓 |

结论口径：

- 通过 = `prefetch_calls >= 1`、`prefetch_symbols` 接近切片后候选数、`prefetch_elapsed_seconds < budget_seconds`、`budget_exhausted = 0`、`cycle_duration_seconds < 0.85 × interval`、`deadline_ratio <= 1.2`、`load_shed_applied = false`、`tick_lane_disabled = false`。
- 只有连续多个盘中周期均通过，才可判定预取恢复未引入回归；单周期通过只作阶段结论。
- 判定“挤压”时必须以 `cycle_duration_seconds` / `deadline_ratio` / `ewma_duration_seconds` 为主证据，不能只看 `prefetch_hits`：预取的目的是让评估阶段命中正缓存，`prefetch_hits` 偏低但评估阶段 `outcome_counts.cache` 高仍属正常。

已知误判边界：

- 预取与评估共用同一协调器与同一周期预算，`prefetch_elapsed_seconds` 是**周期内累计**，不是单次调用耗时。
- `prefetch_hits=0` 但 `prefetch_calls>0` = 已调用但全未命中（可能是负缓存或上游不可用），与未调用严格区分。
- `candidate_count_after_budget < candidate_count_before_budget` 不代表预算被预取挤压：从 1311 收到 200 是运行池常规收敛（受 `paper_trading_intraday_runtime_candidate_limit` 与 EWMA 预算约束），不单独作为动作项；只有 `load_shed_applied=true` 才表示发生降载。
- 非盘中读数取自最近一次完成周期的快照，不代表当前时刻；跨时段比较需先确认周期时点。
- `cycle_duration_seconds` 含预取阻塞时间与评估时间；修前周期已出现过 51.66s / `deadline_ratio` 0.86（200 个运行候选、`deadline_reserved_for_orders`），因此预取恢复后必须重点看该值是否继续上行。

### 当前无生产写入的数据

- `main_money_flow` 当前无可用生产输入时按 MISSING_DATA fail-closed，属于预期状态，不进入动作清单。
- `index_rebalance` 事件表当前无生产写入方；无新事件时策略应为 NOT_TRIGGERED。只有非法 action 或策略出现 MISSING_DATA 才进入动作。

## 四、策略与事件健康

核对 `strategy_health`：

### 龙虎榜

按最近完成交易日的日级唯一标的统计：

- 报告最近各日 `unique_evaluated`、`unique_triggered`、源样本量和 current_runtime。
- 任一近期交易日 `max_cross_section_sample_count<30`：先查 AkShare/Eastmoney、缓存和 lane，不调整阈值。
- `runtime_priority_recall<90%`：运行预算丢失有效候选，必须处理。
- `top_signal_recall<90%`：运行预算丢失高分信号，必须处理。
- 只有最近连续 3 个完成交易日源样本正常、两项 recall 正常、且触发数均小于 5，才可观察是否将 `min_cross_section_pct` 从 0.85 调至 0.80。
- 近 24h 日志命中“龙虎榜 T-1 拉取失败/加载异常”进入必须处理；“榜单为空”只作观察。

### 事件评分

- `env=prod` 且 `llm_enabled=false`：必须处理。
- `total_events>=100`、`llm_ratio<30%` 且 `legacy_fallback_ratio>40%`：观察 LLM 配置、预算与失败原因。
- `llm_budget_exceeded_keyword` 占比 >30%：观察是否需要调整预算。
- `llm_call_failed_keyword` 在样本 ≥100 时占比 >10%：必须先查 LLM 服务、API 配置与网络，不直接调预算。
- 报告 total_events、llm_ratio、fallback ratio 和主要 score_method counts；字段缺失必须明确说明。

## 五、当前浮盈与资金

核对 `profit_and_capital`，报告必须能直接看出账户当前盈亏和资金可用性。

### 当前账户与持仓

必须报告：

- 账户 total_equity/total_assets、available_cash、market_value、floating_pnl、frozen_cash。
- active session 的 current_equity、available_cash；非 active 时不得使用该会话数据代表现状。
- 持仓总数、总市值、未实现盈亏、盈利/亏损标的数、最大浮盈和最大浮亏标的。
- bridge 与 session 权益有差异时分别列出，不得静默混成一个值。

### Profit Sweep

现网要求台账与变现执行器均为 enabled；巡检只核对当前状态，禁止自动开关 realization。

必须报告：

- `state`、principal、profit_high_water、swept_total、withdrawn_total。
- capital_hold、locked_in_account、pending_realization、realization_inflight、realized_cash_reserved。
- last_settled_trade_date 与 `today_settlement.state`：`not_due` / `waiting_window` / `pending_scheduler` / `settled` / `overdue`。
- settlement_verification 的 target_swept_match；有 sweep 事件时再核对 sweep_amount_match。
- realization 的 enabled、非终态订单数、inflight_matches_occupied、pending_price_orders。
- order_silence 与盘中日志 capital_hold 是否和台账一致。

必须处理的资金异常：

- 台账不存在、非 enabled 或 `alarm_readonly`。
- 当前交易日 15:45 后仍未 settle。
- target_swept、sweep 金额或 capital_hold 口径不一致。
- realization 未启用、占用不变量不一致、存在 `reconcile_pending_price` 卡单。
- order-silence/事件/变现订单 API 不可用，导致无法持久读回核验。
- `bridge_query_failed` 导致结算保守停摆。

`lockable_total=0` 可能是未达 trigger、已完成既有 sweep 或自由现金不足，不得单独判故障。

## 六、日级任务与下单门

核对 `operational_health.daily_worker`：

- 报告最近任务 trade_date、开始/结束时间、`execute_daily_seconds`、`predownload_seconds`、worker running/stuck/error。
- `worker_stuck=true`：必须处理；它不阻塞结算，但仍会挡提现申请闸门。
- `execute_daily_seconds>1800`：决策实时性受损，必须处理；列出 `steps_desc` 前三名和对应 provider outcomes。
- `predownload_seconds>900`：必须处理；只影响次日盘中缓存，不解释为当日决策或结算延迟。
- `sweep_settle_blocked_seconds>300`、`orders_forced>0`、`stale_reclaimed>0`：必须处理。
- 当前交易日已过执行窗口、worker 未运行且最近完成 trade_date 不是今日：必须处理。
- 当日任务已完成但缺少分步明细时进入观察；worker/predownload 的最近错误必须明确报告。
- 不再对照任何历史部署基线或旧验收日期。

## 七、动作清单

最后读取 `actions`：

- `must_handle`：逐条给出故障对象、当前证据、影响和直接动作；为空时明确“无必须处理项”。
- `observe`：只保留需要后续复核或调优的当前问题；正常等待和已启用状态不得列入。
- 动作必须能落到具体 API、开关、数据源或任务，不写泛化建议。

## 输出格式

按以下结构输出：

1. **总体结论**：当前是否可运行、最重要阻断或观察项。
2. **API 与服务连接**：应用、bridge、终端、gm-api agent、账户接口与队列。
3. **交易业务状态**：active session、调度、订单、持仓、候选池、市场范围。
4. **数据源质量**：provider manifest、本地 StockDB、东财、tick、当前无生产写入的数据。
5. **策略与事件健康**：龙虎榜、事件评分、关键策略状态。
6. **当前浮盈与资金**：账户/会话权益、现金、市值、浮盈亏、持仓盈亏、Profit Sweep 全部不变量。
7. **日级任务与动作清单**：最近任务耗时、下单门；必须处理与观察项。

缺失字段必须明确说明。默认省略原始订单列表、完整持仓列表和完整调用桶，仅在异常定位需要时展开。

## 关键误判边界

- 行情成功不代表交易账户可用。
- closed session 的权益/持仓不是当前账户状态。
- 当日买入 sellable=0 通常是 T+1 正常状态。
- `itick=degraded`、tick MISSING_DATA 或 selection contract degraded 不能单独升级为交易主链阻断。
- tick 当前周期 remote_fetches=0 不代表 tick 未工作。
- `empty_rows`/`data_missing` 不触发东财 RST 杀闸。
- index_rebalance 无事件时 NOT_TRIGGERED 正常；main_money_flow fail-closed 不作为当前故障。
- daily predownload 慢不代表当日决策晚，也不再解释为结算被 worker 阻塞。
- `lockable_total=0` 不代表 Profit Sweep 失效；仍需核对结算是否到期、台账和占用不变量。
- `prefetch_calls=0` 不等于调用点故障：若 `tick_lane_disabled=true`，预取按设计未进入，属降载现象。
- `prefetch_hits` 低不代表预取失效；它低而评估阶段 `outcome_counts.cache` 高属正常（预取的目的就是让评估命中正缓存）。
- 非盘中读到的是上一完成周期的 manifest 快照，不代表当前时刻状态。
- 非盘中（或部署 2026-10-20 前的历史快照）缺 `minute_bars_cache`/`intraday_perf` 不判故障；只有「盘中周期已完成却缺失」才是回显链路故障。
- `minute_bars_cache.hits>0` 但 `provider_instances<=1` 不能判缓存生效：单实例复用下的命中不证明缓存生命周期长于实例（2026-10-20 的部署验收就是在这个盲区里假通过的）。
- `minute_bars_cache` 单周期 `hits=0` 不一定是故障：若 `provider_instances<=1`，可能只是 bucket 首个 tick；要连续两个 tick 看 `calls` 是否累加。
- `partial_evaluation=true` 且 `deadline_ratio` 未超阈不是矛盾：partial 的产物是 `intraday_load_reason=deadline_reserved_for_orders`（候选循环被剩余时间截断），与 overrun 阈值是两条独立触发路径（2026-10-20 实测 ratio≈0.88 仍持续 partial）。
