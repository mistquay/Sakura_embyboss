"""
基本的sql操作
"""
from bot.sql_helper import Base, Session
from sqlalchemy import Column, BigInteger, String, DateTime, Integer, case
from sqlalchemy import func
from sqlalchemy import and_, or_, bindparam
from bot import LOGGER



class Emby(Base):
    """
    emby表，tg主键，默认值lv，us，iv
    """
    __tablename__ = 'emby'
    tg = Column(BigInteger, primary_key=True, autoincrement=False)
    embyid = Column(String(255), nullable=True)
    name = Column(String(255), nullable=True)
    pwd = Column(String(255), nullable=True)
    pwd2 = Column(String(255), nullable=True)
    lv = Column(String(1), default='d')
    cr = Column(DateTime, nullable=True)
    ex = Column(DateTime, nullable=True)
    us = Column(Integer, default=0)
    iv = Column(Integer, default=0)
    ch = Column(DateTime, nullable=True)


def emby_has_account():
    """查询条件：有 Emby 账户（embyid 非空且不是空串）。
    注意不能写成 `Emby.embyid is not None`：那是 Python 的身份判断，恒为 True，filter(True) 等于不过滤。"""
    return and_(Emby.embyid.isnot(None), Emby.embyid != '')


def sql_managed_emby_ids():
    """读取主服两类托管账号 ID；查询失败必须抛出，不能当成空名单。"""
    from bot.sql_helper.sql_emby2 import Emby2

    with Session() as session:
        rows = session.query(Emby.embyid).union(session.query(Emby2.embyid)).all()
        return {row[0] for row in rows if row[0]}


def sql_media_bindings():
    """定时任务一次读出绑定。多条 TG 记录或跨表重复的媒体 ID 标成 None。"""
    from bot.sql_helper.sql_emby2 import Emby2

    with Session() as session:
        rows = (session.query(Emby.tg, Emby.embyid, Emby.lv, Emby2.embyid.label("unbound"))
                .outerjoin(Emby2, Emby.embyid == Emby2.embyid).filter(emby_has_account()).all())
    bindings = {}
    for row in rows:
        bindings[row.embyid] = None if row.unbound or row.embyid in bindings else row
    return bindings


def sql_add_emby(tg: int):
    """
    添加一条emby记录，如果tg已存在则忽略
    """
    with Session() as session:
        try:
            emby = Emby(tg=tg)
            session.add(emby)
            session.commit()
        except:
            pass

def sql_delete_emby_by_tg(tg):
    """
    根据tg删除一条emby记录
    """
    with Session() as session:
        try:
            emby = session.query(Emby).filter(Emby.tg == tg).first()
            if emby:
                session.delete(emby)
                session.commit()
                LOGGER.info(f"删除数据库记录成功 {tg}")
                return True
            else:
                LOGGER.info(f"数据库记录不存在 {tg}")
                return False
        except Exception as e:
            LOGGER.error(f"删除数据库记录时发生异常 {type(e).__name__}")
            session.rollback()
            return False

def sql_exchange_level(tg, embyid, old_lv, new_lv, cost):
    """确认窗口内余额、账户或等级可能改变，按当前状态一次性扣款和变更等级。"""
    try:
        with Session.begin() as session:
            return session.query(Emby).filter(
                Emby.tg == tg, Emby.embyid == embyid, Emby.lv == old_lv, Emby.iv >= cost
            ).update({Emby.iv: Emby.iv - cost, Emby.lv: new_lv}, synchronize_session=False) == 1
    except Exception as exc:
        LOGGER.error(f"积分兑换写库失败 tg={tg}: {type(exc).__name__}")
        return False


def sql_spend_renewal_credit(match, balance, cost, ex):
    """按数据库实时余额扣除自动续期费用，不覆盖等待媒体服时新增的余额。"""
    try:
        with Session.begin() as session:
            return session.query(Emby).filter(match, balance >= cost).update(
                {balance: balance - cost, Emby.ex: ex, Emby.lv: 'b'}, synchronize_session=False
            ) == 1
    except Exception as exc:
        LOGGER.error(f"自动续期写库失败: {type(exc).__name__}")
        return False


def sql_credit_playback(rewards):
    """榜单可以缓存，奖励按增量批量入账。"""
    if not rewards:
        return True
    try:
        with Session.begin() as session:
            table = Emby.__table__
            stmt = table.update().where(table.c.tg == bindparam("recipient")).values(
                iv=func.coalesce(table.c.iv, 0) + bindparam("points"))
            result = session.execute(stmt, [{"recipient": tg, "points": points} for tg, _, points in rewards])
            if result.rowcount != len(rewards):
                session.rollback()
                return False
        return True
    except Exception as exc:
        LOGGER.error(f"观影积分入账失败: {type(exc).__name__}")
        return False


