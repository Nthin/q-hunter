# 数据源全景登记表

更新时间：2026-05-08（原 §3.12 P3 整改落地：将"下线 / 不接入 / 验真失败"内容迁出到 `data-source-blocklist.md`，本文件只保留"
当前可用主链 + 缓存 + 入口 + 运行期近零贡献清单 + 依赖拓扑"四个读者必需的视图；在 2026-05-07 基线上继续追加：因
`northbound_flow` / `index_rebalance` 长期 stale，关联 hunt 策略已在 `app/domain/strategies/registry.py` 中由 ENABLED 降级为
EXPERIMENTAL）

> 本文档记录系统各维度数据的**当前实际使用数据源**链路（含降级路径）、缓存策略与代码入口。
>
> 与本文件配套阅读：`docs/datasource/data-source-blocklist.md`——承载所有"已下线 / 不接入 / 验真失败"
> 的数据源黑名单决策与验真日志。当你查找某个接口，如果在本登记表没有找到，请到 blocklist 中确认是否已被下架或评估不接入，避免重复接入已被验真失败的源。
>
> 数据源状态只以 **qh** 目标环境（`ssh qh`，容器 `q_hunter_app`）实测为准；历史其他环境或网络路径结论不作为接入依据。

> ⚠️ **【止血公告：相关策略已降级 EXPERIMENTAL】（2026-05-08 整改）**
>
> 本登记表第 4 节"北向资金（标的级）"自承的"事实可用性 ≈ 0"，以及第二节"运行期隐形缺失 / 近零贡献清单"中
`northbound_flow` / `index_rebalance` / `index_rebalance_score` 长期 100% `MISSING_DATA` 或 0 分 `NOT_TRIGGERED`
> 的事实，已在策略层做止血处理：
>
> - `northbound_flow` 策略：`status` 由 `ENABLED` 改为 `EXPERIMENTAL`（`app/domain/strategies/registry.py`）；
> - `index_rebalance` 策略：同上。
>
> 这意味着：即使 `data_source_unavailable` 描述未变，这两个策略也不会再被 `paper_trading_daily._step_load_strategies` /
`paper_trading_intraday._load_intraday_strategies` 加载，不会以 ENABLED 形态占用策略组合权重。
>
> 数据源条目（第 4 节 / `data-source-blocklist.md` §三相关条目）保持原状不变，因为：① provider 仍可被调用（用于实验性回放、历史回放、监控指标）；②
> 横向分位预聚合 `_build_cross_section_factors` 中 `northbound_flow` base 字段仍可作为 `sector_leader_diffusion` 软依赖；③
> 待主链恢复或替代源接入后即可一行 status 改回 ENABLED。
>
> 详见 `docs/common/architecture.md` 顶部"止血公告 2"以及 13.3.2 节恢复条件。

> **2026-05-06 起 `AkshareProvider` 已按数据维度拆为 1 base + 4 sub-provider**：
> `akshare_provider_base.py`（共享缓存 / 熔断器 / 重试 / HTTP helper / symbol 转换）
> + `akshare_bars_provider.py`（日线 / 分钟线 / 交易日历 / 指数成分变更）
> + `akshare_market_flow_provider.py`（北向 / 龙虎榜 / 公告 / 行业板块映射 / 板块成分 / 已下线资金流与宽度兼容签名）
> + `akshare_security_master_provider.py`（A 股列表 / 个股股本 / 业务基础信息 / 股东高管变动 / 业绩预测 / daily_basic 估值）
> + `akshare_sector_provider.py`（同花顺概念板块 / 业绩预告 / 财报预约）。
    > 调用方实例化方式不变（仍 `AkshareProvider()`），访问改走子属性 `provider.bars` / `provider.market_flow` /
    `provider.security_master` / `provider.sector`；各方法签名 / 返回结构 / 缓存 key / TTL
    与拆分前完全一致。本登记表中的「代码入口」列已按新文件归属更新。

---

## 一、各维度数据使用链路

### 1. 日线 OHLCV

| 项目       | 说明                                                                                            |
|----------|-----------------------------------------------------------------------------------------------|
| 主数据源     | AkShare`stock_zh_a_daily`（新浪源）                                                                |
| Fallback | GM Provider（经 gmtrade bridge 获取日线）；StockDB 仅在 GM 日线已返回但非价格字段缺失时补 `turnover_rate` / `amplitude` / `pct_change`（`actual_adjust=none`，不覆盖 Sina/GM 的 OHLCV）。**Sina 与 GM 双失败时**才启用 StockDB 整段同源价格兑底（`复权` 因子表 → `hfq=raw×cum`），返回 DEGRADED 且**不写磁盘缓存、不写 `daily_bars`**（能力与实测见 `free-stockdb-datasource-api.md`） |
| 缓存层级     | 进程内 TTL → Redis 增量缓存 → API；API 命中后同步写 `daily_bars` 表；StockDB `turnover` 写入前统一除以 100，保持 `turnover_rate` 小数比例契约；StockDB hfq 兑底结果仅进程内缓存，不落磁盘/不落库（与 Sina hfq 基准不同，禁止逐日混拼） |
| 代码入口     | `akshare_bars_provider.py:BarsProvider.get_daily_bars`（facade `provider.bars.get_daily_bars`） |
| 消费方      | 全部策略因子计算（技术指标、价量、动量等）                                                                         |

### 2. 盘中实时行情

| 项目       | 说明                                                                                                                                              |
|----------|-------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | gmtrade bridge`/quotes/snapshot` 主路径 + 新浪 HTTP 批量预取 + 腾讯 HTTP 批量补齐                                                                              |
| Fallback | 非持仓候选池盘中预取不再走 PyTDX 批量 quote；单标的读取仍可用 pytdx 兜底补齐 `last_price` / `prev_close`，`turnover_rate` 仅在已命中 PyTDX 流通股本缓存时自算，缺失/超时不阻断盘中执行                 |
| 缓存层级     | 新浪批量预取 → 腾讯批量补齐；bridge 侧带短熔断。2026-05-11 qh 现网起，盘中候选池快照预取已移除 PyTDX 批量 quote / 流通股本预取，避免大候选池下阻塞整轮 tick                                            |
| 代码入口     | `realtime_market.py:get_snapshot`                                                                                                               |
| 消费方      | 盘中策略评估、板块统计涨跌幅计算                                                                                                                                |
| 备注       | 2026-04-29 qh 盘中复测确认东财`ulist.np/get` 仍 `RemoteDisconnected`，已从实时快照 fallback 链路移除（详见 `data-source-blocklist.md`）；`stock_zh_a_spot_em` 仍保留为不可用告警项 |

### 3. 5 分钟线

