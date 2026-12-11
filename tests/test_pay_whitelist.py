"""
白名单商品与付费开通后的群提示。

白名单：等同管理员给白名单（只改 lv='a'，不动到期时间）；有号直接升、没号走付费开号后即白名单（到期写 2099）；
已是白名单下单前拦住；付款后账号变化转人工；向导里按钮选类型、不用选时长。
群提示：注册 / 续期 / 白名单 / 体验服各发一条；注册 / 续期 / 体验服与原来兑换码时逐字一致（码按原格式现拼后打码，不入库），
白名单单独设计（分隔线 + 斜体语录 + 晋升白名单，不带 logo）；
不带"购买"、金额、订单号、支付方式；只在订单完成那一次发；发送失败不影响开通。
"""
import re
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from bot.func_helper.renew_rule import PERMANENT_EX
from bot.payments import fulfill, group_notice, reconcile, service
from bot.sql_helper import sql_pay
from conftest import ROOT, add_product, add_user, get_user, run
from test_pay_panels import OWNER, USER, click, ui  # noqa: F401  复用面板分发与假 UI
from test_pay_wizard import has, nonce, text, w, wiz  # noqa: F401

WL = "whitelist"


def wl_product(**kw):
    return sql_pay.create_product(kw.pop("name", "白名单"), WL, None, Decimal(kw.pop("price", "88.00")),
                                  enabled=True, **kw)


def pay_order(o):
    return run(service.handle_paid(o.out_trade_no, "T1", str(o.amount), "alipay", {}, service.SOURCE_NOTIFY))


def assert_no_pay_info(texts, order):
    for t in texts:
        assert order.out_trade_no not in t and str(order.amount) not in t and "元" not in t
        assert "支付宝" not in t and "alipay" not in t and "订单" not in t
        assert "购买" not in t and "付费" not in t
        assert order.product_kind == WL or order.product_name not in t  # 白名单提示本来就有"白名单"三个字


MASK = "░" * 7


@pytest.fixture
def logo(monkeypatch):
    """群提示里的码前缀用 ranks.logo；测试里给一个固定值，确保前缀断言不是空串。"""
    import bot
    monkeypatch.setattr(bot, "ranks", SimpleNamespace(logo="SAKURA"), raising=False)
    return "SAKURA"


# ---------- 商品类型与校验 ----------

def test_whitelist_kind_validation_and_listing(db):
    p = wl_product()
    assert (p.kind, p.days, p.server_id) == (WL, None, None)
    assert sql_pay.KIND_NAMES[WL] == "白名单" and sql_pay.term_text(WL, None) == "白名单（永久）"
    with pytest.raises(ValueError):
        sql_pay.create_product("白名单月卡", WL, 30, Decimal("1"))  # 白名单没有时长
    with pytest.raises(ValueError):
        sql_pay.create_product("白名单", WL, None, Decimal("1"), server_id="test")
    assert sql_pay.parse_kind("白名单") == WL
    # 有号、没号的购买列表里都能看到
    assert p.id in [x.id for x in sql_pay.list_buyable_products(sql_pay.ACTION_REGISTER)]
    assert p.id in [x.id for x in sql_pay.list_buyable_products(sql_pay.ACTION_RENEW)]
    assert service.resolve_action(WL, True) == sql_pay.ACTION_WHITELIST
    assert service.resolve_action(WL, False) == sql_pay.ACTION_REGISTER


def test_text_form_whitelist_without_duration():
    from bot.payments.product_form import parse_product_form
    values = parse_product_form("名称：永久白名单\n类型：白名单\n价格：99")
    assert values["kind"] == WL and values["days"] is None
    assert parse_product_form("名称：白\n类型：白名单\n时长：永久\n价格：1")["days"] is None
    with pytest.raises(ValueError):
        parse_product_form("名称：白\n类型：白名单\n时长：30\n价格：1")


# ---------- 下单前检查 ----------

def test_already_whitelist_refused_before_payment(db, pay, gateway):
    add_user(600, embyid="e600", lv="a", ex=datetime.now() + timedelta(days=3))
    p = wl_product()
    with pytest.raises(service.OrderRefused) as e:
        run(service.start_order(600, p.id, "alipay", gateway=gateway))
    assert "已经是白名单" in str(e.value)
    assert gateway.created == [] and db.order.get_user_orders(600) == []


