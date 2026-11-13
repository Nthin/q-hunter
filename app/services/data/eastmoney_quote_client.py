"""东方财富行情直连客户端（qh 可用 host 专用）。

背景与 host 裁决（2026-08-12 qh 实测，覆盖 `docs/datasource/data-source-blocklist.md` §1.1）：
2026-04-29 以 ``RemoteDisconnected`` 为由整体下线东财资金流，但复测证明
**失败只发生在 push2his / push2 两组域名**（5 host × 20 次 = 0/100），而
``push2test`` / ``push2delay`` 在 qh 出口 IP 上 20/20 全通、p50≈0.14s。
本模块因此**只允许**使用 :data:`USABLE_HOSTS`，:data:`BLOCKED_HOSTS`
仅作取证保留，任何代码都不得回连。

按接口固定 host（实测能力矩阵，顺序即优先级）：

===========================  ===========  ============
接口                          push2test    push2delay
===========================  ===========  ============
``fflow/daykline``           15 条        只 1 条（当日）
``stock/details``            全量         全量
``stock/kline``              可用         恒空
``fflow/kline klt=1``        恒空         240 条
===========================  ===========  ============

其它护栏（均为实测结论，不可省）：
- ``data=None`` = 标的不存在/已退市（79/79 复现，稳定），**不重试、不换 host**；
- ``klines/details`` 为空数组 = 该 host 无此能力，**换 host**；
- 服务端在 ≤15 qps 无任何 RST（p95 0.15s），20~30 qps 起排队（p95≈4.1s）且
  吞吐封顶 ~10 qps，因此默认限速 12 qps 并由 :class:`TokenBucket` 强制；
- ``session.trust_env=False`` 关闭环境代理，避免走容器外代理被重置。
"""

from __future__ import annotations

import logging
import random
import threading
from datetime import date
from typing import Any

import requests

from app.services.data.akshare_provider_base import _ApiCircuitBreaker
from app.services.data.rate_limiter import TokenBucket

logger = logging.getLogger("data.eastmoney_quote")

# 2026-04-29 裁决的真实对象：这 5 个 host 对 qh 出口 IP 100% RemoteDisconnected。
BLOCKED_HOSTS = (
    "push2his.eastmoney.com",
    "82.push2his.eastmoney.com",
    "90.push2his.eastmoney.com",
    "push2.eastmoney.com",
    "82.push2.eastmoney.com",
)
USABLE_HOSTS = ("push2test.eastmoney.com", "push2delay.eastmoney.com")

# 历史/逐笔类：push2test 优先；push2delay 作为 fflow 当日单条的兜底。
HISTORY_HOSTS = ("push2test.eastmoney.com", "push2delay.eastmoney.com")
# 盘中分时/分钟资金流类：push2delay 才有数据。
REALTIME_HOSTS = ("push2delay.eastmoney.com", "push2test.eastmoney.com")

_UT = "fa5fd1943c7b386f172d6893dbfba10b"
_USER_AGENTS = (
    (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:120.0) Gecko/20100101 Firefox/120.0",
)

_FFLOW_DAY_PATH = "/api/qt/stock/fflow/daykline/get"
_DETAILS_PATH = "/api/qt/stock/details/get"

# fflow/daykline fields2 = f51..f65（qh 2026-08-12 实测 15 列）：
# 日期 / 主力 / 小单 / 中单 / 大单 / 超大单 净额（元）
#      / 主力 / 小单 / 中单 / 大单 / 超大单 净占比（%）/ 收盘价 / 涨跌幅（%）/ 保留 ×2
# 自洽校验：大单 + 超大单 == 主力；大单占比 + 超大单占比 == 主力占比。
_FFLOW_FIELDS2 = "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65"
# details fields2 = f51..f55：时间 / 成交价 / 成交量(手) / 保留 / 买卖标志
# 买卖标志：1=主动买 2=主动卖 4=中性或集合竞价虚拟撮合（必须剔除，否则量高估 10~20%）
_DETAILS_FIELDS2 = "f51,f52,f53,f54,f55"
BS_ACTIVE_BUY = "1"
BS_ACTIVE_SELL = "2"
BS_NEUTRAL_OR_AUCTION = "4"

