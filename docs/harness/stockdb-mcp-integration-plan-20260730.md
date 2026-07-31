# StockDB 在线 MCP 数据源落地方案（2026-07-30）

> 状态：**代码已全量落地（2026-07-31），`STOCKDB_MCP_ENABLED` 默认 false，等待 Phase 0 5 日探测证据后开启**；落地映射见 §8  
> 实测位置：mac 开发机直连 MCP `8.138.149.215:7898/mcp` 初测；**关键结论已于 2026-07-30 深夜在 qh 容器（`ssh qh` → `q_hunter_app`）复测确认**（valuation 变种、fundamentals 多代码、money_flow、security_info、last_tick 共 8 例逐项一致，延迟 165–394ms）；本地 StockDB 链路经 `ssh qh → q_hunter_app → gmtrade_bridge → stockdb.exe:7899` 复测  
> 关联文档：`docs/datasource/free-stockdb-datasource-api.md`（§1.4/§1.5/§3.3.6）、`docs/datasource/data-source-blocklist.md`、`docs/datasource/data-source-registry.md`（§17 登记表）

## 1. 背景

上游 free-stockdb v0.2.1（07-23）新增 JoinQuant 风格在线 API，经 MCP 服务暴露。2026-07-30 早间 qh 实测结论是"tick 事实不可用 + 测试期 2000 次共享额度秒穿 → 在线 API 不得接入生产"（`free-stockdb-datasource-api.md` §1.4）。上游 07-27 公告"全功能 mcp 免费使用"后，本方案于 07-30 晚间重新实测：**tick 与大部分候选接口已真实可用，额度报错未再出现**，具备有限度接入价值。

## 2. 实测证据（2026-07-30 22:10–22:50 CST）

### 2.1 本地 StockDB（经 bridge，qh 容器实测）——基线全部可用

8 条 `/stockdb/*` 路由全部 200：health（asof=20260730, lag=0）、daily-bars（71ms）、minute-bars（当日 241 根 1m / 91ms）、share-info + batch（3/3 hit）、adjust-factors（25 条）、boards（1337 板块 / 954ms）、daily-cross-section（7514 行 / 2.3MB / **56s**，较 07-26 的 14s 明显变慢，需继续观察）。

### 2.2 在线 MCP 工具实测矩阵

MCP server：`zeromcp/1.3.0`，serverInfo `StockDB 1.0.0`，工具数 **40**（07-30 早间为 36，新增 `stockdb_run_query` / `stockdb_list_query_tables` 等）。

| 工具 | 结果 | 延迟 | 样本证据 |
|---|---|---|---|
| `get_last_tick` | ✅ | 250ms | `000001` 20260730 15:30:00 收盘快照 |
| `get_ticks` | ✅ | ~1s | `000001` count=3 返回 07-29 尾盘逐笔快照（time/current/high/low/volume/money，可选五档字段） |
| `get_money_flow` | ✅ | 280ms | `000001` 07-28/29 两日：主力/超大/大/中/小单净额与净占比（`net_amount_main` 等 11 字段），T-1 |
| `get_mtss`（两融） | ✅ | 166ms | `600000` 融资余额/买入/偿还、融券量等 8 字段 |
| `get_billboard_list`（龙虎榜） | ✅ | 798ms | 07-29 全市场 289KB，含营业部名称、买卖金额、异动类型 |
| `get_call_auction`（竞价） | ✅ | 198ms | `600633` 09:25:02 竞价价量 + 完整五档盘口；**`security` 需传 list** |
| `get_index_weights` | ✅ | 328ms | `000300` 2026-06-30 月度权重 |
| `get_index_stocks` | ✅ | 171ms | `000300` 指定历史日期成分（可 diff 出调仓事件） |
| `get_security_info` | ✅ | 164ms | `600633` 含 `start_date=1993-03-04`（**真实上市日期**）、`end_date`（退市日） |
| `get_all_securities` | ✅ | 1.3s | 全市场股票 622KB 单次返回，含全部 `start_date/end_date` |
| `get_industry` | ✅ | 1.6s | `600633` 一次返回聚宽/申万 L1-L3/证监会三套行业码 |
| `get_extras(is_st)` | ✅ | 190ms | `['600633']` 返回逐日 ST 布尔；**≥2 代码报"宽带限制批量请求"** |
| `get_locked_shares`（解禁） | ⚠️ | 299ms | 单代码返回 `[]`（600633 区间内无解禁，无法证伪），待用已知解禁样本复验 |
| `get_valuation` | ⚠️ | 380ms | **仅支持 `count=1` 单日快照**（9 字段全返回）；`count≥2` / `start_date-end_date` 区间一律"请求参数错误"，多代码丢行只返回首只（23:0x 变种排查定位） |
| `get_fundamentals(table=valuation)` | ✅ | 190ms | **估值正确路径**：`filters=[{code in_ [...XSHE/.XSHG]}]+date` 返回 14 字段（`pe_ratio/pb_ratio/ps_ratio/pcf_ratio/turnover_ratio/capitalization/market_cap/circulating_*/pe_ratio_lyr` 等），支持多代码；code 必须带 `.XSHE/.XSHG` 后缀（裸代码返回 `[]`） |

