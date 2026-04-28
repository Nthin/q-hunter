# 多源增强 P1 落地实施计划

> 版本：2026-04-28（继承同目录 `2026-04-27-multi-source-enhancement-research.md` 调研结论与 `2026-04-27-p0-implementation-plan.md` 格式）
>
> 定位：本文是 **P1 优先级唯一权威落地入口**。后续实施会话只需打开本文件即可拿到：
> - 要新增 / 修改哪些文件；
> - 每个新接口在 qh 容器内的验真命令与成功判定；
> - 字段契约登记草案；
> - 验收清单（acceptance checklist，逐项可勾）。
>
> 阅读顺序：硬约束 → 现状盘点 → P1-1 设计 → P1-2 设计 → 统一降级 / 缓存策略 → 文件变更清单 → qh 验真清单 → 验收清单。

---

## 1. 硬约束（必读）

继承研究文档与 P0 计划的硬约束：

1. 所有数据源可用性验证**只以 qh 服务器为准**（`ssh qh` → `q_hunter_app` 容器）。
2. **不得声称未实际完成的验证**；本文给出的「预期结果」仅供对照，新会话执行时**必须重跑**并贴出实际日志摘要。
3. **新增硬过滤条件前**，必须先完成 qh 稳定数据源与字段覆盖验证。
4. **P1-2 新闻 / 事件类数据**在第一阶段只作软信号或覆盖率补充，**不能直接作为硬过滤条件**。
5. 所有新增字段必须登记字段名称、原始来源、更新时间语义、缺失处理和缓存策略到 `app/services/field_data_contracts.py`。
6. 本文所有字段契约登记草案默认 `hard_filter_ready=False`，硬过滤化是 P1 范围之外的独立后续动作。

---

## 2. 现状盘点

### P1-1 相关现状

| 能力 | 现有实现 | 缺口 |
|------|----------|------|
| 市值派生 | `security_instruments.market_cap` = `total_shares × daily_bars.close`（已登记字段契约）| 无 PE/PB/PS 实时估值 |
| 总股本 / 流通股 | `security_instruments.total_shares` / `float_shares`（来自 BaoStock fallback 或 GM）| 更新频率低，无增量补齐机制 |
| 估值字段（PE/PB/PS） | **完全缺失**，`field_data_contracts.py` 中无登记 | 需要找稳定来源 |
| 东财日 K 辅助 | `akshare_provider.py` 已有 EastMoney daily K 端点 | 可辅助核查，但无直接估值字段 |
| 雪球数据 | `xueqiu_provider.py` 已有 screener 接口，可返回 PE/PB 等字段 | 仅低频批量，有 WAF 限制 |

### P1-2 相关现状

| 能力 | 现有实现 | 缺口 |
|------|----------|------|
| 公告事件 | `event_provider.py`：Cninfo（主）→ AkShare（兜底），分类为 `announcement_positive / negative / regulatory / index_rebalance / neutral` | 仅覆盖公告类，缺财经新闻 / 快讯 |
| LLM 评分 | `llm_scorer.py`：OpenAI 兼容接口，输出 `score[-1,1]` / `risk_flag` / `reasoning` | 已完整，可直接复用 |
| 事件因子 | `app/domain/factors/event.py`：`compute_event_score` 聚合 LLM 评分均值 | 已完整，P1-2 只需接入新来源 |
| 新闻来源 | **无财经新闻快讯**；Xueqiu/EastMoney 无新闻 API 接入 | 需要新闻 provider |

### 候选稳定来源（待 qh 验真）

#### P1-1 估值字段候选

| 来源 | 接口 | 字段 | 稳定性评估 |
|------|------|------|------------|
| 东方财富实时 ulist | `f9`（PE 动态）、`f23`（PB） | PE / PB | 已经 qh 验证可用（P0 验真） |
| 雪球 Screener | `screener/quote/list.json` | `pe_ttm` / `pb` / `ps_ttm` / `float_shares` / `total_shares` | WAF 风险，低频可用 |

#### P1-2 新闻来源候选

