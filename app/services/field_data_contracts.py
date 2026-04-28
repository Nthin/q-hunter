from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class FieldDataContract:
    field_key: str
    source: str
    update_frequency: str
    freshness_requirement: str
    coverage_scope: str
    missing_behavior: str
    hard_filter_ready: bool = True
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


FIELD_DATA_CONTRACTS: dict[str, FieldDataContract] = {
    "security_instruments.market_cap": FieldDataContract(
        field_key="security_instruments.market_cap",
        source="security_instruments.total_shares + daily_bars.close 按 trade_date 动态派生",
        update_frequency="daily",
        freshness_requirement="按 trade_date 查询最近可用日线",
        coverage_scope="selection_filters.min_market_cap 硬过滤（单位：亿元）",
        missing_behavior="daily_bars/security_instruments 不可用时整体降级；单标的缺失时仅跳过该标的市值比较",
        hard_filter_ready=True,
        description="支撑 selection_filters.min_market_cap（动态派生市值，按亿元比较）",
    ),
    "security_instruments.float_market_cap": FieldDataContract(
        field_key="security_instruments.float_market_cap",
        source="security_instruments.float_shares + daily_bars.close 按 trade_date 动态派生",
        update_frequency="daily",
        freshness_requirement="按 trade_date 查询最近可用日线",
        coverage_scope="运行时可读派生字段（流通市值，单位：亿元）",
        missing_behavior="daily_bars/security_instruments 不可用时降级；单标的缺失保持空值",
        hard_filter_ready=False,
        description="流通市值派生字段；当前不直接参与 selection_filters 硬过滤",
    ),
    "security_instruments.total_shares": FieldDataContract(
        field_key="security_instruments.total_shares",
        source="gm_provider.get_stock_list -> security_instruments",
        update_frequency="daily",
        freshness_requirement="24h",
        coverage_scope="A股股票列表静态股本字段；为后续市值派生预留",
        missing_behavior="单标的缺失时保持空值，不触发硬过滤",
        hard_filter_ready=False,
        description="静态总股本字段底座；当前不直接参与 selection_filters 硬过滤",
    ),
    "security_instruments.float_shares": FieldDataContract(
        field_key="security_instruments.float_shares",
        source="gm_provider.get_stock_list -> security_instruments",
        update_frequency="daily",
        freshness_requirement="24h",
        coverage_scope="A股股票列表静态流通股本字段；为后续市值派生预留",
        missing_behavior="单标的缺失时保持空值，不触发硬过滤",
        hard_filter_ready=False,
        description="静态流通股本字段底座；当前不直接参与 selection_filters 硬过滤",
    ),
    "security_instruments.listed_date": FieldDataContract(
        field_key="security_instruments.listed_date",
        source="gm_provider.get_stock_list -> security_instruments / stock_list cache",
        update_frequency="daily",
        freshness_requirement="24h",
        coverage_scope="A股股票列表；主板基础池过滤前可直接使用",
        missing_behavior="字段整体不可用时降级跳过上市天数过滤；单标的缺失时剔除该标的",
        description="支撑 selection_filters.exclude_new_listing_days_lt",
    ),
    "daily_bars.turnover_rate": FieldDataContract(
        field_key="daily_bars.turnover_rate",
        source="akshare_provider.get_daily_bars -> daily_bars",
        update_frequency="daily",
        freshness_requirement="最近10个交易日有覆盖",
        coverage_scope="执行候选池的近10日日线聚合",
        missing_behavior="表缺失或覆盖不足时降级为 selection_filters_only",
        description="支撑 execution_prefilter 最近10日平均换手率与达标天数计算",
    ),
    "daily_bars.amount": FieldDataContract(
        field_key="daily_bars.amount",
        source="akshare_provider.get_daily_bars -> daily_bars",
        update_frequency="daily",
        freshness_requirement="最近10个交易日有覆盖",
        coverage_scope="执行候选池的近10日日线聚合",
        missing_behavior="表缺失或覆盖不足时降级为 selection_filters_only",
        description="支撑 execution_prefilter 最近10日平均成交额存在性校验",
    ),
    "stock_money_flow_daily.main_net_inflow": FieldDataContract(
        field_key="stock_money_flow_daily.main_net_inflow",
        source="akshare_provider.get_stock_money_flow_daily -> eastmoney daykline",
        update_frequency="daily",
        freshness_requirement="日频刷新",
        coverage_scope="个股资金流向辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="个股资金流向主力净流入辅助字段",
    ),
    "stock_money_flow_daily.main_net_ratio": FieldDataContract(
        field_key="stock_money_flow_daily.main_net_ratio",
        source="akshare_provider.get_stock_money_flow_daily -> eastmoney daykline",
        update_frequency="daily",
        freshness_requirement="日频刷新",
        coverage_scope="个股资金流向辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="个股资金流向主力净占比辅助字段",
    ),
    "stock_money_flow_daily.super_large_net_inflow": FieldDataContract(
        field_key="stock_money_flow_daily.super_large_net_inflow",
        source="akshare_provider.get_stock_money_flow_daily -> eastmoney daykline",
        update_frequency="daily",
        freshness_requirement="日频刷新",
        coverage_scope="个股资金流向辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="个股资金流向超大单净流入辅助字段",
    ),
    "stock_money_flow_daily.large_net_inflow": FieldDataContract(
        field_key="stock_money_flow_daily.large_net_inflow",
        source="akshare_provider.get_stock_money_flow_daily -> eastmoney daykline",
        update_frequency="daily",
        freshness_requirement="日频刷新",
        coverage_scope="个股资金流向辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="个股资金流向大单净流入辅助字段",
    ),
    "stock_money_flow_daily.mid_net_inflow": FieldDataContract(
        field_key="stock_money_flow_daily.mid_net_inflow",
        source="akshare_provider.get_stock_money_flow_daily -> eastmoney daykline",
        update_frequency="daily",
        freshness_requirement="日频刷新",
        coverage_scope="个股资金流向辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="个股资金流向中单净流入辅助字段",
    ),
    "stock_money_flow_daily.small_net_inflow": FieldDataContract(
        field_key="stock_money_flow_daily.small_net_inflow",
        source="akshare_provider.get_stock_money_flow_daily -> eastmoney daykline",
        update_frequency="daily",
        freshness_requirement="日频刷新",
        coverage_scope="个股资金流向辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="个股资金流向小单净流入辅助字段",
    ),
    "concept_money_flow.main_net_inflow": FieldDataContract(
        field_key="concept_money_flow.main_net_inflow",
        source="akshare_provider.get_concept_money_flow -> eastmoney clist/get",
        update_frequency="daily",
        freshness_requirement="盘中/日频辅助刷新",
        coverage_scope="概念板块资金流辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="概念板块主力净流入辅助字段",
    ),
    "concept_money_flow.main_net_ratio": FieldDataContract(
        field_key="concept_money_flow.main_net_ratio",
        source="akshare_provider.get_concept_money_flow -> eastmoney clist/get",
        update_frequency="daily",
        freshness_requirement="盘中/日频辅助刷新",
        coverage_scope="概念板块资金流辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="概念板块主力净占比辅助字段",
    ),
    "market_breadth.advance_count": FieldDataContract(
        field_key="market_breadth.advance_count",
        source="akshare_provider.get_market_breadth -> eastmoney clist/get",
        update_frequency="intraday",
        freshness_requirement="盘中刷新",
        coverage_scope="市场宽度辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="市场上涨家数辅助字段",
    ),
    "market_breadth.decline_count": FieldDataContract(
        field_key="market_breadth.decline_count",
        source="akshare_provider.get_market_breadth -> eastmoney clist/get",
        update_frequency="intraday",
        freshness_requirement="盘中刷新",
        coverage_scope="市场宽度辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="市场下跌家数辅助字段",
    ),
    "market_breadth.limit_up_count": FieldDataContract(
        field_key="market_breadth.limit_up_count",
        source="akshare_provider.get_market_breadth -> eastmoney clist/get",
        update_frequency="intraday",
        freshness_requirement="盘中刷新",
        coverage_scope="市场宽度辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="市场涨停家数辅助字段",
    ),
    "market_breadth.limit_down_count": FieldDataContract(
        field_key="market_breadth.limit_down_count",
        source="akshare_provider.get_market_breadth -> eastmoney clist/get",
        update_frequency="intraday",
        freshness_requirement="盘中刷新",
        coverage_scope="市场宽度辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="市场跌停家数辅助字段",
    ),
    "performance_forecast.predict_finance": FieldDataContract(
        field_key="performance_forecast.predict_finance",
        source="akshare_provider.get_performance_forecast -> eastmoney datacenter-web",
        update_frequency="quarterly",
        freshness_requirement="公告发布后可见",
        coverage_scope="业绩预告辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="业绩预告财务指标描述字段",
    ),
    "performance_forecast.predict_amt_lower": FieldDataContract(
        field_key="performance_forecast.predict_amt_lower",
        source="akshare_provider.get_performance_forecast -> eastmoney datacenter-web",
        update_frequency="quarterly",
        freshness_requirement="公告发布后可见",
        coverage_scope="业绩预告辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="业绩预告下限字段",
    ),
    "performance_forecast.predict_amt_upper": FieldDataContract(
        field_key="performance_forecast.predict_amt_upper",
        source="akshare_provider.get_performance_forecast -> eastmoney datacenter-web",
        update_frequency="quarterly",
        freshness_requirement="公告发布后可见",
        coverage_scope="业绩预告辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="业绩预告上限字段",
    ),
    "performance_forecast.notice_date": FieldDataContract(
        field_key="performance_forecast.notice_date",
        source="akshare_provider.get_performance_forecast -> eastmoney datacenter-web",
        update_frequency="quarterly",
        freshness_requirement="公告发布后可见",
        coverage_scope="业绩预告辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="业绩预告公告日期字段",
    ),
    "report_appointment.first_appoint_date": FieldDataContract(
        field_key="report_appointment.first_appoint_date",
        source="akshare_provider.get_report_appointment -> eastmoney datacenter-web",
        update_frequency="quarterly",
        freshness_requirement="公告发布后可见",
        coverage_scope="财报预约辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="财报预约首次预约日期字段",
    ),
    "report_appointment.actual_publish_date": FieldDataContract(
        field_key="report_appointment.actual_publish_date",
        source="akshare_provider.get_report_appointment -> eastmoney datacenter-web",
        update_frequency="quarterly",
        freshness_requirement="公告发布后可见",
        coverage_scope="财报预约辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="财报预约实际披露日期字段",
    ),
    "report_appointment.is_publish": FieldDataContract(
        field_key="report_appointment.is_publish",
        source="akshare_provider.get_report_appointment -> eastmoney datacenter-web",
        update_frequency="quarterly",
        freshness_requirement="公告发布后可见",
        coverage_scope="财报预约辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="财报预约是否已披露字段",
    ),
    # -----------------------------------------------------------------------
    # P1-1: daily_basic 估值补源字段（hard_filter_ready=False，仅作辅助信号）
    # -----------------------------------------------------------------------
    "daily_basic.pe_ttm": FieldDataContract(
        field_key="daily_basic.pe_ttm",
        source="eastmoney_ulist(f9) / xueqiu_screener -> daily_basic_snapshots",
        update_frequency="daily",
        freshness_requirement="当日盘后到次日开盘",
        coverage_scope="daily_basic 估值辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="市盈率(TTM)；东财 ulist f9 为主，雪球 Screener 为补充",
    ),
    "daily_basic.pb": FieldDataContract(
        field_key="daily_basic.pb",
        source="eastmoney_ulist(f23) / xueqiu_screener -> daily_basic_snapshots",
        update_frequency="daily",
        freshness_requirement="当日盘后到次日开盘",
        coverage_scope="daily_basic 估值辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="市净率；东财 ulist f23 为主，雪球 Screener 为补充",
    ),
    "daily_basic.ps_ttm": FieldDataContract(
        field_key="daily_basic.ps_ttm",
        source="xueqiu_screener -> daily_basic_snapshots",
        update_frequency="daily",
        freshness_requirement="当日盘后到次日开盘",
        coverage_scope="daily_basic 估值辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="市销率(TTM)；仅雪球 Screener 提供",
    ),
    "daily_basic.total_shares": FieldDataContract(
        field_key="daily_basic.total_shares",
        source="xueqiu_screener / baostock -> daily_basic_snapshots",
        update_frequency="daily",
        freshness_requirement="当日盘后到次日开盘",
        coverage_scope="daily_basic 股本辅助字段",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="总股本（股）；雪球 Screener 为主，baostock 为补充",
    ),
    "daily_basic.float_shares": FieldDataContract(
        field_key="daily_basic.float_shares",
        source="xueqiu_screener / baostock -> daily_basic_snapshots",
        update_frequency="daily",
        freshness_requirement="当日盘后到次日开盘",
        coverage_scope="daily_basic 股本辅助字段",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="流通股本（股）；雪球 Screener 为主，baostock 为补充",
    ),
    # -----------------------------------------------------------------------
    # P1-2: 新闻覆盖采集字段（hard_filter_ready=False，第一阶段仅作软信号）
    # -----------------------------------------------------------------------
    "news_coverage.stock_news_count": FieldDataContract(
        field_key="news_coverage.stock_news_count",
        source="news_provider (akshare stock_news_em / sina fallback)",
        update_frequency="intraday",
        freshness_requirement="盘中 ≤ 15 分钟，盘后当日有效",
        coverage_scope="个股新闻覆盖软信号",
        missing_behavior="缺失时跳过，不阻断事件评分",
        hard_filter_ready=False,
        description="个股新闻条数；第一阶段仅作软信号，不进硬过滤链路",
    ),
    "news_coverage.market_news_count": FieldDataContract(
        field_key="news_coverage.market_news_count",
        source="news_provider (eastmoney 快讯 / sina 滚动新闻 fallback)",
        update_frequency="intraday",
        freshness_requirement="盘中 ≤ 15 分钟，盘后当日有效",
        coverage_scope="市场级财经快讯覆盖软信号",
        missing_behavior="缺失时跳过，不阻断事件评分",
        hard_filter_ready=False,
        description="市场级财经快讯条数；第一阶段仅作软信号，不进硬过滤链路",
    ),
}


