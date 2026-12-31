"""只加载真实媒体服务方法，所有网络请求均由桩应答。"""
import importlib.util
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import bot
from conftest import ROOT, run


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "bot" / "func_helper" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def media(monkeypatch, db):
    for key, value in dict(emby_url="http://unused.invalid", emby_api="", emby_block=[], extra_emby_libs=[],
                           bot_name="", ranks=None, schedall=None).items():
        monkeypatch.setattr(bot, key, value, raising=False)
    monkeypatch.setitem(sys.modules, "bot.func_helper.utils", load("utils"))
    main = load("emby")
    monkeypatch.setitem(sys.modules, "bot.func_helper.emby", main)
    main.pwd_create = AsyncMock(return_value=None)
    main.pwd_policy = lambda *args, **kwargs: {}
    ext = load("xserver")
    server = ext._build(NS(url="http://unused.invalid", api="", id="s", name="s", limit=2, block_libs=[]))
    main.emby._request = AsyncMock()
    server._request = AsyncMock()
    return NS(main=main.emby, ext=server, result=main.EmbyApiResult)


@pytest.mark.parametrize("stage", ["password", "policy", "exception"])
@pytest.mark.parametrize("server", ["main", "ext"])
def test_partial_creation_rolls_back_only_the_new_account(media, stage, server):
    svc = getattr(media, server)
    ok = media.result(True)
    requests = [media.result(True, {"Id": "new-id"})]
    if stage == "policy":
        requests.append(ok)
    requests.extend([TimeoutError() if stage == "exception" else media.result(False), ok])
    svc._request.side_effect = requests
    create = svc.emby_create if server == "main" else svc.emby_create_x
    assert not run(create("acct", 5))
    assert svc._request.await_args.args == ("DELETE", "/emby/Users/new-id")


@pytest.mark.parametrize("response", [None, {}])
def test_unknown_create_result_never_deletes_anyone(media, response):
    media.main._request.return_value = media.result(bool(response is not None), response)
    assert not run(media.main.emby_create("acct", 5))
    assert media.main._request.await_count == 1


@pytest.mark.parametrize("action", ["hide", "show"])
@pytest.mark.parametrize("stage", ["user", "folders"])
def test_library_lookup_outage_never_writes_an_empty_policy(media, action, stage):
    svc = media.main
    svc.user = AsyncMock(return_value=(stage != "user", {"Policy": {"EnabledFolders": ["keep"]}}))
    svc._request.return_value = media.result(stage != "folders", [{"Guid": "one", "Name": "target"}])
    svc.update_user_enabled_folder = AsyncMock(return_value=True)
    change = getattr(svc, action + "_folders_by_names")
    assert not run(change("acct", ["target"]))
    svc.update_user_enabled_folder.assert_not_awaited()


@pytest.mark.parametrize("result", [None, {}, {"Policy": None}])
def test_policy_not_overwritten_when_current_policy_unknown(media, result):
    svc = media.main
    svc._request.side_effect = [media.result(result is not None, result), media.result(True)]
    assert not run(svc.emby_change_policy("acct", disable=True))
    assert svc._request.await_count == 1


def test_policy_keeps_existing_folders(media):
    svc = media.main
    policy = {"EnabledFolders": ["keep"], "BlockedMediaFolders": ["hidden"], "EnableAllFolders": False}
    svc._request.side_effect = [media.result(True, {"Policy": policy}), media.result(True)]
    assert run(svc.emby_change_policy("acct", disable=True))
    sent = svc._request.await_args.kwargs["json"]
    assert sent["IsDisabled"] is True
    assert all(sent[k] == v for k, v in policy.items())


@pytest.mark.parametrize("change", ["disable", "remove", "replace"])
def test_registry_retires_client_after_last_request(media, change):
    import asyncio

    ext = load("xserver")
    xc = NS(url="http://unused.invalid", api="", id="s", enable=True, all_user=2, all_user_open=1)
    ext.config = NS(xservers=[xc])

    async def check():
        service = ext.get_service("s")
        async with service.session() as first:
            async with service.session() as second:
                assert first is second
                if change == "remove":
                    ext.config.xservers = []
                    assert not ext.enabled_servers()
                elif change == "disable":
                    xc.enable = False
                    assert ext.get_service("s") is None
                else:
                    xc.url = "http://new.invalid"
                    assert ext.get_service("s") is not service
                await asyncio.sleep(0)
                assert not first.closed
            assert not first.closed
        try:
            await asyncio.sleep(0)
            assert first.closed
            assert service not in ext._registry.values()
        finally:
            await service.close()

    run(check())


def test_registry_releases_idle_pool_on_disable(media):
    import asyncio

    ext = load("xserver")
    xc = NS(url="http://unused.invalid", api="", id="s", enable=True, all_user=2, all_user_open=1)
    ext.config = NS(xservers=[xc])

    async def check():
        service = ext.get_service("s")
        async with service.session() as session:
            pass
        xc.enable = False
        ext.get_service("s")
        try:
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert session.closed
        finally:
            await service.close()

    run(check())
