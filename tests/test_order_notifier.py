"""订单委托消息推送（Bark）单元测试。

覆盖：
1. 消息组装（``_compose``）：正常/异常终态标题、正文行、盈亏与重试标记、
   无股票名称回退、bridge 全部非成交终态（cancelled/expired 等）分类；
2. 发送（``_deliver``）：Bark /push JSON 契约、明确返回送达结果、
   仅成功时记录 sent 日志；
3. 名称查询缓存：同一 symbol 只回源一次；
4. 入口（``notify_order_placed``）：未启用 no-op、未配置 device key no-op、
   启用后 fire-and-forget 线程发送、线程创建失败不向调用方抛异常；
5. 下单挂钩集成：``place_buy_order`` 正常/涨跌停拒绝/桥侧已撤终态、
   ``place_sell_order`` 正常提交均产生对应通知；不落库的 no-price
   分支不推送（防 reconciler 重试周期通知风暴）。
"""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

import pytest

from app.core.config import settings
from app.db.models import PaperTrade
from app.services import order_notifier
from app.services.order_notifier import OrderNotice, notify_order_placed
from app.services.paper_trading_helpers import extract_trade_execution_outcome
from app.services.paper_trading_orders import OrderPlacementService


def _make_notice(**overrides) -> OrderNotice:
    base: dict = {
        "direction": "buy",
        "symbol": "600519",
        "order_status": "submitted",
        "quantity": 100,
        "price": 1520.0,
        "strategy_code": "tail_execution_continuation",
        "session_label": "默认组",
    }
    base.update(overrides)
    return OrderNotice(**base)


# ---------------------------------------------------------------------------
# 消息组装
# ---------------------------------------------------------------------------


def test_compose_buy_happy_path():
    title, body, level = order_notifier._compose(_make_notice(), stock_name="贵州茅台")
    assert title == "买入 贵州茅台 [600519]"
    assert "委托价 1520.00 × 100 股" in body
    assert "策略：尾盘量价延续" in body
    assert "组合：默认组" in body
    assert "状态：已提交" in body
    assert level == "active"


def test_compose_anomaly_marks_failure_and_time_sensitive():
    title, body, level = order_notifier._compose(
        _make_notice(
            order_status="rejected",
            status_detail="资金不足",
        ),
        stock_name="贵州茅台",
    )
    assert title == "买入失败 贵州茅台 [600519]"
    assert "状态：券商拒绝" in body
    assert "备注：资金不足" in body
    assert level == "timeSensitive"


def test_compose_price_rejected_status_label():
    _, body, level = order_notifier._compose(
        _make_notice(order_status="price_rejected"), stock_name=None
    )
    assert "状态：触发涨跌停限制，无法委托" in body
    assert level == "timeSensitive"


def test_compose_sell_pnl_and_retry_marker():
    title, body, _ = order_notifier._compose(
        _make_notice(
            direction="sell",
            order_status="submitted",
            net_pnl=123.456,
            retry_attempt=2,
        ),
        stock_name="贵州茅台",
    )
    assert title == "卖出 贵州茅台 [600519]"
    assert "本笔盈亏 +123.46 元" in body
    assert "状态：已提交（第 2 次重试）" in body


def test_compose_without_stock_name_falls_back_to_symbol():
    title, _, _ = order_notifier._compose(_make_notice(), stock_name=None)
    assert title == "买入 [600519]"


@pytest.mark.parametrize(
    ("status", "label"),
    [
        ("cancelled", "已撤单"),
        ("partially_cancelled", "部分撤单"),
        ("expired", "已过期失效"),
        ("suspended", "委托挂起"),
        ("pending_cancel", "撤单处理中"),
        ("unknown_17", "状态未知（unknown_17）"),
        ("unknown", "状态未知（unknown）"),
    ],
)
def test_compose_non_whitelisted_statuses_are_anomalies(status, label):
    """白名单外的一切状态必须 fail-closed：失败标题 + timeSensitive。

    覆盖 bridge 以 accepted 落库的非成交终态（cancelled 系）与未识别状态
    （``unknown_{code}``，bridge 新增状态码时自动落入），防止跟单者误跟。
    """
    title, body, level = order_notifier._compose(
        _make_notice(order_status=status), stock_name="贵州茅台"
    )
    assert title == "买入失败 贵州茅台 [600519]"
    assert f"状态：{label}" in body
    assert level == "timeSensitive"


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
    ],
)
def test_compose_whitelisted_statuses_are_normal(status):
    """仅白名单内的明确有效/在途状态按正常（active、无失败标记）推送。"""
    title, _body, level = order_notifier._compose(
        _make_notice(order_status=status), stock_name="贵州茅台"
    )
    assert title == "买入 贵州茅台 [600519]"
    assert level == "active"


