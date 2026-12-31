"""
二维码消息：发送并记录（chat_id + message_id），以及在取消、超时、付款成功、重复点购买时让旧二维码失效。

失效的做法（尽力而为，失败只记日志，不影响订单状态）：
1. 先删除消息；
2. 删不掉（例如超过 48 小时 Bot 无权删除）时，把图片换成占位图、说明改成「已失效」并去掉按钮，避免继续被扫码；
3. 换图也失败时，只改说明文字并去掉按钮。
成功处理后清掉订单上记录的 message_id（只清仍指向这条消息的记录），重复调用是安全的。

USDT 订单发的是「收款信息」：二维码内容是收款地址（各钱包扫码都认），说明里醒目写出网络、地址、精确数额、剩余时间，
地址和数额用等宽字体（点一下即复制），另带「复制地址 / 复制金额」按钮。失效时同样删除或改成「已失效，请勿再转账」。
"""
import asyncio
import io
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from bot import LOGGER
from bot.payments.base import PAY_URL, CreateResult, log_safe
from bot.payments.qr import render_qrcode_png
from bot.sql_helper import sql_pay_order
from bot.schemas.usdt_chains import info as chain_info
from bot.sql_helper.sql_pay import (CHANNEL_USDT, STATUS_CANCELLED, STATUS_EXPIRED, STATUS_PAID, STATUS_PENDING, PayOrder,
                                    term_text)

PLACEHOLDER_IMAGE = Path(__file__).resolve().parents[2] / "image" / "bot2.png"

REASON_REPLACED = "replaced"
REASON_TEXT = {
    STATUS_PAID: "✅ 已收到付款，这张二维码已失效",
    STATUS_CANCELLED: "❌ 订单已取消，这张二维码已失效，请勿再扫码",
    STATUS_EXPIRED: "⌛ 订单已超时，这张二维码已失效，请勿再扫码",
    REASON_REPLACED: "♻️ 已重新发送二维码，这张已失效，请勿再扫码",
}
USDT_REASON_TEXT = {
    STATUS_PAID: "✅ 已收到付款，这条收款信息已失效",
    STATUS_CANCELLED: "❌ 订单已取消，收款信息已失效，请勿再向该地址转账",
    STATUS_EXPIRED: "⌛ 订单已超时，收款信息已失效，请勿再向该地址转账",
    REASON_REPLACED: "♻️ 已重新发送收款信息，以新消息为准",
}
PAY_TYPE_NAMES = {"alipay": "支付宝", "wxpay": "微信支付"}

OUTCOME_DELETED = "deleted"
OUTCOME_MEDIA = "media_replaced"
OUTCOME_CAPTION = "caption_edited"
OUTCOME_FAILED = "failed"
OUTCOME_NONE = "none"


def _default_client():
    from bot import bot as client  # 延迟导入：测试和导入期不创建 Pyrogram Client
    return client


_client_getter: Callable = _default_client


def set_client_getter(fn: Callable) -> Callable:
    """测试注入假 Telegram 客户端。返回原函数便于恢复。"""
    global _client_getter
    old, _client_getter = _client_getter, fn
    return old


def _ikb(rows):
    from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    keyboard = []
    for row in rows:
        buttons = []
        for text, value, *kind in row:
            if kind and kind[0] == "url":
                buttons.append(InlineKeyboardButton(text, url=value))
            elif kind and kind[0] == "copy_text":
                buttons.append(InlineKeyboardButton(text, copy_text=value))
            else:
                buttons.append(InlineKeyboardButton(text, callback_data=value))
        keyboard.append(buttons)
    return InlineKeyboardMarkup(keyboard)


def pay_way_text(order: PayOrder) -> str:
    """订单的支付方式（给人看）：支付宝 / 微信支付 / USDT · TRC20。"""
    if order.pay_channel == CHANNEL_USDT:
        i = chain_info(order.pay_type)
        return f"{i.coin} · {i.short}" if i else f"USDT（{order.pay_type or '-'}）"
    return PAY_TYPE_NAMES.get(order.pay_type or "", order.pay_type or "-")


