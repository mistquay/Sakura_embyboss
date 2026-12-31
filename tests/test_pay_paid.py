"""
到账：/pay/notify 回调（验签失败、pid 不符、金额不符、重复回调）、并发到账只开通一次、取消 / 超时后才付款、
库存不够转人工、手动补单 / 关单。
"""
import asyncio
import sys
import types
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from bot.payments import epay_gateway as eg
from bot.payments import reconcile, service
from conftest import DB_URL, KEY, ROOT, add_product, add_user, get_user, run

# bot/web/__init__.py 导入期会启动 Web 服务、bot/web/api/__init__.py 会导入整套 webhook 路由，这里用只带 __path__ 的桩包
for _name, _path in (("bot.web", ROOT / "bot" / "web"), ("bot.web.api", ROOT / "bot" / "web" / "api")):
    if _name not in sys.modules:
        _mod = types.ModuleType(_name)
        _mod.__path__ = [str(_path)]
        sys.modules[_name] = _mod

from bot.web.api import pay as pay_api  # noqa: E402


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(pay_api.route, prefix="/pay")
    return TestClient(app)


def notify_params(no, money="10.00", key=KEY, **over):
    params = {"pid": "1001", "trade_no": "2026121012000012345", "out_trade_no": no, "type": "alipay",
              "name": "月卡", "money": money, "trade_status": "TRADE_SUCCESS"}
    params.update(over)
    params = {k: v for k, v in params.items() if v is not None}
    params["sign"] = eg.sign(params, key)
    params["sign_type"] = "MD5"
    return params


def renew_order(db, gateway, tg=200, days=30, stock=None, ex=None):
    add_user(tg, embyid=f"e{tg}", lv="b", ex=ex or datetime.now() + timedelta(days=5))
    p = add_product(kind="renew", days=days, stock=stock)
    order = run(service.start_order(tg, p.id, "alipay", gateway=gateway)).order
    db.order.set_qr_message(order.out_trade_no, tg, 555)  # 模拟面板已发出二维码
    return db.order.get_order(order.out_trade_no), p


def test_notify_bad_signature_rejected(db, pay, client, gateway, fulfiller, messages):
    o, _ = renew_order(db, gateway)
    params = notify_params(o.out_trade_no, key="WRONGKEY")
    r = client.get("/pay/notify", params=params)
    assert (r.status_code, r.text) == (400, "fail")
    tampered = notify_params(o.out_trade_no)
    tampered["money"] = "0.01"  # 改金额后签名不再匹配
    r = client.get("/pay/notify", params=tampered)
    assert (r.status_code, r.text) == (400, "fail")
    assert db.order.get_order(o.out_trade_no).status == "pending"
    assert messages == []


def test_notify_pid_and_amount_mismatch(db, pay, client, gateway, fulfiller):
    o, _ = renew_order(db, gateway)
    r = client.get("/pay/notify", params=notify_params(o.out_trade_no, pid="9999"))
    assert r.status_code == 400
    r = client.get("/pay/notify", params=notify_params(o.out_trade_no, money="9.99"))
    assert (r.status_code, r.text) == (400, "fail")
    assert db.order.get_order(o.out_trade_no).status == "pending"


def test_notify_success_duplicate_fulfils_once(db, pay, client, gateway, fulfiller, messages, retired):
    ex0 = datetime.now() + timedelta(days=5)
    o, _ = renew_order(db, gateway, ex=ex0)
    params = notify_params(o.out_trade_no)
    for _ in range(3):
        r = client.post("/pay/notify", data=params)
        assert (r.status_code, r.text) == (200, "success")
    got = db.order.get_order(o.out_trade_no)
    assert got.status == "fulfilled" and got.paid_source == "notify"
    assert "sign" not in (got.notify_raw or "") and KEY not in (got.notify_raw or "")
    user = get_user(200)
    assert abs((user.ex - (ex0 + timedelta(days=30))).total_seconds()) < 2
    assert retired == [(o.out_trade_no, "paid")]
    texts = [t for _, t, _ in messages]
    assert sum("已收到付款" in t for t in texts) == 1 and sum("续期成功" in t for t in texts) == 1


def test_notify_non_success_status_ignored(db, pay, client, gateway):
    o, _ = renew_order(db, gateway)
    r = client.get("/pay/notify", params=notify_params(o.out_trade_no, trade_status="WAIT_BUYER_PAY"))
    assert (r.status_code, r.text) == (200, "success")
    assert db.order.get_order(o.out_trade_no).status == "pending"


