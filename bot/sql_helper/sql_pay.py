"""
付费商品表 pay_product 与订单表 pay_order 的模型，以及商品的增删改查。订单的查询和状态迁移见 sql_pay_order.py。

约定：
- 时间一律用 Bot 进程本地时间 datetime.now()（与 emby 表 cr/ex、定时任务一致），不用数据库 NOW()。
- 金额一律 Decimal / DECIMAL(10,2)。MySQL 5.7 没有 CHECK 约束，金额、库存、限购的合法性在这里的代码里校验。
- 商品 days 为空表示「永久」：开通时把到期时间设成 PERMANENT_EX（2099 年），没有别的特殊待遇。
- 库存 stock 为空表示不限；下单时用条件 UPDATE（stock > 0 才减）预占，取消/超时退回。
"""
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import List, Optional

from sqlalchemy import BigInteger, Column, DateTime, Index, Integer, Numeric, String, Text, func, update

from bot import LOGGER
from bot.sql_helper import Base, Session

KIND_REGISTER = "register"
KIND_RENEW = "renew"
KIND_ANY = "any"
# 体验服商品：绑定一台体验服（server_id），付款后等于自动兑换一张体验服开号资格码 / 续期码
KIND_XS_REGISTER = "xs_register"
KIND_XS_RENEW = "xs_renew"
KIND_XS_ANY = "xs_any"
# 白名单商品：付款后等于管理员给了白名单（emby.lv='a'，不改到期时间）；没号的先走付费开号再升白名单。没有时长（days 恒为空）
KIND_WHITELIST = "whitelist"
MAIN_KINDS = (KIND_REGISTER, KIND_RENEW, KIND_ANY, KIND_WHITELIST)
XS_KINDS = (KIND_XS_REGISTER, KIND_XS_RENEW, KIND_XS_ANY)
PRODUCT_KINDS = MAIN_KINDS + XS_KINDS
KIND_NAMES = {KIND_REGISTER: "注册", KIND_RENEW: "续期", KIND_ANY: "通用",
              KIND_XS_REGISTER: "体验服注册", KIND_XS_RENEW: "体验服续期", KIND_XS_ANY: "体验服通用",
              KIND_WHITELIST: "白名单"}
XS_DEFAULT_DESCRIPTION = "到期自动删除；主服被封或删号时体验号跟着处理"

# 订单的开通动作（下单时按用户有没有账号确定）
ACTION_REGISTER = "register"
ACTION_RENEW = "renew"
ACTION_RESTORE = "restore"  # 已加时，仅需恢复媒体服策略。旧版会跳过未知动作。
ACTION_XS_REGISTER = "xs_register"  # 发放体验服开号资格
ACTION_XS_RENEW = "xs_renew"        # 体验服续期
ACTION_WHITELIST = "whitelist"      # 已有账号升白名单（没号的白名单订单动作是 register，开号时一并升白名单）
ORDER_ACTIONS = (ACTION_REGISTER, ACTION_RENEW, ACTION_XS_REGISTER, ACTION_XS_RENEW, ACTION_WHITELIST, ACTION_RESTORE)
ACTION_NAMES = {ACTION_REGISTER: "注册", ACTION_RENEW: "续期", ACTION_XS_REGISTER: "体验服开号资格",
                ACTION_XS_RENEW: "体验服续期", ACTION_WHITELIST: "升白名单", ACTION_RESTORE: "已续期，待恢复播放"}

STATUS_PENDING = "pending"
STATUS_PAID = "paid"
STATUS_FULFILLED = "fulfilled"
STATUS_CANCELLED = "cancelled"
STATUS_EXPIRED = "expired"
STATUS_FAILED = "failed"      # 下单时网关出错且结果不确定（超时、HTTP 错误、验签失败等）
STATUS_REJECTED = "rejected"  # 下单时网关明确拒单（返回 code 失败，平台没建单）：不计入下单间隔和每小时次数
STATUS_REFUNDED = "refunded"      # 管理员标记：已退款（钱退回给用户）
STATUS_CHARGEBACK = "chargeback"  # 管理员标记：用户拒付 / 申诉被平台扣回
ORDER_STATUSES = (STATUS_PENDING, STATUS_PAID, STATUS_FULFILLED, STATUS_CANCELLED, STATUS_EXPIRED, STATUS_FAILED,
                  STATUS_REJECTED, STATUS_REFUNDED, STATUS_CHARGEBACK)
