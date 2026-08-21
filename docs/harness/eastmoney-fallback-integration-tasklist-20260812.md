---
title: "eastmoney-fallback-integration-tasklist-20260812.md"
---

<!-- 已于 2026-08-20 退役：StockDB 公共 MCP 全链路已下线，不再接入 q-hunter 主链。保留正文供历史追溯。 -->

# 东方财富直连兜底接入任务清单

日期：2026-08-12  
方案（唯一事实源）：`docs/harness/eastmoney-fallback-integration-plan-20260812.md`  
执行者：编码 agent，按 **T1 → T7 顺序**执行，**每完成一项立即回写状态**

> 本文只登记「做什么 / 怎么验收 / 不许做什么」。**设计问题一律以 plan 为准**，本文中出现的
> `§x.y` / `KD-n` / `§1.n` 均指向 plan 的对应章节。

---

## 状态总表

| ID | 任务 | 状态 | 依赖 | 改动文件 |
|----|------|------|------|----------|
| T1 | 东财客户端护栏补全（熔断 / 分类计数 / 只读快照 / datacenter-web 报表方法） | DONE | - | `app/services/data/eastmoney_quote_client.py` |
| T2 | 资金流 fallback 就地实现 + gap-fill pass | DONE | T1 | `app/services/data/akshare_market_flow_provider.py`、`app/services/data/stockdb_mcp_mirror_store.py`、`app/services/data/stockdb_mcp_mirror_service.py` |
| T3 | 逐笔 fallback 接入 ITickProvider | DONE | T1 | `app/services/data/itick_provider.py` |
| T4 | `compute_abr` 方向分支（`bs` 标志 + 剔除 `bs=4`） | DONE | T3 | `app/domain/factors/order_flow.py` |
| T5 | TickDataCoordinator 放宽 + 墙钟闸 + 并发预取 | DONE | T3 | `app/services/data/tick_data_coordinator.py`、`app/services/paper_trading_intraday.py`、`app/services/strategy_runtime.py` |
| T6 | 龙虎榜席位镜像落地 | DONE | T1 | `app/services/data/eastmoney_quote_client.py`、`app/services/stockdb_mcp_mirror_service.py`、`app/services/data/akshare_market_flow_provider.py` |
| T7 | 数据源登记 / 字段契约更新 + 本清单回填 | DONE | T2,T3,T5,T6 | `docs/datasource/data-source-blocklist.md`、`docs/datasource/data-source-registry.md`、`app/services/field_data_contracts.py`、本文与 plan |

状态取值：`TODO` / `DOING` / `DONE` / `BLOCKED(原因)`

**更新规则（强制）**：每完成或阻塞一项，① 改上表「状态」列；② 在文末「变更记录」追加一行
（日期 + ID + 实际改动文件 + 验收结果）。**不允许批量把多项一次标 DONE。**

---

## 全局编码落地指导（对 T1~T7 全部适用）

1. **最小改动**：只改本文列出的函数。`money_flow_daily` 与 `field_data_contracts` 的**万元 / 元单位契约**不得漂移。龙虎榜验收发现旧唯一键会静默折叠同名席位后，已按 plan 裁决把 `billboard_daily` 唯一身份迁移为含 `rank` 的 `uq_billboard_row_v2`；除该修复外不得扩大 schema 变更。
2. **fail-closed**：任何失败路径返回 `MISSING_DATA` + `data=None`。
   **禁止填 0、禁止用陈旧值冒充、禁止用另一天的数据冒充目标日。**
3. **不抛异常到主链**：provider / 门面层必须吞掉所有后端异常并转成 `ProviderResult`
   （与 `ITickProvider` 现有风格一致）。因子层同理，不得让异常拖垮策略评估。
4. **不新增全局副作用**：**禁止** monkey-patch `socket` / `socket.getaddrinfo`；
   禁止修改共享 `requests.Session` 的全局代理；禁止改动其他 provider 的全局限流器。
5. **不新增测试文件、不写额外文档**（项目规范）。验收靠 qh 只读脚本
   （`scripts/eastmoney_capability_probe.py`）与 SQL。
6. **命名与日志风格对齐现有模块**：`logger = logging.getLogger("data.xxx")`；
   中文 warning + `| key=value` 分隔；不打 INFO 级刷屏日志。
7. **开关默认值不得擅自改**：用户已定「直接开启并观察」，`config.py` 中 14 个新配置项的默认值
   **保持现状**（见 plan §2.1）。不得新增开关来「更安全一点」。
8. **遇到与 plan 冲突的现状**：在状态总表标 `BLOCKED(原因)` 并在变更记录写明，**不要自行改设计**。

**已有 WIP，必须在其之上继续、不得重写**（详见 plan §2.1）：

- `app/core/config.py`：已加 14 个配置项（`+33` 行，未提交）；
- `app/services/data/eastmoney_quote_client.py`：已有 355 行（host 白名单、`TokenBucket`、
  `_get_rows` 三态换 host、`fetch_money_flow_daily`、`fetch_tick_details`、进程级单例）；
- `scripts/eastmoney_capability_probe.py`：899 行只读探针，验收直接复用。

---

## T1 东财客户端护栏补全

**背景**  
plan §1.2 证明 `push2test` / `push2delay` 在 qh 上 40/40 可用，但它们是**无 SLA 的测试域名**
（plan §10.5）。plan §4.1 要求在既有客户端上补齐熔断、分类计数、只读快照，
并新增 `datacenter-web` 报表方法供 T6 使用。当前客户端**只有限速与换 host，没有熔断**——
上游一旦整体不可用，每次调用仍会真实发请求并等超时，盘中会直接吃掉周期预算。

