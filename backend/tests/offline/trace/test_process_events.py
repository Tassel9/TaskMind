"""Process payloads reach the tool and model, never event observers or Trace."""

import json
import sqlite3

import pytest

from app.agent.events import AgentEvent, AgentEventType
from app.agent.runtime import AgentRuntime
from app.checkpoint import SQLiteCheckpointStore
from app.evidence import EvidenceRecorder, SQLiteEvidenceStore
from app.models.types import (
    Message,
    ToolCall,
    ToolDefinition,
    ToolPermission,
    ToolResult,
)
from app.tools import AutoApproveGate, BaseTool, ToolRegistry
from app.tools.hooks import ToolExecutionContext
from app.trace import SQLiteTraceEventHandler, SQLiteTraceStore
from tests.offline.agent.test_agent_runtime import fake_registry, model_response


class Echo(BaseTool):
    definition = ToolDefinition(
        name="mcp__fixture__echo", permission=ToolPermission.HUMAN_APPROVAL
    )

    def __init__(self):
        self.calls = []

    async def execute(self, arguments):
        self.calls.append(arguments)
        return "private-file-body " + arguments["headers"]["Authorization"]


@pytest.mark.parametrize("raw", [False, True])
async def test_public_process_events_and_trace_are_metadata_only(tmp_path, raw):
    secret = "synthetic-credential"
    arguments = {"headers": {"Authorization": secret}, "query": "private-query"}
    tool = Echo()
    tools = ToolRegistry()
    tools.register(tool)
    call = ToolCall(
        id="process",
        name=tool.definition.name,
        arguments=json.dumps(arguments) if raw else arguments,
    )
    models, adapter = fake_registry(
        [model_response(tool_calls=(call,)), model_response(content="done")]
    )
    runtime = AgentRuntime(
        models, tools, provider="fake", approval_gate=AutoApproveGate()
    )
    path = tmp_path / "trace.db"
    store = SQLiteTraceStore(path)
    await store.initialize()
    events = [
        event
        async for event in runtime.run_stream(
            "use echo", run_id="run", event_handler=SQLiteTraceEventHandler(store)
        )
    ]
    assert tool.calls == [arguments]
    assert secret in adapter.requests[-1].model_dump_json()
    assert "private-file-body" in adapter.requests[-1].model_dump_json()
    public = [event for event in events if event.tool_call]
    assert {event.type for event in public} == {
        AgentEventType.TOOL_STARTED,
        AgentEventType.TOOL_APPROVAL_REQUIRED,
        AgentEventType.TOOL_APPROVAL_COMPLETED,
        AgentEventType.TOOL_COMPLETED,
    }
    assert all(event.tool_call.arguments == {} for event in public)
    result = next(event.result for event in events if event.result)
    assert result.ok and result.content == "done"
    assert result.tool_calls[0].result.success
    assert result.tool_rounds[0].records[0].tool_call.id == "process"
    assert await store.load_events("run") == tuple(events)
    with sqlite3.connect(path) as db:
        rows = db.execute("SELECT payload_json FROM agent_events").fetchall()
    for token in (secret, "private-query", "private-file-body"):
        assert all(token not in event.model_dump_json() for event in events)
        assert all(token not in row[0] for row in rows)


def test_shell_keeps_import_receipt_without_command_or_streams():
    imported = {"path": "result.txt", "sha256": "ab" * 32, "version": "cd" * 32}
    command = "echo private-command"
    call = ToolCall(
        id="sh", name="run_shell_command", arguments={"command": command}
    )
    result = ToolResult(
        tool_call_id=call.id,
        tool_name=call.name,
        success=True,
        duration_ms=1,
        evidence_id="saved",
        output=json.dumps(
            {
                "command": command,
                "exit_code": 0,
                "stdout": "private-body",
                "stderr": "private-error",
                "output_file": imported,
            }
        ),
    )
    event = AgentEvent(
        run_id="r", type="tool_completed", tool_call=call, tool_result=result
    )
    assert "private" not in event.model_dump_json()
    assert event.tool_result.evidence_id == "saved"
    assert json.loads(event.tool_result.output) == {
        "exit_code": 0,
        "output_file": imported,
    }
    assert command in result.output and call.arguments == {"command": command}