STATUS_NAMES = {
    STATUS_PENDING: "待支付", STATUS_PAID: "已付款", STATUS_FULFILLED: "已完成",
    STATUS_CANCELLED: "已取消", STATUS_EXPIRED: "已过期", STATUS_FAILED: "下单失败", STATUS_REJECTED: "平台拒单",
    STATUS_REFUNDED: "已退款", STATUS_CHARGEBACK: "已拒付",
}
# 只有钱真的收到了的订单（已付款 / 已完成）才能标记退款或拒付；标记后不再参与开通、对账、补单
REFUNDABLE_STATUSES = (STATUS_PAID, STATUS_FULFILLED)
REFUND_STATUSES = (STATUS_REFUNDED, STATUS_CHARGEBACK)
# 这些状态的订单之后收到付款时照常转为 paid（钱已收到，不能丢单）
LATE_PAYABLE_STATUSES = (STATUS_CANCELLED, STATUS_EXPIRED, STATUS_FAILED, STATUS_REJECTED)
# 付款通道（pay_order.pay_channel）：空 = 易支付
CHANNEL_USDT = "usdt"
# 计入「每人限购」的状态
LIMIT_COUNTED_STATUSES = (STATUS_PENDING, STATUS_PAID, STATUS_FULFILLED)

from bot.func_helper.renew_rule import PERMANENT_EX  # noqa: E402  永久 = 到期时间 2099 年

CENT = Decimal("0.01")
MAX_PRICE = Decimal("99999999.99")
NAME_MAX_LEN = 64
DESC_MAX_LEN = 255


class PayProduct(Base):
    __tablename__ = "pay_product"
    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(64), nullable=False)
    kind = Column(String(16), nullable=False)
    days = Column(Integer, nullable=True)  # 空 = 永久
    price = Column(Numeric(10, 2), nullable=False)
    stock = Column(Integer, nullable=True)  # 空 = 不限
    per_user_limit = Column(Integer, nullable=True)  # 空 = 不限
    enabled = Column(Integer, nullable=False, default=0, server_default="0")
    sort = Column(Integer, nullable=False, default=0, server_default="0")
    description = Column(String(255), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.now)
    updated_at = Column(DateTime, nullable=True)
    server_id = Column(String(50), nullable=True)  # 体验服商品绑定的体验服；主服商品为空

    @property
    def permanent(self) -> bool:
        return self.days is None

    @property
    def is_xserver(self) -> bool:
        return self.kind in XS_KINDS

    def __repr__(self):
        return f"<PayProduct {self.id} {self.name!r} kind={self.kind} days={self.days} price={self.price}>"


