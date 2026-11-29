# 模拟盘委托行为结构修正实施计划（2026-08-31）

> 状态：**T7 DEPLOYED ON QH**  
> 权威分析：`docs/trade-history/委托数据深度分析报告-20260831.md`  
> 实施方式：**一次完成 P0 结构修正，部署到 qh 新进程后立即验收；不设置 5/10/20 个交易日观察期。**  
> 后续策略调参、分数 sizing、尾盘容量和 repricing 只在上线后用新数据分析，不阻塞本次代码交付。

## 0. 编码 Agent 硬约束

1. 本文已冻结本轮裁决。代码事实与本文冲突时，先在本文记录冲突并向用户报告，**不得自行改设计**。
2. 只实施本文 T1~T7；禁止顺手调整策略阈值、权重、持仓数、单票上限或下单价格。
3. 不新增测试文件、探针脚本、功能开关或额外方案文档。验收使用现有 API、数据库持久状态、真实历史流水和 qh 新进程。
4. 不关闭或重建当前模拟盘 session，不重置基准权益，不修改持仓，不自动开关 Profit Sweep。
5. 涉及活跃 session 冻结快照的配置变更必须走本文规定的显式、幂等迁移；禁止启动时静默修改。
6. 所有 JSON 更新必须在原值上 merge，禁止覆盖已有 `DecisionSnapshot.extra`、`PaperTrade.extra` 或 `session.input_manifest`。
7. 完成状态以**新进程真实调用 + 持久状态读回**为准；静态检查、源码阅读和函数调用序列不能单独作为完成证据。

---

## 1. 结论与本轮边界

本轮只修复已经由真实流水和当前代码共同证明的结构问题：

1. `max_positions` 没有计入其它标的未终结/状态不确定买单，导致 12/21 个日快照超过上限 10。
2. 三个 ABR tick hunt 来自同一信息族，却可以重复满足最小触发数。
3. 三个常见 ABR `score_method` 被归为 `unknown`，现有混合口径审计在主路径静默失效。
4. OPEN/ADD 决策可能没有订单，也没有持久化 skip reason；tail 已真实触发但外部无法判断派单失败点。
5. `time_stop_days` 使用自然日而非交易日，且下单时没有冻结完整 entry thesis。
6. 正式 `/strategy-attribution` 因状态判断和卖出归因实现问题全部落入 `unattributed`。

本轮**不做**以下行为调整：

- 不把 `impact_sweep_recovery` 阈值改成 0.68，不把权重改成 0.6，也不停用该策略；
- 不把 `max_positions` 从 10 改为 6~8，不把 `max_position_pct` 提高到 18%；
- 不启用固定 40%/60%/80%/100% 分数 sizing；
- 不新增 tail 预留槽位/现金，不降低 tail 阈值；
- 不启用 60~120 秒追价或 0.3% 滑点；
- 不把持仓周期改为多策略最大值或加权值；
- 不回写或删除历史委托、成交、日快照和决策快照事实。

这些项目在本次上线后直接使用新产生的可审计数据分析，不设预上线观察期。

---

## 2. 任务背景与证据基线

### 2.1 权威数据口径

- 委托状态、成交价格和成交数量：券商导出 CSV，以 `clOrdId` 为主键；
- 策略、评分和决策上下文：App `PaperTrade`、`DecisionSnapshot`、session 冻结快照；
- 当前实现：`app/` 现行代码；
- 本轮报告生产状态采集：2026-08-31 22:30~22:36，活跃 session 为报告中的 session 5；实施时必须重新发现当前活跃 session，不得盲写 5。

### 2.2 已证明的异常

| 事实 | 真实数据 |
|---|---:|
| 券商已成交委托 | 416（买 213、卖 203） |
| 1 个交易日闭合批次 | 189/203，93.1% |
| 超过 `max_positions=10` 的日快照 | 12/21 |
| 08-07 跨 tick 买入 | 09:35 成交 7 笔，09:36 再成交 5 笔，最终 12 只 |
| tail 触发 | 6 个交易日 20 次，13 次最终 OPEN，关联订单 0 |
| 08-13 后 impact 买入资金占比 | 75.83% |
| 正式归因 | ¥10,045.81 全部 `unattributed` |
| 常见 score 审计缺口 | `abr_rule_0_1` 等被归为 `unknown`，混合路径仍显示 `score_method_mixed=false` |

### 2.3 当前代码故障链

1. daily 和 intraday 的 `active_positions` 只统计 `local_positions`。
2. `open_buy_trade_map` 只防止同 symbol 重复，不让其它 symbol 的在途订单占槽。
3. 下一 tick 在成交同步前再次看到空槽，继续发出不同 symbol 的 OPEN。
4. `aggregate_signals()` 已支持 `mutex_groups`，但 `strategy_runtime.evaluate_symbol_strategies()` 没有传入。
5. `StrategyGroupMember.mutex_group` 已存在于模型和一份管理快照中，但 DTO、成员写接口、运行冻结快照和物化成员链不完整。
6. 决策快照在派单前落库；后续多个 `continue`/`break` 分支只打日志，不更新快照结果。
7. `PaperTradeAttribution._compute_buy_weights()` 按 `status == "ok"` 过滤，但策略快照实际使用 `triggered`。
8. 卖出归因取“最近一笔历史买单”，不是按实际卖出数量消费 FIFO 剩余 lot。
9. `detect_time_stop_exits()` 直接计算自然日差。

---

## 3. 冻结的业务语义

### 3.1 持仓槽位

```text
occupied_symbols =
    broker/本地已持仓且 quantity > 0 的 symbol
    ∪ 未终结买单 symbol
    ∪ submission_unknown / bridge_error 等提交状态不确定买单 symbol
```

硬约束：

- `len(occupied_symbols) <= max_positions`；
- OPEN 新 symbol 消耗一个槽位；
- ADD 已持仓 symbol 不增加槽位，但必须阻止同 symbol 的在途/不确定买单重复提交；
- `rejected`、`price_rejected`、`cancelled`、`expired` 且无成交量的订单不占槽；
- broker 持仓查询失败与“成功但空持仓”必须区分；查询失败时禁止新 OPEN/ADD，不能把失败解释为空仓；
- 每笔 OPEN 前在数据库事务内锁定 `PaperTradingSession` 行，重新读取持仓和占槽订单，锁保持到本地 `PaperTrade` 落库；不能只在 tick 开始计算一次。
- 行锁内重载不得丢弃 strict 刷新得到的 broker 占槽买单快照；occupied 必须包含 `strict_broker_buy_symbols ∪ 最新本地 slots ∪ 持仓 ∪ batch_reserved`。
- `entry_slot` 是状态 gauge：无 OPEN/ADD 的 tick/日终仍须 **strict** 读取持仓与占槽买单。任一查询失败必须覆盖写入 `query_ok=false`、`failed_stage`、`failed_at`，并把 `occupied`/`positions`/`open_or_uncertain_buy_symbols` 置为 null；禁止写成空集合，也禁止沿用上一拍健康值。

### 3.2 独立信号族

本轮复用已有 `StrategyGroupMember.mutex_group`，不新增第二个 `signal_family` 字段。

以下三个策略统一配置为 `mutex_group="abr_tick"`：

- `impact_sweep_recovery`
- `liquidity_crash_recovery`
- `intraday_execution_follow`

聚合规则：

- 同一 mutex group 只保留加权贡献 `score × weight` 最高的一个 triggered 策略；
- 无 mutex group 的策略各自视为一个独立族；
- `min_triggered_hunts_for_open/add` 配置键为兼容现状保留，但判断对象改为**独立族数**；
- 原 `triggered_hunt_count` 保留原始触发策略数口径，新增 `independent_triggered_hunt_count`，禁止静默改旧字段含义；
- 同时持久化原始触发代码、独立族、各族入选策略和被互斥淘汰策略。

### 3.3 评分审计

以下方法固定归类为 `rule_based`：

- `abr_rule_0_1`
- `abr_follow_rule_0_1`
- `abr_amp_rule_0_1`

新增审计字段：

```text
score_method_unknown_codes
score_method_unknown_count
score_method_audit_ok
```

规则：

- 任一 triggered hunt 为 unknown 时 `score_method_audit_ok=false`；
- `score_method_mixed` 继续表示多个已知 class 混合；
- unknown 不得再被静默忽略，必须进入决策快照和运行计数；
- 本轮只修审计分类，不改变任何策略分数公式。

### 3.4 派单结果

每个最终为 OPEN/ADD 的决策必须以以下一种结果收口：

```text
ordered
submission_unknown
order_rejected
already_position
capacity_blocked
position_sync_failed
cooldown
open_order_exists
window_blocked
load_guard_blocked
price_invalid
cash_blocked
position_limit_blocked
order_service_no_result
order_gate_blocked
time_stop_exit
idempotent_replay
```

`idempotent_replay`：幂等键命中已有买单。不得计 `ordered`、不得扣本批现金、不得再向 broker 下单；必须 blocked 收口。不得复用 `open_order_exists`（已成交买单不是在途单）。

禁止 tick 结束后仍为 `pending_dispatch`。

`DecisionSnapshot.extra.dispatch` 固定包含：

```text
version
outcome
action
decision_time
resolved_at
occupied_before
occupied_after
occupied_symbols
max_positions
open_or_uncertain_buy_symbols
trade_id
order_status
price
quantity
reason_detail
```

不适用字段可为 null，但 key 不能因分支不同而任意漂移。

EXIT/REDUCE 使用同一套 `dispatch` 字段。除上列 OPEN/ADD 结果外，退出侧还可以是 `no_sellable_qty`（查询成功但确认卖不出，具体原因写在 `reason_detail`）和 `uncertain_sell_blocked`（当日已有提交不确定的卖单，禁止再卖）。broker 持仓查询失败必须是 `position_sync_failed`，`reason_detail=broker_query_failed`，不得写成 `no_sellable_qty`。

### 3.5 Entry thesis 与持有期

OPEN/ADD 时在 `DecisionSnapshot.extra.entry_thesis` 和 `PaperTrade.extra.entry_thesis` 同步冻结：

```text
version
primary_trigger
raw_trigger_codes
independent_signal_families
selected_trigger_by_family
weighted_contributions
strategy_horizons
holding_day_unit = "trading_day"
effective_horizon_days
effective_horizon_source = "primary_trigger"
```

- `effective_horizon_days` 仍按 primary trigger 的 `StrategyMeta.time_stop_days`，缺失时回退冻结组级 `action_policy.time_stop_days`；
- 不采用最大 horizon 或加权 horizon；
- 交易日持有天数统计区间为 `(buy_date, trade_date]`，周五买入、周一检查等于 1；
- 交易日历必须 `available` 且 `coverage_complete=true`；否则本轮 time stop fail-closed：不生成退出，并持久化 `calendar_unavailable/coverage_incomplete`，禁止回退自然日或仅跳周末。

### 3.6 策略归因

归因必须区分三种维度：

1. `strategy_contribution`：独立族入选策略按 `score × weight` 归一；
2. `signal_family`：按 mutex group 聚合；无 mutex 的策略以自身 code 作为 family；
3. `entry_route`：按 entry thesis 的 primary trigger 归属。

规则：

- buy 只消费 `status="triggered"` 的入选独立策略；
- 每个可归因 buy 的 contribution 权重和必须为 1；
- sell 按实际成交数量消费 FIFO buy lots，再按消费数量混合各 lot 的贡献权重；
- 不允许用“最近一笔 buy”冒充 FIFO；
- `unattributed` 仅允许出现在确实没有可匹配决策/触发信号的记录，并持久化原因；
- 每个有 PnL 的 sell，归因后的 gross/net share 合计必须与该 sell 的 gross/net PnL 对齐。

### 3.7 弱信号退出与评估完整性（2026-10-19 裁决）

`norm_score` 只有在「本次全部 hunt 策略都真实产出评估结果」时才可参与退出阈值比较。

- 「未评估」必须显式区分于「已评估但未触发」。三种来源：策略被降载剖除（`_drop_strategies_for_disabled_lanes`）、策略评估抛异常（`evaluate_symbol_strategies` 的 `except: continue`）、策略主动返回 `MISSING_DATA`；
- `triggered_relative` 权重模式下无触发时 `total_weight=0`，`norm_score=0.0` 是占位值而非评估结果，不得作为退出依据；
- 只要存在任一未评估 hunt 策略且当前有持仓，无触发分支必须降级为 `HOLD`，并在 `reason_summary` 与 `detail.unevaluated_hunt_codes` 中列出未评估策略代码；
- 该约束只作用于无触发分支（`signal_aggregator.py` 的 `not triggered_hunts or total_weight <= 0`），不改变「有触发但分数低于阈值」的退出判定，也不改变 `REDUCE` 的其余分支；
- `aggregate_signals` 新增入参 `unevaluated_hunt_codes`，由 `evaluate_symbol_strategies` 依据 `expected_strategy_codes`（本应参与评估的策略全集）与实际 `hunt_results` 的差集计算，仅取 `StrategyCategory.HUNT`；
- 调用方必须传入未过滤的策略全集：盘中链路在 `_drop_strategies_for_disabled_lanes` 剖除前捕获，日级链路传组配置全集；
- time-stop 退出路径与本约束无关，不受影响。

**未决**：弱信号退出不参考入场 `effective_horizon_days`（§3.5），与 time-stop 的持有期口径存在冲突。本轮不处理，单独评估。

**2026-10-20 复评建议（当日已裁决维持，10-26补充方法限制）**：

- 事实：弱信号退出（`aggregate_signals` 阈值分支 `norm_score <= exit_threshold → EXIT`）完全不读 `effective_horizon_days`；反例 600721/600354/002430（horizon=5 天，持有 1 日被弱信号卖出）。
- 但 §3.8/R7 证据显示：该分支在 10-19 的 220 条 exit 中**全部来自「无触发占位 0.0」子分支**，而非「有触发但低分」；且扫描 27 个历史目录、共 4,881 条 exit/reduce，`raw_triggered_hunt_count > 0` **恒为 0**——即「有触发但低分」的真实弱信号路径历史从未触发。
- 建议 **维持现状**：两条路径语义互补而非冲突。time-stop 是 thesis 的**最长持有上限**（到期必走）；弱信号退出是催化剂熄灭时的**提前止损**（不等 horizon）。`effective_horizon_days` 只约束「最晚」，不约束「最早」。若硬性统一，会把止损拖成「拿到底」，与控回撤目的相悖。
- 若用户仍要统一，建议口径：弱信号退出在**无触发占位**子分支上也尊重 horizon 下限（`holding_trading_days < effective_horizon_days` 时降级 HOLD）；`effective_horizon_days` 缺失时回退冻结组级 `action_policy.time_stop_days`（与 §3.5 同规则，避免出现「无 horizon → 立即弱信号退出」）。
- 风险提示：600721 这类「持有 1 日被弱信号卖出」在修复前会被「`unevaluated_hunt_codes` 非空」进一步放大（§3.8 P2）；P2 修复后需在同口径下重看该口径冲突的真实生效面。

**2026-10-20 量化补充（只读冻结证据 + 真实日线反事实）**：

- 退出路径构成（**按 trade id 去重后** 657 笔卖出成交，全量委托 1,253 笔）：`intraday_exit_signal` 356（**54.2%**）、`intraday_time_stop` 276（42.0%）、`time_stop` 23（3.5%）、`exit_signal` 2（0.3%）。即弱信号退出**不是罕见路径，而是退出主路径**（R7 的“0 条”只指“有触发但低分”子分支，不等于弱信号退出整体未用）。
- 391 个 CLOSED lot 按退出路径：`intraday_time_stop` 272（net -9,547.51）、`intraday_exit_signal` 119（net -6,519.63）。
- 弱信号退出 lot 的持有期：**119 笔中有 93 笔持有 ≤1 自然日**；按入场 `entry_primary` 对应 horizon 判定，**111/119 笔早于入场 horizon 退出**（其中 dragon_tiger horizon=5 占 **65 笔**、净额 -6,868.34）。
- **反事实（用真实 `daily_bars` hfq 收盘，按 `entry_notional` 缩放，不涉盘中路径）**：若这 111 笔改为持有到入场 horizon，反事实净额增量 **-19,624.64 元**（**更差**），其中 dragon_tiger **-17,406.34**；持有到期更优 40 笔 / **更差 71 笔**。
- **10-26订正**：上述是固定未来日线价格proxy，不是完整交易反事实。撤销“已证明有效控回撤/持有到期必亏更多”的表述。用户已作出的维持现状裁决继续有效，但政策授权与收益证据必须分开。
- 方法局限：用日线收盘、假定持有到期，忽略途中退出、组合重入、资金约束和费用，属于 `OBSERVATIONAL_ONLY`；不能因为样本量或差额较大就突破这些限制。本阶段不据此改变阈值或持有政策。
- **方法注**：`raw/*/trades.json` 是**会话级累计快照**（非按日切片），统计前必须按 trade id 去重；本节的 657 笔即去重后的口径（不去重会把 1,253 笔累计重复计成 13,477 笔）。

### 3.8 降载与数据可用性（2026-10-19 排查结论）

§3.7 落地后用 10-19 真实决策快照重放 220 条 exit/reduce，**全部由 `exit` 降为 `hold`**。原因是 220 条中**每一条**都至少有一个 hunt 策略被降载剖除（分布：1 个被剖除 + 1 个 MISSING_DATA 共 119 条，1+4 共 14 条，1+5 共 20 条，4+2 共 8 条，10+0 共 59 条）。即降载常态发生时，弱信号退出路径整体失效——这是 §3.7 的预期语义，不是实现缺陷。

用户 2026-10-19 裁决：接受现状（降载时信息不足则不动作），并把下面两个独立问题登记为待办，不作为本次阻塞项。

**P1 · 降载根因：tick 耗时超出候选预算可完成量 → `partial_evaluation` → breaker 反复 open。**

> 2026-10-20 修订：本节早前版本把触发条件写成「单 tick 稳超 deadline」，并给出「deadline 约 45s」与
> 「分钟线 26.2s/tick 摊薄后 ~0.26s/tick」。三处均与代码/日志不符，已按 2026-10-20 实测更正。

**触发条件（代码事实，`app/services/intraday_load_guard.py:290-295`）**

- `should_fail = deadline_ratio > 1.20` **或** `cycle_lag_seconds > interval` **或** `partial_evaluation` **或** `provider_timeout`；
  连续 `fail_max=3`（`config.py:237`）次 → `record_failure` → breaker open。
- `deadline_ratio = cycle_duration / interval`（`paper_trading_intraday.py:2561`），`interval=60s`（`config.py:224`），
  阈值 `load_overrun_ratio=1.20`（`config.py:232`）→ **deadline = 72s，不是 45s**。
- `_reason_from_metrics`（`:489-505`）按 `provider_timeout > partial_evaluation > lag > deadline_ratio > ewma` 取首个命中，
  故日志里的 reason 直接暴露真正的触发项。

**2026-10-20 实测（生产日志 + 运行态 manifest，非外推）**

- 熔断日志 reason 全部是 `deadline_reserved_for_orders`，而 `deadline_ratio` 只有 0.880~0.918：
  `paper intraday load breaker open: session=5 reason=deadline_reserved_for_orders duration=52.791 deadline_ratio=0.880`
  → 触发项是 **`partial_evaluation`**（候选循环被剩余时间截断），不是 overrun 阈值。
- session 5 最近一个完成 tick 的 manifest（2026-10-20T06:01:06Z = 14:01 CST）：
  `candidate_count_before_budget=1320`、`candidate_budget=100`、`candidate_count_after_budget=100`、
  `cycle_duration_seconds=55.108`、`deadline_ratio=0.918`、`ewma_duration_seconds=50.467`、
  `per_symbol_eval_ms=697.57`、`partial_evaluation=true`（reason `deadline_reserved_for_orders`）。
- 代价：breaker open 时 `protective_exit_only` 只评估持仓（日志 `candidates=8`）；half-open 探测时
  `removed_strategies=[13 个]`、`disabled_lanes=[8 条]`（`minute_bars`/`events`/`northbound`/`dragon_tiger`/`sector_data`/`tick_data`/…）
  → X3 的 `unevaluated_hunt_codes` 恒非空 → 弱信号退出整体失效。
- 10-20 日志显示熔断在 closed → open → half_open 之间震荡（约 03:00 / 03:13 / 03:28 UTC 各一轮），不是单次事件。

**新发现的结构性问题：自适应预算无法收敛**

- `min_candidate_budget=100`（`config.py:234`）是硬下限：`_estimated_candidate_budget()`（`:457-470`）按
  `target_ratio=0.70` 算出 `42s / 0.698s ≈ 60` 只，但 `_clamp_budget`（`:472-480`）会抬回 100；
  `_update_candidate_budget(failed=True)`（`:560-570`）折半 100→50，同样被抬回 100。
- `_restore_ewma_from_manifest`（`:507-547`）在上一 tick `partial_evaluation=true` 时**丢弃** per-symbol EWMA 与
  `next_candidate_budget`，即恰在故障态下丢掉自适应依据，退回下限 100。
- 半开探测预算 `half_open_candidate_budget=200`（`config.py:235`）**大于**闭合态预算，探测必然再次 partial → 无法恢复闭合。
- 结论：当前 per-symbol 成本（0.698s）下 100 只候选需 ~70s，而可用窗口仅 `60 - 10.698 ≈ 49.3s`，
  **无论分钟线缓存是否生效，`partial_evaluation` 都会持续发生**。

**分钟线成本复测（与 10-19 差异巨大）**

- 10-19 容器实测：`minute_bars(freq=5)` **0.131s/只**（200 只 = 26.2s/tick）；
- 10-20 盘中用同一探针复测（`replay/r1-tick-decompose.py`，12 只样本、未调 `prefetch_snapshots`）：
  `snapshot 0.2677s/只`、`daily_bars 0.0714s/只`、`minute_bars 0.0438s/只`，单只合计 0.3829s；
- 即 10-20 分钟线只占 **0.0438s/只 ≈ 4.4s/tick（100 只）**，不是 tick 耗时主项；生产 manifest 的 0.698s/只 与
  上述 0.3829s/只 之间还有 ~0.32s/只 + 每 tick 固定开销未解释（原先只有 tick 总耗时，无任何分解埋点）；
- 因此原「26.2s/tick → ~0」的预期**不成立**：该数字依赖 10-19 的分钟线成本，10-20 不可复现。

**已实现（2026-10-20，本地提交，未部署）**

1. **minute_bars 5 分钟 bucket 缓存**（`realtime_market.get_minute_bars`；全仓唯一调用点是盘中候选循环）：
   - key = `(symbol, trade_date, freq)` + `bucket = epoch // 300`；bucket 翻转整体失效；只缓存成功结果（失败下一 tick 重试）；命中返回帧副本；
   - 现有 `_patch_minute_bars` 每 tick 用快照重写最后一根 close/high/low，价格类因子不漂移；
   - 语义漂移仅限**进行中 bar 的 volume**：`tail_volume_ratio`（时间 mask >=14:30，tail 与 total 含同一根 stale bar → 比值约抵消）
     与 `vwap`（全序列求和，单根偏权 ~1/96）均无可感知漂移；`momentum`/`order_flow` 消费 daily_bars，不涉分钟线；
     （2026-10-21 补：原判断基于「比值约抵消 / 单根偏权小」的推演，但实测同一根 bar 内 65 秒量增 94000 股，
     已改为用实时快照回填进行中 bar 的 volume/amount，不再依赖该推演。）
   - 验证（`replay/r1-cache-verify.py`，计数桩替换网络边界）：同 bucket 5 次调用真实拉取 1 次（hits=4）；bucket 翻转重拉；
     `MISSING_DATA` 不缓存（3 次调用 3 次重试）；命中返回副本（改写不污染缓存）；200 只 × 5 tick 真实拉取 1000 → 200 次
     = 26.20s → **5.24s/tick**（按 10-19 的 0.131s/只口径）。
     **此验证作废（2026-10-21）**：它 5 个 tick 复用同一个 provider 实例，而生产每 tick 新建 `PaperTradingService`，
     缓存挂在实例上 → 每 tick 归零，生产命中率恒为 0。见下方「2026-10-21 修正」。
2. **运行态回显**（review 规则第十条），manifest 新增：
   - `minute_bars_cache`：`calls/hits/misses/stores/bucket/bucket_seconds/cache_size`；
     2026-10-21 追加 `scope`/`provider_instances`/`stats_since`（见下方修正）；
   - `intraday_perf`：`step1.resolve`~`step9.finalize` 分阶段耗时 + `loop.snapshot/daily_bars/minute_bars/events/evaluate`
     的 count/seconds/avg_ms/outcomes（复用 `daily_perf_probe`，线程本地、无 probe 时全 no-op）；
   目的是把 R1 的「tick 耗时分解」从容器探针外推改为**按运行态回显判读**。

**待裁决 / 下一步**

