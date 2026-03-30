"""因子引擎包：统一计算入口。"""
from __future__ import annotations

from collections.abc import Callable
from typing import cast

from app.domain.factors.base import FactorContext, FactorResult, unavailable

from app.domain.factors import price_volume, order_flow, momentum, technical, event

# 全局因子注册表：factor_name -> compute_fn
_REGISTRY: dict[str, Callable[[FactorContext], FactorResult]] = {}
_REGISTRY.update(price_volume.REGISTRY)
_REGISTRY.update(order_flow.REGISTRY)
_REGISTRY.update(momentum.REGISTRY)
_REGISTRY.update(technical.REGISTRY)
_REGISTRY.update(event.REGISTRY)


def compute_factor(name: str, ctx: FactorContext) -> FactorResult:
    """按名称计算因子，名称未注册时返回 UNAVAILABLE。"""
    fn = _REGISTRY.get(name)
    if fn is None:
        return unavailable(name, f"因子 '{name}' 未在注册表中注册")
    compute_fn = cast(Callable[[FactorContext], FactorResult], fn)
    return compute_fn(ctx)


def list_factor_names() -> list[str]:
    """返回所有已注册的因子名称。"""
    return list(_REGISTRY.keys())
