"""
体验服管理加强（管理员）：开号记录列表、查人 / 查单、用户档案、标记退款 / 拒付、购买黑名单。

入口：
- 管理面板（/start →「👮🏻‍♂️ admin」）→「🔍 查人/查单」或「🧪 体验服管理」；
- 体验服管理主页（/xspanel）→「🗂 开号记录」「🔍 查人/查单」「🚫 拉黑名单」；
- 支付订单菜单 →「🔍 查人」，订单详情 →「🗂 用户档案」「💸 标记退款/拒付」；
- 命令 `/xsfind 任意内容`（TG ID、@用户名、Emby 用户名、订单号、平台单号、平台商品编号 DJ…、群提示码、时间点）。

查找逻辑和文字在 bot/func_helper/xs_lookup.py。照片面板（/start、/config）的说明最多 1024 字，这里的长内容一律发成
文字消息（档案页单独一条，方便截图、转发）。

回调前缀 xsq:，全部锚定；不含任何未锚定旧 handler 的关键词。
"""
from datetime import datetime

from pyrogram import filters
from pyrogram.enums import ChatType
from pyrogram.helpers import ikb
from pyrogram.types import InlineKeyboardButton

from bot import LOGGER, bot, config, prefixes
from bot.func_helper import xs_lookup
from bot.func_helper.filters import admins_on_filter
from bot.func_helper.msg_utils import callAnswer, callListen, deleteMessage, editMessage, sendMessage
from bot.payments.textfit import TEXT_LIMIT, fit
from bot.sql_helper import sql_pay, sql_pay_order
from bot.sql_helper.sql_pay import (REFUNDABLE_STATUSES, REFUND_STATUSES, STATUS_CHARGEBACK, STATUS_NAMES,
                                    STATUS_REFUNDED)
from bot.sql_helper.sql_tg_profile import get_profiles

LIST_PER_PAGE = 8
BL_PER_PAGE = 8
NO_RE = r"[0-9a-f]{30}"
PROMPT = ("🔍 **查人 / 查单**\n\n发送下面任意一种（自动识别）：\n"
          "· TG ID 或 @用户名\n· Emby 用户名（体验服 / 主服）或昵称\n"
          "· 订单号（30 位，或列表里的末 8 位）、支付平台单号、USDT 交易哈希\n"
          "· 平台商品编号（`DJ` 开头，支付平台通知里的商品名称）\n"
          "· 群提示里的码（前缀即可，如 `XREG_zkS`）\n"
          "· 时间点（如 `12-13 01:38`，列出前后 10 分钟）\n\n取消 /cancel")


async def _is_private(_, __, call) -> bool:
    msg = getattr(call, "message", None)
    chat = getattr(msg, "chat", None)
    return chat is None or chat.type == ChatType.PRIVATE


# 档案、订单号只在私聊里显示：在群里点到（比如 /xsin 回复里的按钮）只弹提示，见文件末尾的 xsq_group_refuse
_private = filters.create(_is_private)


def _enc(sid: str) -> str:
    return sid.encode("utf-8").hex()


def _dec(hexed: str) -> str:
    return bytes.fromhex(hexed).decode("utf-8")


def _servers():
    return list(config.xservers or [])


async def _show(call, text: str, kb=None):
    """照片面板的说明只能 1024 字：在照片消息上点的，另发一条文字消息；文字消息直接编辑。"""
    text = fit(text, TEXT_LIMIT)
    msg = call.message
    if getattr(msg, "photo", None) is not None or getattr(msg, "caption", None):
        await bot.send_message(msg.chat.id, text, reply_markup=kb, disable_web_page_preview=True)
        return
    await editMessage(call, text, kb)


def home_kb():
    rows = [[('🔍 查人/查单', 'xsq:f')],
            [('🗂 开号记录', 'xsq:ls'), ('🚫 拉黑名单', 'xsq:bl:1')]]
    if _servers():
        rows.append([('🧪 体验服管理', 'xsa:m')])
    return ikb(rows)


HOME_TEXT = ("🗂 **体验服 · 查人 / 查单**\n\n"
             "· 🔍 查人/查单：输入 TG ID、@用户名、Emby 用户名、订单号、平台单号、平台商品编号（DJ…）、群提示码或时间点\n"
             "· 🗂 开号记录：选体验服，按开号时间倒序列出所有人（含已删除）\n"
             "· 🚫 拉黑名单：退款 / 拒付被拉黑的人，可解除")