def test_compose_unknown_status_fails_closed():
    """未知状态不得展示为正常委托（反转旧的黑名单 fail-open 行为）。"""
    title, body, level = order_notifier._compose(
        _make_notice(order_status="some_new_status"), stock_name=None
    )
    assert title == "买入失败 [600519]"
    assert "状态：状态未知（some_new_status）" in body
    assert level == "timeSensitive"


def test_compose_fill_with_price_and_quantity():
    """数量与均价齐全时展示完整成交行。"""
    _, body, _ = order_notifier._compose(
        _make_notice(
            order_status="partially_filled",
            filled_price=10.50,
            filled_quantity=40,
        ),
        stock_name="贵州茅台",
    )
    assert "委托价 1520.00 × 100 股" in body
    assert "成交 10.50 × 40 股" in body


def test_compose_fill_without_avg_price_keeps_quantity_visible():
    """均价缺失不得吞掉成交数量（bridge partially_cancelled 常见形态）。"""
    _, body, _ = order_notifier._compose(
        _make_notice(
            order_status="partially_cancelled",
            filled_price=None,
            filled_quantity=40,
        ),
        stock_name="贵州茅台",
    )
    assert "委托价 1520.00 × 100 股" in body
    assert "已成交 40 股（成交均价暂缺）" in body


# ---------------------------------------------------------------------------
# 发送
# ---------------------------------------------------------------------------


