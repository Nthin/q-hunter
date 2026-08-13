# 数据源黑名单 / 不接入决策登记

更新时间：2026-08-13（保留历史下线裁决，并追加 Eastmoney host 级白名单与当前替代链）

> 本文档只记录**已在 qh 目标验证环境实测失败、不稳定、或明确不接入生产主链**的数据路径，含：下线公告、qh 验真失败日志、不接入决策、替代源说明。
>
> 权威视图仍以 `data-source-registry.md` 为准：当前可用主链、缓存策略、代码入口只在 registry 中登记。本文件只承载"黑名单 /
> 历史决策"语义，避免 registry 被验真失败清单淹没导致新手难读（对应差距报告 §3.12）。
>
> 数据源状态只以 **qh** 目标环境（`ssh qh`，容器 `q_hunter_app`）实测为准；历史其他环境或网络路径结论不作为接入依据。任何想恢复本文件中已下线源的
> PR，都必须先在 qh 复测并重写字段契约，不得仅凭旧排查结论或第三方文档。

---

## 一、已下线 / 已评估不接入的数据源子条目

> 本节承载原 `data-source-registry.md` 第一节中 **下线状态** 的子条目（原 §15 / §15.1 / §15.2 / §15.5）。
> 保留这些条目的目的是：① 字段契约迁移可追溯；② 下游调用方搜索时仍可找到历史路径；③ 防止后续重构误再接入。

### 1.1 个股资金流向（日频辅助因子，原始禁令与后续 host 级修正）

| 项目       | 说明                                                                                                                                                                          |
|----------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 原数据源     | Eastmoney 非官方`qt/stock/fflow/kline/get` / `push2his...daykline/get`                                                                                                         |
| 当前状态     | 2026-04-29 qh 盘中复测 `RemoteDisconnected`，已从生产链路下线                                                                                                                            |
| Fallback | Eastmoney `fflow/daykline` 仅作为 `money_flow_daily` gap-fill；可用 host 受 `eastmoney_quote_client.py` 白名单约束，不改变本条原始禁用 host 记录                                                                                                                                                                           |
| 代码入口     | `akshare_market_flow_provider.py:MarketFlowProvider.get_stock_money_flow_daily` / `get_stock_money_flow`（facade `provider.market_flow.<method>`）；关闭东财双开关时保持 `MISSING_DATA`，开启时仅供 gap-fill 使用 |
| 消费方      | `money_flow_main` 只读 `money_flow_daily`；MCP 主源或东财 gap-fill 行缺失/陈旧时按 `MISSING_DATA` 处理，不得用 0 或旧缓存伪造贡献                                                                                                                                   |
| 备注       | **2026-04-29 原始裁决保留**。**2026-08-04 替代链记录**：StockDB 在线 MCP `get_money_flow` 已通过 `StockDBMcpProvider` 进入盘后镜像，写入 `money_flow_daily`；`main_money_flow` 已 ENABLED 且只读本地镜像，lag>2 交易日返回 `MISSING_DATA`；08-04 上游出现 `policy_denied` 后已落地独立 domain 冷却、镜像首拒即停和分层可观测；代码默认总开关仍为 false，qh 实际启用状态以部署配置和 `data-source-registry.md` §17 为准；当时权威方案见 `docs/harness/stockdb-balanced-production-adjustment-plan-20260803.md` §13。**2026-08-12 host 级修正**：host 白名单硬编码在 `eastmoney_quote_client.py`，不得用配置放开五个禁用 host；禁止 DNS monkey-patch；东财只作 fallback，不作主源。 |

#### 2026-08-12 host 级复测修正

- 五个禁用 host：`push2his.eastmoney.com`、`82.push2his.eastmoney.com`、`90.push2his.eastmoney.com`、`push2.eastmoney.com`、`82.push2.eastmoney.com`，qh 实测 0/100，保留原禁令。
- 两个可用 quote host：`push2test.eastmoney.com`、`push2delay.eastmoney.com`，qh 实测 20/20，仅允许资金流 gap-fill与当日 tick；龙虎榜不走这两个 host，而走独立 `datacenter-web.eastmoney.com` 报表接口。
- 资金流、tick 与独立 `datacenter-web` 龙虎榜报表共享同一 12 qps 进程级令牌桶；失败 fail-closed，不填 0、不用陈旧值；禁止 DNS monkey-patch。

