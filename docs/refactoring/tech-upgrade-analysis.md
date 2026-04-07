# Q Hunter 技术组件选型升级分析

更新时间：2026-04-07

> 基于当前代码实现与本轮 Phase 2 落地结果，记录各组件的现状、已完成改造、剩余风险与后续建议。

---

## 总览：当前技术栈瓶颈地图

```
数据流瓶颈热力图（从高到低）：

  外部 API 调用（AkShare/BaoStock/Cninfo）    ████████████ 最大瓶颈
  PyTDX 盘中批量快照（300只/轮）              ████████     中高（已优化至~37s）
  分钟线拉取（BaoStock 历史查询）              ███████      中等
  日线补缺（增量缓存未命中时）                 █████        中低
  Redis/磁盘缓存协调                          ████         低
  因子计算（pandas 逐股票串行）               ████         低
  策略评估（Python 逐策略串行）               ███          低
  回测任务调度（单用户串行）                   ██           低
```

---

## 1. 数据库层：TimescaleDB（默认）

### 当前状态

- `docker-compose.yaml` 默认使用 `timescale/timescaledb:latest-pg14`
- `init_db()` 会确保 TimescaleDB 扩展与默认 hypertable 结构就绪
- `backtest_daily_snapshots` / `paper_daily_snapshots` 为默认 hypertable
- `minute_bars` 为默认分钟线行存储表与 hypertable

### 已解决的问题

| 项目 | 当前状态 | 结果 |
|---|---|---|
| 日快照时序查询 | 已 hypertable 化 | 保留 PG/SQLAlchemy 使用方式不变 |
| 分钟线存储 | 已改为 `minute_bars` 行存储 | 消除 JSON blob 反序列化开销 |
| 默认数据库能力 | TimescaleDB 扩展已纳入初始化流程 | 启动后可直接使用时序能力 |
| Timescale 启用 | 默认初始化确保 hypertable 就绪 | 下次重启无需额外处理 |

### 后续建议

- 当前数据规模下，无需继续引入 DuckDB / ClickHouse
- 后续如需更高层级汇总，可基于 TimescaleDB 再补 continuous aggregate
- 若未来分钟线数据量继续增长，优先做压缩策略与保留策略，而不是替换数据库

---

## 2. 缓存层：本地文件 + 内存 dict → Redis（已落地）

### 当前状态

三级缓存架构：

```
L1: 内存 dict（AkshareProvider._cache）     TTL 4-24h    进程级热缓存
L2: Redis（daily/static cache）            TTL 1-7d     跨进程/重启共享
L2': 磁盘 Parquet/JSON                     TTL 1-7d     Redis 降级兜底
L3: TimescaleDB `minute_bars`              永久          分钟线持久化
```

### 已解决的问题

| 问题 | 当前状态 |
|---|---|
| 服务重启 L1 失效 | Redis 已承接跨进程/重启缓存 |
| 子进程缓存不共享 | Redis 已作为共享缓存层 |
| 磁盘缓存单点依赖 | 保留为 Redis 不可用时降级 |
| `__bt_date_key`/partial cache 一致性 | 已补齐 partial 读取、回写规范化与 Redis/磁盘择优 |

### 当前实现说明

- `cache.py`：Redis 优先、磁盘降级，并支持 partial cache 读取
- `redis_cache.py`：日线/静态数据序列化到 Redis，缺失或异常时自动降级
- `akshare_provider.py`：先吃 partial cache，再只拉缺失交易日区间

### 后续建议

- 当前实现已满足单机/单用户场景，无需进一步引入 mmap
- 如后续出现多实例部署，再考虑把更多静态映射迁移到 Redis 常驻 key

---

## 3. 分钟线存储：PG JSON blob → 按行存储（已落地）

### 当前状态

```python
# minute_bars 表结构（实际已落地）
symbol: VARCHAR(16)
trade_date: VARCHAR(16)
bar_time: TIMESTAMPTZ
freq: VARCHAR(8)
open/high/low/close: FLOAT
volume: BIGINT
amount: FLOAT
```

