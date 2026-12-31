"""
付款后的开通。核心原则：效果等同于自动兑换一张续期码或注册码，不给付费用户加任何特殊标记、豁免或规则。

续期（action=renew）：规则与续期码完全一致，调用同一个 renew_rule.apply_renew。一个事务里锁订单行（仍是 paid
才继续）→ 锁 emby 行 → 续期。无需恢复策略时同时完成订单；已过期时先持久化「已加时，待恢复」，
释放数据库锁后再调 Emby，成功后完成订单。中断后对账只重试恢复策略，不再加时。

注册（action=register）：不自动建号，私聊提示用户点「👑 创建账户」走现有的创建账户对话（输入用户名、安全码，
密码自动生成）和注册队列；付款后开号跳过注册名额检查。等待开号的状态就是订单 status=paid，存在数据库里，
Bot 重启后用户照样能继续。注册队列建号成功后调用 complete_paid_register：一个事务里锁订单 → 仍是 paid →
锁 emby 行 → 仍没有账号 → 写 emby 行 → 订单 paid -> fulfilled；任一步不满足就回滚，由队列删除刚建的 Emby 账号。

账号状态在付款后变了的（续期时已没号、注册型商品开通时已有号）转人工；通用型商品开通时已有号则改为续期。

白名单（商品类型 whitelist）：效果与管理员 /prouser、白名单码、兑换商店兑换白名单一致——只把 emby.lv 改成 'a'，
不动到期时间、不动 Emby 策略。下单时有号的动作是 whitelist：一个事务里锁订单 → 锁 emby 行 → 仍有号且不是白名单、
不是禁用 → lv='a' → 订单 paid -> fulfilled；付款后号没了 / 已是白名单 / 被禁用的转人工。下单时没号的动作是 register，
走上面的付费开号，complete_paid_register 写库时直接写 lv='a'；商品没有时长，开号后的到期时间写 2099 年（与永久商品同）。
开通时用户已经有号了（下单后另开了号）就改为直接升白名单。

群提示（bot/payments/group_notice.py）：只在本次真正把订单 paid -> fulfilled 时发一次，失败只记日志。
"""
import asyncio
import hashlib
from datetime import datetime
from typing import Optional, Tuple

from bot import LOGGER
from bot.func_helper.concurrency import get_user_lock
from bot.func_helper.renew_rule import PERMANENT_EX, RenewOutcome, apply_renew
from bot.payments import group_notice, service
from bot.payments.base import log_safe
from bot.sql_helper import Session
from bot.sql_helper import sql_pay_order
from bot.sql_helper.sql_emby import Emby
from bot.sql_helper.sql_pay import (ACTION_REGISTER, ACTION_RENEW, ACTION_RESTORE, ACTION_WHITELIST, ACTION_XS_REGISTER,
                                    ACTION_XS_RENEW, KIND_ANY, KIND_WHITELIST, STATUS_FULFILLED, STATUS_PAID, PayOrder,
                                    days_text, term_text)
from bot.sql_helper.sql_pay_order import (MANUAL_ALREADY_WL, MANUAL_DISABLED, MANUAL_HAS_ACCOUNT, MANUAL_NO_ACCOUNT,
                                          MANUAL_REASONS)


def _get_user(tg: int):
    from bot.sql_helper.sql_emby import sql_get_emby_by_tg
    return sql_get_emby_by_tg(tg)


async def _enable_emby(embyid: str) -> bool:
    from bot.func_helper.emby import emby  # 延迟导入：Emby 客户端依赖完整配置，测试里替换
    return bool(await emby.emby_change_policy(emby_id=embyid, disable=False))


_emby_enabler = _enable_emby


def set_emby_enabler(fn):
    global _emby_enabler
    old, _emby_enabler = _emby_enabler, fn
    return old


def _ikb(rows):
    from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in row] for row in rows])


async def _to_manual(order: PayOrder, reason: str) -> str:
    if await asyncio.to_thread(sql_pay_order.set_manual, order.out_trade_no, reason):
        LOGGER.error(f"订单转人工 out_trade_no={log_safe(order.out_trade_no)} reason={reason} tg={order.tg}")
        await service.send_user_message(
            order.tg,
            f"⚠️ 你的订单需要管理员人工处理（{MANUAL_REASONS.get(reason, reason)}）\n"
            f"订单号：`{order.out_trade_no}`\n请联系管理员并提供订单号。",
            what=f"转人工 {log_safe(order.out_trade_no)}")
    return service.FULFILL_MANUAL


def _fresh(out_trade_no: str) -> Optional[PayOrder]:
    return sql_pay_order.get_order(out_trade_no)


