"""
USDT（自建 BEpusdt）付款方式：签名（含 Go %v 数字格式）、回调验签 / 金额 / 订单号 / 地址校验、查单二次确认、重复回调幂等、
超时回调、等区块确认不关单、开关 / 链 / 最低金额、汇率浮动换算、复用规则、对账覆盖 USDT 订单、真实网关类对接模拟服务端、
用户面板 / 管理面板按钮。
"""
import asyncio
import json
import sys
import types
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

import bot
from bot.payments import bepusdt_gateway as bg
from bot.payments import reconcile, service, usdt_service
from bot.payments.base import PaymentGatewayError, PaymentGatewayRejected
from bot.payments.bepusdt_gateway import UsdtTrade
from conftest import FakeGateway, ROOT, add_product, add_user, get_user, make_pay, run

for _name, _path in (("bot.web", ROOT / "bot" / "web"), ("bot.web.api", ROOT / "bot" / "web" / "api")):
    if _name not in sys.modules:
        _mod = types.ModuleType(_name)
        _mod.__path__ = [str(_path)]
        sys.modules[_name] = _mod

from bot.web.api import pay as pay_api  # noqa: E402

TOKEN = "bepusdt-test-token"
TRC = "usdt.trc20"
TRON_ADDR = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
EVM_ADDR = "0x000000000000000000000000000000000000dEaD"
TX = "12ef6267b42e43959795cf31808d0cc72b3d0a48953ed19c61d4b6665a341d10"


class FakeBEpusdt:
    """假 BEpusdt：create_transaction 记录参数并返回收款信息；query_trade 按 trade_id 返回当前状态。"""

    def __init__(self, crypto="7.07"):
        self.crypto = crypto
        self.created = []
        self.trades = {}
        self.query_calls = []
        self.create_exc = None
        self.query_exc = None
        self.n = 0

    async def create_transaction(self, **kw):
        self.created.append(kw)
        if self.create_exc:
            raise self.create_exc
        self.n += 1
        tid = f"TID{self.n:015d}"
        addr = EVM_ADDR if kw["trade_type"] != TRC else TRON_ADDR
        t = UsdtTrade(trade_id=tid, order_id=kw["order_id"], trade_type=kw["trade_type"], status=1,
                      money=Decimal(kw["amount"]), crypto_amount=self.crypto, address=addr,
                      expiration_seconds=kw["timeout_seconds"], raw={"trade_id": tid})
        self.trades[tid] = t
        return t

    def set_status(self, trade_id, status, tx=TX, **over):
        t = self.trades[trade_id]
        fields = dict(trade_id=t.trade_id, order_id=t.order_id, trade_type=t.trade_type, status=status, money=t.money,
                      crypto_amount=t.crypto_amount, address=t.address, tx_hash=tx if status == 2 else None,
                      raw={"trade_id": t.trade_id, "status": status})
        fields.update(over)
        self.trades[trade_id] = UsdtTrade(**fields)

    async def query_trade(self, trade_id):
        self.query_calls.append(trade_id)
        if self.query_exc:
            raise self.query_exc
        if trade_id not in self.trades:
            raise PaymentGatewayError("order not found")
        return self.trades[trade_id]

    async def check_token(self):
        return True


def usdt_cfg(**over):
    data = dict(status=True, api_url="http://bepusdt:8080", api_token=SecretStr(TOKEN),
                notify_url="http://embyboss:8838/pay/usdt/notify")
    data.update(over)
    return data


@pytest.fixture
def upay(monkeypatch):
    cfg = make_pay(usdt=usdt_cfg())
    monkeypatch.setattr(bot, "pay", cfg)
    return cfg


@pytest.fixture
def bep(monkeypatch):
    fake = FakeBEpusdt()
    monkeypatch.setattr(usdt_service, "gateway_from_config", lambda pay=None: fake)
    return fake


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(pay_api.route, prefix="/pay")
    return TestClient(app)


