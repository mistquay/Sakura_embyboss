"""
订单表 pay_order 的查询与状态迁移。模型见 sql_pay.py。

状态机：
    pending --付款--> paid --开通--> fulfilled
    pending --用户取消/管理员关单--> cancelled
    pending --超时--> expired
    pending --网关下单失败--> failed
    cancelled / expired / failed --之后才收到付款--> paid（钱已收到，照常开通；库存不够转人工）
其余迁移一律拒绝。每次迁移都是带当前状态条件的 UPDATE（WHERE out_trade_no=? AND status=?），并发下只有一方命中。

库存：只有 stock_reserved=1 的订单在关单时退回库存，且退回和状态迁移在同一个事务里、只在条件 UPDATE 命中时执行，
避免取消与超时并发时重复退回。迟到的付款重新预占库存；预占失败时订单照样转 paid，但记 manual_reason='stock'，
自动开通不处理它，转人工。

带 session 参数的函数在调用方事务里执行、不提交；不带的自己开 Session 并提交，异常记日志后返回 None/False。
"""
import re
import secrets
from datetime import datetime, timedelta
from typing import List, Optional, Sequence, Tuple

from sqlalchemy import and_, func, or_, update
from sqlalchemy.exc import IntegrityError

from bot import LOGGER
from bot.sql_helper import Session
from bot.sql_helper import sql_pay
from bot.sql_helper.sql_pay import (ACTION_REGISTER, LATE_PAYABLE_STATUSES, LIMIT_COUNTED_STATUSES, STATUS_CANCELLED,
                                    STATUS_EXPIRED, STATUS_FAILED, STATUS_FULFILLED, STATUS_PAID, STATUS_PENDING,
                                    STATUS_REJECTED, CHANNEL_USDT,
                                    PayOrder, PayProduct)

MANUAL_STOCK = "stock"            # 迟到付款时库存不够
MANUAL_NO_ACCOUNT = "no_account"  # 续期订单开通时用户已经没有账号
MANUAL_HAS_ACCOUNT = "has_account"  # 注册订单开通时用户已经有账号（商品不是通用型）
MANUAL_GAVE_UP = "gave_up"        # 自动开通重试达到上限
MANUAL_RESTORE = "restore_changed"
MANUAL_ALREADY_WL = "already_wl"  # 白名单订单开通时用户已经是白名单（下单后被别的途径给了白名单）
MANUAL_DISABLED = "disabled"      # 白名单订单开通时账号已被禁用（lv=c）
MANUAL_REASONS = {
    MANUAL_STOCK: "库存不足（取消/超时后才付款）",
    MANUAL_NO_ACCOUNT: "续期 / 升白名单时已没有账号",
    MANUAL_HAS_ACCOUNT: "注册时已有账号",
    MANUAL_GAVE_UP: "自动开通多次失败",
    MANUAL_RESTORE: "已加时，恢复策略前账号已变化，请核对",
    MANUAL_ALREADY_WL: "开通白名单时已是白名单",
    MANUAL_DISABLED: "开通白名单时账号已禁用",
}

# 到账时可顺带写的列
PAID_EXTRA_FIELDS = ("crypto_tx_hash",)

CREATE_OK = "ok"
CREATE_SOLD_OUT = "sold_out"
CREATE_LIMIT = "limit"
CREATE_NOT_FOUND = "not_found"
CREATE_ERROR = "error"


def _order_time(now: Optional[datetime] = None) -> datetime:
    """订单表只存整秒。阻止 MySQL 5.7 把后半秒进位到未来，导致本轮对账漏查。"""
    return (now or datetime.now()).replace(microsecond=0)


# 商户订单号：14 位本地时间戳 + 16 位随机十六进制，共 30 位；不含 tg id，外部无法据此猜出用户。
def gen_out_trade_no(now: Optional[datetime] = None) -> str:
    return (now or datetime.now()).strftime("%Y%m%d%H%M%S") + secrets.token_hex(8)


