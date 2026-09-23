# 2026-09-21 盘后验证报告（session 5，P0 后第十三个交易日）

**结论先行**：P0 结构守卫全绿（PASS=24 / FAIL=0 / WARN=1，WARN 为既有声明 `risk_budget_enforcement=not_verified`，非新增）；A2 全量收口 604/604、静默失败=0；A9 funnel 守恒 604/604、unique_opportunity=14/14；A10 全同代 `gen-0001-7c1c862d6bcdde9c`。当日 7 个卖出 lot 全部 `realized_fee_coverage=full_lifecycle`，累计 eligible CLOSED 64→**71**（恢复层 58 + 生产 13），当日已实现净 **+943.41**。未达提前门槛（71/80、四分位最小桶 17/20），总裁决维持 `NOT_READY_OR_CONFLICTING`（问 2/4 tail 条件性 `KEEP_CURRENT`；09-23 复核发现 09-17 有 1 次非 actionable 触发，故撤回“连续 13 日零触发”）。未改动任何参数、配置、部署或迁移。

## 1. P0 证据表（postmarket_check.py 本地快照口径）

| 项目 | 结果 | 证据 |
|---|---|---|
| A0/A1 score 审计 | PASS | 决策 21,696 条；ABR 非 rule_based=无；unknown=0、audit_ok 异常=0；manifest `score_audit.unknown_triggered=0` |
| A2 OPEN/ADD 收口 | PASS | actionable=604（open=171 / add=433）；outcomes ordered=10 / cooldown=564 / window_blocked=17 / time_stop_exit=13；静默失败=无；pending_after_finalize=0 |
| A3/A4 槽位守恒 | PASS | occupied=6 ≤ max=10；union 守恒 6=6=6；raw=70 = independent 41 + suppressed 29 |
| A5 mutex 独立族 | PASS | 同族去重无异常；单族不满足 min 门槛越界=无 |
| A6 time-stop 日历 | PASS | status=ok、source=gm_provider、coverage=True、skipped=False；当日 4 笔真实 time-stop 卖单（600110/601208/603626/600105，holding_trading_days 与 calendar_source 完整回读） |
| A7 风险执行 | PASS | budget=0、triggered=False、declared_enforcement=`not_verified`（声明性 WARN，同前） |
| A8 费用 | PASS | 当日 filled=13 全 `actual`；closed_sell=7 全 `full_lifecycle`（双边佣金完整） |
| A9 entry funnel | PASS | persisted 与独立重算一致 604/604、unique 14/14 |
| A10 行为代际 | PASS | 604 actionable 全 gen-0001-7c1c862d6bcdde9c（fingerprint 一致） |
| A11 索引一致性 | PASS | schema v3：closed=294、eligible=71、bucket/quartile 守恒、hashes=True |
| E1 经济 | 可观测 | baseline 100,000 / current 95,380.13 → unadjusted -4.62%（未配置经济阈值，NOT_EVALUABLE） |
| 归因守恒 | PASS | gross/net delta≈1e-13；attributed=693 / unattributed=338（全 08-12 前） |

## 2. 当日交易摘要（trades.json 直读）

- 决策 21,696：hold=14,711 / block_new_entry=5,597 / open=171 / add=433 / exit=567。
- 当日 18 条 trade：buy 10（filled 6：002138 / 002173 / 002185 / 002902 / 600127 / 601218；cancelled 3：600127 ×2 / 601218 ×1；expired 1：601086）、sell 8（filled 7：000981 / 002655 / 600127 / 600110 / 601208 / 603626 / 600105；expired 1：601218）。
  - 注：600127 同一天买 500 后又卖 400（不同 lot），601218 buy cancelled + sell expired 均有合法收口。
- 当日已实现净收益（7 个 full_lifecycle CLOSED）：**+943.41**（明细 §3）。
- 收盘持仓 6：cash=53,108.13 / equity=95,380.13 / market_value=42,272.00 / floating=-305.00（positions API 直读）。
- Sweep：daily worker completed_at=2026-09-21T16:06:17+08:00、settled_trade_date=2026-09-21；request_gate 仅 `withdrawable_amount_empty`（0）阻塞,属正常；phase2 stability=ok（realization executor 已启用）；ledger principal=100,000 / high-water=113,026.03 / swept_total=6,000 / pending=0 / inflight=0。

