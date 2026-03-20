# A股程序化交易足迹识别与策略化研究平台 MVP Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 基于已批准的 MVP 设计，搭建一个可供量化研究员演示的最小研究闭环：历史 L2 数据导入、事件生成、基线评分、LOB 实验评分、事件中心工作台、准实时回放与最小统计验证。

**Architecture:** 采用 Python 后端 + React 前端 + PostgreSQL。后端负责数据导入、事件服务、基线模型、LOB 实验轨、回放与验证接口；前端负责事件中心、事件详情、回放页和统计验证页；数据库只承载 MVP 所需最小实体与结果索引，优先保证研究闭环可用，再逐步扩展平台能力。

**Tech Stack:** FastAPI, SQLAlchemy, PostgreSQL, Pydantic, React, Vite, TypeScript, TanStack Query, React Router

---

## 首版固定实现契约

- 输入数据格式固定为 **CSV**。
- 首版只支持最小 **L2 快照**口径，必需列为：`ts, symbol, bid_px_1, bid_vol_1, ask_px_1, ask_vol_1, last_px, last_vol`。
- `ts` 固定为**毫秒时间戳**。
- 导入时先合并多 CSV/目录输入，再按 `symbol + ts` 升序排序后处理。
- `window_size=120` 固定表示 **120 秒窗口**。
- 切窗策略固定为 **tumbling window**，窗口**不重叠**。
- 所有 symbol 按**自然时钟整分段**切窗，并统一按半开区间展示，例如 `09:30:00 - 09:32:00` 表示 `[start_ts, end_ts)`，再汇入全局 replay 时间线。
- replay 每个 tick 固定推进 **120 秒**，`updated_event_ids` 仅表示同一事件实例在新 tick 中状态刷新。
- 窗口边界采用左闭右开：`[start_ts, end_ts)`。
- MVP 首批 `event_type` 固定为：`book_flicker`, `imbalance_spike`, `trade_intensity_spike`。
- 首版最小特征固定为：`spread_jump`, `book_imbalance`, `trade_intensity`。
- 3 个特征计算口径固定为：
  - `spread_jump = 窗口末价差 - 窗口初价差`
  - `book_imbalance = (bid_vol_1 - ask_vol_1) / (bid_vol_1 + ask_vol_1 + 1e-6)`，取窗口均值
  - `trade_intensity = 窗口内成交量 / 120秒`，其中 `成交量 = Σ last_vol`
- 候选触发先按简单阈值规则生成，再交给 baseline 主轨打分与确定最终 `event_type`。
- 3 类候选事件触发阈值固定为：
  - `book_flicker`: `abs(spread_jump) >= 2 * 最小价位`
  - `imbalance_spike`: `abs(book_imbalance) >= 0.6`
  - `trade_intensity_spike`: `trade_intensity >= 过去5窗均值 * 2`
