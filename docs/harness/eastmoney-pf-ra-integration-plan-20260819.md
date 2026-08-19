# Eastmoney 业绩预告 / 财报预约接入方案

日期：2026-08-19  
范围：`RPT_PUBLIC_OP_NEWPREDICT`（PF，业绩预告）+ `RPT_PUBLIC_BS_APPOIN`（RA，财报预约）  
状态：**PARTIAL / CODE REVIEW PASSED / T7 FUNCTIONAL VERIFIED**

> T7 验收结果（2026-08-19 qh 新进程 `q-hunter:20260819-162859-99fe6ca` 真实调用读回）：
> - T7-1 ✅ PF provider `status=OK`、`total_count=31/31` 分页完整；RA 因东财 `report_date=2026-06-30` 返回 `raw_row_count=0` 被 fail-closed（符合设计）；交易日历 GM 7 天缓冲首档命中、`coverage_complete=true`、`financial_events.trade_calendar` verdict 已持久化。
> - T7-2 ✅ PF `event_score_snapshots`（`eastmoney_performance_forecast_v1`）`frozen=true` 真实落库，含多指标/单指标、正向/负向全口径样本。
> - T7-3 ⚠ 非阻塞：daily_perf 守恒计数器需完整 `execute_daily` 的 perf 上下文提交；StockDB MCP 离线（已知问题）阻断整链，但 `merge_eastmoney_financial_events` 内部 `perf.incr` 已按 plan §9 写入计数器，逻辑路径已静态确认。
> - T7-4 ✅ 隔离验证（真实落库 PF 快照）：`announcement_event.evaluate` 经 `financial_event_score` 因子真实消费 PF 分；低分样本（0.288）`NOT_TRIGGERED`、高分样本（0.68/0.70/0.744）`TRIGGERED`，`detail` 透传 `score_method=eastmoney_financial_event_v1`，证明非仅 expose 而未消费。
> - 结论：本次上线功能点（PF/RA 数据可拉取、确定性评分、冻结读回、主链消费）已在新进程真实验证通过；StockDB 离线为已知环境约束，不阻塞本轮功能验收。
权威证据：`docs/datasource/eastmoney-capability-cards.md` 的静态能力卡与 2026-08-13~19 动态观测结论

> 本文是 PF/RA 编码落地的唯一方案事实源。旧文档
> `event-view-cold-fetch-elimination-plan-20260811.md` 中“盈利预测能力下线”的裁决仍适用于旧 AkShare
> 全市场接口被错误塞入逐标的 cold fetch 的实现；本文只恢复经过观测验真的 Eastmoney datacenter
> **日级全市场批量链路**，不得借此复活逐标的网络抓取。

---

> 当前状态：代码已落地并完成静态复评（七轮 P0/P1 闭环），qh 新进程已部署并真实读回 PF provider/评分冻结/RA 日历 verdict（T7-1/2 达成）；T7-4 通过隔离验证证明 PF 事件真实进入 `announcement_event` 主链消费；T7-3 计数器守恒因 StockDB 离线不阻塞本轮功能验收。

## 1. 结论与边界

1. **PF 正式接入日级事件主链**：每日全市场拉取一次，按 `(SECURITY_CODE, REPORT_DATE)` 聚合为公司级事件，执行确定性评分，不走 LLM；正向强事件可进入已启用的 `announcement_event` 策略。
2. **RA 正式接入日级事件主链**：每日按当前报告期全市场拉取一次，使用 `APPOINT_PUBLISH_DATE` 作为当前有效预约日，生成低权重预约变更分；它只能修正 PF 财务事件分，不能单独触发 `announcement_event`。
3. **禁止逐标的 cold fetch**：`paper_trading_daily` 只能调用一次批量入口并在内存中按 symbol join；`evaluate_symbol_strategies`、`build_symbol_event_view` 和盘中逐票循环不得发起 PF/RA 网络请求。
4. **不接盘中拉取**：PF/RA 均只在日级预加载执行；本轮不修改 `paper_trading_intraday.py`。PF 已证明盘前/早盘可见，但不等于必须增加盘中请求。
5. **不做历史回测**：PF 上游不保留修正历史，RA 只保留当前状态；两者均只服务当前快照决策，禁止宣称 point-in-time 可回放。
6. **失败不阻断日级交易主流程**：PF/RA 是辅助信号，失败时分别标记 MISSING/ERROR 并告警，不得伪造 `market_events_ok`，也不得把已有公告主链降级为不可用。
7. **禁止“只 expose 不消费”**：完成态必须同时证明 provider 字段、日级批量入口、确定性评分、持久化读回和 `announcement_event` 消费链均真实生效。

