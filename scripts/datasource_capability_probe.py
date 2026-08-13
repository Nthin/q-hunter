#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据源能力边界探测 · 第一批静态扫描

针对 东财 datacenter 三报表（业绩预告 RPT_PUBLIC_OP_NEWPREDICT / 财报预约
RPT_PUBLIC_BS_APPOIN / 北向持股 RPT_MUTUAL_HOLDSTOCKNORTH_STA）做字段全集、
粒度、唯一键、枚举、历史深度、覆盖、分页完整性与 provider 三方对账，输出原始
快照 JSON 与能力卡摘要。

独立运行，不写业务表，不改 models.py。仅依赖 requests（provider 对账部分
try-import 项目模块，失败则跳过）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
from collections import Counter, defaultdict
from typing import Any

import requests

DC = "https://datacenter-web.eastmoney.com/api/data/v1/get"
SESSION = requests.Session()
SESSION.trust_env = False
SESSION.headers.update(
    {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://data.eastmoney.com/",
    }
)


# ---------------------------------------------------------------------------
# 通用请求层
# ---------------------------------------------------------------------------
def dc_get(
    report_name: str,
    *,
    columns: str = "ALL",
    filt: str = "",
    sort_columns: str,
    sort_types: str = "-1",
    page_no: int = 1,
    page_size: int = 50,
    timeout: float = 20.0,
) -> tuple[str, dict | None, float]:
    params = {
        "reportName": report_name,
        "columns": columns,
        "quoteColumns": "",
        "filter": filt,
        "pageNumber": str(page_no),
        "pageSize": str(page_size),
        "sortTypes": sort_types,
        "sortColumns": sort_columns,
        "source": "WEB",
        "client": "WEB",
        "v": "1",
    }
    t0 = time.monotonic()
    try:
        r = SESSION.get(DC, params=params, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return f"ERR:{type(exc).__name__}", None, time.monotonic() - t0
    dt = time.monotonic() - t0
    if r.status_code != 200:
        return f"H{r.status_code}", None, dt
    try:
        payload = r.json()
    except Exception:  # noqa: BLE001
        return "badjson", None, dt
    return "ok", payload, dt


def dc_scan(
    report_name: str,
    *,
    columns: str = "ALL",
    filt: str = "",
    sort_columns: str,
    sort_types: str = "-1",
    page_size: int = 500,
    max_pages: int = 60,
    max_rows: int | None = None,
    sleep: float = 0.15,
) -> dict[str, Any]:
    """翻页拉取。返回 {rows, total, pages, fetched, page_trace, errors}。"""
    rows: list[dict] = []
    total = None
    pages = None
    trace = []
    errors = []
    page = 1
    while page <= max_pages:
        tag, payload, dt = dc_get(
            report_name,
            columns=columns,
            filt=filt,
            sort_columns=sort_columns,
            sort_types=sort_types,
            page_no=page,
            page_size=page_size,
        )
        if tag != "ok" or payload is None:
            errors.append({"page": page, "tag": tag})
            break
        rc = payload.get("success", True)
        result = payload.get("result") or {}
        data_rows = result.get("data") or []
        if total is None:
            try:
                total = int(result.get("count"))
            except (TypeError, ValueError):
                total = None
        if pages is None:
            try:
                pages = int(result.get("pages"))
            except (TypeError, ValueError):
                pages = None
        trace.append(
            {"page": page, "rows": len(data_rows), "latency_ms": round(dt * 1000)}
        )
        if not data_rows:
            break
        rows.extend(r for r in data_rows if isinstance(r, dict))
        if max_rows is not None and len(rows) >= max_rows:
            rows = rows[:max_rows]
            break
        if total is not None and len(rows) >= total:
            break
        if pages is not None and page >= pages:
            break
        page += 1
        time.sleep(sleep)
    return {
        "rows": rows,
        "total": total,
        "pages": pages,
        "fetched": len(rows),
        "page_trace": trace,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# 统计工具
# ---------------------------------------------------------------------------
def field_stats(rows: list[dict]) -> dict[str, Any]:
    """字段全集 + 出现率 + 类型 + 空值率 + 基数。"""
    n = len(rows) or 1
    fields: dict[str, Any] = {}
    for r in rows:
        for k, v in r.items():
            f = fields.setdefault(
                k,
                {
                    "present": 0,
                    "null": 0,
                    "types": Counter(),
                    "values": Counter(),
                    "num_min": None,
                    "num_max": None,
                },
            )
            f["present"] += 1
            if v is None or v == "":
                f["null"] += 1
                f["types"]["null"] += 1
                continue
            f["types"][type(v).__name__] += 1
            if isinstance(v, (int, float)):
                f["num_min"] = v if f["num_min"] is None else min(f["num_min"], v)
                f["num_max"] = v if f["num_max"] is None else max(f["num_max"], v)
            else:
                f["values"][str(v)] += 1
    out = {}
    for k, f in fields.items():
        cardinality = len(f["values"]) + sum(
            1 for t in ("int", "float") if f["types"].get(t)
        )
        out[k] = {
            "present_rate": round(f["present"] / n, 4),
            "null_rate": round(f["null"] / n, 4),
            "types": dict(f["types"]),
            "cardinality": cardinality,
            "top_values": f["values"].most_common(8),
            "num_min": f["num_min"],
            "num_max": f["num_max"],
        }
    return out


def unique_counts(rows: list[dict], combos: list[tuple[str, ...]]) -> dict[str, int]:
    out = {}
    for combo in combos:
        seen = set()
        for r in rows:
            seen.add(tuple(r.get(c) for c in combo))
        out["_".join(combo)] = len(seen)
    out["_total_rows"] = len(rows)
    return out


def rate(cond_true: int, total: int) -> float:
    return round(cond_true / total, 4) if total else 0.0


# ---------------------------------------------------------------------------
# 分页完整性 C06
# ---------------------------------------------------------------------------
def pagination_probe(
    report_name: str, sort_columns: str, filt: str = ""
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    # pageSize 梯度
    for ps in (1, 10, 50, 100, 500, 1000, 2000):
        tag, payload, dt = dc_get(
            report_name,
            filt=filt,
            sort_columns=sort_columns,
            page_no=1,
            page_size=ps,
        )
        if tag != "ok" or payload is None:
            out[f"ps_{ps}"] = {"tag": tag}
            continue
        result = payload.get("result") or {}
        rows = result.get("data") or []
        out[f"ps_{ps}"] = {
            "returned": len(rows),
            "count": result.get("count"),
            "pages": result.get("pages"),
            "latency_ms": round(dt * 1000),
        }
        time.sleep(0.2)

    # 两遍抓取比对（首页前3页，检测跨页重复与边界漂移）
    def grab(pass_label: str):
        seen = []
        for p in (1, 2, 3):
            tag, payload, _ = dc_get(
                report_name,
                filt=filt,
                sort_columns=sort_columns,
                page_no=p,
                page_size=50,
            )
            rows = ((payload or {}).get("result") or {}).get("data") or []
            seen.extend(rows)
            time.sleep(0.15)
        return seen

    p1 = grab("p1")
    p2 = grab("p2")

    def keyset(rows):
        return {
            json.dumps(r, sort_keys=True, ensure_ascii=False, default=str) for r in rows
        }

    k1, k2 = keyset(p1), keyset(p2)
    out["two_pass"] = {
        "pass1_rows": len(p1),
        "pass2_rows": len(p2),
        "identical": k1 == k2,
        "only_in_pass1": len(k1 - k2),
        "only_in_pass2": len(k2 - k1),
        "pass1_first_key": json.dumps(p1[0], ensure_ascii=False, default=str)[:200]
        if p1
        else None,
        "pass2_first_key": json.dumps(p2[0], ensure_ascii=False, default=str)[:200]
        if p2
        else None,
    }
    return out


# ---------------------------------------------------------------------------
# PF 业绩预告
# ---------------------------------------------------------------------------
def probe_pf(out_dir: str) -> dict[str, Any]:
    RPT = "RPT_PUBLIC_OP_NEWPREDICT"
    SORT = "NOTICE_DATE"
    print("\n" + "=" * 70)
    print("=== 业绩预告 RPT_PUBLIC_OP_NEWPREDICT 静态扫描 ===")
    print("=" * 70)

    # 大样本：columns=ALL 翻页
    scan = dc_scan(RPT, sort_columns=SORT, page_size=500, max_pages=20, max_rows=10000)
    rows = scan["rows"]
    print(
        f"[PF-C01] 大样本 fetched={len(rows)} total={scan['total']} pages={scan['pages']}"
    )

    fst = field_stats(rows)
    print(f"[PF-C01] 字段数={len(fst)} 字段列表:")
    for k in sorted(fst):
        s = fst[k]
        print(
            f"   {k:<28} present={s['present_rate']:.3f} null={s['null_rate']:.3f} types={s['types']} card={s['cardinality']}"
        )

    # 粒度 PF-01
    grain = unique_counts(
        rows,
        [
            ("SECURITY_CODE",),
            ("SECURITY_CODE", "REPORT_DATE"),
            ("SECURITY_CODE", "REPORT_DATE", "NOTICE_DATE"),
            ("SECURITY_CODE", "REPORT_DATE", "NOTICE_DATE", "PREDICT_TYPE"),
            ("SECURITY_CODE", "NOTICE_DATE"),
        ],
    )
    print(f"[PF-01] 粒度 unique: {grain}")

    # PREDICT_TYPE 枚举（大样本）PF-02
    pt_counter = Counter(r.get("PREDICT_TYPE") for r in rows)
    print(f"[PF-02] PREDICT_TYPE 大样本枚举({len(rows)}行): {dict(pt_counter)}")

    # PREDICT_FINANCE 指标字段 PF-03
    pf_counter = Counter(r.get("PREDICT_FINANCE") for r in rows)
    print(f"[PF-03] PREDICT_FINANCE 指标枚举 top: {pf_counter.most_common(12)}")

    # 金额单位 PF-04
    amt_lo = [r.get("PREDICT_AMT_LOWER") for r in rows]
    amt_hi = [r.get("PREDICT_AMT_UPPER") for r in rows]
    lo_nonnull = [x for x in amt_lo if x not in (None, "")]
    hi_nonnull = [x for x in amt_hi if x not in (None, "")]
    lower_gt_upper = sum(
        1
        for r in rows
        if isinstance(r.get("PREDICT_AMT_LOWER"), (int, float))
        and isinstance(r.get("PREDICT_AMT_UPPER"), (int, float))
        and r["PREDICT_AMT_LOWER"] > r["PREDICT_AMT_UPPER"]
    )
    amt_pairs = sum(
        1
        for r in rows
        if isinstance(r.get("PREDICT_AMT_LOWER"), (int, float))
        and isinstance(r.get("PREDICT_AMT_UPPER"), (int, float))
    )
    amt_stats = {
        "lower_null_rate": rate(len(rows) - len(lo_nonnull), len(rows)),
        "upper_null_rate": rate(len(rows) - len(hi_nonnull), len(rows)),
        "lower_gt_upper_rate": rate(lower_gt_upper, amt_pairs),
        "negative_lower_rate": rate(
            sum(1 for x in lo_nonnull if isinstance(x, (int, float)) and x < 0),
            len(lo_nonnull) or 1,
        ),
        "abs_min": min(
            (abs(x) for x in lo_nonnull if isinstance(x, (int, float))), default=None
        ),
        "abs_max": max(
            (abs(x) for x in hi_nonnull if isinstance(x, (int, float))), default=None
        ),
    }
    print(f"[PF-04] 金额统计: {amt_stats}")

    # 报告期分布 PF-06
    rp_counter = Counter(str(r.get("REPORT_DATE"))[:10] for r in rows)
    print(f"[PF-06] REPORT_DATE 报告期分布 top: {rp_counter.most_common(12)}")

    # 覆盖范围 PF-10（市场）
    def market_of(code):
        c = str(code)
        if c.startswith("60"):
            return "sh_main"
        if c.startswith("00"):
            return "sz_main"
        if c.startswith("30"):
            return "chinext"
        if c.startswith("68"):
            return "star"
        if c.startswith(("43", "83", "87", "92")):
            return "bse"
        return "other"

    mkt_counter = Counter(market_of(r.get("SECURITY_CODE")) for r in rows)
    print(f"[PF-10] 市场覆盖(大样本): {dict(mkt_counter)}")

    # 历史深度 PF-11：升序首页 + 按年 count
    tag, payload, _ = dc_get(
        RPT, filt="", sort_columns=SORT, sort_types="1", page_no=1, page_size=5
    )
    asc_rows = ((payload or {}).get("result") or {}).get("data") or []
    earliest = asc_rows[0].get("NOTICE_DATE") if asc_rows else None
    print(f"[PF-11] 最早 NOTICE_DATE(升序首页)={earliest}")
    year_count: dict[str, int] = {}
    for y in range(2015, 2027):
        _, pl, _ = dc_get(
            RPT,
            filt=f"(NOTICE_DATE>='{y}-01-01')(NOTICE_DATE<='{y}-12-31')",
            sort_columns=SORT,
            page_no=1,
            page_size=1,
        )
        c = ((pl or {}).get("result") or {}).get("count")
        year_count[str(y)] = c
        time.sleep(0.15)
    print(f"[PF-11] 各年度 count: {year_count}")

    # 分页完整性 C06
    pag = pagination_probe(RPT, SORT)
    print(
        f"[PF-C06] 分页: ps梯度返回行数="
        + str({k: v.get("returned") for k, v in pag.items() if k.startswith("ps_")})
    )
    print(
        f"[PF-C06] 两遍比对 identical={pag['two_pass']['identical']} only1={pag['two_pass']['only_in_pass1']} only2={pag['two_pass']['only_in_pass2']}"
    )

    snapshot = {
        "api": "RPT_PUBLIC_OP_NEWPREDICT",
        "scanned_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "total": scan["total"],
        "fetched": len(rows),
        "field_stats": fst,
        "grain": grain,
        "predict_type_sample": pt_counter,
        "predict_finance_sample": pf_counter.most_common(20),
        "amount_stats": amt_stats,
        "report_period_dist": rp_counter.most_common(20),
        "market_coverage": dict(mkt_counter),
        "earliest_notice_date": earliest,
        "yearly_count": year_count,
        "pagination": pag,
    }
    _dump(out_dir, "pf_snapshot.json", snapshot)
    return snapshot


# ---------------------------------------------------------------------------
# RA 财报预约
# ---------------------------------------------------------------------------
def probe_ra(out_dir: str) -> dict[str, Any]:
    RPT = "RPT_PUBLIC_BS_APPOIN"
    SORT = "FIRST_APPOINT_DATE"
    print("\n" + "=" * 70)
    print("=== 财报预约 RPT_PUBLIC_BS_APPOIN 静态扫描 ===")
    print("=" * 70)

    scan = dc_scan(RPT, sort_columns=SORT, page_size=500, max_pages=30)
    rows = scan["rows"]
    print(
        f"[RA-C01] 全量 fetched={len(rows)} total={scan['total']} pages={scan['pages']}"
    )

    fst = field_stats(rows)
    print(f"[RA-C01] 字段数={len(fst)} 字段列表:")
    for k in sorted(fst):
        s = fst[k]
        print(
            f"   {k:<26} present={s['present_rate']:.3f} null={s['null_rate']:.3f} types={s['types']} card={s['cardinality']}"
        )

    # 日期字段扫描 RA-02
    date_fields = {
        k: s
        for k, s in fst.items()
        if any(t in k.upper() for t in ("DATE", "TIME", "APPOINT", "PUBLISH", "CHANGE"))
    }
    print(f"[RA-02] 日期语义字段: {list(date_fields)}")

    # 粒度 RA-01
    grain = unique_counts(
        rows,
        [
            ("SECURITY_CODE",),
            ("SECURITY_CODE", "REPORT_DATE"),
            ("SECURITY_CODE", "REPORT_DATE", "FIRST_APPOINT_DATE"),
        ],
    )
    print(f"[RA-01] 粒度 unique: {grain}")

    # IS_PUBLISH 分布 RA-05
    ip_counter = Counter(str(r.get("IS_PUBLISH")) for r in rows)
    print(f"[RA-05] IS_PUBLISH 分布: {dict(ip_counter)}")
    # 交叉：IS_PUBLISH=1 但 ACTUAL_PUBLISH_DATE 空
    ip1_no_actual = sum(
        1
        for r in rows
        if str(r.get("IS_PUBLISH")) == "1" and not r.get("ACTUAL_PUBLISH_DATE")
    )
    ip0_has_actual = sum(
        1
        for r in rows
        if str(r.get("IS_PUBLISH")) == "0" and r.get("ACTUAL_PUBLISH_DATE")
    )
    print(
        f"[RA-05] IS_PUBLISH=1但ACTUAL_PUBLISH_DATE空={ip1_no_actual}  IS_PUBLISH=0但有ACTUAL={ip0_has_actual}"
    )

    # 变更日期 RA-03
    has_change1 = sum(1 for r in rows if r.get("FIRST_CHANGE_DATE"))
    has_change2 = sum(1 for r in rows if r.get("SECOND_CHANGE_DATE"))
    has_change3 = sum(1 for r in rows if r.get("THIRD_CHANGE_DATE"))
    print(
        f"[RA-03] 有一次变更={has_change1} 二次={has_change2} 三次={has_change3} (共{len(rows)})"
    )

    # 未来日历覆盖 RA-06
    fa_dates = sorted(
        {
            str(r.get("FIRST_APPOINT_DATE"))[:10]
            for r in rows
            if r.get("FIRST_APPOINT_DATE")
        }
    )
    print(
        f"[RA-06] FIRST_APPOINT_DATE 范围: {fa_dates[0] if fa_dates else None} ~ {fa_dates[-1] if fa_dates else None}  distinct={len(fa_dates)}"
    )

    # 历史深度 RA：升序首页
    tag, payload, _ = dc_get(
        RPT, filt="", sort_columns=SORT, sort_types="1", page_no=1, page_size=5
    )
    asc_rows = ((payload or {}).get("result") or {}).get("data") or []
    earliest = asc_rows[0].get("FIRST_APPOINT_DATE") if asc_rows else None
    print(f"[RA-历史] 最早 FIRST_APPOINT_DATE={earliest}")

    # REPORT_DATE 报告期分布
    rd_counter = Counter(str(r.get("REPORT_DATE"))[:10] for r in rows)
    print(f"[RA] REPORT_DATE 报告期分布 top: {rd_counter.most_common(10)}")

    # 分页
    pag = pagination_probe(RPT, SORT)
    print(
        f"[RA-C06] 分页: ps梯度返回="
        + str({k: v.get("returned") for k, v in pag.items() if k.startswith("ps_")})
    )
    print(
        f"[RA-C06] 两遍比对 identical={pag['two_pass']['identical']} only1={pag['two_pass']['only_in_pass1']} only2={pag['two_pass']['only_in_pass2']}"
    )

    snapshot = {
        "api": "RPT_PUBLIC_BS_APPOIN",
        "scanned_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "total": scan["total"],
        "fetched": len(rows),
        "field_stats": fst,
        "date_fields": list(date_fields),
        "grain": grain,
        "is_publish_dist": dict(ip_counter),
        "is_publish_cross": {
            "ip1_no_actual": ip1_no_actual,
            "ip0_has_actual": ip0_has_actual,
        },
        "change_stats": {
            "change1": has_change1,
            "change2": has_change2,
            "change3": has_change3,
        },
        "first_appoint_range": [
            fa_dates[0] if fa_dates else None,
            fa_dates[-1] if fa_dates else None,
        ],
        "earliest_first_appoint": earliest,
        "report_period_dist": rd_counter.most_common(15),
        "pagination": pag,
    }
    _dump(out_dir, "ra_snapshot.json", snapshot)
    return snapshot


# ---------------------------------------------------------------------------
# NH 北向持股
# ---------------------------------------------------------------------------
def probe_nh(out_dir: str) -> dict[str, Any]:
    RPT = "RPT_MUTUAL_HOLDSTOCKNORTH_STA"
    SORT = "TRADE_DATE"
    print("\n" + "=" * 70)
    print("=== 北向持股 RPT_MUTUAL_HOLDSTOCKNORTH_STA 静态扫描 ===")
    print("=" * 70)

    scan = dc_scan(RPT, sort_columns=SORT, page_size=500, max_pages=30)
    rows = scan["rows"]
    print(
        f"[NH-C01] 全量 fetched={len(rows)} total={scan['total']} pages={scan['pages']}"
    )

    # NH-01 真实频率
    trade_dates = sorted(
        {str(r.get("TRADE_DATE"))[:10] for r in rows if r.get("TRADE_DATE")}
    )
    intervals = []
    for i in range(1, len(trade_dates)):
        try:
            from datetime import datetime as _dt

            d0 = _dt.strptime(trade_dates[i - 1], "%Y-%m-%d")
            d1 = _dt.strptime(trade_dates[i], "%Y-%m-%d")
            intervals.append((d1 - d0).days)
        except Exception:  # noqa: BLE001
            pass
    import statistics

    freq = {
        "distinct_trade_dates": len(trade_dates),
        "date_range": [
            trade_dates[0] if trade_dates else None,
            trade_dates[-1] if trade_dates else None,
        ],
        "interval_median_days": statistics.median(intervals) if intervals else None,
        "interval_min_days": min(intervals) if intervals else None,
        "interval_max_days": max(intervals) if intervals else None,
        "all_dates": trade_dates,
    }
    print(
        f"[NH-01] distinct TRADE_DATE={freq['distinct_trade_dates']} 范围={freq['date_range']} 间隔中位数={freq['interval_median_days']}天"
    )
    # 每期记录数
    per_date = Counter(str(r.get("TRADE_DATE"))[:10] for r in rows)
    print(f"[NH-01] 各 TRADE_DATE 记录数: {dict(per_date)}")

    fst = field_stats(rows)
    print(f"[NH-C01] 字段数={len(fst)} 字段列表:")
    for k in sorted(fst):
        s = fst[k]
        print(
            f"   {k:<26} present={s['present_rate']:.3f} null={s['null_rate']:.3f} types={s['types']} card={s['cardinality']} num=[{s['num_min']},{s['num_max']}]"
        )

    # NH-02 粒度
    grain = unique_counts(
        rows,
        [
            ("SECURITY_CODE",),
            ("SECURITY_CODE", "TRADE_DATE"),
            ("SECURITY_CODE", "TRADE_DATE", "MARKET"),
        ],
    )
    print(f"[NH-02] 粒度 unique: {grain}")

    snapshot = {
        "api": "RPT_MUTUAL_HOLDSTOCKNORTH_STA",
        "scanned_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "total": scan["total"],
        "fetched": len(rows),
        "frequency": freq,
        "per_date_rows": dict(per_date),
        "field_stats": fst,
        "grain": grain,
    }
    _dump(out_dir, "nh_snapshot.json", snapshot)
    return snapshot


# ---------------------------------------------------------------------------
# C17 provider 三方对账
# ---------------------------------------------------------------------------
def probe_provider_audit(out_dir: str) -> dict[str, Any]:
    print("\n" + "=" * 70)
    print("=== C17 provider 三方对账 ===")
    print("=" * 70)
    out: dict[str, Any] = {}
    try:
        from app.services.data.akshare_provider import AkshareProvider
    except Exception as exc:  # noqa: BLE001
        print(f"[C17] 无法 import AkshareProvider: {exc}（跳过 provider 对账）")
        out["error"] = str(exc)
        _dump(out_dir, "provider_audit.json", out)
        return out

    ap = AkshareProvider()
    sample_symbol = "601123"

    # 业绩预告 provider 输出字段
    r = ap.sector.get_performance_forecast(sample_symbol, page_size=20)
    pf_fields = []
    if r.data:
        try:
            pf_fields = (
                sorted((r.data[0] if isinstance(r.data, list) else {}).keys())
                if r.data
                else []
            )
        except Exception:  # noqa: BLE001
            pf_fields = ["<unparseable>"]
    print(
        f"[C17] PF provider status={r.status} rows={len(r.data) if hasattr(r.data, '__len__') else '?'} fields={pf_fields}"
    )

    # 财报预约 provider 输出字段
    r2 = ap.sector.get_report_appointment(symbol=sample_symbol)
    ra_fields = []
    if r2.data:
        try:
            ra_fields = (
                sorted((r2.data[0] if isinstance(r2.data, list) else {}).keys())
                if r2.data
                else []
            )
        except Exception:  # noqa: BLE001
            ra_fields = ["<unparseable>"]
    print(
        f"[C17] RA provider status={r2.status} rows={len(r2.data) if hasattr(r2.data, '__len__') else '?'} fields={ra_fields}"
    )

    out = {
        "pf_provider": {
            "status": str(r.status),
            "fields": pf_fields,
            "row_count": len(r.data) if hasattr(r.data, "__len__") else None,
        },
        "ra_provider": {
            "status": str(r2.status),
            "fields": ra_fields,
            "row_count": len(r2.data) if hasattr(r2.data, "__len__") else None,
        },
        "nh_provider": "无专门 provider（HOLDSTOCKNORTH_STA 未实现）",
    }
    _dump(out_dir, "provider_audit.json", out)
    return out


def _dump(out_dir: str, name: str, obj: Any) -> None:
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, default=str)
    print(f"   [snapshot] -> {path}")


# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="all", choices=("all", "pf", "ra", "nh", "audit"))
    ap.add_argument("--out", default="/tmp/datasource_probe")
    args = ap.parse_args(argv)
    print(
        f"probe start @ {time.strftime('%Y-%m-%d %H:%M:%S')}  api={args.api} out={args.out}"
    )
    if args.api in ("all", "pf"):
        probe_pf(args.out)
    if args.api in ("all", "ra"):
        probe_ra(args.out)
    if args.api in ("all", "nh"):
        probe_nh(args.out)
    if args.api in ("all", "audit"):
        probe_provider_audit(args.out)
    print(f"\nprobe done @ {time.strftime('%Y-%m-%d %H:%M:%S')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
