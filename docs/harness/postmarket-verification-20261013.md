# 2026-10-13 盘后验证（session 5，P0 后第二十一个完整交易日）

结构 **PASS=23 / FAIL=1 / WARN=1**。22,295 条决策中 588 个 OPEN/ADD 全部有合法收口，没有静默失败，也没有卖单错链。唯一 FAIL 是 A1：11 条决策的 `score_method=eastmoney_financial_event_v1` 仍被记成 `unknown`。这 11 条全部写于今日 15:36–16:00 的日级任务，早于 17:45 新镜像启动，所以只能证明旧进程的审计缺口仍留在今日证据里，不能证明新代码已经在生产决策路径生效。

本轮不重开六问，不提出参数候选。`primary=tail` 的可执行决策为 0，不满足 tail 专项重开条件。

## P0、风险与账户读回

| 检查 | 结果 | 当日原始证据 |
|---|---|---|
| A1 审计 | **FAIL** | 22,295 条决策；ABR 非 rule_based=0；unknown 合计=11，全部是 `announcement_event=eastmoney_financial_event_v1`，`audit_ok=false`。标的：`000601`、`600256`、`002322`、`600521`、`000989`、`000833`、`600176`、`000823`、`000811`、`001389`、`603826`。其中 `000601` 为 `block_new_entry`，其余为 `hold`，没有落在 OPEN/ADD。日级计数 `score_audit.unknown_triggered=11` 与全量决策一致；最近一次盘中 tick 的 manifest 值为 0，不能代替日级结论 |
| A2 全量派单 | PASS | open/add=588；cooldown=571、window_blocked=13、ordered=4；静默失败=0、错误链接=0、pending_after_finalize=0。最近一次运行 actionable=0，守恒成立 |
| A3/A4 槽位与计数 | PASS | occupied=5≤max=10；positions=5 ∪ open_or_uncertain=0；`query_ok=true`。最近一次运行 raw=52 = independent 31 + mutex 21 |
| A5 mutex | PASS | 未发现同族该压未压，也没有独立族低于对应门槛仍 OPEN/ADD |
| A6 time-stop | PASS | 日历 status=ok / gm_provider / coverage=true / skipped=false。真实 time-stop 卖单 1 笔（`001330` / `15488`）：`holding_trading_days=1`、`calendar_source=gm_provider`、`buy_date=2026-10-12`、`entry_buy_trade_id=15485`；API 展示的是 10-12 09:45 的 OPEN，与买单 `15485` 的入场时点一致 |
| A7 风险 | PASS + 声明 WARN | disabled；baseline=100,000、current=90,441.34、budget=0、triggered=false；`enforcement=not_verified`，声明不等于执行器已读取 |
| A8 费用 | PASS | 成交 8 笔全部 `actual`；4 笔成交卖单全部 `realized_fee_coverage=full_lifecycle` 且 net 有值。过期卖单 `15492` 为 `not_applicable`，net 为空 |
| A9 全局漏斗 | PASS | 持久化 OPEN/ADD×outcome 与决策重算一致，588/588；去重开仓机会 11/11 |
| A10 行为代际 | PASS | 588/588 均为 `gen-0001-7c1c862d6bcdde9c`，与 session 指纹一致 |
| A11 索引一致 | PASS | schema v4；closed=366、eligible=137；bucket_sum=quartile_sum=137；`lot_accounting=true`；`hashes=true` |
| 归因守恒 | PASS | gross delta=-2.27e-12、net delta=-4.55e-12。未归因 339，原因仍是历史无触发 90 + 无 FIFO 买批次 249 |
| E1 经济 | NOT_EVALUABLE | equity=90,441.34、cash=55,421.34、市值=35,020.00、浮盈 +435.00；未调整收益率 -9.56%。没有经济阈值，结构结果不能代替经济裁决 |
| Sweep | 正常 | 已结算 `2026-10-13`；principal=100,000、high-water=113,026.03、已扫出/已提现=6,000；pending/inflight=0；Phase 2 `ready_for_review`；请求门 blocked（`withdrawable_amount_empty`） |

## 今日交易与新增样本

9 笔委托：4 笔卖出成交、1 笔卖出过期、4 笔买入成交。

| 交易 | 标的 | 方向 | 状态 | 触发 | 毛利 | 净额 |
|---|---|---|---|---|---:|---:|
| 15488 | 001330 | sell | filled | intraday_time_stop | -22.00 | -36.98 |
| 15489 | 002636 | sell | filled | intraday_exit_signal | -543.00 | -555.49 |
| 15490 | 002212 | sell | filled | intraday_exit_signal | -88.00 | -102.88 |
| 15491 | 002733 | sell | filled | intraday_exit_signal | -771.00 | -785.62 |
| 15492 | 601929 | sell | expired | intraday_exit_signal | — | — |
| 15493 | 600693 | buy | filled | dragon_tiger | — | — |
| 15494 | 603533 | buy | filled | dragon_tiger | — | — |
| 15495 | 600127 | buy | filled | dragon_tiger | — | — |
| 15496 | 603200 | buy | filled | dragon_tiger | — | — |

