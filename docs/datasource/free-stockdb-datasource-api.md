# free-stockdb / StockDB 本地 API 实测文档（qh + Windows bridge 环境）

> 更新时间：2026-09-16（新增 §1.7 全量 502/503 事故根因与编码/代理契约；本地链路恢复）
> 本地链路：qh `q_hunter_app` → Windows `gmtrade_bridge` → `stockdb.exe`；在线链路：qh 容器直连 StockDB MCP。
> q-hunter 不加载 `stockdb.pyd`，本地库与在线 MCP 使用独立 provider 和护栏。
> 当前状态：本地 StockDB qh 端到端探针健康；在线 MCP 组件当前可能为 `unknown/degraded` 或返回 `HTTP 403 Request denied by policy`。冷却与可观测性已在 qh 读回生效；组件事实不得伪报 healthy。全局页面把 unknown/degraded 归上游观察，blocked 仅在 `main_chain_fallback.protected=false` 时升级主链风险。
> **编码契约（2026-09-16 起强制）**：`stockdb.exe` HTTP 接口默认返回 **MessagePack**，bridge 必须显式带 `json=1` 请求 JSON，并对 MessagePack 保留兜底解析；StockDB 回环请求必须走**禁用代理**的独立 opener。详见 §1.7。

## 1. 实测结论总览

### 1.1 当前已接入主链的接口（实时可用性动态）

| 接口 | 用途 | qh 实测结果 | 接入判断 |
|---|---|---|---|
| bridge `GET /stockdb/health` | 探测 `stockdb.exe` 可用性 + 数据新鲜度 | ✅ 返回 `available` / `data_asof_date` / `trade_day_lag` / `freshness_status` | 已接入 bridge health 子状态与 daily-ops；只影响 StockDB 补源，不影响交易链路健康判断 |
| bridge `GET /stockdb/daily-bars` | 查询 free-stockdb **原始未复权**日线 | ✅ 样例 `600633` 返回日线；响应元数据 `source=stockdb`、`actual_adjust=none` | 已接入 `StockDBProvider.get_daily_bars()`；**仅补** GM 日线缺失的非价格字段 |
| bridge `GET /stockdb/share-info` | 从最近可用日K提取股本、估值、市值字段 | ✅ 样例 `600633` 返回 `total_share`、`float_share`、`pe_ttm`、`pb`、`total_mv`、`float_mv` | 单票诊断与兼容接口；批量补源优先走 batch |
| bridge `POST /stockdb/share-info/batch` | 批量股本/估值（≤200） | 代码已落地；按 symbol 返回 `ok/missing/error` 与 `requested/hit/missing/error/seconds` | `StockDBProvider.batch_get_share_info()` 默认一次批量请求；旧 bridge 自动回退**串行**逐票（`max_workers=1`） |
| bridge `GET /stockdb/daily-cross-section` | 全市场单日截面（P3-A） | ✅ 2026-07-26 实测：7516 行 / 3.5MB / 约 14s（`k1=fwd:000001,999999`） | `batch_get_share_info()` 在 ≥50 只且非交易时段时优先走截面，残差回退逐票批量 |
| bridge `GET /stockdb/adjust-factors` | 复权因子事件表（P3-B） | ✅ 实测 600633/600000/000001 分别 25/27/32 条，含 `cum/mult/div/give/trans` | 用于 Sina+GM 双失败时生成 hfq 整段同源兑底 |
| bridge `GET /stockdb/boards` | 板块镜像（P3-C） | ✅ 实测 1337 板块 / 1MB / 约 35ms（`cmd=get&t=板块*`） | 一次响应两个消费方：筛 `source=ths`+`type=concept` 修复 akshare THS 成分股断链；筛 `type=sw_1` 作为 `get_industry_board_map()` 申万一级主路径 |
| 在线 MCP `get_ticks` + Eastmoney `stock/details/get` | 盘中稀疏 tick 快照 | MCP 当前可能 `policy_denied`；Eastmoney 仅支持当日逐笔，qh 已读回客户端成功与协调器 fresh 产出 | 已经 `TickDataCoordinator → ITickProvider` 接入 4 个 tick 策略；协调器 300 次/周期、72000 次/日、TTL 90/120s、远程窗口预算 25s、预取 4 线程；MCP provider 另有 2880 次/日独立预算；15 分钟门禁、generation 轮转、失败域/source cooldown 保持，不进入实时行情主链、不落生产表 |

### 1.2 当前可用但未接入主链的能力

| 能力 | free-stockdb 支持情况 | 当前判断 |
|---|---|---|
| 1 分钟线历史数据 | 底层表 `分钟k`；bridge `GET /stockdb/minute-bars` 原始 1m | **可读初验通过、正式验收未过**：`MINUTE_FALLBACK=true` / `MINUTE_WRITE=false`；shadow **仅手动** observe skill/API；覆盖率 <99% 时不得写库 |
| 股票代码列表 / 退市股票 | `股票代码`、`退市*` 可查询完整股票列表与退市标的 | 当前主 universe 严格限定沪深主板，且上市日期不来自 StockDB；暂不接入主筛选链 |
| 官方 SDK 内存 qfq/hfq | SDK 读原始 `日k` 后按 `fq` 在内存复权 | 不得加载 `stockdb.pyd` 到交易 bridge 进程；但复权**算法**已由 bridge/q-hunter 纯 Python 实现（见 2.7） |
| `zb` 技术指标计算 | 依赖本地二进制扩展 `zb_core` | **不接入**；无法跨机调用，q-hunter 已有自算逻辑 |
| 实时换手率辅助 | 可通过 `float_share` 辅助计算 | 当前未证明实时链路真实消费；不作为已启用效果宣传 |

### 1.3 总体判断

