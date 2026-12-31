"""
传给支付平台的商品名称（name）改为不透明编号：DJ + 下单时间 yyyyMMddHHmmss + 6 位随机数字。

覆盖：编号格式；所有商品类型（注册 / 续期 / 通用 / 白名单 / 体验服）下单时网关收到的 name 都是编号、不含商品名，
编号与订单记录一致；复用待支付订单不换编号；V1 / V2 真实网关客户端发出去的 name 是编号且签名正确；回调（V1 MD5、
V2 RSA）带新编号或旧订单的真实商品名都能验签、到账、开通；管理员 /pay_order 与「查人 / 查单」都能按编号（完整、
小写、前缀）查到订单和用户；Bot 内显示仍是真实商品名；迁移文件接在 07 之后。
"""
import re
import sys
import time
import types
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from aioresponses import aioresponses
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

import bot
from bot.func_helper import xs_lookup
from bot.payments import epay_gateway as eg
from bot.payments import epay_v2_gateway as v2
from bot.payments import service
from bot.schemas.schemas import Xserver
from conftest import KEY, ROOT, add_product, add_user, get_user, make_pay, run
from epay_v2_keys import MERCHANT_PRIVATE_PKCS8, PLATFORM_PRIVATE_PKCS1, PLATFORM_PUBLIC

for _name, _path in (("bot.web", ROOT / "bot" / "web"), ("bot.web.api", ROOT / "bot" / "web" / "api")):
    if _name not in sys.modules:
        _mod = types.ModuleType(_name)
        _mod.__path__ = [str(_path)]
        sys.modules[_name] = _mod

from bot.web.api import pay as pay_api  # noqa: E402
from bot.modules.panel import pay_admin_panel as pa  # noqa: E402

DJ_RE = re.compile(r"^DJ\d{20}$")
BASE = "https://pay.example.com"
PLATFORM_KEY = v2.load_private_key(PLATFORM_PRIVATE_PKCS1)
MERCHANT_KEY = v2.load_private_key(MERCHANT_PRIVATE_PKCS8)
REAL_NAME = "游骑兵体验服 7 天"
SID = "test"


def v2_pay(**over):
    data = dict(version="v2", merchant_private_key=SecretStr(MERCHANT_PRIVATE_PKCS8),
                platform_public_key=SecretStr(PLATFORM_PUBLIC), key=None)
    data.update(over)
    return make_pay(**data)


def assert_opaque(name, order):
    assert DJ_RE.match(name), name
    assert name == order.goods_no
    assert name[2:16] == order.created_at.strftime("%Y%m%d%H%M%S")
    assert order.product_name not in name and "天" not in name and "体验" not in name


def renew_order(tg=200, name="续期月卡"):
    add_user(tg, embyid=f"e{tg}", lv="b", ex=datetime.now() + timedelta(days=5))
    p = add_product(name=name, kind="renew", days=30)
    return p


# ---------- 编号格式 ----------

def test_gen_goods_no_format():
    from bot.sql_helper import sql_pay_order
    now = datetime(2026, 12, 15, 21, 53, 42)
    nos = {sql_pay_order.gen_goods_no(now) for _ in range(300)}
    assert all(DJ_RE.match(n) and n.startswith("DJ20261215215342") for n in nos)
    assert len(nos) > 250  # 6 位随机数字
    assert sql_pay_order.GOODS_NO_RE.fullmatch(next(iter(nos)))


@pytest.mark.parametrize("channel", [None, "usdt"])
def test_order_numbers_and_stored_time_share_last_second_of_day(db, monkeypatch, channel):
    # MySQL 5.7 写入 DATETIME 时会把 .500000 及以上进位，午夜可能导致订单跨日。
    instant = datetime(2026, 12, 31, 23, 59, 59, 900000)

    class Clock(datetime):
        @classmethod
        def now(cls):
            return instant

    monkeypatch.setattr(db.order, "datetime", Clock)
    product = add_product(kind="register")
    status, order = db.order.create_order(300, product.id, "register", pay_channel=channel)
    assert status == db.order.CREATE_OK
    stored = db.order.get_order(order.out_trade_no)
    assert stored.created_at == instant.replace(microsecond=0)
    assert stored.out_trade_no.startswith("20261231235959")
    assert stored.goods_no.startswith("DJ20261231235959")