| 项目      | 说明                                                                                                                                                                                                                                   |
|---------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 盘中路径    | `realtime_market.py:get_minute_bars`：GM Provider（经 gmtrade bridge 获取分钟线） → pytdx → BaoStock`query_history_k_data_plus`                                                                                                               |
| 日级模拟盘路径 | `baostock_provider.py:get_minute_bars`：先读 `minute_bars` 缓存表 → GM Provider → BaoStock`query_history_k_data_plus`，不经过 pytdx（2026-05-08：backtest 全链路已下线，此路径仅服务 paper_trading 每日收盘决策与分钟线预下载；详见 `docs/common/architecture.md` 顶部"系统范围说明"） |
| 持久化     | `minute_bars` 表缓存（读取命中后直接返回；GM / BaoStock 命中后写回）                                                                                                                                                                                     |
| StockDB 状态 | 原始 1m **可读**（`MINUTE_FALLBACK` 默认 true）；写库关。shadow **仅** `/free-stockdb-upgrade-observe` 或 `/api/system/stockdb-upgrade-observe` 手动触发（warmup 不自动采样）。覆盖率未达 99% 前 `ready_for_minute_write` 必须 false                                                                 |
| 消费方     | hidden_accumulation、high_distribution_divergence、machine_oscillation_harvest                                                                                                                                                         |

### 4. 北向资金（标的级）

| 项目       | 说明                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
|----------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | AkShare`stock_hsgt_hold_stock_em(market="北向", indicator="今日排行")`                                                                                                                                                                                                                                                                                                                                                                                                  |
| Fallback | 无                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| 缓存层级     | 进程内内存缓存 4h，不写磁盘 / 不走 Redis（避免陈旧快照被持久化）；MISSING_DATA 走 15 分钟短缓存                                                                                                                                                                                                                                                                                                                                                                                                    |
| 代码入口     | `akshare_market_flow_provider.py:MarketFlowProvider.get_northbound_holdings_today_rank`（facade `provider.market_flow.get_northbound_holdings_today_rank`），熔断器`akshare_provider_base.py:northbound_holdings_today_breaker`                                                                                                                                                                                                                                         |
| 消费方      | northbound_flow 策略；横向分位预聚合 `_build_cross_section_factors` 中 `northbound_flow` base                                                                                                                                                                                                                                                                                                                                                                                |
| 备注       | 字段语义：`今日增持估计-市值`（万元，正=净买入估算 / 负=净卖出）；返回包含 `代码 / 日期 / 今日增持估计-市值`，code 取 6 位 zfill。**事实可用性 ≈ 0**：实测 AkShare 该接口长期返回 2024-08-16 历史快照（lag_days≈600+），provider 内置 7 天 lag 阈值，超过阈值自动降级为 `MISSING_DATA(snapshot_lag_too_large)`，因此 `northbound_flow` 因子在主链上保持 unavailable，相关策略横向分位不可用时 fallback 到 legacy_score。替代源验真失败清单（Eastmoney `RPT_MUTUAL_STOCK_NORTHSTA` / `RPT_MUTUAL_HOLDSTOCKNORTH_STA`、雪球北向、HKEX、中证等）详见 `data-source-blocklist.md`。当前不得去掉 provider 7 天 lag 阈值。 |

### 5. 北向资金（总量级）

| 项目       | 说明                                                                                                                          |
|----------|-----------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | AkShare`stock_hsgt_hist_em(symbol="北向资金")`                                                                                  |
| Fallback | 无                                                                                                                           |
| 缓存层级     | 进程内缓存                                                                                                                       |
| 代码入口     | `akshare_market_flow_provider.py:MarketFlowProvider.get_northbound_flow`（facade `provider.market_flow.get_northbound_flow`） |
| 消费方      | 当前未接入 `northbound_flow` 因子；仅保留 provider 能力，可作为后续市场级背景数据                                                                     |

### 6. 龙虎榜

| 项目       | 说明                                                                                                                                                                                                 |
|----------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | AkShare`stock_lhb_detail_em` → 标准化处理                                                                                                                                                               |
| Fallback | Eastmoney `RPT_DAILYBILLBOARD_DETAILS` 直连同源兜底（复用 `_eastmoney_get_json` + 熔断 `dragon_tiger_eastmoney_breaker`）；AkShare 异常 / 熔断开 / 返回空 时低频触发，盘后预热磁盘缓存、盘中只读                                                                                                                              |
| 缓存层级     | 进程内缓存 → Redis 静态缓存（7 天 TTL）/ 盘中按 trade_date 缓存（T-1 静态数据）/ 30 分钟短熔断                                                                                                                                 |
| 代码入口     | `akshare_market_flow_provider.py:MarketFlowProvider.get_dragon_tiger_standardized`（facade `provider.market_flow.get_dragon_tiger_standardized`），熔断器`akshare_provider_base.py:dragon_tiger_breaker` |
| 消费方      | dragon_tiger 策略、板块统计龙头评分                                                                                                                                                                           |
| 备注       | qh 容器调用 `ak.stock_lhb_detail_em(start_date="20260424", end_date="20260424")` 返回 85 行，源可用；但近期策略快照 100/100 `not_triggered` 表示目标标的未贡献或消费链路 / 样本未命中，不等同数据源不可用；仍不建议进入高频热路径，原因是 T-1 / 低频静态源且缺少稳定事实表与覆盖统计。**2026-07-30 起并行比对**：StockDB 在线 MCP `get_billboard_list` 单次返回全市场（289KB）且含营业部明细，已落镜像表 `billboard_daily`（见 §17）；连续 5 个交易日比对达标后允许反转为主源、AkShare 降兜底 |

### 7. 公告事件

| 项目       | 说明                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
|----------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | 巨潮 CnInfo API（`cninfo_provider.py:query_announcements`）                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| Fallback | 单标的 `fetch_events` 无巨潮事件时回退 AkShare`stock_notice_report`；全市场 `fetch_market_events` 在 CnInfo szse 列失败 / 分页截断（DEGRADED / error_columns / empty_columns / pages_per_column 截断）时由深交所 SZSE `annList` 补充（`szse_announcement_provider.py`）；非新增覆盖维度、与巨潮同源兜底                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| 缓存层级     | 内存 TTL 缓存 / 盘中按 trade_date 缓存                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| 代码入口     | `event_provider.py:fetch_market_events/fetch_events/build_symbol_event_view`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| 消费方      | announcement_event、regulatory_risk_suppression                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| 备注       | qh 实测 GET 方式旧参数和新参数均不可靠 / 500，不作为可用结论；代码使用 POST。POST 全市场 `column=szse` / `sse` + `seDate` 可返回公告，示例 2026-04-20~2026-04-26 总量 59847；**巨潮服务端无视客户端传入的 `pageSize`，固定每页 ~30 条**，分页终止以接口返回 `hasMore=False` 为准。2026-05-06 起 `fetch_market_events` 已支持翻页（`settings.event_market_max_pages` 默认 20，单 column 累积至 `hasMore=False` 或达到上限）+ `target_symbols` 过滤（默认 = `execution_candidates ∪ positions`，限制评分范围避免无效 LLM 调用）；2026-05-08 Phase B-18 进一步把 `fetch_market_events` 默认 `page_size` 改为 30（调用方 `paper_trading_daily` / `paper_trading_intraday` 已同步），消除"声称 50 实得 30"的误导性常量。**qh 实测 API 声称页码与实际可取页码不一致**：单 seDate 在 `totalRecordNum=15381` 级别时，szse 约第 24 页、sse 约第 62 页后服务端返回非 JSON / 5xx；实际一天可取公告约 690（szse）+ 1830（sse）≈ 2520 条，远低于 API 声称的 `totalRecordNum` × 2；`_query_column` 遇异常即停止并保留已得结果，不会把半截页面判为失败。POST 单标的仅 `stock=600519` 返回 0，`stock=600519,gssh0600519` 可返回 2 条，说明单标的需要 orgId 组合或先查全市场 / 证券映射；新参数 `column=szse_main;sse` + `securitiesCode/startDate/endDate` POST 返回 HTTP 500，不接入（详见 `data-source-blocklist.md`） |

