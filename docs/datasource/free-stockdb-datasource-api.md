# free-stockdb / StockDB 本地 API 实测文档（qh + Windows bridge 环境）

> 更新时间：2026-07-26（P3-A/B/C 落地：全市场截面 / 复权因子 / 板块镜像）
> 测试位置：qh 现网容器 `q_hunter_app` → Windows `gmtrade_bridge` → Windows 本机 `stockdb.exe`  
> 结论口径：q-hunter 不直接加载 `stockdb.pyd`；所有可用性以 bridge `/stockdb/*` 路由和 qh 容器端到端实测为准。
> 关联升级计划：`docs/harness/free-stockdb-upgrade-plan-20260713.md`

## 1. 实测结论总览

### 1.1 当前可用并已接入的接口

| 接口 | 用途 | qh 实测结果 | 接入判断 |
|---|---|---|---|
| bridge `GET /stockdb/health` | 探测 `stockdb.exe` 可用性 + 数据新鲜度 | ✅ 返回 `available` / `data_asof_date` / `trade_day_lag` / `freshness_status` | 已接入 bridge health 子状态与 daily-ops；只影响 StockDB 补源，不影响交易链路健康判断 |
| bridge `GET /stockdb/daily-bars` | 查询 free-stockdb **原始未复权**日线 | ✅ 样例 `600633` 返回日线；响应元数据 `source=stockdb`、`actual_adjust=none` | 已接入 `StockDBProvider.get_daily_bars()`；**仅补** GM 日线缺失的非价格字段 |
| bridge `GET /stockdb/share-info` | 从最近可用日K提取股本、估值、市值字段 | ✅ 样例 `600633` 返回 `total_share`、`float_share`、`pe_ttm`、`pb`、`total_mv`、`float_mv` | 单票诊断与兼容接口；批量补源优先走 batch |
| bridge `POST /stockdb/share-info/batch` | 批量股本/估值（≤200） | 代码已落地；按 symbol 返回 `ok/missing/error` 与 `requested/hit/missing/error/seconds` | `StockDBProvider.batch_get_share_info()` 默认一次批量请求；旧 bridge 自动回退 4 并发逐票 |
| bridge `GET /stockdb/daily-cross-section` | 全市场单日截面（P3-A） | ✅ 2026-07-26 实测：7516 行 / 3.5MB / 约 14s（`k1=fwd:000001,999999`） | `batch_get_share_info()` 在 ≥50 只且非交易时段时优先走截面，残差回退逐票批量 |
| bridge `GET /stockdb/adjust-factors` | 复权因子事件表（P3-B） | ✅ 实测 600633/600000/000001 分别 25/27/32 条，含 `cum/mult/div/give/trans` | 用于 Sina+GM 双失败时生成 hfq 整段同源兑底 |
| bridge `GET /stockdb/boards` | 板块镜像（P3-C） | ✅ 实测 1337 板块 / 1MB / 约 35ms（`cmd=get&t=板块*`） | 修复 akshare THS 成分股断链；筛 `source=ths` + `type=concept` |

### 1.2 当前可用但未接入主链的能力

| 能力 | free-stockdb 支持情况 | 当前判断 |
|---|---|---|
| 1 分钟线历史数据 | 底层表 `分钟k`；bridge `GET /stockdb/minute-bars` 原始 1m | **可读初验通过、正式验收未过**：`MINUTE_FALLBACK=true` / `MINUTE_WRITE=false`；shadow **仅手动** observe skill/API；覆盖率 <99% 时不得写库 |
| 股票代码列表 / 退市股票 | `股票代码`、`退市*` 可查询完整股票列表与退市标的 | 当前主 universe 严格限定沪深主板，且上市日期不来自 StockDB；暂不接入主筛选链 |
| 官方 SDK 内存 qfq/hfq | SDK 读原始 `日k` 后按 `fq` 在内存复权 | 不得加载 `stockdb.pyd` 到交易 bridge 进程；但复权**算法**已由 bridge/q-hunter 纯 Python 实现（见 2.7） |
| `zb` 技术指标计算 | 依赖本地二进制扩展 `zb_core` | **不接入**；无法跨机调用，q-hunter 已有自算逻辑 |
| 实时换手率辅助 | 可通过 `float_share` 辅助计算 | 当前未证明实时链路真实消费；不作为已启用效果宣传 |

