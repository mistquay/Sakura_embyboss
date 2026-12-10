"""只读核对主服 Emby 用户与机器人的账号记录。"""
from io import BytesIO

from pyrogram import filters
from pyrogram.enums import ParseMode

from bot import bot, config, prefixes, LOGGER
from bot.func_helper.emby import emby
from bot.func_helper.filters import admins_on_filter
from bot.func_helper.msg_utils import callAnswer
from bot.sql_helper.sql_emby import sql_managed_emby_ids


def _is_owner(uid) -> bool:
    owner = config.owner  # 单个 TG ID 或列表
    return uid in (owner if isinstance(owner, (list, tuple, set)) else [owner])


def _authorized(update):
    user = update.from_user
    message = getattr(update, 'message', None) or update
    return bool(user and message.chat.id == user.id
                and (_is_owner(user.id) or user.id in config.admins))


def _normalize_id(value):
    # Emby GUID 可能使用带连字符或不带连字符的表示。
    return value.strip().lower().replace('-', '')


def build_unmanaged_report(users, managed_ids):
    if not isinstance(users, list) or any(
        not isinstance(user, dict) or not isinstance(user.get('Id'), str)
        or not _normalize_id(user['Id']) for user in users
    ):
        raise ValueError('Invalid Emby user list')

    managed_ids = {_normalize_id(value) for value in managed_ids}
    unmanaged = [user for user in users if _normalize_id(user['Id']) not in managed_ids]
    unmanaged.sort(key=lambda user: (str(user.get('Name', '')).casefold(), user['Id']))
    summary = (
        '主服 Emby 未托管账号核对\n\n'
        f'服务器账号：{len(users)}\n'
        f'已托管账号：{len(users) - len(unmanaged)}\n'
        f'未托管账号：{len(unmanaged)}\n\n'
        '判定：Emby 用户 ID 未登记在机器人 emby / emby2 表中。\n'
        '包含管理员、白名单及禁用账号；仅查询，不修改或删除账号。'
    )
    if not unmanaged:
        return summary, summary + '\n\n未发现未托管账号。'

    lines = [summary, '\n未托管名单：']
    for index, user in enumerate(unmanaged, 1):
        policy = user.get('Policy') or {}
        labels = []
        if policy.get('IsAdministrator'):
            labels.append('管理员')
        if policy.get('IsDisabled'):
            labels.append('已禁用')
        name = str(user.get('Name') or '(无用户名)').replace('\r', ' ').replace('\n', ' ')
        status = ' / '.join(labels) or '普通账号'
        lines.append(f"{index}. {name} [{status}]\n   Emby ID: {user['Id']}")
    return summary, '\n'.join(lines)


async def _scan(message):
    progress = await message.reply('正在读取主服 Emby 用户及机器人账号记录，请稍候……')
    try:
        success, users = await emby.users()
        if not success:
            await progress.edit('核对失败：无法读取 Emby 用户列表，请检查服务器连接及 API 权限。')
            return
        managed_ids = sql_managed_emby_ids()
        summary, report = build_unmanaged_report(users, managed_ids)
    except Exception as exc:
        LOGGER.error(f'【未托管账号核对】读取或比较失败: {exc}')
        await progress.edit('核对失败：数据库读取失败或 Emby 返回数据异常，未生成名单，请检查日志后重试。')
        return

    # Telegram 按 UTF-16 计长；长名单一次导出，避免连续刷屏和截断。
    if len(report.encode('utf-16-le')) // 2 <= 3500:
        await progress.edit(report, parse_mode=ParseMode.DISABLED)
    else:
        document = BytesIO(report.encode('utf-8'))
        document.name = 'unmanaged_emby_users.txt'
        await message.reply_document(document, caption='主服 Emby 未托管账号完整名单（只读核对）')
        await progress.edit(summary + '\n\n完整名单见 TXT 文件。', parse_mode=ParseMode.DISABLED)
    LOGGER.info(f'【未托管账号核对】管理员 {message.chat.id} 完成只读核对')


@bot.on_message(filters.command('unmanaged', prefixes) & admins_on_filter & filters.private)
async def unmanaged_command(_, msg):
    if _authorized(msg):
        await _scan(msg)


@bot.on_callback_query(filters.regex('^audit_unbound$') & admins_on_filter)
async def unmanaged_menu(_, call):
    if not _authorized(call):
        return await callAnswer(call, '请私聊机器人查看未托管账号名单。', True)
    await callAnswer(call, '开始只读核对')
    await _scan(call.message)
