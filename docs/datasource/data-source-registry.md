# 数据源全景登记表

更新时间：2026-04-26

> 本文档记录系统各维度数据的实际使用数据源链路（含降级路径）、缓存策略，以及因部署环境网络限制而执行的数据源替换。
>
> 注意：**不要删除“某数据源因服务器网络不可用而降级/移除”的历史说明。** 这些信息需要长期保留，防止后续重构、加新因子或补
> fallback 时再次把已经在 ali 环境验证失败的数据源接回生产链路。

---

## 一、各维度数据使用链路

### 1. 日线 OHLCV

| 项目       | 说明                                                                    |
|----------|-----------------------------------------------------------------------|
| 主数据源     | AkShare `stock_zh_a_daily`（新浪源）                                         |
| Fallback | GM Provider（经 gmtrade bridge 获取日线） |
| 缓存层级     | 内存 TTL → Redis 增量缓存 → API                                             |
| 代码入口     | `akshare_provider.py:get_daily_bars`                                  |
| 消费方      | 全部策略因子计算（技术指标、价量、动量等）                                                 |

### 2. 盘中实时行情

| 项目       | 说明                                                                     |
|----------|------------------------------------------------------------------------|
| 主数据源     | gmtrade bridge `/quotes/snapshot` + pytdx（bridge 优先，pytdx 补齐/回退）       |
| Fallback | 无东财实时行情回退；`prev_close` 走历史日线回退，`turnover_rate` 由 pytdx 流通股本自算          |
| 缓存层级     | pytdx `prefetch_snapshots` 批量预取 → 按需单查；bridge 侧带短熔断                    |
| 代码入口     | `realtime_market.py:get_snapshot`                                      |
| 消费方      | 盘中策略评估、板块统计涨跌幅计算                                                       |
| 备注       | `ulist.np/get` 与 `stock_zh_a_spot_em` 已从该链路移除，原因见第三部分“当前不可用 / 受限的数据路径” |

### 3. 5 分钟线

| 项目       | 说明                                                                            |
|----------|-------------------------------------------------------------------------------|
| 主数据源     | GM Provider（经 gmtrade bridge 获取分钟线）                                           |
| Fallback | pytdx（通达信 TCP 协议） → BaoStock `query_history_k_data_plus`                      |
| 持久化      | TimescaleDB `minute_bars` hypertable                                          |
| 代码入口     | `realtime_market.py:get_minute_bars` / `baostock_provider.py:get_minute_bars` |
| 消费方      | hidden_accumulation、high_distribution_divergence、machine_oscillation_harvest  |

### 4. 北向资金（标的级）

| 项目       | 说明                                                    |
|----------|-------------------------------------------------------|
| 主数据源     | AkShare `stock_hsgt_stock_statistics_em`              |
| Fallback | 无                                                     |
| 缓存层级     | 内存 → 磁盘缓存（7 天 TTL）/ 盘中短 TTL / 30 分钟短熔断                |
| 代码入口     | `akshare_provider.py:get_northbound_stock_statistics` |
| 消费方      | northbound_flow 策略、板块统计龙头评分                           |
| 备注       | ali 实测当前不可稳定使用，代码保留但已加短熔断，不放入高频主链路                    |

### 5. 北向资金（总量级）

| 项目       | 说明                                          |
|----------|---------------------------------------------|
| 主数据源     | AkShare `stock_hsgt_hist_em(symbol="北向资金")` |
| Fallback | 无                                           |
| 缓存层级     | 内存 → Redis                                  |
| 代码入口     | `akshare_provider.py:get_northbound_flow`   |
| 消费方      | northbound_flow 策略                          |

### 6. 龙虎榜

| 项目       | 说明                                                        |
|----------|-----------------------------------------------------------|
| 主数据源     | AkShare `stock_lhb_detail_em` → 标准化处理                     |
| Fallback | 无                                                         |
| 缓存层级     | 内存 → 磁盘缓存（7 天 TTL）/ 盘中按 trade_date 缓存（T-1 静态数据）/ 30 分钟短熔断 |
| 代码入口     | `akshare_provider.py:get_dragon_tiger_standardized`       |
| 消费方      | dragon_tiger 策略、板块统计龙头评分                                  |
| 备注       | ali 实测当前不可稳定使用，代码保留但已加短熔断，不放入高频主链路                        |

