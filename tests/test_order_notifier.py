"""订单委托消息推送（Bark）单元测试。

推送定位为实盘操作提醒（非系统监控）：仅"实际执行的可跟随委托"产生推送，
正文只含行动参数与市场参考，不暴露系统内部口径。

覆盖：
1. 发送门（fail-closed = 沉默）：可跟随白名单状态才产生推送；拒单/撤单/
   失效/未知状态零推送且不抛异常；
2. 消息组装：标题 / 委托行 / 部分成交行（含均价缺失降级）/ 现价与当日
   涨跌幅行；不得出现策略/组合/状态等系统内部口径；
3. 行情快照缓存：同一 symbol 在 TTL 内仅回源一次、TTL 过期后回源最新行情，
   故障返回 None；
4. 发送（``_deliver``）：Bark /push JSON 契约、明确返回送达结果、
   仅成功时记录 sent 日志；
5. 入口健壮性：未启用 no-op、未配置 device key no-op、线程创建失败不抛；
6. 下单挂钩集成：accepted / partially_cancelled 推送且正文含成交数量；
   券商拒单（数字码）/ bridge unknown_17 / cancelled 静默；
7. 拒单详情唯一口径：``extract_rejection_detail_text`` 直测 +
   持久化后 ``list_trades()`` DTO 一致性（API 侧；Bark 快照不承载详情）。
"""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock

import pytest

from app.core.config import settings
from app.db.models import PaperTrade
from app.services import order_notifier
from app.services.order_notifier import OrderNotice, notify_order_placed
from app.services.paper_trading_helpers import extract_rejection_detail_text
from app.services.paper_trading_orders import OrderPlacementService


def _make_notice(**overrides) -> OrderNotice:
    base: dict = {
        "direction": "buy",
        "symbol": "600519",
        "order_status": "submitted",
        "quantity": 100,
        "price": 1520.0,
    }
    base.update(overrides)
    return OrderNotice(**base)


def _quote(name="贵州茅台", last=1518.20, prev=1500.0):
    return {"name": name, "last_price": last, "prev_close": prev}


# ---------------------------------------------------------------------------
# 发送门（fail-closed = 沉默）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [
        "submitted",
        "filled",
        "partially_filled",
        "pending",
        "pending_new",
        "pending_trigger",
        "triggered",
        "partially_cancelled",
    ],
)
def test_actionable_statuses_are_pushed(monkeypatch, status):
    """白名单内的明确有效/在途状态产生推送。"""
    monkeypatch.setattr(settings, "order_notify_enabled", True)
    monkeypatch.setattr(settings, "order_notify_bark_device_key", "test-key-1")

    def _no_thread(*args, **kwargs):
        raise AssertionError("可跟随状态应创建发送线程")

    monkeypatch.setattr(order_notifier.threading, "Thread", _no_thread)
    notify_order_placed(_make_notice(order_status=status))


@pytest.mark.parametrize(
    "status",
    [
        "rejected",
        "bridge_error",
        "submission_unknown",
        "price_rejected",
        "cancelled",
        "expired",
        "suspended",
        "pending_cancel",
        "unknown",
        "unknown_17",
    ],
)
def test_non_actionable_statuses_are_silent(monkeypatch, status):
    """白名单外一切状态静默跳过：未发生/不确定的动作不提醒跟单者。"""
    monkeypatch.setattr(settings, "order_notify_enabled", True)
    monkeypatch.setattr(settings, "order_notify_bark_device_key", "test-key-1")

    def _no_thread(*args, **kwargs):
        raise AssertionError("非可跟随状态不应创建发送线程")

    monkeypatch.setattr(order_notifier.threading, "Thread", _no_thread)
    notify_order_placed(_make_notice(order_status=status))  # 不抛即通过


# ---------------------------------------------------------------------------
# 消息组装
# ---------------------------------------------------------------------------


