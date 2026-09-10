# tail 预留槽位/现金观察任务评估（截至 2026-09-10）

> 目的：评估「tail_execution_continuation 预留槽位/现金必要性」观察周期与 tail_vol_threshold 阈值设定是否合理。裁决结论：**已确认采纳「非收敛裁决主线 + 阈值反事实重放挂靠」，否决维持现状；连续 ≥10 个完整交易日 0 触发即可条件性关闭问 2/4，反事实重放不阻塞关闭。**

## 1 背景

- **策略**：`tail_execution_continuation`（尾盘量价延续），14:50–14:55 CST 窗口内识别量价执行残留并限价挂单；触发条件为 `tail_volume_ratio ≥ tail_vol_threshold` 且 `dev_vwap ≥ dev_vwap_min(0.005)`；gap < -5% 直接拒绝；holding_period 声明 2–5d（time_stop_days=5）。
- **运行参数**：registry 默认 `tail_vol_threshold=0.35`，group 4 `params_override` 实际运行值 **0.33**（已从 `strategy_group_members` 持久状态读回确认，当日决策 reason 字面量 `tail_vol=0.113/0.33` 交叉印证）。
- **观察任务（skill 问 2/4，并关联问 1/5 的 tail 阈值候选）**：评估「为 tail 信号预留槽位/现金」是否有价值。证据口径：primary=tail 的 actionable 决策（含 blocked）、blocked opportunity proxy 与被预留资源挤出的实际持仓净收益对比。
- **原门槛**：可裁决需完整数据 ≥10 交易日、tail actionable ≥20、capacity/cash blocked 且 horizon 成熟样本 ≥10。该门槛隐含 tail 会触发的前提，现口径下不可收敛。
- **已确认的新门槛**：连续 ≥10 个完整交易日 tail 策略 `triggered=0`，且 `primary=tail` actionable=0，即裁决 `KEEP_CURRENT`（不预留）并条件性关闭问 2/4；真实触发后按约定自动重开。

## 2 观察 7 日的真实输出（每日盘后验证均有 tail 记录）

| 交易日 | 窗口内进入评分（标的-决策） | 触发数 | 当日最大 tail_vol | actionable | 备注 |
|---|---|---|---|---|---|
| 09-02 | （当日无完整决策导出） | — | — | 0 | 报告记录：0 笔 tail primary 决策 |
| 09-03 | 614 | 0 | 0.297（603978） | 0 | 距阈值差 0.033 |
| 09-04 | 649 | 0 | 0.238（600657） | 0 | |
| 09-07 | 686 | 0 | 0.241（603391） | 0 | |
| 09-08 | 666 | 0 | 0.256（601609） | 0 | |
| 09-09 | 507 | 0 | 0.233（603112） | 0 | |
| 09-10 | 522 | 0 | 0.204（603880） | 0 | |

- **链路是活的**：每天 500–700 个标的-决策真实进入评分逻辑（非「非目标窗口」跳过），22/131 标的满足第二条件 dev_vwap≥0.005；卡死点唯一且稳定：tail_vol 未达 0.33。
- **触发率为 0/7 日**：`index.json` tail 计数（actionable/blocked/matured）恒为 0。

## 3 阈值反事实（基于既有证据的静态重算，非离线重放）

对窗口内每标的取当日最大 tail_vol（保留 dev_vwap≥0.005 约束）统计：

| tail_vol_threshold | 6 日累计触发（标的-日） | 逐日分布 |
|---|---|---|
| 0.33（现行） | **0** | 全 0 |
| 0.30 | **0** | 全 0 |
| 0.25 | 4 | 09-03×3、09-08×1 |
| 0.20 | 12 | 09-03×4、09-07×2、09-08×4、09-09×1、09-10×1 |

- 即使降到 0.25，期望 actionable 约 0.7 笔/日，达 20 笔 actionable 还需约 29 个交易日；达「blocked 且成熟 ≥10」更远。
- 阈值降到 0.20 才有约 2 笔/日，但 0.20 附近触发的信号质量未知——反事实只是触发数，不代表正收益，且 0.33 的原设定可能正是在过滤低质量尾盘延续。

