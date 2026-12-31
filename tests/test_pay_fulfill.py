"""
开通：续期规则与续期码一致（共用 renew_rule.apply_renew）、永久 = 2099、注册订单走创建账户对话（状态在数据库）、
注册写库与订单完成同一事务、账号状态变化转人工 / 通用商品改续期、补偿重试上限。
"""
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.func_helper.renew_rule import PERMANENT_EX, apply_renew
from bot.payments import fulfill, reconcile, service
from conftest import ROOT, add_product, add_user, get_user, run

NOW = datetime(2026, 12, 10, 12, 0, 0)


# ---------- 续期规则（续期码与付费续期共用） ----------

def test_renew_rule_not_expired_extends():
    u = SimpleNamespace(ex=NOW + timedelta(days=3), lv="b")
    out = apply_renew(u, 30, NOW)
    assert u.ex == NOW + timedelta(days=33) and u.lv == "b" and not out.restore_policy


def test_renew_rule_expired_restarts_and_unbans():
    u = SimpleNamespace(ex=NOW - timedelta(days=3), lv="c")
    out = apply_renew(u, 30, NOW)
    assert u.ex == NOW + timedelta(days=30) and u.lv == "b" and out.restore_policy


def test_renew_rule_banned_not_expired_stays_banned():
    # 与续期码一致：没到期的禁用用户只顺延，不解封
    u = SimpleNamespace(ex=NOW + timedelta(days=3), lv="c")
    apply_renew(u, 30, NOW)
    assert u.lv == "c"


def test_renew_rule_whitelist_kept_and_empty_ex():
    u = SimpleNamespace(ex=None, lv="a")
    out = apply_renew(u, 7, NOW)
    assert u.ex == NOW + timedelta(days=7) and u.lv == "a" and not out.restore_policy


def test_renew_rule_permanent_is_2099():
    u = SimpleNamespace(ex=NOW - timedelta(days=1), lv="c")
    out = apply_renew(u, None, NOW, permanent=True)
    assert u.ex == PERMANENT_EX and u.lv == "b" and out.restore_policy


def test_renew_code_with_null_days_never_becomes_permanent():
    # 续期码 us 为空时与原来一样报错（事务回滚、码不作废），不会误走永久分支
    u = SimpleNamespace(ex=NOW - timedelta(days=1), lv="c")
    with pytest.raises(TypeError):
        apply_renew(u, None, NOW)
    assert u.ex == NOW - timedelta(days=1) and u.lv == "c"


def test_renew_code_uses_shared_rule():
    src = (ROOT / "bot" / "modules" / "commands" / "exchange.py").read_text(encoding="utf-8")
    body = src.split("def _redeem_renew_code_atomic", 1)[1].split("\nasync def ", 1)[0]
    assert "apply_renew(user, code.us, now)" in body and "timedelta(days=code.us)" not in body


# ---------- 付费续期 ----------

def paid_order(db, gateway, tg, kind, days=30, embyid=None, lv="d", ex=None):
    add_user(tg, embyid=embyid, lv=lv, ex=ex)
    p = add_product(kind=kind, days=days)
    o = run(service.start_order(tg, p.id, "alipay", gateway=gateway)).order
    assert run(service.handle_paid(o.out_trade_no, "T1", str(o.amount), "alipay", {}, service.SOURCE_NOTIFY)) \
        == service.RESULT_PAID
    return db.order.get_order(o.out_trade_no)


def test_paid_renew_expired_user_restored(db, pay, gateway, fulfiller, messages):
    o = paid_order(db, gateway, 300, "renew", days=30, embyid="e300", lv="b", ex=datetime.now() - timedelta(days=9))
    assert o.status == "fulfilled" and "renew ex" in o.fulfill_note
    user = get_user(300)
    assert abs((user.ex - (datetime.now() + timedelta(days=30))).total_seconds()) < 5
    assert fulfiller == ["e300"]  # 已过期：与续期码一样在 Emby 侧恢复策略
    assert any("续期成功" in t for _, t, _ in messages)


def test_paid_renew_permanent(db, pay, gateway, fulfiller):
    paid_order(db, gateway, 301, "renew", days=None, embyid="e301", lv="b", ex=datetime.now() + timedelta(days=2))
    assert get_user(301).ex == PERMANENT_EX
    assert fulfiller == []  # 没过期，不动 Emby


def test_renew_order_but_account_gone_goes_manual(db, pay, gateway, fulfiller, messages):
    add_user(302, embyid="e302", lv="b", ex=datetime.now())
    p = add_product(kind="renew")
    o = run(service.start_order(302, p.id, "alipay", gateway=gateway)).order
    db.emby.sql_update_emby(db.emby.Emby.tg == 302, embyid=None)
    run(service.handle_paid(o.out_trade_no, "T1", "10.00", "alipay", {}, service.SOURCE_NOTIFY))
    got = db.order.get_order(o.out_trade_no)
    assert (got.status, got.manual_reason) == ("paid", "no_account")


