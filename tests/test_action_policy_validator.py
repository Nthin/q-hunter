"""单元测试：``app.services.strategy_group_service._validate_action_policy``。

覆盖 Phase B-13（差距报告 2.3 "单 hunt 触发陷阱"止血）在 service 层新增的
``min_triggered_hunts_for_open`` / ``min_triggered_hunts_for_add`` 校验分支。

aggregator 层的行为测试见 ``tests/test_signal_aggregator.py::test_G*``。
"""

from __future__ import annotations

import pytest

from app.services.strategy_group_service import _validate_action_policy


# ---------------------------------------------------------------------------
# 基线阈值关系（历史行为，确保新校验不破坏原有规则）
# ---------------------------------------------------------------------------


def test_accepts_empty_policy():
    _validate_action_policy(None, signal_threshold=0.5)
    _validate_action_policy({}, signal_threshold=0.5)


def test_accepts_full_policy_with_default_min_triggered():
    _validate_action_policy(
        {
            "open_threshold": 0.52,
            "add_threshold": 0.68,
            "reduce_threshold": 0.32,
            "exit_threshold": 0.18,
            "reduce_fraction": 0.5,
        },
        signal_threshold=0.52,
    )


# ---------------------------------------------------------------------------
# Phase B-13：min_triggered_hunts_for_open / min_triggered_hunts_for_add
# ---------------------------------------------------------------------------


def test_accepts_min_triggered_for_open_and_add():
    """正整数 >= 1 应通过。"""
    _validate_action_policy(
        {
            "open_threshold": 0.52,
            "min_triggered_hunts_for_open": 2,
            "min_triggered_hunts_for_add": 2,
        },
        signal_threshold=0.52,
    )


def test_rejects_non_integer_min_triggered_for_open():
    with pytest.raises(ValueError, match="min_triggered_hunts_for_open 必须为整数"):
        _validate_action_policy(
            {
                "open_threshold": 0.52,
                "min_triggered_hunts_for_open": "two",
            },
            signal_threshold=0.52,
        )


def test_rejects_non_integer_min_triggered_for_add():
    with pytest.raises(ValueError, match="min_triggered_hunts_for_add 必须为整数"):
        _validate_action_policy(
            {
                "open_threshold": 0.52,
                "min_triggered_hunts_for_add": None,
            },
            signal_threshold=0.52,
        )


def test_rejects_zero_min_triggered_for_open():
    with pytest.raises(ValueError, match=r"min_triggered_hunts_for_open 必须 >= 1"):
        _validate_action_policy(
            {
                "open_threshold": 0.52,
                "min_triggered_hunts_for_open": 0,
            },
            signal_threshold=0.52,
        )


def test_rejects_negative_min_triggered_for_add():
    with pytest.raises(ValueError, match=r"min_triggered_hunts_for_add 必须 >= 1"):
        _validate_action_policy(
            {
                "open_threshold": 0.52,
                "min_triggered_hunts_for_add": -1,
            },
            signal_threshold=0.52,
        )


def test_accepts_bool_one_as_integer():
    """bool True 是 int 子类，值为 1，应被接受（不刻意禁止）。"""
    _validate_action_policy(
        {
            "open_threshold": 0.52,
            "min_triggered_hunts_for_open": True,
        },
        signal_threshold=0.52,
    )
