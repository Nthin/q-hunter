# Phase A：回测收口与模拟盘候选池统计 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 先落地 Phase A：把回测严格收口为“最多 5 只主板股票、最近 3 个月、最多 15 个交易日”，并为三个策略组提供基于稳定数据源的候选池统计 API 与前端展示。

**Architecture:** 本计划只实现第一阶段可稳定落地的能力，不触碰数据库 schema。后端新增一个按交易日现算的候选池统计服务，使用现有股票列表和日线数据生成 `base_coarse_count` / `execution_candidate_count` / `runtime_candidate_count`，并把结果挂到策略组页和模拟交易详情页。回测入口保留现有 payload 结构，但在 schema + service 两层同时收紧约束，并在前端对话框做预校验。

**Tech Stack:** FastAPI, Pydantic, SQLAlchemy Session, pandas, 现有 MarketDataProvider, 原生静态前端（`app/static/index.html` + `app/static/app.js` + `app/static/styles.css`）, pytest

---

## Scope Split

本计划**只覆盖 Phase A**，故意不做下面这些内容：

- `min_market_cap` 真正执行
- `exclude_new_listing_days_lt` 真正执行
- 北向 / 龙虎榜 / 公告存在性进入 execution prefilter
- 20 日关键字段缺失率 / 60 日完整率治理
- 新数据库表或 `models.py` 变更

Phase B / C 另起计划，不在本计划混做。

## File Map

### 后端

- Modify: `app/schemas/backtest.py`
  - 收紧 `BacktestUniversePayload` 与 `BacktestCreatePayload` 的输入约束
- Modify: `app/services/backtest_service.py`
  - 新增回测时间 / 股票数量 / 主板范围 / 交易日数量校验 helper
- Modify: `app/api/backtest.py`
  - 把回测约束类 `ValueError` 映射成 400
- Create: `app/services/strategy_group_candidate_service.py`
  - Phase A 候选池统计服务：读取主板股票列表 + 最近 10 日日线，生成三组统计
- Modify: `app/schemas/strategy.py`
  - 新增 candidate summary / preview DTO
- Modify: `app/api/strategy_groups.py`
  - 新增 summary 与 preview 接口；注意路由顺序必须放在 `/{group_id}` 前面
- Modify: `app/schemas/paper_trading.py`
  - 给会话详情 DTO 增加 runtime candidate 快照字段
- Modify: `app/services/paper_trading_service.py`
  - 为单个会话组装 `runtime_candidate_snapshot`
- Modify: `app/api/paper_trading.py`
  - 会话详情响应中带出 runtime candidate 快照

### 前端

- Modify: `app/static/index.html`
  - 回测对话框增加约束提示
  - 策略组详情抽屉新增候选池统计区块
  - 模拟交易详情抽屉新增 runtime candidate 统计区块
- Modify: `app/static/app.js`
  - 回测前端预校验
  - 调用 candidate summary / preview 接口并渲染
  - 渲染 session detail 中的 runtime candidate 信息
- Modify: `app/static/styles.css`
  - 补三处新增卡片 / 提示块的样式

### 测试

- Create: `tests/services/test_backtest_request_constraints.py`
- Create: `tests/services/test_strategy_group_candidate_service.py`
- Create: `tests/services/test_paper_trading_runtime_candidate_snapshot.py`

---

### Task 1: 收紧回测创建约束

**Files:**
- Modify: `app/schemas/backtest.py:80-95`
- Modify: `app/services/backtest_service.py:330-389, 1079-1138`
- Modify: `app/api/backtest.py:67-99`
- Test: `tests/services/test_backtest_request_constraints.py`

- [ ] **Step 1: 写失败测试，覆盖 3 个关键约束**

