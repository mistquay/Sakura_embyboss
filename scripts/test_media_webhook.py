#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""新媒体 webhook 的演员通知回归测试：伪造 webhook 数据，本地 aiohttp 服务模拟 FYMS 的 403。"""
import asyncio
import importlib.util
import sys
import types
import unittest
from pathlib import Path

from aiohttp import web

ROOT = Path(__file__).resolve().parents[1]

ONLINE_ID = "a07e0003-0000-447d-819e-769acebb2560"
LOCAL_ID = "5d1c0a61-2f0b-4a39-9a8d-1f3c3b8b7c11"
ACTOR_ID = "actor-1"


class Logger:
    def __init__(self):
        self.records = []

    def __getattr__(self, level):
        return lambda msg, *a, **k: self.records.append((level, msg))

    def levels(self, level):
        return [msg for lvl, msg in self.records if lvl == level]


LOGGER = Logger()


class Column:
    def __init__(self, name):
        self.name = name

    def __eq__(self, other):
        return (self.name, other)

    def isnot(self, other):
        return (self.name, "isnot", other)

    __hash__ = object.__hash__


class Emby:
    embyid = Column("Emby.embyid")
    tg = Column("Emby.tg")

    def __init__(self, tg):
        self.tg = tg


class EmbyFavorites:
    embyid = Column("EmbyFavorites.embyid")
    item_id = Column("EmbyFavorites.item_id")


# 收藏关系：ACTOR_ID 被 tg=1001 收藏
FAVORITES = {ACTOR_ID: [(object(), Emby(1001))]}


class Query:
    def __init__(self):
        self.item_id = None

    def join(self, *args, **kwargs):
        return self

    def filter(self, *conditions):
        for cond in conditions:
            if isinstance(cond, tuple) and cond[0] == "EmbyFavorites.item_id":
                self.item_id = cond[1]
        return self

    def all(self):
        return FAVORITES.get(self.item_id, [])


class FakeSession:
    def query(self, *args):
        return Query()

    def close(self):
        pass


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text):
        self.sent.append((chat_id, text))


def install_stubs():
    bot_stub = types.ModuleType("bot")
    bot_stub.LOGGER = LOGGER
    bot_stub.bot = FakeBot()
    bot_stub.emby_url = "http://127.0.0.1"
    bot_stub.emby_api = "key"
    bot_stub.emby_block = []
    bot_stub.extra_emby_libs = []
    sql_helper = types.ModuleType("bot.sql_helper")
    sql_helper.Session = FakeSession
    sql_emby = types.ModuleType("bot.sql_helper.sql_emby")
    sql_emby.Emby = Emby
    sql_emby.sql_update_emby = lambda *a, **k: True
    sql_favorites = types.ModuleType("bot.sql_helper.sql_favorites")
    sql_favorites.EmbyFavorites = EmbyFavorites
    func_helper = types.ModuleType("bot.func_helper")
    func_helper.__path__ = [str(ROOT / "bot" / "func_helper")]
    utils = types.ModuleType("bot.func_helper.utils")
    utils.pwd_create = utils.convert_runtime = lambda *a, **k: None
    utils.cache = types.SimpleNamespace(memoize=lambda **kw: (lambda fn: fn))
    utils.Singleton = type
    emby_stats = types.ModuleType("bot.func_helper.emby_stats")
    emby_stats.PlaybackStatsMixin = object
    modules = {
        "bot": bot_stub, "bot.sql_helper": sql_helper, "bot.sql_helper.sql_emby": sql_emby,
        "bot.sql_helper.sql_favorites": sql_favorites, "bot.func_helper": func_helper,
        "bot.func_helper.utils": utils, "bot.func_helper.emby_stats": emby_stats,
    }
    sys.modules.update(modules)
    return bot_stub


def load(name, relpath):
    spec = importlib.util.spec_from_file_location(name, ROOT / relpath)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


bot_stub = install_stubs()
emby_module = load("bot.func_helper.emby", "bot/func_helper/emby.py")


