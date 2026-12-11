"""
易支付 V2（RSA）：签名串 / 签名与 OpenSSL CLI 交叉验证、密钥格式、下单 / 查单返回验签、回调验签与伪造被拒、
配置版本推断与密钥打码。测试密钥见 tests/epay_v2_keys.py（自己生成，仅供测试）。
"""
import json
import logging
import re
import sys
import time
import types
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.parse import quote

import pytest
from aioresponses import aioresponses
from cryptography.hazmat.primitives import serialization
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from bot.payments import epay_gateway as eg
from bot.payments import epay_v2_gateway as v2
from bot.payments import gateways, service
from bot.payments.base import (CreateResult, PaymentConfigError, PaymentGateway, PaymentGatewayError,
                               PaymentGatewayRejected, QueryResult)
from bot.schemas.schemas import Pay
from conftest import KEY, ROOT, FakeGateway, add_product, add_user, get_user, make_pay, run
from epay_v2_keys import (CREATE_SIGN, CREATE_SIGN_STRING, MERCHANT_PRIVATE_PKCS1, MERCHANT_PRIVATE_PKCS8,
                          MERCHANT_PUBLIC, NOTIFY_SIGN, NOTIFY_SIGN_STRING, PLATFORM_PRIVATE_PKCS1, PLATFORM_PUBLIC)

for _name, _path in (("bot.web", ROOT / "bot" / "web"), ("bot.web.api", ROOT / "bot" / "web" / "api")):
    if _name not in sys.modules:
        _mod = types.ModuleType(_name)
        _mod.__path__ = [str(_path)]
        sys.modules[_name] = _mod

from bot.web.api import pay as pay_api  # noqa: E402

BASE = "https://pay.example.com"
CREATE_URL = BASE + "/api/pay/create"
QUERY_URL = BASE + "/api/pay/query"
OTN = "20261209120000ab12cd34ef56ab78cd"
NOW = 1765000000
NOTIFY_URL = "https://bot.example.com/pay/notify"
PLATFORM_KEY = v2.load_private_key(PLATFORM_PRIVATE_PKCS1)
MERCHANT_KEY = v2.load_private_key(MERCHANT_PRIVATE_PKCS8)
SECRETS = (MERCHANT_PRIVATE_PKCS8, MERCHANT_PRIVATE_PKCS1, PLATFORM_PRIVATE_PKCS1, PLATFORM_PUBLIC,
           MERCHANT_PRIVATE_PKCS8[20:80], PLATFORM_PUBLIC[40:100])

NOTIFY_PARAMS = {
    "pid": "1001",
    "trade_no": "2026120912000012345",
    "out_trade_no": OTN,
    "type": "alipay",
    "name": "Emby VIP",
    "money": "30.00",
    "trade_status": "TRADE_SUCCESS",
    "timestamp": str(NOW),
    "sign": NOTIFY_SIGN,
    "sign_type": "RSA",
}


def v2_pay(**over):
    data = dict(version="v2", merchant_private_key=SecretStr(MERCHANT_PRIVATE_PKCS8),
                platform_public_key=SecretStr(PLATFORM_PUBLIC), key=None)
    data.update(over)
    return make_pay(**data)


def platform_signed(payload, ts=None, key=PLATFORM_KEY):
    data = dict(payload)
    data.setdefault("timestamp", str(NOW if ts is None else ts))
    data["sign"] = v2.sign(data, key)
    data["sign_type"] = "RSA"
    return data


def pem(key, private=True, fmt=None):
    if private:
        return key.private_bytes(serialization.Encoding.PEM, fmt or serialization.PrivateFormat.PKCS8,
                                 serialization.NoEncryption()).decode()
    return key.public_bytes(serialization.Encoding.PEM,
                            fmt or serialization.PublicFormat.SubjectPublicKeyInfo).decode()


@pytest.fixture
def gw():
    return v2.EpayV2Gateway(BASE + "/", "1001", MERCHANT_PRIVATE_PKCS8, PLATFORM_PUBLIC, timeout=3,
                            clock=lambda: NOW)


@pytest.fixture
def logs(caplog):
    caplog.set_level(logging.DEBUG)
    return caplog


