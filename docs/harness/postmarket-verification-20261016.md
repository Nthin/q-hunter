# 2026-10-16 盘后验证（session 5，P0 后第二十四个完整交易日 · 补做）

结构 **PASS=24 / FAIL=0 / WARN=2 / SKIP=0**。两个 WARN 分别是历史一致的 `risk_budget_enforcement=not_verified` 声明项，以及补做固有的 A9（`input_manifest.entry_funnel` 是「最近一次运行」口径，已滚动到 10-19，无法再冻结 10-16 的 `latest`）。

本日验证在 2026-10-19 盘后补做，完整决策快照（23,380 条）与 trades 由 qh 容器内按日期只读导出，条数与服务器持久化的 `entry_funnel.by_date["2026-10-16"].decision_count` 一致。

本轮不重开六问，不提出参数候选，不做任何写操作。

## P0、风险与账户读回

| 检查 | 结果 | 当日原始证据 |
|---|---|---|
| A1 审计 | PASS | 23,380 条决策；ABR 非 `rule_based`=0；`unknown` 合计=0、`audit_ok` 异常=0 |
| A2 开仓侧全量派单 | PASS | open/add=3,956：`capacity_blocked=3710`、`cooldown=169`、`window_blocked=63`、`ordered=11`、`cash_blocked=1`、`open_order_exists=1`、`load_guard_blocked=1`；静默失败=0、错误链接=0 |
| A2x 退出侧全量派单 | PASS | exit/reduce=124：`no_sellable_qty=114`、`ordered=9`、`open_order_exists=1`；未收口=0。这是**退出侧 `dispatch` 写入的首次可见日**（10-14 及以前 exit 决策无该字段） |
| A3/A4 槽位与计数 | PASS | `query_ok=true`、occupied=10=max、positions=10、`open_or_uncertain=0` |
| A5 mutex | PASS | 23,380 条快照无同族该压未压；无独立族低于门槛仍 OPEN/ADD |
| A6 time-stop | PASS | 日历 status=ok / `gm_provider` / coverage=true / skipped=false；8 笔 time-stop 卖单逐笔命中同 session/symbol 真实买单，`exit_trade_id` 等于自身 |
| A7 风险 | PASS + 声明 WARN | disabled；baseline=100,000、budget=0、triggered=false；`enforcement=not_verified` |
| A8 费用 | PASS | 20 笔成交全部 `fee_status=actual`；10 笔 CLOSED 全部 `production_full_lifecycle` |
| A9 全局漏斗 | **WARN（补做固有）** | manifest 已滚动到 10-19，本地无 10-16 的 `latest` 快照；用 `by_date["2026-10-16"]` 交叉核对 `decision_count=23380/23380`、`ordered_count=11`、`ordered_filled_count=10`、`ordered_filled_quantity=7600`，与 trades 一致 |
| A10 行为代际 | PASS | 3,956 条 actionable 全为 `gen-0001-7c1c862d6bcdde9c` |
| A11 索引一致 | PASS | schema v4；closed=391、eligible=168；bucket/quartile 守恒；`lot_accounting=true`、`hashes=true` |
| 归因守恒 | PASS | gross delta=0、net delta=-3.64e-12 |
| E1 经济 | NOT_EVALUABLE | 未配置经济阈值；补做时读回的权益是 10-19 的实时值，**不代表 10-16 收盘状态** |

## 当日成交与闭环

- 委托 21 笔：11 buy（10 filled + `#15532 600869` cancelled，`dragon_tiger`）、10 sell（8 笔 `intraday_time_stop` + 2 笔 `intraday_exit_signal`）。
- 10 个 CLOSED lot 全部 `production_full_lifecycle`：gross **-2,776.00**、净额 **-2,892.30**。入场全部来自 10-14 买入（`#15502–#15511`，`impact_sweep_recovery` 8 笔 + `dragon_tiger` 2 笔）。
- 8 笔 time-stop 卖单核验：`holding_trading_days=2`、`effective_horizon_days=1`、`effective_horizon_source=primary_trigger`、`entry_buy_trade_id` 命中同 symbol 真实买单、`exit_trade_id` 等于自身。持有 2 日 > 生效期限 1 日，属真实到期。
- **10-15 执行缺口的闭环证据**：这 8 只（000595、603867、600072、603859、600558、603668、002591、001386）正是 10-15 报告中 X2 记录的「368 条 `time_stop skipped` 覆盖的 8 个到期符号」。10-15 因「broker 查询失败被压成确认 0 可售」而未能卖出，10-16 按正常路径全部成交。延迟一日的机会成本不可评估。
- 当日新增 10 个 lot 入场（`#15533–#15542`，10-19 到期退出）。

## 证据限制

- `session.json` 无法回填：`input_manifest` 是「最近一次运行」口径，10-19 补做时只能取到 10-19 的 manifest。该目录在索引中标记 `complete=false`，与 09-24/09-28/09-29 同类。
- 容器日志已滚动（当前最早为 10-18 16:05），10-16 的盘中运行日志不可得；本日结论全部基于决策快照与成交记录，未使用日志证据。

## 专项触发判断

- tail：`primary=tail_execution_continuation` actionable = 0，问 2/4 维持条件性 `KEEP_CURRENT`。
- 问 1/3/5：本轮为补做，无方法修复、无实质新证据，维持 `NOT_READY_OR_CONFLICTING`。

## 结论与未实施项

1. 结构、风险、数据完整性全部通过，无静默失败、无错误链接。
2. 退出侧 `dispatch` 写入自本日可见，构成 10-15 X3 缺陷修复的早期证据（10-19 已作完整验收）。
3. 本轮未改生产代码、未部署、未迁移、未改参数。
