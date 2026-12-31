import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from bot import LOGGER, _open, emby_line, config, schedall
from bot.func_helper.concurrency import get_user_lock
from bot.func_helper.emby import emby
from bot.func_helper.fix_bottons import re_create_ikb
from bot.func_helper.msg_utils import editMessage, sendMessage
from bot.func_helper.utils import tem_adduser
from bot.sql_helper.sql_emby import sql_update_emby, Emby, sql_get_emby_by_tg

@dataclass
class RegisterJob:
    user_id: int
    username: str
    pwd2: str
    stats: bool
    days: int
    status_message: object
    # 付费注册：已付款订单号。付款前已检查过注册名额，这里跳过名额 / 排队上限 / 注册资格检查
    paid_order: Optional[str] = None
    # 入队时是否占用了注册名额（付费任务不占），worker 结束时据此释放
    reserved_slot: bool = False


class RegisterQueueManager:
    def __init__(self):
        self._queue: asyncio.Queue[RegisterJob] = asyncio.Queue()
        self._workers: list[asyncio.Task] = []
        self._busy_users: set[int] = set()
        self._reserved_slots = 0
        self._lock = asyncio.Lock()
        self._active_jobs = 0

    def _configured_worker_count(self) -> int:
        return max(1, int(getattr(_open, "register_worker_count", 5) or 5))

    def _configured_queue_limit(self) -> int:
        return max(1, int(getattr(_open, "register_queue_limit", 100) or 100))

    def _remaining_slot_count_locked(self) -> int:
        return max(0, int(_open.all_user) - int(_open.tem or 0))

    def _max_waiting_queue_size_locked(self) -> int:
        remaining_after_active = self._remaining_slot_count_locked() - self._active_jobs
        return max(0, min(self._configured_queue_limit(), remaining_after_active))

    async def ensure_started(self):
        async with self._lock:
            self._workers = [task for task in self._workers if not task.done()]
            missing = self._configured_worker_count() - len(self._workers)
            for index in range(missing):
                task = asyncio.create_task(self._worker_loop(index), name=f"register-worker-{index}")
                self._workers.append(task)

    async def is_user_busy(self, user_id: int) -> bool:
        async with self._lock:
            return user_id in self._busy_users

    async def enqueue(self, job: RegisterJob) -> tuple[bool, str, Optional[int]]:
        await self.ensure_started()
        async with self._lock:
            if job.user_id in self._busy_users:
                return False, "duplicate", None
            if not job.paid_order:
                current_tem = int(_open.tem or 0)
                if current_tem + self._reserved_slots >= _open.all_user:
                    return False, "slot_full", None
                if self._queue.qsize() >= self._max_waiting_queue_size_locked():
                    return False, "queue_full", None

            ahead = self._active_jobs + self._queue.qsize()
            self._busy_users.add(job.user_id)
            if not job.paid_order:
                self._reserved_slots += 1
                job.reserved_slot = True
            await self._queue.put(job)
            return True, "queued", ahead + 1

    async def _worker_loop(self, worker_index: int):
        while True:
            job = await self._queue.get()
            async with self._lock:
                self._active_jobs += 1

            try:
                await self._process_job(job)
            except Exception as e:
                LOGGER.error(f"注册队列worker异常[{worker_index}]: {type(e).__name__}")
                try:
                    await self._safe_edit(job.status_message, "❌ 注册任务执行异常，请稍后重试。", re_create_ikb)
                except Exception as notice_error:
                    LOGGER.warning(f"注册异常通知未送达: {type(notice_error).__name__}")
            finally:
                async with self._lock:
                    self._active_jobs = max(0, self._active_jobs - 1)
                    self._busy_users.discard(job.user_id)
                    if job.reserved_slot:
                        self._reserved_slots = max(0, self._reserved_slots - 1)
                self._queue.task_done()

    async def _process_job(self, job: RegisterJob):
        async with get_user_lock(job.user_id):
            current = sql_get_emby_by_tg(job.user_id)
            if not current:
                return await self._safe_edit(job.status_message, "⚠️ 数据库没有你，请重新 /start录入")
            if current.embyid:
                return await self._safe_edit(job.status_message, "💦 你已经有账户啦！请勿重复注册。")
            uses_credit = not job.paid_order and not job.stats
            if uses_credit and (job.days <= 0 or int(current.us or 0) < job.days):
                return await self._safe_edit(job.status_message, "🤖 当前没有可用注册资格，请重新领取注册码后再试。")
            if not job.paid_order and _open.tem >= _open.all_user:
                return await self._safe_edit(
                    job.status_message,
                    f'**🚫 很抱歉，剩余可注册总数({_open.tem})，已达总注册限制({_open.all_user})。**',
                )

            await self._safe_edit(
                job.status_message,
                f'🆗 已进入处理\n\n用户名：**{job.username}**  安全码：**{job.pwd2}** \n\n__正在为您初始化账户，更新用户策略__......',
            )

            data = await emby.emby_create(name=job.username, days=job.days)
            if not data:
                return await self._safe_edit(
                    job.status_message,
                    '**- ❎ 已有此账户名，请重新输入注册\n- ❎ 或检查有无特殊字符\n- ❎ 或emby服务器连接不通，会话已结束！**',
                    re_create_ikb,
                )

            pwd = data[1]
            eid = data[0]
            ex = data[2]

            refreshed = sql_get_emby_by_tg(job.user_id)
            if (not refreshed or refreshed.embyid
                    or (uses_credit and int(refreshed.us or 0) < job.days)):
                await self._rollback_created_account(job.user_id, eid, "创建后检测到账户状态已变化")
                return await self._safe_edit(job.status_message, '⚠️ 账户状态已变化，请重新打开面板确认。')

            if job.paid_order:
                updated, ex = self._complete_paid_register(job, eid, pwd, ex)
            else:
                match = (Emby.tg == job.user_id) & (Emby.embyid == refreshed.embyid)
                credit = {}
                if uses_credit:
                    # 管理员调额可以在另一个线程提交。按锁定后的可用天数扣除本次资格。
                    match &= Emby.us >= job.days
                    credit["us"] = Emby.us - job.days
                updated = sql_update_emby(
                    match,
                    embyid=eid,
                    name=job.username,
                    pwd=pwd,
                    pwd2=job.pwd2,
                    lv='b',
                    cr=datetime.now(),
                    ex=ex,
                    **credit,
                )

            if not updated:
                # COMMIT 回包丢失时，先用新连接等原事务结束，再判断是否真的需要删号。
                try:
                    saved = sql_get_emby_by_tg(job.user_id, raise_on_error=True, for_update=True)
                except Exception:
                    LOGGER.error(f"注册提交结果待人工核实，保留远端账户 tg={job.user_id} emby_id={eid}")
                    return await self._safe_edit(job.status_message, "⚠️ 账户状态待核实，请联系管理员。")
                if not saved or saved.embyid != eid:
                    await self._rollback_created_account(job.user_id, eid, "创建后写入数据库失败")
                    return await self._safe_edit(job.status_message, "❌ 账户初始化失败，请稍后重试。")
                ex = saved.ex

            tem_adduser()

            whitelist = bool(job.paid_order) and getattr(sql_get_emby_by_tg(job.user_id), "lv", None) == 'a'
            if whitelist:
                ex_text = '白名单用户，无到期时间'
            elif schedall.check_ex:
                ex_text = ex.strftime("%Y-%m-%d %H:%M:%S")
            elif schedall.low_activity:
                ex_text = f'__若{config.activity_check_days}天无观看将封禁__'
            else:
                ex_text = '__无需保号，放心食用__'

            await self._safe_edit(
                job.status_message,
                f'**▎创建用户成功🎉**\n\n'
                f'· 用户名称 | `{job.username}`\n'
                f'· 用户密码 | `{pwd}`\n'
                f'· 安全密码 | `{job.pwd2}`（仅发送一次）\n'
                f'· 到期时间 | `{ex_text}`\n'
                f'· 当前线路：\n'
                f'{emby_line}\n\n'
                f'**·【服务器】 - 查看线路和密码**',
            )
            if job.paid_order:
                # 付费开号：和兑换注册码一样往群里发提示（白名单商品发白名单提示）；失败只记日志
                from bot.payments.fulfill import announce_paid_register
                await announce_paid_register(job.paid_order, job.user_id)

    @staticmethod
    def _complete_paid_register(job: RegisterJob, emby_id: str, pwd: str, ex):
        """付费注册：写 emby 行和订单 paid -> fulfilled 在同一事务里完成。"""
        from bot.payments.fulfill import complete_paid_register
        ok, reason, ex_final = complete_paid_register(job.paid_order, job.user_id, emby_id, job.username, pwd,
                                                      job.pwd2, ex)
        if not ok:
            LOGGER.warning(f"付费注册写库未完成: tg={job.user_id}, order={job.paid_order}, reason={reason}")
            return False, ex
        return True, ex_final

    async def _safe_edit(self, message, text: str, buttons=None):
        result = await editMessage(message, text, buttons)
        if result is True:
            return True
        return await sendMessage(message, text, buttons=buttons)

    async def _rollback_created_account(self, user_id: int, emby_id: str, reason: str):
        LOGGER.warning(f"注册队列回滚远端账户: tg={user_id}, emby_id={emby_id}, reason={reason}")
        try:
            deleted = await emby.emby_del(emby_id=emby_id)
            if not deleted:
                LOGGER.error(f"注册队列回滚失败: tg={user_id}, emby_id={emby_id}")
        except Exception as e:
            LOGGER.error(f"注册队列回滚异常: tg={user_id}, emby_id={emby_id}, error={type(e).__name__}")


_register_queue_manager: Optional[RegisterQueueManager] = None


def get_register_queue_manager() -> RegisterQueueManager:
    global _register_queue_manager
    if _register_queue_manager is None:
        _register_queue_manager = RegisterQueueManager()
    return _register_queue_manager
