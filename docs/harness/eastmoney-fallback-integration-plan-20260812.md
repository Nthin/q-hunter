---
title: "eastmoney-fallback-integration-plan-20260812.md"
---

<!-- 已于 2026-08-20 退役：StockDB 公共 MCP 全链路已下线，不再接入 q-hunter 主链。保留正文供历史追溯。 -->

# 东方财富直连兜底接入方案（资金流 / 逐笔 / 龙虎榜席位）

日期：2026-08-12  
范围：`money_flow_daily` 兜底 + `tick` 后端 + `billboard_daily` 补缺 + `TickDataCoordinator` 放宽  
裁决：**推翻** `docs/datasource/data-source-blocklist.md` 2026-04-29 的「东财资金流全量禁令」，改为 **host 级禁令**  
配套任务清单：`docs/harness/eastmoney-fallback-integration-tasklist-20260812.md`（编码 agent 按 T1~T7 执行并回写状态）

> 本文是本次改造的**唯一事实源**。任务清单只登记「做什么 / 怎么验收」，任何设计冲突以本文为准；
> 若实现过程中发现与本文冲突的代码现状，**在任务清单里标 `BLOCKED` 并说明**，不要自行改设计。

---

## 1. 背景与证据

本节所有数字均来自 **qh 生产环境实测**（`ssh qh` → `docker exec q_hunter_app`），
**不采信** `docs/datasource/data-source-registry.md` 的文字描述——实测显示登记表与现网严重不符。

### 1.1 现网三处缺口

| 维度 | registry §17 描述 | qh 实际运行（2026-08-08 ~ 08-12） |
|---|---|---|
| `money_flow` | 「唯一源，`main_money_flow` 已 ENABLED」 | **实质死亡**。`money_flow_daily` 最新 `2026-08-07`（lag=3，已超契约 2）；日覆盖 07-30 **1197** → 08-03 **784** → 08-05 **436** → 08-07 **140** → 08-10 起 **0**；日志 `StockDB MCP 熔断开启 domain=money_flow：连续 5 次失败，冷却 1800s` 自 08-11 起每 30 分钟循环；近 4 天 **10 万条**决策快照中 `main_money_flow` **一次未出现** |
| `tick` | 「4 个 tick 策略已 ENABLED 并进入盘中链」 | **零产出**。`impact_sweep_recovery` / `intraday_execution_follow` / `liquidity_crash_recovery` 近 4 天 **96245 / 96245 全部 `missing_data`，触发 0 次** |
| 龙虎榜镜像（2026-08-12 接入前基线） | 「镜像表已建立」 | 当时 `billboard_daily` **0 行**；2026-08-13 V1 已写入 627 行，见 §11.5 |

结论：`tick` 与 `money_flow` 属于「名义 ENABLED、事实 100% 无数据」，缺口分母足够大，值得引入非官方兜底源。

### 1.2 host 复测矩阵（5 轮 × 跨 12 分钟 × 约 1500 次真实请求）

| host | 解析 IP | 结果 |
|---|---|---|
| `push2his.eastmoney.com` | 61.129.129.199 | **0/20，全部 `RemoteDisconnected`** |
| `82.push2his.eastmoney.com` | 140.207.67.156 | **0/20，全部 `RemoteDisconnected`** |
| `90.push2his.eastmoney.com` | 117.184.40.129 | **0/20，全部 `RemoteDisconnected`** |
| `push2.eastmoney.com` | 61.129.129.196 | **0/20，全部 `RemoteDisconnected`** |
| `82.push2.eastmoney.com` | 43.144.251.121 | **0/20，全部 `RemoteDisconnected`** |
| **`push2test.eastmoney.com`** | 8.132.95.14 | **20/20 成功，p50 = 0.14s** |
| **`push2delay.eastmoney.com`** | 101.226.30.136 | **20/20 成功，p50 = 0.04s** |

额外做了 keep-alive / `Connection: close` / 每次新建 session / 带 `Retry(3)` **四种连接模式 × 25 次**的对照：
push2his 系在**任何模式下都是 0/25**，push2test / push2delay 在**任何模式下都是 25/25**。

> **裁决依据**：blocklist 2026-04-29 记录的 `RemoteDisconnected` **真实且持续**，但它只发生在
> `push2his` / `push2` 两组域名上。当年的结论写成了「东财资金流接口不可用」，实际是
> 「这两组域名对 qh 出口 IP 不可用」。**禁令对象应当是具体 host，不是东财接口本身。**

### 1.3 口径比对

**资金流**：取 `money_flow_daily` 中 2026-08-07 的 8 只票，与东财 `fflow/daykline` 同日同票逐字段比对：

- **8/8 命中**；东财值 `÷1e4` 后与表中「万元」值逐字段一致，`main` / `xl` / `large` / `mid` / `small` 多数偏差 **0.000%**；
- `net_pct_main` 最大**绝对**偏差 **0.08**（百分点）；
- 个别票（000551、000620）在中/小单档有 1.3%~14% 偏差，属盘后修正差异，主力净额 `main` 偏差仅 **1.3%**。

> 即 **StockDB MCP `get_money_flow` 的上游本来就是东财同源数据**，字段可直接映射到现有
> `money_flow_daily` schema，`field_data_contracts` 的万元契约只需 `÷1e4`，**零结构改动**。

**逐笔**：`stock/details/get` 剔除 `bs=4`（集合竞价虚拟撮合）后 Σ`trade_volume` 与东财日 K `volume` 对账：

| 标的 | 分笔条数 | Σvol（含 bs=4） | 剔除 bs=4 后 | 日 K volume | 偏差 |
|---|---|---|---|---|---|
| 600519 | 3841 | 42191 手 | 35062 | 35060 | **0.0057%** |
| 000001 | 4491 | 698873 手 | 633597 | 632950 | **0.1022%** |
| 300750 | 4813 | 224227 手 | 202444 | 202364 | **0.0395%** |

**不剔除 bs=4 会让成交量高估 10~20%**，且会显著拉偏 abr（000001 实测：`ABR`=0.4503 → `ABR_ex4`=0.4967）。

### 1.4 吞吐、覆盖率与深度

