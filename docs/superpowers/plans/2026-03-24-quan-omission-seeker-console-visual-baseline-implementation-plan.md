# Quan Omission Seeker 控制台视觉基线 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将现有 `app/static/index.html + app/static/app.js + app/static/styles.css` 的双页旧工作台，收束为与已批准视觉基线一致的三页控制台：`总览首页 / 编排详情 / 设置与接入`，并接入 `人工审核 / 执行监控` 两个次级入口。

**Architecture:** 保持现有静态前端架构，不引入新前端框架，不重写构建链。核心做法是：以 `index.html` 重构页面骨架与入口容器，以 `styles.css` 从旧暖色 token 迁移到已批准的 M3 token 与卡片分层体系，以 `app.js` 把旧 `workbench/settings` 双页切换与事件研究链路拆成“页面路由 + 页面级数据加载 + 对象级详情联动”的组织方式；若现有后端字段不足，只做最小 API 回补。

**Tech Stack:** 现有静态前端（HTML, CSS, Vanilla JavaScript）、FastAPI 路由层、现有 `/api/dashboard` `/api/orchestration` `/api/execution` `/api/strategy` `/api/simulator` 接口、已批准的 Material Design 3 视觉 token。

---

## 0. 实施约束

- 本计划严格以 `docs/superpowers/specs/2026-03-24-quan-omission-seeker-console-visual-baseline-design.md` 为唯一视觉与信息架构依据。
- 不引入 React/Vue/组件库/构建工具；继续复用 `app/static/index.html`、`app/static/app.js`、`app/static/styles.css`。
- 维持最小范围改动：优先在现有文件内重组结构；仅在确实无法保持清晰边界时，才考虑新增极少量静态辅助文件。
- 当前用户要求 **不生成测试文件、不运行测试、不写额外文档、不主动提交 commit**；因此本计划不安排测试文件任务，也不包含 commit 步骤，验证以 `lsp_diagnostics` / `ty` / `ruff` / `py_compile` / 页面级静态联线检查为主。
- 人工审核在编排详情页中 **仅显示状态与跳转入口**；真正审核动作统一在 **次级审核列表页** 及其单条抽屉中完成。
- 执行监控主承载为 **次级监控页**；编排详情页仅展示当前对象执行摘要与跳转入口，不承载完整订单流主内容。

## 1. 范围说明

这份计划只覆盖**前端视觉基线与静态控制台迁移**，不重新规划后端 Task 1-4 的已完成工作，也不改写既有总计划中的后端任务顺序。计划聚焦以下 3 个主页面与 2 个次级入口：

```text
总览首页
  -> 人工审核（次级审核列表页）
  -> 编排详情（对象级深页面）
  -> 执行监控（次级监控页）
  -> 设置与接入（系统级配置中心）
```

因此，这是一份**独立前端实施计划**，目标是把已批准的视觉基线安全落到现有静态前端上，为后续真正进入前端实现提供稳定执行顺序。

## 1.1 正式视觉基线锁定（执行时不得漂移）

本计划执行时，**只允许以下 3 张 Stitch screen 作为正式实现基线**：

1. `2e58cf7c737147f2b2dae9b72e8abaf4` → `总览首页`
2. `15f6fd853c6b4b7a9962c9857106fd78` → `设置与接入`
3. `10b8cfb67a87432cb3e2196372feafc9` → `编排详情`

`e18293c19d714205b0a362859b890474` 仅可作为内容参考稿，允许借用其工作流、自检区、历史区的组织方式，但**不得**作为正式版式模板继续扩展。其余历史稿与异源稿一律不纳入本计划实现依据。

## 2. 文件结构与职责

### 2.1 核心前端文件（保留并改造）

- `app/static/index.html`
  - 从当前 `主工作台 / 设置与接入` 双页结构，重构为：
    - `总览首页`
    - `编排详情`
    - `设置与接入`
    - `人工审核`（次级审核列表页容器）
    - `执行监控`（次级监控页容器）
  - 负责页面骨架、导航、区块容器、抽屉/对话框占位。

- `app/static/styles.css`
  - 将旧暖色 token 收敛到视觉 spec 中已锚定的 M3 token 与数值约束。
  - 负责卡片层级（L1/L2/L3）、标题层级、状态色、按钮/输入/抽屉/对话框、响应式布局。

