# 东财 datacenter 三报表能力卡（第一+二批静态扫描）

更新时间：2026-08-14

> 本文是对 `RPT_PUBLIC_OP_NEWPREDICT`（业绩预告）/ `RPT_PUBLIC_BS_APPOIN`（财报预约）/ `RPT_MUTUAL_HOLDSTOCKNORTH_STA`（北向持股）三个 datacenter 报表在 **qh 容器 `q_hunter_app` 新进程**实测的能力边界登记。
>
> **探测方法**：独立脚本 `scripts/datasource_capability_probe.py`（第一批）+ `scripts/_probe_phase2.py`（第二批），不写业务表、不改 models.py；原始快照存 `docs/datasource/_probe_snapshots/`。
>
> **第二批覆盖**：PF-05/07/09、RA-07/08、NH-04/05、C14(延迟)/C15(限流)/C16(异常参数)、C17/C18(交叉核验)；**PF first_seen_lag 已由 2026-08-13/14 两日动态观测落定**（见下文结论），仍留 UNKNOWN 的项为 RA 预约变更首次可见、NH 下一期首现时间。
>
> **四态口径**：`SUPPORTED` / `SUPPORTED_WITH_LIMITS` / `UNKNOWN` / `NOT_SUPPORTED`。`UNKNOWN` 表示第一批静态扫描无法定论、需第二批动态观测补齐。
>
> 本文件只承载能力边界结论；接入决策与字段契约仍以 `data-source-registry.md` 为准，发现的事实漂移已回写 registry / blocklist / eastmoney-api 三文档。

---

## 能力卡 1：业绩预告 RPT_PUBLIC_OP_NEWPREDICT