- 部署：2026-10-20 盘中仅本地提交，未部署（盘中禁止部署）。
- 分钟线缓存单独**不足以**消除 `partial_evaluation`：按 10-19 口径 0.698 → 0.593s/只（100 只 59.3s）、
  按 10-20 口径 0.698 → 0.659s/只（100 只 65.9s），两者都仍 > 可用 49.3s。
- 因此 R1 收敛需在三条里取一（均改变业务口径，需用户裁决）：
  1. 下调 `min_candidate_budget`（100 → ~60，让 `_estimated_candidate_budget` 的估算真正生效）；
  2. 提高 `paper_trading_intraday_interval_seconds`（60 → 90）；
  3. 继续压 per-symbol 成本（先部署 `intraday_perf`，按回显定位那 0.32s/只 与每 tick 固定开销的真实归属）。
- 半开探测预算 200 > 闭合态预算属实现缺陷（探测必然失败、熔断无法恢复），是否一并修需裁决。

**用户裁决（2026-10-20 16:2x，部署后）**：

- **R1 取路径 3**：不改 `min_candidate_budget`、不改 `interval`；先以已部署的
  `minute_bars_cache` / `intraday_perf` 运行态回显为数据源，按真实分阶段数据定位
  per-symbol 0.698s 与探针 0.383s 之间约 0.32s/只 + 每 tick 固定开销的真实归属，
  再针对性压成本；每步以回显数字（hits/misses、step 耗时）验收，不以外推。
  半开探测预算 200 > 闭合 100 的缺陷与 `_restore_ewma_from_manifest` 丢弃自适应依据
  两项**登记为后续修复项**，随路径 3 的实测数据一并裁决改法，不在本轮盲改。
- 部署记录：镜像 `q-hunter:20261020-155559-4b8c4fb`（commit `4b8c4fb`），2026-10-20
  16:1x 完成（盘后）；`/health` ok，容器内已加载 bucket 缓存模块与 perf 探针。

**2026-10-21 修正：bucket 缓存在生产路径上实测零命中（已修复，待部署）**

现场证据（盘中巡检，session 5，`input_manifest.minute_bars_cache`）：

| 周期完成时间 | bucket | calls | hits | misses | stores | cache_size |
| --- | --- | --- | --- | --- | --- | --- |
| 11:23:43 | 5975176 | 150 | 0 | 150 | 150 | 150 |
| 11:24:58 | 5975176 | 168 | 0 | 168 | 168 | 168 |
| 11:29:46 | 5975177 | 150 | 0 | 150 | 150 | 150 |

同一 bucket 相邻两个 tick 的 `calls` 不累加、`cache_size` 恒等于 `calls`、`hits` 恒为 0。
排除进程重启：容器 Up 17h，load guard 的 `ewma_duration_seconds` 连续演化 47.9 → 43.2。

根因：`paper_trading_scheduler._execute_one_session_intraday`（`:597`）每个 tick 新建
`PaperTradingService(db)`；`paper_trading_service._get_realtime_market_provider()`（`:124`）
是实例级懒加载；缓存与计数器都在 `RealtimeMarketDataProvider` 实例上
（`realtime_market.py:213-221`）→ 每 tick 归零。`r1-cache-verify.py` 在单实例上复用
5 个 tick，正好绕开了生产调用路径，属规则第十二条描述的假通过。

**已实现修正（2026-10-21，本地，未部署）**

1. **缓存提升为进程级**：新增 `_MinuteBarsBucketCache` + `get_shared_minute_bars_cache()`，
   键仍为 `(symbol, trade_date, freq)` + bucket，所有 provider 实例共享同一份帧与计数；
   语义不变（bucket 翻转整体失效、失败不缓存、命中返回帧副本）。
2. **回显新增 `scope`/`provider_instances`/`stats_since`**：`provider_instances` 是绕过缓存的
   provider 实例创建次数。判别口径：`provider_instances>1` 且 `hits>0` 才证明缓存生命周期
   长于实例；单实例复用下的高命中不再作为验收依据。
3. **进行中 bar 补量**：`paper_trading_intraday._patch_in_progress_bar_volume` 用实时快照当日
   累计量减已完成 bar 之和，回填最后一根 bar 的 `volume`/`amount`。实测依据：GM 分钟线按
   bar 起始时间打标，最后一根为进行中 bar，同一根 bar 内 65 秒 volume 254400 → 348400
   （+94000 股）；快照与分钟线同为股/元，600227 累计量 53364710 vs 53306910 同量级。
   快照累计量小于已完成 bar 之和（口径不一致）时不动，保持缓存原值。

复现证据（`replay/r1-cache-verify.py`，每 tick 新建 provider，与生产一致）：150 只 × 5 tick，
`provider_instances=21`、`calls=750`、`hits=600`、`misses=150`，真实拉取 750 → 150 次，
单 tick 成本 15.42s → 3.08s。

**2026-10-22 盘后确认：上述修正仍未部署。** 运行镜像 `q-hunter:20261020-181538-9d47d8a`（started 2026-10-20T10:23:44Z）。最后一 tick 的 `minute_bars_cache` 仍是旧形态（无 `scope`/`provider_instances`/`stats_since`），`calls=150,hits=0,cache_size=150`。观察窗口到此结束，P0 保持开放，不在本轮部署。同日分解见 `postmarket-verification-20261022.md`：最后一 tick 32.1s / 150 只，`loop.minute_bars` 11.15s、`loop.snapshot` 8.40s、`loop.evaluate` 3.60s；`partial_evaluation=false`，不能把耗时下降归因于尚未生效的缓存。

**P2 · 盘中事件数据为空（2026-10-19 已修复，待部署）。**

- 10-19 全量决策中 `announcement_event` 返回 `MISSING_DATA` 共 19,517 条，reason 全部为「event_score 不可用：无事件评分数据，事件 provider 返回空或 T3 骨架占位」；
- 盘中链路 `allow_cold_fetch=False`（`paper_trading_intraday.py:1623`），依赖 `state.events_by_symbol` 预热，而 `state.day_events` 来自 events lane 拉取结果（`_fetch_events`）；
- 与降载无关：即使 events lane 未被禁用，数据仍为空。

**根因（2026-10-19 盘后确认）**：`compute_event_score`/`compute_risk_flag` 对空 `event_scores` 一律返回 `missing`，无法区分「事件源失败」与「该标的当日无公告」。实测 10-19 exit/reduce 220 条中，`hunt_missing_data` 恰为 `{announcement_event}` 的达 **119 条**，使 §3.7 的 `unevaluated_hunt_codes` 几乎恒非空 → 弱信号退出被大面积误抑制。

**修复（2026-10-19，commit `c3ab0e5`）**：新增 `FactorContext.event_source_loaded`（默认 False=fail-closed）；盘中按标的级四项全满足才置位（①公告源加载成功；②该标的在本次拉取覆盖集合 `events_lane_target_symbols` 内；③标的级视图构建成功；④不存在「有事件但无评分」缺口）；日级以 `market_events_ok` 同口径接入。三层验证：因子层 `missing→0.0`、策略层 `missing_data→not_triggered`、聚合层 `unevaluated_hunt_codes` 由 `['announcement_event']` 变空、verdict 由 `hold` 恢复 `exit`。全量测试 685 passed。

P1 为设计完成、待非交易时段实现；P2 为已修复、待部署。

### 3.9 基础数据与核查口径里程碑（2026-10-26，已授权实施）

**部署前基线读回（23:11 CST）**：当时现网为 `q-hunter:20261026-175152-3481c88`，镜像 `sha256:1d56122a93fef9307ca7b0d32f7dbc878b7b1d47297baf00608d04d027bc902b`，2026-10-26 18:17:54 CST启动；与本地里程碑分开，不把先前用户部署误记为本轮执行。

**范围与裁决**：本阶段修复已复现的输入错误与核查错误，不调整策略阈值、持有期、负载预算或交易开关；不采购/切换数据源，不迁移数据库，未获授权时不自动部署。初始授权覆盖代码、文档、Skill及本地验证；用户随后明确授权“部署并验收”，现网状态见M6。§3.9 对此前相冲突的核查结论具有优先级。

1. **行情字段与复权**：行情有最新价不代表日线拼接输入完整。保持源优先级，只补缺失/无效字段；优先消费已预取新浪/腾讯缓存，批量补源按必要字段判断。不再在缺昨收时默认复权系数 1 后混拼 raw 与 hfq；无法恢复转换依据时明确记录该输入不可用，不影响独立的持仓保护/订单对账。不按数值大小猜换手率单位，按已核验的数据源契约转换。
2. **批准政策不变**：10-20 用户 R3 裁决维持弱信号退出；全量已评估且无触发可按原政策 EXIT，未评估且无触发 HOLD。horizon 是期限退出依据，不是最低持有期。撤销 O2“期限未到即 P0”及由此推导的回归定性；保留真实成交亏损和异常输入事实，不将输入修正直接声称为收益改善。
3. **审计与统计**：字段不存在/空集合/非空集合分开；A11必须逐文件重算原始证据哈希，不能仅检查哈希字段存在；聚合结果与派单后最终动作分开，结合 `dispatch.original_final_action` 和真实卖单判读。决策行、唯一周期、唯一机会分别计数；策略未评估与调度 partial 不混用。缓存不再套用固定 20%/30% miss 阈值。预取分开报告调用、数据有效性、预算和负载，全部失败不得 PASS；通道禁用不能屏蔽 partial/降载。
4. **版本追踪**：自动区分配置指纹、交易行为源码、数据处理源码和部署版本；实际代码变化进入新样本代际，单纯部署/UI变化不伪装为策略变化。旧数据不回填猜测版本；旧 generation 相同不证明行为同质，检查与收益索引单列未知，不重置历史已核验费用层。
5. **源失败分类**：保留东财异常类型/原因/是否真正发出请求；协调器区分调用尝试、真实 HTTP 请求、有效结果、负缓存与源熔断跳过，保持现有取数预算和交易政策。新回显写入 manifest，巡检兼容旧快照但不把缺字段当零或健康。
6. **文档收口**：更新两个 Skill、现有方案、10-22/10-26 报告及直接相关过时说明；保留原事实与修订记录，不改写冻结原始证据。近似持有到期比较只作为观察，不再宣称完整反事实证明控回撤。

**验收与阶段状态（自然盘中周期已验收，基础数据里程碑完成）**：
- [x] M1 行情补全/复权与单位修正；验证预取→持仓/非持仓双路径→因子计算。补源仍缺必要报价时不伪造OHLC；独立time-stop信号不被阻断。
- [x] M2 结构化失败与四维判读；验证全失败、禁用+partial、正缓存、空候选、旧字段未知。真实客户端→门面→协调器熔断为provider尝试1/HTTP0，后续source_cooldown按实际剩余冷却。
- [x] M3 配置/行为源码/数据源码/部署分开冻结，检查及v5索引已消费；验证源码真实变更、部署标识变化、重启及实际ORM持久状态读回。旧样本不反填版本。
- [x] M4 各聚合分支审计一致，按实体统计；两个Skill、10-22/26报告、复评清单、九月终审和本方案已订正。原批准弱信号退出与阈值不变。
- [x] M5 全套本地回归及独立进程验收通过；应用代码以标签 `milestone/foundation-data-audit-20261026` 封存并已部署；部署记录及本地核查补修以 `milestone/foundation-data-audit-20261026-r1` 封存，均未推送。后者未改应用源码，无需再次重启服务。
- [x] M6a 生产部署与即时验收：用户授权后执行原部署流程，2026-10-26 23:38:32 CST新镜像 `q-hunter:20261026-231509-1719dcd` 启动，镜像 `sha256:5e5e99e0ca3b928da0aa9ca4452cefc4f1c489a13e2dd5db1e9f82e7823a15d4`；构建/健康检查退出0。源码指纹与本地验收一致、build dirty=false，回滚3481c88镜像仍在；.env前后哈希一致，无DB结构改动。真实行情双路径gap均−2.1915%，15,656条订单经济字段指纹及410条持仓记录完全不变，真实账户资金状态不变，HTTP健康、调度运行、盘中常开；未调用交易执行入口。启动日志无ERROR/Traceback。
- [x] M6b 自然盘中周期：2026-10-27 09:30–09:45由生产调度自然运行，未人工触发。持久读回2006条决策全部为schema v2、`gen-0002-eb189710534a6609`、部署1719dcd；2006条价格衔接`ok`、必要字段空缺为0，昨收来源1994条新浪/12条腾讯。09:44周期prefetch调用1次、100个目标全部有效缓存命中、HTTP尝试0、预算内、评估完整；分钟线跨实例命中1267次。完整巡检`healthy`，无must_handle。新增订单15657–15673全部有真实触发：7笔`intraday_time_stop`、1笔`intraday_exit_signal`（002354，未评估集合空、评估完整）、9笔正常买入。7笔期限卖出的聚合原动作是HOLD/ADD且评估不完整，证明未评估弱信号保护生效，不是误卖。未调参；本项不证明收益改善。
- [x] M6c 巡检残留误报：真实部署验收发现旧 `last_errors` 文本仍进入阻塞汇总，已补修为带原周期时点的观察证据，完整现场巡检从blocked纠正为attention、must_handle=[]；不是通过屏蔽实际故障变绿。保留当前HTTP不可用/调度异常的独立判读，并显式保留旧周期tick无有效数据和缓存直接证据不足。结构化裁决与文案同源且写入最终JSON；补充实际远端汇总路径回归，全部750项通过。仅改本地Skill脚本与测试，不需再次部署；补修及部署收口单列r1标签。

**验证证据**（本地证据目录沿用Git忽略规则，不混入源码提交）：`docs/harness/postmarket-evidence/replay/foundation-20261026/`，包含 `milestone-evidence.json`、真实HTTP盘后检查输出及原始行情采样。

| 验证 | 读回结果 |
|---|---|
| 全套现有测试及原文件内新增回归 | 原代码里程碑749项；部署验收补修后 **750 passed**，30条既有SQLite适配器弃用警告；未新增测试文件 |
| 静态检查 | Ruff相对HEAD基线新增0（原74、现72项）；`git diff --check`和`bash -n deploy_remote.sh`通过。AFT诊断配置关闭，未将其当作无错误依据 |
| 真实输入/独立进程 | 原始002792行情与日线完整回放，持仓/非持仓gap均−2.1915037%；writer PID26799提交真实ORM到隔离SQLite，reader PID26811读回相同结果和版本；重新初始化不切代，实际源码变化从gen-0001切gen-0002 |
| 源码指纹 | behavior=`8418dfedf5640d6713842072cfd4c6966aef3681c6713819cd2e4c9eca298967`；data=`1ed551e9d0c6c956e3e52d8b69a3db12bde588ec7eea4b30a7c4dd806dbbb75b` |
| 新巡检读取真实服务 | 新镜像HTTP实际可用；上一完成周期旧预取全失败仍为unavailable、缺HTTP回显保留null。历史last_errors不再误判当前阻塞；attention并不代表数据已恢复。夜间旧manifest未更新不是新源码未部署 |
| 新盘后脚本+真实HTTP+完整冻结证据 | 部署前、部署后均 **PASS26/FAIL0/WARN3**；警告为原risk enforcement未验证、旧session实现版本未知、旧actionable实现版本未知，均未伪装关闭。CLI路径字符串实际触发的问题已修正并加入完整main入口回归 |
| A11与v5收益守恒 | 逐文件重算90份原始证据哈希一致；逐lot核对432条身份、数量、费用、价格收益等字段不变；eligible=209、net=−16781.44、费用恢复58/生产151不变。旧源码未知的209条仍保留经济样本，不再冒称实现同质 |
| 周期统计订正 | 10-26完整数据28238行；盘中26916行、179唯一时点，其中178含未评估、175含未知审计。169/199为前次答复转述错误，已撤销；不等于调度partial比例 |
| 10-27自然周期 | 2006条持久决策全部新版本且价格衔接成功；跨实例缓存1267次；巡检healthy。订单15657–15673分类为7笔期限退出、1笔批准弱信号退出、9笔买入；603232在首次采集后已成交。未评估HOLD被期限退出改写，保护分支按预期工作 |

验收以实际数值、实体、CLI完整操作序列及持久状态为准，不以helper测试或哈希字段存在替代；源码修复不证明盈利改善。任何失败保持未完成，已修正项不因无关待办再变为P0。

#### 3.9.1 2026-11-13 数据质量修复（已授权编码，worker完成后部署）

**实证**：000635英力特自当日开市停牌；新浪/腾讯OHLC为0，合并后正确拒绝拼接，179条提示属于同一标的重复周期。11-11决策使用11-10龙虎榜，16:23缓存27行/25只；11-13同AkShare报表`RPT_DAILYBILLBOARD_DETAILSNEW`回查58行/51只有效样本，漏16只沪市主板。11-11榜单16:27缓存43行/38只，回查85行/75只；11-12榜单21:00缓存69行/59只，与回查一致。后来的完整结果不能倒推早期采集时已经发布完整。14:28三个tick买入策略各99条评估中86条缺数；14:58各199条中121条缺数，后者预算内、无partial/降载。现有决策把不同失败统一为“tick_data未加载或不可用”，不能逐标的归因。

**本轮裁决与不变项**：修复早期榜单长缓存、告警误分级及来源审计；不调整样本门槛30、分位阈值0.85、策略/退出政策、TTL、线程、周期/日预算、新鲜度门禁或交易开关。不恢复禁用host，不改历史决策/订单/费用，不迁移DB。用户已明确授权：编码验证后确认qh盘后worker完成再部署；日级worker及其预下载仍运行时不重启服务。缓存日增量是可重入的行情预热，不是交易worker；其现有API顶层idle只表示手工预热状态，不能把昨日摘要冒充今日完成，也不把缺少今日摘要新增为无限等待门槛。若发布中断日增量，由既有调度器在重启后自动重跑；明确进行中的手工全量预热仍等待结束。保留现有部署失败自动回滚，不覆盖远端配置差异。

1. **龙虎榜刷新**：保留AkShare优先与东财兜底，统一为同一报表口径。增加显式`force_refresh`绕过内存/Redis旧值；在现有盘前候选预热线程内一次刷新T-1榜单，成功后清理该日旧lane缓存并回显结果，失败仅短重试、不阻断其他预热或交易主链。读取早期/旧格式历史榜单时自动进行一次跨日源端复核，覆盖错过盘前窗口、重启和其他消费入口；源端失败不得把旧快照伪装为已刷新。缓存保存原始行与榜单日、原始来源、报表名、采集时间及可确认的分页信息，lane/manifest/决策保留相同来源。不得用样本≥30、HTTP200或对截断榜单recall=100%证明完整。
2. **报价与分级**：保留上游原始状态，只有明确源端停牌状态才标`suspended`；零成交/零OHLC本身不足以认定停牌。所有缺字段继续拒绝拼接；manifest记录逐标的代码、缺字段、字段来源、报价时间、原始状态和交易状态。已确认停牌作为正常排除，未知缺字段仍告警；盘后按最后完成周期显示，不因离开交易窗口而隐藏。独立期限退出接线不变，不承诺停牌能成交。
3. **Tick追溯**：不改变loader返回数据/None及原评分语义。将实际请求结果、是否可用、请求时点、原始query_info、负缓存原始outcome/原因与年龄、最新成交时间及轮转信息写入真实决策审计；已提供数据、禁用、未请求和异常分别标明，不伪造HTTP成功/计数。汇总按标的×周期与分策略覆盖分别统计，两条重复观察合并，不能把预取/重复缓存访问数当缺数股票数。
4. **验证与发布**：扩展现有测试文件，不新建测试文件；对照`git archive HEAD`干净基线跑全套pytest及差异静态检查。用真实报价/榜单输入复放，独立进程写入、读回隔离持久状态与来源，确认缓存被真正替换且再次读取消费新值。部署前连续核对交易worker与预下载完成、手工预热不在运行、缓存日增量摘要的真实时点、订单/持仓与配置基线；部署后检查健康、源码指纹、配置不变及真实HTTP。盘后无法产生自然盘中周期时明确列待下交易日自然验收，不人工触发交易执行器或改写旧manifest冒充验收。

**编码/回归（11-13 16:58）**：HEAD隔离基线758项通过；修复后现有套件及扩展断言776项通过，30项既有warning；差异Ruff新增0，编译及diff检查通过。qh原始11-10缓存27行复制到私有Redis后，由真实AkShare刷新为58行/51只；重启私有Redis后另一独立进程禁止网络仍读到同一内容哈希。相同东财报表直连校验58行、1页、count=58。真实000635批量预取→合并→日线拼接拒绝链识别新浪当日03状态为停牌，OHLC仍不伪造。真实600000日线/逐笔经过完整策略评估和生产DAO写入隔离SQLite，独立进程读回相同审计哈希，正确保留收盘后stale_rejected及真实HTTP1/200行/成交时点。未写qh共享缓存、交易DB或历史决策。

**发布前任务证据**：日级worker16:02:59完成、无error；预下载16:11:02完成、无error；结算16:30:11完成并读回当日结算日。缓存日增量接口16:53仍只有11-12 23:42摘要，不能宣称11-13完成；按上述可重入口径不阻断已满足用户条件的发布。

**发布验收（11-13 17:13）**：已通过既有自动回滚流程发布 `q-hunter:20261113-170151-ec8790f`，新容器17:11:19启动。独立进程核对全部10个改动app文件哈希一致，行为/数据源码指纹与本地待发版本完全一致；真实HTTP `/health`、bridge与终端均200。远端`.env`完整哈希未变、策略组配置未变、8只持仓数量/成本与1617条交易记录的身份/方向/数量/价格未变；会话冻结manifest及旧决策输入未改。今日结算日读回仍为11-13；临时本地配置副本已删除。未新增迁移、手工结算或交易执行器调用。

**本轮本机取证**：真实输入及独立读回位于 `/tmp/qh-real-proof-20261113-gN8SLd/`（`write.json`/`read.json`、`quote.json`、`pagination.json`、`decision-write.json`/`decision-read.json`）；部署前后原始状态 `/tmp/qh-final-predeploy-20261113.json`、`/tmp/qh-final-postdeploy-20261113.json`；源码及持久状态比对 `/tmp/qh-deploy-verification-20261113.json`；发布后完整巡检 `/tmp/qh-daily-ops-postdeploy-20261113.json`。以上为临时取证路径，不含部署用的临时.env副本（已删除）。

**自然周期仍待验收**：盘前刷新回显当前为空是盘后发布的预期状态，不能当刷新成功。新巡检仍保留1条11-13 14:58旧周期的缺字段未分类告警：旧manifest只有计数，没有逐标的状态，不以新探针倒填旧事实；另有3条历史/覆盖观察，tick重复专项已合并。发布验收通过不等于全部业务告警清零。下一交易日只读核对真实T-1刷新及lane消费、报价诊断和tick决策审计，不人工造盘中周期、不改旧manifest消警。后续取证入口及待验条件已登记；未验证项保持待验。

---

#### 3.9.2 2026-11-27 公告覆盖、龙虎榜期间与盘中换手

1. 盘中在龙虎榜重排后的最终运行名单（含持仓）取公告；当日名单扩大时只对未覆盖标的批量补取、评分和合并，不恢复逐票网络冷拉。保留预算、熔断和独立指数调仓事件；失败不能抹去已覆盖结果，也不能把未知标成无公告。决策保存单票覆盖、视图与评分证据。跨轮验证新进标的及持仓，并用失败恢复和无公告作对照。
2. 龙虎榜保留同一报表全市场截面（不另加交易池或证券类别过滤），只比较单日披露，排除多日累计，重复原因不重复计入同一单日金额；区分原始报表样本与策略有效样本，保留披露原因与期间供审计，不以数值相等跨标的去重。日级、盘中、候选排序与评分消费同一标准化输入。行情预取在候选重排后一次覆盖最终名单。新浪缺换手时同批补腾讯，按其报价原始日期和百分数（第38项，按零起始下标）转换，不额外逐票请求；无当日有效值时保持缺失，不拿 T-1 填补，不改变 3% 加分规则。11-27 收盘腾讯三只实际百分数 37.10、8.00、2.33 与成交股数/流通股本相符。
3. 旧信号加仓要求盘口确认仅作反事实比较，以11-23生效的同代际全账户为窗口；不足以重建成交、持仓、现金再分配和实费时不报政策净收益。不改加仓规则、单票仓位或交易阈值；不改写历史快照，不迁移、不部署。

11-27 本地验收与现场边界：生产库中该股两种标题的风险公告都在 15:37:42 才冻结为 -0.45，未发现三笔买入前已有对应冻结分；无法从旧快照还原首轮逐票覆盖。隔离库按“已查无公告 → 新进标的查询失败 → 重取并评分 → 持仓复用”连续四轮写入并读回，后两轮分别禁止开仓、触发退出。11-26 原始龙虎榜 88 行，剔除 24 条多日记录、合并 7 条重复记录，000678 排第 4/57。

