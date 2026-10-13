# 2026-10-12 盘后验证（session 5，P0 后第二十个完整交易日）

**复核结论（10-13）**：结构 **PASS=21 / FAIL=3 / WARN=1**，覆盖初检 23/1/1。22,385 条决策中 693 个 OPEN/ADD 的 outcome 均合法，未发现无收口，但存在 1 条卖单错链；A2 与 A6 原先只验链接/字段存在，假通过已纠正。**FAIL 项为 A1 score 审计**：5 条决策的 `score_method=eastmoney_financial_event_v1` 未被归类，落 `unknown`、`audit_ok=false`；根因是 PF/RA 金融事件接入新增的 `score_method` 未登记进 `signal_aggregator._SCORE_METHOD_CLASS_MAP`（与 08-31 T2 修复过的缺陷同型），本轮已修复本地代码、**未部署**（见下「缺陷 D1」）。另新识别 **D2**：退出路径的 `linked_trade_id` 回填污染买入侧决策（20 个证据日中 2 日命中，此前报告未识别，已选方案 C 并本地修复、未部署）。

累计索引：schema v4，closed_lots=362、费用完整有分数 CLOSED **133/133**（历史恢复 58 + 生产 full_lifecycle 81），四分位 34/33/33/33，bucket/quartile 与 eligible 三方守恒。完整原始证据 **20 个交易日**（17 个含当日 session 快照的完整日 + 3 个补录日 09-24/09-28/09-29）。

## P0、风险与账户读回（10-12 当日）

| 检查 | 结果 | 当日原始证据 |
|---|---|---|
| A1 审计 | **FAIL** | 22,385 条决策；ABR 非 rule_based=0；**unknown 计数合计=5**，`audit_ok=false`：`000601`、`600256`、`600521`、`600176`、`001389`，`score_method_unknown_codes` 全为 `announcement_event`（`score_method=eastmoney_financial_event_v1`）。manifest（最近一次盘中 tick）`score_audit.unknown_triggered=0`；daily_perf（15:35–16:00 日级运行）`score_audit.unknown_triggered=5`，与全量决策一致 |
| A2 全量派单 | **FAIL（复核）** | open/add=693；ordered=5、cooldown=657、window_blocked=26（add 20 + open 6）、load_guard_blocked=4、price_invalid=1；静默失败=0、pending_after_finalize=0、ordered_unlinked=0；但 `2537411→15479` 为卖单错链，不能判 PASS |
| A3/A4 槽位与计数 | PASS | occupied=5≤max=10；positions=5 ∪ open_or_uncertain=0；`query_ok=true`；daily signal_ensemble raw=30 = independent 30 + mutex 0 |
| A5 mutex | PASS | ABR 同族压制正常；OPEN/ADD 独立族门槛无违例 |
| A6 time-stop | **FAIL（复核）** | 日历 status=ok / gm_provider / coverage=true / skipped=false；time-stop 卖单 1 笔（001330，`holding_trading_days=1`、`calendar_source=gm_provider`、`buy_date=2026-10-09`、`entry_buy_trade_id=15471`）字段完整，但展示的是无关 ADD 行而非入场行，关联校验失败 |
| A7 风险 | PASS+声明 WARN | disabled；baseline=100,000、current=91,376.31、budget=0；`enforcement=not_verified`，声明接线不代表已接线 |
| A8 费用 | PASS | filled=11 全 `actual`；closed_sell=6 全部 `realized_fee_coverage=full_lifecycle` 且 net 有值；当日 6 笔卖单 net 合计 +1,687.91 与归因净 delta≈0 一致 |
| A9 全局漏斗 | PASS | 持久化 OPEN/ADD×outcome ≡ 决策重算 693/693；去重开仓机会 18/18 |
| A10 行为代际 | PASS | 693/693 均 `gen-0001-7c1c862d6bcdde9c`，session 指纹一致 |
| A11 索引一致 | PASS | schema v4；closed=362、eligible=133；bucket_sum=quartile_sum=133；`lot_accounting=True`；`hashes=True` |
| 归因守恒 | PASS | gross delta=-1.36e-12、net delta=-1.82e-12（V9 容差内）；unattributed=338 均为历史原因（无触发 90 + 无 FIFO 248），非当日 |
| E1 经济 | NOT_EVALUABLE | equity=91,376.31、cash=50,533.31、market=40,843.00、浮亏 -111.00；未调整收益率 -8.62%；无经济阈值，不以结构 PASS 代替经济健康裁决 |
| Sweep | 正常 | 已结算 `2026-10-12`；principal=100,000、high-water=113,026.03、已扫出/已提现=6,000；pending/inflight=0；Phase 2 `ready_for_review`；请求门 blocked（`withdrawable_amount_empty`，无可提金额） |

