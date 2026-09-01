---
name: q-hunter-postmarket-review
description: q-hunter 模拟盘 P0 结构修正（2026-09-01 上线）后的盘后验证与调参推进。当用户在交易日收盘后（15:00 后）说"盘后验证"、"执行盘后验证"、"P0 验证"、"上线验证"、"验证今天运行情况"、"调参分析"、"§8 六问"，或要求检查 q-hunter 模拟盘的 mutex 独立族、槽位硬门、派单收口、归因、交易日 time-stop 运行情况时使用此 skill。覆盖遗留点 A（V5 score 审计活体、V12 首个自然 OPEN/ADD 收口、槽位自愈、§6 运行计数守恒）与遗留点 C（§8 六问数据采集与调参建议，只分析不自动调参）。
agent_created: true
---

# q-hunter 模拟盘盘后验证与调参推进

## 背景与目标

q-hunter 模拟盘于 2026-09-01 部署 P0 结构修正（实施计划：仓库 `docs/harness/paper-trading-order-behavior-correction-plan-20260831.md`，部署镜像 `q-hunter:20260901-163017-14b3645`，对应提交 `a7e54ee`）。本 skill 在每个交易日收盘后（15:00 之后，建议 15:30+）执行：

1. **Phase 1 — P0 上线验证**（遗留点 A）：验证当日新数据中修正是否按设计生效；
2. **Phase 2 — 调参数据采集**（遗留点 C / 计划 §8 六问）：采集归因/派单/持有期数据，产出调参建议；
3. **Phase 3 — 报告与记录**：结构化验证报告 + 计划文档变更记录 + 工作日志。

## 硬约束

- **只读验证**：不修改 session 配置、持仓、参数、归因数据；不调用 rebuild / backfill 接口（除非验证发现 P0 静默失败需要回滚）。
- **P0 静默失败立即升级**：当日出现 `final_action ∈ {open, add}` 的决策既无 linked trade 又无 `dispatch.outcome` 阻断原因 → 停止后续分析，向用户报告并建议按计划 §7 回滚；不得当作普通观察项。
- 未收盘（15:00 前）不执行；非交易日执行会因无当日数据而全部 SKIP（属正常，提示用户即可）。
- 归因中 08-12 之前历史记录的 unattributed（`no_fifo_buy_lots` / `no_triggered_hunt`）是已知正常现象（决策快照覆盖前），**不算回归**。
- 旧快照（08-31 及之前）中 ABR `score_method=unknown` 是"不回写历史"的正确行为，只验证当日新快照。

## 环境常量

- qh App API：`http://192.168.100.2:44000`（局域网，Docker 容器 `q_hunter_app`）
- 活跃 session：**必须动态发现**（`GET /api/paper-trading/sessions` 取 `status=active`），不得盲写历史 id
- 模拟盘组：group 4（激进型主策略组，`max_positions=10`，`open_threshold=0.52`）
- 三个 ABR 互斥策略：`impact_sweep_recovery` / `liquidity_crash_recovery` / `intraday_execution_follow`，`mutex_group=abr_tick`
- 工作目录：q-hunter 仓库根（验证报告与文档更新写在仓库内）

## Phase 0 — 前置发现

1. 确认服务可达：`GET /health`。
2. 发现活跃 session 并读取其 `input_manifest`（含运行计数器）。
3. 运行自动化检查脚本（推荐，stdlib-only 无依赖）：

```bash
python scripts/postmarket_check.py --date YYYY-MM-DD
# 可选: --base-url http://192.168.100.2:44000 --session-id <id>
```

脚本输出各项 PASS / FAIL / WARN / SKIP 与证据。脚本异常时按 `references/api-cheatsheet.md` 的人工步骤兜底。

## Phase 1 — P0 上线验证（遗留点 A，按序执行）

### A1 · V5 score 审计活体

- 取当日买单的 `decision_snapshot.detail`。
- 通过标准：三 ABR 的 `score_method_classes` 均为 `rule_based`；`score_method_unknown_count=0`；`score_method_audit_ok=true`；`input_manifest` 中 `score_audit.unknown_triggered=0`。

### A2 · V12 首个自然 OPEN/ADD 收口

- 当日每个 `final_action ∈ {open, add}` 的决策：linked trade 存在 **或** `detail.dispatch.outcome` 为明确收口枚举之一（`ordered` / `submission_unknown` / `order_rejected` / `already_position` / `capacity_blocked` / `position_sync_failed` / `cooldown` / `open_order_exists` / `window_blocked` / `load_guard_blocked` / `price_invalid` / `cash_blocked` / `position_limit_blocked` / `order_service_no_result` / `order_gate_blocked` / `time_stop_exit` / `idempotent_replay`）。
- `input_manifest.entry_dispatch.pending_after_finalize = 0`。
- 守恒：`actionable = ordered + submission_unknown + Σ blocked.<reason>`。

