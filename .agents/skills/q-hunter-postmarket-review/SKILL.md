---
name: q-hunter-postmarket-review
description: q-hunter 模拟盘盘后验证与专项参数复评。当用户说“盘后验证”“执行盘后验证”“P0 验证”“验证今天运行情况”“调参分析”“§8 六问”时使用。默认只做结构守卫、完整取证、FIFO 实费收益索引及新增异常摘要；专项复评只在方法修复、实质新证据或预先登记的独立窗口触发，不每日扫描参数或重放六问，不自动调参、部署或迁移。
agent_created: true
---

# q-hunter 模拟盘盘后验证与调参推进

## 背景与目标

q-hunter 模拟盘于 2026-09-01 部署 P0 结构修正（计划：`docs/harness/paper-trading-order-behavior-correction-plan-20260831.md`，镜像 `q-hunter:20260901-163017-14b3645`，提交 `a7e54ee`）。本 Skill 在每个交易日收盘后（15:00 后，建议 15:30+）执行：

1. **Phase 1 — 结构回归守卫**：验证 score 审计、OPEN/ADD 收口、槽位、mutex、运行计数与交易日 time-stop；
2. **Phase 2 — 每日完整证据与观测状态**：保存所有决策（包括无 trade 的 blocked/hold）、交易、归因、资源快照、Sweep、风险状态、费用状态、entry funnel 与 generation；
3. **专项 Phase 3 — 分层评估与必要的 §8 复评**：仅在下述条件触发时执行，不属于每日必跑项；分别检查主策略原始分数和组合分数、扣费收益率与完整反事实路径。
4. **Phase 4/5 — 报告与裁决**：日常只报告健康状态、新增证据和异常；专项才提出参数裁决。`KEEP_CURRENT` 不代表现有阈值最优，数量达标不自动触发调参。

### 双模式执行入口

- **“执行盘后验证”默认日常模式**：Phase 0 → 1 → 2 → 日常报告。没有新增异常或专项触发事件，不重跑分数重抽样、参数网格或六问，不反复要求再等 N 天。
- **专项模式**：方法/实现修复验收后在原冻结窗口复评一次；出现实质新证据（包括真实 tail actionable 条件性重开）；或达到事先写入 Plan 的独立窗口终点。用户明确要求调参分析时，先说明本次信息增量与范围；不以 80/100 笔或 10/20 日自动重开。未登记独立窗口时不得临时挑选盈利区间。
- 两模式沿用当前调用方式，不新增调度器、自动调参、自动停盘或自动回滚。

## 硬约束

- **远端只读**：不修改 session、持仓、参数、归因、Sweep；不调用 rebuild/backfill/settle/reconcile 等写接口。允许在本地仓库写验证证据和报告。
- **全决策源强制**：`/trades` 只能看到 linked trade，不能证明无 trade 的 blocked/静默失败决策。A2 和 tail 分析必须读取 `decision_snapshots` 全量；缺失时只能 WARN/NOT_READY，不得裁决 PASS。
- **P0 静默失败立即阻断**：任一 `final_action ∈ {open, add}` 决策既无同 session/symbol 的真实买单链接，又无合法 `dispatch.outcome`，立即停止调参分析并按计划 §5.3 上报；卖单/不存在/错标的链接另报 FAIL，即使 outcome 合法也不能忽略。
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
   - `daily-freeze.json`（按日冻结：当日 trades 切片 + 当日 decisions 聚合 + manifest 切片，见 5.6）；
   - `attribution-strategy_contribution.json`、`attribution-signal_family.json`、`attribution-entry_route.json`、`attribution-daily.json`；
   - `sweep-status.json`、`sweep-ledger.json`。
3. 通过 qh 容器内 SQLAlchemy **只读**导出完整 DecisionSnapshot（包含 `linked_trade_id=NULL`）。该文件展开 `hunt_signals`/`avoid_hits` 后可达数百 MB（10-12 约 240 MB）；裸管道 300 s 曾留下约 111 MB 的**截断 JSON**。固定在 **qh 端先 gzip 再经 SSH 传输**（在本机 gzip 不会减少网络传输量），执行工具超时设为 **2,400,000 ms（40 分钟）**。远端启用 pipefail，全部校验后才落盘：