## 缺陷 D1：`eastmoney_financial_event_v1` 未登记导致审计静默失效

**故障链（行号定位）**

1. `app/domain/strategies/hunt/announcement_event.py:135 / 162 / 182`：当 PF 金融事件分被选中（`selected_financial=True`）时写 `detail.score_method="eastmoney_financial_event_v1"`。
2. `app/domain/strategies/signal_aggregator.py:110-142`：`_SCORE_METHOD_CLASS_MAP` 无该键 → `classify_score_method`（同文件 145-154 行）返回 `unknown`。
3. `signal_aggregator.py:200-212`：`score_method_unknown_codes=["announcement_event"]`、`score_method_unknown_count=1`、`score_method_audit_ok=false`。
4. `app/services/paper_trading_helpers.py:1473-1476`：该计数只用于累加观测计数器 `score_audit.unknown_triggered`。

**为什么今天才暴露**：09-29 / 09-30 两份全量决策的 `score_methods` 集合中不存在该值（PF 从未被选中）；10-12 `financial_events.pf.injected=7`，5 条决策 `selected_financial=true`（全部 `base_event_score=null`，即只有 PF 分可用）。其中 `decision 2558610 / 600256` 是**真实 open 决策**（dispatch `price_invalid`），unknown 已落在主入场链路，而非仅 HOLD。

**连带失真**：600256 实际混用 rule_based（事件）+ percentile_dynamic（开板承接），因 `unknown` 被排除在 `score_method_mixed` 判定外，`mixed=false`——审计字段漏报「不同尺度直接相加」这一原本要监控的现象。

**影响面核查**：`score_method_unknown_count` 不参与 verdict / hunt_score / 阈值 / 派单任何判定，仅进观测计数器。因此修复只改变审计字段，不改变交易语义。

**本轮已实施（未部署）**：`signal_aggregator.py` 的 `_SCORE_METHOD_CLASS_MAP` 增加 `"eastmoney_financial_event_v1": SCORE_METHOD_CLASS_RULE_BASED`（PF 是确定性公司级聚合 [0,1] 规则分，与 `event_score_0_1` 同族），映射表 19→20 项；`docs/common/architecture.md` §14.1 同步登记。

**修复后对同一份 10-12 冻结决策重算（本地实测）**：5 条决策全部 `unknown=0`、`audit_ok=true`；`600256` `score_method_mixed=true`（`{announcement_event: rule_based, opening_auction_continuation: percentile_dynamic}`）；其余 4 条单族决策 `mixed=false` 不变。分数、阈值、派单结果未变。

## 缺陷 D2：退出路径 `linked_trade_id` 回填污染买入侧决策（已选 C，本地修复）

**故障链**：`paper_trading_daily.py:1275 / 1317`、`paper_trading_intraday.py:2007 / 2094` 对卖单调用 `link_decision_snapshot_to_trade(session.id, trade, trade_date)` **不传 `decision_time`**，落入 `paper_trading_snapshot.py:206-226` 的「同日最新未链接快照」回退分支，把卖单交易挂到买入侧决策行。

**当日实证**

