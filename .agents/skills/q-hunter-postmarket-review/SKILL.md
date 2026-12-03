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

- 模拟盘组：group 4，会话 5。信号门槛 `open_threshold=0.52`；2026-11-20 00:50 起代际 `gen-0006-021632b8232f9d57`：同时最多 5 只（按证券去重，含持仓和在途/不确定买单）、无全天单票上限、买入冷却 0、不额外留现金，09:35 到 10:00 前每票累计新增买入最多用首批可交易现金的 1/5。`gen-0006` 之前是 10 只/10%/冷却 1，两代结果不可直接合并比较。R18 于 11-30 上线；gen-0007 → gen-0008 是实现变化，实核业务参数未变。收益按实现与组快照分层，不能把换代写成调参。当前值以 manifest 的 `config_generation` 和 `action_policy_snapshot` 回显为准。
- ABR mutex：`impact_sweep_recovery` / `liquidity_crash_recovery` / `intraday_execution_follow`，`mutex_group=abr_tick`。
- 每日原始证据目录：`docs/harness/postmarket-evidence/raw/YYYYMMDD-session-{S}/`。
- 累计索引：`docs/harness/postmarket-evidence/index.json`；只保存派生统计、成熟度、原始文件 SHA-256 与分析窗口，不替代原始证据。

## Phase 0 — 前置发现与完整证据导出

1. 当日采集须在收盘后确认服务健康、动态发现 active session。**往日复核先找目标日/会话的本地目录**：已有原件只读回放；不要重新发现今天的会话或读实时 manifest、Sweep、归因来补昨天。仅补导数据库中确有日期的事实，并保留实际读取时间。
2. 创建当日原始目录，保存以下 API 原始响应：
   - `session.json`、`trades.json`、`positions.json`；
   - `daily-freeze.json`（按日冻结：当日 trades 切片 + 当日 decisions 聚合 + manifest 切片，见第 5 步）；
   - `attribution-strategy_contribution.json`、`attribution-signal_family.json`、`attribution-entry_route.json`、`attribution-daily.json`；
   - `sweep-status.json`、`sweep-ledger.json`。
3. 通过 qh 容器内 SQLAlchemy **只读**导出完整 DecisionSnapshot（包含 `linked_trade_id=NULL`）。该文件展开 `hunt_signals`/`avoid_hits` 后可达数百 MB（10-12 约 240 MB）；裸管道 300 s 曾留下约 111 MB 的**截断 JSON**。固定在 **qh 端先 gzip 再经 SSH 传输**（在本机 gzip 不会减少网络传输量），执行工具超时设为 **2,400,000 ms（40 分钟）**。远端启用 pipefail，全部校验后才落盘：

