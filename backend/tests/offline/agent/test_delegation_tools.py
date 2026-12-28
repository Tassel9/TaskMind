"""Offline integration of opt-in child tools, with host-bound identities."""

from __future__ import annotations

import asyncio
import json
from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app.agents_tools import (
    AgentInboxTool,
    DelegateAgentTool,
    OpenAgentSessionTool,
    SendAgentMessageTool,
    SpawnAgentTool,
    StopAgentTool,
    WaitAgentTool,
)
from app.application import Application
from app.memory import MemoryMaintenanceConfig, MemoryReflectionConfig
from app.models.types import AgentMode, ModelUsage, ToolCall
from app.run import RunStatus
from app.skill_learning import SkillLearningSettings
from app.tools.base import ToolNotApplied
from app.tools.hooks import ToolExecutionContext
from tests.offline.run.test_run_manager import fake_registry, model_response

_TASK = "只读核对记录 Q17"
_CALL = ToolCall(id="sub-1", name="delegate_agent", arguments={"task": _TASK})


def _context(**overrides) -> ToolExecutionContext:
    return ToolExecutionContext(
        **{"run_id": "r", "conversation_id": "chat", "tool_call": _CALL, **overrides}
    )


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"task": " "},
        {"task": False},
        {"task": "ok", "session_id": None},
        {"task": "ok", "session_id": ""},
        {"task": "ok", "owner": "forged"},
        {"task": "ok", "run_id": "forged"},
        {"task": "ok", "request_id": "forged"},
        {"task": "ok", "tools": ["shell"]},
    ],
)
async def test_reject_invalid_or_untrusted_fields(args):
    supervisor = AsyncMock()
    tool = DelegateAgentTool(supervisor)
    with pytest.raises(ToolNotApplied):
        await tool.execute_with_context(args, _context())
    supervisor.delegate.assert_not_awaited()


async def test_requires_host_context_and_preserves_parent_identity():
    supervisor = AsyncMock()
    tool = DelegateAgentTool(supervisor)
    with pytest.raises(ToolNotApplied):
        await tool.execute({"task": _TASK})
    for context in (_context(run_id=None), _context(mode=AgentMode.PLAN)):
        with pytest.raises(ToolNotApplied):
            await tool.execute_with_context({"task": _TASK}, context)
    supervisor.delegate.assert_not_awaited()
    await tool.execute_with_context(
        {"task": _TASK, "session_id": "sid"}, _context(conversation_id=None)
    )
    supervisor.delegate.assert_awaited_once_with(
        "run:r", "r", _TASK, session_id="sid", request_id="sub-1"
    )


def _app(tmp_path: Path, registry):
    return Application(
        provider="fake",
        model="fake-model",
        registry=registry,
        database=tmp_path / "runtime.db",
        workspace_root=tmp_path,
        tasks_dir=tmp_path / "tasks",
        mcp_config=tmp_path / "mcp.json",
        memory_dir=tmp_path / "memory",
        skills_user_dir=tmp_path / "skills",
        skills_project_dir=tmp_path / "project-skills",
        memory_reflection_config=MemoryReflectionConfig(_env_file=None, enabled=False),
        memory_maintenance_config=MemoryMaintenanceConfig(
            _env_file=None, enabled=False
        ),
        skill_learning_settings=SkillLearningSettings(
            _env_file=None,
            skill_learning_enabled=False,
            skill_learning_data_dir=tmp_path / "learning",
        ),
    )


