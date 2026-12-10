"""
用户侧购买面板：「💳 购买」→ 按有没有账号列出可买商品 → 选支付方式 → 私聊二维码；取消订单；付费注册「继续开号」。

callback_data 一律用 pay: 前缀并在本模块里锚定（^...$），避免被现有未锚定的 regex（create / members 等）吞掉；
订单号 30 位，最长的 pay:go:<订单号> 为 37 字节，低于 Telegram 的 64 字节上限。
"""
import asyncio

from pyrogram import filters
from pyrogram.helpers import ikb

from bot import LOGGER, bot
from bot.func_helper.filters import user_in_group_on_filter
from bot.func_helper.msg_utils import callAnswer, editMessage
from bot.payments import qr_messages, service
from bot.payments.base import PaymentConfigError, PaymentError, log_safe
from bot.payments.fulfill import awaiting_register_order
from bot.payments.qr_messages import PAY_TYPE_NAMES, REASON_REPLACED
from bot.sql_helper import sql_pay, sql_pay_order
from bot.sql_helper.sql_emby import sql_get_emby
from bot.sql_helper.sql_pay import ACTION_REGISTER, ACTION_RENEW, KIND_NAMES, STATUS_PAID, days_text


def _back_button(has_account: bool):
    return ('🔙 返回', 'members') if has_account else ('🔙 返回', 'back_start')


def _product_line(p) -> str:
    stock = "" if p.stock is None else f"，剩余 {p.stock}"
    limit = "" if p.per_user_limit is None else f"，每人限购 {p.per_user_limit}"
    desc = f"\n   __{p.description}__" if p.description else ""
    return f"· **{p.name}** | {days_text(p.days)} | {p.price} 元{stock}{limit}{desc}"


async def _precheck(call):
    """开关、用户、禁用状态。返回用户或 None（已提示）。"""
    if not service.pay_config().status:
        await callAnswer(call, '购买功能未开启。', True)
        return None
    user = sql_get_emby(tg=call.from_user.id)
    if user is None:
        await callAnswer(call, '⚠️ 数据库没有你，请先 /start。', True)
        return None
    if user.lv == 'c':
        await callAnswer(call, service.DISABLED_TEXT, True)
        return None
    return user


@bot.on_callback_query(filters.regex(r'^pay:buy$') & user_in_group_on_filter)
async def pay_menu(_, call):
    user = await _precheck(call)
    if user is None:
        return
    has_account = bool(user.embyid)
    pending = awaiting_register_order(call.from_user.id) if not has_account else None
    if pending is not None:
        await callAnswer(call, '你有已付款的注册订单')
        return await editMessage(
            call,
            f"✅ 你有一笔已付款的注册订单还没开号\n订单号：`{pending.out_trade_no}`\n\n"
            f"请点「👑 创建账户」，按提示输入 `用户名 安全码`，密码自动生成。",
            ikb([[('👑 创建账户', f'pay:go:{pending.out_trade_no}')], [_back_button(False)]]))
    action = ACTION_RENEW if has_account else ACTION_REGISTER
    products = sql_pay.list_buyable_products(action)
    await callAnswer(call, '💳 购买')
    if not products:
        return await editMessage(call, '🛒 暂时没有可购买的商品，请稍后再来。', ikb([[_back_button(has_account)]]))
    title = '购买续期（时长按续期码规则叠加）' if has_account else '购买注册（付款后创建账户）'
    lines = "\n".join(_product_line(p) for p in products)
    rows = [[(f'{p.name} · {p.price} 元', f'pay:p:{p.id}')] for p in products]
    rows.append([_back_button(has_account)])
    await editMessage(call, f"🛒 **{title}**\n\n{lines}\n\n请选择商品：", ikb(rows))


@bot.on_callback_query(filters.regex(r'^pay:p:\d+$') & user_in_group_on_filter)
async def pay_product(_, call):
    user = await _precheck(call)
    if user is None:
        return
    product_id = int(call.data.split(':')[2])
    try:
        await asyncio.to_thread(service.check_buyer, call.from_user.id, product_id)
    except service.OrderRefused as e:
        return await callAnswer(call, str(e), True)
    product = sql_pay.get_product(product_id)
    pay = service.pay_config()
    types = [t for t in pay.pay_types if t in PAY_TYPE_NAMES]
    if not types:
        return await callAnswer(call, '暂时没有可用的支付方式。', True)
    await callAnswer(call, product.name)
    text = (f"🧾 **确认商品**\n\n{_product_line(product)}\n· 类型 | {KIND_NAMES.get(product.kind, product.kind)}\n\n"
            f"请选择支付方式（订单 {pay.order_expire_minutes} 分钟内有效）：")
    rows = [[(f'{PAY_TYPE_NAMES[t]}', f'pay:t:{product_id}:{t}') for t in types], [('🔙 返回', 'pay:buy')]]
    await editMessage(call, text, ikb(rows))


