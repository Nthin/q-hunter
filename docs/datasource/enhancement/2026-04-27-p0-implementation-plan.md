# 多源增强 P0 落地实施计划

> 版本：2026-04-27（继承同目录 `2026-04-27-multi-source-enhancement-research.md` 调研结论）
>
> 修订记录：已移除撤销的 P0-3 内容；本文仅保留 P0-1 / P0-2 落地内容。
>
> 定位：本文是 **P0 优先级唯一权威落地入口**。后续实施会话只需打开本文件即可拿到：
> - 要新增 / 修改哪些文件；
> - 每个新接口在 qh 容器内的验真命令与成功判定；
> - 字段契约登记草案；
> - 验收清单（acceptance checklist，逐项可勾）。
>
> 阅读顺序：硬约束 → 现状盘点 → P0-1 → P0-2 → 统一降级 / 缓存策略 → 推荐落地顺序 → 验收清单 → 附录。

---

## 1. 硬约束（必读）

复述并继承研究文档第「硬约束」段：

1. 所有数据源可用性验证**只以 qh 服务器为准**。所有 qh 验真步骤必须在 `ssh qh` 的 `q_hunter_app` 容器内执行；严禁直接在本地 / ali / 阿里云环境验证后下结论。
2. ali、阿里云或任何非 qh 环境的历史测试结果**不具有当前参考价值**；若需引用，必须在 qh 容器内重新验证。
3. **不得声称未实际完成的验证**；本文给出的"预期结果"仅供对照，新会话执行时**必须重跑**并贴出实际日志摘要。
4. **新增硬过滤条件前**，必须先完成 qh 稳定数据源与字段覆盖验证。本文 P0-2 字段契约登记草案中所有条目默认 `hard_filter_ready=False`，硬过滤化是 P0 范围之外的独立后续动作。

### 与旧 `docs/datasource/eastmoney-datasource-api.md` 的冲突处理

- 本计划与旧 `eastmoney-datasource-api.md` 冲突时，**以本计划（即 2026-04-27 研究 + 本落地计划）为准**。
- 典型冲突点：旧文档曾记录 `https://82.push2.eastmoney.com/api/qt/ulist.np/get` 业务返回 `rc=102` 不可用；2026-04-27 研究在 qh 容器内复测可用。新会话**第一步**仍须在 qh 容器内重跑该接口，若复测仍不可用则把 `EastmoneyRealtimeProvider` 标记为「已计划未启用」，不强行接入降级链。
- 本任务**不直接改写**旧文档。落地完成后，由对应 P0 实施 PR 负责回写更新 `eastmoney-datasource-api.md` 与 `data-source-registry.md`。

---

## 2. 现状盘点