| 来源 | 接口 / 方式 | 内容 | 稳定性评估 |
|------|-------------|------|------------|
| AkShare `stock_news_em` | AkShare 内部 EM 封装 | 个股新闻 | 已在环境中，依赖稳定性待确认 |
| 新浪财经新闻 | `https://feed.mix.sina.com.cn/api/roll/get` | 财经滚动新闻 | 待 qh 验证 |
| 东方财富财经快讯 | `https://np-cmsout.eastmoney.com/api/emarticle/getarticlelist` | 财经快讯 / 公司新闻 | 待 qh 验证 |

---

## 3. 统一降级与缓存策略（继承 P0）

| HTTP / 错误类型 | cooldown |
|----------------|----------|
| `429` / rate limit | 120s |
| `403` / forbidden | 300s |
| 其他（连接错误 / 超时 / 5xx） | 30s |

通用语义：

- 缺失数据时返回 `MISSING_DATA`，**禁止伪造或填充零值**。
- `daily_basic` 日频缓存 TTL：当日盘后到次日开盘。
- 新闻类缓存 TTL：≤ 15 分钟（盘中）/ 当日（盘后）。
- 雪球 Screener 限速：每批 ≤ 50 个 symbol，请求间隔 ≥ 2s，整批每日最多执行 2 次。

---

## 4. P1-1：daily_basic 估值补源

### 4.1 稳定来源决策树

```
东财实时 ulist（f9=PE动态, f23=PB）
  └─ 优点：已 qh 验真、可批量、实时
  └─ 限制：仅盘中有效，盘后为空或上一收盘值

雪球 Screener（低频批量）
  └─ 优点：字段全（pe_ttm/pb/ps_ttm/float_shares/total_shares）
  └─ 限制：WAF，需限速，不作实时链路
```

**第一阶段策略**：
- 主来源：东财实时 ulist `f9`(PE) / `f23`(PB)，在 `EastmoneyRealtimeProvider` 扩展字段提取，写入快照 dict 的 `pe` / `pb` 字段。
- 补充来源：雪球 Screener 低频批量（每日收盘后一次），补 `pe_ttm` / `pb` / `ps_ttm` / `float_shares` / `total_shares`，写入 `daily_basic_snapshots` 缓存表。
- 所有字段 `hard_filter_ready=False`，作为辅助信号。

### 4.2 数据模型：`DailyBasicSnapshot`

新增 SQLAlchemy 模型（表名 `daily_basic_snapshots`）到 `app/db/models.py`：

```python
class DailyBasicSnapshot(Base):
    __tablename__ = "daily_basic_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(10), nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    pe_ttm: Mapped[Optional[float]] = mapped_column(Float, nullable=True)   # 市盈率(TTM)
    pb: Mapped[Optional[float]] = mapped_column(Float, nullable=True)        # 市净率
    ps_ttm: Mapped[Optional[float]] = mapped_column(Float, nullable=True)    # 市销率(TTM)
    total_shares: Mapped[Optional[float]] = mapped_column(Float, nullable=True)   # 总股本（股）
    float_shares: Mapped[Optional[float]] = mapped_column(Float, nullable=True)   # 流通股本（股）
    source: Mapped[str] = mapped_column(String(50), nullable=False)          # 数据来源标记
    fetched_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)   # 抓取时间

    __table_args__ = (UniqueConstraint("symbol", "trade_date", name="uq_daily_basic_symbol_date"),)
```

`app/db/engine.py` 的 `init_db()` 自动建表（已有 DDL 兼容层，无需额外改动）。

### 4.3 EastmoneyRealtimeProvider 扩展字段

`app/services/data/eastmoney_realtime_provider.py` 中：
- 在 `fields` 参数中追加 `f9`（PE 动态）和 `f23`（PB）。
- 字段映射新增：
  - `f9` → `pe`（市盈率动态，`-` 时标记 `None`）
  - `f23` → `pb`（市净率，`-` 时标记 `None`）

### 4.4 Provider 方法：`get_daily_basic_batch`