### 8. 事件 LLM 评分

| 项目       | 说明                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
|----------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | OpenAI 兼容协议 LLM（`llm_scorer.py`，配置项 `LLM_*`）                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| Fallback | 关键词粗分（无 LLM 时降级）                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| 持久化      | `event_score_snapshots` 表冻结（同一事件不重复评分）                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| 代码入口     | `event_provider.py:score_events`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| 消费方      | announcement_event、regulatory_risk_suppression                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| 备注       | 评分链路：冻结缓存 → 关键词粗分 → 仅 4 类 LLM-worthy 事件（regulatory / announcement_positive / announcement_negative / index_rebalance）走 LLM → 批量分片（`llm_batch_size`）→ 持久化冻结。2026-05-06 起 `score_events` 支持 `llm_call_budget` per-run cap（`settings.llm_call_budget_per_run` 默认 200，**语义以事件条数计**，不是 batch 数；`llm_batch_size` 仅决定 HTTP 批量分片大小，不会放大本预算），超出预算的 LLM-worthy 事件回落到 keyword 评分；manifest 记录 `llm_budget` / `llm_truncated` 计数。2026-05-08 Phase B-18 起超预算时按 `_LLM_PRIORITY_ORDER = (regulatory, announcement_negative, announcement_positive, index_rebalance)` 稳定排序截断（差距报告 3.10 止血），保住硬阻断类 `regulatory`（`regulatory_risk_suppression` 第一闸）优先进入 LLM；同优先级保持输入 idx 稳定；manifest 新增 `llm_truncated_by_type` 分类审计字段。qh 现网抽样（2026-05-08 / 824 条）分布：neutral=724 (87.9%) / announcement_negative=44 / regulatory=30 / announcement_positive=26 / index_rebalance=0，其中 LLM 真实命中 100 条，远低于 200 预算 —— 当前预算本身不紧张，核心止血点是"超预算时该保谁"。 |

### 8.1 标的级 THS 低频事件增强

| 项目       | 说明                                                                                                                                                                                                                                                                        |
|----------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | AkShare THS / Eastmoney 低频接口：`stock_zyjs_ths`、`stock_ggcg_em`、`stock_gdfx_holding_change_em`、`stock_profit_forecast_em`                                                                                                                                                   |
| Fallback | 无；不可用时跳过该低频增强，不影响公告主链                                                                                                                                                                                                                                                     |
| 缓存层级     | 内存 TTL；主营业务按日级缓存，高管/股东/盈利预测按 4 小时缓存                                                                                                                                                                                                                                       |
| 代码入口     | `akshare_security_master_provider.py:SecurityMasterProvider.get_stock_business_info/get_management_change/get_shareholder_change/get_profit_forecast`（facade `provider.security_master.<method>`） → `event_provider.py:fetch_events/build_symbol_event_view/score_events` |
| 消费方      | `announcement_event`、`regulatory_risk_suppression`，以及 paper / intraday 共享的 symbol 事件视图                                                                                                                                                                                    |
| 备注       | 属低频增强源；主营业务在 symbol 增量评分时进入评分文本，股东/高管/盈利预测只在单标的 `fetch_events` / `build_symbol_event_view` 中转成 symbol 级`RawEventItem` 后参与增量评分；全市场 `fetch_market_events` 不加载这些低频增强；**全球资讯未接入本轮主链**                                                                                         |

### 9. 行业板块映射

| 项目       | 说明                                                                                                                                                                                      |
|----------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | **StockDB `板块*` 镜像的申万一级**（bridge `GET /stockdb/boards`，筛 `type=sw_1`）。与 THS 概念共用同一次响应，不额外增加上游请求                                                                                       |
| Fallback | **无（兜底已移除）**。BaoStock`query_stock_industry` 2026-07-30 qh 实测单次失败要耗 131s 才返回 `None`，而本方法也在盘中逐票链路被调用，兜底带来的阻塞风险大于其收益，已从代码删除。不可用时返回 `MISSING_DATA`，行业维度按缺失处理，不伪造归属 |
| qh 验收（2026-07-30） | 28 个申万一级板块（**2014 版口径**，非 2021 版 31 个）／覆盖 5011 只／占生产票池 5546 的 90.3%（剔除 330 只北交所后约 96%）／15 只多归属按板块名排序取首个（`multi_assigned_count` 可观测）／抽样 `600633→传媒`、`000001→银行`、`600519→食品饮料` 正确；首拉约 0.77s，进程内缓存 0.000s，磁盘缓存 0.005s |
| 缓存层级     | 进程内缓存 → Redis 静态缓存（成功 24 小时 TTL，键 `industry_board_map_stockdb_sw_l1_v1`，键名带口径标记）；失败结果进程内短负缓存 30 分钟（`INDUSTRY_BOARD_MAP_EMPTY_TTL_SECONDS`），避免故障期盘中逐票重打 bridge |
| 代码入口     | `akshare_market_flow_provider.py:MarketFlowProvider.get_industry_board_map`（facade `provider.market_flow.get_industry_board_map`） → `_get_industry_board_map_stockdb`（唯一来源）                            |
| 消费方      | sector_leader_diffusion 策略                                                                                                                                                              |
| 备注       | 映射载荷内带 `source=stockdb_sw_l1` 与 `taxonomy=sw_l1`，经 `resolve_symbol_sector_data` 透传为决策快照的 `symbol_sector_source`，"这次用的是哪套分类"可从快照直接回溯；东财`stock_board_industry_name_em` / `stock_board_industry_cons_em` 与 BaoStock 行业兜底均已从代码移除，历史原因见 `data-source-blocklist.md` 第二、三节 |

### 9.1 THS 概念板块映射与语义增强