**改动文件**  
`app/services/data/eastmoney_quote_client.py`（在现有 355 行基础上追加，**不重写已有函数**）

- `EastmoneyQuoteClient.__init__`：新增按域的熔断器与计数器容器；
- `_get_rows`：入口检查熔断、出口按三态记账；
- 新增 `fetch_datacenter_report(report_name, *, trade_date, page_size=500, page_number=1)`；
- 新增 `snapshot() -> dict`（只读，不得有副作用）。

**实现要点**

1. **熔断按能力域隔离**：域取值固定为 `money_flow` / `tick` / `billboard` / `billboard_intraday`。
   复用 `app/services/data/akshare_provider_base.py` 的 `_ApiCircuitBreaker` 模式
   （连续 N 次失败 → 开启 → 冷却期内直接抛 `EastmoneyUnavailable("breaker_open")`，**不发请求**）。
   反例：用单个全局熔断器 —— 龙虎榜一天只请求 3 次，它的失败不应该让盘中 tick 停摆。
2. **`data_missing` 不计入熔断失败**：`data=None` 是「标的退市/停牌」的**确定性结论**
   （plan §1.4，79/79 稳定复现），把它算作失败会让熔断被正常业务打开。
3. **分类计数**：`ok` / `http_error` / `empty_rows` / `data_missing` / `rate_limit_timeout` /
   `breaker_open`，按域累计；额外累计各 host 命中次数（用于发现 `push2test` 行为变化）。
4. **`snapshot()`** 返回上述计数 + 各域熔断状态（是否开启、剩余冷却秒）+ host 命中分布。
   必须是**纯读**，供 T2 的步骤摘要与 T5 的 manifest 落盘。
5. **`fetch_datacenter_report`**：`https://datacenter-web.eastmoney.com/api/data/v1/get`，
   参数 `reportName` + `filter=(TRADE_DATE='YYYY-MM-DD')` + `pageSize` + `pageNumber` +
   `columns=ALL` + `source=WEB` + `client=WEB`；**共享同一 `TokenBucket` 与 UA 池**；
   返回 `result.data` 列表；`result` 为 `None` 或 `data` 为空 → 抛 `EastmoneyDataMissing`。
   注意该接口 host **不在** `USABLE_HOSTS` 内，是独立域名，不走 `_get_rows` 的换 host 逻辑。
6. `RemoteDisconnected` 必须能从计数里被识别出来（归入 `http_error` 时保留最近一条错误原文），
   这是 plan §6 的一级告警指标。

**验收标准**

- `python -c "from app.services.data.eastmoney_quote_client import get_eastmoney_quote_client as g; print(g().snapshot())"`
  在容器内可正常输出，且**不发起任何网络请求**；
- qh 上跑 `python scripts/eastmoney_capability_probe.py --suite hosts` 与 `--suite rate`：
  push2test / push2delay 全通，`snapshot()` 中 `http_error == 0`；
- 人为把 `USABLE_HOSTS` 临时指向不存在域名（**仅本地临时验证，不得提交**）后连续调用，
  确认熔断在 N 次失败后开启且冷却期内不再发请求。

**禁止事项**

- 禁止把 `BLOCKED_HOSTS`（`push2his` / `82.push2his` / `90.push2his` / `push2` / `82.push2`）
  加进任何可用列表，或通过配置项放开（KD-1）；
- 禁止弱化 `_get_rows` 的三态分类（KD-2）：空数组必须换 host，`data=None` 必须不重试；
- 禁止在客户端内部做重试放大（重试语义归调用方 / 熔断器）；
- 禁止 `snapshot()` 里做网络探测。

---

## T2 资金流 fallback 就地实现 + gap-fill pass

**背景**  
plan §1.1：`money_flow_daily` 最新停在 2026-08-07，日覆盖已跌到 **0**，`main_money_flow`
在近 4 天 10 万条决策快照中**一次未出现**，MCP `money_flow` 域每 30 分钟熔断一次。
plan §1.3 已用 8 只票逐字段验证东财 `fflow/daykline` 与 `money_flow_daily`
**同源同口径**（`÷1e4` 后 8/8 命中）。用户已选形态 (b)：复用既有兼容签名就地实现（KD-4）。

**改动文件**

1. `app/services/data/akshare_market_flow_provider.py::get_stock_money_flow_daily`（当前恒 `MISSING_DATA`，无调用方）
   → 就地实现东财取数；
2. `app/services/data/stockdb_mcp_mirror_store.py::normalize_money_flow_row`
   → 增加**可选** `source` 参数（默认 `MIRROR_SOURCE`）；
3. `app/services/stockdb_mcp_mirror_service.py::mirror_money_flow`
   → 末尾追加 gap-fill pass + 步骤摘要新字段。

**实现要点**

1. **双开关门控**：`settings.eastmoney_fallback_enabled and settings.eastmoney_money_flow_fallback_enabled`，
   任一为假 → **保持现有 `MISSING_DATA` 返回**（含 reason 说明开关关闭）。
2. **异常映射**：`EastmoneyDataMissing` → `MISSING_DATA`（标的退市/停牌，**不重试**）；
   `EastmoneyUnavailable` → `MISSING_DATA` + `degrade_reason`；其他异常同样吞掉转 `MISSING_DATA`。
3. **返回结构**：`ProviderResult(OK)`，`data` 为行列表，字段名与单位**必须与 MCP `get_money_flow`
   完全一致**（`fetch_money_flow_daily` 已做 `÷1e4`，直接透传即可，不要再换算一次）。
4. **`source` 参数**：`normalize_money_flow_row(row, symbol, source=...)`，默认值保持
   `MIRROR_SOURCE`，**现有调用点一律不改一个字符**；兜底行传 `'eastmoney_fflow'`。
