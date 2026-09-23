# 2026-09-18 盘后验证报告（session 5，P0 后第十二个完整交易日）

**结论先行**：P0 结构守卫全绿（PASS=24 / FAIL=0 / WARN=1，WARN 为已知 `risk_budget_enforcement=not_verified` 声明性提示）；A2 全量收口 1012/1012、静默失败=0；A9 funnel 三项守恒；A10 全部同代。生产费用链连续第三日自然成熟，当日 2 个卖出 lot 全部 `full_lifecycle` 费用完整并入索引，生产来源样本 6→8 累计 eligible CLOSED 62→64。总裁决维持 `NOT_READY_OR_CONFLICTING`（问 2/4 条件性 KEEP_CURRENT 之外）：eligible CLOSED 64/80 差 16 笔，四分位最小桶 16/20 差 4 笔，未达提前档。未改动任何参数、配置、部署或迁移。

## 1. P0 证据表（postmarket_check，本地快照口径）

| 检查 | 结果 | 关键证据 |
|---|---|---|
| A0/A1 score 审计 | PASS | 新快照 23,597 笔；ABR 非 rule_based=0；unknown 合计=0；manifest `score_audit.unknown_triggered=0`（最近一次运行） |
| A2 OPEN/ADD 全量收口 | PASS | actionable=1012（open=321 / add=691），outcomes：ordered=10 / cooldown=782 / window_blocked=25 / cash_blocked=37 / capacity_blocked=158；静默失败=0；manifest 守恒 0=0（最近一次运行）、pending_after_finalize=0 |
| A3/A4 槽位与计数 | PASS | occupied=8 ≤ max=10；union 守恒 8=8=8；raw=53 = independent 41 + suppressed 12 |
| A5 mutex 独立族 | PASS | 同族去重无异常；单族不满足 OPEN=2/ADD=1 门槛的越界=0 |
| A6 time-stop 日历 | PASS | status=ok，source=gm_provider，coverage=True，skipped=False；当日 1 笔真实 time-stop 卖单（002584，holding_trading_days 与 calendar_source 读回完整） |
| A7 风险执行 | PASS + WARN | disabled，baseline=100,000，equity=95,017.73，budget=0，triggered=False；`declared_enforcement=not_verified` 为已知声明性 WARN（`max_loss_budget=0` 下接线语义，非新增问题） |
| A8 费用 | PASS | 当日 filled=10 全 `actual`；CLOSED 双边 full_lifecycle=2/2 |
| A9 entry funnel | PASS | persisted 与独立重算完全一致；actionable=1012/1012、unique_opportunity=22/22 |
| A10 行为配置代际 | PASS | 1012 actionable 全部 gen-0001-7c1c862d6bcdde9c（fingerprint 7c1c862d…） |
| A11 索引一致性 | PASS | schema v3，closed=287、eligible=64、bucket/quartile 守恒、hashes=True、raw 完整日 12 / 不完整 0 |
| E1 经济结果 | 可观测 | baseline=100,000 / current=95,017.73（-4.98% unadjusted）；未配置经济阈值，NOT_EVALUABLE 口径不变 |
| 归因守恒 | PASS | gross_delta≈9.1e-13、net_delta=0.0；attributed=676 / unattributed=337（全部为 08-12 前历史） |

## 2. 当日运行摘要

- 决策 23,597 条：hold=15,561 / block_new_entry=6,602 / add=691 / exit=422 / open=321。
- 成交 12 笔：买 10（8 filled + 2 expired：600630、000504，过期收口完整非静默失败）、卖 2（均 filled）。
- 开仓活跃度显著回升：8 只新股建仓（000981 / 002655 / 600105 / 600110 / 600127 / 601208 / 601218 / 603626），entry primary 以 dragon_tiger 与 opening_auction_continuation 为主。
- 当日已实现净收益（2 个 full_lifecycle sell）：**-494.83**（002584 -452.63 via `intraday_time_stop` / 600103 -42.20 via `intraday_exit_signal`）。
- 收盘持仓 8：cash=43,716.73 / equity=95,017.73 / market_value=51,301.00 / floating=+281.00。
- tail：当日 tail triggered=0 且 primary=tail actionable=0；09-17 曾有 1 条真实 triggered 后合法 HOLD（09-23 全决策复核），故「连续第十二日零触发」撤回。

## 3. 数据成熟度表

