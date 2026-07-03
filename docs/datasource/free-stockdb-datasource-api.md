# free-stockdb / StockDB 本地 API 实测文档（qh + Windows bridge 环境）

> 更新时间：2026-07-03  
> 测试位置：qh 现网容器 `q_hunter_app` → Windows `gmtrade_bridge` → Windows 本机 `stockdb.exe`  
> 结论口径：q-hunter 不直接加载 `stockdb.pyd`；所有可用性以 bridge `/stockdb/*` 路由和 qh 容器端到端实测为准。

## 1. 实测结论总览

### 1.1 当前可用并已接入的接口

| 接口 | 用途 | qh 实测结果 | 接入判断 |
|---|---|---|---|
| bridge `GET /stockdb/health` | 探测 Windows 本机 `stockdb.exe` | ✅ HTTP 200，`available=true`，`host=127.0.0.1`，`port=7899` | 已接入 bridge health；只影响 StockDB 补源状态，不影响交易链路健康判断 |
| bridge `GET /stockdb/daily-bars` | 查询 free-stockdb 日线原始字段 | ✅ 样例 `600633` 返回 2 条日线，字段包含 OHLCV、换手率、涨跌幅、振幅、股本、市值、PE/PB | 已接入 `StockDBProvider.get_daily_bars()`；当前只用于 GM 日线非价格字段补全 |
| bridge `GET /stockdb/share-info` | 从最近可用日K提取股本、估值、市值字段 | ✅ 样例 `600633` 返回 `total_share`、`float_share`、`pe_ttm`、`pb`、`total_mv`、`float_mv` | 已接入 `StockDBProvider.get_share_info()` / `batch_get_share_info()`，用于股本与 daily_basic 补源 |

### 1.2 当前可用但未接入主链的能力

| 能力 | free-stockdb 支持情况 | 当前判断 |
|---|---|---|
| 1 分钟线历史数据 | free-stockdb 提供 1m，SDK 可聚合 5/15/30/60m | 暂未接入 q-hunter 分钟线 fallback；需等 GM/PyTDX/BaoStock 质量或覆盖问题明确后再做二阶段计划 |
| 股票代码列表 / 退市股票 | `股票代码`、`退市*` 可查询完整股票列表与退市标的 | 当前主 universe 严格限定沪深主板，且上市日期不来自 StockDB；暂不接入主筛选链 |
| 完整日线价格 fallback | 日线含 `open/high/low/close/volume/amount` | 当前不接入，避免 StockDB 前复权口径与现有 qfq/hfq/未复权价格链路混用 |
| 实时换手率辅助 | 可通过 `float_share` 辅助计算 | 当前未证明实时链路真实消费；不作为已启用效果宣传 |

### 1.3 总体判断

