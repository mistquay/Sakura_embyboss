"""
用户侧购买面板：「💳 购买」→ 按有没有账号列出可买商品 → 选支付方式 → 私聊二维码；取消订单；付费注册「继续开号」。
USDT：选「💲 USDT」→ 选转账网络 → 私聊收款信息（网络、地址、精确数额、二维码、剩余时间），只对价格不低于
pay.usdt.min_amount 的商品显示，开关 / 链 / 金额在 service 下单时再校验一次。

callback_data 一律用 pay: 前缀并在本模块里锚定（^...$），避免被现有未锚定的 regex（create / members 等）吞掉；
订单号 30 位，最长的 pay:go:<订单号> 为 37 字节，低于 Telegram 的 64 字节上限。
"""
import asyncio

from pyrogram import enums, filters
from pyrogram.helpers import ikb

from bot import LOGGER, bot
from bot.func_helper.filters import user_in_group_on_filter
from bot.func_helper.msg_utils import callAnswer, editMessage
from bot.payments import qr_messages, service, xserver_goods
from bot.payments.base import PaymentConfigError, PaymentError, PaymentGatewayRejected, log_safe
from bot.payments.fulfill import awaiting_register_order
from bot.payments.qr_messages import PAY_TYPE_NAMES, pay_way_text
from bot.schemas.usdt_chains import TRADE_TYPES, button_label, info as chain_info, label as chain_label
from bot.payments.textfit import fit, short
from bot.sql_helper import sql_pay, sql_pay_order
from bot.sql_helper.sql_emby import sql_get_emby_by_tg
from bot.sql_helper.sql_pay import ACTION_REGISTER, ACTION_RENEW, KIND_NAMES, KIND_WHITELIST, STATUS_PAID, term_text


def _back_button(has_account: bool):
    # back_start 总是渲染「有账号」的键盘；members 会按有没有账号选键盘（没号的能看到「创建账户」）
    return ('🔙 返回', 'members')


def _product_line(p) -> str:
    stock = "" if p.stock is None else f"，剩余 {p.stock}"
    limit = "" if p.per_user_limit is None else f"，每人限购 {p.per_user_limit}"
    desc = f"\n   __{short(p.description, 60)}__" if p.description else ""
    return f"· **{p.name}** | {term_text(p.kind, p.days)} | {p.price} 元{stock}{limit}{desc}"


WHITELIST_HINT = "🌟 白名单：永久账号，不受到期和观看保号检测影响。"


REJECT_MSG_LIMIT = 100


def _is_staff(uid) -> bool:
    """owner 或管理员。运行时读 bot 包（不是 Client），管理员列表可能在运行中被修改。"""
    import bot as bot_pkg
    return bot_pkg.is_owner(uid) or uid in bot_pkg.admins


def create_failed_text(uid, e: Exception) -> str:
    """下单失败提示。owner / 管理员额外看到平台返回的 code 和 msg（经 log_safe 转义截断，只取这两个字段）。"""
    text = '⚠️ 下单失败，请稍后再试。'
    if isinstance(e, PaymentGatewayRejected) and _is_staff(uid):
        text += (f"\n\n支付平台拒绝下单（仅 owner / 管理员可见）：\n"
                 f"code={log_safe(e.code, 16)}\nmsg={log_safe(e.msg, REJECT_MSG_LIMIT)}")
    return text


async def _precheck(call):
    """开关、用户、禁用状态。返回用户或 None（已提示）。"""
    if not service.pay_config().status:
        await callAnswer(call, '购买功能未开启。', True)
        return None
    user = sql_get_emby_by_tg(call.from_user.id)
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
    xs_sections = xserver_goods.buyable_for(call.from_user.id)
    await callAnswer(call, '💳 购买')
    if not products and not xs_sections:
        return await editMessage(call, '🛒 暂时没有可购买的商品，请稍后再来。', ikb([[_back_button(has_account)]]))
    parts, rows = [], []
    if products:
        title = '购买续期（时长按续期码规则叠加）' if has_account else '购买注册（付款后创建账户）'
        if any(p.kind == KIND_WHITELIST for p in products):
            title = '购买续期 / 白名单（续期按续期码规则叠加）' if has_account else '购买注册 / 白名单（付款后创建账户）'
        block = f"🛒 **{title}**\n" + "\n".join(_product_line(p) for p in products)
        if any(p.kind == KIND_WHITELIST for p in products):
            block += f"\n\n{WHITELIST_HINT}"
            if user.lv == 'a':
                block += "\n你已经是白名单用户，无需购买白名单。"
        parts.append(block)
        rows += [[(f'{p.name} · {p.price} 元', f'pay:p:{p.id}')] for p in products]
    for xc, xs_products in xs_sections:
        parts.append(f"🧪 **{xc.name}**\n" + "\n".join(_product_line(p) for p in xs_products))
        rows += [[(f'🧪 {short(xc.name, 8)} · {p.name} · {p.price} 元', f'pay:p:{p.id}')] for p in xs_products]
    rows.append([_back_button(has_account)])
    await editMessage(call, fit("\n\n".join(parts) + "\n\n请选择商品："), ikb(rows))