```bash
# 使用 bash 执行；DAY/SID 根据目标日和已发现会话填写，DEST 已存在时按第 4 步选 revision-N。
DAY=YYYY-MM-DD; SID={S}
DEST=docs/harness/postmarket-evidence/raw/YYYYMMDD-session-{S}/decisions.json
TMP=$(mktemp -d)
if ssh qh "bash -o pipefail -c 'docker exec -i q_hunter_app python - --date $DAY --session-id $SID | gzip -1'" \
  < .agents/skills/q-hunter-postmarket-review/scripts/export_decision_snapshots.py \
  > "$TMP/decisions.json.gz" 2> "$TMP/decisions.err" \
  && gzip -t "$TMP/decisions.json.gz" \
  && gzip -dc "$TMP/decisions.json.gz" > "$TMP/decisions.json" \
  && python3 - "$TMP/decisions.json" "$DAY" "$SID" <<'PY'
import json, sys
with open(sys.argv[1]) as f:
    d = json.load(f)
assert d['date'] == sys.argv[2] and d['session_id'] == int(sys.argv[3])
assert d['total'] == len(d['items'])
print(d['date'], d['total'], len(d['items']))
PY
then
  # 不覆盖已有冻结证据；先校验 JSON，再发布最终文件。
  test ! -e "$DEST" && mv "$TMP/decisions.json" "$DEST"
else
  echo "导出失败，保留 $TMP 中的错误与截断文件供排查；不得用于验证" >&2
  exit 1
fi
```

   判定规则：SSH/远端 Python/gzip 任一失败、错误文件出现 `Exited due to signal`、gzip 校验失败、JSON 不可解析、date/session 不符或 `total != len(items)` 一律视为**导出失败**，不得发布最终文件或继续 A2/A9/A10/tail 分析。错误文件留在独立临时目录，避免并行任务混用；排查后可重跑。`entry_funnel.latest` 是最近一次运行口径，仅在覆盖同一目标窗口时与导出条数核对，不把相近量级当完整性证明。

4. 幂等规则：同 date/session 再执行时先计算 SHA-256；相同则不重复写；不同则保留 `revision-N` 并在报告列出变化原因，禁止静默覆盖历史证据。
5. 从全部原始证据完整重建累计索引并读回；禁止仅凭哈希或追加调用成功声称计数正确：

```bash
python .agents/skills/q-hunter-postmarket-review/scripts/rebuild_postmarket_index.py \
  --evidence-root docs/harness/postmarket-evidence/raw \
  --fee-recovery-json docs/harness/postmarket-evidence/raw/20260916-session-5/fee-recovery-with-terminal-export-audit.json \
  --fee-recovery-baseline-index docs/harness/postmarket-evidence/index.json \
  --output docs/harness/postmarket-evidence/index.json
```

索引进程非零退出时不得继续用旧索引宣称本次重建通过。`--fee-recovery-baseline-index` 用于读取重建前已验收的哈希登记：当前工作区原终端 CSV 不在场时，仅可沿用整文件哈希相同的恢复层，输出 `previously_verified_overlay` 和缺失源路径；不等于本轮重验原件。恢复层变动、现存源哈希不符或未登记仍硬失败；首建且原件齐全时可不传该参数。

5.5 **补执行（往日）时必须冻结 manifest**：`entry_funnel.latest` / `signal_ensemble.*` / `entry_dispatch` 等均为「最近一次运行」口径，次日盘中 tick 会将其滚动覆盖。若在次日或之后补做往日验证，必须在采集完 `session.json` 后**立即**基于本地快照运行检查脚本，或让脚本优先读取本地 `session.json`；不得让脚本从实时 API 重读 manifest。否则 `latest.trade_date != --date`，A9 等依赖 `latest` 的检查会落入「缺少目标交易日 funnel」WARN，产生与当日真实状态不符的假象（09-15 补做于 09-16 的实测反例：实时 `latest` 已滚动为 2026-09-16，本地快照复跑则 A9 为 PASS）。此判定逻辑本身正确（防止用滚动后的 `latest` 冒充目标日），**不得因此修改脚本**，只修正采集时点。

5.6 **按日期冻结证据（2026-10-20 裁决，R6）**：`trades.json` 是会话级累计快照、`session.json` 的 `input_manifest` 是最近一次运行口径，两者均不按日冻结（历史反例：10-08/10-09/10-16 三目录 trades.json sha 相同）。因此每日采集时**必须**追加导出按日冻结文件：

```bash
# DAY/SID 同上；与 Phase 0 其余采集同批执行
ssh qh "docker exec -i q_hunter_app python - --date $DAY --session-id $SID" \
  < .agents/skills/q-hunter-postmarket-review/scripts/export_daily_freeze.py \
  > docs/harness/postmarket-evidence/raw/YYYYMMDD-session-{S}/daily-freeze.json
```

