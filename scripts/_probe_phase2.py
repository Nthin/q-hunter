# -*- coding: utf-8 -*-
"""数据源能力边界探测 · 第二批（今天可测完的非周期性点）

PF-05/PF-07/PF-09, RA-07/RA-08, NH-04/NH-05, C14(延迟)/C15(限流)/C16(异常参数),
C17/C18(交叉核验)。不写业务表。NH-05 需要 PG 连接（读 DATABASE_URL）。
"""

from __future__ import annotations

import json
import math
import os
import statistics
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import requests

DC = "https://datacenter-web.eastmoney.com/api/data/v1/get"
S = requests.Session()
S.trust_env = False
S.headers.update(
    {"User-Agent": "Mozilla/5.0", "Referer": "https://data.eastmoney.com/"}
)
OUT = "/tmp/datasource_probe2"
os.makedirs(OUT, exist_ok=True)


def get(rn, filt="", sc="NOTICE_DATE", st="-1", ps=50, pn=1, timeout=20.0):
    p = {
        "reportName": rn,
        "columns": "ALL",
        "quoteColumns": "",
        "filter": filt,
        "pageNumber": str(pn),
        "pageSize": str(ps),
        "sortTypes": st,
        "sortColumns": sc,
        "source": "WEB",
        "client": "WEB",
        "v": "1",
    }
    t0 = time.monotonic()
    try:
        r = S.get(DC, params=p, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return None, time.monotonic() - t0, f"ERR:{type(exc).__name__}"
    dt = time.monotonic() - t0
    if r.status_code != 200:
        return None, dt, f"H{r.status_code}"
    try:
        return r.json(), dt, "ok"
    except Exception:  # noqa: BLE001
        return None, dt, "badjson"


def scan(rn, sc, ps=500, mx_pages=20, filt=""):
    rows = []
    for p in range(1, mx_pages + 1):
        pl, _, tag = get(rn, filt=filt, sc=sc, ps=ps, pn=p)
        if tag != "ok" or not pl:
            break
        data = ((pl.get("result") or {}).get("data")) or []
        if not data:
            break
        rows.extend(data)
        if len(rows) >= ((pl.get("result") or {}).get("count") or 9e9):
            break
        time.sleep(0.12)
    return rows


def dump(name, obj):
    path = os.path.join(OUT, name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, default=str)
    print(f"  [dump] {path}")


def rate(a, b):
    return round(a / b, 4) if b else 0.0


# ===========================================================================
# PF 业绩预告
# ===========================================================================
def pf_logic_consistency():
    print("\n=== PF-05 类型与数值逻辑一致性 ===")
    rows = scan("RPT_PUBLIC_OP_NEWPREDICT", "NOTICE_DATE", ps=500, mx_pages=10)
    n = len(rows)
    print(f"  样本 {n} 行")

    def num(x):
        return x if isinstance(x, (int, float)) else None

    pos_types = {"预增", "略增", "续盈", "扭亏"}
    # 冲突规则
    pos_type_neg_amt = 0  # 预增类但金额上下限均为负
    neg_type_pos_amt = 0  # 预减/首亏/续亏类但金额上下限均为正
    niu_kui_still_neg = 0  # 扭亏但金额上下限仍均为负
    shou_kui_pos = 0  # 首亏但金额上下限均为正
    cross_zero = 0  # 上下限跨越0
    pairs = 0
    for r in rows:
        lo, hi = num(r.get("PREDICT_AMT_LOWER")), num(r.get("PREDICT_AMT_UPPER"))
        if lo is None or hi is None:
            continue
        pairs += 1
        t = r.get("PREDICT_TYPE")
        if lo > hi:
            pass  # 已知 0
        if lo < 0 < hi or hi < 0 < lo:
            cross_zero += 1
        if t in pos_types and lo < 0 and hi < 0:
            pos_type_neg_amt += 1
            if t == "扭亏":
                niu_kui_still_neg += 1
        if t in {"预减", "略减", "首亏", "续亏", "增亏"} and lo > 0 and hi > 0:
            neg_type_pos_amt += 1
            if t == "首亏":
                shou_kui_pos += 1
    out = {
        "sample_rows": n,
        "amount_pairs": pairs,
        "positive_type_but_negative_amount_rate": rate(pos_type_neg_amt, pairs),
        "negative_type_but_positive_amount_rate": rate(neg_type_pos_amt, pairs),
        "niukui_still_negative_rate": rate(niu_kui_still_neg, pairs),
        "shoukui_positive_rate": rate(shou_kui_pos, pairs),
        "cross_zero_rate": rate(cross_zero, pairs),
        "note": "预增类金额为负/扭亏仍负通常因指标是'扣非净利润'且仍亏损但改善，需结合指标解释，非纯错误",
    }
    print(
        f"  正向类型但金额均负={pos_type_neg_amt}({out['positive_type_but_negative_amount_rate']})"
    )
    print(
        f"  负向类型但金额均正={neg_type_pos_amt}({out['negative_type_but_positive_amount_rate']})"
    )
    print(
        f"  扭亏仍均负={niu_kui_still_neg}  首亏却均正={shou_kui_pos}  跨0={cross_zero}({out['cross_zero_rate']})"
    )
    dump("pf05_logic.json", out)
    return out


def pf_revision_versions():
    print("\n=== PF-07 IS_LATEST 修正版本 ===")
    # 1. IS_LATEST 值分布
    pl, _, _ = get("RPT_PUBLIC_OP_NEWPREDICT", sc="NOTICE_DATE", ps=500)
    rows = (pl or {}).get("result", {}).get("data") or []
    is_latest_dist = Counter(r.get("IS_LATEST") for r in rows)
    print(f"  IS_LATEST 分布(首页500): {dict(is_latest_dist)}")

    # 2. 显式查 IS_LATEST='F'
    pl2, _, tag2 = get(
        "RPT_PUBLIC_OP_NEWPREDICT", filt="(IS_LATEST='F')", sc="NOTICE_DATE", ps=50
    )
    res2 = (pl2 or {}).get("result") or {}
    f_rows = res2.get("data") or []
    print(f"  filter IS_LATEST='F': count={res2.get('count')} rows={len(f_rows)}")

    # 3. 找有多个 NOTICE_DATE 的 (股票,报告期)
    multi = Counter()
    for r in rows:
        multi[(r.get("SECURITY_CODE"), r.get("REPORT_DATE"))] += 1
    multi_notice = [k for k, v in multi.items() if v > 1]
    sample_multi = []
    if multi_notice:
        code, rp = multi_notice[0]
        pl3, _, _ = get(
            "RPT_PUBLIC_OP_NEWPREDICT",
            filt=f"(SECURITY_CODE=\"{code}\")(REPORT_DATE='{str(rp)[:10]}')",
            sc="NOTICE_DATE",
            ps=50,
        )
        sample_multi = (pl3 or {}).get("result", {}).get("data") or []
    out = {
        "is_latest_dist_homepage": dict(is_latest_dist),
        "is_latest_F_count": res2.get("count"),
        "is_latest_F_rows_sampled": len(f_rows),
        "multi_notice_events_in_sample": len(multi_notice),
        "sample_event_rows": [
            {
                "notice_date": str(r.get("NOTICE_DATE"))[:10],
                "type": r.get("PREDICT_TYPE"),
                "fin": r.get("PREDICT_FINANCE"),
                "amt": [r.get("PREDICT_AMT_LOWER"), r.get("PREDICT_AMT_UPPER")],
                "is_latest": r.get("IS_LATEST"),
            }
            for r in sample_multi[:8]
        ],
        "conclusion": "接口默认只返回 IS_LATEST=T；IS_LATEST='F' 历史版本是否可查见 is_latest_F_count",
    }
    print(f"  同(股票,报告期)多 NOTICE_DATE 事件数(样本内)={len(multi_notice)}")
    if sample_multi:
        print(f"  样本事件 {multi_notice[0]} 行数={len(sample_multi)}")
    dump("pf07_revision.json", out)
    return out


def pf_text_fields():
    print("\n=== PF-09 PREDICT_CONTENT 文本字段能力 ===")
    rows = scan("RPT_PUBLIC_OP_NEWPREDICT", "NOTICE_DATE", ps=500, mx_pages=4)
    pc = [r.get("PREDICT_CONTENT") for r in rows]
    cre = [r.get("CHANGE_REASON_EXPLAIN") for r in rows]
    pc_nonnull = [x for x in pc if x]
    cre_nonnull = [x for x in cre if x]
    lens = [len(x) for x in pc_nonnull]
    out = {
        "sample": len(rows),
        "predict_content_present_rate": rate(len(pc_nonnull), len(rows)),
        "predict_content_avg_len": round(statistics.mean(lens), 1) if lens else 0,
        "predict_content_max_len": max(lens) if lens else 0,
        "predict_content_min_len": min(lens) if lens else 0,
        "change_reason_present_rate": rate(len(cre_nonnull), len(rows)),
        "change_reason_avg_len": round(
            statistics.mean([len(x) for x in cre_nonnull]), 1
        )
        if cre_nonnull
        else 0,
        "has_html_tag": any("<" in x and ">" in x for x in pc_nonnull[:200]),
        "sample_content": str(pc_nonnull[0])[:200] if pc_nonnull else None,
    }
    print(
        f"  PREDICT_CONTENT present={out['predict_content_present_rate']} avg_len={out['predict_content_avg_len']} max={out['predict_content_max_len']}"
    )
    print(
        f"  CHANGE_REASON present={out['change_reason_present_rate']} avg_len={out['change_reason_avg_len']}"
    )
    print(f"  含HTML标签={out['has_html_tag']}  样本: {out['sample_content']}")
    dump("pf09_text.json", out)
    return out


# ===========================================================================
# RA 财报预约
# ===========================================================================
def ra_date_validity():
    print("\n=== RA-07 日期合法性/交易日映射 ===")
    rows = scan("RPT_PUBLIC_BS_APPOIN", "FIRST_APPOINT_DATE", ps=500, mx_pages=10)
    weekend_appoint = 0
    weekend_actual = 0
    has_time_component = 0
    wd_counter = Counter()
    for r in rows:
        fa = str(r.get("FIRST_APPOINT_DATE"))[:10]
        ap = (
            str(r.get("ACTUAL_PUBLISH_DATE"))[:10]
            if r.get("ACTUAL_PUBLISH_DATE")
            else None
        )
        if " " in str(r.get("FIRST_APPOINT_DATE")):
            has_time_component += 1
        try:
            d = datetime.strptime(fa, "%Y-%m-%d")
            wd_counter[d.weekday()] += 1
            if d.weekday() >= 5:
                weekend_appoint += 1
        except ValueError:
            pass
        if ap and ap != "None":
            try:
                d2 = datetime.strptime(ap, "%Y-%m-%d")
                if d2.weekday() >= 5:
                    weekend_actual += 1
            except ValueError:
                pass
    out = {
        "sample": len(rows),
        "weekend_appoint_count": weekend_appoint,
        "weekend_appoint_rate": rate(weekend_appoint, len(rows)),
        "weekend_actual_publish_count": weekend_actual,
        "has_time_component_count": has_time_component,
        "weekday_dist_appoint": {
            ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][k]: v
            for k, v in wd_counter.items()
        },
    }
    print(
        f"  预约日落周末={weekend_appoint}({out['weekend_appoint_rate']})  实际披露落周末={weekend_actual}"
    )
    print(f"  预约日星期分布: {out['weekday_dist_appoint']}")
    print(f"  含时分秒字段数={has_time_component}")
    dump("ra07_date.json", out)
    return out