```python
import pandas as pd
import pytest

from app.services.backtest_service import BacktestEngine
from app.services.data.provider_base import ProviderResult, ProviderStatus


class StubProvider:
    provider_name = "stub"

    def __init__(self, stock_df: pd.DataFrame, trade_days: list[str]) -> None:
        self._stock_df = stock_df
        self._trade_days = trade_days

    def get_stock_list(self) -> ProviderResult:
        return ProviderResult(status=ProviderStatus.OK, data=self._stock_df)

    def get_trade_calendar(self, start_date: str, end_date: str, exchange: str = "SSE") -> ProviderResult:
        return ProviderResult(status=ProviderStatus.OK, data=self._trade_days)


def _build_stock_df() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"code": "600000", "name": "浦发银行"},
            {"code": "600001", "name": "邯郸钢铁"},
            {"code": "600002", "name": "齐鲁石化"},
            {"code": "600003", "name": "ST 东北高"},
            {"code": "000001", "name": "平安银行"},
            {"code": "002001", "name": "新和成"},
            {"code": "300001", "name": "创业板样本"},
        ]
    )


def test_validate_backtest_request_should_reject_more_than_five_stocks() -> None:
    engine = BacktestEngine(db=None, provider=StubProvider(_build_stock_df(), ["2026-04-01"]))

    with pytest.raises(ValueError, match="回测最多只能选择 5 只股票"):
        engine._validate_backtest_request_constraints(
            start_date="2026-04-01",
            end_date="2026-04-01",
            universe={
                "scope": "custom",
                "boards": [],
                "stocks": ["600000", "600001", "600002", "600003", "000001", "002001"],
            },
            stock_df=_build_stock_df(),
        )


def test_validate_backtest_request_should_reject_non_main_board_stock() -> None:
    engine = BacktestEngine(db=None, provider=StubProvider(_build_stock_df(), ["2026-04-01"]))

    with pytest.raises(ValueError, match="回测仅支持沪深主板股票"):
        engine._validate_backtest_request_constraints(
            start_date="2026-04-01",
            end_date="2026-04-01",
            universe={"scope": "custom", "boards": [], "stocks": ["300001"]},
            stock_df=_build_stock_df(),
        )


def test_validate_backtest_request_should_reject_more_than_fifteen_trade_days() -> None:
    trade_days = [f"2026-03-{day:02d}" for day in range(1, 17)]
    engine = BacktestEngine(db=None, provider=StubProvider(_build_stock_df(), trade_days))

    with pytest.raises(ValueError, match="回测区间最多允许 15 个交易日"):
        engine._validate_backtest_request_constraints(
            start_date="2026-03-01",
            end_date="2026-03-31",
            universe={"scope": "custom", "boards": [], "stocks": ["600000"]},
            stock_df=_build_stock_df(),
        )
```

- [ ] **Step 2: 运行测试，确认当前失败**

Run: `pytest tests/services/test_backtest_request_constraints.py -q`

Expected: 至少 3 个 FAIL，报 `BacktestEngine` 缺少 `_validate_backtest_request_constraints` 或当前未抛出预期异常。

- [ ] **Step 3: 在 schema 层限制 payload 结构，只接受 custom + 1~5 只股票 + 空 boards**

```python
from pydantic import BaseModel, Field, field_validator, model_validator


class BacktestUniversePayload(BaseModel):
    scope: Literal["custom"] = "custom"
    boards: list[str] = Field(default_factory=list)
    stocks: list[str] = Field(default_factory=list)

    @field_validator("stocks")
    @classmethod
    def _normalize_stocks(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in values:
            code = str(raw or "").strip()
            if not code:
                continue
            if len(code) != 6 or not code.isdigit():
                raise ValueError("回测股票代码必须是 6 位数字")
            if code not in seen:
                seen.add(code)
                normalized.append(code)
        if not normalized:
            raise ValueError("回测至少选择 1 只股票")
        if len(normalized) > 5:
            raise ValueError("回测最多只能选择 5 只股票")
        return normalized

    @model_validator(mode="after")
    def _validate_mode(self) -> "BacktestUniversePayload":
        if self.boards:
            raise ValueError("回测不支持按板块选择标的")
        return self
```

- [ ] **Step 4: 在 service 层增加权威校验 helper，并在 `create_pending_run()` 入口调用**

```python
from calendar import monthrange
from datetime import date as date_type


def _three_month_floor(value: date_type) -> date_type:
    month = value.month - 3
    year = value.year
    while month <= 0:
        year -= 1
        month += 12
    day = min(value.day, monthrange(year, month)[1])
    return date_type(year, month, day)


def _validate_backtest_request_constraints(
    self,
    *,
    start_date: str,
    end_date: str,
    universe: dict[str, Any],
    stock_df,
) -> None:
    if universe.get("scope") != "custom":
        raise ValueError("回测仅支持自选股票列表")
    if universe.get("boards"):
        raise ValueError("回测不支持按板块选择标的")

    stocks = list(universe.get("stocks") or [])
    if not stocks:
        raise ValueError("回测至少选择 1 只股票")
    if len(stocks) > 5:
        raise ValueError("回测最多只能选择 5 只股票")

    main_board_catalog = {
        item["code"]
        for item in self.get_universe_catalog()
        if item.get("board") in {"sh_main", "sz_main"}
    }
    invalid = [code for code in stocks if code not in main_board_catalog]
    if invalid:
        raise ValueError(f"回测仅支持沪深主板股票，非法代码: {', '.join(invalid)}")

    today = _utc_now().date()
    floor = _three_month_floor(today)
    start = date_type.fromisoformat(start_date)
    end = date_type.fromisoformat(end_date)
    if start < floor or end < floor:
        raise ValueError("回测时间必须限制在最近 3 个月内")

    cal_result = self.provider.get_trade_calendar(start_date, end_date)
    trade_days = list(cal_result.data or []) if cal_result.available else []
    if len(trade_days) > 15:
        raise ValueError("回测区间最多允许 15 个交易日")
```

