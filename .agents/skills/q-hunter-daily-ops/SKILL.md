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
6. 不检查磁盘、Docker build cache、容器大小等资源维度；为确认代码生效可以读部署版本、镜像标识与启动时间，不能把标签当作行为一致性证明。
7. 盘中运行（连续竞价时段）时必须额外执行「预取生效性与周期预算挤压」专项，并报 `data_source_quality.tick.prefetch_effect` 整块与 `verdicts` 结论。
8. 盘中同步报 `minute_bars_cache_effect` 和分阶段耗时。缺回显先标未知并核对部署/完成周期；跨实例生效以 `cross_instance_hits` 和真实独立实例调用序列为证。旧 `provider_instances>1 && hits>0` 只是间接线索。废止固定20%/30% miss阈值，必须匹配标的、桶、调用频率及统计窗口。ratio正常不能否定partial。

9. 必须区分实现违约、输入错误、策略优化和证据不足；沿用批准政策，不把亏损或未满horizon自动判误卖。新的政策变更先写现有方案。
10. 新版本读 `runtime_versions` / `config_generation`：配置、行为源码、数据源码、部署分别核对；旧数据源码未知不反填当前版本。行情有最新价不证明昨收/复权正确，检查 `intraday_bars_stats.price_alignment_missing` 和决策 `market_data_quality`。
11. 报价缺字段按 `quote_price_quality` 与 `intraday_bars_stats.quote_price_fields_missing_details` 逐标的判读：只有当日源端明确停牌状态才能正常排除，零成交/零OHLC不能推断停牌；旧快照只有计数时原因未知，不按停牌反填。盘后继续显示最后完成周期及时点，不能因离开交易窗口隐藏未知缺字段。所有缺字段仍拒绝伪造OHLC，独立期限退出接线不变，不承诺停牌可卖。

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
- 订单分两个分母读：`orders.recent_counts` 是最近十笔，分别报本地价格拒绝、券商拒绝、成交、排队及撤单中；`orders.open_orders` 扫**全会话**，更早的在途、送达不明和未识别状态也要列出。`query_ok=false` 是未知，不是零笔；已成功查询的空列表才是零。最近十笔送达未知超过 5% 另报比例，不用该比例覆盖尚未确认的个单。
- `price_checks` 只对近期有价格争议的本地拒单取证：按同股、真实上一交易日的**未复权**收盘、订单的限幅及最小报价单位核算。合法整分被拒才报误拒；确实越界或非合法分档是正常拦截；日历、价格或限幅缺证标未知。不得试单，也不把“合法申报”解释为“一定成交”。
- 当日买入持仓 `sellable_quantity=0` 通常是 T+1 正常状态，不得误判为仓位异常。
- 读 `trading_business.entry_gate`：`entry_slot`（占用/上限/`query_ok`）、`config_generation_id`、`open_window_buy_budget_state`（早段 1/5 现金基数）和 `limit_up_hold_cancel.max_age_seconds`。上限、冷却和早段预算一律以当前冻结代际回显为准，不沿用文档里的旧数（10 只/10%/冷却1 是 `gen-0006` 之前的旧代际）。
- 涨停排队买单（T8a）：带 `limit_up_buy_hold` 的未终结买单排队满 30 分钟会被真实撤单，盘中周期完成后 `limit_up_hold_cancel.max_age_seconds` 应为 1800；部署后首个盘中周期前或非盘中为空不判故障，盘中周期已完成仍缺失才是回显链路问题。排队本身不是故障。以最近完成周期为时点；超过时限仍在途时核对同单撤单受理及券商终态。`pending_cancel` 不是已撤，取不到排队标志不能称普通单。撤单后该股仍有持仓或其他在途买单，继续占一个名额是正常的。

### 候选池与市场范围

