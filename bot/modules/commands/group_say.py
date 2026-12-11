"""管理员私聊选择授权群或关联频道、预览并以机器人身份发布消息，可选发布后置顶。"""
import re
from dataclasses import dataclass
from secrets import token_hex
from time import monotonic

from pyrogram import filters
from pyrogram.helpers import ikb

from bot import bot, config, prefixes, LOGGER
from bot.func_helper.filters import admins_on_filter
from bot.func_helper.msg_utils import ask_return, callAnswer, editMessage

_DRAFT_TTL = 600
_drafts = {}
_collecting = set()

# 确认按钮动作：(是否置顶, 置顶是否静默)
_ACTIONS = {
    'send': (False, True),
    'pin': (True, True),       # 置顶，不通知成员
    'pinloud': (True, False),  # 置顶并通知成员
}


@dataclass(frozen=True)
class Target:
    kind: str      # 'group' | 'channel'
    chat_id: object  # 群为 int；频道为 int 或用户名
    title: str

    @property
    def label(self):
        return '频道发言' if self.kind == 'channel' else '群内发言'

    @property
    def command(self):
        return '/channelsay' if self.kind == 'channel' else '/groupsay'

    @property
    def place(self):
        return '频道' if self.kind == 'channel' else '群'


@dataclass
class GroupDraft:
    token: str
    target: Target
    preview: object
    created_at: float


def _is_owner(uid) -> bool:
    owner = config.owner  # 单个 TG ID 或列表
    return uid in (owner if isinstance(owner, (list, tuple, set)) else [owner])


def _authorized(update):
    user = update.from_user
    message = getattr(update, 'message', None) or update
    return bool(user and message.chat.id == user.id
                and (_is_owner(user.id) or user.id in config.admins))


def _groups():
    return list(dict.fromkeys(chat_id for chat_id in config.group if chat_id < 0))


def _channel_ref():
    """config.chanel 归一化为 get_chat 可用的值：用户名（去掉 @ / t.me 链接）或数字 ID；未配置返回 None。"""
    raw = str(getattr(config, 'chanel', '') or '').strip()
    raw = re.sub(r'^(https?://)?(t|telegram)\.me/', '', raw).strip('/').lstrip('@')
    if not raw:
        return None
    if re.fullmatch(r'-?\d+', raw):
        return int(raw)  # pyrogram 会把纯数字字符串当手机号，必须转成 int
    return raw


async def _chat_title(chat_id, label):
    try:
        chat = await bot.get_chat(chat_id)
        return chat.title or str(chat_id)
    except Exception as e:
        LOGGER.warning(f'【{label}】读取名称失败 chat={chat_id}: {e}')
        return str(chat_id)


def _still_valid(target: Target) -> bool:
    """输入和确认时重新核对：群仍在授权群配置里，频道仍是配置中的关联频道。"""
    if target.kind == 'channel':
        return target.chat_id == _channel_ref()
    return target.chat_id in _groups()


async def _menu(update):
    if not _authorized(update):
        return
    message = getattr(update, 'message', None) or update
    if update.from_user.id in _collecting:
        return await message.reply('请先发送正在等待的消息，或发送 /cancel 取消。')
    _drafts.pop(update.from_user.id, None)
    groups = _groups()
    if not groups:
        return await message.reply('⚠️ 尚未配置可发送的授权群。')
    rows = [[(await _chat_title(chat_id, '群内发言'), f'gs:pick:{chat_id}')] for chat_id in groups]
    await message.reply('📣 群内发言\n\n请选择要发布消息的群：', reply_markup=ikb(rows))


@bot.on_message(filters.command('groupsay', prefixes) & admins_on_filter & filters.private)
async def group_say_command(_, msg):
    await _menu(msg)


@bot.on_callback_query(filters.regex('^gs:menu$') & admins_on_filter)
async def group_say_menu(_, call):
    if not _authorized(call):
        return await callAnswer(call, '请在私聊中使用管理员群内发言。', True)
    await callAnswer(call, '📣 群内发言')
    await _menu(call)


@bot.on_callback_query(filters.regex(r'^gs:pick:-\d+$') & admins_on_filter)
async def group_say_pick(_, call):
    if not _authorized(call):
        return await callAnswer(call, '请在私聊中使用管理员群内发言。', True)
    chat_id = int(call.data.split(':')[2])
    if chat_id not in _groups():
        return await callAnswer(call, '该群已不在授权群配置中。', True)
    uid = call.from_user.id
    if uid in _collecting:
        return await callAnswer(call, '请先发送消息或 /cancel 取消。', True)
    _collecting.add(uid)  # 在任何 await 之前占位，防止重复点击开出两个输入环节
    try:
        await callAnswer(call, '请输入消息')
        await _collect(call, Target('group', chat_id, await _chat_title(chat_id, '群内发言')))
    finally:
        _collecting.discard(uid)


async def _channel_start(update, call=None):
    """频道只有一个，不用选择，直接进入输入环节。update 为命令消息或回调。"""
    message = getattr(update, 'message', None) or update
    ref = _channel_ref()
    if ref is None:
        if call:
            return await callAnswer(call, '尚未配置关联频道（config.json 的 chanel）。', True)
        return await message.reply('⚠️ 尚未配置关联频道（config.json 的 chanel）。')
    uid = update.from_user.id
    if uid in _collecting:
        if call:
            return await callAnswer(call, '请先发送消息或 /cancel 取消。', True)
        return await message.reply('请先发送正在等待的消息，或发送 /cancel 取消。')
    _collecting.add(uid)  # 在任何 await 之前占位，防止重复点击开出两个输入环节
    try:
        try:
            chat = await bot.get_chat(ref)
        except Exception as e:
            LOGGER.warning(f'【频道发言】读取频道失败 chat={ref}: {e}')
            text = '❌ 无法访问关联频道，请确认 chanel 配置正确，且机器人已是该频道管理员。'
            if call:
                return await callAnswer(call, text, True)
            return await message.reply(text)
        if call:
            await callAnswer(call, '请输入消息')
        await _collect(update, Target('channel', ref, chat.title or str(ref)))
    finally:
        _collecting.discard(uid)