- [ ] **Step 5: API 层把业务校验失败映射为 400**

```python
from fastapi import HTTPException


@router.post("", response_model=BacktestCreateAcceptedResponse, status_code=202)
def create_backtest_run(payload: BacktestCreatePayload, db: Session = Depends(get_db)) -> BacktestCreateAcceptedResponse:
    engine = BacktestEngine(db)
    try:
        run = engine.create_pending_run(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return BacktestCreateAcceptedResponse(
        run_id=run.id,
        status=run.status,
        stage=run.stage,
        progress_pct=run.progress_pct,
    )
```

- [ ] **Step 6: 回归运行测试**

Run: `pytest tests/services/test_backtest_request_constraints.py tests/services/test_backtest_universe_alignment.py -q`

Expected: PASS，且历史主板口径测试继续通过。

- [ ] **Step 7: Commit**

```bash
git add app/schemas/backtest.py app/services/backtest_service.py app/api/backtest.py tests/services/test_backtest_request_constraints.py
git commit -m "feat: enforce narrow backtest universe constraints"
```

### Task 2: 新增 Phase A 候选池统计服务与策略组接口

**Files:**
- Create: `app/services/strategy_group_candidate_service.py`
- Modify: `app/schemas/strategy.py`
- Modify: `app/api/strategy_groups.py`
- Test: `tests/services/test_strategy_group_candidate_service.py`

- [ ] **Step 1: 写失败测试，覆盖 base coarse / execution candidate / preview 生成**

```python
from types import SimpleNamespace

import pandas as pd

from app.services.data.provider_base import ProviderResult, ProviderStatus
from app.services.strategy_group_candidate_service import StrategyGroupCandidateService


class StubProvider:
    provider_name = "stub"

    def __init__(self) -> None:
        self._stock_df = pd.DataFrame(
            [
                {"code": "600000", "name": "浦发银行"},
                {"code": "000001", "name": "平安银行"},
                {"code": "002001", "name": "新和成"},
                {"code": "300001", "name": "创业板样本"},
            ]
        )
        self._bars = {
            "600000": pd.DataFrame({"date": [f"2026-04-{i:02d}" for i in range(1, 11)], "turnover_rate": [0.022] * 10, "amount": [5e8] * 10}),
            "000001": pd.DataFrame({"date": [f"2026-04-{i:02d}" for i in range(1, 11)], "turnover_rate": [0.016] * 10, "amount": [3e8] * 10}),
            "002001": pd.DataFrame({"date": [f"2026-04-{i:02d}" for i in range(1, 11)], "turnover_rate": [0.019] * 10, "amount": [2e8] * 10}),
        }

    def get_stock_list(self) -> ProviderResult:
        return ProviderResult(status=ProviderStatus.OK, data=self._stock_df)

    def get_daily_bars(self, symbol: str, start_date: str, end_date: str, adjust: str = "hfq") -> ProviderResult:
        return ProviderResult(status=ProviderStatus.OK, data=self._bars.get(symbol, pd.DataFrame()))


def test_candidate_summary_should_keep_main_board_and_calculate_phase_a_counts() -> None:
    service = StrategyGroupCandidateService(db=None, provider=StubProvider())
    groups = [
        SimpleNamespace(id=2, name="均衡型主策略组", selection_filters={"exclude_st": True, "min_turnover_rate": 0.015}),
        SimpleNamespace(id=5, name="保守型主策略组", selection_filters={"exclude_st": True, "min_turnover_rate": 0.018}),
    ]

    summaries = service.build_candidate_summary(groups=groups, trade_date="2026-04-10")

    assert summaries[0]["base_coarse_count"] == 3
    assert summaries[0]["execution_candidate_count"] == 3
    assert summaries[1]["base_coarse_count"] == 2
    assert summaries[1]["execution_candidate_count"] == 1


def test_candidate_preview_should_include_pruning_reason_breakdown() -> None:
    service = StrategyGroupCandidateService(db=None, provider=StubProvider())
    group = SimpleNamespace(id=5, name="保守型主策略组", selection_filters={"exclude_st": True, "min_turnover_rate": 0.018})

    preview = service.build_group_preview(group=group, trade_date="2026-04-10")

    assert preview["candidate_symbols"] == ["600000"]
    assert preview["pruning_reason_breakdown"]["phase_a_avg_turnover_10d"] >= 1
```

