"""Append and display contracts use separate views of one transcript."""

import json
from types import SimpleNamespace

import pytest

from app.agent.events import AgentEvent, AgentEventType
from app.agent.result import AgentResult, AgentStopReason
from app.conversation.store import ConversationChanged, SQLiteConversationStore
from app.models.types import Message, ToolCall
from app.server.rpc.connection import RpcConnection
from app.server.rpc.dispatcher import RpcDispatcher
from app.server.rpc.hub import RpcBroadcastEventHandler, RpcHub
from app.server.rpc.methods.conversations import conversation_get, register
from app.server.rpc.protocol import INVALID_STATE, JsonRpcError, RpcErrorCode


def pair(n):
    return (
        Message(role="user", content=f"ask {n}"),
        Message(role="assistant", content=f"answer {n}"),
    )


@pytest.fixture
async def store(tmp_path):
    chats = SQLiteConversationStore(tmp_path / "chats.sqlite")
    await chats.initialize()
    return chats


async def ids(store, cid):
    async with store._connect() as db:
        rows = await db.execute_fetchall(
            "SELECT id FROM messages WHERE conversation_id=? ORDER BY sequence",
            (cid,),
        )
    return [row[0] for row in rows]


async def test_append_preserves_rows_rewrite_fences_same_length_race(store):
    cid = (await store.create(messages=pair(0))).id
    old = await ids(store, cid)
    base = await store.snapshot(cid)
    await store.replace_messages(cid, base.messages + pair(1), base=base)
    assert (await ids(store, cid))[:2] == old
    previous = await store.snapshot(cid)
    other = SQLiteConversationStore(store.database_path)
    await other.replace_messages(cid, pair(2) + pair(1), base=previous)
    assert not set(old).intersection(await ids(store, cid))
    with pytest.raises(ConversationChanged):
        await store.replace_messages(cid, previous.messages + pair(3), base=previous)
    assert await store.load_messages(cid) == pair(2) + pair(1)


async def test_failed_receipt_rolls_back_append_and_inbox(store):
    cid = (await store.create(messages=pair(0))).id
    receipt = dict(owner="a", input_id="q", result_id="r", task_id="t",
                   influenced=1, visible=1)
    await store.replace_messages(cid, pair(0), preference_turn=receipt)
    base = await store.snapshot(cid)
    async with store._connect() as db:
        await db.execute(
            "INSERT INTO conversation_inbox "
            "(conversation_id,item_id,digest,payload,steering,position) "
            "VALUES (?, 'item', X'00', 'pending', 0, 1)", (cid,),
        )
        await db.commit()
    from app.memory.preferences.service import DuplicateInput

    with pytest.raises(DuplicateInput):
        await store.replace_messages(
            cid, base.messages + pair(1), base=base, input_ids=("item",),
            preference_turn={**receipt, "lineage": b"duplicate"},
        )
    assert await store.snapshot(cid) == base
    async with store._connect() as db:
        assert (await (await db.execute(
            "SELECT payload FROM conversation_inbox"
        )).fetchone())[0] == "pending"
    *_, feedback = await store.display_page(cid, size=2, owner="a")
    assert feedback["result_id"] == "r"
    await store.replace_messages(cid, base.messages + pair(1), base=base,
                                 input_ids=("item",))
    assert await store.pending_inputs(cid) == []
    assert (await store.display_page(cid, size=2, owner="a"))[-1] is None


async def test_visible_cursor_across_tools_and_stale_page(store):
    ctx = SimpleNamespace(application=SimpleNamespace(conversation_store=store))
    call = ToolCall(id="c", name="lookup")
    hidden = (
        Message(role="assistant", content="hidden", tool_calls=(call,)),
        Message(role="tool", tool_call_id="c", content="raw"),
    )
    rows = tuple(m for i in range(40) for m in pair(i))
    raw = (Message(role="system", content="policy"), *rows[:-1], *hidden, rows[-1])
    cid = (await store.create(messages=raw)).id
    query = {"conversation_id": cid, "page_size": 64}
    data = await conversation_get(query, ctx)
    assert data["conversation"].message_count == len(raw)
    assert data["messages"] == rows[-64:]
    assert data["page"]["sequences"][-1] == len(raw) - 1
    older = {**query, "before": data["page"]["before"],
             "revision": data["page"]["revision"]}
    previous = await conversation_get(older, ctx)
    assert previous["page"]["before"] is None
    assert previous["messages"] + data["messages"] == rows
    assert (await conversation_get({"conversation_id": cid}, ctx))["messages"] == raw
    await store.replace_messages(cid, raw)
    with pytest.raises(JsonRpcError) as exc:
        await conversation_get(older, ctx)
    assert exc.value.code == INVALID_STATE


