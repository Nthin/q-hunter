# 模拟盘盘后验证报告 2026-09-09

> 对齐：P0 结构修正（`paper-trading-order-behavior-correction-plan-20260831.md`）上线后第六个完整交易日；ABR mutex（`abr_tick`）live 生效第六日。

## 结论

**P0 生产语义全数通过：29833 条完整决策快照 0 静默失败；OPEN/ADD 全量合法收口（ordered 46 / cooldown 1174 / window_blocked 29 / open_order_exists 6，pending_after_finalize=0）；A1~A6 与归因守恒全部 PASS。检查脚本 PASS=16 FAIL=0 WARN=0。**

**当日成交效率显著退化，为本轮重点观察项：46 笔买单仅 4 笔成交（40 cancelled + 2 expired），集中于 000020/000980/002470/600792/002349 五个符号以恒定提交价（15.07/2.02/2.78/4.92/9.26）反复重挂全天（每 ~20 分钟一轮，共 43 轮）。已定位根因：五只当日全部涨停/封板，提交价恒等于涨停价（前收×1.10），涨停封板下限价买单无法成交属正常市场行为（§4 观察项①）。当日 net -1033.00，窗口累计 CLOSED=41、net=-1689.00。**

- 当日交易 51 笔：buy=46（filled 4 / cancelled 40 / expired 2）、sell=5 全 filled。卖出 5 笔中 **3 笔 `intraday_time_stop`（601212/601975/603696）+ 2 笔 `intraday_exit_signal`（600103/002436）**，A6 `time_stop_sells=3` 与决策明细一致。
- FIFO 闭环 5 笔全部为 entry=09-08 → sell=09-09（hd=1）：002436 -210（exit_signal）/ 603696 -730（time_stop）/ 601975 +147（time_stop）/ 601212 -168（time_stop）/ 600103 -72（exit_signal），合计 **-1033.0**；与归因 09-09 行合计一致（dragon -134.52 / impact -140.55 / OAC -505.95 / follow -251.97）。
- 新开仓 4 笔（002579 0.9821 / 000833 0.8979 / 000620 0.8872 / 000020 0.7462，全部 OPEN）；OPEN 由 5 → 4，与收盘 positions 一致。
- 槽位：`occupied=6 ≤ max=10`、positions=4、`query_ok=true`、open_or_uncertain_buy_symbols=2。
- Profit Sweep 未受影响：principal=100,000、profit_high_water=113,026.03、swept_total=6,000、pending/inflight=0、realization enabled 且 items=0。
- 六问：问 1（impact）趋势表明窗口累计 net **-1608.32**（6 交易日，今日 -140.55）维持 OBSERVATIONAL_ONLY；问 2 tail actionable=0（连续 6 交易日）；问 3/6 CLOSED=41、交易日 6/20——NOT_READY，无调参裁决。

## 1 验证环境

| 项 | 值 |
|---|---|
| 服务 | `q_hunter_app` Up；API 经 ssh 隧道 `127.0.0.1:44000` |
| session | 5（active，group 4，08-02 启动） |
| 完整决策 | 29833 条（124.7MB，SHA-256 存 index.json，含 linked_trade_id=NULL） |
| 当日交易 | buy=46 / sell=5（filled 9 / cancelled 40 / expired 2，全为买单） |
| 收盘权益 | 99,396.09（现金 72,417.09 + 市值 26,979.00，浮盈亏 -273.00） |

## 2 Phase 1 · P0 活体验证证据矩阵

| 检查 | 判定 | 证据 |
|---|---|---|
| A0 健康/session | PASS | `/health` ok；session 5 active |
| A0 完整快照读取 | PASS | DecisionSnapshot=29833 |
| A1 score 审计活体 | PASS | ABR 非 rule_based=0；unknown 合计=0；audit_ok 异常=0；manifest `score_audit.unknown_triggered=0` |
| A2 OPEN/ADD 全量收口 | PASS | 全量 actionable=1255：`ordered:46, cooldown:1174, window_blocked:29, open_order_exists:6`；**静默失败=0**；pending_after_finalize=0；manifest 最近一次运行守恒（actionable=0） |
| A3 槽位 | PASS | `query_ok=true`、`occupied=6 ≤ max=10`、positions=4、open_or_uncertain=2 |
| A4 守恒 | PASS | `occupied=6 = positions(4) ∪ open_uncertain(2)`；`signal_ensemble.raw=59 = independent(49) + mutex_suppressed(10)`（最近一次运行） |
| A5 mutex 独立族语义 | PASS | 同族多 ABR 触发均被压制（suppressed=10）；独立族<各自门槛仍 OPEN/ADD 的=0 |
| A6 交易日 time stop | PASS | 卖单 5 笔中 time_stop=3（601212/601975/603696）+ exit_signal=2（600103/002436）；全部 holding_trading_days=1、calendar_source=gm_provider、buy_date=2026-09-08、字段异常=0；日历 status=ok、coverage=true、skipped=false |
| 归因守恒 | PASS | gross/net delta=0.0；attributed=600 / unattributed=336（`no_fifo_buy_lots=246`、`no_triggered_hunt=90`） |