- [ ] **Step 2: 运行测试，确认服务尚不存在或结果不匹配**

Run: `pytest tests/services/test_strategy_group_candidate_service.py -q`

Expected: FAIL，提示 `StrategyGroupCandidateService` 缺失。

- [ ] **Step 3: 创建新服务，显式限定 Phase A 只使用稳定维度**

```python
from concurrent.futures import ThreadPoolExecutor, as_completed

import pandas as pd

from app.services.strategy_runtime import filter_coarse_candidates


PHASE_A_PREFILTERS = {
    2: {"min_avg_turnover_rate_10d": 0.015, "min_turnover_pass_days_10d": 0},
    4: {"min_avg_turnover_rate_10d": 0.02, "min_turnover_pass_days_10d": 0},
    5: {"min_avg_turnover_rate_10d": 0.018, "min_turnover_pass_days_10d": 8},
}


class StrategyGroupCandidateService:
    def __init__(self, db, provider=None) -> None:
        self.db = db
        self.provider = provider or get_market_provider()

    def _load_main_board_stock_df(self) -> pd.DataFrame:
        result = self.provider.get_stock_list()
        stock_df = result.data.copy()
        return stock_df[stock_df["code"].astype(str).str.match(r"^(60|00|001|002)")].reset_index(drop=True)

    def _build_metric_row(self, symbol: str, bars: pd.DataFrame) -> dict[str, float | int | str | None]:
        recent = bars.tail(10).copy()
        if recent.empty:
            return {"symbol": symbol, "avg_turnover_rate_10d": None, "avg_amount_10d": None, "turnover_pass_days_10d": 0}
        return {
            "symbol": symbol,
            "avg_turnover_rate_10d": float(recent["turnover_rate"].fillna(0).mean()),
            "avg_amount_10d": float(recent["amount"].fillna(0).mean()),
            "turnover_pass_days_10d": int((recent["turnover_rate"].fillna(0) >= recent["turnover_rate"].fillna(0).mean()).sum()),
        }

    def _phase_a_prefilter(self, group_id: int, metric_row: dict[str, object]) -> tuple[bool, str | None]:
        rule = PHASE_A_PREFILTERS.get(group_id, {"min_avg_turnover_rate_10d": 0.015, "min_turnover_pass_days_10d": 0})
        avg_turnover = float(metric_row.get("avg_turnover_rate_10d") or 0)
        pass_days = int(metric_row.get("turnover_pass_days_10d") or 0)
        if avg_turnover < float(rule["min_avg_turnover_rate_10d"]):
            return False, "phase_a_avg_turnover_10d"
        if pass_days < int(rule["min_turnover_pass_days_10d"]):
            return False, "phase_a_turnover_pass_days_10d"
        return True, None
```

- [ ] **Step 4: 在同一服务里补 summary / preview 返回结构，并把“未执行过滤项”显式带出**

```python
def build_candidate_summary(self, *, groups: list[object], trade_date: str) -> list[dict[str, object]]:
    stock_df = self._load_main_board_stock_df()
    result: list[dict[str, object]] = []
    for group in groups:
        base_symbols = filter_coarse_candidates(stock_df, selection_filters=group.selection_filters or {})
        preview = self.build_group_preview(group=group, trade_date=trade_date, base_symbols=base_symbols)
        result.append(
            {
                "group_id": group.id,
                "group_name": group.name,
                "trade_date": trade_date,
                "base_coarse_count": len(base_symbols),
                "execution_candidate_count": len(preview["candidate_symbols"]),
                "runtime_candidate_count": len(preview["candidate_symbols"]),
                "enforcement_status": {
                    "executed": ["boards", "exclude_st", "avg_turnover_rate_10d", "avg_amount_10d"],
                    "pending": ["min_market_cap", "exclude_new_listing_days_lt", "event_presence"],
                },
            }
        )
    return result


def build_group_preview(self, *, group: object, trade_date: str, base_symbols: list[str] | None = None) -> dict[str, object]:
    symbols = list(base_symbols or [])
    pruning_reason_breakdown: dict[str, int] = {}
    candidate_symbols: list[str] = []
    for symbol in symbols:
        bars_result = self.provider.get_daily_bars(symbol, trade_date, trade_date)
        bars = bars_result.data if bars_result.available and bars_result.data is not None else pd.DataFrame()
        metric_row = self._build_metric_row(symbol, bars)
        ok, reason = self._phase_a_prefilter(group.id, metric_row)
        if ok:
            candidate_symbols.append(symbol)
        elif reason:
            pruning_reason_breakdown[reason] = pruning_reason_breakdown.get(reason, 0) + 1
    return {
        "group_id": group.id,
        "group_name": group.name,
        "trade_date": trade_date,
        "candidate_symbols": candidate_symbols,
        "execution_candidate_count": len(candidate_symbols),
        "pruning_reason_breakdown": pruning_reason_breakdown,
        "enforcement_status": {
            "executed": ["boards", "exclude_st", "avg_turnover_rate_10d", "avg_amount_10d"],
            "pending": ["min_market_cap", "exclude_new_listing_days_lt", "northbound_presence", "dragon_tiger_presence", "announcement_presence"],
        },
    }
```

