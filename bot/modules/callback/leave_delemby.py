from pyrogram import filters
from pyrogram.enums import ChatMemberStatus
from pyrogram.types import ChatMemberUpdated

from bot import bot, group, LOGGER, _open
from bot.func_helper.concurrency import get_user_lock
from bot.func_helper.utils import tem_deluser
from bot.sql_helper.sql_emby import sql_update_emby, Emby, sql_get_emby_by_tg, sql_matches_media_account
from bot.func_helper.emby import emby


@bot.on_chat_member_updated(filters.chat(group))
async def leave_del_emby(_, event: ChatMemberUpdated):
    old, new = event.old_chat_member, event.new_chat_member
    if old and not new and not old.is_member:
        user = old.user
    elif old and new and new.status is ChatMemberStatus.BANNED:
        user = new.user
    else:
        return
    if not user:
        return

    user_id = user.id
    try:
        async with get_user_lock(user_id):
            current = sql_get_emby_by_tg(user_id, raise_on_error=True)
            if not current or not current.embyid:
                return
            deleted = False
            if sql_matches_media_account(current) and await emby.emby_del(emby_id=current.embyid):
                deleted = sql_update_emby(
                    (Emby.tg == user_id) & (Emby.embyid == current.embyid),
                    embyid=None, name=None, pwd=None, pwd2=None, lv='d', cr=None, ex=None)
            if deleted:
                tem_deluser()
    except Exception as exc:
        LOGGER.error(f"【退群删号】处理失败 tg={user_id}: {type(exc).__name__}")
        return

    who = f'[{user.first_name}](tg://user?id={user_id})'
    if deleted:
        LOGGER.info(f"【退群删号】已删除 tg={user_id}")
        text = f'✅ {who} 已经离开了群组，咕噜噜，ta的账户被吃掉啦！'
    else:
        LOGGER.error(f"【退群删号】删除未完成 tg={user_id}，请管理员检查")
        text = f'❎ {who} 已经离开了群组，但是没能吃掉ta的账户，请管理员检查！'
    try:
        await bot.send_message(chat_id=event.chat.id, text=text)
    except Exception as exc:
        LOGGER.warning(f"【退群删号】通知失败 tg={user_id}: {type(exc).__name__}")
    if _open.leave_ban:
        try:
            await bot.ban_chat_member(chat_id=event.chat.id, user_id=user_id)
        except Exception as exc:
            LOGGER.error(f"【退群删号】群封禁失败 tg={user_id}: {type(exc).__name__}")
