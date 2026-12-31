"""数据库已经提交，连接在客户端收到确认前断开。"""
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import event

import bot
from bot.payments import fulfill
from bot.sql_helper import Session, sql_xserver as xs
from conftest import add_user, get_user, run
from test_cleanup import jobs
from test_pay_fulfill import paid_order


@pytest.fixture
def queue(jobs, monkeypatch):
    monkeypatch.setattr(bot, "emby_line", "", raising=False)
    bot.schedall.check_ex = True
    monkeypatch.setitem(sys.modules, "bot.func_helper.fix_bottons", NS(re_create_ikb=None))
    monkeypatch.setattr(fulfill, "announce_paid_register", AsyncMock())
    rq = jobs.load("func_helper/register_queue")
    rq.editMessage = AsyncMock(return_value=True)
    rq.tem_adduser = Mock()
    rq.emby.emby_create = AsyncMock(return_value=("created", "", datetime.now() + timedelta(days=30)))
    return rq


@pytest.mark.parametrize("paid", [True, False])
@pytest.mark.parametrize("failure", ["before", "after", "unknown"])
def test_commit_disconnect(queue, db, pay, gateway, monkeypatch, paid, failure):
    if paid:
        order = paid_order(db, gateway, 310, "register").out_trade_no
    else:
        add_user(310)
        order = None
    original = Session.class_.commit

    def disconnect(session):
        if failure != "before":
            original(session)
        if failure == "unknown":
            queue.sql_get_emby_by_tg = Mock(side_effect=ConnectionError)
        raise ConnectionError

    monkeypatch.setattr(Session.class_, "commit", disconnect)
    job = queue.RegisterJob(310, "new", "", True, 30, object(), paid_order=order)
    run(queue.RegisterQueueManager()._process_job(job))
    if failure == "before":
        queue.emby.emby_del.assert_awaited_once_with(emby_id="created")
        assert not get_user(310).embyid
    else:
        assert get_user(310).embyid == "created"
        queue.emby.emby_del.assert_not_awaited()
        if failure == "after":
            queue.tem_adduser.assert_called_once()
    if paid:
        assert db.order.get_order(order).status == ("paid" if failure == "before" else "fulfilled")


@pytest.mark.parametrize("failure", ["before_commit", "after_commit"])
def test_xserver_points_and_account_share_commit(db, failure):
    def disconnect(session):
        raise ConnectionError

    add_user(310)
    from bot.sql_helper.sql_emby import Emby, sql_update_emby
    assert sql_update_emby(Emby.tg == 310, iv=125)
    event.listen(Session, failure, disconnect)
    try:
        ok = xs.xacc_open("s", 310, "created", "new", None, None, datetime.now(),
                          xs.POOL_OPEN, 0, points_cost=100)
    finally:
        event.remove(Session, failure, disconnect)
    assert ok is (failure == "after_commit")
    assert bool(xs.xacc_get("s", 310)) == ok
    assert get_user(310).iv == (25 if ok else 125)


def test_xserver_lost_commit_response(db):
    def disconnect(session):
        raise ConnectionError

    assert xs.xacc_grant("s", 310, 3)
    event.listen(Session, "after_commit", disconnect)
    try:
        ok = xs.xacc_open("s", 310, "created", "new", None, None, datetime.now(), xs.POOL_MAIN, 3)
    finally:
        event.remove(Session, "after_commit", disconnect)
    assert xs.xacc_get("s", 310).embyid == "created"
    assert ok


@pytest.mark.parametrize("updated", [10, 55])
def test_registration_only_spends_the_reserved_days(queue, db, updated):
    add_user(310, us=30)

    async def create(**kwargs):
        assert db.emby.sql_update_emby(db.emby.Emby.tg == 310, us=updated)
        return "created", "", datetime.now() + timedelta(days=30)

    queue.emby.emby_create.side_effect = create
    job = queue.RegisterJob(310, "new", "", False, 30, object())
    run(queue.RegisterQueueManager()._process_job(job))
    user = get_user(310)
    if updated < 30:
        assert not user.embyid and user.us == updated
        queue.emby.emby_del.assert_awaited_once_with(emby_id="created")
    else:
        assert user.embyid == "created" and user.us == updated - 30
        queue.emby.emby_del.assert_not_awaited()


@pytest.mark.parametrize("new_credit", [10, 55])
def test_registration_waits_for_pending_credit_change(queue, db, new_credit):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from bot.sql_helper import engine
    if engine.dialect.name != "mysql":
        pytest.skip("需要真正的行锁")
    add_user(310, us=30)
    job = queue.RegisterJob(310, "new", "", False, 30, object())
    started = Event()

    def before_write(conn, cursor, statement, *args):
        if "FOR UPDATE" in statement or statement.startswith("UPDATE emby "):
            started.set()

    with Session() as session, ThreadPoolExecutor(max_workers=1) as pool:
        session.query(db.emby.Emby).filter_by(tg=310).update({"us": new_credit})
        event.listen(engine, "before_cursor_execute", before_write)
        try:
            future = pool.submit(run, queue.RegisterQueueManager()._process_job(job))
            try:
                assert started.wait(timeout=5)
            finally:
                session.commit()
            future.result(timeout=8)
        finally:
            event.remove(engine, "before_cursor_execute", before_write)
    user = get_user(310)
    if new_credit < 30:
        assert not user.embyid and user.us == new_credit
        queue.emby.emby_del.assert_awaited_once_with(emby_id="created")
    else:
        assert user.embyid == "created" and user.us == new_credit - 30
        queue.emby.emby_del.assert_not_awaited()


def test_lost_error_notice_does_not_leave_next_job_stuck(queue):
    import asyncio

    async def batch():
        manager = queue.RegisterQueueManager()
        manager._configured_worker_count = lambda: 1
        manager._process_job = AsyncMock(side_effect=[ConnectionError, None])
        manager._safe_edit = AsyncMock(side_effect=TimeoutError)
        for tg in (310, 311):
            ok, _, _ = await manager.enqueue(queue.RegisterJob(tg, "new", "", True, 30, object()))
            assert ok
        try:
            await asyncio.wait_for(manager._queue.join(), 1)
            assert manager._process_job.await_count == 2
            assert manager._reserved_slots == 0 and not await manager.is_user_busy(311)
        finally:
            for task in manager._workers:
                task.cancel()
            await asyncio.gather(*manager._workers, return_exceptions=True)

    run(batch())
