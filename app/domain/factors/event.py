"""事件因子：event_score / risk_flag / dragon_tiger_strength / index_rebalance_score / leader_strength / sector_breadth。"""
from __future__ import annotations

from app.domain.factors.base import (
    FactorContext,
    FactorResult,
    missing,
    ok_result,
)


def compute_event_score(ctx: FactorContext) -> FactorResult:
    """
    综合事件情感评分（基于 LLM 评分的加权聚合）。
    依赖：event_scores（非空）
    """
    if not ctx.event_scores:
        return missing("event_score", "无事件评分数据，事件 provider 返回空或 T3 骨架占位")
    try:
        scores = [
            v.score for v in ctx.event_scores.values()
            if hasattr(v, "score") and v.score is not None
        ]
        if not scores:
            return missing("event_score", "所有事件评分均为 None（LLM 未调用）")
        value = sum(scores) / len(scores)
        return ok_result("event_score", value, {"count": len(scores)})
    except Exception as e:
        from app.domain.factors.base import FactorStatus
        return FactorResult(name="event_score", status=FactorStatus.ERROR, reason=str(e))


def compute_risk_flag(ctx: FactorContext) -> FactorResult:
    """
    风险标记：任一事件触发 risk_flag=True 则标记。
    依赖：event_scores
    """
    if not ctx.event_scores:
        return missing("risk_flag", "无事件评分数据")
    try:
        flagged = any(
            getattr(v, "risk_flag", False)
            for v in ctx.event_scores.values()
        )
        return ok_result("risk_flag", flagged)
    except Exception as e:
        from app.domain.factors.base import FactorStatus
        return FactorResult(name="risk_flag", status=FactorStatus.ERROR, reason=str(e))


def compute_dragon_tiger_strength(ctx: FactorContext) -> FactorResult:
    """
    龙虎榜强度因子（0~1）：基于净买入/总额或简单 presence score。
    兼容 list[dict] / dict / 数值 结构。
    """
    if ctx.dragon_tiger is None:
        return missing("dragon_tiger_strength", "dragon_tiger 数据未加载")
    try:
        dt = ctx.dragon_tiger
        symbol = ctx.symbol
        # 数值直接归一化（万元）：以 5000 万为满分
        if isinstance(dt, (int, float)):
            value = min(1.0, max(0.0, float(dt) / 50000000))
            return ok_result("dragon_tiger_strength", value)
        # dict 兼容：{'net_buy': ..., symbol: ...}
        if isinstance(dt, dict):
            if symbol in dt:
                val = dt[symbol]
                if isinstance(val, dict):
                    net = val.get("net_buy", val.get("net_buy_amount", 0))
                else:
                    net = float(val)
                value = min(1.0, max(0.0, float(net) / 50000000))
                return ok_result("dragon_tiger_strength", value, {"net_buy": net})
            for key in ("net_buy", "net_buy_amount", "strength"):
                if key in dt:
                    value = min(1.0, max(0.0, float(dt[key]) / 50000000))
                    return ok_result("dragon_tiger_strength", value)
            return ok_result("dragon_tiger_strength", 0.0, {"note": "上榜但无净买入数据"})
        # list[dict] 兼容：筛选当前 symbol 的条目
        if isinstance(dt, list):
            if len(dt) == 0:
                return ok_result("dragon_tiger_strength", 0.0, {"note": "龙虎榜列表为空"})
            entries = [
                e for e in dt
                if isinstance(e, dict) and e.get("symbol", e.get("code", "")) == symbol
            ]
            if not entries:
                # 没有该标的条目但 list 非空，表示未上榜
                return ok_result("dragon_tiger_strength", 0.0, {"note": "未上榜"})
            net_total = sum(
                float(e.get("net_buy", e.get("net_buy_amount", 0))) for e in entries
            )
            value = min(1.0, max(0.0, net_total / 50000000))
            return ok_result("dragon_tiger_strength", value, {"net_buy_total": net_total})
        return missing("dragon_tiger_strength", f"dragon_tiger 类型不识别：{type(dt)}")
    except Exception as e:
        from app.domain.factors.base import FactorStatus
        return FactorResult(name="dragon_tiger_strength", status=FactorStatus.ERROR, reason=str(e))


