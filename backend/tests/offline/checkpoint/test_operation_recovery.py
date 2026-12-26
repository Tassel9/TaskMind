"""Physical effects are counted outside the operation journal and model output."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from app.agent.result import AgentStopReason
from app.agent.runtime import AgentRuntime
from app.artifact import ArtifactPublishTool, ArtifactService, SQLiteArtifactStore
from app.checkpoint import SQLiteCheckpointStore
from app.models.types import (
    Message,
    MessageRole,
    ToolCall,
    ToolDefinition,
    ToolPermission,
)
from app.run import RunManager, RunStatus, SQLiteRunStore
from app.tools import ReadFileTool, ToolExecutionContext, ToolExecutor, ToolRegistry
from app.tools.base import BaseTool, ToolNotApplied
from app.tools.builtin.write_file import WriteFileTool
from app.verification import DeliveryRequirement, FrozenDelivery, workspace_id
from tests.offline.run.test_run_manager import fake_registry, model_response

USER = Message(role=MessageRole.USER, content="carry out the approved operations")
TEXT = "first line\nsecond line"


def _write(call_id, path="report.txt", content=TEXT):
    return ToolCall(
        id=call_id, name="write_file", arguments={"path": path, "content": content}
    )


def _publish(call_id):
    return ToolCall(
        id=call_id,
        name="artifact_publish",
        arguments={"path": "report.txt", "title": call_id},
    )


def _count(call_id, name="append_ledger"):
    return ToolCall(id=call_id, name=name, arguments={"row": "item-42"})


def _record(root: Path, value: str) -> None:
    with (root / "commits.log").open("a", encoding="utf-8") as stream:
        stream.write(value + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def _rows(root: Path) -> list[str]:
    path = root / "commits.log"
    return path.read_text("utf-8").splitlines() if path.exists() else []


class Ledger(BaseTool):
    definition = ToolDefinition(name="append_ledger")

    def __init__(self, root, fault=None):
        self.root, self.fault = root, fault

    async def execute(self, arguments):
        if self.fault == "before":
            await asyncio.Event().wait()
        _record(self.root, arguments["row"])
        if self.fault == "after":
            await asyncio.Event().wait()
        if self.fault == "error":
            raise ValueError("receipt lost")
        return "recorded"


class Alternative(Ledger):
    definition = ToolDefinition(name="another_write")


class Gated(Ledger):
    definition = ToolDefinition(
        name="gated_write", permission=ToolPermission.HUMAN_APPROVAL
    )


class Writer(WriteFileTool):
    """Count returns from the actual filesystem commit, before executor receipt."""

    async def execute_with_context(self, arguments, context):
        output = await super().execute_with_context(arguments, context)
        _record(self.workspace_root.parent, output["path"])
        return output


async def _setup(root: Path, *, fault=None, timeout=5):
    db = root / "run.db"
    workspace = root / "workspace"
    workspace.mkdir(exist_ok=True)
    checkpoints = SQLiteCheckpointStore(db)
    artifacts = SQLiteArtifactStore(db)
    await checkpoints.initialize()
    await artifacts.initialize()
    tools = ToolRegistry()
    tools.register(Writer(workspace))
    tools.register(ReadFileTool(workspace))
    tools.register(ArtifactPublishTool(ArtifactService(artifacts, workspace)))
    tools.register(Ledger(root, fault))
    tools.register(Alternative(root))
    tools.register(Gated(root))
    return checkpoints, tools, ToolExecutor(tools, timeout_seconds=timeout)


async def _start(store, run_id, parent=None):
    await store.start(
        run_id, conversation_id="c", user_message=USER, recovery_run_id=parent
    )


async def _execute(store, executor, run_id, call):
    await store.before_tools(run_id, step=1, tool_calls=[call])
    result = await executor.execute(
        call,
        context=ToolExecutionContext(
            tool_call=call,
            run_id=run_id,
            conversation_id="c",
            metadata={"operation_store": store},
        ),
    )
    await store.complete_tool(run_id, result)
    return result


async def _crash(root: Path, kind: str):
    """Run in a private child process. Never kill pytest or a user process."""
    store, _, executor = await _setup(root)
    if kind == "publish":
        (root / "workspace/report.txt").write_text(TEXT, encoding="utf-8")
    await _start(store, "root")

    async def crash_before_receipt(operation_id, result):
        assert result.success
        os._exit(73)

    store.resolve_operation = crash_before_receipt
    call = {"write": _write, "publish": _publish, "count": _count}[kind]("original")
    await _execute(store, executor, "root", call)
    raise AssertionError("fault point was not reached")


@pytest.mark.parametrize("kind", ["write", "publish", "count"])
async def test_process_exit_after_commit_before_receipt(tmp_path, kind):
    child = await asyncio.to_thread(
        subprocess.run,
        [
            sys.executable,
            "-m",
            "tests.offline.checkpoint.test_operation_recovery",
            str(tmp_path),
            kind,
        ],
        cwd=Path(__file__).resolve().parents[3],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=45,
        capture_output=True,
    )
    assert child.returncode == 73, child.stderr
    store, _, executor = await _setup(tmp_path)
    await store.recover_running()
    (before,) = await store.operations("root")
    assert before.state == "unknown"
    assert (await store.get("root")).pending_tool_calls[0].id == "original"
    await _start(store, "child", "root")
    call = {"write": _write, "publish": _publish, "count": _count}[kind]("changed")
    result = await _execute(store, executor, "child", call)
    (after,) = await store.operations("child")
    assert before.operation_id == after.operation_id
    assert result.tool_call_id == "changed"
    if kind == "count":
        assert not result.success and "recovery_unverified" in result.error
        assert after.state == "unknown"
        assert _rows(tmp_path) == ["item-42"]
    else:
        assert result.success, result.error
        assert after.state == "confirmed"
        assert (tmp_path / "workspace/report.txt").read_text("utf-8") == TEXT
        if kind == "publish":
            with sqlite3.connect(tmp_path / "run.db") as database:
                records = database.execute(
                    "SELECT id,operation_id FROM artifacts"
                ).fetchall()
            assert len(records) == 1 and records[0][1] == after.operation_id
            managed = tmp_path / "artifacts" / records[0][0] / "report.txt"
            assert managed.read_text("utf-8") == TEXT
        else:
            assert _rows(tmp_path) == ["report.txt"]


@pytest.mark.parametrize("fault", ["before", "after", "error"])
async def test_timeouts_and_exceptions_do_not_claim_absence(tmp_path, fault):
    store, _, executor = await _setup(tmp_path, fault=fault, timeout=0.08)
    await _start(store, "root")
    initial = await _execute(store, executor, "root", _count("a"))
    assert not initial.success
    assert ("timed out" if fault != "error" else "receipt lost") in initial.error
    await store.interrupt("root")
    await _start(store, "retry", "root")
    retry = await _execute(store, executor, "retry", _count("b"))
    assert not retry.success and "recovery_unverified" in retry.error
    alt = await _execute(store, executor, "retry", _count("c", "another_write"))
    assert not alt.success and "recovery_unsupported" in alt.error
    fallback = await _execute(store, executor, "retry", _write("d"))
    assert not fallback.success and "recovery_unverified" in fallback.error
    assert _rows(tmp_path) == ([] if fault == "before" else ["item-42"])
    (op,) = await store.operations("retry")
    assert op.state == "unknown"


async def test_authorization_precedes_dispatch_and_explicit_no_effect(tmp_path):
    store, tools, executor = await _setup(tmp_path)
    await _start(store, "root")
    result = await _execute(store, executor, "root", _count("x", "gated_write"))
    assert not result.success and await store.operations("root") == ()
    writer = tools.get("write_file")
    original = writer.execute_with_context

    async def not_applied(arguments, context):
        (op,) = await store.operations("root")
        assert (
            op.state == "unknown"
            and context.metadata["operation_id"] == op.operation_id
        )
        raise ToolNotApplied("confirmed no change")

    writer.execute_with_context = not_applied
    assert not (await _execute(store, executor, "root", _write("x"))).success
    (op,) = await store.operations("root")
    assert op.state == "no_effect" and _rows(tmp_path) == []
    await store.interrupt("root")
    writer.execute_with_context = original
    await _start(store, "retry", "root")
    assert (await _execute(store, executor, "retry", _write("new"))).success
    assert _rows(tmp_path) == ["report.txt"]


async def test_atomic_claim_shared_by_independent_connections(tmp_path):
    store, _, _ = await _setup(tmp_path)
    await _start(store, "root")
    await store.interrupt("root")

    async def contestant(i):
        independent, _, executor = await _setup(tmp_path)
        await _start(independent, str(i), "root")
        return await _execute(independent, executor, str(i), _write(f"id-{i}"))

    results = await asyncio.gather(*(contestant(i) for i in range(6)))
    assert any(r.success for r in results)
    assert _rows(tmp_path) == ["report.txt"]
    (operation,) = await store.operations("root")
    assert operation.state == "confirmed"


async def test_same_bytes_replaced_after_commit_are_not_a_receipt(tmp_path):
    store, _, executor = await _setup(tmp_path)
    await _start(store, "root")
    for call in [_write("w"), _publish("p")]:
        assert (await _execute(store, executor, "root", call)).success
    await store.interrupt("root")
    target = tmp_path / "workspace/report.txt"
    replacement = tmp_path / "replacement"
    replacement.write_bytes(target.read_bytes())
    replacement.replace(target)
    await _start(store, "retry", "root")
    for call in [_write("w2"), _publish("p2"), _write("w3", content="other")]:
        result = await _execute(store, executor, "retry", call)
        assert not result.success and "recovery_unverified" in result.error
    assert target.read_text("utf-8") == TEXT
    assert _rows(tmp_path) == ["report.txt"]
    assert len(await store.operations("root")) == 2


async def test_failed_branch_and_early_pause_inherit_entire_chain(tmp_path):
    store, _, executor = await _setup(tmp_path)
    await _start(store, "root")
    await store.interrupt("root")
    await _start(store, "failed", "root")
    assert (await _execute(store, executor, "failed", _write("a"))).success
    await store.fail("failed", stop_reason=AgentStopReason.MODEL_ERROR, error="offline")
    await store.preserve_early_recovery("interrupted-again", source_run_id="root")
    await _start(store, "final", "interrupted-again")
    assert (await _execute(store, executor, "final", _write("b"))).success
    assert _rows(tmp_path) == ["report.txt"]
    assert await store.chain_run_ids("final") == (
        "root",
        "failed",
        "interrupted-again",
        "final",
    )
    await _start(store, "separate-user-request")
    assert (
        await _execute(store, executor, "separate-user-request", _write("a"))
    ).success
    assert _rows(tmp_path) == ["report.txt", "report.txt"]
    assert await store.delete_for_conversation("c") == 5
    with sqlite3.connect(store.database_path) as db:
        assert db.execute("SELECT count(*) FROM tool_operations").fetchone()[0] == 0


async def test_runtime_interrupt_between_batch_items_and_reorder(tmp_path):
    store, tools, executor = await _setup(tmp_path)
    first = _write("first")
    second = _write("second", path="unissued.txt")
    registry, _ = fake_registry([model_response(tool_calls=(first, second))])
    runtime = AgentRuntime(
        registry, tools, provider="fake", checkpoint_store=store, tool_executor=executor
    )
    manager = RunManager(SQLiteRunStore(store.database_path), store, runtime)
    await manager.initialize()
    committed = asyncio.Event()
    original = store.complete_tool

    async def pause(run_id, result):
        await original(run_id, result)
        committed.set()
        await asyncio.Event().wait()

    store.complete_tool = pause
    old, _ = await manager.start(USER.content, conversation_id="c")
    await asyncio.wait_for(committed.wait(), 15)
    assert (await manager.interrupt(old)).status is RunStatus.INTERRUPTED
    assert (await store.get(old)).pending_tool_calls == (second,)
    assert _rows(tmp_path) == ["report.txt"]
    (original_op,) = await store.operations(old)
    assert original_op.call_id == "first"
    store.complete_tool = original
    read = ToolCall(id="inspect", name="read_file", arguments={"path": "report.txt"})
    registry, _ = fake_registry(
        [
            model_response(
                tool_calls=(
                    read,
                    _write("second-new", path="unissued.txt"),
                    _write("first-new"),
                )
            ),
            model_response(content="checked"),
        ]
    )
    runtime = AgentRuntime(registry, tools, provider="fake", checkpoint_store=store)
    other = RunManager(SQLiteRunStore(store.database_path), store, runtime)
    await other.initialize()
    new, _ = await other.recover(old)
    assert (await other.wait(new)).status is RunStatus.COMPLETED
    assert all(record.result.success for record in other.result(new).tool_calls)
    assert _rows(tmp_path) == ["report.txt", "unissued.txt"]
    assert [op.call_id for op in await store.operations(new)] == ["first", "second-new"]


async def test_read_only_reconciliation_without_a_model_retry(tmp_path):
    store, tools, executor = await _setup(tmp_path)
    await _start(store, "old")
    original = store.resolve_operation

    async def missing_receipt(*args):
        raise OSError("lost receipt")

    store.resolve_operation = missing_receipt
    with pytest.raises(OSError, match="lost receipt"):
        await _execute(store, executor, "old", _write("lost"))
    await store.interrupt("old")
    store.resolve_operation = original
    registry, _ = fake_registry([model_response(content="checked")])
    runtime = AgentRuntime(registry, tools, provider="fake", checkpoint_store=store)
    result = await runtime.run(USER.content, conversation_id="c", recovery_run_id="old")
    assert result.ok and not result.tool_calls
    (op,) = await store.operations(result.run_id)
    assert op.state == "confirmed" and _rows(tmp_path) == ["report.txt"]


async def test_frozen_scope_survives_two_interruptions(tmp_path):
    store, _, executor = await _setup(tmp_path)
    delivery = FrozenDelivery(
        root_run_id="old",
        initial="missing",
        workspace_id=workspace_id(tmp_path / "workspace"),
        requirement=DeliveryRequirement(path="report.txt", publish=False),
    )
    await store.start("old", conversation_id="c", user_message=USER, delivery=delivery)
    assert (await _execute(store, executor, "old", _write("first"))).success
    await store.interrupt("old")
    await _start(store, "second", "old")
    assert (await _execute(store, executor, "second", _write("again"))).success
    await store.interrupt("second")
    await _start(store, "third", "second")
    assert (await store.get("third")).delivery == delivery
    assert (await _execute(store, executor, "third", _write("third-id"))).success
    for call in [_write("changed", "other.txt"), _publish("unwanted")]:
        denied = await _execute(store, executor, "third", call)
        assert not denied.success and "outside frozen" in denied.error
    assert _rows(tmp_path) == ["report.txt"]


async def test_missing_legacy_dispatch_history_is_not_proof_of_nonexecution(tmp_path):
    store, _, executor = await _setup(tmp_path)
    await _start(store, "old")
    await store.before_tools("old", step=1, tool_calls=[_write("legacy")])
    await store.interrupt("old")
    with sqlite3.connect(store.database_path) as db:
        db.execute("DELETE FROM run_operation_scopes WHERE run_id = 'old'")
    await _start(store, "child", "old")
    denied = await _execute(store, executor, "child", _write("new"))
    assert not denied.success and "no reliable dispatch history" in denied.error
    assert _rows(tmp_path) == []


if __name__ == "__main__":
    asyncio.run(_crash(Path(sys.argv[1]), sys.argv[2]))