- `sector` 来源固定为静态 `symbol -> sector` 映射文件；若缺失则置空，但页面仍可用。
- 单事件 replay 只保留状态式接口：`POST /api/events/{id}/replay/start`、`GET /api/events/{id}/replay/next`、`POST /api/events/{id}/replay/reset`。
- 最终落库 `event_type` 由**基线主轨**决定；`severity = baseline_score`。
- `baseline_score` 不可用时，`baseline_status = "unavailable"`，事件仍允许展示，但不进入正式验证结果。
- 当 `baseline_status = "unavailable"` 时，`event_type` 回退到候选触发类型，`severity` 允许为 `null`。
- 前端列表排序时，`severity = null` 的事件排最后；严重度筛选默认排除 `null`。
- replay 状态采用**单会话**模型，并使用显式 `start / next / reset / resume` 接口。
- 单事件回放接口按 **tick** 拉取，与全局 replay 保持同一节奏。
- `weak_label_hit` 与 `data_quality_status` 持久化在 `event_instances` 上，作为验证口径的 source-of-truth。
- `weak_label_hit` 固定为：候选阈值命中且最终 `event_type` 与该候选类型一致时记为 `true`。
- `data_quality_status` 枚举固定为：`ok | bad_tick | missing_column | sparse_window`。
- `missing_column`：缺任一必需列；`bad_tick`：价格或数量小于等于 0；`sparse_window`：窗口内记录数 < 10。
- `missing_column` 发生时整文件失败并跳过该文件，不生成任何 window / event_instance；validation 与 replay 自动排除该文件。
- `bad_tick` 与 `sparse_window` 窗口仍允许产出事件并展示，但默认排除出 validation。
- 尾部不足 120 秒的残缺窗口直接丢弃，不入库。
- `pipeline_runner` 是唯一主链路入口；`run_ingest.py` 只是对它的脚本封装。
- `最小价位` 固定取 `0.01`。
- `过去5窗均值` 在历史不足 5 窗时，使用当前可用历史窗口均值；若无历史窗口，则该窗口不触发 `trade_intensity_spike`。
- `EventDetail` 固定包含：`top_features`, `baseline_status`, `lob_status`，其中 `top_features` 统一为 `[{"name": str, "value": float}]`。
- `ReplayTick` 固定包含：`ts`, `checkpoint_id`, `new_event_ids`, `updated_event_ids`, `has_more`。
- `ValidationSummary.comparison_metrics` 固定至少包含：`precision_proxy`, `event_density`, `avg_baseline_score`。
- `precision_proxy = 命中弱标签事件数 / 基线可评分事件数`。
- `event_density = 事件数 / 小时`。
- `avg_baseline_score = 基线分均值`。
- `baseline_event_count = 基线可评分事件数`。
- `filtered_event_count = 通过当前筛选条件后的事件数`。
- 坏档或异常区间**不进入正式验证结果**。
- `/api/events` 固定返回 `{items, total}`，不返回裸数组。
- 事件列表查询固定支持：`severity_max`、`sort_order`、`limit`、`offset`。
- `/api/validation/summary` 固定支持 `severity_max`。
- validation 正式统计固定只纳入 `baseline_status != "unavailable"` 且 `data_quality_status == "ok"` 的事件。
- `REPLAY_DATA_PATH` 固定指向已入库事件结果对应的数据源定位信息；MVP replay 基于已入库 `event_instances` 结果按时间推进，不在 replay 时重跑原始 CSV。
- 全局 replay 使用单会话状态接口：`POST /api/replay/start`、`GET /api/replay/next`、`POST /api/replay/reset`、`POST /api/replay/resume`。
- 单事件 replay 使用独立状态接口：`POST /api/events/{id}/replay/start`、`GET /api/events/{id}/replay/next`、`POST /api/events/{id}/replay/reset`。
- `/replay/start` 返回 `{checkpoint_id, current_ts}`；`/replay/reset` 返回 `{checkpoint_id: null}`；`/replay/resume` 返回 `{checkpoint_id, current_ts}`。
- MVP 口径下 `updated_event_ids` 允许固定为空数组，只要求稳定产生 `new_event_ids`。
- replay 返回的事件 ID 固定对应已入库的 `event_instances.id`，不使用会话内临时 ID。
- API 时间字符串统一使用格式：`yyyy-MM-dd HH:mm:ss`。
- baseline artifact JSON 最小 schema 固定包含：`feature_weights`, `score_bias`, `event_type_rules`。
- `event_type_rules` 固定结构为：`[{"event_type": str, "min_score": float}]`，按数组顺序匹配第一个满足条件的事件类型。
- baseline artifact fallback 顺序固定为：先尝试读取 artifact；失败则退到规则/固定权重模式；最终仍需产出可加载 artifact 文件。
- sector mapping 文件固定为 CSV，字段为：`symbol,sector`。
- 输入解析、数据库存储、API 输出、前端筛选统一使用 `Asia/Shanghai` 时区。

## 文件结构

### 后端

- Create: `backend/app/main.py` — FastAPI 入口
- Create: `backend/app/core/config.py` — 配置读取
- Create: `backend/app/db/base.py` — SQLAlchemy base 与 session
- Create: `backend/app/db/models.py` — MVP 核心表模型
- Create: `backend/app/schemas/events.py` — 事件相关 schema
- Create: `backend/app/schemas/replay.py` — 回放相关 schema
- Create: `backend/app/schemas/validation.py` — 验证页 schema
- Create: `backend/app/services/data_ingest.py` — 历史数据导入与标准化
- Create: `backend/app/services/pipeline_runner.py` — 导入、特征、评分、入库串联入口
- Create: `backend/app/services/feature_pipeline.py` — 特征与弱标签
- Create: `backend/app/services/baseline_model.py` — 基线评分与解释
- Create: `backend/app/services/lob_model.py` — LOB 实验轨封装
- Create: `backend/app/services/event_service.py` — 事件实例查询与详情
- Create: `backend/app/services/replay_service.py` — 准实时回放
- Create: `backend/app/services/validation_service.py` — 最小统计验证
- Create: `backend/app/api/events.py` — 事件中心与详情接口
- Create: `backend/app/api/replay.py` — 回放接口
- Create: `backend/app/api/validation.py` — 统计验证接口
- Create: `backend/app/api/router.py` — 路由聚合
- Create: `backend/app/scripts/init_db.py` — 初始化建表脚本
- Create: `backend/app/scripts/run_ingest.py` — 最小导入触发脚本

### 前端

- Create: `frontend/src/main.tsx` — React 入口
- Create: `frontend/src/App.tsx` — 路由壳层
- Create: `frontend/src/lib/api.ts` — API client
- Create: `frontend/src/types/events.ts` — 事件类型定义
- Create: `frontend/src/types/replay.ts` — 回放类型定义
- Create: `frontend/src/types/validation.ts` — 验证类型定义
- Create: `frontend/src/pages/EventCenterPage.tsx` — 事件中心首页
- Create: `frontend/src/pages/EventDetailPage.tsx` — 事件详情页
- Create: `frontend/src/pages/ReplayPage.tsx` — 准实时回放页
- Create: `frontend/src/pages/ValidationPage.tsx` — 统计验证页
- Create: `frontend/src/components/event-center/EventFilterPanel.tsx` — 筛选面板
- Create: `frontend/src/components/event-center/EventTable.tsx` — 事件实例列表
- Create: `frontend/src/components/event-detail/EventSummary.tsx` — 事件摘要
- Create: `frontend/src/components/event-detail/ModelComparePanel.tsx` — 双模型对比面板
- Create: `frontend/src/components/event-detail/FeatureExplainPanel.tsx` — 基线解释面板
- Create: `frontend/src/components/event-detail/EventReplayPanel.tsx` — 单事件回放面板
- Create: `frontend/src/components/replay/ReplayTimeline.tsx` — 回放时间轴
- Create: `frontend/src/components/validation/ValidationSummary.tsx` — 验证摘要卡