| P0 子项 | 当前实现 | 缺失 / 改造点 |
| --- | --- | --- |
| 新浪实时快照 | `app/services/data/sina_realtime_provider.py` `SinaRealtimeProvider`（已有 `prefetch_snapshots` / `batch_get_quote_snapshots` / `get_quote_snapshot`，简单失败计数 + `recovery_interval_seconds` 冷却） | 缺：按错误类型分桶冷却（429/403/其他） |
| 腾讯实时快照 | 无 | 新增 `TencentRealtimeProvider`（端点 `http://qt.gtimg.cn/q=...`） |
| 东财实时快照 | 无 | 新增 `EastmoneyRealtimeProvider`（端点 `https://82.push2.eastmoney.com/api/qt/ulist.np/get`），需 qh 复测 |
| 实时降级链 | `app/services/data/realtime_market.py` `RealtimeMarketDataProvider`：bridge → PyTDX → Sina；`bridge_quote_breaker = _SimpleCircuitBreaker(failure_threshold=3, cooldown_seconds=60)` | 串入 Tencent / Eastmoney；`_SimpleCircuitBreaker` 按错误类型分桶 |
| Provider 协议 | `app/services/data/provider_base.py` `ProviderStatus` / `ProviderResult` | 新 provider 必须遵循 |
| 个股资金流（K 线粒度） | `app/services/data/akshare_provider.py` `get_stock_money_flow`（端点 `https://push2.eastmoney.com/api/qt/stock/fflow/kline/get`，`stock_money_flow_breaker` 熔断 + 内存缓存） | 保留；新增 `get_stock_money_flow_daily`（端点 `https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get`），日频专用，不替换 |
| 概念资金流 | 无 | 新增 akshare_provider 方法（端点 `https://82.push2.eastmoney.com/api/qt/clist/get`，参数 `fs=m:90+t:3+f:!50`） |
| 市场宽度 | 无 | 新增 akshare_provider 方法（基于 `clist/get` 全市场聚合） |
| 业绩预告 | 无 | 新增 akshare_provider 方法（`RPT_PUBLIC_OP_NEWPREDICT`） |
| 财报预约 | 无 | 新增 akshare_provider 方法（`RPT_PUBLIC_BS_APPOIN`，**禁止** `UPDATE_DATE` 过滤） |
| 字段契约 | `app/services/field_data_contracts.py` `FIELD_DATA_CONTRACTS`（被 `strategy_runtime.py` / `paper_trading_service.py` 消费） | 新增上述五项 field_key，统一 `hard_filter_ready=False` |
| 数据源登记 | `docs/datasource/data-source-registry.md` | 落地 PR 一并追加章节 |

---

## 3. 统一降级与缓存策略（共享规则）

错误类型 → 冷却时间映射（升级版 `_SimpleCircuitBreaker` 与各 provider 内置失败计数都遵守）：

| HTTP / 错误类型 | cooldown |
| --- | --- |
| `429` / rate limit | 120s |
| `403` / forbidden | 300s |
| 其他（连接错误 / 超时 / 5xx） | 30s |

通用语义：

- 缺失数据时返回 `MISSING_DATA`，**禁止伪造或填充零值**。
- TTL 建议：实时快照 ≤ 3s（与 `RealtimeMarketDataProvider` 现有节奏对齐）；日频接口 ≥ 当日盘后到次日开盘；事件类（业绩预告 / 财报预约）按 `freshness_requirement` 控制。
- 不引入 AkShare 全量、Rust Level1、ClickHouse 作为主链路依赖。

---

## 4. P0-1 实时快照降级 provider 化

目标：把新浪 / 腾讯 / 东财三家实时快照统一为 provider 子类，串入 `RealtimeMarketDataProvider` 降级链；冷却策略升级为按错误类型分桶。

### 4.1 Sina 复用与冷却升级

- 现状：`app/services/data/sina_realtime_provider.py` `SinaRealtimeProvider` 已实现 `prefetch_snapshots` / `batch_get_quote_snapshots` / `get_quote_snapshot`，使用 `recovery_interval_seconds` 简单冷却。
- 改造点：
  - **不改对外接口**，保持 provider 协议（参考 `app/services/data/provider_base.py` `ProviderResult` / `ProviderStatus`）。
  - 把内部失败计数升级为按错误类型分桶——HTTP 429 → 120s，403 → 300s，其他（连接 / 超时 / 5xx）→ 30s（与统一表一致）。建议抽出共享冷却工具（见 4.4）。
  - 保留现有 `recovery_interval_seconds` 作为兜底；新桶冷却以 max(error_bucket_cooldown, recovery_interval) 生效，避免回归。

### 4.2 新增 `TencentRealtimeProvider`