```bash
# 仅读取第 2 步已采集的 session.json；往日可预设 DAY，多会话可预设 SID。没有唯一目标就停止。
set -e
DAY=${DAY:-$(TZ=Asia/Shanghai date +%F)}
SID=${SID:-$(python3 - "$DAY" <<'PY'
import sys
from pathlib import Path
base=Path('docs/harness/postmarket-evidence/raw'); prefix=sys.argv[1].replace('-','')+'-session-'
ids=[p.name[len(prefix):] for p in base.glob(prefix+'*') if p.name[len(prefix):].isdigit() and (p/'session.json').is_file()]
if len(ids)!=1: raise SystemExit('没有唯一的目标日冻结会话，请先完成第 2 步或指定 SID')
print(ids[0])
PY
)}
DEST="docs/harness/postmarket-evidence/raw/${DAY//-/}-session-${SID}/decisions.json"
(
set -e
validate_decisions() {
  PYTHONPATH=.agents/skills/q-hunter-postmarket-review/scripts python3 - "$1" "$DAY" "$SID" <<'PY'
import sys
from pathlib import Path
from frozen_evidence import decision_rows, read_object
print(sys.argv[2], '已核决策行:', len(decision_rows(read_object(Path(sys.argv[1])), sys.argv[2], int(sys.argv[3]))))
PY
}
if test -f "$DEST"; then validate_decisions "$DEST"; exit 0; fi
TMP=$(mktemp -d "$(dirname "$DEST")/.decision-export.XXXXXXXX")
if ssh qh "bash -o pipefail -c 'docker exec -i q_hunter_app python - --date $DAY --session-id $SID | gzip -1'" \
  < .agents/skills/q-hunter-postmarket-review/scripts/export_decision_snapshots.py \
  > "$TMP/decisions.json.gz" 2> "$TMP/decisions.err" \
  && ! grep -Fq 'Exited due to signal' "$TMP/decisions.err" \
  && gzip -t "$TMP/decisions.json.gz" \
  && gzip -dc "$TMP/decisions.json.gz" > "$TMP/decisions.json" \
  && validate_decisions "$TMP/decisions.json"
then
  # 已有原件不覆盖；不同则保留本次候选，按第 4 步登记修订。
  if test -e "$DEST"; then cmp -s "$TMP/decisions.json" "$DEST" || { echo "不同版本保留于 $TMP" >&2; exit 1; }; else ln "$TMP/decisions.json" "$DEST"; fi
  rm "$TMP/decisions.json" "$TMP/decisions.json.gz" "$TMP/decisions.err"; rmdir "$TMP"
else
  echo "导出失败，保留 $TMP 中的错误与截断文件供排查；不得用于验证" >&2
  exit 1
fi
)
```

   判定规则：SSH/远端 Python/gzip 任一失败、错误文件出现 `Exited due to signal`、gzip 校验失败、JSON 不可解析、逐行日期/会话不符、ID 重复或 `total != len(items)` 一律视为**导出失败**，不得发布最终文件或继续 A2/A9/A10/tail 分析。错误文件留在独立临时目录，避免并行任务混用；排查后可重跑。`entry_funnel.latest` 是最近一次运行口径，仅在覆盖同一目标窗口时与导出条数核对，不把相近量级当完整性证明。

4. 幂等规则：同 date/session 再执行时直接校验、复用已有原件，不再导出带有新读取时间的副本。确需补采修订时另存 `revision-N`，核对 SHA-256 并在报告列出变化原因，禁止静默覆盖历史证据。
   **往日只认目标日证据**：检查器按 `--raw-root`、日期和会话定位原件。有目录即离线；往日即使目录不存在也不回退实时。滚动键只认采集/完成时点属于目标日的冻结材料；带明确交易日的 `entry_funnel.latest` 可单独核对。缺失标未知，不把今天的账户、动作分布或漏数补成昨天的零。

5. **按日期冻结证据（2026-10-20 裁决，R6）**：`trades.json` 是会话级累计快照、`session.json` 的 `input_manifest` 是最近一次运行口径，两者均不按日冻结（历史反例：10-08/10-09/10-16 三目录 trades.json sha 相同）。因此每日采集时**必须**追加导出按日冻结文件：

```bash
# 与前面决策导出共用 DAY、SID 和 DEST；先校验临时件，不直接重定向覆盖历史。
(
  set -eu
  dir=$(dirname "$DEST"); original="$dir/daily-freeze.json"; candidate="$original"
  if ! test -f "$original"; then
    candidate=$(mktemp "$dir/.daily-freeze.XXXXXXXX")
    ssh qh "docker exec -i q_hunter_app python - --date $DAY --session-id $SID" \
      < .agents/skills/q-hunter-postmarket-review/scripts/export_daily_freeze.py > "$candidate"
  fi
  PYTHONPATH=.agents/skills/q-hunter-postmarket-review/scripts python3 - "$dir" "$candidate" "$DAY" "$SID" <<'PY'
import sys
from pathlib import Path
from frozen_evidence import read_object, decision_rows, cumulative_rows, check_freeze, frozen_sell_costs
d, tmp, day, sid = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], int(sys.argv[4])
f = read_object(tmp); orders = cumulative_rows(read_object(d/'trades.json'), sid)
check_freeze(f, day, sid, orders, decision_rows(read_object(d/'decisions.json'), day, sid))
frozen_sell_costs(f, orders)
PY
  if test "$candidate" != "$original"; then
    if ln "$candidate" "$original" || cmp -s "$candidate" "$original"; then rm "$candidate"; else
      printf '原件未覆盖；候选 %s 已保留，按第 4 步核查\n' "$candidate" >&2; exit 1
    fi
  fi
)
```

