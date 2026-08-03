# StockDB 数据质量提升编码落地计划

> 创建时间：2026-07-03  
> 适用对象：后续负责复核或维护本次 StockDB 接入的 agent  
> 状态：已实现（2026-07-03）  
> 数据源能力说明：见 `docs/datasource/free-stockdb-datasource-api.md`  
> 重要原则：本计划只记录本次已经编码落地的一阶段任务；未实现的二阶段候选能力不写入本计划。

## 1. 背景上下文

本轮目标是利用 Windows 本地 free-stockdb / StockDB 提升 q-hunter 的低频数据质量，重点解决两类问题：

1. **GM 日线 fallback 非价格字段缺失**：GM 日线可返回价格和成交字段，但 `turnover_rate`、`amplitude`、`pct_change` 可能缺失，导致 `daily_bars` 质量下降，并影响 execution_prefilter 的近 10 日换手率可读性。
2. **股本与估值字段补源成本高**：`security_instruments.total_shares/float_shares` 与 `daily_basic_snapshots.pe_ttm/pb/total_shares/float_shares` 主要依赖 GM、AkShare、雪球 screener 等外部链路，存在覆盖、新鲜度、耗时和网络稳定性问题。

free-stockdb 已在 Windows 机器上运行，`stockdb.exe` 监听 `127.0.0.1:7899`；q-hunter Linux 容器不直接加载 `stockdb.pyd`，只通过 `gmtrade_bridge` 的 HTTP 代理访问。

## 2. 必须遵守的边界

1. **不替代实时行情主链路**：实时快照仍走 bridge `/quotes/snapshot` → PyTDX → 新浪 → 腾讯。
2. **不作为完整日线价格 fallback**：StockDB 日线为**原始未复权**口径（`actual_adjust=none`），本轮只补 GM 日线缺失的 `turnover_rate` / `amplitude` / `pct_change`，不覆盖 `open/high/low/close/volume/amount`。
3. **不补上市日期**：free-stockdb 当前已验证字段中没有 `listed_date`，不得用于 `exclude_new_listing_days_lt`。
4. **不绕过 bridge**：Linux 容器不得直接依赖 Windows `.pyd`，所有访问必须走 `BridgeAdapter` → `gmtrade_bridge`。
5. **失败必须隔离**：StockDB 不可用不得影响 GM 交易、下单、撤单、账户同步、实时快照和现有外部数据源降级行为。
6. **换手率必须归一**：StockDB `turnover` 原始值是百分数，写入 q-hunter `turnover_rate` 前必须除以 100，保持小数比例契约。

## 3. P0：Windows bridge StockDB 代理路由

### 3.1 目标

在 Windows 侧 `gmtrade_bridge` 增加只读 StockDB 代理路由，让 q-hunter 容器通过既有 bridge 鉴权通道访问本地 `stockdb.exe`。

### 3.2 代码入口

- 修改文件：`gmtrade_bridge/main.py`
- 新增 / 已落地路由：
  - `GET /stockdb/health`
  - `GET /stockdb/daily-bars`
  - `GET /stockdb/share-info`

### 3.3 实现结果

1. `/stockdb/health`
   - 调用 `_extract_token(authorization)` 做 bearer token 校验。
   - 通过 socket 探测 `127.0.0.1:7899`。
   - 返回 `available/host/port`。
   - StockDB 不可用时返回 503，但不影响 bridge 主 `/health` 的交易健康结论。

2. `/stockdb/daily-bars`
   - 调用 `_extract_token(authorization)`。
   - 归一化股票代码为 6 位数字。
   - 校验 `start_date <= end_date`。
   - 调用本机 StockDB HTTP：`cmd=vals&t=日k&k1=key:<symbol>&k2=fwd:<start>,<end>`。
   - 返回 StockDB 原始日线字段列表。

3. `/stockdb/share-info`
   - 调用 `_extract_token(authorization)`。
   - 先查指定 `trade_date`，无数据时向前回看 31 天。
   - 从最近可用日K提取 `total_share/float_share/total_mv/float_mv/pe_ttm/pb/is_st/pre_close`。
   - 返回 `source="stockdb"`。

4. bridge 主 `/health`
   - 增加 StockDB 子状态。
   - socket 探测增加 5 秒 TTL 缓存，探测超时降为 0.2 秒，避免 StockDB 离线拖慢主健康检查。

### 3.4 qh 验收方式

