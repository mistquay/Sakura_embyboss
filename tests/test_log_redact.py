"""日志脱敏（uvicorn 访问日志不再打出 webhook 查询串里的 bot_token）与 webhook 专用口令校验。"""
import io
import logging

import pytest
from bot.sql_helper import sql_code, sql_emby2

from bot.func_helper.log_redact import (
    RedactFilter, install_uvicorn_redaction, match_webhook_token, redact_text,
)

BOT_TOKEN = "1234567890:AAFakeFakeFakeFakeFakeFakeFakeFake_x"
SECRET = "whsec-0123456789abcdef"


@pytest.mark.parametrize("raw, expected", [
    ("/emby/webhook/favorites?token=abc123", "/emby/webhook/favorites?token=***"),
    ("/emby/webhook/medias?x=1&token=abc&y=2", "/emby/webhook/medias?x=1&token=***&y=2"),
    ("/emby/Users/1?api_key=deadbeef", "/emby/Users/1?api_key=***"),
    ("/emby/Items/Counts?Api_Key=deadbeef", "/emby/Items/Counts?Api_Key=***"),
    ("/x?X-Emby-Token=zz&ok=1", "/x?X-Emby-Token=***&ok=1"),
    ("/pay/notify?pid=1001&sign=abc&trade_no=T1", "/pay/notify?pid=1001&sign=***&trade_no=T1"),
    ("/emby/webhook/favorites", "/emby/webhook/favorites"),
    ("/emby/webhook/medias?tokenize=1", "/emby/webhook/medias?tokenize=1"),  # 只匹配完整参数名
])
def test_redact_query(raw, expected):
    assert redact_text(raw) == expected


def test_redact_bot_token_anywhere():
    assert BOT_TOKEN not in redact_text(f"https://api.telegram.org/bot{BOT_TOKEN}/getMe")
    assert BOT_TOKEN not in redact_text(f"/emby/webhook/medias?token={BOT_TOKEN}")
    assert redact_text(f"/emby/webhook/medias?token={BOT_TOKEN}") == "/emby/webhook/medias?token=***"


def test_redact_non_string_passthrough():
    assert redact_text(200) == 200
    assert redact_text(None) is None
    assert redact_text("") == ""


def _capture_uvicorn_access():
    """按 uvicorn 自己的 logging 配置建 Config，再挂一个用 uvicorn AccessFormatter 的 handler 抓输出。"""
    uvicorn = pytest.importorskip("uvicorn")
    from uvicorn.logging import AccessFormatter

    async def app(scope, receive, send):  # pragma: no cover - 不会被调用
        pass

    uvicorn.Config(app, host="127.0.0.1", port=0)  # 和 bot/web 一样：先让 uvicorn 配好 logging
    install_uvicorn_redaction()
    lg = logging.getLogger("uvicorn.access")
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False))
    lg.addHandler(h)
    return lg, h, buf


def test_uvicorn_access_log_redacted():
    lg, h, buf = _capture_uvicorn_access()
    try:
        # uvicorn h11/httptools 实现里的真实调用形式
        lg.info('%s - "%s %s HTTP/%s" %d', "172.23.0.1:42496", "POST",
                f"/emby/webhook/favorites?token={BOT_TOKEN}", "1.1", 200)
        lg.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", "GET", "/pay/notify?pid=1&trade_no=T", "1.1", 200)
    finally:
        lg.removeHandler(h)
    out = buf.getvalue()
    assert BOT_TOKEN not in out
    assert '"POST /emby/webhook/favorites?token=*** HTTP/1.1" 200' in out
    assert '"GET /pay/notify?pid=1&trade_no=T HTTP/1.1" 200' in out  # 其他日志不受影响


def test_install_is_idempotent():
    _capture_uvicorn_access()
    install_uvicorn_redaction()
    for name in ("uvicorn.access", "uvicorn.error"):
        assert sum(isinstance(f, RedactFilter) for f in logging.getLogger(name).filters) == 1