- 同一只读事务导出：按 CST 创建日的订单（含撤单受理、费用、冻结成本）、决策动作计数、日末现金/权益/各票库存、截至日末的累计卖单成本小表，以及注明读取时间的 manifest。数据库里没有该日收盘资金快照时留空，不能拿现在的持仓替代。
- 按日订单对累计清单的**同日逐单**，包括数量、价、终态、费用和时间；按日决策数及动作分布对独立全决策导出，不要求订单数等于决策数。索引登记四份主原件和已有辅助原件哈希；缺件标未知、实体或哈希冲突报错，不覆盖历史件。累计实费与历史样本保留。
- 幂等规则同第 4 步：已有原件就地核对，不重导；显式补采另存修订，不覆盖原件。

6. **冻结并核对完成后**，从全体原始证据重建索引并读回。进程非零退出时不得继续用旧索引宣称通过。原终端 CSV 不在场时，仅可用 `--fee-recovery-baseline-index` 沿用整文件哈希相同的已验收恢复层（`previously_verified_overlay`，不等于本轮重验原件）；源变动、哈希不符或未登记仍失败。首建且原件齐全时可不传该参数。

```bash
python3 .agents/skills/q-hunter-postmarket-review/scripts/rebuild_postmarket_index.py \
  --evidence-root docs/harness/postmarket-evidence/raw \
  --fee-recovery-json docs/harness/postmarket-evidence/raw/20260916-session-5/fee-recovery-with-terminal-export-audit.json \
  --fee-recovery-baseline-index docs/harness/postmarket-evidence/index.json \
  --output docs/harness/postmarket-evidence/index.json
```

7. 用相同目标日运行检查；自动发现本地目录内的 `decisions.json`，无需服务在线。索引必须是本轮成功重建的版本：

```bash
python .agents/skills/q-hunter-postmarket-review/scripts/postmarket_check.py \
  --date "$DAY" --session-id "$SID" \
  --raw-root docs/harness/postmarket-evidence/raw \
  --index-json docs/harness/postmarket-evidence/index.json
```

若完整决策导出失败，P0 已成交路径仍可检查，但 A2、A9、A10、tail 样本和当日累计一律标记 `INCOMPLETE_SOURCE`，不得给出无静默失败结论；索引未重建或一致性失败时，A11 与同质样本裁决不得 PASS。

## Phase 1 — P0 活体验证

### A1 · score 审计

- 当日新决策中三 ABR 的 `score_method_classes` 必须为 `rule_based`；unknown=0、audit_ok=true。
- `input_manifest.score_audit.unknown_triggered=0` 同时支持点号键与嵌套键读法。
- **A1d 盘后行情日期**：用同一会话、目标日期的已完成日级任务对齐 15:00 CST 的逐票决策、候选数和评估数。核对源末日、实际使用日、相邻交易日昨收；用实际开盘和昨收重算跳空，对照竞价判断、换手原值与成功因子。旧档有同票缺目标日与成功价因子并存即 FAIL；旧档无逐票见证为未知，不从 50 只预载样本外推全池。正确隔离缺价、缺相邻昨收或缺换手是覆盖不全，不能称错用历史，也不能因任务成功、未发单或事后补价判 PASS。若采用腾讯收盘报价，核对上游同日收盘时间、原始开盘/昨收及收盘/昨收与实际复权行情的两个比值；只补换手时独立核对换手。

### A2 · OPEN/ADD 全量收口

- 遍历完整 `decisions.json` 中所有 `final_action=open/add`，不是仅遍历 trades。
- 每笔必须满足：链接到同 session/symbol 的真实 **buy**，或 `detail.dispatch.outcome` 属于合法收口枚举；任何错误链接另报 FAIL，不能靠卖单链接掩盖非法 outcome。
- **A2x 防空集（2026-10-20 X1）**：退出侧不得因 `exit/reduce=0` 空集判 PASS——X3 修复后 time-stop/avoid 退出派单写在 hold/block_new_entry 行的 `detail.dispatch.action="exit"`。脚本已反向核对：当日每笔卖单必须能经 `exit 行 linked_trade_id ∪ 任意行 detail.dispatch.trade_id` 追溯，否则 FAIL。
- 当日 outcome 分布写入证据；`pending_after_finalize=0`。
- `limit_up_hold_expired`（T8a）不是自证。检查器关联**同日、同会话、同证券**的真实排队买单和已受理撤单，按 `dispatch.resolved_at` 而非评估分钟判断先后，核时限、终态、后续是否新买。完整来源没有对应受理却称超时，是 FAIL；缺冻结、时序不清或终态待核是 WARN。撤单后的窗口拦截等合法门禁不算违规买入。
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
- schema v2 将配置指纹、行为源码、数据源码、部署标识分别冻结；源码参与 generation，单纯部署标识不切代。v2缺实现指纹是契约FAIL；旧行没有实现版本标为unknown/WARN，不反填当前版本、不暂停交易。仅 generation 标签相同不能证明行为同质；跨代持仓保留旧lot与实费。

