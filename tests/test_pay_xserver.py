"""
体验服商品：商品校验（必须绑定体验服、不能永久、默认说明）、下单前检查（主服没号也能买、主服禁用不能买、
名额池满、体验服停用、封印号不卖续期）、付款后等于兑换资格码 / 续期码、每人一次只提示不拦、每人限购、面板入口。
"""
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

import bot
from bot.payments import service, xserver_goods
from bot.schemas.schemas import Xserver
from conftest import add_user, run
from test_pay_panels import OWNER, USER, click, ui  # noqa: F401  复用面板分发与假 UI

SID = "test"
SID_HEX = SID.encode().hex()


@pytest.fixture
def xs(monkeypatch, db, pay):
    from bot.sql_helper import sql_xserver
    xc = Xserver(id=SID, name="体验服", url="http://t:8096", api="K", line="http://t.line",
                 all_user=5, all_user_open=5, allow_reopen=False)
    monkeypatch.setattr(bot, "config", type("C", (), {"xservers": [xc]})())
    sql_xserver.xquota_ensure(SID, 5, 5)
    return xc


def xs_product(kind="xs_register", days=30, price="3.00", **kw):
    from bot.sql_helper import sql_pay
    return sql_pay.create_product(kw.pop("name", "体验月卡"), kind, days, Decimal(price), enabled=True,
                                  server_id=kw.pop("server_id", SID), **kw)


def buy_and_pay(tg, product, gateway):
    o = run(service.start_order(tg, product.id, "alipay", gateway=gateway)).order
    assert run(service.handle_paid(o.out_trade_no, "T", str(o.amount), "alipay", {}, service.SOURCE_NOTIFY)) \
        == service.RESULT_PAID
    return o


def xacc(tg):
    from bot.sql_helper import sql_xserver
    return sql_xserver.xacc_get(SID, tg)


# ---------- 商品校验 ----------

def test_xs_product_validation_and_default_description(db, xs):
    from bot.sql_helper import sql_pay
    p = xs_product()
    assert p.server_id == SID and p.description == sql_pay.XS_DEFAULT_DESCRIPTION
    with pytest.raises(ValueError):
        xs_product(days=None)  # 体验服商品不能永久
    with pytest.raises(ValueError):
        xs_product(server_id=None)
    with pytest.raises(ValueError):
        sql_pay.create_product("主服卡", "any", 30, Decimal("1"), server_id=SID)
    with pytest.raises(ValueError):
        sql_pay.validate_product_change(p, days=None)
    from bot.payments.product_form import parse_product_form
    values = parse_product_form("名称：体验卡\n类型：体验服注册\n时长：15\n价格：1\n体验服：test")
    assert values["server_id"] == SID and values["kind"] == "xs_register"
    with pytest.raises(ValueError):
        parse_product_form("名称：体验卡\n类型：体验服注册\n时长：15\n价格：1\n体验服：nope")


# ---------- 下单前检查 ----------

def test_open_pool_user_buys_and_gets_grant(db, xs, gateway, fulfiller, messages):
    add_user(USER)  # 主服没有账号
    p = xs_product(days=30)
    o = buy_and_pay(USER, p, gateway)
    got = db.order.get_order(o.out_trade_no)
    assert (got.status, got.action, got.server_id) == ("fulfilled", "xs_register", SID)
    a = xacc(USER)
    assert (a.us, a.embyid, a.lv) == (30, None, "d")
    text, buttons = [(t, b) for tg, t, b in messages if tg == USER and "开号资格" in t][0]
    assert buttons.inline_keyboard[0][0].callback_data == f"xs:h:{SID_HEX}"
    assert "到期自动删除" in text and "限开一次" not in text
    # 重复回调不会再加天数
    assert run(service.handle_paid(o.out_trade_no, "T", "3.00", "alipay", {}, service.SOURCE_NOTIFY)) \
        == service.RESULT_DUPLICATE
    assert xacc(USER).us == 30


def test_grant_accumulates_without_one_code_limit(db, xs, gateway, fulfiller):
    """不套用「每张资格码每人限一张」：没有限购时可以多次购买，资格累加。"""
    add_user(USER)
    p = xs_product(days=10)
    buy_and_pay(USER, p, gateway)
    from test_pay_orders import age_orders
    age_orders(db, USER, 2)
    buy_and_pay(USER, p, gateway)
    assert xacc(USER).us == 20


def test_per_user_limit_applies(db, xs, gateway, fulfiller):
    add_user(USER)
    p = xs_product(per_user_limit=1)
    buy_and_pay(USER, p, gateway)
    from test_pay_orders import age_orders
    age_orders(db, USER, 2)
    with pytest.raises(service.OrderRefused) as exc:
        run(service.start_order(USER, p.id, "alipay", gateway=gateway))
    assert "限购" in str(exc.value)


def test_main_disabled_cannot_buy(db, xs, gateway):
    add_user(USER, embyid="e500", lv="c", ex=datetime.now() - timedelta(days=1))
    p = xs_product()
    with pytest.raises(service.OrderRefused) as exc:
        run(service.start_order(USER, p.id, "alipay", gateway=gateway))
    assert "禁用" in str(exc.value)


def test_quota_checked_before_payment_per_pool(db, xs, gateway):
    from bot.sql_helper import sql_xserver
    sql_xserver.xquota_set_total(SID, 0, sql_xserver.POOL_OPEN)  # 开放池满
    p = xs_product()
    add_user(USER)  # 没主服号 → 开放池
    with pytest.raises(service.OrderRefused) as exc:
        run(service.start_order(USER, p.id, "alipay", gateway=gateway))
    assert "名额池已满" in str(exc.value)
    add_user(501, embyid="e501", lv="b", ex=datetime.now() + timedelta(days=9))  # 主服用户 → 主服池，有空位
    assert run(service.start_order(501, p.id, "alipay", gateway=gateway)).order.action == "xs_register"


