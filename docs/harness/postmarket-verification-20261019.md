# 2026-10-19 盘后验证（session 5，P0 后第二十五个完整交易日）

结构 **PASS=25 / FAIL=0 / WARN=1**。唯一 WARN 仍是 `max_loss_budget=0` 下风险预算执行接线未验证的声明项。全量决策源（22,055 条）覆盖 OPEN/ADD 与 EXIT/REDUCE 两侧，静默失败=0、错误链接=0、未收口=0。

本轮同时补做了三个缺失交易日的完整决策导出（10-16、10-09、10-08），把 10-16 买入、10-19 平仓的 10 个 lot 从 `unknown` 恢复出真实 primary/score 分层，并据此把累计可分层样本从 142 提升到 168。

本轮不重开六问，不提出参数候选，不做任何写操作。

## P0、风险与账户读回

| 检查 | 结果 | 当日原始证据 |
|---|---|---|
| A1 审计 | PASS | 22,055 条决策；ABR 非 `rule_based`=0；`unknown` 合计=0、`audit_ok` 异常=0；日级 `score_audit.unknown_triggered=0` |
| A2 开仓侧全量派单 | PASS | open/add=1,755：`ordered=10`、`cooldown=148`、`capacity_blocked=1500`、`window_blocked=93`、`position_sync_failed=4`；静默失败=0、错误链接=0、`pending_after_finalize=0` |
| A2x 退出侧全量派单 | PASS | exit/reduce=220：`no_sellable_qty=172`、`position_sync_failed=30`、`ordered=10`、`open_order_exists=8`；未收口=0。**这是 10-15 X3 缺陷的修复验收**：220/220 条 exit 决策都带 `detail.dispatch` |
| A3/A4 槽位与计数 | PASS | `query_ok=true`、occupied=10=max、positions=10、`open_or_uncertain=0`；raw=187=independent 159+mutex_suppressed 28 |
| A5 mutex | PASS | 22,055 条快照无同族该压未压；无独立族低于门槛仍 OPEN/ADD |
| A6 time-stop | PASS | 日历 status=ok / `gm_provider` / coverage=true / skipped=false；9 笔 time-stop 卖单逐笔命中同 session/symbol 的真实买单，`exit_trade_id` 等于自身，决策时点等于买单入场快照 |
| A7 风险 | PASS + 声明 WARN | disabled；baseline=100,000、equity=86,820.97、budget=0、triggered=false；`enforcement=not_verified` |
| A8 费用 | PASS | 当日 20 笔成交全部 `fee_status=actual`；10 笔 CLOSED 全部 `production_full_lifecycle`，双边实费齐全 |
| A9 全局漏斗 | PASS | 持久化与决策重算逐项一致，`actionable=1755/1755`、`unique_opportunity=158/158`、`decision_count=22055` |
| A10 行为代际 | PASS | 1,755 条 actionable 全为 `gen-0001-7c1c862d6bcdde9c`，与 session 指纹一致 |
| A11 索引一致 | PASS | schema v4；closed=391、eligible=168；bucket_sum=quartile_sum=168；`lot_accounting=true`、`hashes=true` |
| 归因守恒 | PASS | gross delta=0、net delta=-3.64e-12；未归因 340（无触发 90 + 无 FIFO 买批次 250） |
| E1 经济 | NOT_EVALUABLE | 未配置经济阈值；`cash_flow_adjustment=not_available`，只有未调整口径 |
| Sweep | PASS | `ledger=enabled`、`last_settled_trade_date=2026-10-19`、high-water 113,026.03、swept 6,000、withdrawn 6,000、pending/inflight=0 |

## 本轮新增异常

### X1（P1，可用性）bridge 盘中故障 09:31–09:45，到期的 10 只持仓延迟约 15 分钟卖出

已确认事实（远端容器日志 `docker logs q_hunter_app`，2026-10-19 全天 1,144 行）：

- 09:31:07 起 `bridge get_account_snapshot failed: 502 Bad Gateway`，随后 `get_trading_dates` / `get_quote_snapshot` / `batch_get_quote_snapshots` 持续 read timeout，逐分钟分布到 09:45 共约 42 条；09:46 后不再出现。
- `paper_trading_reconciler` 同期记录 14 条 `strict 持仓同步失败：broker 账户快照不可用，禁止解释为空仓`（09:31:07–09:45:00）。这是**正确的 fail-closed**，不是回归。
- 故障窗口内共 **39 条** `paper intraday time_stop skipped ... detail_reason=broker_query_failed broker_sellable_qty=None`，分布在 4 个 tick：09:30:59 / 09:38:59 / 09:43:59 / 09:44:59 = 10 / 10 / 9 / 10 条。
- 决策侧对应 3 个时点各 10 条 exit 决策 `outcome=position_sync_failed / reason_detail=broker_query_failed`（09:30、09:38、09:44），以及 09:43 的 **4 条** open 决策 `outcome=position_sync_failed`（000892 / 002531 / 002076 / 000576）。09:44:59 的 tick 已恢复正常，10 条 exit 决策于 09:45 全部 `ordered`。日志按 tick×符号计数、决策按最终状态计数，两者口径不同，未逐条对齐。
- 后果是**延迟而非丢失**：9 笔到期 time-stop 卖单实际成交于 09:46–09:52，比 09:30 的到期判定晚约 16–22 分钟。期间价格变化未被任何记录捕获，故这段延迟的机会成本**不可评估**。

