"""调度器实际默认值和管理按钮，所有计划任务均为桩。"""
import asyncio
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

import bot
from conftest import run
from test_cleanup import jobs
from test_callback_ids import env


def test_schedule_button_targets(env):
    kb = env.fb.sched_buttons()
    data = {button.callback_data for row in kb.inline_keyboard for button in row}
    assert not any("sched" in value for value in data)  # 旧版匹配后会直接反转状态
    assert {'jobset-check_ex-0', 'jobset-low_activity-1', 'jobset-partition_check-0'} <= data


def test_real_scheduler_honors_declared_misfire_window(jobs):
    async def check():
        scheduler = jobs.load("func_helper/scheduler").scheduler
        try:
            async def noop():
                pass
            scheduler.add_job(noop, "interval", hours=5, id="test")
            job = scheduler.SCHEDULER.get_job("test")
            assert job.misfire_grace_time == 60
            assert job.max_instances == 1 and job.coalesce
        finally:
            scheduler.shutdown()
            await asyncio.sleep(0)
    run(check())


@pytest.fixture
def controls(jobs, monkeypatch):
    fake = AsyncMock()
    stubs = NS(BotCommands=NS(set_commands=fake), check_restart=fake,
               DbBackupUtils=NS(auto_backup_db=fake), Uplaysinfo=NS(user_plays_rank=fake, check_low_activity=fake),
               day_ranks=fake, week_ranks=fake, check_expired=fake, check_partition_access=fake)
    scheduler = NS(add_job=Mock(return_value=True), remove_job=Mock(return_value=True),
                   SCHEDULER=NS(scheduled_job=lambda *a, **kw: (lambda fn: fn)))
    monkeypatch.setattr(bot, "auto_update", NS(status=False), raising=False)
    monkeypatch.setattr(bot, "schedall", NS(dayrank=False, weekrank=False, dayplayrank=False,
                                           weekplayrank=False, check_ex=False, low_activity=False,
                                           backup_db=False, partition_check=False))
    monkeypatch.setitem(sys.modules, "bot.func_helper.scheduler", NS(scheduler=scheduler))
    monkeypatch.setitem(sys.modules, "bot.scheduler", stubs)
    monkeypatch.setitem(sys.modules, "bot.func_helper.fix_bottons", NS(sched_buttons=Mock(), plays_list_button=fake))

    async def load():
        return jobs.load("modules/panel/sched_panel")

    mod = run(load())
    mod.save_config = Mock()
    mod.callAnswer = mod.editMessage = mod.deleteMessage = AsyncMock()
    return mod


@pytest.mark.parametrize("failure", ["scheduler", "save"])
def test_schedule_failure_does_not_persist_wrong_state(controls, failure):
    if failure == "scheduler":
        controls.scheduler.add_job.return_value = False
    else:
        controls.save_config.side_effect = OSError
    call = NS(data="jobset-check_ex-1", message=NS())
    run(controls.sched_change_policy(None, call))
    assert not controls.schedall.check_ex
    if failure == "scheduler":
        controls.save_config.assert_not_called()
    else:
        controls.scheduler.remove_job.assert_called_once()


def test_repeated_schedule_click_keeps_intended_state(controls):
    call = NS(data="jobset-check_ex-1", message=NS())
    run(controls.sched_change_policy(None, call))
    run(controls.sched_change_policy(None, call))
    assert controls.schedall.check_ex
    controls.scheduler.add_job.assert_called_once()
    controls.scheduler.remove_job.assert_not_called()


def test_legacy_button_refresh_only(controls):
    run(controls.sched_change_policy(None, NS(data="sched-check_ex", message=NS())))
    controls.scheduler.add_job.assert_not_called()
    controls.save_config.assert_not_called()


def test_turn_off_save_failure_reschedules(controls):
    controls.schedall.check_ex = True
    controls.save_config.side_effect = OSError
    run(controls.sched_change_policy(None, NS(data="jobset-check_ex-0", message=NS())))
    assert controls.schedall.check_ex
    controls.scheduler.add_job.assert_called_once()


def test_manual_expiry_finishes_before_notifying(controls):
    events = []

    async def run_job():
        await asyncio.sleep(0)
        events.append("done")

    async def notice(text):
        events.append("notice")

    controls.check_expired = run_job
    msg = NS(command=["check_ex", "true"], reply=AsyncMock(return_value=NS(edit=notice)))
    run(controls.check_ex_admin(None, msg))
    assert events == ["done", "notice"]


@pytest.mark.parametrize("result", [None, (0, 1), (1, 0)])
def test_manual_sync_reports_unavailable_accounts(controls, result):
    controls.sync_favorites = AsyncMock(return_value=result)
    msg = NS(reply=AsyncMock())
    run(controls.sync_favorites_admin(None, msg))
    assert ("✅" in msg.reply.await_args.args[0]) == (result == (1, 0))