REASON_CODE_DB_SESSION_MISSING = "db_session_missing"
REASON_CODE_TABLE_MISSING_OR_QUERY_ERROR = "table_missing_or_query_error"
REASON_CODE_DAILY_BARS_MISSING = "daily_bars_missing"
REASON_CODE_SECURITY_INSTRUMENTS_MISSING = "security_instruments_missing"
REASON_CODE_CLOSE_MISSING = "close_missing"
REASON_CODE_SHARES_MISSING = "shares_missing"
REASON_CODE_MIN_MARKET_CAP_NOT_CONFIGURED = "min_market_cap_not_configured"
REASON_CODE_EXECUTION_PREFILTER_SELECTION_FILTERS_ONLY = (
    "execution_prefilter_selection_filters_only"
)
REASON_CODE_UNKNOWN = "unknown"


def _to_normalized_reason_text(payload: dict[str, Any]) -> str:
    runtime_note = str(payload.get("runtime_note") or "")
    description = str(payload.get("description") or "")
    source = str(payload.get("source") or "")
    field_key = str(payload.get("field_key") or "")
    return " ".join((runtime_note, description, source, field_key)).strip().lower()


def classify_contract_violation_reason_code(payload: dict[str, Any]) -> str:
    text = _to_normalized_reason_text(payload)
    field_key = str(payload.get("field_key") or "").strip().lower()

    if not text:
        return REASON_CODE_UNKNOWN

    if "缺少数据库会话" in text or "database session" in text or "db session" in text:
        return REASON_CODE_DB_SESSION_MISSING

    if (
        "selection_filters_only" in text
        or "execution_prefilter" in text
        or "执行预筛" in text
    ):
        return REASON_CODE_EXECUTION_PREFILTER_SELECTION_FILTERS_ONLY

    if "min_market_cap" in text and (
        "未配置" in text or "not_configured" in text or "not configured" in text
    ):
        return REASON_CODE_MIN_MARKET_CAP_NOT_CONFIGURED

    if "close" in text and ("缺失" in text or "missing" in text):
        return REASON_CODE_CLOSE_MISSING

    if (
        "shares" in text
        or "股本" in text
        or "total_shares" in text
        or "float_shares" in text
    ) and ("缺失" in text or "missing" in text):
        return REASON_CODE_SHARES_MISSING

    if "security_instruments" in text and (
        "缺失" in text
        or "missing" in text
        or "不可用" in text
        or "not exist" in text
        or "does not exist" in text
    ):
        return REASON_CODE_SECURITY_INSTRUMENTS_MISSING

    if "daily_bars" in text and (
        "缺失" in text
        or "missing" in text
        or "不可用" in text
        or "覆盖不足" in text
        or "为空" in text
        or "not exist" in text
        or "does not exist" in text
    ):
        return REASON_CODE_DAILY_BARS_MISSING

    if (
        "does not exist" in text
        or "not exist" in text
        or "查询异常" in text
        or "query" in text
        or "sqlalchemy" in text
    ):
        return REASON_CODE_TABLE_MISSING_OR_QUERY_ERROR

    if field_key.startswith("daily_bars."):
        return REASON_CODE_DAILY_BARS_MISSING
    if field_key.startswith("security_instruments."):
        return REASON_CODE_SECURITY_INSTRUMENTS_MISSING

    return REASON_CODE_UNKNOWN


