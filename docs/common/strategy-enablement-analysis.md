# 策略启用与盘中接入差距分析

更新时间：2026-05-08（在 2026-05-07 基线上追加 Phase B-12：`tail_execution_continuation` 升级为盘中 14:50~14:55
专属窗口策略；其它条目未动）

> ⚠️ **2026-07-30 注记**：本文基线已陈旧——`app/domain/strategies/registry.py` 现状为 11 ENABLED + 5 EXPERIMENTAL + 1 DISABLED（`northbound_flow` 已于 2026-07-26 退役），与下文"13 ENABLED + 4 EXPERIMENTAL"表格不一致，以 registry.py 为准。另：4 个 tick 冻结策略所依赖的数据源有新进展——StockDB 在线 MCP 历史 tick / 竞价五档实测可用（仅盘后历史，非实时流），`abr` 因子可先做离线可行性研究，见 `docs/harness/stockdb-mcp-integration-plan-20260730.md` P2；策略解冻仍需盘中实时逐笔源。

> 本文档聚焦两个问题：
> 1. 策略注册状态（`ENABLED` / `EXPERIMENTAL`）与真实实现是否一致
> 2. 已经 `ENABLED` 的策略，是否已经进入当前盘中执行链路并拿到所需数据

> 说明：
> - **`ENABLED` 不等于“盘中可执行”**。它只表示策略已实现、已注册、可在正式运行链路中使用。
> - 盘中是否真正执行，由 `StrategyMeta.intraday_executable` + `StrategyMeta.intraday_required_lanes` 决定（Phase B-8 已下沉到
    meta；拆分前是 `paper_trading_intraday.py` 中的 6 个硬编码 set）。
> - 盘中 OPEN/ADD 派发还受 `StrategyMeta.intraday_windows` 约束（Phase B-12 新增）：非空时覆盖组级
    `execution_constraints.entry_time_window`，仅允许在策略专属窗口内派发开仓；EXIT/REDUCE 不受约束。
> - daily 流程还受 `StrategyMeta.execute_in_daily_flow` 约束（Phase B-12 新增）：`False` 时 daily 不评估该策略，避免与
    intraday 重复下单。
> - `intraday_executable=True` 也不等于每个 tick 必然执行；`IntradayLoadGuard` 会按本轮负载状态、deadline
    剩余和禁用数据层临时移除策略，规则为「`disabled_data_lanes` 与策略 `intraday_required_lanes` 有交集 → 剖除」。

---

## 分析总览

当前注册表状态：**17 个内置策略 = 13 个 ENABLED + 4 个 EXPERIMENTAL**。