## 3. 数据成熟度

| 指标 | 当前 | 门槛 | 缺口 |
|---|---|---|---|
| 完整交易日 | 13（09-03~09-21） | ≥10（已满足） | 0 |
| fee-complete scored CLOSED | **71**（恢复层 58 + 生产 13）/ 80 | ≥80 | 差 9 笔 |
| final_score 四分位 | Q1=18 / Q2=18 / Q3=18 / Q4=17 | 每桶 ≥20 | 最小桶差 3 笔 |
| generation same/unknown/cross | 25 / 46 / 0 | cross=0 | 0 |
| production full_lifecycle | 13 | 持续累计 | — |

生产 `full_lifecycle` 13 笔明细（今日新增 7 笔加粗；数据直接取 `index.json → closed_lot_evidence`）：

| entry→exit | symbol | entry_score | qty | gross | net |
|---|---|---|---|---|---|
| 09-16→09-17 | 002212 | 1.000 | 1300 | +130.0 | +113.85 |
| 09-16→09-17 | 002491 | 0.995 | 300 | +287.0 | +273.32 |
| 09-16→09-17 | 603082 | 0.991 | 100 | -161.0 | -172.21 |
| 09-16→09-17 | 002585 | 0.805 | 700 | -280.0 | -295.10 |
| 09-17→09-18 | 002584 | 0.990 | 900 | -437.0 | -452.63 |
| 09-17→09-18 | 600103 | 0.953 | 2600 | -26.0 | -42.20 |
| **09-18→09-21** | **002655** | **0.948** | 100 | -82.0 | **-92.00** |
| **09-18→09-21** | **600127** | **0.805** | 400 | +864.0 | **+851.38** |
| **09-18→09-21** | **000981** | **0.894** | 2400 | -174.0 | **-187.65** |
| **09-18→09-21** | **603626** | **0.991** | 400 | +60.0 | **+43.74** |
| **09-18→09-21** | **600105** | **0.944** | 100 | -3.0 | **-13.69** |
| **09-18→09-21** | **601208** | **0.768** | 100 | +163.0 | **+151.57** |
| **09-18→09-21** | **600110** | **0.776** | 600 | +204.0 | **+190.06** |

今日 7 笔 net 合计 = -92.00 - 187.65 + 851.38 - 13.69 + 151.57 + 43.74 + 190.06 = **+943.41** ✓。

## 4. §8 六问

| 问 | 裁决 | 依据 |
|---|---|---|
| 问 2/4 tail 槽位/现金 | `KEEP_CURRENT`（条件性） | 09-03~09-16 连续十日零触发已达条件；09-17 曾触发 1 次但合法 HOLD、无 actionable，09-18/21 均零触发，重开条件未出现（09-23 复核） |
| 问 1/5 impact 参数效果 | `NOT_READY` | 71/80 差 9 笔；候选参数未做时序离线重放 |
| 问 3 单调性 | `NOT_READY` | 四分位 -135.87 / +19.32 / -151.79 / -78.92 非单调，最小桶 18<20 |
| 问 6 持有期 | 可计算 | fee-complete CLOSED 71 持有期以 T+1 隔日（1 日历日）为主 47/71 |
| E1 经济 | NOT_EVALUABLE | 未配置经济阈值，不以结构 PASS 代替 |

**总裁决：`NOT_READY_OR_CONFLICTING`（问 2/4 条件性 KEEP_CURRENT 除外）**——未改动任何参数、配置或部署。

## 5. 证据与文件

- `docs/harness/postmarket-evidence/raw/20260921-session-5/`（session/trades/positions/attribution×4/sweep×2/decisions 21,696/postmarket-check.txt）
- 索引：`index.json`（schema v3、closed=294、eligible=71、恢复层 58 SHA 已核验、production=13、四分位 18-18-18-17）
- decisions 导出经 gzip 压缩传输（1m22s）规避原 300s 截断问题。