- 导出内容：当日 trades 切片（`created_at` 落在目标日 CST 窗口）、当日 decisions 按动作聚合、当前 manifest 关键键切片（显式标注 `read_at`，不冒充当日时点）。
- 索引重建时区分「文件存在」与「按日冻结」：`trades-daily.total` 可直接与当日 `decisions_daily` 交叉核对，不再依赖累计文件重复计数；按日分层归因一律读 `daily-freeze.json`，累计归因才读 `trades.json`。
- 幂等规则同第 4 步：同 date/session 重复导出先比对 SHA-256，不同则保留 `revision-N`。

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
- 每笔必须满足：链接到同 session/symbol 的真实 **buy**，或 `detail.dispatch.outcome` 属于合法收口枚举；任何错误链接另报 FAIL，不能靠卖单链接掩盖非法 outcome。
- **A2x 防空集（2026-10-20 X1）**：退出侧不得因 `exit/reduce=0` 空集判 PASS——X3 修复后 time-stop/avoid 退出派单写在 hold/block_new_entry 行的 `detail.dispatch.action="exit"`。脚本已反向核对：当日每笔卖单必须能经 `exit 行 linked_trade_id ∪ 任意行 detail.dispatch.trade_id` 追溯，否则 FAIL。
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

- 真实 time-stop 卖单必须有 `holding_trading_days`、`calendar_source`；`entry_buy_trade_id` 必须命中同 session/symbol 的买单，卖单所展示的决策时点必须与该买单的入场快照一致；`exit_trade_id` 存在时必须等于卖单 id。字段齐全但写在无关 ADD 行不算 PASS。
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

- 只接受 `rebuild_postmarket_index.py` 重建的 schema v4 索引：lot 明细数、eligible CLOSED、按日分桶、final_score 四分位、历史费用恢复层及原始文件哈希必须读回一致；各生产 full_lifecycle 卖单的 FIFO 数量、毛利、买卖实费与净额必须守恒。金额容差按口径建模，不取固定值：费用残差 ≤0.01 元；毛利/净额容差 = `0.00005 × 数量 + 0.005`（成本基准快照 `round(avg_cost,4)` 的舍入上界）与 `+0.01`（净额另含费用分摊）。**不得用固定 0.01 元比较全精度 FIFO 重算结果**：数量越大残差越大（2026-10-14 实例：卖单 15498/700 股残差 0.019966 元被判硬失败，而生产侧 89/89 卖单的 `gross=(filled_price-round(avg_cost,4))*qty` 与 `net=gross-fee` 精确自洽）。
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
- 保存组合分数、主策略原始分数、实际参与评分方法、entry route/family、买卖时间、gross PnL、各 lot 买卖实费、**net PnL / net_return**。按各买入成交成本和买单费用分配计算；仅卖费按卖出量分配，禁止整笔卖出净額按 lot 数量分摊。`net_return=lot 净額/实际买入成交额`。
- 未平仓样本状态为 `OPEN`，以后每日重算并成熟为 `CLOSED`；历史原始记录不改写，仅更新累计索引。
- 分数-收益分析以费用完整 CLOSED lot 的扣费收益率为主，净额为辅；必须注明仅覆盖当前策略接受、成交且已平仓的样本，不代表被拒机会和未平仓样本。多个 lot 共享订单/入场日不等于独立样本。

### 2.3 tail 阻断机会样本

对 primary=`tail_execution_continuation` 的所有 actionable 决策保存：

- outcome 及 blocked reason（capacity/cash/window/cooldown/open_order/price_invalid 等）；
- 决策时 occupied/max、available cash、参考价格/数量、effective_horizon_days；
- 到 horizon 成熟后，用同一交易日日历补充后续价格结果。

若缺少可验证的决策时参考价或 horizon 价格，只标 `COUNTERFACTUAL_UNAVAILABLE`，不得估算。后续收益仅是 opportunity proxy，不等同真实可成交 PnL。

### 2.4 累计索引与每日证据覆盖

`index.json` 至少维护：交易日数、完整数据日数、OPEN/CLOSED round-trip 数、费用完整 CLOSED 数、生产费用与历史恢复层来源计数、各分数桶数量、tail actionable/blocked/matured 数、各 blocked reason 分布、持有期分布、原始证据哈希和最近更新时间。

