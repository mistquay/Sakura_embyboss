from pyrogram import filters

from bot import bot, prefixes, LOGGER
from bot.func_helper.emby import emby
from bot.func_helper.concurrency import get_user_lock
from bot.func_helper.filters import admins_on_filter
from bot.func_helper.msg_utils import deleteMessage, editMessage, sendMessage
from bot.func_helper.utils import tem_deluser
from bot.sql_helper.sql_emby import (sql_get_emby, sql_get_emby_by_tg, sql_update_emby, Emby, sql_delete_emby_by_tg,
                                     sql_matches_media_account)
from bot.sql_helper.sql_emby2 import sql_get_emby2, sql_delete_emby2_by_name


# 删除账号命令
@bot.on_message(filters.command('rmemby', prefixes) & admins_on_filter)
async def rmemby_user(_, msg):
    await deleteMessage(msg)
    reply = await msg.reply("🍉 正在处理ing....")
    if msg.reply_to_message is None:
        try:
            b = msg.command[1]  # name
        except (IndexError, KeyError, ValueError):
            return await editMessage(reply,
                                     "🔔 **使用格式：**/rmemby tg_id或回复某人 \n/rmemby [emby用户名亦可]")
        e = sql_get_emby(tg=b, unique=True)
    else:
        b = msg.reply_to_message.from_user.id
        e = sql_get_emby_by_tg(b)

    if e is None:
        return await reply.edit(f"♻️ 没有检索到 {b} 账户，请确认重试或手动检查。")

    if not e.embyid:
        return await reply.edit(f"💢 [ta](tg://user?id={b}) 还没有注册账户呢")
    first = await bot.get_chat(e.tg)
    async with get_user_lock(e.tg):
        current = sql_get_emby_by_tg(e.tg)
        if not current or current.embyid != e.embyid or not sql_matches_media_account(current):
            return await reply.edit("⚠️ 账户状态变化或查询失败，请重新确认。")
        if not await emby.emby_del(emby_id=e.embyid):
            return await reply.edit("⚠️ 媒体服删除未完成，请核对账号。")
        if not sql_update_emby((Emby.tg == e.tg) & (Emby.embyid == e.embyid),
                               embyid=None, name=None, pwd=None, pwd2=None, lv='d', cr=None, ex=None):
            return await reply.edit("⚠️ 账号已删除，本地记录清理失败，请联系管理。")
        tem_deluser()
    sign_name = f'{msg.sender_chat.title}' if msg.sender_chat else f'[{msg.from_user.first_name}](tg://user?id={msg.from_user.id})'
    await reply.edit(f'🎯 done，管理员  {sign_name} 已将 [{first.first_name}](tg://user?id={e.tg}) 账户 {e.name} 删除。')
    try:
        await bot.send_message(e.tg, f'🎯 done，管理员 {sign_name} 已将 您的账户 {e.name} 删除。')
    except Exception as exc:
        LOGGER.warning(f"管理员删除账号通知失败 tg={e.tg}: {type(exc).__name__}")
    LOGGER.info(f"【admin】管理员 {msg.from_user.id} 删除账号 tg={e.tg}")


@bot.on_message(filters.command('only_rm_record', prefixes) & admins_on_filter)
async def only_rm_record(_, msg):
    await deleteMessage(msg)
    tg_id = None
    if msg.reply_to_message is None:
        try:
            tg_id = msg.command[1]
        except (IndexError, ValueError):
            tg_id = None
    else:
        tg_id = msg.reply_to_message.from_user.id
    if tg_id is None:
        return await sendMessage(msg, "❌ 使用格式：/only_rm_record tg_id或回复用户的消息")

    try:
        # 明确的 TG 记录优先。读取失败不能当作不存在，转而删除同名未绑定记录。
        key = str(tg_id)
        emby1 = sql_get_emby_by_tg(tg_id, raise_on_error=True) if key.isdecimal() else None
        if emby1:
            removed = sql_delete_emby_by_tg(emby1.tg)
        elif msg.reply_to_message is None and sql_get_emby2(name=key, raise_on_error=True):
            removed = sql_delete_emby2_by_name(name=key)
        else:
            return await sendMessage(msg, f"❌ 未找到 {tg_id} 的记录")
        sign_name = f'{msg.sender_chat.title}' if msg.sender_chat else f'[{msg.from_user.first_name}](tg://user?id={msg.from_user.id})'
        if removed:
            await sendMessage(msg, f"管理员 {sign_name} 已删除 TG ID: {tg_id} 的数据库记录")
            LOGGER.info(
                f"管理员 {sign_name} 删除了用户 {tg_id} 的数据库记录")
        else:
            await sendMessage(msg, "❌ 删除记录失败")
            LOGGER.error(
                f"管理员 {sign_name} 删除用户 {tg_id} 的数据库记录失败")
    except Exception as ex:
        await sendMessage(msg, "❌ 删除记录失败")
        LOGGER.error(f"删除用户记录失败：{type(ex).__name__}")


@bot.on_message(filters.command('only_rm_emby', prefixes) & admins_on_filter)
async def only_rm_emby(_, msg):
    await deleteMessage(msg)
    try:
        emby_id = msg.command[1]
    except (IndexError, ValueError):
        return await sendMessage(msg, "❌ 使用格式：/only_rm_emby embyid或者embyname")
    
    res = await emby.emby_del(emby_id=emby_id)
    if not res:
        # 使用 emby_name 获取此用户的 emby_id
        success, embyuser = await emby.get_emby_user_by_name(emby_name=emby_id)
        if not success:
            return await sendMessage(msg, f"❌ 未找到此用户 {emby_id} 的记录")
        res = await emby.emby_del(emby_id=embyuser.get("Id"))
        if not res:
            return await sendMessage(msg, f"❌ 删除用户 {emby_id} 失败")
        sign_name = f'{msg.sender_chat.title}' if msg.sender_chat else f'[{msg.from_user.first_name}](tg://user?id={msg.from_user.id})'
        await sendMessage(msg, f"管理员 {sign_name} 已删除用户 {emby_id} 的Emby账号")
        LOGGER.info(
            f"管理员 {sign_name} 删除了用户 {emby_id} 的Emby账号")