5. **gap-fill pass 的位置是本任务最容易做错的地方**：`mirror_money_flow` 在熔断/预算耗尽时
   会 `break` 跳出主循环，gap-fill **必须也覆盖这条路径**。
   反例：把 gap-fill 写在 `for` 循环体末尾或只写在 `else` 分支 →
   **恰好在最需要兜底的熔断场景不生效**，等于没做。
   建议做法：把主循环抽到一个内部块，`break` 后统一走 gap-fill；或用 `try/finally` 包住主循环。
6. **目标集合**：候选池 − `store.load_mirrored_money_flow_symbols(trade_date)`。
   只补差集，**不覆写 MCP 已写入的行**（避免 T+0 与 T-1 口径混写，plan §8）。
7. **并发**：`ThreadPoolExecutor(max_workers=6~8)`；实际速率由客户端 12 qps 桶统一约束（KD-3），
   **不要在这里再加一层 sleep 限速**。
8. **收尾**：写库后补 `completed` checkpoint，`last_error_type='eastmoney_fallback'` 以区分来源；
   步骤摘要新增 `eastmoney_filled` / `eastmoney_failed` / `eastmoney_elapsed_seconds`。
9. `limit` 用 `settings.eastmoney_money_flow_history_days`（默认 10），
   客户端已按上游硬上限 67 做 clamp，不要在调用方重复 clamp。

**验收标准**（次日盘后，qh 上执行）

| 检查 | 标准 |
|---|---|
| 覆盖率 | `SELECT count(*) FROM money_flow_daily WHERE trade_date='<T>'` ≥ 候选池 **95%**（无数据的应全部是停牌/退市） |
| 新鲜度 | `load_money_flow_latest` 返回 `lag_days ≤ 2`，日志不再出现 `mirror_lag_too_large` |
| 口径 | 抽 8 只票与前一日 MCP 行比对，`net_amount_main` 偏差 **< 2%** |
| 来源标记 | `SELECT source, count(*) FROM money_flow_daily WHERE trade_date='<T>' GROUP BY source` 中同时存在 `stockdb_mcp`（若 MCP 有产出）与 `eastmoney_fflow` |
| 消费方 | active session 的冻结成员/指纹已读回；正式 `main_money_flow` 日级决策快照在 15:35 流程后验证，盘中不冒充 |
| 耗时 | `eastmoney_elapsed_seconds` 全池 **≤ 600s**（实测 600 只 52.6s @11.4qps） |
| 自洽 | 抽样行满足 `net_amount_l + net_amount_xl ≈ net_amount_main` |

**禁止事项**

- 禁止新建 `eastmoney_money_flow_provider.py`（用户已选形态 b）；
- 禁止改 `money_flow_daily` schema、禁止改 `field_data_contracts` 的**万元**单位契约；
- 禁止 fail-open 填 0 或写入 `net_amount_main=None` 的空行；
- 禁止覆写 MCP 已写入的同日行；
- 禁止把 gap-fill 做成「无条件全池重拉」（会白烧 8.6 分钟并覆盖 MCP 数据）。

---

## T3 逐笔 fallback 接入 ITickProvider

**背景**  
plan §1.1：4 个 tick 策略近 4 天 **96245 / 96245 全部 `missing_data`，触发 0 次**。
plan §1.3 证明东财 `stock/details/get` 自带**真实买卖方向标志**，剔除 `bs=4` 后与日 K
成交量偏差仅 0.006%~0.10%。KD-5：该接口**无历史**，只能用于当日。

**改动文件**  
`app/services/data/itick_provider.py`

- `tick_backend_enabled`（当前 `stockdb_mcp_enabled and stockdb_mcp_tick_enabled` 或东财 tick 开关）→ 「任一后端可用」；
- `get_tick_data` → MCP 失败/无目标日行后追加东财分支。

**实现要点**

1. **后端开关改为「或」**：
   `(settings.stockdb_mcp_enabled and settings.stockdb_mcp_tick_enabled) or (settings.eastmoney_fallback_enabled and settings.eastmoney_tick_enabled)`。
   不改这里，MCP 总开关一关会把东财后端**连带禁用**（plan §4.3）。
2. **当日门控（KD-5，硬要求）**：`trade_date` 解析后与 `datetime.now(_CST).date()` 比较，
   **不等则直接返回 `MISSING_DATA`，不发东财请求**。
   反例：拿当日逐笔填历史日 → 污染回测与日级策略，属数据伪造。
3. **调用参数**：`fetch_tick_details(symbol, trade_date=trade_date, count=200,
   timeout=request_timeout_seconds)`。盘中固定 `count=200`（plan §5.2，5.2KB / 0.12s）；
   `pos=-12000` 全日拉取**只允许盘后路径**，本任务不引入。
4. **复用既有门禁，不要另写一套**：东财结果同样过 `_wrap_mcp_result` 的日期门禁与
   `_reject_intraday_lag` 的 15 分钟滞后门禁。这是「直接开启并观察」上线模式的**唯一安全网**
   （plan §11）；绕过它等于用未验证延迟的数据驱动下单。
5. **`query_info.backend`** 标 `eastmoney_details`（MCP 分支仍为 `stockdb_mcp`），
   便于在 manifest 里区分两条后端的产出比例。
6. **门面契约**：所有异常在本层吞掉转 `ProviderResult`，**永不抛到主链**。
7. 触发顺序固定：**先 MCP，后东财**。StockDB MCP 永远第一优先（plan §8）。

**验收标准**

- 盘中（次日开盘后）`ITickProvider.get_tick_data(<symbol>, <今日>)` 返回 `available=True`，
  `query_info.backend` 出现 `eastmoney_details`；
