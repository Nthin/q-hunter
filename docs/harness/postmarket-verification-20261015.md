# 2026-10-15 盘后验证（session 5，P0 后第二十三个完整交易日）

结构 **PASS=19 / FAIL=1 / WARN=1 / SKIP=1**。唯一的 FAIL 是 `entry_slot.query_ok=false`，它是 bridge 全天不可达下**正确的 fail-closed 结果**，不是代码回归；WARN 仍是 `max_loss_budget=0` 下风险预算执行接线未验证的声明项。

本轮不是普通交易日：**gmtrade bridge 从开盘 09:31:29 起完全不可达，复核时仍未恢复**，当日 **0 笔买入、0 笔卖出**，落库决策从 10-14 的 24,051 条降到 490 条（10 只持仓 × 49 个 tick）。日级任务 15:40 启动后未完成。本轮拿到的缺陷证据是：**卖出路径把「broker 查询失败」当成「broker 确认无可售」**。它直接压住的是 8 只已到期的 time-stop；另 2 只未到期，只能说明 exit 决策被静默跳过，不能说成「本应卖出」。

本轮不重开六问，不提出参数候选，不做任何写操作。

## P0、风险与账户读回

| 检查 | 结果 | 当日原始证据 |
|---|---|---|
| A1 审计 | PASS | 490 条决策；ABR 非 `rule_based`=0；`unknown` 合计=0、`audit_ok` 异常=0；日级 `score_audit.unknown_triggered=0` |
| A2 全量派单 | PASS | open/add=0（`actionable=0`），静默失败=0、错误链接=0、`pending_after_finalize=0`。**注意：A2 只覆盖开仓侧，本轮的问题在退出侧，A2 结构性看不到** |
| A3/A4 槽位与计数 | **FAIL** | `entry_slot.query_ok=false`、`failed_stage=positions`、`failed_at=15:01:02`、`occupied=null`。这是 bridge 不可达时**正确的 fail-closed**（拒绝把失败解释为空仓），但按规则记为结构 FAIL。A4 守恒成立：raw=0=independent 0+mutex 0 |
| A5 mutex | PASS | 490 条快照无同族该压未压，也没有独立族低于门槛仍 OPEN/ADD |
| A6 time-stop | PASS（仅日历） | 日历 status=ok / `disk_cache` / coverage=true / skipped=false。当日无真实 time-stop 卖单，写路径见 X2 |
| A7 风险 | PASS + 声明 WARN | disabled；baseline=100,000、equity=88,917.23、budget=0、triggered=false；`enforcement=not_verified` |
| A8 费用 | SKIP | 当日 0 成交，费用分母不适用 |
| A9 全局漏斗 | PASS | 持久化与决策重算逐项一致，`decision_count=490/490`，actionable=0/0 |
| A10 行为代际 | PASS | 490 条均为 `gen-0001-7c1c862d6bcdde9c`，与 session 指纹一致 |
| A11 索引一致 | PASS | schema v4；closed=371、eligible=142；bucket_sum=quartile_sum=142；`lot_accounting=true`；`hashes=true` |
| 归因守恒 | PASS | gross delta=-2.27e-12、net delta=-5.46e-12；未归因 339（历史无触发 90 + 无 FIFO 买批次 249），无新增 |
| E1 经济 | NOT_EVALUABLE | 见下方「经济结果口径」——当日读回的权益与市值都是 10-14 的陈旧快照 |
| Sweep | **异常** | 顶层 `status=unknown / bridge_account_snapshot_unavailable`；ledger 仍 `enabled`。子状态才是：`settlement=blocked / settlement_missing_after_1545`，`request_gate=blocked / daily_worker_not_finished`。不能把子状态写成顶层裁决 |

## 本轮新增异常

### X1（P0，数据源）gmtrade bridge 全天下线，且 BaoStock 同期不可用

已确认事实：

