# 数据源升级编码落地计划：龙虎榜同源直连兜底与深交所公告补充

> 创建时间：2026-06-24
> 状态：已实现（历史专项计划）
> 2026-08-13 追记：本计划是历史专项，龙虎榜直连现已统一迁移到 `EastmoneyQuoteClient.fetch_datacenter_report()` 完整分页；下文固定 `pageNumber=1` 与 `_eastmoney_get_json` 是旧设计记录，不得作为当前实现指引。后续独立需求已启用 `index_rebalance`，并用白名单 host 恢复东财资金流/tick fallback；`northbound_flow` 仍为 DISABLED。

## 1. 背景上下文

近期 qh 现网巡检与数据源复测显示，当前真正需要处理的是两类“可改善但不能过度扩大”的问题：

1. **龙虎榜单源脆弱**：当前主链为 AkShare `stock_lhb_detail_em`，文档已确认 qh 可用，但它仍是单源，且属于 T-1 / 低频静态源，不适合进入高频热路径。
2. **公告事件分页不稳**：巨潮 CnInfo POST 主链可用，但全市场分页存在 pageSize 被忽略、后段分页 5xx / 非 JSON 等问题。

本轮当时确认北向资金和资金流不恢复；该结论对北向仍有效。资金流部分后来被 2026-08-12 qh host 级复测部分推翻：五个 push2/push2his host 保持禁用，但 `push2test/push2delay` 已用于 `money_flow_daily` gap-fill 与当日 tick fallback。

## 2. 必须遵守的边界

### 2.1 不得回引的已失效路径

以下路径已在 `docs/datasource/data-source-blocklist.md` 或本轮 qh 实测中确认不可用于生产主链，编码时不得重新接入：

- Eastmoney `ulist.np/get`：实时行情 / PE-PB，qh 曾 `RemoteDisconnected`，已从实时链路移除。
- Eastmoney `clist/get`：概念资金流 / 市场宽度，已下线。
- Eastmoney `fflow/kline/get`、`push2his...daykline/get`：个股资金流，已下线。
- Eastmoney `RPT_MUTUAL_STOCK_NORTHSTA`：北向日频统计，本轮 qh 返回 `success=false, code=9701`，不可用。
- Eastmoney `RPT_MUTUAL_HOLDSTOCKNORTH_STA`：仅季度低频持股，本轮最新 `TRADE_DATE=2026-03-31`，不能替代日频净流入。
- 雪球 `hsgt/top_list`：qh 持续 403。
- 雪球 screener `north_net_inflow`：接口可用但字段全为 0，不可作为北向替代源。
- 巨潮新参数 `column=szse_main;sse + securitiesCode/startDate/endDate`：qh HTTP 500，不能接入。
- AkShare `stock_news_em` / 新浪滚动新闻 / 东财快讯：新闻链路已下线，不恢复。

### 2.2 本计划的策略范围

本计划本身不修改 `northbound_flow` / `index_rebalance`。后续状态已发生变化：`northbound_flow` 因源退役为 DISABLED；`index_rebalance` 已由独立的 StockDB MCP 指数镜像需求恢复为 ENABLED。当前状态以 registry 和 `docs/common/architecture.md` 为准。

## 3. P0：龙虎榜 Eastmoney 直连兜底

### 3.1 目标

在 AkShare `stock_lhb_detail_em` 调用失败时，增加 Eastmoney `datacenter-web` 的 `RPT_DAILYBILLBOARD_DETAILS` 直连兜底，降低 AkShare 封装层异常导致龙虎榜整体不可用的风险。

### 3.2 正确定位

这不是独立替代源，而是**同源直连兜底**：AkShare 龙虎榜大概率底层也来自 Eastmoney 数据中心。该改动只能降低 AkShare wrapper 层风险，不能解决 Eastmoney 上游单点风险。

### 3.3 代码入口

- 修改文件：`app/services/data/akshare_market_flow_provider.py`
- 目标方法：`MarketFlowProvider.get_dragon_tiger(...)`
- 关联方法：`get_dragon_tiger_standardized(...)`

### 3.4 实现方案

