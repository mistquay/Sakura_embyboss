"""
定时对账、超时关单、已付未开通的补偿重试（借用自 Laiqingde/embyboss，按 cancelled / expired 分开和二维码清理改造）。
调度注册在 bot/scheduler/pay_reconcile.py。pay.status 关闭时每轮直接返回（空转）。

为什么要对账：异步回调不保证送达（反代故障、重启、网关重推次数用尽）。每轮对 pending 订单和关单不久的
cancelled / expired / failed 订单逐个查单，已付就走 service.confirm_by_query → handle_paid(reconcile)，复用行锁和幂等。

超时：pending 超过 pay.order_expire_minutes 后，查单确认未付（或查单失败）就置为 expired、退库存、删除二维码、
私聊「订单已超时关闭」。关单后 CLOSED_LOOKBACK_HOURS 小时内继续按退避查单，之后才付的钱照常开通。
查单显示已付但金额或 pid 不符的 pending 订单不关单，留给「需人工处理」。

USDT 订单（pay_channel=usdt）同样在这里对账：confirm_by_query 按订单通道改向 BEpusdt 查单；超时按各自的有效期
（pay.usdt.expire_minutes）算；BEpusdt 显示「等区块确认」的不关单。易支付配置不完整时，只要 USDT 配好了，照样对 USDT
订单对账（易支付订单跳过，与原来「配置不完整就整轮跳过」一致）。

补偿重试：status=paid、未转人工、paid_at 超过 FULFILL_RETRY_AFTER_SECONDS 的订单重新调用开通（开通本身幂等），
指数退避，MAX_FULFILL_ATTEMPTS 次后不再自动重试，私聊用户「已转人工」。注册订单的开通是「提醒用户创建账户」，
同样计次、退避，到上限后只是不再提醒，用户仍可随时点「👑 创建账户」继续开号。
"""
import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from cacheout import Cache

from bot import LOGGER
from bot.payments import gateways, service
from bot.payments.base import PaymentConfigError, PaymentGateway, log_safe
from bot.sql_helper import sql_pay_order
from bot.sql_helper.sql_pay import (ACTION_REGISTER, CHANNEL_USDT, STATUS_EXPIRED, STATUS_FULFILLED,
                                    STATUS_PAID, STATUS_PENDING, PayOrder)

RECONCILE_INTERVAL_SECONDS = 120
CLOSED_LOOKBACK_HOURS = 24
MAX_ORDERS_PER_RUN = 50
MAX_RUN_SECONDS = 90
SCHEDULE_GRACE_SECONDS = 30

CLOSED_QUERY_BACKOFF = (
    (timedelta(hours=1), timedelta(minutes=2)),
    (timedelta(hours=6), timedelta(minutes=10)),
    (timedelta(hours=CLOSED_LOOKBACK_HOURS), timedelta(minutes=30)),
)

FULFILL_RETRY_AFTER_SECONDS = 60
MAX_FULFILL_ATTEMPTS = 8
FULFILL_BACKOFF_BASE_SECONDS = 120
FULFILL_BACKOFF_MAX_SECONDS = 3600
MAX_FULFILL_PER_RUN = 20
# 超时很久仍是 pending（查单显示已付但金额 / pid 不符）的订单进入「需人工处理」
STUCK_PENDING_GRACE = timedelta(minutes=30)

_running = False
_qr_cooldown = Cache(maxsize=512, ttl=600, timer=time.monotonic)


@dataclass
class ReconcileStats:
    skipped: str = ""
    checked: int = 0
    paid: int = 0
    duplicate: int = 0
    expired: int = 0
    not_paid: int = 0
    mismatch: int = 0
    errors: int = 0
    confirming: int = 0
    truncated: bool = False
    fulfill_retried: int = 0
    fulfill_ok: int = 0
    fulfill_failed: int = 0
    fulfill_gave_up: int = 0
    fulfill_reminded: int = 0


def _grace() -> timedelta:
    return timedelta(seconds=SCHEDULE_GRACE_SECONDS)


def fulfill_backoff(attempts: int) -> timedelta:
    seconds = FULFILL_BACKOFF_BASE_SECONDS * (2 ** max(attempts - 1, 0))
    return timedelta(seconds=min(seconds, FULFILL_BACKOFF_MAX_SECONDS))


