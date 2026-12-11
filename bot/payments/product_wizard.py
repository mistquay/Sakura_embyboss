"""
商品新建 / 编辑向导：草稿、步骤流转、默认值（纯逻辑，便于测试；界面在 pay_product_panel）。

新建主流程：类型 → 体验服（仅体验服类型；只有一台时自动选中）→ 时长（白名单类型跳过）→ 价格 → 名称 → 确认页。
库存、每人限购、排序、说明有默认值，只在确认页按「✏️」修改。确认页可「创建并上架」或「保存为下架」。
编辑已有商品：从商品详情点某一项进入同样的按钮页，选完直接保存；改类型时如需补选体验服 / 时长会接着问。

步骤代号（也用在 callback_data 里）：
k 类型  s 体验服  d 时长  p 价格  n 名称  q 库存  l 每人限购  o 排序  x 说明  f 确认页
"""
import secrets
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, List, Optional

from bot.sql_helper import sql_pay
from bot.sql_helper.sql_pay import (KIND_ANY, KIND_REGISTER, KIND_RENEW, KIND_WHITELIST, KIND_XS_ANY,
                                    KIND_XS_REGISTER, KIND_XS_RENEW, NAME_MAX_LEN, XS_KINDS)

DRAFT_TTL = 30 * 60  # 草稿 30 分钟不操作作废
INPUT_TIMEOUT = 180  # 自定义输入等待秒数

# 按钮用序号（payp:w:<nonce>:k:<序号>），新类型只往后加；显示顺序见 KIND_ROWS
KIND_ORDER = (KIND_REGISTER, KIND_RENEW, KIND_ANY, KIND_XS_REGISTER, KIND_XS_RENEW, KIND_XS_ANY, KIND_WHITELIST)
KIND_ROWS = ((KIND_REGISTER, KIND_RENEW), (KIND_ANY, KIND_WHITELIST), (KIND_XS_REGISTER, KIND_XS_RENEW, KIND_XS_ANY))
KIND_HINTS = {
    KIND_REGISTER: "没号的人买，付款后开号",
    KIND_RENEW: "有号的人买，付款后加时长",
    KIND_ANY: "没号开号、有号续期",
    KIND_XS_REGISTER: "买体验服开号资格",
    KIND_XS_RENEW: "给体验号加时长",
    KIND_XS_ANY: "没体验号发资格、有体验号续期",
    KIND_WHITELIST: "永久白名单：有号直接升白名单，没号开号后即白名单（不用选时长）",
}
DAYS_OPTIONS = (7, 30, 90, 180, 365)
PRICE_OPTIONS = ("0.01", "5", "10", "20", "30", "50", "100")
STOCK_OPTIONS = (None, 1, 5, 10, 50, 100)
LIMIT_OPTIONS = (None, 1, 2, 3, 5)
SORT_OPTIONS = (0, 10, 20, 50, 100)
CARD_NAMES = {7: "周卡", 30: "月卡", 90: "季卡", 180: "半年卡", 365: "年卡", None: "永久卡"}

MAIN_STEPS = ("k", "s", "d", "p", "n")
EXTRA_STEPS = ("q", "l", "o", "x")
STEP_NAMES = {"k": "类型", "s": "体验服", "d": "时长", "p": "价格", "n": "名称", "q": "库存", "l": "每人限购",
              "o": "排序", "x": "说明", "f": "确认"}
FIELD_OF_STEP = {"k": "kind", "s": "server_id", "d": "days", "p": "price", "n": "name", "q": "stock",
                 "l": "per_user_limit", "o": "sort", "x": "description"}
# 商品详情页「✏️」按钮的字段代号 → 步骤
EDIT_CODE_TO_STEP = {"name": "n", "kind": "k", "days": "d", "price": "p", "stock": "q", "limit": "l",
                     "sort": "o", "desc": "x", "xsid": "s"}
