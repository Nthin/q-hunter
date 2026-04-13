# 掘金 Bridge 替代免费数据源方案

## Context

项目已通过 frp 打通了 ali 云服务器（47001端口）到 Windows 上的 gmtrade-bridge 服务（4400端口）。目前项目使用多个免费数据源（AkShare/新浪、BaoStock、PyTDX、东方财富、巨潮），这些数据源存在：
- **并发限制**：AkShare 需 200ms 限速，请求超时频��
- **IP 封锁**：东方财富 `stock_zh_a_spot_em` 已有熔断器保护（说明经常被封）、`ulist.np/get` 作为兜底
- **云服务器不可用**：PyTDX 连接不稳定需冷却机制、BaoStock 需 login

掘金 SDK 通过 bridge 可提供：实时行情、历史K线、交易日历、标的信息、指数成分股等，且稳定不限速。

## 现状数据源分析

| 数据类型 | 当前数据源 | 风险等级 | 掘金可替代 |
|---------|-----------|---------|-----------|
| **历史日线** | AkShare (新浪源 `stock_zh_a_daily`) | 高 - 限速+封锁 | **是** - `bridge.get_market_history` |
| **盘中分钟线** | AkShare (`stock_zh_a_hist_min_em`) | 高 - 仅当日+东财封锁 | **是** - `bridge.get_market_history` / `get_market_history_n` |
| **历史分钟线** | BaoStock (`query_history_k_data_plus`) | 中 - 需登录+限速 | **是** - `bridge.get_market_history` |
| **实时行情快照** | bridge → PyTDX → AkShare (三级降级) | 高 - PyTDX不稳、AkShare封锁 | **已有** - bridge 已是首选 |
| **交易日历** | AkShare (`tool_trade_date_hist_sina`) | 中 - 限速 | **是** - `bridge.get_trading_dates` |
| **A 股列表** | AkShare (`stock_info_a_code_name` → `stock_zh_a_spot_em`) | 高 - 二级降级 | **是** - `bridge.get_instrumentinfos` |
| **指数成分股** | AkShare (`index_stock_cons_csindex`) | 中 - 限速 | **是** - `bridge.get_index_constituents` |
| **北向资金** | AkShare (`stock_hsgt_hist_em`/`stock_hsgt_stock_statistics_em`) | 中 | **否** - 掘金无此接口 |
| **龙虎榜** | AkShare (`stock_lhb_detail_em`) | 中 | **否** - 掘金无此接口 |
| **公告** | 巨潮 (`cninfo`) + AkShare 降级 | 低 | **否** - 掘金无此接口 |
| **行业板块映射** | AkShare (`stock_board_industry_*`) → BaoStock | 高 - 大量请求 | **否** - 掘金无此接口 |
| **流通股本** | PyTDX (`get_finance_info`) | 中 | **否** - 掘金无此接口 |

## 替代方案

在 `BridgeAdapter` 中已有 `get_market_history`、`get_market_history_n`、`get_trading_dates`、`get_instrumentinfos`、`get_index_constituents` 等方法。需要新增一个 `GmProvider`，实现 `MarketDataProvider` 协议，作为 AkShare/BaoStock 的上游优先数据源。

### 实现策略：新增 GmProvider + 修改现有 provider 的降级链路

#### 1. 新增 `app/services/data/gm_provider.py`

实现 `MarketDataProvider` 协议，封装对 `BridgeAdapter` 的行情/标的/日历调用，返回统一的 `ProviderResult`。

提供以下方法：
- `get_daily_bars(symbol, start_date, end_date, adjust)` → 调用 `bridge.get_market_history(frequency="1d")`
- `get_minute_bars(symbol, trade_date, freq)` → 调用 `bridge.get_market_history(frequency=freq)`
- `get_trade_calendar(start_date, end_date, exchange)` → 调用 `bridge.get_trading_dates(exchange, start_date, end_date)`
- `get_stock_list()` → 调用 `bridge.get_instrumentinfos(symbols="SHSE.*,SZSE.*")` 或通过板块查询获取
- `get_index_constituents(index_code)` → 调用 `bridge.get_index_constituents(index_symbol)`

关键细节：
- bridge 返回 JSON 列表，需转为 pandas DataFrame，列名对齐 AkShare 的输出契约
- adjust 参数映射：`hfq` → `adjust=1`（后复权）, `qfq` → `adjust=2`（前复权）
- 频率映射：`1min`/`5min` → `"60s"`/`"300s"` 或 `"1d"` 等掘金频率格式
- symbol 转换已在 BridgeAdapter 中 `_to_gm_symbol` 处理

#### 2. 修改 `app/services/data/akshare_provider.py`

在 `get_daily_bars`、`get_trade_calendar`、`get_stock_list` 方法中，**在调用 AkShare API 之前**，先尝试通过 GmProvider 获取数据。GmProvider 成功则直接返回，失败则降级到原 AkShare 链路。

#### 3. 修改 `app/services/data/baostock_provider.py`

在 `get_minute_bars` 中，**在调用 BaoStock API 之前**，先尝试通过 GmProvider 获取分钟线。

#### 4. 修改 `app/services/data/realtime_market.py`

`get_minute_bars` 方法中，在 PyTDX → BaoStock 之前加入 GmProvider 层。
`get_snapshot` 中 bridge 快照已是最优先，保持不变。

#### 5. 配置变更 (`app/core/config.py`)

- 新增 `gm_provider_enabled: bool = True` 开关
- `gmtrade_bridge_base_url` 默认值改为 `http://127.0.0.1:47001`（frp 映射端口）

### 不替代的部分（保留原数据源）

- **北向资金**、**龙虎榜**、**公告**、**行业板块映射**、**流通股本** — 掘金 SDK 不提供这些数据
- **实时行情快照** — bridge 已是第一优先级，无需改动

## 关键文件

| 文件 | 操作 |
|------|------|
| `app/services/data/gm_provider.py` | **新增** - GM 数据 provider |
| `app/services/data/akshare_provider.py` | **修改** - 日线/日历/股票列表加 GM 前置 |
| `app/services/data/baostock_provider.py` | **修改** - 分钟线加 GM 前置 |
| `app/services/data/realtime_market.py` | **修改** - 分钟线加 GM 前置 |
| `app/core/config.py` | **修改** - 加 `gm_provider_enabled` 开关 |
| `app/services/bridge_adapter.py` | **不变** - 已有所需方法 |

## 验证方式

1. 启动服务后调用 `/api/bridge/health` 确认 bridge 连通
2. 触发回测或模拟交易流程，确认日线/分钟线数据走 GM 通道（查看日志 `source: gm_provider`）
3. 关闭 `gm_provider_enabled`，确认降级到 AkShare/BaoStock 正常工作