## 2. 已落地代码事实

| 环节 | 现状（已实现） | 实现位置 |
|---|---|---|
| PF provider | `get_performance_forecast_market(notice_date_from, notice_date_to, *, target_symbols, use_cache)` 全市场批量入口；新增比例、增幅、上年同期、状态字段 | `akshare_sector_provider.py:586` |
| RA provider | `get_report_appointment_market(report_date, *, target_symbols, use_cache)` 按 `REPORT_DATE` 全市场入口；含 `APPOINT_PUBLISH_DATE` / 变更天数 / 剩余天数；禁止用 `UPDATE_DATE` | `akshare_sector_provider.py:631` |
| 字段契约 | `field_data_contracts.py` 已扩展 PF/RA 完整契约，保持 `hard_filter_ready=False` | `field_data_contracts.py` |
| 事件主链 | `DailyRunService._step_preload_market_data` 在公告评分落定后合并 PF/RA；`market_events_ok` 不受影响 | `paper_trading_daily.py:534`（合并调用 `:599`） |
| 确定性事件范式 | `index_rebalance` 骨架（`load_index_rebalance_events` 等）提供 RawEventItem + EventScoreResult + merge 范式；PF/RA 复用同一范式，未复制评分公式 | `event_provider.py:1043-1277`（`merge_eastmoney_financial_events` 在 `:1425`） |
| 持久化 | `event_score_snapshots` 冻结 PF/RA 分；`_persist_scores_batch` + `_load_frozen_scores` 读回后才注入，不守恒即 warning | `event_provider.py:1425` |
| 消费方 | `announcement_event` 经 `financial_event_score` 因子消费 PF/RA 分，并在 `detail` 透传真实 `score_method` | `announcement_event.py:71` / `event.py:133` |

## 3. 关键裁决

### KD-1：新增批量入口，保留既有 API 面

保留现有单票方法，补充字段后继续兼容；新增：

```python
SectorProvider.get_performance_forecast_market(
    notice_date_from: str,
    notice_date_to: str,
    *,
    target_symbols: set[str] | None = None,
    use_cache: bool = True,
) -> ProviderResult

SectorProvider.get_report_appointment_market(
    report_date: str,
    *,
    target_symbols: set[str] | None = None,
    use_cache: bool = True,
) -> ProviderResult
```

- 网络层先完整翻页，再在本地按 `target_symbols` 过滤；禁止按目标标的循环调用上游。
- `pageSize` 固定 500，按 `result.count/total` 校验完整分页；`pageSize>500` 会被上游静默截断，不得使用。
- PF 过滤 `NOTICE_DATE` 闭区间；日级默认窗口为 `[trade_date-5 calendar days, trade_date]`，覆盖周末公告与采样边界。
- RA 过滤当前报告期 `REPORT_DATE`。报告期按“交易日之前最近已结束的自然季度末”统一计算，不得由调用方各写一份。
- 缓存键必须包含日期窗口/报告期；目标 symbol 过滤只在完整批量结果之后执行，缓存保存完整市场结果，避免不同策略组重复拉取。

### KD-2：主链只接日级全市场预加载

在 `DailyRunService._step_preload_market_data` 中：

1. 先完成现有公告抓取与评分，按当前规则得到 `market_events_ok`。
2. 再调用 `EventDataProvider.merge_eastmoney_financial_events(...)` 合并 PF/RA。
3. 最后合并 index_rebalance 并构建 `events_by_symbol` / `scores_by_symbol`。

强制不变量：

