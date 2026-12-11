"""
商品管理（仅 owner）：/config →「🛒 商品管理」。新增、编辑任一字段、上架 / 下架、删除（有订单的只能下架）、查看销量。
新增和编辑都走按钮向导（流程见 bot/payments/product_wizard.py）；老的「一次发一整段表单」保留为「📝 文本新增」。
callback_data 前缀 payp:，全部锚定。向导按钮 payp:w:<nonce>:<动作>[:<参数>]，nonce 对不上（过期 / 已提交 / 开了新草稿）一律作废。
"""
import time

from pyrogram import filters
from pyrogram.helpers import ikb

from bot import LOGGER, bot
from bot.func_helper.filters import owner_filter
from bot.func_helper.msg_utils import callAnswer, callListen, editMessage
from bot.payments import product_wizard as wz
from bot.payments.product_form import EDIT_FIELDS, FORM_HELP, FORM_TEMPLATE, parse_product_form
from bot.payments.textfit import fit, short
from bot.sql_helper import sql_pay
from bot.sql_helper.sql_pay import KIND_NAMES, KIND_WHITELIST, XS_DEFAULT_DESCRIPTION, days_text, term_text


def _product_detail(p) -> str:
    sales = sql_pay.count_product_sales(p.id)
    return fit(f"🛒 **商品 #{p.id}**（{'🟢 上架中' if p.enabled else '⚪ 已下架'}）\n\n"
               f"· 名称 | {p.name}\n"
               f"· 类型 | {KIND_NAMES.get(p.kind, p.kind)}\n"
               f"· 时长 | {term_text(p.kind, p.days)}\n"
               f"· 价格 | {p.price} 元\n"
               f"· 库存 | {'不限' if p.stock is None else p.stock}\n"
               f"· 每人限购 | {'不限' if p.per_user_limit is None else p.per_user_limit}\n"
               f"· 排序 | {p.sort}\n"
               f"· 说明 | {p.description or '无'}\n"
               f"· 体验服 | {wz.server_label(p.server_id) if p.server_id else '—（主服商品）'}\n"
               f"· 已售（已付款+已完成） | {sales}", 900)


def _detail_ikb(p):
    pid = p.id
    third = [('✏️ 排序', f'payp:e:{pid}:sort'), ('✏️ 说明', f'payp:e:{pid}:desc')]
    if p.server_id:
        third.append(('✏️ 体验服', f'payp:e:{pid}:xsid'))
    return ikb([
        [('✏️ 名称', f'payp:e:{pid}:name'), ('✏️ 类型', f'payp:e:{pid}:kind')] +
        ([] if p.kind == KIND_WHITELIST else [('✏️ 时长', f'payp:e:{pid}:days')]),
        [('✏️ 价格', f'payp:e:{pid}:price'), ('✏️ 库存', f'payp:e:{pid}:stock'), ('✏️ 限购', f'payp:e:{pid}:limit')],
        third,
        [('⬇️ 下架' if p.enabled else '⬆️ 上架', f'payp:tg:{pid}'), ('🗑️ 删除', f'payp:del:{pid}')],
        [('🔙 商品列表', 'payp:list')],
    ])


async def _show_list(call, notice: str = ""):
    products = sql_pay.list_products()
    lines = [f"{'🟢' if p.enabled else '⚪'} #{p.id} {short(p.name, 16)} | {KIND_NAMES.get(p.kind, p.kind)}"
             f"{f'[{short(wz.server_label(p.server_id), 10)}]' if p.server_id else ''} | {term_text(p.kind, p.days)}"
             f" | {p.price} 元"
             for p in products]
    text = (f"{notice}\n\n" if notice else "") + "🛒 **商品管理**\n\n" + \
        ("\n".join(lines) if lines else "还没有商品。") + \
        "\n\n🟢 上架中  ⚪ 已下架；用户只能看到上架中、类型匹配、有库存的商品。"
    rows = [[(f"#{p.id} {short(p.name, 24)}", f'payp:v:{p.id}')] for p in products]
    rows.append([('➕ 新增商品', 'payp:new'), ('📝 文本新增（高级）', 'payp:txt')])
    rows.append([('🔙 返回主控', 'back_config')])
    await editMessage(call, fit(text), ikb(rows))


