# 2026-10-22 盘后验证（session 5，P0 后第二十八个完整交易日）

结构检查 **PASS=25 / FAIL=0 / WARN=1 / SKIP=0**。唯一 WARN 仍是 `max_loss_budget=0` 下风险预算执行接线未验证。

**2026-10-26 复核订正**：原O2升级条件与用户10-20“维持弱信号退出”的裁决冲突，撤销其P0定性。保留当日真实决策/订单和10-22缓存尚未部署的事实；缓存修正到10-26已生效，不能沿用为当前未部署。旧generation相同只证明配置标签相同，不证明实现同质。以下检查次数保留当时执行结果，不冒充新规则复跑结果。

1. **O2原P0定性撤销**：非降载日出现 165 条占位分 0.0 的退出决策，打在当日买入、持有期未到、也没有 avoid/time-stop 的持仓上。全部被当日不可售或退出窗口拦住，**没有成交**。
2. **O1 升级为 P0**：10-21 已写好的进程级分钟线缓存没有部署。最后一笔行情的缓存命中仍是 0，回显仍是旧字段形态。

O4 退出派单改写在 10-21 和今日都成立，本项结案。本轮不重开六问，不提出参数候选，未改生产代码、未部署、未迁移、未改参数。

10-21 当天没有做盘后冻结，本轮补做。见 `postmarket-verification-20261021.md`。补做不能恢复 10-21 收盘时的运行态回显。

## 部署与运行版本

| 项 | 值 |
|---|---|
| 运行镜像 | `q-hunter:20261020-181538-9d47d8a`，容器 started `2026-10-20T10:23:44Z`（18:23 CST） |
| 未进入该镜像的本地提交 | `632f3b7`（2026-10-21 14:51 CST，进程级分钟线缓存） |
| 配置代际 | `gen-0001-7c1c862d6bcdde9c` |
| 最后一 tick | `2026-10-22T06:59:51Z`（14:59:51 CST），周期 32.09s |
| 日级任务 | `last_daily_executed_at=2026-10-22T07:00:00Z`；`daily_perf` 完成于 `07:56:06Z` |
| 服务 | `/health` = `{"status":"ok"}`；采集时点 17:05 CST 之后 |

## 检查结果

| 检查 | 结果 | 当日证据 |
|---|---|---|
| A1 审计 | PASS | 23,635 条决策；计入审计的 23,634 条 ABR 非 `rule_based`=0、`unknown`=0。未计入的 1 条是 `2698536/000823`，只有 `dispatch`，无分数审计字段 |
| A2 开仓侧 | PASS | open/add=1,389：`capacity_blocked=895`、`cooldown=467`、`window_blocked=18`、`ordered=9`；静默失败=0、错误链接=0 |
| A2x 退出侧 | PASS | exit/reduce=185，未收口=0；当日卖单 7 笔全部可追溯 |
| A3/A4 槽位与计数 | PASS | `query_ok=true`，occupied=10=max，positions=9，不确定买单=1（`003021`）；raw=118=107+11 |
| A5 mutex | PASS | 无同族该压未压；无独立族低于门槛仍 OPEN/ADD |
| A6 time-stop | PASS | 日历 ok / `gm_provider` / coverage=true / skipped=false；7 笔 time-stop 卖单字段可读，含 1 笔 expired |
| A7 风险 | PASS + WARN | disabled；baseline=100,000、equity=85,123.08、budget=0、triggered=false；`enforcement=not_verified` |
| A8 费用 | PASS | filled=14 全部 `fee_status=actual`；6 个 CLOSED 卖单全部 `full_lifecycle` |
| A9 漏斗 | PASS | actionable=1,389/1,389，unique_opportunity=109/109；持久化与决策重算一致 |
| A10 代际 | PASS | 1,389 条 actionable 全为 `gen-0001-7c1c862d6bcdde9c` |
| A11 索引 | PASS | schema v4；closed=415、eligible=192；分桶与四分位均为 192；`lot_accounting=true`、`hashes=true` |
| 归因守恒 | PASS | gross delta=2.7e-12、net delta=7.3e-12；未归因 341（无 FIFO 买批次 251 + 无触发 90） |
| E1 经济 | NOT_EVALUABLE | 未配置经济阈值；`cash_flow_adjustment=not_available`。未调整收益率 -14.88% 不能当作净收益裁决 |
| Sweep | PASS | `last_settled_trade_date=2026-10-22`，high-water 113,026.03，已扫出/已提现 6,000，pending/inflight=0 |