# ---------- 下单：所有商品类型都传编号 ----------

@pytest.mark.parametrize("kind,has_account,lv", [
    ("register", False, "d"), ("renew", True, "b"), ("any", False, "d"), ("any", True, "b"),
    ("whitelist", True, "b"), ("whitelist", False, "d"),
])
def test_gateway_gets_opaque_name_for_every_kind(db, pay, gateway, kind, has_account, lv):
    tg = 300
    add_user(tg, embyid="e300" if has_account else None, lv=lv,
             ex=datetime.now() + timedelta(days=5) if has_account else None)
    p = add_product(name=REAL_NAME, kind=kind, days=None if kind == "whitelist" else 7, price="3.00")
    started = run(service.start_order(tg, p.id, "alipay", gateway=gateway))
    sent = gateway.created[0]
    order = db.order.get_order(started.order.out_trade_no)
    assert_opaque(sent["name"], order)
    assert started.order.goods_no == order.goods_no
    assert order.product_name == REAL_NAME  # Bot 内照旧用真实商品名


def test_xserver_product_gets_opaque_name(db, pay, gateway, monkeypatch):
    from bot.sql_helper import sql_pay, sql_xserver
    xc = Xserver(id=SID, name="游骑兵体验服", url="http://t:8096", api="K", line="http://t.line",
                 all_user=5, all_user_open=5, allow_reopen=False)
    monkeypatch.setattr(bot, "config", type("C", (), {"xservers": [xc]})())
    sql_xserver.xquota_ensure(SID, 5, 5)
    p = sql_pay.create_product(REAL_NAME, "xs_register", 7, Decimal("3.00"), enabled=True, server_id=SID)
    add_user(501, embyid="e501", lv="b", ex=datetime.now() + timedelta(days=9))
    started = run(service.start_order(501, p.id, "alipay", gateway=gateway))
    assert started.order.action == "xs_register"
    assert_opaque(gateway.created[0]["name"], db.order.get_order(started.order.out_trade_no))
    assert SID not in gateway.created[0]["name"]


def test_reused_pending_order_keeps_goods_no(db, pay, gateway):
    p = renew_order(301)
    first = run(service.start_order(301, p.id, "alipay", gateway=gateway))
    again = run(service.start_order(301, p.id, "alipay", gateway=gateway))
    assert again.reused and again.order.goods_no == first.order.goods_no
    assert len(gateway.created) == 1


def test_each_order_gets_its_own_goods_no(db, pay, gateway):
    nos = set()
    for tg in range(400, 405):
        p = renew_order(tg)
        nos.add(run(service.start_order(tg, p.id, "alipay", gateway=gateway)).order.goods_no)
    assert len(nos) == 5 and all(DJ_RE.match(n) for n in nos)


def test_missing_goods_no_never_falls_back_to_real_name(db, pay, gateway, monkeypatch):
    p = renew_order(302)
    monkeypatch.setattr(db.order, "gen_goods_no", lambda now=None: None)
    with pytest.raises(service.PaymentError):
        run(service.start_order(302, p.id, "alipay", gateway=gateway))
    assert gateway.created == []
    assert db.order.get_user_orders(302)[0].status == "failed"


# ---------- 真实网关客户端：发出去的 name 和签名 ----------

def test_v2_gateway_sends_opaque_name_signed(db, monkeypatch):
    monkeypatch.setattr(bot, "pay", v2_pay())
    p = renew_order(303, name=REAL_NAME)
    gw = v2.EpayV2Gateway(BASE, "1001", MERCHANT_PRIVATE_PKCS8, PLATFORM_PUBLIC, timeout=3)
    resp = {"code": 0, "trade_no": "T1", "pay_type": "qrcode", "pay_info": "weixin://wxpay/bizpayurl?pr=x",
            "timestamp": str(int(time.time()))}
    resp["sign"] = v2.sign(resp, PLATFORM_KEY)
    resp["sign_type"] = "RSA"
    with aioresponses() as m:
        m.post(BASE + "/api/pay/create", payload=resp)
        started = run(service.start_order(303, p.id, "alipay", gateway=gw))
        sent = next(iter(m.requests.values()))[0].kwargs["data"]
    order = db.order.get_order(started.order.out_trade_no)
    assert_opaque(sent["name"], order)
    assert f"name={order.goods_no}" in v2.build_sign_string(sent)
    assert v2.verify(sent, MERCHANT_KEY.public_key())
    assert not any(REAL_NAME in str(v) for v in sent.values())
    assert order.status == "pending" and order.pay_kind == "qrcode"