def test_deliver_posts_bark_push_json(monkeypatch):
    captured = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"code": 200, "message": "success"}

        text = ""

    def _fake_post(url, json=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        captured["timeout"] = timeout
        return _Resp()

    monkeypatch.setattr(order_notifier.requests, "post", _fake_post)
    monkeypatch.setattr(settings, "order_notify_bark_device_key", "test-key-1")

    order_notifier._deliver("标题", "正文", "timeSensitive")

    assert captured["url"] == "https://api.day.app/push"
    assert captured["json"]["device_key"] == "test-key-1"
    assert captured["json"]["title"] == "标题"
    assert captured["json"]["body"] == "正文"
    assert captured["json"]["level"] == "timeSensitive"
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
    assert order_notifier._deliver("t", "b", "active") is True

    monkeypatch.setattr(order_notifier.requests, "post", _post_with(_HttpErrResp()))
    assert order_notifier._deliver("t", "b", "active") is False

    monkeypatch.setattr(order_notifier.requests, "post", _post_with(_BizErrResp()))
    assert order_notifier._deliver("t", "b", "active") is False


def test_deliver_notice_logs_sent_only_on_success(monkeypatch, caplog):
    """发送失败时不得出现 sent 日志，避免运维证据自相矛盾。"""
    monkeypatch.setattr(order_notifier, "_lookup_stock_name", lambda s: None)

    def _fail_deliver(title, body, level):
        return False

    def _ok_deliver(title, body, level):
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
    monkeypatch.setattr(order_notifier, "_lookup_stock_name", lambda symbol: None)
    monkeypatch.setattr(
        order_notifier,
        "_compose",
        lambda notice, stock_name: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    order_notifier._deliver_notice(_make_notice())  # 不抛即通过


# ---------------------------------------------------------------------------
# 名称查询缓存
# ---------------------------------------------------------------------------


def test_lookup_stock_name_caches_per_symbol(monkeypatch):
    calls = []

    class _FakeProvider:
        def batch_get_quote_snapshots(self, symbols):
            calls.extend(symbols)
            return {symbols[0]: {"name": "浦发银行", "last_price": 10.0}}

    monkeypatch.setattr(order_notifier, "_get_name_provider", lambda: _FakeProvider())
    order_notifier._NAME_CACHE.clear()

    assert order_notifier._lookup_stock_name("600000") == "浦发银行"
    assert order_notifier._lookup_stock_name("SHSE.600000") == "浦发银行"
    assert order_notifier._lookup_stock_name("600000.SH") == "浦发银行"
    assert calls == ["600000"]


def test_lookup_stock_name_failure_returns_none(monkeypatch):
    class _BrokenProvider:
        def batch_get_quote_snapshots(self, symbols):
            raise RuntimeError("upstream down")

    monkeypatch.setattr(order_notifier, "_get_name_provider", lambda: _BrokenProvider())
    order_notifier._NAME_CACHE.clear()
    assert order_notifier._lookup_stock_name("600000") is None


# ---------------------------------------------------------------------------
# 入口开关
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
    monkeypatch.setattr(order_notifier, "_lookup_stock_name", lambda s: "贵州茅台")

    def _fake_deliver(title, body, level):
        captured.update({"title": title, "body": body, "level": level})
        delivered.set()
        return True

    monkeypatch.setattr(order_notifier, "_deliver", _fake_deliver)

    notify_order_placed(_make_notice())
    assert delivered.wait(timeout=5)
    assert captured["title"] == "买入 贵州茅台 [600519]"
    assert captured["level"] == "active"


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


def test_from_trade_extracts_snapshot_fields():
    trade = MagicMock()
    trade.direction = "sell"
    trade.symbol = "SHSE.600000"
    trade.order_status = "rejected"
    trade.quantity = 200
    trade.submitted_price = 10.5
    trade.filled_quantity = 0
    trade.filled_price = None
    trade.trigger_strategy_code = "dragon_tiger"
    trade.net_pnl = None
    trade.extra = {"rejection_reason": "持仓不足", "rejection_category": "broker"}

    notice = OrderNotice.from_trade(trade, session_label="测试组", retry_attempt=1)

    assert notice.direction == "sell"
    assert notice.symbol == "SHSE.600000"
    assert notice.order_status == "rejected"
    assert notice.quantity == 200
    assert notice.price == 10.5
    assert notice.filled_quantity is None
    assert notice.status_detail == "持仓不足"
    assert notice.strategy_code == "dragon_tiger"
    assert notice.session_label == "测试组"
    assert notice.retry_attempt == 1


def test_from_trade_tolerates_non_dict_extra():
    trade = MagicMock()
    trade.direction = "buy"
    trade.symbol = "600000"
    trade.order_status = "submitted"
    trade.quantity = 100
    trade.submitted_price = 10.5
    trade.filled_quantity = 100
    trade.filled_price = 10.51
    trade.trigger_strategy_code = None
    trade.net_pnl = None
    trade.extra = None

    notice = OrderNotice.from_trade(trade)
    assert notice.status_detail is None
    assert notice.filled_quantity == 100


def test_from_trade_coerces_numeric_rejection_reason():
    """gm 数字拒单码（如 2=资金不足）必须确定性转为字符串，不得透传 int。"""
    trade = MagicMock()
    trade.direction = "buy"
    trade.symbol = "600000"
    trade.order_status = "rejected"
    trade.quantity = 100
    trade.submitted_price = 10.5
    trade.filled_quantity = 0
    trade.filled_price = None
    trade.trigger_strategy_code = None
    trade.net_pnl = None
    trade.extra = {"rejection_reason": 2}

    notice = OrderNotice.from_trade(trade)
    assert notice.status_detail == "2"


def test_from_trade_coerces_dict_submission_error():
    """dict 型 submission_error 转 deterministic JSON 字符串。"""
    trade = MagicMock()
    trade.direction = "sell"
    trade.symbol = "600000"
    trade.order_status = "submission_unknown"
    trade.quantity = 100
    trade.submitted_price = 10.5
    trade.filled_quantity = 0
    trade.filled_price = None
    trade.trigger_strategy_code = None
    trade.net_pnl = None
    trade.extra = {"submission_error": {"msg": "boom", "error_code": 500}}

    notice = OrderNotice.from_trade(trade)
    assert notice.status_detail == '{"error_code": 500, "msg": "boom"}'


def test_compose_defends_against_non_string_detail():
    """绕过 from_trade 直构 OrderNotice 时，_compose 仍不得因非字符串 detail 抛异常。"""
    _, body, level = order_notifier._compose(
        _make_notice(order_status="rejected", status_detail=2),
        stock_name="贵州茅台",
    )
    assert "备注：2" in body
    assert level == "timeSensitive"


# ---------------------------------------------------------------------------
# 拒单详情唯一口径：工作台 API 与 Bark 快照必须完全一致
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        # 数字拒单码（gm ord_rej_reason 透传形态）
        {"rejection_reason": 2},
        # dict 型 submission_error → 确定性 JSON（非 Python repr）
        {"submission_error": {"msg": "boom", "error_code": 500}},
        # 空字符串 rejection_reason 视为缺失，回退 submission_error（统一裁决）
        {"rejection_reason": "", "submission_error": {"msg": "boom"}},
        # 仅 raw_error_message（bridge 层原始错误）
        {"raw_error_message": "timeout"},
        # list 型错误体（JSON 结构全覆盖）
        {"submission_error": ["rate", "limit"]},
    ],
)
def test_api_and_bark_share_identical_rejection_detail(extra):
    """同一 trade 的拒单详情，API 口径与 Bark 快照必须逐字符相同。"""
    trade = PaperTrade(
        session_id=1,
        symbol="SHSE.600000",
        direction="buy",
        order_status="rejected",
        quantity=100,
        extra=extra,
    )
    api_text = extract_trade_execution_outcome(trade)["rejection_reason"]
    bark_text = OrderNotice.from_trade(trade).status_detail
    assert api_text == bark_text
    assert api_text is not None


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
def test_list_trades_dto_matches_bark_snapshot(in_memory_db, make_session, extra):
    """持久化后走真实 list_trades()：API DTO 的拒单详情与 Bark 快照逐字符一致。

    锁定 DTO 组装路径（``PaperTradeDTO.model_validate`` + model_copy update）
    不得存在绕过共享口径的旧回退实现。
    """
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

    # 从 DB 重新加载（expire_on_commit 后的真实读取形态）
    persisted = in_memory_db.query(PaperTrade).filter_by(session_id=s.id).one()
    bark_text = OrderNotice.from_trade(persisted).status_detail

    response = list_trades(session_id=s.id, strategy_code=None, db=in_memory_db)
    assert response.total == 1
    assert response.items[0].rejection_reason == bark_text
    assert bark_text is not None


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


