---
title: "strategy-enablement-analysis.md"
---

<!-- 已于 2026-08-20 退役：StockDB 公共 MCP 全链路已下线，不再接入 q-hunter 主链。保留正文供历史追溯。 -->

# 策略启用与盘中接入事实状态

更新时间：2026-08-13

> 本文只回答两件事：策略在 registry 中是否启用，以及它是否真实进入模拟盘执行链并拿到所需数据。
> 权威注册状态以 `app/domain/strategies/registry.py` 为准；会话运行成员以创建时冻结的 `group_snapshot.members` 为准。
> source cooldown/upstream_status 与 Eastmoney fallback 已在 qh 运行态读回；在线 MCP `unknown/degraded/blocked` 仍按组件事实保留。全局页面把 unknown/degraded 归上游观察，blocked 仅在兜底证据不足时算主链风险。

## 1. 总览

当前注册表：**18 个内置策略 = 17 ENABLED + 0 EXPERIMENTAL + 1 DISABLED**。

| # | 策略 code | 状态 | 盘中执行 | 核心数据与边界 |
|---|---|---|---|---|
| 1 | `tail_execution_continuation` | ENABLED | 条件性 | `minute_bars`；仅 14:50~14:55；daily 跳过 |
| 2 | `opening_auction_continuation` | ENABLED | 是 | 日线 + 实时快照 |
| 3 | `hidden_accumulation` | ENABLED | 条件性 | `minute_bars` lane |
| 4 | `index_rebalance` | ENABLED | 是 | `events` lane；指数成分月末 diff 镜像 |
| 5 | `announcement_event` | ENABLED | 是 | 公告事件 + 关键词/LLM 评分 |
| 6 | `main_money_flow` | ENABLED | 否 | `money_flow`；只读本地镜像，绝无 MCP 直连；陈旧→MISSING_DATA（plan 2026-08-03 §5.1） |
| 7 | `northbound_flow` | DISABLED | 否 | 北向双源退役；实现类保留但不加载 |
| 8 | `dragon_tiger` | ENABLED | 是 | `dragon_tiger` lane，T-1 静态数据；AkShare 主源、镜像 shadow |
| 9 | `sector_leader_diffusion` | ENABLED | 是 | `sector_data` lane；龙虎榜软依赖（北向已按方案 B 移除） |
| 10 | `impact_sweep_recovery` | ENABLED | 是 | `tick_data`；daily 跳过 |
| 11 | `liquidity_crash_recovery` | ENABLED | 是 | `tick_data`；daily 跳过 |
| 12 | `intraday_execution_follow` | ENABLED | 是 | `tick_data`；daily 跳过 |
| 13 | `false_breakout_trap` | ENABLED | 是 | 日线 + 实时快照 |
| 14 | `high_distribution_divergence` | ENABLED | 条件性 | `minute_bars` lane |
| 15 | `crowded_momentum_terminal` | ENABLED | 否 | `intraday_executable=False`，仅 daily |
| 16 | `machine_oscillation_harvest` | ENABLED | 条件性 | `minute_bars` lane |
| 17 | `regulatory_risk_suppression` | ENABLED | 是 | `events` lane；hard exit |
| 18 | `liquidity_toxicity_alert` | ENABLED | 是 | `tick_data`；daily 跳过；缺数不升级 strict avoid |

结论：

1. registry 已不存在 EXPERIMENTAL 策略；`northbound_flow` 是唯一 DISABLED 策略。
2. 4 个 tick 策略已有独立实现并真实进入盘中评估链，不再是占位实现；ENABLED 表示链路已接入，不代表在线 MCP 当前健康，08-04 实时可用性须读取 `upstream_status/runtime`。
3. `index_rebalance` 已有真实事件输入并正式启用，不再依赖北向 lane 才能运行。
4. `ENABLED` 不代表旧 session 自动执行；冻结 session 只有 `group_snapshot.members` 中已有的成员。一般变更需新建 session；唯一现行例外是启动时对“当日日级流程尚未执行”的 active session 最小补入缺失 `main_money_flow` 成员/指纹及缺失安全门禁，不覆盖其它冻结参数。
5. `main_money_flow`（2026-08-03 新增）唯一消费 `money_flow_main` 因子，镜像闭源；
   该策略的 N+1 单票查询已由日级批次 `load_money_flow_batch` 消除（plan §5.5）。

