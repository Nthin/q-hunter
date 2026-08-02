"""事件因子：event_score / risk_flag / dragon_tiger_strength / index_rebalance_score / leader_strength / sector_breadth / business_relevance / ths_sector_purity / holder_change_signal / earnings_expectation_delta。"""

from __future__ import annotations

import re
from typing import Any, cast

from app.domain.factors.base import (
    FactorContext,
    FactorResult,
    missing,
    ok_result,
)


def _event_get(event: object, key: str, default=None):
    if isinstance(event, dict):
        event_dict = cast(dict[str, Any], event)
        return event_dict.get(key, default)
    return getattr(event, key, default)


def _extract_event_text(event: object) -> str:
    return str(
        _event_get(event, "raw_text")
        or _event_get(event, "title")
        or _event_get(event, "content")
        or ""
    )


def _extract_event_fingerprint(event: object) -> str:
    return str(
        _event_get(event, "fingerprint") or _event_get(event, "event_fingerprint") or ""
    )


def _extract_event_source(event: object) -> str:
    extra = _event_get(event, "extra", {})
    if isinstance(extra, dict):
        src = extra.get("source")
        if src:
            return str(src)
    direct_source = _event_get(event, "source")
    return str(direct_source or "")


def _extract_score(score_obj: object) -> float | None:
    if score_obj is None:
        return None
    if isinstance(score_obj, dict):
        score_dict = cast(dict[str, Any], score_obj)
        score = score_dict.get("score")
    else:
        score = getattr(score_obj, "score", None)
    if score is None:
        return None
    return float(score)


def _extract_business_terms(text: str) -> list[str]:
    stopwords = {"主营", "业务", "公司", "相关", "包括", "以及", "等", "的", "和"}
    parts = re.split(r"[，,。；;：:\s/|、()（）]+", str(text))
    terms = [
        p.strip() for p in parts if len(p.strip()) >= 2 and p.strip() not in stopwords
    ]
    return list(dict.fromkeys(terms))


def _term_matches_event_text(term: str, event_text: str) -> bool:
    if term in event_text:
        return True
    for n in (4, 3, 2):
        if len(term) >= n and term[:n] in event_text:
            return True
    return False


def _is_index_rebalance_score(score_obj: object) -> bool:
    """判定 event_scores 条目是否为指数调仓事件，避免污染公告/监管通用评分。"""
    event_type = _event_get(score_obj, "event_type")
    if event_type == "index_rebalance":
        return True
    llm_response = _event_get(score_obj, "llm_response", {}) or {}
    if isinstance(llm_response, dict):
        method = llm_response.get("score_method") or llm_response.get("method")
        if method == "index_constituent_mirror":
            return True
    return False


def compute_event_score(ctx: FactorContext) -> FactorResult:
    """
    综合事件情感评分（基于 LLM 评分的加权聚合）。
    依赖：event_scores（非空）

    显式排除 ``event_type=index_rebalance``：调仓镜像分只服务
    ``index_rebalance_score``，不得抬升/拉低 announcement_event 或
    regulatory_risk_suppression 的通用情感分。
    """
    if not ctx.event_scores:
        return missing(
            "event_score", "无事件评分数据，事件 provider 返回空或 T3 骨架占位"
        )
    try:
        scores = [
            float(v.score)
            for v in ctx.event_scores.values()
            if hasattr(v, "score")
            and v.score is not None
            and not _is_index_rebalance_score(v)
        ]
        if not scores:
            # 仅有调仓镜像分 / 全部 None：对公告/监管链路视为无可用情感分
            return missing(
                "event_score",
                "无非调仓事件评分（已排除 index_rebalance）",
            )
        value = sum(scores) / len(scores)
        return ok_result("event_score", value, {"count": len(scores)})
    except Exception as e:
        from app.domain.factors.base import FactorStatus

        return FactorResult(
            name="event_score", status=FactorStatus.ERROR, reason=str(e)
        )


def compute_risk_flag(ctx: FactorContext) -> FactorResult:
    """
    风险标记：任一**非调仓**事件触发 risk_flag=True 则标记。
    依赖：event_scores

    排除 index_rebalance：镜像 remove 不得通过 risk_flag 误触监管规避。
    """
    if not ctx.event_scores:
        return missing("risk_flag", "无事件评分数据")
    try:
        relevant = [
            v for v in ctx.event_scores.values() if not _is_index_rebalance_score(v)
        ]
        if not relevant:
            return missing("risk_flag", "无非调仓事件评分（已排除 index_rebalance）")
        flagged = any(getattr(v, "risk_flag", False) for v in relevant)
        return ok_result("risk_flag", flagged)
    except Exception as e:
        from app.domain.factors.base import FactorStatus

        return FactorResult(name="risk_flag", status=FactorStatus.ERROR, reason=str(e))


