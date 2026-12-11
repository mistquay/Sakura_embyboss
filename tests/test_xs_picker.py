"""
体验服管理命令选服务器：写了 server_id 照旧；没写且多台启用时弹按钮按名称选（不再默默落到第一台）；
按钮只认发命令的管理员、10 分钟有效、可取消。注册码页多了「生成续期码」按钮。
"""
import sys
import types
from types import SimpleNamespace

import pytest

import bot
from bot.func_helper import xs_picker
from bot.schemas.schemas import Xserver
from conftest import run


def xs(*items):
    return [Xserver(id=sid, name=name, url="http://t:8096", api="K", enable=enable) for sid, name, enable in items]


def test_split_and_need_pick():
    known = ["hk", "jp"]
    assert xs_picker.split_sid_tail(["alice", "hk"], known) == (["alice"], "hk")
    assert xs_picker.split_sid_tail(["alice"], known) == (["alice"], None)
    assert xs_picker.split_sid_tail(["123", "30"], known) == (["123", "30"], None)
    assert xs_picker.need_pick(None, ["hk", "jp"]) and not xs_picker.need_pick(None, ["hk"])
    assert not xs_picker.need_pick("hk", ["hk", "jp"])
    assert xs_picker.labels(xs(("a", "体验服", True), ("b", "体验服", True), ("c", "日本", True))) == \
        ["体验服（a）", "体验服（b）", "日本"]


def test_put_take_rules():
    token = xs_picker.put(9, ["a", "b"], "payload", now=100.0)
    assert xs_picker.take(token, 10, "0", now=101.0) is None  # 别的管理员
    assert xs_picker.take(token, 9, "5", now=101.0) is None  # 序号不对
    assert xs_picker.take(token, 9, "1", now=101.0) == ("payload", "b")
    assert xs_picker.take(token, 9, "1", now=101.0) is None  # 只能用一次
    token = xs_picker.put(9, ["a", "b"], "p2", now=100.0)
    assert xs_picker.take(token, 9, "x", now=101.0) == ("p2", None)  # 取消
    token = xs_picker.put(9, ["a"], "p3", now=100.0)
    assert xs_picker.take(token, 9, "0", now=100.0 + xs_picker.PICK_TTL + 1) is None  # 过期


@pytest.fixture
def xa(monkeypatch):
    """导入 xserver_admin（把它依赖的重模块换成桩）。"""
    utils = types.ModuleType("bot.func_helper.utils")

    async def pwd_create(n):
        return "x" * n

    utils.pwd_create = pwd_create
    utils.split_long_message = lambda text, max_length=1800: [text]
    xsrv = types.ModuleType("bot.func_helper.xserver")
    xsrv.enabled_servers = lambda: [x for x in (bot.config.xservers or []) if x.enable]
    xsrv.get_service = lambda sid: None

    async def notify(*a, **k):
        return None

    xsrv.notify_xserver_opened = xsrv.notify_xserver_deleted = notify
    monkeypatch.setitem(sys.modules, "bot.func_helper.utils", utils)
    monkeypatch.setitem(sys.modules, "bot.func_helper.xserver", xsrv)
    monkeypatch.setattr(bot, "sakura_b", "花币", raising=False)
    monkeypatch.setattr(bot, "ranks", SimpleNamespace(logo="SAKURA"), raising=False)
    for name in ("bot.modules.panel.xserver_admin", "bot.modules.panel.xserver_panel"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    from bot.modules.panel import xserver_admin
    sent = []

    async def fake_send(msg, text, buttons=None, *a, **k):
        sent.append((text, buttons))
        return True

    async def fake_answer(call, text, show_alert=False):
        sent.append(("answer", text))
        return True

    async def fake_delete(m, timer=None):
        return True

    monkeypatch.setattr(xserver_admin, "sendMessage", fake_send)
    monkeypatch.setattr(xserver_admin, "callAnswer", fake_answer)
    monkeypatch.setattr(xserver_admin, "deleteMessage", fake_delete)
    xserver_admin.sent = sent
    yield xserver_admin
    for name in ("bot.modules.panel.xserver_admin", "bot.modules.panel.xserver_panel"):
        sys.modules.pop(name, None)


def _msg(*command, uid=9):
    return SimpleNamespace(command=list(command), from_user=SimpleNamespace(id=uid))


def _call(data, uid=9):
    async def delete():
        return True
    return SimpleNamespace(data=data, from_user=SimpleNamespace(id=uid), message=SimpleNamespace(delete=delete))


def test_command_without_sid_asks_when_many_servers(xa, monkeypatch):
    monkeypatch.setattr(xa, "config", SimpleNamespace(xservers=xs(("hk", "香港", True), ("jp", "日本", True),
                                                                   ("off", "停用", False))))
    monkeypatch.setattr(bot, "config", xa.config)
    ran = []

    async def fn(msg, args, sid):
        ran.append((args, sid))

    run(xa._with_sid(_msg("xsrm", "alice"), 1, fn))
    assert ran == []
    text, buttons = xa.sent[-1]
    labels = [b.text for row in buttons.inline_keyboard for b in row]
    datas = [b.callback_data for row in buttons.inline_keyboard for b in row]
    assert "要操作哪一台" in text and labels == ["🧪 香港", "🧪 日本", "❌ 取消"]
    run(xa.xs_pick_server_cb(None, _call(datas[1], uid=10)))  # 别的管理员点不了
    assert ran == [] and "已失效" in xa.sent[-1][1]
    run(xa.xs_pick_server_cb(None, _call(datas[1])))
    assert ran == [(["alice"], "jp")]
    run(xa.xs_pick_server_cb(None, _call(datas[0])))  # 已用过
    assert len(ran) == 1
    # 写了 server_id：直接执行；参数个数不对：交给原逻辑提示用法
    run(xa._with_sid(_msg("xsrm", "bob", "hk"), 1, fn))
    run(xa._with_sid(_msg("xsrm"), 1, fn))
    assert ran[1:] == [(["bob"], "hk"), ([], "hk")]
    # 取消
    run(xa._with_sid(_msg("xsgr", "123", "30"), 2, fn))
    cancel = [b.callback_data for row in xa.sent[-1][1].inline_keyboard for b in row][-1]
    run(xa.xs_pick_server_cb(None, _call(cancel)))
    assert len(ran) == 3


def test_single_server_runs_directly(xa, monkeypatch):
    monkeypatch.setattr(xa, "config", SimpleNamespace(xservers=xs(("hk", "香港", True), ("off", "停用", False))))
    monkeypatch.setattr(bot, "config", xa.config)
    ran = []

    async def fn(msg, args, sid):
        ran.append((args, sid))

    run(xa._with_sid(_msg("xscrn", "3", "30"), 2, fn))
    assert ran == [(["3", "30"], "hk")] and xa.sent == []


def test_picker_callbacks_registered_and_anchored(xa):
    import re
    from conftest import ROOT
    src = (ROOT / "bot" / "modules" / "panel" / "xserver_admin.py").read_text(encoding="utf-8")
    assert "'➕ 生成续期码', f'xsa:crn:{sid_hex}'" in src
    pattern = re.search(r"regex\(r'(\^xsa:pk:[^']+)'\)", src).group(1)
    assert re.match(pattern, "xsa:pk:a1b2c3d4:0") and re.match(pattern, "xsa:pk:a1b2c3d4:x")
    assert len("xsa:pk:a1b2c3d4:x".encode()) <= 64
