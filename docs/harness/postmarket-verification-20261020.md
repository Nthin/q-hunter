# 2026-10-20 盘后验证（session 5，P0 后第二十六个完整交易日）

结构 **PASS=25 / FAIL=0 / WARN=1 / SKIP=0**（检查脚本口径）。唯一 WARN 仍是 `max_loss_budget=0` 下风险预算执行接线未验证的声明项。

但本轮有一项**脚本未覆盖的实质缺口**：当日 10 笔卖单全部落地，却**没有任何一条决策的 `final_action` 是 exit/reduce**，A2x 因此以 `exit/reduce=0` 静默通过。见 X1。

本轮不重开六问、不提出参数候选、不做任何写操作（未改生产代码、未部署、未迁移、未改参数）。

## 部署与运行版本（先确认口径）

| 项 | 值 |
|---|---|
| 当日盘中运行的镜像 | `q-hunter:20261019-224258-ca04c5b`（创建 2026-10-19 22:54 CST） |
| 当日收盘后新部署 | `q-hunter:20261020-155559-4b8c4fb`，容器 started 2026-10-20T08:15:41Z（16:15 CST），**未参与当日交易** |
| 配置代际 | `gen-0001-7c1c862d6bcdde9c`（与 10-19 相同，09-14 生效） |
| 最后一 tick / 日级任务 | tick 06:59:12Z（14:59:12 CST）、daily 07:00:00Z（15:00 CST） |

盘中镜像的 tag 为 `ca04c5b`，但当日决策含 X3 修复签名（`detail.unevaluated_hunt_codes`、reason「评估不完整…弱信号退出不适用」），而 `git show ca04c5b:app/domain/strategies/signal_aggregator.py` 不含该分支（该分支由 `6c61b8e` 于 10-19 23:08 引入）。即**当日镜像由脏工作区构建，tag 指向的提交并非实际运行的代码**。见 X3。

## 检查结果与当日原始证据

| 检查 | 结果 | 当日原始证据 |
|---|---|---|
| A1 审计 | PASS | 20,702 条决策；ABR 非 `rule_based`=0；`unknown` 合计=0、`audit_ok` 异常=0；`score_audit.unknown_triggered=0` |
| A2 开仓侧全量派单 | PASS | open/add=2,636：`ordered=10`、`capacity_blocked=1822`、`cooldown=731`、`window_blocked=73`；静默失败=0、错误链接=0；10 条链接全部为同 session/symbol 真实买单（8 filled + 2 expired） |
| A2x 退出侧全量派单 | **脚本 PASS，实际不可评估** | `exit/reduce=0`、`outcomes={}`、未收口=0。当日 10 笔卖单真实存在，退出派单写在 228 条 `detail.dispatch.action="exit"` 行上（覆盖全部 10 个卖单 trade_id），但无一条落在 `final_action∈{exit,reduce}` 的行 → A2x 空集通过。见 X1 |
| A3/A4 槽位与计数 | PASS | `query_ok=true`、occupied=10=max、positions=8、`open_or_uncertain=2`；raw=153=independent 143+mutex_suppressed 10 |
| A5 mutex | PASS | 20,702 条快照无同族该压未压；无独立族低于门槛仍 OPEN/ADD |
| A6 time-stop | PASS | 日历 status=ok / `gm_provider` / coverage=true / skipped=false；9 笔 time-stop 卖单逐笔命中同 session/symbol 真实买单（entry_buy_trade_id=15554–15562，全部 10-19 09:58 买入）、`exit_trade_id`=自身、`holding_trading_days=1`、`effective_horizon_days=1` |
| A7 风险 | PASS + 声明 WARN | disabled；baseline=100,000、equity=86,510.65、budget=0、triggered=false；`enforcement=not_verified` |
| A8 费用 | PASS | 当日 filled=18（8 buy filled + 10 sell filled）全部 `fee_status=actual`；10 笔 CLOSED 全部 `production_full_lifecycle`，双边实费齐全 |
| A9 全局漏斗 | PASS | 持久化与决策重算逐项一致，`actionable=2636/2636`、`unique_opportunity=188/188` |
| A10 行为代际 | PASS | 2,636 条 actionable 全为 `gen-0001-7c1c862d6bcdde9c`，与 session 指纹一致 |
| A11 索引一致 | PASS | schema v4；closed=401、eligible=178；bucket_sum=quartile_sum=178；`lot_accounting=true`、`hashes=true` |
| 归因守恒 | PASS | gross delta=-1.8e-12、net delta=-1.8e-12；未归因 340（无触发 90 + 无 FIFO 买批次 250） |
| E1 经济 | NOT_EVALUABLE | 未配置经济阈值；`cash_flow_adjustment=not_available`，只有未调整口径（-13.49%） |
| Sweep | PASS | `ledger=enabled`、`last_settled_trade_date=2026-10-20`、high-water 113,026.03、swept/withdrawn 6,000、pending/inflight=0 |