1. 本地 free-stockdb 继续作为历史行情、股本估值和板块补源，不替代实时行情或交易事实源。
2. 在线 MCP 的非 tick 维度采用盘后镜像消费；`index_constituent_events` 已成为 `index_rebalance` 的真实事件输入。能力接入状态与上游实时可用性必须分开报告。
3. 在线 MCP tick 是唯一盘中直连例外，只允许通过 `TickDataCoordinator` 稀疏消费；policy_denied 等明确阻断进入 source cooldown，失败只影响 4 个 tick 策略。
4. StockDB 日线固定为原始未复权；`turnover` 为百分数，写入 `turnover_rate` 前必须除以 100。
5. 本地库不提供已验证 `listed_date`；在线 MCP `get_all_securities/get_security_info.start_date` 只补空，不覆盖 GM。
6. 本地通配只支持尾部前缀；能力判断和实时可用性均以 qh 端到端实测为准，observe HTTP 200 不代表 MCP healthy。

### 1.4 v0.2.1"全量数据"升级核查（2026-07-30，qh + Windows 双端实测）

> 背景：上游 07-23 宣称"重大功能更新：支持全量数据——行情,财务,期货,指数,因子,ticks,实时"（47 个 JoinQuant 风格 API，文档 `a.123128.xyz/docs`）。本节记录实测结论，防止误判为本地新增数据。
> ⚠️ 本节记录 2026-07-30 早间历史结论；第 3、4 条已被 §1.5 和 2026-08-02 落地状态覆盖，不代表当前接入边界。

1. **本地库无任何新表**。Windows 侧 22 张候选表探测（含 `tick/资金流/龙虎榜/竞价/估值/指数权重/融资融券` 等）：可读表仍只有 `日k/分钟k/复权/板块/股票代码/退市`。v0.2.1 更新只改了 `stockdb.pyd`，`数据更新.exe` 同步范围不变。
2. **47 个新 API 全部是 `stockdb.pyd` 内置的在线转发**（目标 `a.123128.xyz` / MCP `8.138.149.215:7898`）。官方示例 `sdk_test.py` 明确把 tick、财务标注为"(在线)"。
3. qh 容器直测在线 MCP（36 工具）：`get_money_flow`（日频资金流，T-1 新鲜）、`get_billboard_list`（T 日龙虎榜）、`get_index_weights`（月度权重）、`get_call_auction`（竞价含五档）真实可用、延迟 <1.3s；但 `get_ticks`/`get_last_tick`/`get_valuation` 用文档自带示例参数也一律返回"请求参数错误"（tick 事实不可用）；探测约 15 次后即命中"测试期超2000次"共享额度。
4. **当时结论（已失效）**：在线 API 全面禁入、4 个 tick 策略冻结；当前已改为“非 tick 镜像消费 + tick 协调器受控直连”。
5. 升级操作本身有暂时性回归：解压覆盖后引擎处于重同步/压实期，qh 经 bridge 全部查询 503 约 15 分钟，随后自愈（daily-bars 70ms、5 探针 ok、lag=0、1337 板块）。后续升级应在盘后执行并预留恢复窗口。

### 1.5 在线 MCP 晚间复测（2026-07-30 22:10–23:15，历史能力证据）

> 上游 07-27 公告"全功能 mcp 免费使用"后重测。关键结论（tick 可用、valuation 仅单日快照、`get_fundamentals(valuation)` 多代码可用、money_flow/security_info 可用）已在 qh 容器（`q_hunter_app` 直连 MCP）逐项复测一致，证明接口能力和字段契约；**该历史成功不代表 08-04 当前可用性**。完整实测矩阵与落地方案见 `docs/harness/stockdb-mcp-integration-plan-20260730.md`。

1. **tick 已可用**（推翻 §1.4 第 3 条）：`get_last_tick('000001')` 返回 20260730 15:30 收盘快照；`get_ticks(count=3, end_dt=...)` 返回真实历史逐笔快照。tick 为盘后 15:00 更新的历史数据，不是盘中实时流。
2. MCP 工具数 36 → **40**（新增 `stockdb_run_query`/`stockdb_list_query_tables` 等）；`get_money_flow`/`get_mtss`/`get_billboard_list`/`get_call_auction`/`get_index_weights`/`get_index_stocks`/`get_security_info`（含真实 `start_date` 上市日期）/`get_all_securities`（全市场 622KB 单次）/`get_industry`（聚宽+申万三级+证监会）/`get_extras(is_st)` 均实测可用。
3. 仍受限：`get_valuation` 为"退化可用"——仅 `count=1` 单日快照可返回 9 字段，`count≥2`/日期区间报"请求参数错误"、多代码丢行；估值批量/历史的**正确路径是 `get_fundamentals(table=valuation)`**（多代码 `in_` + `date`，14 字段含 `ps_ratio`/`turnover_ratio`/`pe_ratio_lyr`，code 必须带 `.XSHE/.XSHG` 后缀，裸代码返回空）。`security_list` ≥2 个代码触发"宽带限制批量请求"（事实单代码/次，`get_fundamentals` 的 `in_` 过滤不受此限）；MCP 参数校验要求 list 形态。
4. **稳定性警示**：22:14–22:37 全部工具持续 500 约 23 分钟后自愈；本轮约 45 次调用未再触发 2000 次额度报错。
5. **口径修订**：在线 MCP 由“全面禁入”改为“受控接入”。非 tick 维度仅允许盘后镜像；2026-08-02 起 tick 允许作为盘中稀疏直连例外，但必须经过 `TickDataCoordinator`，禁止全市场无界逐票扫描或替换现有 provider base_url。

### 1.6 08-04 本地架构升级与在线 MCP 故障边界