### 2.3 稳定性与限制（本方案护栏的直接依据）

1. **服务中断窗口**：22:14–22:37 全部工具持续 500（约 23 分钟），22:38 起自愈。在线 MCP **无 SLA，不可承载盘中链路**。
2. **批量限制**：`security_list` 传 ≥2 个代码即报"宽带限制批量请求"，事实上限 **1 代码/次**；全市场类接口（`get_all_securities`、`get_billboard_list` 日期区间）单次调用即全量返回，不受此限。
3. **参数校验**：MCP 层要求 `security_list`/`security`/`stock_list` 为 list 类型（字符串直接 -32602）。
4. **额度**：本轮约 45 次调用未再出现"测试期超2000次"报错，与 07-27"免费使用"公告一致；但额度策略随时可能变化，必须保留调用预算与熔断。
5. **`get_valuation` 已定位为"退化可用"**：仅 `count=1` 单日快照；估值批量/历史一律走 `get_fundamentals(table=valuation)`，**ps_ttm（`ps_ratio`）缺口由此解决**（现状 ps_ttm 只有雪球 screener 一个来源）。

## 3. 接入分级结论

### 3.0 角色判定原则：按维度对比事实可靠性，不默认 MCP 只做兜底

MCP 的不可靠性（无 SLA、实测 23 分钟 500 中断后自愈）必须放在**现有源的真实表现**旁边评估，而不是抽象地"在线服务=只能兜底"：

| 维度 | 现有源近期表现 | MCP 实测表现 | 角色结论 |
|---|---|---|---|
| 个股资金流 | **可用率 0**（东财 2026-04-29 下线，恒 MISSING） | T-1 可取、~280ms | MCP 是**唯一源=主源**，无兜底关系可言 |
| 指数权重/历史成分 | **可用率 0**（Tushare 40203；中证 500；csindex 仅快照） | 月度权重+任意历史日成分可取 | MCP 是**唯一源=主源** |
| ps_ttm | 仅雪球 screener（WAF 风险、低频、`hard_filter_ready=False`） | `get_fundamentals(valuation)` 多代码 190ms | MCP 起步即**并列主源**，5 日比对后择优 |
| 龙虎榜 | AkShare 可用但 T-1 静态、缺营业部明细、策略快照 100/100 not_triggered | 全市场单次 289KB 含营业部 | 并行比对 5 日，**允许反转为 MCP 主源**、AkShare 降兜底 |
| listed_date | GM 主源基本可用，存在覆盖空洞 | 全市场单次全量含 start/end_date | GM 仍主源，MCP 补空（真正的补强关系） |
| 历史 tick/竞价 | **无源** | 可取但仅盘后历史 | 研究用途唯一源 |

关键事实：本方案接入的全部是**盘后 T-1 批数据**。对这类数据，MCP 分钟级~小时级中断的实际伤害≈0——拉取窗口从盘后 19:30 到次日盘前 08:30 长达 13 小时，23 分钟中断只需重试即可跨越；真正需要防的是"当晚整夜不可用"，对策不是压低 MCP 的角色，而是**镜像消费 + 宽窗重试 + 新鲜度降级**（见 §4）。

### P0（首批落地）

