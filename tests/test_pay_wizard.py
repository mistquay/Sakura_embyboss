"""
商品新建 / 编辑按钮向导：每一步、上一步 / 取消、体验服 0 / 1 / 多台、自定义输入校验、超时、连点、旧输入作废、编辑已有商品。
"""
from decimal import Decimal

import pytest

import bot
from bot.payments import product_wizard as wz
from bot.schemas.schemas import Xserver
from conftest import add_product
from test_pay_panels import ADMIN, OWNER, Reply, click, ui  # noqa: F401  复用面板分发与假 UI

from bot.modules.panel import pay_product_panel as ppp  # noqa: E402


@pytest.fixture
def wiz(ui, monkeypatch):
    """自定义输入：ui.replies 里放字符串（用户发的文字）或 False（超时）。"""
    async def fake_listen(call, timer):
        if not ui.replies:
            return False
        value = ui.replies.pop(0)
        if callable(value):
            value = value()
        return Reply(value) if isinstance(value, str) else value

    monkeypatch.setattr(ppp, "listen_text", fake_listen)
    wz._drafts.clear()
    yield ui
    wz._drafts.clear()


def servers(monkeypatch, *items):
    xs = [Xserver(id=sid, name=name, url="http://t:8096", api="K", enable=enable) for sid, name, enable in items]
    monkeypatch.setattr(bot, "config", type("C", (), {"xservers": xs})())
    return xs


def nonce(ui):
    return next(c for c in ui.callbacks() if c.startswith("payp:w:")).split(":")[2]


def w(ui, act):
    """点当前向导页上的某个按钮（按动作拼 callback_data）。"""
    return click(OWNER, f"payp:w:{nonce(ui)}:{act}")


def text(ui):
    return ui.last("edit")[1]


def has(ui, act):
    return any(c.endswith(f":{act}") and c.startswith("payp:w:") for c in ui.callbacks())


def to_confirm(ui, kind=0, days="30", price=0):
    click(OWNER, "payp:new")
    w(ui, f"k:{kind}")
    w(ui, f"d:{days}")
    w(ui, f"p:{price}")
    w(ui, "n:d")
    assert has(ui, "ok:1"), text(ui)


# ---------- 主服商品 ----------

def test_new_main_product_step_by_step(wiz, db):
    click(OWNER, "payp:new")
    assert "类型" in text(wiz) and all(has(wiz, f"k:{i}") for i in range(6))
    assert "还没有启用的体验服" in text(wiz)
    w(wiz, "k:0")  # 注册
    assert "时长" in text(wiz) and has(wiz, "d:p") and has(wiz, "d:30") and has(wiz, "i:d")
    w(wiz, "d:30")
    assert "价格" in text(wiz) and "已选：注册 · 30 天" in text(wiz) and has(wiz, "i:p")
    w(wiz, "p:0")  # 0.01 测试价
    assert "注册月卡" in text(wiz)
    w(wiz, "n:d")
    page = text(wiz)
    assert "请确认" in page and "注册月卡（默认名）" in page and "0.01 元" in page and "库存 | 不限" in page
    assert has(wiz, "ok:0") and has(wiz, "e:q") and not has(wiz, "e:s")
    stale = nonce(wiz)
    w(wiz, "ok:0")
    (p,) = db.pay.list_products()
    assert (p.name, p.kind, p.days, p.price, p.enabled, p.stock) == ("注册月卡", "register", 30, Decimal("0.01"), 0, None)
    assert "已保存（下架中）" in text(wiz)
    # 重复点「保存」：草稿已经提交，不会再建一个
    click(OWNER, f"payp:w:{stale}:ok:0")
    assert len(db.pay.list_products()) == 1 and "已经失效" in text(wiz)


def test_confirm_page_edit_items_then_create_enabled(wiz, db):
    to_confirm(wiz, kind=2, days="p", price=2)  # 通用 永久 10 元
    assert "永久卡（默认名）" in text(wiz)
    w(wiz, "e:q")
    assert "库存" in text(wiz)
    w(wiz, "q:2")  # 5
    assert has(wiz, "ok:1") and "库存 | 5" in text(wiz)
    w(wiz, "e:l")
    wiz.replies.append("2")
    w(wiz, "i:l")
    assert "每人限购 | 2" in text(wiz)
    w(wiz, "e:o")
    wiz.replies += ["abc", "-5"]
    w(wiz, "i:o")
    assert "排序 | -5" in text(wiz)
    w(wiz, "e:x")
    wiz.replies.append("仅限老用户")
    w(wiz, "i:x")
    w(wiz, "e:n")
    wiz.replies.append("超值永久卡")
    w(wiz, "i:n")
    w(wiz, "e:d")  # 改时长：自己起的名字不跟着变
    w(wiz, "d:365")
    assert "超值永久卡" in text(wiz) and "365 天" in text(wiz)
    w(wiz, "ok:1")
    (p,) = db.pay.list_products()
    assert (p.name, p.kind, p.days, p.price, p.stock, p.per_user_limit, p.sort, p.description, p.enabled) == \
        ("超值永久卡", "any", 365, Decimal("10.00"), 5, 2, -5, "仅限老用户", 1)
    assert "已创建并上架" in text(wiz)