- 端点：`http://qt.gtimg.cn/q=sh600000,sz000001`（GET，多代码以逗号分隔）。
- 返回示例（文本，GBK）：`v_sh600000="1~浦发银行~600000~10.50~10.45~10.55~..."; ` ——以 `~` 分隔，第 4 字段为现价、第 5 收盘、第 6 开盘、第 7-8 量额等。
- 方法签名（与 Sina provider 对齐）：

  ```python
  class TencentRealtimeProvider:
      provider_name = "tencent_realtime"

      def __init__(self, *, recovery_interval_seconds: float = 30.0) -> None: ...

      def batch_get_quote_snapshots(self, symbols: list[str]) -> dict[str, dict]: ...
      def get_quote_snapshot(self, symbol: str) -> ProviderResult: ...
      def prefetch_snapshots(self, symbols: list[str]) -> None: ...
  ```

- 字段映射（→ `RealtimeMarketSnapshot` / `RealtimeMarketDataProvider._merge_snapshot` 字段）：

  | 腾讯字段位 | 含义 | 目标字段 |
  | --- | --- | --- |
  | `[1]` | 名称 | `name` |
  | `[2]` | 代码 | `symbol`（去前缀化由 provider 完成） |
  | `[3]` | 现价 | `last_price` |
  | `[4]` | 昨收 | `prev_close` |
  | `[5]` | 开盘 | `open` |
  | `[6]` | 成交量（手） | `volume`（× 100 → 股） |
  | `[7]` | 成交额（元） | `amount` |
  | `[31]` | 最高 | `high` |
  | `[32]` | 最低 | `low` |
  | `[37]` | 行情时间（YYYYMMDDHHMMSS） | `quote_time` |

- 失败语义：缺代码返回 `MISSING_DATA`，不伪造价格；HTTP 错误进入冷却桶。

### 4.3 新增 `EastmoneyRealtimeProvider`

- 端点：`https://82.push2.eastmoney.com/api/qt/ulist.np/get`
- 关键参数：
  - `secids`：以逗号拼接，前缀编码 `1.` = 沪市 / 沪指 / 沪 ETF，`0.` = 深市 / 深指 / 深 ETF（示例：`1.600000,0.000001`）。
  - `fields`：建议 `f1,f2,f3,f4,f5,f6,f12,f13,f14,f15,f16,f17,f18`（代码、现价、涨跌幅、涨跌额、成交量、成交额、symbol、market、name、最高、最低、开盘、昨收）。
  - `fltt=2`、`pi=0`、`pz=<len(secids)>`、`po=1`、`np=1`、`ut=bd1d9ddb04089700cf9c27f6f7426281`。
- 字段映射：

  | EM 字段 | 含义 | 目标字段 |
  | --- | --- | --- |
  | `f12` | 代码 | `symbol` |
  | `f13` | 市场（0/1） | 用于符号还原 |
  | `f14` | 名称 | `name` |
  | `f2`  | 现价（× 0.01 视精度） | `last_price` |
  | `f3`  | 涨跌幅 | `pct_change` |
  | `f4`  | 涨跌额 | `change` |
  | `f5`  | 成交量（手 → 股 × 100） | `volume` |
  | `f6`  | 成交额 | `amount` |
  | `f15` | 最高 | `high` |
  | `f16` | 最低 | `low` |
  | `f17` | 开盘 | `open` |
  | `f18` | 昨收 | `prev_close` |

- 方法签名：

  ```python
  class EastmoneyRealtimeProvider:
      provider_name = "eastmoney_realtime"

      def batch_get_quote_snapshots(self, symbols: list[str]) -> dict[str, dict]: ...
      def get_quote_snapshot(self, symbol: str) -> ProviderResult: ...
      def prefetch_snapshots(self, symbols: list[str]) -> None: ...
  ```

- **与旧 `docs/datasource/eastmoney-datasource-api.md` 的冲突处理**：旧文档记录 `ulist.np/get` 业务返回 `rc=102`；2026-04-27 研究在 qh 容器内复测「可用」。**实施第一步**必须在 qh 容器内重跑（见 4.5 验真清单）；若复测仍 `rc=102` 或字段为空：
  - 把 `EastmoneyRealtimeProvider` 标记为「已计划未启用」（代码可保留，但 `RealtimeMarketDataProvider` **不**串入）；
  - 在落地 PR 中把该结论同步回写到 `eastmoney-datasource-api.md`。

