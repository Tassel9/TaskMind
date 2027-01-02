"""Synthetic private workspaces using the real stores and notification hub."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.approval import ApprovalRequestStatus
from app.server.governed.workspace import GovernedWorkspace, build_workspace_dispatcher
from app.server.rpc import (
    INVALID_STATE,
    RESOURCE_NOT_FOUND,
    JsonRpcError,
    RpcContext,
    RpcErrorCode,
)
from app.task import TaskStatus
from app.tools.approval import ApprovalDecision, ApprovalRequest


@pytest.fixture
async def pair(tmp_path):
    left = GovernedWorkspace(tmp_path / "left")
    right = GovernedWorkspace(tmp_path / "right")
    await asyncio.gather(left.initialize(), right.initialize())
    try:
        yield left, right
    finally:
        await asyncio.gather(left.close(), right.close())


@pytest.fixture
def rpc():
    dispatcher = build_workspace_dispatcher()

    async def call(workspace, method, **params):
        ctx = RpcContext(workspace, SimpleNamespace(hub=workspace.hub))
        return await dispatcher.dispatch(method, params, ctx)

    return call


async def test_same_conversation_and_title_have_private_tasks(pair, rpc):
    left, right = pair
    listener = AsyncMock()
    listener.hub = left.hub
    listener.is_closed = False
    await left.hub.register(listener)
    params = {"title": "周报", "conversation_id": "weekly"}
    a, b = await asyncio.gather(
        rpc(left, "task.create", **params, description="甲"),
        rpc(right, "task.create", **params, description="乙"),
    )
    listener.send_notification.assert_awaited_once_with("task.created", a)
    assert a["task"].id != b["task"].id
    assert (await rpc(right, "task.list", conversation_id="weekly"))["tasks"] == (
        b["task"],
    )
    for method in ("task.get", "task.plan_accept", "task.plan_reject"):
        with pytest.raises(JsonRpcError) as error:
            await rpc(right, method, task_id=a["task"].id)
        assert error.value.code == RESOURCE_NOT_FOUND
    decisions = await asyncio.gather(
        rpc(left, "task.plan_accept", task_id=a["task"].id),
        rpc(left, "task.plan_reject", task_id=a["task"].id),
        return_exceptions=True,
    )
    assert sum(isinstance(item, dict) for item in decisions) == 1
    rejected = next(item for item in decisions if isinstance(item, JsonRpcError))
    assert rejected.code == INVALID_STATE
    stored = await rpc(left, "task.get", task_id=a["task"].id)
    assert stored["task"].status in {TaskStatus.ACTIVE, TaskStatus.CANCELLED}
    assert listener.send_notification.await_count == 2
    listener.send_notification.assert_awaited_with("task.updated", stored)
    await left.hub.unregister(listener)
    await left.close()
    reopened = GovernedWorkspace(left.root)
    await reopened.initialize()
    try:
        assert await rpc(reopened, "task.get", task_id=a["task"].id) == stored
    finally:
        await reopened.close()


async def test_private_approvals_once_only_and_no_raw_previews(pair, rpc):
    left, right = pair
    record = await left.approval_store.create(
        run_id="run",
        conversation_id="weekly",
        tool_name="publish",
        tool_call_id="call",
        arguments={"directory": str(left.root)},
        reason=str(left.root),
    )
    key = {"approval_id": record.id}
    assert (await rpc(right, "approval.list"))["approvals"] == ()
    for method in ("approval.get", "approval.approve", "approval.deny"):
        with pytest.raises(JsonRpcError) as error:
            await rpc(right, method, **key)
        assert error.value.code in {RESOURCE_NOT_FOUND, INVALID_STATE}
    with pytest.raises(JsonRpcError) as error:
        await rpc(left, "approval.approve", **key, scope="conversation")
    assert error.value.code == RpcErrorCode.INVALID_PARAMS
    pending = (await rpc(left, "approval.get", **key))["approval"]
    assert pending.status is ApprovalRequestStatus.PENDING
    assert not pending.arguments and not pending.reason
    assert (await rpc(left, "approval.list"))["approvals"] == (pending,)
    stored = (await rpc(left, "approval.approve", **key))["approval"]
    assert stored.status is ApprovalRequestStatus.APPROVED
    assert not stored.arguments and not stored.reason
    with pytest.raises(JsonRpcError) as error:
        await rpc(left, "approval.deny", **key)
    assert error.value.code == INVALID_STATE
    assert (await left.approval_store.require(record.id)).arguments == record.arguments


async def test_gate_events_redact_inputs_and_reach_only_owner(pair, rpc):
    left, right = pair
    ready = asyncio.Event()
    owner = AsyncMock(hub=left.hub, is_closed=False)
    owner.send_notification.side_effect = lambda *_: ready.set()
    other = AsyncMock(hub=right.hub, is_closed=False)
    await left.hub.register(owner)
    await right.hub.register(other)
    request = ApprovalRequest(
        tool_name="publish",
        tool_call_id="call",
        arguments={"path": str(left.root)},
        description=str(left.root),
    )
    gate = left.desktop_approval_gate
    waiting = asyncio.create_task(gate.request_approval(request))
    try:
        await asyncio.wait_for(ready.wait(), timeout=5)
        method, params = owner.send_notification.await_args.args
        assert method == "approval.required"
        record = params["approval"]
        assert not record.arguments and not record.reason
        result = await rpc(left, "approval.deny", approval_id=record.id)
        assert (await waiting).decision is ApprovalDecision.DENIED
        assert owner.send_notification.await_count == 2
        owner.send_notification.assert_awaited_with("approval.resolved", result)
        other.send_notification.assert_not_awaited()
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        await left.hub.unregister(owner)
        await right.hub.unregister(other)


async def test_artifact_metadata_and_bytes_stay_in_owner_directory(pair, rpc):
    left, right = pair
    (left.workspace_root / "weekly.txt").write_text("甲", encoding="utf-8")
    artifact = await left.artifact_service.publish_file(
        path="weekly.txt", conversation_id="weekly"
    )
    assert (await rpc(right, "artifact.list", conversation_id="weekly"))["count"] == 0
    with pytest.raises(JsonRpcError) as error:
        await rpc(right, "artifact.get", id=artifact.id)
    assert error.value.code == RESOURCE_NOT_FOUND
    assert await right.artifact_service.file_path(artifact.id) is None
    path = await left.artifact_service.file_path(artifact.id)
    assert path.is_relative_to(left.root) and path.read_text(encoding="utf-8") == "甲"
    summary = (await rpc(left, "artifact.get", id=artifact.id))["artifact"]
    assert summary == artifact.public_dict()
    assert "source_path" not in summary and "source_version" not in summary
    assert (await rpc(left, "artifact.list"))["artifacts"] == [summary]


@pytest.mark.parametrize(
    "extra",
    [
        {"user_id": "other"},
        {"workspace_root": "../other"},
        {"workspace_id": "other"},
        {"conversation_id": "../other"},
        {"title": " "},
        {"title": "x" * 501},
        {"description": 42},
        {"description": "x" * 4001},
    ],
)
async def test_unexpected_or_invalid_creation_has_no_effect(pair, rpc, extra):
    left, right = pair
    params = {"title": "周报", "conversation_id": "weekly", **extra}
    with pytest.raises(JsonRpcError) as error:
        await rpc(left, "task.create", **params)
    assert error.value.code == RpcErrorCode.INVALID_PARAMS
    assert await left.task_store.list() == await right.task_store.list() == ()


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("approval.list", {"limit": 201}),
        ("task.get", {"task_id": "abcd"}),
        ("task.plan_reject", {"task_id": "../other"}),
        ("artifact.list", {"run_id": "x", "workspace_id": "other"}),
    ],
)
async def test_invalid_identifiers_and_filters_are_rejected(pair, rpc, method, params):
    with pytest.raises(JsonRpcError) as error:
        await rpc(pair[0], method, **params)
    assert error.value.code == RpcErrorCode.INVALID_PARAMS


def test_no_desktop_operations_and_no_relative_storage():
    dispatcher = build_workspace_dispatcher()
    for method in (
        "workspace.switch",
        "artifact.save",
        "artifact.preview",
        "system.restart",
        "conversation.send",
        "memory.list",
        "computer.latest_observation",
        "model_settings.get",
    ):
        assert not dispatcher.has_method(method)
    with pytest.raises(ValueError):
        GovernedWorkspace(Path("relative"))


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("unclaimed", TaskStatus.ACTIVE),
        ("published", TaskStatus.COMPLETED),
        ("interrupted", TaskStatus.FAILED),
        ("different-task", TaskStatus.FAILED),
        ("different-run", TaskStatus.FAILED),
        ("different-conversation", TaskStatus.FAILED),
        ("damaged", TaskStatus.FAILED),
        ("missing", TaskStatus.FAILED),
    ],
)
async def test_restart_reconciles_only_claimed_active_tasks(
    tmp_path, outcome, expected
):
    workspace = GovernedWorkspace(tmp_path)
    await workspace.initialize()
    store = workspace.task_store
    task = await store.create(title="周报", owner_conversation_id="weekly")
    task = await store.plan_accept(task.id)
    if outcome != "unclaimed":
        task = await store.attach_run(task.id, "claim")
    if outcome not in {"unclaimed", "interrupted"}:
        source = workspace.workspace_root / "draft.txt"
        source.write_text("draft", encoding="utf-8")
        item = await workspace.artifact_service.publish_file(
            path=source.name,
            task_id="b" * 32 if outcome == "different-task" else task.id,
            run_id="other" if outcome == "different-run" else "claim",
            conversation_id="other"
            if outcome == "different-conversation"
            else "weekly",
        )
        # Recovery needs the managed copy, not the original scratch file.
        source.unlink()
        managed = await workspace.artifact_service.file_path(item.id)
        if outcome == "damaged":
            managed.write_text("other", encoding="utf-8")
        if outcome == "missing":
            managed.unlink()
    await workspace.close()

    for _ in range(2):
        restarted = GovernedWorkspace(tmp_path)
        await restarted.initialize()
        stored = await restarted.task_store.get(task.id)
        assert stored.status is expected
        assert stored.run_ids == task.run_ids
        assert stored.revision == task.revision + int(outcome != "unclaimed")
        await restarted.close()
