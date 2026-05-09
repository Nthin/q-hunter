"""模拟交易 sub-service 共享基类与跨域调用契约（Phase B-16）。

背景：facade `PaperTradingService` 聚合 8 个 sub-service，每个 sub-service 通过
`self._service` 反向引用访问 `db / bridge / provider / registry` 与其它 sub-service。
此前跨域互访是纯 duck-typing 约束，容易让调用图演化成网状，不利于理解与回归。

本模块把 sub-service 分成 4 个层级（严格按已观察到的调用图设计，不改变既有行为）：

| Layer                    | Sub-service                                   | 允许 outbound（`self._service.<sub>.xxx`）        |
|--------------------------|-----------------------------------------------|--------------------------------------------------|
| L0 foundation（基础设施）    | `lifecycle`, `candidates`                     | —（只读 db / provider / bridge / registry）       |
| L1 atomic（原子操作）        | `reconciler`, `orders`, `snapshot`, `attribution` | 仅显式白名单内的同层或 L0                         |
| L2 workflow（流程编排）      | `daily`                                       | 所有 L0 + L1                                     |
| L3 readonly（只读报表）      | `comparison`                                  | —                                                 |

契约要点（核心不变量）：

1. **方向约束**：L0 不得调用任何 L1 / L2 / L3；L1 不得调用 L2 / L3；L3 不得调用任何 L1 / L2
   （L3 可以调 L0，当前未使用到）。
2. **白名单约束**：每个 sub-service 通过 ``ALLOWED_CROSS_CALLS`` 声明它**能**访问的
   其它 sub-service 属性名集合；未列出的属性在跨域调用中视为违约。
3. **底层资源不受限**：`self._service.db` / `self._service.bridge` /
   `self._service.provider` / `self._service.registry` / `self._service._get_*_provider()`
   是 facade 级共享入口，所有 sub-service 都可使用。
4. **外部入口**：API / scheduler / intraday 等调用方只能走 facade 属性
   （`svc.lifecycle.x` / `svc.daily.x` / `svc.comparison.x` 等），不得直接 import
   sub-service 类。

已观察到的跨域边（验证集，与白名单一致）：

- `lifecycle` → ∅
- `candidates` → ∅
- `attribution` → ∅
- `comparison` → ∅
- `reconciler` → {`lifecycle`, `orders`, `attribution`}
- `orders` → {`reconciler`, `attribution`}
- `snapshot` → {`reconciler`, `orders`}
- `daily` → {`lifecycle`, `candidates`, `reconciler`, `orders`, `snapshot`}

`orders ↔ reconciler` 是**唯一的同层双向边**（卖单阻塞 + PnL 回填），属于白名单内
显式声明的强耦合点，不作为"禁止"处理。

静态验证：`tests/test_paper_service_layering.py` 以 ``ast`` 扫描 8 个 sub-service
源码，校验每处 `self._service.<attr>.xxx`（以及 `service.<attr>.xxx` 自由函数形式）
均在对应类的 ``ALLOWED_CROSS_CALLS`` 白名单中，否则测试失败。新增方法 / 新增跨域
调用时必须同步更新白名单，否则 CI 会拦截。

这种 back-ref 模式与 akshare facade 的 `_ProviderCache` 共享方式同构：sub-service
之间通过 facade 协调状态共享，跨 facade 实例不共享。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from app.services.paper_trading_service import PaperTradingService


# 所有合法 sub-service 属性名（与 PaperTradingService.__init__ 中的属性名一一对应）。
# 同步更新点：facade 增删 sub-service 时需一起改。
KNOWN_SUB_SERVICE_ATTRS: frozenset[str] = frozenset(
    {
        "lifecycle",
        "candidates",
        "reconciler",
        "orders",
        "snapshot",
        "daily",
        "comparison",
        "attribution",
    }
)


# 允许在 `self._service.<name>` 访问但不属于 sub-service 的 facade 级资源。
# 静态检查器将其视为白名单外资源，跳过跨域调用校验。
FACADE_SHARED_RESOURCE_ATTRS: frozenset[str] = frozenset(
    {
        "db",
        "bridge",
        "provider",
        "registry",
        "_event_provider",
        "_baostock_provider",
        "_xueqiu_provider",
        "_realtime_market_provider",
        "_get_event_provider",
        "_get_baostock_provider",
        "_get_xueqiu_provider",
        "_get_realtime_market_provider",
    }
)


# 分层常量（用于诊断与测试报告文本）
SERVICE_LAYER_L0_FOUNDATION = "L0_foundation"
SERVICE_LAYER_L1_ATOMIC = "L1_atomic"
SERVICE_LAYER_L2_WORKFLOW = "L2_workflow"
SERVICE_LAYER_L3_READONLY = "L3_readonly"


# 层级方向约束：上层可调下层，下层不可调上层。
# 越小表示越基础；L0=0, L1=1, L2=2, L3 独立为 3（只读，不调任何 sub-service）。
_LAYER_RANK: dict[str, int] = {
    SERVICE_LAYER_L0_FOUNDATION: 0,
    SERVICE_LAYER_L1_ATOMIC: 1,
    SERVICE_LAYER_L2_WORKFLOW: 2,
    SERVICE_LAYER_L3_READONLY: 3,
}


class BasePaperSubService:
    """所有 paper trading sub-service 的共享基类。

    子类必须覆写 ``SERVICE_LAYER`` 与 ``ALLOWED_CROSS_CALLS``；
    ``__init_subclass__`` 会把每个子类登记到模块级 ``SUB_SERVICE_CONTRACTS``，
    供 ``tests/test_paper_service_layering.py`` 做静态校验。
    """

    #: 子类所在层级（必须覆写），见上方 SERVICE_LAYER_L* 常量。
    SERVICE_LAYER: ClassVar[str] = ""

    #: 子类**允许**在源码中访问的其它 sub-service 属性名集合。
    #: 例：``frozenset({"lifecycle", "orders"})``。空集表示不允许跨域调用。
    ALLOWED_CROSS_CALLS: ClassVar[frozenset[str]] = frozenset()

    def __init__(self, service: "PaperTradingService") -> None:
        self._service = service

    @property
    def db(self) -> "Session":
        return self._service.db

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        # 允许中间抽象类不声明（仅最终叶子类参与契约登记）；约定：
        # SERVICE_LAYER 非空的子类就是"正式 sub-service"，必须完成登记与校验。
        layer = getattr(cls, "SERVICE_LAYER", "")
        if not layer:
            return

        if layer not in _LAYER_RANK:
            raise TypeError(
                f"BasePaperSubService 子类 {cls.__name__} 声明了非法 "
                f"SERVICE_LAYER={layer!r}；合法取值：{sorted(_LAYER_RANK)}"
            )

        cross = getattr(cls, "ALLOWED_CROSS_CALLS", frozenset())
        if not isinstance(cross, (frozenset, set)):
            raise TypeError(
                f"BasePaperSubService 子类 {cls.__name__}.ALLOWED_CROSS_CALLS 必须是 frozenset/set"
            )
        unknown = set(cross) - KNOWN_SUB_SERVICE_ATTRS
        if unknown:
            raise TypeError(
                f"BasePaperSubService 子类 {cls.__name__}.ALLOWED_CROSS_CALLS 包含未知 "
                f"sub-service：{sorted(unknown)}；合法集合：{sorted(KNOWN_SUB_SERVICE_ATTRS)}"
            )

        SUB_SERVICE_CONTRACTS[cls.__name__] = SubServiceContract(
            class_name=cls.__name__,
            layer=layer,
            allowed_cross_calls=frozenset(cross),
        )


class SubServiceContract:
    """静态契约登记项（值对象）。"""

    __slots__ = ("class_name", "layer", "allowed_cross_calls")

    def __init__(
        self,
        *,
        class_name: str,
        layer: str,
        allowed_cross_calls: frozenset[str],
    ) -> None:
        self.class_name = class_name
        self.layer = layer
        self.allowed_cross_calls = allowed_cross_calls

    @property
    def layer_rank(self) -> int:
        return _LAYER_RANK[self.layer]

    def may_call(self, target_layer: str) -> bool:
        """层级方向校验：允许调用同层或更基础的层。

        - L3（readonly）除 L0 外一律不可调（保持只读语义，当前实现 comparison
          对任何 sub-service 都为空集，方向条件是冗余的多重保护）。
        - L0（foundation）不得调用任何 sub-service（ALLOWED_CROSS_CALLS 必须为空）。
        """
        if self.layer == SERVICE_LAYER_L0_FOUNDATION:
            return False
        if self.layer == SERVICE_LAYER_L3_READONLY:
            return target_layer == SERVICE_LAYER_L0_FOUNDATION
        return _LAYER_RANK[target_layer] <= self.layer_rank


#: 模块级契约登记表（类名 → SubServiceContract）。
#: 在 BasePaperSubService.__init_subclass__ 中自动登记。
SUB_SERVICE_CONTRACTS: dict[str, SubServiceContract] = {}


__all__ = [
    "BasePaperSubService",
    "SubServiceContract",
    "SUB_SERVICE_CONTRACTS",
    "KNOWN_SUB_SERVICE_ATTRS",
    "FACADE_SHARED_RESOURCE_ATTRS",
    "SERVICE_LAYER_L0_FOUNDATION",
    "SERVICE_LAYER_L1_ATOMIC",
    "SERVICE_LAYER_L2_WORKFLOW",
    "SERVICE_LAYER_L3_READONLY",
]
