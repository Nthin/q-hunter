# 2026-09-15 盘后验证报告（补执行于 2026-09-16）

> 补执行说明：09-15 当日未执行盘后验证，于 09-16 开盘前补做。所有证据均从远端只读接口与容器内只读 SQL 导出，未修改任何 session/持仓/参数/归因/Sweep 状态。

## 结论先行

**结构 P0 全通过：PASS=22 / FAIL=0 / WARN=3（其中 1 项为补执行时点造成的假象，有效 WARN=2）。** 当日无静默失败，无新增回归。

三项 WARN 的性质：

| WARN | 性质 | 是否阻断 |
|---|---|---|
| A7 `risk_budget_enforcement=not_verified` | 配置非空不等于执行器已读取，既有长期观测项 | 否（仅报告，不自动暂停/平仓） |
| A8 CLOSED 双边费用与净收益 `full_lifecycle_fee_and_net=0` | 所有成交 `commission=0.0`，但 `stamp_duty/transfer_fee/total_fee=null`、`realized_fee_coverage=null` | **阻断真实净收益调参裁决**，不阻断结构验证 |
| A9 全局 entry funnel | **补执行时点引入的采集假象，非当日缺陷**：脚本从实时 API 读 manifest 时，`entry_funnel.latest` 已被 09-16 盘中 tick 滚动为 `2026-09-16`。用采集时点（09:26）的本地 `session.json` 复跑同一判定逻辑，A9 为 **PASS** | 否（已复现验证，见下） |

### A9 根因与复现验证（修正 09-16 初版的错误判断）
初版报告称 A9 是「脚本只读 `entry_funnel.latest` 顶层、未覆盖 `by_date`」的脚本缺陷。**该判断已证伪并撤回**：

- `entry_funnel.latest.trade_date` 实测为 `2026-09-15`，与 `--date` 一致，脚本第一个判定（`postmarket_check.py` L633-636）通过，不存在 `by_date` 读取路径问题；
- 按脚本 L649-689 的口径重算，`by_action_outcome`、`actionable_count`、`unique_opportunity_count` 三项全部与 manifest 一致；
- 因此脚本走的是 `elif not full_decision_source`（L642）分支，而该变量由 `--decisions-json` 决定（L217），本次已传入。

**真实根因是时序**：本轮为 09-16 开盘后补做。`session.json` 采集于 09-16 09:26（此时 `latest` 仍为 09-15），但检查脚本在 09:33 后从**实时 API** 重读 manifest —— 此时 09-16 盘中 tick（`last_intraday_tick_at=2026-09-16T02:12:47Z`）已将 `latest` 覆盖为 `2026-09-16`，`by_date` 新增 `2026-09-16` 键，导致 `latest.trade_date != --date` 而落入第一分支 WARN。

**复现验证**：改用采集时点的本地 `session.json` 重跑同一判定逻辑：

```
latest.trade_date = 2026-09-15 | --date = 2026-09-15
→ 判定：PASS
   persisted == expected : True
   actionable           : 706 / 706
   unique_opportunity   : 10 / 10
```

结论：A9 数据无缺口。**脚本按 `latest.trade_date != --date` 判定并阻断是正确设计**（防止用滚动后的 `latest` 冒充目标日），不应修改；需要修正的是补执行的采集时点。09-15 当日若按时在 15:30 后执行，A9 会如 09-14 一样 PASS（09-14 检查输出 A9 为 PASS，可作为对照）。

**有效 WARN 应为 2 项**（A7 风险接线、A8 费用），A9 不计入当日缺陷。

### A9 独立重算交叉验证
| 指标 | manifest `latest` | 完整决策独立重算 | 一致 |
|---|---|---|---|
| decision_count | 23063 | 23063 | ✅ |
| actionable_count | 706 | 706 | ✅ |
| unique_symbol_count | 6 | 6 | ✅ |
| unique_opportunity_count | 10 | 10 | ✅ |
| open:ordered / cooldown / window_blocked / open_order_exists / price_invalid | 6 / 202 / 10 / 1 / 1 | 6 / 202 / 10 / 1 / 1 | ✅ |
| add:cooldown / window_blocked | 478 / 8 | 478 / 8 | ✅ |
| by_generation | gen-0001 全 706 | gen-0001 全 706 | ✅ |

结论：A9 数据本身完整可核，三项守恒全部对齐；WARN 纯粹由补执行时点落在次日盘中造成，已留痕，不改数据、不改脚本。

---

## 一、P0 结构回归证据表

