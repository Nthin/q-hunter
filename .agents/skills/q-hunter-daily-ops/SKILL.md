---
name: q-hunter-daily-ops
description: Use when checking q-hunter on qh for gmtrade/gm-api bridge connectivity, intraday paper-trading execution, strategy-group candidates, local StockDB, online StockDB MCP mirror and tick quality, TickDataCoordinator coverage, index_rebalance event quality, data-source degradation, disk pressure, Dragon Tiger health, event score-method health, or account-level Profit Sweep state.
---

# Q-Hunter Daily Ops

用于 qh 现网日常巡检。先运行采集脚本，再基于结构化 JSON 输出中文结论；不要堆砌命令回显，也不要仅凭单个行情接口推断交易终端健康。

## 运行

```bash
python3 .agents/skills/q-hunter-daily-ops/scripts/check_qh_daily_ops.py
```

可选参数：

```bash
# --timeout 放宽远端 HTTP 超时；--session-id 指定会话（默认自动选 active 会话）
python3 .agents/skills/q-hunter-daily-ops/scripts/check_qh_daily_ops.py --timeout 15 --session-id <会话ID>
```

tick/index 首次验收应在 active session 至少完成一个盘中周期后执行；公平覆盖与缓存质量需要结合多个周期，不用单周期下最终结论。

优先处理 `risks` 和 `suggestions`，再核查 `bridge`、`gm_api_agent`、`paper_trading`、`strategy_group`、`new_data_quality`、`p0_governance`、`profit_sweep`、`stockdb`、`stockdb_mcp`、`eastmoney_fallback`、`disk`。

## 核查顺序

1. **应用与交易链路**：`/health`、`/api/bridge/health`、Windows `/terminal/health`、账户快照、gm-api agent health/session/命令队列。
2. **模拟盘**：活跃会话、`last_intraday_tick_at`、调度阶段、最近订单异常、`submission_unknown` 比例。**先看 `selected_session.is_active`**——为 false 时说明当前没有 active 会话、巡检回落到了历史已关闭会话，其权益与持仓不代表现状。
3. **候选池与数据源**：基础池/执行候选/运行池数量、provider manifest、本地 StockDB 与在线 MCP 镜像。
4. **本轮接入质量**：`new_data_quality` 中的 session 成员、tick 协调器、三类 tick hunt 最新缺数率、指数事件与策略状态。
5. **龙虎榜与事件治理**：按下文口径解释 `runtime_health`，不要将累计分钟快照直接当作策略触发率。
6. **账户浮盈落袋**：检查结算、锁定额、sizing 与占用不变量。
7. **资源**：以根分区占用为主；Docker 仅作辅助（非应用镜像/卷、异常残留），不把 q-hunter 旧镜像与 build cache 当主风险。
8. **日级 worker 耗时（观测期）**：`paper_trading.daily_worker_perf`，定位 15:05 触发却拖到晚间才结束的真实大头，并量化结算被推迟多久。

## 风险规则

### 基础链路

- `/health` 非 200：应用异常。
- `/api/bridge/health` 非 200、`status != ok` 或延迟超过 2 秒：检查 Windows bridge、gm-api agent 与网络。
- `/terminal/health.status != ok`：行情或 quote token 风险；不能单独等同于交易账户不可用。
- gm-api agent `healthy != true`、heartbeat 过期、`backend != gm_api_agent`、命令队列 `pending > 0` / `running > 5` / `failed > 0`：交易代理风险。
- 账户权益非正或账户快照不可用：账户同步风险。
- 连续竞价期间调度状态不是 `intraday_active`，或心跳滞后超过 `max(180 秒, 3 × interval_seconds)`：盘中风险。
- `submission_unknown` 占比超过 5%、存在异常拒单或 `pending_cancel`：订单链路风险。
- `selection_filters_contract_degraded`、`itick=unavailable`：记录已知降级；结合 execution prefilter 和实际候选快照判断，不直接判阻断。
- StockDB `freshness_status=stale`、`trade_day_lag > 2`、日线 `actual_adjust` 非 `none/raw` 或 share-info/batch 失败：数据质量风险。
- 根分区使用率至少 80%：资源风险（DB 卷、日志、其他容器均可能推高，与部署清理无关）。
- Docker build cache ≥5GB、q-hunter 历史 tag 多于 current+previous：仅写 **观察/建议**，不作阻断。`deploy_remote.sh` 发布成功后会 `cleanup_images`（只留当前+上一版）并 `docker builder prune -af`；长期未部署或 prune 失败时才需人工处理。
- 磁盘归因优先看根分区与 **非 q-hunter** 镜像/卷（redis/timescale/homeassistant 等），不要把成功部署路径上的 q-hunter 镜像堆积当成默认故障。

### 龙虎榜治理

`dragon_tiger` 已按**已完成交易日 × 日级唯一标的**统计：

- `total_evaluations` / `triggered` / `triggered_ratio` 仅用于趋势，不作为单独调参依据。
- `daily`：每个完成交易日的 `unique_evaluated`、`unique_triggered`、`cross_section_applied_count`、`source_sample_insufficient_count`。
- `latest_intraday_by_day`：每个交易日最后一个盘中 tick，仅用于观察盘中运行池，不与日级累计混算。
- `current_runtime`：当前/最近盘中 manifest 的 `source_unique_symbol_count`、`execution_overlap_count`、`runtime_overlap_count`、`runtime_priority_recall`、`top_signal_recall`。

判定顺序：

