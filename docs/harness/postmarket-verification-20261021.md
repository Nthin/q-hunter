# 2026-10-21 盘后验证（session 5，补做于 2026-10-22）

这是补做，不是当日冻结。10-22 17:05 CST 之后才导出。`entry_funnel.latest`、`entry_slot`、`minute_bars_cache`、`intraday_perf` 和权益都已经是 10-22 的最近一次运行，**不能当成 10-21 收盘状态**。10-21 的分钟线缓存回显已经丢失；10-21 盘中巡检表仍以方案 §3.8 已记录的三行为准。

决策和成交是持久状态，可以核。脚本汇总 **PASS=24 / FAIL=0 / WARN=2 / SKIP=0**。两个 WARN：一个是历来的风险预算接线未验证；另一个是 A9「manifest 缺少目标交易日的持久化 funnel」，补做时点的预期结果，不是 10-21 生产故障。脚本对 A3/A4/A7/E1 读的是实时会话，这几项的通过不能记入 10-21。

本轮不重开六问，未改参数、未部署、未迁移。

## 哪些检查有效

| 检查 | 能否代表 10-21 | 结果 |
|---|---|---|
| A1 / A2 / A2x / A5 / A8 / A10 | 能。输入是当日完整决策和仍在的成交 | PASS |
| A6 卖单快照 | 能。time-stop 字段在卖单自己的快照里 | PASS，6 笔 time-stop 字段异常=0 |
| A6 日历、A3/A4 槽位、A7、E1 | 不能。读的是 10-22 实时 manifest | 脚本 PASS，不采用 |
| A9 | 不能用 `latest` | WARN，符合补做规则，不改脚本 |
| A11 | 累计索引，不是单日状态 | PASS |

用仍保存在会话里的 `entry_funnel.by_date["2026-10-21"]` 交叉核对：`decision_count=24187` 与导出条数一致，`actionable_count=4554` 与 A2 一致，`ordered_count=11` 与 A2 的 ordered 一致。`unique_opportunity` 未由检查脚本重算，不另报通过。

## 决策路径证据

- 决策 24,187 条。open/add=4,554：`capacity_blocked=3530`、`cooldown=938`、`window_blocked=75`、`ordered=11`。静默失败=0，错误链接=0。
- exit/reduce=8，全部 `ordered`。当日卖单 8 笔，A2x 无可追溯缺口。
- ABR 非 `rule_based`=0，`unknown`=0。4,554 条 actionable 全是 `gen-0001-7c1c862d6bcdde9c`。
- filled=15，全部 `fee_status=actual`。8 个 CLOSED 卖单全部 `full_lifecycle`。

8 笔卖单的改写：

| 卖单 | 标的 | 触发 | 决策 | original_final_action |
|---|---|---|---|---|
| 15583–15588 | 000519 / 002466 / 000912 / 600227 / 600996 / 600558 | time-stop | 2674144–2674148、2674151 | hold |
| 15597 | 002134 | avoid：`liquidity_toxicity_alert` | 2676420 | block_new_entry |
| 15600 | 603067 | avoid：`liquidity_toxicity_alert` | 2677866 | block_new_entry |

这是 O4 的首个真实卖单日。time-stop 和 avoid 都改写成 exit 并链接到卖单。没有「不该下单却被改写并链接」的 blocked 样本。10-22 再确认了 7 笔，O4 结案。

当日没有「未评估集合为空、原始触发=0、得分 0.0」的占位退出。6 笔 time-stop 的聚合原因是评估不完整、弱信号不适用，随后因真实下单从 hold 改写。2 笔是 avoid，不是占位分。O2 的误卖条件在 10-21 没有出现；它出现在 10-22。

`hunt_missing_data` 里 `announcement_event` 为 4,909，低于 10-20 的约 11,949。未评估集合非空的决策行 2,764/24,187（11.4%）。集合收窄了，但没有收成空。

`primary=tail` 的 open/add = 0。

## 成交

19 笔委托：11 buy（7 filled + 3 expired + 1 cancelled）+ 8 sell filled。

索引 FIFO 净额合计 **+591.50**，8/8 为生产 `full_lifecycle`：

| 卖单 | 标的 | 净额 | 入场 |
|---|---|---|---|
| 15583 | 000519 | -28.32 | impact，15578 |
| 15584 | 002466 | +49.00 | impact，15577 |
| 15585 | 000912 | +0.64 | impact，15579 |
| 15586 | 600227 | +49.26 | impact，15574 |
| 15587 | 600996 | +136.94 | impact，15575 |
| 15588 | 600558 | +120.12 | impact，15576 |
| 15597 | 002134 | -28.62 | dragon_tiger，15572 |
| 15600 | 603067 | +292.48 | dragon_tiger，15573 |

6 笔 time-stop 的卖单快照指向 10-20 入场，`holding_trading_days=1`、`effective_horizon_days=1`、`calendar_source=gm_provider`。

## 证据边界

- 决策文件 SHA-256：`6735ff28c6be97f5cc51cc7c5a3cd87e31f72419df21d015b8e7f214231dfb0a`。
- 目录里的 `session.json` 是 10-22 采集时的实时会话。索引把该日标成文件齐全，只表示三个文件都在，不表示 10-21 的 manifest 被冻结过。
- 10-21 的 `minute_bars_cache` / `intraday_perf` 无法从当前 API 恢复。缓存未生效的现场表已在方案 §3.8，10-22 最后一 tick 仍是同一失败签名。