@pytest.mark.parametrize("flag", [None, "0", "1"])
async def test_application_wire_up_and_bound_context(tmp_path, monkeypatch, flag):
    if flag is None:
        monkeypatch.delenv("TASKMIND_SUBAGENTS", raising=False)
    else:
        monkeypatch.setenv("TASKMIND_SUBAGENTS", flag)
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    supervisor = AsyncMock()
    supervisor.delegate.return_value = {
        "session_id": "child-a",
        "run_id": "r2",
        "status": "completed",
        "output": "Q17 OK",
    }
    factory = Mock(return_value=supervisor)
    monkeypatch.setattr("app.delegation.Supervisor", factory, raising=False)
    registry, adapter = fake_registry(
        [
            model_response(tool_calls=(_CALL,)),
            model_response(content="收到"),
        ]
    )
    app = _app(tmp_path, registry)
    await app.start()
    try:
        if flag != "1":
            assert "delegate_agent" not in app.tool_registry.names()
            assert app.subagent_supervisor is None
            factory.assert_not_called()
            return
        scope = sha256(str(app.workspace_root).encode()).hexdigest()
        factory.assert_called_once_with(
            tmp_path / f"runtime.db.{scope}.subagents.sqlite3",
            registry,
            provider="fake",
            model="fake-model",
        )
        assert app.subagent_supervisor is supervisor
        supervisor.start.assert_awaited_once()
        expected = {
            "open_agent_session",
            "delegate_agent",
            "spawn_agent",
            "wait_agent",
            "stop_agent",
            "send_agent_message",
            "agent_inbox",
        }
        for name in expected:
            assert name in app.tool_registry.names()
            assert not app.tool_registry.is_allowed_for_mode(name, AgentMode.PLAN)
        result = await app.runtime.run("核对", conversation_id="chat", run_id="r")
        assert result.ok, result.error
        assert expected <= {t.name for t in adapter.requests[0].tools}
        assert result.tool_calls[0].result.success, result.tool_calls[0].result.error
        supervisor.delegate.assert_awaited_once_with(
            "chat", "r", _TASK, session_id=None, request_id="sub-1"
        )
        assert any("Q17 OK" in (m.content or "") for m in adapter.requests[-1].messages)
    finally:
        await app.close()
        await app.close()
    supervisor.close.assert_awaited_once()
    assert app.subagent_supervisor is None


async def test_application_real_supervisor_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("TASKMIND_SUBAGENTS", "1")
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    registry, adapter = fake_registry(
        [
            model_response(tool_calls=(_CALL,), usage=ModelUsage(total_tokens=3)),
            model_response(
                content="Q17-ONLY",
                usage=ModelUsage(
                    input_tokens=100,
                    uncached_input_tokens=7,
                    output_tokens=5,
                    total_tokens=105,
                    model_calls=1,
                ),
            ),
            model_response(content="收到", usage=ModelUsage(total_tokens=4)),
        ]
    )
    app = _app(tmp_path, registry)
    await app.start()
    try:
        result = await app.runtime.run("TOP_LEVEL_ONLY", conversation_id="chat")
        assert result.ok, result.error
        receipt = result.tool_calls[0].result
        assert receipt.success, receipt.error
        entry = json.loads(receipt.output)
        assert entry["status"] == "completed", entry
        assert entry["output"] == "Q17-ONLY"
        assert entry["run_id"] != result.run_id
        ledger = app.checkpoint_store.model_requests
        cost = await ledger.snapshot_for_trace(result.run_id)
        assert (cost.calls, cost.tokens, cost.unknown) == (3, 3 + 7 + 5 + 4, 0)
        assert await ledger.snapshot_for_trace(entry["run_id"]) == cost
        child = adapter.requests[1]
        assert "TOP_LEVEL_ONLY" not in str(child.messages)
        assert _TASK in str(child.messages)
        assert not any(t.name == "delegate_agent" for t in child.tools)
        sid = entry["session_id"]
        followup = ToolCall(
            id="sub-2",
            name="delegate_agent",
            arguments={"task": "补充说明", "session_id": sid},
        )
        adapter.responses.extend(
            [
                model_response(tool_calls=(followup,)),
                model_response(content="同一条记录"),
                model_response(content="已答复"),
            ]
        )
        follow = await app.runtime.run("NEXT_PARENT_ONLY", conversation_id="chat")
        assert follow.ok, follow.error
        again = json.loads(follow.tool_calls[0].result.output)
        assert again["session_id"] == sid
        assert again["run_id"] != entry["run_id"]
        repeat = adapter.requests[4]
        assert "Q17-ONLY" in str(repeat.messages)
        assert "NEXT_PARENT_ONLY" not in str(repeat.messages)
        adapter.responses.extend(
            [
                model_response(tool_calls=(followup,)),
                model_response(content="拒绝"),
            ]
        )
        denied = await app.runtime.run("outside", conversation_id="other")
        assert not denied.tool_calls[0].result.success
        assert len(adapter.requests) == 8
        assert not await app.checkpoint_store.has_unresolved_operations(denied.run_id)
    finally:
        await app.close()


