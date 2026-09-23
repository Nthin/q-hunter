# 2026-09-22 盘后验证报告（session 5，P0 后第十四个交易日）

**结论先行**：P0 结构守卫全绿（PASS=24 / FAIL=0 / WARN=1，WARN 为既有声明 `risk_budget_enforcement=not_verified`，非新增）；A2 全量收口 841/841、静默失败=0；A9 funnel 守恒 841/841、unique_opportunity=22/22；A10 全同代 `gen-0001-7c1c862d6bcdde9c`。当日 6 笔卖出（其中 601218 整笔 1500 股由 09-18 与 09-21 两笔持仓 FIFO 合并）全部 `realized_fee_coverage=full_lifecycle`，当日已实现净 **-348.20**，累计 eligible CLOSED 71→**78**（恢复层 58 + 生产 20）。仍未达提前门槛（78/80、四分位最小桶 19/20），总裁决维持 `NOT_READY_OR_CONFLICTING`（问 2/4 tail 条件性 KEEP_CURRENT；09-23 复核发现 09-17 有 1 次非 actionable 触发，故撤回“连续 14 日零触发”）。未改动任何参数、配置、部署或迁移；本地索引重建脚本修复 FIFO 拆单重复记账缺陷（§4），未触碰线上数据。

## 1. P0 证据表（postmarket_check.py 本地快照口径）

| 项目 | 结果 | 证据 |
|---|---|---|
| A0/A1 score 审计 | PASS | 决策 20,407 条；ABR 非 rule_based=无；unknown=0、audit_ok 异常=0；manifest `score_audit.unknown_triggered=0` |
| A2 OPEN/ADD 收口 | PASS | actionable=841（open=174 / add=667）；outcomes ordered=9 / cooldown=740 / cash_blocked=71 / window_blocked=19 / price_invalid=2；静默失败=无；pending_after_finalize=0 |
| A3/A4 槽位与计数 | PASS | occupied=9 ≤ max=10；union 守恒 9=9=9；raw=37 = independent 27 + suppressed 10 |
| A5 mutex 独立族 | PASS | 同族去重无异常；单族不满足 min 门槛越界=无 |
| A6 time-stop 日历 | PASS | status=ok、source=gm_provider、coverage=True、skipped=False；当日 time-stop 卖单=0（无到期持仓） |
| A7 风险执行 | PASS | budget=0、triggered=False、declared_enforcement=`not_verified`（声明性 WARN，同前） |
| A8 费用与净收益 | PASS | 当日 filled=15 全 `actual`；closed_sell=6 全 `full_lifecycle`（含拆单分摊） |
| A9 entry funnel | PASS | persisted 与独立重算 841/841、unique_opportunity=22/22 |
| A10 行为代际 | PASS | 841 actionable 全 gen-0001-7c1c862d6bcdde9c（fingerprint 一致） |
| A11 索引一致性 | PASS | schema v3：closed=301、eligible=78、bucket/quartile 守恒、hashes=True |
| E1 经济 | 可度量 | baseline 100,000 / current 94,777.93 → unadjusted -5.22%（未配置经济阈值，NOT_EVALUABLE） |
| 归因守恒 | PASS | gross/net delta≈1e-13；attributed=708 / unattributed=338（全为 08-12 前历史） |

## 2. 当日交易摘要（API 直读）

- trades.json：当日 fill 成交 15 条。buy 9（002631/002080/603859/002045/600721/605198/600584/000560/002792）、sell 6（600127/002138/002185/002173/002902/601218，全部 filled）。
- 收盘持仓 9：cash=28,805.93 / equity=94,777.93 / market_value=65,972.00 / floating=-549.00（positions API 读回）。
- Sweep：ledger enabled、principal=100,000 / high-water=113,026.03 / swept=6,000 / pending=0 / inflight=0；`last_settled_trade_date=2026-09-22`；request_gate=blocked（`withdrawable_amount_empty`，0 笔待提现，正常）；phase2 stability=ok（realization executor 已启用）。

## 3. production full_lifecycle 20 笔（index.json → closed_lot_evidence 直读，今日新增黑体）

