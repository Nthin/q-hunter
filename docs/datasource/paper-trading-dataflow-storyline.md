# 模拟交易数据源故事线：开盘前、盘中、开盘后

本文按模拟交易一天内的执行顺序，梳理各时间节点请求的数据源、请求内容、落盘情况、用途、降级链路和近期稳定性。当前结论以 `docs/datasource/` 既有登记、代码现状和 2026-04-24 现网排查结果为准。

## 总体原则

1. **盘中热路径只应依赖低延迟数据**：账户/持仓/订单、实时 L1 行情、已落盘日线、已生成候选池。公告、北向、龙虎榜、板块映射、分钟线等重数据应优先盘前或盘后缓存。
2. **下单前价格以 gmtrade bridge 为准**：全候选评估不全量请求 bridge；只有待买、待卖或持仓标的才请求 bridge 快照确认价格。
3. **候选池和低频因子尽量落盘或缓存**：`daily_bars`、`security_instruments`、候选快照、决策快照和交易记录应作为盘中执行的主要输入与审计依据。
4. **外部数据源不可阻塞盘中轮次**：PyTDX、Sina、AkShare、CnInfo、雪球、东财、同花顺等外部源失败时只能降级、跳过或使用缓存，不能让 worker 卡死。

## 故事线总览

| 时间节点 | 主要入口 | 请求重点 | 是否适合盘中热路径 | 核心风险 |
| --- | --- | --- | --- | --- |
| 开盘前准备 | 候选池快照、日线缓存、股票列表更新 | 股票列表、交易日历、日线、上市日期、股本、市值派生、执行预筛 | 否，低频准备 | 股本覆盖已改善，但仍需新鲜度与异常率治理 |
| 开盘后首轮 | `execute_intraday()` 首次进入买入/卖出窗口 | 实时快照、账户、持仓、未完成订单、候选池、日线缓存 | 是 | 全量外部 IO 会导致首轮卡死 |
| 盘中循环 | 调度器每分钟触发盘中执行 | L1 行情、持仓同步、订单对账、策略信号、决策快照 | 是 | PyTDX 流通股本、分钟线、事件链路需限时降级 |
| 临近收盘/开盘后持续运行 | 买入窗口关闭、卖出窗口继续到 14:55 | 持仓、可卖数量、止损/止盈/超时止损、订单状态 | 是 | T+0 不可卖、挂单冻结、重复卖单 |
| 盘后/下次开盘前 | 日级快照、候选快照、缓存预热 | 日线、分钟线、事件评分、板块映射、数据质量审计 | 否，低频治理 | 不落盘的数据次日仍会重复请求 |

## 1. 开盘前准备

### 1.1 A 股基础池与交易日历

| 项目 | 内容 |
| --- | --- |
| 请求源 | GM Provider / AkShare 股票列表与交易日历；必要时使用本地缓存 |
| 请求数据 | 股票代码、名称、交易所、板块、ST 状态、上市日期、交易日历 |
| 代码入口 | `strategy_group_service._build_group_candidate_snapshot()`、`paper_trading_service._get_execution_candidates()` |
| 落盘 | `security_instruments`、股票列表缓存；交易日历主要缓存，不作为核心持久化表 |
| 请求目的 | 生成沪深主板、非 ST、上市天数过滤后的基础候选池；统一回测与模拟盘 universe 口径 |
| 降级链路 | 股票列表字段缺失时只对缺失字段降级；上市日期缺失的单标的可剔除或跳过对应过滤；交易日历优先 GM，失败回退 AkShare/缓存 |
| 近期稳定性 | 沪深主板/非 ST 链路可用；`listed_date` 已进入字段契约；`total_shares` / `float_shares` 经雪球 screener 低频补空后覆盖显著改善，`min_market_cap` 处于 soft ready / 低频补空增强；严格 hard ready 仍需覆盖率、新鲜度、异常率与缺失处理策略达标 |

### 1.2 日线与执行预筛

