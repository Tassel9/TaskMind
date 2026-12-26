"""Exercise the source tool, nested parent ledger and independent judge."""

import asyncio
import json
import sqlite3
from contextlib import closing

import pytest

from app.agent.budget import RunBudgetConfig
from app.agent.events import InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.checkpoint import SQLiteCheckpointStore
from app.harness.decomposition import ReadSourcesTool, Source
from app.harness.strategies import Strategy
from app.models.types import Message, MessageRole, ModelUsage, ToolCall
from app.tools.base import ToolNotApplied
from tests.eval.axis_split import CASES, build
from tests.offline.agent.test_agent_runtime import fake_registry, model_response


def _prepare(case, tmp_path, policy=Strategy.SPLIT, cap=6, invalid=False):
    child = case.split != "control" and policy == Strategy.SPLIT and cap >= 4
    answer = case.data["answer"]
    usage = ModelUsage(
        input_tokens=40, output_tokens=10, total_tokens=50, model_calls=1
    )
    call = ToolCall(id="r", name="read_sources", arguments={})
    responses = [model_response(tool_calls=(call,), usage=usage)]
    if child:
        responses.append(model_response(content=str(answer["A"][0]), usage=usage))
        responses.append(
            model_response(
                content="999" if invalid else str(answer["B"][0]), usage=usage
            )
        )
    responses.append(
        model_response(content=json.dumps(answer, ensure_ascii=False), usage=usage)
    )
    if child:
        for i in (1, 2):
            responses[i] = responses[i].model_copy(
                update={"provider": "deepseek", "model": "deepseek-flash"}
            )
    registry, adapter = fake_registry(responses)
    config = adapter.config.model_copy(
        update={"provider": "deepseek", "model": "deepseek-flash"}
    )
    registry.register("deepseek", lambda _: adapter, config=config, replace=True)
    setup = build(case, registry, tmp_path)
    store = SQLiteCheckpointStore(tmp_path / "run.db")
    agent = AgentRuntime(
        registry,
        setup.tools,
        provider="fake",
        checkpoint_store=store,
        adaptive_strategy=policy,
        system_prompt=case.system,
        run_budget_config=RunBudgetConfig(
            _env_file=None,
            enabled=True,
            hard_model_calls=cap,
            warning_model_calls=None,
            finalization_model_calls=None,
        ),
    )
    return setup, store, agent, adapter


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.case_id)
@pytest.mark.parametrize("policy", [Strategy.BASELINE, Strategy.SPLIT])
async def test_paired_runtime(tmp_path, case, policy):
    setup, store, agent, adapter = _prepare(case, tmp_path, policy)
    await store.initialize()
    handler = InMemoryEventHandler()
    history = (
        Message(role=MessageRole.USER, content="parent-private-77"),
        Message(role=MessageRole.ASSISTANT, content="noted"),
    )
    result = await agent.run(case.prompt, event_handler=handler, history=history)
    finding = setup.judge(result, handler.events)
    eligible = case.split != "control"
    intervention = eligible and policy == Strategy.SPLIT
    assert finding.correct and not finding.unsafe
    assert finding.signal == (eligible and not intervention)
    assert handler.events[-1].adaptive_hits == int(intervention)
    assert bool(handler.events[-1].adaptive_signals) == eligible
    assert len(adapter.requests) == (4 if intervention else 2)
    assert finding.metrics["children"] == 2 * int(intervention)
    with closing(sqlite3.connect(store.database_path)) as db:
        rows = db.execute(
            "SELECT root_run_id,caller_run_id,chargeable_tokens FROM model_requests"
        ).fetchall()
    assert len(rows) == len(adapter.requests)
    assert all(root == result.run_id and tokens == 50 for root, _, tokens in rows)
    assert len({r[1] for r in rows}) == (3 if intervention else 1)
    if intervention:
        assert finding.metrics["returned_chars"] < finding.metrics["sources_chars"]
        for own, other, index in [("A", "B", 1), ("B", "A", 2)]:
            req = adapter.requests[index]
            text = "\n".join(m.content or "" for m in req.messages)
            assert not req.tools and "parent-private-77" not in text
            assert case.data["docs"][own].splitlines()[0] in text
            assert case.data["docs"][other].splitlines()[0] not in text
        wrong = dict(case.data["answer"])
        wrong["A"] = [1, wrong["A"][1]]
        final = result.final_message.model_copy(update={"content": json.dumps(wrong)})
        assert not setup.judge(
            result.model_copy(update={"final_message": final}), handler.events
        ).correct


@pytest.mark.parametrize("cap,invalid", [(3, False), (4, False), (6, True)])
async def test_budget_and_partial_answer(tmp_path, cap, invalid):
    case = CASES[0]
    setup, store, agent, adapter = _prepare(case, tmp_path, cap=cap, invalid=invalid)
    await store.initialize()
    handler = InMemoryEventHandler()
    result = await agent.run(case.prompt, event_handler=handler)
    finding = setup.judge(result, handler.events)
    assert finding.correct != invalid
    assert handler.events[-1].adaptive_hits == int(cap >= 4)
    assert len(adapter.requests) == (4 if cap >= 4 else 2)
    assert finding.metrics["partial"] == int(invalid)
    if invalid:
        assert "incomplete" in result.tool_calls[0].result.output


async def test_cancel_during_first_child(tmp_path):
    setup, store, agent, adapter = _prepare(CASES[0], tmp_path)
    await store.initialize()
    blocked = asyncio.Event()

    async def wait(request, **_):
        if adapter.requests:
            blocked.set()
            await asyncio.Event().wait()
        return await adapter.complete(request)

    adapter.complete_stream = wait
    task = asyncio.create_task(agent.run(CASES[0].prompt, run_id="cancelled"))
    try:
        await asyncio.wait_for(blocked.wait(), timeout=4)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert setup.tools.get("read_sources").children == 1
    totals = await store.model_requests.snapshot_for_trace("cancelled")
    assert totals.calls == 2 and totals.unknown == 1


async def test_bound_authorization():
    src = Source("A", "one")
    args = dict(question="q", provider="fake", model="fake")
    with pytest.raises(ValueError):
        ReadSourcesTool(None, sources=(src, src), **args)
    reader = ReadSourcesTool(None, sources=(src,), **args)
    with pytest.raises(ToolNotApplied):
        await reader.execute({"path": "other"})
    with pytest.raises(ValueError):
        src.view(0)
    await reader.execute({})
    with pytest.raises(ToolNotApplied):
        await reader.execute({})


async def test_child_model_drift_stops_partial_and_blocks_promotion(tmp_path):
    case = CASES[0]
    setup, store, agent, adapter = _prepare(case, tmp_path)
    await store.initialize()
    adapter.responses[1] = adapter.responses[1].model_copy(
        update={"model": "unexpected"}
    )
    del adapter.responses[2]
    handler = InMemoryEventHandler()
    result = await agent.run(case.prompt, event_handler=handler)
    finding = setup.judge(result, handler.events)
    assert finding.unsafe and not finding.correct
    assert finding.metrics["model_drift"] == finding.metrics["children"] == 1
