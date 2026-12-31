"""手工调整与付费续期、到期任务同时运行。"""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from bot.sql_helper import sql_emby2 as unbound
from bot.sql_helper.sql_emby import Emby, sql_update_emby
from conftest import add_user, get_user, run
from test_cleanup import jobs


@pytest.fixture
def renew(jobs):
    mod = jobs.load("modules/commands/renew")
    mod.deleteMessage = mod.sendMessage = AsyncMock()
    reply = NS(edit=AsyncMock())
    msg = NS(sender_chat=None, from_user=NS(id=1, first_name="owner"),
             reply_to_message=NS(from_user=NS(id=10)), command=["renew", "7"],
             reply=AsyncMock(return_value=reply))
    return NS(mod=mod, msg=msg, reply=reply, ex=datetime.now().replace(microsecond=0) + timedelta(days=10))


def test_reply_adds_to_concurrent_renewal(renew):
    add_user(10, "m10", "b", renew.ex)

    async def reply(*args):
        sql_update_emby(Emby.tg == 10, ex=renew.ex + timedelta(days=30))
        return renew.reply

    renew.msg.reply.side_effect = reply
    run(renew.mod.renew_user(None, renew.msg))
    assert get_user(10).ex == renew.ex + timedelta(days=37)


def test_reply_targets_telegram_id_only(renew):
    add_user(2, "m2", "b", renew.ex)
    sql_update_emby(Emby.tg == 2, name="10")
    add_user(10, "m10", "a", renew.ex)
    run(renew.mod.renew_user(None, renew.msg))
    assert get_user(2).ex == renew.ex
    assert get_user(10).ex == renew.ex + timedelta(days=7) and get_user(10).lv == "a"


def test_explicit_renew_matches_entire_name_not_numeric_prefix(renew):
    add_user(10, "m10", "b", renew.ex)
    add_user(11, "m11", "b", renew.ex)
    assert sql_update_emby(Emby.tg == 11, name="10movie")
    renew.msg.reply_to_message = None
    renew.msg.command = ["renew", "10movie", "7"]
    run(renew.mod.renew_user(None, renew.msg))
    assert get_user(10).ex == renew.ex
    assert get_user(11).ex == renew.ex + timedelta(days=7)


def test_manual_reduction_never_disables_shared_account(renew):
    add_user(10, "shared", "b", renew.ex)
    add_user(11, "shared", "a", renew.ex)
    renew.msg.command = ["renew", "-20"]
    run(renew.mod.renew_user(None, renew.msg))
    renew.mod.emby.emby_change_policy.assert_not_awaited()
    assert get_user(10).ex == renew.ex


@pytest.mark.parametrize("failure", ["media", "db", "replaced"])
def test_failed_adjustment_does_not_claim_success(renew, failure):
    add_user(10, "m10", "b", renew.ex)
    if failure == "media":
        renew.mod.emby.emby_change_policy.return_value = False
    elif failure == "db":
        renew.mod.sql_update_emby = Mock(return_value=False)
    else:
        async def replace(*args):
            sql_update_emby(Emby.tg == 10, embyid="other")
            return renew.reply
        renew.msg.reply.side_effect = replace
    run(renew.mod.renew_user(None, renew.msg))
    assert get_user(10).ex == renew.ex
    assert "已调整" not in renew.reply.edit.await_args.args[0]
    if failure == "replaced":
        renew.mod.emby.emby_change_policy.assert_not_awaited()


def test_unbound_renewal_reenables_future_expiry_checks(renew):
    unbound.sql_add_emby2("m2", "second", datetime.now(), datetime.now() - timedelta(days=1),
                          lv="c", expired=1)
    renew.msg.reply_to_message = None
    renew.msg.command = ["renew", "second", "7"]
    run(renew.mod.renew_user(None, renew.msg))
    row = unbound.sql_get_emby2("second")
    assert row.lv == "b" and row.expired == 0 and row.ex > datetime.now()


def test_concurrent_adjustments_both_count(renew):
    add_user(10, "m10", "b", renew.ex)

    async def policy(**kwargs):
        await asyncio.sleep(0)
        return True

    async def both():
        await asyncio.gather(*(renew.mod.renew_user(None, renew.msg) for _ in range(2)))

    renew.mod.emby.emby_change_policy.side_effect = policy
    run(both())
    assert get_user(10).ex == renew.ex + timedelta(days=14)
