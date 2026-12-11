"""
群内发言 / 频道发言：按真实 Pyrogram 过滤器分发假回调和命令，覆盖仅发送、静默置顶、置顶并通知、置顶失败仍算发出、
频道流程、频道未配置 / 配置写法、非管理员被拒、重复点击不重复发布、草稿过期、配置变化后不发布。
"""
from types import SimpleNamespace

import pytest
from pyrogram.errors import ChatAdminRequired
from pyrogram.types import CallbackQuery, Chat, Message, User
from pyrogram.enums import ChatType

import bot
from conftest import run

from bot.modules.commands import group_say as gs  # noqa: E402

OWNER, ADMIN, USER = 1, 9, 500
GROUP, CHANNEL_ID = -1001, -100777


class Sent:
    def __init__(self, chat_id, mid):
        self.chat = SimpleNamespace(id=chat_id)
        self.id = mid


class Preview:
    """私聊预览副本：copy 记录目标并返回发出的消息。"""

    def __init__(self, world):
        self.world = world

    async def copy(self, chat_id, reply_markup=None):
        if self.world.copy_exc:
            raise self.world.copy_exc
        self.world.next_id += 1
        self.world.posted.append((chat_id, self.world.next_id))
        return Sent(CHANNEL_ID if isinstance(chat_id, str) else chat_id, self.world.next_id)


class Input:
    """管理员在 ask_return 里发来的消息。"""

    def __init__(self, world, uid, text='公告内容', media_group_id=None):
        self.world, self.text, self.media_group_id = world, text, media_group_id
        self.from_user = SimpleNamespace(id=uid)

    async def copy(self, chat_id, reply_markup=None):
        return Preview(self.world)


class World:
    def __init__(self):
        self.events = []
        self.replies = []      # 私聊里机器人回复的 (text, markup)
        self.posted = []       # (目标 chat, message id)
        self.pins = []         # (chat_id, message_id, disable_notification)
        self.pin_exc = None
        self.copy_exc = None
        self.next_id = 100
        self.inputs = []
        self.chats = {GROUP: '测试群', 'my_channel': '测试频道', CHANNEL_ID: '测试频道'}

    # ---- msg_utils 替身 ----
    async def answer(self, call, text, show_alert=False):
        self.events.append(('answer', text, show_alert))
        return True

    async def edit(self, call, text, buttons=None, *a, **k):
        self.events.append(('edit', text, buttons))
        return True

    async def ask(self, update, text, timer=120, button=None):
        self.events.append(('ask', text))
        return self.inputs.pop(0) if self.inputs else None

    # ---- bot 替身 ----
    async def get_chat(self, chat_id):
        if chat_id not in self.chats:
            raise ValueError('CHAT_NOT_FOUND')
        return SimpleNamespace(title=self.chats[chat_id])

    async def pin_chat_message(self, chat_id, message_id, disable_notification=False, both_sides=False):
        if self.pin_exc:
            raise self.pin_exc
        self.pins.append((chat_id, message_id, disable_notification))

    def last(self, kind):
        return [e for e in self.events if e[0] == kind][-1]

    def buttons(self):
        markup = self.replies[-1][1]
        return [b.callback_data for row in markup.inline_keyboard for b in row]


@pytest.fixture
def world(monkeypatch):
    w = World()
    monkeypatch.setattr(gs, 'callAnswer', w.answer)
    monkeypatch.setattr(gs, 'editMessage', w.edit)
    monkeypatch.setattr(gs, 'ask_return', w.ask)
    monkeypatch.setattr(bot.bot, 'get_chat', w.get_chat, raising=False)
    monkeypatch.setattr(bot.bot, 'pin_chat_message', w.pin_chat_message, raising=False)
    monkeypatch.setattr(gs, 'config', SimpleNamespace(owner=[OWNER, 2], admins=[ADMIN], group=[GROUP],
                                                      chanel='my_channel'))
    gs._drafts.clear()
    gs._collecting.clear()

    async def reply(self, text, reply_markup=None, **k):
        w.replies.append((text, reply_markup))

    monkeypatch.setattr(Message, 'reply', reply)
    yield w
    gs._drafts.clear()
    gs._collecting.clear()


