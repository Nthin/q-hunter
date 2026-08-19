"""策略注册表：18 个内置策略的完整元数据目录。

状态：17 个 enabled，0 个 experimental，1 个 disabled（northbound_flow）。
2026-08-03：新增 ``main_money_flow``（主力资金趋势跟随，StockDB MCP 镜像主源），
registry 由 17 → 18 个策略；northbound_flow 保持 DISABLED（北向源已退役事实不变），
新 code 避免与历史归因/旧 session 快照混淆（stockdb-balanced-production-adjustment-plan §5.1）。

2026-08-02：4 个 tick 策略（impact_sweep_recovery / liquidity_crash_recovery /
intraday_execution_follow / liquidity_toxicity_alert）由 EXPERIMENTAL 升为 ENABLED，
经 ITickProvider→StockDB MCP 懒加载 tick；缺数 fail-closed，不拖垮模拟盘主链。

2026-07-26 退役（northbound_source_retired）：
- ``northbound_flow`` 由 ``EXPERIMENTAL`` 改为 ``DISABLED``（正式退役）：
  qh 容器内多轮实测确认北向双源均为上游硬下线、不可恢复：
  * 雪球 ``hsgt/top_list.json`` 稳定 403（同 session 其它端点正常 → 端点已下线）；
  * EM ``RPT_MUTUAL_STOCK_NORTHSTA`` 对含历史日期在内的所有查询返回
    success=false（报表已从 EM 数据中心移除）。
   运行时北向因子链：2026-08-03 方案 B 已移除 sld / ief / 板块统计的北向软依赖与
   boost（northbound 双源退役），因子实现与 DISABLED 的 northbound_flow 保留仅供
   历史语义与归因，不再参与任何 ENABLED 策略评分。

2026-08 ``index_rebalance`` 正式启用：
- 事件源 = ``index_constituent_events`` 镜像（add/remove → event_type=index_rebalance）；
- 通用 ``event_score`` / ``risk_flag`` 排除调仓事件，避免跨策略污染；
- 信号窗口 lookback≤10d、lookforward=0；镜像失败 / 无事件 → score=0 / NOT_TRIGGERED，
  不阻断模拟盘主链。数据分布与镜像新鲜度改走启用后观测，不以 EXPERIMENTAL 表达。
- 非 ENABLED 策略仍保留在 ``_ENABLED_STRATEGY_FACTORIES`` 中（实现类完整），
  但 loader 通过 ``meta.status == StrategyStatus.ENABLED`` 自动跳过加载，
  ``signal_aggregator`` 不会接收到它们的结果。
"""

from __future__ import annotations

from app.domain.strategies.avoid import (
    FalseBreakoutTrapStrategy,
    HighDistributionDivergenceStrategy,
    CrowdedMomentumTerminalStrategy,
    MachineOscillationHarvestStrategy,
    RegulatoryRiskSuppressionStrategy,
    LiquidityToxicityAlertStrategy,
)
from app.domain.strategies.base import (
    StrategyCategory,
    StrategyMeta,
    StrategyStatus,
    UnimplementedStrategy,
)
from app.domain.strategies.hunt import (
    TailExecutionContinuationStrategy,
    OpeningAuctionContinuationStrategy,
    HiddenAccumulationStrategy,
    IndexRebalanceStrategy,
    AnnouncementEventStrategy,
    NorthboundFlowStrategy,
    DragonTigerStrategy,
    SectorLeaderDiffusionStrategy,
    MainMoneyFlowStrategy,
    ImpactSweepRecoveryStrategy,
    LiquidityCrashRecoveryStrategy,
    IntradayExecutionFollowStrategy,
)

# ---------------------------------------------------------------------------
# 18 个内置策略元数据定义
# ---------------------------------------------------------------------------

