# 2026-10-26 盘后验证（session 5，P0 后第三十个完整交易日）

本轮同时补做 10-23（此前无证据目录、无报告）。

- 10-26 结构检查：**PASS=25 / FAIL=0 / WARN=1 / SKIP=0**（唯一 WARN 是 `risk_budget_enforcement=not_verified`）。
- 10-23 补做结构检查：**PASS=24 / FAIL=0 / WARN=2**（A7 同项 + A9 补做固有缺口）。

**2026-10-26复核订正：原X1/O2的P0误卖定性撤销。** 真实卖出及净亏661.98元保留，但用户10-20已裁决维持弱信号退出：全部已评估且无触发允许EXIT，horizon不是最低持有期。原报告据此宣称修复回归，与批准政策冲突。

本次还纠正了“缺字段当空集合”“决策行比例写成周期比例”“固定理论缓存miss基线”等方法问题，并发现了真实的raw/hfq混拼输入错误。修复与验收统一记录在方案§3.9。上述检查次数和下面镜像均为原采集时点记录，不冒充新版本复跑或部署。原采集时未调参、未部署、未迁移；旧generation相同不证明行为源码同质。**后续授权部署**：23:38 CST已上线1719dcd，真实行情双路径与订单/持仓/账户守恒验收完成；完整盘后复验26/0/3。自然盘中周期尚待验收，详见方案§3.9。

## 部署与运行版本

| 项 | 值 |
|---|---|
| 运行镜像 | `q-hunter:20261024-101742-b796397` |
| 容器启动 | `2026-10-24T02:21:14Z`（10:21 CST），已运行 2 天 |
| 镜像内提交 | `b796397`（2026-10-24 00:36 CST）。已验证 `632f3b7`（10-21 进程级分钟线缓存）是其祖先，**已进入该镜像** |
| 原采集时本地未部署提交 | `3481c88`（10-26 14:24 CST，stale open sell 撤单） |
| 配置代际 | `gen-0001-7c1c862d6bcdde9c` / `7c1c862d…29ba76` |
| 最后一 tick | `2026-10-26T06:59:45Z`（14:59:45 CST），`cycle_duration=26.14s`、`deadline_ratio=0.436` |
| 日级任务 | `last_daily_executed_at=2026-10-26T07:00:00Z`；`daily_perf` 完成于 `07:58:21Z`，总耗时 1341.3s |
| 服务 | `/health` = `{"status":"ok"}`，采集时点 16:45 CST 之后 |
| 数据源故障 | 09:35:26–09:40:08 CST bridge `192.168.100.188:4400` 连续 read timeout（账户快照 30s、行情 5s） |

## 检查结果

### 2026-10-26

| 检查 | 结果 | 当日证据 |
|---|---|---|
| A1 审计 | PASS | 28,238 条决策；ABR 非 `rule_based`=0、`unknown`=0；`score_audit.unknown_triggered=0` |
| A2 开仓侧 | PASS | open/add=3,782：`ordered=10`、`capacity_blocked=3,076`、`cooldown=659`、`window_blocked=35`、`load_guard_blocked=2`；静默失败=0、错误链接=0 |
| A2x 退出侧 | PASS | exit/reduce=18：`ordered=10`、`no_sellable_qty=8`；未收口=0；当日卖单 10 笔全部可追溯 |
| A3/A4 槽位与计数 | PASS | `query_ok=true`，occupied=10=max，positions=9，不确定买单=1（`002535`）；raw=162=162+0 |
| A5 mutex | PASS | 无同族该压未压；无独立族低于门槛仍 OPEN/ADD |
| A6 time-stop | PASS | 日历 ok / `gm_provider` / coverage=true / skipped=false；10 笔 time-stop 卖单字段可读 |
| A7 风险 | PASS + **WARN** | disabled；baseline=100,000、equity=85,000.67、budget=0、triggered=false；`enforcement=not_verified` |
| A8 费用 | PASS | filled=18 全部 `fee_status=actual`；9 个 CLOSED 卖单全部 `full_lifecycle` |
| A9 漏斗 | PASS | actionable=3,782/3,782，unique_opportunity=242/242；持久化与决策重算一致 |
| A10 代际 | PASS | 3,782 条 actionable 全为 `gen-0001-7c1c862d6bcdde9c` |
| A11 索引 | PASS | schema v4；closed=432、eligible=209；分桶与四分位均 209；`lot_accounting=true`、`hashes=true` |
| 归因守恒 | PASS | gross delta=1.4e-12、net delta=0；未归因 343（无 FIFO 买批次 253 + 无触发 90） |
| E1 经济 | NOT_EVALUABLE | 未配置经济阈值；`cash_flow_adjustment=not_available`。未调整收益率 -15.00% 不能当作净收益裁决 |
| Sweep | PASS | `last_settled_trade_date=2026-10-26`；high-water 113,026.03；已扫出=已提现=6,000；pending/inflight=0 |