11-23 至 11-27 的回放只取消同日同股与上次成交买入的正向策略集合相同、且没有盘口跟随确认的加仓。81 笔委托全部关联决策，17 笔实际成交加仓中过滤 7 笔、涉及 6 只股票；其余委托及成交价格不变、卖量受剩余可卖库存及 T+1 限制、改量卖单费用按原实费比例估算、留存现金不另投。实际期末权益 169,322.65 元，对照情景 180,120.60 元；差额 10,797.94 元中 7,408.18 元来自 000678，600280 的贡献为 -343.79 元。这是条件对照，不是可实现收益或上线依据。

## 4. 实施任务与依赖顺序

### T1 · mutex 配置链与冻结快照接线

**改动文件**

- `app/schemas/strategy.py`
- `app/services/strategy_group_service.py`
- `app/services/strategy_runtime.py`
- `app/services/paper_trading_candidates.py`
- `app/services/paper_trading_lifecycle.py`
- `app/api/strategy_groups.py`

**实现要求**

1. 在 `StrategyGroupMemberDTO`、`MemberInput`、`MemberAddPayload`、`MemberUpdatePayload` 增加 `mutex_group`。
2. `add_member()`、`update_member()` 必须写入该字段；group detail API 必须读回。
3. `strategy_runtime.build_group_snapshot()` 的 members 写入 `mutex_group`。
4. `materialize_frozen_members()` 恢复 `mutex_group`。
5. 成员签名至少纳入 `strategy_code + params_override + mutex_group`，避免 mutex 修改后签名不变。
6. `evaluate_symbol_strategies()` 新增 `mutex_groups` 参数并原样传给 `aggregate_signals()`。
7. daily/intraday 从**冻结 members**构建映射，不得运行时读取 live group 绕过冻结语义。
8. 新增显式幂等接口：
   `POST /api/strategy-groups/{group_id}/backfill-active-session-mutex-groups`。
   - 请求必须显式提供 `session_id`；
   - 只把 live member 的 `mutex_group` 复制到同 code 的 session `group_snapshot.members`；
   - 校验 session 属于该 group，且状态为 active/paused；
   - 不刷新 weight、params、action_policy 等其它字段；
   - 返回 before/after，并在 `session.input_manifest.migrations.abr_mutex_v1` 持久化回执；
   - 不允许启动时自动调用。

**完成不变量**

```text
live group 三个 ABR member mutex_group == "abr_tick"
active session frozen members 同样读回 "abr_tick"
runtime 只使用 frozen mapping
```

---

### T2 · 独立信号族计数与 score 审计

**改动文件**

- `app/domain/strategies/signal_aggregator.py`
- `app/services/strategy_runtime.py`
- `app/services/paper_trading_daily.py`
- `app/services/paper_trading_intraday.py`

**实现要求**

1. 在 mutex 去重前保存原始 triggered 结果。
2. 同族选择排序固定为：`score × weight`、`score`、`strategy_code`，保证结果确定性。
3. OPEN/ADD 门槛使用 `independent_triggered_hunt_count`。
4. 保留 `triggered_hunt_count` 为 raw count，并新增：
   - `independent_triggered_hunt_count`
   - `triggered_signal_families`
   - `selected_trigger_by_family`
   - `mutex_suppressed_trigger_codes`
   - `weighted_contributions`
5. reason 文案明确“原始触发数”和“独立族数”，禁止继续写成含混的“两个策略共振”。
6. 补齐三个 ABR score method 分类，并输出 unknown 审计字段。
7. daily 和 intraday 必须走同一 `evaluate_symbol_strategies → aggregate_signals` 实现，禁止另写一份族计数。

**完成不变量**

```text
仅三个 ABR 同时触发：raw=3，independent=1
min_triggered_hunts_for_open=2 时：不能仅凭 ABR 同族得到 OPEN
ABR + 一个非 ABR 独立族：independent=2，可按原阈值继续裁决
三个 ABR score_method class 均为 rule_based
```

---

### T3 · OPEN/ADD 槽位硬约束与跨周期原子化

**改动文件**

- `app/services/paper_trading_reconciler.py`
- `app/services/paper_trading_daily.py`
- `app/services/paper_trading_intraday.py`
- `app/services/paper_trading_helpers.py`
- `app/services/paper_trading_order_gate.py`（仅在复用现有门所需时修改）

**实现要求**

1. 在 reconciler 增加唯一的“占槽买单”查询，状态集合包含现有 open buy statuses，并额外包含 `bridge_error`。
2. 保留 `get_open_buy_trade_map()` 的既有用途；新槽位逻辑不得把“查询失败”返回为空 map。
3. daily/intraday 的完整 entry batch 必须持有同一账户 entry gate；该模式必须返回是否真正 acquired，拿不到门时全部 OPEN/ADD 收口为 `order_gate_blocked`，禁止沿用现有 fail-open 语义继续买入。
4. gate 获取成功后只做一次 strict broker 持仓/订单刷新并提交本地投影；刷新函数若内部 commit，不得放在行锁之后调用。刷新失败时本批全部记录 `position_sync_failed`。
5. strict 刷新成功后初始化本批 `batch_occupied_symbols`。每笔 OPEN/ADD 前：
   - 获取 `PaperTradingSession` 行级锁 `FOR UPDATE`；
    - 在锁内重新加载本地持仓和占槽买单，并与 `batch_occupied_symbols` 以及 strict 刷新冻结的 `strict_broker_buy_symbols` 取并集；禁止用纯本地查询覆盖丢弃 orphan broker 买单；
   - 重新计算 distinct `occupied_symbols`；
   - 在同一事务内决定阻断或调用 `place_buy_order()`；
   - 所有阻断、异常和复用既有订单分支必须显式 commit/rollback 释放行锁。
6. OPEN 若 `occupied >= max_positions`，记录 `capacity_blocked`；不得 `break` 后让剩余决策无 outcome。
7. ADD 不消耗新槽，但必须在同一 gate/行锁下检查 `open_order_exists`。
8. `submission_unknown`、`bridge_error`、open、partially_filled、filled 等已形成持仓或仍不确定的 OPEN，必须立即加入 `batch_occupied_symbols`；直到下一次 strict sync/reconcile 得到确定不占槽结果。
9. intraday 的卖出+买入执行段接入现有账户下单门，与 daily/Profit Sweep 保持同一锁顺序；数据库行锁与 batch reservation 是第二层保护，不能依赖 fail-open 的进程门。
10. accepted/rejected/unknown 任一返回只要创建了 `PaperTrade`，都必须进入后续快照链接和 outcome 收口。

**完成不变量**

```text
每次 OPEN：occupied_before < max_positions
进入 open/filled/uncertain 占槽状态的 OPEN：occupied_after = occupied_before + 1
零成交且确定终态的 OPEN：occupied_after = occupied_before
capacity_blocked：occupied_before = occupied_after = max_positions
任一时点 distinct occupied_symbols <= max_positions
```

---

### T4 · 派单 outcome、精确快照链接与静默失败清零

**改动文件**

- `app/services/paper_trading_snapshot.py`
- `app/services/paper_trading_daily.py`
- `app/services/paper_trading_intraday.py`
- `app/services/paper_trading_orders.py`
- `app/services/decision_snapshot_helper.py`
- `app/schemas/paper_trading.py`
- `app/api/paper_trading.py`

**实现要求**

1. `link_decision_snapshot_to_trade()` 增加精确 `decision_time` 参数；新路径按 `(session, symbol, decision_time)` 精确链接，旧的同日回退只供历史兼容。
2. daily 的 15:00 决策和 intraday 分钟决策都把自身 `decision_time` 随信号传到派单层。
3. 评估阶段：
   - OPEN/ADD 可派发时先写 `pending_dispatch`；
   - 不在策略/组窗口写 `window_blocked`；
   - load guard 禁止新开仓写 `load_guard_blocked`。
4. 派单阶段对每个分支更新 `extra.dispatch`；任何 `continue`/`break` 前都必须先收口。
5. `place_buy_order()` 返回非空 trade 时，无论 accepted、rejected、price_rejected、unknown，均精确链接决策快照。
6. tick/daily finalize 前断言本轮 actionable snapshot 不存在 `pending_dispatch`；若存在，写 error 并将其收口为 `order_service_no_result`，不能只留日志。
7. `PaperTradeDTO` 或其 `decision_snapshot.detail` 必须能直接读回 `dispatch` 与 `entry_thesis`；优先复用现有 detail，避免把整个 `PaperTrade.extra` 无筛选暴露。
8. 不新增第二套派单判定器；outcome 必须由实际下单主路径写入。

**完成不变量**

```text
final_action in {open, add}
=> linked_trade_id is not null OR extra.dispatch.outcome 为明确阻断原因
pending_dispatch 在 finalize 后为 0
```

---

### T5 · 交易日 time stop 与 entry thesis 冻结

**改动文件**

- `app/services/paper_trading_daily.py`
- `app/services/paper_trading_intraday.py`
- `app/services/paper_trading_helpers.py`
- `app/services/paper_trading_orders.py`
- `app/schemas/paper_trading.py`

**实现要求**

1. 在聚合完成时由 T2 字段构建统一 entry thesis；daily/intraday 复用同一 helper。
2. `place_buy_order()` 接收 entry thesis，并 merge 到 `PaperTrade.extra`；retry 继承 root/parent thesis，不重新解释当前信号。
3. `detect_time_stop_exits()` 先找 FIFO 最早剩余 buy lot，再读取该 lot 冻结的 `effective_horizon_days`；历史无 thesis 时回退现有 primary trigger meta，再回退冻结组级值。
4. 每次检测只查询一次覆盖最早 entry 到 trade_date 的交易日历，不能逐 symbol 拉取。
5. 仅接受 `available + coverage_complete`；失败时不退出，并在 daily perf / intraday manifest 写：
   - `time_stop_calendar_status`
   - `time_stop_calendar_source`
   - `time_stop_calendar_coverage_complete`
   - `time_stop_skipped_calendar_unavailable`
6. holding days 使用 `(buy_date, trade_date]` 内交易日数量。
7. time stop 卖单的决策 detail 必须读回：entry buy trade、primary trigger、effective horizon、holding trading days、calendar source。

**完成不变量**

```text
周五买入、周一检查：holding_trading_days = 1
calendar 不可用：不得退化为自然日退出
现有 primary trigger horizon 语义保持，不引入 max/weighted horizon
```

---

### T6 · 正式归因修复与历史幂等重建

**改动文件**

- `app/services/paper_trading_attribution.py`
- `app/services/paper_trading_helpers.py`
- `app/services/paper_trading_orders.py`
- `app/services/paper_trading_reconciler.py`
- `app/db/models.py`（仅修正文档/契约说明；本方案不要求新增列）
- `app/schemas/paper_trading.py`
- `app/api/paper_trading.py`

**实现要求**

1. buy 快照状态判断从错误的 `ok` 修正为 `triggered`。
2. buy contribution 只使用 T2 选出的独立策略，权重按 `score × member weight` 归一。
3. 若历史快照没有 T2 字段，使用 session 冻结 mutex mapping 对原始 `hunt_signals` 进行同口径确定性重算。
4. sell 归因按真实成交数量 FIFO 消费 buy lots：
   - 先回放该 symbol 之前所有 filled/partially_filled buy/sell；
   - 定位本 sell 实际消费的 buy lot 与数量；
   - 按消费数量混合 lot contribution；
   - 禁止使用“最近一笔 buy”简化。
5. `apply_trade_pnl_attribution()` 在 sell PnL 已知后必须重新计算 FIFO 权重，再写 gross/net share；不能沿用下单时的零成交临时权重。
6. 在 `PaperTrade.extra.attribution_v2` 持久化归因状态、unattributed reason 和 FIFO entry allocations。
7. 历史 rebuild 需从已链接/可确定匹配的 DecisionSnapshot 派生并补写 `PaperTrade.extra.entry_thesis`；无法确定匹配时只记录 unattributed reason，禁止猜测。不得改写历史信号、动作、订单或成交字段。
8. 扩展现有 attribution API，使用可选 `dimension`：
   - `strategy_contribution`（默认，兼容现有调用）
   - `signal_family`
   - `entry_route`
9. 响应增加 coverage 与守恒摘要：
   - `attributed_trade_count`
   - `unattributed_trade_count`
   - `unattributed_reasons`
   - `gross_pnl_source_total / attributed_total / delta`
   - `net_pnl_source_total / attributed_total / delta`
10. 新增显式幂等接口：
   `POST /api/paper-trading/sessions/{session_id}/strategy-attribution/rebuild`。
   - 先支持 dry-run 守恒计算；
   - apply 时按交易时间顺序重建该 session 的 attribution rows；
   - 不修改订单/成交/持仓/PnL 原值；
   - 在 `session.input_manifest.migrations.attribution_v2` 写回版本、时间、行数和守恒结果；
   - 任一 sell 权重和或 PnL 守恒失败时整体 rollback。
11. 新订单在精确链接 DecisionSnapshot 后再次幂等 upsert attribution，避免 order service 内过早归因造成永久 unattributed。

**完成不变量**

```text
有 linked snapshot 且存在 triggered hunt 的 buy 不得 unattributed
每个 attributed trade 的 weight sum = 1
每个 sell 的 gross/net attribution delta 在浮点容差内为 0
/sessions/{id}/strategy-attribution 不再全部 unattributed
```

---

### T7 · 生产配置迁移、部署与立即验收

#### 7.1 变更前副作用确认与备份

在修改 live group 或 session 前读回并保存：

- 当前 active session id、group id、status；
- `strategy_group_members` 三个 ABR member 的完整行；
- session `group_snapshot`、`strategy_fingerprints`、`input_manifest`；
- 当前 `paper_trade_attribution` 行数和按 session 导出；
- 当前 session 全部 `PaperTrade.extra`（至少 `entry_thesis` / `attribution_v2` / `time_stop`）；
- 当前 positions、未终结/不确定 buy orders、`max_positions`；
- Profit Sweep ledger/status，只读确认，不修改。

历史先例约束：

- live group 更新不会自动进入 active session 冻结快照；此前 `main_money_flow` 已出现“live 已启用但 active session 不生效”，最终改为显式 backfill。故本轮禁止只改 live member 后宣称 mutex 生效。
- `deploy_remote.sh` 可回滚镜像和 `.env`，但不能自动恢复数据库 JSON/归因重建；上述数据必须单独保留回滚材料。

#### 7.2 代码部署

- 变更前执行 `git diff --check` 和修改文件的 Python 编译检查；不新增或运行测试文件；
- 使用项目既有 `deploy_remote.sh` 路径部署；本地不构建镜像；
- 确认新容器加入 `q_hunter_net`；
- `/health` 成功后记录新镜像/进程启动时间；
- 所有迁移与验收调用必须发生在该启动时间之后；旧日志不能替代新进程响应。

#### 7.3 新进程配置与数据迁移顺序

1. 通过新进程成员更新 API，把三个 ABR live member 的 `mutex_group` 设置为 `abr_tick`。
2. 读回 group detail，确认三者一致且其余成员未变。
3. 调用 T1 显式 active-session backfill。
4. 重新读回 session `group_snapshot.members` 和 migration receipt。
5. attribution rebuild 先 dry-run；守恒通过后 apply。
6. 读回三种 dimension 和 migration receipt。

禁止直接 close/create session；否则会重置统计边界并把改造前后资金/持仓语义混在一起。

---

### T8 · 涨停价买单保留，避免 stale 撤单重挂（2026-09-09）

**根因与范围**：09-09 的 000020/000980/002470/600792/002349 均在提交期涨停/封板，提交价等于按前收计算的涨停价；未成交是正常市场行为。现有 20 分钟 stale 撤单使其反复撤单后重排，产生 43 轮无效重挂。仅收敛这一订单生命周期效率问题，不改变入场评分、首次下单、涨停追价、成交、槽位、对账或普通拒单重试语义。

**冻结语义**：

1. 新建买单时，若 `prev_close` 可用且 `submitted_price` 恰等于该标的涨停价，则在 `PaperTrade.extra` 持久化 `limit_up_buy_hold=true`。
2. 对带该标记且仍未终结的买单，reconciler 不执行 20 分钟 stale 撤单；保留原委托直至 bridge 报告成交/取消/过期等终态。
3. 首次跳过时必须持久化 `open_buy_cancel_reason=limit_up_buy_hold` 与时间戳，供盘后读回验收；历史订单无标记，维持原行为。
4. 订单终态后，既有 dispatch、槽位释放、冷却与后续信号评估保持不变；不得在该逻辑中直接创建新委托。
5. **T8a 修订（2026-11-20 用户裁决，替代上文第 2 条“保留直至终态”）**：带 `limit_up_buy_hold` 标记的未终结买单，订单年龄达到 30 分钟（`_LIMIT_UP_BUY_HOLD_MAX_AGE`，取代普通买单 20 分钟）后，reconciler 向 broker 发起撤单（沿用 10 分钟重试冷却）。`open_buy_cancel_reason=limit_up_hold_timeout`；仅当 broker 受理撤单时写 `open_buy_cancel_requested_at`。名额/现金释放以 broker 终态（`pending_cancel` 仍占槽）为准，不提前释放。当日该证券一旦存在“超时撤单已受理”的买单，后续 OPEN/ADD 收口为新 outcome `limit_up_hold_expired`（不下单、不冒充 cooldown）。部分成交的订单只撤剩余量，已成部分保留；撤单与成交竞态下，当日对该证券的 ADD 同样被拦，属已接受的边界。未带标记的普通买单仍按 20 分钟原逻辑。依据：11-20 的 002579/002086 两笔涨停单整天未成交，占位代价见 §8.6 第 3 条。
   **验收（T8a）**：独立进程读回涨停买单年龄 <30 分钟无撤单请求、≥30 分钟发出撤单且 `open_buy_cancel_reason=limit_up_hold_timeout`；撤单受理后同证券 OPEN/ADD 的 dispatch outcome 为 `limit_up_hold_expired` 且无新买单；普通价格买单 20 分钟撤单不变；manifest 回显 `limit_up_hold_cancel.max_age_seconds=1800`。部署前不得标记为生产已验收；真实涨停单读回待下一个出现涨停排队单的交易日。

**验收**：新进程下创建涨停价买单后，读回 `PaperTrade.extra.limit_up_buy_hold=true`；订单年龄超过 20 分钟仍为 broker 未终结状态时，读回 `open_buy_cancel_reason=limit_up_buy_hold` 且无取消请求；普通价格买单仍按原 stale 逻辑取消。未部署前不得将此项标记为生产已验收。

## 5. 验收矩阵

### 5.1 即时发布门禁（不等待观察期）

| ID | 验收项 | 方法 | 通过条件 |
|---|---|---|---|
| V1 | 新进程 | qh `/health` + 容器启动时间 | 响应来自新镜像、新进程 |
| V2 | live mutex | group detail API | 三个 ABR 均为 `abr_tick` |
| V3 | frozen mutex | session API/DB | active session 三个 ABR 均为 `abr_tick`，migration receipt 存在 |
| V4 | 独立族 | 用 08-31 真实持久 DecisionSnapshot 重放聚合 | ABR raw≥2 时 independent=1；ABR 单族不能满足 min=2 |
| V5 | score 审计 | 用同一真实快照重算 | 三个 ABR class=rule_based；unknown count=0；混合 known class 时 mixed=true |
| V6 | 槽位原子约束 | 用 08-07 真实委托时序重放实际 slot gate | 第 11、12 个不同 symbol 被 capacity_blocked；occupied 最大值=10 |
| V7 | 当前槽位 | 新进程读取真实 positions + 未终结/不确定 buys | distinct occupied≤max；查询失败不得返回健康空集合 |
| V8 | 交易日周期 | 使用真实交易日历与历史周五→周一 buy lot | holding trading days=1，calendar source/coverage 可读回 |
| V9 | attribution dry-run | rebuild dry-run | 所有 sell 权重和=1；gross/net delta 在容差内为 0 |
| V10 | attribution apply | rebuild apply 后 API/DB 读回 | 不再全部 unattributed；三种 dimension 可复算；receipt 持久化 |
| V11 | entry thesis | 历史 rebuild 后 trade API 读回 | 可确定匹配记录的 primary、families、horizon、unit 完整；不可确定记录有明确原因 |
| V12 | 静默失败守恒 | 新进程运行计数/快照查询 | actionable = linked trade + explicit blocked；pending_dispatch=0 |

V4/V5/V6 必须使用报告对应的真实持久数据，不允许用同类结果聚堆或手造单一 happy path。

### 5.2 首个自然 OPEN/ADD 的上线后分析

本项**不作为部署前等待条件，也不设置 N 日观察期**。系统保持上线；出现首个自然 OPEN/ADD 后立即读回一次：

- 决策 raw/independent family；
- `extra.dispatch.outcome`；
- occupied before/after；
- linked trade/order status；
- entry thesis；
- attribution rows。

若该自然事件出现“OPEN/ADD 无 linked trade 且无 outcome”，属于 P0 静默失败，立即回滚/修复；不能归类为普通观察项。

### 5.3 失败即阻断

以下任一项失败，不得宣称 P0 完成：

1. live mutex 已改但 active frozen snapshot 未生效；
2. ABR 同族仍能单独满足 min trigger=2；
3. 三个 ABR 仍为 `score_method=unknown`；
4. 08-07 时序重放仍出现 occupied>10；
5. broker 查询失败被解释为空仓并继续 OPEN；
6. actionable snapshot finalize 后仍为 `pending_dispatch`；
7. 日历失败退化为自然日并触发退出；
8. 有 linked+triggered buy 仍落入 unattributed；
9. sell FIFO 归因权重和或 PnL 合计不守恒；
10. 归因重建、mutex 迁移没有持久 receipt；
11. 新进程未实际调用，只提供本地结果或旧日志。

---

## 6. 插桩与持久状态

复用现有 `DecisionSnapshot.extra`、`PaperTrade.extra`、daily perf 和 intraday manifest，不新增数据库表。

必须增加的计数：

```text
entry_dispatch.actionable
entry_dispatch.ordered
entry_dispatch.submission_unknown
entry_dispatch.blocked.<reason>
entry_dispatch.pending_after_finalize
entry_slot.positions
entry_slot.open_or_uncertain_buy_symbols
entry_slot.occupied
entry_slot.max_positions
entry_slot.query_ok
entry_slot.query_failed
signal_ensemble.raw_triggered
signal_ensemble.independent_triggered
signal_ensemble.mutex_suppressed
score_audit.unknown_triggered
attribution_v2.attributed
attribution_v2.unattributed
attribution_v2.pnl_reconciliation_error
time_stop.calendar_unavailable
time_stop.coverage_incomplete
```

守恒关系：

```text
entry_dispatch.actionable
= ordered
+ submission_unknown
+ Σ blocked.<reason>

entry_slot.occupied
= |position_symbols ∪ open_or_uncertain_buy_symbols|

raw_triggered
= independent_triggered + mutex_suppressed
```

正常 HOLD/NOT_TRIGGERED 不刷 warning。以下情况必须 warning/error：

- actionable 未收口；
- occupied 超上限；
- broker query failure；
- score unknown 出现在 triggered 主链；
- attribution 不守恒；
- time stop 日历覆盖不足。

---

## 7. 风险与回滚

| 变更 | 预期副作用 | 回滚方式 |
|---|---|---|
| ABR mutex | ABR 单族开仓减少，可能增加现金 | 恢复 live member 与 session snapshot 的原 mutex 值 |
| slot hard gate | 买入数量只会减少，不会增加；查询失败时停止买入 | 回滚镜像；不建议绕过硬约束长期运行 |
| trading-day time stop | 周末/节假日不再推进 horizon，持仓可能比旧自然日实现更久 | 回滚镜像；entry thesis JSON 向后兼容，可保留 |
| dispatch/entry metadata | JSON 体积增加 | 回滚镜像；新 key 被旧代码忽略 |
| attribution rebuild | 图表和 API 数值重算，不影响账户/订单 | 从变更前导出恢复 `paper_trade_attribution`；PaperTrade extra 可保留或按备份恢复 |
| intraday order gate 接入 | 与 daily/Profit Sweep 争用时可能延迟本 tick | 回滚镜像；不得通过关闭 Profit Sweep 规避 |

回滚顺序：

1. 停止继续调用 migration/rebuild；
2. 使用 `deploy_remote.sh` 自动/手动恢复上一镜像与 `.env`；
3. 恢复三个 live member 的 mutex；
4. 恢复 active session `group_snapshot/input_manifest` 备份；
5. 如 attribution API 与旧镜像语义冲突，恢复该 session 的 attribution 导出；
6. 新进程启动后重新读回 health、session、positions、未终结订单和 sweep status。

禁止通过关闭盘中交易或关闭 Profit Sweep 作为回滚替代。

---

## 8. 完成后的上线分析，不属于本轮编码

P0 上线后直接积累新数据，不预设观察期。后续分析只回答以下问题，不自动改参数：

