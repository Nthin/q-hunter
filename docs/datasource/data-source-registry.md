# 数据源全景登记表

更新时间：2026-05-07

> 本文档记录系统各维度数据的实际使用数据源链路（含降级路径）、缓存策略，以及当前受限或不可接入的数据路径。
>
> 数据源状态只以 **qh** 目标环境（`ssh qh`，容器 `q_hunter_app`）实测为准；历史其他环境或网络路径结论不作为接入依据。

> **2026-05-06 起 `AkshareProvider` 已按数据维度拆为 1 base + 4 sub-provider**：
> `akshare_provider_base.py`（共享缓存 / 熔断器 / 重试 / HTTP helper / symbol 转换）
> + `akshare_bars_provider.py`（日线 / 分钟线 / 交易日历 / 指数成分变更）
> + `akshare_market_flow_provider.py`（北向 / 龙虎榜 / 公告 / 行业板块映射 / 板块成分 / 已下线资金流与宽度兼容签名）
> + `akshare_security_master_provider.py`（A 股列表 / 个股股本 / 业务基础信息 / 股东高管变动 / 业绩预测 / daily_basic 估值）
> + `akshare_sector_provider.py`（同花顺概念板块 / 业绩预告 / 财报预约）。
> 调用方实例化方式不变（仍 `AkshareProvider()`），访问改走子属性 `provider.bars` / `provider.market_flow` / `provider.security_master` / `provider.sector`；各方法签名 / 返回结构 / 缓存 key / TTL 与拆分前完全一致。本登记表中的「代码入口」列已按新文件归属更新。

---

## 一、各维度数据使用链路

### 1. 日线 OHLCV

| 项目       | 说明                                                   |
|----------|------------------------------------------------------|
| 主数据源     | AkShare`stock_zh_a_daily`（新浪源）                       |
| Fallback | GM Provider（经 gmtrade bridge 获取日线）                   |
| 缓存层级     | 进程内 TTL → Redis 增量缓存 → API；API 命中后同步写 `daily_bars` 表 |
| 代码入口     | `akshare_bars_provider.py:BarsProvider.get_daily_bars`（facade `provider.bars.get_daily_bars`） |
| 消费方      | 全部策略因子计算（技术指标、价量、动量等）                                |

### 2. 盘中实时行情

| 项目       | 说明                                                                                                                                 |
|----------|------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | gmtrade bridge`/quotes/snapshot` + pytdx（bridge 优先，pytdx 补齐/回退）                                                                    |
| Fallback | 缺 `last_price` 时按新浪 HTTP → 腾讯 HTTP 补齐；`prev_close` 仅取 bridge / pytdx / 新浪 / 腾讯快照字段，不在实时链路额外调用历史日线回填；`turnover_rate` 由 pytdx 流通股本自算 |
| 缓存层级     | pytdx`prefetch_snapshots` 批量预取 → 新浪/腾讯按序补齐；bridge 侧带短熔断                                                                            |
| 代码入口     | `realtime_market.py:get_snapshot`                                                                                                  |
| 消费方      | 盘中策略评估、板块统计涨跌幅计算                                                                                                                   |
| 备注       | 2026-04-29 qh 盘中复测确认东财`ulist.np/get` 仍 `RemoteDisconnected`，已从实时快照 fallback 链路移除；`stock_zh_a_spot_em` 仍保留为不可用告警项                   |

### 3. 5 分钟线

| 项目           | 说明                                                                                                                        |
|--------------|---------------------------------------------------------------------------------------------------------------------------|
| 盘中路径         | `realtime_market.py:get_minute_bars`：GM Provider（经 gmtrade bridge 获取分钟线） → pytdx → BaoStock`query_history_k_data_plus`    |
| 回测 / 日级模拟盘路径 | `baostock_provider.py:get_minute_bars`：先读 `minute_bars` 缓存表 → GM Provider → BaoStock`query_history_k_data_plus`，不经过 pytdx |
| 持久化          | `minute_bars` 表缓存（读取命中后直接返回；GM / BaoStock 命中后写回）                                                                          |
| 消费方          | hidden_accumulation、high_distribution_divergence、machine_oscillation_harvest                                              |

### 4. 北向资金（标的级）

| 项目       | 说明                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
|----------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | AkShare`stock_hsgt_hold_stock_em(market="北向", indicator="今日排行")`                                                                                                                                                                                                                                                                                                                                                                                              |
| Fallback | 无                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| 缓存层级     | 进程内内存缓存 4h，不写磁盘 / 不走 Redis（避免陈旧快照被持久化）；MISSING_DATA 走 15 分钟短缓存                                                                                                                                                                                                                                                                                                                                                                                                |
| 代码入口     | `akshare_market_flow_provider.py:MarketFlowProvider.get_northbound_holdings_today_rank`（facade `provider.market_flow.get_northbound_holdings_today_rank`），熔断器`akshare_provider_base.py:northbound_holdings_today_breaker`                                                                                                                                                                                                                                                                                                                                                              |
| 消费方      | northbound_flow 策略；横向分位预聚合 `_build_cross_section_factors` 中 `northbound_flow` base                                                                                                                                                                                                                                                                                                                                                                            |
| 备注       | 字段语义：`今日增持估计-市值`（万元，正=净买入估算 / 负=净卖出）；返回包含 `代码 / 日期 / 今日增持估计-市值`，code 取 6 位 zfill。**事实可用性 ≈ 0**：实测 AkShare 该接口长期返回 2024-08-16 历史快照（lag_days≈600+），provider 内置 7 天 lag 阈值，超过阈值自动降级为 `MISSING_DATA(snapshot_lag_too_large)`，因此 `northbound_flow` 因子在主链上保持 unavailable，相关策略横向分位不可用时 fallback 到 legacy_score。Eastmoney `RPT_MUTUAL_STOCK_NORTHSTA` 同样最新停在 2024-08-16，`RPT_MUTUAL_HOLDSTOCKNORTH_STA` 仅为低频季度持股辅源；雪球北向未验证出可消费的标的级今日净流入接口。当前不得去掉 provider 7 天 lag 阈值。 |

### 5. 北向资金（总量级）

| 项目       | 说明                                                      |
|----------|---------------------------------------------------------|
| 主数据源     | AkShare`stock_hsgt_hist_em(symbol="北向资金")`              |
| Fallback | 无                                                       |
| 缓存层级     | 进程内缓存                                                   |
| 代码入口     | `akshare_market_flow_provider.py:MarketFlowProvider.get_northbound_flow`（facade `provider.market_flow.get_northbound_flow`） |
| 消费方      | 当前未接入 `northbound_flow` 因子；仅保留 provider 能力，可作为后续市场级背景数据 |

### 6. 龙虎榜

