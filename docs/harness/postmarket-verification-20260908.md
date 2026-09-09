# 模拟盘盘后验证报告 2026-09-08

> 对齐：P0 结构修正（`paper-trading-order-behavior-correction-plan-20260831.md`）上线后第五个完整交易日；ABR mutex（`abr_tick`）live 生效第五日。

## 结论

**P0 生产语义全数通过：31110 条完整决策快照 0 静默失败；OPEN/ADD 全量合法收口（ordered 5 / window_blocked 33 / cash_blocked 703 / cooldown 624 / price_invalid 3，pending_after_finalize=0）；5 笔新开仓全部成交 none cancelled/expired；A1~A6 与归因守恒全部 PASS。检查脚本 PASS=16 FAIL=0 WARN=0。当日 CLOSED round-trip 净 +281.00（FIFO/归因双口径一致），窗口累计 CLOSED=36、net 由 -985.00 恢复至 **-656.00**。问 1（impact 参数效果）达初步观察门槛（交易日 5/5），首次趋势：impact 窗口累计净 -1467.77，今日首次转正 +145.10。**

- 当日交易 12 笔：buy=5 全 filled、sell=7 全 filled。7 笔卖出中 4 笔 `intraday_time_stop`、3 笔 `intraday_exit_signal`（A6 的 `time_stop_sells=4` 一致）。
- 5 笔买入：dragon_tiger 202（600103/002436，score 0.7766/0.9607）、opening_auction_continuation 3（601975/603696/601212，score 0.7369/0.7352/0.7153）——全部 OPEN。
- 当日实现：6 笔 entry=09-07→sell 09-08（hd=1）净 **+329.00**（600869 +236 / 605580 +196 / 002636 +35 / 002151 -12 / 003040 -94 / 002354 -32），另 legacy 002742（08-26/08-28 老仓）time_stop -48.00 → 当日总 +281.00。
- 槽位：`occupied=5 ≤ max=10`、positions=5、`query_ok=true`、open_or_uncertain_buy_symbols=0；close 后不确定买单=0（较昨 3 only occupied 释放）。
- Profit Sweep 未受影响：principal=100,000、high_water=113,026.03、swept=6,000、pending/inflight=0、realization=0。
- 六问：问 1 首次 trend（见 §3）；问 2 tail actionable 连续 5 交易日 = 0；问 3/6 继续数据不足（CLOSED=36 <100、交易日 5<10），维持 NOT_READY，无调参裁决。

## 1 验证环境

| 项 | 值 |
|---|---|
| 服务 | `q_hunter_app` Up；API 经 ssh 隧道 `127.0.0.1:44000` |
| session | 5（active，group 4，08-02 启动） |
| 完整决策 | 31110 条（126MB，SHA-256 存 index.json，含 linked_trade_id=NULL） |
| 当日交易 | buy=5 / sell=7，全 filled |
| 收盘权益 | 100,537.20（现金 54,203.20 + 市值 46,334.00，浮盈亏 -240.00） |

## 2 Phase 1 · P0 活体验证证据矩阵

| 检查 | 判定 | 证据 |
|---|---|---|
| A0 健康/session | PASS | `/health` ok；session 5 active |
| A0 完整快照读取 | PASS | DecisionSnapshot=31110 |
| A1 score 审计活体 | PASS | 全部 31110 条无损；ABR 非 rule_based=0；unknown 合计=0；audit_ok 异常=0；manifest `score_audit.unknown_triggered=0` |
| A2 OPEN/ADD 全量收口 | PASS | 全量 actionable=1368：`ordered:5, window_blocked:33, cash_blocked:703, cooldown:624, price_invalid:3`；**静默失败=0**；`pending_after_finalize=0`；manifest 最近一次运行守恒（actionable=0） |
| A3 槽位 | PASS | `query_ok=true`、`occupied=5 ≤ max=10`、positions=5、open_or_uncertain=0 |
| A4 守恒 | PASS | `occupied=5 = positions(5) ∪ open_uncertain(0)`；`signal_ensemble.raw=57 = independent(45) + mutex_suppressed(12)`（最近一次运行） |
| A5 mutex 独立族语义 | PASS | 同族多 ABR 触发均被压制（suppressed=12）；独立族<各自门槛仍 OPEN/ADD 的=0 |
| A6 交易日 time stop | PASS | 4 笔 time-stop 卖单全部 `holding_trading_days=1`、`calendar_source=gm_provider`；日历 status=ok、coverage=true、skipped=false |
| 归因守恒 | PASS | gross/net delta=0.0；attributed=549 / unattributed=336（`no_fifo_buy_lots=246`、`no_triggered_hunt=90`） |