@bot.on_message(filters.command('channelsay', prefixes) & admins_on_filter & filters.private)
async def channel_say_command(_, msg):
    if _authorized(msg):
        await _channel_start(msg)


@bot.on_callback_query(filters.regex('^cs:menu$') & admins_on_filter)
async def channel_say_menu(_, call):
    if not _authorized(call):
        return await callAnswer(call, '请在私聊中使用管理员频道发言。', True)
    await _channel_start(call, call)


async def _collect(update, target: Target):
    """等待管理员发送消息，生成私聊预览，给出发送 / 置顶选项。_collecting 由调用方占位与释放。"""
    message = getattr(update, 'message', None) or update
    uid = update.from_user.id
    _drafts.pop(uid, None)
    msg = await ask_return(update, text=f'📢 发送到{target.place}：{target.title}\n\n'
                           '请在 10 分钟内发送文字、单条图片、视频或文件。\n'
                           f'发送后先预览，确认后才会发布到{target.place}内，可选择发布后置顶。\n'
                           '取消请发送 /cancel。', timer=_DRAFT_TTL)
    if not msg:
        return
    if msg.text and msg.text.strip() == '/cancel':
        return await message.reply(f'已取消{target.label}。')
    if not _authorized(update) or msg.from_user.id != uid or not _still_valid(target):
        return await message.reply(f'权限或{target.place}配置已变化，请重新操作。')
    if msg.media_group_id:
        return await message.reply('请发送单条消息，图片合集暂不支持。')
    try:
        # 保存机器人发出的预览副本，确认时发布相同内容。
        preview = await msg.copy(uid, reply_markup=None)
    except Exception as e:
        LOGGER.warning(f'【{target.label}】生成预览失败 admin={uid}: {e}')
        return await message.reply(f'❌ 无法预览这条消息，请重新使用 {target.command}。')
    token = token_hex(6)
    _drafts[uid] = GroupDraft(token, target, preview, monotonic())
    await message.reply(f'📢 上方为待发布消息\n目标{target.place}：{target.title}\n\n'
                        '请在 10 分钟内确认发送。\n'
                        '「发送并置顶」默认静默置顶，不打扰成员；需要提醒成员请选「发送、置顶并通知」。',
                        reply_markup=ikb([
                            [('✅ 确认发送', f'gs:send:{token}')],
                            [('📌 发送并置顶', f'gs:pin:{token}'),
                             ('🔔 发送、置顶并通知', f'gs:pinloud:{token}')],
                            [('❌ 取消', f'gs:cancel:{token}')]]))


async def _pin(target: Target, sent, silent: bool):
    """置顶刚发出的消息；失败返回给发起人看的原因，成功返回 None。"""
    try:
        await bot.pin_chat_message(sent.chat.id, sent.id, disable_notification=silent)
        return None
    except Exception as e:
        LOGGER.warning(f'【{target.label}】置顶失败 chat={target.chat_id} message={sent.id}: {e}')
        if target.kind == 'channel':
            need = '机器人需是频道管理员并有「编辑他人消息」权限'
        else:
            need = '机器人需是群管理员并有「置顶消息」权限'
        return f'{need}（{getattr(e, "ID", None) or type(e).__name__}）'


@bot.on_callback_query(filters.regex(r'^gs:(send|pin|pinloud|cancel):[0-9a-f]{12}$') & admins_on_filter)
async def group_say_confirm(_, call):
    if not _authorized(call):
        return await callAnswer(call, '请在私聊中使用管理员发言。', True)
    _, action, token = call.data.split(':')
    uid = call.from_user.id
    draft = _drafts.get(uid)
    if draft is None or draft.token != token:
        return await callAnswer(call, '草稿已失效，请重新使用 /groupsay 或 /channelsay。', True)
    target = draft.target
    if monotonic() - draft.created_at >= _DRAFT_TTL:
        _drafts.pop(uid)
        await callAnswer(call, '草稿已过期')
        return await editMessage(call, f'⌛ 草稿已过期，请重新使用 {target.command}。')
    # 在发送前消费草稿，重复点击不会重复发布。
    _drafts.pop(uid)
    if action == 'cancel':
        await callAnswer(call, '已取消')
        return await editMessage(call, f'已取消{target.label}。')
    if not _still_valid(target):
        await callAnswer(call, f'{target.place}配置已变化', True)
        return await editMessage(call, f'该{target.place}已不在配置中，消息未发布。')
    want_pin, silent = _ACTIONS[action]
    await callAnswer(call, '正在发送')
    try:
        sent = await draft.preview.copy(target.chat_id, reply_markup=None)
    except Exception as e:
        LOGGER.error(f'【{target.label}】发布失败 admin={uid} chat={target.chat_id}: {e}')
        return await editMessage(call, f'❌ 未能确认消息发送成功。请先查看目标{target.place}，'
                                 f'并检查机器人发言权限，再使用 {target.command} 重新操作。')
    LOGGER.info(f'【{target.label}】admin={uid} chat={target.chat_id} message={sent.id} pin={action}')
    text = f'✅ 已发送到：{target.title}'
    if want_pin:
        error = await _pin(target, sent, silent)
        if error:
            text += f'\n⚠️ 置顶失败，消息已正常发出。{error}'
        else:
            text += '\n📌 已置顶' + ('（静默）' if silent else '（已通知成员）')
    await editMessage(call, text)
