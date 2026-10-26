# 盘后验证后续核查清单（2026-10-19）

本清单汇总 2026-10-19 盘后验证及 X2/X3 修复过程中**已发现但未解决**的问题，供独立核查使用。每项给出背景、已确认事实（含文件行号与量化证据）、未确认事项、建议核查方法、验收标准与边界。

**基线信息**：session 5 / group 4（`max_positions=10`、`open_threshold=0.52`、`exit_threshold=0.18`、`weight_mode=triggered_relative`）；hunt 策略全集 11 个；当日 22,055 条决策、20 笔成交。

**行号基准**：X2/X3 修复已落地的代码状态（`signal_aggregator.py` 新增 16 行后）。

---

## 2026-10-26状态订正

方案§3.9覆盖与其冲突的历史结论。R3已于10-20由用户裁决维持现状，不再待确认；10-22/26报告“未满horizon即P0”已撤销。R1缓存修正到10-26已上线、17153/26179命中，负载预算保持用户原裁决；不得把旧“未部署”或理想miss率当成当前故障。基础数据里程碑另修字段补全/复权、源错误、核查和版本证据，用户授权后23:38 CST已部署1719dcd；即时真实行情/资金守恒验收完成，750项本地回归通过，完整自然盘中周期尚待验收，不以独立进程实测冒充主调度已跑完。

## R1 · 盘中 tick 降载根因与优化（P1，性能）—— 缓存已部署，预算保持原裁决

> 结论（2026-10-20 修订）：触发熔断的是 **`partial_evaluation`**（候选循环被剩余时间截断），不是 overrun 阈值——10-20 生产日志 reason 全为 `deadline_reserved_for_orders`，而 `deadline_ratio` 仅 0.880~0.918（阈值 1.20 对应 72s，早前版本写的「deadline 约 45s」有误）。结构性问题：`min_candidate_budget=100` 使自适应预算无法收敛（估算 60 只被抬回 100），半开探测预算 200 > 闭合态预算，故熔断在 closed/open/half_open 间震荡。分钟线 10-20 复测仅 0.0438s/只（10-19 为 0.131s/只）；bucket 缓存已实现并通过计数验证（1000→200 次真实拉取），但**单独不足以**消除 partial（100 只仍 59.3~65.9s > 可用 49.3s）。另新增 `minute_bars_cache` / `intraday_perf` 运行态回显，用真实分阶段数据替代外推。详见方案 §3.8 与 `postmarket-evidence/checklist-20261019-conclusions.md`。
>
> **2026-10-21 更正（盘中实测）**：上面「bucket 缓存已实现并通过计数验证（1000→200 次真实拉取）」**不成立**。那条验证在 5 个 tick 里复用了同一个 provider 实例，而生产每 tick 新建 `PaperTradingService`、provider 是实例级懒加载，缓存随之归零。现场 `minute_bars_cache`：同一 bucket 5975177 内 11:26 与 11:29 两个 tick 的 `calls` 都是 150、`hits` 都是 0、`cache_size` 都等于 `calls`。已改为进程级共享缓存并补上进行中 bar 的量回填（见方案 §3.8「2026-10-21 修正」），当时未部署、10-26已确认上线；旧口径 `provider_instances>1 && hits>0`为间接证据，本轮增加直接 `cross_instance_hits`，自然周期待读回。

### 背景

10-19 盘后验证发现 `paper intraday load breaker open` / `load shedding active` 在交易时段**反复出现**（01:38–06:09 CST 之间十余次），并伴随 `removed_strategies=[...13 个策略...]`。这直接导致 X3 修复后弱信号退出路径整体失效——220 条 exit 决策中**每一条**都至少有一个策略被降载剖除。

### 已确认事实