_BUILTIN_METAS: list[StrategyMeta] = [
    # -----------------------------------------------------------------------
    # Hunt 策略（猎机）
    # -----------------------------------------------------------------------
    StrategyMeta(
        code="tail_execution_continuation",
        name="尾盘量价延续",
        category=StrategyCategory.HUNT,
        status=StrategyStatus.ENABLED,
        description=(
            "识别尾盘量价异动延续信号，PRD 14:50~14:55 自动限价挂单（基于尾盘量比 + VWAP 偏离）。"
            "仅在盘中 14:50~14:55 窗口内触发下单，daily 收盘流程不再评估本策略以避免重复建仓。"
        ),
        factor_dependencies=["tail_volume_ratio", "dev_vwap", "gap"],
        data_dependencies=["daily_bars", "minute_bars"],
        # 2026-05-08 整改：holding_period 由 "intraday" 改为 "2-5d"，与 PRD"T+1~T+5 延续"语义对齐。
        # 当前 time_stop_days 仍由 group 级统一配置（差距报告 P2 项：按 meta.holding_period 个性化 time_stop 待做）。
        holding_period="2-5d",
        default_params={"tail_vol_threshold": 0.35, "dev_vwap_min": 0.005},
        # 2026-05-08 整改：由 intraday_executable=False 改为 True + 限定 14:50~14:55 窗口。
        # 依赖 minute_bars lane（_load_intraday_strategies 会在 settings.pytdx_enabled=False 时
        # 自动跳过本策略，以保证 minute_bars 物理可用性）。
        intraday_executable=True,
        intraday_required_lanes=("minute_bars",),
        intraday_windows=(("14:50", "14:55"),),
        # daily 流程不再评估本策略：避免 intraday 已触发后 daily 再下一次单。
        # 次日延续建仓由其它策略（如 opening_auction_continuation）或后续 tick 的 ADD 信号承接。
        execute_in_daily_flow=False,
        # Phase B-15：PRD 描述"持有 2~5 天"，个性化 time_stop_days=5。
        time_stop_days=5,
        # Phase B-16（差距报告 3.5）：尾盘策略无 60 日滚动分位（minute_bars 未持久化），
        # score 由 tail_volume_ratio × dev_vwap 规则公式产出，detail.score_method=legacy_no_history。
        score_normalization="rule_based_0_1",
    ),
    StrategyMeta(
        code="opening_auction_continuation",
        name="竞价延续",
        category=StrategyCategory.HUNT,
        status=StrategyStatus.ENABLED,
        description="基于跳空幅度与均线趋势过滤，识别开盘后可能延续的强势方向。",
        factor_dependencies=["gap", "ma_5", "ma_20"],
        data_dependencies=["daily_bars"],
        holding_period="intraday",
        default_params={"gap_min": 0.02, "gap_max": 0.09},
        # 基础盘中策略：仅需 daily_bars + 快照价，无扩展 lane 依赖。
        intraday_executable=True,
        # Phase B-15：竞价承接 holding_period=intraday → T+1 必退（持仓 >=1 个自然日即退）。
        time_stop_days=1,
    ),
    StrategyMeta(
        code="hidden_accumulation",
        name="隐蔽吸筹",
        category=StrategyCategory.HUNT,
        status=StrategyStatus.ENABLED,
        description="检测低振幅高换手异常量价结构，识别主力隐蔽建仓行为。",
        factor_dependencies=["amp_5", "turnover_rate", "ma_20", "dev_vwap"],
        data_dependencies=["daily_bars", "minute_bars"],
        holding_period="2-3d",
        default_params={"amp_max": 0.03, "turnover_min": 0.02},
        # 扩展盘中策略：依赖 minute_bars（无 pytdx 时不加载，启用后 minute_bars lane 被熔断则剖除）。
        intraday_executable=True,
        intraday_required_lanes=("minute_bars",),
        # Phase B-15：meta holding_period=2-3d 但 PRD 定位"5~20 日中线吸筹"（"回踩 MA5/10 分批建仓"），
        # 给足承接窗口，time_stop_days=10。
        time_stop_days=10,
    ),
    StrategyMeta(
        code="index_rebalance",
        name="指数调仓流入",
        category=StrategyCategory.HUNT,
        # 2026-08 正式启用：index_constituent_events 镜像 → event_type=index_rebalance；
        # 通用 event_score/risk_flag 已隔离；镜像失败降级为 score=0/NOT_TRIGGERED。
        # 稳定性通过镜像新鲜度 / 非零分布观测，不再用 EXPERIMENTAL 表达。
        status=StrategyStatus.ENABLED,
        description=(
            "在指数成分股调整窗口期捕获被动资金流入预期。"
            "事件源=index_constituent_events 镜像（add/remove）；镜像缺失时降级为 "
            "NOT_TRIGGERED，不阻断模拟盘。"
        ),
        # 2026-08-03 裁决（northbound 方案 B）：北向源退役后 boost 恒 None，
        # 移除 northbound_flow 依赖；保留 ret_20 动量增强。
        factor_dependencies=["index_rebalance_score", "ret_20"],
        data_dependencies=["daily_bars", "events"],
        holding_period="5-10d",
        default_params={"rebalance_score_min": 0.5},
        # 核心 lane 仅 events。
        intraday_executable=True,
        intraday_required_lanes=("events",),
        # holding_period=5-10d，指数调仓生效邻域，time_stop_days=10。
        time_stop_days=10,
        # index_rebalance_score 为事件 provider [0,1] 规则评分；
        # detail.score_method=rebalance_score_0_1。
        score_normalization="rule_based_0_1",
    ),
    StrategyMeta(
        code="announcement_event",
        name="公告事件驱动",
        category=StrategyCategory.HUNT,
        status=StrategyStatus.ENABLED,
        description="通过关键词/LLM 对公告情感评分，识别重大正面催化剂。",
        factor_dependencies=[
            "event_score",
            "financial_event_score",
            "risk_flag",
            "gap",
        ],
        data_dependencies=["daily_bars", "events"],
        holding_period="1d",
        default_params={"event_score_min": 0.6, "risk_flag_block": True},
        # 依赖 events lane（事件拉取 + 评分）。
        intraday_executable=True,
        intraday_required_lanes=("events",),
        # Phase B-15：PRD "事件型仓位 3~5 天时间止盈"，time_stop_days=5。
        time_stop_days=5,
        # Phase B-16（差距报告 3.5）：event_score 本身就是 LLM/关键词产出的 [0,1] 规则分数，
        # 不走 rolling/cross-section percentile；detail.score_method=event_score_0_1。
        score_normalization="rule_based_0_1",
    ),
    StrategyMeta(
        code="northbound_flow",
        name="北向资金跟踪",
        category=StrategyCategory.HUNT,
        # 2026-07-26 退役：northbound_source_retired，从 EXPERIMENTAL 改为 DISABLED。
        # qh 实测双源均上游硬下线：雪球 hsgt/top_list 403（端点下线）；
        # EM RPT_MUTUAL_STOCK_NORTHSTA 全日期 success=false（报表移除）。不可恢复。
        status=StrategyStatus.DISABLED,
        description=(
            "[northbound_source_retired @ 2026-07-26] 跟踪北向资金标的级持股变动，识别持续净流入标的。"
            "北向双源（雪球 top_list / EM 北向排行）均已上游下线且实测不可恢复，正式退役。"
        ),
        factor_dependencies=["northbound_flow", "ret_20", "ma_20"],
        data_dependencies=["daily_bars", "northbound"],
        holding_period="2-3d",
        default_params={"flow_threshold_m": 500},
        # 直接依赖 northbound lane。
        # 注：status=EXPERIMENTAL 时 _load_intraday_strategies 已会先剖除该策略，
        # intraday_required_lanes 仅在恢复 ENABLED 后才会重新生效。
        intraday_executable=True,
        intraday_required_lanes=("northbound",),
        # Phase B-15：holding_period=2-3d，北向资金跟踪短周期，time_stop_days=3。
        time_stop_days=3,
    ),
    StrategyMeta(
        code="main_money_flow",
        name="主力资金趋势跟随",
        category=StrategyCategory.HUNT,
        status=StrategyStatus.ENABLED,
        description=(
            "主力资金净流入叠加趋势、动量与横截面分位四重门禁后触发，"
            "用于跟踪主力资金持续流入且趋势未明显走坏的标的。"
        ),
        factor_dependencies=["money_flow_main", "ret_20", "ma_20"],
        data_dependencies=["daily_bars", "money_flow"],
        holding_period="2-3d",
        default_params={
            # 2026-08-03 裁决：噪声地板 300（万元），替代旧绝对阈值 800；
            # 只滤噪声单，主筛选由 cross_section_pct_min 承担
            "main_net_inflow_min": 300,
            "cross_section_pct_min": 0.80,
            "ret_20_min": -0.05,
            "ma20_floor_ratio": 0.97,
        },
        # T-1 日频镜像：盘中每分钟重复评估不产生新信息，仅日级流程运行；
        # 不新增 northbound lane，也不在盘中直连 MCP（plan §5.2）。
        intraday_executable=False,
        intraday_required_lanes=(),
        # holding_period=2-3d，主力资金趋势短中周期，time_stop_days=3。
        time_stop_days=3,
        # 评分口径：横截面分位主导（percentile_preferred 声明 + score_method）。
        score_normalization="percentile_preferred",
    ),
    StrategyMeta(
        code="dragon_tiger",
        name="龙虎榜强势跟踪",
        category=StrategyCategory.HUNT,
        status=StrategyStatus.ENABLED,
        description=(
            "龙虎榜上榜后识别机构净买入强度，允许无分钟线时降级运行。"
            "2026-05-09 改造（差距报告 §2.1 b 止血）：TRIGGERED 判定由横向分位 "
            "`min_cross_section_pct` 主导（默认 0.85，即当日候选池龙虎榜净买入前 15%），"
            "冷启动（xs 样本 < 30）回退绝对阈值 `min_net_buy_m`。"
        ),
        factor_dependencies=["dragon_tiger_strength", "turnover_rate", "dev_vwap"],
        data_dependencies=["daily_bars", "dragon_tiger"],
        holding_period="1d",
        default_params={"min_net_buy_m": 3000, "min_cross_section_pct": 0.85},
        # 依赖 dragon_tiger lane（T-1 龙虎榜快照）；minute_bars 不可用时允许降级运行，不作为 required_lane。
        intraday_executable=True,
        intraday_required_lanes=("dragon_tiger",),
        # Phase B-15：PRD 龙虎榜 3~10 日中线跟踪，取中位 time_stop_days=5。
        time_stop_days=5,
    ),
    # -----------------------------------------------------------------------
    # Avoid 策略（规避）
    # -----------------------------------------------------------------------
    StrategyMeta(
        code="false_breakout_trap",
        name="假突破陷阱规避",
        category=StrategyCategory.AVOID,
        status=StrategyStatus.ENABLED,
        description="识别日内突破 20 日高点后快速回落的假突破结构，阻止追高建仓。",
        factor_dependencies=["hhv_20_prev", "gap", "rsi_14"],
        data_dependencies=["daily_bars"],
        holding_period="intraday",
        default_params={"hhv_break_ratio": 1.005, "rsi_overbought": 80},
        # 基础盘中策略：仅需 daily_bars + 快照价，无扩展 lane 依赖。
        intraday_executable=True,
    ),
    StrategyMeta(
        code="high_distribution_divergence",
        name="高位出货背离规避",
        category=StrategyCategory.AVOID,
        status=StrategyStatus.ENABLED,
        description="识别高位放量出货与量价背离结构，阻止追高建仓。",
        factor_dependencies=["ret_20", "turnover_rate", "dev_vwap"],
        data_dependencies=["daily_bars", "minute_bars"],
        holding_period="intraday",
        default_params={"ret_20_min": 0.3},
        # 扩展盘中策略：依赖 minute_bars。
        intraday_executable=True,
        intraday_required_lanes=("minute_bars",),
    ),
    StrategyMeta(
        code="crowded_momentum_terminal",
        name="拥挤动量末端规避",
        category=StrategyCategory.AVOID,
        status=StrategyStatus.ENABLED,
        description="检测赛道拥挤度过高时的动量衰竭信号，阻止在板块末端追涨。",
        factor_dependencies=["crowding_score", "ret_20", "rsi_14"],
        data_dependencies=["daily_bars"],
        holding_period="1d",
        default_params={"crowding_score_max": 0.8, "rsi_overbought": 75},
        # holding_period=1d 纯日线策略，盘中评估意义不大，daily 结盘后运行。
        intraday_executable=False,
    ),
    StrategyMeta(
        code="machine_oscillation_harvest",
        name="机器震荡收割规避",
        category=StrategyCategory.AVOID,
        status=StrategyStatus.ENABLED,
        description="识别低振幅、高换手且贴近 VWAP 的震荡收割特征，规避反复切割散户的标的。",
        factor_dependencies=["amp_5", "turnover_rate", "dev_vwap"],
        data_dependencies=["daily_bars", "minute_bars"],
        holding_period="intraday",
        default_params={"amp_max": 0.025, "high_turnover_min": 0.05},
        # 扩展盘中策略：依赖 minute_bars。
        intraday_executable=True,
        intraday_required_lanes=("minute_bars",),
    ),
    StrategyMeta(
        code="regulatory_risk_suppression",
        name="监管风险压制规避",
        category=StrategyCategory.AVOID,
        status=StrategyStatus.ENABLED,
        description="通过关键词/LLM 评分识别监管、处罚等负面事件，强制触发规避。",
        factor_dependencies=["event_score", "risk_flag"],
        data_dependencies=["events"],
        holding_period="5-10d",
        default_params={"risk_flag_block": True, "event_score_max": -0.4},
        # 依赖 events lane。
        intraday_executable=True,
        intraday_required_lanes=("events",),
        # Phase B-14：监管风险属 PRD "hard avoid 第一闸"，命中即立刻全清已持仓（无视 group avoid_policy）。
        # 与其它 4 个 block_only 的 avoid 形成分级：
        #   - hard_exit：立即 EXIT（监管/处罚，硬风控第一档）；
        #   - block_only：仅阻断新开仓 / 加仓（价格结构/震荡收割类，软风控第二档）。
        avoid_severity="hard_exit",
        # Phase B-16（差距报告 3.5）：risk_flag + event_score 走 LLM/关键词 [0,1] 规则评分；
        # detail.score_method=rule_based_0_1。
        score_normalization="rule_based_0_1",
    ),
    # -----------------------------------------------------------------------
    # Tick 策略（2026-08-02 解冻 ENABLED）+ sector_leader_diffusion（历史位置）
    # tick 源为 StockDB MCP 历史/快照，质量不可靠；缺数 → MISSING_DATA，不阻断主链。
    # 注：index_rebalance 已 ENABLED（镜像事件链路）；northbound_flow 已 DISABLED。
    # -----------------------------------------------------------------------
    StrategyMeta(
        code="impact_sweep_recovery",
        name="冲击清扫恢复",
        category=StrategyCategory.HUNT,
        status=StrategyStatus.ENABLED,
        description=(
            "识别大单冲击清扫后的流动性恢复反弹机会。"
            "依赖 abr（StockDB MCP tick）；数据缺失时 MISSING_DATA 降级。"
        ),
        factor_dependencies=["abr", "vwap", "dev_vwap"],
        data_dependencies=["minute_bars", "tick_data"],
        holding_period="intraday",
        default_params={"abr_min": 0.58, "dev_vwap_min": -0.01},
        intraday_executable=True,
        intraday_required_lanes=("tick_data",),
        # tick 策略仅盘中评估：daily 无周期预算，禁止逐票 MCP。
        execute_in_daily_flow=False,
        time_stop_days=1,
        score_normalization="rule_based_0_1",
    ),
    StrategyMeta(
        code="liquidity_crash_recovery",
        name="流动性崩溃恢复",
        category=StrategyCategory.HUNT,
        status=StrategyStatus.ENABLED,
        description=(
            "识别短期流动性异常崩溃后的快速恢复机会。"
            "依赖 abr + amp_5；tick 缺失时 MISSING_DATA。"
        ),
        factor_dependencies=["abr", "amp_5", "vwap"],
        data_dependencies=["minute_bars", "tick_data"],
        holding_period="intraday",
        default_params={"abr_min": 0.55, "amp_max": 0.05},
        intraday_executable=True,
        intraday_required_lanes=("tick_data",),
        execute_in_daily_flow=False,
        time_stop_days=1,
        score_normalization="rule_based_0_1",
    ),
    StrategyMeta(
        code="intraday_execution_follow",
        name="日内执行跟随",
        category=StrategyCategory.HUNT,
        status=StrategyStatus.ENABLED,
        description=(
            "跟随日内主动买优势（abr）与 VWAP 结构。tick 缺失时 MISSING_DATA。"
        ),
        # 2026-08-03 方案 B（6.2b 第 6/8 条）：北向源退役，northbound_flow 软依赖
        # 与 +0.1 已移除（nb 恒 None 的死分支），description 同步（对外 API 回显字段）；
        # tick 缺失时 MISSING_DATA。
        factor_dependencies=["abr", "vwap"],
        data_dependencies=["minute_bars", "tick_data"],
        holding_period="intraday",
        default_params={"abr_min": 0.56, "dev_vwap_min": 0.0},
        intraday_executable=True,
        # 只依赖 tick_data lane；northbound 已无任何依赖（方案 B）
        intraday_required_lanes=("tick_data",),
        execute_in_daily_flow=False,
        time_stop_days=1,
        score_normalization="rule_based_0_1",
    ),
    StrategyMeta(
        code="sector_leader_diffusion",
        name="板块龙头扩散",
        category=StrategyCategory.HUNT,
        status=StrategyStatus.ENABLED,
        description="龙头股异动后识别板块内扩散传导路径，捕获补涨机会。",
        factor_dependencies=[
            "ret_20",
            "dragon_tiger_strength",
            "leader_strength",
            "sector_breadth",
        ],
        data_dependencies=["daily_bars", "dragon_tiger", "sector_data"],
        holding_period="2-3d",
        default_params={
            "min_breadth": 0.20,
            "min_leader_strength": 0.15,
            "max_follower_ret": 0.06,
        },
        # 依赖 sector_data lane（板块统计 = industry_map + ths_sector_map）。
        # 2026-08-03 方案 B（6.2b 第 5/8 条）：北向软依赖与 +0.1 已移除；
        # dragon_tiger 以“如果可用会补足信号强度”的软依赖驱动，以及 minute_bars
        # 仅作为 daily_bars 不足时的降级补充，都不作为 required_lane；
        # 这与拆分前仅出现于 _SECTOR_INTRADAY_STRATEGIES 的行为完全一致。
        intraday_executable=True,
        intraday_required_lanes=("sector_data",),
        # Phase B-15：holding_period=2-3d，板块补涨短周期，time_stop_days=3。
        time_stop_days=3,
    ),
    StrategyMeta(
        code="liquidity_toxicity_alert",
        name="流动性毒性警报",
        category=StrategyCategory.AVOID,
        status=StrategyStatus.ENABLED,
        description=(
            "主动卖压主导（低 abr）且振幅偏大时阻断新开仓。"
            "依赖 abr；tick 缺失时 MISSING_DATA，不 hard_exit。"
        ),
        factor_dependencies=["abr", "vwap", "amp_5"],
        data_dependencies=["minute_bars", "tick_data"],
        holding_period="intraday",
        default_params={"abr_max": 0.42, "amp_min": 0.04},
        intraday_executable=True,
        intraday_required_lanes=("tick_data",),
        execute_in_daily_flow=False,
        avoid_severity="block_only",
        # tick 源不稳：MISSING 不得被 strict 升级为全组阻断/force_exit
        missing_data_escalatable=False,
        score_normalization="rule_based_0_1",
    ),
]