INPUT_STEPS = ("d", "p", "n", "q", "l", "o", "x")  # 可以「自定义」输入的步骤
INPUT_HINTS = {
    "d": "天数（1~36500 的整数）",
    "p": "价格（元，大于 0，最多两位小数，如 9.9）",
    "n": f"商品名称（最多 {NAME_MAX_LEN} 个字）",
    "q": "库存（0 以上的整数；发「-」表示不限）",
    "l": "每人限购次数（1 以上的整数；发「-」表示不限）",
    "o": "排序数字（越小越靠前，可以是负数）",
    "x": "商品说明（发「-」表示不写）",
}


@dataclass
class Draft:
    uid: int
    mode: str  # "new" 新建 / "edit" 编辑已有商品
    product_id: Optional[int] = None
    kind: Optional[str] = None
    server_id: Optional[str] = None
    days: Optional[int] = None
    price: Optional[Decimal] = None
    name: Optional[str] = None  # 自己输入的名称；None 表示用默认名（随类型 / 时长变化）
    stock: Optional[int] = None
    per_user_limit: Optional[int] = None
    sort: int = 0
    description: Optional[str] = None
    done: set = field(default_factory=set)  # 已经填好的步骤
    stack: List[str] = field(default_factory=list)  # 走过的步骤，栈顶是当前页
    nonce: str = field(default_factory=lambda: secrets.token_hex(3))
    touched: float = field(default_factory=time.monotonic)
    awaiting: Optional[str] = None  # 正在等自定义输入的步骤
    await_seq: int = 0
    choices: List[str] = field(default_factory=list)  # 体验服页按钮序号 → 体验服 id
    notice: str = ""  # 下一次渲染时显示一次的提示
    origin: Dict = field(default_factory=dict)  # 编辑模式：商品原值

    @property
    def is_xs(self) -> bool:
        return self.kind in XS_KINDS

    @property
    def is_whitelist(self) -> bool:
        return self.kind == KIND_WHITELIST

    @property
    def step(self) -> Optional[str]:
        return self.stack[-1] if self.stack else None


# ---------- 草稿存取（每个 owner 同时只有一份草稿） ----------

_drafts: Dict[int, Draft] = {}


def _purge(now: float) -> None:
    for uid in [u for u, d in _drafts.items() if now - d.touched > DRAFT_TTL]:
        _drafts.pop(uid, None)


def new_draft(uid: int) -> Draft:
    d = Draft(uid=uid, mode="new", done=set(EXTRA_STEPS))
    _drafts[uid] = d
    return d


def edit_draft(uid: int, product) -> Draft:
    values = {f: getattr(product, f) for f in FIELD_OF_STEP.values()}
    values["sort"] = int(values["sort"] or 0)
    d = Draft(uid=uid, mode="edit", product_id=product.id, done=set(MAIN_STEPS + EXTRA_STEPS),
              origin=dict(values), **values)
    _drafts[uid] = d
    return d


def get_draft(uid: int, nonce: str, now: Optional[float] = None) -> Optional[Draft]:
    """按按钮里的 nonce 取草稿；过期、被新草稿替换或已提交都返回 None。取到即刷新超时。"""
    now = time.monotonic() if now is None else now
    _purge(now)
    d = _drafts.get(uid)
    if d is None or d.nonce != nonce:
        return None
    d.touched = now
    return d


def current(uid: int) -> Optional[Draft]:
    return _drafts.get(uid)


def is_current(d: Draft) -> bool:
    return _drafts.get(d.uid) is d


def take_draft(d: Draft) -> bool:
    """提交前先把草稿拿走（同步完成，连点第二次就拿不到了）。"""
    if _drafts.get(d.uid) is not d:
        return False
    del _drafts[d.uid]
    return True


def restore_draft(d: Draft) -> None:
    """提交失败放回草稿（期间没有开新草稿时）。"""
    _drafts.setdefault(d.uid, d)