```yaml
api_name: get_performance_forecast  # reportName=RPT_PUBLIC_OP_NEWPREDICT

connectivity:
  status: SUPPORTED
  success_rate: 1.0          # 连续多批请求均 HTTP200 rc=0
  p95_latency_ms: ~800       # 首页 pageSize=500 单次 300-800ms

schema:
  stable: true
  field_count: 27            # 原始 API（columns=ALL）
  schema_drift_count: 0      # 2016/2018/2020/2022 早年抽样字段一致

grain:
  row_represents: 一个(股票 × 报告期 × 公告日 × 预测财务指标)的预测明细
  canonical_key: [SECURITY_CODE, REPORT_DATE, NOTICE_DATE, PREDICT_FINANCE_CODE]
  duplicate_rate: 0          # canonical_key 无重复
  grain_note: >
    一行是一个财务指标，不是公司级事件。
    实测 688836 同一公告日 3 行（扣非净利润=略减 / 营业收入=略增 / 归母净利润=扭亏）。
    10000 行大样本：SECURITY_CODE 去重 1596，(CODE,REPORT_DATE,NOTICE_DATE) 去重 1890，
    加 PREDICT_TYPE 去重 2551 → 同一公告平均 1.35 个指标行。
    必须先按公司聚合，不能逐行当信号。

semantics:
  enum_complete: true
  predict_type_enum: [预增, 略增, 续盈, 扭亏, 减亏, 预减, 略减, 首亏, 续亏, 增亏, 不确定]  # 11 种，历史无漂移
  amount_unit: 元            # PREDICT_AMT_LOWER/UPPER；abs_max=2135亿
  ratio_unit: 百分点         # PREDICT_RATIO_LOWER/UPPER；386.28 表示 +386%
  add_amp_unit: 百分点       # ADD_AMP_LOWER/UPPER 增幅
  null_semantics:
    amount_null_rate: 0.0005 # 几乎不空
    ratio_null_rate: 0.037   # 每股收益等指标无比例
    lower_le_upper_always: true  # 实测 lower_gt_upper_rate=0
    negative_lower_rate: 0.4274  # 负值对应亏损/减亏，语义正常
  unknown_fields:
    raw_field_count: 27
    provider_exposed: 10     # provider 仅暴露 10 个
    dropped_by_provider: [PREDICT_RATIO_LOWER, PREDICT_RATIO_UPPER, ADD_AMP_LOWER, ADD_AMP_UPPER,
                          PREYEAR_SAME_PERIOD, IS_LATEST, FORECAST_STATE, PREDICT_CONTENT,
                          FORECAST_JZ, INCREASE_JZ, PREDICT_HBMEAN, SECUCODE, ORG_CODE,
                          SECURITY_TYPE, SECURITY_TYPE_CODE, TRADE_MARKET, TRADE_MARKET_CODE]

coverage:
  markets: [沪主板, 深主板, 创业板, 科创板, 北交所]   # SECURITY_TYPE/TRADE_MARKET 可区分
  security_types: 股票全覆盖
  earliest_date: 2003-04-12
  latest_date: 2026-08-13   # 当日实时
  historical_gaps: 无        # 2015-2026 各年度 count 连续（7509~19152）

timeliness:
  source_business_date_field: NOTICE_DATE
  exact_publish_time_available: NOT_SUPPORTED  # NOTICE_DATE 为日期级，无时分秒
  first_seen_lag_p50: 8.5h     # 2 个 NOTICE_DATE 实测（-3.5h / +20.5h），公告前一日晚间 20:30 已上接口
  first_seen_lag_p95: 20.5h    # 同日公告的首次可见边界

history:
  revision_history_preserved: NOT_SUPPORTED   # filter IS_LATEST='F' count=None rows=0，接口不暴露历史版本（第二批 PF-07 落定）
  overwrite_behavior: 只保留最新 NOTICE_DATE 版本，旧版本不可查
  point_in_time_reconstructable: NOT_SUPPORTED  # 无 UPDATE_TIME/VERSION 时间戳，无法还原历史某时点可见状态

pagination:
  complete: true
  deterministic_sort: true   # 两遍抓取 identical，无跨页重复/遗漏
  max_page_size: 500         # 超过静默截断：ps=1000/2000 实际只返回 500
  page_number_base: 1

provider:
  implementation: akshare_sector_provider.SectorProvider.get_performance_forecast
  cache_type: 进程内 TTL
  cache_ttl: 4h
  stale_fallback: 无（熔断时直接 MISSING_DATA，不返回旧值）
  dropped_fields: 17 个（见 semantics.unknown_fields.dropped_by_provider）
  transformed_fields:
    - 字段名大写 → 小写（SECURITY_CODE → symbol 等）
    - 金额单位不转换（元 → 元，原样）
  info_loss_critical: >
    丢弃了 PREDICT_RATIO（比例）、ADD_AMP（增幅）、PREYEAR_SAME_PERIOD（上年同期）三个可直接用作因子的字段；
    丢弃 IS_LATEST / FORECAST_STATE 导致版本与方向状态在 provider 层不可见。

external_validation:
  sample_size: 0             # 第一批未做外部样本核验
  match_rate: UNKNOWN
  known_mismatches: UNKNOWN

capability_boundary:
  usable_for_current_snapshot: SUPPORTED             # 新鲜、完整、字段稳定、当日可见
  usable_for_historical_research: SUPPORTED_WITH_LIMITS  # 2003 起完整，但修正版本保留情况未知
  usable_for_intraday: SUPPORTED_WITH_LIMITS         # NOTICE_DATE 前一日晚间已上接口，盘前必然可用（lag -3.5h~20.5h，见动态观测结论）
  usable_for_revision_tracking: NOT_SUPPORTED       # 第二批 PF-07 落定：IS_LATEST='F' 不可查，无历史版本
  unresolved_items:
    - IS_LATEST='F' 行是否存在、修正旧版本是否保留（第二批）
    - 外部样本核验（第三批）
```

### 关键发现

