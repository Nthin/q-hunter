# StockDB 公共 MCP 全链路退役方案（2026-08-20）

## 0. 裁决

**退役公共服务器 StockDB MCP 全链路（tick + 非 tick 共 9 维度）**：生产配置关闭 + 代码清理。
保留本地 StockDB 引擎链路（gmtrade_bridge 代理的日K/复权/换手，`StockDBProvider`），不受本方案影响。

裁决人：用户（2026-08-20，基于维护者官方定性「公共无鉴权服务器仅供测试，触发风控后返回随机 mock」+ 本文证据表）。

## 1. 证据表（2026-08-19 22:02 → 08-20 11:11，双 IP 交叉实测）

| # | 事实 | 证据 |
|---|---|---|
| E1 | qh 生产 `stockdb_mcp_base_url=http://8.138.149.215:7898/mcp`，即公共服务器 | qh 容器 settings 读回 |
| E2 | 7898 MCP 对 qh TCP 拒连 | qh 容器 requests 实测 Connection refused（08-19 21:40 与 08-20 11:11 两次） |
| E3 | 7898 MCP 对干净 IP（Mac 家宽）也 503 "Unable to connect" | Mac curl 实测（08-19 21:43、08-20 11:11）——服务端级故障，与 IP 无关 |
| E4 | 7899 远程对已风控 IP 返回定制 decoy 假数据 | bridge 家宽：`600702` → `800752` + OHLC 扰动（08-20 10:22）；qh：`date 20260818→20360817`、`high 36.54→86.55`（08-20 11:03）；同刻 Mac 干净 IP 返回真值 |
| E5 | 12328 在线 API 测试期配额（~2000 次）隔夜不重置 | Windows 四轮实测全被「测试期超2000次」横幅挡住（08-19 22:02/22:53、08-20 09:22/10:22） |
| E6 | realticks 公共流盘中无数据（当日中断）且收盘即清 | 三 IP 盘中实测空（08-20 10:22/10:57/11:03）+ 盘后多窗口空 |
| E7 | 维护者官方定性：公共服务器仅供测试，风控后随机 mock（`[cache_decoy][120.227.23.xxx]`） | 官网 notice 页 |
| E8 | 现网 MCP 拒连期间系统已优雅降级 | 08-19 巡检 risks=[]；tick 东财 17258 次/日全 ok；billboard AkShare 主源正常 |

**核心风险模型**：E4+E7 → 服务器恢复可达后，MCP 返回的可能是 mock 数据。itick 新鲜度门禁能挡日期漂移型 decoy，挡不住「时间戳正常+数值扰动」型（E4 实测形态）。money_flow（main_money_flow 策略主链输入）无值级 diff 挡板 → 恢复后 mock 直接驱动策略。保留 = 承担静默假数据风险，收益为零（E8：降级路径已验证）。

## 2. 清理范围

### 2.1 整文件删除（6 个）
| 文件 | 说明 |
|---|---|
| `app/services/data/stockdb_mcp_provider.py` | MCP client/provider（1726 行） |
| `app/services/data/stockdb_mcp_shadow_service.py` | 探测矩阵/验收 shadow |
| `app/services/data/stockdb_mcp_mirror_store.py` | 镜像读写 store |
| `app/services/stockdb_mcp_mirror_service.py` | 每夜镜像调度 |
| `scripts/stockdb_mcp_probe.py` | 探测脚本 |
| `scripts/stockdb_mcp_tick_research.py` | tick 研究脚本 |

