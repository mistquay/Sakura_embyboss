"""
付费开通后的群提示。和原来兑换码 / 白名单的群提示发到同一个群（config.group 的第一个，与 sendMessage(send=True) 一致，
不发频道），写法照搬原有提示，只把「使用了 xxx 码」换成「购买」：

- 注册：原来是兑换注册码时发「· 🎟️ 注册码使用 - 某某 [tg] 使用了 码」；付费注册在账号建好（订单完成）时发
  「· 🎟️ 购买注册 - 某某 [tg] 已开通账户」。
- 续期：原来是「· 🎟️ 续期码使用 - 某某 [tg] 使用了 码 / · 📅 实时到期 - 时间」；付费续期发
  「· 🎟️ 购买续期 - 某某 [tg] 续期 N 天 / · 📅 实时到期 - 时间」。
- 白名单：照搬「兑换商店」兑换白名单时转发到群里的那条：随机白名单语录 +「🎉 恭喜 某某 今日晋升，<logo>白名单」。
- 体验服：原来是「· 🧪 体验服码使用 - 某某 使用了 码」；付费发「· 🧪 购买体验服 - 某某 获得 X 开号资格 N 天」或
  「… X 体验号续期 N 天」。

提示里不出现金额、订单号、支付方式、商品名。只在订单真正完成（paid -> fulfilled 命中）的那一次发，重复回调、对账重试
不会重复发。发送失败（群没配置、Bot 被禁言等）只记日志，不影响开通（见 service.send_group_message）。
"""
import asyncio
import random
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional

from bot import LOGGER
from bot.func_helper.renew_rule import PERMANENT_EX
from bot.payments import service

NAME_TIMEOUT_SECONDS = 5
NAME_MAX_LEN = 32

NameResolver = Callable[[int], Awaitable[Any]]


async def _default_name_resolver(tg: int) -> Optional[str]:
    import bot as bot_pkg  # 延迟导入：测试和导入期不创建 Pyrogram Client
    chat = await bot_pkg.bot.get_chat(tg)
    return getattr(chat, "first_name", None)


_name_resolver: Optional[NameResolver] = _default_name_resolver


def set_name_resolver(fn: Optional[NameResolver]) -> Optional[NameResolver]:
    global _name_resolver
    old, _name_resolver = _name_resolver, fn
    return old


def _clean_name(name: Any) -> str:
    """去掉会打断 Markdown 链接的字符，截断。"""
    text = "" if name is None else str(name)
    for ch in "[]()`*_\r\n":
        text = text.replace(ch, "")
    return text.strip()[:NAME_MAX_LEN]


async def user_link(tg: int) -> str:
    """[TG 名字](tg://user?id=tg)；取不到名字时用 tg 号。"""
    name = None
    fn = _name_resolver
    if fn is not None:
        try:
            name = await asyncio.wait_for(fn(tg), timeout=NAME_TIMEOUT_SECONDS)
        except Exception as e:  # noqa: BLE001
            LOGGER.info(f"群提示取用户名字失败 tg={tg}: {type(e).__name__}")
    return f"[{_clean_name(name) or tg}](tg://user?id={tg})"


def _wh_msg() -> str:
    try:
        from bot.schemas import Yulv
        return random.choice(Yulv.load_yulv().wh_msg)
    except Exception as e:  # noqa: BLE001
        LOGGER.info(f"读取白名单语录失败: {type(e).__name__}")
        return ""


def _logo() -> str:
    import bot as bot_pkg
    return str(getattr(getattr(bot_pkg, "ranks", None), "logo", "") or "")


def _ex_text(ex: Optional[datetime]) -> str:
    if ex is None:
        return "-"
    if ex >= PERMANENT_EX:
        return "永久"
    return ex.strftime("%Y-%m-%d %H:%M:%S")


# ---------- 文案 ----------

def register_text(link: str, tg: int) -> str:
    return f"· 🎟️ 购买注册 - {link} [{tg}] 已开通账户"


def renew_text(link: str, tg: int, days: Optional[int], ex: Optional[datetime]) -> str:
    what = "续期为永久" if days is None else f"续期 {days} 天"
    return f"· 🎟️ 购买续期 - {link} [{tg}] {what}\n· 📅 实时到期 - {_ex_text(ex)}"


def whitelist_text(link: str, wh_msg: str = "", logo: str = "") -> str:
    head = f"**{wh_msg}**\n\n" if wh_msg else ""
    return f"{head}🎉 恭喜 {link} 今日晋升，{logo}白名单"


def xs_text(link: str, server_name: str, effect: str, days: Optional[int]) -> str:
    if effect == "renewed":
        return f"· 🧪 购买体验服 - {link} {server_name} 体验号续期 {days} 天"
    return f"· 🧪 购买体验服 - {link} 获得 {server_name} 开号资格 {days} 天"


# ---------- 发送（一律不抛异常） ----------

async def _send(build: Callable[[str], str], tg: int, what: str) -> bool:
    try:
        text = build(await user_link(tg))
    except Exception as e:  # noqa: BLE001
        LOGGER.warning(f"群提示生成失败 {what} tg={tg}: {type(e).__name__}")
        return False
    return await service.send_group_message(text, what=f"{what} tg={tg}")


async def announce_register(tg: int) -> bool:
    return await _send(lambda link: register_text(link, tg), tg, "付费注册")


async def announce_renew(tg: int, days: Optional[int], ex: Optional[datetime]) -> bool:
    return await _send(lambda link: renew_text(link, tg, days, ex), tg, "付费续期")


async def announce_whitelist(tg: int) -> bool:
    return await _send(lambda link: whitelist_text(link, _wh_msg(), _logo()), tg, "付费白名单")


async def announce_xs(tg: int, server_name: str, effect: str, days: Optional[int]) -> bool:
    return await _send(lambda link: xs_text(link, server_name, effect, days), tg, "付费体验服")
