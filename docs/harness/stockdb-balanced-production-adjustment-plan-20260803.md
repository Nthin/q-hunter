---
title: "stockdb-balanced-production-adjustment-plan-20260803.md"
---

<!-- 已于 2026-08-20 退役：StockDB 公共 MCP 全链路已下线，不再接入 q-hunter 主链。保留正文供历史追溯。 -->

# StockDB 能力平衡使用与模拟盘策略调整方案（2026-08-03）

> 状态：08-03 主体能力已编码并部署；**08-04 现网故障修正（§13）已编码并通过本地完整 pytest（新打红=0）；qh 部署与持久状态读回待运维执行**。
> 目标：在不把 StockDB 在线 MCP 当成无界全市场扫描器的前提下，充分使用本地 `stockdb.exe` 与在线 MCP/API 能力，恢复有真实消费价值的数据链，隔离单维度故障，保证模拟盘主链可用性与策略信号准确性。  
> 本文是 `docs/harness/stockdb-mcp-integration-plan-20260730.md` 的后续纠偏与生产化方案；旧文保留为历史设计和实测记录，若口径冲突，以本文为准。2026-08-04 故障修正以本文 §13 为最高优先级；§13 与前文冲突时以 §13 为准。

参考依据：

- 维护者主页：https://a.123128.xyz/；
- API 文档：https://a.123128.xyz/docs/index.html；
- 上游仓库：https://github.com/hello245m/free-stockdb；
- 现有接入计划：`docs/harness/stockdb-mcp-integration-plan-20260730.md`；
- 当前策略事实：`docs/common/strategy-enablement-analysis.md`；
- 本地 StockDB 契约：`docs/datasource/free-stockdb-datasource-api.md`；
- 维护者 2026-08-04 多数据库、多数据源、私有写入、按需更新、分区存储、定时同步与热更新公告；
- qh 2026-08-04 新进程 MCP 复现、`stockdb_mcp_task_checkpoints` 持久状态及 daily-ops 现网采集证据（详见 §13.1）。

## 1. 任务背景

q-hunter 已同时接入两条完全不同的 StockDB 链路：

1. **本地 StockDB**：qh → Windows `gmtrade_bridge` → `stockdb.exe`，适合本地批量读取日线、分钟线、股本/估值截面、复权因子、板块等同步数据。
2. **在线 StockDB MCP/API**：qh 直接访问在线 MCP，提供资金流、上市日期、龙虎榜、指数历史成分/权重、估值、tick、竞价、两融等补充能力。

维护者 2026-07-23 的公开口径是“请勿批量扫描，作为全量补充查询路径”，但同时明确提供 ticks、实时及 47 API，并在 2026-07-26 移除了测试期 2000 次限制。因此正确边界不是“一律停用在线能力”，而是：

- 有真实策略/过滤/诊断消费方；
- 仅查询实际需要的标的、指数和日期；
- 成功结果按日期缓存，不重复拉取不可变数据；
- 失败仅降级对应维度，不影响模拟盘其它策略；
- 禁止候选池缺失时回落全市场逐票扫描；
- 盘中 tick 仅允许协调器内的受控稀疏调用。

生产回补曾出现：前几组成功后连续 5 次失败，公共熔断开启 1800 秒，后续 index/valuation 等步骤被连带跳过。当前证据不能证明这是 qh 调用量触发的定向封禁：qh 与另一网络的单次 MCP 请求均曾返回 `HTTP 403 Request denied by policy`。更明确的本地问题是：所有非 tick 维度共享 `default` 失败域，403 仍被退避重试，任一维度失败可熔断所有后续维度。

## 2. 维护者设计与项目硬边界

### 2.1 本地和在线能力的判定方式

不能以“是否从本地 `stock_sdk` 导入”判断是否本地调用。官方 `sdk_test.py` 已明确：

- `rd.get`、`rd.get_data`、`zb.get`、`bk.get`：本地数据/批量计算；
- `get_fundamentals`、`get_last_tick` 等：在线 API。

即使通过本地 pyd 调用在线函数，仍属于在线请求；反之，MCP/API 只要是少量、明确范围、有缓存和真实消费方，也不应因“在线”被一概禁止。

### 2.2 本任务不可违反的约束

1. 非 tick 策略、因子和筛选只读本地数据库镜像，不在运行时直连 MCP。
2. tick 仅允许 `TickDataCoordinator → ITickProvider → StockDB MCP`，禁止旁路。
3. MCP、本地 StockDB 或任一数据维度失败均不得抛出到模拟盘主链。
4. 缺失、陈旧、覆盖不足必须返回 `MISSING_DATA/NOT_TRIGGERED`，不得用 0 或旧值伪造贡献。
5. 不修改原始 PRD：`docs/q_hunter/q_hunter.md`、`docs/q_hunter/q_hunter-*.md`。
6. 已运行 session 继续使用冻结 `group_snapshot`；策略组迁移只影响新建 session。
7. 新表/列必须同步在 `app/db/engine.py:init_db()` 增加幂等 DDL，不能依赖 `create_all` 自动迁移现网结构。
8. 方案文档更新阶段不运行测试；本轮用户已明确要求编码 agent 执行测试验证。编码完成后必须更新相关自动化断言、运行既有 pytest 套件，并按 §13.6 与 `git archive HEAD` 干净基线比较新打红；涉及 TickDataCoordinator 且无既有承载文件时允许新增最小测试文件。

## 3. 当前事实基线（2026-08-03）

### 3.1 本地 StockDB

Windows `stockdb.exe` 恢复后 qh 实测：

- `data_asof_date=20260731`，`trade_day_lag=1`；
- 原始日线 `actual_adjust=none`；
- 全市场截面 7521 只，股本、PE、PB、市值、ST 字段可用；
- 股本批量探针 5/5 命中；
- 复权因子及 `hfq=raw×cum_current` 映射正确；
- 板块共 1337 个，THS 978、申万 359；
- 全市场截面约 55.5 秒，bridge 串行锁期间并发重查询可能返回 429，因此必须单次生成、共享消费。

本地 StockDB 继续作为日线、股本/PE/PB/市值、复权、THS/申万板块和历史分钟的批量主路径。本任务不得把这些能力迁回在线 MCP。

### 3.2 Money Flow 与策略组

`money_flow_daily` 已有 2026-07-24 至 2026-07-31 共 6 个交易日数据，每日约 802–803 只。最近 10 个自然日内 4814 个 `net_amount_main` 样本分布（单位：万元）：

- P50 = -181.00；
- P70 = 248.29；
- P75 = 447.74；
- P80 = 782.18；
- P90 = 2617.83；
- P95 = 6530.78。

2026-07-31 单日分布明显更强：P75=1363.99、P90=5871.76、P95=12899.72，说明不能只用固定绝对阈值，必须同时使用当日候选池横截面分位。

三个生产默认策略组仍保存 `northbound_flow` 成员，但 registry 已将其设为 `DISABLED`：

- 保守型：weight=1.4，`flow_threshold_m=900`；
- 均衡型：weight=1.1，`flow_threshold_m=800`；
- 激进型：weight=1.3，`flow_threshold_m=600`。

这些参数是北向资金口径，不能机械迁移到个股主力资金策略。

### 3.3 龙虎榜

- `dragon_tiger` 为 ENABLED 策略，依赖 `dragon_tiger_strength`；
- 当前消费链仍走 `MarketFlowProvider.get_dragon_tiger_standardized()` 的 AkShare/Eastmoney 路径；
- qh 对 2026-07-31 实测返回 83 条，当前主源可用；
- `billboard_daily` 已接入 `get_dragon_tiger_standardized()` 的镜像 fallback/shadow 读取链；2026-08-13 qh 已由 Eastmoney 三报表写入 627 行。AkShare 仍为主源，连续 5 日值级验收前不切镜像优先。

### 3.4 估值

- 本地 StockDB 截面已提供 PE、PB、总/流通股本和总/流通市值，不应通过 MCP 重复获取这些字段作为主路径；
- MCP `get_fundamentals(table=valuation)` 对当前表结构的独特补强价值主要是 `ps_ratio`；上游虽返回 `pcf_ratio`，但现有 `daily_basic_snapshots` 无对应字段且没有消费方，本任务不得顺带扩表伪接入；
- qh 当前实测雪球 screener 前 3 页 270/270 条有效，含 PE/PB/PS/股本，但单次成功不能消除长期 WAF 风险；
- 生产 `daily_basic_snapshots` 当前为 0 行；
- `get_daily_basic_batch()` 当前没有应用调用者；
- `upsert_valuation_rows()` 只更新已有行、不 INSERT，因此当前 valuation 即使返回成功，也无法形成有效基础快照和策略消费。

估值当前问题是消费链和基础快照未闭环，不是“StockDB 数据不需要”。

### 3.5 Index、Tick、诊断维度

