"""End-to-end MCP setup using the desktop RPC handlers and a native fixture."""

import asyncio
import os
from pathlib import Path

import pytest

from app.application import Application
from app.models.types import ToolCall
from app.server.rpc.dispatcher import RpcContext
from app.server.rpc.methods import approvals, extensions
from app.tools.executor import ToolExecutor
from app.tools.hooks import ToolExecutionContext
from tests.offline.agent.test_agent_runtime import fake_registry


@pytest.mark.skipif(os.name != "nt", reason="Windows sandbox")
async def test_add_restart_approve_and_ping(tmp_path):
    path = os.environ.get("TASKMIND_TEST_PROBE")
    if not path:
        pytest.skip("compile sandbox_probe.c and set TASKMIND_TEST_PROBE")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "reference.txt").write_bytes(b"synthetic")

    def host():
        registry, _ = fake_registry([])
        return Application(
            database=tmp_path / "data.db",
            mcp_config=tmp_path / "mcp.json",
            workspace_root=workspace,
            tasks_dir=tmp_path / "tasks",
            memory_dir=tmp_path / "memory",
            skills_user_dir=tmp_path / "user-skills",
            skills_project_dir=tmp_path / "project-skills",
            desktop_approval=True,
            registry=registry,
        )

    app = host()
    await app.start()
    try:
        ctx = RpcContext(app, None)
        data = {
            "name": "fixture",
            "command": str(Path(path).resolve(strict=True)),
            "args": ["mcp"],
            "sandbox": {"input_files": ["reference.txt"]},
        }
        report = await extensions.mcp_preflight(data, ctx)
        assert report["supported"] and report["network"] == "denied"
        assert report["filesystem"] == "read_only"
        added = await extensions.mcp_add(data, ctx)
        assert added["restart_required"]
        assert not app.mcp_manager.statuses()
    finally:
        await app.close()
    app = host()
    await app.start()
    try:
        ctx = RpcContext(app, None)
        view = (await extensions.extension_list({}, ctx))["mcp"]["servers"][0]
        assert view["handshake_ok"] and view["last_call_ok"] is None, view
        executor = ToolExecutor(app.tool_registry, approval_gate=app.approval_gate)
        tool = ToolCall(id="ping", name="mcp__fixture__ping", arguments={})
        events = asyncio.Queue()

        async def broadcast(method, payload):
            if method == "approval.required":
                await events.put(payload["approval"])

        app.desktop_approval_gate.set_broadcaster(broadcast)
        task = asyncio.create_task(
            executor.execute(
                tool,
                context=ToolExecutionContext(
                    tool_call=tool, run_id="test", conversation_id="fixture"
                ),
            )
        )
        try:
            record = await asyncio.wait_for(events.get(), 5)
            assert record.execution_info.network == "denied"
            assert record.execution_info.input_files[0].path == "reference.txt"
            await approvals.approval_approve({"approval_id": record.id}, ctx)
            result = await asyncio.wait_for(task, 10)
            assert result.success and result.output == "pong", result.error
            view = (await extensions.extension_list({}, ctx))["mcp"]["servers"][0]
            assert view["last_call_ok"] and view["sandboxed"]
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    finally:
        await app.close()