### A11 · 索引一致性

- 完整验收使用重建的 **schema v6**。读回目标日原件、逐行范围与哈希、lot 明细/合格样本/分桶/四分位及历史费用恢复层。旧日缺按日冻结不报完整，也不清空其有据可查的累计费用或收益。
- **分别核账与归因**：逐笔核成交数量、买卖两边实费及账面毛净关系；有成交时冻结均价时，再独立重算账面毛额、净额。FIFO 按各次入场成交成本归因，未必等于账面均价。沿用原数量相关的舍入容差（费用 0.01 元，毛额 `0.00005 × 数量 + 0.005`，净额再加 0.01）；不得扩大容差。只有冻结均价账面和实费均独立核对后，超出容差的 FIFO 差异才可列为成本口径差；列卖单及受影响买单，并另报排除这些入场后的合格 lot 数和净额。无冻结成本列未知，无法解释的差额绝不放行。
- 不一致是数据 FAIL，阻断样本成熟度/调参裁决；保留原始证据并修正派生索引，不覆盖历史原始文件。

### E1 · 经济结果

- 同日 `sweep-status.json` 的 `components.ledger.data` 与会话 `equity_metrics` 交叉核对：累计提现 − 返投 = 净提现；当前权益 + 净提现 − 本金 = 现金流调整后损益。缺值、异日或台账不可读为未知，不是零或 PASS；有证矛盾为 FAIL。只验证可观测性和账实关系，不把它当成盈利或风险达标。
- 会话 5 含 2026-11-19 的 106,000 外部入金（100,000 新本金加 6,000 返投，收据 `fe999f90-4a10-473b-afb1-45a2cc165dcb`）。看累计损益用 `equity_metrics.cash_flow_adjusted_pnl`；`total_return`、`max_drawdown` 为 null 属预期（跨资金流不可比），不要用 11-19 前的净值曲线或旧本金 100,000 计算收益率。当日收益需扣除仅一次的 106,000 外部流。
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

## 核查结论分级与数据契约（基础数据里程碑）