| 项目       | 说明                                                                                                                                                                                                 |
|----------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | AkShare`stock_lhb_detail_em` → 标准化处理                                                                                                                                                               |
| Fallback | 无                                                                                                                                                                                                  |
| 缓存层级     | 进程内缓存 → Redis 静态缓存（7 天 TTL）/ 盘中按 trade_date 缓存（T-1 静态数据）/ 30 分钟短熔断                                                                                                                                 |
| 代码入口     | `akshare_market_flow_provider.py:MarketFlowProvider.get_dragon_tiger_standardized`（facade `provider.market_flow.get_dragon_tiger_standardized`），熔断器`akshare_provider_base.py:dragon_tiger_breaker`                                                                                                                                            |
| 消费方      | dragon_tiger 策略、板块统计龙头评分                                                                                                                                                                           |
| 备注       | qh 容器调用 `ak.stock_lhb_detail_em(start_date="20260424", end_date="20260424")` 返回 85 行，源可用；但近期策略快照 100/100 `not_triggered` 表示目标标的未贡献或消费链路 / 样本未命中，不等同数据源不可用；仍不建议进入高频热路径，原因是 T-1 / 低频静态源且缺少稳定事实表与覆盖统计 |

### 7. 公告事件

| 项目       | 说明                                                                                                                                                                                                                                                                                                                                                                                        |
|----------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | 巨潮 CnInfo API（`cninfo_provider.py:query_announcements`）                                                                                                                                                                                                                                                                                                                                   |
| Fallback | 单标的 `fetch_events` 无巨潮事件时回退 AkShare`stock_notice_report`；全市场 `fetch_market_events` 当前只查 CnInfo，不回退 AkShare                                                                                                                                                                                                                                                                                |
| 缓存层级     | 内存 TTL 缓存 / 盘中按 trade_date 缓存                                                                                                                                                                                                                                                                                                                                                             |
| 代码入口     | `event_provider.py:fetch_market_events/fetch_events/build_symbol_event_view`                                                                                                                                                                                                                                                                                                              |
| 消费方      | announcement_event、regulatory_risk_suppression                                                                                                                                                                                                                                                                                                                                            |
| 备注       | qh 实测 GET 方式旧参数和新参数均不可靠 / 500，不作为可用结论；代码使用 POST。POST 全市场 `column=szse` / `sse` + `seDate` 可返回公告，示例 2026-04-20~2026-04-26 总量 59847；**巨潮服务端无视客户端传入的 `pageSize`，固定每页 ~30 条**，分页终止以接口返回 `hasMore=False` 为准。2026-05-06 起 `fetch_market_events` 已支持翻页（`settings.event_market_max_pages` 默认 20，单 column 累积至 `hasMore=False` 或达到上限）+ `target_symbols` 过滤（默认 = `execution_candidates ∪ positions`，限制评分范围避免无效 LLM 调用）。POST 单标的仅 `stock=600519` 返回 0，`stock=600519,gssh0600519` 可返回 2 条，说明单标的需要 orgId 组合或先查全市场 / 证券映射；新参数 `column=szse_main;sse` + `securitiesCode/startDate/endDate` POST 返回 HTTP 500，不接入 |

### 8. 事件 LLM 评分

| 项目       | 说明                                                                                                                                                                                                                                                                                                                              |
|----------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | OpenAI 兼容协议 LLM（`llm_scorer.py`，配置项 `LLM_*`）                                                                                                                                                                                                                                                                                    |
| Fallback | 关键词粗分（无 LLM 时降级）                                                                                                                                                                                                                                                                                                                |
| 持久化      | `event_score_snapshots` 表冻结（同一事件不重复评分）                                                                                                                                                                                                                                                                                          |
| 代码入口     | `event_provider.py:score_events`                                                                                                                                                                                                                                                                                                |
| 消费方      | announcement_event、regulatory_risk_suppression                                                                                                                                                                                                                                                                                  |
| 备注       | 评分链路：冻结缓存 → 关键词粗分 → 仅 4 类 LLM-worthy 事件（regulatory / announcement_positive / announcement_negative / index_rebalance）走 LLM → 批量分片（`llm_batch_size`）→ 持久化冻结。2026-05-06 起 `score_events` 支持 `llm_call_budget` per-run cap（`settings.llm_call_budget_per_run` 默认 200），超出预算的 LLM-worthy 事件回落到 keyword 评分；manifest 记录 `llm_budget` / `llm_truncated` 计数。 |

### 8.1 标的级 THS 低频事件增强

| 项目       | 说明                                                                                                                                                                                     |
|----------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | AkShare THS / Eastmoney 低频接口：`stock_zyjs_ths`、`stock_ggcg_em`、`stock_gdfx_holding_change_em`、`stock_profit_forecast_em`                                                                |
| Fallback | 无；不可用时跳过该低频增强，不影响公告主链                                                                                                                                                                  |
| 缓存层级     | 内存 TTL；主营业务按日级缓存，高管/股东/盈利预测按 4 小时缓存                                                                                                                                                    |
| 代码入口     | `akshare_security_master_provider.py:SecurityMasterProvider.get_stock_business_info/get_management_change/get_shareholder_change/get_profit_forecast`（facade `provider.security_master.<method>`） → `event_provider.py:fetch_events/build_symbol_event_view/score_events` |
| 消费方      | `announcement_event`、`regulatory_risk_suppression`，以及 backtest / paper / intraday 共享的 symbol 事件视图                                                                                      |
| 备注       | 属低频增强源；主营业务在 symbol 增量评分时进入评分文本，股东/高管/盈利预测只在单标的 `fetch_events` / `build_symbol_event_view` 中转成 symbol 级`RawEventItem` 后参与增量评分；全市场 `fetch_market_events` 不加载这些低频增强；**全球资讯未接入本轮主链**      |

### 9. 行业板块映射

| 项目       | 说明                                                                                   |
|----------|--------------------------------------------------------------------------------------|
| 主数据源     | BaoStock`query_stock_industry`（证监会行业分类）                                              |
| Fallback | 无                                                                                    |
| 缓存层级     | 进程内缓存 → Redis 静态缓存（24 小时 TTL）                                                        |
| 代码入口     | `akshare_market_flow_provider.py:MarketFlowProvider.get_industry_board_map`（facade `provider.market_flow.get_industry_board_map`） → 内部走 BaoStock 主路径 `_get_industry_board_map_baostock` |
| 消费方      | sector_leader_diffusion 策略                                                           |
| 备注       | 东财`stock_board_industry_name_em` / `stock_board_industry_cons_em` 已从代码移除，历史原因见第二、三部分 |

### 9.1 THS 概念板块映射与语义增强

