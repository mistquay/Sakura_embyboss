#! /usr/bin/python3
# -*- coding: utf-8 -*-
"""
xserver（体验服等旁路扩展服务器）服务层。

设计红线：不修改 embyservice 主流程与任何原有表结构。
- Embyservice 的 Singleton 元类按 (cls, url, api_key) 缓存实例，
  XserverService 通过 _build() 绕开元类，实例生命周期由本模块 registry 管理。
- 建号策略（隐藏库/连接数限制）使用各 xserver 自己的配置，不引用全局 emby_block。
"""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Dict, Optional, Tuple, Union

from bot import bot, config, LOGGER
from bot.func_helper.emby import Embyservice, create_policy, pwd_policy
from bot.func_helper.msg_utils import sendMessage
from bot.func_helper.utils import pwd_create
from bot.schemas import Xserver


class XserverService(Embyservice):
    """一台扩展emby服务器的操作服务，自带展示线路/前缀/独立策略配置。"""

    def __init__(self, xc: Xserver):
        super().__init__(xc.url, xc.api)
        self.server_id = xc.id
        self.xc = xc
        self._retired = False
        self._requests = 0
        self._session_loop = None

    @asynccontextmanager
    async def session(self):
        self._session_loop = asyncio.get_running_loop()
        self._requests += 1
        try:
            async with super().session() as session:
                yield session
        finally:
            self._requests -= 1
            if self._retired and not self._requests:
                await self._close_idle()

    async def _close_idle(self):
        if not self._requests and self._session is not None:
            session, self._session = self._session, None
            await session.close()

    def retire(self):
        """停用或更换地址后，等原来使用连接池的请求结束再关闭。"""
        self._retired = True
        loop = self._session_loop
        if not self._requests and loop and loop.is_running():
            loop.call_soon_threadsafe(lambda: loop.create_task(self._close_idle()))

    def ensure_ready(self):
        """首次使用时把 config 的双池名额种子写入 quota 表（幂等）"""
        from bot.sql_helper.sql_xserver import xquota_ensure
        xquota_ensure(self.server_id, self.xc.all_user, self.xc.all_user_open)

    async def emby_create_x(self, name: str, days: int,
                            password: Optional[str] = None) -> Union[Tuple[str, str, datetime], bool]:
        """
        在扩展服务器上创建账号：登录密码可由调用方指定（一键开号复制主服凭据）。
        安全码 pwd2 由调用方自行落库（仅存 bot 数据库，不发往 emby）。
        :return: (emby_id, 登录密码, 到期时间) 或 False
        """
        user_id = None
        completed = False
        try:
            expiry_date = datetime.now() + timedelta(days=days)

            result = await self._request('POST', '/emby/Users/New', json={"Name": name})
            if not result.success:
                LOGGER.error(f"【xserver:{self.xc.id}】创建用户失败 {name}: {result.error}")
                return False
            user_id = result.data.get("Id")
            if not user_id:
                LOGGER.error(f"【xserver:{self.xc.id}】无法获取用户ID: {name}")
                return False

            new_pwd = password if password else await pwd_create(8)
            result = await self._request('POST', f'/emby/Users/{user_id}/Password',
                                         json=pwd_policy(user_id, new=new_pwd))
            if not result.success:
                LOGGER.error(f"【xserver:{self.xc.id}】设置密码失败 {name}: {result.error}")
                return False

            # 各 xserver 自己的隐藏库与连接数限制，不污染主服策略
            block = list(self.xc.block_libs or []) + ['播放列表']
            policy = create_policy(False, False, limit=self.xc.limit, block=block)
            result = await self._request('POST', f'/emby/Users/{user_id}/Policy', json=policy)
            if not result.success:
                LOGGER.error(f"【xserver:{self.xc.id}】设置策略失败 {name}: {result.error}")
                return False

            try:
                if self.xc.block_libs:
                    hide_ok = await self.hide_folders_by_names(user_id, list(self.xc.block_libs))
                    if not hide_ok:
                        LOGGER.warning(f"【xserver:{self.xc.id}】隐藏媒体库失败: {user_id}（不影响建号）")
            except Exception as e:
                LOGGER.error(f"【xserver:{self.xc.id}】隐藏媒体库异常 {name}({user_id}): {e}")

            LOGGER.info(f"【xserver:{self.xc.id}】成功创建用户: {name} (ID: {user_id})")
            completed = True
            return user_id, new_pwd, expiry_date
        except Exception as e:
            LOGGER.error(f"【xserver:{self.xc.id}】创建用户异常：{type(e).__name__}")
            return False
        finally:
            if user_id and not completed and not await self.emby_del(user_id):
                LOGGER.error(f"【xserver:{self.xc.id}】初始化失败且回滚失败，需人工核对 ID={user_id}")

    async def x_delete(self, emby_id: str) -> bool:
        """远端删号（到期回收/用户注销/管理员删除共用）"""
        ok = await self.emby_del(emby_id)
        if not ok:
            LOGGER.warning(f"【xserver:{self.xc.id}】远端删号失败 emby_id={emby_id}")
        return ok


