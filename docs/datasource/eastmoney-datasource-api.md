# 东方财富非官方 API 实测文档（qh 环境）

> 更新时间：2026-04-26
> 测试位置：qh 目标验证环境（容器 `q_hunter_app`）
> 结论口径：所有接口状态只以 qh 实测为准；其他环境旧结论不作为接入依据。
> 推荐请求头：`User-Agent: Mozilla/5.0`，`Referer: https://quote.eastmoney.com/`

## 1. 实测结论总览

### 1.1 当前可用但只适合低频辅助的接口

| 接口                                                                    | 用途                | qh 实测结果                                                   | 接入判断                       |
|-----------------------------------------------------------------------|-------------------|-----------------------------------------------------------|----------------------------|
| `https://push2.eastmoney.com/api/qt/ulist.np/get`                     | 股票实时行情尾端 fallback | qh 复测已恢复可用，HTTP 200，`rc=0`，`data.diff` 有效                 | 仅作为实时尾端 fallback，带冷却保护     |
| `https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get`      | 个股资金流向日频          | HTTP 200，`rc=0`，`data.klines` 5 条                         | 可作为日频辅助信号                  |
| `https://82.push2.eastmoney.com/api/qt/clist/get`                     | 概念资金流 / 市场宽度      | HTTP 200，`rc=0`，分别可取概念资金流与市场宽度                            | 可作为低频辅助候选                  |
| `https://data.eastmoney.com/dataapi/bkzj/getbkzj`                     | 板块资金流向            | HTTP 200，JSON，`rc=0`，返回板块资金数据                             | 可作为低频辅助候选                  |
| `https://fundgz.1234567.com.cn/js/{基金代码}.js`                          | 基金估值              | HTTP 200，JSONP 可解析                                        | 可用，但与当前 A 股交易主流程无关         |
| `https://fundsuggest.eastmoney.com/FundSearch/api/FundSearchAPI.ashx` | 基金搜索              | HTTP 200，`ErrCode=0`                                      | 可用，但与当前 A 股交易主流程无关         |
| `datacenter-web` / `RPT_MUTUAL_HOLDSTOCKNORTH_STA`                    | 北向持股              | HTTP 200，样本日期 2026-03-31                                  | 低频持股辅源，不是日频净流入主源           |
| `datacenter-web` / `RPT_PUBLIC_OP_NEWPREDICT`                         | 业绩预告              | HTTP 200，`success=true`，含 `NOTICE_DATE`、`PREDICT_FINANCE` | 可作为辅助信号                    |
| `datacenter-web` / `RPT_PUBLIC_BS_APPOIN`                             | 财报预约              | HTTP 200，`success=true`，含 `FIRST_APPOINT_DATE`            | 可作为辅助信号；不得使用 `UPDATE_DATE` |

### 1.2 当前不可用或不应进入近期盘中源的接口

| 接口                                                         | 用途        | qh 实测结果                                    | 接入判断                 |
|------------------------------------------------------------|-----------|--------------------------------------------|----------------------|
| `https://push2.eastmoney.com/api/qt/stock/fflow/kline/get` | 个股资金流向旧接口 | 当前 `RemoteDisconnected`                    | 保留旧链路兼容，不作为本 PRD 主链路 |
| `https://fundmobapi.eastmoney.com/FundMNewApi/FundMNFInfo` | 基金详情      | HTTP 200，但 `ErrCode=61136`、`Success=false` | 业务不可用；不接入            |
| `datacenter-web` / `RPT_MUTUAL_STOCK_NORTHSTA`             | 北向日频统计    | HTTP 200，最新样本停在 2024-08-16                 | 不能作为近期盘中源            |

### 1.3 总体判断

1. qh 是唯一数据源验证环境，本文所有接入建议只使用 qh 复测结果。
2. Eastmoney 不应替代 q_hunter 实时行情主链路；实时快照继续使用 gmtrade bridge + PyTDX 体系，`ulist.np/get` 仅作为实时尾端
   fallback。
3. 当前可考虑的仅是低频辅助：个股日频资金流、概念资金流、市场宽度、业绩预告、财报预约，以及与主流程无关的基金接口。
4. 资金流与财报类接口仅作为辅助/软信号，不进入硬过滤；财报预约字段不得使用 `UPDATE_DATE`。

---

## 2. 接口明细

### 2.1 股票实时行情 `ulist.np/get`

```http
GET https://push2.eastmoney.com/api/qt/ulist.np/get
```

qh 复测结果：2026-04-27 在 `q_hunter_app` 容器内 20/20 成功，HTTP 200，`rc=0`，`data.diff` 有效。

结论：

- 已接入实时行情尾端 fallback。
- 不替代 gmtrade bridge / PyTDX / Sina / Tencent，仅在前序仍缺 `last_price` 时补齐。
- 由于历史上出现过间歇性断连，必须保留冷却保护。

### 2.2 个股资金流向 `qt/stock/fflow/kline/get`

```http
GET https://push2.eastmoney.com/api/qt/stock/fflow/kline/get
```

qh 复测结果：当前 `RemoteDisconnected`。

结论：

- 与旧环境结论不一致时，必须按 qh 结果降级为不可用 / 待重新验证。
- 不可作为当前可用资金流源。
- 不进入实时、盘中或策略必经链路。

### 2.3 板块资金流向 `dataapi/bkzj/getbkzj`

```http
GET https://data.eastmoney.com/dataapi/bkzj/getbkzj
```