| 数据 | MCP 工具 | 现状缺口 | 接入形态 |
|---|---|---|---|
| 个股资金流 | `get_money_flow` | 东财源 2026-04-29 下线，`money_flow_main` 因子恒 MISSING（blocklist §1.1 要求"先另找稳定源"） | **主源（唯一源）**：盘后 T-1 批处理拉取候选池，落本地镜像表（新字段契约），恢复 `money_flow_main` 为低频确认因子；消费方只读镜像 |
| listed_date / 退市日 | `get_all_securities`（全量单次）+ `get_security_info`（单票兜底） | GM 覆盖率不满，缺失标的被 `exclude_new_listing_days_lt` 误剔 | 每日盘前一次全量快照，补 `security_instruments.listed_date` 空洞（GM 仍为主源，MCP 只补空不覆盖） |

### P1（补强/解冻评估）

| 数据 | MCP 工具 | 用途 |
|---|---|---|
| 龙虎榜 | `get_billboard_list` | 与 AkShare 并行比对 5 个交易日（覆盖率/字段完整度/新鲜度）；MCP 含营业部明细且单次全市场，**比对达标后反转为主源**、AkShare 降兜底 |
| ST 状态 | `get_extras(is_st)` | 名称过滤的**辅助校验**（单票、低频抽查），不替换主过滤 |
| 指数权重 + 历史成分 | `get_index_weights` / `get_index_stocks(date)` | **唯一源=主源**（Tushare 40203、中证 500、csindex 仅快照均不可用）；月末成分 diff 生成调仓事件，评估 `index_rebalance` 解冻 |
| 行业三套分类 | `get_industry` | 校验 StockDB 本地申万 28 行业口径缺口（北交所/2021 版新行业），单票诊断用 |
| PE/PB/**ps_ttm**/市值 | `get_fundamentals(table=valuation)` | 与雪球 screener **并列主源**起步（雪球有 WAF 风险），5 日比对后择优定主次；`daily_basic_snapshots` 盘后补源；多代码 `in_` + `date`，code 带 `.XSHE/.XSHG` 后缀 |

### P2（研究/离线，不进生产链路）

| 数据 | MCP 工具 | 用途 |
|---|---|---|
| 历史 tick + 竞价 | `get_ticks` / `get_call_auction` | 离线研究 `abr` 因子与 4 个 tick 冻结策略（`impact_sweep_recovery` 等）的可行性验证；单票限速拉样本，不做全市场扫描。tick 为盘后 15:00 更新的**历史数据**，不满足盘中实时需求，策略解冻仍需实时源 |
| 两融明细 | `get_mtss` | 无消费方，仅保留研究入口 |

### 不接

- `get_valuation`：退化可用（仅 `count=1` 单日、多代码丢行），估值统一走 `get_fundamentals(table=valuation)`，本接口不接。
- `get_last_tick` 作实时源：单票、无 SLA、有 23 分钟级中断前科，不得进入盘中链路。
- `get_locked_shares`：未证实有效返回，且无消费方。
- alpha101/191、因子看板、期货类：无当前消费方。

## 4. 架构与护栏

**核心设计：镜像消费模式隔离 MCP 不可靠性。** 消费方（因子/策略/筛选）永远只读本地镜像表，绝不直连 MCP；MCP 只被盘后批任务调用。因此 MCP 的任何中断都被转化为"镜像更新延迟"，而非链路故障——这是允许 MCP 承担主源角色的前提。

