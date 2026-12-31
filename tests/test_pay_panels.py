"""
面板处理函数：按真实 Pyrogram 过滤器（regex + owner / 管理员 / 群成员）分发假回调，覆盖用户购买、二维码重发、取消、
继续开号、商品管理、支付设置、订单管理；普通管理员点仅 owner 的按钮只得到提示；面板文字不超过 Telegram 长度上限。
"""
import sys
import types
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from pyrogram.types import CallbackQuery, User

import bot
from bot.payments import gateways, qr_messages, service
from bot.payments.textfit import CAPTION_LIMIT, tg_len
from conftest import FakeGateway, add_product, add_user, get_user, make_pay, run
from epay_v2_keys import MERCHANT_PRIVATE_PKCS8, MERCHANT_PUBLIC, PLATFORM_PUBLIC
from pydantic import SecretStr

from bot.modules.panel import pay_admin_panel as pa  # noqa: E402
from bot.modules.panel import pay_panel as pp  # noqa: E402
from bot.modules.panel import pay_product_panel as ppp  # noqa: E402

OWNER, ADMIN, USER = 1, 9, 500
REAL_FROM_CONFIG = gateways.from_config  # ui 夹具会把它换成假网关


class Reply:
    def __init__(self, text):
        self.text = text

    async def delete(self):
        return True


class Recorder:
    def __init__(self):
        self.events = []
        self.replies = []
        self.edit_kwargs = []

    async def answer(self, call, text, show_alert=False):
        self.events.append(("answer", text, show_alert))
        return True

    async def edit(self, call, text, buttons=None, *a, **k):
        self.events.append(("edit", text, buttons))
        self.edit_kwargs.append(k)
        return True

    async def send(self, msg, text, buttons=None, *a, **k):
        self.events.append(("send", text, buttons))
        return True

    async def listen(self, call, timer=120, buttons=None):
        return Reply(self.replies.pop(0)) if self.replies else False

    def last(self, kind):
        return [e for e in self.events if e[0] == kind][-1]

    def callbacks(self, kind="edit"):
        markup = self.last(kind)[2]
        return [b.callback_data or b.url for row in markup.inline_keyboard for b in row]


class QrClient:
    def __init__(self):
        self.next_id = 1000
        self.calls = []

    async def send_photo(self, chat_id, photo, caption=None, reply_markup=None):
        self.next_id += 1
        self.calls.append(("photo", chat_id, self.next_id))
        return types.SimpleNamespace(id=self.next_id)

    async def delete_messages(self, chat_id, message_id):
        self.calls.append(("delete", chat_id, message_id))
        return 1


@pytest.fixture
def ui(monkeypatch, db, pay, gateway):
    rec = Recorder()
    for mod in (pp, ppp, pa):
        monkeypatch.setattr(mod, "callAnswer", rec.answer)
        monkeypatch.setattr(mod, "editMessage", rec.edit)
        if hasattr(mod, "callListen"):
            monkeypatch.setattr(mod, "callListen", rec.listen)
        if hasattr(mod, "sendMessage"):
            monkeypatch.setattr(mod, "sendMessage", rec.send)
    monkeypatch.setattr(gateways, "from_config", lambda cfg, **kw: gateway)
    saves = []
    monkeypatch.setattr(pa, "save_config", lambda: saves.append(1))
    qr = QrClient()
    old_getter = qr_messages.set_client_getter(lambda: qr)
    old_retirer = service.set_qr_retirer(qr_messages.retire_order_qr)
    rec.qr, rec.saves, rec.gateway = qr, saves, gateway
    yield rec
    qr_messages.set_client_getter(old_getter)
    service.set_qr_retirer(old_retirer)


def click(uid, data):
    """按注册顺序找第一个过滤器通过的回调处理函数并执行；没有匹配返回 None。"""
    call = CallbackQuery(client=bot.bot, id="1", from_user=User(id=uid), chat_instance="1", data=data)

    async def dispatch():
        for kind, flt, fn in bot.bot.handlers:
            if kind == "callback" and fn.__module__.startswith("bot.modules.panel.pay") and \
                    await flt(bot.bot, call):
                await fn(bot.bot, call)
                return fn.__name__
        return None

    return run(dispatch())


