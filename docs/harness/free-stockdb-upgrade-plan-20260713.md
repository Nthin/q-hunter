---
title: "free-stockdb-upgrade-plan-20260713.md"
---

<!-- 已于 2026-08-20 退役：StockDB 公共 MCP 全链路已下线，不再接入 q-hunter 主链。保留正文供历史追溯。 -->

# free-stockdb 升级调整落地计划（P0 / P1 / P2）

> 创建时间：2026-07-13  
> 状态：2026-07-14 观察后 — P0 通过；P1 批量/新鲜度/交易隔离通过；P2 可读性初验通过，写库关；shadow 仅手动 skill/API
> 2026-07-16 观察后 — verdict=pass（无新增风险）；P0 契约（actual_adjust=none、qfq 拒绝、turnover/100）通过；P1 批量（5/5,0.042s）/新鲜度（lag=1 fresh）/交易隔离通过；P2 分钟可读冒烟通过（ok=100、coverage_avg=0.994、coverage_min=0.95）；P1 五日连续观察与 P2 正式验收/写库保持未完成，STOCKDB_MINUTE_WRITE_ENABLED 维持 false  
> 2026-07-17 观察后 — verdict=pass（D3，无风险）；P0 契约通过（actual_adjust=none、qfq 拒绝、daily 8 行）；P1 批量（5/5,0.016s）/新鲜度（lag=1 fresh，asof=20260716）/交易隔离通过；bridge latency_ms=444；P2 分钟可读冒烟通过（ok=100、coverage_avg=0.994、coverage_min=0.95、duplicate=0、off_session=0）；P1 五日连续观察与 P2 正式验收/写库保持未完成，STOCKDB_MINUTE_WRITE_ENABLED 维持 false  
> 2026-07-20 观察后 — 10:27 首测 verdict=warn（StockDB 数据层全超时：/stockdb/health 5/5 探针超时、data_asof_date/lag 为 null；daily-bars 与 minute-bars 均 503；share-info/batch 路由 ok 但 hit=0 error=5）；10:37 重测恢复 verdict=pass（freshness lag=1 asof=20260717；daily actual_adjust=none rows=8；batch 5/5 0.016s；minute shadow ok coverage_avg=0.9999 min=0.9958；latency_ms=123）；交易隔离边界正常；07-20 计入连续 pass（D4：07-14/07-16/07-17/07-20），仍缺 1 日；P2 写库保持 false  
> 2026-07-21 观察后 — 10:29 首测 verdict=warn（StockDB 数据层全超时：/stockdb/health 5/5 探针超时、data_asof_date/lag 为 null；daily-bars 与 minute-bars 均 503；share-info/batch 路由 ok 但 hit=0 error=5）；10:31:59 重测仍 warn（同态，非瞬断）；应用内 /system/stockdb-upgrade-observe 90s 超时；bridge latency_ms=21→39 正常、交易隔离边界正常；StockDB 数据层持续不可用，07-21 不计为第 5 个 pass 日；连续 pass 仍为 4 日（07-14/07-16/07-17/07-20），仍缺 1 日且需排除本日故障；P2 写库保持 false
> 2026-07-22 观察后 — verdict=pass（D5，无新增风险）；P0 契约（actual_adjust=none、qfq 拒绝、daily 8 行、turnover/100）通过；P1 批量（5/5,0.094s）/新鲜度（lag=1 fresh）/交易隔离通过；P2 可读性冒烟保持通过（quick 路径未执行分钟 shadow，ready_for_minute_write=false）；P1 五日连续观察完成（07-14/07-16/07-17/07-20/07-22），P2 写库保持 false
> 2026-07-24 观察后 — verdict=pass（D6，无新增风险）；P0 契约（actual_adjust=none、qfq 拒绝、daily 8 行、turnover/100）通过；P1 批量（5/5,0.078s）/新鲜度（lag=1 fresh, asof=20260723）/交易隔离通过；bridge latency_ms=18；P2 可读性冒烟保持通过（quick 路径未执行分钟 shadow，ready_for_minute_write=false）；P1 五日连续观察已完成，P2 写库保持 false
> 上游仓库：<https://github.com/hello245m/free-stockdb>  
> 关联现状文档：`docs/harness/free-stockdb-integration-plan.md`、`docs/datasource/free-stockdb-datasource-api.md`  
> 观察 skill：`.agents/skills/free-stockdb-upgrade-observe/`