def test_disabled_user_cannot_buy_whitelist(db, pay, gateway):
    add_user(601, embyid="e601", lv="c", ex=datetime.now())
    with pytest.raises(service.OrderRefused):
        run(service.start_order(601, wl_product().id, "alipay", gateway=gateway))


def test_already_whitelist_click_shows_alert(ui, db, pay):
    add_user(USER, embyid="e500", lv="a", ex=datetime.now())
    p = wl_product()
    click(USER, f"pay:p:{p.id}")
    assert "已经是白名单" in ui.last("answer")[1]
    assert not [e for e in ui.events if e[0] == "edit"]  # 没进到选支付方式


def test_whitelist_confirm_page_hint_has_no_leave_group_text(ui, db, pay):
    add_user(USER, embyid="e500", lv="b", ex=datetime.now() + timedelta(days=3))
    p = wl_product()
    click(USER, f"pay:p:{p.id}")
    page = ui.last("edit")[1]
    assert "请选择支付方式" in page
    assert "🌟 白名单：永久账号，不受到期和观看保号检测影响。" in page
    assert "离开群组" not in page and "删号" not in page


def test_buy_menu_shows_whitelist_for_both(ui, db, pay):
    wl_product()
    add_user(USER)  # 没号
    click(USER, "pay:buy")
    page = ui.last("edit")[1]
    assert "白名单（永久）" in page
    assert "🌟 白名单：永久账号，不受到期和观看保号检测影响。" in page
    assert "离开群组" not in page and "删号" not in page


# ---------- 有号：直接升白名单 ----------

def test_has_account_upgrades_to_whitelist_keeps_ex(db, pay, gateway, fulfiller, messages, group_messages):
    ex = datetime.now() + timedelta(days=5)
    add_user(610, embyid="e610", lv="b", ex=ex)
    o = run(service.start_order(610, wl_product().id, "alipay", gateway=gateway)).order
    assert o.action == sql_pay.ACTION_WHITELIST and o.days is None
    assert pay_order(o) == service.RESULT_PAID
    got = db.order.get_order(o.out_trade_no)
    assert got.status == "fulfilled" and "whitelist lv b -> a" in got.fulfill_note
    user = get_user(610)
    assert user.lv == "a" and abs((user.ex - ex).total_seconds()) < 1  # 与 /prouser 一致：不动到期时间
    assert fulfiller == []  # 不动 Emby 策略
    done = [t for tg, t, _ in messages if tg == 610 and "白名单已开通" in t]
    assert len(done) == 1
    assert "白名单账号不受到期检测和观看保号（活跃度）检测影响。" in done[0]
    assert "离开群组" not in done[0] and "删号" not in done[0]
    assert len(group_messages) == 1
    assert "👑 恭喜 [用户610](tg://user?id=610) 晋升 **白名单**" in group_messages[0]
    assert_no_pay_info(group_messages, o)


def test_whitelist_notice_sent_once_on_duplicates(db, pay, gateway, fulfiller, group_messages):
    add_user(611, embyid="e611", lv="b", ex=datetime.now())
    o = run(service.start_order(611, wl_product().id, "alipay", gateway=gateway)).order
    pay_order(o)
    assert pay_order(o) == service.RESULT_DUPLICATE
    gateway.set_paid(o.out_trade_no, str(o.amount))
    run(reconcile.reconcile_once(gateway=gateway, now=datetime.now() + timedelta(minutes=5)))
    run(service.retry_fulfill(o.out_trade_no))
    assert len(group_messages) == 1


def test_group_send_failure_does_not_block_fulfil(db, pay, gateway, fulfiller, messages):
    async def broken(text):
        raise RuntimeError("CHAT_WRITE_FORBIDDEN")

    old = service.set_group_messenger(broken)
    try:
        add_user(612, embyid="e612", lv="b", ex=datetime.now())
        o = run(service.start_order(612, wl_product().id, "alipay", gateway=gateway)).order
        assert pay_order(o) == service.RESULT_PAID
    finally:
        service.set_group_messenger(old)
    assert db.order.get_order(o.out_trade_no).status == "fulfilled" and get_user(612).lv == "a"
    assert any("白名单已开通" in t for tg, t, _ in messages if tg == 612)