- 调用链：`app/services/paper_trading_intraday.py:1580` 对**每个候选、每个 tick** 同步调用 `gateway.get_minute_bars(symbol, trade_date, freq="5")`。
- `app/services/data/realtime_market.py:365` 的 `get_minute_bars` **无任何缓存**：先试 GM，失败再试 PyTDX，均失败返回 `MISSING_DATA`。
- `app/services/data/gm_provider.py:296` 的 `get_minute_bars` **无任何缓存**：每次调用都执行 `bridge.get_market_history`（到 Windows 终端的 HTTP 请求）。文件中仅有的一处 `cached_at`（`:177`）属另一条路径。
- 10-19 日级 perf 实测（`docker logs q_hunter_app` 中 `[daily_perf]` 行）：
  - `minute_bars(n=1311, 541.4s)`、`minute_bars_gm(n=1311, 202.4s)`、`minute_bars_read_cache(n=1311, 13.1s)`
  - `evaluate.strategies(n=1311, 235.9s)`
  - `daily total=1246.1s`，其中 `evaluate_symbols=788.1s`、`preload.daily_bars_fetch=400.2s`
- 盘中 tick 耗时（日志中 `duration=` 字段，34 条样本）：min=0.796 / p50=**52.634** / p90=55.206 / max=**445.299**。
- 候选预算：`candidates=1311 budget=100 sliced_to=100` 出现 65 次、`budget=150` 60 次、`budget=200` 41 次。
- 降载阈值：`app/core/config.py:232` `paper_trading_intraday_load_overrun_ratio: float = 1.20`。
- 加剧因素：`data.pytdx` 连接失败 115 次（`Connection reset by peer`）；bridge read timeout（`get_trading_dates` 12 次、`get_account_snapshot` 9 次、`get_quote_snapshot` 4 次、`query_orders_strict` 2 次、`get_stockdb_boards` 2 次、`batch_get_quote_snapshots` 2 次）。

### 未确认事项

1. **盘中 tick 的阶段耗时分解未知**。日志只有 tick 总耗时，没有 `[intraday_perf]` 级别的分解。上面的「分钟线约 20s + 策略评估约 18s」是从日级单次成本外推的**估算**，不是实测。
2. **deadline 的准确值**（2026-10-20 已确认）：`deadline_ratio = cycle_duration / interval`（`paper_trading_intraday.py:2561`），`interval=60s`，阈值 `load_overrun_ratio=1.20` → **72s**；且它并非 10-20 的实际触发项（触发项是 `partial_evaluation`）。
3. **100 个候选中有多少真的需要分钟线**未统计。`state.need_minute` 由策略的 `intraday_required_lanes` 决定，若只有少数策略需要 minute_bars，则分钟线拉取量应远小于 100。
4. **tick 级缓存的实际收益未量化**。`freq="5"` 意味着分钟线本身 5 分钟才更新一次，理论上可加 TTL 缓存，但未验证。

### 建议核查方法

- 读 `app/services/intraday_load_guard.py`，确认 deadline 的计算方式与 `load_overrun_ratio` 的作用点（`:291`、`:350`、`:500` 附近）。
- 统计 `state.need_minute` 的取值与需要 minute_bars 的策略集合。
- 在容器内对单个 tick 做阶段计时（可临时插桩或复用 `perf.timed_call`），得到真实分解。
- 评估 tick 级缓存的可行性与收益（TTL 与 `freq=5` 对齐）。

### 验收标准

给出降载次数与 tick 耗时之间的因果链，并给出优化方案及其预期效果（可量化）。**不接受**仅凭日级外推的结论。

### 边界

- 不得在盘中修改或部署。
- 优化方案需评估是否引入语义漂移（分钟线延迟对策略判断的影响）。

---

## R2 · 盘中事件数据为空（P2，数据链路）—— 本轮已修复并验证 ✅