运行时查询链路已变为：`minute_bars` → BaoStock API（未命中时）→ upsert 回 `minute_bars`。

### 已解决的问题

- 已支持按 `symbol + trade_date + freq` 查询并返回标准分钟线 DataFrame
- provider 已切换到 `minute_bars`

### 当前实现

```sql
SELECT create_hypertable('minute_bars', 'bar_time', if_not_exists => TRUE);
```

**当前收益**：

- 分钟线直接按行读取，无需 JSON 反序列化
- `tail_volume_ratio` 等依赖 `time` 列的因子已可直接使用本地业务时间
- scheduler 已在收盘后预下载当日候选池的当日分钟线，减少后续命中外部 API 的概率

---

## 4. 外部 API 调用优化

### 现状

| API            | 调用频率               | 限速       | 重试  | 当前耗时               |
|----------------|--------------------|----------|-----|--------------------|
| AkShare 日线     | 300 只 × 1 次/回测     | 200ms 间隔 | 3 次 | ~60s（并发 8 workers） |
| AkShare 北向/龙虎榜 | 每日 2-3 次           | 200ms    | 3 次 | ~1s                |
| BaoStock 分钟线   | 按需，~50 只/日         | ~500ms/次 | 1 次 | ~25s/日             |
| Cninfo 公告      | 每日 1 次             | 500ms    | 3 次 | ~1s                |
| LLM 评分         | ~10 次/日（非 neutral） | 无        | 1 次 | ~5s                |
| PyTDX 实时快照   | 300 只/轮（盘中60s间隔） | 50只/批次  | 3 次 | ~37s（批量预取）      |

### 优化方案

| 优化                           | 改动量 | 提升         | 备注                                    |
|------------------------------|-----|------------|---------------------------------------|
| **AkShare 异步化**（httpx async） | 高   | 日线拉取 3-5x  | AkShare 内部用 requests，需 fork 或 wrapper |
| **BaoStock 连接复用**            | 低   | 分钟线 1.5x   | 当前已实现线程安全 login                       |
| **LLM 批量请求**                 | 中   | 评分 2-3x    | 多条公告合并为一次 LLM 调用                      |
| **增量日线更新**                   | 低   | 日线拉取 5-10x | 仅拉取缓存中缺失的日期范围                         |
| **分钟线预下载**                   | 中   | 回测内 0（已缓存） | 后台任务按日预下载，回测时全部命中缓存                   |

### 当前实施状态

1. **增量日线更新**：已落地，支持 partial cache、内部缺洞检测与增量补缺
2. **分钟线后台预下载**：已落地；受 BaoStock 数据源限制，当前口径为“收盘后预下载当日候选池的当日分钟线”
3. **LLM 批量合并**：已落地，并补齐 `frozen` 返回值与数据库持久化一致性

---

## 5. 计算层优化

### 现状

- 因子计算：逐股票串行，每只调用 `compute_factor()` 计算 ~5-8 个因子
- 策略评估：逐股票 × 逐策略串行
- 信号聚合：轻量级，无瓶颈

### 可选优化

| 方案                  | 改动量 | 提升          | 备注                          |
|---------------------|-----|-------------|-----------------------------|
| **向量化因子计算**         | 高   | 因子计算 10x+   | 对全部候选股的因子用 numpy 批量计算       |
| **多线程策略评估**         | 中   | 策略评估 2-4x   | ThreadPoolExecutor 并行评估不同股票 |
| **Numba/Cython 加速** | 高   | 特定因子 10-50x | 仅对热点因子（RSI/MA）有意义           |

### 建议：暂不优化（Phase 3）

当前瓶颈在外部 API I/O，不在计算。300 只股票 × 13 个策略的评估耗时 <1s，优化计算层 ROI 极低。

---

## 6. 任务调度层

### 现状

