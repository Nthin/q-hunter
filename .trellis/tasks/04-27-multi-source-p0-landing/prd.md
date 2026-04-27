# PRD — Multi-source P0 Landing (realtime fallback + eastmoney verification)

## 背景

q-hunter 当前数据源不稳定、日常降级运行、部分因子（资金流 / 概念资金流 / 市场宽度 / 业绩预告 / 财报预约）完全缺失。`docs/datasource/enhancement/2026-04-27-multi-source-enhancement-research.md` 已给出 P0/P1/P2/P3 优先级与硬约束。

## 权威设计

**所有实施细节以 `docs/datasource/enhancement/2026-04-27-p0-implementation-plan.md` 为准。** 本 PRD 不重复其内容，仅作为执行入口；如二者出现冲突，以计划文档为准并修订本 PRD。

辅助文档：
- 上游研究：`docs/datasource/enhancement/2026-04-27-multi-source-enhancement-research.md`
- 旧 qh 实测（落地后由本任务回写更新）：`docs/datasource/eastmoney-datasource-api.md`
- 数据源登记（落地后追加章节）：`docs/datasource/data-source-registry.md`

## 硬约束（必读）

1. 所有 qh 验真必须在 `ssh qh` 的 `q_hunter_app` 容器内执行；本地 / ali / 阿里云结果一律不算数。
2. 不得引用历史 ali 测试结论；如需引用必须在 qh 容器内重新验证。
3. **新增硬过滤条件前**必须先完成 qh 稳定数据源 + 字段覆盖验证；本任务所有新登记字段统一 `hard_filter_ready=False`。
4. 不引入 AkShare 全量、Rust Level1、ClickHouse 作为主链路依赖。

## 范围

### In Scope

#### P0-1 实时快照降级 provider 化（计划文档 §4）

- [ ] 升级 `_SimpleCircuitBreaker` 支持按错误类型分桶（429→120s / 403→300s / 其他→30s），不破坏 `bridge_quote_breaker` 既有阈值。
- [ ] `SinaRealtimeProvider` 内部失败计数桶化；单测覆盖三种错误分类。
- [ ] 新增 `TencentRealtimeProvider`（端点 `http://qt.gtimg.cn/q=...`）+ qh 验真 + 单测。
- [ ] 新增 `EastmoneyRealtimeProvider`（端点 `https://82.push2.eastmoney.com/api/qt/ulist.np/get`），**首先在 qh 容器内复测**；若仍 `rc=102`，标记「已计划未启用」，不接入降级链，并回写旧文档。
- [ ] `RealtimeMarketDataProvider` 串入 Tencent / Eastmoney（视复测决定），目标链路 bridge → PyTDX → Sina → Tencent → Eastmoney(可选)。
- [ ] `docs/datasource/data-source-registry.md` 追加新浪 / 腾讯 / 东财实时快照章节。

#### P0-2 东财五接口 qh 验真 + 字段契约（计划文档 §5）

- [ ] `akshare_provider.get_stock_money_flow_daily`（`push2his.../fflow/daykline/get`）+ qh 验真；保留现有 `get_stock_money_flow` 不替换。
- [ ] `akshare_provider.get_concept_money_flow`（`82.push2.../clist/get`，`fs=m:90+t:3+f:!50`）+ qh 验真。
- [ ] `akshare_provider.get_market_breadth`（基于 `clist/get` 全市场聚合）+ qh 验真；区分主板 / 创业板 / 科创板涨停识别。
- [ ] `akshare_provider.get_performance_forecast`（`RPT_PUBLIC_OP_NEWPREDICT`）+ qh 验真。
- [ ] `akshare_provider.get_report_appointment`（`RPT_PUBLIC_BS_APPOIN`）+ qh 验真；**禁止** `UPDATE_DATE` 过滤；使用 `FIRST_APPOINT_DATE` / `ACTUAL_PUBLISH_DATE`。
- [ ] `FIELD_DATA_CONTRACTS` 登记五项对应 field_key，统一 `hard_filter_ready=False`。
- [ ] `docs/datasource/data-source-registry.md` 追加五项数据维度章节。
- [ ] `docs/datasource/eastmoney-datasource-api.md` 回写：`ulist.np/get` 状态、`UPDATE_DATE` 警告、与本计划的对照说明。

### Out of Scope

- P1：`daily_basic` / 新闻事件覆盖。
- P2：从 `daily_bars` 派生技术指标；THS 主题。
- P3：Level1 历史归档独立服务。
- 字段硬过滤化（`hard_filter_ready=True`）—— 独立后续动作，需先完成 qh 稳定性 + 字段覆盖证明。

## 推荐落地顺序（PR 粒度）

详见计划文档 §6。摘要：

1. **PR-1**：`_SimpleCircuitBreaker` 升级 + Sina 桶化 + Tencent 新增 + 链路接入。
2. **PR-2**：Eastmoney 实时快照 qh 复测 + 接入或标记未启用 + 回写旧文档对应段。
3. **PR-3**：个股资金流（日频）+ 概念资金流 + 字段契约登记。
4. **PR-4**：市场宽度 + 业绩预告 + 财报预约 + 字段契约登记 + 文档回写。

## 验收

执行计划文档 §7 验收清单全部条目；每条须附 qh 容器内执行的命令 + 关键字段非空截断日志摘要。
