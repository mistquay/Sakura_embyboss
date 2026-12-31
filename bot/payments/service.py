"""
付费订单服务：按商品下单、到账处理、查单确认、用户取消、管理员关单 / 补单 / 重试开通。

到账处理（handle_paid，回调、对账、手动补单共用，借用自 Laiqingde/embyboss 并按商品改造）：
一个事务里 SELECT ... FOR UPDATE 锁订单行 → 核对金额 → 条件 UPDATE 迁移为 paid（pending 或迟到的 cancelled /
expired / failed）→ 提交。提交后依次：删除二维码、私聊「已收到付款」、调用开通。三者都只在本次真正迁移为 paid 时
执行一次（重复回调、并发的回调与对账只会有一方命中），失败只记日志，不回滚 paid（由对账里的补偿重试兜底）。

下单限流（借用）：每人同时最多 1 笔未超时的待支付订单（再点购买会复用它，并删掉旧二维码重发）；60 秒内最多新建
1 单、每小时最多 5 单。网关明确拒单（rejected，平台没建单）的订单不计入这两项，另限每小时最多 10 次；网络超时等
结果不确定的失败单（failed）照常计入。计数直接查 pay_order，重启不清零。同一用户连点由进程内按用户的 asyncio 锁串行化。

时钟：一律 datetime.now()（Bot 进程本地时间），与 emby 表、定时任务一致。
日志：订单号、trade_no 等外部输入一律经 log_safe 转义；密钥不进日志。
"""
import asyncio
import json
from weakref import WeakValueDictionary
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Mapping, Optional, Tuple

from bot import LOGGER
from bot.payments.base import (CreateResult, PaymentConfigError, PaymentError, PaymentGateway,
                               PaymentGatewayRejected, log_safe)
from bot.payments import gateways
from bot.payments.epay_gateway import PAY_TYPES
from bot.sql_helper import Session
from bot.sql_helper import sql_pay, sql_pay_order
from bot.schemas.usdt_chains import is_trade_type
from bot.sql_helper.sql_pay import (ACTION_REGISTER, ACTION_RENEW, ACTION_WHITELIST, KIND_ANY, KIND_REGISTER,
                                    KIND_RENEW, KIND_WHITELIST, LATE_PAYABLE_STATUSES, STATUS_CANCELLED, STATUS_EXPIRED, STATUS_FAILED,
                                    STATUS_FULFILLED, STATUS_PAID, STATUS_PENDING, STATUS_REJECTED, PayOrder,
                                    CHANNEL_USDT)

SOURCE_NOTIFY = "notify"
SOURCE_RECONCILE = "reconcile"
SOURCE_MANUAL = "manual"
SOURCES = (SOURCE_NOTIFY, SOURCE_RECONCILE, SOURCE_MANUAL)

RESULT_PAID = "paid"                # 本次把订单迁移为 paid
RESULT_DUPLICATE = "duplicate"      # 订单已是 paid / fulfilled，幂等返回
RESULT_NOT_FOUND = "not_found"
RESULT_AMOUNT_MISMATCH = "amount_mismatch"
RESULT_PID_MISMATCH = "pid_mismatch"
RESULT_NOT_PAID = "not_paid"        # 查单显示未支付
RESULT_ERROR = "error"              # 数据库等内部错误，可重试
RESULT_CONFIRMING = "confirming"    # USDT：链上已匹配到转账、等区块确认（不关单，等它变成已支付）
OK_RESULTS = (RESULT_PAID, RESULT_DUPLICATE)

# 开通钩子的返回值
FULFILL_DONE = "fulfilled"
FULFILL_ALREADY = "already"
FULFILL_AWAITING_INPUT = "awaiting_input"  # 注册订单：已提醒用户走「创建账户」对话
FULFILL_MANUAL = "manual"                  # 已转人工
FULFILL_SKIPPED = "skipped"

MAX_PENDING_PER_USER = 1
ORDER_MIN_INTERVAL_SECONDS = 60
MAX_ORDERS_PER_HOUR = 5
# 网关明确拒单不计入上面两项（用户可以马上重试），但每次仍会建一行订单、请求一次网关，单独限量防刷
MAX_REJECTED_PER_HOUR = 10
NOTIFY_TIMEOUT_SECONDS = 15

_RAW_EXCLUDED = ("sign", "sign_type", "key", "signature")