从 `q_hunter_app` 容器访问 bridge：

```bash
/stockdb/health
/stockdb/daily-bars?symbol=600633&start_date=20260701&end_date=20260703
/stockdb/share-info?symbol=600633&trade_date=20260703
```

验收标准：

- `/stockdb/health` 返回 `available=true`。
- `/stockdb/daily-bars` 返回非空日线列表，字段包含 `turnover/pct_chg/amplitude/total_share/float_share/pe_ttm/pb`。
- `/stockdb/share-info` 返回股本、PE/PB、市值字段。
- bridge token 生效；缺失或错误 token 不应绕过鉴权。

## 4. P1：q-hunter StockDBProvider 与 BridgeAdapter

### 4.1 目标

在 q-hunter 侧新增 StockDB provider facade，统一处理 bridge 调用、字段映射、换手率归一、失败降级和批量股本读取。

### 4.2 代码入口

- 新增文件：`app/services/data/stockdb_provider.py`
- 修改文件：`app/services/bridge_adapter.py`
- 配置文件：`app/core/config.py`

### 4.3 实现结果

1. `BridgeAdapter` 已新增：
   - `get_stockdb_health()`
   - `get_stockdb_daily_bars(symbol, start_date, end_date, timeout=...)`
   - `get_stockdb_share_info(symbol, trade_date, timeout=...)`

2. `StockDBProvider` 已新增：
   - `get_daily_bars(symbol, start_date, end_date, adjust="qfq")`
   - `get_share_info(symbol, trade_date)`
   - `batch_get_share_info(symbols, trade_date)`

3. 字段与口径处理：
   - `pct_chg` → `pct_change`
   - `turnover` → `turnover_rate`，统一除以 100
   - `total_share` → `total_shares`
   - `float_share` → `float_shares`
   - `pe_ttm/pb` 保持同名

4. 批量读取：
   - `batch_get_share_info()` 使用最多 4 并发，避免 200 只串行放大耗时，也避免过高并发压垮 Windows 本地服务。

### 4.4 配置项

```env
STOCKDB_ENABLED=false
STOCKDB_BRIDGE_TIMEOUT=10
STOCKDB_DAILY_FALLBACK_ENABLED=true
STOCKDB_SHARE_INFO_ENABLED=true
STOCKDB_REALTIME_TURNOVER_HELPER_ENABLED=true
STOCKDB_MINUTE_FALLBACK_ENABLED=false
STOCKDB_CACHE_WARMUP_ENABLED=false
```

qh 现网 2026-07-03 已设置：

```text
STOCKDB_ENABLED=true
stockdb_daily_fallback_enabled=true
stockdb_share_info_enabled=true
```

其中 `STOCKDB_REALTIME_TURNOVER_HELPER_ENABLED`、`STOCKDB_MINUTE_FALLBACK_ENABLED`、`STOCKDB_CACHE_WARMUP_ENABLED` 当前不作为已落地消费链路验收项。

## 5. P1：日线非价格字段补全

### 5.1 目标

当 GM 日线 fallback 返回可用 DataFrame，但 `turnover_rate`、`amplitude`、`pct_change` 缺失或全空时，用 StockDB 同日期字段补缺口。

### 5.2 代码入口

- 修改文件：`app/services/data/akshare_bars_provider.py`
- 关键方法：`_enrich_daily_fields_with_stockdb(...)`

### 5.3 实现结果

1. 仅在 `settings.stockdb_enabled=true` 时尝试补源。
2. 先检查目标 DataFrame 中以下字段是否缺失或全空：
   - `turnover_rate`
   - `amplitude`
   - `pct_change`
3. 调用 `StockDBProvider.get_daily_bars(..., adjust="qfq")` 获取同区间数据。
4. 按日期 key join，只补当前为空的字段。
5. 不覆盖已有字段。
6. 不使用 StockDB 返回的 `open/high/low/close/volume/amount` 替代现有价格成交字段。
7. StockDB 不可用、无数据或字段补全失败时，保持原 Sina/GM 行为。

### 5.4 验收方式

- 构造或观察 GM fallback 日线缺少 `turnover_rate/amplitude/pct_change` 的场景。
- 确认 StockDB 命中后仅补这三类非价格字段。
- 确认 `turnover_rate` 为小数比例，不出现 100 倍放大。
- 确认 StockDB 不可用时原有链路正常降级。

## 6. P1：股本与 daily_basic 估值补源

### 6.1 目标