# ---------- 续期 ----------

def _restore_marker(embyid: str) -> str:
    # 固定长度，给 255 字符的开通记录留出原始续期明细。
    return "restore " + hashlib.sha256(embyid.encode()).hexdigest() + " "


def _renew_tx(out_trade_no: str) -> Tuple[str, Optional[RenewOutcome], Optional[str]]:
    """paid 且已有开通记录时，只能补做恢复策略，绝不重复加时。"""
    with Session() as session:
        try:
            order = sql_pay_order.get_order_for_update(session, out_trade_no)
            if order is None or order.status != STATUS_PAID or order.manual_reason:
                session.rollback()
                return ("already" if order is not None and order.status == STATUS_FULFILLED else "skipped"), None, None
            user = session.query(Emby).filter(Emby.tg == order.tg).with_for_update().first()
            if user is None or not user.embyid:
                session.rollback()
                return "no_account", None, None
            now = datetime.now()
            if order.action == ACTION_RESTORE or order.fulfill_note:
                if (not (order.fulfill_note or "").startswith(_restore_marker(user.embyid))
                        or user.lv not in ("a", "b") or not user.ex or user.ex <= now):
                    order.manual_reason = sql_pay_order.MANUAL_RESTORE
                    session.commit()
                    return "manual", None, None
                return "restore", RenewOutcome(None, user.ex, True, user.lv, user.lv), user.embyid
            outcome = apply_renew(user, order.days, now, permanent=order.days is None)
            note = f"renew ex {outcome.ex_old} -> {outcome.ex_new} lv {outcome.lv_before} -> {outcome.lv_after}"
            if outcome.restore_policy:
                # 和加时同事务。回退旧版后，对账和人工重试均不能再按注册或续期交付。
                order.action = ACTION_RESTORE
                order.fulfill_note = _restore_marker(user.embyid) + note
                session.commit()
                return "restore", outcome, user.embyid
            if not sql_pay_order.mark_fulfilled_in_session(session, out_trade_no, note, now):
                session.rollback()
                return "skipped", None, None
            session.commit()
            return "done", outcome, user.embyid
        except Exception as e:
            session.rollback()
            LOGGER.error(f"续期开通异常 out_trade_no={log_safe(out_trade_no)}: {type(e).__name__}")
            return "error", None, None


def _finish_restore(out_trade_no: str, embyid: str) -> str:
    with Session.begin() as session:
        order = sql_pay_order.get_order_for_update(session, out_trade_no)
        if order and order.status == STATUS_FULFILLED:
            return "already"
        marker = _restore_marker(embyid)
        if (not order or order.status != STATUS_PAID or order.manual_reason
                or not (order.fulfill_note or "").startswith(marker)):
            return "skipped"
        note = order.fulfill_note[len(marker):]
        if not sql_pay_order.mark_fulfilled_in_session(session, out_trade_no, note):
            return "skipped"
        order.action = ACTION_RENEW
        return "done"


def renew_done_text(order: PayOrder, outcome: RenewOutcome) -> str:
    ex = "永久" if outcome.ex_new >= PERMANENT_EX else outcome.ex_new.strftime("%Y-%m-%d %H:%M:%S")
    text = (f"🎊 续期成功\n订单号：`{order.out_trade_no}`\n商品：{order.product_name}（{days_text(order.days)}）\n"
            f"到期时间：{ex}")
    if outcome.restore_policy:
        text += "\n__已从当前时间起算，并恢复账户__"
    return text


async def fulfill_renew(order: PayOrder) -> str:
    no = order.out_trade_no
    async with get_user_lock(order.tg):
        result, outcome, embyid = await asyncio.to_thread(_renew_tx, no)
        if result == "restore":
            if not await _emby_enabler(embyid):
                raise RuntimeError("已续期，等待恢复账户策略")
            result = await asyncio.to_thread(_finish_restore, no, embyid)
    if result == "manual":
        return service.FULFILL_MANUAL
    if result == "already":
        return service.FULFILL_ALREADY
    if result == "skipped":
        return service.FULFILL_SKIPPED
    if result == "no_account":
        return await _to_manual(order, MANUAL_NO_ACCOUNT)
    if result != "done":
        raise RuntimeError("续期开通失败（数据库）")
    LOGGER.info(f"付费续期完成 out_trade_no={log_safe(no)} tg={order.tg} ex={outcome.ex_new}")
    await service.send_user_message(order.tg, renew_done_text(order, outcome), what=f"续期完成 {log_safe(no)}")
    await group_notice.announce_renew(order.tg, order.days, outcome.ex_new, out_trade_no=order.out_trade_no)
    return service.FULFILL_DONE


