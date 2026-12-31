"""
二维码清理各路径：删除成功；删不掉 → 换占位图并去掉按钮；换图也失败 → 只改说明；全部失败 → 只记日志、保留记录；
重复调用安全；发送二维码会记录 chat_id + message_id。以及订单服务在取消 / 超时 / 付款时调用清理。
"""
from datetime import datetime, timedelta

import pytest

from bot.payments import qr_messages
from bot.payments.base import CreateResult
from conftest import add_product, add_user, run


class FakeClient:
    def __init__(self, delete=1, media_exc=None, caption_exc=None, delete_exc=None):
        self.delete, self.media_exc, self.caption_exc, self.delete_exc = delete, media_exc, caption_exc, delete_exc
        self.calls = []

    async def delete_messages(self, chat_id, message_id):
        self.calls.append(("delete", chat_id, message_id))
        if self.delete_exc:
            raise self.delete_exc
        return self.delete

    async def edit_message_media(self, chat_id, message_id, media, reply_markup=None):
        self.calls.append(("media", chat_id, message_id, media.caption, reply_markup))
        if self.media_exc:
            raise self.media_exc

    async def edit_message_caption(self, chat_id, message_id, caption, reply_markup=None):
        self.calls.append(("caption", chat_id, message_id, caption, reply_markup))
        if self.caption_exc:
            raise self.caption_exc

    async def send_photo(self, chat_id, photo, caption=None, reply_markup=None):
        self.calls.append(("photo", chat_id, photo.name, caption, reply_markup))
        return type("M", (), {"id": 4321})()


@pytest.fixture
def order(db, pay, gateway):
    from bot.payments import service
    add_user(400)
    p = add_product()
    o = run(service.start_order(400, p.id, "wxpay", gateway=gateway)).order
    db.order.set_qr_message(o.out_trade_no, 400, 777)
    return db.order.get_order(o.out_trade_no)


def use(client):
    old = qr_messages.set_client_getter(lambda: client)
    return old


def test_send_qr_records_message(db, order):
    client = FakeClient()
    old = use(client)
    try:
        result = CreateResult(trade_no="T", kind="payurl", value="https://pay.example.com/p/1")
        mid = run(qr_messages.send_order_qr(400, order, result, datetime.now() + timedelta(minutes=15)))
    finally:
        qr_messages.set_client_getter(old)
    assert mid == 4321
    got = db.order.get_order(order.out_trade_no)
    assert (got.chat_id, got.qr_message_id) == (400, 4321)
    kind, chat, name, caption, markup = client.calls[0]
    assert name.endswith(".png") and order.out_trade_no in caption
    rows = markup.inline_keyboard
    assert rows[0][0].url == "https://pay.example.com/p/1"
    assert rows[-1][0].callback_data == f"pay:x:{order.out_trade_no}"


def test_retire_deletes_message(db, order):
    client = FakeClient(delete=1)
    old = use(client)
    try:
        assert run(qr_messages.retire_order_qr(order, "cancelled")) == qr_messages.OUTCOME_DELETED
    finally:
        qr_messages.set_client_getter(old)
    assert [c[0] for c in client.calls] == ["delete"]
    assert db.order.get_order(order.out_trade_no).qr_message_id is None
    # 记录已清，再调用什么都不做
    assert run(qr_messages.retire_order_qr(db.order.get_order(order.out_trade_no), "paid")) == \
        qr_messages.OUTCOME_NONE


def test_retire_falls_back_to_placeholder(db, order):
    client = FakeClient(delete_exc=RuntimeError("MESSAGE_DELETE_FORBIDDEN"))
    old = use(client)
    try:
        assert run(qr_messages.retire_order_qr(order, "expired")) == qr_messages.OUTCOME_MEDIA
    finally:
        qr_messages.set_client_getter(old)
    media = client.calls[1]
    assert media[0] == "media" and "已失效" in media[3] and media[4] is None  # 去掉按钮
    assert db.order.get_order(order.out_trade_no).qr_message_id is None


def test_retire_falls_back_to_caption(db, order):
    client = FakeClient(delete=0, media_exc=RuntimeError("MEDIA_EMPTY"))
    old = use(client)
    try:
        assert run(qr_messages.retire_order_qr(order, "cancelled")) == qr_messages.OUTCOME_CAPTION
    finally:
        qr_messages.set_client_getter(old)
    caption = client.calls[2]
    assert caption[0] == "caption" and "已失效" in caption[3] and caption[4] is None


