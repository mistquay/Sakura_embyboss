#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
P1/P2 验证：xserver 资格矩阵、开号流程（一键/积分/资格/收编/注销）、
注册码兑换、到期删除任务。
运行：python scripts/test_xserver_panel.py
"""
import asyncio
import sys
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from _xserver_boot import boot, fresh_db  # noqa: E402

NS = boot()
sx = NS["sx"]
se = NS["se"]
xs = NS["xs"]
Xserver = NS["Xserver"]
captured = NS["captured"]

from bot.modules.panel import xserver_panel as xp  # noqa: E402
from bot.modules.panel import xserver_admin as xa  # noqa: E402
from bot.modules.commands import xserver_code as xcode  # noqa: E402
from bot.scheduler import xserver_ex  # noqa: E402


# ---------------- 测试替身 ----------------

class FakeUser:
    def __init__(self, uid, name="u"):
        self.id = uid
        self.first_name = name


class FakeCall:
    def __init__(self, uid, data="x", name="u"):
        self.from_user = FakeUser(uid, name)
        self.data = data
        self.message = None


class FakeMsg:
    def __init__(self, uid, text="", name="u"):
        self.from_user = FakeUser(uid, name)
        self.text = text
        self.command = text.lstrip('/!.，。').split()

    async def delete(self):
        return True

    async def reply(self, text, **kw):
        captured.append(("reply", text))
        return FakeMsg(0, text)


class FakeService:
    def __init__(self, create_ok=True):
        self.create_ok = create_ok
        self.deleted = []
        self.disabled = []
        self.reset = []
        self.policy = []
        self.existing = {}
        self.calls = []

    async def get_emby_user_by_name(self, name):
        if name in self.existing:
            return True, {"Id": self.existing[name], "Name": name}
        return False, {"error": "🤕用户不存在"}

    async def emby_create_x(self, name, days, password=None):
        self.calls.append(("create", name, days, password))
        if not self.create_ok:
            return False
        return f"ID-{name}", (password or "genpwd"), datetime.now() + timedelta(days=days)

    async def emby_reset(self, eid, pwd):
        self.reset.append((eid, pwd))
        return True

    async def emby_change_policy(self, eid, admin=False, disable=False):
        self.policy.append((eid, disable))
        return True

    async def x_delete(self, eid):
        self.deleted.append(eid)
        return True

    async def user(self, eid):
        return False, {"error": "资源不存在"}


def setup_server(total=10, open_total=None, **over):
    # 默认 allow_reopen=True 保持历史回滚类用例语义；复开限制单独测
    over.setdefault('allow_reopen', True)
    fresh_db(NS)
    async def get_users(tg):
        return FakeUser(tg, f"User{tg}")
    NS["bot_stub"].bot.get_users = get_users
    xc = Xserver(id="test", name="体验服", url="http://t:8096", api="K",
                 line="http://t.line", all_user=total,
                 all_user_open=total if open_total is None else open_total, **over)
    NS["cfg"].xservers = [xc]
    sx.xquota_ensure("test", total, xc.all_user_open)
    return xc


def add_main(tg, name="alice", pwd="pw123", pwd2="9999", lv="b", iv=500, embyid="MID"):
    with se.Session() as s:
        s.add(se.Emby(tg=tg, embyid=embyid, name=name, pwd=pwd, pwd2=pwd2,
                      lv=lv, cr=datetime.now(), ex=datetime.now() + timedelta(days=30),
                      us=0, iv=iv))
        s.commit()


def patch_service(svc):
    """所有 xserver 模块均用直接导入，测试时同步替换服务实例。"""
    xp.get_service = lambda sid: svc
    xa.get_service = lambda sid: svc
    xs.get_service = lambda sid: svc
    xserver_ex.get_service = lambda sid: svc


def run(coro):
    return asyncio.run(coro)


def open_account(call, sid, name, pwd, pwd2, copied=True):
    return run(xp._occupy_and_open(call, sid, name, pwd, pwd2, copied=copied))


def group_notices():
    return [item[1] for item in captured
            if item[0] == "send" and len(item) > 3 and item[3] is True]


# ---------------- 资格矩阵 ----------------

class EligibilityTests(unittest.TestCase):
    def test_point_charge_waits_for_account_commit_and_checks_live_balance(self):
        for balance in (75, 350):
            with self.subTest(balance=balance):
                setup_server()
                add_main(604, iv=250, embyid=None, lv="d")
                svc = FakeService()
                patch_service(svc)
                create = svc.emby_create_x
                before = []

                async def balance_change(**kwargs):
                    before.append(se.sql_get_emby_by_tg(604).iv)
                    se.sql_update_emby(se.Emby.tg == 604, iv=balance)
                    return await create(**kwargs)

                svc.emby_create_x = balance_change
                ok, notice = open_account(FakeCall(604), "test", "t_one", None, "1", copied=False)
                self.assertEqual(before, [250])
                self.assertEqual(ok, balance >= 100)
                self.assertEqual(se.sql_get_emby_by_tg(604).iv, balance - 100 if ok else balance)
                self.assertEqual(sx.xquota_get("test").used_open, int(ok))
                if not ok:
                    self.assertEqual(svc.deleted, ["ID-t_one"])
                    self.assertIsNone(sx.xacc_get("test", 604))
                else:
                    self.assertIn("350 → 250", notice)

    def test_failed_policy_does_not_charge_for_account(self):
        from unittest.mock import AsyncMock
        setup_server()
        add_main(605, iv=250, embyid=None, lv="d")
        svc = FakeService()
        svc.existing["t_one"] = "old"
        svc.emby_change_policy = AsyncMock(return_value=False)
        patch_service(svc)
        ok, _ = open_account(FakeCall(605), "test", "t_one", None, "1", copied=False)
        self.assertFalse(ok)
        self.assertIsNone(sx.xacc_get("test", 605))
        self.assertEqual(sx.xquota_get("test").used_open, 0)
        self.assertEqual(se.sql_get_emby_by_tg(605).iv, 250)
        self.assertEqual(svc.deleted, [])

    def test_failed_open_rolls_back_on_original_service(self):
        from unittest.mock import patch
        setup_server()
        add_main(606, iv=250, embyid=None, lv="d")
        original, replacement = FakeService(), FakeService()
        patch_service(original)
        create = original.emby_create_x

        async def switch_server(**kwargs):
            patch_service(replacement)
            return await create(**kwargs)

        original.emby_create_x = switch_server
        with patch.object(xp, "xacc_open", return_value=False):
            ok, _ = open_account(FakeCall(606), "test", "t_one", None, "1", copied=False)
        self.assertFalse(ok)
        self.assertEqual(original.deleted, ["ID-t_one"])
        self.assertEqual(replacement.deleted, [])

    def test_open_commit_unknown_preserves_remote_account_and_quota(self):
        from unittest.mock import patch
        setup_server()
        add_main(603, embyid=None, lv="d")
        sx.xacc_grant("test", 603, 8)
        svc = FakeService()
        patch_service(svc)
        with patch.object(xp, "xacc_open", return_value=None):
            ok, notice = open_account(FakeCall(603), "test", "t_one", None, "1", copied=False)
        self.assertFalse(ok)
        self.assertIn("管理员", notice)
        self.assertEqual(svc.deleted, [])
        self.assertEqual(sx.xquota_get("test").used_open, 1)

    def test_open_history_db_failure_keeps_grant_and_slot(self):
        from sqlalchemy import event
        for failure in ("read", "write"):
            with self.subTest(failure=failure):
                setup_server(allow_reopen=False)
                add_main(601, embyid=None, lv="d")
                sx.xacc_grant("test", 601, 8)
                svc = FakeService()
                patch_service(svc)
                engine = sx.Session.kw["bind"]

                def disconnect(conn, cursor, statement, *args):
                    if "xserver_history" in statement and statement.startswith(
                            "SELECT" if failure == "read" else "INSERT"):
                        raise ConnectionError("offline")

                event.listen(engine, "before_cursor_execute", disconnect)
                try:
                    ok, _ = open_account(FakeCall(601), "test", "t_one", None, "1", copied=False)
                finally:
                    event.remove(engine, "before_cursor_execute", disconnect)
                self.assertFalse(ok)
                self.assertFalse(sx.xacc_get("test", 601).embyid)
                self.assertEqual(sx.xacc_get("test", 601).us, 8)
                self.assertEqual(sx.xquota_get("test").used_open, 0)
                if failure == "read":
                    self.assertFalse(svc.calls)
                else:
                    self.assertEqual(svc.deleted, ["ID-t_one"])

    def test_open_preserves_grants_received_during_network_wait(self):
        for success in (True, False):
            with self.subTest(success=success):
                setup_server()
                add_main(602, embyid=None, lv="d")
                sx.xacc_grant("test", 602, 8)
                svc = FakeService(create_ok=success)
                patch_service(svc)
                create = svc.emby_create_x

                async def grant_then_create(**kwargs):
                    sx.xacc_grant("test", 602, 3)
                    return await create(**kwargs)

                svc.emby_create_x = grant_then_create
                ok, _ = open_account(FakeCall(602), "test", "t_grant", None, "1", copied=False)
                self.assertEqual(ok, success)
                self.assertEqual(sx.xacc_get("test", 602).us, 3 if success else 11)

    def test_matrix(self):
        xc = setup_server()
        main_ok = types.SimpleNamespace(embyid="E", lv="b", iv=100)
        main_wl = types.SimpleNamespace(embyid="E", lv="a", iv=100)
        main_none = types.SimpleNamespace(embyid=None, lv="d", iv=100)
        grant = types.SimpleNamespace(us=30, embyid=None)

        self.assertEqual(xp._eligibility(xc, main_ok, None), ('free', 0))
        self.assertEqual(xp._eligibility(xc, main_none, None), ('points', 100))
        self.assertEqual(xp._eligibility(xc, None, None), ('none', 0))
        self.assertEqual(xp._eligibility(xc, main_none, grant), ('grant', 0))
        # 主服用户持有资格时资格优先，不再被免费通道吞掉
        self.assertEqual(xp._eligibility(xc, main_ok, grant), ('grant', 0))

        xc.channels.main_user = False
        xc.channels.whitelist = True
        self.assertEqual(xp._eligibility(xc, main_wl, None), ('free', 0))
        # 关闭一键只禁用 quick 路径；积分仍可供单独开号使用
        self.assertEqual(xp._eligibility(xc, main_ok, None), ('points', 100))

        xc.channels.points = False
        self.assertEqual(xp._eligibility(xc, main_ok, None), ('none', 0))
        # 管理员直发资格不受通道开关影响
        self.assertEqual(xp._eligibility(xc, main_ok, grant), ('grant', 0))


# ---------------- 用户面板展示 ----------------

class UserPanelDisplayTests(unittest.TestCase):
    def test_existing_account_shows_login_password(self):
        setup_server()
        add_main(111, name="alice", pwd="pw123", pwd2="9999")
        patch_service(FakeService())
        ok, out = open_account(FakeCall(111), "test", "t_alice", "pw123", "9999")
        self.assertTrue(ok, out)

        run(xp.xs_home_show(None, FakeCall(111), "test"))

        panel = next(item for item in reversed(captured) if item[0] == "edit")
        self.assertIn("· 登录密码 | `pw123`", panel[1])

    def test_offer_shows_duration_cost_balance_and_once_only_rule(self):
        setup_server(allow_reopen=False)
        add_main(116, name="pending", embyid=None, lv="d", iv=250)
        patch_service(FakeService())

        run(xp.xs_home_show(None, FakeCall(116), "test"))

        panel = next(item for item in reversed(captured) if item[0] == "edit")
        self.assertIn("· 本次有效期 | `15 天`", panel[1])
        self.assertIn("扣除 100花币（余额 250 → 150）", panel[1])
        self.assertIn("每人一次", panel[1])
        buttons = [button for row in panel[2] for button in row]
        self.assertTrue(any("100花币 · 15天" in label for label, _ in buttons))

    def test_insufficient_points_disables_open_buttons_and_uses_currency_name(self):
        setup_server()
        add_main(112, name="poor", embyid=None, lv="d", iv=0)
        patch_service(FakeService())
        currency_name = "金币"
        original_currency_name = xp.sakura_b
        xp.sakura_b = currency_name
        try:
            run(xp.xs_home_show(None, FakeCall(112), "test"))
        finally:
            xp.sakura_b = original_currency_name

        panel = next(item for item in reversed(captured) if item[0] == "edit")
        buttons = [button for row in panel[2] for button in row]
        self.assertIn(
            (f"🚫 {currency_name}不足 · 需要 100（持有 0）", f"xs:h:{xp._enc('test')}"),
            buttons,
        )
        self.assertFalse(any(data.startswith(("xs:c:", "xs:q:")) for _, data in buttons))

    def test_main_user_off_hides_quick_but_keeps_paid_manual_open(self):
        xc = setup_server()
        xc.channels.main_user = False
        add_main(120, name="manual", iv=250)
        patch_service(FakeService())

        run(xp.xs_home_show(None, FakeCall(120), "test"))

        panel = next(item for item in reversed(captured) if item[0] == "edit")
        buttons = [button for row in panel[2] for button in row]
        self.assertFalse(any(data.startswith("xs:q:") for _, data in buttons))
        manual = next((label, data) for label, data in buttons if data.startswith("xs:c:"))
        self.assertIn("100花币", manual[0])


# ---------------- 开号流程 ----------------

class OpenFlowTests(unittest.TestCase):
    def test_quick_copy_credentials(self):
        setup_server()
        add_main(111, name="alice", pwd="SecretPass!", pwd2="SafeCode987")
        svc = FakeService()
        patch_service(svc)
        ok, out = open_account(
            FakeCall(111, name="Alice"), "test", "t_alice", "SecretPass!", "SafeCode987")
        self.assertTrue(ok, out)
        self.assertEqual(svc.calls[0], ("create", "t_alice", 15, "SecretPass!"))
        a = sx.xacc_get("test", 111)
        self.assertEqual((a.name, a.pwd, a.pwd2, a.lv),
                         ("t_alice", "SecretPass!", "SafeCode987", "b"))
        self.assertEqual(sx.xquota_get("test").used, 1)
        self.assertIn("开号成功", out)
        self.assertIn("本次有效期 | `15 天`", out)
        self.assertIn("开通方式 | 免费", out)
        notices = group_notices()
        self.assertEqual(notices, [
            "🎉 恭喜 [Alice](tg://user?id=111) 成功开通「体验服」账号！"
        ])
        self.assertNotIn("\n", notices[0])
        self.assertNotIn("t_alice", notices[0])
        self.assertNotIn("SecretPass!", notices[0])
        self.assertNotIn("SafeCode987", notices[0])

    def test_failed_open_does_not_send_group_notice(self):
        setup_server()
        add_main(119, name="failed")
        patch_service(FakeService(create_ok=False))

        ok, _ = open_account(
            FakeCall(119), "test", "t_failed", "SecretPass!", "SafeCode987")

        self.assertFalse(ok)
        self.assertEqual(group_notices(), [])

    def test_quick_open_previews_terms_without_creating(self):
        setup_server(allow_reopen=False)
        add_main(117, name="preview", iv=250)
        svc = FakeService()
        patch_service(svc)

        run(xp.xs_quick(None, FakeCall(117, f"xs:q:{xp._enc('test')}")))

        self.assertEqual(svc.calls, [])
        self.assertIsNone(sx.xacc_get("test", 117))
        self.assertEqual(se.sql_get_emby(117).iv, 250)
        preview = next(item for item in reversed(captured) if item[0] == "edit")
        self.assertIn("确认开通", preview[1])
        self.assertIn("本次有效期 | `15 天`", preview[1])
        self.assertIn("开通方式 | 免费", preview[1])
        self.assertIn("每人一次", preview[1])
        self.assertIn(("✅ 确认开号", f"xs:qc:{xp._enc('test')}"), preview[2][0])

    def test_quick_confirm_enabled_is_free_and_reports_processing(self):
        setup_server()
        add_main(118, name="paid", iv=250)
        svc = FakeService()
        patch_service(svc)

        run(xp.xs_quick(None, FakeCall(118, f"xs:q:{xp._enc('test')}")))
        self.assertEqual(se.sql_get_emby(118).iv, 250)
        run(xp.xs_quick_confirm(None, FakeCall(118, f"xs:qc:{xp._enc('test')}")))

        self.assertEqual(se.sql_get_emby(118).iv, 250)
        self.assertEqual(svc.calls[0][:3], ("create", "t_paid", 15))
        edits = [item for item in captured if item[0] == "edit"]
        self.assertTrue(any("正在创建" in item[1] for item in edits))
        self.assertIn("开通方式 | 免费", edits[-1][1])

    def test_quick_entry_rejects_when_main_user_is_off(self):
        xc = setup_server()
        xc.channels.main_user = False
        add_main(121, name="closed", iv=250)
        svc = FakeService()
        patch_service(svc)

        run(xp.xs_quick(None, FakeCall(121, f"xs:q:{xp._enc('test')}")))

        self.assertEqual(svc.calls, [])
        self.assertIsNone(sx.xacc_get("test", 121))
        self.assertEqual(se.sql_get_emby(121).iv, 250)
        self.assertEqual(sx.xquota_get("test").used, 0)
        self.assertIn("已关闭主服一键开号", captured[-1][1])

    def test_stale_quick_confirmation_rechecks_main_user_switch(self):
        xc = setup_server()
        add_main(122, name="stale", iv=250)
        svc = FakeService()
        patch_service(svc)
        run(xp.xs_quick(None, FakeCall(122, f"xs:q:{xp._enc('test')}")))
        xc.channels.main_user = False
        captured.clear()

        run(xp.xs_quick_confirm(None, FakeCall(122, f"xs:qc:{xp._enc('test')}")))

        self.assertEqual(svc.calls, [])
        self.assertIsNone(sx.xacc_get("test", 122))
        self.assertEqual(se.sql_get_emby(122).iv, 250)
        self.assertEqual(sx.xquota_get("test").used, 0)
        result = next(item for item in reversed(captured) if item[0] == "edit")
        self.assertIn("未扣除积分或占用名额", result[1])
        result_buttons = [button for row in result[2] for button in row]
        self.assertFalse(any(data.startswith("xs:q:") for _, data in result_buttons))

    def test_quick_settlement_guard_blocks_points_fallback(self):
        xc = setup_server()
        xc.channels.main_user = False
        add_main(123, name="guard", iv=250)
        svc = FakeService()
        patch_service(svc)

        ok, out = run(xp._occupy_and_open(
            FakeCall(123), "test", "t_guard", "pw", "9", copied=True,
            require_main_user=True))

        self.assertFalse(ok)
        self.assertIn("未扣除积分或占用名额", out)
        self.assertEqual(svc.calls, [])
        self.assertIsNone(sx.xacc_get("test", 123))
        self.assertEqual(se.sql_get_emby(123).iv, 250)
        self.assertEqual(sx.xquota_get("test").used, 0)

    def test_create_accepts_default_underscore_prefix(self):
        xc = setup_server()
        add_main(114, name="pending", embyid=None, lv="d", iv=500)
        svc = FakeService()
        patch_service(svc)
        call = FakeCall(114, f"xs:c:{xp._enc('test')}")
        call._ask_reply = FakeMsg(114, "aluminum 1234")

        run(xp.xs_create(None, call))

        self.assertEqual(xc.name_prefix, "t_")
        self.assertEqual(svc.calls[0][:3], ("create", "t_aluminum", 15))
        self.assertTrue(svc.calls[0][3])
        account = sx.xacc_get("test", 114)
        self.assertEqual((account.name, account.pwd2), ("t_aluminum", "1234"))
        prompt = next(item for item in captured if item[0] == "ask")
        self.assertIn("本次有效期 | `15 天`", prompt[1])
        self.assertIn("扣除 100花币（余额 500 → 400）", prompt[1])
        self.assertTrue(any(item[0] == "reply" and "正在初始化" in item[1]
                            for item in captured))
        result = next(item for item in reversed(captured) if item[0] == "edit")
        self.assertIn("已扣 `100`", result[1])
        self.assertIn("余额 `500 → 400`", result[1])

    def test_create_rejects_special_character_before_service_call(self):
        setup_server()
        add_main(115, name="pending", embyid=None, lv="d", iv=500)
        svc = FakeService()
        patch_service(svc)
        call = FakeCall(115, f"xs:c:{xp._enc('test')}")
        call._ask_reply = FakeMsg(115, "bad_name 1234")

        run(xp.xs_create(None, call))

        self.assertEqual(svc.calls, [])
        reply = next(item for item in reversed(captured) if item[0] == "reply")
        self.assertIn("用户名含空格或特殊字符", reply[1])

    def test_create_rejects_insufficient_points_before_prompt(self):
        setup_server()
        add_main(113, name="poor", embyid=None, lv="d", iv=0)
        patch_service(FakeService())
        currency_name = "金币"
        original_currency_name = xp.sakura_b
        xp.sakura_b = currency_name
        try:
            run(xp.xs_create(None, FakeCall(113, f"xs:c:{xp._enc('test')}")))
        finally:
            xp.sakura_b = original_currency_name

        self.assertFalse(any(item[0] == "ask" for item in captured))
        answer = next(item for item in reversed(captured) if item[0] == "answer")
        self.assertEqual(
            answer[1], f"💦 {currency_name}不足，开号需要 100{currency_name}，当前 0")

    def test_points_deduct_and_full_rollback(self):
        setup_server()
        add_main(222, name="bob", iv=250, embyid=None, lv='d')  # 无主服号 → 积分通道+open池
        svc = FakeService()
        patch_service(svc)
        ok, out = open_account(FakeCall(222), "test", "t_custom", None, "1234", copied=False)
        self.assertTrue(ok, out)
        self.assertEqual(se.sql_get_emby(222).iv, 150)   # 扣 100
        q = sx.xquota_get("test")
        self.assertEqual((q.used, q.used_open), (0, 1))  # 占的是 open 池
        self.assertEqual(sx.xacc_get("test", 222).pool, sx.POOL_OPEN)

        # 注销：退 open 池名额、不退积分
        run(xp.xs_del(None, FakeCall(222, "xs:d:" + xp._enc("test"))))
        run(xp.xs_del_confirm(None, FakeCall(222, "xs:dc:" + xp._enc("test"))))
        q = sx.xquota_get("test")
        self.assertEqual((q.used, q.used_open), (0, 0))
        self.assertEqual(se.sql_get_emby(222).iv, 150)

        # 再次开号但远端建号失败 → 积分/open池名额回滚
        patch_service(FakeService(create_ok=False))
        ok2, out2 = open_account(FakeCall(222), "test", "t_other", None, "1234", copied=False)
        self.assertFalse(ok2)
        self.assertIn("已退回 `100花币`", out2)
        self.assertIn("余额已恢复", out2)
        self.assertEqual(se.sql_get_emby(222).iv, 150)
        q = sx.xquota_get("test")
        self.assertEqual((q.used, q.used_open), (0, 0))

    def test_rollback_failure_does_not_claim_refund_success(self):
        setup_server()
        add_main(223, name="rollback", iv=250, embyid=None, lv='d')
        patch_service(FakeService(create_ok=False))
        original_give = xp.xquota_give
        xp.xquota_give = lambda *args, **kwargs: False
        try:
            ok, out = open_account(
                FakeCall(223), "test", "t_rollback", None, "1234", copied=False)
        finally:
            xp.xquota_give = original_give

        self.assertFalse(ok)
        self.assertIn("自动回滚未完全成功", out)
        self.assertNotIn("已退回 `100花币`", out)
        self.assertEqual(se.sql_get_emby(223).iv, 250)

    def test_pool_isolation_main_full_open_usable(self):
        """main 池满：主服用户被拒，但无主服号用户仍可占 open 池"""
        setup_server(total=1, open_total=2)
        add_main(1, name="a1")
        add_main(2, name="a2", iv=300)
        patch_service(FakeService())
        ok1, _ = open_account(FakeCall(1), "test", "t_a1", "p", "1")
        self.assertTrue(ok1)                                   # main 池 1/1
        ok2, out2 = open_account(FakeCall(2), "test", "t_a2", "p", "2")
        self.assertFalse(ok2)
        self.assertIn("主服用户名额已满", out2)
        # 把 2 改成无主服号状态 → 走 open 池成功
        se.sql_update_emby(se.Emby.tg == 2, embyid=None, lv='d')
        ok3, out3 = open_account(FakeCall(2), "test", "t_a2b", "p", "2", copied=False)
        self.assertTrue(ok3, out3)
        q = sx.xquota_get("test")
        self.assertEqual((q.used, q.used_open), (1, 1))

    def test_slot_full_and_name_occupied(self):
        setup_server(total=1)
        add_main(1, name="a1")
        add_main(2, name="a2")
        svc = FakeService()
        patch_service(svc)
        ok, _ = open_account(FakeCall(1), "test", "t_a1", "p", "1")
        self.assertTrue(ok)
        ok2, out2 = open_account(FakeCall(2), "test", "t_a2", "p", "2")
        self.assertFalse(ok2)
        self.assertIn("名额已满", out2)

        sx.xquota_set_total("test", 5)
        ok3, out3 = open_account(FakeCall(2), "test", "t_a1", "p", "2")
        self.assertFalse(ok3)
        self.assertIn("已被占用", out3)
        self.assertEqual(sx.xquota_get("test").used, 1)  # 拒绝路径不占坑

    def test_no_double_open(self):
        setup_server()
        add_main(111)
        patch_service(FakeService())
        ok, _ = open_account(FakeCall(111), "test", "t_alice", "p", "1")
        self.assertTrue(ok)
        ok2, out2 = open_account(FakeCall(111), "test", "t_again", "p", "1")
        self.assertFalse(ok2)
        self.assertIn("已有账号", out2)
        self.assertEqual(sx.xquota_get("test").used, 1)

    def test_recapture_remote_leftover(self):
        setup_server()
        add_main(111, name="alice", pwd="pw123", pwd2="9999")
        svc = FakeService()
        svc.existing["t_alice"] = "REMOTE-9"
        patch_service(svc)
        ok, out = open_account(FakeCall(111), "test", "t_alice", "pw123", "9999")
        self.assertTrue(ok, out)
        self.assertEqual(svc.reset, [("REMOTE-9", "pw123")])
        self.assertIn(("REMOTE-9", False), svc.policy)
        self.assertEqual(sx.xacc_get("test", 111).embyid, "REMOTE-9")
        self.assertEqual(svc.calls, [])  # 未走 create

    def test_quick_entry_checks_main_state(self):
        setup_server()
        add_main(111, name="alice", lv="c")  # 主服被封印
        patch_service(FakeService())
        call = FakeCall(111, "xs:q:" + xp._enc("test"))
        run(xp.xs_quick(None, call))
        self.assertIsNone(sx.xacc_get("test", 111))
        self.assertTrue(any("状态异常" in str(item) for item in captured))

    def test_rollback_cannot_run_legacy_account_actions(self):
        setup_server()
        add_main(111)
        patch_service(FakeService())
        open_account(FakeCall(111), "test", "t_old", "pw", "9")
        sid = xp._enc("test")
        captured.clear()
        run(xp.xs_del(None, FakeCall(111, f"xs:d:{sid}")))
        run(xa.xs_admin_user(None, FakeCall(1, f"xsa:u:{sid}:111")))
        run(xa.xs_admin_delete_ask(None, FakeCall(1, f"xsa:ox:{sid}:111")))
        data = [value for item in captured if item[0] == "edit" for row in item[2] for _, value in row]
        self.assertTrue({f"xs:dx:{sid}", f"xsa:oxv:{sid}:111", f"xsa:bd:{sid}:111"} <= set(data))
        self.assertFalse(any(value.startswith(("xs:dc:", "xsa:oxc:", "xsa:od:", "xsa:oe:")) for value in data))

    def test_duplicate_media_binding_blocks_trial_removal_and_disable(self):
        setup_server()
        add_main(111)
        svc = FakeService()
        patch_service(svc)
        open_account(FakeCall(111), "test", "t_old", "pw", "9")
        existing = sx.xacc_get("test", 111)
        sid = xp._enc("test")
        self.assertTrue(sx.xacc_add("test", 112, existing.embyid, "other", "", "", existing.ex))
        run(xa.xs_admin_user(None, FakeCall(1, f"xsa:u:{sid}:111")))
        run(xa.xs_admin_disable(None, FakeCall(1, f"xsa:bd:{sid}:111")))
        run(xp.xs_del(None, FakeCall(111, f"xs:d:{sid}")))
        run(xp.xs_del_confirm(None, FakeCall(111, f"xs:dx:{sid}")))
        run(xa.xs_admin_delete_ask(None, FakeCall(1, f"xsa:ox:{sid}:111")))
        run(xa.xs_admin_delete_cb(None, FakeCall(1, f"xsa:oxv:{sid}:111")))
        self.assertFalse(run(xa.remove_xs_account("test", existing, 1))[0])
        self.assertTrue(sx.xacc_update("test", 111, lv="c"))
        run(xa._xs_admin_extend(FakeMsg(1), ["111", "5"], "test"))
        self.assertEqual(sx.xacc_get("test", 111).lv, "c")
        self.assertEqual(svc.policy, [])
        self.assertEqual(svc.deleted, [])
        self.assertEqual(sx.xquota_get("test").used, 1)

    def test_old_confirmation_does_not_delete_new_account(self):
        setup_server()
        add_main(111)
        svc = FakeService()
        patch_service(svc)
        open_account(FakeCall(111), "test", "t_old", "pw", "9")
        sid = xp._enc("test")
        run(xp.xs_del(None, FakeCall(111, f"xs:d:{sid}")))
        run(xa.xs_admin_delete_ask(None, FakeCall(1, f"xsa:ox:{sid}:111")))
        sx.xacc_update("test", 111, embyid="next")
        run(xp.xs_del_confirm(None, FakeCall(111, f"xs:dc:{sid}")))
        run(xa.xs_admin_delete_cb(None, FakeCall(1, f"xsa:oxc:{sid}:111")))
        self.assertEqual(svc.deleted, [])
        self.assertEqual(sx.xacc_get("test", 111).embyid, "next")
        self.assertEqual(sx.xquota_get("test").used, 1)

    def test_failed_panel_refresh_cannot_retarget_old_buttons(self):
        from unittest.mock import AsyncMock, patch
        setup_server()
        add_main(111)
        svc = FakeService()
        patch_service(svc)
        open_account(FakeCall(111), "test", "t_old", "pw", "9")
        sid = xp._enc("test")

        def show():
            run(xp.xs_del(None, FakeCall(111, f"xs:d:{sid}")))
            run(xa.xs_admin_user(None, FakeCall(1, f"xsa:u:{sid}:111")))
            run(xa.xs_admin_delete_ask(None, FakeCall(1, f"xsa:ox:{sid}:111")))

        show()
        sx.xacc_update("test", 111, embyid="next")
        with patch.object(xp, "editMessage", AsyncMock(return_value=None)), \
             patch.object(xa, "editMessage", AsyncMock(return_value="connection error")):
            show()
        run(xa.xs_admin_disable(None, FakeCall(1, f"xsa:od:{sid}:111")))
        run(xa.xs_admin_delete_cb(None, FakeCall(1, f"xsa:oxc:{sid}:111")))
        run(xp.xs_del_confirm(None, FakeCall(111, f"xs:dc:{sid}")))
        self.assertEqual(svc.policy, [])
        self.assertEqual(svc.deleted, [])
        self.assertEqual(sx.xacc_get("test", 111).embyid, "next")

    def test_delme_releases_quota(self):
        setup_server()
        add_main(111)
        svc = FakeService()
        patch_service(svc)
        open_account(FakeCall(111), "test", "t_alice", "pw", "9")
        self.assertEqual(sx.xquota_get("test").used, 1)
        captured.clear()
        run(xp.xs_del(None, FakeCall(111, "xs:d:" + xp._enc("test"))))
        run(xp.xs_del_confirm(None, FakeCall(111, "xs:dc:" + xp._enc("test"))))
        self.assertEqual(svc.deleted, ["ID-t_alice"])
        self.assertIsNone(sx.xacc_get("test", 111))
        self.assertEqual(sx.xquota_get("test").used, 0)
        self.assertEqual(group_notices(), [
            "🗑️ [u](tg://user?id=111) 的「体验服」账号已删除"
            "（用户主动注销），名额已释放。"
        ])
        self.assertNotIn("t_alice", group_notices()[0])


# ---------------- 注册码 ----------------

class CodeTests(unittest.TestCase):
    def test_generated_codes_are_individually_copyable_across_chunks(self):
        setup_server()
        original_ranks = xa.ranks
        xa.ranks = types.SimpleNamespace(logo="T" * 30)
        try:
            self.assertTrue(run(xa._emit_codes(FakeMsg(1), "test", 50, 7, "reg")))
        finally:
            xa.ranks = original_ranks
        replies = [item[1] for item in captured if item[0] == "reply"]
        self.assertGreater(len(replies), 1)
        self.assertIn("体验服 开号资格码 · 50 张 × 7 天", replies[0])
        rows, total = sx.xcode_list("test", "reg", False, 0, 50)
        self.assertEqual(total, 50)
        self.assertTrue(all(len(row.code) <= sx.XserverCode.code.type.length for row in rows))
        code_lines = [line for reply in replies for line in reply.splitlines()
                      if "-XREG_" in line]
        self.assertEqual(set(code_lines), {f"`{row.code}`" for row in rows})
        self.assertTrue(all(len(reply) <= 1800 for reply in replies))

    def test_long_server_id_keeps_full_binding_and_random_suffix(self):
        xc = setup_server()
        xc.id = "s" * 50
        original_ranks = xa.ranks
        xa.ranks = types.SimpleNamespace(logo="SAKURA")
        try:
            run(xa._emit_codes(FakeMsg(1), xc.id, 1, 7, "renew"))
        finally:
            xa.ranks = original_ranks
        rows, total = sx.xcode_list(xc.id, "renew", False, 0, 1)
        self.assertEqual(total, 1)
        code = rows[0].code
        self.assertEqual(len(code), 50)
        self.assertRegex(code, r"^S-s+-XRNV_[a-zA-Z0-9]{10}$")
        self.assertEqual(sx.xcode_redeem(code, 444)[1:3], (xc.id, 7))
        self.assertEqual(sx.xacc_get(xc.id, 444).us, 7)

    def test_is_xserver_code(self):
        self.assertTrue(xcode.is_xserver_code("T-test-XREG_abc"))
        self.assertTrue(xcode.is_xserver_code("T-test-XRNV_abc"))
        self.assertFalse(xcode.is_xserver_code("T-1-Register_xyz"))
        self.assertFalse(xcode.is_xserver_code(""))

    def test_redeem_unknown_code_intercepted(self):
        setup_server()
        add_main(333)
        handled = run(xcode.xs_redeem_code(FakeMsg(333), "T-test-XREG_nosuch"))
        self.assertTrue(handled)
        self.assertTrue(any("无效" in str(c) for c in captured))

    def test_reg_code_flow_grant_then_open(self):
        setup_server()
        xc = NS["cfg"].xservers[0]
        xc.channels.main_user = False   # 模拟纯资格用户
        xc.channels.points = True       # 积分通道开启时，资格仍优先且不扣币
        add_main(444, name="frank", embyid=None, lv="d")
        balance_before = se.sql_get_emby(444).iv
        self.assertTrue(sx.xcode_add(["T-test-XREG_good"], "test", 1, 30, "reg"))
        handled = run(xcode.xs_redeem_code(FakeMsg(444), "T-test-XREG_good"))
        self.assertTrue(handled)
        a = sx.xacc_get("test", 444)
        self.assertIsNotNone(a)
        self.assertEqual(int(a.us), 30)
        self.assertIsNone(a.embyid)

        # 二次兑换同码 → 已被使用
        handled2 = run(xcode.xs_redeem_code(FakeMsg(999), "T-test-XREG_good"))
        self.assertTrue(handled2)
        self.assertTrue(any("已被使用" in str(c) for c in captured))

        # 资格开号：有效期=30 天，资格清零
        svc = FakeService()
        patch_service(svc)
        ok, out = open_account(FakeCall(444), "test", "t_f", None, "1", copied=False)
        self.assertTrue(ok, out)
        self.assertEqual(svc.calls[0][2], 30)
        self.assertIn("已使用 `30 天` 开号资格", out)
        a2 = sx.xacc_get("test", 444)
        self.assertEqual(int(a2.us), 0)
        self.assertIsNotNone(a2.embyid)
        self.assertEqual(se.sql_get_emby(444).iv, balance_before)

    def test_code_list_filters_kind_status_and_pages(self):
        setup_server()
        reg_codes = [f"T-test-XREG_{i:02d}" for i in range(12)]
        self.assertTrue(sx.xcode_add(reg_codes, "test", 1, 30, "reg"))
        self.assertTrue(sx.xcode_add(["T-test-XRNV_only"], "test", 1, 7, "renew"))
        self.assertTrue(sx.xcode_redeem(reg_codes[0], 7001)[0])
        self.assertTrue(sx.xcode_redeem(reg_codes[1], 7002)[0])

        unused, unused_total = sx.xcode_list("test", "reg", False, 0, 5)
        unused_page_2, _ = sx.xcode_list("test", "reg", False, 1, 5)
        used, used_total = sx.xcode_list("test", "reg", True, 0, 10)
        renew, renew_total = sx.xcode_list("test", "renew", False, 0, 10)

        self.assertEqual((unused_total, len(unused), len(unused_page_2)), (10, 5, 5))
        self.assertTrue(all(row.kind == "reg" and row.used is None for row in unused))
        self.assertEqual((used_total, {row.used for row in used}), (2, {7001, 7002}))
        self.assertEqual((renew_total, [row.code for row in renew]),
                         (1, ["T-test-XRNV_only"]))

    def test_code_list_filters_days_before_counting_and_paging(self):
        setup_server()
        weekly = [f"T-test-XREG_week_{i:02d}" for i in range(12)]
        sx.xcode_add(weekly, "test", 1, 7, "reg")
        sx.xcode_add(["T-test-XREG_month"], "test", 1, 30, "reg")
        sx.xcode_add(["T-test-XRNV_other_kind"], "test", 1, 90, "renew")
        sx.xcode_add(["T-other-XREG_other_server"], "other", 1, 180, "reg")
        sx.xcode_redeem(weekly[0], 7001)

        rows, total = sx.xcode_list("test", "reg", False, 1, 10, days=7)
        self.assertEqual((total, len(rows)), (11, 1))
        self.assertTrue(all(row.us == 7 and row.used is None for row in rows))
        self.assertEqual(sx.xcode_days_of("test", "reg", False), [7, 30])
        self.assertEqual(sx.xcode_days_of("test", "reg", True), [7])
        self.assertEqual(sx.xcode_list("test", "reg", None, days=7)[1], 12)
        self.assertEqual(sx.xcode_list("test", "reg", None)[1], 13)
        self.assertEqual(sx.xcode_list("test", "reg", False, days=90), ([], 0))

    def test_reg_code_is_limited_to_one_per_user_and_server(self):
        setup_server()
        add_main(668, name="single-reg", embyid=None, lv="d")
        codes = ["T-test-XREG_first", "T-test-XREG_second"]
        self.assertTrue(sx.xcode_add(codes, "test", 1, 10, "reg"))

        self.assertTrue(run(xcode.xs_redeem_code(FakeMsg(668), codes[0])))
        self.assertTrue(sx.xacc_delete("test", 668))  # 资格行消失后历史限制仍需生效
        captured.clear()
        self.assertTrue(run(xcode.xs_redeem_code(FakeMsg(668), codes[1])))

        self.assertIsNone(sx.xacc_get("test", 668))
        self.assertEqual(sx.xcode_get(codes[0]).used, 668)
        self.assertIsNone(sx.xcode_get(codes[1]).used)
        self.assertTrue(any("每个用户在每个体验服仅限使用一张" in str(item)
                            for item in captured))

    def test_reg_code_limit_is_scoped_per_server(self):
        setup_server()
        add_main(669, name="multi-server", embyid=None, lv="d")
        code_a = "T-test-XREG_server_a"
        code_b = "T-test2-XREG_server_b"
        self.assertTrue(sx.xcode_add([code_a], "test", 1, 5, "reg"))
        self.assertTrue(sx.xcode_add([code_b], "test2", 1, 8, "reg"))

        self.assertTrue(run(xcode.xs_redeem_code(FakeMsg(669), code_a)))
        self.assertTrue(run(xcode.xs_redeem_code(FakeMsg(669), code_b)))

        self.assertEqual(int(sx.xacc_get("test", 669).us), 5)
        self.assertEqual(int(sx.xacc_get("test2", 669).us), 8)

    def test_concurrent_reg_code_redemption_only_consumes_one(self):
        setup_server()
        add_main(670, name="concurrent-reg", embyid=None, lv="d")
        codes = ["T-test-XREG_race_a", "T-test-XREG_race_b"]
        self.assertTrue(sx.xcode_add(codes, "test", 1, 9, "reg"))

        async def redeem_both():
            return await asyncio.gather(
                xcode.xs_redeem_code(FakeMsg(670), codes[0]),
                xcode.xs_redeem_code(FakeMsg(670), codes[1]),
            )

        self.assertEqual(run(redeem_both()), [True, True])
        used = [sx.xcode_get(code).used for code in codes]
        self.assertEqual(used.count(670), 1)
        self.assertEqual(used.count(None), 1)
        self.assertEqual(int(sx.xacc_get("test", 670).us), 9)

    def test_renew_code_extends_existing(self):
        setup_server()
        add_main(555, name="grace")
        patch_service(FakeService())
        open_account(FakeCall(555), "test", "t_grace", "pw", "9")
        before = sx.xacc_get("test", 555).ex
        sx.xcode_add(["T-test-XRNV_rn"], "test", 1, 10, "renew")
        run(xcode.xs_redeem_code(FakeMsg(555), "T-test-XRNV_rn"))
        after = sx.xacc_get("test", 555).ex
        self.assertTrue(after > before + timedelta(days=9))

    def test_renew_code_without_account_converts(self):
        setup_server()
        add_main(666, name="henry", embyid=None, lv="d")
        sx.xcode_add(["T-test-XRNV_cv"], "test", 1, 7, "renew")
        run(xcode.xs_redeem_code(FakeMsg(666), "T-test-XRNV_cv"))
        a = sx.xacc_get("test", 666)
        self.assertIsNotNone(a)
        self.assertEqual(int(a.us), 7)  # 转为资格，码不浪费

    def test_renew_codes_can_be_used_multiple_times(self):
        setup_server()
        add_main(671, name="multi-renew", embyid=None, lv="d")
        codes = ["T-test-XRNV_first", "T-test-XRNV_second"]
        self.assertTrue(sx.xcode_add(codes, "test", 1, 6, "renew"))

        self.assertTrue(run(xcode.xs_redeem_code(FakeMsg(671), codes[0])))
        self.assertTrue(run(xcode.xs_redeem_code(FakeMsg(671), codes[1])))

        self.assertEqual(int(sx.xacc_get("test", 671).us), 12)
        self.assertTrue(all(sx.xcode_get(code).used == 671 for code in codes))

    def test_disconnect_after_claim_cannot_consume_code_without_credit(self):
        from sqlalchemy import event
        for kind, marker in (("reg", "XREG"), ("renew", "XRNV")):
            with self.subTest(kind=kind):
                setup_server()
                add_main(672, embyid=None, lv="d")
                code = f"T-test-{marker}_offline"
                self.assertTrue(sx.xcode_add([code], "test", 1, 7, kind))
                engine = sx.Session.kw["bind"]
                claimed = False

                def disconnect(conn, cursor, statement, *args):
                    nonlocal claimed
                    if claimed:
                        raise ConnectionError
                    if statement.startswith("UPDATE xserver_code"):
                        claimed = True

                event.listen(engine, "before_cursor_execute", disconnect)
                try:
                    self.assertTrue(run(xcode.xs_redeem_code(FakeMsg(672), code)))
                finally:
                    event.remove(engine, "before_cursor_execute", disconnect)
                self.assertTrue(claimed)
                self.assertIsNone(sx.xcode_get(code).used)
                self.assertIsNone(sx.xacc_get("test", 672))
                self.assertTrue(run(xcode.xs_redeem_code(FakeMsg(672), code)))
                self.assertEqual(sx.xacc_get("test", 672).us, 7)

    def test_credit_failure_restores_code(self):
        setup_server()
        add_main(667, name="ida", embyid=None, lv="d")
        code = "T-test-XREG_restore"
        sx.xcode_add([code], "test", 1, 7, "reg")
        from unittest.mock import patch
        with patch.object(sx, "xs_grant_in_session", side_effect=ConnectionError):
            handled = run(xcode.xs_redeem_code(FakeMsg(667), code))

        self.assertTrue(handled)
        self.assertIsNone(sx.xcode_get(code).used)
        self.assertTrue(any("注册码未消耗" in str(item) for item in captured))
        captured.clear()
        self.assertTrue(run(xcode.xs_redeem_code(FakeMsg(667), code)))
        self.assertEqual(sx.xcode_get(code).used, 667)
        self.assertEqual(int(sx.xacc_get("test", 667).us), 7)


# ---------------- 管理面板入口 ----------------

class AdminPanelEntryTests(unittest.TestCase):
    def test_setting_update_does_not_log_entered_value(self):
        from unittest.mock import AsyncMock, patch
        for field in ("api", "url", "line"):
            with self.subTest(field=field):
                setup_server()
                sample = "https://example.invalid/private-marker"
                with patch.object(xa, "ask_return", AsyncMock(return_value=types.SimpleNamespace(text=sample))), \
                        patch.object(xa, "LOGGER") as logger, patch.object(xa, "get_service"):
                    run(xa.xs_edit_field(None, FakeCall(1, f"xsa:cf:{xa._enc('test')}:{field}")))
                self.assertTrue(logger.info.called)
                self.assertFalse(any("private-marker" in str(c) for c in logger.mock_calls))

    def test_name_prefix_validator_allows_default_and_enforces_length(self):
        validator = xa._SET_HINTS["name_prefix"][2]

        self.assertTrue(validator("t_"))
        self.assertIn("8字符", validator("123456789"))

    def test_command_sends_panel_before_deleting_request(self):
        setup_server()
        msg = FakeMsg(1, "/xspanel", "admin")

        run(xa.xs_admin_cmd(None, msg))

        self.assertEqual(captured[0][0], "send")
        self.assertIn("体验服 · 管理", captured[0][1])
        self.assertEqual(captured[-1], ("delete",))
        self.assertFalse(any(item[0] == "edit" for item in captured))

    def test_code_manager_filters_used_and_unused(self):
        setup_server()
        codes = ["T-test-XREG_unused", "T-test-XREG_used"]
        self.assertTrue(sx.xcode_add(codes, "test", 1, 30, "reg"))
        self.assertTrue(sx.xcode_redeem(codes[1], 8001)[0])
        sid_hex = xp._enc("test")

        run(xa.xs_admin_code_list(
            None, FakeCall(1, f"xsa:cl:{sid_hex}:reg:unused:0")))

        unused_view = next(item for item in reversed(captured) if item[0] == "edit")
        self.assertIn("体验服 · 开号码", unused_view[1])
        self.assertIn(codes[0], unused_view[1])
        self.assertNotIn(codes[1], unused_view[1])
        buttons = [button for row in unused_view[2] for button in row]
        self.assertIn(("已使用", f"xsa:cl:{sid_hex}:reg:used:0:all"), buttons)
        self.assertIn(("➕ 生成开号码", f"xsa:cr:{sid_hex}"), buttons)

        captured.clear()
        run(xa.xs_admin_code_list(
            None, FakeCall(1, f"xsa:cl:{sid_hex}:reg:used:0")))

        used_view = next(item for item in reversed(captured) if item[0] == "edit")
        self.assertIn(codes[1], used_view[1])
        self.assertNotIn(codes[0], used_view[1])
        self.assertIn("tg://user?id=8001", used_view[1])

    def test_code_manager_groups_days_and_preserves_filter_on_navigation(self):
        setup_server()
        weekly = [f"T-test-XREG_week_{i:02d}" for i in range(12)]
        sx.xcode_add(weekly, "test", 1, 7, "reg")
        sx.xcode_add(["T-test-XREG_month"], "test", 1, 30, "reg")
        sx.xcode_redeem(weekly[0], 8001)
        sid_hex = xp._enc("test")

        # 旧按钮默认全部天数，每个天数组只显示一次标题。
        run(xa.xs_admin_code_list(None, FakeCall(1, f"xsa:cl:{sid_hex}:reg:unused:0")))
        view = next(item for item in reversed(captured) if item[0] == "edit")
        self.assertIn("全部天数", view[1])
        self.assertEqual(view[1].count("**7 天**"), 1)
        self.assertNotIn("\n   7 天", view[1])
        buttons = [button for row in view[2] for button in row]
        self.assertIn(("30 天", f"xsa:cl:{sid_hex}:reg:unused:0:30"), buttons)

        run(xa.xs_admin_code_list(None, FakeCall(1, f"xsa:cl:{sid_hex}:reg:unused:0:7")))
        view = next(item for item in reversed(captured) if item[0] == "edit")
        self.assertIn("有效期 | 7 天", view[1])
        self.assertIn("共 11 张", view[1])
        self.assertNotIn("**7 天**", view[1])
        self.assertNotIn("XREG_month", view[1])
        buttons = [button for row in view[2] for button in row]
        self.assertIn(("➡️", f"xsa:cl:{sid_hex}:reg:unused:1:7"), buttons)
        self.assertIn(("已使用", f"xsa:cl:{sid_hex}:reg:used:0:7"), buttons)
        self.assertIn(("续期码", f"xsa:cl:{sid_hex}:renew:unused:0:7"), buttons)
        self.assertIn(("全部天数", f"xsa:cl:{sid_hex}:reg:unused:0:all"), buttons)

        run(xa.xs_admin_code_list(None, FakeCall(1, f"xsa:cl:{sid_hex}:reg:unused:1:7")))
        view = next(item for item in reversed(captured) if item[0] == "edit")
        self.assertIn("第 2/2 页", view[1])
        self.assertEqual(view[1].count("-XREG_"), 1)

        run(xa.xs_admin_code_list(None, FakeCall(1, f"xsa:cl:{sid_hex}:reg:all:0:all")))
        view = next(item for item in reversed(captured) if item[0] == "edit")
        self.assertIn("共 13 张", view[1])
        self.assertIn("· 已使用", view[1])
        self.assertIn("· 未使用", view[1])
        self.assertIn("tg://user?id=8001", view[1])

        run(xa.xs_admin_code_list(None, FakeCall(1, f"xsa:cl:{sid_hex}:reg:used:9:30")))
        view = next(item for item in reversed(captured) if item[0] == "edit")
        self.assertIn("共 0 张 · 第 1/1 页", view[1])
        self.assertIn("暂无符合条件", view[1])

    def test_grant_command_replies_before_deleting_request(self):
        setup_server()
        add_main(2001, name="grant-user", embyid=None, lv="d")
        msg = FakeMsg(1, "/xsgr 2001 7", "admin")

        run(xa.xs_admin_grant(None, msg))

        self.assertEqual(int(sx.xacc_get("test", 2001).us), 7)
        self.assertEqual(captured[0][0], "send")
        self.assertEqual(captured[-1], ("delete",))

    def test_remove_aborts_without_remote_service(self):
        setup_server()
        add_main(2002, name="remove-user")
        svc = FakeService()
        patch_service(svc)
        open_account(FakeCall(2002), "test", "t_remove", "pw", "9")
        xa.get_service = lambda sid: None
        msg = FakeMsg(1, "/xsrm 2002", "admin")

        run(xa.xs_admin_remove(None, msg))

        self.assertIsNotNone(sx.xacc_get("test", 2002))
        self.assertEqual(sx.xquota_get("test").used, 1)
        self.assertEqual(svc.deleted, [])
        self.assertTrue(any("避免遗留远端账号" in str(item) for item in captured))

    def test_remove_command_sends_sanitized_group_notice(self):
        setup_server()
        add_main(2004, name="remove-success")
        svc = FakeService()
        patch_service(svc)
        open_account(FakeCall(2004), "test", "t_remove_success", "pw", "9")
        captured.clear()

        run(xa.xs_admin_remove(None, FakeMsg(1, "/xsrm 2004", "admin")))

        self.assertEqual(svc.deleted, ["ID-t_remove_success"])
        self.assertEqual(group_notices(), [
            "🗑️ [User2004](tg://user?id=2004) 的「体验服」账号已删除"
            "（管理员删除），名额已释放。"
        ])
        self.assertNotIn("t_remove_success", group_notices()[0])

    def test_policy_button_requires_original_binding(self):
        setup_server()
        add_main(2005)
        svc = FakeService()
        patch_service(svc)
        open_account(FakeCall(2005), "test", "t_one", None, "1")
        sid_hex = xp._enc("test")
        run(xa.xs_admin_user(None, FakeCall(1, f"xsa:u:{sid_hex}:2005")))
        sx.xacc_update("test", 2005, embyid="next")
        run(xa.xs_admin_disable(None, FakeCall(1, f"xsa:bd:{sid_hex}:2005")))
        self.assertFalse(svc.policy)
        self.assertEqual(sx.xacc_get("test", 2005).lv, "b")

    def test_repeated_policy_click_updates_once(self):
        setup_server()
        add_main(2006)
        svc = FakeService()
        patch_service(svc)
        open_account(FakeCall(2006), "test", "t_one", None, "1")
        sid_hex = xp._enc("test")
        run(xa.xs_admin_user(None, FakeCall(1, f"xsa:u:{sid_hex}:2006")))
        for action, handler in [("od", xa.xs_admin_disable), ("oe", xa.xs_admin_enable)]:
            for _ in range(2):
                run(handler(None, FakeCall(1, f"xsa:{action}:{sid_hex}:2006")))
        self.assertEqual(svc.policy, [("ID-t_one", True), ("ID-t_one", False)])
        self.assertEqual(sx.xacc_get("test", 2006).lv, "b")

    def test_panel_delete_requires_confirmation(self):
        setup_server()
        add_main(2003, name="delete-user")
        svc = FakeService()
        patch_service(svc)
        open_account(FakeCall(2003), "test", "t_delete", "pw", "9")
        sid_hex = xp._enc("test")

        run(xa.xs_admin_delete_ask(None, FakeCall(1, f"xsa:ox:{sid_hex}:2003")))

        self.assertIsNotNone(sx.xacc_get("test", 2003))
        self.assertEqual(svc.deleted, [])
        self.assertTrue(any("确认删除体验服账号" in str(item) for item in captured))

        captured.clear()
        run(xa.xs_admin_delete_cb(None, FakeCall(1, f"xsa:oxv:{sid_hex}:2003")))

        self.assertIsNone(sx.xacc_get("test", 2003))
        self.assertEqual(svc.deleted, ["ID-t_delete"])
        self.assertEqual(sx.xquota_get("test").used, 0)
        self.assertEqual(group_notices(), [
            "🗑️ [User2003](tg://user?id=2003) 的「体验服」账号已删除"
            "（管理员删除），名额已释放。"
        ])
        self.assertNotIn("t_delete", group_notices()[0])


# ---------------- 到期任务 ----------------

class DeletionNoticeTests(unittest.TestCase):
    def test_name_lookup_failure_still_sends_notice(self):
        xc = setup_server()
        async def unavailable(tg):
            raise RuntimeError("peer unavailable")
        NS["bot_stub"].bot.get_users = unavailable
        run(xs.notify_xserver_deleted(xc, 123, "到期自动删除"))
        self.assertEqual(group_notices(), [
            "🗑️ [123](tg://user?id=123) 的「体验服」账号已删除"
            "（到期自动删除），名额已释放。"
        ])


class ExpiryTests(unittest.TestCase):
    def test_expired_deleted_quota_released(self):
        setup_server()
        add_main(777, name="ivy")
        svc = FakeService()
        patch_service(svc)
        open_account(FakeCall(777), "test", "t_ivy", "pw", "9")
        self.assertEqual(sx.xquota_get("test").used, 1)
        sx.xacc_update("test", 777, ex=datetime.now() - timedelta(minutes=1))
        captured.clear()
        run(xserver_ex.check_xserver_expired())
        self.assertEqual(svc.deleted, ["ID-t_ivy"])
        self.assertIsNone(sx.xacc_get("test", 777))
        self.assertEqual(sx.xquota_get("test").used, 0)
        self.assertEqual(group_notices(), [
            "🗑️ [User777](tg://user?id=777) 的「体验服」账号已删除"
            "（到期自动删除），名额已释放。"
        ])
        self.assertNotIn("t_ivy", group_notices()[0])

    def test_grant_pending_row_not_touched(self):
        """仅有资格（embyid None, ex None）的行不受到期任务影响、不回收名额"""
        setup_server()
        add_main(888, name="jack", embyid=None, lv="d")
        sx.xacc_grant("test", 888, 15)
        run(xserver_ex.check_xserver_expired())
        a = sx.xacc_get("test", 888)
        self.assertIsNotNone(a)
        self.assertEqual(int(a.us), 15)

    def test_half_broken_cleaned(self):
        """embyid 有但 ex 为空的半成品 → 删除"""
        setup_server()
        add_main(900, name="kim")
        svc = FakeService()
        patch_service(svc)
        sx.xacc_add("test", 900, "ID-ghost", "t_kim", "p", "1", None)
        run(xserver_ex.check_xserver_expired())
        self.assertIn("ID-ghost", svc.deleted)
        self.assertIsNone(sx.xacc_get("test", 900))


# ---------------- 复开限制（防脚本蹲坑） ----------------

class ReopenTests(unittest.TestCase):
    def _open_then_expire(self, tg, name):
        add_main(tg, name=name, iv=250, embyid=None, lv='d')  # open 池用户，积分通道
        svc = FakeService()
        patch_service(svc)
        ok, out = open_account(FakeCall(tg), "test", f"t_{name}", None, "1", copied=False)
        self.assertTrue(ok, out)
        # 到期删除：名额回收，历史保留
        sx.xacc_update("test", tg, ex=datetime.now() - timedelta(minutes=1))
        run(xserver_ex.check_xserver_expired())
        self.assertEqual(sx.xquota_get("test").used_open, 0)  # 坑已回
        self.assertTrue(sx.xhist_has_opened("test", tg))
        return svc

    def test_reopen_blocked_when_disabled(self):
        setup_server(allow_reopen=False)
        self._open_then_expire(1001, "eve")
        # 回收的名额不能被他再抢回去
        ok, out = open_account(FakeCall(1001), "test", "t_eve2", None, "1", copied=False)
        self.assertFalse(ok)
        self.assertIn("只限体验一次", out)
        self.assertEqual(sx.xquota_get("test").used_open, 0)

    def test_reopen_allowed_when_enabled(self):
        setup_server(allow_reopen=True)
        self._open_then_expire(1002, "frank")
        ok, out = open_account(FakeCall(1002), "test", "t_frank2", None, "1", copied=False)
        self.assertTrue(ok, out)
        self.assertEqual(sx.xquota_get("test").used_open, 1)
        self.assertIsNotNone(sx.xacc_get("test", 1002))

    def test_grant_does_not_bypass_once_limit(self):
        """服务器设了「每人一次」：开过号的人即使持有资格（兑换 / 发放 / 购买）也不能再开，资格保留不消耗"""
        setup_server(allow_reopen=False)
        self._open_then_expire(1003, "grace")
        sx.xacc_grant("test", 1003, 7)
        ok, out = open_account(FakeCall(1003), "test", "t_grace2", None, "1", copied=False)
        self.assertFalse(ok)
        self.assertIn("只限体验一次", out)
        a = sx.xacc_get("test", 1003)
        self.assertIsNone(a.embyid)
        self.assertEqual(int(a.us), 7)
        self.assertEqual(sx.xquota_get("test").used_open, 0)

    def test_grant_reopens_when_reopen_allowed(self):
        """没设「每人一次」的服：持资格照常再开，有效期=资格天数"""
        setup_server(allow_reopen=True)
        svc = self._open_then_expire(1004, "henry")
        sx.xacc_grant("test", 1004, 7)
        ok, out = open_account(FakeCall(1004), "test", "t_henry2", None, "1", copied=False)
        self.assertTrue(ok, out)
        self.assertEqual(svc.calls[-1][2], 7)
        self.assertEqual(int(sx.xacc_get("test", 1004).us), 0)

    def test_main_user_with_grant_uses_grant_days(self):
        """主服用户持有资格时优先用资格（以前会先命中免费通道，拿默认天数并清零资格）"""
        setup_server(allow_reopen=False)
        add_main(1005, name="ivy", embyid="MID-1005")
        sx.xacc_grant("test", 1005, 45)
        svc = FakeService()
        patch_service(svc)
        ok, out = open_account(FakeCall(1005), "test", "t_ivy", None, "1", copied=False)
        self.assertTrue(ok, out)
        self.assertEqual(svc.calls[-1][2], 45)
        self.assertIn("已使用 `45 天` 开号资格", out)
        a = sx.xacc_get("test", 1005)
        self.assertEqual((int(a.us), a.pool), (0, "main"))

    def test_history_survives_cascade_and_expiry(self):
        """级联/到期删除都不抹历史：一人一次的原则跨通道成立"""
        setup_server(allow_reopen=False, total=5, open_total=5)
        add_main(1300, name="nick")
        svc = FakeService()
        patch_service(svc)
        ok, _ = open_account(FakeCall(1300), "test", "t_nick", "pw", "9")
        self.assertTrue(ok)
        # 主服被删 → 级联
        se.sql_update_emby(se.Emby.tg == 1300, embyid=None, name=None, lv='d')
        run(xserver_ex.check_xserver_expired())
        self.assertTrue(sx.xhist_has_opened("test", 1300))
        ok2, out2 = open_account(FakeCall(1300), "test", "t_nick2", "pw", "9")
        self.assertFalse(ok2)
        self.assertIn("只限体验一次", out2)

    def test_history_marks_count_and_first(self):
        setup_server(allow_reopen=True)
        add_main(1004, name="iris", iv=250, embyid=None, lv='d')
        patch_service(FakeService())
        open_account(FakeCall(1004), "test", "t_iris", None, "1", copied=False)
        run(xp.xs_del(None, FakeCall(1004, "xs:d:" + xp._enc("test"))))
        run(xp.xs_del_confirm(None, FakeCall(1004, "xs:dx:" + xp._enc("test"))))
        open_account(FakeCall(1004), "test", "t_iris2", None, "1", copied=False)
        with sx.Session() as s:
            h = s.query(sx.XserverHistory).filter_by(server_id="test", tg=1004).first()
        self.assertEqual(h.open_count, 2)
        self.assertIsNotNone(h.first_cr)
        self.assertTrue(h.last_cr >= h.first_cr)


# ---------------- 主服软级联 ----------------

class CascadeTests(unittest.TestCase):
    def _open_main_pool(self, tg=1101, name="leo"):
        setup_server(total=3, open_total=3)
        add_main(tg, name=name, pwd="pw123", pwd2="9999")
        svc = FakeService()
        patch_service(svc)
        ok, out = open_account(FakeCall(tg), "test", f"t_{name}", "pw123", "9999")
        self.assertTrue(ok, out)
        return svc, tg

    def test_main_deleted_cascades_purge(self):
        svc, tg = self._open_main_pool()
        se.sql_update_emby(se.Emby.tg == tg, embyid=None, name=None, pwd=None,
                           pwd2=None, lv='d', cr=None, ex=None)   # 模拟 delme/rmemby 清空
        captured.clear()
        run(xserver_ex.check_xserver_expired())
        self.assertEqual(svc.deleted, [f"ID-t_leo"])
        self.assertIsNone(sx.xacc_get("test", tg))
        q = sx.xquota_get("test")
        self.assertEqual((q.used, q.used_open), (0, 0))  # main 池名额退回
        self.assertEqual(group_notices(), [
            f"🗑️ [User{tg}](tg://user?id={tg}) 的「体验服」账号已删除"
            "（主服账号清理后同步删除），名额已释放。"
        ])
        self.assertNotIn("t_leo", group_notices()[0])

    def test_main_banned_cascades_disable_only(self):
        svc, tg = self._open_main_pool(1102, "monk")
        se.sql_update_emby(se.Emby.tg == tg, lv='c')            # 模拟 check_ex 封印
        run(xserver_ex.check_xserver_expired())
        a = sx.xacc_get("test", tg)
        self.assertEqual(a.lv, 'c')                             # 体验号封印但保留
        self.assertEqual(svc.deleted, [])                       # 未删号
        self.assertEqual(sx.xquota_get("test").used, 1)         # 名额不退
        self.assertIn((f"ID-t_monk", True), svc.policy)         # disable=True
        # 重复跑幂等：已是 c 不再触发策略调用
        n = len(svc.policy)
        run(xserver_ex.check_xserver_expired())
        self.assertEqual(len(svc.policy), n)

    def test_main_healthy_untouched(self):
        svc, tg = self._open_main_pool(1103, "nora")
        run(xserver_ex.check_xserver_expired())
        self.assertEqual(svc.deleted, [])
        a = sx.xacc_get("test", tg)
        self.assertEqual(a.lv, 'b')
        self.assertEqual(sx.xquota_get("test").used, 1)

    def test_open_pool_immune(self):
        """open 池用户：主服无号是常态，绝不被级联误伤"""
        setup_server(total=3, open_total=3)
        add_main(1104, name="paul", iv=250, embyid=None, lv='d')
        svc = FakeService()
        patch_service(svc)
        ok, out = open_account(FakeCall(1104), "test", "t_paul", None, "1", copied=False)
        self.assertTrue(ok, out)
        run(xserver_ex.check_xserver_expired())
        self.assertEqual(svc.deleted, [])
        self.assertEqual(sx.xquota_get("test").used_open, 1)

    def test_grant_pending_row_immune(self):
        setup_server()
        add_main(1105, name="quinn", embyid=None, lv='d')
        sx.xacc_grant("test", 1105, 10)   # 资格行，无 embyid
        patch_service(FakeService())
        run(xserver_ex.check_xserver_expired())
        a = sx.xacc_get("test", 1105)
        self.assertIsNotNone(a)
        self.assertEqual(int(a.us), 10)

    def test_remote_delete_failure_keeps_row(self):
        svc, tg = self._open_main_pool(1106, "rita")

        async def fail_delete(eid):
            return False

        async def alive_user(eid):
            return True, {"Id": eid}       # 远端还在 → 不是 404

        svc.x_delete = fail_delete
        svc.user = alive_user
        se.sql_update_emby(se.Emby.tg == tg, embyid=None, lv='d')
        captured.clear()
        run(xserver_ex.check_xserver_expired())
        self.assertIsNotNone(sx.xacc_get("test", tg))           # 保留待下轮重试
        self.assertEqual(sx.xquota_get("test").used, 1)         # 名额未退
        self.assertEqual(group_notices(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
