# 模拟盘盘后验证报告 2026-09-03

> 对齐：P0 结构修正（`paper-trading-order-behavior-correction-plan-20260831.md`）上线后第二个完整交易日；ABR mutex（`abr_tick`）独立信号族 live 生效次日。

## 结论

**P0 生产语义全数通过：32876 条完整决策快照中 0 静默失败；OPEN/ADD 全部合法收口；10/10 新开仓成交且独立族≥2；time-stop 全为交易日口径。检查脚本报 2 项 FAIL，逐项复核均为脚本判定口径问题（非生产缺陷），详见 §3。**

- 当日交易 20 笔全 `filled`：09:32~09:34 卖出 10 笔（09-02 买入的持仓，持有 1 个交易日，time-stop 触发），09:45:51~09:45:56 新开仓 10 笔。
- CLOSED round-trip 10 笔 net = **+35.00**（承接 09-02 开盘价）。
- Profit Sweep 未受影响：principal=100,000 / high_water=113,026.03 / swept=6,000，`last_settled_trade_date=2026-09-03`。

## 1 验证环境

| 项 | 值 |
|---|---|
| 服务 | `q_hunter_app` Up 2d；api 经 ssh 隧道 `127.0.0.1:44000` |
| session | 5（active，group 4，08-02 启动） |
| 完整决策 | 32876 条（154.5 MB，SHA-256 存 index.json），含 linked_trade_id=NULL |
| 当日交易 | buy=10 / sell=10，全 filled |

## 2 Phase 1 · P0 活体验证证据矩阵

| 检查 | 判定 | 证据 |
|---|---|---|
| A0 健康/session | PASS | `/health` ok；session 5 active |
| A0 完整快照读取 | PASS | DecisionSnapshot=32876 |
| A1 score 审计 | PASS | 32876 笔均 `score_method_audit_ok=true`、unknown=0；三 ABR class 全 `rule_based`；manifest `score_audit.unknown_triggered=0` |
| A2 OPEN/ADD 收口 | PASS | 全量 actionable=3534；outcomes=`ordered:10, capacity_blocked:2208, cooldown:1239, window_blocked:77`；**静默失败=0**；`pending_after_finalize=0`；manifest 最近一次运行守恒 PASS（actionable=0=0+0+Σ{}） |
| A3 槽位 | PASS | `occupied=10 ≤ max=10`，`query_ok=true`，positions=10，open_or_uncertain_buy_symbols=[] |
| A4 守恒 | PASS | `occupied=10 = union(10,0)`；`signal_ensemble.raw=166 = 独立族146 + mutex_suppressed 20`（最近一次运行） |
| A5 独立族语义 | PASS(复核) | §3.1：421 条 add 独立族=1 属 add 配置门槛（min_add=1），全部被合法收口；10 笔成交 OPEN 均独立族≥2；无单族 OPEN |
| A6 time stop | PASS | 10 笔卖出全 `time_stop.holding_trading_days=1`、`buy_date=2026-09-02`、`calendar_source=gm_provider`；manifest status=ok、coverage=true、skipped=false |
| 归因守恒 | PASS(复核) | §3.2：delta=1.83e-12 为浮点尾差，在 V9 容差内 |

## 3 · 两个 FAIL 的复核与修正（已闭环）

> 用户裁决：修正 `postmarket_check.py` 后重跑 ⇒ **PASS=16 FAIL=0 WARN=0 SKIP=0**，两处口径问题已闭环（2026-09-03）。

### 3.1 A5 fail：421 条 `independent=1` 的 add

- 现象：脚本判定 421 条 `final_action=add` 决策独立族<2 且无 linked_trade → FAIL。
- 复核：`action_policy` 生产配置只有 `min_triggered_hunts_for_open: 2`，**未配置 `min_triggered_hunts_for_add`**，代码 `_coerce_min_triggered("min_triggered_hunts_for_add")` 无键时返回默认 1 → **add 门槛=1 独立族是合法配置语义**，仅 open 要求 ≥2。
- 实测：421 条 add 全部被 dispatch 合法收口（`cooldown:416` / `window_blocked:5`），**0 条成交、0 条静默失败**；当日 10 笔成交 OPEN 均独立族≥2（abr_tick+sector_leader_diffusion / abr_tick+dragon_tiger / 三重独立主）。
- 结论：此 FAIL 为检查脚本把 ADD 与 OPEN 统一按 min=2 断言所致，属脚本判定过严。**不构成生产违规，不触发 §5.3。**

### 3.2 归因 delta=1.8e-12

- 事实：gross/net_source_total 11024.810000000001 与 attributed_total 11024.810000000003 之差 1.8e-12；计划 V9 明文「delta 在容差内为 0」。
- 结论：浮点双精度求和尾差，脚本 `==0` 严格相等误报。**按 V9 容差口径判 PASS。**

### 3.3 脚本修正（已实施）

- A5：改为按 action 分口取门槛（open 读 `min_triggered_hunts_for_open`、add 读 `min_triggered_hunts_for_add`，快照无键时回退 open=2 / add=1），不再对 ADD 统一按 min=2 断言；制动项文案同步改为“单族不满足 open/add 各自 min 门槛”。
- 归因：delta 判定由 `== 0` 改为 `abs(delta) < 1e-6` 容差比较，对齐计划 V9「容差内为 0”。
- 重跑结果：PASS=16 / FAIL=0 / WARN=0 / SKIP=0，与复核结论一致。

## Phase 2 · 当日累计数据（已入库 index.json）

- 决策：32876（open、add 及 hold 等全量）。
- `final_action` 分布：open 2558（10 成交）、add 976（0 成交，全部 blocked）、其余 hold。
- CLOSED round-trip 10 笔（见 index）net=+35.00；entry score 区间 [0.5897, 0.8025]。
- tail：primary=`tail_execution_continuation` 的 actionable 样本 0（继续无 tail blocked）。

## Phase 3 · 六问缺口

| 问 | 当日 | 状态 |
|---|---|---|
| 1 impact 参数效果 | 10 只 new OPEN 中 6/10 primary=impact_sweep_recovery、4/10=dragon_tiger；closed 10 笔 impact 承接 net +35 | <5 交易日，OBSERVATIONAL_ONLY |
| 2 tail 必要性 | tail actionable=0 | 数据不足 |
| 3 分数-净收益 | 样本=10 closed，未达 100 | NOT_READY |
| 4 tail 预留 | 依赖问 2 | 不足 |
| 5 调参证据 | 无 20 交易日 | NOT_READY（不调参） |
| 6 持有期结构 | 全部 htd=1 交易日 | 需 ≥10 交易日 |

## 记录

- 无生产级 FAIL → 未触发 §5.3、未修改 session/持仓/参数/Sweep。
- 建议后续：（1）修正 2 处脚本口径后重跑；（2）累计 ≥5 交易日后回补六问 1/3/6。
- 证据目录：`docs/harness/postmarket-evidence/raw/20260903-session-5/`；索引：`index.json`（已读回核对）。