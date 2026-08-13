# -*- coding: utf-8 -*-
"""NH 替代探测：用同族北向报表推算更新规律，不等季度"""

import requests, time, statistics
from collections import Counter
from datetime import datetime

S = requests.Session()
S.trust_env = False
S.headers.update(
    {"User-Agent": "Mozilla/5.0", "Referer": "https://data.eastmoney.com/"}
)
DC = "https://datacenter-web.eastmoney.com/api/data/v1/get"


def get(rn, filt="", sc="TRADE_DATE", st="-1", ps=50, pn=1):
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
    r = S.get(DC, params=p, timeout=20)
    return r.json()


def scan_dates(rn, sc, ps=500, mx_pages=20):
    """翻页收集所有 TRADE_DATE/HOLD_DATE 值"""
    dates = []
    for p in range(1, mx_pages + 1):
        pl = get(rn, sc=sc, ps=ps, pn=p)
        res = pl.get("result") or {}
        rows = res.get("data") or []
        if not rows:
            break
        for r in rows:
            d = r.get("TRADE_DATE") or r.get("HOLD_DATE")
            if d:
                dates.append(str(d)[:10])
        cnt = res.get("count")
        if cnt and len(dates) >= cnt:
            break
        time.sleep(0.12)
    return dates


print("=== 1. RPT_MUTUAL_HOLD_DET 沪深港通持股明细 ===")
# 降序首页
pl = get("RPT_MUTUAL_HOLD_DET", sc="HOLD_DATE", st="-1", ps=5)
res = pl.get("result") or {}
rows = res.get("data") or []
print(f"  降序首页: count={res.get('count')} rows={len(rows)}")
if rows:
    print(
        f"  最新 HOLD_DATE={rows[0].get('HOLD_DATE')} 字段={sorted(rows[0].keys())[:15]}"
    )
    # 升序首页
    pl2 = get("RPT_MUTUAL_HOLD_DET", sc="HOLD_DATE", st="1", ps=5)
    res2 = pl2.get("result") or {}
    rows2 = res2.get("data") or []
    print(f"  升序首页: 最早 HOLD_DATE={rows2[0].get('HOLD_DATE') if rows2 else None}")

# 翻页收集日期序列
print("  翻页收集 HOLD_DATE 序列...")
det_dates = scan_dates("RPT_MUTUAL_HOLD_DET", "HOLD_DATE", ps=500, mx_pages=10)
det_unique = sorted(set(det_dates))
print(
    f"  去重 HOLD_DATE 数={len(det_unique)} 范围={det_unique[0] if det_unique else None}~{det_unique[-1] if det_unique else None}"
)
if len(det_unique) > 1:
    intervals = []
    for i in range(1, len(det_unique)):
        try:
            d0 = datetime.strptime(det_unique[i - 1], "%Y-%m-%d")
            d1 = datetime.strptime(det_unique[i], "%Y-%m-%d")
            intervals.append((d1 - d0).days)
        except ValueError:
            pass
    if intervals:
        print(
            f"  间隔中位数={statistics.median(intervals)}天 min={min(intervals)} max={max(intervals)}"
        )
        print(f"  最近10个日期: {det_unique[-10:]}")

print("\n=== 2. RPT_MUTUAL_DEAL_HISTORY 沪深港通历史成交 ===")
pl = get("RPT_MUTUAL_DEAL_HISTORY", sc="TRADE_DATE", st="-1", ps=5)
res = pl.get("result") or {}
rows = res.get("data") or []
print(f"  降序首页: count={res.get('count')} rows={len(rows)}")
if rows:
    print(
        f"  最新 TRADE_DATE={rows[0].get('TRADE_DATE')} 字段={sorted(rows[0].keys())[:15]}"
    )
    pl2 = get("RPT_MUTUAL_DEAL_HISTORY", sc="TRADE_DATE", st="1", ps=5)
    res2 = pl2.get("result") or {}
    rows2 = res2.get("data") or []
    print(
        f"  升序首页: 最早 TRADE_DATE={rows2[0].get('TRADE_DATE') if rows2 else None}"
    )

deal_dates = scan_dates("RPT_MUTUAL_DEAL_HISTORY", "TRADE_DATE", ps=500, mx_pages=10)
deal_unique = sorted(set(deal_dates))
print(
    f"  去重 TRADE_DATE 数={len(deal_unique)} 范围={deal_unique[0] if deal_unique else None}~{deal_unique[-1] if deal_unique else None}"
)
if len(deal_unique) > 1:
    intervals = []
    for i in range(1, len(deal_unique)):
        try:
            d0 = datetime.strptime(deal_unique[i - 1], "%Y-%m-%d")
            d1 = datetime.strptime(deal_unique[i], "%Y-%m-%d")
            intervals.append((d1 - d0).days)
        except ValueError:
            pass
    if intervals:
        print(
            f"  间隔中位数={statistics.median(intervals)}天 min={min(intervals)} max={max(intervals)}"
        )
        print(f"  最近10个日期: {deal_unique[-10:]}")

print("\n=== 3. HOLDSTOCKNORTH_STA 与 HOLD_DET 日期交叉 ===")
# 如果 HOLD_DET 有日频，看 HOLDSTOCKNORTH_STA 的 2026-06-30 是否在 HOLD_DET 中
if det_unique:
    has_0630 = "2026-06-30" in det_unique
    print(f"  HOLD_DET 是否含 2026-06-30: {has_0630}")
    # 看 HOLD_DET 最新日期 vs HOLDSTOCKNORTH_STA 的 2026-06-30 差多久
    if det_unique:
        print(
            f"  HOLD_DET 最新日期={det_unique[-1]}  HOLDSTOCK_STA 最新=2026-06-30  差={(datetime.strptime(det_unique[-1], '%Y-%m-%d') - datetime.strptime('2026-06-30', '%Y-%m-%d')).days if det_unique[-1] else '?'}天"
        )

print("\n=== 4. 测试 HOLD_DET 指定历史日期 filter ===")
for td in ("2026-08-12", "2026-08-08", "2026-07-01", "2026-06-30", "2026-03-31"):
    pl = get("RPT_MUTUAL_HOLD_DET", filt=f"(HOLD_DATE='{td}')", sc="HOLD_DATE", ps=3)
    res = pl.get("result") or {}
    print(
        f"  HOLD_DATE={td}: count={res.get('count')} rows={len(res.get('data') or [])}"
    )
