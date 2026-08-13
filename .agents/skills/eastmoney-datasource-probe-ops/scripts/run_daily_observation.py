#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""东财 datacenter 动态观测 · 每日执行（幂等可重复）

PF：业绩预告 first_seen_lag —— 每次采样记录最新 NOTICE_DATE 与首次可见时间。
RA：财报预约变更追踪 —— 每次取近期窗口全量快照，与上次 diff 识别变更事件。

进度存 state/observation_state.json；达到中止条件后自动追加结论到
docs/datasource/eastmoney-capability-cards.md。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
SKILL_ROOT = os.path.dirname(BASE)
STATE_FILE = os.path.join(SKILL_ROOT, "state", "observation_state.json")
CARD_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(SKILL_ROOT))),
    "docs",
    "datasource",
    "eastmoney-capability-cards.md",
)

PF_COLLECT = r"""
import requests, json, time
S = requests.Session(); S.trust_env = False
S.headers.update({"User-Agent":"Mozilla/5.0","Referer":"https://data.eastmoney.com/"})
DC = "https://datacenter-web.eastmoney.com/api/data/v1/get"
p = {"reportName":"RPT_PUBLIC_OP_NEWPREDICT","columns":"ALL","quoteColumns":"","filter":"",
     "pageNumber":"1","pageSize":"10","sortTypes":"-1","sortColumns":"NOTICE_DATE",
     "source":"WEB","client":"WEB","v":"1"}
r = S.get(DC, params=p, timeout=20)
pl = r.json(); res = pl.get("result") or {}
rows = res.get("data") or []
print(json.dumps({
  "count": res.get("count"),
  "latest_notice_dates": [str(x.get("NOTICE_DATE"))[:10] for x in rows],
}, ensure_ascii=False))
"""

RA_COLLECT = r"""
import requests, json, time
from datetime import date, timedelta
S = requests.Session(); S.trust_env = False
S.headers.update({"User-Agent":"Mozilla/5.0","Referer":"https://data.eastmoney.com/"})
DC = "https://datacenter-web.eastmoney.com/api/data/v1/get"
today = date.today()
lo = (today - timedelta(days=7)).isoformat()
hi = (today + timedelta(days=60)).isoformat()
filt = "(FIRST_APPOINT_DATE>='%s')(FIRST_APPOINT_DATE<='%s')" % (lo, hi)
rows = []
for pn in range(1, 30):
    p = {"reportName":"RPT_PUBLIC_BS_APPOIN","columns":"ALL","quoteColumns":"","filter":filt,
         "pageNumber":str(pn),"pageSize":"500","sortTypes":"-1","sortColumns":"FIRST_APPOINT_DATE",
         "source":"WEB","client":"WEB","v":"1"}
    r = S.get(DC, params=p, timeout=20)
    pl = r.json(); res = pl.get("result") or {}
    data = res.get("data") or []
    if not data: break
    rows.extend(data)
    if len(rows) >= (res.get("count") or 1e9): break
    time.sleep(0.1)
out = []
for x in rows:
    out.append({
        "code": x.get("SECURITY_CODE"),
        "report": str(x.get("REPORT_DATE"))[:10],
        "first": str(x.get("FIRST_APPOINT_DATE"))[:10],
        "effective": str(x.get("APPOINT_PUBLISH_DATE"))[:10] if x.get("APPOINT_PUBLISH_DATE") else "",
        "is_publish": x.get("IS_PUBLISH"),
        "actual": str(x.get("ACTUAL_PUBLISH_DATE"))[:10] if x.get("ACTUAL_PUBLISH_DATE") else "",
        "chg1": str(x.get("FIRST_CHANGE_DATE"))[:10] if x.get("FIRST_CHANGE_DATE") else "",
    })
print(json.dumps(out, ensure_ascii=False))
"""