### 1.3 总体判断

1. free-stockdb 适合作为 Windows 本地、低成本、可隔离的历史行情与基础字段补源。
2. q-hunter 当前只消费三类已验证能力：日线非价格字段补全、`security_instruments` 股本补空、`daily_basic_snapshots` PE/PB/股本补源。
3. StockDB 不替代实时行情主链路，不替代 gmtrade 交易事实源；价格仅在 Sina+GM 双失败时作为整段同源兑底。
4. **StockDB 日线是原始未复权 OHLCV + 可安全消费的非价格字段**（`turnover_rate` / `amplitude` / `pct_change`）；接口元数据固定 `actual_adjust=none`。`turnover` 原始值是百分数，q-hunter 写入 `turnover_rate` 前必须除以 100。
5. free-stockdb 不提供已验证的 `listed_date` 字段，不能用于 `exclude_new_listing_days_lt`。
6. 引擎无版本查询命令（`cmd=ver/info/stat/ping` 均 400）；能力探测只能靠表可读性实测，脚本见 `gmtrade_bridge/scripts/stockdb_capability_probe.py`。
7. 通配仅支持**尾部前缀**（如 `板块*`、`复权:600633:*`）；`key:*`、中间通配、`mat:` 正则均返回 0 行，全市场只能用 `k1=fwd:代码区间`。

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
  "probe_symbols": ["600000", "600519", "000001", "601318", "000858"],
  "checked_at": "2026-07-13T10:00:00+08:00",
  "socket_cache_hit": false,
  "freshness_cache_hit": false
}
```

`freshness_status`：`fresh`（lag≤1）/ `acceptable`（lag=2）/ `stale`（lag>2）/ `unknown` / `unavailable`。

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
| 并发 | bridge 内有界线程池读本机 HTTP（默认 8），**不**加载 `stockdb.pyd` |
| 失败语义 | 单票 `missing/error` 不使整批失败 |

#### 返回摘要字段

`requested` / `hit` / `missing` / `error` / `seconds` / `items[symbol].status`

#### 接入建议

- `StockDBProvider.batch_get_share_info()` 一次 HTTP 批量请求；若旧 bridge 无该路由则回退 4 并发逐票。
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

bridge 内部：`cmd=get&t=复权&k1=key:600633&k2=fwd:19900101,29991231`，返回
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
| 过滤 | 只保留 `source=ths` + `type=concept`（978 个），不把申万行业板块（359 个，`sw_1/2/3`）混入 `ths_concept` 语义；再按名称剔除市场准入/指数成分类非题材名单（`融资融券`/`沪股通`/`深股通`/`富时罗素概念`）→ **974 个**。不用成分数阈值，因为 >500 阈值会连带剔除人工智能/芯片概念/军工等真实题材 |
| 缓存 | 独立静态键 `ths_sector_map_stockdb_v1`，不污染 akshare 路径的 `ths_sector_map_v1` |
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
3. 不得把 StockDB 当作 `listed_date` 来源。
4. 不得把 `turnover` 百分数直接写成 q-hunter 的小数比例字段。
5. 不得绕过 `gmtrade_bridge` 从 Linux 容器直接依赖 `stockdb.pyd`。

---

## 4. 注意事项

1. StockDB 部署在 Windows 侧，`start_gm_api_bridge.bat` 注册每日 05:00 计划任务，依次停止 `stockdb.exe`、执行 `数据更新.exe`、重新启动并验活 7899。
2. `stockdb.exe` 应只监听 Windows 本机 `127.0.0.1:7899`，由 `gmtrade_bridge` 统一鉴权和代理。
3. StockDB 不可用时，q-hunter 必须保持现有 AkShare/Sina、GM、雪球等链路的原降级行为。
4. q-hunter 当前通过 `STOCKDB_ENABLED` 总开关控制 StockDB 消费；子开关包括 `STOCKDB_DAILY_FALLBACK_ENABLED`、`STOCKDB_SHARE_INFO_ENABLED`、`STOCKDB_MINUTE_FALLBACK_ENABLED` 等。
5. StockDB 上线效果需按 `q-hunter-daily-ops` skill 中的 5 个交易日观察标准评估。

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
