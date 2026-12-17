"""
体验服管理：查人 / 查单（管理员用，只读）。不依赖 Pyrogram，面板 xserver_lookup.py 只负责按钮和发消息。

一个输入框，自动识别、所有可能的匹配都跑一遍再合并：
- 时间点：「12-13 01:38」「2026-12-13 01:38」「01:38」→ 前后若干分钟内的下单 / 付款 / 开通 / 开号 / 兑换；
- 订单号（30 位，或其中一段，如列表里显示的末 8 位）、支付平台单号（完整或前缀）、
  平台商品编号（DJ 开头，下单时传给支付平台的商品名称，平台通知里看到的就是它；完整或前缀）；
- 群提示里的码（前缀即可，如 XREG_zkS；带不带 logo、░ 都行）：付费开通的码记在 pay_order.notice_code，
  真兑换码在 xserver_code（已使用的）；
- TG ID、@用户名（tg_profile / 订单快照，没有记录时可实时解析）、Emby 用户名（体验服账号 / 开号流水 / 主服）、昵称。

账号到期或被删后 xserver_account 行会消失，所以列表和详情以开号历史 xserver_history + 开号流水 xserver_open_log
为主，账号行只是「现在还在不在」。来源（付费订单 / 兑换码 / 管理员发放 / 积分 / 免费）：新开的号按开号流水里记的
开通方式；老数据没有流水，按开号前的已完成体验服订单 / 已用开号资格码推断，并标「推断」。
"""
import asyncio
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Dict, List, Optional, Tuple

from bot import LOGGER

WINDOW_MINUTES = 10
WINDOW_CHOICES = (10, 30, 120)
ORDER_LIMIT = 10
LOOKUP_TIMEOUT_SECONDS = 5
GRANT_SLACK = timedelta(minutes=2)  # 开号时间与资格到账时间的容差

CODE_MARKERS = ("XREG_", "XRNV_", "Register_", "Renew_")
MASK_CHAR = "░"

SRC_PAY = "pay"
SRC_CODE = "code"
SRC_SHORT = {SRC_PAY: "付费", SRC_CODE: "兑换码"}
SRC_LONG = {SRC_PAY: "付费订单", SRC_CODE: "兑换码"}
CHANNEL_LONG = {"points": "积分兑换", "free": "免费通道（主服用户 / 白名单）"}
CHANNEL_SHORT = {"points": "积分", "free": "免费"}


# ---------- 可注入的 TG 资料查询（测试替换） ----------

ProfileFetcher = Callable[[object], Awaitable[Optional[Tuple[int, Optional[str], Optional[str]]]]]


async def _default_fetch(key) -> Optional[Tuple[int, Optional[str], Optional[str]]]:
    """key 为 TG ID 或 @用户名 → (tg, 用户名, 昵称)。"""
    import bot as bot_pkg  # 延迟导入：测试和导入期不创建 Pyrogram Client
    from bot.sql_helper.sql_tg_profile import display_name
    chat = await bot_pkg.bot.get_chat(key)
    return chat.id, getattr(chat, "username", None), display_name(getattr(chat, "first_name", None),
                                                                  getattr(chat, "last_name", None))


_fetcher: Optional[ProfileFetcher] = _default_fetch


def set_profile_fetcher(fn: Optional[ProfileFetcher]) -> Optional[ProfileFetcher]:
    global _fetcher
    old, _fetcher = _fetcher, fn
    return old


async def fetch_profile(key, write_back: bool = True):
    """实时向 TG 取资料并回写 tg_profile。取不到返回 None（不抛异常）。"""
    fn = _fetcher
    if fn is None:
        return None
    try:
        got = await asyncio.wait_for(fn(key), timeout=LOOKUP_TIMEOUT_SECONDS)
    except Exception as e:  # noqa: BLE001
        LOGGER.info(f"查人：取 TG 资料失败 {type(e).__name__}")
        return None
    if not got or got[0] is None:
        return None
    if write_back:
        from bot.sql_helper.sql_tg_profile import upsert_profile
        upsert_profile(got[0], got[1], got[2])
    return got