# ---------------------------------------------------------------------------
# 已实现策略工厂映射（含暂时降为 experimental 的策略）
# ---------------------------------------------------------------------------

_ENABLED_STRATEGY_FACTORIES: dict[str, type] = {
    # Hunt enabled
    "tail_execution_continuation": TailExecutionContinuationStrategy,
    "opening_auction_continuation": OpeningAuctionContinuationStrategy,
    "hidden_accumulation": HiddenAccumulationStrategy,
    "index_rebalance": IndexRebalanceStrategy,
    "announcement_event": AnnouncementEventStrategy,
    "northbound_flow": NorthboundFlowStrategy,
    "dragon_tiger": DragonTigerStrategy,
    "sector_leader_diffusion": SectorLeaderDiffusionStrategy,
    "main_money_flow": MainMoneyFlowStrategy,
    "impact_sweep_recovery": ImpactSweepRecoveryStrategy,
    "liquidity_crash_recovery": LiquidityCrashRecoveryStrategy,
    "intraday_execution_follow": IntradayExecutionFollowStrategy,
    # Avoid enabled
    "false_breakout_trap": FalseBreakoutTrapStrategy,
    "high_distribution_divergence": HighDistributionDivergenceStrategy,
    "crowded_momentum_terminal": CrowdedMomentumTerminalStrategy,
    "machine_oscillation_harvest": MachineOscillationHarvestStrategy,
    "regulatory_risk_suppression": RegulatoryRiskSuppressionStrategy,
    "liquidity_toxicity_alert": LiquidityToxicityAlertStrategy,
}


