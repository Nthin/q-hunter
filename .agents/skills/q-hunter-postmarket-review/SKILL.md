---
name: q-hunter-postmarket-review
description: q-hunter 模拟盘 P0 结构修正（2026-09-01 上线）后的每日盘后验证、完整决策证据采集、样本成熟度判断与调参分析。当用户在交易日收盘后说“盘后验证”“执行盘后验证”“P0 验证”“验证今天运行情况”“调参分析”“§8 六问”时使用。覆盖 mutex 独立族、槽位硬门、派单收口、归因、交易日 time-stop、分数-净收益单调性、impact 参数效果与 tail 预留槽位/现金必要性；只分析和提出裁决，不自动调参、部署或迁移。
agent_created: true
---

# q-hunter 模拟盘盘后验证与调参推进

## 背景与目标

q-hunter 模拟盘于 2026-09-01 部署 P0 结构修正（计划：`docs/harness/paper-trading-order-behavior-correction-plan-20260831.md`，镜像 `q-hunter:20260901-163017-14b3645`，提交 `a7e54ee`）。本 Skill 在每个交易日收盘后（15:00 后，建议 15:30+）执行：

1. **Phase 1 — 结构回归守卫**：验证 score 审计、OPEN/ADD 收口、槽位、mutex、运行计数与交易日 time-stop；
2. **Phase 2 — 每日完整证据与观测状态**：保存所有决策（包括无 trade 的 blocked/hold）、交易、归因、资源快照、Sweep、风险状态、费用状态、entry funnel 与 generation；
3. **Phase 3 — 样本成熟度与 §8 六问**：逐笔闭环 entry→exit 的**全生命周期实际费用净收益**，按行为代际判断参数效果、收益单调性和 tail 预留必要性；
4. **Phase 4 — 报告与裁决**：结构、数据质量、风险、经济结果及成熟度分开报告；样本达标后输出明确裁决与候选优化 Plan，不自动实施。

## 硬约束

- **远端只读**：不修改 session、持仓、参数、归因、Sweep；不调用 rebuild/backfill/settle/reconcile 等写接口。允许在本地仓库写验证证据和报告。
- **全决策源强制**：`/trades` 只能看到 linked trade，不能证明无 trade 的 blocked/静默失败决策。A2 和 tail 分析必须读取 `decision_snapshots` 全量；缺失时只能 WARN/NOT_READY，不得裁决 PASS。
- **P0 静默失败立即阻断**：任一 `final_action ∈ {open, add}` 决策既无 `linked_trade_id`，又无合法 `dispatch.outcome`，立即停止调参分析并按计划 §5.3 上报；不得被成交样本掩盖。
- `input_manifest.entry_dispatch` / `signal_ensemble.*` / `score_audit.*` 仅代表最近一次运行，不能冒充当日累计；每日累计以完整 DecisionSnapshot 为准。
- 非交易日无数据正常 SKIP；08-12 前 unattributed 历史记录、08-31 前 ABR `score_method=unknown` 不算回归。
- **不自动调参**：即使样本达标也只输出裁决和候选值。参数、配置、代码、部署、迁移必须先更新 Plan，再取得用户明确确认。
- 相关性不是因果：没有遵守时间顺序、mutex、槽位、现金、T+1、time-stop 与费用的离线重放，不得声称某参数调整会提升收益。

## 环境与数据目录

- 首选 API：`http://192.168.100.2:44000`；活跃 session 必须从 `/api/paper-trading/sessions` 动态发现。
- 若本机不在 192.168.100.x 网段，使用：

```bash
ssh -f -N -L 44000:127.0.0.1:44000 qh
# 后续 BASE=http://127.0.0.1:44000
```

- 模拟盘组：group 4，`max_positions=10`，`open_threshold=0.52`。
- ABR mutex：`impact_sweep_recovery` / `liquidity_crash_recovery` / `intraday_execution_follow`，`mutex_group=abr_tick`。
- 每日原始证据目录：`docs/harness/postmarket-evidence/raw/YYYYMMDD-session-{S}/`。
- 累计索引：`docs/harness/postmarket-evidence/index.json`；只保存派生统计、成熟度、原始文件 SHA-256 与分析窗口，不替代原始证据。