## 4 双轨主轨首次全约束重放（2026-09-10）

已按持久化 DecisionSnapshot、`paper_trades_v2`、`paper_daily_snapshots` 与 `minute_bars(freq=5)` 执行时间顺序重放；复用生产 `aggregate_signals` 的 mutex/独立族语义，并执行退出优先、T+1、time-stop、槽位、现金、冷却、open-order 防重、保守 5 分钟限价成交及费用。

| tail_vol_threshold | tail actionable 决策 | 主要收口 | 新增成交/闭环 | 相对基线权益 | 裁决 |
|---|---:|---|---|---:|---|
| 0.33（现行） | 0 | 无 | 0 | 0 | OBSERVATIONAL_ONLY |
| 0.30 | 0 | 无 | 0 | 0 | OBSERVATIONAL_ONLY |
| 0.25 | 8 | capacity_blocked×8 | 0 | 0 | OBSERVATIONAL_ONLY |
| 0.20 | 19 | capacity×16 / open_order×2 / ordered×1 | 1 笔成交并闭环，扣费净收益 -9.6083 | -9.6083 | OBSERVATIONAL_ONLY |

- 初始 FIFO 持仓与窗口前一日持久快照精确一致；现行阈值基线期末 7 个持仓及数量也与持久状态精确一致。
- 基线期末现金/权益比持久状态高 722.1697 元；已按 108 笔真实成交逐日分解：窗口内 Sweep `effective_delta=0`，`PaperTrade.commission` 全为空，按佣金最低 5 元、过户费万 0.1、卖出印花税万 5 估算费用为 736.5150 元，剩余差异 -14.3454 元。故差异已定位到 broker 交易费用未逐单持久化这一证据边界，而非持仓/成交漏放；精确费用仍不可回放，按 fail-closed 保持 `OBSERVATIONAL_ONLY`，不能据 -9.6083 直接调参。
- 结果补充了静态触发计数缺失的资源事实：0.25 下虽然出现 tail 信号，但全部发生在满槽状态；0.20 只有 1 笔真正获得资源并成交，仍没有稳定 alpha 证据。

## 5 判断：观察周期与阈值是否合理

**观察周期对问 1/3/6 合理；原门槛对问 2/4 结构性失效，问 5 中 tail 阈值候选也无法从现行 live 样本获得收益证据**：

- 问 1/3（impact、分数单调性）：样本随时间自然累计（CLOSED 44、约 5–6 笔/日），13 个交易日左右到调参门槛，观察周期合理。
- 问 2/4（tail 阻断原因与预留必要性）：原门槛隐含假设「tail 会触发」，但运行 7 日触发 0 次。**样本量不随观察天数增长，原门槛永远无法达到——这是门槛设计缺陷，不是数据不足**。
- 问 5（是否调整阈值）：降阈值反事实回答 tail 是否可能产生 alpha，不替代问 2/4 的资源预留裁决；必须挂靠完整离线重放，不能用触发数直接推导收益。
- P0 明确未新增 tail 预留机制，因此当前不存在槽位/现金被 tail 固定占用的生产成本；`KEEP_CURRENT` 的语义是维持「不预留」，并停止无信息增益的等待。

## 6 已确认方案与生效边界

