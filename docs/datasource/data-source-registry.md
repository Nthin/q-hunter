# 数据源全景登记表

更新时间：2026-04-26

> 本文档记录系统各维度数据的实际使用数据源链路（含降级路径）、缓存策略，以及当前受限或不可接入的数据路径。
>
> 数据源状态只以 **qh** 目标环境（`ssh qh`，容器 `q_hunter_app`）实测为准；历史其他环境或网络路径结论不作为接入依据。

---

## 一、各维度数据使用链路

### 1. 日线 OHLCV


| 项目     | 说明                                       |
| -------- | ------------------------------------------ |
| 主数据源 | AkShare`stock_zh_a_daily`（新浪源）        |
| Fallback | GM Provider（经 gmtrade bridge 获取日线）  |
| 缓存层级 | 内存 TTL → Redis 增量缓存 → API          |
| 代码入口 | `akshare_provider.py:get_daily_bars`       |
| 消费方   | 全部策略因子计算（技术指标、价量、动量等） |

### 2. 盘中实时行情


| 项目     | 说明                                                                                                 |
| -------- | ---------------------------------------------------------------------------------------------------- |
| 主数据源 | gmtrade bridge`/quotes/snapshot` + pytdx（bridge 优先，pytdx 补齐/回退）                             |
| Fallback | 新浪 HTTP → 腾讯 HTTP → 东财 HTTP；`prev_close` 走历史日线回退，`turnover_rate` 由 pytdx 流通股本自算 |
| 缓存层级 | pytdx`prefetch_snapshots` 批量预取 → 新浪/腾讯/东财按序补齐；bridge 侧带短熔断                          |
| 代码入口 | `realtime_market.py:get_snapshot`                                                                    |
| 消费方   | 盘中策略评估、板块统计涨跌幅计算                                                                     |
| 备注     | 东财`ulist.np/get` 近期 qh 容器 20/20 复测通过（HTTP 200、`rc=0`、`data.diff` 有效），但仅作为尾端 fallback，并配合冷却保护；`stock_zh_a_spot_em` 仍保留为不可用告警项 |

### 3. 5 分钟线


| 项目     | 说明                                                                           |
| -------- | ------------------------------------------------------------------------------ |
| 主数据源 | GM Provider（经 gmtrade bridge 获取分钟线）                                    |
| Fallback | pytdx（通达信 TCP 协议） → BaoStock`query_history_k_data_plus`                |
| 持久化   | TimescaleDB`minute_bars` hypertable                                            |
| 代码入口 | `realtime_market.py:get_minute_bars` / `baostock_provider.py:get_minute_bars`  |
| 消费方   | hidden_accumulation、high_distribution_divergence、machine_oscillation_harvest |

### 4. 北向资金（标的级）


| 项目     | 说明                                                                                                                                                                                            |
| -------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 主数据源 | AkShare`stock_hsgt_stock_statistics_em`                                                                                                                                                         |
| Fallback | 无                                                                                                                                                                                              |
| 缓存层级 | 内存 → 磁盘缓存（7 天 TTL）/ 盘中短 TTL / 30 分钟短熔断                                                                                                                                        |
| 代码入口 | `akshare_provider.py:get_northbound_stock_statistics`                                                                                                                                           |
| 消费方   | northbound_flow 策略、板块统计龙头评分                                                                                                                                                          |
| 备注     | qh 当前改用 AkShare 新签名`symbol="北向持股", start_date=YYYYMMDD, end_date=YYYYMMDD`，提取 `股票代码` 与 `持股市值变化-1日`；若近期返回空或异常，保持 `MISSING_DATA`，不得用旧排行参数伪造贡献 |

### 5. 北向资金（总量级）


| 项目     | 说明                                           |
| -------- | ---------------------------------------------- |
| 主数据源 | AkShare`stock_hsgt_hist_em(symbol="北向资金")` |
| Fallback | 无                                             |
| 缓存层级 | 内存 → Redis                                  |
| 代码入口 | `akshare_provider.py:get_northbound_flow`      |
| 消费方   | northbound_flow 策略                           |

### 6. 龙虎榜


| 项目     | 说明                                                                                |
| -------- | ----------------------------------------------------------------------------------- |
| 主数据源 | AkShare`stock_lhb_detail_em` → 标准化处理                                          |
| Fallback | 无                                                                                  |
| 缓存层级 | 内存 → 磁盘缓存（7 天 TTL）/ 盘中按 trade_date 缓存（T-1 静态数据）/ 30 分钟短熔断 |
| 代码入口 | `akshare_provider.py:get_dragon_tiger_standardized`                                 |
| 消费方   | dragon_tiger 策略、板块统计龙头评分                                                 |
| 备注     | qh 容器调用 `ak.stock_lhb_detail_em(start_date="20260424", end_date="20260424")` 返回 85 行，源可用；但近期策略快照 100/100 `not_triggered` 表示目标标的未贡献或消费链路 / 样本未命中，不等同数据源不可用；仍不建议进入高频热路径，原因是 T-1 / 低频静态源且缺少稳定事实表与覆盖统计 |

### 7. 公告事件