## 本轮新增异常

### X1（P1，可验证性 / 语义标注）全部卖出决策不再带 `final_action=exit/reduce`，A2x 空集通过

**已确认事实**（当日 `decisions.json` 20,702 条 + `trades.json`）：

- 当日 `final_action` 分布：`hold=13051`、`block_new_entry=5015`、`open=2378`、`add=258`，**exit/reduce=0**。
- 当日真实卖出 10 笔（9 笔 `intraday_time_stop` + 1 笔 `intraday_exit_signal`），全部 filled。
- 228 条决策的 `detail.dispatch.action="exit"`，其中带 `trade_id` 的覆盖全部 10 个卖单 id：`15563,15564,15565,15566,15567,15568,15569,15570,15571,15581`。
- 当日 `linked_trade_id` 非空的决策仅 10 条，全部是 **open + buy**（8 filled + 2 expired）。**10 笔卖单没有任何一条决策行通过 `linked_trade_id` 指向它们。**
- 对照 10-19（X3 未生效）：`exit=220`，其中 10 条带 `linked_trade_id`（即当日 10 笔卖单）。

**机制**（逐段读代码确认）：

1. `app/domain/strategies/signal_aggregator.py:694-718`：无触发且 `has_position` 时，若存在未评估策略（`missing_data_hunts ∪ unevaluated_hunt_codes` 非空）→ `verdict=HOLD`（X3 修复分支）；否则才按 `0.0 <= exit_threshold` 判 EXIT。
2. `app/services/paper_trading_intraday.py:1917-1928`：`verdict==BLOCK_NEW_ENTRY 且 avoid_hits` 的持仓被加入 `state.exit_signals`（002531 即此路径：`liquidity_toxicity_alert` 触发）；`:1971-1977`：time-stop 命中的持仓被补入 `state.exit_signals`。
3. `:2056-2242` 的卖出循环照常下单，然后调 `_close_intraday_sell_dispatch(..., action="exit", ...)`。
4. `app/services/paper_trading_helpers.py:1546-1571`：`close_exit_dispatch` 按精确 `decision_time` 找已存在的决策行；找到且其 `final_action ∉ {exit,reduce}` 时把 `link_id` 置 None，并只 `merge_decision_snapshot_extra` 写入 `dispatch`（`final_action` 传 None 保持原值）；只有「该 decision_time 无任何行」时才新建 exit/reduce 行。

因此：aggregator 因 X3 分支返回 HOLD → 该 tick 的行已是 HOLD → 卖单派单被合并进 HOLD 行，既不链接卖单也不产生 exit 行。002531 同理落在 `block_new_entry` 行。

**与方案文档的关系**：方案 §8.4（`paper-trading-order-behavior-correction-plan-20260831.md:938`）明文规定「只按精确 `decision_time` 链接到 `final_action` 为 exit/reduce 的行」。该设计假定「退出决策一定有 exit/reduce 行」，X3 修复使这个前提在 time-stop / avoid 退出路径上不再成立。

**影响**：

- A2x 的 PASS 是空集通过，不能作为「退出侧派单已收口」的证据；当日退出侧实际未被验证。
- 卖单 → 决策的审计链只能经 `detail.dispatch.trade_id` 追溯，`linked_trade_id` 通道失效。
- 决策的 `final_action` 与实际动作不符（HOLD / block_new_entry 而行的是 exit 单）。

**未验证事项**：修复方向（让 aggregator 对 time-stop 命中项仍返回 EXIT / 让 `close_exit_dispatch` 在真实下单时改写该行 `final_action` / 或只扩展检查脚本口径）尚未评估副作用，需先更新方案再定。

### X2（观察项）R2 的事件源修复不在当日运行版本中，生产仍见 `announcement_event` MISSING_DATA

- 当日 `hunt_missing_data` 计数：`announcement_event=11,949`、`impact_sweep_recovery/liquidity_crash_recovery/intraday_execution_follow` 各 1,586、`sector_leader_diffusion=1,294`、`main_money_flow=1,284`（10-19 对应 14,212 / 2,140×3 / 1,293 / 1,273）。
- 该修复（`c3ab0e5`）已在仓库、且已包含在 16:15 部署的新镜像中，但**不在当日盘中运行的镜像里**。清单把 R2 标为「已修复并验证 ✅」属本地验证，生产回显待 10-21 验收。
- **连带影响需观察**：R2 修复后 `announcement_event` 不再计入 `missing_data`，`unevaluated_hunt_codes` 会缩小，X3 的 HOLD 降级触发面随之收窄；若某些 tick 的未评估集合变为空，「无触发占位 0.0 → EXIT」分支会重新生效。这一交叉影响在 10-21 需实测确认。

### X3（观察项）盘中镜像 tag 未标识实际运行的代码

