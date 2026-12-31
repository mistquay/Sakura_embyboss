"""
回调按钮里的 ID：FYMS（经 embyGateway）的 Emby ID 是带横线的 36 位 UUID，旧代码 call.data.split('-')[1] 会把它截成第一段，
自助删号 DELETE /Users/16a7a9b5 → 400 Invalid user id。这里按真实 Pyrogram 过滤器分发假回调，覆盖：
- 自助删号：按点击者 TG 取 embyid（完整 UUID）删除，数据库按 tg 清空；按钮不带 ID；伪造 / 旧版带后缀的按钮、未验证安全码的点击都不删
- 显隐媒体库：同上，只操作自己的账户
- 管理员看注册码：普通用户 / 非 owner 管理员伪造别人的 TG 被拒；邀请 / 签到等级设置需要管理员
- 带 ID 的按钮 callback data 不超过 64 字节；收藏按钮取完整条目 ID
"""
import importlib
import sys
import types
from types import SimpleNamespace

import pytest
from pyrogram.enums import ChatType
from pyrogram.types import CallbackQuery, Chat, Message, User

import bot
from conftest import ROOT, add_user, get_user, run

UUID = "16a7a9b5-be20-4e62-8268-c87fa3065aec"
OTHER_UUID = "0b4e8d2c-1111-4c22-9333-444455556666"
OWNER, ADMIN, USER, OTHER = 1, 9, 1473083341, 500


class FakeEmby:
    def __init__(self):
        self.deleted, self.hidden, self.shown, self.favorited = [], [], [], []
        self.url = "http://emby.example"

    async def emby_del(self, emby_id):
        self.deleted.append(emby_id)
        return emby_id in (UUID, OTHER_UUID)  # 只认完整 UUID，截断的 ID 像线上一样失败

    async def user(self, emby_id):
        return True, {"Policy": {}}

    async def get_folder_ids_by_names(self, names):
        return ["lib1"]

    async def hide_folders_by_names(self, embyid, names):
        self.hidden.append(embyid)
        return True

    async def show_folders_by_names(self, embyid, names):
        self.shown.append(embyid)
        return True

    async def add_favorite_items(self, emby_id, item_id):
        self.favorited.append((emby_id, item_id))
        return True

    async def item_id_name(self, emby_id, item_id):
        return "测试片"


class UI:
    def __init__(self):
        self.events = []
        self.listen_text = None

    async def answer(self, call, text, show_alert=False):
        self.events.append(("answer", text))
        return True

    async def edit(self, call, text, buttons=None, *a, **k):
        self.events.append(("edit", text, buttons))
        return True

    async def listen(self, call, timer=120, buttons=None):
        async def delete():
            return True
        return SimpleNamespace(text=self.listen_text, delete=delete)

    def last(self, kind):
        return [e for e in self.events if e[0] == kind][-1]

    def callbacks(self):
        markup = self.last("edit")[2]
        return [b.callback_data for row in markup.inline_keyboard for b in row]


def _stub_module(monkeypatch, name, **attrs):
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    monkeypatch.setitem(sys.modules, name, mod)
    return mod


async def _noop(*a, **k):
    return None