| 指标 | 实测值 |
|---|---|
| 限速安全线 | **≤15 qps 零 RST**（p50 0.13s / p95 0.15s）；20~30 qps 起服务端排队（p95 ≈ 4.1s）且吞吐**封顶约 10 qps**，加并发无收益 |
| 批量稳定性 | 660 次连续批量请求 **0 次 RST**；加压后复检 push2test / push2delay 仍 10/10 OK，全程未被封 IP |
| 资金流全市场耗时 | 600 只 **52.6s @ 11.4 qps** → 全市场（约 5900 只）约 **8.6 分钟**，盘后批可接受 |
| 资金流覆盖率 | 抽样 140 只（60x/000/002/300/688/BJ/other 各 20）→ **137 只有数据**；无数据的均为停牌/退市（`data=None`，79/79 稳定复现，`price=0`） |
| 资金流时效 | **T+0**：2026-08-12 21:00 已能取到 08-12 当日资金流（优于 StockDB 的 T-1） |
| 资金流历史深度 | `fflow/daykline` 硬上限 **67 个交易日**，`lmt` 再大无效 |
| 逐笔 payload | `pos=-200` → **5.2KB / 0.12s**；全日 `pos=-12000` → 3841~4813 笔 |
| 龙虎榜 | `RPT_DAILYBILLBOARD_DETAILSNEW` 57 行/日；`RPT_BILLBOARD_DAILYDETAILSBUY/SELL` 各约 285 行/日（牛市可超过 500）；`pageSize=500` 按 `result.pages/count` 翻页，通常 3 次请求/日，T+0 |

---

## 2. 当前代码边界

以下为**将被改动**的落点及其现状（行号为 2026-08-12 快照，实现时以函数名定位为准）。

| 文件:行 | 函数 | 现状 |
|---|---|---|
| `app/services/data/akshare_market_flow_provider.py:1184` | `get_stock_money_flow_daily` | 兼容签名内受东财双开关门控；由 `mirror_money_flow` gap-fill 调用，成功返回同契约 `ProviderResult(OK)`，失败 fail-closed |
| `app/services/data/akshare_market_flow_provider.py:754` | `get_dragon_tiger_standardized` | AkShare 主源保持不动；镜像兜底分支由 `stockdb_mcp_billboard_enabled or eastmoney_billboard_seat_mirror_enabled` 门控 |
| `app/services/stockdb_mcp_mirror_service.py:226` | `mirror_money_flow` | 逐票 `self._provider.get_money_flow` → `store.normalize_money_flow_row` → `store.upsert_money_flow_rows`；命中硬停止（熔断 / 预算耗尽）时 **`break` 直接跳出循环**，剩余标的当日永久缺失 |
| `app/services/stockdb_mcp_mirror_service.py:849` | `mirror_billboard` | MCP 有非空产出直接完成；MCP 缺失/错误时按东财 ALL+席位镜像，并保留对应 checkpoint 重试语义 |
| `app/services/data/stockdb_mcp_mirror_store.py:139` | `normalize_money_flow_row` | `source` **写死** `MIRROR_SOURCE`；单位契约 = **万元** |
| `app/services/data/stockdb_mcp_mirror_store.py:411` | `load_mirrored_money_flow_symbols` | 返回指定 `trade_date` 已镜像的 symbol 集合（gap-fill 的差集来源） |
| `app/services/data/stockdb_mcp_mirror_store.py:737` | `replace_billboard_rows` | 按 `trade_date` **全删重插**（幂等，但两源同日会互相覆盖） |
| `app/services/data/stockdb_mcp_mirror_store.py:1456` | `load_billboard_daily` | 优先取 `direction='ALL'` 汇总行；无 ALL 时兼容性聚合按 symbol 内 `(abnormal_code, direction, rank)` 去重，与持久层唯一身份同口径；金额缺失时不得对 `None` 做减法 |
| `app/services/data/itick_provider.py:34` | `tick_backend_enabled` | 任一 tick 后端开启即可；MCP 优先，东财仅当日兜底；MCP 连续超时后 30s 短路再探测 |
| `app/services/data/itick_provider.py:122` | `get_tick_data` | MCP 优先、东财仅当日 fallback；统一过日期/15 分钟门禁，异常 fail-closed |
| `app/services/data/itick_provider.py:271` | `_wrap_mcp_result` | 日期门禁：tick 日期须落在 `trade_date` 当日 |
| `app/services/data/itick_provider.py:431` | `_reject_intraday_lag` | 目标日=当日时，最新 tick 滞后 > `_MAX_INTRADAY_TICK_LAG_SECONDS`（15 分钟）即拒 |
| `app/services/data/tick_data_coordinator.py:32-41` | `DEFAULT_*` | 当前缺省为 `MAX_FETCHES_PER_CYCLE=300`、`PER_DAY=72000`、`CACHE_TTL=90.0`、`NEGATIVE_TTL=120.0`、`FETCH_TIMEOUT=4.0`、`TICK_COUNT=200`、周期远程窗口 25s、预取 4 线程；MCP provider 另有 2880 次/日预算 |
| `app/services/data/tick_data_coordinator.py:836` | `get_tick_data_coordinator` | 从 settings 接线 300 次/周期、72000 次/日、TTL 90/120s、4s timeout；DEFAULT_* 仅作 getattr 回退；墙钟只累计远程 fetch 窗口并支持预取 |
| `app/services/data/tick_data_coordinator.py:112 / 136` | `begin_cycle` / `end_cycle` | 已落地实际远程窗口预算、并发预取、outcome/source cooldown 与 manifest 统计 |
| `app/services/strategy_runtime.py:955` | `_with_tick_data_loader` | 复用 `tick_backend_enabled()`；MCP 或 Eastmoney 任一后端启用即可注入 loader |
| `app/services/paper_trading_intraday.py` | 候选加载/执行步骤 | `begin_cycle` 后、候选裁剪后按 lane 门禁预取；周期末把 coordinator/client snapshot 写入 manifest |
| `app/domain/factors/order_flow.py:23` | `compute_abr` | 有 `bs+trade_volume` 时走东财真实方向分支并剔除 `bs=4`；无该字段时保留 StockDB 累计差分/靠档路径 |

### 2.1 立项时 WIP 基线（历史记录；当前均已部署）

> 下表保留 2026-08-12 接手时的工作区形态，用于解释方案来源；当前完成态与生产证据以 §6、§11.5 和 tasklist 变更记录为准。

