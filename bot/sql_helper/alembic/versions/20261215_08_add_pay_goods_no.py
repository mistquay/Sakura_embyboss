"""pay_order.goods_no：传给支付平台的不透明商品编号

Revision ID: 20261215_08
Revises: 20261213_07
Create Date: 2026-12-15 22:00:00

下单时传给易支付的商品名称（name）不再是真实商品名，改为 DJ + 下单时间 yyyyMMddHHmmss + 6 位随机数字，
平台订单通知里看不出买的是什么。编号记在 pay_order.goods_no 上（唯一索引），管理员按它反查订单和用户。
只加列和索引，不改旧数据：旧订单的 goods_no 为空（它们当时传的是真实商品名），回调照常处理。
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "20261215_08"
down_revision = "20261213_07"
branch_labels = None
depends_on = None

_INDEX = "ux_pay_order_goods_no"


def _columns(table):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _indexes(table):
    return {i["name"] for i in sa.inspect(op.get_bind()).get_indexes(table)}


def upgrade() -> None:
    if "goods_no" not in _columns("pay_order"):
        op.execute("ALTER TABLE `pay_order` ADD COLUMN `goods_no` VARCHAR(32) NULL;")
    if _INDEX not in _indexes("pay_order"):
        op.execute(f"CREATE UNIQUE INDEX `{_INDEX}` ON `pay_order` (`goods_no`);")


def downgrade() -> None:
    if _INDEX in _indexes("pay_order"):
        op.execute(f"DROP INDEX `{_INDEX}` ON `pay_order`;")
    if "goods_no" in _columns("pay_order"):
        op.execute("ALTER TABLE `pay_order` DROP COLUMN `goods_no`;")