class PayOrder(Base):
    __tablename__ = "pay_order"
    __table_args__ = (
        Index("ix_pay_order_tg_created", "tg", "created_at"),
        Index("ix_pay_order_status_created", "status", "created_at"),
        Index("ix_pay_order_product_tg", "product_id", "tg"),
        Index("ix_pay_order_trade_no", "trade_no"),
        Index("ux_pay_order_goods_no", "goods_no", unique=True),
        Index("ix_pay_order_crypto_tx_hash", "crypto_tx_hash"),
    )
    out_trade_no = Column(String(64), primary_key=True, autoincrement=False)
    tg = Column(BigInteger, nullable=False)
    product_id = Column(Integer, nullable=False)
    # 商品快照：之后改价、改时长不影响已下的订单
    product_name = Column(String(64), nullable=False)
    product_kind = Column(String(16), nullable=False)
    action = Column(String(16), nullable=False)
    days = Column(Integer, nullable=True)  # 空 = 永久
    amount = Column(Numeric(10, 2), nullable=False)
    status = Column(String(16), nullable=False, default=STATUS_PENDING)
    stock_reserved = Column(Integer, nullable=False, default=0, server_default="0")
    trade_no = Column(String(64), nullable=True)
    pay_type = Column(String(16), nullable=True)
    pay_kind = Column(String(16), nullable=True)  # 网关返回 payurl / qrcode / urlscheme
    pay_value = Column(Text, nullable=True)
    # 二维码消息定位：取消、超时、付款成功、重复点购买时删除
    chat_id = Column(BigInteger, nullable=True)
    qr_message_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.now)
    paid_at = Column(DateTime, nullable=True)
    fulfilled_at = Column(DateTime, nullable=True)
    cancelled_at = Column(DateTime, nullable=True)
    expired_at = Column(DateTime, nullable=True)
    notify_raw = Column(Text, nullable=True)  # 已脱敏（去掉 sign / key）
    paid_source = Column(String(16), nullable=True)  # notify / reconcile / manual
    last_query_at = Column(DateTime, nullable=True)
    fulfill_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    last_fulfill_at = Column(DateTime, nullable=True)
    manual_reason = Column(String(32), nullable=True)  # 非空 = 需人工处理，自动开通不再处理它
    operator_tg = Column(BigInteger, nullable=True)  # 手动补单 / 关单的操作人
    fulfill_note = Column(String(255), nullable=True)
    server_id = Column(String(50), nullable=True)  # 体验服订单快照所属体验服
    # 付费开通后群提示里显示的那串打码码（只用来显示、不能兑换），管理员按群里看到的码反查订单用
    notice_code = Column(String(96), nullable=True)
    # 下单时的 TG 用户名 / 昵称快照（之后用户改名不影响），退款争议时核对用
    tg_username = Column(String(64), nullable=True)
    tg_name = Column(String(128), nullable=True)
    # 管理员标记退款 / 拒付的时间和备注（操作人记在 operator_tg）
    refunded_at = Column(DateTime, nullable=True)
    refund_note = Column(String(255), nullable=True)
    # 传给支付平台的商品名称（name）：不透明编号 DJ + 下单时间 yyyyMMddHHmmss + 6 位随机数字，平台订单通知里只看到它，
    # 看不出买的是什么。管理员可按它反查订单。旧订单（传的是真实商品名）为空
    goods_no = Column(String(32), nullable=True)
    # 付款通道：空 = 易支付（老订单和易支付订单都是空）；usdt = BEpusdt。USDT 订单的 pay_type 存交易类型（如 usdt.trc20），
    # trade_no 存 BEpusdt 的 trade_id
    pay_channel = Column(String(16), nullable=True)
    crypto_amount = Column(String(40), nullable=True)    # 应付（= 实收）加密货币数额，BEpusdt 原样返回的字符串，如 6.93
    crypto_address = Column(String(128), nullable=True)  # 收款地址
    crypto_tx_hash = Column(String(128), nullable=True)  # 链上交易哈希（到账后才有；Solana 签名约 88 字符）

    @property
    def permanent(self) -> bool:
        return self.days is None

    @property
    def is_usdt(self) -> bool:
        return self.pay_channel == CHANNEL_USDT

    def __repr__(self):
        return (f"<PayOrder {self.out_trade_no} tg={self.tg} product={self.product_id} action={self.action} "
                f"amount={self.amount} status={self.status}>")


class PayBlacklist(Base):
    """购买黑名单：在名单里的 TG 不能再买体验服商品（下单时拦截）。退款 / 拒付时自动加入，管理面板可查看、解除。"""
    __tablename__ = "pay_blacklist"
    tg = Column(BigInteger, primary_key=True, autoincrement=False)
    reason = Column(String(255), nullable=True)
    out_trade_no = Column(String(64), nullable=True)  # 因哪笔订单被拉黑（手动拉黑为空）
    operator_tg = Column(BigInteger, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.now)


# ---------- 校验 ----------

def parse_price(value) -> Decimal:
    """价格：大于 0、最多两位小数、不超过 DECIMAL(10,2) 上限。不接受 float。"""
    if isinstance(value, (float, bool)) or value is None:
        raise ValueError("价格格式不对")
    try:
        price = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ValueError("价格格式不对") from None
    if not price.is_finite() or price <= 0:
        raise ValueError("价格必须大于 0")
    if price != price.quantize(CENT):
        raise ValueError("价格最多两位小数")
    if price > MAX_PRICE:
        raise ValueError("价格过大")
    return price.quantize(CENT, rounding=ROUND_HALF_UP)