| 文件 | 立项时状态 | 已有内容 |
|---|---|---|
| `app/core/config.py` | 当时已改未提交（`+33` 行） | **14 个新配置项**：`eastmoney_fallback_enabled=True` / `eastmoney_quote_max_qps=12.0` / `eastmoney_quote_timeout_seconds=6.0` / `eastmoney_money_flow_fallback_enabled=True` / `eastmoney_money_flow_history_days=10` / `eastmoney_tick_enabled=True` / `eastmoney_billboard_seat_mirror_enabled=True` / `tick_max_fetches_per_cycle=300` / `tick_max_fetches_per_day=72000` / `tick_cache_ttl_seconds=90.0` / `tick_negative_cache_ttl_seconds=120.0` / `tick_cycle_fetch_budget_seconds=25.0` / `tick_prefetch_workers=4` / `tick_fetch_timeout_seconds=4.0` |
| `app/services/data/eastmoney_quote_client.py` | 当时新增未提交（约 500 行） | `BLOCKED_HOSTS` / `USABLE_HOSTS` / `HISTORY_HOSTS` / `REALTIME_HOSTS`；`EastmoneyDataMissing` / `EastmoneyUnavailable`；`to_secid()`（显式覆盖北交所 8xx/920/430）；`EastmoneyQuoteClient`（`TokenBucket` 限速 + `trust_env=False` 关代理 + UA 轮换 + `_get_rows` 换 host）；`fetch_money_flow_daily`（÷1e4）；`fetch_tick_details`（`bs` + `trade_volume` + 累计 `volume`）；`get_eastmoney_quote_client()` 进程级单例 |
| `scripts/eastmoney_capability_probe.py` | 当时新增未提交（约 899 行） | 只读能力探针，`--suite hosts/tick/flow/rate/latency/extra`，验收阶段直接复用 |

---

## 3. 关键决策（KD-1 ~ KD-9）

### KD-1 host 白名单硬编码

只允许 `push2test.eastmoney.com` / `push2delay.eastmoney.com`。`BLOCKED_HOSTS` 常量保留作取证，
**任何代码路径不得回连**，也**不得**通过配置项放开。依据：§1.2 的 0/100 vs 40/40。

### KD-2 按接口固定 host（`docs/ref` 的「顺序轮换」在 qh 上是错的）

能力矩阵（实测）：

| 接口 | `push2test` | `push2delay` |
|---|---|---|
| `fflow/daykline`（日频资金流） | ✅ 15 条 | ⚠️ 只给 1 条（当日） |
| `fflow/kline klt=1`（分钟资金流） | ❌ 恒空 | ✅ 240 条 |
| `stock/kline`（日 K / 分钟 K） | ✅ | ❌ 恒空 |
| `stock/details`（逐笔成交） | ✅ | ✅ |
| `trends2`（分时） | ✅ 256 点 | ✅ 256 点 |
| `clist`（全 A 列表） | ✅ total=5894 | ✅ |
| `stock/get`（实时快照） | ✅ | ✅ |

故 `HISTORY_HOSTS = (push2test, push2delay)`（资金流 / 逐笔走这条），`REALTIME_HOSTS` 顺序相反。

失败分类**必须**区分三态（已在 `_get_rows` 实现，后续不得弱化）：

- HTTP/网络异常 → 换 host；
- `data` 非空但 `klines` / `details` **为空数组** → **该 host 无此能力**，换 host（不这样做会静默拿到空数据）；
- `data=None` → 标的退市 / 不存在（79/79 稳定复现）→ **不重试、不换 host**，抛 `EastmoneyDataMissing`，计为**确定性无数据**。

### KD-3 进程级单例客户端 + 12 qps 统一令牌桶

依据 §1.4：≤15 qps 零 RST，20~30 qps 服务端排队且吞吐反降。取 **12 qps**（留 20% 余量）。
**资金流 / 逐笔 / 龙虎榜共享同一个桶**，避免三条链路各自打满上游。客户端为进程内单例
（`get_eastmoney_quote_client()`），所有并发线程共用一个 `requests.Session` + 一个 `TokenBucket`。

### KD-4 资金流用「就地实现 + 缺口补齐 pass」

用户已选形态 (b)：在既有兼容签名 `get_stock_money_flow_daily` 里**就地实现**东财取数，
不新建 `eastmoney_money_flow_provider.py`。

`mirror_money_flow` 在 MCP 轮次结束后（**包括熔断 `break` 之后的路径**）追加一个 **gap-fill pass**，
只补 `load_mirrored_money_flow_symbols(trade_date)` **未覆盖**的标的。兜底行 `source='eastmoney_fflow'`，
单位 `÷1e4` 对齐万元契约，`money_flow_daily` schema 与 `field_data_contracts` **零结构改动**。

### KD-5 逐笔仅当日

`stock/details/get` **没有历史**。`trade_date != 今日（CST）`时**直接跳过东财分支**返回 `MISSING_DATA`，
**严禁**用当日数据冒充历史日——这会污染回测与日级策略。

### KD-6 `compute_abr` 增加方向分支，而非替换

检测到 `bs` 列 → 走新分支：用 `trade_volume`（单笔增量）作为量、按 `bs=1/2` 定方向、**剔除 `bs=4`**，
`method='trade_flag'`、`volume_mode='eastmoney_incremental_bs'`。
**无 `bs` 列时，现有累计差分 + 靠档/价格变动推断路径一字不改**，保证 StockDB tick 行为零回归。

### KD-7 协调器参数接线 + 双闸

`get_tick_data_coordinator()` 改为从 `settings` 构造（300 次/周期、日 72000、TTL 90s）；
同时新增两道闸：

1. **墙钟预算**：`tick_cycle_fetch_budget_seconds=25`，单周期 tick 取数超预算即返回 `budget_exhausted` 让路，保护下单截止；
2. **周期开始并发预取**：`tick_prefetch_workers=4` 线程预热缓存，受 12 qps 桶约束，全池 300 只约 25~30s。

`strategy_runtime._with_tick_data_loader` 的 `stockdb_mcp_enabled` 硬门控改为「**任一** tick 后端可用」。

### KD-8 龙虎榜必须**同时**写 `ALL` 汇总行 + 席位行

消费聚合优先使用 `direction='ALL'` 汇总行，只有缺 ALL 时才按 rank 行做兼容性聚合；因此三报表必须同时写入，避免把席位流水重复相加当成股票级净额。持久层席位行唯一身份固定为 **`(symbol, trade_date, abnormal_code, direction, rank)`**；`sales_depart_name` 不是身份，因为同一分组可出现多个同名“机构专用”。汇总行固定 `rank=0`，席位行按方向分组生成 `rank>=1`。

### KD-9 只在 MCP 写 0 行时才写东财龙虎榜

`replace_billboard_rows` 按 `trade_date` **全删重插**，两个源同日互相覆盖会丢数据。
故东财分支的触发条件是「MCP 分支被跳过 **或** MCP 写入 0 行」。

---

## 4. 分模块设计

### 4.1 东财客户端（`eastmoney_quote_client.py`）

已有：host 白名单、`TokenBucket`、UA 轮换、`trust_env=False`、`_get_rows` 三态换 host、
`fetch_money_flow_daily`、`fetch_tick_details`、进程级单例。

**本次补齐**：

