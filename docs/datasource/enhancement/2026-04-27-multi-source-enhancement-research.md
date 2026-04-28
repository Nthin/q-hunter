# 多源增强调研结论

## 背景和目的

本次调研面向 q-hunter 当前数据源不稳定、日常降级运行、部分因子完全缺失的问题，分析以下外部项目可迁移的来源或实现思路：

- `finvfamily/finshare`
- `map-A/A-stock-level1-dump`
- `wbsu2003/stock-scanner-mcp`
- `qilihei/StockAgent`
- `map-A/sina-real-time`

调研目标不是直接引入外部项目作为依赖，而是提炼适合 q-hunter 的接口、字段映射、降级路由、派生因子和后续分阶段建设边界。

## 硬约束

1. 所有数据源可用性验证只以 qh 服务器为准。
2. ali、阿里云或任何非 qh 环境的历史测试结果不具有当前参考价值。
3. 引用 ali、阿里云或任何非 qh 历史测试结果前，必须在 `ssh qh` 的 `q_hunter_app` 容器内重新验证。
4. 不得声称未实际完成的验证。
5. 新增硬过滤条件前，必须先完成 qh 稳定数据源和字段覆盖验证。

## qh 实测结果

本轮已在 `ssh qh` 的 `q_hunter_app` 容器内验证以下结果：

| 数据能力 | 接口或说明 | qh 结果 | 备注 |
| --- | --- | --- | --- |
| 新浪实时批量 | `https://hq.sinajs.cn/list=sh600000,sz000001` | 可用 | 适合作为实时行情快照降级来源之一。 |
| 新浪 WebSocket 实时推送 | `wss://hq.sinajs.cn/wskt?list=sh600000,sz000001` | 可用 | qh 容器内握手返回 `HTTP/1.1 101 Switching Protocols`，可返回沪深个股实时 Level1 字段；适合作为实时行情推送或低延迟交叉校验来源。 |
| 腾讯实时批量 | `http://qt.gtimg.cn/q=sh600000,sz000001` | 可用 | 适合作为实时行情快照降级来源之一。 |
| 东方财富批量实时 | `https://82.push2.eastmoney.com/api/qt/ulist.np/get` | 可用 | 适合 provider 化并登记字段契约。 |
| 东方财富日 K | `https://push2his.eastmoney.com/api/qt/stock/kline/get` | 可用 | 可用于日线补源或字段交叉验证。 |
| 东方财富概念资金流 | `https://82.push2.eastmoney.com/api/qt/clist/get` | 可用 | 概念板块参数可参考 `fs=m:90+t:3+f:!50`。 |
| 东方财富个股资金流 | `https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get` | 可用 | 适合补资金流因子。 |
| 东方财富财报预约 | `RPT_PUBLIC_BS_APPOIN` | 部分可用 | 可返回数据，但不能使用 `UPDATE_DATE` 过滤，接口返回“UPDATE_DATE列不存在”；应使用实际返回字段，如 `FIRST_APPOINT_DATE`、`ACTUAL_PUBLISH_DATE`。 |
| 业绩预告 | `RPT_PUBLIC_OP_NEWPREDICT` | 可用 | 按 `SECURITY_CODE` 可返回。 |

## 分项目结论

### finvfamily/finshare

`finshare` 最值得迁移的是多源路由、冷却降级框架，以及新浪、腾讯、东方财富直连接口思路。

落地建议：

- 不直接引入包。
- 提取接口调用方式、字段映射、冷却降级、批量请求策略。
- 将新浪、腾讯、东方财富实时快照 provider 化，作为当前主链路不稳定时的降级能力。
- 将东方财富资金流、概念资金流、市场宽度、财报预约、业绩预告类接口纳入 qh 验真和字段契约登记。

建议冷却策略：

| 错误类型 | 冷却时间 |
| --- | --- |
| `429` 或 rate limit | 120 秒 |
| `403` 或 forbidden | 300 秒 |
| 其他连接错误或超时 | 30 秒 |

适合优先补强的方向：

- 实时行情降级。
- 东方财富个股资金流。
- 东方财富概念资金流。
- 市场宽度。
- 财报预约和业绩预告类数据。

### map-A/A-stock-level1-dump

`A-stock-level1-dump` 的价值在 Level1 历史归档和高性能抓取架构，不适合当前第一阶段补因子。

主要原因：

- 依赖特定 Level1 TCP 服务。
- 依赖 Rust 服务。
- 依赖 ClickHouse。
- 工程成本高，不适合作为当前主应用容器的直接依赖。

后续边界：

- 可在未来作为独立 `level1_ingestor` 规划。
- 不并入主应用容器。
- 不作为第一阶段因子补源路径。

### map-A/sina-real-time

`sina-real-time` 的价值在新浪 WebSocket 实时行情推送链路，不是新增基本面、资金流或历史行情数据源。

仓库使用的数据源和字段形态：