@pytest.fixture
def env(monkeypatch, db):
    """导入真实的 member_panel / admin_panel / fix_bottons / on_inline_query / create，把 Emby 客户端和重依赖换成桩。"""
    fake = FakeEmby()
    for k, v in dict(emby_line="line", sakura_b="花币", ranks=SimpleNamespace(logo="SAKURA"), bot_name="testbot",
                     schedall=SimpleNamespace(low_activity=False, check_ex=True), chanel="ch", main_group="grp", extra_emby_libs=[], tz_id=[],
                     tz_ad="", tz_api="", tz_version="", tz_username="", tz_password="", auto_update=SimpleNamespace(),
                     fuxx_pitao=False, moviepilot=SimpleNamespace(status=False), red_envelope=SimpleNamespace(),
                     bot_photo="photo", emby_url="http://emby.example", emby_api="k", emby_block=["隐藏库"]).items():
        monkeypatch.setattr(bot, k, v, raising=False)
    monkeypatch.setattr(bot.config, "emby_block", ["隐藏库"], raising=False)
    for deco in ("on_inline_query", "on_chosen_inline_result"):
        monkeypatch.setattr(bot.bot, deco, lambda *a, **k: (lambda fn: fn), raising=False)
    _stub_module(monkeypatch, "bot.func_helper.emby", emby=fake)
    _stub_module(monkeypatch, "bot.func_helper.register_queue", get_register_queue_manager=lambda: None,
                 RegisterJob=object)
    _stub_module(monkeypatch, "bot.modules.commands.partition_code", _redeem_partition_code=_noop)
    _stub_module(monkeypatch, "bot.modules.commands.exchange", rgs_code=_noop)
    monkeypatch.setattr(sys.modules["bot.modules.commands"], "p_start", _noop, raising=False)
    for pkg in ("bot.modules.callback", "bot.modules.extra"):
        pmod = types.ModuleType(pkg)
        pmod.__path__ = [str(ROOT / "bot" / "modules" / pkg.split(".")[-1])]
        monkeypatch.setitem(sys.modules, pkg, pmod)
    for name in ("bot.func_helper.fix_bottons", "bot.func_helper.utils", "bot.modules.panel.member_panel",
                 "bot.modules.panel.admin_panel", "bot.modules.callback.on_inline_query", "bot.modules.extra.create"):
        monkeypatch.delitem(sys.modules, name, raising=False)

    # 用 import_module 而不是 from 包 import 模块：后者会拿到包属性上缓存的上一个用例的旧模块
    fix_bottons = importlib.import_module("bot.func_helper.fix_bottons")
    on_inline_query = importlib.import_module("bot.modules.callback.on_inline_query")
    create = importlib.import_module("bot.modules.extra.create")
    admin_panel = importlib.import_module("bot.modules.panel.admin_panel")
    member_panel = importlib.import_module("bot.modules.panel.member_panel")

    ui = UI()
    mods = (member_panel, admin_panel, on_inline_query, create)
    for mod in mods:
        monkeypatch.setattr(mod, "callAnswer", ui.answer, raising=False)
        monkeypatch.setattr(mod, "editMessage", ui.edit, raising=False)
    monkeypatch.setattr(member_panel, "callListen", ui.listen)
    monkeypatch.setattr(member_panel, "tem_deluser", lambda: None)
    member_panel._del_verified.clear()
    yield SimpleNamespace(emby=fake, ui=ui, mp=member_panel, ap=admin_panel, iq=on_inline_query, cr=create,
                          fb=fix_bottons, mods=mods)
    member_panel._del_verified.clear()


def click(env, uid, data):
    """只在本用例刚导入的模块里按注册顺序找第一个过滤器通过的回调处理函数并执行。"""
    call = CallbackQuery(client=bot.bot, id="1", from_user=User(id=uid), chat_instance="1", data=data,
                         message=Message(client=bot.bot, id=1, from_user=User(id=uid),
                                         chat=Chat(id=uid, type=ChatType.PRIVATE)))
    globs = [m.__dict__ for m in env.mods]

    async def dispatch():
        for kind, flt, fn in bot.bot.handlers:
            if kind == "callback" and any(fn.__globals__ is g for g in globs) and await flt(bot.bot, call):
                await fn(bot.bot, call)
                return fn.__name__
        return None

    return run(dispatch())


def _verify_delme(env, uid, pwd2="1234"):
    env.ui.listen_text = pwd2
    assert click(env, uid, "delme") == "del_me"


# ---------- 自助删号 ----------