### 基础工程文件

- Create: `backend/pyproject.toml` — Python 依赖
- Create: `frontend/package.json` — 前端依赖
- Create: `frontend/tsconfig.json`
- Create: `frontend/vite.config.ts`
- Create: `.env.example` — 必要环境变量模板

`.env.example` 至少包含：`DATABASE_URL`, `BASELINE_ARTIFACT_PATH`, `LOB_ARTIFACT_PATH`, `REPLAY_DATA_PATH`, `SECTOR_MAPPING_PATH`

## 任务拆分

### Task 1: 初始化后端骨架与数据库基线

**Files:**
- Create: `backend/pyproject.toml`
- Create: `backend/app/main.py`
- Create: `backend/app/core/config.py`
- Create: `backend/app/db/base.py`
- Create: `backend/app/db/models.py`
- Create: `backend/app/scripts/init_db.py`

- [ ] **Step 1: 写后端依赖定义**

```toml
[project]
name = "quan-omission-seeker-backend"
version = "0.1.0"
dependencies = [
  "fastapi",
  "uvicorn",
  "sqlalchemy",
  "psycopg[binary]",
  "pydantic",
  "pydantic-settings"
]
```

- [ ] **Step 2: 写最小 FastAPI 应用入口**

```python
from fastapi import FastAPI

app = FastAPI(title="Quan Omission Seeker")

@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
```

- [ ] **Step 3: 写数据库配置和 session 工厂**

```python
from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

class Base(DeclarativeBase):
    pass

engine = create_engine(settings.database_url)
SessionLocal = sessionmaker(bind=engine)
```

- [ ] **Step 4: 定义 MVP 最小表结构**

```python
class EventInstance(Base):
    __tablename__ = "event_instances"
```

- [ ] **Step 5: 增加最小建表入口**

```python
from backend.app.db.base import Base, engine
from backend.app.db import models

def init_db() -> None:
    Base.metadata.create_all(bind=engine)
```

- [ ] **Step 6: 自检启动路径**

Run: `python -m uvicorn backend.app.main:app --reload`
Expected: 服务能启动，`/health` 返回 `{"status":"ok"}`

### Task 2: 定义事件域模型与接口契约

**Files:**
- Modify: `backend/app/db/models.py`
- Create: `backend/app/schemas/events.py`
- Create: `backend/app/api/events.py`
- Create: `backend/app/api/router.py`

- [ ] **Step 1: 定义事件类型与事件实例模型字段**

```python
class EventType(Base):
    __tablename__ = "event_types"

    id: Mapped[int]
    code: Mapped[str]
    label: Mapped[str]

class EventInstance(Base):
    __tablename__ = "event_instances"
    event_type: Mapped[str]
    symbol: Mapped[str]
    sector: Mapped[str | None]
    start_ts: Mapped[datetime]
    end_ts: Mapped[datetime]
    severity: Mapped[float | None]
    baseline_score: Mapped[float | None]
    lob_score: Mapped[float | None]
    baseline_status: Mapped[str]
    lob_status: Mapped[str | None]
    top_features: Mapped[list[dict[str, float | str]] | None]
    weak_label_hit: Mapped[bool]
    data_quality_status: Mapped[str]
```

- [ ] **Step 2: 定义事件列表与详情 schema**

```python
class EventListItem(BaseModel):
    id: int
    event_type: str
    symbol: str
    sector: str | None
    start_ts: str
    end_ts: str
    severity: float | None
    baseline_score: float | None
    lob_score: float | None
    baseline_status: str
    lob_status: str | None

class EventDetail(EventListItem):
    top_features: list[dict[str, float | str]]
    baseline_status: str
    lob_status: str | None

class EventQueryParams(BaseModel):
    event_type: str | None = None
    symbol: str | None = None
    sector: str | None = None
    severity_min: float | None = None
    start_ts: str | None = None
    end_ts: str | None = None
    sort_by: str | None = "start_ts"
    search: str | None = None
```

- [ ] **Step 2.1: 定死查询参数与搜索范围**

Expected: `sort_by` 仅允许 `start_ts` 或 `severity`；默认按 `start_ts desc`；`search` 仅搜索 `symbol` 与 `event_type`；“股票/板块”按两个独立过滤器实现

- [ ] **Step 3: 先写占位事件接口**

```python
@router.get("/events")
def list_events() -> list[EventListItem]:
    return []
```

- [ ] **Step 4: 聚合路由到主应用**

```python
api_router.include_router(events_router, prefix="/api")
```

- [ ] **Step 5: 手动验证接口契约**

Run: `python -m uvicorn backend.app.main:app --reload`
Expected: `/api/events` 可访问并返回空数组

### Task 3: 实现历史数据导入与标准化骨架

