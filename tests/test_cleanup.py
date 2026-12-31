"""真实 SQLite 表，模拟数据库查询中断和媒体服响应，不启动调度器。"""
import importlib.util
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event

import bot
from bot.sql_helper import Session, engine, sql_emby2, sql_xserver as xs
from bot.sql_helper.sql_partition import PartitionGrant
from conftest import ROOT, add_user, run


@pytest.fixture
def jobs(monkeypatch, db):
    media = NS(emby_del=AsyncMock(return_value=True), emby_change_policy=AsyncMock(return_value=True),
               x_delete=AsyncMock(return_value=True), hide_folders_by_names=AsyncMock(return_value=True))
    monkeypatch.setitem(sys.modules, "bot.func_helper.emby", NS(emby=media))
    monkeypatch.setitem(sys.modules, "bot.func_helper.xserver", NS(
        enabled_servers=lambda: [NS(id="s", name="test")], get_service=lambda sid: media,
        notify_xserver_deleted=AsyncMock()))
    monkeypatch.setattr(bot, "schedall", NS(xserver_check_ex=False), raising=False)
    monkeypatch.setattr(bot, "partition_libs", {"p": ["lib"]}, raising=False)
    for key in ("bot_photo", "bot_name", "ranks", "sakura_b"):
        monkeypatch.setattr(bot, key, None, raising=False)
    monkeypatch.setattr(bot.bot, "send_message", AsyncMock(), raising=False)
    monkeypatch.setattr(bot.bot, "handlers", [])

    def load(path):
        spec = importlib.util.spec_from_file_location(path, ROOT / "bot" / (path + ".py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    return NS(media=media, load=load)


@pytest.fixture
def disconnect():
    def fail_main_read(conn, cursor, statement, *args):
        if "FROM emby " in statement.replace("\n", " "):
            raise ConnectionError("db offline")

    event.listen(engine, "before_cursor_execute", fail_main_read)
    yield
    event.remove(engine, "before_cursor_execute", fail_main_read)


def test_cascade_db_disconnect_keeps_account_and_slot(jobs, disconnect):
    add_user(10, "main", "b")
    xs.xquota_ensure("s", 2)
    assert xs.xquota_take("s")
    assert xs.xacc_add("s", 10, "ext", "x", None, None, datetime.now() + timedelta(days=2))
    run(jobs.load("scheduler/xserver_ex").check_xserver_expired())
    jobs.media.x_delete.assert_not_awaited()
    assert xs.xacc_get("s", 10).embyid == "ext"
    assert xs.xquota_get("s").used == 1


def test_cascade_confirmed_missing_still_deletes(jobs):
    assert xs.xacc_add("s", 10, "ext", "x", None, None, datetime.now() + timedelta(days=2))
    run(jobs.load("scheduler/xserver_ex").check_xserver_expired())
    jobs.media.x_delete.assert_awaited_once_with("ext")
    assert xs.xacc_get("s", 10) is None


@pytest.mark.parametrize("failure", ["db", "media"])
def test_partition_failure_retries_next_run(jobs, failure, request):
    add_user(10, "main", "b")
    if failure == "db":
        request.getfixturevalue("disconnect")
    else:
        jobs.media.hide_folders_by_names.return_value = False
    with Session.begin() as session:
        session.add(PartitionGrant(tg=10, partition="p", expires_at=datetime.now() - timedelta(days=1)))
    run(jobs.load("scheduler/partition_access").check_partition_access())
    with Session() as session:
        assert session.query(PartitionGrant).one().status == "active"
    bot.bot.send_message.assert_not_awaited()


@pytest.fixture
def sync(jobs):
    mod = jobs.load("modules/commands/syncs")
    mod.deleteMessage = mod.sendPhoto = mod.sendMessage = AsyncMock()
    mod.emby.users = AsyncMock(return_value=(True, [
        {"Id": "main", "Name": "x", "Policy": {"IsAdministrator": False}}]))
    return mod


def command(name):
    return NS(command=[name, "true"], sender_chat=None, from_user=NS(first_name="op"),
              chat=NS(id=-1001, ban_member=AsyncMock()))


def test_syncunbound_disconnect_skips_remote_delete(sync, disconnect):
    add_user(10, "main", "b")
    run(sync.sync_emby_unbound(None, command("syncunbound")))
    sync.emby.emby_del.assert_not_awaited()


def test_kick_disconnect_keeps_group_members(sync, disconnect, monkeypatch):
    async def members(chat_id):
        yield NS(user=NS(id=10))

    add_user(10, "main", "b")
    monkeypatch.setattr(bot.bot, "get_chat_members", members, raising=False)
    msg = command("kick_not_emby")
    run(sync.kick_not_emby(None, msg))
    msg.chat.ban_member.assert_not_awaited()