### 1.2 概念资金流向（已下线）

| 项目   | 说明                                                                                                                                                           |
|------|--------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 原数据源 | Eastmoney `82.push2.eastmoney.com/api/qt/clist/get`                                                                                                          |
| 当前状态 | 2026-04-29 qh 盘中复测 `RemoteDisconnected`，已从生产链路下线                                                                                                             |
| 代码入口 | `akshare_market_flow_provider.py:MarketFlowProvider.get_concept_money_flow`（facade `provider.market_flow.get_concept_money_flow`）仅保留兼容签名，直接返回 `MISSING_DATA` |
| 消费方  | 无生产依赖                                                                                                                                                        |
| 备注   | 不再登记字段契约；后续不得以该接口恢复概念资金流                                                                                                                                     |

### 1.3 市场宽度（已下线）

| 项目   | 说明                                                                                                                                                   |
|------|------------------------------------------------------------------------------------------------------------------------------------------------------|
| 原数据源 | Eastmoney `82.push2.eastmoney.com/api/qt/clist/get`                                                                                                  |
| 当前状态 | 2026-04-29 qh 盘中复测 `RemoteDisconnected`，已从生产链路下线                                                                                                     |
| 代码入口 | `akshare_market_flow_provider.py:MarketFlowProvider.get_market_breadth`（facade `provider.market_flow.get_market_breadth`）仅保留兼容签名，直接返回 `MISSING_DATA` |
| 消费方  | 无生产依赖                                                                                                                                                |
| 备注   | 不再登记字段契约；后续市场宽度需另找稳定源                                                                                                                                |

### 1.4 新浪 WebSocket 实时行情推送（已评估不接入）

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

## 二、qh 数据源验证清单

以下结论均来自 qh 目标验证环境。若旧文档或旧排查结论与本节冲突，以本节为准。

### 2.1 当前主链路收口记录

| 收口数据源                                                                  | 底层接口                                 | 当前采用路径                                    | 收口时间                    | 影响范围                                                                  |
|------------------------------------------------------------------------|--------------------------------------|-------------------------------------------|-------------------------|-----------------------------------------------------------------------|
| AkShare`stock_board_industry_name_em` + `stock_board_industry_cons_em` | 东财`clist/get`                        | StockDB`板块*`镜像申万一级（`type=sw_1`，无兜底）   | 2026-04-10（东财下线）／2026-07-30（BaoStock 兜底移除）        | `get_industry_board_map` → sector_leader_diffusion 策略                 |
| AkShare`stock_zh_a_spot_em`（日线板块统计 / 实时行情补字段）                          | 东财`clist/get`                        | bridge`/quotes/snapshot` + pytdx 批量/单标的快照 | 2026-04-10 ~ 2026-04-14 | 实时快照链路、`compute_sector_stats_simple`、`prefetch_snapshots`            |
| Eastmoney`ulist.np/get` 批量行情                                           | 东财`ulist.np/get`                     | bridge`/quotes/snapshot` + pytdx + 新浪/腾讯  | 2026-04-29              | `prefetch_snapshots()` / `get_snapshot()` 不再调用东财尾端补缺                  |
| Eastmoney push2/push2his 资金流与宽度接口                                      | 东财`fflow` / `clist/get`              | 下线为 `MISSING_DATA` 兼容返回                   | 2026-04-29              | `get_stock_money_flow*`、`get_concept_money_flow`、`get_market_breadth` |
| 新闻覆盖采集                                                                 | AkShare`stock_news_em` / 新浪滚动 / 东财快讯 | 彻底移除 `NewsProvider` 与配置开关                 | 2026-04-29              | `EventDataProvider.fetch_events` 不再追加新闻源                              |

### 2.2 qh 验证说明

**行业板块映射 → StockDB 申万一级（2014 版）**