async def _show_detail(call, p, notice: str = ""):
    await editMessage(call, fit((f"{notice}\n\n" if notice else "") + _product_detail(p), 1000), _detail_ikb(p))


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
    await _show_detail(call, p)


_text_form_waiting = set()  # 正在等「文本新增」表单的 owner；开向导时结束那个等待


async def _listen(call, back: str):
    from pyrogram.errors import ListenerStopped
    _text_form_waiting.add(call.from_user.id)
    try:
        txt = await callListen(call, 180, ikb([[('🔙 返回', back)]]))
    except ListenerStopped:
        return None
    finally:
        _text_form_waiting.discard(call.from_user.id)
    if txt is False:
        return None
    await txt.delete()
    if txt.text == '/cancel':
        await editMessage(call, '__已取消输入__', ikb([[('🔙 返回', back)]]))
        return None
    return txt.text


@bot.on_callback_query(filters.regex(r'^payp:txt$') & owner_filter)
async def payp_text_new(_, call):
    """高级用法：一次发一整段表单新增商品。"""
    await callAnswer(call, '📝 文本新增')
    await editMessage(call, f"📝 **文本新增商品**（高级）\n\n请按下面的格式发送（每行一项），取消点 /cancel：\n\n"
                            f"`{FORM_TEMPLATE}`\n\n{FORM_HELP}\n\n新商品默认**下架**，确认后再上架。")
    text = await _listen(call, 'payp:list')
    if text is None:
        return
    try:
        values = parse_product_form(text)
    except ValueError as e:
        return await editMessage(call, f"⚠️ {e}", ikb([[('♻️ 重新填写', 'payp:txt'), ('🔙 返回', 'payp:list')]]))
    product = sql_pay.create_product(enabled=False, **values)
    if product is None:
        return await editMessage(call, '❌ 保存失败，请查看日志。', ikb([[('🔙 返回', 'payp:list')]]))
    LOGGER.info(f"【商品管理】owner {call.from_user.id} 文本新增商品 #{product.id} {product.name}")
    await _show_detail(call, product)


# ---------- 按钮向导：渲染 ----------

def _cb(d, act: str, arg=None) -> str:
    return f"payp:w:{d.nonce}:{act}" + ("" if arg is None else f":{arg}")


def _mark(selected: bool, label: str) -> str:
    return f"✅ {label}" if selected else label


def _opt_text(value, unit: str = "") -> str:
    return "不限" if value is None else f"{value}{unit}"


def _summary_lines(d) -> list:
    lines = [f"· 类型 | {KIND_NAMES.get(d.kind, '未选') if d.kind else '未选'}"]
    if d.is_xs:
        lines.append(f"· 体验服 | {wz.server_label(d.server_id) if d.server_id else '未选'}")
    if d.is_whitelist:
        lines.append("· 时长 | 无（白名单永久有效）")
    else:
        lines.append(f"· 时长 | {days_text(d.days) if 'd' in d.done else '未选'}")
    lines.append(f"· 价格 | {f'{d.price} 元' if d.price is not None else '未选'}")
    name = wz.display_name(d) if d.kind else '—'
    lines.append(f"· 名称 | {name}{'' if d.name else '（默认名）'}")
    lines.append(f"· 库存 | {_opt_text(d.stock)}")
    lines.append(f"· 每人限购 | {_opt_text(d.per_user_limit)}")
    lines.append(f"· 排序 | {d.sort}")
    desc = d.description or (f"{XS_DEFAULT_DESCRIPTION}（默认）" if d.is_xs and d.mode == "new" else "无")
    lines.append(f"· 说明 | {short(desc, 80)}")
    return lines


def _brief(d) -> str:
    """步骤页顶部：已经选好的内容。"""
    parts = []
    if d.kind and "k" in d.done:
        parts.append(KIND_NAMES.get(d.kind, d.kind))
    if d.is_xs and d.server_id:
        parts.append(wz.server_label(d.server_id))
    if "d" in d.done:
        parts.append(term_text(d.kind, d.days))
    if d.price is not None and "p" in d.done:
        parts.append(f"{d.price} 元")
    return " · ".join(parts)


def _nav(d) -> list:
    return [('🔙 上一步', _cb(d, 'b')), ('❌ 取消', _cb(d, 'c'))]