def renew_usdt_order(db, bep, tg=300, price="60.00", trade_type=TRC, ex=None):
    add_user(tg, embyid=f"e{tg}", lv="b", ex=ex or datetime.now() + timedelta(days=5))
    p = add_product(name="季卡", kind="renew", days=90, price=price)
    started = run(service.start_order(tg, p.id, trade_type))
    db.order.set_qr_message(started.order.out_trade_no, tg, 777)
    return db.order.get_order(started.order.out_trade_no), started


def notify_body(order, status=2, token=TOKEN, amount=None, actual=None, addr=None, tid=None, tx=TX, raw_amount=None):
    """按 BEpusdt 的方式拼回调：amount 是 JSON 数字（float64），actual_amount 是字符串，签名按 Go %v。"""
    body = {
        "trade_id": tid or order.trade_no,
        "order_id": order.out_trade_no,
        "amount": float(amount if amount is not None else order.amount),
        "actual_amount": actual or order.crypto_amount,
        "token": addr or order.crypto_address,
        "block_transaction_id": tx if status == 2 else (tid or order.trade_no),
        "status": status,
    }
    body["signature"] = bg.sign(body, token)
    text = json.dumps(body)
    if raw_amount is not None:  # 直接替换 JSON 里的数字原文（如 60 → 60.0 / 6e1），签名不变
        text = text.replace(f'"amount": {json.dumps(body["amount"])}', f'"amount": {raw_amount}')
    return text


def post(client, text):
    return client.post("/pay/usdt/notify", content=text.encode(), headers={"Content-Type": "application/json"})


# ---------- 签名 ----------

@pytest.mark.parametrize("value,expected", [
    (50.0, "50"), (28.88, "28.88"), (59.9, "59.9"), (42, "42"), (1800, "1800"), (123456.0, "123456"),
    (999999.0, "999999"), (1e6, "1e+06"), (1234567.0, "1.234567e+06"), (0.0001, "0.0001"), (0.00001, "1e-05"),
    (99999.99, "99999.99"), (0.1, "0.1"), (2, "2"), (-3.5, "-3.5"), (0, "0"),
])
def test_go_float_text_matches_go_v_format(value, expected):
    assert bg.go_float_text(value) == expected


def test_sign_matches_official_doc_example():
    params = {"order_id": "20220201030210321", "amount": 42, "notify_url": "http://example.com/notify",
              "redirect_url": "http://example.com/redirect"}
    assert bg.sign(params, "epusdt_password_xasddawqe") == "1cd4b52df5587cfb1968b0c0c6e156cd"


def test_sign_skips_empty_and_signature_and_formats_like_go():
    params = {"b": "", "a": None, "amount": 50.0, "timeout": 900, "flag": True, "signature": "x", "n": "N"}
    assert bg.build_sign_string(params) == "amount=50&flag=true&n=N&timeout=900"
    # 数字原文：60.00 / 6e1 在 Go 里都是 float64 60
    assert bg.build_sign_string({"amount": bg.JsonNumber("60.00")}) == "amount=60"
    assert bg.build_sign_string({"amount": bg.JsonNumber("6e1")}) == "amount=60"


def test_parse_notify_accepts_valid_and_rejects_tampered():
    body = {"trade_id": "T1", "order_id": "O1", "amount": 28.88, "actual_amount": "4.25", "token": TRON_ADDR,
            "block_transaction_id": TX, "status": 2}
    body["signature"] = bg.sign(body, TOKEN)
    raw = json.dumps(body).encode()
    got = bg.parse_notify(raw, TOKEN)
    assert got is not None and bg.to_decimal(got["amount"]) == Decimal("28.88")
    assert bg.parse_notify(raw, "other-token") is None
    assert bg.parse_notify(raw.replace(b"28.88", b"0.01"), TOKEN) is None
    assert bg.parse_notify(raw.replace(b'"4.25"', b'"0.01"'), TOKEN) is None
    assert bg.parse_notify(b"not json", TOKEN) is None
    assert bg.parse_notify(b"[1,2]", TOKEN) is None
    nosig = dict(body)
    nosig.pop("signature")
    assert bg.parse_notify(json.dumps(nosig).encode(), TOKEN) is None


def test_tx_hash_from_url():
    assert bg.tx_hash_from_url(f"https://tronscan.org/#/transaction/{TX}", "TID1") == TX
    assert bg.tx_hash_from_url("https://tronscan.org/#/transaction/TID000000000000001", "TID000000000000001") is None
    assert bg.tx_hash_from_url("", "x") is None


