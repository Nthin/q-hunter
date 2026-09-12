---
title: "Q Hunter 多维度可优化点评审报告"
date: 2026-09-11
scope: 业务/策略有效性、功能、界面、稳定性与工程
---

# Q Hunter 多维度可优化点评审报告（2026-09-11）

> 初稿依据源码与既有只读 API 取证。2026-09-12 复核本报告涉及的盘后优化结论，
> 重新计算 `docs/harness/postmarket-evidence/raw/20260911-session-5/` 的原始响应，
> trades、decisions、session、daily/strategy attribution、sweep-status 六份文件 SHA-256 均与索引一致。
> 本轮本机 API 与经 qh SSH 的只读访问均超时，**不声称完成现网复验**；业务数字截至 09-11。
> 本文是评审与提案，不代表参数、skill、代码、部署或迁移已获批准。

## 0 先说结论

**盘后回归守卫必须保留，经济风险与数据质量检查必须补齐；现有证据不支持直接调参。**
原报告将订单数当成成交/闭环样本、将重复 ADD 当成开仓机会，并混用了提现前后的权益口径，
这些错误会改变优化优先级，不能仅在文末附更正而保留原判断。

当前优先顺序：

| # | 优先级 | 问题 | 本轮裁决 |
|---|---|---|---|
| 1 | P0 | 风险配置声明与实际执行不一致 | 查清暂停副作用、未接线阈值及提现口径，不能直接开启一个预算值 |
| 2 | P0（收益裁决） | 费用缺失且当前 PnL 推导不扣费 | 先修费用→净收益→归因链路；不只补 `commission` |
| 3 | P0（样本裁决） | 累计索引计数不一致、配置代际缺失 | 先重建可追溯样本账，再判断门槛是否达标 |
| 4 | P1 | 经济结果、全局 OPEN/ADD 漏斗缺少独立状态 | 即刻在分析中显式报告，不等 CLOSED 门槛，不等 tail 结案 |
| 5 | P1 | 同步长任务、迁移版本管理与回归自动化不足 | 与上述证据治理并行，不以工程改造代替运行态验证 |

这里的 P0 指相应风险或裁决链路的阻断优先级，**不授权自动暂停交易或修改参数**。

---

## 1 业务与策略有效性

### 1.1 【P1】持有期需要按入场意图核验，尚不能判为系统性 T+1 退化

**证据与更正**

- 09-11 报告/索引记录 `CLOSED=51、hd=1×50、hd=2×1`，但索引自身不一致，见 §1.7。
- registry 中 `impact_sweep_recovery`、`opening_auction_continuation`、
  `intraday_execution_follow` 声明 `intraday`、`time_stop_days=1`；A 股 T+1 约束下次交易日退出
  与该有效 horizon 相容，不能单凭 hd=1 判错。
- 原称 `sector_leader_diffusion` 有「104 笔买入」：实际是 **104 笔买单、15 笔成交**，
  成交入场均在 **08-05~08-13、P0 前**。按成交数量 FIFO 关联：12 笔在下一自然日由
  `intraday_exit_signal` 卖出，另 3 笔 08-07 入场、08-11 由 `intraday_time_stop` 卖出。
  因而「104 笔均 hd=1」和「这是 P0 后唯一已证实错配」均撤回。
  日期关联可从 buy 14719→sell 14735、14721→14731、14720→14730 读回；本轮未用工作日近似重算交易日持有期。
- `build_entry_thesis()`（`paper_trading_helpers.py:1254-1357`）冻结 primary 的有效 horizon；
  `time_stop_days` 是时间退出阈值，`holding_period` 文案不是已实现的最短持有承诺。
  正常信号失效、风控退出也可能早于声明区间，并不天然违反策略语义。

**建议**

1. 将问 6 改为按入场冻结 primary/有效 horizon/代际统计「声明与实际偏离」，拆分信号退出、
   风控退出、time-stop 到期及订单未成交导致的延迟；所有持有期使用真实交易日历。
2. 多日策略的过早信号退出优先复核，但不能排除其他策略的超期退出；未平仓样本单列，避免只看提前平仓者。
3. `min_holding_days` 和分策略 `exit_threshold` 都会改变交易语义。只有逐笔证明退出条件与设计目标冲突、
   补齐费用并完成候选重放后再提案，不能直接从 `holding_period` 字符串派生硬门禁。