def assert_no_secret(caplog, *texts):
    for rec in caplog.records:
        msg = rec.getMessage()
        assert not any(s in msg for s in SECRETS)
    for t in texts:
        assert not any(s in str(t) or s in repr(t) for s in SECRETS)


# ---------- 签名串 / 签名（与 OpenSSL CLI 交叉验证） ----------

def _create_params():
    return {"pid": "1001", "method": "web", "type": "alipay", "out_trade_no": OTN, "notify_url": NOTIFY_URL,
            "return_url": NOTIFY_URL, "name": "Emby VIP", "money": "30.00", "clientip": "1.2.3.4",
            "timestamp": str(NOW)}


def test_sign_string_matches_doc_rules():
    params = _create_params()
    params.update({"sign": "x", "sign_type": "RSA", "device": "", "param": "   ", "extra": None,
                   "arr": ["a"], "obj": {"a": 1}})
    assert v2.build_sign_string(params) == CREATE_SIGN_STRING


def test_sign_string_scalar_conversion_like_php():
    assert v2.build_sign_string({"code": 0, "b": True, "c": False, "d": 1.0, "e": "x"}) == "b=1&code=0&d=1&e=x"


def test_sign_matches_openssl_cli():
    # CREATE_SIGN 由 `openssl dgst -sha256 -sign merchant.pem | base64` 独立计算：校验签名串、SHA256 和 PKCS#1 v1.5 填充
    assert v2.sign(_create_params(), MERCHANT_KEY) == CREATE_SIGN
    assert v2.sign(_create_params(), v2.load_private_key(MERCHANT_PRIVATE_PKCS1)) == CREATE_SIGN


def test_verify_openssl_signed_notify():
    pub = v2.load_public_key(PLATFORM_PUBLIC)
    assert v2.build_sign_string(NOTIFY_PARAMS) == NOTIFY_SIGN_STRING
    assert v2.verify(NOTIFY_PARAMS, pub)


@pytest.mark.parametrize("change", [
    {"money": "0.01"}, {"out_trade_no": OTN[:-1] + "0"}, {"pid": "1002"}, {"trade_status": "WAIT_BUYER_PAY"},
    {"timestamp": str(NOW + 1)}, {"extra": "1"},
])
def test_verify_rejects_tampered(change):
    pub = v2.load_public_key(PLATFORM_PUBLIC)
    assert not v2.verify({**NOTIFY_PARAMS, **change}, pub)


def test_verify_rejects_wrong_key_missing_or_garbage_sign():
    assert not v2.verify(NOTIFY_PARAMS, v2.load_public_key(MERCHANT_PUBLIC))
    pub = v2.load_public_key(PLATFORM_PUBLIC)
    for sign in (None, "", "   ", "!!!notbase64", "AAAA", NOTIFY_SIGN[:-8]):
        params = {**NOTIFY_PARAMS, "sign": sign}
        assert not v2.verify(params, pub)
    params = dict(NOTIFY_PARAMS)
    params.pop("sign")
    assert not v2.verify(params, pub)


def test_verify_accepts_plus_decoded_as_space():
    pub = v2.load_public_key(PLATFORM_PUBLIC)
    assert "+" in NOTIFY_SIGN
    assert v2.verify({**NOTIFY_PARAMS, "sign": NOTIFY_SIGN.replace("+", " ")}, pub)


def test_sign_type_must_be_rsa():
    assert v2.is_sign_type_ok({}) and v2.is_sign_type_ok({"sign_type": "rsa"})
    assert not v2.is_sign_type_ok({"sign_type": "MD5"})
    verifier = v2.NotifyVerifier(PLATFORM_PUBLIC)
    assert verifier.verify(NOTIFY_PARAMS)
    assert not verifier.verify({**NOTIFY_PARAMS, "sign_type": "MD5"})