| 项目 | 内容 |
| --- | --- |
| 请求源 | AkShare 日线源，必要时回退 GM Provider 或已落盘 `daily_bars` |
| 请求数据 | 最近交易日 OHLCV、成交额 `amount`、换手率 `turnover_rate`、涨跌幅、振幅 |
| 代码入口 | `execution_prefilter.build_phase_a_execution_candidates()`、`paper_trading_intraday._load_intraday_daily_bars_cache()` |
| 落盘 | `daily_bars(symbol, trade_date)`；用于日线因子、近 10 日流动性预筛和盘中策略拼接当日快照 |
| 请求目的 | 从基础池生成执行候选池；盘中避免逐只外部请求日线，改为一次批量读取本地表 |
| 降级链路 | `daily_bars` 不可用或覆盖不足时，execution_prefilter 降级为 `selection_filters_only`；盘中缓存缺失时才回退单标的 provider |
| 近期稳定性 | 激进组 `daily_bars.turnover_rate` 与 `daily_bars.amount` 已可用于阶段 A 预筛；均衡/保守组若走沪深 300 候选源，会跳过流动性预筛 |

### 1.3 市值、流通股本与上市天数

| 项目 | 内容 |
| --- | --- |
| 请求源 | `security_instruments.total_shares/float_shares/listed_date` + `daily_bars.close`；雪球 screener 可作为股本低频批量辅源，quote detail 可作为单标的兜底/校验源；盘中实时流通股本曾使用 PyTDX 预取 |
| 请求数据 | 总股本、流通股本、上市日期、最近收盘价、派生总市值/流通市值 |
| 代码入口 | `strategy_runtime._derive_market_caps_by_symbol()`、`realtime_market.prefetch_snapshots()`、`pytdx_provider.batch_prefetch_float_shares()` |
| 落盘 | `security_instruments`、`daily_bars`；PyTDX 流通股本为进程缓存，不作为权威持久化 |
| 请求目的 | 支撑 `min_market_cap`、`exclude_new_listing_days_lt`、换手率估算和候选池质量控制 |
| 降级链路 | 市值字段缺失时单标的跳过市值比较；PyTDX 流通股本预取限时，超时只缓存已返回部分，不阻塞盘中轮次 |
| 近期稳定性 | 上市天数过滤已按交易日口径执行；qh 当前 6 位股票代码 5511 条，`total_shares` / `float_shares` 覆盖各 4920 条，已明显改善市值派生基础；但 `min_market_cap` 仍应描述为 soft ready / 低频补空增强，不能声称完全硬过滤闭环；PyTDX 流通股本预取在 300 标的下仍常超时但已不阻断 |

### 1.4 低频事件与板块数据

| 项目 | 内容 |
| --- | --- |
| 请求源 | CnInfo 公告、AkShare 事件/龙虎榜/北向、BaoStock 行业、AkShare THS 概念板块、LLM 评分服务 |
| 请求数据 | 公告事件、事件分数、监管风险、北向持股/流向、T-1 龙虎榜、行业/概念映射 |
| 代码入口 | `event_provider.fetch_market_events()`、`score_events()`、`provider.get_northbound_stock_statistics()`、`provider.get_dragon_tiger_standardized()`、`provider.get_industry_board_map()`、`provider.get_ths_sector_map()` |
| 落盘 | `event_score_snapshots` 会冻结事件评分；北向、龙虎榜、板块统计当前主要是内存缓存或磁盘静态缓存，缺少稳定持久化事实表 |
| 请求目的 | 支撑 `announcement_event`、`northbound_flow`、`dragon_tiger`、`sector_leader_diffusion` 等重因子策略 |
| 降级链路 | 盘中过载时直接移除事件、北向、龙虎榜、板块和分钟线策略；正常路径下失败回退最近缓存或跳过对应因子 |
| 近期稳定性 | CnInfo qh POST 全市场参数可返回公告，LLM 评分相对可用但不适合每分钟热路径；北向近期标的级源不可稳定贡献，龙虎榜 qh 2026-04-24 可返回 85 行但缺少稳定事实表和覆盖统计，第一阶段不应作为硬门槛 |