1. 任一日 `max_cross_section_sample_count < 30`，或 `source_sample_insufficient_count` 偏高：先查龙虎榜上游、预热和 lane 状态，**不调** `min_cross_section_pct`。
2. `runtime_priority_recall < 90%`：运行预算丢失有效龙虎榜候选；检查候选优先排序和预算。
3. `top_signal_recall < 90%`：运行预算丢失高分信号；优先修复保留率。
4. 仅当最近连续 3 个完成交易日源样本正常、两项 recall 正常、且 `unique_triggered` 都小于 5 时，才建议将 `min_cross_section_pct` 从 0.85 小幅调至 0.80。
5. 最近 3 个完成交易日任一日 `unique_triggered > 15`：复核阈值是否过松。
6. **当日 T-1 拉取失败告警（2026-08-12 新增）**：巡检脚本会从近 24h 容器日志 grep `龙虎榜 T-1 拉取失败/不可用` / `模拟盘龙虎榜加载异常`（`paper_trading_daily.py` 修复后打 warning）。命中即 risks——后果是截面分位 100% 回退 `legacy_source_sample_insufficient`，先查上游 AkShare/Eastmoney 与缓存 TTL（写侧 24h 默认 TTL 跨周末必过期，已修复为 7 天）。`榜单为空` 是正常路径（节假日无榜单），仅记 info 观察。

`current_runtime=null` 在收盘后重启、尚未完成新版本首个盘中 tick 时可以正常出现；下一个交易日 lane 完成后再核查。

### StockDB 在线 MCP 镜像治理

现网决策是**直接启用全部可生产启用维度**，不以 Phase 0 连续 5 日探测作为上线前置门槛。原因是相关现有源质量差、覆盖不足或恒缺失；MCP 不可用时由镜像、新鲜度和熔断护栏降级，不会阻断交易主链。

巡检脚本只读 `GET /api/system/stockdb-mcp-observe` 的本地镜像与历史状态，不发起在线 MCP 探测。必须**分别**报告本地 StockDB、在线 MCP 镜像新鲜度、在线 MCP runtime、tick coordinator，不得互相推断。

按以下顺序判断：

1. `config.stockdb_mcp_enabled=true`，且 `dimension_switches` 中 `money_flow/listed_date/billboard/valuation/index/st_check/industry_diag` 全部为 true；任一关闭属于配置风险。
2. **`upstream_status`**（observe 顶层独立字段）：`ok/degraded/blocked/unknown`。observe HTTP 200 **不等于**在线 MCP healthy。`unknown/degraded` 进入 suggestions/上游观察，组件事实必须保留；`blocked` 是否也只归入 suggestions，只读 observe 的 `main_chain_fallback.protected`，不得在 skill 或脚本重算另一套条件。`protected=true` 时不覆盖交易、数据库、调度等主链故障成为“最重要风险”；字段缺失或 false 时 fail-closed 进 risks。
3. **`runtime`**（只读）：
   - provider 预算 `budgets.non_tick/tick/session` 的 used/total/remaining；
   - 各 `domains.*.cooldown_reason` / `cooldown_remaining_seconds` / `last_error_type`；
   - `tick_coordinator.source_cooldown_*` 与 `outcome_counts`；
   - `load_guard.tick_data_disabled` 与上游冷却必须分层：二者同时出现时分别写清，禁止合并成笼统 MISSING_DATA。
4. `mirror_scheduler.running=true`；`state.last_summary` 看 `stop_reason` / `actual_attempted` / `pending_count`：
   - `stop_reason=policy_denied`：首个明确拒绝后应停止放大，`actual_attempted` 应接近 1，不得继续逐票撞击；
   - `budget_exhausted` / `mirror_session_budget_exhausted`：预算风险，不得提高重试绕过；
   - `retryable_steps` 在无 policy/budget 阻断时可观察宽窗补齐。
5. `money_flow.rows>0` 且 `fresh=true` 为健康；陈旧或为空时消费侧按 `MISSING_DATA` 降级。覆盖不足且本业务夜已 `stop_reason` 停止时，不得只写“继续观察宽窗补齐”。
6. `listed_date_missing` 应逐步归零；未归零表示仍有证券元数据空洞。补源只更新 NULL，不能覆盖 GM 已有值。
7. `billboard`、`index_weights` 看镜像行数、最新日期与 lag；`valuation_diff.mcp_fill_stats` 看估值补空贡献。MCP 龙虎榜已启用镜像，但策略运行效果仍结合 `dragon_tiger.current_runtime` 的 recall 判断。**billboard 镜像 0 行只在 `billboard_prefer_mirror=true`（镜像为正式主源候选）时提示**；默认 AkShare 主源 + 镜像 shadow 时不参与主链，0 行无动作价值，巡检不再重复刷屏。`index_weights` 0 行保留提示（index_rebalance 权重分位 bonus 无输入）。
8. `money_flow_main` 的消费方是 `main_money_flow`（2026-08-03 ENABLED 并已迁入三个默认策略组）：镜像 fresh 时策略才有信号（正常为 `NOT_TRIGGERED`），镜像缺失/陈旧时策略 `MISSING_DATA` 是预期 fail-closed。
9. `verdict.status` 为 `pass` 才允许宣称镜像验收达标；`blockers` 非空时逐条排查。Phase 0 五日证据仅作趋势观察，**不作为**生产开关阻断项。
10. 每夜镜像五步 checkpoint 顺序：`index → listed_date → billboard → valuation → money_flow`；`completed` 落库后进程重启不重拉；预算分域 `daily_budget=5000`（非 tick）与 `tick_daily_budget=2880` 互不蚕食。
11. tick 只允许经 `TickDataCoordinator → ITickProvider → StockDB MCP / Eastmoney 当日 details`；source cooldown 内不耗 remote 预算；竞价和两融仍是研究入口。

本地 StockDB（Windows `stockdb.exe` 经 bridge）与在线 MCP 是两条独立链路：任一路径异常不得互相推断，也不得据此判定 gm-api 交易账户不可用。本地 08-04 热更新后服务不重启属正常路径，以 `/stockdb/health.data_asof_date` 与轻量查询验收。

### 东方财富直连兜底治理

背景：plan `docs/harness/eastmoney-fallback-integration-plan-20260812.md` 已推翻 2026-04-29 东财资金流全量禁令，改为 **host 级禁令**——只允许 `push2test` / `push2delay`（测试域名，**无 SLA**），`push2his`/`push2` 系硬编码禁用、不得通过配置放开。三条链路（资金流 gap-fill / tick 当日 / 龙虎榜席位镜像）默认 `eastmoney_fallback_enabled=true` 直接开启并观察，已通过 2026-08-13 qh 生产验收。

