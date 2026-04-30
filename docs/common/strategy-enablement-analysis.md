# 策略启用与盘中接入差距分析

更新时间：2026-04-30

> 本文档聚焦两个问题：
> 1. 策略注册状态（`ENABLED` / `EXPERIMENTAL`）与真实实现是否一致
> 2. 已经 `ENABLED` 的策略，是否已经进入当前盘中执行白名单并拿到所需数据

> 说明：
> - **`ENABLED` 不等于“已进入盘中白名单”**。它只表示策略已实现、已注册、可在正式运行链路中使用。
> - 盘中是否真正执行，还取决于 `paper_trading_intraday.py` 的白名单分组与对应数据注入链路。
> - 进入盘中白名单也不等于每个 tick 必然执行；`IntradayLoadGuard` 会按本轮负载状态、deadline 剩余和禁用数据层临时移除重数据策略。

---

## 分析总览

当前注册表状态：**17 个内置策略 = 13 个 ENABLED + 4 个 EXPERIMENTAL**。

| #  | 策略 code                        | 名称       | 当前状态         | 主执行链路 | 盘中白名单 | 备注                              |
|----|--------------------------------|----------|--------------|-------|-------|---------------------------------|
| 1  | `opening_auction_continuation` | 竞价延续     | ✅ ENABLED    | 已实现   | ✅     | 日线 + 实时快照                       |
| 2  | `hidden_accumulation`          | 隐蔽吸筹     | ✅ ENABLED    | 已实现   | 条件性 ✅ | 日线 + 分钟线；仅在 `pytdx` 可用时进入盘中白名单 |
| 3  | `index_rebalance`              | 指数调仓流入   | ✅ ENABLED    | 已实现   | ✅     | 事件 + 北向                         |
| 4  | `announcement_event`           | 公告事件驱动   | ✅ ENABLED    | 已实现   | ✅     | 公告 + LLM 评分                     |
| 5  | `northbound_flow`              | 北向资金跟踪   | ✅ ENABLED    | 已实现   | ✅     | 北向标的级；可选叠加 `money_flow_main` 确认 |
| 6  | `dragon_tiger`                 | 龙虎榜强势跟踪  | ✅ ENABLED    | 已实现   | ✅     | T-1 龙虎榜缓存                       |
| 7  | `sector_leader_diffusion`      | 板块龙头扩散   | ✅ ENABLED    | 已实现   | ✅     | BaoStock 行业映射 + 板块统计            |
| 8  | `tail_execution_continuation`  | 尾盘量价延续   | ✅ ENABLED    | 已实现   | ❌     | 策略已实现，但当前未纳入盘中白名单               |
| 9  | `false_breakout_trap`          | 假突破陷阱规避  | ✅ ENABLED    | 已实现   | ✅     | 日线 + 实时快照                       |
| 10 | `high_distribution_divergence` | 高位出货背离规避 | ✅ ENABLED    | 已实现   | 条件性 ✅ | 日线 + 分钟线；仅在 `pytdx` 可用时进入盘中白名单 |
| 11 | `crowded_momentum_terminal`    | 拥挤动量末端规避 | ✅ ENABLED    | 已实现   | ❌     | 慢变量规避策略，当前未纳入盘中白名单              |
| 12 | `machine_oscillation_harvest`  | 机器震荡收割规避 | ✅ ENABLED    | 已实现   | 条件性 ✅ | 日线 + 分钟线；仅在 `pytdx` 可用时进入盘中白名单 |
| 13 | `regulatory_risk_suppression`  | 监管风险压制规避 | ✅ ENABLED    | 已实现   | ✅     | 公告 + LLM 评分                     |
| 14 | `impact_sweep_recovery`        | 冲击清扫恢复   | EXPERIMENTAL | 未实现   | ❌     | 依赖 tick_data                    |
| 15 | `liquidity_crash_recovery`     | 流动性崩溃恢复  | EXPERIMENTAL | 未实现   | ❌     | 依赖 tick_data                    |
| 16 | `intraday_execution_follow`    | 日内执行跟随   | EXPERIMENTAL | 未实现   | ❌     | 依赖 tick_data                    |
| 17 | `liquidity_toxicity_alert`     | 流动性毒性警报  | EXPERIMENTAL | 未实现   | ❌     | 依赖 tick_data                    |

### 当前结论

1. **13 个 ENABLED 策略均已实现并注册。**
2. **盘中白名单固定覆盖 8 个 ENABLED 策略；当 `pytdx` 可用时，额外加载 3 个分钟线策略，总计 11 个**：
    - 固定加载：`opening_auction_continuation`、`false_breakout_trap`、`announcement_event`、`regulatory_risk_suppression`、`index_rebalance`、`northbound_flow`、`dragon_tiger`、`sector_leader_diffusion`
    - 条件加载（需 `pytdx` 可用）：`hidden_accumulation`、`high_distribution_divergence`、`machine_oscillation_harvest`