| entry→exit | symbol | entry_score | qty | gross | net |
|---|---|---|---|---|---|
| 09-16→09-17 | 002212 | 1.000 | 1300 | +130.0 | +113.85 |
| 09-16→09-17 | 002585 | 0.805 | 700 | -280.0 | -295.10 |
| 09-16→09-17 | 002491 | 0.995 | 300 | +287.0 | +273.32 |
| 09-16→09-17 | 603082 | 0.991 | 100 | -161.0 | -172.21 |
| 09-17→09-18 | 600103 | 0.953 | 2600 | -26.0 | -42.20 |
| 09-17→09-18 | 002584 | 0.990 | 900 | -437.0 | -452.63 |
| 09-18→09-21 | 002655 | 0.948 | 100 | -82.0 | -92.00 |
| 09-18→09-21 | 000981 | 0.894 | 2400 | -174.0 | -187.65 |
| 09-18→09-21 | 600127 | 0.805 | 400 | +864.0 | +851.38 |
| 09-18→09-21 | 600105 | 0.944 | 100 | -3.0 | -13.69 |
| 09-18→09-21 | 601208 | 0.768 | 100 | +163.0 | +151.57 |
| 09-18→09-21 | 603626 | 0.991 | 400 | +60.0 | +43.74 |
| 09-18→09-21 | 600110 | 0.776 | 600 | +204.0 | +190.06 |
| **09-21→09-22** | **002902** | **0.842** | 200 | -74.0 | **-86.27** |
| **09-21→09-22** | **002185** | **0.982** | 400 | +44.0 | **+30.01** |
| **09-21→09-22** | **002173** | **0.708** | 400 | -64.0 | **-77.95** |
| **09-21→09-22** | **002138** | **0.752** | 100 | +85.0 | **+73.38** |
| **09-21→09-22** | **600127** | **1.000** | 500 | +140.0 | **+125.30** |
| **09-18→09-22** | **601218** | **0.832** | 1400 | -366.8 | **-385.16** |
| **09-21→09-22** | **601218** | **0.706** | 100 | -26.2 | **-27.51** |

当日 7 条 lot（6 笔卖单，601218 拆两笔）净合计 = -86.27 +30.01 -77.95 +73.38 +125.30 -385.16 -27.51 = **-348.20** ✓（与索引读回一致）。全部 production full_lifecycle 净合计 = **+20.24**。

## 4. 本地索引脚本缺陷修复（FIFO 拆单重复记账）

- 现象：601218 在 09-22 卖出 1,500 股，FIFO 匹配到 09-18 买入 1,400 股与 09-21 买入 100 股两笔持仓，rebuild 脚本把整笔卖单的 gross/net/fee 原样写给两个 lot（双倍 -393.0/-412.67）。
- 修复：`.agents/…/rebuild_postmarket_index.py` `_fifo_lots` 按数量比例分摊整笔卖单的 gross/net/fee（1400/1500 与 100/1500），分摊后两 lot net=-385.16/-27.51 合计 -412.67（与卖单一致）。
- 校验：`total_eligible_net_pnl` 修正前 -6,932.84 → 修正后 -6,520.17（消除 412.67 重复扣除）；lot 数为 301 且拆单两 lot 均为合法 FIFO 持仓，恢复层 58 笔与 SHA 未受影响，仅 eligible 样本数值口径被修正。
- 该修复仅作用于本地索引重建脚本，不改线上数据；按幂等规则本轮证据文件保留原 SHA，索引已重建。

## 5. §8 六问

| 问 | 裁决 | 依据 |
|---|---|---|
| 问 2/4 tail 槽位/现金 | `KEEP_CURRENT`（条件性） | 09-03~09-16 连续十日零触发已达条件；09-17 曾触发 1 次但合法 HOLD、无 actionable，09-18/21/22 均零触发，重开条件未出现（09-23 复核） |
| 问 1/5 impact 参数效果 | `NOT_READY` | 78/80 差 2 笔、四分位最小桶 19/20；候选参数未做时序离线重放 |
| 问 3 分数单调性 | `NOT_READY` | quartile Q1=-127.7 / Q2=+11.8 / Q3=-150.3 / Q4=-62.4 非单调；最小桶 19<20 |
| 问 6 持有期 | 可观察 | fee-complete CLOSED 78 笔，持有期 1 日历日 55 / 2 日 1 / 3 日 21 / 4 日 1，隔日 (T+1) 为主 |
| E1 经济 | NOT_EVALUABLE | 未配置经济阈值，不以结构 PASS 代替 |

**总裁决：`NOT_READY_OR_CONFLICTING`（问 2/4 条件性 KEEP_CURRENT 除外）**——未改动任何参数、配置、部署或迁移；次日样本达标（80/桶≥20）时自动进入 Phase 4 提前裁决。

## 6. 证据与文件

- `docs/harness/postmarket-evidence/raw/20260922-session-5/`：session/trades/positions/attribution×4/sweep×2/decisions(20,407)/postmarket-check.txt
- 索引：`index.json`（schema v3、eligible=78、恢复层 58 SHA 核验、production=20、quartile 20-19-20-19）
- 脚本变更：`rebuild_postmarket_index.py` `_fifo_lots` 拆单分摊（仅本地重建，未上线标记）