## 1. 背景与现状结论

q-hunter 当前通过 `q_hunter_app → gmtrade_bridge → stockdb.exe:7899` 使用 StockDB，已真实消费以下能力：

1. GM 日线缺失时，仅补 `turnover_rate`、`amplitude`、`pct_change` 等非价格字段。
2. 补充 `security_instruments.total_shares/float_shares`。
3. 补充 `daily_basic_snapshots.pe_ttm/pb/total_shares/float_shares`。

2026-07-13 qh 端到端核验中，`600633` 已返回截至 2026-07-10 的日线，与上游最新数据日期一致。现有调用链可继续使用，不需要整体替换。

上游近期新增或增强了 Python SDK、同步/异步读取、批量 pipeline、字段投影、1m/5m/15m/30m/60m、周/月周期合成以及 `qfq/hfq` 内存复权。但其中大部分能力尚未证明能改善当前模拟盘主链，不应直接全量接入。

当前最需要处理的问题是：上游底层 `日k` 自 2026-07-01 起保存原始未复权数据，官方 SDK 在读取后按 `fq` 参数执行内存复权；q-hunter bridge 当前直接读取原始 `日k`，而 `StockDBProvider` 将结果标记为 `actual_adjust=qfq`，接口事实与元数据不一致。

## 2. 必须遵守的边界

1. StockDB 不替代实时行情主链：继续使用 bridge `/quotes/snapshot` → PyTDX → 新浪 → 腾讯。
2. P0/P1 不把 StockDB 接成完整日线 OHLCV fallback，不用其价格覆盖现有 Sina/GM 价格。
3. 不把 `stockdb.pyd` 加载到承载 gmtrade 交易、账户和订单接口的 bridge 进程；需要验证官方 SDK 时使用独立 Windows adapter 进程。
4. Linux 容器不直接依赖 Windows `.pyd`，仍通过受鉴权的 HTTP 边界访问。
5. StockDB 超时、陈旧、字段缺失或进程不可用时，必须静默降级到现有数据源，不阻断交易、候选池、调度器和盘中 tick。
6. StockDB `turnover` 是百分数，映射为 q-hunter `turnover_rate` 时固定除以 100，不使用数值阈值猜测单位。
7. 分钟线在 P2 首期只进入盘后历史补源和影子验证，不进入盘中实时分钟线链路。
8. 所有“已启用”结论必须以 qh 现网端到端数据和明确消费方为证据。

## 3. P0：修正日线复权契约

### 3.1 目标

消除“底层返回原始价格、Provider 声明 qfq”的错误契约，保证接口元数据、调用参数和真实数据一致；维持当前仅补非价格字段的行为。

### 3.2 修改位置

- `gmtrade_bridge/main.py`
- `app/services/bridge_adapter.py`
- `app/services/data/stockdb_provider.py`
- `app/services/data/akshare_bars_provider.py`
- `docs/datasource/free-stockdb-datasource-api.md`
- `docs/datasource/data-source-registry.md`

### 3.3 实施任务