# ---------- 配置 ----------

def test_usdt_config_defaults_validation_and_rate():
    from bot.schemas.schemas import Pay, PayUsdt
    p = Pay()
    assert p.usdt.status is False and p.usdt.trade_types == ["usdt.trc20", "usdt.bep20", "usdt.polygon", "usdt.solana"]
    assert p.usdt.min_amount == Decimal("50") and p.usdt.markup_percent == Decimal("2") and p.usdt.expire_minutes == 30
    assert not p.usdt.configured()
    assert PayUsdt(markup_percent=2).rate_param() == "~0.9804"     # 多付 2%
    assert PayUsdt(markup_percent=0).rate_param() == "~1"          # 按市价
    assert PayUsdt(markup_percent=-2).rate_param() == "~1.0204"    # 少付 2%
    assert PayUsdt(markup_percent=5).rate_param() == "~0.9524"
    from bot.schemas.usdt_chains import button_label, short_label
    assert button_label("usdt.erc20") == "ERC20 · 以太坊" and button_label("usdc.trc20") == "USDC · TRC20 · 波场 TRON"
    assert short_label("usdt.bep20") == "BEP20" and short_label("usdc.base") == "USDC Base"
    assert button_label("foo.bar") == short_label("foo.bar") == "foo.bar"
    for bad in (dict(trade_types=["usdt.foo"]), dict(expire_minutes=2), dict(expire_minutes=61),
                dict(markup_percent=99), dict(min_amount=-1), dict(min_amount="abc")):
        with pytest.raises(ValueError):
            PayUsdt(**bad)
    u = PayUsdt(api_token="  secret-token  ", trade_types=["usdt.trc20"])
    assert u.api_token_value() == "secret-token" and "secret-token" not in repr(u)
    assert u.enabled_trade_types() == ["usdt.trc20"]


def test_usdt_config_json_roundtrip_and_old_config():
    from bot.schemas.schemas import Pay
    p = make_pay(usdt=usdt_cfg(min_amount="88.5", markup_percent=3))
    dumped = p.model_dump(mode="json")
    assert dumped["usdt"]["api_token"] == TOKEN  # 写回 config.json 时还原明文
    assert dumped["usdt"]["min_amount"] == 88.5 and dumped["usdt"]["markup_percent"] == 3
    assert Pay(**json.loads(json.dumps(dumped))).usdt.min_amount == Decimal("88.50")
    old = Pay(**{"status": True, "pay_types": ["alipay"]})  # 老配置没有 usdt 段
    assert old.usdt.status is False
    assert TOKEN not in repr(p) and TOKEN not in str(p)


def test_usdt_offered_threshold_and_switches(upay):
    assert service.usdt_offered(Decimal("50.00"), upay)
    assert not service.usdt_offered(Decimal("49.99"), upay)
    upay.usdt.min_amount = Decimal("0")
    assert service.usdt_offered(Decimal("0.01"), upay)
    upay.usdt.status = False
    assert not service.usdt_offered(Decimal("100"), upay)
    upay.usdt.status = True
    upay.usdt.trade_types = []
    assert not service.usdt_offered(Decimal("100"), upay)
    upay.usdt.trade_types = [TRC]
    upay.status = False
    assert not service.usdt_offered(Decimal("100"), upay)


# ---------- 下单 ----------

def test_start_order_passes_rate_timeout_goods_no(db, upay, bep):
    upay.usdt.markup_percent = Decimal("2")
    upay.usdt.expire_minutes = 30
    o, started = renew_usdt_order(db, bep)
    kw = bep.created[-1]
    assert kw["rate"] == "~0.9804" and kw["timeout_seconds"] == 1800 and kw["trade_type"] == TRC
    assert kw["name"] == o.goods_no and kw["name"].startswith("DJ") and "季卡" not in kw["name"]
    assert kw["amount"] == Decimal("60.00") and kw["notify_url"] == "http://embyboss:8838/pay/usdt/notify"
    assert o.pay_channel == "usdt" and o.pay_type == TRC and o.trade_no == "TID000000000000001"
    assert o.crypto_address == TRON_ADDR and o.crypto_amount == "7.07" and o.pay_kind == "crypto"
    assert started.result.value == TRON_ADDR
    assert abs((started.expire_at - o.created_at) - timedelta(minutes=30)) < timedelta(seconds=1)