最近一次运行的 `entry_dispatch` 是 14:59 tick 的 0，守恒成立，不代表全天。全天以 DecisionSnapshot 和 `entry_funnel.latest` 为准。

## 本轮新增异常

### X1（原P0定性撤销）批准政策下的无触发弱信号退出

当日 `load_shed_applied=false`，`disabled_data_lanes=[]`，`partial_evaluation=false`。185 条 exit 的构成：

| 分支 | 条数 | 结果 |
|---|---|---|
| `unevaluated` 为空、原始触发=0、得分 0.0，原因是「无有效 hunt 触发，且得分 0.0000 <= 退出阈值 0.18」 | 177 | 无链接、无成交 |
| `unevaluated` 非空，原因是评估不完整所以弱信号不适用；`original_final_action=hold` | 7 | 全部是 09:30 的 time-stop 真实下单，改写后链接卖单 |
| 只有 `dispatch`、无聚合字段 | 1 | `000823` 已有卖单，`open_order_exists` |

177 条占位退出全部 `has_position=true`，avoid 触发=0。标的和拦截原因：

| 标的 | 条数 | 入场 | horizon | 拦截 |
|---|---|---|---|---|
| 600227 | 73 | 今日 15612，impact | 1 个交易日 | 当日买入不可售 为主 |
| 600202 | 47 | 今日 15610，impact | 1 | 同上 |
| 002582 | 25 | 今日 15615，impact | 1 | 同上 |
| 600103 | 12 | 今日 15613，impact | 1 | 同上 |
| 002742 | 8 | 今日 15617，impact | 1 | 同上 |
| 000823 | 12 | 10-21 15595，impact，持有已满 1 日 | 1 | `open_sell_exists`（time-stop 卖单 15606 已过期，持仓还在） |

前 5 只合计 165 条。它们是今日 09:47–09:48 买入，退出决策从 10:04 起跨 96 个时间桶反复出现，持有 0 日，期限未到，没有 avoid，也不是 time-stop。原O2升级条件1已撤销：horizon不是最低持有期，这不证明程序违反批准政策。

没有满足升级条件 2。7 条带未评估集合的 exit 是 time-stop 下单后把原 HOLD 改写成 exit，聚合器并没有在未评估时直接判退出。

今日这批退出意图没有成交，T+1（162）和退出窗口（3）按既有规则拦截。`002792` 的horizon=5不禁止提前信号退出。“全量评估后无触发”与10-19“未完成评估即退出”不是同一故障；撤销此前把前者外推为尚未成交误卖的结论。改变弱信号退出政策须另行裁决。

`announcement_event` 的缺失计数从 10-20 的约 11,949 降到今日 `hunt_missing_data` 2,137。未评估集合非空的决策行 3,226/23,635。集合收窄了，但持仓 tick 上已经能变空，所以占位退出重新出现。

### X2（P0，O1 升级）进程级分钟线缓存没有生效

最后一 tick 的回显：

```text
minute_bars_cache = {bucket_seconds:300, bucket:5975507, cache_size:150,
                     calls:150, hits:0, misses:150, stores:150}
```

没有 `scope`、`provider_instances`、`stats_since`。本地 `632f3b7` 的回显必然带这三个字段。运行镜像仍是 10-20 18:23 启动的 `9d47d8a`，所以 10-21 的修正没有进生产。

这和 10-21 盘中已经记录的失败签名相同：同一 bucket 内 `calls` 不累加、`hits` 恒为 0、`cache_size` 等于 `calls`。不能因为今日没有降载，就按 O1 关闭条件 2 说「缓存已解决主要矛盾」。

最后一 tick 的分解（150 只，总 32.103s）：

| 阶段 | 秒 | 每只 |
|---|---|---|
| step5.evaluate | 24.815 | — |
| loop.minute_bars | 11.150 | 74.34ms |
| loop.snapshot | 8.403 | 56.02ms |
| loop.evaluate | 3.599 | 23.99ms |
| loop.daily_bars | 0.935 | 6.23ms |
| step3.candidates | 3.251 | 固定 |
| step4.warmup_lanes | 1.263 | 固定 |
| step7.retry_rejected | 1.135 | 固定 |
| step2.initial_reconcile | 0.992 | 固定 |

`per_symbol_eval_ms=213.94` 就是 32.09s/150，低于 10-20 的 697.57ms，也低于当时探针的 383ms。`deadline_ratio=0.535`，`intraday_load_state=closed`。耗时下降发生在缓存命中为 0 的情况下，不能记到缓存头上。分钟线仍是评估循环里最大的一项（11.15s）。