def test_reset_does_not_log_input(env, caplog, monkeypatch):
    from unittest.mock import AsyncMock
    from bot.sql_helper.sql_emby import Emby, sql_update_emby
    add_user(USER, embyid=UUID, lv="b")
    env.ui.listen_text = "synthetic-form-input"
    sql_update_emby(Emby.tg == USER, pwd2=env.ui.listen_text)
    reset = AsyncMock(return_value=True)
    monkeypatch.setattr(env.emby, "emby_reset", reset, raising=False)
    with caplog.at_level("INFO", logger="bot-test"):
        assert click(env, USER, "reset") == "reset"
    reset.assert_awaited_once()
    assert env.ui.listen_text not in caplog.text


def test_self_delete_uses_full_uuid_from_db(env):
    add_user(USER, embyid=UUID, lv="b")
    from bot.sql_helper.sql_emby import Emby, sql_update_emby
    sql_update_emby(Emby.tg == USER, pwd2="1234")
    _verify_delme(env, USER)
    assert env.ui.callbacks() == ["delemby", "members"]  # 按钮不再带 embyid
    assert click(env, USER, "delemby") == "del_emby"
    assert env.emby.deleted == [UUID]
    u = get_user(USER)
    assert u.embyid is None and u.lv == "d" and u.name is None
    assert "已经为您删除" in env.ui.last("edit")[1]


@pytest.mark.parametrize("failed_edit", [None, "connection error"])
def test_delete_needs_successful_confirmation_edit(env, monkeypatch, failed_edit):
    from unittest.mock import AsyncMock
    from bot.sql_helper.sql_emby import Emby, sql_update_emby
    add_user(USER, embyid=UUID, lv="b")
    sql_update_emby(Emby.tg == USER, pwd2="1234")
    monkeypatch.setattr(env.mp, "editMessage", AsyncMock(side_effect=[True, failed_edit]))
    _verify_delme(env, USER)
    click(env, USER, "delemby")
    assert not env.emby.deleted and get_user(USER).embyid == UUID


def test_delete_confirmation_expires_when_account_changes(env):
    from bot.sql_helper.sql_emby import Emby, sql_update_emby
    add_user(USER, embyid=UUID, lv="b")
    sql_update_emby(Emby.tg == USER, pwd2="1234")
    _verify_delme(env, USER)
    sql_update_emby(Emby.tg == USER, embyid=OTHER_UUID)
    click(env, USER, "delemby")
    assert not env.emby.deleted and get_user(USER).embyid == OTHER_UUID


def test_delete_requires_safety_code(env):
    add_user(USER, embyid=UUID, lv="b")
    from bot.sql_helper.sql_emby import Emby, sql_update_emby
    sql_update_emby(Emby.tg == USER, pwd2="1234")
    # 没验证安全码直接伪造 'delemby' 点击
    click(env, USER, "delemby")
    assert env.emby.deleted == [] and "安全码验证已过期" in env.ui.last("answer")[1]
    # 安全码错误也不会放行
    _verify_delme(env, USER, pwd2="0000")
    click(env, USER, "delemby")
    assert env.emby.deleted == []
    # 验证通过后只能用一次
    _verify_delme(env, USER)
    click(env, USER, "delemby")
    click(env, USER, "delemby")
    assert env.emby.deleted == [UUID]


def test_delete_verification_expires(env, monkeypatch):
    add_user(USER, embyid=UUID, lv="b")
    from bot.sql_helper.sql_emby import Emby, sql_update_emby
    sql_update_emby(Emby.tg == USER, pwd2="1234")
    _verify_delme(env, USER)
    import time
    monkeypatch.setattr(env.mp._del_verified, "timer", lambda: time.monotonic() + env.mp.DEL_VERIFY_TTL + 1)
    click(env, USER, "delemby")
    assert env.emby.deleted == [] and get_user(USER).embyid == UUID


def test_forged_delete_button_cannot_touch_other_account(env):
    add_user(USER, embyid=UUID, lv="b")
    add_user(OTHER, embyid=OTHER_UUID, lv="b")
    from bot.sql_helper.sql_emby import Emby, sql_update_emby
    sql_update_emby(Emby.tg == OTHER, pwd2="1234")
    _verify_delme(env, OTHER)
    # OTHER 验证过自己的安全码，再伪造带 USER 的 embyid 的旧格式按钮
    assert click(env, OTHER, f"delemby-{UUID}") == "del_emby"
    assert env.emby.deleted == [] and "按钮已失效" in env.ui.last("answer")[1]
    assert get_user(USER).embyid == UUID and get_user(OTHER).embyid == OTHER_UUID
    # 带后缀的点击同时作废验证标记，需要重新验证
    click(env, OTHER, "delemby")
    assert env.emby.deleted == []