- `app/static/app.js`
  - 从当前 `workbench/settings` 双页切换逻辑，重组为：
    - 页面路由状态
    - 页面级数据加载器
    - 列表/详情联动
    - 人工审核列表与单条抽屉
    - 执行监控次级页与对象级摘要入口
  - 保持单文件，但按页面/数据域分段组织，避免继续全局增长。

### 2.2 可能需要最小回补的后端文件

- `app/api/dashboard.py`
  - 若总览首页首屏缺少必要摘要字段，在现有 summary 上做最小补充。

- `app/api/orchestration.py`
  - 若编排详情页或审核列表页缺少前端必需字段，最小补充 list/detail 响应字段。

- `app/api/execution.py`
  - 若执行监控次级页缺少页面所需字段，最小补充 intent/order/control-rule 读模型。

- `app/api/strategy.py`
  - 若编排详情页需要读取策略定义与版本摘要，按现有 spec/detail 路由最小补字段。

- `app/api/simulator.py`
  - 若设置与接入页需要更稳定的桥接/同步状态摘要，做最小补充。

### 2.3 当前前端现状（计划编写时已确认）

- `index.html` 当前仍是：
  - 顶部品牌区 + 双页签导航（`主工作台 / 设置与接入`）
  - `#page-workbench`：KPI、事件池、事件详情、策略评估、模拟盘摘要
  - `#page-settings`：连接配置、同步结果、日志、账户快照、委托历史、系统操作
- `styles.css` 当前仍使用旧暖色 token（如 `--bg #f4f1eb`、`--accent #b8860b`），不符合最新 M3 spec。
- `app.js` 当前 `state.currentPage` 只支持 `workbench/settings`，`showPage()` 只支持双页切换，`refreshAll()` 仍围绕旧事件研究工作台链路。

## 3. 目标数据流与页面职责

```text
总览首页
  -> /api/dashboard/summary
  -> /api/events
  -> /api/orchestration/runs
  -> /api/orchestration/manual-review-tasks

编排详情
  -> /api/orchestration/runs/{run_id}
  -> /api/strategy/specs / {strategy_key}
  -> /api/execution/intents / orders

设置与接入
  -> /api/simulator/state
  -> /api/simulator/connection-logs
  -> /api/simulator/orders
  -> /api/simulator/configure / sync-account / test-connection

人工审核（次级列表页）
  -> /api/orchestration/manual-review-tasks
  -> /api/orchestration/manual-review-tasks/{task_id}
  -> POST /api/orchestration/manual-review-tasks/{task_id}/actions

执行监控（次级监控页）
  -> /api/execution/intents
  -> /api/execution/orders
  -> /api/execution/control-rules
```

## 4. 实施顺序

```text
Task 1 页面骨架与导航收敛
  -> Task 2 M3 视觉 token 与卡片体系迁移
  -> Task 3 app.js 页面状态与路由重组
  -> Task 4 总览首页落地
  -> Task 5 编排详情与人工审核入口落地
  -> Task 6 设置与接入页收敛
  -> Task 7 执行监控次级页与对象级执行摘要
  -> Task 8 最小 API 回补与整体收口
```

---

### Task 1: 页面骨架与导航收敛

**Files:**
- Modify: `app/static/index.html`

- [ ] **Step 1: 重排顶部导航结构**
  - 保留品牌区与系统状态条
  - 将旧双页签重构为稳定主结构：`总览首页 / 编排详情 / 设置与接入`
  - 为 `人工审核 / 执行监控` 增加次级入口容器或上下文跳转入口，不把它们做成重一级导航

- [ ] **Step 2: 在 `index.html` 中建立 3 个主页面容器**
  - 新建总览首页容器
  - 新建编排详情容器
  - 保留并改造设置与接入容器
  - 删除旧 `workbench` 专有命名，避免视觉与语义继续绑定旧研究工作台话术

- [ ] **Step 3: 为 2 个次级入口建立稳定承载容器**
  - 建立人工审核列表页容器
  - 建立执行监控次级页容器
  - 预留单条详情抽屉容器，但不让抽屉承担完整主页面内容

- [ ] **Step 4: 对 3 张正式基线对应页面建立固定区块骨架**
  - 总览首页：顶部状态摘要、KPI、最近运行/事件、风险队列/待审核入口、快捷入口卡
  - 编排详情：基本信息、参数配置、数据范围、工作流、校验、最近变更、审核/执行入口
  - 设置与接入：接入配置、账户/权限、桥接健康、错误/日志摘要、基础参数、高级设置折叠区