- 东财版本按东方财富自定义行业分类（约 100+ 行业）；2026-04-10 曾收口到 BaoStock 证监会分类（84 个行业）
- 2026-07-30 再次收口到 StockDB `板块*` 镜像的申万一级（`type=sw_1`，28 个行业，2014 版口径），与 THS 概念板块共用同一次
  `GET /stockdb/boards` 响应，不额外增加上游请求
- 三套口径的 `symbol → industry` 双向映射数据结构一致，下游消费方无需改动；载荷内带 `source` / `taxonomy` 标记，
  决策快照的 `symbol_sector_source` 可回溯当次用的是哪套分类
- BaoStock 兜底已于同日从代码移除（原因见第三节：单次失败耗 131s，且本方法在盘中链路被调用）
- qh 当前 `stock_board_industry_name_em` 与 `stock_board_industry_cons_em` 返回 `RemoteDisconnected`，东财行业板块路径已从代码中移除

**实时快照 / 板块涨跌幅统计 → bridge + pytdx + HTTP 尾端补齐**

- 原方案曾调用 `ak.stock_zh_a_spot_em()` 获取全量 A 股实时行情；qh 当前该路径 `RemoteDisconnected`，已从实时链路移除
- 现方案以 bridge `/quotes/snapshot` 为主，候选池批量快照预取走新浪 HTTP → 腾讯 HTTP；PyTDX 仅保留单标的补齐/回退
- 东财 `ulist.np/get` 曾短暂复测成功，但 2026-04-29 qh 盘中复测再次 `RemoteDisconnected`；结论改为不稳定源，已从实时
  fallback 和 PE/PB 估值链路移除
- `prev_close` 仅取 bridge / PyTDX / 新浪 / 腾讯快照字段，不在实时链路额外调用历史日线回填；涨跌停价在交易前校验链路按前收自算；
  `turnover_rate` 仅在已命中 PyTDX 流通股本缓存时自算；2026-05-11 qh 现网确认 PyTDX 批量 quote /
  流通股本预取在大候选池下持续超时，已从盘中快照预取主路径移除，避免触发 intraday load breaker
- PyTDX 走通达信 TCP 协议；新浪 / 腾讯 HTTP 只承担实时快照尾端补齐，不作为 A 股列表或行业映射来源

**Tushare 临时 Token 实测 → Token 已可用但关键接口权限不足**

- qh 容器临时 Token 已验证有效，不再沿用"容器无 Token"的旧结论。
- 已验证可用接口：`stock_basic` 返回 `code=0`、5510 行，可作为基础证券列表、上市日期、市场分类等静态元数据候选；`daily` 对样例
  `600519.SH` 在 2026-04-20~2026-04-24 返回 `code=0`、5 行，可作为低频日线补源候选，但当前系统已有日线主链，接入前必须比较字段口径、复权处理、成交额单位和限频；
  `stock_company` 返回 `code=0`、SSE 2454 行，可作为公司静态信息候选，但不解决市值 / 流通股本；`index_basic` 返回 `code=0`
  、SSE 594 行，可作为指数静态目录候选。
- 权限不足接口：`daily_basic`、`stk_premarket`、`trade_cal`、`index_weight`、`moneyflow` 均返回 `code=40203`。因此 Tushare
  当前不能用于 `total_share` / `float_share` / `total_mv` / `circ_mv` / `turnover_rate`、盘前字段、交易日历、指数权重 /
  调仓或主力资金，不能把这些接口接回生产主链。

---

## 三、当前不可用 / 受限的数据路径

