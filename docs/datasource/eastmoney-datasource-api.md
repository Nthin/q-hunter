# 东方财富非官方 API 实测文档（ali 环境）

> 更新时间：2026-04-14  
> 测试位置：ali 现网 `q_hunter_app` 容器内  
> 测试方式：服务端直连，单接口多轮（5 轮）重复探测  
> 推荐请求头：`User-Agent: Mozilla/5.0`，`Referer: https://quote.eastmoney.com/`

## 1. 实测结论总览

### 1.1 可用接口

| 接口                                                                    | 用途     |   实测结果 | 备注                 |
|-----------------------------------------------------------------------|--------|-------:|--------------------|
| `https://push2.eastmoney.com/api/qt/stock/fflow/kline/get`            | 个股资金流向 | 5/5 成功 | 需补齐参数；服务端建议不传 `cb` |
| `https://data.eastmoney.com/dataapi/bkzj/getbkzj`                     | 板块资金流向 | 5/5 成功 | 可用于低频板块资金面辅助分析     |
| `https://fundgz.1234567.com.cn/js/{基金代码}.js`                          | 基金实时估值 | 5/5 成功 | 与当前 A 股交易主流程无关     |
| `https://fundsuggest.eastmoney.com/FundSearch/api/FundSearchAPI.ashx` | 基金搜索   | 5/5 成功 | 与当前 A 股交易主流程无关     |

### 1.2 不可用 / 不建议接入接口

| 接口                                                         | 用途     |   实测结果 | 备注                      |
|------------------------------------------------------------|--------|-------:|-------------------------|
| `https://push2.eastmoney.com/api/qt/ulist.np/get`          | 股票实时行情 | 0/5 成功 | 稳定 `RemoteDisconnected` |
| `https://fundmobapi.eastmoney.com/FundMNewApi/FundMNFInfo` | 基金详情   | 0/5 成功 | 稳定返回 `ErrCode=61136`    |

### 1.3 总体判断

1. **不是整个 Eastmoney 域名被屏蔽**：同属 `push2.eastmoney.com`，`ulist.np/get` 不通，但 `stock/fflow/kline/get` 可用。
2. **当前 ali 环境更像是“接口级差异”而非“域名级封禁”**。
3. **对 q_hunter 而言，可考虑接入的只有低频辅助因子类接口**，不建议再尝试用 Eastmoney 代替实时行情主链路。

---

## 2. 可用接口说明

## 2.1 个股资金流向接口

### 接口名称

获取个股资金流向 K 线数据。

### 请求地址

```http
GET https://push2.eastmoney.com/api/qt/stock/fflow/kline/get
```

### 必填/推荐参数

| 参数名       | 必选 | 类型     | 说明                                                       |
|-----------|----|--------|----------------------------------------------------------|
| `secid`   | 是  | string | 证券代码，格式：`市场.代码`，如 `1.600519`、`0.000001`                  |
| `klt`     | 是  | int    | K 线粒度，实测可用值 `1`（1 分钟）                                    |
| `lmt`     | 是  | int    | 返回条数限制，如 `5`                                             |
| `fields1` | 是  | string | 元信息字段，实测可用：`f1,f2,f3,f7`                                 |
| `fields2` | 是  | string | K 线字段，实测可用：`f51,f52,f53,f54,f55,f56`                     |
| `ut`      | 是  | string | Eastmoney 常见固定签名，实测可用：`b2884a393a59ad64002292a3e90d46a5` |
| `cb`      | 否  | string | JSONP 回调名；**服务端建议不传**，直接拿 JSON                           |

### 实测可用请求示例

```http
GET https://push2.eastmoney.com/api/qt/stock/fflow/kline/get?secid=1.600519&klt=1&lmt=5&fields1=f1,f2,f3,f7&fields2=f51,f52,f53,f54,f55,f56&ut=b2884a393a59ad64002292a3e90d46a5
```

### 返回示例

```json
{
  "rc": 0,
  "data": {
    "code": "600519",
    "market": 1,
    "name": "贵州茅台",
    "klines": [
      "2026-04-14 14:56,-225279512.0,-155708.0,225290539.0,-247501066.0,22221554.0",
      "2026-04-14 14:57,-221951576.0,-1557.0,221953133.0,-235000000.0,13046867.0"
    ]
  }
}
```

### 接入建议

- **可考虑接入** q_hunter，定位为：
    - 个股主力净流入辅助因子
    - 盘中/盘后候选股增强打分
- **不能替代**：
    - 实时行情快照
    - 北向持股统计
    - 龙虎榜
- 建议：**15 分钟缓存 + 短熔断**，仅作辅助因子，不进入主链路必经路径。

---

## 2.2 板块资金流向接口

### 接口名称

获取板块资金流向数据。

### 请求地址

```http
GET https://data.eastmoney.com/dataapi/bkzj/getbkzj
```

### 参数

