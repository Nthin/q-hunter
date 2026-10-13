# 2026-09-30 盘后验证（session 5，P0 后第十九个交易日）

**结论**：结构 PASS=24 / FAIL=0 / WARN=1；23,241 条完整决策中 3,408 个 OPEN/ADD 均有合法派单收口，静默失败为 0。累计费用完整且有分数的 CLOSED lot **124/124**（生产 full_lifecycle 66 + 历史恢复 58），完整原始证据 **19 个交易日**（含补录 09-24/09-28/09-29；09-25 中秋休市、09-26/27 周末无数据，不构成缺档）。

**本日关键新证据（补录 09-28 揭示）**：完整回溯发现**真实 tail 信号达到 OPEN 决策条件、最终被满仓容量拦截**——`decision_id=2464651`、`603396`、09-28 14:54，尾盘量比 0.440≥0.33、偏离 VWAP 0.0126≥0.005，tail 信号得分 0.9194，独立信号族=2（tail + abr 互斥族）满足 OPEN 门槛（min=2），`final_action=open`、`final_score=0.80904`；dispatch 结果为 `capacity_blocked`（占槽 10/10 达上限），未派单、无成交。该标的后续两日行情大跌：09-28 收盘 39.20 → 09-29 35.28 → 09-30 33.50（两日 -14.5%），若真执行即为真实亏损。这是 Plan 问 2/4「tail 自然 OPEN 被占槽拦截」的**首例真实机会被占槽挤出的样本**，直接支持「不预留」裁决；此前 09-17 的 tail 触发因独立族不足合法 HOLD，不构成真实机会，两事件不可混同。

- 四日（09-24 / 09-28 / 09-29 / 09-30）检查全部通过，A2 静默失败均为 0，合计 87,157 条决策。补录三日仅 A1/A2/A5/A8/A10/A11 基于完整只读快照构成目标日证据；A3/A4/A6/A7 为当前滚动 manifest，不作目标日结论（A9 对补录日如实 WARN）。
- 经济 E1：current_equity=90,162.56、cash=41,962.56、market=48,200.00、持仓 9 个浮盈 +311.00；权益较 baseline 100,000 相差 -9,837.44（-9.84%），继续下行。无已批准经济阈值，`NOT_EVALUABLE`。

## P0、风险与账户读回（09-30 当日）

| 检查 | 结果 | 当日原始证据 |
|---|---:|---|
| A1 审计 | PASS | 23,241 条决策；ABR 非 rule_based=0、unknown=0、audit_ok 异常=0 |
| A2 全量派单 | PASS | open/add=3,408；ordered=10、cooldown=440、capacity_blocked=2,910、cash_blocked=1、window_blocked=46、load_guard=1；静默失败=0、pending_after_finalize=0 |
| A3/A4 槽位与计数 | PASS | occupied=10=max=10，positions=9 ∪ open_or_uncertain=1；signal_ensemble raw=157 = independent 138 + mutex 19 |
| A5 mutex | PASS | ABR 同族压制正常；OPEN/ADD 独立族门槛无违例 |
| A6 time-stop | PASS | 日历 ok / gm_provider / coverage=true / skipped=false；time-stop 卖单 6 笔均带持有日和日历源 |
| A7 风险 | PASS+声明 WARN | disabled；baseline=100,000、current=90,162.56、budget=0；`enforcement=not_verified`，声明接线不代表已接线 |
| A8 费用 | PASS | filled=16 全 actual；closed_sell=7（生产 full_lifecycle 7 同代）net 有值；今日七笔净额合计-379.61 与归因净 delta≈0 一致；五策略逐日归因合计净 -379.6 对得上 |
| A9 全局漏斗 | PASS | 持久化 OPEN/ADD×outcome ≡ 决策重算 3,408/3,408；去重开仓机会 193/193 |
| A10 行为代际 | PASS | 3,408/3,408 均 `gen-0001-7c1c862d6bcdde9c`，session 指纹一致 |
| A11 索引一致 | PASS | schema v4；closed=347、eligible=124；日桶 18 桶、四分位 31/31/31/31；FIFO 守恒误差<0.01 |
| 归因守恒 | PASS | gross/net delta≈0；unattributed=338 均为历史原因（无触发 90 + 无 FIFO 248）非当日 |
| E1 经济 | NOT_EVALUABLE | equity=90,162.56、持仓浮盈+311；近两周回测 -9.84%；无经济阈值 |
| Sweep | 正常 | ledger enabled、principal=100,000、high-water=113,026.03、已提现/已扫出=6,000；pending/inflight=0；已结算、Phase 2 执行器 enabled、stability=ok |