1. **熔断 + 冷却**：复用 `app/services/data/akshare_provider_base.py` 的 `_ApiCircuitBreaker` 模式
   （连续 N 次失败 → 开启 → 冷却期内直接 `EastmoneyUnavailable`，不发请求）。
   熔断粒度按**能力域**（`money_flow` / `tick` / `billboard` / `billboard_intraday`）隔离：盘中龙虎榜走 `billboard_intraday`（3 次 / 300s），夜间席位镜像走 `billboard`（3 次 / 1800s），互不拖死。`money_flow` 空 klines 不计熔断失败，冷却 300s。
2. **分类计数**：`ok` / `http_error` / `empty_rows`（换 host）/ `data_missing`（确定性无数据）/
   `rate_limit_timeout` / `breaker_open`，按域累计。
3. **只读运行快照**：`snapshot()` 返回上述计数 + 当前熔断状态 + 各 host 命中次数，供
   `mirror_service` 步骤摘要与盘中 manifest 落盘观测。
4. **`datacenter-web` 报表方法**（供 4.6）：`https://datacenter-web.eastmoney.com/api/data/v1/get`，
    参数 `reportName` + `filter=(TRADE_DATE='YYYY-MM-DD')` + `pageSize=500` + `pageNumber` 循环，依据 `result.pages/count` 校验完整性；
    **共享同一限速桶与 UA 池**；返回完整 `result.data` 列表。

### 4.2 资金流 fallback（`get_stock_money_flow_daily` + gap-fill pass）

**Provider 侧**（`akshare_market_flow_provider.get_stock_money_flow_daily`）：

- 双开关门控：`settings.eastmoney_fallback_enabled and settings.eastmoney_money_flow_fallback_enabled`，
  任一为假 → 保持现状返回 `MISSING_DATA`；
- 调 `client.fetch_money_flow_daily(symbol, limit=settings.eastmoney_money_flow_history_days)`；
- `EastmoneyDataMissing` → `MISSING_DATA`（标的不存在/停牌，**不重试**）；
- `EastmoneyUnavailable` → `MISSING_DATA` + `degrade_reason`；
- 成功 → `ProviderResult(OK)`，`data` 为与 MCP `get_money_flow` **同名同单位**的行列表；
- **禁止 fail-open 填 0**。

**Store 侧**（`stockdb_mcp_mirror_store.normalize_money_flow_row`）：

- 增加**可选** `source` 参数，默认值 `MIRROR_SOURCE`，**现有调用点一律不改**；
- 兜底行传 `source='eastmoney_fflow'`。

**Service 侧**（`stockdb_mcp_mirror_service.mirror_money_flow`）：

- 在 MCP 轮次结束后追加 gap-fill pass，**必须覆盖熔断 `break` 之后的路径**（否则最需要兜底的场景反而不走兜底）；
- 目标集合 = 候选池 − `store.load_mirrored_money_flow_symbols(trade_date)`；
- 6~8 线程并发调 provider（实际速率由客户端 12 qps 桶统一约束）；
- 写库后补 `completed` checkpoint，并标 `last_error_type='eastmoney_fallback'` 以区分来源；
- 步骤摘要新增 `eastmoney_filled` / `eastmoney_failed` / `eastmoney_elapsed_seconds`。

### 4.3 逐笔 fallback（`ITickProvider.get_tick_data`）

- 触发条件：MCP 返回不可用 / 无目标日行，**且** `trade_date` 为**今日（CST）**，**且** `settings.eastmoney_fallback_enabled and settings.eastmoney_tick_enabled`；
- 调 `client.fetch_tick_details(symbol, trade_date=..., count=200, timeout=request_timeout_seconds)`；
- 结果**复用**既有 `_wrap_mcp_result` 的日期门禁与 `_reject_intraday_lag` 的 15 分钟滞后门禁——
  这是「直接开启并观察」上线模式的核心安全网：东财盘中延迟若超 15 分钟，自动降级 `stale_rejected` → 因子 `MISSING_DATA`；
- `query_info.backend` 标 `eastmoney_details`；
- `tick_backend_enabled` 改为「StockDB tick 可用 **或** 东财 tick 可用」，否则 MCP 总开关一关，东财后端被连带禁用；
- 保持门面契约：**失败一律返回 `ProviderResult`，永不抛异常到主链**。

### 4.4 `compute_abr` 方向分支

```text
if "bs" in df.columns and "trade_volume" in df.columns:
    # 东财分支
    drop bs == "4"                      # 集合竞价虚拟撮合，必须剔除
    volumes = trade_volume              # 单笔增量，不做差分
    side    = +1 if bs == "1" else -1   # 真实主动买/卖标志
    method="trade_flag"; volume_mode="eastmoney_incremental_bs"
    meta["excluded_auction_volume"] = <被剔除的 bs=4 总量>
else:
    # 现有 StockDB 路径，一字不改
```

### 4.5 协调器放宽（`TickDataCoordinator`）

| 项 | 旧值 | 新值 | 来源 |
|---|---|---|---|
| `max_fetches_per_cycle` | 12 | **300** | `settings.tick_max_fetches_per_cycle` |
| `max_fetches_per_day` | 2880 | **72000** | `settings.tick_max_fetches_per_day` |
| `cache_ttl_seconds` | 900.0 | **90.0** | `settings.tick_cache_ttl_seconds` |
| `negative_cache_ttl_seconds` | 180.0 | **120.0** | `settings.tick_negative_cache_ttl_seconds` |
| `fetch_timeout_seconds` | 4.0 | 4.0 | `settings.tick_fetch_timeout_seconds` |

- `DEFAULT_*` 常量**保留**作为 settings 缺失时的回退值，不删除；
- `begin_cycle` 记录起始 `time.monotonic()`；墙钟按「至少一个远程请求在飞」累计，不是各线程耗时求和；4 线程满负荷时 25s 墙钟约等于 100s 线程时。`get` 超预算返回 `budget_exhausted`，日预算耗尽单独记 `day_budget_exhausted`。协调器是进程单例：300 次/25s 是**全局共享**额度，不是每 session 一份。重叠盘中 session 的后续 `begin_cycle` 只增加引用、不清零计数；`end_cycle` 只在最后一个 holder 退出时推进 `rr_pass_id`。验收看全局 300 次/周期，不是每个 session 全池刷新。manifest 里的 tick 统计是进程累计值。
- 新增 `prefetch(symbols, trade_date, workers, max_seconds=None)`：周期开始时并发预热缓存；`max_seconds` 只能作为**本次 `get()` 调用的软上限**传入，禁止改写进程单例上的 `cycle_fetch_budget_seconds`。多 session 并行预取时共享字段收窄会单调棘轮向下且进程内不可恢复。
- `paper_trading_intraday._step_load_intraday_candidates` 在 `begin_cycle` 之后、**候选裁剪之后**调用 `prefetch(..., max_seconds=min(budget, remaining-30s))`，避免候选加载吃掉后续步骤时间；`should_enable_lane('tick_data')` 降载门禁**保持不动**；`begin_cycle` 必须从 settings 重读周期预算，防止任何路径把单例预算写歪。
- `end_cycle` 统计增加预取命中数与墙钟耗时，随 `manifest["tick_data_coordinator"]` 落到会话 manifest。