| 路径                                                                                  | 状态                                                                                      | 影响评估                                                                                                                                                                                                 |
|-------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| AkShare`stock_zh_a_spot_em`                                                         | qh `RemoteDisconnected`                                                                 | 已从实时快照与 A 股列表降级路径移除                                                                                                                                                                                  |
| Eastmoney`ulist.np/get` 批量行情 / PE-PB 字段                                             | qh 2026-04-29 盘中 `RemoteDisconnected`；`82.push2`、`push2`、HTTP/HTTPS、UA/Referer/CB 变体均失败 | 已从实时快照尾端 fallback、`EastmoneyRealtimeProvider`、`daily_basic` 东财 PE/PB 链路移除；不得重新接入生产链路                                                                                                                 |
| AkShare`stock_board_industry_name_em` / `stock_board_industry_cons_em`              | qh `RemoteDisconnected`                                                                 | 已从行业映射路径移除；行业映射现由 StockDB 申万一级独占，无兜底源                                                                                                                                                          |
| BaoStock`query_stock_industry`（证监会行业分类）                                             | qh 2026-07-30 实测失败：`bs.login()` 约 **131s** 后返回"服务器连接失败 / Broken pipe"，`_get_industry_board_map_baostock()` 返回 `None`，连测 2 次一致 | **已于 2026-07-30 从代码移除**：行业映射由 StockDB 申万一级独占，不再保留该兜底。移除原因是单次失败要耗 131s，而 `get_industry_board_map()` 也在盘中逐票链路被调用（`paper_trading_intraday.py`），兜底的阻塞风险大于收益。现失败即 `MISSING_DATA` + 30 分钟短负缓存，行业维度按缺失处理。后续若要恢复任何行业兜底源，必须先在 qh 复测并带超时/熔断，不得裸调 `bs.login()` |
| AkShare`stock_hsgt_stock_statistics_em`（旧主链）                                        | qh 2026-05-06 起从代码移除                                                                    | 旧主链所有签名（`北向持股`、`北向资金增持/减持排行` 旧参数）均不再可用；provider 方法、熔断器、调用方已全部删除                                                                                                                                      |
| AkShare`stock_hsgt_hold_stock_em(market="北向", indicator="今日排行")`（新主链）               | qh 实测可拉但 snapshot 长期滞后                                                                  | 接口可返回 2767 行 16 列、字段含 `代码 / 日期 / 今日增持估计-市值`；但 2026-05-06 实测仍固定返回 2024-08-16 快照（lag_days≈628），provider 内置 7 天阈值降级 `MISSING_DATA(snapshot_lag_too_large)`，northbound_flow 因子事实上不可用，等待 AkShare 恢复或替代源接入 |
| Eastmoney`datacenter-web` / `RPT_MUTUAL_STOCK_NORTHSTA`                             | qh 可请求但 2026-08-13 复测返回空                                                              | `columns=ALL` 请求成功，但 `result.data` 为空（`count=None`），不再返回任何样本；不得进入盘中决策                                                                                                  |
| Eastmoney`datacenter-web` / `RPT_MUTUAL_HOLDSTOCKNORTH_STA`                         | qh 可请求但**只保留最新单期快照**                                                                  | 2026-08-13 复测最新样本日期 2026-06-30，全部历史 `TRADE_DATE` filter 返回空；`HOLD_MARKETCAP_CHG1/5/10` 三个环比字段 **100% null**（此前登记含此字段为漂移）；只能作为低频单期持股参考，**不能作为日频/季频序列**；如需北向个股持股，改用日频 `RPT_MUTUAL_HOLD_DET`（2022-04-14 起）                                                                  |
| Eastmoney`datacenter-web` / `RPT_MUTUAL_HOLD_DET`（可用替代）                            | qh 日频可用                                                                                 | 2026-08-13 实测日频，2022-04-14 起，最新 2026-08-12（1242 只）；可查任意历史交易日（非交易日返回空）；count=4139248；字段含 `HOLD_NUM`/`HOLD_SHARES_RATIO`/`HOLD_MARKET_CAP`/`HOLD_MARKET_CAPFIVE/ONE/TEN`/`CHANGE_RATE`/`CLOSE_PRICE`；若未来接入北向个股持股因子应改用此表 |
| Eastmoney`datacenter-web` / `RPT_MUTUAL_DEAL_HISTORY`（可用替代）                      | qh 日频可用                                                                                 | 2026-08-13 实测日频总量，2014-11-17 起，835 个交易日，间隔中位数 1 天；字段含 `NET_DEAL_AMT`/`FUND_INFLOW`/`BUY_AMT`/`DEAL_AMT`/`QUOTA_BALANCE`/`HOLD_MARKET_CAP`；可作北向总量日频背景数据 |
| 雪球北向（标的级今日净流入）                                                                      | 未验证出可消费接口                                                                               | qh 访问 `/hq` 可预热，但按 `north_net_inflow` 猜测的 screener 排序字段返回 HTTP 400；Grok 未找到可直接证明雪球提供全市场标的级今日净流入排行 API 的可靠公开线索；未验证出接口签名、鉴权方式、日期字段与覆盖率前，不得进入 provider 或字段契约                                            |
| 巨潮新参数`column=szse_main;sse` + `securitiesCode/startDate/endDate`                    | qh HTTP 500                                                                             | 不接入；继续使用 qh 已验证可用的旧参数`column=szse` / `sse` + `stock` + `seDate`                                                                                                                                      |
| HKEX 猜测页面                                                                           | qh 返回 HTML 页面                                                                           | 不是可直接消费 CSV/API，不作为北向替代源                                                                                                                                                                             |
| 中证`query-index-item`                                                                | qh HTTP 200 但业务 `code=500`、`success=false`                                              | 不作为指数调仓替代源                                                                                                                                                                                           |
| AkShare`index_stock_cons_csindex`                                                   | qh 可用但仅当前快照                                                                           | 不能独立产生历史调入/调出事件；当前生产实现已改用 StockDB 在线 MCP `get_index_stocks(index, date)` 月末快照 diff，写入 `index_constituent_events` 并供 ENABLED `index_rebalance` 消费。该行仅屏蔽 AkShare 快照作为事件源，不否定现有 StockDB 链路 |
| AkShare`stock_lhb_detail_em(20260424)`                                              | qh 可用 85 行                                                                              | 源可用但属 T-1 / 低频静态源，且缺少稳定事实表 / 覆盖统计；不建议放入高频热路径                                                                                                                                                         |
| Eastmoney`FundMNewApi/FundMNFInfo`                                                  | qh HTTP 200 但 `ErrCode=61136`、`Success=false`                                           | 当前未接入系统，后续也不应作为生产链路候选                                                                                                                                                                                |
| Tushare`daily_basic` / `stk_premarket` / `trade_cal` / `index_weight` / `moneyflow` | Token 已可用但关键接口权限不足，均返回 `code=40203`                                                     | 不能用于股本、市值、换手率、盘前字段、交易日历、指数权重 / 调仓或主力资金，不能接回生产主链                                                                                                                                                      |
| Eastmoney`qt/stock/fflow/kline/get` / `push2his...daykline/get`                     | qh 2026-04-29 盘中 `RemoteDisconnected`                                                   | 个股资金流 K 线与日频资金流均已从生产链路下线，方法仅保留兼容并返回 `MISSING_DATA`                                                                                                                                                   |
| Eastmoney`qt/clist/get` 概念资金流 / 市场宽度                                                | qh 2026-04-29 盘中 `RemoteDisconnected`                                                   | 概念资金流与市场宽度均已从生产链路下线，方法仅保留兼容并返回 `MISSING_DATA`                                                                                                                                                        |
| AkShare`stock_news_em`                                                              | qh 2026-04-29 `ArrowInvalid: invalid escape sequence: \u`                               | 已移除 `NewsProvider`，不再作为个股新闻源                                                                                                                                                                         |
| 新浪滚动新闻`feed.mix.sina.com.cn/api/roll/get`                                           | qh 2026-04-29 HTTP 200 但 `status.code=11`、`data=[]`                                     | 不作为新闻 fallback；已随 `NewsProvider` 移除                                                                                                                                                                  |
| 东财快讯`np-cmsout.eastmoney.com/api/emarticle/getarticlelist`                          | qh 2026-04-29 HTTP 200 但返回东方财富首页 HTML                                                   | WAF / 重定向，不接入；已随 `NewsProvider` 移除                                                                                                                                                                   |