## 3 Phase 2 · 当日累计数据（已写回 index.json）

- 决策 31110：open=730、add=638、hold=19514、block_new_entry=10219、exit=9。OPEN/ADD 中仅 5 笔 actionable ordered（全部成交，无 cancelled/expired——连前几次 11 个未成交 symbol 均有改善）。
- 当日 FIFO 闭环 8 行（7 trade）：6 笔 P0 窗口 hd=1 net=+329.0 + 1 笔 legacy（002 老仓）net=-48.0 → **当日真实 +281.0**；与归因 daily 09-08 行列合计 `+281.00` 完全一致（dragon +59.13 / impact +145.10 / OAC +80.72 / hidden -3.95 / sector 0）。
- 累计：CLOSED=36（30+6）、net=-656.00（-985.00+329.00）；OPEN=5（当前收盘 positions 一致）。
- 分数分桶：entry-09-08 批 n=5（score 0.9607/0.7766/0.7369/0.7352/0.7153，closed=0）；此前批次不变。
- tail：primary=`tail_execution_continuation` 的 actionable 样本 **0**（启动以来连续 5 交易日）。
- 今日 impact primary 决策 9 条全部被拦（cooldown 8 / window_blocked 1），无新 impact 开仓；当日 impact 正收益全部来自 09-07 position 的 T+1 承接（605 019/002 均 +196 等）。

## Phase 3 · 六问（今日首次达门槛项）

| 问 | 当日 | 状态 |
|---|---|---|
| 1 impact 参数效果 | **达初步观察门槛**（交易日 5/5）。impact 窗口累计净亏 **-1467.77**（日线：-987.98 / +15.23 / -138.34 / -501.78 / +145.10），份额承接 T+1 且 win_rate 0.42；今日首度转正 +145.10 | **OBSERVATIONAL_ONLY**：仅趋势观察，未达≥20 日/100 笔调参门槛 |
| 2 tail 必要性 | tail actionable=0（连续 5 交易日） | 数据不足 |
| 3 分数-净收益单调性 | CLOSED=36（门槛 100）、交易日 5/20；入口批次净 +35/-29/-991/今日未闭合，方向仍未呈现单调正向 | NOT_READY |
| 4/5 tail 槽位与重放 | 无 tail 样本；无 20 交易日重放 | 不足/不调参 |
| 6 持有期结构 | CLOSED 36 笔全部 hd=1（除 1 笔 legacy hd=9）；窗口 5/10 交易日 | 需 ≥5 交易日 |

预计缺口：问 1 到调参门槛（20 交易日/100 笔）按当前 10 笔/日还需 ≥10 交易日；问 3 需 CLOSED≥100（每日约 10 笔进 8 笔 → 约还需 ≥7 个交易日）；问 6 需后窗口 ≥10 个交易日（当前 5/10）。

## 记录

- 无生产级 FAIL → 不触发 §5.3，未动 session/持仓/参数/Sweep。
- 新观察：① 今日 `cash_blocked=703` 占 actionable 半数，原因是 09-03 批 10 笔/09-04 批 10 笔占用现金（总现金只买 5 只后剩余不足以覆盖后续 700+ 决策）——与尾仓预留（问 2）关联，待 tail 样本成熟后一并评估；② `price_invalid=3`、window_blocked=33 收口信息完整，非静默失败。
- 证据目录：`docs/harness/postmarket-evidence/raw/20260908-session-5/`；索引 `index.json` 已读回核对（round_trips.closed=36、trade_days=5、SHA-256 一致）。