- [ ] **Step 5: 明确旧内容的容器去向**
  - 旧主工作台中事件池、右侧策略评估、模拟盘摘要等内容，按新页面职责重新落位
  - 不允许再把旧三栏布局原样塞回新首页

- [ ] **Step 6: 用 `lsp_diagnostics` / `py_compile` 或最小静态检查确认 HTML 结构与脚本挂点一致**

### Task 2: M3 视觉 token 与卡片体系迁移

**Files:**
- Modify: `app/static/styles.css`

- [ ] **Step 1: 替换旧暖色 token 为视觉 spec 中的 M3 token**
  - 使用 spec 中已固定的颜色映射：Primary `#0F766E`、Surface `#F8FAFC`、Outline `#CBD5E1`、Error `#DC2626` 等
  - 删除或降级旧暖色 accent 体系，避免新旧主题并存

- [ ] **Step 2: 建立统一卡片层级样式**
  - L1 页面主卡
  - L2 功能卡
  - L3 信息子卡 / 状态块
  - 圆角、间距、阴影按 spec 数值固定，不自由发挥

- [ ] **Step 3: 统一标题层级与文字样式**
  - 页面标题 28px
  - 区块标题 20px
  - 卡片标题 16px
  - 正文 14px
  - 辅助标签 12px
  - 去掉旧页面中“每张卡都像一个页面标题”的标题竞争感

- [ ] **Step 4: 固化状态色与 badge 体系**
  - 成功、警告、异常、中性状态
  - 审核状态、执行状态、接入健康状态
  - 状态色只落到 badge / 状态点 / 关键数字 / CTA，不大面积铺整卡背景

- [ ] **Step 5: 建立按钮、输入、抽屉、对话框的统一基线**
  - 按钮/输入高度 40px
  - Focus ring 2px
  - 卡片边框 1px solid var(--outline)
  - 抽屉只承载单条详情、补充说明、单次动作确认

- [ ] **Step 6: 明确并实现交互态约束**
  - 为主按钮、次按钮、危险按钮定义 hover / pressed / disabled
  - 为输入框、导航项、卡片入口定义 hover / focus / disabled
  - 不允许交互态继续沿用旧暖色系或自由发挥新颜色

- [ ] **Step 7: 收口响应式规则**
  - 保留桌面优先
  - 确保 3 个主页面与 2 个次级入口在窄屏下仍保持清晰主阅读路径

- [ ] **Step 8: 用 `lsp_diagnostics` / `ruff` 或最小静态检查确认 CSS token 与选择器没有明显断裂**

### Task 3: `app.js` 页面状态与路由重组

**Files:**
- Modify: `app/static/app.js`

- [ ] **Step 1: 重构顶层 `state` 的页面路由模型**
  - 从 `workbench/settings` 收束为 `overview/orchestration/settings`
  - 增加 `manualReview` 与 `executionMonitor` 次级视图状态
  - 保留必要的旧事件选中态，但避免再让“事件研究工作台”概念控制整个页面模型

- [ ] **Step 2: 重构 DOM 引用表**
  - 按页面/次级视图分段整理 `elements`
  - 避免继续向一个巨型扁平对象无限追加节点引用

- [ ] **Step 3: 重写 `showPage()` 与导航事件绑定**
  - 支持 3 个主页面切换
  - 支持进入人工审核列表页、执行监控次级页
  - 保证页面激活态、返回路径和状态保留策略稳定

- [ ] **Step 4: 将旧全局 `refreshAll()` 拆成页面级加载入口**
  - 首页加载器
  - 编排详情加载器
  - 设置与接入加载器
  - 次级审核页 / 执行监控页加载器

- [ ] **Step 5: 保留必要旧链路兼容，但限制旧函数职责**
  - `selectEvent()` 不再承担整个新控制台的数据中心角色
  - 对象级详情逻辑逐步转向编排详情页语义

- [ ] **Step 6: 为次级页与抽屉建立独立开关与返回逻辑**
  - 审核列表页可打开单条审核抽屉
  - 执行监控页可打开单条记录详情抽屉
  - 抽屉不是独立页面，不抢主路由

- [ ] **Step 7: 用 `lsp_diagnostics` / `ty` / `py_compile` 校验 JS 结构重组后的引用与基础语法**

### Task 4: 总览首页落地