@bot.on_callback_query(filters.regex(r'^pay:xs:[0-9a-f]{2,100}$') & user_in_group_on_filter)
async def pay_xs_menu(_, call):
    """体验服面板里的「💳 购买」：只列这台体验服的商品。"""
    user = await _precheck(call)
    if user is None:
        return
    sid_hex = call.data.split(':')[2]
    try:
        sid = bytes.fromhex(sid_hex).decode('utf-8')
    except ValueError:
        return await callAnswer(call, '⚠️ 参数错误', True)
    xc = xserver_goods.xs_config(sid)
    back = ikb([[('🔙 返回体验服', f'xs:h:{sid_hex}')]])
    if xc is None:
        return await callAnswer(call, '⚠️ 这台体验服暂未开放', True)
    products = sql_pay.list_buyable_xs_products(sid, xserver_goods.has_xs_account(sid, call.from_user.id))
    await callAnswer(call, f'💳 购买 {xc.name}')
    if not products:
        return await editMessage(call, f'🛒 {xc.name} 暂时没有可购买的商品。', back)
    text = f"🧪 **购买 {xc.name}**\n\n" + "\n".join(_product_line(p) for p in products)
    if xserver_goods.reopen_blocked(sid, call.from_user.id):
        text += f"\n\n{xserver_goods.REOPEN_WARNING}"
    rows = [[(f'{p.name} · {p.price} 元', f'pay:p:{p.id}')] for p in products]
    rows.append([('🔙 返回体验服', f'xs:h:{sid_hex}')])
    await editMessage(call, fit(text + "\n\n请选择商品："), ikb(rows))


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
    usdt_ok = service.usdt_offered(product.price, pay)
    if not types and not usdt_ok:
        return await callAnswer(call, '暂时没有可用的支付方式。', True)
    await callAnswer(call, product.name)
    xs_line = ""
    if product.is_xserver:
        xc = xserver_goods.xs_config(product.server_id)
        xs_line = f"· 体验服 | {xc.name if xc else product.server_id}\n"
        if xserver_goods.reopen_blocked(product.server_id, call.from_user.id):
            # 不拦下单：资格随时可以买，只是这台服设了每人一次、你又开过，买了也开不了号
            xs_line += f"\n{xserver_goods.REOPEN_WARNING}\n"
    text = (f"🧾 **确认商品**\n\n{_product_line(product)}\n· 类型 | {KIND_NAMES.get(product.kind, product.kind)}\n"
            f"{xs_line}{WHITELIST_HINT + chr(10) if product.kind == KIND_WHITELIST else ''}\n请选择支付方式（订单 {pay.order_expire_minutes} 分钟内有效）：")
    rows = [[(f'{PAY_TYPE_NAMES[t]}', f'pay:t:{product_id}:{t}') for t in types]] if types else []
    if usdt_ok:
        text += f"\n💲 USDT 付款按下单时汇率换算，{pay.usdt.expire_minutes} 分钟内有效。"
        rows.append([('💲 USDT', f'pay:u:{product_id}')])
    rows.append([('🔙 返回', 'pay:buy')])
    await editMessage(call, fit(text), ikb(rows))


def _remember_buyer(out_trade_no: str, user) -> None:
    """下单时顺手记下 TG 用户名 / 昵称（订单快照 + tg_profile），管理员退款争议时核对。失败不影响下单。"""
    try:
        from bot.sql_helper import sql_tg_profile
        username, name = sql_tg_profile.profile_from_user(user)
        sql_pay_order.set_order_profile(out_trade_no, username, name)
        sql_tg_profile.record_user(user)
    except Exception as e:  # noqa: BLE001
        LOGGER.warning(f"记录下单 TG 资料失败: {type(e).__name__}")


@bot.on_callback_query(filters.regex(r'^pay:t:\d+:(alipay|wxpay)$') & user_in_group_on_filter)
async def pay_create(_, call):
    user = await _precheck(call)
    if user is None:
        return
    _, _, product_id, pay_type = call.data.split(':')
    await _create_and_send(call, user, int(product_id), pay_type)


USDT_TT_RE = r'(usdt|usdc)\.[a-z0-9]{2,12}'


def _usdt_choices(pay):
    return [t for t in pay.usdt.enabled_trade_types() if t in TRADE_TYPES]