async def backfill_profiles(tgs, max_count: int = 10) -> int:
    """没有 tg_profile 记录的用户，用 get_chat 补并回写（列表页每页最多 max_count 个）。返回补到的个数。"""
    from bot.sql_helper.sql_tg_profile import get_profiles
    have = get_profiles(tgs)
    missing = [t for t in dict.fromkeys(tgs) if t not in have][:max_count]
    if not missing:
        return 0
    got = await asyncio.gather(*(fetch_profile(t) for t in missing))
    return sum(1 for g in got if g)


# ---------- 输入识别 ----------

_TIME_PATTERNS = (
    re.compile(r"^(?P<y>\d{4})-(?P<m>\d{1,2})-(?P<d>\d{1,2})\s*(?P<H>\d{1,2}):(?P<M>\d{2})(?::(?P<S>\d{2}))?$"),
    re.compile(r"^(?P<m>\d{1,2})-(?P<d>\d{1,2})\s*(?P<H>\d{1,2}):(?P<M>\d{2})(?::(?P<S>\d{2}))?$"),
    re.compile(r"^(?P<H>\d{1,2}):(?P<M>\d{2})(?::(?P<S>\d{2}))?$"),
)


def _norm_time_text(text: str) -> str:
    t = (text or "").strip()
    for a, b in (("：", ":"), ("/", "-"), ("年", "-"), ("月", "-"), ("日", " "), ("号", " "), ("T", " ")):
        t = t.replace(a, b)
    t = re.sub(r"\s+", " ", t).strip()
    return re.sub(r"\s*-\s*", "-", t)


