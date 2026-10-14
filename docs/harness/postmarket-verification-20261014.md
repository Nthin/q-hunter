# 2026-10-14 盘后验证（session 5，P0 后第二十二个完整交易日）

结构 **PASS=23 / FAIL=0 / WARN=1**。24,051 条决策中 3,831 个 OPEN/ADD 全部有合法收口，没有静默失败，也没有错误链接。WARN 只有一条，是 `max_loss_budget=0` 下风险预算执行接线未验证的声明项，与前几日相同。

本轮有三项实质进展：**D1 与 D3 在生产决策路径首次自然验收通过**（10-13 只能证明代码已部署）；**D2 的写入路径在 5 笔真实卖单上未再产生错链**，但 time-stop 写路径仍缺真实样本。另外修掉一个本地索引工具缺陷：FIFO 守恒审计用固定 0.01 元容差比较「全精度重算」与「生产 4 位小数成本基准」，在 700 股卖单上误报不守恒。

本轮不重开六问，不提出参数候选。`primary=tail` 的可执行决策为 0。

## P0、风险与账户读回

| 检查 | 结果 | 当日原始证据 |
|---|---|---|
| A1 审计 | PASS | 24,051 条决策；ABR 非 `rule_based`=0；`unknown` 合计=0、`audit_ok` 异常=0。日级计数 `score_audit.unknown_triggered=0`，与全量决策一致。**10-13 的 FAIL 已闭环**：今日 21 条 `announcement_event` 决策全部记为 `rule_based` |
| A2 全量派单 | PASS | open/add=3,831；`capacity_blocked`=3,314、`cooldown`=402、`window_blocked`=102、`ordered`=10、`load_guard_blocked`=3；静默失败=0、错误链接=0、`pending_after_finalize`=0。最近一次运行 actionable=2 全 `cooldown`，守恒成立 |
| A3/A4 槽位与计数 | PASS | occupied=10 ≤ max=10；positions=10 ∪ open_or_uncertain=0；`query_ok=true`。最近一次运行 raw=152 = independent 142 + mutex 压制 10 |
| A5 mutex | PASS | 未发现同族该压未压，也没有独立族低于对应门槛仍 OPEN/ADD |
| A6 time-stop | PASS | 日历 status=ok / `gm_provider` / coverage=true / skipped=false。**今日 5 笔卖出全部是 `intraday_exit_signal`，没有真实 time-stop 卖单**，因此 A6 只核了日历；写路径验收见下文 D2 |
| A7 风险 | PASS + 声明 WARN | disabled；baseline=100,000、equity=88,917.23、budget=0、triggered=false；`enforcement=not_verified`，声明不等于执行器已读取 |
| A8 费用 | PASS | 成交 15 笔全部 `actual`；5 笔成交卖单全部 `realized_fee_coverage=full_lifecycle` 且 net 有值 |
| A9 全局漏斗 | PASS | 持久化 OPEN/ADD×outcome 与决策重算逐项一致，3,831/3,831；去重开仓机会 181/181 |
| A10 行为代际 | PASS | 3,831/3,831 均为 `gen-0001-7c1c862d6bcdde9c`，与 session 指纹一致 |
| A11 索引一致 | PASS | schema v4；closed=371、eligible=142；bucket_sum=quartile_sum=142；`lot_accounting=true`（89 笔卖单，最大残差 0.019966 元，在建模容差内）；`hashes=true` |
| 归因守恒 | PASS | gross delta=-2.27e-12、net delta=-5.46e-12。未归因 339，原因仍是历史无触发 90 + 无 FIFO 买批次 249 |
| E1 经济 | NOT_EVALUABLE | equity=88,917.23、cash=34,794.23、市值=54,123.00、浮亏 -1,213.00；未调整收益率 -11.08%。没有经济阈值，结构结果不能代替经济裁决 |
| Sweep | 正常 | 已结算 `2026-10-14`；principal=100,000、high-water=113,026.03、已扫出/已提现=6,000；pending/inflight/reserved=0；ledger `status=enabled` |

## 今日交易与新增样本

15 笔委托：10 笔买入成交、5 笔卖出成交，无拒单、无过期、无撤单。