| 项目     | 说明                                                                                                                                                                       |
| -------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 主数据源 | 巨潮 CnInfo API（`cninfo_provider.py:query_announcements`）                                                                                                                |
| Fallback | AkShare`stock_notice_report`                                                                                                                                               |
| 缓存层级 | 内存 TTL 缓存 / 盘中按 trade_date 缓存                                                                                                                                     |
| 代码入口 | `event_provider.py:fetch_market_events`                                                                                                                                    |
| 消费方   | announcement_event、regulatory_risk_suppression                                                                                                                            |
| 备注     | qh 实测 GET 方式旧参数和新参数均不可靠 / 500，不作为可用结论；代码使用 POST。POST 全市场 `column=szse` / `sse` + `seDate` 可返回公告，示例 2026-04-20~2026-04-26 单页 5 条、总量 59847；POST 单标的仅 `stock=600519` 返回 0，`stock=600519,gssh0600519` 可返回 2 条，说明单标的需要 orgId 组合或先查全市场 / 证券映射；新参数 `column=szse_main;sse` + `securitiesCode/startDate/endDate` POST 返回 HTTP 500，不接入 |

### 8. 事件 LLM 评分


| 项目     | 说明                                                   |
| -------- | ------------------------------------------------------ |
| 主数据源 | OpenAI 兼容协议 LLM（`llm_scorer.py`，配置项 `LLM_*`） |
| Fallback | 关键词粗分（无 LLM 时降级）                            |
| 持久化   | `event_score_snapshots` 表冻结（同一事件不重复评分）   |
| 代码入口 | `event_provider.py:score_events`                       |
| 消费方   | announcement_event、regulatory_risk_suppression        |

### 8.1 标的级 THS 低频事件增强


| 项目     | 说明                                                                                                                                                                                    |
| -------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 主数据源 | AkShare THS / Eastmoney 低频接口：`stock_zyjs_ths`、`stock_ggcg_em`、`stock_gdfx_holding_change_em`、`stock_profit_forecast_em`                                                         |
| Fallback | 无；不可用时跳过该低频增强，不影响公告主链                                                                                                                                              |
| 缓存层级 | 内存 TTL；主营业务按日级缓存，高管/股东/盈利预测按 4 小时缓存                                                                                                                           |
| 代码入口 | `akshare_provider.py:get_stock_business_info/get_management_change/get_shareholder_change/get_profit_forecast` → `event_provider.py:fetch_events/build_symbol_event_view/score_events` |
| 消费方   | `announcement_event`、`regulatory_risk_suppression`，以及 backtest / paper / intraday 共享的 symbol 事件视图                                                                            |
| 备注     | 属低频增强源；主营业务进入评分文本，股东/高管/盈利预测转成 symbol 级`RawEventItem` 后参与增量评分；**全球资讯未接入本轮主链**                                                           |

### 9. 行业板块映射


| 项目     | 说明                                                                                                     |
| -------- | -------------------------------------------------------------------------------------------------------- |
| 主数据源 | BaoStock`query_stock_industry`（证监会行业分类）                                                         |
| Fallback | 无                                                                                                       |
| 缓存层级 | 内存 → Redis（24 小时 TTL）                                                                             |
| 代码入口 | `akshare_provider.py:get_industry_board_map` → `_get_industry_board_map_baostock`                       |
| 消费方   | sector_leader_diffusion 策略                                                                             |
| 备注     | 东财`stock_board_industry_name_em` / `stock_board_industry_cons_em` 已从代码移除，历史原因见第二、三部分 |

### 9.1 THS 概念板块映射与语义增强


| 项目     | 说明                                                                                                                                                                 |
| -------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 主数据源 | AkShare`stock_board_concept_name_ths` + `stock_board_concept_cons_ths`                                                                                               |
| Fallback | BaoStock 行业映射继续作为`sector_data` 兜底来源                                                                                                                      |
| 缓存层级 | 进程内缓存 + 磁盘静态缓存（12 小时 TTL）；构建期带时间预算与连续失败阈值                                                                                             |
| 代码入口 | `akshare_provider.py:get_ths_sector_map/get_ths_sectors_by_symbol` → `strategy_runtime.py:resolve_symbol_sector_data`                                               |
| 消费方   | `paper_trading_service.py`、`paper_trading_intraday.py`、`backtest_service.py` 的 `sector_data` 构建；`sector_leader_diffusion`、`leader_strength`、`sector_breadth` |
| 备注     | THS 优先用于更细粒度题材语义；若 THS 映射缺失或无统计结果，自动回退 BaoStock 行业分类                                                                                |

### 10. 板块涨跌幅统计


| 项目     | 说明                                                                             |
| -------- | -------------------------------------------------------------------------------- |
| 盘中路径 | bridge 快照 + pytdx 快照 →`_build_realtime_returns_from_gateway` 计算涨跌幅     |
| 日线路径 | pytdx`batch_get_quote_snapshots` 批量获取 `last_price` / `prev_close` 计算涨跌幅 |
| 缓存层级 | 盘中 15 分钟 TTL / 日线无持久化                                                  |
| 代码入口 | `paper_trading_service.py:_compute_sector_stats_simple`                          |
| 消费方   | sector_leader_diffusion 策略                                                     |