- `192.168.100.188:4400` 自 **09:31:29 CST** 起连接超时。失败条数是时点值，不是收盘合计：初检约 641 条，17:26 复核已是 701 条且仍在增加。17:11 与复核时再测均为 `HTTP=000`，`ping` 2 发 0 收。
- 直接后果：当日 0 买 0 卖；落库 tick 不再是每分钟 1 次（49 个，间隔大多约 5 分钟，09:30→09:38 为 8 分钟，午休无 tick）。15:00 起有 `strict 持仓同步失败：broker 账户快照不可用，禁止解释为空仓`。最后一个 tick 仍加载了 1,359 只候选，但 `decision_rows_written=10`：非 actionable 结论会去重，不能从 490 条反推「只评估了 10 只」。
- 日级任务 15:40 启动后未完成，`last_daily_executed_at` 仍是 `2026-10-14T07:00:00Z`。15:59:40 起 BaoStock 持续 `登录失败: 10002007`，同期日志里仍有 bridge `get_trading_dates` / `get_market_history` 超时。**能确认的是日级未完成，不能断定唯一卡点是 BaoStock**。
- 本机外网正常（`baidu HTTP=200`），因此不是本机断网；两台上游（bridge 主机、BaoStock）同时不可用，指向服务端网络或上游链路故障，**尚未定位到具体环节**。

未验证事项：bridge 主机是掉电、进程崩溃还是网络隔离；BaoStock 失败是否与 bridge 同源。这两项需要现场确认，本轮无法从容器内判定。

### X2（P0，代码缺陷 · 静默失败）卖出可售量把「查询失败」压成「确认 0 可售」

这是本轮最关键的发现，与 memory 中「查询失败被写成空健康槽」同型。

**现象**：当日 10 只持仓、490 条 `final_action=exit` 决策，**0 笔卖单被提交**。

- 日志 **368 条** `paper intraday time_stop skipped`，正好是 8 个符号 × 46 个 tick。每条都是 `holding_days=1`、`detail_reason=broker_no_sellable_qty`、`broker_sellable_qty=0`、`broker_volume_today=0`、`bought_today=0`、`sold_today=0`。日志里的 `threshold=4` **不是生效阈值**：打印的是组级 `action_policy.time_stop_days`（`paper_trading_intraday.py:1933`）。若真按 4 天，`holding_days=1` 不会进入这条日志。
- 生效阈值已用只读 SQL 核到买单 `extra.entry_thesis`，不是从 API 推的：8 笔 `impact_sweep_recovery` 买单的 `effective_horizon_days=1`、`effective_horizon_source=primary_trigger`。检测器只有 `holding_days >= effective_stop_days` 才会把符号放进 `time_stop_holding_days`，而这条日志只在该集合里打印。所以这 8 只是按冻结 thesis 到期，不是按组级 4 天到期。
- 49 个决策 tick 里只有 46 个进入了这条跳过。14:56、14:59 在退出窗口 14:55 之后，不应执行卖出。11:29 有 exit 决策、tick 也跑完，但没有 time-stop 跳过日志，也没有找到下单门未获得的日志。卖出执行包在 `order_gate_acquired` 里（`paper_trading_intraday.py:625-627`），这一个 tick 为什么没走到可售量判定，**尚未证明**。
- `002430` / `600354` 的买单 thesis 是 `dragon_tiger / horizon=5`，`holding_days=1` 未到期，所以不会进 time-stop 日志。它们在那 46 个 tick 上有 exit 决策、有持仓，且当日没有卖单，早退的「当日拒单冷却 / 不确定卖单」分支不成立。进入卖出循环后会因可售量 0 静默 `continue`。这是代码路径推断，不是独立日志。它们**不属于到期应退**。
- 490 条 exit 不等于 490 次完整策略评估：470 条只有 `opening_auction_continuation=not_triggered`，20 条才有 10 个 hunt，其中 ABR 三策略为 `missing_data`（tick 未加载）。score=0 触发退出阈值，有一部分是降级评估的产物，不能把 10 只都说成「策略正常判定应卖」。

