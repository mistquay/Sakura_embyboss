"""收藏同步只提交完整快照，网络等待期间不占用数据库连接。"""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event

import bot
from bot.sql_helper import engine
from bot.sql_helper.sql_favorites import sql_add_favorites, sql_get_favorites
from conftest import add_user, run
from test_cleanup import jobs  # noqa: F401


@pytest.fixture
def favorites(jobs):
    add_user(10, "main", "b")
    assert sql_add_favorites("main", "u10", "old", "old")
    return jobs.load("scheduler/sync_favorites")


@pytest.mark.parametrize("payload", [
    {"TotalRecordCount": 1},
    {"Items": [], "TotalRecordCount": 3},
    {"Items": [{"Name": "partial"}]},
    {"Items": [{"Id": "new", "Name": "new"}], "TotalRecordCount": 2},
])
def test_incomplete_snapshot_keeps_last_good_list(favorites, jobs, payload):
    jobs.media.get_favorite_items = AsyncMock(return_value=payload)
    run(favorites.sync_favorites())
    assert [f.item_id for f in sql_get_favorites("main")] == ["old"]


def test_favorites_replace_rolls_back_on_db_failure(favorites, jobs):
    jobs.media.get_favorite_items = AsyncMock(return_value={"Items": [{"Id": "new", "Name": "new"}]})

    def disconnect(conn, cursor, statement, *args):
        if statement.startswith("INSERT INTO emby_favorites"):
            raise ConnectionError()

    event.listen(engine, "before_cursor_execute", disconnect)
    try:
        run(favorites.sync_favorites())
    finally:
        event.remove(engine, "before_cursor_execute", disconnect)
    assert [f.item_id for f in sql_get_favorites("main")] == ["old"]


def test_empty_favorites_list_is_a_valid_snapshot(favorites, jobs):
    jobs.media.get_favorite_items = AsyncMock(return_value={"Items": [], "TotalRecordCount": 0})
    assert run(favorites.sync_favorites()) == (1, 0)
    assert sql_get_favorites("main") == []


def test_sync_and_webhook_do_not_clear_reused_names(favorites, jobs):
    assert sql_add_favorites("previous", "u10", "other", "movie")
    jobs.media.get_favorite_items = AsyncMock(return_value={"Items": [{"Id": "new", "Name": "next"}]})
    run(favorites.sync_favorites())
    assert [f.item_id for f in sql_get_favorites("previous")] == ["other"]
    assert [f.item_id for f in sql_get_favorites("main")] == ["new"]
    assert sql_add_favorites("main", "u10", "other", "movie", is_favorite=False)
    assert [f.item_id for f in sql_get_favorites("previous")] == ["other"]


def test_no_longer_bound_name_does_not_receive_favorite(jobs, favorites):
    add_user(20, "next", "b")
    mod = jobs.load("web/api/webhook/favorites")
    request = NS(headers={"content-type": "application/json"}, json=AsyncMock(return_value={
        "User": {"Id": "main", "Name": "u20"},
        "Item": {"Id": "other", "Name": "movie", "UserData": {"IsFavorite": True}},
    }))
    run(mod.handle_favorite_webhook(request))
    assert bot.bot.send_message.await_args.kwargs["chat_id"] == 10


@pytest.mark.parametrize("event", ["favorite", "series", "actor"])
def test_duplicate_bindings_keep_favorites_private(jobs, favorites, event):
    add_user(20, "main", "b")
    if event == "favorite":
        mod = jobs.load("web/api/webhook/favorites")
        request = NS(headers={"content-type": "application/json"}, json=AsyncMock(return_value={
            "User": {"Id": "main", "Name": "u10"},
            "Item": {"Id": "other", "Name": "movie", "UserData": {"IsFavorite": True}},
        }))
        assert run(mod.handle_favorite_webhook(request))["status"] == "success"
        assert {f.item_id for f in sql_get_favorites("main")} == {"old", "other"}
        bot.bot.send_message.assert_not_awaited()
    else:
        add_user(30, "unique", "b")
        assert sql_add_favorites("unique", "u30", "old", "old")
        media = jobs.load("web/api/webhook/media")
        if event == "series":
            run(media.check_and_notify_series_update({"SeriesId": "old"}))
        else:
            run(media.check_and_notify_person_update({"Id": "movie", "People": [{"Type": "Actor", "Id": "old"}]}))
        assert [c.kwargs["chat_id"] for c in bot.bot.send_message.await_args_list] == [30]


def test_favorite_event_without_state_does_not_cancel(favorites, jobs):
    mod = jobs.load("web/api/webhook/favorites")
    request = NS(headers={"content-type": "application/json"}, json=AsyncMock(return_value={
        "User": {"Id": "main", "Name": "u10"}, "Item": {"Id": "old", "Name": "old"}
    }))
    run(mod.handle_favorite_webhook(request))
    assert [f.item_id for f in sql_get_favorites("main")] == ["old"]
    bot.bot.send_message.assert_not_awaited()


def test_paginated_snapshot_advances_by_actual_items_received(favorites, jobs):
    pages = [{"Items": [{"Id": key, "Name": key}], "TotalRecordCount": 3, "StartIndex": i}
             for i, key in enumerate(["first", "second", "third"])]
    jobs.media.get_favorite_items = AsyncMock(side_effect=pages)
    run(favorites.sync_favorites())
    assert {f.item_id for f in sql_get_favorites("main")} == {"first", "second", "third"}
    calls = jobs.media.get_favorite_items.await_args_list
    assert [c.kwargs.get("start_index", 0) for c in calls] == [0, 1, 2]


@pytest.mark.parametrize("event_type", ["add", "remove"])
def test_webhook_during_fetch_cannot_be_overwritten_by_an_old_snapshot(favorites, jobs, event_type):
    async def stale_page(**kwargs):
        if event_type == "add":
            assert sql_add_favorites("main", "u10", "new", "new")
        else:
            assert sql_add_favorites("main", "u10", "old", "old", is_favorite=False)
        return {"Items": [{"Id": "old", "Name": "old"}, {"Id": "other", "Name": "other"}]}

    jobs.media.get_favorite_items = AsyncMock(side_effect=stale_page)
    run(favorites.sync_favorites())
    expected = {"old", "new"} if event_type == "add" else set()
    assert {f.item_id for f in sql_get_favorites("main")} == expected


def test_invalid_later_page_does_not_stop_other_accounts(favorites, jobs):
    add_user(11, "other", "b")

    async def page(emby_id, **kwargs):
        if emby_id == "other":
            return {"Items": [{"Id": "good", "Name": "good"}]}
        if kwargs.get("start_index"):
            raise TimeoutError
        return {"TotalRecordCount": 2, "Items": [{"Id": "partial", "Name": "partial"}]}

    jobs.media.get_favorite_items = AsyncMock(side_effect=page)
    assert run(favorites.sync_favorites()) == (1, 1)
    assert [f.item_id for f in sql_get_favorites("main")] == ["old"]
    assert [f.item_id for f in sql_get_favorites("other")] == ["good"]