### 1.2 【P1】应补 OPEN/ADD 分口漏斗，撤回“冷却决定买什么”

**全量证据**（09-11 的 25,641 条 DecisionSnapshot，按 `final_action × dispatch.outcome` 重算）：

| action | outcome | 决策数 | 去重标的数 |
|---|---|---:|---:|
| OPEN | ordered | 4 | 4 |
| OPEN | window_blocked | 2 | 1 |
| ADD | cooldown | 594 | 4 |
| ADD | window_blocked | 15 | 3 |

合计 actionable=615；`4/615=0.65%` 只是**OPEN+ADD 决策到派单率**，不是开仓通过率。
OPEN 口径实际为 **4/6=66.7%**；594 次 cooldown 全部来自 4 只标的的重复 ADD，
不能解释成 594 个独立优质开仓机会被排除，也不能据此证明评分失效或冷却逆向选择。

**建议**

- 索引增加全局漏斗，按日期、代际、OPEN/ADD、primary、score 方法、outcome 分层；
  同时保留决策次数与去重标的/机会次数，并继续跟踪 ordered→filled/rejected/expired。
- cooldown/ordered 的分数对比须先控制 action、时间、标的与是否已有持仓；需要真实收益机会证据，
  不能仅因被拦样本分数更高就放宽冷却。
- 保留 `cooldown_days=1`；高重复率先作为可观察性问题调查，不直接改为“重新开仓豁免”。

### 1.3 【P1】单调性应分层复核，但“not_listed 混入分数轴”未被证明

**证据与边界**

- 09-11 报告给出的 Spearman 为 −0.2406，前后半窗 −0.2964/+0.0576；它使用 **61 个含 08 月入场的闭环**，
  不是索引所称 51 个 P0 后样本，且收益未完整扣费。不能作为同代际的最终裁决。
- `not_listed=8819/cross_section_pct=204` 是运行评估分布，不是已成交入场分布。
  `signal_aggregator.py:460-465, 662-671` 在当前 `triggered_relative` 模式下按触发信号归一化，
  不能把所有 NOT_TRIGGERED 评估都认定为参与组合评分。
- 原始交易响应中，09-02 后成交买单的 primary 分布为 impact 30、dragon_tiger 19、opening_auction 7；
  入场快照中记录的 dragon_tiger 评分方法 **19 次均为 `cross_section_pct`**，未出现 `not_listed`。
  这不能证明所有评分都已校准，但推翻了本报告所给的直接“污染证据”。

**建议**

1. 重算同代际、可追溯 CLOSED 样本，按入场 primary × 实际参与评分的方法分层，保留其他入选信号及方法组合。
   全局四分位仅作描述，不必宣称数学上无意义。
2. 分清「原始策略 score 的 IC」与「组合 final_score 的 IC」；以扣费收益率为主、绝对净收益为辅，
   控制仓位大小，并按交易日/标的处理重复与相关样本。
3. 分层不能免除样本要求：报告各层 n、有效交易日、分数离散度与不确定性；稀疏层标 `NOT_READY`。
   标准化 horizon 的价格收益只作辅助机会指标，不替代真实成交净收益。

### 1.4 【P0】亏损预算关闭，且已声明风险阈值不能视为生效

**已核实事实**

- session 5 冻结快照：`max_loss_budget=0`、`baseline_equity=100000`；
  `max_positions=10`、`max_position_pct=0.1`，已有槽位和单标的 sizing 约束。
- **不存在 `risk_control` 字段**，用 `.get()` 得到 None 不能证明“该风控被关闭”。
  `risk_budget` 也并非未设，实际含 `max_daily_drawdown=0.04/max_total_drawdown=0.15`；
  `app/` 未找到这两个键的执行读取，不能把 JSON 中的阈值当成已接入的保护。
  冻结字段见 `strategy_runtime.py:1134-1168`、`paper_trading_candidates.py:163-185`。
- `paper_trading_daily.py:459-494`、`paper_trading_intraday.py:2974-2999` 比较的是
  **`baseline_equity - broker.total_equity`**，达到预算后 `session.status=paused`，不按高水位止损、不主动清仓。
  账户查询失败会直接返回，不能仅凭预算为正验收保护有效。
