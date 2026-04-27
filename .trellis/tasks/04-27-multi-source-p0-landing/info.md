# Task Info — Multi-source P0 Landing

## Entry points

- **权威落地计划（必读）**：`docs/datasource/enhancement/2026-04-27-p0-implementation-plan.md`
- **上游研究**：`docs/datasource/enhancement/2026-04-27-multi-source-enhancement-research.md`
- **PRD**：`./prd.md`（同目录）

## 关键源码索引

| 路径 | 角色 |
| --- | --- |
| `app/services/data/sina_realtime_provider.py` | 已有 `SinaRealtimeProvider`；冷却升级目标 |
| `app/services/data/realtime_market.py` | `RealtimeMarketDataProvider` + `_SimpleCircuitBreaker` + `bridge_quote_breaker`；P0-1 集成核心 |
| `app/services/data/provider_base.py` | `ProviderStatus` / `ProviderResult` 协议 |
| `app/services/data/akshare_provider.py` | 现有 `get_stock_money_flow`（`fflow/kline/get`）；P0-2 新方法挂载位置 |
| `app/services/field_data_contracts.py` | `FIELD_DATA_CONTRACTS`、`FieldDataContract`；字段契约登记目标 |
| `app/services/data/rate_limiter.py` | 限流工具，可放置共享冷却分桶工具 |

## 落地后必须回写的文档

- `docs/datasource/data-source-registry.md`：追加新浪 / 腾讯 / 东财实时快照与五项 EM 接口章节。
- `docs/datasource/eastmoney-datasource-api.md`：回写 `ulist.np/get` 状态、`UPDATE_DATE` 警告。

## 验真环境（强制）

- 所有 qh 验真必须在 `ssh qh` 的 `q_hunter_app` 容器内执行。
- 本地 / ali / 阿里云结果一律不算数；不得引用历史 ali 结论。