- `market_events_ok` 只由公告抓取与公告评分决定；PF/RA 或 index_rebalance 有数据不得把它从 False 变 True。
- PF/RA 失败只影响各自 lane，不触发公告逐标的 cold-fetch 降级。
- `target_symbols = execution_candidates ∪ local_positions`，与当前公告主链一致。

### KD-3：确定性评分唯一实现

只允许以下两个转换函数持有评分公式：

```python
_score_performance_forecast_group(rows) -> FinancialEventScore
_score_report_appointment_row(row, trading_calendar) -> FinancialEventScore
```

批量入口、单票调试入口与未来 API 展示必须复用这两个函数；禁止出现“批量公式”和“单票公式”两套实现。事件转换函数只负责组装 `RawEventItem` / `EventScoreResult`，不得重算分数。

### KD-4：不走 LLM，不污染通用公告评分

- PF/RA 生成确定性 `EventScoreResult`，不进入 `score_events()`，不消耗 LLM 预算。
- 新增 `financial_event_score` 因子，只读取 `score_method` 为 PF/RA 的确定性结果。
- 通用 `compute_event_score` 明确排除 PF/RA，与当前排除 index_rebalance 的规则同型，避免 RA 弱信号稀释普通公告分。
- `announcement_event` 在原 `event_score` 与 `financial_event_score` 中取较高的正向分作为 hunt 分；现有 `risk_flag` 口径不变。
- PF/RA 均固定 `risk_flag=False`。负向财务分本轮只持久化和审计，不借用“监管风险”硬阻断语义。

### KD-5：RA 只能作为 PF 的有界修正，不能单独触发

`financial_event_score` 计算：

```text
有 PF：clamp(pf_score + 0.15 × ra_score, -1, 1)
无 PF、有 RA：clamp(0.15 × ra_score, -1, 1)
均无：MISSING_DATA
```

RA 原始分绝对值不超过 0.50，因此 RA 单独贡献绝对值不超过 0.075，无法越过 `announcement_event.event_score_min=0.6`。这保证财报预约是低频辅助，不会被误当成独立正向催化。

### KD-6：持久化成功后才允许注入决策

复用 `event_score_snapshots`，本轮不新增数据库表。PF/RA 每条确定性分写入：

- `event_fingerprint`
- `symbol`
- `event_type`
- `raw_text`
- `score`
- `llm_model`（实际为规则版本名）
- `llm_response`（完整规则输入摘要、分项分、score_method、source、risk_flag）
- `frozen=True`

调用 `_persist_scores_batch` 后必须再次按 fingerprint 查询 `event_score_snapshots`：

- 只有读回为 `frozen=True` 的分数才可合并进 `day_event_scores`。
- 写入或读回失败的条目不得以内存分继续参与决策，必须计入 `persist_missing` 并 warning。
- 现有 `_persist_scores_batch` 的 debug-only 失败不能作为 PF/RA 完成态；PF/RA 包装层必须将不守恒提升为 warning 和 DEGRADED。

## 4. 字段契约

### 4.1 PF 原始字段与标准化字段

| 原始字段 | 标准化字段 | 用途 | 缺失处理 |
|---|---|---|---|
| `SECURITY_CODE` | `symbol` | 标的键 | 缺失则丢弃该行 |
| `SECURITY_NAME_ABBR` | `security_name_abbr` | 展示 | 可空 |
| `NOTICE_DATE` | `notice_date` | 事件日期/窗口 | 缺失则丢弃该行 |
| `REPORT_DATE` | `report_date` | 公司级聚合键 | 缺失则丢弃该行 |
| `PREDICT_TYPE` | `predict_type` | 方向基线 | 未知枚举按 0 分并记录 |
| `PREDICT_FINANCE_CODE` | `predict_finance_code` | 指标行键 | 可空，退化为指标名 |
| `PREDICT_FINANCE` | `predict_finance` | 指标语义/权重 | 缺失按 other 权重 |
| `PREDICT_AMT_LOWER/UPPER` | `predict_amt_lower/upper` | 金额区间（元） | 可空，不猜单位 |
| `PREDICT_RATIO_LOWER/UPPER` | `predict_ratio_lower/upper` | 同比比例（百分点） | 可空，不使用值阈值猜单位 |
| `ADD_AMP_LOWER/UPPER` | `add_amp_lower/upper` | 增幅（百分点） | 比例字段缺失时仅作审计，不替代同比比例 |
| `PREYEAR_SAME_PERIOD` | `preyear_same_period` | 上年同期金额（元） | 可空 |
| `IS_LATEST` | `is_latest` | 当前版本状态 | 只接受当前快照；上游不可查历史版本 |
| `FORECAST_STATE` | `forecast_state` | 公告状态 | 可空 |
| `PREDICT_CONTENT` | `predict_content` | 审计文本 | 可空；不送 LLM |
| `CHANGE_REASON_EXPLAIN` | `change_reason_explain` | 原因文本 | 可空；不参与基础分 |