1. **主线已采纳——改门槛裁决路径**：连续 ≥10 个完整交易日 tail 策略 `triggered=0`，且 `primary=tail` actionable=0，即裁决 `KEEP_CURRENT`（不预留槽位/现金），问 2/4 标记为「已裁决（条件性）」。截至 09-10 已积累 7 日，维持 0 触发时再 3 个交易日即可关闭。
2. **补充已采纳——阈值反事实重放挂靠**：在问 1/3/5 达到分级提前门槛或标准门槛时，将 `tail_vol_threshold ∈ {0.30, 0.25, 0.20}` 纳入离线重放，与 impact/分数候选执行同一套时间顺序、mutex、槽位/现金、T+1、time-stop、费用与失败收口。它仅回答 tail 是否有 alpha/是否值得降阈值，不替代也不阻塞问 2/4 关闭。
3. **维持现状继续等待已否决**：不再以原 `actionable≥20` 门槛让问 2/4 无限等待。
4. **重开条件**：问 2/4 关闭后，任一交易日出现 tail actionable>0；或离线重放支持下调、经用户另行确认实际下调后 tail 开始真实触发，则自动重开，用真实 blocked 样本重新评估预留必要性。未经离线净收益与稳定性证据、用户确认及后续真实触发，不因静态反事实触发数自动重开。
5. **不变项**：本轮只调整验证治理口径，不改 `tail_vol_threshold`、session、持仓、Sweep 或交易链路。

## 7 剩余观察周期与整体收敛时间

| 项 | 当前/门槛 | 预计剩余交易日 | 收敛条件 |
|---|---|---|---|
| 问 2/4 tail | 7/10 日，triggered=0、actionable=0 | **3 日** | 后续 3 日继续为 0 即条件性关闭；出现真实 actionable 则转入有样本路径 |
| 问 6 持有期 | 7/10 日，CLOSED=44/50 | **约 3 日** | ≥10 完整交易日且 CLOSED≥50 |
| 问 1/3/5（分级提前） | 7/10 日，CLOSED=44/80 | **约 6–8 日** | ≥10 完整交易日、四分位每桶≥20、前后窗口方向一致、无单笔极值主导，并完成全约束离线重放 |
| 问 1/3/5（标准回退） | 7/20 日，CLOSED=44/100 | **约 13 日** | 提前门槛任一项不足或冲突时自动适用 |

- **已确认采用分级提前裁决：按当前节奏，整体观察任务预计还需 6–8 个交易日，约在 2026-09-18 至 09-22 收敛；若提前门槛证据不足，则自动回退为约 13 个交易日、09-30 前后。**
- 提前门槛 CLOSED 尚缺 36 笔；按近期待闭环速度 5–6 笔/日约需 6–8 日。即使较早达到 10 个完整交易日，CLOSED≥80 与每桶≥20 仍是绑定条件。
- 离线重放必须在等待期内准备完成，否则样本达标后仍会增加工程等待时间；达标不保证 `PROPOSE_TUNING`，证据冲突时不得强行提前裁决，必须回退标准门槛。
- 不以降低生产开仓阈值、增加槽位/资金或混入 P0 前不可比样本来加速；这些方式会污染样本或引入新的交易风险。

## 8 数据来源与可复现性

- 原始证据：`docs/harness/postmarket-evidence/raw/2026090X-session-5/decisions.json`（每日完整 DecisionSnapshot，SHA-256 存 `index.json`）。
- 全约束重放：`docs/harness/postmarket-evidence/replay/tail-threshold-replay-20260910.json`，SHA-256 `967838e077b0a99e4d23e158ce7600e31df9c1fc4b729ff26443a1a9612023d1`；执行入口 `.agents/skills/q-hunter-postmarket-review/scripts/postmarket_tail_replay.py`。
- 运行参数：`strategy_group_members`（group_id=4, strategy_code=tail_execution_continuation）`params_override={"dev_vwap_min": 0.005, "tail_vol_threshold": 0.33}`，只读 SQL 读回。
- 反事实口径：窗口（decision_time 06:50–06:55 UTC）内 `hunt_signals[strategy_code=tail_execution_continuation]`，detail 取 `tail_volume_ratio`/`dev_vwap`，按 symbol 取当日最大值；未做成交可行性/费用调整，仅用于触发率评估。
- 关联：`postmarket-verification-20260910.md` §4、skill「问 2/4 · tail 预留槽位/现金」与「问 1/5 · impact 参数效果」、`paper-trading-order-behavior-correction-plan-20260831.md` §8/§10。
