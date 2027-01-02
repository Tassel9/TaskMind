"""Desktop-only activation. No engine or credential store is used."""

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from app.context.capabilities import ModelCapabilityRegistry
from app.models import basalt
from app.models.basalt_launcher import PROFILES, BasaltLauncher
from app.models.config import ModelSettings
from app.models.registry import ModelAdapterRegistry
from app.models.types import DEEPSEEK_1214, LOCAL_DEEPSEEK, LOCAL_QWEN
from app.server.rpc.methods import model_settings as rpc
from app.server.rpc.protocol import INVALID_STATE, JsonRpcError, RpcErrorCode

TARGET = {"provider": LOCAL_DEEPSEEK}
QWEN = (LOCAL_QWEN, PROFILES[LOCAL_QWEN][1], 1048576)
DS = (LOCAL_DEEPSEEK, DEEPSEEK_1214, 524288)


def application():
    return NS(
        registry=ModelAdapterRegistry(ModelSettings(_env_file=None)),
        model_capabilities=ModelCapabilityRegistry(),
        model="deepseek-flash", provider="deepseek",
        automation_scheduler=NS(busy=False),
        conversation_service=NS(inboxes=NS(busy=False)),
        run_manager=NS(active_run_ids=[]),
        post_run_processor=NS(active_count=0),
    )


@pytest.fixture
def desktop(monkeypatch):
    app, other = application(), application()
    host = NS(
        instances={"a": (app, None), "b": (other, None)},
        background=lambda: [], basalt_switching=False,
    )
    ctl = NS(providers=tuple(PROFILES), switch=Mock(return_value=True))
    ctx = NS(
        application=app, workspace_host=host,
        connection=NS(desktop_session="verified", is_closed=False),
    )
    monkeypatch.setattr(rpc, "launcher", lambda: ctl)

    async def probe():
        return ctl.current

    ctl.current = QWEN
    monkeypatch.setattr(basalt, "_probe", probe)
    return ctx, ctl, other


async def test_switch_refreshes_warm_workspaces_only_after_ready(desktop):
    ctx, ctl, other = desktop
    data = await rpc.model_settings_options({"discover_local": True}, ctx)
    states = {o["provider"]: o.get("local_state") for o in data["options"]}
    assert states[LOCAL_DEEPSEEK] == "stopped" and states[LOCAL_QWEN] == "loaded"
    with pytest.raises(JsonRpcError):
        rpc.chat_selection({**TARGET, "model": DEEPSEEK_1214}, ctx)
    ctl.switch.assert_not_called()
    ctl.current = DS
    result = await rpc.activate_local(TARGET, ctx)
    ctl.switch.assert_called_once_with(LOCAL_DEEPSEEK)
    for app in (ctx.application, other):
        assert LOCAL_QWEN not in app.registry.configured()
        assert app.registry.configured()[LOCAL_DEEPSEEK].model == DEEPSEEK_1214
    assert result["default"] == data["default"]
    assert "controller" not in str(result) and "base_url" not in str(result)
    assert not ctx.workspace_host.basalt_switching


@pytest.mark.parametrize("raw", [
    {}, {"provider": []}, {"provider": "openai"}, {"provider": "deepseek"},
    {"provider": "local-deepseek", "command": "ignored"},
    {"provider": "local-qwen4", "model": "x"}, {"provider": "local-qwen4 --flag"},
])
async def test_rejects_unknown_profiles_and_extra_arguments(desktop, raw):
    ctx, ctl, _ = desktop
    with pytest.raises(JsonRpcError) as err:
        await rpc.activate_local(raw, ctx)
    assert err.value.code == RpcErrorCode.INVALID_PARAMS
    ctl.switch.assert_not_called()


async def test_blocks_busy_or_disconnected_desktops(desktop):
    ctx, ctl, other = desktop
    for obj, name, busy in [
        (ctx.connection, "is_closed", True),
        (ctx.application.run_manager, "active_run_ids", ["active"]),
        (ctx.application.conversation_service.inboxes, "busy", True),
        (ctx.application.automation_scheduler, "busy", True),
        (other.post_run_processor, "active_count", 1),
        (ctx.workspace_host, "background", lambda: ["b"]),
    ]:
        old = getattr(obj, name)
        setattr(obj, name, busy)
        with pytest.raises(JsonRpcError) as err:
            await rpc.activate_local(TARGET, ctx)
        assert err.value.code == INVALID_STATE
        setattr(obj, name, old)
    ctl.switch.assert_not_called()


async def test_in_flight_switch_rejects_duplicate_and_old_model(desktop, monkeypatch):
    ctx, ctl, _ = desktop
    await rpc.model_settings_options({"discover_local": True}, ctx)
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause(fn, provider):
        entered.set()
        await release.wait()
        ctl.current = DS
        return fn(provider)

    monkeypatch.setattr(rpc, "asyncio", NS(to_thread=pause))
    job = asyncio.create_task(rpc.activate_local(TARGET, ctx))
    await asyncio.wait_for(entered.wait(), 2)
    try:
        with pytest.raises(JsonRpcError):
            await rpc.activate_local(TARGET, ctx)
        with pytest.raises(JsonRpcError):
            await rpc.model_settings_options({"discover_local": True}, ctx)
        with pytest.raises(JsonRpcError):
            rpc.chat_selection({"provider": LOCAL_QWEN, "model": QWEN[1]}, ctx)
    finally:
        release.set()
        await job
    ctl.switch.assert_called_once()


@pytest.mark.parametrize("success,actual", [(False, None), (True, QWEN), (True, None)])
async def test_failure_preserves_observed_state_and_unlocks(desktop, success, actual):
    ctx, ctl, _ = desktop
    await rpc.model_settings_options({"discover_local": True}, ctx)
    ctl.current = actual
    ctl.switch.return_value = success
    with pytest.raises(JsonRpcError) as err:
        await rpc.activate_local(TARGET, ctx)
    assert err.value.code == INVALID_STATE
    assert not ctx.workspace_host.basalt_switching
    configs = ctx.application.registry.configured()
    assert (LOCAL_QWEN in configs) == bool(actual)
    assert LOCAL_DEEPSEEK not in configs


def test_controller_receives_only_fixed_switch_arguments(monkeypatch):
    run = Mock(return_value=NS(returncode=0))
    monkeypatch.setattr(subprocess, "run", run)
    ctl = BasaltLauncher(Path("python.exe"), Path("basalt_ctl.py"), (LOCAL_DEEPSEEK,))
    assert not ctl.switch(LOCAL_QWEN)
    run.assert_not_called()
    assert ctl.switch(LOCAL_DEEPSEEK)
    assert run.call_args.args[0][-2:] == ["switch", "deepseek"]
    assert not run.call_args.kwargs["shell"]
    run.side_effect = subprocess.TimeoutExpired("controller", 1)
    assert not ctl.switch(LOCAL_DEEPSEEK)
