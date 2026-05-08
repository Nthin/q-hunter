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
    #   合法 lane 取值与 IntradayLoadGuard / load_decision.disabled_data_lanes 对齐：
    #   "minute_bars" | "events" | "northbound" | "dragon_tiger" | "sector_data"
    intraday_executable: bool = False
    intraday_required_lanes: tuple[str, ...] = ()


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