| #  | 策略 code                        | 名称       | 当前状态         | 主执行链路 | 盘中白名单 | 备注                                                                                                                                                                              |
|----|--------------------------------|----------|--------------|-------|-------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 1  | `opening_auction_continuation` | 竞价延续     | ✅ ENABLED    | 已实现   | ✅     | 日线 + 实时快照                                                                                                                                                                       |
| 2  | `hidden_accumulation`          | 隐蔽吸筹     | ✅ ENABLED    | 已实现   | 条件性 ✅ | 日线 + 分钟线；仅在 `pytdx` 可用时进入盘中白名单                                                                                                                                                  |
| 3  | `index_rebalance`              | 指数调仓流入   | ✅ ENABLED    | 已实现   | ✅     | 事件 + 北向                                                                                                                                                                         |
| 4  | `announcement_event`           | 公告事件驱动   | ✅ ENABLED    | 已实现   | ✅     | 公告 + LLM 评分                                                                                                                                                                     |
| 5  | `northbound_flow`              | 北向资金跟踪   | ✅ ENABLED    | 已实现   | ✅     | 北向标的级；可选叠加 `money_flow_main` 确认                                                                                                                                                 |
| 6  | `dragon_tiger`                 | 龙虎榜强势跟踪  | ✅ ENABLED    | 已实现   | ✅     | T-1 龙虎榜缓存                                                                                                                                                                       |
| 7  | `sector_leader_diffusion`      | 板块龙头扩散   | ✅ ENABLED    | 已实现   | ✅     | StockDB 申万一级行业映射 + 板块统计                                                                                                                                                          |
| 8  | `tail_execution_continuation`  | 尾盘量价延续   | ✅ ENABLED    | 已实现   | 条件性 ✅ | 日线 + 分钟线；2026-05-08 Phase B-12 升级为盘中 14:50~14:55 专属窗口策略（`intraday_windows=(("14:50","14:55"),)` + `execute_in_daily_flow=False`），仅在 `pytdx` 可用时由 `paper_trading_intraday.py` 加载 |
| 9  | `false_breakout_trap`          | 假突破陷阱规避  | ✅ ENABLED    | 已实现   | ✅     | 日线 + 实时快照                                                                                                                                                                       |
| 10 | `high_distribution_divergence` | 高位出货背离规避 | ✅ ENABLED    | 已实现   | 条件性 ✅ | 日线 + 分钟线；仅在 `pytdx` 可用时进入盘中白名单                                                                                                                                                  |
| 11 | `crowded_momentum_terminal`    | 拥挤动量末端规避 | ✅ ENABLED    | 已实现   | ❌     | 慢变量规避策略，当前未纳入盘中白名单                                                                                                                                                              |
| 12 | `machine_oscillation_harvest`  | 机器震荡收割规避 | ✅ ENABLED    | 已实现   | 条件性 ✅ | 日线 + 分钟线；仅在 `pytdx` 可用时进入盘中白名单                                                                                                                                                  |
| 13 | `regulatory_risk_suppression`  | 监管风险压制规避 | ✅ ENABLED    | 已实现   | ✅     | 公告 + LLM 评分                                                                                                                                                                     |
| 14 | `impact_sweep_recovery`        | 冲击清扫恢复   | EXPERIMENTAL | 未实现   | ❌     | 依赖 tick_data                                                                                                                                                                    |
| 15 | `liquidity_crash_recovery`     | 流动性崩溃恢复  | EXPERIMENTAL | 未实现   | ❌     | 依赖 tick_data                                                                                                                                                                    |
| 16 | `intraday_execution_follow`    | 日内执行跟随   | EXPERIMENTAL | 未实现   | ❌     | 依赖 tick_data                                                                                                                                                                    |
| 17 | `liquidity_toxicity_alert`     | 流动性毒性警报  | EXPERIMENTAL | 未实现   | ❌     | 依赖 tick_data                                                                                                                                                                    |

### 当前结论

1. **13 个 ENABLED 策略均已实现并注册。**
2. **盘中白名单固定覆盖 8 个 ENABLED 策略；当 `pytdx` 可用时，额外加载 4 个分钟线策略（含 `tail_execution_continuation`），总计
   12 个**：
    - 固定加载：`opening_auction_continuation`、`false_breakout_trap`、`announcement_event`、`regulatory_risk_suppression`、
      `index_rebalance`、`northbound_flow`、`dragon_tiger`、`sector_leader_diffusion`
    - 条件加载（需 `pytdx` 可用）：`hidden_accumulation`、`high_distribution_divergence`、`machine_oscillation_harvest`、
      `tail_execution_continuation`（Phase B-12 升级，仅 14:50~14:55 窗口内 OPEN/ADD 派发生效）
3. **固定未纳入盘中白名单的 ENABLED 策略有 1 个**：
    - `crowded_momentum_terminal`（1d 慢变量规避策略，盘中评估意义不大）
4. **4 个 EXPERIMENTAL 策略仍然都卡在 tick_data / abr 因子依赖上。**
5. **盘中动态降载只改变本轮运行集合，不改变策略注册状态或策略组成员配置。**

---

## 盘中执行可用性（2026-05-07）

下表回答一个更现实的问题：某策略即使已经 `ENABLED`，是否已经在 `StrategyMeta.intraday_executable` 中允许盘中执行，并真正拿到了所需数据。