## Phase 0 — 前置发现与完整证据导出

1. 确认时间 ≥15:00、`GET /health` 正常，动态发现 active session 并读取 `input_manifest/group_snapshot`。
2. 创建当日原始目录，保存以下 API 原始响应：
   - `session.json`、`trades.json`、`positions.json`；
   - `attribution-strategy_contribution.json`、`attribution-signal_family.json`、`attribution-entry_route.json`、`attribution-daily.json`；
   - `sweep-status.json`、`sweep-ledger.json`。
3. 通过 qh 容器内 SQLAlchemy **只读**导出完整 DecisionSnapshot（包含 `linked_trade_id=NULL`）：

```bash
ssh qh "docker exec -i q_hunter_app python - --date YYYY-MM-DD --session-id {S}" \
  < .agents/skills/q-hunter-postmarket-review/scripts/export_decision_snapshots.py \
  > docs/harness/postmarket-evidence/raw/YYYYMMDD-session-{S}/decisions.json
```

4. 幂等规则：同 date/session 再执行时先计算 SHA-256；相同则不重复写；不同则保留 `revision-N` 并在报告列出变化原因，禁止静默覆盖历史证据。
5. 从全部原始证据完整重建累计索引并读回；禁止仅凭哈希或追加调用成功声称计数正确：

```bash
python .agents/skills/q-hunter-postmarket-review/scripts/rebuild_postmarket_index.py \
  --evidence-root docs/harness/postmarket-evidence/raw \
  --fee-recovery-json docs/harness/postmarket-evidence/raw/20260916-session-5/fee-recovery-with-terminal-export-audit.json \
  --output docs/harness/postmarket-evidence/index.json
```

5.5 **补执行（往日）时必须冻结 manifest**：`entry_funnel.latest` / `signal_ensemble.*` / `entry_dispatch` 等均为「最近一次运行」口径，次日盘中 tick 会将其滚动覆盖。若在次日或之后补做往日验证，必须在采集完 `session.json` 后**立即**基于本地快照运行检查脚本，或让脚本优先读取本地 `session.json`；不得让脚本从实时 API 重读 manifest。否则 `latest.trade_date != --date`，A9 等依赖 `latest` 的检查会落入「缺少目标交易日 funnel」WARN，产生与当日真实状态不符的假象（09-15 补做于 09-16 的实测反例：实时 `latest` 已滚动为 2026-09-16，本地快照复跑则 A9 为 PASS）。此判定逻辑本身正确（防止用滚动后的 `latest` 冒充目标日），**不得因此修改脚本**，只修正采集时点。

6. 运行检查脚本；必须传入完整决策文件和重建后的索引：

```bash
python .agents/skills/q-hunter-postmarket-review/scripts/postmarket_check.py \
  --date YYYY-MM-DD --base-url "$BASE" --session-id {S} \
  --decisions-json docs/harness/postmarket-evidence/raw/YYYYMMDD-session-{S}/decisions.json \
  --index-json docs/harness/postmarket-evidence/index.json
```

若完整决策导出失败，P0 已成交路径仍可检查，但 A2、A9、A10、tail 样本和当日累计一律标记 `INCOMPLETE_SOURCE`，不得给出无静默失败结论；索引未重建或一致性失败时，A11 与同质样本裁决不得 PASS。

## Phase 1 — P0 活体验证

### A1 · score 审计

- 当日新决策中三 ABR 的 `score_method_classes` 必须为 `rule_based`；unknown=0、audit_ok=true。
- `input_manifest.score_audit.unknown_triggered=0` 同时支持点号键与嵌套键读法。

### A2 · OPEN/ADD 全量收口