def drop_draft(d: Draft) -> None:
    if _drafts.get(d.uid) is d:
        del _drafts[d.uid]


# ---------- 体验服 ----------

def configured_xservers() -> list:
    import bot
    return list(getattr(getattr(bot, "config", None), "xservers", None) or [])


def enabled_xservers() -> list:
    return [xc for xc in configured_xservers() if xc.enable]


def server_label(server_id: Optional[str], servers: Optional[list] = None) -> str:
    """体验服显示名；重名时带上编号。找不到配置时显示编号。"""
    if not server_id:
        return "—"
    servers = configured_xservers() if servers is None else servers
    xc = next((x for x in servers if x.id == server_id), None)
    if xc is None:
        return f"{server_id}（未配置）"
    if sum(1 for x in servers if x.name == xc.name) > 1:
        return f"{xc.name}（{xc.id}）"
    return xc.name


def _server_name(server_id: Optional[str]) -> str:
    xc = next((x for x in configured_xservers() if x.id == server_id), None)
    return xc.name if xc is not None else (server_id or "体验服")


# ---------- 名称 ----------

def default_name(kind: Optional[str], days: Optional[int], server_id: Optional[str] = None) -> str:
    """按类型和时长生成默认名：月卡 / 注册月卡 / 续期季卡 / 体验服A 30 天 / 体验服A 开号 30 天。"""
    if kind == KIND_WHITELIST:
        return "白名单"
    if kind in XS_KINDS:
        sname = _server_name(server_id)
        middle = {KIND_XS_REGISTER: " 开号", KIND_XS_RENEW: " 续期"}.get(kind, "")
        name = f"{sname}{middle} {days} 天" if days is not None else f"{sname}{middle}"
    else:
        card = CARD_NAMES.get(days) or f"{days}天卡"
        name = {KIND_REGISTER: "注册", KIND_RENEW: "续期"}.get(kind, "") + card
    return name[:NAME_MAX_LEN]


def display_name(d: Draft) -> str:
    return d.name or default_name(d.kind, d.days, d.server_id)


# ---------- 步骤流转 ----------

def _needed(d: Draft, step: str) -> bool:
    if step == "s":
        return d.is_xs
    if step == "d":
        return not d.is_whitelist  # 白名单商品没有时长
    return True


def pending_step(d: Draft) -> str:
    for step in MAIN_STEPS:
        if _needed(d, step) and step not in d.done:
            return step
    return "f"


def goto(d: Draft, step: str) -> None:
    """进入某一步：回到确认页时丢掉确认页之后的修改路径，其余入栈。"""
    if step == "f" and "f" in d.stack:
        del d.stack[len(d.stack) - 1 - d.stack[::-1].index("f") + 1:]
        return
    d.stack.append(step)


def back(d: Draft) -> Optional[str]:
    """上一步；已经是第一步时返回 None（新建回商品列表，编辑回商品详情）。"""
    if d.stack:
        d.stack.pop()
    d.awaiting = None
    return d.step


def advance(d: Draft, servers: list) -> str:
    """填完一步后去下一个没填的步骤；体验服只有一台时自动选中。编辑模式都填好了返回 "save"。"""
    while True:
        step = pending_step(d)
        if step == "s" and len(servers) == 1:
            d.server_id = servers[0].id
            d.done.add("s")
            d.notice = f"ℹ️ 只有一台体验服，已自动选中「{servers[0].name}」。"
            continue
        break
    if step == "f" and d.mode == "edit":
        return "save"
    goto(d, step)
    return step


# ---------- 设置各项（不合法抛 ValueError） ----------

