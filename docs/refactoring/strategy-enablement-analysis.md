# 策略启用与盘中接入差距分析

更新时间：2026-04-10

> 本文档结合代码实现，记录两类差距：
> 1. 策略从 `EXPERIMENTAL` 到 `ENABLED` 还缺什么
> 2. 已经 `ENABLED` 的策略，盘中执行链路是否已经真正补齐

---

## 分析总览

| #  | 策略 code                        | 名称       | 阻塞类型                  | 难度    | 有实现 | 当前状态         |
|----|--------------------------------|----------|-----------------------|-------|-----|--------------|
| 1  | `hidden_accumulation`          | 隐蔽吸筹     | —                     | ⭐ 已启用 | ✅   | ✅ ENABLED    |
| 2  | `machine_oscillation_harvest`  | 机器震荡收割规避 | —                     | ⭐ 已启用 | ✅   | ✅ ENABLED    |
| 3  | `regulatory_risk_suppression`  | 监管风险压制规避 | ~~事件链路~~              | ⭐⭐    | ✅   | ✅ ENABLED    |
| 4  | `announcement_event`           | 公告事件驱动   | ~~事件链路~~              | ⭐⭐    | ✅   | ✅ ENABLED    |
| 5  | `northbound_flow`              | 北向资金跟踪   | ~~北向资金链路~~            | ⭐⭐    | ✅   | ✅ ENABLED    |
| 6  | `index_rebalance`              | 指数调仓流入   | ~~事件 + 北向~~           | ⭐⭐⭐   | ✅   | ✅ ENABLED    |
| 7  | `dragon_tiger`                 | 龙虎榜强势跟踪  | ~~龙虎榜 + 分钟线~~         | ⭐⭐⭐   | ✅   | ✅ ENABLED    |
| 8  | `high_distribution_divergence` | 高位出货背离规避 | ~~分钟线（硬阻塞）~~          | ⭐⭐⭐   | ✅   | ✅ ENABLED    |
| 9  | `tail_execution_continuation`  | 尾盘量价延续   | ~~分钟线（硬阻塞）~~          | ⭐⭐⭐   | ✅   | ✅ ENABLED    |
| 10 | `sector_leader_diffusion`      | 板块龙头扩散   | ~~行业板块成分数据~~          | ⭐⭐⭐⭐  | ✅   | ✅ ENABLED    |
| 11 | `impact_sweep_recovery`        | 冲击清扫恢复   | 分钟线 + tick_data + 无实现 | ⭐⭐⭐⭐⭐ | ❌   | EXPERIMENTAL |
| 11 | `liquidity_crash_recovery`     | 流动性崩溃恢复  | 分钟线 + tick_data + 无实现 | ⭐⭐⭐⭐⭐ | ❌   | EXPERIMENTAL |
| 11 | `intraday_execution_follow`    | 日内执行跟随   | 分钟线 + tick_data + 无实现 | ⭐⭐⭐⭐⭐ | ❌   | EXPERIMENTAL |
| 11 | `liquidity_toxicity_alert`     | 流动性毒性警报  | 分钟线 + tick_data + 无实现 | ⭐⭐⭐⭐⭐ | ❌   | EXPERIMENTAL |

> **2026-04-09 更新**：Wave 1~6 之外，盘中执行的 4 个补齐阶段（events、northbound、dragon_tiger、sector_data）也已完成并部署；除 `tick_data` 依赖策略外，其余 ENABLED 策略均已具备对应数据链路。

## 盘中执行可用性（2026-04-09）

下表用于回答一个更现实的问题：某策略即使已经 `ENABLED`，是否已经在 `paper_trading_intraday.py` 中真正拿到了所需数据。