**TTL 为什么是 90s**：周期 60s，90s > 60s 保证同周期内重复评估命中缓存，跨周期必然过期从而每周期刷新。

### 4.6 龙虎榜席位镜像

按三张报表读取（`pageSize=500`，依据 `result.pages/count` 翻页，通常三次请求）：

1. `RPT_DAILYBILLBOARD_DETAILSNEW` → `direction='ALL'` 汇总行（约 57 行/日）；
2. `RPT_BILLBOARD_DAILYDETAILSBUY` → `direction='buy'` 席位行（约 285 行/日）；
3. `RPT_BILLBOARD_DAILYDETAILSSELL` → `direction='sell'` 席位行（约 285 行/日）。

`rank` **必须由我们生成**：在同 `symbol + abnormal_code + direction` 分组内按金额降序 `1..N`。不生成 rank 会撞持久层 `uq_billboard_row_v2` 或把同组席位静默折叠（见 KD-8）。

写入走 `store.replace_billboard_rows`（按 `trade_date` 幂等全替换），`source='eastmoney_billboard'`，
金额单位**元**（与 AkShare `stock_lhb_detail_em` 一致）。

消费侧：`get_dragon_tiger_standardized` 的镜像兜底门控从 `stockdb_mcp_billboard_enabled`
改为「该开关 **或** `eastmoney_billboard_seat_mirror_enabled`」。

---

## 5. 数据契约表

### 5.1 `fflow/daykline` → `money_flow_daily`

请求：`GET https://push2test.eastmoney.com/api/qt/stock/fflow/daykline/get`
`?lmt={≤67}&klt=101&secid={1|0}.{code}&fields1=f1,f2,f3,f7&fields2=f51..f65&ut=...`

| 东财位 | 含义（**元**） | 镜像列（**万元**） | 换算 |
|---|---|---|---|
| `f51` | 日期 | `trade_date` / `data_asof_date` | 直接 |
| `f52` | 主力净额 | `net_amount_main` | `÷1e4` |
| `f53` | 小单净额 | `net_amount_s` | `÷1e4` |
| `f54` | 中单净额 | `net_amount_m` | `÷1e4` |
| `f55` | 大单净额 | `net_amount_l` | `÷1e4` |
| `f56` | 超大单净额 | `net_amount_xl` | `÷1e4` |
| `f57`~`f61` | 对应净占比（%） | `net_pct_main` / `_s` / `_m` / `_l` / `_xl` | 直接透传 |
| `f63` | 涨跌幅（%） | `change_pct` | 直接透传 |

自洽校验（实现时可作断言参考）：`net_amount_l + net_amount_xl == net_amount_main`，
`net_pct_l + net_pct_xl == net_pct_main`。历史深度上限 **67 个交易日**。

### 5.2 `stock/details/get` → tick 行

请求：`GET https://push2test.eastmoney.com/api/qt/stock/details/get`
`?secid=...&pos=-{count}&fields1=f1,f2,f3,f4&fields2=f51,f52,f53,f54,f55&ut=...`

原始行格式：`时间,价格,成交量(手),?,买卖标志`

| 输出列 | 含义 | 说明 |
|---|---|---|
| `time` | `YYYY-MM-DD HH:MM:SS` | 拼上 `trade_date`，供日期门禁 / 滞后门禁使用 |
| `price` | 成交价 | |
| `trade_volume` | **单笔**成交量（手） | 新增列，abr 方向分支消费 |
| `volume` | **累计**成交量（手） | `trade_volume` 前缀和，兼容既有累计差分契约 |
| `bs` | `1`=主动买 / `2`=主动卖 / `4`=中性或集合竞价 | **`4` 必须剔除** |

盘中一律 `count=200`（`pos=-200`，5.2KB / 0.12s）。盘后 `pos=-12000` ABR 落库路径**尚未实现**，不得按已交付理解。

### 5.3 三张龙虎榜报表 → `billboard_daily`

请求：`GET https://datacenter-web.eastmoney.com/api/data/v1/get`
`?reportName={NAME}&filter=(TRADE_DATE='YYYY-MM-DD')&pageSize=500&pageNumber={1..pages}&columns=ALL&source=WEB&client=WEB`

| 来源 reportName | 行类型 | 字段映射 |
|---|---|---|
| `RPT_DAILYBILLBOARD_DETAILSNEW`（约 57 行/日） | `direction='ALL'`，`sales_depart_name=''` | `SECURITY_CODE`→`symbol`、`TRADE_DATE`→`trade_date`、`CHANGE_TYPE`→`abnormal_code`、`EXPLANATION`→`abnormal_name`、`BILLBOARD_BUY_AMT`→`buy_value`、`BILLBOARD_SELL_AMT`→`sell_value`、`BILLBOARD_NET_AMT`→`net_value`、`ACCUM_AMOUNT`→`amount`、`BUY_RATIO`→`buy_rate`、`SELL_RATIO`→`sell_rate` |
| `RPT_BILLBOARD_DAILYDETAILSBUY`（约 285 行/日，分页拉取） | `direction='buy'`，`rank` 按 `BUY` 降序 1..N | `OPERATEDEPT_NAME`→`sales_depart_name`、`BUY`→`buy_value`、`SELL`→`sell_value`、`NET`→`net_value`、`TOTAL_BUYRIO × 100`→`buy_rate`（报表为小数，落库为百分数） |
| `RPT_BILLBOARD_DAILYDETAILSSELL`（约 285 行/日，分页拉取） | `direction='sell'`，`rank` 按 `SELL` 降序 1..N | 同上，`TOTAL_SELLRIO × 100`→`sell_rate`（报表为小数，落库为百分数） |

金额单位统一为**元**；比率统一为百分数；`source='eastmoney_billboard'`。报表读取必须依据 `result.pages`/`result.count` 翻页并校验完整性，禁止单页静默截断。

---

## 6. 观测指标与告警阈值

