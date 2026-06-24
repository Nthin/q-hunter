# 雪球非官方 API 实测文档（qh 环境）

> 更新时间：2026-04-26
> 测试位置：qh 目标验证环境（容器 `q_hunter_app`）
> 测试方式：服务端直连；每个接口先做 1 轮未预热探测，再做 5 轮 `/hq` 预热后重复探测  
> 推荐请求头：`User-Agent: Mozilla/5.0`，`Referer: https://xueqiu.com/hq`，`Accept: application/json,text/plain,*/*`

## 1. 实测结论总览

### 1.1 可用接口

| 接口                                                           | 用途         |              实测结果 | 备注                                                            |
|--------------------------------------------------------------|------------|------------------:|---------------------------------------------------------------|
| `https://xueqiu.com/statuses/fundx/public/list.json`         | 基金 / 社区动态流 |            5/5 成功 | 必须先预热 `/hq`；本轮样例参数下不需要 `md5__1038`                            |
| `https://stock.xueqiu.com/v5/stock/quote.json`               | 个股详情 / 快照  |            5/5 成功 | 必须先预热 `/hq`；未预热稳定 `400016`                                    |
| `https://stock.xueqiu.com/v5/stock/chart/kline.json`         | K 线数据      |            5/5 成功 | 必须先预热 `/hq`；本轮样例参数下 unsigned 可直接访问                            |
| `https://stock.xueqiu.com/v5/stock/hot_stock/list.json`      | 热门股票榜单     |            5/5 成功 | 必须先预热 `/hq`；适合低频热度因子                                          |
| `https://stock.xueqiu.com/v5/stock/screener/quote/list.json` | 条件选股列表     | 5/5 成功；56 页批量实测成功 | 必须先预热 `/hq`；适合低频批量补充 `total_shares` / `float_shares`，不作盘中实时依赖 |

### 1.2 不可用 / 不建议接入接口

| 接口                                               | 用途          |   实测结果 | 备注                                        |
|--------------------------------------------------|-------------|-------:|-------------------------------------------|
| `https://xueqiu.com/query/v1/search/status.json` | 搜索动态 / 舆情搜索 | 0/5 成功 | 即使 `/hq` 预热后仍稳定返回 `text/html` challenge 页 |

### 1.3 总体判断

1. **qh 环境下 `/hq` 预热是硬条件。** 对本轮所有 JSON 类接口，未预热直连均失败；`/` 预热也不够，只会拿到 `acw_tc`，随后稳定返回
   `400016`。
2. **`/hq` 预热后会补齐匿名会话 cookie。** 本轮稳定拿到 `acw_tc`、`xq_a_token`、`xqat`、`xq_r_token`、`xq_id_token`、
   `cookiesu`、`u` 等 cookie，随后 5 条接口可直接返回业务 JSON。
3. **当前这批可用接口更像“会话预热依赖”，不是“`md5__1038` 硬依赖”。** 本轮实测使用的都是不带 `md5__1038` 的 unsigned URL，
   `fundx`、`quote`、`kline`、`hot_stock`、`screener` 仍然稳定成功。
4. **搜索类接口和行情类接口防护强度明显不同。** 同样完成 `/hq` 预热，`search/status` 仍 0/5 命中 WAF challenge
   页，不适合接入当前主工程。
5. **screener 可作为股本字段低频辅源，但不是主源。** qh 服务器已实测：`/hq` 预热后按
   `page=<n>&size=90&order=asc&order_by=symbol&market=CN&type=sh_sz` 拉取 56 页，共返回 5000 行，完整覆盖激进型主策略组
   2026-04-24 的 1584 个 execution candidate；`total_shares` / `float_shares` 校验为 1584/1584 有效。已执行一次低频补空预热，
   结果为 `pages=56`、`fetched_rows=5000`、有效记录 5000、`updated_total_shares=4919`、
   `updated_float_shares=4919`、`errors=0`。
6. **字段边界要写清楚。** 雪球没有 `free_share` / `free_shares`，不得描述为可提供自由流通股本；`float_market_capital`
   只用于校验，不作为 `security_instruments` 静态元数据落库。

---

## 2. 可用接口说明

## 2.1 基金 / 社区动态流接口

### 接口名称

获取雪球 `fundx` 动态流列表。

### 请求地址

```http
GET https://xueqiu.com/statuses/fundx/public/list.json
```

### 参数

