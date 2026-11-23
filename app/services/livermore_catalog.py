"""证券目录（plan §5.1）：完整性优先于“接口成功”。

股票复用现有 SecurityMasterProvider（有证券元数据回写副作用，非纯只读）；
ETF/LOF 取同花顺+新浪+沪深交易所名录+GM 精确核验的已确认并集；
未知类型保留待核对不混入 ETF；原子发布、失败保留旧版、退市须有证据。
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session

from app.db.engine import SessionLocal, engine
from app.db.models import LivermoreCatalogVersion, LivermoreInstrument
from app.domain.livermore.names import name_key as _name_key
from app.services import livermore_limits as L
from app.services.livermore_redis import get_client
from app.services.livermore_data import (
    BJ_TZ, ChildRunner, GmAdapter, SourceBreaker, UpstreamLimiter, now_bj,
)

logger = logging.getLogger("app.livermore.catalog")

GM_DELIST_SENTINEL = "2038-01-01"
OFFICIAL_EVIDENCE_SOURCES = frozenset({"sse_official", "szse_official_etf", "szse_official_lof"})

# 与 LivermoreWorker 共用同一目录/执行互斥 advisory lock 键（R2-01）
_CATALOG_LOCK_K1 = 0x4C495645  # "LIVE"
_CATALOG_LOCK_K2 = 0x524D4F52  # "RMOR"

_SQL_CONFIRMED_INSTRUMENT_PREDICATE = text(
    "NOT ("
    "  COALESCE(livermore_instruments.source_evidence->>'gm_missing', 'false') = 'true' "
    "  AND NOT ("
    "    COALESCE(livermore_instruments.source_evidence->'sources', '[]'::jsonb) @> '[\"sse_official\"]'::jsonb "
    "    OR COALESCE(livermore_instruments.source_evidence->'sources', '[]'::jsonb) @> '[\"szse_official_etf\"]'::jsonb "
    "    OR COALESCE(livermore_instruments.source_evidence->'sources', '[]'::jsonb) @> '[\"szse_official_lof\"]'::jsonb"
    "  )"
    ") AND NOT ("
    "  COALESCE(livermore_instruments.source_evidence->'sources', '[]'::jsonb) = '[\"existing_catalog\"]'::jsonb "
    "  AND livermore_instruments.source_evidence->'gm' IS NULL"
    ")"
)


def has_independent_evidence(asset_type: str, status: str, source_evidence: Any) -> bool:
    """核验证券记录是否具备可追溯的权威名录或 GM 核验证据（排除仅历史残留或仅三方抓取无官方/GM确认项；R2-03）。"""
    if status == "unverified" or asset_type not in ("stock", "etf", "lof"):
        return False
    ev = source_evidence if isinstance(source_evidence, dict) else {}
    srcs = set(ev.get("sources") or [])
    if ev.get("gm_missing"):
        return bool(srcs & OFFICIAL_EVIDENCE_SOURCES)
    if srcs == {"existing_catalog"} and not isinstance(ev.get("gm"), dict):
        return False
    return True


def classify_stock(code: str) -> tuple[str, str] | None:
    """按代码段判定交易所/板块；北交所/B 股/非目标返回 None。"""
    if len(code) != 6 or not code.isdigit():
        return None
    if code.startswith(("600", "601", "603", "605")):
        return "SHSE", "sh_main"
    if code.startswith(("688", "689")):
        return "SHSE", "star"
    if code.startswith(("000", "001", "002", "003")):
        return "SZSE", "sz_main"
    if code.startswith(("300", "301")):
        return "SZSE", "chinext"
    return None  # 43/83/87/92 北交所、200/900 B 股等


def fund_exchange(code: str) -> str | None:
    if len(code) != 6 or not code.isdigit():
        return None
    if code.startswith("5"):
        return "SHSE"
    if code.startswith("1"):
        return "SZSE"
    return None


def _parse_date(v: Any) -> date | None:
    if not v:
        return None
    s = str(v)[:10]
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


class CatalogService:
    def __init__(self, gm: GmAdapter, limiter: UpstreamLimiter,
                 breaker: SourceBreaker, runner: ChildRunner) -> None:
        self._gm = gm
        self._limiter = limiter
        self._breaker = breaker
        self._runner = runner

    # ---------------- 查询 ----------------

    def latest_version(self, kind: str) -> dict | None:
        with SessionLocal() as db:
            row = db.execute(
                select(LivermoreCatalogVersion)
                .where(LivermoreCatalogVersion.kind == kind,
                       LivermoreCatalogVersion.status == "published")
                .order_by(LivermoreCatalogVersion.version.desc()).limit(1)
            ).scalar_one_or_none()
            if row is None:
                return None
            return {"version": row.version, "published_at": row.published_at.astimezone(BJ_TZ).isoformat(),
                    "source_stats": row.source_stats, "coverage_summary": row.coverage_summary}

    def is_stale(self, kind: str) -> bool:
        info = self.latest_version(kind)
        if not info:
            return False
        pub = datetime.fromisoformat(info["published_at"])
        return (now_bj().astimezone(timezone.utc) - pub.astimezone(timezone.utc)).days > L.CATALOG_STALE_DAYS

    def catalog_info(self, kind: str) -> dict:
        info = self.latest_version(kind)
        types = ["stock"] if kind == "stock" else ["etf", "lof"]
        with SessionLocal() as db:
            stmt = select(LivermoreInstrument).where(
                LivermoreInstrument.asset_type.in_(types),
                LivermoreInstrument.status.in_(["listed", "delisted"]),
            )
            if db.bind is not None and db.bind.dialect.name == "postgresql":
                stmt = stmt.where(_SQL_CONFIRMED_INSTRUMENT_PREDICATE)
                total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
            else:
                rows = db.execute(stmt).scalars().all()
                total = sum(1 for r in rows if has_independent_evidence(r.asset_type, r.status, r.source_evidence))
        stale = self.is_stale(kind) if info else False
        return {"kind": kind, "total": total, "version": info["version"] if info else 0,
                "published_at": info["published_at"] if info else None, "stale": stale,
                "available": info is not None}

    INDEXES = {
        "000300": "沪深300",
        "000905": "中证500",
        "000852": "中证1000",
        "932000": "中证2000",
        "000016": "上证50",
        "000688": "科创50",
    }
    _INDEX_PREFIX = "livermore:index:"

    def index_codes(self, index_code: str) -> set[str]:
        """指数成分（中证指数官网经 AkShare，本模块有界子进程；Redis 缓存 12 小时）。

        GM /indices/constituents 在 qh 对这些指数均返回 0 条（plan §3.2），不作来源。
        取不到抛 RuntimeError，由调用方返回 503，不静默忽略筛选条件。
        """
        if index_code not in self.INDEXES:
            raise ValueError("unsupported index")
        c = get_client()
        key = self._INDEX_PREFIX + index_code
        if c is not None:
            try:
                raw = c.get(key)
                if raw:
                    import json as _json

                    return set(_json.loads(raw))
            except Exception:
                pass
        res = self._runner.run(
            {"kind": "akshare", "fn": "index_stock_cons_csindex",
             "kwargs": {"symbol": index_code}},
            budget=30.0,
        )
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "index constituents unavailable")
        codes = {
            str(r.get("成分券代码") or "").strip()
            for r in res["data"].get("rows", [])
            if str(r.get("成分券代码") or "").strip()
        }
        if not codes:
            raise RuntimeError("index constituents empty")
        if c is not None:
            try:
                import json as _json

                c.set(key, _json.dumps(sorted(codes)), ex=L.INDEX_CACHE_TTL)
            except Exception:
                pass
        return codes

    def _filtered_stmt(self, kind: str, *, query: str = "", exchange: str = "",
                       board: str = "", include_lof: bool = False,
                       hide_risk: bool = False, index_code: str = "",
                       listed_only: bool = False, db_bind=None):
        types = ["stock"] if kind == "stock" else (["etf", "lof"] if include_lof else ["etf"])
        stmt = select(LivermoreInstrument).where(
            LivermoreInstrument.asset_type.in_(types),
            LivermoreInstrument.status.in_(["listed"] if listed_only else ["listed", "delisted"]),
        )
        if db_bind is not None and db_bind.dialect.name == "postgresql":
            stmt = stmt.where(_SQL_CONFIRMED_INSTRUMENT_PREDICATE)
        q = (query or "").strip()
        if q:
            qk = _name_key(q)
            conds = [LivermoreInstrument.code.startswith(q)]
            if qk:
                conds.append(LivermoreInstrument.name_key.like(f"%{qk}%"))
            conds.append(LivermoreInstrument.name.ilike(f"%{q}%"))
            stmt = stmt.where(or_(*conds))
        if exchange:
            stmt = stmt.where(LivermoreInstrument.exchange == exchange)
        if board and kind == "stock":
            stmt = stmt.where(LivermoreInstrument.board == board)
        if hide_risk and kind == "stock":
            # 与 stock_engine.is_st_or_delisted 同一规则（名称含 ST/退/*），不对名称做 NFKC，避免口径漂移
            stmt = stmt.where(
                ~or_(
                    func.upper(LivermoreInstrument.name).like("%ST%"),
                    LivermoreInstrument.name.like("%退%"),
                    LivermoreInstrument.name.like("%*%"),
                )
            )
        if index_code and kind == "stock":
            codes = self.index_codes(index_code)
            stmt = stmt.where(LivermoreInstrument.code.in_(sorted(codes)))
        return stmt

    def search(self, kind: str, *, query: str = "", exchange: str = "",
               board: str = "", include_lof: bool = False,
               hide_risk: bool = False, index_code: str = "",
               page: int = 1, page_size: int = 50) -> dict:
        with SessionLocal() as db:
            stmt = self._filtered_stmt(
                kind, query=query, exchange=exchange, board=board,
                include_lof=include_lof, hide_risk=hide_risk, index_code=index_code,
                db_bind=db.bind,
            )
            total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
            rows = db.execute(
                stmt.order_by(LivermoreInstrument.code)
                .offset((max(page, 1) - 1) * page_size).limit(page_size)
            ).scalars().all()
            items = [
                self._row_dict(r)
                for r in rows
                if has_independent_evidence(r.asset_type, r.status, r.source_evidence)
            ]
        info = self.latest_version(kind)
        stale = self.is_stale(kind) if info else False
        return {"total": total, "page": page, "page_size": page_size, "items": items,
                "catalog_version": info["version"] if info else 0,
                "catalog_date": info["published_at"] if info else None,
                "catalog_stale": stale}

    def search_keys(self, kind: str, **filters) -> list[tuple[str, str]]:
        """当前筛选条件下全部在市且有独立证据的成员键（整池添加用，按代码序）。"""
        with SessionLocal() as db:
            stmt = self._filtered_stmt(kind, listed_only=True, db_bind=db.bind, **filters)
            rows = db.execute(stmt.order_by(LivermoreInstrument.code)).scalars().all()
            return [
                (r.exchange, r.code)
                for r in rows
                if has_independent_evidence(r.asset_type, r.status, r.source_evidence)
            ]

    def get_member(self, exchange: str, code: str) -> dict | None:
        with SessionLocal() as db:
            row = db.execute(
                select(LivermoreInstrument).where(
                    LivermoreInstrument.exchange == exchange,
                    LivermoreInstrument.code == code)
            ).scalar_one_or_none()
            return self._row_dict(row) if row else None

    def get_members(self, keys: list[tuple[str, str]]) -> dict[tuple[str, str], dict]:
        if not keys:
            return {}
        by_ex: dict[str, list[str]] = {}
        for e, c in keys:
            by_ex.setdefault(e, []).append(c)
        out: dict[tuple[str, str], dict] = {}
        with SessionLocal() as db:
            for ex, codes in by_ex.items():
                # 全市场池 6000 个键：按交易所分组 + 分块 IN，避免展开成上千个 OR 条件
                for i in range(0, len(codes), 1000):
                    rows = db.execute(
                        select(LivermoreInstrument).where(
                            LivermoreInstrument.exchange == ex,
                            LivermoreInstrument.code.in_(codes[i:i + 1000]),
                        )
                    ).scalars().all()
                    for r in rows:
                        out[(r.exchange, r.code)] = self._row_dict(r)
        return out

    @staticmethod
    def _row_dict(r: LivermoreInstrument) -> dict:
        return {"exchange": r.exchange, "code": r.code, "name": r.name,
                "asset_type": r.asset_type, "board": r.board,
                "listed_date": r.listed_date.isoformat() if r.listed_date else None,
                "delisted_date": r.delisted_date.isoformat() if r.delisted_date else None,
                "status": r.status, "source_evidence": r.source_evidence,
                "catalog_version": r.catalog_version}

    # ---------------- 刷新 ----------------

    def refresh(
        self,
        kind: str,
        deadline: float | None = None,
        *,
        session_factory: Any = None,
    ) -> dict:
        if kind == "stock":
            return self._refresh_stock(deadline, session_factory=session_factory)
        return self._refresh_etf(deadline, session_factory=session_factory)

    def _refresh_stock(
        self,
        deadline: float | None = None,
        *,
        session_factory: Any = None,
    ) -> dict:
        import time as _t

        stats: dict[str, Any] = {"sources": {}}
        if deadline is not None and _t.monotonic() >= deadline:
            return {"ok": False, "kind": "stock", "error": "budget_exceeded", "stats": stats}
        bgt = 120.0 if deadline is None else min(120.0, max(0.5, deadline - _t.monotonic()))
        res = self._runner.run({"kind": "stock_list"}, budget=bgt)
        if not res.get("ok"):
            return {"ok": False, "kind": "stock", "error": res.get("error"), "stats": stats}
        if deadline is not None and _t.monotonic() >= deadline:
            return {"ok": False, "kind": "stock", "error": "budget_exceeded", "stats": stats}
        rows = res["data"]["rows"]
        stats["sources"]["stock_list"] = {"rows": len(rows), "requests": res.get("requests", 0),
                                          "source": res["data"].get("source")}
        members: dict[tuple[str, str], dict] = {}
        skipped = {"bj_b_other": 0, "bad_code": 0}
        for r in rows:
            code = str(r.get("code") or "").strip()
            name = str(r.get("name") or "").strip()
            cls = classify_stock(code)
            if cls is None:
                skipped["bj_b_other"] += 1
                continue
            if not name:
                skipped["bad_code"] += 1
                continue
            ex, board = cls
            listed = _parse_date(r.get("listed_date"))
            members[(ex, code)] = {
                "exchange": ex, "code": code, "name": name, "asset_type": "stock",
                "board": board, "listed_date": listed, "delisted_date": None,
                "status": "listed",
                "source_evidence": {"sources": ["stock_list"], "board_rule": "code_prefix"},
            }
        stats["classified"] = len(members)
        stats["skipped"] = skipped
        version = self._publish("stock", members, stats, {}, session_factory=session_factory)
        return {"ok": True, "kind": "stock", "version": version, "stats": stats}

    def _refresh_etf(
        self,
        deadline: float | None = None,
        *,
        session_factory: Any = None,
    ) -> dict:
        import time as _t

        def over_budget() -> bool:
            return bool(deadline is not None and _t.monotonic() >= deadline)

        def step_budget(cap: float) -> float:
            return cap if deadline is None else min(cap, max(0.5, deadline - _t.monotonic()))

        stats: dict[str, Any] = {"sources": {}}
        if over_budget():
            return {"ok": False, "kind": "etf", "error": "budget_exceeded", "stats": stats}
        # 1. 发现源（逐步校验总预算，超时立即中止不启动新子进程）
        ths = self._runner.run({"kind": "akshare", "fn": "fund_etf_spot_ths", "kwargs": {}}, budget=step_budget(120))
        if over_budget():
            return {"ok": False, "kind": "etf", "error": "budget_exceeded", "stats": stats}
        sina_etf = self._runner.run({"kind": "akshare", "fn": "fund_etf_category_sina",
                                     "kwargs": {"symbol": "ETF基金"}}, budget=step_budget(60))
        if over_budget():
            return {"ok": False, "kind": "etf", "error": "budget_exceeded", "stats": stats}
        sina_lof = self._runner.run({"kind": "akshare", "fn": "fund_etf_category_sina",
                                     "kwargs": {"symbol": "LOF基金"}}, budget=step_budget(60))
        if over_budget():
            return {"ok": False, "kind": "etf", "error": "budget_exceeded", "stats": stats}
        szse = self._runner.run({"kind": "szse_etf_list"}, budget=step_budget(60))
        if over_budget():
            return {"ok": False, "kind": "etf", "error": "budget_exceeded", "stats": stats}
        sse = self._runner.run({"kind": "sse_etf_list", "base_date": now_bj().date().isoformat()}, budget=step_budget(90))

        def codes_names(res: dict, code_col: str, name_col: str) -> dict[str, str]:
            if not res.get("ok"):
                return {}
            out = {}
            for r in res["data"].get("rows", []):
                c = str(r.get(code_col) or "").strip().lower()
                if c[:2] in ("sh", "sz") and len(c) == 8 and c[2:].isdigit():
                    c = c[2:]
                if len(c) == 6 and c.isdigit():
                    out[c] = str(r.get(name_col) or "").strip()
            return out

        ths_map = codes_names(ths, "基金代码", "基金名称")
        sina_etf_map = codes_names(sina_etf, "代码", "名称")
        sina_lof_map = codes_names(sina_lof, "代码", "名称")
        szse_rows = szse["data"].get("rows", []) if szse.get("ok") else []
        szse_etf_map, szse_lof_map, szse_listed = {}, {}, {}
        for r in szse_rows:
            c = str(r.get("基金代码") or "").strip()
            if len(c) != 6:
                continue
            cat = str(r.get("基金类别") or "")
            nm = str(r.get("基金简称") or "").strip()
            if cat == "ETF":
                szse_etf_map[c] = nm
            elif cat == "LOF":
                szse_lof_map[c] = nm
            szse_listed[c] = _parse_date(r.get("上市日期"))
        sse_rows = sse["data"].get("rows", []) if sse.get("ok") else []
        sse_map = {str(r.get("SEC_CODE") or "").strip(): str(r.get("SEC_NAME") or "").strip()
                   for r in sse_rows if r.get("SEC_CODE")}
        sse_stat_date = sse["data"].get("stat_date") if sse.get("ok") else None

        stats["sources"] = {
            "ths": {"ok": ths.get("ok", False), "count": len(ths_map), "requests": ths.get("requests", 0),
                    "page_size": 9999, "single_request": True, "error": ths.get("error")},
            "sina_etf": {"ok": sina_etf.get("ok", False), "count": len(sina_etf_map),
                         "requests": sina_etf.get("requests", 0), "error": sina_etf.get("error")},
            "sina_lof": {"ok": sina_lof.get("ok", False), "count": len(sina_lof_map),
                         "requests": sina_lof.get("requests", 0), "error": sina_lof.get("error")},
            "szse_official": {"ok": szse.get("ok", False), "etf": len(szse_etf_map),
                              "lof": len(szse_lof_map), "requests": szse.get("requests", 0),
                              "error": szse.get("error")},
            "sse_official": {"ok": sse.get("ok", False), "count": len(sse_map),
                             "stat_date": sse_stat_date, "requests": sse.get("requests", 0),
                             "page_size": 10000, "error": sse.get("error")},
        }
        # fail-closed：权威交易所名录（沪深）或新浪分页源失败/空返回，或后续 GM 核验失败 → 保留上一有效版本，
        # 不发布半张目录（plan §5.1.3/§5.1.5 / A02 / R1-06）。
        # 绝不将历史库自身（existing_catalog）作为发现或类型证据混入当次并集。
        required_sources = ("szse_official", "sse_official", "sina_etf", "sina_lof")
        failed_required = [
            name for name in required_sources
            if not stats["sources"][name].get("ok")
            or stats["sources"][name].get("count", stats["sources"][name].get("etf", 0)) == 0
        ]
        optional_failed = [
            name for name in ("ths",)
            if not stats["sources"][name].get("ok") or stats["sources"][name].get("count", 0) == 0
        ]
        if optional_failed:
            stats["degraded_optional_sources"] = optional_failed
        if failed_required:
            return {"ok": False, "kind": "etf", "error": "sources_failed:" + ",".join(failed_required),
                    "stats": stats}

        # 读取既有记录仅用于在 GM 缺席时保留已知退市状态（不把已退市或未知状态翻转成在市）
        existing_state: dict[tuple[str, str], dict[str, Any]] = {}
        with SessionLocal() as db:
            for r in db.execute(
                select(LivermoreInstrument).where(LivermoreInstrument.asset_type.in_(["etf", "lof"]))
            ).scalars().all():
                existing_state[(r.exchange, r.code)] = {
                    "status": r.status,
                    "delisted_date": r.delisted_date,
                    "listed_date": r.listed_date,
                }

        # 2. 独立外部源并集（含生产模板种子，模板代码须经 GM 精确核验确认类型后方可纳入）
        template_codes: set[str] = set()
        try:
            from pathlib import Path

            from app.services.livermore_import import normalize_token

            tpl = Path(__file__).resolve().parents[1] / "resources" / "livermore" / "templates" / "etf_pool.txt"
            for line in tpl.read_text(encoding="utf-8-sig").splitlines():
                for tok in line.split("#", 1)[0].replace(",", " ").replace("，", " ").split():
                    parsed = normalize_token(tok.strip())
                    if parsed:
                        template_codes.add(parsed[1])
        except Exception:
            logger.warning("template seed read failed", exc_info=True)
        union: dict[str, dict] = {}
        for c in (set(ths_map) | set(sina_etf_map) | set(sina_lof_map)
                  | set(szse_etf_map) | set(szse_lof_map) | set(sse_map)
                  | template_codes):
            ex = fund_exchange(c)
            if ex is None:
                continue
            srcs = []
            if c in ths_map:
                srcs.append("ths")
            if c in sina_etf_map:
                srcs.append("sina_etf")
            if c in sina_lof_map:
                srcs.append("sina_lof")
            if c in szse_etf_map:
                srcs.append("szse_official_etf")
            if c in szse_lof_map:
                srcs.append("szse_official_lof")
            if c in sse_map:
                srcs.append("sse_official")
            if c in template_codes:
                srcs.append("template_seed")
            name = (szse_etf_map.get(c) or szse_lof_map.get(c) or sse_map.get(c)
                    or ths_map.get(c) or sina_etf_map.get(c) or sina_lof_map.get(c) or c)
            union[c] = {"exchange": ex, "code": c, "name": name, "sources": srcs,
                        "listed_date": szse_listed.get(c)}

        # 3. GM 精确核验（不用通配）
        if over_budget():
            return {"ok": False, "kind": "etf", "error": "budget_exceeded", "stats": stats}
        symbols = [f"{v['exchange']}.{c}" for c, v in union.items()]
        gm_info = self._gm.instrumentinfos(symbols, deadline=deadline)
        stats["sources"]["gm_verify"] = {"ok": gm_info is not None,
                                         "requested": len(symbols),
                                         "returned": len(gm_info) if gm_info else 0}
        if over_budget():
            return {"ok": False, "kind": "etf", "error": "budget_exceeded", "stats": stats}
        if gm_info is None:
            return {"ok": False, "kind": "etf", "error": "gm_verify_failed", "stats": stats}
        today = now_bj().date()
        members: dict[tuple[str, str], dict] = {}
        pending, excluded = [], []
        for c, v in union.items():
            key = (v["exchange"], c)
            prev_st = existing_state.get(key)
            info = (gm_info or {}).get(f"{v['exchange']}.{c}")
            evidence: dict[str, Any] = {"sources": v["sources"]}
            asset_type = None
            if info:
                evidence["gm"] = {"sec_type": info.get("sec_type"),
                                  "sec_type_ext": info.get("sec_type_ext"),
                                  "sec_name": info.get("sec_name")}
                if info.get("sec_name"):
                    v["name"] = info["sec_name"]
                ld = _parse_date(info.get("listed_date"))
                dd = _parse_date(info.get("delisted_date"))
                if ld:
                    v["listed_date"] = ld
                clean_dd = dd if (dd and dd.isoformat() != GM_DELIST_SENTINEL) else None
                v["delisted_date"] = clean_dd
                v["status"] = "delisted" if (clean_dd and clean_dd <= today) else "listed"
                st, ext = info.get("sec_type"), info.get("sec_type_ext")
                if st == 1:
                    excluded.append({"exchange": v["exchange"], "code": c, "name": v["name"],
                                     "reason": "gm_sec_type_stock"})
                    continue
                if c in szse_etf_map or c in sse_map or ext == 2002:
                    asset_type = "etf"
                elif c in szse_lof_map or (c in sina_lof_map and st == 2):
                    asset_type = "lof"
                elif st == 2 and (c in ths_map or c in sina_etf_map):
                    asset_type = "etf"
                    evidence["type_note"] = "gm_ext0_but_vendor_etf_list"
                elif st == 2:
                    pending.append({"exchange": v["exchange"], "code": c, "name": v["name"],
                                    "sources": v["sources"], "ext": ext, "reason": "gm_fund_ext_unconfirmed"})
                    continue
                else:
                    pending.append({"exchange": v["exchange"], "code": c, "name": v["name"],
                                    "sources": v["sources"], "sec_type": st, "reason": "gm_sec_type_unconfirmed"})
                    continue
            else:
                evidence["gm_missing"] = True
                # GM 未返回记录时，仅当具备当日沪深交易所官方现行名录证据才确认为有效目录成员；
                # 仅出现在第三方抓取页而交易所官方名录与 GM 均缺席的代码（如历史已退市残余代码）归入 pending_type，
                # 绝不凭空标为在市 ETF（R1-06）。
                if c in szse_etf_map or c in sse_map:
                    asset_type = "etf"
                elif c in szse_lof_map:
                    asset_type = "lof"
                else:
                    pending.append({
                        "exchange": v["exchange"], "code": c, "name": v["name"],
                        "sources": v["sources"], "reason": "vendor_only_missing_from_official_and_gm",
                    })
                    continue
                if prev_st and prev_st.get("status") == "delisted":
                    v["status"] = "delisted"
                    v["delisted_date"] = prev_st.get("delisted_date")
                else:
                    v["status"] = "listed"
            evidence["classification"] = asset_type
            members[key] = {
                "exchange": v["exchange"], "code": c, "name": v["name"],
                "asset_type": asset_type, "board": None,
                "listed_date": v.get("listed_date"), "delisted_date": v.get("delisted_date"),
                "status": v.get("status", "listed"), "source_evidence": evidence,
            }

        # 4. 与交易所名录逐项可追溯差集核对
        official_etf = set(szse_etf_map) | set(sse_map)
        published_etf = {c for (ex, c), m in members.items() if m["asset_type"] == "etf"}
        missing_from_catalog = sorted(official_etf - published_etf)
        extra_in_catalog = sorted(published_etf - official_etf)
        explanations = []
        for c in extra_in_catalog:
            m = members.get(("SHSE", c)) or members.get(("SZSE", c))
            ev = m["source_evidence"] if m else {}
            gm_ev = ev.get("gm") or {}
            srcs = ev.get("sources") or []
            if m and m["status"] == "delisted":
                why = "gm_confirmed_delisted"
            elif m and m.get("listed_date") and sse_stat_date and m["listed_date"].isoformat() > sse_stat_date and c.startswith("5"):
                why = "new_listing_after_sse_stat_date"
            elif "template_seed" in srcs and gm_ev.get("sec_type_ext") == 2002:
                why = "template_seed_gm_2002_money_or_special_etf_outside_scale_tab"
            elif (c in sina_etf_map or c in ths_map) and gm_ev.get("sec_type_ext") == 2002:
                why = "vendor_and_gm_2002_confirmed_etf_outside_official_scale_tab"
            elif (c in sina_etf_map or c in ths_map) and gm_ev.get("sec_type") == 2:
                why = "vendor_etf_and_gm_fund_confirmed_ext0"
            else:
                why = "unexplained"
            explanations.append({
                "exchange": m["exchange"] if m else None,
                "code": c,
                "name": m["name"] if m else c,
                "status": m["status"] if m else None,
                "listed_date": m["listed_date"].isoformat() if (m and m.get("listed_date")) else None,
                "delisted_date": m["delisted_date"].isoformat() if (m and m.get("delisted_date")) else None,
                "sources": srcs,
                "gm_sec_type": gm_ev.get("sec_type"),
                "gm_sec_type_ext": gm_ev.get("sec_type_ext"),
                "reason": why,
            })
        coverage = {
            "official_sse_count": len(sse_map), "official_sse_stat_date": sse_stat_date,
            "official_szse_etf_count": len(szse_etf_map),
            "official_missing_from_catalog": missing_from_catalog,
            "catalog_extra_vs_official": explanations,
            "unexplained_extra": [e for e in explanations if e["reason"] == "unexplained"],
            "pending_type": pending, "excluded": excluded,
        }
        stats["classified"] = len(members)
        version = self._publish("etf", members, stats, coverage, session_factory=session_factory)
        return {"ok": True, "kind": "etf", "version": version, "stats": stats, "coverage": coverage}

    @staticmethod
    @contextmanager
    def _standalone_locked_session():
        """独立调用 refresh（未由 worker 传入 _owner_session）时同样强制在同一 advisory lock 连接上原子提交（R2-01）。"""
        conn = engine.connect()
        got = False
        try:
            got = bool(
                conn.execute(
                    text("SELECT pg_try_advisory_lock(:k1, :k2)"),
                    {"k1": _CATALOG_LOCK_K1, "k2": _CATALOG_LOCK_K2},
                ).scalar()
            )
            if not got:
                conn.rollback()
                raise RuntimeError("livermore worker holds advisory lock; concurrent catalog publish refused")
            pid = int(conn.execute(text("SELECT pg_backend_pid()")).scalar())
            conn.commit()
            db = Session(bind=conn)
            orig_commit = db.commit

            def guarded_commit() -> None:
                alive = bool(
                    db.execute(
                        text(
                            "SELECT pg_backend_pid() = :pid AND EXISTS ("
                            "  SELECT 1 FROM pg_locks "
                            "  WHERE locktype = 'advisory' AND pid = pg_backend_pid() "
                            "    AND classid = :k1 AND objid = :k2 AND objsubid = 2 AND granted = true"
                            ")"
                        ),
                        {"pid": pid, "k1": _CATALOG_LOCK_K1, "k2": _CATALOG_LOCK_K2},
                    ).scalar()
                )
                if not alive:
                    db.rollback()
                    raise RuntimeError(f"catalog publish lost advisory lock on backend {pid}")
                orig_commit()

            db.commit = guarded_commit  # type: ignore[method-assign]
            try:
                yield db
            finally:
                db.close()
                if conn.in_transaction():
                    conn.rollback()
        finally:
            if got and not getattr(conn, "closed", False) and not getattr(conn, "invalidated", False):
                try:
                    conn.execute(
                        text("SELECT pg_advisory_unlock(:k1, :k2)"),
                        {"k1": _CATALOG_LOCK_K1, "k2": _CATALOG_LOCK_K2},
                    )
                    if conn.in_transaction():
                        conn.commit()
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass

    def _publish(
        self,
        kind: str,
        members: dict[tuple[str, str], dict],
        stats: dict,
        coverage: dict,
        *,
        session_factory: Any = None,
    ) -> int:
        """受持锁连接门禁保护的原子发布（R2-01 + R2-03）：
        - 新版本行 + 成员 upsert 在同一持锁事务中提交，旧租期绝无可能覆盖新目录；
        - 已存但落入当次 pending_type 或缺失独立证据的旧行降级为 status='unverified'（不物理删除，保护现有池/历史报告，同时禁止继续作为 listed 被搜索或新增入池）。
        """
        types = ("stock",) if kind == "stock" else ("etf", "lof")
        pending_keys = {
            (str(p.get("exchange") or ""), str(p.get("code") or ""))
            for p in (coverage.get("pending_type") or [])
            if p.get("exchange") and p.get("code")
        }
        ctx = session_factory() if session_factory is not None else self._standalone_locked_session()
        with ctx as db:
            last = db.execute(
                select(func.coalesce(func.max(LivermoreCatalogVersion.version), 0))
                .where(LivermoreCatalogVersion.kind == kind)
            ).scalar() or 0
            version = last + 1
            db.add(LivermoreCatalogVersion(kind=kind, version=version,
                                           source_stats=stats, coverage_summary=coverage,
                                           status="published"))
            existing = {
                (r.exchange, r.code): r
                for r in db.execute(select(LivermoreInstrument)).scalars().all()
            }
            for key, m in members.items():
                row = existing.get(key)
                if row is None:
                    db.add(LivermoreInstrument(catalog_version=version, **m))
                else:
                    row.name = m["name"]
                    row.asset_type = m["asset_type"]
                    row.board = m["board"]
                    if m["listed_date"] is not None:
                        row.listed_date = m["listed_date"]
                    if m["delisted_date"] is not None or m["status"] == "listed":
                        row.delisted_date = m["delisted_date"]
                    row.status = m["status"]
                    row.source_evidence = m["source_evidence"]
                    row.catalog_version = version
            for key, row in existing.items():
                if key in members or row.asset_type not in types:
                    continue
                if row.status == "delisted":
                    continue
                if key in pending_keys or not has_independent_evidence(row.asset_type, row.status, row.source_evidence):
                    row.status = "unverified"
                    ev = dict(row.source_evidence or {})
                    ev["unverified_at_version"] = version
                    row.source_evidence = ev
            db.commit()
        return version

    def spot_verify(
        self,
        keys: list[tuple[str, str]],
        *,
        reverify_cached: bool = False,
    ) -> dict[str, Any]:
        """新增/导入确认时对目录外代码、缺证据旧行或陈旧目录新增代码执行定点 GM 核验并持久化（补核 1 + R2-03）。

        返回 {"resolved": {(ex, code): dict}, "gm_unavailable": set[(ex, code)], "unconfirmed": set[(ex, code)]}：
        - GM 不可达/超时/熔断时，待查键进入 gm_unavailable，调用方必须返回 503 依赖暂不可用，禁止伪报“未找到”；
        - GM HTTP 200 正常返回但未包含某已存陈旧/待核验代码时，不伪报退市，也不沿用旧 listed 放行新增，而是归入 unconfirmed；
        - GM 返回过去或当日退市日期时准确标记 status='delisted'；
        - 已确认有效类型的证券同步持久化入 livermore_instruments。
        """
        out: dict[tuple[str, str], dict] = {}
        gm_unavailable: set[tuple[str, str]] = set()
        unconfirmed: set[tuple[str, str]] = set()
        if not keys:
            return {"resolved": out, "gm_unavailable": gm_unavailable, "unconfirmed": unconfirmed}
        dedup_keys = list(dict.fromkeys(keys))
        cached = self.get_members(dedup_keys)
        to_query: list[tuple[str, str]] = []
        for key in dedup_keys:
            c_row = cached.get(key)
            if (
                c_row is not None
                and not reverify_cached
                and c_row.get("status") != "unverified"
                and has_independent_evidence(c_row["asset_type"], c_row["status"], c_row.get("source_evidence"))
            ):
                out[key] = c_row
            else:
                to_query.append(key)
        if not to_query:
            return {"resolved": out, "gm_unavailable": gm_unavailable, "unconfirmed": unconfirmed}

        info = self._gm.instrumentinfos([f"{e}.{c}" for e, c in to_query])
        if info is None:
            gm_unavailable.update(to_query)
            return {"resolved": out, "gm_unavailable": gm_unavailable, "unconfirmed": unconfirmed}

        today = now_bj().date()
        to_persist: list[dict[str, Any]] = []
        for e, c in to_query:
            prev = cached.get((e, c))
            item = info.get(f"{e}.{c}")
            if not item:
                # R2-03：定点查询成功返回空结果，不证明已退市，但绝不能将陈旧或未核实旧行继续当作已确认 listed 新入池
                if prev is not None:
                    unconfirmed.add((e, c))
                continue
            st, ext = item.get("sec_type"), item.get("sec_type_ext")
            cls = classify_stock(c)
            board = None
            if st == 1:
                if cls is not None and cls[0] == e:
                    at = "stock"
                    board = cls[1]
                else:
                    at = "pending"
            elif ext == 2002 and fund_exchange(c) == e:
                at = "etf"
            elif st == 2 and fund_exchange(c) == e:
                if "LOF" in str(item.get("sec_name", "")).upper() or (prev and prev.get("asset_type") == "lof"):
                    at = "lof"
                elif prev and prev.get("asset_type") == "etf":
                    at = "etf"
                else:
                    at = "pending"
            else:
                at = "pending"
            ld = _parse_date(item.get("listed_date")) or (
                _parse_date(prev.get("listed_date")) if prev else None
            )
            dd = _parse_date(item.get("delisted_date"))
            clean_dd = dd if (dd and dd.isoformat() != GM_DELIST_SENTINEL) else None
            status = "delisted" if (clean_dd and clean_dd <= today) else "listed"
            name = str(item.get("sec_name") or (prev.get("name") if prev else "") or c).strip() or c
            ev = {
                "sources": list(dict.fromkeys([*((prev.get("source_evidence") or {}).get("sources", []) if prev else []), "gm_spot_verify"])),
                "gm": {"sec_type": st, "sec_type_ext": ext, "sec_name": item.get("sec_name")},
            }
            cat_ver = prev["catalog_version"] if prev else 0
            rec = {
                "exchange": e, "code": c, "name": name,
                "asset_type": at, "board": board,
                "listed_date": ld.isoformat() if ld else None,
                "delisted_date": clean_dd.isoformat() if clean_dd else None,
                "status": status, "source_evidence": ev,
                "catalog_version": cat_ver,
            }
            out[(e, c)] = rec
            if at in ("stock", "etf", "lof"):
                to_persist.append({
                    "exchange": e, "code": c, "name": name,
                    "asset_type": at, "board": board,
                    "listed_date": ld, "delisted_date": clean_dd,
                    "status": status, "source_evidence": ev,
                    "catalog_version": cat_ver,
                })

        if to_persist:
            with SessionLocal() as db:
                for m in to_persist:
                    row = db.execute(
                        select(LivermoreInstrument).where(
                            LivermoreInstrument.exchange == m["exchange"],
                            LivermoreInstrument.code == m["code"],
                        )
                    ).scalar_one_or_none()
                    if row is None:
                        db.add(LivermoreInstrument(**m))
                    else:
                        row.name = m["name"]
                        row.asset_type = m["asset_type"]
                        row.board = m["board"]
                        row.listed_date = m["listed_date"]
                        row.delisted_date = m["delisted_date"]
                        row.status = m["status"]
                        row.source_evidence = m["source_evidence"]
                db.commit()
        return {"resolved": out, "gm_unavailable": gm_unavailable, "unconfirmed": unconfirmed}

    def verify_new_codes(
        self,
        keys: list[tuple[str, str]],
        *,
        reverify_cached: bool = False,
    ) -> dict[tuple[str, str], dict]:
        """兼容接口：返回已解析的证券元数据映射。"""
        return self.spot_verify(keys, reverify_cached=reverify_cached)["resolved"]