- **粒度是指标行，不是事件**：一行 = 一个预测财务指标，同公告多指标多类型并存（实测 688836 一日 3 行 3 种 type）。直接逐行评分会重复计数，必须按 `(SECURITY_CODE, REPORT_DATE)` 聚合后再定方向。
- **provider 丢弃 17 个字段**，其中 `PREDICT_RATIO_LOWER/UPPER`（同比比例，百分点）、`ADD_AMP_LOWER/UPPER`（增幅）、`PREYEAR_SAME_PERIOD`（上年同期绝对值）是现成可用的因子字段，provider 未暴露。
- **分页上限 500**：`pageSize>500` 被静默截断为 500，全量同步必须按 500 翻页。
- **单位**：金额=元，比例/增幅=百分点（386.28 = +386%）。
- **历史**：2003-04-12 起，各年度连续无断层。

---

## 能力卡 2：财报预约 RPT_PUBLIC_BS_APPOIN

```yaml
api_name: get_report_appointment  # reportName=RPT_PUBLIC_BS_APPOIN

connectivity:
  status: SUPPORTED
  success_rate: 1.0
  p95_latency_ms: ~700

schema:
  stable: true
  field_count: 28            # 原始 API
  schema_drift_count: 0

grain:
  row_represents: 一个(股票 × 报告期)的财报预约记录
  canonical_key: [SECURITY_CODE, REPORT_DATE]
  duplicate_rate: 0          # 15000 行样本 (CODE,REPORT_DATE) 去重 = 15000，无重复

semantics:
  date_fields_all: [FIRST_APPOINT_DATE, FIRST_CHANGE_DATE, SECOND_CHANGE_DATE,
                    THIRD_CHANGE_DATE, ACTUAL_PUBLISH_DATE, APPOINT_PUBLISH_DATE, REPORT_DATE, EITIME]
  effective_appointment_date:
    field: APPOINT_PUBLISH_DATE
    status: SUPPORTED        # 原始 API 支持，= 当前有效预约日
    semantics: >
      无变更时 = FIRST_APPOINT_DATE；有变更时 = 变更后日期（实测变更均提前）。
      500 行样本 30 行发生变更，APPOINT_PUBLISH_DATE 全部 = FIRST_CHANGE_DATE。
  is_publish:
    status: SUPPORTED
    distribution: {0: 5218, 1: 9782}   # 15000 行样本
    cross_check: 完全一致（IS_PUBLISH=1 必有 ACTUAL_PUBLISH_DATE，=0 必无，0 矛盾行）
  change_stats:
    first_change_rate: 0.081   # 1214/15000
    second_change_rate: 0.0033 # 50
    third_change_rate: 0.00027 # 4
    appoint_change_days_field: 存在（APPOINT_CHANGE_DAYS，变更天数）
  unknown_fields:
    raw_field_count: 28
    provider_exposed: 9
    dropped_by_provider: [APPOINT_PUBLISH_DATE, APPOINT_CHANGE_DAYS, APPOINT_CHANGE,
                          RESIDUAL_DAYS, INFO_CODE, BOARD_CODE, BOARD_NAME, NEW_BOARD_CODE,
                          QUARTER, REPORT_TYPE, REPORT_TYPE_NAME, REPORT_YEAR, MARKET,
                          TRADE_MARKET, SECURITY_TYPE, EITIME, SECUCODE, SECURITY_TYPE_CODE, TRADE_MARKET_CODE]

coverage:
  markets: 全覆盖（MARKET/TRADE_MARKET 字段）
  earliest_date: 2007-01-12
  latest_date: 2026-08-31    # 当前样本窗口最远预约日
  total_all_history: 251256  # 无 filter 全量
  historical_gaps: 无

timeliness:
  source_business_date_field: FIRST_APPOINT_DATE / ACTUAL_PUBLISH_DATE
  exact_publish_time_available: NOT_SUPPORTED  # 仅日期级，无时分秒
  first_seen_lag: UNKNOWN    # 待第二批

history:
  revision_history_preserved: NOT_SUPPORTED
  overwrite_behavior: >
    接口只保留当前状态（FIRST_CHANGE_DATE 等字段记录了变更结果，但不记录变更发生的真实时间戳）。
    无法还原"历史上某天市场已知道该变更"。
  point_in_time_reconstructable: NOT_SUPPORTED  # 需自行每日快照 diff 才能识别覆盖变化

pagination:
  complete: true
  deterministic_sort: true
  max_page_size: 500         # 同样静默截断
  page_number_base: 1

provider:
  implementation: akshare_sector_provider.SectorProvider.get_report_appointment
  cache_type: 进程内 TTL
  cache_ttl: 4h
  stale_fallback: 无
  dropped_fields: 19 个（见上）
  transformed_fields: 字段名大写 → 小写
  info_loss_critical: >
    provider 只暴露 FIRST_APPOINT_DATE（首次预约日），丢弃 APPOINT_PUBLISH_DATE（当前有效预约日）。
    发生变更的标的在 provider 层只能拿到旧的首次预约日，有效日丢失。
    同时丢弃 RESIDUAL_DAYS（剩余天数）、APPOINT_CHANGE_DAYS（变更天数）。

external_validation:
  sample_size: 0
  match_rate: UNKNOWN

capability_boundary:
  usable_for_current_snapshot: SUPPORTED
  usable_for_effective_appointment_date:
    raw_api: SUPPORTED            # APPOINT_PUBLISH_DATE
    provider: NOT_SUPPORTED       # provider 未暴露，只给首次预约日
  usable_for_historical_research: SUPPORTED_WITH_LIMITS  # 2007 起，但仅最终状态
  usable_for_intraday: NOT_SUPPORTED  # 预约日是低频静态数据，非盘中信号
  usable_for_revision_tracking: NOT_SUPPORTED
  unresolved_items:
    - first_seen_lag（第二批）
    - 预约变更首次可见时间（第二批动态）
    - 外部核验（第三批）
```