1. **新增独立 provider**：`app/services/data/stockdb_mcp_provider.py`，qh 容器直连 MCP（JSON-RPC over HTTP，自管 `Mcp-Session-Id`）。**不经 gmtrade_bridge**（bridge 只服务本地 stockdb.exe，职责不混），**不动现有 StockDBProvider**。
2. **宽窗重试**（针对实测 23 分钟中断）：盘后 19:30 首次拉取，失败后每 30 分钟重试，直至次日 08:30 截止——13 小时窗口可跨越小时级中断；单次任务内部对 500/超时做 3 次退避重试。
3. **新鲜度降级而非伪造**：镜像表带 `data_asof_date`；消费方发现 lag 超阈值（资金流 >2 交易日、估值 >3 交易日）时按 MISSING_DATA 处理，不用陈旧值冒充新值。整夜不可用的后果 = 该维度当日降级，与今天"恒 MISSING"的现状同等或更好，绝不更差。
4. **总开关与预算**：`STOCKDB_MCP_ENABLED`（默认 false）+ 每日调用预算（建议 ≤2000 次/日）+ 单代码串行 + 请求间隔 ≥0.5s；优先用全市场单次接口（`get_all_securities`/`get_billboard_list` 区间）压缩调用数。
5. **熔断**：连续 5 次 500/超时 → 冷却 30 分钟后由重试计划自动恢复，不需人工介入。
6. **时段**：仅盘后/盘前批处理窗口调用 MCP；盘中一律不调用（镜像消费模式下盘中读的是本地表，天然满足）。
7. **数据落库**：每类数据先跑 5 个交易日影子比对（覆盖率/新鲜度/与旧源口径 diff），验收通过才写正式表；tick/竞价类只落研究目录，不写生产表。
8. **维护者约束**：遵守"本地补充查询"定位——禁止高频轮询、全市场逐票扫描；全量类需求只用单次全量接口。

## 5. 分阶段执行

- **Phase 0（5 个交易日）**：每日盘后按 §4 宽窗重试策略探测 12 个候选工具，记录**按日最终成功率**（重试后当晚是否拿到数据）、中断时长分布、延迟、新鲜度。目的是**校准重试间隔与冷却参数**，不是一票否决——除非出现"连续多晚整夜不可用"（按日成功率 <60%），才把对应维度降为仅研究用途；对现有源可用率为 0 的维度（资金流/指数权重），任何 >0 的按日成功率都是净改善。
- **Phase 1**：落地 P0 两项（money_flow provider + listed_date 补空），含字段契约、影子比对、验收。
- **Phase 2**：P1 三项按消费方优先级逐个评估接入。
- **Phase 3**：P2 tick 研究样本拉取，产出 abr 因子离线可行性结论，更新 4 个冻结策略的转正条件。

## 6. 验收标准

- Phase 0：候选工具 5 日**按日最终成功率** ≥80%（宽窗重试后）、T-1 新鲜度达标（money_flow 盘后 19:00 后可取当日 T-1）；对现状可用率为 0 的维度按"净改善"评估，不设一票否决阈值。
- Phase 1：`money_flow_main` 因子候选池覆盖率 ≥90%；listed_date 空洞补全后 `exclude_new_listing_days_lt` 误剔数归零；与旧源（历史缓存样本）口径 diff 有解释。
- 全程：bridge/交易链路健康指标无回归；MCP 故障时系统行为与关闭开关时一致。

## 7. 本次已更新的文档旧口径

| 文档 | 更新内容 |
|---|---|
| `free-stockdb-datasource-api.md` | 新增 §1.5 晚间复测（tick 可用、40 工具、额度未触发、500 中断窗口）；§1.4 标注部分结论已被 §1.5 更新；§3.3.6 禁令改为"禁止盘中依赖/批量扫描/替换现有 provider base_url，低频接入按本方案执行" |
| `data-source-blocklist.md` | §1.1 个股资金流备注追加候选替代源实测结论；§三 `index_stock_cons_csindex` 行追加调仓事件候选 |
| `free-stockdb-upgrade-plan-20260713.md` | §6 "明确不做：接入 MCP" 追加 2026-07-30 口径变更指针 |
| `architecture.md` | 13.3.1 tick 转正条件补充 MCP 历史 tick 研究路径 |
| `strategy-enablement-analysis.md` | 头部追加 2026-07-30 tick 数据源进展注记 |

遗留待办（与 MCP 无关的陈旧口径，另行处理）：`strategy-enablement-analysis.md` 全文仍停留在"13 ENABLED + 4 EXPERIMENTAL"基线（registry.py 现状为 11 ENABLED + 5 EXPERIMENTAL + 1 DISABLED，`northbound_flow` 已于 2026-07-26 退役）；`architecture.md` 13.2/13.3.2 与 registry 头部止血公告同样未跟进北向退役。

---

## 8. 落地映射（2026-07-31 全量实施）

