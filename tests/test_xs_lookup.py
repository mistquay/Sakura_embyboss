"""
体验服管理加强：查人 / 查单、开号记录列表、用户档案、群提示码入库、TG 资料快照、开号流水、退款 / 拒付标记、购买黑名单。

用 2026-12-13 01:38 那单的真实数据链做夹具（订单 → 资格 → 01:41:51 开号），覆盖：按 TG ID、订单号（全 / 末几位）、
平台单号（全 / 前缀）、时间点、Emby 用户名、@用户名（快照 / 实时解析）、群提示码前缀（新订单入库的、真兑换码）都能
找到人；账号被删后仍能查到；码前缀撞车时全列出、大小写区分；退款标记走管理员删号同一段代码、号不存在也能处理、删号失败
不标记；拉黑后不能再买体验服商品，解除后恢复。
"""
import re
import sys
import types
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pyrogram.types import CallbackQuery, User

import bot
from bot.func_helper import xs_lookup
from bot.payments import service
from bot.schemas.schemas import Xserver
from conftest import add_user, run

SID = "test"
SID_HEX = SID.encode().hex()
TG = 6128401572
NO = "20261213013802d2433bb2d1d3744d"
TRADE = "DL1094U2026121301380375605"
NOW = datetime(2026, 12, 13, 16, 0, 0)
ADMIN, OWNER = 9, 1


@pytest.fixture
def xs(monkeypatch, db, pay):
    from bot.sql_helper import sql_xserver
    xc = Xserver(id=SID, name="游骑兵体验服", url="http://t:8096", api="K", line="http://t.line",
                 all_user=5, all_user_open=5, allow_reopen=False)
    monkeypatch.setattr(bot, "config", type("C", (), {"xservers": [xc]})())
    sql_xserver.xquota_ensure(SID, 5, 5)
    old = xs_lookup.set_profile_fetcher(None)  # 默认不实时请求 TG
    yield xc
    xs_lookup.set_profile_fetcher(old)


def seed_real_chain(account=True):
    """生产上那单：01:38:03 下单 → 01:38:59 付款并发资格 → 01:41:51 开号 t_期虎难下（7 天）。"""
    from bot.sql_helper import Session, sql_pay
    from bot.sql_helper.sql_xserver import XserverAccount, XserverHistory
    add_user(TG)
    p = sql_pay.create_product("游骑兵体验服 7 天", "xs_register", 7, Decimal("3.00"), enabled=True, server_id=SID)
    with Session() as s:
        s.add(sql_pay.PayOrder(out_trade_no=NO, tg=TG, product_id=p.id, product_name="游骑兵体验服 7 天",
                               product_kind="xs_register", action="xs_register", days=7, amount=Decimal("3.00"),
                               status="fulfilled", stock_reserved=0, trade_no=TRADE, pay_type="wxpay",
                               created_at=datetime(2026, 12, 13, 1, 38, 3), paid_at=datetime(2026, 12, 13, 1, 38, 59),
                               fulfilled_at=datetime(2026, 12, 13, 1, 38, 59), paid_source="notify",
                               fulfill_attempts=0, fulfill_note="xserver test granted 7", server_id=SID))
        cr = datetime(2026, 12, 13, 1, 41, 51)
        s.add(XserverHistory(server_id=SID, tg=TG, first_cr=cr, last_cr=cr, open_count=1))
        if account:
            s.add(XserverAccount(server_id=SID, tg=TG, embyid="af57d8c6", name="t_期虎难下", pwd="p", pwd2="q",
                                 lv="b", cr=cr, ex=datetime(2026, 12, 20, 1, 41, 50), us=0, pool="open"))
        s.commit()
    return p


def find(text, live=False):
    return run(xs_lookup.search(text, now=NOW, live=live))


# ---------- 01:38 那单：各种方式都能定位 ----------

@pytest.mark.parametrize("query", [str(TG), NO, NO[-8:], TRADE, TRADE[:18], "t_期虎难下", "期虎难下"])
def test_real_order_found_by_any_key(xs, query):
    seed_real_chain()
    res = find(query)
    assert list(res.hits) == [TG], (query, res.hits)