- 遍历完整 `decisions.json` 中所有 `final_action=open/add`，不是仅遍历 trades。
- 每笔必须满足：`linked_trade_id` 存在，或 `detail.dispatch.outcome` 属于合法收口枚举。
- 当日 outcome 分布写入证据；`pending_after_finalize=0`。
- manifest 最近一次运行守恒：`actionable = ordered + submission_unknown + Σ blocked.values()`。

### A3/A4 · 槽位与计数守恒

- `entry_slot.query_ok=true` 时：`occupied ≤ max_positions`，且 `occupied = |positions ∪ open_or_uncertain_buy_symbols|`。
- `signal_ensemble.raw_triggered = independent_triggered + mutex_suppressed`，读取 `signal_ensemble.*` 点号键。
- broker 查询失败必须 `query_ok=false`、occupied=null；健康空集合不得覆盖失败状态。

### A5 · mutex 独立族

- 多 ABR 同时触发时必须 raw>independent、suppressed 非空，families 中 `abr_tick` 恰好出现一次。
- OPEN/ADD 分别按快照中的 `min_triggered_hunts_for_open` / `min_triggered_hunts_for_add` 判定；当前默认 OPEN=2、ADD=1，缺字段才回退该默认值。

### A6 · 交易日 time stop

- 仅检查真实 `intraday_time_stop` 卖单：必须有 `holding_trading_days`、`calendar_source`。
- 日历健康状态接受 `ok` 或 `available`，同时要求 coverage=true、skipped=false。
- 日历不可用时必须 skipped=true 且 time-stop 卖单=0，证明 fail-closed；否则 FAIL。

### A7 · 风险执行状态

- 读取 `input_manifest.risk_state`，核对账户来源、baseline/current equity、预算、触发状态和声明的执行接线。
- `risk_budget_enforcement=not_verified` 是 WARN：配置非空不证明执行器读取。
- 预算触发只报告暂停路径与持仓保护缺口，不自动暂停、平仓或改变配置。

### A8 · 费用与真实净收益

- 按真实成交增量检查 `execution_fees.status`：`actual`、`estimated`、`confirmed_zero`、`missing`、`not_applicable` 必须可区分。
- 只有明确 `realized_fee_coverage=full_lifecycle` 且实际费用完整的 CLOSED lot 才能使用 net PnL；单边卖出佣金或估算费用不构成净收益证据。例外仅限通过 `--fee-recovery-json` 显式传入且逐笔核验过的历史恢复层；不得从 gross 或账户汇总反推费用。
- 2026-09-16 历史恢复层固定补齐 58 个有 score 的 CLOSED lot，后续每日必须验证其 SHA-256、58/58 完整和 overlay 冲突数为 0；新成交必须来自生产 `full_lifecycle`，不得继续追加人工估算。
- 缺费用阻断真实净收益调参裁决，但不阻断费用无关的结构验证和取证。

### A9 · 全局 entry funnel

- 读取目标日持久化 `input_manifest.entry_funnel.latest`，并用完整 DecisionSnapshot 独立重算 `OPEN/ADD × outcome`、决策次数与去重机会数。
- 不以重复 ADD/cooldown 的决策次数代替独立开仓机会；异常比例只 WARN，阈值须另行批准。

### A10 · 行为配置代际

- session 与每条 actionable 决策必须读回 `config_generation`（SHA-256、原值配置、行为版本、生效时间）。
- generation 缺失为数据 FAIL；同日多代际或跨代持仓不得混入同质样本，只按 generation 分层并保留旧代未平仓 lot。

### A11 · 索引一致性

- 只接受 `rebuild_postmarket_index.py` 重建的 schema v3 索引：lot 明细数、eligible CLOSED、按日分桶、final_score 四分位、历史费用恢复层及原始文件哈希必须读回一致。
- 不一致是数据 FAIL，阻断样本成熟度/调参裁决；保留原始证据并修正派生索引，不覆盖历史原始文件。

### E1 · 经济结果