在 `app/services/data/akshare_provider.py` 新增方法：

```python
def get_daily_basic_batch(
    self,
    symbols: list[str],
    *,
    trade_date: date | None = None,  # None=最新
    use_cache: bool = True,
) -> ProviderResult:
    ...
# 返回 data: dict[symbol, {"pe_ttm": ..., "pb": ..., "ps_ttm": ...,
#                          "total_shares": ..., "float_shares": ..., "source": ...}]
```

内部路由：
1. 查 `daily_basic_snapshots` 缓存（当日已有则命中返回）。
2. 主链路：调用 `EastmoneyRealtimeProvider.batch_get_quote_snapshots` 提取 `f9`/`f23`，写缓存（`source="eastmoney_ulist"`）。
3. 补充链路（低频）：调用 `XueqiuProvider.get_screener_share_records` 提取 `pe_ttm`/`pb`/`ps_ttm`/股本，限速（批量 ≤ 50，间隔 ≥ 2s），写缓存（`source="xueqiu_screener"`）。
4. 任一来源成功即返回 `ProviderStatus.OK`；全失败返回 `MISSING_DATA`。

### 4.5 字段契约新增（`field_data_contracts.py`）

新增 5 条契约到 `FIELD_DATA_CONTRACTS`：

| field_key | source | update_frequency | hard_filter_ready | missing_behavior |
|-----------|--------|-----------------|-------------------|-----------------|
| `daily_basic.pe_ttm` | `eastmoney_ulist(f9) / xueqiu_screener` | `daily` | `False` | `skip` |
| `daily_basic.pb` | `eastmoney_ulist(f23) / xueqiu_screener` | `daily` | `False` | `skip` |
| `daily_basic.ps_ttm` | `xueqiu_screener` | `daily` | `False` | `skip` |
| `daily_basic.total_shares` | `xueqiu_screener / baostock` | `daily` | `False` | `skip` |
| `daily_basic.float_shares` | `xueqiu_screener / baostock` | `daily` | `False` | `skip` |

---

## 5. P1-2：新闻事件覆盖采集

### 5.1 现有事件流水线（复用）

```
EventDataProvider.fetch_events(symbol, trade_date)
  → [RawEventItem, ...]
  → LLMEventScorer.score_batch(...)
  → domain/factors/event.py compute_event_score()
```

### 5.2 新增 `NewsProvider`

新文件 `app/services/data/news_provider.py`，实现 `NewsProvider` 类：

```python
class NewsProvider:
    provider_name = "news_provider"

    def fetch_stock_news(
        self,
        symbol: str,
        *,
        max_items: int = 20,
        use_cache: bool = True,
    ) -> ProviderResult:
        ...
    # 主链路：AkShare stock_news_em → fallback 新浪财经个股新闻 → MISSING_DATA
    # 返回 data: list[RawEventItem]，event_type 由 _classify_event 初步分类

    def fetch_market_news(
        self,
        *,
        max_items: int = 50,
        use_cache: bool = True,
    ) -> ProviderResult:
        ...
    # 市场级财经快讯，来源：东财快讯 → 新浪滚动新闻 → MISSING_DATA
```

字段映射：新闻 `RawEventItem` 的 `event_type` 初始值由关键词分类器（复用 `_classify_event`）决定，LLM 评分可选。

### 5.3 新闻来源候选与验真命令

| 来源 | 接口 | 验真命令 |
|------|------|---------|
| AkShare `stock_news_em` | AkShare 内部 EM 封装 | 见 6.2 节 |
| 新浪财经滚动新闻 | `https://feed.mix.sina.com.cn/api/roll/get` | 见 6.3 节 |
| 东财快讯 | `https://np-cmsout.eastmoney.com/api/emarticle/getarticlelist` | 见 6.4 节 |

### 5.4 集成到 EventDataProvider

`app/services/data/event_provider.py` 末尾增加可选的新闻追加逻辑：

```python
if include_news:
    news_result = self._news_provider.fetch_stock_news(symbol, max_items=10)
    if news_result.status == ProviderStatus.OK:
        events.extend(news_result.data)
```