### 已验证在 qh 不可用或不建议接入的数据源（保留告警清单）

> 本段用于记录"已经在 qh 目标环境验证失败 / 受限"的源，避免后续重构或加新因子时再次误接入。

- `stock_zh_a_spot_em`：qh `RemoteDisconnected`，已移除
- `ulist.np/get`：qh 2026-04-29 盘中复测 `RemoteDisconnected`；此前 2026-04-27 短暂成功不再作为接入依据；已从实时快照
  fallback 和 PE/PB 链路移除
- `stock_board_industry_name_em` / `stock_board_industry_cons_em`：qh `RemoteDisconnected`，已移除
- `stock_hsgt_stock_statistics_em`（含 `北向持股` 与旧排行签名）：qh 2026-05-06 起从代码完全移除；provider 方法、熔断器、调用方均已删除
- `stock_hsgt_hold_stock_em(market="北向", indicator="今日排行")`：qh 接口可拉，但 snapshot_date 实测长期停在
  2024-08-16，provider
  内置 7 天 lag 阈值后等同 `MISSING_DATA`；northbound_flow 因子事实不可用
- Eastmoney `RPT_MUTUAL_STOCK_NORTHSTA`：2026-08-13 qh 复测 `result.data` 为空（`count=None`），不再返回样本，不能作为近期盘中源
- Eastmoney `RPT_MUTUAL_HOLDSTOCKNORTH_STA`：qh 只返回最新单期快照（2026-06-30），无历史，`HOLD_MARKETCAP_CHG1/5/10` 全 null；不是日频净流入主源，也不是季频序列；可用替代为日频 `RPT_MUTUAL_HOLD_DET` / `RPT_MUTUAL_DEAL_HISTORY`
- 雪球北向：`/hq` 可预热，但猜测的 `north_net_inflow` screener 排序字段返回 HTTP 400；未验证出全市场标的级今日净流入接口，不进入
  provider 或字段契约
