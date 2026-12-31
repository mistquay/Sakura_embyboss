from bot import LOGGER
from bot.sql_helper.sql_favorites import sql_replace_favorites
from bot.sql_helper.sql_emby import get_all_emby, emby_has_account
from bot.func_helper.emby import emby


async def sync_favorites():
    """
    同步所有用户的Emby收藏记录到数据库
    """
    LOGGER.info("开始同步用户Emby收藏记录...")
    try:
        # 获取所有Emby用户
        users = get_all_emby(emby_has_account())
        if not users:
            LOGGER.warning("没有找到Emby用户")
            return

        for user in users:
            # 获取用户的收藏列表
            favorites = await emby.get_favorite_items(emby_id=user.embyid)
            items = favorites.get("Items") if isinstance(favorites, dict) else None
            if not isinstance(items, list):
                continue
            if favorites.get("TotalRecordCount", len(items)) != len(items):
                LOGGER.warning("收藏列表不完整，保留原记录")
                continue
            snapshot = {}
            for item in items:
                item_id = item.get("Id") if isinstance(item, dict) else None
                if not isinstance(item_id, str) or not item_id:
                    break
                item_name = item.get("Name")
                if not item_name:
                    item_name = await emby.item_id_name(emby_id=user.embyid, item_id=item_id) or "未知"
                snapshot[item_id] = item_name
            if len(snapshot) != len(items):
                LOGGER.warning("收藏条目缺失或重复，保留原记录")
                continue
            sql_replace_favorites(user.embyid, user.name, snapshot)

        LOGGER.info("Emby收藏记录同步完成")

    except Exception as e:
        LOGGER.error(f"同步Emby收藏记录时出错: {str(e)}")
