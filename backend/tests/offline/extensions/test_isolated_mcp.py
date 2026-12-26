"""Session ownership, cleanup and authorization for Windows stdio tools."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.mcp import (
    MCPClientManager,
    MCPConnectionError,
    MCPRemoteTool,
    MCPServerConfig,
    MCPServerState,
    StdioMCPClient,
)
from app.models.types import ToolCall
from app.run_scope import RunScope, current_run_scope
from app.sandbox import SandboxConfig, SandboxSupervisor
from app.sandbox.windows import BACKEND
from app.tools import ToolExecutor, ToolRegistry
from app.tools.approval import AutoApproveGate

NAME = "mcp__fixture__ping"
CALL = ToolCall(id="ping", name=NAME, arguments={})


def config(*, command="probe.exe", mode="read_only"):
    return MCPServerConfig(
        name="fixture",
        command=command,
        args=("mcp",),
        sandbox=SandboxConfig(
            network="denied", filesystem=mode, input_files=("private.txt",)
        ),
    )


class Session:
    def __init__(self, settings, ordinal):
        self.ordinal = ordinal
        self.inputs = settings.sandbox.input_files
        host = settings.sandbox.filesystem == "host"
        self.launch_spec = SimpleNamespace(
            backend="host" if host else BACKEND, sandboxed=not host
        )
        self.owner = None
        self.closed = 0
        self.calls = 0
        self.entered = asyncio.Event()
        self.closing = asyncio.Event()
        self.wait_close = False
        self.release = asyncio.Event()

    async def start(self):
        self.owner = asyncio.current_task()

    async def list_tools(self):
        return (MCPRemoteTool(name="ping"),)

    async def call_tool(self, name, arguments):
        assert name == "ping" and not self.closed
        self.calls += 1
        self.entered.set()
        if arguments.get("block"):
            await asyncio.Event().wait()
        if arguments.get("slow_close"):
            self.wait_close = True
        await asyncio.sleep(0)
        return str(self.ordinal)

    async def close(self):
        assert asyncio.current_task() is self.owner
        self.closing.set()
        if self.wait_close:
            await self.release.wait()
        self.closed += 1


async def setup(settings, builder=Session):
    sessions = []

    def factory(value):
        session = builder(value, len(sessions))
        sessions.append(session)
        return session

    manager = MCPClientManager((settings,), client_factory=factory)
    registry = ToolRegistry()
    (status,) = await manager.start(registry)
    assert status.state is MCPServerState.RUNNING
    return manager, registry, sessions


async def test_discovery_has_no_snapshot_and_denial_starts_no_call():
    manager, registry, sessions = await setup(config())
    assert sessions[0].inputs == () and sessions[0].closed == 1
    denied = await ToolExecutor(registry).execute(CALL)
    assert not denied.success and len(sessions) == 1
    executor = ToolExecutor(registry, approval_gate=AutoApproveGate())
    one, two = await asyncio.gather(executor.execute(CALL), executor.execute(CALL))
    assert one.success and two.success and {one.output, two.output} == {"1", "2"}
    assert all(s.inputs == ("private.txt",) and s.calls == 1 for s in sessions[1:])
    assert all(s.closed == 1 for s in sessions)
    await manager.close(registry)
    assert all(s.closed == 1 for s in sessions)


async def test_host_keeps_original_session():
    manager, registry, sessions = await setup(config(mode="host"))
    tool = registry.get(NAME)
    assert await tool.execute({}) == await tool.execute({}) == "0"
    assert len(sessions) == 1 and not sessions[0].closed
    await manager.close(registry)
    assert sessions[0].closed == 1


async def test_no_workspace_cannot_request_input_even_at_discovery():
    def unexpected_start(_):
        pytest.fail("invalid policy reached process creation")

    manager = MCPClientManager((config(mode="none"),), client_factory=unexpected_start)
    (status,) = await manager.start(ToolRegistry())
    assert status.state is MCPServerState.FAILED
    assert "input_files" in status.error


@pytest.mark.parametrize("stop", ["cancel", "timeout", "shutdown", "during_close"])
async def test_dispose_on_stop(stop):
    manager, registry, sessions = await setup(config())
    tool = registry.get(NAME)
    if stop == "timeout":
        executor = ToolExecutor(
            registry, approval_gate=AutoApproveGate(), timeout_seconds=0.05
        )
        result = await executor.execute(
            CALL.model_copy(update={"arguments": {"block": True}})
        )
        assert not result.success and "timed out" in result.error
    else:
        slow_close = stop == "during_close"
        task = asyncio.create_task(
            tool.execute({"block": not slow_close, "slow_close": slow_close})
        )
        async with asyncio.timeout(2):
            while len(sessions) < 2:
                await asyncio.sleep(0)
            await sessions[-1].entered.wait()
            if slow_close:
                await sessions[-1].closing.wait()
        if stop == "shutdown":
            await manager.close(registry)
            with pytest.raises(MCPConnectionError):
                await tool.execute({})
        else:
            task.cancel()
            await asyncio.sleep(0)
            if slow_close:
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()
            sessions[-1].release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(sessions) == 2 and all(s.closed == 1 for s in sessions)
    await manager.close(registry)


@pytest.mark.parametrize("stop", ["caller", "ancestor"])
async def test_cancellation_as_handshake_finishes_prevents_dispatch(stop):
    ready = asyncio.Event()
    resume = asyncio.Event()

    class Handshake(Session):
        async def start(self):
            await super().start()
            if self.ordinal:  # Discovery has already completed.
                ready.set()
                await resume.wait()

    manager, registry, sessions = await setup(config(), Handshake)
    ancestor = RunScope(parent=None, started=True)

    async def invoke():
        if stop == "ancestor":
            current_run_scope.set(RunScope(parent=ancestor, started=True))
        return await registry.get(NAME).execute({})

    caller = asyncio.create_task(invoke())
    try:
        await asyncio.wait_for(ready.wait(), 2)
        # Queue the SDK task first so it resumes before the caller can run _stop.
        resume.set()
        if stop == "caller":
            caller.cancel()
        else:
            ancestor.stopped = True
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert sessions[-1].calls == 0 and sessions[-1].closed == 1
    finally:
        await manager.close(registry)


async def test_stopped_scope_does_not_start_isolated_client():
    manager, registry, sessions = await setup(config())
    token = current_run_scope.set(RunScope(parent=None, stopped=True))
    try:
        with pytest.raises(asyncio.CancelledError):
            await registry.get(NAME).execute({})
        assert len(sessions) == 1  # Discovery only.
    finally:
        current_run_scope.reset(token)
        await manager.close(registry)


@pytest.mark.parametrize("handled", [False, True])
async def test_pending_and_handled_cancellation_before_new_call(handled):
    manager, registry, sessions = await setup(config())

    async def invoke():
        caller = asyncio.current_task()
        caller.cancel()
        if handled:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.sleep(0)
        assert caller.cancelling() == 1
        return await registry.get(NAME).execute({})

    try:
        task = asyncio.create_task(invoke())
        if handled:
            assert await task == "1"
            assert sessions[-1].calls == 1 and sessions[-1].closed == 1
        else:
            with pytest.raises(asyncio.CancelledError):
                await task
            assert len(sessions) == 1
    finally:
        await manager.close(registry)


async def test_discovery_cancellation_closes_connection():
    discovery = Session(config(), 0)
    started = asyncio.Event()

    async def blocked_list():
        started.set()
        await asyncio.Event().wait()

    discovery.list_tools = blocked_list
    manager = MCPClientManager((config(),), client_factory=lambda _: discovery)
    registry = ToolRegistry()
    pending = asyncio.create_task(manager.start(registry))
    await asyncio.wait_for(started.wait(), 2)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert discovery.closed == 1 and not registry.names()


@pytest.mark.skipif(os.name != "nt", reason="Windows native isolation")
async def test_native_mcp_manager_stages_inputs_only_for_approved_calls(tmp_path):
    probe = os.environ.get("TASKMIND_TEST_PROBE")
    if not probe:
        pytest.skip("set TASKMIND_TEST_PROBE to the native sandbox fixture")
    observations = []

    class RecordingClient(StdioMCPClient):
        async def start(self):
            await super().start()
            assert self.launch_spec.sandboxed and self.launch_spec.backend == BACKEND
            root = Path(self.launch_spec.cwd)
            path = root / "work" / "private.txt"
            observations.append((root, path.read_bytes() if path.exists() else None))

    manager = MCPClientManager(
        (config(command=str(Path(probe).resolve(strict=True))),),
        client_factory=lambda value: RecordingClient(
            value, sandbox_supervisor=SandboxSupervisor(tmp_path)
        ),
    )
    registry = ToolRegistry()
    try:
        (status,) = await manager.start(registry)
        assert status.sandboxed and status.tool_names == (NAME,), status.error
        assert len(observations) == 1 and not observations[0][0].exists()
        executor = ToolExecutor(registry, approval_gate=AutoApproveGate())
        for payload in (b"first", b"second"):
            (tmp_path / "private.txt").write_bytes(payload)
            result = await executor.execute(CALL)
            assert result.success and result.output == "pong", result.error
            assert not observations[-1][0].exists()
        assert [payload for _, payload in observations] == [None, b"first", b"second"]
        assert len({root for root, _ in observations}) == 3
    finally:
        await manager.close(registry)
