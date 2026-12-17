"""
USDT 面板：商品页按最低金额显示「💲 USDT」→ 选网络 → 私聊收款信息；管理端 USDT 设置全部是按钮（开关、网络、
多付 / 少付、最低金额、有效分钟、测试连接），USDT 订单列表和订单详情显示网络、数额、地址、交易哈希。
"""
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

import bot
from bot.payments import gateways, qr_messages, service, usdt_service
from conftest import add_product, add_user, make_pay, run
from test_pay_panels import OWNER, ADMIN, USER, QrClient, Recorder, click
from test_pay_usdt import TRC, TRON_ADDR, TX, FakeBEpusdt, usdt_cfg

from bot.modules.panel import pay_admin_panel as pa  # noqa: E402
from bot.modules.panel import pay_panel as pp  # noqa: E402


@pytest.fixture
def uui(monkeypatch, db, gateway):
    cfg = make_pay(usdt=usdt_cfg())
    monkeypatch.setattr(bot, "pay", cfg)
    rec = Recorder()
    for mod in (pp, pa):
        monkeypatch.setattr(mod, "callAnswer", rec.answer)
        monkeypatch.setattr(mod, "editMessage", rec.edit)
        if hasattr(mod, "callListen"):
            monkeypatch.setattr(mod, "callListen", rec.listen)
    monkeypatch.setattr(gateways, "from_config", lambda c, **kw: gateway)
    fake = FakeBEpusdt()
    monkeypatch.setattr(usdt_service, "gateway_from_config", lambda pay=None: fake)
    saves = []
    monkeypatch.setattr(pa, "save_config", lambda: saves.append(1))
    qr = QrClient()
    captions = []
    orig_send = qr.send_photo

    async def send_photo(chat_id, photo, caption=None, reply_markup=None):
        captions.append((caption, reply_markup))
        return await orig_send(chat_id, photo, caption=caption, reply_markup=reply_markup)

    qr.send_photo = send_photo
    old_getter = qr_messages.set_client_getter(lambda: qr)
    old_retirer = service.set_qr_retirer(qr_messages.retire_order_qr)
    rec.qr, rec.saves, rec.bep, rec.cfg, rec.captions = qr, saves, fake, cfg, captions
    yield rec
    qr_messages.set_client_getter(old_getter)
    service.set_qr_retirer(old_retirer)


def test_user_usdt_flow(uui, db):
    add_user(USER, embyid="e500", lv="b", ex=datetime.now() + timedelta(days=3))
    cheap = add_product(name="月卡", kind="renew", days=30, price="10.00")
    good = add_product(name="季卡", kind="renew", days=90, price="60.00")
    click(USER, f"pay:p:{cheap.id}")
    assert "pay:u:" not in " ".join(uui.callbacks())  # 低于 50 元不显示 USDT
    click(USER, f"pay:p:{good.id}")
    assert uui.callbacks() == [f"pay:t:{good.id}:alipay", f"pay:t:{good.id}:wxpay", f"pay:u:{good.id}", "pay:buy"]

    assert click(USER, f"pay:u:{good.id}") == "pay_usdt_network"
    assert uui.callbacks() == [f"pay:uc:{good.id}:usdt.trc20", f"pay:uc:{good.id}:usdt.bep20",
                               f"pay:uc:{good.id}:usdt.polygon", f"pay:uc:{good.id}:usdt.solana", f"pay:p:{good.id}"]
    net_text = uui.last("edit")[1]  # 用户侧只说按汇率换算，不出现多付 / 少付 / 市价 / 百分比
    assert "按下单时的汇率把 60.00 元换算成 USDT" in net_text
    assert not any(w in net_text for w in ("多付", "少付", "市价", "上浮", "下浮", "%"))
    # 选网络按钮每行一个、文字短（手机窄屏不截断），网络全称放正文
    kb = uui.last("edit")[2].inline_keyboard
    assert [[b.text for b in row] for row in kb[:-1]] == [["TRC20 · 波场 TRON"], ["BEP20 · BSC"], ["Polygon"], ["Solana"]]
    assert "USDT · TRC20（波场 TRON）" in net_text and "USDT · Polygon（Polygon PoS）" in net_text

    assert click(USER, f"pay:uc:{good.id}:{TRC}") == "pay_usdt_create"
    o = db.order.get_user_orders(USER)[0]
    assert o.pay_channel == "usdt" and o.qr_message_id == 1001
    caption, markup = uui.captions[-1]
    assert TRON_ADDR in caption and "7.07" in caption and "TRC20" in caption
    assert "收款信息已发送" in uui.last("edit")[1] and "7.07" in uui.last("edit")[1]

    # 再点同一条链：旧收款信息删除，重发同一订单
    click(USER, f"pay:uc:{good.id}:{TRC}")
    assert ("delete", USER, 1001) in uui.qr.calls and db.order.get_order(o.out_trade_no).qr_message_id == 1002
    assert len(uui.bep.created) == 1

    click(USER, f"pay:x:{o.out_trade_no}")
    assert db.order.get_order(o.out_trade_no).status == "cancelled"