def test_disabled_server_refused(db, xs, gateway):
    p = xs_product()
    xs.enable = False
    add_user(USER)
    with pytest.raises(service.OrderRefused) as exc:
        run(service.start_order(USER, p.id, "alipay", gateway=gateway))
    assert "暂未开放" in str(exc.value)


def test_kind_matches_xs_account(db, xs, gateway):
    from bot.sql_helper import sql_xserver
    add_user(USER)
    sql_xserver.xacc_add(SID, USER, "XE", "t_u", "p", "1", datetime.now() + timedelta(days=3), pool="open")
    reg = xs_product(kind="xs_register")
    with pytest.raises(service.OrderRefused):
        run(service.start_order(USER, reg.id, "alipay", gateway=gateway))
    anyp = xs_product(kind="xs_any", name="通用")
    assert run(service.start_order(USER, anyp.id, "alipay", gateway=gateway)).order.action == "xs_renew"


# ---------- 续期 ----------

def test_xs_renew_follows_renew_code_rule(db, xs, gateway, fulfiller):
    from bot.sql_helper import sql_xserver
    add_user(USER)
    ex0 = datetime.now() + timedelta(days=3)
    sql_xserver.xacc_add(SID, USER, "XE", "t_u", "p", "1", ex0, pool="open")
    p = xs_product(kind="xs_renew", days=10)
    o = buy_and_pay(USER, p, gateway)
    assert db.order.get_order(o.out_trade_no).status == "fulfilled"
    assert abs((xacc(USER).ex - (ex0 + timedelta(days=10))).total_seconds()) < 2


def test_sealed_xs_account_not_sold_renew(db, xs, gateway):
    from bot.sql_helper import sql_xserver
    add_user(USER)
    sql_xserver.xacc_add(SID, USER, "XE", "t_u", "p", "1", datetime.now() + timedelta(days=3), lv="c",
                         pool="open")
    p = xs_product(kind="xs_renew")
    with pytest.raises(service.OrderRefused) as exc:
        run(service.start_order(USER, p.id, "alipay", gateway=gateway))
    assert "封印" in str(exc.value)


def test_renew_after_account_gone_becomes_grant(db, xs, gateway, fulfiller):
    from bot.sql_helper import sql_xserver
    add_user(USER)
    sql_xserver.xacc_add(SID, USER, "XE", "t_u", "p", "1", datetime.now() + timedelta(days=3), pool="open")
    p = xs_product(kind="xs_renew", days=10)
    o = run(service.start_order(USER, p.id, "alipay", gateway=gateway)).order
    sql_xserver.xacc_delete(SID, USER)  # 付款前体验号到期被删
    run(service.handle_paid(o.out_trade_no, "T", "3.00", "alipay", {}, service.SOURCE_NOTIFY))
    a = xacc(USER)
    assert (a.embyid, a.us) == (None, 10)
    assert db.order.get_order(o.out_trade_no).status == "fulfilled"


# ---------- 每人一次：只提示，不拦 ----------

def test_reopen_limited_server_warns_but_allows_purchase(ui, db, xs, gateway, fulfiller, messages):
    from bot.sql_helper import sql_xserver
    add_user(USER)
    sql_xserver.xhist_mark(SID, USER)  # 在这台服开过号（已到期删除）
    p = xs_product()
    assert xserver_goods.reopen_blocked(SID, USER)
    click(USER, f"pay:p:{p.id}")
    assert xserver_goods.REOPEN_WARNING in ui.last("edit")[1]
    assert f"pay:t:{p.id}:alipay" in ui.callbacks()  # 不拦下单
    click(USER, f"pay:xs:{SID_HEX}")
    assert xserver_goods.REOPEN_WARNING in ui.last("edit")[1]
    buy_and_pay(USER, p, gateway)
    assert xacc(USER).us == 30
    assert any(xserver_goods.REOPEN_WARNING in t for tg, t, _ in messages if tg == USER)
    # 没设每人一次的服不提示
    xs.allow_reopen = True
    assert not xserver_goods.reopen_blocked(SID, USER)


# ---------- 面板入口 ----------

def test_main_buy_menu_lists_xs_section(ui, db, xs):
    add_user(USER)
    xs_product(name="体验月卡")
    xs_product(kind="xs_renew", name="体验续期")  # 没体验号看不到续期
    assert click(USER, "pay:buy") == "pay_menu"
    text = ui.last("edit")[1]
    assert "🧪 **体验服**" in text and "体验月卡" in text and "体验续期" not in text
    assert click(USER, f"pay:xs:{SID_HEX}") == "pay_xs_menu"
    assert ui.callbacks()[-1] == f"xs:h:{SID_HEX}"


def test_owner_creates_xs_product_in_panel(ui, db, xs):
    ui.replies.append("名称：体验季卡\n类型：体验服通用\n时长：90\n价格：5\n体验服：test")
    click(OWNER, "payp:txt")
    p = db.pay.list_products()[0]
    assert (p.kind, p.server_id, p.days) == ("xs_any", SID, 90)
    assert "到期自动删除" in p.description
    click(OWNER, f"payp:e:{p.id}:days")
    cbs = ui.callbacks()
    assert not any(c.endswith(":d:p") for c in cbs)  # 体验服商品没有「永久」按钮
    click(OWNER, cbs[0].rsplit(":", 2)[0] + ":d:p")  # 伪造也拦得住
    assert "不能设为永久" in ui.last("edit")[1] and db.pay.get_product(p.id).days == 90
