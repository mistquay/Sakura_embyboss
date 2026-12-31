"""群成员枚举、退群事件和未绑定扫描都使用离线桩。"""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from pyrogram.enums import ChatMemberStatus as Status
from pyrogram.errors import UserNotParticipant

import bot
from conftest import add_user, get_user, run
from test_cleanup import command, jobs, sync


@pytest.fixture
def leave(jobs, monkeypatch):
    monkeypatch.setattr(bot.bot, "on_chat_member_updated", bot.bot.on_message, raising=False)
    monkeypatch.setattr(bot.bot, "ban_chat_member", AsyncMock(), raising=False)
    monkeypatch.setattr(bot._open, "leave_ban", True, raising=False)
    handler = jobs.load("modules/callback/leave_delemby")
    handler.tem_deluser = Mock()
    return handler


def departure(banned=False):
    old = NS(user=NS(id=10, first_name="test"), is_member=False)
    new = NS(status=Status.BANNED, user=old.user) if banned else None
    return NS(old_chat_member=old, new_chat_member=new, chat=NS(id=-1001))


@pytest.mark.parametrize("lv", ["a", "b"])
def test_duplicate_departure_releases_exactly_once(leave, lv):
    add_user(10, "main", lv)

    async def delayed_delete(**kwargs):
        await asyncio.sleep(0)
        return True

    async def events():
        await asyncio.gather(*(leave.leave_del_emby(None, departure(flag)) for flag in (False, True)))

    leave.emby.emby_del.side_effect = delayed_delete
    run(events())
    leave.emby.emby_del.assert_awaited_once_with(emby_id="main")
    leave.tem_deluser.assert_called_once()
    assert not get_user(10).embyid


def test_leave_db_write_failure_does_not_release_slot(leave):
    add_user(10, "main", "b")
    leave.sql_update_emby = Mock(return_value=False)
    run(leave.leave_del_emby(None, departure()))
    leave.tem_deluser.assert_not_called()
    assert "❎" in bot.bot.send_message.await_args.kwargs["text"]


def test_leave_notice_failure_does_not_cancel_existing_ban(leave):
    add_user(10, "main", "b")
    bot.bot.send_message.side_effect = ConnectionError
    run(leave.leave_del_emby(None, departure()))
    bot.bot.ban_chat_member.assert_awaited_once()


@pytest.mark.parametrize("method", ["departure", "sync"])
def test_group_cleanup_never_deletes_another_members_media(leave, sync, monkeypatch, method):
    add_user(10, "shared", "b")
    add_user(11, "shared", "a")
    if method == "departure":
        run(leave.leave_del_emby(None, departure()))
        bot.bot.ban_chat_member.assert_awaited_once()
        leave.tem_deluser.assert_not_called()
    else:
        async def members(chat_id):
            yield NS(user=NS(id=11))

        monkeypatch.setattr(bot.bot, "get_chat_members", members, raising=False)
        monkeypatch.setattr(bot.bot, "get_chat_member", AsyncMock(return_value=NS(status=Status.LEFT)))
        sync.tem_deluser = Mock()
        run(sync.sync_emby_group(None, command("syncgroupm")))
        sync.tem_deluser.assert_not_called()
    leave.emby.emby_del.assert_not_awaited()
    assert get_user(11).embyid == get_user(10).embyid == "shared"


@pytest.mark.parametrize("status", [Status.MEMBER, Status.RESTRICTED, ConnectionError, Status.LEFT,
                                    Status.BANNED, UserNotParticipant])
def test_group_sync_checks_members_omitted_from_list(sync, monkeypatch, status):
    async def members(chat_id):
        yield NS(user=NS(id=11))

    monkeypatch.setattr(bot.bot, "get_chat_members", members, raising=False)
    lookup = AsyncMock(side_effect=status) if isinstance(status, type) else AsyncMock(return_value=NS(status=status))
    monkeypatch.setattr(bot.bot, "get_chat_member", lookup)
    sync.tem_deluser = Mock()
    add_user(10, "main", "b")
    add_user(11, "second", "b")
    add_user(12, "whitelist", "a")
    run(sync.sync_emby_group(None, command("syncgroupm")))
    assert get_user(11).embyid and get_user(12).embyid
    if status in (Status.LEFT, Status.BANNED, UserNotParticipant):
        sync.emby.emby_del.assert_awaited_once_with(emby_id="main")
        sync.tem_deluser.assert_called_once()
        assert get_user(10) is None
    else:
        sync.emby.emby_del.assert_not_awaited()
        sync.tem_deluser.assert_not_called()
        assert get_user(10).embyid == "main"


def test_unbound_requires_explicit_confirmation(sync):
    msg = command("syncunbound")
    msg.command[1] = "false"
    run(sync.sync_emby_unbound(None, msg))
    sync.emby.emby_del.assert_not_awaited()


def test_unbound_never_claims_failed_delete_succeeded(sync):
    sync.emby.emby_del.return_value = False
    run(sync.sync_emby_unbound(None, command("syncunbound")))
    sync.emby.emby_del.assert_awaited_once()
    assert "删除失败" in str(sync.sendMessage.await_args_list)


@pytest.mark.parametrize("entry", [
    {"Id": "main", "Name": "u", "Policy": {"IsAdministrator": None}},
    {"Id": "", "Name": "u", "Policy": {"IsAdministrator": False}},
])
def test_unbound_requires_complete_identity_and_policy(sync, entry):
    sync.emby.users.return_value = True, [entry]
    run(sync.sync_emby_unbound(None, command("syncunbound")))
    sync.emby.emby_del.assert_not_awaited()
