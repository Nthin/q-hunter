"""窗口与周线派生（plan §4.2）。

R = 提交时北京时间自然日期；D = 该时刻适用的数据日：交易日 18:00 前取上一交易日，
18:00 起取当日（plan §5.3，2026-11-18 用户裁决）。
股票：日线 EMA 用 [R-300, D]；周线由覆盖 R-500 所在周首个交易日起的整段
日线聚合，仅保留周标签落在 [R-500, D] 的完整周（周结束依据交易日历，
不硬编码星期五）。ETF：日线 [R-700, D]，周线从同一数组聚合，保留截至 D
的本周部分周，首周边界复刻 weekly_from_daily。
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

STOCK_DAILY_LOOKBACK_DAYS = 300
STOCK_WEEKLY_LOOKBACK_DAYS = 500
ETF_DAILY_LOOKBACK_DAYS = 700

# 数据日切换点：收盘日线约在 17:20 后陆续可取，18:00 起才把当日作为目标日
DATA_DAY_CUTOFF = time(18, 0)


def last_closed_trading_day(
    now_beijing: datetime, trading_days: list[str]
) -> str | None:
    """D 由交易日历与 18:00 数据日切换点决定，不由“哪天碰巧有数据”倒推。"""
    today = now_beijing.date().isoformat()
    use_today = now_beijing.time() >= DATA_DAY_CUTOFF
    best = None
    for d in trading_days:
        if d < today or (d == today and use_today):
            if best is None or d > best:
                best = d
    return best


def iso_week_monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def stock_fetch_start(r_date: date, trading_days: list[str]) -> str | None:
    """抓取起点覆盖 R-500 所在周的首个交易日（含该周完整聚合所需历史）。"""
    monday = iso_week_monday(r_date - timedelta(days=STOCK_WEEKLY_LOOKBACK_DAYS))
    candidates = [d for d in trading_days if d >= monday.isoformat()]
    return min(candidates) if candidates else None


def aggregate_weekly(bars: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """ISO 年/周聚合：开=首开，高=max，低=min，收=末收，量额求和。

    与 ETF 脚本 weekly_from_daily 相同的首周边界行为：窗口内第一根行情
    所在周即使不完整也自成一週；周标签为该周最后一根行情日期。
    """
    weeks: list[dict[str, Any]] = []
    cur_key: tuple[int, int] | None = None
    cur: dict[str, Any] | None = None
    for b in bars:
        d = date.fromisoformat(b["trade_date"])
        iso = d.isocalendar()
        key = (iso[0], iso[1])
        if key != cur_key:
            if cur is not None:
                weeks.append(cur)
            cur_key = key
            cur = {
                "trade_date": b["trade_date"],
                "open": b["open"],
                "high": b["high"],
                "low": b["low"],
                "close": b["close"],
                "volume": b["volume"],
                "amount": b["amount"],
            }
        else:
            assert cur is not None
            cur["trade_date"] = b["trade_date"]
            cur["high"] = _max_optional(cur["high"], b.get("high"))
            cur["low"] = _min_optional(cur["low"], b.get("low"))
            cur["close"] = b.get("close")
            cur["volume"] = _sum_optional(cur["volume"], b.get("volume"))
            cur["amount"] = _sum_optional(cur["amount"], b.get("amount"))
    if cur is not None:
        weeks.append(cur)
    return weeks


def _max_optional(a: Any, b: Any) -> Any:
    if a is None or b is None:
        return None
    return max(a, b)


def _min_optional(a: Any, b: Any) -> Any:
    if a is None or b is None:
        return None
    return min(a, b)


def _sum_optional(a: Any, b: Any) -> Any:
    if a is None or b is None:
        return None
    return a + b


_WEEK_LAST_CACHE: dict[tuple, dict[tuple[int, int], str]] = {}
_WEEK_LAST_LAST: list = [
    None,
    None,
    None,
]  # [列表对象, 长度, 结果]：同一日历对象的快路径


def _week_last_days(trading_days: list[str]) -> dict[tuple[int, int], str]:
    """ISO 周 -> 该周日历上的最后交易日。按日历内容缓存，避免逐周重复遍历整份日历。"""
    if _WEEK_LAST_LAST[0] is trading_days and _WEEK_LAST_LAST[1] == len(trading_days):
        return _WEEK_LAST_LAST[2]
    key = tuple(trading_days)
    hit = _WEEK_LAST_CACHE.get(key)
    if hit is not None:
        _WEEK_LAST_LAST[:] = [trading_days, len(trading_days), hit]
        return hit
    out: dict[tuple[int, int], str] = {}
    for d in trading_days:
        iso = date.fromisoformat(d).isocalendar()
        k = (iso[0], iso[1])
        prev = out.get(k)
        if prev is None or d > prev:
            out[k] = d
    if len(_WEEK_LAST_CACHE) > 8:
        _WEEK_LAST_CACHE.clear()
    _WEEK_LAST_CACHE[key] = out
    _WEEK_LAST_LAST[:] = [trading_days, len(trading_days), out]
    return out


def week_complete(
    iso_key: tuple[int, int], d_date: str, trading_days: list[str]
) -> bool:
    """该 ISO 周在交易日历上的最后一个交易日 <= D 即为完整周。"""
    last_day = _week_last_days(trading_days).get(iso_key)
    if last_day is None:
        return False
    return last_day <= d_date


def derive_stock_windows(
    bars: list[dict[str, Any]],
    r_date: str,
    d_date: str,
    trading_days: list[str],
) -> dict[str, Any]:
    """bars 为整段抓取日线（已截断至 D）。返回日线/完整周线窗口。"""
    r = date.fromisoformat(r_date)
    daily_start = (r - timedelta(days=STOCK_DAILY_LOOKBACK_DAYS)).isoformat()
    weekly_start = (r - timedelta(days=STOCK_WEEKLY_LOOKBACK_DAYS)).isoformat()
    daily = [b for b in bars if daily_start <= b["trade_date"] <= d_date]
    weeks_all = aggregate_weekly([b for b in bars if b["trade_date"] <= d_date])
    weekly = []
    for w in weeks_all:
        label = w["trade_date"]
        if label < weekly_start or label > d_date:
            continue
        iso = date.fromisoformat(label).isocalendar()
        if not week_complete((iso[0], iso[1]), d_date, trading_days):
            continue
        weekly.append(w)
    return {
        "daily": daily,
        "weekly": weekly,
        "daily_start": daily_start,
        "weekly_start": weekly_start,
        "weekly_asof": weekly[-1]["trade_date"] if weekly else None,
        "weekly_partial": False,
    }


def derive_etf_windows(
    bars: list[dict[str, Any]],
    r_date: str,
    d_date: str,
    trading_days: list[str],
) -> dict[str, Any]:
    r = date.fromisoformat(r_date)
    daily_start = (r - timedelta(days=ETF_DAILY_LOOKBACK_DAYS)).isoformat()
    daily = [b for b in bars if daily_start <= b["trade_date"] <= d_date]
    weekly = aggregate_weekly(daily)
    partial = False
    if weekly:
        iso = date.fromisoformat(weekly[-1]["trade_date"]).isocalendar()
        partial = not week_complete((iso[0], iso[1]), d_date, trading_days)
    return {
        "daily": daily,
        "weekly": weekly,
        "daily_start": daily_start,
        "weekly_start": daily_start,
        "weekly_asof": weekly[-1]["trade_date"] if weekly else None,
        "weekly_partial": partial,
    }