def test_default_group_messenger_without_group_only_logs(monkeypatch):
    import bot
    monkeypatch.setattr(bot, "group", [])
    old = service.set_group_messenger(service._default_group_messenger)
    try:
        assert run(service.send_group_message("x", what="test")) is False
    finally:
        service.set_group_messenger(old)


def test_name_lookup_failure_falls_back_to_tg_id(group_messages, logo):
    async def boom(tg):
        raise RuntimeError("PEER_ID_INVALID")

    old = group_notice.set_name_resolver(boom)
    try:
        assert run(group_notice.announce_register(613, 30)) is True
    finally:
        group_notice.set_name_resolver(old)
    assert len(group_messages) == 1
    assert re.fullmatch(rf"· 🎟️ 注册码使用 - \[613\]\(tg://user\?id=613\) \[613\] 使用了 "
                        rf"SAKURA-30-Register_[A-Za-z0-9]{{3}}{MASK}", group_messages[0])


@pytest.mark.parametrize("change, reason", [
    (dict(lv="a"), "already_wl"),
    (dict(lv="c"), "disabled"),
    (dict(embyid=None, lv="d"), "no_account"),
])
def test_account_changed_after_order_goes_manual(db, pay, gateway, fulfiller, messages, group_messages, change,
                                                 reason):
    add_user(620, embyid="e620", lv="b", ex=datetime.now())
    o = run(service.start_order(620, wl_product().id, "alipay", gateway=gateway)).order
    db.emby.sql_update_emby(db.emby.Emby.tg == 620, **change)
    pay_order(o)
    got = db.order.get_order(o.out_trade_no)
    assert (got.status, got.manual_reason) == ("paid", reason)
    assert get_user(620).lv == change["lv"]
    assert any("人工" in t for tg, t, _ in messages if tg == 620)
    assert group_messages == []


# ---------- 没号：付费开号后即白名单 ----------

def test_no_account_registers_as_whitelist(db, pay, gateway, fulfiller, messages, group_messages):
    add_user(630)
    o = run(service.start_order(630, wl_product().id, "alipay", gateway=gateway)).order
    assert o.action == sql_pay.ACTION_REGISTER and o.product_kind == WL
    pay_order(o)
    got = db.order.get_order(o.out_trade_no)
    assert got.status == "paid"  # 等用户走「创建账户」
    prompt = [(t, b) for tg, t, b in messages if tg == 630 and "创建账户" in t]
    assert prompt and "白名单订单已付款" in prompt[0][0] and "直接就是白名单" in prompt[0][0]
    assert prompt[0][1].inline_keyboard[0][0].callback_data == f"pay:go:{o.out_trade_no}"
    assert fulfill.awaiting_register_order(630).out_trade_no == o.out_trade_no
    assert group_messages == []  # 还没开号，不发
    ok, reason, ex_final = fulfill.complete_paid_register(o.out_trade_no, 630, "e630", "n630", "p", "1234",
                                                          datetime.now() + timedelta(days=1))
    assert ok and ex_final == PERMANENT_EX
    user = get_user(630)
    assert (user.lv, user.embyid, user.ex) == ("a", "e630", PERMANENT_EX)
    assert db.order.get_order(o.out_trade_no).status == "fulfilled"
    run(fulfill.announce_paid_register(o.out_trade_no, 630))
    assert len(group_messages) == 1 and "👑 恭喜 [用户630](tg://user?id=630) 晋升 **白名单**" in group_messages[0]
    assert_no_pay_info(group_messages, o)


def test_no_account_order_but_account_created_before_fulfil_upgrades(db, pay, gateway, fulfiller, group_messages):
    add_user(631)
    o = run(service.start_order(631, wl_product().id, "alipay", gateway=gateway)).order
    db.emby.sql_update_emby(db.emby.Emby.tg == 631, embyid="e631", lv="b", ex=datetime.now() + timedelta(days=2))
    pay_order(o)
    assert db.order.get_order(o.out_trade_no).status == "fulfilled"
    assert get_user(631).lv == "a" and len(group_messages) == 1