### 7. 公告事件

| 项目       | 说明                                                      |
|----------|---------------------------------------------------------|
| 主数据源     | 巨潮 CnInfo API（`cninfo_provider.py:query_announcements`） |
| Fallback | AkShare `stock_notice_report`                           |
| 缓存层级     | 内存 TTL 缓存 / 盘中按 trade_date 缓存                           |
| 代码入口     | `event_provider.py:fetch_market_events`                 |
| 消费方      | announcement_event、regulatory_risk_suppression          |

### 8. 事件 LLM 评分

| 项目       | 说明                                             |
|----------|------------------------------------------------|
| 主数据源     | OpenAI 兼容协议 LLM（`llm_scorer.py`，配置项 `LLM_*`）   |
| Fallback | 关键词粗分（无 LLM 时降级）                               |
| 持久化      | `event_score_snapshots` 表冻结（同一事件不重复评分）         |
| 代码入口     | `event_provider.py:score_events`               |
| 消费方      | announcement_event、regulatory_risk_suppression |

### 8.1 标的级 THS 低频事件增强

| 项目       | 说明                                                                                              |
|----------|-------------------------------------------------------------------------------------------------|
| 主数据源     | AkShare THS / Eastmoney 低频接口：`stock_zyjs_ths`、`stock_ggcg_em`、`stock_gdfx_holding_change_em`、`stock_profit_forecast_em` |
| Fallback | 无；不可用时跳过该低频增强，不影响公告主链                                                                      |
| 缓存层级     | 内存 TTL；主营业务按日级缓存，高管/股东/盈利预测按 4 小时缓存                                                              |
| 代码入口     | `akshare_provider.py:get_stock_business_info/get_management_change/get_shareholder_change/get_profit_forecast` → `event_provider.py:fetch_events/build_symbol_event_view/score_events` |
| 消费方      | `announcement_event`、`regulatory_risk_suppression`，以及 backtest / paper / intraday 共享的 symbol 事件视图 |
| 备注       | 属低频增强源；主营业务进入评分文本，股东/高管/盈利预测转成 symbol 级 `RawEventItem` 后参与增量评分；**全球资讯未接入本轮主链**               |

### 9. 行业板块映射

| 项目       | 说明                                                                                    |
|----------|---------------------------------------------------------------------------------------|
| 主数据源     | BaoStock `query_stock_industry`（证监会行业分类）                                              |
| Fallback | 无                                                                                     |
| 缓存层级     | 内存 → Redis（24 小时 TTL）                                                                 |
| 代码入口     | `akshare_provider.py:get_industry_board_map` → `_get_industry_board_map_baostock`     |
| 消费方      | sector_leader_diffusion 策略                                                            |
| 备注       | 东财 `stock_board_industry_name_em` / `stock_board_industry_cons_em` 已从代码移除，历史原因见第二、三部分 |

### 9.1 THS 概念板块映射与语义增强

| 项目       | 说明                                                                                      |
|----------|-----------------------------------------------------------------------------------------|
| 主数据源     | AkShare `stock_board_concept_name_ths` + `stock_board_concept_cons_ths`                 |
| Fallback | BaoStock 行业映射继续作为 `sector_data` 兜底来源                                                      |
| 缓存层级     | 进程内缓存 + 磁盘静态缓存（12 小时 TTL）；构建期带时间预算与连续失败阈值                                               |
| 代码入口     | `akshare_provider.py:get_ths_sector_map/get_ths_sectors_by_symbol` → `strategy_runtime.py:resolve_symbol_sector_data` |
| 消费方      | `paper_trading_service.py`、`paper_trading_intraday.py`、`backtest_service.py` 的 `sector_data` 构建；`sector_leader_diffusion`、`leader_strength`、`sector_breadth` |
| 备注       | THS 优先用于更细粒度题材语义；若 THS 映射缺失或无统计结果，自动回退 BaoStock 行业分类                                         |

### 10. 板块涨跌幅统计