@pytest.mark.parametrize(
    "tool,args",
    [
        (SendAgentMessageTool, {"session_id": "s", "text": "new", "delivery": "wake"}),
        (SendAgentMessageTool, {"session_id": "s", "text": "n" * 4001}),
        (SendAgentMessageTool, {"session_id": "s", "text": "ok", "from": "outside"}),
        (AgentInboxTool, {"after": True}),
        (AgentInboxTool, {"after": -1}),
        (AgentInboxTool, {"after": 2**63}),
        (AgentInboxTool, {"limit": 21}),
        (AgentInboxTool, {"limit": 1.0}),
        (AgentInboxTool, {"owner": "outside"}),
        (OpenAgentSessionTool, {"owner": "outside"}),
        (SpawnAgentTool, {"task": "new", "owner": "outside"}),
        (SpawnAgentTool, {"task": "new", "session_id": "s", "deliver_to": "s"}),
        (DelegateAgentTool, {"task": "new", "session_id": "s", "deliver_to": "s"}),
        (DelegateAgentTool, {"task": "new", "deliver_to": ["first", "second"]}),
        (StopAgentTool, {"session_id": " "}),
        (StopAgentTool, {"session_id": "s", "run_id": "other"}),
        (WaitAgentTool, {"job_id": "j", "timeout": 21}),
        (WaitAgentTool, {"job_id": "j", "timeout": -1}),
        (WaitAgentTool, {"job_id": "j", "timeout": True}),
    ],
)
async def test_message_validation(tool, args):
    supervisor = AsyncMock()
    with pytest.raises(ToolNotApplied):
        await tool(supervisor).execute_with_context(args, _context())
    assert not supervisor.mock_calls


async def test_message_routing_and_cursor():
    supervisor = AsyncMock()
    send = SendAgentMessageTool(supervisor)
    for mode in [None, "steer"]:
        args = {"session_id": "s", "text": "latest"}
        if mode:
            args["delivery"] = mode
        await send.execute_with_context(args, _context())
        supervisor.send.assert_awaited_with(
            "chat", "r", "s", "latest", delivery=mode or "queue", request_id="sub-1"
        )
    reader = AgentInboxTool(supervisor)
    await reader.execute_with_context({}, _context())
    supervisor.inbox.assert_awaited_once_with("chat", after=0, limit=10)
    await reader.execute_with_context({"after": 12, "limit": 2}, _context())
    supervisor.inbox.assert_awaited_with("chat", after=12, limit=2)


async def test_queue_delivery_through_registered_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("TASKMIND_SUBAGENTS", "1")
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    registry, adapter = fake_registry([model_response(content="before")])
    app = _app(tmp_path, registry)
    await app.start()
    try:
        initial = await app.subagent_supervisor.delegate("chat", "setup", "start")
        sid = initial["session_id"]
        msg = ToolCall(
            id="m1",
            name="send_agent_message",
            arguments={"session_id": sid, "text": "BOUNDARY_MARKER"},
        )
        check = ToolCall(id="check1", name="agent_inbox", arguments={})
        adapter.responses.extend(
            [
                model_response(
                    tool_calls=(
                        msg,
                        check,
                    )
                ),
                model_response(content="sent"),
            ]
        )
        first = await app.runtime.run("notify", conversation_id="chat")
        sent, before = [json.loads(t.result.output) for t in first.tool_calls]
        assert sent["status"] == "accepted"
        resend = app.tool_registry.get("send_agent_message")
        repeated = await resend.execute_with_context(
            msg.arguments, _context(run_id=first.run_id, tool_call=msg)
        )
        assert repeated["message_id"] == sent["message_id"]
        assert len(adapter.requests) == 3
        assert len(before) == 1 and before[0]["output"] == "before"
        check = ToolCall(
            id="check2", name="agent_inbox", arguments={"after": before[0]["seq"]}
        )
        more = ToolCall(
            id="follow1",
            name="delegate_agent",
            arguments={"session_id": sid, "task": "continue"},
        )
        adapter.responses.extend(
            [
                model_response(tool_calls=(more,)),
                model_response(content="after"),
                model_response(tool_calls=(check,)),
                model_response(content="read"),
            ]
        )
        final = await app.runtime.run("continue working", conversation_id="chat")
        assert str(adapter.requests[4].messages).count("BOUNDARY_MARKER") == 1
        after = json.loads(final.tool_calls[-1].result.output)
        assert len(after) == 1 and after[0]["output"] == "after"
        assert after[0]["seq"] > before[0]["seq"]
        ops = await app.checkpoint_store.operations(first.run_id)
        assert [o.tool_name for o in ops] == ["send_agent_message"]
    finally:
        await app.close()