def gave_up_text(order: PayOrder) -> str:
    if order.action == ACTION_REGISTER:
        return (f"⚠️ 你的注册订单已付款，但还没有创建账户\n订单号：`{order.out_trade_no}`\n"
                f"请在私聊点「👑 创建账户」继续开号；遇到问题请联系管理员并提供订单号。")
    return (f"⚠️ 你的订单已付款，但自动开通多次失败\n订单号：`{order.out_trade_no}`\n"
            f"已转人工处理，请联系管理员并提供订单号。")


def expired_text(order: PayOrder) -> str:
    return (f"⌛ 订单已超时关闭，二维码已失效。\n订单号：`{order.out_trade_no}`\n"
            f"如果已经付了款，会照常为你开通。")


async def reconcile_once(gateway: Optional[PaymentGateway] = None, now: Optional[datetime] = None,
                         clock=time.monotonic) -> ReconcileStats:
    """跑一轮对账。gateway / now / clock 供测试注入；不抛异常。"""
    global _running
    stats = ReconcileStats()
    pay = service.pay_config()
    if not pay.status:
        stats.skipped = "disabled"
        return stats
    if _running:
        LOGGER.warning("上一轮支付对账尚未结束，跳过本轮")
        stats.skipped = "running"
        return stats
    _running = True
    try:
        epay_ok = True
        try:
            gateway = gateway or gateways.from_config(pay)
        except PaymentConfigError as e:
            if not pay.usdt.configured():
                LOGGER.warning(f"支付对账跳过：{log_safe(e, 200)}")
                stats.skipped = "config"
                return stats
            # 只配了 USDT：照常对 USDT 订单对账，易支付订单跳过
            gateway, epay_ok = None, False
        now = now or datetime.now()
        started = clock()
        await _retry_unfulfilled(now, clock, started, stats)
        await _run(gateway, pay, now, clock, started, stats, epay_ok)
        if not stats.truncated:
            await _retry_inactive_qrs(now, clock, started)
    except Exception as e:  # noqa: BLE001  定时任务不能把异常抛给调度器
        LOGGER.error(f"支付对账异常中止: {type(e).__name__}: {log_safe(e, 200)}")
    finally:
        _running = False
    if stats.checked or stats.fulfill_retried:
        LOGGER.info(f"支付对账完成 {stats}")
    return stats


async def _retry_inactive_qrs(now: datetime, clock, started: float):
    # 先完成正常查单和交付。只处理之前留下的消息，避免与刚发生的回调争抢删除。
    _qr_cooldown.delete_expired()
    orders = await asyncio.to_thread(
        sql_pay_order.get_inactive_qrs, now - timedelta(hours=CLOSED_LOOKBACK_HOURS),
        now - timedelta(seconds=FULFILL_RETRY_AFTER_SECONDS), MAX_ORDERS_PER_RUN, list(_qr_cooldown.keys()))
    for order in orders:
        if clock() - started >= MAX_RUN_SECONDS:
            break
        _qr_cooldown.set(order.out_trade_no, True)
        reason = STATUS_PAID if order.status == STATUS_FULFILLED else order.status
        await service.retire_qr(order, reason)


async def _retry_unfulfilled(now: datetime, clock, started: float, stats: ReconcileStats) -> None:
    paid_before = now - timedelta(seconds=FULFILL_RETRY_AFTER_SECONDS)
    retry_before = [now - fulfill_backoff(n) + _grace() for n in range(1, MAX_FULFILL_ATTEMPTS)]
    orders = await asyncio.to_thread(sql_pay_order.get_unfulfilled_paid_orders, paid_before,
                                     retry_before, MAX_FULFILL_PER_RUN)
    for order in orders:
        if clock() - started > MAX_RUN_SECONDS:
            stats.truncated = True
            return
        no = order.out_trade_no
        fn = service.get_fulfiller()
        if fn is None:
            continue
        attempt = await asyncio.to_thread(sql_pay_order.record_fulfill_attempt, no, now)
        if attempt is None:
            continue
        stats.fulfill_retried += 1
        try:
            result = await fn(order)
        except Exception as e:  # noqa: BLE001
            stats.fulfill_failed += 1
            detail = f"out_trade_no={log_safe(no)} action={order.action} tg={order.tg} attempt={attempt}: " \
                     f"{type(e).__name__}: {log_safe(e, 200)}"
            if attempt >= MAX_FULFILL_ATTEMPTS:
                stats.fulfill_gave_up += 1
                LOGGER.error(f"开通补偿重试已达上限，需人工处理 {detail}")
                await service.send_user_message(order.tg, gave_up_text(order), what=f"开通失败 {log_safe(no)}")
            else:
                LOGGER.warning(f"开通补偿重试失败，订单保持 paid {detail}")
            continue
        if result == service.FULFILL_AWAITING_INPUT:
            stats.fulfill_reminded += 1
            if attempt >= MAX_FULFILL_ATTEMPTS:
                stats.fulfill_gave_up += 1
                LOGGER.error(f"注册订单多次提醒仍未开号 out_trade_no={log_safe(no)} tg={order.tg}")
            continue
        stats.fulfill_ok += 1


