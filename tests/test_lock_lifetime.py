"""异步锁交接时 locked() 会短暂为假，但排队的任务仍持有同一把锁。"""
import asyncio
import weakref

import pytest

from bot.func_helper.concurrency import get_user_lock
from bot.payments.service import _order_lock
from conftest import run


@pytest.mark.parametrize("get_lock", [get_user_lock, _order_lock])
def test_large_batch_does_not_evict_waiting_user(get_lock):
    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def waiter():
            async with get_lock(10):
                entered.set()
                await release.wait()

        async with get_lock(10):
            queued = asyncio.create_task(waiter())
            await asyncio.sleep(0)
        # release 已安排唤醒等待者，但它还没重新获得运行时间。
        for tg in range(1000, 2200):
            async with get_lock(tg):
                pass
        await entered.wait()
        try:
            assert get_lock(10).locked()
        finally:
            release.set()
            await queued

    run(scenario())


@pytest.mark.parametrize("get_lock", [get_user_lock, _order_lock])
def test_idle_locks_released_after_large_concurrent_burst(get_lock):
    async def scenario():
        locks = [get_lock(tg) for tg in range(5000, 6200)]
        for lock in locks:
            await lock.acquire()
        references = [weakref.ref(lock) for lock in locks]
        for lock in locks:
            lock.release()
        return references

    refs = run(scenario())
    assert not any(ref() is not None for ref in refs)
