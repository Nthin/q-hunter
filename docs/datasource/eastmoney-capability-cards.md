# 东财 datacenter 三报表能力卡（第一+二批静态扫描）

更新时间：2026-08-14

> 本文是对 `RPT_PUBLIC_OP_NEWPREDICT`（业绩预告）/ `RPT_PUBLIC_BS_APPOIN`（财报预约）/ `RPT_MUTUAL_HOLDSTOCKNORTH_STA`（北向持股）三个 datacenter 报表在 **qh 容器 `q_hunter_app` 新进程**实测的能力边界登记。
>
> **探测方法**：独立脚本 `scripts/datasource_capability_probe.py`（第一批）+ `scripts/_probe_phase2.py`（第二批），不写业务表、不改 models.py；原始快照存 `docs/datasource/_probe_snapshots/`。
>
> **第二批覆盖**：PF-05/07/09、RA-07/08、NH-04/05、C14(延迟)/C15(限流)/C16(异常参数)、C17/C18(交叉核验)；**PF first_seen_lag 与 RA 预约变更首次可见已由 2026-08-13~19 动态观测落定**（见下文结论），NH 下一期首现时间已改由同族 RPT_MUTUAL_HOLD_DET 推断。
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
  first_seen_lag_p50: 15.2h     # 4 个 NOTICE_DATE 实测（-3.5h / +9.9h / +20.5h / +57.9h）
  first_seen_lag_p95: 20.5h    # 同日公告首次可见边界（跨周末 NOTICE_DATE=2026-08-15 lag=57.9h 属观测窗口边界，非真实发布延迟）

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
  usable_for_intraday: SUPPORTED_WITH_LIMITS         # NOTICE_DATE 前一日晚间已上接口，盘前必然可用（lag -3.5h~57.9h，57.9h 为跨周末观测边界，见动态观测结论）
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
  first_seen_lag: SUPPORTED    # 2026-08-13~19 动态观测落定：当日公告早/午盘首次采样可见（lag 9.9h~20.5h），前一日晚间上接口样本 1 例（lag=-3.5h）；日级快照可捕获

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
| PF `first_seen_lag` | NOTICE_DATE 是业务日期，非接口可见时间 | 业绩预告密集日 08:00-24:00 每 10 分钟轮询，**1-2 个交易日** | **已完成**（2026-08-19，6 个 NOTICE_DATE，lag -3.5h~57.9h，见动态观测结论） |
| RA 预约变更首次可见时间 | 接口只保留当前状态，无变更时间戳 | 工作时段每 2 小时轮询，diff 识别新增变更，**3-5 个工作日** | **已完成**（2026-08-19，5 个观测日 528 个变更事件，当日早盘可见，见动态观测结论） |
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
---

追加时间：2026-08-17 14:29

### PF first_seen_lag 观测结论（更新）

| NOTICE_DATE | 首次可见时间 | lag |
|---|---|---|
| 2026-08-14 | 2026-08-13T20:31:31 | -3.5h |
| 2026-08-13 | 2026-08-13T20:31:31 | 20.5h |
| 2026-08-17 | 2026-08-17T09:52:14 | 9.9h |
| 2026-08-15 | 2026-08-17T09:52:14 | 57.9h |

> 注：NOTICE_DATE=2026-08-15 为周五，8/14（周四）及 8/16（周六）无采样点，lag=57.9h 属跨周末观测边界，不代表真实发布延迟。

### RA 预约变更观测结论

- 观测日=3，变更事件=228，最近连续 3 个观测日均有新增变更事件，未达中止条件。
- 下次执行时间建议：明日 09:30-10:00（开盘）。

> 结论：PF 观测已完成，RA 待继续观测。
---

## 动态观测结论（由 eastmoney-datasource-probe-ops skill 追加）

追加时间：2026-08-19 09:52

### RA 预约变更观测结论