async def test_background_tools_runtime_and_journal(tmp_path, monkeypatch):
    monkeypatch.setenv("TASKMIND_SUBAGENTS", "1")
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    supervisor = AsyncMock()
    supervisor.spawn.return_value = {
        "session_id": "s",
        "job_id": "j",
        "status": "queued",
    }
    supervisor.wait.return_value = {
        "session_id": "s",
        "job_id": "j",
        "status": "running",
    }
    supervisor.cancel.return_value = {"session_id": "s", "status": "cancelled"}
    monkeypatch.setattr("app.delegation.Supervisor", Mock(return_value=supervisor))
    calls = (
        ToolCall(id="spawn", name="spawn_agent", arguments={"task": "analyze"}),
        ToolCall(id="wait", name="wait_agent", arguments={"job_id": "j"}),
        ToolCall(id="stop", name="stop_agent", arguments={"session_id": "s"}),
    )
    registry, _ = fake_registry(
        [
            *(model_response(tool_calls=(c,)) for c in calls),
            model_response(content="done"),
        ]
    )
    app = _app(tmp_path, registry)
    await app.start()
    try:
        run_id, _ = await app.run_manager.start("work", conversation_id="chat")
        run = await app.run_manager.wait(run_id)
        assert run.status == RunStatus.COMPLETED, run.error
        supervisor.spawn.assert_awaited_once_with(
            "chat", run_id, "analyze", session_id=None, request_id="spawn"
        )
        supervisor.wait.assert_awaited_once_with("chat", "j", timeout=8)
        supervisor.cancel.assert_awaited_once_with("chat", "s")
        supervisor.cancel_parent.assert_not_awaited()
        ops = await app.checkpoint_store.operations(run_id)
        assert [o.tool_name for o in ops] == ["spawn_agent", "stop_agent"]
    finally:
        await app.close()


@pytest.mark.parametrize(
    "operation,status",
    [("cancel", RunStatus.CANCELLED), ("interrupt", RunStatus.INTERRUPTED)],
)
async def test_stop_parent_cancels_its_background_jobs(
    tmp_path, monkeypatch, operation, status
):
    monkeypatch.setenv("TASKMIND_SUBAGENTS", "1")
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    registry, adapter = fake_registry([])
    parent_waiting = asyncio.Event()
    child_waiting = asyncio.Event()
    child_stopped = asyncio.Event()
    spawn = ToolCall(id="spawn1", name="spawn_agent", arguments={"task": "CHILD_WORK"})
    entry = {}

    async def block(request):
        message = request.messages[-1]
        if "CHILD_WORK" in message.content:
            child_waiting.set()
            try:
                await asyncio.Event().wait()
            finally:
                child_stopped.set()
        if message.role.value == "tool":
            result = json.loads(message.content)
            entry.update(json.loads(result["output"]))
            parent_waiting.set()
            await asyncio.Event().wait()
        return model_response(tool_calls=(spawn,))

    adapter.complete = block
    app = _app(tmp_path, registry)
    await app.start()
    try:
        run_id, _ = await app.run_manager.start("work", conversation_id="chat")
        await asyncio.wait_for(parent_waiting.wait(), timeout=5)
        await asyncio.wait_for(child_waiting.wait(), timeout=5)
        run = await getattr(app.run_manager, operation)(run_id)
        assert run.status is status
        assert child_stopped.is_set()
        receipt = await app.subagent_supervisor.wait("chat", entry["job_id"], timeout=0)
        assert receipt["status"] == "cancelled"
        with pytest.raises(PermissionError):
            await app.subagent_supervisor.spawn("chat", run_id, "late")
    finally:
        await app.close()


