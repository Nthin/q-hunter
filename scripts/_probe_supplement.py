# -*- coding: utf-8 -*-
"""补充验证：NH历史期 / PF版本与比例字段 / RA有效预约日语义"""

import requests, time
from collections import Counter

S = requests.Session()
S.trust_env = False
S.headers.update(
    {"User-Agent": "Mozilla/5.0", "Referer": "https://data.eastmoney.com/"}
)
DC = "https://datacenter-web.eastmoney.com/api/data/v1/get"


def get(rn, filt, sc, st="-1", ps=500):
    p = {
        "reportName": rn,
        "columns": "ALL",
        "quoteColumns": "",
        "filter": filt,
        "pageNumber": "1",
        "pageSize": str(ps),
        "sortTypes": st,
        "sortColumns": sc,
        "source": "WEB",
        "client": "WEB",
        "v": "1",
    }
    r = S.get(DC, params=p, timeout=20)
    return r.json()


print("=== NH 历史期验证 ===")
for td in ("2026-03-31", "2025-12-31", "2025-09-30", "2025-06-30", "2024-12-31"):
    pl = get(
        "RPT_MUTUAL_HOLDSTOCKNORTH_STA", f"(TRADE_DATE='{td}')", "TRADE_DATE", ps=3
    )
    res = pl.get("result") or {}
    print(
        f"  TRADE_DATE={td}: count={res.get('count')} rows={len(res.get('data') or [])}"
    )
pl = get("RPT_MUTUAL_HOLDSTOCKNORTH_STA", "", "TRADE_DATE", "1", ps=5)
res = pl.get("result") or {}
d = res.get("data") or []
print(
    f"  升序首页 TRADE_DATE={d[0].get('TRADE_DATE') if d else None} count={res.get('count')} (共{len(d)}行)"
)
if len(d) > 1:
    print(f"  升序第2个 TRADE_DATE={d[1].get('TRADE_DATE')}")

print("\n=== PF IS_LATEST / FORECAST_STATE / 比例字段 ===")
pl = get("RPT_PUBLIC_OP_NEWPREDICT", "", "NOTICE_DATE", "-1", ps=500)
rows = (pl.get("result") or {}).get("data") or []
print("  IS_LATEST 分布:", dict(Counter(r.get("IS_LATEST") for r in rows)))
print("  FORECAST_STATE 分布:", dict(Counter(r.get("FORECAST_STATE") for r in rows)))
has_ratio = sum(1 for r in rows if r.get("PREDICT_RATIO_LOWER") is not None)
has_addamp = sum(1 for r in rows if r.get("ADD_AMP_LOWER") is not None)
print(
    f"  PREDICT_RATIO_LOWER 非空={has_ratio}/{len(rows)}  ADD_AMP_LOWER 非空={has_addamp}/{len(rows)}"
)
print("  --- 抽样3行(看 AMT/RATIO/ADD_AMP/IS_LATEST 关系) ---")
for r in rows[:3]:
    print(
        f"    code={r.get('SECURITY_CODE')} type={r.get('PREDICT_TYPE')} fin={r.get('PREDICT_FINANCE')}"
    )
    print(
        f"      AMT=[{r.get('PREDICT_AMT_LOWER')},{r.get('PREDICT_AMT_UPPER')}] RATIO=[{r.get('PREDICT_RATIO_LOWER')},{r.get('PREDICT_RATIO_UPPER')}] ADD_AMP=[{r.get('ADD_AMP_LOWER')},{r.get('ADD_AMP_UPPER')}]"
    )
    print(
        f"      IS_LATEST={r.get('IS_LATEST')} STATE={r.get('FORECAST_STATE')} PREYEAR={r.get('PREYEAR_SAME_PERIOD')}"
    )

print("\n=== PF 早年 PREDICT_TYPE 枚举(验证全集无历史漂移) ===")
for y in (2016, 2018, 2020, 2022):
    pl = get(
        "RPT_PUBLIC_OP_NEWPREDICT",
        f"(NOTICE_DATE>='{y}-01-01')(NOTICE_DATE<='{y}-12-31')",
        "NOTICE_DATE",
        "-1",
        ps=500,
    )
    rows = (pl.get("result") or {}).get("data") or []
    print(
        f"  {y}年({len(rows)}行) PREDICT_TYPE:",
        dict(Counter(r.get("PREDICT_TYPE") for r in rows)),
    )
    time.sleep(0.2)

print("\n=== RA APPOINT_PUBLISH_DATE 语义验证 ===")
pl = get("RPT_PUBLIC_BS_APPOIN", "", "FIRST_APPOINT_DATE", "-1", ps=500)
rows = (pl.get("result") or {}).get("data") or []
diff_cnt = sum(
    1
    for r in rows
    if r.get("APPOINT_PUBLISH_DATE")
    and str(r.get("APPOINT_PUBLISH_DATE"))[:10] != str(r.get("FIRST_APPOINT_DATE"))[:10]
)
print(f"  APPOINT_PUBLISH_DATE != FIRST_APPOINT_DATE 行数={diff_cnt}/{len(rows)}")
print("  --- 有变更样本 ---")
changed = [r for r in rows if r.get("FIRST_CHANGE_DATE")][:5]
for r in changed:
    print(
        f"    {r.get('SECURITY_CODE')} FIRST={str(r.get('FIRST_APPOINT_DATE'))[:10]} APPOINT_PUB={str(r.get('APPOINT_PUBLISH_DATE'))[:10]} CHG1={str(r.get('FIRST_CHANGE_DATE'))[:10]} CHG_DAYS={r.get('APPOINT_CHANGE_DAYS')}"
    )
print("  --- 无变更样本 ---")
unchanged = [r for r in rows if not r.get("FIRST_CHANGE_DATE")][:3]
for r in unchanged:
    print(
        f"    {r.get('SECURITY_CODE')} FIRST={str(r.get('FIRST_APPOINT_DATE'))[:10]} APPOINT_PUB={str(r.get('APPOINT_PUBLISH_DATE'))[:10]}"
    )
