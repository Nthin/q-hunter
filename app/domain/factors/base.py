"""因子引擎基础结构定义。"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


# ---------------------------------------------------------------------------
# 因子状态枚举
# ---------------------------------------------------------------------------


class FactorStatus(str, Enum):
    OK = "ok"
    UNAVAILABLE = "unavailable"  # provider 不可用（Phase 1 暂不支持的因子）
    MISSING_DATA = "missing_data"  # 依赖数据缺失，拒绝静默填默认值
    EXPERIMENTAL = "experimental"  # 计算逻辑未稳定，仅供参考
    ERROR = "error"  # 计算过程抛出异常


# ---------------------------------------------------------------------------
# 因子结果
# ---------------------------------------------------------------------------


@dataclass
class FactorResult:
    """单个因子的计算结果。"""
    name: str
    status: FactorStatus
    value: Any = None  # 数值/布尔/字符串，None 表示无值
    meta: dict[str, Any] = field(default_factory=dict)
    reason: str | None = None  # 当 status != ok 时说明原因

    @property
    def ok(self) -> bool:
        return self.status == FactorStatus.OK

    @property
    def available(self) -> bool:
        return self.status in (FactorStatus.OK, FactorStatus.EXPERIMENTAL)


def missing(name: str, reason: str = "数据不足") -> FactorResult:
    """快速构造 MISSING_DATA 因子结果。"""
    return FactorResult(name=name, status=FactorStatus.MISSING_DATA, reason=reason)


def unavailable(name: str, reason: str = "Phase 1 不支持") -> FactorResult:
    """快速构造 UNAVAILABLE 因子结果。"""
    return FactorResult(name=name, status=FactorStatus.UNAVAILABLE, reason=reason)


def ok_result(name: str, value: Any, meta: dict[str, Any] | None = None) -> FactorResult:
    """快速构造 OK 因子结果。"""
    return FactorResult(name=name, status=FactorStatus.OK, value=value, meta=meta or {})


# ---------------------------------------------------------------------------
# 因子上下文（策略消费的输入包）
# ---------------------------------------------------------------------------


@dataclass
class FactorContext:
    """
    策略因子计算的输入上下文。
    包含从 provider 拉取到的原始数据引用。
    
    daily_bars:   pd.DataFrame 或 None，包含日线 OHLCV + 换手率
    minute_bars:  pd.DataFrame 或 None，包含分钟线数据
    northbound:   dict 或 None，北向资金净买入信息
    dragon_tiger: list 或 None，龙虎榜数据
    events:       list[RawEventItem]，当日事件列表（可为空）
    event_scores: dict[fingerprint -> EventScoreResult]，已评分事件
    symbol:       当前评估标的代码
    trade_date:   评估日期（YYYY-MM-DD）
    extra:        扩展字段
    """
    symbol: str
    trade_date: str
    daily_bars: Any = None  # pd.DataFrame | None
    minute_bars: Any = None  # pd.DataFrame | None
    northbound: Any = None  # dict | None
    dragon_tiger: Any = None  # list | None
    events: list[Any] = field(default_factory=list)
    event_scores: dict[str, Any] = field(default_factory=dict)
    sector_data: dict[str, Any] | None = None  # 板块扩散策略所需
    extra: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 因子缓存（单次 run 内复用）
# ---------------------------------------------------------------------------


class FactorCache:
    """单次运行内的因子结果缓存，避免重复计算。"""

    def __init__(self) -> None:
        self._cache: dict[str, FactorResult] = {}

    def get(self, name: str) -> FactorResult | None:
        return self._cache.get(name)

    def set(self, result: FactorResult) -> None:
        self._cache[result.name] = result

    def get_or_compute(
            self,
            name: str,
            compute_fn: Any,  # Callable[[], FactorResult]
    ) -> FactorResult:
        if name in self._cache:
            return self._cache[name]
        result = compute_fn()
        self._cache[name] = result
        return result

    def clear(self) -> None:
        self._cache.clear()

    def items(self):
        """只读遍历缓存项。"""
        return self._cache.items()

    def snapshot(self) -> dict[str, FactorResult]:
        """返回缓存快照（浅拷贝）。"""
        return dict(self._cache)
