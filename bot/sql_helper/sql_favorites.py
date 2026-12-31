from datetime import datetime
from sqlalchemy import Column, Integer, String, DateTime, UniqueConstraint
from bot.sql_helper import Base, Session
from bot import LOGGER

class EmbyFavorites(Base):
    """Emby收藏记录表"""
    __tablename__ = 'emby_favorites'
    
    id = Column(Integer, primary_key=True, autoincrement=True)
    embyid = Column(String(64), nullable=False, comment="Emby用户ID")
    embyname = Column(String(128), nullable=False, comment="Emby用户名")
    item_id = Column(String(64), nullable=False, comment="Emby项目ID")
    item_name = Column(String(256), nullable=False, comment="项目名称")
    created_at = Column(DateTime, default=datetime.now, comment="收藏时间")
    
    # 创建联合唯一索引
    __table_args__ = (
        UniqueConstraint('embyid', 'item_id', name='uix_emby_item'),
    )


def sql_add_favorites(embyid: str, embyname: str, item_id: str, item_name: str, is_favorite: bool = True) -> bool:
    """按表的唯一键 (embyid, item_id) 更新；换服后的 ID 迁移由绑定同步单独处理。"""
    if not embyid or not item_id:
        return False
    try:
        with Session.begin() as session:
            row = session.query(EmbyFavorites).filter_by(embyid=embyid, item_id=item_id).with_for_update().first()
            if is_favorite:
                if row is None:
                    row = EmbyFavorites(embyid=embyid, item_id=item_id)
                    session.add(row)
                row.embyname = embyname
                row.item_name = item_name
                row.created_at = datetime.now()
            elif row is not None:
                session.delete(row)
        return True
    except Exception as exc:
        LOGGER.error(f"操作收藏记录失败: {type(exc).__name__}")
        return False


def _snapshot(session, embyid, lock=False):
    query = session.query(EmbyFavorites.item_id, EmbyFavorites.item_name, EmbyFavorites.embyname).filter_by(
        embyid=embyid)
    return set((query.with_for_update() if lock else query).all())


def sql_favorite_snapshot(embyid: str):
    with Session() as session:
        return _snapshot(session, embyid)


def sql_replace_favorites(embyid: str, embyname: str, items: dict, before) -> bool:
    """每个媒体账号一次提交，写入中断时保留上轮的完整收藏。"""
    try:
        if before == {(key, name, embyname) for key, name in items.items()}:
            return True
        with Session.begin() as session:
            if _snapshot(session, embyid, lock=True) != before:
                LOGGER.info("同步期间收藏已发生变化，本轮跳过")
                return False
            session.query(EmbyFavorites).filter_by(embyid=embyid).delete(synchronize_session=False)
            session.add_all(EmbyFavorites(embyid=embyid, embyname=embyname, item_id=item_id, item_name=name)
                            for item_id, name in items.items())
        return True
    except Exception as exc:
        LOGGER.error(f"同步收藏记录失败: {type(exc).__name__}")
        return False


def sql_get_favorites(embyid: str, page: int = 1, page_size: int = 20) -> list:
    """获取Emby用户的收藏记录"""
    try:
        with Session() as session:
            return session.query(EmbyFavorites).filter(EmbyFavorites.embyid == embyid).offset((page - 1) * page_size).limit(page_size).all()
    except Exception as e:
        LOGGER.error(f"获取收藏记录失败: {type(e).__name__}")
        return []
    
def sql_update_favorites(condition, **kwargs):
    """
    更新收藏记录，根据condition来匹配，批量更新所有符合条件的记录
    处理唯一约束冲突的情况
    """
    with Session() as session:
        try:
            favorites = session.query(EmbyFavorites).filter(condition).all()
            if not favorites:
                return True 

            new_embyid = kwargs.get('embyid')
            if not new_embyid:
                # 如果没有要更新的embyid，使用原来的逻辑
                for favorite in favorites:
                    for k, v in kwargs.items():
                        setattr(favorite, k, v)
                session.commit()
                LOGGER.info(f"收藏记录更新完成，成功更新 {len(favorites)} 条记录")
                return True
            
            # 处理embyid更新的情况，需要特殊处理唯一约束冲突
            success_count = 0
            items_to_update = {}  # 用于跟踪即将更新的 (embyid, item_id) 组合
            
            for favorite in favorites:
                try:
                    item_id = favorite.item_id
                    combination_key = (new_embyid, item_id)
                    
                    # 检查是否已经在当前批次中处理过这个组合
                    if combination_key in items_to_update:
                        LOGGER.warning(f"删除重复收藏记录(批次内重复): {favorite.embyname} -> {favorite.item_name}")
                        session.delete(favorite)
                        continue
                    
                    # 查找数据库中是否已存在相同的 (embyid, item_id) 组合
                    existing = session.query(EmbyFavorites).filter(
                        EmbyFavorites.embyid == new_embyid,
                        EmbyFavorites.item_id == item_id,
                        EmbyFavorites.id != favorite.id  # 排除当前记录
                    ).first()
                    
                    if existing:
                        # 如果存在冲突，删除当前记录，保留已存在的记录
                        LOGGER.warning(f"删除重复收藏记录(数据库冲突): {favorite.embyname} -> {favorite.item_name}")
                        session.delete(favorite)
                    else:
                        # 没有冲突，标记要更新并执行更新
                        items_to_update[combination_key] = favorite
                        for k, v in kwargs.items():
                            setattr(favorite, k, v)
                        success_count += 1
                        
                except Exception as e:
                    LOGGER.error(f"处理单条收藏记录失败: {type(e).__name__}")
                    continue
                    
            session.commit()
            LOGGER.info(f"收藏记录更新完成，成功更新 {success_count} 条记录，删除 {len(favorites) - success_count} 条重复记录")
            return True
            
        except Exception as e:
            session.rollback()
            LOGGER.error(f"更新收藏记录失败: {type(e).__name__}")
            return False