# 传给支付平台的商品名称：DJ + 下单时间 yyyyMMddHHmmss + 6 位随机数字，共 22 位。不带商品名、服务器、天数等任何信息。
GOODS_NO_PREFIX = "DJ"
GOODS_NO_RE = re.compile(r"DJ\d{20}")


def gen_goods_no(now: Optional[datetime] = None) -> str:
    now = now or datetime.now()
    return f"{GOODS_NO_PREFIX}{now.strftime('%Y%m%d%H%M%S')}{secrets.randbelow(10 ** 6):06d}"


def _count_user_product(session, tg: int, product_id: int) -> int:
    return int(session.query(func.count(PayOrder.out_trade_no))
               .filter(PayOrder.tg == tg, PayOrder.product_id == product_id,
                       PayOrder.status.in_(LIMIT_COUNTED_STATUSES)).scalar() or 0)


def create_order(tg: int, product_id: int, action: str, pay_channel: Optional[str] = None,
                 pay_type: Optional[str] = None, *, expected: Optional[PayProduct] = None
                 ) -> Tuple[str, Optional[PayOrder]]:
    """
    一个事务里：读商品 → 每人限购 → 预占库存 → 写 pending 订单（快照商品名称、类型、时长、价格）。
    返回 (CREATE_*, 订单)。订单号极小概率撞主键时重试。
    pay_channel / pay_type：USDT 订单建单时就记下通道和交易类型（易支付订单不传，保持为空、下单成功后再写 pay_type）。
    """
    for _ in range(3):
        with Session() as session:
            try:
                product = session.get(PayProduct, product_id, with_for_update=True)
                if product is None or not product.enabled:
                    session.rollback()
                    return CREATE_NOT_FOUND, None
                # 资格检查的动作、通道门槛与落库商品必须属于同一版本。库存单独按实时值判断。
                if expected is not None and any(
                        getattr(product, field) != getattr(expected, field)
                        for field in ("kind", "server_id", "name", "price", "days", "per_user_limit")):
                    LOGGER.warning(f"创建订单期间商品已变更 product={product_id}")
                    return CREATE_ERROR, None
                if product.per_user_limit is not None and \
                        _count_user_product(session, tg, product_id) >= product.per_user_limit:
                    session.rollback()
                    return CREATE_LIMIT, None
                stock = sql_pay.reserve_stock(session, product_id)
                if stock == sql_pay.STOCK_SOLD_OUT:
                    session.rollback()
                    return CREATE_SOLD_OUT, None
                if stock == sql_pay.STOCK_NOT_FOUND:
                    session.rollback()
                    return CREATE_NOT_FOUND, None
                now = _order_time()
                order = PayOrder(
                    out_trade_no=gen_out_trade_no(now), goods_no=gen_goods_no(now), tg=tg, product_id=product.id,
                    product_name=product.name,
                    product_kind=product.kind, action=action, days=product.days, amount=product.price,
                    server_id=product.server_id,
                    status=STATUS_PENDING, stock_reserved=1 if stock == sql_pay.STOCK_RESERVED else 0,
                    created_at=now, fulfill_attempts=0, pay_channel=pay_channel, pay_type=pay_type,
                )
                session.add(order)
                session.commit()
                session.refresh(order)
                session.expunge(order)
                return CREATE_OK, order
            except IntegrityError as e:
                session.rollback()
                LOGGER.warning(f"创建订单主键冲突，重试: {type(e).__name__}")
            except Exception as e:
                session.rollback()
                LOGGER.error(f"创建订单失败 tg={tg} product={product_id}: {type(e).__name__}")
                return CREATE_ERROR, None
    return CREATE_ERROR, None


def get_order(out_trade_no: str) -> Optional[PayOrder]:
    with Session() as session:
        return session.get(PayOrder, out_trade_no)