@bot.on_callback_query(filters.regex(r'^xsq:h$') & admins_on_filter & _private)
async def xsq_home(_, call):
    await callAnswer(call, '🗂 查人 / 查单')
    await _show(call, HOME_TEXT, home_kb())


# ---------- 查找 ----------

def _result_kb(res: xs_lookup.SearchResult):
    rows = []
    if res.window:
        stamp = res.at.strftime('%Y%m%d%H%M')
        rows.append([(f"{'✅ ' if res.minutes == m else ''}±{m if m < 60 else m // 60}{'分' if m < 60 else '小时'}",
                      f'xsq:t:{stamp}:{m}') for m in xs_lookup.WINDOW_CHOICES])
    for tg in list(res.hits)[:12]:
        rows.append([(f'🗂 {tg} 档案', f'xsq:u:{tg}')])
    rows.append([('🔍 再查一个', 'xsq:f'), ('🔙 返回', 'xsq:h')])
    return ikb(rows)


async def _render_search(res: xs_lookup.SearchResult):
    tgs = list(res.hits) + [e.tg for e in res.events]
    await xs_lookup.backfill_profiles(tgs, max_count=8)
    return xs_lookup.search_text(res, get_profiles(tgs)), _result_kb(res)


async def run_search(text: str):
    """返回 (要直接打开的 tg 或 None, 结果文字, 按钮)。唯一命中（非时间点）直接打开档案。"""
    res = await xs_lookup.search(text)
    if not res.window and len(res.hits) == 1:
        return next(iter(res.hits)), None, None
    body, kb = await _render_search(res)
    return None, body, kb


@bot.on_callback_query(filters.regex(r'^xsq:f$') & admins_on_filter & _private)
async def xsq_find(_, call):
    await callAnswer(call, '🔍 查人 / 查单')
    await editMessage(call, PROMPT, ikb([[('🔙 返回', 'xsq:h')]]))
    txt = await callListen(call, 120, ikb([[('🔙 返回', 'xsq:h')]]))
    if txt is False:
        return
    await deleteMessage(txt)
    query = (txt.text or '').strip()
    if query == '/cancel':
        return await _show(call, HOME_TEXT, home_kb())
    LOGGER.info(f"【体验服查人】管理员 {call.from_user.id} 查找 {query[:60]!r}")
    tg, body, kb = await run_search(query)
    if tg is not None:
        text, kb = await _detail_view(tg)
        return await _show(call, text, kb)
    await _show(call, body, kb)


@bot.on_callback_query(filters.regex(r'^xsq:t:\d{12}:(10|30|120)$') & admins_on_filter & _private)
async def xsq_time(_, call):
    _, _, stamp, minutes = call.data.split(':')
    at = datetime.strptime(stamp, '%Y%m%d%H%M')
    res = xs_lookup.search_window(at, int(minutes))
    body, kb = await _render_search(res)
    await callAnswer(call, f'🕒 ±{minutes} 分钟')
    await _show(call, body, kb)


@bot.on_message(filters.command('xsfind', prefixes) & admins_on_filter & filters.private)
async def xsq_find_cmd(_, msg):
    query = ' '.join(msg.command[1:]).strip()
    if not query:
        return await sendMessage(msg, PROMPT.replace('\n\n取消 /cancel', '') + '\n\n用法：`/xsfind 内容`',
                                 buttons=home_kb())
    tg, body, kb = await run_search(query)
    if tg is not None:
        body, kb = await _detail_view(tg)
    await bot.send_message(msg.chat.id, fit(body, TEXT_LIMIT), reply_markup=kb, disable_web_page_preview=True)


# ---------- 用户档案 ----------

def _detail_kb(rec: xs_lookup.UserRecord):
    rows = []
    for o in rec.orders[:4]:
        row = [(f'📋 复制 …{o.out_trade_no[-8:]}', o.out_trade_no, 'copy_text')]
        if o.status in REFUNDABLE_STATUSES:
            row.append(('💸 退款/拒付', f'xsq:rf:{o.out_trade_no}'))
        rows.append(row)
    for r in rec.xs:
        if r.exists:
            rows.append([(f'⚙️ 管理 {xs_lookup.clean(r.name or r.server_id, 16)}', f'xsa:u:{_enc(r.server_id)}:{rec.tg}')])
    ban = ('✅ 解除拉黑', f'xsq:ub:{rec.tg}') if rec.blacklist is not None else ('🚫 拉黑', f'xsq:ban:{rec.tg}')
    rows.append([('🔄 刷新TG资料', f'xsq:pf:{rec.tg}'), ban])
    rows.append([('🔍 再查一个', 'xsq:f'), ('🔙 返回', 'xsq:h')])
    return ikb(rows)


