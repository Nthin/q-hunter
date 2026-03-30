"""技术指标因子：ma_5 / ma_10 / ma_20 / rsi_14 / amp_5 / hhv_20_prev。"""
from __future__ import annotations

from app.domain.factors.base import (
    FactorContext,
    FactorResult,
    FactorStatus,
    missing,
    ok_result,
)


def _need_n_bars(ctx: FactorContext, n: int, name: str) -> FactorResult | None:
    """公共校验：需要至少 n 根日线，不足则返回 missing。"""
    if ctx.daily_bars is None:
        return missing(name, "daily_bars 为 None")
    if len(ctx.daily_bars) < n:
        return missing(name, f"日线数据仅 {len(ctx.daily_bars)} 根，不足 {n} 根")
    return None


def compute_ma_5(ctx: FactorContext) -> FactorResult:
    err = _need_n_bars(ctx, 5, "ma_5")
    if err:
        return err
    try:
        value = float(ctx.daily_bars["close"].iloc[-5:].mean())
        return ok_result("ma_5", value)
    except Exception as e:
        return FactorResult(name="ma_5", status=FactorStatus.ERROR, reason=str(e))


def compute_ma_10(ctx: FactorContext) -> FactorResult:
    err = _need_n_bars(ctx, 10, "ma_10")
    if err:
        return err
    try:
        value = float(ctx.daily_bars["close"].iloc[-10:].mean())
        return ok_result("ma_10", value)
    except Exception as e:
        return FactorResult(name="ma_10", status=FactorStatus.ERROR, reason=str(e))


def compute_ma_20(ctx: FactorContext) -> FactorResult:
    err = _need_n_bars(ctx, 20, "ma_20")
    if err:
        return err
    try:
        value = float(ctx.daily_bars["close"].iloc[-20:].mean())
        return ok_result("ma_20", value)
    except Exception as e:
        return FactorResult(name="ma_20", status=FactorStatus.ERROR, reason=str(e))


def compute_rsi_14(ctx: FactorContext) -> FactorResult:
    """14 日 RSI。"""
    err = _need_n_bars(ctx, 15, "rsi_14")
    if err:
        return err
    try:
        closes = ctx.daily_bars["close"].iloc[-15:]
        delta = closes.diff().iloc[1:]
        gain = delta.clip(lower=0).mean()
        loss = (-delta.clip(upper=0)).mean()
        if loss == 0:
            value = 100.0
        else:
            rs = gain / loss
            value = float(100 - 100 / (1 + rs))
        return ok_result("rsi_14", value)
    except Exception as e:
        return FactorResult(name="rsi_14", status=FactorStatus.ERROR, reason=str(e))


def compute_amp_5(ctx: FactorContext) -> FactorResult:
    """5 日振幅：近 5 日最高价 - 最低价之差相对起始收盘价的比率。"""
    err = _need_n_bars(ctx, 5, "amp_5")
    if err:
        return err
    try:
        recent = ctx.daily_bars.iloc[-5:]
        high = float(recent["high"].max())
        low = float(recent["low"].min())
        base = float(ctx.daily_bars.iloc[-6]["close"]) if len(ctx.daily_bars) >= 6 else float(recent["close"].iloc[0])
        if base == 0:
            return missing("amp_5", "基准收盘价为 0")
        value = (high - low) / base
        return ok_result("amp_5", value, {"high": high, "low": low, "base": base})
    except Exception as e:
        return FactorResult(name="amp_5", status=FactorStatus.ERROR, reason=str(e))


def compute_hhv_20_prev(ctx: FactorContext) -> FactorResult:
    """
    前 20 日（不含今日）最高价。
    依赖：daily_bars（至少 21 根）
    """
    err = _need_n_bars(ctx, 21, "hhv_20_prev")
    if err:
        return err
    try:
        prev_20 = ctx.daily_bars.iloc[-21:-1]
        value = float(prev_20["high"].max())
        return ok_result("hhv_20_prev", value)
    except Exception as e:
        return FactorResult(name="hhv_20_prev", status=FactorStatus.ERROR, reason=str(e))


# 因子名称到计算函数的注册映射
REGISTRY: dict[str, object] = {
    "ma_5": compute_ma_5,
    "ma_10": compute_ma_10,
    "ma_20": compute_ma_20,
    "rsi_14": compute_rsi_14,
    "amp_5": compute_amp_5,
    "hhv_20_prev": compute_hhv_20_prev,
}