DISABLED_TEXT = ("🚫 你的账号当前是禁用状态，不能购买。\n"
                 "可以在「兑换商店」用兑换解封恢复账号，或联系管理员。")
ALREADY_WHITELIST_TEXT = "🌟 你已经是白名单用户，无需购买白名单。"

Fulfiller = Callable[[PayOrder], Awaitable[Any]]
QrRetirer = Callable[[PayOrder, str], Awaitable[Any]]
UserMessenger = Callable[..., Awaitable[Any]]
GroupMessenger = Callable[[str], Awaitable[Any]]


class OrderRefused(PaymentError):
    """下单被拒（开关、商品、资格、限购、库存、限流）。消息可直接展示给用户。"""


def pay_config():
    # 延迟读取 bot.pay：便于测试替换配置，也避免导入期依赖 config.json
    import bot
    return bot.pay


# ---------- 可注入的外部动作（测试替换为假函数） ----------

_fulfiller: Optional[Fulfiller] = None
_qr_retirer: Optional[QrRetirer] = None
_user_messenger: Optional[UserMessenger] = None
_group_messenger: Optional[GroupMessenger] = None


def set_fulfiller(fn: Optional[Fulfiller]) -> Optional[Fulfiller]:
    global _fulfiller
    old, _fulfiller = _fulfiller, fn
    return old


def get_fulfiller() -> Optional[Fulfiller]:
    return _fulfiller


def set_qr_retirer(fn: Optional[QrRetirer]) -> Optional[QrRetirer]:
    global _qr_retirer
    old, _qr_retirer = _qr_retirer, fn
    return old


async def _default_user_messenger(tg: int, text: str, buttons=None) -> None:
    from bot import bot as client  # 延迟导入：测试和导入期不创建 Pyrogram Client
    await client.send_message(tg, text, reply_markup=buttons)


_user_messenger = _default_user_messenger


def set_user_messenger(fn: Optional[UserMessenger]) -> Optional[UserMessenger]:
    global _user_messenger
    old, _user_messenger = _user_messenger, fn
    return old


async def send_user_message(tg: int, text: str, buttons=None, what: str = "") -> bool:
    """私聊用户一条消息：带超时（FloodWait 会就地等待），失败只记 warning。"""
    fn = _user_messenger
    if fn is None:
        return False
    try:
        await asyncio.wait_for(fn(tg, text, buttons), timeout=NOTIFY_TIMEOUT_SECONDS)
        return True
    except Exception as e:  # noqa: BLE001
        LOGGER.warning(f"私聊通知发送失败 tg={tg} {what}: {type(e).__name__}: {log_safe(e, 200)}")
        return False


async def _default_group_messenger(text: str) -> None:
    """发到第一个授权群（与兑换码的群提示 sendMessage(send=True) 相同的群）。没配置群时抛异常，由调用方记日志。"""
    import bot as bot_pkg  # 延迟导入：测试和导入期不创建 Pyrogram Client
    groups = list(getattr(bot_pkg, "group", None) or [])
    if not groups:
        raise RuntimeError("config.group 未配置")
    await bot_pkg.bot.send_message(chat_id=groups[0], text=text)


_group_messenger = _default_group_messenger


def set_group_messenger(fn: Optional[GroupMessenger]) -> Optional[GroupMessenger]:
    global _group_messenger
    old, _group_messenger = _group_messenger, fn
    return old


async def send_group_message(text: str, what: str = "") -> bool:
    """往授权群发一条提示：带超时，失败（群没配置、Bot 被禁言 / 踢出等）只记 warning，不影响开通。"""
    fn = _group_messenger
    if fn is None:
        return False
    try:
        await asyncio.wait_for(fn(text), timeout=NOTIFY_TIMEOUT_SECONDS)
        return True
    except Exception as e:  # noqa: BLE001
        LOGGER.warning(f"群提示发送失败 {what}: {type(e).__name__}: {log_safe(e, 200)}")
        return False


async def retire_qr(order: PayOrder, reason: str) -> None:
    """删除 / 置为失效订单的二维码消息。尽力而为：失败只记日志，不影响订单状态。"""
    fn = _qr_retirer
    if fn is None or order is None or not order.qr_message_id:
        return
    try:
        await asyncio.wait_for(fn(order, reason), timeout=NOTIFY_TIMEOUT_SECONDS)
    except Exception as e:  # noqa: BLE001
        LOGGER.warning(f"清理二维码失败 out_trade_no={log_safe(order.out_trade_no)} reason={reason}: "
                       f"{type(e).__name__}: {log_safe(e, 200)}")


