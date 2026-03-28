# Quan Omission Seeker 系统重构实施计划

> 用户已确认方案，以下为最终执行版本。

## 一、核心术语校正

根据 `docs/q_hunter` 中的定义，当前代码中的"策略"本质上是 **量化因子（Factor）驱动的交易策略**。在 q_hunter 体系中，每个可识别的量化操作特征对应一个策略/因子，分为两大类：

| 类别 | 含义 | 示例（来自 q_hunter 文档） |
|------|------|--------------------------|
| **Avoid（规避因子）** | 识别量化机构行为后主动规避，防止被收割 | 高频报撤/盘口闪烁、高拥挤风格VPIN预警 |
| **Income（获利因子）** | 识别量化机构行为后反向博弈获利 | 尾盘算法执行延续、冲击扫盘后回补、动量因子拥挤跟随、隐性吸筹/派发、风控踩踏超跌错杀、指数增强被动调仓、统计套利迟钝、北向资金追踪、公告事件驱动、龙虎榜机构席位追踪 |

> [!IMPORTANT]
> 在系统 UI 和文案中，统一使用 **"策略"** 而非 "因子"，但在涉及专业计算公式的说明区域同时标注对应的因子名称（如 OFI、VPIN、BSR 等），确保专业性与可读性兼顾。

---

## 二、事件源（Signal Source）体系重定义

当前实现仅支持 CSV tick 数据导入的 3 种盘口事件。根据 q_hunter 文档，事件来源应该是**开放式、多源异构**的，不限于交易数据和新闻。

### 事件源分类

| 事件源类型 | 数据渠道 | 当前状态 | 目标 |
|-----------|---------|---------|------|
| **盘口微观结构** | Level-2 逐笔/订单簿数据 | ✅ 有（CSV tick） | 保留，增加实时接入预留 |
| **日K/分K行情** | baostock / akshare SDK | ❌ 无 | ✅ 新增（实时查询，不存储） |
| **北向资金流向** | 上交所/深交所沪深港通数据 | ❌ 无 | 🔵 接口预留 |
| **公告/新闻事件** | 巨潮资讯、东方财富公告API | ❌ 无 | 🔵 接口预留 |
| **龙虎榜数据** | 东方财富Choice/同花顺 | ❌ 无 | 🔵 接口预留 |
| **社交情绪** | 雪球、东财股吧 NLP | ❌ 无 | 🔵 接口预留 |

### 事件源接入标准（新定义）

每个事件源必须实现以下接口契约：

```python
class EventSource(Protocol):
    """事件源接入标准"""
    source_type: str          # 如 "tick_data", "daily_kline", "news", "northbound_flow"
    source_name: str          # 人可读名称
    
    def detect_events(self, params: DetectionParams) -> list[DetectedEvent]: ...
    def get_historical_data(self, symbol: str, start: date, end: date) -> pd.DataFrame: ...
    def supports_realtime(self) -> bool: ...
```

---

## 三、模拟交易链路校正

> [!NOTE]
> gmtrade bridge 是对接 **掘金量化(MyQuant)** 系统来实现模拟交易功能的，不是一个通用的模拟交易引擎。

当前模拟交易闭环：
- 外部模拟盘：通过 gmtrade bridge → MyQuant 掘金量化终端
- 内部纸面交易：`paper_trading_service` 的本地快照

目标模拟交易闭环：
- **手动模式**：策略触发事件后，用户在 UI 确认后手动提交到 MyQuant
- **自动模式**：策略触发事件后，自动提交到 MyQuant（需用户预先启用）
- **纸面模式**：纯本地模拟，不依赖外部系统

---

## 四、历史数据回测重构

> [!IMPORTANT]
> 历史交易数据来源于 baostock / akshare 等 SDK，**不做本地存储**，策略需要做历史数据评估时实时查询。

当前 `historical_replay_service` 的固定 5 日持仓机械回放需要重构为 **策略维度**：
- 输入：选定一个策略 + 一段历史时间范围
- 过程：用该策略的参数和公式在历史数据上模拟决策和交易
- 输出：策略在该时段的收益率、胜率、最大回撤等

