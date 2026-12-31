"""
xserver（扩展服务器/体验服）数据层 —— 与原有 emby/emby2/Rcode 表完全隔离。

- xserver_account:  (server_id, tg) 复合主键，一个用户在一台扩展服务器一条记录；
                    embyid 为空但 us>0 表示「持有开号资格待使用」。
                    pool 记录占用哪个名额池：main=主服已有账号 / open=主服无账号。
- xserver_quota:    server_id 主键，双名额池 total/used（主服用户池）与
                    total_open/used_open（开放池），占用/回收均为单条原子SQL，杜绝超卖。
- xserver_code:     体验服注册码（独立于 Rcode），前缀 XREG/XRNV 区分注册/续期。
"""
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import Column, String, DateTime, Integer, BigInteger, Index, or_, func

from bot.sql_helper import Base, Session
from bot import LOGGER

POOL_MAIN = 'main'   # 主服已有账号用户
POOL_OPEN = 'open'   # 主服没有账号的纯体验用户


class XserverAccount(Base):
    """xserver账号表，(server_id, tg) 复合主键"""
    __tablename__ = 'xserver_account'
    server_id = Column(String(50), primary_key=True, autoincrement=False)
    tg = Column(BigInteger, primary_key=True, autoincrement=False)
    embyid = Column(String(255), nullable=True)
    name = Column(String(255), nullable=True)
    pwd = Column(String(255), nullable=True)
    pwd2 = Column(String(255), nullable=True)
    # b=正常 c=已封印（沿用原表等级语义） d=仅持有资格未开号
    lv = Column(String(1), default='b')
    cr = Column(DateTime, nullable=True)
    ex = Column(DateTime, nullable=True)
    # 开号资格天数（管理员发放 xsgr / 注册码兑换），0=无资格
    us = Column(Integer, default=0)
    # 占用的名额池：main | open（未开号的行为 NULL）
    pool = Column(String(10), nullable=True)


class XserverQuota(Base):
    """xserver名额表，server_id 主键，双池"""
    __tablename__ = 'xserver_quota'
    server_id = Column(String(50), primary_key=True, autoincrement=False)
    total = Column(Integer, default=0)         # 主服用户池总数
    used = Column(Integer, default=0)
    total_open = Column(Integer, default=0)    # 无主服账号用户池总数
    used_open = Column(Integer, default=0)
    update_time = Column(DateTime, nullable=True)


class XserverCode(Base):
    """xserver注册码表，code 主键"""
    __tablename__ = 'xserver_code'
    code = Column(String(50), primary_key=True, autoincrement=False)
    server_id = Column(String(50), nullable=True)
    tg = Column(BigInteger)
    us = Column(Integer, default=30)          # 注册码=资格天数；续期码=续期天数
    kind = Column(String(10), default='reg')  # reg | renew
    used = Column(BigInteger, nullable=True)
    usedtime = Column(DateTime, nullable=True)


class XserverHistory(Base):
    """开号历史表 (server_id, tg)：账号删除后 xserver_account 行即消失，
    此表永久保留「该用户在这台服务器开过号」的事实，供 allow_reopen 判定。"""
    __tablename__ = 'xserver_history'
    server_id = Column(String(50), primary_key=True, autoincrement=False)
    tg = Column(BigInteger, primary_key=True, autoincrement=False)
    first_cr = Column(DateTime, nullable=True)
    last_cr = Column(DateTime, nullable=True)
    open_count = Column(Integer, default=1)


class XserverOpenLog(Base):
    """每次开号一行（只增不改）。账号到期 / 删除后 xserver_account 行会消失，这里保留开号时间、到期时间和开通方式，
    管理员查「谁哪天几点开的号」、退款争议定位都靠它。channel：grant=用开号资格 / points=积分 / free=免费通道。"""
    __tablename__ = 'xserver_open_log'
    __table_args__ = (Index('ix_xserver_open_log_sid_opened', 'server_id', 'opened_at'),
                      Index('ix_xserver_open_log_tg', 'tg'))
    id = Column(Integer, primary_key=True, autoincrement=True)
    server_id = Column(String(50), nullable=False)
    tg = Column(BigInteger, nullable=False)
    emby_name = Column(String(255), nullable=True)
    opened_at = Column(DateTime, nullable=False)
    ex = Column(DateTime, nullable=True)
    channel = Column(String(16), nullable=True)
    days = Column(Integer, nullable=True)


