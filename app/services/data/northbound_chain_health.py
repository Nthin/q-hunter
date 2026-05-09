"""北向 provider chain 进程内滚动健康度 tracker（差距报告 §2.1 a 运维自动化）。

背景
----

差距报告 §2.1 a 落地后，`northbound_flow` / `index_rebalance` 仍为
``EXPERIMENTAL``，需要 qh 容器"连续 N 个工作日调用 northbound chain 都返回
OK 且 ``lag_days ≤ 2``"才能改回 ``ENABLED``。这个"连续观测"动作如果靠
运维手工扫日志容易遗漏，故在代码层埋一个**进程内滚动窗口 tracker**：

- 每次 `MarketFlowProvider.get_northbound_holdings_today_rank()` 返回时
  向 tracker 推一条观测（见 ``_record_northbound_chain_observation``）；
- 窗口滚动保留最近 ``_WINDOW_SIZE`` 次观测（默认 30 次，远大于 3 天所需）；
- `evaluate_for_status_switchback()` 按差距报告 §2.1 a 末尾的验收标准
  评估是否达到"可切回 ENABLED"：近 N 次**按 trade_date 去重**后有
  ``min_ok_days`` 个独立交易日 OK 且 ``lag_days ≤ max_lag_days``；
- 暴露为 `GET /api/system/northbound-chain-health` 供运维查询。

为何进程内而非持久化
------------------

- 北向 chain 观测本质上是"运行态健康度"，不是业务事实，无跨实例共享需求；
- 避免引入 DB 迁移与 retention，复杂度与收益不匹配；
- 重启丢失可接受（重启后再积累 3 个交易日即可验收）。
"""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Deque


_WINDOW_SIZE = 30
_DEFAULT_MIN_OK_DAYS = 3
_DEFAULT_MAX_LAG_DAYS = 2


@dataclass(frozen=True)
class NorthboundChainObservation:
    """单次 chain 调用的观测快照。"""

    recorded_at: str  # ISO UTC timestamp
    status: str  # "ok" | "missing_data" | "error"
    selected_source: str | None  # "xueqiu" / "akshare" / "eastmoney" / None
    snapshot_date: str | None  # "YYYY-MM-DD" 或 None
    lag_days: int | None
    degrade_stage: str | None
    stock_count: int | None
    provider_chain_attempted: list[dict[str, Any]] | None


class NorthboundChainHealthTracker:
    """滚动窗口 tracker，线程安全。"""

    def __init__(self, window_size: int = _WINDOW_SIZE) -> None:
        self._window_size = max(1, int(window_size))
        self._lock = threading.Lock()
        self._observations: Deque[NorthboundChainObservation] = deque(
            maxlen=self._window_size
        )

    # ------------------------------------------------------------------
    # 记录
    # ------------------------------------------------------------------

    def record(self, observation: NorthboundChainObservation) -> None:
        with self._lock:
            self._observations.append(observation)

    def reset(self) -> None:
        """仅测试使用。"""
        with self._lock:
            self._observations.clear()

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def snapshot(self) -> list[NorthboundChainObservation]:
        with self._lock:
            return list(self._observations)

    def evaluate_for_status_switchback(
        self,
        *,
        min_ok_days: int = _DEFAULT_MIN_OK_DAYS,
        max_lag_days: int = _DEFAULT_MAX_LAG_DAYS,
    ) -> dict[str, Any]:
        """按差距报告 §2.1 a 验收标准评估"是否可切回 ENABLED"。

        标准：窗口内按 ``snapshot_date`` 去重后，有 ``>= min_ok_days`` 个独立
        交易日满足 ``status=ok`` 且 ``lag_days <= max_lag_days``。

        返回 dict 便于直接序列化为 API 响应。
        """
        obs = self.snapshot()
        ok_days: set[str] = set()
        fail_days: set[str] = set()
        per_source_counts: dict[str, int] = {}
        sample_by_source: dict[str, NorthboundChainObservation] = {}

        for ob in obs:
            if ob.status == "ok":
                source = ob.selected_source or "unknown"
                per_source_counts[source] = per_source_counts.get(source, 0) + 1
                sample_by_source.setdefault(source, ob)
                if ob.snapshot_date and ob.lag_days is not None:
                    if ob.lag_days <= max_lag_days:
                        ok_days.add(ob.snapshot_date)
                    else:
                        fail_days.add(ob.snapshot_date)
            else:
                if ob.snapshot_date:
                    fail_days.add(ob.snapshot_date)

        ready = len(ok_days) >= min_ok_days
        return {
            "ready_for_switchback": ready,
            "criteria": {
                "min_ok_days": min_ok_days,
                "max_lag_days": max_lag_days,
            },
            "window_size": self._window_size,
            "observations_count": len(obs),
            "ok_days_count": len(ok_days),
            "ok_days": sorted(ok_days),
            "fail_days_count": len(fail_days),
            "fail_days": sorted(fail_days),
            "per_source_ok_counts": per_source_counts,
            "selected_source_last": obs[-1].selected_source if obs else None,
            "last_observation": asdict(obs[-1]) if obs else None,
            "runbook": (
                "差距报告 §2.1 a：ready_for_switchback=true 时由运维执行单次 PR"
                "（app/domain/strategies/registry.py 把 northbound_flow / index_rebalance "
                "的 status 从 EXPERIMENTAL 改回 ENABLED + group-recommendations.md 三组 JSON "
                "enabled=true 回切 + architecture.md 止血公告 2 删除）。"
            ),
        }


# 模块级单例，供 MarketFlowProvider 与 API 层共用。
_TRACKER = NorthboundChainHealthTracker()


def get_northbound_chain_health_tracker() -> NorthboundChainHealthTracker:
    return _TRACKER


def _record_northbound_chain_observation(result: Any) -> None:
    """供 ``MarketFlowProvider.get_northbound_holdings_today_rank`` 在返回前调用。

    容错：任何异常只 swallow，避免 tracker 破坏主链；健康度观测是副作用，
    不应影响 provider 返回值。
    """
    try:
        status = getattr(getattr(result, "status", None), "value", "unknown")
        query = result.query_info if isinstance(result.query_info, dict) else {}
        observation = NorthboundChainObservation(
            recorded_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            status=str(status).lower(),
            selected_source=query.get("provider_chain_selected"),
            snapshot_date=query.get("snapshot_date"),
            lag_days=query.get("lag_days") if isinstance(query.get("lag_days"), int) else None,
            degrade_stage=query.get("degrade_stage"),
            stock_count=query.get("stock_count") if isinstance(query.get("stock_count"), int) else None,
            provider_chain_attempted=query.get("provider_chain_attempted"),
        )
        _TRACKER.record(observation)
    except Exception:
        # 故意 swallow：tracker 异常绝不干扰业务链路
        return