def get_order_for_update(session, out_trade_no: str) -> Optional[PayOrder]:
    return (session.query(PayOrder)
            .filter(PayOrder.out_trade_no == out_trade_no)
            .with_for_update()
            .one_or_none())


def get_active_pending_orders(tg: int, created_after: datetime) -> List[PayOrder]:
    """某用户未超时的 pending 订单，最新在前。下单限流用。"""
    with Session() as session:
        return (session.query(PayOrder)
                .filter(PayOrder.tg == tg, PayOrder.status == STATUS_PENDING, PayOrder.created_at > created_after)
                .order_by(PayOrder.created_at.desc())
                .all())


def get_order_stats_since(tg: int, since: datetime) -> Tuple[int, Optional[datetime]]:
    """
    某用户在 since 之后创建的订单数和最新的创建时间。下单频率限制用。
    不含网关明确拒单（rejected）的订单：平台没建单，不该挡住用户马上重试；它们另由 count_rejected_since 限量。
    """
    with Session() as session:
        count, latest = (session.query(func.count(PayOrder.out_trade_no), func.max(PayOrder.created_at))
                         .filter(PayOrder.tg == tg, PayOrder.created_at > since, PayOrder.status != STATUS_REJECTED)
                         .one())
        return int(count or 0), latest


def count_rejected_since(tg: int, since: datetime) -> int:
    """某用户在 since 之后被网关明确拒单的订单数。"""
    with Session() as session:
        return int(session.query(func.count(PayOrder.out_trade_no))
                   .filter(PayOrder.tg == tg, PayOrder.created_at > since, PayOrder.status == STATUS_REJECTED)
                   .scalar() or 0)


def get_awaiting_register_orders(tg: int) -> List[PayOrder]:
    """已付款、等用户走「创建账户」对话的注册订单（status=paid、action=register、未转人工），最早付款的在前。"""
    with Session() as session:
        return (session.query(PayOrder)
                .filter(PayOrder.tg == tg, PayOrder.action == ACTION_REGISTER, PayOrder.status == STATUS_PAID,
                        PayOrder.manual_reason.is_(None))
                .order_by(PayOrder.paid_at, PayOrder.created_at)
                .all())


def get_user_orders(tg: int, limit: int = 10) -> List[PayOrder]:
    with Session() as session:
        return (session.query(PayOrder).filter(PayOrder.tg == tg)
                .order_by(PayOrder.created_at.desc()).limit(limit).all())


def _simple_update(out_trade_no: str, what: str, *conds, **values) -> bool:
    with Session() as session:
        try:
            result = session.execute(update(PayOrder)
                                     .where(PayOrder.out_trade_no == out_trade_no, *conds)
                                     .values(**values))
            session.commit()
            return result.rowcount == 1
        except Exception as e:
            session.rollback()
            LOGGER.error(f"{what}失败 out_trade_no={out_trade_no}: {type(e).__name__}")
            return False


def set_order_payment(out_trade_no: str, trade_no: Optional[str], pay_type: str, pay_kind: str,
                      pay_value: str) -> bool:
    """下单成功后保存网关返回的支付信息（仅 pending），供重复点购买时复用同一支付链接。"""
    return _simple_update(out_trade_no, "保存支付信息", PayOrder.status == STATUS_PENDING,
                          trade_no=trade_no, pay_type=pay_type, pay_kind=pay_kind, pay_value=pay_value)


def set_usdt_payment(out_trade_no: str, trade_id: str, address: str, crypto_amount: str) -> bool:
    """USDT 下单成功后保存 BEpusdt 返回的 trade_id、收款地址、应付数额（仅 pending），重复点购买时原样复用、不重新下单。"""
    return _simple_update(out_trade_no, "保存 USDT 收款信息", PayOrder.status == STATUS_PENDING,
                          trade_no=trade_id, pay_kind="crypto", pay_value=address, crypto_address=address,
                          crypto_amount=crypto_amount)