数据源（脚本已提取到 `eastmoney_fallback` 顶层段）：

- `eastmoney_fallback.client_snapshot` ← active session `input_manifest.eastmoney_quote_client`（**仅完成一个盘中周期后存在**，非盘中为空）：`counters.*.{ok,http_error,empty_rows,data_missing,rate_limit_timeout,breaker_open}`、`breakers.*`、`host_hits`、`last_errors`。
- `eastmoney_fallback.money_flow_gap_fill` ← MCP 镜像步骤 `money_flow` 摘要：`eastmoney_filled/failed/missing/elapsed_seconds`。

判定线（脚本已自动写入 risks/suggestions）：

1. **RST 杀闸（一级告警）**：`last_errors` 命中 `RemoteDisconnected`/`ConnectionReset`/`RST` → **risks，立刻关 `eastmoney_fallback_enabled` 总闸**。push2test 行为变化只会靠监控发现，`data_missing`/`empty_rows` 不计 RST。**其余 `http_error`（如 `SSLError: Max retries exceeded`、超时）由 host failover（KD-2）+ 按域熔断吸收，降为 suggestion 观察**；当 host_hits 显示失败已被备用 host 全量兜底（如 push2test 失败计数 = push2delay 命中计数）时，确认 failover 生效即可，不计一级告警。判定口径以 `docs/harness/eastmoney-fallback-integration-plan-20260812.md` §6 `RemoteDisconnected`/RST 行为准。
2. **tick 延迟杀闸**：tick 协调器 `outcome_counts.stale_rejected / (fresh + stale_rejected) > 50%` → **risks，立刻关 `eastmoney_tick_enabled`**（东财盘中延迟超 15 分钟门禁）。`fresh=0` 且有远程取数 → tick 链未通（suggestions）。
3. **资金流 gap-fill 命中率**：`filled/(filled+failed+missing) < 80%` → suggestions，查客户端 snapshot 失败分类；`elapsed_seconds > 900` → suggestions，下调 `eastmoney_money_flow_history_days`。
4. **empty_anomaly 守卫（2026-08-13 必看）**：`money_flow_gap_fill.empty_anomaly=true` 时必须 `retryable=true`，东财双 host 全空不得写成终结态 `empty_completed`。脚本在 `empty_anomaly=true 且 retryable 不为 true` 时进 **risks**（当晚会停止重试且报健康）。
5. **billboard 席位镜像**：预期 57 ALL + ~570 席位/日，`rank` 须完整（KD-8）；持久化读回行数异常 → 查分页完整性。`billboard_prefer_mirror=true`（镜像为正式主源候选）时才提示 0 行；默认 AkShare 主源 + 镜像 shadow，0 行无动作。

部署后下午盘（13:00–15:00）额外必读，漏看等于没验 round-3/4：

- `tick.coordinator.budget_seconds` 必须稳定为 **25**；下滑说明 P1-N4 棘轮仍在或修复未部署 → risks。
- `tick.coordinator.cycle_holders` 必须存在（round-4 共享周期）；缺字段 = 旧镜像。重叠 session 时 holders>1 属预期，300/25s 是进程全局额度。
- `eastmoney_fallback.money_flow_gap_fill.empty_anomaly` / `retryable`：全空必须打回 `retryable_failed`，不得 `status=ok` 且当晚不再重跑。
- **V2**：`new_data_quality.main_money_flow`。15:35 前只能写 PENDING，禁止用盘中快照冒充日级决策；15:35 后必须读回今日 `decision_snapshots` 里的 `main_money_flow`。冻结快照无该成员时走显式 `POST /api/strategy-groups/backfill-active-session-main-money-flow`，不要重启进程指望自动回填。

开关回滚表（plan §9）：

| 开关 | 关闭效果 |
|---|---|
| `eastmoney_fallback_enabled=false` | **总闸**，三条链路全退回改造前 |
| `eastmoney_money_flow_fallback_enabled=false` | 资金流无 gap-fill |
| `eastmoney_tick_enabled=false` | tick 只剩 MCP，退回 100% missing_data |
| `eastmoney_billboard_seat_mirror_enabled=false` | 停止新增东财席位镜像，既有行不自动删除 |

不得互相推断：

- 东财 tick/资金流可用**不代表** StockDB MCP healthy；MCP `upstream_status=blocked` 且 `main_chain_fallback.protected=true` 时，东财兜底证据完整才作上游观察，否则进主链风险。
- 东财 tick 仅当日（KD-5），`trade_date != 今日` 直接 MISSING_DATA，**不得**用当日数据冒充历史日。
- tick 协调器 `budget_exhausted` 在预取阶段出现属正常让路（300 只/12 qps 理论下限约 25s 墙钟）；评估阶段持续耗尽才调低 `tick_max_fetches_per_cycle`。

### Tick 与指数调仓接入治理

`new_data_quality` 是本轮接入的主观察区：