- 报告基础池、执行候选、运行池、持仓数、快照交易日和是否 stale。
- 主 universe 只允许 `sh_main` / `sz_main`；创业板、科创板、北交所不应进入主链路。
- `candidate-summary` 不可用或全量接口超过 20 秒进入必须处理。
- `selection_filters_contract_degraded` 可作为数据降级观察；只有主链 provider `unavailable` 才进入必须处理。`provider_manifest.itick` 是能力启用标签：`active` 仅表示正常启用，不证明实时质量；旧快照固定 `degraded` 也不单独形成观察项。真实 tick 质量按最近完成周期的有效数据、错误与新鲜度判断。
- 字段契约需报告 ready/degraded 数量、覆盖率和 execution prefilter 状态，不能只报候选数量。
- 必报 `market_cap_note_consistency`：候选池 `notes` 里的市值覆盖计数必须与 `market_cap_coverage_summary` 完全一致（旧实现用未过滤股票列表全量作分母，生产实例曾出现 notes 3197/5572 vs summary 3044/3044，属同一接口两套口径）。`consistent=false` 为**必须处理**；`coverage_note_count>1` 为观察（同一次重算未去重）。
- 快照由调度器在**交易日 09:20 前的预热窗口**写入，当日 15:35 日级执行命中当日快照时不重写；因此候选池生成逻辑的修复要到下一个交易日盘前预热后才体现，当天旧快照仍会显示旧文案，不得当作修复未生效。

## 三、数据源质量

核对 `data_source_quality`，按生产依赖分别判断，不得互相替代。

### 本地 StockDB

生产只检查 Windows bridge 本地 StockDB：

- `/stockdb/health.available=true` 只表示端口可达。`data_probe_ok=false` 必须处理，按 `probe_results` 分列超时、未启动、无行、日期无效、错票与其他失败；部分成功时截至日只代表成功样本。旧版无字段为未知。单票超时看 `probe_timeout_seconds`，客户端健康检查至少等 30 秒，交易取数超时不变。
- `freshness_status=stale` 或 `trade_day_lag>2`：必须处理。
- 固定历史日线只作连通、格式和复权标记检查；有数据且 `actual_adjust=none/raw` 不等于当前委托昨收正确，也不能证明策略使用了该源。
- share-info 必须包含 total_share/float_share；batch 失败进入观察。
- 报告 `data_asof_date`、lag、freshness、日线/股本/批量探针结果。
- 不检查公共在线 MCP；若生产配置重新出现 `stockdb_mcp_*`，按配置回退风险处理。

### 同一已完成周期的策略输入

读 `data_source_quality.completed_cycle_inputs`。按同一完成轮列出周期 ID、起始预算、切片前后数量、实评数、同分钟实际写入、去重跳过、非持仓落库数、截断原因和下一预算。`in_flight_started_at` 非空说明又有新轮开始，不能把新轮的 `runtime_candidate_count`、耗时或负载与上轮实评拼接，也不能据单点推断全天。

只有会话、周期 ID、开始/完成时点匹配，且同分钟读回行数等于写入数、实评数等于写入加去重，才报 `observed`；它只表示对账一致，是否评全另看 `evaluation_status`。无目标、停牌排除、截止截断和其他未评全分列。无法匹配的旧版在途快照、异常或读取失败标未知，不能拿固定历史探针或别的周期填零。

- 公告分「已查并确认无事件」「已确认有事件」「未覆盖」「字段未知」；仅按实际落库决策统计。须有巨潮对应市场完整页或交易所完整日截面，深市后台补页在途或分页中断时保留已知公告但不确认无公告。
- 逐笔可用、不可用、未知数之和必须等于同轮实评数。写入行读决策，去重标的读 `candidate_progress.deduped_tick_available`，旧记录无证据计未知，不沿用上轮值。空仓后恢复看首条非持仓决策，不用探测预算或预取命中当成实评。盘后全池目标日价格覆盖为零须单列告警，并按早先任务原件核对逐票来源。
- 换手分列报价中实际字段来源、成帧缺失计数及旧版本 T−1 回落计数。无计数不反填零，不拿昨日值冒充当日值。
- 龙虎榜报策略实际榜单日（T−1）、报表、原始行数、多日披露/重复/未知期间及单日有效标的数。原始披露行数、有效单日股票数和运行池召回率不是同一个分母。