1. ABR 同族去重后，`impact_sweep_recovery` 的资金/槽位占比是否仍异常；
2. tail 的自然 OPEN 被阻断时，主因是 capacity、cooldown、window、cash 还是 open order；
3. 分数与扣除真实费用后的收益是否单调；
4. 是否需要 tail 预留槽位/现金；
5. 是否有证据支持调整 impact 阈值/权重、分数 sizing 或 repricing；
6. 交易日 horizon 修正后，持有期、换手和净收益如何变化。

这些分析不得反向阻塞本次 P0 上线，也不得在无数据时提前写死参数。

> 补充（2026-09-10，用户确认）：针对问 2/4（tail 预留槽位/现金），因 tail 自 P0 上线连续 7 个完整交易日 `triggered=0/actionable=0`（度量口径下 14:50 可达 tail_vol 实测约 0.204~0.297，恒低于运行阈值 0.33，属结构性错配而非数据缺失），新增「非收敛裁决」路径：连续 ≥10 个完整交易日 0 触发即裁决 `KEEP_CURRENT`（不预留），关闭问 2/4。关闭后，任一交易日 tail `actionable>0`；或阈值离线重放支持下调、经另行确认实际下调后 tail 开始真实触发，则自动重开。tail 阈值反事实（`tail_vol_threshold ∈ {0.30, 0.25, 0.20}`）仅作为问 1/5 的离线重放候选维度；它回答 tail 是否有 alpha/是否值得降阈值，不替代也不阻塞问 2/4 关闭。裁决口径与门槛见验证 skill Phase 3「问 2/4」；本补充仅治理验证门槛，不改 `tail_vol_threshold` 与交易链路。

> 补充（2026-09-10，用户确认）：问 1/3/5 改为分级裁决。提前门槛为完整数据 ≥10 个交易日、CLOSED round-trip ≥80、final_score 四分位每桶 ≥20，并完成全约束时间顺序离线重放；只有前后半窗口方向一致且无单笔极值主导时，才可提前进入最终裁决。任一条件不满足或证据冲突，自动回退原标准门槛（完整数据 ≥20 个交易日、CLOSED ≥100），不得为加快验收而降低生产开仓阈值、增加槽位/资金或混入 P0 前不可比样本。离线重放在观察期内并行准备，避免样本达标后新增工程等待。
>
> 离线重放采用用户确认的双轨输入：主轨只读使用持久化 DecisionSnapshot、`paper_trades_v2`、`paper_daily_snapshots` 与 `minute_bars(freq=5)`，现参数已 linked 的订单沿用真实终态/成交价，反事实新增订单按保守 5 分钟 OHLC 限价穿越规则模拟；涨停一字买单因无队列位置一律 fail-closed 不成交，普通买单 20 分钟未穿越则取消，卖单收盘前未穿越则过期，并按佣金最低 5 元、万三佣金、千一卖出印花税、万分之 0.1 过户费计费。重放必须复用生产 `aggregate_signals` 的 mutex/独立族语义，按时间顺序执行退出优先、T+1、time-stop、槽位、现金、冷却、open-order 防重及全部失败收口；当前参数回放不能解释的终态差异须列明，存在影响收益裁决的差异时只允许 `OBSERVATIONAL_ONLY`。辅轨为未来 DecisionSnapshot shadow 字段增强（反事实参考价/现金/槽位），本轮只冻结契约，不改生产代码、不部署，实施仍需另行确认。

---

## 8.1 2026-09-12 盘后适配编码落地边界（本轮）

本轮依据 `docs/common/optimization-review-20260911.md` 与
`docs/harness/postmarket-skill-adaptation-analysis-20260912.md` 落地**可观测性与数据契约**，不把
监控缺口误当成生产参数授权：

1. 在 q-hunter 代码中统一生成行为配置 `SHA-256` 指纹和可解释 generation 元数据，写入 session
   `input_manifest`，并在 DecisionSnapshot / PaperTrade `extra` 中携带实际生效 generation；配置变更、
   回退或行为版本变化产生新序号，跨代样本不自动合并。
2. 在 daily/intraday 收尾写入按 `OPEN/ADD × dispatch.outcome` 分口的全局 entry funnel，分别保留
   决策数、去重机会/标的数、ordered→filled 结果；不得以重复 ADD 计数代替独立开仓机会。
3. 统一 bridge→PaperTrade 的执行费用契约：实际费用、估算、确认零值和缺失分开持久化；仅有完整
   实际费用时计算 net PnL，缺费用不得把 gross 复制为 net。2026-09-12 实测发现历史 346 行
   `net_pnl` 与 `gross_pnl` 相同且费用状态均为 missing，属于错误净收益事实：保留 `gross_pnl`，将
   不具备 `realized_fee_coverage=full_lifecycle` 实际费用证据的历史 `net_pnl` 显式清空；不得以当前
   session 或估算费用回填，迁移前后行数须读回记录。
4. 在盘后检查器增加 A7 风险状态、A8 费用完整性、A9 全局漏斗、A10 generation、A11 索引一致性和
   E1 经济结果维度；各项分别标记其对结构检查、数据质量和调参裁决的阻断范围。
5. 将 active session 的实时收益/回撤计算与费用/提现口径显式化；`risk_budget` 中尚未接线的字段
   只报告 `not_verified`，不伪造熔断已生效。
6. runtime overview 的 active session `tick_stale` 只在 scheduler 已确认 `intraday_active` 的真实交易日
   判定；不得仅凭钟表时间在周末/休市日将合法未 tick 的 active session 标成 degraded。

本轮**不**开启 `max_loss_budget`，不新增/修改 `risk_control`，不调整 tail/open 阈值、权重、
冷却、持有期或槽位/现金；不执行历史费用回填或归因重算。经 2026-09-12 用户明确授权，可部署本
观测契约并执行唯一的历史数据纠正：清空缺失 full-lifecycle 实际费用证据的错误 `net_pnl` 及其
派生 `net_pnl_share`，保留订单、持仓、gross PnL、归因权重、现金和配置不变。预算触发会暂停 session
且可能阻断持仓的 exit/time-stop，
真实 broker 费用字段和回撤现金流口径也尚未确认，以上行为变更仍须另行更新 Plan、备份并取得明确确认。

本轮验收要求：所有新快照/订单能读回 generation 和 fee 状态；日终 funnel 可幂等重算；费用缺失时
调参裁决保持 `NOT_READY/OBSERVATIONAL_ONLY`；索引不一致明确 FAIL；仅持久化观测元数据不改变
已有下单、T+1、time-stop、mutex、槽位和失败收口语义。

---

## 8.2 2026-09-23 调参可行性一次性裁决（用户授权启动只读核验）

已达提前档数量条件（完整原始数据 15/10 日、费用完整有分数 CLOSED 87/80、四分位 22/22/22/21），但不因数量达标自动调参。冻结 session 5 / 2026-09-03~09-23；先在**一次有边界的只读核验**中确认重放是否真正具备经济裁决能力，不把每日重复采集当成排障：

1. 以真实成交订单和窗口前后 `paper_daily_snapshots` 为基线，对每笔买卖核对主键、时间、方向、成交数量/金额和**实际累计手续费**，冻结原始导出与哈希；仅使用已持久化实际费用、2026-09-15 截止的现有终端 CSV、可读回的现网 bridge 原始订单和用户后续自愿提供的终端导出，不用估算费用补缺失订单。先做 193 个窗口成交的费用覆盖/唯一匹配审计，按缺失日期列清单。不可获取时只向用户索取**精确缺口日期范围**，不要求全量重复导出。
2. 在本地只读重放中把实际订单现金流按真实买卖手续费、退款/预留与 Sweep 对齐；反事实费率先以真实订单样本核验、明确印花税时间口径后再统一，禁止将 0.001/0.0005 任意一种估算视为已验证事实。初始/期末仓位、现金、权益必须与持久快照逐项对齐并给出逐单现金流水和残差（分位四舍五入误差之外残差为 0 才视为精确）；反事实必须保存派单、成交、挤占、未平仓敞口以及双边费用的完整资源链。不改线上交易、参数、session、数据库或部署；本地验证代码的调整不得改变生产策略语义。
3. **有边界的停止条件**：现有 CSV/bridge 若缺真实订单费用，在核对缺口后只等待一次用户补导出；若仍无法逐单匹配、或现金不能精确守恒，即裁决当前重放不具备调参资格，问 1/3/5 以 `KEEP_CURRENT` 关闭本轮调参尝试，记录可验证的重开条件（新的完整同口径成交窗口与通过验收的重放），不继续无限日报作为阻塞。若费用和现金精确闭环，再审视代际分层、前后窗口方向/单笔极值与候选反事实：冲突仍无法解释则 `NOT_READY_OR_CONFLICTING` 结束本轮而不提参数；只有全约束重放和经济结果同时支持候选值，才另行先更新本 Plan、展示现值/候选/风险/回滚并取得明确确认后调整。标准档 20 日/100 笔仅是样本下限，**不是时间一到就调参**。

**09-23 首轮只读事实（编码模型校正前）**：冻结的 193 笔成交中，09-03~09-15 有 122 笔与既有终端 CSV 按日/标的/方向/量/成交价及 10 秒内委托时间逐单唯一匹配；09-16~09-23 有 67 笔持久化实际费用；**只缺 09-16 的 4 笔卖单**（trade 15296~15299）。现网 bridge 再查这四笔返回缺少 `filled_commission` 的旧格式占位，不能误认其中 `commission=0` 为零手续费。189 笔真实费用和成交额逐单测试：买单 97/97 为最低 5 元，卖单 92/92 与 `max(5, 成交额×0.00121)` 一致；但该经验总费用关系不能把缺失的 4 笔变成“实收费用”。仅把经真实样本覆盖的金额区间用于反事实**估算**。已知 189 笔实费和进入基线后，现金差由 1326.348850 降为 37.563241；历史 09-16 终端截图/bridge 文档记录的四笔卖费四位小数合计 37.5633，提示缺口高度可恢复，正式逐单闭环仍需 09-16 原始终端导出核验。当前一轮导出请求**只针对 2026-09-16**，含全日交易及现金事件，不索取其余日期。

**09-23 用户补证的接受规则（先裁决后入账）**：`docs/data/2026-09-16/downfiles/` 原始归档能证实 09-16 的四笔成交，但其 `execution_report.csv` / `order_status.csv` 不含费用，`cash.csv` 为 09-21 快照，不能从归档推导四笔实费。用户提供同一终端的可复核截图（原件 SHA-256=`0ae3417775ec60b0144b457f05bda31087ec0c07d381b56ac71000264fc692a8`），同屏列出四笔代码、卖出方向、量、成交价、手续费，**只显示分位金额**；逐笔与归档成交和 q-hunter trade ID 唯一匹配后可按“终端显示实际收费、精度 0.01 元”补证，无需再索取一份 CSV。现金/权益残差必须在显示精度和记账小数误差内、逐单缺失为 0；报告明确只达到分位对账，**不得谎称终端原始手续费六位小数精确恢复**。如不匹配则按上文一次补证失败结束 `KEEP_CURRENT`，不再无休止催补。

**09-23 最终只读验收与本轮结案**：终端截图四笔卖费按代码/成交时间/方向/数量/价格与同日 `execution_report.csv` 唯一匹配，600172=9.93、600488=8.86、002897=8.89、002487=9.88 元，合计 37.56 元（均为**屏显分位金额**）。原件复制于 `postmarket-evidence/raw/20260916-session-5/terminal-fees-20260916.png`，哈希保持上述值；`replay/actual-fee-ledger-20260923-v2.json` 覆盖 193/193 笔，旧 189 笔+新四笔实费合计 1326.345609 元。只读新进程重放 `replay/tail-threshold-fee-audit-20260923-v3.json`（SHA-256=`25dd00900f5fd89abb175d659d6aead9680260bba33882258d3dff5bceb2d8b9`）读回：193 笔真实成交事件/193 唯一 ID、费用缺失 0、窗口初末持仓匹配，期末现金差 +0.003241 元、权益差 +0.004034 元，均小于 0.01 元（绝非宣称六位小数严格相等）；Sweep 净变动 0，`baseline_cash_reconciled=true`。费用/现金这个**原阻断已消除**，但不意味着反事实具备真实 alpha：0.25 档假设已平仓净额 -79.10417；0.20 档相对基线权益 +669.092525 含四笔真实委托挤占、1100 股未平仓和估算反事实费用；真实分数—净收益无稳定单调关系。故本轮调参以 `NOT_READY_OR_CONFLICTING` 为证据裁决、`KEEP_CURRENT` 为执行选择，**停止当前参数优化尝试**，不再以达到 20 日/100 笔自动重试；只有新的完整同口径独立实收窗口、可验收的反事实资金/订单链及稳定可重复的净收益方向同时成立，才依据本节另行重开和征求明确授权。日常 P0 结构监控仍继续；不改参数/账户/生产环境。

此节授权范围仅限诊断、改进本地只读核验与报告；不包含生产参数、配置、部署、数据库写入或迁移。历史从“改后出问题再回退”的处理不应作为在证据不充分时先试产线阈值的理由。

### 8.2.1 终审复评后的实施裁决（用户已授权落地）

**本节覆盖上文的研究关闭边界，不撤销真实费用/基线验收，也不批准生产调参。** `KEEP_CURRENT` 是当前执行选择，不代表现有阈值已被证明合理或最优。组合分数接近零相关不能推出每个策略原始分数都无效；近零相关的正负变动不单独构成经济方向冲突。订单挤占与未平仓是组合比较应核算的正常组成，不是天然否决项。新发现的方法/实现缺陷立即修正并用原冻结窗口复评一次，不以前瞻盈利、新交易日或 20 日/100 笔作为修复前提。

实施顺序与验收：

1. **T10a 单笔收益与分层评估**：按 FIFO 各买入成交成本、按实际成交数量分配的买卖实费重建 lot；对整笔卖出净额/费用校验守恒，不能把整笔净额按数量分摊冒充各入场收益。58 笔已核验恢复层和 46 笔 generation-unknown 保留，不估算补实费。分别分析原始主策略 score / final_score 与扣费收益率、净额；输出策略、实际参与评分方法、generation、入场日期分层、分数离散度与不确定性。默认每日只重建索引，统计专项显式触发，禁止把聚类重抽样当独立样本外验证。
2. **T10b 反事实状态修正**：真实买单被挤占后，对后续卖单重新核对可售持仓；零可售不得伪成交/收费，部分覆盖不得原样沿用全部实际费。新增假设持仓的后续决策覆盖按真实运行时序检查，缺快照、缺价格或无法重建依赖持仓的输入时明确输出 `COUNTERFACTUAL_UNAVAILABLE` 和具体缺口；不能把期限退出替代完整退出政策。只使用决策时已知输入，不借未来价格或其他日期快照填洞。历史路径不完整时可保留诊断性模拟流水，但不得作为有效候选收益；基线对账与反事实资格分别输出。
3. **T10c 一次有界验证**：冻结 session 5 / 09-03~09-23，保留原始文件与旧 v3 重放；独立进程生成新派生证据、读回逐笔及汇总守恒，复核真实 15346 零持仓卖单、不同买入成本的拆 lot、002449/000783 后续决策缺口。先完成全部可恢复的分析；无法恢复的历史退出输入只阻断对应场景，不阻塞其他分析，不启动无期限补证。修正后的模拟仍非真实成交收益，不提出未通过验证的候选值。
4. **T10d Skill 双模式**：默认日常执行结构守卫、完整取证、收益索引和新增异常摘要；不每日扫描参数/重放六问。专项复评由本轮方法修复、实质新证据，或预先登记的独立窗口触发；数量达标本身不触发。保留问 2/4 的真实 tail actionable 条件性重开。未来候选必须先固定变量、窗口和验收标准，再做独立验证，不边看收益边改候选。

实施中发现：当前工作区 `docs/data/` 不存在，终端 CSV 原件无法重验；已验收恢复层 SHA-256 仍为 `f4fcb9343ae584ff180ee6947a7822e3c72daacbdde2448b3f1baeac917bf92f`，旧索引有来源核验登记。裁决：允许脚本显式引用已登记的 baseline index，仅在恢复层**整文件哈希一致**且原核验记录有效时沿用这 58 笔；输出 `previously_verified_overlay`、缺失源路径及注册索引哈希，不能宣称本轮原件再次验真。现存源文件哈希不符、未登记或恢复层被改动仍硬失败；默认无登记输入时保持原严格校验。这一原件缺失不重开已解决的费用估算问题，不阻塞本轮方法修正。A11 同步检查 schema v4 与逐卖单成本/费用守恒。

范围：仅现有 Plan/报告、skill、本地评估脚本及派生证据；允许现网历史数据的受限只读查询和脚本运行，禁止数据库写入、生产参数/代码/部署变更，不增加自动调参/自动回滚/定时任务，也不自动新增测试文件。若历史输入确实不可恢复，记录其不再阻塞本轮工具修正；前瞻影子采集及任何生产改动另行提出最小范围并获批。

**2026-09-29 实施验收**：T10a~d 工具与流程修正已验收，不等于候选参数通过。schema v4保留87=58+29、unknown46；28个生产卖单逐笔守恒、45份原件SHA重验。原始龙虎榜分数/净收益率相关约+0.341，组合仅+0.079，仍仅探索性。远端新进程明确 `READ ONLY`，193笔真实基线现金/权益差仍+0.003241/+0.004034元；0.20移除15346/15358错误卖费后诊断权益差+688.966775，但0.25/0.20均因后续持仓输入不完整而 `COUNTERFACTUAL_UNAVAILABLE`，不提出候选。002449/000783等历史路径无法完整重建，不再阻塞本轮工具工作，不继续每日重复同一重放。默认日常模式在另一独立进程重建后lot逐笔相同，真实A11 PASS；总体检查23 PASS/0 FAIL/2 WARN（A7接线未验证、A9目标历史日漏斗缺失），既有测试前后68通过/18失败，不宣称生产全量健康或测试全绿。详见现有 `postmarket-optimization-analysis-20260923.md` 文末，以及 `postmarket-evidence/replay/{score-analysis,tail-threshold-state-audit,method-revision-verification}-20260923-v4.json`。

评审规则固化：反事实验收必须覆盖买单被挤占后的卖单/费用和新增持仓后续运行池，基线对账不代替状态变化验证；跨API与数据库入口分别用真实对象验证有数据/缺数据/状态变化分支（ORM `extra` 不等于导出的 `detail`）；SSH退出码不能代替非空JSON与持久状态读回。

### 8.3 2026-10-12 审计通道与决策链接缺陷（本轮裁决与实现）

10-12 盘后 A1 FAIL。根因不在 ABR，而在 PF/RA 金融事件接入遗留的分类缺口。两项缺陷分别处置：

**D1 `eastmoney_financial_event_v1` 未登记 → 审计静默失效（本轮修复）**

- 事实链：`app/domain/strategies/hunt/announcement_event.py:135/162/182` 在 PF 金融事件分被选中时写 `detail.score_method="eastmoney_financial_event_v1"`；`app/domain/strategies/signal_aggregator.py:110-142` 的 `_SCORE_METHOD_CLASS_MAP` 无该键，`classify_score_method` 落 `unknown`，`score_method_audit_ok=false`。
- 首次暴露：09-29 / 09-30 全量决策的 `score_methods` 中不存在该值（PF 未被选中）；10-12 `financial_events.pf.injected=7`，5 条决策 `selected_financial=true`（`score_method_unknown_codes=["announcement_event"]`），其中 `decision 2558610 / 600256` 为真实 `open` 决策（dispatch `price_invalid`），即 unknown 已落在主入场链路上。
- 连带失真：600256 实际混用 rule_based（事件）+ percentile_dynamic（开板承接），因 unknown 被排除在 `score_method_mixed` 判定外而 `mixed=false`（漏报）。
- 与 T2（08-31）同型：新增 `score_method` 未归类导致审计字段静默失效。
- 裁决：该 method 是 PF 确定性公司级聚合分（[0,1] 规则口径，与 `event_score_0_1` 同族），登记为 `SCORE_METHOD_CLASS_RULE_BASED`。
- 影响面核查：`score_method_unknown_count` 仅被 `record_signal_audit_counters`（`app/services/paper_trading_helpers.py:1473-1476`）用于累加观测计数，不参与 verdict / hunt_score / 阈值 / 派单判定，故本修复只改变审计字段，不改变任何交易语义。
- 验收：部署后对同一份 10-12 冻结决策重算，要求 `unknown=0`、`audit_ok=true`、`score_method_mixed=true`（600256），`score_audit.unknown_triggered` 由 5 归 0；分数、阈值、派单结果不得变化。

**D2 退出路径 `linked_trade_id` 回填污染买入侧决策（已选 C，本地修复；禁止部署）**

- 事实链：`paper_trading_daily.py:1275/1317`、`paper_trading_intraday.py:2007/2094` 对卖单调用 `link_decision_snapshot_to_trade(session.id, trade, trade_date)` **不传 `decision_time`**，走 `paper_trading_snapshot.py:206-226` 的“同日最新未链接快照”回退分支，把卖单交易挂到买入侧决策行。
- 实证：10-12 `decision 2537411`（001330，09:30，`final_action=add`，dispatch `window_blocked`）`linked_trade_id=15479`（卖单 `intraday_time_stop`）；09-07 `decision 2090572`（002104，09:30，`add`/`window_blocked`）`linked_trade_id=15166`（卖单）。20 个证据日中 2 日命中，此前报告未识别。
- 连带：`persist_time_stop_exit_detail` 以 `decision_time=None + trade_date` 调 `merge_decision_snapshot_extra`，同样取“同日最新”行，把该 lot 的 `time_stop` 审计写进上述无关的 add 决策；卖单 DTO 的 `decision_snapshot` 经 `find_trade_decision_snapshot` 优先按 `linked_trade_id` 命中该行，故 A6 虽能读回 `detail.time_stop`，语义已错。
- 风险：A2 的通过条件允许“`linked_trade_id` 存在”单独成立；一旦某 `open/add` 决策的 `dispatch.outcome` 落入非合法枚举而同日该标的恰有卖单，卖单会抢占该行链接使 A2 假通过——与静默失败同型。今日未实际掩盖（该行 outcome 合法）。
- 已确认裁决：用户选择 C（修生产写入路径并收紧 A2）；10-13 最新指令要求先复核、必要时本地修复，**不部署、不改生产数据**，覆盖此前 D1 部署授权。
- 10-13 重新核实：生产镜像 `q-hunter:20260930-212656-b409391`；新独立进程在 `READ ONLY` 事务中查得上述两条错链及 5 条 D1 异常仍存在；真实 `/sessions/5/trades` 响应返回卖单 15479 的快照为 10-12 09:30 ADD，而真实入场快照是 `2515552`（10-09 09:41 OPEN，linked buy 15471）。不是静态推测。
- 实施边界：删除 daily/intraday 四处卖单链接与两个「同日猜行」写入回退；买入仍按精确 decision_time 链接，缺时间返回未写入，禁止创建空时间快照。time-stop 审计以卖单 extra 为逐笔事实源，按 entry_buy_trade_id 写入场决策并记录 exit_trade_id；审计写入失败必须可见且 rollback。
- API 与 A6：time-stop 卖单优先按 entry_buy_trade_id 批量定位入场决策（包括历史错链，仅读取修正，不改旧库）；无入场决策则不冒用同日行。卖单 DTO 以入场决策内容加该卖单自己的 time_stop 审计组装，避免一个入场 lot 多次退出后旧卖单读到最新退出审计。其它交易的既有读取契约保持。A6 核验买卖方向、symbol/session、入场快照时点与 exit_trade_id，不只检查两个字段存在。
- A2：只把同 session/symbol 的真实买单链接视为收口证据；错链即单独 FAIL，即使 outcome 合法；非法 outcome + 卖单链接必须被判静默失败。合法阻断但无链接仍合法，不能改变成交/交易语义。
- 验证：冻结证据复算 D1，并比较完整聚合输出除审计字段外一致；旧 HEAD 与修复版分别在本地隔离数据库重放真实买卖记录，关闭并新建进程读回快照与真实 HTTP 响应；覆盖 finalize 两个补写分支、空 decision_time、缺入场行及多次退出。现有测试与 HEAD 对照，新增失败清零。不写新增测试文件、不迁移历史数据。
- 状态：核实与本地实现/验证完成；生产修复未生效，禁止部署与历史数据迁移。旧 HEAD 在隔离 SQLite 重放真实数据复现 `2537411→15479`；修复版关闭连接后由独立 HTTP 服务进程读回 `15479→2515552/10-09 09:41 OPEN`，无关 ADD 保持未链接且无 time_stop。策略过滤只返回卖单也能读回入场快照，多次退出、缺入场行、空时间与两个 finalize 补写分支验证通过。D1 全部 22,385 条真实冻结输入对照，仅 5 条审计变化，非审计聚合输出差异=0。

**D3 RA 持续 DEGRADED：日期引号错误与上游错误响应被误读（10-13 复核确认，本地修复）**