- 单独报告 baseline/current equity、已实现/浮动结果、提现口径、费用状态和 generation；未配置经济阈值时输出 `NOT_EVALUABLE`，不得用结构 PASS 掩盖。
- `FAIL`/`WARN` 都不是自动停盘、平仓、改参数或部署授权。

结构 FAIL 阻断调参放行，但**不得停止 Phase 2 的只读取证与故障归档**；风险、数据、经济和成熟度状态分别输出。

## Phase 2 — 每日累计证据

### 2.1 原始决策表

每个 DecisionSnapshot 至少保留：

- decision id、session、symbol、decision_time、final_action、final_score、linked_trade_id；
- primary trigger、raw trigger codes、independent families、weighted contributions；
- dispatch outcome/reason、occupied/max positions、open buy symbols、price、quantity；
- score method audit、entry thesis、effective horizon 与 holding day unit。

### 2.2 逐笔 round-trip 闭环

- 按现有归因同口径 FIFO buy lots 将 entry 决策与 sell trade 匹配；不得按“同 symbol 最近一笔”猜测。
- 保存 entry score、entry route/family、买卖时间、交易日持有期、gross PnL、commission、**net PnL**。
- 未平仓样本状态为 `OPEN`，以后每日重算并成熟为 `CLOSED`；历史原始记录不改写，仅更新累计索引。
- 分数-收益分析只使用 CLOSED round-trip 和扣费净收益。

### 2.3 tail 阻断机会样本

对 primary=`tail_execution_continuation` 的所有 actionable 决策保存：

- outcome 及 blocked reason（capacity/cash/window/cooldown/open_order/price_invalid 等）；
- 决策时 occupied/max、available cash、参考价格/数量、effective_horizon_days；
- 到 horizon 成熟后，用同一交易日日历补充后续价格结果。

若缺少可验证的决策时参考价或 horizon 价格，只标 `COUNTERFACTUAL_UNAVAILABLE`，不得估算。后续收益仅是 opportunity proxy，不等同真实可成交 PnL。

### 2.4 累计索引与每日成熟度

`index.json` 至少维护：交易日数、完整数据日数、OPEN/CLOSED round-trip 数、费用完整 CLOSED 数、生产费用与历史恢复层来源计数、各分数桶数量、tail actionable/blocked/matured 数、各 blocked reason 分布、持有期分布、原始证据哈希和最近更新时间。

每次执行后必须从原始文件重新计算索引关键计数，并读回验证；禁止仅根据追加调用成功判断数据已持久化。观察基线不得重置：09-16 已核验的 58 个 lot 持续保留，之后只累计生产 `full_lifecycle` 新样本。09-03~09-11 的 46 笔发生在 generation 元数据上线前，但部署记录已确认属于 09-01 上线后的同一 P0 业务口径，计入 CLOSED≥80，同时单列 `generation_unknown` 保留证据等级；不得把基线重置为 12。09-14 后已有 generation 的样本必须按 generation 分层，真实 `cross` 不得混算。每日报告同时列出 `fee_complete_scored CLOSED / 80`、same/unknown/cross 分布和四分位最小桶；达到 80 但存在 cross 或每桶不足时必须明确指出具体剩余阻断，不得误报满足提前门槛。

## Phase 3 — §8 六问与样本门槛

### 问 1/5 · impact 参数效果

- 每日记录 impact 的 entry_route、strategy_contribution、signal_family、槽位/资金占比和净收益。
- **初步观察**：完整数据 ≥5 个交易日，仅报告趋势。
- **分级提前裁决（优先）**：完整数据 ≥10 个交易日、CLOSED round-trip ≥80、final_score 四分位每桶 ≥20，且候选参数完成时间顺序离线重放；前后半窗口结论方向一致、无单笔极值主导时，可提前进入 Phase 4，不再强制等待 20 个交易日。
- **标准裁决（提前门槛不满足时自动回退）**：完整数据 ≥20 个交易日、CLOSED round-trip ≥100，且候选参数完成时间顺序离线重放。
- 重放必须同时执行 mutex、min independent families、槽位/现金、T+1、time-stop、费用与失败收口；否则裁决只能是 `OBSERVATIONAL_ONLY`。提前门槛任一条件不满足或证据冲突时不得提前调参；**若按 Plan §8.2 完成一次有边界的终审并结案，不以标准数量门槛到来自动重试本轮候选值**。
- tail 阈值主轨重放通过 qh 容器内只读执行，结果保存并读回：