# ---------- 付费注册 ----------

def test_paid_register_prompts_create_dialog(db, pay, gateway, fulfiller, messages):
    o = paid_order(db, gateway, 310, "register", days=30)
    assert o.status == "paid" and o.manual_reason is None
    prompt = [(t, b) for tg, t, b in messages if tg == 310 and "创建账户" in t]
    assert prompt, messages
    button = prompt[0][1].inline_keyboard[0][0]
    assert button.callback_data == f"pay:go:{o.out_trade_no}"
    # 状态在数据库：重启后照样能查到待开号订单
    assert fulfill.awaiting_register_order(310).out_trade_no == o.out_trade_no


def test_complete_paid_register_once(db, pay, gateway, fulfiller):
    o = paid_order(db, gateway, 311, "register", days=30)
    ex = datetime.now() + timedelta(days=30)
    ok, reason, ex_final = fulfill.complete_paid_register(o.out_trade_no, 311, "emby-311", "name311", "pwd", "1234",
                                                          ex)
    assert ok and reason == "ok" and ex_final == ex
    user = get_user(311)
    assert (user.embyid, user.name, user.lv, user.pwd2) == ("emby-311", "name311", "b", "1234")
    assert db.order.get_order(o.out_trade_no).status == "fulfilled"
    assert fulfill.awaiting_register_order(311) is None
    # 第二次（重复点击 / 并发）不会再写库
    ok, reason, _ = fulfill.complete_paid_register(o.out_trade_no, 311, "emby-x", "x", "p", "1", ex)
    assert (ok, reason) == (False, "order_changed")
    assert get_user(311).embyid == "emby-311"


def test_complete_paid_register_permanent_and_wrong_user(db, pay, gateway, fulfiller):
    o = paid_order(db, gateway, 312, "register", days=None)
    ok, reason, _ = fulfill.complete_paid_register(o.out_trade_no, 999, "e", "n", "p", "1", datetime.now())
    assert (ok, reason) == (False, "order_changed")
    ok, _, ex_final = fulfill.complete_paid_register(o.out_trade_no, 312, "e312", "n312", "p", "1", datetime.now())
    assert ok and ex_final == PERMANENT_EX and get_user(312).ex == PERMANENT_EX
    assert fulfill.paid_register_days(o) == 1


def test_register_product_but_user_now_has_account(db, pay, gateway, fulfiller):
    add_user(313)
    p = add_product(kind="register")
    o = run(service.start_order(313, p.id, "alipay", gateway=gateway)).order
    db.emby.sql_update_emby(db.emby.Emby.tg == 313, embyid="e313", lv="b", ex=datetime.now())
    run(service.handle_paid(o.out_trade_no, "T1", "10.00", "alipay", {}, service.SOURCE_NOTIFY))
    got = db.order.get_order(o.out_trade_no)
    assert (got.status, got.manual_reason) == ("paid", "has_account")


def test_any_product_user_now_has_account_renews(db, pay, gateway, fulfiller):
    add_user(314)
    p = add_product(kind="any", days=30)
    o = run(service.start_order(314, p.id, "alipay", gateway=gateway)).order
    db.emby.sql_update_emby(db.emby.Emby.tg == 314, embyid="e314", lv="b", ex=datetime.now() + timedelta(days=1))
    run(service.handle_paid(o.out_trade_no, "T1", "10.00", "alipay", {}, service.SOURCE_NOTIFY))
    assert db.order.get_order(o.out_trade_no).status == "fulfilled"
    assert (get_user(314).ex - datetime.now()).days >= 30


def test_paid_register_order_blocks_second_register_purchase(db, pay, gateway, fulfiller):
    paid_order(db, gateway, 315, "register")
    p = add_product(kind="register", name="第二个")
    try:
        run(service.start_order(315, p.id, "alipay", gateway=gateway))
    except service.OrderRefused as e:
        assert "创建账户" in str(e)
    else:
        raise AssertionError("应拒绝")


# ---------- 补偿重试 ----------

def test_retry_gives_up_after_max_attempts(db, pay, gateway, messages):
    calls = []

    async def failing(order):
        calls.append(order.out_trade_no)
        raise RuntimeError("emby down")

    old = service.set_fulfiller(failing)
    try:
        o = paid_order(db, gateway, 320, "renew", embyid="e320", lv="b", ex=datetime.now())
        assert o.status == "paid" and len(calls) == 1
        now = datetime.now() + timedelta(minutes=2)
        for _ in range(reconcile.MAX_FULFILL_ATTEMPTS + 2):
            run(reconcile.reconcile_once(gateway=gateway, now=now))
            now += timedelta(hours=2)
        assert len(calls) == 1 + reconcile.MAX_FULFILL_ATTEMPTS
        assert any("人工" in t for tg, t, _ in messages if tg == 320)
        manual = db.order.get_manual_orders(now, reconcile.MAX_FULFILL_ATTEMPTS)
        assert o.out_trade_no in [m.out_trade_no for m in manual]
    finally:
        service.set_fulfiller(old)


