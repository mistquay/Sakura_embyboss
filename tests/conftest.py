"""
付费功能测试隔离（思路借用自 Laiqingde/embyboss tests/conftest.py）。

真实的 bot/__init__.py 会读 config.json 并创建 Pyrogram Client，bot/sql_helper/__init__.py 会连 MySQL 并跑迁移。
这里在任何 bot.* 导入之前，把 `bot` 和 `bot.sql_helper` 换成只带必要属性的桩模块（__path__ 仍指向真实目录），
这样 bot.schemas、bot.payments、bot.sql_helper.sql_pay 等子模块加载的都是真实代码，但没有上述副作用。

数据库：默认 SQLite 内存库（不支持 FOR UPDATE，行锁相关用例只验证条件 UPDATE 这道防线）；
设置环境变量 PAY_TEST_DB_URL=mysql+pymysql://user:pwd@host:port/db?charset=utf8mb4 时改用 MySQL（会建表、删表，
只能指向测试库）。
"""
import asyncio
import logging
import os
import sys
import types
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
KEY = "TESTKEY0123456789"
DB_URL = os.getenv("PAY_TEST_DB_URL", "")


class FakeTelegramClient:
    """替代 Pyrogram Client：记录 on_callback_query / on_message 注册的 (类型, 过滤器, 函数)，供测试按真实过滤器分发。"""

    def __init__(self):
        self.handlers = []
        self.me = SimpleNamespace(username="testbot", usernames=None)

    def _register(self, kind, flt):
        def deco(fn):
            self.handlers.append((kind, flt, fn))
            return fn
        return deco

    def on_callback_query(self, flt=None, group=0):
        return self._register("callback", flt)

    def on_message(self, flt=None, group=0):
        return self._register("message", flt)

    async def get_chat_member(self, chat_id, user_id):
        from pyrogram.enums import ChatMemberStatus
        return SimpleNamespace(status=ChatMemberStatus.MEMBER)


def _install_stubs():
    bot = types.ModuleType("bot")
    bot.__path__ = [str(ROOT / "bot")]
    bot.LOGGER = logging.getLogger("bot-test")
    bot._open = SimpleNamespace(all_user=100, tem=0)
    bot.owner = 1
    bot.owners = [1, 2]  # 两个 owner：验证列表写法下第二个 owner 也有 owner 权限
    bot.admins = [9]
    bot.is_owner = lambda uid: uid in bot.owners
    bot.group = [-1001]
    bot.prefixes = ['/']
    bot.api = SimpleNamespace(status=True)
    bot.save_config = lambda: None
    bot.config = SimpleNamespace(xservers=[])  # 体验服配置，用例里按需替换
    bot.bot = FakeTelegramClient()
    sys.modules["bot"] = bot
    # 面板 / 命令模块所在的包用只带 __path__ 的桩，避免触发包的 __init__.py 导入全部面板 / 命令
    for pkg in ("bot.modules", "bot.modules.panel", "bot.modules.commands"):
        mod = types.ModuleType(pkg)
        mod.__path__ = [str(ROOT / pkg.replace(".", "/"))]
        sys.modules[pkg] = mod

    sql_helper = types.ModuleType("bot.sql_helper")
    sql_helper.__path__ = [str(ROOT / "bot" / "sql_helper")]
    if DB_URL:
        engine = create_engine(DB_URL, pool_size=16, connect_args={"init_command": "SET NAMES utf8mb4"})
    else:
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    sql_helper.engine = engine
    sql_helper.Base = declarative_base()
    sql_helper.Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    sys.modules["bot.sql_helper"] = sql_helper
    bot.sql_helper = sql_helper

    from bot.schemas.schemas import Pay
    bot.pay = Pay()


_install_stubs()


def run(coro):
    return asyncio.run(coro)


def make_pay(**over):
    from bot.schemas.schemas import Pay
    data = dict(status=True, gateway_url="https://pay.example.com/", pid="1001", key=SecretStr(KEY),
                notify_domain="bot.example.com", order_expire_minutes=15)
    data.update(over)
    return Pay(**data)


@pytest.fixture
def db():
    """每个用例一套干净的 emby / pay_product / pay_order 表。"""
    from bot.sql_helper import Base, engine
    from bot.sql_helper import sql_emby, sql_emby2, sql_pay, sql_pay_order, sql_tg_profile, sql_xserver  # noqa: F401

    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield SimpleNamespace(pay=sql_pay, order=sql_pay_order, emby=sql_emby)
    Base.metadata.drop_all(engine)


