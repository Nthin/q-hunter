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

优先处理 `risks` 和 `suggestions`，再核查 `bridge`、`gm_api_agent`、`paper_trading`、`strategy_group`、`new_data_quality`、`p0_governance`、`profit_sweep`、`stockdb`、`stockdb_mcp`、`disk`。

## 核查顺序

1. **应用与交易链路**：`/health`、`/api/bridge/health`、Windows `/terminal/health`、账户快照、gm-api agent health/session/命令队列。
2. **模拟盘**：活跃会话、`last_intraday_tick_at`、调度阶段、最近订单异常、`submission_unknown` 比例。**先看 `selected_session.is_active`**——为 false 时说明当前没有 active 会话、巡检回落到了历史已关闭会话，其权益与持仓不代表现状。
3. **候选池与数据源**：基础池/执行候选/运行池数量、provider manifest、本地 StockDB 与在线 MCP 镜像。
4. **本轮接入质量**：`new_data_quality` 中的 session 成员、tick 协调器、三类 tick hunt 最新缺数率、指数事件与策略状态。
5. **龙虎榜与事件治理**：按下文口径解释 `runtime_health`，不要将累计分钟快照直接当作策略触发率。
6. **账户浮盈落袋**：检查结算、锁定额、sizing 与占用不变量。
7. **资源**：根分区、Docker 镜像和 build cache。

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
- 根分区使用率至少 80%，或 Docker build cache 至少 5GB：资源风险。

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

`current_runtime=null` 在收盘后重启、尚未完成新版本首个盘中 tick 时可以正常出现；下一个交易日 lane 完成后再核查。

### StockDB 在线 MCP 镜像治理

现网决策是**直接启用全部可生产启用维度**，不以 Phase 0 连续 5 日探测作为上线前置门槛。原因是相关现有源质量差、覆盖不足或恒缺失；MCP 不可用时由镜像、新鲜度和熔断护栏降级，不会阻断交易主链。

巡检脚本只读 `GET /api/system/stockdb-mcp-observe` 的本地镜像与历史状态，不发起在线 MCP 探测。必须**分别**报告本地 StockDB、在线 MCP 镜像新鲜度、在线 MCP runtime、tick coordinator，不得互相推断。

按以下顺序判断：

1. `config.stockdb_mcp_enabled=true`，且 `dimension_switches` 中 `money_flow/listed_date/billboard/valuation/index/st_check/industry_diag` 全部为 true；任一关闭属于配置风险。
2. **`upstream_status`**（observe 顶层独立字段）：`ok/degraded/blocked/unknown`。observe HTTP 200 **不等于**在线 MCP healthy；`blocked`（policy_denied / domain 冷却）必须进 risks；`unknown` 表示无时效内正向证据（新进程冷启动或历史成功已过期），不得推断 healthy，应进 suggestions；不得写成“继续观察宽窗补齐”。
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
7. `billboard`、`index_weights` 看镜像行数、最新日期与 lag；`valuation_diff.mcp_fill_stats` 看估值补空贡献。MCP 龙虎榜已启用镜像，但策略运行效果仍结合 `dragon_tiger.current_runtime` 的 recall 判断。
8. `money_flow_main` 的消费方是 `main_money_flow`（2026-08-03 ENABLED 并已迁入三个默认策略组）：镜像 fresh 时策略才有信号（正常为 `NOT_TRIGGERED`），镜像缺失/陈旧时策略 `MISSING_DATA` 是预期 fail-closed。
9. `verdict.status` 为 `pass` 才允许宣称镜像验收达标；`blockers` 非空时逐条排查。Phase 0 五日证据仅作趋势观察，**不作为**生产开关阻断项。
10. 每夜镜像五步 checkpoint 顺序：`index → listed_date → billboard → valuation → money_flow`；`completed` 落库后进程重启不重拉；预算分域 `daily_budget=5000`（非 tick）与 `tick_daily_budget=2880` 互不蚕食。
11. tick 只允许经 `TickDataCoordinator → ITickProvider`；source cooldown 内不耗 remote 预算；竞价和两融仍是研究入口。

