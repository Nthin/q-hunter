"""抓取 StockDB.exe HTTP 接口的原始返回体，判定真实编码/协议。

用法:
    python probe_stockdb_raw.py
"""

from __future__ import annotations

import json
import sys
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:7899/"

CASES = [
    ("daily-bars", {"cmd": "vals", "t": "日k", "k1": "key:600633", "k2": "fwd:20260701,20260710"}),
    ("daily-bars-json-param", {"cmd": "vals", "t": "日k", "k1": "key:600633", "k2": "fwd:20260701,20260710", "fmt": "json"}),
    ("adjust", {"cmd": "get", "t": "复权", "k1": "key:600633", "k2": "fwd:19900101,29991231"}),
]


def fetch(params: dict[str, str]) -> bytes:
    url = BASE + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.read(), resp.headers


for name, params in CASES:
    print("=" * 70)
    print(f"[{name}] {urllib.parse.urlencode(params)}")
    try:
        raw, headers = fetch(params)
    except Exception as exc:  # noqa: BLE001
        print(f"  ERROR: {type(exc).__name__}: {exc}")
        continue
    print(f"  bytes={len(raw)}")
    print(f"  content-type={headers.get('Content-Type')!r}")
    print(f"  other headers={dict(headers)}")
    print(f"  head hex = {raw[:64].hex().upper()}")
    print(f"  tail hex = {raw[-32:].hex().upper()}")
    # 尝试各编码
    for enc in ("utf-8-sig", "utf-8", "gbk", "latin-1"):
        try:
            text = raw.decode(enc)
        except Exception as exc:  # noqa: BLE001
            print(f"  decode[{enc}] FAILED: {type(exc).__name__}")
            continue
        stripped = text.strip()
        looks_json = stripped[:1] in "{[" 
        print(f"  decode[{enc}] ok, looks_json={looks_json}, head={stripped[:60]!r}")
        if looks_json:
            try:
                obj = json.loads(stripped)
                print(f"  json.loads OK -> {type(obj).__name__} len={len(obj)}")
            except Exception as exc:  # noqa: BLE001
                print(f"  json.loads FAILED: {exc}")