- `index_rebalance` 已 ENABLED，真实消费 `index_constituent_events`；当前权重表尚未进入评分；
- `index_weights` 调用量极低，应保留并作为调仓强度补充；
- 4 个 tick 策略已 ENABLED，当前受 `TickDataCoordinator` 保护：300 次/周期、72000 次/日、正缓存 90 秒、负缓存 120 秒、单周期远程窗口 25 秒、预取 4 线程；StockDB MCP provider 另有 2880 次/日独立预算，MCP 失败后可走 Eastmoney 当日逐笔 fallback；
- 官方明确提供 ticks/实时能力，因此当前受控稀疏模型保留；非交易时段返回收盘附近数据不能证明交易时段不实时，必须盘中观察时间戳；
- `is_st` 和 `industry` 当前是按需诊断，不是夜间自动批量任务。

## 4. 目标架构

```text
Windows updater
  → 本地 stockdb.exe
  → gmtrade_bridge /stockdb/*
  → 本地日线/截面/复权/板块/历史分钟主路径

StockDB 在线 MCP
  → 分维度 provider / failure domain / checkpoint
  → 盘后镜像表
  → 因子、策略、筛选只读镜像

StockDB MCP tick
  → TickDataCoordinator
  → ITickProvider
  → 仅盘中候选级稀疏调用
  → 失败/陈旧 fail-closed
```

在线采集开关与本地镜像消费必须解耦：关闭 `stockdb_mcp_money_flow_enabled` 只停止新的在线 money flow 拉取，不能阻止策略读取仍在新鲜度窗口内的 `money_flow_daily`。当前 `_with_money_flow_loader()` 同时检查全局/子开关，会在在线入口故障时错误丢弃可用镜像，必须修正为“始终注入本地 loader，由表存在性和 lag 决定可用性”。Billboard 与 index 镜像读取同样不得依赖在线采集开关。

非 tick MCP 调度优先级固定为：

1. `index`；
2. `listed_date`；
3. `billboard`；
4. `valuation`；
5. `money_flow`。

高调用量任务不得饿死 index、listed_date、billboard 等低调用量高价值任务。

## 5. `main_money_flow` 策略调整方案

### 5.1 决策

**新增 `main_money_flow` 策略，不在原地重命名或篡改 `northbound_flow`。**

原因：

- 北向资金与个股主力资金来源、含义、分布和时效不同；
- 原策略 code 可能已出现在历史 session、策略组快照、归因记录和文档中；
- 保留 `northbound_flow=DISABLED` 可继续表达“北向源已退役”的事实；
- 新 code 避免历史归因和新策略语义混淆。

落地后 registry 预期：18 个策略，17 个 ENABLED、1 个 DISABLED（`northbound_flow`）。

### 5.2 策略元数据

建议新增：

```text
code                    = main_money_flow
name                    = 主力资金趋势跟随
category                = HUNT
status                  = ENABLED
factor_dependencies     = [money_flow_main, ret_20, ma_20]
data_dependencies       = [daily_bars, money_flow]
holding_period          = 2-3d
time_stop_days          = 3
intraday_executable     = False
intraday_required_lanes = ()
```

StockDB money flow 是 T-1 日频镜像，盘中每分钟重复评估不会产生新信息。新策略默认只进入日级流程，不新增 `northbound` lane，也不在盘中直连 MCP。

### 5.3 参数与初始校准

注册表默认参数建议（2026-08-03 裁决：噪声地板，registry 默认 300 万元）：

```json
{
  "main_net_inflow_min": 300,
  "cross_section_pct_min": 0.80,
  "ret_20_min": -0.05,
  "ma20_floor_ratio": 0.97
}
```

默认组初始覆盖参数（2026-08-03 裁决：噪声地板 500/300/200，替代旧 2600/800/300）：

| 策略组 | `main_net_inflow_min`（万元） | `cross_section_pct_min` | 初始 weight |
|---|---:|---:|---:|
| 保守型主策略组 | 500 | 0.90 | 1.4 |
| 均衡型主策略组 | 300 | 0.80 | 1.1 |
| 激进型主策略组 | 200 | 0.70 | 1.3 |

> 噪声地板修订原因（评审结论）：旧 2600/800/300 为绝对硬阈值，实测 6 日中保守组 2600
> 有 4 天高于当日 P90（07-24 P90=644、07-28 P90=1148、07-30 P90=690），分位门禁被绝对
> 阈值完全遮蔽，缩量日触发数结构性归零。地板只滤除噪声单，跨截面分位承担主筛选。
> 这些值仍是生产初始值，不是长期最优结论。所有参数必须保留配置能力，并在积累至少
> 20 个交易日后重新评估。

### 5.4 触发和评分契约

对每个 symbol（门禁顺序：资金流地板 → 价格趋势 → 动量 → 横截面）：

1. `money_flow_main` 缺失、陈旧或不可解析：`MISSING_DATA`；
2. `ret_20` 或 `ma_20` 缺失：`MISSING_DATA`；
3. 从 `cross_section_factors["money_flow_main"]` 计算同日候选池分位；有效样本少于 30 或当前 symbol 不在分布中：`MISSING_DATA`，不得退回未经校准的固定阈值评分；
4. 资金流地板：`money_flow_main >= main_net_inflow_min`（只滤噪声单，不承担主筛选）；
5. 价格趋势门禁：最后收盘价必须 `>= ma_20 × ma20_floor_ratio`；
6. 动量门禁：`ret_20 >= ret_20_min`；
7. 横截面门禁：分位 `>= cross_section_pct_min`；
8. 全部满足才 `TRIGGERED`。

评分采用区间归一化（2026-08-03 裁决）：以横截面分位为 base，动量方向贡献固定 10%：

```text
score = 0.90 × cross_section_pct + 0.10 × (1 if ret_20 > 0 else 0)
score_method = money_flow_xs_pct_norm
```

> 替代旧公式 `min(1.0, pct + 0.05×[ret20>0])` 的原因（评审结论）：旧公式下保守组
> 分数恒 ≥0.90 且 `pct≥0.95 且 ret20>0` 全部并列 1.0，三组尺度不可比，进
> `absolute_contribution` 加权必然失真。区间归一化保证 0~1 分布连续、三组可比。
>
> 说明（2026-08-03 三轮评审裁决）：“单策略独立开仓”不由评分公式承担，而由
> `action_policy.min_triggered_hunts_for_open` 控制：迁移脚本幂等补三组目标值
> （保守 3 / 均衡 2 / 激进 2，缺省或 < 该组 target 时补齐，已满足不降级），verdict 不再依赖
> 人工核对；公式不再为该项调整。

`detail` 至少包含：

- `money_flow_main`；
- `money_flow_pct_xs`（= 评分 base）；
- `ret_20`、`ma_20`、`last_close`；
- 四个门禁阈值；
- `data_asof_date`；
- `xs_sample_count`（横截面有效样本数）；
- `gate_binding`（四门禁 0/1 与最终 triggered 标记，供 floor 否决占比归因）；
- `score_method`（`money_flow_xs_pct_norm`）。

### 5.5 横截面数据构建

扩展 `PaperTradingCandidateService.build_cross_section_factors()`：

- 新增 `money_flow_main` map；
- 从本地 `money_flow_daily` 一次性批量加载，不得逐 symbol 查询数据库；
- 查询上界必须是当前评估 `trade_date`，历史补跑不得读取未来镜像；
- 批量读取采用**逐票新鲜度判定**：每只 symbol 以其最新行的 `data_asof_date` 与 `trade_date`
  计算 lag，lag > `stockdb_mcp_money_flow_max_lag_days` 的 symbol 从横截面 map 与
  by_symbol 中剔除（不得只按全局最新行放行整张 map，否则某票陈旧值会混入横截面）；
- **横截面 map 构建门禁**：剔除陈旧票后的有效覆盖数 < 90% 候选或沪深两市覆盖率差
  > 5pct 时，整张 map 标记不可用，策略走 `MISSING_DATA`（有偏样本算出的分位是错误
  信号，比没有信号更危险）；
  单边市场 n/a（2026-08-03 裁决① 统一口径）：候选只有沪或只有深时忽略沪深差判定，
  只要求覆盖数 ≥90%——与 §11.2 的 T2 单边短路同一实现（两侧必须一致）；
- 日级和盘中公共上下文均可识别该 map，但 `main_money_flow` 自身只在日级运行。

新增 store 批量读取接口时，应一次查询同时返回横截面值和逐 symbol 因子 payload，例如：

```text
{
  "data_asof_date": "2026-07-31",
  "values": {symbol: net_amount_main},
  "by_symbol": {
    symbol: {
      "symbol": symbol,
      "source": "stockdb_mcp",
      "latest": {
        "ts": "2026-07-31",
        "main_net_inflow": net_amount_main
      }
    }
  }
}
```

日级批次把 `values` 写入 `cross_section_factors["money_flow_main"]`，并在构建每个 symbol 的 extra context 时把对应 `by_symbol[symbol]` 注入 `extra["money_flow"]`。不得为每个 symbol 调用 `load_money_flow_latest()` 形成 N+1 查询；`_with_money_flow_loader()` 只保留为非批次调用的本地 DB fallback。

### 5.6 Money Flow 镜像范围与预算