- 盘中预算检查位于退出处理之前（`paper_trading_intraday.py:645-712`）；暂停后普通日级/盘中路径拒绝执行。
  **预算触发暂停后会连带停止常规 exit/time-stop 管理**，并非“不动交易语义”的低风险配置。

**权益口径更正**

`profit_high_water=113026.03` 是 Sweep 的调整后权益高水位：
`adj_equity=total_assets+withdrawn_total`（`paper_trading_sweep.py:1207-1208`）。
期末已提现 **6000**，调整后权益为 **102578.63**，相对该高水位回撤约 **−9.24%**。
原 −14.55% 将未加回提现的 96578.63 与调整后高水位直接比较，口径错误。
这仍不是经完整净值序列验证的最大回撤；其他入出金也须另行核对。

**裁决**

立即补风险状态审计，但撤回“直接设 8000–10000、补非空 risk_control 即可”的建议。
按当前代码账面基准亏损仅 3421.37，原候选值即使开启也不会立即触发，且提现会影响其损失计算。
实施前先明确：监控对象是本金亏损还是回撤、是否做现金流调整、触发后只禁买还是全暂停、
持仓如何继续保护、查询失败如何处置、冻结 session 如何变更及恢复。更新 Plan、获批后才实施；
未查到该预算“曾开启后被回退”的可验证记录，不据此假定不存在历史原因。

### 1.5 【P0：收益裁决】费用缺失不是只补一个字段就能修复

**证据**

- `trades.json` 共 958 个订单，其中 **545 个有实际成交数量；费用非空为 0/545**。
  0/958 可描述全表，但不能作为费用完整率分母；未成交撤单/过期单不应强制要求成交费用。
- `derive_trade_pnl_from_snapshot()`（`paper_trading_helpers.py:387-423`）按卖出价格减成本计算，
  返回 `pnl, pnl`，且已存在 PnL 时提前返回。**单独补 commission 不会自动修正 net 或既有归因**。
- 归因守恒是 `PaperTrade` 源值与归因分摊值分别比较（`paper_trading_attribution.py:305-350`），
  不是直接比较 gross 与 net；它仍能发现分摊错误，但无法发现源值共同漏费。
- 09-10 重放报告估算 108 笔费用 736.52、剩余差额 −14.35，仍为 `OBSERVATIONAL_ONLY`。
  原文“印花税万 5”与当前重放 `_fee()` 的**卖出千 1**不符（脚本 `160-164`，Plan §8 同口径）。
  该事实不证明模型符合 broker 实收费率；费率与收费范围必须单独核对，不在本文擅改模型。

**修复顺序提案**

1. 核实 broker 费用来源与是否包含佣金、印花税、过户费；按订单/成交聚合、币种与精度持久化，
   区分实际值、估算值、确认零费用和缺失，不能用 0 或非空估算冒充实费。
2. 统一买卖双边费用、部分成交/部分平仓及 FIFO 分摊的净收益口径；覆盖成交、对账、重试和归因读取路径。
3. 对历史 PnL/归因重算单独制定幂等、版本、备份与回滚方案；数据库回填需显式确认。
4. 同时验收费覆盖率、`gross - allocated_fees = net` 与账户现金流对账。仅有估算时仍标费用模型版本，
   不放行声称使用真实扣费收益的裁决；费用无关的结构检查、资源统计和 tail 零触发裁决继续执行。

### 1.6 【P1】impact 是负贡献调查重点，但 421 不是成熟样本或槽位占比

**订单与成交必须分列**（截至 09-11 的全会话）：

| primary 策略 | 买单数 | 有成交买单数 |
|---|---:|---:|
| impact_sweep_recovery | 184 | 149 |
| sector_leader_diffusion | 104 | 15 |
| opening_auction_continuation | 82 | 47 |
| dragon_tiger | 70 | 54 |
| intraday_execution_follow | 4 | 2 |
| announcement_event | 1 | 1 |
| hidden_accumulation | 1 | 1 |
| 合计 | 446 | 269 |

全会话确有 **7 个** primary 策略贡献成交买入，不能从 09-11 单日外推成 2 个。

| 策略 | 归因关联订单数 | API `net_pnl` 累计（未完整扣费） | API Sharpe |
|---|---:|---:|---:|
| impact_sweep_recovery | 421 | −2123.02 | −2.65 |
| intraday_execution_follow | 28 | −1085.05 | −10.19 |
| dragon_tiger | 120 | +2035.85 | +2.68 |
| sector_leader_diffusion | 199 | +1344.88 | +2.37 |
| opening_auction_continuation | 203 | +1122.20 | +1.36 |