每次执行后必须从原始文件重新计算索引关键计数，并读回验证；禁止仅根据追加调用成功判断数据已持久化。观察基线不得重置：09-16 已核验的 58 个 lot 持续保留，之后只累计生产 `full_lifecycle` 新样本。09-03~09-11 的 46 笔发生在 generation 元数据上线前，但部署记录已确认属于 09-01 上线后的同一 P0 业务口径，保留在累计样本内，同时单列 `generation_unknown` 保留证据等级；不得把基线重置为 12。09-14 后已有 generation 的样本必须按 generation 分层，真实 `cross` 不得混算。每日报告列出新增/累计完整费用样本、same/unknown/cross 分布及策略构成；四分位仅作描述统计，同分不得为了凑每桶数量被解释成不同分数质量。旧 80/100 笔数量门槛不再充当专项触发器或调参许可。

## Phase 3 — 按事件触发的专项复评（非每日必跑）

### 问 1/3/5 · 逐策略分层与参数效果

1. 冻结窗口与 raw 哈希；保留 58 笔已核验恢复层、单列 generation-unknown，真实 cross 不混入同质分析。
2. 对所有有样本的主策略分别计算**原始 score / final_score × 扣费收益率 / 净额**，输出样本数、独立入场日、共享订单数量、分数封顶/同分数量、评分方法和 generation 分层。总体零相关不替代逐策略结论，近零值变号不自动称为经济冲突。
3. 前后窗口按完整入场日拆分，日期聚类重抽样与极值敏感性只作探索性证据，不叫样本外验证；公告等极小样本直接说明不可识别，不因总体 87 笔就宣称所有策略成熟。
4. 显式专项分析命令（本地、不连接生产，不每日运行）：

```bash
python .agents/skills/q-hunter-postmarket-review/scripts/rebuild_postmarket_index.py \
  --evidence-root docs/harness/postmarket-evidence/raw \
  --fee-recovery-json docs/harness/postmarket-evidence/raw/20260916-session-5/fee-recovery-with-terminal-export-audit.json \
  --fee-recovery-baseline-index docs/harness/postmarket-evidence/index.json \
  --output docs/harness/postmarket-evidence/index.json \
  --score-analysis-output docs/harness/postmarket-evidence/replay/score-analysis-YYYYMMDD-v4.json
```

5. 原始主策略分数呈相关关系，只能提出研究方向；不能直接把某分数阈值、权重或实际配置写成已验证候选。impact 的 primary 路由、策略贡献、资源占用是不同口径，必须分开。

### Tail 专项重放与资格判断

- 仅在专项有信息增量时执行；本轮固定 09-03~09-23 原窗口一次复评，不每日重复 0.33/0.30/0.25/0.20。
- 重放脚本在 qh 独立进程、数据库 `REPEATABLE READ, READ ONLY` 事务中运行；单查询 30 秒、锁 1 秒超时，结束 rollback。传入经核验的实际费账本；由 agent 从账本自动生成 base64，禁止让用户手填 JSON/费用。
- 历史命令形态（先自动设置 `ACTUAL_FEES_BASE64`，不是生产环境变量）：

```bash
ssh qh "docker exec -i q_hunter_app python - --session-id {S} \
  --start-date YYYY-MM-DD --end-date YYYY-MM-DD \
  --tail-thresholds 0.33,0.30,0.25,0.20 \
  --actual-fees-base64 '$ACTUAL_FEES_BASE64'" \
  < .agents/skills/q-hunter-postmarket-review/scripts/postmarket_tail_replay.py \
  > docs/harness/postmarket-evidence/replay/tail-threshold-replay-YYYYMMDD.json
```

- SSH 返回码不能单独证明远端 Python 成功：先检查输出非空且可解析为 JSON，`transaction_read_only=on`、场景数及关键校验字段齐全，再读回保存文件；空输出、Traceback 或缺字段立即记失败，不用旧结果代替。
- **基线与反事实分别验收**：初始/期末持仓、193 笔历史实费、现金/权益的分位精度对账通过，不证明新增持仓路径正确。09-16 四笔截图仅支持 0.01 元精度，不声称六位小数实费已恢复。
- 卖单按本场景可售量在提交和成交两处核对；零持仓不得成交/收费；部分覆盖明确估算费，不按原实费比例冒充新实际费。
- 新增持仓按 session 实际运行 tick 检查退出窗口快照和持仓上下文。缺快照、缺价格、无法重建持仓依赖信号时输出 `COUNTERFACTUAL_UNAVAILABLE`；期限退出不能补齐其他退出政策。
- 当前重放沿用历史信号、存在分钟内成交先后不确定性，且未重新生成所有非 tail 决策；输出的权益/净额仅为**诊断值**。必须读取 `counterfactual_validation`，不得忽略不可用状态拿正负结果证明候选有效/无效。
- 挤占订单、未平仓不是天然否决理由；比较应包含被替换交易、实际/估算费用、期末盯市及风险。输入无法恢复只关闭该历史场景的收益判断，不阻塞其他分层分析。