四笔成交卖单毛利合计 -1,424.00、净额合计 -1,480.97，与当日归因各策略合计逐项一致。索引按 FIFO 实费拆成 4 个新闭环，费用来源都是生产 `full_lifecycle`。

收盘持仓 5 只：`600127`、`600693`、`601929`、`603200`、`603533`。`601929` 的退出单过期，仍在仓。

未归因从 338 增至 339，增量只在 `no_fifo_buy_lots`。当日归因里的未归因行是 1 笔、盈亏为 0；四笔有盈亏的卖单已经全部进入策略行。归因接口不返回未归因 trade id，因此不能把这 1 笔直接裁定为过期单 `15492`，只能确认它没有造成盈亏漏计。

## 部署时点与三项既有缺陷

评审时容器是 `q-hunter:20261013-172145-ad102ab`，启动于 `2026-10-13T09:45:32Z`（17:45 CST）。日级任务 `2026-10-13T07:36:00Z` 至 `08:00:33Z`（15:36–16:00 CST）已经结束，末次盘中 tick 是 `07:00:11Z`。今日决策和成交都写在重启之前。

| 项 | 今日能证明的事实 | 还不能证明的事实 |
|---|---|---|
| D1 审计分类 | 运行中的新进程把 `eastmoney_financial_event_v1` 读回为 `rule_based`。今日 11 条 unknown 是重启前写库的旧结果 | 重启后没有新的日级或盘中决策。分类修复还没有在真实新决策上生效 |
| D2 退出链接 | 今日 OPEN/ADD 没有卖单错链，A2/A6 通过。新进程的交易 API 对 `15488` 返回的是真实入场 OPEN（`entry_decision_id=2538282`，时点与买单 `15485` 一致），没有返回被污染的 `block_new_entry` | 重启前的旧写入仍在：决策 `2559796`（`001330`，`block_new_entry`）的 `linked_trade_id` 指向卖单 `15488`。这不是 OPEN/ADD，所以 A2 不报错，但历史错链没有迁移。`exit_trade_id` 不在该卖单读回的 time-stop 里，因为这段审计是旧进程写的；重启后没有新的 time-stop 写入，写路径尚未验收 |
| D3 RA 可用性 | 今日日级计数仍是 `ra.error=1`、`raw_rows=0`、`injected=0`；PF 则 `injected=15` | 日级请求发生在修复镜像启动前。新进程尚未实际拉取并注入 RA，不能把代码已部署当成数据源已恢复 |

这三项都不授权自动再部署、回填或改参数。下一次自然日级运行才是 D1/D3 的生产验收点；下一次真实 time-stop 成交才是 D2 写路径的验收点。

## 累计样本

| 指标 | 读回 |
|---|---:|
| 完整原始证据日 | 18，另有 3 个补录日 |
| 闭环 lot | 366 |
| 费用完整且有分数的 CLOSED | 137（历史恢复 58 + 生产 85） |
| 四分位 | 35 / 34 / 34 / 34 |
| 同代 / 元数据未知 / 跨代 | 91 / 46 / 0 |
| 未平仓 lot | 5 |
| 费用完整样本净额合计 | -13,548.68 |

数量继续高于旧样本门槛，但本轮没有方法修复后的复评、没有新的 tail 可执行机会，也没有预先登记的独立窗口终点，因此不重跑分数重抽样、参数网格或六问。

## 冻结与证据

- 原始目录：`docs/harness/postmarket-evidence/raw/20261013-session-5/`。`SHA256SUMS` 已落盘，`shasum -c` 全项通过。
- 决策：22,295 条，与 `entry_funnel.latest.decision_count` 一致，242,525,350 字节，SHA-256 `37a71f486203c8300e68dc2348fc1f627148b97656f93c434fe5b4d38dae54fb`。导出在远端压缩后传输，发布前核对了日期、session 和 `total=len(items)`。
- 累计索引：`docs/harness/postmarket-evidence/index.json` 已从全部原始证据重建并读回。费用恢复层仍是 `previously_verified_overlay`，58/58，文件哈希仍为 `f4fcb9343ae584ff180ee6947a7822e3c72daacbdde2448b3f1baeac917bf92f`。
- 检查原文：同目录 `postmarket-check.txt`。检查进程因存在 FAIL 返回非零，这是预期结果，不是导出或索引失败。

## 数据质量

- 日级耗时 1,473.3 秒。`daily_bars_sina_fallback=1359`，`daily_bars_stockdb_today_rows=0`，当日行情仍全部走 Sina 兜底，属于既有状态。
- 本轮只读 API 与容器内只读导出，没有修改 session、持仓、参数、归因或 Sweep，也没有调用重建、回填、结算或对账写接口。