def test_timestamp_fresh():
    assert v2.timestamp_fresh({"timestamp": str(NOW)}, NOW)
    assert v2.timestamp_fresh({"timestamp": NOW - 300}, NOW)
    assert not v2.timestamp_fresh({"timestamp": str(NOW - 301)}, NOW)
    assert not v2.timestamp_fresh({"timestamp": str(NOW + 301)}, NOW)
    for bad in (None, "", "abc", "1.5", True, "-1"):
        assert not v2.timestamp_fresh({"timestamp": bad}, NOW)
    assert not v2.timestamp_fresh({}, NOW)


# ---------- 密钥格式 ----------

@pytest.mark.parametrize("text", [
    MERCHANT_PRIVATE_PKCS8,
    MERCHANT_PRIVATE_PKCS1,
    pem(MERCHANT_KEY),
    pem(MERCHANT_KEY, fmt=serialization.PrivateFormat.TraditionalOpenSSL),
    pem(MERCHANT_KEY).replace("\n", "\\n"),            # JSON 里写成字面量 \n
    pem(MERCHANT_KEY).replace("\n", ""),               # 整段 PEM 写成一行
    "  " + MERCHANT_PRIVATE_PKCS8[:64] + "\n" + MERCHANT_PRIVATE_PKCS8[64:] + "\n",
])
def test_private_key_formats(text):
    key = v2.load_private_key(text)
    assert key.public_key().public_numbers() == MERCHANT_KEY.public_key().public_numbers()


@pytest.mark.parametrize("text", [
    PLATFORM_PUBLIC,
    pem(PLATFORM_KEY.public_key(), private=False),
    pem(PLATFORM_KEY.public_key(), private=False, fmt=serialization.PublicFormat.PKCS1),
    pem(PLATFORM_KEY.public_key(), private=False).replace("\n", "\\n"),
])
def test_public_key_formats(text):
    assert v2.load_public_key(text).public_numbers() == PLATFORM_KEY.public_key().public_numbers()


def test_bad_keys_rejected_without_leaking(logs):
    encrypted = MERCHANT_KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.BestAvailableEncryption(b"pw")).decode()
    cases = [
        (v2.load_private_key, PLATFORM_PUBLIC),            # 公钥填进私钥
        (v2.load_public_key, MERCHANT_PRIVATE_PKCS8),      # 私钥填进公钥
        (v2.load_private_key, "not a key"),
        (v2.load_private_key, encrypted),
        (v2.load_public_key, "-----BEGIN PUBLIC KEY-----" + PLATFORM_PUBLIC),
        (v2.load_public_key, ""),
        (v2.load_private_key, MERCHANT_PRIVATE_PKCS8[:-10]),
    ]
    for fn, text in cases:
        with pytest.raises(PaymentConfigError) as ei:
            fn(text)
        assert ei.value.__cause__ is None
        assert_no_secret(logs, ei.value)


def test_gateway_rejects_merchant_public_key_as_platform_key():
    with pytest.raises(PaymentConfigError, match="商户公钥"):
        v2.EpayV2Gateway(BASE, "1001", MERCHANT_PRIVATE_PKCS8, MERCHANT_PUBLIC)


@pytest.mark.parametrize("kwargs", [
    dict(gateway_url=None), dict(pid=None), dict(merchant_private_key=None), dict(platform_public_key=None),
])
def test_from_config_incomplete(kwargs):
    with pytest.raises(PaymentConfigError):
        v2.EpayV2Gateway.from_config(v2_pay(**kwargs))


def test_from_config_picks_version_and_repr_hides_keys():
    gw = gateways.from_config(v2_pay(key=SecretStr(KEY)))
    assert isinstance(gw, v2.EpayV2Gateway) and isinstance(gw, PaymentGateway)
    assert gw.response_signed is True
    assert_no_secret(_NoLogs(), gw)
    assert isinstance(gateways.from_config(make_pay()), eg.EpayGateway)
    assert not getattr(gateways.from_config(make_pay()), "response_signed", False)
    assert_no_secret(_NoLogs(), v2.NotifyVerifier(PLATFORM_PUBLIC))


class _NoLogs:
    records = []


# ---------- 下单 ----------

def _create(gw, **over):
    kw = dict(out_trade_no=OTN, pay_type="alipay", name="Emby VIP", amount=Decimal("30"),
              notify_url=NOTIFY_URL, clientip="1.2.3.4")
    kw.update(over)
    return run(gw.create_order(**kw))