def test_reconcile_idle_when_switch_off(db, gateway, monkeypatch):
    import bot
    from conftest import make_pay
    monkeypatch.setattr(bot, "pay", make_pay(status=False))
    stats = run(reconcile.reconcile_once(gateway=gateway))
    assert stats.skipped == "disabled" and gateway.query_calls == []


@pytest.mark.parametrize("failure", [False, TimeoutError()])
def test_paid_renew_retries_only_policy_after_restart(db, pay, gateway, fulfiller, messages,
                                                     group_messages, monkeypatch, failure):
    from unittest.mock import AsyncMock
    with monkeypatch.context() as patch:
        patch.setattr(fulfill, "_emby_enabler", AsyncMock(side_effect=[failure]))
        order = paid_order(db, gateway, 305, "renew", embyid="m305", lv="b",
                           ex=datetime.now() - timedelta(days=1))
    assert order.status == "paid"
    # 5cea5aa 对账、人工重试均按 action 分派，renew 会再次加时，register 也可能改为续期。
    assert order.action == "restore"
    before = get_user(305).ex
    assert before > datetime.now() + timedelta(days=29)
    assert not group_messages and not any("续期成功" in text for _, text, _ in messages)
    # 只依赖已持久化的状态，模拟重启后对账，之后再收到重复回调。
    stats = run(reconcile.reconcile_once(gateway=gateway, now=datetime.now() + timedelta(minutes=3)))
    assert stats.fulfill_ok == 1 and fulfiller == ["m305"]
    completed = db.order.get_order(order.out_trade_no)
    assert (completed.status, completed.action) == ("fulfilled", "renew")
    assert run(service.handle_paid(order.out_trade_no, "T1", "10.00", "alipay", {}, service.SOURCE_NOTIFY)) \
        == service.RESULT_DUPLICATE
    assert get_user(305).ex == before
    assert len(group_messages) == 1
    assert sum("续期成功" in text for _, text, _ in messages) == 1


def test_restore_action_without_note_never_adds_time(db, pay, gateway, fulfiller, monkeypatch):
    from unittest.mock import AsyncMock
    with monkeypatch.context() as patch:
        patch.setattr(fulfill, "_emby_enabler", AsyncMock(return_value=False))
        order = paid_order(db, gateway, 307, "renew", embyid="m307", lv="b",
                           ex=datetime.now() - timedelta(days=1))
    before = get_user(307).ex
    from bot.sql_helper import Session
    with Session.begin() as session:
        session.get(db.pay.PayOrder, order.out_trade_no).fulfill_note = None
    assert run(service.retry_fulfill(order.out_trade_no)) == ("ok", service.FULFILL_MANUAL)
    assert not fulfiller and get_user(307).ex == before


@pytest.mark.parametrize("change", [dict(lv="c"), dict(embyid="new-account")])
def test_policy_retry_does_not_enable_replaced_or_disabled_account(db, pay, gateway, fulfiller, monkeypatch, change):
    from unittest.mock import AsyncMock
    with monkeypatch.context() as patch:
        patch.setattr(fulfill, "_emby_enabler", AsyncMock(return_value=False))
        order = paid_order(db, gateway, 306, "renew", embyid="m306", lv="b",
                           ex=datetime.now() - timedelta(days=1))
    before = get_user(306).ex
    db.emby.sql_update_emby(db.emby.Emby.tg == 306, **change)
    run(reconcile.reconcile_once(gateway=gateway, now=datetime.now() + timedelta(minutes=3)))
    assert not fulfiller and get_user(306).ex == before
    assert db.order.get_order(order.out_trade_no).manual_reason


def test_reconcile_backoff_rows_do_not_hide_due_orders(db, pay, gateway):
    from bot.sql_helper import Session
    from bot.sql_helper.sql_pay import PayOrder

    now = datetime.now().replace(microsecond=0)

    def make_order(i, attempts, last, age):
        return PayOrder(out_trade_no=f"queue-{i}", tg=i, product_id=1, product_name="test",
                        product_kind="register", action="register", days=1, amount=1, status="paid",
                        paid_at=now - timedelta(hours=age), fulfill_attempts=attempts,
                        last_fulfill_at=last)

    with Session.begin() as session:
        for i in range(200):
            session.add(make_order(i, 6, now - timedelta(minutes=10), 5))
        session.add(make_order(200, 1, now - timedelta(minutes=5), 3))
        session.add(make_order(201, 0, None, 2))
    tried = []

    async def remind(order):
        tried.append(order.tg)
        return service.FULFILL_AWAITING_INPUT

    previous = service.set_fulfiller(remind)
    try:
        stats = run(reconcile.reconcile_once(gateway=gateway, now=now))
    finally:
        service.set_fulfiller(previous)
    assert tried == [200, 201] and stats.fulfill_reminded == 2