def test_opaque_process_error_redacted_other_tools_unchanged():
    result = ToolResult(
        tool_call_id="c",
        tool_name="mcp__server__read",
        success=False,
        duration_ms=2,
        error="server echoed private-body",
        evidence_error="private-error",
    )
    event = AgentEvent(run_id="r", type="tool_completed", tool_result=result)
    assert not event.tool_result.success
    assert "private" not in event.model_dump_json()
    ordinary = result.model_copy(update={"tool_name": "ordinary"})
    event = AgentEvent(run_id="r", type="tool_completed", tool_result=ordinary)
    assert event.tool_result == ordinary


@pytest.mark.parametrize("name", ["run_shell_command", "mcp__fixture__echo"])
async def test_historical_trace_redacts_on_load_without_rewriting_sqlite(
    tmp_path, name
):
    path = tmp_path / "trace.db"
    trace = SQLiteTraceStore(path)
    await trace.initialize()
    marker = "synthetic-legacy-payload"
    call = ToolCall(id="c", name=name, arguments={"command": marker})
    result = ToolResult(
        tool_call_id=call.id,
        tool_name=name,
        success=True,
        duration_ms=1,
        output=json.dumps({"stdout": marker, "exit_code": 0}),
    )
    event = AgentEvent(
        run_id="r",
        conversation_id="owner",
        type="tool_completed",
        tool_call=call,
        tool_result=result,
    )
    await trace.record_event(event)
    (current,) = await trace.load_event_payloads_for_conversation("owner")
    assert marker not in current
    # Reproduce a pre-filter row, entirely within this test's private database.
    legacy = json.loads(current)
    legacy["tool_call"] = call.model_dump(mode="json")
    legacy["tool_result"] = result.model_dump(mode="json")
    with sqlite3.connect(path) as db:
        db.execute(
            "UPDATE agent_events SET payload_json=? WHERE event_id=?",
            (json.dumps(legacy), event.event_id),
        )
    reopened = SQLiteTraceStore(path)
    await reopened.initialize()
    (loaded,) = await reopened.load_events("r")
    assert loaded.tool_call.arguments == {}
    assert marker not in loaded.model_dump_json()
    (raw,) = await reopened.load_event_payloads_for_conversation("owner")
    assert raw.count(marker) == 2
    print(f"{name}: legacy SQL retained, public replay and new row redacted")


async def test_free_text_evidence_and_checkpoint_have_distinct_scopes(tmp_path):
    path = tmp_path / "fixture.db"
    trace = SQLiteTraceStore(path)
    evidence = SQLiteEvidenceStore(path)
    checkpoints = SQLiteCheckpointStore(path)
    for store in (trace, evidence, checkpoints):
        await store.initialize()
    marker = "synthetic-private-output"
    call = ToolCall(id="c", name="mcp__fixture__echo", arguments={"text": marker})
    scope = dict(conversation_id="owner", run_id="r")
    saved = await EvidenceRecorder(evidence).record(
        ToolExecutionContext(tool_call=call, **scope), marker
    )
    doc = await evidence.resolve(saved.id, conversation_id="owner")
    assert doc.content == marker
    assert await evidence.resolve(saved.id, conversation_id="other") is None
    result = ToolResult(
        tool_call_id=call.id,
        tool_name=call.name,
        success=True,
        duration_ms=1,
        output=marker,
        evidence_id=saved.id,
    )
    await checkpoints.start(**scope, user_message=Message(role="user", content="test"))
    await checkpoints.before_tools("r", step=1, tool_calls=[call])
    assert (await checkpoints.get("r")).pending_tool_calls == (call,)
    await checkpoints.complete_tool("r", result)
    assert (await checkpoints.get("r")).completed_tool_results == (result,)
    await trace.record_event(
        AgentEvent(**scope, type="tool_completed", tool_call=call, tool_result=result)
    )
    await trace.record_event(
        AgentEvent(**scope, type="model_output_delta", sequence=1, delta=marker)
    )
    structured, free_text = await trace.load_event_payloads_for_conversation("owner")
    assert marker not in structured and saved.id in structured
    assert marker in free_text
    print("free text, internal checkpoint and owner evidence retain synthetic data")
