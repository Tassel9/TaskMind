"""A terminal Trace is replayable even when the subsequent turn never commits."""

import json

import pytest

from app.agent.events import AgentEvent, AgentEventType
from app.agent.result import AgentResult, AgentStopReason
from app.conversation.store import SQLiteConversationStore
from app.models.types import Message, ToolCall
from app.trace import SQLiteTraceEventHandler, SQLiteTraceStore


def pair(n):
    return (Message(role="user", content=f"q{n}"),
            Message(role="assistant", content=f"a{n}", reasoning="test"))


def terminal(base, run, *, status=AgentEventType.AGENT_COMPLETED):
    tail = pair(run)
    return AgentEvent(
        conversation_id=base.conversation_id, run_id=run, type=status,
        result=AgentResult(
            run_id=run, final_message=tail[-1], messages=base.messages + tail,
            stop_reason=AgentStopReason.FINAL_ANSWER,
        ),
    )


@pytest.fixture
async def stores(tmp_path):
    path = tmp_path / "history.db"
    trace, chats = SQLiteTraceStore(path), SQLiteConversationStore(path)
    await trace.initialize()
    await chats.initialize()
    return trace, chats


async def counts(trace):
    async with trace._connect() as db:
        return tuple((await db.execute_fetchall(
            "SELECT (SELECT count(*) FROM trace_prefixes),"
            "(SELECT count(*) FROM trace_archive)"
        ))[0])


async def test_interleaved_generations_and_cleanup(stores):
    trace, chats = stores
    cid = (await chats.create(messages=pair(0))).id
    base = await chats.snapshot(cid)
    old = terminal(base, "old")
    await trace.record_event(old)  # Inline legacy row.
    first = terminal(base, "a")
    await SQLiteTraceEventHandler(trace, base=base).emit(first)
    await trace.record_event(first, base=base)
    assert await counts(trace) == (1, 0)
    assert (await trace.load_events("a", include_history=False))[0].result.messages == (
        pair("a")
    )
    assert await trace.load_events("a") == (first,)
    await chats.create(messages=pair("other"))
    await chats.replace_messages(cid, first.result.messages, base=base)
    base = await chats.snapshot(cid)
    second = terminal(base, "b", status=AgentEventType.AGENT_FAILED)
    await trace.record_event(second, base=base)
    # Failed writeback / clear and a fresh generation of the same length.
    await chats.replace_messages(cid, pair(2) + pair(3))
    assert await counts(trace) == (2, 4)
    base = await chats.snapshot(cid)
    third = terminal(base, "c")
    await trace.record_event(third, base=base)
    await chats.delete(cid)
    assert await counts(trace) == (3, 8)
    reopened = SQLiteTraceStore(trace.database_path)
    await reopened.initialize()
    for event in [old, first, second, third]:
        assert await reopened.load_events(event.run_id) == (event,)
    await trace.delete("b")
    assert await counts(trace) == (2, 6)
    assert await trace.load_events("a") == (first,)
    await trace.delete_for_conversation(cid)
    assert await counts(trace) == (0, 0)


@pytest.mark.parametrize("case", ["rewrite", "different-db", "redaction", "changed"])
async def test_fallback_is_complete_and_public(stores, case, tmp_path):
    trace, chats = stores
    original = pair(0)
    if case == "redaction":
        call = ToolCall(id="id", name="mcp__x", arguments={"body": "private"})
        original += (
            Message(role="assistant", tool_calls=(call,)),
            Message(role="tool", tool_call_id="id", content="private"),
        )
    cid = (await chats.create(messages=original)).id
    base = await chats.snapshot(cid)
    event = terminal(base, "run")
    if case == "rewrite":
        await chats.replace_messages(cid, pair("different"))
    if case == "different-db":
        trace = SQLiteTraceStore(tmp_path / "other.sqlite")
        await trace.initialize()
    if case == "changed":
        event = event.model_copy(update={"result": event.result.model_copy(
            update={"messages": pair("changed") + pair("run")},
        )})
    await trace.record_event(event, base=base)
    assert await counts(trace) == (0, 0)
    assert await trace.load_events("run") == (event,)
    (payload,) = await trace.load_event_payloads_for_conversation(cid)
    assert "private" not in payload
    assert len(json.loads(payload)["result"]["messages"]) == len(original) + 2


async def test_read_only_pre_upgrade_snapshot(stores):
    from app.harness.mining import _Traces

    trace, chats = stores
    base = await chats.snapshot((await chats.create(messages=pair(0))).id)
    event = terminal(base, "old")
    await trace.record_event(event)
    async with trace._connect() as db:
        await db.execute("DROP TABLE trace_prefixes")
        await db.execute("PRAGMA query_only=ON")
        await db.execute("BEGIN")
        assert await _Traces(db).load_events("old") == (event,)
        assert db.in_transaction


async def test_tool_history_retains_arguments_and_nulls_across_clear(stores):
    trace, chats = stores
    calls = (
        ToolCall(id="c", name="lookup", arguments={"q": "汉字\\n🛠", "v": [None, 1]}),
        ToolCall(id="d", name="lookup", arguments='{"raw":true}'),
    )
    rows = (
        Message(role="user", content="test"),
        Message(role="assistant", tool_calls=calls),
        Message(role="tool", tool_call_id="c", content="output"),
        Message(role="tool", tool_call_id="d", content=None),
    )
    cid = (await chats.create(messages=rows)).id
    base = await chats.snapshot(cid)
    event = terminal(base, "tool")
    await trace.record_event(event, base=base)
    assert await counts(trace) == (1, 0)
    assert await trace.load_events("tool") == (event,)
    await chats.replace_messages(cid, ())
    assert await trace.load_events("tool") == (event,)