### 2026-10-23（补做）

补做口径说明：`session.json` 于 10-26 16:47 CST 采集，`input_manifest` 已滚动到 10-26，因此 A9 报「缺少目标交易日 funnel」属补做固有 WARN，不是当日故障。

| 检查 | 结果 | 当日证据 |
|---|---|---|
| A1 审计 | PASS | 28,290 条决策；ABR 非 `rule_based`=0、`unknown`=0 |
| A2 开仓侧 | PASS | open/add=1,185：`ordered=9`、`capacity_blocked=878`、`window_blocked=153`、`cooldown=137`、`time_stop_exit=8`；静默失败=0、错误链接=0 |
| A2x 退出侧 | PASS | exit/reduce=292：`ordered=9`、`no_sellable_qty=196`、`open_order_exists=83`、`window_blocked=4`；当日卖单 10 笔全部可追溯 |
| A3/A4/A5 | PASS | occupied=10=max；raw=162=162+0；无该压未压、无门槛违规 |
| A6 time-stop | PASS | 日历 ok / `gm_provider`；9 笔 time-stop 卖单逐笔命中 10-22 真实买单 |
| A7 风险 | PASS + WARN | 同 10-26 |
| A8 费用 | PASS | filled=16 全部 `actual`；8 个 CLOSED 卖单全部 `full_lifecycle` |
| A9 漏斗 | **WARN** | manifest 已滚动（`latest_trade_date=2026-10-26`），无 10-23 的 `latest`；不得用 10-26 口径冒充 |
| A10 代际 | PASS | 1,185 条 actionable 全为同代 |
| A11 索引 | PASS | 与 10-26 同一份重建索引，schema v4、209 eligible |
| E1 经济 | NOT_EVALUABLE | 同 10-26 |

当日已实现结果（`daily-freeze.json` 逐笔）：filled 卖单 8 笔，gross **-2,329.00**、net **-2,421.14**；filled 买单 8 笔、成交额 48,032.00。
10-26：filled 卖单 9 笔，gross **+1,175.00**、net **+1,064.71**；filled 买单 9 笔、成交额 52,210.00。

## X1（原P0定性撤销）真实弱信号卖出与另外发现的输入错误

| 环节 | 核实事实 |
|---|---|
| 入场 | 决策2699199（10-22 09:47），open/score=0.8239，真实买单15611；primary=dragon_tiger、effective_horizon_days=5 |
| 买入 | 15611：10-22 09:48:51，200股 @32.08 |
| 前一周期 | 2721968：10-23 09:30，有未评估策略，HOLD，原保护正常工作 |
| 卖出决策 | 2721976：09:33，10个hunt全部not_triggered，未评估空、avoid空；既定无触发分支EXIT |
| 成交 | dispatch及linked_trade均指向15626，09:33:39，200股 @28.83；gross=-650.00，net=-661.98 |
| 期限 | 实际持有1个交易日、horizon=5；这是time-stop上限，不是禁止提前信号退出的下限 |

裁决依据：原会话 `01a157d0-5240-7488-881f-e73d0d1c3ae2:266` 的R3“维持现状”，以及方案§3.8。全量未触发与未评估是两种状态；本次不是10-19“评估不完整却退出”的复现。原“X3没堵住另一误卖路径”“T+1/挂单拦住纯属运气”的因果判断撤销。改变这一政策须新的策略研究与裁决。