def _accepted_bridge_resp():
    return {
        "submission_status": "accepted",
        "order_status": "submitted",
        "provider_order_id": "GM-1",
        "filled_quantity": 0,
    }


@pytest.fixture()
def notify_capture(monkeypatch):
    """启用推送并捕获线程内投递的消息，返回 (等待函数, captured dict)。"""
    delivered = threading.Event()
    captured = {}

    monkeypatch.setattr(settings, "order_notify_enabled", True)
    monkeypatch.setattr(settings, "order_notify_bark_device_key", "test-key-1")
    monkeypatch.setattr(order_notifier, "_lookup_stock_name", lambda s: "浦发银行")

    def _fake_deliver(title, body, level):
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
    s.group_snapshot = {"name": "跟单测试组"}
    in_memory_db.commit()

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
    assert "组合：跟单测试组" in captured["body"]
    assert captured["level"] == "active"


def test_place_buy_order_notifies_on_price_rejected(
    in_memory_db, make_session, notify_capture
):
    delivered, captured = notify_capture
    facade = _StubFacade(in_memory_db)
    facade.orders = OrderPlacementService(facade)

    s = make_session()
    # 涨停价校验：prev_close=10.0 时 price=12.0 超出涨幅限制 → price_rejected
    trade = facade.orders.place_buy_order(
        session=s,
        symbol="SHSE.600000",
        quantity=100,
        price=12.0,
        trade_date="2026-05-07",
        trigger_code="tail_execution_continuation",
        prev_close=10.0,
    )
    assert trade is not None
    assert trade.order_status == "price_rejected"

    assert delivered.wait(timeout=5)
    assert captured["title"] == "买入失败 浦发银行 [600000]"
    assert captured["level"] == "timeSensitive"


