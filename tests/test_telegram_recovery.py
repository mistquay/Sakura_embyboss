"""Telegram 限流后重发必须保留原目的地、文件名和删除时限。"""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from pyrogram.errors import ListenerStopped

from bot.func_helper import msg_utils as msg
from conftest import run
from test_callback_ids import env


@pytest.fixture
def telegram(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(msg, "sleep", sleep)
    monkeypatch.setattr(msg.asyncio, "sleep", sleep)
    return NS(reply=AsyncMock(), edit=AsyncMock(), reply_document=AsyncMock(),
              delete=AsyncMock(), sleep=sleep)


def test_flood_wait_never_reroutes_group_message_to_private_reply(telegram, monkeypatch):
    sent = object()
    send = AsyncMock(side_effect=[msg.FloodWait(1), sent])
    monkeypatch.setattr(msg.bot, "send_message", send, raising=False)
    result = run(msg.sendMessage(telegram, "notice", buttons="markup", send=True, chat_id=-10))
    assert result is sent
    telegram.reply.assert_not_awaited()
    assert send.await_count == 2 and send.await_args_list[0] == send.await_args_list[1]


@pytest.mark.parametrize("method", ["reply", "edit"])
def test_retry_keeps_auto_delete_timer(telegram, method):
    sent = NS(delete=AsyncMock())
    getattr(telegram, method).side_effect = [msg.FloodWait(1), sent]
    func = msg.sendMessage if method == "reply" else msg.editMessage
    run(func(telegram, "notice", timer=60))
    sent.delete.assert_awaited_once()
    assert [c.args[0] for c in telegram.sleep.await_args_list] == [1.2, 60]


def test_retry_keeps_document_arguments(telegram):
    telegram.reply_document.side_effect = [msg.FloodWait(1), True]
    assert run(msg.sendFile(telegram, "file", "name", "caption", "buttons"))
    a, b = telegram.reply_document.await_args_list
    assert a == b


def test_flood_during_auto_delete_does_not_restart_timer(telegram):
    telegram.delete.side_effect = [msg.FloodWait(1), True]
    assert run(msg.deleteMessage(telegram, timer=60))
    assert [c.args[0] for c in telegram.sleep.await_args_list] == [60, 1.2]


@pytest.mark.parametrize("method", ["callListen", "call_dice_listen", "ask_return"])
def test_stopped_listeners_end_without_unhandled_exception(telegram, method):
    telegram.chat = NS(listen=AsyncMock(side_effect=ListenerStopped), ask=AsyncMock(side_effect=ListenerStopped))
    telegram.message = NS(chat=telegram.chat)
    if method == "ask_return":
        assert run(msg.ask_return(telegram, "prompt")) is None
    else:
        assert run(getattr(msg, method)(telegram)) is False


@pytest.mark.parametrize("action", ["create_user", "call_exchange", "call_partition_code", "call_wl_exchange"])
def test_text_prompts_keep_waiting_past_nontext_messages(env, monkeypatch, action):
    from pyrogram.types import Message

    async def ask(**kwargs):
        photo = Message(id=1, text=None)
        if kwargs.get("filters") and not await kwargs["filters"](None, photo):
            raise ListenerStopped
        return photo

    monkeypatch.setattr(env.mp._open, "use_whitelist_code", True, raising=False)
    env.mp.deleteMessage = env.mp.callAnswer = AsyncMock()
    env.mp.rgs_code = AsyncMock()
    prompt = NS(chat=NS(ask=ask))
    args = [False] if action == "create_user" else []
    run(getattr(env.mp, action)(None, prompt, *args))
    env.mp.rgs_code.assert_not_awaited()


def test_announcement_can_still_collect_media():
    photo = NS(text=None)
    ask = AsyncMock(return_value=photo)
    assert run(msg.ask_return(NS(chat=NS(ask=ask)), "announcement")) is photo
    assert ask.await_args.kwargs.get("filters") is None