### 4.4 `RealtimeMarketDataProvider` 集成 + 冷却升级

- 当前优先级：bridge → PyTDX → Sina（参见 `app/services/data/realtime_market.py` `RealtimeMarketDataProvider`）。
- 目标优先级链（以 `prefetch_snapshots` 与单点 `get_quote_snapshot` 共用）：

  ```
  bridge → PyTDX → Sina → Tencent → Eastmoney(可选)
  ```

  - `prefetch_snapshots` 实现要点：维护 `pending: set[str]`，每经过一级 provider 后从 `pending` 中扣除已成功的 symbol；下一级仅请求剩余 symbol；任一级返回完整即可早停。
  - 单点 `get_quote_snapshot` 同样按链路顺序逐级 fallback；任何一级返回 `ProviderStatus.OK` 即返回。

- `_SimpleCircuitBreaker` 升级（位于 `app/services/data/realtime_market.py`）：
  - 现状：`failure_threshold` + 单一 `cooldown_seconds`。
  - 目标：构造时接受 `cooldown_map: dict[str, float]`（key 为 `"rate_limit" | "forbidden" | "default"`），失败上报时携带分类，按桶选择 cooldown；保留 `bridge_quote_breaker` 的现有阈值（默认 `default=60s`，必要时 override 为 `default=60, rate_limit=120, forbidden=300`，避免破坏既有桥接行为）。
  - 抽公共工具：建议落到 `app/services/data/rate_limiter.py` 旁边的小工具，或在 `_SimpleCircuitBreaker` 同文件内扩展，避免引入新依赖目录。

### 4.5 qh 验真清单（实施第一步必须重跑）

> ⚠️ 必须在 `ssh qh` 的 `q_hunter_app` 容器内执行；本地 / ali 结果一律不算数。

- **Sina**：
  ```bash
  curl -s 'https://hq.sinajs.cn/list=sh600000,sz000001' -H 'Referer: https://finance.sina.com.cn'
  ```
  成功判定：HTTP 200，返回包含 `var hq_str_sh600000=` 且字段段非空。
- **Tencent**：
  ```bash
  curl -s 'http://qt.gtimg.cn/q=sh600000,sz000001'
  ```
  成功判定：HTTP 200，返回包含 `v_sh600000="..."` 且 `~` 分段 ≥ 38 个字段。
- **Eastmoney（关键复测）**：
  ```bash
  curl -s 'https://82.push2.eastmoney.com/api/qt/ulist.np/get?secids=1.600000,0.000001&fields=f1,f2,f3,f4,f5,f6,f12,f13,f14,f15,f16,f17,f18&fltt=2&pi=0&pz=2&po=1&np=1&ut=bd1d9ddb04089700cf9c27f6f7426281'
  ```
  成功判定：HTTP 200 且 `data.diff` 非空、`f2` / `f12` 非空；若 `rc=102` 或 `data` 为 `null`，按 4.3 降级为「已计划未启用」。

---

## 5. P0-2 东方财富五接口 qh 验真 + 字段契约登记

> 通用约定：所有新方法挂在 `app/services/data/akshare_provider.py`（与现有 `get_stock_money_flow` 同位置）；失败 / 缺数据返回 `MISSING_DATA` 而非伪造；字段契约统一登记到 `app/services/field_data_contracts.py` `FIELD_DATA_CONTRACTS`，初版 `hard_filter_ready=False`；qh 验真命令必须在 `q_hunter_app` 容器内重跑。

### 5.1 个股资金流（日频）