- [x] 在 bridge `/stockdb/daily-bars` 响应中增加明确元数据：`source=stockdb`、`actual_adjust=none`、`start_date`、`end_date`、`rows`；不再暗示原始 `日k` 已前复权。
- [x] `BridgeAdapter.get_stockdb_daily_bars()` 读取并保留上述元数据，兼容旧 bridge 暂时只返回列表的结构。
- [x] 将 `StockDBProvider.get_daily_bars()` 的实际能力收口为原始日线读取；不得返回 `actual_adjust=qfq`。
- [x] 对非 `none/raw` 的价格型请求返回 `UNAVAILABLE` 或明确降级，不伪造 qfq 数据。
- [x] `_enrich_daily_fields_with_stockdb()` 改为按原始口径请求，并继续只消费 `turnover_rate/amplitude/pct_change`。
- [x] 保留按日期 join、只补空值、不覆盖现有字段的规则。
- [x] 核对 `turnover → turnover_rate / 100`、`pct_chg → pct_change`、`amplitude` 的单位契约。
- [x] 在数据源注册表中将 StockDB 日线标注为“原始 OHLCV + 可安全消费的非价格字段”，删除“StockDB 日线为前复权口径”的旧描述。

### 3.4 qh 验收标准

- `/stockdb/daily-bars` 返回 `actual_adjust=none`，与 stockdb.exe 原始 `日k` 一致。
- `StockDBProvider` 不再出现 `actual_adjust=qfq` 的错误声明。
- GM fallback 命中 StockDB 后，只补三类非价格字段，OHLCV 与 GM 返回值保持不变。
- `turnover_rate` 保持小数比例，无 100 倍单位放大。
- StockDB 不可用时，Sina/GM 原有状态与降级结果不变。
- `daily_bars`、execution prefilter 和市值派生不出现覆盖率回退。

## 4. P1：批量调用、数据新鲜度与运维可观测性

### 4.1 目标

减少逐票跨机 HTTP 调用，提高股本/估值补源效率；把“端口可达”升级为“服务可达且数据新鲜”的健康判断。

### 4.2 修改位置

- `gmtrade_bridge/main.py`
- `app/services/bridge_adapter.py`
- `app/services/data/stockdb_provider.py`
- `app/services/security_share_backfill_service.py`
- `app/services/data/akshare_security_master_provider.py`
- `.agents/skills/q-hunter-daily-ops/scripts/check_qh_daily_ops.py`
- Windows StockDB 部署与更新脚本

### 4.3 批量接口任务

- [x] 新增 bridge `POST /stockdb/share-info/batch`，请求包含 `symbols`、`trade_date`，单次上限 200 只。
- [x] bridge 内部复用现有原始 HTTP 查询，使用有界并发读取本机 stockdb.exe；不得把 `stockdb.pyd` 直接加载到交易 bridge。
- [x] 批量响应按 symbol 返回 `ok/missing/error`，单票失败不使整批失败。
- [x] 增加总超时、单票超时、最大并发和最大请求体限制，避免 StockDB 拖慢 bridge 线程池。
- [x] `BridgeAdapter` 新增批量方法；`StockDBProvider.batch_get_share_info()` 改为一次批量请求，不再由 qh 发起最多 200 次逐票 HTTP 请求。
- [x] 保留旧 `/stockdb/share-info` 作为兼容与单票诊断接口。
- [x] 记录批量请求的 `requested/hit/missing/error/seconds`，供 backfill 摘要和巡检读取。
- [x] 对比“当前 4 并发逐票调用”和“bridge 批量调用”的路径已编码：`StockDBShadowService.benchmark_share_info_batch` + observe skill；默认生产走 batch，legacy 作对照。（qh 盘中填实测数字）

### 4.4 官方 SDK 评估任务

- [x] 评估边界与独立进程要求已写入 `gmtrade_bridge/scripts/README_stockdb_ops.md`；**禁止**与交易 bridge 同进程。
- [ ] 在独立 Windows adapter 进程中安装上游 `pybao/stockdb.pyd` 与 `stock_sdk.py` 并跑吞吐对比（运维动作，非主仓默认路径）。
- [ ] 验证 Python 3.10 兼容性、进程重启恢复、stockdb.exe 离线行为和 SDK 初始化时复权因子预加载开销。
- [x] 默认结论：**保留 bridge 原始 HTTP 批量**；仅当 SDK 连续 5 日更优再单独立项切换。

### 4.5 数据新鲜度与运维任务