def parse_time(text: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """解析时间点（北京时间，与数据库一致）。没写年份 / 日期时取最近一次已经过去的那个时间。"""
    now = now or datetime.now()
    t = _norm_time_text(text)
    for pat in _TIME_PATTERNS:
        m = pat.match(t)
        if not m:
            continue
        g = m.groupdict()
        try:
            hh, mm, ss = int(g["H"]), int(g["M"]), int(g.get("S") or 0)
            if g.get("m") is None:
                at = now.replace(hour=hh, minute=mm, second=ss, microsecond=0)
                if at > now + timedelta(minutes=1):
                    at -= timedelta(days=1)
                return at
            year = int(g["y"]) if g.get("y") else now.year
            at = datetime(year, int(g["m"]), int(g["d"]), hh, mm, ss)
            if not g.get("y") and at > now + timedelta(days=1):
                at = at.replace(year=year - 1)
            return at
        except ValueError:
            return None
    return None


def code_fragment(text: str) -> Optional[str]:
    """看起来像群提示里的码：去掉 ░ 和空白后返回用来匹配的片段；不像返回 None。"""
    t = (text or "").strip()
    if not t:
        return None
    if MASK_CHAR in t or any(m in t for m in CODE_MARKERS):
        frag = t.replace(MASK_CHAR, "").strip()
        return frag if len(frag) >= 4 else None
    return None


# ---------- 数据读取（只读） ----------

def _session():
    from bot.sql_helper import Session
    return Session()


def _xs_models():
    from bot.sql_helper.sql_xserver import XserverAccount, XserverCode, XserverHistory, XserverOpenLog
    return XserverAccount, XserverCode, XserverHistory, XserverOpenLog


def _server_name(sid: Optional[str]) -> str:
    import bot as bot_pkg
    for xc in (getattr(getattr(bot_pkg, "config", None), "xservers", None) or []):
        if xc.id == sid:
            return xc.name
    return sid or "-"


def _grant_events(orders, codes, sid: str, tg: int) -> List[Tuple[datetime, str]]:
    """某人在某服拿到开号资格的时间点：已完成（含之后退款）的体验服资格订单、已用的开号资格码。"""
    from bot.sql_helper.sql_pay import ACTION_XS_REGISTER, REFUND_STATUSES, STATUS_FULFILLED
    events = []
    for o in orders:
        if o.tg != tg or o.server_id != sid or o.fulfilled_at is None:
            continue
        if o.status not in (STATUS_FULFILLED,) + REFUND_STATUSES:
            continue
        if o.action == ACTION_XS_REGISTER or " granted " in f" {o.fulfill_note or ''} ":
            events.append((o.fulfilled_at, SRC_PAY))
    for c in codes:
        if c.used == tg and c.server_id == sid and c.kind == "reg" and c.usedtime is not None:
            events.append((c.usedtime, SRC_CODE))
    return sorted(events)


@dataclass
class Source:
    short: str
    long: str
    inferred: bool = False


def infer_source(opened_at: Optional[datetime], channel: Optional[str], grants: List[Tuple[datetime, str]],
                 since: Optional[datetime] = None, now: Optional[datetime] = None) -> Source:
    """
    一次开号（或待开号资格）的来源。channel 是开号流水记的开通方式（老数据为 None）；grants 是资格到账事件。
    只看 (since, opened_at] 之间到账的资格（since = 上一次开号）。
    """
    if channel in CHANNEL_LONG:
        return Source(CHANNEL_SHORT[channel], CHANNEL_LONG[channel])
    ref = (opened_at or now or datetime.now()) + GRANT_SLACK
    kinds = []
    for at, kind in sorted(grants, reverse=True):
        if at <= ref and (since is None or at > since) and kind not in kinds:
            kinds.append(kind)
    if kinds:
        return Source("+".join(SRC_SHORT[k] for k in kinds), " + ".join(SRC_LONG[k] for k in kinds),
                      inferred=channel is None)
    if channel == "grant":
        return Source("管理员", "管理员发放")
    if opened_at is None:
        return Source("管理员", "管理员发放", inferred=True)
    return Source("未记录", "未记录（管理员发放 / 免费 / 积分，旧数据）", inferred=True)


@dataclass
class XsRow:
    """体验服列表 / 详情里的一个人在一台服上的情况。"""
    server_id: str
    tg: int
    name: Optional[str] = None
    cr: Optional[datetime] = None
    ex: Optional[datetime] = None
    state: str = ""            # 正常 / 已封印 / 待开号 / 已删除
    us: int = 0
    open_count: int = 0
    first_cr: Optional[datetime] = None
    last_cr: Optional[datetime] = None
    source: Optional[Source] = None
    opens: list = field(default_factory=list)  # 开号流水（最新在前）
    exists: bool = False


def _state_of(a) -> str:
    if a is None:
        return "已删除"
    if not a.embyid:
        return "待开号"
    return {"b": "正常", "c": "已封印"}.get(a.lv or "", a.lv or "-")


def _build_rows(sid: str, accounts, hists, opens, orders, codes, now: datetime) -> List[XsRow]:
    acc = {a.tg: a for a in accounts}
    hist = {h.tg: h for h in hists}
    logs: Dict[int, list] = {}
    for log in sorted(opens, key=lambda x: x.opened_at, reverse=True):
        logs.setdefault(log.tg, []).append(log)
    rows = []
    for tg in dict.fromkeys(list(acc) + list(hist) + list(logs)):
        a, h, lg = acc.get(tg), hist.get(tg), logs.get(tg, [])
        row = XsRow(server_id=sid, tg=tg, exists=a is not None, state=_state_of(a), opens=lg,
                    us=int(getattr(a, "us", 0) or 0))
        if a is not None and a.embyid:
            row.name, row.cr, row.ex = a.name, a.cr, a.ex
        elif lg:
            row.name, row.cr, row.ex = lg[0].emby_name, lg[0].opened_at, lg[0].ex
        elif h is not None:
            row.cr = h.last_cr
        if h is not None:
            row.open_count, row.first_cr, row.last_cr = int(h.open_count or 0), h.first_cr, h.last_cr
        else:
            row.open_count = len(lg)
        if row.state == "待开号" and (lg or h is not None):
            row.state = "待开号（开过号）"
        grants = _grant_events(orders, codes, sid, tg)
        channel = lg[0].channel if (lg and row.cr and abs((lg[0].opened_at - row.cr).total_seconds()) < 300) else None
        since = lg[1].opened_at if len(lg) > 1 else None
        if row.state.startswith("待开号"):
            # 还没用的资格：看最近一次开号之后到账的
            row.source = infer_source(None, None, grants, since=row.last_cr or (lg[0].opened_at if lg else None),
                                      now=now)
        else:
            row.source = infer_source(row.cr, channel, grants, since=since, now=now)
        rows.append(row)
    rows.sort(key=lambda r: (r.cr is None, -(r.cr.timestamp() if r.cr else 0), r.tg))
    return rows


def server_rows(sid: str, now: Optional[datetime] = None) -> List[XsRow]:
    """某台体验服的全部开号记录（含已删除的），按开号时间倒序，没开过号（待开号）的排最后。"""
    from bot.sql_helper.sql_pay import PayOrder
    XserverAccount, XserverCode, XserverHistory, XserverOpenLog = _xs_models()
    with _session() as s:
        accounts = s.query(XserverAccount).filter(XserverAccount.server_id == sid).all()
        hists = s.query(XserverHistory).filter(XserverHistory.server_id == sid).all()
        opens = s.query(XserverOpenLog).filter(XserverOpenLog.server_id == sid).all()
        orders = s.query(PayOrder).filter(PayOrder.server_id == sid).all()
        codes = s.query(XserverCode).filter(XserverCode.server_id == sid, XserverCode.used.isnot(None)).all()
    return _build_rows(sid, accounts, hists, opens, orders, codes, now or datetime.now())


@dataclass
class UserRecord:
    tg: int
    profile: object = None
    main: object = None
    blacklist: object = None
    xs: List[XsRow] = field(default_factory=list)
    orders: list = field(default_factory=list)
    codes: list = field(default_factory=list)


def user_record(tg: int, now: Optional[datetime] = None) -> UserRecord:
    from bot.sql_helper.sql_emby import Emby
    from bot.sql_helper.sql_pay import PayOrder, blacklist_get
    from bot.sql_helper.sql_tg_profile import get_profile
    XserverAccount, XserverCode, XserverHistory, XserverOpenLog = _xs_models()
    now = now or datetime.now()
    with _session() as s:
        accounts = s.query(XserverAccount).filter(XserverAccount.tg == tg).all()
        hists = s.query(XserverHistory).filter(XserverHistory.tg == tg).all()
        opens = s.query(XserverOpenLog).filter(XserverOpenLog.tg == tg).all()
        orders = s.query(PayOrder).filter(PayOrder.tg == tg).order_by(PayOrder.created_at.desc()).all()
        codes = (s.query(XserverCode).filter(XserverCode.used == tg)
                 .order_by(XserverCode.usedtime.desc()).all())
        main = s.get(Emby, tg)
    rec = UserRecord(tg=tg, profile=get_profile(tg), main=main, blacklist=blacklist_get(tg),
                     orders=orders, codes=codes)
    sids = list(dict.fromkeys([a.server_id for a in accounts] + [h.server_id for h in hists]
                              + [o.server_id for o in opens]))
    for sid in sids:
        rec.xs.extend(_build_rows(sid, [a for a in accounts if a.server_id == sid],
                                  [h for h in hists if h.server_id == sid],
                                  [o for o in opens if o.server_id == sid], orders, codes, now))
    return rec


# ---------- 搜索 ----------

@dataclass
class Event:
    at: datetime
    tg: int
    text: str


@dataclass
class SearchResult:
    query: str
    hits: "OrderedDict[int, List[str]]" = field(default_factory=OrderedDict)
    events: List[Event] = field(default_factory=list)
    window: Optional[Tuple[datetime, datetime]] = None
    at: Optional[datetime] = None
    minutes: int = WINDOW_MINUTES

    def add(self, tg, why: str):
        if tg is None:
            return
        reasons = self.hits.setdefault(int(tg), [])
        if why not in reasons:
            reasons.append(why)


def _t(dt: Optional[datetime], fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    return dt.strftime(fmt) if dt else "-"


def search_window(at: datetime, minutes: int = WINDOW_MINUTES) -> SearchResult:
    """时间点前后 minutes 分钟内的下单 / 付款 / 开通 / 开号 / 兑换码，按时间排。"""
    from bot.sql_helper import sql_pay_order
    from bot.sql_helper.sql_pay import STATUS_NAMES
    XserverAccount, XserverCode, XserverHistory, XserverOpenLog = _xs_models()
    start, end = at - timedelta(minutes=minutes), at + timedelta(minutes=minutes)
    res = SearchResult(query=_t(at, "%m-%d %H:%M"), window=(start, end), at=at, minutes=minutes)
    inside = lambda dt: dt is not None and start <= dt <= end  # noqa: E731
    for o in sql_pay_order.orders_in_window(start, end):
        what = f"{o.product_name} {o.amount}元 …{o.out_trade_no[-8:]}（{STATUS_NAMES.get(o.status, o.status)}）"
        for dt, verb in ((o.created_at, "下单"), (o.paid_at, "付款"), (o.fulfilled_at, "开通")):
            if inside(dt):
                res.events.append(Event(dt, o.tg, f"{verb} {what}"))
        res.add(o.tg, f"{_t(o.created_at, '%m-%d %H:%M')} 下单 {o.product_name}")
    seen_open = set()
    with _session() as s:
        logs = s.query(XserverOpenLog).filter(XserverOpenLog.opened_at >= start,
                                              XserverOpenLog.opened_at <= end).all()
        accs = s.query(XserverAccount).filter(XserverAccount.cr >= start, XserverAccount.cr <= end).all()
        hists = s.query(XserverHistory).filter(XserverHistory.last_cr >= start, XserverHistory.last_cr <= end).all()
        codes = s.query(XserverCode).filter(XserverCode.usedtime >= start, XserverCode.usedtime <= end).all()
    for log in logs:
        seen_open.add((log.server_id, log.tg))
        res.events.append(Event(log.opened_at, log.tg, f"开号 {_server_name(log.server_id)} `{log.emby_name or '-'}`"))
        res.add(log.tg, f"{_t(log.opened_at, '%m-%d %H:%M')} 开号 {log.emby_name or ''}".strip())
    for a in accs:
        if (a.server_id, a.tg) in seen_open or not a.embyid:
            continue
        seen_open.add((a.server_id, a.tg))
        res.events.append(Event(a.cr, a.tg, f"开号 {_server_name(a.server_id)} `{a.name or '-'}`"))
        res.add(a.tg, f"{_t(a.cr, '%m-%d %H:%M')} 开号 {a.name or ''}".strip())
    for h in hists:
        if (h.server_id, h.tg) in seen_open:
            continue
        res.events.append(Event(h.last_cr, h.tg, f"开号 {_server_name(h.server_id)}（账号已删除）"))
        res.add(h.tg, f"{_t(h.last_cr, '%m-%d %H:%M')} 开号（已删除）")
    for c in codes:
        res.events.append(Event(c.usedtime, c.used, f"兑换体验服码 `{c.code}`"))
        res.add(c.used, f"{_t(c.usedtime, '%m-%d %H:%M')} 兑换码")
    res.events.sort(key=lambda e: e.at)
    return res


def _exists_tg(tg: int) -> bool:
    from bot.sql_helper.sql_emby import Emby
    from bot.sql_helper.sql_pay import PayOrder
    from bot.sql_helper.sql_tg_profile import TgProfile
    XserverAccount, XserverCode, XserverHistory, XserverOpenLog = _xs_models()
    with _session() as s:
        for model, col in ((PayOrder, PayOrder.tg), (XserverAccount, XserverAccount.tg),
                           (XserverHistory, XserverHistory.tg), (Emby, Emby.tg), (TgProfile, TgProfile.tg),
                           (XserverCode, XserverCode.used)):
            if s.query(model).filter(col == tg).first() is not None:
                return True
    return False


def _match_names(text: str, res: SearchResult) -> None:
    from bot.sql_helper.sql_emby import Emby
    from bot.sql_helper.sql_pay_order import like_contains
    from bot.sql_helper.sql_tg_profile import find_by_name, find_by_username
    XserverAccount, XserverCode, XserverHistory, XserverOpenLog = _xs_models()
    pat = like_contains(text)
    with _session() as s:
        for a in (s.query(XserverAccount).filter(XserverAccount.name.like(pat, escape="\\")).limit(20).all()):
            res.add(a.tg, f"体验服用户名 {a.name}")
        for log in (s.query(XserverOpenLog).filter(XserverOpenLog.emby_name.like(pat, escape="\\")).limit(20).all()):
            res.add(log.tg, f"体验服用户名 {log.emby_name}")
        for e in s.query(Emby).filter(Emby.name == text).limit(5).all():
            res.add(e.tg, f"主服用户名 {e.name}")
    for p in find_by_username(text):
        res.add(p.tg, f"@{p.username}")
    for p in find_by_name(text):
        res.add(p.tg, f"昵称 {p.name}")


async def search(text: str, now: Optional[datetime] = None, live: bool = True) -> SearchResult:
    """自动识别输入并合并所有匹配。时间点单独处理（返回时间线）。"""
    from bot.sql_helper import sql_pay_order
    from bot.sql_helper.sql_pay import PayOrder
    from bot.sql_helper.sql_tg_profile import find_by_username
    XserverAccount, XserverCode, XserverHistory, XserverOpenLog = _xs_models()
    text = (text or "").strip()
    at = parse_time(text, now)
    if at is not None:
        return search_window(at)
    res = SearchResult(query=text)
    if not text:
        return res

    if text.startswith("@") or re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", text):
        name = text.lstrip("@")
        for p in find_by_username(name):
            res.add(p.tg, f"@{p.username}")
        for o in sql_pay_order.find_orders_by_username(name):
            res.add(o.tg, f"下单时 @{o.tg_username}")
        if text.startswith("@") and not res.hits and live:
            got = await fetch_profile(f"@{name}")
            if got:
                res.add(got[0], f"@{got[1] or name}（实时解析）")

    frag = code_fragment(text)
    if frag:
        for o in sql_pay_order.find_orders_by_notice_code(frag):
            res.add(o.tg, f"群提示码 {o.notice_code}（订单 …{o.out_trade_no[-8:]}）")
        with _session() as s:
            codes = (s.query(XserverCode).filter(XserverCode.used.isnot(None),
                                                 XserverCode.code.like(sql_pay_order.like_contains(frag), escape="\\"))
                     .limit(50).all())
        for c in codes:
            if frag in c.code:
                res.add(c.used, f"兑换码 {c.code}")

    if re.fullmatch(r"[0-9a-f]{6,30}", text):
        with _session() as s:
            orders = (s.query(PayOrder)
                      .filter(PayOrder.out_trade_no.like(sql_pay_order.like_contains(text), escape="\\"))
                      .order_by(PayOrder.created_at.desc()).limit(20).all())
        for o in orders:
            res.add(o.tg, f"订单号 {o.out_trade_no}")

    if re.fullmatch(r"[Dd][Jj]\d{2,20}", text):
        for o in sql_pay_order.find_orders_by_goods_no(text):
            res.add(o.tg, f"平台商品编号 {o.goods_no}（订单 …{o.out_trade_no[-8:]}）")

    if re.fullmatch(r"[A-Za-z0-9_\-]{8,64}", text) and not text.isdigit() or (text.isdigit() and len(text) >= 14):
        for o in sql_pay_order.find_orders_by_trade_no(text):
            res.add(o.tg, f"平台单号 {o.trade_no}")

    if re.fullmatch(r"[A-Za-z0-9]{8,128}", text) and not text.isdigit():
        for o in sql_pay_order.find_orders_by_crypto(text):
            what = "交易哈希" if o.crypto_tx_hash and o.crypto_tx_hash.startswith(text) else "收款地址"
            res.add(o.tg, f"USDT {what}（订单 …{o.out_trade_no[-8:]}）")

    if text.lstrip("-").isdigit() and len(text) <= 13:
        tg = int(text)
        if _exists_tg(tg):
            res.add(tg, "TG ID")

    if not frag and not text.startswith("@"):
        _match_names(text, res)
    return res


# ---------- 文本 ----------

def clean(text, n: int = 40) -> str:
    """去掉会打断 Markdown 的字符，截断。用户可控的文字（昵称、用户名）一律过一遍。"""
    t = "" if text is None else str(text)
    for ch in "[]()`*\r\n":
        t = t.replace(ch, "")
    t = t.replace("__", "_").replace("~~", "~").replace("||", "|").strip()
    return t if len(t) <= n else t[:n - 1] + "…"


def who(tg: int, profile=None, fallback_username: Optional[str] = None, fallback_name: Optional[str] = None) -> str:
    """[昵称](tg://user?id=) @用户名"""
    username = getattr(profile, "username", None) or fallback_username
    name = getattr(profile, "name", None) or fallback_name
    label = clean(name, 24) or str(tg)
    text = f"[{label}](tg://user?id={tg})"
    if username:
        text += f" @{clean(username, 32)}"
    return text


def _pay_type(t) -> str:
    try:
        from bot.payments.qr_messages import PAY_TYPE_NAMES
        from bot.schemas.usdt_chains import is_trade_type, label
        if is_trade_type(t):
            return label(t)
        return PAY_TYPE_NAMES.get(t or "", t or "-")
    except Exception:  # noqa: BLE001
        return t or "-"


def order_block(o, index: Optional[int] = None) -> str:
    from bot.sql_helper.sql_pay import STATUS_NAMES, term_text
    head = f"{index}. " if index is not None else ""
    srv = f" · {_server_name(o.server_id)}" if o.server_id else " · 主服"
    lines = [f"{head}`{o.out_trade_no}` **{STATUS_NAMES.get(o.status, o.status)}**",
             f"   {clean(o.product_name, 30)}（{term_text(o.product_kind, o.days)}）{srv} · **{o.amount} 元** · "
             f"{_pay_type(o.pay_type)}",
             f"   下单 {_t(o.created_at)} · 付款 {_t(o.paid_at)}",
             f"   开通 {_t(o.fulfilled_at)}",
             f"   平台单号 `{o.trade_no or '-'}`"]
    if o.goods_no:
        lines.append(f"   平台商品编号 `{o.goods_no}`")
    if getattr(o, "pay_channel", None):
        lines.append(f"   {_pay_type(o.pay_type)} {o.crypto_amount or '-'} → `{o.crypto_address or '-'}`")
        lines.append(f"   交易哈希 `{o.crypto_tx_hash or '-'}`")
    if o.notice_code:
        lines.append(f"   群提示码 {clean(o.notice_code, 60)}")
    if o.tg_username or o.tg_name:
        lines.append(f"   下单时 TG：{clean(o.tg_name, 24) or '-'}" +
                     (f" @{clean(o.tg_username, 32)}" if o.tg_username else ""))
    if o.refunded_at:
        lines.append(f"   ⚠️ 标记于 {_t(o.refunded_at)}（操作人 {o.operator_tg or '-'}）"
                     f"{'：' + clean(o.refund_note, 80) if o.refund_note else ''}")
    return "\n".join(lines)


def xs_block(r: XsRow) -> str:
    src = r.source
    src_text = f"{src.long}{'（推断）' if src.inferred else ''}" if src else "-"
    lines = [f"🧪 **{clean(_server_name(r.server_id), 20)}**（`{r.server_id}`）· {r.state}",
             f"· Emby 用户名 | `{r.name or ('未记录（旧数据，账号已删除）' if r.state == '已删除' else '-')}`",
             f"· 开号 | {_t(r.cr)}",
             f"· 到期 | {_t(r.ex)}",
             f"· 来源 | {src_text}",
             f"· 开过 | {r.open_count} 次" + (f"（首次 {_t(r.first_cr, '%m-%d %H:%M')}）"
                                              if r.open_count > 1 and r.first_cr else "")]
    if r.us:
        lines.append(f"· 待用资格 | {r.us} 天")
    return "\n".join(lines)


def detail_text(rec: UserRecord) -> str:
    p = rec.profile
    lines = [f"🗂 **用户档案** · `{rec.tg}`", "",
             f"· TG | {who(rec.tg, p)}",
             f"· TG ID | `{rec.tg}`"]
    if p is not None and p.updated_at:
        lines.append(f"· 资料更新于 | {_t(p.updated_at, '%m-%d %H:%M')}")
    if rec.main is not None and rec.main.embyid:
        lines.append(f"· 主服账号 | `{rec.main.name or '-'}` · 到期 {_t(rec.main.ex, '%Y-%m-%d')}")
    else:
        lines.append("· 主服账号 | 无")
    if rec.blacklist is not None:
        b = rec.blacklist
        lines.append(f"· 购买黑名单 | 🚫 {_t(b.created_at, '%m-%d %H:%M')}"
                     f"{'：' + clean(b.reason, 60) if b.reason else ''}")
    for r in rec.xs:
        lines += ["", xs_block(r)]
    if rec.orders:
        shown = rec.orders[:ORDER_LIMIT]
        lines += ["", f"💳 **订单**（{len(rec.orders)} 笔{'，显示最近 ' + str(ORDER_LIMIT) if len(rec.orders) > ORDER_LIMIT else ''}）"]
        lines += [order_block(o, i) for i, o in enumerate(shown, 1)]
    else:
        lines += ["", "💳 订单 | 无"]
    if rec.codes:
        lines += ["", f"🎫 **兑换的体验服码**（{len(rec.codes)}）"]
        lines += [f"· `{c.code}` · {_t(c.usedtime, '%m-%d %H:%M')}" for c in rec.codes[:5]]
    return "\n".join(lines)


def list_text(sid: str, rows: List[XsRow], profiles: dict, page: int, per: int) -> Tuple[str, List[XsRow], int]:
    pages = max(1, -(-len(rows) // per))
    page = min(max(page, 0), pages - 1)
    chunk = rows[page * per:(page + 1) * per]
    opened = sum(1 for r in rows if r.cr)
    lines = [f"🗂 **{clean(_server_name(sid), 20)} · 开号记录**（最近开号在前）",
             f"共 {len(rows)} 人 · 开过号 {opened} · 第 {page + 1}/{pages} 页", ""]
    if not chunk:
        lines.append("（暂无记录）")
    state_icon = {"正常": "🟢", "已封印": "🔒", "已删除": "⚫"}
    for i, r in enumerate(chunk, page * per + 1):
        icon = state_icon.get(r.state, "🎫")
        lines.append(f"{i}. {icon} {who(r.tg, profiles.get(r.tg))} · `{r.tg}`")
        shown = r.name or ('（名称未记录）' if r.state == '已删除' else '（待开号）')
        lines.append(f"    `{shown}` · 开 {_t(r.cr, '%m-%d %H:%M')} · 到 {_t(r.ex, '%m-%d %H:%M')}"
                     f" · {r.source.short if r.source else '-'}{'?' if r.source and r.source.inferred else ''}"
                     f" · {r.open_count}次")
    lines += ["", "图例：🟢正常 🔒封印 ⚫已删除/到期 🎫待开号 · 来源带 ? 为按老数据推断"]
    return "\n".join(lines), chunk, page


def search_text(res: SearchResult, profiles: dict) -> str:
    if res.window:
        start, end = res.window
        lines = [f"🕒 **{_t(res.at, '%Y-%m-%d %H:%M')} 前后 {res.minutes} 分钟**",
                 f"（{_t(start, '%m-%d %H:%M')} ~ {_t(end, '%m-%d %H:%M')}，北京时间）", ""]
        if not res.events:
            lines.append("这段时间没有下单 / 付款 / 开号 / 兑换记录。")
        for e in res.events[:40]:
            lines.append(f"`{_t(e.at, '%H:%M:%S')}` {who(e.tg, profiles.get(e.tg))} `{e.tg}`\n    {e.text}")
        return "\n".join(lines)
    lines = [f"🔍 **查找**：`{clean(res.query, 60)}`", ""]
    if not res.hits:
        lines.append("没找到。可以输入：TG ID、@用户名、Emby 用户名、订单号（或末几位）、平台单号、平台商品编号（DJ…）、"
                     "群提示里的码（如 XREG_zkS）、时间点（如 12-13 01:38）。")
    for tg, reasons in list(res.hits.items())[:20]:
        lines.append(f"· {who(tg, profiles.get(tg))} `{tg}`\n    {clean('；'.join(reasons), 120)}")
    return "\n".join(lines)


def blacklist_text(rows, total: int, page: int, pages: int, profiles: dict) -> str:
    lines = [f"🚫 **购买黑名单**（共 {total} 人 · 第 {page}/{pages} 页）",
             "名单里的人不能再买体验服商品（下单时拦截）。", ""]
    if not rows:
        lines.append("（空）")
    for b in rows:
        lines.append(f"· {who(b.tg, profiles.get(b.tg))} `{b.tg}` · {_t(b.created_at, '%m-%d %H:%M')}")
        extra = []
        if b.reason:
            extra.append(clean(b.reason, 60))
        if b.out_trade_no:
            extra.append(f"订单 `{b.out_trade_no}`")
        if b.operator_tg:
            extra.append(f"操作人 {b.operator_tg}")
        if extra:
            lines.append("    " + " · ".join(extra))
    return "\n".join(lines)