def test_default_name_follows_kind_and_days(wiz, db):
    to_confirm(wiz, kind=1, days="90")
    assert "续期季卡（默认名）" in text(wiz)
    w(wiz, "e:d")
    w(wiz, "d:7")
    assert "续期周卡（默认名）" in text(wiz)
    assert wz.default_name("any", 30) == "月卡" and wz.default_name("register", 45) == "注册45天卡"


def test_back_and_cancel(wiz, db):
    click(OWNER, "payp:new")
    w(wiz, "k:0")
    w(wiz, "d:30")
    w(wiz, "b")  # 价格 → 时长
    assert "时长" in text(wiz) and "✅ 30 天" in str(wiz.last("edit")[2])
    w(wiz, "b")  # → 类型
    assert has(wiz, "k:0")
    first = nonce(wiz)
    w(wiz, "b")  # 第一步再上一步 → 商品列表，草稿作废
    assert "商品管理" in text(wiz) and "payp:new" in wiz.callbacks()
    click(OWNER, f"payp:w:{first}:k:1")
    assert "已经失效" in text(wiz)
    to_confirm(wiz)
    w(wiz, "b")  # 确认页 → 名称
    assert "名称" in text(wiz)
    w(wiz, "n:d")
    assert has(wiz, "ok:1")
    w(wiz, "c")
    assert "已取消" in text(wiz) and db.pay.list_products() == []


def test_back_from_confirm_edit_returns_to_confirm(wiz, db):
    to_confirm(wiz)
    w(wiz, "e:p")
    w(wiz, "b")
    assert has(wiz, "ok:1")
    w(wiz, "b")  # 确认页 → 名称（不是停在价格修改页）
    assert "名称" in text(wiz)


# ---------- 自定义输入 ----------

def test_custom_price_and_days_validation(wiz, db):
    click(OWNER, "payp:new")
    w(wiz, "k:2")
    wiz.replies += ["永久", "0", "abc", "45"]
    w(wiz, "i:d")
    edits = [e[1] for e in wiz.events if e[0] == "edit"]
    assert any("请用按钮选「永久」" in t for t in edits) and any("1~36500" in t for t in edits)
    assert "45 天" in text(wiz)
    wiz.replies += ["abc", "0", "1.234", "12.5"]
    w(wiz, "i:p")
    edits = [e[1] for e in wiz.events if e[0] == "edit"]
    assert any("价格格式不对" in t for t in edits) and any("必须大于 0" in t for t in edits)
    assert any("最多两位小数" in t for t in edits)
    assert "名称" in text(wiz)
    wiz.replies += ["x" * 65, "我的卡"]
    w(wiz, "i:n")
    assert any("最多 64 个字" in e[1] for e in wiz.events if e[0] == "edit")
    w(wiz, "ok:0")
    (p,) = db.pay.list_products()
    assert (p.name, p.days, p.price) == ("我的卡", 45, Decimal("12.50"))


def test_custom_input_cancel_and_timeout(wiz, db):
    click(OWNER, "payp:new")
    w(wiz, "k:0")
    wiz.replies.append("/cancel")
    w(wiz, "i:d")
    assert "请选择时长" in text(wiz) and has(wiz, "d:30")
    wiz.replies.append(False)  # 超时
    w(wiz, "i:d")
    assert "太久没收到输入" in text(wiz) and has(wiz, "d:30")
    w(wiz, "d:30")
    assert "价格" in text(wiz)


def test_stale_input_is_ignored(wiz, db):
    """等输入时点了别的按钮（这里直接模拟：草稿已不在等输入 / 开了新草稿），迟到的文字不能写进草稿。"""
    click(OWNER, "payp:new")
    w(wiz, "k:0")
    d = wz._drafts[OWNER]

    def user_clicked_back():
        d.awaiting = None
        return "99"

    wiz.replies.append(user_clicked_back)
    w(wiz, "i:d")
    assert "d" not in d.done and d.days is None

    def new_wizard_opened():
        wz.new_draft(OWNER)
        return "99"

    wiz.replies.append(new_wizard_opened)
    w(wiz, "i:d")
    assert d.days is None and wz._drafts[OWNER] is not d