只镜像**包含 `main_money_flow` 且成员 enabled 的策略组**最新 execution candidate snapshot，并合并这些组的 held symbols。不得使用所有策略组的无差别并集，也不得回落全市场。

公平排序（替代字典序截断）：

1. 当前持仓优先；
2. 各消费策略组按组轮转；
3. 组内使用 `(trade_date, group_id, symbol)` 稳定哈希排序；
4. 轮转取数必须使用稳定哈希排序后的组内顺序（评审修订：此前实现轮转误读未排序原列表，
   截断顺序仍为快照 JSON 原始顺序，字典序偏置实际未消除）；
5. 每组单独统计 requested、resolved、coverage（分母为完整组候选，截断前统计），
   不能只统计截断后 pool 的“伪 100%”；
6. 截断后回传 `truncated` 标记，供覆盖率验收区分“完整覆盖”与“截断后覆盖”。

生产初始预算建议（2026-08-03 评审修订，KD-5 分域）：

- 全局总闸 `stockdb_mcp_daily_budget=5000`（CST 自然日，仅非 tick 域共享）；
- StockDB MCP provider 独立日预算 `stockdb_mcp_tick_daily_budget=2880`，与镜像/非 tick 分域；该值不再等于协调器总预算，`TickDataCoordinator` 当前上限为 72000 次/日，额外空间用于 Eastmoney 当日 fallback；
- 业务夜镜像预算 `stockdb_mcp_mirror_session_budget=2000`（19:30–次日 08:30 同
  `mirror_session_key` 计数，午夜不重置）；
- money flow 每日最多 1800 个实际消费候选；
- 其余维度预留至少 100 次；
- 成功取得目标交易日数据的 symbol 当晚不得重复调用。

> 预算分域原因（评审结论）：旧单一日计数器会让 tick 与盘后镜像互相蚕食。当前为三层约束：非 tick 总闸、MCP tick provider 2880 次/日、协调器 72000 次/日 + 25 秒/周期墙钟预算；MCP 预算耗尽或 403 只关闭 MCP 后端，不应吞掉 Eastmoney 当日 fallback。

若实际消费候选超过 1800：不得提高到全市场无界扫描；按上述公平顺序截取，并对覆盖不足的 symbol fail-closed。后续是否提高上限必须依据 qh 的 429、403、延迟和当日成功率观测单独决定。

对应配置目标：

| 配置 | 代码默认/生产目标 |
|---|---|
| `stockdb_mcp_enabled` | 代码默认仍为 false；qh 显式为 true |
| `stockdb_mcp_daily_budget` | 5000，按 CST 自然日计数的**非 tick 域**总闸 |
| `stockdb_mcp_tick_daily_budget` | 新增，2880，tick 域独立日预算 |
| `stockdb_mcp_mirror_session_budget` | 新增，2000；按 19:30–次日 08:30 的同一 `mirror_session_key` 计数，午夜不重置 |
| `stockdb_mcp_money_flow_max_symbols` | 1800 |
| `stockdb_mcp_money_flow_enabled` | Phase A/B 验收后为 true |
| `stockdb_mcp_tick_enabled` | 新增，默认 true；实际生效仍要求全局开关为 true |
| `stockdb_mcp_valuation_enabled` | qh 当前显式为 true，仅用于候选范围内基础快照补空/比对；不得据此宣称已有正式估值策略消费 |
| `stockdb_mcp_billboard_prefer_mirror` | 初始 false，5 日比对通过后再切 true |

同步修正 `app/core/config.py` 和 `StockDBMcpProvider` 中“盘中一律不调用/盘后专用”的旧注释：该限制适用于非 tick 工具；tick 是唯一受协调器保护的盘中 MCP 例外。在线采集开关只控制 provider/mirror service，不得用于屏蔽本地镜像读取。

### 5.7 策略组迁移

只迁移默认三个生产策略组：

1. 为每组新增 `main_money_flow` 成员；
2. 使用 §5.3 的新参数，不复制旧 `flow_threshold_m`；
3. 初始 weight 沿用现有 `northbound_flow` 成员 weight，以减少组合权重结构突变；
4. 将旧 `northbound_flow` 成员设为 `enabled=false`、`weight=0`，但不删除；
5. 自定义策略组不自动改写**成员**，由 API/UI 显式选择是否加入新策略；唯一例外：
   含 `main_money_flow` 且该成员 `enabled=True` 的非默认名组（如默认组改名后）会被
   幂等补 `action_policy.min_triggered_hunts_for_open=2`，且仅在 key 缺省时补、不覆盖
   运维显式配置的值（2026-08-03 五轮裁决 a：收窄兜底边界）；
6. 迁移必须幂等；
7. 一般旧 session 快照不变，新 session 才读取新成员；`main_money_flow` 当前有最小启动迁移例外：仅当日日级流程尚未执行时补成员/指纹/缺失安全门禁，不覆盖其它冻结参数；
8. 迁移动作（评审补充，2026-08-03）还包括幂等补 `min_triggered_hunts_for_open`
   （保守 3 / 均衡 2 / 激进 2，缺省或 < 该组 target 时补齐，已满足不降级，见 §5.4 注），摘要新增
   `updated_policy` 字段区分「新增成员」与「仅补 policy」；默认组改名导致名称不匹配时
   记 warning + `skipped` 说明，不再整组静默跳过；
9. 端点幂等可重复执行；`errors` 非空时返回 500 且 `detail=result` 保留全量摘要。

## 6. 平衡后的处理结论

### 6.1 Tick：保留正式使用

保持 4 个 tick 策略和现有协调器，不因维护者的非硬性提醒全面停用：

- 协调器最多 300 次/周期、72000 次/日；StockDB MCP provider 另受 `stockdb_mcp_tick_daily_budget=2880` 独立约束，Eastmoney 当日 fallback 不共用该 MCP 预算；
- 只访问实际运行池候选；
- 正缓存 90 秒、负缓存 120 秒、generation 轮转、4 秒 timeout、单周期远程窗口 25 秒与 4 线程预取保持；
- tick 使用独立 failure domain；
- tick 日预算独立计数（`stockdb_mcp_tick_daily_budget=2880`），不与镜像/非 tick 域
  共享单一日计数器（2026-08-03 评审修订，见 §5.6）；
- 新增独立子开关 `stockdb_mcp_tick_enabled`，避免关闭镜像时只能连带关闭 tick；
- 交易时段连续观察 `latest_tick_ts` 滞后分布；当前 15 分钟门禁在没有盘中证据前不直接收紧或放宽；
- 若 lag 超阈值，只移除当轮 tick 策略，不影响其它策略和订单退出链。

### 6.2 Index 成分和权重：保留并完善消费

- `get_index_stocks`、`get_index_weights` 继续按月末、按配置指数精确拉取；
- 同一 `(index_code, month_end)` 成功后永久跳过，不进入每 30 分钟重复任务；
- 成分任一端为空时禁止 diff；
- `index_rebalance` 继续以 add=+0.7、remove=-0.55 为无权重基线；
- `load_index_constituent_events()` 左连接当月和上月 `index_weight_snapshots`；
- 权重存在时按该指数同月权重横截面分位增加最多 0.10 的绝对强度：
  - add：`0.70 + 0.10 × weight_pct`；
  - remove：`-0.55 - 0.10 × weight_pct`；
- 权重缺失、单位未确认或样本不足时严格回落原基线，不阻断策略；
- 事件 detail 记录 current/previous weight、weight percentile 和评分方法。

权重不通过数值阈值猜测单位；上线前必须核对 MCP 原始字段契约，权重增强只使用同指数横截面分位。

### 6.2b Northbound 方案 B：移除北向增强与日级北向调用（2026-08-03 裁决；2026-08-03 七轮评审扩范围）

北向双源已退役，`northbound_flow` 保持 DISABLED。为彻底清理死代码与无效调用，范围覆盖
`index_rebalance` 及全部 ENABLED 策略的北向软依赖：

1. `index_rebalance` 策略移除 `northbound_flow` 因子读取与 `+0.1` boost（`nb_flow` 恒 None，
   纯死代码 + 误导性 null 输出）；保留 `ret_20` 动量 `+0.1` 增强；
2. `index_rebalance.factor_dependencies` 精确为 `index_rebalance_score/ret_20`，移除 `northbound_flow`；
3. `paper_trading_daily` 移除每交易日一次的无条件 `get_northbound_holdings_today_rank()` 调用
   （恒失败且无 ENABLED 消费方）；`day_northbound` 保留为空 dict 以兼容现有调用面；
4. 因子 `compute_northbound_flow` 与 `northbound_flow` 策略实现保留（历史语义），但不再有
   生产调用方；
5. `sector_leader_diffusion`（ENABLED）移除 legacy 与横截面两条评分路径的北向 `+0.1`
   （`nb_flow` 恒 0 的死分支），龙虎榜/动量增强保留；
6. `intraday_execution_follow`（ENABLED）移除北向 `+0.1` 与 detail 的 `northbound_flow` 字段
   （恒 None 的死输出），`score_method=abr_follow_rule_0_1` 不变；
