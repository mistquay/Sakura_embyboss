"""
支付管理端。
- 支付设置（仅 owner）：/config →「💳 支付设置」。总开关、订单有效分钟、可用支付方式；网关地址、商户号、回调域名只读显示，
  密钥只显示已配置 / 未配置（密钥只能写在 config.json）。
- 支付订单（管理员）：/config →「🧾 支付订单」或 /pay_order、/pay_orders。查单（订单号 / 平台商品编号 DJ… / TG ID，可向网关实时查，只看不改）、
  按状态 / 日期分页列表、需人工处理列表、重试开通、手动关单；手动补单仅 owner，记录操作人。
callback_data 前缀 paycfg: / payo:，全部锚定。
"""
from datetime import datetime, timedelta

from pyrogram import filters
from pyrogram.helpers import ikb

from bot import LOGGER, api, bot, owners, prefixes, save_config
from bot.func_helper.filters import admins_on_filter, owner_filter
from bot.func_helper.msg_utils import callAnswer, callListen, editMessage, sendMessage
from bot.payments import gateways, reconcile, service
from bot.payments.base import PaymentConfigError, log_safe
from bot.payments.qr_messages import PAY_TYPE_NAMES
from bot.payments.textfit import fit, short
from bot.sql_helper import sql_pay_order
from bot.sql_helper.sql_pay import (ACTION_NAMES, ORDER_STATUSES, REFUNDABLE_STATUSES, STATUS_NAMES, STATUS_PAID,
                                    STATUS_PENDING, term_text)
from bot.sql_helper.sql_pay_order import MANUAL_REASONS

PAGE_SIZE = 8
MANUAL_FETCH_LIMIT = 200
NO_RE = r"[0-9a-f]{30}"


def _t(dt) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else "-"


# ---------- 支付设置（owner） ----------

def _settings_text() -> str:
    pay = service.pay_config()
    types = "、".join(PAY_TYPE_NAMES.get(t, t) for t in pay.pay_types) or "无"
    try:
        notify = service.build_notify_url(pay.notify_domain)
    except Exception:  # noqa: BLE001
        notify = "未配置"
    warn = "" if api.status else "\n\n⚠️ config.json 里 api.status 未打开，回调地址收不到通知，只能靠每 2 分钟的对账补单。"
    problem = _config_problem(pay) if pay.gateway_ready() else None
    if problem:
        warn += f"\n\n⚠️ {problem}"
    if pay.is_v2():
        keys = (f"· 商户私钥 | {'已配置' if pay.merchant_private_key_value() else '未配置'}\n"
                f"· 平台公钥 | {'已配置' if pay.platform_public_key_value() else '未配置'}\n")
    else:
        keys = f"· 商户密钥 | {'已配置' if pay.key_value() else '未配置'}\n"
    return (f"💳 **支付设置**\n\n"
            f"· 总开关 | {'✅ 开' if pay.status else '❎ 关'}\n"
            f"· 订单有效 | {pay.order_expire_minutes} 分钟\n"
            f"· 支付方式 | {types}\n\n"
            f"以下只读，改 config.json 的 pay 段后重启：\n"
            f"· 接口版本 | {gateways.version_label(pay)}\n"
            f"· 网关地址 | `{pay.gateway_url or '未配置'}`\n"
            f"· 商户号 | `{pay.pid or '未配置'}`\n"
            f"{keys}"
            f"· 回调地址 | `{notify}`{warn}")


def _config_problem(pay):
    """试着按配置构造网关（解析密钥），返回可展示的问题描述；没问题返回 None。提示文字不含密钥内容。"""
    try:
        gateways.from_config(pay)
    except PaymentConfigError as e:
        return str(e)
    except Exception as e:  # noqa: BLE001
        return f"支付配置有误：{type(e).__name__}"
    return None


def _settings_ikb():
    pay = service.pay_config()
    rows = [[(f"{'✅' if pay.status else '❎'} 总开关", 'paycfg:st'),
             (f"⏱ 有效 {pay.order_expire_minutes} 分钟", 'paycfg:exp')],
            [(f"{'✅' if t in pay.pay_types else '❎'} {name}", f'paycfg:pt:{t}') for t, name in PAY_TYPE_NAMES.items()],
            [('🛒 商品管理', 'payp:list'), ('🧾 支付订单', 'payo:m')],
            [('🔙 返回主控', 'back_config')]]
    return ikb(rows)


