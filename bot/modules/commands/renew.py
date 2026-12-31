from datetime import timedelta, datetime

from pyrogram import filters
from pyrogram.errors import BadRequest

from bot import bot, prefixes, LOGGER
from bot.func_helper.emby import emby
from bot.func_helper.concurrency import get_user_lock
from bot.func_helper.filters import admins_on_filter
from bot.func_helper.msg_utils import deleteMessage, sendMessage
from bot.sql_helper.sql_emby import sql_get_emby, sql_get_emby_by_tg, sql_update_emby, sql_matches_media_account, Emby
from bot.sql_helper.sql_emby2 import get_all_emby2, sql_get_emby2, sql_update_emby2, Emby2


async def get_user_input(msg):
    await deleteMessage(msg)
    gm_name = msg.sender_chat.title if msg.sender_chat else f'管理员 [{msg.from_user.first_name}]({msg.from_user.id})'
    if msg.reply_to_message is None:
        try:
            b = msg.command[1]  # name
            c = float(msg.command[2])  # 天数
        except (IndexError, KeyError, BadRequest, ValueError, AttributeError):
            return None, None, None, None
    else:
        try:
            b = msg.reply_to_message.from_user.id
            c = float(msg.command[1])
        except (IndexError, KeyError, BadRequest, ValueError, AttributeError):
            return None, None, None, None

    try:
        if msg.reply_to_message is not None:
            # 回复消息时只有 Telegram 主键有意义，不能匹配同名或无绑定的媒体账号。
            e = sql_get_emby_by_tg(b, raise_on_error=True)
        else:
            e = sql_get_emby(tg=b, raise_on_error=True, unique=True)
            if e is None:
                e = sql_get_emby2(name=b, raise_on_error=True)
                if e:
                    return c, e, 1, gm_name
    except Exception as exc:
        LOGGER.error(f"调整到期时间查询失败：{type(exc).__name__}")
        await sendMessage(msg, "⚠️ 数据库查询失败，请稍后重试。")
        return None, None, None, None
    if not e or not e.embyid:
        await sendMessage(msg, f"♻️ 未检索到Emby {b}，请确认重试或手动检查。")
        return None, None, None, None
    return c, e, None, gm_name


async def _adjust(original, unbound, days):
    # 与到期任务和支付共用同一把锁，发出进度消息后基于最新绑定与到期时间调整。
    key = ("emby2", original.embyid) if unbound else original.tg
    async with get_user_lock(key), get_user_lock("renewall"):
        if unbound:
            rows = get_all_emby2(Emby2.embyid == original.embyid)
            e = rows[0] if rows else None
        else:
            e = sql_get_emby_by_tg(original.tg)
        if not e or e.embyid != original.embyid or not sql_matches_media_account(e):
            return None, '⚠️ 账户状态变化或查询失败，请重新确认。'

        now = datetime.now()
        try:
            ex_new = max(e.ex or now, now) + timedelta(days=days)
        except (ValueError, OverflowError):
            return None, '⚠️ 天数无效，请检查后重试。'
        lv = e.lv
        if ex_new > now or (ex_new < now and lv != 'a'):
            disable = ex_new < now
            if not await emby.emby_change_policy(emby_id=e.embyid, disable=disable):
                return None, '⚠️ 媒体服策略调整失败，未更改到期时间。'
            if lv != 'a':
                lv = 'c' if disable else 'b'

        if unbound:
            match = (Emby2.embyid == e.embyid) & (Emby2.lv == e.lv) & (Emby2.ex == e.ex)
            updated = sql_update_emby2(match, ex=ex_new, lv=lv, expired=int(lv == 'c'))
        else:
            match = (Emby.tg == e.tg) & (Emby.embyid == e.embyid) & (Emby.lv == e.lv) & (Emby.ex == e.ex)
            updated = sql_update_emby(match, ex=ex_new, lv=lv)
        if not updated:
            return None, '⚠️ 数据库更新未确认，请核对到期时间和媒体服状态。'
        return ex_new, None


@bot.on_message(filters.command('renew', prefixes) & admins_on_filter)
async def renew_user(_, msg):
    days, e, stats, gm_name = await get_user_input(msg)
    if not e:
        return await sendMessage(msg,
                                 f"🔔 **使用格式：**\n\n/renew [Emby账户名] [+/-天数]\n或回复某人 /renew [+/-天数]",
                                 timer=60)
    reply = await msg.reply(f"🍓 正在处理ing···/·")
    ex_new, error = await _adjust(e, stats, days)
    if error:
        return await reply.edit(error)
    name = e.name if stats else f'[{e.name}]({e.tg})'

    i = await reply.edit(
        f'🍒 __ {gm_name} 已调整 emby 用户 {name} 到期时间 {days} 天 (以当前时间计)__'
        f'\n📅 实时到期：{ex_new.strftime("%Y-%m-%d %H:%M:%S")}')
    if not stats:
        try:
            await i.forward(e.tg)
        except Exception as exc:
            LOGGER.warning(f"调整到期时间通知失败 tg={e.tg}: {type(exc).__name__}")

    LOGGER.info(
        f"【admin】[renew]：{gm_name} 对 emby账户 {name} 调节 {days} 天，"
        f"实时到期：{ex_new.strftime('%Y-%m-%d %H:%M:%S')}")