def get_field_contract(field_key: str) -> FieldDataContract | None:
    return FIELD_DATA_CONTRACTS.get(field_key)


def build_field_contract_dicts(field_keys: list[str]) -> list[dict[str, Any]]:
    contracts: list[dict[str, Any]] = []
    for field_key in field_keys:
        contract = get_field_contract(field_key)
        if contract is None:
            continue
        contracts.append(contract.to_dict())
    return contracts


def build_field_contract_runtime_dict(
    field_key: str,
    *,
    runtime_status: str,
    runtime_note: str | None = None,
) -> dict[str, Any] | None:
    contract = get_field_contract(field_key)
    if contract is None:
        return None
    payload = contract.to_dict()
    payload["runtime_status"] = runtime_status
    if runtime_note:
        payload["runtime_note"] = runtime_note
    return payload


def summarize_field_contracts(contracts: list[dict[str, Any]] | None) -> dict[str, Any]:
    items = list(contracts or [])
    total = len(items)
    ready_count = 0
    degraded_count = 0
    unknown_count = 0
    for item in items:
        status = str((item or {}).get("runtime_status") or "").strip().lower()
        if status == "ready":
            ready_count += 1
        elif status == "degraded":
            degraded_count += 1
        else:
            unknown_count += 1
    coverage_ratio = (ready_count / total) if total > 0 else None
    return {
        "total_count": total,
        "ready_count": ready_count,
        "degraded_count": degraded_count,
        "unknown_count": unknown_count,
        "coverage_ratio": coverage_ratio,
        "overall_status": "degraded" if degraded_count > 0 else "ready",
    }


