# 后续实施任务清单 (Sprint 7-12)

> [!NOTE]
> 以下任务清单供编码阶段逐项推进使用。每项任务标注了前置依赖（`⬅` 标记），无依赖项可并行执行。

---

## Sprint 7：种子策略 `compiler_payload` v2 Schema 升级 ⚠️ 最高优先级

> **目标**: 让公式引擎对 6 个内置策略真正生效，脱离 legacy fallback

### 后端任务

- [ ] **S7-B1** 为 `hf_cancel_avoid` 设计 v2 `compiler_payload`
  - 添加 `formula_version: "v2"` 标记
  - 添加 `entry_rules`: CancelRate >= 0.6 AND OrderFlowToxicity (toxicity_z >= 2.0)，logic=AND
  - 添加 `exit_rules`: mode=fixed, max_holding_days=1 (Avoid 类策略不持仓)
  - 添加 `position_sizing`: mode=fixed_pct, target_pct=0.0, max_pct=0.0 (阻断策略不开仓)
  - 添加 `risk_control`: max_daily_trades=10, max_concurrent_positions=0, cooldown_bars=5
  - **保留**旧字段 (`action_map`, `entry_delay_minutes` 等) 做向后兼容

- [ ] **S7-B2** 为 `book_flicker_avoid` 设计 v2 `compiler_payload`
  - `entry_rules`: BookFlickerScore (flicker_score >= 0.7) AND SpreadVolatility (spread_vol_z >= 2.5)
  - `exit_rules`: mode=fixed, max_holding_days=1
  - `position_sizing`: target_pct=0.0, max_pct=0.0

- [ ] **S7-B3** 为 `ofi_rebound_income` 设计 v2 `compiler_payload`
  - `entry_rules`: OFI 极端偏离 (ofi_z <= -2.0)
  - `exit_rules`: mode=dynamic, max_holding_days=5, trailing_stop_pct=0.04, take_profit_pct=0.06, stop_loss_pct=0.02
  - `position_sizing`: target_pct=0.15, max_pct=0.3
  - `risk_control`: max_daily_trades=5, max_concurrent_positions=3, cooldown_bars=3

- [ ] **S7-B4** 为 `vpin_momentum_income` 设计 v2 `compiler_payload`
  - `entry_rules`: VPIN >= 0.7 AND TradeIntensity (intensity_z >= 2.0)
  - `exit_rules`: mode=dynamic, max_holding_days=5, take_profit_pct=0.08, stop_loss_pct=0.03
  - `position_sizing`: target_pct=0.15, max_pct=0.3

- [ ] **S7-B5** 为 `breakout_follow_income` 设计 v2 `compiler_payload`
  - `entry_rules`: change_pct >= 3.0 AND volume_ratio >= 1.5 (使用 HistoricalBar 可直接获取的字段)
  - `exit_rules`: mode=dynamic, max_holding_days=10, trailing_stop_pct=0.05, take_profit_pct=0.08, stop_loss_pct=0.03
  - `position_sizing`: target_pct=0.1, max_pct=0.15
  - `risk_control`: max_daily_trades=5, max_concurrent_positions=3, cooldown_bars=2

- [ ] **S7-B6** 为 `reversal_rebound_income` 设计 v2 `compiler_payload`
  - `entry_rules`: change_pct <= -5.0（大跌日）, 需额外上下文字段 `reversal_body_pct >= 0.6`
  - `exit_rules`: mode=dynamic, max_holding_days=8, take_profit_pct=0.06, stop_loss_pct=0.04
  - `position_sizing`: target_pct=0.1, max_pct=0.15

- [ ] **S7-B7** 修改 `_build_builtin_blueprints()` 中 6 个蓝图的 `compiler_payload` ⬅ S7-B1 ~ S7-B6
  - 将设计好的 v2 payload 写入各蓝图

- [ ] **S7-B8** 修改 `_upsert_version()` 实现种子版本升级逻辑 ⬅ S7-B7
  - 检测现有版本 `version_code == "builtin-v1"` → 标记 `is_active=False`
  - 创建新版本 `version_code = "builtin-v2"`, `version_no = 2`, `is_active=True`
  - 新版本使用 v2 `compiler_payload`

