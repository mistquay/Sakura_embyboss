"""体验服管理加强：查人 / 退款标记 / 购买黑名单

Revision ID: 20261213_07
Revises: 20261211_06
Create Date: 2026-12-13 16:00:00

只加列、加表，不改旧数据：
- pay_order：notice_code（付费开通时群提示里显示的打码码）、tg_username / tg_name（下单时 TG 资料快照）、
  refunded_at / refund_note（管理员标记退款 / 拒付），以及 trade_no 索引（按平台单号查）。
- tg_profile：最近一次见到的 TG 用户名 / 昵称。
- xserver_open_log：每次体验服开号一行（开号时间、到期、开通方式），账号删除后仍可查；现有账号各回填一条（开通方式 NULL）。
- pay_blacklist：购买黑名单（不能再买体验服商品）。
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "20261213_07"
down_revision = "20261211_06"
branch_labels = None
depends_on = None

_ORDER_COLUMNS = (
    ("notice_code", "VARCHAR(96) NULL"),
    ("tg_username", "VARCHAR(64) NULL"),
    ("tg_name", "VARCHAR(128) NULL"),
    ("refunded_at", "DATETIME NULL"),
    ("refund_note", "VARCHAR(255) NULL"),
)


def _columns(table):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _indexes(table):
    return {i["name"] for i in sa.inspect(op.get_bind()).get_indexes(table)}


def upgrade() -> None:
    have = _columns("pay_order")
    for name, ddl in _ORDER_COLUMNS:
        if name not in have:
            op.execute(f"ALTER TABLE `pay_order` ADD COLUMN `{name}` {ddl};")
    if "ix_pay_order_trade_no" not in _indexes("pay_order"):
        op.execute("CREATE INDEX `ix_pay_order_trade_no` ON `pay_order` (`trade_no`);")

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS `tg_profile` (
          `tg` BIGINT NOT NULL,
          `username` VARCHAR(64) NULL,
          `name` VARCHAR(128) NULL,
          `updated_at` DATETIME NULL,
          PRIMARY KEY (`tg`),
          KEY `ix_tg_profile_username` (`username`)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS `xserver_open_log` (
          `id` INT NOT NULL AUTO_INCREMENT,
          `server_id` VARCHAR(50) NOT NULL,
          `tg` BIGINT NOT NULL,
          `emby_name` VARCHAR(255) NULL,
          `opened_at` DATETIME NOT NULL,
          `ex` DATETIME NULL,
          `channel` VARCHAR(16) NULL,
          `days` INT NULL,
          PRIMARY KEY (`id`),
          KEY `ix_xserver_open_log_sid_opened` (`server_id`, `opened_at`),
          KEY `ix_xserver_open_log_tg` (`tg`)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
        """
    )
    # 回填：现有账号各补一条开号流水（开通方式未知记 NULL），免得它们到期删除后连用户名、到期时间都查不到
    op.execute(
        """
        INSERT INTO `xserver_open_log` (`server_id`, `tg`, `emby_name`, `opened_at`, `ex`, `channel`, `days`)
        SELECT a.`server_id`, a.`tg`, a.`name`, a.`cr`, a.`ex`, NULL, NULL
        FROM `xserver_account` a
        WHERE a.`embyid` IS NOT NULL AND a.`cr` IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM `xserver_open_log` l
                          WHERE l.`server_id` = a.`server_id` AND l.`tg` = a.`tg` AND l.`opened_at` = a.`cr`);
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS `pay_blacklist` (
          `tg` BIGINT NOT NULL,
          `reason` VARCHAR(255) NULL,
          `out_trade_no` VARCHAR(64) NULL,
          `operator_tg` BIGINT NULL,
          `created_at` DATETIME NOT NULL,
          PRIMARY KEY (`tg`)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS `pay_blacklist`;")
    op.execute("DROP TABLE IF EXISTS `xserver_open_log`;")
    op.execute("DROP TABLE IF EXISTS `tg_profile`;")
    if "ix_pay_order_trade_no" in _indexes("pay_order"):
        op.execute("DROP INDEX `ix_pay_order_trade_no` ON `pay_order`;")
    have = _columns("pay_order")
    for name, _ in reversed(_ORDER_COLUMNS):
        if name in have:
            op.execute(f"ALTER TABLE `pay_order` DROP COLUMN `{name}`;")