@bot.on_callback_query(filters.regex(r'^paycfg:m$') & owner_filter)
async def paycfg_menu(_, call):
    await callAnswer(call, '💳 支付设置')
    await editMessage(call, fit(_settings_text()), _settings_ikb())


@bot.on_callback_query(filters.regex(r'^paycfg:st$') & owner_filter)
async def paycfg_toggle(_, call):
    pay = service.pay_config()
    if not pay.status:
        if not pay.gateway_ready():
            keys = '商户私钥、平台公钥' if pay.is_v2() else '商户密钥'
            return await callAnswer(call, f'网关地址、商户号、{keys}、回调域名没配齐，不能打开。请先改 config.json 并重启。', True)
        problem = _config_problem(pay)
        if problem:
            return await callAnswer(call, short(f'{problem}。请改 config.json 并重启。', 190), True)
        if not pay.pay_types:
            return await callAnswer(call, '至少要开一种支付方式。', True)
    pay.status = not pay.status
    save_config()
    LOGGER.info(f"【支付设置】owner {call.from_user.id} {'打开' if pay.status else '关闭'}付费功能")
    await callAnswer(call, '已打开' if pay.status else '已关闭')
    await editMessage(call, fit(_settings_text()), _settings_ikb())


@bot.on_callback_query(filters.regex(r'^paycfg:pt:(alipay|wxpay)$') & owner_filter)
async def paycfg_pay_type(_, call):
    pay = service.pay_config()
    t = call.data.split(':')[2]
    pay.pay_types = [x for x in pay.pay_types if x != t] if t in pay.pay_types else pay.pay_types + [t]
    save_config()
    await callAnswer(call, f"{PAY_TYPE_NAMES[t]}：{'已开启' if t in pay.pay_types else '已关闭'}")
    await editMessage(call, fit(_settings_text()), _settings_ikb())


@bot.on_callback_query(filters.regex(r'^paycfg:exp$') & owner_filter)
async def paycfg_expire(_, call):
    await callAnswer(call, '⏱ 订单有效分钟')
    await editMessage(call, "⏱ 请输入订单有效分钟数（1~1440），取消点 /cancel")
    txt = await callListen(call, 120, ikb([[('🔙 返回', 'paycfg:m')]]))
    if txt is False:
        return
    await txt.delete()
    if txt.text == '/cancel':
        return await editMessage(call, fit(_settings_text()), _settings_ikb())
    try:
        minutes = int(txt.text.strip())
        if not 1 <= minutes <= 1440:
            raise ValueError
    except ValueError:
        return await editMessage(call, f"⚠️ 请输入 1~1440 的整数，你输入的是 `{txt.text}`",
                                 ikb([[('♻️ 重新输入', 'paycfg:exp'), ('🔙 返回', 'paycfg:m')]]))
    service.pay_config().order_expire_minutes = minutes
    save_config()
    await editMessage(call, fit("✅ 已保存\n\n" + _settings_text()), _settings_ikb())


# ---------- 订单（管理员） ----------