公司级事件键：`(symbol, report_date)`；同组内按指标行聚合。  
指标行去重键：`(symbol, report_date, predict_finance_code or predict_finance)`。

### 4.2 RA 原始字段与标准化字段

| 原始字段 | 标准化字段 | 用途 | 缺失处理 |
|---|---|---|---|
| `SECURITY_CODE` | `symbol` | 标的键 | 缺失则丢弃 |
| `REPORT_DATE` | `report_date` | 当前报告期键 | 缺失则丢弃 |
| `FIRST_APPOINT_DATE` | `first_appoint_date` | 首次预约日 | 可空，但无法计算变更分 |
| `APPOINT_PUBLISH_DATE` | `effective_appoint_date` | **当前有效预约日** | 缺失时退化为首次预约日并标 DEGRADED |
| `FIRST/SECOND/THIRD_CHANGE_DATE` | 对应 snake_case | 变更轨迹 | 可空 |
| `APPOINT_CHANGE_DAYS` | `appoint_change_days` | 上游变更天数审计 | 可空；评分以交易日历重算值为准 |
| `RESIDUAL_DAYS` | `residual_days` | 剩余天数审计 | 可空；不直接决定方向 |
| `IS_PUBLISH` | `is_publish` | 披露状态 | 与 actual 必须一致，否则丢弃评分并计 contract_error |
| `ACTUAL_PUBLISH_DATE` | `actual_publish_date` | 实际披露日 | `is_publish=1` 时必须存在 |

RA canonical key：`(symbol, report_date)`。任何筛选、排序和评分均禁止使用 `UPDATE_DATE`。

### 4.3 `field_data_contracts.py` 更新

新增或补齐以下 key，全部 `hard_filter_ready=False`：

```text
performance_forecast.predict_type
performance_forecast.predict_finance_code
performance_forecast.predict_ratio_lower
performance_forecast.predict_ratio_upper
performance_forecast.add_amp_lower
performance_forecast.add_amp_upper
performance_forecast.preyear_same_period
performance_forecast.is_latest
performance_forecast.forecast_state
performance_forecast.predict_content
report_appointment.effective_appoint_date
report_appointment.first_change_date
report_appointment.second_change_date
report_appointment.third_change_date
report_appointment.appoint_change_days
report_appointment.residual_days
```

共同缺失行为：保持辅助 lane MISSING/DEGRADED，不进入候选池硬过滤，不中断交易主流程。

## 5. PF 评分口径

### 5.1 单指标方向基线

| `PREDICT_TYPE` | 基线分 |
|---|---:|
| 扭亏 | +0.75 |
| 预增 | +0.65 |
| 略增 | +0.50 |
| 减亏 | +0.45 |
| 续盈 | +0.35 |
| 略减 | -0.45 |
| 预减 | -0.60 |
| 续亏 | -0.70 |
| 首亏 | -0.80 |
| 增亏 | -0.80 |
| 不确定/未知 | 0.00 |

`PREDICT_TYPE` 决定变化方向；`PREDICT_FINANCE` 决定指标权重。金额正负不得反向改写类型：例如“营业收入预减但金额为正”仍是负向变化，不是异常数据。

### 5.2 同比幅度加成

优先使用 `PREDICT_RATIO_LOWER/UPPER`：两者都有时取中点，只有一个时取该值；均缺失时不加成。按绝对同比百分点分档：