`trade_count` 在每策略内按 trade_id 去重，但包含买卖及未成交订单，一单也可关联多个策略
（`paper_trading_attribution.py:163-234`）。非 unattributed 的策略计数相加是 **979**，
而去重订单为 **621**。所以 `421/621≈68%` 只能表示关联覆盖率，不能表示独占槽位、资金份额或 CLOSED 数。
Sharpe 来自日级 PnL 序列，不是标准化策略收益率，当前只能作辅助描述。

**逐问裁决**

- 问 1：现在即可做 P0 后、按 entry route/FIFO 归属的资金与槽位时间占用统计，不需要为描述事实等待离线重放；
  421 及负贡献足以提高调查优先级，尚不能证明资源占比异常。
- 问 5：P0 后 impact 的 API 归因累计为 **−2007.03**；原索引 8 日/CLOSED=51 本就未达现门槛且计数有冲突。
  仍缺同代际有效样本、费用及全约束重放，撤回“补费用即可裁决”。
- 不把停用、降权或 `SHADOW` 化称作 `ROBUSTNESS_ONLY`：这些会改变评分、独立族、开仓集合及资源分配，
  需要候选方案与副作用论证，不能用历史负贡献直接推出收益将改善。
- tail 问 2/4 按原有 10 个完整零触发交易日规则推进；09-15 只是最早预计日期，不是预先裁决。

### 1.7 【P0：样本裁决】累计索引已存在内部矛盾

`index.json` 读回：`round_trips.closed=51`，但 `score_buckets` 的 closed 合计仅 **45**；
缺 `entry260907`，`entry260911.n=6` 而当日只有 **4 笔成交买入**。
本轮按全会话实际成交数量、成交时间 FIFO 复算，09-02 后入场有 **56 个买入 lot、52 个已耗尽 lot、4 个未平 lot**；
它与索引 51 的差异尚无逐笔排除清单解释，不能直接把 52 改称合格 CLOSED。

**先从原始证据重建 lot id、纳入/排除原因、费用状态与代际，再读回重算索引和各桶守恒**。
SHA-256 一致只证明原始文件未变，不证明派生计数或经济口径正确。该项独立于配置代际改造，不能等调参后再处理。

---

## 2 功能与产品

### 2.1 【P1】活跃会话没有实时绩效指标

**证据**

- session 5 实测 `total_return: null`、`max_drawdown: null`（已运行 40 天）。
- `app/services/paper_trading_lifecycle.py:173`：docstring「关闭会话。active/paused 可关闭。
  计算 total_return 和 max_drawdown」——这两个字段**只在 close_session 时赋值**
  （唯一写入点在 :191 / :205）。
- 但 `app/static/index.html:484` 已有「最大回撤」表头 + `app/static/app.js:2268` 已有渲染逻辑
  ⇒ 前端对活跃会话**永远显示 dash**。
- 同时 `app/services/paper_trading_comparison.py:110` 又独立实现了 `compute_max_drawdown`
  ⇒ 两套指标逻辑并存，口径可能不一致。

**建议**

统一账户/会话绩效计算及 comparison 的收益口径，明确提现、其他入出金、费用、历史估值异常与观察时点。
先提供可读回的活跃态指标和新鲜度，再评估是否需要持久化投影；新增落库字段须同步幂等迁移。
Sweep 调整后高水位与未调整权益不得混用（§1.4），日快照缺失时不能以静默补零生成最大回撤。

### 2.2 【P2】`/api/strategies` 不暴露驱动行为的关键字段

**证据**：实测该接口返回 `code/status/holding_period` 等，但**不返回**
`time_stop_days`、`intraday_executable`、`execute_in_daily_flow`、`intraday_windows`。

**问题**：用户无法从 API 解释「为什么 `tail_execution_continuation` 从不在日级触发」
（答案是 `execute_in_daily_flow=False`）。补齐元数据有助于解释运行行为，但 API 未展示字段
不是 §1.1 持有期问题的执行根因；还须区分当前 registry 与入场时冻结的有效值。

### 2.3 【P1】参数裁决需要可重复重放，但不是所有观察的前置