| 指标 | 落点 | 正常区间 | 异常动作 |
|---|---|---|---|
| `eastmoney_filled` / `eastmoney_failed` | `mirror_money_flow` 步骤摘要 | `filled / gap ≥ 95%` | < 80% 连续 2 日 → 查客户端 `snapshot()` 失败分类 |
| `eastmoney_elapsed_seconds` | 同上 | 全池 ≤ 600s | > 900s → 降 `eastmoney_money_flow_history_days` |
| `money_flow_daily` 当日行数 | SQL | ≥ 候选池 95% | 见 §验收 A |
| `main_money_flow` 消费证据 | active session 成员/指纹 + 15:35 日级决策快照 | 成员已补入；有适用候选时决策快照出现 | 仅盘中无日级快照不能判 gap-fill 未生效；需结合因子实读 source/lag 与日级流程状态 |
| `outcome_counts.fresh` | `manifest.tick_data_coordinator` | > 0 | = 0 → tick 链未通 |
| `outcome_counts.stale_rejected` 占比 | 同上 | < 20% | > 50% → **立刻关 `eastmoney_tick_enabled`**（盘中延迟超 15 分钟） |
| `outcome_counts.budget_exhausted` | 同上 | 预取窗口可出现；多 session 共享全局 300/25s，单个 session 的 fresh/rr_pass_id 是进程累计值 | 评估阶段持续耗尽或周期越界 → 调低 `tick_max_fetches_per_cycle` 或调整预算 |
| `deadline_ratio` | 盘中周期统计 | < 1 | 连续 3 次 > 0.9 → 调低 `tick_cycle_fetch_budget_seconds` |
| `rr_pass_id` | 同上 | 每周期至少 +1 | 不增 → 全池刷新未达成 |
| `RemoteDisconnected` / RST 计数 | 客户端 `snapshot()` | **0** | 一旦出现 → **立刻关 `eastmoney_fallback_enabled`**（push2test 行为变化） |
| `billboard_daily` 当日行数 | SQL + datacenter `result.count` | ≈ 57 ALL + ≈570 席位，且每张报表落库行数与分页总数一致 | 0 行、分页不完整或偏差异常 → 保留 retryable checkpoint，禁止静默完成 |

---

## 6.1 评审修正裁决（2026-08-12）

以下修正是对 T1~T6 实现的强制补充，优先级高于上线观察：

- **龙虎榜分页**：`fetch_datacenter_report` 必须读取 `result.pages` 或 `result.count` 翻页；任一分页元数据表明未取全时抛 `EastmoneyUnavailable`，禁止写入不完整席位行。
- **tick 护栏**：逐笔空数组表示标的无成交/无此 host 能力，不计 tick 熔断失败；tick 熔断阈值为 8、冷却 180 秒；`_get_rows` 每次真实 HTTP 请求各取一个共享令牌。
- **龙虎榜部分发布**：ALL 为空才允许 `empty_completed`；BUY/SELL 任一缺失时只写已取得的 ALL 行，并将 checkpoint 保持 `retryable_failed`。
- **MCP 重试语义**：MCP 为 ERROR/超时/熔断而非 `MISSING_DATA` 时，东财写入不终结 MCP 重试，checkpoint 必须保持 `retryable_failed`。
- **字段量纲**：龙虎榜席位 `TOTAL_BUYRIO/TOTAL_SELLRIO` 为小数，写入 `billboard_daily.buy_rate/sell_rate` 前乘 100，统一为与 ALL 行相同的百分数口径。
- **字段与预算**：席位 `TOTAL_BUYRIO/TOTAL_SELLRIO` 乘 100 后按百分数落库；tick 墙钟预算只累计实际远程请求窗口，不把策略评估耗时计入；MCP tick 连续超时后短路 30 秒再探测。
- **确定性缺失与空写**：只有东财客户端明确返回 `data=None` 的确定性缺失才允许写 `empty_completed`；双 host 全空 `klines` 属可疑，必须写 `retryable_failed`，不得终结。东财 gap-fill 的 checkpoint 必须并入 `checkpoint_updates`，复用 `_flush_checkpoints(include_empty=True)` 与 `empty_anomaly`；禁止在 anomaly 判定前直接 `upsert_task_checkpoints_batch`。`empty_anomaly` 分母含 `ok + missing + eastmoney_filled + eastmoney_missing`。网络异常、超时、限速、熔断或解析失败必须写 `retryable_failed`。资金流 facade 必须区分 `data_missing`（`data=None`）与 `empty_rows`。
- **文档事实**：blocklist 必须保留 2026-04-29 原始禁令和 2026-08-04 StockDB 替代链记录，再以追加小节登记 host 级修正；`field_data_contracts` 不改既有单位/schema 语义，并新增 `tick_data.stockdb_mcp` 与 `tick_data.eastmoney_details` 两个真实描述性 field key，禁止用 `tick_data.stockdb_mcp/eastmoney_details` 这类不存在的组合键，补齐 Step 6 第三条 fallback。
- **验收状态**：代码/文档静态检查通过仅表示实现完成；生产覆盖率、报表总数一致性、tick manifest 与消费方持久状态证据未取得前，不得写成验收通过。
- **冻结会话接入**：live 策略组新增 `main_money_flow` 不会自动进入既有 `PaperTradingSession.group_snapshot`；上线验收必须读回 active session 冻结成员。补齐冻结快照必须走显式管理端点 `POST /api/strategy-groups/backfill-active-session-main-money-flow`，**禁止**在 `lifespan`/进程启动时自动改写运行中 session。仅当当日日级流程尚未执行时，可只追加缺失的 `main_money_flow` 成员与对应 `strategy_fingerprints`，并仅在缺失时把 live 组的 `min_triggered_hunts_for_open` 安全门禁补到快照；禁止整体替换快照或覆盖其它冻结参数。已执行当日日级流程时不得补跑交易，留待下一会话生效并显式报告。
- **龙虎榜实现唯一性**：所有生产链路的 Eastmoney datacenter 报表请求（包括 `MarketFlowProvider.get_dragon_tiger` 的直连兜底）必须统一调用 `EastmoneyQuoteClient.fetch_datacenter_report`；禁止保留固定 `pageNumber=1` 的第二套分页实现。
- **龙虎榜席位行身份**（2026-08-13 用户追认）：同一股票、异动类型、方向下可出现多个同名“机构专用”席位，席位行唯一身份必须包含 `rank`；`billboard_daily` 的 ORM 约束、现网幂等 DDL 与 store 去重键必须同口径。汇总行 `rank=0`，席位行 `rank>=1`，禁止按席位名称静默折叠。现网旧 `uq_billboard_row` 是 PostgreSQL constraint，迁移必须先 `DROP CONSTRAINT`，再创建新名 `uq_billboard_row_v2`，不能只 `DROP INDEX`。该唯一键变更已由用户追认，不再视为越权。
- **晨检风险分层**：`online_mcp` 组件必须原样保留 `ok/degraded/blocked/unknown` 与 403 错误，但全局页面分层为：`unknown/degraded` 固定进入上游观察；`blocked` 仅在 `main_chain_fallback.protected=true` 时进入上游观察，否则进入主链风险。`protected` 只允许由 `StockDBMcpShadowService.run_observe()` 的证据矩阵单点计算；页面与 `q-hunter-daily-ops` 只消费该字段，旧版本缺字段时 fail-closed。这样既不把无证据进程伪报 healthy，也不让“无时效证据/已保护的外部拒绝”覆盖应用、数据库、交易和调度故障成为页面“最重要风险”。
- **启动隔离**：`billboard_daily` 唯一索引迁移必须先按 `(symbol, trade_date, abnormal_code, direction, rank)` 去重，并放在独立连接/`try` 中，失败只告警，不得回滚 `init_db()` 其它 DDL 或阻断进程启动。`uq_billboard_row_v2` 已存在时必须直接跳过，禁止每次启动对全表做自连接 `DELETE`。冻结快照回填不是启动依赖，也不得挂在 `lifespan` 上自动执行。
- **预取周期护栏**：`prefetch` 必须接受 `max_seconds=min(tick_cycle_fetch_budget_seconds, remaining_cycle_seconds-30)`，并把它传给单次 `get(..., budget_seconds=...)`；禁止临时改写单例 `cycle_fetch_budget_seconds`。预算按并发占用墙钟累计，`budget_exhausted` 偶发应按此口径观察，不是线程时求和。
- **预取调用点参数契约（2026-10-16 修正）**：`state.trade_date` 自 d7cb90a 起已是 ISO 字符串，`prefetch` 调用点必须传 `str(trade_date)`；原先的 `trade_date.isoformat()` 对 str 抛 `AttributeError`，被同层的 `except Exception: logger.debug` 静默吞掉，导致 §4.5 的并发预取自 2026-08-13 接入起**从未真正执行**（生产 manifest 长期显示 `prefetch_hits=0`/`prefetch_elapsed_seconds=0.0`）。同层 `except` 不得再以 debug 级别吸收参数类型错误：`end_cycle` 必须额外回显 `prefetch_calls` / `prefetch_symbols`，**`prefetch_calls=0` 即表示本周期预取未被调用**，与「已调用但全部命中缓存（`prefetch_calls>0`、`prefetch_hits` 可能为 0）」严格区分。
- **manifest 护栏可核验性**：`TickDataCoordinator.end_cycle()` 必须回显生效护栏 `cache_ttl_seconds` / `negative_cache_ttl_seconds` / `prefetch_workers` / `budget_seconds`；§4.5 与 §6 引用的正/负缓存 TTL 与预取线程数，只能以 manifest 实际回显值为准，不得仅凭文档声明或 `DEFAULT_*` 常量推定（2026-10-16 生产实测配置为 90s / 120s / 4 / 25.0）。
- **龙虎榜聚合键**：`load_billboard_daily` 无 ALL 行时的去重键必须含 `direction`，且 `buy_value`/`sell_value` 全空时不得对 `None` 做减法。

