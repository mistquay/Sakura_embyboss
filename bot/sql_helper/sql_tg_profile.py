"""
TG 用户资料快照 tg_profile：最近一次见到的 @用户名 和昵称。

Bot 原来不存 TG 用户名，管理员查人只能看到一串 TG ID。这里在下单、体验服开号、兑换体验服码时顺手记一笔
（取自 from_user，不额外请求），管理员查看时没有记录的再用 get_chat 补并回写。只是快照：用户随时可能改名。
写入一律尽力而为，失败只记日志，不影响调用方的流程。
"""
from datetime import datetime
from typing import Dict, Iterable, List, Optional

from sqlalchemy import BigInteger, Column, DateTime, Index, String, func

from bot import LOGGER
from bot.sql_helper import Base, Session


class TgProfile(Base):
    __tablename__ = "tg_profile"
    __table_args__ = (Index("ix_tg_profile_username", "username"),)
    tg = Column(BigInteger, primary_key=True, autoincrement=False)
    username = Column(String(64), nullable=True)
    name = Column(String(128), nullable=True)
    updated_at = Column(DateTime, nullable=True)


def display_name(first_name: Optional[str], last_name: Optional[str] = None) -> Optional[str]:
    text = " ".join(p for p in ((first_name or "").strip(), (last_name or "").strip()) if p)
    return text or None


def profile_from_user(user) -> tuple:
    """Pyrogram User / Chat → (username, 昵称)。"""
    if user is None:
        return None, None
    return getattr(user, "username", None) or None, display_name(getattr(user, "first_name", None),
                                                                 getattr(user, "last_name", None))


def upsert_profile(tg: int, username: Optional[str], name: Optional[str]) -> bool:
    """有值的字段覆盖旧值；用户名为空时也写空（用户删了用户名）。"""
    if tg is None:
        return False
    with Session() as session:
        try:
            row = session.get(TgProfile, int(tg))
            username = (username or None) and username[:64]
            name = (name or None) and name[:128]
            if row is None:
                session.add(TgProfile(tg=int(tg), username=username, name=name, updated_at=datetime.now()))
            else:
                row.username = username
                if name:
                    row.name = name
                row.updated_at = datetime.now()
            session.commit()
            return True
        except Exception as e:  # noqa: BLE001
            session.rollback()
            LOGGER.warning(f"记录 TG 资料失败 tg={tg}: {type(e).__name__}")
            return False


def record_user(user) -> bool:
    """从 Pyrogram User 记一笔，任何异常都吞掉。"""
    try:
        if user is None or getattr(user, "id", None) is None:
            return False
        username, name = profile_from_user(user)
        return upsert_profile(user.id, username, name)
    except Exception as e:  # noqa: BLE001
        LOGGER.warning(f"记录 TG 资料异常: {type(e).__name__}")
        return False


def get_profile(tg: int) -> Optional[TgProfile]:
    with Session() as session:
        try:
            return session.get(TgProfile, int(tg))
        except Exception as e:  # noqa: BLE001
            LOGGER.warning(f"读取 TG 资料失败 tg={tg}: {type(e).__name__}")
            return None


def get_profiles(tgs: Iterable[int]) -> Dict[int, TgProfile]:
    tgs = list({int(t) for t in tgs if t is not None})
    if not tgs:
        return {}
    with Session() as session:
        try:
            return {r.tg: r for r in session.query(TgProfile).filter(TgProfile.tg.in_(tgs)).all()}
        except Exception as e:  # noqa: BLE001
            LOGGER.warning(f"读取 TG 资料失败: {type(e).__name__}")
            return {}


def find_by_username(username: str) -> List[TgProfile]:
    username = (username or "").strip().lstrip("@")
    if not username:
        return []
    with Session() as session:
        rows = session.query(TgProfile).filter(func.lower(TgProfile.username) == username.lower()).all()
    return [r for r in rows if (r.username or "").lower() == username.lower()]


def find_by_name(fragment: str, limit: int = 20) -> List[TgProfile]:
    from bot.sql_helper.sql_pay_order import like_contains
    fragment = (fragment or "").strip()
    if not fragment:
        return []
    with Session() as session:
        return (session.query(TgProfile).filter(TgProfile.name.like(like_contains(fragment), escape="\\"))
                .limit(limit).all())
