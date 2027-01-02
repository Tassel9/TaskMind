"""Local process grants must track the launch and the actual input versions."""

import asyncio
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.approval import DesktopApprovalGate, SQLiteApprovalStore
from app.checkpoint import SQLiteCheckpointStore
from app.models.types import Message, ToolCall, ToolDefinition, ToolPermission
from app.sandbox import (
    SandboxConfig,
    SandboxFilesystemMode,
    SandboxLaunchSpec,
    SandboxNetworkMode,
    SandboxPolicyError,
    SandboxSupervisor,
)
from app.sandbox import authorization as auth
from app.server.rpc.methods.approvals import (
    approval_approve,
    approval_get,
    approval_list,
)
from app.server.rpc.protocol import JsonRpcError
from app.tools import (
    ApprovalDecision,
    ApprovalGate,
    ApprovalResponse,
    ApprovalScope,
    BaseTool,
    InMemoryPermissionRuleStore,
    PermissionEffect,
    ShellCommandTool,
    SQLitePermissionRuleStore,
    ToolExecutor,
    ToolRegistry,
    build_safe_rule,
)
from app.tools.approval import ApprovalRequest
from app.tools.hooks import ToolExecutionContext, ToolHook


class Process(BaseTool):
    """Read real files but do not run a program or contact a provider."""

    def __init__(self, root: Path):
        self.root = root
        self.program = root / "probe.exe"
        self.program.write_bytes(b"v1")
        self.source = root / "a.txt"
        self.source.write_text("private file body")
        (root / "b.txt").write_bytes(self.source.read_bytes())
        self.spec = SandboxLaunchSpec(
            command=str(self.program),
            cwd=str(root),
            args=("--flag", "private argv"),
            env={"TOKEN": "private environment"},
            backend="isolated",
            sandboxed=True,
        )
        self.sandbox = SandboxConfig(
            filesystem="read_only", network="denied", input_files=("a.txt",)
        )
        self.target = "out.txt"
        self.calls = []
        self._definition = ToolDefinition(
            name="mcp__probe__ping",
            description="ping",
            permission=ToolPermission.HUMAN_APPROVAL,
        )

    @property
    def definition(self):
        return self._definition

    def execution_info(self, arguments):
        return auth.describe_execution(
            self.spec,
            self.root,
            self.sandbox,
            arguments,
            configuration={"permission": self.definition.permission},
            output_file=self.target,
        )

    async def execute(self, arguments):
        auth.verify_launch(self.spec)
        with pytest.raises(SandboxPolicyError, match="launch configuration changed"):
            auth.verify_launch(self.spec.model_copy(update={"args": ()}))
        self.calls.append((auth.current_operation_id(), arguments))
        return "pong"


class RememberOnce(ApprovalGate):
    def __init__(self):
        self.requests = []

    async def request_approval(self, request):
        self.requests.append(request)
        return ApprovalResponse(
            decision="approved" if len(self.requests) == 1 else "denied",
            scope="conversation",
        )


def executor(tool, store, gate):
    tools = ToolRegistry()
    tools.register(tool)
    return ToolExecutor(tools, rule_store=store, approval_gate=gate)


async def call(runner, *, conversation="chat", run="run", store=None, **args):
    request = ToolCall(id="ping", name="mcp__probe__ping", arguments=args)
    return await runner.execute(
        request,
        context=ToolExecutionContext(
            tool_call=request,
            conversation_id=conversation,
            run_id=run,
            metadata={"operation_store": store},
        ),
    )


