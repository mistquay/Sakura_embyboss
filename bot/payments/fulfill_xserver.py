"""
体验服订单的开通：等同于自动兑换一张体验服开号资格码 / 续期码，规则与兑换码共用 sql_xserver 里的同一段逻辑。

- 体验服开号资格（action=xs_register）：给用户累加 N 天开号资格（没有记录就建一条待开号记录）。
  开号由用户在体验服面板自己完成，有效期 = 资格天数，名额在开号那一刻占用。
- 体验服续期（action=xs_renew）：按续期码规则改到期时间；付款后体验号已经没了的，和续期码一样转为开号资格。

写体验服记录和订单 paid -> fulfilled 在同一个事务里（锁订单行），回调、对账、重试并发也只记一次。
全程只写数据库、不调用体验服接口；之后能不能开号仍按体验服现有规则（名额、每人一次）判断。
"""
import asyncio
from datetime import datetime
from typing import Optional, Tuple

from bot import LOGGER
from bot.func_helper.concurrency import get_user_lock
from bot.payments import service
from bot.payments.base import log_safe
from bot.sql_helper import Session
from bot.sql_helper import sql_pay_order
from bot.sql_helper.sql_pay import ACTION_XS_RENEW, STATUS_FULFILLED, STATUS_PAID, PayOrder, days_text


def _ikb(rows):
    from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in row] for row in rows])


def _xs_tx(out_trade_no: str) -> Tuple[str, Optional[str], object]:
    """返回 (结果, 实际效果, 值)。结果：done / already / skipped / error；效果：granted（值=资格天数）/ renewed（值=到期时间）。"""
    from bot.sql_helper.sql_xserver import xs_grant_in_session, xs_renew_in_session
    with Session() as session:
        try:
            order = sql_pay_order.get_order_for_update(session, out_trade_no)
            if order is None or order.status != STATUS_PAID or order.manual_reason:
                session.rollback()
                done = order is not None and order.status == STATUS_FULFILLED
                return ("already" if done else "skipped"), None, None
            if not order.server_id or order.days is None:
                session.rollback()
                LOGGER.error(f"体验服订单缺少体验服或天数 out_trade_no={log_safe(out_trade_no)}")
                return "error", None, None
            now = datetime.now()
            if order.action == ACTION_XS_RENEW:
                effect, value = xs_renew_in_session(session, order.server_id, order.tg, int(order.days), now)
            else:
                effect, value = "granted", xs_grant_in_session(session, order.server_id, order.tg, int(order.days))
            note = f"xserver {order.server_id} {effect} {value}"
            if not sql_pay_order.mark_fulfilled_in_session(session, out_trade_no, note, now):
                session.rollback()
                return "skipped", None, None
            session.commit()
            return "done", effect, value
        except Exception as e:
            session.rollback()
            LOGGER.error(f"体验服开通异常 out_trade_no={log_safe(out_trade_no)}: {type(e).__name__}: {e}")
            return "error", None, None


def _server_name(server_id: str) -> str:
    from bot.payments.xserver_goods import xs_config
    xc = xs_config(server_id)
    return xc.name if xc is not None else server_id


def done_text(order: PayOrder, effect: str, value) -> str:
    from bot.payments.xserver_goods import REOPEN_WARNING, reopen_blocked
    name = _server_name(order.server_id)
    head = f"订单号：`{order.out_trade_no}`\n商品：{order.product_name}（{days_text(order.days)}）\n"
    if effect == "renewed":
        return (f"🎊 {name}续期成功\n{head}新到期时间：{value.strftime('%Y-%m-%d %H:%M:%S')}\n"
                f"__到期自动删除；主服被封或删号时体验号跟着处理__")
    text = (f"🎉 已获得{name}开号资格 {order.days} 天（累计 {value} 天）\n{head}\n"
            f"请点下方「🧪 去开号」，在体验服面板开号，有效期 = 资格天数。\n"
            f"__到期自动删除；主服被封或删号时体验号跟着处理__")
    if reopen_blocked(order.server_id, order.tg):
        text += f"\n\n{REOPEN_WARNING}"
    return text


async def fulfill_xserver(order: PayOrder) -> str:
    no = order.out_trade_no
    async with get_user_lock(order.tg):
        result, effect, value = await asyncio.to_thread(_xs_tx, no)
    if result == "already":
        return service.FULFILL_ALREADY
    if result == "skipped":
        return service.FULFILL_SKIPPED
    if result != "done":
        raise RuntimeError("体验服开通失败（数据库）")
    LOGGER.info(f"付费体验服开通完成 out_trade_no={log_safe(no)} tg={order.tg} server={order.server_id} "
                f"{effect}={value}")
    buttons = _ikb([[("🧪 去开号", f"xs:h:{order.server_id.encode('utf-8').hex()}")]]) \
        if effect == "granted" else None
    await service.send_user_message(order.tg, done_text(order, effect, value), buttons,
                                    what=f"体验服开通 {log_safe(no)}")
    from bot.payments import group_notice
    await group_notice.announce_xs(order.tg, order.server_id, order.action == ACTION_XS_RENEW,
                                   out_trade_no=order.out_trade_no)
    return service.FULFILL_DONE