# ---------- 用户 ----------

def test_user_buy_flow_rebuy_and_cancel(ui, db):
    add_user(USER)
    reg = add_product(name="注册月卡", kind="register", days=30, price="0.01", stock=3)
    add_product(name="续期卡", kind="renew")
    assert click(USER, "pay:buy") == "pay_menu"
    edited = ui.last("edit")[1]
    assert "注册月卡" in edited and "续期卡" not in edited
    assert ui.callbacks() == [f"pay:p:{reg.id}", "members"]

    click(USER, f"pay:p:{reg.id}")
    assert ui.callbacks() == [f"pay:t:{reg.id}:alipay", f"pay:t:{reg.id}:wxpay", "pay:buy"]

    click(USER, f"pay:t:{reg.id}:alipay")
    orders = db.order.get_user_orders(USER)
    assert len(orders) == 1 and orders[0].qr_message_id == 1001 and orders[0].chat_id == USER
    no = orders[0].out_trade_no

    # 重复点购买：旧二维码删除，新二维码记录在同一订单上
    click(USER, f"pay:t:{reg.id}:wxpay")
    assert ("delete", USER, 1001) in ui.qr.calls
    order = db.order.get_order(no)
    assert order.qr_message_id == 1002 and len(db.order.get_user_orders(USER)) == 1
    assert "重新发送" in ui.last("edit")[1]

    click(USER, f"pay:x:{no}")
    assert db.order.get_order(no).status == "cancelled"
    assert ("delete", USER, 1002) in ui.qr.calls
    assert db.order.get_order(no).qr_message_id is None
    assert db.pay.get_product(reg.id).stock == 3


def test_create_failure_shows_platform_reason_only_to_staff(ui, db):
    from pyrogram import enums
    from bot.payments.base import PaymentGatewayError, PaymentGatewayRejected
    p = add_product(name="续期卡", kind="any", price="2.00")
    long_msg = "上游商户账号已被封禁，请联系上游处理 *bold* `x` <b>y</b>\n伪造一行" + "很长" * 200
    ui.gateway.create_exc = PaymentGatewayRejected("易支付下单失败", code=-2, msg=long_msg)
    for uid in (OWNER, 2, ADMIN, USER):
        add_user(uid)
        click(uid, f"pay:t:{p.id}:alipay")
        text = ui.last("edit")[1]
        assert text.startswith("⚠️ 下单失败，请稍后再试。")
        assert ui.edit_kwargs[-1].get("parse_mode") == enums.ParseMode.DISABLED  # msg 里的 Markdown 不会弄坏消息
        if uid == USER:
            assert text == "⚠️ 下单失败，请稍后再试。"
            continue
        assert "code='-2'" in text and "上游商户账号已被封禁" in text
        assert "\n伪造一行" not in text and "\\n伪造一行" in text  # 换行被转义
        assert len(text) < 250  # msg 截断
    # 拒单不计入下单间隔：普通用户马上再点仍会请求网关
    created = len(ui.gateway.created)
    click(USER, f"pay:t:{p.id}:alipay")
    assert len(ui.gateway.created) == created + 1
    # 结果不确定的失败（超时等）：owner 也只看到通用提示，不拼异常文本
    ui.gateway.create_exc = PaymentGatewayError("易支付请求失败 /api/pay/create: TimeoutError")
    add_user(3)
    bot.owners.append(3)
    try:
        click(3, f"pay:t:{p.id}:alipay")
    finally:
        bot.owners.remove(3)
    assert ui.last("edit")[1] == "⚠️ 下单失败，请稍后再试。"


def test_disabled_user_and_switch_off(ui, db, monkeypatch):
    add_user(USER, embyid="e500", lv="c", ex=datetime.now() - timedelta(days=1))
    add_product(kind="renew")
    click(USER, "pay:buy")
    kind, text, alert = ui.last("answer")
    assert alert and "禁用" in text
    assert [e for e in ui.events if e[0] == "edit"] == []
    monkeypatch.setattr(bot, "pay", make_pay(status=False))
    click(USER, "pay:buy")
    assert "未开启" in ui.last("answer")[1]