## 成熟度与六问（截至 09-30，含补录三日）

| 指标 | 读回 | 门槛/裁决 |
|---|---:|---|
| 完整原始证据交易日 | 19 / 标准 20 | 差 1 个交易日（09-25 中秋休市不计） |
| 费用完整 CLOSED | 124 = 历史恢复 58 + 生产 66 | 生产部分全部为生产 full_lifecycle，无人工估费；历史恢复层 58 笔固定守恒 |
| 四分位 Q1-Q4 | 31/31/31/31 | 每桶 ≥20 已达提前档 |
| eligible generation | same=78 / unknown=46 / cross=0 | unknown 46 为 P0 元数据上线前旧样本，保持低证据级 |
| 问 1/5 阈值 | 无新专项触发 | 保留 09-23 结案 `KEEP_CURRENT`，不自动重开 |
| 问 2/4 tail 预留 | **09-28 真实 actionable=1 被占槽拦截**（2464651/603396） | 首例真实样本出现，但后续 2 日 -14.6%，反证不预留正确；维持 `KEEP_CURRENT`（不预留） |
| 问 3 分数→净收益 | new bucket avg Q1=-86.5 / Q2=-114.3 / Q3=-66.3 / Q4=-119.9 | 不单调、极值主导；`NOT_READY_OR_CONFLICTING` 不变 |
| 问 6 持有期 | 持有期集中于 2~4 日 | 无同口径历史费用深度对比；暂不比较 |

**09-28 补录关键样本明细（反事实观察，非实盘 PnL）**：

- 决策：`id=2464651`、`603396`、`2026-09-28 14:54 CST`；tail 量比 0.440、偏离 VWAP 0.0126≥0.005、tail 信号得分 0.9194；独立族 `abr_tick`+`tail_execution_continuation` 共 2 个；`final_action=open`、`final_score=0.80904`。
- 结果：`dispatch.outcome=capacity_blocked`（occupied=10/10），无 trade、无价格、无 quantity。
- 反事实价格链（MinuteBar 5min 尾盘）：09-28 收盘 39.20 → 09-29 收盘 35.28 → 09-30 收盘 33.50（两日 -14.5%）。仅机会代理，不构成真实可成交 PnL；结论：不预留方向正确。

## 冻结与证据

- 累计索引：`docs/harness/postmarket-evidence/index.json`（schema v4，124 eligible）已重建并读回（A11 守恒）。索引按「最新时点全量 trades + 各目录决策」聚合，09-24/28/29 目录包含日交易子集与完整决策。
- 今日原始证据：`docs/harness/postmarket-evidence/raw/20260930-session-5/`（session/trades/positions/归因×4/Sweep×2/完整 decisions/postmarket-check）。
- 补录三日：`raw/20260924-session-5/`、`raw/20260928-session-5/`、`raw/20260929-session-5/`（含 decisions.json/trades.json/归因×4）。session.json 未保存当日快照，A3/A4/A6/A7/A9 不作目标日结论；若日后要纳入 manifest 级检查需当日冻结。
- 09-25 中秋休市、09-26/27 周末，无数据。

## 未决事项

1. 09-24/09-28/09-29 为事后补录，当日无 session 快照（skill §5.5）；本次以决策/交易实体证据为准，funnel 级核查需重做冻结。
2. 问 2/4 结案表述更新：完整证据日内 09-03~09-29 存在 09-17 触发（HOLD）与 09-28 真实可执行 tail（被容量拦截），不得再宣称「无 tail 触发」；但不构成反例，裁决仍 `KEEP_CURRENT`、不预留。
3. 标准档 20 日仍差 1 个交易日；数量与四分位提前档已达标，不自动触发调参。待补 1 个完整交易日后再看专项触发标准。
4. 纪律写明：本轮未改参数、未改配置、未部署、未迁移；远端仅读。

## 数据质量备注

- 09-30 归因 daily 五策略（dragon_tiger -176.62 / impact_sweep_recovery -2.19 gross / liquidity_crash +6.86 / opening_auction_cont -170.02 / sector_leader +45.97）net 合计 -379.61 = 当日 7 笔卖出 net 合计，双口径一致。
- index `score_buckets_by_entry_date` 现含 09-03~09-29 全部 18 个入场日，`09-30` 入场未平仓 lot 不会落入桶（当日 10 buy）。
- 结果状态无异常；日间 tick 运行正常（17:19 采集点 <20s age）。