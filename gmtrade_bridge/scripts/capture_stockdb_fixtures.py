"""抓取 StockDB 真实返回体，生成 bridge 解码器的测试夹具。

用法（在 Windows bridge 机上）:
    python scripts/capture_stockdb_fixtures.py
输出:
    ../tests/fixtures/stockdb_payload_samples.json
"""

from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:7899/"
OUT_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "tests",
    "fixtures",
    "stockdb_payload_samples.json",
)

SAMPLES: list[tuple[str, dict[str, str], bool]] = [
    (
        "daily_bars_one_day_msgpack",
        {"cmd": "vals", "t": "日k", "k1": "key:600633", "k2": "fwd:20260710,20260710"},
        False,
    ),
    (
        "daily_bars_one_day_json",
        {"cmd": "vals", "t": "日k", "k1": "key:600633", "k2": "fwd:20260710,20260710"},
        True,
    ),
    (
        "adjust_factors_msgpack",
        {"cmd": "get", "t": "复权", "k1": "key:600633", "k2": "fwd:20260601,20260630"},
        False,
    ),
    (
        "adjust_factors_json",
        {"cmd": "get", "t": "复权", "k1": "key:600633", "k2": "fwd:20260601,20260630"},
        True,
    ),
]


def fetch(params: dict[str, str], *, json_param: bool) -> tuple[bytes, str]:
    query_params = dict(params)
    if json_param:
        query_params["json"] = "1"
    url = BASE + "?" + urllib.parse.urlencode(query_params)
    with urllib.request.urlopen(url, timeout=30) as response:
        return response.read(), str(response.headers.get("Content-Type") or "")


def main() -> None:
    samples = []
    for name, params, json_param in SAMPLES:
        body, content_type = fetch(params, json_param=json_param)
        record = {
            "name": name,
            "params": params,
            "json_param": json_param,
            "content_type": content_type,
            "bytes": len(body),
            "body_hex": body.hex().upper(),
        }
        for encoding in ("utf-8-sig", "utf-8", "gbk"):
            try:
                record["body_text"] = body.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        samples.append(record)
        print(
            f"  {name:<32} bytes={len(body):<7} ct={content_type:<32} "
            f"json_param={json_param}"
        )

    payload = {
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "stockdb_endpoint": BASE,
        "note": (
            "StockDB 默认返回 MessagePack（application/x-msgpack）；"
            "json=1 返回 application/json; charset=utf-8。"
            "夹具用于 gmtrade_bridge 解码器回归测试，勿手工编辑。"
        ),
        "samples": samples,
    }
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(f"written: {OUT_PATH}")


if __name__ == "__main__":
    main()