# ---------- 白名单（已有账号升白名单） ----------

def _whitelist_tx(out_trade_no: str) -> Tuple[str, Optional[str]]:
    """返回 (结果, 升级前的 lv)。结果：done / already / skipped / no_account / already_wl / disabled / error。"""
    with Session() as session:
        try:
            order = sql_pay_order.get_order_for_update(session, out_trade_no)
            if order is None or order.status != STATUS_PAID or order.manual_reason:
                session.rollback()
                return ("already" if order is not None and order.status == STATUS_FULFILLED else "skipped"), None
            user = session.query(Emby).filter(Emby.tg == order.tg).with_for_update().first()
            if user is None or not user.embyid:
                session.rollback()
                return "no_account", None
            if user.lv == 'a':
                session.rollback()
                return "already_wl", None
            if user.lv == 'c':
                session.rollback()
                return "disabled", None
            lv_before = user.lv
            now = datetime.now()
            user.lv = 'a'  # 与 /prouser、白名单码、兑换商店一致：只改等级，不动到期时间和 Emby 策略
            if not sql_pay_order.mark_fulfilled_in_session(session, out_trade_no,
                                                           f"whitelist lv {lv_before} -> a ex {user.ex}", now):
                session.rollback()
                return "skipped", None
            session.commit()
            return "done", lv_before
        except Exception as e:
            session.rollback()
            LOGGER.error(f"白名单开通异常 out_trade_no={log_safe(out_trade_no)}: {type(e).__name__}")
            return "error", None


WHITELIST_NOTE = "白名单账号不受到期检测和观看保号（活跃度）检测影响。"


def whitelist_done_text(order: PayOrder) -> str:
    return (f"🌟 白名单已开通\n订单号：`{order.out_trade_no}`\n商品：{order.product_name}\n\n"
            f"你的账号已升级为白名单。\n__{WHITELIST_NOTE}__")


async def fulfill_whitelist(order: PayOrder) -> str:
    no = order.out_trade_no
    async with get_user_lock(order.tg):
        result, lv_before = await asyncio.to_thread(_whitelist_tx, no)
    if result == "already":
        return service.FULFILL_ALREADY
    if result == "skipped":
        return service.FULFILL_SKIPPED
    if result == "no_account":
        return await _to_manual(order, MANUAL_NO_ACCOUNT)
    if result == "already_wl":
        return await _to_manual(order, MANUAL_ALREADY_WL)
    if result == "disabled":
        return await _to_manual(order, MANUAL_DISABLED)
    if result != "done":
        raise RuntimeError("白名单开通失败（数据库）")
    LOGGER.info(f"付费白名单完成 out_trade_no={log_safe(no)} tg={order.tg} lv {lv_before} -> a")
    await service.send_user_message(order.tg, whitelist_done_text(order), what=f"白名单完成 {log_safe(no)}")
    await group_notice.announce_whitelist(order.tg)
    return service.FULFILL_DONE


# ---------- 注册 ----------

def register_prompt_text(order: PayOrder) -> str:
    whitelist = order.product_kind == KIND_WHITELIST
    head = "✅ 白名单订单已付款" if whitelist else "✅ 注册订单已付款"
    text = (f"{head}\n订单号：`{order.out_trade_no}`\n商品：{order.product_name}（{term_text(order.product_kind, order.days)}）\n\n"
            f"请点下方「👑 创建账户」，按提示输入 `用户名 安全码`，密码会自动生成。\n"
            f"之后也可以随时在 /start 面板点「👑 创建账户」继续。")
    if whitelist:
        text += "\n\n账号创建后直接就是白名单。"
    return text


def register_prompt_buttons(order: PayOrder):
    return _ikb([[("👑 创建账户", f"pay:go:{order.out_trade_no}")]])


async def fulfill_register(order: PayOrder) -> str:
    latest = await asyncio.to_thread(_fresh, order.out_trade_no)
    if latest is None:
        return service.FULFILL_SKIPPED
    if latest.status == STATUS_FULFILLED:
        return service.FULFILL_ALREADY
    if latest.status != STATUS_PAID or latest.manual_reason:
        return service.FULFILL_SKIPPED
    user = await asyncio.to_thread(_get_user, latest.tg)
    if user is not None and user.embyid:
        if latest.product_kind == KIND_ANY:
            LOGGER.info(f"通用商品开通时用户已有账号，改为续期 out_trade_no={log_safe(latest.out_trade_no)}")
            return await fulfill_renew(latest)
        if latest.product_kind == KIND_WHITELIST:
            LOGGER.info(f"白名单商品开通时用户已有账号，改为直接升白名单 out_trade_no={log_safe(latest.out_trade_no)}")
            return await fulfill_whitelist(latest)
        return await _to_manual(latest, MANUAL_HAS_ACCOUNT)
    await service.send_user_message(latest.tg, register_prompt_text(latest), register_prompt_buttons(latest),
                                    what=f"提示开号 {log_safe(latest.out_trade_no)}")
    return service.FULFILL_AWAITING_INPUT


