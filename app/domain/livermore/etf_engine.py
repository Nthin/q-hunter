"""ETF/兼容 LOF 引擎 etf_script_v2_0：复刻《plan_bot_etf_long_v2(带名称)》。

与股票版刻意保留的差异（D1，不“修正”）：close 版 zigzag、双底差除较小值、
关键点取两低点较高值、P/key-1 不取绝对值、止损越界钳制到 2%/6% 而非拒绝、
盈亏比用钳制后比率、slope_ratio 周[-5]/4 日[-6]/5、评分截断加权 round3、
周线含本周部分周。
"""

from __future__ import annotations

from typing import Any

from app.domain.livermore.contracts import (
    ETF_RULE_VERSION,
    ConditionStatus,
    Outcome,
    condition,
    unavailable_result,
    validate_bars,
)
from app.domain.livermore.windows import aggregate_weekly

WEEKLY_EMA_FAST = 12
WEEKLY_EMA_SLOW = 26
DAILY_EMA_FAST = 20
DAILY_EMA_SLOW = 60
ENTRY_BAND = 0.03
MIN_PRICE = 0.20
MAX_PRICE = 160.0
MIN_TURNOVER = 30_000_000
MIN_DAILY_VOL = 0.004
FIRST_TP_PCT = 0.08
SECOND_TP_PCT = 0.15
MOVE_TP_TRAILING_PCT = 0.03
TIME_STOP_DAYS = 10
STOP_BUFFER = 0.01
MAX_STOP_PCT = 0.06
MIN_STOP_PCT = 0.02
MIN_RR = 1.33
ZIGZAG_THRESHOLD = 0.05
DOUBLE_LOOKBACK = 60
RECENT_LOW_LOOKBACK = 20
VOLUME_SHRINK_MULT = 0.80
VOLUME_SHORT_DAYS = 3
VOLUME_LONG_DAYS = 20
KEY_POINT_MAX_DIST = 0.05

MIN_DAILY_BARS = 130
MIN_WEEKLY_BARS = WEEKLY_EMA_SLOW + 6  # 32


def ema(values: list[float], period: int) -> list[float]:
    if not values or period <= 0:
        return []
    k = 2.0 / (period + 1.0)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def zigzag_pivots(
    closes: list[float], threshold: float = ZIGZAG_THRESHOLD
) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    if len(closes) < 3:
        return [], []
    highs: list[tuple[int, float]] = []
    lows: list[tuple[int, float]] = []
    piv_hi, piv_lo = closes[0], closes[0]
    i_hi, i_lo = 0, 0
    trend = 0
    for i, p in enumerate(closes):
        if p > piv_hi:
            piv_hi, i_hi = p, i
        if p < piv_lo:
            piv_lo, i_lo = p, i
        if trend >= 0 and piv_hi > 0 and (piv_hi - p) / piv_hi >= threshold:
            lows.append((i_lo, piv_lo))
            trend = -1
            piv_lo, i_lo = p, i
        elif trend <= 0 and piv_lo > 0 and (p - piv_lo) / piv_lo >= threshold:
            highs.append((i_hi, piv_hi))
            trend = 1
            piv_hi, i_hi = p, i
    return highs, lows


def slope_ratio(series: list[float], span: int) -> float:
    if len(series) < span + 1 or series[-span - 1] == 0:
        return 0.0
    return (series[-1] / series[-span - 1] - 1.0) * 100.0 / span