def test_start_order_refusals(db, upay, bep):
    add_user(301, embyid="e301", lv="b", ex=datetime.now() + timedelta(days=3))
    cheap = add_product(name="月卡", kind="renew", days=30, price="10.00")
    good = add_product(name="季卡", kind="renew", days=90, price="60.00")
    with pytest.raises(service.OrderRefused, match="元及以上"):
        run(service.start_order(301, cheap.id, TRC))
    with pytest.raises(service.OrderRefused, match="USDT 付款暂不可用"):
        run(service.start_order(301, good.id, "usdc.trc20"))  # 没启用的链
    upay.usdt.status = False
    with pytest.raises(service.OrderRefused, match="USDT 付款暂不可用"):
        run(service.start_order(301, good.id, TRC))
    upay.usdt.status = True
    upay.status = False
    with pytest.raises(service.OrderRefused):
        run(service.start_order(301, good.id, TRC))
    assert bep.created == [] and db.order.get_user_orders(301) == []


def test_usdt_does_not_need_epay_config(db, monkeypatch, bep):
    cfg = make_pay(gateway_url=None, pid=None, key=None, notify_domain=None, usdt=usdt_cfg())
    monkeypatch.setattr(bot, "pay", cfg)
    o, _ = renew_usdt_order(db, bep)
    assert o.status == "pending" and o.crypto_amount == "7.07"


def test_gateway_reject_and_error_close_order(db, upay, bep):
    add_user(302, embyid="e302", lv="b", ex=datetime.now() + timedelta(days=3))
    p = add_product(name="季卡", kind="renew", days=90, price="60.00", stock=5)
    bep.create_exc = PaymentGatewayRejected("BEpusdt 下单失败", code=400, msg="未检测到可用钱包地址")
    with pytest.raises(PaymentGatewayRejected):
        run(service.start_order(302, p.id, TRC))
    assert db.order.get_user_orders(302)[0].status == "rejected"
    bep.create_exc = PaymentGatewayError("timeout")
    with pytest.raises(PaymentGatewayError):
        run(service.start_order(302, p.id, TRC))
    statuses = sorted(o.status for o in db.order.get_user_orders(302))
    assert statuses == ["failed", "rejected"] and db.pay.get_product(p.id).stock == 5


def test_reuse_same_chain_and_refuse_switching(db, upay, bep, monkeypatch):
    monkeypatch.setattr(service, "ORDER_MIN_INTERVAL_SECONDS", 0)
    o, _ = renew_usdt_order(db, bep)
    p_id = o.product_id
    again = run(service.start_order(300, p_id, TRC))
    assert again.reused and again.order.out_trade_no == o.out_trade_no and len(bep.created) == 1
    assert again.result.value == TRON_ADDR
    with pytest.raises(service.OrderRefused, match="取消订单"):
        run(service.start_order(300, p_id, "usdt.bep20"))  # 换链：BEP20 / Polygon 同地址，不能复用
    gw = FakeGateway()
    with pytest.raises(service.OrderRefused, match="USDT"):
        run(service.start_order(300, p_id, "alipay", gateway=gw))
    assert gw.created == []


def test_epay_pending_blocks_usdt_but_epay_reuse_unchanged(db, upay, bep, gateway):
    add_user(303, embyid="e303", lv="b", ex=datetime.now() + timedelta(days=3))
    p = add_product(name="季卡", kind="renew", days=90, price="60.00")
    first = run(service.start_order(303, p.id, "alipay", gateway=gateway))
    # 易支付之间照旧复用（支付宝 → 微信）
    second = run(service.start_order(303, p.id, "wxpay", gateway=gateway))
    assert second.reused and second.order.out_trade_no == first.order.out_trade_no
    with pytest.raises(service.OrderRefused, match="支付宝"):
        run(service.start_order(303, p.id, TRC))
    assert bep.created == []


