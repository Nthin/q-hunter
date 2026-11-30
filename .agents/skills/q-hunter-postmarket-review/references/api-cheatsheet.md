# qh App API 速查（2026-09-01 线上实测）

Base URL：`http://192.168.100.2:44000`（下文 `{S}` = 活跃 session id，`{G}` = 模拟盘组 id，当前为 4）。若本机不在该局域网，先用 `ssh -f -N -L 44000:127.0.0.1:44000 qh`，再访问 `http://127.0.0.1:44000`。

## 1. 基础

| 用途 | 请求 | 说明 |
|---|---|---|
| 健康 | `GET /health` | 返回 `{"status":"ok"}`；不含版本信息（已知遗留 B1） |
| session 列表 | `GET /api/paper-trading/sessions` | `{items,total}`；取 `status=="active"` |
| session 详情 | `GET /api/paper-trading/sessions/{S}` | 含 `group_snapshot`（冻结成员+mutex）、`input_manifest`（运行计数器+migrations 回执）、`status` |

## 2. 交易与决策快照

| 用途 | 请求 | 说明 |
|---|---|---|
| 全量交易 | `GET /api/paper-trading/sessions/{S}/trades` | `{items,total}`，按 created_at 倒序；**无日期过滤参数**，按创建时间的 CST 日期与当日 SQL 切片逐单核对。累计 DTO 不是当日冻结件，也不含撤单受理与成交时冻结均价的完整原始字段 |
| 完整决策 | 当前无列表 API | 用 `scripts/export_decision_snapshots.py` 在 `q_hunter_app` 容器内只读导出 `decision_snapshots`，必须包含 `linked_trade_id=NULL` |
| 持仓 | `GET /api/paper-trading/sessions/{S}/positions` | `{items}` 或数组；数 distinct symbol |
| 日快照 | `GET /api/paper-trading/sessions/{S}/snapshots` | `{items,total}`；DTO 不含 extra/metrics |

按日只读导出 `daily-freeze.json` 补充：同日订单的原始 `extra`（排队、撤单受理时间/状态、冻结成本）、全决策动作计数、日期匹配的日末资金/持仓，以及截至日末全生命周期卖单的精简成本凭据。后者只用于与累计 DTO 核账，不补齐旧日缺失的冻结件或决策。滚动 manifest 只有采集/完成时点与目标日相符才用于当日判定；自带交易日的 funnel 单独核对。

Trade DTO 关键字段：`id, symbol, direction(buy/sell), order_status, submitted_at, filled_at, idempotency_key, gross_pnl, net_pnl, trigger_strategy_code, decision_snapshot`。

`decision_snapshot` 由 `DecisionSnapshot` 构造，其中顶层保存决策主字段、`detail = DecisionSnapshot.extra`：

```text
final_action                        # 顶层：open/add/hold/exit/...
final_score, reason_summary          # 顶层
detail.raw_triggered_hunt_count     # mutex 去重前原始触发数
detail.independent_triggered_hunt_count  # 独立信号族数（新代码字段）
detail.triggered_signal_families    # 如 ["abr_tick","sector_leader_diffusion"]
detail.selected_trigger_by_family   # 如 {"abr_tick":"impact_sweep_recovery",...}
detail.mutex_suppressed_trigger_codes   # 被同族淘汰的策略
detail.weighted_contributions       # {strategy_code: score×weight}
detail.score_methods, detail.score_method_classes   # code→class 映射
detail.score_method_class_counts, detail.score_method_mixed
detail.score_method_unknown_codes, detail.score_method_unknown_count
detail.score_method_audit_ok        # unknown=0 时为 true
detail.dispatch                     # 派单收口（新订单）：version/outcome/action/decision_time/
                                    # resolved_at/occupied_before/occupied_after/occupied_symbols/
                                    # max_positions/open_or_uncertain_buy_symbols/trade_id/
                                    # order_status/price/quantity/reason_detail
detail.entry_thesis                 # version/primary_trigger/raw_trigger_codes/
                                    # independent_signal_families/selected_trigger_by_family/
                                    # weighted_contributions/strategy_horizons/
                                    # holding_day_unit="trading_day"/effective_horizon_days/
                                    # effective_horizon_source
hunt_signals[], avoid_hits[]        # 逐策略信号明细
```

