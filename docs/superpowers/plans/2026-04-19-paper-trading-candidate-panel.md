# 模拟交易候选池信息迁移实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将候选池摘要从策略组页面迁移到模拟交易页面，只展示进行中的策略组并降低策略组页加载负担。

**Architecture:** 策略组页仅保留配置与状态，移除页面级候选池摘要与列表卡片中的候选数。模拟交易页新增运行池概览模块，复用现有候选池统计接口和会话数据，只渲染进行中的策略组卡片，并保留从概览进入会话详情的路径。

**Tech Stack:** 原生 HTML / CSS / Vanilla JS SPA

---

### Task 1: 调整页面结构与数据加载职责

**Files:**
- Modify: `app/static/index.html`
- Modify: `app/static/app.js`

- [ ] 在策略组页面移除 `#group-candidate-summary-panel` 占位区域。
- [ ] 在模拟交易页面 `#pt-system-status` 下方新增“运行池概览”面板容器。
- [ ] 将候选池摘要与基础池快照加载从 `loadStrategyGroups()` 挪到模拟交易页加载流程。

### Task 2: 重构候选池展示逻辑

**Files:**
- Modify: `app/static/app.js`

- [ ] 删除策略组页全量候选池摘要渲染入口。
- [ ] 新增仅面向进行中策略组的运行池概览渲染函数。
- [ ] 将候选数标签改成更贴近用户心智的中文展示，并补充必要的 title 说明。
- [ ] 移除策略组卡片上的候选数元信息，保留“模拟中”状态提示。

### Task 3: 补齐样式并自检

**Files:**
- Modify: `app/static/styles.css`

- [ ] 为模拟交易页新增运行池概览卡片与指标样式。
- [ ] 保持现有页面风格一致，不引入额外复杂交互。
- [ ] 对改动文件执行 LSP 诊断，确保无明显语法错误。