- `trade_date` 传**昨日** → 必须 `MISSING_DATA` 且 `data is None`，且客户端 `snapshot()`
  的 `tick` 域计数**不增加**（证明没发请求）；
- 关 `stockdb_mcp_enabled` 后东财分支仍可用（验证要点 1）；
- 关 `eastmoney_tick_enabled` 后行为退回改造前（100% `missing_data`）。

**禁止事项**

- 禁止用当日数据回答历史日请求（KD-5）；
- 禁止绕过 / 放宽 `_MAX_INTRADAY_TICK_LAG_SECONDS`（15 分钟）；
- 禁止在盘中路径使用 `pos=-12000` 或 `count > 200`；
- 禁止把东财提到 MCP 之前；
- 禁止抛异常到调用方。

---

## T4 `compute_abr` 方向分支

**背景**  
现有 `compute_abr` 的量固定按**累计量差分** `diff().clip(lower=0)`，方向靠五档靠档或价格变动
**推断**（plan §2）。东财逐笔提供 `trade_volume`（单笔增量）+ `bs`（真实主动买卖标志），
比推断法更准。plan §1.3：不剔除 `bs=4`（集合竞价虚拟撮合）会让成交量高估 **10~20%**，
abr 从 0.4967 被拉偏到 0.4503（000001 实测）。KD-6：**增加分支，不替换原逻辑**。

**改动文件**  
`app/domain/factors/order_flow.py::compute_abr`（`_normalize_tick_volumes` 保持不变）

**实现要点**

1. **分支条件**：`"bs" in df.columns and "trade_volume" in df.columns`。两列都在才走新分支，
   缺任一列走原路径 —— 避免半残数据触发新逻辑。
2. **剔除顺序**：**先按时间排序，再剔除 `bs=4`**，再取 `trade_volume` 作为量。
   `bs` 是字符串（客户端已 `str().strip()`），比较时用字符串常量
   `BS_ACTIVE_BUY="1"` / `BS_ACTIVE_SELL="2"` / `BS_NEUTRAL_OR_AUCTION="4"`
   （已在 `eastmoney_quote_client.py` 定义，直接 import 复用，**不要重复定义字面量**）。
3. **量不做差分**：`trade_volume` 已是单笔增量，**再差分一次会得到毫无意义的数**。
   这是本任务最容易出的错。
4. **方向**：`bs=="1"` → `+1`；`bs=="2"` → `-1`；其余（剔除后理论上不存在）→ `0`。
5. **meta**：`method='trade_flag'`、`volume_mode='eastmoney_incremental_bs'`，
   新增 `excluded_auction_volume`（被剔除的 `bs=4` 总量，便于核对占比）。
6. **原路径一字不改**：无 `bs` 列时的排序、`_normalize_tick_volumes`、`quote_touch` /
   `price_change` 判定、`valid` 掩码、`total <= 0` 的 `MISSING_DATA` 全部保持现状。
7. 剔除后有效量为 0 → 仍返回 `missing("abr", ...)`，不得返回 0.0。

**验收标准**

| 检查 | 标准 |
|---|---|
| 量对账 | 同一标的剔除 `bs=4` 后 Σ`trade_volume` 与日 K `volume` 偏差 **< 0.2%**（实测 0.0057%~0.1022%） |
| 方向分支生效 | `abr` meta 中 `volume_mode == 'eastmoney_incremental_bs'`、`method == 'trade_flag'` |
| 数值符合实测 | 000001 当日 `ABR`（含 bs=4）≈ 0.4503，剔除后 ≈ 0.4967；新实现应给出后者 |
| 无回归 | 喂入 StockDB tick（无 `bs` 列）时 `volume_mode` / `method` / abr 值与改造前**完全一致** |
| 剔除量可观测 | `meta.excluded_auction_volume` > 0 且占 Σ 全量的 10~20% |

**禁止事项**

- 禁止删除或改写现有累计差分路径（KD-6）；
- 禁止对 `trade_volume` 做差分；
- 禁止保留 `bs=4`（会高估成交量 10~20%）；
- 禁止在因子层发起网络请求或改 `ctx`（除既有 `ctx.tick_data` 赋值外）；
- 禁止无量时返回 0.0 冒充有效值。

---

## T5 TickDataCoordinator 放宽 + 墙钟闸 + 并发预取

**背景**  
`get_tick_data_coordinator()` 需要从 settings 接线，保留 DEFAULT_* 作为缺失配置时回退；本任务已补齐
300 次/周期、TTL 90/120s、累计远程窗口预算与并发预取（plan §2）。
运行池 150~250 只需 **15 分钟**才轮转一圈。plan §1.4 实测单次逐笔仅 5.2KB / 0.12s、
≤15 qps 零 RST，用户已选**「全池每周期刷新」**档位（KD-7）。
`config.py` 中 7 个 `tick_*` 配置项已就绪（plan §2.1），本任务是把它们接上并补两道闸。

**改动文件**

1. `app/services/data/tick_data_coordinator.py`
   → `get_tick_data_coordinator()` 从 `settings` 构造；`begin_cycle` / `get` / `end_cycle` 加墙钟闸；新增 `prefetch`；
2. `app/services/paper_trading_intraday.py::_step_load_intraday_candidates`
   → 调用 `prefetch`；
3. `app/services/strategy_runtime.py::_with_tick_data_loader`
   → 换掉 `stockdb_mcp_enabled` 硬门控。

**实现要点**

1. **settings 接线**（plan §4.5 表）：`tick_max_fetches_per_cycle=300`、
   `tick_max_fetches_per_day=72000`、`tick_cache_ttl_seconds=90.0`、
   `tick_negative_cache_ttl_seconds=120.0`、`tick_fetch_timeout_seconds=4.0`。
   `DEFAULT_*` 常量**保留**作为 settings 缺失时的回退（`getattr(settings, ..., DEFAULT_...)`），
   **不要删常量**——其他地方可能引用。