```bash
ssh qh "docker exec -i q_hunter_app python - --session-id {S} \
  --start-date YYYY-MM-DD --end-date YYYY-MM-DD \
  --tail-thresholds 0.33,0.30,0.25,0.20" \
  < .agents/skills/q-hunter-postmarket-review/scripts/postmarket_tail_replay.py \
  > docs/harness/postmarket-evidence/replay/tail-threshold-replay-YYYYMMDD.json
```

  当前参数基线初始持仓必须与窗口前一日 `paper_daily_snapshots` 精确一致；证据必须保留 `tail_actionable_audit` 与 `hypothetical_order_events` 的逐决策收口和订单生命周期。基线期末现金/权益差异必须分解到成交现金流、broker 费用及 Sweep；仍无法逐单核验，或反事实仅有静态触发数而无完整成交/资源链时，输出必须保持 `OBSERVATIONAL_ONLY`。自 09-23 起，脚本可用 `--actual-fees-base64` 注入已核验的 `{trade_id: actual_total_fee}` JSON；`actual_fee_ledger.baseline_missing_trade_ids` 非空时不可把剩余费用按零处理或据此调参。09-16 四笔终端截图仅显示分位实费，必须与原始成交归档唯一匹配、记录截图哈希，且两端现金/权益误差均低于 0.01 元，才可宣称基线**分位精度**对账通过；不能声称六位小数的 broker 费用已恢复。历史核验记录在 Plan §8.2；`_fee` 对反事实仅为由真实样本验证过的**估算**，不代替成交真实费用。

### 问 2/4 · tail 预留槽位/现金

- 初步复核：累计 ≥5 个交易日。
- **非收敛裁决（triggered 恒为 0 时优先适用）**：自 P0 上线连续 ≥10 个完整交易日 tail 策略 `triggered=0`，且 `primary=tail` 的 `actionable=0` → 直接裁决 `KEEP_CURRENT`（不为 tail 预留槽位/现金），问 2/4 关闭为「已裁决（条件性）」。依据须留痕：连续 0 触发流水 + 阈值反事实表 + 度量口径说明（`tail_volume_ratio` 分母为到 14:50 累计量，PRD 要求 14:50~14:55 挂单故结构性排除最后 10 分钟量能，触发被系统性压低；属结构性错配而非数据缺失）。此路径仅治理本 skill 门槛/裁决口径，不改 `tail_vol_threshold`、session、持仓、Sweep 或交易链路。
- **有触发样本时的必要性裁决**：完整数据 ≥10 个交易日、tail actionable ≥20、capacity/cash blocked 且 horizon 已成熟样本 ≥10。比较 blocked opportunity proxy 与被预留槽位挤出的实际持仓净收益；只看 blocked 次数不能支持预留。
- **重开条件**：问 2/4 关闭后，若后续任一交易日出现 tail `actionable>0`；或阈值离线重放支持下调、经另行确认实际下调后 tail 开始真实触发，则自动重开，改走上一条「有触发样本时的必要性裁决」用真实 blocked 样本评估。`tail_vol_threshold ∈ {0.30, 0.25, 0.20}` 仅作为问 1/5 的离线重放候选维度，回答 tail 是否有 alpha/是否值得降阈值，不替代也不阻塞问 2/4 关闭。

### 问 3 · 分数-净收益单调性

