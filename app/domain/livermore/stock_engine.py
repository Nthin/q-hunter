"""股票引擎 stock_script_v2_1：复刻《可扩充利弗莫尔版》纯计算语义。

基准函数与常量同 docs/livermore/plan_bot_a_long（可扩充利弗莫尔版）.py
（带名称版纯函数逐行一致，验收仍双向对照）。索引偏移、分母、舍入次序、
-5% 保底与均量 0 跳过分支原样保留；数据不足/异常归类 unavailable，
有效输入上的裁决与数学值不变（plan §4.3/§4.4）。
"""

from __future__ import annotations

from typing import Any

from app.domain.livermore.contracts import (
    STOCK_RULE_VERSION,
    ConditionStatus,
    Outcome,
    condition,
    unavailable_result,
    validate_bars,
)

WEEKLY_EMA_FAST = 12
WEEKLY_EMA_SLOW = 26
DAILY_EMA_FAST = 20
DAILY_EMA_SLOW = 60
ENTRY_BAND = 0.03
STOP_PCT = 0.05
FIRST_TP_PCT = 0.08
SECOND_TP_PCT = 0.15
MIN_PRICE = 2.0
MAX_PRICE = 50.0
MIN_TURNOVER = 50_000_000
ZIGZAG_THRESHOLD = 0.05
DOUBLE_TOLERANCE = 0.03
DOUBLE_LOOKBACK = 60
RECENT_LOW_LOOKBACK = 20
VOLUME_SHRINK_MULT = 0.80
VOLUME_SHORT_DAYS = 3
VOLUME_LONG_DAYS = 20
STOP_BUFFER = 0.01
MAX_STOP_PCT = 0.06
MIN_STOP_PCT = 0.02
TREND_ACCEL_WEEKLY = 4
TREND_ACCEL_DAILY = 5
TIME_STOP_DAYS = 10
MOVE_TP_TRAILING_PCT = 0.03

MIN_WEEKLY_BARS = WEEKLY_EMA_SLOW + 1  # 27
MIN_DAILY_BARS = DAILY_EMA_SLOW + 1    # 61


def calc_ema(closes: list[float], span: int) -> list[float]:
    ema, mult = [], 2.0 / (span + 1)
    for i, p in enumerate(closes):
        ema.append(p if i == 0 else (p - ema[-1]) * mult + ema[-1])
    return ema


def is_st_or_delisted(name: str) -> bool:
    if not name or name == "未知":
        return False
    return "ST" in name.upper() or "退" in name or "*" in name


def find_pivots(
    highs: list[float], lows: list[float], threshold: float = ZIGZAG_THRESHOLD
) -> list[tuple[str, float, int]]:
    pivots: list[tuple[str, float, int]] = []
    last_type, last_price, last_idx = None, 0.0, 0
    for i in range(len(highs)):
        h, l = highs[i], lows[i]
        if last_type is None:
            last_type, last_price, last_idx = "H", h, i
            continue
        if last_type == "H":
            if h > last_price:
                last_price, last_idx = h, i
            elif l < last_price * (1 - threshold):
                pivots.append(("H", last_price, last_idx))
                last_type, last_price, last_idx = "L", l, i
        else:
            if l < last_price:
                last_price, last_idx = l, i
            elif h > last_price * (1 + threshold):
                pivots.append(("L", last_price, last_idx))
                last_type, last_price, last_idx = "H", h, i
    if last_type is not None:
        pivots.append((last_type, last_price, last_idx))
    return pivots