预取计数正常：`prefetch_calls=1`、`prefetch_symbols=150`、`prefetch_hits=150`。这只说明预取调用没有再被静默吞掉，不证明分钟线 bucket 缓存跨 tick 生效。

O1 观察窗口到 10-22 盘后结束。从 10-23 起不再每日检查这一项。当日修正已在本地但未部署，记录保留；10-26复核已确认新缓存上线生效。

升级条件 3 未触发：今日没有 `partial_evaluation`。半开探测预算 200 大于闭合预算、partial 时丢弃自适应依据，这两项登记缺陷今日没有被走到，仍未裁决。

### X3（观察）收盘槽位仍占用已过期买单

`003021` 买单 15609 在 `07:55:45Z` 已是 `expired`。日级任务 `07:56:06Z` 完成时，`entry_slot` 仍把 `003021` 算作不确定买单，occupied=10=上限。检查脚本只核对清单内部守恒，所以 A3/A4 仍 PASS。这会在下一笔开仓前占住一个槽；明日开盘后的第一次槽位刷新是否清掉，本轮没有后续 tick 可证，不升为 P0。

## 当日成交与闭环

委托 16 笔：9 buy（8 filled + 1 expired `003021`）+ 7 sell（6 filled + 1 expired `000823`）。

6 个成交卖单都是 10-21 买入、持有 1 个交易日的 time-stop，索引 FIFO 净额合计 **-477.07**：

| 卖单 | 标的 | 数量 | 毛利 | 净额 | 入场买单 |
|---|---|---|---|---|---|
| 15602 | 002790 | 900 | -81.00 | -92.78 | 15593 |
| 15603 | 601069 | 300 | -123.00 | -136.79 | 15590 |
| 15604 | 000430 | 800 | -72.00 | -82.94 | 15594 |
| 15605 | 002669 | 500 | +20.00 | +7.46 | 15591 |
| 15607 | 601609 | 400 | -73.00 | -83.00 | 15596 |
| 15608 | 603012 | 700 | -77.00 | -89.01 | 15592 |

`000823` 的 time-stop 卖单 15606 过期，持仓仍在。它的入场期限已到，不是 X1 那种未到期误退出。

期末持仓 9 只：`600103/000595/002792/002138/002582/002742/000823/600227/600202`。现金 38,954.08，市值 46,169，浮动 -1,364，权益 85,123.08。

`primary=tail_execution_continuation` 的 open/add = 0。问 2/4 维持条件性 `KEEP_CURRENT`，不预留。

## 累计索引（本轮重建后读回）

- schema v4，`updated_at=2026-10-22T09:17:11Z`。
- closed=415（+14，含补做的 10-21 八笔）、eligible=192、`fee_source_counts`：历史恢复 58 + 生产 `full_lifecycle` 134 + `missing` 223。
- `total_eligible_net_pnl=-15,425.03`。相对 10-20 报告的 -15,539.46，差额 +114.43，等于 10-21 八笔 +591.50 与今日六笔 -477.07 之和。
- `lot_accounting_matches_persisted_sells=true`。同代 146 / 元数据未知 46 / 真实跨代 0。
- 四分位各 48，只作描述，不解释成分数质量。
- 历史费用恢复层仍是 `previously_verified_overlay`，SHA-256 `f4fcb9343ae584ff180ee6947a7822e3c72daacbdde2448b3f1baeac917bf92f`，58/58。原终端 CSV 不在场，本轮没有重验原件。
- 原始证据目录 30 个：完整 24、不完整 6。10-21、10-22 三个必需文件都在。10-21 的 `session.json` 是补做时点的实时会话，不是 10-21 收盘冻结，见补做报告。

今日决策文件 SHA-256：`db12e2c90970bc49ade8388bb69b38c2caaeb37bc66b916b754d17e28ca33ff7`（23,635 条，与漏斗 `decision_count` 一致）。

## 专项触发判断

- tail actionable=0，不重开问 2/4。
- 问 1/3/5：没有方法修复后的原窗口复评，也没有预先登记的独立窗口。占位退出被 T+1 拦住，没有新的已成交误卖样本，不据此调参。
- 问 6：无新增同口径比较。

## 结论与未实施项

1. 脚本结构检查通过，唯一 WARN 与历史一致。
2. O2原P0定性撤销；无触发弱信号退出是否改善收益属于策略研究，不能按持有未满horizon直接定bug。
3. O1在10-22确实尚未部署；10-26已确认进程级缓存命中有效，该历史问题不再列为当前未部署。
4. O4 结案。真实卖单都改写成 exit 并链接。
5. 本轮未改生产代码、未部署、未迁移、未改参数。