7. `compute_sector_stats_simple`（日级/盘中板块龙头热路径）移除北向 `+0.5` 与
   `has_northbound` 字段（`day_northbound` 恒空，恒不触发的死分支）；形参暂留兼容
   四个调用点，随调用面清理后移除；
8. 两个 ENABLED 策略的 `factor_dependencies` 移除 `northbound_flow`（ENABLED 集合中北向
   依赖为 ∅）；`northbound_flow` 策略（DISABLED）自身元数据完整保留；
9. 跨截面因子 map 仍构建空 `northbound_flow`（无 ENABLED 消费方，兼容残留，不属本方案范围）。

### 6.3 Billboard：保留并接入现有策略

新增本地镜像读取与标准化路径，使 `billboard_daily` 真正服务 ENABLED 的 `dragon_tiger` 策略：

1. 新增 `load_billboard_daily(trade_date)`；
2. 统一转换为 `get_dragon_tiger_standardized()` 的 `symbol/net_buy/buy_amount/sell_amount` 契约；优先使用 `direction=ALL` 汇总行，禁止把 ALL 行与营业部 rank 行重复相加；缺少 ALL 行时才按去重后的 rank 行聚合；
3. 初始仍为 AkShare 主源、MCP 镜像 fallback/shadow；
4. 增加 `stockdb_mcp_billboard_prefer_mirror`，默认 false；
5. 连续 5 个交易日完成覆盖、金额字段、新鲜度和值级比对后才切 true；
6. prefer=true 后顺序为 MCP 镜像 → AkShare/Eastmoney fallback；
7. MCP 读取失败或镜像陈旧不得覆盖 AkShare 成功结果；
8. `buy_value/sell_value/net_value` 必须核对上游单位并按确定性契约转换到现有 dragon_tiger 因子单位，禁止按数值大小猜单位；
9. 每交易日在线 `get_billboard_list(date,date)` 最多成功执行一次，空结果也必须由 checkpoint 记录为“已完成空日”，避免重复调用。

### 6.4 Valuation：保留 StockDB，先闭环基础快照和消费门禁

本任务不允许简单改成“雪球主源”。目标角色：

- 本地 StockDB：PE/PB/股本/市值基础快照主源；
- MCP fundamentals valuation：当前只补强 `ps_ttm`；其它上游字段必须先有表结构和命名消费方才能接入；
- 雪球：并行校验和 fallback，防止单源失效。

落地步骤：

1. 新增盘后基础快照步骤，调用本地 StockDB 全市场截面一次，并只为实际候选池写 `daily_basic_snapshots`；
2. 本地基础行必须先 INSERT/UPSERT，再运行 MCP valuation；
3. MCP 继续批量 50 个代码，仅查询基础行中实际缺失的目标字段；
4. 已补齐的 symbol/chunk 当晚不重复请求；
5. 雪球只补本地和 MCP 均缺失的现有契约字段，并保留来源/字段级贡献统计；
6. 修正当前“表为空但 MCP 仍扫描”的无效路径：没有基础行时 valuation 必须 skipped，而不是发送在线请求；
7. `daily_basic_snapshots` 必须能区分基础来源和字段补充来源，至少保留字段级 fill 统计，不能用单一 `source` 掩盖混合来源。

**消费门禁**：当前没有策略或筛选调用 `get_daily_basic_batch()`，因此不得仅因数据写入成功宣称 valuation 已进入正式策略链，编码 agent 也不得自行发明估值策略。2026-08-03 后续裁决已允许 qh 开启 valuation 自动镜像，用于候选范围内的本地基础快照补空、字段级来源统计和比对；这属于数据维护链启用，不等于估值策略启用。observe/verdict 必须继续显式报告 `consumer_missing`，且不得新增无消费方字段。

### 6.5 Listed Date：保留补空

- GM/证券主数据仍为主源；
- MCP `get_all_securities` 只补 NULL，不覆盖已有日期；
- 同一业务夜全量成功一次后不再重拉；
- 后续优先针对新增证券或明确缺失 symbol 使用 `get_security_info`；
- 当前生产仍有 4 个缺口，验收目标为 0；
- 缺口未归零时只影响上市天数过滤，不阻断其它模拟盘步骤。

### 6.6 is_st / industry：保留按需诊断

- 不加入夜间自动任务；
- `is_st` 继续用于名称过滤与本地截面 ST 的少量校验；
- `industry` 继续用于本地申万/THS 映射的单票诊断；
- observe API 必须显式传参才调用；
- 诊断失败不得改变正式过滤或板块映射结果。

## 7. MCP 失败隔离、重试和 checkpoint

### 7.1 Failure Domain

将非 tick 公共 `default` 拆分为：

```text
metadata
billboard
index
valuation
money_flow
diagnostic
tick
```

工具到 domain 的映射固定为：

| Domain | 工具 |
|---|---|
| metadata | `get_all_securities`、`get_security_info` |
| billboard | `get_billboard_list` |
| index | `get_index_stocks`、`get_index_weights` |
| valuation | `get_fundamentals(table=valuation)` |
| money_flow | `get_money_flow` |
| diagnostic | `get_is_st`、`get_industry`、`get_call_auction`、`get_mtss` |
| tick | `get_ticks`、`get_last_tick` |

每个 domain 独立维护：连续失败数、熔断时间、最后错误、自适应 pacing。全局只共享预算，不共享连续失败计数。valuation 或 money_flow 熔断不得使 index/listed_date/billboard 返回 circuit open。

预算必须同时满足自然日全局上限和业务夜镜像上限。`mirror_session_key` 从当日 19:30 延续到次日 08:30，午夜不得把同一业务夜的镜像预算清零；tick 的 2880 次上限按交易日独立计数（KD-5 分域，与镜像不共享）。任何一项预算耗尽时只停止相应 MCP 调用，不影响本地 StockDB 和模拟盘主链。

### 7.2 错误分类

| 错误 | 行为 |
|---|---|
| 401/403 session 失效类 | 重建 session 后最多重试 1 次 |
| 403 `Request denied by policy` | 当前 domain 立即进入独立冷却（不累计连续失败、不伪装 5xx 熔断）；当前步骤/批次收到首个 policy_denied 后立即终止，冷却期间不得继续发 HTTP 请求或逐票消耗预算 |
| 429 | 读取 `Retry-After`；当前 domain 停止，禁止继续撞击 |
| 500/502/503/504、连接超时 | 按现有上限退避重试，并只累计当前 domain 失败 |
| 业务参数错误 | 非重试，记录 contract_error |
| 合法空结果 | MISSING_DATA/empty_completed；不得累计为网络熔断，也不得伪装有数据 |

### 7.3 持久化 checkpoint

新增 `stockdb_mcp_task_checkpoints`（命名可等价，但语义必须完整），建议唯一键：

```text
(dimension, scope_key, data_date)
```

至少包含：

- `status`: pending/running/completed/empty_completed/retryable_failed/terminal_failed；
- `attempt_count`；
- `rows_written`；
- `last_error_type`；
- `last_error_message`；
- `last_attempt_at`；
- `completed_at`；
- `next_retry_at`；
- `payload_meta` JSON。

`scope_key` 示例：

- dimension=`money_flow`、scope_key=`600000`、data_date=目标交易日；
- dimension=`valuation`、scope_key=`chunk_hash`、data_date=目标交易日；
- dimension=`index_stocks`、scope_key=`000300`、data_date=月末日期；
- dimension=`index_weights`、scope_key=`000300`、data_date=月末日期；
- dimension=`billboard`、scope_key=`all`、data_date=目标交易日；
- dimension=`listed_date`、scope_key=`all`、data_date=本业务夜目标交易日。

调度器每轮只执行 checkpoint 为 pending/retryable_failed 且到达 `next_retry_at` 的任务。进程重启后也不得重跑 completed/empty_completed。

`empty_completed` 只能用于“请求本身成功且目标日期已确认发布、业务结果合法为空”的情况。money flow 返回历史行但缺目标交易日、上游整体空响应异常或目标日尚未发布时，必须保持 retryable，不得用空 checkpoint 提前结束整夜补数。

### 7.4 调度完成语义

- 一个维度失败只把该维度放入 retryable 列表；
- 下一轮不再执行已完成维度；
- money flow 和 valuation 按 symbol/chunk 增量恢复；
- 业务夜结束后未完成维度保持 degraded，次日策略按新鲜度 fail-closed；
- 调度线程异常不能影响 FastAPI 健康检查、模拟盘 scheduler 或盘中 worker。

## 8. 分阶段编码顺序

### Phase A：稳定性底座（先完成）

1. 拆分 failure domain；
2. 实现 403/429/5xx 分类；
3. 增加 checkpoint 和幂等 DDL；
4. 调度器改为只重试失败维度/批次；
5. 确保 index/listed/billboard 优先于高调用量任务。

Phase A 未完成前，不进行全量 money flow 或 valuation 生产回补。

### Phase B：`main_money_flow` 正式策略

