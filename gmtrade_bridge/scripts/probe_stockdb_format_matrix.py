"""StockDB 返回格式矩阵探测：参数写法 × 编码。

回答：为什么 bridge 现有 `cmd=vals&k1/k2` 写法以前能拿到 JSON、现在拿不到。
"""

from __future__ import annotations

import time
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:7899/"


def probe(label: str, query: str, headers: dict[str, str] | None = None) -> None:
    url = BASE + "?" + query
    req = urllib.request.Request(url, headers=headers or {})
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            ct = resp.headers.get("Content-Type")
            elapsed = time.monotonic() - started
            is_json = raw[:1] in (b"{", b"[")
            print(
                f"  {label:<40} bytes={len(raw):<8} {elapsed:6.3f}s  "
                f"ct={ct!s:<32} {'JSON' if is_json else 'MSGPACK'}  head={raw[:24]!r}"
            )
    except urllib.error.HTTPError as exc:
        print(f"  {label:<40} HTTP {exc.code} {exc.reason}")
    except Exception as exc:  # noqa: BLE001
        print(f"  {label:<40} ERROR {type(exc).__name__}: {exc}")


REQ_UA = {"User-Agent": "python-requests/2.32.3"}

print("### A. 两种参数写法对比（默认编码）——验证是否为参数写法差异")
probe("cmd=get&t=日k:600633:20260710", "cmd=get&t=" + urllib.parse.quote("日k:600633:20260710"))
probe("cmd=vals&t=日k&k1=&k2=", "cmd=vals&t=" + urllib.parse.quote("日k") + "&k1=key:600633&k2=fwd:20260701,20260710")
probe("cmd=vals&t=日k:600633:...（冒号式）", "cmd=vals&t=" + urllib.parse.quote("日k:600633:20260701,20260710"))

print("\n### B. requests UA / Accept 是否触发 JSON（官方示例用 requests + .json()）")
probe("k1/k2 + requests UA", "cmd=vals&t=" + urllib.parse.quote("日k") + "&k1=key:600633&k2=fwd:20260701,20260710", REQ_UA)
probe("k1/k2 + requests UA + Accept*/*", "cmd=vals&t=" + urllib.parse.quote("日k") + "&k1=key:600633&k2=fwd:20260701,20260710", {**REQ_UA, "Accept": "*/*"})

print("\n### C. json=1 在各路由上的可用性（bridge 全部路由）")
ROUTES = [
    ("daily-bars 60d", "cmd=vals&t=" + urllib.parse.quote("日k") + "&k1=key:600633&k2=fwd:20260601,20260710&json=1"),
    ("minute-bars", "cmd=vals&t=" + urllib.parse.quote("分钟k") + "&k1=key:600633&k2=fwd:20260710000000,20260710235959&json=1"),
    ("adjust-factors", "cmd=get&t=" + urllib.parse.quote("复权") + "&k1=key:600633&k2=fwd:19900101,29991231&json=1"),
    ("boards", "cmd=get&t=" + urllib.parse.quote("板块*") + "&json=1"),
    ("boards 无 json", "cmd=get&t=" + urllib.parse.quote("板块*")),
]
for label, query in ROUTES:
    probe(label, query)

print("\n### D. 重查询截面 json=1 体积/耗时对比（全市场单日）")
CROSS = "cmd=vals&t=" + urllib.parse.quote("日k") + "&k1=fwd:000001,999999&k2=fwd:20260724,20260724"
probe("cross-section msgpack", CROSS)
probe("cross-section json=1", CROSS + "&json=1")

print("\n### E. json=0 / json=true 等其它取值，确认开关语义")
for value in ["0", "false", "true", "yes", "2"]:
    probe(f"json={value}", "cmd=vals&t=" + urllib.parse.quote("日k") + "&k1=key:600633&k2=fwd:20260710,20260710&json=" + value)