def xopen_log_add(server_id: str, tg: int, emby_name, opened_at: datetime, ex, channel, days) -> bool:
    """开号成功后记一笔；失败只记日志，不影响开号。"""
    with Session() as session:
        try:
            session.add(XserverOpenLog(server_id=server_id, tg=tg, emby_name=emby_name, opened_at=opened_at,
                                       ex=ex, channel=channel, days=days))
            session.commit()
            return True
        except Exception as e:
            LOGGER.warning(f"【xserver】open_log 写入失败 {server_id}/{tg}: {type(e).__name__}")
            session.rollback()
            return False


def _mark_opened(session, server_id, tg, now):
    row = session.get(XserverHistory, (server_id, tg), with_for_update=True)
    if row is None:
        session.add(XserverHistory(server_id=server_id, tg=tg, first_cr=now, last_cr=now, open_count=1))
    else:
        row.last_cr = now
        row.open_count = int(row.open_count or 0) + 1


def xhist_mark(server_id: str, tg: int) -> bool:
    """开号成功时记账：无行建行为首次，有行则累加次数"""
    try:
        with Session.begin() as session:
            _mark_opened(session, server_id, tg, datetime.now())
        return True
    except Exception as exc:
        LOGGER.error(f"【xserver】hist_mark 失败 {server_id}/{tg}: {type(exc).__name__}")
        return False


def xhist_has_opened(server_id: str, tg: int, *, raise_on_error=False) -> bool:
    with Session() as session:
        try:
            return session.get(XserverHistory, (server_id, tg)) is not None
        except Exception as exc:
            if raise_on_error:
                raise
            LOGGER.error(f"【xserver】hist_has_opened 失败 {server_id}/{tg}: {type(exc).__name__}")
            return False


def xacc_open(server_id: str, tg: int, embyid: str, name: str, pwd, pwd2, ex, pool: str,
              grant_days: int, points_cost: int = 0) -> Optional[bool]:
    """账号、积分、资格和历史一起提交。None 表示提交结果不明，禁止删号和退名额。"""
    try:
        with Session.begin() as session:
            if points_cost:
                from bot.sql_helper.sql_emby import Emby
                main = session.get(Emby, tg, with_for_update=True)
                if not main or (main.iv or 0) < points_cost:
                    return False
            row = session.get(XserverAccount, (server_id, tg), with_for_update=True)
            if row is None:
                if grant_days:
                    return False
                row = XserverAccount(server_id=server_id, tg=tg)
                session.add(row)
            if row.embyid or (row.us or 0) < grant_days:
                return False
            if points_cost:
                main.iv -= points_cost
            now = datetime.now()
            row.embyid, row.name, row.pwd, row.pwd2 = embyid, name, pwd, pwd2
            row.lv, row.cr, row.ex, row.pool = "b", now, ex, pool
            row.us = (row.us or 0) - grant_days
            _mark_opened(session, server_id, tg, now)
        return True
    except Exception as exc:
        LOGGER.warning(f"【xserver】开号写入异常 {server_id}/{tg}: {type(exc).__name__}")
        try:
            with Session() as session:
                saved = session.get(XserverAccount, (server_id, tg), with_for_update=True)
                return saved is not None and saved.embyid == embyid
        except Exception:
            LOGGER.error(f"【xserver】提交结果待人工核实，保留远端账户和名额 {server_id}/{tg} {embyid}")
            return None


# ---------------- quota（双池） ----------------

def _pool_cols(pool: str):
    if pool == POOL_OPEN:
        return XserverQuota.total_open, XserverQuota.used_open
    return XserverQuota.total, XserverQuota.used