def test_time_point_lists_order_and_open(xs):
    seed_real_chain()
    assert xs_lookup.parse_time("12-13 01:38", NOW) == datetime(2026, 12, 13, 1, 38)
    res = find("12-13 01:38")
    assert res.window and TG in res.hits
    texts = [e.text for e in res.events]
    assert any(t.startswith("下单") for t in texts) and any(t.startswith("付款") for t in texts)
    assert any(t.startswith("开号") and "t_期虎难下" in t for t in texts)  # 01:41:51 在 ±10 分钟内
    body = xs_lookup.search_text(res, {})
    assert "01:38:03" in body and "01:41:51" in body
    # 其它写法
    assert xs_lookup.parse_time("2026-12-13 01:38", NOW) == datetime(2026, 12, 13, 1, 38)
    assert xs_lookup.parse_time("12月13日 1:38", NOW) == datetime(2026, 12, 13, 1, 38)
    assert xs_lookup.parse_time("01：38", NOW) == datetime(2026, 12, 13, 1, 38)
    assert xs_lookup.parse_time("17:00", NOW) == datetime(2026, 12, 12, 17, 0)  # 还没到的钟点 → 昨天
    assert xs_lookup.parse_time("12-31 10:00", NOW) == datetime(2025, 12, 31, 10, 0)  # 没写年份取最近过去的
    assert xs_lookup.parse_time("t_期虎难下", NOW) is None


def test_detail_page_has_everything_for_dispute(xs):
    seed_real_chain()
    from bot.sql_helper.sql_tg_profile import upsert_profile
    upsert_profile(TG, "Aa83456Aa", "1 老刘老刘")
    rec = xs_lookup.user_record(TG, now=NOW)
    text = xs_lookup.detail_text(rec)
    for part in ("tg://user?id=6128401572", "@Aa83456Aa", "1 老刘老刘", "t_期虎难下", "2026-12-13 01:41:51",
                 "2026-12-20 01:41:50", "付费订单（推断）", NO, TRADE, "3.00 元", "微信支付",
                 "下单 2026-12-13 01:38:03", "付款 2026-12-13 01:38:59", "开通 2026-12-13 01:38:59", "开过 | 1 次"):
        assert part in text, part


def test_deleted_account_still_listed_and_found(xs):
    seed_real_chain(account=False)
    rows = xs_lookup.server_rows(SID, now=NOW)
    assert [(r.tg, r.state, r.cr) for r in rows] == [(TG, "已删除", datetime(2026, 12, 13, 1, 41, 51))]
    assert rows[0].source.short == "付费" and rows[0].source.inferred
    assert list(find(str(TG)).hits) == [TG]
    assert TG in find("12-13 01:40").hits
    assert "已删除" in xs_lookup.detail_text(xs_lookup.user_record(TG, now=NOW))


def test_old_order_has_no_notice_code(xs):
    seed_real_chain()
    assert find("XREG_zkS").hits == {}  # 老订单当时没存码


# ---------- 群提示码入库 ----------

def test_paid_notice_code_saved_and_searchable(xs, gateway, fulfiller, group_messages, monkeypatch):
    monkeypatch.setattr(bot, "ranks", SimpleNamespace(logo="游骑兵"), raising=False)
    add_user(700)
    from bot.sql_helper import sql_pay
    p = sql_pay.create_product("体验 7 天", "xs_register", 7, Decimal("3.00"), enabled=True, server_id=SID)
    o = run(service.start_order(700, p.id, "wxpay", gateway=gateway)).order
    assert run(service.handle_paid(o.out_trade_no, "T7", "3.00", "wxpay", {}, service.SOURCE_NOTIFY)) \
        == service.RESULT_PAID
    text = group_messages[-1]
    shown = re.search(r"使用了 (\S+)$", text).group(1)
    assert re.fullmatch(r"游骑兵-test-XREG_[A-Za-z0-9]{3}░{7}", shown)
    assert text == f"· 🧪 体验服码使用 - [用户700](tg://user?id=700) 使用了 {shown}"  # 文案不变
    got = service.sql_pay_order.get_order(o.out_trade_no)
    assert got.notice_code == shown
    prefix = shown.split("-")[-1].rstrip("░")  # XREG_xxx
    for q in (prefix, shown, shown.replace("░", ""), "游骑兵-test-" + prefix):
        assert 700 in find(q).hits, q


