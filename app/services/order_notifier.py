"""订单委托消息推送（Bark）。

面向跟单订阅者：模拟盘每产生一笔买入/卖出委托（含无法委托等异常终态），
向订阅者的 iOS Bark 通道推送一条通知，使跟随者无需打开工作台逐条翻看
交易记录即可同步跟单动作。

消息格式约定（跟单者视角，锁定屏一瞥可读）：

- 标题：``买入 {股票名称} [{股票代码}]``；异常终态为 ``买入失败 ...``
- 正文按行给出 委托价×数量 / 策略 / 组合 / 盈亏（卖出）/ 状态

设计约束：

- 纯旁路：配置缺失、名称查询失败、HTTP 异常、线程创建失败一律只记
  warning，绝不影响下单 / 落库 / 对账主链路，也绝不向调用方抛异常；
- 快照前置：``OrderNotice`` 由调用方在 commit **前**构建（``SessionLocal``
  为 ``expire_on_commit=True``，提交后读 ORM 属性会回源 DB）；本模块的
  发送线程只做名称查询与 HTTP 推送，不接触 ORM / DB；
- 仅通知已持久化的订单事件：不落库的中间失败（如卖单取不到价格，会随
  reconciler 重试周期反复出现）不推送，避免重复通知风暴；
- 未知状态 fail-closed：正常委托走状态白名单（``_NORMAL_STATUSES``），
  白名单外的一切状态（含 bridge 未识别的 ``unknown_*``）一律按失败推送，
  文案展示"状态未知（原始值）"；
- 外部 detail/reason 走 ``paper_trading_helpers.extract_rejection_detail_text``
  唯一口径（非空 rejection_reason → submission_error → raw_error_message，
  确定性字符串化），与工作台 API 完全同源，避免数字拒单码/dict 错误体
  在切片处抛 TypeError 或两条出口文本漂移；
- 独立模块：不经由 PaperTradingService facade，避免触碰 sub-service
  分层契约（``tests/test_paper_service_layering.py``）。
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any

import requests

from app.core.config import settings
from app.domain.strategies.registry import get_registry
from app.services.data.tencent_realtime_provider import TencentRealtimeProvider
from app.services.paper_trading_helpers import extract_rejection_detail_text

logger = logging.getLogger(__name__)

# 正常状态白名单（fail-closed）：仅这些明确"委托有效/在途"的状态按正常推送；
# 白名单之外的一切（bridge 未识别的 unknown_* / unknown、本地 price_rejected、
# rejected、cancelled 系等）一律按失败推送（timeSensitive），防止 bridge 新增
# 状态码时跟单者把无效委托当有效委托跟单。白名单与成交态及
# paper_trading_helpers._OPEN_BUY_ORDER_STATUSES 的非 uncertain 部分对齐；
# submission_unknown / pending_cancel 虽被 reconciler 视为在途，但对跟单者
# 分别意味着"委托是否存在未知"/"正在撤单"，必须 fail-closed。
_NORMAL_STATUSES = frozenset(
    {
        "submitted",
        "filled",
        "partially_filled",
        "pending",
        "pending_new",
        "pending_trigger",
        "triggered",
    }
)

# 跟单者可读的委托状态文案；白名单外未知状态展示"状态未知（原始值）"
_STATUS_LABELS = {
    "submitted": "已提交",
    "filled": "已成交",
    "partially_filled": "部分成交",
    "pending": "已受理",
    "pending_new": "待报",
    "pending_trigger": "待触发",
    "triggered": "已触发",
    "pending_cancel": "撤单处理中",
    "rejected": "券商拒绝",
    "bridge_error": "提交异常",
    "submission_unknown": "提交结果未知",
    "price_rejected": "触发涨跌停限制，无法委托",
    "cancelled": "已撤单",
    "partially_cancelled": "部分撤单",
    "expired": "已过期失效",
    "suspended": "委托挂起",
}

_DIRECTION_VERBS = {"buy": "买入", "sell": "卖出"}

_STATUS_DETAIL_MAX_CHARS = 60


@dataclass(frozen=True)
class OrderNotice:
    """一笔委托的只读消息快照（在委托线程内构建，可安全跨线程传递）。"""

    direction: str
    symbol: str
    order_status: str
    quantity: int | None = None
    price: float | None = None
    filled_quantity: int | None = None
    filled_price: float | None = None
    status_detail: str | None = None
    strategy_code: str | None = None
    retry_attempt: int = 0
    net_pnl: float | None = None
    session_label: str | None = None

    @classmethod
    def from_trade(
        cls,
        trade: Any,
        *,
        session_label: str | None = None,
        retry_attempt: int = 0,
    ) -> OrderNotice:
        """从已落库的 PaperTrade 构建消息快照（仅读已加载列属性）。"""
        extra = trade.extra if isinstance(trade.extra, dict) else {}
        return cls(
            direction=str(trade.direction),
            symbol=str(trade.symbol),
            order_status=str(trade.order_status),
            quantity=trade.quantity,
            price=trade.submitted_price,
            filled_quantity=trade.filled_quantity or None,
            filled_price=trade.filled_price,
            # 拒单详情走 paper_trading_helpers 唯一口径（与工作台 API 同源）
            status_detail=extract_rejection_detail_text(extra),
            strategy_code=trade.trigger_strategy_code,
            retry_attempt=retry_attempt,
            net_pnl=trade.net_pnl,
            session_label=session_label,
        )


# ---- 股票名称查询（进程内缓存；腾讯行情 provider 自带失败冷却） ----------

_NAME_CACHE: dict[str, str] = {}
_name_provider: TencentRealtimeProvider | None = None
_name_provider_lock = threading.Lock()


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


def _get_name_provider() -> TencentRealtimeProvider:
    global _name_provider
    with _name_provider_lock:
        if _name_provider is None:
            _name_provider = TencentRealtimeProvider()
        return _name_provider


def _lookup_stock_name(symbol: str) -> str | None:
    code = _normalize_symbol_6(symbol)
    cached = _NAME_CACHE.get(code)
    if cached:
        return cached
    try:
        payload = _get_name_provider().batch_get_quote_snapshots([code]).get(code)
    except Exception:
        logger.debug(
            "order notify stock name lookup failed: symbol=%s",
            symbol,
            exc_info=True,
        )
        return None
    name = str((payload or {}).get("name") or "").strip() or None
    if name:
        _NAME_CACHE[code] = name
    return name


def _strategy_display_name(code: str | None) -> str | None:
    if not code:
        return None
    try:
        meta = get_registry().get_meta(code)
    except Exception:  # noqa: BLE001 — 策略名回退失败不得拖垮推送
        return code
    if meta is None:
        return code
    return meta.name or code


# ---- 消息组装 ------------------------------------------------------------


def _compose(notice: OrderNotice, stock_name: str | None) -> tuple[str, str, str]:
    """返回 (title, body, bark_level)。"""
    verb = _DIRECTION_VERBS.get(notice.direction, notice.direction)
    is_anomaly = notice.order_status not in _NORMAL_STATUSES
    name_part = f"{stock_name} " if stock_name else ""
    display_code = _normalize_symbol_6(notice.symbol)
    title = f"{verb}{'失败' if is_anomaly else ''} {name_part}[{display_code}]"

    lines: list[str] = []
    if notice.price and notice.quantity:
        lines.append(f"委托价 {notice.price:.2f} × {notice.quantity} 股")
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

    strategy_name = _strategy_display_name(notice.strategy_code)
    if strategy_name:
        lines.append(f"策略：{strategy_name}")
    if notice.session_label:
        lines.append(f"组合：{notice.session_label}")
    if notice.net_pnl is not None:
        lines.append(f"本笔盈亏 {notice.net_pnl:+.2f} 元")

    status_label = _STATUS_LABELS.get(notice.order_status)
    if status_label is None:
        status_label = f"状态未知（{notice.order_status}）"
    status_line = f"状态：{status_label}"
    if notice.retry_attempt > 0:
        status_line += f"（第 {notice.retry_attempt} 次重试）"
    lines.append(status_line)
    if is_anomaly and notice.status_detail:
        # 防御性转换：绕过 from_trade 直构 OrderNotice 时 detail 仍可能非字符串
        detail_text = str(notice.status_detail)
        lines.append(f"备注：{detail_text[:_STATUS_DETAIL_MAX_CHARS]}")

    body = "\n".join(lines)
    level = "timeSensitive" if is_anomaly else "active"
    return title, body, level


# ---- 推送发送 ------------------------------------------------------------

_missing_key_warned = False


def _deliver(title: str, body: str, level: str) -> bool:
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
        stock_name = _lookup_stock_name(notice.symbol)
        title, body, level = _compose(notice, stock_name)
        if _deliver(title, body, level):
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
    ORM 属性会回源 DB）。未启用或未配置 device key 时直接 no-op。
    """
    global _missing_key_warned
    if not settings.order_notify_enabled:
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
