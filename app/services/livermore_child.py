"""有界 HTTP 子进程适配器（plan §7.1 / T1）。

AkShare/现有 provider 无法注入超时与节流时，在短生命周期隔离子进程中执行：
- 子进程内对 requests.Session.send 与 urllib 统一强制单请求超时与 ≥1 秒启动间隔；
- 父进程按总预算超时终止并回收整个进程组；
- 不修改主进程网络默认值，不用 Future 超时掩盖后台执行。

stdin 接收 JSON spec，stdout 输出 JSON 结果。仅由 livermore_data 调用。
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time

_MIN_INTERVAL = float(os.environ.get("LIVERMORE_CHILD_MIN_INTERVAL", "1.0"))
_HTTP_TIMEOUT = float(os.environ.get("LIVERMORE_CHILD_HTTP_TIMEOUT", "10"))
_PARENT_LAST_MONO = float(os.environ.get("LIVERMORE_CHILD_LAST_MONO", "0.0"))
_NOT_BEFORE_MONO = float(os.environ.get("LIVERMORE_CHILD_NOT_BEFORE_MONO", "0.0"))

_last_send = _PARENT_LAST_MONO
_request_count = 0
_launch_times: list[float] = []


def _throttle_before_send() -> None:
    global _last_send, _request_count
    now_m = time.monotonic()
    wait_parent = _NOT_BEFORE_MONO - now_m if _NOT_BEFORE_MONO > 0 else 0.0
    wait_prev = (_MIN_INTERVAL + 0.003 - (now_m - _last_send)) if _last_send > 0 else 0.0
    wait = max(wait_parent, wait_prev)
    if wait > 0:
        time.sleep(wait)
    _last_send = time.monotonic()
    _launch_times.append(_last_send)
    _request_count += 1


def _install_http_guards() -> None:
    socket.setdefaulttimeout(_HTTP_TIMEOUT)

    import requests

    orig_send = requests.Session.send

    def guarded_send(self, request, **kwargs):
        _throttle_before_send()
        t = kwargs.get("timeout")
        if t is None:
            kwargs["timeout"] = _HTTP_TIMEOUT
        elif isinstance(t, (int, float)) and t > _HTTP_TIMEOUT:
            kwargs["timeout"] = _HTTP_TIMEOUT
        elif isinstance(t, tuple):
            kwargs["timeout"] = (min(t[0], _HTTP_TIMEOUT), min(t[1], _HTTP_TIMEOUT))
        return orig_send(self, request, **kwargs)

    requests.Session.send = guarded_send

    import urllib.request

    orig_urlopen = urllib.request.urlopen

    def guarded_urlopen(url, data=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, **kwargs):
        _throttle_before_send()
        if timeout is socket._GLOBAL_DEFAULT_TIMEOUT or timeout is None or timeout > _HTTP_TIMEOUT:
            timeout = _HTTP_TIMEOUT
        return orig_urlopen(url, data, timeout, **kwargs)

    urllib.request.urlopen = guarded_urlopen


def _df_records(df) -> list[dict]:
    import math

    recs = df.to_dict(orient="records")
    for r in recs:
        for k, v in list(r.items()):
            if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
                r[k] = None
            elif hasattr(v, "isoformat"):
                r[k] = str(v)
    return recs


def _run(spec: dict) -> dict:
    kind = spec.get("kind")
    if kind == "akshare":
        import akshare as ak

        fn = getattr(ak, spec["fn"])
        df = fn(**spec.get("kwargs", {}))
        return {"columns": list(df.columns), "rows": _df_records(df)}
    if kind == "stock_list":
        from app.services.data.akshare_provider import (
            SecurityMasterProvider, _ProviderCache,
        )

        provider = SecurityMasterProvider(_ProviderCache())
        result = provider.get_stock_list()
        if not result.available or result.data is None:
            return {"error": result.error_message or result.degrade_reason or "stock_list unavailable"}
        return {"columns": list(result.data.columns), "rows": _df_records(result.data),
                "source": result.query_info.get("source")}
    if kind == "http_json":
        import requests

        resp = requests.get(spec["url"], headers=spec.get("headers", {}), timeout=_HTTP_TIMEOUT)
        resp.raise_for_status()
        return {"json": resp.json()}
    if kind == "sina_daily":
        import akshare as ak

        df = ak.stock_zh_a_daily(
            symbol=spec["symbol"], start_date=spec["start_date"],
            end_date=spec["end_date"], adjust="qfq",
        )
        return {"columns": list(df.columns), "rows": _df_records(df)}
    if kind == "szse_etf_list":
        import io

        import pandas as pd
        import requests

        r = requests.get(
            "https://fund.szse.cn/api/report/ShowReport",
            params={"SHOWTYPE": "xlsx", "CATALOGID": "1000_lf", "TABKEY": "tab1", "random": "0.1"},
            headers={"Referer": "https://fund.szse.cn/marketdata/fundslist/index.html",
                     "User-Agent": "Mozilla/5.0"},
            timeout=_HTTP_TIMEOUT,
        )
        r.raise_for_status()
        df = pd.read_excel(io.BytesIO(r.content), engine="openpyxl", dtype={"基金代码": str})
        return {"rows": _df_records(df)}
    if kind == "sse_etf_list":
        import requests

        from datetime import datetime, timedelta

        base = datetime.strptime(spec["base_date"], "%Y-%m-%d").date()
        for back in range(0, 8):
            d = base - timedelta(days=back)
            r = requests.get(
                "https://query.sse.com.cn/commonQuery.do",
                params={"isPagination": "true", "pageHelp.pageSize": "10000",
                        "pageHelp.pageNo": "1", "pageHelp.beginPage": "1",
                        "pageHelp.cacheSize": "1", "pageHelp.endPage": "1",
                        "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L",
                        "STAT_DATE": d.isoformat()},
                headers={"Referer": "https://www.sse.com.cn/", "User-Agent": "Mozilla/5.0"},
                timeout=_HTTP_TIMEOUT,
            )
            r.raise_for_status()
            result = r.json().get("result") or []
            if result:
                return {"stat_date": d.isoformat(), "rows": result}
        return {"error": "sse_list_empty_8d", "stat_date": None, "rows": []}
    if kind == "trade_calendar_sina":
        import akshare as ak

        df = ak.tool_trade_date_hist_sina()
        days = sorted({str(v)[:10] for v in df["trade_date"].tolist() if v is not None and len(str(v)[:10]) == 10})
        return {"days": days}
    return {"error": f"unknown kind {kind}"}


def main() -> None:
    spec = json.loads(sys.stdin.read())
    _install_http_guards()
    try:
        data = _run(spec)
        out = {"ok": "error" not in data, "data": data, "requests": _request_count,
               "launch_times": _launch_times, "last_mono": _last_send}
    except Exception as exc:
        out = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "requests": _request_count,
               "launch_times": _launch_times, "last_mono": _last_send}
    sys.stdout.write(json.dumps(out, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()