def test_code_prefix_collision_lists_all_and_is_case_sensitive(xs):
    from bot.sql_helper import Session, sql_pay
    from bot.sql_helper.sql_xserver import XserverCode
    for i, (tg, code) in enumerate([(801, "L-test-XREG_zkS░░░░░░░"), (802, "L-test-XREG_zkS░░░░░░░"),
                                    (803, "L-test-XREG_zks░░░░░░░")]):
        add_user(tg)
        with Session() as s:
            s.add(sql_pay.PayOrder(out_trade_no=f"{i:030d}", tg=tg, product_id=1, product_name="x",
                                   product_kind="xs_register", action="xs_register", days=7, amount=Decimal("1"),
                                   status="fulfilled", created_at=NOW, fulfill_attempts=0, server_id=SID,
                                   notice_code=code))
            s.commit()
    with Session() as s:
        s.add(XserverCode(code="L-test-XREG_zkSabcdefg", server_id=SID, tg=1, us=7, kind="reg", used=804,
                          usedtime=NOW))
        s.add(XserverCode(code="L-test-XREG_zkSunused", server_id=SID, tg=1, us=7, kind="reg"))
        s.commit()
    assert set(find("XREG_zkS").hits) == {801, 802, 804}
    assert set(find("XREG_zks").hits) == {803}
    assert set(find("XREG_zkS░░░░░░░").hits) == {801, 802, 804}


# ---------- TG 资料 ----------

def test_username_snapshot_and_live_resolve(xs, gateway, monkeypatch):
    from bot.modules.panel import pay_panel
    from bot.sql_helper import sql_pay
    from bot.sql_helper.sql_tg_profile import get_profile
    add_user(710)
    p = sql_pay.create_product("体验 7 天", "xs_register", 7, Decimal("3.00"), enabled=True, server_id=SID)
    o = run(service.start_order(710, p.id, "wxpay", gateway=gateway)).order
    pay_panel._remember_buyer(o.out_trade_no, SimpleNamespace(id=710, username="Neo_710", first_name="尼",
                                                              last_name="奥"))
    got = service.sql_pay_order.get_order(o.out_trade_no)
    assert (got.tg_username, got.tg_name) == ("Neo_710", "尼 奥")
    assert get_profile(710).username == "Neo_710"
    assert list(find("@neo_710").hits) == [710]  # 不分大小写
    # 没有记录的用户名：实时解析并回写
    calls = []

    async def fetch(key):
        calls.append(key)
        return (TG, "Aa83456Aa", "1 老刘老刘") if key == "@Aa83456Aa" else None

    xs_lookup.set_profile_fetcher(fetch)
    assert list(find("@Aa83456Aa", live=True).hits) == [TG]
    assert get_profile(TG).name == "1 老刘老刘" and calls == ["@Aa83456Aa"]
    # 列表页给没资料的人补
    assert run(xs_lookup.backfill_profiles([TG, 999])) == 0  # TG 已有，999 取不到


# ---------- 开号流水 / 来源 ----------

def test_open_log_and_source_labels(xs):
    from bot.sql_helper.sql_xserver import xacc_add, xopen_log_add, xhist_mark, xcode_add, xcode_redeem
    t0 = datetime.now() - timedelta(hours=3)
    # 积分开号（流水记了 points）
    xacc_add(SID, 901, "e901", "t_points", "p", "q", t0 + timedelta(days=15), pool="open")
    xhist_mark(SID, 901)
    from bot.sql_helper.sql_xserver import xacc_get
    xopen_log_add(SID, 901, "t_points", xacc_get(SID, 901).cr, None, "points", 15)
    # 资格开号但没有订单 / 码 → 管理员发放
    xacc_add(SID, 902, "e902", "t_admin", "p", "q", t0, pool="open")
    xopen_log_add(SID, 902, "t_admin", xacc_get(SID, 902).cr, None, "grant", 7)
    # 兑换码资格、还没开号
    xcode_add(["L-test-XREG_abcdefghij"], SID, 1, 7, "reg")
    assert xcode_redeem("L-test-XREG_abcdefghij", 903)[0]
    from bot.sql_helper.sql_xserver import xacc_grant
    xacc_grant(SID, 903, 7)
    rows = {r.tg: r for r in xs_lookup.server_rows(SID)}
    assert rows[901].source.long == "积分兑换" and not rows[901].source.inferred
    assert rows[902].source.long == "管理员发放" and not rows[902].source.inferred
    assert rows[903].state == "待开号" and rows[903].source.short == "兑换码" and rows[903].us == 7
    order = [r.tg for r in xs_lookup.server_rows(SID)]
    assert order[-1] == 903  # 没开过号的排最后
    text, chunk, page = xs_lookup.list_text(SID, list(rows.values()), {}, 0, 8)
    assert "t_points" in text and "积分" in text