def test_compose_buy_happy_path_with_market_reference():
    title, body = order_notifier._compose(_make_notice(), quote=_quote())
    assert title == "买入 贵州茅台 [600519]"
    assert "委托 1520.00 × 100 股" in body
    assert "现价 1518.20 · 今日 +1.21%" in body
    # 系统内部口径不得出现
    assert "策略" not in body
    assert "组合" not in body
    assert "状态" not in body


def test_compose_without_quote_omits_market_line():
    _, body = order_notifier._compose(_make_notice(), quote=None)
    assert "委托 1520.00 × 100 股" in body
    assert "现价" not in body
    assert "今日" not in body


def test_compose_quote_without_prev_close_degrades():
    _, body = order_notifier._compose(_make_notice(), quote=_quote(prev=None))
    assert "现价 1518.20" in body
    assert "今日" not in body


def test_compose_sell_title():
    title, _ = order_notifier._compose(
        _make_notice(direction="sell"), quote=_quote(name="浦发银行")
    )
    assert title == "卖出 浦发银行 [600519]"


def test_compose_partial_fill_with_price():
    _, body = order_notifier._compose(
        _make_notice(
            order_status="partially_cancelled",
            filled_price=10.50,
            filled_quantity=40,
        ),
        quote=_quote(),
    )
    assert "委托 1520.00 × 100 股" in body
    assert "成交 10.50 × 40 股" in body


def test_compose_partial_fill_without_avg_price_keeps_quantity_visible():
    """均价缺失不得吞掉成交数量（bridge partially_cancelled 常见形态）。"""
    _, body = order_notifier._compose(
        _make_notice(
            order_status="partially_cancelled",
            filled_price=None,
            filled_quantity=40,
        ),
        quote=_quote(),
    )
    assert "委托 1520.00 × 100 股" in body
    assert "已成交 40 股（成交均价暂缺）" in body


def test_compose_symbol_normalized_to_6_digits():
    title, _ = order_notifier._compose(
        _make_notice(symbol="SHSE.600000"), quote=_quote(name="浦发银行")
    )
    assert title == "买入 浦发银行 [600000]"


def test_compose_without_stock_name_falls_back_to_symbol():
    title, _ = order_notifier._compose(_make_notice(), quote=_quote(name=""))
    assert title == "买入 [600519]"


# ---------------------------------------------------------------------------
# 行情快照缓存
# ---------------------------------------------------------------------------


def test_lookup_quote_caches_per_symbol(monkeypatch):
    calls = []

    class _FakeProvider:
        def batch_get_quote_snapshots(self, symbols):
            calls.extend(symbols)
            return {
                symbols[0]: {
                    "name": "浦发银行",
                    "last_price": 10.0,
                    "prev_close": 9.9,
                }
            }

    monkeypatch.setattr(order_notifier, "_get_quote_provider", lambda: _FakeProvider())
    order_notifier._QUOTE_CACHE.clear()
    order_notifier._QUOTE_CACHE_FETCHED_AT.clear()

    first = order_notifier._lookup_quote("600000")
    assert first["name"] == "浦发银行"
    assert order_notifier._lookup_quote("SHSE.600000") is first
    assert order_notifier._lookup_quote("600000.SH") is first
    assert calls == ["600000"]