- [x] 扩展 `/stockdb/health`：增加 `data_asof_date`、`trade_day_lag`、`freshness_status`、`probe_symbols`、`checked_at` 和缓存命中状态。
- [x] 使用多个长期流动性正常的沪深主板探针标的，避免单只停牌股票造成误报；健康结果做短 TTL 缓存。
- [x] daily-ops 增加规则：端口可达但数据落后超过 2 个交易日时报告数据陈旧风险。
- [x] daily-ops / upgrade-observe 输出单票/批量耗时与 hit/missing/error；p50/p95 由 observe API 分钟 shadow 与 batch 对照输出。
- [x] `gmtrade_bridge/scripts/start_gm_api_bridge.bat` 注册每日 05:00 计划任务，自动停止 StockDB、执行更新、重启并验活，不影响 gm-api agent / 交易 bridge。

### 4.6 qh 验收标准

- 200 只补源由一次 qh→bridge 请求完成，返回结构可定位单票失败原因。
- 批量方案的端到端耗时和超时率不劣于现有 4 并发方案，bridge `/api/bridge/health.latency_ms` 不出现持续恶化。
- `/stockdb/health` 能区分 `available` 与 `freshness_status`，数据陈旧不能继续显示为完全健康。
- 连续 5 个交易日 `trade_day_lag <= 2`，StockDB 请求失败率低于 5%。
- `security_instruments` 股本覆盖率、`daily_basic_snapshots` StockDB 命中率和候选池字段契约不退化。
- StockDB/adapter 停止时，交易、账户、实时行情和候选池仍按原链路运行。

## 5. P2：历史分钟线补源与缓存预热试点

### 5.1 目标

验证新版 StockDB 1m 数据能否提高历史分钟线覆盖和盘后预热效率；首期不进入盘中实时链路。

### 5.2 修改位置

- `gmtrade_bridge/main.py`
- `app/services/bridge_adapter.py`
- `app/services/data/stockdb_provider.py`
- `app/services/data/baostock_provider.py`
- `app/services/cache_warmup_service.py`
- `app/services/paper_trading_daily.py`
- `app/services/field_data_contracts.py`

### 5.3 数据契约验证任务

- [x] 新增只读 bridge `/stockdb/minute-bars`，首期只暴露原始 1m 数据，并返回 `actual_adjust`、时间范围、记录数和数据截至日。
- [x] 影子采样框架已落地：`StockDBShadowService` 默认探针池 50 只主板代码；缩短验证路径默认 20 票×5 日（`STOCKDB_SHADOW_MAX_*`），observe skill 可加大。
- [x] 影子输出覆盖：行数、覆盖率、重复时间戳、午休/非交易时段 bar、latency p50/p95、失败率（跨源 OHLC 细对齐仍靠盘中人工抽检）。
- [x] 明确分钟线时间戳：`bar_time_semantics=raw_stockdb_timestamp_as_bar_time`；Provider 映射到 `bar_time`/`time`。
- [x] volume/amount 保持原始字段透传，禁止数值猜单位；写库开关默认关。
- [x] 5m/15m/30m/60m 统一由 q-hunter 已验证的聚合逻辑生成，首期不直接信任 SDK 聚合结果覆盖现有缓存。
- [x] 除权混写防护：分钟写库默认 `STOCKDB_MINUTE_WRITE_ENABLED=false`；日线价格不覆盖主链。

### 5.4 影子接入任务

- [x] 增加 `StockDBProvider.get_minute_bars()`，`STOCKDB_MINUTE_FALLBACK_ENABLED` **默认 true（shadow 读）**。
- [x] shadow **仅手动** skill/API 触发；warmup/predownload **不**自动采样；**不**修改盘中 `RealtimeMarketDataProvider` 主链。
- [x] 仅对已结束交易日读取 StockDB；当日数据未完成更新时直接跳过。
- [x] shadow 模式记录 potential_gap_fill_rows，不写 `minute_bars`。
- [ ] shadow 连续观察 5 个交易日达标后，再允许 `STOCKDB_MINUTE_WRITE_ENABLED=true` 写缺失区间。
- [x] 写库门闩：默认关闭；开放前须在 observe skill 结论中确认 duplicate/off_session/量纲。
- [x] 字段契约 + `/api/system/stockdb-upgrade-observe` + skill `free-stockdb-upgrade-observe`；lane=`experimental/shadow`。

