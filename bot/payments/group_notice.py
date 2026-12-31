"""
付费开通后的群提示。和原来兑换码 / 白名单的群提示发到同一个群（config.group 的第一个，与 sendMessage(send=True) 一致，
不发频道），注册 / 续期 / 体验服的文案和原来兑换码时一模一样，群里都看不出是付费开通的：

- 注册：照搬兑换注册码（exchange.py）的「· 🎟️ 注册码使用 - 某某 [tg] 使用了 码」。
- 续期：照搬兑换续期码的「· 🎟️ 续期码使用 - 某某 [tg] 使用了 码 / · 📅 实时到期 - 时间」。
- 白名单：单独设计的一条（不带 logo）：上下分隔线，中间斜体的随机白名单语录（与兑换商店同一个语录库）+
  「👑 恭喜 某某 晋升 **白名单**」+「永久席位 · 自此不问归期」。白名单码、兑换商店、/prouser 原来的提示不受影响。
- 体验服：照搬体验服码（xserver_code.py）的「· 🧪 体验服码使用 - 某某 使用了 码」。

「码」按原来生成码的格式现拼一串（{logo}-{天数}-Register_ / Renew_ + 10 位随机；体验服 {logo}-{体验服编号}-XREG_ /
-XRNV_ + 10 位随机），再和原来一样把最后 7 位换成 ░。这串码只用来显示、不能兑换；打码后的样子记在订单的
notice_code 上，管理员拿群里看到的码（前缀即可）能反查到订单和用户。
永久商品没有对应的真实码，天数段写 PERMANENT_CODE_DAYS。

提示里不出现金额、订单号、支付方式、商品名。只在订单真正完成（paid -> fulfilled 命中）的那一次发，重复回调、对账重试
不会重复发。发送失败（群没配置、Bot 被禁言等）只记日志，不影响开通（见 service.send_group_message）。
"""
import asyncio
import random
import string
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional

from bot import LOGGER
from bot.func_helper.code_format import format_code
from bot.payments import service

NAME_TIMEOUT_SECONDS = 5
NAME_MAX_LEN = 32
PERMANENT_CODE_DAYS = 3650  # 永久商品拼码时的天数段（真实码没有永久的）
CODE_RAND_LEN = 10  # 与 utils.cr_link_one / rn_link_one、体验服 _emit_codes 的 pwd_create(10) 一致
CODE_MASK_LEN = 7  # 与 exchange.py / xserver_code.py 的 code[:-7] + "░" * 7 一致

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
    """与兑换续期码时一样直接用 datetime 的 str()。"""
    return "-" if ex is None else str(ex)


def _rand(length: int = CODE_RAND_LEN) -> str:
    chars = string.ascii_letters + string.digits
    return "".join(random.choice(chars) for _ in range(length))


def mask_code(code: str) -> str:
    """与 exchange.py / xserver_code.py 一致：最后 7 位换成 ░。"""
    return code[:-CODE_MASK_LEN] + "░" * CODE_MASK_LEN


def _code_days(days: Optional[int]) -> int:
    return PERMANENT_CODE_DAYS if days is None else int(days)


def register_code(logo: str, days: Optional[int]) -> str:
    """打码后的注册码，格式同 utils.cr_link_one：{logo}-{天数}-Register_{10 位随机}。"""
    return mask_code(format_code(logo, "Register", _rand(), _code_days(days)))


def renew_code(logo: str, days: Optional[int]) -> str:
    """打码后的续期码，格式同 utils.rn_link_one：{logo}-{天数}-Renew_{10 位随机}。"""
    return mask_code(format_code(logo, "Renew", _rand(), _code_days(days)))


def xs_code(logo: str, server_id: str, renew: bool) -> str:
    """打码后的体验服码，格式同 xserver_admin._emit_codes：{logo}-{体验服编号}-XREG_ / -XRNV_{10 位随机}。"""
    return mask_code(format_code(logo, "XRNV" if renew else "XREG", _rand(), server_id))


# ---------- 文案（注册 / 续期 / 体验服与原兑换码的群提示逐字一致；白名单单独设计） ----------

def register_text(link: str, tg: int, code: str) -> str:
    return f"· 🎟️ 注册码使用 - {link} [{tg}] 使用了 {code}"


def renew_text(link: str, tg: int, code: str, ex: Optional[datetime]) -> str:
    return f"· 🎟️ 续期码使用 - {link} [{tg}] 使用了 {code}\n· 📅 实时到期 - {_ex_text(ex)}"


WHITELIST_RULE = "✦" + "━" * 14 + "✦"  # 共 16 个字符，手机上不折行
_OPEN_QUOTES = "「『“‘\"'《〈"


def _quoted(wh_msg: str) -> str:
    """语录自己已经带引号就原样用，否则套「」。"""
    return wh_msg if wh_msg[:1] in _OPEN_QUOTES else f"「{wh_msg}」"


def whitelist_text(link: str, wh_msg: str = "") -> str:
    """付费白名单的群提示。斜体用 Pyrogram Markdown 的 __…__（单个 _ 不是斜体）；取不到语录时省掉语录那一段。"""
    wh_msg = (wh_msg or "").strip()
    quote = f"__{_quoted(wh_msg)}__\n\n" if wh_msg else ""
    return (f"{WHITELIST_RULE}\n{quote}"
            f"👑 恭喜 {link} 晋升 **白名单**\n"
            f"永久席位 · 自此不问归期\n"
            f"{WHITELIST_RULE}")


def xs_text(link: str, code: str) -> str:
    return f"· 🧪 体验服码使用 - {link} 使用了 {code}"


# ---------- 发送（一律不抛异常） ----------

async def _send(build: Callable[[str], str], tg: int, what: str) -> bool:
    try:
        text = build(await user_link(tg))
    except Exception as e:  # noqa: BLE001
        LOGGER.warning(f"群提示生成失败 {what} tg={tg}: {type(e).__name__}")
        return False
    return await service.send_group_message(text, what=f"{what} tg={tg}")


def _remember_code(out_trade_no: Optional[str], code: str) -> None:
    """把群里显示的码记到订单上（管理员按群里看到的码反查订单用）。尽力而为，失败只记日志、照常发提示。"""
    if not out_trade_no:
        return
    try:
        from bot.sql_helper import sql_pay_order
        sql_pay_order.set_notice_code(out_trade_no, code)
    except Exception as e:  # noqa: BLE001
        LOGGER.warning(f"记录群提示码失败: {type(e).__name__}")


async def announce_register(tg: int, days: Optional[int], out_trade_no: Optional[str] = None) -> bool:
    code = register_code(_logo(), days)
    _remember_code(out_trade_no, code)
    return await _send(lambda link: register_text(link, tg, code), tg, "付费注册")


async def announce_renew(tg: int, days: Optional[int], ex: Optional[datetime],
                         out_trade_no: Optional[str] = None) -> bool:
    code = renew_code(_logo(), days)
    _remember_code(out_trade_no, code)
    return await _send(lambda link: renew_text(link, tg, code, ex), tg, "付费续期")


async def announce_whitelist(tg: int) -> bool:
    return await _send(lambda link: whitelist_text(link, _wh_msg()), tg, "付费白名单")


async def announce_xs(tg: int, server_id: str, renew: bool, out_trade_no: Optional[str] = None) -> bool:
    """renew 按订单开通动作（体验服续期）定：原来续期码在没号时转成资格，群里也照样显示 XRNV 码。"""
    code = xs_code(_logo(), server_id, renew)
    _remember_code(out_trade_no, code)
    return await _send(lambda link: xs_text(link, code), tg, "付费体验服")