**Files:**
- Modify: `app/static/index.html`
- Modify: `app/static/app.js`
- Modify: `app/static/styles.css`
- Modify (if needed): `app/api/dashboard.py`
- Modify (if needed): `app/api/orchestration.py`

- [ ] **Step 1: 将当前旧 KPI strip 收束成首页首屏概览区**
  - 只保留平台状态、关键 KPI、必要摘要
  - 删除旧工作台里过细执行层或对象级内容的首屏常驻表达

- [ ] **Step 2: 落地“最近运行 / 最近事件 / 风险队列 / 待审核入口”四类核心区块**
  - 明确每个区块的最小必备信息
  - 加入空态与异常态

- [ ] **Step 3: 提供从首页进入编排详情 / 设置与接入 / 审核列表 / 执行监控的快捷入口卡**
  - 入口卡只做导航，不承载深内容

- [ ] **Step 4: 显式落地首页主操作（CTA）**
  - 保留或新增首页主 CTA，用于进入对象级深页面或继续当前主流程
  - 明确待审核入口与执行监控入口的按钮/链接位置

- [ ] **Step 5: 明确首页删除 / 下沉项**
  - 细颗粒执行明细表 → 执行监控页
  - 深工作流步骤 → 编排详情页
  - 大段配置表单 → 设置与接入页

- [ ] **Step 6: 若 `/api/dashboard/summary` 当前字段不足以支撑首页首屏固定区块，做最小字段回补**
  - 不另起新风格 API，优先补充现有 summary 响应

- [ ] **Step 7: 用最小页面静态联线检查确认首页主阅读路径成立**

### Task 5: 编排详情与人工审核入口落地

**Files:**
- Modify: `app/static/index.html`
- Modify: `app/static/app.js`
- Modify: `app/static/styles.css`
- Modify (if needed): `app/api/orchestration.py`
- Modify (if needed): `app/api/strategy.py`
- Modify (if needed): `app/api/execution.py`

- [ ] **Step 1: 为编排详情建立固定页面骨架**
  - 基本信息 / 当前状态
  - 参数配置
  - 数据范围
  - 工作流编排
  - 校验与预执行检查
  - 最近变更 / 历史记录

- [ ] **Step 2: 将旧“事件详情主区”的可复用内容重新映射到对象级详情语义**
  - 保留必要信息表达
  - 删除旧编号式研究工作流文案（如 `01/03/04/05` 的旧语义）

- [ ] **Step 3: 落地人工审核入口，但严格遵守用户已拍板的形态**
  - 编排详情页只显示审核状态与“查看审核列表页”入口
  - 不在详情页内直接出现 approve/reject 主操作

- [ ] **Step 4: 显式落地编排详情页主操作（CTA）**
  - `保存`
  - `保存并运行`
  - `查看执行监控页`
  - `查看审核列表页`
  - 主操作与次操作需按 spec 中的页面使命与主阅读路径排序

- [ ] **Step 5: 落地次级审核列表页与单条审核抽屉**
  - 列表页承载批量处理
  - 抽屉承载单条审核详情与动作
  - 与首页、编排详情之间建立清晰返回路径

- [ ] **Step 6: 若 `/api/orchestration/runs/{run_id}` 或审核接口字段不足以支撑页面固定区块与审核摘要，做最小字段回补**

- [ ] **Step 7: 收紧页面密度，避免把编排详情做成长文档页**
  - 长历史、低频步骤、详细执行日志按 spec 下沉或折叠

- [ ] **Step 8: 做最小静态联线检查，确认“首页 → 编排详情 → 审核列表页”用户流成立**

### Task 6: 设置与接入页收敛

**Files:**
- Modify: `app/static/index.html`
- Modify: `app/static/app.js`
- Modify: `app/static/styles.css`
- Modify (if needed): `app/api/simulator.py`

- [ ] **Step 1: 将当前设置页收束为“系统控制页”而非“功能集合页”**
  - 重构数据源接入、账户/权限、桥接健康、错误/日志摘要、基础参数五类主区块

- [ ] **Step 2: 下沉或删除不应由设置页承载的内容**
  - 平台级 KPI（删除）
  - 最近事件池（删除）
  - 编排对象详情（下沉到编排详情）
  - 业务结果类卡片（删除）

- [ ] **Step 3: 收紧“审计细节”的唯一承载形态**
  - 设置页仅展示日志摘要
  - 完整细节统一使用日志详情抽屉
  - 不再建立独立“审计细节折叠区”与抽屉双路径