### 2.2 保留文件内的分支删除
| 文件 | 改动 |
|---|---|
| `app/main.py` | 去掉 mirror scheduler import/startup/shutdown |
| `app/api/system_health.py` | 删 `/api/system/stockdb-mcp-observe` 端点及 MCP 状态装配 |
| `app/services/display_status.py` | 删 StockDBMcpShadowService 调用与 `stockdb_mcp_*` reason_code 装配 |
| `app/services/strategy_runtime.py` | 删 mirror_store billboard 读取点（billboard 主源 AkShare 路径保留） |
| `app/services/paper_trading_daily.py` | 删 mirror_store 读取点 |
| `app/services/data/akshare_market_flow_provider.py` | 删 `billboard_prefer_mirror` 分支与 mirror 读取（等价于 false 路径） |
| `app/services/data/event_provider.py` | 删 mirror_store index 读取点；`source` 默认值 `stockdb_mcp` 改为主源 |
| `app/services/data/itick_provider.py` | 删 MCP 分支/`get_last_tick`/`get_order_book_snapshot`（无外部调用方），保留东财分支为唯一后端 |
| `app/services/data/tick_data_coordinator.py` | 删 `stockdb_mcp_circuit_cooldown_seconds` 读取点 |
| `app/core/config.py` | 删全部 `stockdb_mcp_*` 开关（~31 处）；`eastmoney_*` 保留 |
| `app/services/field_data_contracts.py` | 删/改 `*.stockdb_mcp` 契约条目为主源描述 |
| `app/static/index.html`、`app/static/app.js` | MCP 相关 UI 文案/状态卡片 |
| `.agents/skills/q-hunter-daily-ops/SKILL.md` + `scripts/check_qh_daily_ops.py` | 删 stockdb_mcp 巡检节，改为「已退役」口径 |
| `docs/common/architecture.md`、`docs/common/strategy-enablement-analysis.md`、`docs/datasource/data-source-registry.md`、`docs/datasource/free-stockdb-datasource-api.md`、`docs/datasource/eastmoney-datasource-api.md` | 文档同步：MCP 维度标注已退役（2026-08-20），保留历史接入描述 |
| `docs/harness/stockdb-mcp-integration-plan-20260730.md`、`stockdb-balanced-production-adjustment-plan-20260803.md`、`eastmoney-fallback-integration-*-20260812.md`、`free-stockdb-upgrade-plan-20260713.md` | 历史方案文档，头部加「已于 2026-08-20 退役」标注，不重写正文 |

### 2.3 保留面（明确不动）
- **`app/services/stockdb_mcp_group_migration.py`**：纯策略组配置迁移（main_money_flow 成员补齐），无网络行为、与 MCP 通道无关，仅模块名含 mcp。保留功能；列为合法残留（后续可选改名）。
- **DB 模型与表**：`BillboardDaily`/`IndexWeightSnapshot`/`IndexConstituentEvent` 为多源共用表（AkShare 也写 billboard_daily），且 `stockdb_mcp_task_checkpoints` 已有历史数据。**不删模型、不执行 DROP**；孤儿表数据无害、可回滚。
- **本地 StockDB 链路**：`StockDBProvider`/bridge `/stockdb/*` 端点全部保留。

## 3. 执行阶段

- **Phase 1 生产关闭（今日收盘后）**：qh `.env` 删/置 false 全部 `STOCKDB_MCP_*` → 重启容器（避开盘中）→ 读回验证。
- **Phase 2 代码清理（本地仓）**：按 §2 清单执行；`py_compile` + `python -c "import app.main"` + 全量 grep `stockdb_mcp` 逐条分类（应保留：group_migration、DB 注释、本 plan 等历史文档）。
- **Phase 3 部署与验收（#2228）**：`deploy_remote.sh` 部署后读回：`/health` ok；`/api/system/stockdb-mcp-observe` 404；容器日志无 mirror 调度启动；次日业务夜 dragon_tiger/money_flow 主链正常（东财/AkShare）。

## 4. 风险与回滚
- 行为等价性：MCP 拒连期间所有消费方已在走降级路径（E8），关闭开关+删代码不引入新降级。
- 回滚：git revert + `.env` 恢复（镜像表数据未动）。
- 残余风险：billboard 横向样本不足（现状已存在，与本次无关）。