- 覆盖范围：15 个有 daily_perf 的冻结证据日全部 `ra.error=1/raw_rows=0/injected=0`。只能说明这些窗口未注入，不外推系统全部历史。
- 真实只读对照：qh 向 `RPT_PUBLIC_BS_APPOIN` 请求 `REPORT_DATE="2026-09-30"` 时 HTTP 200、`success=false/code=9501/message=filter字段中日期参数格式错误`；同一请求改为 `REPORT_DATE='2026-09-30'` 时 `success=true/code=0/count=5579`，小页返回真实预约数据。双引号加完整时分秒仍失败，单引号日期与完整时分秒均成功。
- 故障链：`SectorProvider.get_report_appointment_market` 用错误双引号 → `_fetch_eastmoney_market_rows` 只检查 rc（实际响应使用 success/code）且提前 record_success → result 空被当作分页不完整，丢失真正错误原因。
- 裁决：仅改 RA 日级过滤日期引号；日级共用请求检查 success/code/rc 并保留 message，成功记录移到错误判定之后。不改 PF 评分、RA 的 0.15 修正公式、交易日历、缓存时长或历史数据，不删除已有 RA 能力。
- 验证：当前本地 Provider 的真实请求 `status=ok/pages_fetched=12/total_count=raw_row_count=row_count=5579/pagination_complete=true`，归一化预约日期读回；错误响应复放为 ERROR 并保留 `code=9501/message`，不再误报分页。只读请求不等于生产事件已持久化或注入，后者未部署、未验证。RA 数据恢复后可能改变事件分与交易决策，这是既有业务能力恢复，不是纯审计改动；公式与参数未变。
- 回归限制：201 项相关现有测试，当前与干净 HEAD 均 184 PASS/17 FAIL，失败项逐项一致，新增失败=0；9 个调用外部日历的旧集成用例未完成（首次组合运行 120 s 超时），不宣称全套通过。AFT diagnostics 未启用，已用 compileall 与 git diff --check 补做静态检查。
- 复核裁决：冻结原始证据按修正 A2/A6 复跑为 **PASS=21/FAIL=3/WARN=1**（A1、错误买卖链接 A2、错位退出审计 A6），明确覆盖初检 23/1/1；原始文件与旧检查日志不改写。
- 本轮 review 规则：链接/审计验收必须核对实体身份（买卖方向、session、symbol、入场与退出 id），字段存在不等于关联正确；改签名前穷举调用点并执行补写/异常分支，不能只验常见成功路径；HTTP 200 不等于业务成功，上游错误 code/message 不得被转换成空健康数据或无关降级理由；大文件远端压缩并校验压缩流、完整 JSON 和条数后才能发布证据。

### 8.4 2026-10-15 卖出查询失败与退出派单收口（用户已授权实现，不部署）

10-15 盘后确认：bridge 从 09:31:29 起持续不可达时，买入侧 strict 刷新能 fail-closed，卖出侧把查询失败写成 `broker_no_sellable_qty`。8 只 `impact_sweep_recovery` 持仓按冻结 thesis 已到期，368 次 time-stop 被跳过；另 2 只未到期的 exit 决策连日志都没有。490 条 exit 决策都没有 `dispatch`。

**已确认口径，按此实现：**

- 给卖出供数的持仓同步改走 `sync_positions_strict`。`ok=False` 是查询失败，不是空仓。成功但该标的不在持仓里，仍是确认可售量为 0。
- `summarize_sellable_quantity` 增加 `broker_query_ok`。失败时 `sellable_qty=0`、`broker_sellable_qty=None`、`reason=broker_query_failed`，禁止下卖单。`broker_sellable_qty=None` 且查询成功的旧语义不变：不套 broker 上限，只用于展示估算。
- 四个卖出调用点（intraday exit/reduce、daily exit/reduce）和两处日级同步、盘中首轮同步一次改完。卖单重试在查询失败时也不得下单，并留下错误日志。
- EXIT/REDUCE 决策必须写入 `detail.dispatch`。窗口外写 `window_blocked`；窗口内先写 `pending_dispatch`，执行时收口。下单门未获得写 `order_gate_blocked`。查询失败写 `position_sync_failed`。确认卖不出写 `no_sellable_qty`。成交或提交不确定只按精确 `decision_time` 链接到 `final_action` 为 exit/reduce 的行，禁止再按同日最新行猜。

**2026-10-20 R9/X1 契约修订（路径 b，用户授权采纳）**：X3 修复后 time-stop/avoid 退出派单落在 hold/block_new_entry 行（同 decision_time 已有行且非 exit/reduce → 只 merge dispatch、不链接），当日 10 笔卖单 0 条 exit/reduce 行，A2x 空集通过。新契约：`close_exit_dispatch` 在 outcome ∈ {ordered, submission_unknown}（真实下单）且既有行 `final_action ∉ {exit,reduce}` 时，**改写该行 final_action 为本次 action 并写 linked_trade_id**；dispatch payload 增加 `original_final_action` 供审计还原。blocked outcome（no_sellable_qty/window_blocked/position_sync_failed 等）保持 HOLD+dispatch 形态不变（不下单就不是退出决策）；无既有行时仍按 action 新建。仍按精确 decision_time 命中同 symbol 同 tick 行，禁止跨行猜（10-12 型错链防护初衷不变）。否决 (a)：aggregator 对 time-stop 命中返回 EXIT 会与 X3 的 HOLD 降级分支冲突、把期限规则伪装成聚合结论；否决纯 (c)：只改检查口径会保留生产侧语义债（final_action 与实际动作长期不符）。历史数据不回填；10-20 起新卖单适用新契约。
- 不改 OPEN/ADD 收口枚举，不改费用、槽位、time-stop 期限。不部署，不改生产数据。

### 8.5 2026-10-26 卖单 stale 撤单（用户已授权实现，不部署）

10-26 盘中实证：002912 的 `intraday_time_stop` 卖单 15640 于 09:41:43 以限价 26.38 提交（当时贴合买一），随后价格回落至 25.38，订单既未成交也未报错，bridge `/orders/query` 持续返回 `order_status=1`（submitted）、`filled_volume=0`、`ord_rej_reason=0`。本地 `paper_trades_v2.id=15640` 同为 `submitted`。从 11:14 到 13:39 共 132 个 tick 在 `_step_execute_intraday_exits_and_reduces` 命中 `open_sell_trade_map` 后记 `open_sell_exists` 跳过退出，仓位无法了结；该未终态订单同时使 `check_order_silence` 返回 `local_open_orders`，`settle()` 会在 15:35 直接 `skipped`。人工撤单后下一 tick 重挂 15655，25.28 成交 300 股，静默恢复。

同型先例：`postmarket-verification-20261022.md` 记录 000823 的 time-stop 卖单 15606 过期、持仓仍在，被 `open_sell_exists` 挡住 12 条。两次都不是偶发，而是缺一条分支：stale 撤单只对买单实现。

**冻结口径（2026-10-26 裁决）：**

- 覆盖对象：仅 `direction=sell`、`order_status` 属于 `_OPEN_SELL_ORDER_STATUSES` 且带 `bridge_order_id` 的订单。不处理 `price_rejected`（从未到达 broker）与 `submission_unknown`/`bridge_error`（提交结果不确定，必须保持冻结，交由既有 uncertain 冻结与 reconcile 反查处理）。
- 报价守卫：必须先取到当前快照。撤单条件为 `best_ask > 限价`（卖单已失去成交可能）。行情取不到、或快照缺价格字段时**不撤单**，只记 debug 日志，避免用缺失数据促成不可逆动作。
- 时长门槛：`submitted_at` 起 ≥ 15 分钟才可撤。15 分钟覆盖三个盘中 tick 周期（60s），足以区分“行情把限价甩开”与“下一 tick 就开始反弹”，又不会把一次正常的短线震荡当成挂空。
- 频控：同一笔订单两次撤单尝试间隔 ≥ 10 分钟，`extra.open_sell_cancel_last_attempt_at` 记录尝试时间，`extra.open_sell_cancel_reason` 记录原因。
- 撤单成功（`submission_status=accepted`）：订单转 `pending_cancel`，由既有 `reconcile_orders` 的 pending_cancel 路径收敛（bridge 侧终态 5/6 归一到 `cancelled`/`partially_cancelled`，超过 4 小时未收敛则本地自动关单）。本改动不新增终态写法。
- 撤单失败/不支持：只写审计字段与 warning 日志，不改 `order_status`，下一周期重试受频控约束。
- 不引入改价重挂：卖出价格由下一次 EXIT/REDUCE 派单按当时盘口重新计算，避免在同一 tick 内制造撤-挂循环。
- 不改 `open_sell_exists` 阻塞语义本身：只要仍有未终态卖单在，退出仍被挡。改的是让这类挂单不再无限期滞留。

**附带语义（有意选择，不是缺陷）：**

- 撤单成功后 1 个 tick 内退出仍被 `open_sell_exists` 挡住：`pending_cancel` 仍在 `_OPEN_SELL_ORDER_STATUSES` 里。下一 tick 的 `step2.initial_reconcile` 把 bridge 终态读回为 `cancelled`（status=5/6）后，step7 才能重挂。这与 10-26 人工撤单后 13:55 tick 重挂 15655 的现场行为一致，也是不造双重卖出的代价。
- 重挂与否取决于该 tick 是否有退出信号。time-stop 持仓每 tick 重算到期，会自然重挂；`intraday_exit_signal` 若当 tick 不再触发，持仓继续持有，等下一次退出决策。这个差异属有意取舍：挂单等待旧限价回升可能在“价格永不回”的形态下永远不成交（即 10-26 的事故），而重挂拿的是当期盘口。
- 日级路径也调用同一入口（在 15:35 Profit Sweep 静默检查之前）。当日盘中挂出的未成交卖单为日单，收盘即失效；被撤也不会损失次日成交机会，反而是重新以收盘价挂出。

**不做的事：** 不改买单 stale 逻辑（T8 涨停保持语义不变）、不改 time-stop 期限、不改费用、不改槽位、不改 `_OPEN_SELL_ORDER_STATUSES` 集合、不写历史数据。本轮不部署。

---

### 8.6 2026-11-19 · 激进模拟盘：足额交易、集中持仓、实缴资金对齐（QH-CAP-20261119）

**目标与证据。** 只针对掘金模拟盘、组 4 / 活跃会话 5；不把真钱账户或别的组纳入改参。目标是让少数持仓能按明确规则使用可动用资金，绝不是承诺扭亏或减小日波动。11-12 至 11-19 收盘总权益从 77,244.80 降至 67,007.59；11-13 至 11-19 的 35 笔已平仓、双边实费完整买入合计 −7,088.82。五天 13,350 条 OPEN/ADD 中 9,736 条先被 10 个并发证券名额拦住，按证券×交易日仅 663 个，其中 655 个当日未报单；不是 9,736 笔可盈利成交。取消冷却涉及 732 条 OPEN 和 2,545 条 ADD（非独立成交），会增加周转、费用及风险，不调低信号门槛。11-19 09:35 首批 8 张真实限价买单实际 36,296；固定权益基准、仍逐笔扣现金时同组 50,889，差额是风险敞口，不是盈利。前收现金＋逐笔实费与持仓对账到分，分钟行情估值独立回放 8 笔数量和 2 个零手数全符。同一材料：`/tmp/qh-capacity.vHwAqI/{stats,sizing}.json`。

**已定的工程口径（先在本地实施）。**

1. 分开“本批真实账户权益”和“剩余可委托现金”。在同一账户派单门内、卖出/对账后、第一笔买单前取得一份可信经纪商账户快照；单票比例基于同批稳定权益（如有合法锁定额只扣一次），现金按可用额和既有委托冻结逐笔消耗。不可借钱、忽略费用/在途委托、跳过 100 股一手、更改 T+1、或将未知资金当零/旧资金放行；不额外留策略现金。若仓位比例生效，ADD 扣已有持仓及未终结敞口，不能挤爆单票上限。现金检查以真实费率/最低佣金等为交易成本，不是固定保留比例。覆盖盘中及日级的正常批次，并核查拒单重试不得绕过额度、槽位与现金；融资、强制凑满和改信号/退出不在范围。收口保留真实原因、下单链接及资金依据，分清“名额已满”和“一手买不起”。
2. **用户终裁：最多 5 只、不设全天单票上限、买入冷却为 0、不额外留策略现金；保留既有利润落袋和执行器。** 只在开盘集中时段分笔，不采用原提议的全天 20%。五日 49 笔实际买单中 23 笔在 09:35–09:37 决策、38 笔在 10:00 前；已完整退出的早段 26 笔双边净 −6,522.01，10:00 起的 9 笔净 −566.81。分数≥0.80 的已平仓也只有 7 笔、合计 −218.43；不能把高分当成首票满仓豁免或收益承诺。冻结执行门槛：既有 09:35 入场窗起至 10:00 前（上海时间）每个证券最多使用**当天该早段可交易现金基数的 1/5 作为新增买入预算**，不是按 20 万本金或每轮重新打折；当首笔仅 1 个信号时也不会用光现金，5 个合格标的可共用全部可用金额。用严格、卖出对账后的可用现金（扣合法占用/费用，非再扣已冻结资金）取首次有效预算，零/未知不可冒充可买基数；若要计入后到的卖出回款，只能依据实际到账，不用预计卖款。首批对各票使用同一基数；本票跨 tick 已成交和仍占用的委托都消耗该早段额度，确认撤销只释放未成交部分；重启、换 worker、ADD 或重试不能给同一票重新发一份预算。10:00 起新合规决策不再受此分笔阈值或固定单票 20% 约束，可投入剩余全部可用现金；09:59 信号晚派/重试不得扩大原预算，日级历史补跑不冒充新买点。示例：若当时可用 128,032.59 元且未发生新收支，单票早段约 25,606.52 元（含费用、整手向下），不是永久上限。11-19 09:35 同批的实际例子：已有两只持仓、可用现金重建 56,988.57。若全天不限且开盘不分笔，首名 002931（限价 45.68）可报 1,200 股，名义额 54,816 即现金的 96.19%；分笔后首名可报 200 股（9,136 元），另两格按原分数和整手可负担性轮到 600408、002463。这是保持当时排序/限价的算量对照，不主张一定成交或盈利。开/加信号阈值 0.52/0.68 暂不改；分时阈值是防首票耗光的执行规则，不是择时胜率结论。后续按前瞻交易日比较集中度、资金利用、周转、双边实费、现金流调整损益和回撤，不以波幅变大验收盈利。缩名额时保留现有 10 只和原入场/退出依据，不主动清仓；超额过渡明确区分存量与新增，原持仓允许正常退出；只要占位≥新上限不得新开或重试开出第 N+1 只。持仓、待成交、不确定、当批占位按证券去重；无冷却≠允许同一未结买单或同一请求重复提交。更新组模板、会话冻结参数、实际动作策略和配置代际（附生效时间），不把今天快照写回旧决策、订单、FIFO 或盘前历史。会话保持运行，不拆断已有持仓。
3. 涨停单占位：不把旧委托假设成已撤销、不撤回 T8 的排队政策（此前 20 分钟普撤导致 43 轮重排）。五日仅一例“已有一张涨停排队且第二张要占最后一格”；同一证券另一天延后约 60 分钟真实成交，扣费赚 96.36。仅分析/影子对照同刻可成交的替代标的，能用已有数据则不新增生产拦截或调度。若无净收益证据，不作为上线项。
   **2026-11-20 盘后用户裁决（取代本条“不上线”结论，见 T8a）**：5 个名额下涨停排队单的占位代价已被实证——11-20 09:47 的 002579（限价 13.39 = 前收 12.17 的 +10.02%）整天一股未成交，直到 15:59 过期，期间占满第 5 个名额、锁住约 32k 现金，其间 1,835 次 OPEN 判定（147 只标的，含 605488 0.875、002242 0.859、000678 0.857、600619 0.843）因 `capacity_blocked` 被拦；10:00 对 002086 的涨停价 ADD（3.75，+9.97%）同样整天未成交。新口径：涨停价买单排队满 30 分钟仍未终结，真实向 broker 撤单；名额与现金仍只在撤单确认后释放（`pending_cancel` 继续占槽），当日同一证券不再买入（OPEN/ADD 均收口为 `limit_up_hold_expired`）。已成交部分、既有 T+1/退出/落袋语义不变；这是对 T8 排队政策的明确修订，不是回退到 20 分钟普撤。
4. **资金已经到掘金；禁止再发入金、出金、下单或人为结算。** 11-19 入金前（已收盘）权益 67,007.59、现金 22,032.59、市值 44,975.00；入金后经纪商权益 173,007.59、现金 128,032.59，市值、10 只持仓、浮亏 −1,474.00 不变，现金及权益各 +106,000。qh 未修正时会话是旧的 67,007.59；Sweep 本金 100,000、高水位 113,026.03、累计已锁与累计提现各 6,000、实际占用 0，当日已结算。**100,000 新本金 + 6,000 原提现利润返投 = 106,000 已到账**；新本金 200,000，不是 206,000，总权益不是 200,000。保留两段真实现金流水、原始历史提现、毛累计已锁/提现 6,000、旧订单/快照。返投单独累计 6,000，净留在场外的提现=毛提现−已返投=0；资金流调整经济损益两边均为 **−26,992.41**（调整前 67,007.59+6,000−100,000；调整后 173,007.59+0−200,000）。相同经济路径下高水位仅随**新增本金**平移至 213,026.03，不让返投重复贡献利润或重复锁定；不虚增/清零已有目标或已提取历史，不动未结提现和执行器。既有 deposit-adjust(106000) 会把本金错写为 206,000，单做 deposit-adjust(100000) 不会处理返投加回；均不满足。禁止 epoch_reset、重建会话、账户资产/持仓手工加钱，以及把收盘后事件回填 11-19 收盘行情快照。用户已确认保留未来原有落袋；结算/风控/展示凡加回场外款处使用对应时点的净外提；以前已结算历史不重复发放（如无新现金流/提款，比等价入金前路径不会多锁钱）。**不变更现有落袋或执行器开关**。
5. 对账操作以账户、会话、明确外部现金变动和稳定事件号为边界；支持只读预演及一次性人可读执行，金额/目标/账号自动带出，不能仅接受调用方随意提供的“到账=true”。真实持仓身份/数量和余额差交叉核验、时段/同账户互斥/未结订单/执行器静默与台账初态检查；重读前置状态、锁与写入覆盖最终提交。应原子提交台账/返投事件、会话资金投影/基准及本次参数收据；不分散多次手工更新。重复或并发应用不能再加任何一元，已应用重跑读回原收据；同号异义或前置不符停止，不擅自纠数。真实券商现金与权益覆盖会话可见值，不在其上再加 106,000。历史权益/收益展示不能因换本金改写旧日或生成资金流伪收益/回撤；看当日账面浮亏不代替资金流调整后累计损益。Spot/日级/对比/风控/资金展示的消费面逐一检查；不能证明覆盖的百分比须明确为未调整或不可比较，不用总本金替换整个历史曲线分母。旧数据迁移须幂等，不影响非目标账号和旧版本读取；不在启动时执行本次现金事件。

**验收和发布顺序（P0 阻断，非 P0 单列）。**

- 独立进程、隔离 DB/模拟 broker 检查同批 8 笔历史限价/两笔零手数（无联网下单）、稳定权益与现金/费额守恒、可买一手边界；同序不同标的/首尾、已有持仓 ADD、成交/部分成交/未终结/超时不确定、拒单和重试、缺权益/确认为零、盘中/日级使用相同口径。验收读回分笔输入、量、名额、订单终态/账本，而非只看调用成功。
- 用独立进程/连接准备真实旧值和 10 持仓、应用事件、退出重开读回组/会话/配置代际、API 资金和策略生效结果。压测相同事件并发及重复执行、启动/刷新/次日普通结算不得重入。旧日快照/FIFO/已提现额不动；取消冷却首个正常机会不阻塞、重复委托仍被挡；超过新上限只因存量可暂时存在，不触发强平。结算在盈亏阈值两侧验证不把 6,000 返投重复加回或锁为新收益。既有账户/策略默认不漂移。
- **agy 仅本地工作，先提交给本会话主评审。** 交付文件清单、可复制复验命令、隔离持久读回、P0/未验项、部署/对账预演及失败停止步骤。不得提前部署、写 qh、实盘演练、合并/重置已有 staged 改动。评审发现 P0 交回 agy 修复、重新独立复评。上线只可使用本节已裁决的 5 只、无全天单票上限、早段分笔、无买入冷却和原落袋政策。评审通过、非交易时段、远端静默且安全前置齐备，才逐步发布；超时先看远端实际镜像/进程，禁止二次盲推。上线先读新进程/接口并确认可兼容旧账，再执行一次受控对账，第三连接读回 broker、台账、事件唯一、组和会话，保留前后差分与安全回退路径；不能撤销真实掘金入金，已记账不得回滚到不识别返投的旧逻辑继续结算。生产当晚不能用假订单验收，下个真实周期的行为单列。任何一处 P0 先停止下一步。

## 9. 任务状态表

| ID | 任务 | 依赖 | 状态 |
|---|---|---|---|
| T1 | mutex 配置链、冻结快照与显式 backfill | - | IMPLEMENTED |
| T2 | 独立信号族计数与 score 审计 | T1 | IMPLEMENTED |
| T3 | 槽位硬约束与跨周期原子化 | - | IMPLEMENTED |
| T4 | dispatch outcome 与精确快照链接 | T3 | IMPLEMENTED |
| T5 | entry thesis 与交易日 time stop | T2、T4 | IMPLEMENTED |
| T6 | 策略/信号族/路由归因与历史 rebuild | T1、T2、T4、T5 | IMPLEMENTED |
| T7 | qh 部署、配置迁移与新进程验收 | T1~T6 | IMPLEMENTED |
| T8 | 涨停价买单保留，避免 stale 撤单重挂 | 09-09 封板实证 | DEPLOYED（排队时限由 T8a 修订） |
| T8a | 涨停排队买单 30 分钟真实撤单、释放名额/现金，当日同证券不再买入 | 11-20 002579/002086 整天占位实证、用户裁决 | DEPLOYED_BOOKED（2026-11-20 23:32，镜像 `q-hunter:20261120-232332-0abed35`；真实涨停排队单的运行验收待下一个出现该场景的交易日） |
| T9 | 盘后观测契约：费用、generation、funnel、风险/E1、schema v2 索引及历史伪 net 清理 | §8.1 | DEPLOYED_VERIFIED |
| T10a | 本地 FIFO 成本/实费归因与原始/组合分数分层分析 | §8.2.1 | VERIFIED：87=58+29；28 个生产卖单守恒；实际 A11 PASS |
| T10b | 反事实卖单状态与持仓后续决策覆盖审计 | §8.2.1 | VERIFIED：新进程全窗口完成；零持仓不成交/收费，缺退出输入明确不可验证 |
| T10c | 冻结窗口新进程复评、持久结果读回与结论修正 | T10a、T10b | VERIFIED：15日原窗口复评已落盘；193笔基线不变；不可恢复历史输入不再阻塞工具修正 |
| T10d | 日常守卫/专项复评双模式 skill | T10c | VERIFIED：独立进程日常默认命令重建同87笔，A11 PASS；不每日六问、不自动调参 |
| T11 | 卖单 stale 撤单（§8.5） | 10-22 / 10-26 两次实证 | CODE_DEPLOYED：10-26 18:17启动的3481c88镜像已有方法；真实盘中触发仍未验收 |
| QH-CAP-20261119 | 激进模拟盘集中持仓（5只/全天不限/冷却0）、早段 09:35~<10:00 单票 1/5 累计预算、稳定权益/逐笔现金分离、严格快照先校后写与实缴资金受控对齐（§8.6） | §8.6 | DEPLOYED_BOOKED_VERIFIED（首个交易日运行另验）：2026-11-20 00:50，隔离包 `q-hunter:20261120-004213-b8ab81b` 的 149 个运行文件逐一核对；组4/会话5 已切至 `gen-0006-021632b8232f9d57`。两项缺字段 P0 已在独立 PostgreSQL 与券商替身复验；真实 qh 本金 200,000.00、可用 128,032.59、权益 173,007.59、经济损益 −26,992.41 均对账。11-19 生效的 100,000 新本金与 6,000 返投仅登记一次（收据 `fe999f90-4a10-473b-afb1-45a2cc165dcb`）；原 10 仓、73 个历史净值及 1,699 笔历史订单不变。未发券商交易或转资；11-20 自然交易的早段/10 点后派单、首个收盘净值与正常落袋尚待实际记录，不以夜间回放代替 |

实施 Agent 每完成一项立即更新状态和实际改动文件；存在阻塞时写 `BLOCKED(原因)`，不得把未验收项写成 DONE。

## 10. 变更记录