@bot.on_callback_query(filters.regex(r'^pay:t:\d+:(alipay|wxpay)$') & user_in_group_on_filter)
async def pay_create(_, call):
    user = await _precheck(call)
    if user is None:
        return
    _, _, product_id, pay_type = call.data.split(':')
    tg = call.from_user.id
    await callAnswer(call, '⏳ 正在下单…')
    try:
        started = await service.start_order(tg, int(product_id), pay_type)
    except service.OrderRefused as e:
        return await editMessage(call, f"⚠️ {e}", ikb([[('🔙 返回', 'pay:buy')]]))
    except PaymentConfigError:
        LOGGER.warning("下单失败：支付通道未配置完整")
        return await editMessage(call, '⚠️ 支付通道暂不可用，请联系管理员。', ikb([[('🔙 返回', 'pay:buy')]]))
    except (PaymentError, ValueError) as e:
        LOGGER.warning(f"下单失败 tg={tg}: {type(e).__name__}: {log_safe(e, 200)}")
        return await editMessage(call, '⚠️ 下单失败，请稍后再试。', ikb([[('🔙 返回', 'pay:buy')]]))

    order = started.order
    if started.reused:
        # 同一订单只保留一张二维码：先让旧的失效再重发
        await qr_messages.retire_order_qr(order, REASON_REPLACED)
    try:
        await qr_messages.send_order_qr(tg, order, started.result, started.expire_at)
    except Exception as e:  # noqa: BLE001
        LOGGER.error(f"发送二维码失败 out_trade_no={log_safe(order.out_trade_no)}: {type(e).__name__}")
        return await editMessage(call, f'⚠️ 二维码发送失败，请稍后再点购买重试。\n订单号：`{order.out_trade_no}`',
                                 ikb([[('🔙 返回', 'pay:buy')]]))
    note = "你已有一笔待支付订单，已重新发送它的二维码（旧的已失效）。" if started.reused else "二维码已发送。"
    await editMessage(call, f"💳 {note}\n商品：{order.product_name}\n金额：{order.amount} 元\n"
                            f"订单号：`{order.out_trade_no}`\n\n付款后会自动通知你。",
                      ikb([[_back_button(bool(user.embyid))]]))


@bot.on_callback_query(filters.regex(r'^pay:x:[0-9a-f]{30}$'))
async def pay_cancel(_, call):
    out_trade_no = call.data.split(':')[2]
    result, order = await service.cancel_order(call.from_user.id, out_trade_no)
    text = service.cancel_result_text(result, order)
    await callAnswer(call, text.replace('`', ''), True)
    if result != service.CANCEL_NOT_FOUND:
        await service.send_user_message(call.from_user.id, text, what=f"取消 {log_safe(out_trade_no)}")


@bot.on_callback_query(filters.regex(r'^pay:go:[0-9a-f]{30}$') & user_in_group_on_filter)
async def pay_continue_register(_, call):
    """付费注册继续开号：走现有的「创建账户」对话。等待状态就是订单 status=paid，重启后照样可用。"""
    from bot.func_helper.register_queue import get_register_queue_manager
    from bot.modules.panel.member_panel import create_user

    out_trade_no = call.data.split(':')[2]
    order = sql_pay_order.get_order(out_trade_no)
    if (order is None or order.tg != call.from_user.id or order.action != ACTION_REGISTER
            or order.status != STATUS_PAID or order.manual_reason):
        return await callAnswer(call, '这笔订单已开通或不可用，请回到 /start 查看。', True)
    user = sql_get_emby(tg=call.from_user.id)
    if user is None:
        return await callAnswer(call, '⚠️ 数据库没有你，请先 /start。', True)
    if user.embyid:
        return await callAnswer(call, '💦 你已经有账户啦！如有疑问请联系管理员并提供订单号。', True)
    if await get_register_queue_manager().is_user_busy(call.from_user.id):
        return await callAnswer(call, '⚠️ 你已有注册任务正在排队或处理中，请稍后。', True)
    if await callAnswer(call, '💳 已付款的注册订单，开始创建账户。', True) is False:
        return
    await create_user(_, call, stats=True, paid_order=order)
