"""策略注册表：17 个内置策略的完整元数据目录。

状态冻结：13 个 enabled，4 个 experimental。
"""

from __future__ import annotations

from app.domain.strategies.avoid import (
    FalseBreakoutTrapStrategy,
    HighDistributionDivergenceStrategy,
    CrowdedMomentumTerminalStrategy,
    MachineOscillationHarvestStrategy,
    RegulatoryRiskSuppressionStrategy,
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
)

# ---------------------------------------------------------------------------
# 17 个内置策略元数据定义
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
        description="识别尾盘量价异动延续信号，基于尾盘量比和 VWAP 偏离度。",
        factor_dependencies=["tail_volume_ratio", "dev_vwap", "gap"],
        data_dependencies=["daily_bars", "minute_bars"],
        holding_period="intraday",
        default_params={"tail_vol_threshold": 0.35, "dev_vwap_min": 0.005},
        # 尾盘策略：仅在收盘阶段有意义，不进入盘中逐 tick 评估。
        intraday_executable=False,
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
    ),
    StrategyMeta(
        code="index_rebalance",
        name="指数调仓流入",
        category=StrategyCategory.HUNT,
        status=StrategyStatus.ENABLED,
        description="在指数成分股调整窗口期捕获被动资金流入预期。",
        factor_dependencies=["index_rebalance_score", "northbound_flow", "ret_20"],
        data_dependencies=["daily_bars", "events"],
        holding_period="5-10d",
        default_params={"rebalance_score_min": 0.5},
        # 双 lane 依赖：events 用于计算 index_rebalance_score（核心评分）；
        # northbound 用于增强评分（rb_score+0.1）。任一 lane 被熔断时
        # 评分都会显著退化，按合并语义直接剖除。
        # 与拆分前 _NORTHBOUND_INTRADAY_STRATEGIES（仅按 northbound drop）相比，
        # 新版增加了「events 被熔断时也 drop」的严格性；功能上等价于
        # 旧逻辑中策略被加载但拿不到 events 数据 → 评分=0 → NOT_TRIGGERED。
        intraday_executable=True,
        intraday_required_lanes=("northbound", "events"),
    ),
    StrategyMeta(
        code="announcement_event",
        name="公告事件驱动",
        category=StrategyCategory.HUNT,
        status=StrategyStatus.ENABLED,
        description="通过关键词/LLM 对公告情感评分，识别重大正面催化剂。",
        factor_dependencies=["event_score", "risk_flag", "gap"],
        data_dependencies=["daily_bars", "events"],
        holding_period="1d",
        default_params={"event_score_min": 0.6, "risk_flag_block": True},
        # 依赖 events lane（事件拉取 + 评分）。
        intraday_executable=True,
        intraday_required_lanes=("events",),
    ),
    StrategyMeta(
        code="northbound_flow",
        name="北向资金跟踪",
        category=StrategyCategory.HUNT,
        status=StrategyStatus.ENABLED,
        description="跟踪北向资金标的级持股变动，识别持续净流入标的。",
        factor_dependencies=["northbound_flow", "ret_20", "ma_20"],
        data_dependencies=["daily_bars", "northbound"],
        holding_period="2-3d",
        default_params={"flow_threshold_m": 500},
        # 直接依赖 northbound lane。
        intraday_executable=True,
        intraday_required_lanes=("northbound",),
    ),
    StrategyMeta(
        code="dragon_tiger",
        name="龙虎榜强势跟踪",
        category=StrategyCategory.HUNT,
        status=StrategyStatus.ENABLED,
        description="龙虎榜上榜后识别机构净买入强度，允许无分钟线时降级运行。",
        factor_dependencies=["dragon_tiger_strength", "turnover_rate", "dev_vwap"],
        data_dependencies=["daily_bars", "dragon_tiger"],
        holding_period="1d",
        default_params={"min_net_buy_m": 3000},
        # 依赖 dragon_tiger lane（T-1 龙虎榜快照）；minute_bars 不可用时允许降级运行，不作为 required_lane。
        intraday_executable=True,
        intraday_required_lanes=("dragon_tiger",),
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
    ),
    # -----------------------------------------------------------------------
    # Experimental 策略（12 个）
    # -----------------------------------------------------------------------
    StrategyMeta(
        code="impact_sweep_recovery",
        name="冲击清扫恢复（实验）",
        category=StrategyCategory.HUNT,
        status=StrategyStatus.EXPERIMENTAL,
        description="识别大单冲击清扫后的流动性恢复反弹机会。依赖逐笔数据（Phase 1 不可用）。",
        factor_dependencies=["abr", "vwap", "dev_vwap"],
        data_dependencies=["minute_bars", "tick_data"],
        holding_period="intraday",
        default_params={},
    ),
    StrategyMeta(
        code="liquidity_crash_recovery",
        name="流动性崩溃恢复（实验）",
        category=StrategyCategory.HUNT,
        status=StrategyStatus.EXPERIMENTAL,
        description="识别短期流动性异常崩溃后的快速恢复机会。实验性，信号稳定性待验证。",
        factor_dependencies=["abr", "amp_5", "vwap"],
        data_dependencies=["minute_bars", "tick_data"],
        holding_period="intraday",
        default_params={},
    ),
    StrategyMeta(
        code="intraday_execution_follow",
        name="日内执行跟随（实验）",
        category=StrategyCategory.HUNT,
        status=StrategyStatus.EXPERIMENTAL,
        description="实时跟随机构日内分批建仓执行节奏。依赖高频数据，Phase 1 不可用。",
        factor_dependencies=["abr", "northbound_flow", "vwap"],
        data_dependencies=["minute_bars", "tick_data"],
        holding_period="intraday",
        default_params={},
    ),
    StrategyMeta(
        code="sector_leader_diffusion",
        name="板块龙头扩散",
        category=StrategyCategory.HUNT,
        status=StrategyStatus.ENABLED,
        description="龙头股异动后识别板块内扩散传导路径，捕获补涨机会。",
        factor_dependencies=[
            "ret_20",
            "northbound_flow",
            "dragon_tiger_strength",
            "leader_strength",
            "sector_breadth",
        ],
        data_dependencies=["daily_bars", "northbound", "dragon_tiger", "sector_data"],
        holding_period="2-3d",
        default_params={
            "min_breadth": 0.20,
            "min_leader_strength": 0.15,
            "max_follower_ret": 0.06,
        },
        # 依赖 sector_data lane（板块统计 = industry_map + ths_sector_map）。
        # 说明：northbound / dragon_tiger 以 “如果可用会补足信号强度” 的软依赖驱动，
        # 以及 minute_bars 仅作为 daily_bars 不足时的降级补充，都不作为 required_lane；
        # 这与拆分前仅出现于 _SECTOR_INTRADAY_STRATEGIES 的行为完全一致。
        intraday_executable=True,
        intraday_required_lanes=("sector_data",),
    ),
    StrategyMeta(
        code="liquidity_toxicity_alert",
        name="流动性毒性警报（实验）",
        category=StrategyCategory.AVOID,
        status=StrategyStatus.EXPERIMENTAL,
        description="实验性流动性毒性检测：识别异常大单反向拍卖等毒性流动性结构。依赖 L2 数据。",
        factor_dependencies=["abr", "vwap", "amp_5"],
        data_dependencies=["minute_bars", "tick_data"],
        holding_period="intraday",
        default_params={},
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
    # Avoid enabled
    "false_breakout_trap": FalseBreakoutTrapStrategy,
    "high_distribution_divergence": HighDistributionDivergenceStrategy,
    "crowded_momentum_terminal": CrowdedMomentumTerminalStrategy,
    "machine_oscillation_harvest": MachineOscillationHarvestStrategy,
    "regulatory_risk_suppression": RegulatoryRiskSuppressionStrategy,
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