- 回测：`BacktestRuntime` 后台线程池异步执行（`ThreadPoolExecutor`）
- 模拟盘每日执行：自定义 `PaperTradingScheduler` daemon thread，每个交易日 15:00 后触发 `execute_daily()`
- 模拟盘盘中执行：`PaperTradingScheduler` 在交易时段内每 60s 触发 `execute_intraday()`
- 调度器健壮性保障（P0-P2 已完成）：
  - `last_executed_at` 基于 `trade_date 15:00 CST` 写入，避免补执行游标跳错
  - 运行中 backfill：每日检查一次 `_recover_missed()`，不仅启动时
  - `execute_daily()` 互斥锁防并发
  - `shutdown()` 检查线程退出状态
  - 交易日历跨年加载 + provider 失败降级旧缓存
  - 盘中下单前 `_is_now_in_market_session()` 二次校验
  - `except ValueError` 增加 `logger.warning(exc_info=True)`
  - 盘中执行结束后清理 prefetch cache
- 无任务持久化（进程重启后 pending/running 任务丢失，但 backfill 可自动恢复遗漏）

### 可选方案

| 方案                 | 改动量 | 收益           | 成本                       |
|--------------------|-----|--------------|--------------------------|
| **Celery + Redis** | 高   | 任务持久化、分布式、重试 | Redis + Celery Worker 运维 |
| **增加 max_workers** | 极低  | 并行回测         | 内存占用线性增长                 |
| **ARQ（轻量级）**       | 中   | 任务持久化、异步     | 依赖 Redis                 |
| **保持现状 + 加固**      | 低   | 现有机制足够       | 无                        |

### 建议：增加 max_workers + 保持现状（Phase 1 足够）

当前单进程回测是因为 AkShare API 限速——并行 2 个回测并不能加速 API 调用。真正需要 Celery 是在多用户/生产级部署场景，当前单用户使用暂无必要。

---

## 7. 前端资源优化

### 现状

- 单页应用（SPA），纯 Vanilla JS
- ECharts 从 CDN 加载（~1MB）
- Google Fonts（Inter + JetBrains Mono）从 CDN 加载

### 建议

| 优化               | 改动量 | 收益                |
|------------------|-----|-------------------|
| ECharts 本地化或按需加载 | 低   | 减少 CDN 依赖，离线可用    |
| 字体本地化（woff2 子集）  | 低   | 减少 FOIT/FOUT，加速首屏 |
| 图表懒加载（仅打开详情时初始化） | 低   | 减少初始内存占用          |

---

## 升级路线图建议

### Phase 1（已完成）

- ✅ 多级缓存（内存 + Parquet + PG）
- ✅ 并发日线预拉取（ThreadPoolExecutor 8 workers）
- ✅ LLM 评分冻结（避免重复调用）
- ✅ 回测进度展示（前端轮询）

### Phase 2（已落地）

| 优先级 | 优化项 | 当前状态 | 备注 |
|-----|-----|-----|-----|
| P0 | 增量日线更新 | ✅ 已完成 | partial cache + 内部缺洞检测 + 增量补缺 |
| P0 | Redis 缓存层 | ✅ 已完成 | Redis 优先，磁盘降级 |
| P1 | TimescaleDB | ✅ 已完成 | 日快照与 `minute_bars` 已 hypertable 化 |
| P1 | 分钟线按行存储 | ✅ 已完成 | `minute_bars` 为默认运行时读写路径 |
| P2 | 分钟线后台预下载 | ✅ 已完成 | 当前口径为“收盘后预下载当日候选池当日分钟线” |
| P2 | LLM 批量合并 | ✅ 已完成 | 批量评分 + ON CONFLICT 去重 + frozen 对齐 |
| P0 | PyTDX 批量预取 | ✅ 已完成 | `batch_get_quote_snapshots()` 50只/批，300只候选 ~37s |
| P0 | 盘中实时执行链路 | ✅ 已完成 | `paper_trading_intraday.py` + `RealtimeMarketDataProvider` |
| P0 | 调度器健壮性修复 | ✅ 已完成 | P0-P2 共 8 项修复，含互斥锁、backfill、边界校验等 |

### Phase 3（生产级）

- Celery 任务队列（多用户/分布式）
- 向量化因子计算
- tick 数据接入（iTick/QMT）
- WebSocket 实时推送（替代轮询）