def ssh_python(code: str, timeout: int = 180) -> tuple[str | None, str | None]:
    """把 python 代码传给 qh 容器执行，返回 (stdout, stderr)。"""
    cmd = "ssh qh 'docker exec -i q_hunter_app python3 -'"
    try:
        proc = subprocess.run(
            cmd, shell=True, input=code.encode(), capture_output=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        return None, "ssh timeout"
    if proc.returncode != 0:
        return None, proc.stderr.decode(errors="replace")[:800]
    return proc.stdout.decode(errors="replace"), None


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "pf": {"samples": [], "first_seen_events": [], "observed_days": []},
        "ra": {
            "samples": [],
            "change_events": [],
            "observed_days": [],
            "last_snapshot": None,
        },
        "consecutive_failures": 0,
    }


def save_state(st: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)


def run_pf(st: dict, watch_minutes: int = 0) -> None:
    print("\n=== PF 业绩预告 first_seen 采样 ===")
    now = datetime.now()
    if watch_minutes > 0:
        print(f"  密集轮询模式：持续 {watch_minutes} 分钟，每 60 秒采样一次")
        end = time.monotonic() + watch_minutes * 60
        round_no = 0
        while time.monotonic() < end:
            round_no += 1
            out, err = ssh_python(PF_COLLECT, timeout=60)
            if out:
                try:
                    data = json.loads(out.strip().splitlines()[-1])
                    st["pf"]["samples"].append(
                        {
                            "at": datetime.now().isoformat(timespec="seconds"),
                            "count": data.get("count"),
                            "latest_notice_dates": data.get("latest_notice_dates"),
                        }
                    )
                    print(
                        f"  [{round_no}] {datetime.now().strftime('%H:%M:%S')} count={data.get('count')} 最新NOTICE_DATE={data.get('latest_notice_dates')}"
                    )
                except (json.JSONDecodeError, IndexError) as exc:
                    print(f"  [{round_no}] 解析失败: {exc}")
            else:
                print(f"  [{round_no}] 采集失败: {err}")
            time.sleep(60)
    else:
        out, err = ssh_python(PF_COLLECT, timeout=60)
        if out:
            try:
                data = json.loads(out.strip().splitlines()[-1])
                st["pf"]["samples"].append(
                    {
                        "at": now.isoformat(timespec="seconds"),
                        "count": data.get("count"),
                        "latest_notice_dates": data.get("latest_notice_dates"),
                    }
                )
                print(
                    f"  采样点: {now.strftime('%Y-%m-%d %H:%M:%S')} count={data.get('count')} 最新NOTICE_DATE={data.get('latest_notice_dates')}"
                )
            except (json.JSONDecodeError, IndexError) as exc:
                print(f"  解析失败: {exc}")
        else:
            print(f"  采集失败: {err}")
            st["consecutive_failures"] += 1
            return

    # first_seen 事件：出现新 NOTICE_DATE 时记录
    known = {e["notice_date"] for e in st["pf"]["first_seen_events"]}
    for sample in st["pf"]["samples"]:
        for nd in sample.get("latest_notice_dates", []):
            if nd and nd not in known:
                st["pf"]["first_seen_events"].append(
                    {
                        "notice_date": nd,
                        "first_seen_at": sample["at"],
                        "first_seen_time": sample["at"][11:19],
                    }
                )
                known.add(nd)
                print(
                    f"  ★ first_seen 事件: NOTICE_DATE={nd} 首次可见于 {sample['at']}"
                )

    # 观测日累计
    today = date.today().isoformat()
    if today not in st["pf"]["observed_days"]:
        st["pf"]["observed_days"].append(today)

    pf_days = len(st["pf"]["observed_days"])
    pf_events = len(st["pf"]["first_seen_events"])
    print(f"  PF 进度: 观测日={pf_days} first_seen事件={pf_events}")
    suggest_dense_probe(st)