def set_crypto_tx_hash(out_trade_no: str, tx_hash: str) -> bool:
    """补记链上交易哈希（只在还没记的时候写）。"""
    return _simple_update(out_trade_no, "记录交易哈希", PayOrder.crypto_tx_hash.is_(None), crypto_tx_hash=tx_hash[:128])


def set_qr_message(out_trade_no: str, chat_id: int, message_id: int) -> bool:
    return _simple_update(out_trade_no, "记录二维码消息", PayOrder.status == STATUS_PENDING,
                          chat_id=chat_id, qr_message_id=message_id)


def remember_qr_for_cleanup(out_trade_no: str, chat_id: int, message_id: int) -> bool:
    """付款或关单先于 Telegram 回包时，补记待撤回消息，不覆盖已有的消息。"""
    return _simple_update(out_trade_no, "补记待撤回二维码", PayOrder.qr_message_id.is_(None),
                          chat_id=chat_id, qr_message_id=message_id)


def clear_qr_message(out_trade_no: str, message_id: int) -> bool:
    """只清掉仍指向 message_id 的记录，避免把刚发出的新二维码记录清掉。"""
    return _simple_update(out_trade_no, "清除二维码消息", PayOrder.qr_message_id == message_id, qr_message_id=None)


def touch_last_query(out_trade_no: str, now: datetime) -> None:
    _simple_update(out_trade_no, "记录查单时间", last_query_at=_order_time(now))


# ---------- 关单（pending -> cancelled / expired / failed / rejected），同事务退库存 ----------

_CLOSE_TIME_FIELD = {STATUS_CANCELLED: "cancelled_at", STATUS_EXPIRED: "expired_at", STATUS_FAILED: "expired_at",
                     STATUS_REJECTED: "expired_at"}


def close_order(out_trade_no: str, to_status: str, operator_tg: Optional[int] = None,
                now: Optional[datetime] = None) -> bool:
    """pending -> to_status。命中时在同一事务里退回预占的库存。返回是否命中。"""
    if to_status not in _CLOSE_TIME_FIELD:
        raise ValueError(f"不能关单到 {to_status!r}")
    values = {"status": to_status, _CLOSE_TIME_FIELD[to_status]: _order_time(now), "stock_reserved": 0}
    if operator_tg is not None:
        values["operator_tg"] = operator_tg
    with Session() as session:
        try:
            row = session.query(PayOrder.product_id, PayOrder.stock_reserved) \
                .filter(PayOrder.out_trade_no == out_trade_no).first()
            if row is None:
                session.rollback()
                return False
            result = session.execute(update(PayOrder)
                                     .where(PayOrder.out_trade_no == out_trade_no,
                                            PayOrder.status == STATUS_PENDING,
                                            PayOrder.stock_reserved == row.stock_reserved)
                                     .values(**values))
            if result.rowcount != 1:
                session.rollback()
                return False
            if row.stock_reserved:
                sql_pay.release_stock(session, row.product_id)
            session.commit()
            return True
        except Exception as e:
            session.rollback()
            LOGGER.error(f"关单失败 out_trade_no={out_trade_no} -> {to_status}: {type(e).__name__}")
            return False


# ---------- 到账（在调用方事务里，订单行已 FOR UPDATE 锁住） ----------