def test_write_account_records_open_log(xs, monkeypatch):
    import importlib
    utils = types.ModuleType("bot.func_helper.utils")

    async def pwd_create(n):
        return "x" * n

    utils.pwd_create = pwd_create
    xsrv = types.ModuleType("bot.func_helper.xserver")
    xsrv.get_service = lambda sid: None
    xsrv.enabled_servers = lambda: []

    async def notify(*a, **k):
        return None

    xsrv.notify_xserver_opened = xsrv.notify_xserver_deleted = notify
    monkeypatch.setitem(sys.modules, "bot.func_helper.utils", utils)
    monkeypatch.setitem(sys.modules, "bot.func_helper.xserver", xsrv)
    monkeypatch.setattr(bot, "sakura_b", "花币", raising=False)
    monkeypatch.delitem(sys.modules, "bot.modules.panel.xserver_panel", raising=False)
    xp = importlib.import_module("bot.modules.panel.xserver_panel")
    from bot.sql_helper import Session
    from bot.sql_helper.sql_xserver import XserverOpenLog, xacc_grant, xacc_get
    from bot.sql_helper.sql_tg_profile import get_profile
    xacc_grant(SID, 920, 7)
    ok = xp._write_account(SID, 920, xacc_get(SID, 920), "e920", "t_new", "p", "q",
                           datetime.now() + timedelta(days=7), "open", channel="grant", days=7,
                           user=SimpleNamespace(id=920, username="new920", first_name="新"))
    assert ok
    with Session() as s:
        logs = s.query(XserverOpenLog).filter(XserverOpenLog.tg == 920).all()
    assert [(l.emby_name, l.channel, l.days) for l in logs] == [("t_new", "grant", 7)]
    assert get_profile(920).username == "new920"
    sys.modules.pop("bot.modules.panel.xserver_panel", None)


# ---------- 退款 / 拒付 + 黑名单 ----------

class FakeSvc:
    def __init__(self, delete_ok=True, gone=False):
        self.deleted = []
        self.delete_ok, self.gone = delete_ok, gone

    async def x_delete(self, embyid):
        self.deleted.append(embyid)
        return self.delete_ok

    async def user(self, embyid):
        return (False, {"error": "资源不存在"}) if self.gone else (True, {"Id": embyid})


@pytest.fixture
def panels(monkeypatch, xs):
    """导入 xserver_admin / xserver_lookup（Emby 服务换成假的），记录面板输出。"""
    svc = FakeSvc()
    utils = types.ModuleType("bot.func_helper.utils")

    async def pwd_create(n):
        return "x" * n

    utils.pwd_create = pwd_create
    utils.split_long_message = lambda text, max_length=1800: [text]
    xsrv = types.ModuleType("bot.func_helper.xserver")
    xsrv.enabled_servers = lambda: [x for x in (bot.config.xservers or []) if x.enable]
    xsrv.get_service = lambda sid: svc
    notices = []

    async def notify(xc, tg, reason, *a, **k):
        notices.append((tg, reason))

    xsrv.notify_xserver_opened = xsrv.notify_xserver_deleted = notify
    monkeypatch.setitem(sys.modules, "bot.func_helper.utils", utils)
    monkeypatch.setitem(sys.modules, "bot.func_helper.xserver", xsrv)
    monkeypatch.setattr(bot, "sakura_b", "花币", raising=False)
    monkeypatch.setattr(bot, "ranks", SimpleNamespace(logo="SAKURA"), raising=False)
    dms = []

    async def send_message(chat_id, text, reply_markup=None, **k):
        dms.append((chat_id, text, reply_markup))

    monkeypatch.setattr(bot.bot, "send_message", send_message, raising=False)
    names = ("bot.modules.panel.xserver_admin", "bot.modules.panel.xserver_panel", "bot.modules.panel.xserver_lookup")
    for name in names:
        monkeypatch.delitem(sys.modules, name, raising=False)
    from bot.modules.panel import xserver_lookup as xl
    events, replies = [], []

    async def edit(call, text, buttons=None, *a, **k):
        events.append(("edit", text, buttons))
        return True

    async def answer(call, text, show_alert=False):
        events.append(("answer", text, show_alert))
        return True

    class Reply:
        def __init__(self, text):
            self.text = text

    async def listen(call, timer=120, buttons=None):
        return Reply(replies.pop(0)) if replies else False

    async def delete(m, timer=None):
        return True

    for attr, fn in (("editMessage", edit), ("callAnswer", answer), ("callListen", listen),
                     ("deleteMessage", delete)):
        monkeypatch.setattr(xl, attr, fn)
    ns = SimpleNamespace(xl=xl, svc=svc, notices=notices, dms=dms, events=events, replies=replies)
    yield ns
    for name in names:
        sys.modules.pop(name, None)