def test_continue_register_uses_create_dialog(ui, db, monkeypatch, fulfiller):
    add_user(USER)
    p = add_product(kind="register")
    o = run(service.start_order(USER, p.id, "alipay", gateway=ui.gateway)).order
    run(service.handle_paid(o.out_trade_no, "T", "10.00", "alipay", {}, service.SOURCE_NOTIFY))
    created = []

    async def fake_create_user(_, call, stats, paid_order=None):
        created.append((call.from_user.id, stats, paid_order.out_trade_no))

    async def not_busy(uid):
        return False

    monkeypatch.setitem(sys.modules, "bot.modules.panel.member_panel",
                        types.SimpleNamespace(create_user=fake_create_user))
    monkeypatch.setitem(sys.modules, "bot.func_helper.register_queue", types.SimpleNamespace(
        get_register_queue_manager=lambda: types.SimpleNamespace(is_user_busy=not_busy)))
    # 别人点不动
    add_user(501)
    click(501, f"pay:go:{o.out_trade_no}")
    assert created == [] and "不可用" in ui.last("answer")[1]
    click(USER, f"pay:go:{o.out_trade_no}")
    assert created == [(USER, True, o.out_trade_no)]
    # 购买菜单也优先提示继续开号
    click(USER, "pay:buy")
    assert ui.callbacks() == [f"pay:go:{o.out_trade_no}", "members"]


# ---------- 商品管理（owner） ----------

def test_owner_product_management(ui, db):
    ui.replies.append("名称：联调测试\n类型：通用\n时长：1\n价格：0.01\n库存：5")
    click(OWNER, "payp:txt")
    products = db.pay.list_products()
    assert len(products) == 1 and products[0].enabled == 0 and products[0].price == Decimal("0.01")
    pid = products[0].id
    click(OWNER, f"payp:e:{pid}:days")  # 编辑也是按钮：点「♾️ 永久」直接保存
    click(OWNER, next(c for c in ui.callbacks() if c.endswith(":d:p")))
    assert db.pay.get_product(pid).days is None
    click(OWNER, f"payp:tg:{pid}")
    assert db.pay.get_product(pid).enabled == 1
    add_user(USER)
    run(service.start_order(USER, pid, "alipay", gateway=ui.gateway))
    click(OWNER, f"payp:del:{pid}")
    assert "只能下架" in ui.last("answer")[1]
    other = add_product(name="没人买")
    click(OWNER, f"payp:delok:{other.id}")
    assert db.pay.get_product(other.id) is None and db.pay.get_product(pid) is not None


def test_admin_cannot_use_owner_buttons(ui, db, monkeypatch):
    p = add_product(name="不许改")
    monkeypatch.setattr(bot, "pay", make_pay(status=False))
    add_user(USER)
    for data in ("payp:list", f"payp:tg:{p.id}", f"payp:delok:{p.id}", "paycfg:m", "paycfg:st",
                 f"payo:mp:{'0' * 30}", f"payo:mpok:{'0' * 30}"):
        assert click(ADMIN, data) == "pay_owner_only", data
        assert "仅 owner" in ui.last("answer")[1]
    assert bot.pay.status is False and db.pay.get_product(p.id).enabled == 1 and ui.saves == []
    # 普通用户连提示都没有（管理员过滤器不通过）
    assert click(USER, "payo:m") is None and click(USER, "payp:list") is None


# ---------- 支付设置（owner） ----------