def mark_paid_in_session(session, order: PayOrder, trade_no: Optional[str], pay_type: Optional[str],
                         notify_raw: Optional[str], source: str, operator_tg: Optional[int] = None,
                         now: Optional[datetime] = None, extra: Optional[dict] = None) -> Tuple[bool, Optional[str]]:
    """
    pending / cancelled / expired / failed -> paid。返回 (是否命中, manual_reason)。
    迟到的付款（非 pending）且订单没占着库存时重新预占；商品限量且售罄则记 manual_reason='stock'。
    extra：同一条 UPDATE 里顺带写的列，只接受 PAID_EXTRA_FIELDS 里的（USDT 的交易哈希）。
    """
    from_status = order.status
    if from_status != STATUS_PENDING and from_status not in LATE_PAYABLE_STATUSES:
        return False, None
    values = dict(status=STATUS_PAID, paid_at=_order_time(now), notify_raw=notify_raw, paid_source=source)
    if trade_no is not None:
        values["trade_no"] = trade_no
    if pay_type is not None:
        values["pay_type"] = pay_type
    if operator_tg is not None:
        values["operator_tg"] = operator_tg
    for k, v in (extra or {}).items():
        if k not in PAID_EXTRA_FIELDS:
            raise ValueError(f"不能在到账时写 {k!r}")
        if v:
            values[k] = str(v)[:128]
    manual = None
    if from_status != STATUS_PENDING and not order.stock_reserved:
        stock = sql_pay.reserve_stock(session, order.product_id)
        if stock == sql_pay.STOCK_RESERVED:
            values["stock_reserved"] = 1
        elif stock == sql_pay.STOCK_SOLD_OUT:
            manual = MANUAL_STOCK
            values["manual_reason"] = MANUAL_STOCK
    result = session.execute(update(PayOrder)
                             .where(PayOrder.out_trade_no == order.out_trade_no, PayOrder.status == from_status)
                             .values(**values))
    return result.rowcount == 1, manual


def mark_fulfilled_in_session(session, out_trade_no: str, note: Optional[str] = None,
                              now: Optional[datetime] = None) -> bool:
    result = session.execute(update(PayOrder)
                             .where(PayOrder.out_trade_no == out_trade_no, PayOrder.status == STATUS_PAID)
                             .values(status=STATUS_FULFILLED, fulfilled_at=_order_time(now),
                                     fulfill_note=(note or None) and note[:255]))
    return result.rowcount == 1


def set_manual(out_trade_no: str, reason: str) -> bool:
    """把已付款订单转人工（自动开通、补偿重试不再处理它）。"""
    return _simple_update(out_trade_no, "转人工", PayOrder.status == STATUS_PAID, manual_reason=reason)


# ---------- 补偿重试 ----------

def get_unfulfilled_paid_orders(paid_before: datetime, retry_before: Sequence[datetime], limit: int) -> List[PayOrder]:
    """先按重试次数筛掉仍在退避的订单，再限量，避免老订单占满每一轮。"""
    due = or_(PayOrder.fulfill_attempts == 0, PayOrder.last_fulfill_at.is_(None),
              *(and_(PayOrder.fulfill_attempts == n, PayOrder.last_fulfill_at <= cutoff)
                for n, cutoff in enumerate(retry_before, 1)))
    with Session() as session:
        return (session.query(PayOrder)
                .filter(PayOrder.status == STATUS_PAID, PayOrder.paid_at <= paid_before,
                        PayOrder.manual_reason.is_(None), PayOrder.fulfill_attempts <= len(retry_before), due)
                .order_by(PayOrder.paid_at)
                .limit(limit)
                .all())


def record_fulfill_attempt(out_trade_no: str, now: datetime) -> Optional[int]:
    """仅当订单仍是 paid 时 fulfill_attempts + 1；返回新次数，订单已不是 paid 返回 None。"""
    with Session() as session:
        try:
            result = session.execute(update(PayOrder)
                                     .where(PayOrder.out_trade_no == out_trade_no, PayOrder.status == STATUS_PAID)
                                     .values(fulfill_attempts=PayOrder.fulfill_attempts + 1,
                                             last_fulfill_at=_order_time(now)))
            if result.rowcount != 1:
                session.rollback()
                return None
            session.commit()
            return session.get(PayOrder, out_trade_no).fulfill_attempts
        except Exception as e:
            session.rollback()
            LOGGER.error(f"记录开通重试失败 out_trade_no={out_trade_no}: {type(e).__name__}")
            return None