def _private_message(uid, text=''):
    user = User(id=uid)
    return Message(client=bot.bot, id=1, from_user=user, chat=Chat(id=uid, type=ChatType.PRIVATE), text=text)


def click(uid, data):
    call = CallbackQuery(client=bot.bot, id='1', from_user=User(id=uid), chat_instance='1', data=data,
                         message=_private_message(uid))

    async def dispatch():
        for kind, flt, fn in bot.bot.handlers:
            if kind == 'callback' and fn.__module__ == gs.__name__ and await flt(bot.bot, call):
                await fn(bot.bot, call)
                return fn.__name__
        return None

    return run(dispatch())


def command(uid, text):
    msg = _private_message(uid, text)

    async def dispatch():
        for kind, flt, fn in bot.bot.handlers:
            if kind == 'message' and fn.__module__ == gs.__name__ and await flt(bot.bot, msg):
                await fn(bot.bot, msg)
                return fn.__name__
        return None

    return run(dispatch())


def _draft_group(world, uid=OWNER, **inp):
    world.inputs.append(Input(world, uid, **inp))
    assert click(uid, f'gs:pick:{GROUP}') == 'group_say_pick'
    return gs._drafts[uid].token


# ---------- 群内发言 ----------

def test_group_menu_lists_groups(world):
    assert command(OWNER, '/groupsay') == 'group_say_command'
    text, markup = world.replies[-1]
    assert '群内发言' in text
    assert [b.callback_data for row in markup.inline_keyboard for b in row] == [f'gs:pick:{GROUP}']


def test_preview_offers_send_pin_and_cancel(world):
    token = _draft_group(world)
    assert world.buttons() == [f'gs:send:{token}', f'gs:pin:{token}', f'gs:pinloud:{token}', f'gs:cancel:{token}']
    assert '测试群' in world.replies[-1][0]


def test_plain_send_does_not_pin(world):
    token = _draft_group(world)
    assert click(OWNER, f'gs:send:{token}') == 'group_say_confirm'
    assert world.posted == [(GROUP, 101)]
    assert world.pins == []
    assert world.last('edit')[1] == '✅ 已发送到：测试群'


def test_pin_is_silent_by_default(world):
    token = _draft_group(world)
    click(OWNER, f'gs:pin:{token}')
    assert world.posted == [(GROUP, 101)]
    assert world.pins == [(GROUP, 101, True)]
    assert '📌 已置顶（静默）' in world.last('edit')[1]


def test_pin_with_notification(world):
    token = _draft_group(world, uid=ADMIN)
    click(ADMIN, f'gs:pinloud:{token}')
    assert world.pins == [(GROUP, 101, False)]
    assert '已通知成员' in world.last('edit')[1]


def test_pin_failure_still_reports_sent(world):
    world.pin_exc = ChatAdminRequired()
    token = _draft_group(world)
    click(OWNER, f'gs:pin:{token}')
    assert world.posted == [(GROUP, 101)]
    text = world.last('edit')[1]
    assert text.startswith('✅ 已发送到：测试群')
    assert '⚠️ 置顶失败' in text and '置顶消息' in text and 'CHAT_ADMIN_REQUIRED' in text


def test_send_failure_does_not_try_pin(world):
    world.copy_exc = RuntimeError('boom')
    token = _draft_group(world)
    click(OWNER, f'gs:pin:{token}')
    assert world.pins == []
    assert '未能确认消息发送成功' in world.last('edit')[1]


def test_double_click_posts_once(world):
    token = _draft_group(world)
    click(OWNER, f'gs:pin:{token}')
    click(OWNER, f'gs:pin:{token}')
    assert world.posted == [(GROUP, 101)] and len(world.pins) == 1
    assert world.last('answer')[1].startswith('草稿已失效')


def test_cancel_posts_nothing(world):
    token = _draft_group(world)
    click(OWNER, f'gs:cancel:{token}')
    assert world.posted == [] and world.last('edit')[1] == '已取消群内发言。'


def test_expired_draft(world, monkeypatch):
    token = _draft_group(world)
    gs._drafts[OWNER].created_at -= gs._DRAFT_TTL
    click(OWNER, f'gs:pin:{token}')
    assert world.posted == [] and '草稿已过期' in world.last('edit')[1] and '/groupsay' in world.last('edit')[1]