## 2. 开盘后首轮

开盘后首轮的核心目标是：同步账户与持仓，加载当日执行候选，获取必要实时行情，生成第一批决策快照，并在买入/卖出窗口内下单。

### 2.1 调度与会话状态

| 项目 | 内容 |
| --- | --- |
| 请求源 | 应用本地调度状态、数据库 active session、系统配置 |
| 请求数据 | active 会话、策略组参数、买入/卖出窗口、上次 tick 时间、worker 状态 |
| 代码入口 | `paper_trading_scheduler._execute_active_sessions_intraday()`、`PaperTradingService.execute_intraday()`、`paper_trading_intraday.execute_intraday()` |
| 落盘 | `paper_trading_sessions.last_intraday_tick_at`、`input_manifest.last_intraday_tick_started_at/completed_at` |
| 请求目的 | 避免重复 worker，确认当前是否处于交易时段和买卖窗口 |
| 降级链路 | 如果已有 worker 进行中，本轮跳过；如果非交易时段且非 force，跳过 |
| 近期稳定性 | 2026-04-24 修复后每分钟 worker 可完成；之前卡死根因是热路径逐标的外部 IO |

### 2.2 账户、持仓与订单对账

| 项目 | 内容 |
| --- | --- |
| 请求源 | gmtrade bridge HTTP API；本地交易/持仓投影 |
| 请求数据 | 账户资产、可用现金、持仓数量、可卖数量、订单状态、成交回报 |
| 代码入口 | `bridge.get_account_snapshot()`、`sync_positions()`、`reconcile_orders()`、`get_open_buy_trade_map()`、`get_open_sell_trade_map()` |
| 落盘 | `paper_trades_v2`、`paper_positions`、`paper_trading_sessions.current_cash/current_equity` |
| 请求目的 | 决定可买资金、可卖数量、是否已有未完成买单/卖单、是否需要更新订单终态 |
| 降级链路 | bridge 不可达时跳过本轮对账或使用本地投影；订单 404 需满足零成交、连续 3 次、超过 4 小时才自动收敛取消 |
| 近期稳定性 | bridge `/api/bridge/health=status: ok`；`/terminal/health` 401 是已知鉴权告警，不等同主链故障 |

### 2.3 实时行情快照

| 项目 | 内容 |
| --- | --- |
| 请求源 | gmtrade bridge、PyTDX、Sina 实时行情 |
| 请求数据 | 最新价、开高低、昨收、买一/卖一、涨跌停、成交量、成交额、换手率、行情时间 |
| 代码入口 | `RealtimeMarketGateway.prefetch_snapshots()`、`get_snapshot()` |
| 落盘 | 默认不落盘，只进进程缓存；交易和决策会记录使用后的价格/快照摘要 |
| 请求目的 | 给候选评估拼接当日 bar；给最终下单提供买一/卖一或最新价 |
| 降级链路 | 批量预取优先 PyTDX；缺失/异常/超时时用 Sina 补齐；最终买卖定价对少量标的优先 bridge，再 PyTDX/Sina |
| 近期稳定性 | PyTDX 可用但流通股本预取常超时；Sina 按 qh 口径仅作为 L1 兜底候选，必须限时并可降级；bridge 稳定但不适合全候选批量请求 |

## 3. 盘中循环

盘中每分钟执行一次。当前激进组在过载模式下从 `1584` 个执行候选剪枝到 `300` 个运行候选，保留当前持仓并只启用基础策略，以保证轮次完成。

### 3.1 运行候选池