def order_detail_text(o) -> str:
    manual = MANUAL_REASONS.get(o.manual_reason, o.manual_reason) if o.manual_reason else "否"
    if o.status == STATUS_PAID and not o.manual_reason and (o.fulfill_attempts or 0) >= reconcile.MAX_FULFILL_ATTEMPTS:
        manual = MANUAL_REASONS[sql_pay_order.MANUAL_GAVE_UP]
    return fit(f"🧾 **订单** `{o.out_trade_no}`\n\n"
            f"· 用户 | [{o.tg}](tg://user?id={o.tg})\n"
            f"· 平台商品编号 | `{o.goods_no or '-（旧订单，传的是商品名）'}`\n"
            f"· 商品 | #{o.product_id} {o.product_name}（{term_text(o.product_kind, o.days)}）\n"
            f"· 开通动作 | {ACTION_NAMES.get(o.action, o.action)}"
            f"{f'（体验服 {o.server_id}）' if o.server_id else ''}\n"
            f"· 金额 | {o.amount} 元  {PAY_TYPE_NAMES.get(o.pay_type or '', o.pay_type or '-')}\n"
            f"· 状态 | **{STATUS_NAMES.get(o.status, o.status)}**\n"
            f"· 需人工 | {manual}\n"
            f"· 网关流水 | `{o.trade_no or '-'}`\n"
            f"· 创建 | {_t(o.created_at)}\n"
            f"· 付款 | {_t(o.paid_at)}（{o.paid_source or '-'}）\n"
            f"· 完成 | {_t(o.fulfilled_at)}\n"
            f"· 取消 / 过期 | {_t(o.cancelled_at)} / {_t(o.expired_at)}\n"
            f"· 自动开通次数 | {o.fulfill_attempts or 0}\n"
            f"· 操作人 | {o.operator_tg or '-'}\n"
            f"· 开通记录 | {short(o.fulfill_note or '-', 120)}"
            f"{_refund_line(o)}")


def _refund_line(o) -> str:
    if not o.refunded_at:
        return ""
    note = f"：{short(o.refund_note, 60)}" if o.refund_note else ""
    return f"\n· 退款 / 拒付 | {_t(o.refunded_at)}（操作人 {o.operator_tg or '-'}）{note}"


def order_detail_ikb(o, is_owner: bool):
    no = o.out_trade_no
    rows = [[('🔄 向网关查单', f'payo:gq:{no}')]]
    if o.status == STATUS_PAID:
        rows.append([('🔁 重试开通', f'payo:rt:{no}')])
    if o.status == STATUS_PENDING:
        rows.append([('❌ 手动关单', f'payo:cl:{no}')])
    if is_owner and o.status in service.MANUAL_PAY_ALLOWED:
        rows.append([('✅ 手动补单', f'payo:mp:{no}')])
    row = [('🗂 用户档案', f'xsq:u:{o.tg}')]
    if o.status in REFUNDABLE_STATUSES:
        row.append(('💸 标记退款/拒付', f'xsq:rf:{no}'))
    rows.append(row)
    rows.append([('🧾 订单菜单', 'payo:m')])
    return ikb(rows)


def _order_line(o) -> str:
    flag = " ⚠️" if o.manual_reason else ""
    return f"…{o.out_trade_no[-8:]} {STATUS_NAMES.get(o.status, o.status)}{flag} | {o.tg} | " \
           f"{short(o.product_name, 10)} | {o.amount}元 | {o.created_at.strftime('%m-%d %H:%M')}"


def _orders_view(title: str, orders, nav_row=None, footer: str = ""):
    text = f"🧾 **{title}**\n\n" + ("\n".join(_order_line(o) for o in orders) if orders else "没有订单。")
    text = fit(text + footer)
    rows = [[(f"{o.out_trade_no[-8:]} {STATUS_NAMES.get(o.status, o.status)} {o.amount}元", f'payo:v:{o.out_trade_no}')]
            for o in orders]
    if nav_row:
        rows.append(nav_row)
    rows.append([('🧾 订单菜单', 'payo:m')])
    return text, ikb(rows)


def list_view(status: str, page: int, day=None):
    rows, total = sql_pay_order.list_orders(None if status == 'all' else status, day, page, PAGE_SIZE)
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    nav = []
    if day is None:
        if page > 1:
            nav.append(('⬅️ 上一页', f'payo:l:{status}:{page - 1}'))
        if page < pages:
            nav.append(('➡️ 下一页', f'payo:l:{status}:{page + 1}'))
    name = '全部' if status == 'all' else STATUS_NAMES.get(status, status)
    day_text = f" {day.strftime('%Y-%m-%d')}" if day else ""
    return _orders_view(f"订单列表：{name}{day_text}（第 {page}/{pages} 页，共 {total} 笔）", rows, nav or None)


