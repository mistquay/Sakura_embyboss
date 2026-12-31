#!/usr/bin/env python3
"""
在真实 MySQL（如 docker mysql:5.7）上验证付费表迁移 20261210_05：从空库 upgrade head → 检查表结构 →
与模型做一次 autogenerate 比较（只看 pay_ 表）→ downgrade 到 20260830_04（表消失）→ 再 upgrade head。

用法（在一个放着临时 config.json 的目录里运行，config.json 的 db_* 指向测试库，不要指向生产库）：
    cd <临时目录> && PYTHONPATH=<仓库根> python <仓库根>/scripts/pay_mysql_migration_check.py
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["SAKURA_RUNNING_MIGRATIONS"] = "1"  # 导入 bot.sql_helper 时不自动迁移，由本脚本控制

from alembic import command  # noqa: E402
from alembic.autogenerate import compare_metadata  # noqa: E402
from alembic.config import Config  # noqa: E402
from alembic.migration import MigrationContext  # noqa: E402
from alembic.script import ScriptDirectory  # noqa: E402
from sqlalchemy import inspect, text  # noqa: E402

from bot.sql_helper import DATABASE_URL, Base, engine  # noqa: E402
from bot.sql_helper import sql_pay  # noqa: E402,F401


def alembic_config() -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "bot" / "sql_helper" / "alembic"))
    cfg.set_main_option("sqlalchemy.url", DATABASE_URL.replace("%", "%%"))
    return cfg


def tables() -> set:
    return set(inspect(engine).get_table_names())


def current_revision() -> str:
    with engine.connect() as conn:
        return conn.execute(text("SELECT version_num FROM alembic_version")).scalar()


def pay_diffs() -> list:
    with engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"compare_type": True})
        diffs = compare_metadata(ctx, Base.metadata)
    keep = []
    for diff in diffs:
        flat = str(diff)
        if "pay_product" in flat or "pay_order" in flat:
            keep.append(diff)
    return keep


def check_head(cfg: Config) -> None:
    expected = ScriptDirectory.from_config(cfg).get_current_head()
    assert expected and current_revision() == expected, current_revision()
    assert {"pay_product", "pay_order"} <= tables(), tables()
    cols = {c["name"] for c in inspect(engine).get_columns("pay_order")}
    assert {"server_id", "notice_code", "refunded_at", "goods_no", "pay_channel", "crypto_amount",
            "crypto_address", "crypto_tx_hash"} <= cols, cols


def main() -> int:
    with engine.connect() as conn:
        version = conn.execute(text("SELECT VERSION()")).scalar()
        charset = conn.execute(text("SELECT @@character_set_database")).scalar()
    print(f"MySQL {version}, database charset {charset}")
    cfg = alembic_config()

    command.upgrade(cfg, "head")
    check_head(cfg)
    with engine.connect() as conn:
        create = conn.execute(text("SHOW CREATE TABLE pay_order")).fetchone()[1]
    assert "utf8mb4" in create and "decimal(10,2)" in create.lower(), create
    diffs = pay_diffs()
    print("autogenerate diffs on pay tables:", diffs or "none")
    print("upgrade head: OK ->", current_revision())

    command.downgrade(cfg, "20261210_05")
    cols = {c["name"] for c in inspect(engine).get_columns("pay_product")}
    assert "server_id" not in cols and {"pay_product", "pay_order"} <= tables(), cols
    print("downgrade to 20261210_05: OK, server_id dropped, pay tables kept")
    command.upgrade(cfg, "head")
    check_head(cfg)

    command.downgrade(cfg, "20260830_04")
    assert current_revision() == "20260830_04", current_revision()
    assert not ({"pay_product", "pay_order"} & tables()), tables()
    print("downgrade to 20260830_04: OK, pay tables dropped")

    command.upgrade(cfg, "head")
    check_head(cfg)
    print("re-upgrade head: OK")
    return 1 if diffs else 0


if __name__ == "__main__":
    sys.exit(main())