def detect_double_bottom(bars: list[dict[str, Any]]) -> tuple[bool, float, str]:
    if len(bars) < 20:
        return False, 0.0, "数据不足"
    recent = bars[-DOUBLE_LOOKBACK:] if len(bars) > DOUBLE_LOOKBACK else bars
    highs = [b["high"] for b in recent]
    lows = [b["low"] for b in recent]
    closes = [b["close"] for b in recent]
    pivots = find_pivots(highs, lows)
    l_idx = [i for i, p in enumerate(pivots) if p[0] == "L"]
    if len(l_idx) < 2:
        return False, 0.0, "低点不足"
    i1, i2 = l_idx[-2], l_idx[-1]
    l1, l2 = pivots[i1][1], pivots[i2][1]
    denom = max(l1, l2)
    if denom <= 0:
        return False, 0.0, "低点价格异常（≤0）"
    if abs(l1 - l2) / denom > DOUBLE_TOLERANCE:
        return False, 0.0, "两个低点差异 {:.2f}% 过大".format(abs(l1 - l2) / denom * 100)
    between = [p[1] for p in pivots[i1 + 1:i2] if p[0] == "H"]
    if not between:
        return False, 0.0, "颈线缺失"
    neckline = max(between)
    cur = closes[-1]
    return True, neckline, "双底确认 低点{:.2f}/{:.2f} 颈线{:.2f} 现价{:.2f}".format(
        l1, l2, neckline, cur
    )


def check_volume_shrink(bars: list[dict[str, Any]]) -> tuple[bool, float, str]:
    if len(bars) < VOLUME_LONG_DAYS + VOLUME_SHORT_DAYS:
        return True, 1.0, "数据不足，跳过量能检查"
    recent = bars[-(VOLUME_LONG_DAYS + VOLUME_SHORT_DAYS):]
    volumes = [b["volume"] for b in recent]
    short_avg = sum(volumes[-VOLUME_SHORT_DAYS:]) / VOLUME_SHORT_DAYS
    long_avg = sum(volumes[:VOLUME_LONG_DAYS]) / VOLUME_LONG_DAYS
    if long_avg <= 0:
        return True, 1.0, "均量为0，跳过"
    ratio = short_avg / long_avg
    ok = ratio < VOLUME_SHRINK_MULT
    return ok, ratio, "近{}日均量/过去{}日均量（不含近{}日）={:.2f}x（阈值<{:.2f}）".format(
        VOLUME_SHORT_DAYS, VOLUME_LONG_DAYS, VOLUME_SHORT_DAYS, ratio, VOLUME_SHRINK_MULT
    )


def check_trend_acceleration(
    w_ema12: list[float], d_ema20: list[float]
) -> tuple[bool, str]:
    if len(w_ema12) < TREND_ACCEL_WEEKLY + 1:
        return False, "周线数据不足，无法判断加速"
    if len(d_ema20) < TREND_ACCEL_DAILY + 1:
        return False, "日线数据不足，无法判断加速"
    w_base = w_ema12[-TREND_ACCEL_WEEKLY]
    d_base = d_ema20[-TREND_ACCEL_DAILY]
    if w_base <= 0 or d_base <= 0:
        return False, "EMA基准价异常"
    w_slope = (w_ema12[-1] - w_base) / w_base
    d_slope = (d_ema20[-1] - d_base) / d_base
    if w_slope <= 0:
        return False, "周线EMA12近{}周未上升（{:.2f}%）".format(TREND_ACCEL_WEEKLY, w_slope * 100)
    if d_slope <= 0:
        return False, "日线EMA20近{}日未上升（{:.2f}%）".format(TREND_ACCEL_DAILY, d_slope * 100)
    return True, "周线加速{:.2f}% / 日线加速{:.2f}%".format(w_slope * 100, d_slope * 100)


def find_structural_stop(bars: list[dict[str, Any]]) -> tuple[float, str]:
    if len(bars) < RECENT_LOW_LOOKBACK + 1:
        return 0.0, "数据不足"
    recent = bars[-RECENT_LOW_LOOKBACK:]
    recent_low = float(min(b["low"] for b in recent))
    if recent_low <= 0:
        return 0.0, "近期低点异常"
    structural_stop = recent_low * (1 - STOP_BUFFER)
    return structural_stop, "近期{}日低点{:.2f} 下方{:.0f}%".format(
        RECENT_LOW_LOOKBACK, recent_low, STOP_BUFFER * 100
    )