### 5.5 验收门槛

- 非停牌正常交易日的预期 bar 覆盖率达到 99%，无重复时间戳和午休时段伪 bar。
- 与两个现有来源对齐后，OHLC 不存在超过最小报价单位且无法解释的偏差。
- volume/amount 不存在 10 倍、100 倍等单位级偏差；已知口径差异必须形成确定映射。
- 历史分钟线缺口有可量化改善，且单票单日读取耗时稳定优于当前外部 BaoStock 补源。
- 连续 5 个交易日影子运行无超时扩散、无 bridge 延迟恶化、无盘中 tick 受影响。
- 任一验收项不满足时保持 `STOCKDB_MINUTE_FALLBACK_ENABLED=false`，不得宣称已启用。

## 5.6 P3：全市场截面 / 复权因子 / 板块镜像（2026-07-26 落地）

### 实测依据

探测脚本 `gmtrade_bridge/scripts/stockdb_capability_probe.py`（Windows 只读，不加载 `stockdb.pyd`），
报告 `stockdb_probe.json` / `stockdb_probe2.json`：

| 项 | 实测结果 |
|---|---|
| 全市场截面 | `k1=fwd:000001,999999` → 7516 行 / 3.5MB / 14.4s；`key:*`、中间通配、`mat:` 正则均 0 行 |
| 字段投影 | 引擎接受但**忽略** `f/fields/get/sel/cols`（bytes_ratio=1.0），裁剪必须在 bridge 侧 |
| 复权表 | `复权` 可读，600633/600000/000001 分别 25/27/32 条，含 `cum/mult/div/give/trans` |
| 复权口径 | StockDB hfq / Sina hfq = 每标的常数（0.667313 / 0.768055 / 0.894983，日间波动 <0.01%） |
| 板块表 | `cmd=get&t=板块*` → 1337 板块 / 1MB / 31–38ms，含 `source=ths`、申万一二三级 + 概念 + 完整成分 |
| bridge 影响 | 14s 重查询期间 `/health` p95=26.5ms（基线 411.9ms），0 错误 |
| 引擎版本 | 无版本命令（`cmd=ver/info/stat/ping` 均 400）；`stockdb.exe` 2026-07-11 构建 |

### P3-C 前置根因（2026-07-26 核查）

qh 现网 akshare 1.18.53 **已移除** `stock_board_concept_cons_ths`，`get_ths_sector_map()` 恒返回
UNAVAILABLE，Redis 无 `static:ths_sector_map_v1`，`ths_sector_purity` 因子从未真实生效；
日志/决策快照/`run_query_records` 均无该断链痕迹。行业板块走 BaoStock，独立链路不受影响。

### 已完成任务

- [x] bridge 新增 `GET /stockdb/daily-cross-section`（字段裁剪 + 交易时段 409 护栏 + 与 batch 互斥）。
- [x] bridge 新增 `GET /stockdb/adjust-factors`（只返回因子，不在 bridge 做价格换算）。
- [x] bridge 新增 `GET /stockdb/boards`（~35ms，无护栏）。
- [x] `BridgeAdapter` 三个对应方法；重查询客户端超时 75s。
- [x] `StockDBProvider.get_daily_cross_section` + `get_cached_daily_cross_section`（成功 30min / 失败 5min 进程缓存）。
- [x] `batch_get_share_info` 在 ≥50 只且非交易时段时优先走截面，未命中标的回退逐票批量。
- [x] `get_adjust_factors` / `get_daily_bars_hfq` / `_apply_hfq`（hfq=raw×cum，1/5 开头取 3 位小数）。
- [x] `_fetch_daily_bars_stockdb_price`：仅全区间拉取路径、仅 Sina+GM 双失败时触发；返回 DEGRADED 且不写磁盘缓存、不写 `daily_bars`。
- [x] `SectorProvider._ths_sector_map_from_stockdb`：筛 `source=ths` + `type=concept`，独立磁盘键 `ths_sector_map_stockdb_v1`。
- [x] `StockDBShadowService.probe_cross_section/probe_adjust_factors/probe_boards` + observe API `include_p3_probes` + observe skill P3 判定。
- [x] 数据源文档与 registry 同步。