def _rows(buttons: list, per_row: int) -> list:
    return [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]


def render(d, error: str = ""):
    """返回 (文字, 按钮行)。"""
    step = d.step
    if d.mode == "new":
        head = "➕ **新增商品**"
    else:
        head = f"✏️ **修改商品 #{d.product_id}**"
    if step != "f":
        head += f" · {wz.STEP_NAMES[step]}"
    blocks = [head]
    brief = _brief(d) if step != "f" else ""
    if brief and d.mode == "new":
        blocks.append(f"已选：{brief}")
    if d.notice:
        blocks.append(d.notice)
        d.notice = ""
    if error:
        blocks.append(f"⚠️ {error}")
    rows = []
    if step == "k":
        servers = wz.enabled_xservers()
        blocks.append("请选择商品类型：\n" + "\n".join(f"· **{KIND_NAMES[k]}**：{wz.KIND_HINTS[k]}"
                                                    for row in wz.KIND_ROWS for k in row))
        if not servers:
            blocks.append("（还没有启用的体验服，体验服类型暂时不能选）")
        rows = [[(_mark(d.kind == k and 'k' in d.done, KIND_NAMES[k]), _cb(d, 'k', wz.KIND_ORDER.index(k)))
                 for k in row] for row in wz.KIND_ROWS]
    elif step == "s":
        servers = wz.enabled_xservers()
        d.choices = [xc.id for xc in servers]
        if servers:
            blocks.append("请选择这个商品卖的是哪台体验服：")
            rows = [[(_mark(d.server_id == xc.id, f"🧪 {wz.server_label(xc.id, servers)}"), _cb(d, 's', i))]
                    for i, xc in enumerate(servers)]
        else:
            blocks.append("还没有启用的体验服。请先在 config.json 的 xservers 里配置并启用，或回上一步改成主服类型。")
    elif step == "d":
        blocks.append("请选择时长：" + ("\n（体验服商品不能设为永久）" if d.is_xs else
                                    "\n（永久 = 到期时间设为 2099 年，没有别的特殊待遇）"))
        selected = 'd' in d.done
        buttons = [(_mark(selected and d.days == n, f"{n} 天"), _cb(d, 'd', n)) for n in wz.DAYS_OPTIONS]
        if not d.is_xs:
            buttons.append((_mark(selected and d.days is None, "♾️ 永久"), _cb(d, 'd', 'p')))
        rows = _rows(buttons, 3) + [[('✏️ 自定义天数', _cb(d, 'i', 'd'))]]
    elif step == "p":
        blocks.append("请选择价格（元）：\n0.01 元用来联调测试，测完记得改价或下架。")
        buttons = [(_mark(d.price is not None and str(d.price) == f"{float(v):.2f}",
                          "0.01（测试）" if v == "0.01" else f"{v} 元"), _cb(d, 'p', i))
                   for i, v in enumerate(wz.PRICE_OPTIONS)]
        rows = _rows(buttons, 4) + [[('✏️ 自定义金额', _cb(d, 'i', 'p'))]]
    elif step == "n":
        default = wz.default_name(d.kind, d.days, d.server_id)
        blocks.append(f"商品名称：用默认名「{default}」，或者自己起一个。" +
                      (f"\n当前名称：{d.name}" if d.name else ""))
        rows = [[(f"✅ 用默认名「{short(default, 20)}」", _cb(d, 'n', 'd'))],
                [('✏️ 自己输入名称', _cb(d, 'i', 'n'))]]
    elif step == "q":
        blocks.append(f"库存：卖完自动不再显示。当前：{_opt_text(d.stock)}")
        rows = _rows([(_mark(d.stock == v, _opt_text(v)), _cb(d, 'q', i)) for i, v in enumerate(wz.STOCK_OPTIONS)], 3)
        rows.append([('✏️ 自定义库存', _cb(d, 'i', 'q'))])
    elif step == "l":
        blocks.append(f"每人限购：同一个人最多买几次。当前：{_opt_text(d.per_user_limit)}")
        rows = _rows([(_mark(d.per_user_limit == v, _opt_text(v)), _cb(d, 'l', i))
                      for i, v in enumerate(wz.LIMIT_OPTIONS)], 3)
        rows.append([('✏️ 自定义次数', _cb(d, 'i', 'l'))])
    elif step == "o":
        blocks.append(f"排序：数字越小越靠前。当前：{d.sort}")
        rows = _rows([(_mark(d.sort == v, str(v)), _cb(d, 'o', i)) for i, v in enumerate(wz.SORT_OPTIONS)], 5)
        rows.append([('✏️ 自定义排序', _cb(d, 'i', 'o'))])
    elif step == "x":
        blocks.append(f"商品说明（显示给买家看）。当前：{d.description or '无'}")
        default_label = "📄 用默认说明（到期自动删除…）" if d.is_xs else "🚫 不写说明"
        rows = [[(default_label, _cb(d, 'x', 'd'))], [('✏️ 输入说明', _cb(d, 'i', 'x'))]]
    elif step == "f":
        blocks.append("请确认商品内容：\n\n" + "\n".join(_summary_lines(d)))
        blocks.append("「创建并上架」后用户马上能买；「保存为下架」可以稍后在商品详情里上架。")
        edits = [('✏️ 类型', _cb(d, 'e', 'k'))]
        if d.is_xs:
            edits.append(('✏️ 体验服', _cb(d, 'e', 's')))
        if not d.is_whitelist:
            edits.append(('✏️ 时长', _cb(d, 'e', 'd')))
        edits += [('✏️ 价格', _cb(d, 'e', 'p')), ('✏️ 名称', _cb(d, 'e', 'n')),
                  ('✏️ 库存', _cb(d, 'e', 'q')), ('✏️ 限购', _cb(d, 'e', 'l')), ('✏️ 排序', _cb(d, 'e', 'o')),
                  ('✏️ 说明', _cb(d, 'e', 'x'))]
        rows = [[('✅ 创建并上架', _cb(d, 'ok', 1)), ('💾 保存为下架', _cb(d, 'ok', 0))]] + _rows(edits, 3)
    rows.append(_nav(d))
    return fit("\n\n".join(blocks)), rows