**Files:**
- Create: `backend/app/services/data_ingest.py`
- Create: `backend/app/services/pipeline_runner.py`
- Create: `backend/app/services/feature_pipeline.py`
- Create: `backend/app/scripts/run_ingest.py`

- [ ] **Step 1: 定义标准化后的窗口数据结构**

```python
class NormalizedWindow(BaseModel):
    symbol: str
    start_ts: datetime
    end_ts: datetime
    rows: list[dict]
```

- [ ] **Step 1.1: 固定首版输入契约**

Expected: 只接受 CSV；必需列为 `ts, symbol, bid_px_1, bid_vol_1, ask_px_1, ask_vol_1, last_px, last_vol`；按 `symbol + ts` 排序；`window_size=120` 表示 120 秒；窗口边界为 `[start_ts, end_ts)`

- [ ] **Step 1.2: 固定切窗与 replay 推进口径**

Expected: 切窗采用 tumbling window；窗口不重叠；replay 每 tick 推进 120 秒；MVP 下 `updated_event_ids` 允许恒为空数组

- [ ] **Step 1.3: 固定全局 replay 时间线对齐规则**

Expected: 所有 symbol 按自然时钟整分段切窗；多文件输入先合并，再按统一窗口时间线推进 replay

- [ ] **Step 2: 实现最小导入器接口**

```python
class DataIngestService:
    def load_file(self, path: str) -> list[dict]:
        ...
```

- [ ] **Step 3: 实现标准化与切窗占位逻辑**

```python
def build_windows(rows: list[dict], window_size: int) -> list[NormalizedWindow]:
    return []
```

- [ ] **Step 4: 定义特征与弱标签输出结构**

```python
class EventCandidate(BaseModel):
    event_type: str
    symbol: str
    sector: str | None
    start_ts: datetime
    end_ts: datetime
    feature_values: dict[str, float]
```

- [ ] **Step 4.1: 固定 MVP 事件类型与最小特征集**

Expected: 首批 `event_type` 仅为 `book_flicker`, `imbalance_spike`, `trade_intensity_spike`；最小特征仅为 `spread_jump`, `book_imbalance`, `trade_intensity`

- [ ] **Step 4.2: 固定候选触发规则口径**

Expected: 先按简单阈值规则生成事件候选，再交给 baseline 主轨打分与确定最终 `event_type`

- [ ] **Step 4.3: 固定多候选命中处理策略**

Expected: 同一 `symbol + window` 若命中多个候选阈值，允许生成多条 candidate；每条 candidate 各自携带单个 `event_type` 进入 baseline 主轨

- [ ] **Step 4.4: 固定同窗同类型 collision 规则**

Expected: 若多个 candidate 最终收敛到同一 `(symbol, start_ts, end_ts, event_type)`，则合并为一条事件实例，仅保留最高分结果

- [ ] **Step 5: 增加最小导入触发入口**

```python
def run_ingest(path: str) -> None:
    rows = ingest_service.load_file(path)
    windows = build_windows(rows, window_size=120)
```

- [ ] **Step 6: 将评分后的事件持久化入库并写明最小查询目标**

```python
def persist_events(scored_events: list[dict]) -> None:
    # upsert event_types
    # insert event_instances
    ...
```

Expected: `run_ingest` / `pipeline_runner` 完成后，`event_types` 与 `event_instances` 中有可查询数据

- [ ] **Step 6.1: 固定 sector 映射来源与缺失退化规则**

Expected: `sector` 从静态 `symbol -> sector` 映射文件读取；缺失时置空，但不阻断事件中心与详情页展示

- [ ] **Step 6.3: 固定数据质量判定规则**

Expected: `missing_column`、`bad_tick`、`sparse_window` 按固定阈值判定；尾部不足 120 秒窗口直接丢弃，不入库；`bad_tick`/`sparse_window` 事件可展示但默认不进入 validation

- [ ] **Step 6.4: 固定缺列文件处理策略**

Expected: 缺任一必需列的文件整文件失败并跳过，不生成 window / 事件；并从 replay / validation 数据源中排除

- [ ] **Step 6.2: 定死主链路入口职责**

Expected: `pipeline_runner` 负责“导入 → 标准化 → 候选 → 双轨评分 → 入库”全链路；`run_ingest.py` 仅作为脚本封装入口

- [ ] **Step 7: 用样例输入做一次端到端手动走通**

Expected: 原始数据能进入“标准化 → 切窗 → 事件候选 → 双轨评分 → 入库”，并可被 `/api/events` 查询到

### Task 4: 实现基线模型主轨

**Files:**
- Create: `backend/app/services/baseline_model.py`
- Modify: `backend/app/services/feature_pipeline.py`

- [ ] **Step 1: 定义基线模型输入输出协议**

```python
class BaselineScoreResult(BaseModel):
    score: float
    suggested_event_type: str | None
    top_features: list[dict[str, float | str]]
```

- [ ] **Step 1.1: 定死事件字段最终语义**

Expected: 最终 `event_type` 采用基线主轨输出；`severity = baseline_score`；若 `baseline_score` 不可用，则 `baseline_status = "unavailable"` 且该事件不进入正式验证结果

- [ ] **Step 1.3: 固定 baseline 不可用时的回退规则**