def xquota_ensure(server_id: str, total_seed: int, open_seed=None) -> bool:
    """确保名额行存在；total 以种子初始化（已有值不覆盖），open_seed 默认同 total_seed"""
    if open_seed is None:
        open_seed = total_seed
    with Session() as session:
        try:
            row = session.query(XserverQuota).filter(XserverQuota.server_id == server_id).first()
            if row is None:
                session.add(XserverQuota(server_id=server_id, total=int(total_seed), used=0,
                                         total_open=int(open_seed), used_open=0,
                                         update_time=datetime.now()))
                session.commit()
            elif row.total_open is None:
                # 老库升级：开放池补种子
                row.total_open = int(open_seed)
                if row.used_open is None:
                    row.used_open = 0
                session.commit()
            return True
        except Exception as e:
            LOGGER.error(f"【xserver】quota_ensure 失败 {server_id}: {type(e).__name__}")
            session.rollback()
            return False


def xquota_set_total(server_id: str, total: int, pool: str = POOL_MAIN) -> bool:
    """管理员设置某池总名额"""
    total_col, _ = _pool_cols(pool)
    with Session() as session:
        try:
            row = session.query(XserverQuota).filter(XserverQuota.server_id == server_id).first()
            if row is None:
                session.add(XserverQuota(server_id=server_id,
                                         total=int(total) if pool == POOL_MAIN else 0,
                                         used=0,
                                         total_open=int(total) if pool == POOL_OPEN else 0,
                                         used_open=0,
                                         update_time=datetime.now()))
            else:
                setattr(row, total_col.name, int(total))
                row.update_time = datetime.now()
            session.commit()
            return True
        except Exception as e:
            LOGGER.error(f"【xserver】quota_set_total 失败 {server_id}: {type(e).__name__}")
            session.rollback()
            return False


def xquota_take(server_id: str, pool: str = POOL_MAIN) -> bool:
    """原子占坑（指定池）：UPDATE ... WHERE used < total。失败即该池已满"""
    _, used_col = _pool_cols(pool)
    total_col = XserverQuota.total_open if pool == POOL_OPEN else XserverQuota.total
    with Session() as session:
        try:
            cnt = session.query(XserverQuota).filter(
                XserverQuota.server_id == server_id,
                used_col < total_col,
            ).update({used_col: used_col + 1,
                      XserverQuota.update_time: datetime.now()},
                     synchronize_session=False)
            session.commit()
            return cnt == 1
        except Exception as e:
            LOGGER.error(f"【xserver】quota_take 失败 {server_id}/{pool}: {type(e).__name__}")
            session.rollback()
            return False


def xquota_give(server_id: str, pool: str = POOL_MAIN) -> bool:
    """原子回收（指定池）：used-1，下限0（幂等保护）"""
    _, used_col = _pool_cols(pool)
    with Session() as session:
        try:
            cnt = session.query(XserverQuota).filter(
                XserverQuota.server_id == server_id,
                used_col > 0,
            ).update({used_col: used_col - 1,
                      XserverQuota.update_time: datetime.now()},
                     synchronize_session=False)
            session.commit()
            return cnt == 1
        except Exception as e:
            LOGGER.error(f"【xserver】quota_give 失败 {server_id}/{pool}: {type(e).__name__}")
            session.rollback()
            return False


def xquota_get(server_id: str):
    """读取名额行，None 表示未初始化"""
    with Session() as session:
        try:
            return session.query(XserverQuota).filter(XserverQuota.server_id == server_id).first()
        except Exception as e:
            LOGGER.error(f"【xserver】quota_get 失败 {server_id}: {type(e).__name__}")
            return None


def xquota_pool_used(q, pool: str) -> int:
    return int(getattr(q, 'used_open' if pool == POOL_OPEN else 'used', 0) or 0)


def xquota_pool_total(q, pool: str) -> int:
    return int(getattr(q, 'total_open' if pool == POOL_OPEN else 'total', 0) or 0)


# ---------------- account ----------------

def xacc_get(server_id: str, tg: int, *, raise_on_error=False, unique=False):
    with Session() as session:
        try:
            account = session.query(XserverAccount).filter(
                XserverAccount.server_id == server_id,
                XserverAccount.tg == tg).first()
            if unique and account and account.embyid:
                other = session.query(XserverAccount.tg).filter(
                    XserverAccount.server_id == server_id, XserverAccount.embyid == account.embyid,
                    XserverAccount.tg != tg).first()
                if other:
                    LOGGER.warning("体验服账号重复绑定，跳过远端操作")
                    return None
            return account
        except Exception as e:
            if raise_on_error:
                raise
            LOGGER.error(f"【xserver】acc_get 失败 {server_id}/{tg}: {type(e).__name__}")
            return None


