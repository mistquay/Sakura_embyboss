"""
BEpusdt 网关客户端（自建 USDT 收款，https://github.com/v03413/BEpusdt，按 v1.24.4 源码对接）。

只走内网：Bot → BEpusdt 的下单 / 查单，BEpusdt → Bot 的回调都在同一个 docker 网络里，BEpusdt 不对公网开放。

接口（docs/api/api.md、app/handler/epusdt/epusdt.go）：
- 下单 POST /api/v1/order/create-transaction（JSON，签名）：传 order_id、amount（法币）、fiat=CNY、trade_type、
  rate（汇率浮动，如 ~0.9804）、timeout（秒，BEpusdt 只认 180~3600）、notify_url、redirect_url、name；返回 trade_id、
  actual_amount（应付 USDT，字符串）、token（收款地址）、expiration_time。同一 order_id 再下单会重建订单，所以 Bot
  每次下单都用新的订单号，重复点购买时用库里存的地址和数额原样重发，不再请求 BEpusdt。
- 查单 POST /api/v1/pay/info（JSON，不签名）：按 trade_id 返回 status、money、actual_amount、token、trade_type、
  order_id、trade_url。BEpusdt 没有带签名的商户查单接口，这个接口只靠内网可信（api_url 只能是内网地址）。
- 回调（app/task/notify/notify.go）：POST JSON {trade_id, order_id, amount(法币, 数字), actual_amount(字符串), token,
  block_transaction_id, signature, status}。status 1 = 等待支付（建单后每分钟推一次），2 = 支付成功，3 = 超时（推一次）。
  BEpusdt 只看 HTTP 200（成功回调失败时按 2、4、8…分钟重试，最多 10 次）。

签名（app/utils/utils.go EpusdtSign）：去掉 signature 和空值（null、空字符串），按参数名 ASCII 升序拼成 a=b&c=d，
末尾直接接 API Token 后 MD5，小写十六进制。注意值是 BEpusdt 把 JSON 解析成 map[string]any 之后按 Go 的 %v 输出的：
所有数字都先变成 float64，所以 50.00 签成 "50"、59.90 签成 "59.9"，大数会变成 1e+06 这种写法。这里的 go_text 按同样
规则把值转成签名用的文本（下单时对要发出去的 JSON 值算，回调时对收到的 JSON 原文里的数字算）。

日志：不打印 API Token、签名；外部输入经 log_safe 转义。
"""
import hashlib
import hmac
import json
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Optional

import aiohttp

from bot import LOGGER
from bot.payments.base import PaymentConfigError, PaymentGatewayError, PaymentGatewayRejected, log_safe
from bot.schemas.usdt_chains import is_trade_type

CREATE_PATH = "/api/v1/order/create-transaction"
CANCEL_PATH = "/api/v1/order/cancel-transaction"
INFO_PATH = "/api/v1/pay/info"
FIAT = "CNY"
DEFAULT_TIMEOUT = 10.0
MIN_TIMEOUT_SECONDS = 180
MAX_TIMEOUT_SECONDS = 3600

# BEpusdt 订单状态（app/model/order.go）
STATUS_WAITING = 1
STATUS_SUCCESS = 2
STATUS_EXPIRED = 3
STATUS_CANCELED = 4
STATUS_CONFIRMING = 5  # 链上已匹配到转账，等区块确认
STATUS_FAILED = 6
STATUS_NAMES = {STATUS_WAITING: "等待支付", STATUS_SUCCESS: "支付成功", STATUS_EXPIRED: "已过期",
                STATUS_CANCELED: "已取消", STATUS_CONFIRMING: "等待区块确认", STATUS_FAILED: "交易确认失败"}


class JsonNumber(str):
    """JSON 里的数字原文（不经 float 转换，金额用 Decimal(原文) 比较；签名时按 Go float64 的 %v 输出）。"""


def _load_json(text: str):
    return json.loads(text, parse_float=JsonNumber, parse_int=JsonNumber)