# 逐笔单次取回上限：pos=-N 语义为「最后 N 笔」，实测 -6000 已覆盖全日 3841~4813 笔，
# 再增大不返回更多；沪深主板极端活跃日按 ~2 倍余量取 12000。
_DETAILS_FULL_DAY_POS = 12000
# fflow/daykline 历史深度上限（实测 lmt>120 恒为 67 个交易日）。
MONEY_FLOW_MAX_HISTORY_DAYS = 67
_DATACENTER_HOST = "datacenter-web.eastmoney.com"
_EASTMONEY_DOMAINS = ("money_flow", "tick", "billboard", "billboard_intraday")


class EastmoneyDataMissing(Exception):
    """确定性或疑似无数据。``reason='data_none'`` 才允许终结；``empty_rows`` 不得终结。"""

    def __init__(self, message: str, *, reason: str = "data_none") -> None:
        super().__init__(message)
        self.reason = reason


class EastmoneyUnavailable(Exception):
    """结构化失败；保留错误类型与实际剩余冷却，不靠错误文案猜语义。"""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "unavailable",
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.retry_after_seconds = retry_after_seconds


def to_secid(symbol: str) -> str:
    """6 位代码 → 东财 secid（``1.`` 沪 / ``0.`` 深+北交所）。

    与 ``BaseAkshareProvider._to_eastmoney_secid`` 的区别：显式覆盖北交所
    （8xx / 920 / 430 归 market=0），避免被 ``startswith("9")`` 误判为沪市。
    """
    code = str(symbol).strip().split(".")[0][-6:].zfill(6)
    if code.startswith(("8", "920", "430")):
        return f"0.{code}"
    if code.startswith(("5", "6", "7", "9")):
        return f"1.{code}"
    return f"0.{code}"