def test_lookup_quote_refetches_after_ttl_expiry(monkeypatch):
    """TTL 过期后必须回源拿最新行情，不得继续展示过期快照（裁决 8）。"""
    state = {"calls": [], "counter": 0}

    class _FakeProvider:
        def batch_get_quote_snapshots(self, symbols):
            state["calls"].extend(symbols)
            state["counter"] += 1
            return {
                symbols[0]: {
                    "name": "浦发银行",
                    "last_price": 10.0 + state["counter"],
                    "prev_close": 9.9,
                }
            }

    monkeypatch.setattr(order_notifier, "_get_quote_provider", lambda: _FakeProvider())
    order_notifier._QUOTE_CACHE.clear()
    order_notifier._QUOTE_CACHE_FETCHED_AT.clear()

    first = order_notifier._lookup_quote("600000")
    assert first["last_price"] == 11.0
    # TTL 内命中缓存：同一对象、不新增请求
    assert order_notifier._lookup_quote("600000") is first
    assert state["calls"] == ["600000"]

    # 模拟 TTL 过期（把缓存时间戳拨到 TTL 之前）：必须回源拿新数据
    order_notifier._QUOTE_CACHE_FETCHED_AT["600000"] = (
        time.monotonic() - order_notifier._QUOTE_CACHE_TTL_SECONDS - 1.0
    )
    second = order_notifier._lookup_quote("600000")
    assert second is not first
    assert second["last_price"] == 12.0
    assert state["calls"] == ["600000", "600000"]


def test_lookup_quote_failure_returns_none(monkeypatch):
    class _BrokenProvider:
        def batch_get_quote_snapshots(self, symbols):
            raise RuntimeError("upstream down")

    monkeypatch.setattr(
        order_notifier, "_get_quote_provider", lambda: _BrokenProvider()
    )
    order_notifier._QUOTE_CACHE.clear()
    order_notifier._QUOTE_CACHE_FETCHED_AT.clear()
    assert order_notifier._lookup_quote("600000") is None


def test_lookup_quote_empty_payload_returns_none(monkeypatch):
    class _EmptyProvider:
        def batch_get_quote_snapshots(self, symbols):
            return {}

    monkeypatch.setattr(order_notifier, "_get_quote_provider", lambda: _EmptyProvider())
    order_notifier._QUOTE_CACHE.clear()
    order_notifier._QUOTE_CACHE_FETCHED_AT.clear()
    assert order_notifier._lookup_quote("600000") is None


# ---------------------------------------------------------------------------
# 发送
# ---------------------------------------------------------------------------


