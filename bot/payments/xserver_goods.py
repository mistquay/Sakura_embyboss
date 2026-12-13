"""
体验服商品（购买体验服开号资格 / 体验服续期）的下单前检查和面板辅助。

原则：商品只负责发资格或加时长，付款后等于自动兑换一张体验服开号资格码 / 续期码；
开号走体验服现有面板，到期删除、跟随主服封禁和删号、每人一次等规则一律不变。

- 主服没有账号也能买（开号时走开放池）；主服被禁用（lv=c）不能买（在 service.check_buyer 统一拦）。
- 体验服注册：付款前检查一次用户所在名额池还有空位（开号那一刻才真正占名额）。
- 体验服续期：被封印的体验号不卖续期，提示联系管理员。
- 在购买黑名单里（退款 / 拒付后被管理员拉黑）：不能买任何体验服商品。
- 体验服设了「每人一次」且用户在这台服开过号：照常可以买（资格随时可买、可兑换），
  但下单前提示「购买后无法开号」。
"""
from typing import List, Optional, Tuple

from bot.sql_helper.sql_pay import (ACTION_XS_REGISTER, ACTION_XS_RENEW, KIND_XS_ANY, KIND_XS_REGISTER,
                                    KIND_XS_RENEW, PayProduct)

REOPEN_WARNING = "⚠️ 本服每人限开一次，你已开过，购买后无法开号。"
BLOCKED_TEXT = "暂时不能购买体验服商品，如有疑问请联系管理员。"


def is_blocked(tg: int) -> bool:
    """在购买黑名单里（退款 / 拒付后被拉黑）：不能再买任何体验服商品。"""
    from bot.sql_helper.sql_pay import is_blacklisted
    return is_blacklisted(tg)


class XsRefused(Exception):
    """体验服商品不能买的原因（可直接展示给用户）。"""


def xs_config(server_id: Optional[str]):
    """已启用的体验服配置；未配置或停用返回 None。"""
    import bot
    for xc in (getattr(getattr(bot, "config", None), "xservers", None) or []):
        if xc.id == server_id and xc.enable:
            return xc
    return None


def enabled_xservers() -> list:
    import bot
    return [xc for xc in (getattr(getattr(bot, "config", None), "xservers", None) or []) if xc.enable]


def xs_account(server_id: str, tg: int):
    from bot.sql_helper.sql_xserver import xacc_get
    return xacc_get(server_id, tg)


def has_xs_account(server_id: str, tg: int) -> bool:
    a = xs_account(server_id, tg)
    return bool(a and a.embyid)


def resolve_xs_action(kind: str, has_account: bool) -> Optional[str]:
    if kind == KIND_XS_REGISTER:
        return None if has_account else ACTION_XS_REGISTER
    if kind == KIND_XS_RENEW:
        return ACTION_XS_RENEW if has_account else None
    if kind == KIND_XS_ANY:
        return ACTION_XS_RENEW if has_account else ACTION_XS_REGISTER
    return None


def reopen_blocked(server_id: str, tg: int) -> bool:
    """这台服设了「每人一次」且该用户开过号：买到的资格在这台服开不了号。"""
    from bot.sql_helper.sql_xserver import xhist_has_opened
    xc = xs_config(server_id)
    return bool(xc is not None and not xc.allow_reopen and xhist_has_opened(server_id, tg))


def _pool_has_room(server_id: str, main_user) -> bool:
    from bot.sql_helper.sql_xserver import (POOL_MAIN, POOL_OPEN, xquota_get, xquota_pool_total,
                                            xquota_pool_used)
    pool = POOL_MAIN if (main_user is not None and main_user.embyid) else POOL_OPEN
    q = xquota_get(server_id)
    return bool(q is not None and xquota_pool_used(q, pool) < xquota_pool_total(q, pool))


def check_xs_buyer(user, product: PayProduct) -> str:
    """体验服商品的下单前检查（主服禁用已在外层拦过）。返回开通动作；不满足抛 XsRefused。"""
    xc = xs_config(product.server_id)
    if xc is None:
        raise XsRefused("这台体验服暂未开放。")
    if is_blocked(user.tg):
        raise XsRefused(BLOCKED_TEXT)
    a = xs_account(product.server_id, user.tg)
    has_account = bool(a and a.embyid)
    action = resolve_xs_action(product.kind, has_account)
    if action is None:
        raise XsRefused(f"你在{xc.name}已有账号，请购买续期商品。" if has_account
                        else f"你在{xc.name}还没有账号，请购买注册商品。")
    if action == ACTION_XS_RENEW and a.lv != "b":
        raise XsRefused(f"你的{xc.name}账号已被封印，不能购买续期，请联系管理员。")
    if action == ACTION_XS_REGISTER and not _pool_has_room(product.server_id, user):
        raise XsRefused(f"{xc.name}你所在的名额池已满，暂时不能购买。")
    return action


def buyable_for(tg: int) -> List[Tuple[object, List[PayProduct]]]:
    """主购买菜单用：每台已启用体验服里，这个用户能看到的商品（按有没有体验号筛类型）。"""
    from bot.sql_helper import sql_pay
    result = []
    for xc in enabled_xservers():
        products = sql_pay.list_buyable_xs_products(xc.id, has_xs_account(xc.id, tg))
        if products:
            result.append((xc, products))
    return result
