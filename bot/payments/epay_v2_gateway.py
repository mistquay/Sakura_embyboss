"""
易支付 V2 协议网关客户端（RSA 签名）：签名 / 验签、统一下单（/api/pay/create）、查单（/api/pay/query）、回调验签。

协议来源：平台开发文档 https://dalipay.gxftqd.com/doc/index.html（sign_note / pay_create / pay_query / pay_notify）
和平台提供的官方 PHP SDK 2.0（/assets/files/SDK_2.0.zip 里的 lib/EpayCore.class.php）。要点：
- 待签名串：去掉 sign、sign_type、数组类型和空值（null 或 trim 后为空），按参数名 ASCII 升序拼成 a=b&c=d（不做 URL 编码）。
- 签名：SHA256WithRSA（PKCS#1 v1.5 填充），结果 Base64。请求用商户私钥签名；接口返回和异步回调用平台公钥验签。
- 请求和返回都带 timestamp（10 位秒）；SDK 验签时要求 |本机时间 - timestamp| <= 300 秒，这里同样要求。
- 返回 code == 0 为成功（V1 是 1）。SDK 只对 code == 0 的返回验签，失败返回直接当失败处理。
- V2 请求里没有任何密钥（只有签名），私钥只用来在本机计算签名，不会出现在 URL、请求正文、日志、异常文本里。

两套「已支付」判定与 V1 一样分开：查单 status == 1；回调 trade_status == "TRADE_SUCCESS"。
"""
import base64
import binascii
import re
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Callable, Mapping, Optional

import aiohttp
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from bot import LOGGER
from bot.payments.base import (PAY_URL, QRCODE, URL_SCHEME, CreateResult, PaymentConfigError, PaymentGatewayError,
                               PaymentGatewayRejected, QueryResult, log_safe)
from bot.payments.epay_gateway import (CENT, DEFAULT_TIMEOUT, PAY_TYPES, format_money, is_query_paid,
                                       request_json)

SIGN_EXCLUDED = ("sign", "sign_type")
SIGN_TYPE = "RSA"
CREATE_PATH = "/api/pay/create"
QUERY_PATH = "/api/pay/query"
CREATE_METHOD = "web"  # 通用网页支付：平台按 device 自动返回跳转 url / 二维码 / 小程序 url scheme
TIMESTAMP_TOLERANCE = 300  # 秒，与官方 SDK 一致
# 统一下单返回的 pay_type → 二维码展示用的类型。其余（html / jsapi / app / scan / wxplugin / wxapp）Bot 展示不了
PAY_TYPE_KINDS = {"jump": PAY_URL, "qrcode": QRCODE, "urlscheme": URL_SCHEME}
_PHP_TRIM = " \t\n\r\0\x0b"
_PEM_RE = re.compile(r"-----BEGIN ([A-Z0-9 ]+)-----(.*?)-----END \1-----", re.S)


def _is_empty(value: Any) -> bool:
    # 对应 SDK 的 isEmpty：null 或 trim 后为空字符串；PHP 里 false 转字符串也是空
    if value is None or value is False:
        return True
    return isinstance(value, str) and value.strip(_PHP_TRIM) == ""


def _php_str(value: Any) -> str:
    # 对应 PHP 把标量拼进字符串时的转换：true → "1"，整数值的浮点数不带 .0
    if value is True:
        return "1"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def build_sign_string(params: Mapping[str, Any]) -> str:
    """待签名串：去掉 sign、sign_type、数组 / 对象、空值，按参数名 ASCII 升序拼成 a=b&c=d。"""
    items = sorted((str(k), _php_str(v)) for k, v in params.items()
                   if k not in SIGN_EXCLUDED and not isinstance(v, (dict, list, tuple, set, bytes, bytearray))
                   and not _is_empty(v))
    return "&".join(f"{k}={v}" for k, v in items)


# ---------- 密钥 ----------