### 验证任务

- [ ] **S7-V1** 系统启动后，6 个内置策略的活跃版本 `compiler_payload` 包含 `formula_version: "v2"`
- [ ] **S7-V2** `FormulaEngine` 初始化时 `legacy_mode = False`
- [ ] **S7-V3** 回测 `breakout_follow_income` → 入场仅在公式条件满足时触发
- [ ] **S7-V4** 修改 `exit_rules.stop_loss_pct` → 回测中亏损交易在止损线平仓
- [ ] **S7-V5** Avoid 类策略 (`hf_cancel_avoid`) → `position_sizing.max_pct = 0` → 不产生交易

---

## Sprint 8：日K事件检测器

> **目标**: 让 `daily_kline` 事件类型在历史回测中能正确产生候选事件

### 后端任务

- [ ] **S8-B1** 分析 `historical_event_detector.py` 现有事件检测逻辑结构
  - 理解 `detect_events(scope, bars_by_symbol)` 的调用模式
  - 理解 `HistoricalEventCandidate` 的必需字段
  - 特别关注 `signal_context` 中的 `entry_date`, `planned_exit_date`, `observed_last_date`

- [ ] **S8-B2** 在 `historical_event_detector.py` 新增 `daily_kline` 事件检测逻辑 ⬅ S8-B1
  - 突破事件: `change_pct >= 阈值 AND volume_ratio >= 阈值`
  - 反转事件: `change_pct <= -阈值 AND 满足反转形态`
  - 阈值从策略的 `compiler_payload.thresholds` 或默认值获取

- [ ] **S8-B3** 在 `historical_market_data_service.py` 增加 `volume_ratio` 派生字段计算 ⬅ S8-B2
  - 定义滚动窗口（如 20 日）
  - `volume_ratio = 当日成交量 / 过去 N 日平均成交量`
  - 将 `volume_ratio` 附加到 `HistoricalBar` 的上下文中（或新增字段）

- [ ] **S8-B4** 确保 `signal_context` 正确填充 ⬅ S8-B2
  - `entry_date`: 事件检测日的下一个交易日
  - `planned_exit_date`: 基于 `max_holding_days` 计算
  - `observed_last_date`: 事件检测日

### 验证任务

- [ ] **S8-V1** 回测 `breakout_follow_income` 策略 → 正确生成 `daily_kline` 类型候选事件
- [ ] **S8-V2** 回测 `reversal_rebound_income` → 正确生成反转类型候选
- [ ] **S8-V3** 候选事件的 `signal_context` 含有效的 `entry_date` / `planned_exit_date`
- [ ] **S8-V4** 事件候选数量合理（不为 0，也不是每根 K 线都触发）

---

## Sprint 9：AkShare 事件源真实接入

> **目标**: 将 3 个 AkShare 可覆盖的事件源从 Stub 升级为真实实现

### 后端任务

- [ ] **S9-B1** 调研 AkShare 北向资金 API
  - 确认可用函数：`ak.stock_hsgt_north_net_flow_in_em()` 等
  - 确认返回 DataFrame 字段和格式
  - 确认调用限制和频率

- [ ] **S9-B2** 实现 `NorthboundFlowSource.get_historical_data()` ⬅ S9-B1
  - 调用 AkShare 北向资金函数
  - DataFrame 字段映射到标准输出
  - 错误处理：网络异常 → 返回空 DataFrame + 日志

- [ ] **S9-B3** 实现 `NorthboundFlowSource.detect_events()` ⬅ S9-B2
  - 基于净流入变化异常检测（如 Z-score > 2 或 净流入 > 历史 N 日均值 × 2）
  - 生成 `DetectedEvent` 列表

- [ ] **S9-B4** 调研 AkShare 龙虎榜 API
  - 确认可用函数：`ak.stock_lhb_detail_em()` 等
  - 确认返回字段

