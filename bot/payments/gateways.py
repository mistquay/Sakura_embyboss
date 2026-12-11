"""
按 config.json 的 pay.version 选网关：v2 → EpayV2Gateway（RSA），v1 → EpayGateway（MD5）。
上层（下单、查单、对账、管理面板）一律经这里拿网关，不直接 new 具体实现。
"""
from bot.payments.epay_gateway import DEFAULT_TIMEOUT, EpayGateway
from bot.payments.epay_v2_gateway import EpayV2Gateway


def from_config(pay, timeout: float = DEFAULT_TIMEOUT):
    """按版本构造网关。配置缺失或密钥格式不对抛 PaymentConfigError（异常文本不含密钥）。"""
    if pay.is_v2():
        return EpayV2Gateway.from_config(pay, timeout=timeout)
    return EpayGateway.from_config(pay, timeout=timeout)


def version_label(pay) -> str:
    return "V2（RSA 签名）" if pay.is_v2() else "V1（MD5 签名）"