**另有真实输入错误**：该决策保存的开盘gap约−68.3%。现网独立进程完整执行预取→分别读取持仓/非持仓行情→拼接日线→计算因子，复现bridge有最新价但缺昨收，缓存Sina已有29.66却未补；raw开盘29.01拼到hfq昨日收盘91.67，gap变−68.35%。补齐昨收并换算后为−2.19%，两者旧因子都报ok。这是输入错误，不是退出政策错误。新代码保留来源和转换系数，无依据时不混拼。尚未证明修正输入就能避免15626卖出或改善收益；不伪造反事实。

## O1 分钟线缓存：已生效，性能与源质量分别判断

| 指标 | 10-22旧实例级 | 10-26原运行态 |
|---|---|---|
| scope | 无 | process |
| provider_instances | 无 | 180 |
| hits/calls | 0/150 | 17153/26179 |
| miss比例 | 1.0 | 0.345 |
| stats_since | 单实例 | 2026-10-26T01:41:15起累计 |

真实缓存修正有效，不能再沿用10-22“尚未部署”。但旧 `provider_instances>1 && hits>0` 是间接证据；本里程碑增加直接的 `cross_instance_hits` 并验证两个独立provider的完整取数序列。

**撤销“0.345高于理论0.20即新缺口”**：只有固定标的每分钟恰好一次等条件才适用20%基线。轮换候选、实际周期、失败重试及统计窗口均会影响分母。负载降级是独立事实，不否定缓存收益，也不由缓存命中直接推出负载已修好。

## O2：原自动升级条件撤销，保留事实、不改变批准政策

- 10-23卖单15626如X1所述，不因未满horizon自动判P0。
- 10-26部分最终EXIT是time-stop下单后由 `close_exit_dispatch` 改写原动作；必须读 `dispatch.original_final_action` 和真实卖单，不能混为聚合器EXIT。
- 未评估策略不等于调度partial。新A9x按完整决策集分别计数：决策行、唯一盘中时点、含任一未评估的时点、缺审计时点。
- 原11.27%/11.64%是**决策行比例**而非周期比例。10-26按唯一decision_time去重为178/179盘中周期至少含一条未评估（99.44%），不等于99.44%发生调度中断。前次答复的169/199为转述错误，原始工具输出和本次自动复算均为178/179；原始文件SHA256=98dba5c6ce86f9bc8a5b2c62f23658c93f4e7236d44aaf3c7b403b063cb182e0，盘中26916行，15:00收盘快照另1322行。
- 公告策略输入缺失按所有该策略输出统一分母：10-22=18.2%、10-23=15.6%、10-26=42.5%。这是策略输入可用性，不是外部HTTP失败率；源未覆盖/未评分/通道降载须分别查。原“修复后应持续下降否则O2升级”作废。

## 本轮其他事实及修正

### X2：真实负载降级与审计字段缺口分开

| CST时点 | 日志事实 |
|---|---|
| 09:37:01 | deadline_reserved_for_orders，duration=361.4s，多个数据lane停用 |
| 09:40:39 | 同类，duration=158.7s |
| 09:41:52 | load breaker open，EWMA超阈值 |
| 09:42:01 | protective exit only，new_entries停用 |
| 09:44–09:45 | half_open，probe budget=200，13个策略被剖除 |
| 14:40–14:42 | 再有单策略结果记录 |

716条单策略结果记录是**决策行**，不是716个周期。“8/180周期”是原manifest/日志窗口，不能与完整决策集199个时点混作分母。多数剖除记录正确HOLD。部分行根本未输出 `unevaluated_hunt_codes`，不能当空列表；2750385已有触发但独立信号族不足，2750401为avoid提前返回，不支持“如果有持仓就0→EXIT”的外推。新代码所有分支统一输出评估完整性、分支和原聚合动作，旧行仍标未知，不回填。

### X5：预取全失败、熔断原因丢失与旧巡检误报PASS

最后一tick：prefetch_calls=1、symbols=200、hits=0、elapsed=0.061s；outcome={error:154, negative_cache:246}，同时有breaker_open日志。旧remote_fetches=154代表provider尝试，不能当154次HTTP。门面原先丢掉结构化异常，协调器无法正确输出源冷却原因。

