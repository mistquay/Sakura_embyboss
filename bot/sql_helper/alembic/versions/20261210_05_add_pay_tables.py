"""add pay_product / pay_order tables (付费商品与订单)

Revision ID: 20261210_05
Revises: 20260830_04
Create Date: 2026-12-10 12:00:00

MySQL 5.7：utf8mb4；没有 CHECK 约束，金额、库存的校验在代码里；时间字段由 Bot 进程写本地时间。
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "20261210_05"
down_revision = "20260830_04"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS `pay_product` (
          `id` INT NOT NULL AUTO_INCREMENT,
          `name` VARCHAR(64) NOT NULL,
          `kind` VARCHAR(16) NOT NULL,
          `days` INT NULL,
          `price` DECIMAL(10,2) NOT NULL,
          `stock` INT NULL,
          `per_user_limit` INT NULL,
          `enabled` INT NOT NULL DEFAULT 0,
          `sort` INT NOT NULL DEFAULT 0,
          `description` VARCHAR(255) NULL,
          `created_at` DATETIME NOT NULL,
          `updated_at` DATETIME NULL,
          PRIMARY KEY (`id`)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS `pay_order` (
          `out_trade_no` VARCHAR(64) NOT NULL,
          `tg` BIGINT NOT NULL,
          `product_id` INT NOT NULL,
          `product_name` VARCHAR(64) NOT NULL,
          `product_kind` VARCHAR(16) NOT NULL,
          `action` VARCHAR(16) NOT NULL,
          `days` INT NULL,
          `amount` DECIMAL(10,2) NOT NULL,
          `status` VARCHAR(16) NOT NULL,
          `stock_reserved` INT NOT NULL DEFAULT 0,
          `trade_no` VARCHAR(64) NULL,
          `pay_type` VARCHAR(16) NULL,
          `pay_kind` VARCHAR(16) NULL,
          `pay_value` TEXT NULL,
          `chat_id` BIGINT NULL,
          `qr_message_id` INT NULL,
          `created_at` DATETIME NOT NULL,
          `paid_at` DATETIME NULL,
          `fulfilled_at` DATETIME NULL,
          `cancelled_at` DATETIME NULL,
          `expired_at` DATETIME NULL,
          `notify_raw` TEXT NULL,
          `paid_source` VARCHAR(16) NULL,
          `last_query_at` DATETIME NULL,
          `fulfill_attempts` INT NOT NULL DEFAULT 0,
          `last_fulfill_at` DATETIME NULL,
          `manual_reason` VARCHAR(32) NULL,
          `operator_tg` BIGINT NULL,
          `fulfill_note` VARCHAR(255) NULL,
          PRIMARY KEY (`out_trade_no`),
          KEY `ix_pay_order_tg_created` (`tg`, `created_at`),
          KEY `ix_pay_order_status_created` (`status`, `created_at`),
          KEY `ix_pay_order_product_tg` (`product_id`, `tg`)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS `pay_order`;")
    op.execute("DROP TABLE IF EXISTS `pay_product`;")
