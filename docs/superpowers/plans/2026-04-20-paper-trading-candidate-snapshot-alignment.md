# 模拟交易候选池快照对齐 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让模拟交易页与候选池接口读取到的数值和后端真实运行态一致，并将候选池摘要/预览改成读取快照，避免页面进入时触发实时重算。

**Architecture:** 以 active session 的 `input_manifest` 作为运行中策略组的权威运行态，以新增的日级候选快照表作为非运行中策略组与 preview 的权威数据源。daily execute 负责生成候选快照，intraday 只更新 runtime 层计数，摘要与预览接口只读快照，不再现场计算。

**Tech Stack:** FastAPI、SQLAlchemy、PostgreSQL/SQLite 兼容 SQL、原生静态 SPA、pytest

---

### Task 1: 新增日级候选快照模型与数据库初始化

**Files:**
- Modify: `app/db/models.py`
- Modify: `app/db/engine.py`
- Test: `tests/test_strategy_group_candidate_summary.py`

- [ ] **Step 1: 写失败测试，断言快照表可用于 summary/preview 读取**

```python
def test_candidate_summary_reads_snapshot_for_inactive_group(...):
    # 插入 strategy_group_candidate_snapshot 后
    # 调用 summary / preview 应直接读快照，不依赖 daily_bars 现算
    assert summary["execution_candidate_count"] == 7
    assert preview["candidate_symbols"] == ["600000", "000001"]
```

- [ ] **Step 2: 运行定向测试，确认当前实现失败**

Run: `pytest tests/test_strategy_group_candidate_summary.py -q`

Expected: FAIL，提示缺少快照表/仍走实时计算。

- [ ] **Step 3: 在模型层增加候选快照表**

```python
class StrategyGroupCandidateSnapshot(Base):
    __tablename__ = "strategy_group_candidate_snapshot"

    id = Column(Integer, primary_key=True)
    group_id = Column(Integer, ForeignKey("strategy_group.id"), nullable=False, index=True)
    trade_date = Column(String(10), nullable=False, index=True)
    base_coarse_count = Column(Integer, nullable=False, default=0)
    execution_candidate_count = Column(Integer, nullable=False, default=0)
    runtime_candidate_count = Column(Integer, nullable=False, default=0)
    held_symbol_count = Column(Integer, nullable=False, default=0)
    execution_prefilter_status = Column(String(64), nullable=True)
    selection_filter_status = Column(String(64), nullable=True)
    market_cap_coverage_summary = Column(JSON, nullable=False, default=dict)
    selection_filter_notes = Column(JSON, nullable=False, default=list)
    field_contract_summary = Column(JSON, nullable=False, default=dict)
    contract_violation_count = Column(Integer, nullable=False, default=0)
    contract_violation_audit_summary = Column(JSON, nullable=False, default=dict)
    contract_violation_audit_matrix = Column(JSON, nullable=False, default=dict)
    field_contracts = Column(JSON, nullable=False, default=list)
    candidate_symbols = Column(JSON, nullable=False, default=list)
    held_symbols = Column(JSON, nullable=False, default=list)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint("group_id", "trade_date", name="uq_strategy_group_candidate_snapshot_group_date"),
    )
```

- [ ] **Step 4: 在数据库初始化中补齐建表逻辑**

```python
StrategyGroupCandidateSnapshot.__table__.create(bind=engine, checkfirst=True)
```

- [ ] **Step 5: 重新运行定向测试，确认进入下一类失败**

Run: `pytest tests/test_strategy_group_candidate_summary.py -q`

Expected: FAIL，从“表不存在”推进到“接口仍未读取快照”。

### Task 2: 让 daily execute / intraday 维护权威候选快照

**Files:**
- Modify: `app/services/paper_trading_service.py`
- Modify: `app/services/paper_trading_intraday.py`
- Modify: `app/db/models.py`
- Test: `tests/test_strategy_group_candidate_summary.py`