def summarize_contract_violation_audit(
    contracts: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    items = list(contracts or [])
    degraded_items: list[dict[str, Any]] = []
    ready_fields: list[str] = []
    unknown_fields: list[str] = []

    for item in items:
        payload = item or {}
        field_key = str(payload.get("field_key") or "").strip()
        status = str(payload.get("runtime_status") or "").strip().lower()
        if status == "degraded":
            degraded_items.append(payload)
        elif status == "ready":
            if field_key:
                ready_fields.append(field_key)
        else:
            if field_key:
                unknown_fields.append(field_key)

    degraded_fields = [
        str(payload.get("field_key") or "").strip()
        for payload in degraded_items
        if str(payload.get("field_key") or "").strip()
    ]
    degraded_sources = sorted(
        {
            str(payload.get("source") or "").strip()
            for payload in degraded_items
            if str(payload.get("source") or "").strip()
        }
    )

    reason_counter: Counter[str] = Counter()
    reason_code_counter: Counter[str] = Counter()
    reason_codes_by_field: dict[str, set[str]] = {}
    for payload in degraded_items:
        field_key = str(payload.get("field_key") or "").strip()
        reason_code = classify_contract_violation_reason_code(payload)
        reason_code_counter[reason_code] += 1
        if field_key:
            reason_codes_by_field.setdefault(field_key, set()).add(reason_code)

        reason = str(
            payload.get("runtime_note") or payload.get("description") or ""
        ).strip()
        if reason:
            reason_counter[reason] += 1

    top_reasons = [
        {"reason": reason, "count": count}
        for reason, count in reason_counter.most_common(5)
    ]
    top_reason_codes = [
        {"reason_code": reason_code, "count": count}
        for reason_code, count in reason_code_counter.most_common(5)
    ]
    reason_code_counts = {
        reason_code: count for reason_code, count in reason_code_counter.most_common()
    }
    degraded_reason_codes_by_field = {
        field_key: sorted(reason_codes)
        for field_key, reason_codes in sorted(reason_codes_by_field.items())
    }

    overall_status = "ready"
    if degraded_fields:
        overall_status = "degraded"
    elif unknown_fields:
        overall_status = "unknown"

    return {
        "overall_status": overall_status,
        "violation_count": len(degraded_fields),
        "degraded_fields": degraded_fields,
        "degraded_sources": degraded_sources,
        "top_reasons": top_reasons,
        "top_reason_codes": top_reason_codes,
        "reason_code_counts": reason_code_counts,
        "degraded_reason_codes_by_field": degraded_reason_codes_by_field,
        "ready_fields": sorted(set(ready_fields)),
        "unknown_fields": sorted(set(unknown_fields)),
    }


def summarize_contract_violation_audit_matrix(
    contracts: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    items = list(contracts or [])
    degraded_items = [
        (item or {})
        for item in items
        if str((item or {}).get("runtime_status") or "").strip().lower() == "degraded"
    ]

    source_counter: Counter[str] = Counter()
    field_counter: Counter[str] = Counter()
    reason_code_counter: Counter[str] = Counter()

    reason_codes_by_source: dict[str, Counter[str]] = {}
    reason_codes_by_field: dict[str, Counter[str]] = {}
    fields_by_source: dict[str, set[str]] = {}
    sources_by_field: dict[str, set[str]] = {}
    fields_by_reason_code: dict[str, set[str]] = {}
    sources_by_reason_code: dict[str, set[str]] = {}

    for payload in degraded_items:
        source = str(payload.get("source") or "").strip()
        field_key = str(payload.get("field_key") or "").strip()
        reason_code = classify_contract_violation_reason_code(payload)

        if source:
            source_counter[source] += 1
            reason_codes_by_source.setdefault(source, Counter())[reason_code] += 1
        if field_key:
            field_counter[field_key] += 1
            reason_codes_by_field.setdefault(field_key, Counter())[reason_code] += 1
        reason_code_counter[reason_code] += 1

        if source and field_key:
            fields_by_source.setdefault(source, set()).add(field_key)
            sources_by_field.setdefault(field_key, set()).add(source)
        if field_key:
            fields_by_reason_code.setdefault(reason_code, set()).add(field_key)
        if source:
            sources_by_reason_code.setdefault(reason_code, set()).add(source)

    source_matrix = [
        {
            "key": key,
            "violation_count": count,
            "reason_code_counts": {
                code: code_count
                for code, code_count in sorted(
                    reason_codes_by_source.get(key, Counter()).items(),
                    key=lambda x: (-x[1], x[0]),
                )
            },
            "fields": sorted(fields_by_source.get(key, set())),
        }
        for key, count in sorted(source_counter.items(), key=lambda x: (-x[1], x[0]))
    ]

    field_matrix = [
        {
            "key": key,
            "violation_count": count,
            "reason_code_counts": {
                code: code_count
                for code, code_count in sorted(
                    reason_codes_by_field.get(key, Counter()).items(),
                    key=lambda x: (-x[1], x[0]),
                )
            },
            "sources": sorted(sources_by_field.get(key, set())),
        }
        for key, count in sorted(field_counter.items(), key=lambda x: (-x[1], x[0]))
    ]

    reason_code_matrix = [
        {
            "key": key,
            "violation_count": count,
            "fields": sorted(fields_by_reason_code.get(key, set())),
            "sources": sorted(sources_by_reason_code.get(key, set())),
        }
        for key, count in sorted(
            reason_code_counter.items(), key=lambda x: (-x[1], x[0])
        )
    ]

    return {
        "violation_count": len(degraded_items),
        "source_matrix": source_matrix,
        "field_matrix": field_matrix,
        "reason_code_matrix": reason_code_matrix,
    }
