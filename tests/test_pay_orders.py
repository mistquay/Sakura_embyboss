"""下单：资格（禁用用户、开关、商品类型、名额）、限流、复用待支付订单、限购、库存预占与退回、网关失败。"""
import re
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

import bot
from bot.payments import service
from bot.payments.base import PaymentGatewayError, PaymentGatewayRejected
from conftest import FakeGateway, add_product, add_user, make_pay, run


def start(tg, product_id, gw, pay_type="alipay"):
    return run(service.start_order(tg, product_id, pay_type, gateway=gw))


def age_orders(db, tg, minutes):
    """把用户的订单创建时间往前挪，绕过 60 秒 / 每小时的频率限制。"""
    from bot.sql_helper import Session
    with Session() as session:  # 在 Python 里算时间：SQLite 不支持 DATETIME 减 INTERVAL
        for order in session.query(db.pay.PayOrder).filter(db.pay.PayOrder.tg == tg).all():
            order.created_at = order.created_at - timedelta(minutes=minutes)
        session.commit()


def test_start_order_snapshots_product(db, pay, gateway):
    add_user(100)
    p = add_product(name="年卡", kind="register", days=365, price="99.90")
    started = start(100, p.id, gateway)
    o = started.order
    assert (o.product_name, o.action, o.days, o.amount, o.status) == ("年卡", "register", 365, Decimal("99.90"),
                                                                       "pending")
    sent = gateway.created[0]
    assert sent["notify_url"] == "https://bot.example.com/pay/notify"
    assert sent["amount"] == Decimal("99.90")
    # 传给平台的商品名称是不透明编号（DJ + 下单时间 + 6 位随机数字），不是真实商品名
    assert re.fullmatch(r"DJ\d{20}", sent["name"]) and sent["name"] == o.goods_no and "年卡" not in sent["name"]
    # 之后改价、改时长不影响已下的订单
    db.pay.update_product(p.id, price=Decimal("1.00"), days=1, name="改名")
    got = db.order.get_order(o.out_trade_no)
    assert (got.product_name, got.days, got.amount) == ("年卡", 365, Decimal("99.90"))
    assert got.pay_kind == "qrcode" and got.pay_value


def test_disabled_user_cannot_order_and_sees_no_button(db, pay, gateway):
    add_user(101, embyid="e101", lv="c", ex=datetime.now() - timedelta(days=3))
    p = add_product(kind="renew")
    with pytest.raises(service.OrderRefused) as exc:
        start(101, p.id, gateway)
    assert "禁用" in str(exc.value)
    assert gateway.created == []
    assert service.buy_visible(db.emby.sql_get_emby(101)) is False
    add_user(102, embyid="e102", lv="b")
    assert service.buy_visible(db.emby.sql_get_emby(102)) is True


def test_switch_off_hides_button_and_refuses(db, monkeypatch, gateway):
    monkeypatch.setattr(bot, "pay", make_pay(status=False))
    add_user(103)
    p = add_product()
    assert service.buy_visible(db.emby.sql_get_emby(103)) is False
    with pytest.raises(service.OrderRefused):
        start(103, p.id, gateway)


def test_kind_must_match_account(db, pay, gateway):
    add_user(104)  # 没账号
    add_user(105, embyid="e105", lv="b")
    renew_only = add_product(kind="renew")
    register_only = add_product(kind="register")
    with pytest.raises(service.OrderRefused):
        start(104, renew_only.id, gateway)
    with pytest.raises(service.OrderRefused):
        start(105, register_only.id, gateway)
    assert [p.id for p in db.pay.list_buyable_products("register")] == [register_only.id]
    assert [p.id for p in db.pay.list_buyable_products("renew")] == [renew_only.id]


def test_any_product_action_depends_on_account(db, pay, gateway):
    add_user(106)
    add_user(107, embyid="e107", lv="b")
    p = add_product(kind="any")
    assert start(106, p.id, gateway).order.action == "register"
    assert start(107, p.id, gateway).order.action == "renew"


def test_register_slots_checked_before_payment(db, pay, gateway, monkeypatch):
    monkeypatch.setattr(bot, "_open", type("O", (), {"all_user": 10, "tem": 10})())
    add_user(108)
    p = add_product(kind="register")
    with pytest.raises(service.OrderRefused) as exc:
        start(108, p.id, gateway)
    assert "名额" in str(exc.value)