| 项目       | 说明                                                                                                                                                                             |
|----------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | **StockDB `板块*` 镜像**（bridge `GET /stockdb/boards`，筛 `source=ths` + `type=concept`）。akshare 1.18.53 已移除 `stock_board_concept_cons_ths`，akshare THS 成分股链路在现网恒不可用（2026-07-26 核查） |
| Fallback | akshare `stock_board_concept_name_ths` + `stock_board_concept_cons_ths`（接口恢复时自动优先）；两条链路均不可用时由 `resolve_symbol_sector_data` 回退申万一级行业映射（§9）                                                              |
| 缓存层级     | 进程内缓存 + Redis 静态缓存（12 小时 TTL）；akshare 路径用 `ths_sector_map_v1`，StockDB 兜底用独立键 `ths_sector_map_stockdb_v1`，保证来源可追溯；akshare 构建期带时间预算与连续失败阈值                          |
| 代码入口     | `akshare_sector_provider.py:SectorProvider.get_ths_sector_map/get_ths_sectors_by_symbol`（facade `provider.sector.<method>`） → `strategy_runtime.py:resolve_symbol_sector_data` |
| 消费方      | `paper_trading_daily.py` 主循环、`paper_trading_intraday.py` 的 `sector_data` 构建；`sector_leader_diffusion`、`leader_strength`、`sector_breadth`                                       |
| 备注       | THS 优先用于更细粒度题材语义；若 THS 映射缺失或无统计结果，自动回退申万一级行业分类（§9）。StockDB 兜底返回 `DEGRADED`、`query_info.source=stockdb_boards`；上游同为同花顺，`resolve_symbol_sector_data` 仍标记 `ths_concept`，`ths_sector_purity` 因子据此恢复可用 |

### 10. 板块涨跌幅统计

| 项目      | 说明                                                                                                                                          |
|---------|---------------------------------------------------------------------------------------------------------------------------------------------|
| 盘中路径    | 先由 `prefetch_snapshots` 预取新浪 → 腾讯快照，`_build_realtime_returns_from_gateway` 再以 `include_bridge=False` 读取缓存计算涨跌幅；单标的缺口仍可由 PyTDX 兜底，不调用 bridge |
| 日级模拟盘路径 | 仅当 `pytdx_enabled` 时用 pytdx`batch_get_quote_snapshots` 批量获取 `last_price` / `prev_close` 计算涨跌幅；否则返回空统计                                       |
| 缓存层级    | 盘中 15 分钟 TTL / 日线无持久化                                                                                                                       |
| 代码入口    | `paper_trading_candidates.py:CandidatePoolService.compute_sector_stats_simple`（facade `svc.candidates.compute_sector_stats_simple`）         |
| 消费方     | sector_leader_diffusion 策略                                                                                                                  |

### 11. A 股列表（候选池粗筛）

| 项目       | 说明                                                                                                                                                                                                             |
|----------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | GM Provider `get_instrumentinfos(symbols="SHSE.*, SZSE.*")`（可用时优先，携带 board/listed_date/股本字段）                                                                                                                   |
| Fallback | Redis 静态缓存 → AkShare`stock_info_a_code_name`（非东财 `clist/get`）                                                                                                                                                  |
| 缓存层级     | 进程内缓存 → Redis 静态缓存（24 小时 TTL）；GM 命中、Redis 命中或 AkShare 命中都会回填 `security_instruments`                                                                                                                            |
| 代码入口     | `akshare_security_master_provider.py:SecurityMasterProvider.get_stock_list`（facade `provider.security_master.get_stock_list`）                                                                                  |
| 消费方      | 模拟交易候选池粗筛                                                                                                                                                                                                      |
| 备注       | `stock_zh_a_spot_em` 已不再作为降级路径接入（验真失败记录见 `data-source-blocklist.md`）；股票列表结果会继续回填 `security_instruments`，但主列表源并不稳定携带完整股本字段；`total_shares` / `float_shares` 当前已通过雪球 screener 低频补空显著改善，并在 2026-07-03 起增加 StockDB 本地补空；仍需按覆盖率、新鲜度和异常率判断是否可作为硬过滤输入 |

#### 11.1 `security_instruments` 静态证券元数据现状

- 设计目标：承接 GM 股票列表、AkShare 股票列表增强、StockDB 本地补空、雪球 screener 批量补空，以及 AkShare / 雪球 / BaoStock 单标的补空链路回填的
  `listed_date`、`total_shares`、`float_shares` 等静态字段，供
  `exclude_new_listing_days_lt` 与 `min_market_cap` 等 selection filters 使用。
- 线上现状：截至 2026-04-26 核查，qh 当前 `security_instruments` 中 6 位股票代码 5511 条，`total_shares` 与
  `float_shares` 覆盖各 4920 条。此前"股本字段几乎为空"的状态已通过低频补空显著改善；2026-07-03 起新增 StockDB 本地补空并进入 5 个交易日观察期，但仍不是无需治理的完成态。
- 雪球 screener 实测：在 qh 服务器先访问 `/hq` 预热后，调用
  `v5/stock/screener/quote/list.json?page=<n>&size=90&order=asc&order_by=symbol&market=CN&type=sh_sz`，56 页返回
  5000 行，完整覆盖激进型主策略组 2026-04-24 的 1584 个 execution candidate；`total_shares` / `float_shares`
  校验为 1584/1584 有效。已部署并执行一次低频补空预热：`pages=56`、`fetched_rows=5000`、有效记录 5000、
  `updated_total_shares=4919`、`updated_float_shares=4919`、`errors=0`。
- 数据源角色：GM 股票列表是当前股票列表优先源；StockDB 可作为 Windows 本地 `total_shares` / `float_shares` 补空源；雪球 screener 可作为低频批量补空源；雪球
  company profile 仅用于单标的上市日期兜底；BaoStock 用于单标的上市日期兜底。
  不应把 StockDB 描述为上市日期来源，也不应让它成为盘中实时依赖；不应把雪球描述为静态元数据主源。雪球没有 `free_share` / `free_shares`，不得描述为可提供自由流通股本；
  `float_market_capital` 只适合用于校验，不作为静态元数据落库。
- 影响：`selection_filters.min_market_cap` 当前由 `daily_bars.close × security_instruments.total_shares`
  动态派生总市值，单位按亿元比较；当派生链路整体 ready 时会执行真实硬过滤；单标的缺少 close / 股本时仅该标的跳过市值比较，可能放宽实际筛选口径。
  `daily_basic.total_shares` / `daily_basic.float_shares` 仍只是辅助字段，不直接参与硬过滤。
- 结论：当前应将 `security_instruments` 视为"表结构、回填链路与股本低频补空已可用，支持 `min_market_cap`
  部分硬过滤；但覆盖率、新鲜度、异常率仍需治理，未覆盖标的会跳过市值比较"。

### 12. 交易日历

