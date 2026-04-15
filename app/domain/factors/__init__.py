"""因子引擎包：统一计算入口。"""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

from app.domain.factors import price_volume, order_flow, momentum, technical, event
from app.domain.factors.base import FactorContext, FactorMeta, FactorResult, unavailable


# 全局因子注册表：factor_name -> 因子元数据
_REGISTRY: dict[str, FactorMeta] = {}
# 全局因子函数表：factor_name -> compute_fn
_COMPUTE_REGISTRY: dict[str, Callable[[FactorContext], FactorResult]] = {}


def _register_module_factors(module_registry: dict[str, object]) -> None:
    for factor_name, fn in module_registry.items():
        compute_fn = cast(Callable[[FactorContext], FactorResult], fn)
        _REGISTRY[factor_name] = FactorMeta(name=factor_name)
        _COMPUTE_REGISTRY[factor_name] = compute_fn


_register_module_factors(price_volume.REGISTRY)
_register_module_factors(order_flow.REGISTRY)
_register_module_factors(momentum.REGISTRY)
_register_module_factors(technical.REGISTRY)
_register_module_factors(event.REGISTRY)


def compute_factor(name: str, ctx: FactorContext) -> FactorResult:
    """按名称计算因子，名称未注册时返回 UNAVAILABLE。"""
    meta = _REGISTRY.get(name)
    if meta is None:
        return unavailable(name, f"因子 '{name}' 未在注册表中注册")
    compute_fn = _COMPUTE_REGISTRY.get(name)
    if compute_fn is None:
        return unavailable(name, f"因子 '{name}' 未找到计算函数")
    result = compute_fn(ctx)
    result.meta.setdefault("factor_version", meta.version)
    result.meta.setdefault("symbol", ctx.symbol)
    result.meta.setdefault("trade_date", ctx.trade_date)
    return result


def list_factor_names() -> list[str]:
    """返回所有已注册的因子名称。"""
    return list(_REGISTRY.keys())