def compute_dragon_tiger_strength(ctx: FactorContext) -> FactorResult:
    """
    龙虎榜强度因子（0~1）：基于净买入/总额或简单 presence score。
    兼容 list[dict] / dict / 数值 结构。

    2026-05-09 改造（差距报告 §2.1 b）：在每个分支的 meta 中追加 ``sample_trade_date``
    + ``source_size``（当日原始数据条目数）诊断字段，便于下游审计冷启动 / 覆盖率。
    公共契约字段（name / status / value / reason）与既有调用方完全兼容。
    """
    if ctx.dragon_tiger is None:
        return missing("dragon_tiger_strength", "dragon_tiger 数据未加载")
    try:
        dt = ctx.dragon_tiger
        symbol = ctx.symbol
        sample_trade_date = getattr(ctx, "trade_date", "") or ""

        # 公共 meta 注入 helper
        def _with_coverage(meta: dict[str, Any], source_size: int) -> dict[str, Any]:
            base = dict(meta or {})
            base.setdefault("sample_trade_date", sample_trade_date)
            base.setdefault("source_size", source_size)
            return base

        # 数值直接归一化（万元）：以 5000 万为满分
        if isinstance(dt, (int, float)):
            value = min(1.0, max(0.0, float(dt) / 50000000))
            return ok_result("dragon_tiger_strength", value, _with_coverage({}, 1))
        # dict 兼容：{'net_buy': ..., symbol: ...}
        if isinstance(dt, dict):
            source_size = len(dt)
            if symbol in dt:
                val = dt[symbol]
                if isinstance(val, dict):
                    net = val.get("net_buy", val.get("net_buy_amount", 0))
                else:
                    net = float(val)
                value = min(1.0, max(0.0, float(net) / 50000000))
                return ok_result(
                    "dragon_tiger_strength",
                    value,
                    _with_coverage({"net_buy": net}, source_size),
                )
            for key in ("net_buy", "net_buy_amount", "strength"):
                if key in dt:
                    value = min(1.0, max(0.0, float(dt[key]) / 50000000))
                    return ok_result(
                        "dragon_tiger_strength",
                        value,
                        _with_coverage({}, source_size),
                    )
            return ok_result(
                "dragon_tiger_strength",
                0.0,
                _with_coverage({"note": "上榜但无净买入数据"}, source_size),
            )
        # list[dict] 兼容：筛选当前 symbol 的条目
        if isinstance(dt, list):
            source_size = len(dt)
            if source_size == 0:
                return ok_result(
                    "dragon_tiger_strength",
                    0.0,
                    _with_coverage({"note": "龙虎榜列表为空"}, source_size),
                )
            entries = [
                e
                for e in dt
                if isinstance(e, dict) and e.get("symbol", e.get("code", "")) == symbol
            ]
            if not entries:
                # 没有该标的条目但 list 非空，表示未上榜
                return ok_result(
                    "dragon_tiger_strength",
                    0.0,
                    _with_coverage({"note": "未上榜"}, source_size),
                )
            net_total = sum(
                float(e.get("net_buy", e.get("net_buy_amount", 0))) for e in entries
            )
            value = min(1.0, max(0.0, net_total / 50000000))
            return ok_result(
                "dragon_tiger_strength",
                value,
                _with_coverage({"net_buy_total": net_total}, source_size),
            )
        return missing("dragon_tiger_strength", f"dragon_tiger 类型不识别：{type(dt)}")
    except Exception as e:
        from app.domain.factors.base import FactorStatus

        return FactorResult(
            name="dragon_tiger_strength", status=FactorStatus.ERROR, reason=str(e)
        )