| 项目       | 说明                                                                                                    |
|----------|-------------------------------------------------------------------------------------------------------|
| 主数据源     | GM Provider（优先）                                                                                       |
| Fallback | Redis 全量日历缓存 → AkShare`tool_trade_date_hist_sina`；仅盘中 T-1 推算在交易日历不可用时降级为跳过周末的工作日估算                    |
| 缓存层级     | 进程内缓存（24 小时）→ Redis 静态缓存（7 天 TTL，全量日历）                                                                |
| 代码入口     | `akshare_bars_provider.py:BarsProvider.get_trade_calendar`（facade `provider.bars.get_trade_calendar`） |
| 消费方      | 调度器交易日判断、回补缺失交易日、盘中 T-1 日期推算                                                                          |

### 13. 指数成分变动

| 项目       | 说明                                                                                                                                                                                                   |
|----------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | GM Provider 指数成分股（可用时优先）                                                                                                                                                                             |
| Fallback | AkShare`index_stock_cons_csindex`                                                                                                                                                                    |
| 缓存层级     | 进程内缓存（24 小时）                                                                                                                                                                                         |
| 代码入口     | `akshare_bars_provider.py:BarsProvider.get_index_constituents_change`（facade `provider.bars.get_index_constituents_change`）                                                                          |
| 消费方      | 当前无生产策略 / 候选源消费；模拟盘候选池统一走全 A 股主板筛选路径（`_get_execution_candidates` 已在 2026-05-07 清理掉 hs300 死代码，不再存在指数成分股候选源分支），不再消费指数成分作候选源；`index_rebalance` 策略本身不直接消费该接口（仅消费公告事件链路中 `event_type=index_rebalance` 事件） |
| 备注       | qh 实测仅能得到当前成分快照（如`000300` 返回 2026-04-24 成分 300 行），不提供历史调入/调出事件；接口本身保留作为后续指数级因子的潜在数据来源。**2026-07-30 起指数权重 / 历史成分改由 StockDB 在线 MCP 提供（唯一源=主源，见 §17）**：`get_index_stocks(index, date)` 可取任意历史日成分、`get_index_weights` 月度权重；跨期 diff 落 `index_constituent_events`，作为 `index_rebalance` 解冻评估输入 |

### 14. 掘金账户 / 持仓 / 订单执行

| 项目       | 说明                                                                                      |
|----------|-----------------------------------------------------------------------------------------|
| 主数据源     | gmtrade bridge HTTP API（独立部署的 bridge 服务）                                                |
| Fallback | 本地`PaperPosition` / `PaperTrade` 投影（bridge 不可用时只用于保护性退化）                                |
| 缓存层级     | 无缓存，实时查询                                                                                |
| 代码入口     | `bridge_adapter.py:get_account_snapshot` / `place_order` / `cancel_order` / `get_order` |
| 消费方      | 持仓同步、资金管理、下单执行、真实撤单、订单对账                                                                |

### 15. 业绩预告（辅助信号）

| 项目   | 说明                                                                                                                                                                                      |
|------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源 | Eastmoney `datacenter-web` `RPT_PUBLIC_OP_NEWPREDICT`，qh 验真通过                                                                                                                           |
| 缓存层级 | 内存 4 小时 TTL                                                                                                                                                                             |
| 代码入口 | `akshare_sector_provider.py:SectorProvider.get_performance_forecast`（facade `provider.sector.get_performance_forecast`）                                                                 |
| 消费方  | 当前无生产策略 / 因子直接消费；仅在字段契约中登记为辅助信号候选                                                                                                                                                       |
| 备注   | 仅辅助/软信号，不进入硬过滤；字段契约只登记 `PREDICT_FINANCE` / `PREDICT_AMT_*` / `NOTICE_DATE`，provider 返回中还保留证券简称、报告期、预告类型、变动原因等辅助字段；与 THS 低频事件增强中的 `get_profit_forecast(stock_profit_forecast_em)` 不是同一路径 |

### 16. 财报预约（辅助信号）

| 项目   | 说明                                                                                                                                   |
|------|--------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源 | Eastmoney `datacenter-web` `RPT_PUBLIC_BS_APPOIN`，qh 验真通过                                                                            |
| 缓存层级 | 内存 4 小时 TTL                                                                                                                          |
| 代码入口 | `akshare_sector_provider.py:SectorProvider.get_report_appointment`（facade `provider.sector.get_report_appointment`）                  |
| 消费方  | 当前无生产策略 / 因子直接消费；仅在字段契约中登记为辅助信号候选                                                                                                    |
| 备注   | 仅辅助/软信号，不进入硬过滤；字段契约只登记 `FIRST_APPOINT_DATE`、`ACTUAL_PUBLISH_DATE`、`IS_PUBLISH`；provider 返回中还保留证券简称、报告期与多次变更日期；**禁止使用 `UPDATE_DATE`** |

> 已下线 / 已评估不接入的数据源子条目（原 §15 个股资金流向、§15.1 概念资金流向、§15.2 市场宽度、§15.5 新浪 WebSocket
> 实时行情推送）集中迁移到 `data-source-blocklist.md` 第一节，便于与验真失败清单同处一栏阅读。

### 17. StockDB 在线 MCP 镜像源（2026-07-30 接入）

方案与实测证据见 `docs/harness/stockdb-mcp-integration-plan-20260730.md`；协议与限制见
`free-stockdb-datasource-api.md` §1.5/§3.3.6。

**核心架构约束（镜像消费模式）**：消费方（因子/策略/筛选）永远只读本地镜像表，绝不直连 MCP；
MCP 只被盘后批任务调用。MCP 中断被转化为"镜像更新延迟"而非链路故障。

| 项目       | 说明                                                                                                                                                                                                          |
|----------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | 在线 MCP `8.138.149.215:7898/mcp`（JSON-RPC over HTTP，自管 `Mcp-Session-Id`）；**不经 gmtrade_bridge**，不改任何现有 provider base_url                                                                                       |
| Fallback | 无（各维度见下表；镜像陈旧时按 MISSING_DATA 降级，不用陈旧值冒充新值）                                                                                                                                                                   |
| 缓存层级     | PostgreSQL 镜像表（`money_flow_daily` / `billboard_daily` / `index_weight_snapshots` / `index_constituent_events`，均带 `data_asof_date`）+ `daily_basic_snapshots` 估值补源（无 `data_asof_date` 列，改为写入前 lag 门控）+ `security_instruments.listed_date` 补空 |
| 代码入口     | `stockdb_mcp_provider.py:StockDBMcpProvider`（在线调用）、`stockdb_mcp_mirror_store.py`（镜像读写 + 新鲜度）、`stockdb_mcp_mirror_service.py:StockDBMcpMirrorService/StockDBMcpMirrorScheduler`（盘后批任务 + 宽窗调度）                  |
| 消费方      | `money_flow_main` 因子（经 `strategy_runtime._with_money_flow_loader` 注入镜像 loader）——**注意：该因子当前无 ENABLED 消费策略**，唯一读者 `northbound_flow` 已于 2026-07-26 退役（DISABLED），镜像有数据 ≠ 因子有贡献，观测端点会把此缺口列为显式 blocker；`exclude_new_listing_days_lt` 选股过滤（listed_date 空洞补全）；`daily_basic.ps_ttm` 估值辅助信号 |
| 观测入口     | `GET /api/system/stockdb-mcp-observe`（默认只读镜像；`include_probe` / `include_st_check` / `include_industry_diag` 才发起在线调用，盘中一律 409；探测/观察为只读路径，旁路 P1 子开关但总开关/预算/熔断仍生效）、`POST /api/system/stockdb-mcp-mirror-run`（手动补跑：开关开启时后台执行并返回 202，进度经 observe 端点查询；与夜间调度共享运行锁）、`scripts/stockdb_mcp_probe.py`（Phase 0 探测）、`scripts/stockdb_mcp_tick_research.py`（P2 研究） |
| 护栏       | `STOCKDB_MCP_ENABLED` 默认 **false**；P1 子开关（billboard/valuation/index）默认 **false**（Phase 2 逐项验收后开启）；每日预算 ≤2000 次（按 CST 日界）、请求间隔 ≥0.5s、单代码串行、单次任务 3 次退避重试、连续 5 次 500/超时熔断 30 分钟（冷却到期复位计数）；仅盘后/盘前窗口调用，手动入口在 09:15–15:30 强制拒绝 |
| 宽窗重试     | 19:30 首跑 → 每 30 分钟重试 → 次日 08:30 截止（13 小时窗口跨越实测 23 分钟级中断）；重试为**增量**（跳过已镜像标的），步骤级 `retryable` 未清空则保留重试 |