class EastmoneyQuoteClient:
    """线程安全的东财直连客户端（进程内单例，见 :func:`get_eastmoney_quote_client`）。"""

    def __init__(
        self,
        *,
        qps: float | None = None,
        timeout: float | None = None,
    ) -> None:
        from app.core.config import settings

        self.qps = float(qps if qps is not None else settings.eastmoney_quote_max_qps)
        self.timeout = float(
            timeout if timeout is not None else settings.eastmoney_quote_timeout_seconds
        )
        self._bucket = TokenBucket(
            rate=max(0.5, self.qps), capacity=max(1, int(round(self.qps)))
        )
        self._lock = threading.Lock()
        self._stats_lock = threading.RLock()
        self._session = self._new_session()
        self._breakers = {
            # 空 klines 是新上市/无历史的正常响应，不计熔断；冷却 300s，
            # 避免 8 线程并发把偶发网络失败放大成 30 分钟缺口。
            "money_flow": _ApiCircuitBreaker(failure_threshold=3, cooldown_seconds=300),
            # 空 details 是停牌/开盘前/无成交的正常响应；tick 只对连续网络失败
            # 计熔断，阈值较高且冷却短，避免预取池放大一次性上游抖动。
            "tick": _ApiCircuitBreaker(failure_threshold=8, cooldown_seconds=180),
            "billboard": _ApiCircuitBreaker(failure_threshold=3, cooldown_seconds=1800),
            # 盘中 dragon_tiger 与夜间镜像拆域，避免盘中打开熔断拖死当晚席位写入。
            "billboard_intraday": _ApiCircuitBreaker(
                failure_threshold=3, cooldown_seconds=300
            ),
        }
        self._counters = {
            domain: {
                "ok": 0,
                "http_error": 0,
                "empty_rows": 0,
                "data_missing": 0,
                "rate_limit_timeout": 0,
                "breaker_open": 0,
            }
            for domain in _EASTMONEY_DOMAINS
        }
        self._host_hits: dict[str, int] = {}
        self._last_errors: dict[str, str | None] = {
            domain: None for domain in _EASTMONEY_DOMAINS
        }

    # ------------------------------------------------------------------

    @staticmethod
    def _new_session() -> requests.Session:
        session = requests.Session()
        # 容器内代理会把 push2* 请求打成 RST；必须关闭环境代理。
        session.trust_env = False
        session.proxies = {"http": None, "https": None}
        session.headers.update(
            {
                "User-Agent": random.choice(_USER_AGENTS),
                "Accept": "*/*",
                "Referer": "https://quote.eastmoney.com/",
                "Connection": "keep-alive",
            }
        )
        return session

    def _rotate_user_agent(self) -> None:
        with self._lock:
            self._session.headers["User-Agent"] = random.choice(_USER_AGENTS)

    @staticmethod
    def _domain_for_payload(payload_key: str) -> str:
        return "money_flow" if payload_key == "klines" else "tick"

    def _count(self, domain: str, kind: str, *, error: str | None = None) -> None:
        with self._stats_lock:
            self._counters[domain][kind] += 1
            if error:
                self._last_errors[domain] = str(error)[:500]

    def _record_failure(self, domain: str, error: str) -> None:
        self._breakers[domain].record_failure()
        self._count(domain, "http_error", error=error)

    def _breaker_open(self, domain: str) -> bool:
        opened = self._breakers[domain].is_open
        if opened:
            self._count(domain, "breaker_open")
        return opened

    def _get_rows(
        self,
        path: str,
        params: dict[str, Any],
        *,
        hosts: tuple[str, ...],
        payload_key: str,
        timeout: float | None = None,
        request_info: dict[str, Any] | None = None,
    ) -> tuple[list[str], str]:
        """按 host 顺序取数据；空数组换 host，``data=None`` 立即判定无数据。"""
        domain = self._domain_for_payload(payload_key)
        info = request_info if request_info is not None else {}
        info.update(http_requests=0, failure_domain=domain)
        empty_ok = domain in {"tick", "money_flow"}
        if self._breaker_open(domain):
            raise EastmoneyUnavailable(
                "breaker_open",
                reason="breaker_open",
                retry_after_seconds=float(
                    self._breakers[domain].snapshot()["cooldown_remaining_seconds"]
                ),
            )
        errors: list[str] = []
        error_types: list[str] = []
        empty_rows_only = True
        for host in hosts:
            if not self._bucket.acquire(timeout=10.0):
                self._count(
                    domain, "rate_limit_timeout", error="本地限速等待超时（10s）"
                )
                if domain != "tick":
                    self._breakers[domain].record_failure()
                raise EastmoneyUnavailable(
                    "东财客户端本地限速等待超时（10s）", reason="rate_limit_timeout"
                )
            try:
                info["http_requests"] += 1
                response = self._session.get(
                    f"https://{host}{path}",
                    params=params,
                    timeout=float(timeout or self.timeout),
                )
                response.raise_for_status()
                payload = response.json()
            except Exception as exc:  # noqa: BLE001 — 需分类记录后换 host
                message = f"{host}: {type(exc).__name__}: {exc}"[:200]
                empty_rows_only = False
                errors.append(message)
                error_types.append(
                    "timeout" if isinstance(exc, requests.Timeout) else "http_error"
                )
                self._count(
                    domain,
                    "rate_limit_timeout"
                    if isinstance(exc, requests.Timeout)
                    else "http_error",
                    error=message,
                )
                self._rotate_user_agent()
                continue
            self._record_host_hit(host)
            data = payload.get("data") if isinstance(payload, dict) else None
            if data is None:
                message = f"{host}: data=None"
                self._count(domain, "data_missing", error=message)
                raise EastmoneyDataMissing(message, reason="data_none")
            rows = data.get(payload_key) or []
            if not rows:
                # HTTP/JSON 正常但该 host 无此接口能力；不计熔断失败，空结果本身
                # 不是网络失败，不能把停牌/无成交标的推入 tick 冷却。
                self._count(domain, "empty_rows")
                errors.append(f"{host}: {payload_key} 为空（该 host 无此能力）")
                continue
            self._breakers[domain].record_success()
            self._count(domain, "ok")
            info["source_host"] = host
            return [str(item) for item in rows], host
        message = "; ".join(errors) or "无可用 host"
        if empty_ok and empty_rows_only:
            if domain == "money_flow":
                raise EastmoneyDataMissing(message, reason="empty_rows")
            raise EastmoneyUnavailable(message, reason="empty_rows")
        self._record_failure(domain, message)
        raise EastmoneyUnavailable(
            message,
            reason="timeout"
            if error_types and all(t == "timeout" for t in error_types)
            else "http_error",
        )

    def _record_host_hit(self, host: str) -> None:
        with self._stats_lock:
            self._host_hits[host] = self._host_hits.get(host, 0) + 1

    def snapshot(self) -> dict[str, Any]:
        """返回只读运行快照，不发起网络请求。"""
        with self._stats_lock:
            counters = {d: dict(v) for d, v in self._counters.items()}
            host_hits = dict(self._host_hits)
            last_errors = dict(self._last_errors)
        breakers: dict[str, dict[str, Any]] = {}
        for domain, breaker in self._breakers.items():
            breakers[domain] = breaker.snapshot()
        return {
            "counters": counters,
            "breakers": breakers,
            "host_hits": host_hits,
            "last_errors": last_errors,
        }

    def fetch_datacenter_report(
        self,
        report_name: str,
        *,
        trade_date: str | date,
        page_size: int = 500,
        page_number: int = 1,
        domain: str = "billboard",
        request_info: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """读取 datacenter-web 报表并校验分页完整性。"""
        if domain not in self._breakers:
            domain = "billboard"
        if self._breaker_open(domain):
            raise EastmoneyUnavailable("breaker_open")
        day = _iso_day(str(trade_date))
        size = max(1, int(page_size))
        page = max(1, int(page_number))
        start_page = page
        rows: list[dict[str, Any]] = []
        expected_count: int | None = None
        expected_pages: int | None = None

        while True:
            if not self._bucket.acquire(timeout=10.0):
                self._count(
                    domain, "rate_limit_timeout", error="本地限速等待超时（10s）"
                )
                self._breakers[domain].record_failure()
                raise EastmoneyUnavailable("东财 datacenter 本地限速等待超时（10s）")
            params = {
                "reportName": report_name,
                "filter": f"(TRADE_DATE='{day}')",
                "pageSize": str(size),
                "pageNumber": str(page),
                "columns": "ALL",
                "source": "WEB",
                "client": "WEB",
            }
            try:
                response = self._session.get(
                    f"https://{_DATACENTER_HOST}/api/data/v1/get",
                    params=params,
                    timeout=self.timeout,
                )
                response.raise_for_status()
                payload = response.json()
                self._record_host_hit(_DATACENTER_HOST)
            except Exception as exc:  # noqa: BLE001
                message = f"{type(exc).__name__}: {exc}"[:500]
                self._count(
                    domain,
                    "rate_limit_timeout"
                    if isinstance(exc, requests.Timeout)
                    else "http_error",
                    error=message,
                )
                self._breakers[domain].record_failure()
                self._rotate_user_agent()
                raise EastmoneyUnavailable(message) from exc

            result = (payload.get("result") or {}) if isinstance(payload, dict) else {}
            page_rows = result.get("data") or []
            if not isinstance(page_rows, list) or not page_rows:
                if not rows:
                    self._count(
                        domain,
                        "data_missing",
                        error=f"{report_name}: result.data 为空",
                    )
                    raise EastmoneyDataMissing(f"{report_name} {day} 无报表数据")
                message = f"{report_name} 分页不完整 page={page} 返回空数据"
                self._count(domain, "empty_rows", error=message)
                self._record_failure(domain, message)
                raise EastmoneyUnavailable(message)

            rows.extend(row for row in page_rows if isinstance(row, dict))
            if expected_count is None:
                try:
                    expected_count = int(result.get("count"))
                except (TypeError, ValueError):
                    expected_count = None
            if expected_pages is None:
                try:
                    expected_pages = int(result.get("pages"))
                except (TypeError, ValueError):
                    expected_pages = None
            if expected_pages is None and expected_count is not None:
                expected_pages = max(1, (expected_count + size - 1) // size)

            expected_rows = (
                max(0, expected_count - (start_page - 1) * size)
                if expected_count is not None
                else None
            )
            reached_count = expected_rows is not None and len(rows) >= expected_rows
            reached_pages = expected_pages is not None and page >= expected_pages
            has_page_metadata = expected_count is not None or expected_pages is not None
            if (
                reached_count
                or reached_pages
                or (not has_page_metadata and len(page_rows) < size)
            ):
                break
            page += 1
            if page > 1000:
                message = f"{report_name} 分页超过安全上限"
                self._record_failure(domain, message)
                raise EastmoneyUnavailable(message)

        expected_rows = (
            max(0, expected_count - (start_page - 1) * size)
            if expected_count is not None
            else None
        )
        if expected_rows is not None and len(rows) < expected_rows:
            message = (
                f"{report_name} 分页不完整 expected={expected_rows} actual={len(rows)}"
            )
            self._record_failure(domain, message)
            raise EastmoneyUnavailable(message)
        if request_info is not None:
            request_info.update(
                {
                    "expected_count": expected_count,
                    "expected_pages": expected_pages,
                    "pages_received": page - start_page + 1,
                    "rows_received": len(rows),
                    "pagination_verified": True
                    if expected_count is not None or expected_pages is not None
                    else None,
                }
            )
        self._breakers[domain].record_success()
        self._count(domain, "ok")
        return rows

    # ------------------------------------------------------------------
    # 日频资金流（money_flow_daily 兜底源）
    # ------------------------------------------------------------------

    def fetch_money_flow_daily(
        self, symbol: str, *, limit: int = 30
    ) -> list[dict[str, Any]]:
        """日频五档资金流，返回**与 MCP ``get_money_flow`` 同名同单位**的行。

        单位换算：东财返回元，镜像列口径为**万元**（聚宽口径），故 ``÷1e4``；
        净占比字段本就是百分数，直接透传。字段级一致性已用 2026-08-07 的 8 只票
        与 ``money_flow_daily`` 逐字段比对（8/8 命中，多数偏差 0.000%）。
        """
        rows, host = self._get_rows(
            _FFLOW_DAY_PATH,
            {
                "lmt": str(max(1, min(int(limit), MONEY_FLOW_MAX_HISTORY_DAYS))),
                "klt": "101",
                "secid": to_secid(symbol),
                "fields1": "f1,f2,f3,f7",
                "fields2": _FFLOW_FIELDS2,
                "ut": _UT,
            },
            hosts=HISTORY_HOSTS,
            payload_key="klines",
        )
        out: list[dict[str, Any]] = []
        for line in rows:
            parts = line.split(",")
            if len(parts) < 13:
                continue
            record = {
                "date": parts[0],
                "sec_code": str(symbol).strip().split(".")[0][-6:].zfill(6),
                "net_amount_main": _wan(parts[1]),
                "net_amount_s": _wan(parts[2]),
                "net_amount_m": _wan(parts[3]),
                "net_amount_l": _wan(parts[4]),
                "net_amount_xl": _wan(parts[5]),
                "net_pct_main": _num(parts[6]),
                "net_pct_s": _num(parts[7]),
                "net_pct_m": _num(parts[8]),
                "net_pct_l": _num(parts[9]),
                "net_pct_xl": _num(parts[10]),
                "change_pct": _num(parts[12]),
                "source_host": host,
            }
            if record["net_amount_main"] is None:
                continue
            out.append(record)
        if not out:
            raise EastmoneyUnavailable(f"{symbol} fflow/daykline 解析后无有效行")
        return out

    # ------------------------------------------------------------------
    # 逐笔成交（tick 兜底源）
    # ------------------------------------------------------------------

    def fetch_tick_details(
        self,
        symbol: str,
        *,
        trade_date: str,
        count: int | None = None,
        timeout: float | None = None,
        request_info: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """当日逐笔成交（**仅当日**，该接口无历史）。

        上游只给 ``HH:MM:SS``，日期由调用方 ``trade_date`` 保证，必须配合
        15 分钟滞后门禁；开盘前/停牌股可能把上一交易日的行标成今日。

        输出契约（供 ``compute_abr`` 直连方向分支消费）：
        - ``time``：``YYYY-MM-DD HH:MM:SS``（拼上 ``trade_date``，便于日期门禁）
        - ``price``：成交价
        - ``trade_volume``：**单笔**成交量（手）
        - ``volume``：累计成交量（手，``trade_volume`` 前缀和）——保持与 StockDB
          tick ``volume`` 为累计量的既有契约一致，未识别 ``bs`` 的旧消费方仍可用
        - ``bs``：``1`` 主动买 / ``2`` 主动卖 / ``4`` 中性或集合竞价虚拟撮合

        对账依据：剔除 ``bs=4`` 后 Σ``trade_volume`` 与东财日 K ``volume``
        偏差 0.006%~0.10%（600519 / 000001 / 300750 实测）。
        """
        pos = -int(count) if count and int(count) > 0 else -_DETAILS_FULL_DAY_POS
        rows, host = self._get_rows(
            _DETAILS_PATH,
            {
                "secid": to_secid(symbol),
                "pos": str(pos),
                "fields1": "f1,f2,f3,f4",
                "fields2": _DETAILS_FIELDS2,
                "ut": _UT,
            },
            hosts=HISTORY_HOSTS,
            payload_key="details",
            timeout=timeout,
            request_info=request_info,
        )
        day = _iso_day(trade_date)
        out: list[dict[str, Any]] = []
        cumulative = 0.0
        for line in rows:
            parts = line.split(",")
            if len(parts) < 5:
                continue
            price = _num(parts[1])
            volume = _num(parts[2])
            if price is None or volume is None:
                continue
            cumulative += volume
            out.append(
                {
                    "time": f"{day} {parts[0]}",
                    "price": price,
                    "trade_volume": volume,
                    "volume": cumulative,
                    "bs": str(parts[4]).strip(),
                    "source_host": host,
                }
            )
        if not out:
            raise EastmoneyUnavailable(
                f"{symbol} details 解析后无有效行", reason="invalid_rows"
            )
        return out


def _num(value: Any) -> float | None:
    try:
        parsed = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return parsed


def _wan(value: Any) -> float | None:
    """元 → 万元（镜像列口径）。"""
    parsed = _num(value)
    return None if parsed is None else parsed / 1e4


def _iso_day(trade_date: str) -> str:
    raw = str(trade_date or "").strip().replace("/", "-")
    digits = raw.replace("-", "")
    if len(digits) >= 8 and digits[:8].isdigit():
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return raw


_client: EastmoneyQuoteClient | None = None
_client_lock = threading.Lock()


def get_eastmoney_quote_client() -> EastmoneyQuoteClient:
    """进程级单例：共享连接池与限速桶，避免各 provider 各自打满上游。"""
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = EastmoneyQuoteClient()
    return _client
