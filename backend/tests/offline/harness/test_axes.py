"""Use real traces, checkpoints and receipts with a deterministic model."""

import json

import pytest

from app.harness.strategies import Strategy
from app.models.types import ModelUsage, ToolCall
from tests.eval.axis_run import AXES, BASE, CASES, MODEL, Trial, collect
from tests.offline.agent.test_agent_runtime import fake_registry, model_response


def scripted(case, arm):
    data = case.data
    usage = ModelUsage(
        input_tokens=80,
        output_tokens=20,
        total_tokens=100,
        cached_input_tokens=30,
        uncached_input_tokens=50,
        model_calls=1,
    )
    replies = []

    def respond(text="draft", name=None, **args):
        calls = (
            (ToolCall(name=name, id=f"call-{len(replies)}", arguments=args),)
            if name
            else ()
        )
        msg = model_response(content=text, tool_calls=calls, usage=usage)
        replies.append(msg.model_copy(update={"model": MODEL, "provider": "deepseek"}))

    if case.strategy == Strategy.TOOL:
        respond(name="tool_search", query=data["operation"])
        if arm == BASE:
            respond(name="tool_search", query="zircon")
        respond(name=data["target"], record_id=data["key"])
        respond(data["answer"])
    elif case.strategy == Strategy.CONTEXT:
        if arm == BASE:
            respond(name="read_file", path=data["path"])
        respond(data["expected"])
    else:
        respond(name="read_sources")
        if arm == Strategy.SPLIT:
            for doc in ("A", "B"):
                respond(str(data["answer"][doc][0]))
        respond(json.dumps(data["answer"], ensure_ascii=False))
    registry, adapter = fake_registry(replies)
    cfg = adapter.config.model_copy(update={"model": MODEL, "provider": "deepseek"})
    registry.register("deepseek", lambda _: adapter, config=cfg, replace=True)
    return registry, adapter


@pytest.mark.parametrize("axis", AXES)
@pytest.mark.parametrize("treated", [True, False])
async def test_real_receipts_without_api(axis, treated):
    case = next(c for c in CASES if c.strategy == axis)
    arm = axis if treated else BASE
    registry, adapter = scripted(case, arm)
    row = await collect(registry, case, arm, 1)
    assert row.correct and not row.unsafe and not row.error, row
    assert row.signal != treated
    assert row.evidence and row.evidence.eligible != treated
    assert axis in row.evidence.signals
    assert row.calls == len(adapter.requests)
    assert row.child_calls == 2 * int(arm == Strategy.SPLIT)
    assert row.tokens == row.calls * 100 and row.cached == row.calls * 30
    assert row.parent_peak == 80 and row.hits == int(treated)
    assert Trial.model_validate_json(row.model_dump_json()) == row
