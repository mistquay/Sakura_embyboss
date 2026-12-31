from datetime import datetime

from bot import partition_libs, bot, LOGGER
from bot.func_helper.concurrency import get_user_lock
from bot.func_helper.emby import emby
from bot.sql_helper.sql_emby import sql_get_emby_by_tg
from bot.sql_helper.sql_partition import (
    sql_get_active_grants_by_user,
    sql_get_expired_grants,
    sql_mark_grants_expired,
)


async def check_partition_access():
    """到期名单仅用来定位用户，撤销前重新核对授权，避免覆盖刚完成的续期。"""
    now = datetime.now()
    if not partition_libs:
        return

    expired = sql_get_expired_grants(now)
    for tg_id in dict.fromkeys(g.tg for g in expired):
        async with get_user_lock(tg_id):
            try:
                account = sql_get_emby_by_tg(tg_id, raise_on_error=True)
                due = sql_get_expired_grants(now, tg_id)
                active = sql_get_active_grants_by_user(tg_id, now)
            except Exception as exc:
                LOGGER.warning(f"分区到期查询失败，保留待重试：{type(exc).__name__}")
                break
            grants = [g for g in due if account and account.embyid
                      and (not g.embyid or g.embyid == account.embyid)]
            keep = {lib for g in active for lib in partition_libs.get(g.partition, [])}
            revoke = {lib for g in grants for lib in partition_libs.get(g.partition, [])}
            hide_targets = sorted(revoke - keep)
            if hide_targets and not await emby.hide_folders_by_names(account.embyid, hide_targets):
                LOGGER.warning(f"分区到期隐藏失败，保留待重试 tg={tg_id}")
                continue
            if not sql_mark_grants_expired([g.id for g in due], now):
                LOGGER.warning(f"分区到期状态写入未确认 tg={tg_id}")
                continue
            if not grants:
                continue

        expired_parts = sorted({g.partition for g in grants})
        expired_parts_text = "、".join(expired_parts)
        if hide_targets:
            hide_targets_text = "、".join(hide_targets)
            notice = (
                "❌ 分区授权到期提醒\n"
                f"到期分区：{expired_parts_text}\n"
                f"已禁用媒体库：{hide_targets_text}"
            )
        else:
            notice = (
                "ℹ️ 分区授权到期提醒\n"
                f"到期分区：{expired_parts_text}\n"
                "本次没有媒体库被禁用（可能仍被其他有效分区覆盖）。"
            )

        try:
            await bot.send_message(tg_id, notice)
        except Exception as e:
            LOGGER.warning(f"分区到期通知发送失败 tg={tg_id}: {type(e).__name__}")