| 项目       | 说明                                                                                                                                                           |
|----------|--------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | AkShare`stock_board_concept_name_ths` + `stock_board_concept_cons_ths`                                                                                       |
| Fallback | BaoStock 行业映射继续作为`sector_data` 兜底来源                                                                                                                          |
| 缓存层级     | 进程内缓存 + Redis 静态缓存（12 小时 TTL）；构建期带时间预算与连续失败阈值                                                                                                                |
| 代码入口     | `akshare_sector_provider.py:SectorProvider.get_ths_sector_map/get_ths_sectors_by_symbol`（facade `provider.sector.<method>`） → `strategy_runtime.py:resolve_symbol_sector_data`                                |
| 消费方      | `paper_trading_daily.py` 主循环、`paper_trading_intraday.py`、`backtest_service.py` 的 `sector_data` 构建；`sector_leader_diffusion`、`leader_strength`、`sector_breadth` |
| 备注       | THS 优先用于更细粒度题材语义；若 THS 映射缺失或无统计结果，自动回退 BaoStock 行业分类                                                                                                         |

### 10. 板块涨跌幅统计

| 项目      | 说明                                                                                                                                 |
|---------|------------------------------------------------------------------------------------------------------------------------------------|
| 盘中路径    | 先由 `prefetch_snapshots` 预取 PyTDX → 新浪 → 腾讯快照，`_build_realtime_returns_from_gateway` 再以 `include_bridge=False` 读取缓存计算涨跌幅，不调用 bridge |
| 日级模拟盘路径 | 仅当 `pytdx_enabled` 时用 pytdx`batch_get_quote_snapshots` 批量获取 `last_price` / `prev_close` 计算涨跌幅；否则返回空统计                              |
| 缓存层级    | 盘中 15 分钟 TTL / 日线无持久化                                                                                                              |
| 代码入口    | `paper_trading_candidates.py:CandidatePoolService.compute_sector_stats_simple`（facade `svc.candidates.compute_sector_stats_simple`）                                                                            |
| 消费方     | sector_leader_diffusion 策略                                                                                                         |

### 11. A 股列表（候选池粗筛）

| 项目       | 说明                                                                                                                                                                         |
|----------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | GM Provider `get_instrumentinfos(symbols="SHSE.*, SZSE.*")`（可用时优先，携带 board/listed_date/股本字段）                                                                               |
| Fallback | Redis 静态缓存 → AkShare`stock_info_a_code_name`（非东财 `clist/get`）                                                                                                              |
| 缓存层级     | 进程内缓存 → Redis 静态缓存（24 小时 TTL）；GM 命中、Redis 命中或 AkShare 命中都会回填 `security_instruments`                                                                                        |
| 代码入口     | `akshare_security_master_provider.py:SecurityMasterProvider.get_stock_list`（facade `provider.security_master.get_stock_list`）                                                                                                                                       |
| 消费方      | 回测 / 模拟交易候选池粗筛                                                                                                                                                             |
| 备注       | `stock_zh_a_spot_em` 已不再作为降级路径接入；股票列表结果会继续回填 `security_instruments`，但主列表源并不稳定携带完整股本字段；`total_shares` / `float_shares` 当前已通过雪球 screener 低频补空显著改善，仍需按覆盖率、新鲜度和异常率判断是否可作为硬过滤输入 |

#### 11.1 `security_instruments` 静态证券元数据现状

- 设计目标：承接 GM 股票列表、AkShare 股票列表增强、雪球 screener 批量补空，以及 AkShare / 雪球 / BaoStock 单标的补空链路回填的
  `listed_date`、`total_shares`、`float_shares` 等静态字段，供
  `exclude_new_listing_days_lt` 与 `min_market_cap` 等 selection filters 使用。
- 线上现状：截至 2026-04-26 核查，qh 当前 `security_instruments` 中 6 位股票代码 5511 条，`total_shares` 与
  `float_shares` 覆盖各 4920 条。此前“股本字段几乎为空”的状态已通过低频补空显著改善，但仍不是无需治理的完成态。
- 雪球 screener 实测：在 qh 服务器先访问 `/hq` 预热后，调用
  `v5/stock/screener/quote/list.json?page=<n>&size=90&order=asc&order_by=symbol&market=CN&type=sh_sz`，56 页返回
  5000 行，完整覆盖激进型主策略组 2026-04-24 的 1584 个 execution candidate；`total_shares` / `float_shares`
  校验为 1584/1584 有效。已部署并执行一次低频补空预热：`pages=56`、`fetched_rows=5000`、有效记录 5000、
  `updated_total_shares=4919`、`updated_float_shares=4919`、`errors=0`。
- 数据源角色：GM 股票列表是当前股票列表优先源；雪球 screener 可作为 `total_shares` / `float_shares` 的低频批量补空源；雪球
  company profile 仅用于单标的上市日期兜底；BaoStock 用于单标的上市日期兜底。
  不应把雪球描述为静态元数据主源，也不应让它成为盘中实时依赖。雪球没有 `free_share` / `free_shares`，不得描述为可提供自由流通股本；
  `float_market_capital` 只适合用于校验，不作为静态元数据落库。
- 影响：`selection_filters.min_market_cap` 当前由 `daily_bars.close × security_instruments.total_shares`
  动态派生总市值，单位按亿元比较；当派生链路整体 ready 时会执行真实硬过滤；单标的缺少 close / 股本时仅该标的跳过市值比较，可能放宽实际筛选口径。
  `daily_basic.total_shares` / `daily_basic.float_shares` 仍只是辅助字段，不直接参与硬过滤。
- 结论：当前应将 `security_instruments` 视为“表结构、回填链路与股本低频补空已可用，支持 `min_market_cap`
  部分硬过滤；但覆盖率、新鲜度、异常率仍需治理，未覆盖标的会跳过市值比较”。

### 12. 交易日历

| 项目       | 说明                                                                                 |
|----------|------------------------------------------------------------------------------------|
| 主数据源     | GM Provider（优先）                                                                    |
| Fallback | Redis 全量日历缓存 → AkShare`tool_trade_date_hist_sina`；仅盘中 T-1 推算在交易日历不可用时降级为跳过周末的工作日估算 |
| 缓存层级     | 进程内缓存（24 小时）→ Redis 静态缓存（7 天 TTL，全量日历）                                             |
| 代码入口     | `akshare_bars_provider.py:BarsProvider.get_trade_calendar`（facade `provider.bars.get_trade_calendar`） |
| 消费方      | 调度器交易日判断、回补缺失交易日、盘中 T-1 日期推算                                                       |

### 13. 指数成分变动

| 项目       | 说明                                                                                                                                                             |
|----------|----------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | GM Provider 指数成分股（可用时优先）                                                                                                                                       |
| Fallback | AkShare`index_stock_cons_csindex`                                                                                                                              |
| 缓存层级     | 进程内缓存（24 小时）                                                                                                                                                   |
| 代码入口     | `akshare_bars_provider.py:BarsProvider.get_index_constituents_change`（facade `provider.bars.get_index_constituents_change`）                                                                                                            |
| 消费方      | 当前无生产策略 / 候选源消费；模拟盘候选池统一走全 A 股主板筛选路径，不再消费指数成分作候选源；`index_rebalance` 策略本身不直接消费该接口（仅消费公告事件链路中 `event_type=index_rebalance` 事件） |
| 备注       | qh 实测仅能得到当前成分快照（如`000300` 返回 2026-04-24 成分 300 行），不提供历史调入/调出事件；接口本身保留作为后续指数级因子的潜在数据来源                |

