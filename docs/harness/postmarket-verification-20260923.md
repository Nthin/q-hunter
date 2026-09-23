# 2026-09-23 盘后验证（session 5，P0 后第十五个交易日）

**结论**：结构 PASS=24 / FAIL=0 / WARN=1；22,899 条完整决策中 1,927 个 OPEN/ADD 均有合法派单收口，静默失败为 0。累计费用完整且有分数的 CLOSED lot **87/80**，四分位 **22/22/22/21**，完整原始证据 **15/10 日**，提前档数量条件首次满足。09-23 夜终审以终端截图分位实费 + 原始归档成交补齐重放 193/193 笔费用，现金/权益均在 0.01 元内对账；但分数净收益不单调、0.20 反事实含真实订单挤占和未平仓敞口。本轮证据判断 **`NOT_READY_OR_CONFLICTING`**、执行 **`KEEP_CURRENT`** 并结案，不调整参数、不以数量门槛自动重开。问 2/4 单独维持条件性 `KEEP_CURRENT`（不预留 tail 槽位/现金：09-03~09-16 连续 10 日零触发时已达原条件，09-17 曾真实触发 1 次但被独立族门槛合法降为 HOLD，15 个完整证据日均无 tail actionable）。详见 `postmarket-optimization-analysis-20260923.md`。

## P0、风险与账户读回

| 检查 | 结果 | 当日原始证据 |
|---|---|---|
| A1 审计 | PASS | 22,899 条；ABR 非 rule_based=0、unknown=0、audit_ok 异常=0 |
| A2 全量派单 | PASS | open/add=1,927；ordered=10、cooldown=467、cash_blocked=5、capacity_blocked=1,422、window_blocked=23；静默失败=0；最近一次运行 pending=0 |
| A3/A4 槽位及计数 | PASS | occupied=10=max=10，positions ∪ in-flight buy=10；最近一次运行 raw=97=independent 79+suppressed 18 |
| A5 mutex | PASS | ABR 同族压制和 OPEN/ADD 独立族最低门槛无异常 |
| A6 交易日 time-stop | PASS | 日历 ok / gm_provider / coverage=true / skipped=false；2 笔 time-stop 卖单（002045、600584）附持有交易日和日历来源 |
| A7 风险 | PASS + 声明性 WARN | 账户源 session.metrics_json，baseline=100,000，current=93,631.55，budget=0，triggered=false；`risk_budget_enforcement=not_verified`，不等于已经验证预算执行 |
| A8 费用 | PASS | 19 笔 filled 全 `actual`；9 笔 CLOSED sell 全 `full_lifecycle` 且 net 有值；当日 gross=-188.00，net=-313.38，按原始 sell 净额与索引 9 lot 净额独立求和一致 |
| A9 全局漏斗 | PASS | 持久化 OPEN/ADD×outcome 与全决策独立重算 1,927/1,927，去重开仓机会 108/108 |
| A10 行为代际 | PASS | 当日 actionable 1,927/1,927 均 `gen-0001-7c1c862d6bcdde9c`，session fingerprint 一致 |
| A11 重建索引 | PASS | schema v3；closed=310、eligible=87、四分位与按日桶和均=87；15 日原始文件哈希可读回、incomplete=0 |
| 归因 | PASS | gross delta=0、net delta≈-5.68e-14；unattributed=338（含 08-12 前历史，非当日回归） |
| E1 经济 | NOT_EVALUABLE | equity=93,631.55、cash=32,474.56、market=61,157、floating=-1,377；较 baseline 未调整现金流差 -6,368.45（-6.37%），累计已提现 6,000；无正式经济阈值/调整口径，不据此作经济健康 PASS |
| Sweep | 正常 | ledger enabled，principal=100,000，high-water=113,026.03，已提现/已扫出=6,000；pending/inflight=0；09-23 已结算，Phase 2 执行器 enabled、stability=ok |

当日交易 10 笔 buy、9 笔 sell，均 filled；收盘持仓 10。9 个卖出对应的生产完整费用 lot 全同代、全部来自 09-22 买入；今日新增 net=-313.38，历史恢复层仍为 58 笔且来源 SHA-256=`f4fcb9343ae584ff180ee6947a7822e3c72daacbdde2448b3f1baeac917bf92f`，来源文件哈希检查通过；未追加人工估费。

## 成熟度与六问