- 使用 CLOSED round-trip，按 final_score 四分位分桶；分级提前裁决需每桶 ≥20 笔、总样本 ≥80、覆盖 ≥10 个完整交易日；标准裁决需总样本 ≥100、覆盖 ≥20 个完整交易日。
- 同时输出各桶 n/均值/中位数/胜率、Spearman 相关方向，并将窗口拆成前后两半复核方向一致性。
- 提前门槛下任一桶样本不足、前后窗口方向相反、收益由单笔极值主导或离线重放不完整，均不得提前调参；一般情况继续积累至标准门槛，**已按 Plan §8.2 完成有界终审且收益冲突的本轮则直接结案 `KEEP_CURRENT`，不重复每日重试**；标准门槛下仍冲突也不得强行调参。

### 问 6 · 持有期结构

- 对比 08-03~09-01 与 09-02 后；后窗口至少 ≥10 个完整交易日且 CLOSED ≥50。
- 输出交易日持有期分布、换手率、扣费净收益；跳过并标注 08-11~08-13 历史估值异常窗口。

不足时明确给出：当前值、门槛、缺口、按最近成交速度预计还需 N 个交易日；不得只写“继续观察”。

## Phase 4 — 数据齐全后的动作

每日结构守卫和取证继续执行，不需要用户重复下达；**调参任务本身不得无限期等待**。09-23 首次数量达标后按 Plan §8.2 完成一次有边界的费用/现金终审：旧 189/193 笔实费加 09-16 四笔终端截图分位实费（与成交归档唯一匹配）达 193/193，基线两端资产在分位精度内对账；但分数净收益冲突、0.20 假设的真实订单挤占和未平仓敞口仍在。**本轮证据判断 `NOT_READY_OR_CONFLICTING`、执行 `KEEP_CURRENT`，调参尝试结案**，不每日重复相同的候选试验。未来只在出现新的完整同代真实收益窗口、经过验收的重放及足以改变经济结论的证据时重开；达到 20 日/100 笔本身不是自动调参信号。其他样本首次达到分级提前门槛或标准门槛时，执行以下固定顺序：

1. **冻结证据窗口**：记录起止日期、session、原始文件 SHA-256、样本数和排除项。
2. **产出端到端分析报告**：故障/机会链、逐笔闭环、分桶、离线重放、资源约束和副作用。
3. **给出唯一裁决选项之一**：
   - `KEEP_CURRENT`：当前参数保持；
   - `ROBUSTNESS_ONLY`：只增强健壮性，不改业务参数；
   - `PROPOSE_TUNING`：有足够证据支持具体候选值；
   - `NOT_READY_OR_CONFLICTING`：样本不足或证据冲突。
4. 若为 `PROPOSE_TUNING`，先更新 `paper-trading-order-behavior-correction-plan-20260831.md`：写明现值/候选值、证据、预期影响、语义不变项、风险、回滚值和上线后观察门槛。
5. 向用户展示裁决与副作用，取得明确确认前不得修改代码/配置、部署或迁移。
6. 获批后一次只改变一个变量；部署仍需显式确认。上线后继续每日执行本 Skill，并以真实持久状态和真实成交响应验收；达到回滚条件立即上报，不自动回滚。

## Phase 5 — 报告与记录

1. 每日报告：`docs/harness/postmarket-verification-YYYYMMDD.md`，结论先行 + P0 证据表 + 数据成熟度表 + 六问缺口。
2. 每日追加计划文档 §10 一行；无新结论时只写运行摘要，不重复扩写正文。
3. 追加 `.workbuddy/memory/YYYY-MM-DD.md` 工作日志。
4. 样本达标或裁决变化时，另写 `docs/harness/postmarket-optimization-analysis-YYYYMMDD.md`，并先更新 Plan 再进入任何实现动作。

## 参考资源

- `references/api-cheatsheet.md` — API、字段语义及完整 DecisionSnapshot 只读导出说明。
- `scripts/export_decision_snapshots.py` — 在 q_hunter_app 容器内运行的只读全决策导出器。
- `scripts/postmarket_check.py` — P0 检查脚本；A2 完整 PASS 必须传 `--decisions-json`。
- `docs/harness/paper-trading-order-behavior-correction-plan-20260831.md` — 验收矩阵、失败阻断、回滚与 §8 分析口径。