2. **墙钟闸**：`begin_cycle` 初始化远程 fetch 计时；`get` 进入远程取数前检查
    已累计的实际远程窗口是否超过 `settings.tick_cycle_fetch_budget_seconds`，超出即返回
    `budget_exhausted` 让路并计入 `_cycle_outcome_counts`；不把候选加载或策略评估时间计入预算。
   **只拦远程取数，缓存命中不受影响**——否则周期后半段所有因子直接 MISSING。
3. **`prefetch(symbols, trade_date, workers=None)`**：`ThreadPoolExecutor`，
   `workers` 默认 `settings.tick_prefetch_workers`（4）；内部走同一个 `get`
   （从而受周期预算、日预算、墙钟闸、12 qps 桶全部约束）；
   统计预取成功数与耗时；**必须捕获所有异常**，预取失败不得影响周期。
4. **调用位置**：`_step_load_intraday_candidates` 中 `begin_cycle` 之后、**候选裁剪之后**
   调 `prefetch(state.candidates, trade_date)`。
   反例：裁剪前调用 → 会对被裁掉的标的白烧配额。
   `should_enable_lane('tick_data')` 降载门禁**保持不动**，降载时不预取。
5. **`_with_tick_data_loader` 门控**：把 `not settings.stockdb_mcp_enabled` 换成
   「任一 tick 后端可用」（与 T3 的 `tick_backend_enabled` 判据一致，建议直接复用该函数，
   避免两处判据漂移）。`allow_fetch` 语义保持不变。
6. **`end_cycle` 统计**：增加 `prefetch_hits` / `prefetch_elapsed_seconds` /
   `budget_exhausted`，随 `manifest["tick_data_coordinator"]` 落到会话 manifest（plan §6）。
7. 线程安全：`prefetch` 与 `get` 共用 `self._lock`（`RLock`），注意**不要在持锁期间发网络请求**。

**验收标准**

| 检查 | 标准 |
|---|---|
| 参数生效 | `manifest.tick_data_coordinator.max_fetches_per_cycle == 300`、`cache_ttl_seconds == 90` |
| 新鲜命中 | `outcome_counts.fresh > 0`；`stale_rejected` 占比 **< 20%**（以非缓存、非预算让路结果为分母） |
| 周期安全 | `cycle_duration_seconds` 不超 60s（`deadline_ratio < 1`）；tick 实际远程窗口受 25s 预算控制，预取阶段允许出现 `budget_exhausted` |
| 全池轮转 | `rr_pass_id` 每周期至少 **+1** |
| 预取生效 | `prefetch_hits > 0`、`prefetch_elapsed_seconds` 在 25~30s 量级 |
| 无上游反噬 | 无 `source_cooldown_reason`、无连续 `timeout`；客户端 `snapshot()` 中 RST 计数为 0 |
| 降载兼容 | `should_enable_lane('tick_data')` 为假时不预取、不取数（行为与改造前一致） |

**禁止事项**

- 禁止删除 `DEFAULT_*` 常量；
- 禁止让墙钟闸拦住**缓存命中**路径；
- 禁止在候选裁剪前预取；
- 禁止改动 `should_enable_lane('tick_data')` 降载门禁；
- 禁止在协调器内绕过 12 qps 令牌桶自建限速；
- 禁止把 `tick_max_fetches_per_cycle` 等默认值改成「更保守的值」（KD-7 已定档）。

---

## T6 龙虎榜席位镜像落地

**背景**  
plan §1.1 的历史基线为 `billboard_daily` 0 行；三张 `datacenter-web` 报表 T+0 可用，`pageSize=500` 必须依据 `result.pages/count` 翻页并校验完整性。KD-8：消费聚合优先 ALL，持久层席位身份为 `(symbol, trade_date, abnormal_code, direction, rank)`；同名“机构专用”不能按席位名折叠。KD-9：`replace_billboard_rows` 按日全删重插，两源同日会互相覆盖。

**改动文件**

1. `app/services/data/eastmoney_quote_client.py` → 复用 T1 的 `fetch_datacenter_report`，
   新增三张报表的取数与字段映射（映射表见 plan §5.3）；
2. `app/services/stockdb_mcp_mirror_service.py::mirror_billboard` → 接入东财分支；
3. `app/services/data/akshare_market_flow_provider.py::get_dragon_tiger_standardized`
   → 放开镜像兜底门控。

**实现要点**

1. **必须同时写两类行**（KD-8）：
   - `RPT_DAILYBILLBOARD_DETAILSNEW` → `direction='ALL'`、`sales_depart_name=''` 汇总行（约 57 行）；
   - `RPT_BILLBOARD_DAILYDETAILSBUY/SELL` → `direction='buy'/'sell'` 席位行（各约 285 行）。
   反例：只写席位行 → 消费侧会把营业部流水当股票级净额聚合，且无法与 AkShare 汇总口径稳定比对。
2. **`rank` 必须自己生成**：在同 `symbol + abnormal_code + direction` 分组内，
   buy 行按 `BUY` 降序、sell 行按 `SELL` 降序，赋 `1..N`；ALL 行固定 `rank=0`。`rank` 为空会撞 `uq_billboard_row_v2` 或被规范化为错误身份。
3. **单位是元**：`RPT_DAILYBILLBOARD_DETAILSNEW` 与 AkShare `stock_lhb_detail_em` 同为**元**，
   **不要 `÷1e4`**（这一点与资金流相反，容易串）。
4. **`source='eastmoney_billboard'`**。
5. **KD-9 触发条件**：仅当「MCP 分支被跳过 **或** MCP 写入 0 行」时才执行东财分支。
   反例：无条件执行 → `replace_billboard_rows` 全删重插会把 MCP 当日数据抹掉。