本地 StockDB（Windows `stockdb.exe` 经 bridge）与在线 MCP 是两条独立链路：任一路径异常不得互相推断，也不得据此判定 gm-api 交易账户不可用。本地 08-04 热更新后服务不重启属正常路径，以 `/stockdb/health.data_asof_date` 与轻量查询验收。

### Tick 与指数调仓接入治理

`new_data_quality` 是本轮接入的主观察区：

1. 先看 `session_members`。active session 未包含 tick 策略或 `index_rebalance` 时，只能判“未进入该冻结会话”，不能评价数据源质量；调整成员后必须新建 session。
2. `tick.coordinator` 读取最新 `input_manifest.tick_data_coordinator`：核对 `remote_fetches/timeouts/day_remote_fetches`、`rr_registered/rr_attempted_this_pass/rr_deferred/rr_pass_id`、`cache_size` 与 12 次/周期、2880 次/日契约（正缓存 900s 稳态约覆盖 180 只运行池标的）。
3. `remote_fetches=0` 不必然异常，可能是正负缓存命中或 generation 让路；结合 `cache_size`、`rr_*` 和三类 tick hunt 状态判断。预算耗尽、超时或 `tick_data` lane 被禁用时，相关策略 MISSING_DATA 是预期 fail-closed。
4. `tick.latest_hunt_status` 按今日每标的最新决策统计 `impact_sweep_recovery`、`liquidity_crash_recovery`、`intraday_execution_follow`。样本至少 5 且 MISSING_DATA ≥80% 判数据质量/覆盖偏低，但不扩大为模拟盘主链故障。
5. `liquidity_toxicity_alert` 的非触发 MISSING_DATA 不写入 `avoid_hits`，脚本不能给出完整缺数率；只按 lane、协调器和是否误升级 BLOCK/EXIT 判断，禁止伪造“4 策略完整缺数率”。
6. `index_rebalance.mirror` 应检查 `index_constituent_events` 行数、新鲜度；`latest_event_distribution` 只允许 add/remove。无事件时策略应为 NOT_TRIGGERED；出现 MISSING_DATA 才查事件注入/因子异常。
7. `index_rebalance` 的 TRIGGERED 比例不能单独代表质量；同时报告最新事件日期、指数数、标的数、add/remove 分布及 session 是否真实启用。

### 事件评分治理

- `env=prod` 且 `llm_enabled=False`：风险；理论上启动应被阻断。
- `total_events >= 100`、`llm_ratio < 30%` 且 `legacy_fallback_ratio > 40%`：检查 LLM 配置、调用预算和失败原因。
- `llm_budget_exceeded_keyword` 占比超过 30%：评估将 `llm_call_budget_per_run` 从 200 提高至 400。
- `llm_call_failed_keyword` 突增：先检查 LLM 服务/API 配置，不要直接调预算。
- `keyword_neutral` 占比较高不必然是异常；结合 `event_type_counts` 判断公告本身是否以中性事件为主。

### 账户浮盈落袋治理

`profit_sweep` 是账户级机制（**不可跨会话加总**）：把超出本金高水位的盈利从 sizing 视野里扣除，使其不再复利。设计文档 `docs/harness/profit-sweep-design.md`（§11 / §11.1）。

#### 现网状态锚点（2026-08-03 已更新）

- **D0 影子期已通过**（2026-08-03 交易时段 disabled / 无台账）。
- **Phase 1 已 enable**（同日收盘后）：`account_id=e32b5c33-8e8b-11f1-b33d-00163e022aa6`，`principal=100000.00`（会话初始本金），`sweep_ratio=0.5`，`sweep_trigger=2000`，`sweep_step=1000`，`profit_high_water≈102561`。
- **Phase 2 仍关**（`paper_trading_sweep_realization_enabled` 默认 false）；满足条件前**每次巡检都要提醒尚未开启**，满足后**必须在结论中显式提醒可评估开启**。

#### 每日必做提醒（防漏）

巡检输出第 6 节与第 9 节**必须**覆盖下列检查，不得因 `not_enabled` 历史口径或 `lockable_total=0` 而省略：

