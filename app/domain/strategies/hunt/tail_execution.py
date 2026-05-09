"""尾盘量价延续策略：tail_execution_continuation。

PRD 语义（docs/q_hunter/q_hunter.md #1，最高优先级）：
    TailRatio_t > 30% 且 DevVWAP > 0.8% 且（ABR_30m ≥ 0.60，暂因 L2 缺失）
    → 14:50~14:55 自动限价挂单；次日不低开破前收 1% 则加仓；持有 2~5 天；
    失效：次日竞价低开破前收 或 尾盘量比回落。

本策略通过 ``StrategyMeta.intraday_windows`` 声明 14:50~14:55 专属盘中窗口，
evaluate 内部做 wall-clock self-gate：
    - ``ctx.factor_ctx.now`` 缺失且 meta.intraday_windows 非空 → 视为"非盘中"
      （典型是 daily 评估路径），返回 NOT_TRIGGERED，不参与本策略触发。
      但 daily 流程本身会通过 ``meta.execute_in_daily_flow=False`` 跳过本策略，
      正常不会走到这里。
    - ``now`` 落在任一 window 内 → 继续评估因子逻辑；
    - 否则返回 NOT_TRIGGERED（带 reason="盘中非目标窗口"），保持 DecisionSnapshot
      语义清晰，且不进入 aggregator 的 triggered_hunts → 不会产生 OPEN/ADD。

因子依赖维持三件套：tail_volume_ratio + dev_vwap + gap。当前 minute_bars 在
14:50 tick 时实际只覆盖到 14:45~14:50（freq="5"），tail_volume_ratio 的分母是
"到当前时刻累计量"而非"全日量"——默认阈值已按这一语义定标（0.35 / 0.005）。
"""

from __future__ import annotations

from datetime import time as _time
from typing import Any

from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


def _parse_hhmm(text: str) -> _time:
    hour_str, minute_str = text.strip().split(":", 1)
    return _time(hour=int(hour_str), minute=int(minute_str))


def _is_now_in_any_window(
    now_obj: Any,
    windows: tuple[tuple[str, str], ...],
) -> bool:
    """判断挂钟时间是否落在任一 (start, end) 窗口内（包含端点）。

    ``now_obj`` 预期为 datetime（含时区或 naive 均可），内部只取 HH:MM。
    """
    if not windows or now_obj is None:
        return False
    try:
        current = (
            now_obj.timetz().replace(tzinfo=None)
            if hasattr(now_obj, "timetz")
            else now_obj.time()
        )
    except Exception:
        return False
    for raw_start, raw_end in windows:
        try:
            start = _parse_hhmm(raw_start)
            end = _parse_hhmm(raw_end)
        except Exception:
            continue
        if start <= current <= end:
            return True
    return False


class TailExecutionContinuationStrategy:
    """识别尾盘 14:50~14:55 窗口内量价执行残留，触发限价挂单。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        tail_vol_threshold = float(params.get("tail_vol_threshold", 0.35))
        dev_vwap_min = float(params.get("dev_vwap_min", 0.005))
        trade_date = ctx.factor_ctx.trade_date

        # ---------- 盘中窗口 self-gate ----------
        # meta.intraday_windows 非空时，要求 ctx.factor_ctx.now 必须落在窗口内。
        # 策略被 daily 调用（execute_in_daily_flow=False 已拦截，但保留防御）或
        # 盘中 tick 在 14:50 之前评估时，直接返回 NOT_TRIGGERED 而非触发。
        windows = self.meta.intraday_windows
        now_obj = ctx.factor_ctx.now
        if windows:
            if now_obj is None:
                return StrategyResult(
                    strategy_code=self.meta.code,
                    symbol=symbol,
                    trade_date=trade_date,
                    status=StrategyResultStatus.NOT_TRIGGERED,
                    score=0.0,
                    reason="策略限定盘中窗口，但未提供挂钟时间（非盘中路径）",
                    detail={"intraday_windows": list(windows)},
                )
            if not _is_now_in_any_window(now_obj, windows):
                hhmm = now_obj.strftime("%H:%M") if hasattr(now_obj, "strftime") else str(now_obj)
                return StrategyResult(
                    strategy_code=self.meta.code,
                    symbol=symbol,
                    trade_date=trade_date,
                    status=StrategyResultStatus.NOT_TRIGGERED,
                    score=0.0,
                    reason=f"盘中非目标窗口 now={hhmm}，等待 {windows[0][0]}~{windows[0][1]}",
                    detail={"now": hhmm, "intraday_windows": list(windows)},
                )

        # ---------- 因子取值 ----------
        tail_r = ctx.get_factor("tail_volume_ratio")
        dev_r = ctx.get_factor("dev_vwap")
        gap_r = ctx.get_factor("gap")

        # 关键因子缺失则返回 MISSING_DATA
        if not tail_r.available:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"tail_volume_ratio 不可用：{tail_r.reason}",
            )
        if not dev_r.available:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"dev_vwap 不可用：{dev_r.reason}",
            )

        tail_vol = float(tail_r.value)
        dev_vwap = float(dev_r.value)
        gap_val = float(gap_r.value) if gap_r.available and gap_r.value is not None else 0.0

        # 严重跳空低开过滤（gap < -5%）
        if gap_val < -0.05:
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.NOT_TRIGGERED,
                score=0.0,
                reason=f"跳空低开过大 gap={gap_val:.3f}，不触发",
                detail={"tail_volume_ratio": tail_vol, "dev_vwap": dev_vwap, "gap": gap_val},
            )

        triggered = tail_vol >= tail_vol_threshold and dev_vwap >= dev_vwap_min
        if triggered:
            score = min(
                1.0,
                (tail_vol / tail_vol_threshold) * 0.5
                + (dev_vwap / (dev_vwap_min * 5)) * 0.5,
            )
            return StrategyResult(
                strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
                status=StrategyResultStatus.TRIGGERED,
                score=round(min(1.0, score), 4),
                reason=(
                    f"尾盘量比 {tail_vol:.3f} >= {tail_vol_threshold}，"
                    f"偏离 VWAP {dev_vwap:.4f} >= {dev_vwap_min}"
                ),
                detail={
                    "tail_volume_ratio": tail_vol,
                    "dev_vwap": dev_vwap,
                    "gap": gap_val,
                    "score_method": "legacy_no_history",
                    "intraday_windows": list(windows) if windows else [],
                },
            )
        return StrategyResult(
            strategy_code=self.meta.code, symbol=symbol, trade_date=trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=0.0,
            reason=(
                f"条件未满足：tail_vol={tail_vol:.3f}/{tail_vol_threshold}，"
                f"dev_vwap={dev_vwap:.4f}/{dev_vwap_min}"
            ),
            detail={"tail_volume_ratio": tail_vol, "dev_vwap": dev_vwap, "gap": gap_val},
        )
