# event_view 逐标的 cold fetch 消除方案（2026-08-11，评审后修订）

> **2026-08-13 更新（symbol 专属事件链路下线）**：§2.1/§2.2 的 `preload_symbol_supplement_events`
> 并发预加载与逐标的二段评分机制已整体下线并删除。核查发现：
> 1. **架构错配（根本原因）**：三个接口均为全市场/按日截面表（`stock_ggcg_em` 返回全市场 14.6 万行、
>    `stock_profit_forecast_em` 返回全市场 2819 行、`stock_gdfx_holding_change_em` 按 date 查截面），
>    却被塞进 1570 标的×3 的逐票循环——即使签名不漂移，这也是 1570 倍冗余扇出。
>    正确形态是「每日 1 次全市场拉取 + 本地按 symbol join」，成本从 26 分钟降到秒级。
> 2. **下游零专属消费方**：两个**专属**因子 `compute_holder_change_signal` /
>    `compute_earnings_expectation_delta` 在整个 `app/` 下零外部引用。
>    注：通用 `compute_event_score` / `compute_risk_flag` / `compute_business_relevance`
>    消费 `ctx.event_scores` 全量（不按 source 过滤），链路若通这三类事件会经 `event_score`
>    影响决策——因此本次性质是**能力下线裁决**，不是纯死代码清理。
> 3. **akshare 1.18.53 签名漂移（把慢变成全错）**：`stock_ggcg_em(symbol=)` 语义从个股变市场类别
>    （KeyError）、`stock_gdfx_holding_change_em` 参数从 symbol 改 date 且 akshare 自身列数 bug
>    （ValueError）、`stock_profit_forecast_em` 删除 indicator 参数（TypeError）。
>    实测 2/3 上游可用（ggcg/profit_forecast），仅 `stock_gdfx_holding_change_em` 因 akshare
>    自身 bug 不可用；但均不适用于逐票调用。
> 4. **无行为回归证据**：akshare 1.18.53 发布于 2026-04-07，该能力至少已死 4 个月，
>    `total_events` 从未含这三类事件，删除后 `total_events` / `llm_ratio` 等口径不变。
>
> 下线范围：`preload_symbol_supplement_events` / `_collect_symbol_akshare_events` /
> `_append_symbol_akshare_events` / `SecurityMasterProvider.get_management_change`·
>`get_shareholder_change`·`get_profit_forecast` / 两个专属因子函数及其 REGISTRY 条目。
> `build_symbol_event_view` 的市场级公告降级 cold fetch（§2.3 / P0-1）保留不变。
> 放大器本体 `_call_with_retry` 同期修复：确定性异常（TypeError/KeyError/ValueError）不重试，
> 且该接口当日首次确定性失败即短路剩余调用。
>
> 以下原文保留作为历史决策记录。

## 1. 背景与根因

2026-08-10 日级 worker `execute_daily` 耗时 29373s（489.6 分钟），其中 `evaluate.event_view` 占 11157s（39%），单标的 avg 9005ms × 1239 标的。

**根因**：`EventDataProvider.build_symbol_event_view`（`event_provider.py:1410`）在日级 evaluate 循环里以默认 `allow_cold_fetch=True` 调用，每个标的独立发起最多 6 次串行 HTTP（巨潮公告 + AkShare 公告 + 管理层/股东/盈利预测 + 业务上下文）+ 2 次 DB，而市场级 `fetch_market_events` + `score_events` 已经预加载过全市场公告与评分。

属「看起来批量预加载了，实际最常见路径逐标的 cold fetch 重跑」的高危模式（NameError 同型）：`base_events`/`base_scores` 只作合并基线，`allow_cold_fetch=True` 下 cold fetch 拉来的才作为增量参与评分，预加载结果并未让逐标的循环跳过抓取。

### cold fetch 各调用与市场级的关系

| 行号 | 调用 | 与市场级关系 |
|---|---|---|
| 1443→871 | `cninfo.query_announcements(symbol)` | **重复**（市场级 1007 已拉全市场并按 target_symbols 过滤） |
| 1443→900 | `akshare.market_flow.get_announcements` | 重复（降级源） |
| 939→656/684/711 | `_append_symbol_akshare_events`（管理层/股东/盈利预测） | **市场级未覆盖**（symbol 专属） |
| 1468→1565→579 | `_get_symbol_business_context`→`get_stock_business_info` | **市场级 score_events 用 use_business_context=False 未拉** |

## 2. 方案（评审修订版：两阶段预加载 + 逐标的评分 + 条件降级）

### 2.1 阶段一：`preload_symbol_supplement_events` 并发收集（不评分）

- 并发度 `_SYMBOL_SUPPLEMENT_MAX_WORKERS = 6`（保守，规避东财限流；skill 实测新浪 8 路无 429）。
- **不重复拉公告**：市场级 `fetch_market_events` 已按 target_symbols 过滤覆盖全市场公告。
- 每个 symbol 经 `_collect_symbol_akshare_events` 收集三类 symbol 专属事件（管理层/股东/盈利预测），按 `existing_fps` 去重。
- **不评分、不预热业务上下文**（评审 P0-2/P0-3 修订）。
- 返回 `(by_symbol, stats)`：`by_symbol` 为 `{symbol: [RawEventItem]}`；`stats` 为数据源插桩（P1-4）——`attempted/ok/missing/error` 总计 + 每源 `{source}_attempted/ok/missing/error`。

### 2.2 阶段二：evaluate 循环内按运行池顺序逐标的评分