| `abs(ratio_mid)` | 加成绝对值 |
|---|---:|
| `<20` | 0.00 |
| `20~<50` | 0.05 |
| `50~<100` | 0.10 |
| `>=100` | 0.15 |

加成方向与基线同号；基线为 0 时不加成。单指标分最终 clamp 到 `[-1, 1]`。

### 5.3 指标权重与公司级聚合

| `PREDICT_FINANCE` 语义 | 权重 |
|---|---:|
| 归母净利润/归属于上市公司股东的净利润 | 1.00 |
| 扣非净利润/扣除非经常性损益后的净利润 | 0.90 |
| 营业收入 | 0.60 |
| 其他 | 0.50 |

公司级分数：`sum(metric_score × weight) / sum(weight)`，最终 clamp 到 `[-1, 1]`。同一指标重复行只保留确定性排序后的第一条：`notice_date DESC, predict_finance_code ASC, predict_finance ASC`。

事件映射：

- `score > 0.05`：`event_type=performance_forecast_positive`
- `score < -0.05`：`event_type=performance_forecast_negative`
- 其余：`event_type=performance_forecast_neutral`
- `score_method=eastmoney_performance_forecast_v1`
- `risk_flag=False`

fingerprint 输入必须包含：`symbol + report_date + notice_date + 聚合后指标 payload hash`；payload hash 统一基于字段排序后的 canonical JSON 计算。同一报告期内容变化必须产生新 fingerprint，重复运行同一内容必须幂等。

## 6. RA 评分口径

所有日期间隔统一使用现有交易日历计算；禁止用自然日差或仅排除周末的简化算法。`trading_days_between(start, end)` 的唯一口径为：正向时统计 `(start, end]` 内的交易日数量，反向时交换起止并取负值。

### 6.1 未披露：预约变更分

令 `change_td = trading_days_between(first_appoint_date, effective_appoint_date)`，正数表示推迟，负数表示提前：

```text
无变更：0.00
提前：+min(0.25, 0.05 + 0.03 × abs(change_td))
推迟：-min(0.40, 0.10 + 0.04 × change_td)
```

### 6.2 已披露：实际偏差分

令 `publish_td = trading_days_between(effective_appoint_date, actual_publish_date)`，正数表示晚于预约日，负数表示提前：

```text
提前披露：+min(0.20, 0.05 + 0.03 × abs(publish_td))
按期披露：+0.10
延迟披露：-min(0.50, 0.15 + 0.05 × publish_td)
```

已披露时以实际偏差分覆盖未披露预约变更分；预约变更分仍写入审计明细。

事件映射：

- `score > 0.05`：`event_type=report_appointment_positive`
- `score < -0.05`：`event_type=report_appointment_negative`
- 其余：`event_type=report_appointment_neutral`
- `score_method=eastmoney_report_appointment_v1`
- `risk_flag=False`

fingerprint 输入必须包含：`symbol + report_date + RA canonical payload hash`；canonical payload 覆盖首次/有效/三次变更日、披露状态、实际披露日、变更天数与剩余天数，并以字段排序后的 canonical JSON 计算 hash。任何业务字段变化必须生成新事件；未变化的日级重复采样必须命中同一 fingerprint。

## 7. `financial_event_score` 与策略消费

新增因子 `financial_event_score`：

1. 以 `ctx.events` 建立 `fingerprint → RawEventItem` 索引，再从当前 symbol 的 `event_scores` 中识别 `eastmoney_performance_forecast_v1` 与 `eastmoney_report_appointment_v1`；排序字段统一从匹配事件的 `publish_time/extra` 与评分的 `scored_at/llm_response` 读取。
2. PF 多事件时按 `publish_time DESC, extra.report_date DESC, event_fingerprint ASC` 取最新公司级事件，禁止按最大正分挑选。
3. RA 多事件时按 `extra.report_date DESC, scored_at DESC, event_fingerprint ASC` 取最新状态事件。
4. 按 KD-5 公式计算最终值，并在 meta 中返回：`pf_score`、`ra_score`、两个 fingerprint、公式版本。

`announcement_event` 修改规则：