def test_usdt_order_uses_own_expiry_for_reuse(db, upay, bep, monkeypatch):
    upay.order_expire_minutes = 15
    upay.usdt.expire_minutes = 30
    o, _ = renew_usdt_order(db, bep)
    from bot.sql_helper import Session
    from bot.sql_helper.sql_pay import PayOrder
    with Session() as s:  # 下单 20 分钟后：易支付已过期，USDT 仍有效 → 仍复用
        s.query(PayOrder).filter(PayOrder.out_trade_no == o.out_trade_no).update(
            {PayOrder.created_at: datetime.now() - timedelta(minutes=20)})
        s.commit()
    monkeypatch.setattr(service, "ORDER_MIN_INTERVAL_SECONDS", 0)
    again = run(service.start_order(300, o.product_id, TRC))
    assert again.reused and again.order.out_trade_no == o.out_trade_no


# ---------- 回调 ----------

def test_notify_success_fulfils_once_with_group_notice(db, upay, bep, client, fulfiller, messages, group_messages,
                                                       retired):
    ex0 = datetime.now() + timedelta(days=5)
    o, _ = renew_usdt_order(db, bep, ex=ex0)
    bep.set_status(o.trade_no, 2)
    for _ in range(3):  # 重复回调幂等
        r = post(client, notify_body(o))
        assert (r.status_code, r.text) == (200, "ok")
    got = db.order.get_order(o.out_trade_no)
    assert got.status == "fulfilled" and got.paid_source == "notify" and got.crypto_tx_hash == TX
    assert "signature" not in (got.notify_raw or "") and TOKEN not in (got.notify_raw or "")
    assert abs((get_user(300).ex - (ex0 + timedelta(days=90))).total_seconds()) < 2
    assert retired == [(o.out_trade_no, "paid")]
    texts = [t for _, t, _ in messages]
    paid = [t for t in texts if "已收到付款" in t]
    assert len(paid) == 1 and "实收：7.07 USDT（TRC20）" in paid[0]
    assert sum("续期成功" in t for t in texts) == 1
    assert len(bep.query_calls) >= 1  # 标记已付前查过单
    # 群提示与易支付 / 兑换码一致：没有「购买」「USDT」字样
    assert len(group_messages) == 1
    assert "购买" not in group_messages[0] and "USDT" not in group_messages[0]


def test_notify_amount_text_variants_verify(db, upay, bep, client, fulfiller):
    o, _ = renew_usdt_order(db, bep, price="59.90")
    bep.set_status(o.trade_no, 2)
    # BEpusdt 发的是 float64：59.9；签名按 59.9 算
    r = post(client, notify_body(o))
    assert (r.status_code, r.text) == (200, "ok")
    assert db.order.get_order(o.out_trade_no).status == "fulfilled"


@pytest.mark.parametrize("over", [
    dict(amount=Decimal("59.00")), dict(actual="7.06"), dict(addr="TXYZ0000000000000000000000000000Ab"),
    dict(tid="TID999999999999999"),
])
def test_notify_mismatch_rejected(db, upay, bep, client, fulfiller, messages, over):
    o, _ = renew_usdt_order(db, bep)
    bep.set_status(o.trade_no, 2)
    r = post(client, notify_body(o, **over))
    assert (r.status_code, r.text) == (400, "fail")
    assert db.order.get_order(o.out_trade_no).status == "pending"
    assert not any("已收到付款" in t for _, t, _ in messages)


def test_notify_bad_signature_unknown_order_and_no_token(db, upay, bep, client, monkeypatch):
    o, _ = renew_usdt_order(db, bep)
    bep.set_status(o.trade_no, 2)
    assert post(client, notify_body(o, token="wrong")).status_code == 400
    assert post(client, notify_body(o, raw_amount="0.01")).status_code == 400  # 改金额，签名对不上
    body = json.loads(notify_body(o))
    body["order_id"] = "2026121700000000000000000000ff"
    body["signature"] = bg.sign(body, TOKEN)
    assert post(client, json.dumps(body)).status_code == 400
    assert post(client, "x" * 20000).status_code == 400
    upay.usdt.api_token = None
    assert post(client, notify_body(o)).status_code == 403
    assert db.order.get_order(o.out_trade_no).status == "pending"