| 参数名       | 必选 | 类型     | 说明                     |
|-----------|----|--------|------------------------|
| `source`  | 是  | string | 动态源，实测样例：`fund_public` |
| `page`    | 是  | int    | 页码，实测样例：`5`            |
| `last_id` | 否  | int    | 翻页游标，实测样例：`374664516`  |

### 实测可用请求示例

```http
GET https://xueqiu.com/statuses/fundx/public/list.json?source=fund_public&page=5&last_id=374664516
```

### 返回示例

```json
{
  "list": [
    {
      "id": 380204178,
      "title": "狂跌！加仓的都被埋了！",
      "created_at": 1773918974000,
      "description": "我是段帅，一名可转债投资者...",
      "stockCorrelation": [
        "SH118066",
        "SH110092"
      ]
    }
  ],
  "has_next_page": true
}
```

### 实测结论

- 未预热直连：`400 / application/json / error_code=400016`
- `/hq` 预热后：**5/5 成功**
- `/` 预热后：仍然 `400016`
- 本轮样例参数下：**不需要 `md5__1038`**

### 接入建议

- 接口本身 **可用**。
- 但它更偏内容流 / 社区动态，**与 q_hunter 当前 A 股交易主链路相关性较弱**。
- 若后续要做舆情或社区热度实验，可作为低频旁路数据源；**当前不建议优先接入主工程**。

---

## 2.2 个股详情接口

### 接口名称

获取个股详情与快照字段。

### 请求地址

```http
GET https://stock.xueqiu.com/v5/stock/quote.json
```

### 参数

| 参数名      | 必选 | 类型     | 说明                   |
|----------|----|--------|----------------------|
| `symbol` | 是  | string | 标的代码，实测样例：`SH600519` |
| `extend` | 否  | string | 扩展信息，实测样例：`detail`   |

### 实测可用请求示例

```http
GET https://stock.xueqiu.com/v5/stock/quote.json?symbol=SH600519&extend=detail
```

### 返回示例

```json
{
  "data": {
    "market": {
      "region": "CN",
      "status": "已收盘"
    },
    "quote": {
      "symbol": "SH600519",
      "name": "贵州茅台",
      "current": 1445.0,
      "percent": -0.54,
      "volume": 2613234,
      "amount": 3782818260.0
    }
  },
  "error_code": 0,
  "error_description": ""
}
```

### 实测结论

- 未预热直连：`400 / application/json / error_code=400016`
- `/hq` 预热后：**5/5 成功**
- `/` 预热后：仍然 `400016`
- 返回结构稳定包含 `data.market`、`data.quote`、`data.others`、`data.tags`

### 接入建议

- 接口本身 **可用**。
- 可作为个股详情 / 快照的**旁路补充源**，例如盘后核对、低频字段补洞。
- **不建议替代当前实时快照主链路**：它依赖会话预热与匿名 cookie，非官方接口也没有 SLA 保证。

---

## 2.3 K 线接口

### 接口名称

获取个股 K 线数据。

### 请求地址

```http
GET https://stock.xueqiu.com/v5/stock/chart/kline.json
```

### 参数

| 参数名         | 必选 | 类型     | 说明                   |
|-------------|----|--------|----------------------|
| `symbol`    | 是  | string | 标的代码，实测样例：`SH600519` |
| `begin`     | 是  | int64  | 截止时间戳（毫秒）            |
| `period`    | 是  | string | 周期，实测样例：`day`        |
| `type`      | 是  | string | 方向，实测样例：`before`     |
| `count`     | 是  | int    | 返回条数，实测样例：`-5`       |
| `indicator` | 是  | string | 字段集，实测样例：`kline`     |

### 实测可用请求示例

```http
GET https://stock.xueqiu.com/v5/stock/chart/kline.json?symbol=SH600519&begin=1710950400000&period=day&type=before&count=-5&indicator=kline
```

### 返回示例

```json
{
  "data": {
    "symbol": "SH600519",
    "column": [
      "timestamp",
      "volume",
      "open",
      "high",
      "low",
      "close"
    ],
    "item": [
      [
        1710432000000,
        1783358,
        1593.0376,
        1611.5494,
        1592.5725,
        1597.6795
      ],
      [
        1710691200000,
        2605501,
        1595.3632,
        1599.8749,
        1580.4794,
        1589.0934
      ]
    ]
  },
  "error_code": 0,
  "error_description": ""
}
```

### 实测结论