def suggest_dense_probe(st: dict) -> None:
    """中午采样发现最新 NOTICE_DATE 仍为昨日 → 建议补密集轮询定位。

    仅输出建议，绝不自动执行（需用户确认后手动运行 --pf-watch-minutes）。
    """
    now = datetime.now()
    if now.weekday() >= 5 or now.hour < 12:
        return
    samples = st["pf"]["samples"]
    if not samples:
        return
    last = samples[-1]
    today = date.today().isoformat()
    dates = last.get("latest_notice_dates", [])
    if dates and all(d < today for d in dates):
        print("\n  ⚠ 密集轮询建议（仅建议，需你确认后才真实执行，脚本不会自动运行）:")
        print(
            f"    检测到 {now.strftime('%H:%M')} 最新 NOTICE_DATE={dates[:3]} 仍为昨日（{max(dates)}），"
        )
        print("    疑似当日公告尚未上接口或盘中才发布，与常态'前一日晚间可见'不符。")
        print(
            "    建议补一次: python3 .agents/skills/eastmoney-datasource-probe-ops/scripts/run_daily_observation.py"
        )
        print("      --pf-watch-minutes 120")
        print("    以定位当日公告的精确可见时刻（确认后才执行）。")


def run_ra(st: dict) -> None:
    print("\n=== RA 财报预约变更 diff ===")
    now = datetime.now()
    out, err = ssh_python(RA_COLLECT, timeout=180)
    if not out:
        print(f"  采集失败: {err}")
        st["consecutive_failures"] += 1
        return
    try:
        snapshot = json.loads(out.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError) as exc:
        print(f"  解析失败: {exc}")
        st["consecutive_failures"] += 1
        return

    st["ra"]["samples"].append(
        {"at": now.isoformat(timespec="seconds"), "rows": len(snapshot)}
    )
    print(f"  快照行数={len(snapshot)}")

    def key(r):
        return (r["code"], r["report"])

    def sig(r):
        return json.dumps(
            {k: r[k] for k in ("first", "effective", "is_publish", "actual", "chg1")},
            sort_keys=True,
        )

    cur = {key(r): r for r in snapshot}
    prev = st["ra"].get("last_snapshot") or {}
    prev_map = {key(r): r for r in prev} if prev else {}

    new_events = []
    if prev_map:
        for k, r in cur.items():
            if k not in prev_map:
                new_events.append(
                    {
                        "type": "INSERT",
                        "key": list(k),
                        "fields": r,
                        "detected_at": now.isoformat(timespec="seconds"),
                    }
                )
            elif sig(prev_map[k]) != sig(r):
                changed = {
                    f: (prev_map[k].get(f), r.get(f))
                    for f in ("first", "effective", "is_publish", "actual", "chg1")
                    if prev_map[k].get(f) != r.get(f)
                }
                new_events.append(
                    {
                        "type": "UPDATE",
                        "key": list(k),
                        "changed_fields": changed,
                        "detected_at": now.isoformat(timespec="seconds"),
                    }
                )
        for k in set(prev_map) - set(cur):
            new_events.append(
                {
                    "type": "DELETE_OR_DISAPPEAR",
                    "key": list(k),
                    "prev_fields": prev_map[k],
                    "detected_at": now.isoformat(timespec="seconds"),
                }
            )

    # 合并重复事件（同一 key 的变更只记一次）
    if new_events:
        seen_keys = set()
        for ev in new_events:
            k = tuple(ev["key"])
            if k in seen_keys:
                continue
            seen_keys.add(k)
            st["ra"]["change_events"].append(ev)
            print(
                f"  ★ RA {ev['type']}: key={k} changed={ev.get('changed_fields', ev.get('fields', ev.get('prev_fields')))} @ {ev['detected_at']}"
            )
    else:
        print("  无变更事件")

    st["ra"]["last_snapshot"] = snapshot
    today = date.today().isoformat()
    if today not in st["ra"]["observed_days"]:
        st["ra"]["observed_days"].append(today)
    print(
        f"  RA 进度: 观测日={len(st['ra']['observed_days'])} 变更事件={len(st['ra']['change_events'])}"
    )