#### 17.1 各维度角色定位（按维度对比事实可靠性，不默认 MCP 只做兜底）

| 维度                | MCP 工具                            | 角色                     | 镜像/落库                                             | 现有源近期表现                                            |
|-------------------|-----------------------------------|------------------------|---------------------------------------------------|----------------------------------------------------|
| 个股资金流             | `get_money_flow`                  | **主源=唯一源**             | `money_flow_daily`（11 字段，T-1；`net_amount_*` 单位为万元） | 可用率 0（东财 2026-04-29 下线，`money_flow_main` 恒 MISSING） |
| listed_date / 退市日 | `get_all_securities` + `get_security_info`（单票兜底 ≤50/轮） | 补强（GM 仍主源，**只补空不覆盖**）  | `security_instruments.listed_date`                | GM 基本可用但存在覆盖空洞，导致误剔                                |
| 龙虎榜               | `get_billboard_list`              | 并行比对中（连续 5 日达标且旧源比对成功方可反转为主源） | `billboard_daily`（含营业部明细）                         | AkShare 可用但 T-1 静态、缺营业部明细                          |
| PE/PB/**ps_ttm**/市值 | `get_fundamentals(table=valuation)` | 并列主源（5 日比对后择优）         | `daily_basic_snapshots`（**只 UPDATE 补空、不 INSERT**，股本由万股换算为股） | 仅雪球 screener（WAF 风险、低频）                            |
| 指数权重 / 历史成分       | `get_index_weights` / `get_index_stocks` | **主源=唯一源**             | `index_weight_snapshots` / `index_constituent_events`（按月末取、月度 diff） | 可用率 0（Tushare 40203、csindex 仅快照）                    |
| ST 状态             | `get_extras(is_st)`               | 辅助校验（单票低频抽查，不替换主过滤）    | 不落表；经观测端点 `include_st_check=true` 返回              | 名称过滤为主，口径正常                                        |
| 行业三套分类            | `get_industry`                    | 单票诊断（校验本地申万 2014 口径缺口） | 不落表；经观测端点 `include_industry_diag=true` 返回         | StockDB 本地申万 L1 覆盖 90.3%                           |
| 历史 tick / 竞价 / 两融 | `get_ticks` / `get_call_auction` / `get_mtss` | 研究用途唯一源（**不进生产链路**）    | 仅 `data/research/stockdb_mcp/`（已 gitignore）        | 无源                                                 |

#### 17.2 明确不接

- `get_valuation`：退化可用（仅 `count=1` 单日、多代码丢行），估值统一走 `get_fundamentals(table=valuation)`。
- `get_last_tick` 作实时源：单票、无 SLA、有 23 分钟级中断前科，不得进入盘中链路。
- `get_locked_shares`：未证实有效返回，且无消费方。
- alpha101/191、因子看板、期货类：无当前消费方。

#### 17.3 字段契约与降级

| field_key                                | 新鲜度要求                          | missing_behavior                    |
|------------------------------------------|--------------------------------|-------------------------------------|
| `money_flow_daily.net_amount_main`       | T-1；`data_asof_date` 交易日 lag≤2 | 缺失或陈旧 → 因子 MISSING_DATA（不用陈旧值冒充新值）  |
| `billboard_daily.stockdb_mcp`            | T-1 全市场单次（P1 开关默认 false）      | 缺失时龙虎榜维度仍走 AkShare 主源               |
| `index_weight_snapshots.stockdb_mcp`     | 月末（P1 开关默认 false）             | 缺失时该维度不可用，与接入前现状一致                  |
| `index_constituent_events.stockdb_mcp`   | 月末 diff（相邻两个月末快照比对）           | 任一侧快照为空则不产出 diff；无事件时策略保持 not_triggered |
| `daily_basic.ps_ttm`（MCP `ps_ratio` 补源）   | 无 `data_asof_date` 列，改为写入前交易日 lag≤3 门控 | 只 UPDATE 补空、不 INSERT（避免抢占雪球 screener 路由）；缺失保持空值，`hard_filter_ready=False` |
| `security_instruments.listed_date`（MCP 补空） | 24h                           | 字段整体不可用时降级跳过上市天数过滤；单标的缺失时剔除该标的       |


---

## 二、运行期隐形缺失 / 近零贡献清单

> 本节记录"名义启用但近期实际近乎无贡献"的数据链路。`missing_data` 不进入分母，`not_triggered` 又可能掩盖空源，在
`triggered_relative` 口径下容易高估策略组数据覆盖质量。
>
> 样本口径：qh 环境（`ssh qh`，容器 `q_hunter_app`）本次核查样本，session 1 / 2 共 144 条，重点统计 session 2 最近决策快照，窗口
> 2026-04-10 至 2026-04-24。