未验证事项：bridge 502 是上游重启、终端掉线还是网络抖动，容器内无对应证据，需要现场确认。

### X2（P2，可观测性）time-stop 跳过日志的 `reason=` 是硬编码文案，与真实原因不符

- `app/services/paper_trading_intraday.py:2057` 的日志模板把 `reason=no_sellable_qty` 写死为字面量，真实原因打印在 `detail_reason=`（取自 `sellable_summary["reason"]`）。
- 因此 `grep 'reason=no_sellable_qty'` 会同时命中两类语义完全相反的记录：真实「当日买入 T+1 不可售」与「broker 查询失败」。10-19 日志里 39 条全部属于后者（`detail_reason=broker_query_failed`）。
- 决策层不受影响：`detail.dispatch.outcome` 与 `reason_detail` 已正确区分（`position_sync_failed/broker_query_failed` vs `no_sellable_qty/bought_today_t_plus_1`）。**这是文案缺陷，不是语义缺陷**，但会让按 `reason=` 做的运维统计长期误判。

### X3（观察项）无触发信号时 `final_score=0` 直接落进 `exit_threshold=0.18`

- 10-19 的 220 条 exit/reduce 决策中，大量条目 `raw_triggered_hunt_count=0`、`weighted_contributions={}`、`final_score=0.0`，即「本 tick 没有任何 hunt 触发」→ 分数 0 → 低于退出阈值 0.18 → 判定退出。
- 分布并不均匀：`600785` 从 10:00（买入后 2 分钟）起连续产生 exit 决策 52 次，`600470` 47 次、`600727` 37 次；其余 7 只在 14:08–14:10 与 15:00 才成批出现（各 10 条）。全部因 T+1 被 `no_sellable_qty/bought_today_t_plus_1` 收口，当日未产生任何误卖。
- 「无信号」与「信号极弱」在 `triggered_relative` 权重模式下同为 `0.0`，无法从分数区分。这不属于本轮新回归（10-14/10-16 同型），但决定了持仓在次日仍无信号时会被直接卖出。**列为观察项，本轮不作裁决**，需要单独确认是否为设计意图。

### X4（数据链路）当日 `daily_bars` 全部走 Sina 兜底

- 日级任务的 `counters` 显示：`daily_bars_stockdb_today_rows=0`、`daily_bars_stockdb_append_hit=0`、`daily_bars_disk_hit=0`、`daily_bars_sina_fallback=1311`、`daily_bars_preload_missing=0`。
- 10-18（周日）的预筛曾告警「目标交易日 2026-10-19 无数据，最新可用日 2026-10-15」，属于当日数据尚未生成的正常现象；但 10-19 日级任务执行时 StockDB 当日仍为 0 行。
- 主流程未受影响：`execution_candidate_count=1311`、`daily_bars_preload_missing=0`、市值派生覆盖 3,044/3,044。**记录为链路状态，不判定为回归**；是否属于 StockDB 当日落库时序（盘后才可用）需要与既有预期对照。

## 10-15 遗留缺陷的修复验收

| 缺陷 | 10-19 验收证据 | 判定 |
|---|---|---|
| X2（卖出可售量把「查询失败」压成「确认 0 可售」） | 卖出侧 outcome 正确区分 `position_sync_failed/broker_query_failed`（30 条）与 `no_sellable_qty/bought_today_t_plus_1`（171 条）+ `no_position`（1 条）；`broker_position_sell_inputs` 在 `query_ok=False` 时返回 `broker_sellable_qty=None`；实测 bridge `/account` 持仓行确实带 `available_now`，归一化优先用它 | **生产验收通过** |
| X3（exit 决策无 `dispatch`，退出侧静默失败不可检出） | exit/reduce=220 条全部带 `detail.dispatch`，A2x 可读回全部 outcome | **生产验收通过** |