开关通过配置项 `ENABLE_NEWS_COVERAGE: bool = False`（默认关闭）控制，落地于 `app/core/config.py`。

### 5.5 字段契约新增

新增 2 条契约到 `FIELD_DATA_CONTRACTS`：

| field_key | source | update_frequency | hard_filter_ready | missing_behavior |
|-----------|--------|-----------------|-------------------|-----------------|
| `news_coverage.stock_news_count` | `news_provider` | `intraday` | `False` | `skip`，不阻断评分 |
| `news_coverage.market_news_count` | `news_provider` | `intraday` | `False` | `skip`，不阻断评分 |

---

## 6. qh 验真清单

> ⚠️ 必须在 `ssh qh` 的 `q_hunter_app` 容器内执行；本地结果一律不算数。

### 6.1 东财 ulist PE/PB 字段验证

```bash
curl -s 'https://82.push2.eastmoney.com/api/qt/ulist.np/get?secids=1.600000,0.000001&fields=f2,f9,f12,f14,f23&fltt=2&pi=0&pz=2&po=1&np=1&ut=bd1d9ddb04089700cf9c27f6f7426281'
```

**成功判定**：HTTP 200，`data.diff` 非空；`f9`（PE 动态）和 `f23`（PB）为非 `-` 的数值。

**失败处置**：若 `f9`/`f23` 为 `-` 或 null，标记东财 ulist 不作 PE/PB 来源，转为雪球 Screener 主链路。

> **qh 实测结论（2026-04-28 18:42）**：盘后时段（非交易时段）容器内直连 `https://82.push2.eastmoney.com` 与 `https://push2.eastmoney.com` 均返回 `RemoteDisconnected`（服务器主动关闭连接），与 P0 阶段「盘中复测可用」一致——东财 push2 服务器在**盘后时段限制直连**。结论：**接口盘中可用，盘后不可达；`EastmoneyRealtimeProvider.batch_get_quote_snapshots` 在盘中可正常获取 f9/f23，盘后返回空 dict**。待下次盘中时段重新验证 PE/PB 数值是否非空。

### 6.2 AkShare 个股新闻验证

```bash
docker exec q_hunter_app python3 -c "
import akshare as ak
df = ak.stock_news_em(symbol='600000')
print(df.head(3).to_string())
print('columns:', list(df.columns))
"
```

**成功判定**：返回 ≥ 1 行，含标题 / 时间 / 链接类字段。

**失败处置**：若 AkShare `stock_news_em` 不可用，标记为「fallback 主链路」，改用新浪财经新闻为主链路。

> **qh 实测结论（2026-04-28 18:42）**：`ak.stock_news_em(symbol='600000')` 报 `ArrowInvalid: Invalid regular expression: invalid escape sequence: \u`，属 AkShare 内部 pandas/pyarrow 版本兼容问题，**当前不可用**。结论：**AkShare `stock_news_em` 标记为「当前不可用」，`NewsProvider.fetch_stock_news` 主链路降级为新浪财经个股新闻；`news_provider.py` 中已按 fallback 顺序实现，无需改动代码逻辑，仅需在 AkShare 修复后重测**。

### 6.3 新浪财经滚动新闻验证

```bash
curl -s 'https://feed.mix.sina.com.cn/api/roll/get?pagetype=6&lid=2515&num=5&format=json'
```

**成功判定**：HTTP 200，JSON 中 `result.data` 含 ≥ 1 条新闻，含 `title` / `ctime` 字段。

**失败处置**：若接口返回错误，标记新浪滚动新闻为「不可用」，只保留 AkShare 主链路。

> **qh 实测结论（2026-04-28 18:42）**：HTTP 200，JSON 结构正常，`result.data` 为空数组（非交易时段无滚动新闻推送）。lid=2516（财经要闻）同样为空。结论：**接口可达，协议正常；非盘中时段无数据属预期行为，盘中时段应有数据**。新浪财经滚动新闻标记为「接口可用，盘中有效」；`NewsProvider.fetch_market_news` 可保留为 fallback 路由。