| 日期 | 变更 | 结果 |
|---|---|---|
| 2026-08-31 | 新建本实施计划 | 冻结 P0 一次性落地范围、任务顺序、数据契约、即时验收与回滚方式；无长期观察期 |
| 2026-09-01 | T1~T6 编码落地 | mutex 配置链/独立族审计/槽位硬门/dispatch 收口/交易日 time stop/归因 FIFO+rebuild 已写入代码；T7 部署与新进程验收未做 |
| 2026-09-01 | 复评 P0/P1 修复 | broker 失败不再解释为空仓；filled 立即占本批槽；buy retry 进入账户门并检查容量；快照写入失败逐条回退且 finalize 补写；rebuild 单事务提交；mutex 入选键统一；entry_route 按 FIFO buy thesis；time-stop 盘中写回；拒单不再扣本批现金。T7 仍 TODO |
| 2026-09-01 | 第二轮复评修复 | buy retry 使用 EntrySlotGate 行锁+批次预留，strict 刷新失败则禁止买单重试；占槽集合并入 broker `query_orders_strict`；精确 `decision_time` 链接禁止同日回退，先写 dispatch 再建链；finalize 收口非 dict dispatch；历史 thesis 走 `build_entry_thesis` 保留全部 triggered；avoid/无触发分支补 score 审计字段；运行计数写入 daily perf / intraday manifest；同周期 time-stop 压制 ADD 并收口 `time_stop_exit`；`signal_family/entry_route` 按同一 KPI 桶计算。T2–T6 标 PARTIAL，T7 仍 TODO |
| 2026-09-01 | 第三轮复评修复 | `place_buy_order(commit=False)` 与行锁同一事务；filled 投影到本地持仓；ordered-unlinked 持久改写并计数；intraday 审计计数改到 tick finalize；time_stop_exit 计入 DispatchCounters；历史 thesis 贡献表含全部 triggered；删除零调用 remap 死实现。T7 仍 TODO |
| 2026-09-01 | 第四轮复评修复 | retry child 在同一事务补归因；持仓投影按 trade.extra 差额幂等，幂等重放不投影；删除 TypeError commit 回退；通知改到行锁 commit 成功后；ordered_unlinked 回冲 ordered 并写入 daily perf；tick finalize 先归零再写审计/dispatch/slot；行锁内只重载数据库。T7 仍 TODO |
| 2026-09-01 | 第五轮复评修复 | 冻结 `strict_broker_buy_symbols`，锁内与本地 slots 取并集；HOLD tick 读取真实 entry_slot，失败不写健康空集合；新增 blocked outcome `idempotent_replay`；daily 补 `entry_slot.positions` 计数。T7 仍 TODO |
| 2026-09-01 | 第六轮复评修复 | `snapshot_entry_slot_state` 对持仓和订单都走 strict；失败覆盖写 `query_ok=false` 而不保留旧健康值；daily finalize 在 HOLD 主路径写入 slot 计数。T7 仍 TODO |
| 2026-09-01 | 第七轮复评修复 | 异常 tick 归零 `signal_ensemble.*`/`score_audit.*` 并写入空 `entry_dispatch`，避免上一成功 tick 的审计数据挂到当前完成时间。T7 仍 TODO |
| 2026-09-01 | T7 部署中签名列加宽 | mutex 纳入签名后 `codes_hash+params_hash+mutex_hash` 为 192 字符，超出 `strategy_groups.member_signature VARCHAR(128)`，成员更新 500。列改为 VARCHAR(256) 后重部署再继续 mutex 迁移 |
| 2026-09-01 | T7 rebuild extra 脏标记 | SQLAlchemy JSON 原地改 `PaperTrade.extra` 未落库，attribution_v2/entry_thesis 覆盖为 0。改为新 dict + `flag_modified` 后重部署并再次 apply |
| 2026-09-01 | T7 新进程验收 | 镜像 `q-hunter:20260901-163017-14b3645`，网络 `q_hunter_net`，session 5 / group 4。live+frozen ABR=`abr_tick`；归因 apply 784 行 delta=0；08-31 重放 ABR 单族 independent=1 unknown=0；08-07 第 11/12 笔 capacity_blocked。现仓 occupied=11 为历史超限，query_ok=true。未关 session、未改持仓、未动 Profit Sweep |
| 2026-09-01 | 部署后独立复核 | 通过 qh API 读回：live/frozen 三 ABR mutex=`abr_tick`，`abr_mutex_v1`（16:22:02）与 `attribution_v2`（16:37:33，row_count=784，gross/net delta=0）回执持久化；三 dimension 归因可用（`abr_tick` 族聚合 283 笔）；重建后 trade API 可读回 entry_thesis（真实 09-01 决策：3 原始触发→2 独立族，ABR 双策略合并入选）；backfill/rebuild 端点在镜像内注册（GET 405）；当前 0 笔在途/不确定买单，occupied=11 全为历史持仓。T2~T6 状态由 PARTIAL 更新为 IMPLEMENTED；V5 新决策分类活体确认与 V12 首个自然 OPEN/ADD 读回按 §5.2 于下一交易日继续 |
| 2026-09-02 | P0 上线后首个完整交易日盘后验证（mutex live 首日） | 见 `postmarket-verification-20260902.md`。A1~A6 全部 PASS，0 FAIL，无静默失败：score 审计 10/10 笔 audit_ok，三 ABR 均 rule_based；10 笔 OPEN 全部 dispatch=ordered 且链回 trade；槽位自愈实证（前日 11>10 → 当日 11 笔 time-stop 清仓 → 收盘 occupied=10=上限）；signal 守恒 164=139+25；mutex 同族压制 3 笔实测（15106/15108/15110）；11 笔 time-stop 均 holding_trading_days=1、日历 ok。当日 impact 族净实现 -987.98（T+1 承接）。Profit Sweep 未受影响（已结算 09-02）。六问数据不足，未调参 |
| 2026-09-03 | P0 上线后第二个完整交易日盘后验证 | 见 `postmarket-verification-20260903.md`。生产语义全通过：32876 条决策快照 0 静默失败；OPEN/ADD 合法收口（ordered=10 / capacity_blocked=2208 / cooldown=1239 / window_blocked=77）；10/10 新开仓成交且独立族≥2；10 笔 CLOSED round-trip net=+35.00；time-stop 全部交易日口径 htd=1。检查脚本 2 项 FAIL 复核均为脚本口径问题（非生产缺陷）：A5 的 421 条 add 独立族=1 属 add 门槛（min_add 默认 1）合法且被未收口；归因 delta=1.8e-12 在 V9 容差内。Profit Sweep 未受影响（结算 09-03）。六问继续数据不足。检查脚本 2 处口径已修正并重跑 PASS=16/0 FAIL（A5 改按 open/add 各自 min 门槛、归因 delta 加 1e-6 容差） || 2026-09-04 | P0 上线后第三个完整交易日盘后验证 | 见 `postmarket-verification-20260904.md`。PASS=16/0 FAIL：31530 条决策 0 静默失败；OPEN/ADD 合法收口（ordered=12 / capacity=1913 / cooldown=711 / window=25 / load_guard=1）；12 笔 OPEN 独立族均=2；10/10 新开仓成交（2 笔 score≥0.72 的 OPEN 被撤单 600059/002173，reason=0 no_error，非静默失败）；10 笔 CLOSED round-trip net=-29.00（7 impact -820 + 3 dragon_tiger +791）全部 hd=1；累计 CLOSED=20 net=+6.00；attribution 发散 delta=1.8e-12 容差内。Profit Sweep 未受影响（结算 09-04，swept=6000）。六问继续不足（交易日 3/5），无调参裁决 ||| 2026-09-07 | P0 上线后第四个完整交易日盘后验证 | 见 `postmarket-verification-20260907.md`。PASS=16 / FAIL=0：33128 条决策 0 静默失败；OPEN/ADD 合法收口（ordered=16 / window=59 / cooldown=369 / capacity=41 / cash=1 / open_order_exists=3）；7/16 新开仓成交、3 symbol（000428/002909/603696）cancel/expired 后仍占槽位至 finalize（occupied=10 守恒）；9 笔 time-stop 全部 htd=1（buy_date=09-04）；买卖归因闭环 10 笔 net=-991.00（impact -501.78 / sector -201.86 / OAC -193.86 / dragon -93.51 / hidden 0），累计 CLOSED=30 net=-985.00；归因 delta=0。Profit Sweep 未受影响（结算 09-07）。六问：交易日 4/5，问 1 距初步观察门槛差 1 交易日；问 3 分数-净收益方向不一致（NOT_READY） |
| 2026-09-08 | P0 上线后第五个完整交易日盘后验证 | 见 `postmarket-verification-20260908.md`。PASS=16 / FAIL=0：31110 条决策 0 静默失败；5/5 新开仓成交；累计 CLOSED=36、net=-656.00；归因 delta=0；Sweep 未受影响。|
| 2026-09-09 | P0 上线后第六个完整交易日盘后验证 | 见 `postmarket-verification-20260909.md`。PASS=16 / FAIL=0：29833 条决策 0 静默失败；CLOSED=41、net=-1689.00。46 笔买单中 40 cancelled、2 expired 的根因已定位为五只涨停/封板，非参考价冻结、非 P0。|
| 2026-09-09 | T8 部署与新进程验证 | 镜像 `q-hunter:20260909-173157-c69b529`，启动 `2026-09-09T09:38:36Z`，`/health={"status":"ok"}`，容器在 `q_hunter_net`，运行中模块可导入。新买单价等于按前收计算的涨停价时持久化 `limit_up_buy_hold=true`；超过 20 分钟仍未终结的订单读回后写 `open_buy_cancel_reason=limit_up_buy_hold` 并跳过撤单，未标记订单保持原逻辑。真实涨停单读回降为后续盘后观察，不阻断本任务完成。|
| 2026-11-20 | T8a 部署与读回 | 镜像 `q-hunter:20261120-232332-0abed35`（上一版 `20261120-004213-b8ab81b`），容器启动 `2026-11-20T15:36:14Z`、重启 0 次、`/health` ok。部署前远端无在途构建，远端 150 个 app 文件与本地仅差 4 个改动文件和构建元数据，`.env` 哈希前后一致（未读取内容）。部署后 4 个改动文件在容器内哈希与本地逐字一致；容器内读回 `_LIMIT_UP_BUY_HOLD_MAX_AGE=0:30:00`、普通买单 `0:20:00`、`limit_up_hold_expired` 与 `is_limit_up_hold_expired_trade` 可导入。会话 5 持仓 4 只（000519/600103/600838/002086）、权益 171,958.61、现金 41,263.61、代际 `gen-0006-021632b8232f9d57` 均与部署前相同；Sweep 已结算且 `target_swept_match=true`。本地验证：792 项现有测试通过；另用临时测试（已删除，不新增测试文件）覆盖 29/31 分钟涨停单撤单边界、普通单 20 分钟不变、撤单被拒不禁买、10 分钟重试冷却、OPEN/ADD 对已超时撤单证券收口为 `limit_up_hold_expired` 且不下单。未验证：`limit_up_hold_cancel` 要在下一次盘中 tick 才写入 manifest；真实涨停排队单 30 分钟撤单需在出现该场景的交易日读回。 |
| 2026-09-10 | P0 上线后第七个完整交易日盘后验证 | 见 `postmarket-verification-20260910.md`。PASS=16 / FAIL=0：26092 条决策 0 静默失败；OPEN/ADD 合法收口（ordered=7 / cooldown=582 / cash=89 / window=21 / time_stop_exit=1 / price_invalid=1）；6/7 新开仓成交；3 笔 CLOSED（entry 09-09→sell 09-10，hd=1）net=-245.00 与归因双口径一致；累计 CLOSED=44、net=-1934.00；A6 time-stop 卖单 expired 属正常订单终结（000020 仍持仓，ADD 被 time_stop_exit 压制语义正确）。Sweep 未受影响（结算 09-10 完成）。tail actionable 连续 7 交易日=0；六问继续数据不足，无调参裁决 |
| 2026-09-10 | tail 观察门槛裁决口径调整（用户确认） | 采纳「非收敛裁决主线 + 阈值反事实重放挂靠」，否决维持现状：连续 ≥10 个完整交易日 tail `triggered=0` 且 `primary=tail` actionable=0 即 `KEEP_CURRENT`（不预留），条件性关闭问 2/4；后续真实 actionable>0，或离线重放支持并经确认下调阈值后真实触发，则自动重开。`{0.30,0.25,0.20}` 仅挂靠问 1/5 离线重放，不改生产参数且不阻塞关闭。 |
| 2026-09-10 | 问 1/3/5 分级提前裁决（用户确认） | 提前门槛改为完整数据 ≥10 日、CLOSED≥80、四分位每桶≥20、前后窗口方向一致、无单笔极值主导且全约束离线重放完成；满足时可提前收敛，任一项不足或冲突自动回退原 20 日/CLOSED≥100 标准门槛。按 09-10 的 7 日/CLOSED=44 和 5–6 笔/日节奏，预计还需 6–8 个交易日；不通过修改生产参数制造样本。 |
| 2026-09-10 | tail 双轨主轨首次全约束重放 | 新增只读入口 `postmarket_tail_replay.py`，按真实订单终态 + 5 分钟 OHLC 保守反事实成交执行 mutex/独立族、退出优先、T+1、time-stop、槽位、现金、冷却、open-order 与费用。0.30 无触发；0.25 actionable=8 全 capacity_blocked；0.20 actionable=19，仅 1 笔成交闭环，扣费净收益 -9.6083。初始持仓及基线期末持仓精确一致；基线现金差 722.1697 元已定位为 broker 交易费用未逐单持久化（108 笔成交、Sweep effective_delta=0、标准费用估算 736.5150 元、残差 -14.3454 元），精确费用仍不可回放，故结果严格保持 OBSERVATIONAL_ONLY；证据含逐决策收口与模拟订单生命周期，SHA-256=`967838e077b0a99e4d23e158ce7600e31df9c1fc4b729ff26443a1a9612023d1`。 |
| 2026-09-12 | T9 本地编码 | 已写入费用状态/费用缺失净收益保护、session/decision/trade generation、日级 funnel 与风险状态、A7~A11/E1 检查和 `rebuild_postmarket_index.py`。未部署、未重建历史索引、未执行历史费用回填；首个真实新决策/成交/退出和跨代持仓仍须读回验收。 |
| 2026-09-12 | T9 部署、历史伪 net 清理与运行时阻断 | 部署镜像 `q-hunter:20260912-121124-86fe375`，新进程 health=ok。首次迁移因 `paper_trades_v2.extra` 是 JSON 而非 JSONB 启动失败，脚本已自动回滚且事务未写入；修正显式 `JSON↔JSONB` 转换并在远端 rollback 事务中验证命中 346 行后重部署。持久读回：346 行历史 `net_pnl` 已清空且 `extra.net_pnl_contract_v2` 保留旧值/失效原因，346 行 gross 保留，违规 net=0，`paper_trade_attribution.net_pnl_share` 非空=0；新进程 trade API 读回 276 个 sell gross 有值、net=0、fee_status=missing。原始证据重建 schema v2 index：closed_lots=265、eligible_closed_lots=0、分桶守恒=true，故历史费用/代际不足明确阻断净收益裁决。qh→Windows bridge `192.168.100.188:4400` 曾 TCP/HTTP 超时（health 30s，ICMP 无回包），后于 13:30 恢复并读回 health=ok/StockDB available。 |
| 2026-09-12 | 非交易日 stale 误报修正与最终部署 | 实测 09-12 为 scheduler `standby_non_trading_day`，旧 runtime overview 仅按钟表时间把 active session 标为 stale；已改为仅 scheduler phase=`intraday_active` 时判 stale，部署镜像 `q-hunter:20260912-133608-f60323e`。新进程 health=ok，bridge/account/terminal=ok、session status=ok、stale ids=[]。当前 session 5 的 generation/risk/funnel 仍为空，符合未发生自然 tick 的事实；不回填历史，待下一个交易日首个自然 tick 后读回 A7/A9/A10 与新订单费用状态。 |
| 2026-09-11 | P0 上线后第八个完整交易日盘后验证 | 见 `postmarket-verification-20260911.md`。PASS=16 / FAIL=0：25641 条决策 0 静默失败；OPEN/ADD 合法收口（ordered=4 / cooldown=594 / window=17，cash_blocked=0）；4 笔新开仓全部成交（primary 全 dragon_tiger）。7 笔 CLOSED（entry 09-09/09-10→sell 09-11，hd=1×6+hd=2×1）net=-3245.00 与归因双口径一致；累计 CLOSED=51、net=-5179.00；000020 time-stop expired 卖单今日重新处置成交，A6 端到端闭环。Sweep 未受影响（结算 09-11 完成）。tail triggered 连续 8 交易日=0（非收敛裁决还差 2 日）；问 1/3 提前门槛约还需 5 交易日（CLOSED 51/80），逐笔口径 Spearman=-0.2406 但前后半窗方向不一致，提前裁决一致性条件不满足；无调参裁决 |
| 2026-09-14 | T9 首个自然 tick 与盘后验收 | 见 `postmarket-verification-20260914.md`。镜像 `q-hunter:20260912-133608-f60323e` 的独立进程在真实交易日持久写入 generation、risk_state、entry_funnel 与订单费用状态；完整 DecisionSnapshot=21,942，检查器以全量源+重建 schema v2 index 重跑为 PASS=22/FAIL=0/WARN=2。642 actionable 全部合法收口，generation unknown=0，funnel 与独立重算一致；当日 12 个真实成交均为 actual 费用。WARN 均为已冻结语义：`max_loss_budget=0` 时 risk_budget 接线为 not_verified；4 个 CLOSED 卖出尚缺买卖两端费用、eligible CLOSED=0，因此 T9 数据契约验收完成，但 Phase 3 净收益/调参裁决继续 NOT_READY，不启用风险预算、不回填费用、不改参数。 |
| 2026-09-15（补做于 09-16） | P0 上线后第九个完整交易日盘后验证 | 见 `postmarket-verification-20260915.md`。PASS=22 / FAIL=0 / WARN=3（其中 A9 为补执行时点假象，有效 WARN=2）：23063 条决策、706 actionable 全部合法收口，静默失败=0；A1 ABR 全 rule_based、unknown=0；A6 真实 time-stop 卖单 3 笔均有 holding_trading_days=1 与 calendar_source=gm_provider；A10 全 session 与 706 条 actionable 同代 gen-0001-7c1c862d6bcdde9c。A9 初判为「脚本未覆盖 by_date」已证伪撤回：`latest.trade_date` 实测即 2026-09-15，脚本 L633-636 判定通过，三项守恒（by_action_outcome / actionable=706 / unique_opportunity=10）全部对齐；真因是补执行时点落在 09-16 盘中，`last_intraday_tick_at=2026-09-16T02:12:47Z` 已把 `latest` 滚动为 2026-09-16，脚本从实时 API 重读 manifest 时 `latest.trade_date != --date`。改用采集时点本地 session.json 复跑同一逻辑，A9 判定为 PASS；脚本该判定为正确设计，不改脚本，只须修正补执行采集时点。A8 filled=12 全 actual 但 stamp_duty/transfer_fee/total_fee=null、realized_fee_coverage=null，故 eligible CLOSED=0、total_eligible_net_pnl=0。累计 9 个完整数据日，tail 连续 9 日 triggered=0 且 actionable=0（距连续 10 日条件性 KEEP_CURRENT 差 1 日）；问 1/3/5/6 因无扣费净收益全部 NOT_READY。本轮裁决 NOT_READY_OR_CONFLICTING，未改动任何参数、配置、部署或迁移。 |
| 2026-09-16 | P0 上线后第十个完整交易日盘后验证 | 见 `postmarket-verification-20260916.md`。PASS=23 / FAIL=0 / WARN=2（均 `max_loss_budget=0` 与费用已冻结语义）：23,347 条决策、795 actionable 全部合法收口（ordered=5 / cooldown=772 / window_blocked=18），静默失败=0；A1 ABR 全 rule_based、unknown=0；A6 真实 time-stop 卖单 1 笔（002487，hd=1，calendar=gm_provider）；A9 funnel 三项守恒对齐（actionable=795/795、unique_opportunity=12/12）；A10 全 session 与 795 条 actionable 同代 gen-0001-7c1c862d6bcdde9c。当日 9 笔成交（4 sell filled 合计 gross +265.00 + 4 buy filled + 1 buy expired，003026 expired 收口完整非静默失败）；归因 delta≈0。**问 2/4 达非收敛门槛：tail 连续 10 个完整交易日（09-02~09-16）raw_triggered=0 且 primary=tail actionable=0，裁决 `KEEP_CURRENT`（条件性，不为 tail 预留槽位/现金）**，依据为连续零触发流水 + 09-10 阈值反事实表（0.30 无触发 / 0.25 actionable=8 全 capacity_blocked / 0.20 actionable=19 仅 1 笔成交净收益 -9.61）+ `tail_volume_ratio` 分母到 14:50 的结构性错配口径说明；重开条件按既定口径。A8 filled=8 全 actual 但 `realized_fee_coverage=null`，全部 528 笔 sell `net_pnl=null` → 281 个 CLOSED lot `fee_complete=false`、eligible_closed_lots=0；盘后截图与 bridge 同单复核后按下一行更正：bridge 原始订单有真实手续费，当前为费用字段映射及双边合并缺陷。问 1/3/5/6 继续 NOT_READY：CLOSED 58/80 差 22 笔且净收益口径全阻断。本轮总裁决 NOT_READY_OR_CONFLICTING，未改动参数、配置、部署或迁移；Sweep 未受影响（结算 09-16 完成，high-water 113,026.03，pending/inflight=0）。 |

| 2026-09-16 | 费用来源与 58 样本完整核验 | 用户提供 Windows 掘金终端同批委托截图后，直接从运行中 bridge 按 9 个 client_order_id 查询原始订单：`filled_commission` 与终端“手续费”逐笔完全一致（买入成交 5.00×4；卖出 9.8833 / 8.8887 / 8.8572 / 9.9341；过期单 0），但同一响应的 execution report `commission=0`；掘金官方文档定义前者为一笔委托已成交部分的累计手续费。由此证实费用真实存在且生产规范化链误取零值，撤回“纸面零费用”“bridge 不提供费用”的判断并禁止 `confirmed_zero`。进一步核验现有 58 个 P0 后有 score 的 CLOSED lot：58/58 均为完整一买一卖，无拆分或跨 lot；gross 58/58 等于价差×数量且未扣费用，因此当前样本净收益只需逐笔扣除买卖两单手续费，不引入 FIFO 分摊。对涉及的 116 个订单逐笔查询，买端可读 40/58、卖端可读 36/58、两端同时可读 **19/58（32.76%）**；21 笔仅买端、17 笔仅卖端、1 笔两端均无。完整样本分布 09-07=7、09-14=8、09-15=4，费用合计 263.835211，gross=-743.00，net=-1006.835210。证据 `raw/20260916-session-5/fee-recovery-audit.json`。此次仅只读验证并修正文档，未改代码、未部署、未写历史数据。 |

| 2026-09-16 | 终端交易导出补齐历史费用 | 用户提供 `docs/data/交易数据_20260731_20260915.csv` 后完成全量只读匹配。该文件含 580 条交易记录，费用 580/580 非空且大于 0，`net_amount=amount-fee` 580/580 精确成立。对现有 58 个有 score 的 CLOSED lot 涉及的 116 个订单，以本地交易日+标的+方向+数量+成交均价（容差 0.001）联合匹配：112 个唯一命中、0 个歧义；4 个未命中均为导出截止日后的 09-16 卖单，已有 bridge 实测费用。72 个 bridge/导出重叠订单手续费 72/72 完全一致，导出补齐 bridge 缺失的 40 个订单（成交日 09-04=20、09-09=9、09-11=11），故完整净收益样本由 19/58 提升为 **58/58**。54 个导出内完整 round-trip 以买卖 `net_amount` 直接相加复核，与 `gross-双边fee` 54/54 在 0.001 内一致；其余 4 个为 09-16 平仓，使用已与终端截图逐笔一致的 bridge 卖单费用。58 笔 gross=-5,735.00、手续费合计=805.411791、net=-6,540.411791、净盈利 14 笔。证据 `raw/20260916-session-5/fee-recovery-with-terminal-export-audit.json`（SHA-256 `f4fcb9343ae584ff180ee6947a7822e3c72daacbdde2448b3f1baeac917bf92f`）。裁决：历史费用不可恢复阻断解除，但仍未达到 80 笔提前档；生产映射仍须修复。本轮未回填数据库、未重建生产索引、未部署。 |