def manual_view(page: int = 1):
    stuck_before = datetime.now() - timedelta(minutes=service.pay_config().order_expire_minutes) \
        - reconcile.STUCK_PENDING_GRACE
    orders = sql_pay_order.get_manual_orders(stuck_before, reconcile.MAX_FULFILL_ATTEMPTS, MANUAL_FETCH_LIMIT)
    pages = max(1, (len(orders) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(page, 1), pages)
    nav = []
    if page > 1:
        nav.append(('⬅️ 上一页', f'payo:man:{page - 1}'))
    if page < pages:
        nav.append(('➡️ 下一页', f'payo:man:{page + 1}'))
    footer = "\n\n包括：已付款但转人工 / 自动开通次数用完的订单，以及超时很久仍待支付（查单金额或商户号不符）的订单。"
    return _orders_view(f"需人工处理（第 {page}/{pages} 页，共 {len(orders)} 笔）",
                        orders[(page - 1) * PAGE_SIZE: page * PAGE_SIZE], nav or None, footer)


def _menu_ikb():
    status_rows = [[(STATUS_NAMES[s], f'payo:l:{s}:1') for s in ORDER_STATUSES[i:i + 3]]
                   for i in range(0, len(ORDER_STATUSES), 3)]
    return ikb(status_rows + [[('📋 全部', 'payo:l:all:1'), ('🛠 需人工处理', 'payo:man:1')],
                              [('🔍 查单（订单号 / DJ编号 / TG ID）', 'payo:q')],
                              [('🗂 查人（体验服 / 群提示码 / 时间点）', 'xsq:f')],
                              [('🔙 返回主控', 'back_config')]])


MENU_TEXT = ("🧾 **支付订单**\n\n按状态查看订单列表，或输入订单号 / 平台商品编号（DJ 开头，支付平台通知里的商品名称）"
             " / TG ID 查单。\n"
             "命令：`/pay_order 订单号、DJ编号或TGID`、`/pay_orders 状态 日期 页码`（状态：all / manual / "
             + " / ".join(ORDER_STATUSES) + "，日期如 2026-12-10）")


@bot.on_callback_query(filters.regex(r'^payo:m$') & admins_on_filter)
async def payo_menu(_, call):
    await callAnswer(call, '🧾 支付订单')
    await editMessage(call, MENU_TEXT, _menu_ikb())


@bot.on_callback_query(filters.regex(r'^payo:l:(all|' + '|'.join(ORDER_STATUSES) + r'):\d+$') & admins_on_filter)
async def payo_list(_, call):
    _, _, status, page = call.data.split(':')
    await callAnswer(call, '📋 订单列表')
    text, kb = list_view(status, int(page))
    await editMessage(call, text, kb)


@bot.on_callback_query(filters.regex(r'^payo:man:\d+$') & admins_on_filter)
async def payo_manual(_, call):
    await callAnswer(call, '🛠 需人工处理')
    text, kb = manual_view(int(call.data.split(':')[2]))
    await editMessage(call, text, kb)


def lookup(query: str):
    """订单号 / 平台商品编号（DJ…）→ (订单, None)；编号前缀命中多笔 → (None, 订单列表)；TG ID → 该用户最近订单列表。"""
    query = (query or "").strip()
    if len(query) == 30:
        return sql_pay_order.get_order(query), None
    if query[:2].upper() == sql_pay_order.GOODS_NO_PREFIX:
        orders = sql_pay_order.find_orders_by_goods_no(query, limit=PAGE_SIZE)
        if len(orders) == 1:
            return orders[0], None
        return None, (orders or None)
    if query.lstrip('-').isdigit():
        return None, sql_pay_order.get_user_orders(int(query), limit=PAGE_SIZE)
    return None, None


NOT_FOUND_TEXT = "⚠️ 没找到。请输入 30 位订单号、DJ 开头的平台商品编号或纯数字 TG ID。"


def lookup_title(query: str) -> str:
    query = (query or "").strip()
    if query[:2].upper() == sql_pay_order.GOODS_NO_PREFIX:
        return f"商品编号 {query} 的订单"
    return f"用户 {query} 最近的订单"


@bot.on_callback_query(filters.regex(r'^payo:q$') & admins_on_filter)
async def payo_query(_, call):
    await callAnswer(call, '🔍 查单')
    await editMessage(call, "🔍 请输入订单号（30 位）、平台商品编号（DJ 开头）或用户 TG ID，取消点 /cancel")
    txt = await callListen(call, 120, ikb([[('🔙 返回', 'payo:m')]]))
    if txt is False:
        return
    await txt.delete()
    if txt.text == '/cancel':
        return await editMessage(call, MENU_TEXT, _menu_ikb())
    order, orders = lookup(txt.text)
    if order is not None:
        return await editMessage(call, order_detail_text(order), order_detail_ikb(order, call.from_user.id in owners))
    if orders is not None:
        text, kb = _orders_view(lookup_title(txt.text), orders)
        return await editMessage(call, text, kb)
    await editMessage(call, NOT_FOUND_TEXT, ikb([[('🔙 返回', 'payo:m')]]))


@bot.on_callback_query(filters.regex(rf'^payo:v:{NO_RE}$') & admins_on_filter)
async def payo_view(_, call):
    order = sql_pay_order.get_order(call.data.split(':')[2])
    if order is None:
        return await callAnswer(call, '订单不存在', True)
    await callAnswer(call, '🧾 订单详情')
    await editMessage(call, order_detail_text(order), order_detail_ikb(order, call.from_user.id in owners))


@bot.on_callback_query(filters.regex(rf'^payo:gq:{NO_RE}$') & admins_on_filter)
async def payo_gateway_query(_, call):
    no = call.data.split(':')[2]
    pay = service.pay_config()
    if not pay.gateway_ready():
        return await callAnswer(call, '支付通道未配置完整。', True)
    try:
        q = await gateways.from_config(pay).query_order(no)
    except Exception as e:  # noqa: BLE001  异常文本已脱敏（不含密钥）
        return await callAnswer(call, f'查单失败：{type(e).__name__}', True)
    await callAnswer(call, (f"网关：{'已支付' if q.paid else '未支付'}\n金额：{q.money}\n流水：{q.trade_no or '-'}\n"
                            f"商户号：{q.raw.get('pid') or ('返回不含（已验签）' if pay.is_v2() else '-')}\n（只看不改；确认已付但系统没到账时由 owner 手动补单）"), True)


@bot.on_callback_query(filters.regex(rf'^payo:rt:{NO_RE}$') & admins_on_filter)
async def payo_retry(_, call):
    no = call.data.split(':')[2]
    reset, result = await service.retry_fulfill(no)
    text = {"not_paid": "订单不是已付款状态。", "sold_out": "库存仍不足，请先在商品管理里加库存。",
            "error": "数据库出错，请看日志。"}.get(reset)
    if text is None:
        text = {service.FULFILL_DONE: "✅ 已开通。", service.FULFILL_AWAITING_INPUT: "已提醒用户点「创建账户」开号。",
                service.FULFILL_MANUAL: "仍需人工处理（账号状态不符）。", service.FULFILL_ALREADY: "订单已完成。"}.get(
            result, "开通失败，订单保持已付款，稍后自动重试；详情看日志。")
    LOGGER.info(f"【支付订单】管理员 {call.from_user.id} 重试开通 {log_safe(no)} -> {reset}/{result}")
    await callAnswer(call, text, True)
    order = sql_pay_order.get_order(no)
    if order is not None:
        await editMessage(call, order_detail_text(order), order_detail_ikb(order, call.from_user.id in owners))


@bot.on_callback_query(filters.regex(rf'^payo:cl:{NO_RE}$') & admins_on_filter)
async def payo_close(_, call):
    no = call.data.split(':')[2]
    await callAnswer(call, '确认关单？')
    await editMessage(call, f"⚠️ 确认关闭待支付订单 `{no}`？\n会先向网关查一次：已付款就不关、直接开通。"
                            f"关单后用户再付款仍会照常开通。",
                      ikb([[('⚠️ 确认关单', f'payo:clok:{no}')], [('🔙 返回', f'payo:v:{no}')]]))


@bot.on_callback_query(filters.regex(rf'^payo:clok:{NO_RE}$') & admins_on_filter)
async def payo_close_ok(_, call):
    no = call.data.split(':')[2]
    result, order = await service.admin_close_order(no, operator_tg=call.from_user.id)
    LOGGER.info(f"【支付订单】管理员 {call.from_user.id} 手动关单 {log_safe(no)} -> {result}")
    await callAnswer(call, service.cancel_result_text(result, order).replace('`', ''), True)
    if order is not None:
        if result == service.CANCEL_OK:
            await service.send_user_message(order.tg, f"ℹ️ 你的订单已被管理员关闭，二维码已失效。\n订单号：`{no}`")
        latest = sql_pay_order.get_order(no) or order
        await editMessage(call, order_detail_text(latest), order_detail_ikb(latest, call.from_user.id in owners))


@bot.on_callback_query(filters.regex(rf'^payo:mp:{NO_RE}$') & owner_filter)
async def payo_manual_pay(_, call):
    no = call.data.split(':')[2]
    await callAnswer(call, '确认补单？')
    await editMessage(call, f"⚠️ **手动补单** `{no}`\n\n只在网关后台确认这笔已收到钱、但系统没到账时使用。"
                            f"确认后按订单金额记为已付款并开通，记录操作人。",
                      ikb([[('✅ 确认已收款，补单', f'payo:mpok:{no}')], [('🔙 返回', f'payo:v:{no}')]]))


@bot.on_callback_query(filters.regex(rf'^payo:mpok:{NO_RE}$') & owner_filter)
async def payo_manual_pay_ok(_, call):
    no = call.data.split(':')[2]
    result = await service.manual_mark_paid(no, operator_tg=call.from_user.id)
    text = {service.RESULT_PAID: "✅ 已补单并开始开通。", service.RESULT_DUPLICATE: "订单已是已付款 / 已完成，无需补单。",
            service.RESULT_NOT_FOUND: "订单不存在。"}.get(result, "补单失败，请看日志。")
    await callAnswer(call, text, True)
    order = sql_pay_order.get_order(no)
    if order is not None:
        await editMessage(call, order_detail_text(order), order_detail_ikb(order, True))


# ---------- 命令 ----------

@bot.on_message(filters.command('pay_order', prefixes) & admins_on_filter)
async def pay_order_cmd(_, msg):
    if len(msg.command) < 2:
        return await sendMessage(msg, "用法：`/pay_order 订单号`、`/pay_order DJ商品编号` 或 `/pay_order TGID`")
    order, orders = lookup(msg.command[1])
    if order is not None:
        return await sendMessage(msg, order_detail_text(order), order_detail_ikb(order, msg.from_user.id in owners))
    if orders is not None:
        text, kb = _orders_view(lookup_title(msg.command[1]), orders)
        return await sendMessage(msg, text, kb)
    await sendMessage(msg, NOT_FOUND_TEXT)


def parse_list_args(args):
    """/pay_orders [状态|all|manual] [YYYY-MM-DD] [页码] → (status, day, page)。不合法抛 ValueError。"""
    status, day, page = "all", None, 1
    for arg in args:
        if arg in ORDER_STATUSES or arg in ("all", "manual"):
            status = arg
        elif arg.isdigit():
            page = max(1, int(arg))
        else:
            day = datetime.strptime(arg, "%Y-%m-%d")
    return status, day, page


@bot.on_message(filters.command('pay_orders', prefixes) & admins_on_filter)
async def pay_orders_cmd(_, msg):
    try:
        status, day, page = parse_list_args(msg.command[1:])
    except ValueError:
        return await sendMessage(msg, "用法：`/pay_orders 状态 日期 页码`，如 `/pay_orders paid 2026-12-10`。\n"
                                      f"状态：all / manual / {' / '.join(ORDER_STATUSES)}")
    text, kb = manual_view(page) if status == "manual" else list_view(status, page, day)
    await sendMessage(msg, text, kb)



@bot.on_callback_query(filters.regex(r'^(payp|paycfg|payo:mp)') & admins_on_filter & ~owner_filter)
async def pay_owner_only(_, call):
    """普通管理员点到仅 owner 的按钮时给出提示（不执行）。"""
    await callAnswer(call, '⚠️ 仅 owner 可用。', True)
