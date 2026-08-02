"""策略框架基础结构定义。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol

from app.domain.factors.base import FactorContext, FactorCache


# ---------------------------------------------------------------------------
# 枚举定义
# ---------------------------------------------------------------------------


class StrategyCategory(str, Enum):
    HUNT = "hunt"  # 主动寻机策略
    AVOID = "avoid"  # 风险规避策略


class StrategyStatus(str, Enum):
    ENABLED = "enabled"  # Phase 1 正式启用
    EXPERIMENTAL = "experimental"  # 实验性，不参与正式执行
    DISABLED = "disabled"  # 已关闭


class StrategyResultStatus(str, Enum):
    TRIGGERED = "triggered"  # 信号触发
    NOT_TRIGGERED = "not_triggered"  # 条件不满足，未触发
    MISSING_DATA = "missing_data"  # 依赖数据缺失
    UNAVAILABLE = "unavailable"  # 策略当前不可用（experimental 或未实现）
    ERROR = "error"  # 计算过程出错


# ---------------------------------------------------------------------------
# 策略元数据
# ---------------------------------------------------------------------------


@dataclass
class StrategyMeta:
    """策略注册表元数据（不可变，由注册表冻结）。"""

    code: str
    name: str
    category: StrategyCategory
    status: StrategyStatus
    description: str
    factor_dependencies: list[str] = field(default_factory=list)
    data_dependencies: list[str] = field(default_factory=list)
    holding_period: str = "intraday"  # intraday | 1d | 2-3d | 5-10d
    default_params: dict[str, Any] = field(default_factory=dict)
    # 盘中可执行性（Phase B-8 下沉到 meta，替代 paper_trading_intraday.py 中的 6 个硬编码 set）。
    # - intraday_executable=False：策略不在盘中 tick 中评估（如尾盘策略、纯日线策略、experimental）。
    # - intraday_required_lanes：盘中执行所需的数据 lane；任一 lane 不可用时该策略被剔除。
    #   合法 lane 取值与 IntradayLoadGuard / load_decision.disabled_data_lanes 对齐:
    #   "minute_bars" | "events" | "northbound" | "dragon_tiger" | "sector_data" | "tick_data"
    intraday_executable: bool = False
    intraday_required_lanes: tuple[str, ...] = ()
    # 策略专属盘中触发窗口（HH:MM-HH:MM），覆盖 group.execution_constraints.entry_time_window。
    # 留空元组 ()：策略遵循 group 级 entry_time_window（与其它 intraday 策略一致）；
    # 非空：仅当当前 CST 时刻落在任一 (start, end) 内时，派发器才把 OPEN/ADD 信号真正下单。
    # 典型用法：tail_execution_continuation = (("14:50","14:55"),) —— PRD 14:50~14:55 自动限价挂单。
    # EXIT / REDUCE 不受此窗口约束（风险处置不能因为窗口被 gate 住）。
    intraday_windows: tuple[tuple[str, str], ...] = ()
    # 是否在 daily（收盘后）流程中评估。
    # 默认 True：绝大多数策略在 daily 流程兜底评估（保证 intraday 未覆盖时仍有决策快照）。
    # 对纯盘中时间敏感的策略（如 tail_execution_continuation 仅 14:50~14:55 有意义）置 False,
    # 避免 intraday 已触发后 daily 再触发一次 → 同一 trade_date 产生重复下单。
    # tick 依赖策略必须 False：daily 路径无周期预算/负载护栏，禁止逐票打 MCP。
    execute_in_daily_flow: bool = True
    # MISSING_DATA 是否允许被 action_policy.missing_data_policy=strict 升级为 avoid 触发。
    # 默认 True（历史行为）。对依赖不稳定外部源（如 tick MCP）的 avoid 策略应置 False，
    # 使源故障时仅本策略 MISSING，不因 strict 阻断全组开仓或 force_exit。
    missing_data_escalatable: bool = True
    # Phase B-14：Avoid 策略级严重度（差距报告 2.4 "avoid 强度与 force_exit 缺乏分级"止血）。
    #
    # 语义：
    # - "block_only"（默认）：触发时仅阻断新开仓 / 加仓，不强制清仓。等价于原组级 avoid_policy=block_only。
    # - "hard_exit"         ：触发时对已持仓升级为 EXIT，覆盖组级 avoid_policy=block_only。
    #                         对应 PRD "hard avoid 第一闸" 语义（监管风险 / 处罚类）。
    #
    # 适用范围：
    # - 对 HUNT 策略无意义（默认 block_only，实际不会被消费）。
    # - 对 AVOID 策略：由 signal_aggregator 消费；在命中时按 severity 决定是否升级为 EXIT。
    #
    # 分级矩阵（持仓 has_position=True 场景）：
    #   group avoid_policy\strategy severity | block_only           | hard_exit
    #   block_only                           | BLOCK_NEW_ENTRY      | EXIT
    #   force_exit                           | EXIT                 | EXIT
    # 无持仓（has_position=False）：任何触发都退化为 BLOCK_NEW_ENTRY（force_exit 语义本就不适用）。
    avoid_severity: str = "block_only"
    # Phase B-15：策略级 time_stop_days 覆盖组级 action_policy.time_stop_days（差距报告 2.6 止血）。
    #
    # 语义：
    # - 0（默认）：禁用策略级覆盖，沿用 group.action_policy.time_stop_days。
    # - >0       ：该策略触发开仓/加仓所建仓位，time_stop 按本字段个性化；
    #              与组级 time_stop_days 互相独立；per-trade 决定由 trigger_strategy_code 路由。
    #
    # 映射参考 holding_period（仅 HUNT 策略有效；AVOID 不开仓，字段无意义）：
    #   intraday → 1（T+1 退出，如 opening_auction_continuation）
    #   1d       → 3~5（announcement_event 5 / dragon_tiger 5）
    #   2-3d     → 3（northbound_flow / sector_leader_diffusion）
    #   2-5d     → 5（tail_execution_continuation）
    #   5-10d    → 10（index_rebalance）
    # 注：hidden_accumulation 虽 holding_period=2-3d，但 PRD 定位 5-20 日中线吸筹
    # （"回踩 MA5/10 分批建仓"），建议 time_stop_days=10 留足承接窗口。
    time_stop_days: int = 0
    # Phase B-16（差距报告 3.5 "legacy_score 与横向分位混用"止血）：策略评分口径声明。
    #
    # 目的：
    # - 让 aggregator 能辨识"加权前分数的构造口径"，避免不同尺度直接相加时被静默掩盖；
    # - 策略实现层仍保留历史 legacy 公式作为冷启动兜底（样本 < 30 日时 rolling/cross-section 退化），
    #   但通过声明式口径 + `score_method` detail 字段让运维 / 归因看到单次决策中是否混用尺度。
    #
    # 合法取值：
    # - "percentile_preferred"（默认）：
    #     策略优先用滚动分位（rolling_pct_60d）或横向分位（cross_section_pct）作为评分，
    #     冷启动时退化到 `legacy_fallback` / `legacy_no_cross_section`。
    #     策略实现的 `detail.score_method` 会是 {rolling_pct_60d, cross_section_pct,
    #     legacy_fallback, legacy_no_cross_section} 其中之一。
    #     约 9 个 enabled 策略属于此类：opening_auction_continuation / hidden_accumulation /
    #     northbound_flow / dragon_tiger / sector_leader_diffusion / false_breakout_trap /
    #     high_distribution_divergence / crowded_momentum_terminal / machine_oscillation_harvest。
    # - "rule_based_0_1"：
    #     策略评分天生是 [0, 1] 规则分数，不涉及分位归一（event 类 / 规则驱动）。
    #     `detail.score_method` 固定：announcement_event→event_score_0_1 / index_rebalance→
    #     rebalance_score_0_1 / regulatory_risk_suppression→rule_based_0_1 /
    #     tail_execution_continuation→legacy_no_history（无 60 日历史，走规则）。
    #
    # 消费方：
    # - `signal_aggregator.aggregate_signals` 对 triggered hunts 汇总 `score_methods` 与
    #   `score_method_mixed` 两个 diagnostic 字段；
    # - 后续 Phase 可在 `weight_mode="absolute_contribution"` + percentile_preferred 全命中时
    #   进一步启用 z-score 标准化（当前版本仅做声明 + 审计，行为完全向后兼容）。
    score_normalization: str = "percentile_preferred"


# ---------------------------------------------------------------------------
# 策略运行上下文
# ---------------------------------------------------------------------------


@dataclass
class StrategyContext:
    """
    策略评估时的运行上下文。
    封装 FactorContext + FactorCache + 运行参数。
    策略不得绕过此上下文直接查询数据 provider。
    """

    factor_ctx: FactorContext
    factor_cache: FactorCache
    params: dict[str, Any] = field(default_factory=dict)

    def get_factor(self, name: str) -> Any:
        """从缓存或按需计算获取因子值，返回 FactorResult。"""
        from app.domain.factors import compute_factor

        cached = self.factor_cache.get(
            name,
            symbol=self.factor_ctx.symbol,
            trade_date=self.factor_ctx.trade_date,
        )
        if cached is not None:
            return cached
        result = compute_factor(name, self.factor_ctx)
        self.factor_cache.set(result)
        return result


# ---------------------------------------------------------------------------
# 策略评估结果
# ---------------------------------------------------------------------------


@dataclass
class StrategyResult:
    """单个策略对单个标的的评估结果。"""

    strategy_code: str
    symbol: str
    trade_date: str
    status: StrategyResultStatus
    score: float | None = None  # hunt: 触发信号强度 0-1；avoid: 风险强度 0-1
    reason: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def triggered(self) -> bool:
        return self.status == StrategyResultStatus.TRIGGERED


# ---------------------------------------------------------------------------
# 策略 protocol
# ---------------------------------------------------------------------------


class StrategyProtocol(Protocol):
    """统一策略接口。所有策略类必须实现此 protocol。"""

    meta: StrategyMeta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        """评估单个标的，返回策略结果。"""
        ...


# ---------------------------------------------------------------------------
# 占位策略基类（T5 阶段所有策略都继承此类，T6 再覆盖 evaluate）
# ---------------------------------------------------------------------------


class UnimplementedStrategy:
    """占位策略：状态固化，evaluate 返回 UNAVAILABLE，T6 替换真实实现。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        return StrategyResult(
            strategy_code=self.meta.code,
            symbol=symbol,
            trade_date=ctx.factor_ctx.trade_date,
            status=StrategyResultStatus.UNAVAILABLE,
            reason="T5 骨架占位：策略信号逻辑待 T6 实现",
        )