---

## 五、实施阶段规划

### 第一期：视觉升级 + 策略管理（优先交付）

---

#### Phase 1A：前端视觉全面对齐 Stitch「Formal Redesign」

> 不只是改颜色——需要有层次感、折叠、卡片、跳转等用户友好元素。

##### 1. 设计系统迁移

| Token | 当前值 | 目标值（Stitch Formal Redesign） |
|-------|--------|-------------------------------|
| Primary | `#0f766e` (Teal) | `#785600` → `#986d00` (Dark Gold 渐变) |
| On Primary | `#ffffff` | `#ffffff` |
| Primary Container | `#d9f3ef` | `#ffdea6` |
| Secondary | `#4b5563` | `#5e5e5e` |
| Surface | `#f8fafc` | `#f9f9f6` (Warm Cream) |
| Surface Container | `#ffffff` | `#f4f4f1` |
| Surface Container Low | - | `#f4f4f1` |
| Surface Container Lowest | - | `#ffffff` |
| Outline | `#cbd5e1` | `#d3c4af` (但用 15% opacity Ghost Border) |
| Tertiary | `#7c3aed` | `#085ea2` |
| Error | `#dc2626` | `#ba1a1a` |

##### 2. 字体迁移

- 标题/Display：IBM Plex Sans → **Manrope**（几何感 + 建筑感）
- 正文/Label：→ **Work Sans**（金融数据最优可读性）
- 数据/等宽：保留 **JetBrains Mono**

##### 3. 组件品质提升（不只是改色）

| 组件 | 当前 | 目标 |
|------|------|------|
| **主按钮** | 纯色 `background: #0f766e` | 金色渐变 `linear-gradient(135deg, #785600, #986d00)` |
| **卡片边框** | `1px solid #cbd5e1` | 移除实线边框，用背景色分层 + Ghost Border（`#d3c4af` at 15% opacity） |
| **阴影** | `0 1px 2px rgba(...)` | 环境阴影 `0 8px 40px rgba(26,28,27,0.06)` |
| **浮层** | 普通背景 | Glassmorphism: `background: rgba(255,255,255,0.85); backdrop-filter: blur(20px)` |
| **输入框 focus** | `box-shadow: 0 0 0 2px` | 2px 内发光 `primary_fixed_dim` |

##### 4. 页面层次感重建（核心改进）

- **折叠区域**：高级设置、详细参数等使用 `<details>` 折叠
- **卡片分层**：L1（Section Container）→ L2（Card）→ L3（Sub Item），通过背景色层次区分
- **标签页/Tab**：同一页面内的内容分组使用 Tab 切换，减少滚动
- **抽屉改进**：详情信息使用侧边抽屉而非全部平铺
- **对话框**：关键操作（创建策略、确认交易）使用模态对话框
- **面包屑/返回**：次级页面有清晰的返回路径
- **状态 Badge 改进**：使用 container 色盘做柔和背景，不用刺眼纯色
- **信息密度控制**：首屏只展示摘要 KPI，详情需要点击展开/跳转

##### 5. 布局节奏

- Section 间距：24px → **32-48px**
- Card 内间距：12-16px → **16-20px**  
- 大标题前后：增加 **48-64px** 呼吸空间
- 使用 Stitch 设计系统的 `spacingScale: 1` 比例

---

#### Phase 1B：策略管理完整版（新增页面 + 后端暴露）

##### 1. 导航重构

```
总览首页 | 策略管理 | 历史回溯评估 | 编排详情 | 设置与接入
```

"策略管理"成为一级导航第二位，直接体现"策略为系统核心"。

##### 2. 策略管理页面结构