注意：旧快照（08-31 及之前）没有 `dispatch` / 独立族字段；`unknown` 分类保留为历史原值。

## 3. 归因

| 用途 | 请求 | 说明 |
|---|---|---|
| 策略归因 KPI | `GET /api/paper-trading/sessions/{S}/strategy-attribution?dimension={dim}` | dim ∈ `strategy_contribution`（默认）/ `signal_family` / `entry_route` |
| 按日矩阵 | `GET /api/paper-trading/sessions/{S}/strategy-attribution/daily` | `[trade_date × strategy_code]` 堆叠柱图数据 |
| 归因重建 | `POST /api/paper-trading/sessions/{S}/strategy-attribution/rebuild?dry_run=true` | **验证时禁止调用**（只读约束） |

响应结构：`{session_id, attribution_method:"score_weighted", dimension, rows[], coverage{}}`。

`coverage`：`attributed_trade_count / unattributed_trade_count / unattributed_reasons{}` / `gross_pnl_source_total / attributed_total / delta` / `net_pnl_*` 同构。守恒要求 delta=0。

rows 每行：`strategy_code, cumulative_gross_pnl, cumulative_net_pnl, trade_count, win_rate, avg_profit, avg_loss, max_single_gain, max_single_loss, sharpe`。

已知基线（08-03~09-01 累计）：gross 总额 ¥11,985.81；unattributed 336 笔（¥4,448，37.1%），原因 `no_fifo_buy_lots` 246 + `no_triggered_hunt` 90，全部为 08-12 决策快照覆盖前历史；`abr_tick` 族聚合 283 笔。

## 4. 运行计数器（input_manifest）

`GET /api/paper-trading/sessions/{S}` → `input_manifest`：

```text
input_manifest.entry_dispatch        # 最近一次 tick/day finalize 的 DispatchCounters：
                                     #   actionable / ordered / submission_unknown /
                                     #   blocked{reason: count} / pending_after_finalize / ordered_unlinked
input_manifest.entry_slot            # 状态 gauge：positions / open_or_uncertain_buy_symbols /
                                     #   occupied / max_positions / query_ok / failed_stage / failed_at
input_manifest.signal_ensemble.*     # raw_triggered / independent_triggered / mutex_suppressed
input_manifest.score_audit.*         # unknown_triggered
input_manifest.time_stop_calendar_status / time_stop_calendar_source /
  time_stop_calendar_coverage_complete / time_stop_skipped_calendar_unavailable
input_manifest.migrations            # abr_mutex_v1 / attribution_v2 回执（含 coverage 守恒）
```

语义注意：`entry_dispatch` / `signal_ensemble` / `score_audit` 是**最近一次运行**的计数（每 tick finalize 重写），不是当日累计；守恒关系按单次运行校验。`entry_slot` 是最新状态 gauge。

## 5. 策略组（只读）

| 用途 | 请求 | 说明 |
|---|---|---|
| 组详情 | `GET /api/strategy-groups/{G}` | members 含 `mutex_group`（三 ABR 应为 `abr_tick`）、`weight` |
| mutex 回填 | `POST /api/strategy-groups/{G}/backfill-active-session-mutex-groups` | **验证时禁止调用** |

## 6. Profit Sweep（只读确认）

`GET /api/paper-trading/sweep/status`、`GET /api/paper-trading/sweep/ledger` —— 盘后验证时只读确认未受影响。2026-11-20 起 principal ¥200,000、high-water 以接口回显为准（11-20 为 213,026.03），累计已锁与已提现各 6,000、返投 6,000；不再用旧值 ¥100,000/¥113,026 作基线。

经济核对读取状态响应 `components.ledger.data`（不是顶层）：核 `status`、`observed_at`、台账是否存在，再对会话 `equity_metrics` 的本金、累计提现、返投、净提现、现金流调整后损益。缺项、源时点不符与数值为零分开；往日不从今天的 Sweep 接口补证。

## 7. 已知数据质量备注

- 08-11~08-13 日快照 `portfolio_value` 出现 300K~587K 异常（历史估值 bug，遗留 B4 未修）；收益曲线分析跳过或标注该窗口。
- 券商侧真相源：gm 终端导出 CSV（`docs/trade-history/`，GBK 编码，`clOrdId` 主键）；App 侧以 `PaperTrade` + `DecisionSnapshot` 为准。