- **端点**：`https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get`（与现有 `get_stock_money_flow` 调用的 `https://push2.eastmoney.com/api/qt/stock/fflow/kline/get` 是**不同端点**：daykline 是日频专用，kline 由 `klt` 控制粒度）。**不替换** `get_stock_money_flow`，新增并存。
- **参数**：`secid=1.600000`、`fields1=f1,f2,f3,f7`、`fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65`、`klt=101`、`lmt=0`。
- **关键返回字段**（`data.klines` 每行以 `,` 分隔）：日期、收盘、主力净流入、小单净流入、中单净流入、大单净流入、超大单净流入、主力净占比 等。
- **provider 方法签名**：

  ```python
  def get_stock_money_flow_daily(
      self,
      symbol: str,
      *,
      limit: int = 60,
      use_cache: bool = True,
  ) -> ProviderResult: ...
  # 返回 dict[str, list[dict]] 形如 {"klines": [{"trade_date": ..., "main_net_inflow": ..., ...}, ...]}
  ```

- **qh 验真**：
  ```bash
  curl -s 'https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get?secid=1.600000&fields1=f1,f2,f3,f7&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65&klt=101&lmt=5'
  ```
  成功判定：HTTP 200，`data.klines` 长度 ≥ 1，单行字段数 ≥ 13。
- **字段契约草案**：

  ```python
  "stock_money_flow_daily.main_net_inflow": FieldDataContract(
      field_key="stock_money_flow_daily.main_net_inflow",
      source="akshare_provider.get_stock_money_flow_daily -> push2his.eastmoney.com/qt/stock/fflow/daykline/get",
      update_frequency="daily",
      freshness_requirement="trade_date 当日盘后",
      coverage_scope="全市场可查标的；候选池软信号",
      missing_behavior="返回 MISSING_DATA，不进入硬过滤",
      hard_filter_ready=False,
  ),
  # 同样登记 main_net_ratio / super_large_net_inflow / large_net_inflow / mid_net_inflow / small_net_inflow
  ```

- **降级与缓存**：复用 `stock_money_flow_breaker` 同款熔断（按 §3 表分桶冷却）；按 `(symbol, trade_date)` 缓存到次日开盘。

### 5.2 概念资金流

- **端点**：`https://82.push2.eastmoney.com/api/qt/clist/get`
- **参数**：`fs=m:90+t:3+f:!50`、`fields=f12,f13,f14,f62,f184,f66,f69,f72,f75,f78,f81,f84,f87,f124,f1`、`fid=f62`、`pn=1`、`pz=200`、`po=1`、`np=1`、`fltt=2`、`ut=bd1d9ddb04089700cf9c27f6f7426281`。
- **返回字段裁剪**：`f12`=板块代码、`f14`=板块名称、`f62`=主力净流入、`f184`=主力净占比、`f66/f72/f78/f84`=超大/大/中/小单净流入、`f69/f75/f81/f87` 各自占比、`f124`=时间戳。
- **provider 方法签名**：

  ```python
  def get_concept_money_flow(
      self,
      *,
      page_size: int = 200,
      use_cache: bool = True,
  ) -> ProviderResult: ...
  # 返回 list[dict]：[{"concept_code": ..., "concept_name": ..., "main_net_inflow": ..., ...}, ...]
  ```

- **qh 验真**：
  ```bash
  curl -s 'https://82.push2.eastmoney.com/api/qt/clist/get?fs=m:90+t:3+f:!50&fields=f12,f14,f62,f184&fid=f62&pn=1&pz=5&po=1&np=1&fltt=2&ut=bd1d9ddb04089700cf9c27f6f7426281'
  ```
  成功判定：HTTP 200，`data.diff` 长度 ≥ 1，每条含非空 `f14` 与数值型 `f62`。
- **字段契约草案**：`concept_money_flow.main_net_inflow` / `concept_money_flow.main_net_ratio`，`update_frequency="intraday_5min"`，`freshness_requirement="盘中 5 分钟内"`，其余同 §5.1。
- **缓存**：盘中 60s TTL；盘后冻结到次日开盘。

