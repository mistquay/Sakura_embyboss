#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""antichanel 过滤器回归测试：用真实 Pyrofork filters 组合 + 伪造 message 跑一遍。"""
import asyncio
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

from pyrogram import enums, filters

ROOT = Path(__file__).resolve().parents[1]

GROUP_ID = -1001
WHITE_CHANNEL_ID = -1009
OWN_CHANNEL_ID = -1008  # 本群关联频道发言时 sender_chat 是频道本身


class Logger:
    def __init__(self):
        self.infos = []

    def info(self, msg, *args, **kwargs):
        self.infos.append(msg)

    def error(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass


handlers = []


class FakeBot:
    def on_message(self, flt):
        def decorator(fn):
            handlers.append((flt, fn))
            return fn
        return decorator


bot_stub = types.ModuleType("bot")
bot_stub.bot = FakeBot()
bot_stub.prefixes = ["/"]
bot_stub.w_anti_channel_ids = [WHITE_CHANNEL_ID]
bot_stub.LOGGER = Logger()
bot_stub.save_config = lambda: None
bot_stub.config = SimpleNamespace(fuxx_pitao=True)
func_helper_stub = types.ModuleType("bot.func_helper")
filters_helper_stub = types.ModuleType("bot.func_helper.filters")
filters_helper_stub.admins_on_filter = filters.create(lambda _, __, ___: True)
sys.modules["bot"] = bot_stub
sys.modules["bot.func_helper"] = func_helper_stub
sys.modules["bot.func_helper.filters"] = filters_helper_stub

spec = importlib.util.spec_from_file_location(
    "antichanel_under_test", ROOT / "bot" / "modules" / "extra" / "antichanel.py"
)
antichanel = importlib.util.module_from_spec(spec)
spec.loader.exec_module(antichanel)

PITAO_FILTER = next(flt for flt, fn in handlers if fn is antichanel.fuxx_pitao)


def chat(chat_id, chat_type=enums.ChatType.SUPERGROUP, title="chat"):
    return SimpleNamespace(id=chat_id, type=chat_type, title=title)


def message(*, chat_obj=None, from_user=None, sender_chat=None, forward_origin=None):
    return SimpleNamespace(chat=chat_obj, from_user=from_user, sender_chat=sender_chat,
                           forward_origin=forward_origin)


def run_filter(msg):
    async def check():
        # 同步过滤器由 Pyrofork 放进 client.loop.run_in_executor 执行
        client = SimpleNamespace(loop=asyncio.get_running_loop(), executor=None)
        return await PITAO_FILTER(client, msg)
    return asyncio.run(check())


class AntiChannelFilterTests(unittest.TestCase):
    def setUp(self):
        bot_stub.config.fuxx_pitao = True

    def test_channel_post_without_sender_chat(self):
        # 频道帖子：Pyrofork 不给 CHANNEL 类型设置 sender_chat，原来这里抛 AttributeError
        msg = message(chat_obj=chat(-1005, enums.ChatType.CHANNEL))
        self.assertFalse(run_filter(msg))
        self.assertFalse(antichanel._is_foreign_channel_sender(None, None, msg))

    def test_empty_message(self):
        msg = message()
        self.assertFalse(run_filter(msg))
        self.assertFalse(antichanel._is_foreign_channel_sender(None, None, msg))

    def test_group_message_without_from_user_or_sender_chat(self):
        msg = message(chat_obj=chat(GROUP_ID))
        self.assertFalse(run_filter(msg))

    def test_private_message_without_from_user(self):
        msg = message(chat_obj=chat(42, enums.ChatType.PRIVATE))
        self.assertFalse(run_filter(msg))

    def test_normal_user_message(self):
        msg = message(chat_obj=chat(GROUP_ID), from_user=SimpleNamespace(id=7, first_name="u"))
        self.assertFalse(run_filter(msg))

    def test_anonymous_admin(self):
        # 匿名管理员：sender_chat 就是本群
        msg = message(chat_obj=chat(GROUP_ID), sender_chat=chat(GROUP_ID))
        self.assertFalse(run_filter(msg))

    def test_whitelisted_channel(self):
        msg = message(chat_obj=chat(GROUP_ID),
                      sender_chat=chat(WHITE_CHANNEL_ID, enums.ChatType.CHANNEL))
        self.assertFalse(run_filter(msg))

    def test_forwarded_channel_message(self):
        origin = SimpleNamespace(chat=chat(-1007, enums.ChatType.CHANNEL))
        msg = message(chat_obj=chat(GROUP_ID), sender_chat=chat(-1007, enums.ChatType.CHANNEL),
                      forward_origin=origin)
        self.assertFalse(run_filter(msg))

    def test_foreign_channel_is_sniped(self):
        msg = message(chat_obj=chat(GROUP_ID), sender_chat=chat(-1007, enums.ChatType.CHANNEL))
        self.assertTrue(run_filter(msg))

    def test_feature_disabled(self):
        bot_stub.config.fuxx_pitao = False
        msg = message(chat_obj=chat(GROUP_ID), sender_chat=chat(-1007, enums.ChatType.CHANNEL))
        self.assertFalse(run_filter(msg))


class GetUserInputTests(unittest.TestCase):
    @staticmethod
    def command_message(reply_to_message=None, command=None, sender_chat=None, from_user=None):
        async def delete():
            return None
        return SimpleNamespace(delete=delete, sender_chat=sender_chat, from_user=from_user,
                               reply_to_message=reply_to_message, command=command or ["white_channel"])

    def test_reply_to_user_message_has_no_channel(self):
        reply = SimpleNamespace(sender_chat=None, from_user=SimpleNamespace(id=7))
        msg = self.command_message(reply, from_user=SimpleNamespace(id=1, first_name="a"))
        chatid, gm = asyncio.run(antichanel.get_user_input(msg))
        self.assertIsNone(chatid)
        self.assertIn("管理员", gm)

    def test_reply_to_channel_message(self):
        reply = SimpleNamespace(sender_chat=chat(-1007, enums.ChatType.CHANNEL))
        msg = self.command_message(reply, sender_chat=chat(GROUP_ID, title="群"))
        chatid, gm = asyncio.run(antichanel.get_user_input(msg))
        self.assertEqual(chatid, -1007)
        self.assertEqual(gm, "群")

    def test_no_sender_at_all(self):
        msg = self.command_message(command=["white_channel", "-1007"])
        chatid, gm = asyncio.run(antichanel.get_user_input(msg))
        self.assertEqual(chatid, -1007)
        self.assertEqual(gm, "管理员")


if __name__ == "__main__":
    unittest.main()