def check_abort(st: dict, only: str | None) -> dict:
    """返回中止判断：{pf: bool, ra: bool, reasons: [...]}"""
    pf_days = len(st["pf"]["observed_days"])
    pf_events = st["pf"]["first_seen_events"]
    ra_days = len(st["ra"]["observed_days"])
    ra_changes = st["ra"]["change_events"]
    reasons = []

    pf_done = only == "ra" or (pf_days >= 2 and len(pf_events) >= 2)
    ra_done = only == "pf" or (
        ra_days >= 5
        or (
            len(ra_changes) >= 1
            and ra_days >= 4
            and len(st["ra"]["observed_days"][-3:]) == 3
            and not any(
                e["detected_at"][:10] in st["ra"]["observed_days"][-3:]
                for e in ra_changes[-3:]
            )
        )
    )

    if pf_done and not only == "ra":
        reasons.append("PF 已满足中止条件（≥2 观测日且 ≥2 个 first_seen 事件）")
    if ra_done and not only == "pf":
        reasons.append(
            "RA 已满足中止条件（≥5 观测日，或 ≥1 变更事件且连续 3 日无新事件）"
        )
    if st["consecutive_failures"] >= 3:
        reasons.append("连续 3 次采集失败：暂停，需人工核查数据源")
    return {"pf": pf_done, "ra": ra_done, "reasons": reasons}