1. 上游公告的多数据库/多数据源、私有 `rd.set` 本地缓存、日线/分钟/tick/财务按需更新、热更新、分区存储与定时同步属于新版 **本地 StockDB** 能力；q-hunter 当前仍通过 bridge 既有只读契约访问，不直接接管 `rd.set/mydb`，也不据公告自行放开并发。
2. 08-04 11:57 qh 读回本地链：`data_asof_date=20260803`、5/5 探针成功，日线约 0.049 秒，批量股本 4/4 命中。升级未破坏现有 bridge 消费边界。
3. 同期在线 MCP 新进程 `initialize` 返回 HTTP 403，`get_ticks` 连续 3 次 `policy_denied`；该地址、协议、provider 与本地 `stockdb.exe` 完全独立，禁止把在线故障归因于本地升级。
4. 当前生产裁决保持“本地 StockDB 继续稳定补源 + 在线 MCP 受控降级”：policy_denied 独立 domain 冷却，镜像首拒即停，tick 使用 source cooldown；上游恢复后再通过 qh 受控探针和持久状态读回确认，不切换为本地双写镜像。

### 1.7 2026-09-16 全量 502/503 事故：默认编码变 MessagePack + bridge 代理污染

**现象**：`/stockdb/daily-bars`、`/stockdb/share-info`、`/stockdb/boards` 全部失败，而 `/stockdb/health` 仍返回 `available=true`。失败码在两种形态间摆动：`502 stockdb returned non-json payload` 与 `503 stockdb unavailable: ... WinError 10061 / timed out`。同一时刻在 Windows 上直接请求 `127.0.0.1:7899` 一切正常。

**根因一（数据面，主因）：上游把 HTTP 默认输出从 JSON 改成了 MessagePack。**

```text
GET /?cmd=vals&t=日k&k1=key:600633&k2=fwd:20260701,20260710
→ Content-Type: application/x-msgpack   （默认）
GET /?cmd=vals&t=日k&k1=key:600633&k2=fwd:20260701,20260710&json=1
→ Content-Type: application/json; charset=utf-8   （同一查询 2561 字节 msgpack → 2892 字节 JSON）
```

| 探测项 | 实测结论 |
|---|---|
| `Accept` 头协商（`application/json` / `*/*` / `text/html`） | **无效**，一律返回 msgpack |
| `fmt=json` / `format=json` / `out=json` / `output=json` / `enc=json` / `ret=json` / `as_json=1` / `datatype=json` | **无效**，一律返回 msgpack |
| `json=1` / `json=true` | **有效**，返回 `application/json; charset=utf-8` |
| `json=0` / `json=false` / `json=yes` / `json=2` | 无效，返回 msgpack |
| `cmd=help` / `info` / `version` / `json`，路径 `/json` `/docs` `/openapi.json` | HTTP 400（无内省接口） |
| 参数写法 `cmd=get&t=日k:600633:20260710`（官方 `http_api.py` 写法） | 同样返回 msgpack |

⚠️ 官方示例 `stockdb\调用方式\http\http_api.py` 里 `requests.get(...).json()` 现在会直接抛异常——**该示例已过期**，说明「默认 JSON」是上游历史行为，变更未公告。

**根因二（网络面，放大器）：bridge 进程级全局 opener 固化了系统代理。**

`urllib.request.urlopen` 使用进程级 `_opener`，首次调用时构建并**永久缓存** `ProxyHandler` 读到的系统代理。bridge 进程启动时系统代理（clash `127.0.0.1:7890`）处于开启状态，该代理被固化；此后代理关闭也不会失效——`proxy_bypass()` 在 `ProxyEnable=0` 时直接返回 0（不再看 `ProxyOverride`），于是回环请求 `127.0.0.1:7899` 被转发到已停止的代理端口。

| 证据 | 观测 |
|---|---|
| 请求进行中抓 PID 出站连接 | `127.0.0.1:xxxxx → 127.0.0.1:7890 SYN_SENT`（仅 StockDB 请求期间出现，空闲期消失） |
| 同参数从新进程直连 | 5/5 成功，14–31ms，`Content-Type: application/x-msgpack` |
| 同参数经 bridge | 5/5 失败，稳定 2.06s（SYN 重传后失败） |
| 注册表 | `ProxyServer=127.0.0.1:7890`、`ProxyEnable=0`、`ProxyOverride=localhost;127.*;...` |

两种失败码因此可解释：代理在线时请求被代理转发成功、拿回 msgpack → `502 non-json`；代理离线时连不上代理端口 → `503`。

**修复（`gmtrade_bridge/main.py`）**

1. `_stockdb_get_payload()` 固定附带 `json=1`，不再依赖上游默认编码；参数名可用 `STOCKDB_JSON_PARAM` / `STOCKDB_JSON_PARAM_VALUE` 覆盖。
2. `_decode_stockdb_payload()` 按 `Content-Type` 分派：声明 msgpack 走 MessagePack，否则走 JSON；任一方失败自动用另一种格式重试一次。新增 `gmtrade_bridge/stockdb_codec.py`（纯标准库 MessagePack 解码器）承担兜底。
3. `_stockdb_opener()` 提供**显式禁用代理**的独立 opener，StockDB 回环请求全部改走它，不再受系统代理状态影响（`ProxyHandler({})` 由 `build_opener` 丢弃后即为直连语义）。
4. 502/503 详情补齐现场信息：`content_type` / `bytes` / `head_hex` / `url`，避免再次出现「只有一句 non-json payload」无法定位的情况。
5. `/stockdb/health`（detail）新增 `data_probe_ok`、`data_probe_error_count`、`data_probe_note`。

**告警口径（必须遵守）**：`available` 只代表 `127.0.0.1:7899` TCP 可达，**不得**作为数据可用性判据。数据面健康判据为 `data_probe_ok=true`；`available=true && data_probe_ok=false`（同时 `freshness_status="unknown"`、`data_asof_date=null`）即本次事故形态——端口通、数据面全挂，此时所有 `/stockdb/*` 数据路由必然失败。

