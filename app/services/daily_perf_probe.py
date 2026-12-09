"""日级执行耗时埋点（观测设施）。

用途：为日级 worker（``paper_trading_daily._execute_daily_impl`` 与
``predownload_minute_bars_for_session``）提供分步耗时 + 数据源回源计数，
用于定位"15:05 触发、拖到 20:00 才结束"的真实瓶颈，替代纸面估算。

设计约束：
- **零行为变更**：只读计时，任何异常都不得影响主链路；未激活时全部退化为 no-op。
- **线程本地**：日级 worker 激活 probe；日线线程池显式绑定该次 probe 与独立调用前缀。
  其他线程不继承，provider 侧埋点自动静默。
- **不透传**：provider 层通过模块级 ``observe_call`` / ``incr`` 上报，不需要在
  调用链上层层传递 probe 对象。
- 结果写入 ``session.input_manifest["daily_perf"]`` /
  ``["daily_perf_predownload"]``，由 daily-ops 巡检脚本直接读取。
- ``settings.paper_trading_daily_perf_probe_enabled=false`` 可整体关停。

观测期结束后应根据实测分布更新优化方案，再决定是否保留本模块。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

_local = threading.local()


class DailyPerfProbe:
    """单次日级执行的耗时/计数采集器。

    三类指标：
    - ``steps``：主流程分步 span，保持执行顺序；
    - ``calls``：可累计的调用桶（次数 / 总耗时 / 最慢一次 / 结果分布），
      用于逐标的循环内的 provider 调用；
    - ``counters``：纯计数。
    """

    def __init__(self, label: str, **context: Any) -> None:
        self.label = label
        self.context = {k: v for k, v in context.items() if v is not None}
        self.started_at = datetime.now(timezone.utc)
        self._started_perf = time.perf_counter()
        self._lock = threading.Lock()
        self._steps: list[list[Any]] = []
        self._calls: dict[str, dict[str, Any]] = {}
        self._counters: dict[str, int] = {}

    # ---- 采集 ---------------------------------------------------------------

    @contextmanager
    def step(self, name: str) -> Iterator[None]:
        started = time.perf_counter()
        try:
            yield
        finally:
            self.add_step(name, time.perf_counter() - started)

    def add_step(self, name: str, seconds: float) -> None:
        with self._lock:
            for item in self._steps:
                if item[0] == name:
                    item[1] += seconds
                    return
            self._steps.append([name, seconds])

    def observe(self, bucket: str, seconds: float, outcome: str | None = None) -> None:
        with self._lock:
            entry = self._calls.get(bucket)
            if entry is None:
                entry = {
                    "count": 0,
                    "seconds": 0.0,
                    "max_seconds": 0.0,
                    "outcomes": {},
                }
                self._calls[bucket] = entry
            entry["count"] += 1
            entry["seconds"] += seconds
            entry["max_seconds"] = max(entry["max_seconds"], seconds)
            key = outcome or "unknown"
            entry["outcomes"][key] = entry["outcomes"].get(key, 0) + 1

    def incr(self, counter: str, n: int = 1) -> None:
        with self._lock:
            self._counters[counter] = self._counters.get(counter, 0) + n

    # ---- 输出 ---------------------------------------------------------------

    def has_data(self) -> bool:
        """是否采到了有效样本（早退路径不写 manifest，避免覆盖真实 profile）。"""
        with self._lock:
            return bool(self._steps or self._calls)

    def total_seconds(self) -> float:
        return time.perf_counter() - self._started_perf

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            steps = [
                {"name": name, "seconds": round(seconds, 3)}
                for name, seconds in self._steps
            ]
            calls = {
                bucket: {
                    "count": entry["count"],
                    "seconds": round(entry["seconds"], 3),
                    "avg_ms": round(
                        entry["seconds"] * 1000 / entry["count"]
                        if entry["count"]
                        else 0.0,
                        2,
                    ),
                    "max_seconds": round(entry["max_seconds"], 3),
                    "outcomes": dict(entry["outcomes"]),
                }
                for bucket, entry in self._calls.items()
            }
            counters = dict(self._counters)
        return {
            "label": self.label,
            **self.context,
            "started_at": self.started_at.isoformat(),
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "total_seconds": round(self.total_seconds(), 3),
            "steps": steps,
            "top_steps": [
                item["name"]
                for item in sorted(steps, key=lambda x: x["seconds"], reverse=True)[:5]
            ],
            "calls": calls,
            "counters": counters,
        }

    def summary_line(self) -> str:
        data = self.to_dict()
        steps = " ".join(
            f"{item['name']}={item['seconds']:.1f}s"
            for item in sorted(data["steps"], key=lambda x: x["seconds"], reverse=True)
        )
        calls = " ".join(
            f"{bucket}(n={entry['count']},{entry['seconds']:.1f}s,{entry['outcomes']})"
            for bucket, entry in sorted(
                data["calls"].items(), key=lambda kv: kv[1]["seconds"], reverse=True
            )
        )
        return (
            f"[daily_perf] {data['label']} total={data['total_seconds']:.1f}s"
            f" | steps: {steps} | calls: {calls} | counters: {data['counters']}"
        )


# ---- 线程本地入口 -----------------------------------------------------------


def current() -> DailyPerfProbe | None:
    return getattr(_local, "probe", None)


@contextmanager
def activate(label: str, **context: Any) -> Iterator[DailyPerfProbe | None]:
    """在当前线程激活一个 probe；已激活（嵌套）或开关关闭时 yield None。"""
    from app.core.config import settings

    if not getattr(settings, "paper_trading_daily_perf_probe_enabled", True):
        yield None
        return
    if current() is not None:
        yield None
        return
    probe = DailyPerfProbe(label, **context)
    _local.probe = probe
    try:
        yield probe
    finally:
        _local.probe = None


@contextmanager
def bind_calls(probe: DailyPerfProbe | None, prefix: str) -> Iterator[None]:
    """把本次任务的调用统计借给线程池；退出后不污染复用线程。"""
    if probe is None:
        yield
        return
    previous_probe = current()
    previous_prefix = getattr(_local, "call_prefix", "")
    _local.probe, _local.call_prefix = probe, prefix
    try:
        yield
    finally:
        _local.probe, _local.call_prefix = previous_probe, previous_prefix


@contextmanager
def step(name: str) -> Iterator[None]:
    probe = current()
    if probe is None:
        yield
        return
    with probe.step(name):
        yield


def observe_call(bucket: str, seconds: float, outcome: str | None = None) -> None:
    probe = current()
    if probe is None:
        return
    try:
        probe.observe(getattr(_local, "call_prefix", "") + bucket, seconds, outcome)
    except Exception:
        logger.debug("daily_perf observe 失败 | bucket=%s", bucket, exc_info=True)


def incr(counter: str, n: int = 1) -> None:
    probe = current()
    if probe is None:
        return
    try:
        probe.incr(counter, n)
    except Exception:
        logger.debug("daily_perf incr 失败 | counter=%s", counter, exc_info=True)


@contextmanager
def timed_call(bucket: str, outcome: str | None = None) -> Iterator[dict[str, Any]]:
    """provider 侧计时上下文：``with timed_call("x") as slot: slot["outcome"] = ...``。"""
    slot: dict[str, Any] = {"outcome": outcome}
    if current() is None:
        yield slot
        return
    started = time.perf_counter()
    try:
        yield slot
    except Exception as exc:
        if slot["outcome"] is None:
            slot["outcome"] = type(exc).__name__
        raise
    finally:
        observe_call(bucket, time.perf_counter() - started, slot.get("outcome"))
