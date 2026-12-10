"""
续期规则（续期码与付费续期共用同一段逻辑，原样取自 exchange._redeem_renew_code_atomic）：
- 以 ex 为基准；ex 为空时以「现在」为基准，且不算已过期；
- 未过期：ex 顺延 days 天，lv 不变；
- 已过期：ex = 现在 + days；lv 为 c 时改回 b；调用方需要在 Emby 侧恢复策略（restore_policy=True）；
- permanent=True 表示「永久」（只有付费永久商品会传）：ex 直接设为 PERMANENT_EX（2099 年），过期 / 解封判断同上，
  没有别的特殊待遇。续期码只传天数，days 为 None 时与原来一样抛 TypeError，不会误走永久分支。
只改传入的（已加行锁的）用户对象，不提交。
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

PERMANENT_EX = datetime(2099, 12, 31, 23, 59, 59)


@dataclass(frozen=True)
class RenewOutcome:
    ex_old: Optional[datetime]
    ex_new: datetime
    restore_policy: bool  # 续期前已过期：需要在 Emby 侧解封
    lv_before: Optional[str]
    lv_after: Optional[str]


def apply_renew(user, days: Optional[int], now: Optional[datetime] = None, permanent: bool = False) -> RenewOutcome:
    now = now or datetime.now()
    ex_old, lv_before = user.ex, user.lv
    current_ex = user.ex or now
    expired = now > current_ex
    if permanent:
        ex_new = PERMANENT_EX
        if expired and user.lv == 'c':
            user.lv = 'b'
    elif expired:
        ex_new = now + timedelta(days=days)
        if user.lv == 'c':
            user.lv = 'b'
    else:
        ex_new = current_ex + timedelta(days=days)
    user.ex = ex_new
    return RenewOutcome(ex_old=ex_old, ex_new=ex_new, restore_policy=expired, lv_before=lv_before,
                        lv_after=user.lv)