@pytest.mark.parametrize("pay_type,kind,value", [
    ("jump", "payurl", "https://pay.example.com/pay/abc"),
    ("qrcode", "qrcode", "weixin://wxpay/bizpayurl?pr=abc"),
    ("urlscheme", "urlscheme", "alipays://platformapi/startapp?x=1"),
])
def test_create_order(gw, logs, pay_type, kind, value):
    resp = platform_signed({"code": 0, "trade_no": "T123", "pay_type": pay_type, "pay_info": value})
    with aioresponses() as m:
        m.post(CREATE_URL, payload=resp)
        res = _create(gw)
        call = next(iter(m.requests.values()))[0]
    assert isinstance(res, CreateResult)
    assert (res.trade_no, res.kind, res.value) == ("T123", kind, value)
    sent = call.kwargs["data"]
    assert call.kwargs.get("allow_redirects") is False
    assert sent["sign_type"] == "RSA" and sent["timestamp"] == str(NOW) and sent["method"] == "web"
    assert sent["return_url"] == NOTIFY_URL  # V2 必填：默认用回调地址
    assert "device" not in sent and "key" not in sent
    assert sent["sign"] == CREATE_SIGN  # 与 OpenSSL CLI 计算的签名一致
    assert v2.verify(sent, MERCHANT_KEY.public_key())
    assert_no_secret(logs, res, sent, call)


def test_create_order_sends_device_and_custom_return_url(gw):
    resp = platform_signed({"code": "0", "trade_no": "T1", "pay_type": "jump", "pay_info": "https://x"})
    with aioresponses() as m:
        m.post(CREATE_URL, payload=resp)
        _create(gw, return_url="https://t.me/bot", device="mobile")
        sent = next(iter(m.requests.values()))[0].kwargs["data"]
    assert sent["return_url"] == "https://t.me/bot" and sent["device"] == "mobile"
    assert v2.verify(sent, MERCHANT_KEY.public_key())


@pytest.mark.parametrize("resp,match", [
    (platform_signed({"code": 0, "trade_no": "T1", "pay_type": "qrcode", "pay_info": "x"}, key=MERCHANT_KEY),
     "验签失败"),
    ({**platform_signed({"code": 0, "trade_no": "T1", "pay_type": "qrcode", "pay_info": "x"}),
      "pay_info": "weixin://evil"}, "验签失败"),
    ({"code": 0, "trade_no": "T1", "pay_type": "qrcode", "pay_info": "x", "timestamp": str(NOW)}, "验签失败"),
    ({**platform_signed({"code": 0, "trade_no": "T1", "pay_type": "qrcode", "pay_info": "x"}), "sign_type": "MD5"},
     "验签失败"),
    (platform_signed({"code": 0, "trade_no": "T1", "pay_type": "qrcode", "pay_info": "x"}, ts=NOW - 301),
     "时间戳"),
    (platform_signed({"code": 0, "trade_no": "T1", "pay_type": "html", "pay_info": "<form>"}), "不支持"),
    (platform_signed({"code": 0, "trade_no": "T1", "pay_type": "qrcode", "pay_info": ""}), "pay_info"),
    (platform_signed({"code": 0, "pay_type": "qrcode", "pay_info": "x"}), "trade_no"),
    ({"code": -1, "msg": "签名错误"}, "code=.-1."),
    ({"code": 1, "msg": "V1 的成功码在 V2 是失败"}, "下单失败"),
    ({"code": False}, "下单失败"),
])
def test_create_order_rejects(gw, logs, resp, match):
    with aioresponses() as m:
        m.post(CREATE_URL, payload=resp)
        with pytest.raises(PaymentGatewayError, match=match) as ei:
            _create(gw)
    assert_no_secret(logs)
    # 只有 code 表示失败才是「明确拒单」；验签、时间戳、缺字段等是结果不确定的失败
    assert isinstance(ei.value, PaymentGatewayRejected) is (not v2._code_ok(resp.get("code")))