- [ ] **S9-B5** 实现 `DragonTigerSource.get_historical_data()` ⬅ S9-B4
  - 调用 AkShare 龙虎榜函数
  - 返回结构化的机构买卖数据

- [ ] **S9-B6** 实现 `DragonTigerSource.detect_events()` ⬅ S9-B5
  - 基于机构净买入金额阈值生成事件

- [ ] **S9-B7** 调研 AkShare 公告/新闻 API
  - 确认可用函数：`ak.stock_notice_report()` 等
  - 确认公告类型字段

- [ ] **S9-B8** 实现 `AnnouncementEventSource.get_historical_data()` ⬅ S9-B7
  - 调用 AkShare 公告函数
  - 返回公告列表 DataFrame

- [ ] **S9-B9** 实现 `AnnouncementEventSource.detect_events()` ⬅ S9-B8
  - 基于公告类型（业绩预告/增减持/重大合同等）生成事件
  - 简单关键词情感判断（正面/负面/中性）

### 验证任务

- [ ] **S9-V1** 北向资金事件源 `test-connection` 正常返回 ok
- [ ] **S9-V2** 龙虎榜事件源返回真实历史数据（非空 DataFrame）
- [ ] **S9-V3** 公告事件源返回按类型分类的公告列表
- [ ] **S9-V4** 3 个事件源在 AkShare 网络异常时 graceful 降级

---

## Sprint 10：策略 #7-#12 种子添加

> **目标**: 将剩余 6 个策略种子化，完成 12 策略全集

### 后端任务

- [ ] **S10-B1** 定义策略 #9 `stat_arb_lag_income` 蓝图（仅依赖日K，可独立于 Sprint 9）
  - code: `stat_arb_lag_income`
  - event_type_code: `daily_kline`
  - core_factor: `Z-score`
  - `compiler_payload` v2: 基于配对价差 Z-score 的均值回归策略

- [ ] **S10-B2** 定义策略 #7 `panic_oversold_income` 蓝图
  - event_type_code: `daily_kline`（日K 部分）
  - core_factor: `RSI, NLP`（NLP 部分在 `compiler_payload` 中预留为可选条件）

- [ ] **S10-B3** 定义策略 #10 `northbound_track_income` 蓝图 ⬅ S9-B3
  - event_type_code: `northbound_flow`
  - core_factor: `NorthFlow`

- [ ] **S10-B4** 定义策略 #11 `announcement_event_income` 蓝图 ⬅ S9-B9
  - event_type_code: `announcement_event`
  - core_factor: `SentScore`

- [ ] **S10-B5** 定义策略 #12 `dragon_tiger_track_income` 蓝图 ⬅ S9-B6
  - event_type_code: `dragon_tiger`
  - core_factor: `InstitScore`

- [ ] **S10-B6** 定义策略 #8 `index_rebalance_income` 蓝图 ⬅ S9-B9
  - event_type_code: `announcement_event`
  - core_factor: `PE, ROE, PB`

- [ ] **S10-B7** 将 6 个蓝图添加到 `_build_builtin_blueprints()` ⬅ S10-B1 ~ S10-B6

- [ ] **S10-B8** 更新 `_NEW_BUILTIN_CODES` 集合，添加 6 个新 code ⬅ S10-B7

### 前端任务

- [ ] **S10-F1** 确认策略列表正确展示 12 个策略及其因子标签
- [ ] **S10-F2** 确认策略筛选（Avoid/Income）正确分组

### 验证任务