1. 新增策略实现文件和 registry 项；
2. 保留旧 `northbound_flow=DISABLED`；
3. 增加 money flow 批量镜像读取和横截面 map；
4. 修改候选池选择、公平排序、每组覆盖统计；
5. 执行三个默认策略组的幂等迁移；
6. 修正 `_with_money_flow_loader()`，使本地镜像消费不依赖在线采集开关；
7. 更新 observe/verdict，使其识别 `main_money_flow` 为真实 ENABLED 消费方；
8. 开启 money flow 正式镜像。

### Phase C：Billboard、Index、Listed Date

1. Billboard 镜像接入现有 dragon_tiger 消费链；
2. Index 权重进入可选评分；
3. Listed date 完成后按 checkpoint 去重；
4. is_st/industry 保持按需。

### Phase D：Valuation Shadow 闭环

1. 本地 StockDB 基础快照写库；
2. MCP 和雪球字段级补空/比对；
3. 无基础行不发送 MCP；
4. qh 保持当前受控自动镜像：仅候选范围、只补空 `ps_ttm`、无基础行不调用 MCP；无命名策略消费方时保持 `consumer_missing`，不得扩展字段或宣称策略已启用。

### Phase E：qh 部署后观察

至少观察 5 个真实交易日；阈值长期定序需累计至少 20 个交易日。

当前在线 MCP 曾返回 `403 Request denied by policy`，这是生产数据覆盖验收的外部阻塞，不是通过增加重试、切换 IP 或绕过策略限制解决的编码项。编码 agent 应完成 fail-closed 和错误隔离；只有上游恢复正常请求后，money flow 覆盖率、billboard 对比和 index 月度调用才能判定通过。

## 9. 预期代码影响范围

预计涉及但不限于：

- `app/domain/strategies/hunt/main_money_flow.py`（新增）；
- `app/domain/strategies/hunt/__init__.py`；
- `app/domain/strategies/registry.py`；
- `app/domain/factors/order_flow.py`；
- `app/services/strategy_runtime.py`；
- `app/services/paper_trading_candidates.py`（批量横截面与逐 symbol money_flow payload 注入）；
- `app/services/stockdb_mcp_mirror_service.py`；
- `app/services/data/stockdb_mcp_provider.py`；
- `app/services/data/stockdb_mcp_mirror_store.py`；
- `app/services/data/stockdb_mcp_shadow_service.py`；
- `app/services/data/akshare_market_flow_provider.py`；
- `app/services/data/akshare_security_master_provider.py`；
- `app/services/data/event_provider.py`；
- `app/services/data/tick_data_coordinator.py` / `itick_provider.py`（仅子开关和观测，不改核心算法）；
- `app/db/models.py`；
- `app/db/engine.py`；
- `app/core/config.py`；
- `app/api/system_health.py`；
- 默认策略组数据迁移逻辑。

必须遵守最小修改原则；若实际不需要某文件，不得为了“覆盖清单”产生无关改动。

## 10. 文档同步要求

编码完成后同步更新事实型文档：

- `docs/common/architecture.md`；
- `docs/common/strategy-enablement-analysis.md`；
- `docs/common/group-recommendations.md`；
- `docs/datasource/data-source-registry.md`；
- `docs/datasource/data-source-blocklist.md`；
- `docs/datasource/free-stockdb-datasource-api.md`；
- `docs/harness/stockdb-mcp-integration-plan-20260730.md` 顶部增加“后续方案见本文”的历史说明；
- `docs/q_hunter/README.md` 可同步当前实现状态。

以下原始 PRD 文件禁止修改：

- `docs/q_hunter/q_hunter.md`；
- `docs/q_hunter/q_hunter-claude.md`；
- `docs/q_hunter/q_hunter-gemini.md`；
- `docs/q_hunter/q_hunter-gpt.md`；
- `docs/q_hunter/q_hunter-grok.md`。

所有文档中的策略数量、状态、数据源、单位、调用路径和降级语义必须与最终代码一致。

## 11. 验收标准

### 11.1 静态与语义验收

- registry 为 18 个策略：17 ENABLED、1 DISABLED；
- `northbound_flow` 保持 DISABLED，描述仍明确源退役；
- `main_money_flow` 不引用 `northbound_flow` factor、northbound 数据或 northbound lane；
- `main_money_flow.factor_dependencies` 精确为 `money_flow_main/ret_20/ma_20`；
- `main_money_flow` 只读本地镜像，不在 evaluate 中调用 provider/MCP；
- 关闭在线 money flow 采集开关后，只要镜像仍新鲜，`money_flow_main` 仍可用；超过 lag 后才自然降级；
- 所有金额单位明确为万元；
- 历史补跑按 trade_date 上界读取，不读未来数据；
- 原始 PRD 文件 git diff 为空；
- 新表/索引在 `init_db()` 有幂等 DDL。

### 11.2 Money Flow 数据验收

三层覆盖率验收（2026-08-03 评审修订，替代单层 ≥90%）：

- **T0 持仓覆盖**：镜像集合 ⊇ 全部持仓 symbol，持仓覆盖 = 100%；
- **T1 组级覆盖**：每个启用 `main_money_flow` 的默认策略组候选覆盖率 >=90%（分母为完整
  组候选，截断前统计）；
- **T2 沪深均衡**：沪市组与深市组镜像覆盖率差 <=5pct（唯一能自动检出字典序偏置的断言；
  `6xxxxx` 计沪市，`0/3xxxxx` 计深市，无板块归属不计）；
  **单边市场 n/a**（2026-08-03 三轮裁决）：候选天然只有沪或只有深时 T2 无意义，
  `pass=None` 顶层短路，不再恒 False 造成持续假失败；有双侧数据时照常判定；

其它验收项：

- 最新数据 `trade_day_lag <= 2`；
- coverage 分母为完整消费候选，不得使用截断后 pool；顶层 pass 必须是 T0/T1/T2 同时达标；
- 持仓 symbol 优先覆盖；
- 同一 symbol/目标交易日成功后当晚调用次数为 0；
- 候选池缺失时不回落全市场；
- 不再出现 `sorted(symbols)[:limit]` 的字典序偏置（轮转取稳定哈希排序后的组内顺序）；
- 每个日级批次只进行一次 money_flow 批量 DB 查询，不随候选数形成 N+1；
- MCP 失败时因子为 MISSING_DATA，模拟盘其它策略继续执行；
- 批量读取逐票新鲜度：任一 symbol 最新行 lag > 阈值即剔除该票，不得只按全局最新放行。

### 11.3 策略行为验收

对真实镜像样本静态调用策略评估，必须满足：

- 强主力净流入 + 达标横截面 + 趋势/动量门禁通过 → TRIGGERED；
- 金额达标但横截面不足 → NOT_TRIGGERED；
- 横截面达标但绝对金额不足 → NOT_TRIGGERED；
- MA20 或 ret20 不可用 → MISSING_DATA；
- money flow 陈旧/缺失 → MISSING_DATA；
- 样本数 <30 → MISSING_DATA；
- detail 字段和 score_method 完整（含 `gate_binding`/`base`/`xs_sample_count`，
  `score_method=money_flow_xs_pct_norm`）；
- `NOT_TRIGGERED` 时 score 保持 0（聚合契约不变），但 detail 携带 `score_if_triggered`
  潜在分，供观察期比较“差多远”；
- 日级流程可评估，盘中运行集合不加载该策略；
- 新 session 包含新策略，旧 session 冻结快照不变。

5 日生产观察期间，按组记录：评估数、MISSING_DATA 比例、触发数、触发率、资金流分位分布，
以及 `gate_binding` 的 floor 否决占比（§11.3 验收：floor 否决占比 ≤50%，归一化 score 无
大面积并列）。若某组单日触发率连续 3 日 >30% 或始终为 0，参数不得视为验收通过，需重新校准。

### 11.4 MCP 稳定性验收

- valuation 连续失败不会使 index/listed/billboard 显示 circuit_open；
- money_flow 熔断不会影响 tick domain；
- `Request denied by policy` 首次出现后当前步骤立即停止；同一 domain 进入独立冷却，冷却期间第二个 symbol/chunk 不发 HTTP、不消耗 provider 或 coordinator 远程预算；
- 429 后当前 domain 不再继续请求，且按 `Retry-After` 设置该 domain 冷却到期
  （下一轮调用直接放行冷却判断，不得只把 retry-after 塞进 query_info）；
- 500/超时才进入退避重试；
- completed/empty_completed checkpoint 在进程重启后仍生效；
- 同一 19:30–08:30 业务夜的 mirror session budget 在午夜不重置；
- 宽窗下一轮只执行失败步骤/批次；
- 任一镜像任务失败不影响 `/health`、日级模拟盘和盘中 worker。

### 11.5 Billboard 验收