| 2026-09-16 | 费用修复实施口径（编码前裁决） | 不修改 Windows bridge：现有 `/orders/query` 已稳定返回 `raw_order.filled_commission`，本轮只修改 q-hunter。①将 `filled_commission` 按掘金“已成手续费”语义归一化为订单 `execution_fees.total_fee`，不得再被成交回报 `commission=0` 覆盖；`PaperTrade.commission` 兼容列优先写订单总手续费。②卖单成交后复用归因链同一套 FIFO entry allocation，按实际消费数量分摊买单总手续费，并与本卖单总手续费合并；只有 sell fee、全部被消费 buy fee 和数量覆盖均完整时才写 `realized_fee_coverage=full_lifecycle`、`realized_pnl_fee_total` 和 `net_pnl`，任一缺失继续保留 net=null，禁止静默按零。③历史 58 笔不写生产数据库，由累计索引显式读取 `fee-recovery-with-terminal-export-audit.json` 覆盖层；覆盖层须校验 lot_key 唯一、fee_complete=true、源文件哈希，并在索引记录来源。④明日起新成交走生产费用链，盘后 Skill 每日携带历史覆盖层全量重建索引；58 笔作为固定基线持续累计，达到 CLOSED≥80 且四分位每桶≥20 后立即进入 Phase 4，不重新从 0 计数。部署范围仅 q-hunter；若现网响应不再含 `raw_order.filled_commission`，停止部署并由用户处理 Windows bridge。 |

| 2026-09-16 | P0 样本门槛与 generation 口径纠偏 | 重建 schema v3 索引时发现旧实现把 `generation_relation=same` 作为 eligible 硬门，导致已恢复费用的 58 个 P0 后有 score lot 中仅 12 个入选，另外 46 个因 generation 元数据在 09-12 才上线而永久标 unknown；这与 09-10 已确认的“P0 后 CLOSED≥80、四分位每桶≥20”门槛冲突。部署时间线已确认：P0 于 09-01 上线，09-02 起进入完整观察；09-09 T8 仅增加涨停买单保持，不改 impact 分数/阈值/mutex/槽位；09-12 T9 只增加费用、generation/funnel/risk 审计字段并清理伪 net，不改策略参数。因此裁决：费用完整且有 entry_score 的 58 笔全部计入 CLOSED≥80 与分桶基线；索引同时单列 `same_generation_eligible_closed_lots=12`、`generation_unknown_eligible_closed_lots=46` 保留证据等级。09-14 后已有 generation 的新样本不得跨 generation 混算；若 generation 变化，必须分层报告并重新判断前后窗一致性。不得因元数据晚于 P0 上线而把已验证 P0 样本从 58 重置为 12。 |

| 2026-09-16 | 费用修复部署与过渡持仓回填授权 | 用户明确授权在 q-hunter 新镜像部署后，仅对当前 4 个真实持仓对应的部署前买单 `paper_trades_v2.id IN (15300,15301,15302,15304)` 回填已从现网 bridge 逐单读回的累计手续费（均 5.00 元）。执行前须再次校验 trade id、provider order id、symbol、filled quantity 与 bridge 一致并保存前快照；只更新 `commission` 兼容列、`extra.execution_fees` 和回填审计标记，不改仓位、现金、gross/net PnL、订单状态、session、Sweep 或策略参数；提交后由独立进程读回四行以及账户现金/持仓守恒。任一对不上则事务回滚。此回填只解决 09-16→09-17 的部署过渡持仓，后续自然订单由生产费用链自动持久化。 |

| 2026-09-16 | 费用修复部署与独立进程验收 | 用户明确授权后部署镜像 `q-hunter:20260916-203425-6e0575a`；容器 `q_hunter_app` started=`2026-09-16T13:02:15Z`、status=running、network=`q_hunter_net`、`/health={"status":"ok"}`，启动日志无异常。新进程直接查询现网 bridge 并运行新归一化代码，4 个 09-16 卖单累计总手续费逐笔读回 8.888660 / 9.934100 / 8.857200 / 9.883280，`commission_component=null`，证明未再读取成交回报零值。经用户另行授权，对当前四个真实持仓的部署前买单 15300/15301/15302/15304 做一次性事务回填：bridge identity 与数量 4/4 一致、手续费均 5.00；提交后独立 DB 进程与真实 trades API 均读回 4/4 `status=actual,total_fee=5,commission=5`，session cash=65440.69994698602 和持仓数量/成本前后完全一致，gross/net/order_status/price 未变。API 证据 `transition-open-buy-fees-api-readback.json`（SHA-256 `19a66d59ac8c763a498af4d34ba3be1ece959a332f136d41b3606d3207ddf8ac`）；其余证据为 `transition-open-buy-fees-before.json`（SHA-256 `4df7855a6a04c1aeef7124e1a9bdd94bed21217d5c192091572fccf3e60d579f`）、`transition-open-buy-fees-write-result.json`（`23e46897868a62d8f6d97e404d67f021d82c3cdd67aebd431e3e4047f6b958d0`）、`transition-open-buy-fees-after.json`（`3b446e861b15e92d60e02a5a88c6fedb1d229f72603344b96219e887590de1e2`）。历史 58 笔未写生产数据库，继续由只读恢复层进入 schema v3 累计索引。 |

| 2026-09-16 | StockDB UTF-8 解码故障根因分析 | bridge `gmtrade_bridge/main.py:2091` 使用 `decode("utf-8-sig")` 解码 StockDB.exe HTTP 返回；StockDB.exe 是 Windows 本地应用，以 GBK 编码返回数据（首位字节 0x9b/0x98/0x91 为中文 GBK 多字节起始符，在 UTF-8 非法）。解码直接抛 `UnicodeDecodeError`，被 2096 行 `except Exception` 捕获后返回 503，导致日线、股本、板块等所有 StockDB 查询不可用。q-hunter 触发熔断降级至 Sina/GM。修复方案：将 bridge 2091 行 `decode("utf-8-sig")` 改为 `decode("gbk", errors="replace")`。Bridge 在 Windows 服务器上，需本地修改后部署。 |

| 2026-09-17 | P0 上线后第十一个完整交易日盘后验证 | 见 `postmarket-verification-20260917.md`。PASS=23 / FAIL=0 / WARN=1（`risk_budget_enforcement=not_verified` 声明性）：23,290 条决策、396 actionable 全部合法收口（ordered=2 / cooldown=382 / window_blocked=12），静默失败=0；A9 funnel 三项守恒（actionable=396/396、unique_opportunity=9/9）；A10 全部同代。当日 6 笔成交（2 buy + 4 sell，均 filled），4 个卖出 lot 全部 `realized_fee_coverage=full_lifecycle` 费用完整——**09-16 部署的费用修复链首次自然成熟生产样本，索引 production_full_lifecycle=4**。当日已实现净收益 -80.14。tail 连续 11 日零触发，问 2/4 维持条件性 `KEEP_CURRENT`。eligible CLOSED 62/80（恢复层 58 + 生产 4）差 18 笔、四分位最小桶 15/20 差 5 笔，问 1/3/5 维持 NOT_READY。环境事件：提交 `0ee4534` 曾删除 `docs/data/交易数据_20260731_20260915.csv` 导致索引重建失败，已从 git 历史恢复且 SHA-256 与恢复层登记一致（`9cc30d69…`）；该文件为恢复层固定依赖，观察期内不得删除。Sweep 未受影响（结算 09-17 完成，pending/inflight=0）。未改动参数、配置、部署或迁移。 |
| 2026-09-18 | P0 上线后第十二个完整交易日盘后验证 | 见 `postmarket-verification-20260918.md`。PASS=24 / FAIL=0 / WARN=1（`risk_budget_enforcement=not_verified` 声明性）：23,597 条决策、1012 actionable 全部合法收口（ordered=10 / cooldown=782 / window_blocked=25 / cash_blocked=37 / capacity_blocked=158），静默失败=0；A9 funnel 三项守恒（actionable=1012/1012、unique_opportunity=22/22）；A10 全部同代 gen-0001-7c1c862d6bcdde9c。当日 12 笔成交（8 buy filled + 2 buy expired + 2 sell filled），开仓活跃度回升至 8 只新股建仓；2 个卖出 lot（600103 dragon_tiger / 002584 impact_sweep_recovery，均为 09-17 买入）全部 `realized_fee_coverage=full_lifecycle`，生产费用链连续第三日自然成熟，production_full_lifecycle=6、eligible CLOSED 62→64。当日已实现净收益 -494.83。A6 当日 1 笔真实 time-stop 卖单（002584，holding_trading_days 与 calendar_source 完整）。tail 连续 12 日零触发，问 2/4 维持条件性 `KEEP_CURRENT`。eligible CLOSED 64/80 差 16 笔、四分位 16/16/16/16 最小桶差 4，问 1/3/5 维持 NOT_READY。Sweep 未受影响（结算 09-18 完成，high-water 113,026.03，pending/inflight=0）。未改动参数、配置、部署或迁移。 |
| 2026-09-21 | P0 上线后第十三个完整交易日盘后验证 | 见 `postmarket-verification-20260921.md`。PASS=24 / FAIL=0 / WARN=1（`risk_budget_enforcement=not_verified` 声明性，同前）：21,696 条决策、604 actionable 全部合法收口（ordered=10 / cooldown=564 / window_blocked=17 / time_stop_exit=13），静默失败=0；A9 funnel 三项守恒（actionable=604/604、unique_opportunity=14/14）；A10 全部同代 gen-0001-7c1c862d6bcdde9c。当日 18 笔成交：6 buy filled + 3 buy cancelled + 1 buy expired + 7 sell filled + 1 sell expired；为 09-02 以来单日最大卖出自然成熟日：7 个卖出 lot 全部 `realized_fee_coverage=full_lifecycle`（09-16 部署费用修复链连续四日自然成熟），production_full_lifecycle 6→13，eligible CLOSED 64→**71**。当日已实现 net +943.41（7 笔 CLOSED 含双边佣金，600127 贡献 +851.38 为单笔主力）。A6 当日 4 笔真实 time-stop 卖单（600110/601208/603626/600105，holding_trading_days 与 calendar_source 完整）。tail 连续 13 日零触发，问 2/4 维持条件性 `KEEP_CURRENT`。eligible CLOSED 71/80 差 9 笔、四分位 18/18/18/17 最小桶差 3 笔，问 1/3/5 仍未达提前门槛（按本周成熟速度 6→7→7 lot，预计还需 ~1-2 个交易日到 80）。Sweep 未受影响（结算 09-21 完成，high-water 113,026.03，pending/inflight=0）。决策导出兼容大文件：容器内 gzip 传输 1m22s 完成（直接 60MB JSON 管道 300s 超时截断）。未改动参数、配置、部署或迁移。 |
| 2026-09-22 | P0 上线后第十四个完整交易日盘后验证 | 见 `postmarket-verification-20260922.md`。PASS=24 / FAIL=0 / WARN=1（`risk_budget_enforcement=not_verified` 声明性，同前）：20,407 条决策、841 actionable 全部合法收口（ordered=9 / cooldown=740 / cash_blocked=71 / window_blocked=19 / price_invalid=2），静默失败=0；A9 funnel 三项守恒（actionable=841/841、unique_opportunity=22/22）；A10 全部同代 gen-0001-7c1c862d6bcdde9c。当日 15 笔成交（9 buy + 6 sell 全 filled），6 个卖出 lot（601218 拆 09-18 1400 股 + 09-21 100 股两 lot）全部 `realized_fee_coverage=full_lifecycle`，production_full_lifecycle 13→20、eligible CLOSED 71→**78**。当日已实现 net -348.20（601218 拆单 -385.16/-27.51 合计 -412.67）。**索引重建脚本缺陷修复**：`rebuild_postmarket_index.py` `_fifo_lots` 对整笔卖单拆分多 lot 时原样重复写整笔 gross/net/fee，本轮 601218 双倍扣 -412.67；已改为按数量比例分摊（1400/1500、100/1500），修复后 total_eligible_net_pnl 由 -6,932.84 校正为 -6,520.17，恢复层 58 与 SHA 不受影响，仅改本地重建脚本未动线上。tail 连续 14 日零触发，问 2/4 维持条件性 `KEEP_CURRENT`。eligible CLOSED 78/80 差 2 笔、四分位 20/19/20/19 最小桶差 1，问 1/3/5 仍未达提前门槛（按本日偏好新增 7 lot，预计 1-2 个交易日达标）。Sweep 未受影响（结算 09-22 完成，high-water 113,026.03，pending/inflight=0）。未改动参数、配置、部署或迁移。 |
| 2026-09-23 | P0 上线后第十五个完整交易日，首次跨越提前样本数量门槛 | 见 `postmarket-verification-20260923.md` 与 `postmarket-optimization-analysis-20260923.md`。全决策 22,899 条，1,927 actionable 全部合法收口，静默失败=0；PASS=24 / FAIL=0 / WARN=1（风险预算执行接线未验证）。当日 9 个卖单全部生产 full_lifecycle，净额 -313.38；累计费用完整有分数 CLOSED **87/80**（历史恢复 58 + 生产 29），四分位 22/22/22/21、同代/元数据未知/跨代=41/46/0，完整原始证据日 15/10，故提前档**数量条件首次满足**。只读时序 tail 重放 09-03~09-23：初始仓位与前日快照一致，但当前阈值基线与期末持久现金/权益差约 1,326.35 元（历史 broker 费用未逐单精确分配，粗估后仍有 1.39 元残差）；0.25 假设收益 -82.36、0.20 假设期末权益差 +624.09（含未平仓浮动与 4 笔真实交易被挤占），且反事实卖出印花税使用 0.001 估值而非现金差分析采用的 0.0005。重放 `OBSERVATIONAL_ONLY`，不满足精确费用/资源链闭环；分数四分位净均值不单调、全样本 Spearman≈+0.012、前后半窗均为负。裁决问 1/3/5 `NOT_READY_OR_CONFLICTING`，不据此下调 tail 阈值或修改参数；问 2/4 连续 15 日无真实 tail actionable，维持条件性 `KEEP_CURRENT`。标准档尚差 5 个完整证据日与 13 个 CLOSED lot。Sweep 09-23 已结算，无参数/部署/迁移更改。|
| 2026-09-23 | tail 历史触发计数纠错（完整决策源复核） | 逐日扫描 09-03~09-23 全部 DecisionSnapshot 的 `hunt_signals.status` 发现 **09-17 14:53 CST，decision 2326084 / 002045 的 tail 信号真实 triggered=1**（量比 0.338854≥0.33），但只有 1 个独立族、OPEN 需 2 族，故合法 `final_action=hold`，无派单；全窗口 `primary=tail` actionable 仍为 0。撤回 09-17 后各日报告/§10 行中的“连续 11~15 日 triggered=0”表述：真正连续零触发的窗口为 09-03~09-16（10 个完整原始证据日；此前 09-16 行写的“09-02~09-16 连续 10 日”起点有误），该窗口已使问 2/4 达到原定条件性 `KEEP_CURRENT`；09-17 的单次非 actionable 触发打断后续连续零触发流水，但**没有触发已约定的重开条件**（真实 actionable>0 或获批降阈值后真实触发），故条件性不预留裁决维持，并单列触发异常、不把“触发”偷换成“actionable”。09-18~09-23 四个完整证据日再次零触发。原始证据不覆盖。|
| 2026-09-23 夜 | 调参可行性一次性审计（等精确缺口） | 见 `postmarket-optimization-analysis-20260923.md` 新增复核段。旧终端 CSV 精确匹配 122 笔（费 850.640386），生产实费 67 笔（438.145223），193 笔中 189 笔有真实费用；仅缺 09-16 四笔卖单（15296~15299）。现网 bridge 的这四笔为 filled_quantity=0/无 filled_commission 的旧格式占位，不能假定零费用。读回只读重放后基线现金差从 1326.348850 减至 37.563241；用已在 189/189 笔真实费用样本验证的费率估算四笔恰约 37.563240、残差 0.000001，但必须以原始终端导出取代估算后才可宣布对账闭环。起/终仓位精确匹配，`baseline_cash_reconciled=false`；0.20 场景仍含四笔真实交易挤占和 1100 股未平仓，无可上线调参裁决。只请用户补 09-16 全日交易/资金流水一次；其余日不重导，不变更生产。|
| 2026-09-23 夜 | 一次性调参可行性审计终结 | 用户 09-16 原始归档 8 笔成交 + 终端同屏截图 8 笔及手续费四笔逐单唯一匹配；屏显卖费 9.93/8.86/8.89/9.88 元（总 37.56 元，精度 0.01），补完 193/193 笔实际费。只读重放原件 `postmarket-evidence/replay/tail-threshold-fee-audit-20260923-v3.json`：期末仓位及 193 笔唯一 ID 一致，现金差 +0.003241、权益差 +0.004034，均在终端显示分位精度内；原费用/现金阻断闭合。0.20 的相对权益 +669.092525 含 4 笔真实交易挤占、1100 股未平仓及估计反事实费，不可当已实现 alpha；分数真实净额仍无可靠单调性。证据裁决 `NOT_READY_OR_CONFLICTING`、执行 `KEEP_CURRENT`，**本轮调参尝试结案**；非自动延续至 20 日/100 笔，也不继续索取费用文件。只维持常规 P0 结构巡检和本节所列条件性重开。|

| 2026-10-12 | P0 后第二十个完整交易日盘后验证 | 见 `postmarket-verification-20261012.md`。初检 23/1/1 已被 10-13 冻结证据复核 **PASS=21 / FAIL=3 / WARN=1** 覆盖（A1 分类缺口、A2 卖单错链、A6 错位审计）：22,385 条决策、693 actionable 全部合法收口（cooldown=657 / window_blocked=26 / load_guard_blocked=4 / ordered=5 / price_invalid=1），静默失败=0；A9 funnel 三项守恒（actionable=693/693、unique_opportunity=18/18）；A10 全部同代 gen-0001-7c1c862d6bcdde9c。当日 11 笔成交（5 buy + 6 sell 全 filled），6 个卖出 lot 全部 `realized_fee_coverage=full_lifecycle`，production_full_lifecycle 66→81；归因 daily 双口径一致（gross=+1,771.00 / net=+1,687.91 = 6 笔卖单合计）。**FAIL 项 A1**：5 条决策 `score_method=eastmoney_financial_event_v1` 落 `unknown`（根因见 §8.3 D1，本轮已修复本地代码、未部署）。**D2**：退出路径 `linked_trade_id` 回填污染买入侧决策，已选 C 并本地验证；**D3** RA 日期引号错误已真实上游确认并本地修复（§8.3）。用户 10-13 最新指令禁止部署。数量门槛全部达成：完整原始证据日 20/20、费用完整有分数 CLOSED 133/133、四分位 34/33/33/33；按 §8.2 与 §8.2.1「数量达标本身不触发调参」，问 1/3/5 维持 `NOT_READY_OR_CONFLICTING`、问 2/4 维持条件性 `KEEP_CURRENT`。Sweep 已结算（high-water 113,026.03、已扫出 6,000、pending/inflight=0）。未改参数、未部署、未迁移。|
| 2026-09-30 | P0 后第十九个完整交易日盘后验证（含 09-24/09-28/09-29 三日补录） | 见 `postmarket-verification-20260930.md`。四日合计 87,157 条决策、A2 静默失败均 0；09-30 当日 PASS=24/FAIL=0/WARN=1（A7 声明性）。当日 10 buy（1 expired）+7 sell 全 filled，7 个卖出 lot 全为生产 full_lifecycle、net=-379.61；累计费用完整有分数 CLOSED **124/124**（历史恢复 58 + 生产 66），四分位 31/31/31/31、同代/元数据未知/跨代=78/46/0，完整原始证据日 19/20（仅差 1 完整日，09-25 中秋休市不计）。**补录揭示新证据**：09-28 14:54 完整决策 2464651/603396 tail 信号量比 0.440≥0.33、独立族=2 达 OPEN 门槛、`final_action=open`，但 dispatch `capacity_blocked`（占槽 10/10）未派单；随后两日 603396 由 39.20 跌至 35.28→33.50（-14.6%），系问 2/4 首例真实可执行 tail 被占槽挤出的样本，但后续大跌反证「不预留」方向正确，裁决维持条件性 `KEEP_CURRENT` 且把此前「无 tail 触发」的表述修正为「09-17 触发 HOLD + 09-28 真实可执行被容量拦截」。09-25 中秋休市、26/27 周末无数据。Sweep 09-30 已结算（high-water 113,026.03，pending/inflight=0，已提 6,000）。未改参数/配置/部署/迁移。|
| 2026-10-13 | P0 后第二十一个完整交易日盘后验证 | 见 `postmarket-verification-20261013.md`。PASS=23 / FAIL=1 / WARN=1：22,295 条决策、588 个 OPEN/ADD 全部合法收口，静默失败=0、卖单错链=0。A1 FAIL 是 11 条 `eastmoney_financial_event_v1` 仍为 unknown；它们写于 15:36–16:00 旧进程日级任务，新镜像 `q-hunter:20261013-172145-ad102ab` 17:45 才启动。运行中进程把该分类读回为 `rule_based`，但重启后没有新决策，D1/D3 生产决策路径未验收；D2 读路径已把 time-stop `15488` 读回真实入场，旧写入 `2559796→15488` 仍在且写路径未验收。当日 4 个成交卖单 net=-1,480.97，全为生产 full_lifecycle；累计费用完整有分数 CLOSED 137（恢复 58 + 生产 85），四分位 35/34/34/34。tail 可执行=0，不重开六问、不调参。Sweep 已结算。本轮验证未改参数、未迁移。|