def test_owner_pay_settings_v2(ui, monkeypatch):
    def v2(**over):
        data = dict(status=False, version="v2", key=None, merchant_private_key=SecretStr(MERCHANT_PRIVATE_PKCS8),
                    platform_public_key=SecretStr(PLATFORM_PUBLIC))
        data.update(over)
        return make_pay(**data)

    monkeypatch.setattr(gateways, "from_config", REAL_FROM_CONFIG)
    monkeypatch.setattr(bot, "pay", v2(platform_public_key=None))
    click(OWNER, "paycfg:st")
    assert bot.pay.status is False and "平台公钥" in ui.last("answer")[1]
    click(OWNER, "paycfg:m")
    text = ui.last("edit")[1]
    assert "V2" in text and "商户私钥 | 已配置" in text and "平台公钥 | 未配置" in text and "商户密钥" not in text
    # 平台公钥误填成商户公钥：面板提示，打不开总开关
    monkeypatch.setattr(bot, "pay", v2(platform_public_key=SecretStr(MERCHANT_PUBLIC)))
    click(OWNER, "paycfg:m")
    assert "商户公钥" in ui.last("edit")[1]
    click(OWNER, "paycfg:st")
    assert bot.pay.status is False and "商户公钥" in ui.last("answer")[1]
    monkeypatch.setattr(bot, "pay", v2())
    click(OWNER, "paycfg:m")
    text = ui.last("edit")[1]
    assert "平台公钥 | 已配置" in text and "⚠️" not in text
    for secret in (MERCHANT_PRIVATE_PKCS8, PLATFORM_PUBLIC, MERCHANT_PRIVATE_PKCS8[30:60], PLATFORM_PUBLIC[40:70]):
        assert secret not in text
    click(OWNER, "paycfg:st")
    assert bot.pay.status is True


def test_owner_pay_settings(ui, monkeypatch):
    monkeypatch.setattr(bot, "pay", make_pay(status=False, gateway_url=None))
    click(OWNER, "paycfg:st")
    assert bot.pay.status is False and "没配齐" in ui.last("answer")[1]
    monkeypatch.setattr(bot, "pay", make_pay(status=False))
    click(OWNER, "paycfg:m")
    text = ui.last("edit")[1]
    assert "已配置" in text and "TESTKEY" not in text and "https://bot.example.com/pay/notify" in text
    click(OWNER, "paycfg:st")
    assert bot.pay.status is True and ui.saves
    click(OWNER, "paycfg:pt:wxpay")
    assert bot.pay.pay_types == ["alipay"]
    ui.replies.append("30")
    click(OWNER, "paycfg:exp")
    assert bot.pay.order_expire_minutes == 30
    ui.replies.append("0")
    click(OWNER, "paycfg:exp")
    assert bot.pay.order_expire_minutes == 30


# ---------- 订单管理（管理员 / owner） ----------

def test_admin_order_actions(ui, db, fulfiller):
    add_user(USER, embyid="e500", lv="b", ex=datetime.now())
    p = add_product(kind="renew", stock=10)
    o = run(service.start_order(USER, p.id, "alipay", gateway=ui.gateway)).order
    no = o.out_trade_no
    assert click(ADMIN, "payo:m") == "payo_menu"
    click(ADMIN, "payo:l:all:1")
    assert f"payo:v:{no}" in ui.callbacks()
    click(ADMIN, f"payo:v:{no}")
    buttons = ui.callbacks()
    assert f"payo:cl:{no}" in buttons and f"payo:mp:{no}" not in buttons  # 管理员看不到补单
    click(ADMIN, f"payo:gq:{no}")
    assert "未支付" in ui.last("answer")[1]
    click(ADMIN, f"payo:clok:{no}")
    got = db.order.get_order(no)
    assert (got.status, got.operator_tg) == ("cancelled", ADMIN)
    click(OWNER, f"payo:v:{no}")
    assert f"payo:mp:{no}" in ui.callbacks()
    click(OWNER, f"payo:mpok:{no}")
    got = db.order.get_order(no)
    assert (got.status, got.paid_source, got.operator_tg) == ("fulfilled", "manual", OWNER)
    ui.replies.append(str(USER))
    click(ADMIN, "payo:q")
    assert "最近的订单" in ui.last("edit")[1]
    click(ADMIN, "payo:man:1")
    assert "需人工处理" in ui.last("edit")[1]


def test_admin_retry_after_manual(ui, db, fulfiller):
    add_user(USER, embyid="e500", lv="b", ex=datetime.now())
    p = add_product(kind="renew")
    o = run(service.start_order(USER, p.id, "alipay", gateway=ui.gateway)).order
    db.emby.sql_update_emby(db.emby.Emby.tg == USER, embyid=None)
    run(service.handle_paid(o.out_trade_no, "T", "10.00", "alipay", {}, service.SOURCE_NOTIFY))
    assert db.order.get_order(o.out_trade_no).manual_reason == "no_account"
    db.emby.sql_update_emby(db.emby.Emby.tg == USER, embyid="e500-new")
    click(ADMIN, f"payo:rt:{o.out_trade_no}")
    assert "已开通" in ui.last("answer")[1]
    assert db.order.get_order(o.out_trade_no).status == "fulfilled"