- 实现违约、输入错误、策略政策优化、证据不足四类分开。任何 FAIL/P0 都要写明违反的已批准契约、真实实体与运行版本；亏损、旧字段缺失、数据源暂不可用不能自动等同生产阻断。
- 行情必须核对关键字段、源、时间与单位；`last_price`存在或因子`ok`不证明价格可用。新版本决策 `market_data_quality` 保存 raw→hfq 转换依据；缺依据时不混拼。转换失败看 manifest `intraday_bars_stats.price_alignment_missing`，独立持仓保护仍运行。
- 源质量分别统计调用尝试、真实HTTP请求、成功有效结果和策略实际覆盖；`remote_fetches`是旧名的provider尝试数。HTTP计数未知必须保留None，熔断跳过不算网络失败。
- 新决策 `detail.tick_data_quality` 保存逐标的实际outcome/请求时点/query_info，负缓存保留原始outcome/原因/年龄；用完整决策按标的×周期归因并分别报告策略覆盖。旧行缺字段保留未知，不由全局计数猜单个标的原因。缓存命中的query_info是原始查询元数据，其中HTTP数不能逐决策相加为本次网络请求数。
- 报价缺字段看manifest逐标的明细和当日明确源端状态：确认停牌为正常排除，零成交/零OHLC不等于停牌；所有缺字段继续拒绝伪造日线，未知原因不能被正常排除。盘后保留最后完成周期，不把它当当前或全天。
- 龙虎榜使用策略日T-1；核对 `dragon_tiger_runtime.provenance`（日级另有 `daily_dragon_tiger_runtime`）的报表/源/采集时点。早期快照可被7天缓存锁住，样本≥30及runtime recall=100%不证明源完整；先核验盘前强制刷新及跨日源端复核真正被消费，不调分位门槛、不重写历史决策。
- **iTick 能力标签不作为质量裁决**：`provider_manifest.itick=active` 只表示两个东财开关均开启，不是质量 PASS；旧快照固定 `degraded` 不单独形成 WARN/FAIL 或观察项。请求级有效逐笔仍为 `DEGRADED` 且可用，失败/过期仍为 `MISSING_DATA`，不能将两者混计为缺数。真实质量依据完成周期的 `fresh/cache`、HTTP/provider 错误、超时、新鲜度、源冷却和策略实际覆盖，缺证据保留未知。
- iTick 诊断须注明目标交易日与 `cycle_id`/完成时点，上一完成周期及进程累计不能冒充全天质量；补做往日验证沿用目标日冻结证据。部署后新会话直接记录新标签，已有运行会话在下一个正常完成盘中周期持久化刷新；暂停/关闭会话保留旧值，须先核对部署/会话状态/周期，不重写历史原始证据。能力状态裁决见 `docs/datasource/stockdb-mcp-retirement-plan-20260820.md` §6。
- 价格/因子修复不能直接声明避免某笔亏损。反事实须恢复完整入场、持仓、退出和费用路径；单一未来价格只能作为机会proxy。
- 报告输出须标注“本地验证/待部署/已部署/运行验收”；不再用一个“已解决”覆盖不同状态。计划§3.9为本阶段事实来源，不新建冲突方案。

## Phase 6 — 持续观察项（有限期，非每日永久项）

本节登记跨日观察项。每项都有**关闭/升级条件**，达到即结案或升级，禁止把已过期项
重复带入每日报告。执行方式：盘后验证时读当日运行态与持久状态，逐项对照条件；
项目完结后在本节标注「已结案 YYYY-MM-DD + 证据」，不再重复检查。

### O1 · 分钟线跨实例缓存与盘中成本（2026-10-26 修订）

**缓存修正已在 10-26 运行态证明有效**：`scope=process`、`calls=26179/hits=17153`，不能再沿用 10-22“修正未部署”的当前结论。该结论不代表盘中负载已解决。10-22 的旧实例级失败证据仍是历史事实。

- 新里程碑用 `cross_instance_hits` 直接计数“另一 provider 实例写入、本实例读回”，配合独立实例完整调用序列验收；只有 `provider_instances>1 && hits>0` 仍是间接证据。
- 没有命中不能单独证明失效；必须先确认同标的、同桶存在重复请求。废止固定 20%/30% miss 基线，候选轮换、周期缺失、失败重试、统计窗口会改变分母。
- `minute_bars_cache`/`intraday_perf` 缺失先标未知并核对完成周期和部署版本，不直接判生产 P0。已部署且实际调用路径漏写才按证据处理。
- 性能问题按真实阶段耗时、`partial_evaluation`、`load_shed_applied` 与 deadline 原因分析，不用行情缓存已命中推导“全部性能已修好”，也不反向否认缓存收益。
- 本项不再有过期的 10-21/10-22 自动升级日期；负载参数维持用户原裁决，独立的预算优化须另行验证。

### O2 · 弱信号退出政策与原误报撤销（2026-10-26）

**撤销原“horizon 未到即 P0”和“原修复回归”的定性。** 用户 10-20 R3 裁决维持现状（原会话 `01a157d0-5240-7488-881f-e73d0d1c3ae2` 第266行）。期限是 time-stop 依据，不是最低持有期。10-22 的165条退出意图、10-23卖单15626及实费亏损661.98元均保留为事实，不能仅凭这些事实认定违反批准政策。

批准行为：全部已评估且无触发允许原弱信号 EXIT；存在未评估且无触发应 HOLD。若改变这一策略设计，先做新的业务裁决，不能当作修bug落地。