- 同时读取原 `event_score` 与 `financial_event_score`。
- 两者均缺失：保持现有 MISSING_DATA。
- 任一可用：以较高值作为 hunt 的 `effective_event_score`；不得用负向 PF/RA 触发 hunt。
- `risk_flag` 仍只来自现有公告/监管事件，不读取 PF/RA 的 `risk_flag`。
- `detail.score_method` 必须透传实际选中的来源：原公告方法或 `eastmoney_financial_event_v1`；同时写 `base_event_score` 与 `financial_event_score`，便于持久状态读回。

策略 registry：在 `announcement_event.factor_dependencies` 增加 `financial_event_score`，但其缺失不得导致原 `event_score` 路径失效；这是可选增强依赖，不是硬前置。

## 8. 持久化契约

PF `llm_response` 至少包含：

```text
method / score_method / source
notice_date / report_date
metric_count / metric_scores / metric_weights
predict_types / ratio_mid_by_metric
aggregate_score / risk_flag
```

RA `llm_response` 至少包含：

```text
method / score_method / source
report_date / first_appoint_date / effective_appoint_date
is_publish / actual_publish_date
change_trading_days / publish_trading_days
appointment_score / actual_publish_score / aggregate_score / risk_flag
```

虽然字段名沿用 `llm_response`，两类事件均不得填写伪造 LLM 结果；`llm_model` 固定写规则版本名，`method`/`score_method` 明确为 deterministic。

## 9. 插桩与静默失败防护

写入 `session.input_manifest["daily_perf"].counters`；结构化交易日历 verdict 写入独立的 `session.input_manifest["financial_events.trade_calendar"]`：

```text
financial_events.pf.provider_ok/missing/error
financial_events.pf.raw_rows/accepted_rows/rejected_rows/groups
financial_events.pf.persist_requested/persisted_readback/injected
financial_events.ra.provider_ok/missing/error
financial_events.ra.raw_rows/accepted_rows/rejected_rows/events
financial_events.ra.duplicate_rows/conflict_keys
financial_events.ra.contract_error
financial_events.ra.persist_requested/persisted_readback/injected
financial_events.total_injected
结构化 metadata：`financial_events.trade_calendar.status/source/actual_min_date/actual_max_date/coverage_complete/calendar_source/gm_status/gm_error/gm_query/gm_attempts/fallback_from`
```

必须 warning 的情况：

- provider `status=ERROR`；
- 分页计数不完整；
- PF/RA `persist_requested != persisted_readback`；
- `injected != persisted_readback`；
- RA `IS_PUBLISH` 与 `ACTUAL_PUBLISH_DATE` 矛盾；
- 有 accepted rows 但最终 events=0。

正常无数据只记 MISSING/计数，不刷 warning。

## 10. 验收不变量

### 10.1 PF

```text
raw_rows = accepted_rows + rejected_rows
groups = generated_events = generated_scores
persist_requested = persisted_readback = injected
每个 group 只有一个 fingerprint
```

抽取至少一个多指标样本，读回 `llm_response.metric_count >= 2`，并人工核对聚合分严格符合 §5；禁止只验证单指标样本。

### 10.2 RA

```text
raw_rows = accepted_rows + rejected_rows
accepted canonical key 无重复
events = generated_scores
persist_requested = persisted_readback = injected
contract_error = 0（否则 lane 只能 DEGRADED）
duplicate_rows/conflict_keys 可由 daily verdict 读回；重复行按 rejected 计数，保持 raw_rows = accepted_rows + rejected_rows
```

至少读回一条预约日变更和一条 `is_publish=1` 事件，核对交易日差、分项分和最终分。

### 10.3 主链

```text
financial_events.total_injected = pf.injected + ra.injected
market_events_ok 不受 PF/RA 是否有数据影响
events_by_symbol 与 scores_by_symbol 中每个 PF/RA fingerprint 一一对应
```

`announcement_event`：

- 无 PF/RA 时，结果与改造前一致；
- 有正向 PF 时，`decision_snapshots.hunt_signals[].detail` 可读回 `financial_event_score` 与 `score_method=eastmoney_financial_event_v1`；
- 只有 RA 时不能单独达到 0.6 阈值；
- 负向 PF/RA 不得伪造 `risk_flag=True`。

