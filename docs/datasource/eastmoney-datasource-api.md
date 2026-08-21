---
title: "eastmoney-datasource-api.md"
---

<!-- 已于 2026-08-20 退役：StockDB 公共 MCP 全链路已下线，不再接入 q-hunter 主链。保留正文供历史追溯。 -->

# 东方财富非官方 API 实测文档（qh 环境）

> 更新时间：2026-08-19
>
> 测试位置：qh 目标验证环境（容器 `q_hunter_app`）
> 结论口径：当前接入只认本文件、`data-source-blocklist.md` 与 `data-source-registry.md` 的一致结论；2026-04-26/27 的短暂成功记录仅作历史反例，不得覆盖 2026-04-29 与 2026-08-12/13 的 qh 复测。

## 1. 当前裁决

Eastmoney **不替代实时行情主链**。当前只启用三类 fallback：

1. 个股日频资金流 gap-fill；
2. 当日逐笔 tick fallback；
3. 龙虎榜 datacenter 三报表镜像 / AkShare 同源兜底。

实时行情主链仍为 bridge `/quotes/snapshot` → PyTDX → 新浪 → 腾讯。概念资金流、市场宽度及其它历史候选接口保持禁用或未接入。

## 2. Host 白名单与禁用清单

### 2.1 Quote host

| host | 当前结论 | 允许能力 |
|---|---|---|
| `push2test.eastmoney.com` | qh 2026-08-12 复测 20/20 可用 | `fflow/daykline`、`stock/details/get`；历史/逐笔首选 |
| `push2delay.eastmoney.com` | qh 2026-08-12 复测 20/20 可用 | `stock/details/get`；`fflow/daykline` 仅当日单条兜底 |

以下 host 对 qh 出口 IP 实测 0/100，禁止任何代码回连：

- `push2his.eastmoney.com`
- `82.push2his.eastmoney.com`
- `90.push2his.eastmoney.com`
- `push2.eastmoney.com`
- `82.push2.eastmoney.com`

白名单硬编码在 `app/services/data/eastmoney_quote_client.py`；不得通过配置或 DNS monkey-patch 放开禁用 host。

### 2.2 Datacenter host

龙虎榜使用独立 `https://datacenter-web.eastmoney.com/api/data/v1/get`，不走 quote host。所有生产调用必须统一经 `EastmoneyQuoteClient.fetch_datacenter_report()`，按 `result.pages/result.count` 完整翻页，并共享进程级 12 qps 令牌桶。

## 3. 已启用能力

### 3.1 个股日频资金流

```http
GET https://push2test.eastmoney.com/api/qt/stock/fflow/daykline/get
```

- 生产入口：`EastmoneyQuoteClient.fetch_money_flow_daily()`。
- 角色：StockDB MCP `get_money_flow` 缺口的 gap-fill；不抢占 MCP 主源。
- 上游单位：金额为元；写入 `money_flow_daily` 前固定除以 `1e4`，统一为万元。
- 历史硬上限：67 个交易日；gap-fill 只拉目标日 1 条，避免拉 10 天写 1 天。
- 持久化来源：`source=eastmoney_fflow`。
- 消费方只读本地镜像；缺失或交易日 lag>2 时 `money_flow_main` 返回 `MISSING_DATA`。
- qh 2026-08-13 读回：1589 个标的已持久化。

### 3.2 当日逐笔 tick

```http
GET https://push2test.eastmoney.com/api/qt/stock/details/get
```

- 生产入口：`TickDataCoordinator → ITickProvider.get_tick_data → EastmoneyQuoteClient.fetch_tick_details()`。
- 仅支持**当日**；历史日期 fail-closed，不伪造数据。
- 输出字段：`time`、`price`、单笔 `trade_volume`、累计 `volume`、方向 `bs`。
- `bs=1` 主动买、`bs=2` 主动卖、`bs=4` 中性/集合竞价；ABR 计算剔除 `bs=4`。
- StockDB MCP 优先；MCP 失败、超时或 policy_denied 时才使用 Eastmoney fallback。
- 协调器护栏：300 次/周期、72000 次/日、正缓存 90s、负缓存 120s、远程窗口 25s、预取 4 线程、15 分钟新鲜度门禁。
- `stockdb_mcp_tick_daily_budget=2880` 仅限制 MCP provider，不限制 Eastmoney fallback。
- qh 2026-08-13 读回：manifest `fresh=140/140`、`timeouts=0`；Eastmoney 客户端累计成功 679 次。