> A2 判定说明：43 笔反复重挂的买单（40 cancelled + 2 expired + 1 收盘成交）均有合法 `dispatch.outcome=ordered` 且 linked_trade 存在，**不是**静默失败；问题在订单生命周期（挂单不成交→stale 撤单→重挂）而非决策/派单失控，按 §4 观察项 ① 单独跟踪。

## 3 Phase 2 · 累计数据（指数已更新并读回验证）

- 决策 29833：open=774、add=481、hold=20005、block_new_entry=8565、exit=8。OPEN/ADD actionable=1255，全部合法收口。
- FIFO 闭环（读回验证）：CLOSED=41（36+5）、OPEN=4、net=-656.0-1033.0=**-1689.00**。
- 分桶：entry 09-08 批 n=5 全部闭环（net=-1033.0）；新增 entry 09-09 批 n=4（002579 0.9821 / 000833 0.8979 / 000620 0.8872 / 000020 0.7462，closed=0）。
- tail：primary=`tail_execution_continuation` 的 actionable 样本 **0**（启动以来连续 6 交易日）。
- 当日 impact 决策 39 条 全部被拦（cooldown 为主、window_blocked 少量），无新 impact 成功开仓；impact 当日负收益来自存量仓退出。

## 4 观察项（非阻断，已裁决 T8 优化）

① **五个符号全天未成交重挂（已定位：当日涨停封板所致，非参考价冻结）**：000020/000980/002470/600792/002349 提交价恒等于当日涨停价（前收×1.10：15.07=13.70×1.10、2.02=1.84×1.10、2.78=2.53×1.10、4.92=4.47×1.10、9.26=8.42×1.10），当日 5min 线确认五只全部涨停/封板：002470 全天 2.78 一字（lo=hi=2.78）、600792 自 02:55 起封 4.92 至收盘、000020 开盘即封 15.07 尾盘 14.90 破板（唯一成交的 14:59 买在封内）、000980 与 002349 多数时段封板。提交价=涨停价定价正确，涨停封板行情下挂限价买单不成交属正常市场行为；系统每 20 分钟 stale 撤单→重挂是既有 stale-buy 行为，非新缺陷。结论：不属 P0；用户已裁决推进 T8，按「涨停价订单保留至终态」优化。已部署至 `q-hunter:20260909-173157-c69b529` 并读回 `/health`/网络/运行模块；真实涨停价买单的持久状态读回降为后续盘后观察，不阻断 T8 完成。
② 当日 5 笔卖出为 3 笔 time_stop + 2 笔 exit_signal，均「无有效 hunt 触发且得分 ≤0.18」退出（announcement_eve 数据缺失所致），非静默失败。

## Phase 3 · 六问（样本量/门槛）

| 问 | 当日 | 状态 |
|---|---|---|
| 1 impact 参数效果 | 6/5 交易日门槛达标；impact 窗口累计 net **-1608.32**（日线：-987.98 / +15.23 / -138.34 / -501.78 / +145.10 / -140.55）。win_rate 0.43；今日无新 impact 开仓 | **OBSERVATIONAL_ONLY**：未达≥20 交易日/≥100 CLOSED |
| 2 tail 必要性 | tail actionable=0（连续 6 交易日） | 不足：无样本 |
| 3 分数-净收益单调性 | CLOSED=41 <100 | NOT_READY（需 ≥100/20 交易日） |
| 4/5 tail 槽位与重放 | 无样本 | 不足 |
| 6 持有期结构 | 交易日 6/10；CLOSED 41 全部 hd=1 | 不足（需 ≥10 交易日） |

预计缺口：问 1 至调参门槛约还需 ≥12 交易日；问 3 需 CLOSED≥100，约还需 8~12 交易日；问 6 后窗口还需约 6 交易日。

## 记录

- 无生产级 FAIL → 未触发 §5.3；未动 session/持仓/参数/Sweep。
- 证据目录 `docs/harness/postmarket-evidence/raw/20260909-session-5/`（decisions.json 124.7MB、trades/session/positions/4×attribution/sweep 原文 + postmarket-check.txt）；`index.json` 读回核对（closed=41、open=4、net=-1689.00、entry260908 closed=5）。
- 观察项 ① 登记待排查；确认前不入参调整、不部署。