```
策略管理（一级页面）
├── 策略列表视图
│   ├── 内置策略卡片（Avoid 类 / Income 类分组）
│   ├── 用户自建策略卡片
│   └── 「+ 创建新策略」按钮
├── 策略详情（点击卡片后展开或跳转）
│   ├── 基本信息：名称、类型(Avoid/Income)、适用事件类型、描述
│   ├── 参数配置：仓位比例、延迟、持有周期、触发公式/阈值
│   ├── 数据需求：依赖的数据源、因子
│   ├── 版本历史：时间线展示
│   └── 表现摘要：胜率、总收益、回撤（如有历史评估数据）
└── 策略创建/编辑对话框
    ├── Step 1：选择策略类型 (Avoid/Income)
    ├── Step 2：配置触发条件和事件类型绑定
    ├── Step 3：设置执行参数
    └── Step 4：确认 & 发布
```

##### 3. 后端暴露

将已有的 `strategy_registry_service` / `strategy_compiler_service` 暴露为完整的 CRUD API：

| 端点 | 用途 |
|------|------|
| `GET /api/strategies` | 策略列表（含内置 + 用户自建） |
| `GET /api/strategies/{id}` | 策略详情 |
| `POST /api/strategies` | 创建策略 |
| `PUT /api/strategies/{id}` | 更新策略 |
| `DELETE /api/strategies/{id}` | 删除策略（内置不可删） |
| `POST /api/strategies/{id}/publish` | 发布新版本 |
| `GET /api/strategies/{id}/versions` | 版本历史 |
| `GET /api/strategies/{id}/performance` | 策略表现摘要 |

##### 4. 内置策略种子（基于 q_hunter 文档）

预置 12 个策略，对应 q_hunter 文档中的 12 类识别特征：

| # | 策略名称 | 类型 | 事件源 | 核心因子 |
|---|---------|------|--------|---------|
| 1 | 高频报撤/盘口闪烁规避 | Avoid | 盘口微观 | CancelRate |
| 2 | 高拥挤风格VPIN预警 | Avoid | 盘口微观 | VPIN |
| 3 | 冲击扫盘后回补 | Income | 盘口微观 | OFI |
| 4 | 尾盘算法执行延续博弈 | Income | 日内行情 | TailRatio + VWAP |
| 5 | 动量因子拥挤跟随 | Income | 日K | FactorCrowding |
| 6 | 隐性吸筹/派发追踪 | Income | Level-2 | BSR |
| 7 | 风控踩踏超跌错杀 | Income | 日K + 新闻 | RSI + NLP |
| 8 | 指数增强被动调仓潜伏 | Income | 公告 | PE/ROE/PB 多因子 |
| 9 | 统计套利迟钝 | Income | 日K | Z-score |
| 10 | 北向资金实时追踪 | Income | 北向数据 | NorthFlow |
| 11 | 公告事件驱动 | Income | 公告/新闻 | SentScore |
| 12 | 龙虎榜机构席位追踪 | Income | 龙虎榜 | InstitScore |

---

### 第二期：模拟交易闭环 + 策略收益评估

#### Phase 2A：模拟交易控制台

- **模式切换**：手动 / 自动 / 纸面（三种模式）
- **策略关联**：每次模拟交易关联到触发策略
- **交易面板**：实时显示持仓、未平仓、已成交、P&L
- **MyQuant 集成增强**：自动提交 + 状态回调

#### Phase 2B：策略收益评估面板

- 按策略汇总：总收益、胜率、最大回撤、夏普比率
- 策略对比：雷达图 / 柱状图对比多策略表现
- 从策略下钻到事件明细

#### Phase 2C：历史回溯重构（策略维度）

- 选择策略 → 设定时间范围 → 从 baostock/akshare 实时拉取历史数据 → 模拟策略决策 → 输出评估报告
- 不做本地数据存储，实时查询

---

### 第三期：偏差分析和优化闭环

#### Phase 3A：预期 vs 实际偏差面板

- 每个策略的预期边际 vs 实际收益散点图
- 偏差归因分析

#### Phase 3B：策略优化建议

- 基于历史表现的参数调优建议
- 低表现策略的报废/禁用提示

#### Phase 3C：多源事件扩展

- 逐步接入已预留接口的事件源