async def _detail_view(tg: int, refresh: bool = False):
    from bot.sql_helper.sql_tg_profile import get_profile
    if refresh or get_profile(tg) is None:
        await xs_lookup.fetch_profile(tg)
    rec = xs_lookup.user_record(tg)
    return xs_lookup.detail_text(rec), _detail_kb(rec)


@bot.on_callback_query(filters.regex(r'^xsq:(u|pf):-?\d{1,20}$') & admins_on_filter & _private)
async def xsq_user(_, call):
    _, act, tg = call.data.split(':')
    text, kb = await _detail_view(int(tg), refresh=act == 'pf')
    await callAnswer(call, '🔄 已刷新' if act == 'pf' else '🗂 用户档案')
    await _show(call, text, kb)


# ---------- 开号记录列表 ----------

@bot.on_callback_query(filters.regex(r'^xsq:ls$') & admins_on_filter & _private)
async def xsq_pick_server(_, call):
    servers = _servers()
    if not servers:
        return await callAnswer(call, '⚠️ 尚未配置体验服', True)
    if len(servers) == 1:
        return await _list_view(call, servers[0].id, 0)
    await callAnswer(call, '🗂 选择体验服')
    rows = [[(f"{'🧪' if xc.enable else '🔴'} {xc.name}", f'xsq:l:{_enc(xc.id)}:0')] for xc in servers]
    rows.append([('🔙 返回', 'xsq:h')])
    await _show(call, '🗂 **开号记录 · 选择体验服**（🔴=已禁用）', ikb(rows))