| 项目 | 内容 |
| --- | --- |
| 请求源 | 策略组候选快照、`daily_bars`、`security_instruments`、当前持仓 |
| 请求数据 | base candidates、execution candidates、held symbols、field contracts、candidate counts |
| 代码入口 | `_get_execution_candidates()`、`_update_runtime_candidate_manifest()`、`_upsert_group_candidate_snapshot()` |
| 落盘 | `strategy_group_candidate_snapshots`、`paper_trading_sessions.input_manifest` |
| 请求目的 | 明确每轮实际评估范围，并区分 `base_coarse_count`、`execution_candidate_count`、`runtime_candidate_count` |
| 降级链路 | 候选过大时保留持仓 + 前 N 个执行候选；当前 N=300；同时禁用重因子/分钟线策略 |
| 近期稳定性 | 过载降级后每轮约几十秒内完成；未降级时 1600 只候选会卡在行情、日线、事件或分钟线外部 IO |

### 3.2 日线因子与当日 bar 拼接

| 项目 | 内容 |
| --- | --- |
| 请求源 | 本地 `daily_bars` 批量查询 + 实时行情快照 |
| 请求数据 | 最近约 60 日日线、今日实时价格/成交额/换手率 |
| 代码入口 | `_load_intraday_daily_bars_cache()`、`_build_intraday_daily_bars()` |
| 落盘 | 历史日线已在 `daily_bars`；当日拼接 bar 不单独落盘，只用于本轮评估 |
| 请求目的 | 为基础策略计算价量、跳空、趋势等因子，避免盘中逐只调用外部日线 provider |
| 降级链路 | 批量缓存缺失时才回退单标的 provider；回退应视为异常路径，不应成为常态 |
| 近期稳定性 | 2026-04-24 最终卡点定位为逐只日线外部请求；改为批量读本地表后盘中轮次恢复 |

### 3.3 策略评估与决策快照

| 项目 | 内容 |
| --- | --- |
| 请求源 | 已加载的策略实例、日线/分钟线/事件/北向/龙虎榜/板块/实时快照 |
| 请求数据 | hunt 信号、avoid 信号、聚合分数、最终动作 `open/add/reduce/exit/hold/block_new_entry` |
| 代码入口 | `evaluate_symbol_strategies()`、`_upsert_intraday_decision_snapshot()` |
| 落盘 | `decision_snapshots`，包含 `hunt_signals`、`avoid_hits`、`final_action`、`final_score`、`extra`、`linked_trade_id` |
| 请求目的 | 留痕每个标的每轮为什么买、卖、持有或阻断 |
| 降级链路 | 过载时只保留基础策略；事件、北向、龙虎榜、板块、分钟线策略不参与；缺失因子写入 missing data 并影响聚合结果 |
| 近期稳定性 | 2026-04-24 下午 13:00 后多数为 `hold` 或 `block_new_entry`，只有 `600052` 产生 `open` 并成交 |

会话详情的交易记录清单直接消费 `decision_snapshots.linked_trade_id` 对应快照：不再向用户展示委托编号，改为展示策略快照摘要，包括触发策略名称、策略描述、综合分、动作阈值、关键实时因子值、Avoid 阻断提示，以及 `input_manifest` 中的执行预筛、筛选口径、运行池数量、持仓数量、字段降级、快照缺失和运行池裁剪信息。

### 3.4 买入、加仓、卖出与风控门控

| 项目 | 内容 |
| --- | --- |
| 请求源 | bridge 账户/行情/下单接口、本地持仓和交易记录 |
| 请求数据 | 可用现金、可卖数量、买一/卖一、已有未完成买卖单、入场冷却、仓位上限、风险预算 |
| 代码入口 | `_place_buy_order()`、`_place_sell_order()`、`analyze_sellable_quantity_from_trade_log()`、`_is_symbol_in_entry_cooldown()` |
| 落盘 | `paper_trades_v2`、`paper_positions`、`decision_snapshots.linked_trade_id` |
| 请求目的 | 把 `open/add/exit/reduce` 决策转换成真实委托，并同步成交/拒单状态 |
| 降级链路 | 下单前 bridge 报价失败则使用已取快照；仓位不足拒单写入 `extra.recommended_action` 并当日阻断同标的重复卖出；T+0 可卖数量为 0 时跳过卖出 |
| 近期稳定性 | 2026-04-24 下午 `600052` 买入成交；后续加仓被 `cooldown_days=1` 拦截，卖出因当日买入不可卖跳过 |

