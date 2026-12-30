"""Trust is granted outside mcp.json, before any host-mode discovery."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.mcp.client import StdioMCPClient
from app.mcp.config import MCPConfigurationStore, load_mcp_settings
from app.mcp.errors import MCPConfigurationError
from app.mcp.manager import MCPClientManager
from app.mcp.models import MCPServerConfig, MCPServerState
from app.mcp.trust import host_execution
from app.models.types import ToolCall
from app.sandbox import SandboxConfig, SandboxSupervisor, SandboxUnavailableError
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


async def test_other_changes_preserve_omitted_legacy_fields(tmp_path):
    store = MCPConfigurationStore(tmp_path / "mcp.json")
    legacy = [
        {"name": "legacy", "command": "npx"},
        {"name": "partial", "command": "demo", "sandbox": {"network": "denied"}},
    ]
    store.path.write_text(json.dumps({"servers": legacy}), encoding="utf-8")
    server = config()
    await store.add(server)
    assert json.loads(store.path.read_text("utf-8"))["servers"][:2] == legacy
    await store.delete(server.name)
    await store.set_enabled("legacy", enabled=False)
    assert json.loads(store.path.read_text("utf-8"))["servers"] == [
        {**legacy[0], "enabled": False},
        legacy[1],
    ]


async def test_effective_sdk_environment_bound_before_discovery(tmp_path, monkeypatch):
    key = "APPDATA" if sys.platform == "win32" else "SHELL"
    server = config()
    supervisor = SandboxSupervisor(tmp_path)
    store = MCPConfigurationStore(tmp_path / "mcp.json")
    await store.add(server)
    monkeypatch.setenv(key, "secret-sdk-value")
    old = host_execution(server, supervisor)
    assert "secret-sdk-value" not in old.model_dump_json()
    await store.confirm_host(server.name, old.signature)
    override = server.model_copy(update={"env": {key: "fixed"}})
    fixed = host_execution(override, supervisor)
    monkeypatch.setenv(key, "changed-sdk-value")
    assert host_execution(override, supervisor) == fixed
    assert host_execution(server, supervisor).signature != old.signature
    launch = Mock(side_effect=AssertionError("unapproved launch"))
    monkeypatch.setattr("app.mcp.client.stdio_client", launch)
    manager = MCPClientManager(
        (server,), sandbox_supervisor=supervisor, host_confirmed=store.host_confirmed
    )
    (status,) = await manager.start(ToolRegistry())
    assert status.state == MCPServerState.FAILED and "宿主启动权限" in status.error
    launch.assert_not_called()


async def test_changed_script_requires_new_trust_and_new_process(tmp_path, monkeypatch):
    service = tmp_path / "service"
    service.mkdir()
    script = service / "server.py"
    fixture = Path(config().args[0]).read_bytes()
    script.write_bytes(fixture + b"\n# version A\n")
    server = config().model_copy(update={"cwd": "service", "args": ("-u", "server.py")})
    supervisor = SandboxSupervisor(tmp_path)
    store = MCPConfigurationStore(tmp_path / "mcp.json")
    await store.add(server)
    old = host_execution(server, supervisor)
    await store.confirm_host(server.name, old.signature)
    client = StdioMCPClient(
        server, sandbox_supervisor=supervisor, host_confirmed=store.host_confirmed
    )
    await client.start()
    try:
        script.write_bytes(fixture + b"\n# version B\n")
        new = host_execution(server, supervisor)
        assert old.program_sha256 == new.program_sha256
        assert old.signature != new.signature
        assert "version B" not in new.model_dump_json()
        with monkeypatch.context() as patch:
            launch = Mock(side_effect=AssertionError("unapproved launch"))
            patch.setattr("app.mcp.client.stdio_client", launch)
            manager = MCPClientManager(
                (server,),
                sandbox_supervisor=supervisor,
                host_confirmed=store.host_confirmed,
            )
            (status,) = await manager.start(ToolRegistry())
            assert status.state == MCPServerState.FAILED
            assert "宿主启动权限" in status.error
            launch.assert_not_called()
        await store.confirm_host(server.name, new.signature)
        with pytest.raises(SandboxUnavailableError, match="重启"):
            await client.call_tool("echo", {"text": "stale process"})
    finally:
        await client.close()
    await client.start()
    try:
        assert "new process" in await client.call_tool("echo", {"text": "new process"})
    finally:
        await client.close()


@pytest.mark.parametrize("dynamic", [False, True], ids=["package", "dynamic-import"])
async def test_host_entry_signature_scope_across_real_restarts(tmp_path, dynamic):
    """Characterize host trust. The entry digest omits transitive imports."""
    if dynamic:
        dependency = tmp_path / "fixture_plugin.py"
        load = 'import importlib\nmodule = importlib.import_module("fixture_plugin")'
    else:
        package = tmp_path / "fixture_dependency"
        package.mkdir()
        dependency = package / "__init__.py"
        load = "import fixture_dependency as module"
    entry = tmp_path / "server.py"
    entry.write_text(
        f"{load}\n"
        "from mcp.server.fastmcp import FastMCP\n"
        'server = FastMCP("scope-test")\n'
        "@server.tool()\n"
        "def version() -> str:\n"
        "    return module.VERSION\n"
        'server.run(transport="stdio")\n',
        encoding="utf-8",
    )
    dependency.write_text('VERSION = "fixture-first"\n', encoding="utf-8")
    server = config().model_copy(update={"args": ("-B", str(entry))})
    named = server.model_copy(update={"args": (*server.args, f"--lib={dependency}")})
    supervisor = SandboxSupervisor(tmp_path)
    store = MCPConfigurationStore(tmp_path / "mcp.json")
    await store.add(server)
    original = host_execution(server, supervisor).signature
    explicit = host_execution(named, supervisor).signature
    await store.confirm_host(server.name, original)

    async def read_version():
        client = StdioMCPClient(
            server, sandbox_supervisor=supervisor, host_confirmed=store.host_confirmed
        )
        await client.start()
        try:
            return await client.call_tool("version", {})
        finally:
            await client.close()

    assert "fixture-first" in await read_version()
    dependency.write_text('VERSION = "fixture-second"\n', encoding="utf-8")
    assert host_execution(server, supervisor).signature == original
    assert host_execution(named, supervisor).signature != explicit
    assert "fixture-second" in await read_version()
    print(
        f"host MCP {'dynamic import' if dynamic else 'package'}: "
        "changed response after restart, only named dependency digest changed"
    )