1. 先看 `session_members`。active session 未包含 tick 策略或 `index_rebalance` 时，只能判“未进入该冻结会话”，不能评价数据源质量；调整成员后必须新建 session。
2. `tick.coordinator` 读取最新 `input_manifest.tick_data_coordinator`：核对 `remote_fetches/timeouts/day_remote_fetches`、`rr_registered/rr_attempted_this_pass/rr_deferred/rr_pass_id`、`cache_size`、**`budget_seconds`（必须=25）**、**`cycle_holders`**，以及 settings 契约：300 次/周期、72000 次/日、正缓存 90s、负缓存 120s、远程窗口预算 25s、预取线程 4。300/25s 是**进程全局共享**，不是每个 session 一份；manifest 里的 fresh/rr_pass_id 是跨 session 累计值。`stockdb_mcp_tick_daily_budget=2880` 是 MCP provider 自身独立预算，不是协调器总预算；东财 fallback 不应被该 2880 口径误判耗尽。
3. `remote_fetches=0` 不必然异常，可能是正负缓存命中或 generation 让路；结合 `cache_size`、`rr_*` 和三类 tick hunt 状态判断。预算耗尽、超时或 `tick_data` lane 被禁用时，相关策略 MISSING_DATA 是预期 fail-closed。
4. `tick.latest_hunt_status` 按今日每标的最新决策统计 `impact_sweep_recovery`、`liquidity_crash_recovery`、`intraday_execution_follow`。样本至少 5 且 MISSING_DATA ≥80% 判数据质量/覆盖偏低，但不扩大为模拟盘主链故障。
5. `liquidity_toxicity_alert` 的非触发 MISSING_DATA 不写入 `avoid_hits`，脚本不能给出完整缺数率；只按 lane、协调器和是否误升级 BLOCK/EXIT 判断，禁止伪造“4 策略完整缺数率”。
6. `index_rebalance.mirror` 应检查 `index_constituent_events` 行数、新鲜度；`latest_event_distribution` 只允许 add/remove。无事件时策略应为 NOT_TRIGGERED；出现 MISSING_DATA 才查事件注入/因子异常。
7. `index_rebalance` 的 TRIGGERED 比例不能单独代表质量；同时报告最新事件日期、指数数、标的数、add/remove 分布及 session 是否真实启用。

### 事件评分治理

- `env=prod` 且 `llm_enabled=False`：风险；理论上启动应被阻断。
- `total_events >= 100`、`llm_ratio < 30%` 且 `legacy_fallback_ratio > 40%`：检查 LLM 配置、调用预算和失败原因。
- `llm_budget_exceeded_keyword` 占比超过 30%：评估将 `llm_call_budget_per_run` 从 500 上调。
- `llm_call_failed_keyword` 突增：先检查 LLM 服务/API 配置，不要直接调预算。脚本判定线：`total_events>=100` 且 `llm_call_failed_keyword` 占比 >10% → risks（提示查 .env 的 LLM_PROVIDER_TYPE / LLM_API_KEY 与失败原因）。
- `keyword_neutral` 占比较高不必然是异常；结合 `event_type_counts` 判断公告本身是否以中性事件为主。

### 日级 worker 耗时治理（观测期，2026-08-06 起）

**背景**：日级 worker 15:05 触发，实际常拖到 20:00 前后才结束。两个诉求按优先级排序：**① 决策实时性（最高）**；② 账户级 profit sweep 结算不被推迟。此前所有耗时归因都是纸面推演，因此加了 `daily_perf_probe` 埋点先实测一天，**观测结果出来后必须回到本节按下方「观测后如何更新方案」修订，并同步更新本节内容**。

**结构性改动已随埋点一并发布（2026-08-06）**：

- **A：收盘后分钟线预热移出 daily worker 线程**（`paper-trading-daily-predownload` 独立 daemon 线程），`_daily_future` 在决策链路结束即 resolve；
- **C：结算门禁从「daily worker 空闲」换成账户级下单门**（`app/services/paper_trading_order_gate.py`）。结算/收盘对账与日级下单段互斥，粒度只有真正下单的那几十秒；worker 挂起不再永久挡住当日结算，`_recover_missed` 的补执行下单也首次被纳入互斥。Phase 2 变现执行器 `run_once`（含 `recover_resubmit` 重发与 `_db_first_place` 新单）随后一并纳入，拿不到门时返回 `skipped/reason=order_execution_in_progress` 并等下一轮。最后把另两个会改写 `realization_inflight`（进而改写 `capital_hold`）的入口 `reconcile_open_orders` / `force_close` 也纳入：它们短等 5s 仍拿不到门就返回 **HTTP 409**（而不是静默返回会被误读成“无单可对”的空结果），需重试；scheduler 收盘对账与变现轮次内部那两次调用属同线程重入，行为不变。

因此**「worker 没跑完 → 当日结算被跳过」这条旧因果已失效**，巡检不要再按它解释未结算。

#### 数据来源

| 字段 | 来源 | 含义 |
|---|---|---|
| `daily_worker_perf.scheduler_profile` | 调度器内存 | `execute_daily_seconds`：决策链路墙钟（**不含**预热） |
| `daily_worker_perf.predownload_thread` | 调度器内存 | 预热线程的 `running` / `last_profile.predownload_seconds` / `last_error` |
| `daily_worker_perf.order_gate` | 调度器内存 | 下单门：`held_by` / `settlement_deferred`（结算让位次数）/ `orders_deferred`（变现轮次 / 人工对账 / 人工强制关单让位次数，**正常**，卖出窗口内持续增长才需查）/ `orders_forced`（日级下单未拿到门仍放行，**异常**）/ `stale_reclaimed`（持有 >600s 被强制回收，**异常**） |
| `daily_worker_perf.sweep_settle_blocked_seconds` | 调度器内存 | profit sweep 结算因**下单段**互斥被推迟的累计秒数（应为秒级；不再包含纯缓存预热） |
| `daily_worker_perf.execute_daily` | `input_manifest.daily_perf` | 决策链路分步耗时 + provider 调用桶 |
| `daily_worker_perf.predownload` | `input_manifest.daily_perf_predownload` | 预下载分步耗时 + 分钟线调用桶 |
| `worker_running` / `worker_stuck` / `last_started_at` | `/api/system/config` | worker 生命周期 |

`execute_daily.steps_desc` 已按耗时降序；`calls` 是可累计调用桶，每个桶有 `count` / `seconds` / `avg_ms` / `max_seconds` / `outcomes`（**来源分布**）。关键桶：