当前 T1~T7 表示代码/文档实现完成，不等同生产验收通过；V1 负责 qh 新进程持久状态、分页总数、manifest 与消费方证据。

## 7. 不做的事（明确 Out of Scope）

| 项 | 理由 |
|---|---|
| **北向资金**（复活 `northbound_flow`） | 东财只提供 `RPT_MUTUAL_HOLD_DET`（持股明细）与 `RPT_MUTUAL_DEAL_HISTORY`（通道总额），**没有个股级真实净买入**。`compute_northbound_flow` 契约要求「已标准化的净买入万元」，用持股市值变动冒充属**数据伪造** → `northbound_flow` **保持 unavailable** |
| **盘中分钟资金流** `fflow/kline klt=1` | 数据可用（`push2delay` 240 条），但当前**无任何策略消费**，需新增因子与策略参数才有价值；用户本轮未勾选 |
| **DNS monkey-patch** | `docs/ref` 用 `socket.getaddrinfo` 全局改写把 `push2his` 指向 `push2delay` IP，会污染**整个进程**的域名解析（GM / Redis / PG 全受影响）。qh 上直接用可用域名即可等效 → **坚决不引入** |
| **日 K / 分钟 K / 实时快照替换** | GM + Sina + StockDB 现状健康（`minute_bars` 1568/1570 成功、`daily_bars` 3205 只完整），东财只会增加复杂度 |
| **概念资金流 / 市场宽度 `clist`** | GM `instrumentinfos` 更权威；`clist` 唯一增量是涨跌家数，已下线且当前无消费方 |
| **腾讯 / 新浪 三级 K 线 fallback** | q-hunter 已有更完整的日线链路 |
| **新增测试文件 / 额外文档** | 项目规范禁止；验收靠 qh 只读脚本与 SQL |

---

## 8. 风险与缓解

| 风险 | 缓解 |
|---|---|
| `push2test` 是**测试域名**，随时可能下线或改行为 | 只做 fallback 不做主源；StockDB MCP 永远第一优先；`eastmoney_fallback_enabled` 一键全关；RST 出现即告警 |
| 盘中真实延迟未验证（夜间无法测 A 股盘中） | 依赖既有 **15 分钟滞后门禁**自动降级；首日重点观察 `stale_rejected` 占比 |
| 全池 300 只 × 60s 周期拖垮下单截止 | Tick 预取受 12 qps 共享桶、候选裁剪、远程取数墙钟预算 25s、以及 `min(budget, remaining-30s)` 周期剩余护栏约束；预算按并发占用墙钟累计，不把策略评估时间误算为 tick 预算；`should_enable_lane('tick_data')` 降载门禁保持不动 |
| 逐笔全日 12000 笔 payload 过大 | 盘中一律 `count=200`；全日拉取只允许盘后路径 |
| 两个龙虎榜源同日互相覆盖 | KD-9：只在 MCP 写 0 行时走东财；MCP 错误时东财结果写入但 checkpoint 保持可重试 |
| 非官方接口无 SLA | 按域熔断 + 冷却；tick 空详情不触发熔断，失败一律 `MISSING_DATA`，**禁止 fail-open 填 0** |
| `run_daily_mirror` 顶层 `stockdb_mcp_enabled=false` 会连东财兜底一起跳过 | **已知并接受**（现网为 `true`），见 §10 |
| 东财资金流 T+0，MCP T-1，同日两源口径微差 | gap-fill **只补未覆盖标的**，不覆写 MCP 已写行；`source` 列可区分来源做事后核对 |