6. **消费侧门控**：`get_dragon_tiger_standardized` 的镜像兜底条件从
   `settings.stockdb_mcp_billboard_enabled` 改为
   `settings.stockdb_mcp_billboard_enabled or settings.eastmoney_billboard_seat_mirror_enabled`。
   AkShare 主源路径**保持不动**（当前它在正常工作，本次属增强不是替换，plan §10.6）。
7. `trade_date` 格式：`filter=(TRADE_DATE='YYYY-MM-DD')`，注意带横杠；
   报表返回的 `TRADE_DATE` 可能带时间部分，落库前须裁到日期。
8. 报表返回空（非交易日 / 尚未发布）→ `EastmoneyDataMissing` → **跳过、不写空行、不清表**。

**验收标准**

| 检查 | 标准 |
|---|---|
| 行数 | `billboard_daily` 当日 ≈ **57** 条 `direction='ALL'` 行 + ≈ **570** 条席位行 |
| rank 完整 | 席位行 `rank` 全部非空，且同 `(symbol, abnormal_code, direction)` 内为连续 `1..N` |
| 聚合正确 | `load_billboard_daily('<T>')` 返回行数 == 当日上榜**股票数**（不是被折叠成 1 条/票） |
| 值级一致 | 与 AkShare `get_dragon_tiger_standardized` 同日 `net_buy` 偏差 **< 1%**（同为元口径） |
| 幂等 | 重复执行不产生重复行（`uq_billboard_row_v2`：`symbol, trade_date, abnormal_code, direction, rank`） |
| 不互相覆盖 | MCP 当日有产出时，东财分支**不执行**，`source` 只有 `stockdb_mcp` |

**禁止事项**

- 禁止只写席位行不写 `ALL` 汇总行（KD-8）；
- 禁止 `rank` 留空或全填同一值；
- 禁止把金额 `÷1e4`（龙虎榜是**元**口径）；
- 禁止在 MCP 已写入当日数据时执行东财分支（KD-9）；
- 禁止改动 AkShare 龙虎榜主源路径；
- 禁止在报表返回空时清表或写占位行。

---

## T7 数据源登记 / 字段契约更新 + 本清单回填

**背景**  
`docs/datasource/data-source-blocklist.md` 2026-04-29 的记录把「两组域名不可用」写成了
「东财资金流接口不可用」（plan §1.2）。本次以 qh 实测（`push2his` 系 0/100 vs
`push2test`/`push2delay` 40/40）**推翻全量禁令，改为 host 级禁令**——这是用户明确批准的裁决，
必须在登记文档里留下依据与边界，防止后续 agent 再次误读或自行放开被 block 的 host。

**改动文件**

1. `docs/datasource/data-source-blocklist.md` §1.1；
2. `docs/datasource/data-source-registry.md` §17；
3. `app/services/field_data_contracts.py`；
4. 本文（状态列 + 变更记录）与 plan（回填实测验收结果）。

**实现要点**

1. **blocklist §1.1 改写**：明确禁令对象是 **5 个具体 host**——
   `push2his.eastmoney.com` / `82.push2his.eastmoney.com` / `90.push2his.eastmoney.com` /
   `push2.eastmoney.com` / `82.push2.eastmoney.com`（qh 实测 0/100，四种连接模式均 0/25）；
   同时登记 `push2test` / `push2delay` 复测 20/20 可用。
   写清**三条硬性约束**：① 只做 fallback 不做主源；② host 白名单硬编码在
   `eastmoney_quote_client.py`，不得通过配置放开；③ **禁止 DNS monkey-patch**（plan §7）。
   **保留原 2026-04-29 记录不删**，以「后续复测修正」形式追加，保持决策可追溯。
2. **registry §17 增补**三条链路：当前状态、代码入口（函数级）、开关名、限速与分层预算；明确 quote host 只服务资金流/tick，龙虎榜走独立 `datacenter-web`，并回填资金流 1589 标的、龙虎榜 57+570 行与 tick manifest 生产基线。
3. **`field_data_contracts.py`**：
   - `money_flow_daily.net_amount_main` 的 `source` 说明补充东财兜底与 `source` 列取值（`stockdb_mcp` / `eastmoney_fflow`），**万元单位契约不变**；
   - `billboard_daily.stockdb_mcp` 补充东财席位镜像来源与**元**口径；
   - 新增描述性 field key `tick_data.stockdb_mcp` 与 `tick_data.eastmoney_details`：前者累计量差分，后者单笔 `trade_volume` + 累计 `volume` + `bs=1/2/4`，仅当日、lag>15 分钟时 MISSING_DATA。
   不改存储 schema、不改既有单位语义；禁止用组合键掩盖两后端差异。
4. **回填**：把 T2/T3/T4/T5/T6 的实际验收数值（覆盖率、`stale_rejected` 占比、行数、偏差）
   写进 plan §6 对应行的「实测」注记与本文变更记录。

**验收标准**

- blocklist §1.1 读完后，一个没有上下文的 agent 能明确回答「哪 5 个 host 禁用、哪 2 个可用、
  可用的能用在什么范围」；
- registry §17 中三条链路各有：开关名、代码入口、限速、覆盖率基线；
- `field_data_contracts` 只新增/更新描述性契约，`git diff` 中无存储 schema 或既有单位语义变更；
- 本文状态总表全为 `DONE`，变更记录有对应条目。

**禁止事项**

- 禁止删除 2026-04-29 的原始禁令记录（决策必须可追溯）；
- 禁止在 blocklist 里写成「东财已全面解禁」——**只解禁 2 个 host 的 3 条能力**；
- 禁止改 `field_data_contracts` 的既有单位契约或存储 schema 声明；
- 禁止新建额外文档（本文 + plan 已是全部文档交付物）。