# ---------------- registry ----------------

_registry: Dict[str, XserverService] = {}
# 记录构造时的 (url, api)，用于感知 config 热更新
_signature: Dict[str, Tuple[str, str]] = {}


def _build(xc: Xserver) -> XserverService:
    """绕开 Embyservice 的 Singleton 元类缓存构造实例。

    元类以 (cls, 构造参数) 为键，而 Xserver 是 pydantic 模型（不可哈希），
    且热更新时缓存会返回携带旧 url/api 的实例。因此这里直接 __new__ + __init__，
    实例生命周期由本模块 _registry 按 server_id 管理。
    """
    inst = XserverService.__new__(XserverService)
    XserverService.__init__(inst, xc)
    return inst


def _cfg_of(server_id: str) -> Optional[Xserver]:
    for xc in config.xservers or []:
        if xc.id == server_id:
            return xc
    return None


def _retire(server_id: str):
    service = _registry.pop(server_id, None)
    _signature.pop(server_id, None)
    if service is not None:
        service.retire()


def get_service(server_id: str) -> Optional[XserverService]:
    """按 id 取（并惰性构造）扩展服务器服务；未配置/未启用返回 None"""
    xc = _cfg_of(server_id)
    if xc is None or not xc.enable:
        _retire(server_id)
        return None
    sig = (xc.url, xc.api)
    svc = _registry.get(server_id)
    if svc is None or _signature.get(server_id) != sig:
        _retire(server_id)
        svc = _build(xc)
        _registry[server_id] = svc
        _signature[server_id] = sig
    else:
        svc.xc = xc
    svc.ensure_ready()
    return svc


def enabled_servers() -> list:
    servers = [xc for xc in (config.xservers or []) if xc.enable]
    for sid in set(_registry).difference(xc.id for xc in servers):
        _retire(sid)
    return servers


def xserver_lines() -> str:
    """给用户展示的线路文本（所有启用的扩展服务器）"""
    return '\n'.join(f"{xc.name} | {xc.line}" for xc in enabled_servers())


async def notify_xserver_opened(xc: Xserver, tg: int, first_name: str):
    """向主授权群发送脱敏的体验服开号通知。"""
    text = f'🎉 恭喜 [{first_name}](tg://user?id={tg}) 成功开通「{xc.name}」账号！'
    await _send_group_notice(text, tg)


async def notify_xserver_deleted(xc: Xserver, tg: int, reason: str,
                                 first_name: Optional[str] = None):
    """向主授权群发送脱敏的体验服删号通知。"""
    if not first_name:
        try:
            user = await bot.get_users(tg)
            first_name = user.first_name
        except Exception as e:
            LOGGER.warning(f'【xserver群通知】获取用户名字失败 tg={tg}: {e}')
    text = (f'🗑️ [{first_name or tg}](tg://user?id={tg}) 的「{xc.name}」账号已删除'
            f'（{reason}），名额已释放。')
    await _send_group_notice(text, tg)


async def _send_group_notice(text: str, tg: int):
    """群通知失败不反向影响账号事务。"""
    try:
        result = await sendMessage(None, text, send=True)
        if isinstance(result, str):
            LOGGER.warning(f'【xserver群通知】发送失败 tg={tg}: {result}')
    except Exception as e:
        LOGGER.warning(f'【xserver群通知】发送异常 tg={tg}: {e}')