**回归测试**：`tests/test_stockdb_bridge_payload.py`（16 例，含真实样本夹具 `tests/fixtures/stockdb_payload_samples.json`，由 `gmtrade_bridge/scripts/capture_stockdb_fixtures.py` 抓取）。其中两例显式复现并锁定代理机制：默认 opener 在代理环境变量指向死端口时对回环 URL 失败，StockDB 专用 opener 成功。

**配套加固（2026-09-16 收尾）**

1. **启动脚本就绪校验**（`gmtrade_bridge/scripts/start_gm_api_bridge.ps1` → `Wait-StockDbQuery`）：原写法用**不带 `json=1`** 的 `Invoke-RestMethod`，只判断「未抛异常」。实测该写法在 msgpack 下会**空转通过**——PowerShell 把二进制体当 `String` 返回且不报错，因此对编码回退毫无甄别力。现改为显式带 `json=1`，并断言返回必须是「非空数组且首行含 `code` 字段」，失败原因写入启动日志。三种情形实测：msgpack（旧写法 `True`、新写法 `False` 且原因 `payload is not a row array (got String)`）、健康数据面 `True`。该函数只影响一行 WARN 日志，**不阻断** bridge 启动。
2. **qh 横幅判据**（`app/services/display_status.py`）：`local_stockdb` 状态纳入 `data_probe_ok` —— `available=true && data_probe_ok=false` 由原来的 `degraded` 改为 `blocked`（`reason_code=local_stockdb_data_probe_failed`），消除本次事故中「横幅只显示 degraded」的乐观误判。老版本 bridge 不返回该字段（`None`）时按未知处理，不误判。回归测试 `tests/test_display_status_stockdb_probe.py`（6 例）。
3. **消费侧无需改动**：qh `stockdb_provider.py` 的熔断自愈（仅 `503` 触发冷却，默认 300s；冷却到期放一个半开探针，探针不再 503 即关闭）在 bridge 恢复后自动退出，最长等一个 cooldown，无需人工干预或重启 qh。

**线上读回（2026-09-16 23:0x，bridge 重启后）**

| 路由 | 结果 |
|---|---|
| `/stockdb/health` | `available=true`、`data_probe_ok=true`、`data_probe_error_count=0`、`data_asof_date=20260916`、`trade_day_lag=0`、`freshness_status=fresh`、5/5 探针 `ok` |
| `/stockdb/daily-bars` `600633` `20260701–0710` | HTTP 200，rows=8，0.037s |
| `/stockdb/share-info` `600633` `20260710` | HTTP 200，`total_share=1268074472`、`pe_ttm=22.67`、`pb=1.31`，0.039s |
| `/stockdb/minute-bars` `600633` `20260710` | HTTP 200，rows=241，0.090s |
| `/stockdb/adjust-factors` `600633` | HTTP 200，rows=25，0.069s |
| `/stockdb/boards` | HTTP 200，rows=1337（`ths=978` / `sw=359`），0.339s |
| `/stockdb/daily-cross-section` `20260724` | HTTP 200，rows=7516、`mismatched_date_rows=0`、`seconds=0.359`（消息面 2.68MB JSON） |

同时经 `192.168.100.188:4400`（容器实际访问路径）复测 daily-bars / share-info 均 HTTP 200。

**结论**：数据面本身始终是新鲜的（`data_asof_date=20260916`），本次故障 100% 是 bridge 侧「编码假设 + 代理污染」导致，与上游数据可用性无关；不得把该事故归因于 StockDB 数据陈旧或在线 MCP 故障。

**运维注意**：bridge 的全局 opener 是进程级状态，**修复后必须重启 bridge 进程**才能清掉已固化的代理。`gmtrade_bridge/scripts/restart_bridge_uvicorn.cmd` 只重启 bridge（不动 Goldminer3 / stockdb.exe / gm_api_agent），可从计划任务或普通 cmd 调用。排障脚本：`gmtrade_bridge/scripts/probe_stockdb_raw.py`（原始字节/编码）、`probe_stockdb_format_matrix.py`（编码矩阵与 `json=1` 覆盖）。

---

## 2. 接口明细

### 2.1 StockDB 健康检查 `/stockdb/health`
#### 请求地址

```http
GET http://<gmtrade_bridge_host>:4400/stockdb/health
Authorization: Bearer <GMTRADE_BRIDGE_BEARER_TOKEN>
```

bridge 内部探测：

```text
socket connect 127.0.0.1:7899
```

#### 返回示例

```json
{
  "available": true,
  "host": "127.0.0.1",
  "port": 7899,
  "data_asof_date": "20260710",
  "trade_day_lag": 1,
  "freshness_status": "fresh",
  "data_probe_ok": true,
  "data_probe_error_count": 0,
  "probe_symbols": ["600000", "600519", "000001", "601318", "000858"],
  "checked_at": "2026-07-13T10:00:00+08:00",
  "socket_cache_hit": false,
  "freshness_cache_hit": false
}
```

`freshness_status`：`fresh`（lag≤1）/ `acceptable`（lag=2）/ `stale`（lag>2）/ `unknown` / `unavailable`。

`available` vs `data_probe_ok`（2026-09-16 新增）：

| 字段 | 语义 | 判据 |
|---|---|---|
| `available` | 仅 TCP 端口可达（0.2s socket 探测，5s TTL 缓存） | `127.0.0.1:7899` 能建立连接 |
| `data_probe_ok` | 数据面可用（5 个探针票逐票查询成功） | `probe_results[].status == "ok"` 全部成立 |
| `data_probe_error_count` | 探针失败票数（error/missing 均计入） | 0 为健康 |
| `freshness_status` | 数据新鲜度；数据面全挂时为 `unknown` | 见 §1.7 告警口径 |

**禁止**用 `available=true` 推断数据可用；`available=true && data_probe_ok=false` 就是「端口通但数据面挂」。

#### qh 实测结论