| 策略 code                        | 状态      | 盘中是否可执行 | 盘中数据来源说明                                                                                                                                                                                                                                                                                                                                                                        |
|--------------------------------|---------|---------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `opening_auction_continuation` | ENABLED | ✅       | 日线 + bridge `/quotes/snapshot` / pytdx 实时快照                                                                                                                                                                                                                                                                                                                                     |
| `hidden_accumulation`          | ENABLED | 条件性 ✅   | 日线 + 实时分钟线（GM Provider → pytdx → BaoStock）；仅在 `pytdx` 可用时由 `paper_trading_intraday.py` 加载                                                                                                                                                                                                                                                                                       |
| `false_breakout_trap`          | ENABLED | ✅       | 日线 + bridge `/quotes/snapshot` / pytdx 实时快照                                                                                                                                                                                                                                                                                                                                     |
| `high_distribution_divergence` | ENABLED | 条件性 ✅   | 日线 + 实时分钟线（GM Provider → pytdx → BaoStock）；仅在 `pytdx` 可用时由 `paper_trading_intraday.py` 加载                                                                                                                                                                                                                                                                                       |
| `machine_oscillation_harvest`  | ENABLED | 条件性 ✅   | 日线 + 实时分钟线（GM Provider → pytdx → BaoStock）；仅在 `pytdx` 可用时由 `paper_trading_intraday.py` 加载                                                                                                                                                                                                                                                                                       |
| `announcement_event`           | ENABLED | ✅       | 盘中公告抓取 + LLM 评分缓存                                                                                                                                                                                                                                                                                                                                                               |
| `regulatory_risk_suppression`  | ENABLED | ✅       | 盘中公告抓取 + LLM 评分缓存                                                                                                                                                                                                                                                                                                                                                               |
| `index_rebalance`              | ENABLED | ✅       | 事件链路 + 北向标的级短 TTL 缓存                                                                                                                                                                                                                                                                                                                                                            |
| `northbound_flow`              | ENABLED | ✅       | 北向标的级短 TTL 缓存；若配置 `money_flow_confirm_min`，额外读取 `money_flow_main`（Eastmoney `qt/stock/fflow/kline/get`，仅 live/paper）                                                                                                                                                                                                                                                            |
| `dragon_tiger`                 | ENABLED | ✅       | T-1 龙虎榜缓存；provider 侧有 30 分钟短熔断                                                                                                                                                                                                                                                                                                                                                  |
| `sector_leader_diffusion`      | ENABLED | ✅       | StockDB 申万一级行业映射 + 15 分钟板块统计缓存 + bridge/pytdx 涨跌幅 + 北向/龙虎榜辅助                                                                                                                                                                                                                                                                                                                       |
| `tail_execution_continuation`  | ENABLED | 条件性 ✅   | 日线 + 实时分钟线（GM Provider → pytdx → BaoStock）；2026-05-08 Phase B-12 升级：`meta.intraday_executable=True` + `intraday_required_lanes=("minute_bars",)` + `intraday_windows=(("14:50","14:55"),)` + `execute_in_daily_flow=False`；仅在 `pytdx` 可用时由 `paper_trading_intraday.py` 加载；OPEN/ADD 派发由 `_is_strategy_open_dispatch_allowed` 校验落在 14:50~14:55 内，EXIT/REDUCE 不受约束；daily 流程不再评估本策略 |
| `crowded_momentum_terminal`    | ENABLED | ❌       | `meta.intraday_executable=False`：1d 慢变量规避策略，盘中评估意义不大，daily 结盘后运行                                                                                                                                                                                                                                                                                                                |

### 盘中链路结论

- **enabled ≠ intraday enabled**：固定有 1 个已启用策略 `meta.intraday_executable=False`（`crowded_momentum_terminal`），另有
  4 个分钟线策略 `intraday_required_lanes=("minute_bars",)` 受 `pytdx` 可用性约束（载入期硬检查），其中
  `tail_execution_continuation` 还叠加 `intraday_windows=(("14:50","14:55"),)` 专属窗口约束。
- **intraday enabled ≠ every tick enabled**：盘中负载状态为 `half_open` / `open`，或本轮 deadline
  剩余不足时，事件、北向、龙虎榜、板块、分钟线等策略会按数据层临时降载；这属于运行时保护，不应回写为策略未启用。
- **intraday enabled ≠ every tick 可派发 OPEN/ADD**：`StrategyMeta.intraday_windows` 非空的策略（Phase B-12 起仅
  `tail_execution_continuation`），OPEN/ADD 派发受专属窗口约束，EXIT/REDUCE 不受约束。其它策略仍遵循组级
  `execution_constraints.entry_time_window`。
