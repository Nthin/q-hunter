# 2026-09-17 盘后验证报告（session 5，P0 后第十一个完整交易日）

**结论先行**：P0 结构守卫全绿（PASS=23 / FAIL=0 / WARN=1，WARN 为已知 `risk_budget_enforcement=not_verified` 声明性提示）；A2 全量收口 396/396、静默失败=0；A9 funnel 三项守恒；A10 全部同代。**09-16 部署的费用修复链首次自然成熟：当日 4 个卖出 lot 全部 `full_lifecycle` 费用完整并入索引，生产来源样本 0→4。** 总裁决维持 `NOT_READY_OR_CONFLICTING`（问 2/4 条件性 KEEP_CURRENT 之外）：eligible CLOSED 62/80 差 18 笔，四分位最小桶 15/20 差 5 笔，未达提前档。未改动任何参数、配置、部署或迁移。

## 1. P0 证据表（postmarket_check，本地快照口径）

| 检查 | 结果 | 关键证据 |
|---|---|---|
| A0/A1 score 审计 | PASS | 新快照 23,290 笔；ABR 非 rule_based=0；unknown 合计=0 |
| A2 OPEN/ADD 全量收口 | PASS | actionable=396（open=11 / add=385），outcomes：ordered=2 / cooldown=382 / window_blocked=12；静默失败=0；manifest 守恒 0=0（最近一次运行）、pending_after_finalize=0 |
| A3/A4 槽位与计数 | PASS | occupied=2 ≤ max=10；union 守恒 2=2；raw=36 = independent 24 + suppressed 12 |
| A5 mutex 独立族 | PASS | 同族去重无异常；单族不满足 OPEN=2/ADD=1 门槛的越界=0 |
| A6 time-stop 日历 | PASS | status=ok，source=gm_provider，coverage=True，skipped=False；当日卖单均为 `intraday_exit_signal`（非 time-stop） |
| A7 风险执行 | PASS + WARN | disabled，baseline=100,000，equity=94,552.56，budget=0，triggered=False；`declared_enforcement=not_verified` 为已知声明性 WARN |
| A8 费用 | PASS | 当日 filled=6 全 `actual`；CLOSED 双边 full_lifecycle=4/4 |
| A9 entry funnel | PASS | persisted 与独立重算完全一致；actionable=396/396、unique_opportunity=9/9 |
| A10 行为代际 | PASS | 396 actionable 全部 gen-0001-7c1c862d6bcdde9c（fingerprint 7c1c862d…） |
| A11 索引一致性 | PASS | schema v3，closed=285、eligible=62、bucket/quartile 守恒、hashes=true |
| E1 经济结果 | 可观测 | baseline=100,000 / current=94,552.56（-5.45% unadjusted）；未配置经济阈值，NOT_EVALUABLE 口径不变 |
| 归因守恒 | PASS | gross_delta≈9e-13、net_delta≈1e-14；attributed=664 / unattributed=337（全部为 08-12 前历史） |

## 2. 当日运行摘要

- 决策 23,290 条：hold=15,023 / block_new_entry=7,684 / add=385 / exit=187 / open=11。
- 成交 6 笔全部 filled：买 2（600103×2600 dragon_tiger、002584×900 impact_sweep_recovery）、卖 4（002585/002212/002491/603082，均 intraday_exit_signal）。
- 当日已实现净收益（4 个 full_lifecycle sell）：**-80.14**（+113.85 / -295.10 / +273.32 / -172.21）。
- 收盘持仓 2：600103、002584；cash=76,754.56 / equity=94,552.56 / floating=-709.00。
- tail（09-23 全决策源复核更正）：当日 primary=tail actionable=0（含 blocked 亦为 0），但 `decision_id=2326084` / 002045 在 14:53 CST 有 1 条 `hunt_signals.status=triggered`；因独立族 1<OPEN 门槛 2 合法降为 HOLD，无派单。因此「连续第十一个交易日零触发」不成立，09-03~09-16 的连续十日达标仍成立。

## 3. 数据成熟度表

