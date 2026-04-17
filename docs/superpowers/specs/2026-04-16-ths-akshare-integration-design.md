# THS / AkShare 增强数据接入设计

日期：2026-04-16

## 背景

当前 q-hunter 已具备公告、北向、龙虎榜、基础板块统计、雪球热度等能力，但仍存在几个可明确补强的维度：

1. 公司主营业务语义不足，事件评分容易只命中关键词，缺少“是否打到主业”的上下文。
2. 板块归属主要依赖较粗的行业映射，`sector_leader_diffusion` 对题材纯度和板块强弱的识别仍有提升空间。
3. 股东/高管行为尚未进入统一事件链路，无法稳定参与现有事件评分与风险抑制。
4. 盈利预测尚未进入当前 THS/AkShare 增强能力；全球资讯本轮明确不接入。

Ali 环境实测表明：THS via AkShare 可获取主营业务、概念/行业板块、股东/高管变动、盈利预测、全球资讯等低频维度；但这些能力只有真正进入 provider → service → factor / strategy → paper trading 的链路，才算接入完成。

## 目标

### 业务目标

- 提升事件类策略对“主业相关性”的判断质量。
- 提升板块扩散与龙头识别所依赖的板块语义与板块统计质量。
- 将股东/高管行为纳入统一事件流，供现有事件评分链路消费。
- 补入盈利预测数据能力，并沉淀为可注册、可验证的低频因子入口。

### 技术目标

- 统一从 `AkshareProvider` / `EventDataProvider` 进入，不在策略内部直接调用第三方数据源。
- 优先增强现有已启用策略链路；新增因子允许本轮先不启用，但必须已注册且可计算。
- 避免伪接入：新增方法、上下文、注册项若没有真实消费链路，不计为完成。
- 在完成实现后通过部署脚本发布到 ali，并观察启动状态正常，且盘中模拟交易开启状态不被破坏。

## 非目标

- 不新增默认启用的新策略，除非现有策略完全无法承载。
- 不将 THS/AkShare 作为高频主行情源。
- 不把财务三表类低频基本面因子作为本轮重点接入范围。

## 方案比较

### 方案 A：仅增强现有启用链路

只把新增数据塞进当前已启用的事件链路和板块统计链路，不新增因子。

优点：最容易验证真实生效。

缺点：后续扩展能力沉淀不足，盈利预测等维度没有稳定接入位。

### 方案 B：数据接入优先 + 已启用链路增强 + 新增未启用因子（采用）

先把 4 类 THS/AkShare 数据接成可调用 provider 能力，再分成两条路径：

1. 能自然进入现有已启用链路的，真实接入并验证生效；
2. 暂时没有合适现有策略落点的，新增为已注册、可计算、未启用因子，不强行塞入现有策略。

优点：既能立刻提升现有策略，又能沉淀后续可扩展接口。

缺点：比仅改现有链路多一层因子与文档维护工作。

### 方案 C：因子优先

先把所有新增维度都做成因子与注册项，尽量少碰现有策略。

优点：结构整齐。

缺点：最容易产生“写了代码但本轮未实际生效”的假接入。

## 采用方案

采用 **方案 B：数据接入优先 + 已启用链路增强 + 新增未启用因子**。

## 数据维度与落点设计

### 1. 主营业务 `stock_zyjs_ths`

#### 数据源落点

- `app/services/data/akshare_provider.py`
  - 新增 `get_stock_business_info(symbol)`
  - 返回统一 `ProviderResult`
  - 做最小字段规范化：股票代码、主营业务、产品类型、产品名称、经营范围

#### 真实启用链路

- `app/services/data/event_provider.py`
  - 在标的级事件抓取/评分前，为单票事件补充主营业务上下文
  - 将业务摘要写入 `RawEventItem.extra`，供评分阶段读取
- 现有消费策略：
  - `app/domain/strategies/hunt/announcement_event.py`
  - `app/domain/strategies/avoid/regulatory_risk.py`

#### 本轮新增但不要求启用的能力

- 新增 `business_relevance` 因子，作为后续事件/题材排序增强位；本轮只要求可注册、可计算。

### 2. THS 题材 / 行业语义与板块强弱

#### 数据源落点

- `app/services/data/akshare_provider.py`
  - 新增 THS 板块名称、板块成分、板块摘要、板块指数能力的最小封装
  - 优先服务于“symbol -> THS sector”与“sector -> symbols / summary”两类查询

#### 真实启用链路

- `app/services/paper_trading_service.py`
  - 在 `_execute_daily_impl` 中构建 `sector_data` 时，从原行业板块映射扩展为优先使用 THS 更细粒度板块语义
  - `_compute_sector_stats_simple` 改为可消费新的 THS 板块映射 / 板块摘要信息