@pytest.mark.skipif(not DB_URL, reason="需要真实数据库的行锁：SQLite 桩跨线程共用一个连接，一个线程回滚会撤销另一个线程的"
                                        "更新，不能模拟并发事务。设置 PAY_TEST_DB_URL 指向 MySQL 运行")
def test_concurrent_paid_events_fulfil_once(db, pay, gateway, fulfiller):
    ex0 = datetime.now() + timedelta(days=5)
    o, _ = renew_order(db, gateway, ex=ex0)
    gateway.set_paid(o.out_trade_no, "10.00")

    async def burst():
        tasks = [service.handle_paid(o.out_trade_no, "T", "10.00", "alipay", {"n": i}, service.SOURCE_NOTIFY)
                 for i in range(4)]
        tasks += [service.confirm_by_query(o.out_trade_no, gateway=gateway) for _ in range(4)]
        return await asyncio.gather(*tasks)

    results = run(burst())
    assert results.count(service.RESULT_PAID) == 1
    assert set(results) <= {service.RESULT_PAID, service.RESULT_DUPLICATE}
    assert abs((get_user(200).ex - (ex0 + timedelta(days=30))).total_seconds()) < 2
    # 再调用一次开通（模拟补偿重试）也不会再加天数
    assert run(fulfiller_call(o.out_trade_no)) == service.FULFILL_ALREADY
    assert abs((get_user(200).ex - (ex0 + timedelta(days=30))).total_seconds()) < 2
    assert db.order.get_order(o.out_trade_no).status == "fulfilled"


async def fulfiller_call(no):
    from bot.payments import fulfill
    return await fulfill.fulfill_order(fulfill.sql_pay_order.get_order(no))


def test_paid_after_cancel_is_fulfilled(db, pay, client, gateway, fulfiller, retired):
    o, p = renew_order(db, gateway, stock=3)
    result, _ = run(service.cancel_order(200, o.out_trade_no, gateway=gateway))
    assert result == service.CANCEL_OK
    assert db.order.get_order(o.out_trade_no).status == "cancelled"
    assert db.pay.get_product(p.id).stock == 3
    r = client.get("/pay/notify", params=notify_params(o.out_trade_no))
    assert r.text == "success"
    got = db.order.get_order(o.out_trade_no)
    assert got.status == "fulfilled" and got.stock_reserved == 1
    assert db.pay.get_product(p.id).stock == 2
    assert retired == [(o.out_trade_no, "cancelled"), (o.out_trade_no, "paid")]


def test_paid_after_timeout_is_fulfilled(db, pay, gateway, fulfiller, retired, messages):
    o, _ = renew_order(db, gateway)
    later = datetime.now() + timedelta(minutes=20)
    stats = run(reconcile.reconcile_once(gateway=gateway, now=later))
    assert stats.expired == 1
    assert db.order.get_order(o.out_trade_no).status == "expired"
    assert (o.out_trade_no, "expired") in retired
    assert any("超时" in t for _, t, _ in messages)
    # 超时后才付款：对账在回看窗口内查到已付，照常开通
    gateway.set_paid(o.out_trade_no, "10.00")
    stats = run(reconcile.reconcile_once(gateway=gateway, now=later + timedelta(minutes=5)))
    assert stats.paid == 1
    assert db.order.get_order(o.out_trade_no).status == "fulfilled"


def test_late_payment_without_stock_goes_manual(db, pay, client, gateway, fulfiller, messages):
    o, p = renew_order(db, gateway, stock=1)
    run(service.cancel_order(200, o.out_trade_no, gateway=gateway))
    # 退回的库存被别人买走
    add_user(201, embyid="e201", lv="b", ex=datetime.now() + timedelta(days=1))
    other = run(service.start_order(201, p.id, "alipay", gateway=gateway)).order
    assert db.pay.get_product(p.id).stock == 0
    ex_before = get_user(200).ex
    r = client.get("/pay/notify", params=notify_params(o.out_trade_no))
    assert r.text == "success"
    got = db.order.get_order(o.out_trade_no)
    assert (got.status, got.manual_reason) == ("paid", "stock")
    assert get_user(200).ex == ex_before  # 没有开通
    assert db.pay.get_product(p.id).stock == 0  # 没有超卖
    assert any("人工" in t for tg, t, _ in messages if tg == 200)
    manual = db.order.get_manual_orders(datetime.now() - timedelta(minutes=30), reconcile.MAX_FULFILL_ATTEMPTS)
    assert [m.out_trade_no for m in manual] == [o.out_trade_no]
    # 补偿重试不碰转人工的订单
    stats = run(reconcile.reconcile_once(gateway=gateway, now=datetime.now() + timedelta(minutes=5)))
    assert stats.fulfill_retried == 0
    # 管理员加库存后重试开通
    db.pay.update_product(p.id, stock=1)
    reset, result = run(service.retry_fulfill(o.out_trade_no))
    assert reset == "ok" and result == service.FULFILL_DONE
    assert db.order.get_order(o.out_trade_no).status == "fulfilled"
    assert other.status == "pending"


