"""
商品管理（仅 owner）：/config →「🛒 商品管理」。新增、编辑任一字段、上架 / 下架、删除（有订单的只能下架）、查看销量。
新建的商品默认下架，确认无误后再上架。callback_data 前缀 payp:，全部锚定。
"""
from pyrogram import filters
from pyrogram.helpers import ikb

from bot import LOGGER, bot
from bot.func_helper.filters import owner_filter
from bot.func_helper.msg_utils import callAnswer, callListen, editMessage
from bot.payments.product_form import EDIT_FIELDS, FORM_HELP, FORM_TEMPLATE, parse_field, parse_product_form
from bot.payments.textfit import fit, short
from bot.sql_helper import sql_pay
from bot.sql_helper.sql_pay import KIND_NAMES, days_text


def _product_detail(p) -> str:
    sales = sql_pay.count_product_sales(p.id)
    return fit(f"🛒 **商品 #{p.id}**（{'🟢 上架中' if p.enabled else '⚪ 已下架'}）\n\n"
            f"· 名称 | {p.name}\n"
            f"· 类型 | {KIND_NAMES.get(p.kind, p.kind)}\n"
            f"· 时长 | {days_text(p.days)}\n"
            f"· 价格 | {p.price} 元\n"
            f"· 库存 | {'不限' if p.stock is None else p.stock}\n"
            f"· 每人限购 | {'不限' if p.per_user_limit is None else p.per_user_limit}\n"
            f"· 排序 | {p.sort}\n"
            f"· 说明 | {p.description or '无'}\n"
            f"· 体验服 | {p.server_id or '—（主服商品）'}\n"
            f"· 已售（已付款+已完成） | {sales}", 900)


def _detail_ikb(p):
    pid = p.id
    return ikb([
        [('✏️ 名称', f'payp:e:{pid}:name'), ('✏️ 类型', f'payp:e:{pid}:kind'), ('✏️ 时长', f'payp:e:{pid}:days')],
        [('✏️ 价格', f'payp:e:{pid}:price'), ('✏️ 库存', f'payp:e:{pid}:stock'), ('✏️ 限购', f'payp:e:{pid}:limit')],
        [('✏️ 排序', f'payp:e:{pid}:sort'), ('✏️ 说明', f'payp:e:{pid}:desc'), ('✏️ 体验服', f'payp:e:{pid}:xsid')],
        [('⬇️ 下架' if p.enabled else '⬆️ 上架', f'payp:tg:{pid}'), ('🗑️ 删除', f'payp:del:{pid}')],
        [('🔙 商品列表', 'payp:list')],
    ])


async def _show_list(call):
    products = sql_pay.list_products()
    lines = [f"{'🟢' if p.enabled else '⚪'} #{p.id} {short(p.name, 16)} | {KIND_NAMES.get(p.kind, p.kind)}"
             f"{f'[{short(p.server_id, 10)}]' if p.server_id else ''} | {days_text(p.days)} | {p.price} 元"
             for p in products]
    text = "🛒 **商品管理**\n\n" + ("\n".join(lines) if lines else "还没有商品。") + \
           "\n\n🟢 上架中  ⚪ 已下架；用户只能看到上架中、类型匹配、有库存的商品。"
    rows = [[(f"#{p.id} {short(p.name, 24)}", f'payp:v:{p.id}')] for p in products]
    rows.append([('➕ 新增商品', 'payp:new')])
    rows.append([('🔙 返回主控', 'back_config')])
    await editMessage(call, fit(text), ikb(rows))


@bot.on_callback_query(filters.regex(r'^payp:list$') & owner_filter)
async def payp_list(_, call):
    await callAnswer(call, '🛒 商品管理')
    await _show_list(call)


@bot.on_callback_query(filters.regex(r'^payp:v:\d+$') & owner_filter)
async def payp_view(_, call):
    p = sql_pay.get_product(int(call.data.split(':')[2]))
    if p is None:
        return await callAnswer(call, '商品不存在', True)
    await callAnswer(call, p.name)
    await editMessage(call, _product_detail(p), _detail_ikb(p))


async def _listen(call, back: str):
    txt = await callListen(call, 180, ikb([[('🔙 返回', back)]]))
    if txt is False:
        return None
    await txt.delete()
    if txt.text == '/cancel':
        await editMessage(call, '__已取消输入__', ikb([[('🔙 返回', back)]]))
        return None
    return txt.text