### 11. A 股列表（候选池粗筛）


| 项目     | 说明                                                                                                                                                                                                                                                                                        |
| -------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 主数据源 | AkShare`stock_info_a_code_name`（非东财 `clist/get`，正常可用）                                                                                                                                                                                                                             |
| Fallback | 无                                                                                                                                                                                                                                                                                          |
| 缓存层级 | 内存 → Redis（24 小时 TTL）                                                                                                                                                                                                                                                                |
| 代码入口 | `akshare_provider.py:get_stock_list`                                                                                                                                                                                                                                                        |
| 消费方   | 回测 / 模拟交易候选池粗筛                                                                                                                                                                                                                                                                   |
| 备注     | `stock_zh_a_spot_em` 已不再作为降级路径接入；股票列表结果会继续回填 `security_instruments`，但主列表源并不稳定携带完整股本字段；`total_shares` / `float_shares` 当前已通过雪球 screener 低频补空显著改善，仍需按覆盖率、新鲜度和异常率判断是否可作为硬过滤输入 |

#### 11.1 `security_instruments` 静态证券元数据现状

- 设计目标：承接股票列表链路回填的 `listed_date`、`total_shares`、`float_shares` 等静态字段，供
  `exclude_new_listing_days_lt` 与 `min_market_cap` 等 selection filters 使用。
- 线上现状：截至 2026-04-26 核查，qh 当前 `security_instruments` 中 6 位股票代码 5511 条，`total_shares` 与
  `float_shares` 覆盖各 4920 条。此前“股本字段几乎为空”的状态已通过低频补空显著改善，但仍不是无需治理的完成态。
- 雪球 screener 实测：在 qh 服务器先访问 `/hq` 预热后，调用
  `v5/stock/screener/quote/list.json?page=<n>&size=90&order=asc&order_by=symbol&market=CN&type=sh_sz`，56 页返回
  5000 行，完整覆盖激进型主策略组 2026-04-24 的 1584 个 execution candidate；`total_shares` / `float_shares`
  校验为 1584/1584 有效。已部署并执行一次低频补空预热：`pages=56`、`fetched_rows=5000`、有效记录 5000、
  `updated_total_shares=4919`、`updated_float_shares=4919`、`errors=0`。
- 数据源角色：雪球 screener 可作为 `total_shares` / `float_shares` 的低频批量辅源；quote detail 可作为单标的兜底或校验源。
  不应把雪球描述为静态元数据主源，也不应让它成为盘中实时依赖。雪球没有 `free_share` / `free_shares`，不得描述为可提供自由流通股本；
  `float_market_capital` 只适合用于校验，不作为静态元数据落库。
- 影响：`selection_filters.min_market_cap` 已具备更好的总股本覆盖，可支持按 `daily_bars.close × total_shares` 派生总市值；但严格
  hard ready 仍取决于覆盖率、新鲜度、异常率和缺失处理策略是否达标。当前更准确的状态是 soft ready / 低频补空增强，不应声称已形成完全硬过滤闭环。
- 结论：当前应将 `security_instruments` 视为“表结构、回填链路与股本低频补空已可用，但仍需数据质量治理后才能承诺硬过滤闭环”。

### 12. 交易日历


| 项目     | 说明                                                                           |
| -------- | ------------------------------------------------------------------------------ |
| 主数据源 | GM Provider（优先）                                                            |
| Fallback | AkShare`tool_trade_date_hist_sina` → 跳过周末的工作日估算（不处理法定节假日） |
| 缓存层级 | 内存按年缓存（当日刷新）                                                       |
| 代码入口 | `akshare_provider.py:get_trade_calendar`                                       |
| 消费方   | 调度器交易日判断、回补缺失交易日、盘中 T-1 日期推算                            |

### 13. 指数成分变动


| 项目     | 说明                                                                                                                                                                        |
| -------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 主数据源 | AkShare`index_stock_cons_csindex`                                                                                                                                           |
| Fallback | 无                                                                                                                                                                          |
| 缓存层级 | 内存 → Redis                                                                                                                                                               |
| 代码入口 | `akshare_provider.py:get_index_constituents_change`                                                                                                                         |
| 消费方   | index_rebalance 策略                                                                                                                                                        |
| 备注     | qh 实测仅能得到当前成分快照（如`000300` 返回 2026-04-24 成分 300 行），不提供历史调入/调出事件；当前策略只消费 `event_type=index_rebalance` 事件，因此近期香港仍近乎 0 贡献 |

### 14. 掘金账户 / 持仓 / 订单执行


| 项目     | 说明                                                                                    |
| -------- | --------------------------------------------------------------------------------------- |
| 主数据源 | gmtrade bridge HTTP API（独立部署的 bridge 服务）                                       |
| Fallback | 本地`PaperPosition` / `PaperTrade` 投影（bridge 不可用时只用于保护性退化）              |
| 缓存层级 | 无缓存，实时查询                                                                        |
| 代码入口 | `bridge_adapter.py:get_account_snapshot` / `place_order` / `cancel_order` / `get_order` |
| 消费方   | 持仓同步、资金管理、下单执行、真实撤单、订单对账                                        |