### 东方财富直连

- 当前允许的 push 行情 host 仅为 `push2test` / `push2delay`；其他 push2 系 host 不得恢复。
- `last_errors` 命中 `RemoteDisconnected`、`ConnectionReset` 或 `RST`，以及累计http_error：仅作为带原周期完成时点的历史观察，不直接加入blocked/must_handle。它们不证明当前仍失败，也不证明已被备用host/熔断吸收。当前HTTP不可用、调度异常和周期有效数据按各自证据独立判读；需要开关/部署变更另行授权。
- 普通 SSL/超时类 `http_error` 由 host failover 与按域熔断吸收，进入观察；同时报告备用 host 命中和 breaker 状态。
- `empty_rows`、`data_missing` 不属于 RST 杀闸条件。
- tick 的过期拒绝（`stale_rejected`）比例较高：属东财在线快照源分片滞后触发 15 分钟门禁正常 fail-closed 降级，仅列入 `observe`，不得写入 `must_handle` 或判 `blocked`；须结合本周期正缓存 `cache` 与 `fresh` 合计有效数核对，不能拿不含正缓存的 `stale_rejected / (fresh + stale_rejected)` 冒充全池不可用比例，也不能据此自动关闭 tick 数据源或把缓存跳过算成外部延迟。

### Tick 数据

- 能力状态与质量分开：`provider_manifest.itick=active` 只表示两个东财开关均开启，不是质量 PASS；旧快照 `degraded` 不单独告警。请求级有效逐笔仍为 `DEGRADED` 且可用，失败/过期仍为 `MISSING_DATA`；不能将前者直接计入缺数。
- 标签刷新须核对部署版本与周期：新版本下新会话直接记录新口径，已有运行会话在下一个正常完成盘中周期持久化刷新；暂停/关闭会话保留旧值。未部署或尚未完成周期时仍见 `degraded` 不代表新逻辑失效，不重建会话或手改历史数据。裁决见 `docs/datasource/stockdb-mcp-retirement-plan-20260820.md` §6。
- active session 必须真实包含四个 tick 策略成员；缺失时说明当前未进入运行链路。
- 协调器固定契约：每周期 300、每日 72000。正缓存 / 负缓存 TTL、远程窗口预算、预取线程数一律以 manifest 实际回显值为准（2026-10-16 实测 90s / 120s / 25s / 4），不得仅凭本文件或文档声明推定；不一致时报实际值并进入观察。
- 必报 `cache_ttl_seconds`、`negative_cache_ttl_seconds`、`prefetch_workers`、`budget_seconds`、`cycle_holders`、`day_remote_fetches`、timeouts、轮转字段、cache_size 与 outcome_counts。
- 必报 `prefetch_calls` / `prefetch_symbols` / `prefetch_hits`，区分未调用、没有目标、通道禁用、成功数据和全失败；不能把调用过等同有效。
- `fetch_attempts`（旧`remote_fetches`）是provider尝试，不是真实HTTP请求。必报 `http_requests`、`http_request_unknown_attempts`、`provider_error_counts`及源冷却剩余时间；未知不是0。熔断`breaker_open`可同时出现尝试1、HTTP0，属于源保护跳过。
- 读 `data_source_quality.tick.quality_assessment`：分开报告「本轮新远程请求过期比 `remote_stale_ratio`」与「计入正缓存后的过期比 `effective_stale_ratio_with_cache` / 本周期有效结果 `usable_outcomes = fresh + cache`」。正缓存（90s，读取时仍复检 15 分钟滞后门禁）与负缓存（120s）TTL 错位时，好票走 `cache` 不计入 `fresh`，禁止脱离 `cache` 定性全池无有效 tick。
- `last_upstream_failure_at` / `last_upstream_error_type` / `last_upstream_error_message` 为进程单例跨周期保留的最近一次单票或域异常记录（`begin_cycle` 不清零，单票偶发 4s 超时也会更新），**不能据此判定当前周期仍在失败或否决恢复**。复核是否恢复只看当前完成周期：`source_cooldown_remaining_seconds == 0`、东财 `breakers.tick.open == false`、本周期 `provider_error_counts` 及 `usable_outcomes > 0`；满足时即便 `last_upstream_failure_at` 更新到当日较近历史时点，也必须关闭或不再保留由 tick 上游引发的待复核项。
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
- 护栏回显：`budget_seconds`、`fetch_elapsed_seconds`、`cycle_duration_seconds`、`deadline_ratio`、`ewma_duration_seconds`。按同一完成轮对照 `worker_profile` 的提交后线程耗时、忙跳分钟和预算修正；缺同轮证据不能判无漏调。`history_preparation_budget` 是历史补取到限，区别于委托预留。缩池时核对 `rr_advanced_on_shrink`、`rr_deferred` 和策略实际逐笔输入；分钟换桶看相邻轮计数差与本轮 `prefetch` 消费，不拿累计命中率当本轮收益。
- 负载上下文：`candidate_count_before_budget`、`candidate_count_after_budget`、`candidate_budget`、`next_candidate_budget`、`intraday_load_state`、`intraday_load_reason`、`load_shed_applied`、`partial_evaluation`、`tick_lane_disabled`。
- 预算消耗：`budget_exhausted`、`prefetch_skipped`、`day_remote_fetches` / `max_fetches_per_day`。

