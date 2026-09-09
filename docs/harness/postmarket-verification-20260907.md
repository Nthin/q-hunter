# 模拟盘盘后验证报告 2026-09-07

> 对齐：P0 结构修正（`paper-trading-order-behavior-correction-plan-20260831.md`）上线后第四个完整交易日；ABR mutex（`abr_tick`）live 生效第四日。

## 结论

**P0 生产语义全数通过：33128 条完整决策快照 0 静默失败；OPEN/ADD 全量合法收口（ordered 16 / window_blocked 59 / cooldown 369 / capacity_blocked 41 / cash_blocked 1 / open_order_exists 3，pending_after_finalize=0）；7 笔新开仓全部成交、未成交 3 symbol 被计入 open_or_uncertain 槽位（occupied=10 守恒）；time-stop 9 笔全部交易日口径；归因 delta=0。检查脚本 PASS=16 FAIL=0 WARN=0。当日 10 笔 CLOSED round-trip 净 **-991.00**，窗口累计 CLOSED=30、net 由 +6.00 转为 **-985.00**。**

- 当日交易 26 笔：buy=16（**7 filled** + 6 cancelled + 3 expired）、sell=10 全 filled。10 笔卖出中 9 笔 `intraday_time_stop`、1 笔 `intraday_exit_signal`（601212 net -156.00）。
- 10 笔 CLOSED round-trip **全部 entry=09-04→sell 09-07、hd=1**（buy_date=09-04，calendar=gm_provider），净 -991.00；与归因 daily 09-07 行列合计完全一致（dragon -93.51 / impact -501.78 / OAC -193.86 / sector -201.86 / hidden 0，合计 -991.00）。
- 槽位：`occupied=10 ≤ max=10`、positions=7、`query_ok=true`、open_or_uncertain_buy_symbols=3（000428/002909/603696 —— 当日 14:25 撤单、14:46 过期未成交的买单仍占用槽位）。
- Profit Sweep 未受影响：principal=100,000、high_water=113,026.03、swept=6,000、`last_settled_trade_date=2026-09-07`、pending/inflight=0。
- 六问继续数据不足：交易日累计 4 / 门槛 5~20；**依据今日 09-04 entry 批（10 笔、hd=1、net=-991）与前后两批对比，分数-净收益未见单调正向关系**，维持 NOT_READY，无调参裁决。

## 1 验证环境

| 项 | 值 |
|---|---|
| 服务 | `q_hunter_app` Up；API 经 ssh 隧道 `127.0.0.1:44000` |
| session | 5（active，group 4，08-02 启动） |
| 完整决策 | 33128 条，SHA-256 存 index.json，含 linked_trade_id=NULL |
| 当日交易 | buy=16 / sell=10 |

## 2 Phase 1 · P0 活体验证证据矩阵

| 检查 | 判定 | 证据 |
|---|---|---|
| A0 健康/session | PASS | `/health` ok；session 5 active |
| A0 完整快照读取 | PASS | DecisionSnapshot=33128 |
| A1 score 审计活体 | PASS | 全部 33128 条无损；ABR 非 rule_based=0；unknown 合计=0；audit_ok 异常=0；manifest `score_audit.unknown_triggered=0` |
| A2 OPEN/ADD 全量收口 | PASS | 全量 actionable=489：`ordered:16, window_blocked:59, cooldown:369, capacity_blocked:41, cash_blocked:1, open_order_exists:3`；**静默失败=0**；`pending_after_finalize=0`；manifest 最近一次运行守恒（actionable=0）|
| A3 槽位 | PASS | `query_ok=true`、`occupied=10 ≤ max=10`、positions=7、open_or_uncertain=3 |
| A4 守恒 | PASS | `oversene=10 = positions(7) ∪ open_uncertain(3)`；`signal_ensemble.raw=171 = independent(105) + mutex_suppressed(66)`（最近一次运行）|
| A5 mutex 独立族语义 | PASS | 同族多 ABR 触发均被压制（suppressed=66）；独立族<各自门槛仍 OPEN/ADD 的=0 |
| A6 交易日 time stop | PASS | 9 笔 time-stop 卖单全部 `holding_trading_days=1`、`calendar_source=gm_provider`、buy_date=09-04；日历 status=ok、coverage=true、skipped=false |
| 归因守恒 | PASS | gross/net delta=0.0；attributed=537 / unattributed=336（历史不变）|

