"""管理命令使用回复对象，旧面板只操作展示时的账号。"""
import asyncio
import importlib.util
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

import bot
from bot.sql_helper import sql_emby2
from bot.sql_helper.sql_emby import Emby, sql_update_emby
from conftest import ROOT, add_user, get_user, run
from test_callback_ids import env, UUID, OTHER_UUID, USER, OTHER, OWNER


@pytest.fixture
def panel(env, monkeypatch):
    def load(name):
        spec = importlib.util.spec_from_file_location(name, ROOT / "bot/modules" / (name + ".py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.tem_deluser = Mock()
        module.editMessage = module.deleteMessage = module.sendMessage = AsyncMock()
        return module

    kk, rm = load("panel/kk"), load("commands/rmemby")
    monkeypatch.setattr(bot.bot, "get_chat", AsyncMock(return_value=NS(first_name="test")), raising=False)
    monkeypatch.setattr(bot.bot, "send_message", AsyncMock(), raising=False)
    env.emby.emby_cust_commit = AsyncMock(return_value=[])
    env.emby.emby_change_policy = AsyncMock(return_value=True)
    env.emby.user = AsyncMock(return_value=(True, {"Policy": {"EnableAllFolders": True}}))
    add_user(OTHER, OTHER_UUID, "b")
    add_user(USER, UUID, "b")
    return NS(kk=kk, rm=rm, env=env, media=env.emby, owner=NS(id=OWNER, first_name="test"), load=load)


def button(panel, prefix):
    _, keyboard = run(panel.env.fb.cr_kk_ikb(USER, "test"))
    data = next(b.callback_data for row in keyboard.inline_keyboard for b in row if b.callback_data.startswith(prefix))
    assert len(data.encode()) <= 64
    return NS(from_user=panel.owner, answer=AsyncMock(), data=data)


def test_remove_reply_uses_telegram_id_only(panel):
    assert sql_update_emby(Emby.tg == OTHER, name=str(USER))
    msg = NS(reply=AsyncMock(), sender_chat=None, from_user=panel.owner,
             reply_to_message=NS(from_user=NS(id=USER)))
    run(panel.rm.rmemby_user(None, msg))
    assert panel.media.deleted == [UUID]
    assert get_user(OTHER).embyid == OTHER_UUID
    panel.rm.tem_deluser.assert_called_once()


@pytest.mark.parametrize("action,column", [("coins_user", "iv"), ("score_user", "us")])
def test_balance_adjustment_reads_the_reply_targets_own_balance(panel, action, column):
    mod = panel.load("commands/score_coins")
    assert sql_update_emby(Emby.tg == OTHER, name=str(USER), iv=100, us=100)
    msg = NS(delete=AsyncMock(), command=["adjust", "5"], sender_chat=None, from_user=panel.owner,
             reply_to_message=NS(from_user=NS(id=USER, first_name="test")))
    run(getattr(mod, action)(None, msg))
    assert getattr(get_user(USER), column) == 5


def test_only_remove_record_reply_does_not_touch_unbound_account(panel):
    from datetime import datetime
    sql_emby2.sql_add_emby2("separate", str(USER), datetime.now(), datetime.now())
    msg = NS(sender_chat=None, from_user=panel.owner, reply_to_message=NS(from_user=NS(id=USER)))
    run(panel.rm.only_rm_record(None, msg))
    assert get_user(USER) is None
    assert sql_emby2.sql_get_emby2("separate")


def test_only_remove_record_explicit_id_keeps_unbound_namesake(panel):
    from datetime import datetime
    assert sql_emby2.sql_add_emby2("separate", str(USER), datetime.now(), datetime.now())
    msg = NS(sender_chat=None, from_user=panel.owner, reply_to_message=None,
             command=["only_rm_record", str(USER)])
    run(panel.rm.only_rm_record(None, msg))
    assert get_user(USER) is None
    assert sql_emby2.sql_get_emby2("separate")


@pytest.mark.parametrize("disconnect", [True, False])
def test_only_remove_record_unbound_requires_confirmed_missing_tg(panel, disconnect, monkeypatch):
    from datetime import datetime
    assert sql_emby2.sql_add_emby2("separate", "42", datetime.now(), datetime.now())
    if disconnect:
        monkeypatch.setattr(panel.rm, "sql_get_emby_by_tg", Mock(side_effect=ConnectionError()))
    msg = NS(sender_chat=None, from_user=panel.owner, reply_to_message=None,
             command=["only_rm_record", "42"])
    run(panel.rm.only_rm_record(None, msg))
    assert bool(sql_emby2.sql_get_emby2("separate")) is disconnect


@pytest.mark.parametrize("command", ["only_rm_record", "rmemby"])
def test_numeric_prefix_is_not_a_telegram_id(panel, command):
    msg = NS(reply=AsyncMock(), sender_chat=None, from_user=panel.owner, reply_to_message=None,
             command=[command, f"{USER}movie"])
    action = panel.rm.rmemby_user if command == "rmemby" else panel.rm.only_rm_record
    run(action(None, msg))
    assert panel.media.deleted == []
    assert get_user(USER).embyid == UUID


def test_rebind_uses_source_telegram_id_even_with_numeric_namesake(panel):
    from conftest import add_user
    assert sql_update_emby(Emby.tg == OTHER, name=str(USER))
    add_user(42)
    call = NS(from_user=panel.owner, data=f"changetg_42_{USER}", message=NS(id=123))
    run(panel.env.mp.change_tg(None, call))
    assert get_user(42).embyid == UUID
    assert get_user(OTHER).embyid == OTHER_UUID


def test_explicit_delete_does_not_guess_between_id_and_name(panel):
    assert sql_update_emby(Emby.tg == OTHER, name=str(USER))
    msg = NS(reply=AsyncMock(), sender_chat=None, from_user=panel.owner, reply_to_message=None,
             command=["rmemby", str(USER)])
    run(panel.rm.rmemby_user(None, msg))
    assert panel.media.deleted == []


def test_info_reply_uses_telegram_id_only(panel):
    assert sql_update_emby(Emby.tg == OTHER, name=str(USER))
    panel.env.cr.sendPhoto = AsyncMock()
    msg = NS(delete=AsyncMock(), reply_to_message=NS(from_user=NS(id=USER)))
    run(panel.env.cr.uun_info(None, msg))
    assert get_user(USER).name in panel.env.cr.sendPhoto.await_args.kwargs["caption"]


def test_kk_controls_cannot_trigger_legacy_handlers_after_rollback(panel):
    from pyrogram.types import CallbackQuery, User
    panel.env.fb.extra_emby_libs = ["lib"]
    _, kb = run(panel.env.fb.cr_kk_ikb(USER, "test"))
    data = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
    # 旧版正则是子串匹配，而且只读取第一个连字符后的 TG 号，忽略了绑定标记。
    legacy = ("closeemby", "user_ban", "embyextralib_block", "embyextralib_unblock")
    assert not any(action in value for value in data for action in legacy)
    for prefix, fn in (("kkdel", panel.kk.close_emby), ("kkban", panel.kk.kk_user_ban),
                       ("kkliboff", panel.kk.user_embyextralib_block)):
        value = next(v for v in data if v.startswith(prefix))
        query = CallbackQuery(client=bot.bot, id="1", from_user=User(id=OWNER), chat_instance="1", data=value)
        handler_filter = next(flt for kind, flt, handler in bot.bot.handlers if handler is fn)
        assert run(handler_filter(bot.bot, query))


def test_kk_legacy_delete_requires_fresh_panel(panel):
    call = NS(from_user=panel.owner, answer=AsyncMock(), data=f"closeemby-{USER}")
    run(panel.kk.close_emby(None, call))
    assert not panel.media.deleted
    assert get_user(USER).embyid == UUID


@pytest.mark.parametrize("action", ["kkdel", "kkban", "kkliboff"])
def test_kk_panel_rejects_replaced_binding(panel, action):
    panel.env.fb.extra_emby_libs = ["lib"]
    call = button(panel, action)
    assert sql_update_emby(Emby.tg == USER, embyid=OTHER_UUID)
    handler = {"kkdel": panel.kk.close_emby, "kkban": panel.kk.kk_user_ban,
               "kkliboff": panel.kk.user_embyextralib_block}[action]
    run(handler(None, call))
    panel.media.emby_change_policy.assert_not_awaited()
    assert not panel.media.deleted and not panel.media.hidden


def test_repeat_ban_click_never_toggles_back(panel):
    call = button(panel, "kkban")

    async def both():
        await asyncio.gather(panel.kk.kk_user_ban(None, call), panel.kk.kk_user_ban(None, call))

    run(both())
    assert get_user(USER).lv == "c"
    panel.media.emby_change_policy.assert_awaited_once_with(emby_id=UUID, disable=True)


def test_kk_failed_database_cleanup_does_not_release_slot(panel):
    call = button(panel, "kkdel")
    panel.kk.sql_update_emby = Mock(return_value=False)
    run(panel.kk.close_emby(None, call))
    assert panel.media.deleted == [UUID]
    panel.kk.tem_deluser.assert_not_called()


@pytest.mark.parametrize("failure", ["before", "after", "unknown"])
def test_unbound_creation_confirms_database_write_before_reporting_success(panel, monkeypatch, failure):
    from datetime import datetime
    from bot.sql_helper import Session
    original = Session.class_.commit

    def disconnect(session):
        if failure != "before":
            original(session)
        if failure == "unknown":
            monkeypatch.setattr(Session.class_, "get", Mock(side_effect=ConnectionError))
        raise ConnectionError

    panel.media.emby_create = AsyncMock(return_value=("new", "", datetime.now()))
    panel.media.emby_del = AsyncMock(return_value=True)
    msg = NS(from_user=panel.owner, command=["ucr", "test", "7"], reply=AsyncMock())
    monkeypatch.setattr(Session.class_, "commit", disconnect)
    run(panel.env.cr.login_account(None, msg))
    message = msg.reply.return_value.edit.await_args.args[0]
    assert ("成功创建" in message) == (failure == "after")
    if failure == "before":
        panel.media.emby_del.assert_awaited_once_with(emby_id="new")
    else:
        panel.media.emby_del.assert_not_awaited()


def test_urm_numeric_name_does_not_delete_same_number_telegram_user(panel):
    assert sql_update_emby(Emby.tg == USER, name=str(OTHER))
    msg = NS(reply=AsyncMock(), command=["urm", str(OTHER)], from_user=panel.owner)
    run(panel.env.cr.urm_user(None, msg))
    assert panel.media.deleted == [UUID]
    assert get_user(OTHER).embyid == OTHER_UUID
    assert get_user(USER).embyid is None


@pytest.mark.parametrize("action", ["kkdel", "kkban", "kkliboff", "rmemby", "urm", "self"])
def test_duplicate_media_binding_protects_other_account(panel, action):
    from test_callback_ids import _verify_delme, click
    assert sql_update_emby(Emby.tg == OTHER, embyid=UUID)
    if action == "self":
        assert sql_update_emby(Emby.tg == USER, pwd2="1234")
        _verify_delme(panel.env, USER)
        click(panel.env, USER, "delemby")
    elif action.startswith("kk"):
        panel.env.fb.extra_emby_libs = ["lib"]
        handler = {"kkdel": panel.kk.close_emby, "kkban": panel.kk.kk_user_ban,
                   "kkliboff": panel.kk.user_embyextralib_block}[action]
        run(handler(None, button(panel, action)))
    else:
        msg = NS(reply=AsyncMock(), command=[action, get_user(USER).name], from_user=panel.owner,
                 sender_chat=None, reply_to_message=None)
        handler = panel.env.cr.urm_user if action == "urm" else panel.rm.rmemby_user
        run(handler(None, msg))
    assert panel.media.deleted == [] and not panel.media.hidden
    panel.media.emby_change_policy.assert_not_awaited()
    assert get_user(OTHER).embyid == get_user(USER).embyid == UUID


def _info_button(panel, action):
    panel.env.cr.callAnswer = AsyncMock()
    return NS(data=f"uinfo_{action}-{UUID}", from_user=panel.owner,
              message=NS(edit_reply_markup=AsyncMock(), edit_caption=AsyncMock()))


@pytest.mark.parametrize("action", ["disable", "enable", "delete_confirm"])
def test_uinfo_database_failure_is_reported(panel, action):
    call = _info_button(panel, action)
    if action == "enable":
        assert sql_update_emby(Emby.tg == USER, lv="c")
    panel.env.cr.sql_update_emby = Mock(return_value=False)
    run(getattr(panel.env.cr, f"uinfo_{action}_cb")(None, call))
    assert "数据库" in panel.env.cr.callAnswer.await_args.args[1]
    call.message.edit_caption.assert_not_awaited()


def test_uinfo_ignores_same_name_after_binding_is_removed(panel):
    assert sql_update_emby(Emby.tg == OTHER, name=UUID)
    assert sql_update_emby(Emby.tg == USER, embyid=None)
    call = _info_button(panel, "delete_confirm")
    run(panel.env.cr.uinfo_delete_confirm_cb(None, call))
    assert panel.media.deleted == []


def test_uinfo_concurrent_deletions_run_once(panel):
    call = _info_button(panel, "delete_confirm")

    async def slow_delete(emby_id):
        await asyncio.sleep(0)
        return True

    panel.media.emby_del = AsyncMock(side_effect=slow_delete)

    async def both():
        await asyncio.gather(*(panel.env.cr.uinfo_delete_confirm_cb(None, call) for _ in range(2)))

    run(both())
    panel.media.emby_del.assert_awaited_once_with(emby_id=UUID)


def test_uinfo_unbound_account_with_same_id_as_bound_name(panel):
    from datetime import datetime
    unbound_id = "unbound"
    assert sql_update_emby(Emby.tg == USER, name=unbound_id)
    assert sql_emby2.sql_add_emby2(unbound_id, "elsewhere", datetime.now(), datetime.now())
    call = _info_button(panel, "disable")
    call.data = f"uinfo_disable-{unbound_id}"
    run(panel.env.cr.uinfo_disable_cb(None, call))
    assert sql_emby2.sql_get_emby2(unbound_id).lv == "c"
    assert get_user(USER).lv == "b"


def test_urm_duplicate_media_names_do_not_choose_arbitrarily(panel):
    from datetime import datetime
    name = get_user(USER).name
    assert sql_emby2.sql_add_emby2("unbound", name, datetime.now(), datetime.now())
    msg = NS(reply=AsyncMock(), command=["urm", name], from_user=panel.owner)
    run(panel.env.cr.urm_user(None, msg))
    assert panel.media.deleted == []


@pytest.mark.parametrize("by_name", [True, False])
@pytest.mark.parametrize("action", ["pro_user", "rev_user"])
def test_whitelist_action_waits_for_expiry_and_checks_binding(panel, monkeypatch, by_name, action):
    import sys
    from bot.func_helper.concurrency import get_user_lock
    monkeypatch.setitem(sys.modules, "bot.scheduler.bot_commands", NS(BotCommands=None))
    mod = panel.load("commands/pro_rev")
    mod.deleteMessage = AsyncMock()
    mod.Yulv = NS(load_yulv=lambda: NS(wh_msg=["test"]))
    if action == "rev_user":
        assert sql_update_emby(Emby.tg == USER, lv="a")
    msg = NS(text="/cmd " + get_user(USER).name, from_user=panel.owner, sender_chat=None,
             reply_to_message=None if by_name else NS(from_user=NS(id=USER)))

    async def during_delete():
        async with get_user_lock(USER):
            task = asyncio.create_task(getattr(mod, action)(None, msg))
            await asyncio.sleep(0)
            assert sql_update_emby(Emby.tg == USER, lv="d", name=None, embyid=None)
        await task

    run(during_delete())
    assert get_user(USER).lv == "d"
    assert "白名单." not in mod.sendMessage.await_args.args[1]


@pytest.mark.parametrize("unbound", [True, False])
def test_whitelist_by_name_preserves_normal_grant_and_revoke(panel, monkeypatch, unbound):
    import sys
    from datetime import datetime
    monkeypatch.setitem(sys.modules, "bot.scheduler.bot_commands", NS(BotCommands=None))
    mod = panel.load("commands/pro_rev")
    mod.Yulv = NS(load_yulv=lambda: NS(wh_msg=["test"]))
    name = get_user(USER).name
    if unbound:
        name = "unbound"
        assert sql_emby2.sql_add_emby2("extra", name, datetime.now(), datetime.now())
    msg = NS(text="/cmd " + name, from_user=panel.owner, sender_chat=None, reply_to_message=None)
    for handler, lv in ((mod.pro_user, "a"), (mod.rev_user, "b")):
        run(handler(None, msg))
        current = sql_emby2.sql_get_emby2(name) if unbound else get_user(USER)
        assert current.lv == lv
