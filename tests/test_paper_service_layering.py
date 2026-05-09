"""静态契约测试：PaperTradingService sub-service 分层与跨域调用白名单（Phase B-16）。

差距报告 3.4 止血：此前 facade 的 8 个 sub-service 通过 ``self._service.<sub>`` 反向
互访，没有明确的方向约束与白名单；本测试以 ``ast`` 静态扫描 8 个源码文件，逐行
校验每处 ``self._service.<attr>.xxx`` / ``service.<attr>.xxx`` 访问都满足：

1. ``<attr>`` 要么是 ``KNOWN_SUB_SERVICE_ATTRS``（8 个正式 sub-service），要么是
   ``FACADE_SHARED_RESOURCE_ATTRS``（``db`` / ``bridge`` / ``provider`` / ``registry``
   与 4 个懒加载 provider 入口）。
2. 若 ``<attr>`` 是 sub-service，则必须在**调用者类**的 ``ALLOWED_CROSS_CALLS`` 中。
3. 层级方向正确：调用者层级 ``may_call(target_layer)`` 返回 ``True``。

同时覆盖：

- 所有 8 个子类在 import ``PaperTradingService`` 后都登记到 ``SUB_SERVICE_CONTRACTS``。
- facade ``PaperTradingService`` 的 8 个属性名与 ``KNOWN_SUB_SERVICE_ATTRS`` 完全一致。
- ``BasePaperSubService.__init_subclass__`` 会拒绝非法 ``SERVICE_LAYER`` 与未知
  ``ALLOWED_CROSS_CALLS`` 条目。
- 层级方向规则符合预期（L0 不可调 L1/L2/L3、L3 不可调 L1/L2）。

新增跨域调用 / 新增 sub-service 时必须同步更新白名单；否则本测试会失败，CI
拦截。同步路径（3 处）：

1. 调用者 sub-service 类的 ``ALLOWED_CROSS_CALLS``（源码内）；
2. ``paper_trading_base.py::KNOWN_SUB_SERVICE_ATTRS``（新增 sub-service 时）；
3. ``PaperTradingService.__init__`` 中的属性赋值（facade 内）。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.services.paper_trading_base import (
    FACADE_SHARED_RESOURCE_ATTRS,
    KNOWN_SUB_SERVICE_ATTRS,
    SERVICE_LAYER_L0_FOUNDATION,
    SERVICE_LAYER_L1_ATOMIC,
    SERVICE_LAYER_L2_WORKFLOW,
    SERVICE_LAYER_L3_READONLY,
    SUB_SERVICE_CONTRACTS,
    BasePaperSubService,
)

# 触发 PaperTradingService import，确保 __init_subclass__ 完成所有 8 个子类登记。
from app.services.paper_trading_service import PaperTradingService  # noqa: F401

_SERVICES_DIR = (
    Path(__file__).resolve().parent.parent / "app" / "services"
)


# ---------------------------------------------------------------------------
# Fixture：源码 AST + 每文件的 sub-service 类名 → 类体映射
# ---------------------------------------------------------------------------

SUB_SERVICE_SOURCE_FILES: dict[str, str] = {
    "LifecycleService": "paper_trading_lifecycle.py",
    "CandidatePoolService": "paper_trading_candidates.py",
    "OrderReconcilerService": "paper_trading_reconciler.py",
    "OrderPlacementService": "paper_trading_orders.py",
    "DecisionSnapshotService": "paper_trading_snapshot.py",
    "DailyRunService": "paper_trading_daily.py",
    "ComparisonService": "paper_trading_comparison.py",
    "AttributionService": "paper_trading_attribution.py",
}


def _parse_class_body(class_name: str) -> ast.ClassDef:
    path = _SERVICES_DIR / SUB_SERVICE_SOURCE_FILES[class_name]
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return node
    raise AssertionError(f"class {class_name} not found in {path}")


def _iter_service_attr_accesses(
    class_body: ast.ClassDef,
) -> list[tuple[str, ast.Attribute, int]]:
    """遍历类体，抓取所有 `self._service.<attr>` 属性访问（忽略方法调用后的形参）。

    命中规则：``<expr>._service.<attr>`` 其中 ``<expr>`` 可以是 ``self`` 或
    模块级自由函数里的 ``service``（`paper_trading_intraday` 模式）——本类体
    扫描不需要匹配 ``service``，只关心 ``self._service.<attr>``。

    返回：``(attr_name, node, lineno)`` 列表。
    """
    hits: list[tuple[str, ast.Attribute, int]] = []
    for node in ast.walk(class_body):
        if not isinstance(node, ast.Attribute):
            continue
        # 匹配 `self._service.<attr>` 链式属性访问：
        # node.value 是 ``self._service`` 的 Attribute，其中
        # node.value.value 是 ``self`` 的 Name，node.value.attr == "_service"。
        inner = node.value
        if not isinstance(inner, ast.Attribute):
            continue
        if inner.attr != "_service":
            continue
        root = inner.value
        if not (isinstance(root, ast.Name) and root.id == "self"):
            continue
        hits.append((node.attr, node, node.lineno))
    return hits


# ---------------------------------------------------------------------------
# 1. SUB_SERVICE_CONTRACTS 登记完整性
# ---------------------------------------------------------------------------


def test_all_eight_sub_services_registered() -> None:
    """导入 facade 后，8 个 sub-service 全部登记到 SUB_SERVICE_CONTRACTS。"""
    expected = set(SUB_SERVICE_SOURCE_FILES.keys())
    assert set(SUB_SERVICE_CONTRACTS.keys()) == expected


def test_facade_exposes_eight_sub_service_attrs() -> None:
    """PaperTradingService facade 的 8 个 sub-service 属性名与白名单一致。"""
    import inspect

    source = inspect.getsource(PaperTradingService)
    # __init__ 中的赋值：self.<attr> = <ClassName>(self)
    assignments = {
        "lifecycle": "LifecycleService",
        "candidates": "CandidatePoolService",
        "reconciler": "OrderReconcilerService",
        "orders": "OrderPlacementService",
        "snapshot": "DecisionSnapshotService",
        "daily": "DailyRunService",
        "comparison": "ComparisonService",
        "attribution": "AttributionService",
    }
    for attr, cls in assignments.items():
        assert f"self.{attr} = {cls}(self)" in source, (
            f"facade 缺少属性 self.{attr} = {cls}(self)"
        )
    assert set(assignments.keys()) == KNOWN_SUB_SERVICE_ATTRS


# ---------------------------------------------------------------------------
# 2. 静态扫描每个 sub-service 的跨域调用
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("class_name", sorted(SUB_SERVICE_SOURCE_FILES.keys()))
def test_cross_service_calls_respect_whitelist(class_name: str) -> None:
    """静态扫描每个 sub-service 的 `self._service.<attr>` 访问，校验白名单。"""
    contract = SUB_SERVICE_CONTRACTS[class_name]
    class_body = _parse_class_body(class_name)

    violations: list[str] = []
    seen_cross_calls: set[str] = set()

    for attr, _node, lineno in _iter_service_attr_accesses(class_body):
        if attr in FACADE_SHARED_RESOURCE_ATTRS:
            # 共享资源（db / bridge / provider / registry / lazy providers）跳过
            continue
        if attr not in KNOWN_SUB_SERVICE_ATTRS:
            violations.append(
                f"L{lineno}: self._service.{attr} 既不是 sub-service 也不是 "
                f"facade 共享资源"
            )
            continue
        # sub-service 跨域调用
        seen_cross_calls.add(attr)
        if attr not in contract.allowed_cross_calls:
            violations.append(
                f"L{lineno}: {class_name} 访问 self._service.{attr}，但不在 "
                f"ALLOWED_CROSS_CALLS={sorted(contract.allowed_cross_calls)} 中"
            )
            continue
        # 层级方向校验：依赖 SUB_SERVICE_CONTRACTS 找到目标类 → target layer
        target_class = _attr_to_class_name(attr)
        target_contract = SUB_SERVICE_CONTRACTS[target_class]
        if not contract.may_call(target_contract.layer):
            violations.append(
                f"L{lineno}: {class_name} ({contract.layer}) → "
                f"{target_class} ({target_contract.layer}) 违反层级方向"
            )

    assert not violations, (
        f"{class_name} 跨域调用违反白名单 / 层级契约：\n  - "
        + "\n  - ".join(violations)
    )

    # 额外自洽性：ALLOWED_CROSS_CALLS 不应包含"实际源码中从未访问"的条目
    # （防止白名单膨胀后不再反映真实调用图）。
    unused = contract.allowed_cross_calls - seen_cross_calls
    assert not unused, (
        f"{class_name}.ALLOWED_CROSS_CALLS 包含未实际使用的条目：{sorted(unused)}；"
        f"请收紧为仅包含实际调用的 sub-service。"
    )


def _attr_to_class_name(attr: str) -> str:
    mapping = {
        "lifecycle": "LifecycleService",
        "candidates": "CandidatePoolService",
        "reconciler": "OrderReconcilerService",
        "orders": "OrderPlacementService",
        "snapshot": "DecisionSnapshotService",
        "daily": "DailyRunService",
        "comparison": "ComparisonService",
        "attribution": "AttributionService",
    }
    return mapping[attr]


# ---------------------------------------------------------------------------
# 3. 层级方向规则（may_call）
# ---------------------------------------------------------------------------


def test_layer_direction_rules() -> None:
    """单元覆盖 SubServiceContract.may_call 的层级方向矩阵。"""
    from app.services.paper_trading_base import SubServiceContract

    l0 = SubServiceContract(
        class_name="X", layer=SERVICE_LAYER_L0_FOUNDATION, allowed_cross_calls=frozenset()
    )
    l1 = SubServiceContract(
        class_name="X", layer=SERVICE_LAYER_L1_ATOMIC, allowed_cross_calls=frozenset()
    )
    l2 = SubServiceContract(
        class_name="X", layer=SERVICE_LAYER_L2_WORKFLOW, allowed_cross_calls=frozenset()
    )
    l3 = SubServiceContract(
        class_name="X", layer=SERVICE_LAYER_L3_READONLY, allowed_cross_calls=frozenset()
    )

    # L0 foundation：不得调任何 sub-service（包括自己那层）。
    assert not l0.may_call(SERVICE_LAYER_L0_FOUNDATION)
    assert not l0.may_call(SERVICE_LAYER_L1_ATOMIC)
    assert not l0.may_call(SERVICE_LAYER_L2_WORKFLOW)
    assert not l0.may_call(SERVICE_LAYER_L3_READONLY)

    # L1 atomic：可调 L0、可调同层（peer 白名单细化）。
    assert l1.may_call(SERVICE_LAYER_L0_FOUNDATION)
    assert l1.may_call(SERVICE_LAYER_L1_ATOMIC)
    assert not l1.may_call(SERVICE_LAYER_L2_WORKFLOW)
    assert not l1.may_call(SERVICE_LAYER_L3_READONLY)

    # L2 workflow：可调 L0 + L1 + 同层。
    assert l2.may_call(SERVICE_LAYER_L0_FOUNDATION)
    assert l2.may_call(SERVICE_LAYER_L1_ATOMIC)
    assert l2.may_call(SERVICE_LAYER_L2_WORKFLOW)
    assert not l2.may_call(SERVICE_LAYER_L3_READONLY)

    # L3 readonly：仅可调 L0（当前未使用，保留语义）。
    assert l3.may_call(SERVICE_LAYER_L0_FOUNDATION)
    assert not l3.may_call(SERVICE_LAYER_L1_ATOMIC)
    assert not l3.may_call(SERVICE_LAYER_L2_WORKFLOW)
    assert not l3.may_call(SERVICE_LAYER_L3_READONLY)


# ---------------------------------------------------------------------------
# 4. __init_subclass__ 校验
# ---------------------------------------------------------------------------


def test_init_subclass_rejects_invalid_layer() -> None:
    with pytest.raises(TypeError, match="非法 SERVICE_LAYER"):

        class _Bad(BasePaperSubService):  # noqa: N801
            SERVICE_LAYER = "L99_bogus"
            ALLOWED_CROSS_CALLS = frozenset()


def test_init_subclass_rejects_unknown_cross_call() -> None:
    with pytest.raises(TypeError, match="包含未知 sub-service"):

        class _Bad(BasePaperSubService):  # noqa: N801
            SERVICE_LAYER = SERVICE_LAYER_L1_ATOMIC
            ALLOWED_CROSS_CALLS = frozenset({"nonexistent_sub_service"})


def test_init_subclass_rejects_non_frozenset_cross_call() -> None:
    with pytest.raises(TypeError, match="必须是 frozenset/set"):

        class _Bad(BasePaperSubService):  # noqa: N801
            SERVICE_LAYER = SERVICE_LAYER_L1_ATOMIC
            ALLOWED_CROSS_CALLS = ["reconciler"]  # type: ignore[assignment]


def test_init_subclass_skips_declaration_when_layer_empty() -> None:
    """SERVICE_LAYER 未声明的中间抽象类不参与登记（兼容未来扩展）。"""

    before = set(SUB_SERVICE_CONTRACTS.keys())

    class _AbstractMiddle(BasePaperSubService):  # noqa: N801
        """未声明 SERVICE_LAYER 的中间类：登记表不应增加条目。"""

    after = set(SUB_SERVICE_CONTRACTS.keys())
    assert before == after


# ---------------------------------------------------------------------------
# 5. 契约自洽：每个 contract 的 allowed_cross_calls 自身必须符合层级方向
# ---------------------------------------------------------------------------


def test_contract_allowed_cross_calls_self_consistent() -> None:
    """每个 sub-service 声明的白名单本身必须满足 may_call 方向规则。"""
    for class_name, contract in SUB_SERVICE_CONTRACTS.items():
        for attr in contract.allowed_cross_calls:
            target_class = _attr_to_class_name(attr)
            target_contract = SUB_SERVICE_CONTRACTS[target_class]
            assert contract.may_call(target_contract.layer), (
                f"{class_name} ({contract.layer}) 声明 ALLOWED_CROSS_CALLS "
                f"包含 {attr} → {target_class} ({target_contract.layer})，"
                f"但层级方向不允许"
            )


# ---------------------------------------------------------------------------
# 6. 冻结期望的层级分布（失败即提醒：调整分层需同步本测试与文档）
# ---------------------------------------------------------------------------


EXPECTED_LAYERS: dict[str, str] = {
    "LifecycleService": SERVICE_LAYER_L0_FOUNDATION,
    "CandidatePoolService": SERVICE_LAYER_L0_FOUNDATION,
    "OrderReconcilerService": SERVICE_LAYER_L1_ATOMIC,
    "OrderPlacementService": SERVICE_LAYER_L1_ATOMIC,
    "DecisionSnapshotService": SERVICE_LAYER_L1_ATOMIC,
    "AttributionService": SERVICE_LAYER_L1_ATOMIC,
    "DailyRunService": SERVICE_LAYER_L2_WORKFLOW,
    "ComparisonService": SERVICE_LAYER_L3_READONLY,
}


def test_frozen_layer_assignment() -> None:
    actual = {k: v.layer for k, v in SUB_SERVICE_CONTRACTS.items()}
    assert actual == EXPECTED_LAYERS, (
        "sub-service 分层与冻结期望不一致；若有意调整，请同步更新："
        " (a) 对应 service 源码 SERVICE_LAYER / ALLOWED_CROSS_CALLS； "
        "(b) docs/common/architecture.md §3.1 layering 说明； "
        "(c) 本测试 EXPECTED_LAYERS。"
    )


EXPECTED_CROSS_CALLS: dict[str, frozenset[str]] = {
    "LifecycleService": frozenset(),
    "CandidatePoolService": frozenset(),
    "OrderReconcilerService": frozenset({"lifecycle", "orders", "attribution"}),
    "OrderPlacementService": frozenset({"reconciler", "attribution"}),
    "DecisionSnapshotService": frozenset({"reconciler", "orders"}),
    "AttributionService": frozenset(),
    "DailyRunService": frozenset(
        {"lifecycle", "candidates", "reconciler", "orders", "snapshot"}
    ),
    "ComparisonService": frozenset(),
}


def test_frozen_cross_call_whitelist() -> None:
    actual = {
        k: v.allowed_cross_calls for k, v in SUB_SERVICE_CONTRACTS.items()
    }
    assert actual == EXPECTED_CROSS_CALLS, (
        "跨域白名单与冻结期望不一致；新增跨域调用时，请同步："
        "(a) 对应 service ALLOWED_CROSS_CALLS； "
        "(b) 本测试 EXPECTED_CROSS_CALLS。"
    )