def test_notify_paid_but_query_not_paid_or_confirming(db, upay, bep, client, fulfiller):
    o, _ = renew_usdt_order(db, bep)
    # 回调说已付，但二次查单仍是等待支付 → 不认
    r = post(client, notify_body(o))
    assert r.status_code == 400 and db.order.get_order(o.out_trade_no).status == "pending"
    bep.set_status(o.trade_no, 5)  # 等区块确认 → 让 BEpusdt 稍后重推
    r = post(client, notify_body(o))
    assert r.status_code == 500 and db.order.get_order(o.out_trade_no).status == "pending"
    bep.set_status(o.trade_no, 2, crypto_amount="7.00")  # 查单数额与订单不符 → 不改订单
    r = post(client, notify_body(o))
    assert r.status_code == 400 and db.order.get_order(o.out_trade_no).status == "pending"
    bep.query_exc = PaymentGatewayError("down")
    r = post(client, notify_body(o))
    assert r.status_code == 500 and db.order.get_order(o.out_trade_no).status == "pending"


def test_notify_waiting_and_timeout(db, upay, bep, client, messages, retired):
    o, _ = renew_usdt_order(db, bep)
    r = post(client, notify_body(o, status=1))
    assert (r.status_code, r.text) == (200, "ok") and db.order.get_order(o.out_trade_no).status == "pending"
    bep.set_status(o.trade_no, 3)
    r = post(client, notify_body(o, status=3))
    assert (r.status_code, r.text) == (200, "ok")
    got = db.order.get_order(o.out_trade_no)
    assert got.status == "expired" and retired == [(o.out_trade_no, "expired")]
    assert any("请勿再向该地址转账" in t for _, t, _ in messages)
    # 重复的超时回调：订单已不是待支付，忽略
    assert post(client, notify_body(o, status=3)).status_code == 200


def test_paid_after_user_cancel_is_fulfilled(db, upay, bep, client, fulfiller):
    o, _ = renew_usdt_order(db, bep)
    result, _ = run(service.cancel_order(300, o.out_trade_no))
    assert result == service.CANCEL_OK and db.order.get_order(o.out_trade_no).status == "cancelled"
    bep.set_status(o.trade_no, 2)  # 有效期内已转账（BEpusdt 那边没取消）
    assert post(client, notify_body(o)).status_code == 200
    assert db.order.get_order(o.out_trade_no).status == "fulfilled"


def test_cancel_refused_while_confirming(db, upay, bep):
    o, _ = renew_usdt_order(db, bep)
    bep.set_status(o.trade_no, 5)
    result, _ = run(service.cancel_order(300, o.out_trade_no))
    assert result == service.CANCEL_CONFIRMING and db.order.get_order(o.out_trade_no).status == "pending"
    assert "区块确认" in service.cancel_result_text(result, o)


# ---------- 对账 ----------

def _age(db, no, minutes):
    from bot.sql_helper import Session
    from bot.sql_helper.sql_pay import PayOrder
    with Session() as s:
        s.query(PayOrder).filter(PayOrder.out_trade_no == no).update(
            {PayOrder.created_at: datetime.now() - timedelta(minutes=minutes)})
        s.commit()


def test_reconcile_pays_usdt_with_hash_from_query(db, upay, bep, gateway, fulfiller):
    o, _ = renew_usdt_order(db, bep)
    bep.set_status(o.trade_no, 2)
    stats = run(reconcile.reconcile_once(gateway=gateway))
    got = db.order.get_order(o.out_trade_no)
    assert stats.paid == 1 and got.status == "fulfilled" and got.paid_source == "reconcile"
    assert got.crypto_tx_hash == TX
    assert gateway.query_calls == []  # 没向易支付查 USDT 订单