Expected: `baseline_status = "unavailable"` 时，`event_type` 回退到候选触发类型；`severity = null`；前端排序排最后、严重度筛选默认排除

- [ ] **Step 1.5: 固定 artifact 规则匹配结构**

Expected: `event_type_rules` 采用 `[{event_type, min_score}]` 结构，并按数组顺序匹配第一个满足 `score >= min_score` 的规则

- [ ] **Step 1.2: 固定 baseline artifact 位置与加载退化**

Expected: baseline artifact 默认从 `BASELINE_ARTIFACT_PATH` 读取；若不存在，则退化到规则 / 固定权重模式并保持 `load_artifact()` 可用

- [ ] **Step 1.4: 固定基线评分与解释规则**

Expected: `score = sigmoid(sum(feature_value * weight) + score_bias)`；按绝对贡献排序取前 3 个特征组成 `top_features`；`suggested_event_type` 为空或非法时回退到候选 `event_type`

- [ ] **Step 2: 写最小可解释评分器**

```python
class BaselineModelService:
    def load_artifact(self, artifact_path: str | None = None) -> None:
        ...

    def score(self, candidate: EventCandidate) -> BaselineScoreResult:
        return BaselineScoreResult(score=0.0, suggested_event_type=None, top_features=[])
```

- [ ] **Step 3: 明确 MVP 简化训练口径并产出可加载产物**

Expected: 首版允许用规则 / 固定权重 / 轻量可解释模型拟合作为训练替代，但必须形成可加载产物供评分服务使用

- [ ] **Step 4: 将基线输出接入事件候选链路**

```python
scored = baseline_model.score(candidate)
```

- [ ] **Step 5: 确保事件实例包含解释字段与基线状态**

Expected: 事件详情可拿到 `top_features`，基线失败时可标记 `baseline_status="unavailable"`

- [ ] **Step 6: 手动验证主轨最小闭环**

Expected: 事件候选可变成带 baseline 分与解释的事件实例

### Task 5: 实现 LOB 实验轨与可降级策略

**Files:**
- Create: `backend/app/services/lob_model.py`
- Modify: `backend/app/services/feature_pipeline.py`

- [ ] **Step 1: 定义 LOB 轨输出协议**

```python
class LobScoreResult(BaseModel):
    score: float | None
    status: Literal["ready", "degraded", "failed"]
    message: str | None
```

- [ ] **Step 2: 写实验轨封装器**

```python
class LobModelService:
    def score(self, window: NormalizedWindow) -> LobScoreResult:
        return LobScoreResult(score=None, status="degraded", message="not configured")
```

- [ ] **Step 3: 将实验轨结果并入事件实例**

Expected: 事件实例可带 `lob_score` 与 `lob_status`

- [ ] **Step 4: 明确失败不阻断主流程**

Expected: LOB 报错时基线轨事件仍可生成

- [ ] **Step 5: 手动验证降级行为**

Expected: LOB 失败时接口仍返回事件，且附带降级状态

### Task 6: 实现事件服务与查询接口

**Files:**
- Create: `backend/app/services/event_service.py`
- Modify: `backend/app/api/events.py`
- Modify: `backend/app/schemas/events.py`

- [ ] **Step 1: 定义查询过滤参数**

```python
class EventQueryParams(BaseModel):
    event_type: str | None = None
    symbol: str | None = None
    sector: str | None = None
    severity_min: float | None = None
    start_ts: datetime | None = None
    end_ts: datetime | None = None
```

- [ ] **Step 2: 实现事件列表查询服务**

```python
def list_events(self, params: EventQueryParams) -> list[EventListItem]:
    ...
```

- [ ] **Step 3: 实现排序与搜索参数**

```python
class EventQueryParams(BaseModel):
    sort_by: str | None = "start_ts"
    search: str | None = None
```

- [ ] **Step 4: 实现事件详情查询服务**

```python
def get_event_detail(self, event_id: int) -> EventDetail:
    ...
```

- [ ] **Step 5: 将列表与详情接口接到 API**

Expected: `/api/events` 与 `/api/events/{id}` 可用

- [ ] **Step 6: 手动验证四类筛选维度、排序与搜索**

Expected: 事件类型、股票/板块、严重度、时间范围均可过滤，且支持排序与搜索

### Task 7: 实现准实时回放接口

**Files:**
- Create: `backend/app/services/replay_service.py`
- Create: `backend/app/schemas/replay.py`
- Create: `backend/app/api/replay.py`

- [ ] **Step 1: 定义回放状态与时间点 schema**

```python
class ReplayTick(BaseModel):
    ts: str
    checkpoint_id: str
    new_event_ids: list[int]
    updated_event_ids: list[int]
```

- [ ] **Step 1.1: 增加单事件回放接口契约**

```python
@router.post("/events/{event_id}/replay/start")
def start_event_replay(event_id: int) -> dict: ...

@router.get("/events/{event_id}/replay/next")
def get_event_replay_next(event_id: int) -> ReplayTick:
    ...

@router.post("/events/{event_id}/replay/reset")
def reset_event_replay(event_id: int) -> dict: ...
```

Expected: 单事件回放通过独立状态接口提供，不与全局回放页共享 checkpoint 或会话状态

- [ ] **Step 1.2: 固定 replay 状态机契约**