| 策略 code | 状态 | 盘中是否可执行 | 盘中数据来源说明 |
|---|---|---|---|
| `opening_auction_continuation` | ENABLED | ✅ | 日线 + 实时快照 |
| `hidden_accumulation` | ENABLED | ✅ | 日线 + 实时分钟线 |
| `false_breakout_trap` | ENABLED | ✅ | 日线 + 实时快照 |
| `high_distribution_divergence` | ENABLED | ✅ | 日线 + 实时分钟线 |
| `machine_oscillation_harvest` | ENABLED | ✅ | 日线 + 实时分钟线 |
| `announcement_event` | ENABLED | ✅ | 盘中公告抓取 + LLM 评分缓存 |
| `regulatory_risk_suppression` | ENABLED | ✅ | 盘中公告抓取 + LLM 评分缓存 |
| `index_rebalance` | ENABLED | ✅ | 事件链路 + 北向短 TTL 缓存 |
| `northbound_flow` | ENABLED | ✅ | 北向标的级短 TTL 缓存 |
| `dragon_tiger` | ENABLED | ✅ | T-1 龙虎榜缓存 |
| `sector_leader_diffusion` | ENABLED | ✅ | 行业映射（东财→BaoStock 降级） + 15 分钟板块统计缓存（pytdx 涨跌幅） |
| `tail_execution_continuation` | ENABLED | ⚠️ 有条件 | 依赖实时分钟线，语义更偏尾盘时段 |
| `crowded_momentum_terminal` | ENABLED | ⚠️ 未纳入白名单 | 主要是慢变量风控，当前仍不在盘中白名单 |

其中，`tail_execution_continuation` 虽然已在当前 active 组的最新快照中进入盘中评估列表，但它更偏尾盘完成态策略，是否长期保留在盘中白名单仍取决于后续实盘表现。

---

## 已完成：Wave 1~5 数据链路打通（2026-04-03）

### Wave 1：事件链路 — `regulatory_risk_suppression` / `announcement_event` ✅

**实现方案**：

- 新建 `cninfo_provider.py`：调用巨潮资讯网公开 HTTP API（`/new/hisAnnouncement/query`）获取公告列表
- 重写 `event_provider.py`：巨潮 API 首选 + AkShare `stock_notice_report` 降级备选
- 基于公告标题的关键词规则事件分类：`regulatory` / `announcement_positive` / `announcement_negative` /
  `index_rebalance` / `neutral`
- 分类后先做关键词粗分，再对非 neutral 事件做 LLM 批量精判，结果冻结到 `event_score_snapshots`
- 回测服务逐交易日调用 `fetch_market_events()` → 按标的过滤 → 填入 `FactorContext.events` + `event_scores`

**Firecrawl 可行性测试结论**：firecrawl 可抓取巨潮搜索/列表页，但公告正文是 PDF 嵌入无法提取。巨潮自身的 HTTP API 更高效，
最终采用巨潮原生 API 方案。

### Wave 2：北向资金链路 — `northbound_flow` ✅

**实现方案**：

- 在 `akshare_provider.py` 新增 `get_northbound_stock_statistics()` 方法
- 调用 `ak.stock_hsgt_stock_statistics_em`（北向资金增持/减持排行），返回标的级 `{symbol: net_change_amount}` dict
- 回测服务逐交易日预加载 → 按标的查找 → 填入 `FactorContext.northbound`
- 因子 `compute_northbound_flow` 已兼容数值/dict/DataFrame 格式，无需修改

### Wave 3：事件 + 北向联合 — `index_rebalance` ✅

**实现方案**：

- 在 `akshare_provider.py` 新增 `get_index_constituents_change()` 方法，调用 `ak.index_stock_cons_csindex_em`
- 事件分类引擎中 `index_rebalance` 关键词匹配（"成分股调整/调入/调出/指数样本/纳入指数"）
- 因子 `compute_index_rebalance_score` 从 `ctx.events` 筛选 `event_type == "index_rebalance"` 的事件

### Wave 4：分钟线链路 — `high_distribution_divergence` / `tail_execution_continuation` ✅

**实现方案**：

- 新建 `baostock_provider.py`：通过 BaoStock `query_history_k_data_plus` 获取 5 分钟线历史数据
- 查询链路：TimescaleDB `minute_bars` → BaoStock API → upsert 回 `minute_bars`
- 模拟盘 scheduler 已接入收盘后预下载：对当日候选池预热当日分钟线
- 回测服务按需加载（仅当策略组包含依赖分钟线的策略时才调用 BaoStock）

### Wave 5：龙虎榜链路 — `dragon_tiger` ✅

**实现方案**：

- 在 `akshare_provider.py` 新增 `get_dragon_tiger_standardized()` 方法
- 将原始 DataFrame 转换为标准 `list[dict]` 格式：`{symbol, code, name, net_buy, net_buy_amount, buy_amount, sell_amount}`
- 采用市场事件聚合模式（全量龙虎榜数据传入 `FactorContext.dragon_tiger`）
- 允许无分钟线时降级运行（`dev_vwap` 缺失不阻断策略评估）
- 因子 `compute_dragon_tiger_strength` 已兼容 `list[dict]` 格式，无需修改