3. **固定未纳入盘中白名单的 ENABLED 策略有 2 个**：
    - `tail_execution_continuation`
    - `crowded_momentum_terminal`
4. **4 个 EXPERIMENTAL 策略仍然都卡在 tick_data / abr 因子依赖上。**
5. **盘中动态降载只改变本轮运行集合，不改变策略注册状态或策略组成员配置。**

---

## 盘中执行可用性（2026-04-30）

下表回答一个更现实的问题：某策略即使已经 `ENABLED`，是否已经在 `paper_trading_intraday.py` 中真正拿到了所需数据。

| 策略 code                        | 状态      | 盘中是否可执行 | 盘中数据来源说明                                                                                                             |
|--------------------------------|---------|---------|----------------------------------------------------------------------------------------------------------------------|
| `opening_auction_continuation` | ENABLED | ✅       | 日线 + bridge `/quotes/snapshot` / pytdx 实时快照                                                                          |
| `hidden_accumulation`          | ENABLED | 条件性 ✅ | 日线 + 实时分钟线（GM Provider → pytdx → BaoStock）；仅在 `pytdx` 可用时由 `paper_trading_intraday.py` 加载                           |
| `false_breakout_trap`          | ENABLED | ✅       | 日线 + bridge `/quotes/snapshot` / pytdx 实时快照                                                                          |
| `high_distribution_divergence` | ENABLED | 条件性 ✅ | 日线 + 实时分钟线（GM Provider → pytdx → BaoStock）；仅在 `pytdx` 可用时由 `paper_trading_intraday.py` 加载                         |
| `machine_oscillation_harvest`  | ENABLED | 条件性 ✅ | 日线 + 实时分钟线（GM Provider → pytdx → BaoStock）；仅在 `pytdx` 可用时由 `paper_trading_intraday.py` 加载                         |
| `announcement_event`           | ENABLED | ✅       | 盘中公告抓取 + LLM 评分缓存                                                                                                    |
| `regulatory_risk_suppression`  | ENABLED | ✅       | 盘中公告抓取 + LLM 评分缓存                                                                                                    |
| `index_rebalance`              | ENABLED | ✅       | 事件链路 + 北向标的级短 TTL 缓存                                                                                                 |
| `northbound_flow`              | ENABLED | ✅       | 北向标的级短 TTL 缓存；若配置 `money_flow_confirm_min`，额外读取 `money_flow_main`（Eastmoney `qt/stock/fflow/kline/get`，仅 live/paper） |
| `dragon_tiger`                 | ENABLED | ✅       | T-1 龙虎榜缓存；provider 侧有 30 分钟短熔断                                                                                       |
| `sector_leader_diffusion`      | ENABLED | ✅       | BaoStock 行业映射 + 15 分钟板块统计缓存 + bridge/pytdx 涨跌幅 + 北向/龙虎榜辅助                                                            |
| `tail_execution_continuation`  | ENABLED | ❌       | 当前未纳入盘中白名单；虽然策略已实现，但 `paper_trading_intraday.py` 不会加载它                                                               |
| `crowded_momentum_terminal`    | ENABLED | ❌       | 当前未纳入盘中白名单；更偏慢变量规避，仍由日频/主执行链路消费                                                                                      |

### 盘中链路结论

- **enabled ≠ intraday enabled**：固定有 2 个已启用策略未进入盘中白名单，另有 3 个分钟线策略受 `pytdx` 可用性约束。
- **intraday enabled ≠ every tick enabled**：盘中负载状态为 `half_open` / `open`，或本轮 deadline 剩余不足时，事件、北向、龙虎榜、板块、分钟线等策略会按数据层临时降载；这属于运行时保护，不应回写为策略未启用。
- `northbound_flow` 已不再只是“北向标的级短 TTL 缓存”这一条旧链路；现在还支持可选的 `money_flow_main` 资金流确认，但仅在
  live/paper 运行模式可用，未接入 backtest。
- `sector_leader_diffusion` 的行业映射已不是“东财 → BaoStock 降级”，而是 **BaoStock 主路径**。

### 盘中负载保护对策略集合的影响

`paper_trading_intraday.py` 先按白名单加载可运行策略，再根据 `IntradayLoadDecision.disabled_data_lanes` 做本轮剔除：

| 禁用数据层 | 本轮临时移除策略 |
| --- | --- |
| `events` | `announcement_event`、`regulatory_risk_suppression` |
| `northbound` | `index_rebalance`、`northbound_flow` |
| `dragon_tiger` | `dragon_tiger` |
| `sector_data` | `sector_leader_diffusion` |
| `minute_bars` | `hidden_accumulation`、`high_distribution_divergence`、`machine_oscillation_harvest`，以及元数据声明依赖 `minute_bars` 的策略 |
| `new_entries` | 不移除策略评估，但禁止新增开仓或加仓，只保留退出、减仓、止损和订单保护 |