> 实现时把 `get_daily_bars(symbol, start_date, end_date)` 的起始日期改成 `trade_date` 往前推 20 个自然日，保证 `tail(10)` 有足够窗口；这里示例为了简洁省略窗口计算。

- [ ] **Step 5: 扩展 strategy schema，并在 `strategy_groups.py` 新增两个路由**

```python
class CandidateEnforcementStatusDTO(BaseModel):
    executed: list[str] = Field(default_factory=list)
    pending: list[str] = Field(default_factory=list)


class StrategyGroupCandidateSummaryDTO(BaseModel):
    group_id: int
    group_name: str
    trade_date: str
    base_coarse_count: int
    execution_candidate_count: int
    runtime_candidate_count: int
    enforcement_status: CandidateEnforcementStatusDTO = Field(default_factory=CandidateEnforcementStatusDTO)


class StrategyGroupCandidateSummaryResponse(BaseModel):
    items: list[StrategyGroupCandidateSummaryDTO]
    total: int


class StrategyGroupCandidatePreviewDTO(BaseModel):
    group_id: int
    group_name: str
    trade_date: str
    execution_candidate_count: int
    candidate_symbols: list[str] = Field(default_factory=list)
    pruning_reason_breakdown: dict[str, int] = Field(default_factory=dict)
    enforcement_status: CandidateEnforcementStatusDTO = Field(default_factory=CandidateEnforcementStatusDTO)
```

```python
@router.get("/candidate-summary", response_model=StrategyGroupCandidateSummaryResponse)
def get_candidate_summary(trade_date: str | None = None, db: Session = Depends(get_db)) -> StrategyGroupCandidateSummaryResponse:
    groups = StrategyGroupService(db).list_groups()
    service = StrategyGroupCandidateService(db)
    date_value = trade_date or datetime.now(tz=ZoneInfo("Asia/Shanghai")).date().isoformat()
    items = service.build_candidate_summary(groups=groups, trade_date=date_value)
    return StrategyGroupCandidateSummaryResponse(items=items, total=len(items))


@router.get("/{group_id}/execution-candidates/preview", response_model=StrategyGroupCandidatePreviewDTO)
def get_group_candidate_preview(group_id: int, trade_date: str | None = None, db: Session = Depends(get_db)) -> StrategyGroupCandidatePreviewDTO:
    group = StrategyGroupService(db).get_group(group_id)
    service = StrategyGroupCandidateService(db)
    date_value = trade_date or datetime.now(tz=ZoneInfo("Asia/Shanghai")).date().isoformat()
    return StrategyGroupCandidatePreviewDTO(**service.build_group_preview(group=group, trade_date=date_value))
```

- [ ] **Step 6: 回归运行测试**

Run: `pytest tests/services/test_strategy_group_candidate_service.py tests/services/test_backtest_universe_alignment.py -q`

Expected: PASS，且新服务明确把“未执行过滤项”暴露到返回结构。

- [ ] **Step 7: Commit**

```bash
git add app/services/strategy_group_candidate_service.py app/schemas/strategy.py app/api/strategy_groups.py tests/services/test_strategy_group_candidate_service.py
git commit -m "feat: add phase-a strategy group candidate summary"
```

### Task 3: 给模拟交易详情补 runtime candidate 快照

**Files:**
- Modify: `app/schemas/paper_trading.py:39-45`
- Modify: `app/services/paper_trading_service.py:897-1074`
- Modify: `app/api/paper_trading.py:169-182`
- Test: `tests/services/test_paper_trading_runtime_candidate_snapshot.py`

- [ ] **Step 1: 写失败测试，确保会话详情能拿到 `current_positions + execution_candidate_count`**