def sql_clear_emby_iv():
    """
    清除所有emby的iv
    """
    with Session() as session:
        try:
            session.query(Emby).update({Emby.iv: 0})
            session.commit()
            return True
        except Exception as e:
            LOGGER.error(f"清除所有emby的iv时发生异常 {type(e).__name__}")
            return False

def sql_delete_emby(tg=None, embyid=None, name=None):
    """
    根据tg, embyid或name删除一条emby记录
    至少需要提供一个参数，如果所有参数都为None，则返回False
    """
    with Session() as session:
        try:
            # 构建条件列表，只包含非None的参数
            conditions = []
            if tg is not None:
                conditions.append(Emby.tg == tg)
            if embyid is not None:
                conditions.append(Emby.embyid == embyid)
            if name is not None:
                conditions.append(Emby.name == name)
            
            # 如果所有参数都为None，返回False
            if not conditions:
                LOGGER.warning("sql_delete_emby: 所有参数都为None，无法删除记录")
                return False
            
            # 使用or_组合所有条件
            condition = or_(*conditions)
            LOGGER.debug(f"删除数据库记录，条件: tg={tg}, embyid={embyid}, name={name}")
            
            # 用filter来过滤，使用with_for_update锁定记录
            emby = session.query(Emby).filter(condition).with_for_update().first()
            if emby:
                LOGGER.info(f"删除数据库记录 {emby.name} - {emby.embyid} - {emby.tg}")
                session.delete(emby)
                try:
                    session.commit()
                    LOGGER.info(f"成功删除数据库记录: tg={tg}, embyid={embyid}, name={name}")
                    return True
                except Exception as e:
                    LOGGER.error(f"删除数据库记录时提交事务失败 {type(e).__name__}")
                    session.rollback()
                    return False
            else:
                LOGGER.info(f"数据库记录不存在: tg={tg}, embyid={embyid}, name={name}")
                return False
        except Exception as e:
            LOGGER.error(f"删除数据库记录时发生异常 {type(e).__name__}")
            session.rollback()
            return False


def sql_adjust_balance(tg, column, delta, minimum, maximum):
    """在同一事务锁定并检查最终数值，避免用旧余额覆盖新入账。"""
    try:
        with Session.begin() as session:
            user = session.get(Emby, tg, with_for_update=True)
            if user is None:
                return "missing", None
            value = (getattr(user, column.key) or 0) + delta
            if not minimum <= value <= maximum:
                return "overflow", None
            setattr(user, column.key, value)
        return "ok", value
    except Exception as exc:
        LOGGER.error(f"调整 {column.key} 失败：{type(exc).__name__}")
        return "error", None


def sql_adjust_batch(level, column, delta):
    """按锁定后的实际余额或到期时间调整，返回已提交的通知清单。"""
    try:
        with Session.begin() as session:
            rows = (session.query(Emby.tg, column)
                    .filter(Emby.lv == level, column.isnot(None))
                    .order_by(Emby.tg).with_for_update().all())
            changes = [(tg, value + delta) for tg, value in rows]
            if changes:
                session.bulk_update_mappings(Emby, [{"tg": tg, column.key: value} for tg, value in changes])
        return changes
    except Exception as exc:
        LOGGER.error(f"批量调整 {column.key} 失败：{type(exc).__name__}")
        return None


def sql_update_embys(some_list: list, method=None):
    """ 根据list中的tg值批量更新一些值 ，此方法不可更新主键"""
    with Session() as session:
        if method == 'iv':
            try:
                mappings = [{"tg": c[0], "iv": c[1]} for c in some_list]
                session.bulk_update_mappings(Emby, mappings)
                session.commit()
                return True
            except:
                session.rollback()
                return False
        if method == 'ex':
            try:
                mappings = [{"tg": c[0], "ex": c[1]} for c in some_list]
                session.bulk_update_mappings(Emby, mappings)
                session.commit()
                return True
            except:
                session.rollback()
                return False
        if method == 'bind':
            try:
                # mappings = [{"name": c[0], "embyid": c[1]} for c in some_list] 没有主键不能插入的这是emby表
                mappings = [{"tg": c[0], "name": c[1], "embyid": c[2]} for c in some_list]
                session.bulk_update_mappings(Emby, mappings)
                session.commit()
                return True
            except Exception as e:
                LOGGER.error(f"批量绑定失败：{type(e).__name__}")
                session.rollback()
                return False


