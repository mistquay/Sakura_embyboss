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


def test_info_reply_uses_telegram_id_only(panel):
    assert sql_update_emby(Emby.tg == OTHER, name=str(USER))
    panel.env.cr.sendPhoto = AsyncMock()
    msg = NS(delete=AsyncMock(), reply_to_message=NS(from_user=NS(id=USER)))
    run(panel.env.cr.uun_info(None, msg))
    assert get_user(USER).name in panel.env.cr.sendPhoto.await_args.kwargs["caption"]


@pytest.mark.parametrize("action", ["closeemby", "user_ban", "embyextralib_block"])
def test_kk_panel_rejects_replaced_binding(panel, action):
    panel.env.fb.extra_emby_libs = ["lib"]
    call = button(panel, action)
    assert sql_update_emby(Emby.tg == USER, embyid=OTHER_UUID)
    handler = {"closeemby": panel.kk.close_emby, "user_ban": panel.kk.kk_user_ban,
               "embyextralib_block": panel.kk.user_embyextralib_block}[action]
    run(handler(None, call))
    panel.media.emby_change_policy.assert_not_awaited()
    assert not panel.media.deleted and not panel.media.hidden


def test_repeat_ban_click_never_toggles_back(panel):
    call = button(panel, "user_ban")

    async def both():
        await asyncio.gather(panel.kk.kk_user_ban(None, call), panel.kk.kk_user_ban(None, call))

    run(both())
    assert get_user(USER).lv == "c"
    panel.media.emby_change_policy.assert_awaited_once_with(emby_id=UUID, disable=True)


def test_kk_failed_database_cleanup_does_not_release_slot(panel):
    call = button(panel, "closeemby")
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