def test_delete_without_account(env):
    add_user(USER)
    click(env, USER, "delemby")
    assert env.emby.deleted == [] and "未查询到账户" in env.ui.last("answer")[1]


# ---------- 显隐媒体库 ----------

def test_block_buttons_carry_no_id_and_use_callers_account(env):
    add_user(USER, embyid=UUID, lv="b")
    add_user(OTHER, embyid=OTHER_UUID, lv="b")
    assert click(env, USER, "embyblock") == "embyblocks"
    assert env.ui.callbacks() == ["emby_unblock", "emby_block", "members"]
    assert click(env, USER, "emby_block") == "user_emby_block"
    assert click(env, USER, "emby_unblock") == "user_emby_unblock"
    # 伪造 / 旧版按钮上的 ID 被忽略，只动点击者自己的账户
    assert click(env, USER, f"emby_block-{OTHER_UUID}") == "user_emby_block"
    assert env.emby.hidden == [UUID, UUID] and env.emby.shown == [UUID]


def test_block_rejects_banned_or_missing_account(env):
    add_user(USER, embyid=UUID, lv="c")
    add_user(OTHER)
    click(env, USER, "emby_block")
    click(env, OTHER, f"emby_unblock-{UUID}")
    assert env.emby.hidden == [] and env.emby.shown == []


# ---------- 管理员按钮权限 ----------

def test_register_code_detail_permission(env, monkeypatch):
    seen = []

    def fake_count(u, n):
        seen.append(int(u))
        return None, 1

    async def fake_paginate(*a, **k):
        return None

    async def fake_send(*a, **k):
        return True

    async def fake_get_chat(uid):
        return SimpleNamespace(first_name=str(uid))

    async def fake_cb_answer(*a, **k):
        return True

    monkeypatch.setattr(env.ap, "sql_count_p_code", fake_count)
    monkeypatch.setattr(env.ap, "cr_paginate", fake_paginate)
    monkeypatch.setattr(env.ap, "sendMessage", fake_send)
    monkeypatch.setattr(bot.bot, "get_chat", fake_get_chat, raising=False)
    monkeypatch.setattr(CallbackQuery, "answer", fake_cb_answer)
    assert click(env, USER, f"register_unused_{ADMIN}") is None  # 普通用户不过管理员过滤器
    assert click(env, ADMIN, f"register_unused_{OWNER}") == "buy_mon"  # 管理员看别人的被拒
    assert seen == [] and "偷窥" in env.ui.last("answer")[1]
    click(env, ADMIN, f"register_unused_{ADMIN}")  # 看自己的
    click(env, OWNER, f"register_mon_{ADMIN}")  # owner 看任何人
    assert seen == [ADMIN, ADMIN]
    assert click(env, USER, f"ch_admin_link-{ADMIN}") is None
    assert click(env, ADMIN, f"ch_admin_link-{OWNER}") == "ch_admin_link"
    assert "偷窥" in env.ui.last("answer")[1]


def test_level_settings_need_admin(env, monkeypatch):
    saved = []
    monkeypatch.setattr(env.ap, "save_config", lambda: saved.append(1))
    monkeypatch.setattr(env.ap, "_open", SimpleNamespace(invite_lv="b", checkin_lv="b"))
    assert click(env, USER, "set_invite_lv-d") is None
    assert click(env, USER, "set_checkin_lv-d") is None
    assert env.ap._open.invite_lv == "b" and env.ap._open.checkin_lv == "b" and saved == []
    assert click(env, ADMIN, "set_invite_lv-a") == "invite_lv_set"
    assert env.ap._open.invite_lv == "a"