```python
@router.post("/replay/start")
def start_replay() -> dict: ...

@router.post("/replay/reset")
def reset_replay() -> dict: ...

@router.post("/replay/resume")
def resume_replay(checkpoint_id: str) -> dict: ...
```

Expected: replay 为单会话状态；显式支持 start / next / reset / resume；`checkpoint_id` 用于恢复会话进度

- [ ] **Step 1.3: 固定 updated_event_ids 的 MVP 口径**

Expected: 在当前 tumbling window + 120 秒 tick 方案下，`updated_event_ids` 允许恒为空数组；MVP 只要求稳定产生 `new_event_ids`

- [ ] **Step 1.4: 固定单事件 replay 与全局 replay 的关系**

Expected: 单事件 replay 不共享全局 checkpoint；按事件维度独立 start / next / reset，返回体与全局 replay 的 `start/reset` 保持同结构

- [ ] **Step 1.5: 固定 replay 事件 ID 语义**

Expected: `ReplayTick.new_event_ids` 仅返回已持久化的 `event_instances.id`；当前 MVP 不引入会话内临时事件 ID

- [ ] **Step 2: 实现回放会话服务**

```python
class ReplayService:
    def next_tick(self) -> ReplayTick:
        ...
```

- [ ] **Step 3: 明确回放必须复用离线主链路**

Expected: 回放输入窗口必须复用“标准化 → 特征/弱标签 → 基线评分 → LOB 评分 → 事件刷新”同一条链路，不能单独造演示数据流

- [ ] **Step 4: 实现回放接口**

```python
@router.get("/replay/next")
def next_replay_tick() -> ReplayTick:
    ...
```

- [ ] **Step 5: 加入检查点恢复字段**

Expected: 回放状态可描述最近 checkpoint

- [ ] **Step 6: 手动验证回放推进**

Expected: 多次调用接口时能得到递进时间点与事件刷新结果

### Task 8: 实现最小统计验证接口

**Files:**
- Create: `backend/app/services/validation_service.py`
- Create: `backend/app/schemas/validation.py`
- Create: `backend/app/api/validation.py`

- [ ] **Step 1: 定义验证结果 schema**

```python
class ValidationSummary(BaseModel):
    baseline_event_count: int
    filtered_event_count: int
    lob_available: bool
    comparison_metrics: dict[str, float]
```

- [ ] **Step 1.1: 固定验证指标 key 与异常区间口径**

Expected: `comparison_metrics` 至少包含 `precision_proxy`, `event_density`, `avg_baseline_score`；坏档/异常区间不进入正式验证结果

- [ ] **Step 1.2: 固定验证统计口径**

Expected: `precision_proxy = 命中弱标签事件数 / 基线可评分事件数`；`event_density = 事件数 / 小时`；`avg_baseline_score = 基线分均值`；`baseline_event_count = 基线可评分事件数`；`filtered_event_count = 通过当前筛选条件后的事件数`

- [ ] **Step 1.3: 固定验证 source-of-truth 字段**

Expected: `weak_label_hit` 与 `data_quality_status` 在导入/评分阶段落到 `event_instances`；验证页直接基于这两个字段统计并剔除坏档/异常区间

- [ ] **Step 1.4: 固定验证口径与筛选来源**

Expected: `filtered_event_count` 与 `comparison_metrics` 基于 `/api/validation/summary` 的过滤入参计算；`weak_label_hit` 仅在候选阈值命中且最终类型一致时记为 true，避免统计失真

- [ ] **Step 2: 实现最小统计比较服务**

```python
def summarize(self) -> ValidationSummary:
    ...
```

- [ ] **Step 3: 暴露验证接口**

Expected: `/api/validation/summary` 返回最小统计摘要

- [ ] **Step 3.1: 固定验证接口过滤入参**

Expected: `/api/validation/summary` 复用事件筛选参数子集：`event_type`, `symbol`, `sector`, `severity_min`, `start_ts`, `end_ts`

- [ ] **Step 4: 统一基线轨与 LOB 轨展示字段**

Expected: 验证页可安全显示 LOB 可用/不可用状态

- [ ] **Step 5: 手动验证接口输出稳定**

Expected: 即使 LOB 缺失，验证摘要仍可用

### Task 9: 初始化前端骨架与路由

**Files:**
- Create: `frontend/package.json`
- Create: `frontend/tsconfig.json`
- Create: `frontend/vite.config.ts`
- Create: `frontend/src/main.tsx`
- Create: `frontend/src/App.tsx`

- [ ] **Step 1: 写前端依赖定义**

```json
{
  "dependencies": {
    "react": "latest",
    "react-dom": "latest",
    "react-router-dom": "latest",
    "@tanstack/react-query": "latest"
  },
  "devDependencies": {
    "vite": "latest",
    "typescript": "latest",
    "@vitejs/plugin-react": "latest"
  },
  "scripts": {
    "dev": "vite",
    "build": "vite build"
  }
}
```

- [ ] **Step 2: 建立路由壳层**

```tsx
<Routes>
  <Route path="/" element={<EventCenterPage />} />
  <Route path="/events/:eventId" element={<EventDetailPage />} />
  <Route path="/replay" element={<ReplayPage />} />
  <Route path="/validation" element={<ValidationPage />} />
</Routes>
```

