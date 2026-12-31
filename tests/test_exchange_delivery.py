"""兑换已经提交时，发码人资料不可用或媒体服中断不能误导领取人。"""
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import bot
from bot.sql_helper import Session
from bot.sql_helper.sql_code import Code
from conftest import add_user, get_user, run
from test_cleanup import jobs


@pytest.fixture
def exchange(jobs, monkeypatch):
    monkeypatch.setitem(sys.modules, "bot.func_helper.fix_bottons", NS(register_code_ikb=None))
    monkeypatch.setattr(bot.bot, "get_chat", AsyncMock(return_value=NS(first_name="issuer")), raising=False)
    mod = jobs.load("modules/commands/exchange")
    mod.ranks = NS(logo="test")
    mod._open = NS(stat=False)
    mod.sendMessage = AsyncMock()
    mod.sendPhoto = AsyncMock()
    mod.msg = NS(from_user=NS(id=10, first_name="test"), chat=NS(id=10))
    return mod


@pytest.mark.parametrize("kind", ["Register", "Renew"])
def test_issuer_lookup_failure_does_not_interrupt_credit_notice(exchange, kind):
    if kind == "Renew":
        add_user(10, "m", "b", datetime.now() + timedelta(days=2))
    else:
        add_user(10)
    code = f"test-{kind}_fixture"
    with Session.begin() as session:
        session.add(Code(code=code, tg=1, us=30))
    bot.bot.get_chat.side_effect = ConnectionError
    run(exchange.rgs_code(None, exchange.msg, code))
    if kind == "Register":
        assert get_user(10).us == 30
        exchange.sendPhoto.assert_awaited_once()
    else:
        assert get_user(10).ex > datetime.now() + timedelta(days=31)
        assert "到期时间" in exchange.sendMessage.await_args_list[0].args[1]


@pytest.mark.parametrize("error", [False, TimeoutError])
def test_failed_policy_restore_never_announces_unban(exchange, error):
    add_user(10, "m", "c", datetime.now() - timedelta(days=1))
    code = "test-Renew_fixture"
    with Session.begin() as session:
        session.add(Code(code=code, tg=1, us=30))
    exchange.emby.emby_change_policy = AsyncMock(return_value=False, side_effect=error or None)
    run(exchange.rgs_code(None, exchange.msg, code))
    first = exchange.sendMessage.await_args_list[0].args[1]
    assert "已解封" not in first and "管理员" in first
    saved = get_user(10).ex
    assert saved > datetime.now() + timedelta(days=29)
    run(exchange.rgs_code(None, exchange.msg, code))
    assert get_user(10).ex == saved