**证据**

- 回测链路已按设计下线且明确「未来不会再加」（`architecture.md` 顶部）。
- 但参数裁决需求真实且反复出现：tail 阈值反事实、impact 参数、分数单调性。
- 当前已有 `.agents/skills/q-hunter-postmarket-review/scripts/postmarket_tail_replay.py`，
  通过 skill 人工执行；它主要处理 tail 阈值候选，不等同已覆盖 impact 权重等所有维度。
- 问 1 的资源描述与问 2/4 的零触发条件性结案不依赖收益重放；问 5 的因果调参则必须完成。

**建议**

不恢复已下线回测。先固定现有重放的输入、版本、输出与基线对账契约：时间顺序、mutex、
槽位/现金、T+1、time-stop、费用、失败收口和跨代初始状态。与 §1.5/§1.7 的数据修复并行推进；
是否迁入 `app/` 另按复用需求决定，不能把新建框架变成描述性观察的前置。

### 2.4 【P2】`min_turnover_rate` 配置项实际无效

**证据**：session 5 `input_manifest.selection_filter_notes` 自述:
「`selection_filters.min_turnover_rate` 当前未实现硬过滤，已降级跳过；换手率筛选目前仅由
`execution_prefilter` 按其内置阈值独立生效，**与此处配置值无关**」，而 group 4 确实配了
`min_turnover_rate: 0.02`。

**问题**：配了不生效的配置项比没有更危险。系统很诚实地在 manifest 里记录了，
但 UI 上用户看到的是一个「已配置」的筛选条件。建议要么实现，要么在 API/UI 显式标注 unsupported。

---

## 3 稳定性与工程

### 3.1 【P1】`execute-daily` 是同步阻塞端点，单次 1216 秒

**证据**

- `app/api/paper_trading.py:468-477`：`def execute_daily(...)` 直接内联调用
  `svc.daily.execute_daily(...)`，无任务队列。
- 实测 `daily_perf_probe`：`execute_daily_seconds: 1216.4`（≈20 分钟）。
- `app/core/config.py:196` 注释自述历史峰值：「实测 08-11 约 **4.8h**」，
  故 stuck 阈值被迫设为 `21600` 秒（6 小时）。

**问题**

1. 同步请求长时间占用工作线程并持有 Session 对象；是否持续占用数据库连接须另查事务生命周期。
2. 20 分钟请求有明显客户端/代理超时风险，但“必然超时”取决于具体配置；请求返回失败也不代表后台交易停止。
3. 6 小时 stuck 门槛过于粗糙，应与步骤心跳、超时和失败状态区分，不能当成唯一故障发现渠道。

**建议**

评估 `202 Accepted` + 持久任务状态/进度查询，复用现有运行状态和分步耗时。
必须保持交易日/session 幂等、重启恢复与订单对账；取消请求不等于撤销已成交交易。
异步化本身不会减少计算耗时，步骤心跳与超时阈值应另按真实耗时分布确定。

### 3.2 【P1】无数据库迁移工具

**证据**：当前未使用 Alembic；但 `app/db/engine.py:init_db()` 已有 `create_all` 之外的
`ALTER TABLE ... IF NOT EXISTS`、建表和索引 DDL（如 :54-85、:143-175）。
原“只能手工 SQL、仅靠 create_all”撤回；实际问题是缺少统一版本记录与迁移编排。

**建议**：先盘点既有幂等 DDL 与远端实际 schema，再评估 Alembic baseline，避免重复建表/改列。
引入迁移工具不等于数据可自动回滚；历史费用/归因回填、TimescaleDB 特性仍须专门备份与确认。

### 3.3 【P1】回归自动化需补齐，不能从文件命名推断核心链路无测试

**证据**

- 无 `.github/`；无 `.pre-commit-config.yaml`；`pyproject.toml` 无 ruff 配置
  （但 `.ruff_cache/` 存在 ⇒ 本地临时跑）。
- 规模比：`app/` **54,691** 行 / 118 模块 vs `tests/` **15,020** 行 / 33 文件。
- 原“没有同名测试文件，因此核心链路无测试”不成立：
  `tests/test_strategy_intraday_executability.py`、`tests/test_tail_execution_intraday_window.py`
  已引用盘中/日级实现；`tests/test_paper_service_layering.py` 也覆盖服务分层契约。
  本轮未运行测试，不宣称当前套件通过或已有完整行为覆盖。