- 未预热直连：`400 / application/json / error_code=400016`
- `/hq` 预热后：**5/5 成功**
- `/` 预热后：仍然 `400016`
- 本轮样例参数下 unsigned 可直接访问，不依赖 `md5__1038`

### 接入建议

- 接口本身 **可用**。
- 可作为研究或低频补数接口；若后续要做非主链路 K 线核对，它比搜索类接口可靠得多。
- **不建议替代当前分钟线 / 历史线主链路**，原因同样是会话依赖、稳定性未知、无官方 SLA。

---

## 2.4 热门股票榜接口

### 接口名称

获取热门股票榜单。

### 请求地址

```http
GET https://stock.xueqiu.com/v5/stock/hot_stock/list.json
```

### 参数

| 参数名     | 必选 | 类型  | 说明             |
|---------|----|-----|----------------|
| `size`  | 是  | int | 返回数量，实测样例：`3`  |
| `_type` | 是  | int | 榜单类型，实测样例：`10` |
| `type`  | 是  | int | 榜单类型，实测样例：`10` |

### 实测可用请求示例

```http
GET https://stock.xueqiu.com/v5/stock/hot_stock/list.json?size=3&_type=10&type=10
```

### 返回示例

```json
{
  "data": {
    "items": [
      {
        "symbol": "SH601899",
        "name": "紫金矿业",
        "current": 31.65,
        "percent": -2.07,
        "value": 2929.0
      }
    ],
    "items_size": 3
  },
  "error_code": 0,
  "error_description": ""
}
```

### 实测结论

- 未预热直连：`400 / application/json / error_code=400016`
- `/hq` 预热后：**5/5 成功**
- `/` 预热后：仍然 `400016`
- 返回结构稳定包含 `data.items`、`data.items_size`

### 接入建议

- 接口本身 **可用**。
- 适合作为**低频市场热度 / 关注度辅助因子**。
- 建议：**15 分钟缓存 + 短熔断**，仅作辅助信号，不放入交易必经主链路。

---

## 2.5 条件选股接口

### 接口名称

获取条件选股结果列表。

### 请求地址

```http
GET https://stock.xueqiu.com/v5/stock/screener/quote/list.json
```

### 参数

| 参数名        | 必选 | 类型     | 说明                  |
|------------|----|--------|---------------------|
| `page`     | 是  | int    | 页码，实测样例：`1`         |
| `size`     | 是  | int    | 每页数量，实测样例：`3`       |
| `order`    | 是  | string | 排序方向，实测样例：`desc`    |
| `order_by` | 是  | string | 排序字段，实测样例：`percent` |
| `market`   | 是  | string | 市场，实测样例：`CN`        |
| `type`     | 是  | string | 市场类型，实测样例：`sh_sz`   |

### 实测可用请求示例

```http
GET https://stock.xueqiu.com/v5/stock/screener/quote/list.json?page=1&size=3&order=desc&order_by=percent&market=CN&type=sh_sz
```

低频批量补空实测请求形态：

```http
GET https://stock.xueqiu.com/v5/stock/screener/quote/list.json?page=<n>&size=90&order=asc&order_by=symbol&market=CN&type=sh_sz
```

### 返回示例

```json
{
  "data": {
    "count": 5000,
    "list": [
      {
        "symbol": "SZ300827",
        "name": "上能电气",
        "current": 44.93,
        "percent": 20.01,
        "main_net_inflows": 772250499.0,
        "turnover_rate": 34.83
      }
    ]
  },
  "error_code": 0,
  "error_description": ""
}
```

### 实测结论

- 未预热直连：`400 / application/json / error_code=400016`
- `/hq` 预热后：**5/5 成功**
- `/` 预热后：仍然 `400016`
- 返回列表字段丰富，包含价格、涨跌幅、资金流、估值、换手等因子字段
- qh 服务器批量实测：56 页返回 5000 行，完整覆盖激进型主策略组 2026-04-24 的 1584 个 execution candidate；
  `total_shares` / `float_shares` 校验 1584/1584 有效
- 已部署并执行一次低频补空预热：`pages=56`、`fetched_rows=5000`、有效记录 5000、`updated_total_shares=4919`、
  `updated_float_shares=4919`、`errors=0`

### 接入建议

- 接口本身 **可用**。
- 这是当前最值得继续评估的雪球接口之一，可用于：
    - 候选股粗筛
    - 盘后排行榜补充
    - 低频增强因子
    - `security_instruments.total_shares` / `float_shares` 的低频批量补空