### 5.3 市场宽度

- **取数路径**：基于 §5.2 同端点 `clist/get` 的**全市场视图**（`fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23` 取沪深 A），分页拉全后在内存聚合。
- **聚合口径**：
  - `advance_count`：`f3 > 0` 计数；
  - `decline_count`：`f3 < 0` 计数；
  - `flat_count`：`f3 == 0` 计数；
  - `limit_up_count`：`f3 ≥ 9.9`（创业板/科创板需按 19.9 单独识别，可由 `f12` 前缀分类）；
  - `limit_down_count`：对称。
- **provider 方法签名**：

  ```python
  def get_market_breadth(
      self,
      *,
      use_cache: bool = True,
  ) -> ProviderResult:
      # 返回 {"trade_date": ..., "advance_count": int, "decline_count": int,
      #        "limit_up_count": int, "limit_down_count": int, "snapshot_time": ...}
  ```

- **qh 验真**：
  ```bash
  curl -s 'https://82.push2.eastmoney.com/api/qt/clist/get?fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23&fields=f3,f12&pn=1&pz=10&po=1&np=1&fltt=2&ut=bd1d9ddb04089700cf9c27f6f7426281'
  ```
  成功判定：返回 `data.diff` 非空且 `f3` 数值合理（−20~20）。
- **字段契约草案**：`market_breadth.advance_count` / `decline_count` / `limit_up_count` / `limit_down_count`，`update_frequency="intraday_1min"`，`freshness_requirement="盘中 1 分钟内"`。
- **缓存**：盘中 30~60s TTL，全市场单一 key（不按 symbol）。

### 5.4 业绩预告（`RPT_PUBLIC_OP_NEWPREDICT`）

- **端点**：`https://datacenter-web.eastmoney.com/api/data/v1/get`
- **参数**：`reportName=RPT_PUBLIC_OP_NEWPREDICT`、`columns=ALL`、`filter=(SECURITY_CODE="600000")`、`pageNumber=1`、`pageSize=20`、`sortColumns=NOTICE_DATE`、`sortTypes=-1`。
- **关键返回字段**：`SECURITY_CODE`、`SECURITY_NAME_ABBR`、`NOTICE_DATE`、`REPORT_DATE`、`PREDICT_TYPE`、`PREDICT_FINANCE_CODE`、`PREDICT_FINANCE`、`PREDICT_AMT_LOWER`、`PREDICT_AMT_UPPER`、`CHANGE_REASON_EXPLAIN`。
- **provider 方法签名**：

  ```python
  def get_performance_forecast(
      self,
      symbol: str,
      *,
      page_size: int = 20,
      use_cache: bool = True,
  ) -> ProviderResult: ...
  ```

- **qh 验真**：
  ```bash
  curl -s 'https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPT_PUBLIC_OP_NEWPREDICT&columns=ALL&filter=(SECURITY_CODE%3D%22600000%22)&pageNumber=1&pageSize=5&sortColumns=NOTICE_DATE&sortTypes=-1'
  ```
  成功判定：`result.data` 非空，含 `NOTICE_DATE` / `PREDICT_FINANCE`。
- **字段契约草案**：`performance_forecast.predict_finance` / `predict_amt_lower` / `predict_amt_upper` / `notice_date`，`update_frequency="event_driven"`，`freshness_requirement="公告日当日"`，`hard_filter_ready=False`。
- **缓存**：按 `(symbol, notice_date)` 长缓存（事件不变更）。

### 5.5 财报预约（`RPT_PUBLIC_BS_APPOIN`）

> ⚠️ **关键警告（必读）**：该接口**返回字段中不存在 `UPDATE_DATE`**，使用 `filter=(UPDATE_DATE>...)` 接口会返回「UPDATE_DATE 列不存在」。**禁止**用 `UPDATE_DATE` 过滤；必须用 `FIRST_APPOINT_DATE`（首次预约披露日）或 `ACTUAL_PUBLISH_DATE`（实际披露日）。

