# 系统接入页重构 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将系统接入页改造成链路健康总览页，首屏展示交易/行情/调度/系统基础四类状态，并把技术细节下沉到折叠区。

**Architecture:** 保持后端接口不变，前端复用 `/health`、`/api/system/config`、`/api/bridge/health` 现有返回，在 `app/static/app.js` 中增加状态归类、文案翻译和总览汇总逻辑。`app/static/index.html` 负责重排页面结构，`app/static/styles.css` 负责新增总览条、状态卡和技术详情折叠区样式。

**Tech Stack:** 原生 HTML / CSS / Vanilla JS SPA

---

### Task 1: 重组系统接入页 DOM 结构

**Files:**
- Modify: `app/static/index.html:457-516`

- [ ] 将“配置与环境 / 运行时调度 / 健康检查”三块旧结构调整为“顶部总览条 + 四张链路状态卡 + 配置摘要区 + 技术详情折叠区”。
- [ ] 保留现有会被 JS 复用的关键 DOM id，删除不再需要的直接暴露底层 URL / provider / 原始终端报错的展示位。
- [ ] 为新结构补充语义化容器 id，供 `loadSettings()` / `checkHealth()` 渲染总览结论、状态卡、配置摘要和折叠详情。

### Task 2: 新增状态归类与文案翻译逻辑

**Files:**
- Modify: `app/static/app.js:956-1041`
- Modify: `app/static/app.js:3363-3388`

- [ ] 在 `app/static/app.js` 中新增轻量辅助函数，用于：
  - 将 bridge / terminal / config 状态归类为“正常 / 降级 / 异常”
  - 将 `gm.current failed`、`status: 1026`、桥接未配置等技术错误翻译为用户可理解文案
  - 汇总生成顶部总览条的一句总结论
- [ ] 重写 `loadSettings()` 的渲染目标，使其输出：
  - 交易链路卡
  - 行情链路卡
  - 调度执行卡
  - 配置摘要区
  - 技术详情折叠区
- [ ] 重写 `checkHealth()` 的渲染目标，使其输出系统基础卡与总览条补充信息，不再只是更新旧的三格健康检查字段。

### Task 3: 处理异常与技术细节下沉

**Files:**
- Modify: `app/static/app.js:956-1041`

- [ ] 默认隐藏下列首屏信息：
  - `gmtrade_bridge_base_url`
  - provider 原始名称
  - 原始 JSON 错误文本
  - 函数名、host、端口等实现细节
- [ ] 将上述内容整理到“技术详情”折叠区，仅在用户展开时查看。
- [ ] 将首屏状态说明改成明确的业务文案，例如：
  - “交易通道已连接”
  - “实时行情已切换为降级模式，不影响主流程”
  - “交易终端授权失效，请更新登录凭证”

### Task 4: 补样式并完成前端验证

**Files:**
- Modify: `app/static/styles.css`

- [ ] 为顶部总览条、四张状态卡、配置摘要区和技术详情折叠区补充样式。
- [ ] 保持与现有页面风格一致，移动端下状态卡改为单列。
- [ ] 使用 `lsp_diagnostics` 检查：
  - `app/static/index.html`
  - `app/static/app.js`
  - `app/static/styles.css`
- [ ] 完成后请 `@oracle` 做代码审查。
- [ ] 审查通过后运行 `./deploy_remote.sh`，再执行：
  - `ssh ali "curl -sf http://127.0.0.1:44000/health"`
  - `ssh ali "docker logs --since 5m q_hunter_app"`

## 计划自检

- Spec 覆盖检查：已覆盖页面结构重排、链路卡、总览条、配置摘要、技术详情下沉、异常翻译、最小改动实现、部署验证。
- Placeholder 检查：无 TBD / TODO / “后续实现” 占位。
- 一致性检查：术语统一使用“交易链路 / 行情链路 / 调度执行 / 系统基础 / 配置摘要 / 技术详情”。