### 14. 掘金账户 / 持仓 / 订单执行

| 项目       | 说明                                                                                      |
|----------|-----------------------------------------------------------------------------------------|
| 主数据源     | gmtrade bridge HTTP API（独立部署的 bridge 服务）                                                |
| Fallback | 本地`PaperPosition` / `PaperTrade` 投影（bridge 不可用时只用于保护性退化）                                |
| 缓存层级     | 无缓存，实时查询                                                                                |
| 代码入口     | `bridge_adapter.py:get_account_snapshot` / `place_order` / `cancel_order` / `get_order` |
| 消费方      | 持仓同步、资金管理、下单执行、真实撤单、订单对账                                                                |

### 15. 个股资金流向（日频辅助因子，已下线）

| 项目       | 说明                                                                                                    |
|----------|-------------------------------------------------------------------------------------------------------|
| 原数据源     | Eastmoney 非官方`qt/stock/fflow/kline/get` / `push2his...daykline/get`                                   |
| 当前状态     | 2026-04-29 qh 盘中复测 `RemoteDisconnected`，已从生产链路下线                                                      |
| Fallback | 无                                                                                                     |
| 代码入口     | `akshare_market_flow_provider.py:MarketFlowProvider.get_stock_money_flow_daily` / `get_stock_money_flow`（facade `provider.market_flow.<method>`）仅保留兼容签名，直接返回 `MISSING_DATA` |
| 消费方      | `money_flow_main` 因子将按缺失处理；不得用 0 或旧缓存伪造贡献                                                             |
| 备注       | 后续不得重新接入 Eastmoney push2/push2his 资金流；若要恢复该维度，必须先另找 qh 稳定源并重写字段契约                                     |

### 15.1 概念资金流向（已下线）

| 项目   | 说明                                                                       |
|------|--------------------------------------------------------------------------|
| 原数据源 | Eastmoney `82.push2.eastmoney.com/api/qt/clist/get`                      |
| 当前状态 | 2026-04-29 qh 盘中复测 `RemoteDisconnected`，已从生产链路下线                         |
| 代码入口 | `akshare_market_flow_provider.py:MarketFlowProvider.get_concept_money_flow`（facade `provider.market_flow.get_concept_money_flow`）仅保留兼容签名，直接返回 `MISSING_DATA` |
| 消费方  | 无生产依赖                                                                    |
| 备注   | 不再登记字段契约；后续不得以该接口恢复概念资金流                                                 |

### 15.2 市场宽度（已下线）

| 项目   | 说明                                                                   |
|------|----------------------------------------------------------------------|
| 原数据源 | Eastmoney `82.push2.eastmoney.com/api/qt/clist/get`                  |
| 当前状态 | 2026-04-29 qh 盘中复测 `RemoteDisconnected`，已从生产链路下线                     |
| 代码入口 | `akshare_market_flow_provider.py:MarketFlowProvider.get_market_breadth`（facade `provider.market_flow.get_market_breadth`）仅保留兼容签名，直接返回 `MISSING_DATA` |
| 消费方  | 无生产依赖                                                                |
| 备注   | 不再登记字段契约；后续市场宽度需另找稳定源                                                |

### 15.3 业绩预告（辅助信号）

| 项目   | 说明                                                                                                                                                                                      |
|------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源 | Eastmoney `datacenter-web` `RPT_PUBLIC_OP_NEWPREDICT`，qh 验真通过                                                                                                                           |
| 缓存层级 | 内存 4 小时 TTL                                                                                                                                                                             |
| 代码入口 | `akshare_sector_provider.py:SectorProvider.get_performance_forecast`（facade `provider.sector.get_performance_forecast`）                                                                                                                                          |
| 消费方  | 当前无生产策略 / 因子直接消费；仅在字段契约中登记为辅助信号候选                                                                                                                                                       |
| 备注   | 仅辅助/软信号，不进入硬过滤；字段契约只登记 `PREDICT_FINANCE` / `PREDICT_AMT_*` / `NOTICE_DATE`，provider 返回中还保留证券简称、报告期、预告类型、变动原因等辅助字段；与 THS 低频事件增强中的 `get_profit_forecast(stock_profit_forecast_em)` 不是同一路径 |

### 15.4 财报预约（辅助信号）

| 项目   | 说明                                                                                                                                   |
|------|--------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源 | Eastmoney `datacenter-web` `RPT_PUBLIC_BS_APPOIN`，qh 验真通过                                                                            |
| 缓存层级 | 内存 4 小时 TTL                                                                                                                          |
| 代码入口 | `akshare_sector_provider.py:SectorProvider.get_report_appointment`（facade `provider.sector.get_report_appointment`）                                                                                         |
| 消费方  | 当前无生产策略 / 因子直接消费；仅在字段契约中登记为辅助信号候选                                                                                                    |
| 备注   | 仅辅助/软信号，不进入硬过滤；字段契约只登记 `FIRST_APPOINT_DATE`、`ACTUAL_PUBLISH_DATE`、`IS_PUBLISH`；provider 返回中还保留证券简称、报告期与多次变更日期；**禁止使用 `UPDATE_DATE`** |

### 15.5 新浪 WebSocket 实时行情推送（已评估不接入）

| 项目          | 说明                                                                                                   |
|-------------|------------------------------------------------------------------------------------------------------|
| 数据源         | 新浪 WebSocket `wss://hq.sinajs.cn/wskt?list=...`                                                      |
| 端点 / Header | `Origin=https://finance.sina.com.cn`，`User-Agent=Mozilla/5.0`，订阅列表按 `sh600000,sz000001` 形式拼接         |
| 字段口径        | 与新浪 HTTP Level1 行情同源同口径，仅覆盖最新价、买一卖一、成交量、成交额、`quote_ts` 等实时快照字段；不提供新增因子或缺失字段补齐能力                      |
| 当前状态        | 已评估但不接入；不作为主链路、不作为 fallback、不做并联观测或长跑稳定性跟踪                                                           |
| 代码入口        | 无；不保留 provider、观测脚本或 WebSocket 客户端依赖                                                                 |
| 消费方         | 无                                                                                                    |
| 备注          | 保留本节仅用于防止后续重复误接入；不新增 `FIELD_DATA_CONTRACTS`，不引入 Rust / CSV 落盘 / ClickHouse，后续数据源增强计划不再包含新浪 WebSocket |

---