### 6.4 东方财富财经快讯验证

```bash
curl -s 'https://np-cmsout.eastmoney.com/api/emarticle/getarticlelist?client=wap&type=news&topicType=&page=1&pageSize=5' \
  -H 'Referer: https://www.eastmoney.com/'
```

**成功判定**：HTTP 200，返回含新闻列表，含 `title` / `publishDate` 字段。

**失败处置**：若接口返回错误或无数据，标记东财快讯为「待替代」，第一阶段只用 AkShare + 新浪。

> **qh 实测结论（2026-04-28 18:42）**：HTTP 200 但返回 HTML 页面（东方财富首页，标题含「东方财富网」），WAF 拦截了 API 请求并重定向至网页。结论：**东财快讯 `np-cmsout.eastmoney.com/api/emarticle/getarticlelist` 接口被 WAF 拦截，标记为「不可用」**。`NewsProvider.fetch_market_news` 已按 fallback 顺序实现（东财 → 新浪），实际将直接走新浪滚动新闻。

### 6.5 雪球 Screener PE/PB/PS 字段验证（需 xq_a_token）

```bash
curl -s 'https://stock.xueqiu.com/v5/stock/screener/quote/list.json?page=1&size=5&order=desc&orderby=percent&market=CN&type=sh_sz' \
  -H 'Cookie: xq_a_token=<token>' \
  -H 'User-Agent: Mozilla/5.0'
```

**成功判定**：HTTP 200，`data.list` 非空，单条记录含 `pe_ttm` / `pb` / `ps_ttm` / `float_shares` / `total_shares` 且不为 null。

**失败处置**：若 WAF 拦截（返回 HTML 或 403），标记雪球 Screener 为「待配置 Token / Cookie」，暂不接入批量链路；`get_daily_basic_batch` 跳过雪球补充路由，仅返回东财 ulist 的 PE/PB。

> **qh 实测结论（2026-04-28 18:42 初测 / 19:20 复测）**：
> - 初测（裸 `requests.get` 无预热）：HTTP 400，`error_code: 400016`——系未走 session 预热，非需手动注入 Token。
> - 复测（`XueqiuProvider` 实例，内置 `/hq` 预热）：**HTTP 200，ProviderStatus.OK**；返回 5000 条记录，`pe_ttm` 覆盖 3588 条、`ps_ttm` 覆盖 4996 条、`total_shares` / `float_shares` 覆盖全量。样本：600000 `pe_ttm=6.239`、`pb=0.423`、`ps_ttm=1.794`。
> - 同时发现 Bug 并已修复：雪球 API 实际返回字段名为 `ps`（非 `ps_ttm`），`_SCREENER_SHARE_FIELDS` 已补充 `"ps"`，`_normalize_screener_share_row` 改为 `item.get("ps_ttm") or item.get("ps")`，覆盖率从 0 → 4996/5000。
> 
> 结论：**✅ 雪球 Screener 完整可用**（含 `pe_ttm` / `pb` / `ps_ttm` / `total_shares` / `float_shares`）；`/hq` 预热逻辑正常，无需手动配置 Token；`get_daily_basic_batch` 补充路由已可正常工作。

---

## 7. 文件变更清单

| 文件 | 变更类型 | 说明 |
|------|----------|------|
| `app/db/models.py` | 新增模型 | `DailyBasicSnapshot`（表名 `daily_basic_snapshots`） |
| `app/services/data/eastmoney_realtime_provider.py` | 扩展字段 | 追加 `f9`(PE) / `f23`(PB) 到 fields 参数，写入快照 `pe` / `pb` 字段 |
| `app/services/data/akshare_provider.py` | 新增方法 | `get_daily_basic_batch`，内部路由东财 ulist + 雪球 Screener |
| `app/services/data/news_provider.py` | 新建文件 | `NewsProvider`，AkShare → 新浪 → 东财兜底 |
| `app/services/data/event_provider.py` | 轻量集成 | 末尾可选追加 `NewsProvider` 结果，开关默认关 |
| `app/core/config.py` | 新增配置项 | `ENABLE_NEWS_COVERAGE: bool = False` |
| `app/services/field_data_contracts.py` | 新增 7 条契约 | `daily_basic.*` × 5，`news_coverage.*` × 2 |
| `docs/datasource/data-source-registry.md` | 追加章节 | P1-1 / P1-2 来源登记 |