@pytest.mark.parametrize(
    "change",
    [
        "backend",
        "host",
        "program",
        "argv",
        "cwd",
        "workspace",
        "inputs",
        "version",
        "network",
        "filesystem",
        "target",
        "policy",
        "arguments",
        "conversation",
    ],
)
async def test_scoped_grant_requires_same_execution(tmp_path, monkeypatch, change):
    tool, gate = Process(tmp_path), RememberOnce()
    store = InMemoryPermissionRuleStore()
    runner = executor(tool, store, gate)
    assert (await call(runner)).success
    assert (await call(runner, run="next")).success
    assert len(gate.requests) == 1
    approved = gate.requests[0]
    assert "a.txt" in approved.summary() and "隔离执行" in approved.summary()
    (rule,) = await store.list()
    assert rule.matcher == {"signature": approved.execution_info.signature}
    options = {}
    if change == "backend":
        tool.spec = tool.spec.model_copy(update={"backend": "other"})
    elif change == "host":
        tool.spec = tool.spec.model_copy(update={"backend": "host", "sandboxed": False})
    elif change == "program":
        tool.program.write_bytes(b"v2")
    elif change == "argv":
        tool.spec = tool.spec.model_copy(update={"args": ("--other",)})
    elif change == "cwd":
        tool.spec = tool.spec.model_copy(update={"cwd": str(tmp_path.parent)})
    elif change == "workspace":
        tool.root = tmp_path / "another"
        tool.root.mkdir()
        (tool.root / "a.txt").write_bytes(tool.source.read_bytes())
    elif change == "inputs":
        tool.sandbox.input_files = ("b.txt",)
    elif change == "version":
        tool.source.write_text("changed file body")
    elif change == "network":
        tool.sandbox.network = SandboxNetworkMode.UNRESTRICTED
    elif change == "filesystem":
        tool.sandbox.filesystem = SandboxFilesystemMode.WORKSPACE_WRITE
    elif change == "target":
        tool.target = "elsewhere.txt"
    elif change == "policy":
        monkeypatch.setattr(auth, "POLICY_VERSION", "next")
    elif change == "arguments":
        options["token"] = "new"
    else:
        options["conversation"] = "elsewhere"
    result = await call(runner, **options)
    assert not result.success and "denied" in result.error
    assert len(gate.requests) == 2 and len(tool.calls) == 2


@pytest.mark.parametrize("broad", [False, True])
async def test_old_allow_cannot_authorize_process_and_deny_survives_restart(
    tmp_path, broad
):
    path = tmp_path / "rules.db"
    store = SQLitePermissionRuleStore(path)
    await store.initialize()
    tool, gate = Process(tmp_path), RememberOnce()
    args = {"command": "echo hello"}
    legacy = build_safe_rule(
        tool_name=tool.definition.name,
        arguments=args,
        scope=ApprovalScope.CONVERSATION,
        scope_id="chat",
    )
    await store.add(legacy)
    assert (await call(executor(tool, store, gate), **args)).success
    assert len(gate.requests) == 1  # An exact-argument ALLOW was insufficient.
    denied = legacy.model_copy(update={"id": "deny", "effect": PermissionEffect.DENY})
    if broad:
        denied.matcher_type = "command_prefix"
        denied.matcher = {"prefix": "echo"}
    await store.add(denied)
    store = SQLitePermissionRuleStore(path)
    await store.initialize()
    runner = executor(tool, store, gate)
    for level in (ToolPermission.HUMAN_APPROVAL, ToolPermission.ALLOWED):
        tool.definition.permission = level
        result = await call(runner, **args)
        assert not result.success and "stored permission rule" in result.error
    assert len(gate.requests) == len(tool.calls) == 1


async def test_script_approval_keeps_manifest_and_old_command_signatures(tmp_path):
    store = SQLiteApprovalStore(tmp_path / "approvals.db")
    await store.initialize()
    args = {"command": "private script"}
    old = Process(tmp_path).execution_info(args)
    assert "snapshot_inputs" not in old.model_dump()
    assert "script_runtime" not in old.model_dump()
    item = auth.InputVersion(path="data.json", size=1, sha256="0" * 64)
    info = old.model_copy(
        update={"script_runtime": "python", "snapshot_inputs": (item,)}
    )
    assert info.signature != old.signature
    gate = DesktopApprovalGate(store)

    async def approve(method, params):
        if method == "approval.required":
            card = params["approval"]
            stored = await store.require(card.id)
            assert stored.arguments == {}
            assert stored.execution_info == info
            assert gate.with_preview(stored).execution_info == info
            assert "private script" not in stored.model_dump_json()
            await gate.approve(card.id)

    gate.set_broadcaster(approve)
    request = ApprovalRequest(
        tool_name="run_shell_command", tool_call_id="script",
        arguments=args, execution_info=info,
    )
    decision = await asyncio.wait_for(gate.request_approval(request), 5)
    assert decision.decision is ApprovalDecision.APPROVED