def click(uid, data):
    call = CallbackQuery(client=bot.bot, id="1", from_user=User(id=uid), chat_instance="1", data=data)

    async def dispatch():
        for kind, flt, fn in bot.bot.handlers:
            if kind == "callback" and fn.__module__ == "bot.modules.panel.xserver_lookup" and await flt(bot.bot, call):
                await fn(bot.bot, call)
                return fn.__name__
        return None

    return run(dispatch())


def last_edit(ns):
    return [e for e in ns.events if e[0] == "edit"][-1]


def buttons_of(markup):
    return [b for row in markup.inline_keyboard for b in row]


def test_refund_flow_deletes_marks_and_blacklists(panels, gateway):
    seed_real_chain()
    from bot.sql_helper import sql_pay
    from bot.sql_helper.sql_xserver import xacc_get, xquota_get, xquota_take
    xquota_take(SID, "open")
    assert click(ADMIN, f"xsq:u:{TG}") == "xsq_user"
    btns = buttons_of(last_edit(panels)[2])
    copy = [b for b in btns if b.copy_text]
    assert copy and copy[0].copy_text == NO  # 一键复制订单号
    assert f"xsq:rf:{NO}" in [b.callback_data for b in btns]
    assert all(len((b.callback_data or "").encode()) <= 64 for b in btns)
    click(ADMIN, f"xsq:rf:{NO}")
    assert "删除 游骑兵体验服 账号 `t_期虎难下`" in last_edit(panels)[1]
    panels.replies.append("不该被当成备注")  # 按钮直接执行，不读文字输入
    assert click(ADMIN, f"xsq:rk:{NO}:r") == "xsq_refund_do"
    got = service.sql_pay_order.get_order(NO)
    assert (got.status, got.operator_tg, got.refund_note) == ("refunded", ADMIN, None)
    assert got.refunded_at is not None
    assert f"xsq:rn:{NO}" in [b.callback_data for b in buttons_of(last_edit(panels)[2])]
    panels.replies[:] = ["服务商已退款"]
    assert click(ADMIN, f"xsq:rn:{NO}") == "xsq_refund_note"
    assert service.sql_pay_order.get_order(NO).refund_note == "服务商已退款"
    assert panels.svc.deleted == ["af57d8c6"] and xacc_get(SID, TG) is None
    assert xquota_get(SID).used_open == 0  # 名额退回原池
    assert panels.notices == [(TG, "管理员删除")]
    b = sql_pay.blacklist_get(TG)
    assert b is not None and b.out_trade_no == NO and b.operator_tg == ADMIN and "已退款" in b.reason
    assert "已退款" in last_edit(panels)[1]
    # 不能重复标记
    click(ADMIN, f"xsq:rf:{NO}")
    assert "只有已付款" in [e for e in panels.events if e[0] == "answer"][-1][1]
    # 拉黑后不能买体验服商品
    p = sql_pay.create_product("体验 7 天", "xs_register", 7, Decimal("3.00"), enabled=True, server_id=SID)
    with pytest.raises(service.OrderRefused) as e:
        run(service.start_order(TG, p.id, "wxpay", gateway=gateway))
    assert "暂时不能购买体验服商品" in str(e.value)
    # 黑名单页可见、可解除
    click(ADMIN, "xsq:bl:1")
    assert str(TG) in last_edit(panels)[1]
    click(ADMIN, f"xsq:ub:{TG}")
    click(ADMIN, f"xsq:ubk:{TG}")
    assert sql_pay.blacklist_get(TG) is None
    assert service.check_buyer(TG, p.id)[2] == "xs_register"  # 解除后资格检查放行


