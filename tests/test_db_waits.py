"""在假 Telegram 调用点核对 SQLAlchemy 连接池借出数。"""
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event

import bot
from bot.sql_helper import engine
from bot.sql_helper.sql_favorites import sql_add_favorites
from conftest import add_user, run
from test_cleanup import jobs  # noqa: F401


@pytest.fixture
def monitor(jobs, monkeypatch):
    active = set()
    waits = []

    def checkout(conn, record, proxy):
        active.add(record)

    def checkin(conn, record):
        active.discard(record)

    async def telegram(*args, **kwargs):
        waits.append(len(active))
        return {}

    monkeypatch.setattr(bot.bot, "send_message", telegram)
    event.listen(engine, "checkout", checkout)
    event.listen(engine, "checkin", checkin)
    try:
        yield NS(waits=waits, telegram=telegram)
    finally:
        event.remove(engine, "checkout", checkout)
        event.remove(engine, "checkin", checkin)


@pytest.mark.parametrize("kind", ["series", "person"])
def test_update_notification_releases_connection_before_send(jobs, monitor, kind):
    add_user(10, "m10", "b")
    assert sql_add_favorites("m10", "u10", "item", "title")
    media = jobs.load("web/api/webhook/media")
    if kind == "series":
        run(media.check_and_notify_series_update({"SeriesId": "item"}))
    else:
        run(media.check_and_notify_person_update({"Id": "movie", "People": [{"Type": "Actor", "Id": "item"}]}))
    assert monitor.waits == [0]


@pytest.fixture
def rankings(jobs, monkeypatch):
    monkeypatch.setattr(bot, "red_envelope", NS(status=True), raising=False)
    monkeypatch.setattr(bot, "ranks", NS(logo="test"))
    monkeypatch.setitem(sys.modules, "bot.ranks_helper.ranks_draw", NS(RanksDraw=object))
    monkeypatch.setitem(sys.modules, "bot.func_helper.fix_bottons",
                        NS(plays_list_button=AsyncMock(), users_iv_button=AsyncMock()))
    jobs.media.emby_cust_commit = AsyncMock(return_value=[("u10", 120)])
    return NS(plays=jobs.load("scheduler/userplays_rank"), points=jobs.load("modules/extra/red_envelope"))


@pytest.mark.parametrize("kind", ["plays", "points"])
def test_rank_releases_connection_before_group_listing(db, rankings, monitor, kind):
    add_user(10, "m10", "b")
    db.emby.sql_update_emby(db.emby.Emby.tg == 10, iv=5)
    mod = getattr(rankings, kind)
    mod.get_users = monitor.telegram
    result = run(mod.Uplaysinfo.users_playback_list(7) if kind == "plays" else mod.users_iv_rank())
    assert result[1] == 1 and monitor.waits == [0]


def test_empty_rank_returns_consistent_result(rankings):
    pages, count, rewards = run(rankings.plays.Uplaysinfo.users_playback_list(3))
    assert not pages and not rewards


def test_stale_points_page_after_list_shrinks(rankings):
    mod = rankings.points
    mod.users_iv_rank = AsyncMock(return_value=(["only-page"], 1))
    mod.editMessage = AsyncMock()
    mod.callAnswer = AsyncMock()
    call = NS(data="users_iv:4_10", from_user=NS(id=10))
    run(mod.users_iv_pikb(None, call))
    assert "only-page" in mod.editMessage.await_args.args[1]


def test_playback_reward_adds_to_balance_after_message_wait(db, rankings, monkeypatch):
    add_user(10, "m10", "b")
    assert db.emby.sql_update_emby(db.emby.Emby.tg == 10, iv=500)

    async def send(*args, **kwargs):
        assert db.emby.sql_update_emby(db.emby.Emby.tg == 10, iv=120)

    mod = rankings.plays
    mod.get_users = AsyncMock(return_value={})
    monkeypatch.setattr(mod._open, "uplays", True, raising=False)
    monkeypatch.setattr(bot.bot, "send_photo", send, raising=False)
    run(mod.Uplaysinfo.user_plays_rank(17))
    assert db.emby.sql_get_emby_by_tg(10).iv == 120 + 1000 + 2


def test_playback_batch_rolls_back_if_recipient_disappears(db):
    add_user(10, "m10", "b")
    assert not db.emby.sql_credit_playback([(10, "one", 50), (11, "gone", 60)])
    assert db.emby.sql_get_emby_by_tg(10).iv == 0