def test_pending_order_is_reused_and_rate_limited(db, pay, gateway):
    add_user(110)
    p = add_product()
    first = start(110, p.id, gateway)
    again = start(110, p.id, gateway)
    assert again.reused and again.order.out_trade_no == first.order.out_trade_no
    assert len(gateway.created) == 1
    # 取消后 60 秒内不能再下单
    run(service.cancel_order(110, first.order.out_trade_no, gateway=gateway))
    with pytest.raises(service.OrderRefused) as exc:
        start(110, p.id, gateway)
    assert "频繁" in str(exc.value)
    # 每小时最多 5 单
    for _ in range(4):
        age_orders(db, 110, 2)
        o = start(110, p.id, gateway).order
        run(service.cancel_order(110, o.out_trade_no, gateway=gateway))
    age_orders(db, 110, 2)
    with pytest.raises(service.OrderRefused) as exc:
        start(110, p.id, gateway)
    assert "一小时" in str(exc.value)


def test_per_user_limit(db, pay, gateway):
    add_user(111, embyid="e111", lv="b")
    p = add_product(kind="renew", per_user_limit=1)
    o = start(111, p.id, gateway).order
    gateway.set_paid(o.out_trade_no, "10.00")
    assert run(service.confirm_by_query(o.out_trade_no, gateway=gateway)) == service.RESULT_PAID
    age_orders(db, 111, 2)
    with pytest.raises(service.OrderRefused) as exc:
        start(111, p.id, gateway)
    assert "限购" in str(exc.value)


def test_stock_reserved_on_order_and_released_on_cancel(db, pay, gateway):
    add_user(112)
    add_user(113)
    p = add_product(stock=1)
    o = start(112, p.id, gateway).order
    assert o.stock_reserved == 1 and db.pay.get_product(p.id).stock == 0
    assert db.pay.list_buyable_products("register") == []
    with pytest.raises(service.OrderRefused) as exc:
        start(113, p.id, gateway)
    assert "售罄" in str(exc.value)
    result, _ = run(service.cancel_order(112, o.out_trade_no, gateway=gateway))
    assert result == service.CANCEL_OK
    assert db.pay.get_product(p.id).stock == 1
    # 重复取消不会重复退库存
    result, _ = run(service.cancel_order(112, o.out_trade_no, gateway=gateway))
    assert result == service.CANCEL_NOT_PENDING and db.pay.get_product(p.id).stock == 1


def test_gateway_failure_marks_failed_and_releases_stock(db, pay):
    add_user(114)
    p = add_product(stock=2)
    gw = FakeGateway(create_exc=PaymentGatewayError("boom"))
    with pytest.raises(PaymentGatewayError):
        start(114, p.id, gw)
    no = gw.created[0]["out_trade_no"]
    assert db.order.get_order(no).status == "failed"
    assert db.pay.get_product(p.id).stock == 2


def _rejected():
    return PaymentGatewayRejected("易支付下单失败", code=-2, msg="上游商户账号已被封禁，请联系上游处理")


def test_gateway_rejected_does_not_block_immediate_retry(db, pay):
    add_user(130)
    p = add_product(stock=2)
    gw = FakeGateway(create_exc=_rejected())
    with pytest.raises(PaymentGatewayRejected):
        start(130, p.id, gw)
    first = gw.created[0]["out_trade_no"]
    assert db.order.get_order(first).status == "rejected"
    assert db.pay.get_product(p.id).stock == 2
    # 马上再点：不被 60 秒间隔拦，确实又请求了网关
    with pytest.raises(PaymentGatewayRejected):
        start(130, p.id, gw)
    assert len(gw.created) == 2
    # 平台恢复后马上能下单；成功的这单照常计入间隔
    gw.create_exc = None
    o = start(130, p.id, gw).order
    assert len(gw.created) == 3 and o.status == "pending"
    run(service.cancel_order(130, o.out_trade_no, gateway=gw))
    with pytest.raises(service.OrderRefused) as exc:
        start(130, p.id, gw)
    assert "频繁" in str(exc.value) and len(gw.created) == 3


def test_uncertain_gateway_failure_still_counts(db, pay):
    add_user(131)
    p = add_product()
    gw = FakeGateway(create_exc=PaymentGatewayError("易支付请求失败 /mapi.php: TimeoutError"))
    with pytest.raises(PaymentGatewayError):
        start(131, p.id, gw)
    assert db.order.get_order(gw.created[0]["out_trade_no"]).status == "failed"
    with pytest.raises(service.OrderRefused) as exc:
        start(131, p.id, gw)
    assert "频繁" in str(exc.value) and len(gw.created) == 1


def test_rejected_orders_not_counted_per_hour_but_capped(db, pay):
    add_user(132)
    p = add_product()
    gw = FakeGateway(create_exc=_rejected())
    for _ in range(3):
        with pytest.raises(PaymentGatewayRejected):
            start(132, p.id, gw)
    # 3 笔拒单不占每小时 5 单的额度
    gw.create_exc = None
    for _ in range(service.MAX_ORDERS_PER_HOUR):
        age_orders(db, 132, 2)
        o = start(132, p.id, gw).order
        run(service.cancel_order(132, o.out_trade_no, gateway=gw))
    age_orders(db, 132, 2)
    with pytest.raises(service.OrderRefused) as exc:
        start(132, p.id, gw)
    assert "一小时" in str(exc.value)


