"""
USDT 付款（自建 BEpusdt）接入现有订单状态机：下单、查单确认、回调处理。只是一个新的付款通道，开通、群提示、
二维码失效、对账、补偿重试、管理员关单 / 补单全部复用 service / fulfill / reconcile 里的现有流程。

和易支付的不同点：
- 订单建单时就记 pay_channel=usdt、pay_type=交易类型（如 usdt.trc20）；trade_no 存 BEpusdt 的 trade_id；
  crypto_address / crypto_amount 存收款地址和应付数额（原样展示，同一地址同金额冲突时 BEpusdt 会加 0.01）。
- 商品仍按人民币定价，BEpusdt 按下单时汇率（fiat=CNY，rate=pay.usdt.rate_param()）换算成 USDT。
- 订单有效期用 pay.usdt.expire_minutes，下单时同样的秒数传给 BEpusdt，两边同时过期。BEpusdt 过期后不再匹配转账，
  所以超时后才转的钱不会自动到账（提示里写清楚，由管理员按交易哈希人工补单）。
- 用户取消订单时不取消 BEpusdt 那边：有效期内已经转了的钱照常匹配、照常开通（cancelled → paid 走迟到付款）。
- 到账二次确认：回调验签、核对订单号 / trade_id / 金额 / 数额 / 地址后，再向 BEpusdt 查单（/api/v1/pay/info），
  status=2 且各字段一致才走 service.handle_paid；status=5（等区块确认）不关单。
"""
import asyncio
from datetime import datetime, timedelta
from typing import Mapping, Optional

from bot import LOGGER
from bot.payments import service
from bot.payments.base import CreateResult, PaymentConfigError, PaymentError, PaymentGatewayRejected, log_safe
from bot.payments.bepusdt_gateway import (STATUS_CONFIRMING, STATUS_EXPIRED, STATUS_SUCCESS, STATUS_WAITING,
                                          BEpusdtGateway, to_decimal, to_int)
from bot.schemas.usdt_chains import info as chain_info
from bot.sql_helper import sql_pay_order
from bot.sql_helper.sql_pay import CHANNEL_USDT, STATUS_PENDING, STATUS_REJECTED, STATUS_FAILED, PayOrder

PAY_KIND = "crypto"  # pay_order.pay_kind；pay_value 存收款地址（二维码内容）

# 回调处理结果
NOTIFY_OK = "ok"                    # 已处理（到账 / 幂等 / 超时关单 / 等待中）
NOTIFY_IGNORED = "ignored"          # 合法但不需要处理（订单已不是待支付等）
NOTIFY_BAD = "bad"                  # 参数 / 订单 / 金额不对（让 BEpusdt 重试也没用，但不能回 ok）
NOTIFY_RETRY = "retry"              # 内部错误或查单失败，让 BEpusdt 稍后重推


def gateway_from_config(pay=None) -> BEpusdtGateway:
    pay = pay or service.pay_config()
    if not pay.usdt.configured():
        raise PaymentConfigError("USDT 通道未配置完整（pay.usdt.api_url / api_token / notify_url）")
    return BEpusdtGateway.from_config(pay)


def coin_of(order: PayOrder) -> str:
    i = chain_info(order.pay_type)
    return i.coin if i else "USDT"


# ---------- 下单 ----------