def reset_for_retry(out_trade_no: str) -> str:
    """
    管理员「重试开通」：订单必须是 paid。清零重试次数、清除转人工标记。
    转人工原因是库存不足时先重新预占库存，仍不够返回 'sold_out'。返回 'ok' / 'not_paid' / 'sold_out' / 'error'。
    """
    with Session() as session:
        try:
            order = get_order_for_update(session, out_trade_no)
            if order is None or order.status != STATUS_PAID:
                session.rollback()
                return "not_paid"
            values = dict(fulfill_attempts=0, last_fulfill_at=None, manual_reason=None)
            if order.manual_reason == MANUAL_STOCK and not order.stock_reserved:
                stock = sql_pay.reserve_stock(session, order.product_id)
                if stock == sql_pay.STOCK_SOLD_OUT:
                    session.rollback()
                    return "sold_out"
                if stock == sql_pay.STOCK_RESERVED:
                    values["stock_reserved"] = 1
            session.execute(update(PayOrder).where(PayOrder.out_trade_no == out_trade_no,
                                                   PayOrder.status == STATUS_PAID).values(**values))
            session.commit()
            return "ok"
        except Exception as e:
            session.rollback()
            LOGGER.error(f"重置开通失败 out_trade_no={out_trade_no}: {type(e).__name__}")
            return "error"


# ---------- 对账候选 ----------

def _closed_at():
    return func.coalesce(PayOrder.cancelled_at, PayOrder.expired_at)


def get_inactive_qrs(since: datetime, before: datetime, limit: int, skip=()) -> List[PayOrder]:
    """仅重试最近订单中仍有收款消息的终态记录，与网关查单的退避互不影响。"""
    with Session() as session:
        query = session.query(PayOrder).filter(
            PayOrder.status.in_((STATUS_PAID, STATUS_FULFILLED, STATUS_CANCELLED, STATUS_EXPIRED)),
            PayOrder.created_at >= since,
            func.coalesce(PayOrder.paid_at, PayOrder.cancelled_at, PayOrder.expired_at) <= before,
            PayOrder.chat_id.isnot(None), PayOrder.qr_message_id.isnot(None))
        if skip:
            query = query.filter(PayOrder.out_trade_no.notin_(skip))
        return query.order_by(PayOrder.created_at.desc()).limit(limit).all()


def get_reconcile_candidates(closed_since: datetime, limit: int = 50, now: Optional[datetime] = None,
                             closed_backoff: Optional[Sequence[Tuple[timedelta, timedelta]]] = None,
                             *, usdt_only: bool = False) -> List[PayOrder]:
    """在未查过或最久未查的订单中轮转，避免长期 pending 挤掉后续到账和关单补查。"""
    closed_at = _closed_at()
    # 超时等 failed 仍可能已建单，明确拒单不主动查。USDT 必须有 trade_id 才能查。
    closed = [PayOrder.status.in_((STATUS_CANCELLED, STATUS_EXPIRED, STATUS_FAILED)),
              closed_at >= closed_since,
              or_(PayOrder.pay_channel.is_(None), PayOrder.pay_channel != CHANNEL_USDT,
                  PayOrder.trade_no.isnot(None))]
    if closed_backoff:
        now = now or datetime.now()
        tiers, lower = [], timedelta(0)
        for upper, interval in closed_backoff:
            tiers.append(and_(closed_at <= now - lower, closed_at > now - upper,
                              or_(PayOrder.last_query_at.is_(None),
                                  PayOrder.last_query_at <= now - interval)))
            lower = upper
        closed.append(or_(*tiers))
    with Session() as session:
        query = session.query(PayOrder).filter(or_(PayOrder.status == STATUS_PENDING, and_(*closed)))
        if usdt_only:
            query = query.filter(PayOrder.pay_channel == CHANNEL_USDT)
        return (query.order_by(PayOrder.last_query_at, (PayOrder.status == STATUS_PENDING).desc(),
                               PayOrder.created_at, PayOrder.out_trade_no)
                .limit(limit).all())