# ---------- 其他带 ID 的按钮 ----------

def test_favorite_keeps_full_item_id(env, monkeypatch):
    add_user(USER, embyid=UUID, lv="b")

    async def fake_photo(*a, **k):
        return None

    monkeypatch.setattr(bot.bot, "send_photo", fake_photo, raising=False)
    item = "a1b2c3d4-0000-4000-8000-000000000001"
    assert click(env, USER, f"favorited:{item}") == "favorite_item"
    assert env.emby.favorited == [(UUID, item)]


def test_uinfo_buttons_roundtrip_uuid_within_64_bytes(env):
    data = [b.callback_data for kb in (env.fb.uinfo_ikb(UUID, "b"), env.fb.uinfo_ikb(UUID, "c"),
                                         env.fb.uinfo_delete_confirm_ikb(UUID))
            for row in kb.inline_keyboard for b in row]
    for d in data:
        assert len(d.encode()) <= 64, d
        if "-" in d:
            assert d.split("-", 1)[1] == UUID  # create.py 用 split('-', 1) 取回完整 UUID
    assert {d.split("-", 1)[0] for d in data if "-" in d} >= {
        "uinfo_disable", "uinfo_enable", "uinfo_delete", "uinfo_delete_confirm", "uinfo_delete_cancel", "userip"}


def test_admin_uinfo_disable_with_uuid(env, monkeypatch):
    add_user(USER, embyid=UUID, lv="b")
    changed = []

    async def change_policy(emby_id, disable=False):
        changed.append((emby_id, disable))
        return True

    async def edit_markup(self, reply_markup=None):
        return True

    env.emby.emby_change_policy = change_policy
    monkeypatch.setattr(Message, "edit_reply_markup", edit_markup)
    assert click(env, USER, f"uinfo_disable-{UUID}") is None  # 非管理员
    assert click(env, ADMIN, f"uinfo_disable-{UUID}") == "uinfo_disable_cb"
    assert changed == [(UUID, True)] and get_user(USER).lv == "c"


def test_lookup_is_by_tg_only_not_name(env):
    """sql_get_emby 会按 tg / name / embyid 任一匹配：别人的 Emby 名恰好是点击者的 TG 号时，删号和显隐也只动点击者自己的行。"""
    from bot.sql_helper.sql_emby import Emby, sql_update_emby
    add_user(OTHER, embyid=OTHER_UUID, lv="b")  # tg 更小，按主键顺序排在前面
    sql_update_emby(Emby.tg == OTHER, name=str(USER), pwd2="9999")
    add_user(USER, embyid=UUID, lv="b")
    sql_update_emby(Emby.tg == USER, pwd2="1234")
    click(env, USER, "emby_block")
    assert env.emby.hidden == [UUID]
    _verify_delme(env, USER)
    click(env, USER, "delemby")
    assert env.emby.deleted == [UUID]
    assert get_user(USER).embyid is None and get_user(OTHER).embyid == OTHER_UUID


# ---------- 自助操作一律按 TG 主键查自己的账号 ----------

def test_no_self_lookup_uses_or_matching_sql_get_emby():
    """凡是以点击者 / 发消息者身份查自己账号的地方都不该用 sql_get_emby（会 OR 匹配 name / embyid）。"""
    import re
    pat = re.compile(r'sql_get_emby\(\s*(tg\s*=\s*)?\w+\.from_user\.id')
    hits = []
    for path in (ROOT / "bot").rglob("*.py"):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if pat.search(line):
                hits.append(f"{path.relative_to(ROOT)}:{n}")
    assert hits == []


def test_sql_get_emby_by_tg_ignores_name_and_embyid(env):
    from bot.sql_helper.sql_emby import Emby, sql_get_emby, sql_get_emby_by_embyid, sql_get_emby_by_tg, \
        sql_update_emby
    add_user(OTHER, embyid=OTHER_UUID, lv="b")
    sql_update_emby(Emby.tg == OTHER, name=str(USER))
    assert sql_get_emby(USER).tg == OTHER  # 旧查法：用户本人还没登记时直接拿到别人的行
    assert sql_get_emby_by_tg(USER) is None
    add_user(USER, embyid=UUID, lv="b")
    assert sql_get_emby_by_tg(USER).embyid == UUID
    assert sql_get_emby_by_embyid(UUID).tg == USER and sql_get_emby_by_embyid(None) is None