def compute_index_rebalance_score(ctx: FactorContext) -> FactorResult:
    """
    指数调仓评分（0~1）：基于 events 中 index_rebalance 类型事件，融合 event_scores。

    调入映射后约 0.85 可触发；调出约 0.225 不触发。缺评分时不给 presence 正分。
    """
    if not ctx.events:
        return ok_result("index_rebalance_score", 0.0, {"rebalance_events": 0})
    try:
        rebalance_events = [
            e
            for e in ctx.events
            if (hasattr(e, "event_type") and e.event_type == "index_rebalance")
            or (isinstance(e, dict) and e.get("event_type") == "index_rebalance")
        ]
        if not rebalance_events:
            return ok_result("index_rebalance_score", 0.0, {"rebalance_events": 0})
        scored: list[float] = []
        add_count = 0
        remove_count = 0
        for e in rebalance_events:
            extra = _event_get(e, "extra", {}) or {}
            action = extra.get("action") if isinstance(extra, dict) else None
            if action == "add":
                add_count += 1
            elif action == "remove":
                remove_count += 1
            fp = _extract_event_fingerprint(e)
            if fp and fp in ctx.event_scores:
                s = _extract_score(ctx.event_scores[fp])
                if s is not None:
                    scored.append(s)
        if scored:
            # event_scores.score ∈ [-1,1]：add≈+0.7 / remove≈-0.55 → 映射到 [0,1]
            avg_score = sum(scored) / len(scored)
            value = min(1.0, max(0.0, (avg_score + 1) / 2))
        elif add_count > 0 and remove_count == 0:
            # 仅确认纯调入且缺评分时给保守正分；纯 remove / 不明方向给 0，避免调出误触发
            value = min(1.0, 0.55 + 0.05 * (add_count - 1))
        else:
            value = 0.0
        return ok_result(
            "index_rebalance_score",
            value,
            {
                "rebalance_events": len(rebalance_events),
                "scored_events": len(scored),
                "add_count": add_count,
                "remove_count": remove_count,
            },
        )
    except Exception as e:
        from app.domain.factors.base import FactorStatus

        return FactorResult(
            name="index_rebalance_score", status=FactorStatus.ERROR, reason=str(e)
        )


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
        return ok_result(
            "leader_strength",
            strength,
            {
                "leader_symbol": leader.get("symbol"),
                "leader_ret": leader.get("ret"),
            },
        )
    except Exception as e:
        from app.domain.factors.base import FactorStatus

        return FactorResult(
            name="leader_strength", status=FactorStatus.ERROR, reason=str(e)
        )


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
        return ok_result(
            "sector_breadth",
            float(breadth),
            {
                "sector_name": ctx.sector_data.get("symbol_sector"),
                "sector_size": ctx.sector_data.get("sector_size"),
            },
        )
    except Exception as e:
        from app.domain.factors.base import FactorStatus

        return FactorResult(
            name="sector_breadth", status=FactorStatus.ERROR, reason=str(e)
        )


def compute_business_relevance(ctx: FactorContext) -> FactorResult:
    """
    事件与主营业务相关性（0~1）。
    依赖：extra 中主营信息 + events 文本。
    """
    business_info = (
        ctx.extra.get("stock_business_info")
        or ctx.extra.get("business_info")
        or ctx.extra.get("main_business")
    )
    if not business_info:
        return missing(
            "business_relevance", "缺少主营信息（extra.stock_business_info）"
        )
    if not ctx.events:
        return missing("business_relevance", "缺少事件文本（events）")

    try:
        terms = _extract_business_terms(str(business_info))
        if not terms:
            return missing("business_relevance", "主营信息可用词为空")

        event_text = "\n".join(_extract_event_text(e) for e in ctx.events)
        if not event_text.strip():
            return missing("business_relevance", "事件文本为空")

        matched_terms = [t for t in terms if _term_matches_event_text(t, event_text)]
        value = len(matched_terms) / max(1, len(terms))
        value = min(1.0, max(0.0, float(value)))
        return ok_result(
            "business_relevance",
            value,
            {
                "matched_terms": matched_terms,
                "business_term_count": len(terms),
                "event_count": len(ctx.events),
            },
        )
    except Exception as e:
        from app.domain.factors.base import FactorStatus

        return FactorResult(
            name="business_relevance", status=FactorStatus.ERROR, reason=str(e)
        )


def compute_ths_sector_purity(ctx: FactorContext) -> FactorResult:
    """
    THS 板块归属聚焦度（0~1）：候选板块越少，聚焦度越高。
    """
    if ctx.sector_data is None:
        return missing("ths_sector_purity", "sector_data 未加载")
    try:
        source = str(ctx.sector_data.get("symbol_sector_source", "") or "")
        if not source.lower().startswith("ths"):
            return missing(
                "ths_sector_purity", f"当前板块来源非 THS: {source or 'unknown'}"
            )

        candidates = ctx.sector_data.get("symbol_sector_candidates")
        if isinstance(candidates, list):
            candidate_count = len(candidates)
        elif candidates:
            candidate_count = 1
            candidates = [str(candidates)]
        else:
            candidate_count = 0
            candidates = []

        if candidate_count <= 0:
            value = 0.0
        else:
            value = 1.0 / float(candidate_count)

        return ok_result(
            "ths_sector_purity",
            min(1.0, max(0.0, value)),
            {
                "sector_source": source,
                "candidate_count": candidate_count,
                "sector_size": ctx.sector_data.get("sector_size"),
                "candidates": candidates,
            },
        )
    except Exception as e:
        from app.domain.factors.base import FactorStatus

        return FactorResult(
            name="ths_sector_purity", status=FactorStatus.ERROR, reason=str(e)
        )