### 问 2/4 · tail 预留槽位/现金

- 保留已有条件性 `KEEP_CURRENT`：09-03~09-16 十个完整日 triggered/actionable 均为 0，不预留。09-17 存在一次触发但独立族不足、合法 HOLD，不得宣称整个十五日连续零触发。
- 日常若出现真实 `primary=tail` actionable>0，自动重开此专项。模拟阈值触发不算真实机会，也不自动授权预留或下调。
- 必要性研究去重到“股票—交易日”，报告实际 blocked+horizon 成熟数量，比较机会 proxy 和预留所挤出的真实净收益；重复 tick/blocked 次数不等于独立样本。无法验证价格或退出时不可估算为真实 PnL。

### 问 6 · 持有期结构

- 使用真实交易日历，不用工作日代理冒充交易日持有期。排除并注明 08-11~08-13 历史估值异常。
- 老窗口缺同口径实际费用时，不能声称净收益改善；只记录该比较不可验证，不每天重复索取或等待，不阻塞当前可恢复的评估。

## Phase 4 — 专项裁决与生效边界

1. **冻结证据**：日期/session/源 SHA、方法版本、费用来源等级、样本构成及排除项；读回持久结果，不只看进程退出码。
2. **先修方法，再评参数**：Plan §8.2.1 覆盖旧终审的研究关闭条件。本轮新发现的方法错误可立即修复、复评，不要求先有新盈利窗口；不恢复每日试参。
3. **分开输出两类状态**：证据为 `EXPLORATORY_ONLY` / `COUNTERFACTUAL_UNAVAILABLE` / `NOT_READY_OR_CONFLICTING` 等；执行为 `KEEP_CURRENT` / `ROBUSTNESS_ONLY` / `PROPOSE_TUNING`。无可批准候选时明确保持，不宣称旧参数合理。
4. 只有形成具体候选后，先更新既有 Plan 的现值/候选值、理由、语义不变项、独立验证窗口、净收益和风险标准、回滚值；不能事后挑窗口或边看收益边改参数。
5. 获批后一次只改一个变量；生产代码、配置、部署及迁移仍需显式确认。自动化只负责取证、检查、统计和建议，不能自动生效参数、平仓或回滚。
6. 历史输入不可恢复时，本轮工具修复可结案；少量固定候选的前瞻影子跟踪及必要的生产采集改动，另提最小方案并获批，不默认建设优化平台。

## Phase 5 — 报告与记录

1. 日常报告：`docs/harness/postmarket-verification-YYYYMMDD.md`。结构/风险、数据完整性、经济结果分开；只列新增证据、异常及专项触发原因，无事件时不重复六问和“预计再等 N 日”。
2. 计划 §10 只追加实际结论或简短运行摘要；不重复扩写正文，不另建重复工作日志。
3. 本轮专项更新既有 `docs/harness/postmarket-optimization-analysis-20260923.md`，保留旧证据并注明被覆盖结论、修正结果与不可验证边界。后续新专项另行冻结窗口，决策变化先更新 Plan 再实现。

## Phase 6 — 持续观察项（有限期，非每日永久项）

本节登记跨日观察项。每项都有**关闭/升级条件**，达到即结案或升级，禁止把已过期项
重复带入每日报告。执行方式：盘后验证时读当日运行态与持久状态，逐项对照条件；
项目完结后在本节标注「已结案 YYYY-MM-DD + 证据」，不再重复检查。

### O1 · R1 路径 3：按运行态回显分解 tick 耗时（部署 2026-10-20 镜像 `20261020-155559-4b8c4fb`）