def test_register_queue_announces_paid_register():
    src = (ROOT / "bot" / "func_helper" / "register_queue.py").read_text(encoding="utf-8")
    body = src.split("async def _process_job", 1)[1].split("\n    @staticmethod", 1)[0]
    tail = body.split("tem_adduser()", 1)[1]
    assert "if job.paid_order:" in tail and "announce_paid_register(job.paid_order, job.user_id)" in tail


# ---------- 注册 / 续期的群提示（与原兑换注册码 / 续期码逐字一致） ----------

def test_masked_codes_match_original_code_format(logo):
    """与 utils.cr_link_one / rn_link_one、xserver_admin._emit_codes 生成的码同格式，按 exchange.py 的方式打码。"""
    reg = group_notice.register_code(logo, 30)
    assert re.fullmatch(rf"SAKURA-30-Register_[A-Za-z0-9]{{3}}{MASK}", reg)
    # 长度与真实码打码后一致：前缀 + 10 位随机，最后 7 位换成 ░
    assert len(reg) == len("SAKURA-30-Register_") + 10
    assert re.fullmatch(rf"SAKURA-90-Renew_[A-Za-z0-9]{{3}}{MASK}", group_notice.renew_code(logo, 90))
    assert re.fullmatch(rf"SAKURA-{group_notice.PERMANENT_CODE_DAYS}-Renew_[A-Za-z0-9]{{3}}{MASK}",
                        group_notice.renew_code(logo, None))
    assert re.fullmatch(rf"SAKURA-hk-XREG_[A-Za-z0-9]{{3}}{MASK}", group_notice.xs_code(logo, "hk", False))
    assert re.fullmatch(rf"SAKURA-hk-XRNV_[A-Za-z0-9]{{3}}{MASK}", group_notice.xs_code(logo, "hk", True))
    # 原来的打码就是 code[:-7] + "░" * 7
    real = "SAKURA-30-Register_aB3dE5gH7j"
    assert group_notice.mask_code(real) == real[:-7] + "░" * 7 == "SAKURA-30-Register_aB3" + MASK


def test_paid_register_notice_text(db, pay, gateway, fulfiller, group_messages, logo):
    add_user(640)
    o = run(service.start_order(640, add_product(kind="register", days=30).id, "alipay", gateway=gateway)).order
    pay_order(o)
    assert group_messages == []
    assert fulfill.complete_paid_register(o.out_trade_no, 640, "e640", "n640", "p", "1",
                                          datetime.now() + timedelta(days=30))[0]
    assert get_user(640).lv == "b"
    run(fulfill.announce_paid_register(o.out_trade_no, 640))
    assert len(group_messages) == 1
    assert re.fullmatch(rf"· 🎟️ 注册码使用 - \[用户640\]\(tg://user\?id=640\) \[640\] 使用了 "
                        rf"SAKURA-30-Register_[A-Za-z0-9]{{3}}{MASK}", group_messages[0])
    assert_no_pay_info(group_messages, o)


def test_paid_register_any_kind_without_account_uses_register_notice(db, pay, gateway, fulfiller, group_messages,
                                                                     logo):
    add_user(644)
    o = run(service.start_order(644, add_product(kind="any", days=90).id, "alipay", gateway=gateway)).order
    assert o.action == sql_pay.ACTION_REGISTER
    pay_order(o)
    assert fulfill.complete_paid_register(o.out_trade_no, 644, "e644", "n644", "p", "1",
                                          datetime.now() + timedelta(days=90))[0]
    run(fulfill.announce_paid_register(o.out_trade_no, 644))
    assert len(group_messages) == 1
    assert re.fullmatch(rf"· 🎟️ 注册码使用 - \[用户644\]\(tg://user\?id=644\) \[644\] 使用了 "
                        rf"SAKURA-90-Register_[A-Za-z0-9]{{3}}{MASK}", group_messages[0])