核查方式：
- 必须区分 `unevaluated_hunt_codes` 缺失、空列表、非空列表。新版本各返回分支都输出 `hunt_evaluation_complete`、`decision_branch`、`aggregate_action`，旧行不反填猜测。
- 退出派单可能把原HOLD改写为EXIT。用 `aggregate_action`（旧数据回退 `dispatch.original_final_action`）、精确关联卖单的 `trigger_strategy_code` 与退出审计区别弱信号/avoid/time-stop。最终EXIT本身不是弱信号保护失效。
- A9x 按完整决策集分别报告决策行、唯一盘中时点、含任一未评估的时点、未知审计时点；“未评估周期比例”不是调度 partial 比例。
- 真正回归须证明：无有效触发且有未评估 → 聚合动作EXIT，并追到同实体的真实派单/成交；不能凭字段缺失或合并后的动作外推。
- 10-26发现的原始/后复权混拼是真实输入错误；修正输入后是否改变15626退出或改善收益尚未证明。只作为输入修复验收，不能伪称策略增益。

本项方法纠偏完成后不再每日重放。若出现违反上述已批准语义的新实体证据，再开对应故障项。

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

### O5 · 涨停排队买单 30 分钟撤单（首次真实场景已验收）

**背景**：11-20 的 002579（09:47，限价 13.39，前收 +10.02%）和 002086（10:00 ADD，3.75）涨停价买单整天未成交，占满第 5 个名额，其间 1,835 次 OPEN 因 `capacity_blocked` 被拦。方案 §8.6 第 3 条与 T8 的 T8a 修订已改为：涨停排队满 30 分钟真实撤单，撤单受理后当日同证券不再买入。镜像 `q-hunter:20261120-232332-0abed35`。

**已结案（11-27 实单，11-30 复核）**：会话 5 的 `002261` 买单 `16101` 排队 1,823 秒，10:30:55.795726 受理超时撤单，终态已撤。按派单完成时点其后有 109 次超时收口（含 10:30 同分钟、10:30:56 才完成的一次；仅按后续评估分钟计为 108），另有 2 次窗口拦截，无新买单。槽位快照已无该股在途单，日末仍持有此前成交的 600 股，故该股继续占槽是正确的。

不再等待首次场景。A2 继续自动核验新样本：识别无受理却报超时、受理后重新派买、终态未证；按证券核持仓与在途并集，不要求总槽数减一。普通价格买单的撤单政策不变。

### O6 · 同日旧信号重复加仓（11-30 至 12-25，取证中）

按下单行为修正方案 §3.9.3，只比较已登记的一个候选。每天保留完整决策（包括未成交/被拦截）、委托、当日资金库存和原件哈希；读取决策当时的触发集合、逐笔可用性与新鲜度、盘口/申报价、派单时间、数量、槽位、现金占用和代际。缺实际可成交输入就标不可判，不拿收盘价事后补，也不改变实盘下单。

到 12-25 按前后各 10 个交易日、同实现/组快照分别复评一次；核对现金再投、撤单占款、T+1 库存、双边实费及期末权益。未到终点不试参、不到期不报策略有效；到期缺关键证据就以不可判定结束，不追加窗口。R18 的实现变化单列。早盘发布验收没有改写 17 根已知历史异常；11-30 收盘后复查这 17 根及前后日共 51 个收盘价已与独立参照一致，不推断写入来源，不作为新回归。

### 执行纪律

- 每日盘后按上述顺序逐项检查；项目结案后在 SKILL 本节标注结案日期与证据，
  后续执行时跳过已结案项。
- 新增观察项必须同时登记背景、采集方式、关闭/升级条件与有效期，禁止无期限项。
- 各项结论引用运行态回显（manifest/日志/DB 持久状态），不引用代码推断。

## 参考资源

- `references/api-cheatsheet.md` — API、字段语义及完整 DecisionSnapshot 只读导出说明。
- `scripts/export_decision_snapshots.py` — 在 q_hunter_app 容器内运行的只读全决策导出器。
- `scripts/export_daily_freeze.py` — 在容器内运行的按日冻结证据导出器（Phase 0 第 5 步）。
- `scripts/postmarket_check.py` — P0 检查脚本；A2 完整 PASS 必须取得目标日全决策及交叉核对过的订单；A2x 含防空集反向追溯（X1）。
- `docs/harness/paper-trading-order-behavior-correction-plan-20260831.md` — 验收矩阵、失败阻断、回滚与 §8 分析口径。