# ---------------------------------------------------------------------------
# 注册表实现
# ---------------------------------------------------------------------------


class StrategyRegistry:
    """内置策略注册表（单例）。"""

    def __init__(self) -> None:
        self._by_code: dict[str, StrategyMeta] = {m.code: m for m in _BUILTIN_METAS}
        # 当前 registry 会为已实现策略保留实例；运行时是否可执行由 meta.status 决定
        self._instances: dict[str, object] = {}
        for code, meta in self._by_code.items():
            factory = _ENABLED_STRATEGY_FACTORIES.get(code)
            if factory is not None:
                self._instances[code] = factory(meta)
            else:
                self._instances[code] = UnimplementedStrategy(meta)

    def list_all(self) -> list[StrategyMeta]:
        """返回 17 个内置策略元数据列表。"""
        return list(self._by_code.values())

    def list_by_status(self, status: StrategyStatus) -> list[StrategyMeta]:
        return [m for m in self._by_code.values() if m.status == status]

    def list_by_category(self, category: StrategyCategory) -> list[StrategyMeta]:
        return [m for m in self._by_code.values() if m.category == category]

    def get_meta(self, code: str) -> StrategyMeta | None:
        return self._by_code.get(code)

    def get_instance(self, code: str) -> object | None:
        """获取策略实例（enabled 为真实实现类，experimental 为占位类）。"""
        return self._instances.get(code)

    def is_registered(self, code: str) -> bool:
        return code in self._by_code

    def count(self) -> int:
        return len(self._by_code)


# 全局单例
_registry: StrategyRegistry | None = None


def get_registry() -> StrategyRegistry:
    """获取全局策略注册表单例。"""
    global _registry
    if _registry is None:
        _registry = StrategyRegistry()
    return _registry