**问题**

P0 结构语义仍需补明确定义的自动化覆盖矩阵，但盘后验证不是“唯一回归网”。
历史检查数量也非固定 16：09-02 为 PASS=11/WARN=1/SKIP=1，09-03 修正检查脚本后才重跑 16 PASS。
同时，检查器存在缺字段按零或跳过的边界，见适配分析 §5.2，不能把历史 PASS 扩展为所有路径已验收。

**建议**

在获批实施时，将可离线化的守恒/收口契约纳入既有测试与 CI，同时保留每日真实服务的结构、
数据质量、经济结果和跨版本状态验证。离线测试通过不能替代独立服务进程及持久状态的端到端证据。

### 3.4 【P2】356 处 `except Exception` 稀释了 fail-closed 的可靠性

**证据**：`app/` 中 356 处 `except Exception`（其中 11 处直接 `pass`）；
分布集中在 `paper_trading_intraday.py`(22)、`akshare_security_master_provider.py`(21)、
`api/paper_trading.py`(21)、`event_provider.py`(19)。

**问题**：部分宽泛捕获可能把预期缺数与代码缺陷压成同一种信号；总匹配数只是审查入口，
不能证明每处都有问题。应按生产调用链核对重抛、持久失败状态与告警，再判断是否影响 fail-closed。
运行时收口与盘后反查应互补，不能认为有了其中一个即可取消另一个。

**建议**：定义专用异常（如 `DataUnavailable`）承载预期缺数并计数；`except Exception`
仅用于真正的边界，且必须上报而非静默降级。

### 3.5 【P2】决策快照体量与保留策略

**证据**：25,641 条/日；单日导出 103.7MB；`decision_snapshot_retention_days=90`、
`retention_keep_linked=True`。

**估算**：按当前速度 90 天约 **230 万行**。建议确认 hypertable 分区 + 压缩策略已就绪，
否则保留窗口填满后写入放大会直接影响盘中 60 秒周期。

### 3.6 【P2】依赖未约束版本，而上游已发生过破坏性变更

**证据**：`pyproject.toml` 中 `akshare`、`requests`、`pytdx`、`baostock`、`openai` **均无版本约束**。
而 `architecture.md` 记录 akshare THS 成分股接口曾被移除导致断链（靠 stockdb boards 镜像修复）。

**问题**：`uv.lock` 提供了保护，但任何 `uv sync --upgrade` 可能静默改变数据源行为。

**建议**：给数据源类依赖加上下界；CI 中加 provider 契约冒烟测试。

### 3.7 【P2】Windows 侧单点依赖，且 bridge 无部署脚本

**证据**：`gmtrade_bridge_base_url=http://192.168.100.188:4400`；free-stockdb 依赖
Windows 侧 `stockdb.exe` + `数据更新.exe`；README 明确「`gmtrade_bridge/` 下无
Dockerfile/部署脚本」。

**问题**：bridge 不可用会影响交易链路；Windows 服务的部署与恢复流程需明确。
`stockdb_circuit_breaker_cooldown_seconds` 只保护 StockDB 数据访问，不是交易 bridge 的整体熔断或自恢复能力。

---

## 4 界面与交互

### 4.1 【P1】单文件 6147 行前端，零模块化

**证据**：`app/static/app.js` **6147 行 / 212KB**、195 个 `function`、**0 处 `import`/`export`**；
`index.html` 1153 行；`styles.css` 3785 行。无构建、无测试、24 个顶层全局变量。

**建议**：不必引框架。按页面（总览 / 编排 / 设置 / 人工审核 / 执行监控）拆为原生 ES modules，
`<script type="module">` 直接加载即可，零构建成本。

### 4.2 【P1】97 处 `innerHTML` 且零转义

**证据**：`app.js` 中 `innerHTML` 赋值 **97 处**，`escapeHtml` / `textContent` 出现 **0 次**。

**问题**：注入 DOM 的数据包含**外部不可信来源**——巨潮/东财公告标题、股票名称、LLM 生成的
事件摘要。虽为内网单用户，但公告标题是典型的不可信输入。

**建议**：加统一 `esc()` 工具并强制走它；纯文本字段改用 `textContent`。

### 4.3 【P2】盘中看板无自动刷新