判定由实际脚本 `assess_tick_prefetch` 同源生成，分四维，任何维度缺字段均保留 unknown：

| 维度 | 判断 |
| --- | --- |
| 调用 | `prefetch_calls>0`只证明调用过；为0先核对是否有目标标的、是否禁用；字段缺失不能当0 |
| 有效数据 | 必须有正缓存或fresh有效结果；全部error/negative_cache/source_cooldown不能PASS；部分可用单列partial |
| 预算 | 按实际budget、elapsed、outcome判断；耗尽/跳过不直接证明预取挤压评估；25s 软上限收手且无调度 partial/降载/越界时仅记 observe |
| 负载 | 独立检查 partial、降载、熔断与周期超时。部分评估原因读 `partial_evaluation_reason`，不要用一般运行状态解释中止。 |

- 四维有证据且正常才可报告本周期PASS；不是全天通过，更不是收益验收。没有目标策略可标调用不适用，但不能屏蔽整体降载。
- `cycle_duration>=0.85×interval`仅为耗时观察线，不能宣称必然连续3次触发熔断。负载守卫以实际partial/overrun等分支为准；overrun阈值读运行配置。
- `prefetch_hits=0`不等于调用故障，但全失败也不能说预取生效。缓存命中含复用已有正结果，与真实HTTP成功率分开。
- 按龙虎榜重排后的名单查预取；预取与日线准备重叠，不能相加推算总耗时。对照 `warmup.history`、`warmup.tick_wait`、`events.fetch`、`events.score` 和进入评估的时点。`tick_prefetch_failed` 非零说明预取启动或执行失败；不能机械用50%判覆盖故障。
- `deadline_reserved_for_orders` 表示为下单留时间，本轮仍是部分评估，不是预取故障。持仓得到评估、无超时且下一充足轮恢复，不报故障；有证据的持仓漏评、同范围下一充足轮仍缺票、实际超出周期或真实降载要单报。本机仅缓存待复核周期；两次采集不相邻、期间有成交或持仓/评估证据不全，不宣称已恢复或漏评。
- 候选池收敛不等于负载降级；未评估策略也不等于调度 partial。必须读相应回显，不能互相代替。
- 计数仅属于上一完成周期（或明确的stats_since累计窗口），非盘中快照不能当成当前/全天数据。日报比例按实体去重，决策行与周期数不得混写。
- 新决策 `detail.tick_data_quality` 保存实际outcome、请求时间、query_info、负缓存原始outcome/原因/年龄及轮转信息；按标的×周期归因，再与分策略MISSING_DATA对照。`query_info`保留原始provider查询信息；缓存命中复用其中的HTTP数，不代表本次缓存读取又发了HTTP，禁止按决策逐行累计，实际HTTP总量仍读协调器transport计数。`provided`/`external_loader`的可用性未知不可判成功。常规tick与预取专项同一结论只汇总一次，不能把预取及重复缓存访问总数当缺数股票数。

