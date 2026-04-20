# 模拟交易运行时取消 300 截断 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让模拟交易运行时按沪深主板全量基础池生成 execution candidates，不再错误继承默认 300 粗筛截断，同时保持回测逻辑不变。

**Architecture:** 保持共享粗筛 helper 默认 300 语义不动，只在 `PaperTradingService` 的真实运行时粗筛入口显式覆盖 limit，使模拟交易走主板全量基础池。运行态 manifest、候选快照、candidate-summary 与 preview 都沿用同一运行时数据源，因此会自动切换到全量口径；回测服务不做任何行为调整。

**Tech Stack:** FastAPI、SQLAlchemy、Pydantic、原生静态 SPA、pytest

---

### Task 1: 用失败测试锁定“模拟交易运行时不再截断 300”

**Files:**
- Modify: `tests/test_strategy_group_candidate_summary.py`
- Test: `tests/test_strategy_group_candidate_summary.py`

- [ ] **Step 1: 写失败测试，断言模拟交易 coarse candidates 使用全量而不是 300**

```python
def test_paper_trading_coarse_candidates_use_full_main_board_universe(monkeypatch):
    db = _build_session()
    group = StrategyGroup(...)
    db.add(group)
    db.commit()

    stock_rows = [
        {"code": f"600{i:03d}", "name": f"样本{i}", "board": "sh_main"}
        for i in range(1, 3064)
    ]
    stock_df = pd.DataFrame(stock_rows)

    service = PaperTradingService(db)
    monkeypatch.setattr(
        service.provider,
        "get_stock_list",
        lambda: ProviderResult(status=ProviderStatus.OK, data=stock_df),
    )
    monkeypatch.setattr(
        service.provider,
        "get_trade_calendar",
        lambda *_args, **_kwargs: ProviderResult(
            status=ProviderStatus.UNAVAILABLE,
            data=[],
            degrade_reason="trade_calendar unavailable",
        ),
    )
    monkeypatch.setattr(
        service,
        "_get_xueqiu_candidate_scores",
        lambda *_args, **_kwargs: {},
    )

    candidates, *_ = service._get_coarse_candidates(group.selection_filters)

    assert len(candidates) == 3063
```

- [ ] **Step 2: 运行单测，确认当前失败且失败原因是仍被截断为 300**

Run: `uv run pytest "tests/test_strategy_group_candidate_summary.py::test_paper_trading_coarse_candidates_use_full_main_board_universe" -q`

Expected: FAIL，`len(candidates)` 实际为 `300`。

- [ ] **Step 3: 保持其他既有回归测试不变，先不写实现**

```python
# 不修改现有 summary / preview / snapshot 测试，等实现后一起验证回归
```

- [ ] **Step 4: 暂不前进到下个任务，直到看到红灯**

Run: `uv run pytest "tests/test_strategy_group_candidate_summary.py::test_paper_trading_coarse_candidates_use_full_main_board_universe" -q`

Expected: 仍是 FAIL。

### Task 2: 只改模拟交易运行时粗筛入口，移除 300 截断

**Files:**
- Modify: `app/services/paper_trading_service.py:2160-2198`
- Test: `tests/test_strategy_group_candidate_summary.py`

- [ ] **Step 1: 在 `PaperTradingService` 中为运行时 coarse candidates 显式覆盖 limit**

```python
_PAPER_TRADING_FULL_UNIVERSE_LIMIT = 10000

candidates = filter_coarse_candidates(
    result.data,
    selection_filters=selection_resolution.effective_filters,
    trade_date=trade_date,
    default_limit=_PAPER_TRADING_FULL_UNIVERSE_LIMIT,
    candidate_scores=self._get_xueqiu_candidate_scores(selection_filters),
)
```

- [ ] **Step 2: 不改 `strategy_runtime.DEFAULT_COARSE_CANDIDATE_LIMIT`，不动回测常量**

```python
# strategy_runtime.py / backtest_service.py 保持原样
```

- [ ] **Step 3: 运行新增单测，确认由红转绿**

Run: `uv run pytest "tests/test_strategy_group_candidate_summary.py::test_paper_trading_coarse_candidates_use_full_main_board_universe" -q`

Expected: PASS，`len(candidates) == 3063`。