async def expire_order(order: PayOrder, now: datetime) -> bool:
    """pending → expired（退库存），删除二维码并私聊用户。返回是否命中。"""
    no = order.out_trade_no
    if not await asyncio.to_thread(sql_pay_order.close_order, no, STATUS_EXPIRED, None, now):
        return False
    LOGGER.info(f"订单超时未支付，置为 expired out_trade_no={log_safe(no)}")
    latest = await asyncio.to_thread(sql_pay_order.get_order, no)
    await service.retire_qr(latest or order, STATUS_EXPIRED)
    text = expired_text(order)
    if order.pay_channel == CHANNEL_USDT:
        from bot.payments import usdt_service
        text = usdt_service.expired_text(order)
    await service.send_user_message(order.tg, text, what=f"超时 {log_safe(no)}")
    return True


async def _run(gateway: Optional[PaymentGateway], pay, now: datetime, clock, started: float, stats: ReconcileStats,
               epay_ok: bool = True) -> None:
    backoff = [(upper, interval - _grace()) for upper, interval in CLOSED_QUERY_BACKOFF]
    orders = await asyncio.to_thread(sql_pay_order.get_reconcile_candidates,
                                     now - timedelta(hours=CLOSED_LOOKBACK_HOURS), MAX_ORDERS_PER_RUN, now, backoff,
                                     usdt_only=not epay_ok)
    for order in orders:
        if clock() - started > MAX_RUN_SECONDS:
            stats.truncated = True
            LOGGER.warning(f"支付对账超过 {MAX_RUN_SECONDS} 秒，剩余订单留到下一轮")
            break
        stats.checked += 1
        no = order.out_trade_no
        timed_out = order.status == STATUS_PENDING and order.created_at < now - service.order_expire_delta(order, pay)
        await asyncio.to_thread(sql_pay_order.touch_last_query, no, now)
        query_failed = False
        try:
            result = await service.confirm_by_query(no, gateway=gateway)
        except Exception as e:  # noqa: BLE001
            stats.errors += 1
            query_failed = True
            log = LOGGER.warning if order.status == STATUS_PENDING else LOGGER.info
            log(f"对账查单失败 out_trade_no={log_safe(no)} status={order.status}: {type(e).__name__}")
            result = service.RESULT_ERROR
        if result == service.RESULT_PAID:
            stats.paid += 1
            LOGGER.warning(f"对账发现回调未送达的到账，已转为 paid out_trade_no={log_safe(no)}")
        elif result == service.RESULT_DUPLICATE:
            stats.duplicate += 1
        elif result == service.RESULT_CONFIRMING:
            stats.confirming += 1  # USDT 链上已匹配、等区块确认：不关单，下一轮再查
        elif result in (service.RESULT_AMOUNT_MISMATCH, service.RESULT_PID_MISMATCH):
            stats.mismatch += 1  # 不改订单、不关单，等人工核查
        elif result == service.RESULT_NOT_PAID or query_failed:
            if result == service.RESULT_NOT_PAID:
                stats.not_paid += 1
            # 查单未付或查单请求失败：超时的 pending 照样关单（关单后仍会按退避继续查单，迟到的付款不会丢）
            if timed_out and await expire_order(order, now):
                stats.expired += 1
        else:
            # 网关说已付但写库出错（RESULT_ERROR）等：不关单，下一轮再试
            stats.errors += 1
            LOGGER.warning(f"对账处理结果异常，不关单 out_trade_no={log_safe(no)} result={result}")