def test_paid_renew_notice_text(db, pay, gateway, fulfiller, group_messages, logo):
    ex = datetime.now() + timedelta(days=3)
    add_user(641, embyid="e641", lv="b", ex=ex)
    o = run(service.start_order(641, add_product(kind="renew", days=30).id, "alipay", gateway=gateway)).order
    pay_order(o)
    pay_order(o)  # 重复回调
    new_ex = get_user(641).ex
    assert len(group_messages) == 1
    # 与 exchange.py 一样：到期时间直接用 datetime 的 str()
    assert re.fullmatch(rf"· 🎟️ 续期码使用 - \[用户641\]\(tg://user\?id=641\) \[641\] 使用了 "
                        rf"SAKURA-30-Renew_[A-Za-z0-9]{{3}}{MASK}\n"
                        rf"· 📅 实时到期 - {re.escape(str(new_ex)[:19])}(\.\d+)?", group_messages[0])
    assert_no_pay_info(group_messages, o)


def test_paid_renew_any_kind_with_account_uses_renew_notice(db, pay, gateway, fulfiller, group_messages, logo):
    add_user(645, embyid="e645", lv="b", ex=datetime.now() + timedelta(days=3))
    o = run(service.start_order(645, add_product(kind="any", days=7).id, "alipay", gateway=gateway)).order
    pay_order(o)
    assert len(group_messages) == 1
    assert re.match(rf"· 🎟️ 续期码使用 - \[用户645\]\(tg://user\?id=645\) \[645\] 使用了 "
                    rf"SAKURA-7-Renew_[A-Za-z0-9]{{3}}{MASK}\n· 📅 实时到期 - ", group_messages[0])


def test_paid_renew_permanent_notice(db, pay, gateway, fulfiller, group_messages, logo):
    add_user(642, embyid="e642", lv="b", ex=datetime.now())
    o = run(service.start_order(642, add_product(kind="renew", days=None).id, "alipay", gateway=gateway)).order
    pay_order(o)
    assert len(group_messages) == 1
    assert re.fullmatch(rf"· 🎟️ 续期码使用 - \[用户642\]\(tg://user\?id=642\) \[642\] 使用了 "
                        rf"SAKURA-{group_notice.PERMANENT_CODE_DAYS}-Renew_[A-Za-z0-9]{{3}}{MASK}\n"
                        rf"· 📅 实时到期 - 2099-12-31 23:59:59", group_messages[0])
    assert "永久" not in group_messages[0]


def test_awaiting_register_reminders_do_not_announce(db, pay, gateway, fulfiller, group_messages):
    add_user(643)
    o = run(service.start_order(643, add_product(kind="register").id, "alipay", gateway=gateway)).order
    pay_order(o)
    now = datetime.now() + timedelta(minutes=5)
    for _ in range(3):
        run(reconcile.reconcile_once(gateway=gateway, now=now))
        now += timedelta(hours=2)
    assert group_messages == []


def test_notice_texts_match_original_exchange_lines():
    """逐字对照原兑换码的群提示（exchange.py / xserver_code.py），不出现"购买"。"""
    link = "[a](tg://user?id=1)"
    code = "SAKURA-30-Register_aB3" + MASK
    assert group_notice.register_text(link, 1, code) == f"· 🎟️ 注册码使用 - {link} [1] 使用了 {code}"
    ex = datetime(2027, 1, 10, 12, 0, 0)
    assert group_notice.renew_text(link, 1, code, ex) == \
        f"· 🎟️ 续期码使用 - {link} [1] 使用了 {code}\n· 📅 实时到期 - 2027-01-10 12:00:00"
    assert group_notice.xs_text(link, code) == f"· 🧪 体验服码使用 - {link} 使用了 {code}"
    for t in (group_notice.register_text(link, 1, code), group_notice.renew_text(link, 1, code, ex),
              group_notice.xs_text(link, code), group_notice.whitelist_text(link, "x")):
        assert "购买" not in t and "付费" not in t
    src = (ROOT / "bot" / "modules" / "commands" / "exchange.py").read_text(encoding="utf-8")
    assert "· 🎟️ 注册码使用 - " in src and "· 🎟️ 续期码使用 - " in src and "· 📅 实时到期 - {ex_new}" in src
    xs_src = (ROOT / "bot" / "modules" / "commands" / "xserver_code.py").read_text(encoding="utf-8")
    assert "· 🧪 体验服码使用 - " in xs_src and "使用了 {masked}" in xs_src


