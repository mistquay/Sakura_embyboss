"""积分商店的确认窗口以及数据库、媒体服故障。"""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event

from bot.sql_helper import Session, engine
from bot.sql_helper.sql_code import Code
from bot.sql_helper.sql_emby import Emby, sql_update_emby
from conftest import add_user, get_user, run
from test_callback_ids import env


@pytest.mark.parametrize("method", ["code", "link"])
@pytest.mark.parametrize("kind", ["Register", "Renew", "Whitelist"])
def test_long_logo_code_fits_mysql_and_matches_notice(env, monkeypatch, method, kind):
    from bot.payments import group_notice

    logo = "花" * 35
    monkeypatch.setattr(env.mp.ranks, "logo", logo)
    if kind == "Whitelist":
        result = run(env.ap.wl_link_one(10, 1, method))
    else:
        issue = env.ap.cr_link_one if kind == "Register" else env.ap.rn_link_one
        result = run(issue(10, 30, 1, 30, method))
    assert result
    code = result.strip().split("?start=")[-1].strip("`")
    assert len(code) == Code.code.type.length
    prefix, random_part = code.rsplit("_", 1)
    assert prefix.endswith("-" + kind) and len(random_part) == 10
    assert logo.startswith(code.split("-")[0])
    with Session() as session:
        assert session.get(Code, code).us == (0 if kind == "Whitelist" else 30)
    if kind != "Whitelist":
        notice = group_notice.register_code if kind == "Register" else group_notice.renew_code
        assert notice(logo, 30).startswith(prefix + "_")


@pytest.fixture
def store(env, monkeypatch):
    mp = env.mp
    mp._open = NS(invite=True, invite_cost=100, invite_lv="d", whitelist=True,
                  whitelist_cost=100, exchange_cost=100)
    mp.schedall.low_activity = True
    mp.do_store = AsyncMock()
    mp.sendMessage = AsyncMock()
    mp.emby.emby_change_policy = AsyncMock(return_value=True)
    mp.Yulv = NS(load_yulv=lambda: NS(wh_msg=["test"]))
    monkeypatch.setitem(mp.cr_link_one.__globals__, "pwd_create", AsyncMock(return_value="fixture"))
    call = NS(from_user=NS(id=10, first_name="test"), message=NS(edit=AsyncMock()))
    add_user(10, "m10", "b")
    assert sql_update_emby(Emby.tg == 10, iv=150)
    return NS(mp=mp, call=call, ui=env.ui)


def test_code_insert_failure_does_not_charge(store):
    def disconnect(conn, cursor, statement, *args):
        if statement.startswith("INSERT") and "Rcode" in statement:
            raise ConnectionError

    store.ui.listen_text = "mon 1 code"
    event.listen(engine, "before_cursor_execute", disconnect)
    try:
        run(store.mp.do_store_invite(None, store.call))
    finally:
        event.remove(engine, "before_cursor_execute", disconnect)
    assert get_user(10).iv == 150


@pytest.mark.parametrize("balance", [20, 220])
def test_invite_spends_current_balance(store, balance):
    async def reply(*args):
        sql_update_emby(Emby.tg == 10, iv=balance)
        return NS(text="mon 1 code", delete=AsyncMock(), from_user=store.call.from_user)

    store.mp.callListen = reply
    run(store.mp.do_store_invite(None, store.call))
    assert get_user(10).iv == (balance if balance < 100 else balance - 100)
    with Session() as session:
        assert session.query(Code).count() == int(balance >= 100)


@pytest.mark.parametrize("mode", ["offline", "cancel", "replaced", "ok"])
def test_reborn_checks_confirmation_binding_and_policy(store, mode):
    mp = store.mp
    sql_update_emby(Emby.tg == 10, lv="c")
    mp.emby.emby_change_policy.return_value = mode != "offline"

    async def reply(*args, **kwargs):
        if mode == "replaced":
            sql_update_emby(Emby.tg == 10, embyid="other")
        return NS(text="其它消息" if mode == "cancel" else "/ok", delete=AsyncMock())

    mp.callListen = reply
    run(mp.do_store_reborn(None, store.call))
    user = get_user(10)
    assert (user.iv, user.lv) == ((50, "b") if mode == "ok" else (150, "c"))
    if mode in ("cancel", "replaced"):
        mp.emby.emby_change_policy.assert_not_awaited()


@pytest.mark.parametrize("change", ["spent", "replaced", "committed", "ambiguous"])
def test_reborn_rechecks_failed_debit_before_restoring_freeze(store, change, monkeypatch):
    mp = store.mp
    assert sql_update_emby(Emby.tg == 10, lv="c")
    mp.callListen = AsyncMock(return_value=NS(text="/ok", delete=AsyncMock()))
    policies = []

    async def restore(emby_id, disable=False):
        policies.append((emby_id, disable))
        if not disable and change == "ambiguous":
            add_user(11, "m10", "a")
        if not disable and change in ("spent", "ambiguous"):
            assert sql_update_emby(Emby.tg == 10, iv=5)
        if not disable and change == "replaced":
            assert sql_update_emby(Emby.tg == 10, embyid="next")
        return True

    if change == "committed":
        debit = mp.sql_exchange_level

        def lost_reply(*args):
            assert debit(*args)
            return False

        monkeypatch.setattr(mp, "sql_exchange_level", lost_reply)
    mp.emby.emby_change_policy.side_effect = restore
    run(mp.do_store_reborn(None, store.call))
    assert policies == [("m10", False)] + ([("m10", True)] if change == "spent" else [])
    user = get_user(10)
    assert (user.lv, user.iv) == {"spent": ("c", 5), "ambiguous": ("c", 5), "replaced": ("c", 150),
                                  "committed": ("b", 50)}[change]


def test_concurrent_whitelist_exchange_notifies_once(store):
    async def yield_answer(*args):
        await asyncio.sleep(0)

    async def both():
        await asyncio.gather(*(store.mp.do_store_whitelist(None, store.call) for _ in range(2)))

    store.mp.callAnswer = yield_answer
    run(both())
    assert get_user(10).lv == "a" and get_user(10).iv == 50
    store.call.message.edit.assert_awaited_once()
    assert "今日晋升，SAKURA白名单" in store.call.message.edit.await_args.args[0]
    store.call.message.edit.return_value.forward.assert_awaited_once()


def test_whitelist_database_failure_never_announces_success(store):
    def disconnect(conn, cursor, statement, *args):
        if statement.startswith("UPDATE emby"):
            raise ConnectionError

    event.listen(engine, "before_cursor_execute", disconnect)
    try:
        run(store.mp.do_store_whitelist(None, store.call))
    finally:
        event.remove(engine, "before_cursor_execute", disconnect)
    assert get_user(10).lv == "b" and get_user(10).iv == 150
    store.call.message.edit.assert_not_awaited()
