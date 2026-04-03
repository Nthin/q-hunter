# Provider 能力遗留说明

更新时间：2026-04-04

## 历史已处理

- 日线 `turnover_rate` 统一回到**比例值**契约：`0.02 == 2%`
- `get_stock_list()` provider 失败不再被吞成空候选池
- 回测与模拟盘统一只加载 `StrategyStatus.ENABLED` 的正式策略
- `data_dependencies` 改按"策略实现可能访问到的原始数据"维护；凡实现会读取 `dev_vwap` 等分钟线派生因子，即使缺失时可降级运行，也显式标注
  `minute_bars`

## 已闭环的数据链路

### 1. 事件链路 ✅

- `cninfo_provider.py`：巨潮资讯网 HTTP API（`/new/hisAnnouncement/query`）获取公告列表
- `event_provider.py`：巨潮首选 + AkShare `stock_notice_report` 降级
- 关键词规则事件分类：`regulatory` / `announcement_positive` / `announcement_negative` / `index_rebalance` / `neutral`
- `score_events()` 链路：关键词粗分 → LLM 精判（`LLM_PROVIDER_TYPE=openai` 时）→ 批量冻结到 `event_score_snapshots` 表
- 支撑策略：`regulatory_risk_suppression`、`announcement_event`、`index_rebalance`

### 2. 北向资金链路 ✅

- `akshare_provider.get_northbound_stock_statistics()`
- 调用 `ak.stock_hsgt_stock_statistics_em`（北向资金增持/减持排行）
- 标的级 `dict[str, float]`，T+1 延迟
- 支撑策略：`northbound_flow`、`index_rebalance`

### 3. 龙虎榜链路 ✅

- `akshare_provider.get_dragon_tiger_standardized()`
- `stock_lhb_detail_em` → 标准 `list[dict]`：`{symbol, code, name, net_buy, ...}`
- 市场事件聚合（全量传入 `FactorContext.dragon_tiger`）
- 支撑策略：`dragon_tiger`、`sector_leader_diffusion`

### 4. 分钟线链路 ✅

- `baostock_provider.py`：BaoStock 5 分钟线历史数据
- 查询链路：PostgreSQL 缓存表 `minute_bar_cache` → BaoStock API → 写回缓存
- 按需加载（仅当策略组包含 `_MINUTE_BAR_STRATEGIES` 中的策略时）
- 支撑策略：`tail_execution_continuation`、`high_distribution_divergence`
- 降级运行：`hidden_accumulation`、`machine_oscillation_harvest`、`dragon_tiger`

### 5. 指数成分变更 ✅

- `akshare_provider.get_index_constituents_change()`
- `ak.index_stock_cons_csindex_em` 获取指数历史成分股变更
- 支撑策略：`index_rebalance`

### 6. 行业板块成分 ✅

- `akshare_provider.get_industry_board_map()`
- `ak.stock_board_industry_name_em()` + `ak.stock_board_industry_cons_em()` 并发获取
- 双向映射：`symbol_to_industry` / `industry_to_symbols`，24 小时内存缓存
- 回测服务预加载一次，逐日计算板块统计（扩散度、龙头识别）
- 支撑策略：`sector_leader_diffusion`

### 7. LLM 事件评分精判 ✅

- `llm_scorer.py`：OpenAI 兼容协议（openai SDK），兼容 OpenRouter/DeepSeek/通义千问等
- prompt 针对 A 股公告场景：system 角色"A 股公告分析专家"，输出 `{score, risk_flag, reasoning}` JSON
- 评分链路：关键词粗分 → LLM 精判（仅非 neutral 事件调用，节省 ~80% API 调用）→ 批量冻结
- 评分冻结机制：同一 `event_fingerprint` 只评分一次，持久化到 `event_score_snapshots` 表
- 配置项统一到 `.env`：`LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL` / `LLM_TEMPERATURE` 等

### 8. 模拟盘数据装载对齐 ✅

- `paper_trading_service.py` 的 `execute_daily()` 已对齐回测服务的完整数据装载逻辑
- 预加载市场级数据：事件（巨潮+LLM评分）、北向资金标的级、龙虎榜、行业板块成分
- 按标的填充 `FactorContext`：`events` / `event_scores` / `northbound` / `dragon_tiger` / `sector_data` / `minute_bars`
- 分钟线：BaoStock 历史线按需加载（仅当策略组包含分钟线依赖策略时）
- 板块统计：通过 AkShare 实时行情 `stock_zh_a_spot_em()` 获取当日涨跌幅，计算扩散度和龙头识别
- `provider_manifest` 更新为 `akshare/baostock/cninfo/event_provider: active`

## 仍待后续补充的能力

### 1. tick_data 链路（Phase 3）

涉及策略：`impact_sweep_recovery` / `liquidity_crash_recovery` / `intraday_execution_follow` / `liquidity_toxicity_alert`

当前状态：D6 决策"暂不实现"，4 个策略保持 EXPERIMENTAL。

待补内容（Phase 3 启动后）：

- `FactorContext` 增加 `tick_data` 字段
- 实现 `abr`（主动买入比）因子
- 编写 4 个策略逻辑

可选数据源：

| 数据源        | 类型         | 成本    | 接入难度 | 备注               |
|------------|------------|-------|------|------------------|
| iTick      | L2 逐笔 + 盘口 | 付费    | 中    | REST + WebSocket |
| QMT（迅投）    | L2 逐笔 + 盘口 | 券商端免费 | 高    | 仅 Windows        |
| 恒生 XTDATA  | L2 逐笔 + 快照 | 企业付费  | 高    | 企业级              |
| 自建 tick 采集 | L1/L2      | 基础设施  | 极高   | 需数据落盘+重放引擎       |