def _text_sentiment_hint(text: str, neutral: float = 0.0) -> float:
    txt = str(text)
    pos_keywords = ("增持", "增", "上调", "看好", "增长", "提高", "买入")
    neg_keywords = ("减持", "减", "下调", "下修", "下滑", "亏损", "卖出")
    pos = sum(1 for k in pos_keywords if k in txt)
    neg = sum(1 for k in neg_keywords if k in txt)
    if pos == neg:
        return neutral
    return 1.0 if pos > neg else -1.0


def compute_holder_change_signal(ctx: FactorContext) -> FactorResult:
    """
    股东/高管持股变动信号（-1~1）。
    基于 akshare_management_change / akshare_shareholder_change 相关事件与评分。
    """
    if not ctx.events:
        return ok_result("holder_change_signal", 0.0, {"matched_events": 0})
    try:
        target_sources = {"akshare_management_change", "akshare_shareholder_change"}
        matched = [e for e in ctx.events if _extract_event_source(e) in target_sources]
        if not matched:
            return ok_result("holder_change_signal", 0.0, {"matched_events": 0})

        signals: list[float] = []
        scored_events = 0
        heuristic_events = 0
        for e in matched:
            fp = _extract_event_fingerprint(e)
            s = _extract_score(ctx.event_scores.get(fp)) if fp else None
            if s is not None:
                signals.append(max(-1.0, min(1.0, float(s))))
                scored_events += 1
                continue
            signals.append(_text_sentiment_hint(_extract_event_text(e), neutral=0.0))
            heuristic_events += 1

        value = sum(signals) / max(1, len(signals))
        value = max(-1.0, min(1.0, float(value)))
        return ok_result(
            "holder_change_signal",
            value,
            {
                "matched_events": len(matched),
                "scored_events": scored_events,
                "heuristic_events": heuristic_events,
                "sources": sorted({_extract_event_source(e) for e in matched}),
            },
        )
    except Exception as e:
        from app.domain.factors.base import FactorStatus

        return FactorResult(
            name="holder_change_signal", status=FactorStatus.ERROR, reason=str(e)
        )


def compute_earnings_expectation_delta(ctx: FactorContext) -> FactorResult:
    """
    盈利预期变化信号（0~1，0.5 为中性）。
    基于 akshare_profit_forecast 相关事件与评分。
    """
    if not ctx.events:
        return ok_result("earnings_expectation_delta", 0.5, {"matched_events": 0})
    try:
        matched = [
            e
            for e in ctx.events
            if _extract_event_source(e) == "akshare_profit_forecast"
        ]
        if not matched:
            return ok_result("earnings_expectation_delta", 0.5, {"matched_events": 0})

        deltas: list[float] = []
        scored_events = 0
        heuristic_events = 0
        for e in matched:
            fp = _extract_event_fingerprint(e)
            s = _extract_score(ctx.event_scores.get(fp)) if fp else None
            if s is not None:
                # 将 -1~1 映射为 0~1
                deltas.append(max(0.0, min(1.0, (float(s) + 1.0) / 2.0)))
                scored_events += 1
                continue
            hint = _text_sentiment_hint(_extract_event_text(e), neutral=0.0)
            deltas.append(max(0.0, min(1.0, (hint + 1.0) / 2.0)))
            heuristic_events += 1

        value = sum(deltas) / max(1, len(deltas))
        value = max(0.0, min(1.0, float(value)))
        return ok_result(
            "earnings_expectation_delta",
            value,
            {
                "matched_events": len(matched),
                "scored_events": scored_events,
                "heuristic_events": heuristic_events,
                "source": "akshare_profit_forecast",
            },
        )
    except Exception as e:
        from app.domain.factors.base import FactorStatus

        return FactorResult(
            name="earnings_expectation_delta", status=FactorStatus.ERROR, reason=str(e)
        )


# 因子名称到计算函数的注册映射
REGISTRY: dict[str, object] = {
    "event_score": compute_event_score,
    "risk_flag": compute_risk_flag,
    "dragon_tiger_strength": compute_dragon_tiger_strength,
    "index_rebalance_score": compute_index_rebalance_score,
    "leader_strength": compute_leader_strength,
    "sector_breadth": compute_sector_breadth,
    "business_relevance": compute_business_relevance,
    "ths_sector_purity": compute_ths_sector_purity,
    "holder_change_signal": compute_holder_change_signal,
    "earnings_expectation_delta": compute_earnings_expectation_delta,
}