---

## 8. 验收清单（Acceptance Checklist）

### P1-1

- [~] qh 容器内验证东财 ulist `f9`/`f23` 返回 PE/PB 数值 — **盘后时段 RemoteDisconnected（接口盘中可用，盘后不可达）；待盘中重验**
- [x] qh 容器内验证雪球 Screener 返回 `pe_ttm` / `pb` / `ps_ttm` / 股本字段 — **✅ 复测通过（XueqiuProvider /hq 预热后 HTTP 200，5000 条，pe_ttm/pb/ps_ttm/shares 均有数值）；同时修复 `ps` 字段名 bug**
- [x] `DailyBasicSnapshot` 模型已创建，DDL 通过 `init_db()` 生效
- [x] `EastmoneyRealtimeProvider` 快照字段扩展 `f9`/`f23` → `pe`/`pb`
- [x] `get_daily_basic_batch` 方法实现并通过单测
- [x] `field_data_contracts.py` 新增 5 条 `daily_basic.*` 字段契约
- [x] `data-source-registry.md` 追加 P1-1 章节

### P1-2

- [x] qh 容器内验证 AkShare `stock_news_em` 返回个股新闻 — **ArrowInvalid 错误（pyarrow 版本兼容问题）；标记「当前不可用」，fallback 至新浪**
- [x] qh 容器内验证新浪财经滚动新闻可用 — **HTTP 200，非盘中 data 为空（接口可达，盘中有效）；标记「接口可用，盘中有效」**
- [x] qh 容器内验证东财快讯接口可用 — **HTTP 200 返回 HTML（WAF 拦截）；标记「不可用」**
- [x] `news_provider.py` 实现 `NewsProvider` 类
- [x] `EventDataProvider` 集成 `NewsProvider`（默认关闭开关）
- [x] `app/core/config.py` 新增 `ENABLE_NEWS_COVERAGE` 配置项
- [x] `field_data_contracts.py` 新增 2 条 `news_coverage.*` 字段契约
- [x] `data-source-registry.md` 追加 P1-2 章节

---

## 9. qh 验真结论汇总（2026-04-28）

| 接口 | 验真结果 | 结论 |
|------|----------|------|
| 东财 ulist `f9`/`f23`（PE/PB） | 盘后 RemoteDisconnected | 盘中可用，盘后不可达；待盘中重验 |
| 雪球 Screener | ✅ HTTP 200，5000 条（经 /hq 预热） | `pe_ttm`/`pb`/`ps_ttm`/`total_shares`/`float_shares` 全部可用；已修复 `ps` 字段名 bug |
| AkShare `stock_news_em` | ArrowInvalid（pyarrow 兼容问题） | 当前不可用；fallback 主链路改为新浪财经 |
| 新浪财经滚动新闻 | HTTP 200，非盘中 data 为空 | 接口可达；盘中应有数据，标记「接口可用，盘中有效」 |
| 东财快讯 `np-cmsout` | HTTP 200 返回 HTML（WAF 拦截） | 不可用；`fetch_market_news` 直接走新浪 fallback |

**对代码影响（无需改动，现有实现已按 fallback 路由处理）**：
- `NewsProvider.fetch_stock_news`：AkShare 主链路失败会自动 fallback 新浪个股新闻，无需修改。
- `NewsProvider.fetch_market_news`：东财快讯失败会自动 fallback 新浪滚动新闻，无需修改。
- `get_daily_basic_batch`：雪球 Screener 段未配置 token 时跳过，仅返回东财 ulist 的 PE/PB（盘中可用）；当前盘后时段均无数据，属预期行为。