| 交易 | 标的 | 方向 | 触发 | 成交价 | 数量 | 毛利 | 净额 |
|---|---|---|---|---:|---:|---:|---:|
| 15497 | 600127 | sell | intraday_exit_signal | 14.332 | 500 | +551.00 | +537.33 |
| 15498 | 600693 | sell | intraday_exit_signal | 12.800 | 700 | +386.00 | +370.16 |
| 15499 | 603200 | sell | intraday_exit_signal | 49.58 | 100 | +10.00 | -1.00 |
| 15500 | 601929 | sell | intraday_exit_signal | 2.550 | 3,300 | -561.00 | -576.18 |
| 15501 | 603533 | sell | intraday_exit_signal | 26.510 | 200 | -170.00 | -181.42 |
| 15502 | 600354 | buy | dragon_tiger | 8.974 | 1,000 | — | — |
| 15503 | 002430 | buy | dragon_tiger | 26.20 | 300 | — | — |
| 15504 | 603668 | buy | impact_sweep_recovery | 7.99 | 900 | — | — |
| 15505 | 600558 | buy | impact_sweep_recovery | 5.07 | 1,300 | — | — |
| 15506 | 603859 | buy | impact_sweep_recovery | 36.75 | 100 | — | — |
| 15507 | 000595 | buy | impact_sweep_recovery | 5.34 | 1,000 | — | — |
| 15508 | 603867 | buy | impact_sweep_recovery | 32.30 | 100 | — | — |
| 15509 | 001386 | buy | impact_sweep_recovery | 15.75 | 300 | — | — |
| 15510 | 002591 | buy | impact_sweep_recovery | 6.67 | 600 | — | — |
| 15511 | 600072 | buy | impact_sweep_recovery | 9.37 | 400 | — | — |

五笔卖单毛利合计 +216.00、净额合计 +148.87，与当日归因各策略合计逐项一致。现金对账：期初 55,421.34 + 卖出回款 34,801.00 - 买入支出 55,336.00 - 双边费用 92.11（买 50.00 + 卖 42.11）= 34,794.23，与收盘现金一致。索引按 FIFO 实费拆成 5 个新闭环，费用来源全部是生产 `full_lifecycle`，每个 lot 的买单费 5.00 元按消费数量分摊、卖单费按实收计入。

收盘持仓 10 只：`001386`、`000595`、`603867`、`600072`、`603859`、`600354`、`600558`、`603668`、`002430`、`002591`，市值 54,123.00 元、浮亏 -1,213.00 元。

未归因维持 339 笔，无新增；当日归因里未归因行盈亏为 0，五笔有盈亏的卖单全部进入策略行。

## 10-13 遗留三项缺陷的生产验收

镜像 `q-hunter:20261013-172145-ad102ab` 启动于 `2026-10-13T09:45:32Z`（17:45 CST）。今日日级任务 `2026-10-14T07:36:00Z`–`07:57:08Z`（15:36–15:57 CST）和全天盘中 tick 都由这个进程执行，因此本轮是三项缺陷第一次拿到「重启后新写入」的证据。

| 项 | 今日读回 | 判定 |
|---|---|---|
| D1 `eastmoney_financial_event_v1` 分类 | 21 条 `announcement_event` 决策全部 `rule_based`、`audit_ok=true`、`unknown` 合计=0；日级 `score_audit.unknown_triggered=0` | **生产验收通过**：新决策不再落 unknown，10-13 的 A1 FAIL 闭环 |
| D2 退出路径链接污染 | 今日 5 笔卖单没有任何决策行的 `linked_trade_id` 指向它们；10 笔买入决策仍精确链回各自买单；运行镜像内 `paper_trading_daily.py` / `paper_trading_intraday.py` 已无卖单链接调用点，`find_trade_decision_snapshot` 只服务买入与回退分支 | **写入路径部分验收通过**：真实卖单未再抢占买入侧决策。time-stop 写路径（`persist_time_stop_exit_detail` 按 `entry_buy_trade_id` 写入场决策并记 `exit_trade_id`）今日无真实样本，仍未验收。历史错链 `2559796 → 15488` 按裁决不迁移，仍在库内 |
| D3 RA 可用性 | `financial_events.ra.provider_ok=1`、`raw_rows=1359`、`accepted_rows=1359`、`persisted_readback=1359`、`injected=1359`；PF 侧 `raw_rows=57`、`injected=20` | **生产验收通过**：日级任务真实拉取并注入 RA（10-13 同项为 `ra.error=1 / raw_rows=0 / injected=0`） |

三点边界必须写清：D1/D3 只证明「新进程写出的新决策与事件注入正确」，不追溯 10-13 之前的历史写入；D2 只证明「普通退出卖单不再制造错链」，time-stop 审计的写路径要等下一次真实 time-stop 成交；RA 恢复会改变事件分与交易决策，属既有业务能力恢复，不是纯审计改动，本轮没有改任何公式或参数。

## 累计样本