1. 保留现有调用顺序：内存缓存 → 磁盘缓存 → 熔断判定 → AkShare `stock_lhb_detail_em`。
2. **复用现成基础设施，不要手写 requests**（评审查漏：基类已具备同款能力，`SectorProvider` 已用同一端点跑通）：
   - HTTP 走 `BaseAkshareProvider._eastmoney_get_json(url, params=..., referer="https://data.eastmoney.com/", timeout=15)`（已自带 `rate_limited` 限频 / `raise_for_status` / JSON object 校验，`akshare_provider_base.py:219`）。
   - 熔断复用模块级 `p0_datacenter_breaker`（或新增 `dragon_tiger_eastmoney_breaker`），范式对齐 `SectorProvider.get_performance_forecast` / `get_report_appointment`（`akshare_sector_provider.py`）：`is_open` 时跳过请求并降级、成功 `record_success()`、异常 `record_failure()`。
3. **触发条件（已确认口径：以下任一情况都触发 Eastmoney 同源兜底）**：
   - AkShare 抛异常（现有 `ERROR` 分支）；
   - `dragon_tiger_breaker.is_open` 提前 return 分支（这是 wrapper 层最该兜底的窗口，原计划遗漏）；
   - AkShare 返回空 `MISSING_DATA`（合法空也尝试 Eastmoney；兜底仍为空时按 §3.4.7 写 4h 短缓存，避免周末/节假日 4h 内反复请求）。
4. **历史设计（已被替代）**：当时拟经 `_eastmoney_get_json` 固定单页请求；当前生产实现统一调用 `EastmoneyQuoteClient.fetch_datacenter_report()` 并按 `result.pages/count` 翻页。以下请求块仅保留历史追溯：

```text
GET https://datacenter-web.eastmoney.com/api/data/v1/get
reportName=RPT_DAILYBILLBOARD_DETAILS
columns=ALL
source=WEB
client=WEB
sortColumns=TRADE_DATE,SECURITY_CODE
sortTypes=-1,1
pageSize=500
pageNumber=1  # 历史单页设计；当前禁止固定为 1
filter=(TRADE_DATE='YYYY-MM-DD')   # 单一交易日；方法内 td_plain 是 YYYYMMDD，需转回带横线格式
```

5. 字段映射 + **只构造映射后的列**（关键）：把 Eastmoney 命中行转成 DataFrame 时只保留下列映射列，**不要把 `columns=ALL` 原始列整体塞进 DataFrame**，避免 `净买额占总成交比` 一类列污染 `get_dragon_tiger_standardized` 的中文子串列匹配（其 `净` 列判定为“含净且(含买或含额)”，按列序后写覆盖）：
   - `SECURITY_CODE` → `代码`
   - `SECURITY_NAME_ABBR` → `名称`
   - `BILLBOARD_BUY_AMT` → `买入额`
   - `BILLBOARD_SELL_AMT` → `卖出额`
   - `BILLBOARD_NET_AMT` → `净买额`
   - `EXPLANATION` 或 `EXPLAIN` → `上榜原因`
   - `TRADE_DATE` → `日期`
   - 单位口径：RPT_DAILYBILLBOARD_DETAILS 即 AkShare 龙虎榜底层报表，金额单位大概率与 AkShare 一致，但验收必须做量纲抽样核对（见 §3.6），防止元 vs 万元偏差 1e4 倍静默污染策略阈值。
6. 成功后沿用并补全缓存 + 审计：
   - 内存缓存 key 仍为 `("dragon_tiger", td_plain)`，TTL 4h。
   - **Eastmoney 兜底成功结果也写磁盘缓存**（key 仍为 `dragon_tiger_{td_plain}`，7 天 TTL），与 AkShare 成功路径一致，保证盘后预热后盘中只读命中。
   - `query_info` 标注 `source="eastmoney_billboard_fallback"` 并打一条日志，用于度量兜底命中率（区分“AkShare 挂了但 Eastmoney 救回”与“双挂”）。
7. 失败时不要伪造空成功：
   - HTTP 非 200、JSON 解析失败、`rc != 0`（对齐现成范式，不用 `success=false`）、`result.data` 为空，均按 `MISSING_DATA` 返回并保留 `degrade_reason`；空结果写 4h 短缓存避免反复请求。
8. **盘中/盘后边界（分析结论硬约束）**：龙虎榜为 T-1 静态数据，兜底依赖盘后预热写入的 7 天磁盘缓存、盘中只读缓存；不得让 Eastmoney 兜底进入盘中高频热路径（`_call_with_retry` 单次 30s × 3 次，再叠加 Eastmoney 请求，盘中同步触发会拖慢板块龙头评分）。

### 3.5 qh 实测证据

本轮 qh 容器实测 `RPT_DAILYBILLBOARD_DETAILS`：

- 3/3 HTTP 200。
- 返回 `TRADE_DATE=2026-06-24` 当日数据。
- 延迟约 80–160ms。
- 不属于 blocklist 中已下线的 `ulist/clist/fflow/push2his`，也不是北向 `RPT_MUTUAL_*`。