> `STOCKDB_MCP_ENABLED` 默认 **false**：代码全部就位但不发起任何在线调用，行为与接入前完全一致。
> P1 维度子开关（`billboard` / `valuation` / `index`）同样默认 **false**——它们属 Phase 2「逐个评估接入」，
> 且 valuation / listed_date 写的是**既有生产表**，须按 §4.7「验收通过才写正式表」逐项开启。
>
> 开启顺序：Phase 0 探测取证（`scripts/stockdb_mcp_probe.py --force-enable`，仅脚本进程内临时开总开关、
> 不影响服务进程，连跑 5 个交易日）→ 打开服务总开关 + P0 子开关（money_flow / listed_date）→
> 观察镜像覆盖率与 verdict → 逐个开 P1 子开关并做 5 日比对。

### 8.1 护栏逐条落地

| 方案条目 | 实现位置与要点 |
|---|---|
| §4.1 独立 provider（JSON-RPC over HTTP，自管 `Mcp-Session-Id`，不经 bridge） | `app/services/data/stockdb_mcp_provider.py`：`StockDBMcpClient`（`initialize` → `notifications/initialized` → `tools/call`，兼容 `application/json` 与 `text/event-stream`）；`StockDBMcpProvider` 提供 11 个工具方法；**未改动任何既有 base_url / `_STOCKDB_HOST`** |
| 参数契约 | `security_list` / `security` / `stock_list` 一律传 list（含 P2 的 `get_ticks`，字符串会得 -32602）；`_to_jq_code` 补 `.XSHG/.XSHE`，**北交所（43/83/87/920）补 `.BJSE`** 并优先判定（920 与沪市 9 前缀重叠）；估值只走 `get_fundamentals(table=valuation)` |
| §4.2 宽窗重试（19:30 → 每 30 分钟 → 次日 08:30） | `StockDBMcpMirrorScheduler._session_key` 以"业务夜"归属跨零点；步骤级 `retryable` 未清空则继续重试。**重试为增量**：`load_mirrored_money_flow_symbols` 跳过已镜像标的，避免整夜全量重刷把预算烧光 |
| §4.3 新鲜度降级而非伪造 | 4 张新镜像表均含 `data_asof_date`；`load_money_flow_latest` lag 超阈值 → MISSING_DATA；`compute_money_flow_main` 映射为因子 MISSING_DATA。`trade_day_lag` 在 `daily_bars` **无覆盖**时回退工作日近似（COUNT=0 与"零 lag"不可区分，否则陈旧镜像会被判为新鲜）。估值维度无 `data_asof_date` 列，改为**写入前门控**：目标交易日 lag > `valuation_max_lag_days` 直接跳过补源 |
| §4.4 总开关 + 预算 + 单代码串行 + 间隔 ≥0.5s | `app/core/config.py` `stockdb_mcp_*`；`_acquire_budget` 以 **CST 日界**计数（业务夜跨零点，用 UTC 日界会让"每日 ≤2000"翻倍）；`_respect_min_interval` 睡眠时不持锁；`probe_tools` 同样受预算/限速/熔断约束。步骤顺序把单次全量的便宜步骤放前面，避免被逐票的 money_flow 饿死 |
| §4.5 熔断（连续 5 次 → 冷却 30 分钟，自动恢复） | `_record_failure` / `_circuit_state`；**冷却到期时复位失败计数**，否则到期后单次失败即再开 30 分钟。参数类错误（-32602）不重试、不计熔断 |
| §4.6 仅盘后/盘前调用，盘中不调用 | 调度器窗口 19:30–08:30；`in_trading_window()` 额外拦截手动入口（观测探测与镜像补跑在 09:15–15:30 一律 409）；消费方只读镜像表 |
| §4.7 影子比对与验收 | `stockdb_mcp_shadow_service.py`：镜像覆盖/新鲜度、龙虎榜 vs AkShare、估值 by-source、5 日 verdict；`GET /api/system/stockdb-mcp-observe`。P1 子开关默认关闭以满足"验收通过才写正式表" |
| §4.8 禁高频轮询 / 禁全市场逐票扫描 | 全市场类只用单次接口；逐票仅限候选池快照，**候选池缺失时跳过本轮而非回落全市场**；受 `money_flow_max_symbols` 上限约束；`listed_date` 单票兜底每轮 ≤50 只 |
| 夜间调度 vs 手动补跑并发 | 共享 `MIRROR_RUN_LOCK`，不会并发跑两份镜像（双倍写入 + 双倍预算消耗） |