def go_float_text(value: float) -> str:
    """Go strconv.FormatFloat(v, 'g', -1, 64)，即 fmt %v 输出 float64 的样子：取最短表示，十进制指数 < -4 或 >= 6 时
    写成 1.5e+06 / 1e-05（指数至少两位），否则写成普通小数，整数不带小数点。"""
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError("非有限数")
    if value == 0:
        return "-0" if str(value).startswith("-") else "0"
    sign, digits, exponent = Decimal(repr(value)).normalize().as_tuple()
    d = "".join(map(str, digits))
    dp = len(d) + exponent  # 小数点在第几位数字之后
    exp = dp - 1
    neg = "-" if sign else ""
    if exp < -4 or exp >= 6:
        mant = d[0] + ("." + d[1:] if len(d) > 1 else "")
        return f"{neg}{mant}e{'-' if exp < 0 else '+'}{abs(exp):02d}"
    if dp <= 0:
        return f"{neg}0.{'0' * (-dp)}{d}"
    if dp >= len(d):
        return f"{neg}{d}{'0' * (dp - len(d))}"
    return f"{neg}{d[:dp]}.{d[dp:]}"


def go_text(value: Any) -> Optional[str]:
    """签名用的值文本；返回 None 表示该参数不参与签名（null 或空字符串）。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, JsonNumber):
        return go_float_text(float(value))
    if isinstance(value, (int, float, Decimal)):
        return go_float_text(float(value))
    if isinstance(value, str):
        return value if value != "" else None
    raise ValueError(f"不支持签名的值类型: {type(value).__name__}")


def build_sign_string(params: Mapping[str, Any]) -> str:
    items = []
    for k in sorted(str(k) for k in params):
        if k == "signature":
            continue
        text = go_text(params[k])
        if text is not None:
            items.append(f"{k}={text}")
    return "&".join(items)


def sign(params: Mapping[str, Any], token: str) -> str:
    if not token:
        raise PaymentConfigError("BEpusdt 对接令牌为空")
    return hashlib.md5((build_sign_string(params) + token).encode("utf-8")).hexdigest()


def verify(params: Mapping[str, Any], token: str) -> bool:
    given = params.get("signature")
    if not isinstance(given, str) or not given or not token:
        return False
    try:
        expected = sign(params, token)
    except ValueError:
        return False
    return hmac.compare_digest(expected.encode("ascii"), given.strip().lower().encode("utf-8"))


def parse_notify(body: bytes, token: str) -> Optional[dict]:
    """解析并验签回调正文。正文不是 JSON 对象、缺 signature、签名不对都返回 None。数字保留原文（JsonNumber）。"""
    try:
        data = _load_json(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or not verify(data, token):
        return None
    return data


def to_decimal(value: Any) -> Optional[Decimal]:
    """JSON 原文数字 / 字符串 → Decimal；不合法返回 None。不接受 Python float（避免二进制误差）。"""
    if value is None or isinstance(value, (bool, float)):
        return None
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def to_int(value: Any) -> Optional[int]:
    d = to_decimal(value)
    if d is None or d != d.to_integral_value():
        return None
    return int(d)


def tx_hash_from_url(trade_url: Any, trade_id: Optional[str] = None) -> Optional[str]:
    """查单返回只有区块浏览器链接（trade_url），取最后一段当交易哈希。等于 trade_id（未付款时 BEpusdt 用 trade_id 占位）时不算。"""
    if not isinstance(trade_url, str) or not trade_url:
        return None
    tail = trade_url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1].strip()
    if not tail or tail == trade_id or len(tail) < 16 or len(tail) > 128:
        return None
    return tail


@dataclass(frozen=True)
class UsdtTrade:
    """BEpusdt 订单（下单返回 / 查单返回 / 回调里的共同字段）。crypto_amount 保留原文，比较用 Decimal。"""
    trade_id: str
    order_id: str
    trade_type: Optional[str]
    status: Optional[int]
    money: Optional[Decimal]          # 法币金额（元）
    crypto_amount: Optional[str]      # 应付 / 实付加密货币数额（原文）
    address: Optional[str]
    tx_hash: Optional[str] = None
    expiration_seconds: Optional[int] = None
    raw: dict = field(default_factory=dict, repr=False, compare=False)

    @property
    def paid(self) -> bool:
        return self.status == STATUS_SUCCESS

    @property
    def crypto_decimal(self) -> Optional[Decimal]:
        return to_decimal(self.crypto_amount)


def _s(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


class BEpusdtGateway:
    """BEpusdt 网关。api_url 只能是内网地址（查单接口不签名）。"""

    def __init__(self, api_url: str, api_token: str, timeout: float = DEFAULT_TIMEOUT):
        if not api_url or not api_token:
            raise PaymentConfigError("USDT（BEpusdt）配置不完整：pay.usdt.api_url、pay.usdt.api_token 均不能为空")
        if not api_url.lower().startswith(("http://", "https://")):
            raise PaymentConfigError("pay.usdt.api_url 必须以 http:// 或 https:// 开头")
        self.base_url = api_url.rstrip("/")
        self._token = api_token
        self.timeout = aiohttp.ClientTimeout(total=timeout)

    @classmethod
    def from_config(cls, pay, timeout: float = DEFAULT_TIMEOUT) -> "BEpusdtGateway":
        usdt = pay.usdt
        return cls(usdt.api_url, usdt.api_token_value(), timeout=timeout)

    def __repr__(self) -> str:
        return f"BEpusdtGateway(base_url={self.base_url!r}, api_token='**********')"

    async def _post(self, path: str, payload: dict) -> dict:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        try:
            async with aiohttp.ClientSession(timeout=self.timeout) as session:
                async with session.post(self.base_url + path, data=body.encode("utf-8"), allow_redirects=False,
                                        headers={"Content-Type": "application/json"}) as resp:
                    status = resp.status
                    text = await resp.text()
        except Exception as e:  # noqa: BLE001
            LOGGER.warning(f"BEpusdt 请求失败 POST {path}: {type(e).__name__}")
            raise PaymentGatewayError(f"BEpusdt 请求失败 {path}: {type(e).__name__}") from None
        if status != 200:
            LOGGER.warning(f"BEpusdt HTTP {status} POST {path}")
            raise PaymentGatewayError(f"BEpusdt HTTP {status} {path}")
        try:
            data = _load_json(text)
        except ValueError:
            LOGGER.warning(f"BEpusdt 返回非 JSON POST {path}: {log_safe(text, 200)}")
            raise PaymentGatewayError(f"BEpusdt 返回非 JSON {path}") from None
        if not isinstance(data, dict):
            raise PaymentGatewayError(f"BEpusdt 返回格式不对 {path}")
        return data

    @staticmethod
    def _ok(data: Mapping[str, Any]) -> bool:
        return to_int(data.get("status_code")) == 200

    async def create_transaction(self, order_id: str, amount: Decimal, trade_type: str, notify_url: str,
                                 name: str, timeout_seconds: int, rate: Optional[str] = None,
                                 redirect_url: Optional[str] = None) -> UsdtTrade:
        if not is_trade_type(trade_type):
            raise ValueError(f"不支持的交易类型: {trade_type!r}")
        if not order_id or not notify_url or not name:
            raise ValueError("order_id、notify_url、name 不能为空")
        if isinstance(amount, (float, bool)) or Decimal(amount) <= 0:
            raise ValueError("金额必须是大于 0 的 Decimal")
        if not MIN_TIMEOUT_SECONDS <= int(timeout_seconds) <= MAX_TIMEOUT_SECONDS:
            raise ValueError(f"timeout 必须在 {MIN_TIMEOUT_SECONDS}~{MAX_TIMEOUT_SECONDS} 秒之间")
        params = {
            "order_id": order_id,
            # JSON 数字：BEpusdt 按 float64 解析，金额最多两位小数，float 往返不丢精度
            "amount": float(Decimal(amount)),
            "fiat": FIAT,
            "trade_type": trade_type,
            "notify_url": notify_url,
            # 必填但 Bot 不用（不跳转 BEpusdt 收银台），填回调地址
            "redirect_url": redirect_url or notify_url,
            "name": name,
            "timeout": int(timeout_seconds),
        }
        if rate:
            params["rate"] = rate
        params["signature"] = sign(params, self._token)
        LOGGER.info(f"BEpusdt 下单 order_id={log_safe(order_id)} trade_type={trade_type} amount={amount} rate={rate}")
        data = await self._post(CREATE_PATH, params)
        if not self._ok(data):
            msg = data.get("message", "")
            LOGGER.warning(f"BEpusdt 下单被拒 order_id={log_safe(order_id)} msg={log_safe(msg, 200)}")
            raise PaymentGatewayRejected(f"BEpusdt 下单失败: {log_safe(msg, 200)}", code=data.get("status_code"),
                                         msg=msg)
        d = data.get("data")
        if not isinstance(d, dict):
            raise PaymentGatewayError("BEpusdt 下单返回缺少 data")
        trade = UsdtTrade(
            trade_id=_s(d.get("trade_id")) or "", order_id=_s(d.get("order_id")) or "",
            trade_type=_s(d.get("trade_type")), status=to_int(d.get("status")), money=to_decimal(d.get("amount")),
            crypto_amount=_s(d.get("actual_amount")), address=_s(d.get("token")),
            expiration_seconds=to_int(d.get("expiration_time")), raw=dict(d))
        problem = None
        if not trade.trade_id:
            problem = "缺少 trade_id"
        elif trade.order_id != order_id:
            problem = f"订单号不一致 {log_safe(trade.order_id)}"
        elif trade.trade_type != trade_type:
            problem = f"交易类型不一致 {log_safe(trade.trade_type, 32)}"
        elif trade.money is None or trade.money != Decimal(amount):
            problem = f"金额不一致 {log_safe(d.get('amount'), 32)}"
        elif not trade.address:
            problem = "缺少收款地址"
        elif trade.crypto_decimal is None or trade.crypto_decimal <= 0:
            problem = f"应付数额不合法 {log_safe(d.get('actual_amount'), 32)}"
        elif trade.status != STATUS_WAITING:
            problem = f"订单状态不是等待支付 {log_safe(d.get('status'), 8)}"
        if problem:
            LOGGER.warning(f"BEpusdt 下单返回不合法 order_id={log_safe(order_id)}: {problem}")
            raise PaymentGatewayError(f"BEpusdt 下单返回不合法：{problem}")
        LOGGER.info(f"BEpusdt 下单成功 order_id={log_safe(order_id)} trade_id={log_safe(trade.trade_id)} "
                    f"actual_amount={log_safe(trade.crypto_amount, 32)}")
        return trade

    async def query_trade(self, trade_id: str) -> UsdtTrade:
        """按 trade_id 查 BEpusdt 订单。订单不存在、返回失败抛 PaymentGatewayError。"""
        if not trade_id:
            raise ValueError("trade_id 不能为空")
        data = await self._post(INFO_PATH, {"trade_id": trade_id})
        if not self._ok(data):
            raise PaymentGatewayError(f"BEpusdt 查单失败: {log_safe(data.get('message'), 120)}")
        d = data.get("data")
        if not isinstance(d, dict):
            raise PaymentGatewayError("BEpusdt 查单返回缺少 data")
        returned = _s(d.get("trade_id"))
        if returned != trade_id:
            raise PaymentGatewayError(f"BEpusdt 查单返回的 trade_id 不一致: {log_safe(returned)}")
        return UsdtTrade(
            trade_id=returned, order_id=_s(d.get("order_id")) or "", trade_type=_s(d.get("trade_type")),
            status=to_int(d.get("status")), money=to_decimal(d.get("money")),
            crypto_amount=_s(d.get("actual_amount")), address=_s(d.get("token")),
            tx_hash=tx_hash_from_url(d.get("trade_url"), returned), raw=dict(d))

    async def check_token(self) -> bool:
        """连通性 + 令牌检查：用一个不存在的 trade_id 调取消接口。签名对 → 返回「订单不存在」；令牌不对 → 「签名错误」。"""
        params = {"trade_id": "sakura-token-check"}
        params["signature"] = sign(params, self._token)
        data = await self._post(CANCEL_PATH, params)
        msg = str(data.get("message") or "")
        if "签名" in msg or "signature" in msg.lower():
            return False
        return True