def ra_appoint_vs_actual():
    print("\n=== RA-08 预约 vs 实际披露偏差 ===")
    rows = scan("RPT_PUBLIC_BS_APPOIN", "FIRST_APPOINT_DATE", ps=500, mx_pages=10)
    published = [
        r
        for r in rows
        if str(r.get("IS_PUBLISH")) == "1" and r.get("ACTUAL_PUBLISH_DATE")
    ]
    diffs = []
    early = on_time = late = 0
    for r in published:
        try:
            eff = datetime.strptime(str(r.get("APPOINT_PUBLISH_DATE"))[:10], "%Y-%m-%d")
            act = datetime.strptime(str(r.get("ACTUAL_PUBLISH_DATE"))[:10], "%Y-%m-%d")
            delta = (act - eff).days
            diffs.append(delta)
            if delta < 0:
                early += 1
            elif delta == 0:
                on_time += 1
            else:
                late += 1
        except ValueError:
            continue
    out = {
        "published_sample": len(published),
        "valid_diff_pairs": len(diffs),
        "early_rate": rate(early, len(diffs)),
        "on_time_rate": rate(on_time, len(diffs)),
        "late_rate": rate(late, len(diffs)),
        "median_days_delta": statistics.median(diffs) if diffs else None,
        "p95_abs_days_delta": sorted(abs(d) for d in diffs)[int(0.95 * len(diffs)) - 1]
        if diffs
        else None,
        "max_advance_days": min(diffs) if diffs else None,
        "max_delay_days": max(diffs) if diffs else None,
    }
    print(f"  已披露样本={len(published)} 有效对={len(diffs)}")
    print(
        f"  提前={early}({out['early_rate']}) 按期={on_time}({out['on_time_rate']}) 延后={late}({out['late_rate']})"
    )
    print(
        f"  中位数偏差={out['median_days_delta']}天 p95绝对偏差={out['p95_abs_days_delta']}天"
    )
    dump("ra08_deviation.json", out)
    return out