def test_double_click_and_timeout(wiz, db, monkeypatch):
    click(OWNER, "payp:new")
    n = nonce(wiz)
    click(OWNER, f"payp:w:{n}:k:0")
    click(OWNER, f"payp:w:{n}:k:1")  # 连点旧页面的另一个类型
    assert "已经处理过了" in wiz.last("answer")[1] and wz._drafts[OWNER].kind == "register"
    wz._drafts[OWNER].touched -= wz.DRAFT_TTL + 1
    click(OWNER, f"payp:w:{n}:d:30")
    assert "已经失效" in text(wiz) and OWNER not in wz._drafts


def test_admin_cannot_use_wizard(wiz, db):
    click(OWNER, "payp:new")
    assert click(ADMIN, f"payp:w:{nonce(wiz)}:k:0") == "pay_owner_only"
    assert wz._drafts[OWNER].kind is None


# ---------- 体验服商品 ----------

def test_xs_kind_without_servers(wiz, db, monkeypatch):
    servers(monkeypatch, ("off", "停用服", False))
    click(OWNER, "payp:new")
    w(wiz, "k:3")
    assert "还没有启用的体验服" in wiz.last("answer")[1]
    assert has(wiz, "k:0") and wz._drafts[OWNER].kind is None


def test_xs_single_server_auto_selected(wiz, db, monkeypatch):
    from bot.sql_helper import sql_xserver
    servers(monkeypatch, ("a", "体验服A", True), ("off", "停用服", False))
    sql_xserver.xquota_ensure("a", 5, 5)
    click(OWNER, "payp:new")
    w(wiz, "k:5")  # 体验服通用
    page = text(wiz)
    assert "已自动选中「体验服A」" in page and "时长" in page and not has(wiz, "d:p")
    w(wiz, "b")  # 上一步回到类型，不会又被自动跳回时长
    assert has(wiz, "k:5")
    w(wiz, "k:3")  # 体验服注册
    w(wiz, "d:30")
    w(wiz, "p:1")
    assert "体验服A 开号 30 天" in text(wiz)
    w(wiz, "n:d")
    assert "体验服 | 体验服A" in text(wiz) and has(wiz, "e:s")
    w(wiz, "ok:1")
    (p,) = db.pay.list_products()
    assert (p.kind, p.server_id, p.name, p.enabled) == ("xs_register", "a", "体验服A 开号 30 天", 1)
    assert "到期自动删除" in p.description


def test_xs_multiple_servers_listed_by_name(wiz, db, monkeypatch):
    servers(monkeypatch, ("a", "体验服", True), ("b", "体验服", True), ("c", "香港体验服", True))
    click(OWNER, "payp:new")
    w(wiz, "k:4")  # 体验服续期
    labels = [b.text for row in wiz.last("edit")[2].inline_keyboard for b in row]
    assert "🧪 体验服（a）" in labels and "🧪 体验服（b）" in labels and "🧪 香港体验服" in labels
    w(wiz, "s:2")
    w(wiz, "d:30")
    w(wiz, "p:1")
    w(wiz, "n:d")
    assert "香港体验服 续期 30 天" in text(wiz)
    w(wiz, "e:s")
    w(wiz, "s:1")
    assert has(wiz, "ok:1") and "体验服（b）" in text(wiz)
    w(wiz, "ok:0")
    (p,) = db.pay.list_products()
    assert (p.server_id, p.name) == ("b", "体验服 续期 30 天")


def test_kind_change_on_confirm_asks_missing_items(wiz, db, monkeypatch):
    servers(monkeypatch, ("a", "A服", True), ("b", "B服", True))
    to_confirm(wiz, kind=2, days="p")  # 通用 永久
    w(wiz, "e:k")
    w(wiz, "k:5")  # 改成体验服通用：要补选体验服，永久也不行了
    assert "请选择这个商品卖的是哪台体验服" in text(wiz)
    w(wiz, "s:0")
    assert "时长" in text(wiz) and not has(wiz, "d:p")
    w(wiz, "d:30")
    assert has(wiz, "ok:1") and "A服 30 天（默认名）" in text(wiz)
    w(wiz, "e:k")
    w(wiz, "k:0")  # 改回主服类型：体验服清掉
    assert has(wiz, "ok:1") and not has(wiz, "e:s")
    w(wiz, "ok:0")
    (p,) = db.pay.list_products()
    assert (p.kind, p.server_id, p.days) == ("register", None, 30)


def test_server_disabled_before_create(wiz, db, monkeypatch):
    xs = servers(monkeypatch, ("a", "A服", True))
    click(OWNER, "payp:new")
    w(wiz, "k:5")
    w(wiz, "d:30")
    w(wiz, "p:1")
    w(wiz, "n:d")
    xs[0].enable = False
    w(wiz, "ok:1")
    assert "不存在或未启用" in text(wiz) and db.pay.list_products() == [] and has(wiz, "ok:1")


# ---------- 编辑已有商品 ----------