- MCP 镜像能转换为 dragon_tiger 标准字段；
- ALL 汇总行与营业部明细不重复计数，重复 abnormal/rank 行不会放大 `net_buy`；
- 金额单位经过明确字段契约转换，与现有 dragon_tiger 阈值口径一致；
- AkShare 成功时 shadow 阶段不被 MCP 空/旧结果覆盖；
- 连续 5 日记录两源 symbol 覆盖、金额字段覆盖、新鲜度和差异；
- `prefer_mirror=true` 前必须满足 5 日比对；
- prefer 切换后 MCP 失败可回退 AkShare；
- mirror 与 AkShare 都失败时仅禁用 dragon_tiger lane，不影响其它策略。

### 11.6 Index 验收

- 每指数每月成功快照只调用一次；
- 当前月/上月成分任一为空不生成事件；
- 无权重时分数与现网基线完全一致；
- 有权重时 bonus 绝对值 <=0.10；
- add 保持正向、remove 保持负向；
- 权重缺失不阻断 index_rebalance；
- 通用公告/监管因子继续排除 index_rebalance 事件。

### 11.7 Valuation 验收

- 本地基础快照先于 MCP 生成；
- `daily_basic_snapshots` 不再为 0 行；
- 无基础行时 MCP valuation 调用数为 0；
- 本地 StockDB PE/PB/股本字段不被 MCP/雪球非空值覆盖；
- MCP 在本任务内只补空 `ps_ttm`；不得顺带新增无消费方的 PCF 等字段；
- 雪球当前可用性只作为 fallback/比对证据，不宣称稳定主源；
- qh 生产 valuation 自动镜像开关保持当前 true，仅在候选范围内补空和比对；没有命名消费方时 verdict 必须显示 `consumer_missing`，不得宣称估值策略已启用。

### 11.8 Listed Date、诊断和 Tick 验收

- listed_date 空洞从当前 4 降为 0，已有非空值不被覆盖；
- 全量 securities 同一业务夜成功后不重复调用；
- is_st/industry 只在 observe 显式参数下调用；
- 协调器 tick 每周期远程调用 <=300、每日 <=72000；StockDB MCP provider 每日 <=2880，Eastmoney 当日 fallback 不共用该 MCP 预算；
- tick 超时、陈旧或预算耗尽只影响 4 个 tick 策略；
- 连续 5 个交易日记录交易时段 `latest_tick_ts` lag P50/P90/P99、timeouts、stale_rejected、策略 MISSING_DATA 比例；
- 在获得盘中分布证据前，不修改 15 分钟新鲜度门禁。

## 12. 上线、回滚和完成定义

### 12.1 上线顺序

1. 部署 Phase A，保持高调用量开关关闭，确认隔离和 checkpoint；
2. 执行默认策略组迁移并部署 `main_money_flow`；
3. 开启 money flow，确认 >=90% 每组覆盖；
4. 开启/恢复 index、listed_date、billboard shadow；
5. tick 保持现有受控运行；
6. valuation 保持当前受控自动镜像：本地基础快照先行、MCP 只补空 `ps_ttm`、无基础行不调用；正式策略消费仍等待单独决策。

### 12.2 回滚开关

至少支持独立关闭：

- `stockdb_mcp_money_flow_enabled`；
- `stockdb_mcp_billboard_enabled`；
- `stockdb_mcp_index_enabled`；
- `stockdb_mcp_valuation_enabled`；
- `stockdb_mcp_listed_date_enabled`；
- `stockdb_mcp_tick_enabled`；
- `stockdb_mcp_billboard_prefer_mirror`。

关闭任一在线采集子开关不得要求关闭本地 StockDB，也不得连带关闭其它 MCP 维度；已有新鲜镜像继续可读。若要停用 `main_money_flow` 策略，应关闭策略组成员或调整 registry，而不是借数据采集开关隐式停用。

### 12.3 完成定义

只有同时满足以下条件，任务才算完成：

- `main_money_flow` 已真实进入新 session 策略组并产生可观测评估分布；
- money flow 拉取范围对应真实消费候选，覆盖和单位正确；
- 非 tick MCP 失败域已隔离，403/429 不再放大；
- billboard、index、listed_date 按本文形成真实消费或明确诊断链；
- tick 继续受控且不阻断模拟盘；
- valuation 不再无基础行空跑；自动镜像启用与正式估值策略消费严格区分，未确定消费方前不伪装策略已启用；
- qh 连续 5 个交易日没有因 StockDB/MCP 故障中断日级或盘中模拟交易；
- 相关事实文档已同步，原始 PRD 未修改。


## 13. 2026-08-04 现网故障修正任务（本轮编码依据）

### 13.1 任务背景与现网证据

2026-08-04 开盘后，在线 StockDB MCP 的 money flow 与 tick 能力持续不可用。该故障不能归因于同日升级后的本地 `stockdb.exe`：两条链路地址、协议、调用方和失败域均独立。

截至 2026-08-04 11:57，qh 证据如下：

| 证据层 | 结果 | 裁决 |
|---|---|---|
| 本地 StockDB `/stockdb/health` | `data_asof_date=20260803`、`trade_day_lag=1`、5/5 探针成功 | 本地数据层当前健康 |
| 本地轻量读取 | 日线约 0.049 秒；批量股本 4/4 命中 | 08-04 本地升级未造成当前 MCP 故障 |
| qh 新进程 MCP `initialize` | HTTP 403，约 0.122 秒，正文 `Request denied by policy` | 拒绝发生在握手层，不是工具参数或旧 session 问题 |
| qh 新进程 `get_ticks` | 连续 3 次均为 `policy_denied` | tick 不可用可在应用进程外稳定复现 |
| money flow 持久 checkpoint | 260 completed、891 retryable_failed | 覆盖不足是持久事实，不以调用日志代替 |
| checkpoint 错误分布 | 884 policy_denied、4 HTTP 503、3 ConnectTimeout | 主故障为策略拒绝，另有少量服务端/网络故障 |
| money flow 候选覆盖 | 最低组约 17.02%，镜像业务夜预算在 08:29 耗尽 | 现有宽窗重试放大了上游拒绝并耗尽预算 |
| tick 运行态 | 09:46、10:49 两次打开 tick domain 熔断；盘中 load guard 多轮关闭 `tick_data` | MCP 失败与运行时负载保护叠加 |
| tick 策略结果 | 三类可统计策略最新 253/253 为 MISSING_DATA | fail-closed 生效，但上游失败原因未被验收面板明确展示 |

**根因裁决**：上游在线 MCP 当前拒绝访问只能由上游恢复；q-hunter 本轮不承诺“绕过 403 后重新取得数据”。本轮编码目标是修复 q-hunter 对明确上游拒绝的放大、预算浪费、盘中阻塞和静默观测缺口，使一次明确拒绝快速收敛为可解释、可恢复、不中断主链的 domain 级降级。

### 13.2 上下文与架构边界

#### 13.2.1 08-04 本地 StockDB 新架构

维护者公告新增：

- 多数据库、多数据源；
- `rd.set()` 写入 `./mydb` 私有数据；
- 日线、分钟、tick、财务按需勾选更新；
- 多数据源同步与分区存储；
- `数据更新.exe -run 16:00` 定时更新；
- 多个 `data-N` 目录热插拔/共享；
- 更新期间 `stockdb.exe` 无需关闭，完成后无感重载；
- 多 socket 并发与模糊/范围读取优化。

本轮边界：

1. 这些能力属于 Windows 本地 StockDB 链，不改变 `http://8.138.149.215:7898/mcp` 的在线策略、可用性或配额。
2. q-hunter 已用 PostgreSQL 持久化 MCP 镜像；本轮不使用 `rd.set()/mydb` 再建第二套镜像，不引入跨 Windows/PostgreSQL 双写一致性问题。
3. 本轮不因“128 进程无卡顿”宣传直接移除 bridge `_STOCKDB_REQUEST_LOCK` 或把 `STOCKDB_BATCH_MAX_WORKERS` 从 1 放大。并发调整必须在收盘后另做轻/重查询分级验收。
4. 可在 Windows 运维层采用 16:00 定时更新和热重载，但验收仍以 qh 读回 `/stockdb/health.data_asof_date`、轻量查询和持久数据为准，不能只看更新进程退出码。
5. 公告虽提到 tick 可选更新，但当前未证明本地 tick 的 HTTP/SDK 查询契约、交易时段时效和 q-hunter 消费适配；本轮不把 ITickProvider 切到本地 StockDB，也不新增未经验证的 fallback。

#### 13.2.2 当前已落地主体

Phase A-E 的主体代码已部署，包括 failure domain、预算分域、checkpoint、`main_money_flow`、候选公平排序、基础快照、tick 协调器及 observe。编码 agent 必须在现有实现上做最小修正，不得重写整条镜像链、回退现有策略 API 或改变已冻结 session 语义。

当前需要修复的代码事实：

