# 数据源全景登记表

更新时间：2026-04-10

> 本文档记录系统各维度数据的实际使用数据源链路（含降级路径）、缓存策略，以及因部署环境网络限制而执行的数据源替换。

---

## 一、各维度数据使用链路

### 1. 日线 OHLCV

| 项目 | 说明 |
|---|---|
| 主数据源 | AkShare `stock_zh_a_hist`（东财历史行情接口） |
| Fallback | AkShare `stock_zh_a_daily`（新浪源） |
| 缓存层级 | 内存 TTL → Redis 增量缓存 → API |
| 代码入口 | `akshare_provider.py:get_daily_bars` |
| 消费方 | 全部策略因子计算（技术指标、价量、动量等） |

### 2. 盘中实时行情

| 项目 | 说明 |
|---|---|
| 主数据源 | pytdx（通达信 TCP 协议） |
| Fallback 1 | AkShare `stock_zh_a_spot_em`（东财实时行情，**服务器已被封**） |
| Fallback 2 | gmtrade bridge 持仓行情（仅已持仓标的） |
| 缓存层级 | `prefetch_snapshots` 批量预取 → 按需单查 |
| 代码入口 | `realtime_market.py:get_snapshot` |
| 消费方 | 盘中策略评估、板块统计涨跌幅计算 |

### 3. 5 分钟线

| 项目 | 说明 |
|---|---|
| 主数据源 | pytdx（通达信 TCP 协议） |
| Fallback | BaoStock `query_history_k_data_plus` |
| 持久化 | TimescaleDB `minute_bars` hypertable |
| 代码入口 | `realtime_market.py:get_minute_bars` / `baostock_provider.py:get_minute_bars` |
| 消费方 | hidden_accumulation、high_distribution_divergence、machine_oscillation_harvest |

### 4. 北向资金（标的级）

| 项目 | 说明 |
|---|---|
| 主数据源 | AkShare `stock_hsgt_individual_em`（东财 `kamtbs` 端点） |
| Fallback | 无 |
| 缓存层级 | 内存 → Redis（7 天 TTL）/ 盘中 30 分钟 TTL 独立缓存 |
| 代码入口 | `akshare_provider.py:get_northbound_stock_statistics` |
| 消费方 | northbound_flow 策略、板块统计龙头评分 |

### 5. 北向资金（总量级）

| 项目 | 说明 |
|---|---|
| 主数据源 | AkShare `stock_hsgt_north_net_flow_in_em` |
| Fallback | 无 |
| 缓存层级 | 内存 → Redis |
| 代码入口 | `akshare_provider.py:get_northbound_flow` |
| 消费方 | northbound_flow 策略 |

### 6. 龙虎榜

| 项目 | 说明 |
|---|---|
| 主数据源 | AkShare `stock_lhb_detail_em` → 标准化处理 |
| Fallback | 无 |
| 缓存层级 | 内存 → Redis（7 天 TTL）/ 盘中按 trade_date 缓存（T-1 静态数据） |
| 代码入口 | `akshare_provider.py:get_dragon_tiger_standardized` |
| 消费方 | dragon_tiger 策略、板块统计龙头评分 |

### 7. 公告事件

| 项目 | 说明 |
|---|---|
| 主数据源 | 巨潮 CnInfo API（`cninfo_provider.py:query_announcements`） |
| Fallback | AkShare `stock_notice_report` |
| 缓存层级 | 内存 TTL 缓存 / 盘中按 trade_date 缓存 |
| 代码入口 | `event_provider.py:fetch_market_events` |
| 消费方 | announcement_event、regulatory_risk_suppression |

### 8. 事件 LLM 评分

| 项目 | 说明 |
|---|---|
| 主数据源 | OpenAI 兼容协议 LLM（`llm_scorer.py`，配置项 `LLM_*`） |
| Fallback | 关键词粗分（无 LLM 时降级） |
| 持久化 | `event_score_snapshots` 表冻结（同一事件不重复评分） |
| 代码入口 | `event_provider.py:score_events` |
| 消费方 | announcement_event、regulatory_risk_suppression |

### 9. 行业板块映射

| 项目 | 说明 |
|---|---|
| 主数据源 | AkShare `stock_board_industry_name_em` + `stock_board_industry_cons_em`（东财 `clist/get`，**服务器已被封**） |
| Fallback | **BaoStock `query_stock_industry`**（证监会行业分类，84 个行业，5512 只股票） |
| 缓存层级 | 内存 → Redis（24 小时 TTL） |
| 代码入口 | `akshare_provider.py:get_industry_board_map` → `_get_industry_board_map_baostock` |
| 消费方 | sector_leader_diffusion 策略 |

### 10. 板块涨跌幅统计

| 项目 | 说明 |
|---|---|
| 盘中路径 | pytdx 快照 → `_build_realtime_returns_from_gateway` 计算涨跌幅 |
| 日线路径 | **pytdx `batch_get_quote_snapshots`** 批量获取 last_price / prev_close 计算涨跌幅 |
| 缓存层级 | 盘中 15 分钟 TTL / 日线无持久化 |
| 代码入口 | `paper_trading_service.py:_compute_sector_stats_simple` |
| 消费方 | sector_leader_diffusion 策略 |

### 11. A 股列表（候选池粗筛）

| 项目 | 说明 |
|---|---|
| 主数据源 | AkShare `stock_info_a_code_name`（非东财 `clist/get`，正常可用） |
| Fallback | AkShare `stock_zh_a_spot_em`（东财 `clist/get`，**服务器已被封，降级不可用**） |
| 缓存层级 | 内存 → Redis（24 小时 TTL） |
| 代码入口 | `akshare_provider.py:get_stock_list` |
| 消费方 | 回测 / 模拟交易候选池粗筛 |
| 备注 | 主接口正常，降级路径不可用但无实际影响 |

