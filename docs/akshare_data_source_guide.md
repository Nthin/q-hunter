# AkShare 数据源使用指南

## 1. 当前接入范围

项目当前通过 `app/services/akshare_market_data_provider.py` 接入以下能力：

### 行情数据

- 日K：`fetch_daily_bars()`
- 分钟K：`fetch_minute_bars()`

### Sprint 9 事件源数据

- 北向资金：`fetch_northbound_flow()`
- 龙虎榜机构明细：`fetch_dragon_tiger_details()`
- 公告列表：`fetch_announcement_items()`

## 2. 启用方式

在 `.env` 中设置：

```env
MARKET_DATA_SOURCE=akshare
AKSHARE_CACHE_TO_LOCAL=true
```

说明：

- 当 `MARKET_DATA_SOURCE=akshare` 时，`MarketDataRouter` 会优先走 AkShare
- 若 AkShare 返回空数据，会回退到本地 `daily_kline`
- 当 `AKSHARE_CACHE_TO_LOCAL=true` 时，成功拉到的日K会写回本地表

## 3. 当前使用到的 AkShare 接口

### 日K

- `ak.stock_zh_a_hist()`
- 用于 `fetch_daily_bars()`

### 分钟K

- `ak.stock_zh_a_hist_min_em()`
- 用于 `fetch_minute_bars()`

### 北向资金

- `ak.stock_hsgt_hist_em(symbol="北向资金")`
- 映射字段：
  - `日期` -> `date`
  - `当日成交净买额` -> `net_buy_amount`
  - `买入成交额` -> `buy_amount`
  - `卖出成交额` -> `sell_amount`

### 龙虎榜

- `ak.stock_lhb_stock_detail_date_em(symbol=...)`
- `ak.stock_lhb_stock_detail_em(symbol=..., date=..., flag="买入"|"卖出")`

当前实现会：

- 先枚举股票上榜日期
- 再拉取买入榜 / 卖出榜
- 只保留机构相关记录
- 输出标准列：
  - `date`
  - `symbol`
  - `institution_name`
  - `buy_amount`
  - `sell_amount`
  - `net_amount`

### 公告

- `ak.stock_notice_report(symbol="全部", date=YYYYMMDD)`

当前实现会：

- 按日抓取公告索引
- 过滤目标 symbol
- 输出标准列：
  - `date`
  - `title`
  - `content`（当前为空字符串）
  - `source`
  - `sentiment_score`（当前默认 `None`）
- 额外透传：
  - `notice_code`
  - `short_name`
  - `notice_type`

## 4. 当前降级策略

AkShare provider 目前采用“异常时记录日志并返回空结果”的最小降级策略：

- 日K / 分钟K失败：返回 `[]`
- 北向资金 / 龙虎榜 / 公告失败：返回空 DataFrame 或空列表

这意味着：

- 外部接口失败时，调用方可能看到“无数据”而不是抛出强中断
- 对批量扫描场景更安全，但也更依赖调用方监控日志

## 5. 限流与性能建议

### 北向资金

- 单次调用是全市场历史序列，成本相对可控

### 龙虎榜

- 成本最高，因为要先枚举日期，再逐日拉详情
- symbol 多、时间窗长时，请避免在热路径高频全量扫描

### 公告

- 当前实现是“按天抓全市场，再本地过滤 symbol”
- 对长时间窗 / 多 symbol 场景开销明显

建议：

1. 尽量缩短单次日期范围
2. 避免在同一次请求里扫描过多 symbol
3. 对高频使用的历史日K优先依赖本地缓存

## 6. 常见问题

### 6.1 `akshare is not installed`

说明当前环境没有安装 AkShare，需要先安装对应依赖。

### 6.2 AkShare 返回空结果

可能原因：

- symbol 不被接口支持
- 日期超出接口可查询范围
- 网络异常或接口限流
- 非交易日 / 当日暂无数据

### 6.3 为什么公告没有正文

当前实现用的是公告索引接口，不是正文详情接口，因此 `content` 默认是空字符串。这是当前可接受的最小退化方案。

### 6.4 为什么 `MARKET_DATA_SOURCE=akshare` 时仍可能读到本地数据

因为 `MarketDataRouter` 在 AkShare 返回空数据时，会自动回退到本地历史库。

## 7. 当前已知约束

- 事件驱动型策略（如 `northbound_flow` / `announcement_event` / `dragon_tiger`）当前不走通用 `daily_kline` 历史回测服务
- 公告与龙虎榜接口更适合事件检测，不适合高频批量实时轮询
- 目前 AkShare provider 的目标是“最小可用 + graceful degrade”，不是全量高吞吐数据平台