async def _list_view(call, sid: str, page: int):
    rows = xs_lookup.server_rows(sid)
    per = LIST_PER_PAGE
    page = min(max(page, 0), max(0, (len(rows) - 1) // per))
    chunk_tgs = [r.tg for r in rows[page * per:(page + 1) * per]]
    await xs_lookup.backfill_profiles(chunk_tgs, max_count=per)
    text, chunk, page = xs_lookup.list_text(sid, rows, get_profiles(chunk_tgs), page, per)
    pages = max(1, -(-len(rows) // per))
    eh = _enc(sid)
    kb = [[(f'🗂 {i}. {xs_lookup.clean(r.name or str(r.tg), 14)}', f'xsq:u:{r.tg}')]
          for i, r in enumerate(chunk, page * per + 1)]
    nav = []
    if page > 0:
        nav.append(('⬅️', f'xsq:l:{eh}:{page - 1}'))
    if page < pages - 1:
        nav.append(('➡️', f'xsq:l:{eh}:{page + 1}'))
    if nav:
        kb.append(nav)
    kb.append([('🔍 查人/查单', 'xsq:f'), ('🔙 体验服主页', f'xsa:h:{eh}')])
    await callAnswer(call, f'🗂 第 {page + 1}/{pages} 页')
    await _show(call, text, ikb(kb))


@bot.on_callback_query(filters.regex(r'^xsq:l:[0-9a-f]{2,80}:\d{1,5}$') & admins_on_filter & _private)
async def xsq_list(_, call):
    _, _, eh, page = call.data.split(':')
    try:
        sid = _dec(eh)
    except ValueError:
        return await callAnswer(call, '⚠️ 参数无效', True)
    await _list_view(call, sid, int(page))


# ---------- 标记退款 / 拒付 ----------

def _server_name(sid):
    for xc in _servers():
        if xc.id == sid:
            return xc.name
    return sid


@bot.on_callback_query(filters.regex(rf'^xsq:rf:{NO_RE}$') & admins_on_filter & _private)
async def xsq_refund_ask(_, call):
    no = call.data.split(':')[2]
    o = sql_pay_order.get_order(no)
    if o is None:
        return await callAnswer(call, '订单不存在', True)
    if o.status not in REFUNDABLE_STATUSES:
        return await callAnswer(call, f'订单是「{STATUS_NAMES.get(o.status, o.status)}」，只有已付款 / 已完成的订单能标记。', True)
    lines = [f"💸 **标记退款 / 拒付**\n", xs_lookup.order_block(o), "", "**确认后会：**"]
    if o.server_id:
        from bot.sql_helper.sql_xserver import xacc_get
        a = xacc_get(o.server_id, o.tg)
        if a is None:
            lines.append(f"1. {_server_name(o.server_id)}：账号已不存在（到期 / 注销 / 已删除），跳过删号")
        elif a.embyid:
            lines.append(f"1. 删除 {_server_name(o.server_id)} 账号 `{a.name}`（Emby 用户 + 记录，名额退回），"
                         f"和管理员删号一样会发群通知、私聊用户")
        else:
            lines.append(f"1. 清掉 {_server_name(o.server_id)} 的待开号资格（{int(a.us or 0)} 天）")
        lines.append(f"2. 订单记为「已退款」或「已拒付」，记操作人、时间、备注")
        lines.append(f"3. 拉黑 TG `{o.tg}`：以后不能再买体验服商品（可在拉黑名单里解除）")
    else:
        lines.append("1. 订单记为「已退款」或「已拒付」，记操作人、时间、备注")
        lines.append("（主服订单只做标记，不删主服账号、不拉黑；需要可在档案页手动拉黑）")
    lines += ["", "点下面按钮即执行（之后可以再给这单加备注）。"]
    kb = ikb([[('💸 确认：已退款', f'xsq:rk:{no}:r'), ('⚠️ 确认：拒付', f'xsq:rk:{no}:c')],
              [('🔙 取消', f'xsq:u:{o.tg}')]])
    await callAnswer(call, '请确认')
    await _show(call, "\n".join(lines), kb)


async def do_refund(no: str, to_status: str, operator: int, note: str = None):
    """执行退款标记：删号（走管理员删号同一段代码）→ 标记订单 → 拉黑。返回 (成功, 结果文字)。"""
    from bot.modules.panel.xserver_admin import remove_xs_account
    from bot.sql_helper.sql_xserver import xacc_get
    o = sql_pay_order.get_order(no)
    if o is None:
        return False, '订单不存在'
    if o.status not in REFUNDABLE_STATUSES:
        return False, f'订单已是「{STATUS_NAMES.get(o.status, o.status)}」，没有重复处理。'
    done = []
    if o.server_id:
        a = xacc_get(o.server_id, o.tg)
        if a is None:
            done.append(f'· {_server_name(o.server_id)}：账号已不存在，跳过删号')
        else:
            ok, msg = await remove_xs_account(o.server_id, a, operator)
            if not ok:
                LOGGER.warning(f"【退款标记】{operator} 标记 {no} 时删号失败，已中止：{msg}")
                return False, f'{msg}\n\n删号没成功，订单未标记、未拉黑。'
            done.append(f'· {msg}')
    status_name = STATUS_NAMES[to_status]
    if sql_pay_order.mark_refunded(no, to_status, operator, note):
        done.append(f'· 订单已记为「{status_name}」')
    else:
        done.append('· ⚠️ 订单状态刚刚变了，没有标记（请刷新档案查看）')
    if o.server_id:
        reason = status_name + (f'：{note}' if note else '')
        if sql_pay.blacklist_add(o.tg, reason=reason, out_trade_no=no, operator_tg=operator):
            done.append(f'· 已拉黑 TG `{o.tg}`，不能再买体验服商品')
        else:
            done.append('· ⚠️ 拉黑写入失败，请在档案页重试「🚫 拉黑」')
    LOGGER.info(f"【退款标记】管理员 {operator} 把订单 {no} 记为 {to_status} tg={o.tg} server={o.server_id} "
                f"note={(note or '')[:60]!r}")
    return True, "\n".join(done)


@bot.on_callback_query(filters.regex(rf'^xsq:rk:{NO_RE}:(r|c)$') & admins_on_filter & _private)
async def xsq_refund_do(_, call):
    """确认页上的按钮就是确认：点了直接执行（不等文字输入，免得取消后残留的输入框把下一句话当备注误触发）。"""
    _, _, no, kind = call.data.split(':')
    to_status = STATUS_REFUNDED if kind == 'r' else STATUS_CHARGEBACK
    o = sql_pay_order.get_order(no)
    if o is None or o.status not in REFUNDABLE_STATUSES:
        return await callAnswer(call, '订单不存在或已处理', True)
    await callAnswer(call, '⏳ 处理中…')
    ok, result = await do_refund(no, to_status, call.from_user.id, None)
    rec = xs_lookup.user_record(o.tg)
    head = '✅ **处理完成**' if ok else '❌ **未完成**'
    kb = _detail_kb(rec)
    if ok:
        kb.inline_keyboard.insert(0, [InlineKeyboardButton('✍️ 给这单加备注', callback_data=f'xsq:rn:{no}')])
    await _show(call, f"{head}\n{result}\n\n" + xs_lookup.detail_text(rec), kb)


@bot.on_callback_query(filters.regex(rf'^xsq:rn:{NO_RE}$') & admins_on_filter & _private)
async def xsq_refund_note(_, call):
    """已退款 / 已拒付的订单补一句备注（只改备注，不动别的）。"""
    no = call.data.split(':')[2]
    o = sql_pay_order.get_order(no)
    if o is None or o.status not in REFUND_STATUSES:
        return await callAnswer(call, '只有已退款 / 已拒付的订单能加备注', True)
    back = ikb([[('🔙 返回档案', f'xsq:u:{o.tg}')]])
    await callAnswer(call, '✍️ 备注')
    await editMessage(call, f"✍️ 发送订单 `{no}` 的备注（如：服务商已退款 / 用户申诉拒付），取消 /cancel", back)
    txt = await callListen(call, 120, back)
    if txt is False:
        return
    await deleteMessage(txt)
    note = (txt.text or '').strip()
    if note and note != '/cancel':
        sql_pay_order.set_refund_note(no, note[:200])
        LOGGER.info(f"【退款标记】管理员 {call.from_user.id} 给 {no} 加备注 {note[:60]!r}")
    text, kb = await _detail_view(o.tg)
    await _show(call, text, kb)


# ---------- 购买黑名单 ----------

@bot.on_callback_query(filters.regex(r'^xsq:bl:\d{1,5}$') & admins_on_filter & _private)
async def xsq_blacklist(_, call):
    page = max(1, int(call.data.split(':')[2]))
    rows, total = sql_pay.blacklist_list(page, BL_PER_PAGE)
    pages = max(1, -(-total // BL_PER_PAGE))
    if page > pages:
        page = pages
        rows, total = sql_pay.blacklist_list(page, BL_PER_PAGE)
    tgs = [b.tg for b in rows]
    await xs_lookup.backfill_profiles(tgs, max_count=BL_PER_PAGE)
    text = xs_lookup.blacklist_text(rows, total, page, pages, get_profiles(tgs))
    kb = [[(f'🗂 {b.tg}', f'xsq:u:{b.tg}'), ('✅ 解除', f'xsq:ub:{b.tg}')] for b in rows]
    nav = []
    if page > 1:
        nav.append(('⬅️', f'xsq:bl:{page - 1}'))
    if page < pages:
        nav.append(('➡️', f'xsq:bl:{page + 1}'))
    if nav:
        kb.append(nav)
    kb.append([('🔙 返回', 'xsq:h')])
    await callAnswer(call, '🚫 拉黑名单')
    await _show(call, text, ikb(kb))


@bot.on_callback_query(filters.regex(r'^xsq:(ub|ban):-?\d{1,20}$') & admins_on_filter & _private)
async def xsq_ban_ask(_, call):
    _, act, tg = call.data.split(':')
    if act == 'ub':
        text = f"✅ 确认把 `{tg}` 移出购买黑名单？移出后可以再买体验服商品。"
        kb = ikb([[('✅ 确认解除', f'xsq:ubk:{tg}')], [('🔙 取消', f'xsq:u:{tg}')]])
    else:
        text = f"🚫 确认拉黑 `{tg}`？拉黑后不能再买体验服商品（不删号、不动订单）。"
        kb = ikb([[('🚫 确认拉黑', f'xsq:bank:{tg}')], [('🔙 取消', f'xsq:u:{tg}')]])
    await callAnswer(call, '请确认')
    await _show(call, text, kb)


@bot.on_callback_query(filters.regex(r'^xsq:(ubk|bank):-?\d{1,20}$') & admins_on_filter & _private)
async def xsq_ban_do(_, call):
    _, act, tg_s = call.data.split(':')
    tg = int(tg_s)
    if act == 'ubk':
        ok = sql_pay.blacklist_remove(tg)
        tip = '✅ 已解除' if ok else '不在黑名单里'
    else:
        ok = sql_pay.blacklist_add(tg, reason='管理员手动拉黑', operator_tg=call.from_user.id)
        tip = '🚫 已拉黑' if ok else '❌ 写入失败'
    LOGGER.info(f"【购买黑名单】管理员 {call.from_user.id} {'解除' if act == 'ubk' else '拉黑'} {tg} -> {ok}")
    await callAnswer(call, tip, True)
    text, kb = await _detail_view(tg)
    await _show(call, text, kb)


@bot.on_callback_query(filters.regex(r'^xsq:') & admins_on_filter & ~_private)
async def xsq_group_refuse(_, call):
    await callAnswer(call, '请私聊 bot 使用（档案和订单号不在群里显示）', True)