本轮部署已贯通上游异常、实际HTTP次数、剩余冷却；真实客户端→门面→协调器链在熔断场景为尝试1、HTTP0、后续source_cooldown。巡检拆成调用/有效数据/预算/负载四维，全失败不得PASS，禁用不能屏蔽partial；独立部署进程已验证该契约；自然生产周期尚未发生，旧manifest缺字段不能冒充新周期已验收。

### X3：真实bridge超时与有效期限日志修正

09:35–09:40账户/行情超时，9只到期持仓18条 `position_sync_failed`；09:41起同批正常下单成交。这是正确fail-closed，不能归为查询失败被当空仓的旧缺陷。原日志打印组级threshold=4、实际effective_horizon_days=1，容易误导；已部署分别回显两个字段的修正，业务期限不变；真实触发日志仍待自然盘中周期验证。

### X4（P1）证据采集缺陷：10-23 首次采集的 `trades.json` 被截断

- 首次采集产出 7,749,088 字节，正常约 12,761,088 字节；JSON 在 `char 7179404` 处解析失败。原因是采集过程中 SSH 隧道端口占用方 `tssh` 被杀后重建，`curl` 退出码被 `&&` 短路吞掉。
- 影响：索引重建首次运行直接失败（`rebuild_postmarket_index.py:250`），未污染索引。
- 处置：重采 10-23 `trades.json`（1,347 条）、全量校验 55 个证据 JSON 全部可解析、重跑索引重建成功。
- 需固化：Phase 0 采集后必须逐个文件做 JSON 可解析校验，不能只依赖 `curl` 退出码；隧道重建后要重新确认 `HTTP=200` 再继续。

## 证据完整性

| 项 | 状态 |
|---|---|
| 10-26 证据目录 | `raw/20261026-session-5/`，9 个 API 文件 + `daily-freeze.json`(200,932B) + `decisions.json`(28,238 条) |
| 10-23 证据目录 | `raw/20261023-session-5/`，补建；9 个 API 文件 + `daily-freeze.json`(191,462B) + `decisions.json`(28,290 条) |
| 决策导出校验 | 两日均通过 `total == len(items)`、`date`/`session_id` 断言、`gzip -t` |
| 按日冻结 | 两日 `daily-freeze.json` 的 `trades_daily.total` 与 `decisions_daily.total` 均与 `decisions.json` 一致（19/28,290、20/28,238） |
| 索引重建 | schema v4，`updated_at=2026-10-26T09:06:26Z`；`raw_complete_days=26`、`raw_incomplete_days=6` |
| 累计样本 | 原v4：closed=432、eligible=209（恢复58+生产151），net=-16,781.44；原same=163仅是配置标签口径，不证明源码同质。v5重建保留样本与收益、旧源码未知分层见§3.9 |
| API 端点修正 | `attribution/{signal_family,entry_route}` 与 `sweep/*` 旧路径返回 404，正确形态为 `strategy-attribution?dimension=…` 与无 session 前缀的 `/api/paper-trading/sweep/*` |

## Phase 6 观察项状态

| 项 | 状态 | 依据 |
|---|---|---|
| O1 缓存 | 缓存修正有效，负载另判 | 废止理想miss阈值；新版本用cross_instance_hits直接留证 |
| O2 弱信号退出 | 原P0定性撤销 | 批准政策允许该分支；公告可用性另按源/覆盖/负载核验 |
| O3 延迟重试 | 已于 10-20 结案 | 跳过 |
| O4 退出派单可追溯 | 已于 10-22 结案 | 10-26 再确认：10/10 卖单对应 exit 行且 `linked_trade_id` 等于卖单；`original_final_action` 为 hold/block_new_entry |
| 本地里程碑 | 方案§3.9统一跟踪 | 输入、源错误、核查与审计已部署并完成即时验收；750项回归，残留历史错误误报已修；自然周期仍待验收，不机械升级观察项 |

## 本轮未做的事

- 原盘后采集阶段未改生产代码/配置/参数、未部署；用户随后授权的23:38部署与验收单列方案§3.9，未调参、未迁移。
- 未重跑六问、未做参数网格、未重放 tail 阈值。
- 未对该笔卖出做收益反事实估算，不能用未来单点价格证明策略优劣。
- 原采集当时未改Skill；用户随后授权的基础数据里程碑已同步Skill及本报告订正，不改原始证据。