def test_user_usdt_hidden_when_switch_off_or_chain_disabled(uui, db):
    add_user(USER, embyid="e500", lv="b", ex=datetime.now() + timedelta(days=3))
    good = add_product(name="季卡", kind="renew", days=90, price="60.00")
    uui.cfg.usdt.status = False
    click(USER, f"pay:p:{good.id}")
    assert f"pay:u:{good.id}" not in uui.callbacks()
    click(USER, f"pay:u:{good.id}")  # 旧按钮：弹提示，不下单
    assert "暂不可用" in uui.last("answer")[1]
    uui.cfg.usdt.status = True
    click(USER, f"pay:uc:{good.id}:usdc.trc20")  # 没启用的链：下单时拒绝
    assert "暂不可用" in uui.last("edit")[1] and uui.bep.created == []


def test_owner_usdt_settings_buttons(uui):
    u = uui.cfg.usdt
    assert click(OWNER, "paycfg:m") == "paycfg_menu"
    assert "paycfg:u" in uui.callbacks()
    click(OWNER, "paycfg:u")
    text = uui.last("edit")[1]
    assert "用户多付 2%" in text and "50.00 元" in text and "已配置" in text and "bepusdt-test-token" not in text
    assert "paycfg:uc:usdt.trc20" in uui.callbacks()
    chain_rows = [[b.text for b in row] for row in uui.last("edit")[2].inline_keyboard
                  if row[0].callback_data.startswith("paycfg:uc:")]
    assert chain_rows == [["✅ TRC20", "✅ BEP20"], ["✅ Polygon", "✅ Solana"]]

    click(OWNER, "paycfg:uc:usdt.solana")
    assert "usdt.solana" not in u.trade_types and uui.saves
    click(OWNER, "paycfg:uc:usdt.solana")
    assert u.enabled_trade_types()[-1] == "usdt.solana"

    click(OWNER, "paycfg:umk")
    assert "paycfg:umk:-2" in uui.callbacks() and "rate" not in uui.last("edit")[1].lower()
    click(OWNER, "paycfg:umk:5")
    assert u.markup_percent == Decimal("5") and u.rate_param() == "~0.9524"
    click(OWNER, "paycfg:umk:-2")
    assert u.markup_percent == Decimal("-2") and "少付 2%" in uui.last("edit")[1]
    click(OWNER, "paycfg:umk:7")
    assert u.markup_percent == Decimal("-2")  # 不在选项里的值不接受

    click(OWNER, "paycfg:umin:100")
    assert u.min_amount == Decimal("100")
    uui.replies.append("88.8")
    click(OWNER, "paycfg:umin:in")
    assert u.min_amount == Decimal("88.80")
    uui.replies.append("abc")
    click(OWNER, "paycfg:umin:in")
    assert u.min_amount == Decimal("88.80") and "请输入" in uui.last("edit")[1]

    click(OWNER, "paycfg:uexp")
    assert [len(row) for row in uui.last("edit")[2].inline_keyboard] == [3, 2, 1]  # 三个一行 + 返回
    click(OWNER, "paycfg:uexp:45")
    assert u.expire_minutes == 45

    click(OWNER, "paycfg:ust")
    assert u.status is False
    click(OWNER, "paycfg:ust")
    assert u.status is True
    click(OWNER, "paycfg:uck")
    assert "令牌正确" in uui.last("answer")[1]


def test_owner_cannot_enable_usdt_without_config(uui):
    u = uui.cfg.usdt
    u.status = False
    u.api_token = None
    click(OWNER, "paycfg:ust")
    assert u.status is False and "没配齐" in uui.last("answer")[1]


def test_admin_cannot_change_usdt_settings(uui):
    click(ADMIN, "paycfg:ust")
    assert uui.cfg.usdt.status is True and "仅 owner" in uui.last("answer")[1]


def test_admin_usdt_order_list_and_detail(uui, db):
    add_user(USER, embyid="e500", lv="b", ex=datetime.now() + timedelta(days=3))
    good = add_product(name="季卡", kind="renew", days=90, price="60.00")
    started = run(service.start_order(USER, good.id, TRC))
    no = started.order.out_trade_no
    uui.bep.set_status(started.order.trade_no, 2)
    from bot.payments.usdt_service import confirm_usdt
    run(confirm_usdt(db.order.get_order(no)))
    assert click(ADMIN, "payo:lu:1") == "payo_usdt_list"
    text = uui.last("edit")[1]
    assert "USDT · TRC20 7.07" in text and TX[-10:] in text and f"payo:v:{no}" in uui.callbacks()
    click(ADMIN, f"payo:v:{no}")
    detail = uui.last("edit")[1]
    assert "波场 TRON · TRC20" in detail and "实收 | 7.07 USDT" in detail and TRON_ADDR in detail and TX in detail
    assert "tronscan.org" in detail
    click(ADMIN, f"payo:gq:{no}")
    assert "支付成功" in uui.last("answer")[1]


def test_xs_lookup_finds_usdt_order_by_hash(uui, db):
    from bot.func_helper import xs_lookup
    add_user(USER, embyid="e500", lv="b", ex=datetime.now() + timedelta(days=3))
    good = add_product(name="季卡", kind="renew", days=90, price="60.00")
    started = run(service.start_order(USER, good.id, TRC))
    uui.bep.set_status(started.order.trade_no, 2)
    from bot.payments.usdt_service import confirm_usdt
    run(confirm_usdt(db.order.get_order(started.order.out_trade_no)))
    res = run(xs_lookup.search(TX[:16], live=False))
    assert USER in res.hits
    block = xs_lookup.order_block(db.order.get_order(started.order.out_trade_no))
    assert "USDT · TRC20 7.07" in block and TX in block