**已升级，2026-10-23 起不再每日检查（2026-10-22 盘后）。** 运行镜像仍是 `q-hunter:20261020-181538-9d47d8a`（10-20 18:23 CST 启动），10-21 进程级缓存修正 `632f3b7` 未部署。10-22 最后一 tick 回显 `calls=150,hits=0,misses=150,stores=150,cache_size=150`，没有 `scope`/`provider_instances`/`stats_since`。这是旧实例级缓存的失败签名，不能按关闭条件 2 结案。当日 `partial_evaluation=false`、`per_symbol_eval_ms=213.94`，升级条件 3 未触发。P0「缓存未生效 / 修正未部署」保持开放，等用户决定是否在非交易时段部署。证据：`postmarket-verification-20261022.md`。

**背景**：盘中降载熔断的触发项是 `partial_evaluation`（非 overrun：10-20 日志
reason 全为 `deadline_reserved_for_orders`，`deadline_ratio` 仅 0.88~0.92）。生产
`per_symbol_eval_ms=697.57`，容器探针单只合计仅 0.383s，差值 ~0.32s/只 + 每 tick
固定开销归属不明。用户裁决（2026-10-20）：不改 `min_candidate_budget`/`interval`，
以运行态回显定位真实成本后针对性压缩。**10-20 盘后实测修正（X4）**：当日无降载
（`load_shed_applied=false`、`intraday_load_state=closed`），partial 由
`deadline_reserved_for_orders` 预算截断触发（1320→200，`cycle_duration=52.2s`、
`deadline_ratio=0.871`）；预取链路当日正常（`prefetch_calls=1`、`prefetch_symbols=200`、
`prefetch_hits=200`）。

**采集**（首个生效交易日，预期 2026-10-21）：读 session `input_manifest`：
- `minute_bars_cache`（calls/hits/misses/stores/bucket/cache_size/`scope`/
  `provider_instances`）：验证 bucket 缓存**跨实例**生效。硬条件：`provider_instances>1`
  且 `hits>0` 同时成立；只看 hits 不成立。**2026-10-21 已证实旧实现假通过**：
  该验证在单实例复用下做（hits=4），但生产每 tick 新建 provider，现场命中恒 0、
  `cache_size` 恒等于 `calls`。修后稳态：`misses/calls ≈ 1/(每桶 tick 数) ≈ 20%`。
- `intraday_perf`（step1~step9 + loop.snapshot/daily_bars/minute_bars/events/
  evaluate 的 count/seconds/avg_ms）：用 avg_ms × 候选数定位 0.32s/只 差额归属，
  重点看 `loop.evaluate` vs 探针 0.18s/只，及 step3/step4 的固定开销。
- 缓存命中不覆盖进行中 bar：`volume`/`amount` 由
  `_patch_in_progress_bar_volume` 用实时快照回填（实测同一根 5 分钟 bar 内 65 秒
  增 94000 股）；若 `vwap`/`tail_volume_ratio` 出现与快照量级不符的漂移，先查这个函数
  是否被跳过。

**关闭条件**（满足其一）：
1. 首个生效交易日回显齐全且分解完成，瓶颈归属写入方案 §3.8 并给出具体
   压缩候选 → 结案，转入正常专项裁决流程；
2. 回显齐全且当日无 `partial_evaluation`、无 breaker open，且 `per_symbol_eval_ms`
   已降至预算内 → 直接结案（缓存已解决主要矛盾）。

**升级条件**：
1. 首个生效交易日（预期 10-21）回显仍为 null → **升级为 P0 数据缺失**：
   `minute_bars_cache`/`intraday_perf` 未写入 manifest，属部署或写入链路失败，
   立即上报（review 规则第十条：声明已生效的回显必须能在运行态读到）；
2. 回显齐全但 `provider_instances>1` 且 `hits=0` → **P0 缓存未生效**
   （规则第十二条）：缓存生命周期未超过 provider 实例，每 tick 重建；
   10-21 前属此形态，以 `paper_trading_scheduler._execute_one_session_intraday`
   为判断起点查 provider 构造位置；
3. 连续 2 个交易日（10-21、10-22）回显齐全但 `partial_evaluation=true` 持续、
   per-symbol 成本仍 > 可用窗口（49.3s/100 只）→ 结案本项，把两项登记缺陷
   （半开探测预算 200>闭合 100；`_restore_ewma_from_manifest` 在 partial 时
   丢弃自适应依据）连同分解数据打包提交用户裁决预算改法。

**有效期**：至 2026-10-22 盘后；无论关闭或升级，2026-10-23 起不再每日检查。

### O2 · R7 路径：弱信号退出在非降载日的生效面（X3 修复后行为观察）