# ===========================================================================
# NH 北向持股
# ===========================================================================
def nh_all():
    print("\n=== NH 全量 + NH-04 单位一致性 + NH-05 零持股 ===")
    rows = scan("RPT_MUTUAL_HOLDSTOCKNORTH_STA", "TRADE_DATE", ps=500, mx_pages=10)
    print(f"  全量 {len(rows)} 行")

    # NH-04 单位一致性
    mismatch = 0
    checked = 0
    ratios = []
    for r in rows:
        hs, cp, mc = (
            r.get("HOLD_SHARES"),
            r.get("CLOSE_PRICE"),
            r.get("HOLD_MARKET_CAP"),
        )
        if (
            isinstance(hs, (int, float))
            and isinstance(cp, (int, float))
            and isinstance(mc, (int, float))
            and mc > 0
        ):
            calc = hs * cp
            ratios.append(calc / mc if mc else 0)
            checked += 1
            if abs(calc - mc) / mc > 0.02:  # 2% 容差
                mismatch += 1
    neg_holding = sum(
        1
        for r in rows
        if isinstance(r.get("HOLD_SHARES"), (int, float)) and r["HOLD_SHARES"] < 0
    )
    ratio_over_100 = sum(
        1
        for r in rows
        if isinstance(r.get("HOLD_SHARES_RATIO"), (int, float))
        and r["HOLD_SHARES_RATIO"] > 100
    )

    # MUTUAL_TYPE 分布（沪股通/深股通）
    mt_counter = Counter(r.get("MUTUAL_TYPE") for r in rows)

    nh04 = {
        "checked": checked,
        "mismatch_rate_2pct": rate(mismatch, checked),
        "calc_to_actual_ratio_median": round(statistics.median(ratios), 4)
        if ratios
        else None,
        "negative_holding_count": neg_holding,
        "ratio_over_100_count": ratio_over_100,
        "mutual_type_dist": dict(mt_counter),
    }
    print(
        f"  [NH-04] 校验={checked} mismatch(>2%)={mismatch}({nh04['mismatch_rate_2pct']}) 中位比率={nh04['calc_to_actual_ratio_median']}"
    )
    print(
        f"  [NH-04] 负持股={neg_holding} 比例>100={ratio_over_100} MUTUAL_TYPE={dict(mt_counter)}"
    )
    dump("nh04_unit.json", nh04)

    # NH-05 零持股/缺失：与全 A 股池对比
    nh05 = {
        "north_holding_count": len(rows),
        "north_symbols": sorted({str(r.get("SECURITY_CODE")) for r in rows}),
    }
    try:
        url = os.environ.get("DATABASE_URL") or os.environ.get(
            "SQLALCHEMY_DATABASE_URL"
        )
        if url:
            from sqlalchemy import create_engine, text as satext

            eng = create_engine(url)
            with eng.connect() as conn:
                total = conn.execute(
                    satext(
                        "SELECT count(*) FROM security_instruments WHERE symbol ~ '^(60|00)'"
                    )
                ).scalar()
                # 取主板+全 A 两个口径
                all_syms = {
                    r[0]
                    for r in conn.execute(
                        satext("SELECT symbol FROM security_instruments")
                    ).fetchall()
                }
            nh05["db_total_securities"] = total
            nh05["db_all_symbols_count"] = len(all_syms)
            north_set = set(nh05["north_symbols"])
            in_db_not_north = all_syms - north_set
            nh05["in_db_not_in_north_count"] = len(in_db_not_north)
            # 抽样：不在北向的票是否是沪深股通标的（简单按代码前缀估算）
            not_north_samples = sorted(list(in_db_not_north))[:10]
            nh05["not_in_north_samples"] = not_north_samples
            print(
                f"  [NH-05] DB证券总数={len(all_syms)} 北向有持股={len(north_set)} DB有但北向无={len(in_db_not_north)}"
            )
    except Exception as exc:  # noqa: BLE001
        nh05["db_error"] = str(exc)
        print(f"  [NH-05] DB 读取失败: {exc}")
    dump("nh05_absence.json", nh05)
    return nh04, nh05