> 结论：根因是 `announcement_event` 无法区分「事件源失败」与「该标的当日无公告」。已加 `FactorContext.event_source_loaded`，并按标的级四项全满足判定。三层验证通过（missing→0.0 / missing_data→not_triggered / unevaluated_hunt_codes 变空）；全量测试 685 passed。
>
> **生产状态更正（2026-10-20 盘后）**：该修复（`c3ab0e5`）**不在 10-20 盘中运行的镜像中**（当日镜像 tag `ca04c5b`，X3 修复在内的脏工作区构建）。10-20 生产决策中 `announcement_event` 仍为 `MISSING_DATA` **11,949 条**（10-19 为 14,212 条），`hunt_missing_data` 计数未变。修复已含在 10-20 16:15 部署的 `q-hunter:20261020-155559-4b8c4fb` 中，**生产回显待 10-21 验收**；其生效后 `unevaluated_hunt_codes` 收窄，会同步改变 X3 的 HOLD 降级触发面（见 R9）。

### 背景

X3 排查时发现 `announcement_event` 在盘中**常态返回 `MISSING_DATA`**，这是独立于降载的另一个成因。

### 已确认事实

- 10-19 全量决策中 `announcement_event` 返回 `MISSING_DATA` 共 **19,517 条**。
- reason 字符串全部相同：`event_score 不可用：无事件评分数据，事件 provider 返回空或 T3 骨架占位`。
- 盘中链路 `app/services/paper_trading_intraday.py:1627` 固定传 `allow_cold_fetch=False`，因此依赖 `state.events_by_symbol` 预热。
- `state.day_events` 来自 events lane 的 `_fetch_events` 结果（`paper_trading_intraday.py:1130-1144`）；lane 被禁用时 `intraday_lane_call` 返回 `default=([], {})`，即空列表。
- `state.events_by_symbol` 在 `:1149-1151` 由 `state.day_events` 填充，为空则每只标的都取不到事件。
- 与降载**无关**：在 events lane 未被禁用的 tick 里（`hunt_signals` 含 10 个策略），`announcement_event` 仍为 `MISSING_DATA`。
- `announcement_event` 的 meta（`app/domain/strategies/registry.py:162-184`）：`intraday_executable=True`、`intraday_required_lanes=("events",)`、`data_dependencies=["daily_bars", "events"]`、`time_stop_days=5`。
- 对照：日级 manifest 显示 `financial_events.ra.injected=1311`、`financial_events.total_injected=1353`，即**日级链路的事件数据是有的**。

### 未确认事项

1. **盘中 events lane 是否真的拉取成功**。日志中未见 events lane 的成功/失败记录，无法判断是「数据源返回空」还是「lane 逻辑未执行」。
2. **`announcement_event` 消费的是 `events` 还是 `financial_events`**。日级有 `financial_events` 数据但盘中缺失，需确认两者是否同一来源，以及 `FactorContext.events` 与 `event_scores` 的填充路径。
3. **是否存在盘中本就无公告数据的客观情况**（公告多在盘后发布）。若确实如此，则 `announcement_event` 声明 `intraday_executable=True` 本身可能就是配置错误。

### 建议核查方法

- 在容器内直接调用盘中链路的 `_fetch_events`（或等价 provider 调用），观察真实返回。
- 追踪 `FactorContext.events` / `event_scores` 的填充路径，确认 `announcement_event.evaluate` 读取的是哪个字段。
- 查 `announcement_event` 的评估实现，确认 MISSING_DATA 的判定条件（`es_r.available` / `financial_r.available` 之类）。

### 验收标准

明确结论是「数据源客观无数据」还是「链路 bug」，并给出对应处置建议（前者应调整 `intraday_executable` 或 `intraday_required_lanes`，后者需修链路）。

### 边界

- 若确认是客观无数据，处置涉及策略 meta 变更，需评估对日级链路的影响。

---

## R3 · 弱信号退出与入场持有期口径—— 用户已裁决维持现状

> 10-20用户已裁决**维持现状**：horizon是期限退出依据，不禁止提前信号退出。原111笔未来到期价格比较仅为proxy，缺少完整后续组合、退出与资金约束，不能声称完整反事实证明控回撤；原数字保留在证据中，不作为收益结论。基础数据修复不改变此政策；若重新研究应独立裁决。

### 背景

X3 排查时发现同一笔持仓的两条退出路径对 `effective_horizon_days` 采用**相反口径**。

### 已确认事实