```python
from types import SimpleNamespace

from app.services.paper_trading_service import PaperTradingService


class StubCandidateService:
    def build_group_preview(self, *, group, trade_date: str, base_symbols=None):
        return {
            "group_id": group.id,
            "group_name": group.name,
            "trade_date": trade_date,
            "candidate_symbols": ["600000", "000001"],
            "execution_candidate_count": 2,
            "pruning_reason_breakdown": {},
            "enforcement_status": {"executed": ["boards"], "pending": ["min_market_cap"]},
        }


def test_build_runtime_candidate_snapshot_should_union_positions_and_candidates(monkeypatch) -> None:
    service = PaperTradingService(db=None)
    session = SimpleNamespace(id=11, group_id=2, input_manifest={})
    group = SimpleNamespace(id=2, name="均衡型主策略组", selection_filters={})

    monkeypatch.setattr(service, "_get_session", lambda _sid: session)
    monkeypatch.setattr(service, "_materialize_frozen_group", lambda _session: group)
    monkeypatch.setattr(service, "_load_local_positions", lambda _sid: {"600000": object(), "002001": object()})
    monkeypatch.setattr(service, "_build_candidate_service", lambda: StubCandidateService())

    snapshot = service.build_runtime_candidate_snapshot(session_id=11, trade_date="2026-04-15")

    assert snapshot["position_count"] == 2
    assert snapshot["execution_candidate_count"] == 2
    assert snapshot["runtime_candidate_count"] == 3
```

- [ ] **Step 2: 运行测试，确认当前 helper 不存在**

Run: `pytest tests/services/test_paper_trading_runtime_candidate_snapshot.py -q`

Expected: FAIL，提示 `build_runtime_candidate_snapshot` 或 `_build_candidate_service` 缺失。

- [ ] **Step 3: 在 `PaperTradingService` 增加 runtime candidate helper，并在 detail DTO 中暴露**

```python
class PaperTradingSessionDetailDTO(PaperTradingSessionDTO):
    group_snapshot: dict = Field(default_factory=dict)
    strategy_fingerprints: dict = Field(default_factory=dict)
    provider_manifest: dict = Field(default_factory=dict)
    action_policy_snapshot: dict = Field(default_factory=dict)
    input_manifest: dict = Field(default_factory=dict)
    runtime_candidate_snapshot: dict = Field(default_factory=dict)
```

```python
def _build_candidate_service(self):
    from app.services.strategy_group_candidate_service import StrategyGroupCandidateService

    return StrategyGroupCandidateService(self.db, provider=self.provider)


def build_runtime_candidate_snapshot(self, session_id: int, trade_date: str | None = None) -> dict[str, Any]:
    session = self._get_session(session_id)
    group = self._materialize_frozen_group(session)
    date_value = trade_date or datetime.now(tz=ZoneInfo("Asia/Shanghai")).date().isoformat()
    preview = self._build_candidate_service().build_group_preview(group=group, trade_date=date_value)
    positions = self._load_local_positions(session_id)
    runtime_symbols = sorted(set(preview["candidate_symbols"]) | set(positions.keys()))
    return {
        "trade_date": date_value,
        "position_count": len(positions),
        "execution_candidate_count": preview["execution_candidate_count"],
        "runtime_candidate_count": len(runtime_symbols),
        "runtime_symbols": runtime_symbols,
        "degraded": False,
        "enforcement_status": preview.get("enforcement_status", {}),
    }
```

- [ ] **Step 4: 在 `paper_trading.py:get_session()` 把 snapshot 挂到详情响应**

```python
@router.get("/sessions/{session_id}", response_model=PaperTradingSessionDetailDTO)
def get_session(session_id: int, db: Session = Depends(get_db)) -> PaperTradingSessionDetailDTO:
    service = PaperTradingService(db)
    session = service.get_session(session_id)
    payload = session.__dict__.copy()
    payload["runtime_candidate_snapshot"] = service.build_runtime_candidate_snapshot(session_id)
    return PaperTradingSessionDetailDTO.model_validate(payload)
```

- [ ] **Step 5: 回归运行测试**

Run: `pytest tests/services/test_paper_trading_runtime_candidate_snapshot.py -q`

Expected: PASS，runtime candidate 统计字段齐全。

- [ ] **Step 6: Commit**

```bash
git add app/schemas/paper_trading.py app/services/paper_trading_service.py app/api/paper_trading.py tests/services/test_paper_trading_runtime_candidate_snapshot.py
git commit -m "feat: expose paper trading runtime candidate snapshot"
```

### Task 4: 前端接入回测限制与候选池统计展示

**Files:**
- Modify: `app/static/index.html:572-607, 682-754, 855-892`
- Modify: `app/static/app.js:2309-2494, 2834-2892, 1430-1466`
- Modify: `app/static/styles.css:1422-1515`

- [ ] **Step 1: 在 HTML 增加三处挂载节点**

