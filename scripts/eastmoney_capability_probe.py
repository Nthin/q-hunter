#!/usr/bin/env python3
"""东方财富非官方接口能力边界探测（qh 环境专用）。

背景：`docs/datasource/data-source-blocklist.md` §1.1 于 2026-04-29 以
`RemoteDisconnected` 为由下线东财资金流。2026-08-12 复测发现失败**只发生在
push2his / push2 两组域名**，`push2test` / `push2delay` 在 qh 出口 IP 上
100% 可用。本脚本用于在改造前把该数据源的**能力边界**测清楚：
限速拐点、并发上限、增量拉取形态、覆盖率、时效，以及能否补齐
northbound / billboard / announcement 三个当前缺数维度。

严格边界：
- 只读探测，**不写任何生产表**、不 import `app.*`、不触发生产链路；
- 仅依赖 `requests` + 标准库，可直接 `docker exec -i q_hunter_app python -` 管道执行；
- 压测 suite 内置熔断：RST 比例超阈值立即停止并进入恢复观测，避免把 qh 出口 IP 打黑。

用法（容器内）：
    python -m scripts.eastmoney_capability_probe --suite hosts
    python -m scripts.eastmoney_capability_probe --suite tick --symbols 600519,000001
    python -m scripts.eastmoney_capability_probe --suite rate --max-qps 30
    python -m scripts.eastmoney_capability_probe --suite flow --limit 300
    python -m scripts.eastmoney_capability_probe --suite extra
    python -m scripts.eastmoney_capability_probe --suite all --output /tmp/em_probe.json
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

import requests

_CST = ZoneInfo("Asia/Shanghai")

UT = "fa5fd1943c7b386f172d6893dbfba10b"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
BASE_HEADERS = {
    "User-Agent": UA,
    "Accept": "*/*",
    "Referer": "https://quote.eastmoney.com/",
    "Connection": "keep-alive",
}

# 2026-08-12 qh 实测：前 5 个 host 100% RemoteDisconnected，后 2 个 100% 可用。
BLOCKED_HOSTS = (
    "push2his.eastmoney.com",
    "82.push2his.eastmoney.com",
    "90.push2his.eastmoney.com",
    "push2.eastmoney.com",
    "82.push2.eastmoney.com",
)
USABLE_HOSTS = ("push2test.eastmoney.com", "push2delay.eastmoney.com")
HIS = "https://push2test.eastmoney.com"  # 历史类（kline / fflow daykline / details）
RT = "https://push2delay.eastmoney.com"  # 实时类（trends2 / fflow kline klt=1）
DC = "https://datacenter-web.eastmoney.com"
ANN = "https://np-anotice-stock.eastmoney.com"

FFLOW_DAY_PATH = "/api/qt/stock/fflow/daykline/get"
FFLOW_MIN_PATH = "/api/qt/stock/fflow/kline/get"
DETAILS_PATH = "/api/qt/stock/details/get"
KLINE_PATH = "/api/qt/stock/kline/get"
CLIST_PATH = "/api/qt/clist/get"
QUOTE_PATH = "/api/qt/stock/get"
TRENDS_PATH = "/api/qt/stock/trends2/get"

FFLOW_FIELDS = {
    "fields1": "f1,f2,f3,f7",
    "fields2": "f51,f52,f53,f54,f55,f56,f57",
    "ut": UT,
}
DETAILS_FIELDS = {"fields1": "f1,f2,f3,f4", "fields2": "f51,f52,f53,f54,f55", "ut": UT}
A_SHARE_FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"


def _secid(symbol: str) -> str:
    s = str(symbol).strip().zfill(6)
    if s.startswith(("8", "920", "430")):
        return "0." + s
    if s.startswith(("5", "6", "7", "9")):
        return "1." + s
    return "0." + s


def new_session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False
    s.proxies = {"http": None, "https": None}
    s.headers.update(BASE_HEADERS)
    return s


_SESSION = new_session()


def _err_tag(exc: BaseException) -> str:
    text = str(exc)
    if "RemoteDisconnected" in text or "Connection aborted" in text:
        return "RST"
    if "timed out" in text.lower() or "Timeout" in type(exc).__name__:
        return "TMO"
    return type(exc).__name__[:16]


def fetch(
    url: str,
    params: dict[str, Any],
    *,
    session: requests.Session | None = None,
    timeout: float = 8.0,
) -> tuple[str, Any, float, int]:
    """返回 (status_tag, payload, elapsed_seconds, bytes)。status_tag: ok/empty/H4xx/RST/TMO/..."""
    ses = session or _SESSION
    t0 = time.monotonic()
    try:
        resp = ses.get(url, params=params, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 — 探测脚本需完整分类失败
        return _err_tag(exc), None, time.monotonic() - t0, 0
    dt = time.monotonic() - t0
    size = len(resp.content or b"")
    if resp.status_code != 200:
        return f"H{resp.status_code}", None, dt, size
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001
        return "badjson", None, dt, size
    return "ok", payload, dt, size


def _data_of(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    return data if isinstance(data, dict) else None


def _pctile(values: list[float], q: float) -> float:
    if not values:
        return -1.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return ordered[idx]


def _now() -> str:
    return datetime.now(_CST).strftime("%H:%M:%S")


def _p(line: str = "") -> None:
    print(line, flush=True)


# ---------------------------------------------------------------------------
# suite: hosts —— host × 接口 可用性矩阵（含被 block 的 host 取证）
# ---------------------------------------------------------------------------


def suite_hosts(args: argparse.Namespace) -> dict[str, Any]:
    _p(f"\n=== SUITE hosts @ {_now()} ===")
    sym = args.symbols[0]
    sid = _secid(sym)
    endpoints: dict[str, tuple[str, dict[str, Any], str]] = {
        "fflow_day": (FFLOW_DAY_PATH, {"lmt": "15", "klt": "101", "secid": sid, **FFLOW_FIELDS}, "klines"),
        "fflow_min": (FFLOW_MIN_PATH, {"lmt": "300", "klt": "1", "secid": sid, **FFLOW_FIELDS}, "klines"),
        "details": (DETAILS_PATH, {"secid": sid, "pos": "-200", **DETAILS_FIELDS}, "details"),
        "kline_1d": (
            KLINE_PATH,
            {
                "secid": sid,
                "ut": UT,
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
                "klt": "101",
                "fqt": "1",
                "lmt": "15",
                "end": "20500101",
            },
            "klines",
        ),
        "trends2": (
            TRENDS_PATH,
            {
                "secid": sid,
                "fields1": "f1,f2,f3,f4,f5,f6,f7,f8",
                "fields2": "f51,f52,f53,f54,f55,f56,f57,f58",
                "iscca": "0",
                "isccr": "0",
                "ndays": "1",
                "klt": "1",
                "fqt": "1",
                "ut": UT,
            },
            "trends",
        ),
        "clist": (
            CLIST_PATH,
            {"po": "1", "np": "1", "fltt": "2", "fields": "f2,f3,f6,f12,f14", "fs": A_SHARE_FS, "pz": "50", "pn": "1"},
            "diff",
        ),
        "quote": (QUOTE_PATH, {"secid": sid, "fields": "f43,f44,f45,f46,f47,f48,f86", "fltt": "2", "invt": "2", "ut": UT}, "f43"),
    }
    hosts = list(USABLE_HOSTS) + ([] if args.skip_blocked else list(BLOCKED_HOSTS))
    rounds = max(1, int(args.rounds))
    matrix: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for name, (path, params, key) in endpoints.items():
        for host in hosts:
            counter: Counter[str] = Counter()
            best = 0
            lat: list[float] = []
            for _ in range(rounds):
                tag, payload, dt, _size = fetch(f"https://{host}{path}", params)
                if tag == "ok":
                    data = _data_of(payload)
                    if data is None:
                        tag = "nodata"
                    elif key == "f43":
                        tag = "ok" if data.get("f43") not in (None, "-") else "empty"
                    else:
                        rows = data.get(key) or []
                        best = max(best, len(rows))
                        tag = "ok" if rows else "empty"
                    if tag == "ok":
                        lat.append(dt)
                counter[tag] += 1
                time.sleep(args.interval)
            matrix[name][host] = {
                "ok": counter.get("ok", 0),
                "total": rounds,
                "max_rows": best,
                "p50_s": round(_pctile(lat, 0.5), 3),
                "errors": {k: v for k, v in counter.items() if k != "ok"},
            }
    width = 20
    _p("endpoint  " + "".join(h.replace(".eastmoney.com", "").rjust(width) for h in hosts))
    for name in endpoints:
        cells = []
        for host in hosts:
            m = matrix[name][host]
            cell = f"{m['ok']}/{m['total']}"
            cell += f"@{m['max_rows']}" if m["ok"] else f"({','.join(m['errors'])})"
            cells.append(cell.rjust(width))
        _p(name.ljust(10) + "".join(cells))
    return {"matrix": matrix, "rounds": rounds}


# ---------------------------------------------------------------------------
# suite: tick —— details/get 形态、增量语义、数据质量
# ---------------------------------------------------------------------------


def _parse_details(rows: list[str]) -> list[dict[str, Any]]:
    """`时间,价格,成交量(手),累计?,买卖标志` → dict 列表。"""
    out: list[dict[str, Any]] = []
    for line in rows:
        parts = str(line).split(",")
        if len(parts) < 5:
            continue
        try:
            out.append(
                {
                    "time": parts[0],
                    "price": float(parts[1]),
                    "volume": float(parts[2]),
                    "f54": parts[3],
                    "bs": parts[4],
                }
            )
        except ValueError:
            continue
    return out


def _details(sid: str, pos: int, *, session: requests.Session | None = None, timeout: float = 8.0):
    tag, payload, dt, size = fetch(
        HIS + DETAILS_PATH, {"secid": sid, "pos": str(pos), **DETAILS_FIELDS}, session=session, timeout=timeout
    )
    data = _data_of(payload) or {}
    return tag, (data.get("details") or []), dt, size, data


def suite_tick(args: argparse.Namespace) -> dict[str, Any]:
    _p(f"\n=== SUITE tick @ {_now()} ===")
    out: dict[str, Any] = {"pos_semantics": {}, "quality": {}}

    sym = args.symbols[0]
    sid = _secid(sym)
    _p(f"\n[T1] pos 语义与载荷体积（{sym}）")
    _p(f"{'pos':>8}{'rows':>7}{'bytes':>9}{'sec':>7}  first→last")
    for pos in (-50, -100, -200, -500, -1000, -3000, -6000, -12000):
        tag, rows, dt, size, _ = _details(sid, pos)
        det = _parse_details(rows)
        rng = f"{det[0]['time']}→{det[-1]['time']}" if det else tag
        out["pos_semantics"][str(pos)] = {"rows": len(rows), "bytes": size, "sec": round(dt, 3)}
        _p(f"{pos:>8}{len(rows):>7}{size:>9}{dt:>7.3f}  {rng}")
        time.sleep(args.interval)

    _p("\n[T2] 增量重叠校验：连续两次 pos=-200，重叠段是否逐字段一致（决定盘中增量拉取可行性）")
    tag_a, rows_a, _, _, _ = _details(sid, -200)
    time.sleep(1.0)
    tag_b, rows_b, _, _, _ = _details(sid, -200)
    overlap = len(set(rows_a) & set(rows_b))
    out["incremental"] = {"a": len(rows_a), "b": len(rows_b), "overlap": overlap}
    _p(f"  a={len(rows_a)} b={len(rows_b)} 完全相同行={overlap} → 可用 (time,price,volume,bs) 去重做增量")

    _p("\n[T3] 数据质量：Σvol 对账日 K + 买卖标志分布 + ABR")
    _p(f"{'symbol':>8}{'ticks':>7}{'Σvol':>12}{'Σvol(bs≠4)':>12}{'dayK_vol':>12}{'diff':>9}{'ABR':>8}{'ABR_ex4':>9}")
    for sym in args.symbols:
        sid = _secid(sym)
        tag, rows, _, _, _ = _details(sid, -20000)
        det = _parse_details(rows)
        tag_k, payload_k, _, _ = fetch(
            HIS + KLINE_PATH,
            {
                "secid": sid,
                "ut": UT,
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
                "klt": "101",
                "fqt": "0",
                "lmt": "2",
                "end": "20500101",
            },
        )
        klines = (_data_of(payload_k) or {}).get("klines") or []
        day_vol = float(klines[-1].split(",")[5]) if klines else 0.0
        total = sum(d["volume"] for d in det)
        ex4 = sum(d["volume"] for d in det if d["bs"] != "4")
        buy = sum(d["volume"] for d in det if d["bs"] == "1")
        sell = sum(d["volume"] for d in det if d["bs"] == "2")
        abr = buy / total if total else 0.0
        abr_ex4 = buy / (buy + sell) if (buy + sell) else 0.0
        diff = (ex4 - day_vol) / day_vol if day_vol else 0.0
        out["quality"][sym] = {
            "ticks": len(det),
            "sum_vol": total,
            "sum_vol_ex_auction": ex4,
            "day_k_volume": day_vol,
            "rel_diff_ex_auction": round(diff, 6),
            "abr_all": round(abr, 4),
            "abr_ex_auction": round(abr_ex4, 4),
            "last_tick_time": det[-1]["time"] if det else None,
        }
        _p(
            f"{sym:>8}{len(det):>7}{total:>12.0f}{ex4:>12.0f}{day_vol:>12.0f}"
            f"{diff:>9.4%}{abr:>8.4f}{abr_ex4:>9.4f}"
        )
        time.sleep(args.interval)

    _p("\n[T4] 最后一笔时间（收盘后应为 15:00:0x；盘中即为数据源实时性直接证据）")
    for sym, q in out["quality"].items():
        _p(f"  {sym}: last_tick={q['last_tick_time']} ticks={q['ticks']}")
    return out


# ---------------------------------------------------------------------------
# suite: rate —— 限速拐点 / 并发上限 / 持续压测 / 封禁恢复
# ---------------------------------------------------------------------------


def _paced_run(
    call: Callable[[str, requests.Session], str],
    symbols: list[str],
    *,
    workers: int,
    target_qps: float,
    duration: float,
) -> dict[str, Any]:
    sessions = [new_session() for _ in range(max(1, workers))]
    counter: Counter[str] = Counter()
    lat: list[float] = []
    lock_free_start = time.monotonic()
    interval = (1.0 / target_qps) if target_qps > 0 else 0.0
    plan: list[tuple[int, str]] = []
    idx = 0
    while (idx * interval) < duration:
        plan.append((idx, symbols[idx % len(symbols)]))
        idx += 1
    deadline = lock_free_start + duration + 5.0

    def job(item: tuple[int, str]) -> str:
        i, sym = item
        due = lock_free_start + i * interval
        delay = due - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        if time.monotonic() > deadline:
            return "skipped"
        t0 = time.monotonic()
        tag = call(sym, sessions[i % len(sessions)])
        lat.append(time.monotonic() - t0)
        return tag

    if workers <= 1:
        for item in plan:
            counter[job(item)] += 1
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for tag in ex.map(job, plan):
                counter[tag] += 1
    elapsed = time.monotonic() - lock_free_start
    done = sum(v for k, v in counter.items() if k != "skipped")
    return {
        "planned": len(plan),
        "done": done,
        "elapsed_s": round(elapsed, 2),
        "actual_qps": round(done / elapsed, 2) if elapsed else 0.0,
        "ok_rate": round(counter.get("ok", 0) / done, 4) if done else 0.0,
        "counts": dict(counter),
        "p50_s": round(_pctile(lat, 0.5), 3),
        "p95_s": round(_pctile(lat, 0.95), 3),
        "max_s": round(max(lat), 3) if lat else -1,
    }


def _make_call(kind: str) -> Callable[[str, requests.Session], str]:
    def call(symbol: str, session: requests.Session) -> str:
        sid = _secid(symbol)
        if kind == "details":
            tag, payload, _dt, _size = fetch(
                HIS + DETAILS_PATH, {"secid": sid, "pos": "-200", **DETAILS_FIELDS}, session=session, timeout=6.0
            )
            key = "details"
        else:
            tag, payload, _dt, _size = fetch(
                HIS + FFLOW_DAY_PATH, {"lmt": "5", "klt": "101", "secid": sid, **FFLOW_FIELDS}, session=session, timeout=6.0
            )
            key = "klines"
        if tag != "ok":
            return tag
        data = _data_of(payload)
        if data is None:
            return "nodata"
        return "ok" if (data.get(key) or []) else "empty"

    return call


def _recovery_check(kind: str, symbol: str, *, tries: int = 10) -> dict[str, int]:
    call = _make_call(kind)
    ses = new_session()
    counter: Counter[str] = Counter()
    for _ in range(tries):
        counter[call(symbol, ses)] += 1
        time.sleep(0.3)
    return dict(counter)


def suite_rate(args: argparse.Namespace) -> dict[str, Any]:
    _p(f"\n=== SUITE rate @ {_now()} ===")
    symbols = load_universe(args)[: max(64, args.limit)]
    random.seed(20260812)
    random.shuffle(symbols)
    out: dict[str, Any] = {"ladder": {}, "sustained": {}, "recovery": {}}

    for kind in args.rate_kinds:
        call = _make_call(kind)
        _p(f"\n[R1:{kind}] qps 阶梯（每档 {args.step_seconds}s，workers 随 qps 自适应）")
        _p(f"{'target_qps':>11}{'workers':>9}{'done':>6}{'qps':>7}{'ok%':>8}{'p50':>7}{'p95':>7}  counts")
        ladder = []
        aborted = False
        for qps in args.qps_ladder:
            if qps > args.max_qps:
                break
            workers = max(1, min(24, int(round(qps / 2)) or 1))
            res = _paced_run(call, symbols, workers=workers, target_qps=qps, duration=args.step_seconds)
            res["target_qps"] = qps
            res["workers"] = workers
            ladder.append(res)
            _p(
                f"{qps:>11}{workers:>9}{res['done']:>6}{res['actual_qps']:>7}"
                f"{res['ok_rate']:>8.1%}{res['p50_s']:>7.2f}{res['p95_s']:>7.2f}  {res['counts']}"
            )
            bad = sum(v for k, v in res["counts"].items() if k in ("RST", "TMO") or k.startswith("H"))
            if res["done"] and bad / res["done"] > args.abort_bad_rate:
                _p(f"  !! 失败率 {bad / res['done']:.1%} > {args.abort_bad_rate:.0%}，停止加压并进入恢复观测")
                aborted = True
                break
            time.sleep(args.cooldown_seconds)
        out["ladder"][kind] = {"steps": ladder, "aborted": aborted}

        _p(f"\n[R2:{kind}] 恢复观测（阶梯结束后立刻 10 次串行）")
        rec = _recovery_check(kind, symbols[0])
        out["recovery"][f"{kind}_immediate"] = rec
        _p(f"  immediate: {rec}")
        if aborted:
            time.sleep(60)
            rec2 = _recovery_check(kind, symbols[0])
            out["recovery"][f"{kind}_after_60s"] = rec2
            _p(f"  after_60s: {rec2}")

    if args.sustain_seconds > 0:
        kind = args.rate_kinds[0]
        _p(f"\n[R3:{kind}] 稳态长跑 {args.sustain_seconds}s @ {args.sustain_qps} qps（模拟盘中常驻负载）")
        res = _paced_run(
            _make_call(kind),
            symbols,
            workers=max(1, min(16, int(round(args.sustain_qps / 2)) or 1)),
            target_qps=args.sustain_qps,
            duration=args.sustain_seconds,
        )
        out["sustained"] = {kind: res}
        _p(f"  {res}")
        rec = _recovery_check(kind, symbols[0])
        out["recovery"][f"{kind}_after_sustain"] = rec
        _p(f"  长跑后恢复: {rec}")
    return out


# ---------------------------------------------------------------------------
# suite: flow —— 资金流全市场覆盖 / 时效 / 历史深度
# ---------------------------------------------------------------------------


_UNIVERSE_CACHE: list[str] = []


def load_universe(args: argparse.Namespace) -> list[str]:
    global _UNIVERSE_CACHE
    if _UNIVERSE_CACHE:
        return list(_UNIVERSE_CACHE)
    if args.universe_file:
        with open(args.universe_file, encoding="utf-8") as fh:
            _UNIVERSE_CACHE = [ln.strip() for ln in fh if ln.strip()]
        return list(_UNIVERSE_CACHE)
    t0 = time.monotonic()
    rows: list[dict[str, Any]] = []

    def page(pn: int, ses: requests.Session) -> tuple[list[dict[str, Any]], int]:
        tag, payload, _dt, _size = fetch(
            HIS + CLIST_PATH,
            {"po": "1", "np": "1", "fltt": "2", "fields": "f2,f3,f6,f12,f14", "fs": A_SHARE_FS, "pz": "100", "pn": str(pn)},
            session=ses,
        )
        data = _data_of(payload) or {}
        return (data.get("diff") or []), int(data.get("total") or 0)

    first, total = page(1, _SESSION)
    rows += first
    pages = (total + 99) // 100
    sessions = [new_session() for _ in range(6)]
    with ThreadPoolExecutor(max_workers=6) as ex:
        for got, _t in ex.map(lambda pn: page(pn, sessions[pn % 6]), range(2, pages + 1)):
            rows += got
    syms = sorted({str(r.get("f12")).zfill(6) for r in rows if r.get("f12")})
    _p(f"  [universe] clist total={total} pages={pages} 抓到={len(syms)} 用时={time.monotonic() - t0:.1f}s")
    _UNIVERSE_CACHE = syms
    return list(syms)


def suite_flow(args: argparse.Namespace) -> dict[str, Any]:
    _p(f"\n=== SUITE flow @ {_now()} ===")
    out: dict[str, Any] = {}

    _p("\n[F1] 历史深度上限（lmt 递增）")
    sid = _secid(args.symbols[0])
    depth = {}
    for lmt in (30, 120, 250, 600, 2000):
        tag, payload, _dt, _size = fetch(HIS + FFLOW_DAY_PATH, {"lmt": str(lmt), "klt": "101", "secid": sid, **FFLOW_FIELDS})
        kl = (_data_of(payload) or {}).get("klines") or []
        depth[lmt] = {"rows": len(kl), "first": kl[0][:10] if kl else None, "last": kl[-1][:10] if kl else None}
        _p(f"  lmt={lmt:<5} rows={len(kl):<4} {depth[lmt]['first']} → {depth[lmt]['last']}")
        time.sleep(args.interval)
    out["depth"] = depth

    _p("\n[F2] 分钟级资金流 fflow/kline klt=1（push2delay）")
    tag, payload, _dt, _size = fetch(RT + FFLOW_MIN_PATH, {"lmt": "300", "klt": "1", "secid": sid, **FFLOW_FIELDS})
    kl = (_data_of(payload) or {}).get("klines") or []
    out["fflow_min"] = {"rows": len(kl), "first": kl[0] if kl else None, "last": kl[-1] if kl else None}
    _p(f"  rows={len(kl)} first={kl[0] if kl else '-'}")
    _p(f"           last={kl[-1] if kl else '-'}")

    universe = load_universe(args)
    sample = universe[: args.limit] if args.limit > 0 else universe
    _p(f"\n[F3] 覆盖率与吞吐：{len(sample)} 只 @ {args.sustain_qps} qps")
    counter: Counter[str] = Counter()
    last_dates: Counter[str] = Counter()
    sessions = [new_session() for _ in range(max(1, args.flow_workers))]
    t0 = time.monotonic()
    interval = 1.0 / args.sustain_qps if args.sustain_qps > 0 else 0.0

    def one(item: tuple[int, str]) -> tuple[str, str | None]:
        i, sym = item
        due = t0 + i * interval
        delay = due - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        tag, payload, _dt, _size = fetch(
            HIS + FFLOW_DAY_PATH,
            {"lmt": "3", "klt": "101", "secid": _secid(sym), **FFLOW_FIELDS},
            session=sessions[i % len(sessions)],
        )
        if tag != "ok":
            return tag, None
        data = _data_of(payload)
        if data is None:
            return "data_none", None
        kl = data.get("klines") or []
        if not kl:
            return "empty", None
        return "ok", kl[-1].split(",")[0]

    with ThreadPoolExecutor(max_workers=max(1, args.flow_workers)) as ex:
        for tag, day in ex.map(one, list(enumerate(sample))):
            counter[tag] += 1
            if day:
                last_dates[day] += 1
    elapsed = time.monotonic() - t0
    out["coverage"] = {
        "n": len(sample),
        "elapsed_s": round(elapsed, 1),
        "qps": round(len(sample) / elapsed, 2) if elapsed else 0,
        "counts": dict(counter),
        "coverage_rate": round(counter.get("ok", 0) / len(sample), 4) if sample else 0,
        "last_dates_top": dict(last_dates.most_common(6)),
        "projected_full_market_minutes": round((len(universe) / (len(sample) / elapsed)) / 60, 1) if elapsed and sample else -1,
    }
    _p(f"  用时={elapsed:.1f}s qps={out['coverage']['qps']} 覆盖率={out['coverage']['coverage_rate']:.2%} {dict(counter)}")
    _p(f"  最新日期分布 top: {out['coverage']['last_dates_top']}")
    _p(f"  推算全市场({len(universe)}只)耗时 ≈ {out['coverage']['projected_full_market_minutes']} 分钟")

    if counter.get("empty") or counter.get("data_none"):
        _p("\n[F4] empty/data_none 复测（串行重试判定是否为限速假阴性）")
        retry_pool = []
        for i, sym in enumerate(sample):
            if len(retry_pool) >= 12:
                break
            tag, payload, _dt, _size = fetch(
                HIS + FFLOW_DAY_PATH, {"lmt": "3", "klt": "101", "secid": _secid(sym), **FFLOW_FIELDS}
            )
            data = _data_of(payload)
            if tag == "ok" and (data is None or not (data.get("klines") or [])):
                retry_pool.append(sym)
            time.sleep(0.05)
        results = {}
        for sym in retry_pool:
            tags = []
            for _ in range(3):
                tag, payload, _dt, _size = fetch(
                    HIS + FFLOW_DAY_PATH, {"lmt": "3", "klt": "101", "secid": _secid(sym), **FFLOW_FIELDS}
                )
                data = _data_of(payload)
                tags.append("data_none" if data is None else ("ok" if data.get("klines") else "empty"))
                time.sleep(0.2)
            results[sym] = tags
            _p(f"  {sym}: {tags}")
        out["empty_retry"] = results
    return out


# ---------------------------------------------------------------------------
# suite: extra —— 补缺口候选：北向 / 龙虎榜 / 公告 / 板块资金流 / 涨停池
# ---------------------------------------------------------------------------


def _dc_report(report: str, *, extra: dict[str, Any] | None = None, page_size: int = 5) -> tuple[str, Any]:
    params = {
        "reportName": report,
        "columns": "ALL",
        "pageNumber": "1",
        "pageSize": str(page_size),
        "source": "WEB",
        "client": "WEB",
    }
    params.update(extra or {})
    tag, payload, _dt, _size = fetch(DC + "/api/data/v1/get", params, timeout=12.0)
    return tag, payload


def suite_extra(args: argparse.Namespace) -> dict[str, Any]:
    _p(f"\n=== SUITE extra @ {_now()} ===")
    out: dict[str, Any] = {}

    _p("\n[E1] 北向资金候选接口")
    nb: dict[str, Any] = {}
    for host in USABLE_HOSTS:
        for path, label in (
            ("/api/qt/kamt/get", "kamt 实时净流入"),
            ("/api/qt/kamt.rtmin/get", "kamt 分时"),
        ):
            tag, payload, _dt, _size = fetch(
                f"https://{host}{path}", {"fields1": "f1,f2,f3,f4", "fields2": "f51,f52,f53,f54,f55,f56", "ut": UT}
            )
            data = _data_of(payload)
            nb[f"{host}{path}"] = {"tag": tag, "keys": sorted(data.keys())[:12] if data else None,
                                   "sample": json.dumps(data, ensure_ascii=False)[:220] if data else None}
            _p(f"  {label:<14} {host:<28} {tag} {str(nb[f'{host}{path}']['sample'])[:150]}")
            time.sleep(args.interval)
    for report, label, extra in (
        ("RPT_MUTUAL_DEAL_HISTORY", "沪深港通历史成交", {"sortColumns": "TRADE_DATE", "sortTypes": "-1"}),
        ("RPT_MUTUAL_STOCK_NORTHSTA", "北向持股统计(旧)", {"sortColumns": "TRADE_DATE", "sortTypes": "-1"}),
        ("RPT_MUTUAL_STOCK_HOLDRANKS", "北向持股排行", {"sortColumns": "HOLD_DATE", "sortTypes": "-1"}),
        ("RPT_MUTUAL_HOLD_DET", "沪深港通持股明细", {"sortColumns": "HOLD_DATE", "sortTypes": "-1"}),
        ("RPT_MUTUAL_HOLDSTOCKNORTH_STA", "北向个股持股", {"sortColumns": "HOLD_DATE", "sortTypes": "-1"}),
        ("RPT_MUTUAL_QUOTA_DAILY", "沪深港通额度", {"sortColumns": "TRADE_DATE", "sortTypes": "-1"}),
    ):
        tag, payload = _dc_report(report, extra=extra)
        result = (payload or {}).get("result") if isinstance(payload, dict) else None
        rows = (result or {}).get("data") or []
        first = rows[0] if rows else None
        dates = [str(first.get(k)) for k in ("TRADE_DATE", "HOLD_DATE", "REPORT_DATE") if first and first.get(k)]
        nb[report] = {"tag": tag, "rows": len(rows), "date": dates[:1], "cols": sorted(first.keys())[:14] if first else None}
        _p(f"  {label:<16} {report:<32} {tag} rows={len(rows)} date={dates[:1]}")
        time.sleep(args.interval)
    out["northbound"] = nb

    _p("\n[E2] 龙虎榜 RPT_DAILYBILLBOARD_DETAILSNEW（billboard_daily 当前 0 行）")
    tag, payload = _dc_report(
        "RPT_DAILYBILLBOARD_DETAILSNEW",
        extra={"sortColumns": "TRADE_DATE,SECURITY_CODE", "sortTypes": "-1,1"},
        page_size=20,
    )
    result = (payload or {}).get("result") if isinstance(payload, dict) else None
    rows = (result or {}).get("data") or []
    out["billboard"] = {
        "tag": tag,
        "rows": len(rows),
        "total": (result or {}).get("count"),
        "latest_trade_date": rows[0].get("TRADE_DATE") if rows else None,
        "cols": sorted(rows[0].keys()) if rows else None,
    }
    _p(f"  {tag} rows={len(rows)} total={out['billboard']['total']} latest={out['billboard']['latest_trade_date']}")
    if rows:
        _p(f"  cols={out['billboard']['cols']}")

    _p("\n[E3] 公告 np-anotice-stock（announcement_event 当前 93% missing_data）")
    ann: dict[str, Any] = {}
    tag, payload, _dt, _size = fetch(
        ANN + "/api/security/ann",
        {"page_size": "50", "page_index": "1", "ann_type": "A", "client_source": "web", "f_node": "0", "s_node": "0"},
        timeout=12.0,
    )
    data = payload.get("data") if isinstance(payload, dict) else None
    lst = (data or {}).get("list") or []
    ann["market_wide"] = {"tag": tag, "rows": len(lst), "sample": json.dumps(lst[0], ensure_ascii=False)[:260] if lst else None}
    _p(f"  全市场最新公告 {tag} rows={len(lst)}")
    if lst:
        _p(f"  sample={ann['market_wide']['sample']}")
    tag, payload, _dt, _size = fetch(
        ANN + "/api/security/ann",
        {
            "page_size": "20",
            "page_index": "1",
            "ann_type": "A",
            "client_source": "web",
            "stock_list": args.symbols[0],
            "f_node": "0",
            "s_node": "0",
        },
        timeout=12.0,
    )
    data = payload.get("data") if isinstance(payload, dict) else None
    lst2 = (data or {}).get("list") or []
    ann["by_symbol"] = {"tag": tag, "rows": len(lst2), "symbol": args.symbols[0],
                        "latest": (lst2[0] or {}).get("notice_date") if lst2 else None}
    _p(f"  单标的({args.symbols[0]}) {tag} rows={len(lst2)} latest={ann['by_symbol']['latest']}")
    out["announcement"] = ann

    _p("\n[E4] 板块资金流（行业 m:90+t:2）与涨停池")
    tag, payload, _dt, _size = fetch(
        HIS + CLIST_PATH,
        {
            "po": "1",
            "np": "1",
            "fltt": "2",
            "fs": "m:90+t:2",
            "fields": "f12,f14,f62,f184,f66,f69,f72,f75,f78,f81,f84,f87",
            "pz": "10",
            "pn": "1",
        },
    )
    data = _data_of(payload) or {}
    diff = data.get("diff") or []
    out["sector_flow"] = {"tag": tag, "total": data.get("total"), "rows": len(diff), "sample": diff[0] if diff else None}
    _p(f"  行业板块资金流 {tag} total={data.get('total')} rows={len(diff)}")
    tag, payload, _dt, _size = fetch(
        "https://push2ex.eastmoney.com/getTopicZTPool",
        {"ut": "7eea3edcaed734bea9cbfc24409ed989", "dpt": "wz.ztzt", "Pageindex": "0", "pagesize": "20",
         "sort": "fbt:asc", "date": datetime.now(_CST).strftime("%Y%m%d")},
        timeout=10.0,
    )
    zt = (_data_of(payload) or {}).get("pool") or []
    out["zt_pool"] = {"tag": tag, "rows": len(zt), "sample": zt[0] if zt else None}
    _p(f"  涨停池 {tag} rows={len(zt)}")
    return out


# ---------------------------------------------------------------------------
# suite: latency —— host 相对时效（用仍在交易的市场做代理证据）
# ---------------------------------------------------------------------------


def suite_latency(args: argparse.Namespace) -> dict[str, Any]:
    _p(f"\n=== SUITE latency @ {_now()} ===")
    out: dict[str, Any] = {}
    probes = {
        "A股(600519)": "1.600519",
        "美股(AAPL)": "105.AAPL",
        "港股(00700)": "116.00700",
    }
    _p("  说明：A 股夜间无更新；美股/港股仅作为『两个 host 是否存在相对延迟』的代理证据。")
    _p(f"{'标的':<14}{'host':<28}{'f43(价)':>10}{'f86(行情时间)':>22}{'lag_s':>9}")
    for label, sid in probes.items():
        row: dict[str, Any] = {}
        for host in USABLE_HOSTS:
            tag, payload, _dt, _size = fetch(
                f"https://{host}{QUOTE_PATH}",
                {"secid": sid, "fields": "f43,f44,f45,f46,f86,f169,f170", "fltt": "2", "invt": "2", "ut": UT},
            )
            data = _data_of(payload) or {}
            f86 = data.get("f86")
            ts_text = "-"
            lag = -1.0
            if isinstance(f86, (int, float)) and f86 > 0:
                dt = datetime.fromtimestamp(float(f86), tz=_CST)
                ts_text = dt.strftime("%Y-%m-%d %H:%M:%S")
                lag = (datetime.now(_CST) - dt).total_seconds()
            row[host] = {"tag": tag, "price": data.get("f43"), "quote_ts": ts_text, "lag_s": round(lag, 1)}
            _p(f"{label:<14}{host:<28}{str(data.get('f43')):>10}{ts_text:>22}{lag:>9.0f}")
            time.sleep(args.interval)
        out[label] = row
    return out


# ---------------------------------------------------------------------------


SUITES: dict[str, Callable[[argparse.Namespace], dict[str, Any]]] = {
    "hosts": suite_hosts,
    "tick": suite_tick,
    "rate": suite_rate,
    "flow": suite_flow,
    "extra": suite_extra,
    "latency": suite_latency,
}


def _parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="东财接口能力边界探测（qh 专用，只读）")
    p.add_argument("--suite", default="hosts", help="hosts|tick|rate|flow|extra|latency|all（逗号分隔）")
    p.add_argument("--symbols", default="600519,000001,300750", help="逗号分隔标的")
    p.add_argument("--rounds", type=int, default=3, help="hosts suite 每格重复次数")
    p.add_argument("--interval", type=float, default=0.15, help="低频探测请求间隔秒")
    p.add_argument("--limit", type=int, default=300, help="flow/rate suite 标的数上限")
    p.add_argument("--universe-file", default=None, help="标的清单文件（默认走 clist 拉全 A）")
    p.add_argument("--qps-ladder", default="2,5,10,15,20,30", help="rate suite qps 阶梯")
    p.add_argument("--max-qps", type=float, default=30.0)
    p.add_argument("--step-seconds", type=float, default=20.0)
    p.add_argument("--cooldown-seconds", type=float, default=5.0)
    p.add_argument("--abort-bad-rate", type=float, default=0.2, help="单档失败率超此值即停止加压")
    p.add_argument("--sustain-seconds", type=float, default=0.0, help="稳态长跑秒数，0=跳过")
    p.add_argument("--sustain-qps", type=float, default=6.0)
    p.add_argument("--flow-workers", type=int, default=6)
    p.add_argument("--rate-kinds", default="details,fflow", help="rate suite 压测对象")
    p.add_argument("--skip-blocked", action="store_true", help="hosts suite 跳过已知 block 的 host")
    p.add_argument("--output", default=None, help="JSON 输出路径")
    args = p.parse_args(argv)
    args.symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    args.qps_ladder = [float(x) for x in args.qps_ladder.split(",") if x.strip()]
    args.rate_kinds = [s.strip() for s in args.rate_kinds.split(",") if s.strip()]
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv if argv is not None else sys.argv[1:])
    names = list(SUITES) if args.suite == "all" else [s.strip() for s in args.suite.split(",") if s.strip()]
    report: dict[str, Any] = {
        "generated_at": datetime.now(_CST).isoformat(timespec="seconds"),
        "usable_hosts": list(USABLE_HOSTS),
        "blocked_hosts": list(BLOCKED_HOSTS),
        "suites": {},
    }
    for name in names:
        fn = SUITES.get(name)
        if fn is None:
            _p(f"未知 suite: {name}")
            continue
        try:
            report["suites"][name] = fn(args)
        except Exception as exc:  # noqa: BLE001
            _p(f"!! suite {name} 异常: {type(exc).__name__}: {exc}")
            report["suites"][name] = {"error": f"{type(exc).__name__}: {exc}"}
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2, default=str)
        _p(f"\nJSON 已写入 {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
