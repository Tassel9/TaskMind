"""Windows end-to-end test: real constrained shell, file receipt and Run result."""

import asyncio
import os

import pytest

from app.agent.runtime import AgentRuntime
from app.checkpoint import SQLiteCheckpointStore
from app.models.types import ToolCall
from app.sandbox import SandboxSupervisor
from app.tools.approval import AutoApproveGate
from app.tools.builtin.shell import ShellCommandTool
from app.tools.registry import ToolRegistry
from app.verification import DeliveryRequirement
from tests.offline.agent.test_agent_runtime import fake_registry, model_response

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows AppContainer")


@pytest.mark.parametrize(
    "path,content,accepted",
    [
        ("result.txt", b"expected", True),
        ("result.txt", b"wrong", False),
        ("wrong.txt", b"expected", False),
    ],
)
async def test_shell_import_obeys_frozen_delivery(tmp_path, path, content, accepted):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "input.txt").write_bytes(content)
    checkpoints = SQLiteCheckpointStore(tmp_path / "test.db")
    await checkpoints.initialize()
    tools = ToolRegistry()
    tools.register(
        ShellCommandTool(workspace, sandbox_supervisor=SandboxSupervisor(workspace))
    )
    call = ToolCall(
        id="shell-transfer",
        name="run_shell_command",
        arguments={
            "command": f"type input.txt > {path}",
            "input_files": ["input.txt"],
            "output_file": path,
        },
    )
    registry, _ = fake_registry(
        [model_response(tool_calls=(call,)), model_response(content="I completed it.")]
    )
    runtime = AgentRuntime(
        registry,
        tools,
        provider="fake",
        approval_gate=AutoApproveGate(),
        checkpoint_store=checkpoints,
    )
    result = await runtime.run(
        "Use the input to create the requested output.",
        delivery_requirement=DeliveryRequirement(
            path="result.txt",
            create=True,
            require_write=True,
            exact_content="expected",
            publish=False,
        ),
    )
    assert result.ok
    assert (result.verification.status == "satisfied") is accepted, result.verification
    assert result.tool_calls[0].result.success is accepted
    assert "I completed it." not in result.content
    if accepted:
        assert (workspace / path).read_bytes() == content
        (op,) = await checkpoints.operations(result.run_id)
        assert op.state == "confirmed" and op.relative_path == path
        assert op.target_version == result.verification.file_version
        assert op.target_digest == result.verification.sha256
    else:
        assert sorted(p.name for p in workspace.iterdir()) == ["input.txt"]


async def test_interrupted_import_reconciled_by_version_without_second_shell(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "in.txt").write_bytes(b"verified")
    store = SQLiteCheckpointStore(tmp_path / "run.db")
    await store.initialize()
    tools = ToolRegistry()
    tools.register(
        ShellCommandTool(workspace, sandbox_supervisor=SandboxSupervisor(workspace))
    )
    call = ToolCall(
        id="one",
        name="run_shell_command",
        arguments={
            "command": "type in.txt > final.txt",
            "input_files": ["in.txt"],
            "output_file": "final.txt",
        },
    )
    registry, _ = fake_registry(
        [model_response(tool_calls=(call,)), model_response(content="Done")]
    )
    runtime = AgentRuntime(
        registry,
        tools,
        provider="fake",
        approval_gate=AutoApproveGate(),
        checkpoint_store=store,
    )
    real_link = os.link
    committed = []

    def lose_receipt(src, target, **kwargs):
        real_link(src, target, **kwargs)
        committed.append(target)
        raise asyncio.CancelledError()

    monkeypatch.setattr(os, "link", lose_receipt)
    with pytest.raises(asyncio.CancelledError):
        await runtime.run(
            "create final.txt",
            run_id="first",
            delivery_requirement=DeliveryRequirement(
                path="final.txt",
                create=True,
                require_write=True,
                exact_content="verified",
            ),
        )
    (before,) = await store.operations("first")
    assert before.state == "unknown"
    recovered = await runtime.run("continue", recovery_run_id="first")
    (after,) = await store.operations(recovered.run_id)
    assert after.operation_id == before.operation_id
    assert after.state == "confirmed"
    assert recovered.verification.status == "satisfied"
    assert committed == [workspace / "final.txt"]
    assert (workspace / "final.txt").read_bytes() == b"verified"
