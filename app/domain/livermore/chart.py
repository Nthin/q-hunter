"""结果走势与未通过规则数（plan §3.4 结果页增强 6、2）。

走势序列由引擎在“同一份已校验日线窗口”上计算 EMA20/EMA60，前端只绘制不重算。
股票与 ETF 各自使用对应引擎的 EMA 实现，不合并成第三套算法。
"""

from __future__ import annotations

import gzip
import json
from typing import Any

from app.domain.livermore import etf_engine, stock_engine
from app.domain.livermore.contracts import Outcome

CHART_BARS = 120
CHART_MAX_FAIL = 2


def fail_count(outcome: str, conditions: list[dict[str, Any]] | None) -> int | None:
    """条件明细中状态为 fail 的不同规则数；暂无法判断返回 None（不赋 0）。"""
    if outcome == Outcome.UNAVAILABLE:
        return None
    return len(
        {
            c.get("rule_id")
            for c in (conditions or [])
            if c.get("status") == "fail" and c.get("rule_id")
        }
    )


def wants_chart(outcome: str, fc: int | None) -> bool:
    """只保存命中与“仅差 1–2 项”证券的走势，控制存储体积。"""
    if outcome == Outcome.MATCHED:
        return True
    return outcome == Outcome.UNMATCHED and fc is not None and fc <= CHART_MAX_FAIL


def _r(v: float | None, n: int = 4) -> float | None:
    return None if v is None else round(float(v), n)


def build_chart(kind: str, daily_bars: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not daily_bars:
        return None
    closes = [b["close"] for b in daily_bars]
    if kind == "stock":
        e20 = stock_engine.calc_ema(closes, stock_engine.DAILY_EMA_FAST)
        e60 = stock_engine.calc_ema(closes, stock_engine.DAILY_EMA_SLOW)
    else:
        e20 = etf_engine.ema(closes, etf_engine.DAILY_EMA_FAST)
        e60 = etf_engine.ema(closes, etf_engine.DAILY_EMA_SLOW)
    tail = daily_bars[-CHART_BARS:]
    n = len(tail)
    return {
        "d": [b["trade_date"] for b in tail],
        "o": [_r(b["open"]) for b in tail],
        "h": [_r(b["high"]) for b in tail],
        "l": [_r(b["low"]) for b in tail],
        "c": [_r(b["close"]) for b in tail],
        "v": [b.get("volume") for b in tail],
        "e20": [_r(x) for x in e20[-n:]],
        "e60": [_r(x) for x in e60[-n:]],
    }


def encode_chart(chart: dict[str, Any] | None) -> bytes | None:
    if not chart:
        return None
    return gzip.compress(
        json.dumps(chart, separators=(",", ":")).encode("utf-8"), compresslevel=6
    )


def decode_chart(body: bytes | None) -> dict[str, Any] | None:
    if not body:
        return None
    try:
        return json.loads(gzip.decompress(body).decode("utf-8"))
    except Exception:
        return None