---

## 变更记录

| 日期 | ID | 实际改动文件 | 验收结果 |
|---|---|---|---|
| 2026-08-12 | - | 新建本文 + `eastmoney-fallback-integration-plan-20260812.md` | 文档交付完成，后续已按 T1~T7 实施并回填状态 |
| 2026-08-12 | T1 | `app/services/data/eastmoney_quote_client.py` | DONE：按域熔断、分类计数、host 快照、逐请求令牌与 datacenter-web `pages/count` 完整分页已落地；qh 读回 2024-09-30 BUY 报表 580=500+80，breaker closed，host 计数正常 |
| 2026-08-12 | T2 | `app/services/data/akshare_market_flow_provider.py`、`app/services/data/stockdb_mcp_mirror_store.py`、`app/services/stockdb_mcp_mirror_service.py` | DONE：qh 持久化 `eastmoney_fflow` 1589 行/标的，checkpoint completed=1582、retryable_failed=9；样本经 loader/factor 读回 source、lag 和万元值正确 |
| 2026-08-12 | T3 | `app/services/data/itick_provider.py` | DONE：MCP 优先、东财仅当日 count=200 fallback，复用日期/15 分钟门禁，backend=eastmoney_details，失败 fail-closed；qh 实取今日标的因 `intraday_lag` 正确拒绝陈旧数据，昨日请求未发东财且返回 fail-closed |
| 2026-08-12 | T4 | `app/domain/factors/order_flow.py` | DONE：检测 bs+trade_volume 后剔除 bs=4，使用单笔增量与方向标志，复用客户端常量并记录剔除量；旧累计差分分支保留，静态编译通过 |
| 2026-08-12 | T5 | `app/services/data/tick_data_coordinator.py`、`app/services/paper_trading_intraday.py`、`app/services/strategy_runtime.py` | DONE：qh active session manifest 读回 remote_fetches=140、fresh=140、timeouts=0、budget_exhausted=0、rr_pass_id=9；客户端 tick ok=679、breaker closed |
| 2026-08-12 | T6 | `app/services/data/eastmoney_quote_client.py`、`app/services/stockdb_mcp_mirror_service.py`、`app/services/data/stockdb_mcp_mirror_store.py`、`app/services/data/akshare_market_flow_provider.py`、`app/db/models.py`、`app/db/engine.py` | DONE：qh 上游 57/285/285；修复旧唯一键静默折叠后持久化 57/285/285=627、重复键 0、比率百分数读回正确 |
| 2026-08-12 | T7 | `docs/datasource/data-source-blocklist.md`、`docs/datasource/data-source-registry.md`、`app/services/field_data_contracts.py`、本文、`eastmoney-fallback-integration-plan-20260812.md` | DONE：恢复 2026-08-04 历史记录并追加 host 级修正；registry/字段契约补充分页、来源、单位、限速和累计预算口径。qh 生产覆盖率与 manifest 已由 V1 验收读回；仅 `main_money_flow` 正式日级决策快照受 15:35 时间门禁，单列 V2 跟踪。 |
| 2026-08-12 | review-fix | `eastmoney_quote_client.py`、`akshare_provider_base.py`、`stockdb_mcp_mirror_service.py`、`stockdb_mcp_mirror_store.py`、`itick_provider.py`、`tick_data_coordinator.py`、两份 datasource 文档 | 已修复评审 P0/P1/P2 代码项：datacenter 分页与完整性校验、tick 空详情不熔断且逐请求取令牌、部分龙虎榜报表降级、MCP 错误保留 retryable、比率 ×100、预算累计 tick 取数窗口、ProviderResult 导入、空写保护、data_missing checkpoint；本地 compileall、diff check、核心格式与 F821/F401 检查通过
| 2026-08-12 | review-plan-sync | `eastmoney-fallback-integration-plan-20260812.md`、`eastmoney-fallback-integration-tasklist-20260812.md`、`data-source-blocklist.md`、`stockdb_mcp_mirror_store.py` | 历史阶段记录：追加分页/部分发布/MCP retryable/确定性缺失/空写/单位与预算裁决；当时 V1 尚未取得，后续已由 2026-08-13 V1 条目闭环 |
| 2026-08-13 | review-acceptance-gate | `eastmoney-fallback-integration-plan-20260812.md`、本文 | 历史门禁记录：明确静态检查不等于生产验收；后续分页、持久状态、tick manifest 与消费接入证据已由 V1 读回 |
| 2026-08-13 | review-single-implementation | `app/services/data/akshare_market_flow_provider.py`、`eastmoney-fallback-integration-plan-20260812.md`、本文 | 统一 MarketFlowProvider 的 Eastmoney 龙虎榜直连兜底到 `EastmoneyQuoteClient.fetch_datacenter_report`，移除固定 `pageNumber=1` 第二套实现；避免同一分页口径双实现漂移。 |
| 2026-08-13 | review-billboard-row-identity | `app/db/models.py`、`app/db/engine.py`、`app/services/data/stockdb_mcp_mirror_store.py`、`eastmoney-fallback-integration-plan-20260812.md`、本文 | qh 读回发现 BUY 285→273、SELL 285→249：同名“机构专用”被旧唯一键静默折叠。改为 `(symbol, trade_date, abnormal_code, direction, rank)` 唯一身份，ALL 行 rank=0，并补现网幂等 DDL。 |
| 2026-08-13 | review-active-session-wiring | `app/services/stockdb_mcp_group_migration.py`、`app/main.py`、`eastmoney-fallback-integration-plan-20260812.md`、本文 | qh 读回发现 live 组已启用 `main_money_flow`，但 active session 5 冻结成员缺失、决策调用为 0。新增启动时幂等最小回填：仅当日级尚未执行的 active session 追加成员/指纹，并只补缺失的 `min_triggered_hunts_for_open` 安全门禁。 |
| 2026-08-13 | V1-qh-production-acceptance | `q-hunter:20260813-101719-d7da49e`、`money_flow_daily`、`billboard_daily`、`stockdb_mcp_task_checkpoints`、active session 5 manifest/冻结快照 | qh 新进程验收完成：分页 580=500+80；龙虎榜修复后持久化 57+285+285=627、重复键 0；资金流 1589 标的、failed checkpoint 保持 retryable；tick manifest fresh=140/140、timeouts=0，客户端 679 次成功且熔断关闭；active session 已补入 `main_money_flow` 成员/指纹/安全门禁并实读因子 source=`eastmoney_fflow`。正式日级决策快照须等待下一次 15:35 流程，不提前伪造。 |
| 2026-08-13 | review-document-full-audit | datasource 四份权威文档、architecture/group/strategy 三份说明、两份 harness plan/tasklist、Junie plan、daily-ops skill、`stockdb_mcp_shadow_service.py`、`display_status.py` | 全量核查修正：移除旧 12/2880/900/180 协调器口径、旧可用 host 结论、龙虎榜旧唯一键、冻结 session 绝对表述和“待部署”状态；MCP 全局风险分层收口为 observe 单一 `main_chain_fallback` 证据矩阵，unknown/degraded 只作上游观察，blocked 未受保护才进主链风险。最终已部署 `q-hunter:20260813-111703-d7da49e`；dashboard 读回 `risks=[]`、`observations=[online_mcp unknown]`，daily-ops 读回 MCP 仅 suggestions、risks=0；运行时已读回 `tick_data.stockdb_mcp` 与 `tick_data.eastmoney_details` 两个描述性契约，不涉及存储 schema。 |
| 2026-08-13 | V2-time-gated-observation | qh 15:35 日级流程、`decision_snapshots` | PENDING（时间门禁）：active session 5 已具备 `main_money_flow` 成员/指纹/因子输入；需在 2026-08-13 15:35 日级流程完成后读回正式 `main_money_flow` 决策快照。不得提前手工补跑交易或用盘中快照冒充。 |
| 2026-08-13 | review-round2-startup-safety | `app/db/engine.py`、`app/main.py`、`app/services/stockdb_mcp_group_migration.py` | P1-N1：席位唯一索引迁移独立连接+先去重后建索引，失败不阻断启动。P1-N2：启动期快照回填外层与 lifespan 均吞异常。P1-N3 此前已 `gitignore docs/ref/` 且未入库。 |
| 2026-08-13 | review-round2-prefetch-billboard | `tick_data_coordinator.py`、`paper_trading_intraday.py`、`stockdb_mcp_mirror_store.py` | P2-B：prefetch 按 `min(budget, remaining-30s)` 收紧本轮墙钟。P2-C/D：聚合去重键补 `direction`，`None` 金额不再相减。P2-A 并发墙钟口径已回写 plan §4.5/§6。 |
| 2026-08-13 | review-round2-p3 | `eastmoney_quote_client.py`、`akshare_market_flow_provider.py`、`itick_provider.py`、`strategy_runtime.py`、`stockdb_mcp_mirror_service.py`、`data-source-blocklist.md` | P3-1 盘中/夜间龙虎榜拆域；P3-2 money_flow 空数组不计熔断且冷却 300s；P3-3 异常失败计数不再把已成功算进去；P3-4 gap-fill `limit=1`；P3-6 日预算单独计数；P3-9 公开 `tick_backend_enabled`；P3-12 补回 2026-08-04 替代链原文；lint ISC004/LOG014。 |
| 2026-08-13 | review-round2-ratify-scope | `app/main.py`、`app/api/strategy_groups.py`、`app/services/stockdb_mcp_group_migration.py`、plan §6.1 | 用户追认席位唯一键含 `rank`。冻结快照回填从 `lifespan` 拆除，改为显式 `POST /api/strategy-groups/backfill-active-session-main-money-flow`；可指定 `session_id`；返回 `safety_gate_updated`；调用即视为人工确认。 |
| 2026-08-13 | review-round3-prefetch-budget | `tick_data_coordinator.py`、`engine.py`、`eastmoney_quote_client.py`、`itick_provider.py`、`eastmoney-datasource-api.md`、plan §4.5/§6.1 | P1-N4：`prefetch` 改为 `get(..., budget_seconds=)` 按调用软上限，不再改写单例预算；`begin_cycle` 从 settings 重读。P2-E：`uq_billboard_row_v2` 已存在则跳过全表 DELETE。P2-F：追回北向两条实测与其余 10 个接口历史评估。P3：money_flow 全空归 `EastmoneyDataMissing`；历史日 degrade_reason 文案对齐；`end_cycle` 顶层暴露 `day_budget_exhausted`。 |
| 2026-08-13 | review-round4-empty-anomaly | `eastmoney_quote_client.py`、`akshare_market_flow_provider.py`、`stockdb_mcp_mirror_service.py`、`tick_data_coordinator.py`、plan §4.5/§6.1/§9 | P1：`data=None` 才允许 `empty_completed`；双 host 全空写 `retryable_failed`；东财 checkpoint 并入 `checkpoint_updates` 走 anomaly。P2：重叠 session 的 `begin_cycle` 不清零，`end_cycle` 末 holder 才推进 pass；plan 改为全局 300/25s 口径。P3：gap-fill 逐票落库；prefetch 遇 `budget_exhausted` 收手并计 `prefetch_skipped`。 |