class FakeFyms:
    """模拟 FYMS：在线条目对 API key 返回 403 online_playback_denied，本地条目返回 People。"""

    def __init__(self):
        self.requests = []

    async def items(self, request):
        self.requests.append(request.query.get("Ids"))
        if request.query.get("Ids", "").startswith("a07e000"):
            return web.json_response({"message": "Forbidden", "reason": "online_playback_denied"}, status=403)
        if request.query.get("Ids") == "denied-local":
            return web.json_response({"message": "Forbidden"}, status=403)
        return web.json_response({"Items": [{"Id": request.query["Ids"], "People": [
            {"Id": ACTOR_ID, "Name": "演员甲", "Type": "Actor"},
            {"Id": "director-1", "Name": "导演乙", "Type": "Director"},
        ]}]})


class MediaWebhookTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fyms = FakeFyms()
        app = web.Application()
        app.router.add_get("/emby/Items", self.fyms.items)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.emby = emby_module.Embyservice(f"http://127.0.0.1:{port}", "key")
        media_stub = types.ModuleType("bot.func_helper.emby")
        media_stub.emby = self.emby
        sys.modules["bot.func_helper.emby"] = media_stub
        self.media = load("media_under_test", "bot/web/api/webhook/media.py")
        bot_stub.bot.sent.clear()
        LOGGER.records.clear()

    async def asyncTearDown(self):
        await self.emby.close()
        await self.runner.cleanup()
        sys.modules["bot.func_helper.emby"] = emby_module

    async def webhook(self, item):
        class Request:
            headers = {"content-type": "application/json"}

            async def json(self_inner):
                return {"Event": "library.new", "Item": item}
        return await self.media.handle_media_webhook(Request())

    async def test_local_movie_notifies_actor_fans(self):
        result = await self.webhook({"Id": LOCAL_ID, "Name": "本地电影", "Type": "Movie"})
        self.assertEqual(result["status"], "success")
        self.assertEqual(self.fyms.requests, [LOCAL_ID])
        self.assertEqual(len(bot_stub.bot.sent), 1)
        self.assertEqual(bot_stub.bot.sent[0][0], 1001)
        self.assertIn("演员甲", bot_stub.bot.sent[0][1])
        self.assertEqual(LOGGER.levels("error"), [])

    async def test_online_movie_without_people_is_skipped_quietly(self):
        result = await self.webhook({"Id": ONLINE_ID, "Name": "在线电影", "Type": "Movie"})
        self.assertEqual(result["status"], "success")
        self.assertEqual(self.fyms.requests, [])  # 不再回查 FYMS
        self.assertEqual(bot_stub.bot.sent, [])
        self.assertEqual(LOGGER.levels("error"), [])
        self.assertEqual(LOGGER.levels("info"), [])

    async def test_online_series_uppercase_id_is_skipped(self):
        await self.webhook({"Id": ONLINE_ID.upper(), "Name": "在线剧", "Type": "Series"})
        self.assertEqual(self.fyms.requests, [])
        self.assertEqual(LOGGER.levels("error"), [])

    async def test_online_movie_payload_people_still_notifies(self):
        item = {"Id": ONLINE_ID, "Name": "在线电影", "Type": "Movie",
                "People": [{"Id": ACTOR_ID, "Name": "演员甲", "Type": "Actor"}]}
        await self.webhook(item)
        self.assertEqual(self.fyms.requests, [])
        self.assertEqual([chat for chat, _ in bot_stub.bot.sent], [1001])
        self.assertEqual(LOGGER.levels("error"), [])

    async def test_item_id_people_online_403_is_debug_only(self):
        success, data = await self.emby.item_id_people(ONLINE_ID)
        self.assertFalse(success)
        self.assertIn("reason=online_playback_denied", data["error"])
        self.assertEqual(LOGGER.levels("error"), [])
        self.assertEqual(len(LOGGER.levels("debug")), 1)

    async def test_item_id_people_other_403_still_errors(self):
        success, _ = await self.emby.item_id_people("denied-local")
        self.assertFalse(success)
        self.assertEqual(len(LOGGER.levels("error")), 1)

    async def test_episode_path_unchanged(self):
        FAVORITES["series-1"] = [(object(), Emby(2002))]
        try:
            result = await self.webhook({"Id": "ep-1", "Type": "Episode", "SeriesId": "series-1",
                                         "SeriesName": "剧", "SeasonName": "第 1 季", "IndexNumber": 3})
        finally:
            FAVORITES.pop("series-1")
        self.assertEqual(result["status"], "success")
        self.assertEqual([chat for chat, _ in bot_stub.bot.sent], [2002])
        self.assertEqual(self.fyms.requests, [])


if __name__ == "__main__":
    unittest.main()
