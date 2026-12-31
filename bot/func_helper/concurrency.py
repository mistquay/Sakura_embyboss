import asyncio
from typing import Hashable
from weakref import WeakValueDictionary


# 锁的使用者和排队的协程持有强引用。release 到下一位获得锁之间
# locked() 会短暂为 False，不能据此淘汰，最后一个使用者退出后再自动回收。
_user_locks = WeakValueDictionary()


def get_user_lock(user_id: Hashable) -> asyncio.Lock:
    """主服和体验服共用 TG 主键，未绑定账号使用 ('emby2', embyid)。"""
    lock = _user_locks.get(user_id)
    if lock is None:
        lock = _user_locks[user_id] = asyncio.Lock()
    return lock
