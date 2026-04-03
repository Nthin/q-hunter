"""价量因子：gap / vwap / dev_vwap / tail_volume_ratio。"""
from __future__ import annotations

from app.domain.factors.base import FactorContext, FactorResult, missing, ok_result


def compute_gap(ctx: FactorContext) -> FactorResult:
    """
    跳空幅度：当日开盘价相对前日收盘价的涨跌幅。
    依赖：daily_bars（至少 2 根日线：昨日 + 今日开盘）
    """
    if ctx.daily_bars is None:
        return missing("gap", "daily_bars 为 None")
    try:
        df = ctx.daily_bars
        if len(df) < 2:
            return missing("gap", "日线数据不足 2 根")
        prev_close = df.iloc[-2]["close"]
        today_open = df.iloc[-1]["open"]
        if prev_close == 0:
            return missing("gap", "前日收盘价为 0")
        value = (today_open - prev_close) / prev_close
        return ok_result("gap", value, {"prev_close": prev_close, "today_open": today_open})
    except Exception as e:
        return FactorResult(name="gap",
                            status=__import__("app.domain.factors.base", fromlist=["FactorStatus"]).FactorStatus.ERROR,
                            reason=str(e))


def compute_vwap(ctx: FactorContext) -> FactorResult:
    """
    当日成交量加权平均价 (VWAP)。
    优先用 amount/volume，次选 close*volume 近似。
    依赖：minute_bars（含 volume + amount 或 close 字段）
    """
    if ctx.minute_bars is None:
        return missing("vwap", "minute_bars 为 None")
    try:
        df = ctx.minute_bars
        if len(df) == 0:
            return missing("vwap", "minute_bars 为空")
        total_volume = float(df["volume"].sum()) if "volume" in df.columns else 0.0
        if total_volume == 0:
            return missing("vwap", "分钟线总成交量为 0")
        if "amount" in df.columns:
            total_amount = float(df["amount"].sum())
        elif "close" in df.columns:
            total_amount = float((df["close"] * df["volume"]).sum())
        else:
            return missing("vwap", "minute_bars 缺少 amount/close 字段")
        value = total_amount / total_volume
        return ok_result("vwap", value, {"total_volume": total_volume, "total_amount": total_amount})
    except Exception as e:
        from app.domain.factors.base import FactorStatus
        return FactorResult(name="vwap", status=FactorStatus.ERROR, reason=str(e))


def compute_dev_vwap(ctx: FactorContext) -> FactorResult:
    """
    最新分钟价格偏离 VWAP 的幅度（百分比）。
    依赖：minute_bars（计算 vwap 后取末尾 close）
    """
    if ctx.minute_bars is None:
        return missing("dev_vwap", "minute_bars 为 None")
    try:
        df = ctx.minute_bars
        if len(df) == 0:
            return missing("dev_vwap", "minute_bars 为空")
        # 先计算 vwap
        vwap_result = compute_vwap(ctx)
        if not vwap_result.ok:
            return missing("dev_vwap", f"vwap 计算失败：{vwap_result.reason}")
        vwap = vwap_result.value
        if "close" not in df.columns:
            return missing("dev_vwap", "minute_bars 缺少 close 字段")
        last_price = float(df.iloc[-1]["close"])
        if vwap == 0:
            return missing("dev_vwap", "vwap 为 0")
        value = (last_price - vwap) / vwap
        return ok_result("dev_vwap", value, {"last_price": last_price, "vwap": vwap})
    except Exception as e:
        from app.domain.factors.base import FactorStatus
        return FactorResult(name="dev_vwap", status=FactorStatus.ERROR, reason=str(e))


def compute_tail_volume_ratio(ctx: FactorContext) -> FactorResult:
    """
    尾盘量比：尾盘约最后 30 分钟成交量 / 全天成交量。
    若有时间列则精确计算，否则退化为最后 20% bar 占比。
    依赖：minute_bars
    """
    if ctx.minute_bars is None:
        return missing("tail_volume_ratio", "minute_bars 为 None")
    try:
        df = ctx.minute_bars
        if len(df) == 0:
            return missing("tail_volume_ratio", "minute_bars 为空")
        if "volume" not in df.columns:
            return missing("tail_volume_ratio", "minute_bars 缺少 volume 字段")
        total_volume = float(df["volume"].sum())
        if total_volume == 0:
            return missing("tail_volume_ratio", "全天成交量为 0")
        # 尝试用时间列筛选 14:30 之后
        time_col = None
        for col in ("time", "datetime", "timestamp"):
            if col in df.columns:
                time_col = col
                break
        if time_col is not None:
            try:
                import pandas as pd
                times = pd.to_datetime(df[time_col])
                tail_mask = times.dt.hour * 60 + times.dt.minute >= 14 * 60 + 30
                tail_volume = float(df.loc[tail_mask, "volume"].sum())
            except Exception:
                tail_volume = None
        else:
            tail_volume = None
        if tail_volume is None:
            # 退化：最后 20% bars
            tail_n = max(1, len(df) // 5)
            tail_volume = float(df["volume"].iloc[-tail_n:].sum())
        value = tail_volume / total_volume
        return ok_result("tail_volume_ratio", value, {"tail_volume": tail_volume, "total_volume": total_volume})
    except Exception as e:
        from app.domain.factors.base import FactorStatus
        return FactorResult(name="tail_volume_ratio", status=FactorStatus.ERROR, reason=str(e))


# 因子名称到计算函数的注册映射
REGISTRY: dict[str, object] = {
    "gap": compute_gap,
    "vwap": compute_vwap,
    "dev_vwap": compute_dev_vwap,
    "tail_volume_ratio": compute_tail_volume_ratio,
}