def test_rejected_orders_have_their_own_hourly_cap(db, pay):
    add_user(133)
    p = add_product()
    gw = FakeGateway(create_exc=_rejected())
    for _ in range(service.MAX_REJECTED_PER_HOUR):
        with pytest.raises(PaymentGatewayRejected):
            start(133, p.id, gw)
    with pytest.raises(service.OrderRefused) as exc:
        start(133, p.id, gw)
    assert "多次拒绝" in str(exc.value)
    assert len(gw.created) == service.MAX_REJECTED_PER_HOUR  # 到上限后不再请求网关
    age_orders(db, 133, 61)
    gw.create_exc = None
    assert start(133, p.id, gw).order.status == "pending"


def test_rejected_order_paid_late_still_goes_through(db, pay):
    add_user(134)
    p = add_product(price="2.00")
    gw = FakeGateway(create_exc=_rejected())
    with pytest.raises(PaymentGatewayRejected):
        start(134, p.id, gw)
    no = gw.created[0]["out_trade_no"]
    result = run(service.handle_paid(no, "T-LATE", "2.00", "alipay", {"out_trade_no": no}, service.SOURCE_NOTIFY))
    assert result == service.RESULT_PAID
    assert db.order.get_order(no).status == "paid"
    assert "rejected" in service.MANUAL_PAY_ALLOWED


def test_disabled_product_and_pay_type(db, pay, gateway, monkeypatch):
    add_user(115)
    p = add_product(enabled=False)
    with pytest.raises(service.OrderRefused):
        start(115, p.id, gateway)
    monkeypatch.setattr(bot, "pay", make_pay(pay_types=["alipay"]))
    q = add_product()
    with pytest.raises(service.OrderRefused):
        start(115, q.id, gateway, pay_type="wxpay")


def test_product_with_orders_cannot_be_deleted(db, pay, gateway):
    add_user(116)
    p = add_product()
    q = add_product(name="空商品")
    start(116, p.id, gateway)
    assert db.pay.delete_product(p.id) == "has_orders"
    assert db.pay.delete_product(q.id) == "ok"
    assert db.pay.get_product(q.id) is None


def test_product_field_parsers():
    from bot.sql_helper import sql_pay
    assert sql_pay.parse_price("0.01") == Decimal("0.01")
    for bad in ("0", "-1", "1.001", "abc", 1.5):
        with pytest.raises(ValueError):
            sql_pay.parse_price(bad)
    assert sql_pay.parse_days("永久") is None and sql_pay.parse_days("30天") == 30
    with pytest.raises(ValueError):
        sql_pay.parse_days("0")
    assert sql_pay.parse_optional_int("-", "库存") is None and sql_pay.parse_optional_int("5", "库存") == 5
    assert sql_pay.parse_kind("通用") == "any"


def test_gateway_result_write_failure_releases_stock(db, pay, gateway, monkeypatch):
    add_user(129)
    product = add_product(stock=2)
    monkeypatch.setattr(db.order, "set_order_payment", lambda *args: False)
    with pytest.raises(service.PaymentError):
        start(129, product.id, gateway)
    no = gateway.created[0]["out_trade_no"]
    assert db.order.get_order(no).status == "failed"
    assert db.pay.get_product(product.id).stock == 2
    assert run(service.handle_paid(no, "T", str(product.price), "alipay", {}, service.SOURCE_NOTIFY)) == service.RESULT_PAID
    assert db.pay.get_product(product.id).stock == 1


def test_paid_before_gateway_response_is_not_closed(db, pay, gateway, monkeypatch):
    add_user(129)
    product = add_product(stock=2)
    create = gateway.create_order

    async def pay_first(**kwargs):
        result = await create(**kwargs)
        status = await service.handle_paid(kwargs["out_trade_no"], "confirmed", str(kwargs["amount"]),
                                           "alipay", {}, service.SOURCE_NOTIFY)
        assert status == service.RESULT_PAID
        return result

    monkeypatch.setattr(gateway, "create_order", pay_first)
    order = start(129, product.id, gateway).order
    assert order.status == "paid" and order.trade_no == "confirmed"
    assert db.pay.get_product(product.id).stock == 1


def test_product_changed_between_validation_and_stock_reservation(db, pay, gateway, monkeypatch):
    add_user(129)
    product = add_product(kind="register", stock=2)
    create = db.order.create_order

    def change(*args, **kwargs):
        assert db.pay.update_product(product.id, kind="renew")
        return create(*args, **kwargs)

    monkeypatch.setattr(db.order, "create_order", change)
    with pytest.raises(service.PaymentError):
        start(129, product.id, gateway)
    assert gateway.created == [] and not db.order.get_user_orders(129)
    assert db.pay.get_product(product.id).stock == 2