| 指标 | 当前值 | 门槛 | 缺口 |
|---|---|---|---|
| 完整数据交易日 | 12（09-03~09-18） | ≥10（提前档） | 已满足 |
| fee-complete scored CLOSED | **64**（恢复层 58 + 生产 6）/ 80 | ≥80 | 差 16 笔 |
| final_score 四分位 | Q1/Q2/Q3/Q4 = 16/16/16/16 | 每桶 ≥20 | 最小桶差 4 |
| generation same/unknown/cross | 18 / 46 / 0 | cross=0 | 已满足 |
| 生产 full_lifecycle 新样本 | 6（09-16 入 4 + 09-17 入 2，均 09-16~09-18 出） | 持续累计 | 近 3 日成熟速度 4/4/2 lot，按均值约 3.3 lot/日，预计还需约 5 个交易日达 80 |

64 个 eligible 净收益合计 **-7,115.38**，胜率 16/64=25.0%，中位数 -76.74；持有期（日历日）1d=49 / 2d=1 / 3d=14，以 T+1 隔日为主。

生产 full_lifecycle 6 笔明细（买卖两端费用均从生产链持久化）：

| lot_key | symbol | 买入日 | 卖出日 | entry primary | entry score | net PnL |
|---|---|---|---|---|---|---|
| 15300:15306:1300 | 002212 | 09-16 | 09-17 | dragon_tiger | 1.000 | +113.85 |
| 15304:15305:700 | 002585 | 09-16 | 09-17 | dragon_tiger | 0.805 | -295.10 |
| 15301:15307:300 | 002491 | 09-16 | 09-17 | dragon_tiger | 0.995 | +273.32 |
| 15302:15310:100 | 603082 | 09-16 | 09-17 | dragon_tiger | 0.991 | -172.21 |
| 15309:15311:2600 | 600103 | 09-17 | 09-18 | dragon_tiger | 0.953 | -42.20 |
| 15308:15312:900 | 002584 | 09-17 | 09-18 | impact_sweep_recovery | 0.990 | -452.63 |

## 4. §8 六问裁决

| 问题 | 裁决 | 依据 |
|---|---|---|
| 问 2/4 tail 预留槽位/现金 | `KEEP_CURRENT`（条件性，维持 09-16 裁决） | 09-03~09-16 连续十日零触发门槛已成立；09-17 的单次非 actionable 触发打断连续性，今日零触发且未出现既定重开条件（09-23 复核）。 |
| 问 1/5 impact 参数效果 | `NOT_READY` | 64/80 差 16 笔；未完成候选参数时间顺序离线重放。 |
| 问 3 分数-净收益单调性 | `NOT_READY` | 四分位均值 -114.42 / -79.57 / -164.13 / -86.59，当前不单调；每桶 16 < 20。 |
| 问 6 持有期结构 | 净收益已可计算 | 后窗口 12 交易日 ≥10、fee-complete CLOSED 64 ≥50；分布以 1 个日历日（T+1 隔日）为主（49/64）。 |
| E1 经济结果 | NOT_EVALUABLE | 未配置经济阈值，不以结构 PASS 代替。 |

**本轮总裁决：`NOT_READY_OR_CONFLICTING`（除问 2/4 条件性关闭外）**——未改动任何参数、配置、部署或迁移。

## 5. 证据清单

- 原始证据：`docs/harness/postmarket-evidence/raw/20260918-session-5/`（session / trades / positions / attr×4 / sweep×2 / decisions 23,597 条 / postmarket-check.txt，哈希见 `SHA256SUMS`）。
  - `decisions.json` SHA-256 `10a5b3583baaf3cafbfa4846550bc276cab9eeaee45956b2a3991ea83c01a3f7`（256,579,340 bytes，与索引登记一致）。
- 索引：`docs/harness/postmarket-evidence/index.json`（schema v3 重建读回：closed=287 / eligible=64 / 恢复层 58 声明哈希核验通过 / production_full_lifecycle=6 / missing=223 / 四分位 16/16/16/16 守恒 / raw 完整日 12）。
- Sweep：status=ok，结算 09-18 当日完成（`last_settled_trade_date=2026-09-18`，ledger updated 15:31 CST），principal=100,000、high-water=113,026.03、swept=6,000、withdrawn=6,000、pending/inflight=0——未受影响。
- 历史费用恢复层固定依赖 `docs/data/交易数据_20260731_20260915.csv` 今日未被改动（观察期内不得删除）。

## 6. 后续

- 明日起继续每日执行：固定携带历史费用恢复层全量重建索引并读回；报告 `fee-complete scored CLOSED/80`、same/unknown/cross 与四分位最小桶。
- 今日新开 8 个持仓为未平仓 lot（open_lots=8），其卖出时若费用链继续完整，将成为生产 full_lifecycle 的主要增量来源；按近 3 日 3.3 lot/日的成熟速度，预计约 5 个交易日达到 80 笔提前档总量。
- 达到 80 笔后仍需四分位每桶 ≥20 与全约束离线重放（mutex / min independent families / 槽位与现金 / T+1 / time-stop / 费用 / 失败收口）方可进入 Phase 4；任一不满足则列明缺口继续累计。
