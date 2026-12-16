"""事件/文本 provider：公告抓取、关键词分类、LLM 精判、评分冻结。

评分链路：关键词粗分 → LLM 精判（当 llm_enabled 时）→ 持久化冻结到 event_score_snapshots。
同一 event_fingerprint 只评分一次，后续从冻结快照读取。
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from app.services.data.provider_base import ProviderResult, ProviderStatus

logger = logging.getLogger("data.event_provider")


# ---------------------------------------------------------------------------
# 事件文本条目
# ---------------------------------------------------------------------------


@dataclass
class RawEventItem:
    """单条原始事件文本。"""

    event_fingerprint: str
    symbol: str
    event_type: str  # announcement_positive | announcement_negative | regulatory | index_rebalance | neutral
    raw_text: str
    source_url: str | None = None
    publish_time: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# LLM 评分结果
# ---------------------------------------------------------------------------


@dataclass
class EventScoreResult:
    """单条事件的评分结果。"""

    event_fingerprint: str
    symbol: str
    event_type: str
    score: float | None  # -1.0 ~ 1.0，None 表示未评分
    risk_flag: bool = False  # 是否触发风险标记
    llm_model: str | None = None
    llm_response: dict[str, Any] = field(default_factory=dict)
    frozen: bool = False  # 是否已持久化冻结
    scored_at: str | None = None  # ISO datetime string


# ---------------------------------------------------------------------------
# 评分冻结元信息
# ---------------------------------------------------------------------------


@dataclass
class ScoreFreezeManifest:
    """一次查询涉及的评分冻结信息。

    字段说明
    --------
    ``llm_budget`` / ``llm_truncated`` 的语义为 **事件条数**，不是 batch 数；
    单次 ``score_events`` 调用进入 LLM 批量评分的 LLM-worthy 事件不超过 ``llm_budget``，
    超出部分会按 ``_LLM_PRIORITY_ORDER`` 排序后截断（hard-block 类 ``regulatory`` 优先保住），
    超出数量记入 ``llm_truncated``；``llm_truncated_by_type`` 按 event_type 归档被截断的条数，
    便于在 qh 预算告警时定位是哪一类被挤出 LLM 窗口。
    """

    requested: int = 0
    from_cache: int = 0
    newly_scored: int = 0
    skipped: int = 0
    llm_budget: int | None = None
    llm_truncated: int = 0
    llm_truncated_by_type: dict[str, int] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 关键词分类规则
# ---------------------------------------------------------------------------
#
# 字典分两层：
#
# - v2（``event_keywords.json``，Phase c 落地）：词 → {score, risk_flag?, sub_category}，
#   同类内多档分级；例如 regulatory 下"立案调查" score=-0.95，"问询函" score=-0.4，
#   避免粗分到同一个 -0.7 档。由 ``_load_keywords_v2`` 在模块 import 时加载，
#   加载失败（文件缺失 / JSON 解析失败）自动降级到下面的 v1 列表并打 WARN。
#
# - v1（下列硬编码列表）：保留作为 v2 加载失败的兜底；``_classify_event_v2``
#   在 v2 无命中或 v2 加载失败时回退到 ``_classify_event`` (v1)。
#
# docstring "v2 已通过 event_keywords.json 接管"：这些列表不再是主要的命中路径，
# 但仍负责冷启动 / JSON 损坏场景的行为可预测性。

_REGULATORY_KEYWORDS = [
    "处罚",
    "立案",
    "问询",
    "ST",
    "风险提示",
    "退市",
    "警示",
    "违规",
    "调查",
    "监管",
    "责令",
    "整改",
    "暂停",
    "行政",
    # v2 硬闸同口径；权益变动/停牌等轻分档只在 v2，避免 JSON 损坏时被这里的固定 -0.7 误打成硬风控。
    "司法拍卖",
    "破产",
    "重整",
]

_POSITIVE_KEYWORDS = [
    "增持",
    "回购",
    "业绩预增",
    "中标",
    "合同",
    "战略合作",
    "收购",
    "并购",
    "定增",
    "利润增长",
    "营收增长",
    "分红",
    "首次覆盖",
    "上调评级",
    "买入评级",
]

_NEGATIVE_KEYWORDS = [
    "减持",
    "亏损",
    "业绩预减",
    "诉讼",
    "仲裁",
    "担保",
    "质押",
    "违约",
    "计提",
    "商誉减值",
    "下调评级",
    "离任",
]

_INDEX_REBALANCE_KEYWORDS = [
    "成分股调整",
    "调入",
    "调出",
    "指数样本",
    "纳入指数",
]


# ---------------------------------------------------------------------------
# score_method 枚举（Phase c：event 评分链路 score_method 审计）
# ---------------------------------------------------------------------------
#
# 写入 ``EventScoreResult.llm_response["score_method"]``；下游 `announcement_event` /
# `regulatory_risk_suppression` 策略从 ctx.event_scores 取出后透传到
# `StrategyResult.detail.score_method`，让 B-16 aggregator 审计字段
# `score_method_legacy_fallback_ratio` 能真实反映 LLM 链路健康度。
SCORE_METHOD_LLM = "llm"
SCORE_METHOD_LLM_DISABLED_KEYWORD = "llm_disabled_keyword"
SCORE_METHOD_LLM_BUDGET_EXCEEDED_KEYWORD = "llm_budget_exceeded_keyword"
SCORE_METHOD_LLM_CALL_FAILED_KEYWORD = "llm_call_failed_keyword"
SCORE_METHOD_KEYWORD_NEUTRAL = "keyword_neutral"


# ---------------------------------------------------------------------------
# v2 关键词字典加载（Phase c）
# ---------------------------------------------------------------------------

_EVENT_KEYWORDS_JSON_PATH = Path(__file__).resolve().parent / "event_keywords.json"


def _load_keywords_v2(
    path: Path | None = None,
) -> dict[str, dict[str, dict[str, Any]]] | None:
    """从 JSON 载入 v2 关键词字典；失败时返回 None（由上层 fallback 到 v1）。

    结构：``{category: {keyword: {"score": float, "risk_flag": bool?, "sub_category": str?}}}``
    category 合法值：regulatory | announcement_positive | announcement_negative | index_rebalance。

    本函数故意不抛异常：JSON 文件缺失、格式错误都只 WARN 日志 + 返回 None，
    以保证 ``EventDataProvider`` 在任何 JSON 损坏场景下都能启动（v1 兜底）。
    """
    target = path or _EVENT_KEYWORDS_JSON_PATH
    try:
        with target.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        logger.warning(
            "event_keywords.json 不存在，关键词分类降级为 v1 硬编码列表 | path=%s",
            target,
        )
        return None
    except Exception:
        logger.warning(
            "event_keywords.json 加载失败，关键词分类降级为 v1 硬编码列表 | path=%s",
            target,
            exc_info=True,
        )
        return None

    if not isinstance(raw, dict):
        logger.warning(
            "event_keywords.json 结构非法（root 不是 dict），降级 v1 | path=%s",
            target,
        )
        return None

    normalized: dict[str, dict[str, dict[str, Any]]] = {}
    for category in (
        "regulatory",
        "announcement_positive",
        "announcement_negative",
        "index_rebalance",
    ):
        bucket = raw.get(category)
        if not isinstance(bucket, dict):
            continue
        clean_bucket: dict[str, dict[str, Any]] = {}
        for keyword, meta in bucket.items():
            if not isinstance(keyword, str) or not keyword:
                continue
            if not isinstance(meta, dict):
                continue
            score = meta.get("score")
            if not isinstance(score, (int, float)):
                continue
            entry: dict[str, Any] = {"score": float(score)}
            if "risk_flag" in meta:
                entry["risk_flag"] = bool(meta.get("risk_flag"))
            if "sub_category" in meta and isinstance(meta.get("sub_category"), str):
                entry["sub_category"] = meta["sub_category"]
            clean_bucket[keyword] = entry
        if clean_bucket:
            normalized[category] = clean_bucket

    if not normalized:
        logger.warning("event_keywords.json 加载后无合法词，降级 v1 | path=%s", target)
        return None

    logger.info(
        "event_keywords.json v2 载入成功 | path=%s counts=%s",
        target,
        {cat: len(bucket) for cat, bucket in normalized.items()},
    )
    return normalized


_KEYWORDS_V2: dict[str, dict[str, dict[str, Any]]] | None = _load_keywords_v2()


def _classify_event_v2(
    title: str,
) -> tuple[str, float, bool, str | None] | None:
    """v2 词典分类：返回 (event_type, score, risk_flag, sub_category) 或 None（无命中）。

    同类内按词表顺序取首个命中项；优先级 regulatory > index_rebalance >
    announcement_positive/negative（与 v1 行为保持一致）。title 为空 / v2 未加载
    都返回 None，交由 v1 ``_classify_event`` 兜底。
    """
    if not _KEYWORDS_V2 or not title:
        return None

    # regulatory 最高优先
    regulatory = _KEYWORDS_V2.get("regulatory") or {}
    for kw, meta in regulatory.items():
        if kw in title:
            return (
                "regulatory",
                float(meta.get("score", -0.7)),
                bool(meta.get("risk_flag", True)),
                meta.get("sub_category"),
            )

    # 指数调仓
    index_rebal = _KEYWORDS_V2.get("index_rebalance") or {}
    for kw, meta in index_rebal.items():
        if kw in title:
            score = float(meta.get("score", 0.6))
            # 指数调仓下出现负向词（如 "剔除指数"）自然给出负 score；event_type 仍归 index_rebalance。
            return (
                "index_rebalance",
                score,
                bool(meta.get("risk_flag", False)),
                meta.get("sub_category"),
            )

    # 正向 / 负向：同时跨类扫描命中，取"最长命中词"决定方向——
    # 这避免"终止收购"同时命中正向"收购"而被粗分到正向（更长的词更具体）。
    positive = _KEYWORDS_V2.get("announcement_positive") or {}
    negative = _KEYWORDS_V2.get("announcement_negative") or {}

    pos_hits: list[tuple[str, dict[str, Any]]] = [
        (kw, meta) for kw, meta in positive.items() if kw in title
    ]
    neg_hits: list[tuple[str, dict[str, Any]]] = [
        (kw, meta) for kw, meta in negative.items() if kw in title
    ]

    if not pos_hits and not neg_hits:
        return None

    # 最长命中词胜出（跨类）：若负向命中中存在"终止收购"等长词，优先定方向为负；
    # 同长度则比 |score|（强度优先），再同则按字典插入顺序稳定选取。
    longest_pos_len = max((len(kw) for kw, _ in pos_hits), default=0)
    longest_neg_len = max((len(kw) for kw, _ in neg_hits), default=0)

    if longest_neg_len > longest_pos_len and neg_hits:
        chosen_side = "negative"
    elif longest_pos_len > longest_neg_len and pos_hits:
        chosen_side = "positive"
    else:
        # 同长：按单词强度（|score| 大者胜）
        pos_top_score = max(
            (float(meta.get("score", 0.0)) for _, meta in pos_hits), default=0.0
        )
        neg_top_score = min(
            (float(meta.get("score", 0.0)) for _, meta in neg_hits), default=0.0
        )
        if pos_top_score >= abs(neg_top_score) and pos_hits:
            chosen_side = "positive"
        elif neg_hits:
            chosen_side = "negative"
        else:
            chosen_side = "positive"

    if chosen_side == "positive":
        kw, meta = max(pos_hits, key=lambda item: float(item[1].get("score", 0.0)))
        # 多词叠加小幅增益：每多一个正向命中 + 0.05，封顶 0.9。
        boost = 0.05 * max(0, len(pos_hits) - 1)
        score = min(0.9, float(meta.get("score", 0.5)) + boost)
        return (
            "announcement_positive",
            score,
            bool(meta.get("risk_flag", False)),
            meta.get("sub_category"),
        )

    # negative
    kw, meta = min(neg_hits, key=lambda item: float(item[1].get("score", 0.0)))
    boost = -0.05 * max(0, len(neg_hits) - 1)
    score = max(-0.95, float(meta.get("score", -0.5)) + boost)
    return (
        "announcement_negative",
        score,
        bool(meta.get("risk_flag", len(neg_hits) >= 2)),
        meta.get("sub_category"),
    )


# ---------------------------------------------------------------------------
# LLM 预算优先级（差距报告 3.10 止血 / Phase B-18）
# ---------------------------------------------------------------------------
# 当 ``score_events`` 的 LLM-worthy 候选超过 ``llm_call_budget_per_run`` 时，按下列顺序
# 保留候选，保住硬阻断 / 风控语义最强的 regulatory 优先进入 LLM：
#   1. regulatory                —— `regulatory_risk_suppression` 的第一闸，绝不能被挤出
#   2. announcement_negative     —— 潜在 avoid 语义，影响 exit 判断
#   3. announcement_positive     —— hunt 语义
#   4. index_rebalance           —— 当前 experimental（降级）；最低优先
# 未知 event_type 视为 4 级，向后新增类型时在此表追加即可。
_LLM_PRIORITY_ORDER: tuple[str, ...] = (
    "regulatory",
    "announcement_negative",
    "announcement_positive",
    "index_rebalance",
)


def _llm_priority_rank(event_type: str) -> int:
    """返回 event_type 在 LLM 预算分配中的优先级序号（越小越优先）。"""
    try:
        return _LLM_PRIORITY_ORDER.index(event_type)
    except ValueError:
        return len(_LLM_PRIORITY_ORDER)


def _normalize_event_title(title: str) -> str:
    """公告标题同义归一化，提升 v2 关键词命中率。

    设计原则：
    - 只做语义同义/近似同义的替换，不改变方向；
    - 避免把语义不同的概念映射到同一词（例：不把"现金管理"映射到"回购"，
      两者虽然都涉及资金，但一个是日常资金管理、一个是股票回购，方向和强度都不同）；
    - v2 词表已直接覆盖大部分变体（利润分配、权益分派、批准通知书、获批文、共同投资等），
      归一化主要服务于 v1 兜底路径和未来词表精简。
    """
    if not title:
        return title
    normalized = title
    replacements = [
        ("利润分配", "分红"),
        ("权益分派", "分红"),
        ("批准通知书", "获批"),
        ("获批文", "获批"),
        ("共同投资", "战略合作"),
    ]
    for old, new in replacements:
        if old in normalized:
            normalized = normalized.replace(old, new)
    return normalized


def _classify_event(title: str) -> tuple[str, float, bool]:
    """基于关键词分类事件，返回 (event_type, score, risk_flag)。

    优先走 v2 字典（``event_keywords.json``）；v2 无加载 / 无命中时回落到本函数
    的 v1 硬编码列表，保证 JSON 损坏或词未覆盖时仍有兜底。v2 返回 4 元组
    （含 sub_category）时这里只取前三元以兼容调用方。"""
    title = _normalize_event_title(title)
    v2_hit = _classify_event_v2(title)
    if v2_hit is not None:
        event_type, score, risk_flag, _sub = v2_hit
        return event_type, score, risk_flag

    # v1 兜底：以下硬编码路径保留以应对 v2 加载失败的极端场景。
    # 优先检查监管风险
    for kw in _REGULATORY_KEYWORDS:
        if kw in title:
            return "regulatory", -0.7, True

    # 指数调仓
    for kw in _INDEX_REBALANCE_KEYWORDS:
        if kw in title:
            return "index_rebalance", 0.6, False

    # 正面/负面
    pos_count = sum(1 for kw in _POSITIVE_KEYWORDS if kw in title)
    neg_count = sum(1 for kw in _NEGATIVE_KEYWORDS if kw in title)

    if pos_count > neg_count:
        score = min(0.8, 0.4 + 0.15 * pos_count)
        return "announcement_positive", score, False
    if neg_count > pos_count:
        score = max(-0.8, -0.4 - 0.15 * neg_count)
        return "announcement_negative", score, neg_count >= 2
    if pos_count > 0 and neg_count > 0:
        return "neutral", 0.0, False

    return "neutral", 0.0, False


def _make_fingerprint(symbol: str, title: str, date: str) -> str:
    raw = f"{symbol}|{title}|{date}"
    return hashlib.md5(raw.encode()).hexdigest()


# 指数代码 → 展示名（用于 raw_text 关键词命中与可读原因）
_INDEX_CODE_LABELS: dict[str, str] = {
    "000016": "上证50",
    "000300": "沪深300",
    "000905": "中证500",
    "000852": "中证1000",
    "399006": "创业板指",
    "000688": "科创50",
}

# 镜像调仓事件的确定性评分（与 event_keywords.json index_rebalance 词表对齐）
# add → 正分：映射后 index_rebalance_score ≥ 0.5 可触发买入
# remove → 负分：映射后 score < 0.5，不得误触发买入
_INDEX_REBALANCE_ACTION_SCORE: dict[str, float] = {
    "add": 0.7,
    "remove": -0.55,
}

SCORE_METHOD_INDEX_CONSTITUENT_MIRROR = "index_constituent_mirror"
# 权重分位增强（plan §6.2）：add/remove 基线 + 当月权重横截面分位 bonus。
SCORE_METHOD_INDEX_WEIGHT_BONUS = "index_constituent_mirror_weight_bonus"
# 权重分位有效样本下限（低于该样本数回落基线，避免少数权重样本噪声）
_INDEX_WEIGHT_BONUS_MIN_SAMPLES = 30


def _index_label(index_code: str) -> str:
    code = str(index_code or "").strip()
    label = _INDEX_CODE_LABELS.get(code)
    if label:
        return f"{label}({code})"
    return code or "未知指数"


def _pick_first_row_value(row: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in row:
            value = row.get(key)
            if value is None:
                continue
            text = str(value).strip()
            if text and text.lower() not in {"none", "nan", "nat", "-", "--"}:
                return value
    return None


def _normalize_symbol_text(value: Any) -> str | None:
    if value is None:
        return None
    text = "".join(ch for ch in str(value).strip() if ch.isdigit())
    if not text:
        return None
    if len(text) > 6:
        text = text[-6:]
    return text.zfill(6)


# ---------------------------------------------------------------------------
# EventProvider 实现
# ---------------------------------------------------------------------------


class EventDataProvider:
    """事件数据 provider：巨潮 API 首选 + AkShare 降级 + LLM 精判 + 评分冻结。"""

    provider_name = "event_provider"

    def __init__(self) -> None:
        self._cninfo = None
        self._akshare = None
        self._llm_scorer = None
        self._szse = None
        self._sse = None

    def _get_cninfo(self):
        if self._cninfo is None:
            from app.services.data.cninfo_provider import CninfoProvider

            self._cninfo = CninfoProvider()
        return self._cninfo

    def _get_szse(self):
        # 懒加载单例：SzseAnnouncementProvider 的熔断器与缓存均为实例级，
        # 必须复用同一实例才能跨调用累计失败计数 / 命中缓存。
        if self._szse is None:
            from app.services.data.szse_announcement_provider import (
                SzseAnnouncementProvider,
            )

            self._szse = SzseAnnouncementProvider()
        return self._szse

    def _get_sse(self):
        if self._sse is None:
            from app.services.data.sse_announcement_provider import (
                SseAnnouncementProvider,
            )

            self._sse = SseAnnouncementProvider()
        return self._sse

    def _get_akshare(self):
        if self._akshare is None:
            from app.services.data.akshare_provider import AkshareProvider

            self._akshare = AkshareProvider()
        return self._akshare

    def _get_llm_scorer(self):
        if self._llm_scorer is None:
            from app.services.data.llm_scorer import LLMEventScorer

            self._llm_scorer = LLMEventScorer()
        return self._llm_scorer

    @staticmethod
    def _build_business_context_text(business_data: dict[str, Any] | None) -> str:
        if not business_data:
            return ""
        parts: list[str] = []
        for key in ("主营业务", "产品类型", "产品名称", "经营范围"):
            value = business_data.get(key)
            if value is None:
                continue
            text = str(value).strip()
            if text:
                parts.append(f"{key}:{text}")
        return "；".join(parts)

    def _get_symbol_business_context(self, symbol: str) -> str:
        try:
            akshare = self._get_akshare()
            result = akshare.security_master.get_stock_business_info(symbol)
            if result.available and isinstance(result.data, dict):
                return self._build_business_context_text(result.data)
        except Exception:
            logger.debug("主营业务上下文获取失败 | symbol=%s", symbol, exc_info=True)
        return ""

    @staticmethod
    def _build_scoring_text(raw_text: str, business_context: str) -> str:
        if not business_context:
            return raw_text
        return f"{raw_text}\n公司主营信息: {business_context}"

    @staticmethod
    def _row_to_text(
        row: dict[str, Any], ordered_keys: tuple[str, ...], fallback: str
    ) -> str:
        parts: list[str] = []
        for key in ordered_keys:
            value = _pick_first_row_value(row, (key,))
            if value is None:
                continue
            parts.append(f"{key}:{str(value).strip()}")
        if parts:
            return "；".join(parts)
        return fallback

    def _append_df_events(
        self,
        events: list[RawEventItem],
        df: Any,
        trade_date: str,
        source: str,
        text_builder,
        default_symbol: str | None = None,
        symbol_required: bool = True,
    ) -> None:
        if df is None or getattr(df, "empty", True):
            return
        for _, row_series in df.iterrows():
            row = row_series.to_dict()
            row_symbol = _normalize_symbol_text(
                _pick_first_row_value(
                    row, ("代码", "股票代码", "证券代码", "code", "symbol", "sec_code")
                )
            )
            event_symbol = row_symbol or (
                _normalize_symbol_text(default_symbol) if default_symbol else None
            )
            if symbol_required and not event_symbol:
                continue
            raw_text = text_builder(row)
            event_type, _, _ = _classify_event(raw_text)
            fp = _make_fingerprint(event_symbol or "MARKET", raw_text, trade_date)
            extra: dict[str, Any] = {"source": source}
            if row_symbol is None:
                extra["market_level"] = True
            events.append(
                RawEventItem(
                    event_fingerprint=fp,
                    symbol=event_symbol or "MARKET",
                    event_type=event_type,
                    raw_text=raw_text,
                    publish_time=trade_date,
                    extra=extra,
                )
            )

    # ------------------------------------------------------------------
    # 评分冻结：读
    # ------------------------------------------------------------------

    @staticmethod
    def _load_frozen_scores(fingerprints: list[str]) -> dict[str, EventScoreResult]:
        """从 event_score_snapshots 表批量加载已冻结评分。"""
        if not fingerprints:
            return {}
        try:
            from app.db.engine import SessionLocal
            from app.db.models import EventScoreSnapshot

            db = SessionLocal()
            try:
                rows = (
                    db.query(EventScoreSnapshot)
                    .filter(
                        EventScoreSnapshot.event_fingerprint.in_(fingerprints),
                        EventScoreSnapshot.frozen.is_(True),
                    )
                    .all()
                )
                result: dict[str, EventScoreResult] = {}
                for row in rows:
                    result[row.event_fingerprint] = EventScoreResult(
                        event_fingerprint=row.event_fingerprint,
                        symbol=row.symbol,
                        event_type=row.event_type,
                        score=row.score,
                        risk_flag=bool(row.llm_response.get("risk_flag", False)),
                        llm_model=row.llm_model,
                        llm_response=row.llm_response,
                        frozen=True,
                        scored_at=row.scored_at.isoformat() if row.scored_at else None,
                    )
                return result
            finally:
                db.close()
        except Exception:
            logger.debug("冻结评分加载失败", exc_info=True)
            return {}

    # ------------------------------------------------------------------
    # 评分冻结：写（批量）
    # ------------------------------------------------------------------

    @staticmethod
    def _persist_scores_batch(
        score_results: list[tuple[EventScoreResult, str]],
        context_type: str | None = None,
        context_id: int | None = None,
    ) -> set[str]:
        """批量将评分结果持久化到 event_score_snapshots 表（单次事务）。"""
        if not score_results:
            return set()
        try:
            from app.db.engine import SessionLocal
            from app.db.models import EventScoreSnapshot
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            db = SessionLocal()
            try:
                deduped_results: dict[str, tuple[EventScoreResult, str]] = {}
                for score_result, raw_text in score_results:
                    deduped_results[score_result.event_fingerprint] = (
                        score_result,
                        raw_text,
                    )

                fps = list(deduped_results.keys())
                payloads = []
                for score_result, raw_text in deduped_results.values():
                    payloads.append(
                        {
                            "context_type": context_type,
                            "context_id": context_id,
                            "event_fingerprint": score_result.event_fingerprint,
                            "symbol": score_result.symbol,
                            "event_type": score_result.event_type,
                            "raw_text": raw_text,
                            "score": score_result.score,
                            "llm_model": score_result.llm_model,
                            "llm_response": {
                                **(score_result.llm_response or {}),
                                "risk_flag": score_result.risk_flag,
                            },
                            "frozen": True,
                        }
                    )

                if payloads:
                    stmt = pg_insert(EventScoreSnapshot).values(payloads)
                    stmt = stmt.on_conflict_do_nothing(
                        index_elements=["event_fingerprint"],
                    )
                    db.execute(stmt)
                    db.commit()

                frozen_fps = set(
                    row[0]
                    for row in db.query(EventScoreSnapshot.event_fingerprint)
                    .filter(
                        EventScoreSnapshot.event_fingerprint.in_(fps),
                        EventScoreSnapshot.frozen.is_(True),
                    )
                    .all()
                )
                return frozen_fps
            except Exception:
                db.rollback()
                logger.debug("批量评分持久化失败", exc_info=True)
                return set()
            finally:
                db.close()
        except Exception:
            logger.debug("批量评分持久化异常", exc_info=True)
            return set()

    # ------------------------------------------------------------------
    # 事件抓取
    # ------------------------------------------------------------------

    def fetch_events(
        self,
        symbol: str,
        trade_date: str,
    ) -> ProviderResult:
        """抓取指定标的当日事件列表，转为 RawEventItem。"""
        events: list[RawEventItem] = []
        query_info = {
            "provider": self.provider_name,
            "symbol": symbol,
            "trade_date": trade_date,
        }

        # 首选：巨潮 API
        try:
            cninfo = self._get_cninfo()
            result = cninfo.query_announcements(
                symbol=symbol,
                start_date=trade_date,
                end_date=trade_date,
                page_size=20,
            )
            if result.available and result.data:
                for ann in result.data:
                    event_type, _, _ = _classify_event(ann.title)
                    fp = _make_fingerprint(ann.sec_code, ann.title, trade_date)
                    events.append(
                        RawEventItem(
                            event_fingerprint=fp,
                            symbol=ann.sec_code.zfill(6),
                            event_type=event_type,
                            raw_text=ann.title,
                            source_url=ann.pdf_url,
                            publish_time=ann.announcement_time,
                            extra={
                                "source": "cninfo",
                                "announcement_id": ann.announcement_id,
                            },
                        )
                    )
        except Exception:
            logger.debug("巨潮公告获取失败，降级到 AkShare", exc_info=True)

        # 降级：AkShare
        if not events:
            try:
                akshare = self._get_akshare()
                result = akshare.market_flow.get_announcements(
                    symbol, trade_date, trade_date
                )
                if (
                    result.available
                    and result.data is not None
                    and not result.data.empty
                ):
                    df = result.data
                    title_col = None
                    for col in df.columns:
                        if "标题" in str(col) or "title" in str(col).lower():
                            title_col = col
                            break
                    if title_col is None and len(df.columns) >= 2:
                        title_col = df.columns[1]
                    if title_col is not None:
                        for _, row in df.iterrows():
                            title = str(row[title_col]).strip()
                            if not title:
                                continue
                            event_type, _, _ = _classify_event(title)
                            fp = _make_fingerprint(symbol, title, trade_date)
                            events.append(
                                RawEventItem(
                                    event_fingerprint=fp,
                                    symbol=str(symbol).zfill(6),
                                    event_type=event_type,
                                    raw_text=title,
                                    publish_time=trade_date,
                                    extra={"source": "akshare"},
                                )
                            )
            except Exception:
                logger.debug("AkShare 公告获取也失败", exc_info=True)

        if not events:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data=[],
                query_info=query_info,
                degrade_reason=f"标的 {symbol} 在 {trade_date} 无公告数据",
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data=events,
            query_info={**query_info, "count": len(events)},
        )

    def fetch_market_events(
        self,
        trade_date: str,
        page_size: int = 30,
        max_pages: int | None = None,
        target_symbols: set[str] | None = None,
        *,
        intraday: bool = False,
    ) -> ProviderResult:
        """抓取全市场当日公告事件（不限定标的）。

        ``page_size`` 默认 30 —— 巨潮服务端 **无视客户端 pageSize**，固定每页 ~30 条
        （qh 实测：传 50 也只返回 30；差距报告 3.10 已确认）。保留参数仅为向后兼容 /
        未来接口升级，不要依赖它对请求量作精确控制。

        ``max_pages`` 控制单 column 翻页上限；None 时取 settings.event_market_max_pages。
        巨潮 POST API 在 ``totalRecordNum=15381`` 级别的大 seDate 下会在第 24~62 页前后
        返回非 JSON / 5xx（qh 实测），``_query_column`` 遇到异常即停止并保留已得结果。

        ``target_symbols`` 非空时在 RawEventItem 转换前按 6 位代码过滤，避免后续
        score_events 浪费 LLM 调用在不参与 evaluate 的标的上。

        CnInfo szse 列失败 / DEGRADED / 分页截断时触发深交所 SZSE annList 补充源，
        按 event_fingerprint 去重。盘中只消费当前深交所快照，不等补页完成。
        """
        from app.core.config import settings

        effective_max_pages = (
            int(max_pages)
            if max_pages is not None
            else int(settings.event_market_max_pages)
        )
        normalized_targets: set[str] | None = None
        if target_symbols:
            normalized_targets = {str(s).strip().zfill(6) for s in target_symbols if s}
            if not normalized_targets:
                normalized_targets = None

        query_info = {
            "provider": self.provider_name,
            "trade_date": trade_date,
            "scope": "market",
            "max_pages": effective_max_pages,
            "target_symbol_count": len(normalized_targets) if normalized_targets else 0,
        }

        cninfo_status: ProviderStatus | None = None
        cninfo_query_info: dict[str, Any] = {}
        cninfo_events: list[RawEventItem] = []
        szse_supplement_triggered = False
        szse_supplement_count = 0

        seen_announcements: set[str] = set()

        def append_items(items, source):
            for ann in items:
                code6 = ann.sec_code.zfill(6)
                if normalized_targets is not None and code6 not in normalized_targets:
                    continue
                fp = _make_fingerprint(ann.sec_code, ann.title, trade_date)
                if fp in seen_announcements:
                    continue
                event_type, _, _ = _classify_event(ann.title)
                cninfo_events.append(
                    RawEventItem(
                        event_fingerprint=fp,
                        symbol=code6,
                        event_type=event_type,
                        raw_text=ann.title,
                        source_url=ann.pdf_url,
                        publish_time=ann.announcement_time,
                        extra={
                            "source": source,
                            "announcement_id": ann.announcement_id,
                        },
                    )
                )
                seen_announcements.add(fp)

        try:
            cninfo = self._get_cninfo()
            result = cninfo.query_announcements(
                symbol=None,
                start_date=trade_date,
                end_date=trade_date,
                page_size=page_size,
                max_pages=effective_max_pages,
            )
            cninfo_status = result.status
            cninfo_query_info = result.query_info or {}

            if result.available and result.data:
                append_items(result.data, "cninfo")
        except Exception:
            logger.debug("巨潮全市场公告获取失败", exc_info=True)
            cninfo_status = None
            # 抓到终页但事件转换中断，不能把未转换的标的当作已查无公告。
            cninfo_query_info = {**cninfo_query_info, "complete_columns": []}

        # 判定是否需要 SZSE 补充深市公告
        need_szse = self._should_trigger_szse_supplement(
            cninfo_status, cninfo_query_info, effective_max_pages
        )

        # 目标集非空且无深市标的（0/3 开头）时，SZSE 只覆盖深市，补充必然为空，
        # 直接短路避免无谓网络请求。
        if (
            need_szse
            and normalized_targets is not None
            and not any(code[:1] in ("0", "3") for code in normalized_targets)
        ):
            need_szse = False

        complete_columns = set(cninfo_query_info.get("complete_columns", []))
        if need_szse:
            szse_supplement_triggered = True
            try:
                if intraday:
                    from app.services.data.szse_announcement_provider import (
                        intraday_szse,
                    )

                    szse_rows, witness = intraday_szse.query_intraday(
                        trade_date, normalized_targets
                    )
                    query_info["szse_supplement"] = witness
                    szse_complete = witness["complete"]
                else:
                    szse_rows, szse_complete = self._get_szse().query_with_coverage(
                        trade_date, normalized_targets
                    )
                if szse_rows:
                    # 构建已有指纹集合，按指纹去重
                    existing_fps = {e.event_fingerprint for e in cninfo_events}
                    for row in szse_rows:
                        fp = row.get("event_fingerprint")
                        if not fp or fp in existing_fps:
                            continue
                        existing_fps.add(fp)
                        cninfo_events.append(
                            RawEventItem(
                                event_fingerprint=fp,
                                symbol=row["symbol"],
                                event_type=row.get("event_type", "neutral"),
                                raw_text=row["raw_text"],
                                source_url=row.get("source_url"),
                                publish_time=row.get("publish_time"),
                                extra=row.get("extra", {"source": "szse"}),
                            )
                        )
                    szse_supplement_count = len(
                        [e for e in cninfo_events if e.extra.get("source") == "szse"]
                    )
                    logger.info(
                        "SZSE 公告合并 | trade_date=%s complete=%s supplement=%d total=%d",
                        trade_date,
                        szse_complete,
                        szse_supplement_count,
                        len(cninfo_events),
                    )
                if szse_complete:
                    complete_columns.add("szse")
            except Exception as exc:
                query_info["szse_supplement"] = {
                    "complete": False,
                    "reason": type(exc).__name__,
                }
                logger.warning("SZSE 公告补充失败 | date=%s", trade_date, exc_info=True)

        sse_added = 0
        if "sse" not in complete_columns and (
            normalized_targets is None
            or any(s.startswith("6") for s in normalized_targets)
        ):
            before = len(cninfo_events)
            try:
                items, witness = self._get_sse().fetch(trade_date)
                append_items(items, "sse")
                query_info["sse_supplement"] = dict(witness)
                if witness.get("complete") is True:
                    complete_columns.add("sse")
            except Exception as exc:
                query_info["sse_supplement"] = {
                    "complete": False,
                    "reason": type(exc).__name__,
                }
                logger.warning(
                    "上交所公告补充未完成 | date=%s", trade_date, exc_info=True
                )
            sse_added = len(cninfo_events) - before
        query_info["sse_supplement_count"] = sse_added
        query_info["covered_markets"] = sorted(complete_columns)
        confirmed_targets = {
            s
            for s in normalized_targets or ()
            if (s.startswith(("0", "3")) and "szse" in complete_columns)
            or (s.startswith("6") and "sse" in complete_columns)
        }
        query_info["coverage_complete_symbols"] = sorted(confirmed_targets)
        if cninfo_events or (
            normalized_targets and normalized_targets == confirmed_targets
        ):
            # 状态以数据质量为准，而非"是否触发过 SZSE"：CnInfo OK 且 SZSE 实际未补入
            # 任何新公告（count==0）时仍视为 OK，避免触发即降级造成的状态噪声；
            # 仅当 CnInfo 本身非 OK，或 SZSE 真实补入了 CnInfo 缺失的公告时才标 DEGRADED。
            return ProviderResult(
                status=(
                    ProviderStatus.OK
                    if cninfo_status == ProviderStatus.OK
                    and szse_supplement_count == 0
                    and sse_added == 0
                    else ProviderStatus.DEGRADED
                ),
                data=cninfo_events,
                query_info={
                    **query_info,
                    **cninfo_query_info,
                    "count": len(cninfo_events),
                    "szse_supplement_triggered": szse_supplement_triggered,
                    "szse_supplement_count": szse_supplement_count,
                    "pages_fetched": cninfo_query_info.get("pages_fetched"),
                },
            )

        return ProviderResult(
            status=ProviderStatus.MISSING_DATA,
            data=[],
            query_info={
                **query_info,
                **cninfo_query_info,
                "szse_supplement_triggered": szse_supplement_triggered,
            },
            degrade_reason=f"{trade_date} 全市场公告获取失败",
        )

    # ------------------------------------------------------------------
    # 指数调仓镜像事件 → RawEventItem + 确定性 EventScoreResult
    # ------------------------------------------------------------------

    @staticmethod
    def _index_rebalance_raw_text(
        *,
        action: str,
        index_code: str,
        effective_date: str | None,
    ) -> str:
        label = _index_label(index_code)
        eff = effective_date or ""
        if action == "add":
            # 命中 event_keywords.json「成分股调入」(+0.7)，保证关键词回落路径方向正确
            return f"成分股调入 {label} 生效日{eff}".strip()
        # remove：命中「成分股调出」(-0.55)
        return f"成分股调出 {label} 生效日{eff}".strip()

    @staticmethod
    def _weight_percentile(weights: dict[str, float], symbol: str) -> float | None:
        """当月指数权重横截面分位（0~1，保守取下界 rank）。

        样本 <30 或无该 symbol 权重 → None（回落基线，plan §6.2）。
        """
        if (
            not weights
            or symbol not in weights
            or len(weights) < _INDEX_WEIGHT_BONUS_MIN_SAMPLES
        ):
            return None
        value = weights[symbol]
        rank = sum(1 for w in weights.values() if w < value)
        n = len(weights)
        return (rank / (n - 1)) if n > 1 else 0.5

    @classmethod
    def _row_to_index_rebalance_item(
        cls,
        row: dict[str, Any],
        *,
        weight_pct: float | None = None,
    ) -> tuple[RawEventItem, EventScoreResult] | None:
        symbol = _normalize_symbol_text(row.get("symbol"))
        action = str(row.get("action") or "").strip().lower()
        if not symbol or action not in _INDEX_REBALANCE_ACTION_SCORE:
            return None
        index_code = str(row.get("index_code") or "").strip()
        effective_date = row.get("effective_date")
        eff_str = str(effective_date) if effective_date else ""
        raw_text = cls._index_rebalance_raw_text(
            action=action,
            index_code=index_code,
            effective_date=eff_str or None,
        )
        # fingerprint 含 index_code+action+effective_date，同日多指数不碰撞
        fp = _make_fingerprint(
            symbol,
            f"index_rebalance|{index_code}|{action}|{eff_str}",
            eff_str or "unknown",
        )
        # 权重分位增强（plan §6.2）：add = 0.70 + 0.10×weight_pct；
        # remove = -0.55 - 0.10×weight_pct；权重缺失/样本不足回落基线。
        base = float(_INDEX_REBALANCE_ACTION_SCORE[action])
        if weight_pct is not None:
            weight_pct = max(0.0, min(1.0, float(weight_pct)))
            score = (
                base + 0.10 * weight_pct
                if action == "add"
                else base - 0.10 * weight_pct
            )
            score = round(score, 4)
            score_method = SCORE_METHOD_INDEX_WEIGHT_BONUS
        else:
            score = base
            score_method = SCORE_METHOD_INDEX_CONSTITUENT_MIRROR
        event = RawEventItem(
            event_fingerprint=fp,
            symbol=symbol,
            event_type="index_rebalance",
            raw_text=raw_text,
            publish_time=eff_str or None,
            extra={
                "source": str(row.get("source") or "stockdb_mcp_index"),
                "index_code": index_code,
                "action": action,
                "prev_date": row.get("prev_date"),
                "effective_date": eff_str or None,
                "weight_pct": weight_pct,
                "score_method": score_method,
            },
        )
        score_result = EventScoreResult(
            event_fingerprint=fp,
            symbol=symbol,
            event_type="index_rebalance",
            score=score,
            risk_flag=False,
            llm_model="index_constituent_mirror_v1",
            llm_response={
                "method": score_method,
                "score_method": score_method,
                "action": action,
                "index_code": index_code,
                "weight_pct": weight_pct,
            },
            frozen=False,
            scored_at=datetime.now(timezone.utc).isoformat(),
        )
        return event, score_result

    def load_index_rebalance_events(
        self,
        trade_date: str,
        *,
        symbols: Iterable[str] | None = None,
        lookback_days: int = 10,
        lookforward_days: int = 0,
    ) -> tuple[list[RawEventItem], dict[str, EventScoreResult]]:
        """从 index_constituent_events 镜像表加载调仓事件并转为事件链路契约。

        返回 ``(events, scores)``：
        - event_type 固定 ``index_rebalance``
        - add 基线分 = +0.7，remove 基线分 = -0.55（与关键词表对齐）
        - 当月权重横截面分位可用时加 bonus（plan §6.2）：
          add = 0.70 + 0.10×weight_pct；remove = -0.55 - 0.10×weight_pct；
          权重缺失/样本 <30 回落基线（``score_method=index_constituent_mirror``）
        - 不走 LLM；``score_method=index_constituent_mirror(_weight_bonus)``
        - 默认窗口 lookback=10d / lookforward=0（禁未来事件）
        """
        try:
            td = date.fromisoformat(str(trade_date)[:10])
        except ValueError:
            logger.debug(
                "load_index_rebalance_events 日期非法 | trade_date=%s", trade_date
            )
            return [], {}

        try:
            from app.services.data.stockdb_mcp_mirror_store import (
                load_index_constituent_events,
                load_index_weights_for_dates,
                to_date,
            )

            rows = load_index_constituent_events(
                trade_date=td,
                symbols=symbols,
                lookback_days=lookback_days,
                lookforward_days=lookforward_days,
            )
        except Exception:
            logger.debug(
                "load_index_rebalance_events 读取镜像失败 | trade_date=%s",
                trade_date,
                exc_info=True,
            )
            return [], {}

        events: list[RawEventItem] = []
        scores: dict[str, EventScoreResult] = {}
        # 权重分位缓存：同一 (index_code, effective_date) 只查一次当月权重快照
        weight_cache: dict[tuple[str, str], dict[str, float]] = {}
        for row in rows:
            weight_pct: float | None = None
            try:
                index_code = str(row.get("index_code") or "").strip()
                eff = to_date(row.get("effective_date"))
                if index_code and eff is not None:
                    cache_key = (index_code, eff.isoformat())
                    if cache_key not in weight_cache:
                        weights = load_index_weights_for_dates(index_code, [eff]).get(
                            eff, {}
                        )
                        weight_cache[cache_key] = weights
                    weights = weight_cache[cache_key]
                    symbol = _normalize_symbol_text(row.get("symbol"))
                    if symbol:
                        weight_pct = self._weight_percentile(weights, symbol)
            except Exception:
                logger.debug("指数权重分位计算失败", exc_info=True)
                weight_pct = None
            converted = self._row_to_index_rebalance_item(row, weight_pct=weight_pct)
            if converted is None:
                continue
            event, score_result = converted
            if event.event_fingerprint in scores:
                continue
            events.append(event)
            scores[event.event_fingerprint] = score_result
        return events, scores

    @staticmethod
    def _financial_float(value: Any) -> float | None:
        try:
            if value is None or str(value).strip() == "":
                return None
            return float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _financial_date(value: Any) -> date | None:
        if value is None:
            return None
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            return None

    @classmethod
    def _score_performance_forecast_group(
        cls, rows: list[dict[str, Any]]
    ) -> tuple[float, dict[str, Any]]:
        baselines = {
            "扭亏": 0.75,
            "预增": 0.65,
            "略增": 0.50,
            "减亏": 0.45,
            "续盈": 0.35,
            "略减": -0.45,
            "预减": -0.60,
            "续亏": -0.70,
            "首亏": -0.80,
            "增亏": -0.80,
        }
        weights = {
            "归母净利润": 1.0,
            "归属于上市公司股东的净利润": 1.0,
            "扣非净利润": 0.9,
            "扣除非经常性损益后的净利润": 0.9,
            "营业收入": 0.6,
        }
        chosen: dict[str, dict[str, Any]] = {}
        ordered_rows = sorted(
            rows,
            key=lambda item: (
                str(item.get("predict_finance_code") or ""),
                str(item.get("predict_finance") or ""),
            ),
        )
        for row in sorted(
            ordered_rows,
            key=lambda item: str(item.get("notice_date") or ""),
            reverse=True,
        ):
            key = str(
                row.get("predict_finance_code") or row.get("predict_finance") or "other"
            )
            chosen.setdefault(key, row)
        metric_scores: list[float] = []
        metric_weights: list[float] = []
        ratios: dict[str, float | None] = {}
        predict_types: list[str] = []
        for key, row in chosen.items():
            base = float(baselines.get(str(row.get("predict_type") or ""), 0.0))
            lo = cls._financial_float(row.get("predict_ratio_lower"))
            hi = cls._financial_float(row.get("predict_ratio_upper"))
            ratio = (
                (lo + hi) / 2
                if lo is not None and hi is not None
                else (lo if lo is not None else hi)
            )
            ratios[key] = ratio
            bonus = (
                0.0
                if ratio is None or base == 0
                else (
                    0.15
                    if abs(ratio) >= 100
                    else 0.10
                    if abs(ratio) >= 50
                    else 0.05
                    if abs(ratio) >= 20
                    else 0.0
                )
            )
            metric_scores.append(
                max(-1.0, min(1.0, base + (bonus if base > 0 else -bonus)))
            )
            name = str(row.get("predict_finance") or "")
            metric_weights.append(
                next(
                    (weight for label, weight in weights.items() if label in name), 0.5
                )
            )
            predict_types.append(str(row.get("predict_type") or "未知"))
        aggregate = (
            sum(score * weight for score, weight in zip(metric_scores, metric_weights))
            / sum(metric_weights)
            if metric_weights
            else 0.0
        )
        metric_payload = [
            {
                "predict_finance_code": key,
                "predict_finance": chosen[key].get("predict_finance"),
                "predict_type": chosen[key].get("predict_type"),
                "predict_ratio_lower": chosen[key].get("predict_ratio_lower"),
                "predict_ratio_upper": chosen[key].get("predict_ratio_upper"),
            }
            for key in sorted(chosen)
        ]
        return max(-1.0, min(1.0, aggregate)), {
            "metric_count": len(metric_scores),
            "metric_scores": metric_scores,
            "metric_weights": metric_weights,
            "predict_types": predict_types,
            "ratio_mid_by_metric": ratios,
            "metric_payload": metric_payload,
        }

    @classmethod
    def _score_report_appointment_row(
        cls,
        row: dict[str, Any],
        trading_calendar: set[str],
        *,
        calendar_start: str,
        calendar_end: str,
        calendar_source: str,
    ) -> tuple[float, dict[str, Any]]:
        def td_between(start_value: Any, end_value: Any) -> int:
            start, end = (
                cls._financial_date(start_value),
                cls._financial_date(end_value),
            )
            if start is None or end is None:
                raise ValueError("RA 日期字段无效")
            if start == end:
                return 0
            if not trading_calendar:
                raise ValueError("RA 交易日历不可用")
            if (
                str(min(start, end))[:10] < calendar_start
                or str(max(start, end))[:10] > calendar_end
            ):
                raise ValueError("RA 交易日历覆盖不足")
            sign = 1 if end > start else -1
            lo, hi = (start, end) if sign > 0 else (end, start)
            return sign * sum(
                1 for day in trading_calendar if lo < cls._financial_date(day) <= hi
            )

        first = row.get("first_appoint_date")
        effective = row.get("effective_appoint_date") or first
        actual = row.get("actual_publish_date")
        change_td = td_between(first, effective)
        appointment_score = (
            0.0
            if change_td == 0
            else (
                min(0.25, 0.05 + 0.03 * abs(change_td))
                if change_td < 0
                else -min(0.40, 0.10 + 0.04 * change_td)
            )
        )
        publish_td = (
            td_between(effective, actual)
            if row.get("is_publish") in (1, "1", True) and actual
            else 0
        )
        if row.get("is_publish") in (1, "1", True):
            actual_score = (
                0.10
                if publish_td == 0
                else (
                    min(0.20, 0.05 + 0.03 * abs(publish_td))
                    if publish_td < 0
                    else -min(0.50, 0.15 + 0.05 * publish_td)
                )
            )
            score = actual_score
        else:
            actual_score = None
            score = appointment_score
        return max(-0.5, min(0.5, score)), {
            "change_trading_days": change_td,
            "publish_trading_days": publish_td,
            "appointment_score": appointment_score,
            "actual_publish_score": actual_score,
            "aggregate_score": score,
            "calendar_source": calendar_source,
            "calendar_start": calendar_start,
            "calendar_end": calendar_end,
        }

    def merge_eastmoney_financial_events(
        self,
        events: list[RawEventItem],
        scores: dict[str, EventScoreResult],
        trade_date: str,
        *,
        symbols: set[str] | None = None,
        session: Any | None = None,
    ) -> tuple[list[RawEventItem], dict[str, EventScoreResult]]:
        """日级批量加载 PF/RA，确定性评分并以冻结快照读回结果注入。"""
        if symbols is not None and not symbols:
            return events, scores
        target_symbols = {str(s).strip().zfill(6) for s in symbols or ()}
        counters: dict[str, int] = {}
        calendar_verdict: dict[str, Any] = {
            "status": "not_attempted",
            "source": None,
            "actual_min_date": None,
            "actual_max_date": None,
            "coverage_complete": False,
            "calendar_source": None,
            "gm_status": None,
            "gm_error": None,
            "gm_query": None,
            "gm_attempts": [],
            "fallback_from": None,
        }

        def count(key: str, value: int = 1) -> None:
            counters[key] = counters.get(key, 0) + value

        try:
            td = date.fromisoformat(trade_date)
            pf = self._get_akshare().sector.get_performance_forecast_market(
                (td - timedelta(days=5)).isoformat(),
                trade_date,
                target_symbols=target_symbols or None,
            )
            count(
                "financial_events.pf.provider_ok"
                if pf.status == ProviderStatus.OK
                else "financial_events.pf.missing"
                if pf.status == ProviderStatus.MISSING_DATA
                else "financial_events.pf.error"
            )
            if pf.status in (ProviderStatus.ERROR, ProviderStatus.DEGRADED):
                logger.warning(
                    "Eastmoney PF provider 非 OK | status=%s query=%s",
                    pf.status,
                    pf.query_info,
                )
            pf_rows = list(pf.data or []) if pf.available else []
            groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for row in pf_rows:
                symbol, report_date, notice_date = (
                    _normalize_symbol_text(row.get("symbol")),
                    str(row.get("report_date") or "")[:10],
                    str(row.get("notice_date") or "")[:10],
                )
                if (
                    not symbol
                    or not report_date
                    or not notice_date
                    or (target_symbols and symbol not in target_symbols)
                ):
                    continue
                groups.setdefault((symbol, report_date), []).append(row)
            count("financial_events.pf.raw_rows", len(pf_rows))
            count("financial_events.pf.accepted_rows", sum(map(len, groups.values())))
            count(
                "financial_events.pf.rejected_rows",
                len(pf_rows) - sum(map(len, groups.values())),
            )
            count("financial_events.pf.groups", len(groups))
            generated: list[tuple[EventScoreResult, str]] = []
            generated_events: list[RawEventItem] = []
            for (symbol, report_date), rows in groups.items():
                score, detail = self._score_performance_forecast_group(rows)
                notice_date = max(
                    str(row.get("notice_date") or "")[:10] for row in rows
                )
                payload = json.dumps(
                    detail["metric_payload"],
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                fp = hashlib.sha256(
                    f"{symbol}|{report_date}|{notice_date}|{hashlib.sha256(payload.encode()).hexdigest()}".encode()
                ).hexdigest()
                event_type = (
                    "performance_forecast_positive"
                    if score > 0.05
                    else "performance_forecast_negative"
                    if score < -0.05
                    else "performance_forecast_neutral"
                )
                event = RawEventItem(
                    fp,
                    symbol,
                    event_type,
                    f"Eastmoney业绩预告 {symbol} {report_date}",
                    publish_time=notice_date,
                    extra={
                        "source": "eastmoney",
                        "report_date": report_date,
                        "notice_date": notice_date,
                        "score_method": "eastmoney_performance_forecast_v1",
                    },
                )
                generated_events.append(event)
                generated.append(
                    (
                        EventScoreResult(
                            fp,
                            symbol,
                            event_type,
                            score,
                            False,
                            "eastmoney_performance_forecast_v1",
                            {
                                "method": "deterministic",
                                "score_method": "eastmoney_performance_forecast_v1",
                                "source": "eastmoney_datacenter_web",
                                "notice_date": notice_date,
                                "report_date": report_date,
                                "aggregate_score": score,
                                "risk_flag": False,
                                **detail,
                            },
                            scored_at=datetime.now(timezone.utc).isoformat(),
                        ),
                        event.raw_text,
                    )
                )
            persisted = self._persist_scores_batch(generated)
            readback = self._load_frozen_scores(list(persisted))
            count("financial_events.pf.persist_requested", len(generated))
            count("financial_events.pf.persisted_readback", len(readback))
            count("financial_events.pf.injected", len(readback))
            if len(generated) != len(readback):
                logger.warning(
                    "Eastmoney PF 持久化读回不守恒 | requested=%d readback=%d",
                    len(generated),
                    len(readback),
                )
            if pf_rows and not generated:
                logger.warning(
                    "Eastmoney PF 有原始行但未生成事件 | raw_rows=%d", len(pf_rows)
                )
            for event in generated_events:
                if event.event_fingerprint in readback:
                    events.append(event)
                    scores[event.event_fingerprint] = readback[event.event_fingerprint]
        except Exception:
            logger.warning("Eastmoney PF 日级合并失败", exc_info=True)
            count("financial_events.pf.error")

        try:
            ra = self._get_akshare().sector.get_report_appointment_market(
                self._resolve_report_date(trade_date),
                target_symbols=target_symbols or None,
            )
            count(
                "financial_events.ra.provider_ok"
                if ra.status == ProviderStatus.OK
                else "financial_events.ra.missing"
                if ra.status == ProviderStatus.MISSING_DATA
                else "financial_events.ra.error"
            )
            if ra.status in (ProviderStatus.ERROR, ProviderStatus.DEGRADED):
                logger.warning(
                    "Eastmoney RA provider 非 OK | status=%s query=%s",
                    ra.status,
                    ra.query_info,
                )
            ra_rows = list(ra.data or []) if ra.available else []
            count("financial_events.ra.raw_rows", len(ra_rows))
            ra_dates = [
                str(row.get(field) or "")[:10]
                for row in ra_rows
                for field in (
                    "first_appoint_date",
                    "effective_appoint_date",
                    "actual_publish_date",
                )
                if row.get(field)
            ]
            calendar_start = min(ra_dates) if ra_dates else trade_date
            calendar_end = max(ra_dates) if ra_dates else trade_date
            try:
                calendar_result = self._get_akshare().bars.get_trade_calendar(
                    calendar_start, calendar_end
                )
            except Exception as exc:
                calendar_result = ProviderResult(
                    status=ProviderStatus.ERROR,
                    query_info={
                        "source": "trade_calendar",
                        "gm_status": "exception",
                        "gm_error": str(exc),
                        "gm_attempts": [],
                        "fallback_from": "trade_calendar",
                    },
                    error_message=str(exc),
                )
            calendar_info = calendar_result.query_info or {}
            calendar_verdict.update(
                {
                    "status": getattr(
                        calendar_result.status, "value", calendar_result.status
                    ),
                    "source": calendar_info.get("source"),
                    "actual_min_date": calendar_info.get("actual_min_date"),
                    "actual_max_date": calendar_info.get("actual_max_date"),
                    "coverage_complete": bool(calendar_info.get("coverage_complete")),
                    "calendar_source": calendar_info.get("source"),
                    "gm_status": calendar_info.get("gm_status"),
                    "gm_error": calendar_info.get("gm_error"),
                    "gm_query": calendar_info.get("gm_query"),
                    "gm_attempts": calendar_info.get("gm_attempts", []),
                    "fallback_from": calendar_info.get("fallback_from"),
                }
            )
            actual_min_date = str(calendar_info.get("actual_min_date") or "")[:10]
            actual_max_date = str(calendar_info.get("actual_max_date") or "")[:10]
            coverage_complete = bool(calendar_info.get("coverage_complete")) and (
                actual_min_date <= calendar_start and actual_max_date >= calendar_end
            )
            calendar = (
                {str(item)[:10] for item in (calendar_result.data or [])}
                if calendar_result.available
                else set()
            )
            # 全局请求区间不完整不应抹掉其中已经被真实日历覆盖的行；逐行
            # 由 actual_min/max 对 appointment/effective/publish 日期做门禁。
            row_calendar_start = actual_min_date
            row_calendar_end = actual_max_date
            calendar_source = str(calendar_info.get("source") or "")
            if not calendar_result.available or not coverage_complete:
                logger.warning(
                    "Eastmoney RA 交易日历整体覆盖不足 | status=%s actual_min=%s actual_max=%s requested=%s..%s",
                    calendar_result.status,
                    actual_min_date,
                    actual_max_date,
                    calendar_start,
                    calendar_end,
                )
            ra_scores: list[tuple[EventScoreResult, str]] = []
            ra_events: list[RawEventItem] = []
            ra_accepted = 0
            ra_rejected = 0
            duplicate_count = 0
            conflict_count = 0
            ra_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for row in ra_rows:
                symbol = _normalize_symbol_text(row.get("symbol"))
                report_date = str(row.get("report_date") or "")[:10]
                if (
                    not symbol
                    or not report_date
                    or (target_symbols and symbol not in target_symbols)
                ):
                    ra_rejected += 1
                    continue
                ra_groups.setdefault((symbol, report_date), []).append(row)
            for canonical_key, group_rows in ra_groups.items():
                symbol, report_date = canonical_key
                canonical_rows = [
                    json.dumps(
                        {
                            key: row.get(key)
                            for key in (
                                "first_appoint_date",
                                "effective_appoint_date",
                                "first_change_date",
                                "second_change_date",
                                "third_change_date",
                                "appoint_change_days",
                                "residual_days",
                                "is_publish",
                                "actual_publish_date",
                                "effective_date_degraded",
                            )
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                        default=str,
                        separators=(",", ":"),
                    )
                    for row in group_rows
                ]
                unique_payloads = set(canonical_rows)
                duplicate_rows = len(group_rows) - len(unique_payloads)
                duplicate_count += duplicate_rows
                if len(unique_payloads) > 1:
                    conflict_count += 1
                    # 冲突组按原始行数一次性拒绝；不能再叠加 duplicate_rows。
                    ra_rejected += len(group_rows)
                    count("financial_events.ra.contract_error")
                    continue
                # 唯一 payload 时，合并掉的完全重复行计入 rejected，保持
                # raw_rows = accepted_rows + rejected_rows。
                ra_rejected += duplicate_rows
                row = group_rows[0]
                if (row.get("is_publish") in (1, "1", True)) != bool(
                    row.get("actual_publish_date")
                ):
                    ra_rejected += 1
                    count("financial_events.ra.contract_error")
                    continue
                if not actual_min_date or not actual_max_date:
                    ra_rejected += 1
                    count("financial_events.ra.contract_error")
                    continue
                if row.get("effective_date_degraded"):
                    ra_rejected += 1
                    count("financial_events.ra.contract_error")
                    continue
                if not calendar:
                    ra_rejected += 1
                    count("financial_events.ra.contract_error")
                    continue
                try:
                    score, detail = self._score_report_appointment_row(
                        row,
                        calendar,
                        calendar_start=row_calendar_start,
                        calendar_end=row_calendar_end,
                        calendar_source=calendar_source,
                    )
                except ValueError as exc:
                    ra_rejected += 1
                    count("financial_events.ra.contract_error")
                    logger.warning(
                        "Eastmoney RA 日期评分拒绝 | symbol=%s reason=%s", symbol, exc
                    )
                    continue
                ra_accepted += 1
                payload = json.dumps(
                    {
                        key: row.get(key)
                        for key in (
                            "first_appoint_date",
                            "effective_appoint_date",
                            "first_change_date",
                            "second_change_date",
                            "third_change_date",
                            "appoint_change_days",
                            "residual_days",
                            "is_publish",
                            "actual_publish_date",
                        )
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                    separators=(",", ":"),
                )
                fp = hashlib.sha256(
                    f"{symbol}|{report_date}|{hashlib.sha256(payload.encode()).hexdigest()}".encode()
                ).hexdigest()
                event_type = (
                    "report_appointment_positive"
                    if score > 0.05
                    else "report_appointment_negative"
                    if score < -0.05
                    else "report_appointment_neutral"
                )
                event = RawEventItem(
                    fp,
                    symbol,
                    event_type,
                    f"Eastmoney财报预约 {symbol} {report_date}",
                    publish_time=report_date,
                    extra={
                        "source": "eastmoney",
                        "report_date": report_date,
                        "score_method": "eastmoney_report_appointment_v1",
                    },
                )
                ra_events.append(event)
                ra_scores.append(
                    (
                        EventScoreResult(
                            fp,
                            symbol,
                            event_type,
                            score,
                            False,
                            "eastmoney_report_appointment_v1",
                            {
                                "method": "deterministic",
                                "score_method": "eastmoney_report_appointment_v1",
                                "source": "eastmoney_datacenter_web",
                                "report_date": report_date,
                                "first_appoint_date": row.get("first_appoint_date"),
                                "effective_appoint_date": row.get(
                                    "effective_appoint_date"
                                ),
                                "first_change_date": row.get("first_change_date"),
                                "second_change_date": row.get("second_change_date"),
                                "third_change_date": row.get("third_change_date"),
                                "appoint_change_days": row.get("appoint_change_days"),
                                "residual_days": row.get("residual_days"),
                                "is_publish": row.get("is_publish"),
                                "actual_publish_date": row.get("actual_publish_date"),
                                "effective_date_degraded": bool(
                                    row.get("effective_date_degraded")
                                ),
                                "risk_flag": False,
                                **detail,
                            },
                            scored_at=datetime.now(timezone.utc).isoformat(),
                        ),
                        event.raw_text,
                    )
                )
            count("financial_events.ra.accepted_rows", ra_accepted)
            count("financial_events.ra.unique_keys", len(ra_groups))
            count("financial_events.ra.duplicate_rows", duplicate_count)
            count("financial_events.ra.conflict_keys", conflict_count)
            count("financial_events.ra.rejected_rows", ra_rejected)
            if duplicate_count or conflict_count:
                logger.warning(
                    "Eastmoney RA duplicate/conflict | duplicates=%d conflicts=%d",
                    duplicate_count,
                    conflict_count,
                )
            persisted = self._persist_scores_batch(ra_scores)
            readback = self._load_frozen_scores(list(persisted))
            count("financial_events.ra.persist_requested", len(ra_scores))
            count("financial_events.ra.persisted_readback", len(readback))
            count("financial_events.ra.injected", len(readback))
            count("financial_events.ra.events", len(ra_scores))
            if len(ra_scores) != len(readback):
                logger.warning(
                    "Eastmoney RA 持久化读回不守恒 | requested=%d readback=%d",
                    len(ra_scores),
                    len(readback),
                )
            if ra_rows and not ra_scores:
                logger.warning(
                    "Eastmoney RA 有原始行但未生成事件 | raw_rows=%d", len(ra_rows)
                )
            for event in ra_events:
                if event.event_fingerprint in readback:
                    events.append(event)
                    scores[event.event_fingerprint] = readback[event.event_fingerprint]
        except Exception:
            logger.warning("Eastmoney RA 日级合并失败", exc_info=True)
            count("financial_events.ra.error")
        try:
            if session is not None:
                manifest = dict(session.input_manifest or {})
                manifest["financial_events.trade_calendar"] = calendar_verdict
                session.input_manifest = manifest
        except Exception:
            logger.debug("Eastmoney 交易日历 verdict 持久化失败", exc_info=True)
        count(
            "financial_events.total_injected",
            counters.get("financial_events.pf.injected", 0)
            + counters.get("financial_events.ra.injected", 0),
        )
        for key, value in counters.items():
            try:
                from app.services import daily_perf_probe as perf

                perf.incr(key, value)
            except Exception:
                pass
        return events, scores

    @staticmethod
    def _resolve_report_date(trade_date: str) -> str:
        dt = date.fromisoformat(trade_date)
        quarter = (dt.month - 1) // 3
        if quarter == 0:
            return date(dt.year - 1, 12, 31).isoformat()
        month = quarter * 3
        next_month = date(
            dt.year + (1 if month == 12 else 0), 1 if month == 12 else month + 1, 1
        )
        return (next_month - timedelta(days=1)).isoformat()

    def merge_index_rebalance_events(
        self,
        events: list[RawEventItem],
        scores: dict[str, EventScoreResult],
        trade_date: str,
        *,
        symbols: Iterable[str] | None = None,
        lookback_days: int = 10,
        lookforward_days: int = 0,
    ) -> tuple[list[RawEventItem], dict[str, EventScoreResult]]:
        """把镜像调仓事件合并进已有事件/评分集合（按 fingerprint 去重）。

        镜像事件带确定性评分，**不**再进入 score_events / LLM，避免方向被改写。
        """
        rb_events, rb_scores = self.load_index_rebalance_events(
            trade_date,
            symbols=symbols,
            lookback_days=lookback_days,
            lookforward_days=lookforward_days,
        )
        if not rb_events:
            return events, scores

        merged_events = list(events)
        merged_scores = dict(scores)
        seen = {e.event_fingerprint for e in merged_events}
        injected = 0
        for event in rb_events:
            fp = event.event_fingerprint
            if fp in seen:
                # 已有同指纹事件时仍以镜像确定性评分为准（防 LLM/关键词方向漂移）
                if fp in rb_scores:
                    merged_scores[fp] = rb_scores[fp]
                continue
            seen.add(fp)
            merged_events.append(event)
            if fp in rb_scores:
                merged_scores[fp] = rb_scores[fp]
            injected += 1

        if injected:
            logger.debug(
                "注入指数调仓镜像事件 | trade_date=%s injected=%d total_rb=%d",
                trade_date,
                injected,
                len(rb_events),
            )
        return merged_events, merged_scores

    @staticmethod
    def _should_trigger_szse_supplement(
        cninfo_status: ProviderStatus | None,
        cninfo_query_info: dict[str, Any],
        effective_max_pages: int,
    ) -> bool:
        """判定是否触发 SZSE 深市公告补充。

        触发条件（任一满足即触发）：
        - CnInfo 整体不可用或结果为空
        - szse 在 error_columns 中
        - szse 在 empty_columns 中
        - szse 分页撞上限（pages_per_column["szse"] >= max_pages），大概率还有后续被丢

        新响应以实际终页为准；旧缓存没有 complete_columns 时仍按分页上限保守判断。
        """
        if cninfo_status is None:
            return True
        if cninfo_status == ProviderStatus.MISSING_DATA:
            return True
        if cninfo_status == ProviderStatus.ERROR:
            return True

        error_columns = cninfo_query_info.get("error_columns") or []
        if "szse" in error_columns:
            return True

        empty_columns = cninfo_query_info.get("empty_columns") or []
        if "szse" in empty_columns:
            return True

        if "complete_columns" in cninfo_query_info:
            return "szse" not in cninfo_query_info["complete_columns"]

        # 旧响应没有终页回显：撞上限时保守补取
        pages_per_column = cninfo_query_info.get("pages_per_column") or {}
        szse_pages = int(pages_per_column.get("szse", 0))
        if szse_pages >= effective_max_pages:
            return True

        return False

    def build_symbol_event_view(
        self,
        symbol: str,
        trade_date: str,
        base_events: list[RawEventItem] | None = None,
        base_scores: dict[str, EventScoreResult] | None = None,
        context_type: str | None = None,
        context_id: int | None = None,
        allow_cold_fetch: bool = True,
        allow_llm_score: bool = True,
    ) -> tuple[list[RawEventItem], dict[str, EventScoreResult]]:
        """构建标的级事件视图：合并市场级基线 + symbol 专属补充，并增量评分。"""
        normalized_symbol = _normalize_symbol_text(symbol)
        merged_events: list[RawEventItem] = []
        merged_scores: dict[str, EventScoreResult] = {}
        seen_fps: set[str] = set()

        for event in base_events or []:
            if normalized_symbol and event.symbol != normalized_symbol:
                continue
            if event.event_fingerprint in seen_fps:
                continue
            seen_fps.add(event.event_fingerprint)
            merged_events.append(event)

        for fp, score in (base_scores or {}).items():
            if normalized_symbol and score.symbol != normalized_symbol:
                continue
            merged_scores[fp] = score

        symbol_events: list[RawEventItem] = []
        if allow_cold_fetch:
            try:
                symbol_result = self.fetch_events(symbol, trade_date)
                symbol_events = (
                    symbol_result.data or [] if symbol_result.available else []
                )
            except Exception:
                logger.debug(
                    "构建标的事件视图时拉取 symbol 事件失败 | symbol=%s trade_date=%s",
                    symbol,
                    trade_date,
                    exc_info=True,
                )

        incremental_events: list[RawEventItem] = []
        for event in symbol_events:
            if normalized_symbol and event.symbol != normalized_symbol:
                continue
            if event.event_fingerprint in seen_fps:
                continue
            seen_fps.add(event.event_fingerprint)
            merged_events.append(event)
            if event.event_fingerprint not in merged_scores:
                incremental_events.append(event)

        if incremental_events and allow_llm_score:
            try:
                incremental_scores = self.score_events(
                    incremental_events,
                    context_type=context_type,
                    context_id=context_id,
                    use_business_context=True,
                )
                merged_scores.update(incremental_scores)
            except Exception:
                logger.debug(
                    "标的增量事件评分失败，回退已有评分 | symbol=%s trade_date=%s",
                    symbol,
                    trade_date,
                    exc_info=True,
                )

        return merged_events, merged_scores

    # ------------------------------------------------------------------
    # 评分（含冻结 + LLM 精判）
    # ------------------------------------------------------------------

    def score_events(
        self,
        events: list[RawEventItem],
        context_type: str | None = None,
        context_id: int | None = None,
        use_business_context: bool = True,
        llm_call_budget: int | None = None,
    ) -> dict[str, EventScoreResult]:
        """对事件列表评分，带冻结机制。

        链路：冻结缓存 → 关键词粗分 → LLM 精判（仅非 neutral 事件）→ 批量持久化冻结。

        ``llm_call_budget`` 语义 **以事件条数计**，不是 batch 数：
        单次 ``score_events`` 调用进入 LLM 批量评分的 LLM-worthy 事件不超过 ``llm_call_budget``。
        ``None`` 时使用 ``settings.llm_call_budget_per_run``，传 ``0`` 等同禁用 LLM。

        超出预算的 LLM-worthy 事件按 ``_LLM_PRIORITY_ORDER``
        （``regulatory > announcement_negative > announcement_positive > index_rebalance``）
        稳定排序截断：低优先级先被挤出 LLM 窗口并回落到 keyword 评分，保证硬阻断语义
        （``regulatory_risk_suppression`` 的第一闸）在低预算下仍进入 LLM 精判。
        ``ScoreFreezeManifest.llm_truncated`` / ``llm_truncated_by_type`` 记录截断审计信息。

        注：``settings.llm_batch_size`` 仅决定 HTTP 批量分片大小，**不会** 放大本预算；
        差距报告 3.10 中"200 batch × 20 = 4000"的换算是基于 batch 语义的误读。
        """
        if not events:
            return {}

        manifest = ScoreFreezeManifest(requested=len(events))

        # 1. 批量查冻结缓存
        all_fps = [e.event_fingerprint for e in events]
        frozen_scores = self._load_frozen_scores(all_fps)

        scores: dict[str, EventScoreResult] = {}
        events_to_score: list[RawEventItem] = []

        for event in events:
            if event.event_fingerprint in frozen_scores:
                scores[event.event_fingerprint] = frozen_scores[event.event_fingerprint]
                manifest.from_cache += 1
            else:
                events_to_score.append(event)

        if not events_to_score:
            return scores

        # 2. 对未冻结事件评分
        from app.core.config import settings

        llm_enabled = settings.llm_enabled
        scorer = self._get_llm_scorer() if llm_enabled else None

        # LLM 只评分非 neutral 事件（regulatory/positive/negative/index_rebalance）
        # neutral 事件（年报/季报/股东大会通知等）只用关键词评分，不浪费 LLM 调用
        _LLM_WORTHY_TYPES = {
            "regulatory",
            "announcement_positive",
            "announcement_negative",
            "index_rebalance",
        }

        to_persist: list[tuple[EventScoreResult, str]] = []

        llm_candidates: list[tuple[int, RawEventItem]] = []
        llm_batch_results: dict[int, dict[str, Any]] = {}
        business_context_cache: dict[str, str] = {}
        scoring_text_map: dict[str, str] = {}
        # Phase c（差距报告 §2.1 c）：追踪每条事件的 LLM 路径，写入 llm_response.score_method。
        truncated_indices: set[int] = set()
        llm_selected_indices: set[int] = set()
        auth_failures: dict[int, str] = {}
        auth_observed_at: dict[int, str] = {}

        for event in events_to_score:
            if use_business_context:
                context_text = business_context_cache.get(event.symbol)
                if context_text is None:
                    context_text = self._get_symbol_business_context(event.symbol)
                    business_context_cache[event.symbol] = context_text
            else:
                context_text = ""
            scoring_text_map[event.event_fingerprint] = self._build_scoring_text(
                event.raw_text,
                context_text,
            )

        # 解析 LLM 调用预算：显式传入优先，None 时取配置默认；0 等同禁用 LLM
        if llm_call_budget is not None:
            effective_budget = max(0, int(llm_call_budget))
        else:
            effective_budget = max(0, int(settings.llm_call_budget_per_run))
        manifest.llm_budget = effective_budget

        if llm_enabled and scorer is not None and effective_budget > 0:
            for idx, event in enumerate(events_to_score):
                if event.event_type not in _LLM_WORTHY_TYPES:
                    continue
                llm_candidates.append((idx, event))

            if len(llm_candidates) > effective_budget:
                # 差距报告 3.10 止血 / Phase B-18：按 _LLM_PRIORITY_ORDER 稳定排序，
                # 超预算时保住硬阻断类（regulatory）优先进入 LLM；
                # 同优先级保持原有 idx 顺序（稳定排序 + 原位保持决定性）。
                llm_candidates.sort(
                    key=lambda item: (
                        _llm_priority_rank(item[1].event_type),
                        item[0],
                    )
                )
                truncated = llm_candidates[effective_budget:]
                truncated_indices = {idx for idx, _ in truncated}
                manifest.llm_truncated = len(truncated)
                by_type: dict[str, int] = {}
                for _, ev in truncated:
                    by_type[ev.event_type] = by_type.get(ev.event_type, 0) + 1
                manifest.llm_truncated_by_type = by_type
                llm_candidates = llm_candidates[:effective_budget]

            llm_selected_indices = {idx for idx, _ in llm_candidates}

            if llm_candidates:
                from app.services.data.llm_scorer import AuthenticationRejectedBatch

                llm_batch_size = max(1, settings.llm_batch_size)
                llm_requests = [
                    {
                        "index": idx,
                        "symbol": event.symbol,
                        "title": scoring_text_map.get(
                            event.event_fingerprint, event.raw_text
                        ),
                        "event_type": event.event_type,
                        "fingerprint": event.event_fingerprint,
                    }
                    for idx, event in llm_candidates
                ]
                total_batches = (
                    len(llm_requests) + llm_batch_size - 1
                ) // llm_batch_size
                for batch_no, start in enumerate(
                    range(0, len(llm_requests), llm_batch_size), start=1
                ):
                    batch = llm_requests[start : start + llm_batch_size]
                    try:
                        batch_results = scorer.score_batch(batch)
                        # 分片按风险排序，冻结却按原顺序写库，不能用入库时间判断认证先后。
                        responded_at = datetime.now(timezone.utc).isoformat()
                        if isinstance(batch_results, AuthenticationRejectedBatch):
                            for i, request in enumerate(llm_requests[start:]):
                                auth_observed_at[request["index"]] = responded_at
                                auth_failures[request["index"]] = (
                                    "http_401"
                                    if i < len(batch)
                                    else "skipped_after_401"
                                )
                            break
                        for item in batch:
                            idx = item["index"]
                            if idx in batch_results:
                                llm_batch_results[idx] = batch_results[idx]
                                auth_observed_at[idx] = responded_at
                        if len(batch_results) < len(batch):
                            logger.warning(
                                "LLM 批量评分分片结果不完整 | batch=%d/%d returned=%d requested=%d",
                                batch_no,
                                total_batches,
                                len(batch_results),
                                len(batch),
                            )
                    except Exception:
                        logger.debug(
                            "LLM 批量评分分片异常，回落关键词评分 | batch=%d/%d batch_size=%d",
                            batch_no,
                            total_batches,
                            len(batch),
                            exc_info=True,
                        )
                        continue

        for idx, event in enumerate(events_to_score):
            # 关键词粗分
            scoring_text = scoring_text_map.get(event.event_fingerprint, event.raw_text)
            _, kw_score, kw_risk_flag = _classify_event(scoring_text)

            score = kw_score
            risk_flag = kw_risk_flag
            llm_model = "keyword_rule_v1"
            llm_response: dict[str, Any] = {"method": "keyword_classification"}

            # Phase c（差距报告 §2.1 c）：确定 score_method。
            # 语义：
            # - "llm"                           : LLM 调用成功。
            # - "llm_disabled_keyword"          : settings.llm_enabled=False 或 budget=0 导致全局退化。
            # - "llm_budget_exceeded_keyword"   : LLM 启用但本条被 _LLM_PRIORITY_ORDER 截断。
            # - "llm_call_failed_keyword"       : LLM 启用且被纳入 batch，但 batch 失败 / 未返回结果。
            # - "keyword_neutral"               : neutral 事件（正确的无信号），天然不走 LLM。
            if event.event_type not in _LLM_WORTHY_TYPES:
                score_method = SCORE_METHOD_KEYWORD_NEUTRAL
            elif not llm_enabled or scorer is None or effective_budget <= 0:
                score_method = SCORE_METHOD_LLM_DISABLED_KEYWORD
            elif idx in truncated_indices:
                score_method = SCORE_METHOD_LLM_BUDGET_EXCEEDED_KEYWORD
            elif idx in llm_selected_indices and idx not in llm_batch_results:
                score_method = SCORE_METHOD_LLM_CALL_FAILED_KEYWORD
            elif idx in llm_batch_results:
                score_method = SCORE_METHOD_LLM
            else:
                # 理论不会到这里（LLM 启用但既没进候选也没进 batch），兜底走 neutral 类。
                score_method = SCORE_METHOD_KEYWORD_NEUTRAL

            # LLM 精判：仅对非 neutral 事件调用
            if (
                llm_enabled
                and scorer is not None
                and event.event_type in _LLM_WORTHY_TYPES
            ):
                llm_result = llm_batch_results.get(idx)
                if llm_result is not None:
                    score = llm_result["score"]
                    risk_flag = llm_result["risk_flag"]
                    llm_model = llm_result.get("model", settings.llm_model)
                    llm_response = {
                        "method": "llm",
                        "reasoning": llm_result.get("reasoning", ""),
                        "keyword_score": kw_score,
                        "keyword_risk_flag": kw_risk_flag,
                    }
                else:
                    llm_response["llm_fallback"] = True

            llm_response["score_method"] = score_method
            if idx in auth_observed_at:
                llm_response["llm_auth_observed_at"] = auth_observed_at[idx]
            if idx in auth_failures:
                llm_response["llm_failure_reason"] = auth_failures[idx]

            manifest.newly_scored += 1

            result = EventScoreResult(
                event_fingerprint=event.event_fingerprint,
                symbol=event.symbol,
                event_type=event.event_type,
                score=score,
                risk_flag=risk_flag,
                llm_model=llm_model,
                llm_response=llm_response,
                frozen=False,
                scored_at=datetime.now(timezone.utc).isoformat(),
            )
            scores[event.event_fingerprint] = result
            to_persist.append((result, event.raw_text))

        # 3. 批量持久化冻结（单次事务）
        persisted_fps = self._persist_scores_batch(
            to_persist,
            context_type=context_type,
            context_id=context_id,
        )
        for fp in persisted_fps:
            if fp in scores:
                scores[fp].frozen = True

        logger.debug(
            "事件评分完成 | requested=%d from_cache=%d newly_scored=%d llm_budget=%s llm_truncated=%d llm_truncated_by_type=%s",
            manifest.requested,
            manifest.from_cache,
            manifest.newly_scored,
            manifest.llm_budget,
            manifest.llm_truncated,
            manifest.llm_truncated_by_type,
        )
        return scores

    def score_event(
        self,
        event_fingerprint: str,
        raw_text: str,
        symbol: str,
        event_type: str,
    ) -> ProviderResult:
        """对单条事件评分。"""
        event = RawEventItem(
            event_fingerprint=event_fingerprint,
            symbol=symbol,
            event_type=event_type,
            raw_text=raw_text,
        )
        scores = self.score_events([event])
        result = scores.get(event_fingerprint)
        if result is None:
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info={
                    "provider": self.provider_name,
                    "event_fingerprint": event_fingerprint,
                },
                error_message="评分失败",
            )
        return ProviderResult(
            status=ProviderStatus.OK,
            data=result,
            query_info={
                "provider": self.provider_name,
                "event_fingerprint": event_fingerprint,
                "symbol": symbol,
            },
        )

    def get_frozen_score(
        self,
        event_fingerprint: str,
    ) -> ProviderResult:
        """从数据库读取已冻结的评分快照。"""
        frozen = self._load_frozen_scores([event_fingerprint])
        if event_fingerprint in frozen:
            return ProviderResult(
                status=ProviderStatus.OK,
                data=frozen[event_fingerprint],
                query_info={
                    "provider": self.provider_name,
                    "event_fingerprint": event_fingerprint,
                },
            )
        return ProviderResult(
            status=ProviderStatus.MISSING_DATA,
            query_info={
                "provider": self.provider_name,
                "event_fingerprint": event_fingerprint,
            },
            degrade_reason=f"fingerprint {event_fingerprint} 无冻结评分",
        )

    def get_score_freeze_manifest(
        self,
        symbol: str,
        trade_date: str,
    ) -> ScoreFreezeManifest:
        return ScoreFreezeManifest()