def test_filter_never_drops_records():
    rec = logging.LogRecord("uvicorn.error", logging.INFO, __file__, 1, "Invalid request %s", (object(),), None)
    assert RedactFilter().filter(rec) is True


# ---------- webhook 口令 ----------

def test_no_secret_keeps_old_behaviour():
    kw = dict(bot_token=BOT_TOKEN, webhook_secret=None, accept_bot_token=False)
    assert match_webhook_token(BOT_TOKEN, **kw) == "bot_token"  # 没配 secret 时 accept 开关不生效
    assert match_webhook_token("wrong", **kw) is None
    assert match_webhook_token("", **kw) is None
    assert match_webhook_token(None, **kw) is None


def test_transition_accepts_both():
    kw = dict(bot_token=BOT_TOKEN, webhook_secret=SECRET, accept_bot_token=True)
    assert match_webhook_token(SECRET, **kw) == "secret"
    assert match_webhook_token(BOT_TOKEN, **kw) == "bot_token"
    assert match_webhook_token("wrong", **kw) is None


def test_after_switch_only_secret():
    kw = dict(bot_token=BOT_TOKEN, webhook_secret=SECRET, accept_bot_token=False)
    assert match_webhook_token(SECRET, **kw) == "secret"
    assert match_webhook_token(BOT_TOKEN, **kw) is None
    assert match_webhook_token(SECRET[:-1], **kw) is None


def test_api_schema_defaults_and_roundtrip():
    from bot.schemas.schemas import API
    a = API(status=True)
    assert a.webhook_secret is None and a.webhook_accept_bot_token is True
    b = API(status=True, webhook_secret=SECRET, webhook_accept_bot_token=False)
    d = b.model_dump(mode="json")
    assert d["webhook_secret"] == SECRET and d["webhook_accept_bot_token"] is False
    assert API(**d) == b


def test_unused_xserver_code_not_logged_on_rejection(db, caplog, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from bot.modules.commands import xserver_code
    from conftest import run

    monkeypatch.setattr(xserver_code, "sendMessage", AsyncMock())
    msg = SimpleNamespace(from_user=SimpleNamespace(id=100))
    value = "test-XREG_synthetic-input"
    with caplog.at_level("INFO", logger="bot-test"):
        assert run(xserver_code.xs_redeem_code(msg, value))
    assert value not in caplog.text


@pytest.mark.parametrize("area", ["product", "code", "unbound", "bound", "quota"])
def test_database_error_text_not_in_stdout_or_log(db, caplog, capsys, monkeypatch, area):
    from datetime import datetime
    from decimal import Decimal
    from unittest.mock import Mock
    from bot.sql_helper import Session, sql_emby, sql_pay, sql_xserver
    from conftest import add_user

    now = datetime.now()
    assert sql_code.sql_add_code(["example"], 123, 1)
    assert sql_emby2.sql_add_emby2("example", "unbound", now, now)
    add_user(123)
    marker = "synthetic-database-value"
    monkeypatch.setattr(Session.class_, "commit", Mock(side_effect=RuntimeError(marker)))
    operations = {
        "product": lambda: sql_pay.create_product("item", "any", 1, Decimal("3.00")),
        "code": lambda: sql_code.sql_update_code("example", 123, now),
        "unbound": lambda: sql_emby2.sql_delete_emby2("example"),
        "bound": lambda: sql_emby.sql_delete_emby_by_tg(123),
        "quota": lambda: sql_xserver.xquota_ensure("s", 5),
    }
    operations[area]()
    captured = capsys.readouterr()
    assert marker not in caplog.text + captured.out + captured.err
    assert "RuntimeError" in caplog.text


def test_database_failure_does_not_log_account_parameters(db, caplog):
    from bot.sql_helper import sql_xserver
    value = "synthetic-account-field"
    assert sql_xserver.xacc_add("s", 12, "id", "acct", None, None, None)
    assert not sql_xserver.xacc_add("s", 12, "id", "acct", value, value, None)
    assert value not in caplog.text