- 2026-07-03，`q_hunter_app` 通过 `/api/bridge/health` 读取到 `stockdb.available=true`。
- 直接从容器访问 bridge `/stockdb/health` 返回 HTTP 200。
- bridge 主 `/health` 仅嵌入轻量 socket 可用性；完整新鲜度只在 `/stockdb/health` 计算并短 TTL 缓存，避免拖慢交易健康检查。
- daily-ops：端口可达但 `trade_day_lag > 2` 时报告数据陈旧风险。

#### 接入建议

- 作为 StockDB 补源可用性 + 新鲜度探针。
- 失败时只标记 StockDB 补源降级，不得判定 gmtrade bridge 交易、账户、实时行情链路不可用。

---

### 2.2 日线查询 `/stockdb/daily-bars`

#### 请求地址

```http
GET http://<gmtrade_bridge_host>:4400/stockdb/daily-bars?symbol=600633&start_date=20260701&end_date=20260703
Authorization: Bearer <GMTRADE_BRIDGE_BEARER_TOKEN>
```

bridge 内部调用 free-stockdb HTTP 服务：

```text
GET http://127.0.0.1:7899/?cmd=vals&t=日k&k1=key:600633&k2=fwd:20260701,20260703
```

> 说明：底层 `日k` 自 2026-07-01 起保存**原始未复权**数据；官方 SDK 才在读取后按 `fq` 做内存复权。q-hunter bridge **不**做内存复权。

#### 参数

| 参数 | 必选 | 说明 |
|---|---|---|
| `symbol` | 是 | 6 位股票代码；bridge 会归一化 `SHSE.600633` / `600633` 到 `600633` |
| `start_date` | 是 | `YYYYMMDD` |
| `end_date` | 是 | `YYYYMMDD`，需不早于 `start_date` |

#### 返回结构（2026-07-13 起）

```json
{
  "source": "stockdb",
  "actual_adjust": "none",
  "symbol": "600633",
  "start_date": "20260701",
  "end_date": "20260703",
  "rows": 2,
  "items": [ { "...": "原始日k字段" } ]
}
```

`items[]` 实测字段包括：

```text
amount, amplitude, close, code, date, float_mv, float_share,
high, is_st, low, name, open, pb, pct_chg, pe_ttm,
pre_close, total_mv, total_share, turnover, vol_ratio, volume
```

#### q-hunter 字段映射

| free-stockdb 字段 | q-hunter 字段 | 当前消费状态 |
|---|---|---|
| `turnover` | `turnover_rate` | 已消费；原始百分数 **固定 /100** 后写入小数比例 |
| `pct_chg` | `pct_change` | 已消费；仅补 GM 日线缺失字段 |
| `amplitude` | `amplitude` | 已消费；仅补 GM 日线缺失字段 |
| `open/high/low/close/volume/amount` | 同名字段 | **不作为完整价格 fallback**；Provider 仅对 `none/raw` 请求返回，且标注 `actual_adjust=none` |
| `total_share/float_share/pe_ttm/pb` | 股本 / 估值字段 | 通过 `/stockdb/share-info` 消费，不由日线价格 fallback 直接落库 |

#### qh 实测结论

- 2026-07-03 / 2026-07-13，样例 `600633` 可返回截至上游最新交易日的日线。
- 返回字段完整包含换手率、涨跌幅、振幅、股本、PE/PB。
- q-hunter `StockDBProvider` 把 `turnover` 归一为小数比例；**不再**声明 `actual_adjust=qfq`。
- `_enrich_daily_fields_with_stockdb()` 按 `adjust=none` 请求，仅按日期 join 补空 `turnover_rate/amplitude/pct_change`，不覆盖已有 OHLCV。

#### 接入建议

- 当前只用于 `akshare_bars_provider.py` 中 GM fallback 日线的非价格字段补全。
- 不得在 Sina/AkShare 和 GM 都失败时直接返回 StockDB 完整 OHLCV 作为价格主链。

---

### 2.3 股本估值查询 `/stockdb/share-info`

#### 请求地址

```http
GET http://<gmtrade_bridge_host>:4400/stockdb/share-info?symbol=600633&trade_date=20260703
Authorization: Bearer <GMTRADE_BRIDGE_BEARER_TOKEN>
```

#### 参数

| 参数 | 必选 | 说明 |
|---|---|---|
| `symbol` | 是 | 6 位股票代码 |
| `trade_date` | 是 | `YYYYMMDD`；当日无数据时 bridge 向前回看 31 天取最近可用日K |

#### 返回示例

```json
{
  "symbol": "600633",
  "trade_date": "20260703",
  "total_share": 1234567890,
  "float_share": 987654321,
  "total_mv": 123.45,
  "float_mv": 98.76,
  "pe_ttm": 12.34,
  "pb": 1.23,
  "is_st": false,
  "pre_close": 8.66,
  "source": "stockdb"
}
```

#### q-hunter 字段映射

| free-stockdb 字段 | q-hunter 字段 | 当前消费位置 |
|---|---|---|
| `total_share` | `total_shares` | `security_instruments.total_shares`、`daily_basic_snapshots.total_shares` |
| `float_share` | `float_shares` | `security_instruments.float_shares`、`daily_basic_snapshots.float_shares` |
| `pe_ttm` | `pe_ttm` | `daily_basic_snapshots.pe_ttm` |
| `pb` | `pb` | `daily_basic_snapshots.pb` |
| `total_mv/float_mv` | 暂不落库 | 仅作为后续校验候选字段 |
| `is_st` | 暂不作为主 ST 来源 | 主链仍依赖现有股票列表 / 名称过滤 |
| `pre_close` | 暂不落库 | 后续可作为前收校验候选 |

#### qh 实测结论

- 2026-07-03，样例 `600633` 返回股本、PE、PB、市值字段。
- 单票接口保留作兼容与诊断；生产补源优先 `POST /stockdb/share-info/batch`。

