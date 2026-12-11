"""add server_id to pay_product / pay_order (体验服商品)

Revision ID: 20261211_06
Revises: 20261210_05
Create Date: 2026-12-11 10:00:00

体验服商品绑定一台体验服；订单快照所属体验服。主服商品 / 订单为空，旧数据不受影响。
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "20261211_06"
down_revision = "20261210_05"
branch_labels = None
depends_on = None

_TABLES = ("pay_product", "pay_order")


def _has_column(table, column):
    inspector = sa.inspect(op.get_bind())
    return column in {c["name"] for c in inspector.get_columns(table)}


def upgrade() -> None:
    for table in _TABLES:
        if not _has_column(table, "server_id"):
            op.execute(f"ALTER TABLE `{table}` ADD COLUMN `server_id` VARCHAR(50) NULL;")


def downgrade() -> None:
    for table in _TABLES:
        if _has_column(table, "server_id"):
            op.execute(f"ALTER TABLE `{table}` DROP COLUMN `server_id`;")