def test_v1_gateway_sends_opaque_name_signed(db, pay):
    p = renew_order(304, name=REAL_NAME)
    gw = eg.EpayGateway(BASE, "1001", KEY, timeout=3)
    with aioresponses() as m:
        m.post(BASE + "/mapi.php", payload={"code": 1, "trade_no": "T1", "qrcode": "weixin://wxpay/bizpayurl?pr=x"})
        started = run(service.start_order(304, p.id, "alipay", gateway=gw))
        sent = next(iter(m.requests.values()))[0].kwargs["data"]
    order = db.order.get_order(started.order.out_trade_no)
    assert_opaque(sent["name"], order)
    assert sent["sign"] == eg.sign(sent, KEY)
    assert not any(REAL_NAME in str(v) for v in sent.values())


# ---------- 回调：新编号、旧订单的真实商品名都能验签到账 ----------

@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(pay_api.route, prefix="/pay")
    return TestClient(app)


def _notify(version, no, money, name):
    params = {"pid": "1001", "trade_no": "2026121512000012345", "out_trade_no": no, "type": "alipay",
              "name": name, "money": money, "trade_status": "TRADE_SUCCESS"}
    if version == "v2":
        params["timestamp"] = str(int(time.time()))
        params["sign"] = v2.sign(params, PLATFORM_KEY)
        params["sign_type"] = "RSA"
    else:
        params["sign"] = eg.sign(params, KEY)
        params["sign_type"] = "MD5"
    return params


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.parametrize("old_order", [False, True])
def test_notify_with_new_or_old_name(db, monkeypatch, client, gateway, fulfiller, messages, version, old_order):
    cfg = v2_pay() if version == "v2" else make_pay()
    monkeypatch.setattr(bot, "pay", cfg)
    pay_api._verifier_cache.clear()
    p = renew_order(200, name=REAL_NAME)
    o = run(service.start_order(200, p.id, "alipay", gateway=gateway)).order
    if old_order:  # 模拟上线前下的单：没有编号，当时传给平台的是真实商品名
        db.order._simple_update(o.out_trade_no, "测试", goods_no=None)
        name = REAL_NAME
    else:
        name = o.goods_no
    params = _notify(version, o.out_trade_no, str(o.amount), name)
    for _ in range(2):  # 平台重推：幂等
        r = client.post("/pay/notify", data=params)
        assert r.status_code == 200 and r.text == "success"
    order = db.order.get_order(o.out_trade_no)
    assert order.status == "fulfilled" and order.paid_source == "notify"
    assert get_user(200).ex > datetime.now() + timedelta(days=30)
    paid = [m[1] for m in messages if "已收到付款" in m[1]]
    assert len(paid) == 1 and REAL_NAME in paid[0]  # 给用户看的仍是真实商品名
    assert order.goods_no == (None if old_order else o.goods_no)
    # 篡改 name 后验签失败
    other = run(service.start_order(201, renew_order(201).id, "alipay", gateway=gateway)).order
    forged = {**_notify(version, other.out_trade_no, str(other.amount), other.goods_no), "name": REAL_NAME}
    assert client.post("/pay/notify", data=forged).status_code == 400
    assert db.order.get_order(other.out_trade_no).status == "pending"


# ---------- 管理员按编号查 ----------

def _two_orders(db, gateway):
    pa_, pb = renew_order(210, name=REAL_NAME), renew_order(211, name=REAL_NAME)
    a = run(service.start_order(210, pa_.id, "alipay", gateway=gateway)).order
    b = run(service.start_order(211, pb.id, "alipay", gateway=gateway)).order
    return a, b