### 3.3 龙虎榜 datacenter 三报表

报表：

- `RPT_DAILYBILLBOARD_DETAILSNEW`：股票级 ALL 汇总；
- `RPT_BILLBOARD_DAILYDETAILSBUY`：买方席位；
- `RPT_BILLBOARD_DAILYDETAILSSELL`：卖方席位。

契约：

- 每页 500，必须按 `pages/count` 翻页；2024-09-30 buy 席位实证为 `500+80=580`。
- 同时写 ALL 与 buy/sell 席位；金额单位元，比率统一为百分数。
- 持久层席位唯一身份：`(symbol, trade_date, abnormal_code, direction, rank)`；同名“机构专用”不得按名称折叠。
- `replace_billboard_rows` 按日全删重插；三报表部分发布或网络失败时保持 retryable，不得误写不可重试空完成。
- AkShare 当前仍是消费主源；连续 5 个交易日完成覆盖、金额和单位值级比对前，不切 `stockdb_mcp_billboard_prefer_mirror=true`。
- qh 2026-08-13 读回：57 条 ALL + 285 条 buy + 285 条 sell，共 627 行；重复身份 0。

## 4. 仍禁用或未接入能力

| 能力 | 当前裁决 |
|---|---|
| `ulist.np/get` 实时批量行情 | 2026-04-27 曾短暂成功，但 2026-04-29 qh 盘中再次 `RemoteDisconnected`；已从实时 fallback 移除 |
| `82.push2.../clist/get` 概念资金流 / 市场宽度 | host 在禁用清单；维持 `MISSING_DATA` 兼容入口，不接生产链 |
| `push2.../stock/fflow/kline/get` 旧资金流 | 禁用 host，不接入 |
| 板块资金流 `dataapi/bkzj/getbkzj` | 仅历史候选；分类体系与现有行业映射不同，无明确生产消费方 |
| `RPT_MUTUAL_STOCK_NORTHSTA` | 2026-08-13 qh 复测 result.data 为空（count=None），无任何样本返回 |
| 北向持股、业绩预告、财报预约 | 北向持股`RPT_MUTUAL_HOLDSTOCKNORTH_STA` 只保留最新单期快照（2026-06-30，无历史），不可作序列；PF/RA 已接入日级全市场事件链路，2026-08-19 qh 新进程已读回验证：PF 评分冻结落库 + `announcement_event` 真实消费，RA 日历/缓存/fail-closed 逻辑真实跑通（东财上游对 `report_date=2026-06-30` 当前返回空导致无评分样例）；仅作 `announcement_event` 辅助信号，不进入硬过滤、不做盘中 cold fetch；可用北向日频替代：`RPT_MUTUAL_HOLD_DET`（个股持股，2022-04-14 起）/ `RPT_MUTUAL_DEAL_HISTORY`（总量，2014-11-17 起） |
| 基金估值/搜索/详情 | 与当前 A 股交易主流程无关；基金详情曾业务失败，不接入 |

## 5. 通用护栏

1. 三类已启用能力共享一个 12 qps 进程级令牌桶；每次 HTTP 请求单独取令牌。
2. `data=None` 表示确定性缺失时不重试；网络异常、超时、限速、熔断、解析失败保持 retryable。
3. quote host 为空数组时可按能力矩阵换 host；tick 空数组不计入上游熔断失败。
4. `requests.Session.trust_env=False`，避免容器代理导致连接重置。
5. 任何失败都必须 fail-closed：不填 0、不读未来数据、不用陈旧值冒充新值。
6. 当前可用性只以 qh 新进程和持久状态读回为准，历史成功不得让重启后的无证据进程判健康。