| 项 | 检查 | 结果 | 证据 |
|---|---|---|---|
| A0 | 服务健康 / session=5 / 完整决策 | PASS | `/health`=ok；DecisionSnapshot=23063 |
| A1 | score 审计 | PASS | ABR 三策略 `score_method_classes` 全 `rule_based`（impact 4487 / intraday 2028 / liquidity 698 行）；`unknown_count` 异常行=0；`audit_ok` 异常=0；manifest `score_audit.unknown_triggered=0` |
| A2 | OPEN/ADD 全量收口 | PASS | actionable=706；`ordered`6 / `cooldown`680 / `window_blocked`18 / `open_order_exists`1 / `price_invalid`1；**既无 linked_trade_id 又无合法 outcome 的决策 = 0**；`pending_after_finalize=0` |
| A3/A4 | 槽位与计数守恒 | PASS | `query_ok=true`；occupied=4 ≤ max=10；occupied=4 = \|positions(2) ∪ open_or_uncertain(2)\|=4；`raw=86 = independent=62 + suppressed=24` |
| A5 | mutex 独立族 | PASS | 当日多 ABR 同时触发行=0（mutex 未激活，非缺陷）；`min_triggered_hunts_for_open=2`、`for_add=1` 全量读回；单族不满足门槛仍 OPEN/ADD 的=0 |
| A6 | 交易日 time-stop | PASS | 日历 `status=ok`、`source=gm_provider`、`coverage=true`、`skipped=false`；真实 `trigger_strategy_code=intraday_time_stop` 卖单=3（000980/603336/603938），全部 `holding_trading_days=1`、`calendar_source=gm_provider`、`buy_date=2026-09-14` |
| A7 | 风险执行状态 | PASS + WARN | `status=disabled`、`account_source=session.metrics_json`、baseline=100000、current_equity=95365.70、budget=0.0、triggered=false、`risk_budget_enforcement=not_verified` |
| A8 | 费用 | PASS + WARN | 当日 filled=12，`execution_fees.status` 全 `actual`；但 `commission=0.0`、`stamp_duty/transfer_fee/other_fee/total_fee=null`、`realized_fee_coverage=null` → 无 full_lifecycle 净收益 |
| A9 | entry funnel | WARN（采集假象，已复现证伪） | 本地快照复跑为 PASS；三项守恒全对齐；根因为补执行时点落在 09-16 盘中，`latest` 已滚动为 09-16 |
| A10 | 行为配置代际 | PASS | 全 session 与全部 706 条 actionable 决策 `generation_id=gen-0001-7c1c862d6bcdde9c`，fingerprint=`7c1c862d6bcdde9c3d95a647f8fc16c7828fa583058a1bc19dfc9db82329ba76`；unknown 决策=0 |
| A11 | 索引一致性 | PASS | schema=2；closed=277、eligible=0、bucket_sum=0、bucket_match=true、hashes=true |
| E1 | 经济结果 | PASS（NOT_EVALUABLE） | baseline=100000、current_equity=95365.70、`unadjusted_return=-4.63%`、`unadjusted_drawdown=0.838`、`cash_flow_adjustment=not_available`；未配置经济阈值 |
| — | 归因守恒 | PASS | gross_delta≈9.1e-13、net_delta=0；attributed=657、unattributed=337（no_fifo_buy_lots=247、no_triggered_hunt=90） |

### 当日成交明细（14 笔下单，12 笔成交）

- 买入成交 4：600172×500@16.476、002487×200@38.22、600488×1200@6.29、002897×100@73.49
- 买入未成交 2：002487×200 `cancelled`、002585×700 `expired`（均有 `not_applicable` 费用状态，非静默失败）
- 卖出成交 8（09:30 集中）：3 笔 `intraday_time_stop` + 5 笔 `intraday_exit_signal`
- 卖出 gross PnL：+703、-408、-104、-49、+212、-174、-413、-1056

---

## 二、数据成熟度（累计索引读回）

索引 `updated_at=2026-09-16T02:03:11Z`，已纳入 09-15，共 **9 个完整数据日**（09-03、09-04、09-07、09-08、09-09、09-10、09-11、09-14、09-15），`raw_incomplete_days=0`。

| 指标 | 当前值 | 门槛 | 缺口 |
|---|---|---|---|
| 完整数据交易日 | 9 | 提前裁决 10 / 标准 20 | 缺 1 日（提前）/ 11 日（标准） |
| CLOSED round-trip | 277 | 提前 80 / 标准 100 | **数量已超**，但 eligible=0 |
| 可裁决 CLOSED（full_lifecycle 费用完整） | **0** | 提前 80 / 标准 100 | 缺 80 |
| 分桶样本（每桶 ≥20） | 0 | 4 桶 × 20 | 全缺 |
| OPEN lots | 4 | — | — |
| 跨代/未知代 CLOSED | 269 | — | 不可混入同质样本 |
| `total_eligible_net_pnl` | 0 | — | — |

**核心阻塞**：`fee_incomplete_closed_lots=277/277`。所有历史成交 `commission=0.0` 且印花税/过户费/总费为 `null`，`realized_fee_coverage` 全为 `null`。因此：
- 问 1/5（impact 效果）、问 3（分数-净收益单调性）**不可裁决** —— 无扣费净收益；
- 问 6（持有期结构）同样依赖扣费净收益，不可裁决；
- 结构验证（A1–A7、A9–A11）不受此阻塞。

---

