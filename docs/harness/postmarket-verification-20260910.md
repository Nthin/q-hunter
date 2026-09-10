# 模拟盘盘后验证报告 2026-09-10

> 对齐：P0 结构修正（`paper-trading-order-behavior-correction-plan-20260831.md`）上线后第七个完整交易日；ABR mutex（`abr_tick`）live 生效第七日；T8（涨停价买单保留）上线后首个完整交易日。

## 结论

**P0 生产语义全数通过：26092 条完整决策快照 0 静默失败；OPEN/ADD 全量合法收口（ordered 7 / cooldown 582 / cash_blocked 89 / window_blocked 21 / time_stop_exit 1 / price_invalid 1，pending_after_finalize=0）；A1~A6 与归因守恒全部 PASS。检查脚本 PASS=16 FAIL=0 WARN=0。**

**当日 11 笔交易（buy 7：6 filled + 1 cancelled；sell 4：3 filled + 1 expired）。FIFO 闭环 3 笔全部 entry=09-09 → sell=09-10（hd=1）：002579 +80 / 000620 -260 / 000833 -65，合计 -245.00；与归因 09-10 行合计（-245.0，delta=0）双口径一致。收盘权益 97,119.52（浮亏 -2,251），P0 后窗口累计（归因口径）-2,978.00。**

## 1 验证环境

| 项 | 值 |
|---|---|
| 服务 | `q_hunter_app`；API 经 ssh 隧道 `127.0.0.1:44000`（本机不在 192.168.100.x） |
| session | 5（active，group 4，08-02 启动；last_daily_executed_at=09-10T07:00Z） |
| 完整决策 | 26092 条（109.4MB，SHA-256 存 index.json，含 linked_trade_id=NULL） |
| 当日交易 | buy 7（filled 6 / cancelled 1）/ sell 4（filled 3 / expired 1） |
| 收盘权益 | 97,119.52（现金 40,840.52 + 市值 56,279.00，浮盈亏 -2,251.00，7 持仓） |

## 2 Phase 1 · P0 活体验证证据矩阵

| 检查 | 判定 | 证据 |
|---|---|---|
| A0 健康/session | PASS | `/health` ok；session 5 active |
| A0 完整快照读取 | PASS | DecisionSnapshot=26092 |
| A1 score 审计活体 | PASS | ABR 非 rule_based=0；unknown 合计=0；audit_ok 异常=0；manifest `score_audit.unknown_triggered=0` |
| A2 OPEN/ADD 全量收口 | PASS | 全量 actionable=701：`ordered:7, cooldown:582, cash_blocked:89, window_blocked:21, time_stop_exit:1, price_invalid:1`；**静默失败=0**；pending_after_finalize=0；manifest 最近一次运行守恒（actionable=0 计算值=0） |
| A3 槽位 | PASS | `query_ok=true`、`occupied=7 ≤ max=10`、positions=7、open_or_uncertain=0 |
| A4 守恒 | PASS | `occupied=7 = positions(7) ∪ open_uncertain(0)`；`signal_ensemble.raw=41 = independent(32) + mutex_suppressed(9)`（最近一次运行） |
| A5 mutex 独立族语义 | PASS | 当日多 ABR 同触发 3158 决策均正确压制（如 2184644：raw=[impact, follow] → suppressed=[follow]，families=[abr_tick]）；open/add 701 笔独立族<各自门槛的=0；`abr_tick` 在 families 中每决策 ≤1 次 |
| A6 交易日 time stop | PASS | time-stop 卖单 1 笔（15249/000020）：holding_trading_days=1、calendar_source=gm_provider、buy_date=09-09、字段异常=0；日历 status=ok、coverage=true、skipped=false。卖单挂 13.64 未成交 expired（15:00 收盘终结），000020 仍持仓 500 股（读回 positions） |
| 归因守恒 | PASS | gross/net delta=0.0；attributed=610 / unattributed=337（`no_fifo_buy_lots=247`、`no_triggered_hunt=90`） |

> A6 说明：time-stop 卖单 expired 属订单生命周期正常终结（限价单未成交至收盘过期），非决策/派单缺陷；持仓 000020 由 T+1 交易日 time-stop 口径在后续交易日继续处置（今日决策 2209204 显示同周期 ADD 已被 `time_stop_exit` 压制：「同周期 time_stop 退出，压制 ADD」，语义正确）。

## 3 Phase 2 · 累计数据（index.json 已更新并读回验证）