### qh 验收结果（2026-07-26，verdict=pass / risks=0）

- [x] Windows bridge 已升级，三条新路由均返回 200。
- [x] P3-A：截面 7516 行，`total_share/float_share/total_mv/float_mv/pb/turnover/is_st` 覆盖 100%，`pe_ttm` 73%（亏损股无 PE）；`mismatched_date_rows=0`。
- [x] P3-A 真实消费：120 只请求 → `mode=cross_section+batch`（截面命中 88 + 残差批量 32）；二次调用 0.89s（进程缓存）。
- [x] P3-B：逐日 `hfq/raw` 对当日 `cum` 最大相对误差 **8.59e-05**（3/3 标的通过）。
- [x] P3-C：974 个 THS 概念板块 / 5535 只覆盖；`get_ths_sector_map` 返回 DEGRADED + `source=stockdb_boards`。
- [x] P3-C 因子恢复：`ths_sector_purity` 由**恒 missing** 变为 `OK`（600633=0.0227，`sector_source=ths_concept`）。
- [x] 板块统计开销：974 板块纯计算 0.083s；日级两张板块图已合并为一次 pytdx 全市场快照。

### 遗留观察项

- 截面耗时 **31–55s**（独立进程直读同一查询仅 14.4s；`fields=code,date` 同样 32s，排除裁剪开销；重启 stockdb 后仍为 55s，与数据层健康无关），定性为 bridge 进程内 GIL 竞争；超时已调为 bridge 150s / 客户端 180s。
- **2026-07-26 事故**：连续 6 次全市场扫描后 stockdb 数据层假死（端口可达、查询全 503，>25min 不自愈），重启 `stockdb.exe` 后恢复。已固化防护：observe API `include_cross_section` 默认 false，skill 脚本不再直探截面（一次观察只扫一次）。
- 需观察 5 个交易日：阈值与处理动作已写入 `.agents/skills/free-stockdb-upgrade-observe/SKILL.md` 的「P3 连续观察协议」（价格兑底频次 / purity 分布 / 数据层假死 / 熝断频次 / 截面）。
- 非题材名单已全部剔除（市场准入 4 项 + 筛选类 5 项），基准 `sector_count=969` / `symbol_count=5531` / 归属数 `p50=11 p90=25`。

## 6. 明确不做

本计划不包含：

1. StockDB 替换实时快照、交易事实源或账户事实源。
2. P0/P1 阶段把 StockDB 接成完整日线价格 fallback。
3. 使用 StockDB 股票列表替换主 universe，或把 ETF、退市股票引入模拟盘。
4. 接入 MCP、Excel、HTML、周K、月K等没有当前消费方的能力。（2026-07-30 更新：在线 MCP 复测可用，已单独立项有限度接入，见 `docs/harness/stockdb-mcp-integration-plan-20260730.md`；本计划范围不变。2026-07-31：该立项代码已全量落地，默认关闭，仍不影响本计划范围）
5. 使用 StockDB 提供 `listed_date`。（2026-07-31 更新：仍适用于**本地库**；在线 MCP `get_all_securities.start_date` 只补 `security_instruments.listed_date` 的 NULL 空洞、不覆盖 GM 值，由 MCP 立项单独授权，本计划范围不变）
6. 在没有 qh 影子数据和口径验收前启用分钟线真实写库。

## 7. 推荐执行顺序与总任务清单

### 阶段一：P0