def test_create_order_code_failure_carries_code_and_msg(gw):
    with aioresponses() as m:
        m.post(CREATE_URL, payload={"code": -2, "msg": "上游商户账号已被封禁，请联系上游处理"})
        with pytest.raises(PaymentGatewayRejected) as ei:
            _create(gw)
    assert (ei.value.code, ei.value.msg) == (-2, "上游商户账号已被封禁，请联系上游处理")


def test_create_order_redirect_not_followed(gw):
    with aioresponses() as m:
        m.post(CREATE_URL, status=302, headers={"Location": "https://evil.example.com/steal"})
        with pytest.raises(PaymentGatewayError):
            _create(gw)
        assert next(iter(m.requests.values()))[0].kwargs.get("allow_redirects") is False


def test_non_https_gateway_warns(logs):
    v2.EpayV2Gateway("http://pay.example.com", "1001", MERCHANT_PRIVATE_PKCS8, PLATFORM_PUBLIC)
    assert any("不是 HTTPS" in r.getMessage() for r in logs.records)


# ---------- 查单 ----------

def _query_payload(**over):
    data = {"code": 0, "msg": "succ", "trade_no": "T123", "out_trade_no": OTN, "type": "alipay", "status": 1,
            "money": "30.00", "realmoney": "30.00", "addtime": "2026-12-11 12:00:00", "endtime": ""}
    data.update(over)
    return data


def test_query_paid(gw, logs):
    with aioresponses() as m:
        m.post(QUERY_URL, payload=platform_signed(_query_payload()))
        q = run(gw.query_order(OTN))
        call = next(iter(m.requests.values()))[0]
    assert isinstance(q, QueryResult)
    assert (q.paid, q.status, q.money, q.trade_no, q.pay_type) == (True, 1, Decimal("30.00"), "T123", "alipay")
    sent = call.kwargs["data"]
    assert set(sent) == {"pid", "out_trade_no", "timestamp", "sign", "sign_type"}
    assert v2.verify(sent, MERCHANT_KEY.public_key())
    assert call.kwargs.get("allow_redirects") is False
    assert_no_secret(logs, q, call)


def test_query_unpaid(gw):
    with aioresponses() as m:
        m.post(QUERY_URL, payload=platform_signed(_query_payload(status=0)))
        q = run(gw.query_order(OTN))
    assert q.paid is False and q.status == 0


@pytest.mark.parametrize("payload,match", [
    (platform_signed(_query_payload(), key=MERCHANT_KEY), "验签失败"),
    ({**platform_signed(_query_payload(status=0)), "status": 1}, "验签失败"),
    ({**platform_signed(_query_payload()), "money": "0.01"}, "验签失败"),
    (_query_payload(), "验签失败"),
    (platform_signed(_query_payload(), ts=NOW + 400), "时间戳"),
    (platform_signed(_query_payload(out_trade_no="other")), "订单号不一致"),
    (platform_signed(_query_payload(out_trade_no=None)), "订单号不一致"),
    (platform_signed(_query_payload(pid="9999")), "商户号不一致"),
    (platform_signed(_query_payload(money="abc")), "金额不合法"),
    ({"code": -1, "msg": "订单不存在"}, "查单失败"),
])
def test_query_rejects(gw, logs, payload, match):
    with aioresponses() as m:
        m.post(QUERY_URL, payload=payload)
        with pytest.raises(PaymentGatewayError, match=match):
            run(gw.query_order(OTN))
    assert_no_secret(logs)


# ---------- confirm_by_query：V2 查单返回不带 pid ----------

class SignedGateway(FakeGateway):
    response_signed = True


def _paid_without_pid(gateway, no, money):
    gateway.queries[no] = QueryResult(out_trade_no=no, trade_no="T-PAID", pay_type="alipay", money=Decimal(money),
                                      status=1, paid=True, raw={"out_trade_no": no})


def _renew_order(db, gateway, tg=200):
    add_user(tg, embyid=f"e{tg}", lv="b", ex=datetime.now() + timedelta(days=5))
    p = add_product(kind="renew", days=30)
    return run(service.start_order(tg, p.id, "alipay", gateway=gateway)).order