- **端点**：`https://datacenter-web.eastmoney.com/api/data/v1/get`
- **参数**：`reportName=RPT_PUBLIC_BS_APPOIN`、`columns=ALL`、`filter=(SECURITY_CODE="600000")`，**或**按日期范围 `filter=(FIRST_APPOINT_DATE>='2026-01-01')(FIRST_APPOINT_DATE<='2026-12-31')`。
- **关键返回字段**：`SECURITY_CODE`、`SECURITY_NAME_ABBR`、`REPORT_DATE`、`FIRST_APPOINT_DATE`、`SECOND_APPOINT_DATE`、`THIRD_APPOINT_DATE`、`ACTUAL_PUBLISH_DATE`、`IS_PUBLISH`。
- **provider 方法签名**：

  ```python
  def get_report_appointment(
      self,
      *,
      symbol: str | None = None,
      first_appoint_date_from: str | None = None,
      first_appoint_date_to: str | None = None,
      use_cache: bool = True,
  ) -> ProviderResult: ...
  ```

- **qh 验真**：
  ```bash
  curl -s 'https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPT_PUBLIC_BS_APPOIN&columns=ALL&filter=(SECURITY_CODE%3D%22600000%22)&pageNumber=1&pageSize=5'
  ```
  成功判定：`result.data` 非空，含 `FIRST_APPOINT_DATE` 字段且**不**返回 `UPDATE_DATE 列不存在` 错误。
- **字段契约草案**：`report_appointment.first_appoint_date` / `actual_publish_date` / `is_publish`，`update_frequency="weekly"`，`freshness_requirement="预约日期 ±7 天滚动"`，`hard_filter_ready=False`。
- **缓存**：按 `(symbol, report_date)` 长缓存；窗口查询按 `(date_from, date_to)` 短缓存（4h）。

---

## 6. 推荐落地顺序（PR 粒度）

与研究文档第「推荐实施顺序」一致，细化到 PR：

- **PR-1：Sina 冷却升级 + 新增 `TencentRealtimeProvider`**
  - 升级 `_SimpleCircuitBreaker` 支持 `cooldown_map`（不破坏 `bridge_quote_breaker` 既有阈值）；
  - `SinaRealtimeProvider` 内部失败计数桶化；
  - 新增 `TencentRealtimeProvider` + 单测；
  - `RealtimeMarketDataProvider` 串入 Tencent（Sina 后）。
- **PR-2：`EastmoneyRealtimeProvider` 新增 + 降级链接入**
  - 先在 qh 容器复测 `ulist.np/get`；通过则接入链路尾端，未通过则代码合并但「已计划未启用」，并回写 `eastmoney-datasource-api.md`。
- **PR-3：个股资金流（日频）+ 概念资金流**
  - `akshare_provider.get_stock_money_flow_daily`、`get_concept_money_flow`；
  - `FIELD_DATA_CONTRACTS` 登记两组 field_key；
  - 单测覆盖正常返回 / 空结果 / 熔断三类。
- **PR-4：市场宽度 + 业绩预告 + 财报预约 + 文档回写**
  - `get_market_breadth` / `get_performance_forecast` / `get_report_appointment`；
  - `FIELD_DATA_CONTRACTS` 登记三组 field_key；
  - 在 `docs/datasource/data-source-registry.md` 追加章节；
  - 在 `docs/datasource/eastmoney-datasource-api.md` 回写本计划落地结论（`ulist.np/get` 状态、`UPDATE_DATE` 警告）。

## 7. 验收清单（Acceptance Checklist）

> 每项必须勾选且附 qh 容器内执行的日志摘要（命令 + 关键字段非空截断）。

### P0-1 实时快照降级 provider 化