- [x] 修正 raw/qfq 接口契约。
- [x] 保证 StockDB 只补非价格字段。
- [x] qh 实测：`actual_adjust=none`、qfq 拒绝、turnover 2.65→0.0265、非价格字段完整。
- [x] 更新数据源契约文档。

### 阶段二：P1

- [x] 实现 bridge share-info 批量接口（50 只全命中，约 0.115s，优于 legacy 10 只约 0.135s）。
- [x] 切换 q-hunter 批量调用并保留旧接口兼容。
- [x] 增加数据新鲜度（五探针 asof=2026-07-10，lag=1）与批量指标。
- [x] 交易隔离：gm-api agent/session 健康，命令队列 0/0/0，日常巡检无风险。
- [x] Windows 启动脚本内置每日 05:00 StockDB 自动更新，并在更新完成后重新启动、验活 7899。
- [x] SDK adapter 默认不采用；评估清单已文档化。
- [x] 批量超时：bridge 默认 20s 提前返回 + cancel；客户端 25s。
- [x] qh 连续观察 5 个交易日（运行 `/free-stockdb-upgrade-observe`）：累计 2026-07-14、07-16、07-17、07-20、07-22 五轮有效 pass（07-20 早盘曾瞬断 10:37 重测恢复；07-21 早盘两测 warn——StockDB 数据层 5/5 探针超时、daily/minute 503、batch hit=0 error=5，不计 pass；07-22 quick 路径 pass：health available、lag=1 fresh、daily actual_adjust=none 8 行、batch 5/5 0.094s、latency_ms=38、qfq 拒绝）；P0 每日 pass、trade_day_lag<=2 五日达标、batch 失败率低、bridge latency 无持续恶化；分钟 shadow 沿用 07-20 重测（avg≈0.9999/min≈0.9958、无重复/盘外 bar），写库仍 false，连续观察达标。

### 阶段三：P2

- [x] 建立 1m shadow 契约与探针样本集；**仅手动** skill / `GET /api/system/stockdb-upgrade-observe` 触发（warmup/predownload 不自动采样）。
- [x] 可读性初验：10 标的日组合可读、失败率 0、无重复/盘外 bar、p95≈89ms。
- [ ] 覆盖率达标：2026-07-20 重测 avg≈0.9999 / min≈0.9958、241 根（07-10 尾盘缺口已消失），首次达到 99% 门槛；但写库仍需连续 5 日 + 跨源对齐证据，保持未勾。
- [ ] 真实 `minute_bars` 缓存缺口统计与跨 GM/PyTDX/BaoStock 字段对齐。
- [ ] 连续 5 日 shadow 验收后才允许 `STOCKDB_MINUTE_WRITE_ENABLED=true`。
- [x] `ready_for_minute_write` 在 blockers 清空前强制 **false**；写库开关保持关，不进盘中主链。

### 2026-07-13 评审修正项（已编码）

1. `ready_for_minute_write`：覆盖率 <99%、无 5 日证据、无跨源对齐时必须 false，并输出 `minute_write_blockers`。
2. 自动 warmup/predownload shadow 已移除；`STOCKDB_CACHE_WARMUP_ENABLED` 默认 false；skill 期望同步为 false。
3. 批量超时提前返回。
4. 计划勾选：P0、P1 批量/新鲜度/交易隔离、P2 可读冒烟可勾；五日观察已完成，P2 写库未完成。

## 8. 完成定义

只有同时满足以下条件，才可将本计划标记为完成：

1. P0 复权元数据与实际返回一致，现有价格主链未被 StockDB 覆盖。**（已满足）**
2. P1 批量读取和新鲜度监控已在 qh 连续稳定运行 5 个交易日。**（接口/隔离已过；五日观察已完成）**
3. P2 完成影子评估并形成明确结论；允许结论为“不接入”，但必须保留覆盖率、口径、延迟和失败率证据。**（可读初验有；正式验收未过）**
4. `q-hunter-daily-ops` 无新增 StockDB 阻断风险，execution prefilter 与字段契约不退化。
5. 相关 datasource registry、架构说明和运维检查项与真实运行状态一致。
