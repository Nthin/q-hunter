# Provider 能力遗留说明

更新时间：2026-04-09

## 历史已处理

- 日线 `turnover_rate` 统一回到**比例值**契约：`0.02 == 2%`
- `get_stock_list()` provider 失败不再被吞成空候选池
- 回测与模拟盘统一只加载 `StrategyStatus.ENABLED` 的正式策略
- `data_dependencies` 改按"策略实现可能访问到的原始数据"维护；凡实现会读取 `dev_vwap` 等分钟线派生因子，即使缺失时可降级运行，也显式标注
  `minute_bars`
- AkShare 日线已支持 partial cache + 增量补缺：优先读 Redis/磁盘缓存，再只拉缺失交易日区间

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
- 盘中执行已补齐短 TTL 链路：`paper_trading_intraday.py` 通过 `skip_cache=True` 绕过 provider 的 8 小时内存缓存与 7 天磁盘缓存，改由 intraday 模块自行维护 30 分钟缓存

### 3. 龙虎榜链路 ✅

- `akshare_provider.get_dragon_tiger_standardized()`
- `stock_lhb_detail_em` → 标准 `list[dict]`：`{symbol, code, name, net_buy, ...}`
- 市场事件聚合（全量传入 `FactorContext.dragon_tiger`）
- 支撑策略：`dragon_tiger`、`sector_leader_diffusion`
- 盘中执行使用 T-1 龙虎榜：`paper_trading_intraday.py` 按交易日历解析前一交易日并做日内缓存，避免在盘中误拉取当日尚未发布的龙虎榜

### 4. 分钟线链路 ✅

- `baostock_provider.py`：BaoStock 5 分钟线历史数据
- 查询链路：TimescaleDB `minute_bars` → BaoStock API → upsert 回 `minute_bars`
- `paper_trading_scheduler.py` 已接入收盘后预下载：对当日候选池预热当日分钟线
- 按需加载（仅当策略组包含 `_MINUTE_BAR_STRATEGIES` 中的策略时）
- 盘中执行通过 PyTDX `get_minute_bars()` 获取实时分钟线，BaoStock 仅作为历史数据与降级来源
- 支撑策略：`tail_execution_continuation`、`high_distribution_divergence`
- 降级运行：`hidden_accumulation`、`machine_oscillation_harvest`、`dragon_tiger`

### 5. PyTDX 实时行情链路 ✅

- `pytdx_provider.py`：基于通达信公共 HQ 节点的实时行情数据源
- `batch_get_quote_snapshots(symbols)`：按 50 只分组批量获取实时快照（价格、成交量、买卖盘口）
- `get_minute_bars(symbol, freq, count)`：获取盘中实时分钟线（1m/5m/15m）
- 节点自动择优：启动时测速选择最快的公共 HQ 节点
- 支撑链路：盘中执行的核心实时数据源

### 6. 盘中行情聚合网关 ✅

- `realtime_market.py`：`RealtimeMarketDataProvider` 统一盘中行情入口
- 三级数据源降级链路：gmtrade_bridge → PyTDX → AkShare
- `prefetch_snapshots(symbols)`：批量预取并缓存到 `_pytdx_cache`，盘中执行前调用
- `clear_prefetch_cache()`：每轮盘中执行结束后清理缓存，避免过期数据
- 支撑链路：`paper_trading_intraday.py` 盘中候选扫描与因子计算

### 7. 指数成分变更 ✅

- `akshare_provider.get_index_constituents_change()`
- `ak.index_stock_cons_csindex_em` 获取指数历史成分股变更
- 支撑策略：`index_rebalance`

### 8. 行业板块成分 ✅

- `akshare_provider.get_industry_board_map()`
- `ak.stock_board_industry_name_em()` + `ak.stock_board_industry_cons_em()` 并发获取
- 双向映射：`symbol_to_industry` / `industry_to_symbols`，24 小时内存缓存
- 回测服务预加载一次，逐日计算板块统计（扩散度、龙头识别）
- 支撑策略：`sector_leader_diffusion`
- 盘中执行已补齐 `sector_data`：复用 `PaperTradingService._compute_sector_stats_simple()`，以 15 分钟 TTL 缓存板块扩散度与龙头识别结果

