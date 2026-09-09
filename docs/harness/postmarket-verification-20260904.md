# 模拟盘盘后验证报告 2026-09-04

> 对齐：P0 结构修正（`paper-trading-order-behavior-correction-plan-20260831.md`）上线后第三个完整交易日；ABR mutex（`abr_tick`）live 生效第三日。

## 结论

**P0 生产语义全数通过：31530 条完整决策快照 0 静默失败；OPEN/ADD 全部合法收口（ordered 12 / capacity 1913 / cooldown 711 / window 25 / load_guard 1，pending_after_finalize=0）；10/10 新开仓成交且独立族≥2；time-stop 全为交易日口径；归因发散 delta 在容差内。检查脚本 PASS=16 FAIL=0 WARN=0。CLOSED round-trip 20 笔，累计 net=+6.00（今日 -29.00）。**

- 当日交易 22 笔：buy=12（10 filled + **2 撤单**：600059 score=1.0、002173 score=0.7293，均为 `dispatch.outcome=ordered` 后被 buyer 撤单，reason=no_error，非拒单非静默失败）、sell=10 全 filled。
- 10 笔 CLOSED round-trip **全部 entry=09-03、hd=1**（7 笔 impact_sweep_recovery 净 -820.00 + 3 笔 dragon_tiger 净 +791.00 = -29.00）；与归因 daily 09-04 行列一致（dragon +342.44 / impact -138.34 / OAC -132.00 / sector -101.10，合计 -29.00）。
- 槽位：`occupied=10 ≤ max=10`，positions=10，`query_ok=true`，无 open_or_uncertain_buy_symbols。
- Profit Sweep 未受影响：principal=100,000、high_water=113,026.03、swept=6,000、`last_settled_trade_date=2026-09-04`、pending/inflight=0。
- 六问全部继续数据不足（交易日累计 3 / 门槛 5~20），无调参裁决。

## 1 验证环境

| 项 | 值 |
|---|---|
| 服务 | `q_hunter_app` Up 3 days；API 经 ssh 隧道 `127.0.0.1:44000` |
| session | 5（active，group 4，08-02 启动） |
| 完整决策 | 31530 条，SHA-256 存 index.json，含 linked_trade_id=NULL |
| 当日交易 | buy=12 / sell=10 |

## 2 Phase 1 · P0 活体验证证据矩阵

| 检查 | 判定 | 证据 |
|---|---|---|
| A0 健康/session | PASS | `/health` ok；session 5 active |
| A0 完整快照读取 | PASS | DecisionSnapshot=31530 |
| A1 score 审计活体 | PASS | 全部 31530 条快照 `score_method_audit_ok=true`，unknown 计数=0；三 ABR（impact/liquidity/intraday）class 均 `rule_based`；manifest `score_audit.unknown_triggered=0` |
| A2 OPEN/ADD 全量收口 | PASS | 全量 actionable=2662，outcomes=`ordered:12, capacity_blocked:1913, cooldown:711, window_blocked:25, load_guard_blocked:1`；**静默失败=0**；`pending_after_finalize=0`；manifest 最近一次运行守恒 PASS（actionable=0=0+0+Σ{}）|
| A3 槽位 | PASS | `query_ok=true`、`occupied=10 ≤ max=10`、positions=10 |
| A4 守恒 | PASS | `signal_ensemble.raw=73 = independent(69) + mutex_suppressed(4)`（最近一次运行）；occupied=10 = positions(10) ∪ open_uncertain(0) |
| A5 mutex 独立族语义 | PASS | 新快照中同族多 ABR 同时触发均被压制（suppressed=4）；独立族<各自 min 门槛仍 OPEN/ADD 的=0；当日 12 笔 OPEN 均独立族=2 |
| A6 交易日 time stop | PASS | 7 笔 time-stop 卖单全部 `holding_trading_days=1`、`calendar_source=gm_provider`、buy_date=09-03；日历 status=ok、coverage=true、skipped=false |
| 归因守恒 | PASS | gross/net delta=1.8e-12（V9 容差内），attributed=511 / unattributed=336（历史不变，非回归）|

> 复判说明：脚本 A6 `time_stop_sells=7` 为 10 笔卖出中 trigger=`intraday_time_stop` 的 7 笔，另外 3 笔 trigger=`intraday_exit_signal`（正收益 708/286/-203）。

## Phase 2 · 当日累计数据（已写回 index.json）

- 决策：31530（open=2133、add=529、block_new=9835、hold=18971、exit=62）——open 2133 中仅 12 笔 actionable ordered。
- 买入 12 笔中 2 笔被撤单：600059（score 1.0000，09:47→10:29 撤）、002173（score 0.7293，09:47→10:08 撤），均 `rejection_reason=0` no_error，**非拒单、非静默失败**；其余 10 笔 filled 与收盘 positions 完全一致（10/10 占满）。
- CLOSED round-trip 10 笔 net=**-29.00**（全部 entry 09-03→sell 09-04，hd=1）；累计 CLOSED=20、net=+35.00-29.00=**+6.00**；OPEN=10。
- 分数分桶（CLOSED entry score）：entry-09-02 批 `[0.5897, 0.8025]`（10 笔，昨日收盘）；entry-09-03 批 `[0.6593, 0.9264]`（10 笔，今日闭环，raw_scores 完整）。
- tail：primary=`tail_execution_continuation` 的 actionable 样本 **0**（连续 3 日无 tail 相关 blocked）。

## Phase 3 · 六问缺口（沿用今日数据）

| 问 | 当日数据 | 状态 |
|---|---|---|
| 1 impact 参数效果 | 未达 5 交易日门槛（当前 3）；当日 impact_sweep_recovery 承接 7 笔净 -820、dragon_tiger 3 笔 +791；entry_route 累计 impact 净 -3039.9（含 P0 前历史） | OBSERVATIONAL_ONLY，未达门槛 |
| 2 tail 必要性 | tail actionable=0 | 数据不足 |
| 3 分数-净收益单调性 | CLOSED=20（门槛 100），交易日 3/20 | NOT_READY |
| 4 tail 预留槽位/现金 | 依赖问 2；无 tail blocked 样本 | 不足 |
| 5 调参证据 | 无 20 交易日重放 | NOT_READY（不调参） |
| 6 持有期结构 | CLOSED 20 笔全部 hd=1，交易窗口 3/10 | 需再等 ≥7 个交易日 |

预计缺口：问 1 还需 ≥2 个完整交易日到初步观察门槛；问 3/6 按当前节奏（10 笔/日）约需 8 个交易日 CLOSED≥100 / 50。

## 记录

- 无生产级 FAIL → 未触发 §5.3，未动 session/持仓/参数/Sweep；检查脚本无需修正（今日直接 PASS=16/0 FAIL，脚本修正闭环于 09-03 生效）。
- 新增观察点（不阻断，供后续回归）：2 笔 score≥0.72 的 OPEN 被券商撤单（600059/002147，reason 0 no_error），等待后续日是否复现撤单模式。
- 证据目录：`docs/harness/postmarket-evidence/raw/20260904-session-5/`；索引 `index.json` 已读回核对（round_trips.closed=20、trade_days=3、SHA-256 已存）。