def test_group_removed_from_config_before_confirm(world):
    token = _draft_group(world)
    gs.config.group = []
    click(OWNER, f'gs:send:{token}')
    assert world.posted == [] and '不在配置中' in world.last('edit')[1]


def test_non_admin_rejected(world):
    assert command(USER, '/groupsay') is None
    assert command(USER, '/channelsay') is None
    assert click(USER, 'cs:menu') is None
    assert click(USER, f'gs:pick:{GROUP}') is None
    assert world.replies == [] and world.events == []


def test_collecting_blocks_second_pick(world):
    gs._collecting.add(OWNER)
    click(OWNER, f'gs:pick:{GROUP}')
    assert world.last('answer') == ('answer', '请先发送消息或 /cancel 取消。', True)
    assert not any(e[0] == 'ask' for e in world.events)


# ---------- 频道发言 ----------

def test_channel_command_flow_with_pin(world):
    world.inputs.append(Input(world, OWNER))
    assert command(OWNER, '/channelsay') == 'channel_say_command'
    assert '发送到频道：测试频道' in world.last('ask')[1]
    draft = gs._drafts[OWNER]
    assert draft.target.kind == 'channel' and draft.target.chat_id == 'my_channel'
    assert '目标频道：测试频道' in world.replies[-1][0]
    click(OWNER, f'gs:pin:{draft.token}')
    assert world.posted == [('my_channel', 101)]
    assert world.pins == [(CHANNEL_ID, 101, True)]
    assert world.last('edit')[1] == '✅ 已发送到：测试频道\n📌 已置顶（静默）'
    assert OWNER not in gs._collecting


def test_channel_panel_button(world):
    world.inputs.append(Input(world, ADMIN))
    assert click(ADMIN, 'cs:menu') == 'channel_say_menu'
    token = gs._drafts[ADMIN].token
    click(ADMIN, f'gs:send:{token}')
    assert world.posted == [('my_channel', 101)] and world.pins == []


def test_channel_pin_failure_mentions_channel_right(world):
    world.pin_exc = ChatAdminRequired()
    world.inputs.append(Input(world, OWNER))
    command(OWNER, '/channelsay')
    click(OWNER, f'gs:pinloud:{gs._drafts[OWNER].token}')
    text = world.last('edit')[1]
    assert text.startswith('✅ 已发送到：测试频道') and '编辑他人消息' in text


def test_channel_not_configured(world):
    gs.config.chanel = ''
    command(OWNER, '/channelsay')
    assert '尚未配置关联频道' in world.replies[-1][0]
    click(OWNER, 'cs:menu')
    assert '尚未配置关联频道' in world.last('answer')[1]
    assert OWNER not in gs._collecting


def test_channel_unreachable(world):
    gs.config.chanel = 'nope'
    click(OWNER, 'cs:menu')
    assert '无法访问关联频道' in world.last('answer')[1]
    assert OWNER not in gs._collecting and gs._drafts == {}


def test_channel_changed_before_confirm(world):
    world.inputs.append(Input(world, OWNER))
    command(OWNER, '/channelsay')
    gs.config.chanel = 'other'
    click(OWNER, f'gs:send:{gs._drafts[OWNER].token}')
    assert world.posted == [] and '该频道已不在配置中' in world.last('edit')[1]


@pytest.mark.parametrize('raw, ref', [
    ('my_channel', 'my_channel'),
    ('@my_channel', 'my_channel'),
    ('https://t.me/my_channel', 'my_channel'),
    ('t.me/my_channel/', 'my_channel'),
    ('-100777', -100777),
    ('', None),
    (None, None),
])
def test_channel_ref_normalization(world, raw, ref):
    gs.config.chanel = raw
    assert gs._channel_ref() == ref


def test_channel_by_numeric_id(world):
    gs.config.chanel = str(CHANNEL_ID)
    world.inputs.append(Input(world, OWNER))
    command(OWNER, '/channelsay')
    click(OWNER, f'gs:pin:{gs._drafts[OWNER].token}')
    assert world.posted == [(CHANNEL_ID, 101)] and world.pins == [(CHANNEL_ID, 101, True)]
