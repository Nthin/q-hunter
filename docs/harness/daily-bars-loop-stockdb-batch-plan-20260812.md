# daily_bars_loop 优化方案（StockDB 批量主源 + 新浪并发兜底）

日期：2026-08-12  
范围：`preload.daily_bars_loop`（日级 `execute_daily` 最大耗时桶）  
裁决：选项 3（延迟启动 + StockDB 批量主源 + 新浪并发 fallback）

## 1. 问题与证据

| 日期 | loop 耗时 | 形态 |
|---|---|---|
| 08-07 11:22 | 1403s | 非窗口执行，新浪全 `missing_data` 空跑 |
| 08-10 15:15 | 17742s | 窗口执行 + 全量回源 + bridge 偶发放大 |

根因（结构性常态，非纯偶发）：

1. 日级默认 **15:05** 启动；盘中 intraday 只拉到 **T-1**；`cache_warmup` 在 **16:00**，晚于 daily。
2. 15:05 时 Redis/DB **必然缺当日**，`daily_bars_loop` 对 runtime_candidates **串行** `get_daily_bars` → 新浪增量回源。
3. 收盘后新浪慢 + `@rate_limited` + 重试 → 常态已远超 1800s；bridge 中断只是放大项。

实测可用能力（2026-08-11/12）：

- bridge `/stockdb/daily-cross-section` 支持 `fields=code,date,open,high,low,close,pre_close,volume,amount,turnover,pct_chg,amplitude`
- 已收盘日约 **0.9s / 7500+ 行**；未更新日 `rows=0`（可降级）
- **无需新增 `rd.get_data` 路由**即可拿到全市场单日 OHLCV（raw）

## 2. 方案

### 2.1 延迟启动

- `paper_trading_execute_hour/minute` 默认 **15:05 → 15:35**
- 理由：StockDB 日 k 文档更新点 15:30；daily 现状跑到 ~20:00，晚 30 分钟启动是净收益

### 2.2 主源：StockDB 当日截面 + 历史缓存拼接

1. 一次拉取 `trade_date` 全市场 OHLCV 截面
2. 对每个 runtime symbol：若磁盘/缓存历史 **仅缺当日**，用 StockDB 当日 raw 相对涨跌，**按上一根 hfq close 等比延伸** 得到当日 hfq 口径 bar（只进本轮内存 `daily_bars_cache`，**不写 Redis/DB**，避免 raw/hfq 混拼污染）
3. 拼接条件：`expected - actual == {trade_date}`；否则不拼

### 2.3 兜底：新浪路径并发化

- 未命中拼接的 symbol：`ThreadPoolExecutor(max_workers=8)` 调既有 `get_daily_bars`（仍走内存→磁盘→新浪/GM）
- bridge/StockDB 失败、截面 rows=0、历史空洞：整批自动走并发兜底

### 2.4 不做的事

- 不把 StockDB raw 全日线写成主 hfq 磁盘缓存
- 不引入 `rd.get_data` 新路由（本轮不需要）
- 不改盘中 intraday 的 T-1 口径
- 不解决 `evaluate.event_view` 以外的其他独立瓶颈（已另案）

## 3. 插桩（`daily_perf` counters）

| 指标 | 含义 |
|---|---|
| `daily_bars_stockdb_today_rows` | 截面返回行数 |
| `daily_bars_stockdb_append_hit` | 历史+当日拼接成功数 |
| `daily_bars_disk_hit` | 磁盘已完整覆盖请求区间 |
| `daily_bars_sina_fallback` | 走 `get_daily_bars` 兜底数 |
| `daily_bars_cached` | 最终可用数（既有） |
| `daily_bars_preload_missing` | 最终仍无数据数 |

验收：

- StockDB 健康且已更新：`stockdb_append_hit / requested` 高，loop 分钟级
- StockDB 不可用：`sina_fallback ≈ requested`，loop 显著低于串行 17742s（目标 < 阈值量级）

## 4. 改动文件

- `docs/harness/daily-bars-loop-stockdb-batch-plan-20260812.md`（本文）
- `app/core/config.py`（默认 15:35）
- `app/services/data/stockdb_provider.py`（`get_daily_ohlcv_cross_section`）
- `app/services/data/akshare_bars_provider.py`（批量 preload 辅助）
- `app/services/paper_trading_daily.py`（替换串行 loop）
- `gmtrade_bridge/main.py`（DEFAULT_FIELDS 补 open/high/low；客户端已可传 fields，属对齐）

## 5. 风险

| 风险 | 处理 |
|---|---|
| 15:35 StockDB 仍未更新 | rows=0 → 全量新浪并发兜底 |
| bridge 中断 | 同上 |
| 等比延伸与真 hfq 尾差 | 仅影响当日一根；多日收益相对自洽；不落盘 |
| 并发 429 | workers=8 与 cache_warmup 同级；限流器仍生效 |

## 6. 部署注意

- q-hunter 镜像部署即可生效主逻辑
- bridge DEFAULT_FIELDS 变更需 Windows 侧重启才影响「未传 fields」的调用方；qh 本方案 **显式传 fields**，不依赖 bridge 默认值