| 参数名    | 必选 | 类型     | 说明                                                           |
|--------|----|--------|--------------------------------------------------------------|
| `key`  | 是  | string | 资金流向时间维度：`f62`=今日，`f164`=5 日，`f174`=10 日                     |
| `code` | 是  | string | 板块分类：`m:90+s:4`=行业，`m:90+e:4`=概念，`m:90+t:3`=主题，`m:90+t:1`=地域 |

### 响应示例

```json
{
  "data": {
    "diff": [
      {
        "f12": "BK0159",
        "f14": "江苏板块",
        "f62": 582064288,
        "f164": -416584320,
        "f174": -1208234560
      }
    ]
  }
}
```

### 接入建议

- **可考虑接入**，定位为板块热度/资金面辅助因子。
- **不能替代** `industry_board_map` / 行业成分股映射。
- Eastmoney `BK` 板块代码与现有 BaoStock 行业分类不是同一体系，若接入需额外做名称映射。

---

## 2.3 基金实时估值接口

### 请求地址

```http
GET https://fundgz.1234567.com.cn/js/{基金代码}.js
```

### 返回示例

```javascript
jsonpgz({
  "fundcode": "018957",
  "name": "中航机遇领航混合发起C",
  "jzrq": "2026-04-10",
  "dwjz": "4.1799",
  "gsz": "4.1999",
  "gszzl": "0.48",
  "gztime": "2026-04-13 11:05"
});
```

### 接入建议

- 接口本身 **可用**。
- 但 **与当前 q_hunter A 股交易主流程无直接关系**，不建议接入当前主工程。

---

## 2.4 基金搜索接口

### 请求地址

```http
GET https://fundsuggest.eastmoney.com/FundSearch/api/FundSearchAPI.ashx
```

### 参数

| 参数名   | 必选 | 类型     | 说明      |
|-------|----|--------|---------|
| `m`   | 是  | int    | 固定值 `9` |
| `key` | 是  | string | 搜索关键词   |

### 返回示例

```json
{
  "Datas": [
    {
      "CODE": "008569",
      "NAME": "中航瑞智纯债A",
      "FTYPE": "债券型-长债"
    }
  ]
}
```

### 接入建议

- 接口本身 **可用**。
- 但 **与当前 q_hunter A 股交易主流程无直接关系**，不建议接入当前主工程。

---

## 3. 不可用接口说明

## 3.1 股票实时行情接口

### 请求地址

```http
GET https://push2.eastmoney.com/api/qt/ulist.np/get
```

### 结果

- ali 实测 **0/5 成功**
- 稳定报错：
    - `RemoteDisconnected('Remote end closed connection without response')`

### 结论

- **不可用于 q_hunter 实时行情链路**
- 不应再作为实时快照首选、回退或熔断兜底

---

## 3.2 基金信息接口

### 请求地址

```http
GET https://fundmobapi.eastmoney.com/FundMNewApi/FundMNFInfo
```

### 参数

| 参数名        | 必选 | 类型     | 说明           |
|------------|----|--------|--------------|
| `Fcodes`   | 是  | string | 基金代码，多个用逗号分隔 |
| `pageSize` | 否  | int    | 每页数量         |

### 实测响应

```json
{
  "Datas": null,
  "ErrCode": 61136,
  "Success": false,
  "ErrMsg": "网络繁忙，请稍后重试！"
}
```

### 结论

- ali 实测 **0/5 成功**
- 不是简单网络失败，而是**业务层稳定失败**
- **不建议接入**

---

## 4. 对 q_hunter 的替代方案评估

### 4.1 不建议替换的主链路

- 实时快照：继续使用 **bridge `/quotes/snapshot` + PyTDX**
- 分钟线/历史：继续使用 **GM + BaoStock + 现有回退链路**
- 行业映射：继续使用 **BaoStock**

### 4.2 唯一值得继续评估的新增接口

按优先级：

1. **`qt/stock/fflow/kline/get`**
    - 可作为个股资金流向辅助因子
    - 推荐：15 分钟缓存 + 15 分钟短熔断
    - 仅用于增强打分，不作为强依赖

2. **`dataapi/bkzj/getbkzj`**
    - 可作为板块资金流向辅助因子
    - 需要额外处理 Eastmoney `BK` 板块名称/代码映射
    - ROI 低于个股资金流向接口

### 4.3 当前推荐方案

**推荐仅继续推进 `qt/stock/fflow/kline/get` 的低频辅助因子接入。**

理由：

- ali 端多轮实测稳定
- 不依赖已失效的 Eastmoney 实时行情链路
- 可作为信号增强，但不会污染主交易链路

---

## 5. 注意事项

1. 这些接口均为 **非官方接口**，无 SLA 保证。
2. 服务端调用建议：
    - 使用浏览器请求头
    - 合理缓存
    - 失败后短熔断
3. 对 q_hunter：
    - **可用接口只做辅助因子，不做主链路替换**
    - **不可用接口不再进入首选/回退/熔断兜底路径**