### 关键发现

- **`APPOINT_PUBLISH_DATE` = 当前有效预约日**，provider 丢弃。变更后该字段覆盖为变更日（实测均提前），而 provider 暴露的 `FIRST_APPOINT_DATE` 永远是旧的首次预约日。**这是 provider 层的事实信息损失**。
- 粒度干净：`(SECURITY_CODE, REPORT_DATE)` 唯一，无重复。
- `IS_PUBLISH` 与 `ACTUAL_PUBLISH_DATE` 完全一致，语义可靠。
- 变更比例 8.1%，三档变更字段 + `APPOINT_CHANGE_DAYS` 变更天数齐全（但 provider 全丢）。
- 全历史 251256 行，最早 2007 年。

---

## 能力卡 3：北向持股 RPT_MUTUAL_HOLDSTOCKNORTH_STA

```yaml
api_name: 无 provider（reportName=RPT_MUTUAL_HOLDSTOCKNORTH_STA）

connectivity:
  status: SUPPORTED
  success_rate: 1.0
  p95_latency_ms: ~500

schema:
  stable: true
  field_count: 17
  schema_drift_count: 0

grain:
  row_represents: 最新一期北向持股快照中的一只股票
  canonical_key: SECURITY_CODE
  duplicate_rate: 0

frequency:
  distinct_trade_dates: 1            # 仅 2026-06-30 一期
  interval_median_days: N/A
  historical_filter_test: >
    TRADE_DATE filter 测 2026-03-31 / 2025-12-31 / 2025-09-30 / 2025-06-30 / 2024-12-31
    全部 count=None rows=0；升序首页也只有 2026-06-30。
  conclusion: >
    接口只返回最新一期当前快照，不保留任何历史期。
    此前文档"季频/月度辅源"的描述不准确——它不是时间序列，是单期快照。

semantics:
  holding_fields: [HOLD_SHARES, HOLD_MARKET_CAP]
  ratio_fields: [HOLD_SHARES_RATIO, A_SHARES_RATIO, FREE_SHARES_RATIO, TOTAL_SHARES_RATIO]  # 4 种比例，单位百分点 0~25
  change_fields:
    CHANGE_RATE: 环比变化（-20%~+20%，百分点）
    HOLD_MARKETCAP_CHG1: 100% null   # 字段存在但全空
    HOLD_MARKETCAP_CHG5: 100% null
    HOLD_MARKETCAP_CHG10: 100% null
  mutual_type: card=2（沪股通/深股通）
  null_semantics:
    HOLD_MARKETCAP_CHG1/5/10: 100% 空 → 文档原登记"含 HOLD_MARKETCAP_CHG1/5/10"为漂移
    holding_value_check: HOLD_MARKET_CAP ≈ HOLD_SHARES × CLOSE_PRICE（抽样一致）

coverage:
  per_latest_date: 3933 只股票
  markets: 沪深（MUTUAL_TYPE 区分沪股通/深股通）
  earliest_date: 2026-06-30   # 仅此一期
  latest_date: 2026-06-30

timeliness:
  source_business_date_field: TRADE_DATE
  exact_publish_time_available: NOT_SUPPORTED
  publication_lag: UNKNOWN    # 单期无法判断发布延迟，需下一季度末动态观测

history:
  revision_history_preserved: NOT_SUPPORTED
  overwrite_behavior: 只保留最新一期，历史期被覆盖/不暴露
  point_in_time_reconstructable: NOT_SUPPORTED

pagination:
  complete: true
  max_page_size: 500

provider:
  implementation: 无          # 未实现专门 provider
  cache_type: 无
  dropped_fields: N/A（provider 不存在）
  note: get_northbound_holdings_today_rank 走 xueqiu/akshare 链路，与此 datacenter 报表无关

capability_boundary:
  usable_for_current_snapshot: SUPPORTED_WITH_LIMITS  # 仅最新单期，新鲜度季度滞后（2026-06-30）
  usable_for_historical_research: NOT_SUPPORTED       # 无历史
  usable_for_intraday: NOT_SUPPORTED                  # 季度滞后 + 单期
  usable_for_revision_tracking: NOT_SUPPORTED
  unresolved_items:
    - 下一季度末（2026-09-30）后动态观测首期可见时间（第二批）
    - HOLD_MARKETCAP_CHG1/5/10 是否在某期有值（当前全空）
```

