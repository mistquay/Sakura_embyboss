"""只读取连接池选项，在隔离测试库模拟服务端回收空闲连接。"""
import ast

from sqlalchemy import create_engine, text
from sqlalchemy.pool import QueuePool

from conftest import DB_URL, ROOT


def test_checkout_replaces_stale_idle_connection():
    module = ast.parse((ROOT / "bot/sql_helper/__init__.py").read_text(encoding="utf-8"))
    call = next(node for node in ast.walk(module) if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name) and node.func.id == "create_engine")
    options = {kw.arg: ast.literal_eval(kw.value) for kw in call.keywords
               if kw.arg in {"pool_pre_ping", "pool_size"}}
    engine = create_engine(DB_URL or "sqlite://", poolclass=QueuePool, **options)
    try:
        with engine.connect() as conn:
            raw = conn.connection.driver_connection
            assert conn.scalar(text("SELECT 1")) == 1
        raw.close()
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT 2")) == 2
    finally:
        engine.dispose()