def _key_der(text: str, what: str) -> bytes:
    """接受单行 Base64（平台后台给的格式）或完整 PEM（含 BEGIN/END 头，换行随意，也接受写成字面量 \\n 的换行）。"""
    raw = str(text or "").replace("\\n", "\n").replace("\\r", "").strip()
    if not raw:
        raise PaymentConfigError(f"{what}为空")
    m = _PEM_RE.search(raw)
    if m:
        if "ENCRYPTED" in m.group(1):
            raise PaymentConfigError(f"{what}是加密的 PEM，请填未加密的私钥")
        raw = m.group(2)
    elif "-----" in raw:
        raise PaymentConfigError(f"{what}的 PEM 头尾不完整")
    body = "".join(raw.split())
    try:
        return base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError):
        raise PaymentConfigError(f"{what}不是合法的 Base64") from None


def load_private_key(text: str) -> rsa.RSAPrivateKey:
    """商户私钥：PKCS#8（平台生成的格式，BEGIN PRIVATE KEY）或 PKCS#1（BEGIN RSA PRIVATE KEY）。"""
    der = _key_der(text, "商户私钥")
    try:
        key = serialization.load_der_private_key(der, password=None)
    except Exception:  # noqa: BLE001  异常文本不带密钥内容，但统一换成固定提示
        raise PaymentConfigError("商户私钥格式不对（应为平台生成的 RSA 私钥；是否填成了公钥？）") from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise PaymentConfigError("商户私钥不是 RSA 私钥")
    return key


def load_public_key(text: str) -> rsa.RSAPublicKey:
    """平台公钥：X.509 SubjectPublicKeyInfo（BEGIN PUBLIC KEY，平台给的格式）或 PKCS#1（BEGIN RSA PUBLIC KEY）。"""
    der = _key_der(text, "平台公钥")
    try:
        key = serialization.load_der_public_key(der)
    except Exception:  # noqa: BLE001
        raise PaymentConfigError("平台公钥格式不对（应为平台公钥；是否填成了私钥？）") from None
    if not isinstance(key, rsa.RSAPublicKey):
        raise PaymentConfigError("平台公钥不是 RSA 公钥")
    return key


def _same_public_key(a: rsa.RSAPublicKey, b: rsa.RSAPublicKey) -> bool:
    return a.public_numbers() == b.public_numbers()


def sign(params: Mapping[str, Any], private_key: rsa.RSAPrivateKey) -> str:
    data = build_sign_string(params).encode("utf-8")
    return base64.b64encode(private_key.sign(data, padding.PKCS1v15(), hashes.SHA256())).decode("ascii")