# ---------- 工具 ----------

def sanitize_raw(params: Mapping[str, Any]) -> str:
    clean = {str(k): v for k, v in params.items() if str(k).lower() not in _RAW_EXCLUDED}
    return json.dumps(clean, ensure_ascii=False, sort_keys=True, default=str)


def build_notify_url(notify_domain: str) -> str:
    domain = (notify_domain or "").strip()
    for prefix in ("https://", "http://"):
        if domain.lower().startswith(prefix):
            domain = domain[len(prefix):]
    domain = domain.strip("/")
    if not domain:
        raise PaymentConfigError("pay.notify_domain 未配置")
    return f"https://{domain}/pay/notify"


def _to_money(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, (bool, float)):
        return None
    try:
        money = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return money if money.is_finite() else None


def resolve_action(kind: str, has_account: bool) -> Optional[str]:
    """商品类型 + 用户有没有账号 → 开通动作；不匹配返回 None。"""
    if kind == KIND_REGISTER:
        return None if has_account else ACTION_REGISTER
    if kind == KIND_RENEW:
        return ACTION_RENEW if has_account else None
    if kind == KIND_ANY:
        return ACTION_RENEW if has_account else ACTION_REGISTER
    if kind == KIND_WHITELIST:
        # 有号直接升白名单；没号先走付费开号（与注册商品同一条路），开号时一并升白名单
        return ACTION_WHITELIST if has_account else ACTION_REGISTER
    return None


def buy_visible(user) -> bool:
    """用户面板是否显示「💳 购买」：开关打开、用户存在且不是禁用（lv=c）。"""
    pay = pay_config()
    return bool(pay.status and user is not None and getattr(user, "lv", None) != "c")


def usdt_offered(price, pay=None) -> bool:
    """这个价格的商品能不能用 USDT 付：USDT 开关打开、BEpusdt 配置齐全、至少启用一条链、价格不低于最低金额。"""
    pay = pay or pay_config()
    u = pay.usdt
    try:
        return bool(pay.status and u.status and u.ready() and price is not None and Decimal(price) >= u.min_amount)
    except (InvalidOperation, TypeError, ValueError):
        return False


def _get_user(tg: int):
    from bot.sql_helper.sql_emby import sql_get_emby_by_tg
    return sql_get_emby_by_tg(tg)


def _register_slots_left() -> int:
    from bot import _open
    return int(_open.all_user) - int(_open.tem or 0)


# ---------- 下单 ----------

@dataclass(frozen=True)
class StartedOrder:
    order: PayOrder
    result: CreateResult
    expire_at: datetime
    reused: bool = False


# 与用户操作锁分开。等待者仍持有引用，交接期间不能按 locked() 淘汰。
_order_locks = WeakValueDictionary()


def _order_lock(tg: int) -> asyncio.Lock:
    lock = _order_locks.get(tg)
    if lock is None:
        lock = _order_locks[tg] = asyncio.Lock()
    return lock


def check_buyer(tg: int, product_id: int) -> Tuple[Any, Any, str]:
    """下单前的资格检查（不改数据）：返回 (用户, 商品, 开通动作)，不满足抛 OrderRefused。"""
    pay = pay_config()
    if not pay.status:
        raise OrderRefused("购买功能未开启。")
    user = _get_user(tg)
    if user is None:
        raise OrderRefused("数据库里没有你，请先 /start。")
    if user.lv == "c":
        raise OrderRefused(DISABLED_TEXT)
    product = sql_pay.get_product(product_id)
    if product is None or not product.enabled:
        raise OrderRefused("这个商品已下架。")
    if product.is_xserver:
        from bot.payments import xserver_goods
        try:
            return user, product, xserver_goods.check_xs_buyer(user, product)
        except xserver_goods.XsRefused as e:
            raise OrderRefused(str(e)) from None
    if product.kind == KIND_WHITELIST and user.lv == "a":
        raise OrderRefused(ALREADY_WHITELIST_TEXT)
    action = resolve_action(product.kind, bool(user.embyid))
    if action is None:
        raise OrderRefused("这个商品只卖给还没有账号的人。" if product.kind == KIND_REGISTER
                           else "这个商品需要先有账号。")
    if action == ACTION_REGISTER:
        if sql_pay_order.get_awaiting_register_orders(tg):
            raise OrderRefused("你有一笔已付款的注册订单还没开通，请先点「👑 创建账户」完成开号。")
        if _register_slots_left() <= 0:
            raise OrderRefused("注册名额已满，暂时不能购买注册。")
    return user, product, action