def test_confirm_by_query_v2_without_pid(db, monkeypatch, fulfiller):
    import bot
    monkeypatch.setattr(bot, "pay", v2_pay())
    gateway = SignedGateway()
    o = _renew_order(db, gateway)
    _paid_without_pid(gateway, o.out_trade_no, o.amount)
    assert run(service.confirm_by_query(o.out_trade_no, gateway=gateway)) == service.RESULT_PAID


def test_confirm_by_query_v1_still_requires_pid(db, pay, fulfiller):
    gateway = FakeGateway()
    o = _renew_order(db, gateway)
    _paid_without_pid(gateway, o.out_trade_no, o.amount)
    assert run(service.confirm_by_query(o.out_trade_no, gateway=gateway)) == service.RESULT_PID_MISMATCH


def test_confirm_by_query_v2_wrong_pid_rejected(db, monkeypatch, fulfiller):
    import bot
    monkeypatch.setattr(bot, "pay", v2_pay())
    gateway = SignedGateway()
    o = _renew_order(db, gateway)
    gateway.set_paid(o.out_trade_no, o.amount, pid="9999")
    assert run(service.confirm_by_query(o.out_trade_no, gateway=gateway)) == service.RESULT_PID_MISMATCH


# ---------- 回调 ----------

@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(pay_api.route, prefix="/pay")
    return TestClient(app)


@pytest.fixture
def v2cfg(monkeypatch):
    """V2 配置，同时故意留着 V1 的 key：验证 V2 模式下 MD5 签名不被接受。"""
    import bot
    cfg = v2_pay(key=SecretStr(KEY))
    monkeypatch.setattr(bot, "pay", cfg)
    pay_api._verifier_cache.clear()
    return cfg


def v2_notify(no, money="10.00", key=PLATFORM_KEY, ts=None, **over):
    params = {"pid": "1001", "trade_no": "2026121012000012345", "out_trade_no": no, "type": "alipay",
              "name": "月卡", "money": money, "trade_status": "TRADE_SUCCESS",
              "timestamp": str(int(time.time()) if ts is None else ts)}
    params.update(over)
    params = {k: v for k, v in params.items() if v is not None}
    params["sign"] = v2.sign(params, key)
    params["sign_type"] = "RSA"
    return params


def test_v2_notify_success_and_duplicate(db, v2cfg, client, gateway, fulfiller, messages):
    o = _renew_order(db, gateway)
    params = v2_notify(o.out_trade_no, money=str(o.amount))
    for _ in range(2):
        r = client.post("/pay/notify", data=params)
        assert r.status_code == 200 and r.text == "success"
    order = db.order.get_order(o.out_trade_no)
    assert order.status == "fulfilled" and order.paid_source == "notify"
    assert get_user(200).ex > datetime.now() + timedelta(days=30)
    assert len([m for m in messages if "已收到付款" in m[1]]) == 1


def test_v2_notify_get_with_unencoded_plus(db, v2cfg, client, gateway, fulfiller):
    o = _renew_order(db, gateway)
    params = v2_notify(o.out_trade_no, money=str(o.amount))
    while "+" not in params["sign"]:  # 换时间戳直到签名里出现 "+"
        params = v2_notify(o.out_trade_no, money=str(o.amount), ts=int(params["timestamp"]) - 1)
    query = "&".join(f"{k}={quote(v, safe='+')}" for k, v in params.items())
    r = client.get("/pay/notify?" + query)
    assert r.text == "success"
    assert db.order.get_order(o.out_trade_no).status == "fulfilled"


@pytest.mark.parametrize("forge", ["wrong_key", "tampered_money", "md5_with_v1_key", "md5_sign_type",
                                   "missing_sign", "no_signature_fields"])
