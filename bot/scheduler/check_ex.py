"""
定时检测账户有无过期
"""
from datetime import timedelta, datetime

from pyrogram.errors import FloodWait
from sqlalchemy import and_
from asyncio import sleep
from bot import bot, group, LOGGER, _open, config
from bot.func_helper.concurrency import get_user_lock
from bot.func_helper.emby import emby
from bot.func_helper.utils import tem_deluser, recheck_failed_unfreeze
from bot.sql_helper.sql_emby import (Emby, get_all_emby, sql_get_emby_by_tg, sql_update_emby,
                                     sql_spend_renewal_credit, sql_media_bindings)
from bot.sql_helper.sql_emby2 import get_all_emby2, Emby2, sql_update_emby2


async def _notify(chat, text, forward=False):
    # 发送或转发重试也可能失败，不能影响后续账号。
    try:
        try:
            sent = await bot.send_message(chat, text)
        except FloodWait as exc:
            await sleep(exc.value * 1.2)
            sent = await bot.send_message(chat, text)
        if forward:
            try:
                await sent.forward(group[0])
            except FloodWait as exc:
                await sleep(exc.value * 1.2)
                await sent.forward(group[0])
    except Exception as exc:
        LOGGER.warning(f'【到期检测】通知失败：{type(exc).__name__}')


async def _check_active(r, ext, match):
    if (r.us or 0) >= 30:
        if sql_spend_renewal_credit(match, Emby.us, 30, ext):
            text = f'【到期检测】\n#id{r.tg} 续期账户 [{r.name}](tg://user?id={r.tg})\n' \
                   f'在当前时间自动续期30天\n' \
                   f'📅实时到期：{ext.strftime("%Y-%m-%d %H:%M:%S")}'
            LOGGER.info(text)
        else:
            text = f'【到期检测】\n#id{r.tg} 续期账户 [{r.name}](tg://user?id={r.tg})\n' \
                   f'自动续期失败，请联系闺蜜（管理）'
            LOGGER.error(text)
        return text, False

    elif _open.exchange and (r.iv or 0) >= _open.exchange_cost:
        if sql_spend_renewal_credit(match, Emby.iv, _open.exchange_cost, ext):
            text = f'【到期检测】\n#id{r.tg} 续期账户 [{r.name}](tg://user?id={r.tg})\n' \
                   f'在当前时间自动续期30天\n' \
                   f'📅实时到期: {ext.strftime("%Y-%m-%d %H:%M:%S")}'
            LOGGER.info(text)
        else:
            text = f'【到期检测】\n#id{r.tg} 续期账户 [{r.name}](tg://user?id={r.tg})\n续期失败，请联系闺蜜（管理）'
            LOGGER.error(text)
        return text, False

    else:
        if await emby.emby_change_policy(emby_id=r.embyid, disable=True):
            dead_day = r.ex + timedelta(days=config.freeze_days)
            if sql_update_emby(match, lv='c'):
                text = f'【到期检测】\n#id{r.tg} 到期禁用 [{r.name}](tg://user?id={r.tg})\n将为您封存至 {dead_day.strftime("%Y-%m-%d")}，请及时续期'
                LOGGER.info(text)
            else:
                text = f'【到期检测】\n#id{r.tg} 到期禁用 [{r.name}](tg://user?id={r.tg}) 已禁用，数据库写入失败'
                LOGGER.warning(text)
        else:
            text = f'【到期检测】\n#id{r.tg} 到期禁用 [{r.name}](tg://user?id={r.tg}) embyapi操作失败'
            LOGGER.error(text)
        return text, True