### 15. 个股资金流向（日频辅助因子）


| 项目     | 说明                                                                                             |
| -------- | ------------------------------------------------------------------------------------------------ |
| 主数据源 | Eastmoney 非官方`qt/stock/fflow/daykline/get`（qh 验真通过，`rc=0`，可返回 15 字段日频 kline） |
| Fallback | 无；`qt/stock/fflow/kline/get` 仍仅保留为旧链路兼容，不作为本 PRD 的主结论                      |
| 缓存层级 | 内存 60 秒 TTL + 独立 15 分钟短熔断                                                            |
| 代码入口 | `akshare_provider.py:get_stock_money_flow_daily` / `get_stock_money_flow`                      |
| 消费方   | `money_flow_main` 因子与资金流辅助观察；供 live/paper 运行模式按需加载                           |
| 备注     | 该维度仅作为辅助/软信号，不进入 selection_filters 硬过滤；缺失时必须返回 `MISSING_DATA` 或 `ERROR`，不得伪造 |

### 15.1 概念资金流向（辅助信号）

| 项目     | 说明                                                                                 |
| -------- | ------------------------------------------------------------------------------------ |
| 主数据源 | Eastmoney `82.push2.eastmoney.com/api/qt/clist/get`，qh 验真通过，`rc=0`，可取概念资金 |
| 缓存层级 | 内存 60 秒 TTL + 独立 15 分钟短熔断                                               |
| 代码入口 | `akshare_provider.py:get_concept_money_flow`                                         |
| 消费方   | 概念轮动、题材热度观察                                                               |
| 备注     | 仅辅助/软信号，不进入硬过滤；字段裁剪为主力/大单/中单/小单净流入与占比                |

### 15.2 市场宽度（辅助信号）

| 项目     | 说明                                                                                 |
| -------- | ------------------------------------------------------------------------------------ |
| 主数据源 | Eastmoney `82.push2.eastmoney.com/api/qt/clist/get`，qh 验真通过，支持沪深 A + 北交所分页拉全 |
| 缓存层级 | 内存 60 秒 TTL + 独立 5 分钟短熔断                                                |
| 代码入口 | `akshare_provider.py:get_market_breadth`                                             |
| 消费方   | 市场情绪、广度观察                                                                   |
| 备注     | 仅辅助/软信号，不进入硬过滤；统计涨跌家数、涨跌停家数与总数                          |

### 15.3 业绩预告（辅助信号）

| 项目     | 说明                                                                                 |
| -------- | ------------------------------------------------------------------------------------ |
| 主数据源 | Eastmoney `datacenter-web` `RPT_PUBLIC_OP_NEWPREDICT`，qh 验真通过                   |
| 缓存层级 | 内存 4 小时 TTL                                                                      |
| 代码入口 | `akshare_provider.py:get_performance_forecast`                                       |
| 消费方   | 业绩预期观察                                                                         |
| 备注     | 仅辅助/软信号，不进入硬过滤；字段裁剪为 `PREDICT_FINANCE` / `PREDICT_AMT_*` / `NOTICE_DATE` |

### 15.4 财报预约（辅助信号）

| 项目     | 说明                                                                                 |
| -------- | ------------------------------------------------------------------------------------ |
| 主数据源 | Eastmoney `datacenter-web` `RPT_PUBLIC_BS_APPOIN`，qh 验真通过                       |
| 缓存层级 | 内存 4 小时 TTL                                                                      |
| 代码入口 | `akshare_provider.py:get_report_appointment`                                         |
| 消费方   | 财报披露节奏观察                                                                     |
| 备注     | 仅辅助/软信号，不进入硬过滤；**禁止使用 `UPDATE_DATE`**，只保留 `FIRST_APPOINT_DATE`、`ACTUAL_PUBLISH_DATE`、`IS_PUBLISH` |

### 15.5 新浪 WebSocket 实时行情推送（已评估不接入）

| 项目     | 说明                                                                                                                                                     |
| -------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 数据源   | 新浪 WebSocket `wss://hq.sinajs.cn/wskt?list=...`                                                                                                        |
| 端点 / Header | `Origin=https://finance.sina.com.cn`，`User-Agent=Mozilla/5.0`，订阅列表按 `sh600000,sz000001` 形式拼接                                            |
| 字段口径 | 与新浪 HTTP Level1 行情同源同口径，仅覆盖最新价、买一卖一、成交量、成交额、`quote_ts` 等实时快照字段；不提供新增因子或缺失字段补齐能力             |
| 当前状态 | 已评估但不接入；不作为主链路、不作为 fallback、不做并联观测或长跑稳定性跟踪                                                                           |
| 代码入口 | 无；不保留 provider、观测脚本或 WebSocket 客户端依赖                                                                                                  |
| 消费方   | 无                                                                                                                                                       |
| 备注     | 保留本节仅用于防止后续重复误接入；不新增 `FIELD_DATA_CONTRACTS`，不引入 Rust / CSV 落盘 / ClickHouse，后续数据源增强计划不再包含新浪 WebSocket |

---