- time-stop 路径（方案 §3.5）严格按入场时冻结的 `effective_horizon_days` 判定，`holding_trading_days >= effective_horizon_days` 才退出。
- 弱信号退出路径（`signal_aggregator.py` 的阈值分支）**完全不读取 `effective_horizon_days`**。
- 真实反例（10-16 买入、后续卖出）：
  - `600721`：入场 thesis `effective_horizon_days=5`（`primary_trigger=dragon_tiger`），弱信号路径在持有 1 个交易日时卖出，净亏 **-427.47 元**。
  - `600354`、`002430`：入场 thesis 同为 `effective_horizon_days=5`，同样在持有 1 日时被弱信号路径卖出。
- 用户 2026-10-19 裁决：本轮只修 X3，horizon 冲突**单独评估**，已登记为未决项（方案文档 §3.7 末尾）。

### 未确认事项

1. 这是设计意图（「弱信号退出是提前止损，本就不该等 horizon」）还是疏漏。
2. 若需要统一口径，`effective_horizon_days` 缺失时的处理方式（回退组级 `time_stop_days`？还是不限制？）。
3. 统一后对退出频率与收益的实际影响未评估。

### 建议核查方法

- 检索历史设计文档与差距报告，确认弱信号退出的原始设计意图（关键词：弱信号退出、exit_threshold、提前止损）。
- 用累计索引中的 168 个可分层 lot 做反事实分析：若弱信号退出尊重 horizon，这批 lot 的结果如何变化。

### 验收标准

给出明确裁决建议（统一口径 / 维持现状），并说明依据。若建议统一，需给出 `effective_horizon_days` 缺失时的处理规则。

**用户裁决（2026-10-20）：维持现状。**弱信号退出继续不读 `effective_horizon_days`（提前止损语义），time-stop 继续作为最长持有上限；后续仅观察 R7 路径（弱信号退出在非降载日的生效面），不改代码。

### 边界

- 本轮不修改此逻辑；任何变更需先更新方案文档 §3.7 再实现。

---

## R4 · 既有 6 个 pytest 失败（P2，测试基线）—— 本轮已修复 ✅

> 结论：全量套件从 22 failed / 663 passed 修到 **685 passed**。逐条分类均为「测试断言过期」，无实现回归（基线 `git archive HEAD~1` 同为 22 failed）。

### 背景

X3 修复后跑聚合器相关测试套件，得到 `110 passed / 6 failed`。用 `git stash` 回退本轮改动后跑**干净基线**，得到**完全相同的 6 个失败**，因此确认非本轮引入。但这 6 个失败长期存在，掩盖了后续回归信号。

### 已确认事实

失败用例（`uv run --no-sync python -m pytest tests/test_signal_aggregator.py tests/test_missing_data_policy.py tests/test_score_normalization.py tests/test_avoid_severity.py -q`）：

1. `tests/test_signal_aggregator.py::test_E1_mutex_group_keeps_highest_score_hunt_only`
2. `tests/test_signal_aggregator.py::test_E2_mutex_group_does_not_affect_other_groups`
3. `tests/test_signal_aggregator.py::test_E3_mutex_group_applies_to_avoids_too`
4. `tests/test_signal_aggregator.py::test_G1_min_triggered_hunts_for_open_blocks_single_hunt_breakthrough`
5. `tests/test_score_normalization.py::TestAggregatorDiagnosticsIntegration::test_avoid_short_circuit_does_not_emit_diagnostics`
6. `tests/test_score_normalization.py::TestAggregatorDiagnosticsIntegration::test_no_hunt_trigger_hold_does_not_emit_diagnostics`

后两个的断言是 `assert "score_method_mixed" not in res.detail`，实际 detail 中**存在** `score_method_*` 系列字段。

### 未确认事项

1. 每个失败的性质：测试断言过期，还是实现回归。
2. E1/E2/E3/G1 的具体失败原因未逐条查看（只看了汇总）。
3. 是否还有其他测试文件存在同类失败（本轮只跑了 4 个文件）。

