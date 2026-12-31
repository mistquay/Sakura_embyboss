from bot import LOGGER
from bot.sql_helper.sql_favorites import sql_favorite_snapshot, sql_replace_favorites
from bot.sql_helper.sql_emby import get_all_emby, emby_has_account
from bot.func_helper.emby import emby


async def _fetch_snapshot(embyid):
    """按实际收到的条数翻页。缺项、重复、倒退或总数变化都不能用来替换本地记录。"""
    snapshot = {}
    expected = None
    while True:
        start = len(snapshot)
        params = {"start_index": start, "limit": expected - start} if start else {}
        page = await emby.get_favorite_items(emby_id=embyid, **params)
        items = page.get("Items") if isinstance(page, dict) else None
        if not isinstance(items, list) or page.get("StartIndex", start) != start:
            return None
        total = page.get("TotalRecordCount", len(items) if not start else expected)
        if type(total) is not int or total < start + len(items) or (expected is not None and expected != total):
            return None
        expected = total
        for item in items:
            item_id = item.get("Id") if isinstance(item, dict) else None
            if not isinstance(item_id, str) or not item_id or item_id in snapshot:
                return None
            name = item.get("Name") or await emby.item_id_name(emby_id=embyid, item_id=item_id)
            snapshot[item_id] = name or "未知"
        if len(snapshot) == total:
            return snapshot
        if not items:
            return None


async def sync_favorites():
    """只替换完整收藏。读取媒体服期间有新事件的账号留到下一轮。"""
    LOGGER.info("开始同步用户Emby收藏记录...")
    users = get_all_emby(emby_has_account())
    if users is None:
        LOGGER.warning("读取收藏同步账号列表失败")
        return None
    synced = 0
    for user in users:
        try:
            before = sql_favorite_snapshot(user.embyid)
            snapshot = await _fetch_snapshot(user.embyid)
            if snapshot is None:
                LOGGER.warning("收藏列表不完整，保留原记录")
                continue
            if sql_replace_favorites(user.embyid, user.name, snapshot, before):
                synced += 1
        except Exception as exc:
            LOGGER.error(f"同步收藏失败，跳过当前账号: {type(exc).__name__}")
    skipped = len(users) - synced
    LOGGER.info(f"Emby收藏记录同步完成，成功 {synced}，跳过 {skipped}")
    return synced, skipped