## 2. Tick 策略真实消费链

### 2.1 调用链

```text
paper_trading_intraday
  → tick_data lane 可用时 allow_tick_fetch=True
  → evaluate_symbol_strategies
  → FactorContext.extra.tick_data_loader
  → TickDataCoordinator
  → ITickProvider
  → StockDB MCP get_ticks（优先）/ Eastmoney stock/details（仅当日 fallback）
  → compute_abr
  → 3 个 hunt + 1 个 avoid
```

`FactorCache` 保证同一标的同一轮策略评估只计算一次 `abr`，4 个策略不会各自重复拉取 MCP。

### 2.2 `TickDataCoordinator` 约束

- 协调器周期远程上限：300 次；日远程上限：72000 次。
- 正缓存 TTL：90 秒；负缓存 TTL：120 秒；命中时仍按 `latest_tick_ts` 重检 15 分钟滞后门禁。
- 单周期实际远程请求窗口预算：25 秒；周期开始最多 4 线程预取，仍受 Eastmoney 12 qps 进程级令牌桶约束。
- `stockdb_mcp_tick_daily_budget=2880` 是 MCP provider 的独立日预算，与协调器 72000 总预算分层；MCP 预算/403 不应连带禁用 Eastmoney fallback。
- 请求：同步请求级 timeout=4 秒，`max_retries=0`，无 ThreadPool 后台残留请求。
- client：协调器长期复用一个 `ITickProvider`；内部 tick client/session 与盘后镜像单例隔离。
- failure domain：tick 与 metadata/index/billboard/valuation/money_flow 等镜像 domain 的熔断、policy/429 冷却和自适应 pacing 相互隔离；最小请求间隔仍共享，日预算分为 tick 与非 tick 两类（`stockdb_mcp_tick_daily_budget` / `stockdb_mcp_daily_budget`）。
- source cooldown：provider 返回 policy_denied/domain_blocked/rate_limited/circuit_open 时，协调器进入数据源级冷却；冷却内其它 symbol 不调用 provider、不增加 cycle/day remote fetch、不新增 symbol 负缓存，已有正缓存仍可读。
- 可观测性：load guard 关闭 `tick_data` 与 MCP source cooldown 分层报告；observe HTTP 200 不代表 MCP healthy，新进程无时效内正向证据时 `upstream_status=unknown`。
- generation 轮转：每个 pass 按“已尝试”推进；成功、失败和正负缓存命中均可完成 attempt；
  `end_cycle` 根据 `_seen_this_cycle` 剔除已离开运行池的标的，避免坏标的或候选变化卡死轮转。

预算耗尽、source cooldown、轮转让路、超时、业务错误、日期不符或陈旧结果统一返回 miss，相关策略为 `MISSING_DATA`，不抛到模拟盘主链；`end_cycle()` 通过 `outcome_counts` 区分 policy_denied/source_cooldown/timeout/stale_rejected 等原因。

### 2.3 `abr` 契约

ABR 按后端使用两条确定性分支，禁止形态猜测：

1. Eastmoney `stock/details` 同时提供单笔 `trade_volume` 与方向 `bs`：剔除 `bs=4` 中性/集合竞价后，`bs=1/2` 直接作为主动买/卖，`volume_mode=eastmoney_incremental_bs`；
2. StockDB MCP `volume` 为日内累计量：tick 按时间升序，固定 `volume.diff().clip(lower=0).fillna(0)` 得区间量；有一档买卖价时优先靠档，否则用相邻价格变化近似，`volume_mode=stockdb_cumulative_diff`；
3. 两分支都必须有成交量，禁止用笔数冒充；总有效量为 0、字段不足或加载失败时返回 `MISSING_DATA/UNAVAILABLE`。