`_step_evaluate_symbols` 对每个 `symbol_supplement_by_symbol[symbol]` 非空的标的：

1. 调 `ep.score_events(supplement_events, use_business_context=True)`——**保持每标的 LLM 预算（`llm_call_budget_per_run=500`）与单事务语义**（评审 P0-2），与原逐标的 cold fetch 路径一致。
2. 业务上下文仅在确有增量事件的标的上延迟拉取（评审 P0-3），provider 24h 进程内缓存。
3. 合并进 `symbol_events`/`symbol_event_scores`。

**避免**把全部补充事件合并为一次 `score_events`（评审阻断项）：那样会把预算从「每标的 500」漂移为「全局 500」，且 `as_completed` 网络完成顺序聚合 + 按输入序号截断会造成同优先级事件进 LLM 的结果随网络时序变化。

### 2.3 市场级公告降级（评审阻断项 P0-1 修订）

- `_step_preload_market_data` 在 ``fetch_market_events`` 返回后、合并指数调仓事件**之前**记录 `market_events_ok = bool(market_events_result.available)`（与盘中 `market_ok` 同口径；评审 P0-2，避免 index_rebalance 注入伪造公告可用）。
- `_step_evaluate_symbols` 传 `allow_cold_fetch=not market_events_ok, allow_llm_score=not market_events_ok`：
  - 市场级公告可用（最常见路径）：不 cold fetch，仅内存合并——这是消除 11157s 的核心。
  - 市场级公告失败（降级路径）：恢复逐标的 cold fetch（公告 + symbol 事件 + 评分），避免把残缺公告数据当完整数据评估。

## 3. 不变量与风险

- **评分口径不变**：逐标的 `score_events(use_business_context=True)` 与原 cold fetch 路径完全一致；业务上下文已按需预热，语义一致。
- **LLM 预算语义不变**：每标的独立 `score_events` 调用，每次预算 500，与原路径一致。
- **不丢 symbol 专属事件**：管理层/股东/盈利预测三类在阶段一并发收集，阶段二按标评分，合并进 `events_by_symbol`。
- **公告去重**：`existing_fps` 取自市场级事件指纹，增量事件按指纹去重，不会重复评分。
- **降级容错**：市场级公告失败时自动恢复 cold fetch；并发收集单标的失败不影响其他标的。
- **并发限流**：6 路保守；若实测触发东财 429，下调 `_SYMBOL_SUPPLEMENT_MAX_WORKERS` 到 4。
- **性能边界**：底层 `@rate_limited()` 令牌桶固定 5 次/秒。新进程缓存为空时每标的 3 次（三类补充源，不含业务上下文），1239 标的 ≈ 3717 次 ≈ 令牌桶理论下限约 743s（12.4 分钟）。实际并发 6 路受限流器全局节流约束，收益来自「避免逐标的 6 次串行 HTTP + 避免重复公告拉取」。

## 4. 插桩（评审 P1-4 修订）

- `symbol_supplement.{attempted/ok/missing/error}` 及 `{source}_*`：数据源健康度，通过 `perf.incr` 写入 `daily_worker_perf.execute_daily.counters`（非 calls）。
- `symbol_supplement_attempted_symbols`：尝试评分的标的数（try 前计数，含失败）。
- `symbol_supplement_requested_events`：提交评分的事件总数。
- `symbol_supplement_returned_events`：实际返回评分数。
- `symbol_supplement_frozen`：已持久化冻结数。**验收不变量：`requested_events == returned_events == frozen`**，三者任一不等即说明静默漏评分或部分事件未持久化（`_persist_scores_batch` 失败仅 debug 记录，无告警；评审 P1）。
- `symbol_supplement_score_failed_symbols`：评分异常被隔离的标的数（不中断日级执行，评审 P0-2）。
- `market_events_score_failed` / `market_events_empty`：市场公告评分异常/空数据计数。
- 日志：`批量预加载 symbol 专属事件完成 | symbols=… incremental_events=… workers=… stats=…`。

## 5. 预期收益

- `evaluate.event_view` 从 avg 9005ms/标的 降到 ms 级（最常见路径仅内存合并），11157s → 秒级。
- symbol 专属事件抓取从 1239×3次串行 → 6 路并发（受限流器约束，预计 12~25 分钟，非此前文档误估的 <10 分钟）。
- `execute_daily` 主瓶颈收敛到 `preload.daily_bars_loop`（单独优化项，见 skill P0-A）。

## 6. 验收

- 下个交易日 `daily_worker_perf.execute_daily.steps_desc`：`evaluate_symbols` 应从 11469s 降到分钟级。
- `evaluate.event_view` bucket 的 avg_ms 应从 9005ms 降到 ms 级。
- `symbol_supplement.*` 插桩可见，`attempted = ok + missing + error` 守恒，且 `requested_events == returned_events == frozen`（所有提交事件均已评分且持久化冻结，读回不变量）。
- `symbol_supplement_attempted_symbols` ≈ 有增量事件的标的数（<= 运行池标的数），`score_failed_symbols` 为 0（或显著小于 attempted）。
- 事件评分 `score_method_counts` 的 `llm`/`keyword_neutral` 分布与改造前同口径（无新增 legacy_fallback）。
- `announcement_event` 策略触发数不因本改动异常归零（symbol 专属事件仍在 `event_scores` 中）。
- 市场级公告失败（故障演练）时 `evaluate.event_view` 恢复逐标的 cold fetch，策略不出现静默 MISSING_DATA；公告评分失败（`market_events_score_failed`）时同样降级，`market_events_ok` 保持 False。