@pytest.fixture
def pay(monkeypatch):
    import bot
    cfg = make_pay()
    monkeypatch.setattr(bot, "pay", cfg)
    return cfg


@pytest.fixture(autouse=True)
def _enable_bot_logger():
    logging.getLogger("bot-test").disabled = False
    yield


@pytest.fixture(autouse=True)
def messages():
    """私聊发送换成记录 (tg, text, buttons) 的假函数。"""
    from bot.payments import service
    sent = []

    async def fake_send(tg, text, buttons=None):
        sent.append((tg, text, buttons))

    old = service.set_user_messenger(fake_send)
    yield sent
    service.set_user_messenger(old)


@pytest.fixture(autouse=True)
def group_messages():
    """群提示换成记录文字的假函数；取 TG 名字换成固定的「用户<tg>」。"""
    from bot.payments import group_notice, service
    sent = []

    async def fake_group(text):
        sent.append(text)

    async def fake_name(tg):
        return f"用户{tg}"

    old = service.set_group_messenger(fake_group)
    old_name = group_notice.set_name_resolver(fake_name)
    yield sent
    service.set_group_messenger(old)
    group_notice.set_name_resolver(old_name)


@pytest.fixture(autouse=True)
def retired():
    """二维码清理换成记录 (订单号, 原因) 的假函数。"""
    from bot.payments import service
    calls = []

    async def fake_retire(order, reason):
        calls.append((order.out_trade_no, reason))

    old = service.set_qr_retirer(fake_retire)
    yield calls
    service.set_qr_retirer(old)


@pytest.fixture
def fulfiller():
    """安装真实的开通逻辑（续期 / 注册提示），Emby 解封换成记录调用的假函数。"""
    from bot.payments import fulfill, service
    enabled = []

    async def fake_enable(embyid):
        enabled.append(embyid)
        return True

    old_fn = service.set_fulfiller(fulfill.fulfill_order)
    old_enable = fulfill.set_emby_enabler(fake_enable)
    yield enabled
    service.set_fulfiller(old_fn)
    fulfill.set_emby_enabler(old_enable)


class FakeGateway:
    """假网关：create_order 记录参数并返回二维码；query_order 按订单号返回预设结果或抛异常。"""

    def __init__(self, create_exc=None):
        self.create_exc = create_exc
        self.created = []
        self.queries = {}
        self.query_calls = []

    async def create_order(self, **kw):
        self.created.append(kw)
        if self.create_exc:
            raise self.create_exc
        return _create_result()

    def set_paid(self, out_trade_no, money, pid="1001", trade_no="T-PAID"):
        from bot.payments.base import QueryResult
        self.queries[out_trade_no] = QueryResult(out_trade_no=out_trade_no, trade_no=trade_no, pay_type="alipay",
                                                 money=Decimal(money), status=1, paid=True,
                                                 raw={"pid": pid, "out_trade_no": out_trade_no})

    async def query_order(self, out_trade_no):
        from bot.payments.base import PaymentGatewayError, QueryResult
        self.query_calls.append(out_trade_no)
        result = self.queries.get(out_trade_no)
        if isinstance(result, Exception):
            raise result
        if result is None:
            return QueryResult(out_trade_no=out_trade_no, trade_no=None, pay_type=None, money=None, status=0,
                               paid=False, raw={"pid": "1001"})
        if result == "error":
            raise PaymentGatewayError("boom")
        return result


def _create_result():
    from bot.payments.base import CreateResult
    return CreateResult(trade_no="T1", kind="qrcode", value="weixin://wxpay/bizpayurl?pr=test")


@pytest.fixture
def gateway():
    return FakeGateway()


def add_user(tg, embyid=None, lv="d", ex=None, us=0):
    from bot.sql_helper import Session
    from bot.sql_helper.sql_emby import Emby
    with Session() as session:
        session.add(Emby(tg=tg, embyid=embyid, name=f"u{tg}" if embyid else None, lv=lv, ex=ex, us=us, iv=0,
                         cr=datetime.now() if embyid else None))
        session.commit()


def get_user(tg):
    from bot.sql_helper import Session
    from bot.sql_helper.sql_emby import Emby
    with Session() as session:
        return session.get(Emby, tg)


def add_product(name="月卡", kind="any", days=30, price="10.00", stock=None, per_user_limit=None, enabled=True):
    from bot.sql_helper import sql_pay
    return sql_pay.create_product(name, kind, days, Decimal(price), stock=stock, per_user_limit=per_user_limit,
                                  enabled=enabled)
