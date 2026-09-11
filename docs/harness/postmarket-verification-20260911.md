# 模拟盘盘后验证报告 2026-09-11

> 对齐：P0 结构修正（`paper-trading-order-behavior-correction-plan-20260831.md`）上线后第八个完整交易日；ABR mutex（`abr_tick`）live 生效第八日；T8（涨停价买单保留）上线后第三个完整交易日。

## 结论

**P0 生产语义全数通过：25641 条完整决策快照 0 静默失败；OPEN/ADD 全量合法收口（ordered 4 / cooldown 594 / window_blocked 17，pending_after_finalize=0）；A1~A6 与归因守恒全部 PASS。检查脚本复核 PASS=16 FAIL=0 WARN=0（本会话重跑复核一致）。**

**当日 11 笔交易（buy 4 全部 filled；sell 7 全部 filled）。当日新开仓 4 笔全部成交（primary 全部 dragon_tiger，scores 0.7925~0.9830）；time-stop/exit 卖出 7 笔全部成交。FIFO 闭环 7 笔全部 entry 09-09/09-10 → sell 09-11：6 笔 hd=1 + 1 笔 hd=2（000020，昨日 expired time-stop 卖单今日成交收口），合计净收益 **-3245.00**，与归因当日合计（-3245.0，delta=0）双口径一致。收盘权益 96,578.63（现金 58,848.63 + 市值 37,730.00，浮盈 +540），P0 后窗口累计（归因口径）**-6,223.00**。当日为 P0 上线以来单日最大亏损日。**

## 1 验证环境

| 项 | 值 |
|---|---|
| 服务 | `q_hunter_app`；API 经 ssh 隧道 `127.0.0.1:44000`（本机不在 192.168.100.x） |
| session | 5（active，group 4，08-02 启动；last_intraday_tick_at 正常） |
| 完整决策 | 25641 条（103.7MB，SHA-256 `17fc8ed6…` 存 index.json，含 linked_trade_id=NULL） |
| 当日交易 | buy 4（filled 4）/ sell 7（filled 7；time_stop 4 + exit_signal 3） |
| 收盘权益 | 96,578.63（现金 58,848.63 + 市值 37,730.00，浮盈 +540.00，4 持仓） |

## 2 Phase 1 · P0 活体验证证据矩阵

| 检查 | 判定 | 证据 |
|---|---|---|
| A0 健康/session | PASS | `/health` ok；session 5 active |
| A0 完整快照读取 | PASS | DecisionSnapshot=25641（重跑复核一致） |
| A1 score 审计活体 | PASS | 当日 ABR 决策 score_method_classes 非 rule_based=0；unknown 合计=0；audit_ok 异常=0；manifest `score_audit.unknown_triggered=0` |
| A2 OPEN/ADD 全量收口 | PASS | 全量 actionable=615：`ordered:4, cooldown:594, window_blocked:17`；**静默失败=0**；pending_after_finalize=0；manifest 最近一次运行守恒（actionable=0 计算值=0）。今日 0 笔 cash_blocked（昨日 89），持仓清至 4 只后现金充裕（5.88 万） |
| A3 槽位 | PASS | `query_ok=true`、`occupied=4 ≤ max=10`、positions=4、open_or_uncertain=0 |
| A4 守恒 | PASS | `occupied=4 = positions(4) ∪ open_uncertain(0)`；`signal_ensemble.raw=40 = independent(28) + mutex_suppressed(12)`（最近一次运行） |
| A5 mutex 独立族语义 | PASS | 未压制残留=0；族计数异常=0；open/add 615 笔中独立族低于各自门槛的=0；今日 4 笔 ordered 决策独立族均≥2（dragon_tiger + opening_auction_continuation 等） |
| A6 交易日 time stop | PASS | time-stop 卖单 4 笔（15257/600403、15258/600121、15262/000020、15263/002172）：holding_trading_days=1~2、calendar_source=gm_provider、字段异常=0；日历 status=ok、coverage_complete=true、skipped=false（actual 09-04~09-18）。**昨日 000020 expired 卖单今日以市价重新处置并成交（-1015.00），time-stop 交易日口径端到端闭环** |
| 归因守恒 | PASS | gross/net delta=0.0；attributed=621 / unattributed=337（`no_fifo_buy_lots=247`、`no_triggered_hunt=90`，均为 P0 前历史） |

## 3 Phase 2 · 累计数据（index.json 已更新并读回验证）

- 决策 25641：open=6、add=609、hold=16839、block_new_entry=8164、exit=23。OPEN/ADD actionable=615，全部合法收口。
- FIFO 闭环（读回验证）：CLOSED=51（44+7）、OPEN=4（今日新开 600744/603601/000823/000565）、net=-1934.00-3245.00=**-5179.00**。
- 今日闭环 7 笔明细（entry_score → net）：

| sell | symbol | entry 日期 | entry_score | primary | net | hd |
|---|---|---|---|---|---|---|
| 15257 | 600403 | 09-10 | 0.7659 | opening_auction_continuation | -567.00 | 1 |
| 15258 | 600121 | 09-10 | 0.7337 | opening_auction_continuation | -660.00 | 1 |
| 15259 | 002349 | 09-10 | 0.9955 | dragon_tiger | -437.00 | 1 |
| 15260 | 000980 | 09-10 | 0.9519 | dragon_tiger | -336.00 | 1 |
| 15261 | 002155 | 09-10 | 0.8857 | dragon_tiger | -90.00 | 1 |
| 15262 | 000020 | 09-09 | 0.7462 | opening_auction_continuation | -1015.00 | 2 |
| 15263 | 002172 | 09-10 | 0.7272 | opening_auction_continuation | -140.00 | 1 |

