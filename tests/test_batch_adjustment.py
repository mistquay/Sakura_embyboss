"""批量调整遇到并发入账、不可达私聊或非法天数。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from pyrogram.errors import FloodWait
from sqlalchemy import event

import bot
from bot.sql_helper import Session, engine
from bot.sql_helper.sql_emby import Emby
from conftest import add_user, get_user, run
from test_cleanup import jobs
from test_callback_ids import env


@pytest.fixture
def batch(jobs, monkeypatch):
    mod = jobs.load("modules/commands/renewall")
    mod.deleteMessage = AsyncMock()
    mod.sendMessage = AsyncMock()
    monkeypatch.setattr(bot.bot, "send_photo", AsyncMock(), raising=False)
    monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())
    admin = NS(reply=AsyncMock(), from_user=NS(id=1, first_name="admin"),
               sender_chat=None, chat=NS(id=1))
    ex = datetime.now().replace(microsecond=0) + timedelta(days=20)
    add_user(10, "m1", "b", ex)
    add_user(11, "m2", "b", ex)
    add_user(12, "m3", "a", ex)
    return NS(mod=mod, msg=admin, ex=ex)


def _run_with_concurrent_credit(batch, field, changed, handler):
    started = Event()

    def before_update(conn, cursor, statement, *args):
        if "FOR UPDATE" in statement or statement.startswith("UPDATE emby "):
            started.set()

    with Session() as session, ThreadPoolExecutor(max_workers=1) as pool:
        session.query(Emby).filter_by(tg=10).update({field: changed})
        event.listen(engine, "before_cursor_execute", before_update)
        try:
            future = pool.submit(run, handler(None, batch.msg))
            try:
                assert started.wait(timeout=5)
            finally:
                session.commit()
            future.result(timeout=8)
        finally:
            event.remove(engine, "before_cursor_execute", before_update)


@pytest.mark.parametrize("field", ["ex", "iv"])
def test_batch_adjustment_preserves_uncommitted_credit(batch, field):
    if engine.dialect.name != "mysql":
        pytest.skip("需要真正的行锁")
    batch.msg.command = ["renewall", "7"] if field == "ex" else ["coinsall", "7", "b"]
    handler = batch.mod.renew_all if field == "ex" else batch.mod.coins_all
    changed = batch.ex + timedelta(days=30) if field == "ex" else 30
    _run_with_concurrent_credit(batch, field, changed, handler)
    assert getattr(get_user(10), field) == (batch.ex + timedelta(days=37) if field == "ex" else 37)
    assert getattr(get_user(11), field) == (batch.ex + timedelta(days=7) if field == "ex" else 7)
    assert getattr(get_user(12), field) == (batch.ex if field == "ex" else 0)


@pytest.mark.parametrize("field", ["ex", "iv"])
def test_first_notification_failure_does_not_abort_remaining_batch(batch, field):
    batch.msg.command = ["renewall", "7"] if field == "ex" else ["coinsall", "7", "b", "true"]
    handler = batch.mod.renew_all if field == "ex" else batch.mod.coins_all
    bot.bot.send_message.side_effect = [FloodWait(1), ConnectionError(), True]
    run(handler(None, batch.msg))
    assert {c.args[0] for c in bot.bot.send_message.await_args_list} == {10, 11}


@pytest.mark.parametrize("field", ["iv", "us"])
def test_single_adjustment_preserves_uncommitted_credit(batch, env, field):
    if engine.dialect.name != "mysql":
        pytest.skip("需要真正的行锁")
    import importlib.util
    from conftest import ROOT
    spec = importlib.util.spec_from_file_location("score_coins", ROOT / "bot/modules/commands/score_coins.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.sendMessage = AsyncMock()
    batch.msg.reply_to_message = NS(from_user=NS(id=10, first_name="test"))
    batch.msg.command = ["adjust", "7"]
    batch.msg.delete = AsyncMock()
    handler = mod.score_user if field == "us" else mod.coins_user
    _run_with_concurrent_credit(batch, field, 30, handler)
    assert getattr(get_user(10), field) == 37


@pytest.mark.parametrize("days", ["nan", "inf", "1000000000"])
def test_out_of_range_days_reported_before_write(batch, days):
    batch.msg.command = ["renewall", days]
    run(batch.mod.renew_all(None, batch.msg))
    assert get_user(10).ex == batch.ex
    bot.bot.send_message.assert_not_awaited()
    assert batch.msg.reply.called or batch.mod.sendMessage.called