async def test_subagent_purge_failure_keeps_conversation_for_retry(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TASKMIND_SUBAGENTS", "1")
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    registry, _ = fake_registry([])
    supervisor = AsyncMock()
    supervisor.purge.side_effect = [RuntimeError("busy"), None]
    monkeypatch.setattr("app.delegation.Supervisor", Mock(return_value=supervisor))
    app = _app(tmp_path, registry)
    await app.start()
    try:
        owner = (await app.conversation_store.create()).id
        delete = app.conversation_lifecycle.delete
        with pytest.raises(RuntimeError, match="busy"):
            await delete(owner)
        assert await app.conversation_store.get(owner) is not None
        assert (await delete(owner)).deleted
        assert await delete(owner) is None
        assert supervisor.purge.await_count == 2
        supervisor.purge.assert_awaited_with(owner)
    finally:
        await app.close()


@pytest.mark.parametrize("enabled", [True, False])
async def test_purge_removes_prior_jobs_even_after_feature_switch(
    tmp_path, monkeypatch, enabled
):
    monkeypatch.setenv("TASKMIND_SUBAGENTS", "1")
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    registry, _ = fake_registry([model_response(content="private")])
    app = _app(tmp_path, registry)
    await app.start()
    try:
        owner = (await app.conversation_store.create()).id
        supervisor = app.subagent_supervisor
        job = await supervisor.delegate(owner, "run", "test")
        assert (await supervisor.inbox(owner))[0]["output"] == "private"
        if not enabled:
            await app.close()
            monkeypatch.delenv("TASKMIND_SUBAGENTS")
            registry, _ = fake_registry([])
            app = _app(tmp_path, registry)
            await app.start()
            assert app.subagent_supervisor is None
            assert "spawn_agent" not in app.tool_registry.names()
        assert (await app.conversation_lifecycle.delete(owner)).deleted
        store = supervisor.store
        assert store.inbox(owner, 0, 1) == []
        with pytest.raises(PermissionError):
            store.fetch(owner, job["job_id"])
        with pytest.raises(PermissionError):
            store.submit(owner, "later", "request", "stale", None)
    finally:
        await app.close()


async def test_background_results_and_stop_are_owner_bound(tmp_path, monkeypatch):
    monkeypatch.setenv("TASKMIND_SUBAGENTS", "1")
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    registry, adapter = fake_registry([model_response(content="private")])
    app = _app(tmp_path, registry)
    await app.start()
    try:
        spawn = app.tool_registry.get("spawn_agent")
        wait = app.tool_registry.get("wait_agent")
        stop = app.tool_registry.get("stop_agent")
        own = _context()
        outside = _context(conversation_id="other")
        first = await spawn.execute_with_context({"task": "work"}, own)
        retry = await spawn.execute_with_context({"task": "work"}, own)
        assert retry["job_id"] == first["job_id"]
        job = {"job_id": first["job_id"]}
        session = {"session_id": first["session_id"]}
        with pytest.raises(ToolNotApplied):
            await wait.execute_with_context(job, outside)
        with pytest.raises(ToolNotApplied):
            await stop.execute_with_context(session, outside)
        receipt = await wait.execute_with_context(job, own)
        assert receipt["status"] == "completed"
        assert receipt["output"] == "private"
        assert len(adapter.requests) == 1
        assert (await stop.execute_with_context(session, own))["status"] == "stopped"
        with pytest.raises(ToolNotApplied):
            await spawn.execute_with_context(
                {"task": "again", **session}, _context(run_id="next")
            )
    finally:
        await app.close()


async def test_open_and_route_tools_bind_host_ids():
    supervisor = AsyncMock()
    context = _context()
    await OpenAgentSessionTool(supervisor).execute_with_context({}, context)
    supervisor.open_session.assert_awaited_once_with("chat", "r", request_id="sub-1")
    for cls, method in [
        (DelegateAgentTool, supervisor.delegate),
        (SpawnAgentTool, supervisor.spawn),
    ]:
        await cls(supervisor).execute_with_context(
            {"task": "analyze", "session_id": "s", "deliver_to": "d"}, context
        )
        method.assert_awaited_once_with(
            "chat", "r", "analyze", session_id="s", request_id="sub-1", deliver_to="d"
        )


@pytest.mark.parametrize("sender", ["delegate_agent", "spawn_agent"])
async def test_registered_child_to_child_route(tmp_path, monkeypatch, sender):
    monkeypatch.setenv("TASKMIND_SUBAGENTS", "1")
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    registry, adapter = fake_registry(
        [
            model_response(content="PRIVATE_RECEIPT_673"),
            model_response(content="read"),
        ]
    )
    app = _app(tmp_path, registry)
    await app.start()

    async def invoke(name, request_id, owner="chat", **arguments):
        call = ToolCall(name=name, id=request_id, arguments=arguments)
        tool = app.tool_registry.get(name)
        return await tool.execute_with_context(
            arguments, _context(conversation_id=owner, tool_call=call)
        )

    try:
        target = await invoke("open_agent_session", "create")
        assert target == await invoke("open_agent_session", "create")
        sid = target["session_id"]
        with pytest.raises(ToolNotApplied):
            await invoke(sender, "intrude", "other", task="intrude", deliver_to=sid)
        assert not adapter.requests
        source = await invoke(sender, "send", task="inspect", deliver_to=sid)
        done = await invoke("wait_agent", "read", job_id=source["job_id"])
        assert done == {
            "session_id": source["session_id"],
            "job_id": source["job_id"],
            "status": "completed",
            "delivered_to": sid,
        }
        assert "PRIVATE_RECEIPT_673" not in str(source)
        replay = await invoke(sender, "send", task="inspect", deliver_to=sid)
        assert replay == done
        assert len(adapter.requests) == 1
        parent = await invoke("agent_inbox", "receipt")
        assert [item["job_id"] for item in parent] == [source["job_id"]]
        assert parent[0]["output"] == "PRIVATE_RECEIPT_673"
        recipient = await invoke(
            "delegate_agent", "receive", task="read your messages", session_id=sid
        )
        assert recipient["output"] == "read"
        assert len(adapter.requests) == 2
        assert str(adapter.requests[1].messages).count("PRIVATE_RECEIPT_673") == 1
    finally:
        await app.close()


async def test_runtime_routes_only_receipt_until_explicit_inbox(tmp_path, monkeypatch):
    monkeypatch.setenv("TASKMIND_SUBAGENTS", "1")
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    registry, adapter = fake_registry([])
    app = _app(tmp_path, registry)
    await app.start()
    try:
        target = await app.subagent_supervisor.open_session("chat", "setup")
        call = ToolCall(
            name="delegate_agent",
            id="handoff",
            arguments={"task": "analyze", "deliver_to": target["session_id"]},
        )
        inbox = ToolCall(name="agent_inbox", id="read", arguments={})
        adapter.responses.extend(
            [
                model_response(tool_calls=(call,)),
                model_response(content="HANDOFF_ONLY_881"),
                model_response(tool_calls=(inbox,)),
                model_response(content="read"),
            ]
        )
        result = await app.runtime.run("coordinate", conversation_id="chat")
        assert result.ok, result.error
        assert len(adapter.requests) == 4
        receipt = adapter.requests[2].messages
        assert "delivered_to" in str(receipt)
        assert "HANDOFF_ONLY_881" not in str(receipt)
        assert "HANDOFF_ONLY_881" in str(adapter.requests[3].messages)
    finally:
        await app.close()


async def test_active_recipient_sees_direct_message_before_commit(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TASKMIND_SUBAGENTS", "1")
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    registry, adapter = fake_registry([])
    started, release = asyncio.Event(), asyncio.Event()
    seen = []

    async def complete(request):
        prompt = request.messages[-1].content
        seen.append(prompt)
        if "EMIT_SOURCE" in prompt:
            return model_response(content="NEW_FACT_19")
        if "NEW_FACT_19" in prompt:
            return model_response(content="revised")
        started.set()
        await release.wait()
        return model_response(content="stale")

    adapter.complete = complete
    app = _app(tmp_path, registry)
    await app.start()
    try:
        get = app.tool_registry.get
        first = await get("spawn_agent").execute_with_context(
            {"task": "RECEIVE_FACT"}, _context(run_id="first")
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        receipt = await get("delegate_agent").execute_with_context(
            {"task": "EMIT_SOURCE", "deliver_to": first["session_id"]},
            _context(run_id="second"),
        )
        assert receipt["delivered_to"] == first["session_id"]
        release.set()
        result = await get("wait_agent").execute_with_context(
            {"job_id": first["job_id"]}, _context(run_id="third")
        )
        assert result["output"] == "revised"
        assert len(seen) == 3
        assert seen[-1].count("NEW_FACT_19") == 1
    finally:
        release.set()
        await app.close()