## 二、运行期隐形缺失 / 近零贡献清单

> 本节记录“名义启用但近期实际近乎无贡献”的数据链路。`missing_data` 不进入分母，`not_triggered` 又可能掩盖空源，在
`triggered_relative` 口径下容易高估策略组数据覆盖质量。
>
> 样本口径：qh 环境（`ssh qh`，容器 `q_hunter_app`）本次核查样本，session 1 / 2 共 144 条，重点统计 session 2 最近决策快照，窗口
> 2026-04-10 至 2026-04-24。

| 维度 / 因子                       | 近期表现                                                     | 主要原因                                                                                                 | 影响                                                                  |
|-------------------------------|----------------------------------------------------------|------------------------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| 公告事件`announcement_event`      | 100/100`missing_data`                                    | 无事件评分数据；事件 provider 返回空或仍是 T3 骨架占位                                                                   | 公告源本身 qh 可用，但事件抽取/评分链路未形成有效策略输入                                     |
| 北向资金`northbound_flow`         | 100/100`missing_data`                                    | AkShare`stock_hsgt_hold_stock_em` 长期返回 2024-08-16 历史快照，provider 7 天 lag 阈值降级为 MISSING_DATA           | 北向因子事实不可用，策略组覆盖率被`missing_data` 分母规则美化；横向分位 fallback 到 legacy_score |
| 指数调仓`index_rebalance_score`   | 100/100`not_triggered` 且 0 分                             | 当前只有指数成分快照，没有稳定调仓事件输入                                                                                | `not_triggered` 会把空源表现成“未触发”而不是“缺数据”                                |
| 板块扩散`sector_leader_diffusion` | 36 次`missing_data`“无板块归属数据”，64 次 `not_triggered`；非零贡献为 0 | 板块归属/题材语义覆盖不足或未命中                                                                                    | 板块相关策略近零贡献，需要按覆盖率治理                                                 |
| 龙虎榜`dragon_tiger`             | 100/100`not_triggered`，样本强度 0                            | 空源或未上榜都被 0 分表达                                                                                       | 覆盖不足被`not_triggered` 掩盖                                             |
| 分钟线尾盘量比                       | 有贡献，但 5 次`missing_data`“minute_bars 为 None”              | 分钟线局部缺口                                                                                              | 影响尾盘量价类因子的稳定性                                                       |
| 换手率 / 隐蔽吸筹                    | 局部缺失，隐蔽吸筹 4 次`missing_data`，但也有触发                        | 快照或股本字段局部缺失                                                                                          | 需持续监控缺失比例和异常率                                                       |
| 市值筛选                          | 候选评估曾出现`derived_count=0`、`missing_count≈3048`；当前股本低频补空改善 | `min_market_cap` 已按 `daily_bars.close × security_instruments.total_shares` 对已覆盖标的执行硬过滤，但未覆盖标的会跳过市值比较 | 需持续治理覆盖率 / 新鲜度 / 异常率，避免未覆盖标的放宽筛选口径                                  |

---

## 三、qh 数据源验证清单

以下结论均来自 qh 目标验证环境。若旧文档或旧排查结论与本节冲突，以本节为准。

### 当前主链路收口记录

| 收口数据源                                                                  | 底层接口                                 | 当前采用路径                                    | 收口时间                    | 影响范围                                                                  |
|------------------------------------------------------------------------|--------------------------------------|-------------------------------------------|-------------------------|-----------------------------------------------------------------------|
| AkShare`stock_board_industry_name_em` + `stock_board_industry_cons_em` | 东财`clist/get`                        | BaoStock`query_stock_industry`（证监会行业分类）   | 2026-04-10              | `get_industry_board_map` → sector_leader_diffusion 策略                 |
| AkShare`stock_zh_a_spot_em`（日线板块统计 / 实时行情补字段）                          | 东财`clist/get`                        | bridge`/quotes/snapshot` + pytdx 批量/单标的快照 | 2026-04-10 ~ 2026-04-14 | 实时快照链路、`_compute_sector_stats_simple`、`prefetch_snapshots`            |
| Eastmoney`ulist.np/get` 批量行情                                           | 东财`ulist.np/get`                     | bridge`/quotes/snapshot` + pytdx + 新浪/腾讯  | 2026-04-29              | `prefetch_snapshots()` / `get_snapshot()` 不再调用东财尾端补缺                  |
| Eastmoney push2/push2his 资金流与宽度接口                                      | 东财`fflow` / `clist/get`              | 下线为 `MISSING_DATA` 兼容返回                   | 2026-04-29              | `get_stock_money_flow*`、`get_concept_money_flow`、`get_market_breadth` |
| 新闻覆盖采集                                                                 | AkShare`stock_news_em` / 新浪滚动 / 东财快讯 | 彻底移除 `NewsProvider` 与配置开关                 | 2026-04-29              | `EventDataProvider.fetch_events` 不再追加新闻源                              |

### qh 验证说明

**行业板块映射 → BaoStock 证监会行业分类**

- 东财版本按东方财富自定义行业分类（约 100+ 行业），BaoStock 版本按证监会行业分类标准（84 个行业）
- 分类粒度略有差异，但 `symbol → industry` 双向映射的数据结构完全一致
- BaoStock 数据每日更新，通过 `bs.query_stock_industry()` 获取
- qh 当前 `stock_board_industry_name_em` 与 `stock_board_industry_cons_em` 返回 `RemoteDisconnected`，东财行业板块路径已从代码中移除并收口到
  BaoStock

**实时快照 / 板块涨跌幅统计 → bridge + pytdx + HTTP 尾端补齐**

- 原方案曾调用 `ak.stock_zh_a_spot_em()` 获取全量 A 股实时行情；qh 当前该路径 `RemoteDisconnected`，已从实时链路移除
- 现方案以 bridge `/quotes/snapshot` 为主，PyTDX 为第一层补齐/回退；仍缺 `last_price` 时仅按新浪 HTTP → 腾讯 HTTP 补齐
- 东财 `ulist.np/get` 曾短暂复测成功，但 2026-04-29 qh 盘中复测再次 `RemoteDisconnected`；结论改为不稳定源，已从实时
  fallback 和 PE/PB 估值链路移除
- `prev_close` 仅取 bridge / PyTDX / 新浪 / 腾讯快照字段，不在实时链路额外调用历史日线回填；涨跌停价在交易前校验链路按前收自算；
  `turnover_rate` 走 pytdx 流通股本自算
- PyTDX 走通达信 TCP 协议；新浪 / 腾讯 HTTP 只承担实时快照尾端补齐，不作为 A 股列表或行业映射来源

**Tushare 临时 Token 实测 → Token 已可用但关键接口权限不足**