def test_manual_mark_paid_records_operator(db, pay, gateway, fulfiller):
    o, _ = renew_order(db, gateway)
    run(service.cancel_order(200, o.out_trade_no, gateway=gateway))
    assert run(service.manual_mark_paid(o.out_trade_no, operator_tg=1)) == service.RESULT_PAID
    got = db.order.get_order(o.out_trade_no)
    assert (got.status, got.paid_source, got.operator_tg) == ("fulfilled", "manual", 1)
    assert run(service.manual_mark_paid(o.out_trade_no, operator_tg=1)) == service.RESULT_DUPLICATE


def test_admin_close_checks_gateway_first(db, pay, gateway, fulfiller):
    o, p = renew_order(db, gateway, stock=5)
    result, _ = run(service.admin_close_order(o.out_trade_no, operator_tg=9, gateway=gateway))
    got = db.order.get_order(o.out_trade_no)
    assert result == service.CANCEL_OK and (got.status, got.operator_tg) == ("cancelled", 9)
    assert db.pay.get_product(p.id).stock == 5
    # 已付款的订单关不掉，直接走到账
    add_user(202, embyid="e202", lv="b", ex=datetime.now())
    o2 = run(service.start_order(202, p.id, "alipay", gateway=gateway)).order
    gateway.set_paid(o2.out_trade_no, "10.00")
    result, _ = run(service.admin_close_order(o2.out_trade_no, operator_tg=9, gateway=gateway))
    assert result == service.CANCEL_PAID
    assert db.order.get_order(o2.out_trade_no).status == "fulfilled"


def test_cancel_other_users_order_not_found(db, pay, gateway):
    o, _ = renew_order(db, gateway)
    result, _ = run(service.cancel_order(999, o.out_trade_no, gateway=gateway))
    assert result == service.CANCEL_NOT_FOUND
    assert db.order.get_order(o.out_trade_no).status == "pending"


def test_cancel_when_already_paid_at_gateway(db, pay, gateway, fulfiller, retired):
    o, _ = renew_order(db, gateway)
    gateway.set_paid(o.out_trade_no, "10.00")
    result, _ = run(service.cancel_order(200, o.out_trade_no, gateway=gateway))
    assert result == service.CANCEL_PAID
    assert db.order.get_order(o.out_trade_no).status == "fulfilled"
    assert retired == [(o.out_trade_no, "paid")]


def test_amount_mismatch_query_keeps_pending_for_manual(db, pay, gateway):
    o, _ = renew_order(db, gateway)
    gateway.set_paid(o.out_trade_no, "0.01")
    later = datetime.now() + timedelta(minutes=60)
    stats = run(reconcile.reconcile_once(gateway=gateway, now=later))
    assert stats.mismatch == 1 and stats.expired == 0
    assert db.order.get_order(o.out_trade_no).status == "pending"
    manual = db.order.get_manual_orders(later - timedelta(minutes=30), reconcile.MAX_FULFILL_ATTEMPTS)
    assert [m.out_trade_no for m in manual] == [o.out_trade_no]


def test_money_type_checks():
    assert service._to_money(1.5) is None
    assert service._to_money("10.00") == Decimal("10.00")
    assert service.build_notify_url("https://bot.example.com/") == "https://bot.example.com/pay/notify"


def test_cancel_refused_when_gateway_paid_but_mismatched(db, pay, gateway, retired):
    o, _ = renew_order(db, gateway)
    gateway.set_paid(o.out_trade_no, "0.01")
    result, _ = run(service.cancel_order(200, o.out_trade_no, gateway=gateway))
    assert result == service.CANCEL_UNKNOWN
    assert db.order.get_order(o.out_trade_no).status == "pending" and retired == []
    gateway.set_paid(o.out_trade_no, "10.00", pid="9999")
    result, _ = run(service.admin_close_order(o.out_trade_no, operator_tg=9, gateway=gateway))
    assert result == service.CANCEL_UNKNOWN and db.order.get_order(o.out_trade_no).status == "pending"