### 12. 交易日历

| 项目 | 说明 |
|---|---|
| 主数据源 | AkShare `tool_trade_date_hist_sina` |
| Fallback | 跳过周末的工作日估算（不处理法定节假日） |
| 缓存层级 | 内存按年缓存（当日刷新） |
| 代码入口 | `akshare_provider.py:get_trade_calendar` |
| 消费方 | 调度器交易日判断、回补缺失交易日、盘中 T-1 日期推算 |

### 13. 指数成分变动

| 项目 | 说明 |
|---|---|
| 主数据源 | AkShare `index_stock_cons_csindex` |
| Fallback | 无 |
| 缓存层级 | 内存 → Redis |
| 代码入口 | `akshare_provider.py:get_index_constituents_change` |
| 消费方 | index_rebalance 策略 |

### 14. 掘金账户 / 持仓

| 项目 | 说明 |
|---|---|
| 主数据源 | gmtrade bridge HTTP API（独立部署的 `qmtrade_bridge` 容器） |
| Fallback | 本地 PaperPosition 投影（bridge 不可用时） |
| 缓存层级 | 无缓存，实时查询 |
| 代码入口 | `bridge_adapter.py:get_account_snapshot` / `place_order` / `get_order` |
| 消费方 | 持仓同步、资金管理、下单执行、订单对账 |

---

## 二、因服务器网络限制执行的数据源替换

部署环境为阿里云 ECS，东方财富 `push2.eastmoney.com/api/qt/clist/get` 端点对服务器 IP 实施了封禁（TLS 握手通过但返回 Empty reply），mihomo 代理出口 IP 也被同样封禁。

### 替换记录

| 被替换数据源 | 底层接口 | 替换为 | 替换时间 | 影响范围 |
|---|---|---|---|---|
| AkShare `stock_board_industry_name_em` + `stock_board_industry_cons_em` | 东财 `clist/get` | BaoStock `query_stock_industry`（证监会行业分类） | 2026-04-10 | `get_industry_board_map` → sector_leader_diffusion 策略 |
| AkShare `stock_zh_a_spot_em`（日线板块统计） | 东财 `clist/get` | pytdx `batch_get_quote_snapshots` 计算涨跌幅 | 2026-04-10 | `_compute_sector_stats_simple` 日线路径 |

### 替换说明

**行业板块映射 → BaoStock 证监会行业分类**

- 东财版本按东方财富自定义行业分类（约 100+ 行业），BaoStock 版本按证监会行业分类标准（84 个行业）
- 分类粒度略有差异，但 `symbol → industry` 双向映射的数据结构完全一致
- BaoStock 数据每日更新，通过 `bs.query_stock_industry()` 获取，覆盖 5512 只 A 股
- 作为降级路径实现，东财接口恢复后会自动优先使用东财数据源

**板块涨跌幅统计 → pytdx 批量行情**

- 原方案调用 `ak.stock_zh_a_spot_em()` 获取全量 A 股实时行情（约 5000+ 股），单次请求量大
- pytdx 方案仅对行业映射中涉及的标的批量查询 `last_price` / `prev_close`，按需计算涨跌幅
- pytdx 走通达信 TCP 协议，不依赖东财 HTTP 接口，不受 IP 封禁影响

---

## 三、当前不可用 / 受限的数据路径

| 路径 | 状态 | 影响评估 |
|---|---|---|
| AkShare `stock_zh_a_spot_em` | 被封，熔断器常开 | `get_stock_list` 降级不可用（主接口 `stock_info_a_code_name` 正常，无实际影响） |
| AkShare `ulist.np/get` 批量行情 | 被封 | 已由 pytdx 完全覆盖，无影响 |
| mihomo 代理 → 东财 `clist/get` | 代理出口 IP 也被封 | 代理方案无法绕过此封禁 |

---

## 四、数据源依赖拓扑

```
策略评估
├── 全部策略
│   └── 日线 OHLCV ← AkShare stock_zh_a_hist → [fallback] stock_zh_a_daily
│
├── 盘中策略 (opening_auction_continuation, false_breakout_trap, ...)
│   └── 实时行情 ← pytdx → [fallback] AkShare spot_em(不可用) → bridge
│
├── 分钟策略 (hidden_accumulation, high_distribution_divergence, machine_oscillation_harvest)
│   └── 5 分钟线 ← pytdx → [fallback] BaoStock → TimescaleDB
│
├── announcement_event / regulatory_risk_suppression
│   ├── 公告 ← CnInfo API → [fallback] AkShare stock_notice_report
│   └── LLM 评分 ← OpenAI 兼容 → [fallback] 关键词粗分
│
├── northbound_flow
│   └── 北向资金 ← AkShare kamtbs 端点（正常）
│
├── dragon_tiger
│   └── 龙虎榜 ← AkShare stock_lhb_detail_em（正常）
│
├── sector_leader_diffusion
│   ├── 行业映射 ← AkShare clist/get(不可用) → [fallback] BaoStock query_stock_industry
│   └── 板块涨跌幅 ← pytdx batch_get_quote_snapshots
│
├── index_rebalance
│   └── 指数成分 ← AkShare index_stock_cons_csindex（正常）
│
└── 执行层
    └── 账户/持仓/下单 ← gmtrade bridge HTTP API
```