- qh 容器临时 Token 已验证有效，不再沿用“容器无 Token”的旧结论。
- 已验证可用接口：`stock_basic` 返回 `code=0`、5510 行，可作为基础证券列表、上市日期、市场分类等静态元数据候选；`daily` 对样例
  `600519.SH` 在 2026-04-20~2026-04-24 返回 `code=0`、5 行，可作为低频日线补源候选，但当前系统已有日线主链，接入前必须比较字段口径、复权处理、成交额单位和限频；
  `stock_company` 返回 `code=0`、SSE 2454 行，可作为公司静态信息候选，但不解决市值 / 流通股本；`index_basic` 返回 `code=0`
  、SSE 594 行，可作为指数静态目录候选。
- 权限不足接口：`daily_basic`、`stk_premarket`、`trade_cal`、`index_weight`、`moneyflow` 均返回 `code=40203`。因此 Tushare
  当前不能用于 `total_share` / `float_share` / `total_mv` / `circ_mv` / `turnover_rate`、盘前字段、交易日历、指数权重 /
  调仓或主力资金，不能把这些接口接回生产主链。

---

## 四、当前不可用 / 受限的数据路径

| 路径                                                                                  | 状态                                                                                      | 影响评估                                                                                                                                                                                                 |
|-------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| AkShare`stock_zh_a_spot_em`                                                         | qh `RemoteDisconnected`                                                                 | 已从实时快照与 A 股列表降级路径移除                                                                                                                                                                                  |
| Eastmoney`ulist.np/get` 批量行情 / PE-PB 字段                                             | qh 2026-04-29 盘中 `RemoteDisconnected`；`82.push2`、`push2`、HTTP/HTTPS、UA/Referer/CB 变体均失败 | 已从实时快照尾端 fallback、`EastmoneyRealtimeProvider`、`daily_basic` 东财 PE/PB 链路移除；不得重新接入生产链路                                                                                                                 |
| AkShare`stock_board_industry_name_em` / `stock_board_industry_cons_em`              | qh `RemoteDisconnected`                                                                 | 已从行业映射路径移除，统一收口到 BaoStock                                                                                                                                                                            |
| AkShare`stock_hsgt_stock_statistics_em`（旧主链）                                        | qh 2026-05-06 起从代码移除                                                                    | 旧主链所有签名（`北向持股`、`北向资金增持/减持排行` 旧参数）均不再可用；provider 方法、熔断器、调用方已全部删除                                                                                                                                      |
| AkShare`stock_hsgt_hold_stock_em(market="北向", indicator="今日排行")`（新主链）               | qh 实测可拉但 snapshot 长期滞后                                                                  | 接口可返回 2767 行 16 列、字段含 `代码 / 日期 / 今日增持估计-市值`；但 2026-05-06 实测仍固定返回 2024-08-16 快照（lag_days≈628），provider 内置 7 天阈值降级 `MISSING_DATA(snapshot_lag_too_large)`，northbound_flow 因子事实上不可用，等待 AkShare 恢复或替代源接入 |
| Eastmoney`datacenter-web` / `RPT_MUTUAL_STOCK_NORTHSTA`                             | qh 可请求但样本陈旧                                                                             | `columns=ALL` 成功，字段含 `SECURITY_CODE`、`TRADE_DATE`、`HOLD_MARKET_CAP` 等，但最新样本停在 2024-08-16，不得直接进入盘中决策                                                                                                  |
| Eastmoney`datacenter-web` / `RPT_MUTUAL_HOLDSTOCKNORTH_STA`                         | qh 可请求但低频                                                                               | 样本日期 2026-03-31，字段含`HOLD_SHARES`、`HOLD_MARKET_CAP`、`HOLD_MARKETCAP_CHG1/5/10`；只能作为低频月度/季度持股辅源                                                                                                        |
| 雪球北向（标的级今日净流入）                                                                      | 未验证出可消费接口                                                                               | qh 访问 `/hq` 可预热，但按 `north_net_inflow` 猜测的 screener 排序字段返回 HTTP 400；Grok 未找到可直接证明雪球提供全市场标的级今日净流入排行 API 的可靠公开线索；未验证出接口签名、鉴权方式、日期字段与覆盖率前，不得进入 provider 或字段契约                                            |
| 巨潮新参数`column=szse_main;sse` + `securitiesCode/startDate/endDate`                    | qh HTTP 500                                                                             | 不接入；继续使用 qh 已验证可用的旧参数`column=szse` / `sse` + `stock` + `seDate`                                                                                                                                      |
| HKEX 猜测页面                                                                           | qh 返回 HTML 页面                                                                           | 不是可直接消费 CSV/API，不作为北向替代源                                                                                                                                                                             |
| 中证`query-index-item`                                                                | qh HTTP 200 但业务 `code=500`、`success=false`                                              | 不作为指数调仓替代源                                                                                                                                                                                           |
| AkShare`index_stock_cons_csindex`                                                   | qh 可用但仅快照                                                                               | 能取当前成分，不能产生历史调入/调出事件；后续需单独设计快照 diff 或公告解析                                                                                                                                                            |
| AkShare`stock_lhb_detail_em(20260424)`                                              | qh 可用 85 行                                                                              | 源可用但属 T-1 / 低频静态源，且缺少稳定事实表 / 覆盖统计；不建议放入高频热路径                                                                                                                                                         |
| Eastmoney`FundMNewApi/FundMNFInfo`                                                  | qh HTTP 200 但 `ErrCode=61136`、`Success=false`                                           | 当前未接入系统，后续也不应作为生产链路候选                                                                                                                                                                                |
| Tushare`daily_basic` / `stk_premarket` / `trade_cal` / `index_weight` / `moneyflow` | Token 已可用但关键接口权限不足，均返回 `code=40203`                                                     | 不能用于股本、市值、换手率、盘前字段、交易日历、指数权重 / 调仓或主力资金，不能接回生产主链                                                                                                                                                      |
| Eastmoney`qt/stock/fflow/kline/get` / `push2his...daykline/get`                     | qh 2026-04-29 盘中 `RemoteDisconnected`                                                   | 个股资金流 K 线与日频资金流均已从生产链路下线，方法仅保留兼容并返回 `MISSING_DATA`                                                                                                                                                   |
| Eastmoney`qt/clist/get` 概念资金流 / 市场宽度                                                | qh 2026-04-29 盘中 `RemoteDisconnected`                                                   | 概念资金流与市场宽度均已从生产链路下线，方法仅保留兼容并返回 `MISSING_DATA`                                                                                                                                                        |
| AkShare`stock_news_em`                                                              | qh 2026-04-29 `ArrowInvalid: invalid escape sequence: \u`                               | 已移除 `NewsProvider`，不再作为个股新闻源                                                                                                                                                                         |
| 新浪滚动新闻`feed.mix.sina.com.cn/api/roll/get`                                           | qh 2026-04-29 HTTP 200 但 `status.code=11`、`data=[]`                                     | 不作为新闻 fallback；已随 `NewsProvider` 移除                                                                                                                                                                  |
| 东财快讯`np-cmsout.eastmoney.com/api/emarticle/getarticlelist`                          | qh 2026-04-29 HTTP 200 但返回东方财富首页 HTML                                                   | WAF / 重定向，不接入；已随 `NewsProvider` 移除                                                                                                                                                                   |