def order_expire_delta(order, pay=None) -> timedelta:
    """订单有效时长：USDT 订单用 pay.usdt.expire_minutes，其余（易支付）用 pay.order_expire_minutes。"""
    pay = pay or pay_config()
    if order is not None and getattr(order, "pay_channel", None) == CHANNEL_USDT:
        return timedelta(minutes=pay.usdt.expire_minutes)
    return timedelta(minutes=pay.order_expire_minutes)


def max_expire_delta(pay=None) -> timedelta:
    pay = pay or pay_config()
    return max(timedelta(minutes=pay.order_expire_minutes), timedelta(minutes=pay.usdt.expire_minutes))


def order_expire_at(order, pay=None) -> datetime:
    return order.created_at + order_expire_delta(order, pay)


def _pay_way_name(order) -> str:
    if getattr(order, "pay_channel", None) == CHANNEL_USDT:
        from bot.schemas.usdt_chains import label
        return f"USDT（{label(order.pay_type)}）" if order.pay_type else "USDT"
    from bot.payments.qr_messages import PAY_TYPE_NAMES
    return PAY_TYPE_NAMES.get(order.pay_type or "", order.pay_type or "易支付")


def _reuse_or_limit(tg: int, pay, now: datetime, want_pay_type: Optional[str] = None) -> Optional[StartedOrder]:
    """
    want_pay_type：本次要用的支付方式。已有待支付订单时，只要其中一方是 USDT 且支付方式不同（易支付 ↔ USDT、
    USDT 换链），就让用户先取消，不复用：BEP20 和 Polygon 用同一个 0x 地址，复用会让用户转到错误的链上。
    易支付之间（支付宝 ↔ 微信）照旧复用。
    """
    active = sql_pay_order.get_active_pending_orders(tg, now - max_expire_delta(pay))
    active = [o for o in active if o.created_at > now - order_expire_delta(o, pay)]
    if len(active) >= MAX_PENDING_PER_USER:
        latest = active[0]
        expire_at = latest.created_at + order_expire_delta(latest, pay)
        if want_pay_type is not None and latest.pay_type and latest.pay_type != want_pay_type and \
                (latest.pay_channel == CHANNEL_USDT or is_trade_type(want_pay_type)):
            minutes = max(1, int((expire_at - now).total_seconds() // 60) + 1)
            raise OrderRefused(f"你有一笔待支付的 {_pay_way_name(latest)} 订单（约 {minutes} 分钟内有效）。"
                               f"要换支付方式，请先在那条付款消息里点「❌ 取消订单」再重新下单。")
        if latest.pay_kind and latest.pay_value:
            result = CreateResult(trade_no=latest.trade_no or "", kind=latest.pay_kind, value=latest.pay_value)
            return StartedOrder(order=latest, result=result, expire_at=expire_at, reused=True)
        minutes = max(1, int((expire_at - now).total_seconds() // 60) + 1)
        raise OrderRefused(f"你有一笔订单正在创建或待支付，请先完成或取消，或约 {minutes} 分钟后再试。")
    hour_ago = now - timedelta(hours=1)
    if sql_pay_order.count_rejected_since(tg, hour_ago) >= MAX_REJECTED_PER_HOUR:
        raise OrderRefused("支付平台多次拒绝下单，请稍后再试或联系管理员。")
    count, latest_at = sql_pay_order.get_order_stats_since(tg, hour_ago)
    if latest_at is not None and (now - latest_at).total_seconds() < ORDER_MIN_INTERVAL_SECONDS:
        wait = ORDER_MIN_INTERVAL_SECONDS - int((now - latest_at).total_seconds())
        raise OrderRefused(f"下单太频繁，请 {max(wait, 1)} 秒后再试。")
    if count >= MAX_ORDERS_PER_HOUR:
        raise OrderRefused(f"一小时内最多下单 {MAX_ORDERS_PER_HOUR} 次，请稍后再试。")
    return None


async def start_order(tg: int, product_id: int, pay_type: str,
                      gateway: Optional[PaymentGateway] = None) -> StartedOrder:
    """
    下单：资格检查 → 限流（已有待支付订单时直接返回它，reused=True）→ 事务内限购 + 预占库存 + 建 pending 单
    → 调网关 → 保存支付链接。网关失败时订单置为 failed（网关明确拒单则为 rejected）并退库存，再抛原异常。
    """
    pay = pay_config()
    if is_trade_type(pay_type):
        from bot.payments import usdt_service
        return await usdt_service.start_usdt_order(tg, product_id, pay_type, gateway=gateway)
    if pay_type not in PAY_TYPES or pay_type not in pay.pay_types:
        raise OrderRefused("这个支付方式暂不可用。")
    _, product, action = await asyncio.to_thread(check_buyer, tg, product_id)
    if not pay.gateway_ready():
        raise PaymentConfigError("支付通道未配置完整")
    notify_url = build_notify_url(pay.notify_domain)
    gateway = gateway or gateways.from_config(pay)

    async with _order_lock(tg):
        now = datetime.now()
        reused = await asyncio.to_thread(_reuse_or_limit, tg, pay, now, pay_type)
        if reused is not None:
            LOGGER.info(f"用户已有待支付订单，复用 out_trade_no={log_safe(reused.order.out_trade_no)} tg={tg}")
            return reused
        status, order = await asyncio.to_thread(sql_pay_order.create_order, tg, product.id, action,
                                                expected=product)
        if status == sql_pay_order.CREATE_SOLD_OUT:
            raise OrderRefused("这个商品已售罄。")
        if status == sql_pay_order.CREATE_LIMIT:
            raise OrderRefused(f"这个商品每人限购 {product.per_user_limit} 次，你已达到上限。")
        if status == sql_pay_order.CREATE_NOT_FOUND:
            raise OrderRefused("这个商品已下架。")
        if order is None:
            raise PaymentError("创建订单失败")
        no = order.out_trade_no
        try:
            # 传给平台的商品名称只用不透明编号（见 sql_pay_order.gen_goods_no），平台通知里看不出买的是什么；
            # Bot 里给用户和管理员看的仍是 product_name
            if not order.goods_no:
                raise PaymentError("订单缺少商品编号")
            result = await gateway.create_order(out_trade_no=no, pay_type=pay_type, name=order.goods_no,
                                                amount=order.amount, notify_url=notify_url, clientip=pay.clientip)
            saved = await asyncio.to_thread(sql_pay_order.set_order_payment, no, result.trade_no, pay_type,
                                            result.kind, result.value)
            if not saved:
                # 回调可能先于下单响应到达。已付款的订单照常交付，不覆盖回调保存的信息。
                current = await asyncio.to_thread(sql_pay_order.get_order, no)
                if not current or current.status not in (STATUS_PAID, STATUS_FULFILLED):
                    raise PaymentError("保存支付信息失败")
        except Exception as e:
            to_status = STATUS_REJECTED if isinstance(e, PaymentGatewayRejected) else STATUS_FAILED
            closed = await asyncio.to_thread(sql_pay_order.close_order, no, to_status)
            LOGGER.warning(f"网关下单失败，订单置为 {to_status}={closed} out_trade_no={log_safe(no)}: {type(e).__name__}")
            raise
        LOGGER.info(f"下单成功 out_trade_no={log_safe(no)} goods_no={order.goods_no} tg={tg} product={product.id} "
                    f"action={action} amount={order.amount}")
        latest = await asyncio.to_thread(sql_pay_order.get_order, no)
        return StartedOrder(order=latest or order, result=result,
                            expire_at=order.created_at + timedelta(minutes=pay.order_expire_minutes))


# ---------- 到账 ----------

def _mark_paid_tx(out_trade_no: str, trade_no: Optional[str], money: Optional[Decimal], pay_type: Optional[str],
                  notify_raw: Optional[str], source: str, operator_tg: Optional[int], extra: Optional[dict] = None
                  ) -> Tuple[str, Optional[PayOrder], Optional[str]]:
    with Session() as session:
        try:
            order = sql_pay_order.get_order_for_update(session, out_trade_no)
            if order is None:
                session.rollback()
                return RESULT_NOT_FOUND, None, None
            if money is not None and money != order.amount:
                session.rollback()
                LOGGER.warning(f"到账金额不符 out_trade_no={log_safe(out_trade_no)} source={source} "
                               f"money={money} amount={order.amount}")
                return RESULT_AMOUNT_MISMATCH, None, None
            if order.status in (STATUS_PAID, STATUS_FULFILLED):
                session.rollback()
                return RESULT_DUPLICATE, None, None
            if order.trade_no and trade_no and str(trade_no) != str(order.trade_no):
                LOGGER.warning(f"到账 trade_no 与下单时不一致（不阻断）out_trade_no={log_safe(out_trade_no)} "
                               f"saved={log_safe(order.trade_no)} got={log_safe(trade_no)}")
            late = order.status in LATE_PAYABLE_STATUSES
            ok, manual = sql_pay_order.mark_paid_in_session(session, order, trade_no, pay_type, notify_raw,
                                                            source, operator_tg, extra=extra)
            if not ok:
                session.rollback()
                LOGGER.error(f"订单状态迁移失败 out_trade_no={log_safe(out_trade_no)} status={order.status}")
                return RESULT_ERROR, None, None
            session.commit()
            session.refresh(order)
            session.expunge(order)
            if late:
                LOGGER.warning(f"已关闭订单收到付款，照常处理 out_trade_no={log_safe(out_trade_no)} "
                               f"source={source} manual={manual}")
            return RESULT_PAID, order, manual
        except Exception as e:
            session.rollback()
            LOGGER.error(f"到账处理异常 out_trade_no={log_safe(out_trade_no)} source={source}: "
                         f"{type(e).__name__}: {log_safe(e, 200)}")
            return RESULT_ERROR, None, None


def paid_notice_text(order: PayOrder, manual: Optional[str]) -> str:
    text = (f"💰 已收到付款\n订单号：`{order.out_trade_no}`\n商品：{order.product_name}\n"
            f"金额：{order.amount} 元\n")
    if order.pay_channel == CHANNEL_USDT and order.crypto_amount:
        from bot.schemas.usdt_chains import info
        i = info(order.pay_type)
        text += f"实收：{order.crypto_amount} {i.coin if i else 'USDT'}（{i.short if i else order.pay_type}）\n"
    if manual:
        reason = sql_pay_order.MANUAL_REASONS.get(manual, manual)
        return text + f"\n⚠️ 这笔订单需要管理员人工处理（{reason}），请联系管理员并提供订单号。"
    return text + "正在为你开通，结果会另行通知。"


async def run_fulfiller(order: PayOrder, source: str) -> Any:
    fn = _fulfiller
    if fn is None:
        LOGGER.info(f"订单已付款，开通钩子未安装 out_trade_no={log_safe(order.out_trade_no)} source={source}")
        return None
    try:
        return await fn(order)
    except Exception as e:  # noqa: BLE001  开通失败不回滚 paid
        LOGGER.error(f"开通失败，订单保持 paid 待补偿 out_trade_no={log_safe(order.out_trade_no)} "
                     f"action={order.action}: {type(e).__name__}: {log_safe(e, 200)}")
        return None


async def handle_paid(out_trade_no: str, trade_no: Optional[str], money: Any, pay_type: Optional[str],
                      notify_raw: Any, source: str, operator_tg: Optional[int] = None,
                      extra: Optional[dict] = None) -> str:
    """
    到账处理（回调、对账、手动补单共用）。返回 RESULT_*。手动补单传 money=None 表示按订单金额。
    extra：迁移为 paid 的同一条 UPDATE 里顺带写的列（USDT 的交易哈希），见 sql_pay_order.PAID_EXTRA_FIELDS。
    """
    if source not in SOURCES:
        raise ValueError(f"未知来源: {source!r}")
    if not out_trade_no:
        return RESULT_NOT_FOUND
    amount = None
    if money is not None or source != SOURCE_MANUAL:
        amount = _to_money(money)
        if amount is None:
            LOGGER.warning(f"到账金额不合法 out_trade_no={log_safe(out_trade_no)} source={source}")
            return RESULT_AMOUNT_MISMATCH
    raw = sanitize_raw(notify_raw) if isinstance(notify_raw, Mapping) else notify_raw
    result, order, manual = await asyncio.to_thread(_mark_paid_tx, out_trade_no, trade_no, amount, pay_type, raw,
                                                    source, operator_tg, extra)
    LOGGER.info(f"到账处理 out_trade_no={log_safe(out_trade_no)} source={source} result={result}")
    if result == RESULT_PAID and order is not None:
        await retire_qr(order, "paid")
        await send_user_message(order.tg, paid_notice_text(order, manual), what=f"到账 {log_safe(out_trade_no)}")
        if not manual:
            await run_fulfiller(order, source)
    return result


async def confirm_by_query(out_trade_no: str, gateway: Optional[PaymentGateway] = None) -> str:
    """
    主动查单：已支付、pid 与配置一致、金额与订单一致才走 handle_paid(reconcile)。查单异常向上抛。
    pid：V1 查单返回必须带 pid 且一致。V2 文档里查单返回没有 pid：请求用本商户私钥签名并带本商户号、经 HTTPS 发给网关，
    返回经平台公钥验签、订单号必须一致，所以 V2 返回不带 pid 时放行，带了就必须一致。
    """
    pay = pay_config()
    order = await asyncio.to_thread(sql_pay_order.get_order, out_trade_no)
    if order is None:
        return RESULT_NOT_FOUND
    if order.pay_channel == CHANNEL_USDT:
        # USDT 订单向 BEpusdt 查（传进来的 gateway 是易支付的，不用）
        from bot.payments import usdt_service
        return await usdt_service.confirm_usdt(order)
    gateway = gateway or gateways.from_config(pay)
    q = await gateway.query_order(out_trade_no)
    if not q.paid:
        return RESULT_NOT_PAID
    returned_pid = q.raw.get("pid")
    if returned_pid is None and getattr(gateway, "response_signed", False):
        pass
    elif returned_pid is None or str(returned_pid) != str(pay.pid):
        LOGGER.warning(f"查单返回 pid 与配置不符，不改订单 out_trade_no={log_safe(out_trade_no)} pid={returned_pid!r}")
        return RESULT_PID_MISMATCH
    if q.money is None or q.money != order.amount:
        LOGGER.warning(f"查单金额与订单不符，不改订单 out_trade_no={log_safe(out_trade_no)} "
                       f"money={q.money} amount={order.amount}")
        return RESULT_AMOUNT_MISMATCH
    return await handle_paid(out_trade_no, q.trade_no, q.money, q.pay_type, q.raw, SOURCE_RECONCILE)


# ---------- 取消 / 关单 ----------

CANCEL_OK = "cancelled"
CANCEL_PAID = "paid"
CANCEL_NOT_FOUND = "not_found"
CANCEL_NOT_PENDING = "not_pending"
CANCEL_UNKNOWN = "unknown"  # 网关说已付但金额或商户号不符：不关单，留给「需人工处理」
CANCEL_CONFIRMING = "confirming"  # USDT：链上已检测到转账、等区块确认，不能取消


async def close_pending(out_trade_no: str, to_status: str, operator_tg: Optional[int] = None,
                        gateway: Optional[PaymentGateway] = None,
                        tg: Optional[int] = None) -> Tuple[str, Optional[PayOrder]]:
    """
    关闭待支付订单（用户取消 / 管理员关单 → cancelled；超时 → expired）。
    先查一次单：已付款就走到账流程并返回 CANCEL_PAID；网关说已付但金额或商户号不符时不关单（CANCEL_UNKNOWN，
    留给「需人工处理」）；查单失败照样关单（关单后 24 小时内对账仍会查这笔，之后才付的钱照常开通，不会丢）。
    关单成功后删除二维码。
    """
    order = await asyncio.to_thread(sql_pay_order.get_order, out_trade_no)
    if order is None or (tg is not None and order.tg != tg):
        return CANCEL_NOT_FOUND, None
    if order.status in (STATUS_PAID, STATUS_FULFILLED):
        return CANCEL_PAID, order
    if order.status != STATUS_PENDING:
        return CANCEL_NOT_PENDING, order
    try:
        result = await confirm_by_query(out_trade_no, gateway=gateway)
    except Exception as e:  # noqa: BLE001
        result = RESULT_ERROR
        LOGGER.info(f"关单前查单失败，照常关单 out_trade_no={log_safe(out_trade_no)}: {type(e).__name__}")
    if result in OK_RESULTS:
        return CANCEL_PAID, await asyncio.to_thread(sql_pay_order.get_order, out_trade_no)
    if result == RESULT_CONFIRMING:
        return CANCEL_CONFIRMING, order
    if result in (RESULT_AMOUNT_MISMATCH, RESULT_PID_MISMATCH):
        LOGGER.warning(f"关单前查单显示已付但金额/商户号不符，不关单 out_trade_no={log_safe(out_trade_no)}")
        return CANCEL_UNKNOWN, order
    if await asyncio.to_thread(sql_pay_order.close_order, out_trade_no, to_status, operator_tg):
        LOGGER.info(f"订单关闭 out_trade_no={log_safe(out_trade_no)} -> {to_status} operator={operator_tg}")
        latest = await asyncio.to_thread(sql_pay_order.get_order, out_trade_no)
        await retire_qr(latest or order, to_status)
        return CANCEL_OK, latest or order
    latest = await asyncio.to_thread(sql_pay_order.get_order, out_trade_no)
    if latest is not None and latest.status in (STATUS_PAID, STATUS_FULFILLED):
        return CANCEL_PAID, latest
    return CANCEL_NOT_PENDING, latest or order


async def cancel_order(tg: int, out_trade_no: str,
                       gateway: Optional[PaymentGateway] = None) -> Tuple[str, Optional[PayOrder]]:
    """用户取消自己的待支付订单。"""
    return await close_pending(out_trade_no, STATUS_CANCELLED, gateway=gateway, tg=tg)


async def admin_close_order(out_trade_no: str, operator_tg: int,
                            gateway: Optional[PaymentGateway] = None) -> Tuple[str, Optional[PayOrder]]:
    return await close_pending(out_trade_no, STATUS_CANCELLED, operator_tg=operator_tg, gateway=gateway)


def cancel_result_text(result: str, order: Optional[PayOrder]) -> str:
    no = order.out_trade_no if order is not None else ""
    return {
        CANCEL_OK: f"✅ 订单已取消，二维码已失效。\n订单号：`{no}`\n如果已经付了款，会照常为你开通。",
        CANCEL_PAID: f"💰 这笔订单已付款，不能取消，正在为你处理。\n订单号：`{no}`",
        CANCEL_NOT_FOUND: "⚠️ 没有找到这笔订单。",
        CANCEL_NOT_PENDING: f"ℹ️ 这笔订单已不是待支付状态，无需取消。\n订单号：`{no}`",
        CANCEL_UNKNOWN: f"⚠️ 暂时无法确认这笔订单的支付状态，没有取消。请联系管理员并提供订单号。\n订单号：`{no}`",
        CANCEL_CONFIRMING: f"⏳ 链上已检测到你的转账，正在等区块确认，不能取消，确认后会自动开通。\n订单号：`{no}`",
    }.get(result, "⚠️ 取消失败，请稍后再试。")


# ---------- 管理员 ----------

MANUAL_PAY_ALLOWED = (STATUS_PENDING, STATUS_CANCELLED, STATUS_EXPIRED, STATUS_FAILED, STATUS_REJECTED)


async def manual_mark_paid(out_trade_no: str, operator_tg: int) -> str:
    """owner 手动补单：确认网关已收款但系统没到账时使用。按订单金额转 paid 并开通，记录操作人。"""
    order = await asyncio.to_thread(sql_pay_order.get_order, out_trade_no)
    if order is None:
        return RESULT_NOT_FOUND
    if order.status not in MANUAL_PAY_ALLOWED:
        return RESULT_DUPLICATE
    LOGGER.warning(f"手动补单 out_trade_no={log_safe(out_trade_no)} operator={operator_tg}")
    return await handle_paid(out_trade_no, None, None, None, {"manual_by": operator_tg}, SOURCE_MANUAL,
                             operator_tg=operator_tg)


async def retry_fulfill(out_trade_no: str) -> Tuple[str, Any]:
    """管理员「重试开通」：清除转人工标记和重试次数后立即开通一次。返回 (reset 结果, 开通结果)。"""
    reset = await asyncio.to_thread(sql_pay_order.reset_for_retry, out_trade_no)
    if reset != "ok":
        return reset, None
    order = await asyncio.to_thread(sql_pay_order.get_order, out_trade_no)
    return reset, await run_fulfiller(order, SOURCE_MANUAL)