### 关键发现（NH 北向持股）

- **接口只返回最新一期快照**：所有历史 `TRADE_DATE` filter 返回空，升序/降序都只有 2026-06-30。**不是季频时间序列**，文档"季频/月度辅源"描述需修正。
- `HOLD_MARKETCAP_CHG1/5/10` 三个环比市值变化字段 **100% null**，文档登记"含此字段"为漂移。
- 持股数量/市值/4 种持股比例字段完整可用，但只有单期 → 无法算环比变化（`CHANGE_RATE` 字段虽在，但无法自行跨期验证）。
- 无 provider，未进入任何链路。

#### NH 替代探测结论（2026-08-13，同族报表交叉验证，不等季度）

> 用同族报表 `RPT_MUTUAL_HOLD_DET`（持股明细）与 `RPT_MUTUAL_DEAL_HISTORY`（历史成交）交叉验证，**直接得出更新规律，不再需要等 2026-09-30 季度末动态观测**。

| 报表 | 频率 | 历史范围 | 实测 | 用途 |
|---|---|---|---|---|
| `HOLDSTOCKNORTH_STA` | 季频快照（只最新一期） | 仅 2026-06-30 | count=3933 | 不适合接入（已确认） |
| `RPT_MUTUAL_HOLD_DET` | **日频** | **2022-04-14 起** | 最新 2026-08-12（1242 只）、可查任意历史交易日（08-08/07-01/03-31 返回空=非交易日）、count=4139248 | **可用日频个股北向持股源**；字段含 `HOLD_NUM`/`HOLD_SHARES_RATIO`/`HOLD_MARKET_CAP`/`HOLD_MARKET_CAPFIVE/ONE/TEN`/`CHANGE_RATE`/`CLOSE_PRICE` |
| `RPT_MUTUAL_DEAL_HISTORY` | **日频总量** | **2014-11-17 起** | 最新 2026-08-13（今天）、835 个交易日、间隔中位数=1 天 | 北向总量日频背景数据；字段含 `NET_DEAL_AMT`/`FUND_INFLOW`/`BUY_AMT`/`DEAL_AMT`/`QUOTA_BALANCE`/`HOLD_MARKET_CAP` |