> 复判说明：脚本 A6 `time_stop_sells=9` 与 10 笔卖出中 trigger=`intraday_time_stop` 的 9 笔一致，另 1 笔为 `intraday_exit_signal`（601212 net -156.00）。

## 3 Phase 2 · 当日累计数据（已写回 index.json）

- 决策：33128（open=181、add=308、block_new_entry=3632、hold=28996、exit=11）——open/add 中仅 16 笔 actionable ordered（7 成交 + 6 cancelled + 3 expired）。
- 买入 16 笔中 9 笔未成交：600354/605288/603696/001330/002860/000488 首轮 cancelled（score 0.57~0.97），其中 603696/002860/000428 于 14:46 重试后 expired；这些 symbol 无法确认持有，故计入 open_or_uncertain=3 槽位（保守占用，未超 max）。
- CLOSED round-trip 10 笔 net=**-991.00**（全部 entry 09-04→sell 09:31、hd=1）；累计 CLOSED=30、net=+35.00-29.00-991.00=**-985.00**；OPEN=7（收盘 positions 完全一致）。
- 分数分桶（CLOSED entry score）：entry-09-02 批 n=10 net=+35.00；entry-09-03 批 n=10 net=-29.00；entry-09-04 批 n=10 net=-991.00（raw_scores 完整，max 0.969/0.955 两笔 dragon_tiger 与 impact 均亏）。
- tail：primary=`tail_execution_continuation` 的 actionable 样本 **0**（修正窗口启动以来连续 4 交易日无 tail 相关触发：14:45~15:00 窗口 all not_triggered，raw trigger codes 无 tail）。

## Phase 3 · 六问缺口（沿用今日数据）

| 问 | 当日数据 | 状态 |
|---|---|---|
| 1 impact 参数效果 | 交易日累计 4/5（还差 1 个到初步观察门槛）；当日 impact_sweep_recovery 承接 25 笔净 -501.78 + dragon_tiger -93.51 + OAC -193.86 + sector -201.86 | OBSERVATIONAL_ONLY，差 1 交易日 |
| 2 tail 必要性 | tail actionable=0（连续 4 交易日） | 数据不足 |
| 3 分数-净收益单调性 | CLOSED=30（门槛 100），交易日 4/20；entry-09-04 高分段（score≥0.80 三笔 -156/-280/-93）与低分段均亏，方向不一致 | NOT_READY |
| 4/5 tail 槽位与调参证据 | 无 tail blocked 样本；无 20 交易日重放 | 不足/不调参 |
| 6 持有期结构 | CLOSED 30 笔全部 hd=1；交易窗口 4/10 | 需再等 ≥6 交易日 |

预计缺口：问 1 在下一完整交易日（09-08）后达初步观察门槛，可给出首次 trend 观察；问 3 按 10 笔/日约还需 ≥7 个交易日 CLOSED≥100；问 6 需 ≥6 个交易日到 10 天窗口。

## 记录

- 无生产级 FAIL → 不触发 §5.3，未动 session/持仓/参数/Sweep。
- 观察点（不阻断）：① 收盘槽位被当日 3 笔 cancel/expire 的买单占用至 15:00 finalize（occupied=10），后续如复现需核对 uncertain symbol 的释放时点；② 09-04 批 10 笔全部 hd=1 卖出、其中 9 笔为 time_stop，单日净 -991 为修正窗口启动以来最大单日亏损，需观察是否与 09-04 当日开仓分数偏高（score_max 0.997）相关，再决定是否纳入问 3/6 分析。
- 证据目录：`docs/harness/postmarket-evidence/raw/20260907-session-5/`；索引 `index.json` 已读回核对（round_trips.closed=30、trade_days=4、SHA-256 一致）。