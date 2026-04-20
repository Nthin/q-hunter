# 调度待机状态优化 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让模拟交易调度在 GMT+8 非交易时段进入待机，减少无效轮询，并在系统接入页准确展示“调度器已启动”与“当前执行状态”。

**Architecture:** 后端在 `PaperTradingScheduler` 中保留守护线程常驻，但根据 GMT+8 当前时段动态调整 sleep 间隔：交易时段和日终执行窗口按现有频率轮询，其他时段显著降频待机。`/api/system/config` 暴露调度运行态摘要，前端系统接入页据此把“调度器状态”和“当前执行状态”分开展示。

**Tech Stack:** Python / FastAPI / 静态 SPA（index.html + app.js + styles.css）

---

### Task 1: 核查并收紧调度器待机策略

**Files:**
- Modify: `app/services/paper_trading_scheduler.py`

- [ ] **Step 1: 为调度器补充 GMT+8 时段判断辅助函数**

在 `PaperTradingScheduler` 内新增面向运行态的辅助方法，统一复用 `Asia/Shanghai`：

```python
def _current_runtime_phase(self, now_cst: datetime) -> str:
    if self._is_in_intraday_session(now_cst):
        return "intraday_active"
    if self._is_in_execute_window(now_cst):
        return "daily_execute_window"
    return "standby"
```

- [ ] **Step 2: 增加“下一次唤醒秒数”计算逻辑**

在 `PaperTradingScheduler` 内新增动态 sleep 逻辑，非交易时段不再固定每 60 秒唤醒：

```python
def _sleep_interval_seconds(self) -> int:
    now_cst = datetime.now(_CST)
    phase = self._current_runtime_phase(now_cst)
    if phase == "intraday_active":
        return max(1, settings.paper_trading_intraday_interval_seconds)
    if phase == "daily_execute_window":
        return _POLL_INTERVAL_SECONDS
    return self._standby_sleep_seconds(now_cst)
```
```

其中 `_standby_sleep_seconds()` 需要按 GMT+8 当前时点返回更长的待机间隔，至少覆盖：盘前、午休、收盘后、非交易日。

- [ ] **Step 3: 提供面向 API 的调度状态快照**

在 `PaperTradingScheduler` 上新增只读状态方法，供 `/api/system/config` 直接消费：

```python
def get_runtime_status(self) -> dict[str, Any]:
    now_cst = datetime.now(_CST)
    return {
        "timezone": "GMT+8",
        "current_phase": self._current_runtime_phase(now_cst),
        "intraday_polling_active": self._is_in_intraday_session(now_cst),
        "next_wake_in_seconds": self._sleep_interval_seconds(),
        "now": now_cst.isoformat(),
    }
```

### Task 2: 暴露系统接入页所需的调度运行态字段

**Files:**
- Modify: `app/api/router.py`

- [ ] **Step 1: 将 scheduler 运行态注入 `/api/system/config`**

在 `get_system_config()` 中读取 scheduler 的运行态摘要，并新增以下字段：

```python
runtime_status = scheduler.get_runtime_status() if scheduler else {
    "timezone": "GMT+8",
    "current_phase": "stopped",
    "intraday_polling_active": False,
    "next_wake_in_seconds": None,
    "now": None,
}
```

返回字段至少包含：

```python
"paper_trading_runtime_timezone": runtime_status["timezone"],
"paper_trading_runtime_phase": runtime_status["current_phase"],
"paper_trading_intraday_polling_active": runtime_status["intraday_polling_active"],
"paper_trading_next_wake_in_seconds": runtime_status["next_wake_in_seconds"],
```

### Task 3: 调整系统接入页调度卡片文案与状态映射

**Files:**
- Modify: `app/static/app.js`
- Modify: `app/static/index.html`
- Modify: `app/static/styles.css`

- [ ] **Step 1: 调整卡片标题与描述承载方式**

在 `app/static/index.html` 中保留现有“调度执行”卡片，但为描述区支持两层语义：

```html
<div class="health-card-content">
  <div class="health-card-label-row">
    <span>调度器状态</span>
    <span id="hc-scheduling-badge" class="badge badge--health-neutral">检查中</span>
  </div>
  <p id="hc-scheduling-desc" class="health-card-desc">检查中...</p>
</div>
```

- [ ] **Step 2: 在 `loadSettings()` 中改为双层状态文案**

把调度卡片从“运行中 / 待生效 / 未启动”改成：

```javascript
if (schedulerRunning && intradayPollingActive) {
  applyBadgeState(hcSchedBadge, "已启动", "ok")
  hcSchedDesc.textContent = `当前执行状态：交易时段轮询中（GMT+8），按 ${interval} 秒执行。`
} else if (schedulerRunning) {
  applyBadgeState(hcSchedBadge, "已启动", "warning")
  hcSchedDesc.textContent = "当前执行状态：非交易时段待机，仅在 GMT+8 交易时段进行盘中轮询。"
} else {
  applyBadgeState(hcSchedBadge, "未启动", "error")
  hcSchedDesc.textContent = "当前执行状态：调度器未启动。"
}
```

同时让顶部总览条在调度维度输出“调度待机”而不是“调度未启动”。

- [ ] **Step 3: 补充必要样式**

如果描述行数或状态色需要微调，仅在 `app/static/styles.css` 做最小样式补充，不扩大页面结构改造范围。

### Task 4: 自检与部署前校验

**Files:**
- Modify: `app/services/paper_trading_scheduler.py`
- Modify: `app/api/router.py`
- Modify: `app/static/app.js`

- [ ] **Step 1: 运行 LSP 诊断**

执行：

```bash
lsp_diagnostics app/services/paper_trading_scheduler.py
lsp_diagnostics app/api/router.py
lsp_diagnostics app/static/app.js
```

预期：无新的 error。

- [ ] **Step 2: 让 @oracle 做一次代码审查**

重点审查：

```text
1. GMT+8 时段判断是否一致
2. 非交易时段待机是否会影响日终执行窗口
3. 系统接入页是否准确区分“已启动”和“当前轮询状态”
```

- [ ] **Step 3: 部署并验证**

执行：

```bash
./deploy_remote.sh
ssh ali "curl -sf http://127.0.0.1:44000/health"
ssh ali "docker logs --since 5m q_hunter_app"
```

预期：应用健康检查通过，调度器正常启动，无新的启动错误。