def parse_optional_int(value, what: str, minimum: int = 0) -> Optional[int]:
    """空、「-」、「不限」表示不限（None）；否则必须是 >= minimum 的整数。"""
    if value is None:
        return None
    text = str(value).strip()
    if text in ("", "-", "不限", "无"):
        return None
    if not text.lstrip("-").isdigit():
        raise ValueError(f"{what}必须是整数")
    number = int(text)
    if number < minimum or number > 2147483647:
        raise ValueError(f"{what}必须在 {minimum} 以上")
    return number


def parse_days(value) -> Optional[int]:
    """时长：正整数天数；「永久」返回 None。"""
    text = str(value or "").strip()
    if text in ("永久", "permanent", "forever"):
        return None
    if text.endswith("天"):
        text = text[:-1].strip()
    if not text.isdigit() or int(text) < 1 or int(text) > 36500:
        raise ValueError("时长必须是 1~36500 的天数，或写「永久」")
    return int(text)


def parse_kind(value) -> str:
    text = str(value or "").strip()
    for kind, name in KIND_NAMES.items():
        if text in (kind, name):
            return kind
    raise ValueError("类型只能是 注册 / 续期 / 通用 / 白名单 / 体验服注册 / 体验服续期 / 体验服通用")


def clean_server_id(value) -> Optional[str]:
    text = str(value or "").strip()
    if text in ("", "-", "无"):
        return None
    if len(text) > 50:
        raise ValueError("体验服编号最多 50 个字")
    return text


def validate_product(kind: str, days: Optional[int], server_id: Optional[str]) -> None:
    """体验服商品必须绑定体验服、不能永久；主服商品不能绑定体验服；白名单商品没有时长。不合法抛 ValueError。"""
    if kind not in PRODUCT_KINDS:
        raise ValueError(f"未知商品类型: {kind!r}")
    if kind == KIND_WHITELIST and days is not None:
        raise ValueError("白名单商品没有时长（时长写「永久」或不填）")
    if kind in XS_KINDS:
        if not server_id:
            raise ValueError("体验服商品要填「体验服」（体验服编号）")
        if days is None:
            raise ValueError("体验服商品不能设为永久，请填天数")
    elif server_id:
        raise ValueError("主服商品不能填「体验服」")


def clean_name(value) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("名称不能为空")
    if len(text) > NAME_MAX_LEN:
        raise ValueError(f"名称最多 {NAME_MAX_LEN} 个字")
    return text


def clean_description(value) -> Optional[str]:
    text = str(value or "").strip()
    if text in ("", "-", "无"):
        return None
    if len(text) > DESC_MAX_LEN:
        raise ValueError(f"说明最多 {DESC_MAX_LEN} 个字")
    return text


def days_text(days: Optional[int]) -> str:
    return "永久" if days is None else f"{days} 天"


def term_text(kind: Optional[str], days: Optional[int]) -> str:
    """商品 / 订单的时长显示：白名单商品显示「白名单（永久）」，其余同 days_text。"""
    return "白名单（永久）" if kind == KIND_WHITELIST else days_text(days)


# ---------- 商品 ----------

def create_product(name: str, kind: str, days: Optional[int], price: Decimal, stock: Optional[int] = None,
                   per_user_limit: Optional[int] = None, sort: int = 0, description: Optional[str] = None,
                   enabled: bool = False, server_id: Optional[str] = None) -> Optional[PayProduct]:
    server_id = clean_server_id(server_id)
    validate_product(kind, days, server_id)
    description = clean_description(description)
    if kind in XS_KINDS and description is None:
        description = XS_DEFAULT_DESCRIPTION  # 体验服商品默认写明到期删除与跟随主服处理
    product = PayProduct(name=clean_name(name), kind=kind, days=days, price=parse_price(price), stock=stock,
                         per_user_limit=per_user_limit, sort=int(sort or 0),
                         description=description, enabled=1 if enabled else 0,
                         created_at=datetime.now(), server_id=server_id)
    with Session() as session:
        try:
            session.add(product)
            session.commit()
            session.refresh(product)
            session.expunge(product)
            return product
        except Exception as e:
            session.rollback()
            LOGGER.error(f"新建商品失败: {type(e).__name__}")
            return None