1. free-stockdb 适合作为 Windows 本地、低成本、可隔离的历史行情与基础字段补源。
2. q-hunter 当前只消费三类已验证能力：日线非价格字段补全、`security_instruments` 股本补空、`daily_basic_snapshots` PE/PB/股本补源。
3. StockDB 不替代实时行情主链路，不替代 gmtrade 交易事实源，不作为完整 OHLCV 价格 fallback。
4. StockDB 日线为前复权口径；`turnover` 原始值是百分数，q-hunter 写入 `turnover_rate` 前必须除以 100，保持小数比例契约。
5. free-stockdb 不提供已验证的 `listed_date` 字段，不能用于 `exclude_new_listing_days_lt`。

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
  "port": 7899
}
```

#### qh 实测结论

- 2026-07-03，`q_hunter_app` 通过 `/api/bridge/health` 读取到 `stockdb.available=true`。
- 直接从容器访问 bridge `/stockdb/health` 返回 HTTP 200。
- bridge `/health` 中 StockDB socket 探测有短 TTL 缓存与短超时；StockDB 离线时不得拖慢主健康检查。

#### 接入建议

- 作为 StockDB 补源可用性探针。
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

#### 参数

| 参数 | 必选 | 说明 |
|---|---|---|
| `symbol` | 是 | 6 位股票代码；bridge 会归一化 `SHSE.600633` / `600633` 到 `600633` |
| `start_date` | 是 | `YYYYMMDD` |
| `end_date` | 是 | `YYYYMMDD`，需不早于 `start_date` |

#### 返回字段

实测单行字段包括：

```text
amount, amplitude, close, code, date, float_mv, float_share,
high, is_st, low, name, open, pb, pct_chg, pe_ttm,
pre_close, total_mv, total_share, turnover, vol_ratio, volume
```

#### q-hunter 字段映射

| free-stockdb 字段 | q-hunter 字段 | 当前消费状态 |
|---|---|---|
| `turnover` | `turnover_rate` | 已消费；原始百分数除以 100 后写入小数比例 |
| `pct_chg` | `pct_change` | 已消费；仅补 GM 日线缺失字段 |
| `amplitude` | `amplitude` | 已消费；仅补 GM 日线缺失字段 |
| `open/high/low/close/volume/amount` | 同名字段 | 当前不作为完整价格 fallback 写入 |
| `total_share/float_share/pe_ttm/pb` | 股本 / 估值字段 | 通过 `/stockdb/share-info` 消费，不由日线价格 fallback 直接落库 |

#### qh 实测结论

- 2026-07-03，样例 `600633` 返回 2 条日线。
- 返回字段完整包含换手率、涨跌幅、振幅、股本、PE/PB。
- q-hunter `StockDBProvider` 已验证会把 `turnover` 归一为小数比例，例如百分数值写入前除以 100。

#### 接入建议

- 当前只用于 `akshare_bars_provider.py` 中 GM fallback 日线的非价格字段补全。
- 不得在 Sina/AkShare 和 GM 都失败时直接返回 StockDB 完整 OHLCV，除非后续单独解决复权口径与价格一致性问题。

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
- `StockDBProvider.batch_get_share_info()` 已做 4 并发上限，避免 200 只股票串行放大耗时。

#### 接入建议

- 可作为本地优先补源，先于雪球 screener 补 `daily_basic_snapshots` 中 PE/PB/股本字段。
- 可用于 `security_instruments` 中 `total_shares` / `float_shares` 缺失行补空。
- 不提供 `ps_ttm`；`ps_ttm` 仍只能来自雪球 screener 等其他来源。
- 不提供 `listed_date`；不得用于上市天数过滤。

---

## 3. 对 q_hunter 的接入建议

### 3.1 不建议替换的主链路

- 实时快照：继续使用 bridge `/quotes/snapshot` → PyTDX → 新浪 → 腾讯。
- 完整日线价格：继续使用 AkShare/Sina → GM fallback；StockDB 只补非价格字段。
- 分钟线：当前继续使用 GM → PyTDX → BaoStock；StockDB 分钟线能力待二阶段评估。
- 上市日期：继续使用 GM 股票列表 / 现有单标的补空链路；StockDB 不作为 `listed_date` 来源。

### 3.2 已接入的低频补源路径

1. GM 日线缺 `turnover_rate` / `amplitude` / `pct_change` 时，StockDB 按日期 join 补缺失字段。
2. `security_instruments.total_shares` / `float_shares` 缺失时，StockDB 按最多 200 只批量补空。
3. `get_daily_basic_batch()` 未命中 DB 缓存时，StockDB 先补 `pe_ttm` / `pb` / 股本；未命中再走雪球 screener。

### 3.3 明确不得误接的路径

1. 不得把 StockDB 标成实时行情源。
2. 不得把 StockDB 日线作为完整 OHLCV fallback，除非后续单独完成复权口径一致性方案。
3. 不得把 StockDB 当作 `listed_date` 来源。
4. 不得把 `turnover` 百分数直接写成 q-hunter 的小数比例字段。
5. 不得绕过 `gmtrade_bridge` 从 Linux 容器直接依赖 `stockdb.pyd`。

---

## 4. 注意事项

1. StockDB 部署在 Windows 侧，依赖 `stockdb.exe` 与 `数据更新.exe`，数据新鲜度取决于更新程序。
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