- `daily_bars`：逐票日线总入口。`outcomes` 里 `disk_cache` = 缓存全覆盖；`disk_cache+akshare_incremental` = **走了增量回源**；`sina` / `gm` = 全区间回源。
- `daily_bars_sina_http`：新浪 HTTP 实际耗时（增量回源的真实代价）。
- `daily_bars_persist`：`daily_bars` 落库耗时（每票独立事务，注意是否重写全区间）。
- `minute_bars`：分钟线总入口。`outcomes` 里 `minute_bars` = 命中本地缓存；`gm_provider` / `baostock_api` = 回源；`missing_data:*` = **无数据且无负缓存，两轮遍历会各穿透一次**。
- `evaluate.strategies` / `evaluate.snapshot_lookup` / `evaluate.commit` / `evaluate.event_view`：评估循环内部四类累计耗时。
- 计数器 `counters`：`runtime_candidates` / `daily_bars_cached` / `evaluated_symbols` / `daily_bars_mem_cache_hit` / `predownload_symbols` / `market_events`。

#### 判定线（脚本已自动写入 risks/suggestions）

- `worker_stuck=true`：worker 卡住 → risks。注意它**不再阻塞结算**，但仍会挡住提现申请闸门（`evaluate_withdrawal_request_gate` 仍要求 worker 已结束）。
- `execute_daily_seconds > 1800`：**决策实时性受损**（第一优先级）→ risks，按 `steps_desc` 定位大头。
- `predownload_seconds > 900`：收盘后预热过长 → risks；只影响次日盘中缓存新鲜度，**不再推迟结算**。
- `sweep_settle_blocked_seconds > 300`：结算被下单段挡住超过 5 分钟 → risks（正常应为秒级，说明下单段异常长或门未释放）。
- `order_gate.orders_forced > 0` 或 `stale_reclaimed > 0`：下单与结算互斥失效过 → risks，必须核对当日 `capital_hold` / 背书告警。
- 15:45 后 active 会话仍无 `daily_perf`：埋点未生效（版本未发布或 `paper_trading_daily_perf_probe_enabled=false`）→ suggestions，当日不得给分步结论。
- **provider 调用桶静默全失败（2026-08-13 新增）**：任一 `calls.*` 调用桶 `outcomes` 里 error 类（含 `error` / `missing_data` 被异常路径击中的）计数 `≥ 100` 且 `error_ratio = 100%`（ok/missing 全为 0）→ **risks**。这是接口签名/返回结构漂移的典型信号（如 akshare `_em` 接口签名变更后逐票 TypeError/KeyError/ValueError）；看 `counters.symbol_supplement.*` 或对应 provider 调用桶，不要等耗时放大才发现。配套确认 `_call_with_retry` 的确定性异常短路是否生效（首次确定性失败后同接口当日应不再重试）。

#### 已实测的数据源基线（qh，2026-08-06 盘后，只读探测）

用于对照埋点结果，**不要重复探测**：

| 项 | 实测值 |
|---|---|
| 新浪 `stock_zh_a_daily` 串行 | 0.906s/票（p50 0.887 / p90 1.060 / max 1.355），成功率 100% → **1500 只 ≈ 23 分钟** |
| 并发 4 / 8 | 3.40 / 4.12 只每秒，均 100% 成功、无 429/重置 → **1500 只 @8 ≈ 6 分钟**；8 路单次耗时已从 1.15s 升到 1.93s（软拥塞，非硬限流）；16 路未测 |
| 新浪批量快照 `hq.sinajs.cn` | 200/400/800 只每批均满填不截断，800 批 0.21s → **1500 只 2 次请求、< 1 秒** |
| 快照 close vs 不复权日线 close | 偏差 **恒为 0**（30/30） |
| T-1 复权因子外推 hfq | 相对误差 p50 0.0005% / p90 0.0029% / max 0.043%；>0.1% 为 0 只 → **精度可接受** |
| 日线缓存实体 | 是 **Redis**（`get_disk_cache` 已是 Redis 别名），`daily_keys≈3336`、约 46MB、带 TTL；**没有本地磁盘日线目录** |

注意：复权因子外推**未覆盖当日除权除息（XR）标的**，XR 日必须回源拉 hfq 日线或用官方因子，不能用 T-1 因子。

#### 观测后如何更新方案（必须执行）

拿到首个完整交易日的 `daily_worker_perf` 后，按下列分支决策，并把结论写回本节：

1. **看 `execute_daily.steps_desc` 第一名**：
   - 若是 `preload.daily_bars_loop`，再看 `daily_bars.outcomes`：
     - `disk_cache+akshare_incremental` 或 `sina` 占多数 → 确认「当日 K 线逐票回源」是主因，执行 **P0-A：批量快照补当日 K 线**（1500 只 <1s，用 T-1 因子换算 hfq，XR 日特判）；次选 8 路并发（约 6 分钟）。
     - 绝大多数是 `disk_cache` 却仍很慢 → 瓶颈在 Redis 读或 DataFrame 处理，改查 `daily_bars.avg_ms` 与 `daily_bars_persist`，**不要**去动数据源。
   - 若是 `preload.score_events` → 事件 LLM 评分才是大头，重新评估批量/并发（此前判断其已是批量+预算受控，优先级低）。
   - 若是 `evaluate_symbols` → 看 `evaluate.*` 四个桶：`evaluate.commit` 大则提高 commit 批量；`evaluate.snapshot_lookup` 大则补索引；`minute_bars` 大则做负缓存 + 前置批量预取。
2. **看 `daily_bars_persist.seconds`**：若显著（比如超过 `daily_bars` 总耗时的 20%），落实「只写增量当日，不每票重写全区间」。
3. **看 `minute_bars.outcomes` 里 `missing_data:*` 的占比**：占比高则落实**分钟线负缓存**，消除 evaluate 与 predownload 两轮各穿透一次。
4. **验证 A+C 是否生效**（P0-B 已实施，本条改为验收）：当日 `settlement` 事件时间应落在 `execute_daily` 结束后的分钟级内，而**不是**预热线程结束之后；`sweep_settle_blocked_seconds` 应为秒级，`orders_forced` / `stale_reclaimed` 应为 0。任一不符 → risks 并回查下单门日志（`下单门…` / `结算让位于下单段`）。**不要删除预下载**——删了次日盘中会丢缓存。
5. 方案更新后再观测一天验证；确认收敛后再决定 `daily_perf_probe` 是保留常态化还是关掉开关。