---

## 9. 回滚方式

功能链路均可通过开关关闭；但龙虎榜席位行身份修复包含数据库约束迁移：旧 `uq_billboard_row` 删除后创建 `uq_billboard_row_v2`，并将 `rank` 设为 NOT NULL/default 0。该迁移已由 `init_db()` 幂等执行，不能按“无 schema 变更”处理。

| 开关 | 关闭后的效果 |
|---|---|
| `eastmoney_fallback_enabled=false` | **总闸**。三条链路全部退回改造前行为：资金流无 gap-fill、tick 只走 MCP、龙虎榜不写东财行 |
| `eastmoney_money_flow_fallback_enabled=false` | `get_stock_money_flow_daily` 恒 `MISSING_DATA`，gap-fill pass 跳过 |
| `eastmoney_tick_enabled=false` | `ITickProvider` 只剩 MCP 后端，tick 策略退回 100% `missing_data`（改造前状态） |
| `eastmoney_billboard_seat_mirror_enabled=false` | 停止新增 Eastmoney 席位镜像；既有 `billboard_daily` 行不会自动删除，AkShare 主源仍可用，MCP 是否产出取决于其上游状态 |
| `tick_max_fetches_per_cycle` 调回 `12` | 协调器退回旧频控（不需要改代码）；**改环境变量后须重启进程**，该值只在单例首次构造时读取。`tick_cycle_fetch_budget_seconds` 每周期重读，改完下一周期生效 |
| `tick_cache_ttl_seconds` 调回 `900` | 退回旧缓存策略 |

数据回滚：`money_flow_daily` 兜底行可按 `source='eastmoney_fflow'` 精确删除；
`billboard_daily` 可按 `source='eastmoney_billboard'` 或直接重跑 `replace_billboard_rows` 覆盖。

---

## 10. 已知限制

1. **`run_daily_mirror` 顶层门控**：镜像任务整体受 `stockdb_mcp_enabled` 控制，该开关为 `false` 时
   连东财兜底一起跳过。现网为 `true`，本轮**不解耦**（解耦会牵动镜像任务的整体编排）。
2. **资金流历史深度 67 个交易日**：早于该窗口的历史无法用东财回补。
3. **逐笔无历史**：`details/get` 只有当日，历史日 tick 缺口无法补（KD-5）。
4. **盘中绝对延迟未知**：夜间无法验证 A 股盘中延迟；美股盘中交叉验证显示 `push2test` 与
   `push2delay` 返回同一份数据、无相对延迟，但**绝对延迟仍是未知量**，靠 15 分钟门禁兜底。
5. **`push2test` 无 SLA**：测试域名，行为变化不会有任何通知，只能靠监控发现。
6. **盘中 tick 预算口径**：预算只累计协调器实际远程 fetch 的并行窗口，不包含候选加载、策略评估等墙钟；300 只/12 qps 的理论下限约 25 秒，因此 `budget_exhausted` 在预取阶段属于可观测的正常让路结果，不能按“每周期不得出现”验收。
7. **龙虎榜与 AkShare 双源并存**：`dragon_tiger` 策略当前已有 AkShare 源在跑，东财席位镜像属**增强**
   （补齐 0 行的镜像表 + 提供席位级明细），而非替换。

---

## 11. 上线节奏

用户已选 **「直接开启并观察」**：新开关默认 `true`，次日开盘即生效。
安全网 = 协调器既有的 15 分钟滞后门禁（`_MAX_INTRADAY_TICK_LAG_SECONDS`），
不达标自动降级 `stale_rejected` → 因子 `MISSING_DATA`，**不会用陈旧数据驱动下单**。

首日观察清单：

1. 开盘后前 3 个周期：确认 `outcome_counts` 中 `fresh` / `stale_rejected` 比例；
   若 `stale_rejected > 50%` → 立刻关 `eastmoney_tick_enabled`；
2. 每小时检查 `deadline_ratio`；连续 3 次 > 0.9 → 先核对 `budget_exhausted` 是否只发生在预取阶段；若策略评估阶段也持续受影响，再调低 `tick_max_fetches_per_cycle` 或调整 `tick_cycle_fetch_budget_seconds`；
3. 盘后检查 `money_flow_daily` 当日行数与 `main_money_flow` 是否进入决策快照；
4. 全程确认无 `RemoteDisconnected` / RST；一旦出现说明 `push2test` 行为变化，立即关总开关。

> 生产验收回填（2026-08-13，qh 新进程 `q-hunter:20260813-101719-d7da49e`）：
> - 分页：`RPT_BILLBOARD_DAILYDETAILSBUY` 在 2024-09-30 读回 `count=580/pages=2`，实际 page1=500、page2=80、最终 580；2026-08-12 三报表上游为 57/285/285。
> - 龙虎榜持久状态：验收中发现旧唯一键按同名“机构专用”静默折叠（57/273/249），修复为含 rank 的 `uq_billboard_row_v2` 后重跑读回 57/285/285，共 627 行，重复键 0；rank 列 NOT NULL/default 0。
> - 资金流：2026-08-12 `money_flow_daily source=eastmoney_fflow` 1589 行/1589 标的；checkpoint 为 completed=1582、retryable_failed=9，未把上游失败永久写空。样本 600105 经 loader 读回 source=`eastmoney_fflow`、lag=1，`money_flow_main` 因子值 180736.4064 万元。
> - 消费接入：验收中发现 active session 5 冻结快照缺 `main_money_flow`、调用数为 0；按最小范围回填后，成员/指纹/`min_triggered_hunts_for_open=2` 均持久化读回，registry 实例为 `MainMoneyFlowStrategy`。该策略为日级策略，下一次 15:35 日级流程才产生正式决策快照，不用盘中调用序列冒充日级验收。
> - tick：active session manifest 周期 `5:2026-08-13:0952` 读回 remote_fetches=140、fresh=140、timeouts=0、budget_exhausted=0、rr_pass_id=9；客户端 tick ok=679、breaker closed、host=`push2test.eastmoney.com`，运行池 150，tick lane 未禁用。三类 tick hunt 最新各评估 177 标的，missing_ratio=0.0339 且已有 triggered。
> - 独立风险：StockDB MCP 当前 upstream_status=blocked/tick domain 冷却，不影响已取得的东财兜底证据，也不得据 observe HTTP 200 宣称 MCP healthy。
> - 时间门禁：`main_money_flow` 是日级策略；active session 接入与因子链已验收，正式决策快照只能在 2026-08-13 15:35 日级流程后读回。此前不得手工补跑交易或把盘中快照当作日级证据。