### 已验证在 qh 不可用或不建议接入的数据源（保留告警清单）

> 本段用于记录“已经在 qh 目标环境验证失败 / 受限”的源，避免后续重构或加新因子时再次误接入。

- `stock_zh_a_spot_em`：qh `RemoteDisconnected`，已移除
- `ulist.np/get`：qh 2026-04-29 盘中复测 `RemoteDisconnected`；此前 2026-04-27 短暂成功不再作为接入依据；已从实时快照
  fallback 和 PE/PB 链路移除
- `stock_board_industry_name_em` / `stock_board_industry_cons_em`：qh `RemoteDisconnected`，已移除
- `stock_hsgt_stock_statistics_em`（含 `北向持股` 与旧排行签名）：qh 2026-05-06 起从代码完全移除；provider 方法、熔断器、调用方均已删除
- `stock_hsgt_hold_stock_em(market="北向", indicator="今日排行")`：qh 接口可拉，但 snapshot_date 实测长期停在
  2024-08-16，provider
  内置 7 天 lag 阈值后等同 `MISSING_DATA`；northbound_flow 因子事实不可用
- Eastmoney `RPT_MUTUAL_STOCK_NORTHSTA`：qh 可请求但最新停在 2024-08-16，只能历史验证，不能作为近期盘中源
- Eastmoney `RPT_MUTUAL_HOLDSTOCKNORTH_STA`：qh 可请求但为低频持股辅源，不是日频净流入主源
- 雪球北向：`/hq` 可预热，但猜测的 `north_net_inflow` screener 排序字段返回 HTTP 400；未验证出全市场标的级今日净流入接口，不进入
  provider 或字段契约
- 巨潮新参数 `column=szse_main;sse` + `securitiesCode/startDate/endDate`：qh 返回 HTTP 500，不接入；旧参数路径可用
- HKEX 猜测页面：返回 HTML，不是可直接消费 CSV/API，不接入
- 中证 `query-index-item`：HTTP 200 但业务 `code=500`、`success=false`，不接入
- AkShare `index_stock_cons_csindex`：仅当前成分快照，不能直接供 `index_rebalance_score` 生成事件
- `stock_lhb_detail_em`：龙虎榜，qh 2026-04-24 可返回 85 行；不建议进高频热路径，原因是 T-1 / 低频静态源且缺少稳定事实表 /
  覆盖统计
- `FundMNewApi/FundMNFInfo`：基金详情接口，qh HTTP 200 但业务失败，不建议接入生产链路
- Tushare：qh 临时 Token 已验证有效；`stock_basic`（5510 行）、`daily`（`600519.SH` 样例 5 行）、`stock_company`（SSE 2454 行）、
  `index_basic`（SSE 594 行）可作为低频静态 / 日线补源候选，但 `daily_basic`、`stk_premarket`、`trade_cal`、`index_weight`、
  `moneyflow` 均返回 `code=40203`，不可作为当前生产主链来源
- Eastmoney `fflow/kline/get`、`push2his...daykline/get`、`clist/get`：qh 2026-04-29 盘中均 `RemoteDisconnected`
  ，不作为资金流、概念资金流或市场宽度来源
- AkShare `stock_news_em`：qh 2026-04-29 抛 `ArrowInvalid`，不接入
- 新浪滚动新闻：qh 2026-04-29 HTTP 200 但返回 `status.code=11` 且无数据，不接入
- 东财快讯 `np-cmsout`：qh 2026-04-29 HTTP 200 但返回 HTML 首页，不接入

## P1-1：daily_basic 估值补源（2026-04-29 更新）

### 数据来源

| 来源          | 接口                                                           | 字段                                                           | 优先级   | 缓存策略                      |
|-------------|--------------------------------------------------------------|--------------------------------------------------------------|-------|---------------------------|
| 雪球 Screener | `https://stock.xueqiu.com/v5/stock/screener/quote/list.json` | `pe_ttm` / `pb` / `ps_ttm` / `total_shares` / `float_shares` | 低频主链路 | 写 `daily_basic_snapshots` |

### qh 验真结论（2026-04-29 更新）

| 接口                           | qh 实测状态                                        | 结论                                                                                                                 |
|------------------------------|------------------------------------------------|--------------------------------------------------------------------------------------------------------------------|
| 东财 ulist f9/f23（PE/PB）       | ❌ 2026-04-29 盘中 `RemoteDisconnected`           | **不稳定，已下线**；不得作为 PE/PB 或实时行情来源                                                                                     |
| 雪球 Screener pe_ttm/pb/ps_ttm | ✅ HTTP 200，5000 条（经 `XueqiuProvider` `/hq` 预热） | **完整可用**；`pe_ttm` 3588 条、`ps_ttm` 4996 条、`total_shares`/`float_shares` 全量；已修复 `ps` 字段名 bug（API 返回 `ps` 非 `ps_ttm`） |

### 字段映射

| field_key                  | source            | hard_filter_ready | missing_behavior |
|----------------------------|-------------------|-------------------|------------------|
| `daily_basic.pe_ttm`       | `xueqiu_screener` | `False`           | skip             |
| `daily_basic.pb`           | `xueqiu_screener` | `False`           | skip             |
| `daily_basic.ps_ttm`       | `xueqiu_screener` | `False`           | skip             |
| `daily_basic.total_shares` | `xueqiu_screener` | `False`           | skip             |
| `daily_basic.float_shares` | `xueqiu_screener` | `False`           | skip             |

### 降级行为

- 雪球 Screener WAF 拦截（403/HTML）：标记为「待配置 Token」，跳过补充链路。
- 全失败：返回 `MISSING_DATA`，不伪造零值。
- 历史 `source=eastmoney_ulist` 的缓存行不再作为有效来源读取；若本轮获取到雪球数据，会按雪球返回完整覆盖旧字段（包括空值）并改写为
  `source=xueqiu_screener`。

### 接入模块

- `app/db/models.py`：`DailyBasicSnapshot` 模型
- `app/services/data/akshare_security_master_provider.py`：`SecurityMasterProvider.get_daily_basic_batch` 方法（facade `provider.security_master.get_daily_basic_batch`）
- `app/services/data/xueqiu_provider.py`：screener 字段扩展（pe_ttm/pb/ps_ttm）

---

## P1-2：新闻事件覆盖采集（2026-04-29 下线登记）

**结论：已从系统剔除，不进事件流水线，不保留配置开关。**

### 数据来源

