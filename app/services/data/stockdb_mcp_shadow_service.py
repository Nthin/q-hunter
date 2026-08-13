"""StockDB MCP 影子评估与 Phase 0 探测（plan §5/§6）。

只读评估，不写生产表：
- Phase 0：12 个候选工具逐项探测，记录延迟/新鲜度/**按日最终成功率**；
- Phase 1/2：镜像覆盖率、与旧源口径 diff（龙虎榜 vs AkShare、估值 vs 雪球）；
- verdict：按 plan §6 验收标准给出 5 日按日成功率 ≥80% 的结论与阻塞项。

对"现有源可用率为 0"的维度（资金流 / 指数权重），按"净改善"评估，不设一票否决阈值。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.core.config import settings
from app.db.engine import SessionLocal
from app.services.data import stockdb_mcp_mirror_store as store
from app.services.data.provider_base import ProviderStatus
from app.services.data.stockdb_mcp_provider import StockDBMcpProvider

logger = logging.getLogger("data.stockdb_mcp_shadow")
_CST = ZoneInfo("Asia/Shanghai")

PROBE_SYMBOL = "600633"
PROBE_SYMBOL_ALT = "000001"
PROBE_INDEX = "000300"

# Phase 0 候选工具（plan §5：12 个候选工具）
CANDIDATE_TOOLS = (
    "money_flow",
    "all_securities",
    "security_info",
    "billboard",
    "is_st",
    "index_weights",
    "index_stocks",
    "industry",
    "valuation",
    "ticks",
    "call_auction",
    "mtss",
)

# 仅研究用途（P2，不进生产链路）：不计入 Phase 0 验收分母，
# 否则 P0/P1 全绿的夜晚也会被研究类接口拉到 0.80 以下。
RESEARCH_ONLY_TOOLS = frozenset({"ticks", "call_auction", "mtss"})
ACCEPTANCE_TOOLS = tuple(t for t in CANDIDATE_TOOLS if t not in RESEARCH_ONLY_TOOLS)

# 现有源可用率为 0 的维度：任何 >0 的成功率都是净改善，不设一票否决阈值
NET_IMPROVEMENT_DIMENSIONS = frozenset({"money_flow", "index_weights", "index_stocks"})

_PROBE_CACHE_PREFIX = "stockdb_mcp_probe"
_BILLBOARD_DIFF_CACHE_PREFIX = "stockdb_mcp_billboard_diff"
_VALUATION_FILL_CACHE_PREFIX = "stockdb_mcp_valuation_fill"
_VALUATION_DIFF_CACHE_PREFIX = "stockdb_mcp_valuation_diff"
# 估值值级比对达标线：抽样平均相对差 ≤5%（同为 ps_ttm 口径应高度一致）
_VALUATION_DIFF_MAX_MEAN_REL = 0.05
# 龙虎榜值级比对最小样本（plan §6.3 步骤 5）
_BILLBOARD_VALUE_COMPARE_MIN_SAMPLES = 10
# 探测证据保留 15 天，覆盖 5 个交易日窗口 + 节假日
_PROBE_CACHE_TTL_SECONDS = 15 * 24 * 3600
_ACCEPTANCE_DAILY_SUCCESS_RATE = 0.8
_ACCEPTANCE_REQUIRED_DAYS = 5


def _completed_trade_dates(max_days: int) -> list[str]:
    """用工作日近似交易日；跳过当日未收盘。"""
    now = datetime.now(_CST)
    cursor = now.date() if now.hour >= 16 else now.date() - timedelta(days=1)
    out: list[str] = []
    guard = 0
    while len(out) < max_days and guard < max_days * 4:
        guard += 1
        if cursor.weekday() < 5:
            out.append(cursor.isoformat())
        cursor -= timedelta(days=1)
    return list(reversed(out))


class StockDBMcpShadowService:
    """MCP 接入观察：探测矩阵 + 镜像覆盖 + 与旧源 diff + 验收 verdict。"""

    def __init__(self, provider: StockDBMcpProvider | None = None) -> None:
        # 观察/探测路径只读不落正式表：旁路 P1 子开关（否则默认配置下
        # billboard/valuation/index 探测恒 UNAVAILABLE，Phase 0 上限 5/9）。
        # 总开关/预算/熔断/限速护栏仍然生效。
        self._provider = provider or StockDBMcpProvider(bypass_dimension_switches=True)

    @property
    def provider(self) -> StockDBMcpProvider:
        return self._provider

    # ------------------------------------------------------------------
    # 配置快照
    # ------------------------------------------------------------------

    def enabled_snapshot(self) -> dict[str, Any]:
        return {
            "stockdb_mcp_enabled": settings.stockdb_mcp_enabled,
            "stockdb_mcp_base_url": settings.stockdb_mcp_base_url,
            "stockdb_mcp_daily_budget": settings.stockdb_mcp_daily_budget,
            "stockdb_mcp_min_interval_seconds": settings.stockdb_mcp_min_interval_seconds,
            "stockdb_mcp_circuit_failure_threshold": (
                settings.stockdb_mcp_circuit_failure_threshold
            ),
            "stockdb_mcp_circuit_cooldown_seconds": (
                settings.stockdb_mcp_circuit_cooldown_seconds
            ),
            "mirror_window": (
                f"{settings.stockdb_mcp_mirror_start_hour:02d}:"
                f"{settings.stockdb_mcp_mirror_start_minute:02d}"
                f" -> 次日 {settings.stockdb_mcp_mirror_deadline_hour:02d}:"
                f"{settings.stockdb_mcp_mirror_deadline_minute:02d}"
                f"（每 {settings.stockdb_mcp_mirror_retry_interval_minutes} 分钟重试）"
            ),
            "money_flow_max_lag_days": settings.stockdb_mcp_money_flow_max_lag_days,
            "valuation_max_lag_days": settings.stockdb_mcp_valuation_max_lag_days,
            "dimension_switches": {
                "money_flow": settings.stockdb_mcp_money_flow_enabled,
                "listed_date": settings.stockdb_mcp_listed_date_enabled,
                "billboard": settings.stockdb_mcp_billboard_enabled,
                "billboard_prefer_mirror": settings.stockdb_mcp_billboard_prefer_mirror,
                "valuation": settings.stockdb_mcp_valuation_enabled,
                "index": settings.stockdb_mcp_index_enabled,
                "st_check": settings.stockdb_mcp_st_check_enabled,
                "industry_diag": settings.stockdb_mcp_industry_diag_enabled,
                "tick": settings.stockdb_mcp_tick_enabled,
            },
            "mirror_session_budget": settings.stockdb_mcp_mirror_session_budget,
            "daily_budget": settings.stockdb_mcp_daily_budget,
            "tick_daily_budget": settings.stockdb_mcp_tick_daily_budget,
        }

    # ------------------------------------------------------------------
    # Phase 0 探测矩阵
    # ------------------------------------------------------------------

    def probe_candidate_tools(self, trade_date: str | None = None) -> dict[str, Any]:
        """12 个候选工具逐项探测；单票限速，不做全市场逐票扫描。"""
        target = store.to_date(trade_date) or store.to_date(
            _completed_trade_dates(1)[0]
        )
        assert target is not None
        target_iso = target.isoformat()
        prev_month_end = target.replace(day=1) - timedelta(days=1)

        probes: dict[str, Any] = {}
        runners = {
            "money_flow": lambda: self._provider.get_money_flow(
                PROBE_SYMBOL_ALT, (target - timedelta(days=5)).isoformat(), target_iso
            ),
            "all_securities": self._provider.get_all_securities,
            "security_info": lambda: self._provider.get_security_info(PROBE_SYMBOL),
            "billboard": lambda: self._provider.get_billboard_list(
                target_iso, target_iso
            ),
            "is_st": lambda: self._provider.get_is_st(
                PROBE_SYMBOL, target_iso, target_iso
            ),
            "index_weights": lambda: self._provider.get_index_weights(
                PROBE_INDEX, prev_month_end.isoformat()
            ),
            "index_stocks": lambda: self._provider.get_index_stocks(
                PROBE_INDEX, target_iso
            ),
            "industry": lambda: self._provider.get_industry(PROBE_SYMBOL, target_iso),
            "valuation": lambda: self._provider.get_valuation_fundamentals(
                [PROBE_SYMBOL, PROBE_SYMBOL_ALT], target_iso
            ),
            "ticks": lambda: self._provider.get_ticks(
                PROBE_SYMBOL_ALT, f"{target_iso} 15:00:00", 3
            ),
            "call_auction": lambda: self._provider.get_call_auction(
                PROBE_SYMBOL, target_iso, target_iso
            ),
            "mtss": lambda: self._provider.get_mtss(
                "600000", (target - timedelta(days=5)).isoformat(), target_iso
            ),
        }

        for name in CANDIDATE_TOOLS:
            runner = runners[name]
            try:
                result = runner()
            except Exception as exc:
                probes[name] = {
                    "status": "exception",
                    "error": f"{type(exc).__name__}: {exc}",
                    "ok": False,
                }
                continue
            entry = {
                "status": result.status.value,
                "ok": result.status == ProviderStatus.OK,
                "elapsed_ms": result.query_info.get("elapsed_ms"),
                "row_count": result.query_info.get("row_count"),
                "reason": result.degrade_reason or result.error_message,
                "net_improvement_dimension": name in NET_IMPROVEMENT_DIMENSIONS,
            }
            if name == "money_flow" and entry["ok"]:
                # §6 验收的是 T-1 新鲜度：区间查询返回任意历史行不算成功，
                # 必须拿到目标交易日行，否则数据持续陈旧也会"5 日达标"
                latest = None
                for row in result.data or []:
                    row_date = store.to_date(
                        row.get("date") or row.get("trade_date") or row.get("day")
                    )
                    if row_date and (latest is None or row_date > latest):
                        latest = row_date
                entry["latest_date"] = latest.isoformat() if latest else None
                entry["fresh"] = bool(latest and latest >= target)
                if not entry["fresh"]:
                    entry["ok"] = False
                    entry["reason"] = (
                        f"数据陈旧：最新 {entry['latest_date']} < 目标 {target_iso}"
                    )
            probes[name] = entry

        ok_count = sum(
            1
            for name, entry in probes.items()
            if name in ACCEPTANCE_TOOLS and entry.get("ok")
        )
        payload = {
            "trade_date": target_iso,
            "probed_at": datetime.now(_CST).isoformat(timespec="seconds"),
            "tool_count": len(CANDIDATE_TOOLS),
            "acceptance_tool_count": len(ACCEPTANCE_TOOLS),
            "ok_count": ok_count,
            # §6 口径：按日**最终**成功率（宽窗重试后当晚是否拿到数据），
            # 因此按日取并集（best-of-night），而非最后一次探测结果。
            "daily_success_rate": round(ok_count / len(ACCEPTANCE_TOOLS), 4),
            "probes": probes,
        }
        return self._persist_probe(target_iso, payload)

    @staticmethod
    def _persist_probe(trade_date: str, payload: dict[str, Any]) -> dict[str, Any]:
        """按日落缓存并与当晚既有证据取并集（宽窗重试后的"最终"结论）。"""
        merged = payload
        try:
            from app.services.data.cache import get_market_cache

            cache = get_market_cache()
            previous = cache.get_static(
                f"{_PROBE_CACHE_PREFIX}:{trade_date}", _PROBE_CACHE_TTL_SECONDS
            )
            if isinstance(previous, dict):
                previous = StockDBMcpShadowService._sanitize_probe_entry(previous)
                merged = StockDBMcpShadowService._merge_probe(previous, payload)
            cache.put_static(f"{_PROBE_CACHE_PREFIX}:{trade_date}", merged)
        except Exception:
            logger.debug("MCP 探测结果持久化失败", exc_info=True)
        return merged

    @staticmethod
    def _sanitize_probe_entry(entry: dict[str, Any]) -> dict[str, Any]:
        """拒绝缺少新鲜度证据的旧版 money_flow 成功记录（S3 之前生成）。

        旧缓存里 ``ok=true`` 但无 ``fresh`` 字段的 money_flow 记录可能是
        陈旧历史行"成功"，在 15 日 TTL 内会污染 5 日验收，读取时按失败处理。
        """
        probes = entry.get("probes")
        if not isinstance(probes, dict):
            return entry
        mf = probes.get("money_flow")
        if not (isinstance(mf, dict) and mf.get("ok") and "fresh" not in mf):
            return entry
        sanitized_probes = dict(probes)
        sanitized_probes["money_flow"] = {
            **mf,
            "ok": False,
            "reason": "旧版探测记录缺少 T-1 新鲜度证据（fresh），按失败处理",
        }
        ok_count = sum(
            1
            for name, item in sanitized_probes.items()
            if name in ACCEPTANCE_TOOLS and isinstance(item, dict) and item.get("ok")
        )
        return {
            **entry,
            "probes": sanitized_probes,
            "ok_count": ok_count,
            "daily_success_rate": round(ok_count / len(ACCEPTANCE_TOOLS), 4),
        }

    @staticmethod
    def _merge_probe(
        previous: dict[str, Any], current: dict[str, Any]
    ) -> dict[str, Any]:
        """同一交易日多次探测取"成功过即算成功"，反映重试后的最终可得性。"""
        merged_probes: dict[str, Any] = dict(previous.get("probes") or {})
        for name, entry in (current.get("probes") or {}).items():
            existing = merged_probes.get(name)
            if isinstance(existing, dict) and existing.get("ok"):
                continue
            merged_probes[name] = entry
        ok_count = sum(
            1
            for name, entry in merged_probes.items()
            if name in ACCEPTANCE_TOOLS and isinstance(entry, dict) and entry.get("ok")
        )
        merged = {**current, "probes": merged_probes}
        merged["ok_count"] = ok_count
        merged["daily_success_rate"] = round(ok_count / len(ACCEPTANCE_TOOLS), 4)
        merged["probe_attempts"] = int(previous.get("probe_attempts") or 1) + 1
        return merged

    @staticmethod
    def load_probe_history(
        max_days: int = _ACCEPTANCE_REQUIRED_DAYS,
    ) -> list[dict[str, Any]]:
        history: list[dict[str, Any]] = []
        try:
            from app.services.data.cache import get_market_cache

            cache = get_market_cache()
        except Exception:
            return history
        for trade_date in _completed_trade_dates(max_days):
            try:
                payload = cache.get_static(
                    f"{_PROBE_CACHE_PREFIX}:{trade_date}", _PROBE_CACHE_TTL_SECONDS
                )
            except Exception:
                payload = None
            if isinstance(payload, dict):
                history.append(StockDBMcpShadowService._sanitize_probe_entry(payload))
        return history

    # ------------------------------------------------------------------
    # 镜像覆盖率 / 新鲜度
    # ------------------------------------------------------------------

    def mirror_coverage(self) -> dict[str, Any]:
        db = SessionLocal()
        out: dict[str, Any] = {}
        try:
            out["money_flow"] = self._table_freshness(
                db, "money_flow_daily", settings.stockdb_mcp_money_flow_max_lag_days
            )
            out["billboard"] = self._table_freshness(db, "billboard_daily", 2)
            out["index_weights"] = self._table_freshness(
                db, "index_weight_snapshots", 45
            )
            out["index_constituent_events"] = self._table_freshness(
                db, "index_constituent_events", 45, date_column="effective_date"
            )
            out["listed_date_missing"] = store.count_missing_listed_dates(db)
            out["money_flow_candidate_coverage"] = self._money_flow_pool_coverage(db)
        finally:
            db.close()
        return out

    @staticmethod
    def _table_freshness(
        db: Any,
        table: str,
        max_lag_days: int,
        date_column: str = "trade_date",
    ) -> dict[str, Any]:
        try:
            row = (
                db.execute(
                    text(
                        f"SELECT COUNT(*) AS n, MAX({date_column}) AS latest FROM {table}"
                    )
                )
                .mappings()
                .first()
            )
        except Exception as exc:
            return {
                "status": "query_error",
                "error": str(exc),
                "pass": False,
                "t0": {},
                "t1": {},
                "t2": {},
            }
        rows = int(row["n"]) if row and row.get("n") is not None else 0
        latest = store.to_date(row.get("latest")) if row else None
        lag = store.trade_day_lag(latest, db=db) if latest else None
        return {
            "rows": rows,
            "latest_date": latest.isoformat() if latest else None,
            "lag_days": lag,
            "max_lag_days": max_lag_days,
            "fresh": bool(lag is not None and lag <= max_lag_days),
        }

    @staticmethod
    def _money_flow_pool_coverage(db: Any) -> dict[str, Any]:
        """候选池覆盖率（plan §5.6/§11.2 三层验收，替代单层 ≥90%）。

        - **T0 持仓覆盖**：镜像集合 ⊇ 全部持仓 symbol（100%）；
        - **T1 组级覆盖**：每组 requested/covered 用完整组候选为分母（截断前），
          覆盖率 ≥90%；
        - **T2 沪深均衡**：沪/深组镜像覆盖率差 ≤5pct（唯一能自动检出字典序偏置
          的断言；`6xxxxx` 计沪市，`0/3xxxxx` 计深市）；
        - 顶层 pass = T0/T1/T2 同时达标；coverage 为截断后 pool 的观测值，
          仅展示不单独作为 pass 依据。
        """
        from app.services.stockdb_mcp_mirror_service import StockDBMcpMirrorService

        limit = max(0, int(settings.stockdb_mcp_money_flow_max_symbols))
        pool, pool_source, pool_stats = (
            StockDBMcpMirrorService._candidate_pool_symbols_priority(limit=limit)
        )
        if pool_stats.get("error"):
            return {
                "status": "read_error",
                "error": pool_stats["error"],
                "coverage": None,
                "pass": False,
            }
        if not pool:
            return {
                "status": "no_candidate_snapshot",
                "coverage": None,
                "pass": False,
            }
        try:
            rows = db.execute(
                text(
                    """
                    SELECT DISTINCT symbol FROM money_flow_daily
                    WHERE trade_date = (SELECT MAX(trade_date) FROM money_flow_daily)
                    """
                )
            ).mappings()
            mirrored = {str(row.get("symbol")) for row in rows}
        except Exception as exc:
            # 评审修订 P2-1：query_error 返回体结构对称（pass=False），
            # 与 read_error/no_candidate_snapshot 一致，裸读 .pass 不为 None
            return {
                "status": "query_error",
                "error": str(exc),
                "coverage": None,
                "pass": False,
            }

        held = {str(s) for s in pool_stats.get("held_symbols") or []}
        held_covered = held & mirrored
        # 空持仓 vacuous pass（评审修订 P1-A）：镜像 ⊇ ∅ 应通过，清仓日不误判
        t0_pass = len(held_covered) == len(held)
        t0 = {
            "held": len(held),
            "held_covered": len(held_covered),
            "coverage": round(len(held_covered) / len(held), 4) if held else None,
            "pass": t0_pass,
        }

        per_group: list[dict[str, Any]] = []
        group_coverages: list[float] = []
        for detail in pool_stats.get("groups_detail") or []:
            candidates = {str(c) for c in detail.get("candidates") or []}
            requested = len(candidates)
            if requested == 0:
                continue
            group_hit = len(candidates & mirrored)
            cov = round(group_hit / requested, 4)
            group_coverages.append(cov)
            per_group.append(
                {
                    "group_id": detail.get("group_id"),
                    "requested": requested,
                    "covered": group_hit,
                    "coverage": cov,
                }
            )
        t1_pass = bool(per_group) and all(cov >= 0.9 for cov in group_coverages)

        # 组级不能按 group_id 判市场，需按候选代码统计：改用全量候选并集
        all_candidates: set[str] = set()
        for detail in pool_stats.get("groups_detail") or []:
            all_candidates.update(str(c) for c in detail.get("candidates") or [])
        sh_cands = [s for s in all_candidates if s.startswith("6")]
        sz_cands = [s for s in all_candidates if s[:1] in ("0", "3")]
        sh_hit = len(set(sh_cands) & mirrored)
        sz_hit = len(set(sz_cands) & mirrored)
        sh_cov = round(sh_hit / len(sh_cands), 4) if sh_cands else None
        sz_cov = round(sz_hit / len(sz_cands), 4) if sz_cands else None
        gap = (
            round(abs(sh_cov - sz_cov), 4)
            if sh_cov is not None and sz_cov is not None
            else None
        )
        # 评审修订 P1-②：与 mirror_store.load_money_flow_batch 的 stats.sh_sz_gap
        # 同口径（先 round 4 位再比较），避免 raw 浮点 0.050000000000000044 让
        # 两层门禁在同一组数字上结论相反
        # 评审修订 裁决①（2026-08-03）：单边市场（纯沪/纯深候选）T2 无意义，
        # 置 pass=None 短路顶层；有双侧数据时照常判定。P2-8：bool() 包裹避免
        # 表达式返回 list/set 而非布尔。
        single_market = bool(sh_cands) ^ bool(sz_cands)
        t2_pass: bool | None = (
            None if single_market else gap is not None and gap <= 0.05
        )
        t2 = {
            "sh": {"requested": len(sh_cands), "covered": sh_hit, "coverage": sh_cov},
            "sz": {"requested": len(sz_cands), "covered": sz_hit, "coverage": sz_cov},
            "gap": gap,
            "pass": t2_pass,
            "status": "n/a_single_market"
            if single_market
            else "pass"
            if t2_pass
            else "fail",
        }

        hit = len(mirrored & set(pool))
        coverage = round(hit / len(pool), 4) if pool else None
        return {
            "pool_source": pool_source,
            "pool_size": len(pool),
            "pool_truncated": bool(pool_stats.get("truncated")),
            "groups": pool_stats.get("groups"),
            "per_group": per_group,
            "mirrored": hit,
            "coverage": coverage,
            "t0": t0,
            "t1": {
                "pass": t1_pass,
                "min_group_coverage": min(group_coverages) if group_coverages else None,
            },
            "t2": t2,
            # 评审修订 P2-6：三层口径（T0 100% / T1 ≥90% / T2 差 ≤5pct），
            # 不再残留单层 0.9 字段
            "acceptance_threshold": {"t0_held": 1.0, "t1_group": 0.9, "t2_gap": 0.05},
            # 裁决①：单边市场 t2_pass=None 时顶层短路（不再恒 False）
            "pass": t0_pass and t1_pass and (t2_pass if t2_pass is not None else True),
        }

    # ------------------------------------------------------------------
    # 与旧源口径 diff
    # ------------------------------------------------------------------

    def compare_billboard_with_akshare(
        self, trade_date: str | None = None
    ) -> dict[str, Any]:
        """龙虎榜镜像 vs AkShare：覆盖率 / 字段完整度 / 营业部明细增益。"""
        target = store.to_date(trade_date) or store.to_date(
            _completed_trade_dates(1)[0]
        )
        assert target is not None
        db = SessionLocal()
        try:
            rows = (
                db.execute(
                    text(
                        """
                    SELECT symbol, sales_depart_name
                    FROM billboard_daily WHERE trade_date = :trade_date
                    """
                    ),
                    {"trade_date": target},
                )
                .mappings()
                .all()
            )
        except Exception as exc:
            db.rollback()
            return {"status": "query_error", "error": str(exc)}
        finally:
            db.close()

        mcp_symbols = {str(row["symbol"]) for row in rows}
        depart_rows = sum(1 for row in rows if row.get("sales_depart_name"))

        ak_symbols: set[str] = set()
        ak_status = "not_probed"
        try:
            from app.services.data.akshare_provider import AkshareProvider

            ak_result = AkshareProvider().market_flow.get_dragon_tiger_standardized(
                target.isoformat()
            )
            ak_status = ak_result.status.value
            for record in ak_result.data or []:
                code = record.get("symbol") if isinstance(record, dict) else None
                if code:
                    ak_symbols.add(str(code).strip().split(".")[0][-6:])
        except Exception as exc:
            ak_status = f"error: {type(exc).__name__}"
            logger.debug("AkShare 龙虎榜比对失败", exc_info=True)

        union = mcp_symbols | ak_symbols
        # 单日达标必须以 AkShare 比对成功为前提：旧源报错/不可用时 ak_symbols
        # 为空集，"MCP 覆盖 ≥ AkShare"恒真，属假阳性
        daily_pass = bool(
            mcp_symbols
            and depart_rows
            and ak_status == ProviderStatus.OK.value
            and len(mcp_symbols) >= len(ak_symbols)
        )
        # 金额字段值级比对（plan §6.3 步骤 5/§11.5）：切 prefer_mirror 前必须
        # 确认镜像单位与 AkShare（元）一致，禁止按数值大小猜单位。
        value_compare = self._compare_billboard_values(target)
        payload = {
            "trade_date": target.isoformat(),
            "mcp_symbols": len(mcp_symbols),
            "mcp_depart_rows": depart_rows,
            "akshare_status": ak_status,
            "akshare_symbols": len(ak_symbols),
            "only_in_mcp": sorted(mcp_symbols - ak_symbols)[:20],
            "only_in_akshare": sorted(ak_symbols - mcp_symbols)[:20],
            "overlap_ratio": (
                round(len(mcp_symbols & ak_symbols) / len(union), 4) if union else None
            ),
            "daily_pass": daily_pass,
            "value_compare": value_compare,
            "unit_verified": bool(value_compare.get("unit_consistent", False)),
        }
        self._persist_billboard_diff(target.isoformat(), payload)
        history = self.load_billboard_diff_history()
        pass_days = sum(1 for entry in history if entry.get("daily_pass"))
        payload["evidence"] = {
            "required_days": _ACCEPTANCE_REQUIRED_DAYS,
            "days_observed": len(history),
            "pass_days": pass_days,
        }
        # 反转主源需连续 5 个交易日证据（plan §6），单日达标只算候选观察
        payload["reversal_candidate"] = pass_days >= _ACCEPTANCE_REQUIRED_DAYS
        return payload

    @staticmethod
    def _compare_billboard_values(target: date) -> dict[str, Any]:
        """镜像 vs AkShare 龙虎榜 net_buy 值级比对（单位一致性判定）。

        - 交集 symbol 的净买入相对差均值 ≤10% 且样本 ≥10 → unit_consistent=True；
        - 相对差普遍 ~1e4 量级 → 镜像单位为万元（与 AkShare 元差 1e4 倍），
          标记 unit_mismatch，切 prefer_mirror 前必须完成确定性单位转换。
        """
        try:
            mirror_payload = store.load_billboard_daily(target)
            mirror_rows = mirror_payload.get("rows") or []
        except Exception:
            logger.debug("龙虎榜值级比对：镜像读取失败", exc_info=True)
            return {"status": "mirror_unavailable"}
        try:
            from app.services.data.akshare_provider import AkshareProvider

            ak_result = AkshareProvider().market_flow.get_dragon_tiger_standardized(
                target.isoformat()
            )
            ak_rows = ak_result.data if ak_result.available else []
        except Exception as exc:
            return {"status": "akshare_error", "error": str(exc)[:200]}
        if not mirror_rows or not ak_rows:
            return {
                "status": "no_overlap",
                "mirror_rows": len(mirror_rows),
                "ak_rows": len(ak_rows),
            }
        mirror_by_symbol = {
            str(r.get("symbol") or "").strip().split(".")[0][-6:]: r
            for r in mirror_rows
        }
        ak_by_symbol = {
            str(r.get("symbol") or "").strip().split(".")[0][-6:]: r for r in ak_rows
        }
        rel_diffs: list[float] = []
        for symbol, m_row in mirror_by_symbol.items():
            a_row = ak_by_symbol.get(symbol)
            if a_row is None:
                continue
            m_net = m_row.get("net_buy")
            a_net = a_row.get("net_buy")
            if m_net is None or a_net is None:
                continue
            try:
                m_net = float(m_net)
                a_net = float(a_net)
            except (TypeError, ValueError):
                continue
            if abs(a_net) < 1.0:
                continue
            rel_diffs.append(abs(m_net - a_net) / abs(a_net))
        if len(rel_diffs) < _BILLBOARD_VALUE_COMPARE_MIN_SAMPLES:
            return {
                "status": "insufficient_samples",
                "samples": len(rel_diffs),
                "min_samples": _BILLBOARD_VALUE_COMPARE_MIN_SAMPLES,
            }
        mean_rel = sum(rel_diffs) / len(rel_diffs)
        # 1e4 倍量级差 ≈ 万元/元单位错位
        unit_mismatch = mean_rel > 100.0
        return {
            "status": "compared",
            "samples": len(rel_diffs),
            "mean_abs_rel_diff": round(mean_rel, 6),
            "unit_consistent": not unit_mismatch and mean_rel <= 0.1,
            "unit_mismatch": unit_mismatch,
        }

    @staticmethod
    def _persist_billboard_diff(trade_date: str, payload: dict[str, Any]) -> None:
        """按日落缓存龙虎榜比对证据（同晚重跑覆盖为最新结果）。"""
        try:
            from app.services.data.cache import get_market_cache

            record = {k: v for k, v in payload.items() if k != "evidence"}
            get_market_cache().put_static(
                f"{_BILLBOARD_DIFF_CACHE_PREFIX}:{trade_date}", record
            )
        except Exception:
            logger.debug("龙虎榜比对证据持久化失败", exc_info=True)

    @staticmethod
    def load_billboard_diff_history(
        max_days: int = _ACCEPTANCE_REQUIRED_DAYS,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        try:
            from app.services.data.cache import get_market_cache

            cache = get_market_cache()
            for trade_date in _completed_trade_dates(max_days):
                entry = cache.get_static(
                    f"{_BILLBOARD_DIFF_CACHE_PREFIX}:{trade_date}",
                    _PROBE_CACHE_TTL_SECONDS,
                )
                if isinstance(entry, dict):
                    out.append(entry)
        except Exception:
            logger.debug("龙虎榜比对历史读取失败", exc_info=True)
        return out

    def compare_valuation_with_xueqiu(
        self, trade_date: str | None = None, *, sample_online: bool = False
    ) -> dict[str, Any]:
        """估值 ps_ttm 口径比对：MCP 与雪球 screener 并列主源，5 日后择优。

        MCP 补源只补空且保持原 ``source``，因此 ``by_source`` **无法归因 MCP 覆盖**；
        MCP 贡献看 ``mcp_fill_stats``（镜像任务按字段补空计数），口径差异看
        ``sample_value_diff``（在线抽样值级比对，仅 ``sample_online=True`` 时执行）。
        """
        target = store.to_date(trade_date) or store.to_date(
            _completed_trade_dates(1)[0]
        )
        assert target is not None
        db = SessionLocal()
        try:
            rows = (
                db.execute(
                    text(
                        """
                    SELECT source, COUNT(*) AS n,
                           SUM(CASE WHEN ps_ttm IS NOT NULL THEN 1 ELSE 0 END) AS ps_rows
                    FROM daily_basic_snapshots
                    WHERE trade_date = :trade_date
                    GROUP BY source
                    """
                    ),
                    {"trade_date": target},
                )
                .mappings()
                .all()
            )
            sample_rows = []
            if sample_online:
                excluded = self._mcp_filled_ps_ttm_symbols(target.isoformat())
                candidates = (
                    db.execute(
                        text(
                            """
                        SELECT symbol, ps_ttm
                        FROM daily_basic_snapshots
                        WHERE trade_date = :trade_date AND ps_ttm IS NOT NULL
                        ORDER BY symbol
                        LIMIT 200
                        """
                        ),
                        {"trade_date": target},
                    )
                    .mappings()
                    .all()
                )
                # 排除 MCP 补写行：否则抽到的 ps_ttm 本身来自 MCP，
                # 再调 MCP 比对必然得到虚假的低差异（自比对）
                sample_rows = [
                    row for row in candidates if str(row["symbol"]) not in excluded
                ][:20]
        except Exception as exc:
            db.rollback()
            return {"status": "query_error", "error": str(exc)}
        finally:
            db.close()
        by_source = {
            str(row["source"]): {
                "rows": int(row["n"] or 0),
                "ps_ttm_rows": int(row["ps_rows"] or 0),
            }
            for row in rows
        }
        payload: dict[str, Any] = {
            "trade_date": target.isoformat(),
            "by_source": by_source,
            "note": (
                "MCP 补源保持原 source，by_source 无法归因 MCP 覆盖；"
                "MCP 贡献见 mcp_fill_stats（按日持久化），口径差异见 sample_value_diff"
                "（已排除 MCP 补写行，非自比对）"
            ),
            "mcp_fill_stats": self._valuation_fill_history(),
        }
        if sample_online:
            diff = self._sample_valuation_value_diff(target, sample_rows)
            self._persist_valuation_diff(target.isoformat(), diff)
            payload["sample_value_diff"] = diff
        payload["value_diff_history"] = self._valuation_diff_history()
        return payload

    @staticmethod
    def _mcp_filled_ps_ttm_symbols(trade_date: str) -> set[str]:
        try:
            from app.services.data.cache import get_market_cache

            entry = get_market_cache().get_static(
                f"{_VALUATION_FILL_CACHE_PREFIX}:{trade_date}",
                _PROBE_CACHE_TTL_SECONDS,
            )
            if isinstance(entry, dict):
                return {str(s) for s in entry.get("ps_ttm_filled_symbols") or []}
        except Exception:
            logger.debug("估值补写符号集读取失败", exc_info=True)
        return set()

    @staticmethod
    def _valuation_fill_history(
        max_days: int = _ACCEPTANCE_REQUIRED_DAYS,
    ) -> dict[str, Any]:
        """5 日补空证据（按日持久化，跨进程重启）；兜底最近一次进程内摘要。"""
        days: list[dict[str, Any]] = []
        try:
            from app.services.data.cache import get_market_cache

            cache = get_market_cache()
            for trade_date in _completed_trade_dates(max_days):
                entry = cache.get_static(
                    f"{_VALUATION_FILL_CACHE_PREFIX}:{trade_date}",
                    _PROBE_CACHE_TTL_SECONDS,
                )
                if isinstance(entry, dict):
                    days.append(
                        {
                            "trade_date": entry.get("trade_date"),
                            "updated": entry.get("updated"),
                            "filled_fields": entry.get("filled_fields"),
                        }
                    )
        except Exception:
            logger.debug("估值补空历史读取失败", exc_info=True)
        fallback = None
        if not days:
            try:
                from app.services.stockdb_mcp_mirror_service import get_mirror_state

                summary = (get_mirror_state() or {}).get("last_summary") or {}
                step = (summary.get("steps") or {}).get("valuation") or {}
                if step:
                    fallback = {
                        "trade_date": summary.get("trade_date"),
                        "status": step.get("status"),
                        "updated": step.get("updated"),
                        "filled_fields": step.get("filled_fields"),
                    }
            except Exception:
                logger.debug("估值补空统计读取失败", exc_info=True)
        return {
            "days_observed": len(days),
            "required_days": _ACCEPTANCE_REQUIRED_DAYS,
            "history": days,
            "in_process_fallback": fallback,
        }

    @staticmethod
    def _persist_valuation_diff(trade_date: str, diff: dict[str, Any]) -> None:
        """按日保留**最佳有效**比对结果：后一轮失败/空样本不得覆盖先前成功结果。"""
        try:
            from app.services.data.cache import get_market_cache

            cache = get_market_cache()
            key = f"{_VALUATION_DIFF_CACHE_PREFIX}:{trade_date}"
            previous = cache.get_static(key, _PROBE_CACHE_TTL_SECONDS)

            def _quality(entry: Any) -> tuple[int, int]:
                if not isinstance(entry, dict):
                    return (0, 0)
                is_ok = (
                    1
                    if (
                        entry.get("status") == "ok" and (entry.get("compared") or 0) > 0
                    )
                    else 0
                )
                return (is_ok, int(entry.get("compared") or 0))

            candidate = {"trade_date": trade_date, **diff}
            if _quality(previous) > _quality(candidate):
                return
            cache.put_static(key, candidate)
        except Exception:
            logger.debug("估值值级比对证据持久化失败", exc_info=True)

    @staticmethod
    def _valuation_diff_history(
        max_days: int = _ACCEPTANCE_REQUIRED_DAYS,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        try:
            from app.services.data.cache import get_market_cache

            cache = get_market_cache()
            for trade_date in _completed_trade_dates(max_days):
                entry = cache.get_static(
                    f"{_VALUATION_DIFF_CACHE_PREFIX}:{trade_date}",
                    _PROBE_CACHE_TTL_SECONDS,
                )
                if isinstance(entry, dict):
                    out.append(entry)
        except Exception:
            logger.debug("估值值级比对历史读取失败", exc_info=True)
        return out

    def _sample_valuation_value_diff(
        self, target: Any, sample_rows: list[Any]
    ) -> dict[str, Any]:
        """在线抽样值级比对：本地非 MCP 来源 ps_ttm 样本 vs MCP ps_ratio。"""
        if not sample_rows:
            return {"status": "no_local_sample"}
        local = {str(row["symbol"]): float(row["ps_ttm"]) for row in sample_rows}
        result = self._provider.get_valuation_fundamentals(
            sorted(local), target.isoformat()
        )
        if result.status != ProviderStatus.OK:
            return {
                "status": result.status.value,
                "reason": result.degrade_reason or result.error_message,
            }
        diffs: list[float] = []
        compared = 0
        for row in result.data or []:
            symbol = str(row.get("symbol") or "").strip().split(".")[0][-6:]
            mcp_ps = row.get("ps_ratio")
            base = local.get(symbol)
            if mcp_ps is None or base is None or base == 0:
                continue
            compared += 1
            diffs.append(abs(float(mcp_ps) - base) / abs(base))
        return {
            "status": "ok",
            "sampled": len(local),
            "compared": compared,
            "mean_abs_rel_diff": round(sum(diffs) / len(diffs), 6) if diffs else None,
            "max_abs_rel_diff": round(max(diffs), 6) if diffs else None,
        }

    # ------------------------------------------------------------------
    # 编排 + verdict
    # ------------------------------------------------------------------

    def run_observe(
        self,
        *,
        include_probe: bool = False,
        include_billboard_diff: bool = True,
        include_valuation_diff: bool = True,
        include_st_check: bool = False,
        include_industry_diag: bool = False,
        trade_date: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "generated_at": datetime.now(_CST).isoformat(timespec="seconds"),
            "config": self.enabled_snapshot(),
            "mirror_coverage": self.mirror_coverage(),
            "mirror_scheduler": self._scheduler_state(),
            # 只读 runtime：不发起在线 MCP 探测（plan §13.3.4）
            "runtime": self._runtime_snapshot(),
        }
        if include_probe:
            payload["probe"] = self.probe_candidate_tools(trade_date)
        payload["probe_history"] = self.load_probe_history()
        if include_billboard_diff:
            payload["billboard_diff"] = self.compare_billboard_with_akshare(trade_date)
        if include_valuation_diff:
            # 值级抽样比对需要在线调用，跟随 include_probe（端点已做盘中拒绝）
            payload["valuation_diff"] = self.compare_valuation_with_xueqiu(
                trade_date, sample_online=include_probe
            )
        if include_st_check or include_industry_diag:
            payload["low_freq_checks"] = self._run_low_freq_checks(
                trade_date,
                include_st_check=include_st_check,
                include_industry_diag=include_industry_diag,
            )
        payload["upstream_status"] = self._derive_upstream_status(payload)
        payload["verdict"] = self._build_verdict(payload)
        payload["main_chain_fallback"] = self._main_chain_fallback_evidence(payload)
        return payload

    def _run_low_freq_checks(
        self,
        trade_date: str | None,
        *,
        include_st_check: bool,
        include_industry_diag: bool,
    ) -> dict[str, Any]:
        """P1 低频抽查：ST 辅助校验 + 行业三套分类单票诊断（单票串行）。"""
        from app.services.stockdb_mcp_mirror_service import StockDBMcpMirrorService

        target = store.to_date(trade_date) or store.to_date(
            _completed_trade_dates(1)[0]
        )
        assert target is not None
        service = StockDBMcpMirrorService(provider=self._provider)
        samples = [PROBE_SYMBOL, PROBE_SYMBOL_ALT]
        out: dict[str, Any] = {}
        if include_st_check:
            out["st_check"] = service.check_st_status(samples, target)
        if include_industry_diag:
            out["industry_diag"] = service.diagnose_industry(samples, target)
        return out

    @staticmethod
    def _scheduler_state() -> dict[str, Any]:
        from app.services.stockdb_mcp_mirror_service import (
            get_mirror_state,
            get_stockdb_mcp_mirror_scheduler,
        )

        scheduler = get_stockdb_mcp_mirror_scheduler()
        return {
            "running": bool(scheduler and scheduler.is_running),
            "state": get_mirror_state(),
        }

    @staticmethod
    def _runtime_snapshot() -> dict[str, Any]:
        """provider 预算/domain 冷却 + tick coordinator 源冷却（只读，无在线探测）。"""
        from app.services.data.stockdb_mcp_provider import get_runtime_snapshot

        snap: dict[str, Any] = dict(get_runtime_snapshot() or {})
        try:
            from app.services.data.tick_data_coordinator import (
                get_tick_data_coordinator,
            )

            coord = get_tick_data_coordinator()
            if coord is not None and hasattr(coord, "runtime_snapshot"):
                snap["tick_coordinator"] = coord.runtime_snapshot()
        except Exception:
            logger.debug("tick coordinator runtime 读取失败", exc_info=True)
        try:
            # load guard 按 session 实例化；汇总全部活跃 session 的最近 decision
            from app.services import paper_trading_intraday as pti

            guards = getattr(pti, "_load_guard_by_session", None) or {}
            disabled_all: set[str] = set()
            states: list[str] = []
            for guard in guards.values():
                decision = getattr(guard, "_last_decision", None)
                if decision is None:
                    continue
                state = getattr(decision, "state", None)
                if state is not None:
                    states.append(getattr(state, "value", str(state)))
                lanes = getattr(decision, "disabled_data_lanes", None) or ()
                disabled_all.update(str(x) for x in lanes)
            snap["load_guard"] = {
                "active_sessions": len(guards),
                "states": states,
                "state": states[0] if states else None,
                "disabled_lanes": sorted(disabled_all),
                "tick_data_disabled": "tick_data" in disabled_all,
            }
        except Exception:
            logger.debug("load guard runtime 读取失败", exc_info=True)
        return snap

    # 正向证据时效：禁止陈旧历史 probe/summary 把当前上游判为 ok
    _UPSTREAM_PROBE_MAX_AGE_SECONDS = 24 * 3600
    # 业务夜最长约 19:30→08:30（13h），再留 1h 余量
    _UPSTREAM_SUMMARY_MAX_AGE_SECONDS = 14 * 3600

    @staticmethod
    def _parse_cst_ts(raw: Any) -> datetime | None:
        if raw is None:
            return None
        try:
            if isinstance(raw, datetime):
                dt = raw
            else:
                dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                return dt.replace(tzinfo=_CST)
            return dt.astimezone(_CST)
        except (TypeError, ValueError):
            return None

    @classmethod
    def _is_fresh_ts(
        cls, raw: Any, *, max_age_seconds: float, now: datetime | None = None
    ) -> bool:
        dt = cls._parse_cst_ts(raw)
        if dt is None:
            return False
        current = now or datetime.now(_CST)
        age = (current - dt).total_seconds()
        return 0 <= age <= float(max_age_seconds)

    @classmethod
    def _fresh_success_summary(
        cls, last: dict[str, Any], *, now: datetime | None = None
    ) -> bool:
        """仅接受当前业务夜、足够新鲜、且真实发起过调用的成功镜像摘要。

        ``status=ok`` 且 ``actual_attempted=0``（跳过/无远程）不得算正向健康证据。
        """
        if not isinstance(last, dict) or not last:
            return False
        steps = last.get("steps") or {}
        has_success = any(
            isinstance(step, dict)
            and step.get("status") in ("ok", "completed")
            and not step.get("stop_reason")
            and int(step.get("actual_attempted") or 0) > 0
            for step in steps.values()
        )
        if not has_success:
            return False
        # finished_at / started_at 新鲜度
        stamp = last.get("finished_at") or last.get("started_at")
        if not cls._is_fresh_ts(
            stamp, max_age_seconds=cls._UPSTREAM_SUMMARY_MAX_AGE_SECONDS, now=now
        ):
            return False
        # 与当前业务夜 session 对齐（有 key 时）；key 缺失则仅依赖时间窗
        try:
            from app.services.stockdb_mcp_mirror_service import mirror_session_key

            current_key = mirror_session_key(now or datetime.now(_CST))
        except Exception:
            current_key = None
        summary_key = last.get("mirror_session_key")
        if current_key and summary_key and str(summary_key) != str(current_key):
            return False
        return True

    @classmethod
    def _fresh_probe_success(
        cls,
        probe: dict[str, Any] | None,
        history: list[Any] | None,
        *,
        now: datetime | None = None,
    ) -> bool:
        """仅接受 probed_at 在时效内的成功探针；拒绝跨日陈旧 history。"""
        if isinstance(probe, dict):
            ok = int(probe.get("ok_count") or 0) > 0 or probe.get("ok") is True
            if ok and cls._is_fresh_ts(
                probe.get("probed_at"),
                max_age_seconds=cls._UPSTREAM_PROBE_MAX_AGE_SECONDS,
                now=now,
            ):
                return True
        for entry in history or []:
            if not isinstance(entry, dict):
                continue
            if float(entry.get("daily_success_rate") or 0) <= 0:
                continue
            if cls._is_fresh_ts(
                entry.get("probed_at"),
                max_age_seconds=cls._UPSTREAM_PROBE_MAX_AGE_SECONDS,
                now=now,
            ):
                return True
        return False

    @staticmethod
    def _derive_upstream_status(payload: dict[str, Any]) -> str:
        """独立 upstream_status：observe HTTP 200 不等于 MCP healthy（§13.3.4）。

        新进程无**时效内**上游证据必须返回 ``unknown``，不得用陈旧 history 误判 ``ok``。
        """
        if not settings.stockdb_mcp_enabled:
            return "unknown"
        runtime = payload.get("runtime") or {}
        domains = runtime.get("domains") or {}
        for st in domains.values():
            if not isinstance(st, dict):
                continue
            reason = st.get("cooldown_reason")
            remaining = float(st.get("cooldown_remaining_seconds") or 0)
            if reason == "policy_denied" and remaining > 0:
                return "blocked"
            if reason in ("circuit_open", "rate_limited") and remaining > 0:
                return "blocked"
        tick = runtime.get("tick_coordinator") or {}
        if (
            tick.get("source_cooldown_reason")
            and float(tick.get("source_cooldown_remaining_seconds") or 0) > 0
        ):
            return "blocked"
        scheduler = payload.get("mirror_scheduler") or {}
        last = (scheduler.get("state") or {}).get("last_summary") or {}
        steps = last.get("steps") or {}
        for step in steps.values():
            if not isinstance(step, dict):
                continue
            stop = step.get("stop_reason")
            if stop == "policy_denied":
                return "blocked"
            if stop in (
                "budget_exhausted",
                "mirror_session_budget_exhausted",
                "circuit_open",
                "rate_limited",
            ):
                return "degraded"
        budgets = runtime.get("budgets") or {}
        non_tick = budgets.get("non_tick") or {}
        total = int(non_tick.get("total") or 0)
        remaining = non_tick.get("remaining")
        if total > 0 and remaining is not None and int(remaining) <= 0:
            return "degraded"
        session = budgets.get("session") or {}
        s_total = int(session.get("total") or 0)
        s_rem = session.get("remaining")
        if s_total > 0 and s_rem is not None and int(s_rem) <= 0:
            return "degraded"
        # 有 domain 记录过错误但当前无冷却 → degraded 而非 ok
        for st in domains.values():
            if isinstance(st, dict) and st.get("last_error_type"):
                return "degraded"

        # 正向证据（均需时效）：
        # 1) 本业务夜真实调用过且成功的 summary
        # 2) 新鲜 probe
        # 3) domain 显式 last_success_at（_record_success 写入；禁止从预算反推）
        if StockDBMcpShadowService._fresh_success_summary(last):
            return "ok"
        if StockDBMcpShadowService._fresh_probe_success(
            payload.get("probe") if isinstance(payload.get("probe"), dict) else None,
            payload.get("probe_history")
            if isinstance(payload.get("probe_history"), list)
            else None,
        ):
            return "ok"
        for st in domains.values():
            if not isinstance(st, dict):
                continue
            age = st.get("last_success_age_seconds")
            if age is None:
                continue
            try:
                if (
                    0
                    <= float(age)
                    <= float(StockDBMcpShadowService._UPSTREAM_PROBE_MAX_AGE_SECONDS)
                ):
                    return "ok"
            except (TypeError, ValueError):
                continue
        return "unknown"

    @staticmethod
    def _build_verdict(payload: dict[str, Any]) -> dict[str, Any]:
        passes: list[str] = []
        risks: list[str] = []
        blockers: list[str] = []

        if not settings.stockdb_mcp_enabled:
            risks.append(
                "stockdb_mcp_enabled=false：镜像批任务不会运行（当前为观察态）"
            )

        # upstream_status 独立于 HTTP 200（plan §13.3.4）
        upstream = payload.get("upstream_status") or "unknown"
        if upstream == "blocked":
            blockers.append(
                f"upstream_status=blocked：在线 MCP 明确拒绝或 domain 冷却中；"
                "observe 200 不代表 MCP healthy"
            )
        elif upstream == "degraded":
            risks.append(
                "upstream_status=degraded：预算耗尽/近期错误/部分 domain 不可用"
            )
        elif upstream == "unknown":
            risks.append(
                "upstream_status=unknown：无时效内正向证据"
                "（新进程冷启动或历史成功已过期），不得推断 MCP healthy"
            )

        runtime = payload.get("runtime") or {}
        for domain, st in (runtime.get("domains") or {}).items():
            if not isinstance(st, dict):
                continue
            reason = st.get("cooldown_reason")
            remaining = float(st.get("cooldown_remaining_seconds") or 0)
            if remaining <= 0:
                continue
            if reason == "policy_denied":
                blockers.append(
                    f"domain={domain} policy_denied 冷却中 remaining={remaining:.0f}s"
                    f"：{st.get('last_error_message') or ''}"
                )
            elif reason in ("circuit_open", "rate_limited"):
                risks.append(
                    f"domain={domain} {reason} 冷却中 remaining={remaining:.0f}s"
                )

        tick_rt = runtime.get("tick_coordinator") or {}
        tick_cd = tick_rt.get("source_cooldown_reason")
        tick_rem = float(tick_rt.get("source_cooldown_remaining_seconds") or 0)
        load_guard = runtime.get("load_guard") or {}
        tick_disabled = bool(load_guard.get("tick_data_disabled"))
        if tick_cd and tick_rem > 0 and tick_disabled:
            blockers.append(
                f"tick 上游冷却({tick_cd}) 与 load guard 同时关闭 tick_data；"
                "禁止合并成笼统 MISSING_DATA"
            )
        elif tick_cd and tick_rem > 0:
            risks.append(f"tick source_cooldown={tick_cd} remaining={tick_rem:.0f}s")
        elif tick_disabled:
            risks.append(
                f"load guard 禁用 tick_data（state={load_guard.get('state')}）；"
                "与 MCP 上游冷却无关"
            )

        scheduler = payload.get("mirror_scheduler") or {}
        last_summary = (scheduler.get("state") or {}).get("last_summary") or {}
        for step_name, step in (last_summary.get("steps") or {}).items():
            if not isinstance(step, dict):
                continue
            stop = step.get("stop_reason")
            if stop == "policy_denied":
                blockers.append(
                    f"镜像步骤 {step_name} 因 policy_denied 停止"
                    f"（actual_attempted={step.get('actual_attempted')}）；"
                    "不得继续宽窗逐票放大"
                )
            elif stop in ("budget_exhausted", "mirror_session_budget_exhausted"):
                blockers.append(f"镜像步骤 {step_name} 预算耗尽 stop_reason={stop}")
            elif stop in ("circuit_open", "rate_limited"):
                risks.append(f"镜像步骤 {step_name} 停止 stop_reason={stop}")

        history = payload.get("probe_history") or []
        rates = [
            float(entry.get("daily_success_rate") or 0.0)
            for entry in history
            if isinstance(entry, dict)
        ]
        # Phase 0 五日证据仅作趋势观察，不再作为生产开关阻断项（plan §13.3.4）
        if len(rates) < _ACCEPTANCE_REQUIRED_DAYS:
            risks.append(
                f"Phase 0 趋势观察：仅 {len(rates)}/{_ACCEPTANCE_REQUIRED_DAYS} 日探测证据"
                "（不阻断已裁决启用维度）"
            )
        else:
            avg = sum(rates) / len(rates)
            if avg >= _ACCEPTANCE_DAILY_SUCCESS_RATE:
                passes.append(f"5 日按日最终成功率均值 {avg:.2f} ≥ 0.80")
            else:
                risks.append(
                    f"Phase 0 趋势：5 日成功率均值 {avg:.2f} < 0.80"
                    "（不阻断已裁决启用维度）"
                )

        # 现有源可用率为 0 的维度按"净改善"评估：任何 >0 的按日成功率都是净改善，
        # 不因未达 0.80 而一票否决（plan §5/§6）。
        net_improvement: dict[str, Any] = {}
        for dimension in sorted(NET_IMPROVEMENT_DIMENSIONS):
            ok_days = sum(
                1
                for entry in history
                if isinstance(entry, dict)
                and ((entry.get("probes") or {}).get(dimension) or {}).get("ok")
            )
            net_improvement[dimension] = {
                "ok_days": ok_days,
                "days": len(history),
                "net_improvement": ok_days > 0,
            }
            if ok_days > 0:
                passes.append(
                    f"{dimension}：{ok_days}/{len(history)} 日可取（现有源可用率 0，"
                    f"属净改善，不设一票否决阈值）"
                )

        coverage = payload.get("mirror_coverage") or {}
        money_flow = coverage.get("money_flow") or {}
        if money_flow.get("fresh"):
            passes.append("money_flow 镜像新鲜度达标（lag 在阈值内）")
        elif money_flow.get("rows"):
            risks.append("money_flow 镜像存在但陈旧；消费方将按 MISSING_DATA 降级")
        else:
            risks.append("money_flow 镜像为空；该维度与接入前现状（恒 MISSING）一致")

        pool = coverage.get("money_flow_candidate_coverage") or {}
        # 评审修订 P1-B：凡 pass is not True 一律进 blockers（read_error /
        # query_error / no_candidate_snapshot / 覆盖率不足全覆盖），一次堵死
        # “镜像表读取失败在面板静默”这类同型问题。
        if pool.get("pass"):
            t2 = pool.get("t2") or {}
            # 评审修订 P2-8：单边市场 n/a 时文案说明无沪深偏差约束，不写死 ≤5pct
            t2_desc = (
                "T2 单边市场 n/a（无沪深偏差约束）"
                if t2.get("status") == "n/a_single_market"
                else f"T2 沪深差 ≤5pct（实际 {t2.get('gap')}）"
            )
            passes.append(
                "money_flow 候选池三层覆盖率达标（T0 持仓 100% / T1 各组 ≥90% / "
                f"{t2_desc}，coverage={pool.get('coverage')}）"
            )
        elif pool.get("status") == "read_error":
            blockers.append(
                f"money_flow 公平候选池读取失败：{pool.get('error')}；"
                "候选池无法构建，消费链不可用"
            )
        elif pool.get("status") == "query_error":
            blockers.append(
                f"money_flow 镜像表读取失败：{pool.get('error')}；"
                "覆盖率验收无法核验（区分“读失败”而非“无数据”）"
            )
        elif pool.get("status") == "no_candidate_snapshot" or not pool:
            blockers.append(
                "money_flow 候选池无可用快照（确认无消费组快照，非读取失败）；"
                "消费链数据不足"
            )
        else:
            t0 = pool.get("t0") or {}
            t1 = pool.get("t1") or {}
            t2 = pool.get("t2") or {}
            t2_desc = (
                "T2 单边市场无沪深偏差约束（n/a）"
                if t2.get("status") == "n/a_single_market"
                else f"T2 沪深差 {t2.get('gap')}"
            )
            blockers.append(
                "money_flow 候选池覆盖率未达标（T0 "
                f"{t0.get('coverage')}/{t0.get('held')} 持仓；T1 最低组 "
                f"{t1.get('min_group_coverage')};{t2_desc}），"
                "消费链数据不足"
            )

        listed_missing = coverage.get("listed_date_missing")
        if listed_missing == 0:
            passes.append(
                "listed_date 空洞已归零（exclude_new_listing_days_lt 误剔归零）"
            )
        elif isinstance(listed_missing, int):
            risks.append(f"listed_date 仍有 {listed_missing} 个空洞，存在误剔风险")

        billboard = payload.get("billboard_diff") or {}
        value_compare = billboard.get("value_compare") or {}
        unit_verified = bool(
            value_compare.get("unit_consistent", False)
            or billboard.get("unit_verified") is True
        )
        if not unit_verified and (billboard.get("mcp_symbols") is not None):
            risks.append(
                "龙虎榜镜像金额单位未与 AkShare 完成值级比对"
                f"（value_compare={value_compare.get('status') or 'unknown'}），"
                "禁止切换 stockdb_mcp_billboard_prefer_mirror=true"
            )
        if billboard.get("reversal_candidate"):
            passes.append(
                "龙虎榜连续 5 个交易日覆盖不低于 AkShare（且旧源比对成功）"
                "并含营业部明细，具备反转主源候选资格"
            )
        elif billboard.get("mcp_symbols") is not None:
            evidence = billboard.get("evidence") or {}
            risks.append(
                "龙虎榜镜像未达反转条件（需连续 5 日达标，当前 "
                f"{evidence.get('pass_days', 0)}/{evidence.get('required_days', 5)} 日），"
                "AkShare 仍为主源"
            )

        # 估值择优需 5 日值级比对证据（抽样已排除 MCP 补写行，非自比对）
        valuation = payload.get("valuation_diff") or {}
        diff_history = (
            valuation.get("value_diff_history")
            or payload.get("value_diff_history")
            or []
        )
        diff_pass_days = sum(
            1
            for entry in diff_history
            if isinstance(entry, dict)
            and entry.get("status") == "ok"
            and (entry.get("compared") or 0) > 0
            and entry.get("mean_abs_rel_diff") is not None
            and float(entry["mean_abs_rel_diff"]) <= _VALUATION_DIFF_MAX_MEAN_REL
        )
        if valuation:
            if diff_pass_days >= _ACCEPTANCE_REQUIRED_DAYS:
                passes.append(
                    f"估值值级比对连续 {_ACCEPTANCE_REQUIRED_DAYS} 日达标"
                    f"（平均相对差 ≤{_VALUATION_DIFF_MAX_MEAN_REL:.0%}），可进入择优评估"
                )
            else:
                risks.append(
                    "估值择优证据不足（值级比对达标 "
                    f"{diff_pass_days}/{_ACCEPTANCE_REQUIRED_DAYS} 日；"
                    "by_source 无法归因 MCP，勿据其判定）"
                )

        # money_flow_main 的消费策略：main_money_flow（ENABLED，plan §5.1）。
        # 镜像有数据且该策略 ENABLED 时消费链闭合；gap 检查遍历 ENABLED 策略的
        # factor_dependencies，main_money_flow ENABLED 后自动返回 None。
        consumer_gap = StockDBMcpShadowService._money_flow_consumer_gap()
        if consumer_gap:
            blockers.append(consumer_gap)

        return {
            "status": "pass" if passes and not blockers else "observe",
            "passes": passes,
            "risks": risks,
            "blockers": blockers,
            "net_improvement": net_improvement,
            "acceptance": {
                "phase0_daily_success_rate": _ACCEPTANCE_DAILY_SUCCESS_RATE,
                "phase0_required_days": _ACCEPTANCE_REQUIRED_DAYS,
                "phase0_acceptance_tools": list(ACCEPTANCE_TOOLS),
                # 2026-08-03 评审修订：单层 90% 改为三层覆盖率
                # （T0 持仓 100% / T1 各组 ≥90% / T2 沪深差 ≤5pct）
                "phase1_money_flow_pool_coverage": {
                    "t0_held": 1.0,
                    "t1_group": 0.9,
                    "t2_sh_sz_gap": 0.05,
                },
                "phase1_listed_date_missing": 0,
            },
        }

    @staticmethod
    def _main_chain_fallback_evidence(payload: dict[str, Any]) -> dict[str, Any]:
        """MCP 阻断是否仅算上游降级的单一证据矩阵。"""
        coverage = payload.get("mirror_coverage") or {}
        money_flow = coverage.get("money_flow") or {}
        pool = coverage.get("money_flow_candidate_coverage") or {}
        config = payload.get("config") or {}
        switches = config.get("dimension_switches") or {}
        billboard = coverage.get("billboard") or {}
        runtime = payload.get("runtime") or {}
        load_guard = runtime.get("load_guard") or {}
        tick = runtime.get("tick_coordinator") or {}
        outcomes = tick.get("outcome_counts") or {}

        money_flow_ready = (
            bool(money_flow.get("rows"))
            and money_flow.get("fresh") is True
            and pool.get("pass") is True
        )
        billboard_ready = switches.get("billboard_prefer_mirror") is not True or (
            bool(billboard.get("rows")) and billboard.get("fresh") is True
        )
        try:
            active_sessions = int(load_guard.get("active_sessions") or 0)
        except (TypeError, ValueError):
            active_sessions = 0
        tick_positive = (
            sum(int(outcomes.get(name) or 0) for name in ("fresh", "cache")) > 0
            or int(tick.get("day_remote_fetches") or 0) > 0
        )
        tick_ready = active_sessions <= 0 or (
            not bool(load_guard.get("tick_data_disabled"))
            and not (
                tick.get("source_cooldown_reason")
                and float(tick.get("source_cooldown_remaining_seconds") or 0) > 0
            )
            and bool(tick.get("day_key"))
            and tick_positive
        )
        evidence = {
            "money_flow_ready": money_flow_ready,
            "billboard_ready": billboard_ready,
            "tick_required": active_sessions > 0,
            "tick_ready": tick_ready,
            "active_sessions": active_sessions,
        }
        return {
            "protected": all((money_flow_ready, billboard_ready, tick_ready)),
            "evidence": evidence,
        }

    @staticmethod
    def _money_flow_consumer_gap() -> str | None:
        """money_flow_main 是否存在 ENABLED 消费方；无消费方时镜像只是储备。"""
        try:
            from app.domain.strategies.registry import StrategyRegistry, StrategyStatus

            registry = StrategyRegistry()
            for meta in registry.list_all():
                if meta.status != StrategyStatus.ENABLED:
                    continue
                if "money_flow_main" in (meta.factor_dependencies or []):
                    return None
        except Exception:
            logger.debug("money_flow_main 消费方检查失败", exc_info=True)
            return None
        return (
            "money_flow_main 当前无 ENABLED 消费策略"
            "（唯一读者 northbound_flow 已于 2026-07-26 退役为 DISABLED）："
            "镜像数据可用但因子不会参与任何决策，恢复消费需另行立项"
        )