### 9. LLM 事件评分精判 ✅

- `llm_scorer.py`：OpenAI 兼容协议（openai SDK），兼容 OpenRouter/DeepSeek/通义千问等
- prompt 针对 A 股公告场景：支持单条与批量 JSON 输出
- 评分链路：关键词粗分 → LLM 批量精判（仅非 neutral 事件调用）→ 批量冻结
- 评分冻结机制：`event_score_snapshots` 使用 PostgreSQL `ON CONFLICT DO NOTHING` 去重写入；返回值 `frozen` 与数据库中真实 `frozen=True` 状态保持一致
- 配置项统一到 `.env`：`LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL` / `LLM_TEMPERATURE` 等

### 10. 模拟盘数据装载对齐 ✅

- `paper_trading_service.py` 的 `execute_daily()` 已对齐回测服务的完整数据装载逻辑
- 预加载市场级数据：事件（巨潮+LLM评分）、北向资金标的级、龙虎榜、行业板块成分
- 按标的填充 `FactorContext`：`events` / `event_scores` / `northbound` / `dragon_tiger` / `sector_data` / `minute_bars`
- 分钟线：优先读 `minute_bars`，未命中再走 BaoStock；scheduler 在收盘后预下载当日候选池的当日分钟线
- 板块统计：通过 AkShare 实时行情 `stock_zh_a_spot_em()` 获取当日涨跌幅，计算扩散度和龙头识别
- `provider_manifest` 更新为 `akshare/baostock/cninfo/event_provider: active`
- 盘中执行：`paper_trading_intraday.py` 通过 `RealtimeMarketDataProvider` 获取实时快照和分钟线，独立于每日收盘决策的数据装载流程

### 11. 盘中数据链四阶段补齐 ✅

截至 2026-04-09，盘中执行已按从低风险到高风险的顺序补齐以下 4 个阶段：

1. `events / event_scores`
   - 盘中首次 tick 复用 `fetch_market_events()` + `score_events()`
   - intraday 模块按 `trade_date` 做模块级缓存
   - 放开策略：`announcement_event`、`regulatory_risk_suppression`
2. `northbound`
   - provider 新增 `skip_cache=True` 模式，避免盘中半成品数据污染日级缓存
   - intraday 自管 30 分钟短 TTL 缓存
   - 放开策略：`index_rebalance`、`northbound_flow`
3. `dragon_tiger`
   - 盘中固定消费 T-1 龙虎榜
   - 按 `trade_date -> prev_trade_date` 做整天缓存
   - 放开策略：`dragon_tiger`
4. `sector_data`
   - 复用 `_compute_sector_stats_simple()` 计算板块扩散度与龙头
   - intraday 自管 15 分钟短 TTL 缓存
   - 放开策略：`sector_leader_diffusion`

这四阶段完成后，除了依赖 `tick_data` 的 4 个 EXPERIMENTAL 策略，其他 ENABLED 策略已经全部具备对应的数据装载链路。

### 12. 模拟盘查询/展示口径对齐 ✅

本轮同时补齐了查询 API 与前端展示侧的几个历史口径问题：

- `paper_trading` / `backtest` 的交易明细响应新增 `trigger_strategy_name`
- 决策快照 payload 中的 `hunt_signals` / `avoid_hits` 新增 `strategy_name`
- 模拟交易会话与详情响应统一返回 `current_equity`、`available_cash`、`market_value`、`position_count`
- `positions` 接口只返回 `quantity > 0` 的活跃持仓，避免零仓记录污染详情页
- 对已成交卖出单补算 `gross_pnl` / `net_pnl`，避免逐笔交易收益列长期为空
- 会话详情前端把历史日快照与 `current_equity` 合并显示，避免 KPI 已变化但权益曲线不动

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