```html
<!-- 回测对话框：放在 bt-universe-section 顶部 -->
<div class="bt-constraint-banner" id="bt-constraint-banner">
  <strong>回测限制</strong>
  <small>仅支持沪深主板自选股票；最多 5 只；区间必须在最近 3 个月内且最多 15 个交易日。</small>
</div>

<!-- 策略组详情抽屉：放在 group-detail-params 后面 -->
<div class="detail-section-header">
  <div><p class="section-kicker">候选池统计</p><h4>Phase A 预筛结果</h4></div>
</div>
<div class="metric-grid metric-grid--three" id="group-detail-candidate-summary"></div>
<div class="table-wrap">
  <table class="events-table">
    <thead><tr><th>候选股票</th><th>状态</th></tr></thead>
    <tbody id="group-detail-candidate-symbols"><tr><td class="empty-row" colspan="2">加载中…</td></tr></tbody>
  </table>
</div>

<!-- 模拟交易详情抽屉：放在 pt-detail-kpis 后面 -->
<div class="detail-section-header" style="margin-top:16px">
  <div><p class="section-kicker">运行候选池</p><h4>当前执行范围</h4></div>
</div>
<div class="metric-grid metric-grid--four" id="pt-runtime-candidate-kpis"></div>
```

- [ ] **Step 2: 在 `app.js` 中增加回测前端预校验，禁止错误请求直接发到后端**

```javascript
function validateBacktestDialogInput(startDate, endDate, stocks) {
	if (stocks.length === 0) {
		throw new Error("请至少选择 1 只沪深主板股票");
	}
	if (stocks.length > 5) {
		throw new Error("回测最多只能选择 5 只股票");
	}
	const now = new Date();
	const floor = new Date(now.getFullYear(), now.getMonth() - 3, now.getDate());
	const start = new Date(`${startDate}T00:00:00`);
	const end = new Date(`${endDate}T00:00:00`);
	if (start < floor || end < floor) {
		throw new Error("回测时间必须限制在最近 3 个月内");
	}
	const estimatedDays = estimateTotalDays(startDate, endDate, 0);
	if (estimatedDays > 21) {
		throw new Error("回测区间过长，请缩短到 15 个交易日以内");
	}
}


function buildBacktestUniversePayload() {
	const stocks = state.backtestSelectedStocks.map((item) => item.code);
	validateBacktestDialogInput(
		document.getElementById("bt-start-date").value,
		document.getElementById("bt-end-date").value,
		stocks,
	);
	return { scope: "custom", boards: [], stocks };
}
```

- [ ] **Step 3: 在策略组详情页拉取 preview 并渲染统计 / enforcement 状态**

```javascript
async function renderGroupCandidatePreview(groupId) {
	const detail = await API.get(`/strategy-groups/${groupId}/execution-candidates/preview`);
	document.getElementById("group-detail-candidate-summary").innerHTML = `
		<div class="metric-box"><span>基础粗筛</span><strong>${fmt(detail.base_coarse_count ?? detail.execution_candidate_count)}</strong></div>
		<div class="metric-box"><span>执行候选</span><strong>${fmt(detail.execution_candidate_count)}</strong></div>
		<div class="metric-box"><span>待补齐项</span><strong>${(detail.enforcement_status?.pending || []).length}</strong><small>${(detail.enforcement_status?.pending || []).join(" / ") || "-"}</small></div>
	`;
	const rows = (detail.candidate_symbols || []).slice(0, 20).map(
		(symbol) => `<tr><td class="mono">${symbol}</td><td>纳入 Phase A 候选</td></tr>`,
	);
	document.getElementById("group-detail-candidate-symbols").innerHTML = rows.length
		? rows.join("")
		: '<tr><td class="empty-row" colspan="2">今日无候选股票</td></tr>';
}
```

把 `showGroupDetail(groupId)` 末尾补一行：

```javascript
		await renderGroupCandidatePreview(groupId);
```

- [ ] **Step 4: 在模拟交易详情页渲染 runtime candidate snapshot**

```javascript
function renderRuntimeCandidateSnapshot(snapshot = {}) {
	const el = document.getElementById("pt-runtime-candidate-kpis");
	if (!el) return;
	el.innerHTML = `
		<div class="metric-box"><span>当前持仓数</span><strong>${fmt(snapshot.position_count, "-")}</strong></div>
		<div class="metric-box"><span>执行候选数</span><strong>${fmt(snapshot.execution_candidate_count, "-")}</strong></div>
		<div class="metric-box"><span>运行候选数</span><strong>${fmt(snapshot.runtime_candidate_count, "-")}</strong></div>
		<div class="metric-box"><span>降级状态</span><strong>${snapshot.degraded ? "已降级" : "正常"}</strong><small>${(snapshot.enforcement_status?.pending || []).join(" / ") || "无待补齐项"}</small></div>
	`;
}


async function showSessionDetail(sessionId) {
	// ...保留原有请求
	renderRuntimeCandidateSnapshot(detail.runtime_candidate_snapshot || {});
	// ...保留原有表格和图表渲染
}
```