### 建议核查方法

- 逐个查看失败用例的断言与被测实现，判断是测试过期还是代码缺陷。
- 扩大到全量测试套件，统计总失败数，与历史记录对比。

### 验收标准

每个失败用例给出分类（测试过期 / 真实缺陷 / 环境依赖），并对「测试过期」类给出修正建议，对「真实缺陷」类给出修复方案。

### 边界

- 修测试前先确认实现语义是否正确，避免用改测试掩盖缺陷。

---

## R5 · `sellable_quantity or 0` 残留清理（P3，冗余防御）—— 本轮已清理并分类 ✅

> 结论：8 处消费点全部「可清理」（`normalize_bridge_position` 保证恒 int、`or 0` 分支不可达），已清理；唯一保留 `helpers.py:920`（query_ok 语义契约所在）。零行为漂移，全量测试 685 passed。

### 背景

10-15 的 X2 缺陷（把「查询失败」压成「确认 0 可售」）修复后，全仓仍有多处 `int(... .get("sellable_quantity") or 0)` 形式的写法。10-19 逐条核对后认为均为冗余防御，但未清理。

### 已确认事实

- 10-19 报告记录的位置（**行号可能已变，需重新定位**）：`paper_trading_intraday.py` 2148/2301、`paper_trading_daily.py` 1349/1421、`paper_trading_realization.py` 590、`paper_trading_reconciler.py` 292/1131/1154，共 8 处。
- 当时的分类结论：均为「归一化后的本地缓存扣减」或「已有 `query_ok` 前置保护」，方向保守、不改变判定语义。
- `app/services/paper_trading_helpers.py` 的 `broker_position_sell_inputs` 在 `query_ok=False` 时返回 `broker_sellable_qty=None`，`normalize_bridge_position` 保证 `sellable_quantity` 恒为 int（因此 `paper_trading_helpers.py:920` 的 `0 if sellable is None else int(sellable)` 在归一化路径下不会触发）。
- 另：`paper_trading_helpers.py:1017` 有 `reason = "broker_no_sellable_qty"`、`:1236` 有 `DISPATCH_OUTCOME_NO_SELLABLE_QTY = "no_sellable_qty"` 两个常量，属**合法保留**（决策层使用），不是残留。

### 未确认事项

1. 每处 `or 0` 是否真的无法触达 `None`（需要逐条追踪上游）。
2. 清理是否会引入行为变化（按 review 规则第七条，删除前必须证明该段代码在生产链路上是死的）。

### 建议核查方法

- 对每处逐条追踪 `sellable_quantity` 的来源，确认是否可能为 `None`。
- 按 review 规则第七条：列出调用点（定义→调用者→入口），若确认不可达则整段删除，而不是改签名或分支。

### 验收标准

每处给出分类：**应保留**（有实际保护作用）/ **可清理**（确认不可达）/ **需改造**（当前写法会消掉未知语义）。清理后需对 `sellable_quantity` 在全仓 grep 并逐条分类。

### 边界

- 不得为了清理而引入新的语义漂移。
- 盘中禁止部署。

---

## R6 · 历史证据目录 6 个不完整（P3，取证完整性）—— 本轮分析完成（建议留待用户）

> 结论：6 个不完整日分两类——A 组（09-24/09-28/09-29，仅缺 session.json）与 B 组（10-08/10-09/10-16，缺 session.json 且 trades.json 三目录 sha 相同）。**2026-10-20 更正**：`trades.json` 是**会话级累计快照**（10-19 目录的 1,253 条覆盖 08-03~10-19），B 组 sha 相同是补做时重新导出同一累计快照，与 session.json 的 input_manifest 同属「最近一次运行」口径——历史交易数据未丢失，只是未按日冻结；索引按 trade id 去重，不影响聚合总量。真正按日冻结的只有 `decisions.json`。影响面：聚合总量不受影响，但「按目录日期分层的 trades 归因」不可用；属**取证可重现性**不足而非数据错误。建议证据导出改为按日期冻结；短期至少区分「文件存在」与「按日冻结」。