**已升级为 P0，不再按观察项每日重复（2026-10-22）。** 非降载日出现 177 条 `unevaluated_hunt_codes` 为空、`raw_triggered_hunt_count=0`、得分 0.0 的 exit。其中 165 条打在当日买入、horizon=1、持有 0 日、无 avoid/time-stop 的持仓上，被 `bought_today_t_plus_1`（162）和退出窗口（3）拦住，没有成交。升级条件 1 成立。升级条件 2 不成立：7 条 unevaluated 非空的 exit 是 time-stop 真实下单后从 hold 改写，聚合结论仍是 HOLD。10-21 没有这条占位退出。证据：`postmarket-verification-20261022.md`。

**背景**：历史 27 日 4,881 条 exit/reduce 中「有触发但低分」子分支从未触发；
弱信号退出实际生效面是「无触发占位 0.0」分支（占全部卖出 54.5%）。10-19 修复
（无触发且存在未评估策略时降级 HOLD）后弱信号退出被抑制。**10-20 实测修正**：
当日无降载（`load_shed_applied=false`、`disabled_data_lanes=[]`）但弱信号退出仍为
0——抑制源不是降载而是 `announcement_event` MISSING_DATA（11,949 条）使
`unevaluated_hunt_codes` 恒非空（见 10-20 报告 X4）。R2 修复（`c3ab0e5`，
`event_source_loaded` 语义）已含在 10-20 16:15 部署的镜像中，**10-21 起生效**：
`unevaluated_hunt_codes` 将收窄，若某些 tick 未评估集合变空，「无触发占位
0.0 → EXIT」分支会重新生效——这是本项的核心观察点（X2 交叉影响）。

**采集**：首个生效交易日（10-21）起统计：
- `hunt_missing_data` 中 `announcement_event` 计数（应从 ~11,949/日 显著下降）；
- `unevaluated_hunt_codes` 非空的 tick 占比（应收窄）；
- 当日新 exit/reduce 决策（若出现）：分支构成（`unevaluated` 非空→应 HOLD；
  为空且 `raw_triggered_hunt_count=0`→无触发弱信号重新生效；`>0`→有触发低分）。

**关闭条件**（满足其一）：
1. 出现「当日新 exit 决策且 unevaluated 为空且无降载」：确认无触发弱信号分支
   在 R2 生效后重新正常工作，且未重新引入 10-19 型误卖（对照 entry 决策的
   horizon 与持有天数）→ 结案，结论写入 postmarket-verification-YYYYMMDD.md；
2. 累计 5 个交易日（至 2026-10-27）仍无任何新 exit/reduce → 结案并报告
   抑制源（区分 MISSING_DATA 残留 / 无持仓到期），不是无期限观察。

**升级条件**：
1. 非降载日且 `unevaluated_hunt_codes` 为空时出现 exit，但对应标的入场
   horizon 未到且无 avoid/time-stop 触发 → **升级为 P0**：R2 与 X3 交叉后
   重新引入 10-19 型「占位 0.0 → 误卖」，立即上报；
2. 非降载日出现 exit 决策但 `detail.unevaluated_hunt_codes` 非空（按 X3 修复
   语义应降级 HOLD 却未降）→ **升级为 P0**：X3 修复回归。

**有效期**：至 2026-10-27 盘后；未升级则届时结案。

### O3 · 延迟退出重试成交链路（10-19 `no_sellable_qty` 遗留）

**背景**：10-19 有 175 条 exit 决策 `dispatch.outcome=no_sellable_qty`（收盘前
broker 无可售量）。10-20 开盘后 10 笔卖单重试成交（9 time_stop+1 exit_signal），
即重试链路工作。10-20 盘后验证确认：A6 逐笔命中 10-19 买单 15554–15562，
`holding_trading_days=1`、`horizon=1`，全部合法到期退出，遗留已清空。

**采集**：读当日卖单的 `trigger_strategy_code` 与对应前日决策
`extra.dispatch.outcome`，确认是否仍属延迟重试。

**关闭条件**（满足其一）：
1. ~~当日新卖单不再有可归因到 10-19 遗留决策的延迟重试 → 链路已清空，结案~~
   **已满足（10-20 盘后验收：10 笔全部成交且 A6 PASS，遗留清空）**；
2. 若后续再出现延迟重试堆积 → 新开独立观察项，不在本项下延续。

**升级条件**：延迟重试再次出现 `no_sellable_qty`（非首日搁置而是重试失败）
→ 检查 bridge 持仓同步，报告差异。

**有效期**：**已于 2026-10-20 结案**（10-20 盘后验证 A6 PASS + 10 笔全部
filled）；后续执行跳过本项。升级条件保留为通用规则：同类延迟重试再发生
时按新观察项登记。

