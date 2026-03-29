# 修复任务清单 — Code Review 整改

> [!IMPORTANT]
> 以下任务基于 [Code Review Report](file:///Users/xxf/.gemini/antigravity/brain/bbc64ee3-c4ee-4446-91fd-aa24715cca84/code_review_report.md) 和 [Implementation Plan v3.1](file:///Users/xxf/.gemini/antigravity/brain/bbc64ee3-c4ee-4446-91fd-aa24715cca84/implementation_plan.md)  
> 前置依赖用 `⬅` 标记。策略总数确认为 **13 个**，非 daily_kline 回测采用**方案 B（桥接层）**。

---

## P0-A：策略参数覆盖修复（Fix-1）

> **目标**: 让策略特定的 exit_rules/risk_control/position_sizing 真正生效

- [ ] **FX-01** 重构 `_build_v2_compiler_payload()` 函数签名
  - 新增参数: `exit_rules`, `position_sizing`, `risk_control`, `entry_logic`（均 `dict | None = None`）
  - 当外部传入时**优先使用外部值**，否则使用当前默认值
  - Finding: CR-01
  - 文件: `app/services/strategy_seed_service.py` L833-875

- [ ] **FX-02** 为 `hf_cancel_avoid` 蓝图传入 Avoid 专属参数 ⬅ FX-01
  - `exit_rules`: `{"mode": "fixed", "max_holding_days": 1, "trailing_stop_pct": 0, "take_profit_pct": 0, "stop_loss_pct": 0}`
  - `position_sizing`: `{"mode": "fixed_pct", "target_pct": 0.0, "max_pct": 0.0}`
  - `risk_control`: `{"max_daily_trades": 10, "max_concurrent_positions": 0, "cooldown_bars": 5}`

- [ ] **FX-03** 为 `book_flicker_avoid` 蓝图传入 Avoid 专属参数 ⬅ FX-01
  - 同 FX-02 结构

- [ ] **FX-04** 为 `ofi_rebound_income` 蓝图传入 Income 动态出场参数 ⬅ FX-01
  - `exit_rules`: `{"mode": "dynamic", "max_holding_days": 5, "trailing_stop_pct": 0.04, "take_profit_pct": 0.06, "stop_loss_pct": 0.02}`
  - `position_sizing`: `{"mode": "fixed_pct", "target_pct": 0.15, "max_pct": 0.3}`
  - `risk_control`: `{"max_daily_trades": 5, "max_concurrent_positions": 3, "cooldown_bars": 3}`

- [ ] **FX-05** 为 `vpin_momentum_income` 蓝图传入 Income 动态出场参数 ⬅ FX-01
  - `exit_rules`: `{"mode": "dynamic", "max_holding_days": 5, "trailing_stop_pct": 0.0, "take_profit_pct": 0.08, "stop_loss_pct": 0.03}`
  - `position_sizing`: `{"mode": "fixed_pct", "target_pct": 0.15, "max_pct": 0.3}`

- [ ] **FX-06** 为 `breakout_follow_income` 蓝图传入 Income 动态出场参数 ⬅ FX-01
  - `exit_rules`: `{"mode": "dynamic", "max_holding_days": 10, "trailing_stop_pct": 0.05, "take_profit_pct": 0.08, "stop_loss_pct": 0.03}`
  - `position_sizing`: `{"mode": "fixed_pct", "target_pct": 0.1, "max_pct": 0.15}`

- [ ] **FX-07** 为 `reversal_rebound_income` 蓝图传入 Income 动态出场参数 ⬅ FX-01
  - `exit_rules`: `{"mode": "dynamic", "max_holding_days": 8, "trailing_stop_pct": 0.0, "take_profit_pct": 0.06, "stop_loss_pct": 0.04}`
  - `position_sizing`: `{"mode": "fixed_pct", "target_pct": 0.1, "max_pct": 0.15}`

- [ ] **FX-08** 为 Sprint 10 新增 7 个策略批量补充参数 ⬅ FX-01
  - `volume_surge_follow_income`: dynamic, max_holding=5, tp=0.06, sl=0.03, target=0.1, max=0.15
  - `panic_oversold_income`: dynamic, max_holding=5, tp=0.08, sl=0.04, target=0.1, max=0.2
  - `stat_arb_lag_income`: dynamic, max_holding=10, tp=0.06, sl=0.03, target=0.1, max=0.15
  - `northbound_track_income`: dynamic, max_holding=10, tp=0.08, sl=0.04, target=0.1, max=0.2
  - `announcement_event_income`: dynamic, max_holding=15, tp=0.10, sl=0.05, target=0.1, max=0.15
  - `dragon_tiger_track_income`: dynamic, max_holding=8, tp=0.08, sl=0.04, target=0.1, max=0.2
  - `index_rebalance_income`: dynamic, max_holding=20, tp=0.10, sl=0.05, target=0.08, max=0.15

---

## P0-B：Avoid 策略 replay 阻断（Fix-2）

- [ ] **FX-09** 在 `replay_event()` 中使用 `formula_engine.compute_position_size()` 校验 quantity ⬅ FX-02
  - 在 v2 formula engine 路径入口增加 `compute_position_size()` 调用
  - 返回值 <= 0 时 → 返回 `skipped_risk_control` 结果
  - 文件: `app/services/historical_replay_service.py` L832 附近

---

## P0-B 验证

- [ ] **FX-V1** `breakout_follow_income` 的 `compiler_payload.exit_rules.mode` == `"dynamic"` ⬅ FX-06
- [ ] **FX-V2** `breakout_follow_income` 的 `exit_rules.max_holding_days` == 10 ⬅ FX-06
- [ ] **FX-V3** `hf_cancel_avoid` 的 `risk_control.max_concurrent_positions` == 0 ⬅ FX-02
- [ ] **FX-V4** 回测 `breakout_follow_income` → 出现 take_profit/stop_loss 类型出场 ⬅ FX-06, FX-09
- [ ] **FX-V5** 系统启动 → 自动种子化 13 个策略 ⬅ FX-08
- [ ] **FX-V6** Avoid 策略通过 replay → 0 笔交易（如 event_type 被支持） ⬅ FX-09

---

## P1：非 daily_kline 回测桥接层（Fix-3 方案 B）

> **目标**: 使 northbound/announcement/dragon_tiger 策略可进行历史回测

### 类型系统扩展

- [ ] **FX-10** 扩展 `HistoricalEventType` 联合类型
  - 新增: `"northbound_flow"`, `"announcement_event"`, `"dragon_tiger"`
  - 文件: `app/schemas/historical_eval.py` L13

- [ ] **FX-11** 扩展 `HistoricalEventSubtype` 联合类型 ⬅ FX-10
  - 新增: `"northbound_surge"`, `"northbound_reversal"`, `"announcement_positive"`, `"index_rebalance"`, `"institution_net_buy"`
  - 文件: `app/schemas/historical_eval.py` L14-20

### 桥接层实现

- [ ] **FX-12** 创建 `event_backtest_bridge.py` ⬅ FX-10, FX-11
  - **[NEW FILE]**: `app/services/event_backtest_bridge.py`
  - 核心函数: `convert_detected_event_to_candidate(DetectedEvent, bars_map) → HistoricalEventCandidate`
  - 辅助函数: `_infer_subtype()`, `_extract_top_features()`, `_next_trading_date()`

### 策略适配器扩展

- [ ] **FX-13** 扩展 `build_strategy_plan()` 支持新事件子类型 ⬅ FX-11
  - 补充 `_STRATEGY_TEMPLATE_BY_EVENT_SUBTYPE` 和 `_STRATEGY_NAME_BY_EVENT_SUBTYPE` 映射
  - 为每个新 subtype 生成对应的 rationale 文本
  - 文件: `app/services/historical_strategy_adapter.py`

### 回测服务路由

- [ ] **FX-14** 重构 `StrategyBacktestService.run()` 事件类型路由 ⬅ FX-12, FX-13
  - 移除 `event_type_code != "daily_kline"` 硬编码拒绝
  - 新增 `_BACKTESTABLE_EVENT_TYPES` 和 `_NON_BACKTESTABLE_TYPES` 常量
  - 分支路由: daily_kline → 现有 detect_events，others → `_detect_event_source_candidates()`
  - 新增辅助函数 `_detect_event_source_candidates()`
  - 文件: `app/services/strategy_backtest_service.py`

### 事件源适配器

- [ ] **FX-15** 在 `event_source_adapters.py` 新增 `get_event_source_by_type()` 查找函数 ⬅ FX-14
  - 根据 event_type_code 返回对应的 EventSource 实例
  - 注册: `northbound_flow`, `announcement_event`, `dragon_tiger`
  - 文件: `app/services/event_source_adapters.py`

### 策略蓝图补充

- [ ] **FX-16** 为 4 个非 daily_kline 策略补充 `event_binding` ⬅ FX-01
  - `northbound_track_income`: `{"event_type": "northbound_flow", "event_subtype": "northbound_surge"}`
  - `announcement_event_income`: `{"event_type": "announcement_event", "event_subtype": "announcement_positive"}`
  - `dragon_tiger_track_income`: `{"event_type": "dragon_tiger", "event_subtype": "institution_net_buy"}`
  - `index_rebalance_income`: `{"event_type": "announcement_event", "event_subtype": "index_rebalance"}`
  - 文件: `app/services/strategy_seed_service.py`

### P1 验证

- [ ] **FX-V7** 回测 `northbound_track_income` → 正常返回结果（200 + trades） ⬅ FX-14
- [ ] **FX-V8** 回测盘口微观策略 → 400 + 明确错误提示 ⬅ FX-14

---

## P2：数据质量与对齐修复

- [ ] **FX-17** 公告 API 逐日查询增加 `time.sleep(0.3)` rate limit
  - 文件: `app/services/akshare_market_data_provider.py` L442-481

- [ ] **FX-18** 确认 entry_conditions 字段语义一致性
  - `breakout_pct >= 0.03`（比率）与检测器 `feature_context.breakout_pct`（比率）对齐 ✅
  - 更新 task.md S7-B5 描述为 `breakout_pct >= 0.03`

---

## P3：文档和代码质量

- [ ] **FX-19** 更新 `event_source_adapters.py` 文件头 docstring — 移除 "Stub"
- [ ] **FX-20** 全部文档中 "12 个策略" → "13 个策略"
- [ ] **FX-21** `operational_guide.md` 补全 MyQuant 桥接 + 回测参数调优章节

---

## 任务统计

| 优先级 | 后端 | 验证 | 文档 | 总计 |
|--------|------|------|------|------|
| P0-A（参数覆盖）| 8 | 0 | 0 | **8** |
| P0-B（Avoid阻断）| 1 | 6 | 0 | **7** |
| P1（桥接层）| 7 | 2 | 0 | **9** |
| P2（数据质量）| 2 | 0 | 0 | **2** |
| P3（文档）| 0 | 0 | 3 | **3** |
| **总计** | **18** | **8** | **3** | **29** |

---

## 依赖关系图

```
FX-01（重构 payload builder）
  ├── FX-02（hf_cancel_avoid） ── FX-09（replay 阻断）
  ├── FX-03（book_flicker_avoid）
  ├── FX-04（ofi_rebound）
  ├── FX-05（vpin_momentum）
  ├── FX-06（breakout_follow）
  ├── FX-07（reversal_rebound）
  ├── FX-08（Sprint 10 x7）
  └── FX-16（event_binding x4）

FX-10（扩展 EventType） ── FX-11（扩展 Subtype）
  ├── FX-12（桥接层新文件）
  └── FX-13（strategy adapter）
       └── FX-14（backtest 路由）
            └── FX-15（adapter 查找）

FX-17, FX-18（独立）
FX-19 ~ FX-21（独立文档）
```

**关键路径 A**: FX-01 → FX-02~08 → FX-09 → FX-V1~V6  
**关键路径 B**: FX-10 → FX-11 → FX-12 → FX-13 → FX-14 → FX-15 → FX-V7~V8
