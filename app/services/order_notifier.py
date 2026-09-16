"""订单委托消息推送（Bark）。

面向实盘跟单者：模拟盘每实际执行一笔可跟随的买入/卖出委托，向订阅者的
iOS Bark 通道推送一条操作提醒，使跟随者无需打开工作台即可同步跟单动作。

推送定位是**实盘操作提醒**，不是系统监控：

- 每条推送 = q-hunter 实际执行的一笔可跟随委托（可跟随白名单内状态才发送）；
- 券商拒单、涨跌停拒绝、bridge 异常、已撤/已失效、状态未知等"未发生的
  动作"一律不推送（fail-closed = 沉默），系统侧可见性由日志与工作台承担；
- 正文只保留跟单决策所需信息：委托价×数量、部分成交数量、现价与当日
  涨跌幅（追高风险参考）；策略/组合/系统状态/盈亏等内部口径一律不出现。

消息格式：

- 标题：``买入 {股票名称} [{6位代码}]``
- 正文：``委托 1520.00 × 100 股``；部分成交另起 ``成交 10.50 × 40 股``
  或 ``已成交 40 股（成交均价暂缺）``；``现价 1518.20 · 今日 +0.85%``
  （行情可得时）。

设计约束：

- 纯旁路：配置缺失、行情查询失败、HTTP 异常、线程创建失败一律只记
  warning，绝不影响下单 / 落库 / 对账主链路，也绝不向调用方抛异常；
- 快照前置：``OrderNotice`` 由调用方在 commit **前**构建（``SessionLocal``
  为 ``expire_on_commit=True``，提交后读 ORM 属性会回源 DB）；本模块的
  发送线程只做行情查询与 HTTP 推送，不接触 ORM / DB；
- 仅通知已持久化的订单事件：不落库的中间失败（如卖单取不到价格，会随
  reconciler 重试周期反复出现）不推送，避免重复通知风暴；
- 发送门 fail-closed：只有 ``_ACTIONABLE_STATUSES`` 白名单内的明确
  "委托有效/在途"状态才推送；bridge 未识别状态（``unknown_*``）等一切
  白名单外状态静默跳过，绝不诱导跟单者执行不确定存在的动作；
- 独立模块：不经由 PaperTradingService facade，避免触碰 sub-service
  分层契约（``tests/test_paper_service_layering.py``）。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

import requests

from app.core.config import settings
from app.services.data.tencent_realtime_provider import TencentRealtimeProvider

logger = logging.getLogger(__name__)

# 可跟随状态白名单（发送门，fail-closed = 沉默）：仅这些明确"委托有效/在途"
# 的状态值得跟单者执行动作。bridge 未识别的 unknown_*、券商拒单、bridge
# 异常、涨跌停拒绝、已撤/已失效/挂起/撤单处理中一律不推送——它们对跟单者
# 是"没有发生的动作"。partially_cancelled 必有成交（bridge 语义：filled>0
# 才判 partially_cancelled），属于可跟随的部分成交。白名单与成交态及
# paper_trading_helpers._OPEN_BUY_ORDER_STATUSES 的非 uncertain 部分对齐；
# submission_unknown 虽被 reconciler 视为在途，但委托是否存在未知，必须沉默。
_ACTIONABLE_STATUSES = frozenset(
    {
        "submitted",
        "filled",
        "partially_filled",
        "pending",
        "pending_new",
        "pending_trigger",
        "triggered",
        "partially_cancelled",
    }
)

_DIRECTION_VERBS = {"buy": "买入", "sell": "卖出"}


@dataclass(frozen=True)
class OrderNotice:
    """一笔委托的只读消息快照（在委托线程内 commit 前构建，可安全跨线程传递）。"""

    direction: str
    symbol: str
    order_status: str
    quantity: int | None = None
    price: float | None = None
    filled_quantity: int | None = None
    filled_price: float | None = None

    @classmethod
    def from_trade(cls, trade: Any) -> OrderNotice:
        """从已落库的 PaperTrade 构建消息快照（仅读已加载列属性）。"""
        return cls(
            direction=str(trade.direction),
            symbol=str(trade.symbol),
            order_status=str(trade.order_status),
            quantity=trade.quantity,
            price=trade.submitted_price,
            filled_quantity=trade.filled_quantity or None,
            filled_price=trade.filled_price,
        )


# ---- 行情快照查询（名称/现价/昨收；进程内短 TTL 缓存；腾讯 provider 自带失败冷却） ----

_QUOTE_CACHE: dict[str, dict[str, Any]] = {}
_QUOTE_CACHE_FETCHED_AT: dict[str, float] = {}
# 现价/涨跌幅是给跟单者的追高风险参考，缓存过久会展示过期行情误导判断
# （见 design: order-notify-bark-design-20260829.md 裁决 8）。同一委托批次
# 内并发推送仍命中同一快照，跨 30 秒必然回源拿最新价。
_QUOTE_CACHE_TTL_SECONDS: float = 30.0
_quote_provider: TencentRealtimeProvider | None = None
_quote_provider_lock = threading.Lock()


def _normalize_symbol_6(symbol: str) -> str:
    """归一化为 6 位代码。

    兼容三种来源格式：gm 前缀 ``SHSE.600519``、后缀 ``600519.SH``、
    裸代码/交易所粘着 ``600519`` / ``SH600519``。
    """
    s = str(symbol).strip().upper()
    if "." in s:
        left, _, right = s.partition(".")
        s = right if right[:6].isdigit() else left
    if s.startswith(("SH", "SZ", "BJ")):
        s = s[2:]
    return s[-6:].zfill(6)


def _get_quote_provider() -> TencentRealtimeProvider:
    global _quote_provider
    with _quote_provider_lock:
        if _quote_provider is None:
            _quote_provider = TencentRealtimeProvider()
        return _quote_provider


def _lookup_quote(symbol: str) -> dict[str, Any] | None:
    """查行情快照（name / last_price / prev_close）；失败或无数据返回 None。

    进程内缓存带 TTL（``_QUOTE_CACHE_TTL_SECONDS``）：TTL 内命中返回同一
    快照，过期或被清空时回源腾讯行情并更新缓存。
    """
    code = _normalize_symbol_6(symbol)
    cached_at = _QUOTE_CACHE_FETCHED_AT.get(code)
    if cached_at is not None:
        if time.monotonic() - cached_at < _QUOTE_CACHE_TTL_SECONDS:
            cached = _QUOTE_CACHE.get(code)
            if cached is not None:
                return cached
        # TTL 过期：丢弃陈旧条目，走回源
        _QUOTE_CACHE.pop(code, None)
        _QUOTE_CACHE_FETCHED_AT.pop(code, None)
    try:
        payload = _get_quote_provider().batch_get_quote_snapshots([code]).get(code)
    except Exception:
        logger.debug(
            "order notify quote lookup failed: symbol=%s", symbol, exc_info=True
        )
        return None
    if not payload:
        return None
    _QUOTE_CACHE[code] = payload
    _QUOTE_CACHE_FETCHED_AT[code] = time.monotonic()
    return payload


# ---- 消息组装 ------------------------------------------------------------


def _format_quote_line(payload: dict[str, Any] | None) -> str | None:
    """现价参考行：``现价 1518.20 · 今日 +0.85%``；字段缺失时尽量降级。"""
    if not payload:
        return None
    last = payload.get("last_price")
    prev = payload.get("prev_close")
    parts: list[str] = []
    if last:
        parts.append(f"现价 {float(last):.2f}")
    if last and prev:
        pct = (float(last) - float(prev)) / float(prev) * 100.0
        parts.append(f"今日 {pct:+.2f}%")
    if not parts:
        return None
    return " · ".join(parts)


def _compose(notice: OrderNotice, quote: dict[str, Any] | None) -> tuple[str, str]:
    """返回 (title, body)。行情不可得时省略现价行，不影响标题。"""
    verb = _DIRECTION_VERBS.get(notice.direction, notice.direction)
    name = str((quote or {}).get("name") or "").strip()
    name_part = f"{name} " if name else ""
    display_code = _normalize_symbol_6(notice.symbol)
    title = f"{verb} {name_part}[{display_code}]"

    lines: list[str] = []
    if notice.price and notice.quantity:
        lines.append(f"委托 {notice.price:.2f} × {notice.quantity} 股")
    elif notice.quantity:
        lines.append(f"数量 {notice.quantity} 股")
    # 成交数量必须独立可读（bridge 的 partially_cancelled 可只有数量无均价，
    # 跟单者要据此判断跟多少数量）；均价缺失只降级标注，不得吞掉数量。
    if notice.filled_quantity:
        if notice.filled_price:
            lines.append(
                f"成交 {notice.filled_price:.2f} × {notice.filled_quantity} 股"
            )
        else:
            lines.append(f"已成交 {notice.filled_quantity} 股（成交均价暂缺）")
    quote_line = _format_quote_line(quote)
    if quote_line:
        lines.append(quote_line)

    return title, "\n".join(lines)


# ---- 推送发送 ------------------------------------------------------------

_missing_key_warned = False


def _deliver(title: str, body: str, level: str = "active") -> bool:
    """推送一条 Bark 消息。返回是否成功送达（HTTP 200 且业务码 200）。"""
    server = settings.order_notify_bark_server_url.rstrip("/")
    device_key = settings.order_notify_bark_device_key
    resp = requests.post(
        f"{server}/push",
        json={
            "device_key": device_key,
            "title": title,
            "body": body,
            "level": level,
            "group": settings.order_notify_group,
        },
        timeout=settings.order_notify_timeout_seconds,
    )
    if resp.status_code != 200:
        logger.warning(
            "bark push http error: status=%s body=%s",
            resp.status_code,
            resp.text[:200],
        )
        return False
    payload = resp.json()
    if payload.get("code") != 200:
        logger.warning(
            "bark push rejected: code=%s message=%s",
            payload.get("code"),
            payload.get("message"),
        )
        return False
    return True


def _deliver_notice(notice: OrderNotice) -> None:
    try:
        quote = _lookup_quote(notice.symbol)
        title, body = _compose(notice, quote)
        if _deliver(title, body):
            logger.info("order notify sent: %s", title)
        else:
            logger.warning("order notify not delivered: %s", title)
    except Exception:
        logger.warning(
            "order notify failed (non-fatal): symbol=%s status=%s",
            notice.symbol,
            notice.order_status,
            exc_info=True,
        )


def notify_order_placed(notice: OrderNotice) -> None:
    """委托落库后的推送入口（fire-and-forget，绝不抛异常、绝不阻塞）。

    消息快照由调用方在 commit 前构建（``expire_on_commit=True`` 下提交后读
    ORM 属性会回源 DB）。未启用 / 状态不在可跟随白名单 / 未配置 device key
    时直接 no-op。
    """
    global _missing_key_warned
    if not settings.order_notify_enabled:
        return
    if notice.order_status not in _ACTIONABLE_STATUSES:
        # 发送门 fail-closed = 沉默：未发生/不确定存在的动作不提醒跟单者
        return
    if not settings.order_notify_bark_device_key:
        if not _missing_key_warned:
            _missing_key_warned = True
            logger.warning(
                "order notify enabled but ORDER_NOTIFY_BARK_DEVICE_KEY is empty; "
                "notifications skipped"
            )
        return
    try:
        threading.Thread(
            target=_deliver_notice,
            args=(notice,),
            name="order-notify",
            daemon=True,
        ).start()
    except Exception:
        # 线程资源耗尽等场景下订单已落库，绝不能把异常抛回下单调用方
        logger.warning(
            "order notify thread spawn failed (non-fatal): symbol=%s status=%s",
            notice.symbol,
            notice.order_status,
            exc_info=True,
        )


__all__ = ["OrderNotice", "notify_order_placed"]