- [ ] **S10-V1** 系统启动 → 自动种子化 12 个策略
- [ ] **S10-V2** 每个新策略的 `core_factor`, `compiler_payload` 字段非空
- [ ] **S10-V3** 所有 12 个 `formula_version` 均为 `"v2"`
- [ ] **S10-V4** `daily_kline` 类策略 (#5, #6, #7, #9) 可通过 AkShare 回测

---

## Sprint 11：回测质量硬化

> **目标**: 提升回测引擎的数据质量和结果可信度

### 后端任务

- [ ] **S11-B1** `FormulaEngine.evaluate_entry()` 增加 `risk_control` 校验
  - 新增参数 `trade_count_today: int = 0`, `active_positions: int = 0`, `bars_since_last_trade: int = 999`
  - 若 `trade_count_today >= risk_control.max_daily_trades` → 返回 False
  - 若 `active_positions >= risk_control.max_concurrent_positions` → 返回 False
  - 若 `bars_since_last_trade < risk_control.cooldown_bars` → 返回 False

- [ ] **S11-B2** `_replay_with_formula_engine()` 传递 risk_control 上下文 ⬅ S11-B1
  - 跟踪当日交易计数
  - 传递给 `evaluate_entry()` 作为上下文

- [ ] **S11-B3** 在 `strategy_backtest_service.py` 新增交易滑点模拟
  - `BacktestRunRequest` 新增 `slippage_bps: float = 2.0` 可选字段
  - `entry_price = open * (1 + slippage_bps / 10000)`
  - `exit_price = close * (1 - slippage_bps / 10000)`

- [ ] **S11-B4** 新增回测对比 API ⬅ Sprint 4 完成
  - `BacktestCompareRequest` Schema: `run_id_a: int, run_id_b: int`
  - `BacktestCompareResponse` Schema: 两组 KPI + 差异值
  - `POST /api/backtest/compare` 端点

- [ ] **S11-B5** `BacktestRun` 增加滑点元数据字段
  - `slippage_bps: Mapped[float | None]` — 回测使用的滑点参数

### 前端任务

- [ ] **S11-F1** 回测参数表单增加"滑点 (bp)" 输入
- [ ] **S11-F2** 回测历史列表增加"对比"操作按钮
- [ ] **S11-F3** 回测对比结果并排展示 KPI + 差异高亮

### 验证任务

- [ ] **S11-V1** `risk_control` 约束生效：超过 `max_daily_trades` 后不再入场
- [ ] **S11-V2** 滑点参数影响实际入场/出场价
- [ ] **S11-V3** 回测对比 API 正确返回两组结果及差异

---

## Sprint 12：端到端集成验证

> **目标**: 全系统端到端烟雾测试 + 操作文档

### 验证任务

- [ ] **S12-V1** 启动系统 → 12 个策略自动种子化
- [ ] **S12-V2** 策略管理 → 创建/编辑/删除用户自建策略
- [ ] **S12-V3** 回测（v2 公式） → `breakout_follow_income` 30 天回测正常
- [ ] **S12-V4** 回测（legacy） → 旧 payload 固定 5 日逻辑一致
- [ ] **S12-V5** AkShare 数据 → `MARKET_DATA_SOURCE=akshare` 拉取成功
- [ ] **S12-V6** AkShare 缓存 → 数据写入 `daily_kline` 表
- [ ] **S12-V7** 偏差分析 → 散点图 + 归因（含滑点/换手率）
- [ ] **S12-V8** 优化建议 → 低胜率策略显示禁用建议
- [ ] **S12-V9** 模拟交易 → 手动模式触发 + 持仓面板更新
- [ ] **S12-V10** 事件源面板 → 北向/龙虎/公告源状态正确
- [ ] **S12-V11** 全页面导航 → 无 JS 报错、无死链

### 文档任务

- [ ] **S12-D1** 创建 `docs/operational_guide.md` — 部署配置项说明
- [ ] **S12-D2** 创建 AkShare 数据源使用指南（限流说明、常见问题）
- [ ] **S12-D3** 创建策略创建最佳实践文档（v2 payload 模板）

---

## 任务统计

| Sprint | 后端 | 前端 | 验证 | 文档 | 总计 |
|--------|------|------|------|------|------|
| Sprint 7 | 8 | 0 | 5 | 0 | **13** |
| Sprint 8 | 4 | 0 | 4 | 0 | **8** |
| Sprint 9 | 9 | 0 | 4 | 0 | **13** |
| Sprint 10 | 8 | 2 | 4 | 0 | **14** |
| Sprint 11 | 5 | 3 | 3 | 0 | **11** |
| Sprint 12 | 0 | 0 | 11 | 3 | **14** |
| **总计** | **34** | **5** | **31** | **3** | **73** |
