"""
/callall 一键公告：选 1 只发给有 Emby 账户的人（embyid 非空），选 2 发给 emby 表里所有人；「共计 N 次」等于实际收件人数。
走真实的 get_all_emby 查询（SQLite），只把 ask_return / 消息对象换成假的。
"""
from types import SimpleNamespace

import pytest

import bot
from conftest import add_user, run

bot.bot_photo = "photo"
bot.sakura_b = "币"

from bot.modules.commands import renewall  # noqa: E402

WITH_ACCOUNT = {101, 102, 103}
WITHOUT_ACCOUNT = {201, 202}
EMPTY_EMBYID = 301  # embyid 存成空串的脏数据，也算没账户


class Announcement:
    def __init__(self):
        self.text = "公告内容"
        self.targets = []

    async def copy(self, chat_id):
        self.targets.append(chat_id)


class Reply:
    def __init__(self, world):
        self.world = world

    async def edit(self, text):
        self.world.final = text


class AdminMsg:
    def __init__(self, world):
        self.world = world
        self.from_user = SimpleNamespace(id=9, first_name="admin")

    async def delete(self):
        pass

    async def reply(self, text):
        self.world.replies.append(text)
        return Reply(self.world)


@pytest.fixture
def users(db):
    for tg in WITH_ACCOUNT:
        add_user(tg, embyid=f"emby-{tg}", lv="b")
    for tg in WITHOUT_ACCOUNT:
        add_user(tg)
    add_user(EMPTY_EMBYID, embyid="")


def _call(monkeypatch, choice):
    world = SimpleNamespace(replies=[], final=None)
    ann = Announcement()
    answers = iter([ann, SimpleNamespace(text=choice)])

    async def fake_ask(update, text, timer=120, button=None):
        return next(answers)

    monkeypatch.setattr(renewall, "ask_return", fake_ask)
    run(renewall.call_all(None, AdminMsg(world)))
    return ann.targets, world


def test_option1_only_users_with_account(users, monkeypatch):
    targets, world = _call(monkeypatch, "1")
    assert sorted(targets) == sorted(WITH_ACCOUNT)
    assert f"共计：{len(WITH_ACCOUNT)} 次" in world.final


def test_option2_everyone(users, monkeypatch):
    targets, world = _call(monkeypatch, "2")
    everyone = WITH_ACCOUNT | WITHOUT_ACCOUNT | {EMPTY_EMBYID}
    assert sorted(targets) == sorted(everyone)
    assert f"共计：{len(everyone)} 次" in world.final


def test_cancel_sends_nothing(users, monkeypatch):
    targets, world = _call(monkeypatch, "/cancel")
    assert targets == []
    assert world.replies == ["好的,您已取消操作."]