async def fulfill_order(order: PayOrder) -> str:
    if order.action in (ACTION_RENEW, ACTION_RESTORE):
        return await fulfill_renew(order)
    if order.action == ACTION_REGISTER:
        return await fulfill_register(order)
    if order.action == ACTION_WHITELIST:
        return await fulfill_whitelist(order)
    if order.action in (ACTION_XS_REGISTER, ACTION_XS_RENEW):
        from bot.payments.fulfill_xserver import fulfill_xserver
        return await fulfill_xserver(order)
    LOGGER.error(f"未知开通动作 out_trade_no={log_safe(order.out_trade_no)} action={order.action!r}")
    return service.FULFILL_SKIPPED


def install() -> None:
    service.set_fulfiller(fulfill_order)
    from bot.payments import qr_messages
    service.set_qr_retirer(qr_messages.retire_order_qr)


# ---------- 注册队列调用 ----------

def awaiting_register_order(tg: int) -> Optional[PayOrder]:
    """用户最早一笔已付款、等待开号的注册订单（没有则 None）。总开关关着也照样返回：钱已收到。"""
    try:
        orders = sql_pay_order.get_awaiting_register_orders(tg)
    except Exception as e:  # noqa: BLE001  支付表异常不能影响普通注册
        LOGGER.warning(f"查询待开号订单失败 tg={tg}: {type(e).__name__}")
        return None
    return orders[0] if orders else None


def paid_register_days(order: PayOrder) -> int:
    """传给 emby_create 的天数；永久商品的到期时间在 complete_paid_register 里改成 2099 年。"""
    return int(order.days) if order.days else 1


def complete_paid_register(out_trade_no: str, tg: int, embyid: str, name: str, pwd: str, pwd2: str,
                           ex: datetime) -> Tuple[bool, str, Optional[datetime]]:
    """
    注册队列建号成功后写库并完成订单（同一事务）。返回 (成功, 原因, 实际到期时间)。
    原因：ok / order_changed / has_account / no_user / error。失败时调用方需核实绑定再回滚。
    """
    with Session() as session:
        try:
            order = sql_pay_order.get_order_for_update(session, out_trade_no)
            if (order is None or order.tg != tg or order.action != ACTION_REGISTER
                    or order.status != STATUS_PAID or order.manual_reason):
                session.rollback()
                return False, "order_changed", None
            user = session.query(Emby).filter(Emby.tg == tg).with_for_update().first()
            if user is None:
                session.rollback()
                return False, "no_user", None
            if user.embyid:
                session.rollback()
                return False, "has_account", None
            now = datetime.now()
            ex_final = PERMANENT_EX if order.days is None else ex
            user.embyid, user.name, user.pwd, user.pwd2 = embyid, name, pwd, pwd2
            # 白名单商品：开号即白名单（lv='a'）；商品没有时长，到期时间按「永久」写 2099 年
            user.lv = 'a' if order.product_kind == KIND_WHITELIST else 'b'
            user.cr, user.ex = now, ex_final
            if not sql_pay_order.mark_fulfilled_in_session(session, out_trade_no,
                                                           f"register {name} lv {user.lv} ex {ex_final}", now):
                session.rollback()
                return False, "order_changed", None
            session.commit()
            return True, "ok", ex_final
        except Exception as e:
            session.rollback()
            LOGGER.error(f"付费注册写库失败 out_trade_no={log_safe(out_trade_no)}: {type(e).__name__}")
            return False, "error", None


async def announce_paid_register(out_trade_no: str, tg: int) -> None:
    """注册队列付费开号成功后调用：白名单商品发白名单提示，其余发注册提示。不抛异常。"""
    try:
        order = await asyncio.to_thread(_fresh, out_trade_no)
        if order is not None and order.product_kind == KIND_WHITELIST:
            await group_notice.announce_whitelist(tg)
        else:
            await group_notice.announce_register(tg, order.days if order is not None else None, out_trade_no=out_trade_no)
    except Exception as e:  # noqa: BLE001  群提示失败不影响开号
        LOGGER.warning(f"付费注册群提示失败 out_trade_no={log_safe(out_trade_no)}: {type(e).__name__}")