## 三、§8 六问状态

| 问 | 主题 | 状态 | 说明 |
|---|---|---|---|
| 1/5 | impact 参数效果 / tail 阈值重放 | **NOT_READY** | 完整日 9 < 10；且 eligible CLOSED=0，无扣费净收益。历史重放仅有 09-10 一次（`tail-threshold-replay-20260910.json`），未覆盖新窗口 |
| 2/4 | tail 预留槽位/现金 | **差 1 日达条件性关闭** | 自 P0 上线连续 **9 个完整交易日** tail `triggered=0` 且 `primary=tail` 的 `actionable=0`（逐日流水见下）。门槛为连续 ≥10 个完整交易日 |
| 3 | 分数-净收益单调性 | **NOT_READY** | eligible CLOSED=0（需 ≥80 且每桶 ≥20） |
| 6 | 持有期结构 | **NOT_READY** | 后窗口（09-02 后）需 ≥10 完整日且 CLOSED ≥50 扣费样本；现 9 日、eligible=0 |

### tail 连续零触发逐日流水（读回自各日原始 decisions.json）

| 交易日 | tail triggered | tail actionable |
|---|---|---|
| 2026-09-03 | 0 | 0 |
| 2026-09-04 | 0 | 0 |
| 2026-09-07 | 0 | 0 |
| 2026-09-08 | 0 | 0 |
| 2026-09-09 | 0 | 0 |
| 2026-09-10 | 0 | 0 |
| 2026-09-11 | 0 | 0 |
| 2026-09-14 | 0 | 0 |
| 2026-09-15 | 0 | 0 |

累计 9 个完整交易日全部为 0。按当前进度，**下一交易日（09-16）若继续为 0，即达连续 10 日门槛**，可据 skill 问 2/4 非收敛裁决路径输出 `KEEP_CURRENT`（不为 tail 预留槽位/现金），并关闭问 2/4 为「已裁决（条件性）」。该路径仅治理本 skill 的门槛/裁决口径，不改 `tail_vol_threshold`、session、持仓、Sweep 或交易链路。

度量口径留痕：`tail_volume_ratio` 分母为到 14:50 的累计成交量；PRD 要求 14:50~14:55 挂单，故结构性排除最后 10 分钟量能，触发被系统性压低 —— 属结构性错配而非数据缺失。

---

## 四、风险、费用与 Sweep 状态（只读）

- **风险**：`status=disabled`，baseline=100000、current_equity=95365.70、budget=0.0、`triggered=false`、`trigger_action=disabled`、`open_position_protection_after_trigger=not_provided_by_pause`、`risk_budget_enforcement=not_verified`。仅报告，未做任何暂停/平仓/改配置动作。
- **费用**：`execution_fees.status` 可区分（`actual` / `not_applicable` 均出现）；但 `realized_fee_coverage` 全 `null`，`full_lifecycle_fee_and_net=0`。
- **Sweep**：`status=enabled`，principal=100000.00、profit_high_water=113026.03、swept_total=6000.00、withdrawn_total=6000.00、pending=0、sweep_ratio=0.5、trigger=2000、step=1000、`last_settled_trade_date=2026-09-15`。Phase 1/2 状态未变更。
- **持仓（4）**：600172×500（浮亏 -38）、600488×1200（-408）、002897×100（+136）、002487×200（+576）；合计浮盈 +108，market_value=30887，current_cash=64345.26，current_equity=95232.26。

---

## 五、本轮裁决

**结构：PASS（22/0/3）。** 无静默失败，无回归，允许继续积累样本。

**调参裁决：`NOT_READY_OR_CONFLICTING`。** 理由：
1. 可裁决 CLOSED 样本 = 0（费用链路无 full_lifecycle 覆盖），问 1/3/5/6 均无净收益证据；
2. 完整数据日 9 < 提前门槛 10，下一交易日可越过；
3. 问 2/4 距条件性 `KEEP_CURRENT` 差 1 个交易日。

**未做任何参数、配置、代码、部署、迁移变更。**

---

## 六、原始证据

目录：`docs/harness/postmarket-evidence/raw/20260915-session-5/`

| 文件 | SHA-256（前 16） |
|---|---|
| decisions.json | `90db92d275bfd5f9` |
| session.json | `0e906b9127614aff` |
| trades.json | `810481300a2b1948` |
| positions.json | `fdbc5c788fbe1b10` |
| attr-strategy.json | `5190ab031d94b017` |
| attr-family.json | `22dfa6f82a1bfc5a` |
| attr-route.json | `5a0afa5064d277a1` |
| attr-daily.json | `a5cb9013fa56a571` |
| sweep-status.json | `8f1e9b938619a3f0` |
| sweep-ledger.json | `a419120897878a38` |

检查脚本输出：`docs/harness/postmarket-evidence/raw/20260915-session-5/postmarket-check.txt`
累计索引：`docs/harness/postmarket-evidence/index.json`（从全部 9 日原始证据完整重建并读回）