def render_input(d, step: str, error: str = ""):
    head = "➕ **新增商品**" if d.mode == "new" else f"✏️ **修改商品 #{d.product_id}**"
    text = f"{head} · {wz.STEP_NAMES[step]}\n\n"
    if error:
        text += f"⚠️ {error}\n\n"
    text += f"请直接发送{wz.INPUT_HINTS[step]}。\n{wz.INPUT_TIMEOUT // 60} 分钟内有效，发 /cancel 或点下面按钮返回。"
    return fit(text), [[('🔙 返回选择', _cb(d, 'v')), ('❌ 取消', _cb(d, 'c'))]]


async def _show(call, d, error: str = ""):
    text, rows = render(d, error)
    await editMessage(call, text, ikb(rows))


async def _expired(call):
    await editMessage(call, "⌛ 这个向导已经失效（30 分钟没操作、已经提交，或者开了新的向导）。",
                      ikb([[('➕ 新增商品', 'payp:new'), ('🔙 商品列表', 'payp:list')]]))


async def _stop_listen(call):
    """点了别的按钮：结束向导还在等的文字输入，免得它吞掉之后发的消息。"""
    try:
        await call.message.chat.stop_listening()
    except Exception:
        pass


async def _drop_old_draft(call):
    """开新向导前：旧向导如果正在等输入，先结束那个等待。"""
    old = wz.current(call.from_user.id)
    if old is not None and old.awaiting:
        old.awaiting = None
        await _stop_listen(call)
    elif call.from_user.id in _text_form_waiting:
        await _stop_listen(call)


async def listen_text(call, timer: int):
    """等一条文字消息。返回 Message；超时 False；被 stop_listening 打断 None。"""
    from pyrogram.errors import ListenerStopped, ListenerTimeout
    try:
        return await call.message.chat.listen(filters.text, timeout=timer)
    except ListenerTimeout:
        return False
    except ListenerStopped:
        return None


# ---------- 按钮向导：入口 ----------

@bot.on_callback_query(filters.regex(r'^payp:new$') & owner_filter)
async def payp_new(_, call):
    await _drop_old_draft(call)
    d = wz.new_draft(call.from_user.id)
    wz.goto(d, "k")
    await callAnswer(call, '➕ 新增商品')
    await _show(call, d)