def analyze_etf(
    *,
    name: str,
    daily_bars: list[dict[str, Any]],
    expected_d: str | None = None,
    weekly_asof: str | None = None,
    weekly_partial: bool = False,
    source: str | None = None,
) -> dict[str, Any]:
    rule_version = ETF_RULE_VERSION
    err = validate_bars(daily_bars, require_amount=True)
    if err is not None:
        return unavailable_result(f"行情数据异常：{err}", rule_id="input_quality")
    if expected_d is not None:
        if not daily_bars or daily_bars[-1]["trade_date"] != expected_d:
            last = daily_bars[-1]["trade_date"] if daily_bars else "无"
            return unavailable_result(
                f"缺少目标交易日 {expected_d} 行情（最新 {last}），暂无法判断",
                rule_id="target_date",
                data_asof=daily_bars[-1]["trade_date"] if daily_bars else None,
            )

    closes = [b["close"] for b in daily_bars]
    lows = [b["low"] for b in daily_bars]
    vols = [b["volume"] for b in daily_bars]
    amounts = [b["amount"] for b in daily_bars]
    n = len(daily_bars)
    weeks = aggregate_weekly(daily_bars)
    n_weeks = len(weeks)

    conditions: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {"close": closes[-1] if closes else None}
    cur = closes[-1] if closes else None
    turnover = amounts[-1] if amounts else None

    daily_vol = None
    if n >= 21:
        rets = [closes[i] / closes[i - 1] - 1.0 for i in range(n - 20, n)]
        mean_r = sum(rets) / len(rets)
        var_r = sum((x - mean_r) ** 2 for x in rets) / float(len(rets))
        daily_vol = var_r ** 0.5
        metrics["daily_vol_pct"] = daily_vol * 100

    w_fast = w_slow = w_strength = w_accel = None
    if n_weeks >= MIN_WEEKLY_BARS:
        wc = [w["close"] for w in weeks]
        w_fast, w_slow = ema(wc, WEEKLY_EMA_FAST), ema(wc, WEEKLY_EMA_SLOW)
        w_strength = (w_fast[-1] / w_slow[-1] - 1.0) * 100.0
        w_accel = slope_ratio(w_fast, 4)
        metrics["w_ema12"] = w_fast[-1]
        metrics["w_ema26"] = w_slow[-1]
        metrics["w_trend_strength_pct"] = w_strength
        metrics["w_slope_pct_per_period"] = w_accel

    d_fast = d_slow = d_strength = d_accel = dev = None
    if n >= MIN_DAILY_BARS:
        d_fast, d_slow = ema(closes, DAILY_EMA_FAST), ema(closes, DAILY_EMA_SLOW)
        d_strength = (d_fast[-1] / d_slow[-1] - 1.0) * 100.0
        d_accel = slope_ratio(d_fast, 5)
        dev = cur / d_fast[-1] - 1.0
        metrics["d_ema20"] = d_fast[-1]
        metrics["d_ema60"] = d_slow[-1]
        metrics["d_trend_strength_pct"] = d_strength
        metrics["d_slope_pct_per_period"] = d_accel
        metrics["ema20_dev_pct"] = dev * 100.0
    if turnover is not None:
        metrics["turnover_yuan"] = turnover

    vr = None
    vol_data_ok = n >= VOLUME_LONG_DAYS + VOLUME_SHORT_DAYS + 1
    v_long_positive = None
    if vol_data_ok:
        v_short = sum(vols[-VOLUME_SHORT_DAYS:]) / float(VOLUME_SHORT_DAYS)
        v_long = sum(vols[-(VOLUME_LONG_DAYS + VOLUME_SHORT_DAYS):-VOLUME_SHORT_DAYS]) / float(VOLUME_LONG_DAYS)
        v_long_positive = v_long > 0
        if v_long_positive:
            vr = v_short / v_long
            metrics["vol_ratio"] = vr

    key_price = key_dist = key_msg = None
    if n >= RECENT_LOW_LOOKBACK and cur is not None:
        rl_idx = n - RECENT_LOW_LOOKBACK + lows[-RECENT_LOW_LOOKBACK:].index(min(lows[-RECENT_LOW_LOOKBACK:]))
        recent_low = lows[rl_idx]
        key_price, key_msg = recent_low, "近期低点 %.3f（%s）" % (recent_low, daily_bars[rl_idx]["trade_date"])
        _, pl = zigzag_pivots(closes, ZIGZAG_THRESHOLD)
        win = pl[-3:]
        if len(win) >= 2:
            a, b = win[-2], win[-1]
            if b[0] - a[0] <= DOUBLE_LOOKBACK and min(a[1], b[1]) > 0 and \
                    abs(a[1] - b[1]) / min(a[1], b[1]) <= 0.03:
                key_price = max(a[1], b[1])
                key_msg = "双底颈线 %.3f（两点 %.3f / %.3f）" % (key_price, a[1], b[1])
        if key_price > 0:
            key_dist = cur / key_price - 1.0
            metrics["key_price"] = key_price
            metrics["key_dist_pct"] = key_dist * 100.0

    entry = stop = stop_pct = rr = first_tp = second_tp = None
    stop_source = None
    stop_clamped = None
    if cur is not None and key_price is not None and key_price > 0:
        entry = round(cur * 0.99, 3)
        stop = round(key_price * (1 - STOP_BUFFER), 3)
        stop_pct = entry / stop - 1.0
        if stop_pct > MAX_STOP_PCT:
            stop_pct, stop = MAX_STOP_PCT, round(entry / (1 + MAX_STOP_PCT), 3)
            stop_source = "超上限，压到 %.0f%%" % (MAX_STOP_PCT * 100)
            stop_clamped = "max"
        elif stop_pct < MIN_STOP_PCT:
            stop_pct, stop = MIN_STOP_PCT, round(entry / (1 + MIN_STOP_PCT), 3)
            stop_source = "过近，放宽到 %.0f%%" % (MIN_STOP_PCT * 100)
            stop_clamped = "min"
        else:
            stop_source = "结构止损（关键点下方1%）"
            stop_clamped = "none"
        first_tp = round(entry * (1 + FIRST_TP_PCT), 3)
        second_tp = round(entry * (1 + SECOND_TP_PCT), 3)
        rr = FIRST_TP_PCT / stop_pct if stop_pct > 0 else 0.0
        metrics["entry"] = entry
        metrics["stop"] = stop
        metrics["stop_pct"] = stop_pct * 100
        metrics["rr"] = rr
        metrics["first_tp"] = first_tp
        metrics["second_tp"] = second_tp

    score = None
    if w_strength is not None and d_strength is not None and vr is not None and key_dist is not None:
        score = round(
            0.35 * min(max(w_strength, 0), 10) / 10.0
            + 0.25 * min(max(d_strength, 0), 15) / 15.0
            + 0.20 * (1 - min(vr, VOLUME_SHRINK_MULT) / VOLUME_SHRINK_MULT)
            + 0.20 * (1 - min(max(key_dist, 0), KEY_POINT_MAX_DIST) / KEY_POINT_MAX_DIST),
            3,
        )
        metrics["score"] = score

    # ---- 原 analyze 顺序裁决 ----
    outcome = Outcome.MATCHED
    primary_reason: str | None = None
    primary_rule_id: str | None = None
    unavailable_reason: str | None = None

    def gate(rule_id: str, ok: bool | None, reason: str, *, data: bool = False) -> None:
        nonlocal outcome, primary_reason, primary_rule_id, unavailable_reason
        if outcome != Outcome.MATCHED or ok is None or ok:
            return
        if data:
            outcome = Outcome.UNAVAILABLE
            unavailable_reason = reason
        else:
            outcome = Outcome.UNMATCHED
        primary_reason = reason
        primary_rule_id = rule_id

    gate("daily_history", n >= MIN_DAILY_BARS,
         f"日线历史不足（实际{n}根，需≥{MIN_DAILY_BARS}根）", data=True)
    gate("price_range",
         (cur >= MIN_PRICE) if cur is not None else None,
         "现价 %.3f 低于下限 %.2f 元" % (cur, MIN_PRICE) if cur is not None else "现价缺失")
    gate("price_range",
         (cur <= MAX_PRICE) if cur is not None else None,
         "现价 %.3f 高于上限 %.2f 元" % (cur, MAX_PRICE) if cur is not None else "现价缺失")
    gate("turnover",
         (turnover >= MIN_TURNOVER) if turnover is not None else None,
         "成交额 %.2f 亿 < 门槛 %.2f 亿" % (turnover / 1e8, MIN_TURNOVER / 1e8)
         if turnover is not None else "缺少目标日成交额")
    gate("volatility",
         (daily_vol >= MIN_DAILY_VOL) if daily_vol is not None else None,
         "波动过低（20日日波动率 %.2f%% < %.2f%%，债券/货币类无趋势可跟）" % (
             daily_vol * 100, MIN_DAILY_VOL * 100) if daily_vol is not None else "波动率无法计算")
    gate("weekly_history", n_weeks >= MIN_WEEKLY_BARS,
         f"周线历史不足（实际{n_weeks}根，需≥{MIN_WEEKLY_BARS}根）", data=True)
    gate("weekly_trend",
         (w_fast[-1] > w_slow[-1]) if w_fast is not None else None,
         "周线未金叉（EMA12 %.3f ≤ EMA26 %.3f）" % (w_fast[-1], w_slow[-1])
         if w_fast is not None else "周线未金叉")
    gate("weekly_acceleration",
         (w_accel > 0) if w_accel is not None else None,
         "周线趋势未加速（EMA12 近4周斜率 %+.2f%%）" % w_accel if w_accel is not None else "周线斜率无法计算")
    gate("daily_trend",
         (d_fast[-1] > d_slow[-1]) if d_fast is not None else None,
         "日线未金叉（EMA20 %.3f ≤ EMA60 %.3f）" % (d_fast[-1], d_slow[-1])
         if d_fast is not None else "日线未金叉")
    gate("daily_acceleration",
         (d_accel > 0) if d_accel is not None else None,
         "日线趋势未加速（EMA20 近5日斜率 %+.2f%%）" % d_accel if d_accel is not None else "日线斜率无法计算")
    gate("ema20_deviation",
         (abs(dev) <= ENTRY_BAND) if dev is not None else None,
         "现价偏离EMA20 %+0.2f%% 超 ±%.0f%%（不是回踩位）" % (dev * 100, ENTRY_BAND * 100)
         if dev is not None else "偏离无法计算")
    gate("volume_shrink", vol_data_ok, "量能数据不足", data=True)
    gate("volume_shrink", v_long_positive, "均量为 0，数据异常", data=True)
    gate("volume_shrink",
         (vr < VOLUME_SHRINK_MULT) if vr is not None else None,
         "回踩未缩量（近3日均量 / 前20日均量 = %.2f ≥ %.2f）" % (vr, VOLUME_SHRINK_MULT)
         if vr is not None else "缩量比无法计算")
    gate("key_point_distance",
         (key_dist <= KEY_POINT_MAX_DIST) if key_dist is not None else None,
         "距关键点 %+.2f%% > %.0f%%（追高，不在关键点）" % (key_dist * 100, KEY_POINT_MAX_DIST * 100)
         if key_dist is not None else "关键点无法计算")
    gate("risk_reward",
         (rr >= MIN_RR) if rr is not None else None,
         "盈亏比 %.2f : 1 < %.2f（止损太宽）" % (rr, MIN_RR) if rr is not None else "盈亏比无法计算")

    # ---- 条件明细 ----
    conditions.append(condition(
        "daily_history", "日线历史长度",
        ConditionStatus.PASS if n >= MIN_DAILY_BARS else ConditionStatus.UNAVAILABLE,
        actual=n, operator=">=", threshold=MIN_DAILY_BARS, unit="根"))
    conditions.append(condition(
        "price_range", "价格区间",
        _cmp_status(MIN_PRICE <= cur <= MAX_PRICE if cur is not None else None),
        actual=cur, operator="between", threshold=[MIN_PRICE, MAX_PRICE], unit="元"))
    conditions.append(condition(
        "turnover", "目标日真实成交额",
        _cmp_status(turnover >= MIN_TURNOVER if turnover is not None else None),
        actual=turnover, operator=">=", threshold=MIN_TURNOVER, unit="元"))
    conditions.append(condition(
        "volatility", "20日日收益波动率（总体标准差）",
        _cmp_status(daily_vol >= MIN_DAILY_VOL if daily_vol is not None else None),
        actual=daily_vol, operator=">=", threshold=MIN_DAILY_VOL, unit="比例"))
    conditions.append(condition(
        "weekly_history", "周线历史长度（含本周部分周）",
        ConditionStatus.PASS if n_weeks >= MIN_WEEKLY_BARS else ConditionStatus.UNAVAILABLE,
        actual=n_weeks, operator=">=", threshold=MIN_WEEKLY_BARS, unit="根"))
    conditions.append(condition(
        "weekly_trend", "周线趋势（EMA12>EMA26）",
        _cmp_status(w_fast[-1] > w_slow[-1] if w_fast is not None else None),
        actual=w_fast[-1] if w_fast is not None else None, operator=">",
        threshold=w_slow[-1] if w_slow is not None else None, unit="元"))
    conditions.append(condition(
        "weekly_acceleration", "周线加速（slope_ratio 周[-5]/4）",
        _cmp_status(w_accel > 0 if w_accel is not None else None),
        actual=w_accel, operator=">", threshold=0, unit="%/期"))
    conditions.append(condition(
        "daily_trend", "日线趋势（EMA20>EMA60）",
        _cmp_status(d_fast[-1] > d_slow[-1] if d_fast is not None else None),
        actual=d_fast[-1] if d_fast is not None else None, operator=">",
        threshold=d_slow[-1] if d_slow is not None else None, unit="元"))
    conditions.append(condition(
        "daily_acceleration", "日线加速（slope_ratio 日[-6]/5）",
        _cmp_status(d_accel > 0 if d_accel is not None else None),
        actual=d_accel, operator=">", threshold=0, unit="%/期"))
    conditions.append(condition(
        "ema20_deviation", "回踩 EMA20 偏离",
        _cmp_status(abs(dev) <= ENTRY_BAND if dev is not None else None),
        actual=dev, operator="abs<=", threshold=ENTRY_BAND, unit="比例"))
    conditions.append(condition(
        "volume_shrink", "回踩缩量（近3日/前20日）",
        _cmp_status(vr < VOLUME_SHRINK_MULT if vr is not None else None),
        actual=vr, operator="<", threshold=VOLUME_SHRINK_MULT, unit="倍",
        reason="均量为 0，数据异常" if v_long_positive is False else None))
    conditions.append(condition(
        "key_point_distance", "脚本关键点距离（P/key-1，不取绝对值）",
        _cmp_status(key_dist <= KEY_POINT_MAX_DIST if key_dist is not None else None),
        actual=key_dist, operator="<=", threshold=KEY_POINT_MAX_DIST, unit="比例",
        reason=key_msg))
    conditions.append(condition(
        "stop_adjust", "脚本止损比率（越界钳制2%/6%，不淘汰）",
        ConditionStatus.PASS if stop_pct is not None else ConditionStatus.UNAVAILABLE,
        actual=stop_pct, operator="clamp", threshold=[MIN_STOP_PCT, MAX_STOP_PCT],
        unit="比例", reason=stop_source))
    conditions.append(condition(
        "risk_reward", "盈亏比（钳制后比率）",
        _cmp_status(rr >= MIN_RR if rr is not None else None),
        actual=rr, operator=">=", threshold=MIN_RR, unit="倍"))

    reference_plan = None
    if entry is not None and stop is not None:
        reference_plan = {
            "entry": entry,
            "stop": stop,
            "first_tp": first_tp,
            "second_tp": second_tp,
            "stop_pct": stop_pct * 100 if stop_pct is not None else None,
            "stop_source": stop_source,
            "stop_clamped": stop_clamped,
            "rr": rr,
            "first_tp_pct": FIRST_TP_PCT * 100,
            "second_tp_pct": SECOND_TP_PCT * 100,
            "distance_pct": (cur / entry - 1.0) * 100 if cur and entry else None,
            "lot_cost": entry * 100,
            "move_tp_trailing_pct": MOVE_TP_TRAILING_PCT * 100,
            "time_stop_days": TIME_STOP_DAYS,
            "price_decimals": 3,
        }

    return {
        "outcome": outcome,
        "primary_reason": primary_reason,
        "primary_rule_id": primary_rule_id,
        "conditions": conditions,
        "metrics": metrics,
        "reference_plan": reference_plan,
        "score": score if outcome == Outcome.MATCHED else None,
        "data_asof": daily_bars[-1]["trade_date"] if daily_bars else None,
        "weekly_asof": weekly_asof or (weeks[-1]["trade_date"] if weeks else None),
        "weekly_partial": weekly_partial,
        "unavailable_reason": unavailable_reason,
        "rule_version": rule_version,
        "source": source,
    }


def _cmp_status(ok: bool | None) -> str:
    if ok is None:
        return ConditionStatus.UNAVAILABLE
    return ConditionStatus.PASS if ok else ConditionStatus.FAIL