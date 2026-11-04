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

## 5. 收尾：残留测试面清理（2026-09-16）

§2 的删除清单只覆盖生产代码，**被测代码的同源测试文件未同步处理**，导致 3 个测试文件自 08-20 起一直 collection error（import 已删模块 ⇒ pytest 直接收集失败）。本次收尾：

| 文件 | 处置 | 依据 |
|---|---|---|
| `tests/test_stockdb_mcp_provider.py` | 删除（27 例） | 整文件 import 已删的 `app.services.data.stockdb_mcp_provider` |
| `tests/test_stockdb_mcp_shadow.py` | 删除（25 例） | 整文件 import 已删的 `data.stockdb_mcp_shadow_service` 与 `stockdb_mcp_mirror_service.in_trading_window` |
| `tests/test_stockdb_mcp_mirror.py` | 删除（52 例），提取 11 例为 `tests/test_stockdb_mcp_mirror_store.py` | 41 例针对已删写入路径 / `StockDBMcpMirrorService` / `Scheduler`；11 例只覆盖**仍被生产消费**的读取面 |

保留的 11 例覆盖：`normalize_money_flow_row` 归一化、`load_money_flow_latest` 的 lag / 未来数据穿越 / 缺失降级、`trade_day_lag` 回退、`_with_money_flow_loader` 恒注入、`compute_money_flow_main` 因子降级与成功。

**播种方式变更**：原用例用 `store.upsert_money_flow_rows` 造数，该方法已随写入面删除；新文件改为 raw SQL `INSERT INTO money_flow_daily`（注意 `fetched_at` 是 Python 侧 default，绕过 ORM 必须显式赋值）。

**验收**：`pytest --collect-only` 全仓 **0 collection error**（678 examples）；新文件 11 例全绿。仓内剩余 22 例失败集中在 `test_paper_trading_attribution` / `test_paper_trading_retry` / `test_score_normalization` / `test_signal_aggregator` / `test_strategy_time_stop`，与本退役无关，属既有问题（已用 stash 对照确认）。

### 5.1 保留面澄清（易误解）
- `app/services/data/stockdb_mcp_mirror_store.py` **仍在生产**：模块 docstring 已声明只保留被消费的读取函数；`app/services/strategy_runtime.py:938` 与 `app/services/data/event_provider.py:1177` 仍在 import 它。**不要**因模块名含 `mcp` 而删除。
- `app/services/stockdb_mcp_group_migration.py`：同 §2.3，纯策略组配置迁移，保留。


## 6. iTick 能力状态口径修订（2026-11-04）

### 6.1 依据与裁决

用户指出持续固定 `degraded` 不能说明数据质量，要求根据实际运行情况调整。qh 2026-11-04 11:08 只读采集读回：会话 5 的上一完成周期 `5:2026-11-04:1107` 有 `http_requests=77`、`fresh=77`、`cache=323`、`timeouts=0`、`provider_error_counts={}`，预取 `200/200` 有效；客户端累计 `tick.ok=44674`、`tick.http_error=0`，tick 熔断关闭。前者仅证明该完成周期可用，后者是进程累计，均不扩大为全天或所有标的质量通过。

裁决：`provider_manifest.itick` 与其它 provider 一致，作为**能力启用标签**，两个东财开关均开启时由固定 `degraded` 改为 `active`（正常启用），任一关闭仍为 `unavailable`。不新增网络探测、不新增配置，不把此标签解释为当前上游健康或实时 SLA 承诺。原“无当前进程正向证据不得报健康”的规则继续适用于实际健康判断，而非能力启用标签。

### 6.2 最小实现与生效边界

- `ITickProvider.backend_status()` 为唯一能力状态来源；建会话与盘中周期收尾同源调用。
- 新会话直接记录新口径；已有运行会话在下一个正常完成的盘中周期随原事务更新 `provider_manifest.itick`，保留其它 provider 字段。不重建会话、不执行数据库迁移或手工改表；暂停/关闭会话不主动重写，恢复运行后再随正常周期更新。
- 这是 `provider_manifest.itick` 的运行能力标签刷新，不改变冻结的策略成员、参数、策略指纹或动作政策。
- **请求级状态保持不变**：有效东财逐笔仍返回 `ProviderStatus.DEGRADED` 且可用；请求异常、无数据、日期不符或超过 15 分钟新鲜度门禁仍返回 `MISSING_DATA` 且清空数据。
- 日常巡检与盘后验证两个 project skill 同步使用该口径：不再仅因旧快照 `itick=degraded` 生成数据质量观察项；`active` 也不能作为数据质量 PASS。真实质量继续依据完成周期时间、`fresh/cache`、HTTP/provider 错误、超时、新鲜度和源冷却判断。盘后须注明周期与目标交易日，最近完成周期不得冒充全天质量；旧标签按部署版本、会话状态和完成周期核对，不重写冻结证据。

### 6.3 验证与发布约束

本地验证覆盖开关组合、有效数据不被升级为请求级 OK、新鲜度/失败路径、旧会话收尾后从独立数据库 Session 读回并保留其它字段。2026-11-04 已通过修改文件 `py_compile`；`tests/test_tick_data_coordinator.py`、`tests/test_paper_service_layering.py`、`tests/test_strategy_intraday_executability.py` 合计 **57 passed**。AFT diagnostics 被项目配置关闭，未作为静态诊断通过依据。

部署后须再从生产会话 API 读回 `active` 及同周期诊断，不能把本地测试当生产验收。本地实现阶段未代用户部署，也未更改生产开关或历史会话数据。

2026-11-04 用户手动部署后，11:44 只读核验：镜像 `q-hunter:20261104-113702-ba4e662`，容器 11:42:50 CST 启动；独立 Python 进程 `backend_status=active`，部署代码的有效/陈旧样本分别返回 `DEGRADED/available=true` 与 `MISSING_DATA/data=None`（无网络请求、无数据库写入）。会话 5 的 API 与独立数据库只读事务均仍为 `itick=degraded`，最近完成周期为部署前 `5:2026-11-04:1129`（11:30:03 CST）；调度器午休 `standby_market_closed`，新进程尚无盘中 worker 完成记录。当时仅确认新代码已安装，尚待午后自然周期刷新验收，未将旧周期诊断当部署后健康结论。

13:04 CST 复核通过：原会话 5 未重建，API 与容器内独立 Python 进程（只读事务 `transaction_read_only=on`）读回完全一致，均为 `provider_manifest.itick=active`，完成时点 13:03:45.787714 CST，周期 `5:2026-11-04:1302`，`runtime_versions.deployment.revision=ba4e662846b6f815a41d5e260bc164cbb1ed0a08`。完成周期的协调器快照为真实 `http_requests=129`、`fresh=129`、`cache=71`、`timeouts=0`、`provider_error_counts={}`、`budget_exhausted=0`、`cycle_duration_seconds=44.605`；仅说明该周期有有效数据，不外推全天。13:04 巡检的效能摘要耗时/ratio 回显为 0，与已完成协调器快照不一致，因此未采用其自动 PASS 作为耗时验收，也不把可能已进入次周期的负载字段强行归到该完成周期。**裁决：新版本已部署，原运行会话自然刷新并持久化生效。** 定时核查首次因 Docker 纳秒时间解析失败，修正解析精度后立即重跑成功，属于核查脚本问题而非生产失败；未触发交易或写库。