负载状态为 `open` 时，候选集合主要收敛到当前持仓，且外部重数据层全部关闭；负载状态为 `half_open` 时，使用较小候选预算和缓存优先路径探测恢复。候选数量超过预算只表示 `candidate_budget` 裁剪，不构成策略停用或 overload 触发原因。

---

## 已完成的数据链路（按当前实现口径）

### Wave 1：事件链路 — `regulatory_risk_suppression` / `announcement_event` ✅

**当前实现**：

- `cninfo_provider.py`：调用巨潮资讯网公开 HTTP API 获取公告列表
- `event_provider.py`：巨潮 API 首选 + AkShare `stock_notice_report` 降级备选
- 先做关键词粗分，再对非 neutral 事件做 LLM 批量精判
- 评分结果冻结到 `event_score_snapshots`
- live / paper / backtest 三条链路均已可消费 `events + event_scores`

### Wave 2：北向资金链路 — `northbound_flow` ✅

**当前实现**：

- `akshare_provider.py:get_northbound_stock_statistics()` 提供标的级北向资金数据
- 因子 `compute_northbound_flow` 已兼容数值 / dict / DataFrame 格式
- 盘中路径使用 30 分钟短 TTL 缓存（由 `paper_trading_intraday.py` 自管）
- provider 侧对 `stock_hsgt_stock_statistics_em` 增加了 **30 分钟短熔断**，避免 qh 近期异常或空结果持续打不稳定接口
- `northbound_flow` 策略新增可选参数 `money_flow_confirm_min`：配置后会额外要求 `money_flow_main` 达标

### Wave 3：事件 + 北向联合 — `index_rebalance` ✅

**当前实现**：

- `akshare_provider.py:get_index_constituents_change()` 提供指数成分股变动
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

- `akshare_provider.py:get_dragon_tiger_standardized()` 输出标准化龙虎榜结构
- 盘中路径消费 **T-1 龙虎榜缓存**
- provider 侧已增加 **30 分钟短熔断**，避免 qh 近期异常或空结果反复命中不稳定接口

### Wave 6：行业板块成分 + 策略实现 — `sector_leader_diffusion` ✅

**当前实现**：

- `akshare_provider.py:get_industry_board_map()` 已收口到 **BaoStock 主路径**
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

- 当前主链路：**bridge `/quotes/snapshot` + pytdx**
- `stock_zh_a_spot_em` 与 `ulist.np/get` 已从主链路/预取链路移除
- 结论：后续不要再把 Eastmoney 实时行情源作为主链路候选写回文档

### 北向资金 / 龙虎榜

- `stock_hsgt_stock_statistics_em` 在 qh 近期不可作为稳定标的级源；`stock_lhb_detail_em(20260424)` 在 qh 可返回 85 行
- 现状是：**功能保留 + 30 分钟短熔断**，而不是“稳定可高频依赖”
- 结论：文档里应明确北向“近期贡献不稳定”和龙虎榜“源可用但 T-1 / 低频静态、缺少稳定事实表与覆盖统计”的真实边界，避免误解为稳定主链路或误判为数据源不可用

### 个股资金流向辅助确认

- `northbound_flow` 当前已支持可选 `money_flow_confirm_min`
- 背后数据源是 Eastmoney `qt/stock/fflow/kline/get`
- 运行边界：**仅 live / paper，未接入 backtest**
- 结论：这是辅助因子，不是新的主交易链路

---

## 已关闭决策项汇总（按当前实现修正）

### D1 — 事件/公告数据源选择 ✅ 已落地

**决策**：巨潮资讯网原生 HTTP API 首选 + AkShare 降级 + 关键词规则分类 + LLM 评分。  
**实现**：`cninfo_provider.py` + `event_provider.py`

### D2 — 北向资金数据粒度选择 ✅ 已落地

**决策**：标的级北向资金为主，接受其非高频稳定源属性；盘中仅做短 TTL + 短熔断使用。  
**补充**：`northbound_flow` 已支持可选 `money_flow_main` 作为当前日辅助确认。  
**实现**：`akshare_provider.get_northbound_stock_statistics()` + `northbound_flow.py`

### D3 — 分钟线数据源选择 ✅ 已落地

**决策**：分钟线已升级为 **GM Provider 前置，pytdx / BaoStock 回退**。  
**实现**：`realtime_market.py:get_minute_bars` + `baostock_provider.py`

### D4 — 龙虎榜数据消费方式 ✅ 已落地

**决策**：按市场事件聚合，允许无分钟线时降级；盘中取 T-1 静态数据。  
**实现**：`akshare_provider.get_dragon_tiger_standardized()`

### D5 — 板块龙头扩散策略 ✅ 已落地

**决策**：完整实现（行业板块映射接入 + 策略逻辑 + intraday 注入）。  
**实现**：`akshare_provider.get_industry_board_map()` + `sector_leader_diffusion.py` + `leader_strength` /
`sector_breadth`

### D6 — 逐笔数据（tick_data）基础设施选型

**决策**：暂不实现，待数据源选定后启动。