# ===========================================================================
# C14 延迟 + C15 限流（只对 PF datacenter 代表性测试）
# ===========================================================================
def reliability():
    print("\n=== C14 延迟基线 + C15 限流梯度（PF 代表 datacenter）===")
    # C14：连续 30 次轻量请求
    lats = []
    tags = Counter()
    for _ in range(30):
        _, dt, tag = get("RPT_PUBLIC_OP_NEWPREDICT", sc="NOTICE_DATE", ps=1)
        lats.append(dt * 1000)
        tags[tag] += 1
        time.sleep(0.1)
    lats_sorted = sorted(lats)
    c14 = {
        "requests": 30,
        "success_rate": rate(tags.get("ok", 0), 30),
        "latency_ms": {
            "p50": round(lats_sorted[14]),
            "p90": round(lats_sorted[26]),
            "p95": round(lats_sorted[28]),
            "p99": round(lats_sorted[28]),  # n=30，p99≈max
            "max": round(lats_sorted[-1]),
            "min": round(lats_sorted[0]),
        },
        "tags": dict(tags),
    }
    print(
        f"  [C14] 成功率={c14['success_rate']} p50={c14['latency_ms']['p50']}ms p95={c14['latency_ms']['p95']}ms max={c14['latency_ms']['max']}ms"
    )

    # C15：并发梯度 1/2/4，每级 8 个请求，出现限流/异常即停
    c15 = {}
    for conc in (1, 2, 4):
        results = []
        t0 = time.monotonic()

        def one(_):
            _, dt, tag = get("RPT_PUBLIC_OP_NEWPREDICT", sc="NOTICE_DATE", ps=1)
            return dt * 1000, tag

        with ThreadPoolExecutor(max_workers=conc) as ex:
            futs = [ex.submit(one, i) for i in range(8)]
            for f in as_completed(futs):
                results.append(f.result())
        wall = time.monotonic() - t0
        ok = sum(1 for _, t in results if t == "ok")
        bad = [t for _, t in results if t != "ok"]
        lat = sorted(d for d, t in results if t == "ok")
        c15[f"conc_{conc}"] = {
            "ok": ok,
            "bad": len(bad),
            "bad_tags": dict(Counter(bad)),
            "wall_seconds": round(wall, 2),
            "latency_p95_ms": round(lat[int(0.95 * len(lat)) - 1])
            if len(lat) > 1
            else None,
        }
        print(
            f"  [C15] 并发={conc} ok={ok} bad={len(bad)} wall={wall:.2f}s bad_tags={dict(Counter(bad))}"
        )
        if bad:
            print("  [C15] 出现异常，停止加压")
            break
        time.sleep(0.5)
    dump("reliability.json", {"c14_latency": c14, "c15_concurrency": c15})
    return c14, c15