### A3 · 槽位自愈

- 背景：09-01 收盘时 occupied=11 > max_positions=10（历史超限），硬门生效后新 OPEN 全部 `capacity_blocked` 直至持仓降至 ≤9。
- 检查：positions 数量；`input_manifest.entry_slot`：`query_ok=true`，`occupied ≤ max_positions`（当日卖出成交后应降回）。
- 若当日卖出失败导致全天 `capacity_blocked`：属 fail-safe 设计行为，不算验证失败，但必须报告卖出失败根因（查当日卖单 order_status / bridge 日志）。

### A4 · §6 运行计数守恒

- `signal_ensemble.raw_triggered = independent_triggered + mutex_suppressed`
- `entry_slot.occupied = |position_symbols ∪ open_or_uncertain_buy_symbols|`
- broker 查询失败时 `query_ok=false` 且 occupied 为 null（不得是健康空集合）。

### A5 · mutex 独立族语义

- 当日 ABR 同族多策略同时触发时：`raw_triggered_hunt_count > independent_triggered_hunt_count`，`mutex_suppressed_trigger_codes` 非空，`triggered_signal_families` 中 ABR 只算 `abr_tick` 一族。
- 仅 ABR 单族（independent=1）不得满足 `min_triggered_hunts_for_open=2` 开仓。

### A6 · 交易日 time stop

- 当日 time-stop 卖单决策 detail：`holding_trading_days`、`calendar_source`、`time_stop_calendar_status=available`、`coverage_complete=true`。
- 日历不可用必须 fail-closed（不退出）；若发现退化为自然日退出 → 阻断。

### 失败处理

任一 FAIL：先复核是否读数口径问题（字段缺失 vs 值错误）；确认后按计划 §5.3"失败即阻断"上报，附证据（trade id / snapshot 字段 / manifest 计数）。回滚路径见计划 §7（部署机执行 `deploy_remote.sh` 回滚 + 恢复 mutex live member 与 session snapshot）。

## Phase 2 — 调参数据采集（遗留点 C / §8 六问）

用当日 + 累计数据回答，**只产出建议，不自动调参**（计划 §8 明确：无数据不提前写死参数）：

1. **impact 资金/槽位占比**（问 1）：`strategy-attribution?dimension=entry_route` 与 `strategy_contribution`；对比 mutex 上线（09-02）前后 impact_sweep_recovery 占比（08-13 后曾达 75.8% 资金）。
2. **tail 阻断主因**（问 2）：当日 `tail_execution_continuation` 为 primary trigger 的决策中 `dispatch.outcome` blocked reason 分布（capacity / cooldown / window / cash / open_order / price_invalid）。
3. **分数-净收益单调性**（问 3）：`final_score` 或 `entry_thesis.weighted_contributions` 分桶 vs 当日净 PnL（`strategy-attribution/daily` 提供按日矩阵）。
4. **tail 预留槽位/现金必要性**（问 4）：依赖问 2 数据，累计 ≥5 个交易日再下结论。
5. **调参证据**（问 5）：impact 阈值（abr_min 0.58→0.68）/ 权重（1.2→0.6）/ 分数 sizing / repricing 是否有数据支持——依赖问 1/3。
6. **持有期结构变化**（问 6）：对比 08-03~09-01（自然日口径）与 09-02 后（交易日口径）的持有天数分布、换手率、净收益。

数据积累不足时明确说"数据不足，预计还需 N 个交易日"，不硬给结论。

## Phase 3 — 报告与记录

1. 验证报告写入 `docs/harness/postmarket-verification-YYYYMMDD.md`，遵循项目输出基线：**结论先行 + 证据表格 + 端到端验证**。
2. 追加计划文档 `docs/harness/paper-trading-order-behavior-correction-plan-20260831.md` §10 变更记录表一行（当日验证结果摘要）。
3. 追加 `.workbuddy/memory/YYYY-MM-DD.md` 工作日志；§8 六问产生新结论时同步更新报告"调参建议"章节。

## 参考资源

- `references/api-cheatsheet.md` — qh API 端点、curl 命令、响应结构、字段语义（2026-09-01 线上实测）。
- `scripts/postmarket_check.py` — Phase 0/1 自动化检查脚本（Python stdlib-only）。
- 权威文档：仓库内 `docs/harness/paper-trading-order-behavior-correction-plan-20260831.md`（验收矩阵 §5、失败即阻断 §5.3、回滚 §7、上线后分析 §8）。
