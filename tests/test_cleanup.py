"""真实 SQLite 表，模拟数据库查询中断和媒体服响应，不启动调度器。"""
import asyncio
import importlib.util
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event

import bot
from bot.sql_helper import Session, engine, sql_emby2, sql_xserver as xs
from bot.sql_helper.sql_partition import PartitionGrant
from conftest import ROOT, add_user, get_user, run


@pytest.fixture
def jobs(monkeypatch, db):
    media = NS(emby_del=AsyncMock(return_value=True), emby_change_policy=AsyncMock(return_value=True),
               x_delete=AsyncMock(return_value=True), hide_folders_by_names=AsyncMock(return_value=True))
    monkeypatch.setitem(sys.modules, "bot.func_helper.emby", NS(emby=media))
    monkeypatch.setitem(sys.modules, "bot.func_helper.xserver", NS(
        enabled_servers=lambda: [NS(id="s", name="test")], get_service=lambda sid: media,
        notify_xserver_deleted=AsyncMock()))
    monkeypatch.setattr(bot, "schedall", NS(xserver_check_ex=False), raising=False)
    monkeypatch.setattr(bot, "partition_libs", {"p": ["lib"]}, raising=False)
    for key in ("bot_photo", "bot_name", "ranks", "sakura_b"):
        monkeypatch.setattr(bot, key, None, raising=False)
    monkeypatch.setattr(bot.bot, "send_message", AsyncMock(), raising=False)
    monkeypatch.setattr(bot.bot, "handlers", [])

    def load(path):
        spec = importlib.util.spec_from_file_location(path, ROOT / "bot" / (path + ".py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    return NS(media=media, load=load)


@pytest.fixture
def disconnect():
    def fail_main_read(conn, cursor, statement, *args):
        if any(part in statement.replace("\n", " ") for part in ("FROM emby ", "JOIN emby ")):
            raise ConnectionError("db offline")

    event.listen(engine, "before_cursor_execute", fail_main_read)
    yield
    event.remove(engine, "before_cursor_execute", fail_main_read)


def test_cascade_db_disconnect_keeps_account_and_slot(jobs, disconnect):
    add_user(10, "main", "b")
    xs.xquota_ensure("s", 2)
    assert xs.xquota_take("s")
    assert xs.xacc_add("s", 10, "ext", "x", None, None, datetime.now() + timedelta(days=2))
    run(jobs.load("scheduler/xserver_ex").check_xserver_expired())
    jobs.media.x_delete.assert_not_awaited()
    assert xs.xacc_get("s", 10).embyid == "ext"
    assert xs.xquota_get("s").used == 1


def test_cascade_confirmed_missing_still_deletes(jobs):
    assert xs.xacc_add("s", 10, "ext", "x", None, None, datetime.now() + timedelta(days=2))
    run(jobs.load("scheduler/xserver_ex").check_xserver_expired())
    jobs.media.x_delete.assert_awaited_once_with("ext")
    assert xs.xacc_get("s", 10) is None


def test_trial_cascade_skips_healthy_accounts_in_bulk(jobs):
    from bot.sql_helper.sql_emby import Emby
    future = datetime.now() + timedelta(days=7)
    with Session.begin() as session:
        for tg in range(1, 101):
            session.add(Emby(tg=tg, embyid=f"m{tg}", lv="b"))
            session.add(xs.XserverAccount(server_id="s", tg=tg, embyid=f"x{tg}", lv="b", ex=future))
    statements = []

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    check = jobs.load("scheduler/xserver_ex")
    event.listen(engine, "before_cursor_execute", count)
    try:
        run(check.check_xserver_expired())
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert 1 <= len(statements) <= 3
    jobs.media.x_delete.assert_not_awaited()
    jobs.media.emby_change_policy.assert_not_awaited()


def test_cascade_rechecks_main_account_after_candidate_scan(jobs):
    check = jobs.load("scheduler/xserver_ex")
    assert xs.xacc_add("s", 10, "x10", "trial", None, None, datetime.now() + timedelta(days=2))
    original = check.xacc_get

    def rebind(*args, **kwargs):
        add_user(10, "new", "b")
        return original(*args, **kwargs)

    check.xacc_get = rebind
    run(check.check_xserver_expired())
    assert get_user(10).embyid == "new"
    jobs.media.x_delete.assert_not_awaited()


def test_cascade_failed_recheck_cannot_delete_candidate(jobs):
    check = jobs.load("scheduler/xserver_ex")
    assert xs.xacc_add("s", 10, "x10", "trial", None, None, datetime.now() + timedelta(days=2))

    def failed_read(tg, *, raise_on_error=False):
        if raise_on_error:
            raise ConnectionError()
        return None

    check.sql_get_emby_by_tg = failed_read
    run(check.check_xserver_expired())
    jobs.media.x_delete.assert_not_awaited()
    assert xs.xacc_get("s", 10).embyid == "x10"


@pytest.mark.parametrize("expired", [True, False])
def test_trial_cleanup_skips_shared_media_id(jobs, expired):
    now = datetime.now()
    add_user(11, "main", "b")
    for tg in (10, 11):
        ex = now + timedelta(days=-1 if tg == 10 and expired else 1)
        assert xs.xacc_add("s", tg, "shared", f"x{tg}", None, None, ex)
    run(jobs.load("scheduler/xserver_ex").check_xserver_expired())
    jobs.media.x_delete.assert_not_awaited()
    assert len(xs.xacc_all("s")) == 2


@pytest.mark.parametrize("failure", ["db", "media"])
def test_partition_failure_retries_next_run(jobs, failure, request):
    add_user(10, "main", "b")
    if failure == "db":
        request.getfixturevalue("disconnect")
    else:
        jobs.media.hide_folders_by_names.return_value = False
    with Session.begin() as session:
        session.add(PartitionGrant(tg=10, partition="p", expires_at=datetime.now() - timedelta(days=1)))
    run(jobs.load("scheduler/partition_access").check_partition_access())
    with Session() as session:
        assert session.query(PartitionGrant).one().status == "active"
    bot.bot.send_message.assert_not_awaited()


@pytest.fixture
def activity(jobs, monkeypatch):
    monkeypatch.setitem(sys.modules, "bot.func_helper.fix_bottons", NS(plays_list_button=AsyncMock()))
    monkeypatch.setattr(bot.config, "activity_check_days", 7, raising=False)
    monkeypatch.setattr(bot._open, "tem", 2)
    jobs.media.users = AsyncMock()
    return jobs.load("scheduler/userplays_rank").Uplaysinfo


@pytest.mark.parametrize("lv", ["b", "c"])
def test_activity_uses_media_id_even_for_numeric_names(jobs, activity, lv):
    add_user(10, "other", lv)
    add_user(11, "white", "a")
    jobs.media.users.return_value = True, [
        {"Id": "white", "Name": "10", "LastActivityDate": "2000-01-01T00:00:00.1234567Z"}]
    run(activity.check_low_activity())
    jobs.media.emby_del.assert_not_awaited()
    jobs.media.emby_change_policy.assert_not_awaited()


@pytest.mark.parametrize("value", ["2026-12-31T16:15:00Z", "2026-12-31T16:15:00",
                                   "2027-01-01T01:15:00.0000000+09:00", "2026-12-31T08:15:00.0-08:00"])
def test_activity_timestamp_respects_offset_and_midnight(activity, value):
    from bot.func_helper.utils import convert_to_beijing_time
    got = convert_to_beijing_time(value)
    assert got.strftime("%Y-%m-%d %H:%M %z") == "2027-01-01 00:15 +0800"


def test_activity_skips_bad_dates_and_checks_remaining_accounts(jobs, activity):
    for tg in range(10, 14):
        add_user(tg, f"m{tg}", "b")
    jobs.media.users.return_value = True, [
        {"Id": f"m{tg}", "Name": f"u{tg}", "LastActivityDate": value}
        for tg, value in enumerate([123, "2001-01-01", "2001-01-01T00:00:00.broken", "2001-01-01T00:00:00Z"], 10)]
    run(activity.check_low_activity())
    jobs.media.emby_change_policy.assert_awaited_once_with(emby_id="m13", disable=True)


def test_activity_duplicate_does_not_delete_just_disabled_account(jobs, activity):
    add_user(10, "m10", "b")
    jobs.media.users.return_value = True, [
        {"Id": "m10", "Name": "u10", "LastActivityDate": "2001-01-01T00:00:00.00Z"}] * 2
    run(activity.check_low_activity())
    jobs.media.emby_change_policy.assert_awaited_once()
    jobs.media.emby_del.assert_not_awaited()


def test_activity_never_acts_on_duplicate_media_bindings(jobs, activity):
    add_user(10, "shared", "c")
    add_user(11, "shared", "a")
    jobs.media.users.return_value = True, [
        {"Id": "shared", "Name": "u11", "LastActivityDate": "2001-01-01T00:00:00Z"}]
    run(activity.check_low_activity())
    jobs.media.emby_del.assert_not_awaited()
    jobs.media.emby_change_policy.assert_not_awaited()


def test_activity_avoids_per_user_queries_for_recent_playback(jobs, activity):
    recent = datetime.now().astimezone().isoformat()
    for tg in range(10, 20):
        add_user(tg, f"m{tg}", "b")
    jobs.media.users.return_value = True, [
        {"Id": f"m{tg}", "LastActivityDate": recent} for tg in range(10, 20)]
    queries = []

    def record(conn, cursor, statement, *args):
        if "FROM emby" in statement:
            queries.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        run(activity.check_low_activity())
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert len(queries) <= 1
    jobs.media.emby_change_policy.assert_not_awaited()


@pytest.fixture
def sync(jobs):
    mod = jobs.load("modules/commands/syncs")
    mod.deleteMessage = mod.sendPhoto = mod.sendMessage = AsyncMock()
    mod.emby.users = AsyncMock(return_value=(True, [
        {"Id": "main", "Name": "x", "Policy": {"IsAdministrator": False}}]))
    return mod


def command(name):
    return NS(command=[name, "true"], sender_chat=None, from_user=NS(first_name="op"),
              chat=NS(id=-1001, ban_member=AsyncMock()))


def test_syncunbound_disconnect_skips_remote_delete(sync, disconnect):
    add_user(10, "main", "b")
    run(sync.sync_emby_unbound(None, command("syncunbound")))
    sync.emby.emby_del.assert_not_awaited()


def test_kick_disconnect_keeps_group_members(sync, disconnect, monkeypatch):
    async def members(chat_id):
        yield NS(user=NS(id=10))

    add_user(10, "main", "b")
    monkeypatch.setattr(bot.bot, "get_chat_members", members, raising=False)
    msg = command("kick_not_emby")
    run(sync.kick_not_emby(None, msg))
    msg.chat.ban_member.assert_not_awaited()


def expired_account(tg=10, us=0):
    xs.xquota_ensure("s", 2)
    assert xs.xquota_take("s", xs.POOL_OPEN)
    assert xs.xacc_add("s", tg, f"ext{tg}", "x", None, None, datetime.now() - timedelta(days=1),
                       pool=xs.POOL_OPEN, us=us)


def test_expiry_keeps_unused_grant_and_releases_slot_once(jobs):
    expired_account(us=7)
    expired_account(tg=11)
    xs.xacc_update("s", 11, ex=datetime.now() + timedelta(days=3))
    task = jobs.load("scheduler/xserver_ex")
    run(task.check_xserver_expired())
    run(task.check_xserver_expired())
    a = xs.xacc_get("s", 10)
    assert a and a.us == 7 and a.lv == "d"
    assert not any((a.embyid, a.name, a.pwd, a.pwd2, a.ex, a.cr, a.pool))
    assert xs.xquota_get("s").used_open == 1
    jobs.media.x_delete.assert_awaited_once_with("ext10")


def test_expiry_does_not_delete_renewal_from_earlier_in_batch(jobs):
    expired_account()
    expired_account(tg=11)

    async def renew_other(eid):
        other = 11 if eid == "ext10" else 10
        with Session.begin() as session:
            xs.xs_renew_in_session(session, "s", other, 30)
        return True

    jobs.media.x_delete.side_effect = renew_other
    run(jobs.load("scheduler/xserver_ex").check_xserver_expired())
    assert jobs.media.x_delete.await_count == 1
    assert xs.xquota_get("s").used_open == 1


def test_expiry_quota_write_failure_keeps_local_account_for_retry(jobs):
    expired_account()

    def fail_quota_write(conn, cursor, statement, *args):
        if statement.startswith("UPDATE xserver_quota"):
            raise ConnectionError("db offline")

    event.listen(engine, "before_cursor_execute", fail_quota_write)
    try:
        run(jobs.load("scheduler/xserver_ex").check_xserver_expired())
    finally:
        event.remove(engine, "before_cursor_execute", fail_quota_write)
    assert xs.xacc_get("s", 10) is not None
    assert xs.xquota_get("s").used_open == 1
    bot.bot.send_message.assert_not_awaited()


@pytest.fixture
def expiry(jobs, monkeypatch):
    monkeypatch.setattr(bot.config, "freeze_days", 7, raising=False)
    monkeypatch.setattr(bot._open, "exchange", False, raising=False)
    monkeypatch.setattr(bot._open, "tem", 2)
    return jobs.load("scheduler/check_ex")


@pytest.mark.parametrize("other", ["bound", "unbound"])
def test_expiry_skips_ambiguous_media_id(expiry, jobs, other):
    old = datetime.now() - timedelta(days=10)
    add_user(10, "shared", "c", old)
    if other == "bound":
        add_user(11, "shared", "a", old)
    else:
        assert sql_emby2.sql_add_emby2("shared", "second", old, old)
    run(expiry.check_expired())
    jobs.media.emby_del.assert_not_awaited()
    jobs.media.emby_change_policy.assert_not_awaited()
    assert get_user(10).embyid == "shared"


@pytest.mark.parametrize("lv,us", [("b", 0), ("b", 30), ("c", 0), ("c", 30)])
def test_expiry_rechecks_renewal_and_whitelist(expiry, jobs, lv, us):
    from bot.sql_helper.sql_emby import Emby, sql_update_emby
    old = datetime.now() - timedelta(days=10 if lv == "c" else 1)
    future = (datetime.now() + timedelta(days=90)).replace(microsecond=0)
    for tg in (10, 11):
        add_user(tg, f"m{tg}", lv, old, us)

    async def change_other(tg, text):
        other = 11 if tg == 10 else 10
        if bot.bot.send_message.await_count == 1:
            assert sql_update_emby(Emby.tg == other, ex=future, lv="a")
        return AsyncMock()

    bot.bot.send_message.side_effect = change_other
    run(expiry.check_expired())
    other = 11 if bot.bot.send_message.await_args_list[0].args[0] == 10 else 10
    saved = get_user(other)
    assert (saved.lv, saved.embyid, saved.ex, saved.us) == ("a", f"m{other}", future, us)
    assert bot.bot.send_message.await_count == 1


def test_expiry_telegram_retry_failure_does_not_stop_batch(expiry, jobs):
    for tg in (10, 11):
        add_user(tg, f"m{tg}", "b", datetime.now() - timedelta(days=1), 30)
    expiry.sleep = AsyncMock()
    bot.bot.send_message.side_effect = [expiry.FloodWait(1), RuntimeError("offline"), AsyncMock()]
    run(expiry.check_expired())
    assert get_user(10).us == get_user(11).us == 0


@pytest.mark.parametrize("adjust", ["expiry", "manual"])
def test_batch_extension_cannot_leave_renewed_user_disabled(expiry, jobs, monkeypatch, adjust):
    bulk = jobs.load("modules/commands/renewall")
    manual = jobs.load("modules/commands/renew")
    bulk.deleteMessage = AsyncMock()
    msg = NS(command=["renewall", "30"], from_user=NS(id=1, first_name="admin"), chat=NS(id=1))
    old = datetime.now().replace(microsecond=0) - timedelta(days=1)
    add_user(10, "m10", "b", old)
    disabled = {}

    async def exercise():
        started, adjusting = asyncio.Event(), asyncio.Event()

        async def policy(emby_id, disable):
            started.set()
            await adjusting.wait()
            disabled[emby_id] = disable
            return True

        async def announce(*args, **kwargs):
            adjusting.set()
            return AsyncMock()

        async def inline(func, *args):
            return func(*args)

        async def extend():
            await started.wait()
            await bulk.renew_all(None, msg)

        jobs.media.emby_change_policy.side_effect = policy
        monkeypatch.setattr(bot.bot, "send_photo", announce, raising=False)
        monkeypatch.setattr(bulk.asyncio, "to_thread", inline)
        change = expiry.check_expired() if adjust == "expiry" else manual._adjust(get_user(10), False, -1)
        await asyncio.wait_for(asyncio.gather(change, extend()), timeout=5)

    run(exercise())
    user = get_user(10)
    if disabled["m10"]:
        assert user.lv == "c" and user.ex < datetime.now()
    else:
        assert user.lv == "b" and user.ex == old + timedelta(days=30)


def test_expiry_local_write_failure_never_releases_slot(expiry, jobs, monkeypatch):
    add_user(10, "m10", "c", datetime.now() - timedelta(days=10))
    monkeypatch.setattr(expiry, "sql_update_emby", lambda *args, **kwargs: False)
    run(expiry.check_expired())
    assert bot._open.tem == 2
    assert "执行清除任务" not in bot.bot.send_message.await_args.args[1]


@pytest.mark.parametrize("balance", ["iv", "us"])
def test_frozen_auto_renew_stays_disabled_when_credit_was_spent(expiry, jobs, monkeypatch, balance):
    from bot.sql_helper.sql_emby import Emby, sql_update_emby
    add_user(10, "m10", "c", datetime.now() - timedelta(days=1))
    assert sql_update_emby(Emby.tg == 10, **{balance: 50})
    monkeypatch.setattr(bot._open, "exchange", True)
    monkeypatch.setattr(bot._open, "exchange_cost", 30, raising=False)
    policies = []

    async def adjust(emby_id, disable):
        policies.append((emby_id, disable))
        if not disable:
            assert sql_update_emby(Emby.tg == 10, **{balance: 5})
        return True

    jobs.media.emby_change_policy.side_effect = adjust
    run(expiry.check_expired())
    row = get_user(10)
    assert row.lv == "c" and getattr(row, balance) == 5
    assert policies == [("m10", False), ("m10", True)]


@pytest.mark.parametrize("balance", ["iv", "us"])
def test_frozen_auto_renew_preserves_concurrent_credit(expiry, jobs, monkeypatch, balance):
    from bot.sql_helper.sql_emby import Emby, sql_update_emby
    add_user(10, "m10", "c", datetime.now() - timedelta(days=1))
    assert sql_update_emby(Emby.tg == 10, **{balance: 50})
    monkeypatch.setattr(bot._open, "exchange", True)
    monkeypatch.setattr(bot._open, "exchange_cost", 30, raising=False)

    async def enable(**kwargs):
        assert sql_update_emby(Emby.tg == 10, **{balance: 65})
        return True

    jobs.media.emby_change_policy.side_effect = enable
    run(expiry.check_expired())
    row = get_user(10)
    assert row.lv == "b" and getattr(row, balance) == 35


@pytest.mark.parametrize("lv", ["b", "c"])
def test_activity_prefers_latest_record_before_taking_action(jobs, activity, lv):
    add_user(10, "m10", lv)
    jobs.media.users.return_value = True, [
        {"Id": "m10", "LastActivityDate": "2001-01-01T00:00:00Z"},
        {"Id": "m10", "LastActivityDate": datetime.now().astimezone().isoformat()}]
    run(activity.check_low_activity())
    jobs.media.emby_change_policy.assert_not_awaited()
    jobs.media.emby_del.assert_not_awaited()
    assert get_user(10).lv == lv


def test_cascade_does_not_send_success_before_db_write(jobs, monkeypatch):
    add_user(10, "main", "c")
    assert xs.xacc_add("s", 10, "ext", "x", None, None, datetime.now() + timedelta(days=2))
    mod = jobs.load("scheduler/xserver_ex")
    with monkeypatch.context() as m:
        m.setattr(mod, "xacc_update", lambda *args, **kw: False)
        run(mod.check_xserver_expired())
    bot.bot.send_message.assert_not_awaited()
    run(mod.check_xserver_expired())
    bot.bot.send_message.assert_awaited_once()
    assert xs.xacc_get("s", 10).lv == "c"


@pytest.mark.parametrize("stage", ["before_commit", "after_commit"])
def test_xserver_policy_update_reconciles_after_commit_disconnect(jobs, stage):
    assert xs.xacc_add("s", 10, "ext", "x", None, None, datetime.now() + timedelta(days=2))

    def disconnect(session):
        raise ConnectionError

    event.listen(Session, stage, disconnect)
    try:
        saved = xs.xacc_update("s", 10, lv="c")
    finally:
        event.remove(Session, stage, disconnect)
    assert saved is (stage == "after_commit")
    assert (xs.xacc_get("s", 10).lv == "c") == saved