def test_retire_all_fail_only_logs(db, order):
    client = FakeClient(delete_exc=RuntimeError("x"), media_exc=RuntimeError("y"), caption_exc=RuntimeError("z"))
    old = use(client)
    try:
        assert run(qr_messages.retire_order_qr(order, "paid")) == qr_messages.OUTCOME_FAILED
    finally:
        qr_messages.set_client_getter(old)
    assert db.order.get_order(order.out_trade_no).qr_message_id == 777  # 保留，之后的事件还能再试


def test_clear_only_matching_message(db, order):
    db.order.set_qr_message(order.out_trade_no, 400, 888)  # 已重发新二维码
    assert db.order.clear_qr_message(order.out_trade_no, 777) is False
    assert db.order.get_order(order.out_trade_no).qr_message_id == 888


def test_service_retires_on_cancel(db, order, gateway, retired):
    from bot.payments import service
    result, _ = run(service.cancel_order(400, order.out_trade_no, gateway=gateway))
    assert result == service.CANCEL_OK
    assert retired == [(order.out_trade_no, "cancelled")]


def test_service_retire_failure_does_not_break_cancel(db, order, gateway):
    from bot.payments import service

    async def boom(o, reason):
        raise RuntimeError("telegram down")

    old = service.set_qr_retirer(boom)
    try:
        result, _ = run(service.cancel_order(400, order.out_trade_no, gateway=gateway))
    finally:
        service.set_qr_retirer(old)
    assert result == service.CANCEL_OK
    assert db.order.get_order(order.out_trade_no).status == "cancelled"


@pytest.mark.parametrize("during_send", [False, True])
def test_close_while_sending_never_leaves_live_qr(db, order, during_send):
    class ClosingClient(FakeClient):
        async def send_photo(self, *args, **kwargs):
            assert db.order.close_order(order.out_trade_no, "cancelled")
            return await super().send_photo(*args, **kwargs)

    result = CreateResult(trade_no="T", kind="payurl", value="https://pay.example.com/1")
    if not during_send:
        assert db.order.close_order(order.out_trade_no, "cancelled")
    client = ClosingClient() if during_send else FakeClient()
    old = use(client)
    try:
        sent = run(qr_messages.send_or_replace_qr(400, order, result, datetime.now() + timedelta(minutes=5), True))
    finally:
        qr_messages.set_client_getter(old)
    assert sent is None
    if during_send:
        assert ("delete", 400, 4321) in client.calls
    else:
        assert not client.calls
    assert db.order.get_order(order.out_trade_no).qr_message_id != 4321


@pytest.mark.parametrize("closed", ["cancelled", "paid"])
def test_inflight_qr_survives_failed_retirement_for_next_reconcile(db, order, gateway, closed):
    from bot.payments import reconcile, service

    class ClosingClient(FakeClient):
        async def send_photo(self, *args, **kwargs):
            if closed == "cancelled":
                assert db.order.close_order(order.out_trade_no, closed)
            else:
                assert await service.handle_paid(order.out_trade_no, "T1", order.amount, "wxpay", {},
                                                 service.SOURCE_NOTIFY) == service.RESULT_PAID
            self.delete = 0
            return await super().send_photo(*args, **kwargs)

    client = ClosingClient(media_exc=ConnectionError(), caption_exc=ConnectionError())
    old = use(client)
    previous = service.set_qr_retirer(qr_messages.retire_order_qr)
    try:
        result = CreateResult(trade_no="T1", kind="payurl", value="https://pay.example.com/1")
        assert run(qr_messages.send_or_replace_qr(
            400, order, result, datetime.now() + timedelta(minutes=5), True)) is None
        assert db.order.get_order(order.out_trade_no).qr_message_id == 4321
        client.delete = 1
        client.calls.clear()
        run(reconcile.reconcile_once(gateway=gateway, now=datetime.now() + timedelta(minutes=3)))
        assert client.calls == [("delete", 400, 4321)]
        assert db.order.get_order(order.out_trade_no).qr_message_id is None
    finally:
        service.set_qr_retirer(previous)
        qr_messages.set_client_getter(old)


