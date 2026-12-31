"""
/callall 一键公告：选 1 只发给有 Emby 账户的人（embyid 非空），选 2 发给 emby 表里所有人；
完成消息分开统计成功 / 失败；FloodWait 等待后继续发；其他回复给提示不报错。
走真实的 get_all_emby 查询（SQLite），只把 ask_return / 消息对象换成假的。
另外守住同类 bug：get_all_emby 的条件里不能出现 Python 的 `is (not) None`（恒为 True / False，等于不过滤）。
"""
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from pyrogram.errors import FloodWait

import bot
from bot.sql_helper import sql_favorites  # noqa: F401  建库前注册同步收藏所需的表
from conftest import add_user, run

bot.bot_photo = "photo"
bot.sakura_b = "币"

from bot.modules.commands import renewall  # noqa: E402

WITH_ACCOUNT = {101, 102, 103}
WITHOUT_ACCOUNT = {201, 202}
EMPTY_EMBYID = 301  # embyid 存成空串的脏数据，也算没账户
EVERYONE = WITH_ACCOUNT | WITHOUT_ACCOUNT | {EMPTY_EMBYID}


class Announcement:
    def __init__(self, fail=(), flood=None):
        self.text = "公告内容"
        self.targets = []          # 成功收到的人
        self.attempts = []         # 每次尝试
        self.fail = set(fail)      # 这些人发送报错（拉黑了 Bot 等）
        self.flood = dict(flood or {})  # tg -> 还要抛几次 FloodWait

    async def copy(self, chat_id):
        self.attempts.append(chat_id)
        if self.flood.get(chat_id, 0) > 0:
            self.flood[chat_id] -= 1
            raise FloodWait(value=3)
        if chat_id in self.fail:
            raise RuntimeError("USER_IS_BLOCKED")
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


@pytest.fixture
def sleeps(monkeypatch):
    calls = []

    async def fake_sleep(sec):
        calls.append(sec)

    monkeypatch.setattr(renewall.asyncio, "sleep", fake_sleep)
    return calls


def _call(monkeypatch, choice, ann=None):
    world = SimpleNamespace(replies=[], final=None)
    ann = ann or Announcement()
    answers = iter([ann, SimpleNamespace(text=choice)])

    async def fake_ask(update, text, timer=120, button=None):
        return next(answers)

    monkeypatch.setattr(renewall, "ask_return", fake_ask)
    run(renewall.call_all(None, AdminMsg(world)))
    return ann, world


def test_option1_only_users_with_account(users, monkeypatch):
    ann, world = _call(monkeypatch, "1")
    assert sorted(ann.targets) == sorted(WITH_ACCOUNT)
    assert f"成功：{len(WITH_ACCOUNT)} 人" in world.final
    assert "失败：0 人" in world.final


def test_option2_everyone(users, monkeypatch):
    ann, world = _call(monkeypatch, "2")
    assert sorted(ann.targets) == sorted(EVERYONE)
    assert f"成功：{len(EVERYONE)} 人" in world.final


def test_success_and_failure_counted_separately(users, monkeypatch):
    ann, world = _call(monkeypatch, "2", Announcement(fail={201, 102}))
    assert sorted(ann.targets) == sorted(EVERYONE - {201, 102})
    assert f"成功：{len(EVERYONE) - 2} 人" in world.final
    assert "失败：2 人" in world.final


def test_floodwait_waits_and_continues(users, monkeypatch, sleeps):
    ann, world = _call(monkeypatch, "1", Announcement(flood={101: 1}))
    # 101 被限流一次：等待后重发成功，后面的人照常发，不中止
    assert sorted(ann.targets) == sorted(WITH_ACCOUNT)
    assert sleeps == [3]
    assert f"成功：{len(WITH_ACCOUNT)} 人" in world.final


def test_floodwait_forever_skips_that_user_only(users, monkeypatch, sleeps):
    ann, world = _call(monkeypatch, "1", Announcement(flood={101: 99}))
    assert sorted(ann.targets) == sorted(WITH_ACCOUNT - {101})
    assert ann.attempts.count(101) == renewall.CALLALL_FLOODWAIT_RETRIES + 1
    assert "失败：1 人" in world.final


@pytest.mark.parametrize("choice", ["3", "abc", " ", None])
def test_other_reply_gives_hint(users, monkeypatch, choice):
    ann, world = _call(monkeypatch, choice)
    assert ann.attempts == []
    assert world.final is None
    assert len(world.replies) == 1 and "只能回复" in world.replies[0]


def test_choice_with_spaces_accepted(users, monkeypatch):
    ann, _ = _call(monkeypatch, " 1 ")
    assert sorted(ann.targets) == sorted(WITH_ACCOUNT)


def test_cancel_sends_nothing(users, monkeypatch):
    ann, world = _call(monkeypatch, "/cancel")
    assert ann.attempts == []
    assert world.replies == ["好的,您已取消操作."]


def test_emby_has_account_filter(users):
    from bot.sql_helper.sql_emby import Emby, emby_has_account, get_all_emby
    assert sorted(u.tg for u in get_all_emby(emby_has_account())) == sorted(WITH_ACCOUNT)
    # 名字过滤（扫描重名 / 全体封禁解封 / 跑路 用来按名字匹配）
    assert sorted(u.tg for u in get_all_emby(Emby.name.isnot(None))) == sorted(WITH_ACCOUNT)


def test_sync_favorites_only_queries_account_holders(users, monkeypatch):
    import importlib
    import sys
    import types
    # bot/scheduler/__init__.py 会导入全部定时任务（依赖真实配置），这里换成只带 __path__ 的桩包
    pkg = types.ModuleType("bot.scheduler")
    pkg.__path__ = [str(Path(__file__).resolve().parents[1] / "bot" / "scheduler")]
    monkeypatch.setitem(sys.modules, "bot.scheduler", pkg)
    asked = []

    async def fake_fav(emby_id, start_index=None, limit=None):
        asked.append(emby_id)
        return None

    # 真实的 bot.func_helper.emby 要读 Emby 配置，换成只带 get_favorite_items 的桩
    fake_emby_mod = types.ModuleType("bot.func_helper.emby")
    fake_emby_mod.emby = SimpleNamespace(get_favorite_items=fake_fav)
    monkeypatch.setitem(sys.modules, "bot.func_helper.emby", fake_emby_mod)
    monkeypatch.delitem(sys.modules, "bot.scheduler.sync_favorites", raising=False)
    sf = importlib.import_module("bot.scheduler.sync_favorites")
    result = run(sf.sync_favorites())
    assert sorted(asked) == sorted(f"emby-{tg}" for tg in WITH_ACCOUNT)
    assert result == (0, len(WITH_ACCOUNT))


def test_no_python_none_check_in_query_conditions():
    root = Path(__file__).resolve().parents[1] / "bot"
    bad = re.compile(r"get_all_emby2?\([^)]*\bis (not )?None|\b[A-Z]\w*\.\w+ is (not )?None (and|or) [A-Z]\w*\.")
    hits = [f"{p.relative_to(root)}:{i}" for p in root.rglob("*.py")
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
            if bad.search(line) and not line.lstrip().startswith("#")]
    assert hits == []