def test_place_sell_order_no_price_does_not_notify(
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


def test_place_buy_order_notifies_bridge_cancelled_as_failure(
    in_memory_db, make_session, notify_capture
):
    """bridge accepted 但委托已撤（cancelled）必须按失败推送，防跟单者误跟。"""
    delivered, captured = notify_capture
    facade = _StubFacade(in_memory_db)
    facade.orders = OrderPlacementService(facade)
    facade.bridge.place_order.return_value = {
        "submission_status": "accepted",
        "order_status": "cancelled",
        "provider_order_id": "GM-1",
        "filled_quantity": 0,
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
    assert trade.order_status == "cancelled"

    assert delivered.wait(timeout=5)
    assert captured["title"] == "买入失败 浦发银行 [600000]"
    assert "状态：已撤单" in captured["body"]
    assert captured["level"] == "timeSensitive"


def test_place_buy_order_notifies_bridge_unknown_status_as_failure(
    in_memory_db, make_session, notify_capture
):
    """bridge accepted 但状态码未识别（unknown_17）必须 fail-closed 按失败推送。

    模拟 bridge 侧新增 GM 状态码（``_GM_ORDER_STATUS_MAP`` 未收录 →
    ``unknown_{code}``）且以 submission_status=accepted 落库的完整下单链路。
    """
    delivered, captured = notify_capture
    facade = _StubFacade(in_memory_db)
    facade.orders = OrderPlacementService(facade)
    facade.bridge.place_order.return_value = {
        "submission_status": "accepted",
        "order_status": "unknown_17",
        "provider_order_id": "GM-1",
        "filled_quantity": 0,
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
    assert trade.order_status == "unknown_17"

    assert delivered.wait(timeout=5)
    assert captured["title"] == "买入失败 浦发银行 [600000]"
    assert "状态：状态未知（unknown_17）" in captured["body"]
    assert captured["level"] == "timeSensitive"


def test_place_buy_order_notifies_broker_rejected_with_numeric_reason(
    in_memory_db, make_session, notify_capture
):
    """券商拒单（数字拒单码 2=资金不足）必须完整送达，不得因类型错误丢失。

    gm ord_rej_reason 为数字码且 bridge 原样透传时，旧实现会在
    ``status_detail[:60]`` 处抛 TypeError 被线程吞掉，整条通知消失。
    """
    delivered, captured = notify_capture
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

    assert delivered.wait(timeout=5)
    assert captured["title"] == "买入失败 浦发银行 [600000]"
    assert "状态：券商拒绝" in captured["body"]
    assert "备注：2" in captured["body"]
    assert captured["level"] == "timeSensitive"


def test_place_buy_order_partially_cancelled_without_avg_price_shows_fill(
    in_memory_db, make_session, notify_capture
):
    """bridge accepted + partially_cancelled + 成交 40 股 + 均价暂缺。

    持久化值与 Bark 正文都必须包含实际成交数量——跟单者要据此判断跟多少。
    """
    delivered, captured = notify_capture
    facade = _StubFacade(in_memory_db)
    facade.orders = OrderPlacementService(facade)
    facade.bridge.place_order.return_value = {
        "submission_status": "accepted",
        "order_status": "partially_cancelled",
        "provider_order_id": "GM-1",
        "filled_quantity": 40,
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
    assert trade.order_status == "partially_cancelled"
    assert trade.filled_quantity == 40
    assert trade.filled_price is None

    assert delivered.wait(timeout=5)
    assert "委托价 10.50 × 100 股" in captured["body"]
    assert "已成交 40 股（成交均价暂缺）" in captured["body"]
    assert "状态：部分撤单" in captured["body"]
    assert captured["title"] == "买入失败 浦发银行 [600000]"
    assert captured["level"] == "timeSensitive"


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
    assert "策略：龙虎榜强势跟踪" in captured["body"]
    assert captured["level"] == "active"