用 StockDB 的日K截面字段补充：

- `security_instruments.total_shares`
- `security_instruments.float_shares`
- `daily_basic_snapshots.pe_ttm`
- `daily_basic_snapshots.pb`
- `daily_basic_snapshots.total_shares`
- `daily_basic_snapshots.float_shares`

### 6.2 代码入口

- 修改文件：`app/services/security_share_backfill_service.py`
- 修改文件：`app/services/data/akshare_security_master_provider.py`

### 6.3 实现结果

1. `SecurityShareBackfillService._backfill_missing_from_stockdb(...)`
   - 每次查询 `security_instruments` 中 `total_shares` 或 `float_shares` 为空的前 200 只。
   - 调用 `StockDBProvider.batch_get_share_info(...)`。
   - 仅更新为空字段，不覆盖已有股本字段。
   - 写入 `source=stockdb`（仅当 source 为空时）。
   - 使用 CST 日期，避免本地时区偏移。

2. `SecurityMasterProvider.get_daily_basic_batch(...)`
   - 路由顺序调整为：DB 缓存 → StockDB → 雪球 Screener。
   - StockDB 命中后写入 `daily_basic_snapshots`。
   - StockDB 不提供 `ps_ttm`，该字段仍由雪球 screener 补充。
   - 若 StockDB 无数据或不可用，继续走雪球 screener，不把全链路判死。

3. `SecurityMasterProvider.get_stock_list(...)` 相关优化
   - 当 StockDB 已补齐股本且 `listed_date` 已存在时，跳过逐只网络补源，减少重复请求。

### 6.4 验收方式

- 检查 `security_instruments.total_shares/float_shares` 覆盖率。
- 检查 `daily_basic_snapshots` 中 `source=stockdb` 的行数与 PE/PB 非空率。
- 检查 `min_market_cap` 派生覆盖率是否保持或提升。
- 确认 StockDB 不可用时仍可走雪球 screener 等原补源链路。

## 7. 明确不做

本轮已编码落地范围不包括：

1. **完整日线价格 fallback**：避免 StockDB 原始价格序列污染现有 qfq 主链。
2. **分钟线历史 fallback**：未新增 `/stockdb/minute-bars`，也未接入 `realtime_market.py` / `baostock_provider.py`。
3. **缓存预热替换**：未改 `_warmup_daily_bars`。
4. **实时换手率辅助计算**：未证明实时快照主链真实消费 StockDB 股本，不作为本轮已启用功能。
5. **表结构扩列**：未新增 `total_mv/float_mv/is_st/pre_close` 等落库列。
6. **上市日期补源**：StockDB 不作为 `listed_date` 来源。

后续候选方向统一记录在 `docs/datasource/free-stockdb-datasource-api.md` 的「后续候选接入方向（二阶段分析入口）」中；需要满足触发条件并重新生成二阶段计划后才能编码。

## 8. 文档更新要求

本轮实现完成后更新：

1. `docs/datasource/free-stockdb-datasource-api.md`
   - 记录 free-stockdb / StockDB API 能力、qh 实测、已接入与不得误接边界。
2. `docs/datasource/data-source-registry.md`
   - 更新日线、5 分钟线、A 股列表、daily_basic、数据源拓扑中的 StockDB 角色。
3. `docs/common/architecture.md`
   - 更新 bridge 访问链路、BridgeAdapter 读接口、最小验活集合。
4. `README.md`
   - 在数据服务与 bridge 章节补充 StockDB 本地补源定位。

## 9. 验收指标

第一批上线后至少观察 5 个交易日，评估方式以 `q-hunter-daily-ops` skill 中的 StockDB 数据质量提升观察章节为准。核心指标：

- `stockdb_enabled=true` 且 `/api/bridge/health` 中 `stockdb.available=true`。
- `daily_bars.turnover_rate/amplitude/pct_change` 覆盖率提升或保持高覆盖。
- `turnover_rate` 无 100 倍放大。
- `security_instruments.total_shares/float_shares` 覆盖率提升或保持高覆盖。
- `daily_basic_snapshots` 可看到 `source=stockdb` 的有效 PE/PB/股本记录。
- `execution_prefilter_status` 不退化，`field_contract_summary.overall_status=ready`，`contract_violation_count=0`。
- StockDB 失败、超时、unavailable 占比 < 5%。
- StockDB 不可用时，交易、实时行情、候选池、盘中执行保持原行为。