### 2.4 四个策略

| 策略 | 触发语义 | 缺数行为 |
|---|---|---|
| `impact_sweep_recovery` | 高 ABR + VWAP 结构恢复 | tick 或 `dev_vwap` 缺失 → MISSING_DATA |
| `liquidity_crash_recovery` | 高 ABR + 低振幅恢复 | tick 或 `amp_5` 缺失 → MISSING_DATA |
| `intraday_execution_follow` | 主动买优势 + VWAP 跟随 | tick 或 `dev_vwap` 缺失 → MISSING_DATA（北向软依赖已按方案 B 移除） |
| `liquidity_toxicity_alert` | 低 ABR + 高振幅阻断新仓 | tick 或 `amp_5` 缺失 → MISSING_DATA；`missing_data_escalatable=False` |

四者均为 `execute_in_daily_flow=False`，只在盘中且 `tick_data` lane 可用时评估。

## 3. `index_rebalance` 真实消费链

### 3.1 镜像生成

`StockDBMcpMirrorService.mirror_index()` 按指数代码读取：

- 当前月末 `get_index_weights`；
- 上月末与当前月末 `get_index_stocks`；
- 两个月末成分集合做确定性 diff，生成 `add/remove`；
- 写入 `index_constituent_events`。

任一端成分为空时不做 diff，避免把空列表误判为整指数调入或调出。

### 3.2 事件链注入

`EventDataProvider.merge_index_rebalance_events()` 在 daily 和 intraday 事件预加载中注入镜像事件：

- `event_type=index_rebalance`；
- add 分数 `+0.7`，remove 分数 `-0.55`；
- `score_method=index_constituent_mirror`；
- 不进入 LLM；
- `lookback_days=10`、`lookforward_days=0`，历史运行禁止读取未来事件。

通用 `event_score`、`risk_flag` 以及 `announcement_event` 的 score-method 健康度统计均排除调仓镜像事件。

### 3.3 策略行为

`compute_index_rebalance_score()` 只读取 `event_type=index_rebalance`：

- 调入事件映射后可形成正分；
- 纯调出或缺少有效方向评分时不触发 hunt；
- 无事件返回 0 分；
- 默认阈值 `rebalance_score_min=0.5`；
- `ret_20` 只作可选增强（2026-08-03 方案 B：移除北向加分，各最多 `+0.1` 改为 `ret_20` 方向加成）；北向不可用不影响该策略。

策略 `intraday_required_lanes=("events",)`，镜像读取失败或无匹配事件时保持 `NOT_TRIGGERED`，不阻断其它策略。

## 4. 盘中负载保护

| 禁用 lane | 影响 |
|---|---|
| `tick_data` | 临时移除 4 个 tick 策略，不调用 MCP |
| `events` | 临时移除 `announcement_event`、`regulatory_risk_suppression`、`index_rebalance` |
| `minute_bars` | 临时移除依赖分钟线 required lane 的策略 |
| `dragon_tiger` | 临时移除 `dragon_tiger` |
| `sector_data` | 临时移除 `sector_leader_diffusion` |
| `new_entries` | 继续评估，但禁止 OPEN/ADD，仅保留退出和减仓 |

`tick_data` 是 heavy lane；负载状态 open/half_open、provider timeout 或 deadline 余量不足时可被禁用。动态降载只影响本轮运行集合，不改变 registry 状态或策略组配置。

## 5. Session 冻结边界

- session 创建时冻结 `group_snapshot`、`strategy_fingerprints`、`provider_manifest` 和 action policy；其中 `provider_manifest.itick` 自 2026-11-04 起仅为能力启用标签，在正常完成的盘中周期刷新，不改变冻结成员与参数。
- registry 状态变化不会给已运行 session 自动添加成员。
- 要让现有策略组使用 4 个 tick 策略或 `index_rebalance`，需确保成员配置已包含且启用对应策略，并新建 session。
- MCP/tick 后端可用性只反映在运行 manifest 和策略结果中，不修改冻结成员。
