"""统一结果/条件契约。摘要、详情、导出均由同一计算对象生成（plan §6.4）。

bar 契约（plan §5.2）：trade_date 为 Asia/Shanghai 交易日 ISO 字符串；
价格单位元；volume 股/份（可为真实 0，未知 None）；amount 元（未知 None）。
"""

from __future__ import annotations

from typing import Any

STOCK_RULE_VERSION = "stock_script_v2_1"
ETF_RULE_VERSION = "etf_script_v2_0"

# 字段契约版本：归一化 bar 结构与单位语义变更时递增，参与缓存身份。
FIELD_CONTRACT_VERSION = 1


class Outcome:
    MATCHED = "matched"
    UNMATCHED = "unmatched"
    UNAVAILABLE = "unavailable"


class ConditionStatus:
    PASS = "pass"
    FAIL = "fail"
    UNAVAILABLE = "unavailable"
    NOT_APPLICABLE = "not_applicable"
    LEGACY_SKIP = "legacy_skip"


def condition(
    rule_id: str,
    label: str,
    status: str,
    *,
    actual: Any = None,
    operator: str | None = None,
    threshold: Any = None,
    unit: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    return {
        "rule_id": rule_id,
        "label": label,
        "status": status,
        "actual": actual,
        "operator": operator,
        "threshold": threshold,
        "unit": unit,
        "reason": reason,
    }


def unavailable_result(
    reason: str,
    *,
    rule_id: str | None = None,
    conditions: list[dict[str, Any]] | None = None,
    metrics: dict[str, Any] | None = None,
    data_asof: str | None = None,
) -> dict[str, Any]:
    return {
        "outcome": Outcome.UNAVAILABLE,
        "primary_reason": reason,
        "primary_rule_id": rule_id,
        "conditions": conditions or [],
        "metrics": metrics or {},
        "reference_plan": None,
        "score": None,
        "data_asof": data_asof,
        "weekly_asof": None,
        "weekly_partial": False,
        "unavailable_reason": reason,
    }


def validate_bars(
    bars: list[dict[str, Any]],
    *,
    require_amount: bool,
) -> str | None:
    """输入质量门：返回 None 表示通过，否则返回不可用原因。

    有效行情上的算法裁决不受本门影响；NaN/Inf/乱序/重复/缺字段一律
    unavailable，不允许填 0 或静默丢弃（plan §4.4）。
    """
    if not bars:
        return "无行情数据"
    prev_date: str | None = None
    for i, b in enumerate(bars):
        d = b.get("trade_date")
        if not isinstance(d, str) or len(d) != 10:
            return f"第{i + 1}根行情日期缺失"
        if prev_date is not None:
            if d == prev_date:
                return f"行情日期重复：{d}"
            if d < prev_date:
                return f"行情日期乱序：{d} 在 {prev_date} 之后"
        prev_date = d
        for field in ("open", "high", "low", "close"):
            v = b.get(field)
            if not _finite_pos(v):
                return f"{d} {field} 缺失或非有限正数"
        o, h, l, c = b["open"], b["high"], b["low"], b["close"]
        if h < l or h < o or h < c or l > o or l > c:
            return f"{d} OHLC 关系异常"
        v = b.get("volume")
        if v is None or not _finite_nonneg(v):
            return f"{d} 成交量缺失或非法"
        a = b.get("amount")
        if require_amount:
            if a is None or not _finite_nonneg(a):
                return f"{d} 成交额缺失或非法"
        elif a is not None and not _finite_nonneg(a):
            return f"{d} 成交额非法"
    return None


def _finite_pos(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and v not in (float("inf"), float("-inf")) and v > 0


def _finite_nonneg(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and v not in (float("inf"), float("-inf")) and v >= 0