@bot.on_callback_query(filters.regex(r'^payp:e:\d+:(name|kind|days|price|stock|limit|sort|desc|xsid)$') & owner_filter)
async def payp_edit(_, call):
    _, _, pid, code = call.data.split(':')
    p = sql_pay.get_product(int(pid))
    if p is None:
        return await callAnswer(call, '商品不存在', True)
    step = wz.EDIT_CODE_TO_STEP[code]
    if step == "d" and p.kind == KIND_WHITELIST:
        return await callAnswer(call, '白名单商品没有时长。', True)
    if step == "s" and p.kind not in sql_pay.XS_KINDS:
        return await callAnswer(call, '主服商品不用选体验服；要改成体验服商品请点「✏️ 类型」。', True)
    await _drop_old_draft(call)
    d = wz.edit_draft(call.from_user.id, p)
    wz.goto(d, step)
    await callAnswer(call, f'✏️ {EDIT_FIELDS[code][1]}')
    await _show(call, d)


# ---------- 按钮向导：每一步 ----------

_ACT_STEP = {"k": "k", "s": "s", "d": "d", "p": "p", "n": "n", "q": "q", "l": "l", "o": "o", "x": "x",
             "e": "f", "ok": "f"}


async def _after_set(call, d):
    nxt = wz.advance(d, wz.enabled_xservers())
    if nxt == "save":
        return await _save_edit(call, d)
    await _show(call, d)


async def _leave(call, d, notice: str = ""):
    """离开向导：新建回商品列表，编辑回商品详情。"""
    wz.drop_draft(d)
    p = sql_pay.get_product(d.product_id) if d.mode == "edit" else None
    if p is not None:
        return await _show_detail(call, p, notice)
    await _show_list(call, notice)


async def _save_edit(call, d):
    if not wz.take_draft(d):
        return await _expired(call)
    try:
        values = wz.changes(d)
    except ValueError as e:
        wz.restore_draft(d)
        return await _show(call, d, str(e))
    if not values:
        return await _leave(call, d, "ℹ️ 没有改动。")
    if not sql_pay.update_product(d.product_id, **values):
        wz.restore_draft(d)
        return await _show(call, d, "保存失败，请查看日志。")
    LOGGER.info(f"【商品管理】owner {call.from_user.id} 修改商品 #{d.product_id} {sorted(values)}")
    await _leave(call, d, "✅ 已保存（已下的订单不受影响）" + (f"\n{d.notice}" if d.notice else ""))


async def _create(call, d, enabled: bool):
    if not wz.take_draft(d):  # 同步拿走草稿，连点第二次拿不到
        return await callAnswer(call, '正在处理，请勿重复点击', True)
    try:
        values = wz.final_check(d)
    except ValueError as e:
        wz.restore_draft(d)
        await callAnswer(call, '还不能创建', True)
        return await _show(call, d, str(e))
    product = sql_pay.create_product(enabled=enabled, **values)
    if product is None:
        wz.restore_draft(d)
        await callAnswer(call, '保存失败', True)
        return await _show(call, d, "保存失败，请查看日志。")
    LOGGER.info(f"【商品管理】owner {call.from_user.id} 新增商品 #{product.id} {product.name}"
                f"{'（已上架）' if enabled else '（下架）'}")
    await callAnswer(call, '已创建并上架' if enabled else '已保存为下架')
    await _show_detail(call, product, "✅ 已创建并上架，用户现在就能买到。" if enabled else
                       "✅ 已保存（下架中），确认无误后点「⬆️ 上架」。")


async def _ask_input(call, d, step: str):
    d.awaiting = step
    d.await_seq += 1
    seq = d.await_seq
    await callAnswer(call, f'请发送{wz.STEP_NAMES[step]}')
    text, rows = render_input(d, step)
    await editMessage(call, text, ikb(rows))
    while True:
        msg = await listen_text(call, wz.INPUT_TIMEOUT)
        live = wz.is_current(d) and d.awaiting == step and d.await_seq == seq
        if msg is None:
            return
        if not live:
            return
        if msg is False:
            d.awaiting = None
            d.notice = "⌛ 太久没收到输入，已回到这一步。"
            return await _show(call, d)
        try:
            await msg.delete()
        except Exception:
            pass
        raw = (msg.text or "").strip()
        if raw == "/cancel":
            d.awaiting = None
            return await _show(call, d)
        try:
            wz.set_value(d, step, wz.parse_input(step, raw))
        except ValueError as e:
            text, rows = render_input(d, step, str(e))
            await editMessage(call, text, ikb(rows))
            continue
        d.awaiting = None
        d.touched = time.monotonic()
        return await _after_set(call, d)