def test_refund_when_account_already_gone(panels):
    seed_real_chain(account=False)
    ok, text = run(panels.xl.do_refund(NO, "chargeback", OWNER, None))
    assert ok and "账号已不存在，跳过删号" in text
    assert service.sql_pay_order.get_order(NO).status == "chargeback"
    assert panels.svc.deleted == []
    from bot.sql_helper import sql_pay
    assert sql_pay.is_blacklisted(TG)


def test_refund_aborts_when_remote_delete_fails(panels):
    seed_real_chain()
    panels.svc.delete_ok = False  # 远端删不掉、也查得到 → 中止
    ok, text = run(panels.xl.do_refund(NO, "refunded", ADMIN, "x"))
    assert not ok and "未标记" in text
    assert service.sql_pay_order.get_order(NO).status == "fulfilled"
    from bot.sql_helper import sql_pay
    from bot.sql_helper.sql_xserver import xacc_get
    assert xacc_get(SID, TG) is not None and not sql_pay.is_blacklisted(TG)


def test_refunded_order_ignores_late_callbacks(xs):
    seed_real_chain()
    assert service.sql_pay_order.mark_refunded(NO, "refunded", ADMIN, "n")
    assert not service.sql_pay_order.mark_refunded(NO, "chargeback", ADMIN, "n")
    assert run(service.handle_paid(NO, TRADE, "3.00", "wxpay", {}, service.SOURCE_NOTIFY)) != service.RESULT_PAID
    assert service.sql_pay_order.get_order(NO).status == "refunded"


def test_manual_ban_and_search_panel(panels):
    seed_real_chain()
    panels.replies.append(NO[-8:])
    assert click(ADMIN, "xsq:f") == "xsq_find"
    assert "🗂 **用户档案**" in last_edit(panels)[1]  # 唯一命中直接打开档案
    panels.replies.append("12-13 01:38")
    click(ADMIN, "xsq:f")
    text, markup = last_edit(panels)[1:]
    assert "前后 10 分钟" in text or "前后" in text
    datas = [b.callback_data for b in buttons_of(markup)]
    assert f"xsq:u:{TG}" in datas and any(d.startswith("xsq:t:") for d in datas)
    click(ADMIN, f"xsq:ban:{TG}")
    click(ADMIN, f"xsq:bank:{TG}")
    from bot.sql_helper import sql_pay
    assert sql_pay.blacklist_get(TG).reason == "管理员手动拉黑"
    click(ADMIN, f"xsq:l:{SID_HEX}:0")
    assert "t_期虎难下" in last_edit(panels)[1]
    assert click(500, f"xsq:u:{TG}") is None  # 普通用户点不了


def test_archive_not_shown_in_group(panels):
    seed_real_chain()
    from pyrogram.enums import ChatType
    call = CallbackQuery(client=bot.bot, id="1", from_user=User(id=ADMIN), chat_instance="1", data=f"xsq:u:{TG}")
    call.message = SimpleNamespace(chat=SimpleNamespace(type=ChatType.SUPERGROUP, id=-1001), photo=None, caption=None)

    async def dispatch():
        for kind, flt, fn in bot.bot.handlers:
            if kind == "callback" and fn.__module__ == "bot.modules.panel.xserver_lookup" and await flt(bot.bot, call):
                await fn(bot.bot, call)
                return fn.__name__

    assert run(dispatch()) == "xsq_group_refuse"
    assert not [e for e in panels.events if e[0] == "edit"]
    assert [e[1] for e in panels.events if e[0] == "answer"] == ["请私聊 bot 使用（档案和订单号不在群里显示）"]


def test_migration_backfills_open_log_sql():
    """迁移 07 给现有账号回填开号流水（SQL 只在 MySQL 上跑，这里检查语句在、条件对）。"""
    from conftest import ROOT
    text = (ROOT / "bot/sql_helper/alembic/versions/20261213_07_add_lookup_refund.py").read_text(encoding="utf-8")
    assert "INSERT INTO `xserver_open_log`" in text and "a.`embyid` IS NOT NULL" in text and "NOT EXISTS" in text