| 2026-10-14 | P0 后第二十二个完整交易日盘后验证 | 见 `postmarket-verification-20261014.md`。PASS=23 / FAIL=0 / WARN=1（`risk_budget_enforcement=not_verified` 声明性）：24,051 条决策、3,831 个 OPEN/ADD 全部合法收口（capacity_blocked=3,314 / cooldown=402 / window_blocked=102 / ordered=10 / load_guard_blocked=3），静默失败=0、错误链接=0；A9 漏斗三项守恒（actionable=3,831/3,831、unique_opportunity=181/181）；A10 全部同代 gen-0001-7c1c862d6bcdde9c。当日 15 笔委托（10 buy filled + 5 sell filled，全部 `intraday_exit_signal`，无 time-stop 卖单），5 个卖出 lot 全为生产 `full_lifecycle`、净额 +148.87；累计费用完整有分数 CLOSED 137→**142**（恢复 58 + 生产 90），四分位 36/35/36/35，完整原始证据日 19（另 3 个缺 session.json 的补录日）。**10-13 遗留三项缺陷首次取得重启后新写入证据**：D1 生产验收通过（21 条 `announcement_event` 决策全 `rule_based`、unknown=0，10-13 的 A1 FAIL 闭环）；D3 生产验收通过（`ra.provider_ok=1 / raw_rows=1359 / injected=1359 / persisted_readback=1359`，PF injected=20）；D2 写入路径部分验收（今日 5 笔真实卖单无任何决策行 `linked_trade_id` 指向它们，买入侧决策未被抢占；运行镜像内卖单链接调用点已删除），但 time-stop 写路径仍无真实样本、未验收，历史错链 `2559796→15488` 按裁决不迁移。**本轮工具修正**：`rebuild_postmarket_index.py` 的 FIFO 守恒审计原用固定 0.01 元容差比较「全精度重算」与「生产 `round(avg_cost,4)` 成本基准」，在卖单 15498（700 股）误报不守恒（残差 0.019966）；改为按 `0.00005×qty+0.005`（净额另 +0.01）建模上界，全量 89 笔卖单最大残差 0.019966 全部在界内、生产 89/89 公式自洽；修正只改审计阈值不改任何计算口径，历史 eligible 净额一字未变（-13,548.68 + 当日 148.89 = -13,399.79），故不触发六问专项复评，同步更新 SKILL.md A11 口径避免文档漂移。tail `primary` 可执行=0，问 1/3/5 维持 `NOT_READY_OR_CONFLICTING`、问 2/4 维持条件性 `KEEP_CURRENT`。Sweep 已结算（high-water 113,026.03、已扫出 6,000、pending/inflight=0）。未改参数、未部署、未迁移。|
| 2026-10-15 | P0 后第二十三个完整交易日盘后验证（数据源全断日） | 见 `postmarket-verification-20261015.md`。PASS=19 / FAIL=1 / WARN=1 / SKIP=1。唯一 FAIL 是 `entry_slot.query_ok=false / failed_stage=positions`，为 bridge 不可达下**正确的 fail-closed**（occupied=null 而非 0），非代码回归；WARN 仍是 `risk_budget_enforcement=not_verified` 声明项。**gmtrade bridge（192.168.100.188:4400）自 09:31:29 CST 起完全不可达并持续至收盘后**（失败条数是时点值：初检约 641，17:26 复核 701 且仍在增加；ping 2 发 0 收、复测 HTTP=000），BaoStock 15:59:40 起持续 `登录失败 10002007`；当日 **0 买 0 卖**，决策快照由 10-14 的 24,051 条降至 490 条（10 持仓 × 49 tick，tick 由每分钟退化为约 5 分钟）。**X1**：`strict 持仓同步失败` 自 15:00 起持续；日级任务 15:40 启动后未完成，`last_daily_executed_at` 仍为 10-14；`sweep/status` 顶层是 `unknown / bridge_account_snapshot_unavailable`，子状态才是 `settlement=blocked / settlement_missing_after_1545` 与 `request_gate=daily_worker_not_finished`（21600 秒只是超时上限，不证明届时一定退出）；两台上游同时不可用、本机外网正常，具体环节待现场确认。**X2（P0 静默失败，本轮关键新证据）**：卖出路径把「broker 查询失败」压成「确认 0 可售」——`_step_initial_reconcile` 用非 strict `sync_positions()`（其 docstring 明示 fail-closed 须走 `sync_positions_strict`）在 bridge 失败时返回空列表 → `bridge_positions_by_symbol={}` → `int(broker_position.get("sellable_quantity") or 0)` 把未知压成 0 → `summarize_sellable_quantity` 判 `reason=broker_no_sellable_qty` → 跳过卖单。当日 368 条 `time_stop skipped`（8 符号 × 46 tick，`holding_days=1`、`broker_sellable_qty=0`）。日志 `threshold=4` 是组级策略不是生效阈值；只读 SQL 确认这 8 笔买单 `extra.entry_thesis.effective_horizon_days=1`。另 2 只 `dragon_tiger` horizon=5 未到期，静默跳过是代码路径推断。11:29 有决策但无跳过日志，原因未证明。bridge 全断时下单大概率也会失败，这是推断，当天没有卖单提交回执，缺陷实质是**状态语义被篡改 + 部分故障下会真实不执行退出**（买入侧同日已按 `entry slot strict refresh failed / retry buy fail-closed` 正确 fail-closed，退出侧无对应保护）。同型未改全：`int(... or 0)` 共 4 处（intraday 1913/2050、daily 1210/1290）+ 非 strict 同步 2 处（daily 309/355）。**X3**：490 条 exit 决策 `detail` 无 `dispatch` 字段，退出侧静默失败无法从全量决策源检出。**X4**：当日权益/市值读回均为 10-14 陈旧快照（`account_snapshot_at=2026-10-14T07:56:50Z`），10-15 真实经济状态未知，输出 `NOT_EVALUABLE`。索引重建 371 closed / 142 eligible（历史恢复 58 + 生产 84）、净额 -13,399.79 与 10-14 逐项相同，仅 `raw_complete_days` 19→20；A11 一致性、归因守恒（delta≈-5.5e-12）通过。tail 可执行=0，问 1/3/5 维持 `NOT_READY_OR_CONFLICTING`、问 2/4 维持条件性 `KEEP_CURRENT`。未改参数、未改生产代码、未部署、未迁移；唯一本地改动是 `postmarket_check.py` HTTP 默认超时 15s→90s（bridge 不可达时 `/positions` 需 30s、`/sweep/status` 需 60s），判定逻辑未改。X2/X3 修复方案与 X1 现场确认已列入报告待裁决，未实施。|
| 2026-10-16 | P0 后第二十四个完整交易日盘后验证（2026-10-19 补做） | 见 `postmarket-verification-20261016.md`。PASS=24 / FAIL=0 / WARN=2（`risk_budget_enforcement=not_verified` + 补做固有 A9：manifest 已滚动，本地无 10-16 的 `latest`）。23,380 条决策、3,956 个 OPEN/ADD 全部合法收口，静默失败=0、错误链接=0；A2x 124 条 exit/reduce 全部带 `dispatch`，是**退出侧 dispatch 写入首次可见日**（10-14 及以前 exit 决策无该字段）。21 笔委托（10 buy filled + `#15532 600869` cancelled + 10 sell filled），10 个 CLOSED lot 全为生产 `full_lifecycle`、净额 **-2,892.30**（gross -2,776.00）。**10-15 X2 执行缺口闭环**：10-15 因「broker 查询失败被压成确认 0 可售」而未卖出的 8 只到期持仓（000595/603867/600072/603859/600558/603668/002591/001386），本日按正常路径全部成交，`holding_trading_days=2`、`effective_horizon_days=1`、`entry_buy_trade_id` 逐笔命中同 symbol 真实买单。A9 用 `by_date["2026-10-16"]` 交叉核对 `decision_count=23380/23380`、`ordered_filled_count=10`、`ordered_filled_quantity=7600`。该目录无 `session.json` 快照（manifest 已滚动），索引标 `complete=false`；容器日志已滚动，本日结论全部基于决策快照与成交记录。tail actionable=0，问 1/3/5 维持 `NOT_READY_OR_CONFLICTING`、问 2/4 维持条件性 `KEEP_CURRENT`。未改参数、未部署、未迁移。|
| 2026-10-19 | P0 后第二十五个完整交易日盘后验证 + 三个缺失交易日补做 | 见 `postmarket-verification-20261019.md`。PASS=25 / FAIL=0 / WARN=1（仅 `risk_budget_enforcement=not_verified`）。22,055 条决策；OPEN/ADD 1,755（`ordered=10`/`cooldown=148`/`capacity_blocked=1500`/`window_blocked=93`/`position_sync_failed=4`）与 EXIT/REDUCE 220（`no_sellable_qty=172`/`position_sync_failed=30`/`ordered=10`/`open_order_exists=8`）全部合法收口，静默失败=0、错误链接=0、未收口=0；A9 漏斗三项守恒（actionable=1755/1755、unique_opportunity=158/158、decision_count=22055）。**10-15 的 X2/X3 两个 P0 缺陷生产验收通过**：卖出侧 outcome 正确区分 `position_sync_failed/broker_query_failed`（30）与 `no_sellable_qty/bought_today_t_plus_1`（171）+ `no_position`（1）；exit/reduce 220/220 带 `detail.dispatch`；`broker_position_sell_inputs` 在 `query_ok=False` 时返回 `broker_sellable_qty=None`；容器内实测 bridge `/account` 持仓行确实带 `available_now`（今日买入 400 股 → `available=400`、`available_now=0`），`normalize_bridge_position` 优先使用它。`_step_initial_reconcile` 已改走 strict 同步。**X1（P1 可用性）bridge 09:31:07–09:45 故障**（`get_account_snapshot` 502 + `get_trading_dates`/`get_quote_snapshot` read timeout 约 42 条），到期持仓延迟 16–22 分钟于 09:46–09:52 成交；fail-closed 正确（14 条 strict 同步失败 + 39 条 time_stop skip，分布在 09:30:59/09:38:59/09:43:59/09:44:59 四个 tick，均标 `detail_reason=broker_query_failed`），决策侧 3 个 tick 各 10 条 exit `position_sync_failed` + 09:43 4 条 open `position_sync_failed`，无静默失败；故障根因需现场确认。**X2（P2 可观测性）** `paper_trading_intraday.py:2057` 日志模板把 `reason=no_sellable_qty` 写死为字面量，真实原因在 `detail_reason`，导致 `grep reason=` 会把 39 条 broker 查询失败误读为 T+1 不可售；决策层不受影响。**X3（观察项）** 无触发信号时 `final_score=0` 直接落进 `exit_threshold=0.18`（600785 自 10:00 起 52 次、600470 47 次、600727 37 次，其余 7 只集中在 14:08–14:10 与 15:00），全部被 T+1 收口、当日无误卖，本轮不作裁决。**X4（数据链路）** 当日 `daily_bars` 全部走 Sina 兜底（`stockdb_today_rows=0`、`stockdb_append_hit=0`、`sina_fallback=1311`、`preload_missing=0`），市值派生覆盖 3,044/3,044，主流程无影响，记录为链路状态。当日 10 个 CLOSED lot 全为生产 `full_lifecycle`、净额 **-1,462.96**（gross -1,347.00）；9 笔 time-stop 卖单 `effective_horizon_days=1`、`entry_buy_trade_id` 逐笔命中。**补做 10-16/10-09/10-08 三个缺失交易日**：10-16 PASS=24/FAIL=0；10-09 FAIL=2（A1：2 条 `eastmoney_financial_event_v1` 记为 unknown（600256/600521），与 10-12/10-13 同源、10-14 已修复闭环；A2x：369 条 exit 决策无 `dispatch`，属当时代码版本未写入，非静默失败）；10-08 FAIL=1（同型 A2x 449 条）。三项 FAIL 均已在后续版本闭环，**非当前运行回归**。累计索引 closed 371→**391**、eligible 142→**168**（补做恢复 16 个 lot 的 primary/score 分层）、生产 `full_lifecycle` 90→**110**、`total_eligible_net_pnl=-16,067.14`、`lot_accounting_matches_persisted_sells=true`；原始证据目录 27 个（完整 21 / 不完整 6）；历史恢复层 58/58 完整、沿用登记哈希。tail actionable=0，问 1/3/5 维持 `NOT_READY_OR_CONFLICTING`、问 2/4 维持条件性 `KEEP_CURRENT`。待裁决项：X2 日志文案、X3 语义确认、X1 现场根因、X4 落库时序。未改参数、未部署、未迁移。|
| 2026-10-19 | X2 修复：time-stop 跳过日志文案 | `paper_trading_intraday.py` 的日志模板把 `reason=no_sellable_qty` 硬编码为字面量，真实原因打印在 `detail_reason`，导致按 `reason=` 统计会把 broker 查询失败（`detail_reason=broker_query_failed`）误读成「当日买入 T+1 不可售」。模板改为 `reason=%s` 并传 `sellable_summary["reason"]`；决策层 `detail.dispatch.outcome` 与 `reason_detail` 原本就正确，本次只修文案层，不改变任何判定语义。 |
| 2026-10-19 | X3 修复：评估不完整不得派发弱信号退出 | 见 §3.7。`signal_aggregator` 无触发分支原先用占位 `norm_score=0.0` 直接与 `exit_threshold` 比较，把「未评估」当成「无信号」。新增 `unevaluated_hunt_codes` 入参与 `evaluate_symbol_strategies(expected_strategy_codes=...)`；盘中在降载剖除前捕获全集，daily 传组配置全集。用 10-19 真实快照重放 220 条 exit/reduce：**全部由 `exit` 降为 `hold`**（220 条每条都有策略被降载剖除，故即使排除 MISSING_DATA 也是 0 条）。既有 pytest 110 passed / 6 failed，与 `git stash` 干净基线的失败集合完全一致，非本轮引入。 |
| 2026-10-19 | 降载与盘中事件数据两个独立问题登记（用户裁决：接受现状，另查根因） | 见 §3.8。P1 降载根因：分钟线链路无缓存 + 每 tick 全量拉取（`realtime_market.get_minute_bars` 与 `gm_provider.get_minute_bars` 均无缓存，每次 HTTP 到 bridge）；10-19 tick 耗时 p50=52.6s / max=445.3s，逼近 `load_overrun_ratio=1.20` 对应 deadline。P2 盘中事件数据为空：`announcement_event` 返回 `MISSING_DATA` 19,517 条，reason 全部为「事件 provider 返回空」。两项均待独立排查，本轮不修，不作为阻塞项。 |
| 2026-10-19 | 未决项登记：弱信号退出与入场持有期口径冲突 | 弱信号退出不参考入场 `effective_horizon_days`（§3.5），与 time-stop 的持有期口径相反。反例：600721 / 600354 / 002430 入场 thesis 均为 `effective_horizon_days=5`，time-stop 会等满 5 个交易日，而弱信号路径在持有 1 日时就卖出。用户裁决本轮不处理，单独评估。 |
| 2026-10-19 | 后续核查清单（交付独立核查） | 见 `postmarket-followup-checklist-20261019.md`。汇总 8 项已发现但未解决的问题，每项含背景、已确认事实（文件行号 + 量化证据）、未确认事项、建议核查方法、验收标准与边界：**R1** 盘中 tick 降载根因与优化（P1）、**R2** 盘中事件数据为空（P2）、**R3** 弱信号退出与入场持有期口径冲突（P2）、**R4** 既有 6 个 pytest 失败（P2）、**R5** `sellable_quantity or 0` 残留清理（P3）、**R6** 历史证据目录 6 个不完整（P3）、**R7** X3 修复后长期影响（观察项）、**R8** tail replay 脚本未同步新参数（P3）。附「本轮已完成、无需重复核查」对照表（X1/X4 用户已确认、X2/X3 已修复部署、10-15 两个 P0 已验收、10-15 执行缺口已闭环、索引已重建）。 |

| 2026-10-20 上午 | 盘后跟进核查清单 R1–R8 处置（R2/R4/R5/R8 修复，R1/R3/R6/R7 分析） | 见 `postmarket-evidence/checklist-20261019-conclusions.md` 与清单内各条「本轮结论」。**R2 已修复**（commit `c3ab0e5`）：`FactorContext.event_source_loaded` 区分「事件源失败」与「该标的当日无公告」，盘中按标的级四项全满足置位，日级以 `market_events_ok` 同口径；三层验证（因子层 missing→0.0 / 策略层 missing_data→not_triggered / 聚合层 unevaluated_hunt_codes 变空、verdict hold→exit）。**R4 已修复**：全量套件 22 failed / 663 passed → **685 passed**，逐条均为测试断言过期（E1/E2/E3/G1 mutex 旧契约、score_normalization key 分支、attribution status、retry EntrySlotGate、time_stop 交易日口径），`git archive HEAD~1` 干净基线同为 22 failed。**R5 已清理**（commit `6ae298c`）：9 处 `sellable_quantity or 0` 中 8 处消费点清理、保留 `helpers.py:920` 边界契约。**R8 已修复**（commit `7a872aa`）：tail 回放补传 `unevaluated_hunt_codes`，仍 `OBSERVATIONAL_ONLY`。**R1 分析完成**：容器实测候选池 200 只时 `minute_bars(freq=5)` 无缓存、每 tick 全量拉取 **26.2s**，设计按 5 分钟 bar bucket 的 TTL 缓存（稳态 26.2s→~0），语义漂移评估为可忽略；属热路径变更，须非交易时段实现（盘中未改代码）。**R3 建议维持现状**（两条路径语义互补，见 §3.7 复评建议），待用户裁决。**R7 分析完成**：扫描 27 个历史目录、共 4,881 条 exit/reduce，`raw_triggered_hunt_count > 0` 恒为 0。**R6 分析完成**（含 10-20 自我更正）：`trades.json` 实为**会话级累计快照**（10-19 目录的 1,253 条覆盖 08-03~10-19），B 组（10-08/10-09/10-16）sha 相同是补做时重导同一累计快照，非「错误单日副本」；历史交易未丢失、索引按 trade id 去重，聚合总量不受影响，仅「按目录日期分层归因」不可用，属取证可重现性问题。建议证据导出改为按日冻结，待用户裁决。本轮 R2/R4/R5/R8 仅本地提交，**未部署**（盘中禁止）。 |

| 2026-10-20 盘中 | R1 根因更正 + 实现 minute_bars bucket 缓存与 tick 分阶段回显 | **根因更正**：10-20 生产日志熔断 reason 全为 `deadline_reserved_for_orders`、`deadline_ratio` 仅 0.880~0.918（阈值 1.20 = 72s），触发项是 `partial_evaluation` 而非 overrun；早前版本的「deadline 约 45s」「单 tick 稳超 deadline」「分钟线摊薄 0.26s/tick」均按实测更正。**新发现**：`min_candidate_budget=100` 使自适应预算无法收敛（估算 60 只被 `_clamp_budget` 抬回 100），`_restore_ewma_from_manifest` 在上一 tick partial 时丢弃自适应依据，半开探测预算 200 > 闭合态 100 → 熔断在 closed/open/half_open 间震荡。**已实现**：`realtime_market.get_minute_bars` 按 `epoch//300` bucket 缓存（只缓存成功结果、命中返回副本、bucket 翻转整体失效）；manifest 新增 `minute_bars_cache` 与 `intraday_perf`（step1~step9 + `loop.snapshot/daily_bars/minute_bars/events/evaluate`）。**验证**：`replay/r1-cache-verify.py`（同 bucket 5 次调用真实拉取 1 次；200 只 × 5 tick 真实拉取 1000→200 = 26.20s→5.24s/tick），全量测试 685 passed。**未部署**（盘中禁止部署）。**待裁决**：分钟线缓存单独不足以消除 partial（100 只仍 59.3~65.9s > 可用 49.3s），需在「下调 `min_candidate_budget`（100→~60）」「提高 `interval`（60→90s）」「先部署回显、按真实分阶段数据再压 per-symbol 成本」之间取一；半开探测预算大于闭合态预算是否一并修亦待裁决。 |

| 2026-10-20 盘后 | P0 后第二十六个完整交易日盘后验证（X3 修复首个生效日） | 见 `postmarket-verification-20261020.md`。PASS=25 / FAIL=0 / WARN=1 / SKIP=0（唯一 WARN 仍是 `risk_budget_enforcement=not_verified`）。20,702 条决策；OPEN/ADD 2,636（`ordered=10`/`capacity_blocked=1822`/`cooldown=731`/`window_blocked=73`）全部合法收口，静默失败=0、错误链接=0；A9 漏斗三项守恒（actionable=2636/2636、unique_opportunity=188/188）；A10 全部同代 `gen-0001-7c1c862d6bcdde9c`。当日 20 笔委托（8 buy filled + 2 buy expired + 10 sell filled），10 个卖出 lot 全部生产 `full_lifecycle`、净额 **+527.67**；`production_full_lifecycle` 110→120、eligible CLOSED 168→178、closed 391→401，`total_eligible_net_pnl` -16,067.14→**-15,539.46**。A6 当日 9 笔真实 time-stop 卖单（entry_buy_trade_id 命中 10-19 买单 15554–15562，htd=1、calendar=gm_provider）。Sweep 未受影响（结算 10-20，high-water 113,026.03，pending/inflight=0）。**X1（P1，本轮新发现，待裁决）**：当日 10 笔卖单全部无 `final_action=exit/reduce` 行（分布 hold 13051 / block_new_entry 5015 / open 2378 / add 258，exit/reduce=0），退出派单写在 228 条 `detail.dispatch.action="exit"` 行上并覆盖全部 10 个卖单 trade_id，但 A2x 因只看 `final_action` 而**空集通过**；10 条 `linked_trade_id` 全为 open+buy，卖单无一条被链接。机制：X3 修复使 `signal_aggregator.py:694-718` 在 `has_position` 且存在未评估策略时返回 HOLD，而 time-stop（`paper_trading_intraday.py:1971-1977`）与 avoid 触发（`:1917-1928`）仍把持仓送入 `exit_signals` 下单，`close_exit_dispatch`（`paper_trading_helpers.py:1546-1571`）按 §8.4 只链接 `final_action∈{exit,reduce}` 的行、且该 decision_time 已有行时不新建 → 派单被合并进 HOLD/block_new_entry 行。对照 10-19（X3 未生效）有 220 条 exit 行、10 条带链接。修复方向需先更新本节再实现。**X2（观察项）**：R2 事件源修复（`c3ab0e5`）不在当日运行镜像中，`announcement_event` 当日仍 `MISSING_DATA` 11,949 条；其生效后 `unevaluated_hunt_codes` 收窄，与 X3 的 HOLD 降级触发面存在交叉影响，10-21 实测确认。**X3（观察项）**：当日盘中镜像 tag `q-hunter:20261019-224258-ca04c5b` 实际含 `6c61b8e`（10-19 23:08 提交）的 X3 修复，`deploy_remote.sh:91` 用 `git rev-parse --short HEAD` 打 tag 且不检查脏工作区 → tag 不能标识实际运行代码；收盘后新镜像 `4b8c4fb` 为 HEAD 构建。**X4（观察项）**：当日 `load_shed_applied=false`、`disabled_data_lanes=[]`、无策略被剖除，`partial_evaluation=true` 由 `deadline_reserved_for_orders` 触发（candidates 1320→budget 200、`deadline_ratio=0.871`）；即当日评估不完整全部来自 MISSING_DATA 而非降载。本轮未改参数、未部署、未迁移。 |

| 2026-10-20 晚 | R9/X1 裁决落地（路径 b，未部署） | 用户授权自主选择推荐项。**采纳路径 b**：`close_exit_dispatch` 真实下单（ordered/submission_unknown）落在非 exit/reduce 行时改写该行 `final_action` 并写 `linked_trade_id`，dispatch 记录 `original_final_action`；blocked outcome 不改写；精确 decision_time 命中不变（10-12 错链防护不变）。否决 (a)（aggregator 对 time-stop 返回 EXIT 会与 X3 HOLD 降级分支冲突、把期限规则伪装成聚合结论）与纯 (c)（只改检查口径保留生产语义债）。改动：`paper_trading_helpers.close_exit_dispatch`（改写+链接+original）、`paper_trading_snapshot.merge_decision_snapshot_extra`（final_action 非 None 时覆写命中行）。验证：`replay/r9-exit-dispatch-verify.py` 四场景断言全过（hold+ordered→改写链接；blocked→不改写不链接；无行→新建；已是 exit→只补链接）；全量 pytest 685 passed。配套：A2x 防空集反向追溯已落地（10-20/10-19 回放 PASS）；SKILL O4 更新为部署后首日验收。**未部署**（待非交易时段）。历史数据不回填；10-20 起新卖单适用新契约。 |
| 2026-10-21（补做于 10-22） | P0 后第二十七个完整交易日盘后验证 | 见 `postmarket-verification-20261021.md`。决策路径检查 PASS；A9 WARN 是补做时 manifest 已滚动的预期结果，不是当日生产故障。实时槽位/权益读数不能当成 10-21 收盘状态。8 笔卖单全部追溯到 exit 行并带 `original_final_action`，O4 首日契约成立。当日没有占位 0.0 弱信号退出。未改参数、未部署、未迁移。 |
| 2026-10-22 | 盘后验证（10-26订正） | 当日脚本25/0/1与缓存尚未部署是历史事实，10-26缓存已上线。O2原P0定性撤销：165条弱信号退出意图不因未满horizon违反批准政策，T+1拦截正常。O4结案。详情见已订正报告，实际策略未改。 |
| 2026-10-26 | 人工撤单与 002912 time-stop 卖单收口 | 盘中 002912 卖单 15640（限价 26.38）在价格回落至 25.43 后持续未成交，132 个 tick 被 `open_sell_exists` 挡住退出；该未终态订单同时会让 15:35 的 Profit Sweep 结算因 `local_open_orders` 被跳过。用户授权后 POST bridge `/orders/cancel`：bridge `order_status` 由 1 → 5，本地 15640 → `cancelled`；下一 tick 重挂 15655，25.28 成交 300 股，`net_pnl=597.82`，持仓 10→9，`order-silence` 由 `local_open_orders` 恢复 `silent=true`。本轮不部署。 |
| 2026-10-26 | T11 卖单 stale 撤单编码落地（§8.5，当时未部署；晚间状态订正见末尾） | 新增 `_OPEN_SELL_CANCEL_*` 常量、`_is_stale_open_sell_price`、`_to_optional_float`（helpers），新增 `OrderReconcilerService.cancel_stale_open_sells` / `_maybe_cancel_stale_open_sell` / `_current_best_ask` 与 `_align_datetime_axis`（reconciler），在 intraday `step7.exits_and_reduces` 与 daily `_step_execute_exits_and_reduces` 入口调用。守卫：仅未终态卖单、排除 `submission_unknown`/`bridge_error`、`pending_cancel` 不重入、≥15 分钟、同单 10 分钟频控、行情取不到不撤、仅当限价高于当前卖一才撤；撤单成功只置 `pending_cancel` 交给既有 reconcile 收敛。回显：time-stop manifest 新增 `stale_sell_cancel{cancelled_count,min_age_seconds,retry_cooldown_seconds}`，daily perf 新增 `stale_sell_cancelled`。验证：新增 `tests/test_stale_open_sell_cancel.py` 36 项（含撤单 → pending_cancel → reconcile 收敛 → open map 清空的端到端链路），全套 722 PASS；`tests/test_paper_service_layering.py` 18 PASS。编码时未部署。本轮结束时只读核对现网为 `q-hunter:20261026-175152-3481c88`（18:17:54启动），独立进程读回 `OrderReconcilerService.cancel_stale_open_sells` 可调用：代码已部署，真实盘中触发未验证；本轮没有执行该部署或撤单。 |
| 2026-10-26 | 盘后报告复核订正及基础数据里程碑 | 原X1/O2 P0误卖定性撤销：002792/15626净亏661.98真实，但10-20已批准维持全量未触发弱信号退出，horizon不是最低持有期。另复现关键输入错误：bridge有最新价无昨收、未补Sina缓存，raw/hfq混拼使gap从正常−2.19%变−68.35%。169/199是前次答复转述错误，原输出与自动A9x一致为178/179唯一盘中时点含未评估（99.44%），不是调度partial比例。缓存17153/26179命中有效，不套固定miss基线；旧预取全部失败误报PASS、失败原因丢失、日志期限不实分别修正。原v4 closed=432、eligible=209、net=-16781.44保留；v5单列实现未知，不伪造旧代码版本。实施、验证和部署状态统一见§3.9。 |