## 4. 开盘后持续运行与临近收盘

### 4.1 买入窗口后段

买入窗口默认到 `14:50`，激进组配置为 `09:35-14:55`。系统会继续评估 `open/add`，但会受以下条件限制：

- 当前标的已持仓且当天已买入：`cooldown_days=1` 阻止继续加仓。
- 已有未完成买单：跳过同标的重复买入。
- 达到 `max_positions` 或单票 `max_position_pct`：不再开新仓或加仓。
- 可用现金扣除风险预算后不足一手：跳过。
- 过载降级下只有前 300 个运行候选被评估，不代表全量 1584 个执行候选都被检查。

### 4.2 卖出窗口与 T+0 限制

卖出窗口默认到 `14:55`。卖出依赖持仓和可卖数量，而不是只看策略信号：

- 当日新买入标的可卖数量为 0，会跳过卖出。
- 已有未完成卖单会阻止重复卖出。
- 仓位不足拒单会产生当日同标的卖出阻断建议。
- `time_stop_days` 超时止损基于持仓天数独立触发，但仍必须有可卖数量。

## 5. 盘后与次日开盘前治理

| 数据类别 | 推荐处理 | 原因 |
| --- | --- | --- |
| 日线 `daily_bars` | 盘后补齐并校验最近 10/60 日覆盖 | 支撑 execution_prefilter 和盘中基础策略 |
| `security_instruments` | 每日更新股本、上市日期、主板/非 ST 状态 | 支撑市值、上市天数、主板 universe |
| 事件评分 | 盘后或盘前批量抓取、评分并落 `event_score_snapshots` | 避免盘中逐标的调用公告和 LLM |
| 北向/龙虎榜 | 在有稳定持久化表前只作旁路，不作硬门槛 | 北向近期标的级源不可稳定贡献；龙虎榜 qh 源可用但属 T-1 / 低频静态源且缺少覆盖统计 |
| 板块映射 | 静态缓存或盘前刷新 | 行业/概念映射低频变化，不应每轮重取 |
| 分钟线 | 若要恢复分钟策略，需盘中限时批量或落 `minute_bars` | 逐只分钟线会拖慢热路径 |
| 候选快照 | 盘后或开盘前生成 `strategy_group_candidate_snapshots` | 盘中只消费结果，不实时重算全链路 |

## 6. 数据源角色与稳定性矩阵