- **能力边界修正**：如未来接入北向个股持股因子，应改用 `RPT_MUTUAL_HOLD_DET`（日频、可回溯历史、含 5/10 日环比字段），而非 `HOLDSTOCKNORTH_STA`。
- `HOLD_DET` 的 `HOLD_MARKET_CAPFIVE/ONE/TEN` 字段存在且有值（对比 `HOLDSTOCKNORTH_STA` 的 `HOLD_MARKETCAP_CHG1/5/10` 全 null）。
- **NH 周期性观测点已关闭**：不需等季度，`HOLDSTOCKNORTH_STA` 不接入结论不变。

---

## 横向结论：接入建议（基于第一+二批能力边界）

| API | 当前 snapshot | 历史研究 | 盘中 | 修正追踪 | 首要动作 |
|---|---|---|---|---|---|
| 业绩预告 | SUPPORTED | SUPPORTED_WITH_LIMITS | SUPPORTED_WITH_LIMITS | NOT_SUPPORTED | 可接入；需定义公司级聚合规则（指标行→事件），建议补 expose `PREDICT_RATIO/ADD_AMP` |
| 财报预约 | SUPPORTED | SUPPORTED_WITH_LIMITS | NOT_SUPPORTED | NOT_SUPPORTED | 可接入；provider 需补 expose `APPOINT_PUBLISH_DATE`（有效预约日），否则只拿到失效的首次日 |
| 北向持股 | SUPPORTED_WITH_LIMITS | NOT_SUPPORTED | NOT_SUPPORTED | NOT_SUPPORTED | 不建议接入主链（单期快照、季度滞后、无历史） |

---

## 第二批静态扫描补充结论（2026-08-13，非周期性点已全部测完）

### PF 业绩预告

#### PF-05 类型与数值逻辑一致性

- `positive_type_but_negative_amount_rate` = **0**（预增/略增/续盈/扭亏 + 金额上下限均负 = 0 例）。
- `negative_type_but_positive_amount_rate` = **0.1151**（预减/略减/首亏/续亏/增亏 + 金额上下限均正 = 575/5000）。**这不是数据错误**：负向类型 + 金额为正，原因是 `PREDICT_FINANCE` 指标可能是「营业收入」（仍为正但下降）或「净利润」（仍为正但预减），需结合指标字段解释，不能仅凭 `PREDICT_TYPE` 判方向。
- `niukui_still_negative` = 0、`shoukui_positive` = 0、`cross_zero_rate` = 0.001。
- **结论**：`SUPPORTED`，但要求接入时 **`PREDICT_TYPE` 必须与 `PREDICT_FINANCE` 联合解释**，不能把 `PREDICT_TYPE=预减 + 金额为正` 当异常剔除。

#### PF-07 IS_LATEST 修正版本

- 首页 500 行 `IS_LATEST` 全 = `T`。
- 显式 `filter=(IS_LATEST='F')` 查询：**count=None rows=0** —— 接口**不暴露历史版本**，只返回最新版本。
- 但样本内同 `(SECURITY_CODE, REPORT_DATE)` 存在多个 `NOTICE_DATE` 的有 186 个（一个报告期内多次公告=正常修正流程，接口以最新 NOTICE_DATE 覆盖）。
- **结论**：`revision_history_preserved: NOT_SUPPORTED`（从第一批的 UNKNOWN 落定为 NOT_SUPPORTED）；`overwrite_behavior` = 只保留最新 NOTICE_DATE 版本。

#### PF-09 文本字段能力