| 来源                      | 接口                                                              | 内容     | 用于方法 | 优先级 |
|-------------------------|-----------------------------------------------------------------|--------|------|-----|
| AkShare `stock_news_em` | AkShare 内部 EM 封装                                                | 个股新闻   | 已下线  | 不接入 |
| 新浪财经滚动新闻                | `https://feed.mix.sina.com.cn/api/roll/get?pagetype=6&lid=2515` | 财经滚动新闻 | 已下线  | 不接入 |
| 东财快讯                    | `https://np-cmsout.eastmoney.com/api/emarticle/getarticlelist`  | 财经快讯   | 已下线  | 不接入 |

### qh 验真结论（2026-04-29 更新）

| 接口                      | qh 实测状态                                                 | 结论                      |
|-------------------------|---------------------------------------------------------|-------------------------|
| AkShare `stock_news_em` | ❌ 2026-04-29 `ArrowInvalid: invalid escape sequence \u` | **不可用，已下线**             |
| 新浪滚动新闻                  | ❌ 2026-04-29 HTTP 200 但 `status.code=11`、`data=[]`      | **不可作为有效 fallback，已下线** |
| 东财快讯 `np-cmsout`        | ❌ 2026-04-29 HTTP 200 返回 HTML 首页                        | **WAF / 重定向，已下线**       |

### 字段映射

无。`news_coverage.*` 字段契约已移除。

### 配置开关

无。`ENABLE_NEWS_COVERAGE` 已移除，`.env` 中即使保留同名变量也会被忽略。

### 降级行为

无运行时请求。公告事件流水线只保留 CnInfo / AkShare 公告与 THS 低频增强。

### 接入模块

- `app/services/data/news_provider.py`：已删除
- `app/services/data/event_provider.py`：已移除新闻追加逻辑
- `app/core/config.py`：已移除 `enable_news_coverage`

---

## 五、数据源依赖拓扑

```
策略评估
├── 前置候选池筛选（回测 / 模拟盘 / 盘中共享）
│   ├── A 股基础列表 ← GM Provider instrumentinfos → [fallback] Redis 静态缓存 → AkShare stock_info_a_code_name
│   ├── 候选源说明：模拟盘 `_get_execution_candidates` 统一走全 A 股主板筛选路线（沪深主板 + 非 ST + Phase A 流动性预筛），不提供指数成分股候选源分支
│   ├── 统一硬过滤 ← 沪深主板 sh_main / sz_main + 非 ST（严格排除创业板 / 科创板 / 北交所）
│   ├── 日线衍生字段 ← daily_bars（OHLCV / close / amount / turnover_rate）
│   │   └── 用于近 10 日成交额、近 10 日换手率、价格与市值派生
│   ├── 静态证券元数据 ← security_instruments
│   │   ├── listed_date → exclude_new_listing_days_lt（交易日历可用时执行硬过滤；单标的缺失则剔除）
│   │   └── total_shares / float_shares ← GM 股票列表 / AkShare 股票列表增强 / 雪球 Screener 低频补空 / 单标的补空
│   ├── selection_filters / execution_prefilter
│   │   ├── base_coarse_count：主板 / 非 ST / 通用硬过滤后的基础池
│   │   ├── min_market_cap：daily_bars.close × security_instruments.total_shares 派生总市值；已覆盖标的硬过滤，未覆盖标的跳过市值比较
│   │   ├── selection_filters.min_turnover_rate：当前不在粗筛中硬过滤，会被字段契约降级跳过；换手门槛由 execution_prefilter 内置规则生效
│   │   └── execution_candidate_count：策略组近 10 日换手率 / 成交额预筛后的执行候选池；daily_bars 不可用时回退 selection_filters_only
│   ├── 全局基础池摘要 ← `strategy_group_service.py:_build_market_universe_base_snapshot`（API 即时计算，不落日级快照表）
│   └── strategy_group_candidate_snapshot ← `StrategyGroupCandidateSnapshot` / `paper_trading_candidates.py:CandidatePoolService.upsert_group_candidate_snapshot`（facade `svc.candidates.upsert_group_candidate_snapshot`）盘后预热写入 → 盘中模拟交易只读读取，并由 `_prune_runtime_candidates_for_overload` 按 `paper_trading_intraday_runtime_candidate_limit=600` 持仓优先截断运行池
│
├── 全部策略
│   └── 日线 OHLCV ← AkShare stock_zh_a_daily → [fallback] GM Provider
│
├── 盘中策略 (opening_auction_continuation, false_breakout_trap, ...)
│   └── 实时行情 ← bridge /quotes/snapshot → [补齐/回退] PyTDX → 新浪 HTTP → 腾讯 HTTP
│
├── 分钟策略 (hidden_accumulation, high_distribution_divergence, machine_oscillation_harvest)
│   ├── 盘中分钟线 ← GM Provider → [fallback] pytdx → BaoStock
│   └── 回测 / 日级模拟分钟线 ← minute_bars 缓存表 → [fallback] GM Provider → BaoStock
│
├── announcement_event / regulatory_risk_suppression
│   ├── 公告 ← CnInfo API → [fallback] AkShare stock_notice_report
│   ├── THS 低频增强 ← stock_zyjs_ths / stock_ggcg_em / stock_gdfx_holding_change_em / stock_profit_forecast_em
│   └── LLM 评分 ← OpenAI 兼容 → [fallback] 关键词粗分
│
├── northbound_flow
│   ├── 北向总量 ← AkShare stock_hsgt_hist_em（provider 保留；当前 northbound_flow 因子不消费）
│   ├── 标的级今日净买入 ← AkShare stock_hsgt_hold_stock_em(market="北向", indicator="今日排行")（snapshot_date 长期滞后，provider 7 天 lag 阈值降级 MISSING_DATA，因子事实不可用）
│   └── 个股资金流向 Eastmoney fflow 已下线；不再作为辅助确认源
│
├── dragon_tiger
│   └── 龙虎榜 ← AkShare stock_lhb_detail_em（qh 源可用；T-1 / 低频静态源，短熔断）
│
├── sector_leader_diffusion
│   ├── 题材语义 ← THS concept map
│   ├── [fallback] 行业映射 ← BaoStock query_stock_industry
│   └── 板块涨跌幅 ← 盘中 PyTDX / 新浪 / 腾讯预取缓存（不调用 bridge）；日级模拟盘仅 PyTDX 可用时计算
│
├── index_rebalance
│   ├── 策略输入 ← 公告事件链路中的 event_type=index_rebalance（当前缺少稳定调仓事件输入）
│   └── 指数成分 provider ← GM Provider → [fallback] AkShare index_stock_cons_csindex（仅当前快照；仅供后续指数级因子预留，不直接产生调仓事件，不被候选池消费）
│
└── 执行层
    └── 账户/持仓/下单/撤单/对账 ← gmtrade bridge HTTP API
```