def find_nearest_key_point(
    bars: list[dict[str, Any]], current: float
) -> tuple[float, float | None, str]:
    if len(bars) < RECENT_LOW_LOOKBACK + 1:
        return 0.0, None, "数据不足"
    recent_low = float(min(b["low"] for b in bars[-RECENT_LOW_LOOKBACK:]))
    if recent_low <= 0:
        return 0.0, None, "近期低点异常"
    candidates = [recent_low]
    db_ok, db_neck, _ = detect_double_bottom(bars)
    if db_ok and db_neck > 0:
        candidates.append(db_neck)
    nearest = min(candidates, key=lambda x: abs(x - current))
    distance_pct = abs(nearest - current) / current * 100
    return nearest, distance_pct, "最近关键点{:.2f}（距当前{:.2f}%）".format(nearest, distance_pct)


def analyze_stock(
    *,
    name: str,
    daily_bars: list[dict[str, Any]],
    weekly_bars: list[dict[str, Any]],
    expected_d: str | None = None,
    weekly_asof: str | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    """同一冻结输入给出与原 analyze_stock_long_term 一致的裁决/评分/参考价。

    daily_bars/weekly_bars 为已按 plan §4.2 派生的窗口（日线 [R-300,D]，
    完整周线 [R-500,D]）。expected_d 用于目标交易日校验。
    """
    rule_version = STOCK_RULE_VERSION
    err = validate_bars(daily_bars, require_amount=False)
    if err is None and weekly_bars:
        err = validate_bars(weekly_bars, require_amount=False)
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

    n_weekly, n_daily = len(weekly_bars), len(daily_bars)
    conditions: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {}

    # ---- 可计算指标（不因首关失败而丢弃，plan §3.4）----
    w_e12 = w_e26 = None
    if n_weekly >= MIN_WEEKLY_BARS:
        w_closes = [b["close"] for b in weekly_bars]
        w_e12 = calc_ema(w_closes, WEEKLY_EMA_FAST)
        w_e26 = calc_ema(w_closes, WEEKLY_EMA_SLOW)
        metrics["w_ema12"] = w_e12[-1]
        metrics["w_ema26"] = w_e26[-1]
        metrics["w_trend_strength_pct"] = (
            (w_e12[-1] - w_e26[-1]) / w_e26[-1] * 100 if w_e26[-1] > 0 else 0.0
        )

    d_e20 = d_e60 = None
    current = last_vol = turnover = deviation = None
    if n_daily >= MIN_DAILY_BARS:
        d_closes = [b["close"] for b in daily_bars]
        d_volumes = [b["volume"] for b in daily_bars]
        current = d_closes[-1]
        last_vol = d_volumes[-1]
        turnover = current * last_vol
        d_e20 = calc_ema(d_closes, DAILY_EMA_FAST)
        d_e60 = calc_ema(d_closes, DAILY_EMA_SLOW)
        metrics["d_ema20"] = d_e20[-1]
        metrics["d_ema60"] = d_e60[-1]
        metrics["d_trend_strength_pct"] = (
            (d_e20[-1] - d_e60[-1]) / d_e60[-1] * 100 if d_e60[-1] > 0 else 0.0
        )
        if d_e20[-1] > 0:
            deviation = (current - d_e20[-1]) / d_e20[-1]
            metrics["ema20_dev_pct"] = deviation * 100
        metrics["turnover_est_yuan"] = turnover
    metrics["close"] = daily_bars[-1]["close"] if daily_bars else None

    accel_ok = accel_msg = None
    w_slope = d_slope = None
    if w_e12 is not None and d_e20 is not None:
        accel_ok, accel_msg = check_trend_acceleration(w_e12, d_e20)
        if len(w_e12) >= TREND_ACCEL_WEEKLY + 1 and w_e12[-TREND_ACCEL_WEEKLY] > 0:
            w_slope = (w_e12[-1] - w_e12[-TREND_ACCEL_WEEKLY]) / w_e12[-TREND_ACCEL_WEEKLY]
            metrics["w_slope_pct"] = w_slope * 100
        if len(d_e20) >= TREND_ACCEL_DAILY + 1 and d_e20[-TREND_ACCEL_DAILY] > 0:
            d_slope = (d_e20[-1] - d_e20[-TREND_ACCEL_DAILY]) / d_e20[-TREND_ACCEL_DAILY]
            metrics["d_slope_pct"] = d_slope * 100

    vol_ok = vol_ratio = vol_msg = None
    vol_legacy = False
    if n_daily >= MIN_DAILY_BARS:
        vol_ok, vol_ratio, vol_msg = check_volume_shrink(daily_bars)
        vol_legacy = vol_msg in ("数据不足，跳过量能检查", "均量为0，跳过")
        metrics["vol_ratio"] = vol_ratio

    key_price = key_dist_pct = key_msg = None
    if n_daily >= MIN_DAILY_BARS and current is not None:
        key_price, key_dist_pct, key_msg = find_nearest_key_point(daily_bars, current)
        metrics["key_price"] = key_price
        metrics["key_dist_pct"] = key_dist_pct

    struct_stop, struct_msg = (0.0, "数据不足")
    if n_daily >= MIN_DAILY_BARS:
        struct_stop, struct_msg = find_structural_stop(daily_bars)

    entry = stop = stop_dist_pct = rr = first_tp = second_tp = None
    stop_source = None
    stop_legacy = False
    if current is not None and key_dist_pct is not None:
        entry = round(current * 0.99, 2)
        if struct_stop > 0:
            stop = round(struct_stop, 2)
            stop_source = struct_msg
        else:
            stop = round(entry * (1 - STOP_PCT), 2)
            stop_source = "数据不足·保底-{:.0f}%".format(STOP_PCT * 100)
            stop_legacy = True
        if 0 < stop < entry:
            stop_dist_pct = abs(stop - entry) / entry
            if stop_dist_pct > 0:
                rr = FIRST_TP_PCT / stop_dist_pct
        first_tp = round(entry * (1 + FIRST_TP_PCT), 2)
        second_tp = round(entry * (1 + SECOND_TP_PCT), 2)
        metrics["entry"] = entry
        metrics["stop"] = stop
        metrics["stop_pct"] = stop_dist_pct * 100 if stop_dist_pct is not None else None
        metrics["rr"] = rr
        metrics["first_tp"] = first_tp
        metrics["second_tp"] = second_tp

    score = None
    if (
        w_e12 is not None and d_e20 is not None and deviation is not None
        and vol_ratio is not None and key_dist_pct is not None
    ):
        w_trend_strength = (w_e12[-1] - w_e26[-1]) / w_e26[-1] if w_e26[-1] > 0 else 0
        d_trend_strength = (d_e20[-1] - d_e60[-1]) / d_e60[-1] if d_e60[-1] > 0 else 0
        ema20_proximity = 1 - abs(deviation) / ENTRY_BAND
        shrink_score = 1 - vol_ratio / VOLUME_SHRINK_MULT if vol_ratio < VOLUME_SHRINK_MULT else 0
        key_score = 1 - key_dist_pct / 5.0
        score = (
            w_trend_strength * 2.0
            + d_trend_strength * 1.5
            + ema20_proximity * 1.5
            + shrink_score * 1.0
            + key_score * 1.0
        )
        metrics["score"] = score

    # ---- 按原函数顺序裁决（首个失败原因与原脚本一致）----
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

    st = is_st_or_delisted(name)
    gate("name_filter", not st, "ST/退市股，跳过")
    gate("weekly_history", n_weekly >= MIN_WEEKLY_BARS,
         f"周线历史不足（实际{n_weekly}根，需≥{MIN_WEEKLY_BARS}根完整周）", data=True)
    gate("weekly_trend",
         (w_e12[-1] > w_e26[-1]) if w_e12 is not None else None,
         "周线非金叉")
    gate("daily_history", n_daily >= MIN_DAILY_BARS,
         f"日线历史不足（实际{n_daily}根，需≥{MIN_DAILY_BARS}根）", data=True)
    gate("price_range",
         (MIN_PRICE <= current <= MAX_PRICE) if current is not None else None,
         "价格不在 {:.0f}~{:.0f} 区间".format(MIN_PRICE, MAX_PRICE))
    gate("turnover",
         (turnover >= MIN_TURNOVER) if turnover is not None else None,
         "成交额不足 {:.1f} 亿".format(MIN_TURNOVER / 1e8))
    gate("daily_trend",
         (d_e20[-1] > d_e60[-1]) if d_e20 is not None else None,
         "日线非金叉")
    gate("ema20_deviation",
         (abs(deviation) <= ENTRY_BAND) if deviation is not None else None,
         "距EMA20 {:.2f}% 超出 ±{:.0f}%".format(deviation * 100, ENTRY_BAND * 100)
         if deviation is not None else "EMA20异常")
    gate("trend_acceleration", accel_ok,
         "趋势未加速 — " + (accel_msg or "数据不足"))
    gate("volume_shrink", vol_ok,
         "回踩未缩量 — " + (vol_msg or "数据不足"))
    gate("key_point_distance",
         (key_dist_pct <= 5.0) if key_dist_pct is not None else None,
         "距关键点 {:.2f}% > 5%".format(key_dist_pct) if key_dist_pct is not None
         else "关键点数据不足 — " + (key_msg or "数据不足"))
    gate("entry_valid",
         (0 < entry < current) if entry is not None and current is not None else None,
         "入场价异常")
    if struct_stop > 0 and entry is not None:
        struct_dist_pct = abs(struct_stop - entry) / entry
        gate("stop_range", struct_dist_pct <= MAX_STOP_PCT,
             "结构止损距离 {:.2f}% > {:.2f}%（近期低点太远）".format(
                 struct_dist_pct * 100, MAX_STOP_PCT * 100))
        gate("stop_range", struct_dist_pct >= MIN_STOP_PCT,
             "结构止损距离 {:.2f}% < {:.2f}%（太近易被扫）".format(
                 struct_dist_pct * 100, MIN_STOP_PCT * 100))
    gate("stop_valid",
         (0 < stop < entry) if stop is not None and entry is not None else None,
         "止损价异常（{:.2f} vs entry {:.2f}）".format(stop, entry)
         if stop is not None and entry is not None else "止损价异常")
    gate("stop_valid",
         (stop_dist_pct > 0) if stop_dist_pct is not None else None,
         "止损距离异常")
    gate("risk_reward", (rr >= 1.33) if rr is not None else None,
         "盈亏比 {:.2f} < 1.33".format(rr) if rr is not None else "盈亏比异常")

    # ---- 条件明细（与裁决同源）----
    conditions.append(condition(
        "name_filter", "名称风险过滤", ConditionStatus.FAIL if st else ConditionStatus.PASS,
        actual=name, reason="含 ST/退/* 不通过" if st else None))
    conditions.append(condition(
        "weekly_history", "周线历史长度",
        ConditionStatus.PASS if n_weekly >= MIN_WEEKLY_BARS else ConditionStatus.UNAVAILABLE,
        actual=n_weekly, operator=">=", threshold=MIN_WEEKLY_BARS, unit="根完整周"))
    conditions.append(condition(
        "weekly_trend", "周线趋势（EMA12>EMA26）",
        _cmp_status(w_e12[-1] > w_e26[-1] if w_e12 is not None else None),
        actual=w_e12[-1] if w_e12 is not None else None, operator=">",
        threshold=w_e26[-1] if w_e26 is not None else None, unit="元"))
    conditions.append(condition(
        "daily_history", "日线历史长度",
        ConditionStatus.PASS if n_daily >= MIN_DAILY_BARS else ConditionStatus.UNAVAILABLE,
        actual=n_daily, operator=">=", threshold=MIN_DAILY_BARS, unit="根"))
    conditions.append(condition(
        "price_range", "价格区间",
        _cmp_status(MIN_PRICE <= current <= MAX_PRICE if current is not None else None),
        actual=current, operator="between", threshold=[MIN_PRICE, MAX_PRICE], unit="元"))
    conditions.append(condition(
        "turnover", "估算成交额（收盘价×成交量）",
        _cmp_status(turnover >= MIN_TURNOVER if turnover is not None else None),
        actual=turnover, operator=">=", threshold=MIN_TURNOVER, unit="元",
        reason="脚本估算值，非交易所真实成交额"))
    conditions.append(condition(
        "daily_trend", "日线趋势（EMA20>EMA60）",
        _cmp_status(d_e20[-1] > d_e60[-1] if d_e20 is not None else None),
        actual=d_e20[-1] if d_e20 is not None else None, operator=">",
        threshold=d_e60[-1] if d_e60 is not None else None, unit="元"))
    conditions.append(condition(
        "ema20_deviation", "回踩 EMA20 偏离",
        _cmp_status(abs(deviation) <= ENTRY_BAND if deviation is not None else None),
        actual=deviation, operator="abs<=", threshold=ENTRY_BAND, unit="比例"))
    conditions.append(condition(
        "trend_acceleration", "趋势加速（周[-4]/日[-5]）",
        _cmp_status(accel_ok), actual=accel_msg,
        reason="周线跨3个间隔、日线跨4个间隔，原脚本索引"))
    conditions.append(condition(
        "volume_shrink", "回踩缩量（近3日/前20日）",
        ConditionStatus.LEGACY_SKIP if vol_legacy else _cmp_status(vol_ok),
        actual=vol_ratio, operator="<", threshold=VOLUME_SHRINK_MULT, unit="倍",
        reason="原脚本跳过量能检查" if vol_legacy else None))
    conditions.append(condition(
        "key_point_distance", "关键点距离",
        _cmp_status(key_dist_pct <= 5.0 if key_dist_pct is not None else None),
        actual=key_dist_pct, operator="<=", threshold=5.0, unit="%",
        reason=key_msg))
    conditions.append(condition(
        "stop_range", "结构止损范围（未舍入止损对已舍入入场）",
        ConditionStatus.LEGACY_SKIP if stop_legacy else _cmp_status(
            (MIN_STOP_PCT <= abs(struct_stop - entry) / entry <= MAX_STOP_PCT)
            if struct_stop > 0 and entry is not None else None),
        actual=abs(struct_stop - entry) / entry if struct_stop > 0 and entry is not None else None,
        operator="between", threshold=[MIN_STOP_PCT, MAX_STOP_PCT], unit="比例",
        reason=stop_source))
    conditions.append(condition(
        "risk_reward", "盈亏比（舍入后止损重算）",
        _cmp_status(rr >= 1.33 if rr is not None else None),
        actual=rr, operator=">=", threshold=1.33, unit="倍"))

    reference_plan = None
    if entry is not None and stop is not None and first_tp is not None:
        reference_plan = {
            "entry": entry,
            "stop": stop,
            "first_tp": first_tp,
            "second_tp": second_tp,
            "stop_pct": stop_dist_pct * 100 if stop_dist_pct is not None else None,
            "stop_source": stop_source,
            "rr": rr,
            "first_tp_pct": FIRST_TP_PCT * 100,
            "second_tp_pct": SECOND_TP_PCT * 100,
            "distance_pct": abs(entry - current) / current * 100 if current else None,
            "lot_cost": entry * 100,
            "move_tp_trailing_pct": MOVE_TP_TRAILING_PCT * 100,
            "time_stop_days": TIME_STOP_DAYS,
            "price_decimals": 2,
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
        "weekly_asof": weekly_asof or (weekly_bars[-1]["trade_date"] if weekly_bars else None),
        "weekly_partial": False,
        "unavailable_reason": unavailable_reason,
        "rule_version": rule_version,
        "source": source,
    }


def _cmp_status(ok: bool | None) -> str:
    if ok is None:
        return ConditionStatus.UNAVAILABLE
    return ConditionStatus.PASS if ok else ConditionStatus.FAIL