| 维度 / 因子                       | 近期表现                                                     | 主要原因                                                                                                 | 影响                                                                                                                                                                                      |
|-------------------------------|----------------------------------------------------------|------------------------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 公告事件`announcement_event`      | 100/100`missing_data`                                    | 无事件评分数据；事件 provider 返回空或仍是 T3 骨架占位                                                                   | 公告源本身 qh 可用，但事件抽取/评分链路未形成有效策略输入                                                                                                                                                         |
| 北向资金`northbound_flow`         | 100/100`missing_data`                                    | AkShare`stock_hsgt_hold_stock_em` 长期返回 2024-08-16 历史快照，provider 7 天 lag 阈值降级为 MISSING_DATA           | **2026-05-08 止血**：策略 `status` 已由 ENABLED 降级为 EXPERIMENTAL，不再以 ENABLED 形态占用策略组合权重；provider 与因子链路保持不变（横向分位预聚合 `_build_cross_section_factors` 中 base 字段仍可作为 `sector_leader_diffusion` 软依赖） |
| 指数调仓`index_rebalance_score`   | 100/100`not_triggered` 且 0 分                             | 当前只有指数成分快照，没有稳定调仓事件输入                                                                                | **2026-05-08 止血**：`index_rebalance` 策略 `status` 已由 ENABLED 降级为 EXPERIMENTAL，不再以 ENABLED 形态占用策略组合权重；待接入指数调仓事件源后再恢复                                                                       |
| 板块扩散`sector_leader_diffusion` | 36 次`missing_data`"无板块归属数据"，64 次 `not_triggered`；非零贡献为 0 | 板块归属/题材语义覆盖不足或未命中                                                                                    | 板块相关策略近零贡献，需要按覆盖率治理                                                                                                                                                                     |
| 龙虎榜`dragon_tiger`             | 100/100`not_triggered`，样本强度 0                            | 空源或未上榜都被 0 分表达                                                                                       | 覆盖不足被`not_triggered` 掩盖                                                                                                                                                                 |
| 分钟线尾盘量比                       | 有贡献，但 5 次`missing_data`"minute_bars 为 None"              | 分钟线局部缺口                                                                                              | 影响尾盘量价类因子的稳定性                                                                                                                                                                           |
| 换手率 / 隐蔽吸筹                    | 局部缺失，隐蔽吸筹 4 次`missing_data`，但也有触发                        | 快照或股本字段局部缺失                                                                                          | 需持续监控缺失比例和异常率                                                                                                                                                                           |
| 市值筛选                          | 候选评估曾出现`derived_count=0`、`missing_count≈3048`；当前股本低频补空改善 | `min_market_cap` 已按 `daily_bars.close × security_instruments.total_shares` 对已覆盖标的执行硬过滤，但未覆盖标的会跳过市值比较 | 需持续治理覆盖率 / 新鲜度 / 异常率，避免未覆盖标的放宽筛选口径                                                                                                                                                      |

---

## 三、qh 验真链路与已下线清单（迁出指引）

> 原 §三"qh 数据源验证清单"与 §四"当前不可用 / 受限的数据路径"已于 2026-05-08 全量迁移到 `data-source-blocklist.md`
> ，集中收敛"下线 / 不接入 / 验真失败"三类决策，避免本登记表被黑名单史淹没。
>
> 你在本登记表查找接口后若未命中，应按以下顺序排查：
>
> 1. 先在 `data-source-blocklist.md` 第二节"qh 数据源验证清单"确认当前主链路收口记录（2026-04-10 ~ 2026-04-29 的 5
     条收口决策）；
> 2. 再查 `data-source-blocklist.md` 第三节"当前不可用 / 受限的数据路径"的表格与告警清单；
> 3. 新闻事件覆盖采集（AkShare `stock_news_em` / 新浪滚动 / 东财快讯）查 `data-source-blocklist.md` 第四节；
> 4. 已下线的子条目（个股资金流向、概念资金流向、市场宽度、新浪 WebSocket 推送）查 `data-source-blocklist.md` 第一节。
>
> 本文件后续**只承载当前可用主链**的登记，历史下线决策不回写，防止两份文档重复维护漂移。

---

## 四、P1-1：daily_basic 估值补源（2026-07-03 更新）

### 4.1 数据来源

| 来源          | 接口                                                           | 字段                                                           | 优先级   | 缓存策略                      |
|-------------|--------------------------------------------------------------|--------------------------------------------------------------|-------|---------------------------|
| StockDB     | bridge `POST /stockdb/share-info/batch`（兼容 GET 单票）      | `pe_ttm` / `pb` / `total_shares` / `float_shares`            | 本地优先补源 | 写 `daily_basic_snapshots` |
| 雪球 Screener | `https://stock.xueqiu.com/v5/stock/screener/quote/list.json` | `pe_ttm` / `pb` / `ps_ttm` / `total_shares` / `float_shares` | 低频补充链路 | 写 `daily_basic_snapshots` |

### 4.2 qh 验真结论（2026-07-03 更新）

| 接口                           | qh 实测状态                                        | 结论                                                                                                                 |
|------------------------------|------------------------------------------------|--------------------------------------------------------------------------------------------------------------------|
| StockDB `/stockdb/share-info` + `/batch` | ✅ bridge 可达；单票兼容 + 批量一次请求（≤200）；health 含 `freshness_status` / `trade_day_lag` | **本地补源可用**；用于 `daily_basic_snapshots` 的 `pe_ttm` / `pb` / 股本字段，不提供 `ps_ttm`，不作为上市日期来源；日线仅原始非价格字段补全 |
| 东财 ulist f9/f23（PE/PB）       | ❌ 2026-04-29 盘中 `RemoteDisconnected`           | **不稳定，已下线**；不得作为 PE/PB 或实时行情来源（详见 `data-source-blocklist.md`）                                                      |
| 雪球 Screener pe_ttm/pb/ps_ttm | ✅ HTTP 200，5000 条（经 `XueqiuProvider` `/hq` 预热） | **可作为补充链路**；`pe_ttm` 3588 条、`ps_ttm` 4996 条、`total_shares`/`float_shares` 全量；已修复 `ps` 字段名 bug（API 返回 `ps` 非 `ps_ttm`） |

### 4.3 字段映射

| field_key                  | source                              | hard_filter_ready | missing_behavior |
|----------------------------|-------------------------------------|-------------------|------------------|
| `daily_basic.pe_ttm`       | `stockdb` / `xueqiu_screener`       | `False`           | skip             |
| `daily_basic.pb`           | `stockdb` / `xueqiu_screener`       | `False`           | skip             |
| `daily_basic.ps_ttm`       | `xueqiu_screener` / `stockdb_mcp`（只补空） | `False`           | skip             |
| `daily_basic.total_shares` | `stockdb` / `xueqiu_screener`       | `False`           | skip             |
| `daily_basic.float_shares` | `stockdb` / `xueqiu_screener`       | `False`           | skip             |

### 4.4 降级行为

- StockDB 不可用或无数据：跳过本地补源，继续走雪球 Screener 补充链路。
- 雪球 Screener WAF 拦截（403/HTML）：标记为「待配置 Token」，跳过补充链路。
- 全失败：返回 `MISSING_DATA`，不伪造零值。
- 历史 `source=eastmoney_ulist` 的缓存行不再作为有效来源读取；若本轮获取到 StockDB 或雪球数据，会按有效返回字段覆盖旧字段并改写为
  `source=stockdb` 或 `source=xueqiu_screener`。

### 4.5 接入模块