## 二、运行期隐形缺失 / 近零贡献清单

> 本节记录“名义启用但近期实际近乎无贡献”的数据链路。`missing_data` 不进入分母，`not_triggered` 又可能掩盖空源，在 `triggered_relative` 口径下容易高估策略组数据覆盖质量。
>
> 样本口径：qh 环境（`ssh qh`，容器 `q_hunter_app`）本次核查样本，session 1 / 2 共 144 条，重点统计 session 2 最近决策快照，窗口 2026-04-10 至 2026-04-24。


| 维度 / 因子                       | 近期表现                                                                     | 主要原因                                                   | 影响                                                      |
| --------------------------------- | ---------------------------------------------------------------------------- | ---------------------------------------------------------- | --------------------------------------------------------- |
| 公告事件`announcement_event`      | 100/100`missing_data`                                                        | 无事件评分数据；事件 provider 返回空或仍是 T3 骨架占位     | 公告源本身 qh 可用，但事件抽取/评分链路未形成有效策略输入 |
| 北向资金`northbound_flow`         | 100/100`missing_data`                                                        | 标的级 northbound 数据未加载；旧 AkShare 排行参数返回 0 行 | 北向因子缺席，策略组覆盖率被`missing_data` 分母规则美化   |
| 指数调仓`index_rebalance_score`   | 100/100`not_triggered` 且 0 分                                               | 当前只有指数成分快照，没有稳定调仓事件输入                 | `not_triggered` 会把空源表现成“未触发”而不是“缺数据”  |
| 板块扩散`sector_leader_diffusion` | 36 次`missing_data`“无板块归属数据”，64 次 `not_triggered`；非零贡献为 0   | 板块归属/题材语义覆盖不足或未命中                          | 板块相关策略近零贡献，需要按覆盖率治理                    |
| 龙虎榜`dragon_tiger`              | 100/100`not_triggered`，样本强度 0                                           | 空源或未上榜都被 0 分表达                                  | 覆盖不足被`not_triggered` 掩盖                            |
| 分钟线尾盘量比                    | 有贡献，但 5 次`missing_data`“minute_bars 为 None”                         | 分钟线局部缺口                                             | 影响尾盘量价类因子的稳定性                                |
| 换手率 / 隐蔽吸筹                 | 局部缺失，隐蔽吸筹 4 次`missing_data`，但也有触发                            | 快照或股本字段局部缺失                                     | 需持续监控缺失比例和异常率                                |
| 市值筛选                          | 候选评估曾出现`derived_count=0`、`missing_count≈3048`；当前股本低频补空改善 | 总股本 / 流通股本曾长期缺失，现仍需质量治理                | 不能仅因低频补空成功就承诺硬过滤闭环                      |

---

## 三、qh 数据源验证清单

以下结论均来自 qh 目标验证环境。若旧文档或旧排查结论与本节冲突，以本节为准。

### 当前主链路收口记录


| 收口数据源                                                             | 底层接口           | 当前采用路径                                     | 收口时间                | 影响范围                                                           |
| ---------------------------------------------------------------------- | ------------------ | ------------------------------------------------ | ----------------------- | ------------------------------------------------------------------ |
| AkShare`stock_board_industry_name_em` + `stock_board_industry_cons_em` | 东财`clist/get`    | BaoStock`query_stock_industry`（证监会行业分类） | 2026-04-10              | `get_industry_board_map` → sector_leader_diffusion 策略           |
| AkShare`stock_zh_a_spot_em`（日线板块统计 / 实时行情补字段）           | 东财`clist/get`    | bridge`/quotes/snapshot` + pytdx 批量/单标的快照 | 2026-04-10 ~ 2026-04-14 | 实时快照链路、`_compute_sector_stats_simple`、`prefetch_snapshots` |
| Eastmoney`ulist.np/get` 批量行情                                       | 东财`ulist.np/get` | bridge`/quotes/snapshot` + pytdx + 新浪/腾讯/东财尾端补齐 | 2026-04-14              | `prefetch_snapshots()` / `get_snapshot()` 预取与单票补缺链路       |

### qh 验证说明

**行业板块映射 → BaoStock 证监会行业分类**

- 东财版本按东方财富自定义行业分类（约 100+ 行业），BaoStock 版本按证监会行业分类标准（84 个行业）
- 分类粒度略有差异，但 `symbol → industry` 双向映射的数据结构完全一致
- BaoStock 数据每日更新，通过 `bs.query_stock_industry()` 获取
- qh 当前 `stock_board_industry_name_em` 与 `stock_board_industry_cons_em` 返回 `RemoteDisconnected`，东财行业板块路径已从代码中移除并收口到 BaoStock

**实时快照 / 板块涨跌幅统计 → bridge + pytdx + HTTP 尾端补齐**

