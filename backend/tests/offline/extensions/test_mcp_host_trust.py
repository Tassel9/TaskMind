"""Trust is granted outside mcp.json, before any host-mode discovery."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.mcp.config import MCPConfigurationStore, load_mcp_settings
from app.mcp.errors import MCPConfigurationError
from app.mcp.manager import MCPClientManager
from app.mcp.models import MCPServerConfig, MCPServerState
from app.mcp.trust import host_execution
from app.models.types import ToolCall
from app.sandbox import SandboxConfig, SandboxSupervisor
from app.tools.approval import AutoApproveGate
from app.tools.executor import ToolExecutor
from app.tools.registry import ToolRegistry


def config():
    fixture = Path(__file__).resolve().parents[2] / "fixtures" / "fake_mcp_server.py"
    return MCPServerConfig(
        name="hosttest",
        command=sys.executable,
        args=(str(fixture),),
        sandbox=SandboxConfig(filesystem="host"),
    )


async def test_discovery_refused_without_matching_host_trust(tmp_path, monkeypatch):
    store = MCPConfigurationStore(tmp_path / "mcp.json")
    server = config()
    await store.add(server)
    launch = Mock(side_effect=AssertionError("must never start an unconfirmed server"))
    monkeypatch.setattr("app.mcp.client.stdio_client", launch)
    supervisor = SandboxSupervisor(tmp_path)

    async def refused(cfg):
        manager = MCPClientManager(
            (cfg,), sandbox_supervisor=supervisor, host_confirmed=store.host_confirmed
        )
        (status,) = await manager.start(ToolRegistry())
        assert status.state == MCPServerState.FAILED
        assert "宿主启动权限" in status.error
        assert not status.tool_names
        launch.assert_not_called()

    await refused(server)
    before = host_execution(server, supervisor).signature
    await store.confirm_host(server.name, before)
    assert store.host_confirmed(server.name, before)
    assert before not in store.path.read_text(encoding="utf-8")
    await refused(server.model_copy(update={"args": ("unknown",)}))
    await refused(server.model_copy(update={"env": {"DEMO": "change"}}))
    await store.delete(server.name)
    await store.add(server)
    await refused(server)


async def test_confirmed_host_is_checked_again_before_business_call(tmp_path):
    store = MCPConfigurationStore(tmp_path / "mcp.json")
    server = config()
    supervisor = SandboxSupervisor(tmp_path)
    await store.add(server)
    await store.confirm_host(server.name, host_execution(server, supervisor).signature)
    manager = MCPClientManager(
        (server,), sandbox_supervisor=supervisor, host_confirmed=store.host_confirmed
    )
    registry = ToolRegistry()
    try:
        (status,) = await manager.start(registry)
        assert status.handshake_ok and status.last_call_ok is None, status.error
        executor = ToolExecutor(registry, approval_gate=AutoApproveGate())
        call = ToolCall(
            id="echo", name="mcp__hosttest__echo", arguments={"text": "fixture"}
        )
        assert (await executor.execute(call)).success
        assert manager.statuses()[0].last_call_ok
        await store.set_enabled(server.name, enabled=False)
        assert not (await executor.execute(call)).success
    finally:
        await manager.close(registry)


async def test_offline_replacement_revokes_trust_and_rejects_stale_config(tmp_path):
    store = MCPConfigurationStore(tmp_path / "mcp.json")
    server = config()
    await store.add(server)
    sig = host_execution(server, SandboxSupervisor(tmp_path)).signature
    await store.confirm_host(server.name, sig)
    offline = server.model_copy(
        update={"sandbox": SandboxConfig(filesystem="none", network="denied")}
    )
    assert await store.replace(server, offline) == offline
    assert not store.host_confirmed(server.name, sig)
    with pytest.raises(ValueError):
        await store.replace(server, server)
    assert (await store.load()).servers == (offline,)


async def test_invalid_legacy_config_does_not_echo_sensitive_values(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text(
        json.dumps(
            {
                "servers": [
                    {
                        "name": "bad server",
                        "env": {"API_KEY": "PRIVATE"},
                        "command": "demo",
                    }
                ]
            }
        )
    )
    with pytest.raises(MCPConfigurationError) as error:
        await load_mcp_settings(path)
    assert "PRIVATE" not in str(error.value)