# ===========================================================================
# C16 异常参数
# ===========================================================================
def anomaly_params():
    print("\n=== C16 异常参数 ===")
    cases = [
        (
            "PF 错日期",
            "RPT_PUBLIC_OP_NEWPREDICT",
            "(NOTICE_DATE='1900-01-01')",
            "NOTICE_DATE",
        ),
        (
            "PF 错股票",
            "RPT_PUBLIC_OP_NEWPREDICT",
            '(SECURITY_CODE="999999")',
            "NOTICE_DATE",
        ),
        ("PF 超大pageSize", "RPT_PUBLIC_OP_NEWPREDICT", "", "NOTICE_DATE"),
        ("RA 空filter全量", "RPT_PUBLIC_BS_APPOIN", "", "FIRST_APPOINT_DATE"),
        (
            "NH 不存在日期",
            "RPT_MUTUAL_HOLDSTOCKNORTH_STA",
            "(TRADE_DATE='1900-01-01')",
            "TRADE_DATE",
        ),
        ("不存在的reportName", "RPT_FAKE_NONEXISTENT", "", "TRADE_DATE"),
    ]
    out = {}
    for label, rn, filt, sc in cases:
        ps = 100000 if "超大" in label else 5
        pl, dt, tag = get(rn, filt=filt, sc=sc, ps=ps)
        rc = None
        if pl:
            rc = pl.get("success")
        res = (pl or {}).get("result") or {}
        row_cnt = len(res.get("data") or []) if res else 0
        out[label] = {
            "tag": tag,
            "http_business_success": rc,
            "count": res.get("count"),
            "rows_returned": row_cnt,
            "actual_page_size_when_huge": row_cnt if "超大" in label else None,
            "latency_ms": round(dt * 1000),
        }
        print(
            f"  {label}: tag={tag} success={rc} count={res.get('count')} rows={row_cnt}"
        )
    dump("c16_anomaly.json", out)
    return out


