"""
log_redact - 日志脱敏与 webhook 口令校验（纯函数，不依赖 bot 配置，便于测试）

背景：Emby / FYMS 的 webhook 把口令放在查询串里（/emby/webhook/medias?token=...），
uvicorn 的访问日志会把完整路径连同查询串原样打出来，导致 bot_token 明文进了 docker 日志。
"""
import hmac
import logging
import re
from typing import Optional

# 查询串里这些参数的值一律替换成 ***（不分大小写）
SENSITIVE_QUERY_KEYS = (
    "token", "api_key", "apikey", "access_token", "x-emby-token", "x_emby_token",
    "secret", "password", "passwd", "pwd", "key", "sign",
)
_QUERY_RE = re.compile(
    r"([?&;](?:%s)=)[^&#\s\"']*" % "|".join(re.escape(k) for k in SENSITIVE_QUERY_KEYS),
    re.IGNORECASE,
)
# Telegram bot token 的形状：数字 ID + ':' + 35 位左右的 base64url，出现在路径（/bot<token>/...）或任何地方都替换
_BOT_TOKEN_RE = re.compile(r"(?<!\d)\d{6,12}:[A-Za-z0-9_-]{30,}")

MASK = "***"


def redact_text(text):
    """把一段文本（URL、日志消息）里的敏感查询参数值和 Telegram bot token 替换成 ***；非字符串原样返回。"""
    if not isinstance(text, str) or not text:
        return text
    text = _QUERY_RE.sub(lambda m: m.group(1) + MASK, text)
    return _BOT_TOKEN_RE.sub(MASK, text)


class RedactFilter(logging.Filter):
    """
    给标准 logging 的 logger 用的脱敏过滤器（uvicorn.access / uvicorn.error）。
    uvicorn 访问日志的格式是 '%s - "%s %s HTTP/%s" %d'，路径（含查询串）在 args 里，所以按参数逐个脱敏；
    msg 本身是字符串时也一并处理。只改写，不丢弃任何记录。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str):
                record.msg = redact_text(record.msg)
            if isinstance(record.args, tuple):
                record.args = tuple(redact_text(a) for a in record.args)
            elif isinstance(record.args, dict):
                record.args = {k: redact_text(v) for k, v in record.args.items()}
        except Exception:  # 脱敏失败也不能影响日志本身
            pass
        return True


UVICORN_LOGGERS = ("uvicorn.access", "uvicorn.error")


def install_uvicorn_redaction():
    """给 uvicorn 的 logger 挂上脱敏过滤器（幂等）。须在 uvicorn.Config(...) 之后调用：Config 初始化时会重配 logging。"""
    for name in UVICORN_LOGGERS:
        lg = logging.getLogger(name)
        if not any(isinstance(f, RedactFilter) for f in lg.filters):
            lg.addFilter(RedactFilter())


def match_webhook_token(token: Optional[str], *, bot_token: str, webhook_secret: Optional[str],
                        accept_bot_token: bool) -> Optional[str]:
    """
    判断 webhook 请求带的口令。返回 'secret'（匹配专用 webhook_secret）、'bot_token'（匹配旧的 bot_token）或 None（不通过）。
    - 配了 webhook_secret：认它；accept_bot_token 为 True 时旧的 bot_token 也认（切换过渡期），为 False 时只认 secret。
    - 没配 webhook_secret：沿用原行为，只认 bot_token。
    """
    if not token:
        return None
    if webhook_secret and hmac.compare_digest(token.encode(), webhook_secret.encode()):
        return "secret"
    if (not webhook_secret or accept_bot_token) and bot_token \
            and hmac.compare_digest(token.encode(), bot_token.encode()):
        return "bot_token"
    return None