| 项 | 值 |
|---|---|
| 决策 | `2537411`、`001330`、`2026-10-12 09:30 CST`、`final_action=add`、dispatch `outcome=window_blocked`、`trade_id=null` |
| 被挂上的交易 | `15479`（**sell**、`intraday_time_stop`、filled） |
| 同行的额外污染 | 该行 `detail.time_stop` 被写入 `15479` 所属 lot 的审计（`entry_buy_trade_id=15471`、`buy_date=2026-10-09`） |

**历史对照**：逐日扫描全部 20 个证据日的全量决策，`linked_to_sell` 命中 2 日——09-07 `decision 2090572`（002104，09:30，add/window_blocked）→ 卖单 `15166`；10-12 如上。其余 18 日为 0。此前各日报告只校验「`linked_trade_id` 存在 或 outcome 合法」，未校验链接交易的方向，故未识别。

**为什么算阻断级风险**：A2 的通过条件允许「`linked_trade_id` 存在」单独成立。一旦某 `open/add` 决策的 `dispatch.outcome` 落入非合法枚举而同日该标的恰有卖单，卖单会抢占该行链接，使 A2 假通过——与静默失败同型。今日未实际掩盖（`2537411` 的 outcome 本身合法）。另：卖单 DTO 的 `decision_snapshot` 经 `decision_snapshot_helper.find_trade_decision_snapshot` 优先按 `linked_trade_id` 命中该行，A6 之所以仍能通过，是它只读 `detail.time_stop`；语义已错。

**已选方案 C**：同时修复写入与 A2 检查；10-13 最新授权限定为本地修复，不部署。删除四处退出链接与「同日猜行」写入回退，time_stop 以卖单 extra 为逐笔源并按 entry_buy_trade_id 写入场行；交易 API 的 time-stop 卖单按真实入场行读取，并叠加该卖单自己的退出审计，避免多次退出串单。缺入场行不再猜同日快照。A2 错链单独 FAIL，A6 核验买单身份和入场时点。历史原始文件及生产错链未迁移。

## 环境与数据源备注

- 日级运行 15:35–16:00 CST，总耗时 1,457.3 s（`evaluate_symbols` 1,000.9 s、`preload` 435.0 s）。
- `daily_bars_sina_fallback=1328`、`daily_bars_stockdb_today_rows=0`（当日全部走 Sina 兜底，属既有状态）。
- **RA 链路持续 DEGRADED**：`financial_events.ra.error=1`、`raw_rows=0`、`injected=0`；日志 `Eastmoney RA provider 非 OK status=ProviderStatus.DEGRADED`，`report_date=2026-09-30`、`pages_fetched=1`、`raw_row_count=0`、`pagination_complete=False`。回看全部 15 个有 daily_perf 的证据日，`ra.error=1` 与 `ra.injected=0` **每日相同**，只能确认上述 15 个证据窗口无 RA 注入，不外推所有历史。10-13 已实测定位为日期过滤引号错误，见下 D3；设计中的 0.15 是预期公式，不等于运行成功的证据，不应直接据此删除 RA 能力。
- `score_audit.unknown_triggered` 在 manifest（最近一次盘中 tick）与 daily_perf（日级运行）之间天然不同源，A1 的判定必须用全量决策而非 manifest 单值。

## 成熟度与六问（截至 10-12）

| 指标 | 读回 | 门槛/裁决 |
|---|---:|---|
| 完整原始证据交易日 | 20（17 完整 + 3 补录） | 按 09-30 报告沿用的含补录口径 20/20 **数量条件达成**；严格「含当日 session 快照」口径 17/20 |
| 费用完整有分数 CLOSED | **133**（历史恢复 58 + 生产 81） | ≥80 达成；四分位 34/33/33/33 每桶 ≥20 达成 |
| 同代/未知代/跨代 | 87 / 46 / 0 | 跨代仍为 0 |
| 问 1/3/5 阈值 | 四分位净均值 Q1 -78.92 / Q2 -131.93 / Q3 -19.08 / Q4 -133.37 | 不单调、极值主导；`NOT_READY_OR_CONFLICTING` 不变 |
| 问 2/4 tail 预留 | 当日 tail 信号 20,113 条全 `not_triggered`、triggered=0、`primary=tail` actionable=0 | 09-28 首例真实可执行 tail 被占槽挤出的重开条件已按 09-30 报告评估，维持条件性 `KEEP_CURRENT` |
| 问 6 持有期 | 当日 time-stop 持有 1 个交易日 | 无同口径历史费用深度对比；暂不比较 |