**证据**：`app.js` 中 `setInterval` / `setTimeout` 轮询 **0 处**；51 处 `addEventListener`
（全部为手动交互）。

**问题**：一个盘中每 60 秒 tick 的实时系统，看板必须手动刷新才更新。
后端已有 `/api/paper-trading/runtime-overview` 与 `/api/system/runtime-health`，成本很低。

**建议**：总览页与执行监控页加轮询（盘中 15–30 秒，盘后停），或用 SSE。

### 4.4 【P2】渲染与事件绑定耦合在巨函数中

**证据**：仅 4 处 `fetch` 封装（`app.js:123/131/144/154`，对应 GET/POST/PUT/DELETE），
但 195 个函数里渲染字符串拼接与事件绑定混写 ⇒ 加一个字段需要改多处。

---

## 5 文档治理

**做得好**：盘后验证证据链、门槛化裁决、fail-closed 语义、`input_manifest` 自述限制
（如 §2.4 的 `min_turnover_rate` 自曝无效）——这些都是高水准实践，应保留。

**风险点**

1. `docs/common/architecture.md` **142KB 单文件**，顶部叠加 5 段互相覆盖的
   「已退役 / 止血公告 / 状态同步」历史注记，正文 ASCII 架构图仍写 `(17 built-in)`
   而 README 写「18 个内置策略」——口径已漂移。
2. `docs/harness/` 下 25 份日期命名报告，其中 8 份是 `postmarket-verification-2026090X`
   逐日报告，与「长期设计文档」混放在同一目录。
3. `architecture.md` 引用的 `docs/common/Q-Hunter项目vs文档差距与可优化点分析报告.md`
   **已不存在**（被删除但引用未清理）。

**建议**：`architecture.md` 拆为「当前架构（无历史注记）」+「变更史」两份；
`docs/harness/` 按 `daily/` 与 `plans/` 分子目录。

---

## 6 建议执行顺序

**第一批：立即推进证据与监控治理，不等 tail 结案**

1. 风险生效审计、现金流调整后的经济指标、费用完整性和 OPEN/ADD 分口漏斗（§1.2/§1.4/§1.5）。
2. 重建索引的逐笔纳入/排除账与计数守恒，阻止错误成熟度继续累加（§1.7）。
3. 建立配置/行为代际、分析版本及跨代持仓规则；补检查器缺字段与覆盖率缺口，见适配分析 §4/§5。
4. 参数重放准备、分层 IC 和持有期退出原因调查并行；数据不足则明确哪一层不可裁决，不整批停做。

**第二批：交易行为或持久数据变更，必须先明确副作用与取得批准**

5. 费用→PnL→归因链路改造及历史重算（§1.5）；备份、幂等、迁移与回滚另行确认。
6. 账户亏损预算/回撤保护：先定现金流口径、只禁买或全暂停、持仓保护和失败行为，再讨论具体值（§1.4）。
7. 冷却、退出、impact 阈值/权重或 SHADOW 化仅在对应证据达标后提案；不以“健壮性增强”规避授权。

**可并行的工程与界面改进**

8. 前端安全渲染、策略行为元数据与统一活跃态绩效（§4.2/§2.2/§2.1）。
9. 长任务状态管理、迁移版本化、既有测试/CI 与运行态守卫补齐（§3.1~§3.3）。
10. 前端模块拆分等结构整理按最小范围推进，不作为风险与数据修复的前置。

**明确不做的预设**

- 不预定 09-15 tail 必然结案或 09-16 自动启用亏损预算。
- 不为满足观察门槛而调 `tail_vol_threshold/open_threshold`、权重、槽位或现金。
- 不因等待 tail 第 10 日而延后必要风险处置；不相关的监控改造不改变样本形成。
- 本文仅更新分析结论；正式 Plan、skill/脚本实现、生产部署和数据库迁移仍须分别按授权推进。

---

## 7 后续文档

- `docs/harness/postmarket-skill-adaptation-analysis-20260912.md`
  —— 盘后观察 skill 在本报告落地后的存续判断与改造提案。
   含逐问裁决、配置/行为代际与分析版本、跨代持仓、检查项阻断范围及可复用评审规则。
   两文已对齐订单/成交/样本、OPEN/ADD、费用、提现与风险执行口径；不再保留初稿互相矛盾的执行建议。