| 数据源 | 当前角色 | 是否落盘 | 盘中热路径建议 | 近期稳定性 |
| --- | --- | --- | --- | --- |
| gmtrade bridge | 账户、持仓、订单、最终定价主链路 | 交易/持仓结果落本地表，原始账户快照不落盘 | 只对账户、持仓、订单、少量待交易标的使用 | 现网健康检查稳定 |
| PyTDX | L1 行情和分钟线补充 | 主要缓存；分钟线可落 `minute_bars` | 可批量预取，但必须限时，不能阻塞 | 快照可用，流通股本预取常超时 |
| Sina 实时行情 | L1 快照兜底 | 不落盘 | 适合补齐 PyTDX 缺失快照 | 按 qh 口径作为兜底候选，需限时、缓存和降级 |
| AkShare 日线 | 日线主来源 | `daily_bars` | 不应在盘中逐只请求，盘中读本地表 | 日线可用，适合盘后/盘前补齐 |
| GM Provider 日线/日历 | 日线/交易日历回退 | 视调用结果写入本地表或缓存 | 不做全候选热路径 | bridge 侧稳定，但交易日接口曾有 401 告警 |
| CnInfo 公告 | 事件主来源 | 原始事件多为缓存，评分落 `event_score_snapshots` | 不适合每分钟热路径 | 可用，但应前置缓存 |
| LLM 评分 | 事件评分 | `event_score_snapshots` | 不适合盘中同步调用 | 可用但成本高、延迟高 |
| 北向资金 | 旁路低频因子 | 当前无稳定持久化事实表 | 不进第一阶段硬门槛 | qh 近期标的级源返回空、TypeError 或仅历史日期可拉取，缺少稳定贡献 |
| 龙虎榜 | 旁路低频因子 | 当前无稳定持久化事实表 | 不进第一阶段硬门槛 | qh `stock_lhb_detail_em(20260424)` 可返回 85 行，但属 T-1 / 低频静态源，缺少覆盖统计 |
| BaoStock 行业 | 行业映射 | 缓存为主 | 盘前/盘后刷新 | 稳定，低频 |
| AkShare THS | 概念板块/低频增强 | 进程/磁盘缓存 | 盘前刷新，不进热路径 | 可用，适合低频增强 |
| Eastmoney | 资金流等旁路 | 当前多为缓存/未落盘 | 不接实时行情主链路 | qh `ulist.np/get` 业务不可用；`stock/fflow/kline/get` 当前 `RemoteDisconnected`；`bkzj` 可低频辅助 |
| Xueqiu | screener 股本低频批量辅源、quote detail 单标的兜底/校验源、热股/快照/K 线旁路 | `total_shares` / `float_shares` 可低频补入 `security_instruments`；`float_market_capital` 只校验不落静态元数据 | 只做低频旁路，不做下单必经，不作为盘中实时依赖 | 需 `/hq` 预热和 cookie，无 SLA；无 `free_share` / `free_shares` |
| 同花顺 L2 | 未来微观结构主链候选 | 建议 TimescaleDB/Redis | 当前未接入生产热路径 | 可行性高，但需 Token 和新架构 |

## 7. 当前缺口与后续方向

1. **运行候选仍在过载降级**：当前 `1584 -> 300` 是恢复盘中执行的保护措施，不是目标态。目标态应通过盘前候选排序、分层候选快照、批量缓存和更稳定行情通道逐步放大运行池。
2. **市值过滤仍需治理**：`total_shares` / `float_shares` 覆盖已通过雪球 screener 低频补空显著改善，可支持 `security_instruments + daily_bars.close` 派生总市值；但 `min_market_cap` 严格 hard ready 仍需要覆盖率、新鲜度、异常率和缺失处理策略达标。
3. **北向/龙虎榜缺少持久化事实表**：在覆盖和稳定性治理完成前，只能作为低频旁路或软因子。
4. **事件与板块不应盘中实时拉取**：应在盘前/盘后生成可读快照，盘中只消费快照。
5. **PyTDX / 雪球都不应是盘中关键依赖**：流通股本应来自 `security_instruments` 或盘前缓存；PyTDX 仅作为补洞，雪球 screener / quote detail 仅作为低频补空和校验来源。
6. **candidate-summary 全量接口偏慢**：全量摘要超过 20 秒时应改为使用已生成快照或按组懒加载。

## 8. 推荐目标态

```text
盘后/盘前：
  股票列表 + 日线 + 股本 + 上市日期 + 事件评分 + 板块映射
    -> Base Universe Snapshot
    -> Strategy Group Execution Candidate Snapshot
    -> 本地表/缓存冻结

盘中：
  当前持仓 ∪ 当日 execution candidates
    -> 批量 L1 快照（PyTDX 限时 + Sina 补齐）
    -> 本地 daily_bars 拼接当日 bar
    -> 策略评估与 decision_snapshots
    -> 少量待交易标的 bridge 最终定价
    -> 下单、对账、持仓同步

过载：
  保留持仓
  按候选优先级截断
  禁用分钟线/事件/北向/龙虎榜/板块重因子
  保证每轮可完成
```