def test_edit_existing_product_with_buttons(wiz, db, monkeypatch):
    servers(monkeypatch, ("a", "A服", True))
    p = add_product(name="月卡", kind="any", days=30, price="10.00")
    click(OWNER, f"payp:e:{p.id}:price")
    assert "修改商品" in text(wiz) and "✅ 10 元" in str(wiz.last("edit")[2])
    w(wiz, "p:3")  # 20 元，选完直接保存
    assert db.pay.get_product(p.id).price == Decimal("20.00") and "已保存" in text(wiz)
    assert f"payp:e:{p.id}:xsid" not in wiz.callbacks()  # 主服商品没有「✏️ 体验服」
    click(OWNER, f"payp:e:{p.id}:kind")
    w(wiz, "k:5")  # 改成体验服通用：唯一体验服自动选中，一次保存
    q = db.pay.get_product(p.id)
    assert (q.kind, q.server_id, q.name) == ("xs_any", "a", "月卡")
    assert f"payp:e:{p.id}:xsid" in wiz.callbacks() and "A服" in text(wiz)
    click(OWNER, f"payp:e:{p.id}:kind")
    w(wiz, "k:0")
    q = db.pay.get_product(p.id)
    assert (q.kind, q.server_id) == ("register", None)
    click(OWNER, f"payp:e:{p.id}:days")
    w(wiz, "c")
    assert "已取消修改" in text(wiz) and db.pay.get_product(p.id).days == 30
    click(OWNER, f"payp:e:{p.id}:name")
    w(wiz, "n:d")
    assert db.pay.get_product(p.id).name == "注册月卡"
    click(OWNER, f"payp:e:{p.id}:stock")
    wiz.replies += ["-1", "8"]
    w(wiz, "i:q")
    assert db.pay.get_product(p.id).stock == 8
    click(OWNER, f"payp:e:{p.id}:sort")
    w(wiz, "b")  # 编辑第一步上一步 → 回商品详情
    assert f"payp:e:{p.id}:name" in wiz.callbacks()


def test_edit_main_to_xs_with_permanent_asks_days(wiz, db, monkeypatch):
    servers(monkeypatch, ("a", "A服", True), ("b", "B服", True))
    p = add_product(name="永久卡", kind="any", days=None, price="99.00")
    click(OWNER, f"payp:e:{p.id}:kind")
    w(wiz, "k:3")
    w(wiz, "s:1")
    assert "时长" in text(wiz) and db.pay.get_product(p.id).kind == "any"  # 还没保存
    w(wiz, "b")
    assert "哪台体验服" in text(wiz)
    w(wiz, "s:1")
    w(wiz, "d:90")
    q = db.pay.get_product(p.id)
    assert (q.kind, q.server_id, q.days) == ("xs_register", "b", 90)
    click(OWNER, f"payp:e:{p.id}:xsid")
    w(wiz, "s:0")
    assert db.pay.get_product(p.id).server_id == "a"


def test_edit_xsid_on_main_product_refused(wiz, db):
    p = add_product(name="月卡")
    click(OWNER, f"payp:e:{p.id}:xsid")
    assert "主服商品不用选体验服" in wiz.last("answer")[1] and OWNER not in wz._drafts


def test_text_form_still_available(wiz, db):
    click(OWNER, "payp:list")
    assert "payp:txt" in wiz.callbacks() and "payp:new" in wiz.callbacks()


def test_edit_product_on_disabled_server(wiz, db, monkeypatch):
    """绑定的体验服停用后：照样能改价 / 改类型，不会被悄悄换到别的体验服。"""
    from bot.sql_helper import sql_pay
    xs = servers(monkeypatch, ("old", "旧服", True), ("new", "新服", True))
    p = sql_pay.create_product("旧服月卡", "xs_register", 30, Decimal("3"), enabled=True, server_id="old")
    xs[0].enable = False
    click(OWNER, f"payp:e:{p.id}:price")
    w(wiz, "p:2")
    assert "已保存" in text(wiz) and db.pay.get_product(p.id).price == Decimal("10.00")
    click(OWNER, f"payp:e:{p.id}:kind")
    w(wiz, "k:5")
    q = db.pay.get_product(p.id)
    assert (q.kind, q.server_id) == ("xs_any", "old")
    click(OWNER, f"payp:e:{p.id}:xsid")  # 主动换服：只能选启用的
    w(wiz, "s:0")
    assert db.pay.get_product(p.id).server_id == "new"


def test_edit_main_to_xs_adds_default_description_and_notice(wiz, db, monkeypatch):
    servers(monkeypatch, ("a", "A服", True))
    p = add_product(name="月卡", kind="any", days=30)
    click(OWNER, f"payp:e:{p.id}:kind")
    w(wiz, "k:3")
    q = db.pay.get_product(p.id)
    assert (q.kind, q.server_id) == ("xs_register", "a") and "到期自动删除" in q.description
    assert "已自动选中「A服」" in text(wiz)