#### 已执行方案的事后验收（按部署时间倒序，验收通过后标 ✅ 保留）

重要耗时/链路方案落地后，**必须在下一个交易日的 daily worker 跑完后逐项验收**，避免「部署即遗忘」。验收清单登记在此，巡检时按日期对照执行：

| 部署 | 验收交易日 | 验收点 | 状态 |
|---|---|---|---|
| **2026-08-13**：symbol_supplement 死链路下线 + `_call_with_retry` 确定性异常短路（镜像 `20260813-163852-1bf49c7`，根因见 `docs/harness/event-view-cold-fetch-elimination-plan-20260811.md` 2026-08-13 段） | **2026-08-14** | 见下 ①~④ | ⏳ 待验收 |

- **① 本次删除生效**：`steps_desc` 无 `symbol_supplement*`、`counters` 无 `symbol_supplement.*`、`calls` 无 `preload.symbol_supplement_events` 桶。
- **② 本次收益确认**：`execute_daily_seconds ≤ 900`（8-13 基线 2360.4，剔除 symbol_supplement 空耗 1550.8 后预期 ~810）。
- **③ 新 #1 瓶颈识别**：`evaluate_symbols` / `minute_bars` 对照 8-13 基线（595.9 / 562.7s）。8-13 分钟线 `outcomes` 无 `missing_data:*`，故本节「观测后如何更新方案」第 3 条「负缓存」分支**本批不适用**；真正大头是分钟线本地处理（`minute_bars` 562.7 − `minute_bars_gm` 221.4 ≈ 341s）+ evaluate/predownload 重复遍历 1545 标的，登记为下一轮优化项，**不要**误套负缓存方案。
- **④ 无行为回归**：`total_events` / `llm_ratio` 与 8-13 同量级（1452 / 28.99%）。三类事件源（management/shareholder/profit_forecast）自 akshare 1.18.53（2026-04-07 发布）起从未进入 `total_events`，删除后口径应不变；若 `total_events` 显著下降说明该链路曾实际喂入事件评分（通用 `compute_event_score` 读全量不按 source 过滤），需回查。

> 关联不变量复核（不重复登记，确认未回归即可）：`order_gate` 四项全 0（本节「判定线」已常态覆盖）、`last_settled_trade_date=2026-08-13`（「账户浮盈落袋治理 → 每日必做提醒」已常态化）。

### 账户浮盈落袋治理

`profit_sweep` 是账户级机制（**不可跨会话加总**）：把超出本金高水位的盈利从 sizing 视野里扣除，使其不再复利。设计文档 `docs/harness/profit-sweep-design.md`（§11 / §11.1）。

#### 现网状态锚点（2026-08-03 已更新）

- **D0 影子期已通过**（2026-08-03 交易时段 disabled / 无台账）。
- **Phase 1 已 enable**（同日收盘后）：`account_id=e32b5c33-8e8b-11f1-b33d-00163e022aa6`，`principal=100000.00`（会话初始本金），`sweep_ratio=0.5`，`sweep_trigger=2000`，`sweep_step=1000`，`profit_high_water≈102561`。
- **Phase 2 已 enable**（2026-08-05 首次结算确认后手动开启）：`paper_trading_sweep_realization_enabled=true`，首次 lockable_total=1000（已全部 sweep→withdraw）；后续巡检**以执行监控代替前置条件核查**，免重复勾选稳定清单。

#### 每日必做提醒（防漏）

巡检输出第 6 节与第 9 节**必须**覆盖下列检查，不得因 `not_enabled` 历史口径或 `lockable_total=0` 而省略：

1. **调度 settle 提醒（≥15:30 窗口）**
   - 读取 ledger：`status`、`last_settled_trade_date`、`capital_hold` / `locked_in_account`、`pending_realization`、事件流是否有当日 `settlement` / `sweep`。
   - **交易日 15:30 前**：写观察项「今日 ≥15:30 等待调度 settle；勿手工抢跑除非排障」。
   - **交易日 15:45 后**：
     - `last_settled_trade_date == 今日`：报告 settled / `lockable_total`（0 也要写清原因：未达 trigger 或自由现金不足等）；
     - 否则：**必须**写入 risks 或 suggestions「当日 settle 未完成」，并按下方启用后判定顺序查 `order_silence` / bridge / 变现在途。
   - **首次出现 `lockable_total>0` 的当晚**：额外 go/no-go——日志 `capital_hold` 应从 0 变为锁定额，买入 qty 应按 `effective_portfolio = total_assets − capital_hold` 缩小。

2. **Phase 2 执行监控**（已 enable，免重复前置条件核查）
    - 逐项检查下列执行不变量（全部通过写「Phase 2 执行监控通过」；任一项异常进 risks 并写具体缺项）：
      - [ ] `state` 非 `alarm_readonly` / `disabled`（否则结算停摆或配置回退）
      - [ ] `settlement_verification.target_swept_match=true`（锁定目标口径正确）
      - [ ] `sweep_amount_match=true` 且 `lockable_total>0` 有对应 `sweep` 事件（账实相符）
      - [ ] `realization.inflight_matches_occupied=true`（占用不变量未破坏）
      - [ ] `realization.pending_price_orders` 为空（无卡在 `reconcile_pending_price` 的订单）
      - [ ] `order_silence.silent=true` 或 `reason` 可解释（变现未成交时允许 `realization_open_orders`）
      - [ ] 盘中日志 `intraday_log_capital_hold_latest` 与台账 `capital_hold` 偏差 ≤ 1 元（仅盘中可验证）
    - 交易日 ≥15:30 还需确认当日 `settlement` / `sweep` 事件已产生（见第 1 条 settle 提醒）。
    - **首次 `lockable_total>0` 当晚**（已过）：盘中日志 `capital_hold` 由 0 → 锁定额、买入 qty 按 `effective_portfolio = total_assets − capital_hold` 缩小。