def test_reconcile_per_order_expiry_and_confirming(db, upay, bep, gateway, messages):
    upay.order_expire_minutes = 15
    upay.usdt.expire_minutes = 30
    o, _ = renew_usdt_order(db, bep)
    _age(db, o.out_trade_no, 20)
    run(reconcile.reconcile_once(gateway=gateway))
    assert db.order.get_order(o.out_trade_no).status == "pending"  # 20 分钟 < USDT 的 30 分钟
    _age(db, o.out_trade_no, 31)
    bep.set_status(o.trade_no, 5)
    stats = run(reconcile.reconcile_once(gateway=gateway))
    assert stats.confirming == 1 and db.order.get_order(o.out_trade_no).status == "pending"  # 等区块确认不关单
    bep.set_status(o.trade_no, 3)
    stats = run(reconcile.reconcile_once(gateway=gateway))
    assert stats.expired == 1 and db.order.get_order(o.out_trade_no).status == "expired"
    assert any("请勿再向该地址转账" in t for _, t, _ in messages)


def test_reconcile_runs_for_usdt_when_epay_unconfigured(db, monkeypatch, bep, fulfiller):
    cfg = make_pay(gateway_url=None, pid=None, key=None, notify_domain=None, usdt=usdt_cfg())
    monkeypatch.setattr(bot, "pay", cfg)
    o, _ = renew_usdt_order(db, bep)
    bep.set_status(o.trade_no, 2)
    stats = run(reconcile.reconcile_once())
    assert stats.skipped == "" and stats.paid == 1
    cfg.usdt.api_token = None  # 两边都没配：整轮跳过（与原来一致）
    assert run(reconcile.reconcile_once()).skipped == "config"


def test_reconcile_still_covers_usdt_after_switch_off(db, upay, bep, gateway, fulfiller):
    o, _ = renew_usdt_order(db, bep)
    upay.usdt.status = False
    bep.set_status(o.trade_no, 2)
    assert run(reconcile.reconcile_once(gateway=gateway)).paid == 1


# ---------- 真实网关类 ↔ 模拟 BEpusdt 服务端 ----------

def _fake_server(state):
    from aiohttp import web

    def go_check(data):
        return bg.verify(data, TOKEN)

    async def create(request):
        raw = await request.text()
        data = json.loads(raw)  # 模拟 Go：数字按 float 解析
        state["created"].append(data)
        if not go_check(data):
            return web.json_response({"status_code": 400, "message": "签名错误"})
        if data["trade_type"] == "usdt.bep20":
            return web.json_response({"status_code": 400, "message": "订单创建失败：usdt.bep20 未检测到可用钱包地址"})
        return web.json_response({"status_code": 200, "message": "success", "data": {
            "fiat": "CNY", "trade_type": data["trade_type"], "trade_id": "abcdefghijklmnopqr",
            "order_id": data["order_id"], "status": 1, "amount": format(Decimal(str(data["amount"])).normalize(), "f"),
            "actual_amount": "7.07", "token": TRON_ADDR, "expiration_time": data["timeout"],
            "payment_url": "http://x/pay/checkout-counter/abcdefghijklmnopqr"}})

    async def info(request):
        data = await request.json()
        if data["trade_id"] != "abcdefghijklmnopqr":
            return web.json_response({"status_code": 400, "message": "order not found"})
        return web.json_response({"status_code": 200, "message": "success", "data": {
            "trade_id": "abcdefghijklmnopqr", "order_id": state["order_id"], "trade_type": TRC, "status": 2,
            "money": "60", "actual_amount": "7.07", "token": TRON_ADDR, "fiat": "CNY",
            "trade_url": f"https://tronscan.org/#/transaction/{TX}"}})

    async def cancel(request):
        data = json.loads(await request.text())
        if not go_check(data):
            return web.json_response({"status_code": 400, "message": "签名错误"})
        return web.json_response({"status_code": 400, "message": "订单不存在"})

    app = web.Application()
    app.router.add_post(bg.CREATE_PATH, create)
    app.router.add_post(bg.INFO_PATH, info)
    app.router.add_post(bg.CANCEL_PATH, cancel)
    return app