| 指标 | 读回 |
|---|---:|
| 完整原始证据日 | 19（另有 3 个缺 `session.json` 的补录日：09-24、09-28、09-29） |
| 闭环 lot | 371 |
| 费用完整且有分数的 CLOSED | 142（历史恢复 58 + 生产 90） |
| 四分位 | 36 / 35 / 36 / 35 |
| 同代 / 元数据未知 / 跨代 | 96 / 46 / 0 |
| 未平仓 lot | 10 |
| 费用完整样本净额合计 | -13,399.79 |

比 10-13 新增 5 个 lot、净额 +148.89（-13,548.68 → -13,399.79），差额与当日五笔卖单净额精确一致。数量继续高于门槛，但本轮没有 tail 可执行机会、没有预先登记的独立窗口终点，因此不重跑分数重抽样、参数网格或六问。

## 本轮工具修正：FIFO 守恒审计的成本基准精度口径

重建索引时脚本在卖单 `15498` 硬失败（`gross_pnl` 残差 0.019966 元 > 0.01 元）。根因不是账务错误，而是**审计侧与生产侧的成本基准精度口径不同**：

- 生产 `derive_trade_pnl_from_snapshot` 用成交时快照 `extra.cost_basis_at_fill`（券商 `/account` 的 `vwap`，写库前 `round(avg_cost, 4)`）算 `gross = round((filled_price - round(avg_cost,4)) × qty, 2)`。
- 索引按买入单 `filled_price` 全精度重算，两式差异上界为 `0.00005 × qty + 0.005`。
- 实证：买单 `15493` 全精度价 12.2485716683524、快照基准 12.2486，卖单 `15498` 700 股。生产 `(12.800000190734863 - 12.2486) × 700 = 385.9801 → 385.98`；全精度 `(12.800000190734863 - 12.2485716683524) × 700 = 385.99997`；差 0.0199657，与脚本报出的 0.019966 完全吻合。

修正只改审计判定，不改任何计算口径：`_cost_basis_precision_tolerance(qty) = 0.00005 × qty + 0.005`，净额另加 0.01 费用分摊，费用残差仍为 0.01。**这不是放宽容差**——超出该上界的偏差仍按账务不一致硬失败；全量 89 笔卖单最大残差 0.019966 元（700 股）全部落在建模上界内，且生产侧 89/89 笔 `gross`/`net` 与公式精确自洽。修正前后 `eligible_closed_lots` 的净额合计只差当日新增样本（+148.89），历史数字一字未变，说明本次是纯审计阈值修正、不是分析方法变更，因此**不触发六问专项复评**。同步更新了 `.agents/skills/q-hunter-postmarket-review/SKILL.md` 的 A11 口径说明，避免文档与实现再次漂移。

## 冻结与证据

- 原始目录：`docs/harness/postmarket-evidence/raw/20261014-session-5/`。`SHA256SUMS` 已落盘，`shasum -c` 全项通过。
- 决策：24,051 条，与 `input_manifest` 的 `entry_funnel.latest.decision_count` 一致，SHA-256 `ed5d916b04d9c472e64ffd8cb5dcbb28b8b9f157b375e65662502612d33e1c49`。导出在远端 `gzip -1` 压缩后传输，本地 `json.load` 校验日期、session 与 `total == len(items)` 通过。
- 累计索引：`docs/harness/postmarket-evidence/index.json` 已从全部原始证据重建并读回（schema v4、`analysis_version=postmarket_lot_fifo_v4_entry_cost_and_score_strata`）。费用恢复层仍为 `previously_verified_overlay`，58/58，文件哈希仍为 `f4fcb9343ae584ff180ee6947a7822e3c72daacbdde2448b3f1baeac917bf92f`；其源文件 `docs/data/交易数据_20260731_20260915.csv` 在当前工作区仍缺失，故登记为 `declared_source_hashes_verified=false`，沿用已登记基线而不宣称本轮重新验真。
- 检查原文：同目录 `postmarket-check.txt`（PASS=23 / FAIL=0 / WARN=1）。

## 数据质量

- 日级耗时 1,268.2 秒（较 10-13 的 1,473.3 秒缩短），其中 `evaluate_symbols` 727.9 秒、`preload_market_data` 519.8 秒；盘前预下载 320.3 秒，1,359 只候选的分钟线 1,357 成功、2 失败后走 GM 兜底。
- 行情仍全部走 Sina 兜底：`daily_bars_sina_fallback=1359`、`daily_bars_stockdb_today_rows=0`，属既有状态（StockDB 截面未覆盖当日）。
- 本轮只读 API 与容器内只读导出，没有修改 session、持仓、参数、归因或 Sweep，也没有调用重建、回填、结算或对账写接口。