- [ ] **Step 4: 运行候选池测试文件，确认 manifest / snapshot / summary / preview 全部跟随新口径**

Run: `uv run pytest "tests/test_strategy_group_candidate_summary.py" -q`

Expected: PASS。

### Task 3: 验证 active session 与摘要口径自动跟随全量基础池

**Files:**
- Modify: `tests/test_strategy_group_candidate_summary.py`
- Test: `tests/test_strategy_group_candidate_summary.py`

- [ ] **Step 1: 写失败测试，断言运行时 manifest 的 base/execution/runtime 使用全量口径**

```python
def test_candidate_snapshot_counts_follow_full_runtime_universe(monkeypatch):
    db = _build_session()
    service = PaperTradingService(db)

    service._upsert_group_candidate_snapshot(
        group_id=4,
        trade_date="2026-04-20",
        base_candidate_symbols=[f"600{i:03d}" for i in range(1, 3064)],
        execution_candidate_symbols=["600001", "600002", "600003"],
        position_symbols=["600004"],
        execution_prefilter_status="phase_a_liquidity_prefilter",
        selection_filter_status="selection_filters_contract_degraded",
        market_cap_coverage_summary={"candidate_total": 3063},
        selection_filter_notes=[],
        field_contracts=[],
    )

    snapshot = db.query(StrategyGroupCandidateSnapshot).filter_by(group_id=4).one()
    assert snapshot.base_coarse_count == 3063
    assert snapshot.execution_candidate_count == 3
    assert snapshot.runtime_candidate_count == 4
```

- [ ] **Step 2: 运行该测试，若已天然通过则保留作为回归保护**

Run: `uv run pytest "tests/test_strategy_group_candidate_summary.py::test_candidate_snapshot_counts_follow_full_runtime_universe" -q`

Expected: PASS。

- [ ] **Step 3: 如需最小实现，保持测试仅覆盖快照计数，不再扩展到更多场景**

```python
# 该测试只锁定“全量 base_coarse_count 可被持久化”这一行为
```

### Task 4: 定向校验、代码审查与部署

**Files:**
- Modify: `app/services/paper_trading_service.py`
- Modify: `tests/test_strategy_group_candidate_summary.py`

- [ ] **Step 1: 运行静态诊断与定向测试**

Run:

```bash
uv run pytest "tests/test_strategy_group_candidate_summary.py" -q
```

Expected: PASS。

- [ ] **Step 2: 做 LSP 诊断**

Run: 对 `app/services/paper_trading_service.py` 与 `tests/test_strategy_group_candidate_summary.py` 执行诊断

Expected: 无 error。

- [ ] **Step 3: 找 @oracle 做 review**

Expected: 无阻塞问题，可部署。

- [ ] **Step 4: 从 master 直接部署到 ali**

Run:

```bash
LOCAL_ENV_FILE="/Users/xxf/Documents/PythonWorkSpace/q-hunter/.env" ./deploy_remote.sh
```

Expected: 部署成功。

- [ ] **Step 5: 线上核验 health / sessions / summary / preview / gm 通道**

Run:

```bash
ssh ali "curl -s http://127.0.0.1:44000/health"
ssh ali "curl -s http://127.0.0.1:44000/api/paper-trading/sessions"
ssh ali "curl -s http://127.0.0.1:44000/api/strategy-groups/candidate-summary"
ssh ali "curl -s http://127.0.0.1:44000/api/strategy-groups/4/execution-candidates/preview?limit=20"
ssh ali "curl -s http://127.0.0.1:44000/api/bridge/health"
```

Expected:

- health = ok
- active session 的 `base_coarse_count` 不再是 300，而接近主板全量基础池
- 激进组 `execution_candidate_count` 大于等于当前 9 的旧口径
- summary / preview / session.input_manifest 口径一致
- bridge 健康接口返回正常或可解释的现网状态，gmtrade / gm.api SDK 未因本次改动受影响

### Self-Review

- [x] Spec coverage：已覆盖运行时去除 300 截断、manifest/快照自动跟随、回测保持不变、线上验证与 bridge 健康检查。
- [x] Placeholder scan：无 TBD/TODO/“后续再补”式步骤。
- [x] Type consistency：统一使用 `base_coarse_count`、`execution_candidate_count`、`runtime_candidate_count` 命名，与现有代码一致。