1. **调度 settle 提醒（≥15:30 窗口）**
   - 读取 ledger：`status`、`last_settled_trade_date`、`capital_hold` / `locked_in_account`、`pending_realization`、事件流是否有当日 `settlement` / `sweep`。
   - **交易日 15:30 前**：写观察项「今日 ≥15:30 等待调度 settle；勿手工抢跑除非排障」。
   - **交易日 15:45 后**：
     - `last_settled_trade_date == 今日`：报告 settled / `lockable_total`（0 也要写清原因：未达 trigger 或自由现金不足等）；
     - 否则：**必须**写入 risks 或 suggestions「当日 settle 未完成」，并按下方启用后判定顺序查 `order_silence` / bridge / 变现在途。
   - **首次出现 `lockable_total>0` 的当晚**：额外 go/no-go——日志 `capital_hold` 应从 0 变为锁定额，买入 qty 应按 `effective_portfolio = total_assets − capital_hold` 缩小。

2. **Phase 1 稳定 / Phase 2 开启条件提醒**
   - 每轮根据 ledger + 事件流勾选（全满足才提示「可评估开启 Phase 2」；缺任一项写「Phase 2 仍不可开 + 缺项」）：
     - [ ] 台账 `status=enabled`（非 `alarm_readonly` / `disabled`）
     - [ ] 至少 1 次正常日终 settle（含 `lockable_total=0` 的正确不锁定）
     - [ ] 提现状态机在有锁定额后可证：request → confirm/cancel/expire 之一，或明确尚未有锁定额故暂缓
     - [ ] 背书路径可证：出现过 `alarm_readonly` 后恢复重试，或现网无异常占用且护栏路径无故障
     - [ ] `realization.enabled=false` 仍为期望（未误开）
     - [ ] 与 Phase 1 enable **非同日**；首次 Phase 2 建议小额缺口 / 低日变现上限
   - **禁止**在未勾全时把 Phase 2 写成下一步必做；**禁止**自动改 `.env` / 打开 `paper_trading_sweep_realization_enabled`——仅提醒，等人确认。
   - 若 `realization.enabled=true` 且上述条件未满足：**立即**标风险「Phase 2 可能误开」。

#### 阶段对照（历史）

| 阶段 | 日期口径 | 期望状态 | 巡检要点 |
|---|---|---|---|
| D0 影子 | 2026-08-03 交易时段 | 已完成 | 仅作历史；勿再要求 disabled |
| Phase 1 enable | 2026-08-03 收盘后已做 | `status=enabled`，principal=100000 | 若变回 `not_enabled`/`disabled`：推进回退风险 |
| enable 后结算 | 每个交易日 ≥15:30 | 见上「settle 提醒」 | 每日强制检查 |
| 提现 / 背书 | 有锁定额后尽快 | 状态机与 alarm 可证 | 未完成前不宣称 Phase 1 稳定、不开 Phase 2 |
| Phase 2 变现 | Phase 1 稳定后单独决策 | 默认 false | 条件满足才提醒评估开启 |

启用后按此顺序判定：

1. **`state=alarm_readonly`**：背书缺口，账户现金低于在账锁定额，结算已停摆。查是否有未登记的外部出入金；恢复后当日可重试结算。
2. **当日结算未完成**（交易日 15:45 后 `last_settled_trade_date != 今日`）：依次看 `order_silence.reason`
   - `local_open_orders` / `bridge_open_orders`：等订单终结；
   - `bridge_query_failed`：**保守停摆是设计行为**，先修 bridge，不要绕过；
   - `realization_open_orders`：见第 5 条。