def set_kind(d: Draft, kind: str, servers: list) -> None:
    if kind not in KIND_ORDER:
        raise ValueError("未知类型")
    # 编辑已有体验服商品时保留原来绑定的体验服（即使已停用），除非 owner 另选
    keep = d.mode == "edit" and d.server_id is not None and d.server_id == d.origin.get("server_id")
    if kind in XS_KINDS and not servers and not keep:
        raise ValueError("还没有启用的体验服，不能建体验服商品")
    was_whitelist = d.kind == KIND_WHITELIST
    d.kind = kind
    d.done.add("k")
    if kind == KIND_WHITELIST:
        d.days = None  # 白名单没有时长
        d.done.add("d")
    elif was_whitelist:
        d.days = None
        d.done.discard("d")  # 从白名单改成别的类型：要重新选时长，不能悄悄变成永久
    if kind in XS_KINDS:
        if not keep and d.server_id not in [xc.id for xc in servers]:
            d.server_id = None
            d.done.discard("s")
        if d.days is None:
            d.done.discard("d")  # 体验服商品不能永久，要重选时长
    else:
        d.server_id = None


def set_server(d: Draft, server_id: str) -> None:
    from bot.payments.xserver_goods import xs_config
    if xs_config(server_id) is None:
        raise ValueError("这台体验服不存在或已停用")
    d.server_id = server_id
    d.done.add("s")


def set_value(d: Draft, step: str, value) -> None:
    """设置 时长 / 价格 / 名称 / 库存 / 限购 / 排序 / 说明（value 已解析）。"""
    if step == "d":
        if d.is_whitelist:
            raise ValueError("白名单商品没有时长")
        if value is None and d.is_xs:
            raise ValueError("体验服商品不能设为永久")
        d.days = value
    elif step == "p":
        d.price = sql_pay.parse_price(value)
    elif step == "n":
        d.name = sql_pay.clean_name(value) if value is not None else None
        if d.name is None:
            sql_pay.clean_name(display_name(d))
    elif step == "q":
        d.stock = value
    elif step == "l":
        d.per_user_limit = value
    elif step == "o":
        d.sort = int(value or 0)
    elif step == "x":
        d.description = value
    else:
        raise ValueError(f"未知步骤 {step}")
    d.done.add(step)


def parse_input(step: str, text: str):
    """自定义输入的文字 → 值。"""
    from bot.payments.product_form import parse_field
    text = (text or "").strip()
    if step == "d" and text in ("永久", "permanent", "forever"):
        raise ValueError("请用按钮选「永久」，这里只填天数")
    return parse_field(FIELD_OF_STEP[step], text)


# ---------- 提交 ----------

def values(d: Draft) -> Dict:
    return {"name": display_name(d), "kind": d.kind, "days": None if d.is_whitelist else d.days,
            "price": d.price, "stock": d.stock,
            "per_user_limit": d.per_user_limit, "sort": d.sort, "description": d.description,
            "server_id": d.server_id if d.is_xs else None}


def final_check(d: Draft) -> Dict:
    """提交前整体校验，返回字段值。编辑时体验服没换就不要求它仍在启用（停用服上的商品照样能改价、改名）。"""
    v = values(d)
    if v["kind"] is None or v["price"] is None:
        raise ValueError("还有没填的项目")
    v["name"] = sql_pay.clean_name(v["name"])
    sql_pay.validate_product(v["kind"], v["days"], v["server_id"])
    unchanged = d.mode == "edit" and v["server_id"] == d.origin.get("server_id")
    if v["server_id"] and not unchanged:
        from bot.payments.xserver_goods import xs_config
        if xs_config(v["server_id"]) is None:
            raise ValueError(f"体验服「{server_label(v['server_id'])}」不存在或未启用")
    return v


def changes(d: Draft) -> Dict:
    """编辑模式：和商品原值相比改了哪些字段。"""
    v = final_check(d)
    if v["kind"] in XS_KINDS and d.origin.get("kind") not in XS_KINDS and v["description"] is None:
        v["description"] = sql_pay.XS_DEFAULT_DESCRIPTION  # 主服商品改成体验服商品：补上默认说明
    return {k: val for k, val in v.items() if d.origin.get(k) != val}