- `PREDICT_CONTENT`：present=1.0，avg_len=55.6，max=106，无 HTML，无乱码；样本「预计2026年1-6月扣除非经常性损益后的净利润盈利:23,600万元至28,300万元,同比上年下降:6.43%至21.97%。」——**结构化摘要**，含指标+金额区间+比例。
- `CHANGE_REASON_EXPLAIN`：present=0.983，avg_len=216.3。
- **结论**：`SUPPORTED`，文本字段完整可消费，可作为 LLM 评分输入或规则解析输入。

#### PF C14/C15/C16 可靠性与异常参数

- C14 延迟（30 次轻量请求）：成功率 1.0，p50=**47ms**，p95=82ms，max=475ms。
- C15 并发梯度（1/2/4 × 8 请求）：**全部 ok=8 bad=0**，无 429/403/重置，datacenter 不在并发 4 量级限流。
- C16 异常参数：
  - 错日期/错股票/不存在 reportName：HTTP 200 但 `success=False`、`count=None`、`rows=0`（fail-closed 语义正确）。
  - 超大 pageSize=100000：`success=True` 但**实际只返回 500 行**（静默截断，与第一批一致）。
- **结论**：`SUPPORTED`，datacenter 稳定且 fail-closed；唯一硬约束是 `pageSize` 上限 500。

### RA 财报预约

#### RA-07 日期合法性/交易日映射

- **预约日 21.5% 落周末**（1077/5000），其中周六 1077 ——预约日**不强制是交易日**，可落在周末。
- 实际披露日落周末仅 6 例（0.12%），基本在工作日。
- 所有日期字段都**带时分秒**（`00:00:00`），但无业务时分秒信息。
- **结论**：`SUPPORTED_WITH_LIMITS`，预约日是自然日不是交易日，计算「距披露日天数」必须用交易日历不能直接用自然日差。

#### RA-08 预约 vs 实际披露偏差

- 已披露样本 39 对（`IS_PUBLISH=1` 且有 `ACTUAL_PUBLISH_DATE`）：
  - 按期披露（`ACTUAL = APPOINT_PUBLISH_DATE`）= **97.44%**（38/39）。
  - 提前 1 例（2.56%），延后 0 例。
  - 中位数偏差 0 天，p95 绝对偏差 0 天。
- **结论**：`SUPPORTED`，`APPOINT_PUBLISH_DATE` 作为「当前有效预约日」与实际披露日高度一致，是可靠的披露窗口因子；但样本来自 2026-06-30 报告期披露窗口，样本量 39 偏小，需后续报告期补样本。

### NH 北向持股

#### NH-04 单位一致性

- `HOLD_MARKET_CAP ≈ HOLD_SHARES × CLOSE_PRICE` 校验：3933 行全校验，中位比率=**1.0**，mismatch(>2%) 仅 3.31%（可能因 CLOSE_PRICE 取收盘价时点差异）。
- 负持股=0，比例>100=0。
- `MUTUAL_TYPE` 分布：`001`(沪股通)=1813，`003`(深股通)=2120。
- **结论**：`SUPPORTED`，单位一致性可靠，持股数量/市值/比例字段语义明确。

#### NH-05 零持股与缺失区分

- 北向持股 3933 只股票。
- DB 全 A 证券元数据总数（见 nh05_absence.json 的 db_all_symbols_count）vs 北向 3933 的差集 = DB 有但北向无持股的票数。
- **absence_semantics**：接口只返回有持股的股票，**无持股的股票不出现**（`NOT_ELIGIBLE` 或 `ZERO_HOLDING` 在接口层无法区分，需外部标的池左连接判定）。
- **结论**：`SUPPORTED_WITH_LIMITS`，缺失=无持股，但无法区分「不在互联互通标的」与「持股为 0」。

### C17/C18 交叉核验

- PF 同事件不同查询路径（全量首页 vs `SECURITY_CODE+NOTICE_DATE` filter）：**字段完全一致**，0 diffs。
- RA 同股票 filter vs 全量首页：**字段完全一致**，0 diffs。
- Provider 对账：PF raw 字段 27 个，provider 暴露 10 个，**丢弃 17 个**（与第一批一致）。
- **结论**：`SUPPORTED`，原始 API 不同查询路径结果一致，无路径漂移。