### 3.6 验收方式

不新增测试文件。后续 agent 可用临时脚本或交互式 qh 容器验证：

- AkShare 正常时，行为与当前一致。
- 分别模拟 AkShare 异常 / 熔断打开 / 返回空 三个触发分支，Eastmoney 兜底均能返回非空数据，或在确无数据时返回 `MISSING_DATA` 而非伪造空成功。
- `get_dragon_tiger_standardized(...)` 能从兜底结果中解析出 `symbol/code/name/net_buy/buy_amount/sell_amount`。
- **量纲核对**：同一交易日 AkShare 与 Eastmoney 兜底的 `净买额/买入额/卖出额` 数量级一致（避免元 vs 万元偏差 1e4 倍静默污染 dragon_tiger 阈值）。
- 缓存命中后不再重复请求 Eastmoney；兜底成功结果已写磁盘缓存，且 `query_info.source="eastmoney_billboard_fallback"` 可用于命中率审计。

## 4. P1：深交所公告补充源

### 4.1 目标

在巨潮 CnInfo 全市场公告主链失败、分页异常或返回结果不足时，对深市公告增加 `www.szse.cn` 官方 API 补充源，提高 `announcement_event` / `regulatory_risk_suppression` 的深市覆盖率。

### 4.2 正确定位

这是**深市公告补充源**，不是巨潮全市场替代源：

- 正常情况下仍以 CnInfo 为主。
- SZSE API 只覆盖深市，不覆盖沪市。
- 它不同于 blocklist 中已否决的“巨潮新参数”路径；本计划使用的是深交所域名 `www.szse.cn` 下的独立接口。
- **同源重叠（须坦白）**：巨潮本身就是交易所指定披露平台，CnInfo 与 SZSE `annList` 实质高度同源。SZSE **不会带来巨潮没有的新公告**，只在巨潮 API 路径失败/分页截断时补齐深市后段缺口；定位等同 P0 的“同源兜底”，不应宣传为新增覆盖维度。

### 4.3 代码入口

建议新增：

- `app/services/data/szse_announcement_provider.py`

修改：

- `app/services/data/event_provider.py`
- 目标方法：`EventDataProvider.fetch_market_events(...)`

可参考：

- `app/services/data/cninfo_provider.py`
- `app/services/data/provider_base.py`
- `app/services/data/event_provider.py` 中 `RawEventItem`、`_make_fingerprint(...)`、`_classify_event(...)`

### 4.4 实现方案

1. 新增 `SzseAnnouncementProvider`，封装深交所公告查询；**自带内存缓存 + 独立熔断 + 显式 timeout**（参照 `cninfo_provider.py` 的 throttle / `timeout=15`，以及 `SectorProvider` 的熔断范式），不进盘中高频热路径。
2. 请求参数：

```text
POST https://www.szse.cn/api/disc/announcement/annList
Content-Type: application/json

{
  "stock": [],
  "seDate": ["YYYY-MM-DD", "YYYY-MM-DD"],
  "channelCode": ["listedNotice_disc"],
  "pageSize": 30,
  "pageNum": 1
}
```

请求头至少包含：

```text
User-Agent: Mozilla/5.0
Referer: https://www.szse.cn/disclosure/listed/notice/index.html
Accept: application/json,text/plain,*/*
```

3. 响应字段映射为 `RawEventItem`：
   - `secCode` → `symbol`：用 `_normalize_symbol_text` 归一化到 6 位；按深市主板/创业板（`0`/`3` 开头）过滤，多代码/空/B 股(`2`)/基金债券(`1xxxxx`) 有意丢弃。
   - `title` → `raw_text`
   - `publishTime` → `publish_time`（仅作展示/审计字段，**不参与指纹**）
   - `id` 或 `annId` → `extra.announcement_id`
   - `attachPath` → `source_url = https://disc.static.szse.cn/download{attachPath}`（注意 attachPath 前导斜杠，避免 `download//` 或缺斜杠）
   - `extra.source = "szse"`
   - **去重一致性（关键）**：`event_fingerprint` 必须用与 CnInfo 完全相同的公式 `_make_fingerprint(secCode, title, trade_date)`——第三参用 `trade_date`（不是 `publishTime`）；且 title 归一化要与 CnInfo 一致（CnInfo `isHLtitle:"true"`，标题可能含 `<em>` 高亮标签，SZSE 标题需去除同类标签后再算指纹），否则 md5 不一致导致去重失效、重复写入。