# ---------- 管理端 ----------

def list_orders(status: Optional[str] = None, day: Optional[datetime] = None, page: int = 1,
                size: int = 10, channel: Optional[str] = None) -> Tuple[List[PayOrder], int]:
    """按状态 / 日期（创建日）/ 付款通道分页，最新在前。返回 (本页订单, 总数)。"""
    with Session() as session:
        query = session.query(PayOrder)
        if channel:
            query = query.filter(PayOrder.pay_channel == channel)
        if status:
            query = query.filter(PayOrder.status == status)
        if day is not None:
            start = datetime(day.year, day.month, day.day)
            query = query.filter(PayOrder.created_at >= start, PayOrder.created_at < start + timedelta(days=1))
        total = query.count()
        page = min(max(1, page), max(1, (total + size - 1) // size))
        rows = (query.order_by(PayOrder.created_at.desc())
                .offset((page - 1) * size).limit(size).all())
        return rows, total


def get_manual_orders(stuck_before: datetime, max_attempts: int, limit: int = 50) -> List[PayOrder]:
    """需人工处理：已付款且（已转人工或自动开通次数用完），以及创建很久仍是 pending 的订单（查单一直失败或金额不符）。"""
    with Session() as session:
        paid = (session.query(PayOrder)
                .filter(PayOrder.status == STATUS_PAID,
                        or_(PayOrder.manual_reason.isnot(None), PayOrder.fulfill_attempts >= max_attempts))
                .order_by(PayOrder.paid_at)
                .limit(limit)
                .all())
        stuck = (session.query(PayOrder)
                 .filter(PayOrder.status == STATUS_PENDING, PayOrder.created_at < stuck_before)
                 .order_by(PayOrder.created_at)
                 .limit(max(limit - len(paid), 0))
                 .all())
        return paid + stuck


# ---------- 管理员定位用户 / 退款标记 ----------

def set_order_profile(out_trade_no: str, username: Optional[str], name: Optional[str]) -> bool:
    """下单后记下 TG 用户名 / 昵称快照（只在还没记过时写，不覆盖）。"""
    return _simple_update(out_trade_no, "记录下单 TG 资料", PayOrder.tg_username.is_(None), PayOrder.tg_name.is_(None),
                          tg_username=(username or None) and username[:64], tg_name=(name or None) and name[:128])


def set_notice_code(out_trade_no: str, code: str) -> bool:
    """记下付费开通时群提示里显示的打码码（每单只发一次群提示，后写覆盖先写）。"""
    return _simple_update(out_trade_no, "记录群提示码", notice_code=(code or "")[:96] or None)


def mark_refunded(out_trade_no: str, to_status: str, operator_tg: Optional[int], note: Optional[str] = None,
                  now: Optional[datetime] = None) -> bool:
    """已付款 / 已完成 -> 已退款 / 已拒付，记操作人、时间、备注。条件 UPDATE，重复点只命中一次。"""
    if to_status not in sql_pay.REFUND_STATUSES:
        raise ValueError(f"不能标记为 {to_status!r}")
    return _simple_update(out_trade_no, "标记退款", PayOrder.status.in_(sql_pay.REFUNDABLE_STATUSES),
                          status=to_status, refunded_at=_order_time(now), operator_tg=operator_tg,
                          refund_note=(note or None) and note[:255])


def set_refund_note(out_trade_no: str, note: str) -> bool:
    """给已退款 / 已拒付的订单写备注。"""
    return _simple_update(out_trade_no, "写退款备注", PayOrder.status.in_(sql_pay.REFUND_STATUSES),
                          refund_note=(note or None) and note[:255])


def get_orders_of_users(tgs: Sequence[int], limit_each: int = 20) -> List[PayOrder]:
    """若干用户的订单（最新在前）。管理员查人用。"""
    if not tgs:
        return []
    with Session() as session:
        rows = (session.query(PayOrder).filter(PayOrder.tg.in_(list(tgs)))
                .order_by(PayOrder.created_at.desc()).limit(limit_each * len(tgs)).all())
    return rows


def find_orders_by_trade_no(text: str, limit: int = 20) -> List[PayOrder]:
    """按支付平台单号查：完全一致或前缀。"""
    text = (text or "").strip()
    if not text:
        return []
    with Session() as session:
        return (session.query(PayOrder)
                .filter(or_(PayOrder.trade_no == text, PayOrder.trade_no.like(like_prefix(text), escape="\\")))
                .order_by(PayOrder.created_at.desc()).limit(limit).all())


def find_orders_by_crypto(text: str, limit: int = 20) -> List[PayOrder]:
    """按链上交易哈希（完全一致或前缀，至少 8 位）或收款地址（完全一致，同一地址会有很多单）查 USDT 订单。"""
    text = (text or "").strip()
    if len(text) < 8:
        return []
    with Session() as session:
        return (session.query(PayOrder)
                .filter(PayOrder.pay_channel.isnot(None),
                        or_(PayOrder.crypto_tx_hash == text,
                            PayOrder.crypto_tx_hash.like(like_prefix(text), escape="\\"),
                            PayOrder.crypto_address == text))
                .order_by(PayOrder.created_at.desc()).limit(limit).all())


def find_orders_by_goods_no(text: str, limit: int = 20) -> List[PayOrder]:
    """按传给支付平台的商品编号（DJ…）查：完全一致或前缀，不分大小写。"""
    text = (text or "").strip().upper()
    if len(text) < 4 or not text.startswith(GOODS_NO_PREFIX):
        return []
    with Session() as session:
        return (session.query(PayOrder)
                .filter(or_(PayOrder.goods_no == text, PayOrder.goods_no.like(like_prefix(text), escape="\\")))
                .order_by(PayOrder.created_at.desc()).limit(limit).all())


def find_orders_by_notice_code(fragment: str, limit: int = 50) -> List[PayOrder]:
    """群提示码里包含 fragment 的订单。数据库 LIKE 不分大小写，这里再按大小写精确过滤。"""
    fragment = (fragment or "").strip()
    if not fragment:
        return []
    with Session() as session:
        rows = (session.query(PayOrder)
                .filter(PayOrder.notice_code.like(like_contains(fragment), escape="\\"))
                .order_by(PayOrder.created_at.desc()).limit(limit).all())
    return [o for o in rows if fragment in (o.notice_code or "")]


def find_orders_by_username(username: str, limit: int = 20) -> List[PayOrder]:
    username = (username or "").strip().lstrip("@")
    if not username:
        return []
    with Session() as session:
        rows = (session.query(PayOrder).filter(func.lower(PayOrder.tg_username) == username.lower())
                .order_by(PayOrder.created_at.desc()).limit(limit).all())
    return [o for o in rows if (o.tg_username or "").lower() == username.lower()]


def orders_in_window(start: datetime, end: datetime, limit: int = 50) -> List[PayOrder]:
    """下单、付款、开通任一时间落在 [start, end] 内的订单，按下单时间排。"""
    with Session() as session:
        return (session.query(PayOrder)
                .filter(or_(and_(PayOrder.created_at >= start, PayOrder.created_at <= end),
                            and_(PayOrder.paid_at >= start, PayOrder.paid_at <= end),
                            and_(PayOrder.fulfilled_at >= start, PayOrder.fulfilled_at <= end)))
                .order_by(PayOrder.created_at).limit(limit).all())


def escape_like(text: str) -> str:
    """LIKE 模式转义（配合 escape="\\"）：码里的 _ 不能当通配符。"""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def like_prefix(text: str) -> str:
    return escape_like(text) + "%"


def like_contains(text: str) -> str:
    return "%" + escape_like(text) + "%"