### O4 · X1 退出派单可追溯性（R9，2026-10-20 新增；同晚裁决落地路径 b，已部署待首个交易日验收）

**已结案 2026-10-22。** 部署后首个含真实卖单的交易日是 10-21（当日未冻结，10-22 盘后补导出）：8/8 卖单对应 exit 行，`linked_trade_id` 等于卖单，`original_final_action` 为 hold（time-stop）或 block_new_entry（avoid）。10-22 再确认 7/7。两日 A2x 均为无可追溯派单的卖单=0。blocked 弱信号退出没有链接，不是路径 b 误改写。后续执行跳过本项。

**背景**：X3 修复首个生效日（10-20）起，time-stop 与 avoid 触发的卖出派单被
`close_exit_dispatch`（按方案 §8.4 只链接 `final_action∈{exit,reduce}` 的行）合并进
hold/block_new_entry 行，当日 10 笔卖单对应 0 条 exit/reduce 行，A2x 曾空集 PASS。
**裁决已落地（2026-10-20 晚，路径 b，commit 9d47d8a）**：`close_exit_dispatch` 在真实下单
（ordered/submission_unknown）落在非 exit/reduce 行时改写该行 final_action 为
action 并写 linked_trade_id，dispatch 记录 `original_final_action`；blocked outcome
不改写。本地验证：四场景 FakeService 断言全过、全量 pytest 685 passed；
检查侧 A2x 防空集反向追溯同步落地（10-20/10-19 回放均 PASS）。
**部署验证（2026-10-20 19:15，镜像 `q-hunter:20261020-181538-9d47d8a`）**：
`/health` ok；镜像内 `close_exit_dispatch` 含 promote/original 逻辑、
`merge_decision_snapshot_extra` 含覆写分支（源码回读确认）；
四场景验证脚本在容器内真实运行全部断言通过；启动日志无错误。
注意：路径改写验证脚本时曾踩坑——`docker cp /dev/stdin` 生成指向
`/proc/self/fd/0` 的悬空软链（0 字节，秒退 EXIT=0 假通过）；向容器传脚本
必须经宿主 base64 文件 + `docker cp` + 容器内解码，且先用 `wc -c` 校验字节数。

**采集**：部署后首个交易日（10-21）：
- 当日真实卖单对应行：`final_action∈{exit,reduce}`、`linked_trade_id`=卖单 id、
  `dispatch.original_final_action` 非空（改写路径）或行本就是新建 exit 行；
- blocked outcome（no_sellable_qty 等）仍保持 HOLD+dispatch、无链接；
- A2x 常规通过（exit/reduce 行非零，不再依赖防空集追溯分支）。

**关闭条件**：部署后首个含真实卖单的交易日，上述三项全部属实 → 结案，
新契约验收完成。

**升级条件**：
1. 部署后真实下单仍未改写 final_action 或未链接 → 部署未生效或逻辑回归，
   **P0**；
2. A2x 报「无可追溯派单的卖单>0」→ **P0 静默卖出**；
3. blocked outcome 被误改写为 exit（不该下单的场景出现链接）→ 语义回归，
   立即回滚并上报。

**有效期**：至部署后首个含真实卖单交易日（10-21）验收完成为止；最晚 2026-11-03
盘后仍未出现真实卖单则在本项标注「样本未出现」并结案。

### 执行纪律

- 每日盘后按上述顺序逐项检查；项目结案后在 SKILL 本节标注结案日期与证据，
  后续执行时跳过已结案项。
- 新增观察项必须同时登记背景、采集方式、关闭/升级条件与有效期，禁止无期限项。
- 各项结论引用运行态回显（manifest/日志/DB 持久状态），不引用代码推断。

## 参考资源

- `references/api-cheatsheet.md` — API、字段语义及完整 DecisionSnapshot 只读导出说明。
- `scripts/export_decision_snapshots.py` — 在 q_hunter_app 容器内运行的只读全决策导出器。
- `scripts/export_daily_freeze.py` — 在容器内运行的按日冻结证据导出器（5.6 节）。
- `scripts/postmarket_check.py` — P0 检查脚本；A2 完整 PASS 必须传 `--decisions-json`；A2x 含防空集反向追溯（X1）。
- `docs/harness/paper-trading-order-behavior-correction-plan-20260831.md` — 验收矩阵、失败阻断、回滚与 §8 分析口径。