| 项目   | 说明                                                                       |
|------|--------------------------------------------------------------------------|
| 盘中路径 | bridge 快照 + pytdx 快照 → `_build_realtime_returns_from_gateway` 计算涨跌幅      |
| 日线路径 | pytdx `batch_get_quote_snapshots` 批量获取 `last_price` / `prev_close` 计算涨跌幅 |
| 缓存层级 | 盘中 15 分钟 TTL / 日线无持久化                                                    |
| 代码入口 | `paper_trading_service.py:_compute_sector_stats_simple`                  |
| 消费方  | sector_leader_diffusion 策略                                               |

### 11. A 股列表（候选池粗筛）

| 项目       | 说明                                                     |
|----------|--------------------------------------------------------|
| 主数据源     | AkShare `stock_info_a_code_name`（非东财 `clist/get`，正常可用） |
| Fallback | 无                                                      |
| 缓存层级     | 内存 → Redis（24 小时 TTL）                                  |
| 代码入口     | `akshare_provider.py:get_stock_list`                   |
| 消费方      | 回测 / 模拟交易候选池粗筛                                         |
| 备注       | `stock_zh_a_spot_em` 已不再作为降级路径接入，防止 ali 环境重复命中无效源；股票列表结果会继续回填 `security_instruments`，但主列表源并不稳定携带完整股本字段；`total_shares` / `float_shares` 当前已通过雪球 screener 低频补空显著改善，仍需按覆盖率、新鲜度和异常率判断是否可作为硬过滤输入 |

#### 11.1 `security_instruments` 静态证券元数据现状（ali）

- 设计目标：承接股票列表链路回填的 `listed_date`、`total_shares`、`float_shares` 等静态字段，供
  `exclude_new_listing_days_lt` 与 `min_market_cap` 等 selection filters 使用。
- 线上现状：截至 2026-04-26 核查，qh 当前 `security_instruments` 中 6 位股票代码 5511 条，`total_shares` 与
  `float_shares` 覆盖各 4920 条。此前“股本字段几乎为空”的状态已通过低频补空显著改善，但仍不是无需治理的完成态。
- 雪球 screener 实测：在 qh 服务器先访问 `/hq` 预热后，调用
  `v5/stock/screener/quote/list.json?page=<n>&size=90&order=asc&order_by=symbol&market=CN&type=sh_sz`，56 页返回
  5000 行，完整覆盖激进型主策略组 2026-04-24 的 1584 个 execution candidate；`total_shares` / `float_shares`
  校验为 1584/1584 有效。已部署并执行一次低频补空预热：`pages=56`、`fetched_rows=5000`、`valid_records=5000`、
  `updated_total_shares=4919`、`updated_float_shares=4919`、`errors=0`。
- 数据源角色：雪球 screener 可作为 `total_shares` / `float_shares` 的低频批量辅源；quote detail 可作为单标的兜底或校验源。
  不应把雪球描述为静态元数据主源，也不应让它成为盘中实时依赖。雪球没有 `free_share` / `free_shares`，不得描述为可提供自由流通股本；
  `float_market_capital` 只适合用于校验，不作为静态元数据落库。
- 影响：`selection_filters.min_market_cap` 已具备更好的总股本覆盖，可支持按 `daily_bars.close × total_shares` 派生总市值；但严格
  hard ready 仍取决于覆盖率、新鲜度、异常率和缺失处理策略是否达标。当前更准确的状态是 soft ready / 低频补空增强，不应声称已形成完全硬过滤闭环。
- 结论：当前应将 `security_instruments` 视为“表结构、回填链路与股本低频补空已可用，但仍需数据质量治理后才能承诺硬过滤闭环”。

### 12. 交易日历

| 项目       | 说明                                                         |
|----------|------------------------------------------------------------|
| 主数据源     | GM Provider（优先）                                            |
| Fallback | AkShare `tool_trade_date_hist_sina` → 跳过周末的工作日估算（不处理法定节假日） |
| 缓存层级     | 内存按年缓存（当日刷新）                                               |
| 代码入口     | `akshare_provider.py:get_trade_calendar`                   |
| 消费方      | 调度器交易日判断、回补缺失交易日、盘中 T-1 日期推算                               |

### 13. 指数成分变动

| 项目       | 说明                                                  |
|----------|-----------------------------------------------------|
| 主数据源     | AkShare `index_stock_cons_csindex`                  |
| Fallback | 无                                                   |
| 缓存层级     | 内存 → Redis                                          |
| 代码入口     | `akshare_provider.py:get_index_constituents_change` |
| 消费方      | index_rebalance 策略                                  |