@bot.on_callback_query(filters.regex(r'^payp:w:[0-9a-f]{6}:(k|s|d|p|n|q|l|o|x|i|e|b|c|v|ok)(:[0-9a-z]{1,5})?$')
                       & owner_filter)
async def payp_wizard(_, call):
    parts = call.data.split(':')
    nonce, act = parts[2], parts[3]
    arg = parts[4] if len(parts) > 4 else None
    d = wz.get_draft(call.from_user.id, nonce)
    if d is None:
        await callAnswer(call, '向导已失效', True)
        return await _expired(call)
    if d.awaiting:
        d.awaiting = None
        await _stop_listen(call)
    if act == "c":
        await callAnswer(call, '已取消')
        return await _leave(call, d, "❌ 已取消，没有保存。" if d.mode == "new" else "❌ 已取消修改。")
    if act == "b":
        if wz.back(d) is None:
            await callAnswer(call, '🔙 返回')
            return await _leave(call, d)
        await callAnswer(call, '🔙 上一步')
        return await _show(call, d)
    if act == "v":
        await callAnswer(call, '🔙 返回')
        return await _show(call, d)
    expected = arg if act == "i" else _ACT_STEP[act]
    if d.step != expected:  # 连点 / 旧页面上的按钮
        await callAnswer(call, '这一步已经处理过了')
        return await _show(call, d)
    try:
        if act == "i":
            if arg not in wz.INPUT_STEPS:
                raise ValueError("这一项不能自定义")
            return await _ask_input(call, d, arg)
        if act == "e":
            if arg not in wz.STEP_NAMES or arg == "f" or (arg == "s" and not d.is_xs) or \
                    (arg == "d" and d.is_whitelist):
                raise ValueError("不能修改这一项")
            wz.goto(d, arg)
            await callAnswer(call, f'✏️ {wz.STEP_NAMES[arg]}')
            return await _show(call, d)
        if act == "ok":
            return await _create(call, d, arg == "1")
        if act == "k":
            servers = wz.enabled_xservers()
            wz.set_kind(d, wz.KIND_ORDER[int(arg)], servers)
        elif act == "s":
            index = int(arg)
            if index >= len(d.choices):
                raise ValueError("体验服列表变了，请重新选择")
            wz.set_server(d, d.choices[index])
        elif act == "d":
            wz.set_value(d, "d", None if arg == "p" else int(arg))
        elif act == "p":
            wz.set_value(d, "p", wz.PRICE_OPTIONS[int(arg)])
        elif act == "n":
            wz.set_value(d, "n", None)
        elif act == "q":
            wz.set_value(d, "q", wz.STOCK_OPTIONS[int(arg)])
        elif act == "l":
            wz.set_value(d, "l", wz.LIMIT_OPTIONS[int(arg)])
        elif act == "o":
            wz.set_value(d, "o", wz.SORT_OPTIONS[int(arg)])
        elif act == "x":
            wz.set_value(d, "x", None)
    except (ValueError, IndexError, TypeError) as e:
        msg = str(e) if isinstance(e, ValueError) else "按钮已失效，请重新选择"
        await callAnswer(call, msg, True)
        return await _show(call, d, msg)
    await callAnswer(call, '✅')
    await _after_set(call, d)


# ---------- 上下架 / 删除 ----------

@bot.on_callback_query(filters.regex(r'^payp:tg:\d+$') & owner_filter)
async def payp_toggle(_, call):
    p = sql_pay.get_product(int(call.data.split(':')[2]))
    if p is None:
        return await callAnswer(call, '商品不存在', True)
    sql_pay.update_product(p.id, enabled=0 if p.enabled else 1)
    p = sql_pay.get_product(p.id)
    LOGGER.info(f"【商品管理】owner {call.from_user.id} {'上架' if p.enabled else '下架'}商品 #{p.id}")
    await callAnswer(call, '已上架' if p.enabled else '已下架')
    await _show_detail(call, p)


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
