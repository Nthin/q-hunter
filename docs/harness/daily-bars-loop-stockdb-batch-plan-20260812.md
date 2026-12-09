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

## 7. 2026-12-09 复核与本轮裁决

- 现象：12-08 同次日级任务耗时 2009.3s，日线批量取数 807.6s。该阶段已有 8 个 worker，但旧探针只在任务主线程激活，主批量取数的 provider 调用漏计。并发阶段墙钟、逐票/尝试累计时间与最终交付来源不能混用；未证明新浪限流或单笔变慢。
- 只补日线观测，不改并发、重试、调度和数据选择。把同一次执行的探针显式绑定到批量线程，并分开汇总队列等待、单票处理、缓存读取、限流、上游尝试/重试等待、DB/磁盘写入；运行摘要保留实际 worker 数、观测覆盖、StockDB 截面状态，以及腾讯快速路径数量。上游 SDK 尝试不等于 HTTP 请求数，嵌套桶与并发累计不能加回任务墙钟。
- 日级分钟线只收紧 BaoStock 兜底：保留缓存 → 掘金 → BaoStock；BaoStock 自身连接上限 3s、单次读写 5s，等待 SDK 锁至登录及分页共用 8s 截止；登录失败不发查询，连接失败冷却 30s，到期由下一次兜底请求试探恢复。空行情不是连接失败；登录、网络失败和冷却跳过各自可见。只有完整正常返回才能缓存，不缓存截断的分页。不得设置进程全局 socket 超时，也不得用后台仍在阻塞的线程冒充超时取消。
- 巡检保留 30 分钟观察依据，慢任务告警以同会话、同交易日、同一次持久完成记录为准；调度器内存态要匹配该次完成才能辅助使用，重启丢失不掩盖慢任务，错会话不拼接。未采集、有效零次和失败分开显示；跨日趋势使用已归档的可比执行，不拿旧版本缺值补零。
- 本轮不调整 StockDB 主源或腾讯收盘价语义，不写伪造后复权历史，不直接跳过历史缺口，不增并发或改启动时间。后续先用同次任务的分段计时和逐票来源找出未走快速路径的原因，再裁决是否补齐历史缓存。实施阶段只做本地隔离验证；后续获准在当日任务完成后的非交易窗口发布。
- 验收：用实际批量入口验证并发调用进入持久摘要且计数同批匹配；独立验证 BaoStock 登录拒绝/读超时不发后续请求、冷却及恢复、缓存与掘金不受影响；巡检覆盖重启、错会话、缺埋点与正常任务。上线后的收益需另以相近候选量的完成任务和逐票价格/昨收/换手覆盖验收。

### 7.1 发布重试：复用同一锁定依赖层

- 首次发布未切换：`uv export` 把每次不同的临时路径写入生成头，锁定内容未变却失去 Docker 依赖层缓存；远端下载过慢，本地超时后旧构建仍在途，已精确终止并确认旧容器、镜像指针与配置未变。
- 新清单不生成导出头，并固定文件权限为 `0600`，避免调用端 umask 不同导致 Docker `COPY` 缓存失效。为复用旧版缓存，只忽略已知的两行 uv 生成头；其余内容（含版本、平台标记和哈希）与新导出一致时，才将运行容器的清单原始字节用于 Docker 构建。读取失败或比较不同继续使用新清单；基础镜像、镜像源和构建指令仍由 Docker 判断是否复用，不跳过安装步骤。
- 先用同型号 Docker builder 验证同清单实命中依赖层；分开验收清单不同及旧文件读不到的回退。重试前重新读回生产静默、持仓委托、资金及回退点；只发布一次，发布后独立读回代码字节、配置和业务状态。

- 2026-12-09 发布结果：qh 离线预演命中原清单及 pip 安装层，正式切换全程 18 秒。已独立核对 `q-hunter:20261209-174647-141594e` 的 157 个应用文件、生产配置、盘后任务与结算持久记录、5 只持仓和 15 笔券商终态；掘金分钟线读回成功。回退镜像 `q-hunter:20261203-010744-0e900f4` 已保留。新版本的日级耗时收益尚待正常完成任务验证。
