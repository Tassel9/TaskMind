"""D06: one authenticated delivery per partition and input, even across chats."""

import asyncio
import json
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.conversation.store import SQLiteConversationStore
from app.memory.preferences.service import DuplicateInput, PreferenceTurn
from app.server.rpc import INVALID_STATE, JsonRpcError
from app.server.rpc.methods import conversations as rpc
from tests.offline.agent.test_agent_runtime import model_response
from tests.offline.memory.test_preference_turn import (
    chat,  # noqa: F401
)


@pytest.fixture
async def delivery(chat):  # noqa: F811
    ctx, send, adapter = chat
    store = ctx.application.preference_store
    store.v5 = True
    return ctx, send, adapter, store


def params(parent, uid):
    return {
        "conversation_id": parent["conversation_id"],
        "reply_to_result_id": parent["preference_result_id"],
        "content": "改用短句",
        "input_id": uid,
    }


def correction():
    return dict(
        kind="correct", quote="改用短句", scope="简报", field="句式", value="短句"
    )


def track_gate(monkeypatch):
    entered = asyncio.Event()
    original = rpc._one_delivery

    def observed(turn):
        entered.set()
        return original(turn)

    monkeypatch.setattr(rpc, "_one_delivery", observed)
    return entered


async def test_same_input_two_chats_only_one_dispatch_and_one_vote(
    delivery, monkeypatch
):
    ctx, send, adapter, store = delivery
    winner = await send("帮我写段简报", "初稿")
    other = await send("写一份活动简报", "另一份初稿")
    chats = ctx.application.conversation_store
    original = await chats.load_messages(other["conversation_id"])
    uid = uuid4()
    started, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def answer(request):
        if request.messages[0].name == "taskmind_preference_analysis":
            calls.append("analysis")
            return model_response(content=json.dumps(correction()))
        calls.append("answer")
        started.set()
        await asyncio.wait_for(finish.wait(), 5)
        return model_response(content="短句。")

    monkeypatch.setattr(adapter, "complete", answer)
    first = asyncio.create_task(rpc.conversation_send(params(winner, uid.hex), ctx))
    await asyncio.wait_for(started.wait(), 5)
    waiting = track_gate(monkeypatch)
    second = asyncio.create_task(rpc.conversation_send(params(other, str(uid)), ctx))
    await asyncio.wait_for(waiting.wait(), 5)
    assert not second.done() and len(rpc._deliveries) == 1
    finish.set()
    result, duplicate = await asyncio.gather(first, second, return_exceptions=True)
    assert result["preference_decision"]["event"] == "correct"
    assert isinstance(duplicate, JsonRpcError) and duplicate.code == INVALID_STATE
    assert calls == ["analysis", "answer"]
    assert (await store.snapshot())["items"][0]["support"] == 1
    receipt = await chats.preference_turn(
        other["conversation_id"], store.partition, input_id=uid.hex
    )
    assert receipt["conversation_id"] == winner["conversation_id"]
    assert await chats.load_messages(other["conversation_id"]) == original
    assert not rpc._deliveries


async def test_failed_save_can_retry_main_answer_without_second_vote(
    delivery, monkeypatch
):
    ctx, send, adapter, store = delivery
    chats = ctx.application.conversation_store
    parent = await send("写一份简报", "初稿")
    uid = uuid4().hex

    async def fail(*args, **kwargs):
        raise TimeoutError("synthetic failure before receipt persistence")

    with monkeypatch.context() as patch:
        patch.setattr(chats, "replace_messages", fail)
        adapter.responses.extend(
            [
                model_response(content=json.dumps(correction())),
                model_response(content="未保存"),
            ]
        )
        with pytest.raises(TimeoutError):
            await rpc.conversation_send(params(parent, uid), ctx)
    assert not rpc._deliveries
    assert await store.has_input(uid)
    before = await store.snapshot()
    assert before["items"][0]["support"] == 1
    assert not await chats.preference_turn(
        parent["conversation_id"], store.partition, input_id=uid
    )
    adapter.responses.append(model_response(content="已保存"))
    result = await rpc.conversation_send(params(parent, uid), ctx)
    assert result["content"] == "已保存" and result["preference_result_id"]
    assert (
        not result["preference_decision"]["event"] and await store.snapshot() == before
    )
    assert not rpc._deliveries


