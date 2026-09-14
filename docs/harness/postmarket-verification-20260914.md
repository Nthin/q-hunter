# 模拟盘盘后验证报告 2026-09-14

> 对齐：`paper-trading-order-behavior-correction-plan-20260831.md` §8.1 的 T9 观测契约验收；session 5，group 4。

## 结论

**T9 已在独立 qh 进程完成真实自然 tick 验收：全量 21,942 条 DecisionSnapshot 的结构检查 PASS=22、FAIL=0；generation、费用状态、全局 funnel、风险状态和 schema v2 索引均由生产持久化状态读回。Phase 3 仍裁决为 `NOT_READY_OR_CONFLICTING`：4 个当日 CLOSED 卖出没有覆盖买卖两端的实际费用，累计 eligible CLOSED=0，不能以 gross 或单边卖出费用进行净收益、分数单调性或调参裁决。**

| 项 | 持久化读回证据 | 判定 |
|---|---|---|
| 新进程/健康 | 镜像 `q-hunter:20260912-133608-f60323e`，`/health={"status":"ok"}` | PASS |
| 完整决策源 | session 5，2026-09-14 全量 `DecisionSnapshot=21,942`；`decisions.json` SHA-256 `f6ad5049…3d99eb545` | PASS |
| A1 score 审计 | ABR 非 `rule_based`=0、unknown=0、audit 异常=0 | PASS |
| A2 派单收口 | actionable=642：ordered=10、cooldown=611、window_blocked=20、cash_blocked=1；静默失败=0、pending_after_finalize=0 | PASS |
| A3/A4 槽位 | occupied=8 ≤ max=10；positions=8、open/uncertain=0；union=8 | PASS |
| A5 mutex | raw=46 = independent=33 + suppressed=13；同族/门槛异常=0 | PASS |
| A6 time-stop | calendar=`gm_provider`，status=ok、coverage complete、skipped=false | PASS |
| A7 风险 | `risk_state` 读回 baseline=100,000、equity=95,802.96、`max_loss_budget=0`、status=disabled；声明的 `risk_budget` 仍为 `not_verified` | WARN（按 §8.1 不启用预算、不伪造执行接线） |
| A8 费用 | 当日 14 个订单均带费用状态；12 个真实成交均为 `actual`。4 个 CLOSED 卖出尚无 full-lifecycle 买卖两端费用，合规 net=0 | WARN（阻断真实净收益裁决，不阻断结构验收） |
| A9 漏斗 | 持久化 `entry_funnel.latest` 与全量快照独立重算一致；unique opportunity=20、unique symbol=10、ordered filled=8 | PASS |
| A10 代际 | session 与 642 条 actionable 决策均为 `gen-0001-7c1c862d6bcdde9c`；SHA-256 指纹完整，无 unknown | PASS |
| A11 索引 | schema=2；raw 8 个完整交易日，CLOSED=269、eligible CLOSED=0、score bucket 守恒且哈希一致 | PASS |
| E1 经济 | equity 95,802.96，相对 baseline 未调整损失 -4,197.04；现金流调整不可用，未配置经济阈值 | NOT_EVALUABLE |
| 归因守恒 | gross delta=`9.09e-13`，net delta=0；attributed=635，历史不可归因=337 | PASS |

## 原始证据与复现

- 原始目录：`docs/harness/postmarket-evidence/raw/20260914-session-5/`，含 session、trades、positions、三维 attribution、daily attribution、Sweep、完整决策和检查输出；原始证据受 `.gitignore` 排除。
- qh 本地原子导出后校验 `date/session_id/total/items` 均一致（21,942），避免大文件 stdout 传输中断造成半截 JSON。
- `rebuild_postmarket_index.py` 从全部 raw 重建后读回：`closed_lots=269`、`eligible_closed_lots=0`、`score_bucket_matches=true`。
- `postmarket_check.py` 使用 qh 本地 API、完整 `decisions.json` 和重建 `index.json` 重跑：`PASS=22 FAIL=0 WARN=2 SKIP=0`；输出保存为 `postmarket-check.txt`。

## Phase 3 · 六问与裁决

| 问题 | 当前证据 | 裁决 |
|---|---|---|
| impact 参数效果 / 分数单调性 | 8 个完整证据日，但 full-lifecycle 实际费用 CLOSED=0 | `NOT_READY_OR_CONFLICTING`；不调参 |
| tail 预留槽位/现金 | 今日 tail triggered=0、primary tail actionable=0；连续零触发证据仍为 8 日 | 未达连续 10 个完整交易日的条件性 `KEEP_CURRENT` 门槛 |
| 持有期结构 | 新费用契约下尚无合格 CLOSED 样本 | `NOT_READY` |

未修改 session、持仓、策略阈值、风险预算、Profit Sweep 或历史费用。下一个交易日继续保存完整原始证据；只有首批 buy/sell 均具有实际费用并形成 `realized_fee_coverage=full_lifecycle` 后，才允许进入净收益样本成熟度计算。
