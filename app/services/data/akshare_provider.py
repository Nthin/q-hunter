"""AkShare 数据 provider —— 4 个 sub-provider 的聚合 facade。

Phase B-4 拆分（2026-05-06）：原 3586 行 / 73 个方法 / 一个 ``AkshareProvider`` 上帝类
按数据维度拆为 1 base + 4 sub-provider：

* :class:`app.services.data.akshare_bars_provider.BarsProvider`
  —— 日线 / 分钟线 / 交易日历 / 指数成分股变更
* :class:`app.services.data.akshare_market_flow_provider.MarketFlowProvider`
  —— 北向资金 / 龙虎榜 / 公告 / 行业板块映射 / 板块成分 / 资金流（已下线）/ 市场宽度（已下线）
* :class:`app.services.data.akshare_security_master_provider.SecurityMasterProvider`
  —— A 股列表 / 个股股本 / 业务基础信息 / 股东高管变动 / 业绩预测 / daily_basic 估值
* :class:`app.services.data.akshare_sector_provider.SectorProvider`
  —— 同花顺概念板块 / 业绩预告 / 财报预约

调用方使用方式：实例化方式不变（仍是 ``AkshareProvider()``），访问通过子属性
``provider.bars`` / ``provider.market_flow`` / ``provider.security_master`` / ``provider.sector``。

兼容性：
* 模块级熔断器 ``northbound_holdings_today_breaker`` / ``dragon_tiger_breaker`` /
  ``p0_datacenter_breaker`` 与 ``_get_gm_provider`` 通过 re-export 从
  ``akshare_provider_base`` 暴露，原 ``from app.services.data.akshare_provider import xxx``
  仍可用。
"""

from __future__ import annotations

from typing import Any

from app.services.data.akshare_bars_provider import BarsProvider
from app.services.data.akshare_market_flow_provider import MarketFlowProvider
from app.services.data.akshare_provider_base import (
    _ApiCircuitBreaker,
    _CST,
    _ProviderCache,
    _get_gm_provider,
    dragon_tiger_breaker,
    logger,
    northbound_holdings_today_breaker,
    p0_datacenter_breaker,
)
from app.services.data.akshare_sector_provider import SectorProvider
from app.services.data.akshare_security_master_provider import SecurityMasterProvider

__all__ = [
    "AkshareProvider",
    "BarsProvider",
    "MarketFlowProvider",
    "SecurityMasterProvider",
    "SectorProvider",
    "_ApiCircuitBreaker",
    "_CST",
    "_ProviderCache",
    "_get_gm_provider",
    "dragon_tiger_breaker",
    "logger",
    "northbound_holdings_today_breaker",
    "p0_datacenter_breaker",
]


class AkshareProvider:
    """聚合 4 个数据维度 sub-provider 的 facade。

    所有共享缓存、熔断器、HTTP helper 由 base 统一管理；
    sub-provider 之间通过共享的 ``_ProviderCache`` 实例共用内存 + 磁盘缓存。
    """

    provider_name = "akshare"

    def __init__(self) -> None:
        cache = _ProviderCache()
        self.bars = BarsProvider(cache)
        self.market_flow = MarketFlowProvider(cache)
        self.security_master = SecurityMasterProvider(cache)
        self.sector = SectorProvider(cache)
        # 旧字段兼容：仅供 introspection / 调试，不是公开 API
        self._cache: dict[tuple[Any, ...], Any] = cache.memory