---

## 已完成：板块龙头扩散（2026-04-04）

### Wave 6：行业板块成分 + 策略实现 — `sector_leader_diffusion` ✅

**实现方案**：

- 在 `akshare_provider.py` 新增 `get_industry_board_map()` 方法
    - 主路径：调用 `ak.stock_board_industry_name_em()` 获取所有行业板块列表，并发获取每个板块的成分股（`ak.stock_board_industry_cons_em`，ThreadPoolExecutor 4 workers）
    - **降级路径（2026-04-10 新增）**：东财 `clist/get` 端点被封时，自动降级到 BaoStock `query_stock_industry()`，使用证监会行业分类（84 个行业，5512 只股票）
    - 构建双向映射：`symbol_to_industry` / `industry_to_symbols`，24 小时 Redis 缓存
- `FactorContext` 新增 `sector_data` 字段（`dict[str, Any]`）
- 新增两个因子：`leader_strength`（龙头综合强度）、`sector_breadth`（板块扩散度）
- 新建 `sector_leader_diffusion.py` 策略实现：
    - 龙头识别：涨幅领先 + 龙虎榜/北向加分
    - 板块扩散度 ≥ 20%（资金确实在扩散）
    - 当前标的不是龙头本身（追补涨，不追最高点）
    - 当前标的涨幅不过大（尚有补涨空间）
- 板块涨跌幅计算（2026-04-10 更新）：日线路径已从 `stock_zh_a_spot_em` 改为 pytdx `batch_get_quote_snapshots`，消除对被封端点的依赖

---

## 仍为 EXPERIMENTAL 的策略（4 个）

### 11-14. tick_data 依赖策略

`impact_sweep_recovery` / `liquidity_crash_recovery` / `intraday_execution_follow` / `liquidity_toxicity_alert`

**当前状态**：EXPERIMENTAL，无实现，`abr` 因子硬性不可用
**决策结果**：D6 回复"本模型暂不实现"，保持 EXPERIMENTAL 挂起。

**核心阻塞**：这 4 个策略均依赖逐笔成交（tick_data）计算主动买入比（ABR）、订单流失衡（OFI）等因子。当前无免费/低成本 L2 数据源接入。

**可选数据源对比**：

| 数据源            | 数据类型       | 实时性  | 成本           | A股覆盖  | 接入难度 | 备注                              |
|----------------|------------|------|--------------|-------|------|---------------------------------|
| **iTick**      | L2 逐笔 + 盘口 | 实时推送 | 付费（按标的数/并发数） | 全市场   | 中    | REST + WebSocket，需申请 API Key    |
| **QMT（迅投）**    | L2 逐笔 + 盘口 | 实时   | 券商端免费（需开通）   | 全市场   | 高    | 需安装本地客户端，Python SDK 仅支持 Windows |
| **恒生 XTDATA**  | L2 逐笔 + 快照 | 实时   | 付费           | 全市场   | 高    | 企业级，接入门槛高                       |
| **通达信/同花顺导出**  | 逐笔（延迟）     | T+1  | 免费（软件内导出）    | 全市场   | 低    | 手动导出，不适合自动化                     |
| **自建 tick 采集** | L1/L2      | 实时   | 基础设施成本       | 需要行情源 | 极高   | 需数据落盘 + 清洗 + 重放引擎               |

**启用路径**：待选定 tick 数据源后，实现 `abr` 因子 → 编写 4 个策略评估逻辑 → 注册表转 ENABLED。

---

## 已有数据源优化替代方案

### 分钟线数据源

| 数据源               | 优势                    | 劣势                       | 适用场景    |
|-------------------|-----------------------|--------------------------|---------|
| **BaoStock**（当前）  | 免费、5 分钟线历史、Python SDK | 速度慢（约 0.5s/标的/日）、仅支持历史查询 | 回测场景    |
| **AkShare 实时分钟线** | 免费、当日实时               | 仅支持当日数据，不支持历史查询          | 模拟盘实时场景 |
| **Tushare Pro**   | 1 分钟线历史、速度快           | 需积分/付费（高频数据需 5000+ 积分）   | 高频回测需求  |
| **通联 DataAPI**    | 专业级、多周期               | 企业付费                     | 生产级部署   |

