#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
续期码回归：续期规则抽到 bot/func_helper/renew_rule.py 后，真实执行 exchange._redeem_renew_code_atomic，
确认结果与原逻辑一致（未到期顺延、已到期从现在算并解封、码作废），且 us 为空的码不会误走「永久」分支。

和 check_full_import.py 一样：在临时目录放 config.json、把 MySQL 引擎换成 SQLite 内存库、跳过 alembic。
运行：python scripts/test_renew_code_regression.py
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
WORKDIR = Path(tempfile.mkdtemp(prefix="sakura-renew-code-"))
os.chdir(WORKDIR)
os.environ["SAKURA_RUNNING_MIGRATIONS"] = "1"
os.environ["PYROGRAM_WORKDIR"] = str(WORKDIR)

import sqlalchemy  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

_real_ce = sqlalchemy.create_engine


def _patched_ce(url, *a, **k):
    if str(url).startswith("mysql"):
        return _real_ce("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    return _real_ce(url, *a, **k)


sqlalchemy.create_engine = _patched_ce
(WORKDIR / "config.json").write_text(json.dumps({
    "bot_name": "renewcheckbot", "bot_token": "1:token", "owner_api": 1, "owner_hash": "h", "owner": 1,
    "group": [-1001], "main_group": "g", "chanel": "c", "bot_photo": "", "money": "花币",
    "emby_api": "k", "emby_url": "http://main:8096", "emby_line": "main.line",
    "db_host": "localhost", "db_user": "u", "db_pwd": "p", "db_name": "d",
    "open": {"stat": False, "all_user": 100, "checkin": True, "exchange": True, "whitelist": True,
             "invite": False, "leave_ban": True},
    "ranks": {"logo": "SAKURA"}, "schedall": {},
}, ensure_ascii=False), encoding="utf-8")

import bot  # noqa: E402,F401  在临时目录里读 config.json

os.chdir(ROOT)  # 其余模块（如排行榜绘图）按仓库根目录的相对路径找资源
from bot.sql_helper import Base, Session, engine  # noqa: E402
from bot.sql_helper.sql_code import Code  # noqa: E402
from bot.sql_helper.sql_emby import Emby  # noqa: E402
from bot.modules.commands import exchange  # noqa: E402

Base.metadata.create_all(engine)


def add(tg, ex, lv, code, us):
    with Session() as s:
        s.add(Emby(tg=tg, embyid=f"e{tg}", name=f"n{tg}", lv=lv, ex=ex, us=0, iv=0))
        s.add(Code(code=code, tg=1, us=us))
        s.commit()


def get(model, key):
    with Session() as s:
        return s.get(model, key)


class RenewCodeRegression(unittest.TestCase):
    def test_not_expired_extends(self):
        ex = datetime.now() + timedelta(days=5)
        add(11, ex, "b", "SAKURA-Renew-a", 30)
        r = exchange._redeem_renew_code_atomic("SAKURA-Renew-a", 11)
        self.assertEqual(r["status"], "ok")
        self.assertFalse(r["restore_policy"])
        self.assertEqual(get(Emby, 11).ex, ex + timedelta(days=30))
        self.assertEqual(get(Code, "SAKURA-Renew-a").used, 11)

    def test_expired_restarts_and_unbans(self):
        add(12, datetime.now() - timedelta(days=5), "c", "SAKURA-Renew-b", 30)
        r = exchange._redeem_renew_code_atomic("SAKURA-Renew-b", 12)
        user = get(Emby, 12)
        self.assertTrue(r["restore_policy"])
        self.assertEqual(user.lv, "b")
        self.assertLess(abs((user.ex - (datetime.now() + timedelta(days=30))).total_seconds()), 5)

    def test_used_code_rejected(self):
        add(13, datetime.now(), "b", "SAKURA-Renew-c", 30)
        exchange._redeem_renew_code_atomic("SAKURA-Renew-c", 13)
        self.assertEqual(exchange._redeem_renew_code_atomic("SAKURA-Renew-c", 13)["status"], "used")

    def test_null_days_code_never_permanent(self):
        ex = datetime.now() - timedelta(days=1)
        add(14, ex, "c", "SAKURA-Renew-d", None)
        with self.assertRaises(TypeError):  # 与改动前一样报错，事务不提交
            exchange._redeem_renew_code_atomic("SAKURA-Renew-d", 14)
        user = get(Emby, 14)
        self.assertEqual((user.ex, user.lv), (ex, "c"))
        self.assertIsNone(get(Code, "SAKURA-Renew-d").used)


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2, exit=False)
    finally:
        os.chdir(ROOT)
        shutil.rmtree(WORKDIR, ignore_errors=True)