async def test_profile_continuation_and_odd_user_boundary(store):
    q = Message(role="user", name="taskmind_profile_0", content="draft")
    a = Message(role="assistant", content="text", reasoning="internal")
    cid = (await store.create(messages=(q, a, a, a, *pair(1)))).id
    _, tail, cursor, _ = await store.display_page(cid, size=3)
    assert tail == pair(1)
    _, mid, earlier, _ = await store.display_page(
        cid, size=2, before=cursor["before"], revision=cursor["revision"],
    )
    assert earlier["initial_profile"] == q.name
    assert len(mid) == 2 and all(m.reasoning is None for m in mid)
    assert (await store.load_messages(cid))[1].reasoning == "internal"


@pytest.mark.parametrize("params", [
    {"page_size": True}, {"page_size": 129}, {"page_size": 0},
    {"before": 1}, {"page_size": 64, "before": 2},
    {"page_size": 64, "before": -1, "revision": "1"},
    {"page_size": 64, "before": 1, "revision": 1},
])
async def test_page_params(store, params):
    ctx = SimpleNamespace(application=SimpleNamespace(conversation_store=store))
    with pytest.raises(JsonRpcError) as exc:
        await conversation_get({"conversation_id": "missing", **params}, ctx)
    assert exc.value.code == RpcErrorCode.INVALID_PARAMS


async def test_compact_connection_never_mutates_legacy_or_internal_results():
    hub, dispatcher = RpcHub(), RpcDispatcher()
    register(dispatcher)
    frames = [[], []]
    clients = []
    for log in frames:
        async def capture(text, target=log):
            target.append(json.loads(text))

        conn = RpcConnection(SimpleNamespace(send_text=capture), dispatcher, None, hub)
        await hub.register(conn)
        clients.append(conn)
    await clients[0]._handle_message(json.dumps({
        "jsonrpc": "2.0", "method": "client.compactResults", "params": {},
    }))
    result = AgentResult(
        run_id="run", final_message=pair(1)[1], messages=pair(1),
        stop_reason=AgentStopReason.FINAL_ANSWER,
    )
    event = AgentEvent(
        type=AgentEventType.AGENT_COMPLETED, result=result, run_id="run",
    )
    await RpcBroadcastEventHandler(hub).emit(event)
    for i, client in enumerate(clients):
        await client.send_response(1, {"result": result})
        notice, status, response = frames[i]
        assert status["params"]["status"] == "completed"
        for wire in (notice["params"]["result"], response["result"]["result"]):
            assert ("messages" in wire) == bool(i)
            assert wire["final_message"]["content"] == "answer 1"
    assert event.result.messages == result.messages == pair(1)


async def test_snapshot_batch_preserves_order_fields_and_independent_values(store):
    empty = (await store.create()).id
    assert (await store.snapshot(empty)).messages == ()
    with pytest.raises(KeyError):
        await store.snapshot("unknown")
    calls = (
        ToolCall(id="a", name="lookup", arguments={"data": [1, False, None, "中文"]}),
        ToolCall(id="b", name="raw", arguments='{"literal":"\\n"}'),
    )
    rows = (
        Message(role="system", content="rules"),
        *(m for i in range(1000) for m in pair(i)),
        Message(role="user", content='引号"、换行\n、空字符\x00和🧪'),
        Message(role="assistant", tool_calls=calls, reasoning="reason"),
        Message(role="tool", name="lookup", tool_call_id="a", content=None),
        Message(role="tool", tool_call_id="b", content=""),
        Message(role="assistant", name="source", content="done"),
    )
    cid = (await store.create(messages=rows)).id
    await store.create(messages=pair("another"))
    state = await store.snapshot(cid)
    assert state.messages == rows
    assert state.revision == str((await ids(store, cid))[-1])
    state.messages[-4].tool_calls[0].arguments["data"].append(2)
    assert (await store.load_with_reply(cid))[0] == rows
    assert (await store.snapshot(empty)).messages == ()


async def test_snapshot_batch_still_validates_nested_tool_calls(store):
    from pydantic import ValidationError

    cid = (await store.create(messages=pair(1))).id
    async with store._connect() as db:
        await db.execute(
            "UPDATE messages SET tool_calls_json=? WHERE conversation_id=?",
            ('[{"name":"missing-id"}]', cid),
        )
        await db.commit()
    with pytest.raises(ValidationError):
        await store.snapshot(cid)