def _name_collision():
    """OTHER（tg 更小）的 Emby 名正好是 USER 的 TG 号。"""
    from bot.sql_helper.sql_emby import Emby, sql_update_emby
    add_user(OTHER, embyid=OTHER_UUID, lv="b")
    sql_update_emby(Emby.tg == OTHER, name=str(USER))
    add_user(USER, embyid=UUID, lv="b")


def test_self_service_uses_own_account_on_name_collision(env, monkeypatch):
    _name_collision()
    # 收藏
    item = "a1b2c3d4-0000-4000-8000-000000000001"
    click(env, USER, f"favorited:{item}")
    assert env.emby.favorited == [(UUID, item)]
    # 我的收藏
    seen = []

    async def favs(emby_id, start_index, limit):
        seen.append(emby_id)
        return {"Items": [], "TotalRecordCount": 0}

    async def page_ikb(*a, **k):
        return None

    env.emby.get_favorite_items = favs
    monkeypatch.setattr(env.mp, "favorites_page_ikb", page_ikb)
    assert click(env, USER, "my_favorites") == "my_favorite"
    assert seen == [UUID]
    # 个人资料（/start 面板、/myinfo 用的 members_info）
    utils = sys.modules["bot.func_helper.utils"]
    info = run(utils.members_info(tg=USER, exact=True))
    assert info is not None and info[4] == UUID
    assert run(utils.members_info(tg=USER))[4] == OTHER_UUID  # 管理员 /kk 保持原查法


# ---------- uinfo：不能对其他管理员出手 ----------

def _uinfo_env(env, monkeypatch):
    changed = []

    async def change_policy(emby_id, disable=False):
        changed.append((emby_id, disable))
        return True

    async def edit_markup(self, reply_markup=None):
        return True

    env.emby.emby_change_policy = change_policy
    monkeypatch.setattr(Message, "edit_reply_markup", edit_markup)
    return changed


def test_uinfo_cannot_touch_other_admins(env, monkeypatch):
    changed = _uinfo_env(env, monkeypatch)
    owner_uuid = "aaaaaaaa-1111-4111-8111-000000000001"
    admin_uuid = "bbbbbbbb-2222-4222-8222-000000000002"
    add_user(OWNER, embyid=owner_uuid, lv="a")
    add_user(ADMIN, embyid=admin_uuid, lv="b")
    for data in (f"uinfo_disable-{owner_uuid}", f"uinfo_delete-{owner_uuid}", f"uinfo_delete_confirm-{owner_uuid}"):
        click(env, ADMIN, data)
        assert "不可以对bot管理员出手" in env.ui.last("answer")[1]
    click(env, OWNER, f"uinfo_disable-{admin_uuid}")  # 和 kk 一样，owner 也不能动其他管理员
    assert "不可以对bot管理员出手" in env.ui.last("answer")[1]
    assert changed == [] and env.emby.deleted == []
    assert get_user(OWNER).embyid == owner_uuid and get_user(ADMIN).lv == "b"
    # 自己的账户可以
    click(env, ADMIN, f"uinfo_disable-{admin_uuid}")
    assert changed == [(admin_uuid, True)] and get_user(ADMIN).lv == "c"
    click(env, ADMIN, f"uinfo_enable-{admin_uuid}")
    assert changed[-1] == (admin_uuid, False)


@pytest.mark.parametrize("data", ["store-query:9", "pagination_keyboard:9_30"])
def test_code_paging_after_list_shrinks(env, monkeypatch, data):
    monkeypatch.setattr(env.mp, "sql_count_c_code", lambda tg_id: (["only-page"], 1))
    monkeypatch.setattr(env.ap, "sql_count_p_code", lambda uid, mode: (["only-page"], 1))
    click(env, ADMIN, data)
    assert "only-page" in env.ui.last("edit")[1]