- [ ] **Step 1: 写失败测试，验证 active session manifest 与快照都会被更新**

```python
def test_daily_execute_persists_candidate_snapshot_and_manifest(...):
    assert session.input_manifest["execution_candidate_count"] == 2
    snapshot = db.query(StrategyGroupCandidateSnapshot).one()
    assert snapshot.execution_candidate_count == 2
    assert snapshot.candidate_symbols == ["600000", "000002"]
```

- [ ] **Step 2: 在 service 中增加 upsert helper**

```python
def _upsert_group_candidate_snapshot(
    self,
    *,
    group_id: int,
    trade_date: str,
    base_candidate_symbols: list[str],
    execution_candidate_symbols: list[str],
    position_symbols: list[str],
    execution_prefilter_status: str,
    selection_filter_status: str,
    market_cap_coverage_summary: dict[str, Any],
    selection_filter_notes: list[str],
    field_contracts: list[dict[str, Any]],
) -> None:
    ...
```

- [ ] **Step 3: 在 `_update_runtime_candidate_manifest()` 之后同步写快照**

```python
self._upsert_group_candidate_snapshot(
    group_id=session.group_id,
    trade_date=trade_date,
    base_candidate_symbols=base_candidates,
    execution_candidate_symbols=execution_candidates,
    position_symbols=list(local_positions.keys()),
    execution_prefilter_status=execution_prefilter_status,
    selection_filter_status=selection_filter_status,
    market_cap_coverage_summary=market_cap_coverage_summary,
    selection_filter_notes=selection_filter_notes,
    field_contracts=field_contracts,
)
```

- [ ] **Step 4: intraday 只更新 runtime 层，不重算 base/execution 候选列表**

```python
service._update_runtime_candidate_manifest(...)
service._upsert_group_candidate_snapshot(
    group_id=session.group_id,
    trade_date=trade_date,
    base_candidate_symbols=base_candidates,
    execution_candidate_symbols=execution_candidates,
    position_symbols=list(local_positions.keys()),
    ...,
)
```

- [ ] **Step 5: 运行定向测试验证落盘行为**

Run: `pytest tests/test_strategy_group_candidate_summary.py -q`

Expected: PASS 新增落盘相关断言，旧回归继续通过。

### Task 3: 重写 candidate-summary / preview 为只读快照接口

**Files:**
- Modify: `app/services/strategy_group_service.py`
- Modify: `app/api/strategy_groups.py`
- Modify: `app/schemas/strategy.py`
- Test: `tests/test_strategy_group_candidate_summary.py`

- [ ] **Step 1: 写失败测试，覆盖 active session 用 manifest、inactive group 用 snapshot、preview 不再现算**

```python
def test_candidate_summary_prefers_active_session_manifest(...):
    assert summary["runtime_candidate_count"] == 8

def test_candidate_preview_reads_snapshot_without_recompute(...):
    assert preview["candidate_symbols"] == ["600000", "000001"]
```

- [ ] **Step 2: 在 `StrategyGroupService` 中新增读取快照 helper**

```python
def _get_latest_group_candidate_snapshot(self, group_id: int, trade_date: str | None = None):
    query = self.db.query(StrategyGroupCandidateSnapshot).filter(...)
    ...
    return query.order_by(StrategyGroupCandidateSnapshot.trade_date.desc()).first()
```

- [ ] **Step 3: `candidate-summary` 改成只读权威数据源**

```python
if active_session_id and active_session_manifest:
    # 用 manifest 组装返回
else:
    snapshot = self._get_latest_group_candidate_snapshot(...)
    # 用 snapshot 组装返回
```

- [ ] **Step 4: `preview` 改成直接读 snapshot candidate_symbols**

```python
snapshot = self._get_latest_group_candidate_snapshot(group_id, trade_date)
if snapshot is None:
    raise ValueError("候选快照尚未生成")
return {
    ...,
    "candidate_symbols": list(snapshot.candidate_symbols or [])[:preview_limit],
}
```