def xacc_get_any(server_id: str, key, *, raise_on_error=False):
    """按 embyid / name / tg 模糊定位账号（管理查询用）"""
    with Session() as session:
        try:
            q = session.query(XserverAccount).filter(XserverAccount.server_id == server_id)
            if isinstance(key, int):
                return q.filter(XserverAccount.tg == key).first()
            return q.filter(or_(XserverAccount.name == key,
                                XserverAccount.embyid == key)).first()
        except Exception as e:
            if raise_on_error:
                raise
            LOGGER.error(f"【xserver】acc_get_any 失败 {server_id}: {type(e).__name__}")
            return None


def xacc_all(server_id: str = None):
    with Session() as session:
        try:
            q = session.query(XserverAccount)
            if server_id:
                q = q.filter(XserverAccount.server_id == server_id)
            return q.all()
        except Exception as e:
            LOGGER.error(f"【xserver】acc_all 失败 {server_id}: {type(e).__name__}")
            return []


def xacc_cascade_candidates(server_id: str):
    """只读出主服缺号或需同步封禁的候选。执行操作前仍须加锁复核两边。"""
    from .sql_emby import Emby
    with Session() as session:
        trial = XserverAccount
        return (session.query(trial.tg, trial.embyid)
                .outerjoin(Emby, Emby.tg == trial.tg)
                .filter(trial.server_id == server_id, trial.embyid.isnot(None), trial.embyid != '',
                        or_(trial.pool.is_(None), trial.pool == '', trial.pool == POOL_MAIN),
                        or_(Emby.embyid.is_(None), Emby.embyid == '', (Emby.lv == 'c') & (trial.lv == 'b')))
                .all())


def xacc_duplicate_ids(server_id: str):
    """不同体验服可使用同一个 ID，同服重复绑定则不能判断要清理谁。"""
    with Session() as session:
        eid = XserverAccount.embyid
        return {row[0] for row in session.query(eid).filter(
            XserverAccount.server_id == server_id, eid.isnot(None), eid != ''
        ).group_by(eid).having(func.count() > 1)}


def xacc_expired_rows(server_id: str, now: datetime):
    """到期行（ex < now）或半成品行（已建号但无到期时间）。走本模块 Session。"""
    with Session() as session:
        try:
            return session.query(XserverAccount).filter(
                XserverAccount.server_id == server_id,
                XserverAccount.embyid.isnot(None), XserverAccount.embyid != '',
                or_(XserverAccount.ex < now, XserverAccount.ex.is_(None)),
            ).all()
        except Exception as e:
            LOGGER.error(f"【xserver】acc_expired_rows 失败 {server_id}: {type(e).__name__}")
            return []


def xacc_add(server_id: str, tg: int, embyid: str, name: str, pwd: str, pwd2: str,
             ex: datetime, lv: str = 'b', us: int = 0, pool: str = POOL_MAIN) -> bool:
    with Session() as session:
        try:
            session.add(XserverAccount(server_id=server_id, tg=tg, embyid=embyid, name=name,
                                       pwd=pwd, pwd2=pwd2, lv=lv, cr=datetime.now(), ex=ex,
                                       us=us, pool=pool))
            session.commit()
            return True
        except Exception as e:
            LOGGER.error(f"【xserver】acc_add 失败 {server_id}/{tg}: {type(e).__name__}")
            session.rollback()
            return False


def xacc_update(server_id: str, tg: int, *, expected_id=None, **kwargs) -> Optional[bool]:
    """只有目标仍是同一个账号时才更新。提交不明先核对，无法确认时返回 None。"""
    key = (server_id, tg)
    try:
        with Session.begin() as session:
            row = session.get(XserverAccount, key, with_for_update=True)
            if row is None or (expected_id is not None and row.embyid != expected_id):
                return False
            for k, v in kwargs.items():
                setattr(row, k, v)
        return True
    except Exception as exc:
        LOGGER.error(f"【xserver】acc_update 失败 {server_id}/{tg}: {type(exc).__name__}")
        try:
            with Session() as session:
                saved = session.get(XserverAccount, key, with_for_update=True)
                if not saved or (expected_id is not None and saved.embyid != expected_id):
                    return None
                return all(getattr(saved, k) == v for k, v in kwargs.items())
        except Exception:
            return None


