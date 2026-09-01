# P0 结构修正落地复核与遗留优化点分析（2026-09-01）

> 复核对象：`docs/harness/paper-trading-order-behavior-correction-plan-20260831.md`（T1~T7）
> 复核方式：qh 新进程 API 真实读回 + 本地代码核对，全部证据来自 2026-09-01 16:30 部署后的线上状态
> 关联分析：`docs/trade-history/委托数据深度分析报告-20260831.md`

## 0. 结论

1. **T1~T7 全部落地并部署生效**。线上镜像 `q-hunter:20260901-163017-14b3645`（含全部七轮复评修复，对应本地提交 `a7e54ee`），验收矩阵 V1~V4、V6~V11 已通过；V5 活体确认与 V12 首个自然 OPEN/ADD 读回按计划 §5.2 于下一交易日继续，**不属于部署阻塞项**。
2. **归因修复效果显著**：784 行重建立即守恒（gross/net delta=0），三种 dimension 可复算；unattributed 从"100%（¥10,045.81 全部）"降至 336 笔（¥4,448，占 gross 37.1%），且每一笔均有持久化原因（246 笔 `no_fifo_buy_lots` + 90 笔 `no_triggered_hunt`），符合"只记原因、不猜测"的冻结语义。
3. **当前唯一运行时注意事项**：occupied=11 > max_positions=10（历史超限遗留），硬门生效后所有新 OPEN 将 `capacity_blocked` 直至持仓降回 ≤9；明晨 09:30 时段卖出先于 09:35 买入执行，预计自愈。
4. **遗留点分三类**：A（下一交易日待验证）、B（工程可观测性小改进，建议尽快做）、C（计划明确推迟的行为调参项，等新数据）。

## 1. 复核证据表（V1~V12）

| ID | 验收项 | 复核方法 | 结果 |
|---|---|---|---|
| V1 | 新进程 | `/health` + API 特征面 | ✅ ok；mutex 字段/新端点仅存在于修正代码，证明镜像含 T1~T6 |
| V2 | live mutex | `GET /api/strategy-groups/4` | ✅ 三 ABR 均 `abr_tick`，其余 15 成员 mutex=null 未变 |
| V3 | frozen mutex | `GET /api/paper-trading/sessions/5` | ✅ 冻结 members 三 ABR=`abr_tick`；`abr_mutex_v1` 回执 16:22:02 |
| V4 | 独立族 | 重建后真实 09-01 决策读回 | ✅ 3 原始触发（2×ABR+sector_leader_diffusion）→ 2 独立族；ABR 双策略合并为 `abr_tick` 一族，入选 impact_sweep_recovery |
| V5 | score 审计 | 重放验收 + 旧快照保留原值 | ✅（重放）08-31 重放 unknown=0；旧快照 `unknown:2` 为"不回写历史"的正确行为；**新决策活体确认待下一交易日** |
| V6 | 槽位重放 | 08-07 时序重放（T7 验收） | ✅ 第 11/12 笔 `capacity_blocked`，occupied 最大=10 |
| V7 | 当前槽位 | positions + 在途买单 | ✅ 11 持仓 + 0 在途/不确定买单；query_ok=true |
| V8 | 交易日周期 | 重放验收（T7） | ✅ 周五→周一 holding=1；calendar source/coverage 可读回 |
| V9 | 归因 dry-run | receipt + coverage 字段 | ✅ 权重和=1；gross/net delta=0 |
| V10 | 归因 apply | `?dimension=` 三维 + 回执 | ✅ 784 行；`abr_tick` 族聚合 283 笔；`attribution_v2` 回执含 row_count+coverage |
| V11 | entry thesis | trade API 读回 | ✅ primary/families/horizon/unit 完整（V4 同源证据） |
| V12 | 静默失败守恒 | — | ⏳ 按 §5.2 待下一交易日首个自然 OPEN/ADD |

补充：`POST .../backfill-active-session-mutex-groups` 与 `POST .../strategy-attribution/rebuild` 两个新端点均在线上镜像注册（GET 返回 405）。

## 2. 遗留点 A · 下一交易日（09-02）待活体验证