- 原方案曾调用 `ak.stock_zh_a_spot_em()` 获取全量 A 股实时行情；qh 当前该路径 `RemoteDisconnected`，已从实时链路移除
- 现方案以 bridge `/quotes/snapshot` 为主，PyTDX 为第一层补齐/回退；仍缺 `last_price` 时按新浪 HTTP → 腾讯 HTTP → 东财 `ulist.np/get` 尾端补齐
- 东财 `ulist.np/get` 曾出现间歇性断连，2026-04-27 qh 容器复测 20/20 成功；当前仅放在尾端 fallback，并由 HTTP provider 冷却保护
- `prev_close` 走历史日线回退，涨跌停价自算，`turnover_rate` 走 pytdx 流通股本自算
- PyTDX 走通达信 TCP 协议；新浪 / 腾讯 / 东财 HTTP 只承担实时快照尾端补齐，不作为 A 股列表或行业映射来源

**Tushare 临时 Token 实测 → Token 已可用但关键接口权限不足**

- qh 容器临时 Token 已验证有效，不再沿用“容器无 Token”的旧结论。
- 已验证可用接口：`stock_basic` 返回 `code=0`、5510 行，可作为基础证券列表、上市日期、市场分类等静态元数据候选；`daily` 对样例 `600519.SH` 在 2026-04-20~2026-04-24 返回 `code=0`、5 行，可作为低频日线补源候选，但当前系统已有日线主链，接入前必须比较字段口径、复权处理、成交额单位和限频；`stock_company` 返回 `code=0`、SSE 2454 行，可作为公司静态信息候选，但不解决市值 / 流通股本；`index_basic` 返回 `code=0`、SSE 594 行，可作为指数静态目录候选。
- 权限不足接口：`daily_basic`、`stk_premarket`、`trade_cal`、`index_weight`、`moneyflow` 均返回 `code=40203`。因此 Tushare 当前不能用于 `total_share` / `float_share` / `total_mv` / `circ_mv` / `turnover_rate`、盘前字段、交易日历、指数权重 / 调仓或主力资金，不能把这些接口接回生产主链。

---

## 四、当前不可用 / 受限的数据路径


| 路径                                                                                   | 状态                 | 影响评估                                                                                                                                   |
| -------------------------------------------------------------------------------------- | -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| AkShare`stock_zh_a_spot_em`                                                            | qh `RemoteDisconnected` | 已从实时快照与 A 股列表降级路径移除                                                                                                        |
| Eastmoney`ulist.np/get` 批量行情                                                       | qh 2026-04-27 复测 20/20 成功，HTTP 200、`rc=0`、`data.diff=2`、`f12/f2` 非空 | 已重新接回实时快照链路尾端 fallback，用于桥接 / PyTDX / 新浪 / 腾讯 仍缺 `last_price` 时补齐，并配合冷却保护 |
| AkShare`stock_board_industry_name_em` / `stock_board_industry_cons_em`                 | qh `RemoteDisconnected` | 已从行业映射路径移除，统一收口到 BaoStock                                                                                                  |
| AkShare`stock_hsgt_stock_statistics_em`                                                | qh 近期不可作为稳定标的级源 | 返回空、TypeError 或仅历史日期可拉取时保持 `MISSING_DATA`，不放入高频主链路                                                       |
| AkShare`stock_hsgt_stock_statistics_em` 旧参数 `北向资金增持排行` / `北向资金减持排行` | qh 实测 0 行         | 不再作为标的级北向主链路；当前主链改用`北向持股` + 日期参数                                                                                |
| AkShare`stock_hsgt_stock_statistics_em(symbol="北向持股")` 近期                        | qh 近期 TypeError    | 2024-08-16 可返回 2767 行；2026-04-23~2026-04-24、2026-03-31 报`'NoneType' object is not subscriptable`，返回异常时必须保持 `MISSING_DATA` |
| Eastmoney`datacenter-web` / `RPT_MUTUAL_STOCK_NORTHSTA`                                | qh 可请求但样本陈旧  | `columns=ALL` 成功，字段含 `SECURITY_CODE`、`TRADE_DATE`、`HOLD_MARKET_CAP` 等，但最新样本停在 2024-08-16，不得直接进入盘中决策            |
| Eastmoney`datacenter-web` / `RPT_MUTUAL_HOLDSTOCKNORTH_STA`                            | qh 可请求但低频      | 样本日期 2026-03-31，字段含`HOLD_SHARES`、`HOLD_MARKET_CAP`、`HOLD_MARKETCAP_CHG1/5/10`；只能作为低频月度/季度持股辅源                     |
| 巨潮新参数`column=szse_main;sse` + `securitiesCode/startDate/endDate`                  | qh HTTP 500          | 不接入；继续使用 qh 已验证可用的旧参数`column=szse` / `sse` + `stock` + `seDate`                                                           |
| HKEX 猜测页面                                                                          | qh 返回 HTML 页面    | 不是可直接消费 CSV/API，不作为北向替代源                                                                                                   |
| 中证`query-index-item`                                                                 | qh HTTP 200 但业务 `code=500`、`success=false` | 不作为指数调仓替代源                                                                                                      |
| AkShare`index_stock_cons_csindex`                                                      | qh 可用但仅快照      | 能取当前成分，不能产生历史调入/调出事件；后续需单独设计快照 diff 或公告解析                                                                |
| AkShare`stock_lhb_detail_em(20260424)`                                                 | qh 可用 85 行        | 源可用但属 T-1 / 低频静态源，且缺少稳定事实表 / 覆盖统计；不建议放入高频热路径                                                             |
| Eastmoney`FundMNewApi/FundMNFInfo`                                                     | qh HTTP 200 但 `ErrCode=61136`、`Success=false` | 当前未接入系统，后续也不应作为生产链路候选                                                                                  |
| Tushare`daily_basic` / `stk_premarket` / `trade_cal` / `index_weight` / `moneyflow`     | Token 已可用但关键接口权限不足，均返回 `code=40203` | 不能用于股本、市值、换手率、盘前字段、交易日历、指数权重 / 调仓或主力资金，不能接回生产主链                                  |

