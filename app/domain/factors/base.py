"""因子引擎基础结构定义。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

import pandas as pd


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


def ok_result(
    name: str, value: Any, meta: dict[str, Any] | None = None
) -> FactorResult:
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

    bars:         pd.DataFrame 或 None，通用 K 线数据引用
    daily_bars:   pd.DataFrame 或 None，包含日线 OHLCV + 换手率
    minute_bars:  pd.DataFrame 或 None，包含分钟线数据
    tick_data:    pd.DataFrame 或 None，逐笔数据
    daily_bars_map: dict[symbol -> pd.DataFrame] 或 None，多标的日线映射
    northbound:   dict 或 None，北向资金净买入信息
    dragon_tiger: list 或 None，龙虎榜数据
    events:       list[dict[str, Any]] 或 None
    event_scores: dict[fingerprint -> EventScoreResult]，已评分事件
    sector_stats: dict[str, dict[str, Any]] 或 None，板块统计数据
    symbol:       当前评估标的代码
    trade_date:   评估日期（YYYY-MM-DD）
    extra:        扩展字段
    """

    symbol: str
    trade_date: str
    bars: pd.DataFrame | None = None
    daily_bars: pd.DataFrame | None = None
    minute_bars: pd.DataFrame | None = None
    tick_data: pd.DataFrame | None = None
    daily_bars_map: dict[str, pd.DataFrame] | None = None
    northbound: dict[str, float] | dict[str, Any] | None = None
    dragon_tiger: list[dict[str, Any]] | dict[str, Any] | int | float | None = None
    events: list[dict[str, Any]] | None = None
    event_scores: dict[str, Any] = field(default_factory=dict)
    sector_stats: dict[str, dict[str, Any]] | None = None
    sector_data: dict[str, Any] | None = None  # 板块扩散策略所需
    extra: dict[str, Any] = field(default_factory=dict)
    # 当前挂钟时间（CST），用于策略内部基于时间窗的自 gate
    # （如 tail_execution_continuation 仅在 14:50~14:55 触发挂单）。
    # - daily 评估路径：由 paper_trading_daily 填 15:00 CST；
    # - intraday 评估路径：由 paper_trading_intraday 填 now_cst；
    # - 其他离线/测试路径：None 即可，策略内应把 None 视为"未提供"而非"窗口外"。
    now: datetime | None = None
    # 本次评估所用的事件源是否**已成功加载**（与"该标的当日无事件"区分开）。
    # True：事件源可用 → 某标的 event_scores 为空只代表"当日无事件"（已确认的零值），
    #       不得再报 MISSING_DATA，否则会把"无消息"误当"数据未知"，进而污染
    #       聚合器的未评估判定（方案 §3.7 弱信号退出抑制）。
    # False（默认）：无法区分，按未知处理（fail-closed，保持历史行为）。
    # 见 review 规则第九条：禁止把"查询失败/未知"与"成功但为零值"压成同一个值。
    event_source_loaded: bool = False


@dataclass(frozen=True)
class FactorMeta:
    """因子注册元数据。"""

    name: str
    version: str = "1.0.0"


# ---------------------------------------------------------------------------
# 因子缓存（单次 run 内复用）
# ---------------------------------------------------------------------------


class FactorCache:
    """单次运行内的因子结果缓存，避免重复计算。"""

    def __init__(self) -> None:
        self._cache: dict[str, FactorResult] = {}
        self._default_factor_version = FactorMeta(
            name="__factor_cache_default__"
        ).version

    @staticmethod
    def _build_key(
        factor_name: str,
        version: str,
        symbol: str = "",
        trade_date: str = "",
    ) -> str:
        return f"{factor_name}:{version}:{symbol}:{trade_date}"

    def get(
        self, name: str, symbol: str = "", trade_date: str = ""
    ) -> FactorResult | None:
        key = self._build_key(name, self._default_factor_version, symbol, trade_date)
        return self._cache.get(key)

    def set(self, result: FactorResult) -> None:
        version = str(result.meta.get("factor_version", self._default_factor_version))
        symbol = str(result.meta.get("symbol", ""))
        trade_date = str(result.meta.get("trade_date", ""))
        key = self._build_key(result.name, version, symbol, trade_date)
        self._cache[key] = result

    def get_or_compute(
        self,
        name: str,
        compute_fn: Any,  # Callable[[], FactorResult]
        symbol: str = "",
        trade_date: str = "",
    ) -> FactorResult:
        cached = self.get(name, symbol=symbol, trade_date=trade_date)
        if cached is not None:
            return cached
        result = compute_fn()
        self.set(result)
        return result

    def clear(self) -> None:
        self._cache.clear()

    def items(self):
        """只读遍历缓存项。"""
        return self._cache.items()

    def snapshot(self) -> dict[str, FactorResult]:
        """返回缓存快照（浅拷贝）。"""
        return dict(self._cache)