**建议**：当前 BaoStock + TimescaleDB `minute_bars` 行存储 + scheduler 预下载的方案足以支撑回测与模拟盘。若分钟线拉取仍成为瓶颈，可再评估 Tushare Pro。

### 公告/事件数据源

| 数据源                                   | 优势          | 劣势                  | 适用场景            |
|---------------------------------------|-------------|---------------------|-----------------|
| **巨潮资讯网 API**（当前首选）                   | 免费、官方数据、结构化 | 仅公告标题（PDF 正文不可直接提取） | 公告事件分类 + LLM 评分 |
| **AkShare stock_notice_report**（当前降级） | 免费、集成简单     | 功能有限、接口不稳定          | 巨潮不可用时降级        |
| **东方财富公告 API**                        | 免费、数据丰富     | 非官方 API、可能变更        | 可作为第三降级源        |
| **Tushare 公告接口**                      | 结构化、含正文摘要   | 需积分                 | 需要公告正文分析时       |

**建议**：当前巨潮 + AkShare 双源 + LLM 评分方案已闭环。若需提升评分精度（如分析公告正文而非仅标题），可考虑接入 Tushare
公告正文或使用 firecrawl 抓取东财公告详情页。

### 北向资金数据源

| 数据源                   | 优势        | 劣势           | 适用场景        |
|-----------------------|-----------|--------------|-------------|
| **AkShare 标的级排行**（当前） | 免费、标的级粒度  | T+1 延迟、仅排行数据 | 回测 + 日频策略   |
| **AkShare 实时北向**      | 免费、分钟级更新  | 仅总量（沪/深股通合计） | 模拟盘日内监控     |
| **东方财富实时北向**          | 分钟级、个股级   | 非官方接口        | 日内策略（需自行封装） |
| **Wind/同花顺 iFind**    | 专业级、实时个股级 | 企业付费         | 生产级部署       |

**建议**：当前 T+1 标的级数据足以支撑 `northbound_flow` 策略的回测场景。若需日内级别北向跟踪，可接入东方财富实时接口。

---

## 已关闭决策项汇总

### D1 — 事件/公告数据源选择 ✅ 已落地

**决策**：巨潮资讯网原生 HTTP API 首选 + AkShare 降级 + 关键词规则分类（接受）
**指数调仓**：AkShare `index_stock_cons_csindex_em`
**实现**：`cninfo_provider.py` + `event_provider.py` 重写

### D2 — 北向资金数据粒度选择 ✅ 已落地

**决策**：标的级跟踪（AkShare `stock_hsgt_stock_statistics_em`），接受 T+1 延迟
**实现**：`akshare_provider.get_northbound_stock_statistics()`

### D3 — 分钟线历史数据源选择 ✅ 已落地

**决策**：BaoStock 5 分钟线，落库到 TimescaleDB `minute_bars`，并在收盘后预下载当日候选池当日分钟线
**实现**：`baostock_provider.py` + `MinuteBar` 模型 + `paper_trading_scheduler.py` 预下载接入

### D4 — 龙虎榜数据消费方式 ✅ 已落地

**决策**：按市场事件聚合，允许无分钟线时降级
**实现**：`akshare_provider.get_dragon_tiger_standardized()`

### D5 — 板块龙头扩散策略 ✅ 已落地

**决策**：完整实现（行业板块成分数据接入 + 策略逻辑编写）
**实现**：`akshare_provider.get_industry_board_map()` + `sector_leader_diffusion.py` + `leader_strength` /
`sector_breadth` 因子

### D5.1 — 板块龙头扩散的盘中接入 ✅ 已落地

**决策**：直接在 intraday 复用 `PaperTradingService._compute_sector_stats_simple()`，不提前抽共享 helper。

**实现**：

- `paper_trading_intraday.py` 新增 `_SECTOR_INTRADAY_STRATEGIES = {"sector_leader_diffusion"}`
- 新增 15 分钟 `_sector_cache`
- 在 northbound / dragon_tiger 之后加载 `industry_map + day_sector_stats`
- 按 symbol 组装 `sector_data` 注入 `FactorContext`

### D6 — 逐笔数据（tick_data）基础设施选型

**决策**：暂不实现，待数据源选定后启动