**根因链（全部已读代码确认）**：

1. `app/services/paper_trading_intraday.py:747` `_step_initial_reconcile` 调用**非 strict** 的 `sync_positions()`；该方法的 docstring 自己写明「`get_account_snapshot()` 失败返回 `None` 时**不改持仓、返回空列表**……调用方若需要 fail-closed 必须走 `sync_positions_strict`」。bridge 失败时返回 `[]`。
2. → `state.bridge_positions_by_symbol = {}`。
3. → `paper_trading_intraday.py:1913` `broker_sellable_qty = int(broker_position.get("sellable_quantity") or 0)`：`or 0` 把「未知」压成 `0`。
4. → `paper_trading_helpers.py:942-949`：`normalized_broker_sellable` 只在入参为 `None` 时才是 `None`；传 `0` 时 `sellable_qty = min(local_sellable_qty, 0) = 0`。
5. → `paper_trading_helpers.py:965-966` 把 `reason` 判为 **`broker_no_sellable_qty`**，语义上是「broker 确认无可售」，与实际「broker 查询失败」相反。
6. → `paper_trading_intraday.py:1925-1944` 跳过该符号；非 time-stop 符号无任何日志。

**为什么这是缺陷而不是 bridge 故障的必然结果**：今天没有观测到卖单提交失败，因为代码在可售量判定就返回了，`准备退出` 日志为 0。bridge 全断时下单大概率也会失败，这是推断，不是已发生的下单回执。已证实的是状态被写错：查询失败被记成 `broker_no_sellable_qty`。部分故障（查询失败、下单通道仍通）下会不会真正漏卖，今天没有样本，只能作为风险而不是已发生事实。对照买入侧：同日 `entry slot strict refresh failed` 与 `retry buy fail-closed` 按预期 fail-closed 并打 ERROR，退出侧没有对应保护。日级那 4 处同型写法今天没有跑到，只能算代码缺陷，不能算今日运行证据。

**未一次性改全的同型位置**（4 处相同写法 + 2 处非 strict 同步）：

| 位置 | 内容 |
|---|---|
| `paper_trading_intraday.py:1913` | exit 路径 `int(... or 0)` |
| `paper_trading_intraday.py:2050` | reduce 路径 `int(... or 0)` |
| `paper_trading_daily.py:1210` | 日级 time-stop 路径 `int(... or 0)` |
| `paper_trading_daily.py:1290` | 日级 reduce 路径 `int(... or 0)` |
| `paper_trading_daily.py:309 / 355` | 日级持仓同步同样用非 strict `sync_positions()` |

`summarize_sellable_quantity` 本身**已经支持** `None`（未知）语义，是四个生产调用点把它消掉了——属于同一不变量在多个路径上的再现，不是单点笔误。

### X3（P1，取证缺口）退出派发结果不落库

490 条 exit 决策的 `detail` 里没有任何 `dispatch` 字段（对比 open/add 有 `dispatch.outcome`），卖单被跳过只能从 INFO 日志还原，而普通 exit 信号连日志都没有。这意味着**退出侧目前无法从 `decision_snapshots` 全量做静默失败检查**，与 skill「全决策源强制」的口径不匹配。

### X4 日级任务未完成

`last_daily_executed_at` 仍为 `2026-10-14T07:00:00Z`。保存的 `sweep-status.json` 顶层是 `unknown / bridge_account_snapshot_unavailable`；`settlement.status=blocked / settlement_missing_after_1545`，`request_gate` 与 settlement 调度器都是 `daily_worker_not_finished`。这份快照里没有 `daily_worker_running` 字段，不能再写 running/stuck。配置超时 21600 秒只说明约 21:40 会到达超时上限，不证明它届时一定退出。

## 经济结果口径

| 指标 | 读回 |
|---|---:|
| baseline_equity | 100,000.00 |
| current_equity | 88,917.23 |
| current_cash / available_cash | 34,794.23 |
| market_value | 54,123.00 |
| floating_pnl | -1,213.00 |
| unadjusted_total_return | -11.08% |