- 自 Phase B-8 起，新增策略只需在 `StrategyMeta` 中正确填写 `intraday_executable` + `intraday_required_lanes`
  即可参与盘中执行；不再需要修改 `paper_trading_intraday.py` 内部的 6 个硬编码 set（已删除）。
- `northbound_flow` 已不再只是“北向标的级短 TTL 缓存”这一条旧链路；现在还支持可选的 `money_flow_main` 资金流确认，但仅在
  live / paper 运行模式可用。
- `sector_leader_diffusion` 的行业映射已不是“东财 → BaoStock 降级”，而是 **StockDB 申万一级独占（无兜底源）**。

### 盘中负载保护对策略集合的影响

`paper_trading_intraday.py` 先按 `meta.intraday_executable=True` 加载可运行策略（包含 `pytdx_enabled` 对 `minute_bars`
必需的载入期硬检查），再根据 `IntradayLoadDecision.disabled_data_lanes` 与各策略 `meta.intraday_required_lanes` 求交做本轮剔除：

| 禁用数据层          | 本轮临时移除策略                                                                                                                                                   |
|----------------|------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `events`       | `announcement_event`、`regulatory_risk_suppression`、`index_rebalance`（双 lane 必需，新版 Phase B-8 起也按 events 剖除）                                                 |
| `northbound`   | `index_rebalance`、`northbound_flow`                                                                                                                        |
| `dragon_tiger` | `dragon_tiger`                                                                                                                                             |
| `sector_data`  | `sector_leader_diffusion`                                                                                                                                  |
| `minute_bars`  | `hidden_accumulation`、`high_distribution_divergence`、`machine_oscillation_harvest`，以及元数据声明依赖 `minute_bars` 的策略（`required_lanes` 优先，`data_dependencies` 兜底） |
| `new_entries`  | 不移除策略评估，但禁止新增开仓或加仓，只保留退出、减仓、止损和订单保护                                                                                                                        |

负载状态为 `open` 时，候选集合主要收敛到当前持仓，且外部重数据层全部关闭；负载状态为 `half_open`
时，使用较小候选预算和缓存优先路径探测恢复。候选数量超过预算只表示 `candidate_budget` 裁剪，不构成策略停用或 overload 触发原因。

---

## 已完成的数据链路（按当前实现口径）

### Wave 1：事件链路 — `regulatory_risk_suppression` / `announcement_event` ✅

**当前实现**：

- `cninfo_provider.py`：调用巨潮资讯网公开 HTTP API 获取公告列表
- `event_provider.py`：巨潮 API 首选 + AkShare `stock_notice_report` 降级备选
- 先做关键词粗分，再对非 neutral 事件做 LLM 批量精判
- 评分结果冻结到 `event_score_snapshots`
- live / paper 链路均已可消费 `events + event_scores`

### Wave 2：北向资金链路 — `northbound_flow` ❌（事实不可用）

**当前实现**：

- `akshare_market_flow_provider.py:MarketFlowProvider.get_northbound_holdings_today_rank()`（facade
  `provider.market_flow.get_northbound_holdings_today_rank()`）调
  `stock_hsgt_hold_stock_em(market="北向", indicator="今日排行")` 提供标的级北向资金净买入估算（万元）
- 因子 `compute_northbound_flow` 已兼容数值 / dict / DataFrame 格式
- 盘中路径使用进程内 4h 内存缓存，不写磁盘（避免陈旧快照被持久化）
- provider 侧新增 `northbound_holdings_today_breaker` 短熔断 + 内置 7 天 lag 阈值；snapshot_date 与今日相差 > 7 天直接降级
  `MISSING_DATA(snapshot_lag_too_large)`
- `northbound_flow` 策略新增可选参数 `money_flow_confirm_min`：配置后会额外要求 `money_flow_main` 达标

**当前事实状态**：AkShare 该接口长期返回 2024-08-16 历史快照（lag_days≈600+），provider 7 天阈值始终触发降级，因子在主链上保持
unavailable，相关策略横向分位 fallback 到 legacy_score。后续 plan 评估雪球 / Eastmoney 替代源接入后可启用。