### 8.2 分级接入落地

| 分级 | 数据 | 落地位置与要点 | 默认开关 |
|---|---|---|---|
| P0 | 个股资金流（主源=唯一源） | `mirror_money_flow` → `money_flow_daily`（单位：`net_amount_*` 为**万元**）；因子 loader 注入于 `strategy_runtime._with_money_flow_loader` | on |
| P0 | listed_date / 退市日补空 | `mirror_listed_dates`：`get_all_securities` 全量 + `get_security_info` 单票兜底（≤50/轮）；`fill_missing_listed_dates` 只更新 NULL 行，GM 值不被覆盖 | on |
| P1 | 龙虎榜 | `mirror_billboard` → `billboard_daily`（含营业部明细）；比对入口 `compare_billboard_with_akshare` | **off** |
| P1 | PE/PB/**ps_ttm**/市值 | `mirror_valuation` → `daily_basic_snapshots`：**只 UPDATE 补空、不 INSERT 新行**（插新行会让 `get_daily_basic_batch` 跳过雪球 Screener，抢占补源链路）；`capitalization`/`circulating_cap` 由**万股换算为股** | **off** |
| P1 | 指数权重 + 月末成分 diff | `mirror_index`：权重与成分都按**月末**取（权重是月度快照），diff 基准为"上月末 vs 本月末"；任一端为空即跳过（空列表 diff 会产出整指数规模虚假事件） | **off** |
| P1 | ST 状态辅助校验 | `check_st_status`，经 `GET /stockdb-mcp-observe?include_st_check=true` 触发；返回 MCP 结论与名称过滤结论并列，不替换主过滤 | 按需 |
| P1 | 行业三套分类 | `diagnose_industry`，经 `?include_industry_diag=true` 触发；单票诊断，不落表 | 按需 |
| P2 | 历史 tick / 竞价 / 两融 | `scripts/stockdb_mcp_tick_research.py` → `data/research/stockdb_mcp/`（已加入 `.gitignore`），**不写生产表**；产出 `abr` 离线可计算性判定 + "实时源仍缺"的明确阻塞项 | 手动 |
| 不接 | `get_valuation` / `get_last_tick` 作实时源 / `get_locked_shares` / alpha 类 | 均未实现对应 provider 方法 | — |

### 8.3 验收项与自动判定

`GET /api/system/stockdb-mcp-observe` 的 `verdict` 直接给出下列判定：

| 验收项（§6） | 自动判定字段 |
|---|---|
| Phase 0：5 日按日最终成功率 ≥80% | `probe_history` + `verdict.blockers`；成功率分母为 9 个生产类工具（**排除 P2 研究类 ticks/call_auction/mtss**），同一交易日多次探测取并集（best-of-night）；money_flow 的 `ok` 额外要求 `fresh=true`（返回行最大日期 ≥ 目标交易日），缺 fresh 证据的旧记录读取时按失败处理 |
| 现有源可用率为 0 的维度按净改善评估 | `verdict.net_improvement`（money_flow / index_weights / index_stocks 各自的 `ok_days`）；任何 >0 即记为 pass，不一票否决 |
| money_flow T-1 新鲜度达标 | `mirror_coverage.money_flow.fresh` |
| Phase 1：候选池覆盖率 ≥90% | `mirror_coverage.money_flow_candidate_coverage.pass`；分母与批任务实际拉取范围一致（同样受 `money_flow_max_symbols` 截断） |
| Phase 1：listed_date 空洞补全后误剔归零 | `mirror_coverage.listed_date_missing == 0` |
| 龙虎榜比对达标可反转主源 | `billboard_diff.reversal_candidate`（连续 5 日 `daily_pass`，且每日以 AkShare 比对成功为前提） |
| 估值口径 diff（MCP vs 雪球） | `valuation_diff.value_diff_history` + verdict 5 日判定（抽样已排除 MCP 补写行；`by_source` 因补空保持原 source **不可归因 MCP**，仅作参考）；MCP 贡献看 `valuation_diff.mcp_fill_stats` |
| MCP 故障时行为与关闭开关一致 | 消费侧 loader 受总开关 + 子开关 + lag 三重门控；镜像空/陈旧一律 MISSING_DATA |
| **money_flow_main 是否真有消费方** | `verdict.blockers` 中的消费方缺口项（见 §8.5 第 1 条），由 registry 实时检查得出 |