def _network_lines(choices) -> str:
    """选网络页正文里的网络说明：· USDT · TRC20（波场 TRON）。按钮上只放短名。"""
    lines = []
    for t in choices:
        i = chain_info(t)
        lines.append(f"· {chain_label(t)}" + (f"（{i.network}）" if i.network != i.short else ""))
    return "\n".join(lines)


@bot.on_callback_query(filters.regex(r'^pay:u:\d+$') & user_in_group_on_filter)
async def pay_usdt_network(_, call):
    """选了 USDT：选转账网络。"""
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
    choices = _usdt_choices(pay)
    if not service.usdt_offered(product.price, pay) or not choices:
        return await callAnswer(call, 'USDT 付款暂不可用，请选择其他支付方式。', True)
    await callAnswer(call, '💲 USDT')
    text = (f"💲 **USDT 付款 · 选择转账网络**\n\n{_product_line(product)}\n\n"
            f"按下单时的汇率把 {product.price} 元换算成 USDT，"
            f"下一步会给出收款地址和精确到小数的应付数额，{pay.usdt.expire_minutes} 分钟内有效。\n\n"
            f"可选网络：\n{_network_lines(choices)}\n\n"
            f"⚠️ 请选择你**实际要用来转账的网络**：只能用所选网络转账，转错网络无法到账。")
    # 每行一个按钮、文字尽量短：两个一行在手机窄屏上会被截断
    rows = [[(button_label(t), f'pay:uc:{product_id}:{t}')] for t in choices]
    rows.append([('🔙 返回', f'pay:p:{product_id}')])
    await editMessage(call, fit(text), ikb(rows))


@bot.on_callback_query(filters.regex(r'^pay:uc:\d+:' + USDT_TT_RE + r'$') & user_in_group_on_filter)
async def pay_usdt_create(_, call):
    user = await _precheck(call)
    if user is None:
        return
    _, _, product_id, trade_type = call.data.split(':')
    await _create_and_send(call, user, int(product_id), trade_type)


async def _create_and_send(call, user, product_id: int, pay_type: str):
    tg = call.from_user.id
    await callAnswer(call, '⏳ 正在下单…')
    try:
        started = await service.start_order(tg, product_id, pay_type)
    except service.OrderRefused as e:
        return await editMessage(call, f"⚠️ {e}", ikb([[('🔙 返回', 'pay:buy')]]))
    except PaymentConfigError as e:  # 异常文本不含密钥
        LOGGER.warning(f"下单失败：支付通道配置有误：{log_safe(e, 200)}")
        return await editMessage(call, '⚠️ 支付通道暂不可用，请联系管理员。', ikb([[('🔙 返回', 'pay:buy')]]))
    except (PaymentError, ValueError) as e:
        LOGGER.warning(f"下单失败 tg={tg}: {type(e).__name__}: {log_safe(e, 200)}")
        # 平台 msg 是外部文本，可能含 Markdown / HTML 字符：这条提示不做格式解析
        return await editMessage(call, create_failed_text(tg, e), ikb([[('🔙 返回', 'pay:buy')]]),
                                 parse_mode=enums.ParseMode.DISABLED)

    order = started.order
    _remember_buyer(order.out_trade_no, call.from_user)
    usdt = order.pay_channel == sql_pay.CHANNEL_USDT
    what = '收款信息' if usdt else '二维码'
    try:
        if not await qr_messages.send_or_replace_qr(tg, order, started.result, started.expire_at, started.reused):
            return
    except Exception as e:  # noqa: BLE001
        LOGGER.error(f"发送{what}失败 out_trade_no={log_safe(order.out_trade_no)}: {type(e).__name__}")
        return await editMessage(call, f'⚠️ {what}发送失败，请稍后再点购买重试。\n订单号：`{order.out_trade_no}`',
                                 ikb([[('🔙 返回', 'pay:buy')]]))
    note = f"你已有一笔待支付订单，已重新发送它的{what}（旧的已失效）。" if started.reused else f"{what}已发送。"
    extra = f"应付：`{order.crypto_amount}` {pay_way_text(order)}\n" if usdt else ""
    await editMessage(call, f"💳 {note}\n商品：{order.product_name}\n金额：{order.amount} 元\n{extra}"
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
    user = sql_get_emby_by_tg(call.from_user.id)
    if user is None:
        return await callAnswer(call, '⚠️ 数据库没有你，请先 /start。', True)
    if user.embyid:
        return await callAnswer(call, '💦 你已经有账户啦！如有疑问请联系管理员并提供订单号。', True)
    if await get_register_queue_manager().is_user_busy(call.from_user.id):
        return await callAnswer(call, '⚠️ 你已有注册任务正在排队或处理中，请稍后。', True)
    if await callAnswer(call, '💳 已付款的注册订单，开始创建账户。', True) is False:
        return
    await create_user(_, call, stats=True, paid_order=order)