### Wave 3：事件 + 北向联合 — `index_rebalance` ✅

**当前实现**：

- `akshare_bars_provider.py:BarsProvider.get_index_constituents_change()`（facade
  `provider.bars.get_index_constituents_change()`）提供指数成分股变动
- 事件分类中保留 `index_rebalance` 关键词匹配
- 盘中路径可复用事件链路与北向缓存

### Wave 4：分钟线链路 — `high_distribution_divergence` / `hidden_accumulation` / `machine_oscillation_harvest` ✅

**当前实现**：

- `RealtimeMarketDataProvider.get_minute_bars()` 现为 **GM Provider 前置**
- 回退顺序：**GM Provider → pytdx → BaoStock**
- BaoStock 仍保留为稳定历史回退源，不再是分钟线主路径的唯一实现
- 分钟线策略的盘中可执行性已补齐

### Wave 5：龙虎榜链路 — `dragon_tiger` ✅

**当前实现**：

- `akshare_market_flow_provider.py:MarketFlowProvider.get_dragon_tiger_standardized()`（facade
  `provider.market_flow.get_dragon_tiger_standardized()`）输出标准化龙虎榜结构
- 盘中路径消费 **T-1 龙虎榜缓存**
- provider 侧已增加 **30 分钟短熔断**，避免 qh 近期异常或空结果反复命中不稳定接口
- 2026-05-09 阈值改造为横向分位为主：`default_params={"min_net_buy_m":3000, "min_cross_section_pct":0.85}`，TRIGGERED
  判定由同日横向分位 `min_cross_section_pct` 主导（只保留当日候选池龙虎榜净买入前 15%）；冷启动（xs 样本 < 30 或 symbol
  未在候选池）回退绝对阈值 `min_net_buy_m`（口径 `min_strength = min(1.0, min_net_buy_m/5000)`，与因子满分口径
  5000 万元一致 → 默认 0.6）。`detail.score_method ∈ {cross_section_pct, not_listed,
  legacy_source_sample_insufficient, legacy_cross_section_unavailable}`，
  `detail.source_sample_insufficient`（兼容别名 `coverage_insufficient`）标记真正的源样本不足路径，
  与 B-16 `_SCORE_METHOD_CLASS_MAP` 契约一致。

### Wave 6：行业板块成分 + 策略实现 — `sector_leader_diffusion` ✅

**当前实现**：

- `akshare_market_flow_provider.py:MarketFlowProvider.get_industry_board_map()`（facade
  `provider.market_flow.get_industry_board_map()`）唯一来源为 **StockDB `板块*` 镜像的申万一级**（`type=sw_1`，28 个行业，
  2014 版口径）；不可用时返回 `MISSING_DATA` 并短负缓存，**无兜底源**
- 东财 `stock_board_industry_name_em` / `stock_board_industry_cons_em` 已从代码移除
- 板块涨跌幅统计已使用 bridge `/quotes/snapshot` + pytdx 路径，不再依赖 `stock_zh_a_spot_em`
- intraday 侧保留 15 分钟 `_sector_cache`，按 symbol 注入 `sector_data`

---

## 仍为 EXPERIMENTAL 的策略（4 个）

### tick_data 依赖策略

`impact_sweep_recovery` / `liquidity_crash_recovery` / `intraday_execution_follow` / `liquidity_toxicity_alert`

**当前状态**：EXPERIMENTAL，无实现，`abr` 因子仍为硬性不可用。

**核心阻塞**：

- 这 4 个策略均依赖逐笔成交（tick_data）
- 当前无可接入的低成本生产级 tick/L2 数据源
- `compute_abr()` 仍直接返回 unavailable

**结论**：

- 在 tick_data 基础设施落地前，这 4 个策略继续保持 `EXPERIMENTAL`
- 当前不应把它们视为“待补一点胶水就能启用”的状态

---

## 当前数据源结论（替换旧的“优化建议”口径）

### 分钟线

- 当前主链路：**GM Provider**
- 回退链路：**pytdx → BaoStock**
- 结论：分钟线链路已经从“BaoStock 单主路径”升级为多源前置，不再建议把文档口径停留在旧方案上