- 决策 26092：open=100、add=601、hold=15162、block_new_entry=9632、exit=597。OPEN/ADD actionable=701，全部合法收口。
- FIFO 闭环（读回验证）：CLOSED=44（41+3）、OPEN=7、net=-1689.00-245.00=**-1934.00**。
- 今日闭环 3 笔（entry 09-09 批 dragon_tiger 开仓）：002579 score 0.9821 → +80 / 000620 0.8872 → -260 / 000833 0.8979 → -65，全部 `intraday_exit_signal` 卖出、hd=1。
- 分桶：entry260909 批 n=4 closed=3 net=-245.0（剩 000020 OPEN）；新增 entry260910 批 n=6（scores 0.7272~0.9955，closed=0）。
- tail：primary=`tail_execution_continuation` 的 actionable 决策 **0**（启动以来连续 7 交易日；当日 tail 信号 triggered 决策数亦为 0）。
- 当日新开仓 6 笔 primary trigger：opening_auction_continuation×3（002172/600121/600403）、dragon_tiger×3（000980/002349/002155）；全部独立族≥2、全部成交。持仓 7 只全部为 09-09/09-10 开仓。

## 4 观察项（非阻断）

① **002815 撤单后未重挂**：买单 15250（dragon_tiger open，score 0.9436，提交价 17.7）09:56 stale 撤单（cancelled，非涨停保留——`extra` 无 `limit_up_buy_hold` 标记）；仅 09:37 一次重试被 cooldown 拦截，此后全天 230 条决策为 avoid 触发 `false_breakout_trap`（221 条）等 block_new_entry，不再进入派单。链路完整（决策→dispatch→trade 均可读回），非静默失败；撤单后避免逻辑是否合理待后续样本积累再评估。
② **000020 time-stop 卖单 expired**：挂 13.64 低于当日成交区间未成交，收盘 expired；持仓仍 500 股。time-stop 语义（交易日口径、日历 ok）验证通过，退出未完成属市场执行层面，下一交易日 time-stop 继续生效。

## Phase 3 · 六问（样本量/门槛）

| 问 | 当日 | 状态 |
|---|---|---|
| 1 impact 参数效果 | 交易日 7/5（初步观察达标）；impact 窗口累计 net **-1710.10**（每日：-987.98/+15.23/-138.34/-501.78/+145.10/-140.55/-101.78）。今日 -101.78（存量仓退出，无新 impact 开仓） | **OBSERVATIONAL_ONLY**：距 ≥20 交易日 / ≥100 CLOSED 尚缺 13 交易日 |
| 2 tail 必要性 | tail actionable=0（连续 7 交易日） | 不足：无样本 |
| 3 分数-净收益单调性 | CLOSED=44 <100 | NOT_READY（需 ≥100/20 交易日）。趋势注记：高分桶（09-08 批 0.715~0.961 net -1033、09-09 批 closed 部分 -245）连续两批负收益，与 09-02/03 批（+35/-29）方向转弱 |
| 4/5 tail 槽位与重放 | 无样本 | 不足 |
| 6 持有期结构 | 后窗口交易日 7/10；CLOSED 44 全部 hd=1 | 不足（需 ≥10 交易日，还差 3） |

预计缺口：问 1/3 至调参门槛按最近 7 日平均闭环速度（约 6.3 笔/日）约还需 9 个交易日；问 6 还差 3 个交易日；问 2 tail 自启动以来无 actionable 样本，无进度可计。

## 记录

- 无生产级 FAIL → 未触发 §5.3；未动 session/持仓/参数/Sweep。
- Profit Sweep 未受影响：principal=100,000、profit_high_water=113,026.03、swept_total=6,000、pending/inflight=0、realization enabled；结算 scheduler 今日已完成（completed_at=15:59:13）。
- 证据目录 `docs/harness/postmarket-evidence/raw/20260910-session-5/`（decisions.json 109.4MB、trades/session/positions/4×attribution/sweep 原文 + postmarket-check.txt；SHA-256 存 index.json）；`index.json` 读回断言核对（closed=44、open=7、net=-1934.00、entry260909 closed=3、entry260910 n=6、trade_days=7）。
- 归因与 FIFO 双口径交叉验证：当日 -245.0（归因）= -245.0（FIFO 闭环）；P0 后窗口归因 -2978.0 与 P0 后 entry 批 FIFO -2263.0 的差 -715.0 来自 08 月存量持仓在 09-02 后的实现盈亏（归因按卖出日计入），口径差异非数据缺陷。