| 指标 | 本日读回 | 门槛/裁决 |
|---|---:|---|
| 完整原始证据交易日 | 15 | 提前 10 已达；标准 20 差 5 日 |
| fee-complete scored CLOSED | 87（历史恢复 58 + 生产 29） | 提前 80 已达；标准 100 差 13 笔；近两日新增 7、9 lot，数量约 2 日，仍受至少 5 完整日约束 |
| 四分位 Q1/Q2/Q3/Q4 | 22/22/22/21 | 提前每桶≥20 已达 |
| eligible generation | same=41 / unknown=46 / cross=0 | 46 笔为 P0 后元数据上线前经核验旧样本，保留较低证据等级；不混入跨代样本 |
| 问 1/5 impact / tail 阈值 | impact entry-primary 26 个 CLOSED，净 -1,751.76；今日 impact-primary actionable 1,467（ordered=8、capacity_blocked=1,363） | 只观测相关性；0.20 重放结果涉及 4 笔真实交易挤占和未平仓反事实，不支持调整阈值 |
| 问 2/4 tail 预留 | 09-03~09-16 连续 10 日零触发；09-17 真实 triggered=1 但无 actionable；09-18~09-23 的 4 日再次零触发；15 日 primary actionable=0，今日 triggered=0 | 条件性 `KEEP_CURRENT`；出现真实 actionable 则按既定条件重开，不把反事实触发冒充真实机会 |
| 问 3 分数→净收益 | 桶均值 Q1=-121.49 / Q2=-20.46 / Q3=-94.54 / Q4=-77.66；Spearman≈+0.012，按卖出时序分半为 -0.021 / -0.024 | 均值不单调、时序方向与全样本不一致，`NOT_READY_OR_CONFLICTING` |
| 问 6 持有期 | 87 个完整净收益 lot 中 85 个按工作日代理为 1 日，2 个为 2 日 | 后窗口样本已达 50；历史 08-03~09-01 与 08-11~08-13 异常窗口没有同口径已核验全生命周期费用，跨窗口净收益比较暂不成立；工作日代理不替代正式交易日日历 |

**历史流水纠错**：逐日重新扫描全量 `hunt_signals.status`，09-17 14:53 CST 的 `decision_id=2326084`、`002045` 真实 tail 量比 0.338854≥0.33，`triggered=1`，但该笔只有一个独立信号族，OPEN 需两个，最终 HOLD、无派单。此前 09-17~09-22 报告所称「连续 11~14 日零触发」不成立；原先 09-03~09-16 的连续 10 日零触发门槛已成立，后续未出现真实 actionable，因此按原定重开规则问 2/4 继续条件性关闭，不可再用“15 日持续零触发”作为依据。

提前档虽跨过数量门槛，终审已解决先前的实际费用/基线现金差（截图仅到分，不能宣称六位小数费用精确恢复），但**没有分数上升带来稳定净收益改善的证据**；0.20 反事实仍不是实际可重复收益。本轮调参结案为 `KEEP_CURRENT`，不能机械等标准档：即使再增加 5 个完整交易日/13 笔 CLOSED 达到 20 日/100 笔，也不自动重试；重开条件见 Plan §8.2。未更改线上 session、参数、仓位、配置、Sweep、部署或迁移。

## 冻结窗口与证据

- 累计证据：`docs/harness/postmarket-evidence/index.json`，原始窗口 2026-09-03~09-23、session 5，内含各日 `raw_sha256` 和 310 个 FIFO CLOSED lot 明细；09-02 的结构证据在当日报告而非此原始索引窗口。排除：费用缺失 CLOSED 223 个、无 score 或净费用不完整的 lot；eligible 无跨代 lot。
- 今日原始：`docs/harness/postmarket-evidence/raw/20260923-session-5/`，含 session/trades/positions/归因×4/Sweep×2/完整 decisions/检查输出。`decisions.json` SHA-256=`b1fafffcd2cc2a8a699a95235dd8d567e42d40a0d6ed7f65d09a69cdfb52128d`；`session.json`=`1cd8dab487a8299ea7f46a87b365b66bd2992849a0815707d2c31c3d957b32fb`；`trades.json`=`ef7a7c53007a0ff538d9e19f0bb4485ede4f1df8b0b3858ac608f8c73b204f7d`。复核以本地冻结的 `session.json` 为准，避免后续 tick 覆写 latest。
- 日间只读主轨历史版：`docs/harness/postmarket-evidence/replay/tail-threshold-replay-20260923.json`，窗口 09-03~09-23，SHA-256=`d674861d85724cba2df48e432d4f462b28dfa7ac7be6b690675792c545001ef7`，费用差尚未核验，不再作为终审基线。
- 夜间最终基线：用户 09-16 终端截图原件 `postmarket-evidence/raw/20260916-session-5/terminal-fees-20260916.png`（SHA-256=`0ae3417775ec60b0144b457f05bda31087ec0c07d381b56ac71000264fc692a8`）、`postmarket-evidence/replay/actual-fee-ledger-20260923-v2.json`（193/193，SHA-256=`1d210943d4bf7f5a9c1e5fbf1350c6c3923174db0be763f56bb41c7a4f08a380`）、`postmarket-evidence/replay/tail-threshold-fee-audit-20260923-v3.json`（SHA-256=`25dd00900f5fd89abb175d659d6aead9680260bba33882258d3dff5bceb2d8b9`）。新进程读回期末现金差 +0.003241、权益差 +0.004034，均小于屏显分位精度；反事实仍为 `OBSERVATIONAL_ONLY`，不代表参数收益因果证明。