### 已验证在 qh 不可用或不建议接入的数据源（保留告警清单）

> 本段用于记录“已经在 qh 目标环境验证失败 / 受限”的源，避免后续重构或加新因子时再次误接入。

- `stock_zh_a_spot_em`：qh `RemoteDisconnected`，已移除
- `ulist.np/get`：qh 2026-04-27 复测 20/20 成功，HTTP 200、`rc=0`、`data.diff` 有效；已重新接回实时快照尾端 fallback，并配合冷却保护
- `stock_board_industry_name_em` / `stock_board_industry_cons_em`：qh `RemoteDisconnected`，已移除
- `stock_hsgt_stock_statistics_em`：qh 近期不可作为稳定标的级源，仅保留短熔断兜底
- `stock_hsgt_stock_statistics_em` 旧排行参数：qh 返回 0 行，不再作为主链路
- `stock_hsgt_stock_statistics_em(symbol="北向持股")`：qh 历史日 2024-08-16 可用，近期抛 TypeError；只按精确日期返回使用，异常保持缺失
- Eastmoney `RPT_MUTUAL_STOCK_NORTHSTA`：qh 可请求但最新停在 2024-08-16，只能历史验证，不能作为近期盘中源
- Eastmoney `RPT_MUTUAL_HOLDSTOCKNORTH_STA`：qh 可请求但为低频持股辅源，不是日频净流入主源
- 巨潮新参数 `column=szse_main;sse` + `securitiesCode/startDate/endDate`：qh 返回 HTTP 500，不接入；旧参数路径可用
- HKEX 猜测页面：返回 HTML，不是可直接消费 CSV/API，不接入
- 中证 `query-index-item`：HTTP 200 但业务 `code=500`、`success=false`，不接入
- AkShare `index_stock_cons_csindex`：仅当前成分快照，不能直接供 `index_rebalance_score` 生成事件
- `stock_lhb_detail_em`：龙虎榜，qh 2026-04-24 可返回 85 行；不建议进高频热路径，原因是 T-1 / 低频静态源且缺少稳定事实表 / 覆盖统计
- `FundMNewApi/FundMNFInfo`：基金详情接口，qh HTTP 200 但业务失败，不建议接入生产链路
- Tushare：qh 临时 Token 已验证有效；`stock_basic`（5510 行）、`daily`（`600519.SH` 样例 5 行）、`stock_company`（SSE 2454 行）、`index_basic`（SSE 594 行）可作为低频静态 / 日线补源候选，但 `daily_basic`、`stk_premarket`、`trade_cal`、`index_weight`、`moneyflow` 均返回 `code=40203`，不可作为当前生产主链来源

---

## P1-1：daily_basic 估值补源（2026-04-28 登记）

### 数据来源

| 来源 | 接口 | 字段 | 优先级 | 缓存策略 |
|------|------|------|--------|----------|
| 东财实时 ulist | `https://82.push2.eastmoney.com/api/qt/ulist.np/get` | `f9`(PE 动态) / `f23`(PB) | 主链路 | 当日内存，写 `daily_basic_snapshots` |
| 雪球 Screener | `https://stock.xueqiu.com/v5/stock/screener/quote/list.json` | `pe_ttm` / `pb` / `ps_ttm` / `total_shares` / `float_shares` | 低频补充 | 写 `daily_basic_snapshots` |

### qh 验真结论（2026-04-28 18:42 实测）

| 接口 | qh 实测状态 | 结论 |
|------|------------|------|
| 东财 ulist f9/f23（PE/PB） | ⚠️ 盘后时段 `RemoteDisconnected`（服务器主动关闭连接） | **盘中可用，盘后不可达**；P0 阶段已验证 ulist 盘中 20/20 成功；f9/f23 待下次盘中时段补测非空数值 |
| 雪球 Screener pe_ttm/pb/ps_ttm | ✅ HTTP 200，5000 条（经 `XueqiuProvider` `/hq` 预热） | **完整可用**；`pe_ttm` 3588 条、`ps_ttm` 4996 条、`total_shares`/`float_shares` 全量；已修复 `ps` 字段名 bug（API 返回 `ps` 非 `ps_ttm`） |

### 字段映射

| field_key | source | hard_filter_ready | missing_behavior |
|-----------|--------|-------------------|-----------------|
| `daily_basic.pe_ttm` | `eastmoney_ulist(f9) / xueqiu_screener` | `False` | skip |
| `daily_basic.pb` | `eastmoney_ulist(f23) / xueqiu_screener` | `False` | skip |
| `daily_basic.ps_ttm` | `xueqiu_screener` | `False` | skip |
| `daily_basic.total_shares` | `xueqiu_screener / baostock` | `False` | skip |
| `daily_basic.float_shares` | `xueqiu_screener / baostock` | `False` | skip |

