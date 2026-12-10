"""
Telegram 文本长度保护：照片消息的说明（/start、/config 面板都是照片消息）最多 1024 个字符，普通消息 4096。
Telegram 按 UTF-16 码元计数（emoji 算 2 个）；超长时 editMessage 会失败且被吞掉，面板就「点了没反应」。
"""
CAPTION_LIMIT = 1024
TEXT_LIMIT = 4096
_TAIL = "\n…（内容过长，已截断）"


def tg_len(text: str) -> int:
    return len((text or "").encode("utf-16-le")) // 2


def fit(text: str, limit: int = CAPTION_LIMIT) -> str:
    """超出 limit 时按 UTF-16 长度截断并加提示。"""
    if tg_len(text) <= limit:
        return text
    budget = limit - tg_len(_TAIL)
    out, used = [], 0
    for ch in text:
        size = tg_len(ch)
        if used + size > budget:
            break
        out.append(ch)
        used += size
    return "".join(out) + _TAIL


def short(text: str, n: int) -> str:
    text = text or ""
    return text if len(text) <= n else text[:n - 1] + "…"