3. **`settlement_verification.target_swept_match=false`**：锁定目标口径不符。脚本已用台账冻结的 `sweep_ratio/step/trigger` 重算 `floor(eligible_profit × ratio / step) × step`（未达 `trigger` 时为 0）并与事件实际值比对。不匹配属**资金口径缺陷**，须立即排查，不可放过。
4. **`sweep_amount_match=false`** 或有 `lockable_total > 0` 却缺 `sweep` 事件：锁定额账实不符 / 事件流不完整，同样是资金口径缺陷。
5. **`realization.pending_price_orders` 非空**：变现订单卡在 `reconcile_pending_price`，会持续破坏订单静默并**永久阻塞结算**。先 `POST /api/paper-trading/sweep/realization/reconcile`（不受开关与卖出窗口限制），仍不恢复再用 `/sweep/realization/force-close`（必填 note，且要求 bridge strict 查询已终态或确认订单不存在）。
6. **`realization.inflight_matches_occupied=false`**：`realization_inflight` 必须恒等于未终态订单 `occupied_amount` 之和，破坏即资金占用错账。
7. **sizing 口径不一致**：`intraday_log_capital_hold_latest` 与台账 `capital_hold` 偏离超过 1 元 → 买入 sizing 可能没扣减锁定额，即锁定失效。非交易时段日志里没有该字段属正常。
8. **`realization.enabled=true`**：Phase 2 变现执行器已启用。仅当 Phase 1 稳定清单勾全后才可预期为 true；否则立即确认是否误开。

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
   - **Phase 2**：列出稳定清单勾选结果；未满足写缺项，满足写「可评估开启 Phase 2（需人工确认，勿自动开）」。
7. **StockDB 数据源**：分别报告本地 StockDB 和在线 MCP 镜像健康；MCP 部分同时给出 `verdict.status`、非空 `blockers`、镜像五步 checkpoint 落库状态（completed/retryable_failed 分布与 attempt_count）。
8. **本轮接入质量**：tick session 成员、协调器预算/超时/轮转、三类 hunt 缺数率、toxicity 可观测性限制、指数事件分布与策略状态。
9. **资源与动作**：磁盘、Docker、必须处理项和观察项；**浮盈落袋相关提醒必须落入本条**（settle 窗口 / Phase 2 可开或不可开）。

## 常见误判

- 行情接口成功不代表交易账户可用；交易连通性需看 Windows SDK / gm-api agent / 账户查询。
- 不要把所有未上龙虎榜标的视为数据缺失；它们是该策略的正常无信号。
- 不要再根据分钟快照累计的低 `triggered_ratio` 直接下调阈值。
- 不要因 `coverage_insufficient_count` 单项判断覆盖率；优先看源样本、执行候选交集和运行池 recall。
- 不要在未核查预热/lane/provider 状态前，把龙虎榜样本不足归因于策略阈值。
- 不要把 `itick=unavailable`、高 tick MISSING_DATA 或 `selection_filters_contract_degraded` 单独判为主链路阻断。
- 不要用单周期 `remote_fetches=0` 断言 tick 没有工作，也不要把 attempt 数当作成功数。
- 不要把 `liquidity_toxicity_alert` 未出现在 `avoid_hits` 解释为数据健康；当前无法从决策快照统计其完整缺数率。
- 不要把 StockDB MCP 镜像为空、陈旧、重试或熔断直接判为交易链路故障；先确认消费侧是否已按 `MISSING_DATA` 降级。
- 不要因缺少 Phase 0 连续 5 日探测证据阻止 MCP 现网启用；该证据仅作趋势观察。
- 不要把 `selected_session` 的权益/持仓当作当前账户状态——`is_active=false` 时它是历史已关闭会话，换账户后与当前 bridge 账户完全无关。
- 不要把 `lockable_total=0.00` 判为浮盈落袋失效；未达 `sweep_trigger` 或自由现金不足时不锁定才是正确行为——但仍须报告 settle 是否已跑。
- 不要把现网再写成「等待 D1 enable」：Phase 1 已于 2026-08-03 收盘后 enable（principal=100000）；若 ledger 非 enabled，按**回退/异常**处理。
- 不要因 Phase 1 已 enable 就默认可开 Phase 2；必须勾完稳定清单并在报告中提醒，**禁止自动打开** `paper_trading_sweep_realization_enabled`。
- 不要漏掉 ≥15:30 settle 提醒：交易日巡检无论盘中/收盘后都必须写 settle 状态。