def test_real_gateway_against_fake_server():
    from aiohttp.test_utils import TestServer

    async def scenario():
        state = {"created": [], "order_id": "2026121700000000000000000000aa"}
        server = TestServer(_fake_server(state))
        await server.start_server()
        try:
            base = str(server.make_url("/")).rstrip("/")
            gw = bg.BEpusdtGateway(base, TOKEN)
            t = await gw.create_transaction(order_id=state["order_id"], amount=Decimal("60.00"), trade_type=TRC,
                                            notify_url="http://embyboss:8838/pay/usdt/notify",
                                            name="DJ20261217000000123456", timeout_seconds=1800, rate="~0.9804")
            assert t.trade_id == "abcdefghijklmnopqr" and t.crypto_amount == "7.07" and t.address == TRON_ADDR
            sent = state["created"][0]
            assert sent["amount"] == 60 and sent["fiat"] == "CNY" and sent["rate"] == "~0.9804"
            assert sent["timeout"] == 1800 and sent["name"] == "DJ20261217000000123456"
            with pytest.raises(PaymentGatewayRejected):
                await gw.create_transaction(order_id="o2", amount=Decimal("60.00"), trade_type="usdt.bep20",
                                            notify_url="http://n/x", name="DJ1", timeout_seconds=1800)
            q = await gw.query_trade("abcdefghijklmnopqr")
            assert q.paid and q.tx_hash == TX and q.money == Decimal("60") and q.order_id == state["order_id"]
            with pytest.raises(PaymentGatewayError):
                await gw.query_trade("nope")
            assert await gw.check_token() is True
            assert await bg.BEpusdtGateway(base, "wrong").check_token() is False
            with pytest.raises(PaymentGatewayError):
                await bg.BEpusdtGateway(base, "wrong").create_transaction(
                    order_id="o3", amount=Decimal("60.00"), trade_type=TRC, notify_url="http://n/x", name="DJ1",
                    timeout_seconds=1800)
        finally:
            await server.close()

    asyncio.run(scenario())


def test_gateway_input_checks():
    with pytest.raises(Exception):
        bg.BEpusdtGateway("", TOKEN)
    gw = bg.BEpusdtGateway("http://bepusdt:8080", TOKEN)
    assert TOKEN not in repr(gw)
    for kw in (dict(trade_type="usdt.foo"), dict(timeout_seconds=60), dict(amount=Decimal("0"))):
        args = dict(order_id="o", amount=Decimal("1"), trade_type=TRC, notify_url="http://n", name="DJ1",
                    timeout_seconds=1800)
        args.update(kw)
        with pytest.raises(ValueError):
            asyncio.run(gw.create_transaction(**args))


# ---------- 收款信息消息 ----------

def test_usdt_caption_and_buttons(db, upay, bep):
    from bot.payments import qr_messages
    from bot.payments.textfit import CAPTION_LIMIT, tg_len
    o, started = renew_usdt_order(db, bep)
    cap = qr_messages.qr_caption(o, started.result, started.expire_at)
    assert "**波场 TRON · TRC20**" in cap and f"`{TRON_ADDR}`" in cap and "`7.07` **USDT**" in cap
    assert "一分不差" in cap and "只能用 TRC20 网络" in cap and "60.00 元" in cap and "季卡" in cap
    assert "剩余时间 | 约 2" in cap or "剩余时间 | 约 3" in cap
    assert tg_len(cap) <= CAPTION_LIMIT
    kb = qr_messages.qr_buttons(o, started.result)
    flat = [b for row in kb.inline_keyboard for b in row]
    assert [b.copy_text for b in flat if b.copy_text] == [TRON_ADDR, "7.07"]
    assert flat[-1].callback_data == f"pay:x:{o.out_trade_no}"


def test_price_change_before_reservation_rechecks_usdt_threshold(db, upay, bep, monkeypatch):
    add_user(303, embyid="e303", lv="b", ex=datetime.now() + timedelta(days=3))
    product = add_product(kind="renew", days=90, price="60.00", stock=1)
    create = db.order.create_order

    def change(*args, **kwargs):
        assert db.pay.update_product(product.id, price=Decimal("10.00"))
        return create(*args, **kwargs)

    monkeypatch.setattr(db.order, "create_order", change)
    with pytest.raises(service.PaymentError):
        run(service.start_order(303, product.id, TRC, gateway=bep))
    assert not bep.created and db.pay.get_product(product.id).stock == 1