### 背景

累计索引的原始证据覆盖 27 个日期目录，其中 6 个标记 `complete=false`。本轮补做 10-16/10-09/10-08 时发现 `session.json` 无法回填。

### 已确认事实

- 不完整目录：`09-24`、`09-28`、`09-29`（缺 `session.json`），以及本轮补做的 `10-16`、`10-09`、`10-08`。
- 根因：`session.json` 的 `input_manifest` 是**「最近一次运行」口径**，补做时（10-19）只能取到 10-19 的 manifest，无法冻结历史日期的 manifest。
- 补做日期的 `decisions.json` 与 `trades.json` 完整且已校验（条数与服务器持久化 `entry_funnel.by_date[...].decision_count` 一致）。
- 累计索引：closed=391、eligible=168、`lot_accounting_matches_persisted_sells=true`、`hashes=true`。

### 未确认事项

1. 6 个不完整目录对累计索引结论的**实际影响范围**。
2. `input_manifest` 是否应该改为按日期持久化（而非「最近一次运行」），以避免未来补做时同样缺证据。

### 建议核查方法

- 列出这 6 个日期在索引中缺失的字段，评估哪些结论依赖这些字段。
- 评估 `input_manifest` 按日期持久化的改造代价。

### 验收标准

明确说明不完整目录的影响范围（是否影响 A1–A11 的结论），并给出是否改造 `input_manifest` 的建议。

### 边界

- 不完整目录在索引中已正确标记 `complete=false`，不影响既有结论的诚实性。

---

## R7 · X3 修复后的长期影响（观察项）—— 本轮分析完成

> 结论：扫描 27 个历史目录、共 4,881 条 exit/reduce，`raw_triggered_hunt_count > 0` 恒为 0。即「有触发但低分」的真实弱信号路径历史从未触发；实际弱信号退出走的是「无触发占位 0.0 → EXIT」分支（与 R3 联动）。补充：弱信号退出**路径整体**占全部卖出（去重后 657 笔）的 **54.5%**，是退出主路径——「0 条」仅指「有触发但低分」子分支。

### 背景

X3 修复后，弱信号退出路径在降载发生时整体失效（10-19 实测 220 → 0）。用户已裁决接受现状，但这改变了系统的退出构成，需要观察。

### 已确认事实

- 修复后退出路径只剩三条：time-stop、avoid 硬退出（`hard_exit_avoid_codes` 命中）、「有触发但分数低于阈值」的弱信号退出。
- 第三条在 10-19 的 220 条 exit 决策中**从未触发**（全部来自无触发分支的占位 0.0），即生产中该分支此前未被真实使用过。
- 10-19 当日 10 个 CLOSED lot 全部来自 time-stop（9 笔 `intraday_time_stop` + 1 笔 `intraday_exit_signal`）。

### 未确认事项

1. 修复后弱信号退出在**非降载**交易日是否仍能生效（需要降载少的日子）。
2. 「有触发但分数低」这条真实弱信号退出路径，历史上是否有过实例（需要回放历史决策）。

### 建议核查方法

- 扫描历史决策快照，统计 `final_action in (exit, reduce)` 且 `raw_triggered_hunt_count > 0` 的条数。
- 观察后续若干交易日的退出构成变化。

### 验收标准

给出「有触发但分数低」路径的历史使用次数；若为 0，说明该分支同样从未生效，需与 R3 一并评估退出机制的整体设计。

### 边界

- 不修改生产参数。

---

## R8 · tail replay 脚本未同步新参数（P3，工具一致性）—— 本轮已修复 ✅

> 结论：tail 回放脚本调用 `aggregate_signals` 未传 `unevaluated_hunt_codes`，与生产分叉。已从快照 extra 的 `hunt_missing_data` 提取等效集合补传；回放仍为 `OBSERVATIONAL_ONLY`，`py_compile` 通过。

### 背景