4. 在 `fetch_market_events(...)` 中集成（**已确认口径：针对深市分页截断 / DEGRADED 触发，而非仅 CnInfo 整体失败**）：
   - 先走现有 CnInfo 主链。
   - **不能只判 `result.available`**：CnInfo `_query_column` 遇异常会保留半截结果，DEGRADED 仍 `available=True`，沪市成功即整体可用、深市失败被掩盖。需检查 `result.query_info` 中的 `error_columns` / `empty_columns` / `pages_per_column`：当 `szse` 落在 `error_columns` / `empty_columns`，或 `pages_per_column["szse"]` 明显被截断（registry §7 记 szse 约第 24 页后服务端 5xx）时，触发 SZSE 补充。
   - CnInfo 整体不可用 / 结果为空时同样触发。
   - 若传入 `target_symbols`，只保留目标集合内的深市标的（`0`/`3` 开头）。
   - 合并时按 `event_fingerprint` 去重，避免与 CnInfo 同公告重复。
5. 翻页策略：
   - qh 实测单页 30 条，延迟约 1.0–1.4s。
   - 为避免拖慢盘后链路，默认最多取 3 页，且整体受 SZSE provider 的 timeout / 熔断保护。
   - 翻页失败时保留已获取结果，不把整个公告链路判死。

### 4.5 qh 实测证据

本轮 qh 容器实测 `www.szse.cn/api/disc/announcement/annList`：

- 3/3 HTTP 200。
- 单页返回 30 条。
- 返回字段包含 `id/title/publishTime/attachPath/secCode/secName/channelCode`。
- 延迟约 1.0–1.4s。
- ⚠️ **待验证（编码前必须 qh 确认）**：`channelCode=["listedNotice_disc"]` 是否覆盖监管问询 / 处罚 / 立案类披露——`regulatory_risk_suppression` 最依赖这类。若该频道只含普通上市公告，需追加确认监管类频道并一并纳入，否则补充源对最关键的 regulatory 语义帮助有限。

### 4.6 验收方式

不新增测试文件。后续 agent 可用临时脚本或 qh 容器验证：

- CnInfo 正常时，不触发 SZSE 补充。
- CnInfo 异常或返回空时，SZSE 补充能返回 `extra.source="szse"` 的事件。
- 传入 `target_symbols` 时，仅保留目标集合内的深市标的。
- 事件指纹去重有效，不重复写入同一公告。

## 5. 明确不做

### 5.1 不做北向资金恢复

原因：当前无免费、稳定、日频、标的级北向净流入源。`_get_northbound_from_eastmoney()` **已存在且返回 `UNAVAILABLE` 占位**（`akshare_market_flow_provider.py:276`），本轮保持该 UNAVAILABLE 占位不变、**不得填充真实抓取逻辑**；不得把雪球 screener 的 `north_net_inflow` 接入因子。

### 5.2 不做资金流恢复

原因：Eastmoney push2/push2his 资金流链路已被 qh 验证为不稳定并下线。保持 `get_stock_money_flow(...)`、`get_stock_money_flow_daily(...)`、`get_concept_money_flow(...)`、`get_market_breadth(...)` 的 `MISSING_DATA` 兼容返回。

### 5.3 不动实时行情、日线、分钟线

实时行情、日线 OHLCV、分钟线现有多源链路当前可运行，不属于本轮改造范围。

## 6. 文档更新要求

实现完成后只更新当前有效链路登记，不改 blocklist：

1. `docs/datasource/data-source-registry.md`
   - §6 龙虎榜：Fallback 补充“Eastmoney `RPT_DAILYBILLBOARD_DETAILS` 直连同源兜底（复用 `_eastmoney_get_json` + 熔断）；AkShare 异常 / 熔断开 / 返回空 时低频触发，盘后预热磁盘缓存、盘中只读”。
   - §7 公告事件：Fallback 补充“深市公告在 CnInfo szse 列失败 / 分页截断（DEGRADED）时可由 SZSE `annList` 补充；非新增覆盖、与巨潮同源”。
2. `docs/datasource/data-source-blocklist.md`
   - 不更新；本轮没有恢复任何已下线源。

## 7. 推荐实施顺序

1. 先做 P0：改动小，能先改善龙虎榜 wrapper 层单点风险。
2. 再做 P1：新增 provider，集成面更大，需重点控制触发条件和翻页上限。
3. 每项完成后在 qh 容器做临时验证，确认字段、缓存、去重和失败降级行为符合预期。