def xacc_delete(server_id: str, tg: int) -> bool:
    with Session() as session:
        try:
            cnt = session.query(XserverAccount).filter(
                XserverAccount.server_id == server_id,
                XserverAccount.tg == tg).delete()
            session.commit()
            return cnt > 0
        except Exception as e:
            LOGGER.error(f"【xserver】acc_delete 失败 {server_id}/{tg}: {type(e).__name__}")
            session.rollback()
            return False


def xacc_release(account, *, keep_grant: bool) -> bool:
    """只清理本次远端操作对应的账号，和原池退名额一起提交。管理员删除包含待用资格。"""
    try:
        with Session.begin() as session:
            row = session.get(XserverAccount, (account.server_id, account.tg), with_for_update=True)
            if row is None or row.embyid != account.embyid:
                return False
            if row.embyid:
                _, used = _pool_cols(row.pool)
                session.query(XserverQuota).filter(
                    XserverQuota.server_id == row.server_id, used > 0
                ).update({used: used - 1, XserverQuota.update_time: datetime.now()},
                         synchronize_session=False)
            if keep_grant and (row.us or 0) > 0:
                row.embyid = row.name = row.pwd = row.pwd2 = None
                row.cr = row.ex = row.pool = None
                row.lv = 'd'
            else:
                session.delete(row)
        return True
    except Exception as exc:
        LOGGER.error(f"【xserver】清理账号和回收名额失败：{type(exc).__name__}")
        return False


def xs_renew_ex(ex, lv, days: int, now: datetime) -> datetime:
    """
    体验服续期规则（续期码与付费续期共用）：没到期且状态正常的顺延；
    已到期或被封印的从现在起算（不解封，解封由管理员 /xsext 处理）。
    """
    base = ex if (ex and ex > now and lv == 'b') else now
    return base + timedelta(days=days)


def xs_grant_in_session(session, server_id: str, tg: int, days: int) -> int:
    """
    在调用方事务里发放/累加开号资格（不提交），返回累加后的资格天数。
    无行则建行（embyid 为空即待开号）；有行（含已开号）则累加，留作下次开号使用。
    资格码兑换、管理员发放、付费购买共用这一条规则。
    """
    row = session.query(XserverAccount).filter(
        XserverAccount.server_id == server_id,
        XserverAccount.tg == tg).with_for_update().first()
    if row is None:
        session.add(XserverAccount(server_id=server_id, tg=tg, us=int(days), lv='d'))
        return int(days)
    row.us = int(row.us or 0) + int(days)
    return row.us


def xs_renew_in_session(session, server_id: str, tg: int, days: int, now: datetime = None):
    """
    在调用方事务里按续期码规则续期（不提交）。没有已开通的体验号时与续期码一样转为开号资格。
    :return: ('renewed', 新到期时间) 或 ('granted', 累加后的资格天数)
    """
    now = now or datetime.now()
    row = session.query(XserverAccount).filter(
        XserverAccount.server_id == server_id,
        XserverAccount.tg == tg).with_for_update().first()
    if row is None or not row.embyid:
        return 'granted', xs_grant_in_session(session, server_id, tg, days)
    row.ex = xs_renew_ex(row.ex, row.lv, days, now)
    return 'renewed', row.ex


def xacc_grant(server_id: str, tg: int, days: int) -> bool:
    """发放/累加开号资格：无行则建行（embyid 为空即待开号），有行则累加天数"""
    with Session() as session:
        try:
            xs_grant_in_session(session, server_id, tg, days)
            session.commit()
            return True
        except Exception as e:
            LOGGER.error(f"【xserver】acc_grant 失败 {server_id}/{tg}: {type(e).__name__}")
            session.rollback()
            return False


# ---------------- code ----------------