X3 为 `aggregate_signals` 新增了 `unevaluated_hunt_codes` 入参，为 `evaluate_symbol_strategies` 新增了 `expected_strategy_codes`。四个测试文件与 tail 回放脚本均未传新参数（因此行为不变），但这意味着**回放结果与生产行为不一致**。

### 已确认事实

- `.agents/skills/q-hunter-postmarket-review/scripts/postmarket_tail_replay.py:1074` 调用 `aggregate_signals`，未传 `unevaluated_hunt_codes`。
- 未传时默认空集合，回放**不会**抑制弱信号退出，而生产**会**抑制（当存在未评估策略时）。
- 该脚本是「非收敛裁决主线 + 阈值反事实重放挂靠」的只读工具，历史结论均标注 `OBSERVATIONAL_ONLY`。

### 未确认事项

1. 回放场景下是否存在「未评估策略」的概念（回放是离线全量计算，策略不会因降载被剖除）。
2. 若不存在，则回放与生产的差异仅在于「生产受降载影响而回放不受」，这属于**真实差异**而非 bug。

### 建议核查方法

- 确认回放脚本是否模拟降载（若不模拟，则无需传该参数，只需在文档中说明差异）。
- 若回放确实需要模拟降载场景，则需同步参数并说明口径。

### 验收标准

明确回放与生产在这条路径上的口径差异是否需要在工具文档中显式声明。

### 边界

- 不改变回放脚本的 `OBSERVATIONAL_ONLY` 定位。

---

## 附：本轮已完成、无需重复核查的事项

| 项 | 状态 | 依据 |
|---|---|---|
| X1 bridge 盘中故障 09:31–09:45 | 用户确认根因已解决 | 用户 2026-10-19 答复 |
| X4 当日 `daily_bars` 全部走 Sina 兜底 | 用户确认符合预期 | 用户 2026-10-19 答复 |
| X2 time-stop 跳过日志文案 | 已修复并部署 | `paper_trading_intraday.py:2063` |
| X3 评估不完整不得派发弱信号退出 | 已修复并部署 | 方案 §3.7、`signal_aggregator.py:700-707` |
| 10-15 X2/X3 两个 P0 缺陷 | 10-19 生产验收通过 | `postmarket-verification-20261019.md` |
| 10-15 执行缺口（8 只到期持仓） | 10-16 全部正常卖出 | `postmarket-verification-20261016.md` |
| 累计索引重建 | closed=391、eligible=168 | `index.json` 读回校验 |

---

## R9 · 全部卖出决策不再带 `final_action=exit/reduce`（P1，可验证性/语义标注）—— 2026-10-20新增并裁决路径b；10-26已验证运行分支

> 结论：X3 修复（`6c61b8e`）首个生效日（10-20）起，time-stop 与 avoid 触发的卖出派单被合并进 `hold` / `block_new_entry` 行，当日 10 笔卖单对应 **0 条** `final_action∈{exit,reduce}` 行，A2x 因此空集 PASS。**裁决（2026-10-20 晚，用户授权自主选择推荐项）：采纳路径 b** —— `close_exit_dispatch` 在真实下单（ordered/submission_unknown）落在非 exit/reduce 行时改写该行 `final_action` 并链接卖单，dispatch 记录 `original_final_action`；blocked outcome 不改写；仍按精确 decision_time 命中（10-12 错链防护不变）。已实现并验证（`replay/r9-exit-dispatch-verify.py` 四场景 + 断言全过、全量 pytest 685 passed），当时未部署，10-23真实time-stop决策已能读回原HOLD改写EXIT的该分支；不再列作当前未部署。检查侧防空集已同步落地（A2x 反向追溯，10-20/10-19 回放均 PASS）。

### 背景

10-20 是 X3 修复（`signal_aggregator.py` 无触发分支在存在未评估策略时降级 HOLD）首个完整生效日。当日 10 笔卖单全部成交，但检查脚本 A2x 报 `exit/reduce=0`。

### 已确认事实