@pytest.mark.parametrize("action", ["approve", "deny"])
async def test_decision_between_commit_and_create_return(tmp_path, monkeypatch, action):
    store = SQLiteApprovalStore(tmp_path / "approvals.db")
    await store.initialize()
    notifications = []

    async def broadcast(method, params):
        notifications.append(method)

    gate = DesktopApprovalGate(store, broadcaster=broadcast)
    create = store.create
    args = {"task": "preview", "headers": {"Authorization": "private key"}}
    request = ApprovalRequest(
        tool_name="mcp__probe__ping",
        tool_call_id="early",
        conversation_id="chat",
        arguments=args,
        execution_info=Process(tmp_path).execution_info(args),
    )

    async def early_decision(**kwargs):
        record = await create(**kwargs)
        (stored,) = await store.list()
        assert stored.arguments == {}
        preview = gate.with_preview(stored)
        assert preview.arguments["task"] == "preview"
        assert "private key" not in preview.model_dump_json()
        if action == "approve":
            await gate.approve(stored.id, scope=ApprovalScope.CONVERSATION)
        else:
            await gate.deny(stored.id)
        return record  # Simulate a stale PENDING read before create() returns.

    monkeypatch.setattr(store, "create", early_decision)
    result = await asyncio.wait_for(gate.request_approval(request), timeout=5)
    if action == "approve":
        assert result.decision is ApprovalDecision.APPROVED
        assert result.scope is ApprovalScope.CONVERSATION
    else:
        assert result.decision is ApprovalDecision.DENIED
    assert gate.pending_count == 0
    assert notifications == ["approval.resolved"]


@pytest.mark.parametrize("error", [OSError, asyncio.CancelledError])
async def test_create_failure_drops_waiter_and_preview(tmp_path, monkeypatch, error):
    store = SQLiteApprovalStore(tmp_path / "approvals.db")
    gate = DesktopApprovalGate(store)

    async def fail(**kwargs):
        assert gate.pending_count == 1
        raise error()

    monkeypatch.setattr(store, "create", fail)
    request = ApprovalRequest(
        tool_name="computer_type", tool_call_id="typing", arguments={"text": "private"}
    )
    with pytest.raises(error):
        await gate.request_approval(request)
    assert gate.pending_count == 0
    assert not gate._previews


async def test_desktop_approval_live_preview_durable_grant_and_policy_recovery(
    tmp_path, monkeypatch
):
    path = tmp_path / "approvals.db"
    store = SQLiteApprovalStore(path)
    rules = SQLitePermissionRuleStore(path)
    await store.initialize()
    await rules.initialize()
    tool = Process(tmp_path)
    ready = asyncio.Event()

    async def broadcast(method, params):
        if method == "approval.required":
            ready.set()

    gate = DesktopApprovalGate(store, broadcaster=broadcast)
    rpc = SimpleNamespace(
        application=SimpleNamespace(approval_store=store, desktop_approval_gate=gate)
    )
    args = {"task": "live preview", "headers": {"Authorization": "private key"}}
    waiting = asyncio.create_task(call(executor(tool, rules, gate), **args))
    await asyncio.wait_for(ready.wait(), 5)
    (preview,) = (await approval_list({}, rpc))["approvals"]
    assert preview.arguments["task"] == "live preview"
    assert "private key" not in preview.model_dump_json()
    assert preview.execution_info == tool.execution_info(args)
    params = {"approval_id": preview.id}
    assert (await approval_get(params, rpc))["approval"] == preview
    assert not tool.calls
    with pytest.raises(JsonRpcError):
        await approval_approve({**params, "scope": "run"}, rpc)
    resolved = await approval_approve({**params, "scope": "conversation"}, rpc)
    assert (await asyncio.wait_for(waiting, 5)).success
    assert tool.calls == [(None, args)]
    assert resolved["approval"].arguments == {}
    assert (await store.require(preview.id)).execution_info == preview.execution_info
    assert b"private" not in path.read_bytes()
    assert b"live preview" not in path.read_bytes()
    reopened = SQLitePermissionRuleStore(path)
    await reopened.initialize()
    runner = executor(tool, reopened, None)
    assert (await call(runner, run="next", **args)).success
    journal = SQLiteCheckpointStore(tmp_path / "checkpoint.db")
    await journal.initialize()
    message = Message(role="user", content="ping")
    await journal.start("interrupted", conversation_id="chat", user_message=message)
    await journal.interrupt("interrupted")
    await journal.start(
        "recovered",
        conversation_id="chat",
        user_message=message,
        recovery_run_id="interrupted",
    )
    monkeypatch.setattr(auth, "POLICY_VERSION", "next")
    result = await call(runner, run="recovered", store=journal, **args)
    assert not result.success and "requires human approval" in result.error
    assert await journal.operations("recovered") == ()
    assert len(tool.calls) == 2