- [ ] **Step 4: 显式落地设置页主操作（CTA）**
  - `保存设置`
  - `重新校验接入状态`
  - `查看最近错误详情`
  - 保证 CTA 与接入配置、健康状态、日志摘要三类内容的层级关系稳定

- [ ] **Step 5: 为高级设置和低频参数建立折叠区**
  - 保证首屏只出现最常用设置与最关键健康状态

- [ ] **Step 6: 若模拟盘/桥接状态摘要字段不足，最小回补 `app/api/simulator.py` 响应**

- [ ] **Step 7: 做最小静态联线检查，确认“首页 → 设置与接入 → 日志详情抽屉”路径成立**

### Task 7: 执行监控次级页与对象级执行摘要

**Files:**
- Modify: `app/static/index.html`
- Modify: `app/static/app.js`
- Modify: `app/static/styles.css`
- Modify (if needed): `app/api/execution.py`

- [ ] **Step 1: 建立执行监控次级页骨架**
  - 订单流摘要
  - 路由状态
  - 失败原因 / 控制规则摘要
  - 单条记录详情抽屉入口

- [ ] **Step 2: 将首页与编排详情里的执行信息收束为对象级摘要**
  - 首页只看平台执行摘要
  - 编排详情只看当前对象执行结果
  - 细明细统一下沉到执行监控次级页

- [ ] **Step 3: 实现“执行监控页 → 单条详情抽屉”的最小交互闭环**
  - 抽屉只承载单条详情，不承载整页监控内容

- [ ] **Step 4: 若执行接口字段不足，最小回补 `app/api/execution.py`**
  - 只补页面固定区块所需字段，不扩大后端范围

- [ ] **Step 5: 做最小静态联线检查，确认“首页 / 编排详情 → 执行监控页 → 单条详情抽屉”路径成立**

### Task 8: 旧壳收口与整体一致性检查

**Files:**
- Modify: `app/static/index.html`
- Modify: `app/static/app.js`
- Modify: `app/static/styles.css`

- [ ] **Step 1: 清理旧研究工作台遗留命名**
  - `workbench` / `settings` 的旧页面语义替换为新页面命名
  - 删除只服务旧三栏研究工作台的无效标题、编号、说明文本

- [ ] **Step 2: 统一全局术语**
  - 首页 CTA、审核入口、执行入口、设置入口统一用已批准 spec 术语
  - 避免“审核详情 / 审核列表页”或“监控页 / 执行摘要”反复漂移

- [ ] **Step 3: 统一三页与次级入口的视觉基线**
  - 卡片圆角、阴影、标题层级、状态 badge、按钮与输入高度全部与 M3 token 对齐

- [ ] **Step 4: 确认旧内容的最终去向都已唯一化**
  - 删除项已删除
  - 下沉项已迁到唯一目标容器
  - 折叠项只留在被批准的折叠区

- [ ] **Step 5: 对 `index.html`、`app.js`、`styles.css` 与必要 API 回补文件做最终静态检查**
  - 优先 `lsp_diagnostics`
  - 若环境限制，则用 `ty` / `ruff` / `py_compile` 与最小页面静态联线检查兜底

## 5. 计划完成标准

完成本计划后，应满足：

1. 现有静态前端不再是旧 `主工作台 / 设置与接入` 双页壳，而是与视觉 spec 一致的：
   - `总览首页`
   - `编排详情`
   - `设置与接入`
   - `人工审核` 次级列表页
   - `执行监控` 次级监控页
2. 三张正式视觉基线在结构、术语、视觉 token、CTA、空态/异常态上都与已批准 spec 一致。
3. 人工审核与执行监控的主承载容器唯一，不再出现“详情页内直接审核”或“抽屉承载完整监控主内容”的回摆。
4. `styles.css` 已从旧暖色系收束为 M3 token 体系。
5. `app.js` 的页面状态与加载逻辑已按页面/数据域重组，而不是继续围绕旧研究工作台链路全局增长。
6. 仅在确实必要时做最小 API 字段回补，不扩大后端范围。

## 6. 执行建议

这份计划是独立前端计划，建议后续执行时：
- 继续使用 `subagent-driven-development`
- 严格按任务顺序推进，不并行改同一组静态前端文件
- 每个任务完成后都先做静态校验，再做规范审阅/质量审阅
- 在未明确需要前，不扩大到新的前端框架、新文档或测试文件