# ---------- 白名单群提示（单独设计，不带 logo） ----------

RULE = "✦━━━━━━━━━━━━━━✦"


def test_whitelist_notice_layout():
    link = "[a](tg://user?id=1)"
    assert group_notice.WHITELIST_RULE == RULE and len(RULE) <= 16  # 手机上不折行
    assert group_notice.whitelist_text(link, "仰天大笑出门去，我辈岂是蓬蒿人。") == (
        f"{RULE}\n"
        "__「仰天大笑出门去，我辈岂是蓬蒿人。」__\n\n"
        f"👑 恭喜 {link} 晋升 **白名单**\n"
        "永久席位 · 自此不问归期\n"
        f"{RULE}")
    # 语录自己带引号就不再套「」
    assert "__“天生我材必有用”__\n" in group_notice.whitelist_text(link, "“天生我材必有用”")
    assert "__「既有」__\n" in group_notice.whitelist_text(link, "「既有」")
    # 取不到语录时省掉语录段
    assert group_notice.whitelist_text(link, "") == (
        f"{RULE}\n👑 恭喜 {link} 晋升 **白名单**\n永久席位 · 自此不问归期\n{RULE}")


def test_whitelist_notice_renders_in_pyrogram_markdown():
    """按 Bot 实际的解析方式（Pyrogram 默认 Markdown）解析：语录斜体、白名单加粗、名字可点，不残留标记符。"""
    import asyncio
    from pyrogram.parser import Parser
    t = group_notice.whitelist_text("[某某](tg://user?id=7)", "岂曰无衣，与子同白\n(●'◡'●)")
    r = asyncio.run(Parser(None).parse(t, None))
    msg = r["message"]
    assert "_" not in msg and "*" not in msg and "[" not in msg
    kinds = {type(e).__name__ for e in r["entities"]}
    assert {"MessageEntityItalic", "MessageEntityBold", "InputMessageEntityMentionName"} <= kinds
    assert all(len(line) <= 16 for line in msg.splitlines() if "━" in line)


def test_paid_whitelist_notice_has_no_logo(db, pay, gateway, fulfiller, group_messages, logo, monkeypatch):
    monkeypatch.setattr(group_notice, "_wh_msg", lambda: "长风破浪会有时，直挂云帆济沧海。")
    add_user(640, embyid="e640", lv="b", ex=datetime.now())
    o = run(service.start_order(640, wl_product().id, "alipay", gateway=gateway)).order
    pay_order(o)
    assert group_messages == [group_notice.whitelist_text("[用户640](tg://user?id=640)",
                                                          "长风破浪会有时，直挂云帆济沧海。")]
    assert logo not in group_messages[0] and "今日晋升" not in group_messages[0]
    assert_no_pay_info(group_messages, o)


def test_original_whitelist_notices_untouched():
    """白名单码、兑换商店、/prouser 原来的群提示不动。"""
    src = (ROOT / "bot" / "modules" / "panel" / "member_panel.py").read_text(encoding="utf-8")
    assert "今日晋升，{ranks[\"logo\"]}白名单" in src


# ---------- 体验服（与原体验服码逐字一致） ----------

def _xs_setup(monkeypatch):
    import bot
    from bot.schemas.schemas import Xserver
    from bot.sql_helper import sql_xserver
    xc = Xserver(id="hk", name="香港", url="http://t:8096", api="K", all_user=5, all_user_open=5)
    monkeypatch.setattr(bot, "config", type("C", (), {"xservers": [xc]})())
    sql_xserver.xquota_ensure("hk", 5, 5)