- 分桶：entry260909 批 closed=4（补 15262，net=-1260.0）；entry260910 批 closed=6（net=-2230.0，win_rate=0）；新增 entry260911 批 n=6（scores 0.7925~0.9830，closed=0）。holding_days_dist：hd=1×50、hd=2×1。
- tail：primary=`tail_execution_continuation` 的 actionable 决策 **0**；当日 tail 信号 triggered 决策数亦为 0（全窗口连续第 8 个交易日）。
- 当日新开仓 4 笔 primary trigger 全部 dragon_tiger（600744 0.9830、603601 0.8048、000823 0.7925、000565 0.8896），全部成交。持仓 4 只全部为 09-11 开仓。

## 4 观察项（非阻断）

① **单日集中亏损与高分离仓负相关**：今日 7 笔卖出 6 笔亏损，其中 5 笔为 09-10 开仓、1 笔为 09-09 开仓（000020），且均以 time-stop/exit_signal 在开盘集合竞价后快速离场。09-10 批 6 笔闭环 0 胜（net -2230），与 09-02/03 批（+35/-29）形成明确方向转弱；P0 窗口累计亏损的 70%（-3245/-6223）发生今日。样本仍不足以分离「市场日效应」与「分数失效」，继续观察。
② **昨日观察项闭环确认**：000020 time-stop expired 卖单今日重新处置成交（上一报告观察项②关闭）；002815 撤单后未重挂行为未再出现（今日无 stale cancelled 买单）。

## Phase 3 · 六问（样本量/门槛）

| 问 | 当日 | 状态 |
|---|---|---|
| 1 impact 参数效果 | 交易日 8/5（初步观察达标）；impact 窗口累计 net **-2007.03**（每日：-987.98/+15.23/-138.34/-501.78/+145.10/-140.55/-101.78/-296.94）。今日 -296.94（存量仓退出，无新 impact 开仓） | **OBSERVATIONAL_ONLY**：提前门槛需 ≥10 交易日/CLOSED≥80/每桶≥20——现 8 日、CLOSED=51，按最近 8 日速度（≈6.4 笔/日）约还需 5 个交易日；不满足回退标准门槛（20 日/CLOSED≥100，约还需 8 日） |
| 2 tail 必要性 | tail actionable=0（连续 8 交易日 triggered=0） | 非收敛裁决路径（KEEP_CURRENT）需连续 ≥10 完整交易日；还差 2 个交易日 |
| 3 分数-净收益单调性 | CLOSED=51 <80/100 | NOT_READY。FIFO 逐笔口径（窗口 61 单 lot 闭环，含 08 月存量 entry）Spearman(score, net)=**-0.2406**；前后半窗 -0.2964 / +0.0576 方向不一致；Q4（最高分桶）均值 -161.1 最差、Q1 均值 -5.7 最好——**负单调趋势在逐笔口径下成立但前后窗不一致，即便样本达标也不满足提前裁决的一致性条件**。单笔极值：worst -1015（score 0.7462，Q2）、best +708（score 0.8884，09-03） |
| 4/5 tail 槽位与重放 | 无样本 | 不足（重放候选 `{0.30,0.25,0.20}` 挂靠问 1/5 离线重放，不阻塞问 2/4 关闭） |
| 6 持有期结构 | 后窗口交易日 8/10；CLOSED 51 中 hd=1×50、hd=2×1 | 不足（需 ≥10 交易日，还差 2） |

预计缺口：问 1/3 提前门槛约 5 个交易日（标准门槛约 8 日）；问 6 与问 2 非收敛裁决均还差 2 个交易日（09-15、09-16）。

## 记录

- 无生产级 FAIL → 未触发 §5.3；未动 session/持仓/参数/Sweep。
- Profit Sweep 未受影响：principal=100,000、profit_high_water=113,026.03、swept_total=6,000、pending/inflight=0、realization enabled；结算 scheduler 今日已完成（completed_at=15:59:10）。
- 证据目录 `docs/harness/postmarket-evidence/raw/20260911-session-5/`（decisions.json 103.7MB、trades/session/positions/4×attribution/sweep 原文 + postmarket-check.txt；SHA-256 全套存 index.json 并读回断言核对：closed=51、net=-5179.00、entry260910 closed=6、entry260911 n=6、trade_days=8、tail 连续 8 日=0）。
- 归因与 FIFO 双口径交叉验证：当日 -3245.0（归因）= -3245.0（FIFO 闭环，15262 计入 entry260909 批）；P0 后窗口归因 -6223.0 与 entry 批 FIFO -5179.0 的差 -1044.0 来自 08 月存量持仓在 09-02 后的实现盈亏（归因按卖出日计入），口径差异非数据缺陷。
- 0911 当日 API 原始响应重拉幂等比对：9/11 文件字节级一致（trades/attribution×4/positions/session/sweep-ledger）；仅 sweep-status 因 observed_at/age_seconds 时间戳字段自然变化，业务数值（principal/high-water/swept/结算状态）读回一致。