- `app/db/models.py`：`DailyBasicSnapshot` 模型
- `app/services/data/akshare_security_master_provider.py`：`SecurityMasterProvider.get_daily_basic_batch` 方法（facade
  `provider.security_master.get_daily_basic_batch`）
- `app/services/data/stockdb_provider.py`：`StockDBProvider.get_share_info` / `batch_get_share_info`（优先 bridge `POST /stockdb/share-info/batch`）；`get_daily_bars` 仅原始口径（`actual_adjust=none`）；`get_minute_bars` 为 experimental/shadow
- `app/services/data/xueqiu_provider.py`：screener 字段扩展（pe_ttm/pb/ps_ttm）

---

## 五、数据源依赖拓扑

```
策略评估
├── 前置候选池筛选（模拟盘 / 盘中共享）
│   ├── A 股基础列表 ← GM Provider instrumentinfos → [fallback] Redis 静态缓存 → AkShare stock_info_a_code_name
│   ├── 候选源说明：模拟盘 `_get_execution_candidates` 统一走全 A 股主板筛选路线（沪深主板 + 非 ST + Phase A 流动性预筛）；2026-05-07 Phase B-5 配套整改已清理 `_load_hs300_candidates` / `_Hs300SelectionResolution` / `_build_hs300_selection_resolution` 等指数成分股候选源死代码，`default_candidate_source` 配置项与 `build_selection_filter_hash.candidate_source` 字段已删除，`_CANDIDATE_FINGERPRINT_VERSION` 同步从 v1 升级到 v2（再由 B-9 升级到 v3）
│   ├── 统一硬过滤 ← 沪深主板 sh_main / sz_main + 非 ST（严格排除创业板 / 科创板 / 北交所）
│   ├── 日线衍生字段 ← daily_bars（OHLCV / close / amount / turnover_rate）
│   │   ├── 主链路：AkShare/Sina → GM fallback
│   │   ├── StockDB enrichment：仅补 GM 日线缺失的 turnover_rate / amplitude / pct_change，不作为完整价格 fallback
│   │   └── 用于近 10 日成交额、近 10 日换手率、价格与市值派生
│   ├── 静态证券元数据 ← security_instruments
│   │   ├── listed_date → exclude_new_listing_days_lt（交易日历可用时执行硬过滤；单标的缺失则剔除）
│   │   └── total_shares / float_shares ← GM 股票列表 / AkShare 股票列表增强 / StockDB 本地补空 / 雪球 Screener 低频补空 / 单标的补空
│   ├── selection_filters / execution_prefilter
│   │   ├── base_coarse_count：主板 / 非 ST / 通用硬过滤后的基础池
│   │   ├── min_market_cap：daily_bars.close × security_instruments.total_shares 派生总市值；已覆盖标的硬过滤，未覆盖标的跳过市值比较
│   │   ├── selection_filters.min_turnover_rate：当前不在粗筛中硬过滤，会被字段契约降级跳过；换手门槛由 execution_prefilter 内置规则生效
│   │   └── execution_candidate_count：策略组近 10 日换手率 / 成交额预筛后的执行候选池；daily_bars 不可用时回退 selection_filters_only
│   ├── 全局基础池摘要 ← `strategy_group_service.py:_build_market_universe_base_snapshot`（API 即时计算，不落日级快照表）
│   └── strategy_group_candidate_snapshot ← `StrategyGroupCandidateSnapshot` / `paper_trading_candidates.py:CandidatePoolService.upsert_group_candidate_snapshot`（facade `svc.candidates.upsert_group_candidate_snapshot`）盘后预热写入 → 盘中模拟交易只读读取，并由 `_prune_runtime_candidates_for_overload` 按 `paper_trading_intraday_runtime_candidate_limit=600` 持仓优先截断运行池
│
├── 全部策略
│   └── 日线 OHLCV ← AkShare stock_zh_a_daily → [fallback] GM Provider → [enrichment] StockDB 仅补非价格字段
│
├── 盘中策略 (opening_auction_continuation, false_breakout_trap, ...)
│   └── 实时行情 ← bridge /quotes/snapshot → [补齐/回退] PyTDX → 新浪 HTTP → 腾讯 HTTP
│
├── 分钟策略 (hidden_accumulation, high_distribution_divergence, machine_oscillation_harvest)
│   ├── 盘中分钟线 ← GM Provider → [fallback] pytdx → BaoStock
│   └── 日级模拟分钟线 ← minute_bars 缓存表 → [fallback] GM Provider → BaoStock
│
├── announcement_event / regulatory_risk_suppression
│   ├── 公告 ← CnInfo API → [fallback] AkShare stock_notice_report
│   ├── THS 低频增强 ← stock_zyjs_ths / stock_ggcg_em / stock_gdfx_holding_change_em / stock_profit_forecast_em
│   └── LLM 评分 ← OpenAI 兼容 → [fallback] 关键词粗分
│
├── northbound_flow
│   ├── 北向总量 ← AkShare stock_hsgt_hist_em（provider 保留；当前 northbound_flow 因子不消费）
│   ├── 标的级今日净买入 ← AkShare stock_hsgt_hold_stock_em(market="北向", indicator="今日排行")（snapshot_date 长期滞后，provider 7 天 lag 阈值降级 MISSING_DATA，因子事实不可用）
│   └── 个股资金流向 Eastmoney fflow 已下线；不再作为辅助确认源（详见 `data-source-blocklist.md` §1.1）
│
├── money_flow_main（2026-07-30 恢复：StockDB 在线 MCP 镜像消费模式，见 §17）
│   ├── 盘后批任务 ← MCP get_money_flow（单代码串行、预算/熔断/宽窗重试）→ money_flow_daily 镜像表
│   └── 因子读取 ← money_flow_daily（只读镜像；data_asof_date lag>2 交易日 → MISSING_DATA）
│
├── dragon_tiger
│   └── 龙虎榜 ← AkShare stock_lhb_detail_em（qh 源可用；T-1 / 低频静态源，短熔断）
│       └── [并行比对] MCP get_billboard_list → billboard_daily 镜像（含营业部明细；达标后可反转主源）
│
├── sector_leader_diffusion
│   ├── 题材语义 ← THS concept map
│   ├── 行业映射 ← StockDB 板块镜像申万一级（type=sw_1） → [fallback] BaoStock query_stock_industry
│   └── 板块涨跌幅 ← 盘中 PyTDX / 新浪 / 腾讯预取缓存（不调用 bridge）；日级模拟盘仅 PyTDX 可用时计算
│
├── index_rebalance
│   ├── 策略输入 ← 公告事件链路中的 event_type=index_rebalance（当前缺少稳定调仓事件输入）
│   └── 指数成分 provider ← GM Provider → [fallback] AkShare index_stock_cons_csindex（仅当前快照；仅供后续指数级因子预留，不直接产生调仓事件，不被候选池消费）
│
└── 执行层
    └── 账户/持仓/下单/撤单/对账 ← gmtrade bridge HTTP API
```