def test_two_replacements_of_same_snapshot_retire_intermediate_qr(db, order):
    import asyncio

    class SlowClient(FakeClient):
        async def send_photo(self, *args, **kwargs):
            await asyncio.sleep(0)
            message = await super().send_photo(*args, **kwargs)
            message.id = sum(c[0] == "photo" for c in self.calls)
            return message

    async def replace():
        result = CreateResult(trade_no="T", kind="payurl", value="https://pay.example.com/1")
        return await qr_messages.send_or_replace_qr(400, order, result, datetime.now() + timedelta(minutes=5), True)

    async def both():
        await asyncio.gather(replace(), replace())

    client = SlowClient()
    old = use(client)
    try:
        run(both())
    finally:
        qr_messages.set_client_getter(old)
    assert [c[2] for c in client.calls if c[0] == "delete"] == [777, 1]
    assert db.order.get_order(order.out_trade_no).qr_message_id == 2


@pytest.mark.parametrize("expire_when", ["retiring", "sending"])
def test_qr_expires_during_telegram_wait(db, order, monkeypatch, expire_when):
    now = datetime.now()
    deadline = now + timedelta(seconds=1)

    class Clock:
        current = deadline - timedelta(seconds=1)

        @classmethod
        def now(cls):
            return cls.current

    class DelayedClient(FakeClient):
        async def delete_messages(self, *args):
            if expire_when == "retiring":
                Clock.current = deadline
            return await super().delete_messages(*args)

        async def send_photo(self, *args, **kwargs):
            Clock.current = deadline
            return await super().send_photo(*args, **kwargs)

    monkeypatch.setattr(qr_messages, "datetime", Clock)
    client = DelayedClient()
    old = use(client)
    try:
        result = CreateResult(trade_no="T", kind="payurl", value="https://pay.example.com/1")
        sent = run(qr_messages.send_or_replace_qr(400, order, result, deadline, True))
    finally:
        qr_messages.set_client_getter(old)
    assert sent is None
    if expire_when == "sending":
        assert ("delete", 400, 4321) in client.calls
    else:
        assert not any(call[0] == "photo" for call in client.calls)
    assert db.order.get_order(order.out_trade_no).qr_message_id is None


def test_failed_retirement_never_overwrites_only_live_qr_reference(db, order):
    client = FakeClient(delete_exc=ConnectionError(), media_exc=ConnectionError(), caption_exc=ConnectionError())
    old = use(client)
    try:
        result = CreateResult(trade_no="T", kind="payurl", value="https://pay.example.com/1")
        with pytest.raises(RuntimeError):
            run(qr_messages.send_or_replace_qr(400, order, result, datetime.now() + timedelta(minutes=5), True))
    finally:
        qr_messages.set_client_getter(old)
    assert not any(call[0] == "photo" for call in client.calls)
    assert db.order.get_order(order.out_trade_no).qr_message_id == 777


@pytest.mark.parametrize("status", ["cancelled", "expired", "paid", "fulfilled", "pending"])
def test_reconcile_recovers_old_qr_after_telegram_outage(db, order, gateway, messages, status):
    from bot.payments import reconcile, service
    from bot.sql_helper.sql_pay import PayOrder
    from bot.sql_helper import Session

    now = datetime.now()
    values = {"status": status}
    if status in ("paid", "fulfilled"):
        values["paid_at"] = now
    elif status != "pending":
        values[status + "_at"] = now
    with Session.begin() as session:
        session.query(PayOrder).filter_by(out_trade_no=order.out_trade_no).update(values)

    client = FakeClient(delete=0, media_exc=ConnectionError(), caption_exc=ConnectionError())
    old = use(client)
    previous = service.set_qr_retirer(qr_messages.retire_order_qr)
    try:
        if status != "pending":
            run(service.retire_qr(db.order.get_order(order.out_trade_no), status))
        assert db.order.get_order(order.out_trade_no).qr_message_id == 777
        client.delete = 1
        client.calls.clear()
        for minutes in (3, 4):
            run(reconcile.reconcile_once(gateway=gateway, now=now + timedelta(minutes=minutes)))
        assert client.calls == ([] if status == "pending" else [("delete", 400, 777)])
        current = db.order.get_order(order.out_trade_no)
        assert current.status == status
        assert current.qr_message_id == (777 if status == "pending" else None)
    finally:
        service.set_qr_retirer(previous)
        qr_messages.set_client_getter(old)


def test_failed_qr_retry_backs_off_across_reconcile_cycles(db, order, gateway, retired):
    from bot.payments import reconcile
    assert db.order.close_order(order.out_trade_no, "cancelled")
    for minutes in (3, 5):
        run(reconcile.reconcile_once(gateway=gateway, now=datetime.now() + timedelta(minutes=minutes)))
    assert retired == [(order.out_trade_no, "cancelled")]