def xcode_add(code_list: list, server_id: str, tg: int, us: int, kind: str = 'reg') -> bool:
    """批量添加注册码，重复 code 跳过"""
    with Session() as session:
        try:
            session.add_all([XserverCode(code=c, server_id=server_id, tg=tg, us=us, kind=kind)
                             for c in code_list])
            session.commit()
            return True
        except Exception as e:
            LOGGER.error(f"【xserver】code_add 失败: {type(e).__name__}")
            session.rollback()
            return False


def xcode_get(code: str):
    with Session() as session:
        try:
            return session.query(XserverCode).filter(XserverCode.code == code).first()
        except Exception as e:
            LOGGER.error(f"【xserver】code_get 失败: {type(e).__name__}")
            return None


def xcode_reg_used_by(server_id: str, tg: int):
    """用户是否已兑换过开号资格码；查询失败返回 None。"""
    with Session() as session:
        try:
            return session.query(XserverCode).filter(
                XserverCode.server_id == server_id,
                XserverCode.kind == 'reg',
                XserverCode.used == tg,
            ).first() is not None
        except Exception as e:
            LOGGER.error(f"【xserver】code_reg_used 查询失败 {server_id}/{tg}: {type(e).__name__}")
            return None


def xcode_redeem(code: str, tg: int):
    """同一事务占码和入账。返回 (入账类别, 服务器, 天数, 累计资格或到期时间)。"""
    try:
        with Session.begin() as session:
            cnt = session.query(XserverCode).filter(
                XserverCode.code == code,
                XserverCode.used.is_(None),
            ).update({XserverCode.used: tg, XserverCode.usedtime: datetime.now()},
                     synchronize_session=False)
            if cnt != 1:
                return None, None, 0, None
            row = session.get(XserverCode, code)
            sid, days = row.server_id, int(row.us or 0)
            if '-XREG_' in code:
                total = xs_grant_in_session(session, sid, tg, days)
                session.flush()
                account = session.get(XserverAccount, (sid, tg))
                return ('saved' if account.embyid else 'granted'), sid, days, total
            action, value = xs_renew_in_session(session, sid, tg, days)
            return action, sid, days, value
    except Exception as exc:
        LOGGER.error(f"【xserver】code_redeem 失败: {type(exc).__name__}")
        return None, None, 0, None


def xcode_unused_of(server_id: str, kind: str = 'reg'):
    with Session() as session:
        try:
            return session.query(XserverCode).filter(
                XserverCode.server_id == server_id,
                XserverCode.kind == kind,
                XserverCode.used.is_(None)).count()
        except Exception as e:
            LOGGER.error(f"【xserver】code_unused 统计失败: {type(e).__name__}")
            return 0


def _xcode_query(session, server_id: str, kind: str, is_used):
    query = session.query(XserverCode).filter(
        XserverCode.server_id == server_id,
        XserverCode.kind == kind,
    )
    if is_used is not None:
        query = query.filter(XserverCode.used.isnot(None) if is_used
                             else XserverCode.used.is_(None))
    return query


def xcode_days_of(server_id: str, kind: str, is_used):
    """当前服务器、类型和使用状态下可筛选的有效天数。"""
    with Session() as session:
        try:
            rows = _xcode_query(session, server_id, kind, is_used).with_entities(
                XserverCode.us).distinct().order_by(XserverCode.us.asc()).all()
            return [int(days or 0) for (days,) in rows]
        except Exception as e:
            LOGGER.error(f"【xserver】code_days 查询失败 {server_id}/{kind}: {type(e).__name__}")
            return []


def xcode_list(server_id: str, kind: str, is_used,
               page: int = 0, page_size: int = 10, days=None):
    """按服务器、类型、状态与天数分页查询；None 表示全部状态/天数。"""
    with Session() as session:
        try:
            query = _xcode_query(session, server_id, kind, is_used)
            if days is not None:
                query = query.filter(XserverCode.us == days)
            query = query.order_by(XserverCode.us.asc(), XserverCode.usedtime.desc(),
                                   XserverCode.code.asc())
            total = query.count()
            rows = query.offset(max(0, page) * page_size).limit(page_size).all()
            return rows, total
        except Exception as e:
            LOGGER.error(f"【xserver】code_list 查询失败 {server_id}/{kind}/{is_used}: {type(e).__name__}")
            return [], 0