async def _check_frozen(c, ext, match):
    if (c.us or 0) >= 30:
        if await emby.emby_change_policy(emby_id=c.embyid, disable=False):
            if sql_spend_renewal_credit(match, Emby.us, 30, ext):
                text = f'【到期检测】\n#id{c.tg} 解封账户 [{c.name}](tg://user?id={c.tg})\n' \
                       f'在当前时间自动续期30天\n📅实时到期: {ext.strftime("%Y-%m-%d %H:%M:%S")}'
                LOGGER.info(text)
            else:
                await recheck_failed_unfreeze(c, emby)
                text = f'【到期检测】\n#id{c.tg} 解封账户 [{c.name}](tg://user?id={c.tg}) 数据库写入失败，请联系管理'
                LOGGER.warning(text)
        else:
            text = f'【到期检测】\n#id{c.tg} 解封账户 [{c.name}](tg://user?id={c.tg}) embyapi操作失败'
            LOGGER.error(text)
        return text, False

    elif _open.exchange and (c.iv or 0) >= _open.exchange_cost:
        cost = _open.exchange_cost
        if await emby.emby_change_policy(emby_id=c.embyid, disable=False):
            if sql_spend_renewal_credit(match, Emby.iv, cost, ext):
                text = f'【到期检测】\n#id{c.tg} 解封账户 [{c.name}](tg://user?id={c.tg})\n在当前时间自动续期30天\n📅实时到期：{ext.strftime("%Y-%m-%d %H:%M:%S")}'
                LOGGER.info(text)
            else:
                await recheck_failed_unfreeze(c, emby)
                text = f'【到期检测】\n#id{c.tg} 解封账户 [{c.name}](tg://user?id={c.tg}) 数据库写入失败，请联系管理'
                LOGGER.warning(text)
        else:
            text = f'【到期检测】\n#id{c.tg} 解封账户 [{c.name}](tg://user?id={c.tg}) embyapi操作失败，请联系管理'
            LOGGER.error(text)
        return text, False

    else:
        delete_day = c.ex + timedelta(days=config.freeze_days)
        if datetime.now() < delete_day:
            return None
        if await emby.emby_del(emby_id=c.embyid):
            if not sql_update_emby(match, embyid=None, name=None, pwd=None, pwd2=None, lv='d', cr=None, ex=None):
                LOGGER.error(f'【到期检测】远端已删除，本地清理失败 tg={c.tg}')
                return '⚠️ 到期账号已删除，数据库清理失败，请联系管理。', True
            tem_deluser()
            text = f'【到期检测】\n#id{c.tg} 删除账户 [{c.name}](tg://user?id={c.tg})\n已到期 {config.freeze_days} 天，执行清除任务。期待下次与你相遇'
            LOGGER.info(text)
        else:
            text = f'【到期检测】\n#id{c.tg} #删除账户 [{c.name}](tg://user?id={c.tg})\n到期删除失败，请检查以免无法进行后续使用'
            LOGGER.warning(text)
        return text, True


async def check_expired():
    try:
        bindings = sql_media_bindings()
    except Exception as exc:
        LOGGER.warning(f"【到期检测】读取绑定失败，跳过本轮：{type(exc).__name__}")
        return
    ext = datetime.now() + timedelta(days=30)
    for level, check in (('b', _check_active), ('c', _check_frozen)):
        now = datetime.now()
        rows = get_all_emby(and_(Emby.ex < now, Emby.lv == level))
        if rows is None:
            return LOGGER.warning('【到期检测】查询失败，跳过本轮')
        for candidate in rows:
            binding = bindings.get(candidate.embyid)
            if not binding or binding.tg != candidate.tg:
                continue
            # 扫描和逐个执行之间可能已经续期、升白名单或换号，锁内重新核对。
            async with get_user_lock(candidate.tg), get_user_lock("renewall"):
                user = sql_get_emby_by_tg(candidate.tg)
                if (not user or not user.embyid or user.embyid != candidate.embyid or
                        user.lv != level or not user.ex or user.ex >= now):
                    continue
                match = and_(Emby.tg == user.tg, Emby.embyid == user.embyid,
                             Emby.lv == level, Emby.ex == user.ex)
                notice = await check(user, ext, match)
            if notice:
                await _notify(user.tg, *notice)

    rseired = get_all_emby2(and_(Emby2.lv == 'b', Emby2.expired == 0, Emby2.ex < datetime.now()))
    if rseired is None:
        return LOGGER.info(f'【封禁检测】- emby2 无数据，跳过')
    for e in rseired:
        if e.embyid in bindings:
            continue
        async with get_user_lock(("emby2", e.embyid)):
            match = and_(Emby2.embyid == e.embyid, Emby2.ex == e.ex, Emby2.expired == 0, Emby2.lv == 'b')
            if not e.embyid or not get_all_emby2(match):
                continue
            if await emby.emby_change_policy(emby_id=e.embyid, disable=True):
                if sql_update_emby2(match, expired=1, lv='c'):
                    text = f"【封禁检测】- 到期封印非TG账户 [{e.name}](google.com?q={e.embyid}) Done！"
                    LOGGER.info(text)
                else:
                    text = f'【封禁检测】- 到期封印非TG账户：`{e.name}` 数据库更改失败'
            else:
                text = f'【封禁检测】- 到期封印非TG账户：`{e.name}` embyapi操作失败，请手动处理'
        await _notify(group[0], text)