def get_product(product_id: int) -> Optional[PayProduct]:
    with Session() as session:
        return session.get(PayProduct, product_id)


def list_products(only_enabled: bool = False) -> List[PayProduct]:
    with Session() as session:
        query = session.query(PayProduct)
        if only_enabled:
            query = query.filter(PayProduct.enabled == 1)
        return query.order_by(PayProduct.sort, PayProduct.id).all()


def list_buyable_products(action: str) -> List[PayProduct]:
    """上架中、类型匹配（注册动作：注册/通用/白名单；续期动作：续期/通用/白名单）、库存未售罄的商品。"""
    kinds = (KIND_REGISTER, KIND_ANY, KIND_WHITELIST) if action == ACTION_REGISTER \
        else (KIND_RENEW, KIND_ANY, KIND_WHITELIST)
    with Session() as session:
        return (session.query(PayProduct)
                .filter(PayProduct.enabled == 1, PayProduct.kind.in_(kinds))
                .filter((PayProduct.stock.is_(None)) | (PayProduct.stock > 0))
                .order_by(PayProduct.sort, PayProduct.id)
                .all())


def list_buyable_xs_products(server_id: str, has_xs_account: bool) -> List[PayProduct]:
    """某台体验服上架中、类型匹配（没体验号：体验服注册/通用；有体验号：体验服续期/通用）、有库存的商品。"""
    kinds = (KIND_XS_RENEW, KIND_XS_ANY) if has_xs_account else (KIND_XS_REGISTER, KIND_XS_ANY)
    with Session() as session:
        return (session.query(PayProduct)
                .filter(PayProduct.enabled == 1, PayProduct.kind.in_(kinds), PayProduct.server_id == server_id)
                .filter((PayProduct.stock.is_(None)) | (PayProduct.stock > 0))
                .order_by(PayProduct.sort, PayProduct.id)
                .all())


_EDITABLE = {"name", "kind", "days", "price", "stock", "per_user_limit", "sort", "description", "enabled",
             "server_id"}


def validate_product_change(product: PayProduct, **values) -> None:
    """改单个字段前，按改后的类型、时长、体验服整体校验（体验服商品不能永久、必须绑定体验服等）。"""
    validate_product(values.get("kind", product.kind),
                     values["days"] if "days" in values else product.days,
                     values["server_id"] if "server_id" in values else product.server_id)


def update_product(product_id: int, **values) -> bool:
    """修改商品字段（已校验过的值）。days / stock / per_user_limit / description 允许设为 None。"""
    unknown = set(values) - _EDITABLE
    if unknown:
        raise ValueError(f"不能修改的字段: {sorted(unknown)}")
    values["updated_at"] = datetime.now()
    with Session() as session:
        try:
            result = session.execute(update(PayProduct).where(PayProduct.id == product_id).values(**values))
            session.commit()
            return result.rowcount == 1
        except Exception as e:
            session.rollback()
            LOGGER.error(f"修改商品失败 id={product_id}: {type(e).__name__}")
            return False


def count_product_orders(product_id: int) -> int:
    with Session() as session:
        return int(session.query(func.count(PayOrder.out_trade_no))
                   .filter(PayOrder.product_id == product_id).scalar() or 0)


def count_product_sales(product_id: int) -> int:
    with Session() as session:
        return int(session.query(func.count(PayOrder.out_trade_no))
                   .filter(PayOrder.product_id == product_id,
                           PayOrder.status.in_((STATUS_PAID, STATUS_FULFILLED))).scalar() or 0)