- 当日盘中镜像 tag 为 `q-hunter:20261019-224258-ca04c5b`，但其内含 X3 修复；`ca04c5b` 提交的树不含该分支（分支由 `6c61b8e`，10-19 23:08 引入，晚于 10-19 22:54 的镜像构建）。
- `deploy_remote.sh:91` 用 `git rev-parse --short HEAD` 打 tag，**不检查工作区是否脏**，因此从脏工作区部署时 tag 指向的提交并非镜像实际内容。
- 影响限于可重现性与追溯：回滚按镜像仍有效；但按 tag 检出代码会得到与当时运行不同的行为。今日收盘后的新镜像（`4b8c4fb`）为 HEAD 构建。

### X4（观察项）当日无降载，`partial_evaluation` 由截止时间预算触发

- `load_shed_applied=false`、`disabled_data_lanes=[]`、`runtime_overload_pruned=false`、`intraday_load_state=closed`、`intraday_minute_strategies_disabled=false`：**当日没有任何策略被降载剖除**。
- `partial_evaluation=true`，`reason=deadline_reserved_for_orders`；`candidate_count_before_budget=1320 → after_budget=200`、`next_candidate_budget=100`、`cycle_duration_seconds=52.2`、`deadline_ratio=0.871`（阈值 1.20）。
- 即当日 `unevaluated_hunt_codes` 全部来自 MISSING_DATA（X2），不是降载。这修正了「降载导致评估不完整」在当日的适用性。
- 附带：tick 预取计数 `prefetch_calls=1 / prefetch_symbols=200 / prefetch_hits=200`，预取链路当日正常执行。
- 日级 `daily_bars_stockdb_today_rows=0`、`daily_bars_sina_fallback=1320`、`preload_missing=0`，与 10-19 的 X4 同型（已确认符合预期）。

## 当日成交与闭环

- 委托 20 笔：10 buy（8 filled + 2 expired：`002724` 09:46 下单 900 股@9.26、`002164` 10:17 下单 400 股@16.16，均于 15:54 由 broker 置 expired，属正常终态）+ 10 sell filled。
- 10 笔 CLOSED lot 全部 `production_full_lifecycle`：gross **+646.00**、净额 **+527.67**（含双边实费）。构成：9 笔 10-19 买入、持有 1 个交易日到期的 time-stop；1 笔 `002531` 由 avoid 触发卖出（净 -39.27）。
- **当日弱信号退出 = 0 笔**：全部退出为 time-stop（硬规则）或 avoid 触发。与 R7 的判断一致——X3 分支在 MISSING_DATA 常态下把「无触发」整体降级为 HOLD，弱信号退出路径当日完全未生效。
- 期末持仓 8 只（全部为当日新开仓：`000519/002466/000912/600227/600996/002134/603067/600558`），`market_value=45,670`、`floating_pnl=+133`、`available_cash=40,840.65`、权益 86,510.65。

## 累计索引（本轮重建后读回）

- closed=401（+10）、eligible=178（+10）、`fee_source_counts`：历史恢复 58 + 生产 `full_lifecycle` 120（+10）+ `missing` 223。
- `total_eligible_net_pnl` 由 -16,067.14 校正为 **-15,539.46**（+527.68，与当日净额一致）；`lot_accounting_matches_persisted_sells=true`、`hashes=true`；bucket/quartile 守恒 178。
- 分层：同代 132 / 元数据未知 46 / 真实跨代 0。
- 原始证据 28 个日期目录：完整 22、不完整 6（09-24、09-28、09-29、10-08、10-09、10-16，均为 `session.json` 缺失的补做日）。
- 本轮起 `daily-freeze.json` 按日冻结已落地（R6）：当日 `trades_daily.total=20`、`decisions_daily.total=20702`，与 `decisions.json` 条数一致。
- 历史费用恢复层 58/58 完整，沿用登记哈希（原终端 CSV 不在场），与既有验收口径一致。

## 专项触发判断

- tail：`primary=tail_execution_continuation` 的 actionable = **0**，问 2/4 维持条件性 `KEEP_CURRENT`（不预留）。
- 问 1/3/5：无方法修复、无实质新证据，维持 `NOT_READY_OR_CONFLICTING`。
- 问 6：无新增同口径证据。

## 结论与未实施项

1. 结构、风险、数据完整性按脚本口径全部通过；唯一 WARN 与历史一致。
2. **退出侧当日实际未经验证**：10 笔卖单全部无 `final_action=exit/reduce` 行，A2x 空集通过。这是 X3 修复首次生效日暴露的标注/可验证性缺口（X1），需先更新方案再决定修复方向。
3. 当日无降载；`partial_evaluation` 由截止预算触发，评估不完整全部来自 MISSING_DATA（X4）。
4. R2 事件源修复未在当日运行版本中，生产回显待 10-21（X2）；其与 X3 触发面的交叉影响需实测。
5. 本轮未改生产代码、未部署、未迁移、未改参数。