- [ ] `SinaRealtimeProvider` 冷却按 §3 表分桶生效（429/403/其他），单测覆盖三种错误分类。
- [ ] `TencentRealtimeProvider` 新增并通过 §4.5 qh 验真；批量 100 代码 RT < 2s。
- [ ] `EastmoneyRealtimeProvider` 在 qh 容器内通过 §4.5 验真，或确认仍 `rc=102` 并标记「已计划未启用」+ 回写旧文档。
- [ ] `_SimpleCircuitBreaker` 升级为按错误类型分桶；`bridge_quote_breaker` 行为兼容回归。
- [ ] `RealtimeMarketDataProvider.prefetch_snapshots` / `get_quote_snapshot` 按目标优先级链回填，缺失代码逐级递补。
- [ ] `docs/datasource/data-source-registry.md` 追加新浪 / 腾讯 / 东财实时快照章节。

### P0-2 东财五接口 qh 验真 + 字段契约

- [ ] `get_stock_money_flow_daily` 通过 §5.1 qh 验真；保留现有 `get_stock_money_flow` 不替换；单测含正常 / 空 / 熔断。
- [ ] `get_concept_money_flow` 通过 §5.2 qh 验真；返回字段裁剪与契约一致。
- [ ] `get_market_breadth` 通过 §5.3 qh 验真；分页拉全 + 内存聚合；涨停识别区分主板 / 创业板 / 科创板。
- [ ] `get_performance_forecast` 通过 §5.4 qh 验真；按 `SECURITY_CODE` 查询。
- [ ] `get_report_appointment` 通过 §5.5 qh 验真；**未使用** `UPDATE_DATE` 过滤；使用 `FIRST_APPOINT_DATE` / `ACTUAL_PUBLISH_DATE`。
- [ ] `FIELD_DATA_CONTRACTS` 登记五项对应 field_key，统一 `hard_filter_ready=False`；`strategy_runtime` / `paper_trading_service` 集成无回归。
- [ ] `docs/datasource/data-source-registry.md` 追加五项数据维度章节。
- [ ] `docs/datasource/eastmoney-datasource-api.md` 回写：`ulist.np/get` 状态、`UPDATE_DATE` 警告、与本计划的对照说明。

## 8. 附录：相关文件索引

| 路径 | 关键符号 / 段落 | 说明 |
| --- | --- | --- |
| `app/services/data/sina_realtime_provider.py` | `SinaRealtimeProvider`、`prefetch_snapshots`、`batch_get_quote_snapshots`、`get_quote_snapshot` | 已有新浪实时 provider；冷却升级目标。 |
| `app/services/data/realtime_market.py` | `RealtimeMarketDataProvider`、`_SimpleCircuitBreaker`、`bridge_quote_breaker`、`prefetch_snapshots` | 降级链 + 熔断模板；P0-1 集成核心。 |
| `app/services/data/provider_base.py` | `ProviderStatus`、`ProviderResult` | 新 provider 必须遵循的协议。 |
| `app/services/data/akshare_provider.py` | `get_stock_money_flow`（`fflow/kline/get`）、`stock_money_flow_breaker` | P0-2 新方法挂载位置；冷却模板参考。 |
| `app/services/field_data_contracts.py` | `FIELD_DATA_CONTRACTS`、`FieldDataContract` | 字段契约权威字典；P0-2 登记目标。 |
| `app/services/data/rate_limiter.py` | 限流工具 | 可放置共享冷却分桶工具。 |
| `docs/datasource/enhancement/2026-04-27-multi-source-enhancement-research.md` | 全文 | 上游研究文档；本计划继承其结论与硬约束。 |
| `docs/datasource/data-source-registry.md` | 各数据维度章节 | 落地 PR 一并追加。 |
| `docs/datasource/eastmoney-datasource-api.md` | `ulist.np/get`、`UPDATE_DATE` 警告 | 旧实测；落地 PR 回写更新。 |