qh 复测结果：HTTP 200，JSON，`rc=0`，返回板块资金数据。

结论：

- 可作为低频板块资金面辅助候选。
- 不能替代 `industry_board_map` / 行业成分股映射。
- Eastmoney `BK` 板块代码与 BaoStock 行业分类不是同一体系，若接入需额外做名称或代码映射。

### 2.4 基金详情 `FundMNewApi/FundMNFInfo`

```http
GET https://fundmobapi.eastmoney.com/FundMNewApi/FundMNFInfo
```

qh 复测结果：HTTP 200，但业务失败：`ErrCode=61136`、`Success=false`。

结论：

- 业务不可用。
- 与当前 A 股交易主流程无关。
- 不接入。

### 2.5 基金估值 `fundgz`

```http
GET https://fundgz.1234567.com.cn/js/{基金代码}.js
```

qh 复测结果：HTTP 200，JSONP 可解析。

结论：接口可用，但与当前 A 股交易主流程无关，不建议接入主工程。

### 2.6 基金搜索 `fundsuggest`

```http
GET https://fundsuggest.eastmoney.com/FundSearch/api/FundSearchAPI.ashx
```

qh 复测结果：HTTP 200，`ErrCode=0`。

结论：接口可用，但与当前 A 股交易主流程无关，不建议接入主工程。

### 2.7 北向日频统计 `RPT_MUTUAL_STOCK_NORTHSTA`

qh 复测结果：HTTP 200，可请求，但最新样本停在 2024-08-16。

结论：

- 不能作为近期盘中决策源。
- 不能替代当前北向资金主链路。
- 仅可作为历史可拉取样本的记录，不代表近期可用。

### 2.8 北向持股 `RPT_MUTUAL_HOLDSTOCKNORTH_STA`

qh 复测结果：HTTP 200，样本日期 2026-03-31。

结论：

- 可作为低频持股辅源候选。
- 不是日频净流入主源。
- 不适合进入近期盘中热路径。

### 2.9 个股资金流日频 `qt/stock/fflow/daykline/get`

qh 复测结果：HTTP 200，`rc=0`，`data.klines` 非空，单行 15 个字段。

结论：可接入 `get_stock_money_flow_daily`，仅作为日频辅助/软信号，不进入硬过滤。

### 2.10 概念资金流 / 市场宽度 `82.push2.eastmoney.com/api/qt/clist/get`

qh 复测结果：HTTP 200，`rc=0`；概念资金流返回 `f12/f14/f62/f184`，市场宽度全市场视图返回 `total` 与 `f3/f12`。

结论：可接入 `get_concept_money_flow` 与 `get_market_breadth`，仅作为辅助/软信号。

### 2.11 业绩预告 `RPT_PUBLIC_OP_NEWPREDICT`

qh 复测结果：HTTP 200，`success=true`，样本含 `NOTICE_DATE` 与 `PREDICT_FINANCE`。

结论：可接入 `get_performance_forecast`，仅作为事件/财务辅助信号。

### 2.12 财报预约 `RPT_PUBLIC_BS_APPOIN`

qh 复测结果：HTTP 200，`success=true`，样本含 `FIRST_APPOINT_DATE`，未使用 `UPDATE_DATE`。

结论：可接入 `get_report_appointment`；**禁止使用 `UPDATE_DATE` 过滤**。当前 provider 仅开放 `SECURITY_CODE` 与
`FIRST_APPOINT_DATE` 过滤，`ACTUAL_PUBLISH_DATE` 只作为返回字段。

---

## 3. 对 q_hunter 的接入建议

### 3.1 不建议替换的主链路

- 实时快照：继续使用 gmtrade bridge `/quotes/snapshot` + PyTDX。
- 分钟线 / 历史线：继续使用 GM、AkShare 日线源、BaoStock 与既有回退链路。
- 北向日频净流入：不得用样本陈旧的 Eastmoney datacenter 路径替代。

### 3.2 可低频评估的旁路

1. `qt/stock/fflow/daykline/get`：个股日频资金流辅助候选。
2. `82.push2.eastmoney.com/api/qt/clist/get`：概念资金流与市场宽度辅助候选。
3. `RPT_PUBLIC_OP_NEWPREDICT`：业绩预告辅助候选。
4. `RPT_PUBLIC_BS_APPOIN`：财报预约辅助候选，禁止使用 `UPDATE_DATE`。
5. `dataapi/bkzj/getbkzj`：板块资金流辅助候选。
6. `RPT_MUTUAL_HOLDSTOCKNORTH_STA`：低频北向持股辅源候选。

### 3.3 明确不得误接的路径

1. `qt/stock/fflow/kline/get`：当前 qh 连接被远端关闭，不能作为 P0-2 日频资金流主结论。
2. `RPT_PUBLIC_BS_APPOIN` 的 `UPDATE_DATE` 过滤：接口字段不存在，禁止使用。
3. `FundMNewApi/FundMNFInfo`：业务失败，不接入。
4. `RPT_MUTUAL_STOCK_NORTHSTA`：样本陈旧，不能用于近期盘中决策。

---

## 4. 注意事项

1. 以上接口均为非官方接口，无 SLA 保证。
2. qh 是唯一接入判断环境；历史结论不得覆盖 qh 复测结果。
3. 可用接口只做低频辅助，不做主链路替换。
4. 不可用接口不得进入首选、回退或熔断兜底路径。