#### 阶段对照（历史）

| 阶段 | 日期口径 | 期望状态 | 巡检要点 |
|---|---|---|---|
| D0 影子 | 2026-08-03 交易时段 | 已完成 | 仅作历史；勿再要求 disabled |
| Phase 1 enable | 2026-08-03 收盘后已做 | `status=enabled`，principal=100000 | 若变回 `not_enabled`/`disabled`：推进回退风险 |
| enable 后结算 | 每个交易日 ≥15:30 | 见上「settle 提醒」 | 每日强制检查 |
| 提现 / 背书 | 2026-08-05 已完成 | request→confirm 闭环 | — |
| Phase 2 变现 | 2026-08-05 手动开启 | `realization.enabled=true` | 以执行监控代替前置条件核查 |

启用后按此顺序判定：

1. **`state=alarm_readonly`**：背书缺口，账户现金低于在账锁定额，结算已停摆。查是否有未登记的外部出入金；恢复后当日可重试结算。
2. **当日结算未完成**（交易日 15:45 后 `last_settled_trade_date != 今日`）：依次看 `order_silence.reason`
   - `local_open_orders` / `bridge_open_orders`：等订单终结；
   - `bridge_query_failed`：**保守停摆是设计行为**，先修 bridge，不要绕过；
   - `realization_open_orders`：见第 5 条。
3. **`settlement_verification.target_swept_match=false`**：锁定目标口径不符。脚本已用台账冻结的 `sweep_ratio/step/trigger` 重算 `floor(eligible_profit × ratio / step) × step`（未达 `trigger` 时为 0）并与事件实际值比对。不匹配属**资金口径缺陷**，须立即排查，不可放过。
4. **`sweep_amount_match=false`** 或有 `lockable_total > 0` 却缺 `sweep` 事件：锁定额账实不符 / 事件流不完整，同样是资金口径缺陷。
5. **`realization.pending_price_orders` 非空**：变现订单卡在 `reconcile_pending_price`，会持续破坏订单静默并**永久阻塞结算**。先 `POST /api/paper-trading/sweep/realization/reconcile`（不受开关与卖出窗口限制），仍不恢复再用 `/sweep/realization/force-close`（必填 note，且要求 bridge strict 查询已终态或确认订单不存在）。两个接口都已纳入下单门，撞上日级下单段时返回 **409「下单执行中」属预期行为，隔几十秒重试即可**，不要当成接口故障。
6. **`realization.inflight_matches_occupied=false`**：`realization_inflight` 必须恒等于未终态订单 `occupied_amount` 之和，破坏即资金占用错账。
7. **sizing 口径不一致**：`intraday_log_capital_hold_latest` 与台账 `capital_hold` 偏离超过 1 元 → 买入 sizing 可能没扣减锁定额，即锁定失效。非交易时段日志里没有该字段属正常。
8. **`realization.enabled=true`**：Phase 2 变现执行器已启用（预期状态）。出现异常时按第 1-7 条逐项排查；若 `state=disabled` 或 `alarm_readonly` 按第 1 条处理。

**首次锁定那晚的 go/no-go**（`lockable_total` 首次大于 0）除上述自动校验外，还要人工确认：盘中日志 `capital_hold` 由 0 变为锁定额、且买入 qty 相应缩小（`effective_portfolio = total_assets − capital_hold`）。

不需要动作的良性状态：

- `lockable_total=0.00`：账户盈利未达 `sweep_trigger`（本金 10 万时为 2000）或自由现金不足以按 step 锁定，**不锁定才是正确行为**——仍要在报告里写明，并保留 settle 已跑/未跑结论；
- `pending_withdrawal > 0`：有在途提现申请，需在次日 09:30 前 confirm 或 cancel，否则盘中窗口自动过期；
- `runtime_health.profit_sweep_settlement.last_result` 可能滞后于手工结算（调度器缓存），以 ledger / 事件流为准；
- 历史快照的投影五列长期为 NULL（无对应 settlement 事件），`snapshot_backfill_retry` 报 `no_missing_projection` 属已知噪音。

## 输出格式

按以下结构输出，缺失字段明确说明：

1. **总体结论**：是否可运行及最重要风险。
2. **Bridge 与 gm-api agent**：应用、bridge、终端 quote、账户、agent health/session/队列。
3. **模拟盘与候选池**：活跃会话、盘中心跳、订单、持仓、基础池/执行候选/运行池及数据源降级。若 `selected_session.is_active=false`，必须先声明"当前无 active 会话"。
4. **龙虎榜治理**：完成交易日唯一触发数、源样本、运行池 recall；明确是否具备调阈值前提。
5. **事件评分治理**：事件量、`llm_ratio`、fallback 比例和关键 score-method counts。
6. **账户浮盈落袋**（强制展开，禁止一句带过）：
   - 台账 `status` / `principal` / `capital_hold` / `locked_in_account` / `last_settled_trade_date`；
   - **settle 提醒**：15:30 前写“待调度”；15:45 后写“已 settle / 未 settle + 原因”；
   - 若有 `lockable_total>0` 首日：go/no-go；
    - **Phase 2**：列出执行监控逐项勾选结果；全部通过写「Phase 2 执行监控通过」；任一项异常写具体缺项并进 risks。