# ===========================================================================
# C17/C18 交叉核验
# ===========================================================================
def cross_validate():
    print("\n=== C17/C18 交叉核验（同事件不同查询路径一致性）===")
    # PF：全量首页取一个事件，再用 CODE+DATE filter 单查，比对字段
    pl, _, _ = get("RPT_PUBLIC_OP_NEWPREDICT", sc="NOTICE_DATE", ps=50)
    rows = (pl or {}).get("result", {}).get("data") or []
    out = {"pf_cross_checks": []}
    if rows:
        sample = rows[0]
        code, nd = sample.get("SECURITY_CODE"), str(sample.get("NOTICE_DATE"))[:10]
        pl2, _, _ = get(
            "RPT_PUBLIC_OP_NEWPREDICT",
            filt=f"(SECURITY_CODE=\"{code}\")(NOTICE_DATE='{nd}')",
            sc="NOTICE_DATE",
            ps=50,
        )
        rows2 = (pl2 or {}).get("result", {}).get("data") or []
        # 比对该事件（同 PREDICT_FINANCE_CODE）字段是否一致
        fin = sample.get("PREDICT_FINANCE_CODE")
        match_row = next(
            (r for r in rows2 if r.get("PREDICT_FINANCE_CODE") == fin), None
        )
        if match_row:
            keys = [
                "PREDICT_TYPE",
                "PREDICT_AMT_LOWER",
                "PREDICT_AMT_UPPER",
                "PREDICT_RATIO_LOWER",
                "PREYEAR_SAME_PERIOD",
            ]
            diffs = {
                k: (sample.get(k), match_row.get(k))
                for k in keys
                if sample.get(k) != match_row.get(k)
            }
            out["pf_cross_checks"].append(
                {
                    "symbol": code,
                    "notice_date": nd,
                    "finance_code": fin,
                    "rows_via_filter": len(rows2),
                    "field_diffs": diffs,
                    "consistent": len(diffs) == 0,
                }
            )
            print(
                f"  PF {code} {nd}: filter查到{len(rows2)}行 字段一致={len(diffs) == 0} diffs={diffs}"
            )

    # RA 交叉：同股票 filter vs 全量里的
    pl, _, _ = get("RPT_PUBLIC_BS_APPOIN", sc="FIRST_APPOINT_DATE", ps=50)
    rows = (pl or {}).get("result", {}).get("data") or []
    out["ra_cross_checks"] = []
    if rows:
        sample = rows[0]
        code = sample.get("SECURITY_CODE")
        pl2, _, _ = get(
            "RPT_PUBLIC_BS_APPOIN",
            filt=f'(SECURITY_CODE="{code}")',
            sc="FIRST_APPOINT_DATE",
            ps=20,
        )
        rows2 = (pl2 or {}).get("result", {}).get("data") or []
        match_row = next(
            (r for r in rows2 if r.get("REPORT_DATE") == sample.get("REPORT_DATE")),
            None,
        )
        if match_row:
            keys = [
                "FIRST_APPOINT_DATE",
                "APPOINT_PUBLISH_DATE",
                "IS_PUBLISH",
                "ACTUAL_PUBLISH_DATE",
                "FIRST_CHANGE_DATE",
            ]
            diffs = {
                k: (sample.get(k), match_row.get(k))
                for k in keys
                if sample.get(k) != match_row.get(k)
            }
            out["ra_cross_checks"].append(
                {
                    "symbol": code,
                    "rows_via_filter": len(rows2),
                    "consistent": len(diffs) == 0,
                    "diffs": diffs,
                }
            )
            print(
                f"  RA {code}: filter查到{len(rows2)}行 一致={len(diffs) == 0} diffs={diffs}"
            )

    # Provider 对账：同事件 raw API vs provider 输出
    out["provider_vs_raw"] = {}
    try:
        sys.path.insert(0, "/app")
        from app.services.data.akshare_provider import AkshareProvider

        ap = AkshareProvider()
        code = "601123"
        # raw
        pl, _, _ = get(
            "RPT_PUBLIC_OP_NEWPREDICT",
            filt=f'(SECURITY_CODE="{code}")',
            sc="NOTICE_DATE",
            ps=5,
        )
        raw_rows = (pl or {}).get("result", {}).get("data") or []
        raw_fields = sorted(raw_rows[0].keys()) if raw_rows else []
        # provider
        r = ap.sector.get_performance_forecast(code, page_size=5)
        prov_fields = sorted(
            (r.data[0].keys() if r.data and isinstance(r.data, list) else [])
        )
        out["provider_vs_raw"]["pf"] = {
            "raw_field_count": len(raw_fields),
            "provider_field_count": len(prov_fields),
            "dropped_by_provider": sorted(set(raw_fields) - set(prov_fields)),
            "raw_sample": {
                k: raw_rows[0].get(k)
                for k in ["PREDICT_TYPE", "PREDICT_AMT_LOWER", "PREDICT_RATIO_LOWER"]
            }
            if raw_rows
            else None,
        }
        print(
            f"  PF raw字段={len(raw_fields)} provider字段={len(prov_fields)} 丢弃={len(set(raw_fields) - set(prov_fields))}"
        )
    except Exception as exc:  # noqa: BLE001
        out["provider_vs_raw"]["error"] = str(exc)
        print(f"  provider对账失败: {exc}")
    dump("c17_c18_cross.json", out)
    return out


def main():
    print(f"phase2 start @ {datetime.now()}")
    pf_logic_consistency()
    pf_revision_versions()
    pf_text_fields()
    ra_date_validity()
    ra_appoint_vs_actual()
    nh_all()
    reliability()
    anomaly_params()
    cross_validate()
    print(f"\nphase2 done @ {datetime.now()}")


if __name__ == "__main__":
    main()
