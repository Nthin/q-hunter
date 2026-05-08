"""滚动分位（rolling percentile）+ 同日横截面分位工具。

提供两类纯函数：
1. 个股纵向 60 日分位：按某 symbol 自身 60 日因子序列定位当日分位；
2. 同日横向截面分位：按当日候选池所有 symbol 的因子值定位当前 symbol 分位。

定义（mid-rank）：percentile(x, S) = (rank_below + 0.5 * rank_equal) / n
- rank_below：S 中严格小于 x 的样本数
- rank_equal：S 中等于 x 的样本数（含 x 本身）
- n：S 的有效样本数（已剔除 NaN/None）

边界：当样本数 < min_samples 时返回 None，由上层走 legacy fallback。

序列派生：从 daily_bars 派生 amp_5 / ret_20 / gap / rsi_14 的 60 日历史时序，
返回与 daily_bars index 对齐的 pd.Series（前若干行 NaN）。
"""
from __future__ import annotations

from typing import Mapping

import numpy as np
import pandas as pd


# ---------------------------------------------------------------------------
# 纵向 60 日分位
# ---------------------------------------------------------------------------


def rolling_percentile(
    series: pd.Series | None,
    current_value: float | None,
    *,
    window: int = 60,
    min_samples: int = 30,
) -> float | None:
    if series is None or current_value is None:
        return None
    try:
        cur = float(current_value)
    except (TypeError, ValueError):
        return None
    if pd.isna(cur):
        return None

    tail = series.tail(window).dropna()
    n = int(tail.shape[0])
    if n < min_samples:
        return None

    rank_below = float((tail < cur).sum())
    rank_equal = float((tail == cur).sum())
    return (rank_below + 0.5 * rank_equal) / n


def rolling_percentile_from_bars(
    daily_bars: pd.DataFrame | None,
    column: str,
    *,
    window: int = 60,
    min_samples: int = 30,
) -> tuple[float | None, float | None]:
    if daily_bars is None or column not in getattr(daily_bars, "columns", []):
        return None, None
    if len(daily_bars) == 0:
        return None, None

    try:
        cur = daily_bars.iloc[-1][column]
    except (KeyError, IndexError):
        return None, None
    if cur is None or pd.isna(cur):
        return None, None

    pct = rolling_percentile(
        daily_bars[column],
        float(cur),
        window=window,
        min_samples=min_samples,
    )
    return float(cur), pct


# ---------------------------------------------------------------------------
# OHLCV 派生因子的 60 日历史序列
# ---------------------------------------------------------------------------


def amp_5_series(daily_bars: pd.DataFrame | None) -> pd.Series | None:
    """5 日滚动振幅：(滚动 5 日 high.max - low.min) / close.shift(1)。"""
    if daily_bars is None or len(daily_bars) < 6:
        return None
    if not {"high", "low", "close"}.issubset(set(daily_bars.columns)):
        return None
    high_max = daily_bars["high"].rolling(5).max()
    low_min = daily_bars["low"].rolling(5).min()
    base = daily_bars["close"].shift(5)
    series = (high_max - low_min) / base.replace(0, np.nan)
    return series


def ret_20_series(daily_bars: pd.DataFrame | None) -> pd.Series | None:
    """20 日动量：close / close.shift(20) - 1。"""
    if daily_bars is None or len(daily_bars) < 21:
        return None
    if "close" not in daily_bars.columns:
        return None
    base = daily_bars["close"].shift(20).replace(0, np.nan)
    return daily_bars["close"] / base - 1


def gap_series(daily_bars: pd.DataFrame | None) -> pd.Series | None:
    """跳空幅度：open / close.shift(1) - 1。"""
    if daily_bars is None or len(daily_bars) < 2:
        return None
    if not {"open", "close"}.issubset(set(daily_bars.columns)):
        return None
    base = daily_bars["close"].shift(1).replace(0, np.nan)
    return daily_bars["open"] / base - 1


def rsi_14_series(daily_bars: pd.DataFrame | None) -> pd.Series | None:
    """14 日 RSI（与 compute_rsi_14 同公式：mean(up) / mean(down) 而非 EMA）。"""
    if daily_bars is None or len(daily_bars) < 15:
        return None
    if "close" not in daily_bars.columns:
        return None
    delta = daily_bars["close"].diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    # 防 0：loss=0 时 RSI=100
    rs = gain / loss.replace(0, np.nan)
    rsi = 100 - 100 / (1 + rs)
    rsi = rsi.where(loss > 0, 100.0)
    return rsi


# ---------------------------------------------------------------------------
# 同日横向截面分位
# ---------------------------------------------------------------------------


def cross_section_percentile(
    values_by_symbol: Mapping[str, float | None] | None,
    current_symbol: str,
    *,
    min_samples: int = 30,
) -> float | None:
    """同日横截面分位：current_symbol 在所有同日 symbol 因子值分布中的位置（mid-rank）。

    values_by_symbol 取值为 None 的条目视为缺失被剔除。
    """
    if not values_by_symbol or current_symbol not in values_by_symbol:
        return None
    cur = values_by_symbol.get(current_symbol)
    if cur is None:
        return None
    try:
        cur_f = float(cur)
    except (TypeError, ValueError):
        return None
    if pd.isna(cur_f):
        return None

    cleaned: list[float] = []
    for v in values_by_symbol.values():
        if v is None:
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if pd.isna(f):
            continue
        cleaned.append(f)

    n = len(cleaned)
    if n < min_samples:
        return None

    rank_below = sum(1 for v in cleaned if v < cur_f)
    rank_equal = sum(1 for v in cleaned if v == cur_f)
    return (rank_below + 0.5 * rank_equal) / n