### 当前无生产写入的数据

- `main_money_flow` 当前无可用生产输入时按 MISSING_DATA fail-closed，属于预期状态，不进入动作清单。
- `index_rebalance` 事件表当前无生产写入方；无新事件时策略应为 NOT_TRIGGERED。只有非法 action 或策略出现 MISSING_DATA 才进入动作。

## 四、策略与事件健康

核对 `strategy_health`：

### 龙虎榜

按最近完成交易日的日级唯一标的统计：

- 报告最近各日 `unique_evaluated`、`unique_triggered`、源样本量和 current_runtime。
- 任一近期交易日 `max_cross_section_sample_count<30`：先查 AkShare/Eastmoney、缓存和 lane，不调整阈值。
- 核对真实榜单日（策略T-1）、`provenance` 的来源/`report_name`/`fetched_at`/分页信息，以及 `paper_trading_dragon_tiger_premarket_refresh`。11-13已证实11-10早期缓存25只、同报表后续51只，11-11早期缓存38只、后续75只：超过30或对已加载榜单recall=100%都不能证明源完整。两源必须比较同一报表；旧缓存来源/时间未知不反填。盘前强制刷新及错过窗口后的跨日复核成功，才可确认消费了新快照；失败不自动调参或停盘。
- `runtime_priority_recall<90%`：运行预算丢失有效候选，必须处理。
- `top_signal_recall<90%`：运行预算丢失高分信号，必须处理。
- 只有最近连续 3 个完成交易日源样本正常、两项 recall 正常、且触发数均小于 5，才可观察是否将 `min_cross_section_pct` 从 0.85 调至 0.80。
- 近 24h 日志命中“龙虎榜 T-1 拉取失败/加载异常”进入必须处理；“榜单为空”只作观察。

### 事件评分

- `env=prod` 且 `llm_enabled=false`：必须处理。
- `total_events>=100`、`llm_ratio<30%` 且 `legacy_fallback_ratio>40%`：观察 LLM 配置、预算与失败原因。
- `llm_budget_exceeded_keyword` 占比 >30%：观察是否需要调整预算。
- `llm_call_failed_keyword` 仍以样本 ≥100 且占比 >10% 判累计超线。模型已启用、最后一次回退评分之后有带真实响应时间的成功事件、最近成功严格晚于最后回退及最近 401，且无待核实的认证拒绝，才把历史超线降为观察。缺时序、同一时点或后面又失败，不得用之前的成功证明恢复。未恢复的 401 不等样本门槛，优先列必须处理；同一故障只报一次，先核查服务、凭证和网络，不调预算。
- 报告 `strategy_health.llm_failure_assessment`、总样本、各评分方式占比与计数、最后回退评分时点、后续真实成功数与最近响应时间。只看窗口内最近 5,000 条（`sample_truncated` 标记截断）；统计的是事件数，不是 HTTP 次数。旧记录缺原因不能倒推 401，评分时点不是失败的 HTTP 时点；确认后续已有成功不等于所有请求均成功。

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

`lockable_total=0` 可能是总资产低于本金、已完成既有 sweep 或自由现金不足，不得单独判故障。触发线与锁定比例已停用：高水位超过本金的部分按 `sweep_step` 全额锁定，台账里的 `sweep_ratio=1`、`sweep_trigger=0` 只是哨兵值，目标以 `settlement_verification.formula` 为准。

## 六、日级任务与下单门

核对 `operational_health.daily_worker`：