### 8.4 测试覆盖（`tests/test_stockdb_mcp_{provider,mirror,shadow}.py`，共 84 例，离线可跑）

- provider：握手与 `Mcp-Session-Id` 透传、SSE 解析、list 参数契约（money_flow 与 ticks）、`.XSHG/.XSHE/.BJSE` 映射、预算耗尽（结构化 `budget_exhausted` 标记）、`probe_tools` 受预算约束、熔断开启与**冷却到期复位**、-32602 不重试不计熔断、工具级 `isError`、空返回 → MISSING_DATA、列式返回归一化、成分列表 `{"data": [...]}` 包装解套。
- mirror：归一化与 `data_asof_date`、幂等重跑、lag 超阈值 → MISSING_DATA、**`daily_bars` 为空时不误判为新鲜**、listed_date 只补空不覆盖、龙虎榜去重、成分 diff、空成分不产虚假事件、估值只补空不插新行 + 万股换算、增量重试跳过已镜像标的、**resolve_rate 分子与本轮 pool 求交（池外已镜像标的不抬高覆盖率）**、候选池缺失不扫全市场、熔断即停、调度窗口与重试语义、因子降级链路、`main_net_inflow` 单位契约（万元）。
- shadow：研究类工具不计入验收分母、best-of-night 合并、5 日证据不足即 blocker、净改善判定、消费方缺口 blocker、交易时段护栏。

#### 2026-07-31 评审修复

- M1：`mirror_money_flow` 的 `already` 与本轮 pool 求交，候选池跨轮变化不再虚高 `resolve_rate` 提前停止重试。
- M2：`load_money_flow_latest` payload / `FieldDataContract` 显式声明 `unit=万元`（聚宽口径，与东财旧源"元"差 1e4 倍）；`northbound_flow` 转正前 `money_flow_confirm_min` 须按万元重新调参（代码内已注明）。
- L1：预算耗尽改结构化 `query_info.budget_exhausted` 标记，镜像任务不再字符串匹配降级原因。
- L3：`POST /stockdb-mcp-mirror-run` 开关开启时后台执行并返回 202（进度经 observe 端点），避免 HTTP 客户端超时；关开关时保持同步 skipped。
- L5：`get_index_stocks` 兼容 `{"data": [...]}` 等包装形态，不再静默得到空成分列表。
- L2/L4/L6（限速竞态、`_session_done` 不持久化、节假日探测均值偏低）按评审结论接受现状，不改代码。

#### 2026-07-31 第二轮评审修复（R1–R4，测试 76 例）

- R1：`StockDBMcpProvider(bypass_dimension_switches=True)` 供只读探测/观察路径旁路 P1 子开关（探测不落正式表；总开关/预算/熔断/限速不受影响）。修复前默认配置下 9 个验收工具最多成功 5 个（上限 55.6%），Phase 0 永远无法达标。
- R2a：消费端 loader 传入评估日作 `ref_date` 查询上界，`load_money_flow_latest` 不再读评估日之后的镜像行（历史补跑无未来数据穿越）。
- R2b：`mirror_money_flow` 仅当写入**目标交易日**行才计 resolved；只返回历史行（上游当日未出数）计 `stale_only` 并保持 retryable，不再被"返回了任意历史行"误判为完成而整夜停跑。
- R3：`upsert_valuation_rows` 返回按字段补空计数（`filled_fields`，source 保持原值故 by_source 无法归因 MCP）；`valuation_diff` 增加 `mcp_fill_stats` 与 `sample_value_diff`（在线抽样值级比对，跟随 `include_probe`），并显式注明 by_source 的归因局限。
- R4：龙虎榜单日达标（`daily_pass`）要求 AkShare 比对状态为 ok（旧源失败时空集不再产生"MCP 覆盖更全"假阳性）；比对结果按日落缓存，`reversal_candidate` 改为 5 个交易日证据判定（`evidence.pass_days >= 5`）。顺带修复潜伏 bug：`MarketFlowProvider()` 裸构造缺 cache 参数必抛 TypeError，改走 `AkshareProvider().market_flow` facade。

#### 2026-07-31 第三轮评审修复（S1–S4，测试 81 例）