### 降级行为

- 东财 ulist f9/f23 为 `-` 或 null：跳过该字段，不写缓存。
- 雪球 Screener WAF 拦截（403/HTML）：标记为「待配置 Token」，跳过补充链路。
- 全失败：返回 `MISSING_DATA`，不伪造零值。

### 接入模块

- `app/db/models.py`：`DailyBasicSnapshot` 模型
- `app/services/data/eastmoney_realtime_provider.py`：f9/f23 字段提取
- `app/services/data/akshare_provider.py`：`get_daily_basic_batch` 方法
- `app/services/data/xueqiu_provider.py`：screener 字段扩展（pe_ttm/pb/ps_ttm）

---

## P1-2：新闻事件覆盖采集（2026-04-28 登记）

**第一阶段仅作软信号，不进硬过滤链路（hard_filter_ready=False）。**

### 数据来源

| 来源 | 接口 | 内容 | 用于方法 | 优先级 |
|------|------|------|----------|--------|
| AkShare `stock_news_em` | AkShare 内部 EM 封装 | 个股新闻 | `fetch_stock_news` | 主链路 |
| 新浪财经滚动新闻 | `https://feed.mix.sina.com.cn/api/roll/get?pagetype=6&lid=2515` | 财经滚动新闻 | `fetch_stock_news` / `fetch_market_news` | fallback |
| 东财快讯 | `https://np-cmsout.eastmoney.com/api/emarticle/getarticlelist` | 财经快讯 | `fetch_market_news` | 主链路 |

### qh 验真结论（2026-04-28 18:42 实测）

| 接口 | qh 实测状态 | 结论 |
|------|------------|------|
| AkShare `stock_news_em` | ❌ `ArrowInvalid: invalid escape sequence \u`（pyarrow 兼容问题） | **当前不可用**；`fetch_stock_news` 主链路自动 fallback 新浪财经 |
| 新浪滚动新闻 | ✅ HTTP 200，非盘中 `data` 为空数组 | **接口可达，协议正常**；非交易时段无数据属预期；盘中有效 |
| 东财快讯 `np-cmsout` | ❌ HTTP 200 返回 HTML（WAF 拦截） | **不可用**；`fetch_market_news` 直接走新浪 fallback |

### 字段映射

| field_key | source | hard_filter_ready | missing_behavior |
|-----------|--------|-------------------|-----------------|
| `news_coverage.stock_news_count` | `news_provider` | `False` | skip，不阻断事件评分 |
| `news_coverage.market_news_count` | `news_provider` | `False` | skip，不阻断事件评分 |

### 配置开关

- `ENABLE_NEWS_COVERAGE=false`（默认关闭），在 `.env` 中设置 `ENABLE_NEWS_COVERAGE=true` 可开启。
- 开启后，`EventDataProvider.fetch_events` 末尾会追加 `NewsProvider.fetch_stock_news` 结果。

### 降级行为

- AkShare 失败：自动 fallback 新浪财经。
- 新浪也失败：返回 `MISSING_DATA`，不阻断公告事件流水线。
- 缓存 TTL：盘中 ≤ 15 分钟；全量失败 60 秒后重试。

### 接入模块

- `app/services/data/news_provider.py`：`NewsProvider` 类
- `app/services/data/event_provider.py`：`_get_news_provider` + `fetch_events` 末尾追加逻辑
- `app/core/config.py`：`enable_news_coverage: bool = False`

---

## 五、数据源依赖拓扑

```
策略评估
├── 全部策略
│   └── 日线 OHLCV ← AkShare stock_zh_a_daily → [fallback] GM Provider
│
├── 盘中策略 (opening_auction_continuation, false_breakout_trap, ...)
│   └── 实时行情 ← bridge /quotes/snapshot → [补齐/回退] PyTDX → 新浪 HTTP → 腾讯 HTTP → 东财 HTTP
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
│   ├── 标的级持股变化 ← AkShare stock_hsgt_stock_statistics_em(symbol="北向持股")（近交易日可能缺失）
│   └── [可选辅助确认] 个股资金流向 ← Eastmoney qt/stock/fflow/kline/get（仅 live/paper）
│
├── dragon_tiger
│   └── 龙虎榜 ← AkShare stock_lhb_detail_em（qh 源可用；T-1 / 低频静态源，短熔断）
│
├── sector_leader_diffusion
│   ├── 题材语义 ← THS concept map
│   ├── [fallback] 行业映射 ← BaoStock query_stock_industry
│   └── 板块涨跌幅 ← bridge /quotes/snapshot + PyTDX + 新浪 / 腾讯 / 东财尾端补齐
│
├── index_rebalance
│   └── 指数成分 ← AkShare index_stock_cons_csindex（仅当前快照，不能直接产生调仓事件）
│
└── 执行层
    └── 账户/持仓/下单/撤单/对账 ← gmtrade bridge HTTP API
```