async def start_usdt_order(tg: int, product_id: int, trade_type: str, gateway=None) -> "service.StartedOrder":
    """
    USDT 下单。与易支付 start_order 相同的资格检查、限流、复用、限购 / 库存、失败关单；只有网关调用和保存的字段不同。
    开关、链、最低金额在这里再校验一次（不只靠按钮）。
    """
    pay = service.pay_config()
    u = pay.usdt
    if not pay.status:
        raise service.OrderRefused("购买功能未开启。")
    if not u.status or trade_type not in u.enabled_trade_types():
        raise service.OrderRefused("USDT 付款暂不可用，请选择其他支付方式。")
    _, product, action = await asyncio.to_thread(service.check_buyer, tg, product_id)
    if product.price < u.min_amount:
        raise service.OrderRefused(f"USDT 付款只支持 {u.min_amount} 元及以上的商品。")
    gateway = gateway or gateway_from_config(pay)

    async with service._order_lock(tg):
        now = datetime.now()
        reused = await asyncio.to_thread(service._reuse_or_limit, tg, pay, now, trade_type)
        if reused is not None:
            LOGGER.info(f"用户已有待支付 USDT 订单，复用 out_trade_no={log_safe(reused.order.out_trade_no)} tg={tg}")
            return reused
        status, order = await asyncio.to_thread(sql_pay_order.create_order, tg, product.id, action,
                                                CHANNEL_USDT, trade_type, expected=product)
        if status == sql_pay_order.CREATE_SOLD_OUT:
            raise service.OrderRefused("这个商品已售罄。")
        if status == sql_pay_order.CREATE_LIMIT:
            raise service.OrderRefused(f"这个商品每人限购 {product.per_user_limit} 次，你已达到上限。")
        if status == sql_pay_order.CREATE_NOT_FOUND:
            raise service.OrderRefused("这个商品已下架。")
        if order is None:
            raise PaymentError("创建订单失败")
        no = order.out_trade_no
        try:
            if not order.goods_no:
                raise PaymentError("订单缺少商品编号")
            # 传给 BEpusdt 的商品名称同样只用不透明编号
            trade = await gateway.create_transaction(
                order_id=no, amount=order.amount, trade_type=trade_type, notify_url=u.notify_url,
                name=order.goods_no, timeout_seconds=u.expire_minutes * 60, rate=u.rate_param())
            if not await asyncio.to_thread(sql_pay_order.set_usdt_payment, no, trade.trade_id, trade.address,
                                           trade.crypto_amount):
                raise PaymentError("保存 USDT 收款信息失败")
        except Exception as e:
            to_status = STATUS_REJECTED if isinstance(e, PaymentGatewayRejected) else STATUS_FAILED
            closed = await asyncio.to_thread(sql_pay_order.close_order, no, to_status)
            LOGGER.warning(f"USDT 下单失败，订单置为 {to_status}={closed} out_trade_no={log_safe(no)}: "
                           f"{type(e).__name__}")
            raise
        LOGGER.info(f"USDT 下单成功 out_trade_no={log_safe(no)} goods_no={order.goods_no} tg={tg} "
                    f"product={product.id} action={action} amount={order.amount} trade_type={trade_type} "
                    f"crypto_amount={log_safe(trade.crypto_amount, 32)}")
        latest = await asyncio.to_thread(sql_pay_order.get_order, no)
        result = CreateResult(trade_no=trade.trade_id, kind=PAY_KIND, value=trade.address, raw=trade.raw)
        return service.StartedOrder(order=latest or order, result=result,
                                    expire_at=order.created_at + timedelta(minutes=u.expire_minutes))


# ---------- 查单确认 ----------

def _mismatch(order: PayOrder, trade) -> Optional[str]:
    """BEpusdt 订单与本地订单是否一致；不一致返回描述。"""
    if trade.order_id != order.out_trade_no:
        return f"订单号 {log_safe(trade.order_id)}"
    if order.trade_no and trade.trade_id != order.trade_no:
        return f"trade_id {log_safe(trade.trade_id)}"
    if trade.trade_type != order.pay_type:
        return f"交易类型 {log_safe(trade.trade_type, 32)}"
    if trade.money is None or trade.money != order.amount:
        return f"金额 {trade.money}"
    if to_decimal(order.crypto_amount) is None or trade.crypto_decimal != to_decimal(order.crypto_amount):
        return f"数额 {log_safe(trade.crypto_amount, 32)}"
    if not trade.address or trade.address != order.crypto_address:
        return f"地址 {log_safe(trade.address, 64)}"
    return None


async def confirm_usdt(order: PayOrder, gateway=None, source: str = service.SOURCE_RECONCILE,
                       tx_hash: Optional[str] = None, notify_raw: Optional[Mapping] = None) -> str:
    """
    向 BEpusdt 查单确认。status=2 且订单号、trade_id、交易类型、金额、数额、地址都一致 → handle_paid；
    status=5 → RESULT_CONFIRMING；其他状态 → RESULT_NOT_PAID；已支付但字段不一致 → RESULT_AMOUNT_MISMATCH（不改订单）。
    查单失败抛异常（调用方按查单失败处理）。
    """
    no = order.out_trade_no
    if not order.trade_no:
        # 下单请求发出但没存下 trade_id（用户没看到收款信息，不可能付款）
        return service.RESULT_NOT_PAID
    gateway = gateway or gateway_from_config()
    trade = await gateway.query_trade(order.trade_no)
    if trade.status not in (STATUS_SUCCESS, STATUS_CONFIRMING):
        return service.RESULT_NOT_PAID
    problem = _mismatch(order, trade)
    if problem:
        LOGGER.warning(f"USDT 查单显示已付但与订单不符，不改订单 out_trade_no={log_safe(no)}: {problem}")
        return service.RESULT_AMOUNT_MISMATCH
    if trade.status == STATUS_CONFIRMING:
        return service.RESULT_CONFIRMING
    tx = tx_hash or trade.tx_hash
    raw = dict(notify_raw) if notify_raw is not None else dict(trade.raw)
    result = await service.handle_paid(no, trade.trade_id, order.amount, order.pay_type, raw, source,
                                       extra={"crypto_tx_hash": tx} if tx else None)
    if result in service.OK_RESULTS and tx:
        # 先由对账（拿不到哈希时）转为已付、之后回调才带来哈希的情况：补记
        await asyncio.to_thread(sql_pay_order.set_crypto_tx_hash, no, tx)
    return result