**数量门槛已全部达成，但不触发调参**：按 §8.2「标准档 20 日/100 笔仅是样本下限，不是时间一到就调参」与 §8.2.1「数量达标本身不触发专项复评」，本轮不重开问 1/3/5，也不提出任何候选参数。当日唯一新增可执行结论是 D1 的实现缺陷修复。

## 冻结与证据

- 今日原始证据：`docs/harness/postmarket-evidence/raw/20261012-session-5/`（session / trades / positions / 归因×4 / Sweep×2 / 完整 decisions / postmarket-check），`SHA256SUMS` 已落盘并 `shasum -c` 全项 OK。
- 决策导出：22,385 条（与 `entry_funnel.latest.decision_count` 一致），240 MB，SHA-256 `052baf946562c5bf2fd095060780c2064052237bda0380f1d5a28098e1bfe92d`。导出在 gzip 与放宽超时后完整获得（裸管道 300 s 曾留下约 111 MB 截断 JSON）；10-13 已核验 Skill 固定 qh 端 gzip、40 分钟超时并在发布前校验，避免本地压缩仍传输大体积数据。
- 累计索引：`docs/harness/postmarket-evidence/index.json`（schema v4）已从全部原始证据完整重建并读回（A11 守恒）。恢复层仍为 `previously_verified_overlay`（原终端 CSV 不在场，58 笔整文件哈希一致）。
- 当日 11 笔成交：5 buy filled（002733 / 002212 / 001330 / 601929 / 002636）+ 6 sell filled（002154 / 600127 / 001330 / 002580 / 603906 / 002565），全部 `filled`。
- 归因 daily 双口径一致：六个策略 gross 合计 +1,771.00、net 合计 +1,687.91，与 6 笔卖单 gross/net 合计逐项相等。

## 未决事项

1. **D1/D2/D3 本地修复已验证，生产未生效**：用户最新要求不部署，覆盖早先的 D1 立即部署授权；未提交、未迁移生产历史数据。
2. **生产验收保留未验证**：将来获准部署后才核验真实新决策、RA 持久化与注入；不以本地重放或只读上游成功冒充生产闭环。
3. **既有测试失败与验证缺口**：当前与干净 HEAD 均 184 PASS/17 FAIL，失败项逐项一致；9 个外部日历集成用例未完成。不能宣称整个测试套件通过。
4. 纪律写明：本轮未改参数、未改配置、未部署、未迁移；远端仅只读查询，数据库无写入。

## 数据质量备注

- 09-25 中秋休市、09-26/27 与 10-01~10-07 国庆假期无数据；10-08 当日无下单，10-09 与 10-12 为新增证据日（10-08/10-09 无独立 raw 目录，其成交经最新时点全量 trades 进入索引）。
- `index.evidence.raw_complete_days=17 / raw_incomplete_days=3`：补录三日（09-24/09-28/09-29）无当日 session 快照，A3/A4/A6/A7/A9 不作其目标日结论。
- 结果状态无异常；盘中 tick 运行正常（末次 tick `2026-10-12T06:59:58Z`）。

## 10-13 只读复核与本地修复证据

用户最新指令：先核实、必要时修复，**不要部署**。生产镜像仍为 `q-hunter:20260930-212656-b409391`（启动于 09-30）；本轮仅生产只读事务、HTTP GET 与上游只读请求，无生产写入。