def test_commands(ui, db):
    add_user(USER)
    p = add_product()
    o = run(service.start_order(USER, p.id, "alipay", gateway=ui.gateway)).order
    msg = types.SimpleNamespace(from_user=types.SimpleNamespace(id=ADMIN), command=["pay_order", o.out_trade_no])
    run(pa.pay_order_cmd(None, msg))
    assert o.out_trade_no in ui.last("send")[1]
    msg.command = ["pay_orders", "pending", datetime.now().strftime("%Y-%m-%d")]
    run(pa.pay_orders_cmd(None, msg))
    assert "待支付" in ui.last("send")[1]
    msg.command = ["pay_orders", "bad-date"]
    run(pa.pay_orders_cmd(None, msg))
    assert "用法" in ui.last("send")[1]
    assert pa.parse_list_args(["manual", "2"]) == ("manual", None, 2)


# ---------- 长度上限 ----------

def test_panel_texts_fit_caption_limit(ui, db):
    long_name = "超长商品名" * 12
    for i in range(30):
        add_product(name=f"{i}{long_name}"[:64], kind="any", price="99999.99", per_user_limit=9, stock=999)
        db.pay.update_product(i + 1, description="说明🎉" * 80)
    add_user(USER)
    click(USER, "pay:buy")
    assert tg_len(ui.last("edit")[1]) <= CAPTION_LIMIT
    click(OWNER, "payp:list")
    assert tg_len(ui.last("edit")[1]) <= CAPTION_LIMIT
    click(OWNER, "payp:v:1")
    assert tg_len(ui.last("edit")[1]) <= CAPTION_LIMIT
    from bot.sql_helper import Session
    with Session() as session:
        for i in range(60):
            session.add(db.pay.PayOrder(out_trade_no=f"{i:030d}", tg=10 ** 12 + i, product_id=1,
                                        product_name=long_name[:64], product_kind="any", action="renew", days=30,
                                        amount=Decimal("99999.99"), status="paid", manual_reason="stock",
                                        created_at=datetime.now(), paid_at=datetime.now(), fulfill_attempts=0,
                                        fulfill_note="x" * 255))
        session.commit()
    for data in ("payo:l:all:1", "payo:l:paid:3", "payo:man:1", "payo:man:5", f"payo:v:{0:030d}"):
        click(ADMIN, data)
        assert tg_len(ui.last("edit")[1]) <= CAPTION_LIMIT, data
    click(OWNER, "paycfg:m")
    assert tg_len(ui.last("edit")[1]) <= CAPTION_LIMIT


def test_second_owner_in_list_has_owner_rights(ui, db, monkeypatch):
    """conftest 里 owners = [1, 2]：第二个 owner 也能用商品管理、支付设置、手动补单，管理员仍被拒。"""
    second = 2
    assert click(second, "payp:list") == "payp_list"
    monkeypatch.setattr(bot, "pay", make_pay(status=False))
    click(second, "paycfg:st")
    assert bot.pay.status is True
    add_user(USER)
    p = add_product()
    o = run(service.start_order(USER, p.id, "alipay", gateway=ui.gateway)).order
    click(second, f"payo:v:{o.out_trade_no}")
    assert f"payo:mp:{o.out_trade_no}" in ui.callbacks()
    assert click(ADMIN, "payp:list") == "pay_owner_only"


@pytest.mark.parametrize("page", [0, 21, 10**25])
def test_orders_page_clamps_to_available_results(ui, db, page):
    add_user(USER)
    order = run(service.start_order(USER, add_product().id, "alipay", gateway=ui.gateway)).order
    text, _ = pa.list_view("all", page)
    assert "第 1/1 页" in text and order.out_trade_no[-8:] in text
    text, _ = pa.usdt_list_view(page)
    assert "第 1/1 页" in text
