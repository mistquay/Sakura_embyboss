"""
体验服管理命令（/xsin /xsgr /xsext /xsrm /xscrn）选服务器：命令末尾写了 server_id 照旧用；
没写、又有多台启用的体验服时，不再默默落到第一台，而是弹按钮让管理员按名称选。纯逻辑，便于测试。
"""
import secrets
import time
from typing import Dict, List, Optional, Tuple

PICK_TTL = 10 * 60

_pending: Dict[str, tuple] = {}  # token → (管理员 tg, 创建时间, [server_id], payload)


def split_sid_tail(args: List[str], known_ids) -> Tuple[List[str], Optional[str]]:
    """`<主参数...> [server_id]`：末位是非数字且已配置的 server_id 则剥出；没写返回 None。"""
    args = list(args)
    if args and not args[-1].lstrip('-').isdigit() and args[-1] in set(known_ids):
        sid = args.pop()
        return args, sid
    return args, None


def need_pick(sid: Optional[str], enabled_ids: List[str]) -> bool:
    return sid is None and len(enabled_ids) > 1


def labels(servers) -> List[str]:
    """按钮文字：体验服名称，重名时带上编号。"""
    names = [xc.name for xc in servers]
    return [f"{xc.name}（{xc.id}）" if names.count(xc.name) > 1 else xc.name for xc in servers]


def put(uid: int, server_ids: List[str], payload, now: Optional[float] = None) -> str:
    now = time.monotonic() if now is None else now
    for token in [t for t, v in _pending.items() if now - v[1] > PICK_TTL]:
        _pending.pop(token, None)
    token = secrets.token_hex(4)
    _pending[token] = (uid, now, list(server_ids), payload)
    return token


def take(token: str, uid: int, index: str, now: Optional[float] = None):
    """取出待选的命令。返回 (payload, server_id)；index 为 "x" 表示取消（server_id 为 None）。
    token 不存在 / 过期 / 不是同一个管理员 / 序号不对，返回 None（不消耗）。"""
    now = time.monotonic() if now is None else now
    item = _pending.get(token)
    if item is None or item[0] != uid:
        return None
    if now - item[1] > PICK_TTL:
        _pending.pop(token, None)
        return None
    if index == "x":
        _pending.pop(token, None)
        return item[3], None
    if not index.isdigit() or int(index) >= len(item[2]):
        return None
    _pending.pop(token, None)
    return item[3], item[2][int(index)]