配套说明：`_step_initial_reconcile` 已改走 strict 同步（非 strict `sync_positions` 现仅剩 `paper_trading_reconciler.py:377` 的内部转发）。全仓仍有 8 处 `int(... .get("sellable_quantity") or 0)`（intraday 2148/2301、daily 1349/1421、realization 590、reconciler 292/1131/1154），逐条核对后**均为归一化后的本地缓存扣减或已有 `query_ok` 前置保护**，方向保守、不改变判定语义；其中 `paper_trading_helpers.py:920` 的 `0 if sellable is None else int(sellable)` 在归一化路径下不会触发（`normalize_bridge_position` 保证 `sellable_quantity` 恒为 int）。这些属于可清理的冗余防御，不构成本轮阻断项。

## 当日成交与闭环

- 委托 20 笔：10 buy filled（`impact_sweep_recovery` 9 笔 + `dragon_tiger` 1 笔）、10 sell filled（9 笔 `intraday_time_stop` + 1 笔 `intraday_exit_signal`）。
- 10 个 CLOSED lot 全部 `production_full_lifecycle`：gross **-1,347.00**、净额 **-1,462.96**（买费 50.00、卖费 65.96）。入场全部来自 10-16 买入、持有 1 个交易日到期退出。
- 9 笔 time-stop 卖单的 `detail.time_stop` 逐笔核验：`effective_horizon_days=1`、`effective_horizon_source=primary_trigger`、`buy_date=2026-10-16`、`entry_buy_trade_id` 命中同 symbol 真实买单、`exit_trade_id` 等于自身。日志里的 `threshold=4` 是组级 `action_policy.time_stop_days`，**不是生效阈值**。
- 期末持仓 10 只、`market_value=55,116`、`floating_pnl=981`、`available_cash=31,704.97`、权益 86,820.97。

## 累计索引（本轮重建后读回）

- closed=391（+20）、eligible=168（+26，含补做恢复的 16 个）、`fee_source_counts`：历史恢复 58 + 生产 `full_lifecycle` 110 + `missing` 223。
- `total_eligible_net_pnl=-16,067.14`；`lot_accounting_matches_persisted_sells=true`；`hashes=true`；bucket/quartile 守恒 168。
- 原始证据覆盖 27 个日期目录：完整 21、不完整 6（09-24、09-28、09-29 缺 `session.json`，以及本轮补做的 10-16、10-09、10-08 同因 manifest 已滚动而无法冻结）。
- 历史费用恢复层 58/58 完整，`declared_source_hashes_verified=false`、缺失源 `docs/data/交易数据_20260731_20260915.csv`，沿用登记哈希，与既有验收口径一致。

## 本轮补做（往日证据）

| 日期 | 决策条数 | 结果 | 说明 |
|---|---|---|---|
| 2026-10-16 | 23,380 | PASS=24 / FAIL=0 / WARN=2 | 与持久化 `entry_funnel.by_date` 的 `decision_count` 一致；A2x 124 条全收口；A9 WARN 是补做固有（manifest 已滚动到 10-19） |
| 2026-10-09 | 22,880 | PASS=22 / FAIL=2 / WARN=2 | A1 FAIL：2 条 `eastmoney_financial_event_v1` 记为 `unknown`（600256/600521），与 10-12/10-13 同源，10-14 已修复闭环；A2x FAIL：369 条 exit 决策**无 `dispatch` 字段**，属当时代码版本未写入，非静默失败 |
| 2026-10-08 | 1,766 | PASS=21 / FAIL=1 / WARN=2 / SKIP=1 | A2x FAIL 同上（449 条 exit 无 `dispatch`）；A8 SKIP（当日 0 买单，8 笔全为卖出） |

补做的三项 FAIL 均已在后续版本闭环，**不是当前运行回归**：`dispatch` 写入退出侧自 10-16 起可见（10-16 的 124 条 exit 全部带 `dispatch`），`eastmoney_financial_event_v1` 分类自 10-14 起 `unknown=0`。补做日期的 `session.json` 无法回填（manifest 是「最近一次运行」口径），对应日期保持 `complete=false`。

## 专项触发判断

- tail：`primary=tail_execution_continuation` 的 actionable = **0**，问 2/4 维持条件性 `KEEP_CURRENT`（不预留）。
- 问 1/3/5：本轮无方法修复、无实质新证据，维持 `NOT_READY_OR_CONFLICTING`；补做恢复的 16 个样本只提升分层覆盖率，不构成重开条件。
- 问 6：无新增同口径证据。

## 结论与未实施项

1. 结构、风险、数据完整性全部通过；唯一的声明 WARN 与历史一致。
2. 10-15 的 X2/X3 两个 P0 缺陷已在 10-19 生产路径验收通过。
3. 本轮未改生产代码、未部署、未迁移、未改参数。
4. 待裁决项：X2 日志文案（建议把 `reason=` 改为打印 `sellable_summary["reason"]`）、X3 的「无信号即 0 分退出」是否符合设计意图、X1 的 bridge 故障根因需现场确认、X4 的 StockDB 当日落库时序。