- 当日 `decisions.json` 20,702 条，`final_action` 分布：`hold=13051`、`block_new_entry=5015`、`open=2378`、`add=258`，**exit/reduce=0**。
- 当日真实卖出 10 笔（9 笔 `intraday_time_stop` + 1 笔 `intraday_exit_signal`，全部 filled）。
- 228 条决策带 `detail.dispatch.action="exit"`；其中带 `trade_id` 的覆盖全部 10 个卖单 id（15563–15571、15581）。
- 当日 `linked_trade_id` 非空的决策 10 条，全部为 open+buy（8 filled + 2 expired）；**10 笔卖单无一被链接**。
- 对照 10-19（X3 未生效）：`exit=220`，其中 10 条带 `linked_trade_id`（即当日 10 笔卖单）。
- 机制（逐段确认）：
  - `app/domain/strategies/signal_aggregator.py:694-718`：`has_position` 且 `missing_data_hunts ∪ unevaluated_hunt_codes` 非空 → `verdict=HOLD`。
  - `app/services/paper_trading_intraday.py:1917-1928`：`verdict==BLOCK_NEW_ENTRY 且 avoid_hits` 的持仓进入 `state.exit_signals`（10-20 的 `002531` 即 `liquidity_toxicity_alert`）；`:1971-1977`：time-stop 命中持仓补入 `exit_signals`。
  - `:2056-2242`：卖出循环照常下单后调 `_close_intraday_sell_dispatch(..., action="exit", ...)`。
  - `app/services/paper_trading_helpers.py:1546-1571`：`close_exit_dispatch` 按精确 `decision_time` 查已存在行；该行 `final_action ∉ {exit,reduce}` 时 `link_id=None`，且只 merge `dispatch`（`final_action` 传 None）；仅当该 decision_time 无任何行时才新建 exit/reduce 行。
- 方案 §8.4（`paper-trading-order-behavior-correction-plan-20260831.md:938`）明文规定「只按精确 `decision_time` 链接到 `final_action` 为 exit/reduce 的行」——该前提在 X3 修复后于 time-stop / avoid 退出路径上不再成立。
- 当日 `load_shed_applied=false`、`disabled_data_lanes=[]`，未评估集合全部来自 MISSING_DATA（`announcement_event` 11,949 条为首），不是降载。

### 未确认事项

1. 三条修复路径的副作用均未评估：(a) 让 aggregator 对 time-stop 命中项仍返回 EXIT；(b) 让 `close_exit_dispatch` 在真实下单（outcome=ordered/submission_unknown）时把该行 `final_action` 改写为 exit/reduce；(c) 只扩展检查脚本口径（A2x 改读 `detail.dispatch.action`），不动生产。
2. 修复是否会重新引入 10-19 的「占位 0.0 → EXIT」误卖（X3 修复的初衷）。
3. avoid 触发卖出（`BLOCK_NEW_ENTRY + avoid_hits` 且 `avoid_policy=block_only`）在语义上是否应为 exit 行——该路径在 10-19 之前即无 exit 标签，属既有行为而非本轮新增。
4. `linked_trade_id` 失效是否影响 A6 以外的审计用途。A6 当日 PASS 是因为它读成交内嵌 `decision_snapshot.detail.time_stop`（`postmarket_check.py:189-215`），不依赖 `linked_trade_id`。

### 建议核查方法

- 先确认「退出决策必须有 exit/reduce 行」这一契约是否仍成立；若不成立，更新 §8.4 并说明新契约。
- 若选 (b)，需评估改写 `final_action` 是否影响去重、归因、cooldown、`close_exit_dispatch` 的后续调用与 §5.3 的静默失败判定。
- 用 10-19 与 10-20 两日真实决策做前后对照重放，确认无新增误卖。

### 验收标准

给出明确契约：卖出派单必须能在决策层被唯一追溯（`final_action` 或 `detail.dispatch.action` 二者之一，且写入方与校验方一致），并给出 A2x 在「有卖出、无 exit 行」时不得判 PASS 的规则。

### 边界

- 不得为通过检查而放宽静默失败定义。
- 盘中禁止部署；任何改动先更新方案文档再实现。