### 14. 掘金账户 / 持仓 / 订单执行

| 项目       | 说明                                                                                      |
|----------|-----------------------------------------------------------------------------------------|
| 主数据源     | gmtrade bridge HTTP API（独立部署的 bridge 服务）                                                |
| Fallback | 本地 `PaperPosition` / `PaperTrade` 投影（bridge 不可用时只用于保护性退化）                               |
| 缓存层级     | 无缓存，实时查询                                                                                |
| 代码入口     | `bridge_adapter.py:get_account_snapshot` / `place_order` / `cancel_order` / `get_order` |
| 消费方      | 持仓同步、资金管理、下单执行、真实撤单、订单对账                                                                |

### 15. 个股资金流向（辅助因子）

| 项目       | 说明                                                                                   |
|----------|--------------------------------------------------------------------------------------|
| 主数据源     | Eastmoney 非官方 `qt/stock/fflow/kline/get`                                             |
| Fallback | 无                                                                                    |
| 缓存层级     | 内存 15 分钟 TTL + 15 分钟短熔断                                                              |
| 代码入口     | `akshare_provider.py:get_stock_money_flow` → `order_flow.py:compute_money_flow_main` |
| 消费方      | `money_flow_main` 因子；供 live/paper 运行模式按需加载                                           |
| 备注       | 仅作为当前日低频辅助因子；**未接入 backtest**，也不进入主交易链路必经路径                                          |

---

## 二、因服务器网络限制执行的数据源替换

部署环境为阿里云 ECS。部分东方财富 / Eastmoney 非官方接口在服务器上长期不可用，因此代码中已经执行过主链路替换、回退移除或短熔断。
**这些历史说明保留在文档中，目的是防止后续误把已验证无效的数据源重新接回主流程。**

### 替换记录

| 被替换数据源                                                                  | 底层接口              | 替换为                                        | 替换时间                    | 影响范围                                                       |
|-------------------------------------------------------------------------|-------------------|--------------------------------------------|-------------------------|------------------------------------------------------------|
| AkShare `stock_board_industry_name_em` + `stock_board_industry_cons_em` | 东财 `clist/get`    | BaoStock `query_stock_industry`（证监会行业分类）   | 2026-04-10              | `get_industry_board_map` → sector_leader_diffusion 策略      |
| AkShare `stock_zh_a_spot_em`（日线板块统计 / 实时行情补字段）                          | 东财 `clist/get`    | bridge `/quotes/snapshot` + pytdx 批量/单标的快照 | 2026-04-10 ~ 2026-04-14 | 实时快照链路、`_compute_sector_stats_simple`、`prefetch_snapshots` |
| Eastmoney `ulist.np/get` 批量行情                                           | 东财 `ulist.np/get` | bridge `/quotes/snapshot` + pytdx          | 2026-04-14              | `prefetch_snapshots()` 预取链路                                |

### 替换说明

**行业板块映射 → BaoStock 证监会行业分类**

- 东财版本按东方财富自定义行业分类（约 100+ 行业），BaoStock 版本按证监会行业分类标准（84 个行业）
- 分类粒度略有差异，但 `symbol → industry` 双向映射的数据结构完全一致
- BaoStock 数据每日更新，通过 `bs.query_stock_industry()` 获取
- 早期曾作为降级路径存在；现因 ali 环境长期不可用，东财行业板块路径已从代码中移除并收口到 BaoStock

**实时快照 / 板块涨跌幅统计 → bridge + pytdx**

- 原方案曾调用 `ak.stock_zh_a_spot_em()` 或 `ulist.np/get` 获取全量 A 股实时行情，ali 环境长期失败
- 现方案以 bridge `/quotes/snapshot` 为主，pytdx 为补齐/回退
- `prev_close` 走历史日线回退，涨跌停价走 `_validate_price_limit()` 自算，`turnover_rate` 走 pytdx 流通股本自算
- pytdx 走通达信 TCP 协议，不依赖东财 HTTP 接口，不受上述 IP 封禁影响

---

## 三、当前不可用 / 受限的数据路径