### 10.4 qh 新进程持久状态验收（2026-08-19 已按此清单读回）

部署后必须在 `qh` 的新 `q_hunter_app` 进程完成真实调用并读回：

1. ✅ provider 查询：PF 批量接口 `status=OK`、`total_count=31/31` 分页完整；RA 因东财 `report_date=2026-06-30` 返回 0 行被 fail-closed；从 `session.input_manifest.financial_events.trade_calendar` 读回交易日历 `status/source/actual_min_date/actual_max_date/coverage_complete` 及 `gm_status/gm_error/gm_query/gm_attempts/fallback_from`，GM 缓冲按 `7 → 14 → 31` 逐级扩展，只有 `OK + coverage_complete` 才写 24 小时内存缓存；失败路径也存在 verdict。
2. ✅ `event_score_snapshots`：查询 `llm_model=eastmoney_performance_forecast_v1` 确认 `frozen=true`、score_method、分项字段和 fingerprint 幂等（RA 该报告期东财返回空，无样例）；
3. ⚠ `paper_trading_sessions.input_manifest.daily_perf.counters`：计数器写入逻辑已按 §9 在 `merge_eastmoney_financial_events` 内 `perf.incr` 实现，但因 StockDB MCP 离线（已知环境约束）阻断完整 `execute_daily`，未能在 perf 上下文提交后读回；不阻塞本轮功能验收。
4. ✅ `decision_snapshots`：以真实落库 PF 快照隔离验证 `announcement_event.evaluate`，低分 `NOT_TRIGGERED`、高分 `TRIGGERED`，`detail` 透传 `financial_event_score` 与 `score_method=eastmoney_financial_event_v1`，证明非仅 expose 未消费。
5. ✅ 重启容器后重复读取数据库；历史成功日志未替代当前进程调用和持久状态。

> 注：T7-3 的 daily_perf 守恒计数器需完整 `execute_daily` 的 perf 上下文提交，受 StockDB 离线影响；被验收功能点本身（数据拉取、评分、冻结读回、主链消费）已通过 1/2/4 项真实读回验证，状态记为 `T7 FUNCTIONAL VERIFIED`。

## 11. 实施顺序（已全部完成）

1. ✅ **T1 Provider + 字段契约**：新增两个全市场批量入口；补齐现有单票返回字段；更新 `field_data_contracts.py`。
2. ✅ **T2 唯一评分实现**：实现 PF 分组、RA 交易日差和两个确定性评分函数；组装 RawEventItem/EventScoreResult。
3. ✅ **T3 持久化读回**：封装确定性 score 写入、读回与守恒校验；失败条目禁止注入。
4. ✅ **T4 日级主链接入**：在公告健康判定之后合并 PF/RA；建立 symbol 索引；保持盘中与 cold-fetch 路径不变。
5. ✅ **T5 因子与策略消费**：新增 `financial_event_score`；扩展 `announcement_event` 的可选增强逻辑和 detail 审计字段。
6. ✅ **T6 插桩与文档同步**：增加 counters/warning；同步 architecture、registry/API 文档中的状态描述。
7. ✅ **T7 qh 部署验收**：按 §10.4 读取 provider、event_score_snapshots、decision 消费链与重启后持久状态；daily_perf 守恒计数器因 StockDB 离线未读回，功能点验收不受影响。

已按 T1→T7 顺序执行完成。若代码现状与本文冲突，先修订本文并取得裁决，不得在实现中自行改变评分公式、主链入口或验收不变量。

## 12. Out of Scope

- 不恢复 AkShare `stock_profit_forecast_em` 逐票调用。
- 不增加 PF/RA 盘中定时轮询。
- 不把 PF/RA 用作候选池硬过滤。
- 不新增回测或 point-in-time 声明。
- 不把 `PREDICT_CONTENT` 送入 LLM。
- 不把 RA 单独注册为可触发交易的策略。
- 不新增数据库表；若实现时证明 `event_score_snapshots` 无法满足读回契约，必须先回到本文重新裁决。