1. **V5 活体**：新决策快照中三 ABR `score_method=rule_based`、`score_method_unknown_codes` 为空、`score_method_audit_ok=true`。
2. **V12 / §5.2 首个自然 OPEN/ADD**：读回 `extra.dispatch.outcome`、occupied before/after、linked trade、entry thesis、attribution rows。若出现"OPEN/ADD 无 linked trade 且无 outcome"→ P0 静默失败，立即回滚/修复。
3. **槽位自愈观察**：occupied=11 → 明晨卖出释放槽位后，09:35 起新 OPEN 应看到 `occupied_before < 10`；若当日卖出全部失败，则全天新开仓 `capacity_blocked`（fail-safe，符合设计，但需知悉不是 bug）。
4. **运行计数首写**：`entry_dispatch.*`、`entry_slot.*`、`signal_ensemble.*`、`score_audit.*`、`time_stop.*` 将首次写入 daily perf / intraday manifest，检查守恒关系（§6）成立。

## 3. 遗留点 B · 工程可观测性（小成本，建议尽快）

| # | 问题 | 建议 |
|---|---|---|
| B1 | `/health` 只返回 `{"status":"ok"}`，不含版本；镜像 tag sha（14b3645）≠ 修正提交（a7e54ee），因为部署打包自工作区、tag 取构建时 HEAD。本次复核只能靠 API 特征面间接证明镜像内容 | `/health` 或新增 `/version` 暴露 git sha + 构建时间（Docker build arg 注入），彻底消除"线上跑的哪份代码"歧义 |
| B2 | 本机 `ssh qh` 不可解析、192.168.100.2:22 拒绝连接，实际部署通道未文档化 | 将 REMOTE_HOST 实际值/SSH 端口写入 ops 文档；否则换机后无法部署/回滚 |
| B3 | unattributed 336 笔（¥4,448）全部为决策快照覆盖前（08-12 之前）的历史记录，已按"只记原因"处理，**无需修复**；但报表上占 gross 37.1% 易被误读为回归 | 归因 API/报表按日期分段展示 unattributed（如标注"08-12 前无决策快照覆盖"），或提供 `since` 参数 |
| B4 | 08-11~08-13 日快照 portfolio_value 300K~587K 的估值异常（原分析 §2 发现）不属本轮范围，历史数据质量问题仍在 | 低优先级：修正历史快照估值或在其上标注数据质量标记，避免后续收益曲线复用失真 |

## 4. 遗留点 C · 计划明确推迟的行为调参项（等新数据，不预设参数）

计划 §1/§8 已明确本轮**不做**以下调整，上线后用新产生的可审计数据回答 §8 六问后再定：

1. **impact_sweep_recovery 阈值/权重**（原分析 P0-1：abr_min 0.58→0.68 或权重 1.2→0.6）——mutex 去重后先观察其资金/槽位占比是否仍异常（§8 问 1）；
2. **分数→仓位 sizing**（原 P1-1，PRD 30%~100% 映射从未实现）——先看分数与净收益单调性（§8 问 3）；
3. **max_positions 10→6-8 / 单票上限 0.18 金字塔**（原 P1-2）；
4. **tail_execution 激活与预留槽位/现金**（原 P1-3）——现在 dispatch.outcome 可以直接回答"tail 被阻断主因是 capacity/cooldown/window/cash/open order 哪个"（§8 问 2/4）；
5. **VWAP 卖出、60~120s 追价、0.3% 滑点、成本入阈值**（原 P1-4/P2）；
6. **time_stop 语义**：本轮保持 primary trigger 单策略 horizon（明确不采用 max/weighted）；注意 mutex 去重后 primary trigger 分布可能变化（如 sector_leader_diffusion 更易成为 primary，horizon=3），实际持有期结构会随之改变，属预期内（§8 问 6）。

## 5. 数据就绪度对照（§8 六问 → 现有 API）

| §8 问题 | 现状 |
|---|---|
| 1. impact 资金/槽位占比 | ✅ 已可答：`dimension=entry_route/strategy_contribution` + entry thesis |
| 2. tail 阻断主因 | ✅ 部署后即可答：`dispatch.outcome` 按 reason 计数 |
| 3. 分数-净收益单调性 | ⏳ 需新交易日积累带 entry_thesis 的成交 |
| 4. tail 预留槽位/现金必要性 | ⏳ 依赖问 2 数据 |
| 5. 阈值/权重/sizing/repricing 调整证据 | ⏳ 依赖问 1/3 数据 |
| 6. 交易日 horizon 后的持有期/换手/净收益变化 | ⏳ 需对比 08-03~09-01（自然日）与 09-02 后（交易日）两段 |