def test_v2_notify_forgeries_rejected(db, v2cfg, client, gateway, fulfiller, logs, forge):
    o = _renew_order(db, gateway)
    money = str(o.amount)
    if forge == "wrong_key":
        params = v2_notify(o.out_trade_no, money=money, key=MERCHANT_KEY)
    elif forge == "tampered_money":
        params = {**v2_notify(o.out_trade_no, money="0.01"), "money": money}
    elif forge == "md5_with_v1_key":
        params = {"pid": "1001", "trade_no": "T", "out_trade_no": o.out_trade_no, "type": "alipay",
                  "name": "月卡", "money": money, "trade_status": "TRADE_SUCCESS", "timestamp": str(int(time.time()))}
        params["sign"] = eg.sign(params, KEY)
        params["sign_type"] = "MD5"
    elif forge == "md5_sign_type":
        params = {**v2_notify(o.out_trade_no, money=money), "sign_type": "MD5"}
    elif forge == "missing_sign":
        params = v2_notify(o.out_trade_no, money=money)
        params.pop("sign")
    else:
        params = {"pid": "1001", "out_trade_no": o.out_trade_no, "money": money, "trade_status": "TRADE_SUCCESS"}
    r = client.get("/pay/notify", params=params)
    assert r.status_code == 400 and r.text == "fail"
    assert db.order.get_order(o.out_trade_no).status == "pending"
    assert any("验签失败" in rec.getMessage() for rec in logs.records)
    assert_no_secret(logs)


def test_v2_notify_pid_and_amount_mismatch(db, v2cfg, client, gateway, fulfiller):
    o = _renew_order(db, gateway)
    assert client.get("/pay/notify", params=v2_notify(o.out_trade_no, money=str(o.amount), pid="9999")).status_code == 400
    assert client.get("/pay/notify", params=v2_notify(o.out_trade_no, money="9.99")).status_code == 400
    assert db.order.get_order(o.out_trade_no).status == "pending"


def test_v2_notify_non_success_status_ignored(db, v2cfg, client, gateway):
    o = _renew_order(db, gateway)
    r = client.get("/pay/notify", params=v2_notify(o.out_trade_no, money=str(o.amount), trade_status="WAIT_BUYER_PAY"))
    assert r.text == "success" and db.order.get_order(o.out_trade_no).status == "pending"
    assert gateway.query_calls == []


@pytest.mark.parametrize("variant", ["no_trade_status", "stale_timestamp"])
def test_v2_notify_untrusted_goes_to_query(db, v2cfg, client, gateway, fulfiller, monkeypatch, variant):
    monkeypatch.setattr(gateways, "from_config", lambda cfg, **kw: gateway)
    o = _renew_order(db, gateway)
    over = {"trade_status": None} if variant == "no_trade_status" else {"ts": int(time.time()) - 3600}
    params = v2_notify(o.out_trade_no, money=str(o.amount), **over)
    # 查单显示未支付：不改订单，回 fail 让平台重推
    r = client.post("/pay/notify", data=params)
    assert r.status_code == 400 and db.order.get_order(o.out_trade_no).status == "pending"
    assert gateway.query_calls == [o.out_trade_no]
    # 查单显示已支付：照常到账
    gateway.set_paid(o.out_trade_no, o.amount)
    r = client.post("/pay/notify", data=params)
    assert r.text == "success"
    order = db.order.get_order(o.out_trade_no)
    assert order.status == "fulfilled" and order.paid_source == "reconcile"


def test_v2_notify_query_error_returns_500(db, v2cfg, client, gateway, monkeypatch):
    monkeypatch.setattr(gateways, "from_config", lambda cfg, **kw: gateway)
    o = _renew_order(db, gateway)
    gateway.queries[o.out_trade_no] = "error"
    r = client.post("/pay/notify", data=v2_notify(o.out_trade_no, money=str(o.amount), trade_status=None))
    assert r.status_code == 500 and db.order.get_order(o.out_trade_no).status == "pending"


def test_v2_notify_not_configured_or_bad_key(db, v2cfg, monkeypatch, client, gateway):
    import bot
    o = _renew_order(db, gateway)
    params = v2_notify(o.out_trade_no, money=str(o.amount))
    monkeypatch.setattr(bot, "pay", v2_pay(platform_public_key=None, key=SecretStr(KEY)))
    assert client.get("/pay/notify", params=params).status_code == 403
    pay_api._verifier_cache.clear()
    monkeypatch.setattr(bot, "pay", v2_pay(platform_public_key=SecretStr("garbage")))
    assert client.get("/pay/notify", params=params).status_code == 403
    assert db.order.get_order(o.out_trade_no).status == "pending"