| 验证层 | 实际结果与边界 |
|---|---|
| D1 持久证据 | 新独立进程 `transaction_read_only=on`，5 条异常仍存在，生产 `classify_score_method(eastmoney_financial_event_v1)=unknown`；冻结 decisions SHA-256 仍为 `052baf946562c5bf2fd095060780c2064052237bda0380f1d5a28098e1bfe92d` |
| D1 修复对照 | 旧 HEAD 与当前聚合器使用 22,385 条真实冻结输入、会话冻结权重/互斥组对照，仅 `2558577/2558610/2558956/2559084/2559487` 的审计字段变化，非审计聚合输出差异 **0**；600256 mixed false→true。不修改旧决策或旧派单数据 |
| D2 真实 API | 生产卖单 15479 返回 10-12 09:30 ADD；生产数据库查得真实入场 `2515552→buy 15471`，10-09 09:41 OPEN。09-07 `2090572→sell 15166` 亦存在 |
| D2 旧版复现 | 真实记录复制到本地隔离 SQLite，旧 HEAD 的 time_stop 写入与卖单链接实际复现 `2537411→15479`；不是 FakeSession 调用顺序断言 |
| D2 修复读回 | 修复版在隔离库实际写入后关闭连接，独立 HTTP 服务进程运行真实生产 router，卖单 15479 返回 `entry_decision_id=2515552`、10-09 09:41 OPEN、exit_trade_id=15479；无关 ADD 无链接、无 time_stop；09-07 卖单也正确读入场 |
| D2 边界 | 策略过滤只返回卖单时仍正确查入场；同一入场的第二次退出各自展示 holding_days=1/2；缺入场行返回空快照；空 decision_time 不创建无时间行；两个 finalize 补写分支均真实执行与读回。第二次退出与缺入场行为本地边界样本，不冒充真实成交 |
| 检查脚本 | 冻结全部 API 原始响应复跑 **21 PASS/3 FAIL/1 WARN**（A1/A2/A6）；卖单链接 + 非法 pending_dispatch 人工反例确实判静默失败。冻结原件与原始 postmarket-check.txt 不改写 |
| Skill 命令 | bash 语法与隔离命令实测：正常 gzip/JSON 才发布；远端退出非零、gzip 损坏、total 不符均退出 1 且无最终文件。未重新导出盘中完整决策 |
| 现有回归 | 201 项相关用例当前与干净 HEAD 逐项结果一致：184 PASS/17 FAIL，新增失败=0。9 个外部日历旧集成用例未完成（首次组合运行 120 s 超时）；AFT diagnostics 未启用，compileall 与 git diff --check 通过，不宣称全套通过 |

### D3：RA 数据源不是无数据，而是日期过滤请求错误

- 真正热路径是 `SectorProvider.get_report_appointment_market`，不是单标的旧接口 `get_report_appointment`。
- 10-13 qh 上游小页对照：`(REPORT_DATE="2026-09-30")` → HTTP 200，`success=false/code=9501/message=filter字段中日期参数格式错误`；`(REPORT_DATE='2026-09-30')` → `success=true/code=0/count=5579`。双引号加时分秒仍失败，单引号两种日期格式均成功。
- 本地修复：日期使用单引号；日级共用请求检查 `success/code/rc`，保留上游 message，并在检查成功之后才记录请求成功。此前仅检查 rc，导致接口拒绝被误记成“分页不完整”。
- **真实本地 Provider 验证**：`status=ok/pages_fetched=12/total_count=raw_row_count=row_count=5579/pagination_complete=true`，归一化预约字段可读回；错误响应复放为 ERROR 并保留 9501/message。
- 保持 PF/RA 公式、0.15 修正、交易日历与参数不变。RA 修复恢复数据可用性，未来部署后可能改变事件分和交易决策；不能把 D1 的“只改审计”结论扩展到 D3。生产 RA 事件持久化与注入仍未验证，未部署、未回填历史。

方案与 review 规则已同步到 correction plan §8.3；本轮原有的 `akshare_bars_provider.py` 等无关工作区修改未触碰。