- [ ] **Step 3: 建立 API provider 与 query client**

Expected: 前端通过 dev proxy 或相对路径访问 `/api/*`，不单独发明第二套 endpoint 命名

- [ ] **Step 4: 确保前端可启动到空壳页面**

Run: `npm run dev`
Expected: 可访问四个基础页面路由

### Task 10: 实现事件中心首页

**Files:**
- Create: `frontend/src/types/events.ts`
- Create: `frontend/src/lib/api.ts`
- Create: `frontend/src/pages/EventCenterPage.tsx`
- Create: `frontend/src/components/event-center/EventFilterPanel.tsx`
- Create: `frontend/src/components/event-center/EventTable.tsx`

- [ ] **Step 1: 定义事件列表前端类型**

```ts
export type EventListItem = {
  id: number
  event_type: string
  symbol: string
  sector?: string | null
  start_ts: string
  end_ts: string
  severity: number | null
  baseline_score?: number | null
  lob_score?: number | null
  baseline_status: string
  lob_status?: string | null
}

export type EventDetail = EventListItem & {
  top_features: Array<{ name: string; value: number }>
}

export type EventQueryParams = {
  event_type?: string
  symbol?: string
  sector?: string
  severity_min?: number
  start_ts?: string
  end_ts?: string
  sort_by?: string
  search?: string
}
```

- [ ] **Step 1.1: 保持前端与 API 同一 snake_case 契约**

Expected: 前端类型、查询参数、详情字段全部沿用 API 的 snake_case，不再引入 camelCase 二次映射

- [ ] **Step 1.3: 固定 API 时间字符串格式**

Expected: 所有时间字段统一使用 `yyyy-MM-dd HH:mm:ss`

- [ ] **Step 1.4: 固定时区口径**

Expected: 前端按 `Asia/Shanghai` 解释和展示所有时间字符串，不自行做跨时区换算

- [ ] **Step 1.5: 固定时间窗口展示口径**

Expected: 所有页面统一以半开区间字符串展示窗口，例如 `2026-03-19 09:30:00 - 2026-03-19 09:32:00`

- [ ] **Step 1.2: 固定严重度空值展示规则**

Expected: `severity = null` 的事件在列表中可展示但排序排最后，严重度筛选默认不命中该类事件

- [ ] **Step 2: 封装事件列表 API**

```ts
export async function fetchEvents(params?: EventQueryParams) {
  return client.get<EventListItem[]>("/api/events", { params })
}
```

- [ ] **Step 3: 实现四类筛选条件 UI**

Expected: 事件类型、股票/板块、严重度、时间范围可输入

- [ ] **Step 4: 加入排序与搜索 UI**

Expected: 首页支持按时间/严重度排序，并提供最小搜索输入

- [ ] **Step 5: 实现事件实例列表页**

Expected: 首页默认显示事件实例，不先展示事件类型聚合页

- [ ] **Step 6: 验证从首页可跳转到详情页**

Expected: 点击某行进入 `/events/:eventId`

### Task 11: 实现事件详情页

**Files:**
- Create: `frontend/src/pages/EventDetailPage.tsx`
- Create: `frontend/src/components/event-detail/EventSummary.tsx`
- Create: `frontend/src/components/event-detail/ModelComparePanel.tsx`
- Create: `frontend/src/components/event-detail/FeatureExplainPanel.tsx`
- Create: `frontend/src/components/event-detail/EventReplayPanel.tsx`

- [ ] **Step 1: 封装事件详情 API**

Expected: 返回字段至少包含 `top_features`, `baseline_status`, `lob_status`

- [ ] **Step 2: 展示事件摘要与关键字段**

Expected: 看到事件类型、标的、时间窗、严重度

- [ ] **Step 3: 展示基线解释面板**

Expected: 可看到 `top_features`

- [ ] **Step 4: 实现 LOB 对比可降级 UI**

Expected: LOB 可用时显示对比，不可用时显示降级状态

- [ ] **Step 5: 增加单事件回放面板与入口**

Expected: 从事件详情可进入单事件回放，不依赖全局回放页替代

- [ ] **Step 6: 验证详情页不作为一级导航存在**

Expected: 仅通过事件中心钻取进入

### Task 12: 实现准实时回放页

**Files:**
- Create: `frontend/src/types/replay.ts`
- Create: `frontend/src/pages/ReplayPage.tsx`
- Create: `frontend/src/components/replay/ReplayTimeline.tsx`

- [ ] **Step 1: 封装回放 API 类型与请求**

Expected: 返回字段至少包含 `ts`, `checkpoint_id`, `new_event_ids`, `updated_event_ids`, `has_more`

- [ ] **Step 1.1: 封装单事件回放请求**

Expected: 前端可请求 `/api/events/{event_id}/replay/start|next|reset`，并在事件详情页中消费该接口

- [ ] **Step 1.2: 封装 replay 会话控制请求**

Expected: 前端可调用 `/api/replay/start`、`/api/replay/next`、`/api/replay/reset`、`/api/replay/resume` 控制单会话回放

- [ ] **Step 1.3: 接受 updated_event_ids 为空数组的 MVP 口径**