---

## 附录：2026-04-26/29 逐接口实测（历史）

本节只保留当时 qh 实测，**不得覆盖**正文 2026-08-12/13 的 host 级裁决。
`push2` / `push2his` 系现已整体禁用；北向两条是 plan §7「不得用东财补个股净买入」的原始证据，禁止删除。

### A.1 北向日频统计 `RPT_MUTUAL_STOCK_NORTHSTA`

qh 2026-08-13 复测：HTTP 200，可请求，但 `result.data` 为空（`count=None`），不再返回任何样本（此前记录的 2024-08-16 历史样本也已消失）。

- 不能作为近期盘中决策源；
- 不能替代北向资金主链路；
- 东财这条路径没有个股级真实净买入，不得用持股市值变动冒充净买入。

### A.2 北向持股 `RPT_MUTUAL_HOLDSTOCKNORTH_STA`

qh 2026-08-13 复测：HTTP 200，最新样本日期 2026-06-30，**只保留最新单期快照**——全部历史 `TRADE_DATE` filter 返回空，升序/降序首页均只有 2026-06-30；`HOLD_MARKETCAP_CHG1/5/10` 三个环比字段 **100% null**。

- 不是日频净流入主源，也不是季频序列（此前登记"季频"不准确）；
- 只有单期快照，无法计算环比/历史；
- 若未来接入北向个股持股因子，改用日频 `RPT_MUTUAL_HOLD_DET`（2022-04-14 起，可查任意历史交易日，含 `HOLD_NUM`/`HOLD_SHARES_RATIO`/`HOLD_MARKET_CAPFIVE/ONE/TEN` 等环比字段）。

### A.3 其余历史接口评估

| 接口 | 当时 qh 结果 | 当时判断 | 2026-08-13 现状 |
|---|---|---|---|
| `push2.../ulist.np/get` | 2026-04-27 曾 20/20 成功 | 仅作实时尾端 fallback | 2026-04-29 再测 `RemoteDisconnected`；host 已禁用 |
| `push2.../stock/fflow/kline/get` | `RemoteDisconnected` | 不可用 | 仍禁用 |
| `dataapi/bkzj/getbkzj` | HTTP 200，`rc=0` | 低频板块资金候选；`BK` 与现有行业映射不同 | 无生产消费方，未启用 |
| `FundMNewApi/FundMNFInfo` | HTTP 200 但 `ErrCode=61136` | 业务失败，不接入 | 不接入 |
| `fundgz.1234567.com.cn/js/{code}.js` | JSONP 可解析 | 与 A 股主流程无关 | 不接入 |
| `FundSearchAPI.ashx` | `ErrCode=0` | 与 A 股主流程无关 | 不接入 |
| `82.push2.../clist/get` 概念资金流 / 市场宽度 | HTTP 200，`rc=0` | 低频辅助候选 | host 禁用；兼容入口保持 `MISSING_DATA` |
| `RPT_PUBLIC_OP_NEWPREDICT` 业绩预告 | HTTP 200，含 `NOTICE_DATE` / `PREDICT_FINANCE` | 日级 PF 确定性事件 | 2026-08-19 qh 已读回：批量接口 `total_count=31/31` 分页完整，评分冻结落库（`frozen=true`），`announcement_event` 经 `financial_event_score` 真实消费 |
| `RPT_PUBLIC_BS_APPOIN` 财报预约 | HTTP 200，含 `FIRST_APPOINT_DATE` | 日级 RA 有界修正；**禁止用 `UPDATE_DATE` 过滤** | 2026-08-19 qh 已读回：交易日历 GM 缓冲 + 逐行覆盖 fail-closed 逻辑真实跑通；东财对当前报告期返回空，无评分样例，符合 fail-closed 设计 |
| `push2his.../fflow/daykline/get` | 当时 5 条 klines | 日频辅助候选 | 该 host 已禁用；改走 `push2test`/`push2delay` gap-fill |