- 数据源：`wss://hq.sinajs.cn/wskt?list=<code1>,<code2>,...`。
- 请求头依赖：`Origin: https://finance.sina.com.cn`、常规浏览器 `User-Agent`、标准 WebSocket 握手头。
- 股票代码格式：`sh600000`、`sz000001`。
- 返回记录格式：`code=名称,昨收,今开,当前价,最高,最低,买一价,卖一价,成交量,成交额,买5档量价,卖5档量价,日期,时间,状态,`。
- qh 实测返回 33 个有效字段，末尾存在空字段；解析时应容忍 trailing empty field。

qh 实测结论：

- 在 `ssh qh` 的 `q_hunter_app` 容器内可完成 WebSocket 握手，返回 `HTTP/1.1 101 Switching Protocols`。
- `sh600000`、`sz000001` 可返回实时 Level1 字段，编码按 UTF-8 解析正常。
- 样本字段包括名称、昨收、今开、当前价、最高、最低、买一价、卖一价、成交量、成交额、买卖五档、日期、时间、状态。

落地建议：

- 不直接引入该 Rust 采集器或 CSV 落盘流程。
- 可借鉴其 WebSocket 端点、分片连接、Ping 保活、空闲重连、指数退避和连接错峰策略。
- 如当前实时快照轮询链路不稳定，可在 q-hunter 内实现轻量 Python WebSocket provider，将最新推送行情缓存为实时快照降级来源。
- 字段契约应收敛到现有实时行情 schema，并显式记录 `source=sina_ws`、更新时间、状态字段和 trailing empty field 处理。

限制：

- 只增强实时 Level1 行情，不提供日线、分钟线、资金流、公告、财务或估值数据。
- 不适合作为新增硬过滤条件来源。
- 若全市场订阅，需要先在 qh 连续观测连接稳定性、断线率、延迟和限流边界。

### wbsu2003/stock-scanner-mcp

`stock-scanner-mcp` 的主要价值是派生因子公式和异步并发包装思路，不是新数据源补强。

可借鉴的派生因子包括：

- MA。
- RSI。
- MACD。
- 布林带。
- ATR。
- 量比。
- 20 日波动率。

落地建议：

- AkShare 不应作为第一阶段硬依赖。
- 指标优先从 `daily_bars` 派生。
- 派生指标统一标记为 `derived_from_daily_bars`。
- 异步并发包装思路可借鉴，但不应绕过 q-hunter 现有数据源验真和字段契约流程。

### qilihei/StockAgent

`StockAgent` 的价值在统一数据源适配器、`daily_basic`、THS 板块映射、新闻多源采集、复盘因子。

可迁移方向：

- `daily_basic` 可用于补市值、股本、估值类字段，但依赖 Tushare token 或替代稳定接口。
- 新闻源可补事件覆盖，但只适合作软信号。
- THS 板块映射、龙虎榜、北向数据适合后续阶段探索。
- 复盘因子适合在基础数据稳定后做主题和情绪增强。

限制：

- 不能假设 THS、龙虎榜、北向或新闻源稳定。
- 不能在缺少 qh 验真和字段覆盖登记前进入硬过滤链路。
- `daily_basic` 类能力需要先解决稳定 token 或稳定替代来源。

## 优先级建议

### P0

1. 新浪、腾讯、东方财富实时快照降级 provider 化。
2. 东方财富个股资金流、概念资金流、市场宽度、业绩预告、财报预约完成 qh 验真与字段契约登记。
3. 将新浪 WebSocket 作为实时行情推送增强备选方案验证，不直接引入 Rust 采集器。

### P1

1. `daily_basic` 类市值、股本、估值补源，但需先解决稳定 token 或稳定 source。
2. 新闻事件覆盖采集，用于软信号和覆盖率增强。

### P2

1. 从 `daily_bars` 派生 RSI、ATR、布林带、量比、波动率等指标。
2. THS 板块、热股、连板等主题和复盘增强。

### P3

1. Level1 历史归档独立服务。

## 落地边界

1. 先做 qh 验真，再 provider 化，再字段契约登记，再进入候选或执行链路。
2. 第一阶段只接入稳定、低成本、可缓存的数据源。
3. 不把 AkShare 全量接口作为当前主链路依赖。
4. 不把 Rust Level1 服务作为当前主链路依赖。
5. 所有新增硬过滤条件必须先有 qh 稳定数据源和字段覆盖验证。
6. 新闻、复盘、主题热度类数据在第一阶段只能作为软信号或覆盖率补充，不能直接作为硬过滤条件。
7. 涉及资金流、财报预约、业绩预告等新增字段时，必须登记字段名称、原始来源、更新时间语义、缺失处理和缓存策略。

## 推荐实施顺序

1. 建立新浪、腾讯、东方财富实时快照 provider，并加入冷却降级策略。
2. 将新浪 WebSocket 端点纳入实时行情 provider 备选验证，先做小范围订阅和稳定性观测。
3. 对东方财富资金流、概念资金流、市场宽度、财报预约、业绩预告逐项补齐 qh 验真记录和字段契约。
4. 将可缓存、低成本、稳定接口接入候选链路或执行链路。
5. 在 `daily_bars` 稳定覆盖的基础上派生技术指标，明确标记 `derived_from_daily_bars`。
6. 后续再探索 `daily_basic`、新闻事件、THS、龙虎榜、北向、Level1 归档等增强方向。