# ---------- 回调 ----------

async def handle_notify(params: Mapping) -> str:
    """
    处理已验签的 BEpusdt 回调。返回 NOTIFY_*。
    status=2：核对订单号 / trade_id / 金额 / 数额 / 地址 → 查单二次确认 → handle_paid（幂等）。
    status=3：订单仍待支付时查单确认未付后按超时关单（同对账的超时处理：退库存、收款信息失效、私聊用户）。
    status=1：等待支付的心跳（每分钟一次），不处理。
    """
    from bot.payments import reconcile
    no = str(params.get("order_id") or "")[:64]
    no_log = log_safe(no, 64)
    status = to_int(params.get("status"))
    if not no or status is None:
        LOGGER.warning("USDT 回调被拒：缺少 order_id 或 status")
        return NOTIFY_BAD
    if status == STATUS_WAITING:
        return NOTIFY_OK
    order = await asyncio.to_thread(sql_pay_order.get_order, no)
    if order is None or order.pay_channel != CHANNEL_USDT:
        LOGGER.warning(f"USDT 回调被拒：没有这笔 USDT 订单 out_trade_no={no_log} status={status}")
        return NOTIFY_BAD
    trade_id = str(params.get("trade_id") or "")
    if not order.trade_no or trade_id != order.trade_no:
        LOGGER.warning(f"USDT 回调被拒：trade_id 不符 out_trade_no={no_log} trade_id={log_safe(trade_id)}")
        return NOTIFY_BAD

    if status == STATUS_EXPIRED:
        if order.status != STATUS_PENDING:
            return NOTIFY_IGNORED
        try:
            result = await confirm_usdt(order)
        except Exception as e:  # noqa: BLE001  查单失败：交给对账按超时处理
            LOGGER.info(f"USDT 超时回调查单失败，交给对账 out_trade_no={no_log}: {type(e).__name__}")
            return NOTIFY_OK
        if result == service.RESULT_NOT_PAID:
            expired = await reconcile.expire_order(order, datetime.now())
            LOGGER.info(f"USDT 超时回调 out_trade_no={no_log} expired={expired}")
        return NOTIFY_OK

    if status != STATUS_SUCCESS:
        LOGGER.info(f"USDT 回调状态 {status}，忽略 out_trade_no={no_log}")
        return NOTIFY_IGNORED

    amount = to_decimal(params.get("amount"))
    crypto = to_decimal(params.get("actual_amount"))
    token = str(params.get("token") or "")
    if amount is None or amount != order.amount:
        LOGGER.warning(f"USDT 回调被拒：金额不符 out_trade_no={no_log} amount={log_safe(params.get('amount'), 32)} "
                       f"order={order.amount}")
        return NOTIFY_BAD
    if crypto is None or crypto != to_decimal(order.crypto_amount):
        LOGGER.warning(f"USDT 回调被拒：数额不符 out_trade_no={no_log} "
                       f"actual_amount={log_safe(params.get('actual_amount'), 32)} order={order.crypto_amount}")
        return NOTIFY_BAD
    if not token or token != order.crypto_address:
        LOGGER.warning(f"USDT 回调被拒：收款地址不符 out_trade_no={no_log}")
        return NOTIFY_BAD
    tx = str(params.get("block_transaction_id") or "").strip() or None
    if tx == trade_id:
        tx = None
    try:
        result = await confirm_usdt(order, source=service.SOURCE_NOTIFY, tx_hash=tx, notify_raw=params)
    except Exception as e:  # noqa: BLE001  查单失败让 BEpusdt 稍后重推；对账也会继续查
        LOGGER.warning(f"USDT 回调查单确认失败 out_trade_no={no_log}: {type(e).__name__}")
        return NOTIFY_RETRY
    LOGGER.info(f"USDT 回调处理完成 out_trade_no={no_log} result={result}")
    if result in service.OK_RESULTS:
        return NOTIFY_OK
    if result in (service.RESULT_ERROR, service.RESULT_CONFIRMING):
        return NOTIFY_RETRY
    return NOTIFY_BAD


# ---------- 文案 ----------

def expired_text(order: PayOrder) -> str:
    return (f"⌛ 订单已超时关闭，收款信息已失效，**请勿再向该地址转账**。\n订单号：`{order.out_trade_no}`\n"
            f"如果在有效期内已按要求转账，会照常为你开通；超时后才转的无法自动到账，请联系管理员并提供交易哈希。")