- S1（估值自比对 + 证据缺失）：`upsert_valuation_rows` 记录 `ps_ttm_filled_symbols`；镜像任务按日持久化补空证据（`stockdb_mcp_valuation_fill:{date}`）；影子抽样**排除 MCP 补写行**（否则抽到的 ps_ttm 本身来自 MCP，再调 MCP 比对得到虚假低差异）；值级 diff 按日落缓存（`stockdb_mcp_valuation_diff:{date}`），verdict 要求 5 日达标（平均相对差 ≤5%）方给"可择优"pass，不足记 risk 并注明 by_source 不可用于判定。
- S2（全空响应终止重试）：MISSING 正常来源是停牌/新股（占比小）；样本 ≥10 且 MISSING 占比 >20% 判定 `empty_anomaly`（上游未出数/异常返回全空），保持 retryable 不终止整夜重试；小样本残余照常 resolved，避免停牌票烧预算。
- S3（Phase 0 未验 T-1 新鲜度）：money_flow 探测 `ok` 需返回行最大日期 ≥ 目标交易日（`fresh`），只返回历史行记 `数据陈旧` 并计失败；`latest_date`/`fresh` 进入按日证据，杜绝"数据持续陈旧仍 5 日达标"。
- S4（开启顺序不可执行）：探测脚本新增 `--force-enable`，仅本进程临时开总开关（预算/限速/熔断护栏照常生效，不影响服务进程），Phase 0 可按 §5 顺序在服务总开关开启前取证；开启顺序说明已同步。

#### 2026-07-31 第四轮评审修复（T1–T4，测试 84 例）

- T1（宽窗重试清空估值证据）：`_persist_valuation_fill` 改为按日**合并**（symbol 并集、字段计数累计、updated 累计）——重试轮字段已非空、计数全零，直接覆盖会清空当晚证据；`_persist_valuation_diff` 改为保留当日**最佳有效**结果（ok 且 compared>0 优先，compared 多者优先），失败/空样本不覆盖先前成功结果。
- T2（`--force-enable` 绕过盘中护栏）：探测脚本在线路径统一盘中拒绝（09:15–15:30 返回码 3），`--force-enable` 不例外（plan §4.6"盘中一律不调用"）。
- T3（旧探测缓存污染验收）：新增 `_sanitize_probe_entry`，money_flow `ok=true` 但缺 `fresh` 字段的旧版记录（S3 之前生成）在合并与读取历史时一律按失败处理并重算成功率，15 日 TTL 内不再污染 5 日 verdict。
- T4（文档矛盾）：§8.3 估值验收行改指 `value_diff_history` + verdict 5 日判定（by_source 不可归因仅作参考），龙虎榜行标注 5 日 + AkShare 成功前提，Phase 0 行标注 fresh 要求；§8.4 计数更正。
- 后续 P3 补修：`upsert_valuation_rows` 的 `updated` 改为仅在至少一个字段实际从 NULL 补入时计数（无可补字段直接跳过 UPDATE），宽窗重试的跨轮合并不再把匹配行数虚增为更新次数。

### 8.5 未纳入本次代码范围（需独立取证/立项后再动）

1. **`money_flow_main` 目前没有 ENABLED 消费方**：其唯一读者 `northbound_flow` 已于 2026-07-26 退役为 DISABLED，因此镜像有数据 ≠ 因子有贡献。本次不擅自改 registry 状态；`verdict` 会把这一点列为显式 blocker，避免"数据接通即宣称因子恢复"的误判。恢复消费需另行立项（改写策略输入或新增消费策略）。
2. `index_rebalance` 解冻：调仓事件已可产出，但策略当前只消费公告事件链路中的 `event_type=index_rebalance`，需先把镜像事件接入事件链路并验证 `index_rebalance_score` 非零分布。
3. 4 个 tick 策略解冻：MCP 只有盘后历史 tick，**实时源缺口是硬阻塞**，registry 状态未动。
4. 龙虎榜主源反转、估值主次定序：需 5 日比对证据，代码已具备判定字段但不自动切换。
5. §7 遗留待办（`strategy-enablement-analysis.md` 与 `architecture.md` 13.2/13.3.2 的北向退役口径滞后）仍按原计划另行处理。
