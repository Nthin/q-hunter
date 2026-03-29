# 后续实施计划 v3 — Sprint 1-6 完成后的系统对齐分析

> **版本**: v3.0  
> **分析基准**: [2026-03-27 计划](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/docs/superpowers/plans/2026-03-27-implementation_plan.md) + [2026-03-28 计划](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/docs/superpowers/plans/2026-03-28-implementation_plan.md)  
> **分析日期**: 2026-03-28  
> **状态**: 仅分析 & 输出，不实施编码

---

## 一、系统故事线回顾

> 系统内置多个策略（也可以手动创建新的）（既可以来自交易数据，也可以来自新闻事件等），用于识别量化操作事件，识别后通过策略对应的操作，进行模拟交易（可手动、可自动），并可以评估每个策略的收益情况。同时也可以基于历史交易数据对策略进行模拟评估，当然基于历史数据的评估，输入的信息相对会少一些，因为新闻是实时的，历史新闻不太好找。找出真实实现和预期的偏差，进行优化。

### 故事线关键能力拆解

| # | 能力 | 当前状态 | 缺口说明 |
|---|------|---------|---------|
| 1 | 系统内置多个策略 | ✅ 已有 6 个种子策略 (#1-#6) | 🟡 策略 #7-#12 未种子化（依赖事件源接入） |
| 2 | 手动创建新策略 | ✅ CRUD API + 前端对话框已实现 | ✅ 完整 |
| 3 | 来自交易数据的策略 | ✅ 盘口微观 + 日K | ✅ 完整 |
| 4 | 来自新闻事件的策略 | 🔵 接口预留（Stub） | 🔴 AnnouncementEventSource 仍为 Stub |
| 5 | 识别量化操作事件 | ✅ 历史事件检测器 | 🟡 仅支持盘口微观事件类型 |
| 6 | 模拟交易（手动/自动） | ✅ 三模式已实现 | 🟡 MyQuant 轮询为配置级 Stub |
| 7 | 策略收益评估 | ✅ 收益评估面板 + 对比 | ✅ 完整 |
| 8 | 历史数据回测策略 | ✅ 公式引擎 + AkShare | 🟡 见偏差 A 残留 |
| 9 | 偏差分析 | ✅ 散点图 + 归因 | 🟡 归因维度可扩展 |
| 10 | 策略优化建议 | ✅ 健康评分 + 建议 | ✅ 完整 |

---

## 二、已完成工作确认（Sprint 1-6）

> [!NOTE]
> 2026-03-28 计划中的 Sprint 1-6 所有任务项均已标记 `[x]`，并已在代码中验证实现。

### Sprint 1 ✅ 策略管理 CRUD 补全
- `PUT /api/strategy/specs/{key}` + `DELETE` API 已实现
- 策略详情 Drawer 组件已实现
- 编辑/删除操作按钮已实现

### Sprint 2 ✅ 内置策略种子重构
- 6 个独立策略蓝图替代笛卡尔积
- `core_factor` 字段已添加到 `StrategySpec`
- 种子迁移逻辑：旧种子标记 `enabled=False`

### Sprint 3 ✅ AkShare 接入 & 数据源切换
- `akshare_market_data_provider.py` 已实现
- `market_data_router.py` 已实现
- `config.py` 新增 `market_data_source` / `akshare_cache_to_local`

### Sprint 4 ✅ 公式引擎 & 回测重构
- `FormulaEngine` 完整实现（entry/exit/position_sizing/risk_control）
- `_replay_with_formula_engine()` 动态出场逻辑
- `version_id` 字段已添加到 `BacktestRun`

### Sprint 5 ✅ 模拟交易增强
- `PositionSummaryService` 已实现
- `myquant_status_poller.py` 已实现
- 持仓面板 + 来源标记已实现

### Sprint 6 ✅ 前端品质 & 收尾
- 折叠/面包屑/Badge 统一
- 事件源管理面板
- 偏差归因新增滑点/换手率维度

---

## 三、现存偏差与缺口分析

### 偏差 G：`compiler_payload` 缺少 `formula_version: "v2"` 标记 — 🔴 严重

**现状**: 6 个种子策略的 `compiler_payload` 使用的是旧格式（含 `action_map`, `entry_delay_minutes`, `planned_holding_minutes` 等），**没有** `formula_version: "v2"` / `entry_rules` / `exit_rules` / `position_sizing` / `risk_control` 结构。

**影响**: `FormulaEngine.__init__()` 会检测 `formula_version != "v2"` → 进入 `legacy_mode = True` → 回退固定 5 日逻辑。Sprint 4 实现的完整公式引擎实际上**对所有 6 个内置策略无效**。

**代码证据**:
```python
# strategy_seed_service.py 的 hf_cancel_avoid 蓝图
compiler_payload={
    "action_map": {"BLOCK": "block_order"},      # 旧格式
    "entry_delay_minutes": 0,                      # 旧格式
    "planned_holding_minutes": 30,                 # 旧格式
    "base_edge_bps": 0.0,                         # 旧格式
    # 缺少: formula_version, entry_rules, exit_rules, position_sizing, risk_control
}
```

**需要**: 将 6 个种子的 `compiler_payload` 升级为 v2 公式 schema，保留旧字段做向后兼容。

---

### 偏差 H：事件源 Stub 未真实接入 — 🟡 中等

**现状**: `event_source_adapters.py` 中的 4 个事件源仍为 Stub 实现：
- `NorthboundFlowSource` — `detect_events()` 直接返回 `[]`
- `AnnouncementEventSource` — `detect_events()` 直接返回 `[]`
- `DragonTigerSource` — `detect_events()` 直接返回 `[]`
- `SocialSentimentSource` — `detect_events()` 直接返回 `[]`

**影响**: 策略 #7-#12（依赖北向/公告/龙虎榜事件源）无法工作。

**AkShare 覆盖度**: AkShare 实际提供了北向资金、龙虎榜、公告数据的 API：
- `ak.stock_hk_flow_south_north_daily()` — 北向资金日度流向
- `ak.stock_lhb_detail_em()` — 龙虎榜明细
- `ak.stock_notice_report()` — 公告信息

---

### 偏差 I：策略 #7-#12 未种子化 — 🟡 中等（依赖偏差 H）

**现状**: 2026-03-27 计划中定义的 12 个策略，当前只实现了 #1-#6。

**待添加**:
| # | 策略 | 事件源依赖 | 核心因子 |
|---|------|-----------|---------|
| 7 | 风控踩踏超跌错杀 | 日K + 新闻 | RSI + NLP |
| 8 | 指数增强被动调仓潜伏 | 公告 | PE/ROE/PB |
| 9 | 统计套利迟钝 | 日K | Z-score |
| 10 | 北向资金实时追踪 | 北向数据 | NorthFlow |
| 11 | 公告事件驱动 | 公告/新闻 | SentScore |
| 12 | 龙虎榜机构席位追踪 | 龙虎榜 | InstitScore |

> [!IMPORTANT]
> 策略 #9 仅依赖日K数据（已接入 AkShare），可优先实现。#7 的日K部分也可先行，NLP 部分预留。

---

### 偏差 J：历史事件检测器缺少日K事件类型 — 🟡 中等

**现状**: `historical_event_detector.py` 仅支持盘口微观事件类型（`book_flicker`, `imbalance_spike`, `trade_intensity_spike`）。

**影响**: `breakout_follow_income` 和 `reversal_rebound_income` 策略绑定的 `daily_kline` 事件类型在历史回测中可能无法正确检测事件候选。

---

### 偏差 K：实时数据推送基础设施缺失 — 🟢 轻微（后续迭代）

**现状**: AkShare 不支持实时数据订阅。当前系统仅支持：
- 定时轮询（`realtime_loop_service.py`）
- 桥接实时行情（`realtime_market_data_service.py`）

**系统故事线需求**: "来自新闻事件等"的实时策略触发需要 WebSocket 或 Push 机制。

---

### 偏差 L：前端暗黑模式未实现 — 🟢 轻微

**现状**: CSS 变量已预留 `color-scheme`，但暗色主题 token 未定义。

---

## 四、后续实施阶段规划

```mermaid
graph LR
    S7[Sprint 7<br/>种子 v2 Schema<br/>升级] --> S8[Sprint 8<br/>日K事件检测器]
    S8 --> S9[Sprint 9<br/>AkShare事件源<br/>真实接入]
    S9 --> S10[Sprint 10<br/>策略 #7-#12<br/>种子添加]
    S8 --> S11[Sprint 11<br/>回测质量<br/>硬化]
    S10 --> S12[Sprint 12<br/>端到端<br/>集成验证]
```

---

### Sprint 7：种子策略 `compiler_payload` v2 Schema 升级

**目标**: 将 6 个内置策略的 `compiler_payload` 升级为 v2 公式 schema，使公式引擎能真正生效

> [!WARNING]
> 这是最高优先级修复。当前公式引擎对所有内置策略处于 legacy fallback 状态，Sprint 4 的核心价值未被兑现。

#### 后端

##### [MODIFY] [strategy_seed_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_seed_service.py)

重构每个蓝图的 `compiler_payload`，在保留旧字段的同时添加 v2 结构：

**示例 — `hf_cancel_avoid`（Avoid 类）**:
```json
{
  "formula_version": "v2",
  "action_map": {"BLOCK": "block_order"},
  "entry_delay_minutes": 0,
  "planned_holding_minutes": 30,
  "base_edge_bps": 0.0,
  "max_target_position_pct": 0.0,
  "factors": ["CancelRate", "OrderFlowToxicity"],
  "thresholds": {"cancel_rate_pct": 0.6, "toxicity_z": 2.0},
  "entry_rules": {
    "conditions": [
      {"field": "cancel_rate_pct", "op": ">=", "value": 0.6},
      {"field": "toxicity_z", "op": ">=", "value": 2.0}
    ],
    "logic": "AND"
  },
  "exit_rules": {
    "mode": "fixed",
    "max_holding_days": 1,
    "take_profit_pct": 0,
    "stop_loss_pct": 0
  },
  "position_sizing": {
    "mode": "fixed_pct",
    "target_pct": 0.0,
    "max_pct": 0.0
  },
  "risk_control": {
    "max_daily_trades": 10,
    "max_concurrent_positions": 0,
    "cooldown_bars": 5
  }
}
```

**示例 — `breakout_follow_income`（Income 类）**:
```json
{
  "formula_version": "v2",
  "action_map": {"ALLOW": "submit_order"},
  "entry_delay_minutes": 0,
  "planned_holding_minutes": 240,
  "base_edge_bps": 15.0,
  "max_target_position_pct": 0.2,
  "factors": ["BreakoutPct", "VolumeRatio"],
  "thresholds": {"breakout_pct": 0.03, "volume_ratio": 1.5},
  "entry_rules": {
    "conditions": [
      {"field": "change_pct", "op": ">=", "value": 3.0},
      {"field": "volume_ratio", "op": ">=", "value": 1.5}
    ],
    "logic": "AND"
  },
  "exit_rules": {
    "mode": "dynamic",
    "max_holding_days": 10,
    "trailing_stop_pct": 0.05,
    "take_profit_pct": 0.08,
    "stop_loss_pct": 0.03
  },
  "position_sizing": {
    "mode": "fixed_pct",
    "target_pct": 0.1,
    "max_pct": 0.15
  },
  "risk_control": {
    "max_daily_trades": 5,
    "max_concurrent_positions": 3,
    "cooldown_bars": 2
  }
}
```

需要为全部 6 个策略设计合理的 v2 参数。

##### [MODIFY] [strategy_seed_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_seed_service.py) — 种子版本升级

- `_upsert_version()` 中的 `version_code` 从 `"builtin-v1"` 升级为 `"builtin-v2"`
- 保留旧 v1 版本记录，新建 v2 版本并设为 `is_active=True`
- 旧 v1 版本标记 `is_active=False`

#### 验证

- 系统启动后，6 个策略的活跃版本 `compiler_payload` 包含 `formula_version: "v2"`
- `FormulaEngine` 不再进入 `legacy_mode`
- 回测 `breakout_follow_income` → 入场仅在 `change_pct >= 3.0 AND volume_ratio >= 1.5` 时触发
- 回测 `hf_cancel_avoid` → Avoid 类策略正确阻断（`position_sizing.max_pct = 0`）

---

### Sprint 8：日K事件检测器

**目标**: 为 `daily_kline` 事件类型实现历史事件候选检测逻辑

#### 后端

##### [MODIFY] [historical_event_detector.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/historical_event_detector.py)

新增 `daily_kline` 事件类型的检测逻辑：
- **突破检测**: `change_pct >= 阈值` AND `volume_ratio >= 阈值`
- **反转检测**: `change_pct <= -阈值` AND 单日跌幅后次日出现阳线
- 生成 `HistoricalEventCandidate` 时正确填充 `signal_context`（含 `entry_date`, `planned_exit_date` 等）

##### [MODIFY] [historical_market_data_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/historical_market_data_service.py)

- 确保 `load_bars_by_symbol_for_scope()` 对 `daily_kline` 事件类型正确路由数据
- 计算派生字段 `volume_ratio`（当日成交量 / 过去 N 日均量）

#### 验证

- 回测 `breakout_follow_income` → 正确生成 `daily_kline` 类型候选事件
- 回测 `reversal_rebound_income` → 正确生成反转类型候选事件
- 候选事件的 `signal_context` 含有效的 `entry_date` / `planned_exit_date`

---

### Sprint 9：AkShare 事件源真实接入

**目标**: 将 3 个 AkShare 可覆盖的事件源从 Stub 升级为真实实现

#### 后端

##### [MODIFY] [event_source_adapters.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/event_source_adapters.py) — NorthboundFlowSource

- `get_historical_data()` → 调用 `ak.stock_hsgt_north_net_flow_in_em()` 或 `ak.stock_hsgt_hist_em()`
- `detect_events()` → 基于净流入异动阈值生成事件（如 `abs(net_flow_change_pct) > 2σ`）

##### [MODIFY] [event_source_adapters.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/event_source_adapters.py) — DragonTigerSource

- `get_historical_data()` → 调用 `ak.stock_lhb_detail_em()`
- `detect_events()` → 基于机构买入净额阈值生成事件

##### [MODIFY] [event_source_adapters.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/event_source_adapters.py) — AnnouncementEventSource

- `get_historical_data()` → 调用 `ak.stock_notice_report(symbol="全部")` 获取公告列表
- `detect_events()` → 基于公告类型（业绩预告/增减持/重大合同等）生成事件
- 情感分析暂用关键词匹配（正面/负面/中性），不依赖外部 NLP 服务

#### 验证

- 北向资金事件源 `test-connection` 返回 ok
- 龙虎榜事件源返回真实历史数据
- 公告事件源返回按类型分类的公告列表

---

### Sprint 10：策略 #7-#12 种子添加

**目标**: 将剩余 6 个策略种子化，每个策略使用 v2 公式 schema

> [!IMPORTANT]
> 依赖 Sprint 9 的事件源真实接入。策略 #9（统计套利迟钝，仅依赖日K）可在 Sprint 8 后提前实现。

#### 后端

##### [MODIFY] [strategy_seed_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_seed_service.py)

在 `_build_builtin_blueprints()` 中追加 6 个蓝图：

| # | code | name | event_type_code | core_factor | 特殊依赖 |
|---|------|------|-----------------|-------------|---------|
| 7 | `panic_oversold_income` | 风控踩踏超跌错杀策略 | `daily_kline` | RSI, NLP | 日K（NLP 部分预留） |
| 8 | `index_rebalance_income` | 指数增强被动调仓策略 | `announcement_event` | PE, ROE, PB | 公告事件源 |
| 9 | `stat_arb_lag_income` | 统计套利迟钝策略 | `daily_kline` | Z-score | 仅日K |
| 10 | `northbound_track_income` | 北向资金实时追踪策略 | `northbound_flow` | NorthFlow | 北向事件源 |
| 11 | `announcement_event_income` | 公告事件驱动策略 | `announcement_event` | SentScore | 公告事件源 |
| 12 | `dragon_tiger_track_income` | 龙虎榜机构席位追踪策略 | `dragon_tiger` | InstitScore | 龙虎榜事件源 |

每个蓝图的 `compiler_payload` 必须包含完整的 v2 公式 schema。

##### [MODIFY] `_NEW_BUILTIN_CODES` 集合

将新的 6 个 code 添加到 `_NEW_BUILTIN_CODES` 集合中。

#### 前端

- 策略列表自动展示新增的 6 个策略
- 确认新策略的 `core_factor` pill badge 正确渲染

#### 验证

- 系统启动后自动种子化 12 个策略
- 每个新策略的 `core_factor`, `compiler_payload` 字段非空
- `formula_version` 均为 `"v2"`

---

### Sprint 11：回测质量硬化

**目标**: 提升回测引擎的数据质量和结果可信度

#### 后端

##### [MODIFY] [strategy_formula_engine.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_formula_engine.py)

1. `evaluate_entry()` 增加 `risk_control` 校验：
   - 当日已有 `N >= max_daily_trades` 笔交易 → 不入场
   - 当前持仓 `>= max_concurrent_positions` → 不入场
   - 上次交易距今 `< cooldown_bars` → 不入场

2. 增加多策略组合回测支持：
   - `FormulaEngine` 接受 `portfolio_context` 参数
   - 跨策略共享 `available_capital` 和持仓计数

##### [MODIFY] [strategy_backtest_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_backtest_service.py)

1. 增加交易滑点模拟：
   - `entry_price = open * (1 + slippage_bps / 10000)`
   - slippage 可配置，默认 2bp

2. 增加回测对比功能后端支持：
   - `POST /api/backtest/compare` — 接收两个 `backtest_run_id` → 返回并排 KPI 对比

##### [NEW] `app/schemas/backtest.py` — 新增 Schema

- `BacktestCompareRequest`: `run_id_a: int, run_id_b: int`
- `BacktestCompareResponse`: 包含两组 KPI + 差异值

#### 前端

- 回测结果页增加"对比模式"：选择两次历史回测并排展示

#### 验证

- `risk_control` 约束生效：超过 `max_daily_trades` 后不再入场
- 滑点参数影响实际入场价
- 回测对比 API 正确返回两组结果

---

### Sprint 12：端到端集成验证 & 操作就绪

**目标**: 全系统端到端验证 + 操作文档补全

#### 验证矩阵

| 链路 | 测试场景 | 预期结果 |
|------|---------|---------|
| 策略管理 | 创建→编辑→回测→删除用户自建策略 | 全链路成功 |
| 内置策略 | 12 个策略自动种子化 | 全部 `enabled + core_factor + v2 payload` |
| 回测（v2 公式） | `breakout_follow_income` 回测 30 天 | 入场/出场符合公式规则 |
| 回测（legacy） | 旧 payload（无 `formula_version`）回测 | 固定 5 日逻辑，与修改前一致 |
| AkShare 数据 | `MARKET_DATA_SOURCE=akshare` + 回测 | 拉取真实数据并返回结果 |
| AkShare 缓存 | `AKSHARE_CACHE_TO_LOCAL=true` + 回测 | 数据写入 `daily_kline` 表 |
| 偏差分析 | 有交易数据的策略 | 散点图 + 归因 + 滑点 + 换手率 |
| 优化建议 | 低胜率策略 | 健康评分 < 50 + 禁用建议 |
| 模拟交易 | 手动模式触发 | 持仓面板正确更新 |

#### 文档

##### [NEW] `docs/operational_guide.md`

- 部署配置项说明（所有 `.env` 变量）
- AkShare 接入注意事项（限流、数据延迟）
- MyQuant 桥接配置步骤
- 策略创建最佳实践
- 回测参数调优指南

---

## 五、依赖与阻塞分析

```mermaid
graph TD
    S7["Sprint 7: 种子v2升级"] --> S8["Sprint 8: 日K事件检测"]
    S8 --> S9["Sprint 9: AkShare事件源接入"]
    S9 --> S10["Sprint 10: 策略#7-#12"]
    S7 --> S11["Sprint 11: 回测质量硬化"]
    S10 --> S12["Sprint 12: E2E验证"]
    S11 --> S12

    style S7 fill:#fff3cd,stroke:#ffc107
    style S9 fill:#cfe2ff,stroke:#0d6efd
```

| Sprint | 依赖 | 阻塞风险 |
|--------|------|---------| 
| Sprint 7 | 无 | **最高优先级** — 当前公式引擎形同虚设 |
| Sprint 8 | Sprint 7 | 无 — 独立的事件检测逻辑 |
| Sprint 9 | 无（可与 Sprint 7/8 并行） | **风险**: AkShare API 数据格式变更 |
| Sprint 10 | Sprint 8 + Sprint 9 | 无 — 纯蓝图定义 |
| Sprint 11 | Sprint 7 | 无 — 可与 Sprint 8/9 并行 |
| Sprint 12 | Sprint 7-11 全部完成 | 无 — 收尾 |

---

## 六、后续迭代范围（不在本轮）

以下功能已在故事线中提及但明确排除在本轮之外：

1. **实时数据推送（WebSocket）**: AkShare 不支持实时订阅，需评估东方财富/同花顺 WebSocket 数据源
2. **前端暗黑模式**: CSS 变量已预留，暗色 token 未定义
3. **策略市场/分享**: 用户间策略分享功能
4. **NLP 情感分析服务**: 公告/新闻的深度语义分析，当前仅关键词匹配
5. **移动端响应式**: 当前仅桌面端优化
6. **走步前进回测 (Walk-Forward)**: 分段训练+验证的高级回测模式

---

## 七、关键文件变更矩阵

| 文件 | S7 | S8 | S9 | S10 | S11 | S12 |
|-----|----|----|----|-----|-----|-----|
| `app/services/strategy_seed_service.py` | ✏️ | | | ✏️ | | |
| `app/services/strategy_formula_engine.py` | | | | | ✏️ | |
| `app/services/historical_event_detector.py` | | ✏️ | | | | |
| `app/services/historical_market_data_service.py` | | ✏️ | | | | |
| `app/services/event_source_adapters.py` | | | ✏️ | | | |
| `app/services/strategy_backtest_service.py` | | | | | ✏️ | |
| `app/schemas/backtest.py` | | | | | ✏️ | |
| `app/api/backtest.py` | | | | | ✏️ | |
| `app/static/index.html` | | | | | ✏️ | |
| `app/static/js/` | | | | | ✏️ | |
| `docs/operational_guide.md` | | | | | | 🆕 |

**图例**: ✏️ 修改 | 🆕 新建