#### 接入建议

- 可作为本地优先补源，先于雪球 screener 补 `daily_basic_snapshots` 中 PE/PB/股本字段。
- 可用于 `security_instruments` 中 `total_shares` / `float_shares` 缺失行补空。
- 不提供 `ps_ttm`；`ps_ttm` 仍只能来自雪球 screener 等其他来源。
- 不提供 `listed_date`；不得用于上市天数过滤。

---

### 2.4 批量股本估值 `/stockdb/share-info/batch`

#### 请求

```http
POST http://<gmtrade_bridge_host>:4400/stockdb/share-info/batch
Authorization: Bearer <GMTRADE_BRIDGE_BEARER_TOKEN>
Content-Type: application/json

{
  "symbols": ["600633", "600000", "000001"],
  "trade_date": "20260710"
}
```

| 约束 | 说明 |
|---|---|
| 单次上限 | 200 只（`STOCKDB_BATCH_MAX_SYMBOLS`） |
| 并发 | 串行：`STOCKDB_BATCH_MAX_WORKERS` 默认 **1**，且所有 stockdb 请求共用一把进程级锁（`_STOCKDB_REQUEST_LOCK`）。原生 `stockdb.exe` 在并发查询下可能阻塞整个进程，因此不放大并发；**不**加载 `stockdb.pyd` |
| 失败语义 | 单票 `missing/error` 不使整批失败 |

#### 返回摘要字段

`requested` / `hit` / `missing` / `error` / `seconds` / `items[symbol].status`

#### 接入建议

- `StockDBProvider.batch_get_share_info()` 一次 HTTP 批量请求；若旧 bridge 无该路由（404/405）则回退逐票，且回退路径同样强制 `max_workers=1`。
- backfill 摘要记录 `stockdb_requested/hit/missing/error/seconds/mode`。

---

### 2.5 分钟线影子 `/stockdb/minute-bars`（experimental）

#### 请求

```http
GET http://<gmtrade_bridge_host>:4400/stockdb/minute-bars?symbol=600633&start_date=20260710&end_date=20260710
Authorization: Bearer <GMTRADE_BRIDGE_BEARER_TOKEN>
```

bridge 内部：

```text
GET http://127.0.0.1:7899/?cmd=vals&t=分钟k&k1=key:600633&k2=fwd:20260710000000,20260710235959
```

#### 返回元数据

`source=stockdb`、`actual_adjust=none`、`frequency=1m`、`rows`、`data_asof_date`、`lane=experimental/shadow`

#### 接入边界

- 仅 `STOCKDB_MINUTE_FALLBACK_ENABLED=true` 时可调用 `StockDBProvider.get_minute_bars()`。
- 首期只读原始 1m；5m/15m/30m/60m 由 q-hunter 已验证聚合逻辑生成，不信任 SDK 聚合覆盖缓存。
- 不进入 `RealtimeMarketDataProvider` 盘中链路；未通过 5 日影子验收前不得写 `minute_bars`。

---

### 2.6 全市场单日截面 `/stockdb/daily-cross-section`（P3-A）

```http
GET http://<gmtrade_bridge_host>:4400/stockdb/daily-cross-section?trade_date=20260724
```

bridge 内部：

```text
GET http://127.0.0.1:7899/?cmd=vals&t=日k&k1=fwd:000001,999999&k2=fwd:20260724,20260724
```

| 项 | 说明 |
|---|---|
| 实测规模 | 7516 行 / 3493408 bytes / 14.4s（2026-07-26） |
| 字段裁剪 | 引擎**忽略**字段投影参数（`f/fields/get/sel/cols` 均返回全量，bytes_ratio=1.0），因此裁剪在 bridge 侧完成 |
| 交易时段护栏 | 默认拒绝 09:15–15:02 CST 请求（409），`allow_trading_hours=true` 可覆盖；`STOCKDB_HEAVY_TRADING_GUARD=false` 关闭 |
| 并发 | 与 batch 共用 `_STOCKDB_BATCH_LOCK`，并发请求返回 429 |
| 客户端 | `StockDBProvider.get_cached_daily_cross_section()` 进程级缓存（成功 30min / 失败 5min） |

实测证据：bridge `/health` p95 在 14s 重查询期间为 26.5ms（基线 411.9ms），无错误，交易进程未受影响。

---

### 2.7 复权因子 `/stockdb/adjust-factors`（P3-B）

```http
GET http://<gmtrade_bridge_host>:4400/stockdb/adjust-factors?symbol=600633
```

bridge 内部：`cmd=get&t=复权&k1=key:600633&k2=fwd:19900101,29991231&json=1`，返回
`["复权:600633:20260612", {div, give, trans, mult, cum}]` 形态的事件列表。

**口径（与上游 SDK `_apply_fq_in_memory` 一致）**：

```text
hfq = raw × cum_current
qfq = raw ÷ (cum_latest / cum_current)
cum_current = 最后一个 date ≤ 当前交易日的 cum（无则 1.0）
四舍五入：1/5 开头取 3 位，其余取 2 位
```

**跨源验证（2026-07-26 qh 容器内）**：StockDB hfq / Sina hfq 为每标的常数：

| symbol | 20250619 | 20250620 | 20250623 |
|---|---|---|---|
| 600633 | 0.667313 | 0.667365 | 0.667330 |
| 600000 | 0.768055 | 0.768083 | 0.768098 |
| 000001 | 0.894983 | 0.894984 | 0.894985 |

结论：口径可解释（收益率序列一致），但**绝对基准不同**。因此：

1. 仅在 Sina 与 GM 双失败时整段同源兑底（`allow_price_fallback=True` 只在全区间拉取路径传入）。
2. 增量补洞路径**不**开启兑底，避免与已缓存的 Sina 序列逐日混拼。
3. 兑底结果返回 `DEGRADED` 且 `query_info.stockdb_price_fallback=True`，**不写磁盘缓存、不写 `daily_bars`**。