def test_deliver_posts_bark_push_json(monkeypatch):
    captured = {}

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"code": 200, "message": "success"}

    def _fake_post(url, json=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        captured["timeout"] = timeout
        return _Resp()

    monkeypatch.setattr(order_notifier.requests, "post", _fake_post)
    monkeypatch.setattr(settings, "order_notify_bark_device_key", "test-key-1")

    assert order_notifier._deliver("标题", "正文") is True

    assert captured["url"] == "https://api.day.app/push"
    assert captured["json"]["device_key"] == "test-key-1"
    assert captured["json"]["title"] == "标题"
    assert captured["json"]["body"] == "正文"
    assert captured["json"]["level"] == "active"
    assert captured["json"]["group"] == settings.order_notify_group


def test_deliver_returns_explicit_delivery_result(monkeypatch):
    """_deliver 必须返回明确的送达结果，供调用方区分成功/失败。"""

    class _OkResp:
        status_code = 200
        text = ""

        def json(self):
            return {"code": 200, "message": "success"}

    class _HttpErrResp:
        status_code = 500
        text = "server error"

        def json(self):  # pragma: no cover - 不应被调用
            raise AssertionError("non-200 不应解析 json")

    class _BizErrResp:
        status_code = 200
        text = ""

        def json(self):
            return {"code": 400, "message": "bad device key"}

    def _post_with(resp):
        return lambda *args, **kwargs: resp

    monkeypatch.setattr(order_notifier.requests, "post", _post_with(_OkResp()))
    assert order_notifier._deliver("t", "b") is True

    monkeypatch.setattr(order_notifier.requests, "post", _post_with(_HttpErrResp()))
    assert order_notifier._deliver("t", "b") is False

    monkeypatch.setattr(order_notifier.requests, "post", _post_with(_BizErrResp()))
    assert order_notifier._deliver("t", "b") is False


def test_deliver_notice_logs_sent_only_on_success(monkeypatch, caplog):
    """发送失败时不得出现 sent 日志，避免运维证据自相矛盾。"""
    monkeypatch.setattr(order_notifier, "_lookup_quote", lambda s: None)

    def _fail_deliver(title, body, level="active"):
        return False

    def _ok_deliver(title, body, level="active"):
        return True

    with caplog.at_level("INFO", logger="app.services.order_notifier"):
        monkeypatch.setattr(order_notifier, "_deliver", _fail_deliver)
        order_notifier._deliver_notice(_make_notice())
        assert not any("order notify sent" in r.message for r in caplog.records)
        assert any("order notify not delivered" in r.message for r in caplog.records)

        caplog.clear()
        monkeypatch.setattr(order_notifier, "_deliver", _ok_deliver)
        order_notifier._deliver_notice(_make_notice())
        assert any("order notify sent" in r.message for r in caplog.records)


def test_deliver_notice_swallows_all_exceptions(monkeypatch):
    monkeypatch.setattr(order_notifier, "_lookup_quote", lambda s: None)
    monkeypatch.setattr(
        order_notifier,
        "_compose",
        lambda notice, quote: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    order_notifier._deliver_notice(_make_notice())  # 不抛即通过


# ---------------------------------------------------------------------------
# 入口健壮性
# ---------------------------------------------------------------------------


def test_notify_disabled_is_noop(monkeypatch):
    monkeypatch.setattr(settings, "order_notify_enabled", False)

    def _no_thread(*args, **kwargs):
        raise AssertionError("未启用时不应创建线程")

    monkeypatch.setattr(order_notifier.threading, "Thread", _no_thread)
    notify_order_placed(_make_notice())


def test_notify_without_device_key_is_noop(monkeypatch):
    monkeypatch.setattr(settings, "order_notify_enabled", True)
    monkeypatch.setattr(settings, "order_notify_bark_device_key", None)
    monkeypatch.setattr(order_notifier, "_missing_key_warned", False)

    def _no_thread(*args, **kwargs):
        raise AssertionError("未配置 device key 时不应创建线程")

    monkeypatch.setattr(order_notifier.threading, "Thread", _no_thread)
    notify_order_placed(_make_notice())


def test_notify_enabled_delivers_in_background_thread(monkeypatch):
    delivered = threading.Event()
    captured = {}

    monkeypatch.setattr(settings, "order_notify_enabled", True)
    monkeypatch.setattr(settings, "order_notify_bark_device_key", "test-key-1")
    monkeypatch.setattr(order_notifier, "_lookup_quote", lambda s: _quote())

    def _fake_deliver(title, body, level="active"):
        captured.update({"title": title, "body": body, "level": level})
        delivered.set()
        return True

    monkeypatch.setattr(order_notifier, "_deliver", _fake_deliver)

    notify_order_placed(_make_notice())
    assert delivered.wait(timeout=5)
    assert captured["title"] == "买入 贵州茅台 [600519]"


def test_notify_thread_spawn_failure_is_swallowed(monkeypatch):
    """线程资源耗尽时不得向下单调用方抛异常（订单此刻已落库）。"""
    monkeypatch.setattr(settings, "order_notify_enabled", True)
    monkeypatch.setattr(settings, "order_notify_bark_device_key", "test-key-1")

    def _no_thread(*args, **kwargs):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(order_notifier.threading, "Thread", _no_thread)
    notify_order_placed(_make_notice())  # 不抛即通过


# ---------------------------------------------------------------------------
# OrderNotice.from_trade
# ---------------------------------------------------------------------------


def test_from_trade_maps_action_fields_only():
    """快照只承载行动参数；extra 中的系统口径（拒单原因等）不进入消息。"""
    trade = MagicMock()
    trade.direction = "sell"
    trade.symbol = "SHSE.600000"
    trade.order_status = "partially_cancelled"
    trade.quantity = 200
    trade.submitted_price = 10.5
    trade.filled_quantity = 80
    trade.filled_price = 10.48
    trade.extra = {"rejection_reason": 2, "submission_error": {"boom": 1}}

    notice = OrderNotice.from_trade(trade)

    assert notice.direction == "sell"
    assert notice.symbol == "SHSE.600000"
    assert notice.order_status == "partially_cancelled"
    assert notice.quantity == 200
    assert notice.price == 10.5
    assert notice.filled_quantity == 80
    assert notice.filled_price == 10.48
    assert not hasattr(notice, "status_detail")
    assert not hasattr(notice, "strategy_code")
    assert not hasattr(notice, "session_label")


def test_from_trade_tolerates_zero_fill_and_none_price():
    trade = MagicMock()
    trade.direction = "buy"
    trade.symbol = "600000"
    trade.order_status = "submitted"
    trade.quantity = 100
    trade.submitted_price = 10.5
    trade.filled_quantity = 0
    trade.filled_price = None
    trade.extra = None

    notice = OrderNotice.from_trade(trade)
    assert notice.filled_quantity is None
    assert notice.filled_price is None


# ---------------------------------------------------------------------------
# 下单挂钩集成（stub facade，同 test_paper_trading_retry 模式）
# ---------------------------------------------------------------------------


class _StubFacade:
    def __init__(self, db):
        self.db = db
        self.bridge = MagicMock()
        self.provider = MagicMock()
        self.attribution = MagicMock()
        self.reconciler = MagicMock()


def _accepted_bridge_resp(**overrides):
    resp = {
        "submission_status": "accepted",
        "order_status": "submitted",
        "provider_order_id": "GM-1",
        "filled_quantity": 0,
    }
    resp.update(overrides)
    return resp


@pytest.fixture()
def notify_capture(monkeypatch):
    """启用推送并捕获线程内投递的消息，返回 (event, captured dict)。"""
    delivered = threading.Event()
    captured = {}

    monkeypatch.setattr(settings, "order_notify_enabled", True)
    monkeypatch.setattr(settings, "order_notify_bark_device_key", "test-key-1")
    monkeypatch.setattr(
        order_notifier, "_lookup_quote", lambda s: _quote(name="浦发银行")
    )

    def _fake_deliver(title, body, level="active"):
        captured.update({"title": title, "body": body, "level": level})
        delivered.set()
        return True

    monkeypatch.setattr(order_notifier, "_deliver", _fake_deliver)
    return delivered, captured


def test_place_buy_order_notifies_on_accepted(
    in_memory_db, make_session, notify_capture
):
    delivered, captured = notify_capture
    facade = _StubFacade(in_memory_db)
    facade.orders = OrderPlacementService(facade)
    facade.bridge.place_order.return_value = _accepted_bridge_resp()

    s = make_session()
    trade = facade.orders.place_buy_order(
        session=s,
        symbol="SHSE.600000",
        quantity=100,
        price=10.50,
        trade_date="2026-05-07",
        trigger_code="tail_execution_continuation",
        prev_close=10.0,
    )
    assert trade is not None

    assert delivered.wait(timeout=5)
    assert captured["title"] == "买入 浦发银行 [600000]"
    assert "委托 10.50 × 100 股" in captured["body"]
    assert "策略" not in captured["body"]
    assert "组合" not in captured["body"]
    assert "状态" not in captured["body"]


def test_place_buy_order_partially_cancelled_without_avg_price_shows_fill(
    in_memory_db, make_session, notify_capture
):
    """bridge accepted + partially_cancelled + 成交 40 股 + 均价暂缺。

    持久化值与 Bark 正文都必须包含实际成交数量——跟单者要据此判断跟多少。
    """
    delivered, captured = notify_capture
    facade = _StubFacade(in_memory_db)
    facade.orders = OrderPlacementService(facade)
    facade.bridge.place_order.return_value = _accepted_bridge_resp(
        order_status="partially_cancelled", filled_quantity=40
    )

    s = make_session()
    trade = facade.orders.place_buy_order(
        session=s,
        symbol="SHSE.600000",
        quantity=100,
        price=10.50,
        trade_date="2026-05-07",
        trigger_code="tail_execution_continuation",
        prev_close=10.0,
    )
    assert trade is not None
    assert trade.order_status == "partially_cancelled"
    assert trade.filled_quantity == 40
    assert trade.filled_price is None

    assert delivered.wait(timeout=5)
    assert captured["title"] == "买入 浦发银行 [600000]"
    assert "委托 10.50 × 100 股" in captured["body"]
    assert "已成交 40 股（成交均价暂缺）" in captured["body"]


def test_place_buy_order_broker_rejected_is_silent(
    in_memory_db, make_session, notify_capture
):
    """券商拒单（数字拒单码 2=资金不足）不推送：跟单者无需跟随未发生的动作。"""
    delivered, _captured = notify_capture
    facade = _StubFacade(in_memory_db)
    facade.orders = OrderPlacementService(facade)
    facade.bridge.place_order.return_value = {
        "submission_status": "broker_rejected",
        "order_status": "rejected",
        "provider_order_id": "GM-1",
        "filled_quantity": 0,
        "error": None,
        "ord_rej_reason_detail": None,
        "ord_rej_reason": 2,
    }

    s = make_session()
    trade = facade.orders.place_buy_order(
        session=s,
        symbol="SHSE.600000",
        quantity=100,
        price=10.50,
        trade_date="2026-05-07",
        trigger_code="tail_execution_continuation",
        prev_close=10.0,
    )
    assert trade is not None
    assert trade.order_status == "rejected"
    assert trade.extra["rejection_reason"] == 2

    assert not delivered.wait(timeout=0.5)


def test_place_buy_order_unknown_bridge_status_is_silent(
    in_memory_db, make_session, notify_capture
):
    """bridge accepted 但状态码未识别（unknown_17）必须沉默：不诱导跟单。"""
    delivered, _captured = notify_capture
    facade = _StubFacade(in_memory_db)
    facade.orders = OrderPlacementService(facade)
    facade.bridge.place_order.return_value = _accepted_bridge_resp(
        order_status="unknown_17"
    )

    s = make_session()
    trade = facade.orders.place_buy_order(
        session=s,
        symbol="SHSE.600000",
        quantity=100,
        price=10.50,
        trade_date="2026-05-07",
        trigger_code="tail_execution_continuation",
        prev_close=10.0,
    )
    assert trade is not None
    assert trade.order_status == "unknown_17"

    assert not delivered.wait(timeout=0.5)


def test_place_buy_order_cancelled_is_silent(
    in_memory_db, make_session, notify_capture
):
    """bridge 全额撤单（无成交）不推送：没有任何可跟随的动作。"""
    delivered, _captured = notify_capture
    facade = _StubFacade(in_memory_db)
    facade.orders = OrderPlacementService(facade)
    facade.bridge.place_order.return_value = _accepted_bridge_resp(
        order_status="cancelled"
    )

    s = make_session()
    trade = facade.orders.place_buy_order(
        session=s,
        symbol="SHSE.600000",
        quantity=100,
        price=10.50,
        trade_date="2026-05-07",
        trigger_code="tail_execution_continuation",
        prev_close=10.0,
    )
    assert trade is not None
    assert trade.order_status == "cancelled"

    assert not delivered.wait(timeout=0.5)


def test_place_sell_order_notifies_on_accepted(
    in_memory_db, make_session, notify_capture, monkeypatch
):
    delivered, captured = notify_capture
    facade = _StubFacade(in_memory_db)
    facade.orders = OrderPlacementService(facade)
    facade.reconciler.find_same_day_blocking_sell_trade.return_value = None
    facade.reconciler.apply_trade_pnl_if_possible.return_value = None
    facade.bridge.place_order.return_value = _accepted_bridge_resp()
    monkeypatch.setattr(
        OrderPlacementService, "get_close_price", lambda self, symbol, td: 10.5
    )

    s = make_session()
    trade = facade.orders.place_sell_order(
        session=s,
        symbol="SHSE.600000",
        quantity=100,
        trade_date="2026-05-07",
        trigger_code="dragon_tiger",
        prev_close=10.0,
    )
    assert trade is not None

    assert delivered.wait(timeout=5)
    assert captured["title"] == "卖出 浦发银行 [600000]"
    assert "委托 10.50 × 100 股" in captured["body"]


def test_place_sell_order_no_price_is_silent(
    in_memory_db, make_session, notify_capture, monkeypatch
):
    """无价跳过分支不落库且会被 reconciler 周期性重试，必须保持静默防通知风暴。"""
    delivered, _captured = notify_capture
    facade = _StubFacade(in_memory_db)
    facade.orders = OrderPlacementService(facade)
    monkeypatch.setattr(
        OrderPlacementService, "get_close_price", lambda self, symbol, td: None
    )
    monkeypatch.setattr(
        OrderPlacementService, "get_sell_fallback_price", lambda self, *a, **k: None
    )

    s = make_session()
    result = facade.orders.place_sell_order(
        session=s,
        symbol="SHSE.600000",
        quantity=100,
        trade_date="2026-05-07",
        trigger_code="tail_execution_continuation",
        prev_close=10.0,
    )
    assert result is None
    assert not delivered.wait(timeout=0.5)


# ---------------------------------------------------------------------------
# 拒单详情唯一口径（API 侧；Bark 快照已不承载详情）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        # 数字拒单码（gm ord_rej_reason 透传形态）
        ({"rejection_reason": 2}, "2"),
        # dict 型 submission_error → 确定性 JSON（非 Python repr）
        (
            {"submission_error": {"msg": "boom", "error_code": 500}},
            '{"error_code": 500, "msg": "boom"}',
        ),
        # 空字符串 rejection_reason 视为缺失，回退 submission_error
        (
            {"rejection_reason": "", "submission_error": {"msg": "boom"}},
            '{"msg": "boom"}',
        ),
        # 仅 raw_error_message（bridge 层原始错误）
        ({"raw_error_message": "timeout"}, "timeout"),
        # list 型错误体（JSON 结构全覆盖）
        ({"submission_error": ["rate", "limit"]}, '["rate", "limit"]'),
    ],
)
def test_extract_rejection_detail_text_shared_semantics(extra, expected):
    assert extract_rejection_detail_text(extra) == expected


@pytest.mark.parametrize(
    "extra",
    [
        {"rejection_reason": 2},
        {"submission_error": {"msg": "boom", "error_code": 500}},
        {"rejection_reason": "", "submission_error": {"msg": "boom"}},
        {"raw_error_message": "timeout"},
        {"submission_error": ["rate", "limit"]},
    ],
)
def test_list_trades_dto_uses_shared_rejection_detail(
    in_memory_db, make_session, extra
):
    """持久化后走真实 list_trades()：API DTO 拒单详情来自唯一共享口径。"""
    from app.api.paper_trading import list_trades

    s = make_session()
    trade = PaperTrade(
        session_id=s.id,
        symbol="SHSE.600000",
        direction="buy",
        order_status="rejected",
        quantity=100,
        extra=extra,
    )
    in_memory_db.add(trade)
    in_memory_db.commit()

    persisted = in_memory_db.query(PaperTrade).filter_by(session_id=s.id).one()
    expected = extract_rejection_detail_text(persisted.extra)

    response = list_trades(session_id=s.id, strategy_code=None, db=in_memory_db)
    assert response.total == 1
    assert response.items[0].rejection_reason == expected
    assert expected is not None
