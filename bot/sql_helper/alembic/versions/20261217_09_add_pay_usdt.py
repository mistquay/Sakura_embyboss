"""pay_order：USDT（BEpusdt）付款通道的列

Revision ID: 20261217_09
Revises: 20261215_08
Create Date: 2026-12-17 20:00:00

新增 USDT 付款方式（自建 BEpusdt）。只加列和索引，不改旧数据：
- pay_channel：付款通道，空 = 易支付（旧订单、易支付订单都是空），usdt = BEpusdt
- crypto_amount：应付（= 实收）加密货币数额（BEpusdt 原样返回的字符串）
- crypto_address：收款地址
- crypto_tx_hash：链上交易哈希（到账后才有），带普通索引，退款争议时按哈希反查订单
USDT 订单的 pay_type 存交易类型（如 usdt.trc20，最长 13 字符，原列 VARCHAR(16) 放得下），trade_no 存 BEpusdt trade_id。

回滚到上一版镜像时：旧代码不认识本 revision，启动迁移会报 Can't locate revision。先执行
UPDATE alembic_version SET version_num='20261215_08'; 再起旧镜像即可（新增的列旧代码不读，留着无害）。
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "20261217_09"
down_revision = "20261215_08"
branch_labels = None
depends_on = None

_INDEX = "ix_pay_order_crypto_tx_hash"
_COLUMNS = (
    ("pay_channel", "VARCHAR(16) NULL"),
    ("crypto_amount", "VARCHAR(40) NULL"),
    ("crypto_address", "VARCHAR(128) NULL"),
    ("crypto_tx_hash", "VARCHAR(128) NULL"),
)


def _columns(table):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _indexes(table):
    return {i["name"] for i in sa.inspect(op.get_bind()).get_indexes(table)}


def upgrade() -> None:
    existing = _columns("pay_order")
    for name, ddl in _COLUMNS:
        if name not in existing:
            op.execute(f"ALTER TABLE `pay_order` ADD COLUMN `{name}` {ddl};")
    if _INDEX not in _indexes("pay_order"):
        op.execute(f"CREATE INDEX `{_INDEX}` ON `pay_order` (`crypto_tx_hash`);")


def downgrade() -> None:
    if _INDEX in _indexes("pay_order"):
        op.execute(f"DROP INDEX `{_INDEX}` ON `pay_order`;")
    existing = _columns("pay_order")
    for name, _ in reversed(_COLUMNS):
        if name in existing:
            op.execute(f"ALTER TABLE `pay_order` DROP COLUMN `{name}`;")