def compute_index_rebalance_score(ctx: FactorContext) -> FactorResult:
    """
    指数调仓评分（0~1）：基于 events 中 index_rebalance 类型事件，融合 event_scores。
    """
    if not ctx.events:
        return ok_result("index_rebalance_score", 0.0, {"rebalance_events": 0})
    try:
        rebalance_events = [
            e for e in ctx.events
            if (hasattr(e, "event_type") and e.event_type == "index_rebalance")
               or (isinstance(e, dict) and e.get("event_type") == "index_rebalance")
        ]
        if not rebalance_events:
            return ok_result("index_rebalance_score", 0.0, {"rebalance_events": 0})
        # 尝试从 event_scores 取分数
        scored = []
        for e in rebalance_events:
            fp = getattr(e, "fingerprint", None) or (e.get("fingerprint") if isinstance(e, dict) else None)
            if fp and fp in ctx.event_scores:
                score_obj = ctx.event_scores[fp]
                s = getattr(score_obj, "score", None)
                if s is not None:
                    scored.append(float(s))
        if scored:
            # 归一化到 0~1（假设 score 已在 -1~1，线性映射到 0~1）
            avg_score = sum(scored) / len(scored)
            value = min(1.0, max(0.0, (avg_score + 1) / 2))
        else:
            # presence score：有事件即给 0.5
            value = min(1.0, 0.5 + 0.1 * (len(rebalance_events) - 1))
        return ok_result("index_rebalance_score", value, {"rebalance_events": len(rebalance_events)})
    except Exception as e:
        from app.domain.factors.base import FactorStatus
        return FactorResult(name="index_rebalance_score", status=FactorStatus.ERROR, reason=str(e))


def compute_leader_strength(ctx: FactorContext) -> FactorResult:
    """
    板块龙头强度因子（0~1）。
    从 sector_data 中提取当前标的所在板块的龙头综合强度。
    依赖：sector_data（由回测服务逐日预计算注入）
    """
    if ctx.sector_data is None:
        return missing("leader_strength", "sector_data 未加载")
    try:
        leader = ctx.sector_data.get("sector_leader")
        if leader is None:
            return ok_result("leader_strength", 0.0, {"note": "无板块龙头"})
        strength = float(leader.get("strength", 0.0))
        return ok_result("leader_strength", strength, {
            "leader_symbol": leader.get("symbol"),
            "leader_ret": leader.get("ret"),
        })
    except Exception as e:
        from app.domain.factors.base import FactorStatus
        return FactorResult(name="leader_strength", status=FactorStatus.ERROR, reason=str(e))


def compute_sector_breadth(ctx: FactorContext) -> FactorResult:
    """
    板块扩散度因子（0~1）：板块内满足上涨阈值的股票占比。
    依赖：sector_data（由回测服务逐日预计算注入）
    """
    if ctx.sector_data is None:
        return missing("sector_breadth", "sector_data 未加载")
    try:
        breadth = ctx.sector_data.get("sector_breadth")
        if breadth is None:
            return missing("sector_breadth", "sector_data 中无 breadth 值")
        return ok_result("sector_breadth", float(breadth), {
            "sector_name": ctx.sector_data.get("symbol_sector"),
            "sector_size": ctx.sector_data.get("sector_size"),
        })
    except Exception as e:
        from app.domain.factors.base import FactorStatus
        return FactorResult(name="sector_breadth", status=FactorStatus.ERROR, reason=str(e))


# 因子名称到计算函数的注册映射
REGISTRY: dict[str, object] = {
    "event_score": compute_event_score,
    "risk_flag": compute_risk_flag,
    "dragon_tiger_strength": compute_dragon_tiger_strength,
    "index_rebalance_score": compute_index_rebalance_score,
    "leader_strength": compute_leader_strength,
    "sector_breadth": compute_sector_breadth,
}