def delete_product(product_id: int) -> str:
    """删除商品。有订单的商品不能删（只能下架），返回 'has_orders'；成功 'ok'；不存在 'not_found'；出错 'error'。"""
    with Session() as session:
        try:
            product = session.query(PayProduct).filter(PayProduct.id == product_id).with_for_update().first()
            if product is None:
                session.rollback()
                return "not_found"
            has_orders = session.query(PayOrder.out_trade_no).filter(PayOrder.product_id == product_id).first()
            if has_orders is not None:
                session.rollback()
                return "has_orders"
            session.delete(product)
            session.commit()
            return "ok"
        except Exception as e:
            session.rollback()
            LOGGER.error(f"删除商品失败 id={product_id}: {type(e).__name__}")
            return "error"


# ---------- 库存（在调用方事务里执行，不提交） ----------

STOCK_UNLIMITED = "unlimited"
STOCK_RESERVED = "reserved"
STOCK_SOLD_OUT = "sold_out"
STOCK_NOT_FOUND = "not_found"


def reserve_stock(session, product_id: int) -> str:
    """
    预占 1 件库存。返回 STOCK_*：
    - unlimited：库存不限，没有占用（订单 stock_reserved 记 0）；
    - reserved：条件 UPDATE（stock > 0 才减）命中，占用 1 件（订单 stock_reserved 记 1）；
    - sold_out：库存为 0；not_found：商品不存在。
    """
    row = session.query(PayProduct.id, PayProduct.stock).filter(PayProduct.id == product_id).first()
    if row is None:
        return STOCK_NOT_FOUND
    if row.stock is None:
        return STOCK_UNLIMITED
    result = session.execute(update(PayProduct)
                             .where(PayProduct.id == product_id, PayProduct.stock > 0)
                             .values(stock=PayProduct.stock - 1))
    return STOCK_RESERVED if result.rowcount == 1 else STOCK_SOLD_OUT


def release_stock(session, product_id: int) -> None:
    """退回 1 件库存（stock 为空即不限时不动）。"""
    session.execute(update(PayProduct)
                    .where(PayProduct.id == product_id, PayProduct.stock.isnot(None))
                    .values(stock=PayProduct.stock + 1))


# ---------- 购买黑名单 ----------

def blacklist_get(tg: int) -> Optional[PayBlacklist]:
    with Session() as session:
        try:
            return session.get(PayBlacklist, int(tg))
        except Exception as e:  # noqa: BLE001
            LOGGER.error(f"读取购买黑名单失败 tg={tg}: {type(e).__name__}")
            return None


def is_blacklisted(tg: int) -> bool:
    return blacklist_get(tg) is not None


def blacklist_add(tg: int, reason: Optional[str] = None, out_trade_no: Optional[str] = None,
                  operator_tg: Optional[int] = None) -> bool:
    """加入黑名单；已在名单里则更新原因 / 订单 / 操作人（保留最早的拉黑时间）。"""
    with Session() as session:
        try:
            row = session.get(PayBlacklist, int(tg))
            if row is None:
                session.add(PayBlacklist(tg=int(tg), reason=(reason or None) and reason[:255],
                                         out_trade_no=out_trade_no, operator_tg=operator_tg,
                                         created_at=datetime.now()))
            else:
                if reason:
                    row.reason = reason[:255]
                if out_trade_no:
                    row.out_trade_no = out_trade_no
                if operator_tg is not None:
                    row.operator_tg = operator_tg
            session.commit()
            return True
        except Exception as e:  # noqa: BLE001
            session.rollback()
            LOGGER.error(f"加入购买黑名单失败 tg={tg}: {type(e).__name__}")
            return False


def blacklist_remove(tg: int) -> bool:
    with Session() as session:
        try:
            count = session.query(PayBlacklist).filter(PayBlacklist.tg == int(tg)).delete()
            session.commit()
            return count > 0
        except Exception as e:  # noqa: BLE001
            session.rollback()
            LOGGER.error(f"解除购买黑名单失败 tg={tg}: {type(e).__name__}")
            return False


def blacklist_list(page: int = 1, size: int = 10):
    """最近拉黑的在前。返回 (本页, 总数)。"""
    with Session() as session:
        query = session.query(PayBlacklist)
        total = query.count()
        rows = (query.order_by(PayBlacklist.created_at.desc())
                .offset(max(page - 1, 0) * size).limit(size).all())
        return rows, total