- [ ] **Step 5: 在样式表补提示块和统计卡片样式**

```css
.bt-constraint-banner {
	display: grid;
	gap: 4px;
	padding: 10px 12px;
	border-radius: var(--radius-sm);
	border: 1px solid rgba(59, 130, 246, 0.24);
	background: rgba(59, 130, 246, 0.08);
	color: var(--text-secondary);
	font-size: 12px;
}

.candidate-symbol-list .mono,
#group-detail-candidate-symbols .mono {
	font-family: var(--font-mono);
}

#pt-runtime-candidate-kpis .metric-box small,
#group-detail-candidate-summary .metric-box small {
	line-height: 1.4;
	white-space: normal;
}
```

- [ ] **Step 6: 本地手工验收静态页面交互**

Run: `python -m http.server 8000`

Expected:

- 回测对话框显示限制提示。
- 选股超过 5 只会在前端直接报错。
- 策略组详情能看到候选池统计块。
- 模拟交易详情能看到 runtime candidate 统计块。

- [ ] **Step 7: Commit**

```bash
git add app/static/index.html app/static/app.js app/static/styles.css
git commit -m "feat: surface candidate summary in console ui"
```

### Task 5: 联调与收口

**Files:**
- Modify: `app/api/strategy_groups.py`
- Modify: `app/static/app.js`
- Test: 已有与新增测试文件

- [ ] **Step 1: 跑后端测试子集，确认 Phase A 主链路没有回归**

Run: `pytest tests/services/test_backtest_universe_alignment.py tests/services/test_backtest_request_constraints.py tests/services/test_strategy_group_candidate_service.py tests/services/test_paper_trading_runtime_candidate_snapshot.py -q`

Expected: PASS。

- [ ] **Step 2: 手工 smoke API**

Run:

```bash
curl "http://127.0.0.1:8000/api/strategy-groups/candidate-summary" && \
curl "http://127.0.0.1:8000/api/strategy-groups/2/execution-candidates/preview" && \
curl "http://127.0.0.1:8000/api/paper-trading/sessions/1"
```

Expected:

- 第一个接口返回 3 个策略组 summary。
- 第二个接口返回 `candidate_symbols` 和 `enforcement_status`。
- 第三个接口返回 `runtime_candidate_snapshot`。

- [ ] **Step 3: 做一次最小代码整理，确保 Phase A / pending 状态文案一致**

```python
PENDING_FILTER_KEYS = [
    "min_market_cap",
    "exclude_new_listing_days_lt",
    "northbound_presence",
    "dragon_tiger_presence",
    "announcement_presence",
]
```

把这组常量统一放在 `app/services/strategy_group_candidate_service.py` 顶部，避免后端和前端出现不同说法。

- [ ] **Step 4: Commit**

```bash
git add app/api/strategy_groups.py app/services/strategy_group_candidate_service.py app/static/app.js tests/services/
git commit -m "chore: align phase-a candidate summary wording"
```

## Self-Review

### Spec coverage

- 回测最多 5 只 / 最近 3 个月 / 最多 15 个交易日：Task 1
- 模拟盘全主板口径下的候选池统计：Task 2 + Task 3
- 北向 / 龙虎榜 / 公告不进入第一阶段 execution prefilter：Task 2 的 `pending` / `enforcement_status`
- 前端调用新接口并合理落位：Task 4

### Placeholder scan

- 没有 `TODO` / `TBD`
- 所有新增接口、文件和命令已给出明确路径
- 所有测试命令为可执行的单文件或小范围 pytest 命令

### Type consistency

- 策略组候选统计统一使用：`base_coarse_count` / `execution_candidate_count` / `runtime_candidate_count`
- 模拟交易详情统一使用：`runtime_candidate_snapshot`
- 策略组预览统一使用：`enforcement_status`

## Execution Handoff

Plan complete and saved to `docs/superpowers/plans/2026-04-15-phase-a-backtest-paper-universe-prefilter.md`.

Two execution options:

**1. Subagent-Driven (recommended)** - 我按任务逐个派子代理执行，再逐段 review

**2. Inline Execution** - 我在当前会话里按任务顺序直接实现

你选哪种方式，我就继续执行。