def test_cancel_still_closes_when_query_fails(db, pay, gateway):
    o, _ = renew_order(db, gateway)
    gateway.queries[o.out_trade_no] = "error"
    result, _ = run(service.cancel_order(200, o.out_trade_no, gateway=gateway))
    assert result == service.CANCEL_OK and db.order.get_order(o.out_trade_no).status == "cancelled"


def test_reconcile_does_not_expire_on_internal_error(db, pay, gateway, monkeypatch, messages):
    o, _ = renew_order(db, gateway)

    async def db_error(no, gateway=None):
        return service.RESULT_ERROR  # 网关说已付，但写库失败

    monkeypatch.setattr(service, "confirm_by_query", db_error)
    stats = run(reconcile.reconcile_once(gateway=gateway, now=datetime.now() + timedelta(minutes=30)))
    assert stats.expired == 0 and db.order.get_order(o.out_trade_no).status == "pending"
    assert not any("超时" in t for _, t, _ in messages)


def test_reconcile_expires_when_query_request_fails(db, pay, gateway):
    o, _ = renew_order(db, gateway)
    gateway.queries[o.out_trade_no] = "error"
    stats = run(reconcile.reconcile_once(gateway=gateway, now=datetime.now() + timedelta(minutes=30)))
    assert stats.expired == 1 and db.order.get_order(o.out_trade_no).status == "expired"


def test_reconcile_gateway_timeout_without_callback(db, pay, gateway, fulfiller):
    add_user(400, "m", "b", datetime.now() + timedelta(days=2))
    before = get_user(400).ex
    product = add_product(kind="renew", stock=1)
    gateway.create_exc = TimeoutError()
    with pytest.raises(TimeoutError):
        run(service.start_order(400, product.id, "alipay", gateway=gateway))
    no = gateway.created[0]["out_trade_no"]
    assert db.order.get_order(no).status == "failed"
    gateway.set_paid(no, "10.00")
    assert run(reconcile.reconcile_once(gateway=gateway)).paid == 1
    assert db.order.get_order(no).status == "fulfilled"
    assert db.pay.get_product(product.id).stock == 0
    assert run(service.handle_paid(no, "T", "10.00", "alipay", {}, service.SOURCE_NOTIFY)) == service.RESULT_DUPLICATE
    assert get_user(400).ex == before + timedelta(days=30)


@pytest.mark.parametrize("status", ["failed", "expired", "cancelled"])
def test_just_closed_order_visible_to_same_second_reconciliation(db, pay, gateway, fulfiller, status):
    order, product = renew_order(db, gateway, stock=1)
    before = get_user(order.tg).ex
    closed_at = order.created_at.replace(microsecond=800000)
    assert db.order.close_order(order.out_trade_no, status, now=closed_at)
    gateway.set_paid(order.out_trade_no, "10.00")

    stats = run(reconcile.reconcile_once(gateway=gateway, now=closed_at + timedelta(milliseconds=20)))
    assert stats.paid == 1
    saved = db.order.get_order(order.out_trade_no)
    assert (saved.cancelled_at or saved.expired_at) == closed_at.replace(microsecond=0)
    assert saved.status == "fulfilled" and db.pay.get_product(product.id).stock == 0
    assert get_user(order.tg).ex == before + timedelta(days=30)


@pytest.mark.parametrize("closed", [False, True])
def test_reconcile_rotates_past_stuck_pending(db, pay, gateway, fulfiller, monkeypatch, closed):
    monkeypatch.setattr(reconcile, "MAX_ORDERS_PER_RUN", 1)
    older, _ = renew_order(db, gateway, tg=401)
    from test_pay_orders import age_orders
    age_orders(db, 401, 1)
    newer, _ = renew_order(db, gateway, tg=402)
    if closed:
        assert db.order.close_order(newer.out_trade_no, "cancelled")
    gateway.set_paid(older.out_trade_no, "9.00")
    gateway.set_paid(newer.out_trade_no, "10.00")
    now = datetime.now()
    assert run(reconcile.reconcile_once(gateway=gateway, now=now)).mismatch == 1
    assert run(reconcile.reconcile_once(gateway=gateway, now=now + timedelta(minutes=2))).paid == 1
    assert db.order.get_order(older.out_trade_no).status == "pending"
    assert db.order.get_order(newer.out_trade_no).status == "fulfilled"
