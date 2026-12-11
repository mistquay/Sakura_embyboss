"""
二维码消息：发送并记录（chat_id + message_id），以及在取消、超时、付款成功、重复点购买时让旧二维码失效。

失效的做法（尽力而为，失败只记日志，不影响订单状态）：
1. 先删除消息；
2. 删不掉（例如超过 48 小时 Bot 无权删除）时，把图片换成占位图、说明改成「已失效」并去掉按钮，避免继续被扫码；
3. 换图也失败时，只改说明文字并去掉按钮。
成功处理后清掉订单上记录的 message_id（只清仍指向这条消息的记录），重复调用是安全的。
"""
import io
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from bot import LOGGER
from bot.payments.base import PAY_URL, CreateResult, log_safe
from bot.payments.qr import render_qrcode_png
from bot.sql_helper import sql_pay_order
from bot.sql_helper.sql_pay import STATUS_CANCELLED, STATUS_EXPIRED, STATUS_PAID, PayOrder, term_text

PLACEHOLDER_IMAGE = Path(__file__).resolve().parents[2] / "image" / "bot2.png"

REASON_REPLACED = "replaced"
REASON_TEXT = {
    STATUS_PAID: "✅ 已收到付款，这张二维码已失效",
    STATUS_CANCELLED: "❌ 订单已取消，这张二维码已失效，请勿再扫码",
    STATUS_EXPIRED: "⌛ 订单已超时，这张二维码已失效，请勿再扫码",
    REASON_REPLACED: "♻️ 已重新发送二维码，这张已失效，请勿再扫码",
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
            else:
                buttons.append(InlineKeyboardButton(text, callback_data=value))
        keyboard.append(buttons)
    return InlineKeyboardMarkup(keyboard)


def qr_caption(order: PayOrder, result: CreateResult, expire_at: datetime) -> str:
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
    if result.kind == PAY_URL and result.value.lower().startswith(("https://", "http://")):
        rows.append([("🔗 前往支付", result.value, "url")])
    rows.append([("❌ 取消订单", f"pay:x:{order.out_trade_no}")])
    return _ikb(rows)


async def send_order_qr(chat_id: int, order: PayOrder, result: CreateResult, expire_at: datetime) -> Optional[int]:
    """私聊发送二维码图片并把 message_id 记到订单上。返回 message_id；发送失败抛异常。"""
    png = render_qrcode_png(result.value)
    photo = io.BytesIO(png)
    photo.name = "pay_qr.png"
    client = _client_getter()
    message = await client.send_photo(chat_id, photo=photo, caption=qr_caption(order, result, expire_at),
                                      reply_markup=qr_buttons(order, result))
    message_id = getattr(message, "id", None)
    if message_id:
        sql_pay_order.set_qr_message(order.out_trade_no, chat_id, message_id)
    return message_id


async def send_or_replace_qr(chat_id: int, order: PayOrder, result: CreateResult, expire_at: datetime,
                             reused: bool) -> Optional[int]:
    """用户点购买后发二维码。复用待支付订单时先让旧二维码失效再重发，同一订单永远只留一张码。"""
    if reused:
        await retire_order_qr(order, REASON_REPLACED)
    return await send_order_qr(chat_id, order, result, expire_at)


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
        caption = f"{REASON_TEXT.get(reason, '这张二维码已失效，请勿再扫码')}\n订单号：`{no}`"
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