def test_xs_purchase_announces_once(db, pay, gateway, fulfiller, group_messages, monkeypatch, logo):
    _xs_setup(monkeypatch)
    add_user(650)
    p = sql_pay.create_product("香港月卡", "xs_register", 30, Decimal("3"), enabled=True, server_id="hk")
    o = run(service.start_order(650, p.id, "alipay", gateway=gateway)).order
    pay_order(o)
    pay_order(o)
    assert len(group_messages) == 1
    assert re.fullmatch(rf"· 🧪 体验服码使用 - \[用户650\]\(tg://user\?id=650\) 使用了 "
                        rf"SAKURA-hk-XREG_[A-Za-z0-9]{{3}}{MASK}", group_messages[0])
    assert_no_pay_info(group_messages, o)


def test_xs_renew_purchase_uses_renew_code(db, pay, gateway, fulfiller, group_messages, monkeypatch, logo):
    from bot.sql_helper import sql_xserver
    _xs_setup(monkeypatch)
    add_user(651, embyid="e651", lv="b", ex=datetime.now() + timedelta(days=30))
    assert sql_xserver.xacc_grant("hk", 651, 1)
    assert sql_xserver.xacc_update("hk", 651, embyid="x651", name="hk_651", lv="b",
                                   ex=datetime.now() + timedelta(days=3))
    p = sql_pay.create_product("香港续期", "xs_renew", 7, Decimal("1"), enabled=True, server_id="hk")
    o = run(service.start_order(651, p.id, "alipay", gateway=gateway)).order
    assert o.action == sql_pay.ACTION_XS_RENEW
    pay_order(o)
    assert db.order.get_order(o.out_trade_no).status == "fulfilled"
    assert len(group_messages) == 1
    assert re.fullmatch(rf"· 🧪 体验服码使用 - \[用户651\]\(tg://user\?id=651\) 使用了 "
                        rf"SAKURA-hk-XRNV_[A-Za-z0-9]{{3}}{MASK}", group_messages[0])


def test_name_markdown_is_cleaned():
    async def weird(tg):
        return "[x](y)`*_"

    old = group_notice.set_name_resolver(weird)
    try:
        assert run(group_notice.user_link(7)) == "[xy](tg://user?id=7)"
    finally:
        group_notice.set_name_resolver(old)


# ---------- 向导 ----------

def _wl_index():
    from bot.payments import product_wizard as wz
    return wz.KIND_ORDER.index(WL)


def test_wizard_whitelist_skips_duration(wiz, db):
    click(OWNER, "payp:new")
    assert has(wiz, f"k:{_wl_index()}") and "白名单" in text(wiz)
    w(wiz, f"k:{_wl_index()}")
    assert "价格" in text(wiz) and not has(wiz, "d:30")  # 跳过时长
    w(wiz, "p:1")
    assert "「白名单」" in text(wiz)
    w(wiz, "n:d")
    page = text(wiz)
    assert "无（白名单永久有效）" in page and not has(wiz, "e:d")
    w(wiz, "ok:1")
    p = sql_pay.list_products()[-1]
    assert (p.kind, p.days, p.name, p.enabled) == (WL, None, "白名单", 1)
    detail = text(wiz)
    assert "白名单（永久）" in detail and f"payp:e:{p.id}:days" not in wiz.callbacks()


def test_wizard_switch_away_from_whitelist_requires_days(wiz, db):
    from bot.payments import product_wizard as wz
    click(OWNER, "payp:new")
    w(wiz, f"k:{_wl_index()}")
    w(wiz, "p:1")
    w(wiz, "n:d")
    w(wiz, "e:k")
    w(wiz, "k:2")  # 改成通用
    assert "时长" in text(wiz) and has(wiz, "d:30")  # 必须重新选时长，不会悄悄变永久
    d = wz.current(OWNER)
    wz.set_kind(d, WL, [])
    assert d.days is None and "d" in d.done
    with pytest.raises(ValueError):
        wz.set_value(d, "d", 30)  # 白名单不能设时长


def test_wizard_edit_product_to_whitelist(wiz, db):
    p = add_product(kind="any", days=30)
    click(OWNER, f"payp:e:{p.id}:kind")
    w(wiz, f"k:{_wl_index()}")
    got = sql_pay.get_product(p.id)
    assert (got.kind, got.days) == (WL, None)
    click(OWNER, f"payp:e:{p.id}:days")
    assert "没有时长" in wiz.last("answer")[1]
