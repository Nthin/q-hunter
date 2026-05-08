"""事件/文本 provider：公告抓取、关键词分类、LLM 精判、评分冻结。

评分链路：关键词粗分 → LLM 精判（当 llm_enabled 时）→ 持久化冻结到 event_score_snapshots。
同一 event_fingerprint 只评分一次，后续从冻结快照读取。
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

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
    """一次查询涉及的评分冻结信息。"""

    requested: int = 0
    from_cache: int = 0
    newly_scored: int = 0
    skipped: int = 0
    llm_budget: int | None = None
    llm_truncated: int = 0


# ---------------------------------------------------------------------------
# 关键词分类规则
# ---------------------------------------------------------------------------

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
]

_INDEX_REBALANCE_KEYWORDS = [
    "成分股调整",
    "调入",
    "调出",
    "指数样本",
    "纳入指数",
]


def _classify_event(title: str) -> tuple[str, float, bool]:
    """基于关键词分类事件，返回 (event_type, score, risk_flag)。"""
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

    def _get_cninfo(self):
        if self._cninfo is None:
            from app.services.data.cninfo_provider import CninfoProvider

            self._cninfo = CninfoProvider()
        return self._cninfo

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

    def _append_symbol_akshare_events(
        self, events: list[RawEventItem], symbol: str, trade_date: str
    ) -> None:
        try:
            akshare = self._get_akshare()
        except Exception:
            return

        try:
            management = akshare.security_master.get_management_change(symbol)
            if management.available:
                self._append_df_events(
                    events,
                    management.data,
                    trade_date,
                    source="akshare_management_change",
                    text_builder=lambda row: (
                        "高管持股变动；"
                        + self._row_to_text(
                            row,
                            (
                                "变动人",
                                "董监高姓名",
                                "变动方向",
                                "变动股数",
                                "变动数量",
                                "变动日期",
                            ),
                            fallback="高管持股变动",
                        )
                    ),
                    default_symbol=symbol,
                )
        except Exception:
            logger.debug("高管持股变动接入失败 | symbol=%s", symbol, exc_info=True)

        try:
            shareholder = akshare.security_master.get_shareholder_change(symbol)
            if shareholder.available:
                self._append_df_events(
                    events,
                    shareholder.data,
                    trade_date,
                    source="akshare_shareholder_change",
                    text_builder=lambda row: (
                        "股东持股变动；"
                        + self._row_to_text(
                            row,
                            (
                                "股东名称",
                                "变动方向",
                                "变动数量",
                                "变动股数",
                                "变动日期",
                            ),
                            fallback="股东持股变动",
                        )
                    ),
                    default_symbol=symbol,
                )
        except Exception:
            logger.debug("股东持股变动接入失败 | symbol=%s", symbol, exc_info=True)

        try:
            profit = akshare.security_master.get_profit_forecast(symbol, indicator="盈利预测详表")
            if profit.available:
                self._append_df_events(
                    events,
                    profit.data,
                    trade_date,
                    source="akshare_profit_forecast",
                    text_builder=lambda row: (
                        "盈利预测；"
                        + self._row_to_text(
                            row,
                            ("机构", "预测机构", "每股收益", "净利润", "年份", "评级"),
                            fallback="盈利预测更新",
                        )
                    ),
                    default_symbol=symbol,
                )
        except Exception:
            logger.debug("盈利预测接入失败 | symbol=%s", symbol, exc_info=True)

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
                result = akshare.market_flow.get_announcements(symbol, trade_date, trade_date)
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

        self._append_symbol_akshare_events(events, symbol=symbol, trade_date=trade_date)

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
        page_size: int = 50,
        max_pages: int | None = None,
        target_symbols: set[str] | None = None,
    ) -> ProviderResult:
        """抓取全市场当日公告事件（不限定标的）。

        ``max_pages`` 控制单 column 翻页上限；None 时取 settings.event_market_max_pages。
        ``target_symbols`` 非空时在 RawEventItem 转换前按 6 位代码过滤，避免后续 score_events
        浪费 LLM 调用在不参与 evaluate 的标的上。
        """
        from app.core.config import settings

        effective_max_pages = (
            int(max_pages) if max_pages is not None else int(settings.event_market_max_pages)
        )
        normalized_targets: set[str] | None = None
        if target_symbols:
            normalized_targets = {
                str(s).strip().zfill(6) for s in target_symbols if s
            }
            if not normalized_targets:
                normalized_targets = None

        query_info = {
            "provider": self.provider_name,
            "trade_date": trade_date,
            "scope": "market",
            "max_pages": effective_max_pages,
            "target_symbol_count": len(normalized_targets) if normalized_targets else 0,
        }
        try:
            cninfo = self._get_cninfo()
            result = cninfo.query_announcements(
                symbol=None,
                start_date=trade_date,
                end_date=trade_date,
                page_size=page_size,
                max_pages=effective_max_pages,
            )
            if result.available and result.data:
                events: list[RawEventItem] = []
                pre_filter_count = len(result.data)
                for ann in result.data:
                    code6 = ann.sec_code.zfill(6)
                    if normalized_targets is not None and code6 not in normalized_targets:
                        continue
                    event_type, _, _ = _classify_event(ann.title)
                    fp = _make_fingerprint(ann.sec_code, ann.title, trade_date)
                    events.append(
                        RawEventItem(
                            event_fingerprint=fp,
                            symbol=code6,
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
                return ProviderResult(
                    status=ProviderStatus.OK,
                    data=events,
                    query_info={
                        **query_info,
                        "pre_filter_count": pre_filter_count,
                        "post_filter_count": len(events),
                        "count": len(events),
                        "pages_fetched": (result.query_info or {}).get("pages_fetched"),
                    },
                )
        except Exception:
            logger.debug("全市场公告获取失败", exc_info=True)

        return ProviderResult(
            status=ProviderStatus.MISSING_DATA,
            data=[],
            query_info=query_info,
            degrade_reason=f"{trade_date} 全市场公告获取失败",
        )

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
        ``llm_call_budget`` 限制本次 score_events 调用进入 LLM 批量评分的事件数；
        None 时使用 ``settings.llm_call_budget_per_run``，传 ``0`` 等同禁用 LLM。
        超出预算的 LLM-worthy 事件回落到 keyword 评分（已有 fallback 路径）。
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
                manifest.llm_truncated = len(llm_candidates) - effective_budget
                llm_candidates = llm_candidates[:effective_budget]

            if llm_candidates:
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
                        llm_batch_results.update(batch_results)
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
            "事件评分完成 | requested=%d from_cache=%d newly_scored=%d llm_budget=%s llm_truncated=%d",
            manifest.requested,
            manifest.from_cache,
            manifest.newly_scored,
            manifest.llm_budget,
            manifest.llm_truncated,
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