@bot.on_callback_query(filters.regex(r'^payp:new$') & owner_filter)
async def payp_new(_, call):
    await callAnswer(call, '➕ 新增商品')
    await editMessage(call, f"➕ **新增商品**\n\n请按下面的格式发送（每行一项），取消点 /cancel：\n\n"
                            f"`{FORM_TEMPLATE}`\n\n{FORM_HELP}\n\n新商品默认**下架**，确认后再上架。")
    text = await _listen(call, 'payp:list')
    if text is None:
        return
    try:
        values = parse_product_form(text)
    except ValueError as e:
        return await editMessage(call, f"⚠️ {e}", ikb([[('♻️ 重新填写', 'payp:new'), ('🔙 返回', 'payp:list')]]))
    product = sql_pay.create_product(enabled=False, **values)
    if product is None:
        return await editMessage(call, '❌ 保存失败，请查看日志。', ikb([[('🔙 返回', 'payp:list')]]))
    LOGGER.info(f"【商品管理】owner {call.from_user.id} 新增商品 #{product.id} {product.name}")
    await editMessage(call, _product_detail(product), _detail_ikb(product))


@bot.on_callback_query(filters.regex(r'^payp:e:\d+:(name|kind|days|price|stock|limit|sort|desc|xsid)$') & owner_filter)
async def payp_edit(_, call):
    _, _, pid, code = call.data.split(':')
    p = sql_pay.get_product(int(pid))
    if p is None:
        return await callAnswer(call, '商品不存在', True)
    field, label = EDIT_FIELDS[code]
    await callAnswer(call, f'✏️ {label}')
    await editMessage(call, f"✏️ 修改 **{p.name}** 的{label}\n\n请发送新的值，取消点 /cancel。\n\n{FORM_HELP}")
    text = await _listen(call, f'payp:v:{p.id}')
    if text is None:
        return
    try:
        value = parse_field(field, text)
        # 按改后的类型、时长、体验服整体校验（体验服商品不能永久、必须绑定已启用的体验服）
        sql_pay.validate_product_change(p, **{field: value})
        if field == "server_id" and value:
            from bot.payments.xserver_goods import xs_config
            if xs_config(value) is None:
                raise ValueError(f"体验服「{value}」不存在或未启用")
    except ValueError as e:
        return await editMessage(call, f"⚠️ {e}", ikb([[('🔙 返回', f'payp:v:{p.id}')]]))
    if not sql_pay.update_product(p.id, **{field: value}):
        return await editMessage(call, '❌ 保存失败，请查看日志。', ikb([[('🔙 返回', f'payp:v:{p.id}')]]))
    LOGGER.info(f"【商品管理】owner {call.from_user.id} 修改商品 #{p.id} {field}")
    p = sql_pay.get_product(p.id)
    await editMessage(call, "✅ 已保存（已下的订单不受影响）\n\n" + _product_detail(p), _detail_ikb(p))


@bot.on_callback_query(filters.regex(r'^payp:tg:\d+$') & owner_filter)
async def payp_toggle(_, call):
    p = sql_pay.get_product(int(call.data.split(':')[2]))
    if p is None:
        return await callAnswer(call, '商品不存在', True)
    sql_pay.update_product(p.id, enabled=0 if p.enabled else 1)
    p = sql_pay.get_product(p.id)
    LOGGER.info(f"【商品管理】owner {call.from_user.id} {'上架' if p.enabled else '下架'}商品 #{p.id}")
    await callAnswer(call, '已上架' if p.enabled else '已下架')
    await editMessage(call, _product_detail(p), _detail_ikb(p))


@bot.on_callback_query(filters.regex(r'^payp:del:\d+$') & owner_filter)
async def payp_delete(_, call):
    p = sql_pay.get_product(int(call.data.split(':')[2]))
    if p is None:
        return await callAnswer(call, '商品不存在', True)
    if sql_pay.count_product_orders(p.id):
        return await callAnswer(call, '这个商品已有订单，不能删除，只能下架。', True)
    await callAnswer(call, '确认删除？')
    await editMessage(call, f"⚠️ 确认删除商品 **{p.name}**？此操作不可恢复。",
                      ikb([[('⚠️ 确认删除', f'payp:delok:{p.id}')], [('🔙 取消', f'payp:v:{p.id}')]]))


@bot.on_callback_query(filters.regex(r'^payp:delok:\d+$') & owner_filter)
async def payp_delete_ok(_, call):
    pid = int(call.data.split(':')[2])
    result = sql_pay.delete_product(pid)
    if result == "has_orders":
        return await callAnswer(call, '这个商品已有订单，不能删除，只能下架。', True)
    if result != "ok":
        return await callAnswer(call, '删除失败（商品不存在或数据库出错）。', True)
    LOGGER.info(f"【商品管理】owner {call.from_user.id} 删除商品 #{pid}")
    await callAnswer(call, '已删除')
    await _show_list(call)
