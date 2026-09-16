# 盘后验证 2026-09-16（P0 上线后第 10 个完整交易日）

**结论先行**：结构检查 PASS=23 / FAIL=0 / WARN=2；OPEN/ADD 全量收口无静默失败；Sweep 未受影响。**tail 策略连续 10 个完整交易日 `triggered=0` 且 `primary=tail` actionable=0，问 2/4 达到「非收敛裁决」门槛 → 裁决 `KEEP_CURRENT`（条件性）：不为 tail 预留槽位/现金**。09-16 原始检查因生产费用映射缺陷得到 `eligible_closed_lots=0`；随后通过终端交易导出逐笔恢复历史费用，schema v3 累计索引现有费用完整且有 score 的 CLOSED lot **58/80**，四分位 15/14/15/14，问 1/3/5 仍因样本不足而 `NOT_READY`。历史 58 笔未回填生产数据库；仅经用户另行授权补齐当前 4 个过渡持仓买单的真实费用，以保证明日平仓能直接形成生产全生命周期净收益。

- session=5（group 4，激进型主策略组），镜像沿用 `q-hunter:20260912-133608-f60323e`
- 决策快照 23,347 条（hold 15,988 / block_new_entry 6,548 / add 528 / open 267 / exit 16）
- 当日成交 9 笔：4 sell filled + 4 buy filled + 1 buy expired
- 账户：equity 95,679.70（baseline 100,000）、cash 65,440.70、持仓 4、浮动 +348.00

## 1. P0 证据表

| 检查 | 结果 | 关键证据 |
|---|---|---|
| A1 score 审计 | PASS | 新快照 23,347 笔；ABR 非 rule_based=0；unknown 合计=0；audit_ok 异常=0；manifest `score_audit.unknown_triggered=0` |
| A2 OPEN/ADD 收口 | PASS | actionable=795，outcomes `cooldown=772 / window_blocked=18 / ordered=5`；静默失败=0；`pending_after_finalize=0` |
| A3/A4 槽位守恒 | PASS | occupied=5 ≤ max=10；positions=4 ∪ open_or_uncertain=1 = 5；`query_ok=true`；`raw=42+20=62` |
| A5 mutex 独立族 | PASS | 同族压制 20 笔；abr_tick 族计数=1；OPEN/ADD 独立族均满足各自门槛 |
| A6 time-stop | PASS | 日历 status=ok / source=gm_provider / coverage=true / skipped=false；真实 time-stop 卖单 1 笔（002487）字段完整 |
| A7 风险执行 | PASS + WARN | risk_budget `disabled`、budget=0、triggered=false、`declared_enforcement=not_verified`（WARN：`max_loss_budget=0` 时接线未验证，已冻结语义） |
| A8 费用净收益 | PASS + WARN | filled=8 全 `actual`，但生产链错误记录为 `commission=0` 且 `realized_fee_coverage=null` → CLOSED 双边费用完整=0。盘后只读复核确认 bridge 原始订单的真实手续费可取，属于映射缺陷（阻断净收益裁决，不阻断结构） |
| A9 entry funnel | PASS | persisted 与独立重算完全一致（`open: ordered=5/window=6/cooldown=256`；`add: cooldown=516/window=12`）；actionable=795/795，unique_opportunity=12/12 |
| A10 配置代际 | PASS | session 与 795 条 actionable 全为 `gen-0001-7c1c862d6bcdde9c`，unknown=0 |
| A11 索引一致性 | PASS | schema v2；closed=281 / eligible=0 / bucket_sum=0 / bucket_match=true / hashes=true |
| E1 经济结果 | PASS（NOT_EVALUABLE） | unadjusted_return=-4.32%、unadjusted_drawdown=83.80%（历史估值 bug 窗口污染，不作为经济裁决）；未配置经济阈值 |
| 归因守恒 | PASS | delta≈0（9.1e-13 容差内）；attributed=658 / unattributed=337（全为 08-12 前历史快照缺口） |

## 2. 当日交易与决策

**成交**（按时间）：