def write_conclusion(st: dict, abort: dict) -> None:
    """达到中止条件时把结论追加到能力卡。"""
    if not (abort["pf"] or abort["ra"]):
        return
    card_dir = os.path.dirname(CARD_FILE)
    if not os.path.isdir(card_dir):
        print(f"  [warn] 能力卡目录不存在: {card_dir}，跳过结论写入")
        return
    lines = [
        "\n---\n\n## 动态观测结论（由 eastmoney-datasource-probe-ops skill 追加）\n"
    ]
    lines.append(f"追加时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}\n")
    if abort["pf"]:
        evs = st["pf"]["first_seen_events"]
        lines.append("### PF first_seen_lag 观测结论\n")
        lines.append("| NOTICE_DATE | 首次可见时间 | lag |")
        lines.append("|---|---|---|")
        for e in evs:
            nd = e["notice_date"]
            lag_h = (
                datetime.fromisoformat(e["first_seen_at"])
                - datetime.strptime(nd + " 00:00:00", "%Y-%m-%d %H:%M:%S")
            ).total_seconds() / 3600
            lines.append(f"| {nd} | {e['first_seen_at']} | {lag_h:.1f}h |")
        lines.append("")
    if abort["ra"]:
        evs = st["ra"]["change_events"]
        lines.append("### RA 预约变更观测结论\n")
        if evs:
            lines.append("| 类型 | key | 变化 | 检测时间 |")
            lines.append("|---|---|---|---|")
            for e in evs:
                ch = (
                    e.get("changed_fields")
                    or e.get("fields")
                    or e.get("prev_fields")
                    or {}
                )
                lines.append(
                    f"| {e['type']} | {e['key']} | {json.dumps(ch, ensure_ascii=False)[:120]} | {e['detected_at']} |"
                )
        else:
            lines.append("观测期内无预约变更事件。\n")
        lines.append("")
    lines.append(
        f"> 结论：PF 观测日={len(st['pf']['observed_days'])}，RA 观测日={len(st['ra']['observed_days'])}；观测已满足中止条件，能力卡可据此更新四态标注。\n"
    )
    with open(CARD_FILE, "a", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print(f"\n  已追加结论到 {CARD_FILE}")
    suggest_doc_sync(st, abort)


def suggest_doc_sync(st: dict, abort: dict) -> None:
    """观测完成后生成待同步文档清单（仅建议，需人工确认后更新，不自动改文档）。"""
    if not (abort["pf"] or abort["ra"]):
        return
    print("\n=== 文档同步 hook（观测完成，以下文档需人工确认后同步更新） ===")
    if abort["pf"]:
        evs = st["pf"]["first_seen_events"]
        lags = []
        for e in evs:
            try:
                lag_h = (
                    datetime.fromisoformat(e["first_seen_at"])
                    - datetime.strptime(
                        e["notice_date"] + " 00:00:00", "%Y-%m-%d %H:%M:%S"
                    )
                ).total_seconds() / 3600
                lags.append(round(lag_h, 1))
            except (ValueError, KeyError):
                pass
        if lags:
            print(
                f"  1. docs/datasource/data-source-registry.md §15 业绩预告 备注⑤：更新为 "
                f"'first_seen_lag 实测 {len(lags)} 个 NOTICE_DATE，lag 范围 {min(lags)}h~{max(lags)}h'"
            )
        else:
            print(
                "  1. docs/datasource/data-source-registry.md §15 业绩预告 备注⑤：观测期无有效 first_seen 事件，保持现状"
            )
    if abort["ra"]:
        n_chg = len(st["ra"]["change_events"])
        print(
            f"  2. docs/datasource/data-source-registry.md §16 财报预约 备注⑥：按观测更新变更率/变更事件数"
            f"（观测期内新增 {n_chg} 个变更事件）"
        )
        if n_chg:
            print(
                "     docs/datasource/eastmoney-capability-cards.md 能力卡 2 的变更率/变更语义同步核对"
            )
    print(
        "  3. 若观测结论改变能力卡的 UNKNOWN→具体值，同步核对 docs/datasource/eastmoney-capability-cards.md 四态标注"
    )
    print(
        "  （以上仅为建议清单，脚本不会自动修改这些文档，确认后再手工/请 agent 更新）"
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="东财 datacenter 动态观测")
    ap.add_argument(
        "--pf-watch-minutes", type=int, default=0, help="PF 密集轮询分钟数（可选）"
    )
    ap.add_argument("--only", choices=("pf", "ra"), default=None, help="只跑一个观测")
    args = ap.parse_args()

    st = load_state()
    print(f"观测开始 @ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    if args.only != "ra":
        run_pf(st, args.pf_watch_minutes)
    if args.only != "pf":
        run_ra(st)

    if st["consecutive_failures"] > 0:
        print(f"\n  连续采集失败次数: {st['consecutive_failures']}")

    abort = check_abort(st, args.only)
    save_state(st)
    print(f"\n=== 中止判断 ===")
    for r in abort["reasons"]:
        print(f"  - {r}")
    if not abort["reasons"]:
        print("  - 未达中止条件，继续观测")
    print(f"\n=== 下次执行时间建议 ===")
    suggest_next_run(st, abort)
    write_conclusion(st, abort)
    print(f"\n观测完成 @ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    return 0


def suggest_next_run(st: dict, abort: dict) -> None:
    """基于当前时段与观测进度给出下一次执行时间建议。"""
    if abort["pf"] and abort["ra"]:
        print("  - 观测已完成（PF/RA 均达中止条件），无需继续执行；结论已写入能力卡")
        return
    now = datetime.now()
    today = date.today()
    if today.weekday() >= 5:
        next_td = today + timedelta(days=(7 - today.weekday()))
        print(
            f"  - 今日为周末；建议下一交易日 {next_td.strftime('%Y-%m-%d %a')} 09:30-10:00（开盘）执行"
        )
        return
    pending = []
    if not abort["pf"]:
        pending.append("PF")
    if not abort["ra"]:
        pending.append("RA")
    h = now.hour
    if h < 11:
        when = "今日 12:30-13:00（午盘）"
    elif h < 14:
        when = "今日 15:00-15:30（收盘后）"
    else:
        when = "明日 09:30-10:00（开盘）"
    print(f"  - 待观测: {'/'.join(pending)}；建议下次执行时间: {when}")


if __name__ == "__main__":
    sys.exit(main())