---

### 2.8 板块镜像 `/stockdb/boards`（P3-C）

```http
GET http://<gmtrade_bridge_host>:4400/stockdb/boards
```

bridge 内部：`cmd=get&t=板块*`（尾部前缀通配）。实测 1337 板块 / 1082090 bytes / 31–38ms。

单板块结构：

```json
["板块:概念_2026一季报预增:309265.TI",
 {"code": "309265.TI", "name": "2026一季报预增", "source": "ths",
  "type": "concept", "group": "特色指数列表", "category": "概念",
  "symbols": ["000061", "000062", "..."]}]
```

| 项 | 说明 |
|---|---|
| 接入原因 | akshare 1.18.53 已移除 `stock_board_concept_cons_ths`，`get_ths_sector_map()` 现网恒返回 UNAVAILABLE |
| 双消费方 | 同一份响应服务两个互不混用的口径：概念（`source=ths` + `type=concept`）与申万一级（`type=sw_1`）。一次请求，两套映射 |
| 过滤（概念口径） | 只保留 `source=ths` + `type=concept`（978 个），不把申万行业板块（359 个，`sw_1/2/3`）混入 `ths_concept` 语义；再按名称剔除市场准入/指数成分类非题材名单（`融资融券`/`沪股通`/`深股通`/`富时罗素概念`）→ **974 个**。不用成分数阈值，因为 >500 阈值会连带剔除人工智能/芯片概念/军工等真实题材 |
| 过滤（申万口径） | `get_industry_board_map()` 取 `type=sw_1`，并传 `exclude_names=frozenset()`——非题材名单是概念口径的过滤器，行业口径不适用 |
| 申万实测（2026-07-30 qh） | `type` 分布 `sw_1=28 / sw_2=104 / sw_3=227`（合计 359）。**一级为 28 个，属 2014 版申万口径**，不是 2021 版的 31 个一级行业（缺 环保 / 美容护理 / 煤炭石油石化拆分等）。覆盖 5011 只，占生产票池 5546 的 **90.3%** |
| 申万覆盖缺口 | 未覆盖 537 只：**330 只为北交所**（`920xxx`，上游申万板块不含北交所）；其余 207 只为主板/创业板/科创板，含退市与 `*ST`，以及被 2021 版申万改归到新一级行业的环保类标的（中原环保 / 兴蓉环境 / 渤海股份 等）。剔除北交所后覆盖率约 **96%** |
| 申万多归属 | 实测 15 只票同挂两个一级板块（均涉及`采掘`，如 `000629 ['采掘','钢铁']`）。`symbol_to_industry` 按板块名排序取首个，保证同一份镜像多次构建可复现；只数记入 `query_info.multi_assigned_count` |
| 缓存 | 概念用静态键 `ths_sector_map_stockdb_v1`；申万用 `industry_board_map_stockdb_sw_l1_v1`（TTL 24h）。两者与 BaoStock 口径的 `industry_board_map` 各自独立，保证"映射出自哪套分类"可追溯 |
| 护栏 | 不受交易时段护栏限制（约 35ms，不会长时间占住串行锁） |

---

## 3. 对 q_hunter 的接入建议

### 3.1 不建议替换的主链路

- 实时快照：继续使用 bridge `/quotes/snapshot` → PyTDX → 新浪 → 腾讯。
- 完整日线价格：继续使用 AkShare/Sina → GM fallback；StockDB 只在双失败时整段兑底（见 2.7）。
- 分钟线：盘中继续使用 GM → PyTDX → BaoStock；StockDB 1m 仅 shadow 观察，默认关闭。
- 上市日期：继续使用 GM 股票列表 / 现有单标的补空链路；StockDB 不作为 `listed_date` 来源。

### 3.2 已接入的低频补源路径

1. GM 日线缺 `turnover_rate` / `amplitude` / `pct_change` 时，StockDB 按日期 join 补缺失字段。
2. `security_instruments.total_shares` / `float_shares` 缺失时，StockDB 按最多 200 只批量补空。
3. `get_daily_basic_batch()` 未命中 DB 缓存时，StockDB 先补 `pe_ttm` / `pb` / 股本；未命中再走雪球 screener。

### 3.3 明确不得误接的路径

1. 不得把 StockDB 标成实时行情源。
2. 不得把 StockDB hfq 与 Sina/GM 序列逐日混拼，也不得写入磁盘缓存或 `daily_bars`（两者 hfq 基准不同）。
3. 不得把 StockDB **本地库**当作 `listed_date` 来源（日k 首日≠上市日）。在线 MCP 是唯一例外且仅限补空：`get_all_securities.start_date` / `get_security_info.start_date` 为真实上市日期，按 `stockdb-mcp-integration-plan-20260730.md` P0 只填充 `security_instruments.listed_date` 为 NULL 的行，GM 主源值不得被覆盖。
4. 不得把 `turnover` 百分数直接写成 q-hunter 的小数比例字段。
5. 不得绕过 `gmtrade_bridge` 从 Linux 容器直接依赖 `stockdb.pyd`。
6. 不得把现有本地 StockDB provider / bridge 的 base_url 或 `_STOCKDB_HOST` 改指维护者在线 API。本地批量能力继续只打 `127.0.0.1:7899`；在线 MCP 使用独立 `StockDBMcpProvider`。
   > 非 tick 维度只允许盘后镜像消费；tick 盘中例外只允许 `TickDataCoordinator → ITickProvider → StockDB MCP get_ticks / Eastmoney 当日 details`。协调器受 300 次/周期、72000 次/日、TTL 90/120s、远程窗口预算 25s、预取 4 线程、15 分钟门禁与 generation 轮转约束；StockDB MCP provider 自身另受 2880 次/日独立预算和 `failure_domain=tick` 约束。禁止其它盘中调用方绕过协调器。