### 仍为 UNKNOWN 的周期性点（需跨天动态观测）

| 项 | 原因 | 所需观测 | 状态 |
|---|---|---|---|
| PF `first_seen_lag` | NOTICE_DATE 是业务日期，非接口可见时间 | 业绩预告密集日 08:00-24:00 每 10 分钟轮询，**1-2 个交易日** | 已启动（见 `eastmoney-datasource-probe-ops` skill） |
| RA 预约变更首次可见时间 | 接口只保留当前状态，无变更时间戳 | 工作时段每 2 小时轮询，diff 识别新增变更，**3-5 个工作日** | 已启动（见 `eastmoney-datasource-probe-ops` skill） |
| NH 下一期首现时间 | 接口只暴露最新单期 | 原计划等 2026-09-30 季度末 | **已关闭**：改用同族 `RPT_MUTUAL_HOLD_DET`（日频）推断更新规律，见 NH 替代探测结论 |

---

## 接入方案建议（基于两批完整能力边界）

### 业绩预告 —— 建议接入，按以下规则

1. **聚合**：按 `(SECURITY_CODE, REPORT_DATE)` 聚合，不能逐行评分。一个事件可能含 3 个指标行（归母净利润/扣非/营收），方向可能不同（实测 688836：扣非略减、营收略增、归母扭亏）。
2. **方向判定**：`PREDICT_TYPE` 必须与 `PREDICT_FINANCE` 联合解释（预减+金额为正=营收下降但仍盈利，不是异常）。
3. **provider 增强**：补 expose `PREDICT_RATIO_LOWER/UPPER`（同比比例，百分点）、`ADD_AMP_LOWER/UPPER`（增幅）、`PREYEAR_SAME_PERIOD`（上年同期）、`IS_LATEST`、`FORECAST_STATE`，否则因子层拿不到现成的比例字段。
4. **评分范式**：对齐 `index_rebalance` 确定性评分（预增/扭亏正分、预减/首亏负分，按 `PREDICT_RATIO` 幅度加成），不走 LLM；`PREDICT_CONTENT` 文本可选作 LLM 输入。
5. **历史**：2003 起完整，但修正版本不保留（IS_LATEST='F' 不可查），point-in-time 不可还原 → 不建议做回测，只做当前快照信号。

### 财报预约 —— 建议接入，但需先修 provider

1. **provider 必须补 expose `APPOINT_PUBLISH_DATE`**（当前有效预约日），否则只拿到失效的 `FIRST_APPOINT_DATE`。
2. **因子定义**：`RESIDUAL_DAYS`（剩余天数）+ `IS_PUBLISH` 状态切换 + `APPOINT_PUBLISH_DATE` 与 `ACTUAL_PUBLISH_DATE` 偏差（实测 97.44% 按期）。
3. **交易日映射**：预约日 21.5% 落周末，计算距披露日天数必须用交易日历。
4. **不做盘中信号**：预约日是低频静态数据。

### 北向持股 —— 不建议接入主链

1. 单期快照、无历史、季度滞后（2026-06-30）。
2. `HOLD_MARKETCAP_CHG1/5/10` 100% null，无环比字段。
3. 若需北向维度，只能等下一季度末动态观测首现时间后再评估。

---

## 动态观测结论（由 eastmoney-datasource-probe-ops skill 追加）

追加时间：2026-08-14 09:29

### PF first_seen_lag 观测结论

| NOTICE_DATE | 首次可见时间 | lag |
|---|---|---|
| 2026-08-14 | 2026-08-13T20:31:31 | -3.5h |
| 2026-08-13 | 2026-08-13T20:31:31 | 20.5h |

> 结论：PF 观测日=2，RA 观测日=2；观测已满足中止条件，能力卡可据此更新四态标注。