1. `StockDBMcpClient._post()` 已能识别 `policy_denied`。
2. `StockDBMcpProvider._call_with_retries()` 对 policy_denied 直接返回，但没有写 domain 冷却状态。
3. `mirror_money_flow()` 仅在 `circuit_open/budget_exhausted` 时中止，未在 policy_denied 首次出现时停止逐票循环。
4. TickDataCoordinator 仅做 `(trade_date, symbol)` 负缓存；明确的数据源级拒绝仍会换 symbol 继续请求并消耗周期/日预算。
5. 镜像摘要的 `attempted=len(pending)` 不是实际远程调用数；现网出现“attempted=1268、failed=1”的矛盾输出。
6. observe 主要返回配置上限、镜像覆盖和 scheduler 摘要，不包含各 domain 当前冷却、最后错误、实际预算已用量和 tick 数据源级停止原因。
7. §4 固定优先级为 index → listed_date → billboard → valuation → money_flow；当前 `run_daily_mirror()` 顺序为 listed_date → billboard → index → valuation → money_flow，需按本文恢复一致。

### 13.3 必须实现的改动点

#### 13.3.1 Provider：policy_denied 独立 domain 冷却

在 `app/services/data/stockdb_mcp_provider.py` 完成：

1. 为 domain runtime state 增加可观测字段，命名可等价但语义必须包含：
   - `last_error_type`；
   - `last_error_message`；
   - `cooldown_reason`；
   - policy/429/连续失败熔断各自的冷却截止或剩余秒数；
   - `consecutive_failures`；
   - `pacing_extra_seconds`。
2. policy_denied 首次出现时：
   - 不增加 `consecutive_failures`；
   - 不标成 5xx circuit failure；
   - 使用现有 `stockdb_mcp_circuit_cooldown_seconds` 作为初始 domain 冷却时长，`cooldown_reason=policy_denied`；
   - 返回 `policy_denied=true`、`domain_blocked=true`、`failure_domain`、`retry_after_seconds` 和上游错误。
3. 冷却期内后续调用在预算扣减和 `_respect_min_interval()` 之前返回，不发送 HTTP，不增加 provider 日预算或镜像 session 预算。
4. 429 继续使用 `Retry-After` 独立冷却；5xx/超时继续按连续逻辑调用阈值熔断。三类原因必须可区分，不得统一伪装成 `circuit_open` 后丢失原始原因。
5. domain A 的 policy 冷却不得阻断 domain B；tick 与 money_flow 必须继续独立。
6. 增加只读 runtime snapshot 方法，返回预算和所有已出现 domain 的状态；时间字段只暴露剩余秒数或 ISO 时间，不暴露 `time.monotonic()` 原始值。

#### 13.3.2 Mirror：首次明确拒绝立即终止当前步骤

在 `app/services/stockdb_mcp_mirror_service.py` 完成：

1. 提取统一停止判定，至少识别：
   - `policy_denied` / `domain_blocked`；
   - `rate_limited`；
   - `circuit_open`；
   - `budget_exhausted`；
   - `mirror_session_budget_exhausted`。
2. money_flow 收到首个 policy_denied 后立即 break，禁止继续遍历 1800 个 symbol。
3. valuation 收到首个 domain 阻断后立即停止后续 chunk；index/listed/billboard 的组合循环按同一语义处理。
4. policy_denied 仍是外部可恢复错误：当前已调用 scope 可写 `retryable_failed`，未调用 scope 不得伪造 attempt/checkpoint。
5. 摘要字段改为：
   - `pending_count`：进入本轮时未完成 scope 数；
   - `actual_attempted`：本轮实际调用 provider 的 scope 数；
   - `failed` / `ok` / `missing` / `stale_only`；
   - `stop_reason`；
   - `stop_failure_domain`；
   - `last_error_type` / `last_error_message`；
   - 保留兼容字段 `attempted` 时，其值必须等于 `actual_attempted`，不得再等于 pending 数。
6. `run_daily_mirror()` 顺序调整为 index → listed_date → billboard → valuation → money_flow；completed/empty_completed 仍按 checkpoint 跳过。
7. 任一步骤 policy_denied 只停止该 domain/步骤，不得提前终止其它独立低调用量步骤；全局预算耗尽时才允许停止所有后续在线步骤。

#### 13.3.3 TickDataCoordinator：数据源级冷却与预算正确性

在 `app/services/data/tick_data_coordinator.py` 完成：

1. 增加 coordinator 级上游冷却状态，至少记录：
   - `source_cooldown_reason`；
   - `source_cooldown_remaining_seconds`；
   - `last_upstream_error_type`；
   - `last_upstream_error_message`；
   - `last_upstream_failure_at`。
2. `_do_fetch()` 返回 policy_denied/domain_blocked/rate_limited/circuit_open 时，将 provider 的剩余冷却同步到 coordinator。
3. source cooldown 内对其它 symbol 返回 `source_cooldown`：
   - 不调用 ITickProvider；
   - 不增加 `_cycle_fetch_count` / `_day_fetch_count`；
   - 不把每个 symbol 写成新的远程失败负缓存；
   - 不影响已有新鲜正缓存读取。
4. timeout、陈旧、合法单票缺失仍按现有 symbol 级负缓存处理，不能因本轮修复扩大成数据源级停摆。
5. `end_cycle()` 增加 outcome 统计，至少区分 `fresh/cache/negative_cache/stale_rejected/timeout/policy_denied/circuit_open/source_cooldown/budget_exhausted`；当前只报告 remote_fetches/timeouts 不足以判断数据源真实状态。
6. load guard 关闭 `tick_data` 时继续 fail-closed；但 manifest 必须区分“load guard 禁用”和“MCP 上游冷却”，禁止把二者合并成笼统 MISSING_DATA。

#### 13.3.4 Observe、verdict 与 daily-ops

在 `app/services/data/stockdb_mcp_shadow_service.py`、`app/api/system_health.py` 和 `.agents/skills/q-hunter-daily-ops/` 完成：

1. `GET /api/system/stockdb-mcp-observe` 新增只读 `runtime`：
   - provider 非 tick/tick 日预算 `used/total/remaining`；
   - 当前业务夜 session budget `key/used/total/remaining`；
   - 各 domain 状态、最后错误与冷却剩余时间；
   - 不发起在线 MCP 探测。
2. `mirror_scheduler.last_summary` 必须保留 §13.3.2 的实际尝试和停止字段。
3. verdict 遇到以下状态必须形成明确 risk/blocker，不能只写“继续观察宽窗补齐”：
   - `policy_denied`；
   - domain 冷却反复；
   - session/daily budget exhausted；
   - money_flow 覆盖不足且本业务夜已经停止；
   - tick policy/circuit 与 load guard 同时出现。
4. observe HTTP 200 只代表观察 API 可读，不能被解释为在线 MCP healthy；增加独立 `upstream_status=ok/degraded/blocked/unknown`。
5. daily-ops 输出必须分别报告：本地 StockDB、在线 MCP 镜像新鲜度、在线 MCP runtime、tick coordinator；不得将其中任一链路状态互相推断。
6. Phase 0 连续 5 日证据继续作为趋势观察，不再作为生产开关是否允许开启的阻断项；verdict 不得重新加入已裁决取消的前置门槛。

#### 13.3.5 本地 StockDB 08-04 能力的有限运维增强

本轮代码不得扩大 bridge 并发。允许的最小调整仅包括：

1. 文档/巡检识别“热更新后服务不重启”属于正常路径；数据更新完成后读回 `data_asof_date` 验收。
2. 若 Windows 已配置 `数据更新.exe -run 16:00`，记录计划任务状态和最近更新时间；q-hunter 不远程执行或修改 Windows 定时任务。
3. 保留端口可达但查询超时的深度健康检查；热更新能力不等于永久不会再假死。
4. 并发锁放宽、本地 tick 接入、`rd.set()/mydb` 私有镜像均列为后续独立任务，不进入本轮提交。

### 13.4 编码任务顺序

编码 agent 必须按以下顺序执行，前一项未完成不得先改策略或数据源角色：

1. **T1 Provider domain gate**：实现 policy 独立冷却、预算前短路、runtime snapshot。
2. **T2 Mirror stop semantics**：统一 stop 判定，修复 money_flow/valuation 循环和实际计数。
3. **T3 Tick source cooldown**：实现不耗 coordinator 预算的数据源级冷却及 outcome 统计。
4. **T4 Observe/verdict**：暴露 runtime、预算、错误和 stop_reason，消除 observe 200 的健康误判。
5. **T5 Daily-ops**：新增 policy/budget/circuit/load-guard 分层裁决。
6. **T6 Scheduler priority**：恢复 index → listed_date → billboard → valuation → money_flow。
7. **T7 文档同步**：更新事实型架构、数据源注册表和运维技能口径；禁止修改原始 PRD。
8. **T8 自动化与 qh 验收**：按 §13.6 完成测试、基线对比、新进程复现和持久状态读回。

预期主要影响文件：

- `app/services/data/stockdb_mcp_provider.py`；
- `app/services/stockdb_mcp_mirror_service.py`；
- `app/services/data/tick_data_coordinator.py`；
- `app/services/data/stockdb_mcp_shadow_service.py`；
- `app/api/system_health.py`；
- `.agents/skills/q-hunter-daily-ops/scripts/check_qh_daily_ops.py`；
- `.agents/skills/q-hunter-daily-ops/SKILL.md`；
- `tests/test_stockdb_mcp_provider.py`；
- `tests/test_stockdb_mcp_mirror.py`；
- `tests/test_tick_data_coordinator.py`（当前无既有承载文件，允许新增最小测试文件）；
- 受事实变化影响的 `docs/common/`、`docs/datasource/` 文档。