async def test_waiting_session_change_cancels_before_dispatch(delivery, monkeypatch):
    ctx, send, adapter, store = delivery
    row = await send("写一份简报", "初稿")
    uid = uuid4().hex
    held = PreferenceTurn(
        ctx.application.preferences, row["conversation_id"], uid, None, lambda: True
    )
    async with rpc._one_delivery(held):
        waiting = track_gate(monkeypatch)
        pending = asyncio.create_task(rpc.conversation_send(params(row, uid), ctx))
        await asyncio.wait_for(waiting.wait(), 5)
        ctx.connection.desktop_session = "replaced"
    with pytest.raises(JsonRpcError) as error:
        await pending
    assert error.value.code == INVALID_STATE
    assert len(adapter.requests) == 1 and not await store.has_input(uid)
    assert not rpc._deliveries


async def test_unrelated_inputs_and_partitions_never_queue_and_cancellation_releases():
    def turn(owner, uid):
        return PreferenceTurn(
            SimpleNamespace(store=SimpleNamespace(partition=owner)),
            "cid",
            uid,
            None,
            lambda: True,
        )

    reached = asyncio.Event()
    release = asyncio.Event()

    async def holder():
        async with rpc._one_delivery(turn("first", "id")):
            reached.set()
            await release.wait()

    async def visit(owner, uid):
        async with rpc._one_delivery(turn(owner, uid)):
            return True

    task = asyncio.create_task(holder())
    await asyncio.wait_for(reached.wait(), 2)
    assert await asyncio.wait_for(visit("first", "different"), 2)
    assert await asyncio.wait_for(visit("other", "id"), 2)
    waiting = asyncio.create_task(visit("first", "id"))
    await asyncio.sleep(0)
    assert not waiting.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.wait_for(waiting, 2)
    assert not rpc._deliveries


async def test_gate_requires_valid_desktop_input_and_opt_in(delivery, monkeypatch):
    ctx, send, _, store = delivery
    entered = track_gate(monkeypatch)
    store.v5 = False
    await send("写一份简报", "答复")
    store.v5 = True
    await send("写一份简报", "答复", skip=True)
    with pytest.raises(JsonRpcError):
        await send("写一份简报", "答复", uid="invalid-uuid")
    ctx.connection.desktop_session = None
    await send("写一份简报", "答复")
    assert not entered.is_set() and not rpc._deliveries


async def test_sqlite_duplicate_rolls_back_losing_chat_and_preserves_other_errors(
    delivery,
):
    ctx, send, _, store = delivery
    chats = ctx.application.conversation_store
    first = await send("写简报", "初稿")
    other = await send("写邀请", "邀请稿")
    cid = other["conversation_id"]
    target = await chats.preference_turn(first["conversation_id"], store.partition)
    visible = await chats.preference_turn(cid, store.partition)
    original = await chats.load_messages(cid)
    independent = SQLiteConversationStore(chats.database_path)
    protected = store.seal_lineage({"result": "other"})
    attempt = {**target, "result_id": "other", "lineage": protected}
    with pytest.raises(DuplicateInput):
        await independent.replace_messages(cid, (), preference_turn=attempt)
    assert await chats.load_messages(cid) == original
    assert await chats.preference_turn(cid, store.partition) == visible
    assert not await chats.preference_lineage(store.partition, "other")
    # A distinct input that collides on a different constraint must surface.
    different = {**attempt, "input_id": uuid4().hex, "result_id": target["result_id"]}
    with pytest.raises(sqlite3.IntegrityError):
        await independent.replace_messages(cid, (), preference_turn=different)
    assert await chats.load_messages(cid) == original
    assert await chats.preference_turn(cid, store.partition) == visible