- [ ] **Step 5: 如有必要，补充 `snapshot_status` / `snapshot_trade_date` 字段**

```python
class StrategyGroupCandidatePreviewDTO(BaseModel):
    snapshot_trade_date: str | None = None
    snapshot_status: str = "ready"
```

- [ ] **Step 6: 运行定向测试**

Run: `pytest tests/test_strategy_group_candidate_summary.py -q`

Expected: PASS，且不再依赖实时候选池重算链路。

### Task 4: 调整前端运行池概览读取权重，避免页面等待实时重算

**Files:**
- Modify: `app/static/app.js`
- Modify: `app/static/index.html`

- [ ] **Step 1: 保留现有页面结构，只调整错误/空态文案**

```javascript
const [data, candidateSummary, marketBaseSnapshot] = await Promise.all([
  API.get("/paper-trading/sessions"),
  API.get("/strategy-groups/candidate-summary").catch(() => ({ items: [] })),
  API.get("/market-universe/base-snapshot").catch(() => null),
]);
```

- [ ] **Step 2: 渲染时优先使用 summary 的快照值；若 summary 缺失，再退回 session 明细入口**

```javascript
const summary = getGroupCandidateSummary(session.group_id) || {};
const baseCount = summary.base_coarse_count ?? manifest.base_coarse_count ?? base?.non_st_total;
const executionCount = summary.execution_candidate_count ?? manifest.execution_candidate_count;
const runtimeCount = summary.runtime_candidate_count ?? manifest.runtime_candidate_count;
```

- [ ] **Step 3: 对缺少快照状态显示明确提示，不再暗示“正在实时计算”**

```javascript
if (!summary && !manifest) {
  return `<div class="empty-state">候选快照尚未生成</div>`;
}
```

- [ ] **Step 4: 手动验证页面进入时的加载体验**

Run: 打开模拟交易页

Expected: 不再长时间停留在“正在加载运行池概览…”，而是快速展示快照或明确缺失状态。

### Task 5: 定向验证与部署验收

**Files:**
- Modify: `app/services/strategy_group_service.py`
- Modify: `app/services/paper_trading_service.py`
- Modify: `app/services/paper_trading_intraday.py`
- Modify: `app/db/models.py`
- Modify: `app/db/engine.py`
- Modify: `app/schemas/strategy.py`
- Modify: `app/static/app.js`
- Test: `tests/test_strategy_group_candidate_summary.py`

- [ ] **Step 1: 运行静态诊断与定向测试**

Run: `pytest tests/test_strategy_group_candidate_summary.py -q`
Expected: PASS

- [ ] **Step 2: 找 @oracle 做 review**

Expected: 无阻塞问题，可部署。

- [ ] **Step 3: 部署到 ali 并检查接口**

Run:

```bash
LOCAL_ENV_FILE="/Users/xxf/Documents/PythonWorkSpace/q-hunter/.env" ./deploy_remote.sh
ssh ali "curl -s http://127.0.0.1:44000/health"
ssh ali "curl -s http://127.0.0.1:44000/api/strategy-groups/candidate-summary"
ssh ali "curl -s http://127.0.0.1:44000/api/strategy-groups/4/execution-candidates/preview?limit=20"
ssh ali "curl -s http://127.0.0.1:44000/api/paper-trading/sessions/2"
```

Expected:

- health = ok
- active session 的 summary 数值与 session.input_manifest 一致
- preview 来自 snapshot，同一批次自洽
- 页面进入不再触发慢速现场重算

### Self-Review

- [x] Spec coverage：已覆盖运行中组权威口径、非运行中组快照读取、preview 快照化、页面避免实时重算、daily/intraday 写快照。
- [x] Placeholder scan：无 TODO/TBD/“后续再补”式实现步骤。
- [x] Type consistency：统一使用 `StrategyGroupCandidateSnapshot`、`input_manifest`、`candidate-summary`、`execution-candidates/preview` 命名。