def sql_get_emby(tg, *, raise_on_error=False, unique=False):
    """
    查询一条emby记录，可以根据tg, embyid或者name来查询
    """
    with Session() as session:
        try:
            # MySQL 将 BIGINT 和 '10movie' 比较时会命中 10，反过来也一样。
            key = str(tg)
            matches = [Emby.name == key, Emby.embyid == key]
            if key.isdecimal() and len(key) <= 19 and int(key) < 2**63:
                matches.append(Emby.tg == int(key))
            rows = session.query(Emby).filter(or_(*matches))
            return rows.one_or_none() if unique else rows.first()
        except Exception:
            if raise_on_error:
                raise
            return None


def sql_get_account_exact(*, embyid=None, name=None):
    """按一个明确字段跨绑定表查询。重复记录或查询失败时不猜测目标。"""
    from .sql_emby2 import Emby2
    if bool(embyid) == bool(name):
        return None
    where = {'embyid': embyid} if embyid else {'name': name}
    try:
        with Session() as session:
            bound = session.query(Emby).filter_by(**where).one_or_none()
            unbound = session.query(Emby2).filter_by(**where).one_or_none()
            if bound and unbound:
                LOGGER.warning("查询媒体账号时发现重复绑定，跳过操作")
                return None
            return bound or unbound
    except Exception as exc:
        LOGGER.error(f"查询媒体账号失败：{type(exc).__name__}")
        return None


def sql_matches_media_account(account):
    """对单个账号执行远端操作前，确保媒体 ID 只归属于目标记录。"""
    current = sql_get_account_exact(embyid=account.embyid)
    return current is not None and getattr(current, "tg", None) == getattr(account, "tg", None)


def sql_get_emby_by_embyid(embyid):
    """只按 embyid 精确查一条 emby 记录。"""
    if not embyid:
        return None
    with Session() as session:
        try:
            return session.query(Emby).filter(Emby.embyid == str(embyid)).one_or_none()
        except Exception:
            return None


def sql_get_emby_by_tg(tg, *, raise_on_error=False, for_update=False):
    """
    只按 TG 主键查一条 emby 记录。sql_get_emby 会同时匹配 name / embyid（MySQL 里字符串列和整数比较还会转成数字比），
    可能拿到别人的行；删号等只该操作点击者本人账户的地方用这个。
    """
    with Session() as session:
        try:
            return session.get(Emby, int(tg), with_for_update=for_update)
        except Exception:
            if raise_on_error:
                raise
            return None


# def sql_get_emby_by_embyid(embyid):
#     """
#     Retrieve an Emby object from the database based on the provided Emby ID.
#
#     Parameters:
#         embyid : The Emby ID used to identify the Emby object.
#
#     Returns:
#         tuple: A tuple containing a boolean value indicating whether the retrieval was successful
#                and the retrieved Emby object. If the retrieval was unsuccessful, the boolean value
#                will be False and the Emby object will be None.
#     """
#     with Session() as session:
#         try:
#             emby = session.query(Emby).filter((Emby.embyid == embyid)).first()
#             return True, emby
#         except Exception as e:
#             return False, None


def get_all_emby(condition):
    """
    查询所有emby记录
    """
    with Session() as session:
        try:
            embies = session.query(Emby).filter(condition).all()
            return embies
        except:
            return None


def sql_update_emby(condition, **kwargs):
    """
    更新一条emby记录，根据condition来匹配，然后更新其他的字段
    """
    with Session() as session:
        try:
            # ORM 提交时只按主键写回；条件检查要和写入持有同一行锁。
            emby = session.query(Emby).filter(condition).with_for_update().first()
            if emby is None:
                return False
            # 然后用setattr方法来更新其他的字段，如果有就更新，如果没有就保持原样
            for k, v in kwargs.items():
                setattr(emby, k, v)
            session.commit()
            return True
        except Exception as e:
            LOGGER.error(f"更新账号记录失败：{type(e).__name__}")
            return False


#
# def sql_change_emby(name, new_tg):
#     with Session() as session:
#         try:
#             emby = session.query(Emby).filter_by(name=name).first()
#             if emby is None:
#                 return False
#             emby.tg = new_tg
#             session.commit()
#             return True
#         except Exception as e:
#             print(e)
#             return False


def sql_count_emby():
    """
    # 检索有tg和embyid的emby记录的数量，以及Emby.lv =='a'条件下的数量
    # count = sql_count_emby()
    :return: int, int, int
    """
    with Session() as session:
        try:
            # 使用func.count来计算数量，使用filter来过滤条件
            count = session.query(
                func.count(Emby.tg).label("tg_count"),
                func.count(Emby.embyid).label("embyid_count"),
                func.count(case((Emby.lv == "a", 1))).label("lv_a_count")
            ).first()
        except Exception as e:
            # print(e)
            return None, None, None
        else:
            return count.tg_count, count.embyid_count, count.lv_a_count
