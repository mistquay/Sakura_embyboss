"""分区续期与到期扫描交错时以当前授权为准。"""
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import bot
from bot.sql_helper import Session, sql_partition as parts
from conftest import add_user, run
from test_cleanup import jobs


@pytest.fixture
def partition(jobs):
    add_user(10, "old", "b")
    jobs.media.show_folders_by_names = AsyncMock(return_value=True)
    return NS(expiry=jobs.load("scheduler/partition_access"),
              code=jobs.load("modules/commands/partition_code"), media=jobs.media)


def grant(tg=10, eid="old"):
    assert parts.sql_upsert_partition_grant(tg, eid, "p", datetime.now() - timedelta(hours=2))


def test_renewal_during_notification_remains_active(partition):
    grant()
    assert parts.sql_add_partition_codes([dict(code="fixture", partition="p", duration_days=7)])

    async def renew(*args):
        ok, _ = await partition.code._redeem_partition_code("fixture", 10)
        assert ok

    bot.bot.send_message.side_effect = renew
    run(partition.expiry.check_partition_access())
    assert len(parts.sql_get_active_grants_by_user(10, datetime.now())) == 1


def test_expiry_does_not_hide_folders_on_replacement_account(partition):
    grant(eid="previous")
    run(partition.expiry.check_partition_access())
    partition.media.hide_folders_by_names.assert_not_awaited()
    assert not parts.sql_get_expired_grants(datetime.now())


def test_expiry_rechecks_current_grants_for_later_users(partition):
    grant()
    add_user(11, "second", "b")
    grant(tg=11, eid="second")

    async def extend_other(tg, notice):
        if bot.bot.send_message.await_count == 1:
            other, eid = (11, "second") if tg == 10 else (10, "old")
            assert parts.sql_upsert_partition_grant(other, eid, "p", datetime.now() + timedelta(days=3))

    bot.bot.send_message.side_effect = extend_other
    run(partition.expiry.check_partition_access())
    partition.media.hide_folders_by_names.assert_awaited_once()
    assert len(parts.sql_get_active_grants_for_users([10, 11], datetime.now())) == 1


def test_redeem_updates_binding_and_reports_media_failure(partition):
    grant(eid="previous")
    assert parts.sql_add_partition_codes([dict(code="fixture", partition="p", duration_days=7)])
    partition.media.show_folders_by_names.return_value = False
    ok, message = run(partition.code._redeem_partition_code("fixture", 10))
    assert not ok and "管理员" in message
    assert parts.sql_get_active_grants_by_user(10, datetime.now())[0].embyid == "old"


def test_another_active_partition_preserves_overlapping_library(partition):
    grant()
    bot.partition_libs["other"] = ["lib"]
    assert parts.sql_upsert_partition_grant(10, "old", "other", datetime.now() + timedelta(days=1))
    run(partition.expiry.check_partition_access())
    partition.media.hide_folders_by_names.assert_not_awaited()
    assert not parts.sql_get_expired_grants(datetime.now())
    assert len(parts.sql_get_active_grants_by_user(10, datetime.now())) == 1