def test_admin_code_jump_stays_on_same_list(env, monkeypatch):
    kb = run(env.fb.cr_paginate(8, 1, 30))
    data = next(b.callback_data for row in kb.inline_keyboard for b in row if "+5" in b.text)
    monkeypatch.setattr(env.ap, "sql_count_p_code", lambda uid, mode: ([str(i) for i in range(8)], 8))
    assert click(env, ADMIN, data) == "paginate_keyboard"
    assert env.ui.last("edit")[1].endswith("5")


def test_favorites_unavailable(env):
    from unittest.mock import AsyncMock
    add_user(USER, UUID, "b")
    env.emby.get_favorite_items = AsyncMock(return_value=False)
    assert click(env, USER, "my_favorites") == "my_favorite"
    assert len(env.ui.events) == 1 and env.ui.last("answer")


def test_stale_favorites_page_returns_last_available_page(env):
    from unittest.mock import AsyncMock
    add_user(USER, UUID, "b")
    env.emby.get_favorite_items = AsyncMock(side_effect=[
        {"TotalRecordCount": 1, "Items": []},
        {"TotalRecordCount": 1, "Items": [{"Id": "i", "Name": "entry"}]}])
    click(env, USER, "page_my_favorites:20")
    assert "entry" in env.ui.last("edit")[1]
    assert env.emby.get_favorite_items.await_args.kwargs["start_index"] == 0


@pytest.mark.parametrize("method", ["set_emby_line", "set_whitelist_emby_line"])
def test_line_change_logs_only_audit_event(env, monkeypatch, caplog, method):
    from unittest.mock import AsyncMock
    monkeypatch.setattr(bot, "Now", None, raising=False)
    _stub_module(monkeypatch, "bot.func_helper.scheduler", scheduler=None)
    _stub_module(monkeypatch, "bot.scheduler.sync_mp_download", sync_download_tasks=None)
    spec = importlib.util.spec_from_file_location("config_panel", ROOT / "bot/modules/panel/config_panel.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.config = SimpleNamespace()
    mod.save_config = lambda: None
    mod.callAnswer = mod.editMessage = AsyncMock()
    mod.callListen = AsyncMock(return_value=SimpleNamespace(text="private-marker", delete=AsyncMock()))
    with caplog.at_level("INFO", logger="bot-test"):
        run(getattr(mod, method)(None, SimpleNamespace(from_user=SimpleNamespace(id=1))))
    assert "private-marker" not in caplog.text


@pytest.mark.parametrize("failure", [None, "scheduler", "save"])
def test_mp_schedule_status_is_idempotent_and_saved_on_success(env, monkeypatch, failure):
    from unittest.mock import AsyncMock, Mock
    monkeypatch.setattr(bot, "Now", None, raising=False)
    scheduler = SimpleNamespace(add_job=Mock(return_value=failure != "scheduler"), remove_job=Mock())
    _stub_module(monkeypatch, "bot.func_helper.scheduler", scheduler=scheduler)
    _stub_module(monkeypatch, "bot.scheduler.sync_mp_download", sync_download_tasks=AsyncMock())
    spec = importlib.util.spec_from_file_location("config_panel", ROOT / "bot/modules/panel/config_panel.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.moviepilot = SimpleNamespace(status=False)
    mod.save_config = Mock(side_effect=OSError if failure == "save" else None)
    mod.callAnswer = mod.mp_config_panel = AsyncMock()
    call = SimpleNamespace(data="set_mp_status-1")
    run(mod.set_mp_status(None, call))
    if not failure:
        run(mod.set_mp_status(None, call))
    assert mod.moviepilot.status is (failure is None)
    scheduler.add_job.assert_called_once()
    assert mod.save_config.call_count == int(failure != "scheduler")
    assert scheduler.remove_job.call_count == int(failure == "save")