@pytest.mark.parametrize("change", [True, False])
async def test_dispatch_rechecks_after_durable_claim(tmp_path, monkeypatch, change):
    store = SQLiteCheckpointStore(tmp_path / "journal.db")
    await store.initialize()
    await store.start(
        "run", conversation_id="chat", user_message=Message(role="user", content="ping")
    )
    tool = Process(tmp_path)
    tool.definition.permission = ToolPermission.ALLOWED
    claim = store.claim_operation

    async def claim_and_change(**identity):
        result = await claim(**identity)
        if change:
            tool.source.write_text("mutated during claim")
        return result

    monkeypatch.setattr(store, "claim_operation", claim_and_change)
    result = await call(executor(tool, None, None), store=store)
    (operation,) = await store.operations("run")
    if change:
        assert not result.success and "changed after approval" in result.error
        assert operation.state == "no_effect" and not tool.calls
    else:
        assert result.success and operation.state == "confirmed"
        assert tool.calls == [(operation.operation_id, {})]
    assert auth.current_operation_id() is None


async def test_approval_wait_cannot_swap_program(tmp_path):
    tool = Process(tmp_path)

    class Swap(ApprovalGate):
        async def request_approval(self, request):
            tool.program.write_bytes(b"v2")
            return ApprovalResponse(decision=ApprovalDecision.APPROVED)

    result = await call(executor(tool, None, Swap()))
    assert not result.success and "changed after approval" in result.error
    assert not tool.calls


async def test_deny_created_during_approval_wins(tmp_path):
    tool, store = Process(tmp_path), InMemoryPermissionRuleStore()

    class DenyDuringApproval(ApprovalGate):
        async def request_approval(self, request):
            await store.add(
                build_safe_rule(
                    tool_name=request.tool_name,
                    scope=ApprovalScope.CONVERSATION,
                    scope_id=request.conversation_id,
                    arguments=request.arguments,
                    effect=PermissionEffect.DENY,
                )
            )
            return ApprovalResponse(decision="approved")

    result = await call(executor(tool, store, DenyDuringApproval()))
    assert not result.success and "permission changed" in result.error
    assert not tool.calls


async def test_revoked_rule_cannot_be_used_for_dispatch(tmp_path):
    tool, store = Process(tmp_path), InMemoryPermissionRuleStore()
    runner = executor(tool, store, RememberOnce())
    assert (await call(runner)).success

    class Revoke(ToolHook):
        async def on_approval_completed(self, context, request, decision, rule=None):
            await store.remove(rule.id)

    request = ToolCall(id="ping", name=tool.definition.name, arguments={})
    result = await runner.execute(
        request,
        context=ToolExecutionContext(tool_call=request, conversation_id="chat"),
        hooks=(Revoke(),),
    )
    assert not result.success and "permission changed" in result.error
    assert len(tool.calls) == 1


async def test_scope_type_collision_does_not_cross_conversations(tmp_path):
    tool, gate = Process(tmp_path), RememberOnce()
    runner = executor(tool, InMemoryPermissionRuleStore(), gate)
    assert (await call(runner)).success
    assert not (await call(runner, run="chat", conversation="other")).success
    assert len(gate.requests) == 2 and len(tool.calls) == 1


async def test_existing_approvals_without_execution_column_can_still_be_read(tmp_path):
    path = tmp_path / "legacy.db"
    store = SQLiteApprovalStore(path)
    await store.initialize()
    old = await store.create(
        run_id="run",
        conversation_id="chat",
        tool_name="other",
        tool_call_id="call",
        arguments={"a": 1},
    )
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE approvals DROP COLUMN execution_info_json")
    await store.initialize()
    assert await store.require(old.id) == old


@pytest.mark.skipif(os.name != "nt", reason="Windows AppContainer")
async def test_native_shell_only_reuses_same_input_version(tmp_path, monkeypatch):
    source = tmp_path / "input.txt"
    source.write_bytes(b"version 1")
    shell = ShellCommandTool(tmp_path, sandbox_supervisor=SandboxSupervisor(tmp_path))
    gate = RememberOnce()
    runner = executor(shell, InMemoryPermissionRuleStore(), gate)
    start = asyncio.create_subprocess_exec
    launches = []

    async def counted_launch(*args, **kwargs):
        launches.append(args[0])
        return await start(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", counted_launch)
    request = ToolCall(
        id="shell",
        name=shell.definition.name,
        arguments={"command": "type input.txt", "input_files": ["input.txt"]},
    )
    context = ToolExecutionContext(tool_call=request, conversation_id="chat")
    for _ in range(2):
        result = await runner.execute(request, context=context)
        assert result.success and json.loads(result.output)["stdout"] == "version 1"
    assert len(gate.requests) == 1
    source.write_bytes(b"version 2")
    denied = await runner.execute(request, context=context)
    assert not denied.success and "denied" in denied.error
    assert len(gate.requests) == len(launches) == 2
    assert (
        gate.requests[0].execution_info.input_files[0].sha256
        != gate.requests[1].execution_info.input_files[0].sha256
    )