Expected: 当前版本只要求展示 `new_event_ids` 持续产生；`updated_event_ids` 可以为空数组

- [ ] **Step 2: 实现时间轴与推进按钮**

Expected: 能逐 tick 拉取新状态

- [ ] **Step 3: 展示新增/刷新事件列表**

- [ ] **Step 4: 展示 checkpoint 恢复信息**

- [ ] **Step 5: 手动验证回放闭环**

Expected: 页面能稳定显示事件持续产生或刷新，并仅以 `has_more` 判断回放结束态

### Task 13: 实现最小统计验证页

**Files:**
- Create: `frontend/src/types/validation.ts`
- Create: `frontend/src/pages/ValidationPage.tsx`
- Create: `frontend/src/components/validation/ValidationSummary.tsx`

- [ ] **Step 1: 封装验证摘要 API**

Expected: `comparison_metrics` 固定包含 `precision_proxy`, `event_density`, `avg_baseline_score`

- [ ] **Step 2: 展示过滤前后对比指标**

- [ ] **Step 3: 展示 LOB 可用性状态**

- [ ] **Step 4: 保持页面在 LOB 降级时仍可用**

- [ ] **Step 5: 手动验证研究验证页**

Expected: 可看到最小统计结果

### Task 14: 串联端到端演示链路

**Files:**
- Modify: `backend/app/services/*.py`
- Modify: `backend/app/api/*.py`
- Modify: `frontend/src/pages/*.tsx`
- Modify: `frontend/src/components/**/*.tsx`

- [ ] **Step 1: 串联“数据导入 → 事件候选 → 双轨评分 → 事件服务”**

- [ ] **Step 2: 串联“事件中心 → 详情 → 回放 → 验证”前端路径**

Expected: 路径包含“事件中心 → 事件详情 → 单事件回放 / 解释 / 双模型对比 / 简单验证”

- [ ] **Step 3: 校准降级状态在前后端的一致展示**

Expected: 同时覆盖 LOB 降级与基线评分不可用时的最小展示口径

- [ ] **Step 4: 手动跑一遍完整演示路径**

Expected: 满足 spec 中完成定义

- [ ] **Step 5: 清理明显重复或越界能力**

Expected: 保持 MVP 范围，不引入生产化特性

- [ ] **Step 6: 验证导入后入库可查询闭环**

Expected: 跑完 `run_ingest` / `pipeline_runner` 后，可通过 `/api/events`、`/api/events/{id}` 看到已入库事件与详情

- [ ] **Step 7: 增加跨页面契约一致性验收**

Expected:
- `/api/events` 固定返回对象 `{items, total}`，事件中心页按该结构消费，不允许返回裸数组。
- 事件列表查询固定支持 `severity_max`、`sort_order`、`limit`、`offset`。
- 单事件 replay 不支持 `/resume`；ReplayTick 固定包含 `has_more`，回放页必须仅以 `has_more` 判断结束态。
- `/api/validation/summary` 必须支持 `severity_max`。
- validation 正式统计固定只纳入 `baseline_status != "unavailable"` 且 `data_quality_status == "ok"` 的事件。
- 前后端统一使用 `snake_case`。
- 所有对外时间字段、筛选入参、页面展示统一使用 `yyyy-MM-dd HH:mm:ss`，时区统一为 `Asia/Shanghai`。

## 实现备注

- MVP 期间不引入真实交易接入、复杂权限、多角色协作和生产级风控。
- 首页默认是事件实例列表，不做事件类型聚合首页。
- 事件详情页不是一级导航。
- 事件实例契约至少统一包含 `event_type / symbol / sector / start_ts / end_ts / severity / baseline_score / lob_score / lob_status`。
- API wire contract 统一使用 snake_case；前端类型与查询参数不再单独切 camelCase。
- 单事件回放属于 MVP 必做路径，且从事件详情进入，不由全局回放页替代。
- LOB 轨默认提供，但允许降级；不能阻断基线主轨闭环。
- 基线主轨采用 **MVP 简化训练**：允许规则 / 固定权重 / 轻量可解释模型拟合作为训练替代，但必须形成可加载产物，并在失败时允许事件展示为“评分不可用”。
- 准实时回放必须复用离线同一条标准化、特征、评分链路，不允许独立伪造演示逻辑。
- 首版输入契约固定为 CSV + 最小 L2 快照列集合，不同时支持多种原始格式。
- baseline artifact 最小格式固定为 **JSON**；默认从 `BASELINE_ARTIFACT_PATH` 读取，不存在时退化到规则 / 固定权重模式。
- 如需进一步缩小首版范围，可优先把 LOB 轨实现为统一适配接口 + 降级占位，先保证主轨闭环成立。
- `/api/events` 固定返回 `{items, total}`，不返回裸数组。
- 事件列表查询固定支持 `severity_max`, `sort_order`, `limit`, `offset`。
- 单事件 replay 不支持 `/resume`；ReplayTick 固定包含 `has_more`，前端必须以该字段判断回放结束态。
- validation 正式统计固定只纳入 `baseline_status != "unavailable"` 且 `data_quality_status == "ok"` 的事件。
- 前后端统一使用 `snake_case`、`yyyy-MM-dd HH:mm:ss`、`Asia/Shanghai`。