| 路径                                                                      | 状态            | 影响评估                                                                |
|-------------------------------------------------------------------------|---------------|---------------------------------------------------------------------|
| AkShare `stock_zh_a_spot_em`                                            | ali 实测不可用     | 已从实时快照与 A 股列表降级路径移除，防止重复命中无效源                                       |
| Eastmoney `ulist.np/get` 批量行情                                           | ali 实测不可用     | 已从 `prefetch_snapshots()` 移除，由 bridge `/quotes/snapshot` + pytdx 覆盖 |
| AkShare `stock_board_industry_name_em` / `stock_board_industry_cons_em` | ali 实测不可用     | 已从行业映射路径移除，统一收口到 BaoStock                                           |
| AkShare `stock_hsgt_stock_statistics_em`                                | ali 实测不可稳定使用  | 代码保留但加 30 分钟短熔断，不放入高频主链路                                            |
| AkShare `stock_lhb_detail_em`                                           | ali 实测不可稳定使用  | 代码保留但加 30 分钟短熔断，不放入高频主链路                                            |
| Eastmoney `FundMNewApi/FundMNFInfo`                                     | ali 实测 0/5 成功 | 当前未接入系统，后续也不应作为生产链路候选                                               |
| mihomo 代理 → 东财 `clist/get`                                              | 代理出口 IP 也被封   | 代理方案无法绕过此封禁                                                         |
| Tushare `daily_basic` / `stk_premarket`                                  | 权限 / 积分受限     | 当前不可用作现网主源；涉及股本、市值或盘前字段时不能假定该路径稳定可用                              |

### 已验证在服务器不可用或不建议接入的数据源（保留告警清单）

> 本段用于记录“已经在 ali 环境多轮验证失败”的源，避免后续重构或加新因子时再次误接入。

- `stock_zh_a_spot_em`：东财实时行情，ali 环境不可用，已移除
- `ulist.np/get`：东财批量行情，ali 环境不可用，已移除
- `stock_board_industry_name_em` / `stock_board_industry_cons_em`：东财行业板块接口，ali 环境不可用，已移除
- `stock_hsgt_stock_statistics_em`：标的级北向资金，ali 当前不可稳定使用，仅保留短熔断兜底
- `stock_lhb_detail_em`：龙虎榜，ali 当前不可稳定使用，仅保留短熔断兜底
- `FundMNewApi/FundMNFInfo`：基金详情接口，ali 多轮实测失败，不建议接入生产链路
- Tushare `daily_basic` / `stk_premarket`：当前受权限 / 积分限制，不可作为现网主源

---

## 四、数据源依赖拓扑

```
策略评估
├── 全部策略
│   └── 日线 OHLCV ← AkShare stock_zh_a_daily → [fallback] GM Provider
│
├── 盘中策略 (opening_auction_continuation, false_breakout_trap, ...)
│   └── 实时行情 ← bridge /quotes/snapshot → [补齐/回退] pytdx
│
├── 分钟策略 (hidden_accumulation, high_distribution_divergence, machine_oscillation_harvest)
│   └── 5 分钟线 ← GM Provider → [fallback] pytdx → BaoStock → TimescaleDB
│
├── announcement_event / regulatory_risk_suppression
│   ├── 公告 ← CnInfo API → [fallback] AkShare stock_notice_report
│   ├── THS 低频增强 ← stock_zyjs_ths / stock_ggcg_em / stock_gdfx_holding_change_em / stock_profit_forecast_em
│   └── LLM 评分 ← OpenAI 兼容 → [fallback] 关键词粗分
│
├── northbound_flow
│   ├── 北向总量 ← AkShare stock_hsgt_hist_em（正常）
│   └── [可选辅助确认] 个股资金流向 ← Eastmoney qt/stock/fflow/kline/get（仅 live/paper）
│
├── dragon_tiger
│   └── 龙虎榜 ← AkShare stock_lhb_detail_em（ali 不稳定，短熔断）
│
├── sector_leader_diffusion
│   ├── 题材语义 ← THS concept map
│   ├── [fallback] 行业映射 ← BaoStock query_stock_industry
│   └── 板块涨跌幅 ← bridge /quotes/snapshot + pytdx
│
├── index_rebalance
│   └── 指数成分 ← AkShare index_stock_cons_csindex（正常）
│
└── 执行层
    └── 账户/持仓/下单/撤单/对账 ← gmtrade bridge HTTP API
```
