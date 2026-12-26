"""Reproduction cases for shared call limits, accounting and cancellation."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from app.agent.budget import RunBudgetConfig
from app.agent.events import AgentEvent, InMemoryEventHandler
from app.agent.result import AgentStopReason
from app.agent.runtime import AgentRuntime
from app.checkpoint import SQLiteCheckpointStore
from app.context import (
    ContextBudgetPolicy,
    ContextManager,
    ConversationReducer,
    ModelCapabilityRegistry,
)
from app.models.types import (
    Message,
    MessageRole,
    ModelUsage,
    ToolCall,
    ToolDefinition,
    add_model_usage,
)
from app.run import RunManager, RunStatus, SQLiteRunStore
from app.tools.base import BaseTool
from app.tools.registry import ToolRegistry
from app.trace import summarize_run_usage
from tests.offline.agent.test_agent_runtime import (
    CountingFixedSummarizer,
    DeterministicTokenEstimator,
)
from tests.offline.run.test_run_manager import (
    BlockingTool,
    CountingTool,
    fake_registry,
    model_response,
)

MAIN = ModelUsage(input_tokens=200, output_tokens=40, total_tokens=240, model_calls=1)
SUMMARY = ModelUsage(input_tokens=80, output_tokens=30, total_tokens=110, model_calls=1)
DELEGATE = ToolCall(id="delegate", name="delegate", arguments={})
COUNT = ToolCall(id="count", name="count", arguments={"value": 1})


class Delegate(BaseTool):
    definition = ToolDefinition(
        name="delegate",
        description="delegate",
        parameters={"type": "object", "properties": {}},
    )

    def __init__(self, action):
        self.action = action

    async def execute(self, arguments):
        return await self.action()


def runtime(responses, *tools, store=None, calls=15, **kwargs):
    registry, adapter = fake_registry(responses)
    catalog = ToolRegistry()
    for tool in tools:
        catalog.register(tool)
    return AgentRuntime(
        registry,
        catalog,
        provider="fake",
        checkpoint_store=store,
        run_budget_config=RunBudgetConfig(
            _env_file=None,
            enabled=True,
            warning_model_calls=None,
            finalization_model_calls=None,
            hard_model_calls=calls,
        ),
        **kwargs,
    ), adapter


def requests(store):
    with sqlite3.connect(store.database_path) as db:
        return db.execute(
            """SELECT root_run_id, owner_run_id, caller_run_id, kind, chargeable_tokens
               FROM model_requests ORDER BY rowid"""
        ).fetchall()


@pytest.mark.parametrize("limit, admitted", [(2, 0), (3, 1), (4, 2)])
async def test_siblings_share_parent_limit_and_keep_reporting_turn(
    tmp_path, limit, admitted
):
    store = SQLiteCheckpointStore(tmp_path / "runtime.db")
    await store.initialize()
    children = [
        runtime([model_response(content="excerpt", usage=MAIN)]) for _ in range(3)
    ]
    outcomes = []

    async def delegate():
        outcomes.extend(
            await asyncio.gather(
                *(
                    child.run("excerpt", run_id=f"child-{i}")
                    for i, (child, _) in enumerate(children)
                )
            )
        )
        return "done"

    parent, adapter = runtime(
        [
            model_response(tool_calls=(DELEGATE,), usage=MAIN),
            model_response(content="done", usage=MAIN),
        ],
        Delegate(delegate),
        store=store,
        calls=limit,
    )
    result = await parent.run("parent", run_id="parent")
    assert result.ok and len(adapter.requests) == 2
    assert result.usage.total_tokens == 480
    assert sum(len(a.requests) for _, a in children) == admitted
    assert (
        sum(child.stop_reason is AgentStopReason.RUN_BUDGET for child in outcomes)
        == len(children) - admitted
    )
    rows = requests(store)
    for child in outcomes:
        if not child.ok:
            assert "parent_reserve" in child.error.message
    assert len(rows) == limit
    assert all(row[:2] == ("parent", "parent") for row in rows)
    assert all(row[3:] == ("main", 240) for row in rows)


async def test_unrelated_roots_keep_independent_limits():
    agent, adapter = runtime(
        [
            model_response(content="a", usage=MAIN),
            model_response(content="b", usage=MAIN),
        ],
        calls=1,
    )
    results = await asyncio.gather(agent.run("a"), agent.run("b"))
    assert all(result.ok for result in results)
    assert len(adapter.requests) == 2


async def test_closing_stream_with_full_queue_joins_producer():
    agent, adapter = runtime([])
    full = asyncio.Event()
    exited = asyncio.Event()

    async def stream_pieces(request, *, on_text_delta, **kwargs):
        try:
            for i in range(150):
                if i == 99:
                    full.set()
                await on_text_delta("piece")
        finally:
            exited.set()

    adapter.complete_stream = stream_pieces
    stream = agent.run_stream("stream")
    await anext(stream)
    await asyncio.wait_for(full.wait(), timeout=5)
    closer = asyncio.create_task(stream.aclose())
    done, pending = await asyncio.wait({closer}, timeout=2)
    if pending:
        closer.cancel()
        await asyncio.gather(closer, return_exceptions=True)
        pytest.fail("producer waited for queue capacity after consumer closed")
    await done.pop()
    assert exited.is_set()


async def test_cancel_waiting_delegator_stops_both_loops(tmp_path):
    store = SQLiteCheckpointStore(tmp_path / "runtime.db")
    await store.initialize()
    runs = SQLiteRunStore(store.database_path)
    await runs.initialize()
    blocker = BlockingTool()
    child, _ = runtime(
        [
            model_response(
                tool_calls=(ToolCall(id="b", name="blocking_tool", arguments={}),),
                usage=MAIN,
            )
        ],
        blocker,
        store=store,
    )
    manager = RunManager(runs, store, child)
    child_ids = []

    async def delegate():
        run_id, _ = await manager.start("child")
        child_ids.append(run_id)
        await manager.wait(run_id)
        return "late"

    count = CountingTool()
    parent, adapter = runtime(
        [
            model_response(tool_calls=(DELEGATE, COUNT), usage=MAIN),
            model_response(content="late", usage=MAIN),
        ],
        Delegate(delegate),
        count,
        store=store,
    )
    owner = RunManager(runs, store, parent)
    run_id, _ = await owner.start("parent")
    await asyncio.wait_for(blocker.started.wait(), timeout=5)
    assert (await asyncio.wait_for(owner.cancel(run_id), timeout=5)).status is (
        RunStatus.CANCELLED
    )
    assert (await manager.get_run(child_ids[0])).status is RunStatus.CANCELLED
    assert blocker.cancelled
    assert count.executions == 0 and len(adapter.requests) == 1
    assert [row[2] for row in requests(store)] == [run_id, child_ids[0]]


async def test_recovery_honors_provider_attempt_without_receipt(tmp_path):
    store = SQLiteCheckpointStore(tmp_path / "runtime.db")
    await store.initialize()
    agent, adapter = runtime([], store=store, calls=1)
    started = asyncio.Event()

    async def block(request):
        started.set()
        await asyncio.Event().wait()

    adapter.complete = block
    running = asyncio.create_task(agent.run("start", run_id="failed-attempt"))
    await asyncio.wait_for(started.wait(), timeout=5)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert requests(store) == [
        ("failed-attempt", "failed-attempt", "failed-attempt", "main", None)
    ]
    recovered_store = SQLiteCheckpointStore(store.database_path)
    await recovered_store.initialize()
    replay, replay_adapter = runtime(
        [model_response(content="must not run")], store=recovered_store, calls=1
    )
    events = InMemoryEventHandler()
    result = await replay.run(
        "start",
        run_id="recover",
        recovery_run_id="failed-attempt",
        event_handler=events,
    )
    assert result.stop_reason is AgentStopReason.RUN_BUDGET
    assert not replay_adapter.requests
    assert summarize_run_usage(events.events).run_budget_unknown_requests == 1


async def test_cancelled_late_response_charged_to_old_run_without_new_tools(tmp_path):
    store = SQLiteCheckpointStore(tmp_path / "runtime.db")
    await store.initialize()
    runs = SQLiteRunStore(store.database_path)
    await runs.initialize()
    count = CountingTool()
    agent, adapter = runtime([], count, store=store)
    started = asyncio.Event()
    stopping = asyncio.Event()
    release = asyncio.Event()

    async def slow(request):
        if started.is_set():
            return model_response(content="new", usage=SUMMARY)
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Simulate an adapter that receives a real bill after cancellation.
            stopping.set()
            await release.wait()
            return model_response(tool_calls=(COUNT,), usage=MAIN)

    adapter.complete = slow
    manager = RunManager(runs, store, agent)
    old, _ = await manager.start("a", conversation_id="same")
    await asyncio.wait_for(started.wait(), timeout=5)
    cancelled = asyncio.create_task(manager.cancel(old))
    await asyncio.wait_for(stopping.wait(), timeout=5)
    try:
        new, _ = await manager.start("b", conversation_id="same")
        assert (await manager.wait(new)).status is RunStatus.COMPLETED
    finally:
        release.set()
    assert (await asyncio.wait_for(cancelled, timeout=5)).status is RunStatus.CANCELLED
    assert manager.result(old) is None
    assert manager.result(new).final_message.content == "new"
    assert not count.executions
    assert requests(store) == [
        (old, old, old, "main", 240),
        (new, new, new, "main", 110),
    ]
    old_bill = await store.model_requests.snapshot_for_trace(old)
    assert (old_bill.calls, old_bill.tokens, old_bill.unknown) == (1, 240, 0)
    await store.delete_for_conversation("same")
    assert requests(store) == []


async def test_cancel_during_settlement_retains_confirmed_bill_on_resume(
    tmp_path, monkeypatch
):
    store = SQLiteCheckpointStore(tmp_path / "runtime.db")
    await store.initialize()
    agent, _ = runtime([model_response(content="late", usage=MAIN)], store=store)
    writing = asyncio.Event()
    release = asyncio.Event()
    settle = store.model_requests.settle

    async def slow_settle(*args):
        writing.set()
        await release.wait()
        await settle(*args)

    monkeypatch.setattr(store.model_requests, "settle", slow_settle)
    task = asyncio.create_task(agent.run("start", run_id="old"))
    await asyncio.wait_for(writing.wait(), 5)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert requests(store) == [("old", "old", "old", "main", 240)]
    fresh = SQLiteCheckpointStore(store.database_path)
    await fresh.initialize()
    replay, _ = runtime(
        [model_response(content="final", usage=SUMMARY)], store=fresh, calls=2
    )
    result = await replay.run("start", run_id="new", recovery_run_id="old")
    assert result.ok and result.usage.total_tokens == 110
    assert requests(fresh)[-1] == ("old", "new", "new", "main", 110)
    totals = await fresh.model_requests.snapshot_for_trace("new")
    assert (totals.calls, totals.tokens, totals.unknown) == (2, 350, 0)


async def test_summary_usage_saved_before_prepared_budget_stop(tmp_path):
    store = SQLiteCheckpointStore(tmp_path / "runtime.db")
    await store.initialize()
    capabilities = ModelCapabilityRegistry()
    capabilities.register_override(
        "fake", "fake-model", context_window=700, max_output_tokens=100
    )
    summarizer = CountingFixedSummarizer()
    context = ContextManager(
        estimator=DeterministicTokenEstimator(),
        registry=capabilities,
        budget_policy=ContextBudgetPolicy(safety_margin_tokens=0),
        conversation_reducer=ConversationReducer(
            summarizer, keep_recent_conversation_blocks=0
        ),
    )
    agent, adapter = runtime(
        [model_response(content="must not run")],
        context_manager=context,
        max_output_tokens=100,
        calls=1,
        store=store,
    )
    events = InMemoryEventHandler()
    result = await agent.run(
        "continue",
        run_id="s",
        event_handler=events,
        history=(
            Message(role=MessageRole.USER, content="a" * 800),
            Message(role=MessageRole.ASSISTANT, content="b" * 800),
        ),
    )
    assert result.stop_reason is AgentStopReason.RUN_BUDGET
    assert not adapter.requests and summarizer.calls == 1
    trace = summarize_run_usage(events.events)
    assert trace.provider_total == trace.context_summary
    assert trace.main_agent.total_tokens == 0
    assert trace.provider_total.total_tokens == 10
    assert requests(store) == [("s", "s", "s", "summary", 10)]


def test_historical_summary_usage_early_stops_and_duplicate_events():
    def event(kind, **fields):
        return AgentEvent(run_id="probe", type=kind, **fields)

    summary = event("model_started", summary_usage=SUMMARY)
    main = event("model_completed", usage=MAIN)
    both = add_model_usage(MAIN, SUMMARY)
    no_main = summarize_run_usage(
        (summary, event("agent_failed", usage=SUMMARY, stop_reason="context_error"))
    )
    assert no_main.provider_total == SUMMARY
    assert no_main.main_agent.total_tokens == 0
    old_stop = summarize_run_usage(
        (
            event("model_started"),
            main,
            event(
                "run_budget_exceeded",
                run_budget_model_calls=2,
                run_budget_chargeable_tokens=350,
            ),
            event("agent_failed", usage=both, stop_reason="run_budget"),
        )
    )
    assert old_stop.provider_total == both
    assert old_stop.unattributed == SUMMARY
    assert old_stop.context_summary_status == "unknown"
    assert old_stop.main_agent_chargeable_tokens == 350
    new_stop = summarize_run_usage(
        (
            event("model_started"),
            main,
            event(
                "run_budget_exceeded",
                run_budget_model_calls=2,
                run_budget_chargeable_tokens=350,
                summary_usage=SUMMARY,
            ),
            event("agent_failed", usage=both, stop_reason="run_budget"),
        )
    )
    assert new_stop.provider_total == old_stop.provider_total
    assert new_stop.main_agent == MAIN
    assert new_stop.context_summary == SUMMARY
    assert new_stop.unattributed.total_tokens == 0
    normal = summarize_run_usage(
        (summary, main, main, summary, event("agent_completed", usage=both))
    )
    assert normal.provider_total == both
    assert normal.unattributed.total_tokens == 0