**这些数字全部是 10-14 的陈旧快照**：`risk_state.account_snapshot_at=2026-10-14T07:56:50Z`，当日 `sync_positions` 失败不更新 `session.current_cash/current_equity`，持仓市值也来自本地 DB 未刷新。因此 **10-15 的真实权益、浮盈亏和未调整收益率均未知**，不能据此判断当日经济表现，也不能与 10-14 做同比。未配置经济阈值，输出 `NOT_EVALUABLE`。

## 当日交易与持仓

0 笔委托（0 买 0 卖）、无拒单、无过期、无撤单。收盘持仓仍为 10-14 的 10 只，未发生任何变动：

| 标的 | 数量 | 入场策略 | 入场 horizon | 10-15 状态 |
|---|---:|---|---|---|
| 000595 / 001386 / 002591 / 600072 / 600558 / 603668 / 603859 / 603867 | 300–1,300 | `impact_sweep_recovery` | 1 个交易日 | **到期应退出，未退出** |
| 002430 / 600354 | 300 / 1,000 | `dragon_tiger` | 5 个交易日 | 未到期。有 exit 决策；在已执行卖出步骤的 46 个 tick 上，按代码会因可售量 0 静默跳过，不是到期应退 |

## 累计样本

| 指标 | 读回 |
|---|---:|
| 完整原始证据日 | 20（另有 3 个缺 `session.json` 的补录日：09-24、09-28、09-29） |
| 闭环 lot | 371 |
| 费用完整且有分数的 CLOSED（eligible） | 142 = 历史恢复层 58 + 生产 `full_lifecycle` 84 |
| 费用完整但无分数（不计入 eligible） | 6（全部为生产 `full_lifecycle`） |
| 同代 / 元数据未知 / 跨代 | 96 / 46 / 0 |
| 未平仓 lot | 10 |
| 费用完整样本净额合计 | -13,399.79 |

当日无新成交、无新平仓，因此 371 / 142 / -13,399.79 与 10-14 逐项相同；变化只有 `raw_complete_days` 19 → 20。没有 tail 可执行机会、没有预先登记的独立窗口终点，不重跑分数重抽样、参数网格或六问。

## 冻结与证据

- 原始目录：`docs/harness/postmarket-evidence/raw/20261015-session-5/`，`SHA256SUMS` 已落盘并 `shasum -c` 全项通过（11 个文件）。
- 决策：490 条，`total == len(items) == 490`，日期/session 校验通过，SHA-256 `c651d78507589697c4959603e30f241a4e1808c0896fe880b62cbe9162386ba2`。导出沿用远端 `gzip -1` + SSH 传输 + 本地 gzip 校验 + JSON 断言。
- 累计索引：重建后与重建前备份逐键比对，差异只有 6 处：新增当日 evidence 与 raw 哈希、`raw_complete_days` 19→20、`source_counts.decisions` 555,339→555,829、`updated_at`，以及费用恢复层的 `registration_index_sha256`（这是本次传入的基线文件哈希，不是恢复层内容变化；该层 `sha256`、58/58、`previously_verified_overlay` 未变）。
- 检查原文：同目录 `postmarket-check.txt`（PASS=19 / FAIL=1 / WARN=1 / SKIP=1）。
- 本轮只读：未修改 session、持仓、参数、归因、Sweep，未调用 rebuild / backfill / settle / reconcile 等写接口。唯一本地改动是把 `postmarket_check.py` 的 HTTP 默认超时由 15s 提到 90s——bridge 不可达时 `/positions` 需 30s、`/sweep/status` 需 60s，15s 会让脚本在 A3 处崩溃。判定逻辑一字未改。

## 后续

X2、X3 已按 Plan §8.4 在本地实现，**未部署**。X1 仍需现场确认 `192.168.100.188` 与上游网络，容器内无法完成。