7. **StockDB 数据源**：分别报告本地 StockDB 和在线 MCP 镜像健康；MCP 部分同时给出 `verdict.status`、非空 `blockers`、镜像五步 checkpoint 落库状态（completed/retryable_failed 分布与 attempt_count）。
8. **本轮接入质量**：tick session 成员、协调器 `budget_seconds`/`cycle_holders`/超时/轮转/`outcome_counts.fresh`·`stale_rejected`、三类 hunt 缺数率、toxicity 可观测性限制、指数事件分布、`main_money_flow` 冻结成员与 V2（15:35 前后口径不同）。
9. **东方财富直连兜底**：`client_snapshot.counters.*.http_error`（RST 杀闸）、`money_flow_gap_fill` 命中率/耗时/`empty_anomaly`/`retryable`、tick `stale_rejected` 占比；命中杀闸时必须写明应关哪个开关。
10. **资源与动作**：先报根分区使用率（≥80% 进 risks）；Docker build cache / q-hunter 旧 tag 仅作观察；再列必须处理项与观察项；**浮盈落袋相关提醒必须落入本条**（settle 窗口 / Phase 2 执行监控）。
11. **日级 worker 耗时（观测期临时章节）**：先给 `execute_daily_seconds` / `predownload_seconds` / `sweep_settle_blocked_seconds` 三个数与 `order_gate` 的 `settlement_deferred` / `orders_forced` / `stale_reclaimed`，再列 `steps_desc` 前三名与关键桶的 `outcomes` 分布；最后按上文「观测后如何更新方案」给出本日应走的分支结论（含 A+C 验收）。观测收敛后本节随治理章节一并移除。

## 常见误判

- 行情接口成功不代表交易账户可用；交易连通性需看 Windows SDK / gm-api agent / 账户查询。
- 不要把所有未上龙虎榜标的视为数据缺失；它们是该策略的正常无信号。
- 不要再根据分钟快照累计的低 `triggered_ratio` 直接下调阈值。
- 不要因 `coverage_insufficient_count` 单项判断覆盖率；优先看源样本、执行候选交集和运行池 recall。
- 不要在未核查预热/lane/provider 状态前，把龙虎榜样本不足归因于策略阈值。
- 不要把 `itick=unavailable`、高 tick MISSING_DATA 或 `selection_filters_contract_degraded` 单独判为主链路阻断。
- 不要用单周期 `remote_fetches=0` 断言 tick 没有工作，也不要把 attempt 数当作成功数。
- 不要把 `liquidity_toxicity_alert` 未出现在 `avoid_hits` 解释为数据健康；当前无法从决策快照统计其完整缺数率。
- 不要把东财 `client_snapshot` 为空判为兜底故障：非盘中或 active session 尚未完成一个周期时不写入 manifest，`eastmoney_fallback.note` 已标注。
- 不要把 tick 协调器 `budget_exhausted` 直接判为异常：预取阶段（300 只/12 qps）出现属正常让路，只有评估阶段持续耗尽才调参。`budget_seconds` 偏离 25 才是 P1-N4 级故障。
- 不要用盘中决策快照冒充 V2：`main_money_flow` 正式日级证据必须等 15:35 之后的 `decision_snapshots`。
- 不要把 `empty_anomaly=true` 且 `retryable=false` 当成“缺口已完成”：那是把上游全空固化成 `empty_completed`，当晚不会再重试。
- 不要把 `counters.*.data_missing`/`empty_rows` 当作 RST 杀闸触发项：前者是标的退市/停牌的确定性结论，后者是该 host 无此能力，只有 `last_errors` 命中 `RemoteDisconnected`/`ConnectionReset`/`RST` 才关总闸；其余 `http_error`（SSL `Max retries exceeded`/超时）靠 host failover + 按域熔断吸收，降为 suggestion 观察。
- 不要用东财 tick 数据回答历史日请求：`stock/details/get` 无历史，`trade_date != 今日` 直接 MISSING_DATA 是设计门禁，不是缺陷。
- 不要把 StockDB MCP 镜像为空、陈旧、重试或熔断直接判为交易链路故障；先确认消费侧是否已按 `MISSING_DATA` 降级。
- 不要因缺少 Phase 0 连续 5 日探测证据阻止 MCP 现网启用；该证据仅作趋势观察。
- 不要把 `selected_session` 的权益/持仓当作当前账户状态——`is_active=false` 时它是历史已关闭会话，换账户后与当前 bridge 账户完全无关。
- 不要把 `lockable_total=0.00` 判为浮盈落袋失效；未达 `sweep_trigger` 或自由现金不足时不锁定才是正确行为——但仍须报告 settle 是否已跑。
- 不要把现网再写成「等待 D1 enable」：Phase 1 已于 2026-08-03 收盘后 enable（principal=100000）；若 ledger 非 enabled，按**回退/异常**处理。
- 不要因 Phase 1 已 enable 就默认可开 Phase 2；必须勾完稳定清单并在报告中提醒，**禁止自动打开** `paper_trading_sweep_realization_enabled`。
- 不要把已 enable 的 Phase 2 误判为「可能误开」去核查前置稳定清单；Phase 2 已于 2026-08-05 手动开启，巡检只做执行监控（state / target_swept_match / sweep_amount_match / inflight_matches_occupied / pending_price_orders / capital_hold 一致性）。
- 不要漏掉 ≥15:30 settle 提醒：交易日巡检无论盘中/收盘后都必须写 settle 状态。
- 不要把 Docker build cache 或 q-hunter 历史镜像单独判为阻断性资源风险：成功部署已自洁；资源阻断以根分区 ≥80% 为准，并区分非应用镜像/卷占用。
- 不要把 `predownload_seconds` 长直接判为「决策晚了」：交易决策和下单在 `execute_daily` 返回时已全部完成；预热已移出 worker 线程，**只影响次日盘中缓存**，不再影响结算时点。
- 不要再用「daily worker 仍在运行/卡死」解释当日未结算：结算门禁已换成下单门，未结算要按 `order_silence` / bridge 快照 / 台账状态 / 幂等日期逐项查。
- 不要凭 `daily_bars` 调用次数推断慢在哪：必须看 `outcomes` 来源分布——全是 `disk_cache` 说明没回源，此时优化数据源无效。
- 不要因为「新浪很慢」就默认限流：qh 实测串行 100% 成功、8 路并发也无 429，慢是**串行次数多**而非被限；结论以 `daily_bars_sina_http` 的 `count × avg_ms` 为准。
- 不要在日线链路里找本地磁盘缓存目录：`get_disk_cache` 已是 Redis 别名，日线缓存在 Redis 且带 TTL。
