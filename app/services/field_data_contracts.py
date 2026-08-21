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
        source=(
            "gm_provider.get_stock_list -> security_instruments / stock_list cache；"
            "空洞由退役的 stockdb_mcp get_all_securities.start_date 只补空不覆盖（2026-08-20 退役）"
        ),
        update_frequency="daily",
        freshness_requirement="24h",
        coverage_scope="A股股票列表；主板基础池过滤前可直接使用",
        missing_behavior="字段整体不可用时降级跳过上市天数过滤；单标的缺失时剔除该标的",
        description="支撑 selection_filters.exclude_new_listing_days_lt",
    ),
    "daily_bars.turnover_rate": FieldDataContract(
        field_key="daily_bars.turnover_rate",
        source="akshare_provider.get_daily_bars -> daily_bars；缺失时可由 StockDB 原始日k 补非价格字段",
        update_frequency="daily",
        freshness_requirement="最近10个交易日有覆盖",
        coverage_scope="执行候选池的近10日日线聚合",
        missing_behavior="表缺失或覆盖不足时降级为 selection_filters_only",
        description="支撑 execution_prefilter 最近10日平均换手率与达标天数计算",
    ),
    "minute_bars.stockdb_1m_shadow": FieldDataContract(
        field_key="minute_bars.stockdb_1m_shadow",
        source="StockDBProvider.get_minute_bars -> bridge /stockdb/minute-bars（experimental/shadow）",
        update_frequency="daily_after_close",
        freshness_requirement="仅已结束交易日；trade_day_lag<=2",
        coverage_scope="盘后历史分钟线影子采样；不进入盘中 realtime 主链，默认不写 minute_bars",
        missing_behavior="开关关闭或数据不可用时静默跳过",
        hard_filter_ready=False,
        description="StockDB 原始 1m 影子 lane；未通过 5 日验收前不得宣称已启用写库",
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
    "performance_forecast.predict_finance": FieldDataContract(
        field_key="performance_forecast.predict_finance",
        source="sector.get_performance_forecast_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="公告发布后可见",
        coverage_scope="业绩预告辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="业绩预告财务指标描述字段",
    ),
    "performance_forecast.predict_amt_lower": FieldDataContract(
        field_key="performance_forecast.predict_amt_lower",
        source="sector.get_performance_forecast_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="公告发布后可见",
        coverage_scope="业绩预告辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="业绩预告下限字段",
    ),
    "performance_forecast.predict_amt_upper": FieldDataContract(
        field_key="performance_forecast.predict_amt_upper",
        source="sector.get_performance_forecast_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="公告发布后可见",
        coverage_scope="业绩预告辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="业绩预告上限字段",
    ),
    "performance_forecast.notice_date": FieldDataContract(
        field_key="performance_forecast.notice_date",
        source="sector.get_performance_forecast_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="公告发布后可见",
        coverage_scope="业绩预告辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="业绩预告公告日期字段",
    ),
    "report_appointment.first_appoint_date": FieldDataContract(
        field_key="report_appointment.first_appoint_date",
        source="sector.get_report_appointment_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="公告发布后可见",
        coverage_scope="财报预约辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="财报预约首次预约日期字段",
    ),
    "report_appointment.actual_publish_date": FieldDataContract(
        field_key="report_appointment.actual_publish_date",
        source="sector.get_report_appointment_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="公告发布后可见",
        coverage_scope="财报预约辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="财报预约实际披露日期字段",
    ),
    "report_appointment.is_publish": FieldDataContract(
        field_key="report_appointment.is_publish",
        source="sector.get_report_appointment_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="公告发布后可见",
        coverage_scope="财报预约辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="财报预约是否已披露字段",
    ),
    "performance_forecast.predict_type": FieldDataContract(
        field_key="performance_forecast.predict_type",
        source="sector.get_performance_forecast_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="公告发布后可见",
        coverage_scope="业绩预告辅助信号",
        missing_behavior="缺失时 MISSING/DEGRADED，不进入硬过滤",
        hard_filter_ready=False,
        description="业绩预告方向枚举",
    ),
    "performance_forecast.predict_finance_code": FieldDataContract(
        field_key="performance_forecast.predict_finance_code",
        source="sector.get_performance_forecast_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="公告发布后可见",
        coverage_scope="业绩预告辅助信号",
        missing_behavior="缺失时退化为指标名",
        hard_filter_ready=False,
        description="业绩预告指标行键",
    ),
    "performance_forecast.predict_ratio_lower": FieldDataContract(
        field_key="performance_forecast.predict_ratio_lower",
        source="sector.get_performance_forecast_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="公告发布后可见",
        coverage_scope="业绩预告辅助信号",
        missing_behavior="缺失时不加成",
        hard_filter_ready=False,
        description="同比比例下限（百分点）",
    ),
    "performance_forecast.predict_ratio_upper": FieldDataContract(
        field_key="performance_forecast.predict_ratio_upper",
        source="sector.get_performance_forecast_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="公告发布后可见",
        coverage_scope="业绩预告辅助信号",
        missing_behavior="缺失时不加成",
        hard_filter_ready=False,
        description="同比比例上限（百分点）",
    ),
    "performance_forecast.add_amp_lower": FieldDataContract(
        field_key="performance_forecast.add_amp_lower",
        source="sector.get_performance_forecast_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="公告发布后可见",
        coverage_scope="业绩预告辅助信号",
        missing_behavior="缺失时仅审计",
        hard_filter_ready=False,
        description="增幅下限（百分点）",
    ),
    "performance_forecast.add_amp_upper": FieldDataContract(
        field_key="performance_forecast.add_amp_upper",
        source="sector.get_performance_forecast_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="公告发布后可见",
        coverage_scope="业绩预告辅助信号",
        missing_behavior="缺失时仅审计",
        hard_filter_ready=False,
        description="增幅上限（百分点）",
    ),
    "performance_forecast.preyear_same_period": FieldDataContract(
        field_key="performance_forecast.preyear_same_period",
        source="sector.get_performance_forecast_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="公告发布后可见",
        coverage_scope="业绩预告辅助信号",
        missing_behavior="缺失时保持空值",
        hard_filter_ready=False,
        description="上年同期金额（元）",
    ),
    "performance_forecast.is_latest": FieldDataContract(
        field_key="performance_forecast.is_latest",
        source="sector.get_performance_forecast_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="公告发布后可见",
        coverage_scope="业绩预告辅助信号",
        missing_behavior="缺失时保持空值",
        hard_filter_ready=False,
        description="当前版本状态",
    ),
    "performance_forecast.forecast_state": FieldDataContract(
        field_key="performance_forecast.forecast_state",
        source="sector.get_performance_forecast_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="公告发布后可见",
        coverage_scope="业绩预告辅助信号",
        missing_behavior="缺失时保持空值",
        hard_filter_ready=False,
        description="公告状态",
    ),
    "performance_forecast.predict_content": FieldDataContract(
        field_key="performance_forecast.predict_content",
        source="sector.get_performance_forecast_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="公告发布后可见",
        coverage_scope="业绩预告辅助信号",
        missing_behavior="只用于审计，不送 LLM",
        hard_filter_ready=False,
        description="公告审计文本",
    ),
    "report_appointment.effective_appoint_date": FieldDataContract(
        field_key="report_appointment.effective_appoint_date",
        source="sector.get_report_appointment_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="当前报告期快照",
        coverage_scope="财报预约辅助信号",
        missing_behavior="缺失时退化首次预约日并 DEGRADED",
        hard_filter_ready=False,
        description="当前有效预约日",
    ),
    "report_appointment.first_change_date": FieldDataContract(
        field_key="report_appointment.first_change_date",
        source="sector.get_report_appointment_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="当前报告期快照",
        coverage_scope="财报预约辅助信号",
        missing_behavior="缺失时无法审计变更轨迹",
        hard_filter_ready=False,
        description="第一次变更日",
    ),
    "report_appointment.second_change_date": FieldDataContract(
        field_key="report_appointment.second_change_date",
        source="sector.get_report_appointment_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="当前报告期快照",
        coverage_scope="财报预约辅助信号",
        missing_behavior="缺失时无法审计变更轨迹",
        hard_filter_ready=False,
        description="第二次变更日",
    ),
    "report_appointment.third_change_date": FieldDataContract(
        field_key="report_appointment.third_change_date",
        source="sector.get_report_appointment_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="当前报告期快照",
        coverage_scope="财报预约辅助信号",
        missing_behavior="缺失时无法审计变更轨迹",
        hard_filter_ready=False,
        description="第三次变更日",
    ),
    "report_appointment.appoint_change_days": FieldDataContract(
        field_key="report_appointment.appoint_change_days",
        source="sector.get_report_appointment_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="当前报告期快照",
        coverage_scope="财报预约辅助信号",
        missing_behavior="缺失时仅审计",
        hard_filter_ready=False,
        description="上游预约变更天数",
    ),
    "report_appointment.residual_days": FieldDataContract(
        field_key="report_appointment.residual_days",
        source="sector.get_report_appointment_market -> eastmoney datacenter-web",
        update_frequency="daily",
        freshness_requirement="当前报告期快照",
        coverage_scope="财报预约辅助信号",
        missing_behavior="缺失时仅审计",
        hard_filter_ready=False,
        description="上游剩余天数",
    ),
    # -----------------------------------------------------------------------
    # P1-1: daily_basic 估值补源字段（hard_filter_ready=False，仅作辅助信号）
    # -----------------------------------------------------------------------
    "daily_basic.pe_ttm": FieldDataContract(
        field_key="daily_basic.pe_ttm",
        source="xueqiu_screener -> daily_basic_snapshots",
        update_frequency="daily",
        freshness_requirement="当日盘后到次日开盘",
        coverage_scope="daily_basic 估值辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="市盈率(TTM)；仅雪球 Screener 提供",
    ),
    "daily_basic.pb": FieldDataContract(
        field_key="daily_basic.pb",
        source="xueqiu_screener -> daily_basic_snapshots",
        update_frequency="daily",
        freshness_requirement="当日盘后到次日开盘",
        coverage_scope="daily_basic 估值辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="市净率；仅雪球 Screener 提供",
    ),
    "daily_basic.ps_ttm": FieldDataContract(
        field_key="daily_basic.ps_ttm",
        source=(
            "xueqiu_screener / 退役的 stockdb_mcp get_fundamentals(valuation).ps_ratio "
            "-> daily_basic_snapshots"
        ),
        update_frequency="daily",
        freshness_requirement="当日盘后到次日开盘",
        coverage_scope="daily_basic 估值辅助信号",
        missing_behavior="缺失时保持空值，不进入硬过滤",
        hard_filter_ready=False,
        description="市销率(TTM)；雪球 Screener 与 StockDB MCP 估值并列主源（5 日比对后择优）",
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
    "money_flow_daily.net_amount_main": FieldDataContract(
        field_key="money_flow_daily.net_amount_main",
        # 退役（2026-08-20）
        # source 行更新：stockdb_mcp get_money_flow（已退役）→ money_flow_daily；缺口由 Eastmoney fflow/daykline 补齐（source=eastmoney_fflow）,
        update_frequency="daily_after_close",
        freshness_requirement="T-1；data_asof_date 交易日 lag<=2，超阈值按 MISSING_DATA",
        coverage_scope="候选池个股主力净额；money_flow_main 因子低频确认信号",
        missing_behavior="镜像缺失或陈旧时因子返回 MISSING_DATA，不用陈旧值冒充新值",
        hard_filter_ready=False,
        description=(
            "MCP 为主源，东财 push2test/push2delay 仅作 gap-fill fallback；消费方只读镜像，绝不直连上游。"
            "单位为万元（聚宽口径），东财 fflow 元值写入前除以 1e4，"
            "消费方阈值（如 money_flow_confirm_min）必须按万元设定"
        ),
    ),
    "tick_data.stockdb_mcp": FieldDataContract(
        # 退役（2026-08-20）：stockdb_mcp tick 已下线
        
        field_key="tick_data.stockdb_mcp",
        source="StockDB MCP get_ticks -> ITickProvider -> TickDataCoordinator",
        update_frequency="intraday_on_demand",
        freshness_requirement="仅目标交易日；当日 latest tick 相对 CST now lag<=15min",
        coverage_scope="4 个 tick 策略的 ABR/流动性因子；进程内缓存，不落生产表",
        missing_behavior="policy_denied、source cooldown、超时、陈旧、预算/轮转未覆盖时返回 MISSING_DATA",
        hard_filter_ready=False,
        description=(
            "volume 为日内累计成交量（手），按时间排序后固定 diff().clip(lower=0) "
            "得到区间量；有一档报价时靠档判方向，否则用价格变动，禁止按笔数替代"
        ),
    ),
    "tick_data.eastmoney_details": FieldDataContract(
        field_key="tick_data.eastmoney_details",
        source="Eastmoney push2test/push2delay stock/details/get -> ITickProvider fallback -> TickDataCoordinator",
        update_frequency="intraday_on_demand",
        freshness_requirement="仅当日；历史日期禁止回退；latest tick 相对 CST now lag<=15min",
        coverage_scope="StockDB MCP 不可用时为同一 4 个 tick 策略提供当日逐笔；进程内缓存，不落生产表",
        missing_behavior="两可用 host 均失败、解析为空、陈旧、协调器预算/轮转未覆盖时返回 MISSING_DATA",
        hard_filter_ready=False,
        description=(
            "trade_volume 为单笔成交量（手），volume 为累计成交量（手），"
            "bs=1/2/4 分别为主动买/主动卖/中性或集合竞价；ABR 剔除 bs=4"
        ),
    ),
    "billboard_daily.stockdb_mcp": FieldDataContract(
        # 退役（2026-08-20）：stockdb_mcp billboard 写入已下线
        
        field_key="billboard_daily.stockdb_mcp",
        source="stockdb_mcp get_billboard_list -> billboard_daily；MCP 0 行时由 Eastmoney datacenter-web 席位镜像补齐（source=eastmoney_billboard）",
        update_frequency="daily_after_close",
        freshness_requirement="T-1 全市场单次；data_asof_date=交易日",
        coverage_scope="龙虎榜含营业部明细；与 AkShare 并行比对 5 个交易日",
        missing_behavior="镜像缺失时龙虎榜维度仍走 AkShare 主源",
        hard_filter_ready=False,
        description="金额单位为元；Eastmoney 同时写 ALL 汇总行与 buy/sell 席位行，AkShare 仍为消费主源",
    ),
    "index_weight_snapshots.stockdb_mcp": FieldDataContract(
        # 退役（2026-08-20）：stockdb_mcp 索引权重写入已下线
        
        field_key="index_weight_snapshots.stockdb_mcp",
        source="stockdb_mcp get_index_weights -> index_weight_snapshots",
        update_frequency="monthly",
        freshness_requirement="月度权重快照；无历史源可比对",
        coverage_scope="指数权重（唯一源=主源；Tushare 40203 / csindex 仅快照均不可用）",
        missing_behavior="缺失时该维度不可用，与接入前现状一致",
        hard_filter_ready=False,
        description="指数权重镜像；无消费方硬过滤依赖",
    ),
    "index_constituent_events.stockdb_mcp": FieldDataContract(
        # 退役（2026-08-20）：stockdb_mcp 索引成分写入已下线
        
        field_key="index_constituent_events.stockdb_mcp",
        source="stockdb_mcp get_index_stocks(date) 跨期 diff -> index_constituent_events",
        update_frequency="monthly",
        freshness_requirement="月末成分 diff；effective_date 为快照日",
        coverage_scope="指数调仓事件（add/remove）；index_rebalance 解冻评估输入",
        missing_behavior="无事件时不产出行，策略保持 not_triggered",
        hard_filter_ready=False,
        description="唯一可得的调仓事件源；解冻需 index_rebalance_score 非零分布",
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