- 报告 `completed_execution` 的会话、交易日、开始/结束与 `seconds`；运行中/卡住/错误及独立 `predownload_seconds` 另报。完成耗时以同会话持久 `daily_perf` 为准；调度器内存 profile 重启会丢失，也可能属于另一会话，不能拿它的耗时去解释所选会话的分步。
- `daily_bar_inputs` 对齐该会话最近完成的**日级**任务与 15:00 逐票决策，不是最近盘中周期。源末日与策略实际使用日分开；旧日冒充当天，或开盘/昨收重算跳空、换手与策略快照矛盾，列必须处理。正确隔离未到的当日价、相邻昨收或换手只报覆盖不足；没有同次任务或旧档缺见证报未知。显示交易日和实际评估分母，不以行情事后补齐证明当时已消费。
- `worker_stuck=true`：必须处理；它不阻塞结算，但仍会挡提现申请闸门。
- 先看 `today_execution`，区分未开始、执行中、缺完成证据和已完成。盘后 `report_ready` 非 true 只报阶段状态和已有异常，不出当日完成结论；完成后重新采集再出日级终报。只有当前活动会话今日持久完成且 `completed_execution.slow=true`（>1800s）才列慢任务为必须处理。历史耗时保留日期供对照；不等同于挂死、无法下单或结算阻断。列主步骤及其最慢子阶段，父子耗时不相加。
- 日线慢先读 `completed_execution.daily_bars_fetch`：`wall_seconds` 是批次墙钟；`worker_observation` 非 complete 则上游分段不完整。`daily_bars_batch.*` 分开看队列、单票、缓存读写、限流、SDK 尝试/重试、落库；其他同名旧桶可能只有主线程补拉。`sina_sdk_attempts` 不是 HTTP 请求数，墙钟除以最终 `sina_fallback` 不能叫单笔延迟。StockDB 截面状态/行数、追加命中、取数前完整历史 `closing_prefix`、新浪补齐历史后免查整段 `closing_prefix_after_sina` 和最终策略用价是不同证据；不能用补源后的完整数推断取数前可跳过慢源。BaoStock 分开看登录、分页查询、连接失败和冷却计数，不能拿评估残差推算确定节省。
- 读 `daily_bar_inputs.closing_recheck`，按同次逐票路径对账补后免查与实际腾讯用价；零命中不能宣称分支已验证，缺字段不是零。结合 `daily_bars_fetch` 的 GM/StockDB 整段调用次数、截面总耗时和 `stockdb_section_check` 的已核对数量、最新日、核对耗时、全市场请求标记及请求耗时；本批全部滞后不等于全市场无数据，核对失败不是空截面。
- 仅当需要深挖重复慢任务时用已有归档按会话/交易日/完成时点去重，同口径比较候选量、批次墙钟和每请求标的吞吐；持续抬升可观察，不靠单个偏快日或固定比值认定根因。不同探针版本不得混算上游调用，归档不足就不报趋势。
- `predownload_seconds>900`：必须处理；只影响次日盘中缓存，不解释为当日决策或结算延迟。
- `sweep_settle_blocked_seconds>300`、`orders_forced>0`、`stale_reclaimed>0`：必须处理。
- 当前交易日 15:45 起未见今日任务运行或返回、也无持久完成证据：必须处理。执行中不据此报漏跑；结算单独按到期状态判断。
- 同会话调度器显示当日已返回、但缺持久完成明细时进入观察，耗时判未知；任务无完成证据时核对任务日志和日级快照。worker/predownload 的最近错误必须明确报告。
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
- `itick=active` 不能替代 tick 数据质量验证；旧快照 `itick=degraded` 不单独告警。tick `stale_rejected`、`MISSING_DATA`、25s 预取预算收手或 selection contract degraded 均已 fail-closed 隔离，不能单独升级为 `must_handle` / `blocked` 交易主链阻断；进程级保留的 `last_upstream_failure_at` 也不能否决当前无冷却周期的恢复。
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
- `partial_evaluation=true` 且 `deadline_ratio` 未超阈不是矛盾：实际中止原因可为 `partial_evaluation_reason=deadline_reserved_for_orders`（候选循环被剩余时间截断），与 overrun 阈值是两条独立触发路径（2026-10-20 实测 ratio≈0.88 仍持续 partial）。