- 现有因子/策略消费：
  - `app/domain/factors/event.py` 中 `compute_leader_strength` / `compute_sector_breadth`
  - `app/domain/strategies/hunt/sector_leader_diffusion.py`

#### 本轮新增但不要求启用的能力

- 新增 `ths_sector_purity` 因子，衡量标的与当前 THS 板块语义的匹配度。

### 3. 股东 / 高管行为

#### 数据源落点

- `app/services/data/akshare_provider.py`
  - 新增 `get_management_change(symbol)`
  - 新增 `get_shareholder_change(symbol)`
  - 统一规范化核心字段：日期、主体、变动方向、变动数量/比例、原因等

#### 真实启用链路

- `app/services/data/event_provider.py`
  - 把股东/高管行为转成 `RawEventItem`
  - 并入单票事件抓取与全市场事件抓取链路
  - 进入现有 `score_events()` 评分冻结机制
- 现有消费策略：
  - `announcement_event`
  - `regulatory_risk`

#### 本轮新增但不要求启用的能力

- 新增 `holder_change_signal` 因子，沉淀为后续低频排序或风控因子。

### 4. 盈利预测

#### 数据源落点

- `app/services/data/akshare_provider.py`
  - 新增 `get_profit_forecast(symbol, indicator)`

#### 真实启用链路

- 盈利预测：
  - 作为 symbol 级低频事件进入 `fetch_events()` 与 `build_symbol_event_view()`，参与增量评分
  - 本轮不强行接入现有已启用策略参数或策略组配置
  - 只沉淀为已注册、可计算的 `earnings_expectation_delta` 因子

#### 明确不做

- 全球资讯：用户已明确排除，本轮不接入 provider 消费链，也不进入市场级事件流。

## 真实生效边界

本轮只将以下内容视为“真实启用完成”：

1. `stock_zyjs_ths` 主营业务上下文进入事件评分链路。
2. THS 板块数据真实参与 `sector_data` 生成，并被 `sector_leader_diffusion` 相关因子消费。
3. 股东/高管行为与盈利预测真实进入 `EventDataProvider` 的 symbol 级事件视图，并参与 `score_events()`。

以下只视为“已接入未启用”：

- `business_relevance`
- `ths_sector_purity`
- `holder_change_signal`
- `earnings_expectation_delta`

它们必须满足：

- 已在 `app/domain/factors/` 注册；
- 有明确计算函数；
- 能在现有 `StrategyContext` / `FactorContext` 下计算；
- 但本轮不强行加入已启用策略或策略组。

## 伪接入风险与规避

最容易出现伪接入的地方：

1. provider 新增方法但没有任何 service 或 paper trading 调用。
2. event extra_context 新增字段但评分逻辑根本不读取。
3. factor 新增函数但未注册到 `app/domain/factors/__init__.py`。
4. 板块新数据已落库或缓存，但 `paper_trading_service` 仍旧走旧行业映射。
5. 新增策略或因子元数据存在，但 status / registry / group member 没有真实启用。

规避方式：

- 每个新增能力都必须有“来源函数 + 消费函数 + 最终执行入口”三段式对照。
- 实现后逐项核对：provider 被谁调用、数据写到哪个上下文字段、哪条策略/因子实际读取。
- 部署后观察 ali 启动与盘中模拟盘配置未受破坏。
- 若实现过程中误把全球资讯接入主链，必须在交付前回退，确保与已确认范围一致。

## 验证与交付

### 代码层验证

- 检查新增 provider 方法是否进入真实调用链。
- 检查新增因子是否完成注册。
- 检查现有启用策略是否真正读取新增上下文。
- 用 LSP 诊断和项目内必要命令确认没有明显错误。

### 部署验证

- 使用现有部署脚本发布到 ali。
- 观察服务启动情况正常。
- 确认盘中模拟交易开启状态未异常回退。

### 文档更新

更新所有本次接入实际涉及的文档，包括但不限于：

- `docs/datasource/data-source-registry.md`
- `docs/refactoring/architecture.md`
- 与 THS / AkShare 实测、可用性、接入边界相关的文档

文档只记录真实已验证结论，不记录未实装或未验证能力。

## 本次实现落地结论

- `get_stock_business_info()` 的输出通过 `score_events(use_business_context=True)` 进入事件评分文本。
- `get_management_change()`、`get_shareholder_change()`、`get_profit_forecast()` 经 `fetch_events()` → `build_symbol_event_view()` 进入 backtest / paper / intraday 共享执行链。
- `get_ths_sector_map()` 的输出经 `resolve_symbol_sector_data()` 优先产出 `symbol_sector` / `symbol_sector_source` / `symbol_sector_candidates`，BaoStock 行业映射继续兜底。
- 4 个新增因子已注册可计算，但未默认接入策略组。
- 全球资讯未进入本轮主链。