---

## 4. 注意事项

1. StockDB 部署在 Windows 侧，`start_gm_api_bridge.bat`（必须 CRLF；源文件保持 ASCII，updater 运行时按目录枚举解析）启动时清理旧日更任务并注册每日计划任务 `QHunter StockDB Update 0700`（/st 07:00）与 `QHunter StockDB Update 1600`（/st 16:00）；动作是 `cmd /c ...\start_gm_api_bridge.bat --stockdb-update`，内部热更新直接启动 updater、不停止 `stockdb.exe`。计划任务名禁止冒号等非法字符。`stockdb.exe` 由 logon 保活任务 `QHunter StockDB Service` 维护，启动链仍验活 7899。
2. `stockdb.exe` 应只监听 Windows 本机 `127.0.0.1:7899`，由 `gmtrade_bridge` 统一鉴权和代理。
3. **StockDB HTTP 请求必须带 `json=1`，且不得经过任何代理**（`_stockdb_get_payload` + `_stockdb_opener` 已强制）。修改 StockDB 调用代码时不得退回裸 `urllib.request.urlopen`——它使用进程级全局 opener，会被系统代理污染且不可撤销，参见 §1.7。
4. 本地 StockDB 的启动/升级后若数据查询异常，先用 `gmtrade_bridge/scripts/probe_stockdb_raw.py` 在本机直连复现；**bridge 侧失败而本机直连成功**优先怀疑代理污染或 bridge 残留状态，其次才是上游变更。
5. 修改 `gmtrade_bridge/main.py` 的 StockDB 链路后必须重启 bridge 进程（全局 opener 与缓存均为进程级状态）。只重启 bridge 用
   `gmtrade_bridge/scripts/restart_bridge_uvicorn.cmd`（ASCII + CRLF；只拉起 uvicorn，不动其它三个进程；由计划任务调用可脱离交互会话存活）。
6. StockDB 不可用时，q-hunter 必须保持现有 AkShare/Sina、GM、雪球等链路的原降级行为。
7. q-hunter 当前通过 `STOCKDB_ENABLED` 总开关控制 StockDB 消费；子开关包括 `STOCKDB_DAILY_FALLBACK_ENABLED`、`STOCKDB_SHARE_INFO_ENABLED`、`STOCKDB_MINUTE_FALLBACK_ENABLED` 等。
8. StockDB 上线效果需按 `q-hunter-daily-ops` skill 中的 5 个交易日观察标准评估。

---

## 5. 后续候选接入方向（二阶段分析入口）

以下内容不是当前已落地范围，只在触发条件满足时用于生成二阶段落地计划。

| 候选方向 | 触发条件 | 修改位置 | 预期收益 | 前置依赖 |
|---|---|---|---|---|
| 分钟线历史 fallback | GM / PyTDX / BaoStock 历史分钟线覆盖不足，且影响 `hidden_accumulation`、`high_distribution_divergence`、`machine_oscillation_harvest` 等分钟线策略表现 | `gmtrade_bridge/main.py` 新增 `/stockdb/minute-bars`；`app/services/data/realtime_market.py` / `baostock_provider.py` 增加 StockDB fallback | 提升历史分钟线覆盖，减少分钟线策略因缺数据降级 | 验证 StockDB 1m 数据新鲜度、复权/未复权口径、聚合规则和返回量上限 |
| 缓存预热加速 | 盘后 `_warmup_daily_bars` 耗时长、外部网络源不稳定，且 StockDB 日线覆盖率连续 5 个交易日 ≥ 95% | `app/services/cache_warmup_service.py` | 降低 AkShare/Sina/GM 网络请求压力，提高 `daily_bars` 覆盖稳定性 | 明确只预热可安全使用的字段；若落 OHLCV 需先解决复权口径一致性 |
| 实时换手率兜底 | 盘中快照 `turnover_rate` 覆盖不足，且主要原因是 PyTDX 流通股本缓存缺失 | `app/services/data/realtime_market.py` | 用 StockDB `float_share` 辅助计算实时换手率，提高盘中因子可用性 | 必须短超时、缓存股本、失败静默降级，不能阻塞盘中 tick |
| 完整日线价格 fallback | AkShare/Sina 与 GM 日线同时频繁失败，导致 `daily_bars.close/amount` 覆盖不足并影响 execution_prefilter 或市值派生 | `app/services/data/akshare_bars_provider.py` | 在外部日线源质量差时提供本地兜底 | 先完成 qfq/hfq/未复权口径方案；确认写库字段不会污染现有价格序列 |
| `pre_close` / 涨跌停校验辅助 | 现有前收或涨跌停校验频繁缺失，影响下单价校验或风控 | `app/services/data/stockdb_provider.py`、价格限制校验相关模块 | 提升前收和涨跌停价兜底质量 | 明确 `pre_close` 与当前实时主链口径一致；不覆盖实时快照主源 |
| `is_st` 辅助校验 | 现有 ST 过滤出现漏判，且 StockDB `is_st` 连续验证稳定 | `strategy_runtime.py` 或 security master 补源链路 | 降低 ST 漏入候选池概率 | 先验证 StockDB `is_st` 与主板 universe / 名称过滤的一致性；不能替代现有主过滤前直接硬切 |
| 退市股票历史数据 | 后续恢复或新增历史研究需要已退市标的，现有 universe 不覆盖 | 单独研究/回放链路，不进入当前 paper trading 主链 | 改善历史样本完整性，降低幸存者偏差 | 当前 backtest 全链路已下线；不得把退市标的引入现有模拟盘 universe |

二阶段立项前必须先给出 qh 实测证据：目标字段覆盖率、StockDB 可用率、请求耗时、失败率、与现有主源字段口径差异，以及对模拟盘候选池或策略表现的实际改善假设。