def verify(params: Mapping[str, Any], public_key: rsa.RSAPublicKey) -> bool:
    """平台公钥验签。sign 缺失、不是 Base64、签名不对一律 False，不抛异常。"""
    given = params.get("sign")
    if not isinstance(given, str) or not given.strip():
        return False
    # GET 回调里没编码的 "+" 会被解析成空格；Base64 本身不含空格，换回 "+" 不影响安全性（签名照样要对得上）
    text = "".join(given.strip().replace(" ", "+").split())
    try:
        signature = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return False
    try:
        public_key.verify(signature, build_sign_string(params).encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
        return True
    except InvalidSignature:
        return False
    except Exception:  # noqa: BLE001  签名长度不对等
        return False


def timestamp_fresh(params: Mapping[str, Any], now: Optional[float] = None,
                    tolerance: int = TIMESTAMP_TOLERANCE) -> bool:
    """timestamp 是否在本机时间前后 tolerance 秒内（与 SDK 一致：缺失或不是整数都算不新鲜）。"""
    ts = params.get("timestamp")
    if isinstance(ts, bool) or ts is None:
        return False
    text = str(ts).strip()
    if not text.isdigit():
        return False
    now = time.time() if now is None else now
    return abs(now - int(text)) <= tolerance


def is_sign_type_ok(params: Mapping[str, Any]) -> bool:
    """sign_type 不传或为 RSA。传了 MD5 等其他值一律不认（V2 模式下不接受降级）。"""
    st = params.get("sign_type")
    return st is None or (isinstance(st, str) and st.strip().upper() == SIGN_TYPE)


def _code_ok(code: Any) -> bool:
    return not isinstance(code, bool) and (code == 0 or code == "0")


class NotifyVerifier:
    """回调验签只需要平台公钥。"""

    def __init__(self, platform_public_key: str):
        self._public_key = load_public_key(platform_public_key)

    def __repr__(self) -> str:
        return "NotifyVerifier(platform_public_key='**********')"

    def verify(self, params: Mapping[str, Any]) -> bool:
        return is_sign_type_ok(params) and verify(params, self._public_key)


class EpayV2Gateway:
    """易支付 V2 网关，实现 bot.payments.base.PaymentGateway。"""

    # 文档里查单返回没有 pid 字段。上层据此放宽 pid 核对：请求用本商户私钥签名并带本商户号、经 HTTPS 发给网关，
    # 返回经平台公钥验签（平台公钥是全平台共用的，签名本身只证明「是平台说的」，与本次请求的对应靠 HTTPS）
    response_signed = True

    def __init__(self, gateway_url: str, pid: str, merchant_private_key: str, platform_public_key: str,
                 timeout: float = DEFAULT_TIMEOUT, clock: Callable[[], float] = time.time):
        if not gateway_url or not pid or not merchant_private_key or not platform_public_key:
            raise PaymentConfigError("易支付 V2 配置不完整：gateway_url、pid、merchant_private_key、"
                                     "platform_public_key 均不能为空")
        self.base_url = gateway_url.rstrip("/")
        if not self.base_url.lower().startswith("https://"):
            LOGGER.warning("易支付 gateway_url 不是 HTTPS：V2 也必须用 HTTPS，否则查单返回可能被替换成其他订单的平台签名结果")
        self.pid = str(pid)
        self._private_key = load_private_key(merchant_private_key)
        self._public_key = load_public_key(platform_public_key)
        if _same_public_key(self._private_key.public_key(), self._public_key):
            raise PaymentConfigError("platform_public_key 填成了商户公钥：这里要填平台公钥（商户后台 API 信息页里的「平台公钥」）")
        self.timeout = aiohttp.ClientTimeout(total=timeout)
        self._clock = clock

    @classmethod
    def from_config(cls, pay, timeout: float = DEFAULT_TIMEOUT) -> "EpayV2Gateway":
        return cls(pay.gateway_url, pay.pid, pay.merchant_private_key_value(), pay.platform_public_key_value(),
                   timeout=timeout)

    def __repr__(self) -> str:
        return (f"EpayV2Gateway(base_url={self.base_url!r}, pid={self.pid!r}, "
                f"merchant_private_key='**********', platform_public_key='**********')")

    def _signed(self, params: Mapping[str, Any]) -> dict:
        params = {k: v for k, v in params.items() if not _is_empty(v)}
        params["pid"] = self.pid
        params["timestamp"] = str(int(self._clock()))
        params["sign"] = sign(params, self._private_key)
        params["sign_type"] = SIGN_TYPE
        return params

    def _check_response(self, data: Mapping[str, Any], what: str, log_path: str, out_trade_no: str) -> None:
        if not _code_ok(data.get("code")):
            msg = data.get("msg", "")
            LOGGER.warning(f"易支付{what}失败 out_trade_no={log_safe(out_trade_no)} code={log_safe(data.get('code'), 16)} "
                           f"msg={log_safe(msg, 200)}")
            raise PaymentGatewayRejected(f"易支付{what}失败: code={log_safe(data.get('code'), 16)} msg={log_safe(msg, 200)}",
                                         code=data.get("code"), msg=msg)
        if not is_sign_type_ok(data) or not verify(data, self._public_key):
            LOGGER.warning(f"易支付{what}返回验签失败 {log_path} out_trade_no={log_safe(out_trade_no)}")
            raise PaymentGatewayError(f"易支付{what}返回验签失败（检查 platform_public_key 是否为平台公钥）")
        if not timestamp_fresh(data, self._clock()):
            LOGGER.warning(f"易支付{what}返回时间戳超出 {TIMESTAMP_TOLERANCE} 秒 {log_path} "
                           f"timestamp={log_safe(data.get('timestamp'), 16)}")
            raise PaymentGatewayError(f"易支付{what}返回时间戳超出 {TIMESTAMP_TOLERANCE} 秒（检查服务器时间是否准确）")

    async def create_order(self, out_trade_no: str, pay_type: str, name: str, amount: Decimal,
                           notify_url: str, clientip: str, return_url: Optional[str] = None,
                           device: Optional[str] = None) -> CreateResult:
        if pay_type not in PAY_TYPES:
            raise ValueError(f"不支持的支付方式: {pay_type!r}")
        if not out_trade_no or not name or not notify_url or not clientip:
            raise ValueError("out_trade_no、name、notify_url、clientip 不能为空")
        money = format_money(amount)
        params = self._signed({
            "method": CREATE_METHOD,
            "device": device,
            "type": pay_type,
            "out_trade_no": out_trade_no,
            "notify_url": notify_url,
            # V2 文档里 return_url 必填。Bot 没有支付完成页：填回调地址，浏览器跳回时带的是平台签名的参数，
            # 回调接口照常验签处理（幂等），页面显示 success
            "return_url": return_url or notify_url,
            "name": name,
            "money": money,
            "clientip": clientip,
        })
        LOGGER.info(f"易支付V2下单 POST {CREATE_PATH} out_trade_no={log_safe(out_trade_no)} type={pay_type} money={money}")
        data = await request_json(self.base_url, self.timeout, "POST", CREATE_PATH, CREATE_PATH, data=params)
        self._check_response(data, "下单", CREATE_PATH, out_trade_no)
        trade_no = data.get("trade_no")
        if _is_empty(trade_no):
            raise PaymentGatewayError("易支付下单返回缺少 trade_no")
        returned_type = data.get("pay_type")
        kind = PAY_TYPE_KINDS.get(returned_type) if isinstance(returned_type, str) else None
        value = data.get("pay_info")
        if kind is None:
            LOGGER.warning(f"易支付V2下单返回的发起支付类型 Bot 无法展示 out_trade_no={log_safe(out_trade_no)} "
                           f"pay_type={log_safe(returned_type, 32)}")
            raise PaymentGatewayError(f"易支付下单返回的发起支付类型不支持: {log_safe(returned_type, 32)}")
        if not isinstance(value, str) or not value:
            raise PaymentGatewayError("易支付下单返回缺少 pay_info")
        LOGGER.info(f"易支付V2下单成功 out_trade_no={log_safe(out_trade_no)} trade_no={log_safe(trade_no)} kind={kind}")
        return CreateResult(trade_no=str(trade_no), kind=kind, value=value, raw=dict(data))

    async def query_order(self, out_trade_no: str) -> QueryResult:
        if not out_trade_no:
            raise ValueError("out_trade_no 不能为空")
        params = self._signed({"out_trade_no": out_trade_no})
        LOGGER.info(f"易支付V2查单 POST {QUERY_PATH} out_trade_no={log_safe(out_trade_no)}")
        data = await request_json(self.base_url, self.timeout, "POST", QUERY_PATH, QUERY_PATH, data=params)
        self._check_response(data, "查单", QUERY_PATH, out_trade_no)
        returned = data.get("out_trade_no")
        # V2 要求返回里必须有订单号且一致（签名覆盖了它）
        if _is_empty(returned) or str(returned) != out_trade_no:
            raise PaymentGatewayError(f"易支付查单返回的订单号不一致: {log_safe(returned)} != {log_safe(out_trade_no)}")
        returned_pid = data.get("pid")
        if not _is_empty(returned_pid) and str(returned_pid) != self.pid:
            raise PaymentGatewayError(f"易支付查单返回的商户号不一致: {log_safe(returned_pid, 32)}")

        money = None
        if not _is_empty(data.get("money")):
            try:
                money = Decimal(str(data["money"])).quantize(CENT, rounding=ROUND_HALF_UP)
            except InvalidOperation:
                raise PaymentGatewayError(f"易支付查单返回金额不合法: {log_safe(data['money'], 32)}") from None
        status = data.get("status")
        try:
            status = None if _is_empty(status) or isinstance(status, bool) else int(status)
        except (TypeError, ValueError):
            status = None
        trade_no = data.get("trade_no")
        return QueryResult(
            out_trade_no=out_trade_no,
            trade_no=None if _is_empty(trade_no) else str(trade_no),
            pay_type=data.get("type"),
            money=money,
            status=status,
            paid=is_query_paid(data),
            raw=dict(data),
        )
