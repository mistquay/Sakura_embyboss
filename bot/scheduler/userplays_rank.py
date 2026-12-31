import math
import cn2an
from datetime import datetime, timezone, timedelta

from bot import bot, bot_photo, group, sakura_b, LOGGER, ranks, _open 
from bot.func_helper.emby import emby
from bot.func_helper.utils import convert_to_beijing_time, convert_s, cache, get_users, tem_deluser
from bot.sql_helper import Session
from bot.func_helper.concurrency import get_user_lock
from bot.sql_helper.sql_emby import sql_get_emby_by_tg, sql_credit_playback, Emby, sql_update_emby
from bot.func_helper.fix_bottons import plays_list_button


class Uplaysinfo:
    client = emby

    @classmethod
    @cache.memoize(ttl=120)
    async def users_playback_list(cls, days):
        try:
            play_list = await emby.emby_cust_commit(emby_id=None, days=days, method='sp')
        except Exception as e:
            print(f"Error fetching playback list: {e}")
            return None, 1, 1

        if play_list is None:
            return None, 1, 1

        with Session() as session:
            # 更高效地查询 Emby 表的数据
            result = (session.query(Emby.tg, Emby.name)
                      .filter(Emby.name.isnot(None)).all())

        if not result:
            return None, 1, []

        total_pages = math.ceil(len(play_list) / 10)
        members = await get_users()
        members_dict = {}

        for record in result:
            members_dict[record.name] = {
                "name": members.get(record.tg, record.name),
                "tg": record.tg,
            }

        rank_medals = ["🥇", "🥈", "🥉", "🏅"]
        rank_points = [1000, 900, 800, 700, 600, 500, 400, 300, 200, 100]

        pages_data = []
        leaderboard_data = []

        for page_number in range(1, total_pages + 1):
            start_index = (page_number - 1) * 10
            end_index = start_index + 10
            page_data = f'**▎🏆{ranks.logo} {days} 天观影榜**\n\n'

            for rank, play_record in enumerate(play_list[start_index:end_index], start=start_index + 1):
                medal = rank_medals[rank - 1] if rank < 4 else rank_medals[3]
                member_info = members_dict.get(play_record[0], None)

                if not member_info or not member_info["tg"]:
                    emby_name = play_record[0] + ' (未绑定Bot)'
                    tg = 'None'
                else:
                    emby_name = member_info["name"]
                    tg = member_info["tg"]

                    # 计算积分
                    points = rank_points[rank - 1] + (int(play_record[1]) // 60) if rank <= 10 else (
                                int(play_record[1]) // 60)
                    leaderboard_data.append((member_info["tg"], f'{medal}{emby_name}', points))

                formatted_time = await convert_s(int(play_record[1]))
                page_data += f'{medal}**第{cn2an.an2cn(rank)}名** | [{emby_name}](https://www.google.com/search?q={tg})\n' \
                             f'  观影时长 | {formatted_time}\n'

            page_data += f'\n#UPlaysRank {datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")}'
            pages_data.append(page_data)

        return pages_data, total_pages, leaderboard_data

    @staticmethod
    async def user_plays_rank(days=7, uplays=True):
        a, n, ls = await Uplaysinfo.users_playback_list(days)
        if not a:
            return await bot.send_photo(chat_id=group[0], photo=bot_photo,
                                        caption=f'🍥 获取过去{days}天UserPlays失败了嘤嘤嘤 ~ 手动重试 ')
        play_button = await plays_list_button(n, 1, days)
        send = await bot.send_photo(chat_id=group[0], photo=bot_photo, caption=a[0], reply_markup=play_button)
        if uplays and _open.uplays:
            if sql_credit_playback(ls):
                text = f'**自动将观看时长转换为{sakura_b}**\n\n'
                for tg, name, points in ls:
                    text += f'[{name}](tg://user?id={tg}) 获得了 {points} {sakura_b}奖励\n'
                n = 4096
                chunks = [text[i:i + n] for i in range(0, len(text), n)]
                for c in chunks:
                    await bot.send_message(chat_id=group[0],
                                           text=c + f'\n⏱️ 当前时间 - {datetime.now().strftime("%Y-%m-%d")}')
                LOGGER.info(f'【userplayrank】观影奖励已入账 {len(ls)} 人')
            else:
                await send.reply(f'**🎂！！！为用户增加{sakura_b}出错啦** @工程师看看吧~ ')
                LOGGER.error(f'【userplayrank】：-？失败 数据库执行批量操作{ls}')

    @staticmethod
    async def check_low_activity():
        now = datetime.now(timezone(timedelta(hours=8)))
        success, users = await emby.users()
        if not success or not isinstance(users, list):
            return await bot.send_message(chat_id=group[0], text='⭕ 调用emby api失败')
        from bot import config
        activity_check_days = config.activity_check_days
        msg = f'正在执行**{activity_check_days}天活跃检测**...\n'
        # 分页重叠时同一 ID 可能同时出现新旧记录。先合并，再执行不可逆的清理。
        latest = {}
        for user in users:
            eid = user.get("Id") if isinstance(user, dict) else None
            if not isinstance(eid, str) or not eid:
                continue
            try:
                ac_date = convert_to_beijing_time(user.get("LastActivityDate"))
            except (TypeError, ValueError, OverflowError):
                LOGGER.warning("【活跃检测】缺少有效的 LastActivityDate，跳过")
                latest[eid] = None
                continue
            if eid not in latest or (latest[eid] is not None and ac_date > latest[eid]):
                latest[eid] = ac_date
        # embyid 没有索引。只扫一次绑定表，白名单等其他等级也参与重号判断。
        cutoffs = {'b': now - timedelta(days=activity_check_days), 'c': now - timedelta(days=15)}
        try:
            with Session() as session:
                rows = session.query(Emby.tg, Emby.embyid, Emby.lv).filter(Emby.embyid.isnot(None)).all()
        except Exception as exc:
            LOGGER.warning(f"【活跃检测】读取绑定失败，跳过本轮：{type(exc).__name__}")
            return
        bindings = {}
        for row in rows:
            bindings[row.embyid] = None if row.embyid in bindings else row
        for eid, ac_date in latest.items():
            candidate = bindings.get(eid)
            if not candidate or candidate.lv not in cutoffs or ac_date is None or ac_date >= cutoffs[candidate.lv]:
                continue
            async with get_user_lock(candidate.tg):
                e = sql_get_emby_by_tg(candidate.tg)
                if not e or e.embyid != eid or e.lv != candidate.lv:
                    continue
                match = (Emby.tg == e.tg) & (Emby.embyid == eid) & (Emby.lv == e.lv)
                if e.lv == 'c':
                    if await emby.emby_del(emby_id=e.embyid):
                        if not sql_update_emby(match, embyid=None, name=None, pwd=None, pwd2=None, lv='d',
                                               cr=None, ex=None):
                            LOGGER.error(f'【活跃检测】远端已删除，本地清理失败 tg={e.tg}')
                            continue
                        tem_deluser()
                        msg += f'**🔋活跃检测** - [{e.name}](tg://user?id={e.tg})\n#id{e.tg} 禁用后未解禁，已执行删除。\n\n'
                        LOGGER.info(f"【活跃检测】- 删除账户 {e.name} #id{e.tg}")
                    else:
                        msg += f'**🔋活跃检测** - [{e.name}](tg://user?id={e.tg})\n#id{e.tg} 禁用后未解禁，执行删除失败。\n\n'
                        LOGGER.info(f"【活跃检测】- 删除账户失败 {e.name} #id{e.tg}")
                elif e.lv == 'b':
                    if await emby.emby_change_policy(emby_id=e.embyid, disable=True):
                        if not sql_update_emby(match, lv='c'):
                            LOGGER.error(f'【活跃检测】远端已禁用，本地更新失败 tg={e.tg}')
                            continue
                        msg += f"**🔋活跃检测** - [{e.name}](tg://user?id={e.tg})\n#id{e.tg} {activity_check_days}天未活跃，禁用\n\n"
                        LOGGER.info(f"【活跃检测】- 禁用账户 {e.name} #id{e.tg}：{activity_check_days}天未活跃")
                    else:
                        msg += f"**🎂活跃检测** - [{e.name}](tg://user?id={e.tg})\n{activity_check_days}天未活跃，禁用失败啦！检查emby连通性\n\n"
                        LOGGER.info(f"【活跃检测】- 禁用账户 {e.name} #id{e.tg}：禁用失败啦！检查emby连通性")
        msg += '**活跃检测结束**\n'
        n = 1000
        chunks = [msg[i:i + n] for i in range(0, len(msg), n)]
        for c in chunks:
            await bot.send_message(chat_id=group[0], text=c + f'**{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}**')