| 时间(UTC) | 方向 | 标的 | 数量 | 价格 | 状态 | gross | 触发策略 |
|---|---|---|---|---|---|---|---|
| 01:32 | sell | 002897 | 100 | 73.46 | filled | -3.00 | intraday_exit_signal |
| 01:33 | sell | 600172 | 500 | 16.42 | filled | -28.00 | intraday_exit_signal |
| 01:33 | sell | 600488 | 1200 | 6.10 | filled | -228.00 | intraday_exit_signal |
| 01:33 | sell | 002487 | 200 | 40.84 | filled | +524.00 | intraday_time_stop |
| 01:48 | buy | 002212 | 1300 | 6.99 | filled | — | dragon_tiger |
| 01:48 | buy | 002491 | 300 | 22.96 | filled | — | dragon_tiger |
| 03:01 | buy | 603082 | 100 | 52.92 | filled | — | dragon_tiger |
| 03:24 | buy | 002585 | 700 | 12.32 | filled | — | dragon_tiger |
| 07:56 | buy | 003026 | 200 | — | expired | — | impact_sweep_recovery |

- 4 笔卖出合计 gross +265.00；唯一 time-stop 卖单 002487 单笔贡献 +524.00（hd=1）。
- 003026 买单 expired：dispatch 收口为 `ordered` 后订单自然终结，非静默失败（A2 已验证链路完整）。
- actionable primary 分布：dragon_tiger 714 / opening_auction_continuation 77 / impact_sweep_recovery 4；tail 相关 = 0。
- 当日归因（FIFO 全生命周期口径）：impact_sweep_recovery +284.91、opening_auction_continuation +237.97、dragon_tiger -179.11、intraday_execution_follow -78.78。

## 3. 数据成熟度表

| 指标 | 当前 | 门槛（提前档） | 缺口 |
|---|---|---|---|
| 完整数据交易日 | 10（09-02~09-16） | ≥10 | ✓ 达标 |
| CLOSED round-trip | 281（P0 后 entry 68，其中有 entry_score 58） | ≥80 | 差 22 笔（按 5–6 笔/日约 4 交易日） |
| eligible CLOSED（扣费净收益） | 累计索引（历史恢复层）**58** | ≥80 / 每桶 ≥20 | 距 80 差 22；未回填生产数据库 |
| final_score 四分位 | Q1/Q2/Q3/Q4 = **15/14/15/14** | 每桶 ≥20 | 最小桶差 6；总量仍不足 80 |
| tail triggered | 连续 10 日 = 0 | — | 问 2/4 已达非收敛门槛 |
| tail actionable | 累计 = 0 | ≥20 | 0（结构性零触发） |

**费用阻断根因（不是样本不足）**：全部 528 笔 sell trade 的 `net_pnl=null`、`realized_fee_coverage=null`；`execution_fees.status` 分布 `missing=276 / not_applicable=236 / actual=16`，16 笔 actual 被错误记录为 `commission=0.0` 且 `total_fee=null`。09-16 盘后对运行中 bridge 做同单只读查询，原始订单 `filled_commission` 与 Windows 终端“手续费”逐笔完全一致：4 笔买入均 5.00，4 笔卖出分别 9.8833 / 8.8887 / 8.8572 / 9.9341，过期单为 0；同一响应的成交回报 `commission` 却为 0。掘金官方文档定义 `filled_commission` 为一笔委托已成交部分的累计手续费。**裁决：数据源有真实费用，当前生产链读取了错误字段。** 对现有 58 个样本的进一步核验显示：全部为完整的一笔买入对应一笔卖出，无部分成交拆分或跨 lot；58/58 的 gross PnL 均等于 `(卖出价-买入价)×数量`（最大误差 0.000641），明确未包含任一侧手续费。因此现有样本的净收益应直接按 `gross - 买单手续费 - 卖单手续费` 计算，不需要 FIFO 分摊；未来出现部分匹配时采用何种分摊方式不在本次证据范围内，不作裁决。禁止使用“纸面零费用”方案。随后导入终端 `交易数据_20260731_20260915.csv`：以交易日、标的、方向、数量、成交均价五项联合匹配，116 个订单中 112 个唯一命中、0 个歧义，未命中的 4 个均为导出截止日后的 09-16 卖单且 bridge 已有费用。72 个双方均有费用的订单金额 72/72 完全一致；导出补齐 bridge 缺失的 40 个订单（成交日 09-04=20、09-09=9、09-11=11），使 58/58 lot 双边费用完整。

## 4. §8 六问裁决