def test_pay_order_lookup_by_goods_no(db, pay, gateway):
    a, b = _two_orders(db, gateway)
    for q in (a.goods_no, a.goods_no.lower(), f"  {a.goods_no} "):
        order, orders = pa.lookup(q)
        assert orders is None and (order.out_trade_no, order.tg) == (a.out_trade_no, 210), q
    order, orders = pa.lookup(a.goods_no[:10])  # DJ + 年月日：前缀命中两笔 → 列表
    assert order is None and {o.out_trade_no for o in orders} == {a.out_trade_no, b.out_trade_no}
    assert pa.lookup("DJ20000101000000000000") == (None, None)
    # 30 位订单号和 TG ID 照旧
    assert pa.lookup(a.out_trade_no)[0].out_trade_no == a.out_trade_no
    assert [o.out_trade_no for o in pa.lookup("210")[1]] == [a.out_trade_no]
    assert pa.lookup_title(a.goods_no[:10]).startswith("商品编号")


def test_pay_order_detail_and_command(db, pay, gateway, monkeypatch):
    a, _ = _two_orders(db, gateway)
    text = pa.order_detail_text(db.order.get_order(a.out_trade_no))
    assert a.goods_no in text and REAL_NAME in text
    sent = []

    async def fake_send(msg, text, buttons=None, *args, **kw):
        sent.append(text)

    monkeypatch.setattr(pa, "sendMessage", fake_send)
    msg = types.SimpleNamespace(from_user=types.SimpleNamespace(id=9), command=["pay_order", a.goods_no])
    run(pa.pay_order_cmd(None, msg))
    assert a.out_trade_no in sent[-1] and "tg://user?id=210" in sent[-1]
    msg.command = ["pay_order", "DJ20000101000000000000"]
    run(pa.pay_order_cmd(None, msg))
    assert "没找到" in sent[-1] and "DJ" in sent[-1]


def test_old_order_without_goods_no(db, pay, gateway):
    a, _ = _two_orders(db, gateway)
    db.order._simple_update(a.out_trade_no, "测试", goods_no=None)
    old = db.order.get_order(a.out_trade_no)
    assert "旧订单" in pa.order_detail_text(old)
    assert pa.lookup(a.out_trade_no)[0].out_trade_no == a.out_trade_no
    assert pa.lookup(a.goods_no) == (None, None)
    assert db.order.find_orders_by_goods_no("") == [] and db.order.find_orders_by_goods_no("XX123") == []


def test_xs_lookup_finds_user_by_goods_no(db, pay, gateway, monkeypatch):
    monkeypatch.setattr(bot, "config", type("C", (), {"xservers": []})())
    old = xs_lookup.set_profile_fetcher(None)
    try:
        a, b = _two_orders(db, gateway)
        for q in (a.goods_no, a.goods_no.lower()):
            res = run(xs_lookup.search(q, live=False))
            assert list(res.hits) == [210], q
            assert "平台商品编号" in res.hits[210][0]
        res = run(xs_lookup.search(a.goods_no[:10], live=False))
        assert set(res.hits) == {210, 211}
        block = xs_lookup.order_block(db.order.get_order(a.out_trade_no))
        assert a.goods_no in block and REAL_NAME in block
    finally:
        xs_lookup.set_profile_fetcher(old)


# ---------- 迁移 ----------

def test_migration_08_follows_07_and_has_single_child():
    versions = ROOT / "bot/sql_helper/alembic/versions"
    text = (versions / "20261215_08_add_pay_goods_no.py").read_text(encoding="utf-8")
    assert 'down_revision = "20261213_07"' in text and 'revision = "20261215_08"' in text
    assert "ADD COLUMN `goods_no` VARCHAR(32) NULL" in text and "CREATE UNIQUE INDEX" in text
    children = []
    for f in versions.glob("*.py"):
        m = re.search(r'^down_revision = "([^"]+)"', f.read_text(encoding="utf-8"), re.M)
        if m and m.group(1) == "20261215_08":
            children.append(f.name)
    assert children == ["20261217_09_add_pay_usdt.py"]  # 之后只接了 USDT 的 09，没有分叉