def test_v1_config_rejects_rsa_notify(db, pay, client, gateway):
    o = _renew_order(db, gateway)
    r = client.get("/pay/notify", params=v2_notify(o.out_trade_no, money=str(o.amount)))
    assert r.status_code == 400 and db.order.get_order(o.out_trade_no).status == "pending"


# ---------- 配置 ----------

@pytest.mark.parametrize("data,version", [
    ({}, "v2"),
    ({"key": "k"}, "v1"),
    ({"key": "   "}, "v2"),
    ({"key": "k", "merchant_private_key": "x"}, "v2"),
    ({"platform_public_key": "x"}, "v2"),
    ({"key": "k", "version": None}, "v1"),
    ({"key": "k", "version": ""}, "v1"),
    ({"key": "k", "version": "V2"}, "v2"),
    ({"merchant_private_key": "x", "version": " v1 "}, "v1"),
])
def test_version_inference(data, version):
    assert Pay(**data).version == version


def test_version_invalid():
    with pytest.raises(ValidationError):
        Pay(version="v3")


def test_gateway_ready_per_version():
    base = dict(gateway_url=BASE, pid="1001", notify_domain="bot.example.com")
    assert Pay(**base, key="k").gateway_ready()
    assert not Pay(**base, key="k", version="v2").gateway_ready()
    assert not Pay(**base, merchant_private_key="x").gateway_ready()
    assert Pay(**base, merchant_private_key="x", platform_public_key="y").gateway_ready()
    assert not Pay(**base, merchant_private_key="x", platform_public_key="y", version="v1").gateway_ready()
    assert Pay(**base, merchant_private_key=" ", platform_public_key="y").merchant_private_key is None


def test_v2_keys_hidden_but_saved(tmp_path, monkeypatch):
    from bot.schemas.schemas import Config
    monkeypatch.chdir(tmp_path)
    src = ROOT / "config_example.json"
    text = src.read_text(encoding="utf-8")
    # config_example.json 里有占位符（如 xxxxxxx），先换成合法值再读
    text = re.sub(r'(?<=: )x+(?=,)', "1", text).replace("-100xxxxxx", "-1001")
    data = json.loads(text)
    data["pay"].update({"merchant_private_key": MERCHANT_PRIVATE_PKCS8, "platform_public_key": PLATFORM_PUBLIC})
    (tmp_path / "config.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    cfg = Config.load_config()
    assert cfg.pay.version == "v2" and cfg.pay.is_v2()
    for t in (repr(cfg.pay), str(cfg.pay), repr(cfg), str(cfg.model_dump())):
        assert MERCHANT_PRIVATE_PKCS8 not in t and PLATFORM_PUBLIC not in t
    cfg.save_config()
    saved = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))["pay"]
    assert saved["version"] == "v2"
    assert saved["merchant_private_key"] == MERCHANT_PRIVATE_PKCS8 and saved["platform_public_key"] == PLATFORM_PUBLIC
    assert Config.load_config().pay.merchant_private_key_value() == MERCHANT_PRIVATE_PKCS8


def test_old_v1_config_keeps_working(tmp_path, monkeypatch):
    from bot.schemas.schemas import Config
    monkeypatch.chdir(tmp_path)
    text = (ROOT / "config_example.json").read_text(encoding="utf-8")
    text = re.sub(r'(?<=: )x+(?=,)', "1", text).replace("-100xxxxxx", "-1001")
    data = json.loads(text)
    for k in ("version", "merchant_private_key", "platform_public_key"):
        data["pay"].pop(k)
    data["pay"]["key"] = KEY
    (tmp_path / "config.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    cfg = Config.load_config()
    assert cfg.pay.version == "v1" and cfg.pay.key_value() == KEY
    assert isinstance(gateways.from_config(cfg.pay), eg.EpayGateway)
    cfg.save_config()
    saved = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))["pay"]
    assert saved["version"] == "v1" and saved["key"] == KEY


def test_example_config_defaults_to_v2():
    text = (ROOT / "config_example.json").read_text(encoding="utf-8")
    assert '"version": "v2"' in text and '"merchant_private_key"' in text and '"platform_public_key"' in text