不得为了覆盖清单改动没有实际需要的文件。

### 13.5 插桩证据表

编码完成后，下列字段必须能从 API/持久状态读取，不接受仅凭调用 mock 顺序宣称通过：

| 观察面 | 必须字段 | 验收用途 |
|---|---|---|
| provider runtime | domain、last_error_type/message、cooldown_reason、cooldown_remaining_seconds、consecutive_failures、pacing | 区分 policy/429/5xx，证明失败域隔离 |
| provider budget | non_tick/tick/session 的 used/total/remaining、session_key | 证明冷却短路不消耗预算 |
| mirror step | pending_count、actual_attempted、ok/missing/failed、stop_reason/domain、last_error | 证明首个明确拒绝后停止，消除 attempted 伪数 |
| checkpoint DB | status、attempt_count、last_error_type/message、next_retry_at | 证明重启后进度和失败状态仍在 |
| tick coordinator | outcome_counts、source_cooldown_reason/remaining、last_upstream_error、remote_fetches/day_remote_fetches | 证明数据源冷却不按 symbol 放大且不耗额度 |
| load guard | disabled_lanes、state、reason | 区分上游不可用和运行时过载 |
| observe verdict | upstream_status、risks/blockers/passes | 防止 observe 200 被误判为 MCP healthy |
| 本地 StockDB | data_asof_date、trade_day_lag、5 个 probe、轻量查询耗时 | 证明本地与在线故障分离 |

### 13.6 测试与验证方法

#### 13.6.1 自动化测试

编码 agent 必须补齐并运行：

1. `tests/test_stockdb_mcp_provider.py`
   - 第一次 policy_denied 发送 1 次 HTTP 并写入 policy cooldown；
   - 同 domain 第二次调用不触发 client、预算不增加，返回原始 cooldown reason；
   - 另一个 domain 仍可调用；
   - policy 不增加 consecutive_failures；
   - 429、5xx/timeout、session_expired 原有语义不漂移；
   - runtime snapshot 的 used/remaining 与真实调用一致。
2. `tests/test_stockdb_mcp_mirror.py`
   - N 个 pending symbol 中首个 policy_denied 时 provider 调用数为 1；
   - `pending_count=N`、`actual_attempted=attempted=1`、`stop_reason=policy_denied`；
   - 未调用 symbol 不新增 checkpoint/attempt；
   - valuation 首个 domain block 后不请求后续 chunk；
   - 一个 domain 被拒绝不阻止后续独立步骤；
   - 调度顺序精确为 index/listed_date/billboard/valuation/money_flow。
3. `tests/test_tick_data_coordinator.py`
   - 首个 policy_denied 后其它 symbol 返回 source_cooldown，`_do_fetch` 只调用 1 次；
   - source_cooldown 不增加 cycle/day remote fetch；
   - 正缓存仍可读；
   - 单票 stale/timeout 仍只做 symbol 负缓存；
   - `end_cycle()` outcome_counts 与 source cooldown 插桩完整。
4. observe/daily-ops 相关既有测试
   - API 200 且 `upstream_status=blocked` 可同时成立；
   - policy、budget exhausted、tick+load-guard 组合能产生明确 risk/blocker；
   - 不再因缺 Phase 0 五日证据阻止已裁决启用维度。

#### 13.6.2 pytest 基线比较

必须遵守项目 review 规则：

1. 在当前工作树运行完整既有 pytest 套件；
2. 用 `git archive HEAD` 创建干净副本，在相同 Python/依赖/数据库条件下运行同一套件；
3. 报告“HEAD 红几项 / 当前红几项 / 新打红几项”；
4. **新打红必须为 0**，不允许将失败留给下一轮；
5. ORM/DDL 或 checkpoint SQL 若有改动，必须包含按 ORM DDL 建表后写入并从数据库读回的断言，不能只验证函数调用顺序；
6. 不得用 `py_compile`、import 或 FakeSession 代替 pytest 和持久状态读回。

#### 13.6.3 qh 新进程复现与部署后验证

部署前先保留故障基线；部署后使用新的容器进程执行受控探针：

1. 新进程第一次 `initialize/get_ticks` 若上游仍 403，应得到 `policy_denied` 并建立 domain cooldown。
2. 同一新进程立即发起第二个同 domain 调用：
   - 不新增 HTTP 请求；
   - 返回 `domain_blocked/source_cooldown`；
   - provider 与 coordinator 预算均不增加；
   - 耗时应为本地短路级，而不是再次等待网络 timeout/pacing。
3. 另一个 domain 的受控单次探针不应因 tick policy cooldown 显示同 domain blocked；若上游也独立返回 403，应形成其自己的 domain 状态。
4. 盘中不得手工触发全量 mirror；tick 探针只允许最小次数。镜像 step-stop 验收在收盘后或隔离环境执行。
5. 部署前后的探针必须报告 HTTP 实际调用数、状态、耗时、failure_domain、cooldown_reason 和预算变化。

#### 13.6.4 持久状态读回

部署后必须从 qh PostgreSQL 和 observe API 读回：

1. `stockdb_mcp_task_checkpoints` 按 status/attempt_count/last_error_type 聚合；
2. 首个 policy_denied 后，未实际调用 scope 的 attempt_count 不增加；
3. completed/empty_completed 在应用重启后仍跳过；
4. mirror summary 的 `actual_attempted` 与本轮新增 checkpoint `attempt_count` 相互一致（**逻辑 provider 调用次数**：一次 `get_xxx` 计 1）。provider **日预算增量**在 policy/429 无重试路径上可与之对齐；5xx/timeout 退避重试会使 budget_delta ≥ actual_attempted，验收时不得要求三者恒等，应分别核对逻辑调用与预算/HTTP 尝试；
5. observe runtime 显示 policy cooldown，冷却到期后可恢复一次受控探测；
6. 上游恢复后，成功调用清理对应 policy cooldown 和最后阻断状态，但不得清理其它 domain 的独立状态；
7. 本地 StockDB 继续读回新鲜 `data_asof_date`，证明在线修复没有破坏本地链。

#### 13.6.5 生产观察

上线后至少观察 5 个交易日，但该观察不是上线前置门槛：

- 每日 policy_denied/429/5xx/timeout 次数；
- 每 domain 冷却次数和持续时间；
- money flow actual_attempted、覆盖率和预算消耗；
- tick remote_fetches、source_cooldown、timeout、MISSING_DATA、load guard 禁用时长；
- 模拟盘 scheduler/worker 是否按期完成；
- 本地 StockDB data_asof_date 和轻量查询耗时；
- 上游恢复后覆盖是否增量恢复，而非重拉 completed scope。

### 13.7 明确裁决与回滚

本轮唯一批准方案是：**保留现有本地 StockDB + 在线 MCP 镜像分工，修复 policy/domain 控制面、循环停止语义、tick 数据源级冷却和可观测性。**

禁止以下替代做法：

- 通过提高预算、缩短冷却或增加重试绕过 policy_denied；
- 遇到 MCP 失败后回落全市场逐票扫描；
- 将 money flow 缺失填 0、沿用陈旧值或把 MISSING_DATA 改成 NOT_TRIGGERED；
- 因本地 08-04 升级直接移除 bridge 全局锁；
- 未验收本地 tick 契约就切换 ITickProvider；
- 用 `rd.set()/mydb` 与 PostgreSQL 双写同一镜像；
- 因在线入口关闭而阻止策略读取仍在新鲜度窗口内的本地镜像。

回滚仍使用各维度独立开关；若本轮修复异常，优先关闭对应在线采集/tick 子开关，保留本地镜像消费和本地 StockDB 主链。不得用关闭 `stockdb_mcp_enabled` 作为长期掩盖单 domain 缺陷的默认方案。

### 13.8 本轮完成定义

同时满足以下条件才允许宣称 08-04 修正完成：

1. 新进程可复现上游错误，且第二次同 domain 调用被本地冷却短路；
2. policy_denied 首次出现后 mirror 当前步骤实际调用数停止在 1，不再逐票放大；
3. tick source cooldown 不消耗 coordinator/provider 远程预算，不阻断正缓存和退出链；
4. `attempted`、checkpoint attempt_count、provider budget 增量三者一致；
5. observe 能明确显示 upstream blocked、domain、原因、冷却和预算，不再以 HTTP 200 掩盖故障；
6. money_flow/tick 故障不影响其它 domain、本地 StockDB、FastAPI health 和模拟盘主链；
7. 完整 pytest 与 HEAD 基线对比新打红为 0；
8. qh 部署后完成持久状态读回，非仅 mock 调用序列；
9. 相关事实文档和 daily-ops 规则同步，原始 PRD 无改动；
10. 本地 08-04 升级的热更新、私有库、多数据源能力未被未经验证地扩展进正式消费链。