def usdt_caption(order: PayOrder, expire_at: datetime, now: Optional[datetime] = None) -> str:
    i = chain_info(order.pay_type)
    coin = i.coin if i else "USDT"
    net = f"{i.network} · {i.short}" if i else (order.pay_type or "-")
    short_net = i.short if i else (order.pay_type or "-")
    now = now or datetime.now()
    left = max(0, int((expire_at - now).total_seconds() // 60))
    amount = order.crypto_amount or "-"
    return (f"💲 **{coin} 付款**\n\n"
            f"🔗 网络：**{net}**\n"
            f"💰 金额：`{amount}` **{coin}**\n"
            f"📮 地址：`{order.crypto_address or '-'}`\n"
            f"（点地址 / 金额即可复制，也可扫码得到地址）\n\n"
            f"⚠️ **到账数额必须正好是 {amount} {coin}，一分不差**\n"
            f"⚠️ **只能用 {short_net} 网络转 {coin}**，转错网络、币种或金额不对都无法到账\n"
            f"⚠️ 从交易所提币时手续费要另算，保证到账正好 {amount}\n\n"
            f"· 商品 | {order.product_name}（{term_text(order.product_kind, order.days)}）\n"
            f"· 订单金额 | {order.amount} 元\n"
            f"· 订单号 | `{order.out_trade_no}`\n"
            f"· 剩余时间 | 约 {left} 分钟（{expire_at.strftime('%H:%M')} 截止，超时后请勿再转账）\n\n"
            f"转账成功后一般几分钟内自动开通；取消或超时后这条收款信息会被删除。")


def qr_caption(order: PayOrder, result: CreateResult, expire_at: datetime) -> str:
    if order.pay_channel == CHANNEL_USDT:
        return usdt_caption(order, expire_at)
    way = PAY_TYPE_NAMES.get(order.pay_type or "", order.pay_type or "")
    text = (f"💳 **请扫码付款**\n\n"
            f"· 商品 | {order.product_name}（{term_text(order.product_kind, order.days)}）\n"
            f"· 金额 | **{order.amount}** 元\n"
            f"· 方式 | {way}\n"
            f"· 订单号 | `{order.out_trade_no}`\n"
            f"· 有效期至 | {expire_at.strftime('%Y-%m-%d %H:%M')}\n\n"
            f"付款后会自动开通；取消或超时后这张二维码会被删除。")
    if result.kind != PAY_URL:
        return text
    return text + "\n扫码不方便时可点下方「前往支付」。"


def qr_buttons(order: PayOrder, result: CreateResult):
    rows = []
    if order.pay_channel == CHANNEL_USDT:
        copy = []
        if order.crypto_address:
            copy.append(("📋 复制地址", order.crypto_address, "copy_text"))
        if order.crypto_amount:
            copy.append(("📋 复制金额", order.crypto_amount, "copy_text"))
        if copy:
            rows.append(copy)
    if result.kind == PAY_URL and result.value.lower().startswith(("https://", "http://")):
        rows.append([("🔗 前往支付", result.value, "url")])
    rows.append([("❌ 取消订单", f"pay:x:{order.out_trade_no}")])
    return _ikb(rows)


async def send_order_qr(chat_id: int, order: PayOrder, result: CreateResult, expire_at: datetime) -> Optional[int]:
    """私聊发送二维码图片并把 message_id 记到订单上。返回 message_id；发送失败抛异常。"""
    if datetime.now() >= expire_at:
        return None
    png = render_qrcode_png(result.value)
    photo = io.BytesIO(png)
    photo.name = "pay_qr.png"
    client = _client_getter()
    message = await client.send_photo(chat_id, photo=photo, caption=qr_caption(order, result, expire_at),
                                      reply_markup=qr_buttons(order, result))
    message_id = getattr(message, "id", None)
    if not message_id:
        raise RuntimeError("收款消息未返回编号")
    saved = await asyncio.to_thread(sql_pay_order.set_qr_message, order.out_trade_no, chat_id, message_id)
    expired = datetime.now() >= expire_at
    if not saved or expired:
        # 发送期间超时、已到账、关单或写入失败。先记消息编号，超时撤回失败仍可在关单时重试。
        if not saved:
            await asyncio.to_thread(sql_pay_order.remember_qr_for_cleanup, order.out_trade_no, chat_id, message_id)
        sent = PayOrder(out_trade_no=order.out_trade_no, pay_channel=order.pay_channel,
                        chat_id=chat_id, qr_message_id=message_id)
        await retire_order_qr(sent, "expired" if expired else "inactive")
        if expired:
            return None
        current = await asyncio.to_thread(sql_pay_order.get_order, order.out_trade_no)
        if current and current.status == STATUS_PENDING:
            raise RuntimeError("收款消息记录失败")
        return None
    return message_id


async def send_or_replace_qr(chat_id: int, order: PayOrder, result: CreateResult, expire_at: datetime,
                             reused: bool) -> Optional[int]:
    """用户点购买后发二维码。复用待支付订单时先让旧二维码失效再重发，同一订单永远只留一张码。"""
    from bot.payments import service
    async with service._order_lock(order.tg):
        current = await asyncio.to_thread(sql_pay_order.get_order, order.out_trade_no)
        if not current or current.status != STATUS_PENDING or datetime.now() >= expire_at:
            return None
        if reused or current.qr_message_id:
            if await retire_order_qr(current, REASON_REPLACED) == OUTCOME_FAILED:
                raise RuntimeError("原收款消息未能撤回或标为失效")
            current = await asyncio.to_thread(sql_pay_order.get_order, order.out_trade_no)
            if not current or current.status != STATUS_PENDING:
                return None
        return await send_order_qr(chat_id, current, result, expire_at)


async def retire_order_qr(order: PayOrder, reason: str) -> str:
    """让订单当前的二维码消息失效。返回 OUTCOME_*。"""
    chat_id, message_id = order.chat_id, order.qr_message_id
    if not chat_id or not message_id:
        return OUTCOME_NONE
    no = order.out_trade_no
    client = _client_getter()
    outcome = OUTCOME_FAILED
    try:
        deleted = await client.delete_messages(chat_id, message_id)
        if deleted:
            outcome = OUTCOME_DELETED
    except Exception as e:  # noqa: BLE001
        LOGGER.info(f"删除二维码消息失败，改为置为失效 out_trade_no={log_safe(no)}: {type(e).__name__}")
    if outcome != OUTCOME_DELETED:
        if order.pay_channel == CHANNEL_USDT:
            head = USDT_REASON_TEXT.get(reason, "这条收款信息已失效，请勿再转账")
        else:
            head = REASON_TEXT.get(reason, '这张二维码已失效，请勿再扫码')
        caption = f"{head}\n订单号：`{no}`"
        try:
            from pyrogram.types import InputMediaPhoto
            await client.edit_message_media(chat_id, message_id,
                                            InputMediaPhoto(str(PLACEHOLDER_IMAGE), caption=caption),
                                            reply_markup=None)
            outcome = OUTCOME_MEDIA
        except Exception as e:  # noqa: BLE001
            LOGGER.info(f"替换二维码图片失败，只改说明 out_trade_no={log_safe(no)}: {type(e).__name__}")
            try:
                await client.edit_message_caption(chat_id, message_id, caption=caption, reply_markup=None)
                outcome = OUTCOME_CAPTION
            except Exception as e2:  # noqa: BLE001
                LOGGER.warning(f"二维码消息无法删除也无法置为失效 out_trade_no={log_safe(no)}: {type(e2).__name__}")
    if outcome != OUTCOME_FAILED:
        sql_pay_order.clear_qr_message(no, message_id)
    LOGGER.info(f"二维码失效处理 out_trade_no={log_safe(no)} reason={reason} outcome={outcome}")
    return outcome