- 巨潮新参数 `column=szse_main;sse` + `securitiesCode/startDate/endDate`：qh 返回 HTTP 500，不接入；旧参数路径可用
- HKEX 猜测页面：返回 HTML，不是可直接消费 CSV/API，不接入
- 中证 `query-index-item`：HTTP 200 但业务 `code=500`、`success=false`，不接入
- AkShare `index_stock_cons_csindex`：仅当前成分快照，不能直接生成调仓事件；当前 `index_rebalance` 使用 StockDB MCP 月末成分 diff 镜像，不依赖该 AkShare 接口。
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

---

## 四、新闻事件覆盖采集（2026-04-29 下线登记）

**结论：已从系统剔除，不进事件流水线，不保留配置开关。**

### 4.1 数据来源

| 来源                      | 接口                                                              | 内容     | 用于方法 | 优先级 |
|-------------------------|-----------------------------------------------------------------|--------|------|-----|
| AkShare `stock_news_em` | AkShare 内部 EM 封装                                                | 个股新闻   | 已下线  | 不接入 |
| 新浪财经滚动新闻                | `https://feed.mix.sina.com.cn/api/roll/get?pagetype=6&lid=2515` | 财经滚动新闻 | 已下线  | 不接入 |
| 东财快讯                    | `https://np-cmsout.eastmoney.com/api/emarticle/getarticlelist`  | 财经快讯   | 已下线  | 不接入 |

### 4.2 qh 验真结论（2026-04-29 更新）

| 接口                      | qh 实测状态                                                 | 结论                      |
|-------------------------|---------------------------------------------------------|-------------------------|
| AkShare `stock_news_em` | ❌ 2026-04-29 `ArrowInvalid: invalid escape sequence \u` | **不可用，已下线**             |
| 新浪滚动新闻                  | ❌ 2026-04-29 HTTP 200 但 `status.code=11`、`data=[]`      | **不可作为有效 fallback，已下线** |
| 东财快讯 `np-cmsout`        | ❌ 2026-04-29 HTTP 200 返回 HTML 首页                        | **WAF / 重定向，已下线**       |

### 4.3 字段映射

无。`news_coverage.*` 字段契约已移除。

### 4.4 配置开关

无。`ENABLE_NEWS_COVERAGE` 已移除，`.env` 中即使保留同名变量也会被忽略。

### 4.5 降级行为

无运行时请求。公告事件流水线只保留 CnInfo / AkShare 公告与 THS 低频增强。

### 4.6 接入模块

- `app/services/data/news_provider.py`：已删除
- `app/services/data/event_provider.py`：已移除新闻追加逻辑
- `app/core/config.py`：已移除 `enable_news_coverage`