| 问题 | 裁决 | 依据 |
|---|---|---|
| 问 2/4 tail 预留槽位/现金 | **`KEEP_CURRENT`（条件性，已裁决）** | ①连续 10 个完整交易日（09-02~09-16）tail raw_triggered=0 且 primary=tail actionable=0，逐日流水见各证据目录 `decisions.json`；②阈值反事实表（09-10 全约束重放，SHA-256 `967838e0…`）：0.30 无触发、0.25 actionable=8 全 capacity_blocked、0.20 actionable=19 仅 1 笔成交扣费净收益 -9.61；③度量口径：`tail_volume_ratio` 分母为到 14:50 累计量，PRD 要求 14:50~14:55 挂单故结构性排除最后 10 分钟量能，触发被系统性压低——属结构性错配而非数据缺失。结论：不为 tail 预留槽位/现金。**重开条件**：后续任一交易日 tail actionable>0；或离线重放支持下调、经确认实际下调后 tail 真实触发，则自动改走「有触发样本时的必要性裁决」。`{0.30,0.25,0.20}` 仍仅挂靠问 1/5 离线重放，不改生产参数。 |
| 问 1/5 impact 参数效果 | `NOT_READY` | 累计索引已纳入 58 个有 score 的费用完整 CLOSED lot，但仍低于 80 笔提前档，差 22 笔。不可用相关性代替因果。 |
| 问 3 分数-净收益单调性 | `NOT_READY` | 四分位 Q1/Q2/Q3/Q4=15/14/15/14，均值净收益分别 -77.18/-127.61/-94.15/-155.98，当前不单调且每桶不足 20；继续观察，不提前裁决。 |
| 问 6 持有期结构 | 结构达标、净收益待重算 | 后窗口 10 交易日 ✓、CLOSED 68 ≥50 ✓。持有期（日历日）分布：1d=53、2d=1、3d=14，以 T+1 隔日卖出为主。原 gross 胜率 19/68=27.9%、累计 gross -5,700.00；目前已恢复其中 58 个有 score 样本的完整费用，需另行重算问 6，不沿用原净收益 NOT_READY 的费用理由。 |

**本轮总裁决：`NOT_READY_OR_CONFLICTING`（除问 2/4 条件性关闭外）**——未改动任何参数、配置、部署或迁移。

## 5. 证据与实施清单

- 原始证据：`docs/harness/postmarket-evidence/raw/20260916-session-5/`（session/trades/positions/attr×4/sweep×2/decisions 23,347 条/postmarket-check.txt）；bridge 单独恢复审计 `fee-recovery-audit.json`；终端导出合并审计 `fee-recovery-with-terminal-export-audit.json`（58/58 完整，SHA-256 `f4fcb9343ae584ff180ee6947a7822e3c72daacbdde2448b3f1baeac917bf92f`）。
- 索引：`docs/harness/postmarket-evidence/index.json`（schema v3，closed=281 / fee-complete scored eligible=58 / same-generation=12 / pre-generation-tracking unknown=46 / cross=0 / 四分位=15/14/15/14 / bucket 与 quartile 守恒=true / hashes=true）。
- Sweep：status=ok，principal=100,000、high-water=113,026.03、swept=6,000、withdrawn=6,000、`last_settled_trade_date=2026-09-16`、pending/inflight=0——未受影响。
- 部署与过渡数据：用户明确授权后部署 `q-hunter:20260916-203425-6e0575a`；另行授权后仅回填当前 4 个持仓对应买单的真实费用。独立读回确认 cash、持仓、gross/net、订单状态与价格不变，未改 session、策略参数、归因或 Sweep。证据为 `transition-open-buy-fees-before.json`、`transition-open-buy-fees-write-result.json`、`transition-open-buy-fees-after.json`。

## 6. 后续

- 问 1/3/5 不再受历史费用不可恢复或生产映射缺陷阻断：现有 58 个有 score 的 lot 已进入 schema v3 累计索引，新订单由已部署的生产费用链自动持久化；当前仅受 58/80、四分位最小桶 14/20 以及提前裁决的前后窗口/极值/全约束重放条件约束。
- 问 2/4 已条件性关闭，后续按「重开条件」自动监控，不主动调参。
- 明日起继续每日执行盘后 Skill，固定携带历史费用恢复层全量重建并读回索引；报告 `fee-complete scored CLOSED/80`、same/unknown/cross 代际和四分位最小桶。首次满足全部提前门槛即进入 Phase 4，否则按实际缺口持续累计。