- 建议：**缓存 + 分页限流 + 短熔断**，仅作为增强层和低频批量辅源，不替代现有行情与选股主链路。
- 不要把它描述为 `free_share` / `free_shares` 来源；雪球返回的 `float_market_capital` 只用于交叉校验，不作为静态元数据落库。

---

## 3. 不可用 / 受限接口说明

## 3.1 搜索动态接口

### 请求地址

```http
GET https://xueqiu.com/query/v1/search/status.json
```

### 参数

| 参数名     | 必选 | 类型     | 说明              |
|---------|----|--------|-----------------|
| `q`     | 是  | string | 搜索关键词，实测样例：`腾讯` |
| `count` | 是  | int    | 返回条数，实测样例：`3`   |
| `page`  | 是  | int    | 页码，实测样例：`1`     |

### 实测请求示例

```http
GET https://xueqiu.com/query/v1/search/status.json?q=%E8%85%BE%E8%AE%AF&count=3&page=1
```

### 实测结果

- 未预热直连：返回 `200 / text/html` challenge 页
- `/hq` 预热后：**0/5 成功**
- `/` 预热后：同样失败
- 失败特征稳定：HTML 中包含 `renderData` 等挑战页标记

### 结论

- **不可作为 q_hunter 的可用搜索 / 舆情接口接入。**
- 它不是简单的 `400016` 会话问题，而是**更强的 WAF challenge**；至少当前 qh 环境下，不能按行情类接口的策略复用。

---

## 4. 对 q_hunter 的接入建议

### 4.1 不建议替换的主链路

- 实时快照：继续使用 **bridge `/quotes/snapshot` + PyTDX + 现有降级链路**
- 分钟线 / 历史线：继续使用 **GM + BaoStock + 现有回退链路**
- 搜索 / 舆情：当前**不要接入雪球搜索接口**

### 4.2 值得继续评估的接口

按优先级：

1. **`v5/stock/screener/quote/list.json`**
    - 可作为候选股粗筛、增强因子来源，以及 `total_shares` / `float_shares` 的低频批量辅源
    - 字段丰富，含涨跌幅、换手、主力净流入等信息；股本字段已在 qh 服务器批量实测覆盖当前激进组 execution candidates
    - 建议：分页限流 + 缓存，不进盘中实时主链路

2. **`v5/stock/hot_stock/list.json`**
    - 可作为市场热度 / 关注度辅助信号
    - 适合低频热榜、主题热度观测

3. **`v5/stock/quote.json`**
    - 可作为低频详情补充、单标的股本字段兜底或旁路核对源
    - 不适合直接承担实时行情主链路

4. **`v5/stock/chart/kline.json`**
    - 可作研究或补洞用途
    - 不建议替换现有历史 / 分钟线来源

### 4.3 当前推荐方案

**推荐把 `screener` 作为股本字段低频批量辅源和辅助因子来源，把 `quote detail` 作为单标的兜底 / 校验源；其他接口暂不进入主链路替换范围。
**

理由：

- qh 实测可用接口都依赖 `/hq` 预热与匿名 cookie
- 非官方接口无 SLA，不适合作为高频、关键、必经路径
- `screener` / `hot_stock` 的增量价值高于 `quote` / `kline` / `fundx`
- qh 当前 `security_instruments` 中 6 位股票代码 5511 条，`total_shares` 和 `float_shares` 覆盖各 4920 条；这是低频补空增强后的状态，
  仍需覆盖率、新鲜度、异常率与缺失处理策略达标后，才能把相关市值过滤称为严格 hard ready

---

## 5. 注意事项

1. 这些接口均为 **非官方接口**，无 SLA 保证，随时可能改访问条件。
2. qh 环境下的关键前置条件：
    - **先访问 `https://xueqiu.com/hq`**
    - 带浏览器风格请求头
    - 使用预热后拿到的匿名 cookie 访问 API
3. 失败时要区分两类情况：
    - `application/json + error_code=400016`：匿名会话不完整
    - `text/html` 且包含 `renderData` 等挑战页标记：命中 challenge 页
4. 对 q_hunter：
    - **可用接口仅做辅助因子或旁路数据**
    - **不要把雪球非官方接口放入首选 / 回退 / 熔断兜底主链路**
    - **不要把雪球描述为盘中实时依赖或静态元数据主源**；screener 是 `total_shares` / `float_shares` 低频批量辅源，quote
      detail 是单标的兜底 / 校验源