| 指标 | 当前值 | 门槛 | 缺口 |
|---|---|---|---|
| 完整数据交易日 | 11（09-03~09-17） | ≥10（提前档） | 已满足 |
| fee-complete scored CLOSED | **62**（恢复层 58 + 生产 4）/ 80 | ≥80 | 差 18 笔 |
| final_score 四分位 | Q1/Q2/Q3/Q4 = 16/15/16/15 | 每桶 ≥20 | 最小桶差 5 |
| generation same/unknown/cross | 16 / 46 / 0 | cross=0 | 已满足 |
| 生产 full_lifecycle 新样本 | 4（09-16 入 → 09-17 出，费用链自然持久化） | 持续累计 | 按最近速度（4 lot/日）预计还需约 5 个交易日达 80 |

62 个 eligible 净收益合计 **-6,620.55**，胜率 16/62=25.8%，持有期（日历日）1d=47 / 2d=1 / 3d=14。

## 4. §8 六问裁决

| 问题 | 裁决 | 依据 |
|---|---|---|
| 问 2/4 tail 预留槽位/现金 | `KEEP_CURRENT`（条件性，维持 09-16 裁决） | 09-03~09-16 连续十日 triggered=0 门槛已满足；当日真实 triggered=1、primary=tail actionable=0（09-23 复核纠错），未出现既定重开条件。 |
| 问 1/5 impact 参数效果 | `NOT_READY` | 62/80 差 18 笔；未完成候选参数时间顺序离线重放。 |
| 问 3 分数-净收益单调性 | `NOT_READY` | 四分位均值 -114.42 / -80.80 / -145.93 / -82.87，当前不单调；每桶 15~16 < 20。 |
| 问 6 持有期结构 | 净收益已可计算 | 后窗口 11 交易日 ≥10、fee-complete CLOSED 62 ≥50；分布以 1 个交易日（T+1 隔日）为主。 |
| E1 经济结果 | NOT_EVALUABLE | 未配置经济阈值，不以结构 PASS 代替。 |

**本轮总裁决：`NOT_READY_OR_CONFLICTING`（除问 2/4 条件性关闭外）**——未改动任何参数、配置、部署或迁移。

## 5. 环境事件与证据清单

- **终端导出 CSV 曾被删除**：提交 `0ee4534`（09-17 09:22）从仓库删除了 `docs/data/交易数据_20260731_20260915.csv` 等三个导出文件，导致每日索引重建（`--fee-recovery-json` 的 `source_files.terminal_export` 硬依赖该路径）失败。已从 git 历史恢复，恢复后 SHA-256 `9cc30d69d4b7efb0909d481ba1b89130e609495a80559d5e37a391451dcfd607` 与费用恢复层记录的 `terminal_export_sha256` 完全一致，索引重建成功。**该文件是 58 笔历史费用恢复层的已核验来源，属观察期内的固定依赖，观察期内不得再次删除。**
- 原始证据：`docs/harness/postmarket-evidence/raw/20260917-session-5/`（session/trades/positions/attr×4/sweep×2/decisions 23,290 条/postmarket-check.txt，哈希见目录内 SHA256SUMS）。
- 索引：`docs/harness/postmarket-evidence/index.json`（schema v3 重建读回：closed=285 / eligible=62 / 恢复层 58 声明哈希核验通过 / production_full_lifecycle=4 / missing=223 / 四分位 16/15/16/15 守恒）。
- Sweep：status=ok，结算 09-17 当日完成（`last_settled_trade_date=2026-09-17`，daily worker completed_at=15:59:08 CST），principal=100,000、high-water=113,026.03、swept=6,000、withdrawn=6,000、pending/inflight=0——未受影响。

## 6. 后续

- 明日起继续每日执行：固定携带历史费用恢复层全量重建索引并读回；报告 `fee-complete scored CLOSED/80`、same/unknown/cross 与四分位最小桶。
- 生产费用链已自然产出首批 4 个 full_lifecycle lot，按当前成交速度预计约 5 个交易日达到 80 笔提前档总量；届时若四分位每桶 ≥20 且完成全约束离线重放，即进入 Phase 4，否则列明缺口继续累计。