### 实时快照

- 当前主链路：**bridge `/quotes/snapshot` 主路径 + 新浪/腾讯 HTTP 批量预取**
- `stock_zh_a_spot_em` 与 `ulist.np/get` 已从主链路/预取链路移除
- 2026-05-11 qh 现网校准：PyTDX 批量 quote / 流通股本预取在大候选池下会阻塞整轮 tick，已从盘中候选池批量预取主路径移除；PyTDX
  保留为单标的兜底与分钟线回退
- 结论：后续不要再把 Eastmoney 实时行情源作为主链路候选写回文档

### 北向资金 / 龙虎榜

- `stock_hsgt_stock_statistics_em` 旧主链已于 2026-05-06 整体下线；新主链
  `stock_hsgt_hold_stock_em(market="北向", indicator="今日排行")` 接口可拉，但 snapshot_date 长期滞后（实测
  2024-08-16），provider 7 天 lag 阈值始终触发降级
- `stock_lhb_detail_em(20260424)` 在 qh 可返回 85 行
- 现状是：北向标的级**事实上不可用**（因子在主链 unavailable），龙虎榜**源可用但 T-1 / 低频静态**
- 结论：文档里应明确北向"待评估替代源（雪球 / Eastmoney）"和龙虎榜"源可用但 T-1 / 低频静态、缺少稳定事实表与覆盖统计"
  的真实边界，避免误解为稳定主链路或误判为数据源不可用

### 个股资金流向辅助确认

- `northbound_flow` 当前已支持可选 `money_flow_confirm_min`
- 背后数据源是 Eastmoney `qt/stock/fflow/kline/get`
- 运行边界：**仅 live / paper**
- 结论：这是辅助因子，不是新的主交易链路

---

## 已关闭决策项汇总（按当前实现修正）

### D1 — 事件/公告数据源选择 ✅ 已落地

**决策**：巨潮资讯网原生 HTTP API 首选 + AkShare 降级 + 关键词规则分类 + LLM 评分。  
**实现**：`cninfo_provider.py` + `event_provider.py`

### D2 — 北向资金数据粒度选择 ⚠️ 接口事实不可用

**决策**：标的级北向资金为主，接受其非高频稳定源属性；盘中仅做短 TTL + 短熔断使用。  
**补充**：`northbound_flow` 已支持可选 `money_flow_main` 作为当前日辅助确认。  
**实现**：`akshare_market_flow_provider.MarketFlowProvider.get_northbound_holdings_today_rank()`（facade
`provider.market_flow.get_northbound_holdings_today_rank()`） + `northbound_flow.py`  
**当前状态**：旧 `stock_hsgt_stock_statistics_em` 主链 2026-05-06 已整体下线；新主链
`stock_hsgt_hold_stock_em(market="北向", indicator="今日排行")` 接入并加 7 天 lag 阈值，但实测 AkShare 长期返回
2024-08-16 历史快照，因子在主链上保持 unavailable。后续 plan 评估雪球 / Eastmoney 替代源接入后可启用全链。

### D3 — 分钟线数据源选择 ✅ 已落地

**决策**：分钟线已升级为 **GM Provider 前置，pytdx / BaoStock 回退**。  
**实现**：`realtime_market.py:get_minute_bars` + `baostock_provider.py`

### D4 — 龙虎榜数据消费方式 ✅ 已落地

**决策**：按市场事件聚合，允许无分钟线时降级；盘中取 T-1 静态数据。  
**实现**：`akshare_market_flow_provider.MarketFlowProvider.get_dragon_tiger_standardized()`（facade
`provider.market_flow.get_dragon_tiger_standardized()`）

### D5 — 板块龙头扩散策略 ✅ 已落地

**决策**：完整实现（行业板块映射接入 + 策略逻辑 + intraday 注入）。  
**实现**：`akshare_market_flow_provider.MarketFlowProvider.get_industry_board_map()`（facade
`provider.market_flow.get_industry_board_map()`） + `sector_leader_diffusion.py` + `leader_strength` /
`sector_breadth`

### D6 — 逐笔数据（tick_data）基础设施选型

**决策**：暂不实现，待数据源选定后启动。