| 类型 | key | 变化 | 检测时间 |
|---|---|---|---|
| UPDATE | ['300440', '2026-06-30'] | {"effective": ["2026-08-27", "2026-08-29"], "chg1": ["", "2026-08-29"]} | 2026-08-13T20:47:58 |
| UPDATE | ['002528', '2026-06-30'] | {"effective": ["2026-08-27", "2026-08-19"], "chg1": ["", "2026-08-19"]} | 2026-08-13T20:47:58 |
| UPDATE | ['300410', '2026-06-30'] | {"effective": ["2026-08-26", "2026-08-29"], "chg1": ["", "2026-08-29"]} | 2026-08-13T20:47:58 |
| UPDATE | ['001309', '2026-06-30'] | {"effective": ["2026-08-25", "2026-08-28"], "chg1": ["", "2026-08-28"]} | 2026-08-13T20:47:58 |
| UPDATE | ['000566', '2026-06-30'] | {"effective": ["2026-08-22", "2026-08-29"], "chg1": ["", "2026-08-29"]} | 2026-08-13T20:47:58 |
| UPDATE | ['300048', '2026-06-30'] | {"effective": ["2026-08-22", "2026-08-28"], "chg1": ["", "2026-08-28"]} | 2026-08-13T20:47:58 |
| UPDATE | ['000559', '2026-06-30'] | {"effective": ["2026-08-21", "2026-08-25"], "chg1": ["", "2026-08-25"]} | 2026-08-13T20:47:58 |
| UPDATE | ['002911', '2026-06-30'] | {"effective": ["2026-08-21", "2026-08-22"], "chg1": ["", "2026-08-22"]} | 2026-08-13T20:47:58 |
| UPDATE | ['002501', '2026-06-30'] | {"effective": ["2026-08-21", "2026-08-29"], "chg1": ["", "2026-08-29"]} | 2026-08-13T20:47:58 |
| UPDATE | ['002334', '2026-06-30'] | {"effective": ["2026-08-20", "2026-08-28"], "chg1": ["", "2026-08-28"]} | 2026-08-13T20:47:58 |
| INSERT | ['301677', '2026-06-30'] | {"code": "301677", "report": "2026-06-30", "first": "2026-08-28", "effective": "2026-08-28", "is_publish": "0", "actual" | 2026-08-14T09:29:40 |
| UPDATE | ['920081', '2026-06-30'] | {"effective": ["2026-08-26", "2026-08-14"], "chg1": ["", "2026-08-14"]} | 2026-08-14T09:29:40 |
| UPDATE | ['920527', '2026-06-30'] | {"effective": ["2026-08-26", "2026-08-20"], "chg1": ["", "2026-08-20"]} | 2026-08-14T09:29:40 |
| INSERT | ['920138', '2026-06-30'] | {"code": "920138", "report": "2026-06-30", "first": "2026-08-24", "effective": "2026-08-24", "is_publish": "0", "actual" | 2026-08-14T09:29:40 |
| UPDATE | ['300143', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-14"]} | 2026-08-14T09:29:40 |
| DELETE_OR_DISAPPEAR | ['600727', '2026-06-30'] | {"code": "600727", "report": "2026-06-30", "first": "2026-08-06", "effective": "2026-08-06", "is_publish": "1", "actual" | 2026-08-14T09:29:40 |
| DELETE_OR_DISAPPEAR | ['300389', '2026-06-30'] | {"code": "300389", "report": "2026-06-30", "first": "2026-08-06", "effective": "2026-08-25", "is_publish": "0", "actual" | 2026-08-14T09:29:40 |
| DELETE_OR_DISAPPEAR | ['920407', '2026-06-30'] | {"code": "920407", "report": "2026-06-30", "first": "2026-08-06", "effective": "2026-08-06", "is_publish": "1", "actual" | 2026-08-14T09:29:40 |
| DELETE_OR_DISAPPEAR | ['300285', '2026-06-30'] | {"code": "300285", "report": "2026-06-30", "first": "2026-08-06", "effective": "2026-08-06", "is_publish": "1", "actual" | 2026-08-14T09:29:40 |
| UPDATE | ['688625', '2026-06-30'] | {"effective": ["2026-08-31", "2026-08-21"], "chg1": ["", "2026-08-21"]} | 2026-08-14T15:11:40 |
| UPDATE | ['600609', '2026-06-30'] | {"effective": ["2026-08-31", "2026-08-27"], "chg1": ["", "2026-08-27"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688169', '2026-06-30'] | {"effective": ["2026-08-31", "2026-08-25"], "chg1": ["", "2026-08-25"]} | 2026-08-17T09:52:17 |
| UPDATE | ['603319', '2026-06-30'] | {"effective": ["2026-08-31", "2026-08-28"], "chg1": ["", "2026-08-28"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600218', '2026-06-30'] | {"effective": ["2026-08-29", "2026-08-27"], "chg1": ["", "2026-08-27"]} | 2026-08-17T09:52:17 |
| UPDATE | ['601799', '2026-06-30'] | {"effective": ["2026-08-29", "2026-08-27"], "chg1": ["", "2026-08-27"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300034', '2026-06-30'] | {"effective": ["2026-08-29", "2026-08-25"], "chg1": ["", "2026-08-25"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300005', '2026-06-30'] | {"effective": ["2026-08-29", "2026-08-22"], "chg1": ["", "2026-08-22"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688584', '2026-06-30'] | {"effective": ["2026-08-29", "2026-08-31"], "chg1": ["", "2026-08-31"]} | 2026-08-17T09:52:17 |
| UPDATE | ['603711', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300639', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300601', '2026-06-30'] | {"effective": ["2026-08-28", "2026-08-22"], "chg1": ["", "2026-08-22"]} | 2026-08-17T09:52:17 |
| UPDATE | ['001296', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['920023', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-14"]} | 2026-08-17T09:52:17 |
| UPDATE | ['601319', '2026-06-30'] | {"effective": ["2026-08-28", "2026-08-29"], "chg1": ["", "2026-08-29"]} | 2026-08-17T09:52:17 |
| UPDATE | ['000712', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-17"]} | 2026-08-17T09:52:17 |
| UPDATE | ['003018', '2026-06-30'] | {"effective": ["2026-08-27", "2026-08-29"], "chg1": ["", "2026-08-29"]} | 2026-08-17T09:52:17 |
| UPDATE | ['301696', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-17"]} | 2026-08-17T09:52:17 |
| UPDATE | ['001393', '2026-06-30'] | {"effective": ["2026-08-26", "2026-08-19"], "chg1": ["", "2026-08-19"]} | 2026-08-17T09:52:17 |
| UPDATE | ['920081', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-14"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002470', '2026-06-30'] | {"effective": ["2026-08-26", "2026-08-28"], "chg1": ["", "2026-08-28"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600774', '2026-06-30'] | {"effective": ["2026-08-25", "2026-08-31"], "chg1": ["", "2026-08-31"]} | 2026-08-17T09:52:17 |
| UPDATE | ['301208', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['603499', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688585', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['301152', '2026-06-30'] | {"effective": ["2026-08-24", "2026-08-29"], "chg1": ["", "2026-08-29"]} | 2026-08-17T09:52:17 |
| UPDATE | ['920000', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-14"]} | 2026-08-17T09:52:17 |
| UPDATE | ['301584', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-17"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688045', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300401', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688521', '2026-06-30'] | {"effective": ["2026-08-22", "2026-08-18"], "chg1": ["", "2026-08-18"]} | 2026-08-17T09:52:17 |
| UPDATE | ['000998', '2026-06-30'] | {"effective": ["2026-08-22", "2026-08-21"], "chg1": ["", "2026-08-21"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002193', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002648', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['603181', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-17"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300682', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-17"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300012', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-17"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002767', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-17"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688380', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-17"]} | 2026-08-17T09:52:17 |
| UPDATE | ['605020', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-17"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600477', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-17"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688100', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-17"]} | 2026-08-17T09:52:17 |
| UPDATE | ['603208', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-17"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688699', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688286', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['301391', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600388', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688508', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688181', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600860', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600183', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600519', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002236', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688352', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688505', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002960', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688123', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['301305', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002049', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600633', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002217', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688628', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002313', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300198', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002301', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['603997', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['000595', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002521', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['603568', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600745', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300403', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600509', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300213', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002863', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['301162', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['603312', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600298', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688183', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600763', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300234', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['601921', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300221', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688623', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300030', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600817', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002655', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['001267', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['603956', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688499', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688300', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600873', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600864', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['601089', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600865', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688083', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002051', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['000802', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300017', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300656', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688531', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600523', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300812', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600674', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600329', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['603187', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['605589', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002796', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688657', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002396', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['003021', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['603809', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300797', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300939', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['603697', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300481', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002092', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['301282', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600794', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['000698', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300105', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688227', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['000791', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['301439', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300570', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002850', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['603053', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002697', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['000001', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300946', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002173', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600661', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['900939', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300871', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300295', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['001205', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['000407', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002028', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002866', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002309', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002772', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600455', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002421', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002706', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300342', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['688059', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['301165', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002154', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300343', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['600230', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002742', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['000635', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['002225', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['000848', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['300187', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-15"]} | 2026-08-17T09:52:17 |
| UPDATE | ['920992', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-14"]} | 2026-08-17T09:52:17 |
| UPDATE | ['920015', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-14"]} | 2026-08-17T09:52:17 |
| UPDATE | ['920274', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-14"]} | 2026-08-17T09:52:17 |
| UPDATE | ['920429', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-14"]} | 2026-08-17T09:52:17 |
| UPDATE | ['920819', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-14"]} | 2026-08-17T09:52:17 |
| UPDATE | ['920510', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-14"]} | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['605007', '2026-06-30'] | {"code": "605007", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['002455', '2026-06-30'] | {"code": "002455", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['002550', '2026-06-30'] | {"code": "002550", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['001376', '2026-06-30'] | {"code": "001376", "report": "2026-06-30", "first": "2026-08-07", "effective": "2026-08-28", "is_publish": "0", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['920981', '2026-06-30'] | {"code": "920981", "report": "2026-06-30", "first": "2026-08-07", "effective": "2026-08-07", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['000695', '2026-06-30'] | {"code": "000695", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['300947', '2026-06-30'] | {"code": "300947", "report": "2026-06-30", "first": "2026-08-07", "effective": "2026-07-31", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['688345', '2026-06-30'] | {"code": "688345", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-15", "is_publish": "0", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['920475', '2026-06-30'] | {"code": "920475", "report": "2026-06-30", "first": "2026-08-07", "effective": "2026-08-07", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['001203', '2026-06-30'] | {"code": "001203", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['600829', '2026-06-30'] | {"code": "600829", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['600433', '2026-06-30'] | {"code": "600433", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['002200', '2026-06-30'] | {"code": "002200", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['688581', '2026-06-30'] | {"code": "688581", "report": "2026-06-30", "first": "2026-08-07", "effective": "2026-08-07", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['688130', '2026-06-30'] | {"code": "688130", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['000831', '2026-06-30'] | {"code": "000831", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['920247', '2026-06-30'] | {"code": "920247", "report": "2026-06-30", "first": "2026-08-07", "effective": "2026-08-07", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['002828', '2026-06-30'] | {"code": "002828", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['300529', '2026-06-30'] | {"code": "300529", "report": "2026-06-30", "first": "2026-08-07", "effective": "2026-08-07", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['300283', '2026-06-30'] | {"code": "300283", "report": "2026-06-30", "first": "2026-08-07", "effective": "2026-08-07", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['600500', '2026-06-30'] | {"code": "600500", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['001389', '2026-06-30'] | {"code": "001389", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['300455', '2026-06-30'] | {"code": "300455", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['600770', '2026-06-30'] | {"code": "600770", "report": "2026-06-30", "first": "2026-08-07", "effective": "2026-08-07", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['300647', '2026-06-30'] | {"code": "300647", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['300773', '2026-06-30'] | {"code": "300773", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['601339', '2026-06-30'] | {"code": "601339", "report": "2026-06-30", "first": "2026-08-07", "effective": "2026-08-07", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['600641', '2026-06-30'] | {"code": "600641", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-01", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['603586', '2026-06-30'] | {"code": "603586", "report": "2026-06-30", "first": "2026-08-07", "effective": "2026-08-07", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['603822', '2026-06-30'] | {"code": "603822", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['688549', '2026-06-30'] | {"code": "688549", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['002519', '2026-06-30'] | {"code": "002519", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['300146', '2026-06-30'] | {"code": "300146", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['002177', '2026-06-30'] | {"code": "002177", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['688082', '2026-06-30'] | {"code": "688082", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['301091', '2026-06-30'] | {"code": "301091", "report": "2026-06-30", "first": "2026-08-07", "effective": "2026-08-07", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['603132', '2026-06-30'] | {"code": "603132", "report": "2026-06-30", "first": "2026-08-07", "effective": "2026-08-07", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['688256', '2026-06-30'] | {"code": "688256", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['603508', '2026-06-30'] | {"code": "603508", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['001380', '2026-06-30'] | {"code": "001380", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-27", "is_publish": "0", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['300042', '2026-06-30'] | {"code": "300042", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['301361', '2026-06-30'] | {"code": "301361", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['002852', '2026-06-30'] | {"code": "002852", "report": "2026-06-30", "first": "2026-08-07", "effective": "2026-08-07", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['688167', '2026-06-30'] | {"code": "688167", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['300507', '2026-06-30'] | {"code": "300507", "report": "2026-06-30", "first": "2026-08-08", "effective": "2026-08-08", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['920007', '2026-06-30'] | {"code": "920007", "report": "2026-06-30", "first": "2026-08-07", "effective": "2026-08-07", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['002813', '2026-06-30'] | {"code": "002813", "report": "2026-06-30", "first": "2026-08-07", "effective": "2026-08-07", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['200512', '2026-06-30'] | {"code": "200512", "report": "2026-06-30", "first": "2026-08-07", "effective": "2026-08-07", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| DELETE_OR_DISAPPEAR | ['002372', '2026-06-30'] | {"code": "002372", "report": "2026-06-30", "first": "2026-08-07", "effective": "2026-08-07", "is_publish": "1", "actual" | 2026-08-17T09:52:17 |
| UPDATE | ['688484', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688205', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603580', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603406', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002170', '2026-06-30'] | {"effective": ["2026-08-29", "2026-08-28"], "chg1": ["", "2026-08-28"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002240', '2026-06-30'] | {"effective": ["2026-08-29", "2026-08-25"], "chg1": ["", "2026-08-25"]} | 2026-08-18T11:35:08 |
| UPDATE | ['600720', '2026-06-30'] | {"effective": ["2026-08-29", "2026-08-28"], "chg1": ["", "2026-08-28"]} | 2026-08-18T11:35:08 |
| UPDATE | ['601800', '2026-06-30'] | {"effective": ["2026-08-29", "2026-08-28"], "chg1": ["", "2026-08-28"]} | 2026-08-18T11:35:08 |
| UPDATE | ['000921', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002191', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['920427', '2026-06-30'] | {"effective": ["2026-08-28", "2026-08-24"], "chg1": ["", "2026-08-24"]} | 2026-08-18T11:35:08 |
| INSERT | ['301717', '2026-06-30'] | {"code": "301717", "report": "2026-06-30", "first": "2026-08-27", "effective": "2026-08-27", "is_publish": "0", "actual" | 2026-08-18T11:35:08 |
| UPDATE | ['002069', '2026-06-30'] | {"effective": ["2026-08-27", "2026-08-22"], "chg1": ["", "2026-08-22"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688646', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688319', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['000626', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300835', '2026-06-30'] | {"effective": ["2026-08-27", "2026-08-29"], "chg1": ["", "2026-08-29"]} | 2026-08-18T11:35:08 |
| UPDATE | ['600593', '2026-06-30'] | {"effective": ["2026-08-26", "2026-08-31"], "chg1": ["", "2026-08-31"]} | 2026-08-18T11:35:08 |
| UPDATE | ['920720', '2026-06-30'] | {"effective": ["2026-08-26", "2026-08-28"], "chg1": ["", "2026-08-28"]} | 2026-08-18T11:35:08 |
| UPDATE | ['920022', '2026-06-30'] | {"effective": ["2026-08-26", "2026-08-24"], "chg1": ["", "2026-08-24"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002207', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300479', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002312', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002785', '2026-06-30'] | {"effective": ["2026-08-25", "2026-08-29"], "chg1": ["", "2026-08-29"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300241', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['601117', '2026-06-30'] | {"effective": ["2026-08-25", "2026-08-31"], "chg1": ["", "2026-08-31"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002531', '2026-06-30'] | {"effective": ["2026-08-25", "2026-08-31"], "chg1": ["", "2026-08-31"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688150', '2026-06-30'] | {"effective": ["2026-08-25", "2026-08-31"], "chg1": ["", "2026-08-31"]} | 2026-08-18T11:35:08 |
| UPDATE | ['920856', '2026-06-30'] | {"effective": ["2026-08-25", "2026-08-24"], "chg1": ["", "2026-08-24"]} | 2026-08-18T11:35:08 |
| UPDATE | ['600012', '2026-06-30'] | {"effective": ["2026-08-25", "2026-08-28"], "chg1": ["", "2026-08-28"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002224', '2026-06-30'] | {"effective": ["2026-08-24", "2026-08-27"], "chg1": ["", "2026-08-27"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688521', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002080', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['600515', '2026-06-30'] | {"effective": ["2026-08-21", "2026-08-22"], "chg1": ["", "2026-08-22"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300765', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002546', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['301069', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['600889', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688660', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['600583', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002192', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688779', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['605128', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['601677', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['600795', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002859', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['301129', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['000816', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300575', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002489', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002438', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603071', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603049', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002563', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['000020', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688077', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['600425', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603332', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603031', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603369', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603293', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['000819', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['600366', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688036', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['000049', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002788', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002083', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603284', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603196', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688510', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300390', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688582', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002284', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688002', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['000526', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688328', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603077', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603556', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['600673', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['600326', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603093', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688545', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603893', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['301025', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002164', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002407', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300435', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300976', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603189', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['600243', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300596', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002245', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['000551', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002615', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002734', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['301263', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002846', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['000902', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['301251', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002664', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300908', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300610', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002406', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300859', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300967', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300240', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002931', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002722', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002115', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['000582', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['301183', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002933', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['301363', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['600078', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002879', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['000430', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['600753', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603398', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300620', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002172', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['301107', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['600120', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['600096', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['600871', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300580', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['605299', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688112', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603227', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002668', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300018', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['003022', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603322', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688188', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['600301', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300807', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['000868', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688656', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603129', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603848', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['000506', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['601702', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688448', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688182', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['601112', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002150', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002803', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603588', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002997', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['688385', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300205', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['300841', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['002262', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['603281', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-18T11:35:08 |
| UPDATE | ['920139', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-17"]} | 2026-08-18T11:35:08 |
| UPDATE | ['920035', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-17"]} | 2026-08-18T11:35:08 |
| UPDATE | ['920418', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-17"]} | 2026-08-18T11:35:08 |
| UPDATE | ['920871', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-17"]} | 2026-08-18T11:35:08 |
| UPDATE | ['920208', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-17"]} | 2026-08-18T11:35:08 |
| UPDATE | ['920476', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-17"]} | 2026-08-18T11:35:08 |
| DELETE_OR_DISAPPEAR | ['603102', '2026-06-30'] | {"code": "603102", "report": "2026-06-30", "first": "2026-08-10", "effective": "2026-08-10", "is_publish": "1", "actual" | 2026-08-18T11:35:08 |
| DELETE_OR_DISAPPEAR | ['920089', '2026-06-30'] | {"code": "920089", "report": "2026-06-30", "first": "2026-08-10", "effective": "2026-08-10", "is_publish": "1", "actual" | 2026-08-18T11:35:08 |
| DELETE_OR_DISAPPEAR | ['002246', '2026-06-30'] | {"code": "002246", "report": "2026-06-30", "first": "2026-08-10", "effective": "2026-08-10", "is_publish": "1", "actual" | 2026-08-18T11:35:08 |
| DELETE_OR_DISAPPEAR | ['688795', '2026-06-30'] | {"code": "688795", "report": "2026-06-30", "first": "2026-08-10", "effective": "2026-08-10", "is_publish": "1", "actual" | 2026-08-18T11:35:08 |
| DELETE_OR_DISAPPEAR | ['000909', '2026-06-30'] | {"code": "000909", "report": "2026-06-30", "first": "2026-08-10", "effective": "2026-08-12", "is_publish": "1", "actual" | 2026-08-18T11:35:08 |
| DELETE_OR_DISAPPEAR | ['920304', '2026-06-30'] | {"code": "920304", "report": "2026-06-30", "first": "2026-08-10", "effective": "2026-08-10", "is_publish": "1", "actual" | 2026-08-18T11:35:08 |
| DELETE_OR_DISAPPEAR | ['001221', '2026-06-30'] | {"code": "001221", "report": "2026-06-30", "first": "2026-08-10", "effective": "2026-08-10", "is_publish": "1", "actual" | 2026-08-18T11:35:08 |
| DELETE_OR_DISAPPEAR | ['920751', '2026-06-30'] | {"code": "920751", "report": "2026-06-30", "first": "2026-08-10", "effective": "2026-08-10", "is_publish": "1", "actual" | 2026-08-18T11:35:08 |
| DELETE_OR_DISAPPEAR | ['920017', '2026-06-30'] | {"code": "920017", "report": "2026-06-30", "first": "2026-08-10", "effective": "2026-08-10", "is_publish": "1", "actual" | 2026-08-18T11:35:08 |
| DELETE_OR_DISAPPEAR | ['920190', '2026-06-30'] | {"code": "920190", "report": "2026-06-30", "first": "2026-08-10", "effective": "2026-08-10", "is_publish": "1", "actual" | 2026-08-18T11:35:08 |
| DELETE_OR_DISAPPEAR | ['688689', '2026-06-30'] | {"code": "688689", "report": "2026-06-30", "first": "2026-08-10", "effective": "2026-08-10", "is_publish": "1", "actual" | 2026-08-18T11:35:08 |
| DELETE_OR_DISAPPEAR | ['300184', '2026-06-30'] | {"code": "300184", "report": "2026-06-30", "first": "2026-08-10", "effective": "2026-08-10", "is_publish": "1", "actual" | 2026-08-18T11:35:08 |
| DELETE_OR_DISAPPEAR | ['300426', '2026-06-30'] | {"code": "300426", "report": "2026-06-30", "first": "2026-08-10", "effective": "2026-08-10", "is_publish": "1", "actual" | 2026-08-18T11:35:08 |
| DELETE_OR_DISAPPEAR | ['920571', '2026-06-30'] | {"code": "920571", "report": "2026-06-30", "first": "2026-08-10", "effective": "2026-08-10", "is_publish": "1", "actual" | 2026-08-18T11:35:08 |
| DELETE_OR_DISAPPEAR | ['002261', '2026-06-30'] | {"code": "002261", "report": "2026-06-30", "first": "2026-08-10", "effective": "2026-08-10", "is_publish": "1", "actual" | 2026-08-18T11:35:08 |
| DELETE_OR_DISAPPEAR | ['920576', '2026-06-30'] | {"code": "920576", "report": "2026-06-30", "first": "2026-08-10", "effective": "2026-08-10", "is_publish": "1", "actual" | 2026-08-18T11:35:08 |
| UPDATE | ['605588', '2026-06-30'] | {"effective": ["2026-08-31", "2026-08-25"], "chg1": ["", "2026-08-25"]} | 2026-08-19T09:52:36 |
| UPDATE | ['688627', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['000605', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['688635', '2026-06-30'] | {"effective": ["2026-08-28", "2026-08-26"], "chg1": ["", "2026-08-26"]} | 2026-08-19T09:52:36 |
| UPDATE | ['000711', '2026-06-30'] | {"effective": ["2026-08-28", "2026-08-20"], "chg1": ["", "2026-08-20"]} | 2026-08-19T09:52:36 |
| INSERT | ['688826', '2026-06-30'] | {"code": "688826", "report": "2026-06-30", "first": "2026-08-27", "effective": "2026-08-27", "is_publish": "0", "actual" | 2026-08-19T09:52:36 |
| UPDATE | ['300057', '2026-06-30'] | {"effective": ["2026-08-27", "2026-08-29"], "chg1": ["", "2026-08-29"]} | 2026-08-19T09:52:36 |
| UPDATE | ['300681', '2026-06-30'] | {"effective": ["2026-08-27", "2026-08-29"], "chg1": ["", "2026-08-29"]} | 2026-08-19T09:52:36 |
| UPDATE | ['002506', '2026-06-30'] | {"effective": ["2026-08-27", "2026-08-29"], "chg1": ["", "2026-08-29"]} | 2026-08-19T09:52:36 |
| UPDATE | ['920090', '2026-06-30'] | {"effective": ["2026-08-27", "2026-08-20"], "chg1": ["", "2026-08-20"]} | 2026-08-19T09:52:36 |
| UPDATE | ['000876', '2026-06-30'] | {"effective": ["2026-08-27", "2026-08-29"], "chg1": ["", "2026-08-29"]} | 2026-08-19T09:52:36 |
| UPDATE | ['002528', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['920985', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-19T09:52:36 |
| UPDATE | ['002156', '2026-06-30'] | {"effective": ["2026-08-26", "2026-08-29"], "chg1": ["", "2026-08-29"]} | 2026-08-19T09:52:36 |
| UPDATE | ['000078', '2026-06-30'] | {"effective": ["2026-08-26", "2026-08-29"], "chg1": ["", "2026-08-29"]} | 2026-08-19T09:52:36 |
| UPDATE | ['920183', '2026-06-30'] | {"effective": ["2026-08-26", "2026-08-28"], "chg1": ["", "2026-08-28"]} | 2026-08-19T09:52:36 |
| UPDATE | ['600605', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['001393', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['301007', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['600133', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['600738', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['601009', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['300394', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['300480', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['601952', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['688662', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['600338', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['000659', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['002402', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['301399', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['300365', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['000553', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['002043', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['603023', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['300296', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['603366', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['603075', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['600987', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['002973', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['688683', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['603986', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['600769', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['002857', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['600901', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['605003', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['603209', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['688278', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['688610', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['002027', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['600050', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['002895', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['600961', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['600011', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['301563', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['001378', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['301469', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['605006', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['688569', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['002445', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['002810', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['688766', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['601211', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['688332', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['300855', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['002886', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['601101', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['600444', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['301299', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['301528', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['600702', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['600660', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['301373', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['001301', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['603799', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['603182', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['601609', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['300641', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['601066', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['300628', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['600573', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['002749', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['002532', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['688297', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-19"]} | 2026-08-19T09:52:36 |
| UPDATE | ['920206', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-19T09:52:36 |
| UPDATE | ['920191', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-19T09:52:36 |
| UPDATE | ['920212', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-19T09:52:36 |
| UPDATE | ['920005', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-19T09:52:36 |
| UPDATE | ['920396', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-19T09:52:36 |
| UPDATE | ['920110', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-19T09:52:36 |
| UPDATE | ['920026', '2026-06-30'] | {"is_publish": ["0", "1"], "actual": ["", "2026-08-18"]} | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['920509', '2026-06-30'] | {"code": "920509", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['001207', '2026-06-30'] | {"code": "001207", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['600269', '2026-06-30'] | {"code": "600269", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['603119', '2026-06-30'] | {"code": "603119", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['002825', '2026-06-30'] | {"code": "002825", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['688309', '2026-06-30'] | {"code": "688309", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['002587', '2026-06-30'] | {"code": "002587", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['689009', '2026-06-30'] | {"code": "689009", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['000762', '2026-06-30'] | {"code": "000762", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['002962', '2026-06-30'] | {"code": "002962", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['688469', '2026-06-30'] | {"code": "688469", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['600255', '2026-06-30'] | {"code": "600255", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['600203', '2026-06-30'] | {"code": "600203", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['300272', '2026-06-30'] | {"code": "300272", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-28", "is_publish": "0", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['002033', '2026-06-30'] | {"code": "002033", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['920703', '2026-06-30'] | {"code": "920703", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['002391', '2026-06-30'] | {"code": "002391", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['600066', '2026-06-30'] | {"code": "600066", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['002149', '2026-06-30'] | {"code": "002149", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-25", "is_publish": "0", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['688148', '2026-06-30'] | {"code": "688148", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['300172', '2026-06-30'] | {"code": "300172", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['600768', '2026-06-30'] | {"code": "600768", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['002633', '2026-06-30'] | {"code": "002633", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['600309', '2026-06-30'] | {"code": "600309", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-25", "is_publish": "0", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['300725', '2026-06-30'] | {"code": "300725", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['002233', '2026-06-30'] | {"code": "002233", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['688600', '2026-06-30'] | {"code": "688600", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['000703', '2026-06-30'] | {"code": "000703", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['000408', '2026-06-30'] | {"code": "000408", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['000680', '2026-06-30'] | {"code": "000680", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['603096', '2026-06-30'] | {"code": "603096", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['688035', '2026-06-30'] | {"code": "688035", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['300437', '2026-06-30'] | {"code": "300437", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['688612', '2026-06-30'] | {"code": "688612", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-11", "is_publish": "1", "actual" | 2026-08-19T09:52:36 |
| DELETE_OR_DISAPPEAR | ['300120', '2026-06-30'] | {"code": "300120", "report": "2026-06-30", "first": "2026-08-11", "effective": "2026-08-29", "is_publish": "0", "actual" | 2026-08-19T09:52:36 |

> 结论：PF 观测日=5，RA 观测日=5；观测已满足中止条件，能力卡可据此更新四态标注。
